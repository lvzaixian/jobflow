from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import hashlib
import json
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, TYPE_CHECKING

import yaml

from .models import TargetTrack, VALID_TRACK_TIERS
from .paths import atomic_write_text, default_m0_path, legacy_profile_path

if TYPE_CHECKING:
    from .db import JobFlowDB


@dataclass
class CollectConfig:
    cities: List[str] = field(default_factory=list)
    remote_ok: bool = False
    employment_types: List[str] = field(default_factory=list)
    keywords: Dict[str, List[str]] = field(
        default_factory=lambda: {key: [] for key in ("default", "boss", "xhs", "shixiseng", "en")}
    )
    official_companies_mode: str = "all_batch1"
    official_companies_list: List[str] = field(default_factory=list)
    channels: Dict[str, Dict[str, Any]] = field(default_factory=lambda: {
        "official": {"enabled": True, "max_pages_per_company": 6},
        "boss": {"enabled": True, "mode": "ego_lite", "include_feed": True,
                 "max_jobs_per_keyword": 25, "max_pages_per_keyword": 4, "max_feed_jobs": 25},
        "xhs": {"enabled": True, "max_new_posts_per_keyword": 15, "scan_feed": True},
        "shixiseng": {"enabled": True, "include_feed": True, "max_jobs_per_keyword": 25,
                      "max_pages_per_keyword": 3, "max_feed_jobs": 20},
    })


@dataclass
class RulesConfig:
    excluded_title_keywords: List[str] = field(default_factory=list)
    excluded_jd_keywords: List[str] = field(default_factory=list)
    blocked_companies: List[str] = field(default_factory=list)
    filter_outsourcing: str = "tag"
    freshness_max_days: Optional[int] = 21
    hr_active_max_days: Optional[int] = 14
    missing_runs_to_expire: int = 3
    daily_salary_min: Optional[float] = None
    monthly_salary_min: Optional[float] = None
    languages: List[str] = field(default_factory=lambda: ["zh", "en"])


@dataclass
class SemanticConfig:
    target_roles: str = ""
    focus_and_exclusions: str = ""
    hard_eligibility: str = ""
    priority_companies: str = ""
    preferences: List[str] = field(default_factory=list)


@dataclass
class DeliveryConfig:
    email_mode: str = "draft_only"
    boss_mode: str = "prefill_only"
    boss_daily_limit: int = 20
    boss_delay_seconds: List[int] = field(default_factory=lambda: [45, 120])
    portal_mode: str = "fill_and_pause"
    company_active_application_cap: Optional[int] = None

    def __post_init__(self):
        cap = self.company_active_application_cap
        if cap is not None and (type(cap) is not int or cap < 0):
            raise ValueError("company_active_application_cap 必须是非负整数")


@dataclass
class WorkflowConfig:
    m3_trigger: str = "manual_select"
    auto_prepare_min_fit: int = 2
    auto_prepare_cap: int = 20
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)


@dataclass
class M0Config:
    version: int = 2
    intent_name: str = "求职意向"
    collect: CollectConfig = field(default_factory=CollectConfig)
    rules: RulesConfig = field(default_factory=RulesConfig)
    semantic: SemanticConfig = field(default_factory=SemanticConfig)
    target_tracks: List[TargetTrack] = field(default_factory=list)
    workflow: WorkflowConfig = field(default_factory=WorkflowConfig)

    def is_configured(self) -> bool:
        return self != M0Config()

    def m0_search_hash(self) -> str:
        data = {key: asdict(getattr(self, key)) for key in ("collect", "rules", "semantic")}
        data["target_tracks"] = [asdict(track) for track in self.target_tracks]
        encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]

    def effective_keywords(self, channel_key: str) -> List[str]:
        keywords = self.collect.keywords.get(channel_key, [])
        track_words = []
        if channel_key != "en":
            keywords = keywords or self.collect.keywords.get("default", [])
            groups = [track.keywords for track in self.target_tracks]
            track_words = [group[index] for index in range(max(map(len, groups), default=0))
                           for group in groups if index < len(group)]
        merged = {}
        for keyword in [*keywords, *track_words]:
            keyword = keyword.strip()
            if keyword:
                merged.setdefault(keyword.casefold(), keyword)
        return list(merged.values())

    def track_by_id(self, track_key: str) -> Optional[TargetTrack]:
        key = (track_key or "").strip().casefold()
        return next((track for track in self.target_tracks
                     if key in (track.id.casefold(), track.name.casefold())), None)

    def ai_prompt_slice(self) -> Dict[str, Any]:
        return {"semantic": asdict(self.semantic),
                "target_tracks": [track.to_prompt_dict() for track in self.target_tracks]}


def _mapping(value: Any, name: str) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError(f"{name} must be a mapping")
    return dict(value)


def _strings(value: Any, name: str) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be a list of strings")
    return [item.strip() for item in value if item.strip()]


def _apply_strings(data: Dict[str, Any], *names: str) -> None:
    for name in names:
        if name in data:
            data[name] = _strings(data[name], name)


def _choice(value: str, choices: set, field_name: str) -> None:
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"Invalid {field_name}")


def _load_v2(data: Dict[str, Any]) -> M0Config:
    collect = _mapping(data.get("collect"), "collect")
    _apply_strings(collect, "cities", "employment_types", "official_companies_list")
    defaults = CollectConfig()
    keywords = _mapping(collect.pop("keywords", None), "keywords")
    collect["keywords"] = {**defaults.keywords, **{key: _strings(value, key) for key, value in keywords.items()}}
    channels = defaults.channels
    for name, values in _mapping(collect.pop("channels", None), "channels").items():
        channels.setdefault(name, {}).update(_mapping(values, name))
    channels["boss"]["mode"] = "ego_lite"
    collect_cfg = CollectConfig(**collect, channels=channels)
    _choice(collect_cfg.official_companies_mode, {"all_batch1", "all_enabled", "include", "exclude"},
            "official_companies_mode")
    if type(collect_cfg.remote_ok) is not bool:
        raise ValueError("remote_ok must be a boolean")

    rules = _mapping(data.get("rules"), "rules")
    _apply_strings(rules, "excluded_title_keywords", "excluded_jd_keywords", "blocked_companies", "languages")
    if rules.get("filter_outsourcing") is False:  # YAML 1.1 reads an unquoted 'off' as false.
        rules["filter_outsourcing"] = "off"
    rules_cfg = RulesConfig(**rules)
    _choice(rules_cfg.filter_outsourcing, {"exclude", "tag", "off"}, "filter_outsourcing")
    for name in ("freshness_max_days", "hr_active_max_days", "missing_runs_to_expire"):
        value = getattr(rules_cfg, name)
        if value is None and name != "missing_runs_to_expire":
            continue
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    for name in ("daily_salary_min", "monthly_salary_min"):
        value = getattr(rules_cfg, name)
        try:
            valid = value is None or (type(value) in (int, float) and math.isfinite(value) and value >= 0)
        except OverflowError:
            valid = False
        if not valid:
            unit = "（千元/月，K；只接受数值）" if name == "monthly_salary_min" else ""
            raise ValueError(f"{name} must be a nonnegative finite number{unit}")

    semantic = _mapping(data.get("semantic"), "semantic")
    _apply_strings(semantic, "preferences")
    raw_tracks = data.get("target_tracks")
    if raw_tracks is None:
        raw_tracks = []
    if not isinstance(raw_tracks, list):
        raise ValueError("target_tracks must be a list")
    tracks = []
    track_ids = set()
    for value in raw_tracks:
        track = _mapping(value, "target track")
        _apply_strings(track, "keywords")
        for key in ("id", "name"):
            if not isinstance(track.get(key), str) or not track[key].strip():
                raise ValueError("A target track requires id and name")
            track[key] = track[key].strip()
        _choice(track.get("priority_tier", "secondary"), VALID_TRACK_TIERS, "priority_tier")
        if track["id"].casefold() in track_ids:
            raise ValueError("Duplicate target track id")
        track_ids.add(track["id"].casefold())
        tracks.append(TargetTrack(**track))

    workflow = _mapping(data.get("workflow"), "workflow")
    delivery = DeliveryConfig(**_mapping(workflow.pop("delivery", None), "delivery"))
    workflow_cfg = WorkflowConfig(**workflow, delivery=delivery)
    _choice(workflow_cfg.m3_trigger, {"manual_select", "auto_pipeline"}, "m3_trigger")
    _choice(delivery.email_mode, {"draft_only", "auto_send"}, "email_mode")
    _choice(delivery.boss_mode, {"prefill_only", "auto_send"}, "boss_mode")
    _choice(delivery.portal_mode, {"fill_and_pause"}, "portal_mode")
    return M0Config(intent_name=data.get("intent_name") or "求职意向", collect=collect_cfg,
                    rules=rules_cfg, semantic=SemanticConfig(**semantic), target_tracks=tracks,
                    workflow=workflow_cfg)


def _convert_v1(data: Dict[str, Any]) -> Dict[str, Any]:
    collect = _mapping(data.get("layer1_collect"), "layer1_collect")
    legacy_rules = _mapping(data.get("layer2_rules"), "layer2_rules")
    rules = {item.name: legacy_rules[item.name] for item in fields(RulesConfig) if item.name in legacy_rules}
    semantic = _mapping(data.get("layer3_ai"), "layer3_ai")
    official = _mapping(collect.get("official_companies"), "official_companies")
    limits = _mapping(collect.get("crawl_limits"), "crawl_limits")
    keywords = collect.get("search_keywords")
    if isinstance(keywords, (list, str)):
        keywords = {"default": keywords}
    platforms = _strings(collect.get("boss_platforms"), "boss_platforms")
    platforms = list(dict.fromkeys("51job" if name.lower() == "job51" else name.lower() for name in platforms))
    platforms = [name for name in platforms if name in {"boss", "zhilian", "51job", "liepin"}]
    company_scales = _strings(collect.get("company_scales"), "company_scales")
    boss_settings = {
        "platforms": platforms or ["boss"],
        "max_pages_per_keyword": max(1, int(limits.get("boss_max_pages") or 2)),
        "max_jobs_per_keyword": max(1, int(limits.get("boss_max_jobs_per_run") or 30)),
    }
    if company_scales:
        boss_settings["company_scales"] = company_scales
    for name in ("freshness_max_days", "hr_active_max_days", "daily_salary_min", "monthly_salary_min"):
        value = rules.get(name)
        number = float(value) if value not in (None, "") else 0
        if not math.isfinite(number):
            raise ValueError(f"Invalid legacy {name}")
        if name.endswith("_days"):
            number = int(number)
        rules[name] = number if number > 0 else None
    rules.setdefault("languages", [])
    rules["languages"] = [name.lower() for name in _strings(rules["languages"], "languages")]
    rules["filter_outsourcing"] = ("off" if rules.get("filter_outsourcing") is False
                                   else str(rules.get("filter_outsourcing") or "tag").strip().lower())
    tracks = data.get("target_tracks")
    if tracks is None:
        tracks = semantic.get("target_tracks")
    if tracks is not None:
        if not isinstance(tracks, list):
            raise ValueError("target_tracks must be a list")
        track_keys = {"id", "name", "priority_tier", "keywords", "focus"}
        tracks = [{key: value for key, value in _mapping(track, "target track").items() if key in track_keys}
                  for track in tracks]
        for track in tracks:
            track["priority_tier"] = str(track.get("priority_tier") or "secondary").strip().lower()
    return {
        "intent_name": data.get("profile_name"),
        "collect": {
            "cities": collect.get("cities"), "employment_types": collect.get("employment_types"),
            "keywords": keywords, "official_companies_mode": str(official.get("mode") or "all_batch1").strip().lower(),
            "official_companies_list": official.get("list"),
            "channels": {
                "official": {"max_pages_per_company": max(1, int(limits.get("official_max_pages_per_company") or 3))},
                "boss": boss_settings,
                "xhs": {"max_new_posts_per_keyword": max(1, int(limits.get("xhs_max_posts_per_run") or 25))},
            },
        },
        "rules": rules,
        "semantic": {
            "target_roles": semantic.get("target_roles_and_aliases") or "",
            "focus_and_exclusions": semantic.get("role_focus_and_exclusions") or "",
            "hard_eligibility": semantic.get("hard_eligibility") or "",
            "priority_companies": semantic.get("priority_companies_and_tracks") or "",
            "preferences": semantic.get("ranking_preferences"),
        },
        "target_tracks": tracks,
    }


def _read_yaml(path: Path) -> Dict[str, Any]:
    try:
        return _mapping(yaml.safe_load(path.read_text(encoding="utf-8")), "M0 YAML")
    except yaml.YAMLError as exc:
        raise ValueError(f"m0-intent.yaml 配置格式有误: {exc}") from exc


def _parse_config(data: Dict[str, Any], *, legacy: bool = False) -> M0Config:
    try:
        return _load_v2(_convert_v1(data) if legacy else data)
    except TypeError as exc:
        raise ValueError(f"m0-intent.yaml 配置格式有误: {exc}") from exc


def load_m0(path: Optional[Path] = None) -> M0Config:
    selected = Path(path).expanduser() if path is not None else default_m0_path()
    if path is None and not os.environ.get("JOBFLOW_M0") and not selected.exists():
        selected = legacy_profile_path()
        if not selected.exists():
            return M0Config()
    data = _read_yaml(selected)
    version = data.get("version")
    legacy_fields = {"layer1_collect", "layer2_rules", "layer3_ai", "profile_id", "profile_name"}
    if version in (1, "1") or (version is None and legacy_fields.intersection(data)):
        return _parse_config(data, legacy=True)
    if version not in (None, 2, "2"):
        raise ValueError("Unsupported M0 version")
    return _parse_config(data)


def m0_state(path: Path) -> str:
    try:
        return "valid" if load_m0(path).is_configured() else "blank"
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "corrupt"


def has_usable_search_scope(cfg: M0Config) -> bool:
    from .filters import offers_remote, work_cities

    if any(work_cities(city) or offers_remote(city) for city in cfg.collect.cities) or any(
        cfg.effective_keywords(channel) for channel in ("default", "boss", "xhs", "shixiseng", "en")
    ):
        return True
    if (cfg.collect.official_companies_mode != "include" or not cfg.collect.official_companies_list
            or cfg.collect.channels.get("official", {}).get("enabled") is False):
        return False
    from .collectors.official_runner import load_official_registry, select_companies
    return bool(select_companies(load_official_registry(), cfg))


def save_m0(cfg: M0Config, path: Path) -> None:
    path = Path(path).expanduser()
    document = yaml.safe_dump(asdict(cfg), allow_unicode=True, sort_keys=False)
    atomic_write_text(path, document)


def migrate_v1_profile_to_m0(v1_path: Path, m0_path: Path) -> M0Config:
    if Path(v1_path).expanduser().resolve() == Path(m0_path).expanduser().resolve():
        raise ValueError("Use a separate path for the migrated M0 config")
    data = _read_yaml(Path(v1_path).expanduser())
    if data.get("version") not in (None, 1, "1") or {"collect", "rules", "semantic"}.intersection(data):
        raise ValueError("Expected a legacy M2 profile")
    cfg = _parse_config(data, legacy=True)
    save_m0(cfg, m0_path)
    return cfg


def check_m0_changed(db: JobFlowDB, m0_cfg: M0Config) -> Dict[str, Any]:
    current = m0_cfg.m0_search_hash()
    previous = db.get_meta("last_full_m0_hash")
    return {"changed": current != previous, "current_hash": current, "last_hash": previous}
