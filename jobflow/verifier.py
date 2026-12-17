from __future__ import annotations

"""Conservative liveness checks for public official job sources."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
import json
import random
import re
import time
from typing import Any, Callable, Dict, Optional, Sequence, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener

import httpx

from .collectors.base import HttpSession, patched_urlopen
from .db import JobFlowDB
from .normalize import now_shanghai, utc_now_iso
from .paths import parse_iso_ts

DEFAULT_USER_AGENT = "JobFlow/2.0"
_HEADERS = {"User-Agent": DEFAULT_USER_AGENT, "Accept": "text/html,application/json,*/*"}
_BODY_LIMIT = 262144
_ORIGINAL_BUILD_OPENER = build_opener

OFFICIAL_VERIFY_CHANNELS = {
    "official_feishu", "official_workday", "official_direct", "official_greenhouse", "official_lever", "official_ashby",
}
CLOSED_SIGNALS = (
    "job posting has been closed", "position is no longer available",
    "position not found", "job not found", "该职位已下线", "该岗位已下线",
    "职位已关闭", "岗位已关闭", "招聘已结束", "职位不存在", "岗位不存在",
)


def _login_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    return bool(re.search(r"(?:^|[./_-])(login|passport|sso|auth|captcha|signin|sign-in)(?:$|[./_?&=-])",
                          parts.netloc.lower() + parts.path.lower() + "?" + parts.query.lower()))


def _closed_signal(body: str) -> str:
    lower = body.lower()
    for signal in CLOSED_SIGNALS:
        if signal in lower:
            return signal
    try:
        payload = json.loads(body)
    except ValueError:
        return ""
    if isinstance(payload, dict) and str(payload.get("status", "")).lower() == "closed":
        return "JSON status=closed"
    return ""


def _ttl_fresh(timestamp: str, cutoff: Optional[datetime]) -> bool:
    verified_at = parse_iso_ts(timestamp)
    return cutoff is not None and verified_at is not None and verified_at > cutoff


def _url_host(url: str) -> str:
    if _login_url(url):
        return ""
    route = urlsplit(url)
    if route.scheme not in ("http", "https") or route.username is not None:
        return ""
    return route.hostname or ""


def _response_url(response, original_url: str) -> str:
    try:
        return str(getattr(response, "url", original_url))
    except RuntimeError:
        # An injected httpx.Response may have no associated Request.
        return original_url


def _probe(url, *, session, open_request, fetch_fn, timeout, interval):
    code = None
    try:
        if fetch_fn is not None:
            response = fetch_fn(url)
            if isinstance(response, tuple):
                code, final_url, body = response
            else:
                code, final_url = response.status_code, _response_url(response, url)
                body = response.text[:_BODY_LIMIT] if code == 200 else ""
        elif open_request is not None:
            request = Request(url, headers=_HEADERS, method="GET")
            with open_request(request, timeout=timeout) as response:
                code, final_url = response.status, response.geturl()
                body = response.read(_BODY_LIMIT) if code == 200 else b""
        else:
            with session.stream("GET", url, timeout=timeout, min_interval_s=interval) as response:
                code, final_url = response.status_code, str(response.url)
                body = bytearray()
                if code == 200 and not _login_url(final_url):
                    for chunk in response.iter_bytes(chunk_size=8192):
                        body.extend(chunk)
                        if len(body) >= _BODY_LIMIT:
                            break
    except HTTPError as exc:
        code, final_url, body = exc.code, exc.filename or url, b""
        exc.close()
    except httpx.HTTPStatusError as exc:
        code, final_url, body = exc.response.status_code, _response_url(exc.response, url), ""
    except (httpx.HTTPError, httpx.InvalidURL, URLError, TimeoutError, OSError, ValueError) as exc:
        network_error = isinstance(exc, (httpx.TransportError, URLError, OSError))
        return "uncertain", type(exc).__name__, code, network_error

    if code in (403, 429):
        return "uncertain", f"HTTP {code}", code, False
    if _login_url(final_url):
        return "uncertain", "login redirect", code, False
    if code in (404, 410):
        return "newly_closed", f"HTTP {code}", code, False
    if code != 200:
        return "uncertain", f"HTTP {code}", code, code in (502, 503, 504)
    if isinstance(body, (bytes, bytearray)):
        body = body[:_BODY_LIMIT].decode("utf-8", errors="replace")
    signal = _closed_signal(body[:_BODY_LIMIT])
    return ("newly_closed", signal, code, False) if signal else ("still_open", "", code, False)


def _record_verifications(db, outcomes):
    if not outcomes:
        return
    record_batch = getattr(db, "batch_record_verifications", None)
    if callable(record_batch):
        record_batch(outcomes)
        return
    # Compatibility with older DB doubles and the pre-migration DB.
    for outcome in outcomes:
        if outcome["status"] == "newly_closed":
            db.mark_source_closed(outcome["source_id"], reason=outcome["reason"])
        elif outcome["status"] == "still_open":
            db.refresh_source_verified(outcome["source_id"])


def verify_open_opportunities(
    db: JobFlowDB, *, statuses: Sequence[str] = ("candidate", "queued"),
    limit: int = 500, only_admitted: Optional[bool] = True,
    skip_opportunity_ids: Optional[Sequence[str]] = None,
    ttl_hours: float = 48.0, max_workers: int = 8,
    fetch_fn: Optional[Callable[[str], Any]] = None,
    include_all_open: bool = False, delay_range: Tuple[float, float] = (0.2, 0.2),
    timeout: float = 10.0, opener_factory: Optional[Any] = None,
) -> Dict[str, Any]:
    """Verify eligible public sources. An injected fetch receives a URL and
    returns an HTTP response or a (status code, final URL, body) tuple.
    """
    result = dict(checked=0, still_open=0, newly_closed=0, uncertain=0, skipped_ttl=0,
                  skipped_ttl_opportunity_ids=[], skipped_login_channel=0,
                  rate_limited_domains=[], details=[], circuit_breaker_tripped=False)
    now = now_shanghai()
    cutoff = now - timedelta(hours=ttl_hours) if ttl_hours > 0 else None
    skip = set(skip_opportunity_ids or ())
    selected = ["candidate", "queued", "applied"] if include_all_open else [
        status for status in statuses if status in ("candidate", "queued", "applied")
    ]
    admitted_only = include_all_open if only_admitted is None else only_admitted
    urls_by_host = defaultdict(dict)
    candidates = []
    protected = set()
    opportunities = db.list_opportunities(statuses=selected, only_admitted=admitted_only, limit=limit)
    opportunity_ids = [row["opportunity_id"] for row in opportunities if row["opportunity_id"] not in skip]
    get_sources = getattr(db, "get_sources_for_opportunities", None)
    if callable(get_sources):
        sources_by_opportunity = get_sources(opportunity_ids)
    else:
        sources_by_opportunity = {oid: db.get_sources_for_opportunity(oid) for oid in opportunity_ids}
    for oid in opportunity_ids:
        for src in sources_by_opportunity.get(oid, ()):
            if src["source_status"] == "closed":
                continue
            detail = dict(source_id=src["source_id"], opportunity_id=oid)
            if src["channel"] not in OFFICIAL_VERIFY_CHANNELS:
                detail.update(status="skipped_login_channel", reason="non-official channel")
            elif _ttl_fresh(src.get("last_verified_at", ""), cutoff):
                protected.add(oid)
                # Keep the current lifecycle's missing-streak protection active.
                detail.update(status="uncertain", reason="verification TTL", skipped_ttl=True)
            else:
                url = src["source_url"]
                host = _url_host(url)
                if host:
                    urls_by_host[host][url] = None
                else:
                    detail.update(status="uncertain", reason="login or unsupported URL")
            candidates.append((src["source_url"], detail))

    factory = opener_factory
    if factory is None and build_opener is not _ORIGINAL_BUILD_OPENER:
        factory = build_opener
    urlopen = patched_urlopen()
    probes = {}

    def probe_host(group):
        host, urls = group
        open_request = urlopen
        if fetch_fn is None and factory is not None:
            opener = factory()
            open_request = (opener[1] if isinstance(opener, tuple) else opener).open
        blocked_code = None
        next_request_at = 0.0
        host_results = {}
        checked = failed = 0
        for url in urls:
            if blocked_code:
                host_results[url] = ("uncertain", f"host paused after HTTP {blocked_code}")
                continue
            interval = random.uniform(*delay_range)
            if session is None:
                remaining = next_request_at - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
                next_request_at = time.monotonic() + interval
            status, reason, code, network_error = _probe(
                url, session=session, open_request=open_request, fetch_fn=fetch_fn, timeout=timeout, interval=interval,
            )
            host_results[url] = (status, reason)
            checked += 1
            failed += int(status == "newly_closed" or network_error)
            if code in (403, 429):
                blocked_code = code
        return host, host_results, checked, failed, blocked_code

    if urls_by_host:
        pooled = fetch_fn is None and factory is None and urlopen is None
        checked_hosts = failed_hosts = 0
        with HttpSession(headers=_HEADERS) if pooled else nullcontext() as session:
            with ThreadPoolExecutor(max_workers=min(max_workers, len(urls_by_host))) as executor:
                for host, host_results, checked, failed, blocked_code in executor.map(probe_host, urls_by_host.items()):
                    result["checked"] += checked
                    checked_hosts += int(checked > 0)
                    failed_hosts += int(checked > 0 and failed == checked)
                    probes.update(host_results)
                    if blocked_code == 429:
                        result["rate_limited_domains"].append(host)
        if checked_hosts >= 5 and failed_hosts * 5 > checked_hosts * 4:
            result["circuit_breaker_tripped"] = True
            result["warning"] = "多数招聘站点同时返回关闭或网络错误，本轮暂停确认关闭"

    outcomes = []
    verified_at = utc_now_iso()
    for url, detail in candidates:
        if "status" not in detail:
            status, reason = probes[url]
            if result["circuit_breaker_tripped"] and status == "newly_closed":
                status, reason = "uncertain", f"circuit breaker: {reason}"
            detail.update(status=status, reason=reason)
            outcomes.append(dict(detail, verified_at=verified_at))
        result["skipped_ttl" if detail.get("skipped_ttl") else detail["status"]] += 1
        result["details"].append(detail)
    _record_verifications(db, outcomes)
    result["skipped_ttl_opportunity_ids"] = sorted(protected)
    result["rate_limited_domains"].sort()
    return result
