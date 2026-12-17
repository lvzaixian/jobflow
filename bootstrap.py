#!/usr/bin/env python3
"""Set up JobFlow's local environment and optionally start the workbench."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


REPO_ROOT = Path(__file__).resolve().parent
VENV_DIR = REPO_ROOT / ".venv"


def venv_python() -> Path:
    if sys.platform == "win32":
        return VENV_DIR / "Scripts" / "python.exe"
    return VENV_DIR / "bin" / "python"


def run(cmd: list[str]) -> None:
    sys.stdout.flush()
    subprocess.run(cmd, cwd=str(REPO_ROOT), check=True)


def can_import(py: Path, modules: str) -> bool:
    sys.stdout.flush()
    return subprocess.run(
        [str(py), "-B", "-c", f"import {modules}"], cwd=REPO_ROOT,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def link_workbuddy_skills(root: Path) -> dict:
    """Expose the repository's skills to WorkBuddy without copying them."""
    result: dict[str, list[str]] = {"linked": [], "skipped": []}
    destination = root / ".workbuddy" / "skills"
    for skill in sorted((root / "skills").glob("jobflow-*")):
        if not skill.is_dir():
            continue
        try:
            destination.mkdir(parents=True, exist_ok=True)
            # symlink_to leaves any existing entry intact, including a prior link.
            (destination / skill.name).symlink_to(
                Path("..", "..", "skills", skill.name), target_is_directory=True
            )
        except (OSError, NotImplementedError):
            result["skipped"].append(skill.name)
        else:
            result["linked"].append(skill.name)
    return result


HOST_SKILL_TARGETS = (".workbuddy/skills", ".agents/skills", ".claude/skills")
MANAGED_SKILL_MARKER = ".jobflow-managed-skill"
DEPENDENCIES = "yaml, httpx, socksio, pypdf"


def _copy_projected_skill(skill: Path, target: Path, stamp: str, *, refresh: bool) -> None:
    with TemporaryDirectory(dir=target.parent) as staging:
        new = Path(staging) / "new"
        shutil.copytree(skill, new, symlinks=True)
        (new / MANAGED_SKILL_MARKER).write_text(stamp, encoding="utf-8")
        previous = Path(staging) / "previous"
        if refresh:
            target.rename(previous)
        try:
            new.rename(target)
        except OSError:
            if refresh:
                previous.rename(target)
            raise


def project_host_skills(root: Path, *, targets=HOST_SKILL_TARGETS, fallback_copy: bool = True) -> dict:
    """Project skills without writing through user-managed host directories."""
    result = {key: [] for key in ("linked", "copied", "unchanged", "preserved", "errors")}
    skills = sorted(skill for skill in (root / "skills").glob("jobflow-*") if skill.is_dir())
    for host in targets:
        destination = root / host
        relative = destination.relative_to(root)
        if any((root / part).is_symlink() for part in (relative, *relative.parents)):
            result["preserved"].extend((relative / skill.name).as_posix() for skill in skills)
            continue
        for skill in skills:
            target = destination / skill.name
            entry = target.relative_to(root).as_posix()
            try:
                destination.mkdir(parents=True, exist_ok=True)
                source_link = Path(os.path.relpath(skill, destination))
                if target.is_symlink():
                    if target.exists():
                        key = "unchanged" if target.resolve() == skill.resolve() else "preserved"
                        result[key].append(entry)
                        continue
                    target.unlink()
                elif target.exists():
                    marker = target / MANAGED_SKILL_MARKER
                    if marker.is_symlink() or not marker.is_file():
                        result["preserved"].append(entry)
                        continue
                    stamp = _skill_stamp(root, skill)
                    if marker.read_text(encoding="utf-8") == stamp:
                        result["unchanged"].append(entry)
                    else:
                        _copy_projected_skill(skill, target, stamp, refresh=True)
                        result["copied"].append(entry)
                    continue

                try:
                    target.symlink_to(source_link, target_is_directory=True)
                except (OSError, NotImplementedError):
                    if not fallback_copy:
                        raise
                    _copy_projected_skill(skill, target, _skill_stamp(root, skill), refresh=False)
                    result["copied"].append(entry)
                else:
                    result["linked"].append(entry)
            except (OSError, NotImplementedError) as exc:
                result["errors"].append(f"{entry}（{type(exc).__name__}）")
    return result


def _skill_stamp(root: Path, skill: Path) -> str:
    entries = (skill, *sorted(skill.rglob("*")))
    return "\n".join(f"{entry.relative_to(root).as_posix()} {entry.lstat().st_mtime_ns}" for entry in entries)


def check_environment(py: Path, port: int) -> int:
    ready = py.is_file() and can_import(py, DEPENDENCIES)
    print(f"Python {sys.version.split()[0]} · 工作台端口 {port}", flush=True)
    print("虚拟环境依赖齐全" if ready else "虚拟环境或依赖缺失，请先运行 bootstrap.py --init。",
          flush=True)
    print(f"可选浏览器组件 ego-browser：{'已安装' if shutil.which('ego-browser') else '未安装'}",
          flush=True)
    return 0 if ready else 1


def start_workbench(demo_mode: bool, port: int = 8787) -> int:
    from jobflow.paths import default_db_path
    from jobflow.web.daemon import ensure_daemon

    db_path = REPO_ROOT / ".venv" / "jobflow-demo" / "jobflow-demo.db" if demo_mode else default_db_path()
    sys.stdout.flush()
    try:
        result = ensure_daemon("127.0.0.1", port, db_path, demo_mode=demo_mode)
    except (OSError, RuntimeError) as exc:
        print(f"工作台启动失败：{exc}", file=sys.stderr, flush=True)
        return 1
    label = "已在运行" if result["status"] == "already_running" else "已启动"
    print(f"JobFlow {'演示工作台' if demo_mode else '工作台'}{label} · {result['url']}", flush=True)
    hints = [hint for tool, hint in (
        ("ego-browser", "安装 Ego Lite 以连接招聘平台"),
        ("latexmk", "安装含 latexmk 的 TeX 发行版以编译简历"),
    ) if not shutil.which(tool)]
    if hints:
        print("可选工具 · " + "；".join(hints), flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 9, 6):
        print(f"JobFlow 需要 Python 3.9.6 或更高版本，当前版本为 {sys.version.split()[0]}。", file=sys.stderr, flush=True)
        return 1

    parser = argparse.ArgumentParser(description="Bootstrap JobFlow local environment.")
    parser.add_argument("--init", action="store_true", help="Initialize local data and project host skills.")
    parser.add_argument("--demo", action="store_true", help="Start the workbench with an isolated demo database.")
    parser.add_argument("--upgrade", action="store_true", help="Upgrade the installed dependencies.")
    parser.add_argument("--start", action="store_true", help="Start the detached workbench.")
    parser.add_argument("--with-pytest", action="store_true", help="Also install pytest into .venv.")
    parser.add_argument("--check", action="store_true", help="Check the environment without modifying it.")
    parser.add_argument("--port", type=int, default=8787, help="Workbench port (default: 8787).")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port 必须在 1 到 65535 之间")

    py = venv_python()
    if args.check:
        return check_environment(py, args.port)

    if not py.exists():
        print(f"正在创建虚拟环境 {VENV_DIR} …", flush=True)
        try:
            run([sys.executable, "-m", "venv", str(VENV_DIR)])
        except (OSError, subprocess.CalledProcessError):
            print("无法创建虚拟环境。请检查 Python 的 venv 模块及项目目录写入权限。",
                  file=sys.stderr, flush=True)
            return 1

    pip_install = [str(py), "-m", "pip", "install", "--quiet",
                   "--disable-pip-version-check", "--retries", "2", "--timeout", "30"]
    if args.upgrade:
        pip_install.append("--upgrade")
    try:
        if args.upgrade or not can_import(py, DEPENDENCIES):
            print("正在安装 requirements.txt 中的依赖 …", flush=True)
            run([*pip_install, "-r", str(REPO_ROOT / "requirements.txt")])
        if args.with_pytest and (args.upgrade or not can_import(py, "pytest")):
            run([*pip_install, "pytest"])
    except (OSError, subprocess.CalledProcessError):
        retry_packages = " -r requirements.txt" + (" pytest" if args.with_pytest else "")
        retry_python = f'"{py.relative_to(REPO_ROOT)}"'
        if sys.platform == "win32":
            retry_python = "& " + retry_python
        print("依赖安装失败。请检查网络或代理，也可以在项目根目录使用清华镜像重试：\n"
              f"{retry_python} -m pip install "
              f'-i https://pypi.tuna.tsinghua.edu.cn/simple{retry_packages}',
              file=sys.stderr, flush=True)
        return 1

    if args.init and not args.demo:
        run([str(py), "-m", "jobflow", "init"])
        skills = project_host_skills(REPO_ROOT)
        print("项目技能 · WorkBuddy / Antigravity / Codex / Cursor / Claude Code · "
              f"软链接 {len(skills['linked'])}，复制 {len(skills['copied'])}，"
              f"已有 {len(skills['unchanged'])}，保留 {len(skills['preserved'])}", flush=True)
        if skills["errors"]:
            print("技能同步失败：" + "、".join(skills["errors"]), file=sys.stderr, flush=True)
            return 1

    if args.start or args.demo:
        sys.stdout.flush()
        return subprocess.run(
            [str(py), "-c", "import sys; from bootstrap import start_workbench; "
             "sys.exit(start_workbench(sys.argv[1] == 'demo', int(sys.argv[2])))",
             "demo" if args.demo else "live", str(args.port)],
            cwd=REPO_ROOT,
        ).returncode

    print("正在检查 JobFlow 环境 …", flush=True)
    run([str(py), "-m", "jobflow", "doctor"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
