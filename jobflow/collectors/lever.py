from __future__ import annotations

"""Lever public postings API collector (single GET, full JD, zero login)."""

import http.cookiejar
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.parse
import urllib.request

from .base import BaseCollector, infer_employment_type, collector_http, read_json_url
from .official_detail import check_access, request_failure
from .workday import html_to_text
from ..m0 import M0Config
from ..models import CollectorResult, RawSourceRecord
from ..normalize import clean_text, detect_language, parse_datetime_iso


OpenerFactory = Callable[[], Tuple[http.cookiejar.CookieJar, urllib.request.OpenerDirector]]


def _infer_lever_employment_type(title: str, commitment: str = "") -> str:
    return infer_employment_type(title, commitment)


def _extract_lever_locations(item: Dict[str, Any]) -> str:
    cats = item.get("categories") or {}
    if not isinstance(cats, dict):
        cats = {}
    locs: List[str] = []
    primary = str(cats.get("location") or "").strip()
    if primary:
        locs.append(primary)
    all_locs = cats.get("allLocations") or []
    if isinstance(all_locs, list):
        for loc in all_locs:
            s = str(loc or "").strip()
            if s and s not in locs:
                locs.append(s)
    workplace = str(item.get("workplaceType") or "").strip().lower()
    if workplace == "remote" and not any("remote" in l.lower() for l in locs):
        locs.append("Remote")
    return ",".join(locs)


def _merge_lever_jd(item: Dict[str, Any]) -> str:
    sections: List[str] = []
    desc = clean_text(str(item.get("descriptionPlain") or ""))
    if not desc and item.get("description"):
        desc = html_to_text(str(item.get("description") or ""))
    if desc:
        sections.append(desc)

    lists = item.get("lists") or []
    if isinstance(lists, list):
        for block in lists:
            if not isinstance(block, dict):
                continue
            heading = clean_text(str(block.get("text") or ""))
            body = html_to_text(str(block.get("content") or ""))
            if heading and body:
                sections.append(f"{heading}\n{body}")
            elif body:
                sections.append(body)

    additional = clean_text(str(item.get("additionalPlain") or ""))
    if not additional and item.get("additional"):
        additional = html_to_text(str(item.get("additional") or ""))
    if additional:
        sections.append(additional)

    return clean_text("\n\n".join(sections))


def _format_lever_salary(item: Dict[str, Any]) -> str:
    sr = item.get("salaryRange")
    if not isinstance(sr, dict):
        return ""
    lo = sr.get("min")
    hi = sr.get("max")
    cur = str(sr.get("currency") or "").strip()
    interval = str(sr.get("interval") or "").strip()
    if lo is None and hi is None:
        return ""
    span = f"{lo}-{hi}" if (lo is not None and hi is not None) else str(lo if lo is not None else hi)
    parts = [p for p in (cur, span, f"/{interval}" if interval else "") if p]
    return " ".join(parts).replace(" /", "/")


class LeverCollector(BaseCollector):
    """Collector for public Lever job boards (`api.lever.co/v0/postings/<site>?mode=json`)."""

    known_id_channel: str = "official_lever"

    def __init__(
        self,
        *,
        slug: str,
        company_name: str,
        site: str,
        api_base: str = "https://api.lever.co/v0/postings",
        timeout: float = 15.0,
        opener_factory: Optional[OpenerFactory] = None,
    ) -> None:
        self.slug = str(slug).strip()
        self.company_name = str(company_name).strip()
        self.site = str(site).strip().strip("/")
        self.api_base = str(api_base).strip().rstrip("/")
        self.timeout = float(timeout)
        self._opener_factory = opener_factory
        self.channel_name = f"official:{self.slug}"

    @classmethod
    def from_registry_entry(cls, entry: Dict[str, Any], **kwargs: Any) -> LeverCollector:
        site = str(entry.get("site") or entry.get("board_slug") or entry["slug"]).strip()
        return cls(
            slug=str(entry["slug"]),
            company_name=str(entry["company_name"]),
            site=site,
            api_base=str(entry.get("api_base") or "https://api.lever.co/v0/postings"),
            **kwargs,
        )

    @property
    def endpoint_url(self) -> str:
        return f"{self.api_base}/{urllib.parse.quote(self.site)}?mode=json"

    def _parse_posting(self, item: Dict[str, Any]) -> Optional[RawSourceRecord]:
        raw_id = str(item.get("id") or "").strip()
        title = clean_text(str(item.get("text") or item.get("title") or ""))
        if not raw_id or not title:
            return None

        cats = item.get("categories") or {}
        if not isinstance(cats, dict):
            cats = {}
        commitment = str(cats.get("commitment") or "")
        location = _extract_lever_locations(item)
        full_jd = _merge_lever_jd(item)
        source_url = str(
            item.get("hostedUrl")
            or item.get("applyUrl")
            or f"https://jobs.lever.co/{self.site}/{raw_id}"
        ).strip()
        pub_iso = parse_datetime_iso(item.get("createdAt"))
        salary_text = _format_lever_salary(item)
        emp_type = _infer_lever_employment_type(title, commitment)

        ev_parts: List[str] = []
        dept = str(cats.get("department") or "").strip()
        team = str(cats.get("team") or "").strip()
        if dept:
            ev_parts.append(f"Department: {dept}")
        if team:
            ev_parts.append(f"Team: {team}")

        return RawSourceRecord(
            channel="official_lever",
            source_external_id=f"{self.slug}:{raw_id}",
            source_url=source_url,
            company_name=self.company_name,
            job_title=title,
            clean_full_jd=full_jd,
            city=location,
            employment_type=emp_type,
            team=team,
            employment_type_raw=commitment,
            salary_text=salary_text,
            language=detect_language(f"{title}\n{full_jd}"),
            published_at=pub_iso,
            apply_method="portal",
            apply_target=source_url,
            extra_evidence=" | ".join(ev_parts),
            channel_priority=40,
        )

    def collect(self, profile: M0Config, **kwargs: Any) -> CollectorResult:
        """Fetch all postings from a public Lever board in one JSON request."""
        with collector_http(self._opener_factory) as (_, opener):
            return self._collect(opener)

    def _collect(self, opener) -> CollectorResult:
        try:
            resp = read_json_url(
                opener,
                self.endpoint_url,
                headers={"Referer": f"https://jobs.lever.co/{self.site}"},
                timeout=self.timeout,
            )
            check_access(resp)
            if not isinstance(resp, list):
                raise ValueError("Lever postings endpoint returned non-list JSON")
        except Exception as exc:
            reason, paused = request_failure(exc)
            return CollectorResult(self.channel_name, "paused_risk" if paused else "failed",
                                   error_summary=f"公开职位列表: {reason}")

        records: List[RawSourceRecord] = []
        seen_ids: Set[str] = set()
        for item in resp:
            if not isinstance(item, dict):
                continue
            rec = self._parse_posting(item)
            if rec is None or rec.source_external_id in seen_ids:
                continue
            seen_ids.add(rec.source_external_id)
            records.append(rec)

        return CollectorResult(
            channel=self.channel_name,
            status="success",
            records=records,
            meta={"scope": "公开列表", "pages_checked": 1, "item_count": len(resp),
                  "parsed_count": len(records), "skipped_count": len(resp) - len(records),
                  "endpoint": self.endpoint_url, "total_postings": len(resp)},
        )
