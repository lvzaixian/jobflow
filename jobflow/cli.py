from __future__ import annotations

import argparse
import getpass
import hashlib
import smtplib
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from importlib import import_module
import importlib.util
import inspect
import json
import os
import stat
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import warnings
from tempfile import TemporaryDirectory

from . import paths
from .db import JobFlowDB, migrate_from_legacy_m2
from .normalize import utc_now_iso


def _json(data):
    return json.dumps(data, ensure_ascii=False, indent=2, default=str)


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sensitive_profile_health():
    from .sensitive import sensitive_profile_health as health
    return health()


def _has_dependency(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _read_only_uri(db_path):
    # Preserve uncheckpointed transactions when a WAL exists. A cold database
    # can be inspected without SQLite creating WAL/SHM files beside it.
    wal = db_path.with_name(db_path.name + "-wal")
    return db_path.as_uri() + ("?mode=ro" if wal.exists() else "?mode=ro&immutable=1")


def _doctor_host_skills(fix):
    root = paths.REPO_ROOT
    if fix:
        from bootstrap import project_host_skills
        project_host_skills(root)
    skills = sorted(path.name for path in (root / "skills").glob("jobflow-*")
                    if (path / "SKILL.md").is_file())
    report = {}
    for host in (".workbuddy", ".agents", ".claude"):
        states = {}
        for name in skills:
            link = root / host / "skills" / name
            states[name] = ("ready" if (link / "SKILL.md").is_file()
                            else "broken" if link.is_symlink() else "missing")
        report[host] = states
    return report


def _doctor_repair_permissions(db_path):
    changed = []
    if os.name != "posix":
        return changed
    files = (paths.LOCAL_DIR / "jobflow.db", paths.MAIL_ENV_PATH, paths.SENSITIVE_PROFILE_PATH)
    sidecars = [db_path.with_name(db_path.name + suffix) for suffix in ("-wal", "-shm")]
    for path in (paths.LOCAL_DIR, paths.PROOF_DIR, *files, db_path, *sidecars):
        if path.resolve() != path or not path.exists():
            continue
        mode = path.stat().st_mode
        if path in (paths.LOCAL_DIR, paths.PROOF_DIR) and stat.S_ISDIR(mode):
            if stat.S_IMODE(mode) != 0o700:
                path.chmod(0o700)
                changed.append(str(path))
        elif stat.S_ISREG(mode) and stat.S_IMODE(mode) != 0o600 and path.stat().st_nlink == 1:
            paths.ensure_private_file_permissions(path)
            changed.append(str(path))
    return changed


def _doctor(db_path, m0_path, *, fix=False):
    from contextlib import closing

    repairs = _doctor_repair_permissions(db_path) if fix else []
    host_skills = _doctor_host_skills(fix)
    dependencies = {name: _has_dependency(name) for name in ("yaml", "httpx", "pypdf", "socksio")}
    tool_names = ("latexmk", "xelatex", "pdftoppm", "pdfinfo", "ego-browser", "node", "typst", "kpsewhich")
    tools = {name: shutil.which(name) for name in tool_names}
    quick_check = "missing"
    if db_path.is_file():
        try:
            with closing(sqlite3.connect(_read_only_uri(db_path), uri=True, timeout=1)) as connection:
                quick_check = "ok" if connection.execute("PRAGMA quick_check").fetchall() == [("ok",)] else "failed"
        except sqlite3.Error:
            quick_check = "failed"

    state = "missing" if not m0_path.is_file() else "unavailable"
    sensitive = {"exists": paths.SENSITIVE_PROFILE_PATH.is_file(), "fields_count": 0, "available": False}
    if dependencies["yaml"]:
        try:
            from .m0 import m0_state
            state = m0_state(m0_path)
            sensitive = sensitive_profile_health()
        except ImportError:
            dependencies["yaml"] = False
    try:
        mail = paths.MAIL_ENV_PATH.stat()
        mail_mode_ok = stat.S_ISREG(mail.st_mode) and (os.name != "posix" or stat.S_IMODE(mail.st_mode) == 0o600)
    except OSError:
        mail_mode_ok = False

    def probe(name, argument):
        if tools[name]:
            try:
                completed = subprocess.run([tools[name], argument], capture_output=True, text=True, timeout=3)
                if completed.returncode == 0:
                    output = completed.stdout.strip() or completed.stderr.strip()
                    return output.splitlines()[0] if output else None
            except (OSError, subprocess.SubprocessError):
                pass
        return None

    version = probe("ego-browser", "--version")
    ctex = bool(probe("kpsewhich", "ctexart.cls"))
    workbench = _doctor_workbench(db_path, port_explicit=False)
    port_status = "jobflow" if workbench["running"] else "occupied" if workbench["occupied"] else "available"
    proxy_env = {key.lower(): value for key, value in os.environ.items() if value}
    proxy = [name for name in ("http_proxy", "https_proxy", "all_proxy") if name in proxy_env]
    no_proxy = {item.strip().lower().lstrip(".") for item in proxy_env.get("no_proxy", "").split(",")}
    proxy_warning = bool(proxy and "*" not in no_proxy and
                         not {"zhipin.com", "xiaohongshu.com"}.issubset(no_proxy))
    python = {"version": sys.version.split()[0], "executable": sys.executable,
              "ok": sys.version_info >= (3, 9, 6), "venv": sys.prefix != sys.base_prefix}
    m0_ok = state in {"blank", "valid"}
    ego_browser = tools["ego-browser"]
    return {
        "ok": python["ok"] and all(dependencies.values()) and state != "corrupt" and quick_check != "failed",
        "python": python, "m0": state, "m0_intent_ok": m0_ok,
        "ego_browser": ego_browser, "ego_browser_version": version,
        "dependencies": dependencies, "tools": tools,
        "files": {name: {"path": str(path), "exists": path.is_file()} for name, path in {
            "m0": m0_path, "db": db_path, "mail_env": paths.MAIL_ENV_PATH,
            "resume_template": paths.REPO_ROOT / "resume/template.tex",
        }.items()},
        "checks": {"sqlite_quick_check": quick_check, "m0_intent_ok": m0_ok,
                   "mail_env_mode_0600": mail_mode_ok, "sensitive_profile": sensitive,
                   "port_8787_status": (port_status if workbench["port"] == 8787 else
                                        _default_port_status(db_path)), "ego_browser_version": version},
        "workbench_port": workbench, "workbench_status": port_status,
        "host_skills": host_skills, "proxy": {"active": proxy, "warning": proxy_warning},
        "resume_engines": {"byo_pdf": dependencies["pypdf"], "typst": bool(tools["typst"]),
                           "xelatex": bool(tools["latexmk"] and tools["xelatex"] and ctex),
                           "poppler": bool(tools["pdftoppm"] and tools["pdfinfo"]), "ctexart": ctex},
        "repaired_permissions": repairs,
    }


def _doctor_workbench(db_path, *, port_explicit):
    try:
        from .web.daemon import daemon_status
    except ImportError:
        # The web package imports the server, which depends on installed extras.
        import socket
        try:
            with socket.create_connection(("127.0.0.1", 8787), timeout=0.25):
                occupied = True
        except OSError:
            occupied = False
        return {"port": 8787, "running": False, "occupied": occupied}
    return daemon_status("127.0.0.1", 8787, db_path, port_explicit=port_explicit)


def _default_port_status(db_path):
    status = _doctor_workbench(db_path, port_explicit=True)
    return "jobflow" if status["running"] else "occupied" if status["occupied"] else "available"


def _readable_doctor(report):
    python = report["python"]
    interpreter = r".venv\Scripts\python.exe" if os.name == "nt" else ".venv/bin/python"
    init = "python3 bootstrap.py --init" if os.name != "nt" else "py -3 bootstrap.py --init"
    doctor = f"{interpreter} -m jobflow doctor"
    lines = []

    def check(good, label, fix, *, optional=False):
        lines.append(f"{'✔' if good else '⚠' if optional else '✖'} {label}")
        if not good:
            lines.append(f"  {fix}")

    check(python["ok"], f"Python {python['version']}", "安装 Python 3.9.6 或更新版本后运行 " + init)
    check(python["venv"], "项目虚拟环境" if python["venv"] else "当前使用系统 Python", doctor, optional=True)
    for name, present in report["dependencies"].items():
        label = "PyYAML" if name == "yaml" else name
        check(present, f"{label} {'已安装' if present else '缺失'}", init)
    ego = report["ego_browser"]
    check(bool(report["ego_browser_version"]), f"ego-browser {report['ego_browser_version'] or '未就绪（可选）'}",
          "从 https://lite.ego.app/ 安装并完成首次设置，再运行 ego-browser --version"
          if not ego else "ego-browser --version", optional=True)
    check(bool(report["tools"]["node"]), "Node.js（浏览器脚本）", "从 https://nodejs.org/ 安装后运行 node --version",
          optional=True)
    fixes = ({"typst": "brew install typst", "xelatex": "brew install --cask mactex", "poppler": "brew install poppler"}
             if sys.platform == "darwin" else
             {"typst": "winget install --id Typst.Typst", "xelatex": "winget install --id MiKTeX.MiKTeX",
              "poppler": "winget install --id oschwartz10612.Poppler"} if os.name == "nt" else
             {"typst": "cargo install --locked typst-cli", "xelatex": "sudo apt install latexmk texlive-xetex texlive-lang-chinese",
              "poppler": "sudo apt install poppler-utils"})
    for engine, ready in report["resume_engines"].items():
        if engine != "ctexart":
            check(ready, f"{engine} {'已就绪' if ready else '未就绪'}", fixes.get(engine, init), optional=True)
    m0 = report["m0"]
    m0_labels = {"valid": "已配置", "blank": "模板未填写", "missing": "未配置", "corrupt": "格式损坏",
                 "unavailable": "缺少校验依赖"}
    check(m0 == "valid", f"M0 {m0_labels[m0]}",
          f"{interpreter} -m jobflow m0 validate" if m0 != "missing" else init,
          optional=m0 in {"blank", "missing"})
    for host, states in report["host_skills"].items():
        ready = sum(state == "ready" for state in states.values())
        check(ready == len(states) and bool(states), f"{host} 技能链接 {ready}/{len(states)}", doctor + " --fix", optional=True)
    if report["proxy"]["warning"]:
        fix = ('${env:NO_PROXY} += ",zhipin.com,xiaohongshu.com"' if os.name == "nt" else
               'export NO_PROXY="${NO_PROXY:+$NO_PROXY,}zhipin.com,xiaohongshu.com"')
        check(False, "检测到终端代理，国内招聘平台可能需要直连", fix, optional=True)
    port = report["workbench_port"]["port"]
    status = report["workbench_status"]
    check(status != "occupied", f"工作台端口 {port} · " +
          {"jobflow": "运行中", "occupied": "已被其他实例或服务占用", "available": "可用"}[status],
          f"{interpreter} -m jobflow web ensure")
    checks = report["checks"]
    mail_exists = report["files"]["mail_env"]["exists"]
    check(not mail_exists or checks["mail_env_mode_0600"],
          "邮箱配置权限" if mail_exists else "邮箱未配置（可选）", doctor + " --fix")
    quick_check = checks["sqlite_quick_check"]
    check(quick_check != "failed", f"数据库 · " + {"ok": "完整性检查通过", "missing": "尚未创建", "failed": "完整性检查失败"}[quick_check],
          f'{interpreter} -m sqlite3 "{report["files"]["db"]["path"]}" "PRAGMA quick_check"')
    sensitive = checks["sensitive_profile"]
    if sensitive.get("exists") and sensitive.get("available", True):
        check(bool(sensitive.get("mode_ok")) and bool(sensitive.get("parse_ok")),
              f"网申资料 · {sensitive.get('fields_count', 0)} 项", doctor + " --fix")
    return "\n".join(lines)


def _write_initial_m0(m0_path, *, force=False, example=False):
    if m0_path.exists() and not force:
        return "existing"
    legacy_path = paths.legacy_profile_path()
    if legacy_path.is_file():
        from .m0 import migrate_v1_profile_to_m0
        migrate_v1_profile_to_m0(legacy_path, m0_path)
        return "migrated"
    if example:
        template = paths.M0_EXAMPLE_PATH.read_text(encoding="utf-8")
        if force:
            paths.atomic_write_text(m0_path, template)
        else:
            m0_path.parent.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix=".jobflow-init-", dir=m0_path.parent) as temporary:
                staged = Path(temporary) / m0_path.name
                paths.atomic_write_text(staged, template)
                try:
                    os.link(staged, m0_path)
                except FileExistsError:
                    return "existing"
        return "copied_example"
    return "missing"


def _m2(args, db, m0):
    action = args.action
    if action == "status":
        return db.dashboard_summary(m0.m0_search_hash(), asdict(m0.workflow))
    if action == "pending-eval":
        packet = {"m0_search_hash": m0.m0_search_hash(), **m0.ai_prompt_slice(),
                  "opportunities": db.export_pending_eval(args.limit)}
        if args.out:
            paths.atomic_write_text(args.out, _json(packet) + "\n")
            return {"written": str(args.out), "count": len(packet["opportunities"])}
        return packet
    if action == "add-job":
        from .lifecycle import ingest_manual_opportunity
        jd = args.jd_file.read_text(encoding="utf-8") if args.jd_file else args.jd
        return ingest_manual_opportunity(db, m0, company=args.company, title=args.title, city=args.city,
                                         url=args.url, email=args.email, jd=jd, channel=args.channel)
    if action == "apply-eval":
        from .lifecycle import apply_eval_and_queue
        packet = _read_json(args.input)
        if isinstance(packet, dict):
            if packet.get("m0_search_hash", m0.m0_search_hash()) != m0.m0_search_hash():
                raise ValueError("Evaluation input belongs to a different M0 search")
            packet = packet.get("results")
        if not isinstance(packet, list):
            raise ValueError("Evaluation input must contain a list of results")
        return apply_eval_and_queue(db, packet, m0)

    if db.get_meta("demo_seed") == "1":
        raise ValueError("External collection is disabled for the demo database")
    if action == "xhs" and args.ingest_json:
        from .collectors.xhs_ingest import ingest_xhs_posts
        posts = _read_json(args.ingest_json)
        if isinstance(posts, dict):
            posts = posts.get("posts")
        if not isinstance(posts, list):
            raise ValueError("XHS ingest input must contain a list of posts")
        poster_texts = _read_json(args.poster_texts_json) if args.poster_texts_json else None
        return ingest_xhs_posts(db, m0, posts, poster_texts=poster_texts)
    if action == "xhs" and args.poster_texts_json:
        raise ValueError("--poster-texts-json requires --ingest-json")

    lifecycle = import_module(".lifecycle", __package__)
    if action == "official":
        return lifecycle.run_official_refresh(db, m0, companies=args.companies, verify_open=not args.no_verify)
    if action == "boss":
        return lifecycle.run_boss_refresh(db, m0)
    if action == "shixiseng":
        return lifecycle.run_shixiseng_refresh(db, m0)
    if action == "sweep":
        return lifecycle.run_quick_sweep(db, m0, channels=args.channels, authorized_only=args.authorized_only,
                                         include_official=args.include_official)
    if action == "xhs":
        return lifecycle.run_xhs_refresh(db, m0)
    if action == "portal":
        return lifecycle.run_portal_ego_refresh(db, m0, companies=args.companies)
    if action == "refresh":
        return lifecycle.run_full_refresh(db, m0, channels=args.channels, verify_open=not args.no_verify,
                                          authorized_only=args.authorized_only)
    return lifecycle.run_expiry_cleanup(db, m0, verify_open=True)


def _m3(args, db):
    if args.action == "list-queued":
        from .m3.materials import list_queued_for_m3
        return list_queued_for_m3(db, include_existing=args.include_existing)
    if args.action == "list-materials":
        return db.list_materials(review_status=args.review_status)
    if args.action == "inspect-portal":
        if db.get_meta("demo_seed") == "1":
            raise ValueError("Browser inspection is disabled for the demo database")
        from .m3.portal_inspect import inspect_portal_for_opportunity
        return inspect_portal_for_opportunity(db, args.opportunity_id, portal_url=args.url)
    if args.action == "save-material":
        from .m3.materials import material_extra_attachments, save_material_bundle, validate_extra_attachments
        payload = _read_json(args.input)
        if not isinstance(payload, dict):
            raise ValueError("材料必须是 JSON 对象")
        if {"extra_attachments_json", "extra_attachments"} & payload.keys():
            attachments = material_extra_attachments(payload)
            previous = db.get_material(args.opportunity_id) or {}
            resume = payload.get("resume_pdf_path", previous.get("resume_pdf_path"))
            primary = [{"status": "attached", "path": resume}] if resume else []
            validated = validate_extra_attachments(primary + attachments, check_exists=db.get_meta("demo_seed") != "1")
            payload["extra_attachments_json"] = validated[len(primary):]
        return save_material_bundle(db, args.opportunity_id, payload)

    from .m3.resume_bridge import build_resume_bundle, check_ats_text_extractable, import_resume_pdf
    opportunity = db.get_opportunity(args.opportunity_id)
    if opportunity is None:
        raise ValueError(f"Unknown opportunity: {args.opportunity_id}")
    # The bridge captures the old material before publishing and binds through its CAS helper.
    if args.action == "attach-resume":
        if args.max_pages < 1:
            raise ValueError("--max-pages 必须是正整数")
        result = import_resume_pdf(opportunity["company_name"], opportunity["job_title"], args.pdf,
                                   opportunity_id=args.opportunity_id, db=db, max_pages=args.max_pages)
        payload = asdict(result)
        if args.check_ats:
            payload["ats"] = check_ats_text_extractable(result.pdf_path)
            if payload["ats"]["status"] != "ok":
                payload["warning"] = "ATS 文本检查未通过，请核对 PDF 是否包含可选取的文字。"
        return payload
    jd = args.jd_file.read_text(encoding="utf-8") if args.jd_file else opportunity["clean_full_jd"]
    sources = db.get_sources_for_opportunity(args.opportunity_id)
    source_record = "\n".join(source["source_url"] for source in sources if source["source_url"])
    result = build_resume_bundle(opportunity["company_name"], opportunity["job_title"], args.tex,
                                 jd, source_record or args.opportunity_id, assets=args.asset,
                                 replace_latest=args.replace_latest, db=db, opportunity_id=args.opportunity_id)
    return asdict(result)


def _delivery_target(db, row):
    if row["channel_type"] == "email":
        return row["email_to"]
    if row["channel_type"] == "portal":
        return row["portal_url"]
    from .m3.materials import open_boss_source
    source = open_boss_source(db, row["opportunity_id"])
    return source["source_url"] if source else ""


def _delivery_mode(m0, channel):
    return getattr(m0.workflow.delivery, f"{channel}_mode")


def _attachment_manifest(row, demo=False):
    from .m3.materials import normalize_attachment_manifest
    return normalize_attachment_manifest(row, check_exists=not demo)


def _manifest(rows, db, m0, *, mode=None):
    from .delivery.email_delivery import validate_email_address
    from .m3.materials import delivery_eligibility, validate_material_ready

    def cell(value):
        return " ".join(str(value).replace("|", r"\|").splitlines())

    def show_size(size):
        if size < 1024:
            return f"{size} B"
        if size < 1024**2:
            return f"{size / 1024:.1f} KB"
        return f"{size / 1024**2:.1f} MB" + (" ⚠ 偏大" if size > 10 * 1024**2 else "")

    demo = db.get_meta("demo_seed") == "1"
    headers = ("Channel", "Opportunity", "Company", "Role", "Mode", "Target", "Subject / greeting",
               "Attachment", "Email valid", "校验与状态")
    table = [headers, ("---",) * len(headers)]
    locks = {row["opportunity_id"]: row["state"] for row in db.list_delivery_locks()}
    for row in rows:
        oid, channel = row["opportunity_id"], row["channel_type"]
        email = channel == "email"
        target = _delivery_target(db, row)
        valid = ("Yes" if validate_email_address(target) else "No (invalid email)") if email else ""
        eligibility = delivery_eligibility(row, db.get_sources_for_opportunity(oid), row)
        issues = validate_material_ready(db, row, demo_mode=demo) if eligibility["automated"] else [
            "仅人工处理 · " + eligibility["reason"],
        ]
        if oid in locks:
            issues.append(locks[oid])
        try:
            files = _attachment_manifest(row, demo)
            attachments = ", ".join(f"{item['display_name']} ({show_size(item['size_bytes'] or 0)})"
                                    for item in files)
        except (ValueError, OSError) as error:
            attachments = str(error)
        table.append((channel, oid, row["company_name"], row["job_title"], mode or _delivery_mode(m0, channel),
                      target, row["email_subject"] if email else row["greeting_text"], attachments,
                      valid, " · ".join(issues)))
    if not rows:
        return "Stage 2 — 当前没有已通过审阅且待投递的材料。"
    return "Stage 2 — 投递核对表\n" + "\n".join(
        "| " + " | ".join(map(cell, columns)) + " |" for columns in table
    )


def _batch_rows(db, channel, ids):
    from .delivery.boss_delivery import approved_materials
    from .m3.materials import delivery_eligibility
    return [row for row in approved_materials(db, channel, ids) if delivery_eligibility(
        row, db.get_sources_for_opportunity(row["opportunity_id"]), row,
    )["automated"]]


def _batch_identity(db, rows, mode, provider):
    from .m3.resume_bridge import material_revision, _resume_digest
    entries = []
    for row in sorted(rows, key=lambda item: item["opportunity_id"]):
        try:
            revision = material_revision(row)
            attachments = [
                [item["display_name"], item["size_bytes"], _resume_digest(item["path"])]
                for item in _attachment_manifest(row)
            ]
        except (ValueError, OSError):
            # Invalid files are still visible in the plan and fail delivery preflight.
            revision = hashlib.sha256(_json(row).encode()).hexdigest()
            attachments = None
        entries.append([row["opportunity_id"], row["channel_type"], _delivery_target(db, row),
                        revision, attachments])
    return hashlib.sha256(_json([mode, provider, entries]).encode()).hexdigest()


def _plan_delivery(args, db, m0):
    from .delivery.boss_delivery import approved_materials, count_boss_sent_today
    from .m3.materials import delivery_eligibility
    from .safety import SafetyGuard

    rows = list(approved_materials(db, args.channel, args.ids))
    eligible = [row for row in rows if delivery_eligibility(
        row, db.get_sources_for_opportunity(row["opportunity_id"]), row,
    )["automated"]]
    lines = [_manifest(rows, db, m0, mode=args.mode)]
    active = db.company_active_application_counts()
    planned = Counter(row["company_norm"] for row in eligible)
    cap = m0.workflow.delivery.company_active_application_cap
    names = {row["company_norm"]: row["company_name"] for row in eligible}
    for company, count in sorted(planned.items()):
        total = active.get(company, 0) + count
        warning = f" ⚠ 超过配置上限 {cap}" if cap is not None and total > cap else ""
        lines.append(f"{names[company]} · 已投在途 {active.get(company, 0)} · 本批 {count}{warning}")
    for lock in db.list_delivery_locks():
        lines.append(f"投递记录 {lock['opportunity_id']} · {lock['channel']} · {lock['state']}"
                     + (" · 请运行 m4 reconcile 核对" if lock["state"] == "outcome_unknown" else ""))
    if args.channel in ("all", "boss"):
        used = max(count_boss_sent_today(db), SafetyGuard(db).get_daily_usage("boss")["sends"])
        limit = m0.workflow.delivery.boss_daily_limit
        lines.append(f"BOSS 今日已发 {used} · 剩余 {max(0, limit - used)} / {limit}")
    if db.db_path.is_file() and db.get_meta("demo_seed") != "1":
        channels = ("email", "boss", "portal") if args.channel == "all" else (args.channel,)
        digests = []
        for channel in channels:
            batch = [row for row in eligible if row["channel_type"] == channel]
            if batch or db.get_meta(f"delivery.plan:{channel}"):
                mode = args.mode or _delivery_mode(m0, channel)
                provider = args.provider if channel == "email" else ""
                digests.append((f"delivery.plan:{channel}", _batch_identity(db, batch, mode, provider),
                                utc_now_iso()))
        if digests:
            with closing(sqlite3.connect(db.db_path.as_uri() + "?mode=rw", uri=True)) as connection, connection:
                connection.executemany("""
                    INSERT INTO meta(key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                """, digests)
    return "\n".join(lines)


def _content_snapshot(row):
    keys = {"email": ("email_to", "email_subject", "email_body", "attachment_name"),
            "boss": ("greeting_text",), "portal": ("portal_url", "portal_answers")}
    snapshot = {key: row[key] for key in keys[row["channel_type"]]}
    if row.get("resume_png_path"):
        snapshot["resume_png_path"] = row["resume_png_path"]
    return snapshot


def _clear_delivery_locks(db, oid):
    with db.write_transaction() as con:
        con.execute("DELETE FROM meta WHERE key IN (?, ?)",
                    (f"delivery.inflight:{oid}", f"boss.delivery_unknown:{oid}"))


def _claim_email(db, oid, intent, verify_item):
    with db.write_transaction() as con:
        if not verify_item():
            raise ValueError("材料或投递路线已更新，请重新运行 m4 plan")
        opportunity = db.get_opportunity(oid)
        if opportunity is None or opportunity["status"] == "applied" or any(
            db.get_meta(f"{key}:{oid}") for key in ("delivery.inflight", "boss.delivery_unknown", "delivery.draft")
        ):
            return False
        con.execute("""
            INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
        """, (f"delivery.inflight:{oid}", _json(intent), intent["started_at"]))
        return True


def _prepare_email(rows, provider, directory):
    from .delivery import email_delivery

    account = None
    if provider != "gmail":
        try:
            with warnings.catch_warnings():
                warnings.filterwarnings("error", message=r"mail\.env is accessible to other users", category=UserWarning)
                account = email_delivery.load_mail_account(paths.MAIL_ENV_PATH)
        except UserWarning:
            raise ValueError("mail.env 权限过宽，请设置为 0600") from None
    prepared = []
    for index, row in enumerate(rows):
        oid = row["opportunity_id"]
        address, subject, body = (row[key] for key in ("email_to", "email_subject", "email_body"))
        primary, *extras = _attachment_manifest(row)
        attachment = Path(primary["path"])
        attachment_name = primary["display_name"]
        if provider == "gmail":
            email_delivery._validate_letter(address, subject, body)
            folder = directory / str(index)
            folder.mkdir(mode=0o700)
            files, manifest = email_delivery.prepare_gmail_attachments(
                attachment, extras, folder, attachment_name=attachment_name,
            )
            # Gmail assigns the transport Message-ID. This local ID identifies the write-ahead intent.
            message_id = email_delivery.delivery_message_id(
                "local@jobflow.invalid", address, subject, body, manifest, delivery_key=oid,
            )
            prepared.append((row, (address, subject, body, files), message_id, manifest))
        else:
            message = email_delivery.build_mime_message(
                account.address, account.from_name, address, subject, body, attachment, attachment_name,
                extra_attachments=extras, delivery_key=oid,
            )
            prepared.append((row, message, str(message["Message-ID"]), message.attachments_manifest))
    return account, prepared


def _send_prepared_email(args, db, mode, account, prepared, identities):
    from .delivery import email_delivery

    results = []
    auto_send = mode == "auto_send"
    for index, (row, message, message_id, manifest) in enumerate(prepared):
        oid = row["opportunity_id"]
        key = f"delivery.inflight:{oid}"
        intent = {"channel": "email", "state": "sending", "message_id": message_id, "started_at": utc_now_iso()}
        def verify_item():
            return identities[oid] == _batch_identity(db, _batch_rows(db, "email", [oid]), mode, args.provider)

        if auto_send and not _claim_email(db, oid, intent, verify_item):
            results.append({"opportunity_id": oid, "status": "outcome_unknown", "error": "请先核对投递记录"})
            continue
        committed = False

        def commit_smtp(receipt):
            nonlocal committed
            legacy = {name: receipt[name] for name in ("status", "id") if name in receipt}
            db.record_application(oid, applied_channel="email", resume_snapshot_path=row["resume_pdf_path"],
                                  content_snapshot=_content_snapshot(row), external_receipt=_json(legacy))
            committed = True
            _clear_delivery_locks(db, oid)

        try:
            def deliver():
                if args.provider == "gmail":
                    address, subject, body, files = message
                    operation = "send-with-attachment" if auto_send else "create-draft"
                    return email_delivery._run_gmail(operation, address, subject, body, files, None)
                if not auto_send:
                    return email_delivery.save_draft_imap(account, message)
                send = email_delivery.send_email_smtp
                parameters = inspect.signature(send).parameters
                accepts_callback = "on_smtp_sent" in parameters or any(
                    parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
                )
                return (send(account, message, on_smtp_sent=commit_smtp) if accepts_callback
                        else send(account, message))

            receipt = deliver() if auto_send else email_delivery.save_application_draft(
                db, oid, provider=account.provider if account else "gmail",
                mailbox=account.address if account else "", message_id=message_id, save=deliver,
                verify_item=verify_item,
            )
            if auto_send and receipt["status"] == "sent" and not committed:
                commit_smtp(receipt)
            if auto_send and not committed:
                raise email_delivery.DeliveryOutcomeUnknownError("邮件发送结果未知，请先核对投递记录")
        except (email_delivery.SMTPAuthError, smtplib.SMTPAuthenticationError):
            from .auth import invalidate_smtp_auth
            if auto_send and not committed:
                _clear_delivery_locks(db, oid)
            error = invalidate_smtp_auth(db)
            results.append({"opportunity_id": oid, "status": "failed", "error": error})
            results.extend({"opportunity_id": pending[0]["opportunity_id"], "status": "skipped_after_auth_error"}
                           for pending in prepared[index + 1:])
            break
        except email_delivery.DeliveryRejectedError as error:
            if auto_send and not committed:
                _clear_delivery_locks(db, oid)
            results.append({"opportunity_id": oid, "status": "failed", "error": str(error)})
            continue
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as error:
            if auto_send and not committed:
                db.set_meta(key, _json({**intent, "state": "outcome_unknown"}))
            results.append({"opportunity_id": oid, "status": (
                "sent" if committed else "outcome_unknown" if auto_send else "failed"
            ), "error": str(error)})
            continue

        if auto_send:
            proof = {
                "proof_id": f"email-{message_id.split('@', 1)[0].lstrip('<')}",
                "kind": "email_receipt", "channel": "email", "label": "邮件发送回执",
                "captured_at": utc_now_iso(),
                "meta": {**receipt, "message_id": receipt.get("message_id") or (
                    message_id if args.provider != "gmail" else ""
                ), "attachments_manifest": manifest, "folder": receipt.get("mailbox_decoded", ""),
                    "append_uid": receipt.get("uid")},
            }
            db.append_application_proof(oid, proof)
        results.append({"opportunity_id": oid, **receipt, "attachments_manifest": manifest})
    return results


def _apply_email(args, db, m0, rows=None, verify_batch=None):
    from .delivery.boss_delivery import approved_materials
    from .m3.materials import validate_material_ready

    mode = args.mode or m0.workflow.delivery.email_mode
    if rows is None:
        rows = list(approved_materials(db, "email", args.ids))
    manifest = _manifest(rows, db, m0, mode=mode)
    base = {"mode": mode, "manifest": manifest}
    if mode == "auto_send" and not args.confirm:
        return {**base, "status": "confirmation_required", "warning": "Review the manifest and pass --confirm."}
    held_ids = {lock["opportunity_id"] for lock in db.list_delivery_locks()
                if lock["state"] != "draft_saved" or mode == "auto_send"}
    held = [{"opportunity_id": row["opportunity_id"], "status": "outcome_unknown", "error": "请先核对投递记录"}
            for row in rows if row["opportunity_id"] in held_ids]
    held_ids = {item["opportunity_id"] for item in held}
    rows = [row for row in rows if row["opportunity_id"] not in held_ids]
    if not rows:
        return {**base, "status": "outcome_unknown" if held else "no_items", "results": held}
    errors = [{"opportunity_id": row["opportunity_id"], "status": "preflight_failed", "errors": issues}
              for row in rows if (issues := validate_material_ready(db, row))]
    if errors:
        return {**base, "status": "preflight_failed", "results": held + errors}
    identities = {row["opportunity_id"]: _batch_identity(db, [row], mode, args.provider) for row in rows}
    if verify_batch and not verify_batch():
        raise ValueError("待投递批次已更新，请重新运行 m4 plan")
    with TemporaryDirectory(prefix="jobflow-email-") as temporary:
        try:
            account, prepared = _prepare_email(rows, args.provider, Path(temporary))
        except (OSError, RuntimeError, ValueError) as error:
            return {**base, "status": "preflight_failed", "error": str(error), "results": held}
        results = held + _send_prepared_email(args, db, mode, account, prepared, identities)
    failed = sum(row["status"] in {"failed", "outcome_unknown", "skipped_after_auth_error"} for row in results)
    if failed == len(results) and all(item["status"] == "outcome_unknown" for item in results):
        status = "outcome_unknown"
    else:
        status = "success" if not failed else "failed" if failed == len(results) else "partial"
    return {**base, "status": status, "results": results}


def _mark_application(args, db):
    oid = args.opportunity_id
    if args.action == "reconcile":
        return db.reconcile_delivery_lock(oid, outcome="sent" if args.sent else "retry", note=args.note or "")
    application = db.manual_record_application(oid, channel=args.channel, note=args.note or "",
                                               external_receipt=args.receipt or "")
    if args.channel == "portal" and args.capture_page and db.get_meta("demo_seed") != "1":
        from .delivery.portal_delivery import capture_portal_page
        try:
            captured = capture_portal_page(db, oid)
        except (OSError, RuntimeError, ValueError):
            captured = None
        if captured:
            db.append_application_proof(oid, captured)
            application = db.get_application(oid)
    return application


def _m4(args, db, m0_path):
    action = args.action
    if action == "list-applied":
        return db.list_applications()
    if action == "list-locks":
        return db.list_delivery_locks()
    if action in ("mark-applied", "reconcile"):
        return _mark_application(args, db)

    from .m0 import M0Config
    m0 = _load_m0(m0_path) if m0_path.is_file() else M0Config()
    if action == "plan":
        if args.mode and args.mode not in {"email": ("auto_send", "draft_only"),
                                          "boss": ("auto_send", "prefill_only"),
                                          "portal": ("fill_and_pause",)}.get(args.channel, ()):
            raise ValueError("--mode requires a compatible --channel")
        return _plan_delivery(args, db, m0)
    if db.get_meta("demo_seed") == "1":
        raise ValueError("External delivery is disabled for the demo database")
    channel = args.channel if action == "apply" else action.removeprefix("apply-")
    mode = args.mode or _delivery_mode(m0, channel)
    modes = {"email": ("draft_only", "auto_send"), "boss": ("prefill_only", "auto_send"),
             "portal": ("fill_and_pause",)}
    if mode not in modes[channel]:
        raise ValueError("Invalid delivery mode for channel")
    rows = _batch_rows(db, channel, args.ids)
    provider = args.provider if channel == "email" else ""
    expected = db.get_meta(f"delivery.plan:{channel}")

    def batch_unchanged():
        return expected and expected == _batch_identity(db, _batch_rows(db, channel, args.ids), mode, provider)

    if args.confirm and not batch_unchanged():
        raise ValueError("待投递批次与核对表不一致，请重新运行 m4 plan 后确认")
    if action == "apply" and not args.confirm:
        return {"status": "confirmation_required", "warning": "请运行 m4 plan 并确认后传入 --confirm"}
    if channel == "email":
        return _apply_email(args, db, m0, rows, batch_unchanged if args.confirm else None)
    ids = [row["opportunity_id"] for row in rows]
    if channel == "boss":
        from .delivery.boss_delivery import deliver_boss_batch
        return deliver_boss_batch(db, m0, ids, mode_override=mode, confirmed=args.confirm,
                                  verify_batch=batch_unchanged if args.confirm else None)
    from .delivery.portal_delivery import fill_portal_batch
    return fill_portal_batch(db, m0, ids, verify_batch=batch_unchanged if args.confirm else None)


def _load_m0(path):
    from .m0 import load_m0
    return load_m0(path)


def _auth(args, db, m0_path):
    from .delivery import email_delivery

    from . import auth

    demo_mode = db.get_meta("demo_seed") == "1"
    if args.action == "status":
        try:
            m0 = _load_m0(m0_path)
        except (OSError, ValueError):
            m0 = None
        return auth.get_auth_status(db, m0, check_browser=args.live, check_mail_live=args.live, demo_mode=demo_mode)
    if demo_mode:
        return {"status": "failed", "error": "请在真实工作台中操作连接与授权。"}
    if args.action == "browser":
        if args.resume:
            return auth.resume_browser_auth(
                db, args.platforms, portal_url=args.portal_url,
                disable_boss_auto_greeting=not args.no_disable_greeting,
            )
        return auth.prepare_browser_auth(db, args.platforms, portal_url=args.portal_url)
    if args.verify_only:
        return auth.get_auth_status(db, check_mail_live=True)["mail"]
    if args.open_guide:
        return auth.open_mail_auth_guide(args.provider or "", address=args.address or "")
    prefill = auth.get_auth_status(db)["mail"]["profile_prefill"] if args.address is None else {"from_name": ""}
    address = args.address if args.address is not None else prefill["address"]
    provider = args.provider or email_delivery.infer_mail_provider(address)
    from_name = args.from_name if args.from_name is not None else prefill["from_name"]
    if not email_delivery.validate_email_address(address):
        return {"ok": False, "saved": False, "error": "请通过 --address 指定有效的邮箱地址。"}
    auth_code = os.environ.get("JOBFLOW_MAIL_AUTH_CODE")
    try:
        if auth_code is None:
            if sys.stdin.isatty():
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    auth_code = getpass.getpass("请输入客户端授权码（输入隐藏）: ")
            else:
                auth_code = sys.stdin.readline().removesuffix("\n").removesuffix("\r")
    except (EOFError, OSError, getpass.GetPassWarning):
        auth_code = ""
    if not auth_code:
        return {"ok": False, "saved": False,
                "error": "请通过标准输入或 JOBFLOW_MAIL_AUTH_CODE 提供授权码，或在工作台「连接与授权」填写。"}
    smtp_port = args.smtp_port if args.smtp_port is not None else (587 if args.smtp_security == "starttls" else 465)
    return auth.save_and_verify_mail(
        db, provider=provider, address=address, auth_code=auth_code, from_name=from_name,
        smtp_host=args.smtp_host, smtp_port=smtp_port, smtp_security=args.smtp_security or "",
        imap_host=args.imap_host, imap_port=args.imap_port,
    )


def _readable_auth(result):
    platform_status = {
        "ready": "已就绪", "needs_login": "需要登录", "cooldown_risk": "风控冷却中",
        "unknown": "待确认", "auth_expired": "需要登录", "paused_risk": "需要安全验证",
    }
    lines = []
    mail = result.get("mail", result if "configured" in result else None)
    if mail is not None:
        address = mail["address"] or mail["profile_prefill"]["address"]
        state = "已就绪" if mail["ready"] else "待验证" if mail["configured"] else "待配置"
        lines.append(f"邮箱 · {state}" + (f" · {address}" if address else ""))
        if mail["error"]:
            lines.append(mail["error"])
        if mail.get("permission_note"):
            lines.append(mail["permission_note"])
    if "ego_browser" in result:
        lines.append("内置浏览器 · " + ("已安装" if result["ego_browser"]["installed"] else "未检测到"))
    for name, state in result.get("platforms", {}).items():
        status = state.get("status", "unknown")
        lines.append(f"{state.get('label', name)} · {platform_status.get(status, status)}")
        actions = {"disabled": "已关闭", "already_disabled": "原已关闭", "manual_check_needed": "请在聊天设置中人工核查"}
        if state.get("auto_greeting_action") in actions:
            lines.append("BOSS 自动打招呼 · " + actions[state["auto_greeting_action"]])
        if state.get("cooldown_cleared"):
            lines.append("已解除登录过期冷却")
    lines.extend(f"{index}. {step}" for index, step in enumerate(result.get("steps", []), 1))
    if result.get("url"):
        lines.append(result["url"])
    if result.get("guidance"):
        lines.append(result["guidance"])
    if result.get("saved"):
        lines.append(f"邮箱已验证并保存 · {result['address']}")
    if result.get("error") and mail is not result:
        lines.append(result["error"])
    return "\n".join(lines) or result.get("status", "操作已完成")


def build_parser():
    parser = argparse.ArgumentParser(prog="jobflow", description="Local job search and application workflow")
    parser.add_argument("--db", type=Path, help="Override the JobFlow database path")
    parser.add_argument("--m0", type=Path, help="Override the M0 intent file")
    commands = parser.add_subparsers(dest="command", required=True)

    doctor = commands.add_parser("doctor")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--fix", action="store_true")
    m0 = commands.add_parser("m0").add_subparsers(dest="action", required=True)
    for action in ("show", "validate"):
        m0.add_parser(action).add_argument("--json", action="store_true")
    commands.add_parser("init").add_argument("--force", action="store_true", help="Replace existing M0 configuration")
    migrate = commands.add_parser("migrate")
    migrate.add_argument("--legacy-db", type=Path, default=paths.LOCAL_DIR / "m2/jobs.db")
    migrate.add_argument("--backup-dir", type=Path, default=paths.BACKUP_DIR)

    data = commands.add_parser("data", help="Back up local data or prune stale project caches")
    data_actions = data.add_subparsers(dest="action", required=True)
    data_actions.add_parser("backup").add_argument("--output", "--out", type=Path, required=True)
    prune = data_actions.add_parser("prune")
    prune.add_argument("--older-than-days", "--days", type=int, required=True)
    prune.add_argument("--dry-run", action="store_true")

    auth = commands.add_parser("auth").add_subparsers(dest="action", required=True)
    status = auth.add_parser("status")
    status.add_argument("--live", action="store_true")
    browser = auth.add_parser("browser")
    browser.add_argument("platforms", nargs="+", choices=("boss", "xhs", "shixiseng", "portal", "all"))
    browser.add_argument("--resume", action="store_true")
    browser.add_argument("--portal-url", default="")
    browser.add_argument("--no-disable-greeting", action="store_true")
    mail = auth.add_parser("mail")
    mail_action = mail.add_mutually_exclusive_group()
    mail_action.add_argument("--open-guide", action="store_true")
    mail_action.add_argument("--verify-only", action="store_true")
    mail.add_argument("--provider", choices=("163", "126", "qq", "gmail", "custom"))
    mail.add_argument("--address")
    mail.add_argument("--from-name")
    mail.add_argument("--smtp-host", default="")
    mail.add_argument("--smtp-port", type=int)
    mail.add_argument("--smtp-security", choices=("ssl", "starttls"))
    mail.add_argument("--imap-host", default="")
    mail.add_argument("--imap-port", type=int, default=993)
    for command in (status, browser, mail):
        command.add_argument("--json", action="store_true")

    m2 = commands.add_parser("m2").add_subparsers(dest="action", required=True)
    m2.add_parser("status").add_argument("--json", action="store_true")
    official = m2.add_parser("official")
    official.add_argument("--companies", nargs="+")
    official.add_argument("--no-verify", action="store_true")
    m2.add_parser("boss")
    m2.add_parser("shixiseng")
    sweep = m2.add_parser("sweep")
    sweep.add_argument("--channels", nargs="+", choices=("boss", "xhs", "shixiseng"))
    sweep.add_argument("--include-official", action="store_true")
    sweep.add_argument("--compact", action="store_true")
    sweep.add_argument("--authorized-only", action="store_true")
    commands.add_parser("db").add_subparsers(dest="action", required=True).add_parser("clean-jds")
    xhs = m2.add_parser("xhs")
    xhs.add_argument("--ingest-json", type=Path)
    xhs.add_argument("--poster-texts-json", type=Path)
    m2.add_parser("portal").add_argument("--companies", nargs="+")
    refresh = m2.add_parser("refresh")
    refresh.add_argument("--channels", nargs="+")
    refresh.add_argument("--no-verify", action="store_true")
    refresh.add_argument("--authorized-only", action="store_true")
    m2.add_parser("verify-open")
    add_job = m2.add_parser("add-job")
    for field in ("company", "title"):
        add_job.add_argument(f"--{field}", required=True)
    for field in ("city", "url", "email"):
        add_job.add_argument(f"--{field}", default="")
    add_job.add_argument("--channel", default="manual")
    jd_input = add_job.add_mutually_exclusive_group()
    jd_input.add_argument("--jd-file", type=Path)
    jd_input.add_argument("--jd", default="")
    pending = m2.add_parser("pending-eval")
    pending.add_argument("--limit", type=int, default=80)
    pending.add_argument("--out", type=Path)
    m2.add_parser("apply-eval").add_argument("--input", type=Path, required=True)

    m3 = commands.add_parser("m3").add_subparsers(dest="action", required=True)
    queued = m3.add_parser("list-queued")
    queued.add_argument("--include-existing", action="store_true")
    queued.add_argument("--json", action="store_true")
    inspect = m3.add_parser("inspect-portal")
    inspect.add_argument("opportunity_id")
    inspect.add_argument("--url")
    build = m3.add_parser("build-resume")
    build.add_argument("opportunity_id")
    build.add_argument("--tex", type=Path, required=True)
    build.add_argument("--asset", type=Path, action="append", default=[])
    build.add_argument("--jd-file", type=Path)
    build.add_argument("--replace-latest", action="store_true")
    attach = m3.add_parser("attach-resume")
    attach.add_argument("opportunity_id")
    attach.add_argument("--pdf", type=Path, required=True)
    attach.add_argument("--max-pages", type=int, default=1)
    attach.add_argument("--check-ats", action="store_true")
    save = m3.add_parser("save-material")
    save.add_argument("opportunity_id")
    save.add_argument("--input", type=Path, required=True)
    materials = m3.add_parser("list-materials")
    materials.add_argument("--review-status", choices=("draft", "approved"))
    materials.add_argument("--json", action="store_true")

    m4 = commands.add_parser("m4").add_subparsers(dest="action", required=True)
    plan = m4.add_parser("plan")
    plan.add_argument("--channel", choices=("all", "email", "boss", "portal"), default="all")
    plan.add_argument("--ids", nargs="+")
    plan.add_argument("--mode", choices=("draft_only", "auto_send", "prefill_only", "fill_and_pause"))
    plan.add_argument("--provider", choices=("imap", "gmail"), default="imap")
    apply = m4.add_parser("apply")
    apply.add_argument("--channel", choices=("email", "boss", "portal"), required=True)
    apply.add_argument("--ids", nargs="+")
    apply.add_argument("--mode", choices=("draft_only", "auto_send", "prefill_only", "fill_and_pause"))
    apply.add_argument("--provider", choices=("imap", "gmail"), default="imap")
    apply.add_argument("--confirm", action="store_true")
    email = m4.add_parser("apply-email")
    email.add_argument("--mode", choices=("draft_only", "auto_send"))
    email.add_argument("--provider", choices=("imap", "gmail"), default="imap")
    boss = m4.add_parser("apply-boss")
    boss.add_argument("--mode", choices=("prefill_only", "auto_send"))
    portal = m4.add_parser("apply-portal")
    portal.set_defaults(mode=None, confirm=False)
    for command in (email, boss, portal):
        command.add_argument("--ids", nargs="+")
    for command in (email, boss):
        command.add_argument("--confirm", action="store_true")
    mark = m4.add_parser("mark-applied")
    mark.add_argument("opportunity_id")
    mark.add_argument("--channel", required=True, choices=("email", "boss", "portal", "zhilian", "51job", "liepin", "shixiseng", "other", "manual", "wechat", "dm", "referral_code"))
    mark.add_argument("--note")
    mark.add_argument("--receipt")
    mark.add_argument("--capture-page", action="store_true")
    reconcile = m4.add_parser("reconcile")
    reconcile.add_argument("opportunity_id")
    reconcile.add_argument("--note")
    resolution = reconcile.add_mutually_exclusive_group(required=True)
    resolution.add_argument("--sent", action="store_true")
    resolution.add_argument("--retry", action="store_true")
    m4.add_parser("list-applied").add_argument("--json", action="store_true")

    m4.add_parser("list-locks").add_argument("--json", action="store_true")

    web = commands.add_parser("web")
    web.add_argument("action", nargs="?", choices=("start", "stop", "status", "open", "ensure"), default=None)
    web.add_argument("--foreground", action="store_true")
    web.add_argument("--db", type=Path, dest="web_db")
    web.add_argument("--host", default="127.0.0.1")
    web.add_argument("--port", type=int)
    web.add_argument("--demo", action="store_true")
    commands.add_parser("seed-demo").add_argument("--db", type=Path, dest="demo_db")
    return parser


def _m0_report(args, m0_path):
    from .filters import split_employment
    from .m0 import has_usable_search_scope

    report = {"valid": False, "configured": False, "usable_scope": False,
              "m0_search_hash": None, "warnings": [], "error": None}
    try:
        cfg = _load_m0(m0_path)
    except FileNotFoundError:
        report["error"] = "尚未配置求职意向。运行 python3 bootstrap.py --init 后填写配置。"
        return report
    except (OSError, ValueError) as error:
        mark = getattr(error.__cause__, "problem_mark", None)
        location = f"（第 {mark.line + 1} 行，第 {mark.column + 1} 列）" if mark else ""
        hint = ("monthly_salary_min 使用千元/月（K），请填写数值。"
                if str(error).startswith("monthly_salary_min ") else "请检查 M0 YAML 字段和格式。")
        report["error"] = f"无法读取或解析求职意向{location}。{hint}"
        return report
    report.update(valid=True, configured=cfg.is_configured(), usable_scope=has_usable_search_scope(cfg),
                  m0_search_hash=cfg.m0_search_hash())
    warnings = report["warnings"]
    if not report["usable_scope"]:
        warnings.append("尚无可用寻岗范围。请添加城市、关键词或匹配官网注册表的公司。")
    if cfg.collect.official_companies_list:
        if cfg.collect.official_companies_mode in {"include", "exclude"}:
            from .collectors.official_runner import load_official_registry, select_companies
            registry = load_official_registry()
            if any(not select_companies(registry, cfg, [name]) for name in cfg.collect.official_companies_list):
                warnings.append("部分官网公司未命中已启用的官网注册表。")
        else:
            warnings.append("当前官网模式忽略公司列表。请使用 include 或 exclude。")
    if split_employment(cfg.collect.employment_types)[2]:
        warnings.append("用工类型含未识别的值。请检查 collect.employment_types。")
    if cfg.rules.excluded_jd_keywords:
        warnings.append("JD 排除词会匹配整篇正文。仅用此字段填写绝对黑名单词。")
    if args.action == "show":
        report["config"] = asdict(cfg)
    return report


class _ReadOnlyDB(JobFlowDB):
    def __init__(self, db_path):
        self.db_path = db_path
        # A closed WAL database can be queried without creating new WAL/SHM files.
        self._connection = sqlite3.connect(_read_only_uri(db_path), uri=True, timeout=1)
        self._connection.row_factory = sqlite3.Row


def _prepare_new_db(db_path):
    if os.name != "posix" or db_path.exists():
        return
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        descriptor = os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return
    os.close(descriptor)
    paths.ensure_private_file_permissions(db_path)
    # SQLite inherits the main database's mode when creating WAL and SHM files.


def _readonly_command(args):
    if args.command == "auth":
        return args.action == "status" and not args.live
    return getattr(args, "action", "") in {
        "m2": {"status"}, "m3": {"list-queued", "list-materials"},
        "m4": {"plan", "list-applied", "list-locks"},
    }.get(args.command, ())


def _execute_web(args, db_path, m0_path):
    from .web import daemon

    explicit_db = getattr(args, "web_db", None) or getattr(args, "demo_db", None) or args.db
    demo = args.command == "seed-demo" or args.demo
    if demo:
        db_path = paths.validate_demo_db_path(explicit_db or paths.default_demo_db_path(),
                                              real_db_path=paths.default_db_path(), local_dir=paths.LOCAL_DIR)
        paths.validate_demo_db_path(db_path, real_db_path=paths.DB_PATH, local_dir=paths.REPO_ROOT / "resume")
        for suffix in ("-wal", "-shm", "-journal"):
            paths.validate_demo_db_path(db_path.with_name(db_path.name + suffix),
                                        real_db_path=paths.DB_PATH, local_dir=paths.LOCAL_DIR)
    elif explicit_db:
        db_path = explicit_db.resolve()
    if args.command == "seed-demo":
        from .demo import seed_demo_db
        return seed_demo_db(db_path)

    port = args.port if args.port is not None else 8787
    port_explicit = args.port is not None
    identity = {"demo_mode": demo, "port_explicit": port_explicit}
    if args.action and not args.foreground:
        if args.action == "stop":
            return daemon.stop_daemon(args.host, port, db_path, **identity)
        if args.action == "status":
            return daemon.daemon_status(args.host, port, db_path, **identity)
        operation = {"open": daemon.open_workbench, "start": daemon.start_daemon,
                     "ensure": daemon.ensure_daemon}[args.action]
        return operation(args.host, port, db_path, **identity, m0_path=None if demo else args.m0)
    if args.action not in (None, "start", "ensure"):
        raise ValueError("--foreground 仅适用于启动工作台")

    from .web.server import serve_kanban
    from errno import EADDRINUSE

    if not port_explicit:
        active = daemon.daemon_status(args.host, port, db_path, **identity)
        if active["running"]:
            return {"status": "already_running", **active}
    ports = [port] if port_explicit else range(8787, 8800)
    prepared = False
    for port in ports:
        active = daemon.daemon_status(args.host, port, db_path, demo_mode=demo)
        if active["running"]:
            return {"status": "already_running", **active}
        if not active["occupied"]:
            if not prepared:
                if demo:
                    from .demo import seed_demo_db
                    seed_demo_db(db_path, reset=False)
                    m0_path = paths.M0_EXAMPLE_PATH
                else:
                    _prepare_new_db(db_path)
                prepared = True
            try:
                serve_kanban(db_path, m0_path, host=args.host, port=port, demo_mode=demo)
                return None
            except OSError as error:
                if error.errno not in (EADDRINUSE, 10048):
                    raise
        if port_explicit:
            raise RuntimeError(daemon._conflict(port, daemon._probe_health(args.host, port)))
    raise RuntimeError("端口 8787–8799 均已占用，请使用 --port 选择其他端口")


def _execute(args, db_path, m0_path):
    if args.command == "doctor":
        return _doctor(db_path, m0_path, fix=args.fix)
    if args.command == "m0":
        return _m0_report(args, m0_path)
    if args.command == "init":
        _prepare_new_db(db_path)
        with JobFlowDB(db_path):
            status = _write_initial_m0(m0_path, force=args.force, example=True)
        return {"db_path": str(db_path), "m0_path": str(m0_path), "m0_status": status}
    if args.command == "migrate":
        legacy = args.legacy_db.resolve(strict=True)
        if legacy != db_path:
            _prepare_new_db(db_path)
        result = migrate_from_legacy_m2(legacy, db_path, backup_dir=args.backup_dir)
        return {**result, "m0_path": str(m0_path), "m0_status": _write_initial_m0(m0_path)}
    if args.command in ("seed-demo", "web"):
        return _execute_web(args, db_path, m0_path)

    if args.command == "data":
        from .data_lifecycle import backup, prune
        if args.action == "backup":
            return backup(db_path, m0_path, args.output)
        if not db_path.is_file():
            return {"dry_run": args.dry_run, "candidates": [], "removed": []}
        with (_ReadOnlyDB(db_path) if args.dry_run else JobFlowDB(db_path)) as db:
            return prune(db, args.older_than_days, dry_run=args.dry_run)

    m0 = None
    if args.command == "m2":
        from .m0 import M0Config, has_usable_search_scope
        if args.action in {"status", "sweep", "refresh"}:
            try:
                m0 = _load_m0(m0_path)
            except (OSError, ValueError):
                m0 = M0Config()
            if args.action != "status" and not db_path.is_file() and not has_usable_search_scope(m0):
                from .lifecycle import skipped_summary
                return skipped_summary("blank_m0")
        else:
            m0 = _load_m0(args.m0) if m0_path.is_file() or args.action != "add-job" else M0Config()

    if _readonly_command(args):
        db_context = _ReadOnlyDB(db_path) if db_path.is_file() else JobFlowDB(Path(":memory:"))
    else:
        _prepare_new_db(db_path)
        db_context = JobFlowDB(db_path)
    with db_context as db:
        if args.command == "auth":
            return _auth(args, db, m0_path)
        if args.command == "db":
            return {"orphans": db.repair_orphan_sources(), "jds": db.backfill_formatted_jds()}
        if args.command == "m2":
            return _m2(args, db, m0)
        if args.command == "m3":
            return _m3(args, db)
        return _m4(args, db, m0_path)


def _readable(args, result):
    if args.command == "auth":
        return _readable_auth(result)
    if args.command == "doctor":
        return _readable_doctor(result)
    if args.command == "m0":
        if result["error"]:
            return result["error"]
        lines = ["求职意向已配置" if result["configured"] else "求职意向模板尚未填写"]
        lines.extend(f"⚠ {warning}" for warning in result["warnings"])
        if "config" in result:
            lines.append(_json(result["config"]))
        return "\n".join(lines)
    action = getattr(args, "action", "")
    if action == "sweep" and args.compact:
        posters = result["poster_needed_paths"]
        needs_ai = "yes" if result["needs_ai_eval"] else "no"
        lines = [
            f"SWEEP status={result['status']} new={result['new_count']} updated={result['updated_count']} "
            f"pending_eval={result['pending_eval_count']} posters={len(posters)} "
            f"dedup={result['needs_jd_dedup_count']} needs_ai={needs_ai}"
            + (f" stop_reason={result['stop_reason']}" if result.get("stop_reason") else "")
            + "".join(f" {name}={status}" for name, status in result.get("auth_alerts", {}).items())
        ]
        for name, channel in result["channels"].items():
            lines.append(f"{name} status={channel['status']} fetched={channel['fetched_count']} "
                         f"new={channel['new_count']} updated={channel['updated_count']}")
        if posters:
            lines.append("POSTERS " + json.dumps(posters, ensure_ascii=False, separators=(",", ":")))
        return "\n".join(lines)
    if action == "status" and args.command == "m2":
        return "\n".join([
            "Opportunities  " + "  ".join(f"{key}={count}" for key, count in result["counts"].items()),
            "Materials  " + "  ".join(f"{key}={count}" for key, count in result["materials"].items()),
            f"Applications  {result['application_count']}",
            f"Last full refresh  {result['last_full_run_at'] or 'none'}",
            f"M0 changed  {'yes' if result['m0_changed'] else 'no'}",
        ])
    if action in ("list-queued", "list-materials", "list-applied"):
        return "\n".join("  ".join(str(row[key]) for key in (
            "opportunity_id", "company_name", "job_title", "channel_type", "review_status",
            "applied_channel", "applied_at", "stage_note",
        ) if key in row) for row in result) or "No records."
    if action in ("apply-email", "apply") and isinstance(result.get("manifest"), str):
        display = {key: value for key, value in result.items() if key != "manifest"}
        return result["manifest"] + "\n" + _json(display)
    return result if isinstance(result, str) else _json(result)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    for attr in ("db", "m0", "demo_db", "web_db"):
        path = getattr(args, attr, None)
        if path is not None:
            setattr(args, attr, path.expanduser().absolute())
    db_path = args.db.resolve() if args.db else paths.default_db_path()
    m0_path = args.m0 or paths.default_m0_path()
    try:
        result = _execute(args, db_path, m0_path)
    except ModuleNotFoundError as error:
        parser.exit(2, f"缺少运行依赖（{error.name}），请先运行 python3 bootstrap.py --init，"
                       "并使用 .venv/bin/python（Windows 为 .venv\\Scripts\\python.exe）运行 jobflow。\n")
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(2, f"jobflow: {error}\n")
    if result is not None:
        print(_json(result) if getattr(args, "json", False) else _readable(args, result))
    return 2 if args.command == "m0" and not result["valid"] else 0
