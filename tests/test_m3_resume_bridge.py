from __future__ import annotations

import base64
import shutil
import struct
import subprocess
from datetime import date
from pathlib import Path

import pytest

from jobflow.m3 import resume_bridge


ROOT = Path(__file__).resolve().parents[1]
JPEG = (
    "/9j/wAARCAAIAAgDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/"
    "8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2Jy"
    "ggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWG"
    "h4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5u"
    "fo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgEC"
    "BAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcY"
    "GRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOU"
    "lZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb"
    "3+Pn6/9sAQwACAgICAgIDAgIDBQMDAwUGBQUFBQYIBgYGBgYICggICAgICAoKCgoKCgoKDAwMDAwM"
    "Dg4ODg4PDw8PDw8PDw8P/9sAQwECAgIEBAQHBAQHEAsJCxAQEBAQEBAQEBAQEBAQEBAQEBAQEBA"
    "QEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQ/90ABAAB/9oADAMBAAIRAxEAPwD60ooor6w+bP/Z"
)


@pytest.fixture
def resume_module(tmp_path):
    module = tmp_path / "resume copy"
    (module / "scripts").mkdir(parents=True)
    for name in ("template.tex", "example.tex", "scripts/run.py"):
        shutil.copyfile(ROOT / "resume" / name, module / name)
    return module


@pytest.fixture
def captured_runs(monkeypatch):
    runs = []
    original = resume_bridge._invoke

    def capture(runner, *args):
        result = original(runner, *args)
        if args[0] == "prepare":
            run = Path(result["run"])
            assert run.is_dir()
            runs.append(run)
        return result

    monkeypatch.setattr(resume_bridge, "_invoke", capture)
    return runs


def build(module, content, **kwargs):
    return resume_bridge.build_resume_bundle(
        "示例/科技", "产品\\实习", content, "模拟职位描述", "# 模拟来源",
        resume_dir=module, build_date=date(2026, 12, 14), **kwargs,
    )


def test_compiles_example_then_preserves_default_photo_in_next_version(
    resume_module, captured_runs, tmp_path,
):
    example = resume_module / "example.tex"
    first = build(resume_module, example)
    assert first.version_name == "2026-12-14_示例_科技_产品_实习_v001"
    assert first.content_tex_path.read_bytes() == example.read_bytes()
    assert first.assets_used == ()

    photo = resume_module / "证件照.jpg"
    photo.write_bytes(base64.b64decode(JPEG, validate=True))
    content = example.read_text(encoding="utf-8").replace(
        r"\fbox{\parbox[c][32mm][c]{22mm}{\centering\small 照片}}",
        r"\ResumePhoto{证件照.jpg}",
    )
    second = build(resume_module, content)
    assert second.version_name == "2026-12-14_示例_科技_产品_实习_v002"
    assert second.content_tex_path.read_text(encoding="utf-8") == content
    assert second.assets_used == ("证件照.jpg",)
    assert (second.content_tex_path.parent / photo.name).read_bytes() == photo.read_bytes()
    assert (second.bundle_dir / "JD/jd.txt").read_text(encoding="utf-8") == "模拟职位描述"
    assert (second.bundle_dir / "来源记录.md").read_text(encoding="utf-8") == "# 模拟来源"

    for result in (first, second):
        info = subprocess.check_output(["pdfinfo", str(result.pdf_path)], text=True)
        assert any(line.split() == ["Pages:", "1"] for line in info.splitlines())
        assert result.page_count == 1
        png = result.png_path.read_bytes()
        assert png.startswith(b"\x89PNG\r\n\x1a\n")
        assert b"pHYs" + struct.pack(">IIB", 11811, 11811, 1) in png
        assert result.cleaned_run_dir
    assert len(captured_runs) == 2
    assert all(not run.exists() for run in captured_runs)
    assert set((resume_module / "outputs").iterdir()) == {first.bundle_dir, second.bundle_dir}

    copy = resume_bridge.create_named_pdf_copy(second.pdf_path, "示例/产品\\姓名", tmp_path / "attachments")
    assert copy.name == "示例_产品_姓名.pdf"
    assert copy.read_bytes() == second.pdf_path.read_bytes()


def test_failed_compilation_cleans_owned_run(resume_module, captured_runs):
    content = r"\ResumeHeader{示例}{}{}\ResumeEntry{岗位}{}{}\newpage Second page"
    with pytest.raises(RuntimeError, match="超过一页"):
        build(resume_module, content)
    assert len(captured_runs) == 1
    assert not captured_runs[0].exists()
    assert not list((resume_module / "outputs").iterdir())


def test_validates_missing_photo_and_ignores_commented_macros(resume_module):
    with pytest.raises(ValueError, match="ResumeHeader"):
        build(resume_module, "% \\ResumeHeader{示例}{}{}\n" + r"\ResumeEntry{岗位}{}{}")
    with pytest.raises(ValueError, match="ResumeHeader.*three braced arguments"):
        build(resume_module, r"\ResumeHeader{示例}{}\ResumeEntry{岗位}{}{}")
    with pytest.raises(FileNotFoundError, match="missing.jpg"):
        build(
            resume_module, r"\ResumeHeader{示例}{}{\ResumePhoto{missing.jpg}}\ResumeEntry{岗位}{}{}",
        )
    assert not (resume_module / "outputs").exists()


def test_bare_percent_reports_line_before_running_latex(resume_module):
    content = "% 正常注释 50%\n" + r"\ResumeHeader{示例}{}{}\ResumeEntry{岗位}{}{减少 50% 处理时间}"
    with pytest.raises(ValueError, match=r"第 2 行.*\\%"):
        build(resume_module, content)
    assert not (resume_module / "outputs").exists()


def test_percent_guard_allows_line_comments_and_escaped_percent():
    resume_bridge._validate_percent("  % 注释含 50%\n" + r"减少 50\% 处理时间")


@pytest.mark.parametrize("missing", ["latexmk", "xelatex", "pdfinfo", "pdftoppm"])
def test_missing_latex_tool_diagnostic(resume_module, missing, monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location("resume_runner", ROOT / "resume/scripts/run.py")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner.shutil, "which", lambda name: None if name == missing else name)
    with pytest.raises(ValueError, match=rf"未找到 {missing}.*安装.*BYO-PDF"):
        runner.compile_resume(resume_module)
