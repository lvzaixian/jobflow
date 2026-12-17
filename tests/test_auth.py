from __future__ import annotations

from datetime import datetime
import imaplib
import json
import os
from pathlib import Path
import smtplib
import stat
import subprocess
from unittest.mock import Mock

import pytest

from jobflow import auth, cli
from jobflow.db import JobFlowDB
from jobflow.delivery import email_delivery as mail
from jobflow.m3 import materials
from jobflow.safety import SafetyGuard

from .test_m4_email_delivery import mock_imap
from .test_web_api import request, running_server


SECRET = "synthetic-regression-mail-secret"
MAIL_META = "auth.mail_verified"


def assert_no_mail_secret(payload, secret=SECRET):
    serialized = json.dumps(payload, ensure_ascii=False).casefold()
    assert "auth_code" not in serialized
    assert secret.casefold() not in serialized


@pytest.fixture(autouse=True)
def isolated_auth(tmp_path, monkeypatch):
    def unexpected_external_call(*args, **kwargs):
        pytest.fail("Authorization test attempted to contact an external service")

    monkeypatch.setattr(auth, "MAIL_ENV_PATH", tmp_path / "mail.env")
    monkeypatch.setattr(materials, "PROFILE_PATH", tmp_path / "profile.md")
    monkeypatch.setattr(auth, "check_gmail_cli", lambda: {"available": False})
    monkeypatch.setattr(auth, "run_ego_script", unexpected_external_call)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", unexpected_external_call)
    monkeypatch.setattr(mail.imaplib, "IMAP4_SSL", unexpected_external_call)


@pytest.fixture
def db(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as database:
        yield database


@pytest.fixture
def account():
    return mail.MailAccountConfig("163", "demo@163.com", SECRET, from_name="林小岚")


@pytest.fixture
def mail_clients(monkeypatch):
    # Keep registration of the RFC 2971 extension local to this test.
    monkeypatch.setattr(imaplib, "Commands", imaplib.Commands.copy())
    imap, _ = mock_imap([
        br'(\HasNoChildren \Drafts) "/" "My Drafts"',
        br'(\HasNoChildren \Sent) "/" "My Sent"',
    ])
    return Mock(), imap


def test_m1_four_column_facts_and_legacy_fields(tmp_path):
    profile = tmp_path / "profile.md"
    profile.write_text(
        """## 基础事实
| 编号 | 事实 | 来源 | 状态 |
| --- | --- | --- | --- |
| F001 | 姓名：林小岚 | S001 | 已核实 |
| F003 | 求职邮箱：demo@163.com | S002 | 已核实 |
| F010 | 本科学校：测试大学 | S003 | 已核实 |
| 本科专业 | 统计学 |
联系电话：0123456
预计毕业时间: 2028 年
""",
        encoding="utf-8",
    )
    assert materials.load_m1_profile_fields(profile) == {
        "name": "林小岚", "email": "demo@163.com", "school": "测试大学",
        "major": "统计学", "phone": "0123456", "graduation": "2028 年",
    }


@pytest.mark.parametrize("heading", ["来源登记", "照片入口", "重要缺口与使用边界"])
def test_m1_ignores_non_fact_sections(tmp_path, heading):
    profile = tmp_path / "profile.md"
    profile.write_text(
        f"## {heading}\n| F003 | 求职邮箱：ignored@example.org | S001 | 待核实 |\n"
        "| 本科学校 | 应忽略大学 |\n联系电话：0000000\n"
        "## 基础事实\n| F001 | 中文姓名：林小岚 | S002 | 已核实 |\n",
        encoding="utf-8",
    )
    assert materials.load_m1_profile_fields(profile) == {"name": "林小岚"}


@pytest.mark.parametrize(("address", "provider"), [
    ("demo@163.com", "163"),
    ("demo@126.com", "126"),
    ("demo@qq.com", "qq"),
    ("demo@foxmail.com", "qq"),
    ("demo@GMAIL.COM", "gmail"),
    ("demo@example.org", "custom"),
    ("demo@@163.com", ""),
])
def test_infer_mail_provider(address, provider):
    assert mail.infer_mail_provider(address) == provider


def test_write_mail_env_replaces_existing_file_atomically(tmp_path, account, monkeypatch):
    path = tmp_path / "mail.env"
    path.write_text("old contents", encoding="utf-8")
    path.chmod(0o644)
    real_replace = os.replace

    def replace(source, destination):
        source = Path(source)
        assert source != path and source.parent == path.parent
        assert destination == path
        assert path.read_text(encoding="utf-8") == "old contents"
        assert stat.S_IMODE(source.stat().st_mode) == 0o600
        assert mail.load_mail_account(source).auth_code == SECRET
        real_replace(source, destination)

    replacement = Mock(side_effect=replace)
    with monkeypatch.context() as patch:
        patch.setattr(mail.os, "replace", replacement)
        assert mail.write_mail_env(account, path=path) == path

    replacement.assert_called_once()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert mail.load_mail_account(path).address == account.address
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("character", ["\r", "\n", "\x00"], ids=["CR", "LF", "NUL"])
def test_write_mail_env_rejects_control_character_injection(tmp_path, account, character):
    path = tmp_path / "mail.env"
    # Bypass the frozen config's validation to exercise the writer's own checks.
    injected = f"{SECRET}{character}SMTP_HOST=invalid.example"
    with pytest.raises(ValueError):
        mail.MailAccountConfig(account.provider, account.address, injected)
    object.__setattr__(account, "auth_code", injected)
    with pytest.raises(ValueError, match="换行或空字符") as error:
        mail.write_mail_env(account, path=path)
    assert SECRET not in str(error.value)
    assert list(tmp_path.iterdir()) == []


def test_verify_mail_account_uses_netease_id_before_folder_lookup(account, mail_clients):
    smtp, imap = mail_clients
    result = mail.verify_mail_account(account, smtp_cls=smtp, imap_cls=imap)
    assert result == {
        "ok": True, "smtp_ok": True, "imap_ok": True, "draft_folder": "My Drafts",
        "sent_folder": "My Sent", "error": "",
    }
    assert_no_mail_secret(result)
    assert smtp.call_args.args == ("smtp.163.com", 465)
    assert imap.call_args.args == ("imap.163.com", 993)
    smtp.return_value.login.assert_called_once_with(account.address, SECRET)
    smtp.return_value.quit.assert_called_once_with()
    client = imap.return_value
    client.login.assert_called_once_with(account.address, SECRET)
    command, identity = client._simple_command.call_args.args
    assert command == "ID" and '"name" "jobflow"' in identity
    assert [call[0] for call in client.method_calls] == [
        "login", "_simple_command", "list", "list", "logout",
    ]


@pytest.mark.parametrize("failure", ["smtp-login", "imap-login", "imap-id", "imap-folders"])
def test_verify_mail_account_redacts_failure_diagnostics(account, mail_clients, failure):
    smtp, imap = mail_clients
    client = imap.return_value
    if failure == "smtp-login":
        smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, SECRET.encode())
    elif failure == "imap-login":
        client.login.side_effect = imaplib.IMAP4.error(SECRET)
    elif failure == "imap-id":
        client._simple_command.return_value = "NO", [SECRET.encode()]
    else:
        client.list.return_value = "OK", [br'(\HasNoChildren \Drafts) "/" "My Drafts"']

    result = mail.verify_mail_account(account, smtp_cls=smtp, imap_cls=imap)
    assert result["ok"] is False
    assert result["smtp_ok"] is (failure != "smtp-login")
    assert result["imap_ok"] is (failure not in {"imap-login", "imap-id"})
    assert {
        "smtp-login": "SMTP 登录失败", "imap-login": "IMAP 检查失败",
        "imap-id": "IMAP 检查失败", "imap-folders": "IMAP 未找到草稿箱或已发送目录",
    }[failure] in result["error"]
    assert_no_mail_secret(result)
    smtp.return_value.quit.assert_called_once_with()
    client.logout.assert_called_once_with()
    if failure in {"imap-login", "imap-id"}:
        client.list.assert_not_called()


def test_save_and_verify_mail_preserves_previous_config_on_failure(db, tmp_path, account, mail_clients):
    path = mail.write_mail_env(account, path=tmp_path / "mail.env")
    original = path.read_bytes()
    inode = path.stat().st_ino
    db.set_meta(MAIL_META, '{"verified":true}')
    smtp, imap = mail_clients
    new_secret = SECRET + "-replacement"
    smtp.return_value.login.side_effect = smtplib.SMTPAuthenticationError(535, new_secret.encode())

    result = auth.save_and_verify_mail(
        db, provider="qq", address="replacement@qq.com", auth_code=new_secret,
        mail_env_path=path, smtp_cls=smtp, imap_cls=imap,
    )

    assert result["ok"] is result["saved"] is False
    assert "SMTP 登录失败" in result["error"]
    assert path.read_bytes() == original and path.stat().st_ino == inode
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert db.get_meta(MAIL_META) == '{"verified":true}'
    assert_no_mail_secret(result, new_secret)
    assert_no_mail_secret(json.loads(db.get_meta(MAIL_META)))


def test_save_and_verify_mail_replaces_config_and_caches_redacted_status(
    db, tmp_path, account, mail_clients,
):
    path = mail.write_mail_env(
        mail.MailAccountConfig("qq", "old@qq.com", "synthetic-old-code"), path=tmp_path / "mail.env",
    )
    smtp, imap = mail_clients
    imap.return_value.list.return_value = "OK", [
        f'(\\Drafts) "/" "Drafts {SECRET}"'.encode(), br'(\Sent) "/" "My Sent"',
    ]
    with path.open("rb") as previous:
        result = auth.save_and_verify_mail(
            db, provider="", address=account.address, auth_code=SECRET, from_name=account.from_name,
            mail_env_path=path, smtp_cls=smtp, imap_cls=imap,
        )
        # An open descriptor still sees the old file after an atomic replacement.
        assert b"old@qq.com" in previous.read()
        assert os.fstat(previous.fileno()).st_ino != path.stat().st_ino

    assert result["ok"] is result["saved"] is True
    assert result["provider"] == "163" and result["address"] == account.address
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert mail.load_mail_account(path).auth_code == SECRET
    cached = json.loads(db.get_meta(MAIL_META))
    assert cached["verified"] is True
    assert cached["smtp_ok"] is cached["imap_ok"] is True
    assert cached["draft_folder"] == result["draft_folder"] == "Drafts [redacted]"
    assert cached["sent_folder"] == result["sent_folder"] == "My Sent"
    assert datetime.fromisoformat(cached["verified_at"]).tzinfo is not None
    assert cached["verified_at"] == result["verified_at"]
    assert_no_mail_secret(result)
    assert_no_mail_secret(cached)
    status = auth.get_auth_status(db, mail_env_path=path)
    assert status["mail"]["ready"] is True
    assert status["mail"]["verified_at"] == cached["verified_at"]
    assert_no_mail_secret(status)


def test_prepare_browser_auth_hands_off_without_clearing_cooldown(db):
    guard = SafetyGuard(db)
    expired = guard.set_cooldown("boss", "auth_expired")
    runner = Mock(return_value={"status": "handoff_waiting", "platforms": {"boss": {"logged_in": False}}})
    result = auth.prepare_browser_auth(db, ["boss"], runner=runner)
    runner.assert_called_once_with("auth_session", {"action": "prepare", "platforms": ["boss"], "portal_url": ""})
    assert result["status"] == "handoff_waiting" and result["guidance"]
    assert guard.check_cooldown("boss") == expired
    assert db.get_meta("auth.platform:boss") == ""


def test_resume_browser_auth_clears_only_expired_auth_after_login(db):
    guard = SafetyGuard(db)
    guard.set_cooldown("boss", "auth_expired")
    risk = guard.set_cooldown("xhs", "paused_risk")
    still_logged_out = guard.set_cooldown("shixiseng", "auth_expired")
    runner = Mock(return_value={
        "status": "still_needs_login",
        "platforms": {
            "boss": {"logged_in": True, "auto_greeting_disabled": True},
            "xhs": {"logged_in": True},
            "shixiseng": {"logged_in": False},
        },
    })

    result = auth.resume_browser_auth(db, ["all"], runner=runner)
    runner.assert_called_once_with("auth_session", {
        "action": "resume", "platforms": ["boss", "xhs", "shixiseng"], "portal_url": "",
        "resume_handed_off": True, "disable_boss_auto_greeting": True,
    })
    platforms = result["platforms"]
    assert platforms["boss"]["cooldown_cleared"] is True
    assert platforms["xhs"]["cooldown_cleared"] is platforms["shixiseng"]["cooldown_cleared"] is False
    assert guard.check_cooldown("boss") is None
    assert guard.check_cooldown("xhs") == risk
    assert guard.check_cooldown("shixiseng") == still_logged_out
    assert db.get_meta("auth.platform:shixiseng") == ""
    cached = json.loads(db.get_meta("auth.platform:boss"))
    assert cached["logged_in"] is cached["auto_greeting_disabled"] is True
    assert datetime.fromisoformat(cached["last_verified_at"]).tzinfo is not None
    assert cached["last_verified_at"] == platforms["boss"]["last_verified_at"]
    status = auth.get_auth_status(db)["platforms"]
    assert status["boss"]["status"] == "ready"
    assert status["boss"]["auto_greeting_disabled"] is True
    assert status["boss"]["last_verified_at"] == cached["last_verified_at"]
    assert status["xhs"]["status"] == "cooldown_risk"
    assert status["shixiseng"]["status"] == "needs_login"


def test_resume_browser_auth_preserves_risk_written_between_check_and_delete(db, monkeypatch):
    SafetyGuard(db).set_cooldown("boss", "auth_expired")
    original_check = SafetyGuard.check_cooldown
    replacement = None

    def check_then_replace(guard, platform):
        nonlocal replacement
        observed = original_check(guard, platform)
        assert observed["reason"] == "auth_expired"
        # Reproduce the interleaving with a separate connection and no timing dependency.
        with JobFlowDB(db.db_path) as concurrent:
            replacement = SafetyGuard(concurrent).set_cooldown(platform, "paused_risk")
        return observed

    runner = Mock(return_value={"status": "success", "platforms": {"boss": {"logged_in": True}}})
    with monkeypatch.context() as patch:
        patch.setattr(SafetyGuard, "check_cooldown", check_then_replace)
        result = auth.resume_browser_auth(db, ["boss"], runner=runner)

    assert result["platforms"]["boss"]["cooldown_cleared"] is False
    assert replacement is not None and original_check(SafetyGuard(db), "boss") == replacement


def test_demo_auth_status_ignores_live_checks_and_local_config(db, tmp_path, account, monkeypatch):
    path = mail.write_mail_env(account, path=tmp_path / "mail.env")
    SafetyGuard(db).set_cooldown("boss", "paused_risk")
    touches = Mock(side_effect=AssertionError("Demo mode attempted to read local auth state"))
    monkeypatch.setattr(auth, "load_mail_account", touches)
    monkeypatch.setattr(auth, "load_m1_profile_fields", touches)
    monkeypatch.setattr(auth, "verify_mail_account", touches)
    monkeypatch.setattr(auth, "check_gmail_cli", touches)
    real_stat = Path.stat

    def check_stat(candidate, *args, **kwargs):
        assert candidate != path, "Demo mode inspected mail.env"
        return real_stat(candidate, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", check_stat)
        status = auth.get_auth_status(db, demo_mode=True, check_browser=True, check_mail_live=True)

    touches.assert_not_called()
    assert status["demo_mode"] is True
    assert status["ego_browser"]["installed"] is False
    assert status["mail"]["configured"] is status["mail"]["ready"] is False
    assert status["mail"]["address"] == ""
    assert status["platforms"]["boss"]["status"] == "ready"
    assert status["platforms"]["boss"]["cooldown"] is None
    assert_no_mail_secret(status)


def assert_guide_steps(guide):
    steps = guide["steps"]
    assert isinstance(steps, list) and steps
    assert all(isinstance(step, str) and step.strip() for step in steps)


@pytest.mark.parametrize(("provider", "url", "step_text"), [
    ("163", "https://mail.163.com/", "网易邮箱"),
    ("qq", "https://wx.mail.qq.com/", "QQ 邮箱"),
    ("custom", "", "SMTP SSL"),
])
def test_open_mail_auth_guide_returns_provider_specific_steps(provider, url, step_text):
    runner = Mock(return_value={"status": "success", "url": url, "space_name": "Mock mail"})
    guide = auth.open_mail_auth_guide(provider, runner=runner)
    assert guide["provider"] == provider and guide["url"] == url
    assert_guide_steps(guide)
    assert any(step_text in step for step in guide["steps"])
    if provider == "custom":
        assert guide["status"] == "manual_setup"
        runner.assert_not_called()
    else:
        assert guide["status"] == "success"
        runner.assert_called_once_with("auth_session", {
            "action": "open_mail_guide", "provider": provider, "resume_handed_off": True,
        })


def test_cli_auth_status_json(tmp_path, account, capsys):
    mail.write_mail_env(account, path=tmp_path / "mail.env")
    assert cli.main([
        "--db", str(tmp_path / "cli.db"), "--m0", str(tmp_path / "intent.yaml"),
        "auth", "status", "--json",
    ]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    result = json.loads(captured.out)
    assert result["demo_mode"] is False and result["mail"]["configured"] is True
    assert result["mail"]["address"] == account.address
    assert_no_mail_secret(result)


@pytest.fixture
def auth_server(tmp_path):
    def start(demo_mode):
        return running_server(
            tmp_path / "web.db", tmp_path / "outputs", demo_mode=demo_mode,
            m0_path=tmp_path / "intent.yaml", mail_env_path=tmp_path / "mail.env",
            profile_paths={
                "profile_path": tmp_path / "profile.md", "m1_dir": tmp_path / "m1",
                "resume_content_path": tmp_path / "content.tex", "resume_photo_path": tmp_path / "photo.jpg",
            },
        )

    return start


def test_web_auth_summary_and_same_origin_status(auth_server, tmp_path, account):
    mail.write_mail_env(account, path=tmp_path / "mail.env")
    with auth_server(False) as port:
        code, _, summary = request(port, "GET", "/api/summary")
        assert code == 200
        assert summary["auth_summary"]["mail_address"] == account.address
        assert summary["auth_summary"]["mail_provider"] == "163"
        assert summary["auth_summary"]["mail_ready"] is False
        assert_no_mail_secret(summary)

        code, _, result = request(
            port, "GET", "/api/auth/status", headers={"Origin": f"http://127.0.0.1:{port}"},
        )
        assert code == 200
        assert result["mail"]["configured"] is True and result["mail"]["address"] == account.address
        assert_no_mail_secret(result)

        code, _, denied = request(
            port, "GET", "/api/auth/status", headers={"Origin": "https://cross-origin.example"},
        )
        assert code == 403
        assert_no_mail_secret(denied)
        assert account.address not in json.dumps(denied)


@pytest.mark.parametrize("demo_mode", [True, False], ids=["demo", "isolated-real"])
def test_web_auth_mail_rejects_demo_or_invalid_input(auth_server, tmp_path, account, demo_mode):
    payload = {
        "provider": "163", "address": account.address if demo_mode else "invalid-address",
        "auth_code": SECRET,
    }
    with auth_server(demo_mode) as port:
        code, _, result = request(port, "POST", "/api/auth/mail", payload)
    if demo_mode:
        assert code == 400 and "演示模式" in result["error"]
    else:
        assert code == 200
        assert result["ok"] is result["saved"] is False and "邮箱配置无效" in result["error"]
    assert_no_mail_secret(result)
    assert not (tmp_path / "mail.env").exists()
    with JobFlowDB(tmp_path / "web.db") as database:
        assert database.get_meta(MAIL_META) == ""


@pytest.mark.parametrize("demo_mode", [True, False], ids=["demo", "isolated-real"])
def test_web_auth_mail_open_guide(auth_server, monkeypatch, demo_mode):
    runner = Mock(return_value={"status": "success", "url": "https://mail.163.com/"})
    monkeypatch.setattr(auth, "run_ego_script", runner)
    with auth_server(demo_mode) as port:
        code, _, guide = request(port, "POST", "/api/auth/mail/open-guide", {"provider": "163"})

    assert code == 200 and guide["provider"] == "163"
    assert_guide_steps(guide)
    assert_no_mail_secret(guide)
    if demo_mode:
        assert guide["status"] == "demo" and guide["url"] == ""
        runner.assert_not_called()
    else:
        assert guide["status"] == "success" and guide["url"] == "https://mail.163.com/"
        runner.assert_called_once_with("auth_session", {
            "action": "open_mail_guide", "provider": "163", "resume_handed_off": True,
        })


def test_auth_session_javascript_syntax(tmp_path):
    scripts = Path(__file__).resolve().parents[1] / "jobflow" / "scripts"
    shared = (scripts / "_shared.mjs").read_text(encoding="utf-8")
    session = (scripts / "auth_session.mjs").read_text(encoding="utf-8")
    combined = tmp_path / "auth_session.mjs"
    combined.write_text(f"{shared.rstrip()}\n\n{session}", encoding="utf-8")
    completed = subprocess.run(["node", "--check", str(combined)], capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(("provider", "url"), [
    ("163", "https://mail.163.com/"),
    ("gmail", "https://myaccount.google.com/apppasswords"),
])
def test_open_mail_guide_without_ego_returns_manual_link(monkeypatch, provider, url):
    monkeypatch.setattr(auth.shutil, "which", lambda _: None)
    guide = auth.open_mail_auth_guide(provider)
    assert guide["status"] == "manual_setup"
    assert guide["url"] == url
    assert_guide_steps(guide)


def test_day0_optional_mail_and_disabled_browser_have_no_attention(db, tmp_path):
    from jobflow.m0 import M0Config

    m0 = M0Config()
    m0.collect.channels["boss"]["enabled"] = False
    db.set_meta("auth.platform:boss", '{"logged_in":false}')
    result = auth.get_auth_status(db, m0, mail_env_path=tmp_path / "mail.env",
                                  profile_md_path=tmp_path / "profile.md")
    assert result["mail"]["state"] == "needs_setup"
    assert result["attention_count"] == 0
    assert result["total_count"] == 3
    assert result["ready_count"] == 0


def test_non_posix_mail_readiness_ignores_unix_mode_bits(db, tmp_path, account, monkeypatch):
    from types import SimpleNamespace

    mail_path = tmp_path / "mail.env"
    mail.write_mail_env(account, path=mail_path)
    mail_path.chmod(0o644)
    monkeypatch.setattr(auth, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(auth, "load_mail_account", lambda _: account)
    monkeypatch.setattr(auth, "_meta", lambda *a: {
        "file_version": auth._file_version(mail_path.stat()), "verified": True,
    })
    result = auth.get_auth_status(db, mail_env_path=mail_path, profile_md_path=tmp_path / "profile.md")
    assert result["mail"]["permission_ok"] and result["mail"]["ready"]
    assert "系统访问控制" in result["mail"]["permission_note"]
