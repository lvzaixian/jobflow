from collections import Counter
from datetime import timedelta
from threading import Barrier, Event, get_ident

from jobflow import lifecycle
from jobflow.collectors import official_runner
from jobflow.db import JobFlowDB
from jobflow.dedup import ingest_records, upsert_source_and_opportunity
from jobflow.jd_format import format_jd
from jobflow.m0 import M0Config, TargetTrack
from jobflow.models import CollectorResult, MISSING_JD, RawSourceRecord
from jobflow.normalize import now_shanghai, utc_now_iso
from jobflow.safety import SafetyGuard
from jobflow.verifier import verify_open_opportunities


JD = "岗位职责：1、分析实验指标；2、跟进版本上线。任职要求：具备项目经验。" * 4


def record(key, url=None, jd=JD):
    return RawSourceRecord("official_direct", key, url or f"https://jobs.example/{key}",
                           key, f"{key}实习生", jd)


def test_daily_safety_quotas_roll_over_and_health_updates(tmp_path, monkeypatch):
    now = now_shanghai()
    monkeypatch.setattr("jobflow.safety.now_shanghai", lambda: now)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        guard = SafetyGuard(db)
        assert guard.remaining_budget("boss", send_limit=2) == {"pages": 80, "details": 45, "sends": 2}
        assert guard.record_usage("boss", pages=81, details=4, sends=1)["pages"] == 81
        assert guard.remaining_budget("boss", send_limit=2) == {"pages": 0, "details": 41, "sends": 1}
        cooldown = guard.set_cooldown("boss", "paused_risk")
        assert guard.check_cooldown("boss") == cooldown
        cursor = guard.update_cursor("boss", "上海", "cfg", last_ids=["a"], low_yield_streak=2, meta={"page": 2})
        assert guard.get_cursor("boss", "上海", "cfg") == cursor
        assert guard.get_cursor("boss", "上海", "different")["last_ids"] == []
        run_id = db.start_crawl_run("boss")
        db.finish_crawl_run(run_id, status="success")
        health, = guard.platform_health_summary(("boss",))
        assert health["latest_run"]["run_id"] == run_id
        assert health["daily_usage"]["details"] == 4 and health["cooldown"] == cooldown
        now += timedelta(days=1)
        assert guard.remaining_budget("boss")["pages"] == 80
        assert guard.check_cooldown("boss") is None
        guard.set_cooldown("boss", "auth_expired")
        guard.clear_cooldown("boss")
        assert guard.check_cooldown("boss") is None


def test_verifier_48h_ttl_protects_missing_streak(tmp_path, monkeypatch):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        fresh, *_ = upsert_source_and_opportunity(db, record("fresh"))
        stale, *_ = upsert_source_and_opportunity(db, record("stale"))
        now = now_shanghai()
        for oid, age in [(fresh, 47), (stale, 49)]:
            with db.write_transaction() as con:
                con.execute("UPDATE sources SET last_verified_at=? WHERE opportunity_id=?",
                            (utc_now_iso(now - timedelta(hours=age)), oid))
        checked = []

        def fetch(url):
            checked.append(url)
            return 200, url, "Open position"

        verification = verify_open_opportunities(db, fetch_fn=fetch)
        assert checked == ["https://jobs.example/stale"]
        assert verification["skipped_ttl_opportunity_ids"] == [fresh]
        monkeypatch.setattr(lifecycle, "verify_open_opportunities",
                            lambda *a, **kw: {**verification, "details": []})
        lifecycle.run_expiry_cleanup(db, M0Config())
        assert db.get_opportunity(fresh)["missing_streak"] == 0


def test_verifier_coalesces_urls_breaks_rate_limited_host_and_preserves_status(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        shared = "https://jobs.example/shared"
        closed = {upsert_source_and_opportunity(db, record(key, shared))[0] for key in ("applied", "queued")}
        assert len(closed) == 2
        applied, queued = sorted(closed)
        db.record_application(applied, applied_channel="portal")
        assert db.set_status(queued, "queued")
        for key in ("a", "b"):
            upsert_source_and_opportunity(db, record(key, f"https://limited.example/{key}"))
        calls = Counter()

        def fetch(url):
            calls[url] += 1
            return (429 if "limited.example" in url else 410), url, ""

        result = verify_open_opportunities(db, include_all_open=True, ttl_hours=0, fetch_fn=fetch, delay_range=(0, 0))
        assert result["checked"] == 2 and calls[shared] == 1
        assert result["rate_limited_domains"] == ["limited.example"]
        assert result["newly_closed"] == 2 and result["uncertain"] == 2
        for oid, status in [(applied, "applied"), (queued, "queued")]:
            assert db.get_opportunity(oid)["status"] == status
            assert db.get_sources_for_opportunity(oid)[0]["source_status"] == "closed"


def test_official_uses_six_workers_and_repairs_incomplete_jd(tmp_path, monkeypatch):
    barrier = Barrier(6)
    known = {}

    class Collector:
        known_id_channel = "official_direct"

        def __init__(self, slug):
            self.slug = slug

        def collect(self, m0, *, known_external_ids):
            known[self.slug] = known_external_ids
            barrier.wait(timeout=3)
            return CollectorResult(self.known_id_channel, records=[record(f"{self.slug}:incomplete")])

    entries = [{"slug": str(i)} for i in range(6)]
    monkeypatch.setattr(official_runner, "load_official_registry", lambda path: entries)
    monkeypatch.setattr(official_runner, "build_official_collector", lambda entry: Collector(entry["slug"]))
    with JobFlowDB(tmp_path / "jobs.db") as db:
        incomplete, *_ = upsert_source_and_opportunity(db, record("0:incomplete", jd=MISSING_JD))
        upsert_source_and_opportunity(db, record("0:complete"))
        batches = official_runner.collect_official(db, M0Config())
        assert [batch.meta["company_slug"] for batch in batches] == [str(i) for i in range(6)]
        assert all(batch.status == "success" for batch in batches)
        assert known["0"] == {"0:complete"} and all(not known[str(i)] for i in range(1, 6))
        ingest_records(db, [row for batch in batches for row in batch.records])
        assert db.get_opportunity(incomplete)["clean_full_jd"] == format_jd(JD)


def test_full_refresh_overlaps_real_official_runner_with_main_thread_browser(tmp_path, monkeypatch):
    started, browser_ran = Event(), Event()
    main_thread = get_ident()

    class Collector:
        known_id_channel = "official_direct"

        def collect(self, m0, *, known_external_ids):
            assert known_external_ids == {"sample:known"}
            started.set()
            assert browser_ran.wait(timeout=3)
            return CollectorResult(self.known_id_channel, records=[record("sample:new")])

    def browser(db, m0, *, run_id, quick):
        assert get_ident() == main_thread and started.wait(timeout=3)
        assert db.get_known_source_ids("official_direct") == {"sample:known"}
        browser_ran.set()
        return {"status": "success", "pages_checked": 1}

    monkeypatch.setattr(official_runner, "load_official_registry", lambda path: [{"slug": "sample"}])
    monkeypatch.setattr(official_runner, "build_official_collector", lambda entry: Collector())
    monkeypatch.setattr(lifecycle, "collect_boss", browser)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        upsert_source_and_opportunity(db, record("sample:known"))
        result = lifecycle.run_full_refresh(db, M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])]), channels=["official", "boss"], verify_open=False)
        assert result["status"] == "success"
        assert result["channels"]["official"]["new_count"] == 1
        assert result["channels"]["boss"]["pages_checked"] == 1


def test_batch_sources_query_and_jd_database_repairs(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        first, *_ = upsert_source_and_opportunity(db, record("first"))
        second, *_ = upsert_source_and_opportunity(db, record("second"))
        queries = []
        db._connection.set_trace_callback(queries.append)
        sources = db.get_sources_for_opportunities([first, second, first, "missing"])
        db._connection.set_trace_callback(None)
        assert len(queries) == 1
        assert len(sources[first]) == len(sources[second]) == 1 and sources["missing"] == []
        db._connection.execute("PRAGMA foreign_keys=OFF")
        with db.write_transaction() as con:
            con.execute("UPDATE sources SET opportunity_id='orphan' WHERE opportunity_id=?", (second,))
            con.execute("UPDATE sources SET raw_jd='', clean_full_jd=? WHERE opportunity_id=?", (JD, first))
            con.execute("UPDATE opportunities SET clean_full_jd=? WHERE opportunity_id=?", (JD, first))
        db._connection.execute("PRAGMA foreign_keys=ON")
        assert db.repair_orphan_sources() == {"removed_orphans": 1, "fk_violations_after": 0}
        assert db.backfill_formatted_jds() == {"sources_updated": 1, "opportunities_updated": 1, "xhs_cleaned": 0}
        source, = db.get_sources_for_opportunity(first)
        assert source["raw_jd"] == JD and source["clean_full_jd"] == format_jd(JD)
        assert db.backfill_formatted_jds() == {"sources_updated": 0, "opportunities_updated": 0, "xhs_cleaned": 0}
