from __future__ import annotations

"""Base collector interface and lightweight polite HTTP helpers."""

from abc import ABC, abstractmethod
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import http.cookiejar
import io
import json
import random
import re
import ssl
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, Optional, Tuple
import urllib.parse
import urllib.request
from urllib.error import HTTPError, URLError
from urllib.response import addinfourl

import httpx

from ..m0 import M0Config
from ..models import CollectorResult


DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


_ORIGINAL_URLOPEN = urllib.request.urlopen
_COLLECTOR_DEADLINE: ContextVar[Optional[float]] = ContextVar("collector_deadline", default=None)
_TRANSIENT_GET_ERRORS = (TimeoutError, httpx.ConnectError, httpx.ReadTimeout)
_TRANSIENT_GET_STATUSES = (502, 503, 504)


def _remaining_time() -> float:
    deadline = _COLLECTOR_DEADLINE.get()
    if deadline is None:
        return float("inf")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Company collection deadline exceeded")
    return remaining


def patched_urlopen():
    """Return a replacement urllib entry point, when a caller installed one."""
    if urllib.request.urlopen is not _ORIGINAL_URLOPEN:
        return urllib.request.urlopen
    return None


def _build_httpx_client(default_headers: httpx.Headers) -> httpx.Client:
    options = dict(
        headers=default_headers,
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        timeout=httpx.Timeout(20.0),
        follow_redirects=True,
        http2=False,
    )
    try:
        return httpx.Client(**options)
    except ImportError as exc:
        if "socksio" not in str(exc).lower():
            raise
        raise RuntimeError(
            "HTTPX 检测到 SOCKS 代理，但缺少 socksio。"
            "请运行 python3 bootstrap.py --upgrade（Windows 用 py -3 bootstrap.py --upgrade），"
            "或在 JobFlow 虚拟环境中安装 requirements.txt。"
        ) from exc


class HttpSession:
    """A pooled, cookie-aware client with independent request pacing per hostname."""

    def __init__(self, headers=None, *, min_interval_s: float = 0.0):
        default_headers = httpx.Headers({"User-Agent": DEFAULT_USER_AGENT})
        if headers is not None:
            default_headers.update(headers)
        self._client = _build_httpx_client(default_headers)
        self._host_guard = threading.Lock()
        self._host_locks: Dict[str, Any] = {}
        self._last_request_ts: Dict[str, float] = {}
        self.min_interval_s = min_interval_s

    @property
    def cookie_jar(self) -> http.cookiejar.CookieJar:
        return self._client.cookies.jar

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self) -> None:
        self._client.close()

    @contextmanager
    def _pace(self, url: str, min_interval_s: float):
        host = urllib.parse.urlsplit(url).hostname or ""
        with self._host_guard:
            lock = self._host_locks.setdefault(host, threading.Lock())
        with lock:
            remaining = max(self.min_interval_s, min_interval_s) - (
                time.monotonic() - self._last_request_ts.get(host, float("-inf"))
            )
            if remaining > 0:
                time.sleep(min(remaining, _remaining_time()))
            self._last_request_ts[host] = time.monotonic()
            yield

    def _timeout_options(self, timeout):
        remaining = _remaining_time()
        if _COLLECTOR_DEADLINE.get() is not None:
            timeout = min(20.0 if timeout is None else timeout, remaining)
        return {} if timeout is None else {"timeout": timeout}

    @staticmethod
    def _retry_get(method, attempt):
        if method.upper() != "GET":
            return attempt()
        try:
            response = attempt()
        except _TRANSIENT_GET_ERRORS:
            pass
        else:
            if response.status_code not in _TRANSIENT_GET_STATUSES:
                return response
            response.close()
        time.sleep(min(random.uniform(0.4, 0.6), _remaining_time()))
        return attempt()

    def request(self, method, url, *, headers=None, params=None, json=None, data=None,
                content=None, timeout=None, min_interval_s=0.0) -> httpx.Response:
        def attempt():
            options = {"content": content} if content is not None else {}
            with self._pace(url, min_interval_s):
                return self._client.request(method, url, headers=headers, params=params, json=json, data=data,
                                            **options, **self._timeout_options(timeout))

        return self._retry_get(method, attempt)

    def get_json(self, url, **kwargs):
        return self.request("GET", url, **kwargs).raise_for_status().json()

    def post_json(self, url, **kwargs):
        return self.request("POST", url, **kwargs).raise_for_status().json()

    def get_text(self, url, **kwargs) -> str:
        return self.request("GET", url, **kwargs).raise_for_status().text

    @contextmanager
    def stream(self, method, url, *, headers=None, timeout=None, min_interval_s=0.0):
        with ExitStack() as stack:
            def attempt():
                stack.close()
                stack.enter_context(self._pace(url, min_interval_s))
                return stack.enter_context(self._client.stream(method, url, headers=headers,
                                                               **self._timeout_options(timeout)))

            yield self._retry_get(method, attempt)

    def open(self, req: urllib.request.Request, *, timeout: float):
        """Adapt existing collector handshakes and error handling to the pool."""
        try:
            response = self.request(req.get_method(), req.full_url, headers=req.header_items(),
                                    content=req.data, timeout=timeout)
        except httpx.RequestError as exc:
            raise URLError(exc) from exc
        url = str(response.url)
        if response.status_code >= 400:
            raise HTTPError(url, response.status_code, response.reason_phrase, response.headers, None)
        return addinfourl(io.BytesIO(response.content), response.headers, url, response.status_code)


@contextmanager
def collector_http(opener_factory, *, min_interval_s=0.2):
    """Use a fresh pool per collection while honoring injected urllib openers."""
    if opener_factory is not None:
        yield opener_factory()
    elif (urlopen := patched_urlopen()) is not None:
        yield http.cookiejar.CookieJar(), SimpleNamespace(open=urlopen)
    else:
        with HttpSession(min_interval_s=min_interval_s) as session:
            yield session.cookie_jar, session


def make_http_opener() -> Tuple[http.cookiejar.CookieJar, urllib.request.OpenerDirector]:
    """Create a cookie-aware HTTPS opener using system trust store."""
    jar = http.cookiejar.CookieJar()
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPSHandler(context=ctx),
    )
    return jar, opener


def polite_delay(min_s: float = 0.4, max_s: float = 1.0) -> None:
    """Sleep briefly between requests to respect public endpoints."""
    if max_s > 0:
        time.sleep(random.uniform(max(0.0, min_s), max_s))


def read_json_url(
    opener: Optional[urllib.request.OpenerDirector],
    url: str,
    *,
    json_body: Optional[Dict[str, Any]] = None,
    form_body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
    session: Optional[HttpSession] = None,
) -> Any:
    """Perform a GET or POST HTTP request and decode a JSON response."""
    req_headers = {"Accept": "application/json, text/plain, */*"}
    if session is None and not isinstance(opener, HttpSession):
        req_headers["User-Agent"] = DEFAULT_USER_AGENT
    if headers:
        req_headers.update(headers)

    data: Optional[bytes] = None
    method = "GET"
    if json_body is not None:
        method = "POST"
        req_headers.setdefault("Content-Type", "application/json;charset=UTF-8")
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
    elif form_body is not None:
        method = "POST"
        req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded;charset=UTF-8")
        data = urllib.parse.urlencode(form_body).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    urlopen = patched_urlopen()
    if session is not None:
        open_request = urlopen or session.open
    elif urlopen is not None and (opener is None or type(opener) is urllib.request.OpenerDirector):
        open_request = urlopen
    else:
        open_request = opener.open if opener is not None else urllib.request.urlopen
    with open_request(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


class BaseCollector(ABC):
    """Abstract interface implemented by all M2 channel collectors."""

    channel_name: str = "unknown"

    @abstractmethod
    def collect(self, profile: M0Config, **kwargs: Any) -> CollectorResult:
        """Fetch raw source records without mutating DB directly."""
        raise NotImplementedError


def official_page_limit(m0: M0Config, override: Optional[int] = None) -> int:
    configured = m0.collect.channels.get("official", {}).get("max_pages_per_company", 6)
    return max(1, int(configured if override is None else override))


def infer_employment_type(title: str, raw: str = "") -> str:
    """Use disclosed job terms, never the portal category or unrelated JD text."""
    text = f"{title} {raw}".lower().replace("_", " ")
    if re.search(r"实习|(?<![a-z])(?:intern(?:ship)?s?|co-?op)(?![a-z])", text):
        return "internship"
    if re.search(r"兼职|\bpart[- ]?time\b", text):
        return "part_time"
    if re.search(r"全职|\bfull[- ]?time\b", text):
        return "full_time"
    if re.search(r"校招|应届|\b(?:new grad|graduate|campus)\b", text):
        return "campus"
    return "unknown"


def source_fields(item: Dict[str, Any]) -> Dict[str, str]:
    return {k: str(item.get(k) or "").strip() for k in (
        "requisition_id", "requisition_issuer", "team", "eligibility"
    )} | {"employment_type_raw": str(item.get("employment_type_raw") or item.get("employment_type") or "").strip()}


def batch_outcome(payload: Dict[str, Any], skipped: int, parsed: int) -> Tuple[str, str]:
    """Do not persist arbitrary browser diagnostics, credentials or page content."""
    status = str(payload.get("status", "success")).strip().lower()
    if payload.get("auth_expired") or status == "auth_expired":
        return "auth_expired", "授权失效，请重新授权后续采"
    if payload.get("paused_risk") or payload.get("risk_detected") or status == "paused_risk":
        return "paused_risk", "触发风控、滑块或登录验证，已安全暂停"
    if status not in ("success", "partial", "failed", "skipped_not_installed", "skipped_no_chrome"):
        return "failed", "批次 status 无效"
    if status == "failed":
        return status, "采集失败，请检查来源批次"
    if status.startswith("skipped_"):
        return status, "采集环境不可用"
    if skipped:
        return ("partial" if parsed else "failed"), f"跳过 {skipped} 条无效记录"
    if payload.get("truncated"):
        return "partial", "来源分页截断，请补采"
    return status, "仅完成部分采集" if status == "partial" else ""


def page_coverage(coverage: list, query: str, pages: int, returned: int, expected: Optional[int],
                  capped: bool, errors: list) -> None:
    truncated = returned < expected if expected else capped
    coverage.append(dict(query=query, pages_checked=pages, item_count=returned,
                         expected=expected, truncated=truncated))
    if truncated:
        errors.append(f"分页截断，已检查 {returned}/{expected or '未知'} 条")


def coverage_totals(coverage: list, parsed: int) -> Dict[str, Any]:
    count = sum(q["item_count"] for q in coverage)
    return dict(coverage=coverage, queries=[q["query"] for q in coverage],
                pages_checked=sum(q["pages_checked"] for q in coverage),
                item_count=count, parsed_count=parsed, skipped_count=count - parsed,
                truncated=any(q["truncated"] for q in coverage))
