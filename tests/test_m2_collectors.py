from __future__ import annotations

from urllib.error import HTTPError

import pytest

import yaml

from jobflow.collectors import direct_json, ego_collect, feishu_ats, official_runner, workday
from jobflow.collectors.xhs_ingest import export_known_xhs_note_ids, ingest_xhs_posts
from jobflow.db import JobFlowDB
from jobflow.dedup import ingest_records
from jobflow.m0 import M0Config
from jobflow.models import CollectorResult, RawSourceRecord


def test_feishu_resolves_city_filters_and_respects_company_budget(monkeypatch):
    cfg = M0Config()
    cfg.collect.cities = ["上海市", "杭州"]
    cfg.collect.keywords["default"] = ["产品", "运营"]
    cfg.collect.channels["official"]["max_pages_per_company"] = 2
    collector = feishu_ats.FeishuAtsCollector(
        slug="sample", company_name="样例", origin="https://example.test",
        portal_url="https://example.test/campus", website_path="campus", portal_type=3,
        page_size=1, opener_factory=lambda: (None, None), delay_range=(0, 0),
    )
    monkeypatch.setattr(collector, "_handshake",
                        lambda *args: ("https://example.test", "https://example.test/campus", "csrf"))
    searches = []

    def request(opener, url, **kwargs):
        if url.endswith("/search/job/filters"):
            return {"code": 0, "data": {"locations": [{"name": "上海市", "location_code": "SH-custom"}]}}
        assert url.endswith("/search/job/posts")
        searches.append(kwargs["json_body"])
        return {"code": 0, "data": {"count": 3, "job_post_list": [{"id": "known", "title": "实习生"}]}}

    monkeypatch.setattr(feishu_ats, "read_json_url", request)
    result = collector.collect(cfg, known_external_ids={"sample:known"})
    assert result.meta["pages_checked"] == 2
    assert [p["keyword"] for p in searches] == ["产品", "运营"]
    assert all(p["location_code_list"] == ["SH-custom", "CT_52"] for p in searches)
    assert result.records[0].skip_detail_refresh


def test_feishu_gracefully_drops_city_constraint_when_no_mapping(monkeypatch):
    collector = feishu_ats.FeishuAtsCollector(
        slug="sample", company_name="样例", origin="https://example.test",
        portal_url="https://example.test/campus", website_path="campus", portal_type=3,
    )

    def unavailable(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(feishu_ats, "read_json_url", unavailable)
    kwargs = {"origin": "https://example.test", "referer": "https://example.test/campus", "csrf_token": "csrf"}
    assert collector._resolve_location_codes(None, ["武汉"], **kwargs) == ["CT_154"]
    assert collector._resolve_location_codes(None, ["火星"], **kwargs) == []


@pytest.mark.parametrize(("kind", "field", "body", "expected"), [
    ("tencent", "workCityList", "json_body", ["5"]),
    ("meituan", "cityList", "json_body", [{"code": "001009"}]),
    ("baidu", "workPlace", "form_body", "3100"),
    ("bilibili", "workLocationList", "json_body", ["上海"]),
])
def test_direct_json_passes_platform_city_parameter(kind, field, body, expected, monkeypatch):
    cfg = M0Config()
    cfg.collect.cities = ["上海"]
    cfg.collect.channels["official"]["max_pages_per_company"] = 1
    collector = direct_json.DirectJsonCollector(
        slug=kind, company_name="样例", adapter_kind=kind, opener_factory=lambda: (None, None),
        delay_range=(0, 0),
    )
    monkeypatch.setattr(collector, "_bilibili_handshake", lambda *args: "csrf")
    requests = []

    def request(opener, url, **kwargs):
        if body in kwargs and field in kwargs[body]:
            requests.append(kwargs[body])
        return {"code": 0, "data": {"positionList": [], "list": [], "total": 0}}

    monkeypatch.setattr(direct_json, "read_json_url", request)
    collector.collect(cfg)
    assert len(requests) == 1
    assert requests[0][field] == expected


def test_workday_uses_english_keywords_and_default_only_without_en(monkeypatch):
    cfg = M0Config()
    cfg.collect.keywords["default"] = ["产品"]
    cfg.collect.keywords["en"] = ["Product Intern", "运营", "Design Intern"]
    collector = workday.WorkdayCollector(
        slug="sample", company_name="Sample", host="https://example.test", org="sample",
        site="careers", default_query="China Intern", opener_factory=lambda: (None, None), delay_range=(0, 0),
    )
    seen = []

    def request(opener, url, **kwargs):
        seen.append(kwargs["json_body"]["searchText"])
        return {"jobPostings": [], "total": 0}

    monkeypatch.setattr(workday, "read_json_url", request)
    collector.collect(cfg)
    assert seen == ["Product Intern", "Design Intern"]
    seen.clear()
    cfg.collect.keywords["en"] = []
    collector.collect(cfg)
    assert seen == ["China Intern"]


def test_workday_stops_all_remaining_queries_on_429(monkeypatch):
    cfg = M0Config()
    cfg.collect.keywords["en"] = ["Product", "Design"]
    collector = workday.WorkdayCollector(
        slug="sample", company_name="Sample", host="https://example.test", org="sample",
        site="careers", opener_factory=lambda: (None, None), delay_range=(0, 0),
    )
    seen = []

    def request(opener, url, **kwargs):
        seen.append(kwargs["json_body"]["searchText"])
        raise HTTPError(url, 429, "too many requests", {}, None)

    monkeypatch.setattr(workday, "read_json_url", request)
    result = collector.collect(cfg)
    assert seen == ["Product"]
    assert result.status in ("paused_risk", "failed", "partial")
    assert "429" in result.error_summary


def test_xhs_ingests_poster_contact_and_marks_closed_without_downgrading_applied(tmp_path):
    cfg = M0Config()
    poster = str(tmp_path / "poster.png")
    posts = [
        {"note_id": "a", "title": "样例科技产品实习招募", "body": "上海实习", "poster_paths": [poster]},
        {"note_id": "b", "title": "另一家公司招聘运营实习", "body": "上海实习", "poster_paths": [poster]},
    ]
    text = "岗位职责：负责产品需求调研，梳理用户反馈，协作研发完成版本交付，并持续跟踪核心指标。\n"
    text += "简历投递：jobs@example.test\n邮件主题：姓名-学校-岗位"
    with JobFlowDB(tmp_path / "jobs.db") as db:
        result = ingest_xhs_posts(db, cfg, posts, poster_texts={poster: text})
        assert result["new_count"] == 2
        assert export_known_xhs_note_ids(db) == ["a", "b"]
        rows = {source["source_external_id"]: (oid, source)
                for oid in result["seen_opportunity_ids"] for source in db.get_sources_for_opportunity(oid)}
        oid, source = rows["a"]
        assert source["apply_method"] == "email"
        assert source["apply_target"] == "jobs@example.test"
        assert source["naming_rule"] == "邮件主题:姓名-学校-岗位"
        assert "需求调研" in source["clean_full_jd"]
        db.record_application(rows["b"][0], applied_channel="email")
        closed = ingest_xhs_posts(db, cfg, [{"note_id": "a", "body": "已停止招聘"},
                                           {"note_id": "b", "body": "帖子已删除"}])
        assert closed["expired_count"] == 1
        assert db.get_opportunity(oid)["status"] == "expired"
        assert db.get_opportunity(rows["b"][0])["status"] == "applied"
        assert all(db.get_sources_for_opportunity(item[0])[0]["source_status"] == "closed"
                   for item in rows.values())


def test_ego_wrappers_pass_known_ids_and_sync_contacted_and_poster_paths(tmp_path, monkeypatch):
    cfg = M0Config()
    cfg.collect.keywords["default"] = ["产品"]
    poster = str(tmp_path / "poster.png")

    def run(script, config, **kwargs):
        if script == "boss_collect.mjs":
            assert config["known_external_ids"] == ["old"]
            return {"status": "success", "pages_checked": 2, "already_contacted_ids": ["old"], "contacted_job_ids": ["new"],
                    "records": [{"source_external_id": "new", "source_url": "https://www.zhipin.com/job_detail/new.html",
                                 "company_name": "样例科技", "job_title": "产品实习",
                                 "clean_full_jd": "负责产品需求分析、整理反馈并协作完成版本交付。"}]}
        assert script == "xhs_collect.mjs"
        assert config["known_note_ids"] == ["known-note"]
        return {"status": "partial", "pages_checked": 1, "posts": [
            {"note_id": "new-note", "title": "样例公司实习", "body": "上海产品，招实习生", "poster_paths": [poster]},
        ]}

    monkeypatch.setattr(ego_collect, "run_ego_script", run)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        old = RawSourceRecord("boss", "old", "https://www.zhipin.com/job_detail/old.html", "旧公司",
                              "运营实习", "负责市场运营调研、素材整理、活动执行和数据分析。")
        ingest_records(db, [old])
        ingest_xhs_posts(db, cfg, [{"note_id": "known-note", "title": "实习招募", "body": "上海实习"}])
        result = ego_collect.collect_boss(db, cfg)
        assert (result["pages_checked"], result["applied_count"]) == (2, 2)
        assert len(db.list_applications()) == 2
        assert all(row["status"] == "applied" for row in db.list_opportunities(channel="boss", only_admitted=False))
        xhs = ego_collect.collect_xhs(db, cfg, poster_dir=tmp_path)
        assert xhs["status"] == "partial"
        assert xhs["poster_paths"] == [poster]
        assert export_known_xhs_note_ids(db) == ["known-note", "new-note"]


def test_official_registry_runner_injects_company_scoped_known_ids(tmp_path, monkeypatch):
    class Collector:
        known_id_channel = "official_feishu"

        def collect(self, m0, *, known_external_ids):
            assert known_external_ids == {"bytedance:seen"}
            return CollectorResult("official:bytedance")

    def build(entry):
        assert entry["slug"] == "bytedance"
        return Collector()

    monkeypatch.setattr(official_runner, "build_official_collector", build)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        ingest_records(db, [
            RawSourceRecord("official_feishu", "bytedance:seen", "", "字节跳动", "设计实习", ""),
            RawSourceRecord("official_feishu", "another:seen", "", "其他公司", "测试实习", ""),
        ])
        result, = official_runner.collect_official(db, M0Config(), companies=["bytedance"])
        assert result.channel == "official_feishu"
        assert result.meta["company_slug"] == "bytedance"


def test_ego_portal_uses_deferred_registry_targets_and_known_ids(tmp_path, monkeypatch):
    registry = tmp_path / "registry.yaml"
    registry.write_text(yaml.safe_dump({"companies": [], "batch2_deferred": {"other": [{
        "slug": "sample", "company_name": "样例科技", "browser_batch_recommended": True,
        "portal_url": "https://example.test/careers",
    }]}}), encoding="utf-8")
    cfg = M0Config()
    cfg.collect.cities = ["上海"]
    cfg.collect.keywords["default"] = ["产品"]

    def run(script, config, **kwargs):
        assert script == "portal_collect.mjs"
        assert config["known_external_ids"] == ["sample:known"]
        assert config["max_pages_budget"] == 40 and config["max_details_budget"] == 30
        assert config["targets"] == [{"company_id": "sample", "company_name": "样例科技",
                                      "url": "https://example.test/careers", "keywords": ["产品"],
                                      "cities": ["上海"], "max_items": 20}]
        return {"status": "success", "pages_checked": 1, "records": [{
            "source_external_id": "sample:new", "source_url": "https://example.test/job/new",
            "company_name": "样例科技", "job_title": "产品实习",
            "clean_full_jd": "负责需求分析、整理用户反馈并协作研发完成版本交付。",
        }]}

    monkeypatch.setattr(ego_collect, "run_ego_script", run)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        ingest_records(db, [RawSourceRecord("official_portal_ego", "sample:known", "", "样例科技", "设计实习", "")])
        result = ego_collect.collect_portal(db, cfg, companies=["sample"], registry_path=registry)
        assert result["new_count"] == 1
        guard = ego_collect.SafetyGuard(db)
        assert guard.get_daily_usage("portal_ego") == {"pages": 1, "details": 1, "sends": 0}
        guard.set_cooldown("portal_ego", "paused_risk")
        assert ego_collect.collect_portal(db, cfg)["stop_reason"] == "cooldown:paused_risk"
        assert db.known_external_ids(["official_portal_ego"])["official_portal_ego"] == {"sample:known", "sample:new"}


def test_direct_json_budget_spans_keywords_and_skips_known_job_details(monkeypatch):
    cfg = M0Config()
    cfg.collect.keywords["default"] = ["产品", "运营"]
    cfg.collect.channels["official"]["max_pages_per_company"] = 2
    collector = direct_json.DirectJsonCollector(
        slug="tencent", company_name="腾讯", adapter_kind="tencent",
        page_size=1, opener_factory=lambda: (None, None), delay_range=(0, 0),
    )
    keywords = []

    def request(opener, url, **kwargs):
        assert url.endswith("/searchPosition")
        keywords.append(kwargs["json_body"]["keyword"])
        return {"status": 0, "data": {"positionList": [{"postId": "seen", "positionTitle": "产品实习"}],
                                      "count": 4}}

    monkeypatch.setattr(direct_json, "read_json_url", request)
    result = collector.collect(cfg, known_external_ids={"tencent:seen"})
    assert keywords == ["产品", "运营"]
    assert result.meta["pages_checked"] == 2
    assert result.status == "partial"
    observed, = result.records
    assert observed.source_external_id == "tencent:seen"
    assert observed.skip_detail_refresh
