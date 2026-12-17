from __future__ import annotations

from datetime import datetime, timezone, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from jobflow import cli
from jobflow.db import JobFlowDB
from jobflow.delivery import boss_delivery, email_delivery
from jobflow.delivery.portal_delivery import fill_portal_batch
from jobflow.demo import seed_demo_db
from jobflow.m0 import M0Config, save_m0
from jobflow.normalize import utc_now_iso


@pytest.fixture
def demo_path(tmp_path):
    path = tmp_path / "demo.db"
    seed_demo_db(path)
    return path


@pytest.fixture
def db(demo_path):
    with JobFlowDB(demo_path) as connection:
        yield connection


def unexpected(*args, **kwargs):
    pytest.fail("Unexpected external call")


def cli_call(db_path, m0_path, *args):
    return cli.main(["--db", str(db_path), "--m0", str(m0_path), *args])


def test_boss_auto_send_requires_confirmation(db):
    m0 = M0Config()
    m0.workflow.delivery.boss_mode = "auto_send"
    result = boss_delivery.deliver_boss_batch(db, m0, runner=unexpected)
    assert result["status"] == "confirmation_required"
    assert result["mode"] == "auto_send"
    assert "请先关闭 BOSS 默认自动打招呼语" in result["warning"]
    assert [item["opportunity_id"] for item in result["manifest"]] == ["demo-09"]
    assert result["manifest"][0]["greeting_text"] == db.get_material("demo-09")["greeting_text"]
    assert db.get_opportunity("demo-09")["status"] == "queued"


def test_boss_shanghai_date_and_daily_limit(db, monkeypatch):
    local_time = datetime(2026, 12, 15, 1, tzinfo=timezone(timedelta(hours=8)))
    monkeypatch.setattr(boss_delivery, "now_shanghai", lambda: local_time)
    db.record_application("demo-07", applied_channel="boss")
    db.record_application("demo-13", applied_channel="boss")
    with db.write_transaction() as con:
        con.executemany("UPDATE applications SET applied_at=? WHERE opportunity_id=?", (
            ("2026-12-15T00:01:00+08:00", "demo-07"),
            ("2026-12-14T23:59:00+08:00", "demo-13"),
            ("2026-12-15T00:02:00+08:00", "demo-11"),
        ))
    assert boss_delivery.count_boss_sent_today(db) == 1
    m0 = M0Config()
    m0.workflow.delivery.boss_daily_limit = 1
    result = boss_delivery.deliver_boss_batch(db, m0, mode_override="auto_send", confirmed=True, runner=unexpected)
    assert result["status"] == "daily_limit_reached"
    assert result["remaining"] == 0


def test_boss_prefill_leaves_opportunity_queued(db):
    def runner(name, config):
        assert name == "boss_send"
        assert config["mode"] == "prefill_only"
        assert config["daily_limit"] == 20
        assert config["sent_today_count"] == 0
        assert config["delay_seconds"] == [45, 120]
        assert config["dwell_seconds"] == [8, 15]
        assert len(config["items"]) == 1
        assert config["items"][0]["source_url"].startswith("https://boss.")
        return {"status": "success", "kept_pages": ["p1"], "results": [
            {"opportunity_id": "demo-09", "item_status": "prefilled"},
        ]}

    result = boss_delivery.deliver_boss_batch(db, M0Config(), ["demo-09"], runner=runner)
    assert result["kept_pages"] == ["p1"]
    assert db.get_opportunity("demo-09")["status"] == "queued"
    assert len(db.list_applications()) == 2


def test_boss_records_sent_and_already_contacted(db):
    db.set_meta("auth.platform:boss", json.dumps({
        "logged_in": True, "auto_greeting_disabled": True, "status": "ready", "last_checked_at": utc_now_iso(),
    }))
    db.upsert_material("demo-07", {"channel_type": "boss", "review_status": "approved",
                                 "greeting_text": "您好，我想了解商业分析岗位。", "resume_pdf_path": "demo://analysis.pdf"})
    db.upsert_material("demo-01", {"channel_type": "boss", "review_status": "draft"})
    db.upsert_material("demo-11", {"channel_type": "boss", "review_status": "approved"})

    def runner(name, config):
        assert config["mode"] == "auto_send"
        assert {row["opportunity_id"] for row in config["items"]} == {"demo-07", "demo-09"}
        return {"status": "success", "results": [
            {"opportunity_id": "demo-09", "item_status": "sent"},
            {"opportunity_id": "demo-07", "item_status": "already_contacted"},
            {"opportunity_id": "demo-01", "item_status": "sent"},
        ]}

    boss_delivery.deliver_boss_batch(db, M0Config(), mode_override="auto_send", confirmed=True, runner=runner)
    applications = {row["opportunity_id"]: row for row in db.list_applications()}
    for oid, status in (("demo-07", "already_contacted"), ("demo-09", "sent")):
        row = applications[oid]
        material = db.get_material(oid)
        assert row["applied_channel"] == "boss"
        assert row["external_receipt"] == status
        assert row["resume_snapshot_path"] == material["resume_pdf_path"]
        assert row["content_snapshot"] == {"greeting_text": material["greeting_text"]}
        assert db.get_opportunity(oid)["status"] == "applied"
        assert not db.set_status(oid, "queued")
    assert "demo-01" not in applications
    assert boss_delivery.deliver_boss_batch(db, M0Config(), runner=unexpected)["status"] == "no_items"


@pytest.mark.parametrize("with_profile", [True, False])
def test_portal_fill_payload_and_manual_submit(db, tmp_path, with_profile):
    profile = tmp_path / "profile.md"
    if with_profile:
        profile.write_text("- **姓名**：林小岚\n- email: demo@jobflow.example\n", encoding="utf-8")
    resume = tmp_path / "demo.pdf"
    resume.write_bytes(b"%PDF-1.4\n")
    db.upsert_material("demo-10", {"review_status": "approved", "resume_pdf_path": str(resume)})
    db.upsert_material("demo-12", {"channel_type": "portal", "review_status": "approved"})
    attachment_name = db.get_material("demo-10")["attachment_name"]

    def runner(name, config):
        assert name == "portal_fill"
        assert config["mode"] == "fill_and_pause"
        item, = config["items"]
        assert item["opportunity_id"] == "demo-10"
        upload = Path(item["resume_pdf_path"])
        assert upload.name == attachment_name and upload != resume.resolve()
        assert upload.read_bytes() == resume.read_bytes()
        assert item["portal_url"].endswith("/apply/data-intern")
        assert item["profile_fields"] == ({"name": "林小岚", "email": "demo@jobflow.example"} if with_profile else {})
        assert item["portal_answers"]["availability"] == "4 天"
        assert "start_date" not in item["portal_answers"]
        assert item["open_answers"][0]["question"] == "你如何验证告警指标？"
        return {"status": "success", "kept_pages": ["p1"], "results": [{
            "opportunity_id": "demo-10", "uploaded_resume": True, "filled_fields": ["每周到岗"],
            "unfilled_required": ["最早到岗日期"],
        }]}

    result = fill_portal_batch(db, M0Config(), profile_md_path=profile, runner=runner)
    assert result["kept_pages"] == ["p1"]
    assert result["mode"] == "fill_and_pause"
    assert result["results"][0]["uploaded_resume"]
    assert result["results"][0]["filled_fields"] == ["每周到岗"]
    assert result["results"][0]["unfilled_required"] == ["最早到岗日期"]
    assert db.get_opportunity("demo-10")["status"] == "queued"
    assert len(db.list_applications()) == 2


def test_m4_plan_flags_invalid_email(db, demo_path, tmp_path, capsys):
    db.upsert_material("demo-08", {"email_to": "invalid-email"})
    db.set_material_review_status("demo-10", "approved")
    assert cli_call(demo_path, tmp_path / "m0.yaml", "m4", "plan") == 0
    output = capsys.readouterr().out
    assert "Stage 2" in output and "| Channel | Opportunity | Company |" in output
    assert "| email | demo-08 |" in output and "invalid-email" in output and "No (invalid email)" in output
    assert "| boss | demo-09 |" in output
    assert "| portal | demo-10 |" in output
    cli_call(demo_path, tmp_path / "m0.yaml", "m4", "plan", "--channel", "email")
    assert "demo-09" not in capsys.readouterr().out


def test_cli_email_auto_send_gate_and_snapshot(db, demo_path, tmp_path, capsys, monkeypatch):
    # Use synthetic rows in a regular test database for the mocked transport.
    with db.write_transaction() as con:
        con.execute("DELETE FROM meta WHERE key='demo_seed'")
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    db.upsert_material("demo-08", {"resume_pdf_path": str(pdf), "extra_attachments_json": []})
    m0 = M0Config()
    m0.workflow.delivery.email_mode = "auto_send"
    config = tmp_path / "m0.yaml"
    save_m0(m0, config)
    monkeypatch.setattr(email_delivery, "load_mail_account", unexpected)
    monkeypatch.setattr(email_delivery, "send_email_smtp", unexpected)
    command = ("m4", "apply-email", "--ids", "demo-08")
    assert cli_call(demo_path, config, *command) == 0
    assert "confirmation_required" in capsys.readouterr().out
    assert db.get_opportunity("demo-08")["status"] == "queued"

    account = email_delivery.MailAccountConfig("163", "demo@163.com", "fictional")
    monkeypatch.setattr(email_delivery, "load_mail_account", lambda path: account)

    def send(given_account, message):
        assert given_account is account
        assert str(message["To"]) == "careers@chestnut-post.example"
        attachment, = message.iter_attachments()
        assert attachment.get_payload(decode=True) == pdf.read_bytes()
        return {"status": "sent", "transport": "smtp", "sent_folder_synced": True}

    monkeypatch.setattr(email_delivery, "send_email_smtp", send)
    cli_call(demo_path, config, "m4", "plan", "--channel", "email", "--ids", "demo-08")
    assert cli_call(demo_path, config, *command, "--confirm") == 0
    assert db.get_opportunity("demo-08")["status"] == "applied"
    stored = next(row for row in db.list_applications() if row["opportunity_id"] == "demo-08")
    assert stored["resume_snapshot_path"] == str(pdf)
    assert stored["content_snapshot"]["email_to"] == "careers@chestnut-post.example"
    assert json.loads(stored["external_receipt"])["status"] == "sent"
    monkeypatch.setattr(email_delivery, "send_email_smtp", unexpected)
    cli_call(demo_path, config, "m4", "plan", "--channel", "email", "--ids", "demo-08")
    assert cli_call(demo_path, config, *command, "--confirm") == 0
    assert '"status": "no_items"' in capsys.readouterr().out


def test_gmail_auto_send_uses_named_attachment(db, demo_path, tmp_path, monkeypatch):
    with db.write_transaction() as con:
        con.execute("DELETE FROM meta WHERE key='demo_seed'")
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\n")
    db.upsert_material("demo-08", {"resume_pdf_path": str(pdf), "attachment_name": "求职简历.pdf",
                                   "extra_attachments_json": []})
    config = tmp_path / "m0.yaml"
    save_m0(M0Config(), config)

    def run(command, **options):
        assert command[:4] == ["gmail", "mutate", "send-with-attachment", "--json"]
        attachment = Path(command[command.index("--file") + 1])
        assert attachment.name == "求职简历.pdf"
        assert attachment.read_bytes() == pdf.read_bytes()
        return subprocess.CompletedProcess(command, 0, stdout='{"id":"fake-gmail-receipt"}')

    monkeypatch.setattr(email_delivery.subprocess, "run", run)
    cli_call(demo_path, config, "m4", "plan", "--channel", "email", "--mode", "auto_send", "--provider", "gmail")
    assert cli_call(demo_path, config, "m4", "apply-email", "--provider", "gmail",
                    "--mode", "auto_send", "--confirm") == 0
    application = next(row for row in db.list_applications() if row["opportunity_id"] == "demo-08")
    assert json.loads(application["external_receipt"])["id"] == "fake-gmail-receipt"


def test_seed_demo_all_six_tables(db, demo_path):
    summary = seed_demo_db(demo_path)
    assert {key: summary[key] for key in (
        "opportunities", "sources", "materials", "applications", "crawl_runs", "meta",
    )} == {"opportunities": 15, "sources": 15, "materials": 3, "applications": 2, "crawl_runs": 4, "meta": 6}
    assert seed_demo_db(demo_path, reset=False) == summary
    with sqlite3.connect(demo_path) as con:
        counts = dict(con.execute("SELECT status, count(*) FROM opportunities GROUP BY status"))
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    assert counts == {"candidate": 6, "queued": 5, "applied": 2, "expired": 1, "ignored": 1}
    assert set(db.latest_runs_by_channel()) == {"official", "boss", "xhs", "shixiseng"}
    xhs, = db.get_sources_for_opportunity("demo-05")
    assert xhs["channel"] == "xhs" and xhs["apply_method"] == "portal"
    assert "@" not in xhs["apply_target"] and "\n" in xhs["clean_full_jd"]
    shixiseng, = db.get_sources_for_opportunity("demo-15")
    assert shixiseng["channel"] == "shixiseng" and shixiseng["apply_method"] == "portal"
    portal = db.get_material("demo-10")
    required = {field["id"] for field in portal["portal_schema"]["fields"] if field["required"]}
    required.update(question["id"] for question in portal["portal_schema"]["open_questions"] if question["required"])
    assert required - portal["portal_answers"].keys() == {"start_date"}


def test_seed_demo_refuses_non_demo_database(db, demo_path):
    with db.write_transaction() as con:
        con.execute("DELETE FROM meta WHERE key='demo_seed'")
    with pytest.raises(ValueError, match="dedicated demo database"):
        seed_demo_db(demo_path)
    assert len(db.list_opportunities()) == 15


def test_cli_init_doctor_seed_and_ledger(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(cli.paths, "legacy_profile_path", lambda: tmp_path / "missing.yaml")
    db = tmp_path / "regular.db"
    m0 = tmp_path / "m0.yaml"
    assert cli_call(db, m0, "init") == 0
    assert json.loads(capsys.readouterr().out)["m0_status"] == "copied_example"
    m0.write_text("version: 2\nintent_name: Preserve me\n", encoding="utf-8")
    cli_call(db, m0, "init")
    assert json.loads(capsys.readouterr().out)["m0_status"] == "existing"
    assert "Preserve me" in m0.read_text(encoding="utf-8")
    cli_call(db, m0, "init", "--force")
    assert m0.read_bytes() == cli.paths.M0_EXAMPLE_PATH.read_bytes()
    capsys.readouterr()

    process = subprocess.run([sys.executable, "-m", "jobflow", "--db", str(db), "--m0", str(m0), "doctor", "--json"],
                             check=True, capture_output=True, text=True)
    report = json.loads(process.stdout)
    assert report["python"]["ok"]
    assert report["files"]["db"] == {"path": str(db), "exists": True}
    assert report["files"]["m0"]["exists"]

    demo = tmp_path / "cli-demo.db"
    assert cli_call(db, m0, "seed-demo", "--db", str(demo)) == 0
    assert json.loads(capsys.readouterr().out)["opportunities"] == 15
    with JobFlowDB(demo) as ledger:
        ledger.set_meta("delivery.inflight:demo-09", json.dumps({"channel": "boss", "state": "handoff"}))
    assert cli_call(demo, m0, "m4", "mark-applied", "demo-09", "--channel", "boss",
                    "--note", "手动确认", "--receipt", "manual-demo") == 0
    marked = json.loads(capsys.readouterr().out)
    assert marked["stage_note"] == "手动确认"
    assert marked["external_receipt"] == "manual-demo"
    cli_call(demo, m0, "m4", "list-applied", "--json")
    assert len(json.loads(capsys.readouterr().out)) == 3
    cli_call(demo, m0, "m4", "plan")
    assert "demo-09" not in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ["m2", "status", "--json"], ["m2", "official", "--companies", "a", "b", "--no-verify"],
    ["m2", "boss"], ["m2", "xhs", "--ingest-json", "posts.json", "--poster-texts-json", "text.json"],
    ["m2", "portal", "--companies", "a"], ["m2", "refresh", "--channels", "xhs", "official", "--no-verify"],
    ["m2", "verify-open"], ["m2", "pending-eval", "--limit", "10", "--out", "pending.json"],
    ["m2", "apply-eval", "--input", "results.json"], ["m3", "list-queued", "--include-existing", "--json"],
    ["m3", "inspect-portal", "one", "--url", "https://jobflow.example"], ["m3", "list-materials", "--review-status", "draft"],
    ["m3", "build-resume", "one", "--tex", "body.tex", "--asset", "photo.jpg", "--jd-file", "jd.txt"],
    ["m3", "save-material", "one", "--input", "material.json"],
    ["m4", "apply-boss", "--mode", "auto_send", "--confirm"], ["m4", "apply-portal", "--ids", "one", "two"],
    ["web", "--host", "127.0.0.1", "--port", "8788", "--demo"],
    ["migrate", "--legacy-db", "legacy.db", "--backup-dir", "backups"],
])
def test_cli_parser_without_optional_modules(argv):
    assert cli.build_parser().parse_args(argv).command == argv[0]
