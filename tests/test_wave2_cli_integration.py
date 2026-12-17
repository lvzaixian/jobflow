from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import time
from zipfile import ZipFile

from pypdf import PdfWriter
import pytest

from jobflow import auth, cli, lifecycle
from jobflow.db import JobFlowDB
from jobflow.delivery import email_delivery
from jobflow.m0 import M0Config, TargetTrack, save_m0
from jobflow.m3 import resume_bridge
from .test_wave1_m2_m4 import add


@pytest.fixture
def workspace(tmp_path, capsys):
    local = tmp_path / ".local"
    local.mkdir()
    db_path = local / "jobflow.db"
    m0_path = local / "m0-intent.yaml"
    save_m0(M0Config(), m0_path)

    def run(*argv):
        assert cli.main(["--db", str(db_path), "--m0", str(m0_path), *map(str, argv)]) == 0
        return capsys.readouterr().out

    return local, db_path, m0_path, run


def test_manual_ingest_attach_and_rebind(workspace, tmp_path, monkeypatch):
    _, db_path, _, run = workspace
    real_import = resume_bridge.import_resume_pdf
    monkeypatch.setattr(resume_bridge, "import_resume_pdf",
                        lambda *a, **kw: real_import(*a, output_dir=tmp_path / "outputs", **kw))
    pdf = tmp_path / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    with pdf.open("wb") as output:
        writer.write(output)
    flags = ("--company", "Example Lab", "--title", "Research Intern", "--email", "jobs@example.org")
    first = json.loads(run("m2", "add-job", *flags, "--jd", "Synthetic JD"))
    assert first["created"]
    oid = first["opportunity_id"]
    attached = json.loads(run("m3", "attach-resume", oid, "--pdf", pdf, "--check-ats"))
    assert attached["ats"]["status"] == "image_only" and attached["warning"]
    with JobFlowDB(db_path) as db:
        assert db.get_material(oid)["resume_pdf_path"] == attached["pdf_path"]
        db.upsert_material(oid, {"review_status": "approved"})
    rebuilt = json.loads(run("m3", "attach-resume", oid, "--pdf", pdf))
    assert rebuilt["material_revision"] != attached["material_revision"]
    assert Path(attached["pdf_path"]).is_file()
    with JobFlowDB(db_path) as db:
        assert db.get_material(oid)["review_status"] == "draft"


def test_pending_context_and_apply_eval_queues_only_safe_current_ids(workspace, tmp_path):
    _, db_path, m0_path, run = workspace
    config = M0Config(target_tracks=[TargetTrack("products", "产品", keywords=["产品"])])
    config.workflow.m3_trigger = "auto_pipeline"
    save_m0(config, m0_path)
    with JobFlowDB(db_path) as db:
        good, risk, applied, backlog = [add(db, str(index)) for index in range(4)]
        db.set_meta(lifecycle.ROUND_COHORT_KEY, json.dumps([good, risk, applied]))
        db.record_application(applied, applied_channel="boss")
    packet = json.loads(run("m2", "pending-eval"))
    for key, value in config.ai_prompt_slice().items():
        assert packet[key] == value
    results = [{"opportunity_id": oid, "ai_fit_level": 3, "matched_track": "products",
                "hard_conflict_flag": oid == risk} for oid in (good, risk, applied, backlog)]
    input_path = tmp_path / "evaluation.json"
    input_path.write_text(json.dumps({"m0_search_hash": packet["m0_search_hash"], "results": results}))
    result = json.loads(run("m2", "apply-eval", "--input", input_path))
    assert result["auto_queued_ids"] == [good]
    with JobFlowDB(db_path) as db:
        assert db.get_opportunity(applied)["status"] == "applied"
        assert db.get_opportunity(risk)["status"] == db.get_opportunity(backlog)["status"] == "candidate"


@pytest.mark.parametrize("change", ["pdf", "channel", "destination", "attachment"])
def test_confirmed_batch_rejects_drift(workspace, tmp_path, capsys, monkeypatch, change):
    _, db_path, _, run = workspace
    pdf = tmp_path / "sample.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    extra = tmp_path / "portfolio.pdf"
    extra.write_bytes(b"%PDF-1.4\n")
    oid = json.loads(run("m2", "add-job", "--company", "Example Lab", "--title", "Intern",
                         "--email", "jobs@example.org"))["opportunity_id"]
    with JobFlowDB(db_path) as db:
        db.upsert_material(oid, {"channel_type": "email", "review_status": "approved",
                                 "resume_pdf_path": str(pdf), "email_to": "jobs@example.org",
                                 "email_subject": "Resume", "email_body": "Synthetic body",
                                 "extra_attachments_json": [{"status": "attached", "path": str(extra),
                                                             "name": "Work samples"}]})
    plan = run("m4", "plan", "--channel", "email", "--mode", "auto_send")
    assert "auto_send" in plan and "Work samples.pdf (9 B)" in plan
    if change in ("pdf", "attachment"):
        (pdf if change == "pdf" else extra).write_bytes(b"%PDF-1.5\n")
    else:
        with JobFlowDB(db_path) as db:
            fields = {"channel_type": "boss"} if change == "channel" else {"email_to": "new@example.org"}
            db.upsert_material(oid, fields)

    def unexpected(*args, **kwargs):
        pytest.fail("Drift reached the mail transport")

    monkeypatch.setattr(email_delivery, "load_mail_account", unexpected)
    with pytest.raises(SystemExit, match="2"):
        run("m4", "apply", "--channel", "email", "--mode", "auto_send", "--confirm")
    assert "m4 plan" in capsys.readouterr().err


def test_custom_mail_preserves_password_and_sets_explicit_tls(workspace, monkeypatch):
    local, _, _, run = workspace
    password = '  group ed="secret"  '
    monkeypatch.delenv("JOBFLOW_MAIL_AUTH_CODE", raising=False)
    monkeypatch.setattr("sys.stdin", StringIO(password + "\n"))
    monkeypatch.setattr(auth, "MAIL_ENV_PATH", local / "mail.env")

    def verify(account, **kwargs):
        assert account.auth_code == password
        assert (account.smtp_host, account.smtp_port, account.smtp_security) == ("smtp.example.org", 2525, "starttls")
        assert (account.imap_host, account.imap_port) == ("imap.example.org", 1993)
        return {"ok": True, "error": "", "smtp_ok": True, "imap_ok": True}

    monkeypatch.setattr(auth, "verify_mail_account", verify)
    result = json.loads(run("auth", "mail", "--provider", "custom", "--address", "student@example.org",
                            "--smtp-host", "smtp.example.org", "--smtp-port", 2525, "--smtp-security", "starttls",
                            "--imap-host", "imap.example.org", "--imap-port", 1993, "--json"))
    assert result["saved"]
    saved = email_delivery.load_mail_account(local / "mail.env")
    assert saved.auth_code == password and saved.smtp_security == "starttls"


def test_backup_restore_and_reference_safe_prune(workspace, tmp_path):
    local, db_path, m0_path, run = workspace
    profile = local / "profile.md"
    profile.write_text("# Synthetic profile")
    (local / "m1" / "projects").mkdir(parents=True)
    (local / "m1" / "projects" / "sample.md").write_text("Synthetic project")
    for name in ("mail.env", "sensitive-profile.yaml"):
        (local / name).write_text("excluded")
    archive_note = local / "discovery" / "conversation.txt"
    archive_note.parent.mkdir()
    archive_note.write_text("untouched")
    poster = local / "xhs_posters"
    poster.mkdir()
    referenced, stale, recent = [poster / f"{name}.png" for name in ("proof", "stale", "recent")]
    for file in (referenced, stale, recent):
        file.write_bytes(b"synthetic")
    old = time.time() - 30 * 86400
    for file in (referenced, stale):
        os.utime(file, (old, old))
    archive = tmp_path / "backup.zip"
    with JobFlowDB(db_path) as db:
        oid = add(db, "backup")
        db.record_application(oid, applied_channel="boss", proofs=[
            {"proof_id": "reference", "kind": "boss_chat", "path": str(referenced)},
        ])
        run("data", "backup", "--output", archive)  # Keep the source WAL connection open.
        assert json.loads(run("data", "prune", "--older-than-days", 7, "--dry-run"))["candidates"] == [str(stale)]
        assert stale.is_file()
        db.set_meta(f"delivery.inflight:{oid}", json.dumps({"state": "sending", "channel": "boss"}))
        assert not json.loads(run("data", "prune", "--older-than-days", 7))["removed"]
        db.set_meta(f"delivery.inflight:{oid}", "")
        assert json.loads(run("data", "prune", "--older-than-days", 7))["removed"] == [str(stale)]
    assert referenced.is_file() and recent.is_file() and archive_note.read_text() == "untouched"
    if os.name == "posix":
        assert archive.stat().st_mode & 0o777 == 0o600
    restore = tmp_path / "restore"
    with ZipFile(archive) as bundle:
        assert set(n for n in bundle.namelist() if not n.endswith("/")) == {
            ".local/jobflow.db", ".local/m0-intent.yaml", ".local/profile.md", ".local/m1/projects/sample.md",
        }
        bundle.extractall(restore)
    assert (restore / ".local/m0-intent.yaml").read_bytes() == m0_path.read_bytes()
    with JobFlowDB(restore / ".local/jobflow.db") as restored:
        assert restored.get_application(oid)["proofs"][0]["path"] == str(referenced)
        assert restored._connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_cli_lock_listing_and_shared_reconciliation(workspace, capsys):
    _, db_path, _, run = workspace
    assert json.loads(run("m4", "list-locks", "--json")) == [] and not db_path.exists()
    with JobFlowDB(db_path) as db:
        oid = add(db, "lock")
        key = f"delivery.inflight:{oid}"
        intent = {"channel": "email", "state": "sending", "message_id": "<correlation@example.org>"}
        db.set_meta(key, json.dumps(intent))
        locks = run("m4", "list-locks", "--json")
        assert "correlation@example.org" not in locks
        assert json.loads(locks)[0]["message_id_present"]
        with pytest.raises(SystemExit, match="2"):
            run("m4", "reconcile", oid, "--sent")
        assert "自动投递正在进行" in capsys.readouterr().err
        db.set_meta(key, json.dumps({**intent, "state": "outcome_unknown"}))
        app = json.loads(run("m4", "reconcile", oid, "--sent", "--note", "Synthetic confirmation"))
        assert app["proofs"][0]["meta"]["message_id"] == intent["message_id"]
        assert not db.get_meta(key)


def test_plan_cap_and_manual_only_legacy_material(workspace):
    _, db_path, m0_path, run = workspace
    cfg = M0Config()
    cfg.workflow.delivery.company_active_application_cap = 2
    oid = json.loads(run("m2", "add-job", "--company", "Acme", "--title", "Manual-only",
                         "--channel", "xhs"))["opportunity_id"]
    with JobFlowDB(db_path) as db:
        applied, planned = [add(db, label) for label in ("applied", "planned")]
        db.record_application(applied, applied_channel="email")
        db.upsert_material(planned, {"channel_type": "boss", "review_status": "approved",
                                     "greeting_text": "Synthetic greeting"})
        db.upsert_material(oid, {"channel_type": "email", "review_status": "approved",
                                 "email_to": "jobs@example.org"})
    save_m0(cfg, m0_path)
    plan = run("m4", "plan")
    assert "已投在途 1 · 本批 1" in plan and "超过配置上限" not in plan
    assert oid in plan and "仅人工处理" in plan and "prefill_only" in plan
    cfg.workflow.delivery.company_active_application_cap = 1
    save_m0(cfg, m0_path)
    assert "超过配置上限 1" in run("m4", "plan")
    with JobFlowDB(db_path) as db:
        assert not db.get_meta("delivery.plan:email")


def test_mark_applied_promotes_portal_prefill_proof_once(workspace):
    _, db_path, _, run = workspace
    with JobFlowDB(db_path) as db:
        oid = add(db, "portal", channel="official")
        key = f"portal.prefill_proof:{oid}"
        db.set_meta(key, json.dumps({"proof_id": "prefill", "kind": "portal_prefill", "channel": "portal"}))
        first = json.loads(run("m4", "mark-applied", oid, "--channel", "portal"))
        second = json.loads(run("m4", "mark-applied", oid, "--channel", "portal"))
        assert first["proofs"] == second["proofs"]
        assert [proof["proof_id"] for proof in second["proofs"]].count("prefill") == 1
        assert not db.get_meta(key)
