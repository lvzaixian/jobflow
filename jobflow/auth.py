from __future__ import annotations

import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any, Dict, Optional, Sequence
from urllib.parse import urlsplit

from .db import JobFlowDB, _upsert, to_json
from .delivery.email_delivery import (
    MailAccountConfig, check_gmail_cli, infer_mail_provider, load_mail_account,
    verify_mail_account,
)
from .ego_runner import run_ego_script
from .m0 import M0Config
from .m3.materials import load_m1_profile_fields
from .normalize import utc_now_iso
from .paths import MAIL_ENV_PATH, atomic_write_text, safe_json_loads
from .safety import SafetyGuard
from .sensitive import count_sensitive_profile_fields

_LABELS = {"boss": "BOSS 直聘", "xhs": "小红书", "shixiseng": "实习僧", "portal_ego": "官网网申"}
_PUBLIC_PLATFORMS = ("boss", "xhs", "shixiseng")
_MAIL_META = "auth.mail_verified"
_MAIL_GUIDES = {"163": "https://mail.163.com/", "126": "https://mail.126.com/", "qq": "https://wx.mail.qq.com/",
                "gmail": "https://myaccount.google.com/apppasswords"}
_VERIFICATION_DEFAULTS = {
    "smtp_ok": None, "imap_ok": None, "draft_folder": "", "sent_folder": "", "verified_at": "",
}


def _meta(db, key):
    value = safe_json_loads(db.get_meta(key), {})
    return value if isinstance(value, dict) else {}


def _file_version(info):
    return [info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size]


def _verification_fields(result, verified_at=""):
    return {
        "smtp_ok": result.get("smtp_ok"), "imap_ok": result.get("imap_ok"),
        "draft_folder": result.get("draft_folder", ""), "sent_folder": result.get("sent_folder", ""),
        "verified_at": verified_at,
    }


def _verify_and_cache_mail(db, account, info):
    result = verify_mail_account(account)
    error = result["error"].replace(account.auth_code, "[redacted]")
    cache = {
        **_verification_fields(result, utc_now_iso()), "verified": result["ok"],
        "error": error, "file_version": _file_version(info),
    }
    db.set_meta(_MAIL_META, to_json(cache))
    return cache


def verify_stored_mail_account(db: JobFlowDB, *, demo_mode: bool = False) -> dict:
    if demo_mode:
        return {"ok": True, "smtp_ok": True, "imap_ok": True, "verified_at": utc_now_iso(), "error": ""}
    try:
        info = MAIL_ENV_PATH.stat()
        account = load_mail_account(MAIL_ENV_PATH)
        if _file_version(MAIL_ENV_PATH.stat()) != _file_version(info):
            raise ValueError
    except (OSError, ValueError) as exc:
        error = ("请将邮箱配置文件权限设为 0600" if isinstance(exc, PermissionError)
                 else "无法读取邮箱配置，请检查本地配置文件后重试")
        return {"ok": False, "smtp_ok": False, "imap_ok": False, "verified_at": "", "error": error}
    cache = _verify_and_cache_mail(db, account, info)
    return {"ok": cache["verified"], **{key: cache[key] for key in ("smtp_ok", "imap_ok", "verified_at", "error")}}


def _mail_status(db, path, profile_path, live, demo):
    mail = {
        "configured": False, "ready": False, "provider": "", "address": "", "from_name": "",
        "permission_ok": False, "verified": None, **_VERIFICATION_DEFAULTS, "error": "", "state": "needs_setup",
        "profile_prefill": {"provider": "", "address": "", "from_name": ""},
        "gmail_cli": {"available": False},
    }
    if demo:
        mail["profile_prefill"] = {"provider": "163", "address": "linxiaolan_demo@163.com", "from_name": "林小岚"}
        return mail

    mail["gmail_cli"] = check_gmail_cli()
    try:
        profile = load_m1_profile_fields(profile_path)
    except (OSError, UnicodeError):
        profile = {}
    address = profile.get("email", "")
    provider = infer_mail_provider(address)
    mail["profile_prefill"] = {
        "provider": provider, "address": address if provider else "", "from_name": profile.get("name", ""),
    }
    try:
        info = path.stat()
        mail["permission_ok"] = os.name != "posix" or stat.S_IMODE(info.st_mode) == 0o600
        if os.name != "posix":
            mail["permission_note"] = "请通过系统访问控制设置保护邮箱配置文件。"
        if not mail["permission_ok"]:
            mail["state"] = "permission_error"
        account = load_mail_account(path)
        if _file_version(path.stat()) != _file_version(info):
            mail["error"] = "邮箱配置正在更新，请重试"
            return mail
    except FileNotFoundError:
        return mail
    except PermissionError:
        mail.update(state="permission_error", error="无法读取邮箱配置，请检查本地配置文件权限")
        return mail
    except (OSError, ValueError):
        mail["error"] = "无法读取邮箱配置，请检查本地配置文件"
        return mail

    mail.update(configured=True, provider=account.provider, address=account.address, from_name=account.from_name)
    verified = _meta(db, _MAIL_META)
    if live:
        verified = _verify_and_cache_mail(db, account, info)
    version = verified.get("file_version")
    if isinstance(version, list) and version[-4:] == _file_version(info):
        mail.update(_verification_fields(verified, verified.get("verified_at", "")))
        mail.update(verified=verified.get("verified"), error=verified.get("error", ""))
    if not mail["permission_ok"]:
        mail["error"] = "请将邮箱配置文件权限设为 0600" + ("；" + mail["error"] if mail["error"] else "")
    mail["ready"] = mail["permission_ok"] and mail["verified"] is True
    if mail["permission_ok"]:
        mail["state"] = "ready" if mail["ready"] else "configured_unverified"
    return mail


def _run_browser(action, runner, **config):
    try:
        result = (runner or run_ego_script)("auth_session", {"action": action, **config})
        if isinstance(result, dict):
            return result
    except (OSError, RuntimeError, ValueError):
        pass
    return {"status": "failed", "error": "无法执行内置浏览器授权操作，请检查浏览器连接"}


def record_platform_auth(db: JobFlowDB, platform: str, state: dict) -> dict:
    key = f"auth.platform:{platform}"
    checked_at = utc_now_iso()
    with db.write_transaction() as con:
        cached = _meta(db, key)
        logged_in = state.get("logged_in")
        if type(logged_in) is bool:
            cached["logged_in"] = logged_in
            if logged_in:
                cached["last_verified_at"] = checked_at
                cached["status"] = "ready"
        if platform == "boss" and "auto_greeting_disabled" in state:
            cached["auto_greeting_disabled"] = state["auto_greeting_disabled"]
        cached["last_checked_at"] = checked_at
        if isinstance(state.get("status"), str):
            cached["status"] = state["status"]
        _upsert(con, "meta", "key", {"key": key, "value": to_json(cached), "updated_at": checked_at})
    return cached


def get_auth_status(
    db: JobFlowDB, m0: Optional[M0Config] = None, *, check_browser: bool = False,
    check_mail_live: bool = False, mail_env_path: Optional[Path] = None,
    profile_md_path: Optional[Path] = None, demo_mode: bool = False, runner=None,
    latest_runs: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    browser_path = "" if demo_mode else (shutil.which("ego-browser") or "")
    mail = _mail_status(db, Path(mail_env_path or MAIL_ENV_PATH), profile_md_path, check_mail_live, demo_mode)
    enabled = {name for name in _LABELS
               if m0 is None or m0.collect.channels.get(name, {}).get("enabled", True)}
    active = [name for name in _PUBLIC_PLATFORMS if name in enabled]
    live_platforms = {}
    if check_browser and not demo_mode and active:
        live_platforms = _run_browser("check", runner, platforms=active).get("platforms", {})
    latest = {} if demo_mode else (db.latest_runs_by_channel() if latest_runs is None else latest_runs)
    guard = SafetyGuard(db)
    platforms = {}
    for platform, label in _LABELS.items():
        cooldown = None if demo_mode else guard.check_cooldown(platform)
        cached = {} if demo_mode else _meta(db, f"auth.platform:{platform}")
        latest_run = latest.get(platform, latest.get("official_portal_ego", {}) if platform == "portal_ego" else {})
        latest_status = latest_run.get("status", "")
        live = live_platforms.get("portal" if platform == "portal_ego" else platform, {})
        if isinstance(live, dict) and live:
            cached = record_platform_auth(db, platform, live)
        logged_in = True if demo_mode else cached.get("logged_in")
        last_verified_at = cached.get("last_verified_at", "")
        run_evidence = latest_status in ("success", "partial") and (latest_run.get("pages_checked") or 0) > 0
        reason = (cooldown or {}).get("reason")
        if reason == "paused_risk" or (not demo_mode and cached.get("status") == "paused_risk"):
            status = "cooldown_risk"
        elif reason == "auth_expired" or logged_in is False or (logged_in is None and latest_status == "auth_expired"):
            status = "needs_login"
        elif logged_in is True or (not cooldown and (run_evidence or last_verified_at)):
            status = "ready"
        else:
            status = "unknown"
        platforms[platform] = {
            "label": label, "status": status, "cooldown": cooldown, "latest_run_status": latest_status,
            "last_verified_at": last_verified_at,
            "auto_greeting_disabled": True if demo_mode and platform == "boss" else cached.get("auto_greeting_disabled"),
            "logged_in": logged_in,
        }
    return {
        "demo_mode": demo_mode, "ego_browser": {"installed": bool(browser_path), "path": browser_path},
        "mail": mail, "platforms": platforms,
        "attention_count": int((mail["configured"] and not mail["ready"]) or
                               mail["state"] == "permission_error") + sum(
            item["status"] in ("needs_login", "cooldown_risk")
            for name, item in platforms.items()
            if name in enabled and (name != "portal_ego" or item["cooldown"] or item["status"] == "cooldown_risk")
        ),
        "mail_configured": mail["configured"],
        "ready_count": int(mail["ready"]) + sum(platforms[name]["status"] == "ready" for name in active),
        "total_count": 1 + len(active),
        "sensitive_profile_fields_count": count_sensitive_profile_fields(demo_mode=demo_mode),
    }


def invalidate_smtp_auth(db):
    error = "SMTP 登录失败，授权码已失效（535），请在「连接与授权」重新验证"
    db.set_meta(_MAIL_META, to_json({**_meta(db, _MAIL_META), "verified": False,
                                   "smtp_ok": False, "error": error}))
    return error


def save_and_verify_mail(
    db: JobFlowDB, *, provider: str, address: str, auth_code: str, from_name: str = "",
    smtp_host: str = "", smtp_port: int = 465, imap_host: str = "", imap_port: int = 993,
    smtp_security: str = "", test_connection: bool = True, mail_env_path: Optional[Path] = None, smtp_cls=None, imap_cls=None,
) -> Dict[str, Any]:
    failure = {"ok": False, "saved": False, **_VERIFICATION_DEFAULTS}
    try:
        provider = (provider or infer_mail_provider(address)).strip().lower()
        if provider in {"gmail", "qq", "163", "126"} and re.fullmatch(
            r"[A-Za-z0-9]{4}(?: [A-Za-z0-9]{4}){3}", auth_code,
        ):
            auth_code = auth_code.replace(" ", "")
        account = MailAccountConfig(
            provider=provider, address=address, smtp_security=smtp_security,
            auth_code=auth_code, from_name=from_name, smtp_host=smtp_host, smtp_port=smtp_port,
            imap_host=imap_host, imap_port=imap_port,
        )
    except (TypeError, ValueError, AttributeError):
        return {**failure, "error": "邮箱配置无效，请检查邮箱地址、服务商、授权码和服务器参数"}
    result = verify_mail_account(account, smtp_cls=smtp_cls, imap_cls=imap_cls) if test_connection else {}
    if test_connection and not result["ok"]:
        return {**failure, **_verification_fields(result), "error": result["error"]}
    fields = _verification_fields(result, utc_now_iso() if test_connection else "")
    try:
        saved = Path(mail_env_path or MAIL_ENV_PATH)
        values = {
            "MAIL_PROVIDER": account.provider, "MAIL_ADDRESS": account.address,
            "MAIL_AUTH_CODE": account.auth_code, "MAIL_FROM_NAME": account.from_name,
            "SMTP_HOST": account.smtp_host, "SMTP_PORT": account.smtp_port, "SMTP_SECURITY": account.smtp_security,
            "IMAP_HOST": account.imap_host, "IMAP_PORT": account.imap_port,
        }
        atomic_write_text(saved, "".join(f'{key}="{value}"\n' for key, value in values.items()), mode=0o600)
        info = saved.stat()
        stored = load_mail_account(saved)
        if stored != account or stored.auth_code != account.auth_code or _file_version(saved.stat()) != _file_version(info):
            return {**failure, **fields, "error": "邮箱配置正在更新，请重试"}
        cache = {**fields, "verified": True if test_connection else None, "error": "",
                 "file_version": _file_version(info)}
        db.set_meta(_MAIL_META, to_json(cache))
    except (OSError, ValueError):
        return {**failure, **fields, "error": "无法保存邮箱配置，请检查本地目录和文件权限"}
    return {
        "ok": True, "saved": True, "provider": account.provider, "address": account.address,
        "from_name": account.from_name, **fields, "error": "",
    }


def open_mail_auth_guide(provider: str, *, address: str = "", runner=None) -> Dict[str, Any]:
    provider = provider.strip().lower() or infer_mail_provider(address) or "163"
    if provider not in {*_MAIL_GUIDES, "custom"}:
        return {"status": "failed", "provider": "", "url": "", "space_name": "", "steps": [],
                "error": "不支持的邮箱服务商"}
    if provider in {"163", "126"}:
        steps = ["登录网易邮箱网页版。", "进入「设置 → POP3/SMTP/IMAP」，开启 IMAP/SMTP 服务。",
                 "按提示完成安全验证，复制 16 位客户端授权码并粘贴到「连接与授权」。"]
    elif provider == "qq":
        steps = ["登录 QQ 邮箱网页版。", "进入「设置 → 账号与安全 → POP3/IMAP/SMTP/Exchange/CardDAV 服务」，开启 IMAP/SMTP。",
                 "按提示完成验证，生成授权码并粘贴到「连接与授权」。"]
    elif provider == "gmail":
        steps = ["登录 Google 账号并启用两步验证。", "进入 Google 账号安全设置的「应用专用密码」，为 JobFlow 创建密码。",
                 "在「连接与授权」中输入 Gmail 地址和生成的应用专用密码。"]
    else:
        steps = ["向邮箱服务商确认 SMTP SSL 和 IMAP SSL 的服务器及端口。", "开启 SMTP/IMAP 并生成客户端授权码。",
                 "在「连接与授权」中填写服务器、端口及客户端授权码。"]
    result = (_run_browser("open_mail_guide", runner, provider=provider, resume_handed_off=True)
              if provider in _MAIL_GUIDES and (runner is not None or
                 (provider != "gmail" and shutil.which("ego-browser"))) else {})
    if result.get("status") in {"failed", "error"}:
        result = {}
    return {
        "status": result.get("status", "manual_setup"), "provider": provider,
        "url": _MAIL_GUIDES.get(provider, ""), "space_name": result.get("space_name", ""),
        "steps": steps, "error": result.get("error", ""),
    }


def _browser_auth(action, platforms, portal_url, runner, **config):
    expanded = []
    for platform in platforms:
        if platform not in (*_PUBLIC_PLATFORMS, "portal", "all"):
            return {"status": "failed", "platforms": {}, "error": "请选择 boss、xhs、shixiseng、portal 或 all"}
        expanded.extend(_PUBLIC_PLATFORMS if platform == "all" else (platform,))
    expanded = list(dict.fromkeys(expanded))
    if not expanded:
        return {"status": "failed", "platforms": {}, "error": "请至少选择一个浏览器平台"}
    if "portal" in expanded:
        try:
            url = urlsplit(portal_url)
            valid_url = url.scheme in {"http", "https"} and url.hostname and not (url.username or url.password)
        except ValueError:
            valid_url = False
        if not valid_url:
            return {"status": "failed", "platforms": {}, "error": "官网授权需要有效的 HTTP(S) 网申地址"}
    result = _run_browser(action, runner, platforms=expanded, portal_url=portal_url, **config)
    guidance = {
        "handoff_waiting": "请在内置浏览器中完成登录或安全验证，然后选择复检。",
        "still_needs_login": "部分平台仍需登录，请在内置浏览器中完成操作后重新复检。",
        "success": "浏览器授权检查已完成。",
        "auth_expired": "授权窗口正在等待操作，请完成登录后选择复检。",
    }
    return {**result, "platforms": {k: v for k, v in result.get("platforms", {}).items() if k in expanded},
            "guidance": guidance.get(result.get("status"), "请检查内置浏览器后重试。")}


def prepare_browser_auth(
    db: JobFlowDB, platforms: Sequence[str], *, portal_url: str = "", runner=None,
) -> Dict[str, Any]:
    result = _browser_auth("prepare", platforms, portal_url, runner)
    for name, state in result["platforms"].items():
        if state.get("logged_in") is True:
            record_platform_auth(db, "portal_ego" if name == "portal" else name, state)
    return result


def resume_browser_auth(
    db: JobFlowDB, platforms: Sequence[str], *, portal_url: str = "",
    disable_boss_auto_greeting: bool = True, runner=None,
) -> Dict[str, Any]:
    result = _browser_auth("resume", platforms, portal_url, runner,
                           resume_handed_off=True, disable_boss_auto_greeting=disable_boss_auto_greeting)
    guard = SafetyGuard(db)
    for name, state in result["platforms"].items():
        state["cooldown_cleared"] = False
        if state.get("logged_in") is not True:
            continue
        platform = "portal_ego" if name == "portal" else name
        cooldown = guard.check_cooldown(platform)
        if cooldown and cooldown["reason"] == "auth_expired":
            # Compare at deletion time so a concurrent risk cooldown survives.
            with db.write_transaction() as con:
                state["cooldown_cleared"] = bool(con.execute(
                    "DELETE FROM meta WHERE key=? AND json_extract(value, '$.reason')='auth_expired'",
                    (f"safety.cooldown:{platform}",),
                ).rowcount)
        cached = record_platform_auth(db, platform, state)
        state["last_verified_at"] = cached["last_verified_at"]
    return result
