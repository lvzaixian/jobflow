from __future__ import annotations

"""Read-only wrappers for the packaged ego-browser collection scripts."""

from pathlib import Path
from typing import Any, Dict, List, Optional

from ..auth import record_platform_auth
from ..db import JobFlowDB, to_json
from ..dedup import ingest_records
from ..ego_runner import run_ego_script
from ..m0 import M0Config
from ..models import CollectorResult, RawSourceRecord
from ..normalize import normalize_company
from ..paths import XHS_POSTER_DIR
from ..safety import SafetyGuard
from .batch_ingest import GENERIC_BATCH_SCHEMA_VERSION, parse_generic_batch_payload, strip_tracking_url
from .xhs_ingest import export_known_xhs_note_ids, ingest_xhs_posts


# Public entry points for deferred registry entries whose YAML supplies no URL.
_DEFERRED_PORTAL_URLS = {
    "alibaba": "https://campus-talent.alibaba.com/campus/index",
    "anker": "https://career.anker.com.cn/universities/recruitment/jobPosts/",
    "antgroup": "https://talent.antgroup.com/campus-full-list",
    "apple_cn": "https://jobs.apple.com/zh-cn/search?location=china-CHNC",
    "deepseek": "https://talent.deepseek.com/",
    "didi": "https://talent.didiglobal.com/campus/",
    "dji": "https://apply.careers.dji.com/social-recruitment/dji/168240?locale=zh-CN",
    "liauto": "https://www.lixiang.com/employ/campus/list.html?fromJob=1",
    "microsoft_cn": "https://apply.careers.microsoft.com/careers?hl=en&location=China",
    "moonshot": "https://app.mokahr.com/campus-recruitment/moonshot/148507#/",
    "paypal_cn": "https://paypal.eightfold.ai/careers?location=China",
    "sensetime": "https://hr-jobs.sensetime.com/edu/position",
    "shein": "https://careers.shein.cn/All-Jobs",
    "stepfun": "https://app.mokahr.com/campus-recruitment/step/94905#/",
    "tesla_cn": "https://intr.tesla.cn/tesla/home",
    "unitree": "https://www.unitree.com/cn/position/",
    "wps": "https://join.wps.cn/campus-recruitment/wps/41436#/",
    "xiaomi": "https://hr.xiaomi.com/opportunities.html",
    "zhipu": "https://www.zhipuai.cn/zh/joinus",
}


def _result(result: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": result.get("status") or "failed",
        "pages_checked": result.get("pages_checked") or 0,
        "stop_reason": result.get("stop_reason") or "",
        "error": result.get("error") or "",
    }


def _cooldown_result(guard: SafetyGuard, platform: str) -> Optional[Dict[str, Any]]:
    if cooldown := guard.check_cooldown(platform, prune=True):
        reason = cooldown.get("reason") or "paused_risk"
        return {**_result({"status": reason, "stop_reason": f"cooldown:{reason}"}), "cooldown": cooldown}
    return None


def _run_collection(
    guard: SafetyGuard, m0: M0Config, platform: str, script: str, config: Dict[str, Any],
    *, timeout: int, quick: bool = False, budget: Optional[Dict[str, int]] = None,
    unattended: bool = False,
) -> Dict[str, Any]:
    budget = budget if budget is not None else guard.remaining_budget(platform)
    if not budget["pages"] or not budget["details"]:
        return _result({"status": "skipped", "stop_reason": "daily_budget_exhausted"})
    fingerprint = m0.m0_search_hash()
    cursor = guard.get_cursor(platform, fingerprint=fingerprint)
    if "next_query_idx" not in cursor:
        cursor = guard.get_cursor(platform)
    query_count = len(config.get("keywords", [])) * max(len(config.get("cities", [])), 1)
    page_budget = min(budget["pages"], 1 + min(max(query_count, 1), 4)) if quick else budget["pages"]
    rotation = {"start_company_index": cursor.get("next_query_idx", 0)} if platform == "portal_ego" else {}
    if platform != "portal_ego":
        rows = guard.db._connection.execute("""
            SELECT source_url, source_external_id FROM sources
            WHERE channel=? AND source_status='open'
            ORDER BY last_seen_at DESC, source_id LIMIT 2000
        """, (platform,))
        known_keys = set()
        for url, external_id in rows:
            if url:
                known_keys.add(url)
            known_keys.add(external_id)
            known_keys.add(external_id.rsplit(":", 1)[-1])
        rotation = {"start_query_index": cursor.get("next_query_idx", 0), "known_keys": sorted(known_keys)}
        if quick:
            rotation["max_queries"] = 4
    result = run_ego_script(script, {
        **config,
        **rotation,
        "quick": quick,
        "unattended": unattended,
        "max_pages_budget": page_budget,
        "max_details_budget": min(budget["details"], 10) if quick else budget["details"],
        "blocked_companies": list(m0.rules.blocked_companies),
        "excluded_title_keywords": list(m0.rules.excluded_title_keywords),
    }, timeout=min(timeout, 90 if quick else 600))
    pages = result.get("pages_checked") or 0
    details = result.get("details_checked")
    if details is None:
        details = len(result.get("records") or result.get("posts") or [])
    guard.record_usage(platform, pages=pages, details=details)
    next_query_idx = result.get("next_query_idx")
    if type(next_query_idx) is int and next_query_idx >= 0:
        guard.update_cursor(platform, fingerprint=fingerprint, next_query_idx=next_query_idx)
    if result.get("status") in SafetyGuard.DEFAULT_COOLDOWN_MINUTES:
        result = {**result, "cooldown": guard.set_cooldown(platform, result["status"])}
    elif result.get("status") == "success" and (pages or details):
        guard.clear_cooldown(platform)
    if pages > 0 and result.get("status") not in SafetyGuard.DEFAULT_COOLDOWN_MINUTES:
        record_platform_auth(guard.db, platform, {"logged_in": True})
    return result


def _limit(settings, key, default, quick, cap):
    value = settings.get(key, default)
    return min(value, cap) if quick else value


def _with_ingest(result: Dict[str, Any], stats: Dict[str, Any], status: str, error: str) -> Dict[str, Any]:
    summary = {**stats, **_result(result)}
    if summary["status"] == "success" and status != "success":
        summary["status"] = status
    summary["error"] = summary["error"] or error
    summary["error_summary"] = summary["error"]
    for key in ("coverage_complete", "next_query_idx"):
        if key in result:
            summary[key] = result[key]
    if "cooldown" in result:
        summary["cooldown"] = result["cooldown"]
    return summary


def _parse_records(result: Dict[str, Any], channel: str) -> CollectorResult:
    items = result.get("records", [])
    if isinstance(items, list):
        # The packaged scripts own the ID format. Preserve it for incremental runs.
        items = [
            {**item, "channel": channel, "source_platform": channel, "external_id": item["source_external_id"]}
            if isinstance(item, dict) and item.get("source_external_id") else None
            for item in items
        ]
    return parse_generic_batch_payload({
        "schema_version": GENERIC_BATCH_SCHEMA_VERSION,
        "source_platform": channel,
        "items": items,
    }, preserve_external_ids=True)


def _boss_source_ids(db: JobFlowDB, external_ids: List[str]) -> Dict[str, str]:
    if not external_ids:
        return {}
    bare_ids = {external_id.removeprefix("boss:") for external_id in external_ids}
    candidates = sorted(bare_ids | {f"boss:{external_id}" for external_id in bare_ids})
    with db.write_transaction() as con:
        rows = con.execute("""
            SELECT source_external_id, opportunity_id FROM sources
            WHERE channel='boss' AND source_external_id IN (SELECT value FROM json_each(?))
        """, (to_json(candidates),)).fetchall()
    return {row["source_external_id"]: row["opportunity_id"] for row in rows}


def collect_boss(
    db: JobFlowDB, m0: M0Config, *, run_id: Optional[str] = None, quick: bool = False,
    unattended: bool = False,
) -> Dict[str, Any]:
    channel = "boss"
    guard = SafetyGuard(db)
    if cooldown := _cooldown_result(guard, channel):
        return cooldown
    settings = m0.collect.channels.get(channel, {})
    keywords = m0.effective_keywords(channel)
    include_feed = settings.get("include_feed", True)
    if not keywords and not include_feed:
        return _result({"status": "skipped", "stop_reason": "no_keywords"})
    known = db.known_external_ids([channel])[channel]
    max_jobs = _limit(settings, "max_jobs_per_keyword", 25, quick, 12)
    max_pages = _limit(settings, "max_pages_per_keyword", 4, quick, 1)
    max_feed_jobs = _limit(settings, "max_feed_jobs", 25, quick, 15)
    max_feed_pages = _limit(settings, "max_feed_pages", 8, quick, 1)
    search_timeout = max(1, len(m0.collect.cities)) * len(keywords) * (max_jobs * 8 + max_pages * 5)
    feed_timeout = max_feed_jobs * 8 + max_feed_pages * 5 if include_feed else 0
    timeout = max(120, search_timeout + feed_timeout)
    result = _run_collection(guard, m0, channel, "boss_collect.mjs", {
        "task_name": "jobflow-boss-collect",
        "cities": list(m0.collect.cities),
        "keywords": keywords,
        "known_external_ids": sorted(known | {key.removeprefix("boss:") for key in known}),
        "max_jobs_per_keyword": max_jobs,
        "max_pages_per_keyword": max_pages,
        "include_feed": include_feed,
        "max_feed_jobs": max_feed_jobs,
        "max_feed_pages": max_feed_pages,
    }, timeout=timeout, quick=quick, unattended=unattended)
    parsed = _parse_records(result, channel)
    contacted = set()
    for key in ("contacted_job_ids", "already_contacted_ids"):
        ids = result.get(key)
        if isinstance(ids, list):
            contacted.update(value.strip() for value in ids if isinstance(value, str) and value.strip())
    contacted = sorted(contacted)
    existing = _boss_source_ids(db, contacted)
    identities = {value.removeprefix("boss:") for value in existing}
    identities.update(record.source_external_id.removeprefix("boss:") for record in parsed.records)
    # The script can confirm an existing conversation even when the JD is unreadable.
    placeholders = [
        RawSourceRecord(
            channel=channel, source_external_id=external_id, source_url="",
            company_name="", job_title="", clean_full_jd="", apply_method="boss_chat",
            raw_evidence={"already_contacted": True},
        )
        for external_id in sorted({value.removeprefix("boss:") for value in contacted} - identities)
    ]
    synced = db.batch_mark_contacted(sorted(set(existing.values()))) if existing else 0
    stats = ingest_records(db, [*parsed.records, *placeholders], run_id=run_id, m0_cfg=m0)
    newly_seen = set(_boss_source_ids(db, contacted).values()) - set(existing.values())
    if newly_seen:
        synced += db.batch_mark_contacted(sorted(newly_seen))
    return _with_ingest(result, {
        **stats, "fetched_count": len(parsed.records),
        "applied_count": synced, "already_contacted_ids": contacted,
    }, parsed.status, parsed.error_summary)


def collect_xhs(
    db: JobFlowDB,
    m0: M0Config,
    *,
    run_id: Optional[str] = None,
    poster_dir: Optional[Path] = None,
    quick: bool = False,
    unattended: bool = False,
) -> Dict[str, Any]:
    channel = "xhs"
    guard = SafetyGuard(db)
    if cooldown := _cooldown_result(guard, channel):
        return cooldown
    settings = m0.collect.channels.get(channel, {})
    keywords = m0.effective_keywords(channel)
    scan_feed = settings.get("scan_feed", True)
    if not keywords and not scan_feed:
        return _result({"status": "skipped", "stop_reason": "no_xhs_targets"})
    max_posts = _limit(settings, "max_new_posts_per_keyword", 15, quick, 10)
    timeout = max(120, (len(keywords) + int(scan_feed)) * (max_posts * 20 + 30))
    result = _run_collection(guard, m0, channel, "xhs_collect.mjs", {
        "task_name": "jobflow-xhs-collect",
        "cities": list(m0.collect.cities),
        "keywords": keywords,
        "known_note_ids": export_known_xhs_note_ids(db),
        "max_new_posts_per_keyword": max_posts,
        "scan_feed": scan_feed,
        "max_pages_per_keyword": _limit(settings, "max_pages_per_keyword", 18, quick, 2),
        "max_feed_pages": _limit(settings, "max_feed_pages", 8, quick, 1),
        "poster_dir": str(Path(poster_dir or XHS_POSTER_DIR).resolve()),
    }, timeout=timeout, quick=quick, unattended=unattended)
    posts = result.get("posts", [])
    stats = ingest_xhs_posts(db, m0, posts, run_id=run_id)
    poster_paths = {}
    poster_needed_paths = {}
    if isinstance(posts, list):
        for post in posts:
            paths = post.get("poster_paths") if isinstance(post, dict) else None
            if isinstance(paths, list):
                usable = dict.fromkeys(path for path in paths if isinstance(path, str) and path)
                poster_paths.update(usable)
                if post.get("poster_needed") is not False:
                    poster_needed_paths.update(usable)
    return _with_ingest(result, {
        **stats, "posts": posts, "poster_paths": list(poster_paths),
        "poster_needed_paths": list(poster_needed_paths),
        "skipped_posters": result.get("skipped_posters", 0),
        "skipped_known_count": result.get("skipped_known_count", 0),
    }, stats["status"], stats["error_summary"])


def collect_shixiseng(
    db: JobFlowDB, m0: M0Config, *, run_id: Optional[str] = None, quick: bool = False,
    unattended: bool = False,
) -> Dict[str, Any]:
    channel = "shixiseng"
    guard = SafetyGuard(db)
    if cooldown := _cooldown_result(guard, channel):
        return cooldown
    settings = m0.collect.channels.get(channel, {})
    keywords = m0.effective_keywords(channel)
    include_feed = settings.get("include_feed", True)
    if not keywords and not include_feed:
        return _result({"status": "skipped", "stop_reason": "no_keywords"})
    max_jobs = _limit(settings, "max_jobs_per_keyword", 25, quick, 12)
    max_pages = _limit(settings, "max_pages_per_keyword", 3, quick, 1)
    scopes = max(1, len(m0.collect.cities)) * len(keywords) + int(include_feed)
    result = _run_collection(guard, m0, channel, "shixiseng_collect.mjs", {
        "task_name": "jobflow-shixiseng-collect",
        "cities": list(m0.collect.cities),
        "keywords": keywords,
        "known_external_ids": sorted(db.known_external_ids([channel])[channel]),
        "include_feed": include_feed,
        "max_jobs_per_keyword": max_jobs,
        "max_pages_per_keyword": max_pages,
        "max_feed_jobs": _limit(settings, "max_feed_jobs", 20, quick, 15),
        "max_feed_pages": _limit(settings, "max_feed_pages", 4, quick, 1),
    }, timeout=max(120, scopes * (max_jobs * 8 + max_pages * 5)), quick=quick, unattended=unattended)
    parsed = _parse_records(result, channel)
    stats = ingest_records(db, parsed.records, run_id=run_id, m0_cfg=m0)
    return _with_ingest(result, {**stats, "fetched_count": len(parsed.records)}, parsed.status, parsed.error_summary)


def collect_portal(
    db: JobFlowDB,
    m0: M0Config,
    *,
    companies: Optional[List[str]] = None,
    run_id: Optional[str] = None,
    registry_path: Optional[Path] = None,
    unattended: bool = False,
) -> Dict[str, Any]:
    from .official_runner import select_deferred_companies

    channel = "official_portal_ego"
    if db.get_meta("demo_seed") == "1":
        return _result({"status": "skipped", "stop_reason": "demo_mode"})
    platform = "portal_ego"
    guard = SafetyGuard(db)
    if cooldown := _cooldown_result(guard, platform):
        return cooldown
    budget = guard.remaining_budget(platform)
    settings = m0.collect.channels.get("portal_ego", {})
    urls = settings.get("portal_urls") or {}
    max_items = settings.get("max_items_per_company", 20)
    targets = []
    missing_targets = []
    blocked = {normalize_company(company) for company in m0.rules.blocked_companies if company}
    for entry in select_deferred_companies(m0, companies, registry_path=registry_path):
        slug = entry["slug"]
        if normalize_company(entry["company_name"]) in blocked:
            continue
        url = urls.get(slug) or entry.get("portal_url") or entry.get("url") or _DEFERRED_PORTAL_URLS.get(slug)
        try:
            url = strip_tracking_url(url)
        except ValueError:
            url = ""
        if not url:
            missing_targets.append(slug)
            continue
        targets.append({
            "company_id": slug,
            "company_name": entry["company_name"],
            "url": url,
            "keywords": m0.effective_keywords("default")[:2],
            "cities": list(m0.collect.cities),
            "max_items": max_items,
        })
    if not targets:
        return {
            **_result({"status": "skipped", "stop_reason": "missing_targets" if missing_targets else "no_targets"}),
            "missing_targets": missing_targets,
        }

    known = db.known_external_ids([channel])[channel]
    timeout = max(120, sum(
        max_items * 8 + 30 * max(1, len(target["keywords"])) * max(1, len(target["cities"]))
        for target in targets
    ))
    result = _run_collection(guard, m0, platform, "portal_collect.mjs", {
        "task_name": "jobflow-portal-collect",
        "targets": targets,
        "known_external_ids": sorted(known),
    }, timeout=timeout, budget=budget, unattended=unattended)
    parsed = _parse_records(result, channel)
    stats = ingest_records(db, parsed.records, run_id=run_id, m0_cfg=m0)
    status, error = parsed.status, parsed.error_summary
    if missing_targets and status == "success":
        status, error = "partial", "Deferred companies need portal URLs"
    return _with_ingest(result, {
        **stats, "fetched_count": len(parsed.records), "missing_targets": missing_targets,
    }, status, error)
