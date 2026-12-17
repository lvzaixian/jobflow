from __future__ import annotations

from datetime import timedelta
from typing import Any, Dict, List, Optional

from .db import JobFlowDB, to_json, _upsert
from .normalize import now_shanghai, utc_now_iso
from .paths import parse_iso_ts, safe_json_loads


class SafetyGuard:
    DAILY_PAGE_LIMITS = {"boss": 80, "xhs": 90, "shixiseng": 80, "portal_ego": 40}
    DAILY_DETAIL_LIMITS = {"boss": 45, "xhs": 45, "shixiseng": 45, "portal_ego": 30}
    DEFAULT_COOLDOWN_MINUTES = {"auth_expired": 30, "paused_risk": 120}

    def __init__(self, db: JobFlowDB) -> None:
        self.db = db

    def check_cooldown(self, platform: str, *, prune: bool = False) -> Optional[Dict[str, Any]]:
        key = f"safety.cooldown:{platform}"
        stored = self.db.get_meta(key)
        if not stored:
            return None
        cooldown = safe_json_loads(stored, {})
        until = parse_iso_ts(cooldown.get("until")) if isinstance(cooldown, dict) else None
        if until is not None and until > now_shanghai() and isinstance(cooldown.get("reason"), str):
            return cooldown
        if prune:
            with self.db.write_transaction() as con:
                con.execute("DELETE FROM meta WHERE key=? AND value=?", (key, stored))
        return None

    def set_cooldown(self, platform: str, reason: str, minutes: Optional[int] = None) -> Dict[str, Any]:
        if minutes is None:
            minutes = self.DEFAULT_COOLDOWN_MINUTES[reason]
        if minutes < 0:
            raise ValueError("Cooldown minutes must be nonnegative")
        until = now_shanghai() + timedelta(minutes=minutes)
        cooldown = {"platform": platform, "reason": reason, "until": until.isoformat()}
        self.db.set_meta(f"safety.cooldown:{platform}", to_json(cooldown))
        return cooldown

    def clear_cooldown(self, platform: str) -> None:
        with self.db.write_transaction() as con:
            con.execute("DELETE FROM meta WHERE key=?", (f"safety.cooldown:{platform}",))

    def get_daily_usage(self, platform: str, day: Optional[str] = None) -> Dict[str, int]:
        day = day or now_shanghai().date().isoformat()
        saved = safe_json_loads(self.db.get_meta(f"safety.usage:{platform}:{day}"), {})
        if not isinstance(saved, dict):
            saved = {}
        return {key: saved[key] if type(saved.get(key)) is int and saved[key] >= 0 else 0
                for key in ("pages", "details", "sends")}

    def remaining_budget(
        self, platform: str, *, page_limit: Optional[int] = None, detail_limit: Optional[int] = None,
        send_limit: Optional[int] = None,
    ) -> Dict[str, int]:
        usage = self.get_daily_usage(platform)
        limits = {
            "pages": self.DAILY_PAGE_LIMITS.get(platform, 0) if page_limit is None else page_limit,
            "details": self.DAILY_DETAIL_LIMITS.get(platform, 0) if detail_limit is None else detail_limit,
            "sends": 0 if send_limit is None else send_limit,
        }
        return {key: max(0, limit - usage[key]) for key, limit in limits.items()}

    def record_usage(self, platform: str, *, pages: int = 0, details: int = 0, sends: int = 0) -> Dict[str, int]:
        increments = {"pages": pages, "details": details, "sends": sends}
        if any(type(amount) is not int or amount < 0 for amount in increments.values()):
            raise ValueError("Usage increments must be nonnegative integers")
        now = now_shanghai()
        day = now.date().isoformat()
        with self.db.write_transaction() as con:
            usage = self.get_daily_usage(platform, day)
            usage = {key: usage[key] + amount for key, amount in increments.items()}
            _upsert(con, "meta", "key", {
                "key": f"safety.usage:{platform}:{day}", "value": to_json(usage), "updated_at": utc_now_iso(now),
            })
        return usage

    def get_cursor(self, platform: str, scope: str = "collection", fingerprint: str = "") -> Dict[str, Any]:
        key = "safety.cursor:" + to_json([platform, scope, fingerprint])
        saved = safe_json_loads(self.db.get_meta(key), {})
        return {"last_ids": [], "low_yield_streak": 0, "meta": {},
                **(saved if isinstance(saved, dict) else {})}

    def update_cursor(
        self, platform: str, scope: str = "collection", fingerprint: str = "", *,
        last_ids: Optional[List[str]] = None, low_yield_streak: int = 0, meta: Optional[Dict[str, Any]] = None,
        next_query_idx: Optional[int] = None,
    ) -> Dict[str, Any]:
        cursor = {
            "last_ids": list(last_ids) if last_ids is not None else [],
            "low_yield_streak": low_yield_streak,
            "meta": dict(meta or {}),
        }
        if next_query_idx is not None:
            cursor["next_query_idx"] = next_query_idx
        self.db.set_meta("safety.cursor:" + to_json([platform, scope, fingerprint]), to_json(cursor))
        return cursor

    def platform_health_summary(
        self, platforms: tuple[str, ...] = ("official", "boss", "xhs", "shixiseng"),
    ) -> List[Dict[str, Any]]:
        latest = self.db.latest_runs_by_channel()
        day = now_shanghai().date().isoformat()
        return [
            {"platform": platform, "latest_run": latest.get(platform),
             "daily_usage": self.get_daily_usage(platform, day), "cooldown": self.check_cooldown(platform)}
            for platform in platforms
        ]
