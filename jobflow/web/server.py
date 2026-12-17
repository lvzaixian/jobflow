from __future__ import annotations

import gzip
import json
import logging
import os
import shutil
import signal
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import parse_qs, quote, unquote, urlsplit

from jobflow.auth import (
    get_auth_status, open_mail_auth_guide, save_and_verify_mail, verify_stored_mail_account,
)
from jobflow.db import RUN_SUMMARY_COLUMNS, JobFlowDB, is_sqlite_busy
from jobflow.jd_format import jd_summary_snippet, parse_jd_sections
from jobflow.m0 import M0Config, check_m0_changed, load_m0, m0_state
from jobflow.m3.materials import (
    CHANNEL_TYPES, DELIVERY_ROUTE_LABELS, SOURCE_PLATFORM_LABELS, best_open_source,
    infer_channel_type, infer_source_platform, open_boss_source, save_material_bundle, source_platform_for_channel,
    validate_material_ready, with_email_valid,
)
from jobflow.normalize import now_shanghai, utc_now_iso
from jobflow.paths import (
    M1_DIR, PROFILE_PATH, RESUME_CONTENT_PATH, RESUME_OUTPUT_DIR, RESUME_PHOTO_PATH,
    REPO_ROOT, default_m0_path, legacy_profile_path, parse_iso_ts, resolve_repo_path, safe_json_loads,
)
from jobflow.safety import SafetyGuard
from jobflow.web.profile_overview import (
    build_intent_overview, build_profile_overview, open_confined_file, open_master_resume_asset,
    resolve_master_resume_assets,
)


STATIC = Path(__file__).resolve().parent / "static"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/preview.js": ("preview.js", "text/javascript; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
OPPORTUNITY_STATUSES = ("candidate", "queued", "ignored", "expired")
REVIEW_STATUSES = ("draft", "approved")
EDITABLE_MATERIAL = {
    "email_to", "email_subject", "email_body", "attachment_name", "greeting_text",
    "portal_url", "portal_answers_json", "review_status", "notes",
}
MANUAL_CHANNELS = ("zhilian", "51job", "liepin", "shixiseng", "other", "manual", "wechat", "dm", "referral_code")
APPLIED_CHANNELS = (*CHANNEL_TYPES, *MANUAL_CHANNELS)
PROOF_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
PROOF_IMAGE_SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff", "image/webp": b"RIFF"}
OLDEST_DATE = datetime.min.replace(tzinfo=timezone.utc)
DEMO_RESUME_PREVIEW = b"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 210 297">
<rect width="210" height="297" fill="#fff"/>
<text x="24" y="37" font-family="sans-serif" font-size="14" fill="#18272a">Demo resume</text>
<path d="M24 62h162 M24 72h126 M24 82h148 M24 110h162 M24 120h138 M24 130h149
M24 158h162 M24 168h142 M24 178h117" stroke="#9eb3b6" stroke-width="3"/>
</svg>"""


WRITE_BUSY_MESSAGE = "后台正在更新数据，请几秒后再试。"
LIST_SOURCE_FIELDS = {
    "source_id", "opportunity_id", "channel", "channel_priority", "source_status",
    "source_url", "apply_method", "apply_target", "naming_rule", "team", "eligibility", "hr_active",
}
JD_SNIPPETS = OrderedDict()
JD_SNIPPETS_LOCK = threading.Lock()
JD_SNIPPETS_LIMIT = 2048


def request_log_path(path, parts):
    if path in STATIC_FILES or path == "/favicon.ico":
        return path
    if not parts:
        return "/<unknown>"
    section, *rest = parts
    if section in {"health", "summary", "profile", "intent", "opportunities", "materials",
                   "applications", "auth", "files", "meta"}:
        safe_segments = {
            "auth": {"status", "probe", "mail", "verify", "open-guide"},
            "files": {"proof", "resume"},
            "meta": {"dismiss-auto-hint"},
            "opportunities": {"bulk-status", "status", "star", "note"},
            "materials": {"bulk-approve", "approve"},
            "applications": {"mark-applied"},
        }
        if section in {"opportunities", "materials", "applications"} and rest:
            if len(rest) != 1 or rest[0] not in {"bulk-status", "bulk-approve"}:
                rest[0] = "<id>"
        if section == "files" and len(rest) > 1:
            rest[1:] = ["<id>", "<file>"][:len(rest) - 1]
        segments = [part if part in safe_segments.get(section, ()) or part in {"<id>", "<file>"}
                    else "<segment>" for part in rest[:3]]
        return "/api/" + "/".join([section, *segments])
    return "/api/<unknown>"


class _JobFlowHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler):
        super().__init__(address, handler)
        self.started_at = utc_now_iso()
        self.writes = threading.RLock()
        self.stopping = threading.Event()

    @contextmanager
    def write_scope(self):
        if not self.writes.acquire(timeout=1):
            raise sqlite3.OperationalError("database is busy")
        try:
            if self.stopping.is_set():
                raise APIError(503, "Workbench is shutting down")
            yield
        finally:
            self.writes.release()

    def server_close(self):
        self.stopping.set()
        # Finish any active write before closing. Daemon threads doing external I/O
        # stay outside the lock and cannot start a later transaction.
        with self.writes:
            super().server_close()


class APIError(Exception):
    def __init__(self, status, message, *, errors=None):
        super().__init__(message)
        self.status = status
        self.errors = errors


def require_choice(value, choices, field):
    if value not in choices:
        raise ValueError(f"Invalid {field}")
    return value


def require_type(value, expected, field):
    if not isinstance(value, expected):
        raise ValueError(f"Invalid {field}")
    return value


def enrich_opportunity(opp, sources, *, include_sections=False, list_mode=False, snippet=None):
    result = {**opp, "sources": [
        {**{key: value for key, value in source.items()
            if (key in LIST_SOURCE_FIELDS if list_mode else key != "raw_jd" or not include_sections)},
         "platform_label": SOURCE_PLATFORM_LABELS[source_platform_for_channel(source["channel"])]}
        for source in sources
    ]}
    if list_mode or include_sections:
        result.pop("raw_jd", None)
    if list_mode:
        result.pop("clean_full_jd", None)
    best = best_open_source(result)
    platform = infer_source_platform(result)
    route = infer_channel_type(result)
    result.update(
        best_source=best, channel_type=route, delivery_route=route,
        delivery_route_label=DELIVERY_ROUTE_LABELS.get(route, "人工投递"),
        source_platform=platform, source_platform_label=SOURCE_PLATFORM_LABELS[platform],
        jd_snippet=jd_summary_snippet(opp.get("clean_full_jd", "")) if snippet is None else snippet,
    )
    if include_sections:
        result["jd_sections"] = parse_jd_sections(opp["clean_full_jd"])
    return result


def opportunity_with_sources(db, opp, *, include_sections=False):
    return enrich_opportunity(opp, db.get_sources_for_opportunity(opp["opportunity_id"]),
                              include_sections=include_sections)


def list_jd_snippets(db, opportunities):
    snippets, missing = {}, []
    with JD_SNIPPETS_LOCK:
        for opp in opportunities:
            oid = opp["opportunity_id"]
            key = (oid, opp["jd_hash"])
            if opp["jd_hash"] and key in JD_SNIPPETS:
                snippets[oid] = JD_SNIPPETS[key]
                JD_SNIPPETS.move_to_end(key)
            else:
                missing.append(oid)

    for oid, (jd_hash, jd) in db.get_opportunity_jds(missing).items():
        snippet = snippets[oid] = jd_summary_snippet(jd)
        if not jd_hash:
            continue
        key = (oid, jd_hash)
        with JD_SNIPPETS_LOCK:
            JD_SNIPPETS[key] = snippet
            JD_SNIPPETS.move_to_end(key)
            if len(JD_SNIPPETS) > JD_SNIPPETS_LIMIT:
                JD_SNIPPETS.popitem(last=False)
    return snippets


def join_opportunities(db, rows):
    ids = list(dict.fromkeys(row["opportunity_id"] for row in rows))
    if not ids:
        return []
    selection = db.list_opportunities(
        only_admitted=False, opportunity_ids=ids, limit=len(ids), include_full_jd=False,
    )
    sources = db.get_sources_for_opportunities(ids, include_raw=False)
    snippets = list_jd_snippets(db, selection)
    opportunities = {
        opp["opportunity_id"]: enrich_opportunity(
            opp, sources[opp["opportunity_id"]], list_mode=True,
            snippet=snippets.get(opp["opportunity_id"], ""),
        )
        for opp in selection
    }
    return [
        {**row, "opportunity": opp, "sources": opp["sources"]}
        for row in rows if (opp := opportunities.get(row["opportunity_id"])) is not None
    ]


def get_application(db, opportunity_id):
    return db.get_application(opportunity_id)


def adoption_hint(summary, used_select_all):
    history = adoption_rows(summary["adoption_history"])[-5:]
    rates = [row["rate"] for row in history if isinstance(row.get("rate"), (int, float))]
    selected_all = used_select_all or any(row.get("used_select_all") is True for row in history)
    high_adoption = len(rates) >= 2 and all(rate >= 0.6 for rate in rates[-2:])
    show = (summary["workflow"]["m3_trigger"] == "manual_select"
            and not summary["auto_pipeline_hint_dismissed"] and (selected_all or high_adoption))
    reason = ("used_select_all" if selected_all else "high_adoption") if show else ""
    return {"show": show, "reason": reason, "recent_rates": rates}


def adoption_rows(raw):
    history = safe_json_loads(raw, [])
    return [row for row in history if isinstance(row, dict)] if isinstance(history, list) else []


def record_select_all(db):
    db.set_meta("auto_pipeline_hint_used_select_all", "1")
    history = adoption_rows(db.get_meta("adoption_history_json", "[]"))
    run_at = db.get_meta("last_full_run_at")
    if history and history[-1].get("run_at") == run_at:
        history[-1]["used_select_all"] = True
        db.set_meta("adoption_history_json", json.dumps(history[-5:]))


def file_version(path):
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _resolve_m0(m0_path, demo_mode):
    if demo_mode:
        return _cached_m0(None, True, ())
    path = Path(m0_path).expanduser() if m0_path is not None else default_m0_path()
    dependencies = [path.absolute()]
    if m0_path is None and not os.environ.get("JOBFLOW_M0"):
        dependencies.append(legacy_profile_path().absolute())
    versions = tuple((item, file_version(item)) for item in dependencies)
    return _cached_m0(m0_path, False, versions)


@lru_cache(maxsize=16)
def _cached_m0(m0_path, demo_mode, versions):
    if demo_mode:
        return M0Config(), "valid", ""
    selected = versions[0][0]
    if len(versions) > 1 and versions[0][1] is None and not selected.exists():
        selected = versions[1][0]
    state = m0_state(selected)
    if state == "valid":
        try:
            return load_m0(selected), state, ""
        except (OSError, ValueError):
            state = "corrupt"
    error = "求职意向配置无法读取，请让助手检查并修复配置文件。" if state == "corrupt" else ""
    return M0Config(), state, error


def profile_overview(demo_mode, **paths):
    if demo_mode:
        return _demo_profile_overview()
    # Live profile assets can change through user drops or a retargeted resume symlink.
    paths = {key: Path(path).absolute() for key, path in paths.items() if path is not None}
    return build_profile_overview(**paths)


@lru_cache(maxsize=1)
def _demo_profile_overview():
    return build_profile_overview(demo_mode=True)


def filter_funnel(db, track=None):
    rows = db._connection.execute("""
        SELECT admitted, CASE WHEN admitted=0 THEN filter_reason ELSE '' END, count(*)
        FROM opportunities WHERE status='candidate' AND (? IS NULL OR matched_track=?)
        GROUP BY 1, 2 ORDER BY 3 DESC, 2
    """, (track, track))
    reasons = []
    admitted_count = filtered_out_count = 0
    for admitted, reason, count in rows:
        if admitted:
            admitted_count += count
        else:
            filtered_out_count += count
            if len(reasons) < 5:
                reasons.append({"reason": reason or "未记录筛除原因", "count": count})
    return dict(admitted_count=admitted_count, filtered_out_count=filtered_out_count, top_reasons=reasons)


def delivery_locks(db):
    locks = db.list_delivery_locks() if hasattr(db, "list_delivery_locks") else []
    known = {(lock["opportunity_id"], lock["channel"]) for lock in locks}
    for row in db._connection.execute("""
        SELECT key, updated_at FROM meta WHERE value != ''
        AND (key GLOB 'portal.prefill_proof:*' OR key GLOB 'portal.prefill_page:*')
        ORDER BY key
    """):
        oid = row["key"].split(":", 1)[1]
        job = db.get_opportunity(oid)
        if job and job["status"] != "applied" and (oid, "portal") not in known:
            locks.append(dict(opportunity_id=oid, channel="portal", state="handoff", updated_at=row["updated_at"]))
            known.add((oid, "portal"))
    if locks:
        for lock in locks:
            job = db.get_opportunity(lock["opportunity_id"])
            if job:
                lock.update(company_name=job["company_name"], job_title=job["job_title"])
    return locks


def fallback_manual_record(db, oid, channel):
    with db.write_transaction():
        if any(db.get_meta(f"{key}:{oid}") for key in ("delivery.inflight", "boss.delivery_unknown")):
            raise ValueError("自动投递正在进行或结果待核对，请等待或运行 m4 reconcile")
        previous = get_application(db, oid)
        if previous and previous["applied_channel"] != channel:
            raise ValueError("登记渠道与现有投递记录不匹配")
        portal_key = f"portal.prefill_proof:{oid}"
        prefill = safe_json_loads(db.get_meta(portal_key), {}) if channel == "portal" else {}
        draft_key = f"delivery.draft:{oid}"
        draft = db.get_meta(draft_key)
        handoff = channel == "portal" and (prefill or db.get_meta(f"portal.prefill_page:{oid}"))
        if draft and channel != "email":
            raise ValueError("登记渠道与已保存草稿不匹配")
        if not (previous or handoff or draft or channel in MANUAL_CHANNELS):
            raise ValueError("当前渠道没有可登记的人工交接或草稿")
        material = db.get_material(oid) or {}
        if previous or material.get("channel_type") != channel:
            material = {}
        proofs = list(previous["proofs"]) if previous else []
        if isinstance(prefill, dict) and prefill.get("proof_id"):
            if not any(proof.get("proof_id") == prefill["proof_id"] for proof in proofs):
                proofs.append(prefill)
            db.set_meta(portal_key, "")
        if draft:
            db.set_meta(draft_key, "")
        return db.record_application(
            oid, applied_channel=channel, proofs=proofs,
            resume_snapshot_path=material.get("resume_pdf_path", ""),
            content_snapshot={key: material[key] for key in EDITABLE_MATERIAL | {"resume_png_path"}
                              if key in material} if material else None,
        )


def public_platform_health(db, latest):
    guard = SafetyGuard(db)
    day = now_shanghai().date().isoformat()
    return [
        {"platform": platform, "latest_run": latest[platform].copy() if platform in latest else None,
         "daily_usage": guard.get_daily_usage(platform, day), "cooldown": guard.check_cooldown(platform)}
        for platform in ("official", "boss", "xhs", "shixiseng")
    ]


def dashboard(db, m0_path, demo_mode, profile_paths=None, *, mail_env_path=None):
    m0, intent_state, m0_error = _resolve_m0(m0_path, demo_mode)
    m0_exists = intent_state == "valid"
    profile = profile_overview(demo_mode, **(profile_paths or {}))
    change = check_m0_changed(db, m0)
    result = db.dashboard_summary(change["current_hash"], asdict(m0.workflow), include_run_meta=False)
    latest = {channel: {key: run[key] for key in RUN_SUMMARY_COLUMNS if key in run}
              for channel, run in result["latest_runs_by_channel"].items()}
    result["latest_runs_by_channel"] = latest
    auth = get_auth_status(
        db, m0, mail_env_path=mail_env_path,
        profile_md_path=(profile_paths or {}).get("profile_path", PROFILE_PATH), demo_mode=demo_mode,
        latest_runs=latest,
    )
    mail = auth["mail"]
    auth_counts = auth.get("summary", auth)
    auth_summary = {
        **{key: auth_counts[key] for key in (
            "mail_configured", "ready_count", "total_count", "sensitive_profile_fields_count",
        )},
        "mail_ready": bool(mail["ready"]),
        "mail_address": mail["address"] or "",
        "mail_provider": mail["provider"] or "",
        "attention_count": auth["attention_count"],
        "boss_auto_greeting_disabled": auth["platforms"]["boss"]["auto_greeting_disabled"],
    }
    pending = db.pending_material_counts()
    result["counts"].update(materials_draft=pending["draft"], materials_approved=pending["approved"])
    counts = result["counts"]
    application_count = result["application_count"]
    project_count = len(profile["projects"])
    intent_alert = change["changed"] and m0_exists and not m0_error
    if intent_alert:
        intent_subtitle = "意向刚有调整"
    elif m0_exists:
        intent_subtitle = f"{len(m0.collect.cities)} 个目标城市" if m0.collect.cities else "已设定意向"
    elif m0_error:
        intent_subtitle = "配置需要修复"
    else:
        intent_subtitle = "等待设定"
    steps = [
        dict(id="profile", number=1, title="个人资料", ready=profile["ready"], count=project_count,
             has_resume=profile["assets"][2]["ready"],
             subtitle=f"已建档 · {project_count} 项经历" if profile["ready"] else "尚未建立资料库"),
        dict(id="intent", number=2, title="求职意向", exists=m0_exists, alert=intent_alert,
             count=len(m0.target_tracks), subtitle=intent_subtitle),
        dict(id="jobs", number=3, title="岗位", count=counts["candidate"], candidate_count=counts["candidate"],
             queued_count=counts["queued"], last_run_at=result["last_full_run_at"],
             subtitle=f"{counts['candidate']} 发现 · {counts['queued']} 想投"),
        dict(id="prepare", number=4, title="材料与审阅", count=pending["draft"] + pending["approved"],
             draft_count=pending["draft"], approved_count=pending["approved"],
             subtitle=f"{pending['draft']} 待审阅 · {pending['approved']} 已确认"),
        dict(id="deliver", number=5, title="投递与记录", count=application_count, ready_count=pending["approved"],
             subtitle=f"已投 {application_count} 个"),
    ]
    return {
        **result, "platform_health": public_platform_health(db, latest), "pipeline_steps": steps,
        "m0_changed": change["changed"] and m0_exists, "m0_error": m0_error,
        "filter_funnel": filter_funnel(db), "delivery_locks": delivery_locks(db),
        "company_active_counts": (db.company_active_application_counts()
                                  if hasattr(db, "company_active_application_counts") else {}),
        "ego_browser_installed": (auth.get("ego_browser") or {}).get("installed"),
        "demo_mode": demo_mode, "auth_summary": auth_summary,
        "auto_pipeline_hint": adoption_hint(result, db.get_meta("auto_pipeline_hint_used_select_all") == "1"),
        "track_options": [asdict(track) for track in m0.target_tracks],
    }


def auth_text(data, key, label, *, required=False):
    value = data.get(key, "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise APIError(400, f"请检查{label}的填写内容")
    return value.strip()


def auth_port(data, key, label, default):
    value = data.get(key, default)
    if type(value) is not int or not 1 <= value <= 65535:
        raise APIError(400, f"{label}必须是 1 至 65535 之间的整数")
    return value


def without_mail_secret(value, secret=""):
    if isinstance(value, dict):
        return {
            key: without_mail_secret(item, secret) for key, item in value.items()
            if key.casefold() != "auth_code"
        }
    if isinstance(value, list):
        return [without_mail_secret(item, secret) for item in value]
    if isinstance(value, str) and secret and secret in value:
        return value.replace(secret, "［已隐藏］")
    return value


def public_material(material):
    result = with_email_valid(material)
    result.pop("extra_attachments_json", None)
    result["extra_attachments"] = [
        {key: attachment[key] for key in ("kind", "name", "url", "size_bytes", "required_by_jd", "status")
         if key in attachment}
        for attachment in result["extra_attachments"] if isinstance(attachment, dict)
    ]
    return result


def proof_image_type(proof):
    if proof.get("kind") in ("email_receipt", "legacy_receipt"):
        return ""
    media_type = proof.get("media_type")
    if isinstance(media_type, str) and media_type:
        return media_type if media_type.startswith("image/") else ""
    # Earlier deliveries stored only the proof kind and relative screenshot path.
    relative = proof.get("relative_path")
    if proof.get("kind") in ("boss_chat", "portal_prefill", "portal_submitted") and isinstance(relative, str):
        return PROOF_IMAGE_TYPES.get(Path(relative).suffix.lower(), "")
    return ""


def resume_snapshot_reference(application, kind):
    snapshot = application["resume_snapshot_path"]
    if snapshot and Path(snapshot).suffix.lower() == f".{kind}":
        return snapshot
    return application["content_snapshot"].get(f"resume_{kind}_path", "")


def create_server(
    db_path: Path, m0_path: Optional[Path] = None, *, host: str = "127.0.0.1",
    port: int = 8787, demo_mode: bool = False, allowed_resume_dir: Optional[Path] = None,
    profile_paths: Optional[Dict[str, Path]] = None,
    mail_env_path: Optional[Path] = None,
) -> _JobFlowHTTPServer:
    if host != "127.0.0.1":
        raise ValueError("JobFlow must bind to 127.0.0.1")
    private_roots = (REPO_ROOT / ".local", REPO_ROOT / "resume")
    db_path = Path(db_path).expanduser().resolve()
    if demo_mode and any(db_path.is_relative_to(private) for private in private_roots):
        raise ValueError("Demo requires a database outside private project directories")
    profile_paths = {
        "profile_path": PROFILE_PATH, "m1_dir": M1_DIR, "resume_content_path": RESUME_CONTENT_PATH,
        "resume_photo_path": RESUME_PHOTO_PATH, **(profile_paths or {}),
    }
    resume_roots = [] if demo_mode else [RESUME_OUTPUT_DIR]
    if allowed_resume_dir is not None:
        allowed = Path(allowed_resume_dir).absolute()
        if not demo_mode or not any(
            allowed.is_relative_to(private) or private.is_relative_to(allowed)
            for private in private_roots
        ):
            resume_roots.append(allowed)
    probe_running = threading.Lock()
    with JobFlowDB(db_path):
        pass

    class WriteDB(JobFlowDB):
        # SQLite busy waits can overshoot their configured value under load.
        default_busy_timeout_ms = 500
        _active_write = None

        @contextmanager
        def write_transaction(self):
            if self._active_write is not None:
                # Material validation and the DB's normal update share one transaction.
                yield self._active_write
                return
            with server.write_scope(), super().write_transaction(
                max_attempts=3, busy_timeout_ms=self.default_busy_timeout_ms,
            ) as con:
                self._active_write = con
                try:
                    yield con
                finally:
                    self._active_write = None

    def auth_status(db=None, **checks):
        m0, _, _ = _resolve_m0(m0_path, demo_mode)
        return without_mail_secret(get_auth_status(
            db, m0, mail_env_path=mail_env_path, profile_md_path=profile_paths["profile_path"],
            demo_mode=demo_mode, **checks,
        ))

    def run_auth_probe(mail_configured):
        try:
            with WriteDB(db_path) as db:
                auth_status(db, check_mail_live=mail_configured, check_browser=True)
        except Exception:
            logging.getLogger(__name__).warning("Workbench authorization probe failed")
        finally:
            probe_running.release()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            # Query strings and opportunity IDs may contain private information.
            pass

        def headers_for(self, status, media_type, length, *, json_response=False, compressed=False, disposition=None):
            self.response_status = status
            self.response_length = length
            self.send_response(status)
            self.send_header("Content-Type", media_type)
            if disposition:
                self.send_header("Content-Disposition", disposition)
            if status != HTTPStatus.NO_CONTENT:
                self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self'; object-src 'none'; "
                             "base-uri 'none'; frame-ancestors 'self'; form-action 'none'")
            if json_response:
                self.send_header("Vary", "Accept-Encoding")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()

        def send_json(self, data, status=HTTPStatus.OK):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            compressed = len(body) > 2048 and self.accepts_gzip()
            if compressed:
                body = gzip.compress(body, compresslevel=3, mtime=0)
            self.headers_for(status, "application/json; charset=utf-8", len(body),
                             json_response=True, compressed=compressed)
            self.wfile.write(body)

        def accepts_gzip(self):
            for header in self.headers.get_all("Accept-Encoding", []):
                for item in header.split(","):
                    coding, *params = item.lower().split(";")
                    if coding.strip() != "gzip":
                        continue
                    for param in params:
                        name, _, value = param.partition("=")
                        if name.strip() == "q":
                            try:
                                return 0 < float(value) <= 1
                            except ValueError:
                                return False
                    return True
            return False

        def body(self):
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise ValueError("Invalid Content-Length") from None
            if not 0 <= length <= 2 * 1024 * 1024:
                raise APIError(413, "Request body is too large")
            if length == 0:
                return {}
            if self.headers.get_content_type() != "application/json":
                raise APIError(415, "Expected application/json")
            invalid = object()
            try:
                raw = self.rfile.read(length).decode("utf-8")
            except UnicodeError:
                raise ValueError("Invalid JSON request") from None
            data = safe_json_loads(raw, invalid)
            if data is invalid:
                raise ValueError("Invalid JSON request") from None
            return require_type(data, dict, "JSON object")

        @contextmanager
        def open_resume(self, relative, kind):
            if not isinstance(relative, str) or not relative or relative.startswith("demo://"):
                raise APIError(404, "Resume file not registered")
            path = resolve_repo_path(relative)
            root = next((root for root in resume_roots if path.is_relative_to(root)), None)
            if root is None or ".." in path.parts:
                raise APIError(404 if demo_mode and not resume_roots else 403, "Resume path is outside allowed directories")
            if path.suffix.lower() != f".{kind}":
                raise APIError(404, "Resume file not found")
            try:
                with open_confined_file(root, path.relative_to(root)) as opened:
                    yield opened
            except FileNotFoundError:
                raise APIError(404, "Resume file not found") from None
            except (BrokenPipeError, ConnectionResetError):
                raise
            except (OSError, ValueError):
                raise APIError(403, "Resume path is unavailable") from None

        def resume_file(self, db, oid, kind, view):
            if kind not in ("pdf", "png"):
                raise APIError(404, "Resume format not found")
            field = f"resume_{kind}_path"
            app = get_application(db, oid) if view != "material" else None
            relative = resume_snapshot_reference(app, kind) if app else ""
            if not relative and view != "application":
                relative = (db.get_material(oid) or {}).get(field, "")
            if demo_mode and kind == "png" and view == "application" and isinstance(relative, str) and relative.startswith("demo://"):
                db.close()
                self.headers_for(200, "image/svg+xml", len(DEMO_RESUME_PREVIEW))
                self.wfile.write(DEMO_RESUME_PREVIEW)
                return
            with self.open_resume(relative, kind) as (source, opened):
                db.close()
                self.headers_for(200, "application/pdf" if kind == "pdf" else "image/png", opened.st_size)
                shutil.copyfileobj(source, self.wfile)

        def master_resume_file(self, kind):
            if not demo_mode:
                pdf, png = resolve_master_resume_assets(
                    profile_paths["resume_content_path"], profile_paths["profile_path"],
                    profile_paths.get("master_pdf_path"),
                )
                asset = pdf if kind == "pdf" else png
                if asset:
                    try:
                        with open_master_resume_asset(asset.root, asset.relative, kind) as (source, opened):
                            media_type = "application/pdf" if kind == "pdf" else "image/png"
                            self.headers_for(200, media_type, opened.st_size,
                                             disposition="inline" if kind == "pdf" else None)
                            shutil.copyfileobj(source, self.wfile)
                            return
                    except OSError:
                        if self.response_status:
                            raise
            raise APIError(404, "Master resume file not found")

        def proof_file(self, db, oid, proof_id):
            app = get_application(db, oid)
            proof = next((item for item in (app or {}).get("proofs", [])
                          if isinstance(item, dict) and item.get("proof_id") == proof_id), {})
            relative = proof.get("relative_path")
            missing = APIError(404, "Proof image not found")
            if proof.get("demo") or not isinstance(relative, str):
                raise missing
            original = Path(relative)
            media_type = proof_image_type(proof)
            if not media_type or PROOF_IMAGE_TYPES.get(original.suffix.lower()) != media_type:
                raise missing
            try:
                with open_confined_file(db.db_path.parent / "proofs", original, private=True) as (source, opened):
                    header = source.read(12)
                    if (not header.startswith(PROOF_IMAGE_SIGNATURES[media_type])
                            or (media_type == "image/webp" and header[8:12] != b"WEBP")):
                        raise missing
                    source.seek(0)
                    db.close()
                    self.headers_for(200, media_type, opened.st_size)
                    shutil.copyfileobj(source, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                raise
            except (OSError, ValueError):
                raise missing from None

        def public_application(self, application, *, include_preview=False):
            oid = quote(application["opportunity_id"], safe="")
            proofs = []
            for proof in application.get("proofs", []):
                if not isinstance(proof, dict):
                    continue
                entry = {key: value for key, value in proof.items() if key != "relative_path"}
                proof_id = proof.get("proof_id")
                meta = entry.get("meta")
                if isinstance(meta, dict) and "sent_sync_error" in meta:
                    safe_codes = {"sent_folder_missing", "imap_append_failed", "imap_unavailable", "imap_auth_failed"}
                    code = meta["sent_sync_error"]
                    entry["meta"] = {**meta, "sent_sync_error": (
                        code if isinstance(code, str) and code in safe_codes else "imap_sync_failed" if code else ""
                    )}
                entry["image_url"] = ""
                if not demo_mode and not proof.get("demo") and proof_image_type(proof) and proof_id:
                    entry["image_url"] = f"/api/files/proof/{oid}/{quote(str(proof_id), safe='')}"
                proofs.append(entry)
            result = {key: value for key, value in application.items() if key != "proofs_json"}
            result["proofs"] = proofs
            if include_preview:
                content = dict(result["content_snapshot"])
                content.pop("resume_png_url", None)
                relative = resume_snapshot_reference(application, "png")
                if relative:
                    try:
                        if not (demo_mode and isinstance(relative, str) and relative.startswith("demo://")):
                            with self.open_resume(relative, "png"):
                                pass
                    except APIError:
                        pass
                    else:
                        content["resume_png_url"] = f"/api/files/resume/{oid}/png?view=application"
                result["content_snapshot"] = content
            return result

        def read_api(self, db, parts, query):
            def param(key):
                return query.get(key, [None])[0] or None

            if parts == ["summary"]:
                return dashboard(db, m0_path, demo_mode, profile_paths, mail_env_path=mail_env_path)
            if parts == ["auth", "status"]:
                return {**auth_status(db), "probing": probe_running.locked()}
            if parts == ["profile"]:
                return profile_overview(demo_mode, **profile_paths)
            if parts == ["intent"]:
                m0, state, error = _resolve_m0(m0_path, demo_mode)
                exists = state == "valid"
                result = build_intent_overview(
                    m0, exists=exists,
                    changed_since_search=exists and not demo_mode and not error and check_m0_changed(db, m0)["changed"],
                    platform_health=public_platform_health(db, db.latest_runs_by_channel(include_meta=False)),
                    demo_mode=demo_mode,
                )
                if error:
                    result["m0_error"] = error
                return result
            if parts == ["opportunities"]:
                options = param("status")
                statuses = options.split(",") if options else list(OPPORTUNITY_STATUSES)
                for status in statuses:
                    require_choice(status, (*OPPORTUNITY_STATUSES, "applied"), "status")
                include_all = param("include_all") in ("1", "true", "yes")
                selection = db.list_opportunities(
                    statuses=statuses, channel=param("channel"), city=param("city"),
                    track=param("track"), search=param("q"),
                    only_admitted=False, only_admitted_candidates=not include_all,
                    include_full_jd=False, limit=2**63 - 1,
                )
                sources = db.get_sources_for_opportunities(
                    [opp["opportunity_id"] for opp in selection], include_raw=False,
                )
                snippets = list_jd_snippets(db, selection)
                route = param("delivery_route")
                channel_type = param("channel_type")
                platform = param("source_platform")
                order = require_choice(param("sort") or "rank", ("rank", "newest", "first_seen"), "sort")
                rows = []
                for opp in selection:
                    oid = opp["opportunity_id"]
                    row = enrich_opportunity(opp, sources[oid], list_mode=True, snippet=snippets.get(oid, ""))
                    if ((not route or row["delivery_route"] == route)
                            and (not channel_type or row["channel_type"] == channel_type)
                            and (not platform or row["source_platform"] == platform)):
                        rows.append(row)
                if order == "newest":
                    rows.sort(key=lambda row: parse_iso_ts(row["earliest_pub_at"])
                              or parse_iso_ts(row["first_seen_at"]) or OLDEST_DATE, reverse=True)
                elif order == "first_seen":
                    rows.sort(key=lambda row: parse_iso_ts(row["first_seen_at"]) or OLDEST_DATE, reverse=True)
                if param("filter_funnel") == "1":
                    return {"opportunities": rows, "filter_funnel": filter_funnel(db, param("track"))}
                return rows
            if len(parts) == 2 and parts[0] == "opportunities":
                oid = parts[1]
                opp = db.get_opportunity(oid)
                if opp is None:
                    raise APIError(404, "Opportunity not found")
                material = db.get_material(oid)
                application = get_application(db, oid)
                return {**opportunity_with_sources(db, opp, include_sections=True),
                        "material": public_material(material) if material else None,
                        "application": self.public_application(application) if application else None}
            if parts == ["materials"]:
                review = param("review_status")
                if review is not None:
                    require_choice(review, REVIEW_STATUSES, "review_status")
                return join_opportunities(db, [public_material(row)
                                                for row in db.list_materials(review_status=review)])
            if len(parts) == 2 and parts[0] == "materials":
                material = db.get_material(parts[1])
                if material is None:
                    raise APIError(404, "Material not found")
                return public_material(material)
            if parts == ["applications"]:
                rows = join_opportunities(db, db.list_applications())
                if not rows:
                    return rows
                materials = {row["opportunity_id"]: public_material(row) for row in db.list_materials()}
                return [{**self.public_application(row, include_preview=True),
                         "material": materials.get(row["opportunity_id"])} for row in rows]
            raise APIError(404, "Endpoint not found")

        def write_auth(self, db, parts, data):
            if parts == ["auth", "probe"]:
                status = auth_status(db)
                if demo_mode:
                    return HTTPStatus.OK, {"started": False, "probing": False, "status": status}
                started = probe_running.acquire(blocking=False)
                if started:
                    try:
                        threading.Thread(target=run_auth_probe, args=(status["mail"]["configured"],),
                                         daemon=True).start()
                    except Exception:
                        probe_running.release()
                        raise
                return HTTPStatus.ACCEPTED, {"started": started, "probing": True, "status": status}
            if parts == ["auth", "mail", "verify"]:
                if demo_mode:
                    result = {"ok": True, "smtp_ok": True, "imap_ok": True,
                              "verified_at": utc_now_iso(), "error": ""}
                    status = auth_status()
                elif mail_env_path is None:
                    result = verify_stored_mail_account(db)
                    status = auth_status(db)
                else:
                    # The stored-account helper uses the default path. The live status
                    # helper also supports a workbench configured with another path.
                    status = auth_status(db, check_mail_live=True)
                    mail = status["mail"]
                    result = {"ok": mail["verified"] is True, "smtp_ok": mail["smtp_ok"] is True,
                              "imap_ok": mail["imap_ok"] is True, "verified_at": mail["verified_at"],
                              "error": mail["error"] or ("" if mail["verified"] else "无法读取或验证邮箱配置")}
                return HTTPStatus.OK, without_mail_secret({**result, "status": status})
            if parts == ["auth", "mail"]:
                if demo_mode:
                    raise APIError(400, "演示模式不支持写入真实邮箱凭据")
                provider = auth_text(data, "provider", "邮箱类型", required=True)
                address = auth_text(data, "address", "发件邮箱", required=True)
                auth_code = auth_text(data, "auth_code", "客户端授权码", required=True)
                from_name = auth_text(data, "from_name", "发件人姓名")
                smtp_host = auth_text(data, "smtp_host", "SMTP 服务器")
                smtp_port = auth_port(data, "smtp_port", "SMTP 端口", 465)
                imap_host = auth_text(data, "imap_host", "IMAP 服务器")
                imap_port = auth_port(data, "imap_port", "IMAP 端口", 993)
                try:
                    result = save_and_verify_mail(
                        db, provider=provider, address=address, auth_code=auth_code, from_name=from_name,
                        smtp_host=smtp_host, smtp_port=smtp_port, imap_host=imap_host, imap_port=imap_port,
                        test_connection=True, mail_env_path=mail_env_path,
                    )
                except ValueError:
                    raise APIError(400, "请检查邮箱类型、地址、授权码和服务器设置") from None
                except Exception as error:
                    if isinstance(error, sqlite3.OperationalError) and is_sqlite_busy(error):
                        raise
                    return HTTPStatus.OK, {"ok": False, "saved": False, "error": "暂时无法验证邮箱，请检查连接后重试"}
                if not result["ok"] and not result.get("error"):
                    result = {**result, "error": "邮箱连接未通过，请检查授权码和邮箱服务设置"}
                response_keys = (
                    "ok", "saved", "provider", "address", "from_name", "smtp_ok", "imap_ok",
                    "draft_folder", "sent_folder", "verified_at", "error",
                )
                safe_result = without_mail_secret({key: result[key] for key in response_keys if key in result}, auth_code)
                compact_code = "".join(auth_code.split())
                if compact_code != auth_code:
                    safe_result = without_mail_secret(safe_result, compact_code)
                return HTTPStatus.OK, safe_result
            if parts == ["auth", "mail", "open-guide"]:
                provider = auth_text(data, "provider", "邮箱类型", required=True)
                address = auth_text(data, "address", "发件邮箱")
                if demo_mode:
                    return HTTPStatus.OK, {
                        "status": "demo", "provider": provider, "url": "",
                        "steps": ["演示模式下不打开真实浏览器，正式使用时会直接打开对应网页邮箱引导获取授权码。"],
                        "error": "",
                    }
                return HTTPStatus.OK, without_mail_secret(open_mail_auth_guide(provider, address=address))
            raise APIError(404, "Endpoint not found")

        def approve_bulk(self, db, data):
            ids = None
            if "opportunity_ids" in data:
                ids = require_type(data["opportunity_ids"], list, "opportunity_ids")
                if not all(isinstance(oid, str) and oid for oid in ids):
                    raise ValueError("Invalid opportunity_ids")
                ids = set(ids)
            approved, skipped, ready = [], [], []
            for material in db.list_materials(review_status="draft"):
                oid = material["opportunity_id"]
                if ids is not None and oid not in ids:
                    continue
                errors = validate_material_ready(db, material, demo_mode=demo_mode)
                if errors:
                    skipped.append(self.skipped_material(db, oid, errors))
                else:
                    ready.append(material)
            if ready:
                with db.write_transaction():
                    for material in ready:
                        oid = material["opportunity_id"]
                        if not self.material_unchanged(db, material):
                            skipped.append(self.skipped_material(db, oid, ["材料或岗位来源已更新，请重新审阅"]))
                            continue
                        db.set_material_review_status(oid, "approved")
                        approved.append(oid)
            return {"approved": approved, "skipped": skipped}

        def skipped_material(self, db, oid, errors):
            opp = db.get_opportunity(oid) or {}
            return {"opportunity_id": oid, "company_name": opp.get("company_name", ""),
                    "job_title": opp.get("job_title", ""), "errors": errors}

        def require_ready(self, db, material):
            errors = validate_material_ready(db, material, demo_mode=demo_mode)
            if errors:
                raise APIError(400, "；".join(errors), errors=errors)

        def material_unchanged(self, db, material):
            oid = material["opportunity_id"]
            return db.get_material(oid) == material and (
                material["channel_type"] != "boss" or bool(open_boss_source(db, oid))
            )

        def write_material(self, db, oid, action, data):
            if self.command == "POST" and action == "approve":
                approved = require_type(data.get("approved", True), bool, "approved")
                patch = False
            elif self.command == "PATCH" and action is None:
                if data.keys() - EDITABLE_MATERIAL:
                    raise ValueError("Unknown or read-only material field")
                for key, value in data.items():
                    if key == "portal_answers_json":
                        value = safe_json_loads(value) if isinstance(value, str) else value
                        data[key] = require_type(value, dict, key)
                    elif key == "review_status":
                        require_choice(value, REVIEW_STATUSES, key)
                    else:
                        require_type(value, str, key)
                approved = data.get("review_status") == "approved"
                patch = True
            else:
                raise APIError(404, "Endpoint not found")

            current = db.get_material(oid)
            if current is None:
                raise APIError(404, "Material not found")
            if approved:
                self.require_ready(db, {**current, **data} if patch else current)
            with db.write_transaction():
                if approved and not self.material_unchanged(db, current):
                    raise APIError(409, "材料或岗位来源已更新，请重新审阅")
                if not approved and db.get_material(oid) is None:
                    raise APIError(404, "Material not found")
                if patch:
                    return public_material(save_material_bundle(db, oid, data))
                db.set_material_review_status(oid, "approved" if approved else "draft")
                return public_material(db.get_material(oid))

        def write_api(self, db, parts, data):
            method = self.command
            if method == "POST" and parts == ["materials", "bulk-approve"]:
                return self.approve_bulk(db, data)
            if method == "POST" and parts == ["meta", "dismiss-auto-hint"]:
                db.set_meta("auto_pipeline_hint_dismissed", "1")
                return {"dismissed": True}
            if method == "POST" and parts == ["opportunities", "bulk-status"]:
                ids = require_type(data.get("opportunity_ids"), list, "opportunity_ids")
                if not all(isinstance(oid, str) and oid for oid in ids):
                    raise ValueError("Invalid opportunity_ids")
                status = require_choice(data.get("status"), ("queued", "ignored", "candidate"), "status")
                select_all = require_type(data.get("used_select_all", False), bool, "used_select_all")
                with db.write_transaction():
                    eligible_ids = ids
                    if status == "queued":
                        rows = db.list_opportunities(opportunity_ids=ids, only_admitted=False,
                                                     include_full_jd=False, limit=len(ids))
                        excluded = {row["opportunity_id"] for row in rows
                                    if row["status"] == "candidate" and row["admitted"] == 0}
                        eligible_ids = [oid for oid in ids if oid not in excluded]
                    result = db.bulk_set_status(eligible_ids, status)
                    result["skipped"] += len(set(ids) - set(eligible_ids))
                    if select_all and result["updated"]:
                        record_select_all(db)
                return result
            if len(parts) not in (2, 3):
                raise APIError(404, "Endpoint not found")
            section, oid = parts[:2]
            action = parts[2] if len(parts) == 3 else None
            if section == "opportunities" and method == "POST":
                opp = db.get_opportunity(oid)
                if opp is None:
                    raise APIError(404, "Opportunity not found")
                if action == "status":
                    status = require_choice(data.get("status"), OPPORTUNITY_STATUSES, "status")
                    if opp["status"] == "applied" or (
                        not db.set_status(oid, status) and db.get_opportunity(oid)["status"] == "applied"
                    ):
                        raise APIError(409, "Applied opportunities cannot be downgraded")
                elif action == "star":
                    db.toggle_star(oid, require_type(data.get("starred"), bool, "starred"))
                elif action == "note":
                    db.set_user_note(oid, require_type(data.get("note"), str, "note"))
                else:
                    raise APIError(404, "Endpoint not found")
                return opportunity_with_sources(db, db.get_opportunity(oid))
            if section == "materials":
                return self.write_material(db, oid, action, data)
            if section == "applications":
                if method == "PATCH" and action is None:
                    stage = require_type(data.get("stage_note"), str, "stage_note")
                    if not db.update_application_stage(oid, stage):
                        raise APIError(404, "Application not found")
                    return self.public_application(get_application(db, oid))
                if method == "POST" and action == "mark-applied":
                    note = require_type(data.get("note", data.get("external_receipt", "")), str, "note")
                    stage = require_type(data.get("stage_note", ""), str, "stage_note")
                    with db.write_transaction():
                        opp = db.get_opportunity(oid)
                        if opp is None:
                            raise APIError(404, "Opportunity not found")
                        existing = get_application(db, oid)
                        material = db.get_material(oid) or {}
                        default_channel = ((existing or {}).get("applied_channel") or material.get("channel_type")
                                           or opportunity_with_sources(db, opp)["channel_type"] or "other")
                        channel = require_choice(data.get("applied_channel", default_channel),
                                                 APPLIED_CHANNELS, "applied_channel")
                        try:
                            if hasattr(db, "manual_record_application"):
                                saved = db.manual_record_application(oid, channel=channel, note=note, source="web")
                            else:
                                saved = fallback_manual_record(db, oid, channel)
                        except ValueError as error:
                            raise APIError(409, str(error)) from None
                        if stage and not existing:
                            db.update_application_stage(oid, stage)
                            saved = get_application(db, oid)
                    return self.public_application(saved)
            raise APIError(404, "Endpoint not found")

        def dispatch(self):
            started = time.perf_counter()
            log_path = "/<unknown>"
            self.response_status = 0
            self.response_length = 0
            try:
                origins = {f"http://{name}:{self.server.server_port}" for name in ("127.0.0.1", "localhost")}
                if len(self.headers.get_all("Host", [])) != 1 or f'http://{self.headers.get("Host")}' not in origins:
                    raise APIError(403, "Invalid local Host")
                if self.command != "GET":
                    supplied_origins = self.headers.get_all("Origin", [])
                    fetch_sites = self.headers.get_all("Sec-Fetch-Site", [])
                    if any(origin not in origins for origin in supplied_origins) or any(
                        value.strip().lower() == "cross-site" for value in fetch_sites
                    ):
                        raise APIError(403, "Cross-origin write rejected")
                target = urlsplit(self.path)
                log_path = request_log_path(target.path, [])
                if self.command == "GET" and target.path == "/favicon.ico":
                    return self.headers_for(HTTPStatus.NO_CONTENT, "image/x-icon", 0)
                if self.command == "GET" and target.path in STATIC_FILES:
                    filename, media_type = STATIC_FILES[target.path]
                    body = (STATIC / filename).read_bytes()
                    self.headers_for(200, media_type, len(body))
                    self.wfile.write(body)
                    return
                if not target.path.startswith("/api/"):
                    raise APIError(404, "Endpoint not found")
                parts = [unquote(part) for part in target.path[5:].split("/")]
                if any(part in ("", ".", "..") or "/" in part or "\\" in part or "\x00" in part
                       for part in parts):
                    raise APIError(404, "Invalid API path")
                log_path = request_log_path(target.path, parts)
                if parts[0] == "auth" or parts == ["materials", "bulk-approve"]:
                    origin = f'http://{self.headers["Host"]}'
                    supplied_origins = self.headers.get_all("Origin", [])
                    fetch_sites = self.headers.get_all("Sec-Fetch-Site", [])
                    if (supplied_origins and supplied_origins != [origin]) or any(
                        value.strip().lower() not in ("same-origin", "none") for value in fetch_sites
                    ):
                        message = ("请从本机工作台打开连接与授权" if parts[0] == "auth"
                                   else "Cross-origin write rejected")
                        raise APIError(403, message)
                status = HTTPStatus.OK
                query = parse_qs(target.query)
                if self.command == "GET":
                    if parts == ["profile", "master-resume.pdf"]:
                        return self.master_resume_file("pdf")
                    if parts == ["profile", "master-resume.png"]:
                        return self.master_resume_file("png")
                    if parts == ["health"]:
                        self.send_json({
                            "ok": True, "app": "jobflow", "pid": os.getpid(),
                            "port": self.server.server_address[1], "db_path": str(db_path),
                            "demo_mode": bool(demo_mode), "started_at": self.server.started_at,
                        })
                        return
                    if demo_mode and parts == ["auth", "status"]:
                        self.send_json(self.read_api(None, parts, query))
                        return
                    if len(parts) == 4 and parts[:2] == ["files", "proof"] and demo_mode:
                        raise APIError(404, "Proof image not found")
                    with JobFlowDB(db_path) as db:
                        if len(parts) == 4 and parts[:2] == ["files", "resume"]:
                            self.resume_file(db, parts[2], parts[3], query.get("view", [""])[0])
                            return
                        if len(parts) == 4 and parts[:2] == ["files", "proof"]:
                            self.proof_file(db, parts[2], parts[3])
                            return
                        response = self.read_api(db, parts, query)
                else:
                    data = self.body()
                    if self.command == "POST" and parts[0] == "auth":
                        if demo_mode or parts == ["auth", "mail", "open-guide"]:
                            status, response = self.write_auth(None, parts, data)
                        else:
                            with WriteDB(db_path) as db:
                                status, response = self.write_auth(db, parts, data)
                    elif parts[0] == "materials":
                        with WriteDB(db_path) as db:
                            response = self.write_api(db, parts, data)
                    else:
                        with self.server.write_scope(), WriteDB(db_path) as db:
                            response = self.write_api(db, parts, data)
                self.send_json(response, status)
            except APIError as error:
                response = {"error": str(error)}
                if error.errors is not None:
                    response["errors"] = error.errors
                self.send_json(response, error.status)
            except ValueError as error:
                self.send_json({"error": str(error)}, 400)
            except (BrokenPipeError, ConnectionResetError):
                return
            except FileNotFoundError:
                self.send_json({"error": "File not found"}, 404)
            except (sqlite3.Error, OSError) as error:
                if (self.command != "GET" and isinstance(error, sqlite3.OperationalError)
                        and is_sqlite_busy(error)):
                    self.send_json({"error": WRITE_BUSY_MESSAGE, "retryable": True}, 503)
                else:
                    self.send_json({"error": "Local data could not be accessed"}, 500)
            finally:
                elapsed = (time.perf_counter() - started) * 1000
                if elapsed >= 500 or self.response_status >= 500:
                    print(f"[jobflow.web] {self.command} {log_path} status={self.response_status} "
                          f"bytes={self.response_length} ms={elapsed:.1f}", file=sys.stderr)

        do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = dispatch

    server = _JobFlowHTTPServer((host, port), Handler)
    return server


def serve_kanban(
    db_path: Path, m0_path: Optional[Path] = None, *, host: str = "127.0.0.1",
    port: int = 8787, demo_mode: bool = False,
) -> None:
    server = create_server(db_path, m0_path, host=host, port=port, demo_mode=demo_mode)
    main_thread = threading.current_thread() is threading.main_thread()
    if main_thread:
        def terminate(signum, frame):
            if not server.stopping.is_set():
                server.stopping.set()
                threading.Thread(target=server.shutdown, daemon=True).start()

        previous_handler = signal.signal(signal.SIGTERM, terminate)
    try:
        print(f"JobFlow · http://127.0.0.1:{server.server_port}/", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        finally:
            if main_thread:
                signal.signal(signal.SIGTERM, previous_handler)
