from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import subprocess
from types import SimpleNamespace

import pytest

from jobflow.db import JobFlowDB, migrate_from_legacy_m2
from jobflow.dedup import ingest_records, load_opportunity, save_opportunity, upsert_source_and_opportunity
from jobflow.ego_runner import run_ego_script
from jobflow.m0 import M0Config
from jobflow.models import RawSourceRecord
from jobflow.jd_format import format_jd
from jobflow.ranker import rescreen_opportunities
from jobflow.verifier import verify_open_opportunities

LEGACY_SCHEMA = """
CREATE TABLE opportunities (
    opportunity_id TEXT PRIMARY KEY, company_name TEXT NOT NULL, company_norm TEXT NOT NULL,
    job_title TEXT NOT NULL, title_norm TEXT NOT NULL, city TEXT NOT NULL DEFAULT '',
    employment_type TEXT NOT NULL DEFAULT 'unknown', salary_text TEXT NOT NULL DEFAULT '',
    attendance_terms TEXT NOT NULL DEFAULT '', language TEXT NOT NULL DEFAULT 'zh',
    clean_full_jd TEXT NOT NULL, jd_hash TEXT NOT NULL, best_channel_prio INTEGER NOT NULL DEFAULT 10,
    admitted INTEGER NOT NULL DEFAULT 1, filter_stage TEXT NOT NULL DEFAULT '',
    filter_reason TEXT NOT NULL DEFAULT '', ai_fit_level INTEGER NOT NULL DEFAULT 0,
    composite_rank REAL NOT NULL DEFAULT 0.0, rank_breakdown TEXT NOT NULL DEFAULT '{}',
    tags_json TEXT NOT NULL DEFAULT '[]', ai_brief TEXT NOT NULL DEFAULT '',
    earliest_pub_at TEXT, first_seen_at TEXT NOT NULL, last_verified_at TEXT NOT NULL,
    jd_changed_at TEXT, active_status TEXT NOT NULL DEFAULT 'open',
    matched_track TEXT NOT NULL DEFAULT '', eval_status TEXT NOT NULL DEFAULT 'pending',
    eval_digest TEXT NOT NULL DEFAULT '', eval_reason TEXT NOT NULL DEFAULT '',
    screen_digest TEXT NOT NULL DEFAULT '', screened_at TEXT NOT NULL DEFAULT '',
    eval_tags_json TEXT NOT NULL DEFAULT '[]', possible_duplicate INTEGER NOT NULL DEFAULT 0,
    split_review INTEGER NOT NULL DEFAULT 0, refresh_at TEXT
);
CREATE TABLE sources (
    source_id TEXT PRIMARY KEY,
    opportunity_id TEXT NOT NULL REFERENCES opportunities(opportunity_id) ON DELETE CASCADE,
    channel TEXT NOT NULL, channel_priority INTEGER NOT NULL, source_external_id TEXT NOT NULL,
    source_url TEXT NOT NULL, raw_title TEXT NOT NULL, raw_company TEXT NOT NULL,
    published_at TEXT, apply_method TEXT NOT NULL DEFAULT '', apply_target TEXT NOT NULL DEFAULT '',
    apply_requirements TEXT NOT NULL DEFAULT '', hr_active TEXT NOT NULL DEFAULT '',
    hr_active_days INTEGER, outsourcing_level TEXT NOT NULL DEFAULT 'clean',
    extra_evidence TEXT NOT NULL DEFAULT '', first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL, last_run_id TEXT, source_status TEXT NOT NULL DEFAULT 'open',
    clean_full_jd TEXT NOT NULL DEFAULT '', city TEXT NOT NULL DEFAULT '',
    salary_text TEXT NOT NULL DEFAULT '', attendance_terms TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT '', requisition_id TEXT NOT NULL DEFAULT '',
    requisition_issuer TEXT NOT NULL DEFAULT '', team TEXT NOT NULL DEFAULT '',
    eligibility TEXT NOT NULL DEFAULT '', employment_type_raw TEXT NOT NULL DEFAULT '',
    employment_type TEXT NOT NULL DEFAULT 'unknown', is_urgent_hint INTEGER NOT NULL DEFAULT 0,
    extra_tags_json TEXT NOT NULL DEFAULT '[]', input_digest TEXT NOT NULL DEFAULT '',
    UNIQUE(channel, source_external_id)
);
CREATE TABLE decisions (
    opportunity_id TEXT PRIMARY KEY REFERENCES opportunities(opportunity_id) ON DELETE CASCADE,
    user_decision TEXT NOT NULL DEFAULT 'pending', is_starred INTEGER NOT NULL DEFAULT 0,
    user_note TEXT NOT NULL DEFAULT '', decided_at TEXT
);
CREATE TABLE crawl_runs (
    run_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, channel TEXT NOT NULL,
    trigger_type TEXT NOT NULL, status TEXT NOT NULL, fetched_count INTEGER NOT NULL DEFAULT 0,
    new_opp_count INTEGER NOT NULL DEFAULT 0, updated_count INTEGER NOT NULL DEFAULT 0,
    admitted_count INTEGER NOT NULL DEFAULT 0, error_summary TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL, finished_at TEXT, meta_json TEXT NOT NULL DEFAULT '{}'
);
"""


NOW = "2026-12-14T12:00:00+08:00"
LATER = "2026-12-14T12:30:00+08:00"
JD = "负责产品需求调研，梳理用户反馈，协作设计和研发团队完成版本交付，并持续跟踪核心指标。"


def record(external_id="job-1", **changes):
    return replace(RawSourceRecord(
        channel="boss", source_external_id=external_id, source_url="https://example.com/job",
        company_name="样例科技", job_title="产品实习生", clean_full_jd=JD, city="上海",
        employment_type="internship", published_at=NOW, apply_method="boss_chat",
    ), **changes)


@pytest.fixture
def db(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as result:
        yield result


def test_schema_and_crud(db):
    with db.write_transaction() as con:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == {"opportunities", "sources", "materials", "applications", "crawl_runs", "meta"}
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 15000

    assert db.get_meta("schema_version") == "3"
    assert db.get_meta("undefined", "fallback") == "fallback"
    db.set_meta("last_full_m0_hash", "hash")
    db.set_meta("last_full_run_at", NOW)
    db.set_meta("adoption_history_json", '[{"rate":0.65}]')
    db.set_meta("auto_pipeline_hint_dismissed", "1")

    run_id = db.start_crawl_run("boss", "hash")
    oid, action, _ = upsert_source_and_opportunity(
        db, record(naming_rule="岗位名+姓名", extra_evidence="来源摘要"), run_id=run_id, now_iso=NOW,
    )
    assert action == "new"
    assert db.get_opportunity(oid)["status"] == "candidate"
    source, = db.get_sources_for_opportunity(oid)
    assert source["last_run_id"] == run_id
    assert source["naming_rule"] == "岗位名+姓名"
    assert source["raw_evidence"]["extra_evidence"] == "来源摘要"
    assert db.known_external_ids() == {"boss": {"job-1"}}
    assert db.known_external_ids(["xhs"]) == {"xhs": set()}
    assert db.known_external_ids([]) == {}
    assert db.list_opportunities(status="candidate", channel="boss", city="上海", search="需求")[0]["opportunity_id"] == oid
    assert db.list_opportunities(statuses=["ignored"]) == []
    assert db.list_opportunities(statuses=[]) == []
    assert db.list_opportunities(limit=0) == []
    assert db.list_opportunities(offset=1) == []
    assert db.toggle_star(oid) is True
    assert db.toggle_star(oid, False) is False
    assert db.toggle_star(oid, True) is True
    db.set_user_note(oid, "synthetic note")
    assert db.get_opportunity(oid)["user_note"] == "synthetic note"

    pending, = db.export_pending_eval()
    result = db.apply_eval_results([{
        "opportunity_id": oid, "jd_hash": pending["jd_hash"], "eval_status": "matched",
        "ai_fit_level": 3, "matched_track": "product", "ai_brief": "match", "extra_tags": ["role"],
    }], "hash")
    assert result["updated"] == 1
    ranked, = db.list_opportunities(track="PRODUCT")
    assert ranked["ai_fit_level"] == 3
    assert ranked["rank_breakdown"]["ai_semantic"] == 90
    assert ranked["tags"] == ["role"]
    assert db.export_pending_eval() == []
    assert db.bulk_set_status([oid, oid, "missing"], "queued") == {"updated": 1, "skipped": 1}

    material = db.upsert_material(oid, {
        "channel_type": "portal", "portal_url": "https://example.com/apply", "portal_schema": {"fields": []},
    })
    assert material["review_status"] == "draft"
    edited = db.upsert_material(oid, {"portal_answers_json": {"question": "answer"}})
    assert edited["created_at"] == material["created_at"]
    assert edited["portal_schema"] == {"fields": []}
    assert edited["portal_answers"] == {"question": "answer"}
    assert db.set_material_review_status(oid, "approved")
    assert db.get_material(oid)["review_status"] == "approved"
    assert db.list_materials(review_status="draft") == []
    assert len(db.list_materials(review_status="approved")) == 1
    with pytest.raises(sqlite3.IntegrityError):
        db.upsert_material("missing", {"channel_type": "email"})

    applied = db.record_application(oid, applied_channel="portal", resume_snapshot_path="version.pdf",
                                    content_snapshot={"answer": "example"}, external_receipt="receipt")
    assert db.get_opportunity(oid)["status"] == "applied"
    assert applied["content_snapshot"] == {"answer": "example"}
    assert db.update_application_stage(oid, "面试中")
    assert db.list_applications()[0]["stage_note"] == "面试中"
    assert db.record_application(oid, applied_channel="portal")["stage_note"] == "面试中"
    assert not db.update_application_stage("missing", "面试中")
    with pytest.raises(sqlite3.IntegrityError):
        db.record_application("missing", applied_channel="portal")
    assert len(db.list_applications()) == 1

    db.finish_crawl_run(run_id, status="success", fetched_count=1, new_count=1,
                        pages_checked=2, meta={"coverage": "fixture"})
    newer = db.start_crawl_run("boss", "hash")
    db.finish_crawl_run(newer, status="partial", stop_reason="fixture")
    db.finish_crawl_run(db.start_crawl_run("xhs"), status="skipped")
    runs = db.latest_runs_by_channel()
    assert runs["boss"]["run_id"] == newer
    assert runs["boss"]["stop_reason"] == "fixture"
    assert runs["xhs"]["status"] == "skipped"
    with db.write_transaction() as con:
        assert tuple(con.execute("SELECT fetched_count,new_count,pages_checked FROM crawl_runs WHERE run_id=?",
                                 (run_id,)).fetchone()) == (1, 1, 2)
    summary = db.dashboard_summary("hash", {"m3_trigger": "manual_select"})
    assert summary["counts"] == {"candidate": 0, "queued": 0, "applied": 1, "ignored": 0, "expired": 0}
    assert summary["materials"] == {"draft": 0, "approved": 1}
    assert summary["application_count"] == 1
    assert summary["m0_changed"] is False
    assert summary["adoption_history"] == [{"rate": 0.65}]
    assert summary["auto_pipeline_hint_dismissed"] is True
    assert summary["last_full_run_at"] == NOW
    assert summary["latest_runs_by_channel"] == runs


def test_applied_is_frozen_across_automation(db):
    cfg = M0Config()
    oid, _, _ = upsert_source_and_opportunity(db, record(), now_iso=NOW)
    assert db.apply_eval_results([{"opportunity_id": oid, "ai_fit_level": 2}], "old")["updated"] == 1
    with db.write_transaction() as con:
        con.execute("UPDATE opportunities SET missing_streak=2 WHERE opportunity_id=?", (oid,))
    db.toggle_star(oid, True)
    db.set_user_note(oid, "keep")
    db.record_application(oid, applied_channel="boss")
    original = db.get_opportunity(oid)
    source_id = db.get_sources_for_opportunity(oid)[0]["source_id"]

    cfg.rules.excluded_title_keywords = ["产品"]
    updated = upsert_source_and_opportunity(
        db, record(clean_full_jd=JD + " 新增支持上线验收和项目数据复盘。", source_status="closed"),
        now_iso=LATER, m0_cfg=cfg,
    )
    assert updated == (oid, "skipped_applied", False)
    assert db.get_sources_for_opportunity(oid)[0]["source_id"] == source_id
    assert db.get_sources_for_opportunity(oid)[0]["source_status"] == "closed"
    counts = ingest_records(db, [record("x1", channel="xhs", apply_method="email")],
                            now_iso=LATER, m0_cfg=cfg)
    assert counts == {"new_count": 0, "updated_count": 0, "merged_count": 0,
                      "skipped_applied_count": 1, "seen_opportunity_ids": {oid}}
    assert len(db.get_sources_for_opportunity(oid)) == 2
    assert db.list_opportunities(status="candidate", only_admitted=False) == []
    assert db.export_pending_eval() == []
    returned = db.apply_eval_results([{
        "opportunity_id": oid, "status": "candidate", "admitted": False, "eval_status": "excluded",
    }], cfg.m0_search_hash())
    assert returned["skipped_applied_count"] == 1
    assert rescreen_opportunities(db, cfg) == 0
    assert db.mark_missing_and_expire(seen_opportunity_ids=set(), missing_runs_to_expire=1) == 0
    assert db.mark_missing_and_expire(seen_opportunity_ids={oid}, channel_prefix="boss") == 0
    for attempted in ("candidate", "queued", "ignored", "expired"):
        assert not db.set_status(oid, attempted)
        assert db.bulk_set_status([oid], attempted) == {"updated": 0, "skipped": 1}
    assert db.get_opportunity(oid) == {**original, "last_verified_at": LATER}
    assert db.set_status(oid, "ignored", force=True)
    assert db.get_opportunity(oid)["status"] == "ignored"


def test_dedup_keeps_conflicting_requisitions_and_invalidates_changed_jd(db):
    first = record(requisition_id="101", requisition_issuer="employer")
    cross = replace(first, channel="official_direct", source_external_id="official-101")
    conflicting = replace(cross, source_external_id="official-102", requisition_id="102")
    oid, _, _ = upsert_source_and_opportunity(db, first, now_iso=NOW)
    merged, action, _ = upsert_source_and_opportunity(db, cross, now_iso=NOW)
    distinct, other_action, _ = upsert_source_and_opportunity(db, conflicting, now_iso=NOW)
    assert (merged, action) == (oid, "merged")
    assert other_action == "new" and distinct != oid
    assert len(db.get_sources_for_opportunity(oid)) == 2
    old = db.get_opportunity(oid)
    assert db.apply_eval_results([{"opportunity_id": oid, "ai_fit_level": 3}], "hash")["updated"] == 1
    changed_jd = JD + " 负责新版本的用户访谈、上线验收和上线后的数据复盘。"
    upsert_source_and_opportunity(db, replace(first, clean_full_jd=changed_jd), now_iso=LATER)
    assert db.get_opportunity(oid)["clean_full_jd"] == format_jd(changed_jd)
    assert db.get_opportunity(oid)["eval_status"] == "stale"
    assert db.apply_eval_results([{"opportunity_id": oid, "jd_hash": old["jd_hash"], "ai_fit_level": 3}],
                                 "hash")["skipped"] == 1
    upsert_source_and_opportunity(db, replace(first, clean_full_jd="", skip_detail_refresh=True), now_iso=LATER)
    assert db.get_opportunity(oid)["clean_full_jd"] == format_jd(changed_jd)


def test_stale_screening_cannot_overwrite_applied_from_another_connection(db):
    oid, _, _ = upsert_source_and_opportunity(db, record(), now_iso=NOW)
    with db.write_transaction() as con:
        row = con.execute("SELECT * FROM opportunities WHERE opportunity_id=?", (oid,)).fetchone()
        stale = load_opportunity(con, row)
    with JobFlowDB(db.db_path) as other:
        other.record_application(oid, applied_channel="boss")
    stale.admitted = False
    stale.missing_streak = 99
    with db.write_transaction() as con:
        save_opportunity(con, stale)
    saved = db.get_opportunity(oid)
    assert saved["status"] == "applied"
    assert saved["admitted"] and saved["missing_streak"] == 0


def test_rescreen_uses_v2_rules_and_can_readmit_candidates(db):
    oid, _, _ = upsert_source_and_opportunity(db, record(), now_iso=NOW)
    cfg = M0Config()
    cfg.collect.cities = ["北京"]
    ref = datetime.fromisoformat(LATER)
    assert rescreen_opportunities(db, cfg, now=ref) == 1
    assert db.list_opportunities(status="candidate") == []
    assert db.get_opportunity(oid)["filter_stage"] == "L1_rule"
    cfg.collect.cities = ["上海"]
    assert rescreen_opportunities(db, cfg, now=ref) == 1
    saved, = db.list_opportunities(status="candidate")
    assert saved["opportunity_id"] == oid
    assert saved["rank_breakdown"]["channel_bonus"] == 7
    assert saved["rank_breakdown"]["urgency_freshness"] == 6


def test_expiry_tracks_channel_coverage_and_keeps_queued(db):
    first = record("s1")
    first_id, _, _ = upsert_source_and_opportunity(db, first, now_iso=NOW)
    second_id, _, _ = upsert_source_and_opportunity(db, record("s2", job_title="测试工程师"), now_iso=NOW)
    third_id, _, _ = upsert_source_and_opportunity(db, record("s3", job_title="运营实习生"), now_iso=NOW)
    assert db.set_status(second_id, "queued")
    upsert_source_and_opportunity(db, replace(first, channel="official_direct"), now_iso=NOW)
    assert db.mark_missing_and_expire(seen_opportunity_ids=set(), channel_prefix="boss",
                                      freshness_max_days=None, missing_runs_to_expire=2) == 0
    assert db.get_opportunity(first_id)["missing_streak"] == 0
    assert db.get_opportunity(third_id)["missing_streak"] == 1
    assert db.mark_missing_and_expire(seen_opportunity_ids={third_id}, channel_prefix="boss",
                                      freshness_max_days=None, missing_runs_to_expire=2) == 0
    assert db.get_opportunity(third_id)["missing_streak"] == 0
    assert db.mark_missing_and_expire(seen_opportunity_ids=set(), freshness_max_days=None,
                                      missing_runs_to_expire=1) == 2
    assert db.get_opportunity(first_id)["status"] == "expired"
    assert db.get_opportunity(second_id)["status"] == "queued"
    upsert_source_and_opportunity(db, first, now_iso=LATER)
    assert db.get_opportunity(first_id)["status"] == "candidate"
    assert db.get_opportunity(first_id)["missing_streak"] == 0
    with db.write_transaction() as con:
        con.execute("UPDATE opportunities SET last_verified_at='2000-01-01T00:00:00Z' WHERE opportunity_id=?",
                    (first_id,))
    assert db.mark_missing_and_expire(seen_opportunity_ids=set(), freshness_max_days=21,
                                      missing_runs_to_expire=99) == 1


@pytest.fixture
def legacy_db(tmp_path):
    path = tmp_path / "legacy #岗位.db"
    with closing(sqlite3.connect(path)) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.executescript(LEGACY_SCHEMA)
        with con:
            for suffix, active, decision in (
                ("a", "open", "shortlisted"), ("b", "open", "ignored"),
                ("c", "closed", "shortlisted"), ("d", "changed", "snoozed"),
                ("e", "open", None),
            ):
                oid = f"opp-{suffix}"
                con.execute("""
                    INSERT INTO opportunities (opportunity_id,company_name,company_norm,job_title,title_norm,
                        city,clean_full_jd,jd_hash,ai_fit_level,composite_rank,rank_breakdown,tags_json,
                        eval_status,matched_track,eval_digest,eval_reason,ai_brief,active_status,
                        first_seen_at,last_verified_at,screen_digest,eval_tags_json)
                    VALUES (?,'样例科技','样例科技','产品实习','产品实习','上海',?,'legacy-jd',3,103.3,
                            '{"score":103.3}','["原标签","急招"]','matched','product','old-eval','old reason',
                            'old brief',?,?,?,'old-screen','["评估标签"]')
                """, (oid, JD, active, NOW, LATER))
                if decision is not None:
                    con.execute("INSERT INTO decisions VALUES (?,?,1,'旧备注',?)", (oid, decision, LATER))
                con.execute("""
                    INSERT INTO sources (source_id,opportunity_id,channel,channel_priority,source_external_id,
                        source_url,raw_title,raw_company,clean_full_jd,source_status,first_seen_at,last_seen_at,
                        apply_requirements,apply_method,apply_target,extra_evidence,team,eligibility,extra_tags_json)
                    VALUES (?,?,'xhs',100,?,'https://example.com/job','产品实习','样例科技',?,?,?,?,
                            '岗位名+姓名','email','fixture@example.com','原始证据','产品组','在校','["原来源标签"]')
                """, (f"src-{suffix}", oid, suffix, JD, "closed" if active == "closed" else "open", NOW, LATER))
            con.execute("""
                INSERT INTO crawl_runs (run_id,profile_id,channel,trigger_type,status,fetched_count,new_opp_count,
                   updated_count,admitted_count,error_summary,started_at,finished_at,meta_json)
                VALUES ('run-a','profile-1','xhs','manual','skipped_no_chrome',5,4,1,3,'fixture',?,?,
                        '{"pages_checked":4,"coverage":"sample"}')
            """, (NOW, LATER))
        assert Path(str(path) + "-wal").stat().st_size > 0
        yield path


def test_lossless_migration_with_live_wal_backup(legacy_db, tmp_path):
    path = tmp_path / "new.db"
    migrated = migrate_from_legacy_m2(legacy_db, path, backup_dir=tmp_path / "backups")
    backup_path = Path(migrated.pop("backup_path"))
    assert migrated == {"opportunities": 5, "sources": 5, "decisions": 4, "crawl_runs": 1}
    assert backup_path.parent == tmp_path / "backups"
    assert backup_path.stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(backup_path)) as saved:
        assert saved.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert saved.execute("SELECT count(*) FROM sources").fetchone()[0] == 5
        assert saved.execute("SELECT user_decision FROM decisions WHERE opportunity_id='opp-d'").fetchone()[0] == "snoozed"
    with closing(sqlite3.connect(legacy_db)) as original:
        assert original.execute("SELECT active_status FROM opportunities WHERE opportunity_id='opp-c'").fetchone()[0] == "closed"
        assert original.execute("SELECT status FROM crawl_runs").fetchone()[0] == "skipped_no_chrome"

    with JobFlowDB(path) as new:
        assert {row["opportunity_id"]: row["status"] for row in new.list_opportunities(only_admitted=False)} == {
            "opp-a": "queued", "opp-b": "ignored", "opp-c": "expired", "opp-d": "candidate", "opp-e": "candidate",
        }
        row = new.get_opportunity("opp-a")
        assert row["clean_full_jd"] == JD and row["jd_hash"] == "legacy-jd"
        assert row["tags"] == ["原标签", "急招"]
        assert row["ai_fit_level"] == 3 and row["composite_rank"] == 103.3
        assert row["rank_breakdown"] == {"score": 103.3}
        assert row["eval_status"] == "matched" and row["eval_digest"] == "old-eval"
        assert row["eval_reason"] == "old reason" and row["matched_track"] == "product"
        assert row["is_starred"] and row["user_note"] == "旧备注" and row["status_updated_at"] == LATER
        saved_extras = json.loads(new.get_meta("legacy_m2.opportunity:opp-a"))
        assert saved_extras["screen_digest"] == "old-screen"
        assert saved_extras["decision"]["user_decision"] == "shortlisted"
        src, = new.get_sources_for_opportunity("opp-a")
        assert src["source_id"] == "src-a"
        assert src["naming_rule"] == "岗位名+姓名" and src["clean_full_jd"] == JD
        assert src["raw_evidence"]["extra_evidence"] == "原始证据"
        assert src["raw_evidence"]["extra_tags"] == ["原来源标签"]
        assert src["team"] == "产品组" and src["eligibility"] == "在校"
        run = new.latest_runs_by_channel()["xhs"]
        assert run["run_id"] == "run-a" and run["status"] == "skipped"
        assert run["new_count"] == 4 and run["pages_checked"] == 4
        assert run["meta"]["coverage"] == "sample"
        assert run["meta"]["legacy_m2"] == {"admitted_count": 3, "new_opp_count": 4,
                                            "profile_id": "profile-1", "trigger_type": "manual",
                                            "status": "skipped_no_chrome"}


def test_migration_rolls_back_on_collision_and_rejects_source_as_target(legacy_db, db):
    existing_id, _, _ = upsert_source_and_opportunity(db, record("a", channel="xhs"), now_iso=NOW)
    with pytest.raises(sqlite3.IntegrityError):
        migrate_from_legacy_m2(legacy_db, db.db_path)
    assert [row["opportunity_id"] for row in db.list_opportunities()] == [existing_id]
    assert db.get_meta("legacy_m2.opportunity:opp-a") == ""
    assert db.latest_runs_by_channel() == {}
    with pytest.raises(ValueError, match="separate"):
        migrate_from_legacy_m2(legacy_db, legacy_db)


def test_verifier_preserves_applied_on_confirmed_closure(db):
    oid, _, _ = upsert_source_and_opportunity(db, record(channel="official_direct"), now_iso=NOW)
    db.record_application(oid, applied_channel="portal")

    class ClosedPage:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return None

        def geturl(self):
            return "https://example.com/job"

        def read(self, limit):
            return b'{"status":"closed"}'

    opener = SimpleNamespace(open=lambda *_args, **_kwargs: ClosedPage())
    results = verify_open_opportunities(db, statuses=["applied"], opener_factory=lambda: opener)
    assert results["newly_closed"] == 1
    assert db.get_opportunity(oid)["status"] == "applied"
    assert db.get_sources_for_opportunity(oid)[0]["source_status"] == "closed"


@pytest.mark.parametrize("mode", ["file", "marker", "structured_error", "timeout", "nonzero", "malformed"])
def test_ego_runner_protocol_and_safe_errors(mode, monkeypatch, tmp_path):
    script_dir = tmp_path / "test scripts"
    script_dir.mkdir()
    (script_dir / "fixture.mjs").write_text("const script = true;", encoding="utf-8")
    output = tmp_path / "output.json"
    output.write_text('{"status":"stale"}', encoding="utf-8")
    token = "synthetic-secret"
    captured = []

    def run(cmd, *, input, timeout, **kwargs):
        assert cmd == ["ego-browser", "nodejs"]
        assert timeout == 3
        assert kwargs["capture_output"] is True
        assignment, script = input.split("\n", 1)
        prefix = "const __JOBFLOW_CONFIG_PATH__ = "
        assert assignment.startswith(prefix)
        config_path = Path(json.loads(assignment[len(prefix):-1]))
        assert config_path.is_absolute()
        assert not config_path.parent.stat().st_mode & 0o077
        captured.append(config_path)
        assert script == "const script = true;"
        assert token not in input
        config = json.loads(config_path.read_text())
        assert config == {"token": token, "output_path": str(output)}
        if mode == "timeout":
            raise subprocess.TimeoutExpired(cmd, timeout, output=token, stderr=token)
        if mode == "file":
            output.write_text('{"status":"partial","records":[]}', encoding="utf-8")
        marker = '__JOBFLOW_RESULT__:{"status":"auth_expired"}'
        if mode == "malformed":
            marker = "__JOBFLOW_RESULT__:" + token
        if mode == "structured_error":
            marker = "__JOBFLOW_RESULT__:" + json.dumps({"status": "failed", "error": f"Bad token {token}"})
        return SimpleNamespace(returncode=7 if mode == "nonzero" else 0, stdout=marker, stderr=token)

    monkeypatch.setattr("jobflow.ego_runner.subprocess.run", run)
    result = run_ego_script("fixture", {"token": token, "output_path": output}, timeout=3, scripts_dir=script_dir)
    assert captured and not captured[0].exists()
    assert token not in str(result)
    if mode in ("file", "marker"):
        assert result["status"] == {"file": "partial", "marker": "auth_expired"}[mode]
    elif mode == "structured_error":
        assert result == {"status": "failed", "error": "Bad token [redacted]"}
    else:
        assert result["status"] == "failed"
        assert result["stop_reason"] == {
            "timeout": "timeout", "nonzero": "process_failed", "malformed": "missing_result",
        }[mode]
    assert run_ego_script("../fixture", {}, scripts_dir=script_dir)["stop_reason"] == "invalid_script"
