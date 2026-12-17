from __future__ import annotations

"""Direct public JSON adapters for 8 verified portals: Xiaohongshu, Meituan, Baidu, Bilibili, Kuaishou, miHoYo, Tencent, Amazon CN."""

import http.cookiejar
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple
import urllib.parse
import urllib.request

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

SUPPORTED_DIRECT_KINDS: Tuple[str, ...] = (
    "xiaohongshu",
    "meituan",
    "baidu",
    "bilibili",
    "kuaishou",
    "mihoyo",
    "tencent",
    "amazon_cn",
    "amd_cn",
)

DEFAULT_ENDPOINTS: Dict[str, Dict[str, str]] = {
    "xiaohongshu": {
        "list_url": "https://job.xiaohongshu.com/websiterecruit/position/pageQueryPosition",
    },
    "meituan": {
        "list_url": "https://zhaopin.meituan.com/api/official/job/getJobList",
    },
    "baidu": {
        "list_url": "https://talent.baidu.com/httservice/getPostListNew",
    },
    "bilibili": {
        "portal_url": "https://jobs.bilibili.com/campus/positions",
        "csrf_url": "https://jobs.bilibili.com/api/auth/v1/csrf/token",
        "list_url": "https://jobs.bilibili.com/api/campus/position/positionList",
    },
    "kuaishou": {
        "list_url": "https://campus.kuaishou.cn/recruit/campus/e/api/v1/open/positions/simple",
    },
    "mihoyo": {
        "list_url": "https://ats.openout.mihoyo.com/ats-portal/v1/job/list",
        "detail_url": "https://ats.openout.mihoyo.com/ats-portal/v1/job/info",
    },
    "tencent": {
        "campus_url": "https://join.qq.com/api/v1/position/searchPosition",
        "detail_url": "https://join.qq.com/api/v1/jobDetails/getJobDetailsByPostId",
        "query_url": "https://careers.tencent.com/tencentcareer/api/post/Query",
    },
    "amazon_cn": {
        "list_url": "https://www.amazon.jobs/en/search.json",
    },
    "amd_cn": {
        "list_url": "https://careers.amd.com/api/jobs",
    },
}

OpenerFactory = Callable[[], Tuple[http.cookiejar.CookieJar, urllib.request.OpenerDirector]]

_MAJOR_CITIES_EN = {
    "上海": "Shanghai", "北京": "Beijing", "深圳": "Shenzhen", "杭州": "Hangzhou",
    "广州": "Guangzhou", "成都": "Chengdu", "南京": "Nanjing", "苏州": "Suzhou",
    "武汉": "Wuhan",
}
_TENCENT_CITY_CODES = {
    "成都": "1", "广州": "3", "上海": "5", "杭州": "6",
    "北京": "11", "南京": "12", "深圳": "14", "武汉": "27",
}
_MEITUAN_CITY_CODES = {
    "上海": "001009", "杭州": "001011001", "广州": "001019001",
}
_BAIDU_CITY_CODES = {
    "北京": "1100", "上海": "3100", "深圳": "4403", "广州": "4401",
    "杭州": "3301", "成都": "5101", "南京": "3201", "苏州": "3205",
    "郑州": "4101", "大连": "2102", "保定": "1306",
}
_KUAISHOU_CITY_CODES = {"北京": "beijing", "杭州": "Hangzhou", "深圳": "Shenzhen"}
_MAJOR_CITIES_ZH = {city: city for city in _MAJOR_CITIES_EN}


def _extract_cities_from_any(value: Any) -> str:
    """Normalize string, list of strings, or list of dicts into comma-separated city string."""
    cities: List[str] = []

    def _add(raw: Any) -> None:
        if raw is None:
            return
        if isinstance(raw, dict):
            for key in ("name", "cityName", "addressDetail", "city", "label", "workLocationName"):
                val = raw.get(key)
                if val:
                    _add(val)
                    return
            return
        if isinstance(raw, (list, tuple)):
            for elem in raw:
                _add(elem)
            return
        s = str(raw).strip()
        if not s:
            return
        for part in s.replace("、", ",").replace("，", ",").replace("/", ",").split(","):
            p = part.strip()
            if p and p not in cities:
                cities.append(p)

    _add(value)
    return ",".join(cities)


def _merge_jd_sections(
    description: str,
    requirement: str = "",
    *,
    req_label: str = "任职要求",
) -> str:
    desc = html_to_text(description)
    req = html_to_text(requirement)
    parts: List[str] = []
    if desc:
        parts.append(desc)
    if req:
        req_headers = ("任职要求", "职位要求", "岗位要求", "basic qualifications", "requirements")
        if req.lower().startswith(req_headers):
            parts.append(req)
        else:
            parts.append(f"{req_label}\n{req}")
    return clean_text("\n\n".join(parts))


def _infer_cn_employment_type(title: str, hint: str = "") -> str:
    return infer_employment_type(title, hint)


def _make_direct_record(
    *,
    slug: str,
    company_name: str,
    raw_id: str,
    title: str,
    jd: str,
    city: str,
    source_url: str,
    published_at: Any,
    employment_type_raw: str,
    source: Dict[str, Any],
) -> Optional[RawSourceRecord]:
    rid = str(raw_id or "").strip()
    t = clean_text(str(title or ""))
    if not rid or not t:
        return None
    full_jd = html_to_text(jd)
    url = str(source_url or "").strip()
    return RawSourceRecord(
        channel="official_direct",
        source_external_id=f"{slug}:{rid}",
        source_url=url,
        company_name=company_name,
        job_title=t,
        clean_full_jd=full_jd,
        city=city,
        employment_type=_infer_cn_employment_type(t, employment_type_raw),
        employment_type_raw=employment_type_raw.strip(),
        requisition_id=str(source.get("requisition_id") or source.get("req_id") or ""),
        team=str(source.get("team") or ""),
        eligibility=clean_text(str(source.get("qualification") or source.get("requirement")
                                   or source.get("jobRequirement") or source.get("jobRequire")
                                   or source.get("basic_qualifications") or source.get("qualifications") or "")),
        language=detect_language(f"{t}\n{full_jd}"),
        published_at=parse_datetime_iso(published_at),
        apply_method="portal",
        apply_target=url,
        channel_priority=40,
    )


def _check_api_status(
    resp: Any,
    *,
    kind: str,
    ok_codes: Tuple[Any, ...] = (None, 0, 200),
    ok_statuses: Tuple[Any, ...] = (None, 0, 200, "0", "200", "ok", "success"),
) -> Dict[str, Any]:
    check_access(resp)
    if not isinstance(resp, dict):
        raise ValueError(f"{kind} returned non-object JSON")
    if resp.get("success") is False:
        raise RuntimeError(f"{kind} API returned success=False: {resp.get('message') or resp.get('msg') or ''}")
    code = resp.get("code")
    if code not in ok_codes:
        raise RuntimeError(f"{kind} API returned code={code}: {resp.get('message') or resp.get('msg') or ''}")
    status = resp.get("status")
    if status not in ok_statuses:
        raise RuntimeError(f"{kind} API returned status={status}: {resp.get('message') or resp.get('msg') or ''}")
    return resp


def _extract_list_and_total(
    resp: Dict[str, Any],
    *,
    container_keys: Tuple[str, ...] = ("data", "result"),
    list_keys: Tuple[str, ...] = ("list", "positionList", "records", "items", "jobs", "postList"),
    total_keys: Tuple[str, ...] = ("total", "totalCount", "count", "hits"),
) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    containers: List[Dict[str, Any]] = []
    for ck in container_keys:
        val = resp.get(ck)
        if isinstance(val, dict):
            containers.append(val)
    containers.append(resp)

    items: List[Dict[str, Any]] = []
    for box in containers:
        for lk in list_keys:
            cand = box.get(lk)
            if isinstance(cand, list):
                items = [x for x in cand if isinstance(x, dict)]
                break
        if items or any(isinstance(box.get(lk), list) for lk in list_keys):
            break

    else:
        raise ValueError("缺少岗位列表")

    total: Optional[int] = None
    for box in containers:
        for tk in total_keys:
            val = box.get(tk)
            if isinstance(val, (int, float)) or (isinstance(val, str) and val.isdecimal()):
                total = int(val)
                break
        if total is None and isinstance(box.get("page"), dict):
            for tk in total_keys:
                val = box["page"].get(tk)
                if isinstance(val, (int, float)) or (isinstance(val, str) and val.isdecimal()):
                    total = int(val)
                    break
        if total is not None:
            break

    return items, total


# === Per-company record parsers ===

def parse_xiaohongshu_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    raw_id = str(item.get("positionId") or item.get("id") or item.get("code") or "").strip()
    title = str(item.get("positionName") or item.get("name") or item.get("title") or "")
    jd = _merge_jd_sections(
        str(item.get("duty") or item.get("description") or item.get("jobDesc") or ""),
        str(item.get("qualification") or item.get("requirement") or item.get("jobRequire") or ""),
    )
    city = _extract_cities_from_any(
        item.get("workplace") or item.get("workPlace") or item.get("city") or item.get("cityName")
    )
    pub = item.get("publishTime") or item.get("updateTime") or item.get("createTime")
    url = str(item.get("detailUrl") or f"https://job.xiaohongshu.com/campus/position/{raw_id}")
    hint = str(item.get("recruitType") or "")
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )


def parse_meituan_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    raw_id = str(item.get("jobUnionId") or item.get("id") or item.get("jobId") or "").strip()
    title = str(item.get("name") or item.get("jobName") or item.get("title") or "")
    jd = _merge_jd_sections(
        str(item.get("jobDuty") or item.get("description") or item.get("jobDesc") or ""),
        str(item.get("jobRequirement") or item.get("requirement") or ""),
    )
    city = _extract_cities_from_any(
        item.get("cityList") or item.get("cityName") or item.get("city")
    )
    pub = item.get("firstPostTime") or item.get("refreshTime") or item.get("publishTime") or item.get("createTime")
    url = str(
        item.get("detailUrl")
        or f"https://zhaopin.meituan.com/web/position/detail?jobUnionId={raw_id}&highlightIdentifier=campus"
    )
    hint = f"{item.get('jobSpecialCode') or ''} {item.get('jobType') or ''}"
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )


def parse_baidu_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    raw_id = str(item.get("postId") or item.get("id") or "").strip()
    title = str(item.get("name") or item.get("postName") or item.get("title") or "")
    jd = _merge_jd_sections(
        str(item.get("workContent") or item.get("description") or ""),
        str(item.get("serviceCondition") or item.get("requirement") or ""),
    )
    city = _extract_cities_from_any(
        item.get("workPlace") or item.get("workplace") or item.get("city")
    )
    pub = item.get("publishDate") or item.get("updateDate") or item.get("publishTime")
    url = str(item.get("detailUrl") or f"https://talent.baidu.com/jobs/detail/INTERN/{raw_id}")
    hint = str(item.get("recruitType") or "")
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )


def parse_bilibili_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    raw_id = str(item.get("id") or item.get("positionId") or item.get("code") or "").strip()
    title = str(item.get("positionName") or item.get("name") or item.get("title") or "")
    jd = _merge_jd_sections(
        str(item.get("positionDescription") or item.get("positionDesc") or item.get("description") or ""),
        str(item.get("positionRequirement") or item.get("requirement") or ""),
    )
    city = _extract_cities_from_any(
        item.get("workLocation") or item.get("workLocationList") or item.get("city")
    )
    pub = item.get("pushTime") or item.get("publishTime") or item.get("updateTime") or item.get("createTime")
    url = str(item.get("detailUrl") or f"https://jobs.bilibili.com/campus/positions/{raw_id}")
    hint = str(item.get("recruitType") or "")
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )


def parse_kuaishou_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    raw_id = str(item.get("id") or item.get("code") or item.get("positionId") or "").strip()
    title = str(item.get("name") or item.get("positionName") or item.get("title") or "")
    jd = _merge_jd_sections(
        str(item.get("description") or item.get("jobDesc") or ""),
        str(item.get("positionDemand") or item.get("requirement") or ""),
    )
    city = _extract_cities_from_any(
        item.get("workLocationDicts")
        or item.get("workLocationName")
        or item.get("workLocationCode")
        or item.get("city")
        or item.get("locations")
    )
    pub = item.get("updateTime") or item.get("publishTime") or item.get("createTime")
    url = str(
        item.get("detailUrl")
        or f"https://campus.kuaishou.cn/recruit/campus/e/#/campus/job-info/{raw_id}"
    )
    hint = f"{item.get('positionNatureCode') or ''} {item.get('recruitProjectName') or ''}"
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )


def _mihoyo_sections(item: Dict[str, Any], title: str) -> Tuple[str, str]:
    return (
        jd_text(item.get("description") or item.get("jobDuty"), title),
        jd_text(item.get("jobRequire") or item.get("requirement") or item.get("jobRequirement"), title),
    )


def _set_mihoyo_jd(rec: RawSourceRecord, item: Dict[str, Any], detail: Dict[str, Any]) -> bool:
    desc, req = _mihoyo_sections(item, rec.job_title)
    duties, requirements = _mihoyo_sections(detail, rec.job_title)
    desc, req = duties or desc, requirements or req
    rec.eligibility = req
    # Explicit job nature outranks wording in the title or the campus portal.
    for source in (detail, item):
        nature = str(source.get("jobNature") or "").strip()
        if nature:
            rec.employment_type_raw = nature
            employment_type = infer_employment_type("", nature)
            if employment_type != "unknown":
                rec.employment_type = employment_type
                break
    rec.requisition_id = str(detail.get("code") or item.get("code") or rec.requisition_id)
    delivery_instructions = jd_text(detail.get("deliveryInstructions") or item.get("deliveryInstructions"),
                                     rec.job_title)
    sections = [desc]
    for label, text in (
        ("任职要求", req),
        ("加分项", jd_text(detail.get("addition") or item.get("addition"), rec.job_title)),
        ("投递说明", delivery_instructions),
    ):
        if text:
            headers = ("任职要求", "岗位要求", "职位要求", "requirements") if label == "任职要求" else (label,)
            sections.append(text if text.lower().startswith(headers) else f"{label}\n{text}")
    rec.clean_full_jd = clean_text("\n\n".join(sections))
    rec.language = detect_language(f"{rec.job_title}\n{rec.clean_full_jd}")
    return bool(desc and req)


def parse_mihoyo_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    raw_id = str(item.get("id") or item.get("jobId") or "").strip()
    title = str(item.get("title") or item.get("name") or item.get("jobName") or "")
    city = _extract_cities_from_any(
        item.get("addressDetailList")
        or item.get("cityList")
        or item.get("workLocation")
        or item.get("city")
    )
    pub = item.get("publishTime") or item.get("updateTime") or item.get("createTime")
    url = str(item.get("detailUrl") or f"https://jobs.mihoyo.com/#/campus/position/{raw_id}")
    hint = f"{item.get('hireType') or ''} {item.get('projectName') or ''}"
    rec = _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd="",
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )
    if rec:
        _set_mihoyo_jd(rec, item, {})
    return rec


def _check_tencent_response(resp: Any) -> Dict[str, Any]:
    check_access(resp)
    if isinstance(resp, dict):
        # join.qq.com reports business errors in status, not just code.
        check_access({"code": resp.get("status")})
        if any(re.search(r"登录|登陆|login|sign in|rate limit", str(resp.get(k) or ""), re.I)
               for k in ("message", "msg", "error")):
            raise AccessPaused("访问受限或需要登录")
    return _check_api_status(resp, kind="tencent")


def _tencent_page(resp: Any) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    checked = _check_tencent_response(resp)
    data = checked.get("data")
    if isinstance(data, dict) and "positionList" in data:
        rows, count = data["positionList"], data.get("count")
        # searchPosition explicitly returns null for a successful zero-hit query.
        if (str(checked.get("status")) == "0" and type(count) is int and count == 0
                and (rows is None or rows == [])):
            return [], 0
        if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
            raise ValueError("腾讯校招岗位列表缺失或无效")
        if "count" in data and (type(count) is not int or count < len(rows)):
            raise ValueError("腾讯校招岗位数与列表不符")
    return _extract_list_and_total(checked, list_keys=("positionList", "list", "Posts", "records"))


def parse_tencent_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    raw_id = str(
        item.get("postId") or item.get("positionId") or item.get("PostId") or item.get("id") or ""
    ).strip()
    title = str(
        item.get("positionTitle") or item.get("RecruitPostName") or item.get("title") or item.get("name") or ""
    )
    jd = _merge_jd_sections(
        str(
            item.get("positionDesc")
            or item.get("responsibility")
            or item.get("Responsibility")
            or item.get("description")
            or item.get("desc")
            or ""
        ),
        str(
            item.get("requirement")
            or item.get("request")
            or item.get("positionRequire")
            or item.get("Requirement")
            or ""
        ),
    )
    bonus = html_to_text(str(item.get("internBonus") or item.get("graduateBonus") or ""))
    if bonus and bonus not in jd:
        jd = clean_text(f"{jd}\n\n加分项\n{bonus}") if jd else bonus
    raw_cities = (
        item.get("workCities")
        or item.get("cityList")
        or item.get("locationName")
        or item.get("LocationName")
        or item.get("workCity")
    )
    if isinstance(raw_cities, str) and " " in raw_cities.strip():
        raw_cities = [tok for tok in re.split(r"[\s,，、/]+", raw_cities.strip()) if tok]
    city = _extract_cities_from_any(raw_cities)
    pub = item.get("publishTime") or item.get("updateTime") or item.get("LastUpdateTime")
    url = str(
        item.get("PostURL")
        or item.get("detailUrl")
        or f"https://join.qq.com/post_detail.html?postid={raw_id}"
    )
    hint = f"{item.get('projectName') or ''} {item.get('recruitLabelName') or ''} {item.get('recruitType') or ''}"
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )


def parse_amazon_cn_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    job_path = str(item.get("job_path") or "").strip()
    raw_id = str(item.get("id_icims") or item.get("id") or job_path.rstrip("/").rsplit("/", 1)[-1] or "").strip()
    title = str(item.get("title") or "")

    sections: List[str] = []
    desc = html_to_text(str(item.get("description") or ""))
    basic = html_to_text(str(item.get("basic_qualifications") or ""))
    pref = html_to_text(str(item.get("preferred_qualifications") or ""))
    if desc:
        sections.append(desc)
    if basic:
        sections.append(f"Basic Qualifications\n{basic}")
    if pref:
        sections.append(f"Preferred Qualifications\n{pref}")
    jd = clean_text("\n\n".join(sections))

    city = _extract_cities_from_any(
        item.get("city") or item.get("normalized_location") or item.get("location")
    )
    pub = item.get("posted_date") or item.get("updated_time")
    if job_path.startswith(("http://", "https://")):
        url = job_path
    elif job_path:
        url = f"https://www.amazon.jobs/{job_path.lstrip('/')}"
    else:
        url = f"https://www.amazon.jobs/en/jobs/{raw_id}"

    hint = str(item.get("job_category") or "")
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=item,
    )


def parse_amd_cn_item(item: Dict[str, Any], slug: str, company_name: str) -> Optional[RawSourceRecord]:
    data = item.get("data") if isinstance(item.get("data"), dict) else item
    if not isinstance(data, dict):
        return None
    raw_id = str(data.get("req_id") or data.get("slug") or data.get("id") or "").strip()
    title = str(data.get("title") or "")
    sections: List[str] = []
    desc = html_to_text(str(data.get("description") or ""))
    resp = html_to_text(str(data.get("responsibilities") or ""))
    qual = html_to_text(str(data.get("qualifications") or ""))
    if desc:
        sections.append(desc)
    if resp and resp not in desc:
        sections.append(f"Responsibilities\n{resp}")
    if qual and qual not in desc:
        sections.append(f"Qualifications\n{qual}")
    jd = clean_text("\n\n".join(sections))
    city = _extract_cities_from_any(
        data.get("city") or data.get("short_location") or data.get("full_location") or data.get("location_name")
    )
    pub = data.get("posted_date") or data.get("update_date") or data.get("create_date")
    meta = data.get("meta_data") if isinstance(data.get("meta_data"), dict) else {}
    url = str(
        meta.get("canonical_url")
        or (f"https://careers.amd.com/jobs/{raw_id}?lang=en-us" if raw_id else "")
        or data.get("apply_url")
        or ""
    ).strip()
    hint = str(data.get("employment_type") or "")
    return _make_direct_record(
        slug=slug,
        company_name=company_name,
        raw_id=raw_id,
        title=title,
        jd=jd,
        city=city,
        source_url=url,
        published_at=pub,
        employment_type_raw=hint,
        source=data,
    )


_PARSERS: Dict[str, Callable[[Dict[str, Any], str, str], Optional[RawSourceRecord]]] = {
    "xiaohongshu": parse_xiaohongshu_item,
    "meituan": parse_meituan_item,
    "baidu": parse_baidu_item,
    "bilibili": parse_bilibili_item,
    "kuaishou": parse_kuaishou_item,
    "mihoyo": parse_mihoyo_item,
    "tencent": parse_tencent_item,
    "amazon_cn": parse_amazon_cn_item,
    "amd_cn": parse_amd_cn_item,
}


class DirectJsonCollector(BaseCollector):
    """Collector handling verified direct public JSON endpoints."""

    known_id_channel: str = "official_direct"

    def __init__(
        self,
        *,
        slug: str,
        company_name: str,
        adapter_kind: str,
        config: Optional[Dict[str, Any]] = None,
        page_size: int = 20,
        delay_range: Tuple[float, float] = (0.2, 0.2),
        timeout: float = 15.0,
        opener_factory: Optional[OpenerFactory] = None,
    ) -> None:
        kind = str(adapter_kind).strip().lower()
        if kind not in _PARSERS:
            raise ValueError(
                f"Unsupported direct_json adapter_kind={adapter_kind!r}; expected one of {SUPPORTED_DIRECT_KINDS}"
            )
        self.slug = str(slug).strip()
        self.company_name = str(company_name).strip()
        self.adapter_kind = kind
        merged_cfg: Dict[str, Any] = dict(DEFAULT_ENDPOINTS.get(kind, {}))
        if config:
            merged_cfg.update(config)
        self.config = merged_cfg
        self.page_size = max(1, int(page_size))
        self.delay_range = (float(delay_range[0]), float(delay_range[1]))
        self.timeout = float(timeout)
        self._opener_factory = opener_factory
        self.channel_name = f"official:{self.slug}"

    @classmethod
    def from_registry_entry(cls, entry: Dict[str, Any], **kwargs: Any) -> DirectJsonCollector:
        kind = str(entry.get("adapter_kind") or entry["slug"]).strip().lower()
        cfg = {
            k: v
            for k, v in entry.items()
            if k not in {"slug", "company_name", "adapter", "adapter_kind", "enabled", "batch"}
        }
        return cls(
            slug=str(entry["slug"]),
            company_name=str(entry["company_name"]),
            adapter_kind=kind,
            config=cfg,
            **kwargs,
        )

    def _resolve_keywords(
        self,
        profile: M0Config,
        keywords_override: Optional[Sequence[str]],
    ) -> List[str]:
        if keywords_override is not None:
            if self.adapter_kind in ("amazon_cn", "amd_cn") and not list(keywords_override):
                return [""]
            cleaned = [str(k).strip() for k in keywords_override if str(k).strip()]
            return cleaned or [""]
        if self.adapter_kind in ("amazon_cn", "amd_cn"):
            custom = profile.collect.keywords.get(self.adapter_kind) or profile.effective_keywords("en")
            if custom:
                cleaned = [str(k).strip() for k in custom if str(k).strip()]
                if cleaned:
                    return cleaned
            return [""]
        kws = profile.effective_keywords("official")
        return kws or [""]

    def _city_filter_values(self, cities: Sequence[str], codes: Dict[str, Any]) -> List[Any]:
        configured = self.config.get("city_codes")
        mapping = {**codes, **configured} if isinstance(configured, dict) else codes
        wanted = dict.fromkeys(
            city for value in cities for city in normalize_city_tokens(value) if city != "远程"
        )
        values = [mapping.get(city) for city in wanted]
        return values if all(value is not None for value in values) else []

    def _bilibili_handshake(
        self,
        jar: http.cookiejar.CookieJar,
        opener: urllib.request.OpenerDirector,
    ) -> str:
        portal_url = str(self.config.get("portal_url") or "https://jobs.bilibili.com/campus/positions")
        portal_req = urllib.request.Request(
            portal_url,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": HTML_ACCEPT_HEADER,
            },
            method="GET",
        )
        with opener.open(portal_req, timeout=self.timeout) as resp:
            resp.read()

        csrf_url = str(self.config.get("csrf_url") or "https://jobs.bilibili.com/api/auth/v1/csrf/token")
        csrf_resp = read_json_url(
            opener,
            csrf_url,
            headers={
                "X-AppKey": "ops.ehr-api.auth",
                "X-UserType": "2",
                "Referer": portal_url,
            },
            timeout=self.timeout,
        )
        _check_api_status(csrf_resp, kind="bilibili_csrf", ok_codes=(None, 0))

        token = ""
        data = csrf_resp.get("data")
        if isinstance(data, str):
            token = data.strip()
        elif isinstance(data, dict):
            token = str(data.get("token") or data.get("csrf") or "").strip()
        if not token:
            token = str(csrf_resp.get("token") or csrf_resp.get("csrf") or "").strip()
        if not token:
            for cookie in jar:
                if "csrf" in cookie.name.lower() and cookie.value:
                    token = urllib.parse.unquote(cookie.value).strip()
                    break
        if not token:
            raise RuntimeError(f"Missing Bilibili CSRF token from {csrf_url}")
        return token

    def _fetch_page(
        self,
        opener: urllib.request.OpenerDirector,
        *,
        keyword: str,
        page: int,
        csrf_token: str = "",
        cities: Sequence[str] = (),
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        kind = self.adapter_kind

        if kind == "xiaohongshu":
            url = str(self.config["list_url"])
            resp = read_json_url(
                opener,
                url,
                json_body={
                    "pageSize": self.page_size,
                    "pageNum": page,
                    "recruitType": "campus",
                    "positionName": keyword,
                },
                headers={
                    "Origin": "https://job.xiaohongshu.com",
                    "Referer": "https://job.xiaohongshu.com/campus/position",
                },
                timeout=self.timeout,
            )
            checked = _check_api_status(
                resp,
                kind=kind,
                ok_statuses=(None, 0, 1, 200, "0", "1", "200", "ok", "success"),
            )
            return _extract_list_and_total(checked)

        if kind == "meituan":
            url = str(self.config["list_url"])
            city_codes = self._city_filter_values(cities, _MEITUAN_CITY_CODES)
            resp = read_json_url(
                opener,
                url,
                json_body={
                    "page": {"pageNo": page, "pageSize": self.page_size},
                    "jobShareType": "1",
                    "keywords": keyword,
                    "cityList": [{"code": code} for code in city_codes],
                    "department": [],
                    "jfJgList": [],
                    "jobType": [{"code": "2", "subCode": []}],
                },
                headers={
                    "Origin": "https://zhaopin.meituan.com",
                    "Referer": "https://zhaopin.meituan.com/web/campus",
                },
                timeout=self.timeout,
            )
            checked = _check_api_status(
                resp,
                kind=kind,
                ok_statuses=(None, 0, 1, 200, "0", "1", "200", "ok", "success"),
            )
            return _extract_list_and_total(checked)

        if kind == "baidu":
            url = str(self.config["list_url"])
            city_codes = self._city_filter_values(cities, _BAIDU_CITY_CODES)
            resp = read_json_url(
                opener,
                url,
                form_body={
                    "recruitType": "INTERN",
                    "pageSize": self.page_size,
                    "keyWord": keyword,
                    "curPage": page,
                    "projectType": "",
                    **({"workPlace": ",".join(map(str, city_codes))} if city_codes else {}),
                },
                headers={
                    "Origin": "https://talent.baidu.com",
                    "Referer": "https://talent.baidu.com/jobs/list",
                },
                timeout=self.timeout,
            )
            checked = _check_api_status(
                resp,
                kind=kind,
                ok_statuses=(None, 0, 1, 200, "0", "1", "200", "ok", "success"),
            )
            return _extract_list_and_total(checked)

        if kind == "bilibili":
            url = str(self.config["list_url"])
            resp = read_json_url(
                opener,
                url,
                json_body={
                    "pageSize": self.page_size,
                    "pageNum": page,
                    "positionName": keyword,
                    "postCode": [],
                    "workLocationList": self._city_filter_values(cities, _MAJOR_CITIES_ZH),
                },
                headers={
                    "X-CSRF": csrf_token,
                    "X-AppKey": "ops.ehr-api.auth",
                    "X-UserType": "2",
                    "Origin": "https://jobs.bilibili.com",
                    "Referer": "https://jobs.bilibili.com/campus/positions",
                },
                timeout=self.timeout,
            )
            checked = _check_api_status(resp, kind=kind, ok_codes=(None, 0))
            return _extract_list_and_total(checked)

        if kind == "kuaishou":
            url = str(self.config["list_url"])
            city_codes = self._city_filter_values(cities, _KUAISHOU_CITY_CODES)
            resp = read_json_url(
                opener,
                url,
                json_body={
                    "pageSize": self.page_size,
                    "pageNum": page,
                    "name": keyword,
                    **({"workLocationCodes": city_codes} if city_codes else {}),
                },
                headers={
                    "Origin": "https://campus.kuaishou.cn",
                    "Referer": "https://campus.kuaishou.cn/recruit/campus/e/",
                },
                timeout=self.timeout,
            )
            checked = _check_api_status(resp, kind=kind)
            return _extract_list_and_total(checked, container_keys=("result", "data"))

        if kind == "mihoyo":
            url = str(self.config["list_url"])
            resp = read_json_url(
                opener,
                url,
                json_body={
                    "pageNo": page,
                    "pageSize": self.page_size,
                    "hireType": 1,
                    "channelDetailIds": [1],
                    "keyword": keyword,
                },
                headers={
                    "Origin": "https://jobs.mihoyo.com",
                    "Referer": "https://jobs.mihoyo.com/",
                },
                timeout=self.timeout,
            )
            checked = _check_api_status(resp, kind=kind, ok_codes=(None, 0))
            return _extract_list_and_total(checked)

        if kind == "tencent":
            url = str(self.config.get("campus_url") or DEFAULT_ENDPOINTS["tencent"]["campus_url"])
            resp = read_json_url(
                opener,
                url,
                json_body={
                    "projectIdList": [],
                    "projectMappingIdList": self.config.get("project_mapping_ids", [1, 2, 12, 14, 20]),
                    "keyword": keyword,
                    "bgList": [],
                    "workCountryType": 0,
                    "workCityList": self._city_filter_values(cities, _TENCENT_CITY_CODES),
                    "recruitCityList": [],
                    "positionFidList": [],
                    "pageIndex": page,
                    "pageSize": self.page_size,
                },
                headers={
                    "Origin": "https://join.qq.com",
                    "Referer": "https://join.qq.com/post.html",
                },
                timeout=self.timeout,
            )
            return _tencent_page(resp)

        if kind == "amazon_cn":
            base_url = str(self.config["list_url"])
            offset = (page - 1) * self.page_size
            params: List[Tuple[str, Any]] = [
                ("country", "CHN"),
                ("category_type", "studentprograms"),
                ("result_limit", self.page_size),
                ("offset", offset),
            ]
            city_names = self._city_filter_values(cities, _MAJOR_CITIES_EN)
            if len(city_names) == 1:
                params.append(("city", city_names[0]))
            if keyword:
                params.append(("base_query", keyword))
            sep = "&" if "?" in base_url else "?"
            full_url = f"{base_url}{sep}{urllib.parse.urlencode(params)}"
            resp = read_json_url(
                opener,
                full_url,
                headers={"Referer": "https://www.amazon.jobs/en/"},
                timeout=self.timeout,
            )
            check_access(resp)
            if not isinstance(resp, dict):
                raise ValueError("amazon_cn returned non-object JSON")
            return _extract_list_and_total(
                resp,
                container_keys=(),
                list_keys=("jobs",),
                total_keys=("hits", "total"),
            )

        if kind == "amd_cn":
            base_url = str(self.config["list_url"])
            params = [
                ("limit", self.page_size),
                ("page", page),
                ("country", str(self.config.get("country") or "China")),
            ]
            city_names = self._city_filter_values(cities, _MAJOR_CITIES_EN)
            if len(city_names) == 1:
                params.append(("city", city_names[0]))
            if keyword:
                params.append(("keywords", keyword))
            sep = "&" if "?" in base_url else "?"
            full_url = f"{base_url}{sep}{urllib.parse.urlencode(params)}"
            resp = read_json_url(
                opener,
                full_url,
                headers={"Referer": "https://careers.amd.com/careers-home/jobs"},
                timeout=self.timeout,
            )
            check_access(resp)
            if not isinstance(resp, dict):
                raise ValueError("amd_cn returned non-object JSON")
            return _extract_list_and_total(
                resp,
                container_keys=(),
                list_keys=("jobs",),
                total_keys=("totalCount", "count"),
            )

        raise ValueError(f"Unsupported adapter_kind={kind!r}")

    def _enrich_tencent_detail(
        self,
        opener: urllib.request.OpenerDirector,
        raw_id: str,
        rec: RawSourceRecord,
    ) -> RawSourceRecord:
        detail_base = str(self.config.get("detail_url") or DEFAULT_ENDPOINTS["tencent"]["detail_url"])
        sep = "&" if "?" in detail_base else "?"
        url = f"{detail_base}{sep}{urllib.parse.urlencode({'postId': raw_id})}"
        resp = read_json_url(
            opener,
            url,
            headers={"Referer": f"https://join.qq.com/post_detail.html?postid={raw_id}"},
            timeout=self.timeout,
        )
        checked = _check_tencent_response(resp)
        data = checked.get("data")
        if not isinstance(data, dict) or str(data.get("postId")) != raw_id:
            raise ValueError("腾讯职位详情缺失或岗位 ID 不匹配")
        desc = jd_text(data.get("desc") or data.get("positionDesc"), rec.job_title)
        if not desc:
            raise ValueError("腾讯职位详情缺少职责")
        jd = _merge_jd_sections(
            desc, jd_text(data.get("request") or data.get("requirement"), rec.job_title),
        )
        bonus = html_to_text(str(data.get("internBonus") or data.get("graduateBonus") or ""))
        if bonus and bonus not in jd:
            jd = clean_text(f"{jd}\n\n加分项\n{bonus}") if jd else bonus
        if jd:
            rec.clean_full_jd = jd
            rec.language = detect_language(f"{rec.job_title}\n{jd}")
        return rec

    def collect(self, profile: M0Config, **kwargs: Any) -> CollectorResult:
        """Fetch paginated postings for this direct_json company with partial-failure resilience."""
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
        known_ids: Set[str] = {str(x) for x in (kwargs.get("known_external_ids") or ()) if x}

        errors: List[str] = []
        details = DetailRequests(known_ids, int(kwargs.get("max_detail_fetches", 40)),
                                 (delay_min, delay_max), errors)
        csrf_token = ""
        if self.adapter_kind == "bilibili":
            try:
                csrf_token = self._bilibili_handshake(jar, opener)
            except Exception as exc:
                details.failed("bilibili CSRF handshake", exc)
                return CollectorResult(self.channel_name, "paused_risk" if details.paused else "failed",
                                       error_summary=errors[0])

        parser = _PARSERS[self.adapter_kind]
        records: List[RawSourceRecord] = []
        seen_ids: Set[str] = set()
        coverage = []
        known_hits = 0

        for kw_idx, kw in enumerate(keywords):
            if not remaining_pages:
                errors.append("已达公司分页上限，尚有关键词待采")
                break
            query_budget = max(1, remaining_pages // (len(keywords) - kw_idx))
            if kw_idx > 0:
                polite_delay(delay_min, delay_max)
            fetched_for_kw = 0
            expected = None
            pages = 0
            capped = False

            for page in range(1, query_budget + 1):
                remaining_pages -= 1
                if page > 1:
                    polite_delay(delay_min, delay_max)

                try:
                    items, total = self._fetch_page(
                        opener,
                        keyword=kw,
                        page=page,
                        csrf_token=csrf_token,
                        cities=profile.collect.cities,
                    )
                except Exception as exc:
                    details.failed(f"kw={kw!r} page={page}", exc)
                    break

                pages += 1
                expected = total if self.adapter_kind == "tencent" and page == 1 else total or expected
                capped = page == query_budget and len(items) >= self.page_size
                if not items:
                    break

                fetched_for_kw += len(items)
                for item in items:
                    rec = parser(item, self.slug, self.company_name)
                    if rec is None and self.adapter_kind == "tencent":
                        errors.append(f"page={page}: 腾讯岗位缺少 ID 或标题")
                    if rec is None or rec.source_external_id in seen_ids:
                        continue
                    seen_ids.add(rec.source_external_id)

                    is_known = rec.source_external_id in known_ids
                    if is_known:
                        known_hits += 1

                    if self.adapter_kind == "mihoyo":
                        if len(rec.clean_full_jd) < 80 or not all(_mihoyo_sections(item, rec.job_title)):
                            raw_id = rec.source_external_id.split(":", 1)[1]
                            detail = details.fetch(rec, lambda: read_json_url(
                                opener, self.config["detail_url"],
                                json_body={"id": raw_id, "channelDetailIds": [1], "hireType": 1},
                                headers={"Origin": "https://jobs.mihoyo.com", "Referer": "https://jobs.mihoyo.com/"},
                                timeout=self.timeout,
                            ))
                            if detail is not None and not _set_mihoyo_jd(rec, item, detail):
                                errors.append(f"{rec.source_external_id}: 官网缺少职责或任职要求")
                        records.append(rec)
                        continue

                    # Tencent join.qq.com list API returns metadata only; enrich JD via detail endpoint unless Known-ID skipped
                    needs_tencent_detail = (
                        self.adapter_kind == "tencent"
                        and len(rec.clean_full_jd) < 80
                    )
                    if needs_tencent_detail:
                        raw_pid = rec.source_external_id.partition(":")[2]
                        details.run(rec, lambda: self._enrich_tencent_detail(opener, raw_pid, rec),
                                    retry=False)
                        if rec.skip_detail_refresh:
                            rec.clean_full_jd = ""
                    elif is_known and len(rec.clean_full_jd) < 80:
                        rec.skip_detail_refresh = True

                    records.append(rec)

                if details.paused:
                    break
                if total is not None and total > 0:
                    if fetched_for_kw >= total:
                        break
                elif len(items) < self.page_size:
                    break

            page_coverage(coverage, kw, pages, fetched_for_kw, expected, capped, errors)
            if details.paused:
                break

        if details.paused:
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
                "scope": {"baidu": "仅实习入口", "amazon_cn": "仅中国学生项目", "amd_cn": "中国公开职位"}.get(
                    self.adapter_kind, "仅校招入口，未覆盖全部社招"),
                "adapter_kind": self.adapter_kind,
                "keywords": keywords,
                "known_ids_matched": known_hits,
                **details.meta(),
            },
        )
