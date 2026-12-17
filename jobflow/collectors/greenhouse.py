from __future__ import annotations

"""Greenhouse public Job Board API collector (e.g., PingCAP and global AI startups)."""

import http.cookiejar
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.request

from .base import BaseCollector, infer_employment_type, collector_http, read_json_url
from .official_detail import check_access, request_failure
from .workday import html_to_text
from ..m0 import M0Config
from ..models import CollectorResult, RawSourceRecord
from ..normalize import clean_text, detect_language, parse_datetime_iso


OpenerFactory = Callable[[], Tuple[http.cookiejar.CookieJar, urllib.request.OpenerDirector]]


def _infer_greenhouse_employment_type(title: str) -> str:
    return infer_employment_type(title)


class GreenhouseCollector(BaseCollector):
    """Collector for public Greenhouse boards API (`?content=true`)."""

    known_id_channel = "official_greenhouse"

    def __init__(
        self,
        *,
        slug: str,
        company_name: str,
        board_slug: str,
        api_base: str = "https://boards-api.greenhouse.io/v1/boards",
        delay_range: Tuple[float, float] = (0.0, 0.0),
        timeout: float = 15.0,
        opener_factory: Optional[OpenerFactory] = None,
    ) -> None:
        self.slug = str(slug).strip()
        self.company_name = str(company_name).strip()
        self.board_slug = str(board_slug).strip().strip("/")
        self.api_base = str(api_base).strip().rstrip("/")
        self.delay_range = (float(delay_range[0]), float(delay_range[1]))
        self.timeout = float(timeout)
        self._opener_factory = opener_factory
        self.channel_name = f"official:{self.slug}"

    @classmethod
    def from_registry_entry(cls, entry: Dict[str, Any], **kwargs: Any) -> GreenhouseCollector:
        return cls(
            slug=str(entry["slug"]),
            company_name=str(entry["company_name"]),
            board_slug=str(entry.get("board_slug") or entry["slug"]),
            **kwargs,
        )

    @property
    def jobs_url(self) -> str:
        return f"{self.api_base}/{self.board_slug}/jobs?content=true"

    def _parse_job(self, item: Dict[str, Any]) -> Optional[RawSourceRecord]:
        raw_id = str(item.get("id") or "").strip()
        if not raw_id:
            return None
        title = clean_text(str(item.get("title") or ""))
        if not title:
            return None

        loc = item.get("location")
        if isinstance(loc, dict):
            city = str(loc.get("name") or "").strip()
        else:
            city = str(loc or "").strip()

        source_url = str(
            item.get("absolute_url")
            or f"https://boards.greenhouse.io/{self.board_slug}/jobs/{raw_id}"
        ).strip()
        pub_iso = parse_datetime_iso(item.get("updated_at") or item.get("first_published"))
        clean_full_jd = html_to_text(str(item.get("content") or ""))

        return RawSourceRecord(
            channel="official_greenhouse",
            source_external_id=f"{self.slug}:{raw_id}",
            source_url=source_url,
            company_name=self.company_name,
            job_title=title,
            clean_full_jd=clean_full_jd,
            city=city,
            employment_type=infer_employment_type(title, str(item.get("employment_type") or "")),
            requisition_id=str(item.get("requisition_id") or ""),
            employment_type_raw=str(item.get("employment_type") or ""),
            team=str(item.get("team") or ""),
            language=detect_language(f"{title}\n{clean_full_jd}"),
            published_at=pub_iso,
            apply_method="portal",
            apply_target=source_url,
            channel_priority=40,
        )

    def collect(self, profile: M0Config, **kwargs: Any) -> CollectorResult:
        """Fetch all open jobs from the Greenhouse public board in a single request."""
        with collector_http(self._opener_factory) as (_, opener):
            return self._collect(opener)

    def _collect(self, opener) -> CollectorResult:
        try:
            resp = read_json_url(opener, self.jobs_url, timeout=self.timeout)
            check_access(resp)
            if not isinstance(resp, dict):
                raise ValueError("Greenhouse board API returned non-object JSON")
        except Exception as exc:
            reason, paused = request_failure(exc)
            return CollectorResult(self.channel_name, "paused_risk" if paused else "failed",
                                   error_summary=f"公开职位列表: {reason}")

        jobs = resp.get("jobs")
        if not isinstance(jobs, list):
            return CollectorResult(self.channel_name, "failed", error_summary="缺少 jobs 列表")

        records: List[RawSourceRecord] = []
        seen_ids: Set[str] = set()
        for item in jobs:
            if not isinstance(item, dict):
                continue
            rec = self._parse_job(item)
            if rec is None or rec.source_external_id in seen_ids:
                continue
            seen_ids.add(rec.source_external_id)
            records.append(rec)

        return CollectorResult(
            channel=self.channel_name,
            status="success",
            records=records,
            meta={"scope": "公开列表", "pages_checked": 1, "item_count": len(jobs),
                  "parsed_count": len(records), "skipped_count": len(jobs) - len(records),
                  "board_slug": self.board_slug, "jobs_url": self.jobs_url},
        )

