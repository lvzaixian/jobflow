from __future__ import annotations

"""Run collector rounds and maintain opportunity freshness and adoption."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import errno
import hashlib
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional
from urllib.parse import urlsplit

from .collectors.ego_collect import collect_boss, collect_portal, collect_shixiseng, collect_xhs
from .collectors.official_runner import collect_official
from .db import JobFlowDB, to_json
from .dedup import ingest_records, upsert_source_and_opportunity
from .models import RawSourceRecord
from .collectors.batch_ingest import normalize_platform_slug, strip_tracking_url
from .normalize import normalize_company, normalize_title
from .m0 import M0Config, check_m0_changed, has_usable_search_scope
from .normalize import now_shanghai, utc_now_iso
from .paths import safe_json_loads
from .safety import SafetyGuard
from .ranker import rescreen_opportunities
from .verifier import OFFICIAL_VERIFY_CHANNELS, verify_open_opportunities


CHANNELS = ("official", "boss", "xhs", "shixiseng", "portal_ego")
SWEEP_CHANNELS = ("boss", "xhs", "shixiseng")
_ORIGINAL_COLLECT_OFFICIAL = collect_official
COUNT_FIELDS = ("fetched_count", "new_count", "updated_count", "expired_count", "pages_checked")
RUN_META_FIELDS = ("companies", "poster_paths", "poster_needed_paths", "skipped_posters", "covered_channels", "missing_targets")
ROUND_COHORT_KEY = "last_full_opportunity_ids_json"
AUTO_QUEUED_KEY = "last_full_auto_queued_ids_json"


@contextmanager
def m2_lock(db_path: Path) -> Iterator[bool]:
    lock_path = db_path.parent / "runtime" / "m2.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            if not handle.tell():
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
        else:
            import fcntl
        try:
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise
            yield False
        else:
            yield True


def skipped_summary(reason="already_running"):
    return {
        "status": "skipped", "stop_reason": reason, "channels": {},
        **dict.fromkeys(COUNT_FIELDS, 0), "pending_eval_count": 0, "needs_jd_dedup_count": 0,
        "poster_needed_paths": [], "needs_ai_eval": False,
        "expiry": {"verification": {"checked": 0, "newly_closed": 0, "details": []}, "expired_count": 0},
        "m0_search_hash": "", "m0_changed": False, "last_full_run_at": "",
        "new_opportunity_ids": [], "auto_queued_ids": [],
        "auto_pipeline_hint": {"show": False, "reason": reason, "recent_rates": []},
    }


def _was_authorized(db, platform):
    auth = safe_json_loads(db.get_meta(f"auth.platform:{platform}"), {})
    if isinstance(auth, dict) and (auth.get("logged_in") is True or auth.get("last_verified_at")):
        return True
    return db._connection.execute("""
        SELECT 1 FROM crawl_runs WHERE channel=? AND status IN ('success', 'partial')
        AND pages_checked>0 LIMIT 1
    """, (platform,)).fetchone() is not None


def _combined_status(statuses: List[str]) -> str:
    states = {status for status in statuses if not status.startswith("skipped")}
    if not states:
        return "skipped"
    if len(states) == 1:
        return states.pop()
    if states == {"failed", "auth_expired"}:
        return "auth_expired"
    if states <= {"failed", "auth_expired", "paused_risk"}:
        return "paused_risk"
    return "partial"


def _run_channel(
    db: JobFlowDB, m0: M0Config, channel: str, collect: Callable[[str], Dict[str, Any]],
    *, enabled: bool = True,
) -> Dict[str, Any]:
    run_id = db.start_crawl_run(channel, m0.m0_search_hash())
    try:
        result = collect(run_id) if enabled else {"status": "skipped", "stop_reason": "channel_disabled"}
    except Exception as exc:
        result = {"status": "failed", "error_summary": type(exc).__name__, "stop_reason": "collector_error"}
    counts = {name: int(result.get(name) or 0) for name in COUNT_FIELDS}
    status = result.get("status", "failed")
    if status.startswith("skipped_") and status != "skipped_unauthenticated":
        status = "skipped"
    ids = sorted(result.get("seen_opportunity_ids") or [])
    error = result.get("error_summary") or result.get("error") or ""
    stop = result.get("stop_reason") or ""
    meta = {key: result[key] for key in RUN_META_FIELDS if key in result}
    db.finish_crawl_run(run_id, status=status, **counts, stop_reason=stop, error_summary=error, meta=meta)
    return {**result, **counts, "channel": channel, "run_id": run_id, "status": status,
            "stop_reason": stop, "error_summary": error, "seen_opportunity_ids": ids}


def run_official_refresh(
    db: JobFlowDB, m0: M0Config, *, companies: Optional[List[str]] = None, verify_open: bool = True,
) -> Dict[str, Any]:
    return _run_official(db, m0, lambda: collect_official(db, m0, companies=companies), verify_open=verify_open)


def _run_official(db, m0, fetch, *, verify_open):
    def collect(run_id: str) -> Dict[str, Any]:
        batches = fetch()
        records = [record for batch in batches for record in batch.records]
        ingested = ingest_records(db, records, run_id=run_id, m0_cfg=m0)
        outcome = {"status": _combined_status([batch.status for batch in batches]), **ingested,
                   "fetched_count": len(records),
                   "pages_checked": sum(batch.meta.get("pages_checked", 0) for batch in batches),
                   "error_summary": "; ".join(f'{batch.meta.get("company_slug", batch.channel)}: {batch.error_summary}'
                                              for batch in batches if batch.error_summary),
                   "missing_targets": [name for batch in batches for name in batch.meta.get("missing_targets", [])],
                   "companies": [{**batch.meta, "channel": batch.channel, "status": batch.status,
                                  "fetched_count": len(batch.records), "error_summary": batch.error_summary}
                                 for batch in batches]}
        scopes = _official_scopes(db, outcome)
        if verify_open:
            cleanup = _expiry_cleanup(db, m0, verify_open=True, seen=ingested["seen_opportunity_ids"],
                                      scopes=scopes)
            outcome.update(expiry=cleanup, expired_count=cleanup["expired_count"])
        return outcome

    return _run_channel(db, m0, "official", collect, enabled=_enabled(m0, "official"))


def _run_browser_channel(db, m0, channel, collector, *, quick, unattended):
    def collect(run_id):
        if unattended and not _was_authorized(db, channel):
            return {"status": "skipped_unauthenticated", "stop_reason": "never_authorized"}
        options = {"unattended": True} if unattended else {}
        return collector(db, m0, run_id=run_id, quick=quick, **options)

    return _run_channel(db, m0, channel, collect, enabled=_enabled(m0, channel))


def run_boss_refresh(db: JobFlowDB, m0: M0Config, *, quick: bool = False, unattended: bool = False) -> Dict[str, Any]:
    return _run_browser_channel(db, m0, "boss", collect_boss, quick=quick, unattended=unattended)


def run_xhs_refresh(db: JobFlowDB, m0: M0Config, *, quick: bool = False, unattended: bool = False) -> Dict[str, Any]:
    return _run_browser_channel(db, m0, "xhs", collect_xhs, quick=quick, unattended=unattended)


def run_shixiseng_refresh(db: JobFlowDB, m0: M0Config, *, quick: bool = False, unattended: bool = False) -> Dict[str, Any]:
    return _run_browser_channel(db, m0, "shixiseng", collect_shixiseng, quick=quick, unattended=unattended)


def _enabled(m0: M0Config, channel: str) -> bool:
    return m0.collect.channels.get(channel, {}).get("enabled", True)


def run_portal_ego_refresh(
    db: JobFlowDB, m0: M0Config, *, companies: Optional[List[str]] = None, unattended: bool = False,
) -> Dict[str, Any]:
    if (shutil.which("ego-browser") is None or
            unattended and not any(_enabled(m0, name) and _was_authorized(db, name)
                                   for name in (*SWEEP_CHANNELS, "portal_ego"))):
        return {"status": "skipped_unauthenticated", "stop_reason": "browser_unavailable",
                **dict.fromkeys(COUNT_FIELDS, 0)}
    options = {"unattended": True} if unattended else {}
    return _run_channel(db, m0, "portal_ego",
                        lambda run_id: collect_portal(db, m0, companies=companies, run_id=run_id, **options),
                        enabled=_enabled(m0, "official") and _enabled(m0, "portal_ego"))


def _official_scopes(db: JobFlowDB, outcome: Dict[str, Any]) -> Dict[str, set]:
    scopes: Dict[str, set] = {}
    for batch in outcome.get("companies", []):
        slug = batch.get("company_slug")
        if batch["status"] != "success" or not slug or batch.get("zero_records_guard") or batch.get("coverage_complete") is False:
            continue
        channel = batch["channel"]
        if batch["fetched_count"] == 0 and db._connection.execute("""
            SELECT 1 FROM sources WHERE channel=? AND source_status='open'
            AND substr(source_external_id, 1, instr(source_external_id, ':')-1)=? LIMIT 1
        """, (channel, slug)).fetchone():
            batch["zero_records_guard"] = True
            continue
        scopes.setdefault(channel, set()).add(slug)
    return scopes


def _expiry_cleanup(
    db: JobFlowDB, m0: M0Config, *, verify_open: bool, seen: set,
    scopes: Optional[Dict[str, set]],
) -> Dict[str, Any]:
    if verify_open:
        # Probe only admitted public URLs that were not already confirmed live in this round.
        with db.write_transaction() as con:
            limit = con.execute(
                "SELECT count(*) FROM opportunities WHERE status IN ('candidate','queued') AND admitted=1"
            ).fetchone()[0]
        verification = verify_open_opportunities(
            db, statuses=("candidate", "queued"), limit=limit,
            only_admitted=True, skip_opportunity_ids=seen,
        )
    else:
        verification = {"checked": 0, "newly_closed": 0, "details": []}
    seen = set(seen)
    if verify_open and scopes is None:
        # The verifier selects admitted jobs. Also protect unadmitted login-only sources.
        seen.update(row[0] for row in db._connection.execute("""
            SELECT DISTINCT opportunity_id FROM sources WHERE source_status='open'
            AND channel NOT IN (SELECT value FROM json_each(?))
        """, (to_json(sorted(OFFICIAL_VERIFY_CHANNELS)),)))
    seen.update(verification.get("skipped_ttl_opportunity_ids", []))
    seen.update(item["opportunity_id"] for item in verification["details"]
                if item["status"] in ("still_open", "uncertain", "skipped_login_channel"))
    verified_closed = {item["opportunity_id"] for item in verification["details"]
                       if item["status"] == "newly_closed"}
    expired = sum(db.get_opportunity(oid)["status"] == "expired" for oid in verified_closed)
    for scope, companies in (scopes.items() if scopes is not None else [(None, set())]):
        protected = set()
        if companies:
            # Several employers share an ATS channel. Age only the companies whose lists completed.
            with db.write_transaction() as con:
                protected.update(row[0] for row in con.execute("""
                    SELECT DISTINCT opportunity_id FROM sources
                    WHERE channel=? AND source_status='open'
                    AND substr(source_external_id, 1, instr(source_external_id, ':')-1)
                        NOT IN (SELECT value FROM json_each(?))
                """, (scope, to_json(sorted(companies)))))
        expired += db.mark_missing_and_expire(
            seen_opportunity_ids=seen | protected, channel_prefix=scope,
            freshness_max_days=m0.rules.freshness_max_days,
            missing_runs_to_expire=m0.rules.missing_runs_to_expire,
        )
    return {"verification": verification, "expired_count": expired}


def _expire_stale_discovery(
    db: JobFlowDB, m0: M0Config, results: Dict[str, Dict[str, Any]], seen: set, covered: set,
    *, freshness_requires_streak: bool = True,
) -> int:
    """A bounded discovery feed can age by last verification but cannot establish absence."""
    freshness = m0.rules.freshness_max_days
    if freshness is None:
        return 0
    scopes = {"boss": ("boss",), "xhs": ("xhs",), "shixiseng": ("shixiseng",),
              "portal_ego": ("official_portal_ego",)}
    expire_scopes = {scope for name, channels in scopes.items() if name in results
                     and results[name]["status"] in ("success", "shortage")
                     and results[name].get("pages_checked", 0) > 0
                     and results[name].get("coverage_complete") is not False
                     for scope in channels if scope not in covered}
    if not expire_scopes:
        return 0
    with db.write_transaction() as con:
        recent = {row[0] for row in con.execute("""
            SELECT opportunity_id FROM opportunities
            WHERE status='candidate' AND julianday(last_verified_at) >= julianday('now', ?)
        """, (f"-{freshness} days",))}
    return sum(db.mark_missing_and_expire(
        seen_opportunity_ids=seen | recent, channel_prefix=scope,
        freshness_max_days=freshness, missing_runs_to_expire=m0.rules.missing_runs_to_expire,
        freshness_requires_streak=freshness_requires_streak,
    ) for scope in sorted(expire_scopes))


def run_expiry_cleanup(db: JobFlowDB, m0: M0Config, *, verify_open: bool = True) -> Dict[str, Any]:
    return _expiry_cleanup(db, m0, verify_open=verify_open, seen=set(), scopes=None)


def _collect_official_from_path(db_path, m0):
    # The official runner reads known IDs on its calling thread. Own that
    # connection here and return data for ingestion on the main thread.
    with JobFlowDB(db_path) as worker_db:
        return collect_official(worker_db, m0)


def _sweep_auth_alerts(db, m0, selected, results):
    guard = SafetyGuard(db)
    alerts = {}
    for name in selected:
        if name not in SWEEP_CHANNELS or not _enabled(m0, name):
            continue
        result = results.get(name, {})
        auth = safe_json_loads(db.get_meta(f"auth.platform:{name}"), {})
        if ("auth_expired" in (result.get("status"), result.get("stop_reason"))
                or (guard.check_cooldown(name) or {}).get("reason") == "auth_expired"
                or (isinstance(auth, dict) and auth.get("logged_in") is False)):
            alerts[name] = "auth_expired"
    return alerts


def _official_is_fresh(db):
    cutoff = (now_shanghai() - timedelta(hours=48)).isoformat()
    return db._connection.execute("""
        SELECT 1 FROM crawl_runs WHERE channel='official' AND status='success'
        AND julianday(finished_at) >= julianday(?) LIMIT 1
    """, (cutoff,)).fetchone() is not None


def run_quick_sweep(
    db: JobFlowDB, m0: M0Config, *, channels: Optional[List[str]] = None, authorized_only: bool = False,
    include_official: bool = False,
) -> Dict[str, Any]:
    with m2_lock(db.db_path) as acquired:
        if not acquired or not has_usable_search_scope(m0):
            result = skipped_summary("blank_m0" if acquired else "already_running")
            alerts = _sweep_auth_alerts(db, m0, SWEEP_CHANNELS if channels is None else channels, {})
            if alerts:
                result["auth_alerts"] = alerts
            return result
        db.cleanup_stale_running_crawls()
        return _run_quick_sweep(db, m0, channels=channels, authorized_only=authorized_only,
                                include_official=include_official)


run_fast_sweep = run_quick_sweep


def _run_quick_sweep(
    db: JobFlowDB, m0: M0Config, *, channels: Optional[List[str]], authorized_only: bool,
    include_official: bool,
) -> Dict[str, Any]:
    selected = list(dict.fromkeys(SWEEP_CHANNELS if channels is None else channels))
    refreshers = {"boss": run_boss_refresh, "xhs": run_xhs_refresh, "shixiseng": run_shixiseng_refresh}
    unknown = set(selected) - refreshers.keys() - {"official"}
    if unknown:
        raise ValueError(f"Unsupported sweep channels: {', '.join(sorted(unknown))}")
    options = {"unattended": True} if authorized_only else {}
    if ("official" not in selected and
            (include_official or (authorized_only and not _official_is_fresh(db)))):
        selected.append("official")
    results = {
        name: (run_official_refresh(db, m0, verify_open=False) if name == "official"
               else refreshers[name](db, m0, quick=True, **options))
        for name in selected
    }
    poster_paths = list(dict.fromkeys(path for item in results.values()
                                     for path in item.get("poster_needed_paths", [])))
    with db.write_transaction() as con:
        pending, dedup = con.execute("""
            SELECT count(*), coalesce(sum(EXISTS (
                SELECT 1 FROM sources s WHERE s.opportunity_id=o.opportunity_id
                AND json_type(s.raw_evidence_json, '$.needs_jd_dedup')='true'
            )), 0)
            FROM opportunities o WHERE admitted=1 AND status IN ('candidate','queued')
            AND eval_status IN ('pending','stale') AND trim(clean_full_jd)!=''
        """).fetchone()
    return {
        "status": _combined_status([item["status"] for item in results.values()]),
        "channels": {name: {key: item[key] for key in ("status", "stop_reason", "error_summary", *COUNT_FIELDS)
                            if key in item} for name, item in results.items()},
        **{key: sum(item.get(key, 0) for item in results.values())
           for key in ("new_count", "updated_count", "fetched_count")},
        "pending_eval_count": pending,
        "needs_jd_dedup_count": dedup,
        "poster_needed_paths": poster_paths,
        "auth_alerts": _sweep_auth_alerts(db, m0, selected, results),
        "needs_ai_eval": pending > 0 or bool(poster_paths),
    }


def run_full_refresh(
    db: JobFlowDB, m0: M0Config, *, channels: Optional[List[str]] = None, verify_open: bool = True,
    authorized_only: bool = False,
) -> Dict[str, Any]:
    with m2_lock(db.db_path) as acquired:
        if not acquired:
            return skipped_summary()
        if not has_usable_search_scope(m0):
            return skipped_summary("blank_m0")
        db.cleanup_stale_running_crawls()
        return _run_full_refresh(db, m0, channels=channels, verify_open=verify_open, authorized_only=authorized_only)


def _run_full_refresh(
    db: JobFlowDB, m0: M0Config, *, channels: Optional[List[str]], verify_open: bool, authorized_only: bool,
) -> Dict[str, Any]:
    aliases = {"official_portal_ego": "portal_ego", "portal": "portal_ego"}
    selected = list(dict.fromkeys(aliases.get(name, name) for name in (CHANNELS if channels is None else channels)))
    unknown = set(selected) - set(CHANNELS)
    if unknown:
        raise ValueError(f"Unsupported refresh channels: {', '.join(sorted(unknown))}")
    if authorized_only and "official" not in selected:
        selected.append("official")

    if not any(_enabled(m0, channel) for channel in selected):
        return {**skipped_summary("no_channels_collected"),
                "channels": {name: {"status": "skipped", "stop_reason": "channel_disabled",
                                   **dict.fromkeys(COUNT_FIELDS, 0)} for name in selected},
                "last_full_run_at": db.get_meta("last_full_run_at")}

    if m0.workflow.m3_trigger == "manual_select" and db.get_meta(ROUND_COHORT_KEY) not in ("", "[]"):
        record_adoption_snapshot(db)
    change = check_m0_changed(db, m0)
    if change["changed"]:
        rescreen_opportunities(db, m0)
    # Capture the current pool boundary so same-second runs have distinct cohorts.
    with db.write_transaction() as con:
        before = con.execute("SELECT coalesce(max(rowid), 0) FROM opportunities").fetchone()[0]

    options = {"unattended": True} if authorized_only else {}
    refreshers = {
        "official": lambda: run_official_refresh(db, m0, verify_open=False),
        "boss": lambda: run_boss_refresh(db, m0, **options),
        "xhs": lambda: run_xhs_refresh(db, m0, **options),
        "shixiseng": lambda: run_shixiseng_refresh(db, m0, **options),
        "portal_ego": lambda: run_portal_ego_refresh(db, m0, **options),
    }
    overlap = ("official" in selected and len(selected) > 1 and _enabled(m0, "official")
               and collect_official is _ORIGINAL_COLLECT_OFFICIAL
               and str(db.db_path) != ":memory:")
    if overlap:
        with ThreadPoolExecutor(max_workers=1) as executor:
            official = executor.submit(_collect_official_from_path, db.db_path.resolve(), m0)
            browser_results = {name: refreshers[name]() for name in selected if name != "official"}
            official_result = _run_official(db, m0, official.result, verify_open=False)
        results = {name: official_result if name == "official" else browser_results[name] for name in selected}
    else:
        results = {name: refreshers[name]() for name in selected}
    overall = _combined_status([item["status"] for item in results.values()])
    if overall == "skipped":
        return {**skipped_summary("no_channels_collected"), "channels": results,
                "m0_search_hash": change["current_hash"], "m0_changed": change["changed"],
                "last_full_run_at": db.get_meta("last_full_run_at")}
    seen = {oid for outcome in results.values() for oid in outcome.get("seen_opportunity_ids", [])}
    scopes = _official_scopes(db, results.get("official", {}))
    for name in (*SWEEP_CHANNELS, "portal_ego"):
        outcome = results.get(name, {})
        if outcome.get("status") == "success":
            for scope in outcome.get("covered_channels", []):
                scopes.setdefault(scope, set())
    if change["changed"] and change["last_hash"]:
        scopes = {}

    expiry = _expiry_cleanup(db, m0, verify_open=verify_open, seen=seen, scopes=scopes)
    if not (change["changed"] and change["last_hash"]):
        seen.update(expiry["verification"].get("skipped_ttl_opportunity_ids", []))
        expiry["expired_count"] += _expire_stale_discovery(
            db, m0, results, seen, set(scopes), freshness_requires_streak=verify_open,
        )
    with db.write_transaction() as con:
        run_ids = [item["run_id"] for item in results.values() if "run_id" in item]
        cohort = [row[0] for row in con.execute("""
            SELECT o.opportunity_id FROM opportunities o WHERE o.rowid > ?
            AND EXISTS (SELECT 1 FROM sources s WHERE s.opportunity_id=o.opportunity_id
                        AND s.last_run_id IN (SELECT value FROM json_each(?)))
            ORDER BY o.rowid
        """, (before, to_json(run_ids)))]
        run_at = utc_now_iso()
        cohort_id = run_ids[0] if run_ids else ""
        metadata = {f"m2.cohort:{oid}": cohort_id for oid in cohort if cohort_id}
        if any(result.get("coverage_complete") is not False and result["status"] == "success"
               and (result.get("pages_checked") or result.get("fetched_count") or result.get("seen_opportunity_ids"))
               for result in results.values()):
            metadata.update(last_full_m0_hash=change["current_hash"], last_full_run_at=run_at)
        if cohort:
            metadata.update({ROUND_COHORT_KEY: to_json(cohort), "last_full_run_ids_json": to_json(run_ids),
                             AUTO_QUEUED_KEY: "[]"})
        con.executemany("""INSERT INTO meta(key,value,updated_at) VALUES (?,?,?)
                           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                        [(key, value, run_at) for key, value in metadata.items()])
    run_at = db.get_meta("last_full_run_at")
    queued = apply_auto_pipeline_queue(db, m0, opportunity_ids=cohort)
    expired = expiry["expired_count"] + sum(item.get("expired_count", 0) for item in results.values())
    return {"status": overall,
            "channels": results, "expiry": expiry, "expired_count": expired,
            "m0_search_hash": change["current_hash"], "m0_changed": change["changed"],
            "last_full_run_at": run_at, "new_opportunity_ids": cohort, "auto_queued_ids": queued,
            "auto_pipeline_hint": should_show_auto_pipeline_hint(db, m0)}


def _meta_list(db, key, default=None):
    value = safe_json_loads(db.get_meta(key), default)
    return value if isinstance(value, list) else default


def _adoption_history(db: JobFlowDB) -> List[Dict[str, Any]]:
    return [item for item in _meta_list(db, "adoption_history_json", []) if isinstance(item, dict)][-5:]


def record_adoption_snapshot(db: JobFlowDB, *, used_select_all: bool = False) -> Dict[str, Any]:
    with db.write_transaction() as con:
        run_at = db.get_meta("last_full_run_at")
        cohort = _meta_list(db, ROUND_COHORT_KEY)
        cohort = to_json(cohort) if cohort is not None else ""
        run_ids = _meta_list(db, "last_full_run_ids_json", [])
        total, adopted = con.execute("""
            SELECT count(*), coalesce(sum(status IN ('queued','applied')), 0)
            FROM opportunities WHERE eval_status='matched' AND admitted=1
            AND ((? != '' AND opportunity_id IN (SELECT value FROM json_each(?)))
                 OR (? = '' AND ? != '' AND julianday(first_seen_at) >= julianday(?)))
        """, (cohort, cohort or "[]", cohort, run_at, run_at)).fetchone()
        entry = {"run_at": run_at or utc_now_iso(), "new_matched": total, "queued_or_applied": adopted,
                 "rate": adopted / total if total else 0.0, "used_select_all": used_select_all}
        if not run_at and not used_select_all:
            return entry
        history = _adoption_history(db)
        if run_ids:
            entry["run_ids"] = run_ids
        previous = history[-1] if history else {}
        same_round = previous.get("run_ids") == run_ids if run_ids else previous.get("run_at") == entry["run_at"]
        if same_round:
            entry["used_select_all"] = used_select_all or previous.get("used_select_all", False)
            history[-1] = entry
        else:
            history.append(entry)
        con.execute("UPDATE meta SET value=?, updated_at=? WHERE key='adoption_history_json'",
                    (to_json(history[-5:]), utc_now_iso()))
    return entry


def should_show_auto_pipeline_hint(db: JobFlowDB, m0: M0Config) -> Dict[str, Any]:
    history = _adoption_history(db)
    rates = [item.get("rate", 0.0) for item in history]
    reason = "insufficient_adoption"
    if m0.workflow.m3_trigger != "manual_select":
        reason = "auto_pipeline_enabled"
    elif db.get_meta("auto_pipeline_hint_dismissed", "0") == "1":
        reason = "dismissed"
    elif any(item.get("used_select_all") for item in history):
        reason = "used_select_all"
    elif any(a >= 0.60 and b >= 0.60 for a, b in zip(rates, rates[1:])):
        reason = "consecutive_high_adoption"
    return {"show": reason in ("used_select_all", "consecutive_high_adoption"),
            "reason": reason, "recent_rates": rates}


def apply_auto_pipeline_queue(
    db: JobFlowDB, m0: M0Config, *, opportunity_ids: Optional[List[str]] = None,
) -> List[str]:
    workflow = m0.workflow
    if workflow.m3_trigger != "auto_pipeline" or workflow.auto_prepare_cap <= 0:
        return []
    with db.write_transaction() as con:
        current = _meta_list(db, ROUND_COHORT_KEY, [])
        ids = opportunity_ids if opportunity_ids is not None else current
        by_cohort = {}
        for oid in dict.fromkeys(ids):
            owner = db.get_meta(f"m2.cohort:{oid}")
            if owner or oid in current:
                by_cohort.setdefault(owner, []).append(oid)
        selected = []
        for cohort, batch in by_cohort.items():
            key = f"m2.auto_queued:{cohort}" if cohort else AUTO_QUEUED_KEY
            already = _meta_list(db, key, [])
            remaining = max(0, workflow.auto_prepare_cap - len(already))
            chosen = [row[0] for row in con.execute("""
                SELECT opportunity_id FROM opportunities AS o
                WHERE status='candidate' AND admitted=1 AND eval_status='matched' AND ai_fit_level>=?
                AND eval_digest=?
                AND opportunity_id NOT IN (SELECT value FROM json_each(?))
                AND opportunity_id IN (SELECT value FROM json_each(?))
                AND NOT EXISTS (SELECT 1 FROM json_each(o.tags_json) WHERE value='硬条件存疑')
                AND NOT EXISTS (SELECT 1 FROM sources s WHERE s.opportunity_id=o.opportunity_id
                                AND (s.channel IN ('manual','community','official_custom')
                                OR json_extract(s.raw_evidence_json, '$.manual_import')=1))
                ORDER BY composite_rank DESC, ai_fit_level DESC, first_seen_at DESC, opportunity_id LIMIT ?
            """, (workflow.auto_prepare_min_fit, m0.m0_search_hash(), to_json(already), to_json(batch), remaining))]
            if not chosen:
                continue
            stamp = utc_now_iso()
            con.executemany("UPDATE opportunities SET status='queued', status_updated_at=? WHERE opportunity_id=?",
                            [(stamp, oid) for oid in chosen])
            for ledger in {key, AUTO_QUEUED_KEY} if any(oid in current for oid in chosen) else {key}:
                con.execute("""INSERT INTO meta(key,value,updated_at) VALUES (?,?,?)
                               ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                            (ledger, to_json(already + chosen), stamp))
            selected.extend(chosen)
        return selected


def apply_eval_and_queue(db: JobFlowDB, packet, m0: M0Config) -> dict:
    result = db.apply_eval_results(packet, m0.m0_search_hash(), m0=m0)
    return {**result, "auto_queued_ids": apply_auto_pipeline_queue(db, m0, opportunity_ids=result["evaluated_ids"])}


def ingest_manual_opportunity(
    db: JobFlowDB, m0: Optional[M0Config] = None, *, company: str, title: str, city: str = "",
    url: str = "", email: str = "", apply_method: str = "", apply_target: str = "", jd: str = "",
    channel: str = "manual", source_external_id: str = "",
) -> dict:
    from .delivery.email_delivery import validate_email_address

    if db.get_meta("demo_seed") == "1":
        raise ValueError("演示数据库仅使用合成来源")
    if not company.strip() or not title.strip():
        raise ValueError("请填写公司和岗位标题")
    def validated_url(value):
        if not value:
            return ""
        try:
            parts = urlsplit(value.strip())
            port = parts.port
            cleaned = strip_tracking_url(value)
        except ValueError:
            cleaned = ""
        if not cleaned or port == 0 or any(char.isspace() or char == '\\' or ord(char) < 32 for char in value.strip()):
            raise ValueError("岗位链接须为有效 HTTP(S) 地址")
        return cleaned

    source_url = validated_url(url)
    method = apply_method or ("email" if email else "portal" if url else "")
    if method not in ("", "email", "portal", "wechat", "dm", "referral_code"):
        raise ValueError("无效的投递方式")
    target = (apply_target or (email if method == "email" else source_url if method == "portal" else "")).strip()
    if method == "portal":
        target = validated_url(target)
        if not target:
            raise ValueError("官网投递须提供有效 HTTP(S) 地址")
    if method == "email" and not validate_email_address(target):
        raise ValueError("投递邮箱格式无效")
    channel = normalize_platform_slug(channel)
    identity = source_url or to_json([normalize_company(company), normalize_title(title), city.strip()])
    external_id = source_external_id.strip() or "manual:" + hashlib.sha256(f"{channel}:{identity}".encode()).hexdigest()[:16]
    record = RawSourceRecord(channel, external_id, source_url, company.strip(), title.strip(), jd,
                             city=city.strip(), apply_method=method, apply_target=target,
                             raw_evidence={"manual_import": True})
    oid, action, changed = upsert_source_and_opportunity(db, record, m0_cfg=m0)
    source = next(row for row in db.get_sources_for_opportunity(oid)
                  if row["channel"] == channel and row["source_external_id"] == external_id)
    return {"opportunity_id": oid, "source_id": source["source_id"], "created": action == "new",
            "action": action, "jd_changed": changed}
