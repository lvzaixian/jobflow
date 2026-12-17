from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import re

import pytest

from jobflow.db import JobFlowDB
from jobflow.m0 import M0Config, TargetTrack, check_m0_changed, load_m0, migrate_v1_profile_to_m0, save_m0
from jobflow.paths import M0_EXAMPLE_PATH, OFFICIAL_REGISTRY_PATH, REPO_ROOT, default_db_path, find_repo_root


@pytest.mark.parametrize("area,key,new_value", [
    ("collect", "cities", ["上海"]),
    ("collect", "keywords", {"default": ["数据分析"], "boss": [], "xhs": [], "en": []}),
    ("rules", "excluded_title_keywords", ["example"]),
    ("rules", "freshness_max_days", 10),
    ("semantic", "target_roles", "Technical writing"),
    ("semantic", "preferences", ["Applied research"]),
])
def test_m0_hash_tracks_search_changes(area, key, new_value):
    cfg = M0Config()
    updated = deepcopy(cfg)
    setattr(getattr(updated, area), key, new_value)
    assert re.fullmatch("[a-f0-9]{16}", cfg.m0_search_hash())
    assert updated.m0_search_hash() != cfg.m0_search_hash()


def test_m0_hash_canonical_and_excludes_all_workflow(tmp_path):
    cfg = M0Config(target_tracks=[TargetTrack("data", "数据", "primary", ["数据分析"], "analytics")])
    snapshot = asdict(cfg)
    canonical = {key: snapshot[key] for key in ("collect", "rules", "semantic", "target_tracks")}
    expected = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    assert cfg.m0_search_hash() == expected
    cfg.collect.channels = dict(reversed(list(cfg.collect.channels.items())))
    cfg.workflow.m3_trigger = "auto_pipeline"
    cfg.workflow.auto_prepare_min_fit = 3
    cfg.workflow.auto_prepare_cap = 50
    cfg.workflow.delivery.email_mode = "auto_send"
    cfg.workflow.delivery.boss_mode = "auto_send"
    cfg.workflow.delivery.boss_delay_seconds = [60, 90]
    cfg.workflow.delivery.boss_daily_limit = 5
    cfg.intent_name = "Another display name"
    assert cfg.m0_search_hash() == expected
    with JobFlowDB(tmp_path / "test.db") as db:
        assert check_m0_changed(db, cfg) == {"changed": True, "current_hash": expected, "last_hash": ""}
        db.set_meta("last_full_m0_hash", expected)
        assert check_m0_changed(db, cfg) == {"changed": False, "current_hash": expected, "last_hash": expected}
        cfg.target_tracks[0].focus = "A new focus"
        assert check_m0_changed(db, cfg) == {
            "changed": True, "current_hash": cfg.m0_search_hash(), "last_hash": expected,
        }
        assert db.get_meta("last_full_m0_hash") == expected


def test_en_keyword_isolation_and_prompt_slice():
    cfg = M0Config(target_tracks=[TargetTrack("sample", "方向", keywords=["产品", "Track keyword"])])
    cfg.collect.keywords = {"default": ["数据", "产品"], "boss": ["  Search ", "search"]}
    assert cfg.effective_keywords("en") == []
    cfg.collect.keywords["en"] = ["English role"]
    assert cfg.effective_keywords("en") == ["English role"]
    assert cfg.effective_keywords("xhs") == ["数据", "产品", "Track keyword"]
    assert cfg.effective_keywords("boss") == ["Search", "产品", "Track keyword"]
    assert cfg.effective_keywords("shixiseng") == ["数据", "产品", "Track keyword"]
    assert cfg.track_by_id("方向").id == "sample"
    cfg.semantic.target_roles = "Example roles"
    assert cfg.ai_prompt_slice() == {
        "semantic": {"target_roles": "Example roles", "focus_and_exclusions": "", "hard_eligibility": "",
                     "priority_companies": "", "preferences": []},
        "target_tracks": [{"id": "sample", "name": "方向", "priority_tier": "secondary", "focus": ""}],
    }


@pytest.fixture
def v1_profile(tmp_path):
    profile = tmp_path / "profile.yaml"
    profile.write_text("""
profile_id: fixture
profile_name: 样例意向
layer1_collect:
  search_keywords: {default: [数据分析], boss: [产品实习], en: [Analyst]}
  cities: 上海
  employment_types: [internship, campus]
  boss_platforms: [boss, job51]
  official_companies: {mode: include, list: [example]}
  crawl_limits: {boss_max_pages: 5, boss_max_jobs_per_run: 40, official_max_pages_per_company: 8, xhs_max_posts_per_run: 13}
layer2_rules:
  excluded_title_keywords: [销售]
  excluded_jd_keywords: 临时派遣
  blocked_companies: [Example Staffing]
  filter_outsourcing: off
  freshness_max_days: '18'
  daily_salary_min: '150'
  languages: [ZH, EN]
layer3_ai:
  target_roles_and_aliases: 产品与分析
  role_focus_and_exclusions: 用户研究
  hard_eligibility: 支持实习
  priority_companies_and_tracks: example
  ranking_preferences: [有反馈闭环]
  target_tracks:
    - id: data
      name: 分析
      priority_tier: primary
      keywords: [数据分析, 数据实习]
      focus: 用户反馈
""", encoding="utf-8")
    return profile


def test_v1_loading_and_explicit_migration(v1_profile, tmp_path):
    original = v1_profile.read_bytes()
    cfg = load_m0(v1_profile)
    assert cfg.version == 2 and cfg.intent_name == "样例意向"
    assert cfg.collect.cities == ["上海"]
    assert cfg.collect.employment_types == ["internship", "campus"]
    assert cfg.collect.official_companies_mode == "include"
    assert cfg.collect.official_companies_list == ["example"]
    assert cfg.collect.channels["boss"]["platforms"] == ["boss", "51job"]
    assert cfg.collect.channels["boss"]["max_pages_per_keyword"] == 5
    assert cfg.collect.channels["boss"]["max_jobs_per_keyword"] == 40
    assert cfg.collect.channels["official"]["max_pages_per_company"] == 8
    assert cfg.collect.channels["xhs"]["max_new_posts_per_keyword"] == 13
    assert cfg.rules.excluded_title_keywords == ["销售"]
    assert cfg.rules.excluded_jd_keywords == ["临时派遣"]
    assert cfg.rules.blocked_companies == ["Example Staffing"]
    assert cfg.rules.filter_outsourcing == "off"
    assert cfg.rules.freshness_max_days == 18 and cfg.rules.hr_active_max_days is None
    assert cfg.rules.daily_salary_min == 150
    assert cfg.rules.languages == ["zh", "en"]
    assert asdict(cfg.semantic) == {
        "target_roles": "产品与分析", "focus_and_exclusions": "用户研究", "hard_eligibility": "支持实习",
        "priority_companies": "example", "preferences": ["有反馈闭环"],
    }
    assert cfg.effective_keywords("en") == ["Analyst"]
    assert cfg.effective_keywords("boss") == ["产品实习", "数据分析", "数据实习"]
    assert cfg.track_by_id("data").priority_tier == "primary"
    assert asdict(cfg.workflow) == asdict(M0Config().workflow)
    path = tmp_path / "next" / "intent.yaml"
    assert migrate_v1_profile_to_m0(v1_profile, path) == cfg
    assert load_m0(path) == cfg
    assert v1_profile.read_bytes() == original
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(ValueError, match="separate"):
        migrate_v1_profile_to_m0(v1_profile, v1_profile)


def test_default_path_precedence_and_environment(v1_profile, tmp_path, monkeypatch):
    requested = tmp_path / "m0.yaml"
    monkeypatch.delenv("JOBFLOW_M0", raising=False)
    monkeypatch.setattr("jobflow.m0.default_m0_path", lambda: requested)
    monkeypatch.setattr("jobflow.m0.legacy_profile_path", lambda: v1_profile)
    assert load_m0().intent_name == "样例意向"
    assert not requested.exists()
    save_m0(M0Config(intent_name="v2 on disk"), requested)
    assert load_m0().intent_name == "v2 on disk"
    override = tmp_path / "override.yaml"
    save_m0(M0Config(intent_name="override"), override)
    monkeypatch.undo()
    monkeypatch.setenv("JOBFLOW_M0", str(override))
    monkeypatch.setenv("JOBFLOW_DB", str(tmp_path / "override.db"))
    assert load_m0().intent_name == "override"
    assert load_m0(requested).intent_name == "v2 on disk"
    assert default_db_path() == tmp_path / "override.db"


def test_templates_are_neutral_and_registry_is_valid():
    import yaml

    assert find_repo_root(REPO_ROOT / "jobflow") == REPO_ROOT
    assert load_m0(M0_EXAMPLE_PATH) == M0Config()
    registry = yaml.safe_load(OFFICIAL_REGISTRY_PATH.read_text(encoding="utf-8"))
    assert isinstance(registry, dict) and len(registry.get("companies", [])) >= 20
    assert isinstance(registry.get("batch2_deferred"), dict) and registry["batch2_deferred"]
