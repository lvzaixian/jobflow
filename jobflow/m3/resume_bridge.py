from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timezone
from itertools import count
from pathlib import Path
from typing import Iterable, Optional, Tuple, Union

from ..paths import resolve_repo_path, safe_json_loads
from .materials import delivery_eligibility, open_attachment


@dataclass(frozen=True)
class ResumeBuildResult:
    bundle_dir: Path
    pdf_path: Path
    png_path: Optional[Path]
    content_tex_path: Optional[Path]
    version_name: str
    page_count: int
    assets_used: Tuple[str, ...]
    cleaned_run_dir: bool
    material_revision: str = ""


def _name_component(value: str) -> str:
    cleaned = re.sub(r"[^\w.-]+", "_", value)
    cleaned = cleaned.encode("utf-8")[:90].decode("utf-8", errors="ignore")
    return cleaned[:34].strip("._")


def _output_location(company, role, opportunity_id, repo_root, resume_dir, output_dir, build_date):
    module = (resolve_repo_path(resume_dir) if resume_dir is not None
              else resolve_repo_path(repo_root) / "resume").resolve()
    outputs = resolve_repo_path(output_dir) if output_dir is not None else module / "outputs"
    if outputs.is_symlink():
        raise ValueError("Résumé output directory cannot be a symlink")
    company_name, role_name = _name_component(company), _name_component(role)
    if not company_name or not role_name:
        raise ValueError("Company and role must each have a usable name")
    suffix = f"_{_name_component(opportunity_id[:6])}" if opportunity_id else ""
    return module, outputs, f"{build_date or date.today()}_{company_name}_{role_name}{suffix}"


def _validate_percent(source: str) -> None:
    for number, line in enumerate(source.splitlines(), 1):
        comment = re.search(r"^(?:[^%\\]|\\.)*%", line)
        if comment and line[:comment.end() - 1].rstrip()[-1:].isdigit():
            raise ValueError(rf"第 {number} 行的数字后有未转义的百分号，请写成 \%")


def _validate_arguments(name: str, tail: str) -> None:
    for _ in range(3):
        tail = tail.lstrip()
        if not tail.startswith("{"):
            raise ValueError(f"\\{name} requires three braced arguments")
        depth = 1
        for token in re.finditer(r"\\.|[{}]", tail[1:]):
            if token[0] == "{":
                depth += 1
            elif token[0] == "}":
                depth -= 1
                if depth == 0:
                    tail = tail[1 + token.end():]
                    break
        else:
            raise ValueError(f"\\{name} has an unclosed argument")


def _referenced_assets(
    content: str, resume_dir: Path, assets: Iterable[Path]
) -> Tuple[Path, ...]:
    # Tokenize escaped characters so an escaped percent stays in the source.
    active = re.sub(r"\\.|%[^\n]*", lambda match: "" if match[0][0] == "%" else match[0], content)
    available = {}
    for path in map(Path, assets):
        if path.name in available and path.resolve() != available[path.name].resolve():
            raise ValueError(f"Multiple résumé assets named {path.name}")
        available[path.name] = path

    commands = re.finditer(r"\\([a-zA-Z]+)|\\[^\n]", active)
    seen = set()
    referenced = {}
    for command in commands:
        name = command[1]
        if name in {"ResumeHeader", "ResumeEntry"}:
            seen.add(name)
            _validate_arguments(name, active[command.end():])
        if name == "ResumePhoto":
            photo = re.match(r"\s*\{([^{}]+)\}", active[command.end():])
            filename = photo[1].strip() if photo else ""
            if not filename or re.search(r"[/\\\x00-\x1f]", filename) or filename in {".", ".."}:
                raise ValueError(r"\ResumePhoto requires a literal asset filename")
            path = available.get(filename, resume_dir / filename)
            if not path.is_file():
                raise FileNotFoundError(f"Missing résumé photo asset: {filename}")
            referenced[filename] = path.absolute()

    missing = {"ResumeHeader", "ResumeEntry"} - seen
    if missing:
        raise ValueError("Missing résumé template macros: " + ", ".join(sorted(missing)))
    return tuple(referenced.values())


def _invoke(runner: Path, *args: object) -> dict:
    with subprocess.Popen(
        [sys.executable, str(runner), *map(str, args)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
        start_new_session=os.name == "posix",
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=150)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            process.communicate()
            raise RuntimeError(f"Résumé {args[0]} exceeded 150 seconds") from None
    if process.returncode:
        raise RuntimeError(f"Résumé {args[0]} failed:\n{stderr.strip()}")
    return json.loads(stdout)


def _verify_artifacts(package: Path) -> int:
    try:
        info = subprocess.check_output(
            ["pdfinfo", str(package / "resume.pdf")], text=True,
            env={**os.environ, "LC_ALL": "C"}, timeout=15,
        )
    except FileNotFoundError:
        raise ValueError("未找到 pdfinfo，请安装 Poppler，或使用 BYO-PDF 导入已有 PDF（无需 TeX）") from None
    if not re.search(r"^Pages:[ \t]+1[ \t]*$", info, re.MULTILINE):
        raise ValueError("Résumé PDF must contain exactly one page")
    size = re.search(r"^Page size:[ \t]+([\d.]+) x ([\d.]+) pts", info, re.MULTILINE)
    if not size or abs(float(size[1]) - 595.28) > 1 or abs(float(size[2]) - 841.89) > 1:
        raise ValueError("简历 PDF 必须为纵向 A4 尺寸")

    with (package / "resume.png").open("rb") as png:
        if png.read(8) == b"\x89PNG\r\n\x1a\n":
            while len(header := png.read(8)) == 8:
                length, kind = struct.unpack(">I4s", header)
                if kind == b"pHYs" and length == 9:
                    # PNG stores pixels per metre, rounded from 300 pixels per inch.
                    if png.read(9) == struct.pack(">IIB", 11811, 11811, 1):
                        return 1
                    break
                if kind in {b"IDAT", b"IEND"}:
                    break
                png.seek(length + 4, os.SEEK_CUR)
    raise ValueError("Résumé PNG must be rendered at 300 dpi")


def build_resume_bundle(
    company: str,
    role: str,
    content_tex: Union[str, Path],
    jd_text: str,
    source_record: str,
    *,
    opportunity_id: str = "",
    repo_root: Path = Path(__file__).resolve().parents[2],
    resume_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None,
    assets: Iterable[Path] = (),
    build_date: Optional[date] = None,
    replace_latest: bool = False,
    db=None,
    protected_paths: Iterable[Path | str] = (),
) -> ResumeBuildResult:
    """Build LaTeX into a new version and optionally rebind the named material.

    The legacy replace_latest and protected_paths keywords are retained for
    callers. Every publication now preserves all existing bundles.
    """
    module, outputs, name = _output_location(
        company, role, opportunity_id, repo_root, resume_dir, output_dir, build_date,
    )
    expected = _capture_material(db, opportunity_id)
    content = resolve_repo_path(content_tex).read_bytes() if isinstance(content_tex, Path) else content_tex.encode("utf-8")
    _validate_percent(content.decode("utf-8"))
    photos = _referenced_assets(content.decode("utf-8"), module, map(resolve_repo_path, assets))
    runner = module / "scripts/run.py"
    outputs.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The runner can leave a directory even when prepare fails before reporting its ID.
    # Owning a private module makes every failure path cleanable.
    with tempfile.TemporaryDirectory(prefix=".resume-build-", dir=outputs) as temporary:
        stage = Path(temporary).resolve()
        shutil.copyfile(module / "template.tex", stage / "template.tex")
        (stage / "content.tex").write_bytes(content)
        jd = stage / "JD/jd.txt"
        jd.parent.mkdir()
        jd.write_text(jd_text, encoding="utf-8")
        sources = stage / "来源记录.md"
        sources.write_text(source_record, encoding="utf-8")
        prepare_args = ["prepare", "--module", stage, "--name", name, "--content",
                        stage / "content.tex", "--jd", jd, "--sources", sources]
        for photo in photos:
            prepare_args.extend(("--asset", photo))
        run = Path(_invoke(runner, *prepare_args)["run"])
        package = Path(_invoke(runner, "build", run)["package"])
        page_count = _verify_artifacts(package)
        _invoke(runner, "cleanup", run, "--confirm-usable")
        shutil.rmtree(run)

        destination = _publish_bundle(package, outputs, name)

    revision = _bind_published(db, opportunity_id, destination, expected, has_png=True)
    return ResumeBuildResult(
        bundle_dir=destination,
        pdf_path=destination / "resume.pdf",
        png_path=destination / "resume.png",
        content_tex_path=destination / "LaTeX/content.tex",
        version_name=destination.name,
        page_count=page_count,
        assets_used=tuple(photo.name for photo in photos),
        cleaned_run_dir=not run.exists(),
        material_revision=revision,
    )


def _publish_bundle(package: Path, outputs: Path, name: str) -> Path:
    versions = [
        int(match[1]) for entry in outputs.iterdir()
        if (match := re.fullmatch(rf"{re.escape(name)}_v(\d{{3,}})", entry.name))
    ]
    for version in count(max(versions, default=0) + 1):
        destination = outputs / f"{name}_v{version:03d}"
        reservation = outputs / f".{destination.name}.publishing"
        try:
            reservation.mkdir(mode=0o700)
        except FileExistsError:
            continue
        try:
            if os.path.lexists(destination):
                continue
            package.rename(destination)
            return destination
        finally:
            reservation.rmdir()


PDF_IMPORT_LIMIT = 10 * 1024 * 1024


def _read_pdf(path):
    with open_attachment(path, reject_links=True) as (resolved, handle, size):
        if resolved.suffix.lower() != ".pdf" or not 0 < size <= PDF_IMPORT_LIMIT:
            raise ValueError("请选择非空 PDF 文件，大小上限 10 MiB")
        data = handle.read(PDF_IMPORT_LIMIT + 1)
    if len(data) > PDF_IMPORT_LIMIT:
        raise ValueError("PDF 大小超过 10 MiB")
    return data


def _pdf_reader(data):
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError("缺少 pypdf，请安装项目依赖后再导入 PDF") from None
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if not reader.is_encrypted:
            return reader, len(reader.pages)
    except Exception:
        raise ValueError("PDF 损坏或格式无效") from None
    raise ValueError("PDF 已加密，请导出无密码版本")


def import_resume_pdf(
    company: str, role: str, pdf_source_path: Union[str, Path], *, opportunity_id: str = "",
    repo_root: Path = Path(__file__).resolve().parents[2], resume_dir: Optional[Path] = None,
    output_dir: Optional[Path] = None, build_date: Optional[date] = None, db=None, max_pages: int = 1,
) -> ResumeBuildResult:
    """Validate and publish the same bounded byte stream, without compiling or rendering."""
    expected = _capture_material(db, opportunity_id)
    _, outputs, name = _output_location(
        company, role, opportunity_id, repo_root, resume_dir, output_dir, build_date,
    )
    data = _read_pdf(pdf_source_path)
    _, pages = _pdf_reader(data)
    if not 1 <= pages <= max_pages:
        raise ValueError(f"PDF 页数须在 1 至 {max_pages} 页之间")
    outputs.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".resume-import-", dir=outputs) as temporary:
        package = Path(temporary) / "bundle"
        package.mkdir(mode=0o700)
        (package / "resume.pdf").write_bytes(data)
        destination = _publish_bundle(package, outputs, name)
    revision = _bind_published(db, opportunity_id, destination, expected, has_png=False)
    return ResumeBuildResult(destination, destination / "resume.pdf", None, None,
                             destination.name, pages, (), True, revision)


def check_ats_text_extractable(pdf_path: Union[str, Path]) -> dict:
    try:
        reader, _ = _pdf_reader(_read_pdf(pdf_path))
        status = "ok" if any((page.extract_text() or "").strip() for page in reader.pages) else "image_only"
    except Exception:
        status = "unavailable"
    return {"status": status}


def _capture_material(db, opportunity_id):
    if db is None or not opportunity_id:
        return None
    if not db.get_opportunity(opportunity_id):
        raise ValueError("岗位不存在")
    return db.get_material(opportunity_id) or {}


def _bind_published(db, opportunity_id, destination, expected, *, has_png):
    if expected is None:
        return ""
    return publish_and_bind_material_resume(
        db, opportunity_id, destination / "resume.pdf",
        png_path=destination / "resume.png" if has_png else "",
        expected_updated_at=expected.get("updated_at", ""), expected_material=expected,
    )


def _resume_digest(path):
    with open_attachment(path) as (_, handle, _):
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()


def material_revision(material: dict) -> str:
    path = material.get("resume_pdf_path")
    return _material_revision(material, _resume_digest(path) if path else "")


def _material_revision(row, pdf_sha256):
    fields = (
        "opportunity_id", "channel_type", "resume_pdf_path", "resume_png_path",
        "email_to", "email_subject", "email_body", "attachment_name", "extra_attachments_json",
        "greeting_text", "portal_url", "portal_schema_json", "portal_answers_json",
    )
    content = [
        safe_json_loads(row.get(field)) if field.endswith("_json") else row.get(field, "")
        for field in fields
    ]
    return hashlib.sha256(json.dumps([pdf_sha256, content], sort_keys=True).encode()).hexdigest()


def publish_and_bind_material_resume(
    db, opportunity_id, pdf_path, *, png_path="", expected_updated_at=None, expected_material=None,
):
    """Bind a published bundle using the revision timestamp captured before preparing it."""
    pdf = resolve_repo_path(pdf_path)
    if pdf.suffix.lower() != ".pdf":
        raise ValueError("简历必须是 PDF 文件")
    digest = _resume_digest(pdf)
    png = str(resolve_repo_path(png_path)) if png_path else ""
    with db.write_transaction() as con:
        raw = con.execute("SELECT * FROM materials WHERE opportunity_id=?", (opportunity_id,)).fetchone()
        row = dict(raw) if raw else {}
        if expected_updated_at is not None and row.get("updated_at", "") != expected_updated_at:
            raise ValueError("材料已更新，请重新核对后再绑定简历")
        # Legacy writers have second-resolution timestamps. Compare captured content as well.
        if expected_material is not None and (db.get_material(opportunity_id) or {}) != expected_material:
            raise ValueError("材料已更新，请重新核对后再绑定简历")
        if (row.get("resume_pdf_path"), row.get("resume_png_path")) == (str(pdf), png):
            return _material_revision(row, digest)
        if any(db.get_meta(f"{key}:{opportunity_id}") for key in (
            "delivery.inflight", "boss.delivery_unknown",
        )):
            raise ValueError("投递待核对，请先处理投递锁")
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        if not row:
            opportunity = db.get_opportunity(opportunity_id)
            if not opportunity:
                raise ValueError("岗位不存在")
            eligibility = delivery_eligibility(opportunity, db.get_sources_for_opportunity(opportunity_id))
            channel = eligibility["suggested_channel"]
            if not eligibility["automated"]:
                raise ValueError(eligibility["reason"])
            con.execute(
                "INSERT INTO materials (opportunity_id, channel_type, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (opportunity_id, channel, stamp, stamp),
            )
        con.execute("""
            UPDATE materials SET resume_pdf_path=?, resume_png_path=?, resume_bundle_dir=?,
                review_status='draft', updated_at=? WHERE opportunity_id=?
        """, (str(pdf), png, str(pdf.parent), stamp, opportunity_id))
        updated = con.execute("SELECT * FROM materials WHERE opportunity_id=?", (opportunity_id,)).fetchone()
        return _material_revision(dict(updated), digest)


def create_named_pdf_copy(src_pdf: Path, attachment_name: str, tmp_dir: Path) -> Path:
    """Copy a résumé under the requested attachment name in tmp_dir."""
    pdf_path = resolve_repo_path(src_pdf)
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", attachment_name).strip(" .")
    if not filename:
        raise ValueError("Attachment name is empty")
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    destination = resolve_repo_path(tmp_dir) / filename
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.resolve() != pdf_path.resolve() or destination.is_symlink():
        # Exclusive creation protects an existing file, including symlinks.
        with open_attachment(pdf_path) as (resolved, source, _):
            if resolved.suffix.lower() != ".pdf":
                raise ValueError("简历必须是 PDF 文件")
            with destination.open("xb") as target:
                try:
                    if os.name == "posix":
                        os.fchmod(target.fileno(), 0o600)
                    shutil.copyfileobj(source, target)
                except BaseException:
                    destination.unlink()
                    raise
    return destination
