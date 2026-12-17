from contextlib import closing, contextmanager
from datetime import date, timedelta
from functools import partial
import gzip
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import smtplib
import sqlite3
import stat
import subprocess
import sys
from threading import Thread
import time
from urllib.request import urlopen

import pytest

from jobflow import auth, cli, db as db_module, lifecycle, paths
from jobflow.db import JobFlowDB
from jobflow.dedup import upsert_source_and_opportunity
from jobflow.delivery import boss_delivery, email_delivery
from jobflow.jd_format import jd_summary_snippet
from jobflow.m0 import M0Config, save_m0
from jobflow.m3 import materials, resume_bridge
from jobflow.models import CollectorResult, RawSourceRecord
from jobflow.normalize import now_shanghai, utc_now_iso
from jobflow.safety import SafetyGuard
from jobflow.verifier import verify_open_opportunities
from jobflow.web import daemon, server


JD = "岗位职责：跟进项目交付和需求分析。任职要求：每周到岗四天。"
OLD = "2020-01-01T00:00:00+00:00"


@pytest.fixture
def db(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as database:
        yield database


def add_job(db, external_id, *, channel="official_direct", url=None, seen_at=None):
    oid, *_ = upsert_source_and_opportunity(db, RawSourceRecord(
        channel, external_id, url or f"https://jobs.example/{external_id}",
        f"示例公司 {external_id}", f"产品实习 {external_id}", JD,
    ), now_iso=seen_at)
    return oid


def unexpected(*args, **kwargs):
    pytest.fail("Unexpected external call")


def run_cli(db, config, capsys, *args):
    assert cli.main(["--db", str(db.db_path), "--m0", str(config), *args]) == 0
    return capsys.readouterr().out


def test_sqlite_immediate_write_retries_real_busy_error(db, monkeypatch):
    connection = db._connection
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 15_000
    # Force SQLITE_BUSY immediately so the real retry can run without 15s of waiting.
    connection.execute("PRAGMA busy_timeout=0")
    statements = []
    connection.set_trace_callback(statements.append)
    delays = []
    with closing(sqlite3.connect(db.db_path)) as holder:
        holder.execute("BEGIN IMMEDIATE")

        def release(delay):
            delays.append(delay)
            holder.commit()

        monkeypatch.setattr(db_module.time, "sleep", release)
        db.set_meta("retry-test", "committed")

    assert statements.count("BEGIN IMMEDIATE") == 2
    delay, = delays
    assert 0.05 <= delay <= 0.1
    assert db.get_meta("retry-test") == "committed"


def create_v2(db_path, *, demo=False):
    with JobFlowDB(db_path) as db:
        oid = add_job(db, "legacy")
        db.upsert_material(oid, {"channel_type": "portal", "notes": "preserve this draft"})
        db.record_application(oid, applied_channel="portal", resume_snapshot_path="old.pdf")
        if demo:
            db.set_meta("demo_seed", "1")
        with db.write_transaction() as connection:
            for table, column in (
                ("sources", "raw_jd"), ("sources", "last_verified_at"),
                ("materials", "extra_attachments_json"), ("applications", "proofs_json"),
            ):
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
            connection.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
            connection.execute("PRAGMA user_version=2")
        return oid


def test_v3_migration_creates_consistent_online_backup_and_prunes(tmp_path):
    db_path = tmp_path / "jobs.db"
    oid = create_v2(db_path)
    directory = tmp_path / "backups"
    directory.mkdir()
    old_backups = []
    for day in range(1, 7):
        old = directory / f"jobflow-pre-v3-200001{day:02}T000000000000Z.db"
        old.write_bytes(b"older backup")
        old_backups.append(old)
    unrelated = directory / "unrelated.db"
    unrelated.write_bytes(b"keep")

    with closing(sqlite3.connect(db_path)) as v2_writer:
        v2_writer.execute("PRAGMA wal_autocheckpoint=0")
        with v2_writer:
            v2_writer.execute("UPDATE materials SET notes='committed in WAL' WHERE opportunity_id=?", (oid,))
        assert db_path.with_suffix(".db-wal").stat().st_size > 0

        with JobFlowDB(db_path) as upgraded:
            assert upgraded._connection.execute("PRAGMA user_version").fetchone()[0] == 3
            assert upgraded.get_meta("schema_version") == "3"
            assert upgraded.get_material(oid)["notes"] == "committed in WAL"
            assert upgraded.get_material(oid)["extra_attachments"] == []
            assert upgraded.list_applications()[0]["proofs"] == []

    places = sorted(directory.glob("jobflow-pre-v3-*.db"))
    assert places[:-1] == old_backups[-4:]
    backup = places[-1]
    if os.name == "posix":
        assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    with closing(sqlite3.connect(backup)) as snapshot:
        assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert snapshot.execute("PRAGMA user_version").fetchone() == (2,)
        assert snapshot.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ("2",)
        assert snapshot.execute("SELECT notes FROM materials WHERE opportunity_id=?", (oid,)).fetchone() == (
            "committed in WAL",
        )
        columns = {row[1] for row in snapshot.execute("PRAGMA table_info(materials)")}
        assert "extra_attachments_json" not in columns
    assert unrelated.read_bytes() == b"keep"


def test_v3_migration_skips_demo_backup(tmp_path):
    db_path = tmp_path / "demo.db"
    oid = create_v2(db_path, demo=True)
    with JobFlowDB(db_path) as upgraded:
        assert upgraded.get_meta("schema_version") == "3"
        assert upgraded.get_meta("demo_seed") == "1"
        assert upgraded.get_material(oid)["extra_attachments"] == []
    assert not (tmp_path / "backups").exists()


def test_cleanup_stale_running_crawls_only_interrupts_old_running_rows(db):
    stale = db.start_crawl_run("boss")
    recent = db.start_crawl_run("xhs")
    done = db.start_crawl_run("shixiseng")
    db.finish_crawl_run(done, status="success", pages_checked=5)
    with db.write_transaction() as connection:
        connection.execute("UPDATE crawl_runs SET started_at=? WHERE run_id IN (?, ?)", (
            utc_now_iso(now_shanghai() - timedelta(minutes=31)), stale, done,
        ))

    assert db.cleanup_stale_running_crawls() == 1
    runs = db.latest_runs_by_channel()
    assert runs["boss"]["run_id"] == stale
    assert (runs["boss"]["status"], runs["boss"]["stop_reason"]) == ("failed", "interrupted")
    assert runs["boss"]["finished_at"]
    assert runs["xhs"]["run_id"] == recent and runs["xhs"]["status"] == "running"
    assert runs["shixiseng"]["status"] == "success" and runs["shixiseng"]["pages_checked"] == 5
    assert db.cleanup_stale_running_crawls() == 0


def test_expired_cooldown_and_live_summary_do_not_take_writer_lock(db, tmp_path, monkeypatch):
    key = "safety.cooldown:boss"
    db.set_meta(key, json.dumps({"reason": "auth_expired", "until": OLD}))
    config = tmp_path / "m0-intent.yaml"
    save_m0(M0Config(), config)
    monkeypatch.setattr(auth, "count_sensitive_profile_fields", lambda **kw: 0)
    monkeypatch.setattr(auth, "check_gmail_cli", lambda: {"available": False})
    httpd = server.create_server(
        db.db_path, config, port=0, mail_env_path=tmp_path / "mail.env",
        profile_paths={key: tmp_path / key for key in (
            "profile_path", "m1_dir", "resume_content_path", "resume_photo_path",
        )},
    )
    thread = Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def fail_write(*args, **kwargs):
        raise AssertionError("Read-only API attempted to open a write transaction")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(JobFlowDB, "write_transaction", fail_write)
            assert SafetyGuard(db).check_cooldown("boss") is None
            with urlopen(f"http://127.0.0.1:{httpd.server_port}/api/summary", timeout=3) as response:
                assert response.status == 200
                summary = json.load(response)
            boss = next(item for item in summary["platform_health"] if item["platform"] == "boss")
            assert boss["cooldown"] is None
            assert db.get_meta(key)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=3)
    assert SafetyGuard(db).check_cooldown("boss", prune=True) is None
    assert not db.get_meta(key)


@contextmanager
def performance_server(db):
    with server.create_server(db.db_path, port=0, demo_mode=True) as httpd:
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            with closing(HTTPConnection("127.0.0.1", httpd.server_port, timeout=10)) as connection:
                yield connection
        finally:
            httpd.shutdown()
            thread.join(timeout=3)


def test_opportunity_list_projection_and_snippet_cache(db, monkeypatch):
    oid = add_job(db, "list-projection")
    stored = db.get_opportunity(oid)
    forbidden = {"clean_full_jd", "raw_jd", "raw_evidence_json", "raw_evidence"}
    assert forbidden.isdisjoint(db.list_opportunities(include_full_jd=False)[0])
    assert forbidden.isdisjoint(db.get_sources_for_opportunities([oid], include_raw=False)[oid][0])
    original = JobFlowDB.get_opportunity_jds

    def only_cache_hits(database, ids):
        assert not ids
        return original(database, ids)

    with performance_server(db) as connection:
        for index in range(2):
            connection.request("GET", "/api/opportunities")
            response = connection.getresponse()
            assert response.status == 200
            row, = json.load(response)
            assert row["jd_snippet"] == jd_summary_snippet(stored["clean_full_jd"])
            for projection in (row, row["best_source"], *row["sources"]):
                assert forbidden.isdisjoint(projection)

            if index == 0:
                monkeypatch.setattr(JobFlowDB, "get_opportunity_jds", only_cache_hits)
        connection.request("GET", f"/api/opportunities/{oid}")
        response = connection.getresponse()
        assert response.status == 200
        detail = json.load(response)
        assert detail["clean_full_jd"] == stored["clean_full_jd"]
        assert detail["jd_sections"] and "raw_jd" not in detail
        assert all("raw_jd" not in source for source in detail["sources"])


def test_summary_projects_latest_run_metadata_once(db, monkeypatch):
    run_id = db.start_crawl_run("xhs")
    db.finish_crawl_run(run_id, status="success", fetched_count=12, pages_checked=3,
                        meta={"large": "x" * 100_000})
    calls = []
    original = JobFlowDB.latest_runs_by_channel

    def latest(database, **options):
        calls.append(options)
        return original(database, **options)

    monkeypatch.setattr(JobFlowDB, "latest_runs_by_channel", latest)
    with performance_server(db) as connection:
        connection.request("GET", "/api/summary")
        response = connection.getresponse()
        assert response.status == 200
        summary = json.load(response)
    assert len(calls) == 1
    run = summary["latest_runs_by_channel"]["xhs"]
    assert {"run_id", "channel", "status", "fetched_count", "new_count", "updated_count", "expired_count",
            "pages_checked", "stop_reason", "error_summary", "started_at", "finished_at"} == run.keys()
    assert run["run_id"] == run_id and run["fetched_count"] == 12 and run["pages_checked"] == 3
    health = next(row for row in summary["platform_health"] if row["platform"] == "xhs")
    assert health.keys() == {"platform", "latest_run", "daily_usage", "cooldown"}
    assert health["latest_run"] == run
    assert original(db)["xhs"]["meta"]["large"] == "x" * 100_000


def test_large_json_accepts_gzip(db):
    for i in range(8):
        add_job(db, f"gzip-{i}")
    with performance_server(db) as connection:
        connection.request("GET", "/api/opportunities", headers={"Accept-Encoding": "br, gzip"})
        response = connection.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in response.getheader("Vary")
        wire = response.read()
        assert len(wire) == int(response.getheader("Content-Length"))
        decoded = gzip.decompress(wire)
        assert len(decoded) > 2048
        connection.request("GET", "/api/opportunities", headers={"Accept-Encoding": "gzip;q=0"})
        response = connection.getresponse()
        assert response.getheader("Content-Encoding") is None
        assert json.loads(decoded) == json.load(response)


def test_write_busy_returns_retryable_503_and_redacts_request(db, capsys):
    oid = add_job(db, "busy")
    with performance_server(db) as connection, closing(sqlite3.connect(db.db_path)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        connection.request("POST", f"/api/opportunities/{oid}/star?secret=hidden",
                           body='{"starred":true}', headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        assert response.status == 503
        assert json.load(response) == {
            "error": "后台正在更新数据，请几秒后再试。", "retryable": True,
        }
        assert time.monotonic() - started <= 10
        holder.rollback()
        assert not db.get_opportunity(oid)["is_starred"]
    logged = capsys.readouterr().err
    assert "[jobflow.web] POST /api/opportunities/<id>/star status=503 bytes=" in logged
    assert oid not in logged and "secret" not in logged and "hidden" not in logged


@pytest.mark.parametrize(("method", "endpoint", "body", "expected"), [
    ("POST", "/api/materials/{oid}/approve", {}, 409),
    ("POST", "/api/materials/bulk-approve", {}, 200),
    ("PATCH", "/api/materials/{oid}", {"review_status": "approved"}, 409),
])
def test_approval_rechecks_concurrent_edits_after_unlocked_validation(
    db, monkeypatch, method, endpoint, body, expected,
):
    oid = add_job(db, "approval-race")
    db.upsert_material(oid, {"channel_type": "portal", "portal_url": "https://example.org/jobs"})
    with performance_server(db) as connection:
        def validate_and_edit(database, material, **options):
            with JobFlowDB(db.db_path) as other:
                other._connection.execute("PRAGMA busy_timeout=0")
                assert not database._connection.in_transaction
                other.upsert_material(oid, {"notes": "concurrent edit"})
            return []

        monkeypatch.setattr(server, "validate_material_ready", validate_and_edit)
        connection.request(method, endpoint.format(oid=oid), body=json.dumps(body),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        assert response.status == expected
        result = json.load(response)
        if expected == 200:
            assert result["approved"] == [] and result["skipped"][0]["opportunity_id"] == oid
        material = db.get_material(oid)
        assert material["review_status"] == "draft" and material["notes"] == "concurrent edit"


def test_m2_lock_contention_returns_zero_summary_and_releases_on_process_exit(db, tmp_path, capsys):
    ready = tmp_path / "locked"
    holder_script = """
from pathlib import Path
import sys
import time
from jobflow.lifecycle import m2_lock

with m2_lock(Path(sys.argv[1])) as acquired:
    assert acquired
    Path(sys.argv[2]).touch()
    time.sleep(10)
"""
    config = tmp_path / "m0-intent.yaml"
    m0 = M0Config()
    save_m0(m0, config)
    with subprocess.Popen(
        [sys.executable, "-c", holder_script, str(db.db_path), str(ready)], cwd=paths.REPO_ROOT,
    ) as holder:
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and holder.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.is_file()
            assert (tmp_path / "runtime" / "m2.lock").is_file()
            start = time.monotonic()
            expected = {
                "status": "skipped", "stop_reason": "already_running", "channels": {},
                "fetched_count": 0, "new_count": 0, "updated_count": 0, "expired_count": 0,
                "pages_checked": 0, "pending_eval_count": 0, "needs_jd_dedup_count": 0,
                "poster_needed_paths": [], "needs_ai_eval": False,
                "expiry": {"verification": {"checked": 0, "newly_closed": 0, "details": []}, "expired_count": 0},
                "m0_search_hash": "", "m0_changed": False, "last_full_run_at": "",
                "new_opportunity_ids": [], "auto_queued_ids": [],
                "auto_pipeline_hint": {"show": False, "reason": "already_running", "recent_rates": []},
            }
            assert lifecycle.run_quick_sweep(db, m0) == expected
            assert lifecycle.run_full_refresh(db, m0) == expected
            assert time.monotonic() - start < 1
            assert run_cli(db, config, capsys, "m2", "sweep", "--compact").splitlines() == [
                "SWEEP status=skipped new=0 updated=0 pending_eval=0 posters=0 dedup=0 needs_ai=no stop_reason=already_running",
            ]
        finally:
            holder.kill()
            holder.wait(timeout=5)
    result = lifecycle.run_quick_sweep(db, m0, channels=[])
    assert result["status"] == "skipped" and result["stop_reason"] == "blank_m0"


def test_authorized_only_sweep_skips_never_authorized_channels(db, monkeypatch):
    for channel in ("boss", "xhs", "shixiseng"):
        monkeypatch.setattr(lifecycle, f"collect_{channel}", unexpected)
    m0 = M0Config()
    m0.collect.keywords["default"] = ["运营"]
    m0.collect.channels["official"]["enabled"] = False

    result = lifecycle.run_quick_sweep(db, m0, authorized_only=True)

    for channel in ("boss", "xhs", "shixiseng"):
        skipped = result["channels"][channel]
        assert skipped["status"] == "skipped_unauthenticated"
        assert skipped["stop_reason"] == "never_authorized"
        assert skipped["pages_checked"] == skipped["fetched_count"] == 0
        assert not skipped.get("error_summary")
        assert SafetyGuard(db).check_cooldown(channel) is None
    assert result["needs_ai_eval"] is False


def test_verify_open_preserves_stale_login_sources_including_unadmitted_jobs(db, monkeypatch):
    browser_jobs = {channel: add_job(db, channel, channel=channel, seen_at=OLD)
                    for channel in ("boss", "xhs", "shixiseng")}
    public = add_job(db, "public", seen_at=OLD)
    with db.write_transaction() as connection:
        connection.execute("UPDATE opportunities SET admitted=0 WHERE opportunity_id=?", (browser_jobs["xhs"],))
    calls = []

    def fetch(url):
        calls.append(url)
        return 410, url, ""

    monkeypatch.setattr(lifecycle, "verify_open_opportunities",
                        partial(verify_open_opportunities, fetch_fn=fetch, delay_range=(0, 0)))
    m0 = M0Config()
    m0.rules.missing_runs_to_expire = 1

    outcome = lifecycle.run_expiry_cleanup(db, m0)

    assert calls == ["https://jobs.example/public"]
    assert outcome["expired_count"] == 1
    assert outcome["verification"]["skipped_login_channel"] == 2
    assert db.get_opportunity(public)["status"] == "expired"
    for oid in browser_jobs.values():
        job = db.get_opportunity(oid)
        assert (job["status"], job["missing_streak"]) == ("candidate", 0)
        assert db.get_sources_for_opportunity(oid)[0]["source_status"] == "open"


def test_official_zero_record_scope_does_not_age_known_open_jobs(db, monkeypatch):
    protected = add_job(db, "empty:stale", seen_at=OLD)
    removed = add_job(db, "filled:stale", seen_at=OLD)
    batches = [
        CollectorResult("official_direct", meta={"company_slug": "empty"}),
        CollectorResult("official_direct", records=[
            RawSourceRecord("official_direct", "filled:new", "https://other.example/new",
                            "另外一家公司", "运营实习", JD),
        ], meta={"company_slug": "filled"}),
    ]
    monkeypatch.setattr(lifecycle, "collect_official", lambda *a, **kw: batches)

    m0 = M0Config()
    m0.collect.keywords["default"] = ["运营"]
    result = lifecycle.run_full_refresh(db, m0, channels=["official"], verify_open=False)

    assert result["channels"]["official"]["companies"][0]["zero_records_guard"] is True
    assert result["expired_count"] == 1
    assert db.get_opportunity(removed)["status"] == "expired"
    job = db.get_opportunity(protected)
    assert (job["status"], job["missing_streak"]) == ("candidate", 0)


def test_offline_wake_requires_consecutive_stale_discovery_runs(db, monkeypatch):
    oid = add_job(db, "old", channel="boss", seen_at=OLD)
    monkeypatch.setattr(lifecycle, "collect_boss", lambda *a, **kw: {"status": "success", "pages_checked": 1})
    m0 = M0Config()
    m0.collect.keywords["default"] = ["产品"]
    m0.rules.missing_runs_to_expire = 2
    # verify_open is enabled, but the only source is login-gated, so no network fetch can run.
    monkeypatch.setattr(lifecycle, "verify_open_opportunities",
                        partial(verify_open_opportunities, fetch_fn=unexpected))

    first = lifecycle.run_full_refresh(db, m0, channels=["boss"])
    assert first["expired_count"] == 0
    job = db.get_opportunity(oid)
    assert (job["status"], job["missing_streak"]) == ("candidate", 1)

    second = lifecycle.run_full_refresh(db, m0, channels=["boss"])
    assert second["expired_count"] == 1
    job = db.get_opportunity(oid)
    assert (job["status"], job["missing_streak"]) == ("expired", 2)


@pytest.mark.parametrize(("failures", "breaker"), [(4, False), (5, True)])
def test_verifier_mass_failure_circuit_breaker(db, failures, breaker):
    jobs = {}
    for number in range(5):
        url = f"https://host{number}.example/jobs/example"
        jobs[url] = add_job(db, str(number), url=url, seen_at=OLD)
    failing = list(jobs)[:failures]

    def fetch(url):
        if url == failing[-1]:
            raise TimeoutError("simulated network outage")
        return (410 if url in failing else 200), url, "Open position"

    result = verify_open_opportunities(db, fetch_fn=fetch, delay_range=(0, 0))

    assert result["checked"] == 5
    assert result["circuit_breaker_tripped"] is breaker
    assert result["newly_closed"] == (0 if breaker else failures - 1)
    assert result["uncertain"] == (5 if breaker else 1)
    for url, oid in jobs.items():
        status = "closed" if not breaker and url in failing[:-1] else "open"
        assert db.get_sources_for_opportunity(oid)[0]["source_status"] == status
        assert db.get_opportunity(oid)["status"] == ("expired" if status == "closed" else "candidate")


@pytest.fixture
def email_batch(db, tmp_path, monkeypatch):
    config = tmp_path / "m0-intent.yaml"
    save_m0(M0Config(), config)
    credentials = tmp_path / "mail.env"
    credentials.write_text(
        "MAIL_PROVIDER=163\nMAIL_ADDRESS=sender@163.com\nMAIL_AUTH_CODE=synthetic-test\n", encoding="utf-8",
    )
    credentials.chmod(0o600)
    monkeypatch.setattr(paths, "MAIL_ENV_PATH", credentials)
    monkeypatch.setattr(materials, "LOCAL_DIR", tmp_path / "local-attachments")
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\nsynthetic for attachment validation\n")
    ids = []
    for number in range(2):
        oid = add_job(db, f"email-{number}")
        db.set_status(oid, "queued")
        with db.write_transaction() as connection:
            connection.execute("UPDATE sources SET apply_method='email', apply_target=? WHERE opportunity_id=?",
                               (f"hiring-{number}@example.test", oid))
        db.upsert_material(oid, {
            "channel_type": "email", "review_status": "approved", "resume_pdf_path": str(pdf),
            "email_to": f"hiring-{number}@example.test", "email_subject": "实习申请",
            "email_body": "您好，我希望申请实习岗位。", "attachment_name": "申请简历.pdf",
        })
        ids.append(oid)
    return config, ids


def apply_email(db, config, capsys, *ids):
    command = ["m4", "apply-email", "--mode", "auto_send", "--confirm"]
    if ids:
        command.extend(("--ids", *ids))
    run_cli(db, config, capsys, "m4", "plan", "--channel", "email", "--mode", "auto_send",
            *(("--ids", *ids) if ids else ()))
    output = run_cli(db, config, capsys, *command)
    _, _, payload = output.partition("\n{")
    return json.loads("{" + payload)


@pytest.mark.parametrize(("field", "invalid", "error"), [
    ("resume_pdf_path", "", "简历 PDF"),
    ("resume_pdf_path", "missing.pdf", "附件无法访问"),
    ("email_to", "not-an-address", "收件邮箱格式无效"),
    ("email_body", "  \n  ", "邮件正文不能为空"),
])
def test_email_preflight_checks_entire_batch_before_transport(
    db, email_batch, tmp_path, capsys, monkeypatch, field, invalid, error,
):
    config, ids = email_batch
    first, last = [row["opportunity_id"] for row in boss_delivery.approved_materials(db, "email")]
    assert set(ids) == {first, last}
    if invalid == "missing.pdf":
        invalid = str(tmp_path / invalid)
    db.upsert_material(last, {field: invalid})
    monkeypatch.setattr(email_delivery, "load_mail_account", unexpected)
    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", unexpected)
    monkeypatch.setattr(email_delivery.imaplib, "IMAP4_SSL", unexpected)

    result = apply_email(db, config, capsys)

    assert result["status"] == "preflight_failed"
    failure, = result["results"]
    assert failure["opportunity_id"] == last
    assert any(error in text for text in failure["errors"])
    for oid in ids:
        assert db.get_opportunity(oid)["status"] == "queued"
        assert not db.get_meta(f"delivery.inflight:{oid}")
    assert not db.list_applications()


class FakeSMTP:
    def __init__(self, *args, **kwargs):
        pass

    def login(self, address, code):
        pass

    def quit(self):
        pass

    def close(self):
        pass


def test_smtp_acceptance_is_committed_before_failed_imap_append(db, email_batch, capsys, monkeypatch):
    config, (oid, _) = email_batch
    events = []
    key = f"delivery.inflight:{oid}"

    class SMTP(FakeSMTP):
        def send_message(self, message):
            assert db.get_opportunity(oid)["status"] == "queued"
            intent = json.loads(db.get_meta(key))
            assert intent["state"] == "sending"
            assert intent["message_id"] == str(message["Message-ID"])
            events.append("smtp accepted")
            return {}

    class IMAP:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, *args):
            return "OK", []

        def _simple_command(self, command, *args):
            assert command == "ID"
            return "OK", []

        def list(self):
            return "OK", [b'(\\Sent) "/" &XfJT0ZAB-']

        def append(self, mailbox, flags, date, wire):
            assert mailbox == b"&XfJT0ZAB-"
            # A second connection observes both writes before the first append attempt.
            with JobFlowDB(db.db_path) as reader:
                assert reader.get_opportunity(oid)["status"] == "applied"
                assert reader.list_applications()[0]["opportunity_id"] == oid
                assert not reader.get_meta(key)
            events.append("imap append attempted")
            raise OSError("simulated IMAP append failure")

        def logout(self):
            pass

    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", SMTP)
    monkeypatch.setattr(email_delivery.imaplib, "IMAP4_SSL", IMAP)

    result = apply_email(db, config, capsys, oid)
    receipt, = result["results"]
    assert receipt["status"] == "sent"
    assert receipt["sent_folder_synced"] is False
    assert receipt["sent_sync_error"]
    assert events == ["smtp accepted", "imap append attempted"]
    application, = db.list_applications()
    proof, = application["proofs"]
    assert proof["kind"] == "email_receipt"
    assert proof["meta"]["message_id"] == receipt["message_id"]
    assert proof["meta"]["sent_folder_synced"] is False

    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", unexpected)
    assert apply_email(db, config, capsys, oid)["status"] == "no_items"
    assert len(db.list_applications()) == 1


def test_smtp_535_aborts_remaining_batch_and_releases_claim(db, email_batch, capsys, monkeypatch):
    config, ids = email_batch
    attempts = []

    class SMTP535(FakeSMTP):
        def login(self, address, code):
            attempts.append(address)
            raise smtplib.SMTPAuthenticationError(535, b"authentication rejected")

        send_message = staticmethod(unexpected)

    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", SMTP535)
    monkeypatch.setattr(email_delivery.imaplib, "IMAP4_SSL", unexpected)
    result = apply_email(db, config, capsys)

    assert attempts == ["sender@163.com"]
    assert result["status"] == "failed"
    failure, skipped = result["results"]
    assert failure["status"] == "failed"
    assert skipped["status"] == "skipped_after_auth_error"
    assert json.loads(db.get_meta("auth.mail_verified"))["verified"] is False
    assert "SMTP 登录失败" in failure["error"]
    for oid in ids:
        assert db.get_opportunity(oid)["status"] == "queued"
        assert not db.get_meta(f"delivery.inflight:{oid}")
    assert not db.list_applications()


@pytest.mark.parametrize("resolution", ["--sent", "--retry"])
def test_smtp_unknown_outcome_requires_cli_reconciliation(
    db, email_batch, capsys, monkeypatch, resolution,
):
    config, (oid, _) = email_batch
    key = f"delivery.inflight:{oid}"
    attempted_messages = []

    class LostResponseSMTP(FakeSMTP):
        def send_message(self, message):
            attempted_messages.append(str(message["Message-ID"]))
            raise smtplib.SMTPServerDisconnected("simulated lost SMTP response")

    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", LostResponseSMTP)
    monkeypatch.setattr(email_delivery.imaplib, "IMAP4_SSL", unexpected)
    first = apply_email(db, config, capsys, oid)
    assert first["status"] == "outcome_unknown"
    assert first["results"][0]["status"] == "outcome_unknown"
    message_id, = attempted_messages
    intent = json.loads(db.get_meta(key))
    assert intent["state"] == "outcome_unknown" and intent["message_id"] == message_id
    assert db.get_opportunity(oid)["status"] == "queued"

    second = apply_email(db, config, capsys, oid)
    assert second["status"] == "outcome_unknown"
    assert attempted_messages == [message_id]
    assert json.loads(db.get_meta(key)) == intent

    reconciled = json.loads(run_cli(db, config, capsys, "m4", "reconcile", oid, resolution))
    assert reconciled["opportunity_id"] == oid
    assert not db.get_meta(key)
    if resolution == "--sent":
        assert reconciled["applied_channel"] == "email"
        assert db.get_opportunity(oid)["status"] == "applied"
        assert apply_email(db, config, capsys, oid)["status"] == "no_items"
        assert attempted_messages == [message_id]
    else:
        assert reconciled["status"] == "retry_cleared"
        assert db.get_opportunity(oid)["status"] == "queued"
        assert not db.list_applications()
        assert apply_email(db, config, capsys, oid)["status"] == "outcome_unknown"
        assert attempted_messages == [message_id, message_id]


def test_imap_modified_utf7_decodes_sent_folder():
    assert email_delivery.decode_imap_utf7("&XfJT0ZAB-") == "已发送"


def add_boss_material(db, external_id):
    oid = add_job(db, external_id, channel="boss", url=f"https://www.zhipin.com/job_detail/{external_id}.html")
    db.set_status(oid, "queued")
    db.upsert_material(oid, {"channel_type": "boss", "review_status": "approved", "greeting_text": "您好！"})
    return oid


def test_boss_checkpoint_persists_after_crash_and_prevents_resend(db, tmp_path):
    from jobflow.auth import record_platform_auth

    record_platform_auth(db, "boss", {"logged_in": True, "auto_greeting_disabled": True, "status": "ready"})
    oid = add_boss_material(db, "checkpoint")
    raw_company, raw_title = "原始公司 · 招聘", "推荐 · 实习生"
    with db.write_transaction() as connection:
        connection.execute("UPDATE sources SET raw_company=?, raw_title=? WHERE opportunity_id=?",
                           (raw_company, raw_title, oid))
    checkpoint = tmp_path / "runtime" / "boss-send-checkpoint.json"

    def stop_after_send(script, config):
        assert script == "boss_send"
        assert Path(config["_checkpoint_path"]) == checkpoint.resolve()
        if os.name == "posix":
            assert stat.S_IMODE(checkpoint.stat().st_mode) == 0o600
        item, = config["items"]
        assert item["opportunity_id"] == oid
        assert (item["raw_company"], item["raw_title"]) == (raw_company, raw_title)
        assert item["raw_company"] != item["company_name"] and item["raw_title"] != item["job_title"]
        checkpoint.write_text(json.dumps({"batch_id": config["batch_id"], "results": [
            {"opportunity_id": oid, "item_status": "verified_sent"},
        ]}), encoding="utf-8")
        raise RuntimeError("simulated parent crash before checkpoint reconciliation")

    m0 = M0Config()
    options = {"mode_override": "auto_send", "confirmed": True}
    with pytest.raises(RuntimeError, match="simulated parent crash"):
        boss_delivery.deliver_boss_batch(db, m0, [oid], runner=stop_after_send, **options)
    assert checkpoint.is_file()
    assert db.get_opportunity(oid)["status"] == "queued"

    with JobFlowDB(db.db_path) as restarted:
        result = boss_delivery.deliver_boss_batch(restarted, m0, [oid], runner=unexpected, **options)
        assert result["status"] == "no_items"
        assert restarted.get_opportunity(oid)["status"] == "applied"
        application, = restarted.list_applications()
        assert application["applied_channel"] == "boss"
        assert application["external_receipt"] == "verified_sent"
        assert application["content_snapshot"] == {"greeting_text": "您好！"}
    assert not checkpoint.exists()


def test_boss_job_closed_updates_source_and_does_not_record_delivery(db):
    oid = add_boss_material(db, "closed")

    def runner(script, config):
        assert config["items"][0]["opportunity_id"] == oid
        return {"status": "success", "results": [{"opportunity_id": oid, "item_status": "job_closed"}]}

    result = boss_delivery.deliver_boss_batch(db, M0Config(), [oid], runner=runner)
    assert result["results"][0]["item_status"] == "job_closed"
    source, = db.get_sources_for_opportunity(oid)
    assert source["source_status"] == "closed"
    assert source["raw_evidence"]["closure_reason"] == "job_closed"
    assert db.get_opportunity(oid)["status"] == "expired"
    assert not db.list_applications()


def test_build_resume_replace_latest_preserves_applied_snapshot_from_other_cwd(db, tmp_path, capsys, monkeypatch):
    synthetic_repo = tmp_path / "synthetic-repo"
    module = synthetic_repo / "resume"
    (module / "scripts").mkdir(parents=True)
    for relative in ("template.tex", "example.tex", "scripts/run.py"):
        shutil.copyfile(paths.REPO_ROOT / "resume" / relative, module / relative)
    monkeypatch.setattr(paths, "REPO_ROOT", synthetic_repo)
    monkeypatch.setattr(resume_bridge, "build_resume_bundle",
                        partial(resume_bridge.build_resume_bundle, resume_dir=module, build_date=date(2026, 12, 17)))
    monkeypatch.chdir(tmp_path)
    source = Path("resume/example.tex")
    assert paths.resolve_repo_path(source) == module / "example.tex"
    assert paths.resolve_repo_path(module) == module

    oid = add_job(db, "resume")
    config = tmp_path / "m0-intent.yaml"
    command = ("m3", "build-resume", oid, "--tex", str(source))
    first = json.loads(run_cli(db, config, capsys, *command))
    snapshot = Path(first["pdf_path"])
    original = snapshot.read_bytes()
    relative_snapshot = str(snapshot.relative_to(synthetic_repo))
    db.record_application(oid, applied_channel="portal", resume_snapshot_path=relative_snapshot)

    second = json.loads(run_cli(db, config, capsys, *command, "--replace-latest"))
    assert first["version_name"].endswith("_v001")
    assert second["version_name"].endswith("_v002")
    assert snapshot.read_bytes() == original
    assert Path(second["pdf_path"]).is_file()
    assert db.list_applications()[0]["resume_snapshot_path"] == relative_snapshot


def test_doctor_reports_latexmk_and_health_checks_without_changing_db_file_contract(
    db, tmp_path, capsys, monkeypatch,
):
    config = tmp_path / "m0-intent.yaml"
    save_m0(M0Config(), config)
    mail = tmp_path / "mail.env"
    mail.touch(mode=0o600)
    monkeypatch.setattr(paths, "MAIL_ENV_PATH", mail)
    monkeypatch.setattr(cli, "sensitive_profile_health", lambda: {"exists": False})
    monkeypatch.setattr(daemon, "_port_open", lambda *args: False)
    monkeypatch.setattr(daemon, "_probe_health", lambda *args: None)
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/synthetic/bin/latexmk" if name == "latexmk" else None)

    report = json.loads(run_cli(db, config, capsys, "doctor", "--json"))

    assert report["tools"]["latexmk"] == "/synthetic/bin/latexmk"
    assert report["files"]["db"] == {"path": str(db.db_path), "exists": True}
    assert report["checks"] == {
        "sqlite_quick_check": "ok", "m0_intent_ok": True, "mail_env_mode_0600": True,
        "sensitive_profile": {"exists": False}, "port_8787_status": "available", "ego_browser_version": None,
    }
