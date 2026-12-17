from __future__ import annotations

"""Normalize source records and merge defensibly identified opportunities."""

from datetime import datetime
import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, TYPE_CHECKING
import uuid

from .db import JobFlowDB, _upsert, to_json
from .jd_format import format_jd
from .models import MISSING_JD, OpportunityRow, RawSourceRecord, SourceRow
from .normalize import (
    SHANGHAI_TZ,
    detect_language,
    detect_outsourcing,
    has_jd,
    hash_normalized_jd,
    normalize_city_tokens,
    normalize_company,
    normalize_title,
    parse_datetime_iso,
    parse_hr_active_days,
    utc_now_iso,
)


ROLE_BUCKETS: Dict[str, Tuple[str, ...]] = {
    "product": ("产品经理", "产品实习", "产品助理", "产品策划", "产品专家", "product manager", "product intern", "ai产品", "ai product"),
    "ops": ("运营", "增长", "社区", "内容", "雇主品牌", "市场", "公关", "营销", "marketing", "growth", "community"),
    "algo": ("算法", "大模型研发", "研究员", "scientist", "research", "ml engineer"),
    "eng": ("开发", "研发", "软件工程", "前端", "后端", "全栈", "测试", "运维", "compiler", "dft", "engineer", "sde", "swe"),
    "design": ("设计", "设计师", "交互", "视觉", "ui", "ux", "designer"),
    "data": ("数据分析", "商业分析", "战略分析", "数据科学", "bi实习"),
    "func": ("财务", "法务", "hr", "人事", "招聘", "行政", "pmo", "客服", "销售", "电销"),
}

TEAM_TRACK_KEYWORDS: Tuple[str, ...] = (
    "商业化", "基础架构", "广告", "支付", "风控", "车载", "座舱", "nomi",
    "雇主品牌", "3d", "智能办公", "搜索", "推荐", "安全", "游戏", "跨境", "电商", "金融",
)


def _extract_role_buckets(title: str) -> Set[str]:
    low = normalize_title(title)
    hits: Set[str] = set()
    for bucket, kws in ROLE_BUCKETS.items():
        if any(k in low for k in kws):
            hits.add(bucket)
    # Catch standalone "产品" when not already tagged
    if "产品" in low and "product" not in hits and "运营" not in low:
        hits.add("product")
    return hits


def _extract_team_tracks(title: str) -> Set[str]:
    low = normalize_title(title)
    return {kw for kw in TEAM_TRACK_KEYWORDS if kw in low}


def _bigrams(text: str) -> Set[str]:
    cleaned = re.sub(r"\s+", "", text.lower())
    if len(cleaned) < 2:
        return {cleaned} if cleaned else set()
    return {cleaned[i : i + 2] for i in range(len(cleaned) - 1)}


def jaccard_similarity(a: str, b: str) -> float:
    sa, sb = _bigrams(a), _bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def has_team_or_role_conflict(title_a: str, title_b: str) -> bool:
    """Return True when two titles clearly belong to different roles or business teams."""
    ra, rb = _extract_role_buckets(title_a), _extract_role_buckets(title_b)
    if ra and rb and not (ra & rb):
        return True
    # Product vs pure Ops distinction even if compound title shares "AI产品增长" vs "AI产品经理"
    if ("ops" in ra and "ops" not in rb and "product" in rb) or (
        "ops" in rb and "ops" not in ra and "product" in ra
    ):
        # e.g., "AI产品实习生" ({product}) vs "AI产品运营实习生" ({product, ops}) -> distinct roles
        if "product" in (ra ^ rb) or ("ops" in (ra ^ rb) and ("运营" in title_a + title_b)):
            return True
    ta, tb = _extract_team_tracks(title_a), _extract_team_tracks(title_b)
    if ta and tb and not (ta & tb):
        return True
    return False


def cities_compatible(city_a: str, city_b: str) -> bool:
    """Return True if cities intersect or either side is undisclosed/remote."""
    ca = set(normalize_city_tokens(city_a))
    cb = set(normalize_city_tokens(city_b))
    if not ca or not cb:
        return True
    if "远程" in ca or "远程" in cb:
        return True
    return bool(ca & cb)


def _merge_city_strings(existing: str, incoming: str) -> str:
    merged: List[str] = []
    for token in normalize_city_tokens(existing) + normalize_city_tokens(incoming):
        if token not in merged:
            merged.append(token)
    return ",".join(merged) if merged else (existing or incoming)


def _compatible_type(left: str, right: str) -> bool:
    # Campus describes a cohort, not a working arrangement.
    return left == right or bool({"unknown", "campus", ""} & {left, right})


def _shared_duties(a: str, b: str) -> bool:
    if not a or not b:
        return False
    if a == b:
        return len(a.strip()) >= 8
    # Shared responsibility phrases also occur inside longer social posts.
    left, right = _bigrams(a[:1500]), _bigrams(b[:1500])
    common = len(left & right)
    return common >= 10 and common >= 0.45 * min(len(left), len(right))


def find_cross_channel_match(
    candidates: List[Dict[str, Any]], *, job_title: str, title_norm: str,
    city: str, clean_jd: str, channel: str = "", employment_type: str = "unknown",
    requisition_id: str = "", requisition_issuer: str = "", team: str = "",
) -> Optional[Dict[str, Any]]:
    """Choose a unique compatible employer number, then an unambiguous paired title/JD."""
    numbered, textual = [], []
    for cand in candidates:
        sources = cand.get("sources", [])
        if not cities_compatible(cand.get("city", ""), city):
            continue
        if not _compatible_type(cand.get("employment_type", ""), employment_type):
            continue
        if has_team_or_role_conflict(cand.get("job_title", ""), job_title):
            continue
        if team and any(s.team and s.team != team for s in sources):
            continue
        if requisition_issuer and any(s.requisition_issuer and s.requisition_issuer != requisition_issuer
                                      for s in sources):
            continue
        numbers = {s.requisition_id for s in sources if s.requisition_id
                   and s.requisition_issuer == requisition_issuer}
        if requisition_id and numbers and numbers != {requisition_id}:
            continue
        descriptions = [cand.get("clean_full_jd", ""), *(source.clean_full_jd for source in sources)]
        same_duties = any(_shared_duties(description, clean_jd) for description in descriptions)
        if requisition_id and requisition_id in numbers:
            if not any(descriptions) or not clean_jd or clean_jd in descriptions or same_duties:
                numbered.append(cand)
            continue
        if channel and any(s.channel == channel for s in sources):
            continue
        if title_norm and cand.get("title_norm") == title_norm and same_duties:
            textual.append(cand)
    choices = numbered or textual
    return choices[0] if len(choices) == 1 else None


def invalidate_eval(opp: OpportunityRow) -> None:
    opp.eval_status = "stale"
    opp.ai_fit_level = 0
    opp.ai_brief = opp.matched_track = opp.eval_reason = opp.eval_digest = ""
    opp.filter_stage = opp.filter_reason = ""
    opp.admitted = True
    opp.composite_rank, opp.rank_breakdown, opp.tags = 0.0, {}, []


def hold_for_detail(opp: OpportunityRow) -> None:
    invalidate_eval(opp)
    opp.eval_status, opp.eval_reason = "needs_review", MISSING_JD
    opp.admitted, opp.filter_stage, opp.filter_reason = False, "missing_jd", MISSING_JD
    opp.tags = ["待补原文"]


def _has_record_jd(record: RawSourceRecord) -> bool:
    return record.clean_full_jd.strip() != MISSING_JD and has_jd(record.job_title, record.clean_full_jd)


def _source(record: RawSourceRecord, prev: Optional[SourceRow], run_id: Optional[str], ts: str) -> SourceRow:
    if not record.channel or not record.source_external_id:
        raise ValueError("缺少稳定来源标识")
    skip = record.skip_detail_refresh or not _has_record_jd(record)
    clean = format_jd(record.clean_full_jd) if not skip else ""
    raw = record.raw_jd or record.clean_full_jd
    evidence = {**(prev.raw_evidence if prev else {}), **record.raw_evidence}
    if (prev and not clean and prev.clean_full_jd.strip() != MISSING_JD
            and has_jd(prev.raw_title, prev.clean_full_jd)):
        clean = format_jd(prev.clean_full_jd)
        raw = prev.raw_jd or prev.clean_full_jd
        for key in ("body_text", "poster_text", "needs_jd_dedup", "overlap_ratio", "incremental_apply_facts"):
            evidence.pop(key, None)
            if key in prev.raw_evidence:
                evidence[key] = prev.raw_evidence[key]
    pub = parse_datetime_iso(record.published_at, now=_iso_time(ts)) if record.published_at else None
    if pub:
        pub = datetime.fromisoformat(pub).astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")
    days = record.hr_active_days if record.hr_active_days is not None else parse_hr_active_days(record.hr_active)
    outsourcing = record.outsourcing_level
    if outsourcing not in ("suspected", "confirmed"):
        outsourcing = detect_outsourcing(record.company_name, record.job_title, clean)
    if prev and skip:
        outsourcing = prev.outsourcing_level

    def value(name: str) -> str:
        return getattr(record, name) or (getattr(prev, name) if prev else "")

    employment = record.employment_type or "unknown"
    if prev and skip and (employment == "unknown" or
                          (employment == "campus" and prev.employment_type in ("internship", "full_time", "part_time"))):
        employment = prev.employment_type
    raw_city = value("city")
    city = ",".join(normalize_city_tokens(raw_city)) or raw_city.strip()
    if prev and skip and not city:
        city = prev.city
    url, target = value("source_url"), value("apply_target")
    return SourceRow(
        source_id=prev.source_id if prev else f"src_{uuid.uuid4().hex}",
        opportunity_id=prev.opportunity_id if prev else "", channel=record.channel,
        channel_priority=prev.channel_priority if prev and skip else record.resolved_priority(),
        source_external_id=record.source_external_id,
        source_url="" if url.startswith("https://batch.local/") else url,
        raw_title=record.job_title.strip() or (prev.raw_title if prev else ""),
        raw_company=record.company_name.strip() or (prev.raw_company if prev else ""),
        published_at=pub or (prev.published_at if prev else None),
        apply_method=value("apply_method"),
        apply_target="" if target.startswith("https://batch.local/") else target,
        naming_rule=value("naming_rule"), hr_active=value("hr_active"),
        hr_active_days=days if days is not None else (prev.hr_active_days if prev else None),
        outsourcing_level=outsourcing, extra_evidence=value("extra_evidence"),
        first_seen_at=prev.first_seen_at if prev else ts, last_seen_at=ts, last_run_id=run_id,
        source_status="closed" if record.source_status == "closed" else "open",
        clean_full_jd=clean, raw_jd=raw, city=city,
        last_verified_at=prev.last_verified_at if prev else "",
        employment_type=employment, salary_text=value("salary_text"),
        attendance_terms=value("attendance_terms"),
        language=record.language.lower() or detect_language(f"{record.job_title}\n{clean}"),
        extra_tags=prev.extra_tags if prev and skip else list(record.extra_tags),
        is_urgent_hint=prev.is_urgent_hint if prev and skip else record.is_urgent_hint,
        requisition_id=value("requisition_id"), requisition_issuer=value("requisition_issuer"),
        team=value("team"), employment_type_raw=value("employment_type_raw"), eligibility=value("eligibility"),
        raw_evidence=evidence,
    )


def from_source(src: SourceRow, oid: str) -> OpportunityRow:
    src.opportunity_id = oid
    return OpportunityRow(
        opportunity_id=oid, company_name=src.raw_company, company_norm=normalize_company(src.raw_company),
        job_title=src.raw_title, title_norm=normalize_title(src.raw_title),
        city=src.city, employment_type=src.employment_type, salary_text=src.salary_text,
        attendance_terms=src.attendance_terms, language=src.language,
        clean_full_jd=src.clean_full_jd, jd_hash=hash_normalized_jd(src.clean_full_jd),
        best_channel_prio=src.channel_priority, admitted=True, filter_stage="", filter_reason="",
        ai_fit_level=0, composite_rank=0.0, rank_breakdown={}, tags=[], ai_brief="",
        earliest_pub_at=src.published_at, first_seen_at=src.first_seen_at,
        last_verified_at=src.last_seen_at, status_updated_at=src.last_seen_at,
        status="expired" if src.source_status == "closed" else "candidate",
        sources=[src],
    )


def update_sources(opp: OpportunityRow, src: SourceRow, prev: Optional[SourceRow]) -> bool:
    """Compare with this source's previous evidence. Replaying another source cannot undo a change."""
    src.opportunity_id = opp.opportunity_id
    if opp.status == "applied":
        raise ValueError("Applied opportunity updates must use the verification-only path")
    prior_eligibility = {s.eligibility for s in opp.sources if s.eligibility and s.source_status == "open"}
    if prev:
        opp.sources[opp.sources.index(prev)] = src
    else:
        opp.sources.append(src)
    live = [s for s in opp.sources if s.source_status != "closed"]
    effective = live or opp.sources
    opp.best_channel_prio = max(s.channel_priority for s in effective)
    opp.last_verified_at = max((opp.last_verified_at, *(s.last_seen_at for s in opp.sources)), key=_iso_time)
    opp.earliest_pub_at = min((s.published_at for s in opp.sources if s.published_at), default=None)
    old = (opp.job_title, opp.company_name, opp.city, opp.employment_type, opp.salary_text, opp.attendance_terms)
    if len(opp.sources) == 1:
        opp.job_title, opp.company_name = src.raw_title, src.raw_company
        opp.title_norm, opp.company_norm = normalize_title(src.raw_title), normalize_company(src.raw_company)
        opp.city, opp.employment_type = src.city, src.employment_type
        opp.salary_text, opp.attendance_terms = src.salary_text, src.attendance_terms
    else:
        opp.city = _merge_city_strings(opp.city, src.city)
        opp.salary_text = opp.salary_text or src.salary_text
        opp.attendance_terms = opp.attendance_terms or src.attendance_terms
        if opp.employment_type in ("unknown", "campus") and src.employment_type != "unknown":
            opp.employment_type = src.employment_type
    changed = old != (opp.job_title, opp.company_name, opp.city, opp.employment_type,
                      opp.salary_text, opp.attendance_terms)
    if prior_eligibility != {s.eligibility for s in live if s.eligibility} or (prev and prev.team != src.team):
        changed = True
    jd = src.clean_full_jd
    if jd and ((prev and jd != prev.clean_full_jd) or not has_jd(opp.job_title, opp.clean_full_jd)
               or (not prev and len(jd) >= 100 and len(jd) > len(opp.clean_full_jd) * 1.25)):
        digest = hash_normalized_jd(jd)
        if digest != opp.jd_hash and (not prev or digest != hash_normalized_jd(prev.clean_full_jd)):
            opp.clean_full_jd, opp.jd_hash, opp.language = jd, digest, src.language
            opp.jd_changed_at = src.last_seen_at
            changed = True
    if changed:
        invalidate_eval(opp)
    if opp.status in ("candidate", "expired"):
        status = "candidate" if live else "expired"
        if status != opp.status:
            opp.status, opp.status_updated_at = status, src.last_seen_at
    if live:
        opp.missing_streak = 0
    return changed


if TYPE_CHECKING:
    from .m0 import M0Config


def _source_from_db(row: sqlite3.Row) -> SourceRow:
    values = dict(row)
    evidence = json.loads(values.pop("raw_evidence_json"))
    return SourceRow(**values, raw_evidence=evidence, extra_evidence=evidence.get("extra_evidence", ""),
                     extra_tags=evidence.get("extra_tags", []), employment_type_raw=evidence.get("employment_type_raw", ""))


def _iso_time(timestamp: str) -> datetime:
    value = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=SHANGHAI_TZ)


def load_opportunity(con: sqlite3.Connection, row: sqlite3.Row) -> OpportunityRow:
    values = dict(row)
    tags = json.loads(values.pop("tags_json"))
    values["rank_breakdown"] = json.loads(values["rank_breakdown"])
    sources = [_source_from_db(src) for src in con.execute(
        "SELECT * FROM sources WHERE opportunity_id=? ORDER BY source_id", (row["opportunity_id"],)
    )]
    return OpportunityRow(**values, sources=sources, tags=tags)


def _opportunity_data(opp: OpportunityRow) -> Dict[str, Any]:
    data = vars(opp).copy()
    data.pop("sources")
    data["tags_json"] = to_json(data.pop("tags"))
    data["rank_breakdown"] = to_json(data["rank_breakdown"])
    return data


def save_opportunity(con: sqlite3.Connection, opp: OpportunityRow) -> None:
    if opp.eval_digest and "硬条件存疑" not in opp.tags:
        previous = con.execute(
            "SELECT tags_json FROM opportunities WHERE opportunity_id=? AND jd_hash=? AND eval_digest=?",
            (opp.opportunity_id, opp.jd_hash, opp.eval_digest),
        ).fetchone()
        if previous and "硬条件存疑" in json.loads(previous["tags_json"]):
            opp.tags.append("硬条件存疑")
            opp.rank_breakdown["risk_penalty"] = opp.rank_breakdown.get("risk_penalty", 0) - 10
            opp.composite_rank -= 10
    _upsert(con, "opportunities", "opportunity_id", _opportunity_data(opp))


def _save_source(con: sqlite3.Connection, source: SourceRow) -> None:
    data = vars(source).copy()
    evidence = dict(data.pop("raw_evidence"))
    for key in ("extra_evidence", "extra_tags", "employment_type_raw"):
        value = data.pop(key)
        if value or key in evidence:
            evidence[key] = value
    data["raw_evidence_json"] = to_json(evidence)
    _upsert(con, "sources", "source_id", data)


def _match(con: sqlite3.Connection, source: SourceRow) -> Optional[OpportunityRow]:
    company = normalize_company(source.raw_company)
    if not company or company == "未知公司":
        return None
    title = normalize_title(source.raw_title)
    rows = con.execute("""
        SELECT * FROM opportunities o WHERE company_norm=? AND (
            title_norm=? OR (?!='' AND EXISTS (
                SELECT 1 FROM sources s WHERE s.opportunity_id=o.opportunity_id
                AND s.requisition_id=? AND s.requisition_issuer=?
            ))
        )
    """, (company, title, source.requisition_id, source.requisition_id, source.requisition_issuer))
    pool = {row["opportunity_id"]: load_opportunity(con, row) for row in rows}
    match = find_cross_channel_match(
        [vars(opp) for opp in pool.values()], job_title=source.raw_title, title_norm=title,
        city=source.city, clean_jd=source.clean_full_jd, channel=source.channel,
        employment_type=source.employment_type, requisition_id=source.requisition_id,
        requisition_issuer=source.requisition_issuer, team=source.team,
    )
    return pool[match["opportunity_id"]] if match else None


def _ingest_one(
    con: sqlite3.Connection, record: RawSourceRecord, run_id: Optional[str], now_iso: str,
    m0_cfg: Optional[M0Config], versions: Optional[Tuple[str, str]],
) -> Tuple[str, str, bool]:
    found = con.execute("SELECT * FROM sources WHERE channel=? AND source_external_id=?",
                        (record.channel, record.source_external_id)).fetchone()
    prev = _source_from_db(found) if found else None
    source = _source(record, prev, run_id, now_iso)
    if prev:
        row = con.execute("SELECT * FROM opportunities WHERE opportunity_id=?", (prev.opportunity_id,)).fetchone()
        opp = load_opportunity(con, row)
    else:
        opp = _match(con, source)
    if opp is not None and opp.status == "applied":
        source.opportunity_id = opp.opportunity_id
        _save_source(con, source)
        con.execute("""
            UPDATE opportunities SET last_verified_at=?
            WHERE opportunity_id=? AND julianday(last_verified_at)<julianday(?)
        """, (now_iso, opp.opportunity_id, now_iso))
        return opp.opportunity_id, "skipped_applied", False

    before = _opportunity_data(opp) if opp is not None else None
    if opp is None:
        opp = from_source(source, f"opp_{uuid.uuid4().hex}")
        action, changed = "new", True
    else:
        changed = update_sources(opp, source, prev)
        action = "merged" if prev is None else ("changed" if changed else "updated")
    if m0_cfg is not None and versions is not None:
        from .ranker import screen

        had_conflict = "硬条件存疑" in opp.tags
        digest = opp.eval_digest
        screen(opp, m0_cfg, versions, _iso_time(now_iso))
        if had_conflict and digest and opp.eval_digest == digest and "硬条件存疑" not in opp.tags:
            opp.tags.append("硬条件存疑")
            opp.composite_rank -= 10
            opp.rank_breakdown["risk_penalty"] -= 10
    elif not has_jd(opp.job_title, opp.clean_full_jd):
        hold_for_detail(opp)
    if before is None:
        save_opportunity(con, opp)
    else:
        changes = {key: value for key, value in _opportunity_data(opp).items() if before[key] != value}
        if changes:
            assignments = ", ".join(f"{key}=?" for key in changes)
            con.execute(f"UPDATE opportunities SET {assignments} WHERE opportunity_id=? AND status!='applied'",
                        (*changes.values(), opp.opportunity_id))
    _save_source(con, source)
    return opp.opportunity_id, action, changed


def upsert_source_and_opportunity(
    db: JobFlowDB, record: RawSourceRecord, *, run_id: Optional[str] = None,
    now_iso: Optional[str] = None, m0_cfg: Optional[M0Config] = None,
) -> Tuple[str, str, bool]:
    from .ranker import screening_versions

    versions = screening_versions(m0_cfg) if m0_cfg is not None else None
    with db.write_transaction() as con:
        return _ingest_one(con, record, run_id, now_iso or utc_now_iso(), m0_cfg, versions)


def ingest_records(
    db: JobFlowDB, records: Sequence[RawSourceRecord], *, run_id: Optional[str] = None,
    now_iso: Optional[str] = None, m0_cfg: Optional[M0Config] = None,
) -> Dict[str, Any]:
    """Ingest distinct source IDs atomically, preferring complete details over list observations."""
    latest = {}
    for record in records:
        key = record.channel, record.source_external_id
        prior = latest.get(key)
        if prior and (record.skip_detail_refresh or not _has_record_jd(record)):
            if not prior.skip_detail_refresh and _has_record_jd(prior):
                continue
        latest[key] = record

    from .ranker import screening_versions

    ts = now_iso or utc_now_iso()
    versions = screening_versions(m0_cfg) if m0_cfg is not None else None
    counts = {"new_count": 0, "updated_count": 0, "merged_count": 0, "skipped_applied_count": 0}
    seen = set()
    with db.write_transaction() as con:
        for record in latest.values():
            oid, action, _ = _ingest_one(con, record, run_id, ts, m0_cfg, versions)
            seen.add(oid)
            if action == "skipped_applied":
                counts["skipped_applied_count"] += 1
            elif action == "new":
                counts["new_count"] += 1
            else:
                counts["updated_count"] += 1
                counts["merged_count"] += int(action == "merged")
    return {**counts, "seen_opportunity_ids": seen}

def find_possible_duplicate_hints(db: JobFlowDB, opportunity) -> List[Dict[str, Any]]:
    """Surface similar titles for review while keeping each opportunity separate."""
    oid = opportunity["opportunity_id"]
    company = opportunity["company_norm"]
    title = opportunity["job_title"]
    hints = []
    for row in db._connection.execute("""
        SELECT opportunity_id, job_title, title_norm, city, status FROM opportunities
        WHERE company_norm=? AND opportunity_id!=?
    """, (company, oid)):
        score = jaccard_similarity(opportunity["title_norm"], row["title_norm"])
        if (score >= 0.5 and cities_compatible(opportunity["city"], row["city"])
                and not has_team_or_role_conflict(title, row["job_title"])):
            hints.append({"opportunity_id": row["opportunity_id"], "job_title": row["job_title"],
                          "status": row["status"], "title_similarity": round(score, 3)})
    return sorted(hints, key=lambda hint: (-hint["title_similarity"], hint["opportunity_id"]))
