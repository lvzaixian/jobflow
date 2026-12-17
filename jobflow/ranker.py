from __future__ import annotations

"""Deterministic opportunity screening and ranking for the v2 opportunity pool."""

from datetime import datetime
import re
from typing import Dict, List, Optional, Sequence, Tuple

from .db import JobFlowDB
from .dedup import hold_for_detail, invalidate_eval, load_opportunity, save_opportunity
from .filters import evaluate_l1, latest_publication, reference_time
from .m0 import M0Config
from .models import TRACK_PRIORITY_BONUS, OpportunityRow, SourceRow
from .normalize import has_jd, normalize_company


def _extract_priority_company_norms(priority_text: str) -> List[str]:
    if not priority_text:
        return []
    tokens = re.split(r"[、,，/；;\s|·]+", priority_text)
    norms: List[str] = []
    for tok in tokens:
        t = tok.strip()
        if len(t) < 2:
            continue
        norm = normalize_company(t)
        if norm and norm not in norms:
            norms.append(norm)
    return norms


def screening_versions(profile: M0Config) -> Tuple[str, str]:
    digest = profile.m0_search_hash()
    return digest, digest


def compute_composite_rank(
    opp: OpportunityRow,
    sources: Sequence[SourceRow],
    profile: M0Config,
    tags: Sequence[str],
    *,
    now: Optional[datetime] = None,
) -> Tuple[float, Dict[str, float]]:
    """Compute transparent deterministic composite_rank and breakdown strictly per Spec §6.3."""
    ref = reference_time(now)
    tag_set = set(tags)

    # 1. AI semantic score: ai_fit_level * 30 (0=unrated, 1=30, 2=60, 3=90)
    ai_semantic = float(max(0, min(3, int(opp.ai_fit_level))) * 30)

    # 2. Urgency & freshness (0 ~ +18)
    urgency_pts = 12.0 if "急招" in tag_set else 0.0
    freshness_pts = 0.0
    anchor_dt = latest_publication(sources, ref)
    if anchor_dt is not None:
        age_hours = max(0.0, (ref - anchor_dt).total_seconds() / 3600.0)
        if age_hours <= 48.0:
            freshness_pts = 6.0
        elif age_hours <= 7.0 * 24.0:
            freshness_pts = 3.0
    urgency_freshness = urgency_pts + freshness_pts

    # 3. Channel direct-hire bonus (0 ~ +12)
    best_prio = max((s.channel_priority for s in sources if s.source_status == "open"), default=0)
    if best_prio >= 100:
        channel_bonus = 12.0
    elif best_prio >= 70:
        channel_bonus = 7.0
    elif best_prio >= 60:
        channel_bonus = 5.0
    elif best_prio >= 40:
        channel_bonus = 2.0
    else:
        channel_bonus = 0.0

    # 4. Priority company bonus (0 / +10)
    priority_norms = _extract_priority_company_norms(profile.semantic.priority_companies)
    priority_bonus = 0.0
    if opp.company_norm and opp.company_norm in priority_norms:
        priority_bonus = 10.0

    # 5. Track priority bonus (0 when single-track / unassigned; primary +8 / secondary +3 / fallback 0)
    track_bonus = 0.0
    if opp.matched_track and profile.target_tracks:
        matched_obj = profile.track_by_id(opp.matched_track)
        if matched_obj is not None:
            track_bonus = float(TRACK_PRIORITY_BONUS.get(matched_obj.priority_tier, 0.0))

    # 6. Risk / closed penalties
    risk_penalty = 0.0
    if "硬条件存疑" in tag_set:
        risk_penalty -= 10.0
    if "可能外包" in tag_set:
        risk_penalty -= 15.0
    if opp.status == "expired":
        risk_penalty -= 50.0

    total = round(
        ai_semantic + urgency_freshness + channel_bonus + priority_bonus + track_bonus + risk_penalty,
        2,
    )
    breakdown = {
        "ai_semantic": ai_semantic,
        "urgency_freshness": urgency_freshness,
        "channel_bonus": channel_bonus,
        "priority_company": priority_bonus,
        "track_priority": track_bonus,
        "risk_penalty": risk_penalty,
    }
    return total, breakdown


def screen(opp: OpportunityRow, profile: M0Config, versions: Tuple[str, str], now: datetime) -> None:
    """Project the current L1 and semantic states without writing to decisions."""
    if opp.status == "applied":
        return
    _, semantic = versions
    if not has_jd(opp.job_title, opp.clean_full_jd):
        hold_for_detail(opp)
        return
    if opp.eval_digest and opp.eval_digest != semantic:
        invalidate_eval(opp)
    ok, reason, tags = evaluate_l1(opp, opp.sources, profile, now=now)
    if not ok:
        opp.admitted, opp.filter_stage, opp.filter_reason = False, "L1_rule", reason
    elif opp.eval_status in ("excluded", "conflict"):
        opp.admitted, opp.filter_stage, opp.filter_reason = False, "L2_ai", opp.eval_reason
    else:
        opp.admitted, opp.filter_stage, opp.filter_reason = True, "", ""
        if opp.eval_status in ("pending", "stale"):
            tags.append("待AI评估")
            if opp.eval_status == "stale":
                tags.append("评估已失效")
        elif opp.eval_status == "needs_review":
            tags.append("待核")
    opp.tags = tags
    opp.composite_rank, opp.rank_breakdown = compute_composite_rank(opp, opp.sources, profile, tags, now=now)


def rescreen_opportunities(db: JobFlowDB, m0_cfg: M0Config, *, now: Optional[datetime] = None) -> int:
    """Re-run filters and rank while preserving the user's lifecycle decisions."""
    ref, versions = reference_time(now), screening_versions(m0_cfg)
    with db.write_transaction() as con:
        rows = con.execute("SELECT * FROM opportunities WHERE status IN ('candidate','queued')").fetchall()
        for row in rows:
            opp = load_opportunity(con, row)
            screen(opp, m0_cfg, versions, ref)
            save_opportunity(con, opp)
    return len(rows)
