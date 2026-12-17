import os
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
PUBLIC_MARKDOWN = (
    *(ROOT / name for name in ("README.md", "AGENTS.md", "CLAUDE.md", "GEMINI.md", "GLOSSARY.md")),
    *sorted((ROOT / "docs").glob("*.md")),
    ROOT / "resume" / "README.md",
    *sorted((ROOT / "skills").glob("*/SKILL.md")),
)
LINK_DESTINATION = re.compile(
    r"\]\(\s*(?:<([^>\n]+)>|([^\s)]+))"
    r"|^ {0,3}\[[^\]\n]+\]:\s*(?:<([^>\n]+)>|([^\s]+))",
    re.MULTILINE,
)
FENCED_CODE = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*$", re.MULTILINE | re.DOTALL)


def test_public_markdown_relative_links_resolve():
    listing = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"], cwd=ROOT,
    )
    public = {Path(name) for name in os.fsdecode(listing).split("\0") if name}
    public_dirs = {parent for path in public for parent in path.parents}
    broken = []
    for page in PUBLIC_MARKDOWN:
        markdown = FENCED_CODE.sub("", page.read_text(encoding="utf-8"))
        for link in LINK_DESTINATION.finditer(markdown):
            destination = next(group for group in link.groups() if group is not None)
            parsed = urlsplit(destination)
            if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
                continue
            target = Path(os.path.normpath(page.parent / unquote(parsed.path)))
            if not target.is_relative_to(ROOT):
                broken.append(f"{page.relative_to(ROOT)} → {destination}")
                continue
            relative = target.relative_to(ROOT)
            if (relative not in public and relative not in public_dirs) or not target.exists():
                broken.append(f"{page.relative_to(ROOT)} → {destination}")
    assert not broken, "\n".join(broken)


def test_readme_explains_local_host_and_windows_startup():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for text in ("docs/assets/hero-banner.png", "lvzaixian/jobflow",
                 "python3 bootstrap.py --demo", "py -3 bootstrap.py --demo",
                 r".venv\Scripts\python.exe -m jobflow"):
        assert text in readme
    for text in ("开始前只需确认 1 件事", "网页版 ChatGPT", "无法直接读取本机文件或执行 JobFlow 命令",
                 "中文图形界面", "internship-hub"):
        assert text not in readme


def test_schedule_covers_local_hosts_and_time_zone():
    schedule = (ROOT / "docs/prompts-and-schedule.md").read_text(encoding="utf-8")
    for text in ("WorkBuddy", "Antigravity", "/schedule", "Claude Code", "Codex", "Cursor",
                 r".venv\Scripts\python.exe", "Asia/Shanghai"):
        assert text in schedule
