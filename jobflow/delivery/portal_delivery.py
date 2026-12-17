from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
import re
from uuid import uuid4
from urllib.parse import urlsplit
from tempfile import TemporaryDirectory
from typing import Any, Dict, Iterable, Optional

from ..db import JobFlowDB, _upsert, safe_ats_summary
from ..normalize import utc_now_iso
from ..ego_runner import run_ego_script
from ..m0 import M0Config
from ..m3.materials import load_m1_profile_fields, load_m1_rich_profile, validate_material_ready
from ..m3.resume_bridge import create_named_pdf_copy
from ..paths import resolve_repo_path, safe_json_loads
from ..safety import SafetyGuard
from ..sensitive import load_sensitive_profile, resolve_sensitive_placeholders
from .boss_delivery import approved_materials, delivery_checkpoint, image_proof, make_proof_path


def _object(value):
    return value if isinstance(value, dict) else {}


def _portal_answers(row):
    answers = _object(row.get("portal_answers"))
    nested = _object(answers.get("portal_answers", answers.get("field_answers")))
    flat = {**nested, **{key: value for key, value in answers.items()
                         if key not in ("portal_answers", "field_answers", "open_answers")}}
    open_answers = answers.get("open_answers")
    questions = dict(_object(open_answers))
    if isinstance(open_answers, list):
        questions.update((entry["question"], entry["answer"]) for entry in open_answers
                         if isinstance(entry, dict) and isinstance(entry.get("question"), str)
                         and "answer" in entry)
    fields = _object(row.get("portal_schema")).get("open_questions")
    for field in fields if isinstance(fields, list) else ():
        if not isinstance(field, dict) or not isinstance(question := field.get("question"), str):
            continue
        for key in (field.get("id"), question):
            if isinstance(key, str) and key in flat:
                questions[question] = flat.pop(key)
    return flat, [{"question": name, "answer": answer} for name, answer in questions.items()]


def _remember_portal_pages(db, rows, expected=None):
    for row in rows:
        if not isinstance(row, dict) or not isinstance(oid := row.get("opportunity_id"), str):
            continue
        if expected is not None and oid not in expected:
            continue
        if not db.get_opportunity(oid):
            continue
        proof_path = row.get("proof_path")
        proof = None
        if row.get("proof_saved") is True and isinstance(proof_path, str) and (
            expected is None or Path(proof_path) == expected[oid]
        ):
            proof = image_proof(db, oid, proof_path, channel="portal", kind="portal_prefill", label="官网网申填表留档")
        values = {}
        page = row.get("page_label")
        if (row.get("uploaded_resume") or row.get("item_status") == "needs_manual_review") and isinstance(page, str) and page:
            values[f"portal.prefill_page:{oid}"] = page
            space = row.get("space_name")
            if isinstance(space, str) and re.fullmatch(r"jobflow-portal-fill-[a-f0-9]{32}", space):
                values[f"portal.prefill_space:{oid}"] = space
            values[f"portal.prefill_readback:{oid}"] = json.dumps(safe_ats_summary(row))
        if proof:
            proof["meta"] = safe_ats_summary(row)
            values[f"portal.prefill_proof:{oid}"] = json.dumps(proof, ensure_ascii=False)
        if values:
            with db.write_transaction() as con:
                for key, value in values.items():
                    _upsert(con, "meta", "key", {"key": key, "value": value, "updated_at": utc_now_iso()})


def _checkpoint_rows(path):
    if not path.exists():
        return []
    saved = _object(safe_json_loads(path.read_text(encoding="utf-8")))
    rows = saved.get("results")
    return rows if isinstance(rows, list) else []


def _run_portal_script(config, checkpoint, timeout):
    # The shared runner writes its JSON with the process's default file mode.
    previous_umask = os.umask(0o077) if os.name == "posix" else None
    try:
        return run_ego_script("portal_fill", config, timeout=timeout, checkpoint_path=checkpoint)
    finally:
        if previous_umask is not None:
            os.umask(previous_umask)


def fill_portal_batch(
    db: JobFlowDB, m0: M0Config, opportunity_ids: Optional[Iterable[str]] = None, *,
    profile_md_path: Optional[Path] = None, runner=None, verify_batch=None,
) -> Dict[str, Any]:
    base = {"mode": "fill_and_pause", "kept_pages": [], "results": []}
    is_demo = db.get_meta("demo_seed") == "1"
    if is_demo and runner is None:
        raise ValueError("演示数据库不能执行真实网申")
    materials = [
        row for row in approved_materials(db, "portal", opportunity_ids)
        if not any(intent["state"] in ("sending", "outcome_unknown")
                   for _, _, _, intent in db._delivery_locks(row["opportunity_id"]))
    ]
    if not materials:
        return {**base, "status": "no_items"}
    safety = SafetyGuard(db)
    if cooldown := safety.check_cooldown("portal_ego"):
        return {**base, "status": cooldown["reason"], "cooldown": cooldown}
    errors = [{"opportunity_id": row["opportunity_id"], "errors": issues}
              for row in materials if (issues := validate_material_ready(db, row))]
    if errors:
        return {**base, "status": "preflight_failed", "results": errors}

    with delivery_checkpoint(db, "portal-fill-checkpoint.json") as checkpoint:
        if checkpoint is None:
            return {**base, "status": "already_running"}
        _remember_portal_pages(db, _checkpoint_rows(checkpoint))
        checkpoint.unlink(missing_ok=True)
        profile = resolve_repo_path(profile_md_path) if profile_md_path is not None else None
        fields = load_m1_profile_fields(profile) if profile or not is_demo else {}
        rich_profile = {} if is_demo else load_m1_rich_profile(profile)
        sensitive = {} if is_demo else load_sensitive_profile()
        defaults = _object(sensitive.get("portal_defaults"))
        portal_defaults = {key: defaults[key] for key in (
            "auto_accept_privacy_policy", "source_survey_preference",
        ) if key in defaults}
        with TemporaryDirectory(prefix="jobflow-portal-") as temporary:
            items, proof_paths = [], {}
            for index, row in enumerate(materials):
                oid = row["opportunity_id"]
                source = resolve_repo_path(row["resume_pdf_path"])
                resume = create_named_pdf_copy(
                    source, row["attachment_name"] or source.name, Path(temporary) / str(index),
                )
                flat, open_answers = _portal_answers(row)
                proof_path = make_proof_path(db, oid, "portal_prefill", ".jpg")
                proof_paths[oid] = proof_path
                form = resolve_sensitive_placeholders(
                    {"profile_fields": fields, "portal_answers": flat, "open_answers": open_answers}, sensitive,
                )
                target = urlsplit(row["portal_url"])
                phone = _object(sensitive.get("contact")).get("phone") or fields.get("phone")
                login = {}
                if target.scheme == "https" and target.hostname and target.username is None and isinstance(phone, str):
                    login = {"phone": phone, "phone_login_origin": f"https://{target.hostname}" +
                             (f":{target.port}" if target.port and target.port != 443 else "")}
                items.append({
                    "opportunity_id": oid, "portal_url": row["portal_url"],
                    "company_name": row["company_name"], "job_title": row["job_title"],
                    "resume_pdf_path": str(resume), **form,
                    "portal_defaults": portal_defaults, "rich_profile": rich_profile,
                    "proof_path": str(proof_path), **login,
                })
            config = {
                "task_name": f"jobflow-portal-fill-{uuid4().hex}", "mode": "fill_and_pause", "items": items,
                "_checkpoint_path": str(checkpoint), "portal_defaults": portal_defaults,
                "capture_prefill_proof": True, "rich_profile": rich_profile,
                "runtime_secret_values": [item["phone"] for item in items if "phone" in item], **portal_defaults,
            }
            if verify_batch and not verify_batch():
                raise ValueError("待投递批次已更新，请重新运行 m4 plan")
            if runner is None:
                result = _run_portal_script(config, checkpoint, timeout=120 * len(items))
            else:
                result = runner("portal_fill", config)
        _remember_portal_pages(db, _checkpoint_rows(checkpoint), proof_paths)
        _remember_portal_pages(db, result.get("results", []), proof_paths)
        result["results"] = [{**row, **safe_ats_summary(row)}
                             for row in result.get("results", []) if isinstance(row, dict)]
        if result.get("status") in SafetyGuard.DEFAULT_COOLDOWN_MINUTES:
            result["cooldown"] = safety.set_cooldown("portal_ego", result["status"])
        checkpoint.unlink(missing_ok=True)
    if result.get("error"):
        result["error"] = "官网预填未完成，请检查保留页面或重试"
    return {**base, **result, "mode": "fill_and_pause",
            "instruction": "请检查保留页面的简历和必填项，再手动提交。"}


def capture_portal_page(db, oid):
    """Capture only the existing portal tab associated with this opportunity."""
    label = db.get_meta(f"portal.prefill_page:{oid}")
    if not label:
        return None
    path = make_proof_path(db, oid, "portal_submitted", ".png")
    space_name = db.get_meta(f"portal.prefill_space:{oid}")
    if not re.fullmatch(r"jobflow-portal-fill-[a-f0-9]{32}", space_name):
        space_name = "jobflow-portal-fill"
    script = f"""
const [label, filename, name] = {json.dumps([label, str(path), space_name])};
const space = (await listTaskSpaces()).find((entry) => entry.name === name);
if (space && space.ownership !== "agentDelegatedToUser") {{
  const task = space.ownership === "user" ? await claimTaskSpace(name) : await useTaskSpace(name);
  try {{
    if ((await task.tabs()).some((tab) => tab.label === label)) {{
      await task.page(label).screenshot({{ path: filename }});
    }}
  }} finally {{
    await task.finish({{ keep: (await task.tabs()).map((tab) => tab.label) }});
  }}
}}
"""
    try:
        subprocess.run(["ego-browser", "nodejs"], input=script, text=True, timeout=25,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return image_proof(db, oid, path, channel="portal", kind="portal_submitted", label="官网提交后截图")
    except (OSError, subprocess.SubprocessError):
        return None
