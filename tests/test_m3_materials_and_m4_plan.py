from types import SimpleNamespace

import pytest

from jobflow import cli
from jobflow.db import JobFlowDB
from jobflow.demo import seed_demo_db
from jobflow.m0 import M0Config
from jobflow.m3.materials import (
    delivery_eligibility,
    load_m1_rich_profile,
    normalize_attachment_manifest,
    validate_material_ready,
)


@pytest.mark.parametrize("method", ["wechat", "dm", "referral_code"])
def test_xhs_manual_intake_blocks_legacy_approved_email(tmp_path, method, monkeypatch):
    seed_demo_db(tmp_path / "fixture.db")
    with JobFlowDB(tmp_path / "fixture.db") as db:
        oid = "demo-08"
        with db.write_transaction() as con:
            con.execute("UPDATE sources SET apply_method=?, apply_target=? WHERE opportunity_id=?",
                        (method, "fixture-code", oid))
        material = db.get_material(oid)
        assert material["review_status"] == "approved"
        assert delivery_eligibility({}, db.get_sources_for_opportunity(oid), material)["manual_only"]
        assert any("人工处理" in issue for issue in validate_material_ready(db, material, demo_mode=True))

        def unexpected_prepare(*args, **kwargs):
            pytest.fail("manual-only lead reached mail preparation")

        monkeypatch.setattr(cli, "_prepare_email", unexpected_prepare)
        result = cli._apply_email(
            SimpleNamespace(ids=[oid], mode="auto_send", confirm=True, provider="gmail"), db, M0Config(),
        )
        assert result["status"] == "preflight_failed"
        assert any("人工处理" in issue for issue in result["results"][0]["errors"])


def test_independent_email_and_external_ats_sources():
    manual = {"channel": "xhs", "apply_method": "dm", "source_url": "https://xiaohongshu.com/post/1"}
    email = {"channel": "manual", "intake_method": "email", "apply_target": "jobs@example.org"}
    portal = {"channel": "shixiseng", "source_url": "https://www.shixiseng.com/intern/1"}
    assert delivery_eligibility({}, [portal])["manual_only"]
    assert delivery_eligibility({}, [manual, email])["suggested_channel"] == "email"
    assert delivery_eligibility({}, [manual, email], {"channel_type": "email", "email_to": "wrong@example.org"})[
        "manual_only"
    ]
    assert delivery_eligibility({}, [{**portal, "apply_target": "https://jobs.example.org/apply/2"}])[
        "suggested_channel"
    ] == "portal"


def test_m1_only_exposes_explicit_portfolio_links(tmp_path):
    root = tmp_path / "m1"
    root.mkdir()
    (root / "selected.pdf").touch()
    (root / "transcript.pdf").touch()
    (tmp_path / "outside.pdf").touch()
    (root / "link.pdf").symlink_to(tmp_path / "outside.pdf")
    index = root / "index.md"
    index.write_text("## 作品集\n- [样例](selected.pdf)\n- [越界](link.pdf)\n", encoding="utf-8")
    result = load_m1_rich_profile(index, root)
    assert result["portfolio"] == [{"name": "样例", "path": str((root / "selected.pdf").resolve())}]


def test_attachment_manifest_honors_display_names_without_projecting_secrets(tmp_path):
    resume = tmp_path / "resume.pdf"
    extra = tmp_path / "disk-name.pdf"
    resume.write_bytes(b"resume")
    extra.write_bytes(b"extra")
    material = {
        "resume_pdf_path": str(resume), "attachment_name": "投递稿",
        "extra_attachments": [
            {"path": str(extra), "kind": "file", "name": "投递稿.pdf",
             "required_by_jd": True, "share_code": "secret-fixture"},
            {"kind": "link", "url": "https://example.org/?password=secret-fixture"},
        ],
    }
    with pytest.warns(UserWarning, match="编码后"):
        manifest = normalize_attachment_manifest(material, provider_limit_bytes=10)
    assert manifest == [
        {"path": str(resume.resolve()), "display_name": "投递稿.pdf", "size_bytes": 6, "required_by_jd": False},
        {"path": str(extra.resolve()), "display_name": "投递稿 (2).pdf", "size_bytes": 5, "required_by_jd": True},
    ]
