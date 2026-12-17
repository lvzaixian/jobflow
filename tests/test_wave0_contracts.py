from contextlib import closing
import json
import os
import sqlite3
import stat
import subprocess
import sys

import pytest

from jobflow import auth, cli, lifecycle, paths
from jobflow.db import JobFlowDB
from jobflow.filters import split_employment
from jobflow.m0 import M0Config, has_usable_search_scope, m0_state, save_m0
from jobflow.safety import SafetyGuard
from jobflow.web import daemon


@pytest.fixture(autouse=True)
def isolate_cli(tmp_path, monkeypatch):
    root = tmp_path / ".local"
    monkeypatch.setattr(paths, "LOCAL_DIR", root)
    monkeypatch.setattr(paths, "DB_PATH", root / "jobflow.db")
    monkeypatch.setattr(paths, "MAIL_ENV_PATH", root / "mail.env")
    monkeypatch.setattr(paths, "SENSITIVE_PROFILE_PATH", root / "sensitive-profile.yaml")
    monkeypatch.setattr(paths, "PROOF_DIR", root / "proofs")
    monkeypatch.setenv("JOBFLOW_DB", str(root / "jobflow.db"))
    monkeypatch.setenv("JOBFLOW_M0", str(root / "m0-intent.yaml"))
    monkeypatch.setattr(daemon, "_probe_health", lambda *a, **kw: None)
    monkeypatch.setattr(daemon, "_port_open", lambda *a: False)
    monkeypatch.setattr(auth, "_mail_status", lambda *a: {"configured": False, "ready": False,
                        "state": "needs_setup", "address": "", "error": "",
                        "profile_prefill": {"address": ""}})
    monkeypatch.setattr(auth, "count_sensitive_profile_fields", lambda **kw: 0)
    monkeypatch.setattr(cli, "sensitive_profile_health", lambda: {"exists": False, "fields_count": 0})


READ_ONLY = [
    ["web", "status"], ["auth", "status", "--json"], ["m2", "status", "--json"],
    ["m3", "list-queued"], ["m3", "list-materials"], ["m4", "plan"],
    ["m4", "list-applied"], ["m4", "list-locks"],
]


def test_readonly_commands_do_not_create_blank_directory():
    for command in [*READ_ONLY, ["doctor"]]:
        assert cli.main(command) == 0
        assert not paths.LOCAL_DIR.exists()


def test_readonly_commands_keep_v2_database_unmodified():
    with JobFlowDB(paths.DB_PATH):
        pass
    with closing(sqlite3.connect(paths.DB_PATH)) as connection, connection:
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA user_version=2")
        connection.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
        connection.execute("ALTER TABLE materials DROP COLUMN extra_attachments_json")
        connection.execute("ALTER TABLE applications DROP COLUMN proofs_json")
    original = {path.name: path.read_bytes() for path in paths.LOCAL_DIR.iterdir()}
    for command in READ_ONLY:
        assert cli.main(command) == 0
    assert {path.name: path.read_bytes() for path in paths.LOCAL_DIR.iterdir()} == original


def test_cli_first_db_uses_private_permissions(monkeypatch):
    if os.name != "posix":
        pytest.skip("POSIX file modes")
    monkeypatch.setattr(cli.paths, "M0_EXAMPLE_PATH", paths.REPO_ROOT / "config/m0-intent.example.yaml")
    assert cli.main(["init"]) == 0
    assert stat.S_IMODE(paths.DB_PATH.stat().st_mode) == 0o600
    with JobFlowDB(paths.DB_PATH) as db:
        db.set_meta("test", "test")
        for suffix in ("-wal", "-shm"):
            assert stat.S_IMODE(paths.DB_PATH.with_name(paths.DB_PATH.name + suffix).stat().st_mode) == 0o600


def test_demo_cli_uses_one_default_and_rejects_aliases(tmp_path, monkeypatch):
    from jobflow import demo
    from jobflow.web import server

    demo_path = paths.default_demo_db_path(tmp_path)
    monkeypatch.setattr(paths, "default_demo_db_path", lambda: demo_path)
    used = []

    def seed(db_path, **kwargs):
        used.append(db_path)
        return {}

    def web(host, port, db_path, *, demo_mode, **kwargs):
        assert demo_mode
        used.append(db_path)
        return {"occupied": False, "running": False}

    monkeypatch.setattr(demo, "seed_demo_db", seed)
    monkeypatch.setattr(server, "serve_kanban", lambda db_path, *a, **kw: used.append(db_path))
    for method in ("ensure_daemon", "open_workbench", "daemon_status", "stop_daemon"):
        monkeypatch.setattr(daemon, method, web)
    for command in (["seed-demo"], ["web", "--demo"], *(["web", action, "--demo"] for action in
                    ("ensure", "open", "status", "stop"))):
        assert cli.main(command) == 0
    assert used and set(used) == {demo_path}
    assert not paths.LOCAL_DIR.exists()

    paths.LOCAL_DIR.mkdir()
    paths.DB_PATH.touch()
    symlink = tmp_path / "linked-dir"
    symlink.symlink_to(paths.LOCAL_DIR, target_is_directory=True)
    hardlink = tmp_path / "linked.db"
    os.link(paths.DB_PATH, hardlink)
    for alias in (paths.DB_PATH, hardlink, symlink / "demo.db", symlink / ".." / "demo.db"):
        with pytest.raises(SystemExit) as error:
            cli.main(["seed-demo", "--db", str(alias)])
        assert error.value.code == 2
    assert not paths.DB_PATH.read_bytes()


def test_missing_yaml_help_doctor_and_actionable_error():
    script = "import sys; sys.modules['yaml'] = None; from jobflow.cli import main; sys.exit(main())"
    for args, code in [(["--help"], 0), (["doctor"], 0), (["m0", "show"], 2)]:
        result = subprocess.run([sys.executable, "-c", script, *args], capture_output=True, text=True, timeout=15)
        assert result.returncode == code, result.stderr
        if args == ["doctor"]:
            assert "✖ PyYAML 缺失" in result.stdout
        if code == 2:
            assert "python3 bootstrap.py --init" in result.stderr
            assert "Traceback" not in result.stderr


@pytest.mark.parametrize(("code", "stdout", "stderr", "version"), [
    (0, "  ", "\n ego-browser 1.2\n chromium", "ego-browser 1.2"),
    (0, "v1\n v2", "v3", "v1"), (0, " ", "\n", None), (1, "", "wrong", None),
])
def test_doctor_version_probe(tmp_path, monkeypatch, code, stdout, stderr, version):
    monkeypatch.setattr(cli.shutil, "which", lambda name: name if name == "ego-browser" else None)
    monkeypatch.setattr(cli.subprocess, "run", lambda args, **kwargs: subprocess.CompletedProcess(args, code, stdout, stderr))
    report = cli._doctor(tmp_path / "db", tmp_path / "m0")
    assert report["checks"]["ego_browser_version"] == report["ego_browser_version"] == version


def test_doctor_safe_local_repairs(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "REPO_ROOT", tmp_path)
    skill = tmp_path / "skills" / "jobflow-example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Example", encoding="utf-8")
    target = tmp_path / ".agents" / "skills" / skill.name
    target.parent.mkdir(parents=True)
    target.symlink_to("missing", target_is_directory=True)
    paths.LOCAL_DIR.mkdir()
    paths.MAIL_ENV_PATH.write_text("synthetic", encoding="utf-8")
    paths.MAIL_ENV_PATH.chmod(0o644)

    assert cli.main(["doctor"]) == 0
    assert target.is_symlink() and not target.exists()
    assert cli.main(["doctor", "--fix"]) == 0
    assert target.resolve() == skill
    assert paths.MAIL_ENV_PATH.read_text(encoding="utf-8") == "synthetic"
    if os.name == "posix":
        assert stat.S_IMODE(paths.MAIL_ENV_PATH.stat().st_mode) == 0o600
    assert cli._doctor(paths.DB_PATH, paths.default_m0_path(), fix=True)["repaired_permissions"] == []


def test_m0_validation_state_and_salary_contract(tmp_path, capsys):
    config = tmp_path / "intent.yaml"
    command = ["--m0", str(config), "m0", "validate", "--json"]
    assert m0_state(config) == "missing"
    assert cli.main(command) == 2
    assert json.loads(capsys.readouterr().out)["valid"] is False
    save_m0(M0Config(), config)
    assert m0_state(config) == "blank"
    assert cli.main(command) == 0
    assert json.loads(capsys.readouterr().out)["usable_scope"] is False
    config.write_text("collect: {cities: [上海]}\nrules: {monthly_salary_min: 3000}\n", encoding="utf-8")
    assert m0_state(config) == "valid"
    assert cli.main(command) == 0
    assert json.loads(capsys.readouterr().out)["usable_scope"]
    assert cli.main(["--m0", str(config), "m0", "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["rules"]["monthly_salary_min"] == 3000
    config.write_text("rules: {monthly_salary_min: 3K元}\n", encoding="utf-8")
    assert m0_state(config) == "corrupt"
    assert cli.main(command) == 2
    assert "3K元" not in capsys.readouterr().out


def test_scope_and_employment_aliases():
    assert split_employment(["暑期实习", "日常实习", "全职", "校招", "2027届", "科研助理"]) == (
        ["internship", "internship", "full_time"], ["campus", "2027届"], ["科研助理"],
    )
    cfg = M0Config()
    cfg.semantic.target_roles = "产品"
    cfg.collect.official_companies_list = ["missing-company"]
    assert cfg.is_configured()
    assert not has_usable_search_scope(cfg)
    cfg.collect.official_companies_mode = "include"
    assert not has_usable_search_scope(cfg)


@pytest.mark.parametrize("content", [None, "collect: {}\n", "collect: [\n", "semantic: {target_roles: 产品}\n"])
def test_blank_scope_commands_never_collect(content, monkeypatch, capsys, tmp_path):
    def unexpected(*a, **kw):
        pytest.fail("Blank M0 attempted collection")

    for name in ("collect_official", "collect_boss", "collect_xhs", "collect_shixiseng", "collect_portal",
                 "verify_open_opportunities"):
        monkeypatch.setattr(lifecycle, name, unexpected)
    config = tmp_path / "m0.yaml"
    if content is not None:
        config.write_text(content, encoding="utf-8")
    assert cli.main(["--m0", str(config), "m2", "sweep", "--authorized-only", "--compact"]) == 0
    assert "needs_ai=no stop_reason=blank_m0" in capsys.readouterr().out
    assert cli.main(["--m0", str(config), "m2", "refresh"]) == 0
    assert json.loads(capsys.readouterr().out)["stop_reason"] == "blank_m0"
    assert not paths.LOCAL_DIR.exists()


def test_authorized_sweep_ttl_and_auth_are_independent(tmp_path, monkeypatch, capsys):
    cfg = M0Config()
    cfg.collect.keywords["default"] = ["产品"]
    config = tmp_path / "intent.yaml"
    save_m0(cfg, config)
    calls = []

    def official(*a, **kw):
        calls.append(1)
        return {"status": "success", "fetched_count": 0, "new_count": 0, "updated_count": 0}

    monkeypatch.setattr(lifecycle, "run_official_refresh", official)
    with JobFlowDB(paths.DB_PATH) as db:
        db.finish_crawl_run(db.start_crawl_run("official", cfg.m0_search_hash()), status="success")
        SafetyGuard(db).set_cooldown("boss", "auth_expired")
        command = ["--m0", str(config), "m2", "sweep", "--authorized-only", "--compact"]
        assert cli.main(command) == 0
        assert not calls
        assert "needs_ai=no boss=auth_expired" in capsys.readouterr().out.splitlines()[0]
        assert cli.main([*command, "--include-official"]) == 0
        assert calls == [1]


def test_skipped_refresh_preserves_baseline(monkeypatch):
    cfg = M0Config()
    cfg.collect.keywords["default"] = ["产品"]
    cfg.collect.channels = {channel: {"enabled": False} for channel in lifecycle.CHANNELS}
    monkeypatch.setattr(lifecycle, "verify_open_opportunities", lambda *a, **kw: pytest.fail("Skipped refresh verified URLs"))
    with JobFlowDB(paths.DB_PATH) as db:
        db.set_meta("last_full_run_at", "original time")
        db.set_meta("last_full_m0_hash", "original hash")
        result = lifecycle.run_full_refresh(db, cfg)
        assert result["status"] == "skipped"
        assert db.get_meta("last_full_run_at") == "original time"
        assert db.get_meta("last_full_m0_hash") == "original hash"


@pytest.mark.parametrize(("employment", "city", "jd", "conflict"), [
    ("full_time", "上海", "Visiting Researcher", "用工类型"),
    ("unknown", "", "Visiting Researcher", ""),
    ("internship", "上海", "明确到办公室工作", "地点"),
    ("internship", "上海", "支持远程", ""),
])
def test_filters_keep_unknowns_and_enforce_known_values(employment, city, jd, conflict):
    from types import SimpleNamespace
    from jobflow.filters import _location_or_type_conflict

    cfg = M0Config()
    cfg.collect.employment_types = ["2027届", "暑期实习", "其他资格"]
    cfg.collect.cities = ["远程"] if employment != "full_time" else []
    opp = SimpleNamespace(employment_type=employment, city=city, job_title=jd,
                          clean_full_jd=jd, attendance_terms="")
    result = _location_or_type_conflict(opp, [], cfg.collect)
    assert conflict in result if conflict else result == ""


def test_implicit_start_retries_bind_race(tmp_path, monkeypatch):
    attempts = []

    def start(host, port, db_path, demo_mode, wait_seconds, m0_path):
        attempts.append(port)
        if port == 8787:
            raise daemon._PortOccupied("occupied after bind race")
        return {"status": "started", "port": port}

    monkeypatch.setattr(daemon, "_start_on_port", start)
    assert daemon.ensure_daemon("127.0.0.1", 8787, tmp_path / "custom.db")["port"] == 8788
    assert attempts == [8787, 8788]
