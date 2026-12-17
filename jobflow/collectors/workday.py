from __future__ import annotations

"""Workday CXS shared collector covering NVIDIA, Intel, eBay, Salesforce, and Adobe China."""

import html
from html.parser import HTMLParser
import http.cookiejar
import json
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import urllib.request

from .base import (
    DEFAULT_USER_AGENT, BaseCollector, HttpSession, coverage_totals, infer_employment_type, collector_http,
    official_page_limit, page_coverage, polite_delay, read_json_url,
)
from .official_detail import check_access, request_failure
from ..m0 import M0Config
from ..models import CollectorResult, RawSourceRecord
from ..normalize import clean_text, detect_language, has_jd, parse_datetime_iso


OpenerFactory = Callable[[], Tuple[http.cookiejar.CookieJar, urllib.request.OpenerDirector]]

_ESCAPED_HTML_TAG_RE = re.compile(
    r"&lt;/?(?:p|div|ul|ol|li|br|h[1-6]|span|strong|b|em|i|a|table|tr|td|th|section|article)\b",
    re.IGNORECASE,
)
_RAW_HTML_TAG_RE = re.compile(
    r"</?(?:p|div|ul|ol|li|br|h[1-6]|span|strong|b|em|i|a|table|tr|td|th|section|article)\b[^>]*>",
    re.IGNORECASE,
)
_ANY_TAG_RE = re.compile(r"<[a-zA-Z/][^>]*>")
_HAN_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")


class _PlainTextHTMLParser(HTMLParser):
    """Stdlib HTML-to-plain-text parser preserving paragraph breaks and bullet lists."""

    _BLOCK_TAGS = {
        "p", "div", "section", "article", "header", "footer", "main", "aside",
        "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "tr", "blockquote", "pre",
    }
    _SKIP_TAGS = {"script", "style", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: List[str] = []
        self._skip_depth = 0
        self._li_depth = 0

    def _ensure_newline(self, count: int = 1) -> None:
        if not self._chunks:
            return
        trailing = 0
        for chunk in reversed(self._chunks):
            for ch in reversed(chunk):
                if ch == "\n":
                    trailing += 1
                else:
                    break
            else:
                continue
            break
        if trailing < count:
            self._chunks.append("\n" * (count - trailing))

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "br":
            self._chunks.append("\n")
        elif t == "li":
            self._li_depth += 1
            self._ensure_newline(1)
            self._chunks.append("- ")
        elif t in self._BLOCK_TAGS:
            if t in ("p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol") and self._li_depth == 0:
                self._ensure_newline(2)
            else:
                self._ensure_newline(1)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "li":
            if self._li_depth > 0:
                self._li_depth -= 1
            self._ensure_newline(1)
        elif t in ("td", "th"):
            self._chunks.append(" ")
        elif t in self._BLOCK_TAGS:
            if t in ("ul", "ol") and self._li_depth == 0:
                self._ensure_newline(2)
            else:
                self._ensure_newline(1)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag.lower() == "br" and self._skip_depth == 0:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        collapsed = re.sub(r"[ \t\r\n]+", " ", data)
        self._chunks.append(collapsed)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        raw = re.sub(r"[ \t]*\n[ \t]*", "\n", raw)
        # Collapse "- \nItem" produced by <li><p>Item</p></li> or <li><div>Item</div></li>
        raw = re.sub(r"(?m)^-\s*\n+", "- ", raw)
        raw = re.sub(r"(?m)^-\s*$", "", raw)
        return clean_text(raw)


def html_to_text(raw_html: str) -> str:
    """Convert HTML (including Greenhouse HTML-escaped markup) into clean plain text with newlines/bullets."""
    if not raw_html:
        return ""
    text = str(raw_html)
    # Greenhouse API commonly returns HTML-escaped tags such as &lt;p&gt;...&lt;/p&gt;
    if _ESCAPED_HTML_TAG_RE.search(text) and not _RAW_HTML_TAG_RE.search(text):
        text = html.unescape(text)
    if not _ANY_TAG_RE.search(text):
        return clean_text(html.unescape(text))
    parser = _PlainTextHTMLParser()
    parser.feed(text)
    parser.close()
    return parser.get_text()


def _infer_workday_employment_type(title: str, time_type: str = "") -> str:
    return infer_employment_type(title, time_type)


def _extract_workday_location(info: Dict[str, Any], fallback: str = "") -> str:
    locs: List[str] = []
    primary = info.get("location")
    if isinstance(primary, str) and primary.strip():
        locs.append(primary.strip())
    elif isinstance(primary, dict):
        name = str(primary.get("descriptor") or primary.get("name") or "").strip()
        if name:
            locs.append(name)

    add_locs = info.get("additionalLocations") or []
    if isinstance(add_locs, list):
        for item in add_locs:
            name = ""
            if isinstance(item, str):
                name = item.strip()
            elif isinstance(item, dict):
                name = str(item.get("descriptor") or item.get("name") or "").strip()
            if name and name not in locs:
                locs.append(name)

    if not locs and fallback:
        locs.append(fallback.strip())
    return ",".join(locs)


def _fallback_workday_id(posting: Dict[str, Any], external_path: str) -> str:
    bullets = posting.get("bulletFields") or []
    if isinstance(bullets, list) and bullets:
        first = str(bullets[0] or "").strip()
        if first:
            return first
    if external_path:
        seg = external_path.rstrip("/").rsplit("/", 1)[-1].strip()
        if seg:
            return seg
    return ""


def public_posting_detail(page: str, req_id: str) -> Dict[str, Any]:
    """Read the employer's public JobPosting only for the requested requisition."""
    for raw in re.findall(r"<script\b[^>]*application/ld\+json[^>]*>(.*?)</script>", page, re.S | re.I):
        try:
            post = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(post, dict) or post.get("@type") != "JobPosting":
            continue
        identity = post.get("identifier")
        if not req_id or not isinstance(identity, dict) or identity.get("value") != req_id:
            continue
        title, body = post.get("title"), post.get("description")
        if not isinstance(title, str) or not isinstance(body, str) or not has_jd(title, html_to_text(body)):
            continue
        loc = post.get("jobLocation")
        places = [p["address"].get("addressLocality") for p in (loc if isinstance(loc, list) else [loc])
                  if isinstance(p, dict) and isinstance(p.get("address"), dict)]
        return {"public_page": True, "jobPostingInfo": dict(jobReqId=req_id, title=title, jobDescription=body,
                                       startDate=post.get("datePosted"), timeType=post.get("employmentType"),
                                       additionalLocations=places)}
    raise ValueError("公开详情页未找到同一招聘编号的岗位原文")


class WorkdayCollector(BaseCollector):
    """Shared collector for Workday CXS job portals."""

    known_id_channel: str = "official_workday"
    retry_missing_details = True

    def __init__(
        self,
        *,
        slug: str,
        company_name: str,
        host: str,
        org: str,
        site: str,
        default_query: str = "",
        page_size: int = 20,
        max_detail_fetches: int = 40,
        delay_range: Tuple[float, float] = (0.2, 0.2),
        timeout: float = 15.0,
        opener_factory: Optional[OpenerFactory] = None,
    ) -> None:
        self.slug = str(slug).strip()
        self.company_name = str(company_name).strip()
        self.host = str(host).strip().rstrip("/")
        self.org = str(org).strip().strip("/")
        self.site = str(site).strip().strip("/")
        self.default_query = str(default_query or "").strip()
        self.page_size = max(1, int(page_size))
        self.max_detail_fetches = max(0, int(max_detail_fetches))
        self.delay_range = (float(delay_range[0]), float(delay_range[1]))
        self.timeout = float(timeout)
        self._opener_factory = opener_factory
        self.channel_name = f"official:{self.slug}"

    @classmethod
    def from_registry_entry(cls, entry: Dict[str, Any], **kwargs: Any) -> WorkdayCollector:
        kwargs.setdefault("default_query", entry.get("default_query", ""))
        return cls(
            slug=str(entry["slug"]),
            company_name=str(entry["company_name"]),
            host=str(entry["host"]),
            org=str(entry["org"]),
            site=str(entry["site"]),
            **kwargs,
        )

    @property
    def jobs_endpoint(self) -> str:
        return f"{self.host}/wday/cxs/{self.org}/{self.site}/jobs"

    def detail_endpoint(self, external_path: str) -> str:
        path = "/" + external_path.lstrip("/")
        return f"{self.host}/wday/cxs/{self.org}/{self.site}{path}"

    def _resolve_queries(self, profile: M0Config) -> List[str]:
        configured = [query.strip() for query in profile.effective_keywords("en") if query.strip()]
        return list(dict.fromkeys(query for query in configured or [self.default_query] if not _HAN_RE.search(query)))

    def _build_record_from_detail(
        self,
        posting: Dict[str, Any],
        detail_resp: Optional[Dict[str, Any]],
        *,
        skip_detail_refresh: bool = False,
    ) -> Optional[RawSourceRecord]:
        external_path = str(posting.get("externalPath") or "").strip()
        info = (detail_resp.get("jobPostingInfo") or {}) if isinstance(detail_resp, dict) else {}
        if not isinstance(info, dict):
            info = {}

        title = clean_text(str(info.get("title") or posting.get("title") or ""))
        if not title:
            return None

        raw_job_id = str(
            info.get("jobReqId")
            or info.get("id")
            or _fallback_workday_id(posting, external_path)
            or ""
        ).strip()
        if not raw_job_id:
            return None

        fallback_url = (
            f"{self.host}/{self.site}/{external_path.lstrip('/')}"
            if external_path
            else f"{self.host}/{self.site}"
        )
        source_url = str(info.get("externalUrl") or fallback_url).strip()

        raw_desc = str(info.get("jobDescription") or "")
        clean_full_jd = html_to_text(raw_desc)
        if not has_jd(title, clean_full_jd):
            clean_full_jd = ""

        listed = str(posting.get("locationsText") or "").strip()
        location = _extract_workday_location(info, listed)
        tags = []
        if detail_resp and detail_resp.get("public_page"):
            count = re.fullmatch(r"(\d+)\s+Locations?", listed, re.I)
            if count and int(count[1]) > len(info.get("additionalLocations") or []):
                tags.append("其他地点待核")
            elif listed and not count:
                # Public structured data may name a district while the listing supplies the city.
                location = listed
        pub_iso = parse_datetime_iso(info.get("startDate"))
        if pub_iso is None:
            pub_iso = parse_datetime_iso(posting.get("postedOn"))

        emp_type = _infer_workday_employment_type(title, str(info.get("timeType") or ""))

        return RawSourceRecord(
            channel="official_workday",
            source_external_id=f"{self.slug}:{raw_job_id}",
            source_url=source_url,
            company_name=self.company_name,
            job_title=title,
            clean_full_jd=clean_full_jd,
            city=location,
            employment_type=emp_type,
            employment_type_raw=str(info.get("timeType") or ""),
            requisition_id=str(info.get("jobReqId") or posting.get("jobReqId") or ""),
            team=str(info.get("team") or ""),
            language=detect_language(f"{title}\n{clean_full_jd}"),
            published_at=pub_iso,
            apply_method="portal",
            apply_target=source_url,
            channel_priority=40,
            extra_tags=tags,
            skip_detail_refresh=skip_detail_refresh,
        )

    def collect(self, profile: M0Config, **kwargs: Any) -> CollectorResult:
        """Query Workday CXS jobs endpoint and enrich postings via detail endpoint."""
        delay = kwargs.get("delay_range", self.delay_range)
        with collector_http(self._opener_factory, min_interval_s=float(delay[0])) as (_, opener):
            if isinstance(opener, HttpSession):
                delay = (0.0, 0.0)
            return self._collect(profile, opener, **(kwargs | {"delay_range": delay}))

    def _collect(self, profile: M0Config, opener, **kwargs: Any) -> CollectorResult:
        remaining_pages = official_page_limit(profile, kwargs.get("max_pages"))

        max_details = kwargs.get("max_detail_fetches", self.max_detail_fetches)
        detail_cap: Optional[int] = None if max_details is None else max(0, int(max_details))

        delay = kwargs.get("delay_range", self.delay_range)
        delay_min, delay_max = float(delay[0]), float(delay[1])
        queries = self._resolve_queries(profile)
        if not queries:
            return CollectorResult(self.channel_name, "skipped", error_summary="Workday 需要英文搜索词")
        known_ids: Set[str] = {str(x) for x in (kwargs.get("known_external_ids") or ()) if x}
        retry_ids = set(kwargs.get("missing_external_ids") or ())
        known_ids.difference_update(retry_ids)

        base_headers = {
            "Origin": self.host,
            "Referer": f"{self.host}/{self.site}",
        }

        records: List[RawSourceRecord] = []
        seen_paths: Set[str] = set()
        seen_ids: Set[str] = set()
        errors: List[str] = []
        coverage = []
        detail_fetches_done = 0
        detail_skipped_known = 0
        paused = False

        for q_idx, query in enumerate(queries):
            if not remaining_pages:
                errors.append("已达公司分页上限，尚有关键词待采")
                break
            query_budget = max(1, remaining_pages // (len(queries) - q_idx))
            if q_idx > 0:
                polite_delay(delay_min, delay_max)
            total_expected = 0
            fetched_for_q = 0
            expected = None
            pages = 0
            capped = False

            for page_idx in range(query_budget):
                remaining_pages -= 1
                offset = page_idx * self.page_size
                if page_idx > 0:
                    polite_delay(delay_min, delay_max)

                payload = {
                    "appliedFacets": {},
                    "limit": self.page_size,
                    "offset": offset,
                    "searchText": query,
                }
                try:
                    resp = read_json_url(
                        opener,
                        self.jobs_endpoint,
                        json_body=payload,
                        headers=base_headers,
                        timeout=self.timeout,
                    )
                    check_access(resp)
                    if not isinstance(resp, dict):
                        raise ValueError("Workday jobs endpoint returned non-object JSON")
                except Exception as exc:
                    reason, paused = request_failure(exc)
                    errors.append(f"query={query!r} page={page_idx + 1}: {reason}")
                    break

                if page_idx == 0 and isinstance(resp.get("total"), (int, float)):
                    total_expected = int(resp["total"])

                postings = resp.get("jobPostings")
                if not isinstance(postings, list):
                    errors.append("缺少 jobPostings")
                    break
                pages += 1
                expected = total_expected or expected
                capped = page_idx + 1 == query_budget and len(postings) >= self.page_size
                if not postings:
                    break

                fetched_for_q += len(postings)
                for posting in postings:
                    if not isinstance(posting, dict):
                        continue
                    ext_path = str(posting.get("externalPath") or "").strip()
                    dedup_key = ext_path or _fallback_workday_id(posting, ext_path) or str(posting.get("title") or "")
                    if not dedup_key or dedup_key in seen_paths:
                        continue
                    seen_paths.add(dedup_key)

                    fallback_id = _fallback_workday_id(posting, ext_path)
                    candidate_ext_id = f"{self.slug}:{fallback_id}" if fallback_id else ""
                    is_known_skip = bool(candidate_ext_id and candidate_ext_id in known_ids)

                    detail_resp: Optional[Dict[str, Any]] = None
                    if is_known_skip:
                        detail_skipped_known += 1
                    elif (
                        ext_path
                        and not paused
                        and (detail_cap is None or detail_fetches_done < detail_cap)
                    ):
                        detail_fetches_done += 1
                        polite_delay(delay_min, delay_max)
                        try:
                            if candidate_ext_id in retry_ids:
                                # One request per detail, on a subsequent collection only.
                                url = f"{self.host}/{self.site}/{ext_path.lstrip('/')}"
                                request = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
                                with opener.open(request, timeout=self.timeout) as response:
                                    raw_detail = public_posting_detail(response.read().decode("utf-8"), fallback_id)
                            else:
                                raw_detail = read_json_url(
                                    opener,
                                    self.detail_endpoint(ext_path),
                                    headers={"Referer": f"{self.host}/{self.site}"},
                                    timeout=self.timeout,
                                )
                            check_access(raw_detail)
                            if isinstance(raw_detail, dict):
                                detail_resp = raw_detail
                            else:
                                errors.append(f"detail {ext_path}: non-object JSON")
                        except Exception as exc:
                            reason, paused = request_failure(exc)
                            errors.append(f"detail {ext_path}: {reason}")

                    rec = self._build_record_from_detail(
                        posting,
                        detail_resp,
                        skip_detail_refresh=is_known_skip,
                    )
                    if rec is None or rec.source_external_id in seen_ids:
                        continue
                    if not rec.clean_full_jd and not is_known_skip and not errors:
                        errors.append("部分岗位仅取得列表信息，待补原文")
                    seen_ids.add(rec.source_external_id)
                    records.append(rec)

                if paused:
                    break
                if total_expected > 0:
                    if fetched_for_q >= total_expected:
                        break
                elif len(postings) < self.page_size:
                    break

            page_coverage(coverage, query, pages, fetched_for_q, expected, capped, errors)
            if paused:
                break

        if paused:
            status = "paused_risk"
        elif errors and records:
            status = "partial"
        elif errors and not records:
            status = "failed"
        else:
            status = "success"

        return CollectorResult(
            channel=self.channel_name,
            status=status,
            records=records,
            error_summary="; ".join(errors),
            meta={
                **coverage_totals(coverage, len(records)),
                "detail_fetches": detail_fetches_done,
                "detail_skipped_known": detail_skipped_known,
            },
        )
