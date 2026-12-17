"""Detached local workbench process lifecycle."""

from __future__ import annotations

from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
import time
import webbrowser

from ..normalize import utc_now_iso
from ..paths import DEMO_DB_PATH, REPO_ROOT, atomic_write_text, default_db_path, safe_json_loads, validate_demo_db_path


def runtime_dir_for(db_path: Path, create: bool = True) -> Path:
    return _runtime_dir(db_path.parent / "runtime", create)


def _runtime_dir(directory: Path, create: bool) -> Path:
    if not create:
        return directory
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and stat.S_IMODE(directory.stat().st_mode) != 0o700:
        directory.chmod(0o700)
    return directory


def _web_runtime_dir(db_path: Path, create: bool) -> Path:
    runtime = runtime_dir_for(db_path, create=False)
    if db_path.name != "jobflow.db" and db_path != DEMO_DB_PATH:
        runtime /= db_path.name
    return _runtime_dir(runtime, create)


def state_path_for(db_path: Path, create: bool = True) -> Path:
    return _web_runtime_dir(db_path, create) / "web-server.json"


def log_path_for(db_path: Path, create: bool = True) -> Path:
    return _web_runtime_dir(db_path, create) / "web.log"


def _probe_health(host: str, port: int, timeout: float = 0.8) -> dict | None:
    con = HTTPConnection(host, port, timeout=timeout)
    try:
        con.request("GET", "/api/health")
        with con.getresponse() as response:
            health = safe_json_loads(response.read(65536)) if response.status == 200 else None
    except (HTTPException, OSError):
        return None
    finally:
        con.close()
    if isinstance(health, dict) and health.get("app") == "jobflow" and health.get("ok") is True:
        return health
    return None


def _port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.25):
            return True
    except OSError:
        return False


def _url(host: str, port: int) -> str:
    address = f"[{host}]" if ":" in host and not host.startswith("[") else host
    return f"http://{address}:{port}/"


def _state(path: Path) -> dict:
    try:
        data = safe_json_loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _health_db_path(health: dict) -> Path | None:
    value = health.get("db_path")
    if not isinstance(value, str) or not value:
        return None
    try:
        return Path(value).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _matches(health, db_path, demo_mode):
    return health is not None and _health_db_path(health) == db_path and health.get("demo_mode") is demo_mode


def _saved_state(db_path, host, demo_mode):
    path = state_path_for(db_path, create=False)
    for candidate in dict.fromkeys((path, db_path.parent / "runtime" / "web-server.json")):
        state = _state(candidate)
        if (_matches(state, db_path, demo_mode) and state.get("host") == host
                and type(state.get("port")) is int and 0 < state["port"] < 65536):
            return state, candidate
    return {}, path


def _conflict(port, health):
    mode = ("演示工作台" if health.get("demo_mode") else "真实工作台") if health else "其他服务"
    return f"端口 {port} 已被{mode}占用，请使用 --port 选择其他端口"


class _PortOccupied(RuntimeError):
    pass


def _status(host: str, port: int, db_path: Path, demo_mode: bool, health: dict | None) -> dict:
    state, _ = _saved_state(db_path, host, demo_mode)
    owned = _matches(health, db_path, demo_mode)
    occupied = not owned and (health is not None or _port_open(host, port))
    active = health if owned else {}
    if state.get("port") != port or active.get("pid") != state.get("pid"):
        state = {}
    return {
        "running": owned,
        "occupied": occupied,
        "occupying_mode": ("demo" if health.get("demo_mode") else "real") if occupied and health else None,
        "pid": active.get("pid"),
        "host": host,
        "port": port,
        "url": _url(host, port),
        "db_path": str(db_path),
        "demo_mode": active.get("demo_mode", state.get("demo_mode", demo_mode)),
        "started_at": active.get("started_at") or state.get("started_at"),
        "log_path": str(log_path_for(db_path, create=False)),
    }


def daemon_status(host: str, port: int, db_path: Path, demo_mode: bool = False,
                  *, port_explicit: bool = True) -> dict:
    db_path = db_path.expanduser().resolve()
    if not port_explicit:
        state, _ = _saved_state(db_path, host, demo_mode)
        port = state.get("port", port)
    return _status(host, port, db_path, demo_mode, _probe_health(host, port))


def start_daemon(
    host: str, port: int, db_path: Path, demo_mode: bool = False, wait_seconds: float = 8.0,
    *, m0_path: Path | None = None, port_explicit: bool = True,
) -> dict:
    if demo_mode:
        db_path = validate_demo_db_path(db_path)
        validate_demo_db_path(db_path, real_db_path=default_db_path())
    else:
        db_path = db_path.expanduser().resolve()
    if port_explicit:
        ports = [port]
    else:
        state, _ = _saved_state(db_path, host, demo_mode)
        saved_port = state.get("port")
        ports = list(dict.fromkeys([port, *range(8787, 8800)]))
        if saved_port is not None:
            health = _probe_health(host, saved_port)
            if _matches(health, db_path, demo_mode):
                return {"status": "already_running", **_status(host, saved_port, db_path, demo_mode, health)}
    for candidate in ports:
        try:
            return _start_on_port(host, candidate, db_path, demo_mode, wait_seconds, m0_path)
        except _PortOccupied:
            health = _probe_health(host, candidate)
            if _matches(health, db_path, demo_mode):
                return {"status": "already_running", **_status(host, candidate, db_path, demo_mode, health)}
            if port_explicit:
                raise
    raise RuntimeError("端口 8787–8799 均已占用，请使用 --port 选择其他端口")


def _start_on_port(host, port, db_path, demo_mode, wait_seconds, m0_path):
    health = _probe_health(host, port)
    if _matches(health, db_path, demo_mode):
        return {"status": "already_running", **_status(host, port, db_path, demo_mode, health)}
    if health is not None or _port_open(host, port):
        raise _PortOccupied(_conflict(port, health))

    if demo_mode:
        for runtime_path in (state_path_for(db_path, create=False), log_path_for(db_path, create=False)):
            validate_demo_db_path(runtime_path)
    log_path = log_path_for(db_path)
    state_path = state_path_for(db_path)
    command = [sys.executable, "-m", "jobflow"]
    if m0_path is not None:
        command.extend(("--m0", str(m0_path.expanduser().resolve())))
    command.extend(("web", "--foreground", "--host", host, "--port", str(port), "--db", str(db_path)))
    if demo_mode:
        command.append("--demo")
    detach = ({"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
              if os.name == "nt" else {"start_new_session": True})
    started_at = utc_now_iso()
    with log_path.open("ab") as log:
        if log.tell() > 2 * 1024 * 1024:
            log.truncate(0)
        child = subprocess.Popen(
            command, cwd=REPO_ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            close_fds=True, **detach,
        )

    deadline = time.monotonic() + wait_seconds
    try:
        while (remaining := deadline - time.monotonic()) > 0 and child.poll() is None:
            health = _probe_health(host, port, timeout=min(0.8, remaining))
            if (health is not None and health.get("pid") == child.pid
                    and _health_db_path(health) == db_path and health.get("demo_mode") is demo_mode):
                ready = _status(host, port, db_path, demo_mode, health)
                ready["started_at"] = health.get("started_at") or started_at
                atomic_write_text(state_path, json.dumps(ready, ensure_ascii=False) + "\n", mode=0o600)
                return {"status": "started", **ready}
            if health is not None and health.get("pid") != child.pid:
                raise _PortOccupied(_conflict(port, health))
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        health = _probe_health(host, port)
        if (health is not None and health.get("pid") != child.pid) or (child.poll() is not None and _port_open(host, port)):
            raise _PortOccupied(_conflict(port, health))
        code = child.poll()
        detail = f"（退出码 {code}）" if code is not None else ""
        raise RuntimeError(f"JobFlow 工作台未就绪{detail}，请查看 {log_path}")
    except BaseException:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        raise


def ensure_daemon(
    host: str, port: int, db_path: Path, demo_mode: bool = False, wait_seconds: float = 8.0,
    *, m0_path: Path | None = None, port_explicit: bool = False,
) -> dict:
    return start_daemon(host, port, db_path, demo_mode=demo_mode, wait_seconds=wait_seconds,
                        m0_path=m0_path, port_explicit=port_explicit)


def stop_daemon(host: str, port: int, db_path: Path, demo_mode: bool = False,
                *, port_explicit: bool = True) -> dict:
    db_path = db_path.expanduser().resolve()
    state, state_path = _saved_state(db_path, host, demo_mode)
    if not port_explicit:
        port = state.get("port", port)
    health = _probe_health(host, port)
    if health is None and not _port_open(host, port):
        return {"status": "not_running", **_status(host, port, db_path, demo_mode, None)}
    if not _matches(health, db_path, demo_mode):
        raise RuntimeError(f"无法核验工作台归属。{_conflict(port, health)}")

    pid = health.get("pid")
    if (type(pid) is not int or pid <= 0 or pid == os.getpid()
            or (state.get("port"), state.get("pid"), state.get("started_at")) !=
            (port, pid, health.get("started_at"))):
        raise RuntimeError(f"无法核验端口 {port} 上的 JobFlow 守护进程，请在启动终端停止前台服务")
    try:
        # On Windows os.kill with SIGTERM uses TerminateProcess.
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + 5
    while (remaining := deadline - time.monotonic()) > 0:
        current = _probe_health(host, port, timeout=min(0.8, remaining))
        if current is None or current.get("pid") != pid:
            state = _state(state_path)
            if _matches(state, db_path, demo_mode) and (state.get("host"), state.get("port"), state.get("pid")) == (host, port, pid):
                state_path.unlink(missing_ok=True)
            return {"status": "stopped", **_status(host, port, db_path, demo_mode, current)}
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
    raise RuntimeError(f"JobFlow 工作台未在 5 秒内退出（PID {pid}）")


def open_workbench(
    host: str, port: int, db_path: Path, demo_mode: bool = False, *, m0_path: Path | None = None,
    port_explicit: bool = False,
) -> dict:
    ready = ensure_daemon(host, port, db_path, demo_mode=demo_mode, m0_path=m0_path, port_explicit=port_explicit)
    if os.environ.get("SSH_CONNECTION") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        ready["ssh_forward"] = f"ssh -L {ready['port']}:127.0.0.1:{ready['port']} <SSH主机>"
    else:
        webbrowser.open(ready["url"])
    return ready
