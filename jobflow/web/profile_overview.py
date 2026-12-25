from __future__ import annotations

import html
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from itertools import islice
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlsplit

from jobflow.m0 import CollectConfig, M0Config, SemanticConfig
from jobflow.m3.materials import DELIVERY_ROUTE_LABELS, PROFILE_KEYS, SOURCE_PLATFORM_LABELS
from jobflow.models import TargetTrack
from jobflow.paths import M1_DIR, PROFILE_PATH, RESUME_CONTENT_PATH, RESUME_PHOTO_PATH


_HEADLINE_FIELDS = ("name", "school", "major", "graduation")
_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_LIST_MARKER = re.compile(r"^\s*(?:[-+*]|\d+[.)、．])\s+")
_MD_LINK = re.compile(
    r"\[(?P<label>(?:[^\[\]\n]|\[[^\]\n]*\])*)\]\((?P<destination>(?:[^()\n]|\([^()\n]*\))+)\)"
)
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_HTML_TAG = re.compile(r"<[^>]+>")
_BARE_LINK = re.compile(
    r"(?<![\w./~%+@-])(?:https?://[^\s<>`|\[\]()\"'：，（）。；、！？【】]+"
    r"|(?:\.{1,2}/|~/|Workspace/|Documents/)[^\s<>`|\[\]()\"'：，（）。；、！？【】]+"
    r"|/[A-Za-z][A-Za-z0-9._-]*/[^\s<>`|\[\]()\"'：，（）。；、！？【】]+)",
    re.IGNORECASE,
)
_PATH_PREFIX = re.compile(r"^(?:~/|\.{1,2}/|/|Workspace/|Documents/)", re.IGNORECASE)
_RELATIVE_PATH = re.compile(r"[^\s/:]+(?:/[^\s/:]+)+/?")
_INTERNAL_PATH = re.compile(r"(?:~/|/)?(?:[\w.~-]+/)*(?:\.local|\.worktrees|GH)/[^\s`<>|，。；、）]*")
_CITATIONS = re.compile(r"\[[BFES]\d{2,4}\](?:[、,，]\s*\[[BFES]\d{2,4}\])*")
_AUDIT_ID = r"(?:[BFES]\d{2,4}|SM-\d+)"
_AUDIT_TOKEN = re.compile(
    rf"(?<![A-Za-z0-9])(?:[A-Z]\d{{1,3}}/[A-Z]\d{{1,3}}|"
    rf"{_AUDIT_ID}(?:\s*[-–—~～至/]\s*{_AUDIT_ID})?)(?![A-Za-z0-9])"
)
_AUDIT_PARENS = re.compile(rf"[（(]\s*{_AUDIT_ID}(?![A-Za-z0-9])[^（）()]*[）)]")
_META_TITLES = re.compile(
    r"^(?:目录|索引|说明)$|(?:索引|文件|使用|阅读|维护)说明|更新记录|使用约定|变更记录"
    r"|分级说明|审阅拍板|差集|清理参考|只读记录|不执行删除|集中确认|待确认|小问题"
    r"|上游镜像|生活杂务|低优先级|杂项|来源登记|使用边界|重要缺口|普查草表"
)
_PROFILE_META_TITLES = re.compile(
    r"照片入口|重要缺口|使用边界|来源登记|已确认求职条件|更新记录|变更记录|维护说明|只读记录|审阅拍板|差集|清理参考"
)
_PROFILE_META_LINE = re.compile(
    r"^整理日期\s*[:：]|^以下从旧|^证件照只保留"
    r"|^仅说明|未进行.*核验|^编号\s*[:：]\s*字段与记录值"
    r"|事实编号|不静默改写|未获得直接依据|不展开学号|不作为独立实名核验|本材料按用户提供语境"
    r"|^当前保留|见下节"
)
_PROFILE_KEYS = {
    **PROFILE_KEYS, "本科学校": "school", "本科专业": "major", "毕业": "graduation",
    "主页": "portfolio_url", "portfolio": "portfolio_url", "求职邮箱": "email",
    "性别": "gender",
}
_CATEGORY_TITLES = {
    "核心项目", "项目", "项目经历", "项目作品", "作品集", "实习经历", "工作经历",
    "研究经历", "研究与论文", "科研与论文", "校园经历", "校园与实践", "个人经历", "其他经历",
}
_CATEGORIES = (
    ("实习经历", r"实习|工作经历|internship"),
    ("研究与论文", r"研究|科研|论文|学术|竞赛|荣誉|research"),
    ("产品作品", r"C\s*端|独立产品|产品|商业化"),
    ("校园与实践", r"校园|社团|志愿|活动|实践|学生组织"),
    ("AI 与工具", r"(?<![a-z0-9])AI(?![a-z0-9])|Agent|自动化|工具|开源|基础设施|框架"),
    ("内容与创作", r"内容|自媒体|(?<![a-z0-9])IP(?![a-z0-9])|创作|复盘"),
    ("项目作品", r"项目|作品|开发|project"),
)


def _clean(line):
    line = _LIST_MARKER.sub("", html.unescape(line))
    line = _MD_LINK.sub(r"\g<label>", line)
    line = re.sub(r"<br\s*/?>", "；", line, flags=re.IGNORECASE)
    line = _HTML_TAG.sub("", line)
    line = line.replace("**", "").replace("__", "").replace("`", "")
    line = _CITATIONS.sub("", line)
    line = _INTERNAL_PATH.sub("", line)
    line = _AUDIT_PARENS.sub("", line)
    line = _AUDIT_TOKEN.sub("", line)
    line = re.sub(r"^\s*[:：]\s*", "", line)
    line = re.sub(r"\s*[；;]?\s*；(?:\s*[；;])*\s*", "；", line)
    return " ".join(line.split()).strip(" ；")


def _title(line):
    return re.sub(r"^\d+[.)、．]\s*", "", _clean(line))


def _markdown_lines(content):
    fence = ""
    for line in content.splitlines():
        marker = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if marker and not fence:
            fence = marker[1]
        elif marker and marker[1].startswith(fence) and not marker[2].strip():
            fence = ""
        elif not fence:
            yield line


def _sections(lines):
    sections = [(0, "", [])]
    for line in lines:
        heading = _HEADING.match(line)
        if heading and len(heading[1]) <= 3:
            sections.append((len(heading[1]), _title(heading[2]), [line] if _extract_links([line]) else []))
        else:
            sections[-1][2].append(line)
    return sections


def _table_cells(line):
    if not line.strip().startswith("|"):
        return []
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def _separator(cells):
    return all(not cell or re.fullmatch(r":?-+:?", cell) for cell in cells)


def _key_value(line):
    cells = [_clean(cell) for cell in _table_cells(line)]
    if len(cells) >= 2:
        return cells[0], " · ".join(cell for cell in cells[1:] if cell)
    text = _clean(line)
    if _BARE_LINK.match(text):
        return "", text
    match = re.match(r"^([^:：。！？]{1,24})\s*[:：]\s*(.+)$", text)
    return (match[1].strip(), match[2]) if match else ("", text)


def _display_line(line):
    cells = [_clean(cell) for cell in _table_cells(line)]
    if cells and (_separator(cells)
                  or cells[0] in {"字段", "项目", "信息项", "项目名称"} and cells[1:] in (
                      ["内容"], ["说明"], ["信息"], ["值"],
                  )):
        return ""
    text = _clean(line)
    if not text or _HEADING.match(line) or re.fullmatch(r"[-*_—\s]{3,}", text):
        return ""
    label, value = _key_value(line)
    return f"{label}：{value}" if label and value else value or label


def _profile_content(sections):
    skipped_level = 0
    for level, title, lines in sections:
        if skipped_level and level > skipped_level:
            continue
        skipped_level = 0
        if level in (2, 3) and _PROFILE_META_TITLES.search(title):
            skipped_level = level
            continue
        audit = False
        facts = []
        for line in lines:
            cells = _table_cells(line)
            if not cells:
                audit = False
            elif len(cells) >= 2:
                header = [_clean(cell) for cell in cells]
                if (header[0].lower() in {"编号", "id", "序号", "来源编号"}
                        or any(re.fullmatch(r"来源(?:与性质)?|适用时间(?:[／/]口径)?|口径", cell)
                               for cell in header)):
                    audit = True
                    continue
                if audit:
                    if _separator(cells):
                        continue
                    line = cells[1]
            if not _PROFILE_META_LINE.search(_clean(line)):
                facts.append(line)
        yield level, title, facts


def _profile_key(line):
    return _PROFILE_KEYS.get(_key_value(line)[0].lower())


def _profile_summary(sections):
    for _, _, lines in sections:
        for line in lines:
            if _table_cells(line) or _profile_key(line) or _key_value(line)[0]:
                continue
            if _is_link_line(line):
                continue
            if text := _display_line(line):
                return re.split(r"(?<=[。！？])|(?<=[.!?])\s+", text, maxsplit=1)[0][:140]
    return ""


def _profile_sections(sections):
    result = []
    for level, title, lines in sections:
        if level == 2:
            result.append({"title": title, "items": []})
        elif level != 3 or not result:
            continue
        for line in lines:
            if _profile_key(line):
                continue
            if text := _display_line(line):
                result[-1]["items"].append(text[:140])
    return [{"title": section["title"], "items": section["items"][:5]}
            for section in result if section["title"] and section["items"]][:6]


def _link_kind(target):
    if (re.search(r"[<>*|`：，。（）；「」\r\n]", target) or "__" in target
            or _CITATIONS.search(target) or _AUDIT_TOKEN.search(target)
            or re.search(r"(?:^|/)(?:\.local|\.worktrees|GH|originals)/", target)
            or re.fullmatch(r"(?:Workspace|Documents)/?", target, re.IGNORECASE)
            or re.fullmatch(r"/[^/\s]+/?", target)
            or re.fullmatch(r"\d+(?:\.\d+)?/\d+(?:\.\d+)?", target)):
        return ""
    if target.lower().startswith(("https://", "http://")):
        if re.search(r"\s", target):
            return ""
        try:
            url = urlsplit(target)
        except ValueError:
            return ""
        if not url.hostname:
            return ""
        host = (url.hostname or "").lower()
        domains = set(host.split("."))
        if url.path.lower().endswith(".pdf"):
            return "doc"
        if domains & {"github", "gitlab"}:
            return "repo"
        if (domains & {"notion", "feishu", "lark", "larksuite", "docs"}
                or url.path.lower().endswith((".pdf", ".md"))):
            return "doc"
        return "web"
    if (_PATH_PREFIX.match(target) and not target.endswith(":")
            and target.removeprefix("./").strip("~/") not in {"", ".."}) or _RELATIVE_PATH.fullmatch(target):
        return "local"
    return ""


def _scan_links(line):
    occupied = []

    def overlaps(match):
        return any(match.start() < end and start < match.end() for start, end in occupied)

    for match in _MD_LINK.finditer(line):
        occupied.append(match.span())
        destination = re.split(r'''\s+["']''', match["destination"].strip(), maxsplit=1)[0]
        if destination.startswith("<") and destination.endswith(">"):
            destination = destination[1:-1]
        yield match.span(), match["label"], destination

    for match in _INLINE_CODE.finditer(line):
        if not overlaps(match):
            occupied.append(match.span())
            yield match.span(), "", match[1]

    visible = _HTML_TAG.sub(lambda match: " " * len(match[0]), line)
    for match in _BARE_LINK.finditer(visible):
        if not overlaps(match):
            target = match[0]
            if target.endswith("**") and line[:match.start()].endswith("**"):
                target = target[:-2]
            yield match.span(), "", target.rstrip(".,;:!?")


def _is_link_line(line):
    line = _LIST_MARKER.sub("", html.unescape(line)).strip()
    return any(span == (0, len(line)) and _link_kind(target)
               for span, _, target in _scan_links(line))


def _extract_links(lines, from_project=""):
    links = {}
    for line in lines:
        for _, label, target in sorted(_scan_links(html.unescape(line))):
            if kind := _link_kind(target):
                links.setdefault(target, {
                    "label": _clean(label or "") or target, "target": target,
                    "kind": kind, "from_project": from_project,
                })
    return list(links.values())


def _category(*headings):
    for heading in headings:
        for label, pattern in _CATEGORIES:
            if re.search(pattern, heading, re.IGNORECASE):
                return label
    return "个人经历"


def _entity_columns(cells):
    headings = [_clean(cell) for cell in cells]
    columns = {}
    for key, pattern in (
        ("period", r"时间|周期|年份|起止"),
        ("source", r"来源|位置|链接|目录|仓库|^links?$"),
        ("summary", r"摘要|简介|说明|描述|内容|^summary$"),
        ("role", r"^role$|^角色$"),
        ("tier", r"深度|分级|优先级|级别"),
        ("title", r"项目|资产|名称|经历|标题|^project$"),
    ):
        for index, heading in enumerate(headings):
            if index not in columns.values() and re.search(pattern, heading, re.IGNORECASE):
                columns[key] = index
                break
    return columns if {"title", "summary"} <= columns.keys() else {}


def _entity_headers(lines):
    for index, (line, following) in enumerate(zip(lines, lines[1:])):
        if (separator := _table_cells(following)) and _separator(separator):
            if columns := _entity_columns(_table_cells(line)):
                yield index, columns


def _has_entity_table(lines):
    return next(_entity_headers(lines), None) is not None


def _project_entries(sections):
    grouped_until = 0
    for index, (level, title, lines) in enumerate(sections):
        if index < grouped_until:
            continue
        if level == 3:
            if title and not _META_TITLES.search(title):
                yield title, "", lines
            continue
        if level != 2:
            if title and not _META_TITLES.search(title) and _has_entity_table(lines):
                yield title, "", lines
            continue
        end = index + 1
        while end < len(sections) and sections[end][0] == 3:
            end += 1
        grouped_until = end
        if not title or _META_TITLES.search(title):
            continue
        children = [child for child in sections[index + 1:end] if not _META_TITLES.search(child[1])]
        if _has_entity_table(lines):
            yield title, "", lines
            for _, child_title, child_lines in children:
                yield child_title, title, child_lines
        elif children and (title in _CATEGORY_TITLES or not any(_display_line(line) for line in lines)
                           or any(_has_entity_table(body) for _, _, body in children)):
            for _, child_title, child_lines in children:
                if child_title:
                    yield child_title, title, child_lines
        else:
            yield title, "", [*lines, *(line for _, _, body in children for line in body)]


def _project(title, category, summary, highlights, links, *, period="", theme="", featured=False):
    return dict(title=title, category=category, summary=summary, highlights=highlights, links=links,
                period=period, theme=theme, featured=featured)


def _clean_entity_summary(text):
    cleaned = _clean(text)
    cleaned = re.sub(r"[。；;]\s*(?:需确认|待确认|待补|严禁触碰私有)[^。]*。?$", "。", cleaned)
    return cleaned.strip(" ；")[:180]


def _entity_projects(lines, heading, parent):
    theme = re.sub(r"^(?:主线\s*\d+\s*[:：]|[一二三四五六七八九十]+[、.])\s*", "", heading or parent)
    headers = dict(_entity_headers(lines))
    columns = {}
    for index, line in enumerate(lines):
        cells = _table_cells(line)
        if index in headers:
            columns = headers[index]
            continue
        if not cells:
            columns = {}
        if not columns or _separator(cells):
            continue

        row = {key: cells[index] for key, index in columns.items() if index < len(cells)}
        title = _title(row.get("title", ""))
        tier = _clean(row.get("tier", ""))
        if (not title or re.fullmatch(r"[-—–]+", title)
                or re.search(r"(?<![A-Z])C(?:\s*级|[（(]仅索引)|仅索引归档|低优先级", tier)):
            continue
        period = _clean(row.get("period", ""))
        if "待补" in period or re.fullmatch(r"[-—–]+", period):
            period = ""
        summary = row.get("summary", "")
        yield _project(
            title, _category(theme, heading, title), _clean_entity_summary(summary),
            [f"角色：{_clean(row['role'])}"] if _clean(row.get("role", "")) else [],
            _extract_links([row.get("source", ""), summary], title)[:3],
            period=period, theme=theme,
            featured=bool(re.search(r"(?<![A-Z])A(?:\s*级|[（(]深度)|核心|重点", tier)),
        )


def _parse_projects(files):
    projects = []
    for path in files:
        try:
            content, _ = _read_profile_text(path, 512 * 1024)
        except OSError:
            continue
        sections = _sections(_markdown_lines(content))
        for title, parent, lines in _project_entries(sections):
            if _has_entity_table(lines):
                projects.extend(_entity_projects(lines, title, parent))
                continue
            entries = [(line, text) for line in lines if (text := _display_line(line))
                       and not _is_link_line(line)]
            links = _extract_links(lines, title)
            if not entries and not links:
                continue
            prose = [text for line, text in entries if not _LIST_MARKER.match(line)]
            highlights = [text[:110] for line, text in entries if _LIST_MARKER.match(line)]
            summary = " ".join((prose or [text for _, text in entries])[:2])[:160]
            projects.append(_project(title, _category(parent, title), summary, highlights[:3], links))
    return projects


def m1_markdown_files(root):
    pending = [(root, 0)]
    files = []
    remaining = 2048
    while pending and remaining and len(files) < 128:
        directory, depth = pending.pop()
        if directory.is_symlink():
            continue
        try:
            with os.scandir(directory) as entries:
                batch = sorted(islice(entries, remaining), key=lambda entry: entry.name)
            remaining -= len(batch)
            for entry in batch:
                name = entry.name.casefold()
                if name.startswith((".", "_")) or name in {"private", "sensitive", "originals", "私有", "敏感", "原件"}:
                    continue
                if depth < 8 and entry.is_dir(follow_symlinks=False):
                    pending.append((Path(entry.path), depth + 1))
                elif (name.endswith(".md") and entry.is_file(follow_symlinks=False)
                      and entry.stat(follow_symlinks=False).st_size <= 512 * 1024):
                    files.append(Path(entry.path))
                    if len(files) == 128:
                        break
        except OSError:
            continue
    return sorted(files)


try:
    import posix as _posix
except ImportError:  # Windows
    _posix = None


def _supports_dir_fd_open():
    # os.open 可能是包装函数，此时 os.supports_dir_fd 只登记 posix.open。
    return os.open in os.supports_dir_fd or (
        _posix is not None and getattr(_posix, "open", None) in os.supports_dir_fd
    )


@contextmanager
def open_confined_file(root, relative, *, private=False):
    """Walk from the trusted anchor without following links, then validate the open file."""
    root = root.absolute()
    if (relative.is_absolute() or not relative.parts
            or ".." in (*root.parts, *relative.parts)):
        raise PermissionError("Invalid local path")
    if (not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY")
            or not _supports_dir_fd_open()):
        raise PermissionError("Safe local file access is unavailable")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(root.anchor, directory_flags)
        stack.callback(os.close, directory)
        for index, part in enumerate((*root.parts[1:], *relative.parts[:-1]), 1):
            directory = os.open(part, directory_flags, dir_fd=directory)
            stack.callback(os.close, directory)
            if private and index >= len(root.parts) - 1 and stat.S_IMODE(os.fstat(directory).st_mode) != 0o700:
                raise PermissionError("Invalid proof directory permissions")
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        descriptor = os.open(relative.name, flags, dir_fd=directory)
        source = stack.enter_context(os.fdopen(descriptor, "rb"))
        opened = os.fstat(source.fileno())
        if not stat.S_ISREG(opened.st_mode) or (private and stat.S_IMODE(opened.st_mode) != 0o600):
            raise PermissionError("Invalid local file")
        yield source, opened


def _read_profile_text(path, limit):
    if os.name != "nt":
        with open_confined_file(path.parent, Path(path.name)) as (source, info):
            return source.read(limit).decode("utf-8-sig", errors="replace"), info.st_mtime
    # Windows text inputs are fixed project paths or files enumerated under the profile directory.
    # Raw PDF and proof routes always require open_confined_file.
    for candidate in (path, *path.parents):
        info = candidate.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError("Profile path is a reparse point")
    with path.open("rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("Invalid profile file")
        return source.read(limit).decode("utf-8-sig", errors="replace"), info.st_mtime


@dataclass(frozen=True)
class MasterResumeAsset:
    root: Path
    relative: Path
    label: str
    mtime: float


@contextmanager
def open_master_resume_asset(root, relative, kind):
    magic = {"pdf": b"%PDF-", "png": b"\x89PNG\r\n\x1a\n"}[kind]
    with open_confined_file(root, relative) as (source, info):
        if source.read(len(magic)) != magic:
            raise OSError("Invalid master resume file format")
        source.seek(0)
        yield source, info


def _resume_relative_path(root, path, follow_internal_links):
    if follow_internal_links:
        return path.resolve(strict=True).relative_to(root.resolve(strict=True))
    return path.relative_to(root)


def _valid_resume_asset(root, path, kind, *, follow_internal_links=False):
    try:
        relative = _resume_relative_path(root, path, follow_internal_links)
        with open_master_resume_asset(root, relative, kind) as (_, info):
            return MasterResumeAsset(root, relative, path.name, info.st_mtime)
    except (OSError, ValueError, RuntimeError):
        return None


def _dropped_resume_paths(root, excluded, *, follow_internal_links):
    candidates = []
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                path = Path(entry.path)
                if entry.name.startswith(".") or entry.name in excluded or path.suffix.lower() != ".pdf":
                    continue
                try:
                    relative = _resume_relative_path(root, path, follow_internal_links)
                    info = (root / relative).lstat()
                    if stat.S_ISREG(info.st_mode):
                        candidates.append((info.st_mtime_ns, path))
                except (OSError, ValueError, RuntimeError):
                    continue
    except OSError:
        pass
    return [path for _, path in sorted(candidates, reverse=True)]


def resolve_master_resume_assets(resume_content_path, profile_path, master_pdf_path=None):
    resume_dir = Path(resume_content_path).parent
    local_dir = Path(profile_path).parent

    def candidates():
        if master_pdf_path is not None:
            path = Path(master_pdf_path)
            yield path.parent, path, False
        yield local_dir, local_dir / "master-resume.pdf", False
        yield resume_dir, resume_dir / "master.pdf", False
        yield resume_dir, resume_dir / "resume.pdf", True
        resume_fixed = {"master.pdf", "resume.pdf"}
        local_fixed = {"master-resume.pdf"}
        if local_dir == resume_dir:
            resume_fixed |= local_fixed
        for path in _dropped_resume_paths(resume_dir, resume_fixed, follow_internal_links=True):
            yield resume_dir, path, True
        if local_dir != resume_dir:
            for path in _dropped_resume_paths(local_dir, local_fixed, follow_internal_links=False):
                yield local_dir, path, False

    for root, path, follow_links in candidates():
        pdf = _valid_resume_asset(root, path, "pdf", follow_internal_links=follow_links)
        if pdf:
            # The public alias and its output can each have a companion preview.
            resolved = root / pdf.relative
            previews = (path.with_suffix(".png"), resolved.with_name(path.stem + ".png"),
                        resolved.with_suffix(".png"))
            for preview in dict.fromkeys(previews):
                png = _valid_resume_asset(root, preview, "png", follow_internal_links=follow_links)
                if png:
                    return pdf, png
            return pdf, None
    return None, None


def _tex_groups(text, start, count):
    groups = []
    for _ in range(count):
        opening = re.match(r"\s*\{", text[start:])
        if not opening:
            break
        first = start + opening.end()
        depth = 1
        for token in re.finditer(r"\\.|[{}]", text[first:]):
            depth += {"{": 1, "}": -1}.get(token[0], 0)
            if depth == 0:
                groups.append(text[first:first + token.start()])
                start = first + token.end()
                break
        else:
            break
    return groups, start


def _tex_text(text):
    text = re.sub(r"\\(?:quad|qquad|enspace|hfill)\b", " ", text)
    text = re.sub(r"\\(?:begin|end)\{[^{}]*\}|\\[A-Za-z]+\*?(?:\[[^\]]*\])?", "", text)
    text = re.sub(r"\\([%&#_$~{}])", lambda match: match[1], text.replace(r"\\", " "))
    return re.sub(r"\s+", " ", text.replace("{", "").replace("}", "").replace("~", " ")).strip()


def _plain_tex(text):
    # Resolve nested link labels before stripping formatting commands.
    for match in reversed(list(re.finditer(r"\\href\b", text))):
        groups, end = _tex_groups(text, match.end(), 2)
        if len(groups) == 2:
            text = text[:match.start()] + groups[1] + text[end:]
    return _tex_text(text)


def _resume_payload(name="", meta=None, intent="", sections=None):
    sections = sections or []
    meta = meta or []
    lines = [name, *meta, intent]
    for section in sections:
        lines.append(section["title"])
        for entry in section["entries"]:
            lines.append(" · ".join(filter(None, (entry["title"], entry["subtitle"], entry["period"]))))
            lines.extend("• " + bullet for bullet in entry["bullets"])
    return dict(header=dict(name=name, meta=meta), intent=intent, sections=sections,
                raw_excerpt="\n".join(filter(None, lines))[:12000])


def _parse_master_resume(resume_content_path, resume_photo_path, pdf, png):
    tex_stamp = None
    try:
        text, tex_stamp = _read_profile_text(resume_content_path, 128 * 1024)
    except OSError:
        text = ""
    text = re.sub(r"(?<!\\)%[^\n]*", "", text)
    command = re.compile(r"(?<!\\)\\(ResumeHeader|ResumeIntent|section|ResumeEntry|item)\b\*?")
    matches = list(command.finditer(text))
    name = intent = ""
    meta, sections = [], []
    entry = None
    consumed = 0
    for index, match in enumerate(matches):
        if match.start() < consumed:
            continue
        kind = match[1].rstrip("*")
        if kind == "item":
            end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
            bullet = _plain_tex(text[match.end():end])
            if not bullet:
                continue
            if not sections:
                sections.append(dict(title="简历内容", entries=[]))
            if entry is None:
                entry = dict(title="", subtitle="", period="", bullets=[])
                sections[-1]["entries"].append(entry)
            entry["bullets"].append(bullet)
            continue
        groups, consumed = _tex_groups(text, match.end(), 1 if kind == "section" else 3)
        if not groups:
            continue
        if kind == "ResumeHeader":
            name = _plain_tex(groups[0])
            if len(groups) > 1:
                contact = groups[1]
                nested = next(command.finditer(contact), None)
                if nested and nested[1] == "ResumeIntent":
                    values, end = _tex_groups(contact, nested.end(), 3)
                    intent = " · ".join(filter(None, map(_plain_tex, values)))
                    contact = contact[:nested.start()] + contact[end:]
                meta = [value for part in re.split(r"\\\\|\|", contact) if (value := _plain_tex(part))]
        elif kind == "ResumeIntent":
            intent = " · ".join(filter(None, map(_plain_tex, groups)))
        elif kind == "section":
            sections.append(dict(title=_plain_tex(groups[0]), entries=[]))
            entry = None
        else:
            if not sections:
                sections.append(dict(title="简历内容", entries=[]))
            title, subtitle, period = list(map(_plain_tex, groups)) + [""] * (3 - len(groups))
            entry = dict(title=title, subtitle=subtitle, period=period, bullets=[])
            sections[-1]["entries"].append(entry)
    payload = _resume_payload(name, meta, intent, sections)
    if not payload["raw_excerpt"] and text.strip():
        payload["raw_excerpt"] = _plain_tex(text)[:12000]
    has_tex = bool(text.strip())
    stamps = [stamp for stamp in (tex_stamp if has_tex else None, pdf.mtime if pdf else None,
                                  png.mtime if png else None) if stamp is not None]
    stamp = max(stamps, default=None)
    try:
        photo = resume_photo_path.lstat()
        has_photo = stat.S_ISREG(photo.st_mode) and photo.st_size > 0
    except OSError:
        has_photo = False
    return dict(**payload, ready=has_tex or bool(pdf), source_kind="tex" if has_tex else "pdf" if pdf else "none",
                source_label="resume/content.tex" if has_tex else pdf.label if pdf else "",
                updated_at=datetime.fromtimestamp(stamp, timezone.utc).isoformat() if stamp is not None else "",
                has_photo=has_photo,
                has_pdf=bool(pdf), pdf_label=pdf.label if pdf else "",
                pdf_url="/api/profile/master-resume.pdf" if pdf else "",
                png_url="/api/profile/master-resume.png" if png else "")


def _read_markdown(path):
    return path.read_text(encoding="utf-8-sig", errors="replace")


def _profile_fields(lines):
    fields = {}
    for line in lines:
        label, value = _key_value(line)
        key = _PROFILE_KEYS.get(label.lower())
        if key not in (*_HEADLINE_FIELDS, "portfolio_url"):
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1].strip()
        if not value or re.fullmatch(r"[-—–:\s]+", value):
            continue
        if key == "portfolio_url":
            value = next((link["target"] for link in _extract_links([line])), "")
        if value:
            fields.setdefault(key, value)
    return fields


def _updated_at(paths):
    latest = None
    for path in paths:
        if path.is_file():
            stamp = path.stat().st_mtime
            latest = stamp if latest is None else max(latest, stamp)
    return datetime.fromtimestamp(latest, timezone.utc).isoformat() if latest is not None else ""


def _demo_profile():
    headline = {
        "name": "林小岚", "school": "浮岛理工学院", "major": "信息管理", "graduation": "2027 年",
        "portfolio_url": "https://xiaolan.example/portfolio",
        "summary": "关注 AI 产品体验、用户研究与数据产品，擅长把反馈整理为可验证的需求。",
    }
    sections = [
        {"title": "教育背景", "items": ["信息管理本科", "课程涵盖数据分析、交互设计与研究方法"]},
        {"title": "技能与工具", "items": ["Python 与 SQL 数据分析", "访谈、主题编码与低保真原型"]},
        {"title": "实践方向", "items": ["AI 工具体验测试", "校园社区活动与报名流程优化"]},
    ]
    projects = [
        _project("校园绘本助手", "项目作品", "为绘本创作者测试插画草稿工具，整理常见失败场景。",
                 ["编写创作与编辑流程的体验用例", "搭建 Python 样本评估脚本"],
                 _extract_links(["[体验用例](https://xiaolan.example/storybook)",
                                 "`~/Workspace/demo-storybook`"], "校园绘本助手"),
                 period="2026-06 至今", featured=True),
        _project("明信片社区用户研究", "研究与论文", "访谈虚构明信片社区的参与者，整理寄送与反馈环节的需求。",
                 ["完成访谈主题编码", "产出报名流程原型"],
                 _extract_links(["[研究笔记](https://xiaolan.example/research.pdf)"], "明信片社区用户研究")),
        _project("浮岛校园交换日", "校园与实践", "和志愿者一起组织校园交换活动，优化报名与到场流程。",
                 ["梳理活动反馈", "跟踪报名到场情况"],
                 _extract_links(["[活动复盘](https://xiaolan.example/swap-day)"], "浮岛校园交换日")),
    ]
    return headline, sections, projects, [f"[作品集]({headline['portfolio_url']})"]


def build_profile_overview(
    *, demo_mode: bool = False, profile_path: Path = PROFILE_PATH, m1_dir: Path = M1_DIR,
    resume_content_path: Path = RESUME_CONTENT_PATH, resume_photo_path: Path = RESUME_PHOTO_PATH,
    master_pdf_path=None,
) -> Dict[str, Any]:
    if demo_mode:
        headline, profile_sections, projects, profile_lines = _demo_profile()
        has_profile = has_resume = has_photo = True
        timestamps = [""] * 4
        master_resume = dict(**_resume_payload(
            headline["name"], [headline["school"], headline["major"], headline["graduation"]],
            "AI 产品体验与用户研究",
            [dict(title=section["title"], entries=[dict(
                title="", subtitle="", period="", bullets=section["items"]
            )]) for section in profile_sections] + [dict(title="项目经历", entries=[dict(
                title=project["title"], subtitle=project["summary"], period=project["period"],
                bullets=project["highlights"],
            ) for project in projects])],
        ), ready=True, source_kind="tex", source_label="示例底稿", updated_at="", has_photo=True, has_pdf=False, pdf_label="", pdf_url="", png_url="")
    else:
        profile_text = _read_markdown(profile_path) if profile_path.is_file() else ""
        has_profile = bool(profile_text.strip())
        m1_files = m1_markdown_files(m1_dir)
        pdf, png = resolve_master_resume_assets(resume_content_path, profile_path, master_pdf_path)
        master_resume = _parse_master_resume(resume_content_path, resume_photo_path, pdf, png)
        has_resume, has_photo = master_resume["ready"], master_resume["has_photo"]
        sections = list(_profile_content(_sections(_markdown_lines(profile_text))))
        profile_lines = [line for _, _, lines in sections for line in lines]
        fields = _profile_fields(profile_lines)
        headline = {key: fields.get(key, "") for key in (*_HEADLINE_FIELDS, "portfolio_url")}
        headline["summary"] = _profile_summary(sections)
        profile_sections = _profile_sections(sections)
        projects = _parse_projects(m1_files)
        timestamps = [_updated_at(paths) for paths in
                      ([profile_path], m1_files, [], [resume_photo_path])]
        timestamps[2] = master_resume["updated_at"]

    links = {}
    for number, project in enumerate(projects, start=1):
        project["id"] = f"proj-{number}"
        for link in project["links"]:
            links.setdefault(link["target"], link)
    for link in _extract_links(profile_lines):
        links.setdefault(link["target"], link)
    external_links = list(links.values())

    assets = [
        dict(id="profile_md", label="个人背景画像", ready=has_profile,
             hint="整理教育背景、技能与个人简介"),
        dict(id="m1_index", label="经历与项目索引", ready=bool(projects), count=len(projects),
             hint="补充经历、项目成果与相关链接"),
        dict(id="resume_tex", label="基础简历底稿", ready=has_resume,
             hint="准备定制简历时可复用的基础内容"),
        dict(id="resume_photo", label="简历证件照", ready=has_photo,
             hint="可为需要照片的简历准备一张证件照"),
    ]
    for asset, timestamp in zip(assets, timestamps):
        asset["updated_at"] = timestamp

    ready = bool(has_profile or projects or has_resume)
    graph = {
        "ready": ready,
        "center_label": "我的资料库",
        "branches": [
            dict(id="basics", label="个人画像", ready=has_profile, count=len(profile_sections),
                 meta=f"{len(profile_sections)} 个维度" if has_profile else "待建立"),
            dict(id="projects", label="经历与项目", ready=bool(projects), count=len(projects),
                 meta=f"{len(projects)} 项经历" if projects else "待补充"),
            dict(id="links", label="外部索引", ready=bool(external_links), count=len(external_links),
                 meta=f"{len(external_links)} 处关联" if external_links else "支持链接外部目录"),
            dict(id="resume", label="简历底稿", ready=has_resume, count=len(master_resume["sections"]),
                 meta=f'{len(master_resume["sections"])} 个章节' if master_resume["sections"]
                 else "底稿已就绪" if has_resume else "待整理"),
        ],
    }
    return dict(demo_mode=demo_mode, ready=ready, headline=headline, assets=assets, graph=graph,
                profile_sections=profile_sections, projects=projects, external_links=external_links,
                master_resume=master_resume)


_EMPLOYMENT_LABELS = {
    "internship": "实习", "intern": "实习", "实习": "实习",
    "full_time": "全职", "fulltime": "全职", "全职": "全职",
    "campus": "校招", "校招": "校招",
    "part_time": "兼职", "parttime": "兼职", "兼职": "兼职",
    "social": "社招", "社招": "社招",
}
_PRIORITY_LABELS = {"primary": "主方向", "secondary": "次方向", "fallback": "备选方向"}
_OUTSOURCING_LABELS = {"exclude": "排除外包岗位", "tag": "标注外包岗位", "off": "保留外包岗位"}
_LANGUAGE_LABELS = {"zh": "中文", "en": "英文"}
_STATUS_LABELS = {
    "success": "采集成功", "partial": "部分完成", "failed": "采集失败", "running": "采集中",
    "skipped": "已跳过", "auth_expired": "需要重新登录", "paused_risk": "已暂停",
}
_EMAIL_LABELS = {"auto_send": "审阅确认后自动发送", "draft_only": "审阅确认后存入邮箱草稿箱"}
_BOSS_LABELS = {"auto_send": "审阅确认后低频自动发送", "prefill_only": "审阅确认后预填内容供确认"}


def _demo_intent():
    return M0Config(
        intent_name="产品与用户研究实习",
        collect=CollectConfig(cities=["上海", "杭州"], employment_types=["internship"]),
        semantic=SemanticConfig(
            target_roles="AI 产品实习、用户研究实习、数据产品实习",
            focus_and_exclusions="优先关注能参与用户访谈、原型验证或数据分析的岗位。",
            hard_eligibility="每周到岗 4 天，至少实习 3 个月。",
            preferences=["每周到岗 4 天"],
        ),
        target_tracks=[
            TargetTrack("ai-product", "AI 产品实习", "primary", ["AI 产品", "体验测试"], "关注创作工具与助手体验"),
            TargetTrack("user-research", "用户研究实习", "secondary", ["用户访谈", "可用性测试"], "关注访谈与反馈分析"),
            TargetTrack("data-product", "数据产品实习", "secondary", ["数据产品", "指标分析"], "关注指标与数据工具"),
        ],
    )


def build_intent_overview(
    m0: M0Config, *, exists: bool, changed_since_search: bool, platform_health: List[Dict[str, Any]],
    demo_mode: bool = False,
) -> Dict[str, Any]:
    if demo_mode:
        m0 = _demo_intent()
        exists = True
        changed_since_search = False

    collect, rules, semantic, workflow = m0.collect, m0.rules, m0.semantic, m0.workflow
    if workflow.m3_trigger == "auto_pipeline":
        trigger_label = "找到高匹配岗位后自动准备材料"
        trigger_detail = f"单轮最多自动准备 {workflow.auto_prepare_cap} 份，依然等你逐份审阅通过"
    else:
        trigger_label = "先挑想投，再按需准备材料"
        trigger_detail = "你在「查看想投」确认心仪岗位后，再让助手批量制作简历与话术"

    latest_status = {row["platform"]: (row.get("latest_run") or {}).get("status") for row in platform_health}
    channels = [
        dict(id=platform, label=label, enabled=bool(collect.channels.get(platform, {}).get("enabled")),
             status=_STATUS_LABELS.get(latest_status.get(platform), "暂无采集记录"))
        for platform, label in SOURCE_PLATFORM_LABELS.items()
    ]
    return dict(
        demo_mode=demo_mode, exists=exists, changed_since_search=changed_since_search, intent_name=m0.intent_name,
        tracks=[dict(name=track.name, priority=_PRIORITY_LABELS[track.priority_tier],
                     keywords=list(track.keywords), note=track.focus) for track in m0.target_tracks],
        location=dict(cities=list(collect.cities), remote_ok=collect.remote_ok,
                      employment_types=[_EMPLOYMENT_LABELS.get(kind.strip().lower(), kind.strip() or "其他")
                                        for kind in collect.employment_types]),
        focus=dict(target_roles=semantic.target_roles, focus_and_exclusions=semantic.focus_and_exclusions,
                   hard_eligibility=semantic.hard_eligibility, priority_companies=semantic.priority_companies,
                   preferences=list(semantic.preferences)),
        boundaries=dict(daily_salary_min=rules.daily_salary_min, monthly_salary_min=rules.monthly_salary_min,
                        freshness_max_days=rules.freshness_max_days,
                        filter_outsourcing=_OUTSOURCING_LABELS[rules.filter_outsourcing],
                        excluded_title_keywords=list(rules.excluded_title_keywords),
                        blocked_companies=list(rules.blocked_companies),
                        languages=[_LANGUAGE_LABELS.get(language, language) for language in rules.languages]),
        automation=dict(
            m3_trigger_label=trigger_label, m3_trigger_detail=trigger_detail, channels=channels,
            delivery=[
                dict(id=route, label=DELIVERY_ROUTE_LABELS[route], mode_label=mode_label)
                for route, mode_label in (
                    ("email", _EMAIL_LABELS[workflow.delivery.email_mode]),
                    ("boss", _BOSS_LABELS[workflow.delivery.boss_mode]),
                    ("portal", "自动传简历并填表，停在提交前由你核对"),
                )
            ],
        ),
    )
