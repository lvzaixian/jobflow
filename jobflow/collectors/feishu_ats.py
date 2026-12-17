from __future__ import annotations

"""Feishu ATS (招聘) shared collector covering ByteDance, MiniMax, Dewu, NIO, XPeng, Insta360, BambuLab."""

import http.cookiejar
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
import urllib.parse
import urllib.request
from urllib.error import HTTPError

from .base import (
    DEFAULT_USER_AGENT,
    BaseCollector, HttpSession,
    infer_employment_type, coverage_totals, page_coverage,
    collector_http,
    official_page_limit,
    polite_delay,
    read_json_url,
)
from .official_detail import AccessPaused, DetailRequests, check_access, jd_text
from .workday import html_to_text
from ..m0 import M0Config
from ..models import CollectorResult, RawSourceRecord
from ..normalize import clean_text, detect_language, normalize_city_tokens, parse_datetime_iso


HTML_ACCEPT_HEADER = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

OpenerFactory = Callable[[], Tuple[http.cookiejar.CookieJar, urllib.request.OpenerDirector]]

# Feishu public ATS location codes, verified against /api/v1/config/location/nodes/.
FEISHU_CITY_CODES = {
    "上海": "CT_125", "北京": "CT_11", "深圳": "CT_128", "杭州": "CT_52",
    "广州": "CT_45", "成都": "CT_22", "南京": "CT_107", "苏州": "CT_199",
    "武汉": "CT_154",
}


def _location_nodes(value: Any):
    if isinstance(value, list):
        for child in value:
            yield from _location_nodes(child)
    elif isinstance(value, dict):
        yield value
        for key, child in value.items():
            if key in {"data", "children", "filters", "options", "items"} or "city" in key or "location" in key:
                yield from _location_nodes(child)


def _codes_by_city(response: Any) -> Dict[str, str]:
    codes = {}
    for node in _location_nodes(response):
        if node.get("location_type") not in (None, 3, "3", "city"):
            continue
        code = node.get("location_code") or node.get("code") or node.get("value") or node.get("id")
        if not isinstance(code, (str, int)) or not str(code).strip():
            continue
        name = node.get("name") or node.get("city_name") or node.get("label") or node.get("i18n_name")
        if not name:
            name = node.get("en_name")
        if isinstance(name, str):
            for city in normalize_city_tokens(name):
                codes.setdefault(city, str(code).strip())
    return codes


def _infer_feishu_employment_type(
    title: str,
    item: Dict[str, Any],
    portal_type: int,
    website_path: str,
) -> str:
    """Infer conservative employment_type from Feishu ATS post metadata."""
    recruit = item.get("recruit_type") or {}
    recruit_parts: List[str] = []
    if isinstance(recruit, dict):
        for key in ("name", "en_name", "i18n_name"):
            val = recruit.get(key)
            if val:
                recruit_parts.append(str(val))
        parent = recruit.get("parent")
        if isinstance(parent, dict):
            for key in ("name", "en_name"):
                val = parent.get(key)
                if val:
                    recruit_parts.append(str(val))
    elif isinstance(recruit, str):
        recruit_parts.append(recruit)

    return infer_employment_type(title, " ".join(recruit_parts))


def _extract_feishu_cities(item: Dict[str, Any]) -> str:
    """Extract comma-separated unique city names from Feishu ATS job_post item."""
    cities: List[str] = []
    raw_list = item.get("city_list") or []
    if isinstance(raw_list, list):
        for c in raw_list:
            if isinstance(c, dict):
                name = str(c.get("name") or c.get("en_name") or "").strip()
            else:
                name = str(c or "").strip()
            if name and name not in cities:
                cities.append(name)

    if not cities:
        city_info = item.get("city_info")
        if isinstance(city_info, dict):
            name = str(city_info.get("name") or city_info.get("en_name") or "").strip()
            if name:
                cities.append(name)
        elif isinstance(city_info, str) and city_info.strip():
            cities.append(city_info.strip())

    return ",".join(cities)


def _merge_feishu_jd(description: str, requirement: str) -> str:
    """Combine Feishu description and requirement into full un-truncated JD text."""
    desc = html_to_text(description)
    req = html_to_text(requirement)
    parts: List[str] = []
    if desc:
        parts.append(desc)
    if req:
        req_headers = ("任职要求", "职位要求", "岗位要求", "requirements", "qualifications")
        if req.lower().startswith(req_headers):
            parts.append(req)
        else:
            parts.append(f"职位要求\n{req}")
    return clean_text("\n\n".join(parts))


class FeishuAtsCollector(BaseCollector):
    """Shared collector for Feishu ATS portals (*.jobs.feishu.cn, jobs.bytedance.com, campus.dewu.com)."""

    known_id_channel = "official_feishu"

    def __init__(
        self,
        *,
        slug: str,
        company_name: str,
        origin: str,
        portal_url: str,
        website_path: str,
        portal_type: int = 3,
        page_size: int = 20,
        delay_range: Tuple[float, float] = (0.2, 0.2),
        timeout: float = 15.0,
        opener_factory: Optional[OpenerFactory] = None,
    ) -> None:
        self.slug = str(slug).strip()
        self.company_name = str(company_name).strip()
        self.origin = str(origin).strip().rstrip("/")
        self.portal_url = str(portal_url).strip()
        self.website_path = str(website_path).strip().strip("/")
        self.portal_type = int(portal_type)
        self.page_size = max(1, int(page_size))
        self.delay_range = (float(delay_range[0]), float(delay_range[1]))
        self.timeout = float(timeout)
        self._opener_factory = opener_factory
        self.channel_name = f"official:{self.slug}"

    @classmethod
    def from_registry_entry(cls, entry: Dict[str, Any], **kwargs: Any) -> FeishuAtsCollector:
        return cls(
            slug=str(entry["slug"]),
            company_name=str(entry["company_name"]),
            origin=str(entry["origin"]),
            portal_url=str(entry["portal_url"]),
            website_path=str(entry["website_path"]),
            portal_type=int(entry.get("portal_type", 3)),
            **kwargs,
        )

    def _handshake(
        self,
        jar: http.cookiejar.CookieJar,
        opener: urllib.request.OpenerDirector,
        delay: Optional[Tuple[float, float]] = None,
    ) -> Tuple[str, str, str]:
        """Step 1 & 2: GET portal_url (with text/html Accept) and POST /api/v1/csrf/token."""
        portal_req = urllib.request.Request(
            self.portal_url,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": HTML_ACCEPT_HEADER,
            },
            method="GET",
        )
        final_url = self.portal_url
        with opener.open(portal_req, timeout=self.timeout) as resp:
            page = resp.read()
            geturl = getattr(resp, "geturl", None)
            if callable(geturl):
                cand = str(geturl() or "").strip()
                if cand.startswith(("http://", "https://")):
                    final_url = cand

        if self.slug == "dewu":
            title = re.search(r"<title[^>]*>(.*?)</title>", page.decode("utf-8", errors="replace"), re.I | re.S)
            if (re.search(r"/(login|captcha|verify)(/|$)", urllib.parse.urlsplit(final_url).path, re.I)
                    or title and re.search(r"验证|登录|captcha|verification", title.group(1), re.I)):
                raise AccessPaused("官网要求登录或验证")
            polite_delay(*(delay or self.delay_range))

        parts = urllib.parse.urlsplit(final_url)
        resolved_origin = (
            f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else self.origin
        )

        csrf_url = f"{resolved_origin}/api/v1/csrf/token"
        csrf_resp = read_json_url(
            opener,
            csrf_url,
            json_body={},
            headers={
                "website-path": self.website_path,
                "Referer": final_url,
                "Origin": resolved_origin,
            },
            timeout=self.timeout,
        )
        check_access(csrf_resp)
        if isinstance(csrf_resp, dict) and csrf_resp.get("code") not in (None, 0):
            raise RuntimeError(
                f"CSRF token API returned code={csrf_resp.get('code')}: "
                f"{csrf_resp.get('msg') or csrf_resp.get('message') or ''}"
            )

        token = ""
        if isinstance(csrf_resp, dict):
            data = csrf_resp.get("data")
            if isinstance(data, dict):
                token = str(data.get("token") or "").strip()
            elif isinstance(data, str):
                token = data.strip()
            if not token:
                token = str(csrf_resp.get("token") or "").strip()

        if not token:
            for cookie in jar:
                if cookie.name == "atsx-csrf-token" and cookie.value:
                    token = urllib.parse.unquote(cookie.value).strip()
                    break

        if not token:
            raise RuntimeError(f"Missing CSRF token from {csrf_url}")

        return resolved_origin, final_url, token

    def _resolve_location_codes(
        self,
        opener: urllib.request.OpenerDirector,
        cities: Sequence[str],
        *,
        origin: str,
        referer: str,
        csrf_token: str,
    ) -> List[str]:
        wanted = list(dict.fromkeys(city for name in cities for city in normalize_city_tokens(name)))
        wanted = [city for city in wanted if city != "远程"]
        if not wanted:
            return []
        headers = {
            "x-csrf-token": csrf_token,
            "website-path": self.website_path,
            "Referer": referer,
            "Origin": origin,
        }
        codes = {}
        # Different ATS installations expose the filters under either route.
        endpoints = (
            ("search/job/filters", {"portal_type": self.portal_type, "portal_entrance": 1}),
            (f"config/job/filters/{self.portal_type}", None),
        )
        for path, body in endpoints:
            try:
                response = read_json_url(
                    opener, f"{origin}/api/v1/{path}",
                    json_body=body, headers=headers, timeout=self.timeout,
                )
                check_access(response)
            except HTTPError as exc:
                if exc.code in (401, 403, 429):
                    raise AccessPaused(f"HTTP {exc.code} 访问受限") from exc
                continue
            except (OSError, ValueError):
                continue
            if isinstance(response, dict) and response.get("code") not in (None, 0, "0"):
                continue
            codes = _codes_by_city(response)
            if codes:
                break

        # A filter that omits any requested city can silently hide relevant postings.
        resolved = [codes.get(city) or FEISHU_CITY_CODES.get(city) for city in wanted]
        return list(dict.fromkeys(resolved)) if all(resolved) else []

    def _search_page(
        self,
        opener: urllib.request.OpenerDirector,
        *,
        origin: str,
        referer: str,
        csrf_token: str,
        keyword: str,
        offset: int,
        portal_type: int,
        location_codes: Sequence[str],
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        search_url = f"{origin}/api/v1/search/job/posts"
        body = {
            "keyword": keyword,
            "limit": self.page_size,
            "offset": offset,
            "job_category_id_list": [],
            "location_code_list": list(location_codes),
            "subject_id_list": [],
            "recruitment_id_list": [],
            "portal_type": portal_type,
            "portal_entrance": 1,
        }
        resp = read_json_url(
            opener,
            search_url,
            json_body=body,
            headers={
                "x-csrf-token": csrf_token,
                "website-path": self.website_path,
                "Referer": referer,
                "Origin": origin,
            },
            timeout=self.timeout,
        )
        check_access(resp)
        if not isinstance(resp, dict):
            raise ValueError(f"Unexpected non-dict response from {search_url}")
        if resp.get("code") not in (None, 0):
            raise RuntimeError(
                f"Feishu search returned code={resp.get('code')}: "
                f"{resp.get('msg') or resp.get('message') or ''}"
            )

        data = resp.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("job_post_list"), list):
            raise ValueError("缺少 job_post_list")
        posts = data["job_post_list"]
        raw_count = data.get("count")
        total_count = int(raw_count) if isinstance(raw_count, (int, float)) else None
        return posts, total_count

    def _parse_post(
        self,
        item: Dict[str, Any],
        *,
        origin: str,
        portal_type: int,
    ) -> Optional[RawSourceRecord]:
        raw_id = str(item.get("id") or item.get("code") or "").strip()
        if not raw_id:
            return None
        title = clean_text(str(item.get("title") or ""))
        if not title:
            return None

        description = jd_text(item.get("description"), title)
        requirement = jd_text(item.get("requirement"), title)
        full_jd = _merge_feishu_jd(description, requirement)

        city_str = _extract_feishu_cities(item)
        pub_iso = parse_datetime_iso(item.get("publish_time"))
        detail_url = f"{origin}/{self.website_path}/position/{raw_id}/detail"
        emp_type = _infer_feishu_employment_type(title, item, portal_type, self.website_path)

        return RawSourceRecord(
            channel="official_feishu",
            source_external_id=f"{self.slug}:{raw_id}",
            source_url=detail_url,
            company_name=self.company_name,
            job_title=title,
            clean_full_jd=full_jd,
            city=city_str,
            employment_type=emp_type,
            employment_type_raw=str(item.get("recruit_type") or ""),
            requisition_id=str(item.get("code") or ""),
            team=str(item.get("team") or ""),
            eligibility=clean_text(requirement),
            language=detect_language(f"{title}\n{full_jd}"),
            published_at=pub_iso,
            apply_method="portal",
            apply_target=detail_url,
            channel_priority=40,
        )

    def _enrich_detail(self, opener: urllib.request.OpenerDirector, details: DetailRequests,
                       rec: RawSourceRecord, post: Dict[str, Any], origin: str, portal_type: int) -> None:
        description = jd_text(post.get("description"), rec.job_title)
        if len(rec.clean_full_jd) >= 80 and description and rec.eligibility:
            return
        raw_id = urllib.parse.quote(rec.source_external_id.split(":", 1)[1], safe="")
        url = f"{origin}/api/v1/job/posts/{raw_id}?portal_type={portal_type}&with_recommend=false"
        detail = details.fetch(rec, lambda: read_json_url(
            opener, url, headers={"website-path": self.website_path, "Referer": rec.source_url},
            timeout=self.timeout,
        ), key="job_post_detail")
        if detail is None:
            return
        description = jd_text(detail.get("description"), rec.job_title) or description
        rec.eligibility = jd_text(detail.get("requirement"), rec.job_title) or rec.eligibility
        rec.clean_full_jd = _merge_feishu_jd(description, rec.eligibility)
        rec.requisition_id = str(detail.get("code") or rec.requisition_id)
        rec.language = detect_language(f"{rec.job_title}\n{rec.clean_full_jd}")
        if not description or not rec.eligibility:
            details.errors.append(f"{rec.source_external_id}: 官网缺少职责或任职要求")

    def _resolve_keywords(
        self,
        profile: M0Config,
        keywords_override: Optional[Sequence[str]],
    ) -> List[str]:
        if keywords_override is not None:
            cleaned = [str(k).strip() for k in keywords_override if str(k).strip()]
            return cleaned or [""]
        kws = profile.effective_keywords("official")
        return kws or [""]

    def collect(self, profile: M0Config, **kwargs: Any) -> CollectorResult:
        """Fetch postings across configured keywords with CSRF handshake and portal_type fallback."""
        delay = kwargs.get("delay_range", self.delay_range)
        with collector_http(self._opener_factory, min_interval_s=float(delay[0])) as (jar, opener):
            if isinstance(opener, HttpSession):
                delay = (0.0, 0.0)
            return self._collect(profile, jar, opener, **(kwargs | {"delay_range": delay}))

    def _collect(self, profile: M0Config, jar, opener, **kwargs: Any) -> CollectorResult:
        remaining_pages = official_page_limit(profile, kwargs.get("max_pages"))

        delay = kwargs.get("delay_range", self.delay_range)
        delay_min, delay_max = float(delay[0]), float(delay[1])
        keywords = self._resolve_keywords(profile, kwargs.get("keywords"))

        start = kwargs.get("start_query_index", 0) % len(keywords)
        keywords = keywords[start:] + keywords[:start]
        next_query_idx = start
        errors: List[str] = []
        details = DetailRequests(set(kwargs.get("known_external_ids") or ()),
                                 int(kwargs.get("max_detail_fetches", 40)), (delay_min, delay_max), errors)
        try:
            resolved_origin, final_url, csrf_token = self._handshake(jar, opener, (delay_min, delay_max))
            location_codes = self._resolve_location_codes(
                opener, profile.collect.cities, origin=resolved_origin,
                referer=final_url, csrf_token=csrf_token,
            )
        except Exception as exc:
            details.failed("官网初始化失败", exc)
            return CollectorResult(
                channel=self.channel_name,
                status="paused_risk" if details.paused else "failed",
                error_summary=errors[0],
            )

        records: List[RawSourceRecord] = []
        seen_ids: Set[str] = set()
        coverage = []
        effective_portal_types: Dict[str, int] = {}

        for kw_idx, kw in enumerate(keywords):
            if not remaining_pages:
                errors.append("已达公司分页上限，尚有关键词待采")
                break
            query_budget = max(1, remaining_pages // (len(keywords) - kw_idx))
            in_query = 0
            if kw_idx > 0 or self.slug == "dewu":
                polite_delay(delay_min, delay_max)
            active_portal_type = self.portal_type
            fetched_for_kw = 0
            expected = None
            pages = 0
            capped = False

            for page_idx in range(query_budget):
                offset = page_idx * self.page_size
                if page_idx > 0:
                    polite_delay(delay_min, delay_max)

                try:
                    remaining_pages -= 1
                    in_query += 1
                    posts, total_count = self._search_page(
                        opener,
                        origin=resolved_origin,
                        referer=final_url,
                        csrf_token=csrf_token,
                        keyword=kw,
                        offset=offset,
                        portal_type=active_portal_type,
                        location_codes=location_codes,
                    )
                    pages += 1
                    if page_idx == 0 and not posts and active_portal_type == 3 and query_budget > 1:
                        active_portal_type = 2
                        polite_delay(delay_min, delay_max)
                        remaining_pages -= 1
                        in_query += 1
                        posts, total_count = self._search_page(
                            opener,
                            origin=resolved_origin,
                            referer=final_url,
                            csrf_token=csrf_token,
                            keyword=kw,
                            offset=0,
                            portal_type=active_portal_type,
                            location_codes=location_codes,
                        )
                        pages += 1
                except Exception as exc:
                    details.failed(f"page={page_idx + 1}", exc)
                    break

                effective_portal_types[kw] = active_portal_type
                expected = total_count or expected
                capped = in_query >= query_budget and len(posts) >= self.page_size
                if not posts:
                    break

                fetched_for_kw += len(posts)
                for post in posts:
                    if not isinstance(post, dict):
                        continue
                    rec = self._parse_post(
                        post,
                        origin=resolved_origin,
                        portal_type=active_portal_type,
                    )
                    if rec is None or rec.source_external_id in seen_ids:
                        continue
                    seen_ids.add(rec.source_external_id)
                    self._enrich_detail(opener, details, rec, post, resolved_origin, active_portal_type)
                    records.append(rec)

                if details.paused or in_query >= query_budget:
                    break
                if total_count is not None and total_count > 0:
                    if fetched_for_kw >= total_count:
                        break
                elif len(posts) < self.page_size:
                    break

            if pages:
                next_query_idx = (start + kw_idx + 1) % len(keywords)
            page_coverage(coverage, kw, pages, fetched_for_kw, expected, capped, errors)
            if details.paused:
                break

        if details.paused:
            status = "paused_risk"
        elif errors and (records or any(entry["pages_checked"] for entry in coverage)):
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
                "scope": "含校招入口，覆盖受门户限制" if 3 in effective_portal_types.values() else "所选招聘门户",
                "origin": resolved_origin,
                "website_path": self.website_path,
                "keywords": keywords,
                "next_query_idx": next_query_idx,
                "coverage_complete": len(coverage) == len(keywords) and not errors and not details.paused,
                "location_code_list": location_codes,
                "portal_types_used": effective_portal_types,
                **details.meta(),
            },
        )

