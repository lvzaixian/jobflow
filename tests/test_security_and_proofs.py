from __future__ import annotations

from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from jobflow import auth, cli, ego_runner, paths, sensitive
from jobflow.collectors.base import _build_httpx_client
from jobflow.db import JobFlowDB
from jobflow.delivery import email_delivery
from jobflow.delivery.boss_delivery import image_proof, make_proof_path
from jobflow.m3 import materials
from jobflow.web import server

from .test_web_api import request, running_server, seed


# Single-pixel screenshots generated for these tests.
PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNwSJgAAAIUATGuOB1vAAAAAElFTkSuQmCC"
)
JPEG = b64decode(
    "/9j/wAARCAABAAEDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9"
    "AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNk"
    "ZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo"
    "6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSEx"
    "BhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0"
    "dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3"
    "+Pn6/9sAQwACAgICAgIDAgIDBQMDAwUGBQUFBQYIBgYGBgYICggICAgICAoKCgoKCgoKDAwMDAwMDg4ODg4PDw8PDw8PDw8P/9sA"
    "QwECAgIEBAQHBAQHEAsJCxAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ/90ABAAB/9oA"
    "DAMBAAIRAxEAPwD5vooor90Py8//2Q=="
)
WEBP = b64decode("UklGRiAAAABXRUJQVlA4TBQAAAAvAAAAAAdQgVQIIAAKmv7HiIj+Bw==")
PROOF_IMAGES = ((".png", "image/png", PNG), (".jpg", "image/jpeg", JPEG), (".webp", "image/webp", WEBP))
MAIL_META = "auth.mail_verified"
MAIL_VERIFICATION = {
    "ok": True, "smtp_ok": True, "imap_ok": True, "draft_folder": "Drafts", "sent_folder": "Sent", "error": "",
}


@pytest.fixture(autouse=True)
def isolated_auth(tmp_path, monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail("Security regression attempted an external authorization call")

    monkeypatch.setattr(auth, "MAIL_ENV_PATH", tmp_path / "mail.env")
    monkeypatch.setattr(auth, "check_gmail_cli", lambda: {"available": False})
    monkeypatch.setattr(auth, "run_ego_script", unexpected_call)
    monkeypatch.setattr(email_delivery.smtplib, "SMTP_SSL", unexpected_call)
    monkeypatch.setattr(email_delivery.imaplib, "IMAP4_SSL", unexpected_call)
    monkeypatch.setattr(sensitive, "SENSITIVE_PROFILE_PATH", tmp_path / "sensitive-profile.yaml")


@pytest.fixture
def workbench(tmp_path):
    def start(db_path, *, demo_mode=False, custom_mail_path=True):
        return running_server(
            db_path, tmp_path / "outputs", demo_mode=demo_mode,
            m0_path=tmp_path / "intent.yaml", mail_env_path=tmp_path / "mail.env" if custom_mail_path else None,
            profile_paths={
                "profile_path": tmp_path / "profile.md", "m1_dir": tmp_path / "m1",
                "resume_content_path": tmp_path / "content.tex", "resume_photo_path": tmp_path / "photo.jpg",
            },
        )

    return start


def test_sensitive_save_is_private_and_atomic(tmp_path, monkeypatch):
    path = sensitive.SENSITIVE_PROFILE_PATH
    original = {"identity": {"name": "Sample Original"}}
    updated = {"identity": {"name": "Sample Replacement"}}
    assert sensitive.save_sensitive_profile(original) == path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stat_before = path.stat()

    def fail_replace(source, destination):
        source = Path(source)
        assert source != path and source.parent == tmp_path
        assert destination == path
        assert stat.S_IMODE(source.stat().st_mode) == 0o600
        assert sensitive.load_sensitive_profile(source) == updated
        assert sensitive.load_sensitive_profile() == original
        raise OSError("simulated replacement failure")

    with monkeypatch.context() as patch:
        patch.setattr(paths.os, "replace", fail_replace)
        with pytest.raises(OSError, match="simulated replacement failure"):
            sensitive.save_sensitive_profile(updated)

    assert sensitive.load_sensitive_profile() == original
    assert path.stat().st_ino == stat_before.st_ino
    assert list(tmp_path.iterdir()) == [path]
    path.chmod(0o644)
    with path.open("rb") as old_descriptor:
        sensitive.save_sensitive_profile(updated)
        assert b"Sample Original" in old_descriptor.read()
        assert path.stat().st_ino != os.fstat(old_descriptor.fileno()).st_ino
    assert sensitive.load_sensitive_profile() == updated
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_demo_sensitive_count_skips_path_resolution(monkeypatch):
    path_resolution = Mock(side_effect=AssertionError("Demo inspected the sensitive profile path"))
    monkeypatch.setattr(sensitive, "_profile_path", path_resolution)
    assert sensitive.count_sensitive_profile_fields(demo_mode=True) == 4
    path_resolution.assert_not_called()


def test_sensitive_placeholders_and_diagnostic_redaction():
    profile = {
        "identity": {"name": "Sample Applicant", "empty": " "},
        "contact": {"phone": "000-555-0123", "short": "xx"},
        "emergency_contact": {"name": "Sample Contact"},
        "portal_defaults": {"notice_days": 0, "source": "Synthetic source"},
    }
    sensitive.save_sensitive_profile(profile)
    assert sensitive.count_sensitive_profile_fields() == 4
    template = {
        "name": "{{sensitive.identity.name}}",
        "responses": ["phone={{sensitive.contact.phone}}", "{{sensitive.contact.unknown}}",
                      "{{sensitive.unknown.name}}", "{{sensitive.identity.empty}}", "{{sensitive.portal_defaults.notice_days}}"],
    }
    assert sensitive.resolve_sensitive_placeholders(template) == {
        "name": "Sample Applicant", "responses": ["phone=000-555-0123", "", "", "", "0"],
    }
    assert template["name"] == "{{sensitive.identity.name}}"
    assert set(sensitive.collect_redaction_values()) == {"Sample Applicant", "Sample Contact", "000-555-0123"}
    assert ego_runner._redact({"Sample Applicant": ["000-555-0123 / Sample Contact", "one-time fixture"]},
                             ["one-time fixture"]) == {"[redacted]": ["[redacted] / [redacted]", "[redacted]"]}


@pytest.fixture
def attachment_workspace(tmp_path, monkeypatch):
    local = tmp_path / ".local"
    (local / "m1").mkdir(parents=True)
    (local / "m1" / "portfolio.pdf").write_bytes(b"%PDF-1.4\nsynthetic")
    (local / "mail.env").write_text("synthetic fixture")
    (local / "sensitive-profile.yaml").write_text("identity: {}")
    (local / "private.pdf").write_bytes(b"%PDF-1.4\nsynthetic private")
    (local / "m1" / "linked.pdf").symlink_to(local / "mail.env")
    (local / "m1" / "linked-private.pdf").symlink_to(local / "private.pdf")
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(materials, "LOCAL_DIR", local)
    db_path = tmp_path / "jobs.db"
    with JobFlowDB(db_path) as db:
        oid = seed(db, "xhs", "email", "Attachment fixture")
        db.upsert_material(oid, {"channel_type": "email", "email_to": "jobs@example.org"})
    return db_path, oid


def _save_attachments(tmp_path, workspace, paths_to_attach):
    db_path, oid = workspace
    manifest = tmp_path / "material.json"
    manifest.write_text(json.dumps({"extra_attachments_json": json.dumps([
        {"kind": "file", "status": "attached", "path": str(path), "size_bytes": 1}
        for path in paths_to_attach
    ])}))
    return cli.main([
        "--db", str(db_path), "--m0", str(tmp_path / "intent.yaml"),
        "m3", "save-material", oid, "--input", str(manifest),
    ])


def test_cli_permits_portfolio_attachment(tmp_path, attachment_workspace):
    assert _save_attachments(tmp_path, attachment_workspace, [".local/m1/portfolio.pdf"]) == 0
    db_path, oid = attachment_workspace
    with JobFlowDB(db_path) as db:
        attachment, = db.get_material(oid)["extra_attachments"]
    path = tmp_path / ".local" / "m1" / "portfolio.pdf"
    assert attachment["path"] == str(path.resolve())
    assert attachment["size_bytes"] == path.stat().st_size


@pytest.mark.parametrize("relative_path, error", [
    (".local/mail.env", "扩展名"),
    (".local/sensitive-profile.yaml", "扩展名"),
    (".local/m1/../mail.env", "扩展名"),
    (".local/m1/linked.pdf", "扩展名"),
    (".local/m1/linked-private.pdf", "仅允许附加 .local/m1"),
    (".local/private.pdf", "仅允许附加 .local/m1"),
    ("archive.env", "扩展名"),
    ("archive.yaml", "扩展名"),
    ("archive.db", "扩展名"),
    ("archive.zip", "扩展名"),
])
def test_cli_rejects_unsafe_attachment_paths(tmp_path, attachment_workspace, capsys, relative_path, error):
    if relative_path.startswith("archive"):
        (tmp_path / relative_path).write_bytes(b"synthetic")
    with pytest.raises(SystemExit) as rejected:
        _save_attachments(tmp_path, attachment_workspace, [relative_path])
    assert rejected.value.code == 2
    assert error in capsys.readouterr().err
    db_path, oid = attachment_workspace
    with JobFlowDB(db_path) as db:
        assert db.get_material(oid)["extra_attachments"] == []


def test_cli_checks_combined_attachment_size_from_disk(tmp_path, attachment_workspace, capsys):
    paths_to_attach = [tmp_path / name for name in ("first.pdf", "second.pdf")]
    for path in paths_to_attach:
        with path.open("wb") as handle:
            handle.truncate(5 * 1024 * 1024 + 1)
    with pytest.raises(SystemExit) as rejected:
        _save_attachments(tmp_path, attachment_workspace, paths_to_attach)
    assert rejected.value.code == 2
    assert "附件总大小超过限制" in capsys.readouterr().err


@pytest.mark.parametrize("field", ["extra_attachments_json", "extra_attachments"])
def test_web_patch_refuses_attachment_paths(workbench, attachment_workspace, field):
    db_path, oid = attachment_workspace
    attachments = [{"kind": "file", "status": "attached", "path": ".local/m1/portfolio.pdf"}]
    value = json.dumps(attachments) if field.endswith("_json") else attachments
    with workbench(db_path) as port:
        status, _, response = request(port, "PATCH", f"/api/materials/{oid}", {field: value})
    assert status == 400 and "read-only" in response["error"]
    with JobFlowDB(db_path) as db:
        assert db.get_material(oid)["extra_attachments"] == []


@pytest.fixture
def proof_board(tmp_path):
    db_path = tmp_path / "jobs.db"
    with JobFlowDB(db_path) as db:
        oid = seed(db, "official", "portal", "Proof fixture")
        entries = []
        for extension, content in ((".png", PNG), (".jpg", JPEG)):
            file = make_proof_path(db, oid, "screenshot", extension)
            file.write_bytes(content)
            entries.append(image_proof(db, oid, file, channel="portal", kind="portal_prefill", label="Screenshot"))
        legacy = make_proof_path(db, oid, "screenshot", ".webp")
        legacy.write_bytes(WEBP)
        legacy.chmod(0o600)
        entries.append({"proof_id": legacy.stem, "kind": "portal_prefill",
                        "relative_path": f"{oid}/{legacy.name}"})
        db.record_application(oid, applied_channel="portal", proofs=entries)
    return db_path, oid, entries


def test_proof_images_serve_without_exposing_disk_paths(tmp_path, workbench, proof_board):
    db_path, oid, entries = proof_board
    root = tmp_path / "proofs"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / oid).stat().st_mode) == 0o700
    with workbench(db_path) as port:
        status, _, applications = request(port, "GET", "/api/applications")
        assert status == 200
        application, = applications
        assert "proofs_json" not in application
        assert len(application["proofs"]) == len(entries)
        for proof, preview, (_, media_type, content) in zip(entries, application["proofs"], PROOF_IMAGES):
            assert stat.S_IMODE((root / proof["relative_path"]).stat().st_mode) == 0o600
            assert "relative_path" not in preview
            assert preview["image_url"] == f"/api/files/proof/{oid}/{proof['proof_id']}"
            status, headers, body = request(port, "GET", preview["image_url"])
            assert status == 200 and body == content
            assert {key: headers[key] for key in (
                "Content-Type", "Cache-Control", "Referrer-Policy", "X-Content-Type-Options",
            )} == {"Content-Type": media_type, "Cache-Control": "no-store",
                   "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}


def test_proof_endpoint_rejects_unsafe_entries(tmp_path, workbench, proof_board):
    db_path, oid, entries = proof_board
    root = tmp_path / "proofs"
    png_path = root / entries[0]["relative_path"]
    non_image = root / oid / "readme.txt"
    non_image.write_text("synthetic text")
    non_image.chmod(0o600)
    invalid_png = root / oid / "invalid.png"
    invalid_png.write_bytes(b"synthetic text instead of a PNG")
    invalid_png.chmod(0o600)
    symlink = root / oid / "linked.png"
    symlink.symlink_to(png_path)
    linked_dir = root / "linked"
    linked_dir.symlink_to(png_path.parent, target_is_directory=True)
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    outside.chmod(0o600)
    loose_permissions = root / oid / "loose.png"
    loose_permissions.write_bytes(PNG)
    loose_permissions.chmod(0o644)
    invalid = {
        "file-type": non_image.relative_to(root).as_posix(),
        "invalid-png": invalid_png.relative_to(root).as_posix(),
        "symlink": symlink.relative_to(root).as_posix(),
        "symlink-directory": f"linked/{png_path.name}",
        "traversal": "../outside.png",
        "absolute": str(outside),
        "permissions": loose_permissions.relative_to(root).as_posix(),
    }
    with JobFlowDB(db_path) as db:
        for proof_id, relative in invalid.items():
            assert db.append_application_proof(oid, {
                "proof_id": proof_id, "kind": "portal_prefill", "media_type": "image/png", "relative_path": relative,
            })
    with workbench(db_path) as port:
        for proof_id in (*invalid, "unknown", "%2e%2e"):
            status, headers, response = request(port, "GET", f"/api/files/proof/{oid}/{proof_id}")
            assert status == 404, proof_id
            assert headers["Content-Type"].startswith("application/json")
            assert "error" in response


def test_demo_proof_request_short_circuits_before_opening_database(workbench, proof_board, monkeypatch):
    db_path, oid, entries = proof_board
    with workbench(db_path, demo_mode=True) as port:
        status, _, applications = request(port, "GET", "/api/applications")
        assert status == 200
        assert all(proof["image_url"] == "" for proof in applications[0]["proofs"])
        open_db = Mock(side_effect=AssertionError("Demo tried to look up the live proof"))
        with monkeypatch.context() as patch:
            patch.setattr(server, "JobFlowDB", open_db)
            status, _, _ = request(port, "GET", f"/api/files/proof/{oid}/{entries[0]['proof_id']}")
        assert status == 404
        open_db.assert_not_called()


@pytest.fixture
def approval_board(tmp_path):
    db_path = tmp_path / "jobs.db"
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4\nsynthetic")
    with JobFlowDB(db_path) as db:
        incomplete = seed(db, "xhs", "email", "Missing resume fixture", apply_target="jobs@example.org")
        ready = seed(db, "xhs", "email", "Ready fixture", apply_target="jobs@example.org")
        material = {"channel_type": "email", "email_to": "jobs@example.org",
                    "email_subject": "Application", "email_body": "Please find my resume attached."}
        db.upsert_material(incomplete, material)
        db.upsert_material(ready, {**material, "resume_pdf_path": str(pdf)})
    return db_path, incomplete, ready


@pytest.mark.parametrize("method, action, payload", [
    ("POST", "/approve", {"approved": True}),
    ("PATCH", "", {"review_status": "approved"}),
])
def test_review_endpoints_enforce_live_material_readiness(workbench, approval_board, method, action, payload):
    db_path, incomplete, ready = approval_board
    with workbench(db_path) as port:
        status, _, denied = request(port, method, f"/api/materials/{incomplete}{action}", payload)
        assert status == 400 and any("PDF" in error for error in denied["errors"])
        status, _, approved = request(port, method, f"/api/materials/{ready}{action}", payload)
        assert status == 200 and approved["review_status"] == "approved"
    with JobFlowDB(db_path) as db:
        assert db.get_material(incomplete)["review_status"] == "draft"
        assert db.get_material(ready)["review_status"] == "approved"


def test_bulk_approval_partially_skips_incomplete_materials(workbench, approval_board):
    db_path, incomplete, ready = approval_board
    with workbench(db_path) as port:
        status, _, result = request(port, "POST", "/api/materials/bulk-approve", {
            "opportunity_ids": [ready, incomplete],
        })
    assert status == 200 and result["approved"] == [ready]
    skipped, = result["skipped"]
    assert skipped["opportunity_id"] == incomplete
    assert any("PDF" in error for error in skipped["errors"])
    with JobFlowDB(db_path) as db:
        assert db.get_material(incomplete)["review_status"] == "draft"
        assert db.get_material(ready)["review_status"] == "approved"


def test_unapprove_does_not_require_a_complete_material(workbench, approval_board):
    db_path, incomplete, _ = approval_board
    with JobFlowDB(db_path) as db:
        db.set_material_review_status(incomplete, "approved")
    with workbench(db_path) as port:
        status, _, result = request(port, "POST", f"/api/materials/{incomplete}/approve", {"approved": False})
    assert status == 200 and result["review_status"] == "draft"
    with JobFlowDB(db_path) as db:
        assert db.get_material(incomplete)["review_status"] == "draft"


@pytest.mark.parametrize("route, custom_mail_path", [
    pytest.param("mail/verify", False, id="verify-default-path"),
    pytest.param("mail/verify", True, id="verify-custom-path"),
    pytest.param("probe", True, id="probe"),
    pytest.param("mail", True, id="save-mail"),
    pytest.param("mail/open-guide", True, id="open-mail-guide"),
])
def test_slow_auth_io_does_not_block_workbench_writes(tmp_path, monkeypatch, workbench, route, custom_mail_path):
    db_path = tmp_path / "jobs.db"
    with JobFlowDB(db_path) as db:
        oid = seed(db, "xhs", "email", "Concurrent write fixture")
    entered, release = Event(), Event()

    def wait_for_release():
        entered.set()
        assert release.wait(6), "Test did not release the simulated authorization call"

    def slow_mail(*args, **kwargs):
        wait_for_release()
        return MAIL_VERIFICATION

    def slow_browser(*args, **kwargs):
        wait_for_release()
        return {"status": "success", "platforms": {"boss": {"logged_in": True}}}

    payload = {}
    if route in {"mail/verify", "mail"}:
        monkeypatch.setattr(auth, "verify_mail_account", slow_mail)
        if route == "mail/verify":
            email_delivery.write_mail_env(email_delivery.MailAccountConfig(
                "163", "sample@163.com", "synthetic-auth-code",
            ), path=tmp_path / "mail.env")
        else:
            payload = {"provider": "163", "address": "sample@163.com", "auth_code": "synthetic-auth-code"}
    else:
        monkeypatch.setattr(auth, "run_ego_script", slow_browser)
        if route == "mail/open-guide":
            payload = {"provider": "163"}
    with workbench(db_path, custom_mail_path=custom_mail_path) as port, ThreadPoolExecutor(max_workers=1) as worker:
        authorization = worker.submit(request, port, "POST", f"/api/auth/{route}", payload)
        try:
            assert entered.wait(2), "Authorization did not reach the simulated I/O"
            before = monotonic()
            status, _, result = request(port, "POST", f"/api/opportunities/{oid}/status", {"status": "queued"})
            assert monotonic() - before < 0.5
            assert status == 200 and result["status"] == "queued"
        finally:
            release.set()
        status, _, result = authorization.result(timeout=2)
        if route == "probe":
            assert status == 202 and result["started"] is True
            deadline = monotonic() + 2
            while True:
                status, _, report = request(port, "GET", "/api/auth/status")
                assert status == 200
                if not report["probing"]:
                    break
                assert monotonic() < deadline, "Authorization probe failed to finish"
                sleep(0.01)
            assert report["platforms"]["boss"]["status"] == "ready"
        elif route == "mail/open-guide":
            assert status == 200 and result["status"] == "success"
        else:
            assert status == 200 and result["ok"] is True


@pytest.mark.parametrize("legacy_device_in_fingerprint", [False, True], ids=["v3-cache", "legacy-cache"])
def test_verified_mail_cache_survives_device_change(
    tmp_path, monkeypatch, workbench, legacy_device_in_fingerprint,
):
    db_path = tmp_path / "jobs.db"
    mail_path = tmp_path / "mail.env"
    email_delivery.write_mail_env(email_delivery.MailAccountConfig(
        "163", "sample@163.com", "synthetic-auth-code",
    ), path=mail_path)
    verify = Mock(return_value=MAIL_VERIFICATION)
    monkeypatch.setattr(auth, "verify_mail_account", verify)
    actual_stat = Path.stat

    def stat_with_new_device(path, *args, **kwargs):
        info = actual_stat(path, *args, **kwargs)
        if path != mail_path:
            return info
        fields = ("st_mode", "st_ino", "st_mtime_ns", "st_ctime_ns", "st_size")
        return SimpleNamespace(st_dev=info.st_dev + 1, **{field: getattr(info, field) for field in fields})

    with workbench(db_path) as port:
        status, _, result = request(port, "POST", "/api/auth/mail/verify", {})
        assert status == 200 and result["ok"] is True
        assert result["verified_at"]
        with JobFlowDB(db_path) as db:
            cache = json.loads(db.get_meta(MAIL_META))
            assert len(cache["file_version"]) == 4
            if legacy_device_in_fingerprint:
                cache["file_version"].insert(0, mail_path.stat().st_dev)
                db.set_meta(MAIL_META, json.dumps(cache))
            before = db.get_meta(MAIL_META)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "stat", stat_with_new_device)
            status, _, report = request(port, "GET", "/api/auth/status")
        assert status == 200 and report["mail"]["ready"] is True
        assert report["mail"]["verified_at"] == result["verified_at"]
    verify.assert_called_once()
    with JobFlowDB(db_path) as db:
        assert db.get_meta(MAIL_META) == before


def test_repo_public_files_contain_no_personal_paths():
    root = Path(__file__).resolve().parents[1]
    # Include pending release files before they are staged. Scope enumeration to
    # public sources and docs so private profiles and resume builds are never read.
    release_paths = (
        "*.md", ".gitignore", "bootstrap.py", "requirements.txt", "pytest.ini",
        "config/", "docs/", "jobflow/", "skills/", "tests/",
        "resume/.gitignore", "resume/Makefile", "resume/example.tex", "resume/template.tex",
        "resume/README.md", "resume/scripts/", "resume/tests/",
    )
    listing = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", *release_paths],
        cwd=root,
    )
    personal_path = re.compile(
        rb"/Users/(?!example/)[a-zA-Z0-9._-]+/|c:[\\]+Users[\\]+", re.IGNORECASE,
    )
    matches = []
    public_dirs = {"config", "docs", "jobflow", "skills", "tests"}
    for name in sorted(set(os.fsdecode(listing).split("\0")) - {""}):
        path = Path(name)
        if len(path.parts) > 1 and not (
            path.parts[0] in public_dirs
            or (path.parts[0] == "resume" and (
                name in release_paths or path.parts[1] in {"scripts", "tests"}
            ))
        ):
            continue
        if any(part.startswith(".") for part in path.parts[:-1]):
            continue
        file = root / path
        if file.is_symlink() or any(parent.is_symlink() for parent in file.parents if parent != root):
            continue
        if file.is_file() and personal_path.search(file.read_bytes()):
            matches.append(name)
    assert not matches, "Personal paths in public files: " + ", ".join(matches)
    author_private = re.compile(
        r"上述两份报告的口试|在读证明及|历史简历页眉地点字段|本轮没有新增|联邦|"
        r"需在 S(?:\\d\+|\d+)|属于个人历史过渡底仓|目前非常活跃"
    )
    overview = (root / "jobflow/web/profile_overview.py").read_text(encoding="utf-8")
    assert not author_private.search(overview), "Author-specific rules in profile_overview.py"


@pytest.fixture
def socks_proxy_environment(monkeypatch):
    for key in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.upper(), raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:7890")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")


def test_httpx_socks_keeps_native_no_proxy(socks_proxy_environment):
    with _build_httpx_client(httpx.Headers()) as client:
        direct = client._transport_for_url(httpx.URL("http://localhost:8787"))
        assert direct is client._transport
        assert client._transport_for_url(httpx.URL("http://127.0.0.1:8787")) is direct
        assert client._transport_for_url(httpx.URL("https://jobs.example.org")) is not direct


def test_httpx_missing_socksio_provides_install_hint(socks_proxy_environment, monkeypatch):
    monkeypatch.setitem(sys.modules, "socksio", None)
    with pytest.raises(RuntimeError, match=r"SOCKS.*socksio.*bootstrap\.py --upgrade"):
        _build_httpx_client(httpx.Headers())

    # With no URL requiring the proxy, HTTPX doesn't import the optional extra.
    monkeypatch.setenv("NO_PROXY", "*")
    with _build_httpx_client(httpx.Headers()) as client:
        assert client._transport_for_url(httpx.URL("https://jobs.example.org")) is client._transport


def _replace_os_open_with_wrapper(monkeypatch):
    """Simulate hosts (e.g. sandbox shims) where os.open is a wrapper, not posix.open."""
    import posix

    if getattr(posix, "open", None) not in os.supports_dir_fd:
        pytest.skip("platform lacks dir_fd support")

    def wrapped(*args, **kwargs):
        return posix.open(*args, **kwargs)

    monkeypatch.setattr(os, "open", wrapped)


@pytest.mark.skipif(os.name != "posix", reason="POSIX dir_fd semantics")
def test_dir_fd_detection_accepts_wrapped_os_open(monkeypatch):
    _replace_os_open_with_wrapper(monkeypatch)
    assert os.open not in os.supports_dir_fd
    from jobflow.web import profile_overview

    assert materials._supports_dir_fd_open() is True
    assert profile_overview._supports_dir_fd_open() is True


@pytest.mark.skipif(os.name != "posix", reason="POSIX dir_fd semantics")
def test_confined_file_read_works_where_os_open_is_wrapper(tmp_path, monkeypatch):
    _replace_os_open_with_wrapper(monkeypatch)
    from jobflow.web import profile_overview

    root = tmp_path.resolve() / "m1"
    root.mkdir()
    (root / "experience.md").write_text("# 经历\n", encoding="utf-8")
    with profile_overview.open_confined_file(root, Path("experience.md")) as (source, info):
        assert source.read().decode("utf-8") == "# 经历\n"
        assert stat.S_ISREG(info.st_mode)
    (root / "linked.md").symlink_to(root / "experience.md")
    with pytest.raises((PermissionError, OSError)):
        with profile_overview.open_confined_file(root, Path("linked.md")):
            pass
