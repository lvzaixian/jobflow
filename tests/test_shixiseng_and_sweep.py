import json

from jobflow import cli, lifecycle
from jobflow.collectors import ego_collect
from jobflow.db import JobFlowDB
from jobflow.dedup import upsert_source_and_opportunity
from jobflow.jd_format import format_jd
from jobflow.m0 import M0Config, TargetTrack
from jobflow.models import RawSourceRecord
from jobflow.safety import SafetyGuard


JD = "岗位职责：1、分析用户需求；2、跟进交付。任职要求：每周到岗四天。"


def test_shixiseng_ingests_and_tracks_budget_and_cooldown(tmp_path, monkeypatch):
    cfg = M0Config()
    cfg.collect.cities = ["上海"]
    cfg.collect.keywords["shixiseng"] = ["产品"]
    cfg.rules.blocked_companies = ["屏蔽公司"]
    cfg.rules.excluded_title_keywords = ["销售"]
    configs = []
    timeouts = []

    def run(script, config, *, timeout):
        assert script == "shixiseng_collect.mjs"
        configs.append(config)
        timeouts.append(timeout)
        if len(configs) == 2:
            return {"status": "auth_expired", "pages_checked": 1, "details_checked": 0}
        return {"status": "success", "pages_checked": 2, "details_checked": 1, "records": [{
            "source_external_id": "sx:1", "source_url": "https://www.shixiseng.com/intern/1",
            "company_name": "样例科技", "job_title": "产品实习生", "city": "上海",
            "clean_full_jd": JD, "apply_method": "portal",
        }]}

    monkeypatch.setattr(ego_collect, "run_ego_script", run)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        guard = SafetyGuard(db)
        guard.record_usage("shixiseng", pages=77, details=43)
        result = lifecycle.run_shixiseng_refresh(db, cfg, quick=True)
        assert result["status"] == "success"
        assert result["new_count"] == result["fetched_count"] == 1
        config, = configs
        timeout, = timeouts
        assert 0 < timeout <= 90
        assert config["cities"] == ["上海"] and config["keywords"] == ["产品"]
        assert config["include_feed"] is True and config["known_external_ids"] == []
        assert config["blocked_companies"] == ["屏蔽公司"] and config["excluded_title_keywords"] == ["销售"]
        assert config["max_pages_budget"] == 2 and config["max_details_budget"] == 2
        assert config["max_pages_per_keyword"] <= 2
        assert config["max_jobs_per_keyword"] <= 12 and config["max_feed_jobs"] <= 15
        oid, = result["seen_opportunity_ids"]
        source, = db.get_sources_for_opportunity(oid)
        assert source["channel"] == "shixiseng" and source["clean_full_jd"] == format_jd(JD)
        assert source["last_run_id"] == result["run_id"]
        paused = ego_collect.collect_shixiseng(db, cfg, quick=True)
        assert configs[-1]["known_external_ids"] == ["sx:1"]
        assert configs[-1]["max_pages_budget"] == 1
        assert paused["cooldown"]["reason"] == "auth_expired"
        held = ego_collect.collect_shixiseng(db, cfg, quick=True)
        assert len(configs) == 2
        assert held["status"] == "auth_expired" and held["stop_reason"] == "cooldown:auth_expired"
        assert held["pages_checked"] == 0 and held["cooldown"] == paused["cooldown"]
        assert guard.remaining_budget("shixiseng")["pages"] == 0
        guard.clear_cooldown("shixiseng")
        assert ego_collect.collect_shixiseng(db, cfg, quick=True)["stop_reason"] == "daily_budget_exhausted"
        assert len(configs) == 2


def test_sweep_uses_quick_collectors_and_only_lists_needed_posters(tmp_path, monkeypatch):
    cfg = M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])])
    cfg.collect.channels["boss"]["enabled"] = False
    invoked = []

    def xhs(db, m0, *, run_id, quick):
        assert quick
        invoked.append("xhs")
        return {"status": "success", "fetched_count": 2, "updated_count": 1,
                "poster_paths": ["all.png", "ocr.png"], "poster_needed_paths": ["ocr.png", "ocr.png"]}

    def shixiseng(db, m0, *, run_id, quick):
        assert quick
        invoked.append("shixiseng")
        oid, *_ = upsert_source_and_opportunity(db, RawSourceRecord(
            "shixiseng", "1", "https://example.test/job/1", "样例", "产品岗", JD,
            raw_evidence={"needs_jd_dedup": True},
        ), run_id=run_id)
        return {"status": "success", "new_count": 1, "fetched_count": 1, "seen_opportunity_ids": [oid]}

    monkeypatch.setattr(lifecycle, "collect_xhs", xhs)
    monkeypatch.setattr(lifecycle, "collect_shixiseng", shixiseng)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        result = lifecycle.run_fast_sweep(db, cfg)
    assert invoked == ["xhs", "shixiseng"]
    assert list(result["channels"]) == ["boss", "xhs", "shixiseng"]
    assert result["channels"]["boss"]["stop_reason"] == "channel_disabled"
    assert result["new_count"] == result["updated_count"] == 1
    assert result["fetched_count"] == 3
    assert result["pending_eval_count"] == result["needs_jd_dedup_count"] == 1
    assert result["poster_needed_paths"] == ["ocr.png"] and result["needs_ai_eval"] is True


def test_xhs_wrapper_reports_ocr_subset_and_usage(tmp_path, monkeypatch):
    def run(script, config, *, timeout):
        assert script == "xhs_collect.mjs"
        assert config["scan_feed"] is True and config["max_new_posts_per_keyword"] <= 10
        return {"status": "success", "pages_checked": 1, "details_checked": 2, "skipped_posters": 1, "posts": [
            {"poster_paths": ["body.png"], "poster_needed": False},
            {"poster_paths": ["ocr.png"]},
        ]}

    monkeypatch.setattr(ego_collect, "run_ego_script", run)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        result = ego_collect.collect_xhs(db, M0Config(), quick=True)
        assert result["poster_paths"] == ["body.png", "ocr.png"]
        assert result["poster_needed_paths"] == ["ocr.png"] and result["skipped_posters"] == 1
        assert SafetyGuard(db).get_daily_usage("xhs")["details"] == 2


def test_cli_compact_quiet_sweep(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_load_m0", lambda path: M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品"])]))
    monkeypatch.setattr(lifecycle, "collect_shixiseng", lambda *a, **kw: {"status": "success"})
    assert cli.main(["--db", str(tmp_path / "jobs.db"), "m2", "sweep", "--channels", "shixiseng", "--compact"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) <= 10
    assert lines == [
        "SWEEP status=success new=0 updated=0 pending_eval=0 posters=0 dedup=0 needs_ai=no",
        "shixiseng status=success fetched=0 new=0 updated=0",
    ]


def test_cli_db_clean_jds(tmp_path, capsys):
    path = tmp_path / "jobs.db"
    with JobFlowDB(path) as db:
        oid, *_ = upsert_source_and_opportunity(db, RawSourceRecord(
            "shixiseng", "1", "https://example.test/job/1", "样例", "产品岗", JD,
        ))
        with db.write_transaction() as con:
            con.execute("UPDATE opportunities SET clean_full_jd=? WHERE opportunity_id=?", (JD, oid))
            con.execute("UPDATE sources SET clean_full_jd=?, raw_jd='' WHERE opportunity_id=?", (JD, oid))
    assert cli.main(["--db", str(path), "db", "clean-jds"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "orphans": {"removed_orphans": 0, "fk_violations_after": 0},
        "jds": {"sources_updated": 1, "opportunities_updated": 1, "xhs_cleaned": 0},
    }
