from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta
import errno
import hashlib
import os
from pathlib import Path
import re
import stat
from uuid import uuid4
from typing import Any, Dict, Iterable, Iterator, Optional

from ..db import JobFlowDB, _upsert, to_json
from ..ego_runner import run_ego_script
from ..m0 import M0Config
from ..m3.materials import open_boss_source, validate_material_ready
from ..normalize import SHANGHAI_TZ, now_shanghai, utc_now_iso
from ..paths import atomic_write_text, parse_iso_ts, safe_json_loads
from ..web.daemon import runtime_dir_for
from ..safety import SafetyGuard


BOSS_WARNING = "请先关闭 BOSS 默认自动打招呼语，再确认投递。"


def approved_materials(
    db: JobFlowDB, channel: str, opportunity_ids: Optional[Iterable[str]] = None,
) -> Iterator[Dict[str, Any]]:
    selected = None if opportunity_ids is None else set(opportunity_ids)
    for material in db.list_materials(review_status="approved"):
        oid = material["opportunity_id"]
        if channel != "all" and material["channel_type"] != channel:
            continue
        if selected is not None and oid not in selected:
            continue
        opportunity = db.get_opportunity(oid)
        if opportunity and opportunity["status"] != "applied":
            yield {**opportunity, **material}


def count_boss_sent_today(db: JobFlowDB) -> int:
    today = now_shanghai().date().isoformat()
    count = 0
    for row in db.list_applications():
        if row["applied_channel"] != "boss" or row["external_receipt"] == "already_contacted":
            continue
        stamp = parse_iso_ts(row["applied_at"])
        if stamp is None:
            continue
        count += int(stamp.astimezone(SHANGHAI_TZ).date().isoformat() == today)
    return count


def make_proof_path(db, oid, prefix, extension):
    if not re.fullmatch(r"[\w-]+", oid):
        raise ValueError("岗位标识不能用作证明目录")
    root = db.db_path.parent.resolve() / "proofs"
    directory = root / oid
    for path in (root, directory):
        path.mkdir(mode=0o700, exist_ok=True)
        if path.is_symlink():
            raise ValueError("证明目录不能是符号链接")
        path.chmod(0o700)
    stamp = now_shanghai().strftime("%Y%m%dT%H%M%S%f")
    return directory / f"{prefix}_{stamp}_{uuid4().hex[:8]}{extension}"


def image_proof(db, oid, path, *, channel, kind, label):
    root = db.db_path.parent.resolve() / "proofs"
    path = Path(path)
    try:
        relative = path.relative_to(root)
        directory = root / oid
        if (path.parent != directory or root.is_symlink() or directory.is_symlink()
                or path.suffix.lower() not in {".png", ".jpg", ".jpeg"}):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as proof:
            if not stat.S_ISREG(os.fstat(proof.fileno()).st_mode):
                return None
            if os.name == "posix":
                os.fchmod(proof.fileno(), 0o600)
            else:
                path.chmod(0o600)
            sha256 = hashlib.sha256()
            for chunk in iter(lambda: proof.read(65536), b""):
                sha256.update(chunk)
        return {"proof_id": path.stem, "kind": kind, "channel": channel, "label": label,
                "captured_at": utc_now_iso(), "relative_path": relative.as_posix(),
                "sha256": sha256.hexdigest()}
    except (OSError, ValueError):
        return None


@contextmanager
def delivery_checkpoint(db, filename):
    directory = runtime_dir_for(db.db_path.resolve())
    checkpoint = directory / filename
    if checkpoint.is_symlink():
        raise ValueError("投递检查点不能是符号链接")
    # Keep the lock inode across runs so two batches cannot take different locks.
    with (directory / f"{checkpoint.stem}.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                if not lock.tell():
                    lock.write(b"\0")
                    lock.flush()
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                raise
            yield None
        else:
            yield checkpoint


def _read_boss_checkpoint(checkpoint):
    saved = safe_json_loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {"results": []}
    if not isinstance(saved, dict) or not isinstance(saved.get("results"), list):
        raise ValueError("BOSS 检查点损坏，请先核对上次投递结果")
    return saved


def _record_boss_results(db, result, submitted=None, *, batch_id=None):
    sent_ids = set()
    for item in result.get("results", []):
        oid, status = item.get("opportunity_id"), item.get("item_status")
        if (submitted is not None and oid not in submitted) or not isinstance(oid, str):
            continue
        opportunity = db.get_opportunity(oid)
        if batch_id is None and any(intent["state"] in ("sending", "outcome_unknown")
                                    for _, _, _, intent in db._delivery_locks(oid)):
            continue
        if not opportunity:
            continue
        if status in ("ready_for_manual_chat", "prefilled"):
            with db.write_transaction() as con:
                if db.get_opportunity(oid)["status"] != "applied" and not list(db._delivery_locks(oid)):
                    _upsert(con, "meta", "key", {"key": f"delivery.inflight:{oid}",
                        "value": to_json({"channel": "boss", "state": "handoff"}), "updated_at": utc_now_iso()})
            continue
        if status == "job_closed":
            source = open_boss_source(db, oid)
            if source:
                db.mark_source_closed(source["source_id"], reason="job_closed")
            if opportunity["status"] != "applied" and not any(
                row["source_status"] == "open" for row in db.get_sources_for_opportunity(oid)
            ):
                db.set_status(oid, "expired")
        if status == "outcome_unknown" or (
            status == "failed" and result.get("stop_reason") == "send_unconfirmed"
            and item.get("detail", "").startswith("Send outcome may be unknown")
        ):
            if opportunity["status"] != "applied" and batch_id is None:
                db.set_meta(f"boss.delivery_unknown:{oid}", "1")
            continue
        if status not in ("sent", "verified_sent", "already_contacted"):
            continue
        if status != "already_contacted":
            sent_ids.add(oid)
        row = (submitted[oid] if submitted is not None else db.get_material(oid)) or {}
        proof = None
        if item.get("proof_saved") and item.get("proof_path"):
            proof = image_proof(db, oid, item["proof_path"], channel="boss", kind="boss_chat", label="BOSS 聊天截图")
        if opportunity["status"] != "applied":
            snapshot = {"greeting_text": row.get("greeting_text", "")}
            if row.get("resume_png_path"):
                snapshot["resume_png_path"] = row["resume_png_path"]
            with db.write_transaction() as con:
                intent = safe_json_loads(db.get_meta(f"delivery.inflight:{oid}"), {})
                if batch_id is not None and (not isinstance(intent, dict) or intent.get("batch_id") != batch_id):
                    continue
                if db.get_opportunity(oid)["status"] != "applied":
                    db._record_application(con, oid, applied_channel="boss", resume_snapshot_path=row.get("resume_pdf_path", ""),
                                           content_snapshot=snapshot, external_receipt=status,
                                           proofs=[proof] if proof else None)
                if batch_id is not None and status != "already_contacted":
                    con.execute("DELETE FROM meta WHERE key=?", (f"delivery.inflight:{oid}",))
        elif proof:
            application = next((r for r in db.list_applications() if r["opportunity_id"] == oid), {})
            if not any(p.get("proof_id") == proof["proof_id"] for p in application.get("proofs", [])):
                db.append_application_proof(oid, proof)
        if db.get_meta(f"boss.delivery_unknown:{oid}"):
            db.set_meta(f"boss.delivery_unknown:{oid}", "")
    return sent_ids


def deliver_boss_batch(
    db: JobFlowDB, m0: M0Config, opportunity_ids: Optional[Iterable[str]] = None, *,
    mode_override: Optional[str] = None, confirmed: bool = False, runner=None, verify_batch=None,
) -> Dict[str, Any]:
    delivery = m0.workflow.delivery
    mode = mode_override or delivery.boss_mode
    if mode not in ("prefill_only", "auto_send"):
        raise ValueError("Invalid BOSS delivery mode")
    if mode == "auto_send" and not confirmed:
        manifest, _ = _boss_manifest(db, opportunity_ids)
        return {"status": "confirmation_required", "mode": mode, "manifest": manifest, "warning": BOSS_WARNING}
    if db.get_meta("demo_seed") == "1" and runner is None:
        raise ValueError("演示数据库不能执行真实 BOSS 投递")
    with delivery_checkpoint(db, "boss-send-checkpoint.json") as checkpoint:
        if checkpoint is None:
            return {"status": "already_running", "mode": mode, "results": [], "kept_pages": []}
        if checkpoint.exists():
            saved = _read_boss_checkpoint(checkpoint)
            batch_id = saved.get("batch_id")
            _record_boss_results(db, saved, batch_id=batch_id)
            checkpoint.unlink()
        # A previous process can disappear before the script writes its first checkpoint.
        with db.write_transaction() as con:
            for _, oid, _, intent in list(db._delivery_locks()):
                if intent.get("channel") == "boss" and intent["state"] == "sending":
                    _upsert(con, "meta", "key", {"key": f"delivery.inflight:{oid}",
                        "value": to_json({**intent, "state": "outcome_unknown"}), "updated_at": utc_now_iso()})
        return _deliver_boss(db, delivery, opportunity_ids, mode, checkpoint, runner, verify_batch)


def _boss_manifest(db, opportunity_ids):
    materials = {row["opportunity_id"]: row for row in approved_materials(db, "boss", opportunity_ids)}
    manifest = []
    for oid, row in materials.items():
        source = open_boss_source(db, oid) or {}
        manifest.append({
            "opportunity_id": oid, "source_url": source.get("source_url", ""),
            "company_name": row["company_name"], "job_title": row["job_title"],
            "raw_company": source.get("raw_company") or row["company_name"],
            "raw_title": source.get("raw_title") or row["job_title"], "greeting_text": row["greeting_text"],
        })
    return manifest, materials


def _reserve_boss_batch(db, manifest, limit, materials, safety, verify_batch=None):
    batch_id = uuid4().hex
    now = now_shanghai()
    day = now.date().isoformat()
    with db.write_transaction() as con:
        if verify_batch and not verify_batch():
            raise ValueError("待投递批次已更新，请重新运行 m4 plan")
        usage = safety.get_daily_usage("boss", day)
        sent_today = max(count_boss_sent_today(db), usage["sends"])
        remaining = max(0, limit - sent_today)
        selected = []
        held = []
        if safety.check_cooldown("boss"):
            return [], held, batch_id, day, sent_today, remaining
        for item in manifest:
            oid = item["opportunity_id"]
            live = db.get_opportunity(oid)
            approved = db.get_material(oid)
            if (not live or live["status"] == "applied" or not approved
                    or approved["review_status"] != "approved"
                    or any(materials[oid].get(key) != value for key, value in approved.items())):
                continue
            locks = list(db._delivery_locks(oid))
            if any(intent.get("channel") != "boss" or intent["state"] != "handoff" for _, _, _, intent in locks):
                held.append(oid)
            elif len(selected) < remaining:
                selected.append(item)
                lock = {"channel": "boss", "state": "sending", "batch_id": batch_id,
                        "quota_day": day, "started_at": utc_now_iso(now)}
                _upsert(con, "meta", "key", {"key": f"delivery.inflight:{oid}",
                                             "value": to_json(lock), "updated_at": utc_now_iso(now)})
        if selected:
            usage["sends"] = sent_today + len(selected)
            _upsert(con, "meta", "key", {"key": f"safety.usage:boss:{day}",
                                         "value": to_json(usage), "updated_at": utc_now_iso(now)})
    return selected, held, batch_id, day, sent_today, remaining


def _settle_boss_reservations(db, batch_id, day, results, safety, *, completed):
    by_id = {item["opportunity_id"]: item.get("item_status") for item in results}
    with db.write_transaction() as con:
        released = 0
        for key, oid, _, intent in list(db._delivery_locks()):
            if intent.get("batch_id") != batch_id or intent["state"] != "sending":
                continue
            status = by_id.get(oid)
            if completed and status != "outcome_unknown" and status not in ("sent", "verified_sent"):
                con.execute("DELETE FROM meta WHERE key=?", (key,))
                released += 1
            else:
                _upsert(con, "meta", "key", {"key": key,
                    "value": to_json({**intent, "state": "outcome_unknown"}), "updated_at": utc_now_iso()})
        if released:
            usage = safety.get_daily_usage("boss", day)
            usage["sends"] = max(0, usage["sends"] - released)
            _upsert(con, "meta", "key", {"key": f"safety.usage:boss:{day}",
                                         "value": to_json(usage), "updated_at": utc_now_iso()})


def _deliver_boss(db, delivery, opportunity_ids, mode, checkpoint, runner, verify_batch):
    manifest, materials = _boss_manifest(db, opportunity_ids)
    summary = {"mode": mode, "manifest": manifest, "warning": BOSS_WARNING}
    safety = SafetyGuard(db)
    if cooldown := safety.check_cooldown("boss"):
        return {**summary, "status": cooldown["reason"], "cooldown": cooldown,
                "results": [], "kept_pages": []}

    held = [item["opportunity_id"] for item in manifest if any(
        intent.get("channel") != "boss" or intent["state"] != "handoff"
        for _, _, _, intent in db._delivery_locks(item["opportunity_id"])
    )]
    if held:
        summary["reconciliation_required"] = held
    manifest = [item for item in manifest if item["opportunity_id"] not in held]

    sent_today = max(count_boss_sent_today(db), safety.get_daily_usage("boss")["sends"])
    limit = delivery.boss_daily_limit
    remaining = max(0, limit - sent_today)
    summary.update(sent_today=sent_today, remaining=remaining, daily_limit=limit)
    if (mode == "auto_send" and not remaining) or not manifest:
        status = "daily_limit_reached" if manifest else "outcome_unknown" if held else "no_items"
        return {**summary, "status": status, "results": [], "kept_pages": []}

    errors = [{"opportunity_id": item["opportunity_id"], "errors": issues}
              for item in manifest if (issues := validate_material_ready(db, materials[item["opportunity_id"]]))]
    if errors:
        return {**summary, "status": "preflight_failed", "results": errors, "kept_pages": []}

    now = now_shanghai()
    timeout = 600
    batch_id = day = None
    valid_until = None
    if mode == "auto_send":
        auth = safe_json_loads(db.get_meta("auth.platform:boss"), {})
        verified_at = parse_iso_ts(auth.get("last_checked_at")) if isinstance(auth, dict) else None
        if (not verified_at or not timedelta(0) <= now - verified_at <= timedelta(minutes=15)
                or auth.get("logged_in") is not True or auth.get("auto_greeting_disabled") is not True
                or auth.get("status") != "ready"):
            return {**summary, "status": "greeting_verification_required", "results": [], "kept_pages": []}
        valid_until = verified_at + timedelta(minutes=15)
    items = [{**item, "proof_path": str(make_proof_path(db, item["opportunity_id"], "boss_chat_sent", ".png"))}
             for item in manifest] if mode == "auto_send" else manifest
    if mode == "auto_send":
        items, newly_held, batch_id, day, sent_today, remaining = _reserve_boss_batch(
            db, items, limit, materials, safety, verify_batch,
        )
        summary.update(sent_today=sent_today, remaining=remaining)
        deferred = [item["opportunity_id"] for item in manifest if item["opportunity_id"] not in
                    ({entry["opportunity_id"] for entry in items} | set(newly_held))]
        if deferred:
            summary["deferred_ids"] = deferred
        if not items:
            cooldown = safety.check_cooldown("boss")
            status = cooldown["reason"] if cooldown else "outcome_unknown" if newly_held else (
                "daily_limit_reached" if not remaining else "replan_required")
            return {**summary, "status": status, "results": [], "kept_pages": []}
    cutoff = now + timedelta(seconds=timeout - 20)
    cutoff = min(cutoff, now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
    if valid_until:
        cutoff = min(cutoff, valid_until)
    config = {
        "task_name": f"jobflow-boss-send-{batch_id or uuid4().hex}", "mode": mode, "daily_limit": limit,
        "sent_today_count": sent_today, "delay_seconds": delivery.boss_delay_seconds,
        "dwell_seconds": [8, 15], "items": items, "_checkpoint_path": str(checkpoint),
        "deadline_ms": int(cutoff.timestamp() * 1000), "batch_id": batch_id,
        "auto_greeting_disabled": valid_until is not None,
        "greeting_valid_until_ms": int(valid_until.timestamp() * 1000) if valid_until else 0,
    }
    completed = False
    rows = []
    try:
        atomic_write_text(checkpoint, to_json({"results": [], "batch_id": batch_id}), mode=0o600)
        if runner is None:
            result = run_ego_script("boss_send", config, timeout=timeout, checkpoint_path=checkpoint)
        else:
            result = runner("boss_send", config)
        if result.get("status") in SafetyGuard.DEFAULT_COOLDOWN_MINUTES:
            summary["cooldown"] = safety.set_cooldown("boss", result["status"])
        submitted = {item["opportunity_id"]: materials[item["opportunity_id"]] for item in items}
        recovered = _read_boss_checkpoint(checkpoint)
        merged = {row["opportunity_id"]: row for row in recovered["results"]}
        merged.update({row["opportunity_id"]: row for row in result.get("results", [])})
        rows = [row for oid, row in merged.items() if oid in submitted]
        result = {**recovered, **result, "results": rows}
        if mode == "prefill_only":
            rows = [row for row in rows if row.get("item_status") not in ("sent", "verified_sent", "outcome_unknown")]
            result["results"] = rows
        _record_boss_results(db, result, submitted, batch_id=batch_id)
        completed = result.get("batch_completed") is True or (
            runner is not None and result.get("status") in ("success", "partial", "auth_expired", "paused_risk",
                                                            "daily_limit_reached")
        )
        checkpoint.unlink(missing_ok=True)
        return {**result, **summary}
    finally:
        if batch_id:
            _settle_boss_reservations(db, batch_id, day, rows, safety, completed=completed)
