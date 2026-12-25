from datetime import date
import os

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from jobflow.db import JobFlowDB
from jobflow.demo import seed_demo_db
from jobflow.m3 import resume_bridge
from jobflow.sensitive import redact_sensitive, sensitive_profile_health


def write_pdf(path, pages=1, *, encrypted=False, text=False):
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(width=595, height=842)
        if text:
            font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                     NameObject("/Subtype"): NameObject("/Type1"),
                                     NameObject("/BaseFont"): NameObject("/Helvetica")})
            page[NameObject("/Resources")] = DictionaryObject({
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
            })
            content = DecodedStreamObject()
            content.set_data(b"BT /F1 12 Tf 20 20 Td (Synthetic resume) Tj ET")
            page.replace_contents(content)
    if encrypted:
        writer.encrypt("fixture-only")
    writer.write(path)
    return path


def test_byo_pdf_needs_no_external_tools_and_preserves_versions(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "")
    source = write_pdf(tmp_path.resolve() / "pdf.pdf", text=True)
    options = {"resume_dir": tmp_path, "build_date": date(2026, 12, 17), "opportunity_id": "abcdef-one"}
    first = resume_bridge.import_resume_pdf("样例", "分析", source, **options)
    original = first.pdf_path.read_bytes()
    write_pdf(source)
    second = resume_bridge.import_resume_pdf("样例", "分析", source, **options)
    assert first.version_name == "2026-12-17_样例_分析_abcdef_v001"
    assert second.version_name.endswith("_v002")
    assert first.pdf_path.read_bytes() == original
    assert second.pdf_path.read_bytes() == source.read_bytes()
    assert first.png_path is first.content_tex_path is None
    assert resume_bridge.check_ats_text_extractable(first.pdf_path) == {"status": "ok"}
    assert resume_bridge.check_ats_text_extractable(second.pdf_path) == {"status": "image_only"}
    assert resume_bridge.check_ats_text_extractable(tmp_path / "absent.pdf") == {"status": "unavailable"}


@pytest.mark.parametrize("fixture", ["empty", "corrupt", "zero_pages", "two_pages", "encrypted", "oversize", "symlink", "linked_parent"])
def test_invalid_pdf_never_publishes(tmp_path, fixture):
    tmp_path = tmp_path.resolve()
    path = tmp_path / "in.pdf"
    if fixture == "empty":
        path.touch()
    elif fixture == "corrupt":
        path.write_bytes(b"%PDF-1.4\n/Type /Page\n%%EOF\n")
    elif fixture == "oversize":
        with path.open("wb") as handle:
            handle.truncate(resume_bridge.PDF_IMPORT_LIMIT + 1)
    elif fixture == "symlink":
        path.symlink_to(write_pdf(tmp_path / "real.pdf"))
    elif fixture == "linked_parent":
        real = tmp_path / "real"
        real.mkdir()
        write_pdf(real / path.name)
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        path = link / path.name
    else:
        write_pdf(path, {"zero_pages": 0, "two_pages": 2}.get(fixture, 1),
                  encrypted=fixture == "encrypted")
    with pytest.raises(ValueError):
        resume_bridge.import_resume_pdf("示例", "设计", path, resume_dir=tmp_path)
    assert not (tmp_path / "outputs").exists()


def test_bind_cross_midnight_preserves_shared_resume_and_approval(tmp_path):
    tmp_path = tmp_path.resolve()
    source = write_pdf(tmp_path / "in.pdf")
    seed_demo_db(tmp_path / "fixture.db")
    with JobFlowDB(tmp_path / "fixture.db") as db:
        root = {"repo_root": tmp_path, "db": db}
        first = resume_bridge.import_resume_pdf(
            "示例", "设计", source, opportunity_id="demo-08", build_date=date(2026, 12, 16), **root,
        )
        db.upsert_material("demo-09", {"resume_pdf_path": str(first.pdf_path)})
        db.record_application("demo-09", applied_channel="boss", resume_snapshot_path=str(first.pdf_path))
        db.set_material_review_status("demo-08", "approved")
        before = db.get_material("demo-08")
        second = resume_bridge.import_resume_pdf(
            "示例", "设计", source, opportunity_id="demo-08", build_date=date(2026, 12, 17), **root,
        )
        updated = db.get_material("demo-08")
        assert updated["review_status"] == "draft"
        assert updated["resume_pdf_path"] == str(second.pdf_path)
        assert updated["resume_png_path"] == ""
        assert db.get_material("demo-09")["resume_pdf_path"] == str(first.pdf_path)
        assert first.pdf_path.is_file()
        assert any(row["resume_snapshot_path"] == str(first.pdf_path) for row in db.list_applications())
        assert second.material_revision == resume_bridge.material_revision(updated)
        assert first.material_revision != second.material_revision
        with pytest.raises(ValueError, match="材料已更新"):
            resume_bridge.publish_and_bind_material_resume(
                db, "demo-08", first.pdf_path, expected_updated_at=before["updated_at"],
            )
        assert db.get_material("demo-08") == updated


def test_sensitive_health_and_nested_redaction(tmp_path):
    path = tmp_path / "fixture.yaml"
    path.write_text(
        "identity: {full_name: fixture-name}\n"
        "secret-key-fixture: {nested: [secret-value-fixture, 51927, 'XY']}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    health = sensitive_profile_health(path)
    assert health["fields_count"] == 4
    assert health["filled_template_keys"] == ["identity.full_name"]
    assert health["template_key_status"]["identity.id_number"] is False
    assert "fixture" not in repr(health)
    assert all(type(value) is bool for value in health["template_key_status"].values())
    assert redact_sensitive({"key": ["51927 XY", 51927, "secret-value-fixture"]}, path) == {
        "key": ["[redacted] [redacted]", "[redacted]", "[redacted]"],
    }


def test_concurrent_import_with_same_short_oid_publishes_two_bundles(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    document = write_pdf(tmp_path.resolve() / "in.pdf")
    with ThreadPoolExecutor(max_workers=2) as pool:
        versions = list(pool.map(
            lambda oid: resume_bridge.import_resume_pdf("示例", "设计", document, opportunity_id=oid,
                                                       resume_dir=tmp_path).pdf_path,
            ("abcdef-one", "abcdef-two"),
        ))
    assert len(set(versions)) == 2
    assert all(path.read_bytes() == document.read_bytes() for path in versions)


@pytest.mark.skipif(os.name != "posix", reason="POSIX dir_fd semantics")
def test_attachment_reader_accepts_repo_path_where_os_open_is_wrapper(tmp_path, monkeypatch):
    import posix
    from jobflow.m3 import materials

    if getattr(posix, "open", None) not in os.supports_dir_fd:
        pytest.skip("platform lacks dir_fd support")
    monkeypatch.setattr(os, "open", lambda *args, **kwargs: posix.open(*args, **kwargs))
    assert os.open not in os.supports_dir_fd
    source = write_pdf(tmp_path.resolve() / "resume.pdf")
    with materials.open_attachment(source, reject_links=True) as (resolved, handle, size):
        assert resolved == source.resolve()
        assert size == source.stat().st_size
        assert handle.read(5) == b"%PDF-"
