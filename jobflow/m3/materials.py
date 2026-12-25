from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager
from warnings import warn
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from jobflow.db import JobFlowDB
from jobflow.delivery.email_delivery import validate_email_address
from jobflow.models import default_channel_priority
from jobflow.paths import LOCAL_DIR, M1_DIR, PROFILE_PATH, resolve_repo_path, safe_json_loads

try:
    import posix as _posix
except ImportError:  # Windows
    _posix = None


def _supports_dir_fd_open():
    # os.open 可能是包装函数，此时 os.supports_dir_fd 只登记 posix.open。
    return os.open in os.supports_dir_fd or (
        _posix is not None and getattr(_posix, "open", None) in os.supports_dir_fd
    )


CHANNEL_TYPES = ("email", "boss", "portal")
SOURCE_PLATFORM_LABELS = {"official": "公司官网", "boss": "BOSS直聘", "xhs": "小红书", "shixiseng": "实习僧"}
DELIVERY_ROUTE_LABELS = {"email": "邮箱直投", "boss": "BOSS沟通", "portal": "官网网申"}
EMAIL_SOURCES = {"email"}
BOSS_SOURCES = {"boss", "boss_chat", "zhilian", "51job", "job51", "liepin", "boss_browser"}
PROFILE_LABELS = {
    "name": ("name", "姓名", "中文姓名", "真实姓名"),
    "phone": ("phone", "mobile", "手机", "手机号", "手机号码", "电话", "联系电话"),
    "email": ("email", "e-mail", "邮箱", "电子邮箱", "邮件地址", "求职邮箱", "联系邮箱", "常用邮箱", "个人邮箱"),
    "school": ("school", "university", "学校", "院校", "就读院校", "本科学校", "毕业院校", "学校名称"),
    "major": ("major", "专业", "专业名称", "本科专业"),
    "graduation": ("graduation", "graduation_date", "毕业时间", "预计毕业时间", "毕业年份", "毕业日期", "预计毕业"),
    "portfolio_url": ("portfolio_url", "个人网站", "作品集", "作品集链接"),
}
PROFILE_KEYS = {label: key for key, labels in PROFILE_LABELS.items() for label in labels}
ATTACHMENT_LIMIT = 10 * 1024 * 1024
ATTACHMENT_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".docx", ".pptx"}
FORBIDDEN_EXTENSIONS = {
    ".env", ".yaml", ".yml", ".db", ".sqlite", ".sqlite3", ".key", ".pem", ".json",
    ".sh", ".py", ".mjs", ".js", ".zip", ".rar",
}


def best_open_source(opp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    sources = (source for source in opp.get("sources", ())
               if source.get("source_status", "open") == "open")
    return max(sources, default=None, key=lambda source: source.get(
        "channel_priority", default_channel_priority(source.get("channel", ""), source.get("apply_method", ""))
    ))


_MANUAL_METHODS = {"wechat", "dm", "referral_code"}
_LEAD_HOSTS = {"xiaohongshu.com", "xhslink.com", "shixiseng.com", "zhipin.com"}


def _source_route(source):
    channel = (source.get("channel") or "").lower()
    method = (source.get("intake_method") or source.get("apply_method") or "").lower()
    target = source.get("apply_target") or source.get("target_email") or source.get("email_to") or ""
    if method in {"wechat", "dm"}:
        return "", ()
    if method in {"email", "referral_code"} or channel == "email":
        return ("email", (target,)) if validate_email_address(target) else ("", ())
    if channel in BOSS_SOURCES or method in BOSS_SOURCES:
        return "boss", ()
    official = channel == "official" or channel.startswith("official_")
    links = []
    if official or method == "portal" or channel in {"shixiseng", "shixiseng_browser"}:
        for value in (target, source.get("source_url")):
            url = _http_url(value)
            if url and not any(url.hostname.rstrip(".") == host or url.hostname.rstrip(".").endswith("." + host)
                               for host in _LEAD_HOSTS):
                links.append(value)
    return ("portal", tuple(links)) if links else ("", ())


def delivery_eligibility(opportunity: dict, sources: list[dict], material: Optional[dict] = None) -> dict:
    """Determine automation eligibility from open source evidence."""
    sources = sources or opportunity.get("sources", [])
    selected_route = material.get("channel_type") if material else None
    candidates = []
    for source in sources:
        if source.get("source_status", "open") != "open":
            continue
        route, targets = _source_route(source)
        if route and (selected_route is None or route == selected_route):
            priority = source.get("channel_priority", default_channel_priority(
                source.get("channel", ""), source.get("apply_method", ""),
            ))
            candidates.append((priority, route, targets))
    manual_evidence = any(
        _source_route(source)[0] == "" and (
            (source.get("intake_method") or source.get("apply_method")) in (_MANUAL_METHODS | EMAIL_SOURCES)
            or source_platform_for_channel(source.get("channel", "")) in {"xhs", "shixiseng"}
        )
        for source in sources
    )
    if candidates and material and manual_evidence:
        candidates = [(priority, route, targets) for priority, route, targets in candidates
                      if route == "boss" or material.get(
                          "email_to" if route == "email" else "portal_url",
                      ) in targets]
    if not candidates and material and not manual_evidence and selected_route == "email":
        # Ordinary company leads can have an operator-supplied mailbox.
        # Aggregator/manual sources must provide independent delivery evidence.
        if validate_email_address(material.get("email_to")) and any(
            source.get("source_status", "open") == "open" and (
                source.get("channel") == "official" or (source.get("channel") or "").startswith("official_")
            ) for source in sources
        ):
            candidates.append((0, "email", ()))
    if candidates:
        _, route, _ = max(candidates, key=lambda item: item[0])
        return {"automated": True, "manual_only": False, "reason": "",
                "suggested_channel": route, "manual_hint": ""}
    return {"automated": False, "manual_only": True,
            "reason": "缺少支持此投递路线的开放来源，请人工处理",
            "suggested_channel": "", "manual_hint": "回原帖核对联系方式，投递后补记结果"}


def infer_channel_type(opp: Dict[str, Any]) -> str:
    return delivery_eligibility(opp, opp.get("sources", []))["suggested_channel"]


def source_platform_for_channel(channel: str) -> str:
    if channel == "xhs":
        return "xhs"
    if channel in ("boss", "boss_browser", "zhilian", "51job", "job51", "liepin"):
        return "boss"
    if channel in ("shixiseng", "shixiseng_browser"):
        return "shixiseng"
    return "official"


def infer_source_platform(opp: Dict[str, Any]) -> str:
    source = best_open_source(opp) or next(iter(opp.get("sources", [])), {})
    return source_platform_for_channel(source.get("channel", ""))


def load_m1_profile_fields(profile_md_path: Optional[Path] = None) -> Dict[str, str]:
    path = Path(profile_md_path) if profile_md_path is not None else PROFILE_PATH
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    fields = {}
    fence = ""
    skip_section = False
    for line in lines:
        line = line.strip()
        if line.startswith(("```", "~~~")):
            if not fence or line.startswith(fence):
                fence = "" if fence else line[:3]
            continue
        if fence:
            continue
        if line.startswith("## "):
            skip_section = line[3:].strip().rstrip("#").strip() in {
                "来源登记", "照片入口", "重要缺口与使用边界",
            }
            continue
        if skip_section:
            continue
        if line.startswith("|"):
            parts = [cell.strip() for cell in line.strip("|").split("|")]
            if len(parts) >= 2 and re.fullmatch(r"[A-Z]\d+", parts[0]):
                parts = re.split(r"[:：]", parts[1], maxsplit=1)
        else:
            parts = re.split(r"[:：]", re.sub(r"^(?:[-+*]|\d+[.)])\s+", "", line), maxsplit=1)
        if len(parts) < 2:
            continue
        label, value = parts[:2]
        key = PROFILE_KEYS.get(label.strip().strip("*_`").strip().lower())
        value = value.strip().strip("*`").strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1].strip()
        if key == "portfolio_url":
            link = re.fullmatch(r"\[[^\]]*\]\((https?://[^\s]+)\)", value)
            if link:
                value = link[1]
        if key and value and not re.fullmatch(r"[-:\s]+", value):
            fields.setdefault(key, value)
    return fields


def _http_url(value):
    if (not isinstance(value, str) or not value.strip()
            or re.search(r"[\s\\\x00-\x1f\x7f]", value)):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None:
            _ = url.port
            return url
    except ValueError:
        pass
    return None


def open_boss_source(db, opportunity_id):
    for source in db.get_sources_for_opportunity(opportunity_id):
        if source["channel"] not in {"boss", "boss_browser"} or source["source_status"] != "open":
            continue
        url = _http_url(source["source_url"])
        if url and url.scheme == "https" and (
            url.hostname == "zhipin.com" or url.hostname.endswith(".zhipin.com")
            or (db.get_meta("demo_seed") == "1" and url.hostname == "boss.jobflow.example")
        ) and (re.fullmatch(r"/job_detail/[\w-]+(?:\.html|/)?", url.path)
               or re.search(r"(?:^|&)encryptJobId=[^&]+", url.query)
               or url.hostname == "boss.jobflow.example"):
            return source
    return None


def _check_attachment_path(path: Path, *, check_exists: bool) -> Path:
    local = LOCAL_DIR.resolve()
    m1 = local / "m1"
    home = Path.home()
    blocked = {(home / name).resolve() for name in (".ssh", ".aws", ".gnupg", ".kube")}
    blocked.update(home.resolve() / name for name in (".ssh", ".aws", ".gnupg", ".kube"))
    try:
        resolved = path.resolve(strict=check_exists)
        for candidate in (path, Path(os.path.abspath(path)), resolved):
            if candidate.suffix.lower() in FORBIDDEN_EXTENSIONS or candidate.suffix.lower() not in ATTACHMENT_EXTENSIONS:
                raise ValueError("附件扩展名不在允许列表中")
            if any(root in (candidate, *candidate.parents) for root in blocked):
                raise ValueError("禁止附加凭据目录中的文件")
            for local_root in (LOCAL_DIR, local):
                if local_root in candidate.parents and local_root / "m1" not in candidate.parents:
                    raise ValueError("本地资料仅允许附加 .local/m1 中的文件")
        if any(root / "m1" in path.parents for root in (LOCAL_DIR, local)) and m1 not in resolved.parents:
            raise ValueError("附件路径不能通过符号链接离开 .local/m1")
        return resolved
    except (OSError, RuntimeError) as error:
        raise ValueError(f"附件无法访问（{type(error).__name__}）") from None


@contextmanager
def open_attachment(path: str | Path, *, reject_links: bool = False):
    """Open an approved regular file without following links during the open."""
    try:
        original = resolve_repo_path(path)
        resolved = _check_attachment_path(original, check_exists=True)
        if original.is_symlink() or (reject_links and any(p.is_symlink() for p in original.parents)):
            raise ValueError("附件文件不能是符号链接")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        if _supports_dir_fd_open() and hasattr(os, "O_NOFOLLOW"):
            directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            # For BYO-PDF open the original path components, even if a link
            # appeared during path validation.
            opened = original if reject_links else resolved
            if ".." in opened.parts:
                raise ValueError("附件路径不能包含上级目录引用")
            directory = os.open(opened.anchor, directory_flags)
            try:
                for part in opened.parts[1:-1]:
                    child = os.open(part, directory_flags, dir_fd=directory)
                    os.close(directory)
                    directory = child
                fd = os.open(opened.name, flags, dir_fd=directory)
            finally:
                os.close(directory)
        else:
            if reject_links:
                raise ValueError("当前系统无法核验 PDF 路径的链接安全，请在支持安全打开的平台导入")
            fd = os.open(resolved, flags | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("附件必须是普通文件")
            yield resolved, handle, info.st_size
    except (OSError, RuntimeError) as error:
        raise ValueError(f"附件无法读取（{type(error).__name__}）") from None


def _is_file_attachment(item):
    return item.get("status") == "attached" or (
        item.get("status") != "missing"
        and (item.get("kind") == "file" or (not item.get("kind") and bool(item.get("path"))))
    )


def validate_extra_attachments(
    attachments: list[dict], *, check_exists: bool = True,
    max_total_bytes: Optional[int] = ATTACHMENT_LIMIT,
) -> list[dict]:
    if not isinstance(attachments, list) or any(not isinstance(item, dict) for item in attachments):
        raise ValueError("额外附件必须是对象列表")
    validated = []
    total = 0
    for item in attachments:
        row = {key: item[key] for key in _ATTACHMENT_FIELDS if key in item}
        if row.get("status") == "attached" or (
            row.get("kind") == "file" and row.get("status") != "missing"
        ):
            value = row.get("path")
            if not isinstance(value, (str, Path)) or not str(value).strip():
                raise ValueError("已附加的文件缺少路径")
            if check_exists:
                with open_attachment(value) as (path, _, size):
                    pass
                row.update(path=str(path), size_bytes=size)
            else:
                if not str(value).startswith("demo://"):
                    path = _check_attachment_path(resolve_repo_path(value), check_exists=False)
                    row["path"] = str(path)
                elif Path(value).suffix.lower() not in ATTACHMENT_EXTENSIONS:
                    raise ValueError("附件扩展名不在允许列表中")
                size = row.get("size_bytes", 0)
                if type(size) is not int or size < 0:
                    raise ValueError("附件大小必须是非负整数")
            total += size
            if max_total_bytes is not None and total > max_total_bytes:
                raise ValueError(f"附件总大小超过限制（{max_total_bytes} 字节）")
        validated.append(row)
    return validated


_ATTACHMENT_FIELDS = ("path", "name", "kind", "url", "status", "size_bytes", "required_by_jd")


def material_extra_attachments(material: dict) -> list[dict]:
    raw = material.get("extra_attachments_json")
    if "extra_attachments" in material:
        raw = material["extra_attachments"]
    items = [] if raw is None else safe_json_loads(raw)
    if not isinstance(items, list):
        raise ValueError("额外附件必须是对象列表")
    if any(not isinstance(item, dict) for item in items):
        raise ValueError("额外附件必须是对象列表")
    return [{key: item[key] for key in _ATTACHMENT_FIELDS if key in item} for item in items]


def normalize_attachment_manifest(
    material: dict, *, provider_limit_bytes: Optional[int] = None, check_exists: bool = True,
) -> list[dict]:
    """Return sendable file entries, with an advisory limit on encoded attachment bytes."""
    path = material.get("resume_pdf_path")
    primary = [{"kind": "file", "path": path, "name": material.get("attachment_name"),
                "status": "attached"}] if path else []
    files = primary + [
        {**item, "status": "attached"}
        for item in material_extra_attachments(material) if _is_file_attachment(item)
    ]
    manifest = []
    seen = set()
    for row in validate_extra_attachments(files, check_exists=check_exists, max_total_bytes=None):
        original = Path(row["path"])
        requested_name = row.get("name")
        if not isinstance(requested_name, str) or not requested_name.strip(" ."):
            requested_name = original.name
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", requested_name).strip(" .")
        if not name.lower().endswith(original.suffix.lower()):
            name += original.suffix
        filename = Path(name)
        display_name = filename.name
        index = 2
        while display_name.casefold() in seen:
            display_name = f"{filename.stem} ({index}){filename.suffix}"
            index += 1
        seen.add(display_name.casefold())
        manifest.append({"path": str(original), "display_name": display_name, "size_bytes": row.get("size_bytes", 0),
                         "required_by_jd": row.get("required_by_jd") is True})
    if provider_limit_bytes is not None:
        encoded = 0
        for entry in manifest:
            base64_chars = 4 * ((entry["size_bytes"] + 2) // 3)
            encoded += base64_chars + 2 * ((base64_chars + 75) // 76)
        if encoded > provider_limit_bytes:
            warn(f"附件编码后约 {encoded} 字节，超过服务商提示阈值 {provider_limit_bytes} 字节",
                 UserWarning, stacklevel=2)
    return manifest


def validate_material_ready(db, material: dict, *, demo_mode: bool = False) -> list[str]:
    channel = material.get("channel_type")
    oid = material.get("opportunity_id")
    sources = db.get_sources_for_opportunity(oid) if oid else []
    eligibility = delivery_eligibility({}, sources, material)
    errors = []
    if sources and eligibility["manual_only"]:
        errors.append(eligibility["reason"])
    resume = material.get("resume_pdf_path")
    primary = []

    def has_text(key):
        value = material.get(key)
        return isinstance(value, str) and bool(value.strip())

    if channel in {"email", "portal"}:
        if not isinstance(resume, (str, Path)) or Path(resume).suffix.lower() != ".pdf":
            errors.append("缺少有效的简历 PDF")
        else:
            primary.append({"status": "attached", "path": resume})
    if channel == "email":
        if not validate_email_address(material.get("target_email", material.get("email_to", ""))):
            errors.append("收件邮箱格式无效")
        if not has_text("email_subject"):
            errors.append("邮件主题不能为空")
        if not has_text("email_body"):
            errors.append("邮件正文不能为空")
        try:
            extras = material_extra_attachments(material)
            if any(isinstance(item, dict) and item.get("required_by_jd") is True
                   and item.get("status") == "missing" for item in extras):
                errors.append("缺少岗位要求的必需附件")
            validate_extra_attachments(primary + extras, check_exists=not demo_mode)
        except ValueError as error:
            errors.append(str(error))
    elif channel == "boss":
        if not has_text("greeting_text"):
            errors.append("BOSS 招呼语不能为空")
        if not open_boss_source(db, material.get("opportunity_id")):
            errors.append("缺少有效且开放的 BOSS 岗位链接")
    elif channel == "portal":
        if not _http_url(material.get("portal_url")):
            errors.append("网申链接必须是有效的 HTTP(S) 地址")
        if primary and not demo_mode:
            try:
                with open_attachment(resume) as (resolved, _, _):
                    if resolved.suffix.lower() != ".pdf":
                        raise ValueError("简历必须是 PDF 文件")
            except ValueError as error:
                errors.append(f"简历 PDF 不可用（{error}）")
    else:
        errors.append("未知投递渠道")
    return errors


_RICH_SECTIONS = (
    ("portfolio", r"作品集(?:链接|文件)?|作品链接|portfolio"),
    ("awards", r"竞赛|获奖|荣誉|奖项|competition|award"),
    ("certificates", r"证书|认证|certificate|certification"),
    ("languages", r"语言|外语|language"),
    ("social_accounts", r"社交账号|个人主页|个人网站|github|figma|notion|social|website"),
    ("projects", r"项目|作品|project"),
)
_RICH_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)|(https?://[^\s<>\x60|)，；]+)")
_PROJECT_COLUMNS = {
    "name": {"项目", "项目名称", "项目名", "资产名称", "名称", "name", "project", "project name"},
    "role": {"角色", "项目角色", "本人角色", "我的角色", "职责", "role"},
    "timeframe": {"时间", "时间范围", "起止时间", "项目时间", "年份", "日期", "timeframe", "period"},
}


def load_m1_rich_profile(profile_md_path: Path | None = None, m1_dir: Path | None = None) -> dict:
    """Read the structured portions of the M1 Markdown index and its explicit links."""
    root = (m1_dir or M1_DIR).resolve()
    output = {key: [] for key, _ in _RICH_SECTIONS}
    try:
        files = sorted(path for path in root.rglob("*")
                       if path.suffix.lower() == ".md" and not path.is_symlink() and path.is_file())
    except OSError:
        files = []

    def add(key, entry):
        if entry not in output[key]:
            output[key].append(entry)

    def project_entry(name):
        for entry in output["projects"]:
            if entry["name"] == name:
                return entry
        entry = {"name": name, "role": "", "timeframe": "", "links": []}
        output["projects"].append(entry)
        return entry

    def clean(value):
        return re.sub(r"^(?:[-+*]|\d+[.)、])\s+", "", value.strip()).strip("*_\x60 ").strip()

    def links(line, base):
        for match in _RICH_LINK.finditer(line):
            label, target = match[1], match[2] or match[3]
            target = target.rstrip(".,;。")
            if url := _http_url(target):
                platform = next((name for name in ("github", "figma", "notion")
                                 if url.hostname.split(".")[-2:-1] == [name]
                                 or url.hostname == f"{name}.so"), "")
                yield {"name": label or target, "url": target}, platform
            elif Path(target).suffix.lower() in ATTACHMENT_EXTENSIONS:
                try:
                    target_path = base / target
                    resolved = target_path.resolve(strict=True)
                    if (root in resolved.parents and resolved.is_file()
                            and not any(part.is_symlink() for part in (target_path, *target_path.parents))):
                        target_path = resolved
                        yield {"name": label or target_path.name, "path": str(target_path)}, ""
                except (OSError, RuntimeError, ValueError):
                    continue

    for path in dict.fromkeys([profile_md_path or PROFILE_PATH, *files]):
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            continue
        fence = ""
        section = ""
        section_level = 0
        project = None
        columns = []
        for raw in lines:
            line = raw.strip()
            if line.startswith(("\x60\x60\x60", "~~~")):
                if not fence or line.startswith(fence):
                    fence = "" if fence else line[:3]
                continue
            if not line or fence:
                continue
            heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", line)
            if heading:
                name = clean(heading[2])
                level = len(heading[1])
                category = next((key for key, pattern in _RICH_SECTIONS
                                 if re.search(pattern, name, re.I)), "")
                explicit = re.fullmatch(r"(?:项目(?:名称)?|project)\s*[:：]\s*(.+)", name, re.I)
                if explicit:
                    section, section_level, project = "projects", level, project_entry(clean(explicit[1]))
                elif section == "projects" and level > section_level:
                    project = project_entry(name)
                elif section and level > section_level and not category:
                    add(section, {"name": name})
                else:
                    section, section_level, project = category, level, None
                columns = []
                continue
            found = list(links(line, path.parent))
            if line.startswith("|"):
                cells = [clean(value) for value in line.strip("|").split("|")]
                if all(re.fullmatch(r"[:\s-]+", cell) for cell in cells):
                    continue
                labels = [next((key for key, values in _PROJECT_COLUMNS.items()
                                if cell.lower() in values), "") for cell in cells]
                if "name" in labels and (section in {"projects", "awards"} or "timeframe" in labels):
                    columns = labels
                    continue
                if columns:
                    entry = {"name": "", "role": "", "timeframe": "", "links": [link for link, _ in found]}
                    entry.update({key: value for key, value in zip(columns, cells) if key})
                    if entry["name"] and section == "awards":
                        add("awards", entry)
                    elif entry["name"]:
                        indexed = project_entry(entry["name"])
                        for key in ("role", "timeframe"):
                            if entry[key]:
                                indexed[key] = entry[key]
                        indexed["links"].extend(link for link in entry["links"] if link not in indexed["links"])
                    continue
                if len(cells) < 2 or cells[0] in {"字段", "项目"}:
                    continue
                line = f"{cells[0]}：{cells[1]}"
            parts = re.split(r"[:：](?!//)", clean(line), maxsplit=1)
            label, value = clean(parts[0]), clean(parts[-1])
            category = next((key for key, pattern in _RICH_SECTIONS
                             if re.fullmatch(pattern, label, re.I)), section)
            if len(parts) == 2 and value and label.lower() in _PROJECT_COLUMNS["name"] and category == "projects":
                project = project_entry(value)
            if project is not None:
                for key, labels in _PROJECT_COLUMNS.items():
                    if len(parts) == 2 and label.lower() in labels and key != "name":
                        project[key] = value
                project["links"].extend(link for link, _ in found if link not in project["links"])
            for link, platform in found:
                if category == "portfolio":
                    add("portfolio", link)
                if "url" in link and (platform or category == "social_accounts"):
                    add("social_accounts", {**link, "platform": platform or "website"})
            if category in {"awards", "certificates", "languages"} and value:
                add(category, {"name": value} if not found else {"name": label, "links": [link for link, _ in found]})
    return output


def with_email_valid(material: Dict[str, Any]) -> Dict[str, Any]:
    return {
        **material,
        "email_valid": (validate_email_address(material.get("email_to", ""))
                        if material["channel_type"] == "email" else None),
    }


def save_material_bundle(db: JobFlowDB, opportunity_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    previous = db.get_material(opportunity_id) or {}
    channel_type = payload.get("channel_type", previous.get("channel_type"))
    if channel_type not in CHANNEL_TYPES:
        raise ValueError("Invalid material channel_type")
    if channel_type == "email" and not isinstance(payload.get("email_to", ""), str):
        raise ValueError("email_to must be a string")
    sources = db.get_sources_for_opportunity(opportunity_id)
    proposed = {**previous, **payload, "channel_type": channel_type}
    eligibility = delivery_eligibility({}, sources, proposed)
    if sources and eligibility["manual_only"] and (
        not previous or payload.get("review_status") == "approved" or channel_type != previous.get("channel_type")
    ):
        raise ValueError(eligibility["reason"])
    if "resume_pdf_path" in payload:
        payload = {**payload, "review_status": "draft"}
    return with_email_valid(db.upsert_material(opportunity_id, payload))


def list_queued_for_m3(db: JobFlowDB, *, include_existing: bool = False) -> List[Dict[str, Any]]:
    materials = {row["opportunity_id"]: row for row in db.list_materials()}
    opportunities = [
        opp for opp in db.list_opportunities(status="queued", only_admitted=False, limit=2**63 - 1)
        if include_existing or opp["opportunity_id"] not in materials
    ]
    sources = db.get_sources_for_opportunities([opp["opportunity_id"] for opp in opportunities])
    queued = []
    for opp in opportunities:
        oid = opp["opportunity_id"]
        material = materials.get(oid)
        opp["sources"] = sources[oid]
        platform = infer_source_platform(opp)
        eligibility = delivery_eligibility(opp, sources[oid])
        route = eligibility["suggested_channel"]
        matching = [source for source in sources[oid] if _source_route(source)[0] == route]
        queued.append({
            **opp, "best_source": best_open_source({"sources": matching}) or best_open_source(opp),
            "channel_type": route,
            "source_platform": platform, "source_platform_label": SOURCE_PLATFORM_LABELS[platform],
            "delivery_route": route, "delivery_route_label": DELIVERY_ROUTE_LABELS.get(route, "人工投递"),
            **eligibility,
            "material": with_email_valid(material) if material else None,
        })
    return queued
