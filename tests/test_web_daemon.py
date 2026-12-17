from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import stat
import subprocess
from threading import Thread

import pytest

from jobflow import cli
from jobflow.db import JobFlowDB
from jobflow.web import daemon

from .test_web_api import request, running_server


HOST = "127.0.0.1"


@pytest.fixture
def unused_port():
    with socket.socket() as reservation:
        reservation.bind((HOST, 0))
        return reservation.getsockname()[1]


@pytest.fixture
def daemon_children(monkeypatch):
    popen = subprocess.Popen
    children = {}

    def launch(*args, **kwargs):
        child = popen(*args, **kwargs)
        children[child.pid] = child
        return child

    monkeypatch.setattr(daemon.subprocess, "Popen", launch)
    yield children
    for child in children.values():
        if child.poll() is None:
            child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def assert_health(ready, path, demo_mode):
    status, _, health = request(ready["port"], "GET", "/api/health")
    assert status == 200
    assert health == {
        "ok": True, "app": "jobflow", "pid": ready["pid"], "port": ready["port"],
        "db_path": str(path), "demo_mode": demo_mode, "started_at": ready["started_at"],
    }


def test_detached_daemons_coexist_without_mode_switch(tmp_path, unused_port, daemon_children):
    port = unused_port
    live_db, demo_db = tmp_path / "live" / "live.db", tmp_path / "demo" / "demo.db"
    with JobFlowDB(live_db) as db:
        db.set_meta("test.live_marker", "preserved")

    assert daemon.daemon_status(HOST, port, live_db)["running"] is False
    started = daemon.start_daemon(HOST, port, live_db)
    assert started["status"] == "started"
    assert started["running"] is True
    live_pid = started["pid"]
    state_path = daemon.state_path_for(live_db)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state == daemon.daemon_status(HOST, port, live_db)
    if os.name == "posix":
        assert os.getsid(live_pid) == live_pid
        assert stat.S_IMODE(state_path.stat().st_mode) == 0o600
    assert_health(started, live_db, False)
    assert daemon.ensure_daemon(HOST, port, live_db) == {"status": "already_running", **state}
    assert set(daemon_children) == {live_pid}
    with pytest.raises(RuntimeError, match="无法核验"):
        daemon.stop_daemon(HOST, port, demo_db)
    assert_health(started, live_db, False)

    assert daemon.daemon_status(HOST, port, demo_db, demo_mode=True)["occupied"]
    assert not demo_db.parent.exists()
    with pytest.raises(RuntimeError, match="真实工作台"):
        daemon.ensure_daemon(HOST, port, demo_db, demo_mode=True, port_explicit=True)

    demo = daemon.ensure_daemon(HOST, port, demo_db, demo_mode=True)
    assert demo["status"] == "started"
    assert demo["pid"] != live_pid
    assert demo["port"] != port
    assert_health(started, live_db, False)
    assert_health(demo, demo_db, True)
    status, _, summary = request(demo["port"], "GET", "/api/summary")
    assert status == 200 and summary["demo_mode"] is True
    assert summary["counts"]["candidate"] > 0
    with JobFlowDB(demo_db) as db:
        assert db.get_meta("demo_seed") == "1"
        assert db.get_meta("test.live_marker") != "preserved"

    assert daemon.ensure_daemon(HOST, port, demo_db, demo_mode=True)["pid"] == demo["pid"]
    with pytest.raises(RuntimeError, match="演示工作台"):
        daemon.start_daemon(HOST, demo["port"], live_db)
    with pytest.raises(RuntimeError, match="演示工作台"):
        daemon.stop_daemon(HOST, demo["port"], demo_db)
    live = daemon.ensure_daemon(HOST, port, live_db)
    assert live["status"] == "already_running"
    assert live["pid"] == live_pid
    assert_health(live, live_db, False)
    with JobFlowDB(live_db) as db:
        assert db.get_meta("test.live_marker") == "preserved"
        assert db.get_meta("demo_seed") != "1"
        assert db.list_opportunities() == []

    stopped = daemon.stop_daemon(HOST, port, live_db)
    assert stopped["status"] == "stopped"
    assert stopped["running"] is False
    exit_code = daemon_children[live["pid"]].wait(timeout=5)
    if os.name == "posix":
        assert exit_code == 0  # SIGTERM reached the graceful shutdown handler.
    assert not state_path.exists()
    assert not daemon.daemon_status(HOST, port, live_db)["running"]
    assert daemon.stop_daemon(HOST, port, live_db)["status"] == "not_running"
    assert_health(demo, demo_db, True)
    assert daemon.stop_daemon(HOST, port, demo_db, True, port_explicit=False)["status"] == "stopped"


@pytest.mark.parametrize("action", ["start", "ensure"])
def test_detached_cli_honors_explicit_m0(action, tmp_path, unused_port, daemon_children, monkeypatch):
    db_path = tmp_path / "jobs.db"
    configured = tmp_path / "custom-intent.yaml"
    configured.write_text("intent_name: Explicit CLI intent\ncollect:\n  cities: [上海]\n", encoding="utf-8")
    fallback = tmp_path / "fallback-intent.yaml"
    fallback.write_text("intent_name: Environment fallback\ncollect:\n  cities: [杭州]\n", encoding="utf-8")
    monkeypatch.setenv("JOBFLOW_M0", str(fallback))

    assert cli.main(["--m0", str(configured), "web", action, "--db", str(db_path),
                     "--port", str(unused_port)]) == 0
    status, _, intent = request(unused_port, "GET", "/api/intent")
    assert status == 200
    assert intent["intent_name"] == "Explicit CLI intent"
    assert intent["location"]["cities"] == ["上海"]
    assert daemon.stop_daemon(HOST, unused_port, db_path)["status"] == "stopped"


def test_foreign_port_is_rejected_without_signaling_stale_pid(tmp_path, monkeypatch):
    class OtherApp(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"app":"other","ok":true}')

        def log_message(self, *_args):
            pass

    def unexpected_signal(*_args):
        pytest.fail("A process without a JobFlow health response must never be signaled")

    monkeypatch.setattr(daemon.os, "kill", unexpected_signal)
    db_path = tmp_path / "jobs.db"
    with ThreadingHTTPServer((HOST, 0), OtherApp) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        port = server.server_port
        state_path = daemon.state_path_for(db_path)
        stale_state = json.dumps({"host": HOST, "port": port, "pid": os.getpid() + 1})
        try:
            state_path.write_text(stale_state, encoding="utf-8")
            assert daemon.daemon_status(HOST, port, db_path)["running"] is False
            with pytest.raises(RuntimeError, match="--port"):
                daemon.start_daemon(HOST, port, db_path)
            with pytest.raises(RuntimeError, match="无法核验"):
                daemon.stop_daemon(HOST, port, db_path)
            assert state_path.read_text(encoding="utf-8") == stale_state
            assert request(port, "GET", "/api/health")[2] == {"app": "other", "ok": True}
            assert not db_path.exists()
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(("invalid_yaml", "error_detail"), [
    ("collect: [\n", "expected"),
    ("collect:\n  unknown_field: true\n", "unknown_field"),
], ids=["yaml-syntax", "unknown-field"])
def test_corrupt_m0_degrades_and_recovers_without_restart(tmp_path, monkeypatch, invalid_yaml, error_detail):
    m0_path = tmp_path / "m0-intent.yaml"
    m0_path.write_text(invalid_yaml, encoding="utf-8")
    monkeypatch.setattr("jobflow.sensitive.SENSITIVE_PROFILE_PATH", tmp_path / "sensitive-profile.yaml")
    profile_paths = {
        "profile_path": tmp_path / "profile.md", "m1_dir": tmp_path / "m1",
        "resume_content_path": tmp_path / "content.tex", "resume_photo_path": tmp_path / "photo.jpg",
    }
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths,
                        m0_path=m0_path, mail_env_path=tmp_path / "mail.env") as port:
        status, _, summary = request(port, "GET", "/api/summary")
        assert status == 200
        assert "求职意向配置无法读取" in summary["m0_error"]
        assert error_detail not in summary["m0_error"]
        assert summary["workflow"]["m3_trigger"] == "manual_select"
        assert summary["pipeline_steps"][1]["alert"] is False
        status, _, intent = request(port, "GET", "/api/intent")
        assert status == 200 and intent["m0_error"] == summary["m0_error"]

        m0_path.write_text("collect:\n  cities: [上海]\n", encoding="utf-8")
        status, _, repaired_summary = request(port, "GET", "/api/summary")
        assert status == 200 and repaired_summary["m0_error"] == ""
        status, _, repaired_intent = request(port, "GET", "/api/intent")
        assert status == 200 and repaired_intent["location"]["cities"] == ["上海"]
