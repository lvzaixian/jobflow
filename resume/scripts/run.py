#!/usr/bin/env python3
"""Isolated resume versions; personal inputs and outputs stay in the resume module."""

import argparse
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from shutil import rmtree
import signal
import subprocess
import sys
import tempfile
import uuid


_ORIGINAL_SUBPROCESS_RUN = subprocess.run

REBUILD_MAKEFILE = """.PHONY: resume
resume:
\tlatexmk -quiet -xelatex -interaction=nonstopmode -halt-on-error -file-line-error -no-shell-escape -outdir=.build -jobname=resume template.tex
\ttest "$$(LC_ALL=C pdfinfo .build/resume.pdf | awk '/^Pages:/ {print $$2}')" = 1
\tpdftoppm -q -singlefile -r 300 -png .build/resume.pdf .build/resume
\tcp .build/resume.pdf resume.pdf
\tcp .build/resume.png resume.png
"""


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_hashes(root):
    no_symlinks(root)
    return {str(p.relative_to(root)): digest(p) for p in root.rglob("*") if p.is_file()}


def input_hashes(work, assets):
    names = ("content.tex", "template.tex", *assets)
    if work.is_symlink() or any((work / name).is_symlink() for name in (*names, "来源记录.md")):
        raise ValueError("编译输入不能是符号链接")
    result = {f"LaTeX/{name}": digest(work / name) for name in names}
    result["来源记录.md"] = digest(work / "来源记录.md")
    result.update({f"JD/{name}": value for name, value in file_hashes(work / "JD").items()})
    return result


def saved_package(run, state):
    package = run.parents[2] / "outputs" / run.name
    if package.parent.is_symlink() or not package.is_dir():
        raise ValueError("正式版本包不可用，保留恢复材料")
    if file_hashes(package) != state["artifacts"]:
        raise ValueError("正式版本包与已登记材料不一致，保留恢复材料")
    return package


def write_state(run, state):
    data = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    descriptor, name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=run)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(temporary, run / "state.json")
    finally:
        temporary.unlink(missing_ok=True)


def load_state(path):
    run = Path(path).absolute()
    if any(p.is_symlink() for p in (run, run.parent, run.parent.parent)) or run.parent.name != "runs" or run.parent.parent.name != ".build":
        raise ValueError("运行路径必须是模块内 .build/runs/ 的真实目录")
    run = run.resolve()
    state = json.loads((run / "state.json").read_text(encoding="utf-8"))
    if state["id"] != run.name:
        raise ValueError("运行标识与目录不一致")
    return run, state


@contextlib.contextmanager
def locked(path):
    if path.is_symlink():
        raise ValueError(f"拒绝符号链接：{path}")
    with path.open("a+b") as handle:
        try:
            import fcntl
        except ImportError:
            try:
                import msvcrt
            except ImportError:
                pass
            else:
                # Windows byte-range locks can cover a byte beyond EOF.
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX)
        # Closing the descriptor releases either lock, including on exceptions.
        yield


def copy_file(source, target):
    source = Path(source)
    if not source.is_file():
        raise ValueError(f"不是可读取文件：{source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    target.chmod(0o600)


def record_files(run, state):
    state["owned"] = {
        str(p.relative_to(run)): digest(p)
        for p in (run / "work").rglob("*") if p.is_file() and not p.is_symlink()
    }


def recover_saved(run, state):
    package = run.parents[2] / "outputs" / run.name
    if "pending_save" not in state or not package.exists():
        return False
    if package.parent.is_symlink():
        raise ValueError("成品目录不可为符号链接")
    no_symlinks(package)
    actual = file_hashes(package)
    if actual != state["pending_save"]:
        raise ValueError("已有目录与本次保存前登记的材料不一致，保留现场供核对")
    state.update(phase="awaiting_review", package=str(package))
    state["artifacts"] = actual
    state.pop("pending_save")
    state.pop("error", None)
    write_state(run, state)
    return True


def status(path):
    run, state = load_state(path)
    with locked(run / ".lock"):
        run, state = load_state(path)
        recover_saved(run, state)
    return {"run": str(run), **state}


def no_symlinks(path):
    if path.is_symlink() or any(p.is_symlink() for p in path.rglob("*")):
        raise ValueError(f"运行目录包含符号链接，停止处理：{path}")


def atomic_symlink(target, destination):
    temporary = destination.with_name(f".{destination.name}-{uuid.uuid4().hex}.tmp")
    try:
        temporary.symlink_to(os.path.relpath(target, destination.parent))
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def publish_pair(module, source):
    """Switch one directory pointer after both stable names point through it."""
    module, source = Path(module).resolve(), Path(source).resolve()
    build_root = module / ".build"
    if build_root.is_symlink():
        raise ValueError(".build不能是符号链接")
    build_root.mkdir(exist_ok=True)
    if any(not (source / name).is_file() or (source / name).is_symlink() for name in ("resume.pdf", "resume.png")):
        raise ValueError("候选成品必须包含PDF与PNG的真实文件")
    with locked(build_root / "publish.lock"):
        current = module / ".current"
        if current.exists() and not current.is_symlink():
            raise ValueError(".current已被其他文件占用，拒绝覆盖")
        paths = [module / name for name in ("resume.pdf", "resume.png")]
        for path in paths:
            if path.is_symlink() and os.readlink(path) != f".current/{path.name}":
                raise ValueError(f"稳定成品指向其他位置，拒绝覆盖：{path}")
        if not current.is_symlink():
            existing = [path.exists() for path in paths]
            if any(existing):
                if not all(existing) or any(path.is_symlink() for path in paths):
                    raise ValueError("当前旧成品缺少一项，需先核对，拒绝猜测配对")
                legacy = Path(tempfile.mkdtemp(prefix="legacy-preview-", dir=build_root))
                for path in paths:
                    copy_file(path, legacy / path.name)
                atomic_symlink(legacy, current)
        elif not all((current / path.name).is_file() for path in paths):
            raise ValueError("当前成品指针损坏，停止发布")
        for path in paths:
            if not path.is_symlink():
                if path.exists() and digest(path) != digest(current / path.name):
                    raise ValueError(f"旧成品已被修改，拒绝覆盖：{path}")
                atomic_symlink(current / path.name, path)
        atomic_symlink(source, current)


def publish(path):
    run, state = load_state(path)
    with locked(run / ".lock"):
        run, state = load_state(path)
        if state["phase"] not in {"awaiting_review", "published", "publish_failed"}:
            raise ValueError("仅成功保存的待审阅版本可更新预览")
        try:
            package = saved_package(run, state)
            publish_pair(run.parents[2], package)
            state.update(phase="published")
            state.pop("error", None)
        except Exception as error:
            state.update(phase="publish_failed", error=str(error))
            raise
        finally:
            write_state(run, state)
    return {"run": str(run), **state}


def track(path, names):
    run, state = load_state(path)
    with locked(run / ".lock"):
        run, state = load_state(path)
        for name in names:
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts or not relative.parts or relative.parts[0] != "work":
                raise ValueError("仅可登记本次work/内明确拥有的文件")
            target = run / relative
            no_symlinks(run / "work")
            if not target.exists():
                raise ValueError(f"登记文件不存在：{relative}")
            files = target.rglob("*") if target.is_dir() else [target]
            for file in files:
                if file.is_file():
                    state["owned"][str(file.relative_to(run))] = digest(file)
        write_state(run, state)
    return {"run": str(run), **state}


def cleanup(path, confirmed):
    if not confirmed:
        raise ValueError("需用户确认本次成品可用后，才可使用--confirm-usable清理")
    run, state = load_state(path)
    with locked(run / ".lock"):
        run, state = load_state(path)
        if state["phase"] not in {"awaiting_review", "published", "confirmed", "cleaned"}:
            raise ValueError("未成功保存的运行不能确认或清理")
        saved_package(run, state)
        work = run / "work"
        no_symlinks(work)
        candidates = []
        for name, expected in state["owned"].items():
            relative = Path(name)
            if relative.is_absolute() or ".." in relative.parts or not relative.parts or relative.parts[0] != "work":
                raise ValueError("拥有文件清单越界，停止清理")
            file = run / relative
            if file.is_file() and digest(file) == expected:
                candidates.append(file)
        for file in candidates:
            file.unlink()
            state["owned"].pop(str(file.relative_to(run)), None)
        for directory in sorted((p for p in work.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            if not any(directory.iterdir()):
                directory.rmdir()
        if work.exists() and not any(work.iterdir()):
            work.rmdir()
        preserved = sorted(str(p.relative_to(run)) for p in work.rglob("*") if p.is_file())
        state.update(phase="confirmed" if preserved else "cleaned", preserved=preserved)
        state.pop("error", None)
        write_state(run, state)
    return {"run": str(run), **state}


def pause(path, reason):
    run, state = load_state(path)
    with locked(run / ".lock"):
        run, state = load_state(path)
        if state["phase"] not in {"prepared", "failed", "paused"}:
            raise ValueError("已保存版本请保留当前待审阅状态")
        state.update(phase="paused", reason=reason)
        write_state(run, state)
    return {"run": str(run), **state}


def current(module):
    module = module.resolve()
    if (module / ".build").is_symlink():
        raise ValueError(".build不能是符号链接")
    (module / ".build").mkdir(exist_ok=True)
    with locked(module / ".build/current.lock"):
        if not (module / "content.tex").exists():
            copy_file(module / "example.tex", module / "content.tex")
        compile_resume(module)
        preview = Path(tempfile.mkdtemp(prefix="preview-", dir=module / ".build"))
        for name in ("resume.pdf", "resume.png"):
            copy_file(module / ".build" / name, preview / name)
        publish_pair(module, preview)
    return {"png": str(module / "resume.png"), "pdf": str(module / "resume.pdf")}


def prepare(args):
    module = args.module.resolve()
    module.mkdir(parents=True, exist_ok=True)
    runs = module / ".build/runs"
    if any(p.is_symlink() for p in (module / ".build", runs, module / "outputs")):
        raise ValueError("运行与成品目录不能是符号链接")
    runs.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^\w.-]+", "_", args.name).strip("._")[:80]
    if not name:
        raise ValueError("岗位名称不能为空")
    with locked(module / ".build/run.lock"):
        number = 1
        while True:
            run_id = f"{name}_v{number:03d}"
            run = runs / run_id
            if not run.exists() and not (module / "outputs" / run_id).exists():
                run.mkdir(mode=0o700)
                break
            number += 1
        state = {"id": run_id, "phase": "preparing", "owned": {}}
        write_state(run, state)
        try:
            work = run / "work"
            work.mkdir(mode=0o700)
            copy_file(args.content, work / "content.tex")
            copy_file(module / "template.tex", work / "template.tex")
            copy_file(args.sources, work / "来源记录.md")
            for jd in args.jd:
                target = work / "JD" / jd.name
                if target.exists():
                    raise ValueError("JD输入文件重名，请先用可读名称区分")
                copy_file(jd, target)
            for asset in args.asset:
                target = work / asset.name
                if target.exists():
                    raise ValueError(f"依赖文件重名：{asset.name}")
                copy_file(asset, target)
            state["assets"] = [asset.name for asset in args.asset]
            state["phase"] = "prepared"
        except Exception as error:
            state.update(phase="failed", error=str(error))
            raise
        finally:
            record_files(run, state)
            write_state(run, state)
    return {"run": str(run), **state}


class CompileError(subprocess.CalledProcessError):
    def __str__(self):
        return self.output or super().__str__()


class ResumeOverflow(ValueError):
    def __init__(self, actual_pages):
        self.actual_pages = actual_pages
        super().__init__(f"简历超过一页，请调整内容后再导出图片 (actual_pages={actual_pages})")


def missing_tool(tool):
    package = "TeX Live / MacTeX" if tool in {"latexmk", "xelatex"} else "Poppler"
    return ValueError(f"未找到 {tool}，请安装 {package} 并检查 PATH，或使用 BYO-PDF 导入已有 PDF（无需 TeX）")


def run_tool(command, timeout, **kwargs):
    try:
        with tempfile.TemporaryFile() as log:
            options = dict(stdout=log, stderr=subprocess.STDOUT, **kwargs)
            # Preserve the subprocess.run hook used by existing callers.
            if subprocess.run is not _ORIGINAL_SUBPROCESS_RUN:
                code = subprocess.run(command, timeout=timeout, **options).returncode
            else:
                posix = os.name == "posix"
                with subprocess.Popen(command, start_new_session=posix, **options) as process:
                    try:
                        code = process.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        if posix:
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGTERM)
                            with contextlib.suppress(subprocess.TimeoutExpired):
                                process.wait(timeout=2)
                            with contextlib.suppress(ProcessLookupError):
                                os.killpg(process.pid, signal.SIGKILL)
                        else:
                            if os.name == "nt":
                                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
                            process.kill()
                        process.wait()
                        raise
            log.seek(0)
            output = log.read().decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"{command[0]} 超时 / timed out after {timeout}s") from error
    except FileNotFoundError as error:
        raise missing_tool(command[0]) from error
    if code:
        lines = [line.strip() for line in (output or "").splitlines() if line.strip()]
        if command[0] == "latexmk":
            # Keep the actual file-line diagnostics, even when latexmk appends its own summary.
            errors = [match.group(0) for line in lines if (match := re.search(r"content\.tex:\d+:.*", line))]
            if errors:
                lines = list(dict.fromkeys(errors))
        raise CompileError(code, command, "\n".join(lines[-6:]))
    return output


def compile_resume(work):
    for tool in ("latexmk", "xelatex", "pdfinfo", "pdftoppm"):
        if shutil.which(tool) is None:
            raise missing_tool(tool)
    build_dir = work / ".build"
    if build_dir.is_symlink():
        raise ValueError(".build不能是符号链接")
    build_dir.mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="compile-", dir=build_dir))
    try:
        run_tool([
            "latexmk", "-xelatex", "-interaction=nonstopmode", "-halt-on-error",
            "-file-line-error", "-no-shell-escape", f"-outdir={staging.relative_to(work).as_posix()}",
            "-jobname=resume", "template.tex",
        ], 90, cwd=work)
        pdf = staging / "resume.pdf"
        info = run_tool(["pdfinfo", str(pdf)], 15, env={**os.environ, "LC_ALL": "C"})
        pages = re.search(r"^Pages:\s+(\d+)\s*$", info, re.MULTILINE)
        if not pages or int(pages[1]) < 1:
            raise ValueError("pdfinfo 未返回有效页数")
        if int(pages[1]) > 1:
            os.replace(pdf, build_dir / pdf.name)
            raise ResumeOverflow(int(pages[1]))
        run_tool(["pdftoppm", "-q", "-singlefile", "-r", "300", "-png",
                  str(pdf), str(staging / "resume")], 30)
        png = staging / "resume.png"
        if not png.is_file():
            raise ValueError("图片导出未生成PNG")
        for artifact in (pdf, png):
            os.replace(artifact, build_dir / artifact.name)
    finally:
        rmtree(staging)


def build(path):
    run, state = load_state(path)
    with locked(run / ".lock"):
        run, state = load_state(path)
        if recover_saved(run, state):
            return {"run": str(run), **state}
        if state["phase"] in {"awaiting_review", "published", "confirmed", "cleaned"}:
            raise ValueError("本次版本已保存；改稿请新建版本，不覆盖已有成品")
        module = run.parents[2]
        work = run / "work"
        no_symlinks(work)
        before = {str(p.relative_to(run)) for p in work.rglob("*") if p.is_file()}
        if any(name.startswith("work/.build/") and name not in state["owned"] for name in before):
            raise ValueError("构建目录有未登记文件，保留并停止构建")
        staging = None
        state.pop("actual_pages", None)
        try:
            inputs = input_hashes(work, state["assets"])
            compile_resume(work)
            if input_hashes(work, state["assets"]) != inputs:
                raise ValueError("编译期间输入发生变化，停止保存；核对后可重新构建")
            outputs = module / "outputs"
            if outputs.is_symlink() or outputs.resolve().parent != module:
                raise ValueError("成品目录必须留在本模块内，不能是符号链接")
            outputs.mkdir(mode=0o700, exist_ok=True)
            final = outputs / state["id"]
            if final.exists():
                raise FileExistsError(f"已有版本，拒绝覆盖：{final}")
            staging = Path(tempfile.mkdtemp(prefix=".saving-", dir=outputs))
            for item in ("content.tex", "template.tex", *state["assets"]):
                copy_file(work / item, staging / "LaTeX" / item)
            (staging / "LaTeX/Makefile").write_text(REBUILD_MAKEFILE, encoding="utf-8")
            shutil.copytree(work / "JD", staging / "JD")
            copy_file(work / "来源记录.md", staging / "来源记录.md")
            copy_file(work / ".build/resume.pdf", staging / "resume.pdf")
            copy_file(work / ".build/resume.png", staging / "resume.png")
            saved = file_hashes(staging)
            if (
                input_hashes(work, state["assets"]) != inputs
                or set(saved) != set(inputs) | {"LaTeX/Makefile", "resume.pdf", "resume.png"}
                or any(saved[name] != value for name, value in inputs.items())
            ):
                raise ValueError("保存期间输入发生变化，停止保存；核对后可重新构建")
            state["pending_save"] = saved
            state["phase"] = "saving"
            write_state(run, state)
            os.rename(staging, final)
            staging = None
            state.update(phase="awaiting_review", package=str(final))
            state["artifacts"] = state["pending_save"]
            state.pop("pending_save", None)
            state.pop("error", None)
        except Exception as error:
            state.update(phase="failed", error=str(error))
            if isinstance(error, ResumeOverflow):
                state["actual_pages"] = error.actual_pages
            raise
        finally:
            for file in work.rglob("*"):
                relative = str(file.relative_to(run))
                if file.is_file() and not file.is_symlink() and relative.startswith("work/.build/") and (relative not in before or relative in state["owned"]):
                    state["owned"][relative] = digest(file)
            if staging is not None:
                try:
                    shutil.rmtree(staging)
                except OSError as error:
                    state["cleanup_error"] = f"暂存目录保留在{staging}：{error}"
            write_state(run, state)
    return {"run": str(run), **state}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser("prepare", help="复制本次选择的输入，创建独立版本")
    new.add_argument("--module", type=Path, default=Path(__file__).resolve().parents[1])
    new.add_argument("--name", required=True)
    new.add_argument("--jd", type=Path, action="append", required=True)
    new.add_argument("--content", type=Path, required=True)
    new.add_argument("--sources", type=Path, required=True)
    new.add_argument("--asset", type=Path, action="append", default=[])
    for name in ("build", "status", "publish"):
        command = commands.add_parser(name)
        command.add_argument("run", type=Path)
    own = commands.add_parser("track", help="登记本次Agent拥有的研究文件或编辑")
    own.add_argument("run", type=Path)
    own.add_argument("paths", nargs="+")
    clean = commands.add_parser("cleanup", help="用户确认后清理本次未改动的拥有文件")
    clean.add_argument("run", type=Path)
    clean.add_argument("--confirm-usable", action="store_true")
    wait = commands.add_parser("pause", help="记录停点并保留恢复材料")
    wait.add_argument("run", type=Path)
    wait.add_argument("--reason", required=True)
    local = commands.add_parser("current", help="兼容日常make的当前正文构建")
    local.add_argument("--module", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            result = prepare(args)
        elif args.command == "build":
            result = build(args.run)
        elif args.command == "publish":
            result = publish(args.run)
        elif args.command == "track":
            result = track(args.run, args.paths)
        elif args.command == "cleanup":
            result = cleanup(args.run, args.confirm_usable)
        elif args.command == "pause":
            result = pause(args.run, args.reason)
        elif args.command == "current":
            result = current(args.module)
        else:
            result = status(args.run)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
