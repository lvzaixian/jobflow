from __future__ import annotations

from datetime import datetime, timedelta
import re
from typing import List, Optional, Sequence, Tuple

from .m0 import M0Config
from .models import OpportunityRow, SourceRow
from .normalize import (
    SHANGHAI_TZ,
    CITY_ALIASES,
    KNOWN_CN_CITIES,
    normalize_company,
    now_shanghai,
    parse_salary_bounds,
)


URGENCY_KEYWORDS = ("急招", "继任", "尽快到岗", "立刻入职", "马上入职", "速来", "urgent")
DYNAMIC_TAG = re.compile(r"刚刚|今日|今天|昨日|昨天|前天|新发布|刚发布|\d+\s*(?:分钟|小时|日|天|周)前|\d+\s*(?:hours?|days?) ago", re.I)


def reference_time(now: Optional[datetime]) -> datetime:
    value = now or now_shanghai()
    return value.astimezone(SHANGHAI_TZ) if value.tzinfo else value.replace(tzinfo=SHANGHAI_TZ)


def _parse_iso_dt(val: Optional[str]) -> Optional[datetime]:
    if not val:
        return None
    try:
        return reference_time(datetime.fromisoformat(val.replace("Z", "+00:00")))
    except ValueError:
        return None


def latest_publication(sources: Sequence[SourceRow], ref: datetime) -> Optional[datetime]:
    times = (_parse_iso_dt(s.published_at) for s in sources if s.source_status == "open")
    return max((dt for dt in times if dt and dt <= ref), default=None)


def next_refresh(sources: Sequence[SourceRow], profile: M0Config, ref: datetime) -> Optional[str]:
    """Earliest second at which an unchanged observation can change admission or rank."""
    deadlines = []
    rules = profile.rules
    for src in sources:
        if src.source_status != "open":
            continue
        published = _parse_iso_dt(src.published_at)
        if published:
            deadlines.extend((published, published + timedelta(hours=48, seconds=1),
                              published + timedelta(days=7, seconds=1)))
        if rules.freshness_max_days is not None:
            anchor = _parse_iso_dt(src.last_seen_at) if src.channel.startswith("official") else published
            if anchor:
                deadlines.append(anchor + timedelta(days=rules.freshness_max_days, seconds=1))
        if src.channel == "boss" and rules.hr_active_max_days is not None and src.hr_active_days is not None:
            seen = _parse_iso_dt(src.last_seen_at)
            if seen:
                deadlines.append(seen + timedelta(days=rules.hr_active_max_days + 1 - src.hr_active_days))
    upcoming = min((d for d in deadlines if d > ref), default=None)
    return upcoming.astimezone(SHANGHAI_TZ).isoformat(timespec="seconds") if upcoming else None


def derive_objective_tags(
    opp: OpportunityRow,
    sources: Sequence[SourceRow],
    *,
    now: Optional[datetime] = None,
) -> List[str]:
    """Derive lightweight objective tags without modifying user-set or AI-set flags."""
    ref = reference_time(now)
    sources = [s for s in sources if s.source_status == "open"]
    tags: List[str] = []

    def add(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    for tag in [*opp.tags, *(t for s in sources for t in s.extra_tags)]:
        if tag and tag not in ("急招", "待AI评估", "待核", "评估已失效", "可能外包", "直招邮箱", "内推", "信息待补", "待补原文") and not DYNAMIC_TAG.search(tag):
            add(tag)

    # Channel / apply method tags
    if any(s.apply_method == "email" for s in sources):
        add("直招邮箱")
    if any(s.apply_method == "referral_code" for s in sources):
        add("内推")

    # Outsourcing tag
    if any(s.outsourcing_level in ("suspected", "confirmed") for s in sources):
        add("可能外包")

    # Sparse JD tag
    if len((opp.clean_full_jd or "").strip()) < 80:
        add("信息待补")

    # A new, unrelated source must never revive an older post's urgency.
    for source in sources:
        published = _parse_iso_dt(source.published_at)
        if published and timedelta() <= ref - published <= timedelta(hours=48):
            text = " ".join((source.raw_title, source.clean_full_jd, source.extra_evidence)).lower()
            if source.is_urgent_hint or "急招" in source.extra_tags or any(k in text for k in URGENCY_KEYWORDS):
                add("急招")
                break

    return tags


_UNKNOWN = {"", "未知", "未披露", "未说明", "未注明", "待定", "不限", "全国", "国内", "中国", "境外",
            "china", "cn", "prc", "unknown", "n/a", "null", "待核", "面议", "其他", "多地"}
_REMOTE = re.compile(r"远程|线上办公|居家办公|\bremote\b|\bvirtual china\b", re.I)
_NEGATED_REMOTE = re.compile(r"(?:不|无法|禁止|谢绝|非|无)(?:能|可|接受|支持|允许|提供|可接受)?(?:全)?远程|"
                             r"远程(?:不支持|不可|不允许)|\b(?:no|not)\s+remote\b", re.I)


def offers_remote(text: str) -> bool:
    return bool(_REMOTE.search(_NEGATED_REMOTE.sub("", text)))


def work_cities(text: str) -> List[str]:
    """Keep multi-word places intact. Remote is a mode, not a place."""
    cities = []
    for part in re.split(r"[,，/、;；|·•\n]+|\s+-\s+|或(?:者)?|\s+or\s+", text or "", flags=re.I):
        part = part.strip(" ()（）")
        low = part.lower()
        if low in _UNKNOWN or re.fullmatch(r"\d+\s+locations?", low):
            continue
        if low in CITY_ALIASES:
            names = [CITY_ALIASES[low]]
        elif _REMOTE.search(part):
            continue
        else:
            names = [c for c in KNOWN_CN_CITIES if c in part]
            if not names:
                names = [part.removesuffix("市")]
        for name in names:
            if name and name != "远程" and name not in cities:
                cities.append(name)
    return cities


EMPLOYMENT_TYPES = {"全职": "full_time", "兼职": "part_time", "实习": "internship",
                    "full-time": "full_time", "part-time": "part_time",
                    "intern": "internship", "实习生": "internship",
                    "暑期实习": "internship", "日常实习": "internship", "全职实习": "internship",
                    "full time": "full_time", "part time": "part_time",
                    "fulltime": "full_time", "parttime": "part_time"}
AUDIENCES = {"校招": "campus", "校园招聘": "campus", "社招": "experienced", "社会招聘": "experienced", "social": "experienced"}


def split_employment(values):
    """Old profiles stored cohorts in the same list as forms of employment."""
    types, audiences, unresolved = [], [], []
    for value in values:
        key = value.strip().lower()
        kind = EMPLOYMENT_TYPES.get(key, key)
        audience = AUDIENCES.get(key, key)
        if kind in ("internship", "part_time", "full_time"):
            types.append(kind)
        elif audience in ("campus", "experienced"):
            audiences.append(audience)
        elif re.fullmatch(r"(?:20)?\d{2}届", key):
            audiences.append(key if len(key) == 5 else f"20{key}")
        else:
            unresolved.append(value)
    return types, audiences, unresolved


def _location_or_type_conflict(opp, sources, layer):
    """Prune only when every live source is incompatible."""
    cities = {c.casefold() for place in layer.cities for c in work_cities(place)}
    types, _, _ = split_employment(layer.employment_types)
    remote_ok = layer.remote_ok or any(offers_remote(place) for place in layer.cities)
    remote_only = not cities and any(offers_remote(place) for place in layer.cities)
    if not cities and not types and not remote_only:
        return ""
    for row in sources or [opp]:
        text = " ".join((row.city, row.clean_full_jd, row.attendance_terms,
                         getattr(row, "employment_type_raw", ""), getattr(row, "raw_title", opp.job_title)))
        places = {c.casefold() for c in work_cities(row.city)}
        if (places and (remote_only or (cities and cities.isdisjoint(places)))
                and not (remote_ok and offers_remote(text))
                and "其他地点待核" not in getattr(row, "extra_tags", [])
                and not any(c in text.casefold() for c in cities)):
            reason = f"明确地点不匹配（{row.city}）"
            continue
        # A single structured type can describe only the first of two alternatives.
        concrete, _, _ = split_employment([row.employment_type])
        if (types and concrete and concrete[0] not in types
                and not re.search(r"(?:或|兼招|也招|另招|/|、).{0,25}(?:实习|全职|兼职)|"
                                  r"(?:实习|全职|兼职).{0,25}(?:或|兼招|也招|另招)", text)):
            reason = f"用工类型明确不匹配（{row.employment_type}）"
            continue
        return ""
    return reason


def evaluate_l1(
    opp: OpportunityRow,
    sources: Sequence[SourceRow],
    profile: M0Config,
    *,
    now: Optional[datetime] = None,
) -> Tuple[bool, str, List[str]]:
    """Evaluate zero-token Layer 2 hard rules. Returns (admitted, filter_reason, tags).

    Strict principle: undisclosed fields (city, salary, published_at, hr_active) ALWAYS PASS.
    """
    ref = reference_time(now)
    sources = [s for s in sources if s.source_status == "open"]
    rules = profile.rules
    tags = derive_objective_tags(opp, sources, now=ref)

    title_low = (opp.job_title or "").lower()
    jd_low = (opp.clean_full_jd or "").lower()

    # 1. Excluded title / JD keywords
    for kw in rules.excluded_title_keywords:
        if kw and kw.lower() in title_low:
            return False, f"标题命中排除词：{kw}", tags
    for kw in rules.excluded_jd_keywords:
        if kw and kw.lower() in jd_low:
            return False, f"JD 命中排除词：{kw}", tags

    # 2. Blocked companies
    blocked_norms = {normalize_company(c) for c in rules.blocked_companies if c}
    if blocked_norms and (opp.company_norm in blocked_norms or any(b in opp.company_norm for b in blocked_norms if b)):
        return False, f"命中屏蔽公司：{opp.company_name}", tags

    # 3. Outsourcing handling
    levels = {s.outsourcing_level for s in sources}
    if rules.filter_outsourcing == "exclude" and "confirmed" in levels:
        return False, "明确外包/劳务派遣（按规则排除）", tags
    if rules.filter_outsourcing == "off" and "可能外包" in tags:
        tags = [t for t in tags if t != "可能外包"]

    reason = _location_or_type_conflict(opp, sources, profile.collect)
    if reason:
        return False, reason, tags

    if rules.hr_active_max_days is not None and sources:
        if all(s.channel == "boss" and s.hr_active_days is not None for s in sources):
            ages = [s.hr_active_days + max(0, (ref - (_parse_iso_dt(s.last_seen_at) or ref)).days)
                    for s in sources]
            if min(ages) > rules.hr_active_max_days:
                return False, f"BOSS HR 活跃度超期（>{rules.hr_active_max_days}天）", tags

    if rules.freshness_max_days is not None and sources:
        # An open official route can be reverified long after its publication date.
        dates = [_parse_iso_dt(s.last_seen_at if s.channel.startswith("official") else s.published_at)
                 for s in sources]
        if all(dates) and min((ref - dt).total_seconds() for dt in dates) > rules.freshness_max_days * 86400:
            return False, f"全部有效来源均超期（>{rules.freshness_max_days}天）", tags

    # 8. Salary floor (only when disclosed, parsed in matching unit, AND upper bound < min)
    lo, hi, unit = parse_salary_bounds(opp.salary_text)
    if unit == "daily" and rules.daily_salary_min is not None and hi is not None:
        if hi < rules.daily_salary_min:
            return False, f"日薪上限低于门槛（{opp.salary_text} < {rules.daily_salary_min:g}元/天）", tags
    if unit == "monthly_k" and rules.monthly_salary_min is not None and hi is not None:
        if hi < rules.monthly_salary_min:
            return False, f"月薪上限低于门槛（{opp.salary_text} < {rules.monthly_salary_min:g}K）", tags

    # 9. Language check
    if rules.languages and opp.language and opp.language.lower() not in {x.lower() for x in rules.languages}:
        return False, f"JD 语言不在允许范围（{opp.language}）", tags

    return True, "", tags
