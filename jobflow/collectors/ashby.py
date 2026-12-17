from __future__ import annotations

"""Ashby public Job Board API collector (single GET, full JD + compensation, zero login)."""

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


def _infer_ashby_employment_type(title: str, raw_type: str = "") -> str:
    return infer_employment_type(title, raw_type)


def _extract_ashby_locations(job: Dict[str, Any]) -> str:
    locs: List[str] = []
    primary = str(job.get("location") or "").strip()
    if primary:
        locs.append(primary)
    secondary = job.get("secondaryLocations") or []
    if isinstance(secondary, list):
        for item in secondary:
            if isinstance(item, dict):
                name = str(item.get("location") or item.get("name") or "").strip()
            else:
                name = str(item or "").strip()
            if name and name not in locs:
                locs.append(name)
    if job.get("isRemote") and not any("remote" in l.lower() for l in locs):
        locs.append("Remote")
    return ",".join(locs)


def _extract_ashby_compensation(job: Dict[str, Any]) -> str:
    comp = job.get("compensation")
    if not isinstance(comp, dict):
        return ""
    summary = str(comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary") or "").strip()
    if summary:
        return clean_text(summary)
    return ""


class AshbyCollector(BaseCollector):
    """Collector for public Ashby job boards (`api.ashbyhq.com/posting-api/job-board/<board_name>`)."""

    known_id_channel: str = "official_ashby"

    def __init__(
        self,
        *,
        slug: str,
        company_name: str,
        board_name: str,
        api_base: str = "https://api.ashbyhq.com/posting-api/job-board",
        timeout: float = 15.0,
        opener_factory: Optional[OpenerFactory] = None,
    ) -> None:
        self.slug = str(slug).strip()
        self.company_name = str(company_name).strip()
        self.board_name = str(board_name).strip().strip("/")
        self.api_base = str(api_base).strip().rstrip("/")
        self.timeout = float(timeout)
        self._opener_factory = opener_factory
        self.channel_name = f"official:{self.slug}"

    @classmethod
    def from_registry_entry(cls, entry: Dict[str, Any], **kwargs: Any) -> AshbyCollector:
        board = str(entry.get("board_name") or entry.get("board_slug") or entry["slug"]).strip()
        return cls(
            slug=str(entry["slug"]),
            company_name=str(entry["company_name"]),
            board_name=board,
            api_base=str(entry.get("api_base") or "https://api.ashbyhq.com/posting-api/job-board"),
            **kwargs,
        )

    @property
    def endpoint_url(self) -> str:
        return f"{self.api_base}/{urllib.parse.quote(self.board_name)}?includeCompensation=true"

    def _parse_job(self, job: Dict[str, Any]) -> Optional[RawSourceRecord]:
        if job.get("isListed") is False:
            return None
        raw_id = str(job.get("id") or "").strip()
        title = clean_text(str(job.get("title") or ""))
        if not raw_id or not title:
            return None

        full_jd = clean_text(str(job.get("descriptionPlain") or ""))
        if not full_jd and job.get("descriptionHtml"):
            full_jd = html_to_text(str(job.get("descriptionHtml") or ""))

        location = _extract_ashby_locations(job)
        source_url = str(
            job.get("jobUrl")
            or job.get("applyUrl")
            or f"https://jobs.ashbyhq.com/{self.board_name}/{raw_id}"
        ).strip()
        pub_iso = parse_datetime_iso(job.get("publishedAt") or job.get("publishedDate"))
        emp_type = _infer_ashby_employment_type(title, str(job.get("employmentType") or ""))
        salary_text = _extract_ashby_compensation(job)

        ev_parts: List[str] = []
        dept = str(job.get("department") or "").strip()
        team = str(job.get("team") or "").strip()
        if dept:
            ev_parts.append(f"Department: {dept}")
        if team:
            ev_parts.append(f"Team: {team}")

        return RawSourceRecord(
            channel="official_ashby",
            source_external_id=f"{self.slug}:{raw_id}",
            source_url=source_url,
            company_name=self.company_name,
            job_title=title,
            clean_full_jd=full_jd,
            city=location,
            employment_type=emp_type,
            team=team,
            employment_type_raw=str(job.get("employmentType") or ""),
            salary_text=salary_text,
            language=detect_language(f"{title}\n{full_jd}"),
            published_at=pub_iso,
            apply_method="portal",
            apply_target=source_url,
            extra_evidence=" | ".join(ev_parts),
            channel_priority=40,
        )

    def collect(self, profile: M0Config, **kwargs: Any) -> CollectorResult:
        """Fetch all listed jobs from a public Ashby board in one JSON request."""
        with collector_http(self._opener_factory) as (_, opener):
            return self._collect(opener)

    def _collect(self, opener) -> CollectorResult:
        try:
            resp = read_json_url(
                opener,
                self.endpoint_url,
                headers={"Referer": f"https://jobs.ashbyhq.com/{self.board_name}"},
                timeout=self.timeout,
            )
            check_access(resp)
            if not isinstance(resp, dict):
                raise ValueError("Ashby job board endpoint returned non-object JSON")
        except Exception as exc:
            reason, paused = request_failure(exc)
            return CollectorResult(self.channel_name, "paused_risk" if paused else "failed",
                                   error_summary=f"公开职位列表: {reason}")

        jobs = resp.get("jobs")
        if not isinstance(jobs, list):
            return CollectorResult(self.channel_name, "failed", error_summary="缺少 jobs 列表")

        records: List[RawSourceRecord] = []
        seen_ids: Set[str] = set()
        for job in jobs:
            if not isinstance(job, dict):
                continue
            rec = self._parse_job(job)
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
                  "endpoint": self.endpoint_url, "total_jobs": len(jobs)},
        )
