from __future__ import annotations

from dataclasses import replace
from io import BytesIO
import json
from urllib.error import HTTPError

import pytest

from jobflow import lifecycle
from jobflow.db import JobFlowDB
from jobflow.dedup import ingest_records
from jobflow.m0 import M0Config, TargetTrack
from jobflow.models import CollectorResult, RawSourceRecord
from jobflow.jd_format import format_jd
from jobflow.verifier import verify_open_opportunities


JD = "负责产品需求调研，梳理用户反馈，协作设计和研发完成交付，跟踪业务指标并定期复盘。"
OLD = "2020-05-05T12:00:00+08:00"


@pytest.fixture
def db(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as result:
        yield result


def record(key, *, channel="official_feishu", company=None):
    return RawSourceRecord(channel, key, f"https://example.com/jobs/{key}",
                           company or f"公司 {key}", "产品实习生", JD,
                           city="上海", employment_type="internship")


def seed(db, source, **kwargs):
    return ingest_records(db, [source], **kwargs)["seen_opportunity_ids"].pop()


def test_full_refresh_tracks_runs_known_ids_and_applied_isolation(db, monkeypatch):
    cfg = M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])])
    applied = seed(db, record("acme:applied"), now_iso=OLD)
    db.record_application(applied, applied_channel="portal", external_receipt="receipt-1")
    outdated = seed(db, record("acme:old"), now_iso=OLD)
    different_company = seed(db, record("other:old"), now_iso=OLD)
    other_channel = seed(db, record("xhs-old", channel="xhs"), now_iso=OLD)

    def collect_official(database, m0, *, companies):
        assert database.known_external_ids()["official_feishu"] >= {"acme:applied", "acme:old"}
        records = [replace(record("acme:applied"), clean_full_jd=JD + "带团队"), record("acme:new")]
        return [CollectorResult("official_feishu", records=records,
                                meta={"company_slug": "acme", "pages_checked": 3})]

    monkeypatch.setattr(lifecycle, "collect_official", collect_official)
    result = lifecycle.run_full_refresh(db, cfg, channels=["official"], verify_open=False)
    assert result["status"] == "success"
    assert result["m0_changed"]
    assert result["expired_count"] == 1
    assert db.get_opportunity(outdated)["status"] == "expired"
    assert db.get_opportunity(different_company)["status"] == "candidate"
    assert db.get_opportunity(other_channel)["status"] == "candidate"
    assert db.get_opportunity(applied)["status"] == "applied"
    assert db.get_opportunity(applied)["clean_full_jd"] == format_jd(JD)
    assert db.list_applications()[0]["external_receipt"] == "receipt-1"
    new_id, = result["new_opportunity_ids"]
    assert db.get_opportunity(new_id)["status"] == "candidate"
    run = db.latest_runs_by_channel()["official"]
    assert (run["fetched_count"], run["new_count"], run["pages_checked"]) == (2, 1, 3)
    assert db.get_meta("last_full_m0_hash") == cfg.m0_search_hash()
    assert db.get_meta("last_full_run_at") == result["last_full_run_at"]

    result = lifecycle.run_full_refresh(db, cfg, channels=["official"], verify_open=False)
    assert not result["m0_changed"]
    assert result["new_opportunity_ids"] == []


def test_failed_and_truncated_rounds_do_not_count_as_missing(db, monkeypatch):
    cfg = M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])])
    old = seed(db, record("acme:old"), now_iso=OLD)

    def collect_official(*args, **kwargs):
        return [CollectorResult("official_feishu", status="partial", meta={"company_slug": "acme"})]

    def fail(*args, **kwargs):
        raise OSError("connection unavailable")

    monkeypatch.setattr(lifecycle, "collect_official", collect_official)
    monkeypatch.setattr(lifecycle, "collect_xhs", fail)
    result = lifecycle.run_full_refresh(db, cfg, channels=["official", "xhs"], verify_open=False)
    assert result["status"] == "partial"
    assert result["channels"]["xhs"]["status"] == "failed"
    assert result["expired_count"] == 0
    assert db.get_opportunity(old)["missing_streak"] == 0


def test_expiry_verifies_public_sources_preserves_queued_and_applied(db, monkeypatch):
    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def geturl(self):
            return "https://example.com/jobs/open"

        def read(self, limit):
            return b"Job description"

    class Opener:
        def open(self, request, timeout):
            if request.full_url.endswith("open"):
                return Response()
            raise HTTPError(request.full_url, 410, "closed", {}, BytesIO())

    def verify(database, **kwargs):
        return verify_open_opportunities(database, **kwargs, opener_factory=Opener, delay_range=(0, 0))

    monkeypatch.setattr(lifecycle, "verify_open_opportunities", verify)
    ids = {key: seed(db, record(key), now_iso=OLD) for key in ("open", "gone", "queued", "applied")}
    missing = seed(db, record("missing", channel="boss"), now_iso=OLD)
    db.set_status(ids["queued"], "queued")
    db.record_application(ids["applied"], applied_channel="portal")
    result = lifecycle.run_expiry_cleanup(db, M0Config())
    assert result["verification"]["checked"] == 3
    assert result["verification"]["newly_closed"] == 2
    assert result["expired_count"] == 1
    assert db.get_opportunity(ids["open"])["status"] == "candidate"
    assert db.get_opportunity(ids["gone"])["status"] == "expired"
    assert db.get_opportunity(missing)["status"] == "candidate"
    assert db.get_opportunity(ids["queued"])["status"] == "queued"
    assert db.get_opportunity(ids["applied"])["status"] == "applied"


def test_missing_streak_uses_configured_round_threshold(db):
    cfg = M0Config()
    cfg.rules.freshness_max_days = None
    cfg.rules.missing_runs_to_expire = 2
    oid = seed(db, record("missing"))
    assert lifecycle.run_expiry_cleanup(db, cfg, verify_open=False)["expired_count"] == 0
    assert db.get_opportunity(oid)["missing_streak"] == 1
    assert lifecycle.run_expiry_cleanup(db, cfg, verify_open=False)["expired_count"] == 1


def test_adoption_snapshots_are_per_round_and_hint_requires_consecutive_history(db, monkeypatch):
    cfg = M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])])
    round_number = 0

    def collect_official(*args, **kwargs):
        nonlocal round_number
        round_number += 1
        records = [record(f"acme:{round_number}-{i}") for i in range(5)]
        return [CollectorResult("official_feishu", records=records, meta={"company_slug": "acme"})]

    monkeypatch.setattr(lifecycle, "collect_official", collect_official)
    for adopted in (3, 2, 3, 3):
        result = lifecycle.run_full_refresh(db, cfg, channels=["official"], verify_open=False)
        ids = result["new_opportunity_ids"]
        assert len(ids) == 5
        db.apply_eval_results([{"opportunity_id": oid, "ai_fit_level": 2} for oid in ids], cfg.m0_search_hash())
        db.bulk_set_status(ids[:adopted], "queued")
        first = lifecycle.record_adoption_snapshot(db)
        assert first == lifecycle.record_adoption_snapshot(db)
        assert first["rate"] == adopted / 5

    hint = lifecycle.should_show_auto_pipeline_hint(db, cfg)
    assert hint == {"show": True, "reason": "consecutive_high_adoption", "recent_rates": [.6, .4, .6, .6]}
    db.set_meta("adoption_history_json", json.dumps([{"rate": .6}, {"rate": .4}, {"rate": .6}]))
    assert not lifecycle.should_show_auto_pipeline_hint(db, cfg)["show"]
    lifecycle.record_adoption_snapshot(db, used_select_all=True)
    assert lifecycle.should_show_auto_pipeline_hint(db, cfg)["reason"] == "used_select_all"
    db.set_meta("auto_pipeline_hint_dismissed", "1")
    assert not lifecycle.should_show_auto_pipeline_hint(db, cfg)["show"]
    cfg.workflow.m3_trigger = "auto_pipeline"
    assert not lifecycle.should_show_auto_pipeline_hint(db, cfg)["show"]


def test_auto_pipeline_limits_new_current_matches_across_calls(db, monkeypatch):
    cfg = M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])])
    cfg.workflow.m3_trigger = "auto_pipeline"
    cfg.workflow.auto_prepare_cap = 2
    cfg.workflow.auto_prepare_min_fit = 2
    backlog = seed(db, record("older", channel="boss"), now_iso=OLD)
    known = seed(db, record("known", channel="boss"), now_iso=OLD)
    db.record_application(known, applied_channel="boss")

    def collect_eligible(database, m0, *, run_id, quick):
        records = [record(f"new-{i}", channel="boss") for i in range(4)]
        result = ingest_records(database, records, m0_cfg=m0, run_id=run_id)
        ids = sorted(result["seen_opportunity_ids"])
        db.apply_eval_results([{"opportunity_id": oid, "ai_fit_level": fit}
                               for oid, fit in zip(ids + [backlog], [1, 2, 3, 3, 3])], m0.m0_search_hash())
        return {"status": "success", **result}

    monkeypatch.setattr(lifecycle, "collect_boss", collect_eligible)
    result = lifecycle.run_full_refresh(db, cfg, channels=["boss"], verify_open=False)
    queued = result["auto_queued_ids"]
    assert len(queued) == 2
    assert [db.get_opportunity(oid)["ai_fit_level"] for oid in queued] == [3, 3]
    assert lifecycle.apply_auto_pipeline_queue(db, cfg) == []
    assert db.get_opportunity(backlog)["status"] == "candidate"
    assert db.get_opportunity(known)["status"] == "applied"
    assert sum(db.get_opportunity(oid)["status"] == "candidate" for oid in result["new_opportunity_ids"]) == 2


def test_select_all_can_trigger_hint_before_a_full_refresh(db):
    cfg = M0Config()
    assert not lifecycle.should_show_auto_pipeline_hint(db, cfg)["show"]
    lifecycle.record_adoption_snapshot(db, used_select_all=True)
    assert lifecycle.should_show_auto_pipeline_hint(db, cfg)["reason"] == "used_select_all"


def test_boss_refresh_forwards_quick_and_persists_run(db, monkeypatch):
    def collect(database, config, *, run_id, quick):
        assert database is db and run_id and quick
        return {"status": "success", "pages_checked": 3, "stop_reason": "page_budget"}

    monkeypatch.setattr(lifecycle, "collect_boss", collect)
    result = lifecycle.run_boss_refresh(db, M0Config(), quick=True)
    assert result["status"] == "success"
    assert result["pages_checked"] == 3
    assert db.latest_runs_by_channel()["boss"]["stop_reason"] == "page_budget"


def test_full_refresh_ages_discovery_by_freshness_without_asserting_absence(db, monkeypatch):
    cfg = M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])])
    cfg.rules.missing_runs_to_expire = 1
    stale = seed(db, record("xhs-stale", channel="xhs"), now_iso=OLD)
    recent = seed(db, record("xhs-recent", channel="xhs"))
    unrelated = seed(db, record("boss-stale", channel="boss"), now_iso=OLD)
    monkeypatch.setattr(lifecycle, "collect_xhs", lambda *a, **kw: {"status": "success", "pages_checked": 2})
    result = lifecycle.run_full_refresh(db, cfg, channels=["xhs"], verify_open=False)
    assert result["expired_count"] == 1
    assert db.get_opportunity(stale)["status"] == "expired"
    assert db.get_opportunity(recent)["missing_streak"] == 0
    assert db.get_opportunity(unrelated)["status"] == "candidate"
