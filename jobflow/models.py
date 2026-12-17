from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


VALID_STATUSES = {"candidate", "queued", "applied", "ignored", "expired"}
MISSING_JD = "缺少岗位正文，请补充来源原文"
VALID_TRACK_TIERS = {"primary", "secondary", "fallback"}
TRACK_PRIORITY_BONUS: Dict[str, float] = {
    "primary": 8.0,
    "secondary": 3.0,
    "fallback": 0.0,
}


def default_channel_priority(channel: str, apply_method: str = "") -> int:
    """Deterministic source priority scale used across collectors, DB and ranker."""
    method = (apply_method or "").strip().lower()
    ch = (channel or "").strip().lower()
    if ch in ("shixiseng", "shixiseng_browser"):
        return 65
    if method in ("email", "referral_code"):
        return 100
    if ch == "boss" or method == "boss_chat":
        return 70
    if ch in ("zhilian", "job51", "51job", "liepin", "boss_browser"):
        return 65
    if ch == "xhs" and method in ("dm", "wechat"):
        return 60
    if ch.startswith("official_") or method == "portal":
        return 40
    if method in ("dm", "wechat"):
        return 60
    return 20


@dataclass
class TargetTrack:
    """Optional multi-track focus definition within a single unified Search Profile."""

    id: str
    name: str
    priority_tier: str = "secondary"  # primary (+8) | secondary (+3) | fallback (+0)
    keywords: List[str] = field(default_factory=list)
    focus: str = ""

    def to_prompt_dict(self) -> Dict[str, Any]:
        """Minimal AI semantic representation (strictly excludes search keywords)."""
        return {
            "id": self.id,
            "name": self.name,
            "priority_tier": self.priority_tier,
            "focus": self.focus,
        }

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RawSourceRecord:
    """Standard normalized output produced by every collector."""

    channel: str
    source_external_id: str
    source_url: str
    company_name: str
    job_title: str
    clean_full_jd: str
    city: str = ""
    employment_type: str = "unknown"
    salary_text: str = ""
    attendance_terms: str = ""
    language: str = ""
    published_at: Optional[str] = None
    apply_method: str = ""
    apply_target: str = ""
    naming_rule: str = ""
    hr_active: str = ""
    hr_active_days: Optional[int] = None
    outsourcing_level: str = "clean"
    extra_evidence: str = ""
    channel_priority: Optional[int] = None
    source_status: str = "open"
    is_urgent_hint: bool = False
    extra_tags: List[str] = field(default_factory=list)
    skip_detail_refresh: bool = False
    requisition_id: str = ""
    requisition_issuer: str = ""
    team: str = ""
    employment_type_raw: str = ""
    eligibility: str = ""
    raw_evidence: Dict[str, Any] = field(default_factory=dict)
    raw_jd: str = ""

    def resolved_priority(self) -> int:
        if self.channel_priority is not None:
            return int(self.channel_priority)
        return default_channel_priority(self.channel, self.apply_method)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SourceRow:
    source_id: str
    opportunity_id: str
    channel: str
    channel_priority: int
    source_external_id: str
    source_url: str
    raw_title: str
    raw_company: str
    published_at: Optional[str]
    apply_method: str
    apply_target: str
    naming_rule: str
    hr_active: str
    hr_active_days: Optional[int]
    outsourcing_level: str
    extra_evidence: str
    first_seen_at: str
    last_seen_at: str
    last_run_id: Optional[str]
    source_status: str
    clean_full_jd: str = ""
    city: str = ""
    employment_type: str = "unknown"
    salary_text: str = ""
    attendance_terms: str = ""
    language: str = ""
    is_urgent_hint: bool = False
    extra_tags: List[str] = field(default_factory=list)
    requisition_id: str = ""
    requisition_issuer: str = ""
    team: str = ""
    employment_type_raw: str = ""
    eligibility: str = ""
    raw_evidence: Dict[str, Any] = field(default_factory=dict)
    raw_jd: str = ""
    last_verified_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class OpportunityRow:
    opportunity_id: str
    company_name: str
    company_norm: str
    job_title: str
    title_norm: str
    first_seen_at: str
    last_verified_at: str
    status_updated_at: str
    city: str = ""
    employment_type: str = "unknown"
    salary_text: str = ""
    attendance_terms: str = ""
    language: str = "zh"
    clean_full_jd: str = ""
    jd_hash: str = ""
    best_channel_prio: int = 10
    admitted: bool = True
    filter_stage: str = ""
    filter_reason: str = ""
    matched_track: str = ""
    eval_status: str = "pending"
    eval_reason: str = ""
    eval_digest: str = ""
    ai_fit_level: int = 0
    composite_rank: float = 0.0
    rank_breakdown: Dict[str, Any] = field(default_factory=dict)
    tags: List[str] = field(default_factory=list)
    ai_brief: str = ""
    status: str = "candidate"
    is_starred: bool = False
    user_note: str = ""
    missing_streak: int = 0
    earliest_pub_at: Optional[str] = None
    jd_changed_at: Optional[str] = None
    sources: List[SourceRow] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CollectorResult:
    channel: str
    status: str = "success"
    records: List[RawSourceRecord] = field(default_factory=list)
    error_summary: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)
