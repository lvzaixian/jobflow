from __future__ import annotations

from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from threading import Thread

import pytest

from jobflow.db import JobFlowDB
from jobflow.dedup import upsert_source_and_opportunity
from jobflow.m0 import M0Config
from jobflow.m3.materials import infer_channel_type, list_queued_for_m3, load_m1_profile_fields
from jobflow.m3.portal_inspect import inspect_portal_for_opportunity
from jobflow.models import RawSourceRecord
from jobflow.web.server import create_server


def seed(db, channel, method, company, **fields):
    fields.setdefault("source_url", "https://example.org/job")
    fields.setdefault("clean_full_jd", "负责项目产品需求与调研")
    return upsert_source_and_opportunity(db, RawSourceRecord(
        channel=channel, apply_method=method, source_external_id=company,
        company_name=company, job_title="产品实习生", city="上海",
        **fields,
    ))[0]


@contextmanager
def running_server(path, allowed=None, *, demo_mode=True, **options):
    with create_server(path, port=0, demo_mode=demo_mode, allowed_resume_dir=allowed, **options) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def board(tmp_path):
    path = tmp_path / "jobs.db"
    allowed = tmp_path / "outputs"
    allowed.mkdir()
    with JobFlowDB(path) as db:
        email = seed(db, "xhs", "email", "测试科技", apply_target="jobs@example.com")
        boss = seed(db, "boss", "boss_chat", "样例科技")
        run = db.start_crawl_run("xhs")
        db.finish_crawl_run(run, status="success", fetched_count=1)
        db.set_status(email, "queued")
        db.upsert_material(email, {"channel_type": "email", "email_to": "jobs@example.com",
                                   "resume_pdf_path": "demo://resume.pdf"})
        with db.write_transaction() as con:
            con.execute("UPDATE opportunities SET matched_track='product' WHERE opportunity_id=?", (email,))
    with running_server(path, allowed) as port:
        yield port, path, allowed, email, boss


def request(port, method, path, body=None, headers=None):
    headers = dict(headers or {})
    if body is not None:
        headers.setdefault("Content-Type", "application/json")
        body = json.dumps(body).encode("utf-8")
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        payload = response.read()
        if response.getheader("Content-Type", "").startswith("application/json"):
            payload = json.loads(payload)
        return response.status, dict(response.getheaders()), payload
    finally:
        connection.close()


def test_direct_access_and_summary(board):
    port, path, _, _, _ = board
    status, headers, html = request(port, "GET", "/")
    assert status == 200
    assert {"Location", "Set-Cookie"}.isdisjoint(headers)
    assert headers["Content-Security-Policy"] == (
        "default-src 'self'; style-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'self'; form-action 'none'"
    )
    assert "JobFlow 求职工作台".encode() in html
    for asset in ("styles.css", "preview.js", "app.js"):
        assert request(port, "GET", f"/{asset}")[0] == 200
    status, headers, icon = request(port, "GET", "/favicon.ico")
    assert status == 204 and icon == b""
    assert "Content-Length" not in headers
    status, _, summary = request(port, "GET", "/api/summary")
    assert status == 200
    assert summary["m0_changed"] is True
    assert summary["counts"]["candidate"] == summary["counts"]["queued"] == 1
    assert summary["counts"]["materials_draft"] == 1
    assert summary["counts"]["materials_approved"] == summary["counts"]["applied"] == 0
    assert summary["latest_runs_by_channel"]["xhs"]["fetched_count"] == 1
    assert summary["workflow"]["m3_trigger"] == "manual_select"
    assert not summary["auto_pipeline_hint"]["show"]
    steps = summary["pipeline_steps"]
    assert [step["id"] for step in steps] == ["profile", "intent", "jobs", "prepare", "deliver"]
    assert [step["number"] for step in steps] == [1, 2, 3, 4, 5]
    assert [step["count"] for step in steps] == [3, 0, 1, 1, 0]
    assert steps[0]["ready"] and steps[0]["has_resume"]
    assert steps[1]["exists"] and steps[1]["alert"]
    assert steps[2]["candidate_count"] == steps[2]["queued_count"] == 1
    assert steps[3]["draft_count"] == 1 and steps[4]["ready_count"] == 0
    health = {row["platform"]: row for row in summary["platform_health"]}
    assert set(health) == {"official", "boss", "xhs", "shixiseng"}
    assert health["xhs"]["latest_run"]["status"] == "success"
    with JobFlowDB(path) as db:
        db.set_meta("last_full_m0_hash", M0Config().m0_search_hash())
    assert not request(port, "GET", "/api/summary")[2]["m0_changed"]
    with pytest.raises(ValueError, match="127.0.0.1"):
        create_server(path, host="0.0.0.0")


@pytest.fixture
def profile_paths(tmp_path):
    return dict(profile_path=tmp_path / "profile.md", m1_dir=tmp_path / "m1",
                resume_content_path=tmp_path / "content.tex", resume_photo_path=tmp_path / "photo.jpg")


def test_demo_profile_and_intent_are_isolated(tmp_path, profile_paths, monkeypatch):
    from jobflow.web import server

    pdf = tmp_path / "resume.pdf"
    png = tmp_path / "resume.png"
    pdf.write_bytes(b"%PDF-example")
    png.write_bytes(b"\x89PNG\r\n\x1a\nexample")
    protected = set(profile_paths.values()) | {tmp_path / "intent.yaml", pdf, png}
    private_roots = (server.PROFILE_PATH.parent, server.RESUME_CONTENT_PATH.parent)

    def check_access(method):
        def checked(path, *args, **kwargs):
            assert path not in protected and not any(path.is_relative_to(root) for root in private_roots)
            return method(path, *args, **kwargs)
        return checked

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", check_access(Path.stat))
        patch.setattr(Path, "read_text", check_access(Path.read_text))
        patch.setattr(server, "resolve_master_resume_assets", lambda *args: pytest.fail("Demo resolved local assets"))
        with running_server(tmp_path / "demo.db", profile_paths=profile_paths,
                            m0_path=tmp_path / "intent.yaml") as port:
            status, _, profile = request(port, "GET", "/api/profile")
            assert status == 200
            status, _, intent = request(port, "GET", "/api/intent")
            assert status == 200
            assert request(port, "GET", "/api/profile/master-resume.pdf")[0] == 404
            assert request(port, "GET", "/api/profile/master-resume.png")[0] == 404
    assert profile["demo_mode"] is profile["ready"] is True
    assert profile["headline"]["name"] == "林小岚"
    master = profile["master_resume"]
    assert master["ready"] and master["source_kind"] == "tex" and master["source_label"] == "示例底稿"
    assert master["header"]["name"] == "林小岚" and master["sections"]
    assert master["pdf_url"] == master["png_url"] == master["pdf_label"] == ""
    assert master["has_pdf"] is False
    assert profile["headline"]["school"] == "浮岛理工学院"
    assert len(profile["projects"]) == 3 and profile["external_links"]
    assert intent["demo_mode"] is intent["exists"] is True
    assert intent["changed_since_search"] is False
    assert intent["location"]["cities"] == ["上海", "杭州"]
    assert "每周到岗 4 天" in intent["focus"]["hard_eligibility"]
    assert intent["automation"]["m3_trigger_label"] == "先挑想投，再按需准备材料"


def test_empty_local_profile_and_missing_intent(tmp_path, profile_paths):
    profile_paths["profile_path"].write_text("\ufeff \n", encoding="utf-8")
    profile_paths["resume_content_path"].touch()
    profile_paths["resume_photo_path"].touch()
    profile_paths["m1_dir"].mkdir()
    (profile_paths["m1_dir"] / "inventory.md").write_text(
        "# 索引\n## 更新记录\n- 创建索引\n", encoding="utf-8",
    )
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths,
                        m0_path=tmp_path / "missing.yaml") as port:
        status, _, profile = request(port, "GET", "/api/profile")
        assert status == 200
        assert profile["demo_mode"] is profile["ready"] is profile["graph"]["ready"] is False
        assert profile["projects"] == profile["profile_sections"] == []
        assert all(not asset["ready"] for asset in profile["assets"])
        _, _, summary = request(port, "GET", "/api/summary")
        assert summary["pipeline_steps"][0]["ready"] is False
        assert summary["pipeline_steps"][1]["exists"] is summary["pipeline_steps"][1]["alert"] is False
        status, _, intent = request(port, "GET", "/api/intent")
        assert status == 200
        assert intent["exists"] is intent["changed_since_search"] is False


def test_local_profile_overview(tmp_path, profile_paths):
    profile_paths["profile_path"].write_text(
        "# 求职画像\n\n喜欢用 **数据** 验证[产品想法](https://example.org/ideas)。也喜欢写作。\n"
        "## 基础资料\n| 字段 | 内容 |\n| --- | --- |\n| 姓名 | 测试同学 |\n| 学校 | 样例大学 |\n"
        "- **专业**：统计学\n- 毕业时间：2027 年\n- 作品集：[主页](https://example.org/portfolio)\n"
        "## 能力\n- 熟悉 `SQL`\n| 语言 | 中文、英文 |\n",
        encoding="utf-8-sig",
    )
    profile_paths["m1_dir"].mkdir()
    (profile_paths["m1_dir"] / "inventory.md").write_text(
        "# 经历索引\n## 索引说明\n- 按主题整理。\n"
        "## 核心项目\n### 1. **数据看板项目**\n用样例数据验证周度指标。\n"
        "- 核对统计口径\n- 编写查询模板\n- [代码库](https://github.com/example/dashboard)\n"
        "- https://github.com/example/dashboard\n- 文档：https://docs.example.org/metrics.pdf\n"
        "- 本地目录：`~/Workspace/demo dashboard`\n"
        "### 2. 图书检索项目\n- 验证检索结果。\n- [共用文档](https://docs.example.org/metrics.pdf)\n"
        "## 校园志愿活动\n协助虚构的图书交换活动。\n"
        "- 核对活动排班\n- 目录：/Users/example/swap，备份：Workspace/swap\n",
        encoding="utf-8",
    )
    profile_paths["resume_content_path"].write_text("样例简历底稿", encoding="utf-8")
    profile_paths["resume_photo_path"].write_bytes(b"sample photo")

    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths,
                        m0_path=tmp_path / "missing.yaml") as port:
        status, _, profile = request(port, "GET", "/api/profile")
        assert status == 200
        assert set(profile) == {"demo_mode", "ready", "headline", "assets", "graph",
                                "profile_sections", "projects", "external_links", "master_resume"}
        assert profile["ready"] and not profile["demo_mode"]
        assert profile["headline"] == {
            "name": "测试同学", "school": "样例大学", "major": "统计学", "graduation": "2027 年",
            "portfolio_url": "https://example.org/portfolio", "summary": "喜欢用 数据 验证产品想法。",
        }
        assert profile["profile_sections"] == [{"title": "能力", "items": ["熟悉 SQL", "语言：中文、英文"]}]
        first, second, third = profile["projects"]
        assert [project["id"] for project in (first, second, third)] == ["proj-1", "proj-2", "proj-3"]
        assert first["title"] == "数据看板项目"
        assert first["category"] == "项目作品" and third["category"] == "校园与实践"
        assert first["summary"] == "用样例数据验证周度指标。"
        assert first["highlights"][:2] == ["核对统计口径", "编写查询模板"]
        assert [link["kind"] for link in first["links"]] == ["repo", "doc", "local"]
        assert [link["target"] for link in third["links"]] == ["/Users/example/swap", "Workspace/swap"]
        external = {link["target"]: link for link in profile["external_links"]}
        assert len(external) == len(profile["external_links"]) == 7
        assert external["https://github.com/example/dashboard"] == {
            "label": "代码库", "target": "https://github.com/example/dashboard",
            "kind": "repo", "from_project": "数据看板项目",
        }
        assert external["https://example.org/portfolio"]["kind"] == "web"
        assert [asset["id"] for asset in profile["assets"]] == [
            "profile_md", "m1_index", "resume_tex", "resume_photo",
        ]
        assert all(asset["ready"] and asset["updated_at"] for asset in profile["assets"])
        assert [branch["count"] for branch in profile["graph"]["branches"]] == [1, 3, 7, 0]
        _, _, summary = request(port, "GET", "/api/summary")
        assert summary["pipeline_steps"][0] == {
            "id": "profile", "number": 1, "title": "个人资料", "ready": True,
            "count": 3, "has_resume": True, "subtitle": "已建档 · 3 项经历",
        }


def test_master_resume_tex_preview_and_confined_pdf(tmp_path, profile_paths):
    tex = profile_paths["resume_content_path"]
    tex.write_text(r"""
% 这是排版注释
\ResumeHeader{示例姓名}{学校：样例大学\\
邮箱：\href{mailto:sample@example.org}{示例邮箱}%
\ResumeIntent{\textit{数据研究}}{上海}{每周 4 天}}{\ResumePhoto{photo.jpg}}
\section*{教育经历}
\ResumeEntry{样例大学}{\textbf{统计学}}{2023 -- 2027}
\begin{itemize}
\item 提升 20\% \& 验证\textbf{数据}，阅读\href{https://example.org/report}{项目\textit{报告}}。
\end{itemize}
\section{技能}
\item Python 与 SQL
""", encoding="utf-8")
    profile_paths["resume_photo_path"].write_bytes(b"sample photo")
    master = tmp_path / "master.pdf"
    local_master = tmp_path / "master-resume.pdf"
    master.write_bytes(b"%PDF-example")
    endpoint = "/api/profile/master-resume.pdf"
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths,
                        m0_path=tmp_path / "missing.yaml") as port:
        profile = request(port, "GET", "/api/profile")[2]
        resume = profile["master_resume"]
        assert resume["ready"] and resume["source_kind"] == "tex" and resume["has_photo"]
        assert resume["source_label"] == "resume/content.tex" and resume["updated_at"]
        assert resume["header"] == {"name": "示例姓名", "meta": ["学校：样例大学", "邮箱：示例邮箱"]}
        assert resume["intent"] == "数据研究 · 上海 · 每周 4 天"
        assert resume["sections"] == [
            {"title": "教育经历", "entries": [{"title": "样例大学", "subtitle": "统计学",
                "period": "2023 -- 2027", "bullets": ["提升 20% & 验证数据，阅读项目报告。"]}]},
            {"title": "技能", "entries": [{"title": "", "subtitle": "", "period": "",
                "bullets": ["Python 与 SQL"]}]},
        ]
        assert resume["pdf_url"] == endpoint
        assert "排版注释" not in resume["raw_excerpt"] and len(resume["raw_excerpt"]) <= 12000
        assert profile["graph"]["branches"][-1]["count"] == 2
        response = request(port, "GET", endpoint)
        assert response[0] == 200 and response[1]["Content-Type"] == "application/pdf"
        assert response[2] == b"%PDF-example"

        master.rename(local_master)
        master.symlink_to(local_master)
        tex.unlink()
        resume = request(port, "GET", "/api/profile")[2]["master_resume"]
        assert resume["source_kind"] == "pdf" and resume["source_label"] == local_master.name
        assert request(port, "GET", endpoint)[0] == 200
        local_master.unlink()
        local_master.write_bytes(b"wrong file format")
        assert request(port, "GET", endpoint)[0] == 404
        assert not request(port, "GET", "/api/profile")[2]["master_resume"]["ready"]


@pytest.fixture
def master_resume_board(tmp_path, profile_paths):
    resume_dir = tmp_path / "resume"
    resume_dir.mkdir()
    local_dir = tmp_path / ".local"
    local_dir.mkdir()
    profile_paths.update(profile_path=local_dir / "profile.md",
                         resume_content_path=resume_dir / "content.tex",
                         resume_photo_path=resume_dir / "photo.jpg")
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths,
                        m0_path=tmp_path / "missing.yaml") as port:
        yield port, resume_dir, local_dir


def test_master_resume_internal_symlinks_and_target_changes(master_resume_board):
    port, resume_dir, _ = master_resume_board
    output = resume_dir / "outputs" / "v001"
    output.mkdir(parents=True)
    pdf_bytes = b"%PDF-example"
    png_bytes = b"\x89PNG\r\n\x1a\nexample"
    (output / "resume.pdf").write_bytes(pdf_bytes)
    (output / "resume.png").write_bytes(png_bytes)
    current = resume_dir / ".current"
    current.symlink_to("outputs/v001", target_is_directory=True)
    (resume_dir / "resume.pdf").symlink_to(".current/resume.pdf")
    preview = resume_dir / "resume.png"
    preview.symlink_to(".current/resume.png")

    master = request(port, "GET", "/api/profile")[2]["master_resume"]
    assert master["has_pdf"] and master["pdf_label"] == "resume.pdf"
    assert master["pdf_url"] == "/api/profile/master-resume.pdf"
    assert master["png_url"] == "/api/profile/master-resume.png"
    status, headers, body = request(port, "GET", master["pdf_url"])
    assert status == 200 and body == pdf_bytes
    assert headers["Content-Type"] == "application/pdf" and headers["Content-Disposition"] == "inline"
    status, headers, body = request(port, "GET", master["png_url"])
    assert status == 200 and body == png_bytes and headers["Content-Type"] == "image/png"

    preview.unlink()
    assert request(port, "GET", master["png_url"])[2] == png_bytes
    (output / "resume.png").write_bytes(b"invalid PNG")
    assert request(port, "GET", "/api/profile")[2]["master_resume"]["png_url"] == ""
    assert request(port, "GET", master["png_url"])[0] == 404

    replacement = output.with_name("v002")
    replacement.mkdir()
    (replacement / "resume.pdf").write_bytes(b"invalid PDF")
    current.unlink()
    current.symlink_to("outputs/v002", target_is_directory=True)
    assert request(port, "GET", "/api/profile")[2]["master_resume"]["pdf_url"] == ""
    assert request(port, "GET", master["pdf_url"])[0] == 404


def test_master_resume_rejects_escaping_pdf_and_png(master_resume_board, tmp_path):
    port, resume_dir, local_dir = master_resume_board
    outside_pdf = tmp_path / "outside.pdf"
    outside_pdf.write_bytes(b"%PDF-outside")
    outside_png = tmp_path / "outside.png"
    outside_png.write_bytes(b"\x89PNG\r\n\x1a\noutside")
    for path in (resume_dir / "resume.pdf", resume_dir / "custom.pdf", resume_dir / "master.pdf",
                 local_dir / "master-resume.pdf"):
        path.symlink_to(outside_pdf)
    master = request(port, "GET", "/api/profile")[2]["master_resume"]
    assert not master["has_pdf"] and not master["pdf_url"]
    assert request(port, "GET", "/api/profile/master-resume.pdf")[0] == 404

    (resume_dir / "resume.pdf").unlink()
    (resume_dir / "resume.pdf").write_bytes(b"%PDF-inside")
    (resume_dir / "resume.png").symlink_to(outside_png)
    master = request(port, "GET", "/api/profile")[2]["master_resume"]
    assert master["has_pdf"] and not master["png_url"]
    assert request(port, "GET", "/api/profile/master-resume.png")[0] == 404


def test_master_resume_prefers_explicit_then_local_master(tmp_path, profile_paths):
    explicit = tmp_path / "selected.pdf"
    explicit.write_bytes(b"%PDF-selected")
    (tmp_path / "master-resume.pdf").write_bytes(b"%PDF-local")
    (tmp_path / "master.pdf").write_bytes(b"%PDF-resume")
    with running_server(tmp_path / "jobs.db", demo_mode=False,
                        profile_paths={**profile_paths, "master_pdf_path": explicit},
                        m0_path=tmp_path / "missing.yaml") as port:
        master = request(port, "GET", "/api/profile")[2]["master_resume"]
        assert master["pdf_label"] == "selected.pdf"
        assert request(port, "GET", master["pdf_url"])[2] == b"%PDF-selected"
        explicit.unlink()
        master = request(port, "GET", "/api/profile")[2]["master_resume"]
        assert master["pdf_label"] == "master-resume.pdf"
        assert request(port, "GET", master["pdf_url"])[2] == b"%PDF-local"


@pytest.mark.parametrize("drop_in_local", [False, True])
def test_master_resume_discovers_latest_valid_drop(master_resume_board, drop_in_local):
    port, resume_dir, local_dir = master_resume_board
    directory = local_dir if drop_in_local else resume_dir
    assert request(port, "GET", "/api/profile")[2]["master_resume"]["pdf_url"] == ""
    for name, data, stamp in (
        ("older.pdf", b"%PDF-older", 100),
        ("custom.pdf", b"%PDF-custom", 200),
        ("invalid.pdf", b"invalid", 300),
        (".hidden.pdf", b"%PDF-hidden", 400),
    ):
        path = directory / name
        path.write_bytes(data)
        os.utime(path, (stamp, stamp))
    master = request(port, "GET", "/api/profile")[2]["master_resume"]
    assert master["ready"] and master["has_pdf"] and master["source_kind"] == "pdf"
    assert master["pdf_label"] == "custom.pdf" and master["png_url"] == ""
    status, headers, body = request(port, "GET", master["pdf_url"])
    assert status == 200 and body == b"%PDF-custom" and headers["Content-Type"] == "application/pdf"


def test_preview_fails_closed_without_no_follow(board, monkeypatch):
    port, path, allowed, oid, _ = board
    pdf = allowed / "resume.pdf"
    pdf.write_bytes(b"%PDF-example")
    with JobFlowDB(path) as db:
        db.upsert_material(oid, {"resume_pdf_path": str(pdf)})
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    assert request(port, "GET", f"/api/files/resume/{oid}/pdf")[0] == 403


def test_blank_intent_and_corrupt_repair_hint(tmp_path, profile_paths):
    path = tmp_path / "intent.yaml"
    template = Path(__file__).resolve().parents[1] / "config" / "m0-intent.example.yaml"
    path.write_bytes(template.read_bytes())
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths, m0_path=path) as port:
        summary = request(port, "GET", "/api/summary")[2]
        step = summary["pipeline_steps"][1]
        assert step["exists"] is step["alert"] is summary["m0_changed"] is False
        assert step["subtitle"] == "等待设定"
        intent = request(port, "GET", "/api/intent")[2]
        assert intent["exists"] is intent["changed_since_search"] is False
        path.write_text("collect: [", encoding="utf-8")
        summary = request(port, "GET", "/api/summary")[2]
        intent = request(port, "GET", "/api/intent")[2]
        assert "修复" in summary["m0_error"] and intent["m0_error"] == summary["m0_error"]
        assert not summary["pipeline_steps"][1]["alert"]


def test_structured_profile_fact_and_project_tables(tmp_path, profile_paths):
    facts = [
        "姓名：<strong>示例同学</strong>", "本科学校：虚构大学", "本科专业：`信息管理`",
        "毕业：2028 年", "主页：[作品集](https://example.org/audit-portfolio)",
        "求职邮箱：hello@example.org", "手机：000-0000", "电话：000-0001", "邮箱：demo@example.org",
        "性别：示例", "电话：000-0002",
    ]
    fact_rows = "".join(
        f"| F{i:03d} | {fact} [B001] | 核对口径 {i} | [B004]：原件内容支持 |\n"
        for i, fact in enumerate(facts, 1)
    )
    skill_rows = "".join(
        f"| F{i:03d} | 能力 {i}：<span>样例</span> [B004]、[B006]、[B008] | 历史口径 | 内部来源 |\n"
        for i in range(12, 31)
    )
    header = "| 编号 | 字段与记录值 | 适用时间／口径 | 来源与性质 |\n| --- | --- | --- | --- |\n"
    profile_paths["profile_path"].write_text(
        "# 资料卡\n整理日期：2026-01-01\n以下从旧资料整理\n证件照只保留入口\n"
        "仅说明来源\n未进行外部核验\n编号：字段与记录值\n"
        "&lt;b&gt;喜欢整理数据&lt;/b&gt;（F001–F063）。\n"
        f"## 基础资料\n{header}{fact_rows}## 能力\n{header}{skill_rows}"
        "### 来源登记\n仅供查阅 https://example.org/hidden-source\n"
        "## 照片入口\n### 历史备份\n`~/Documents/hidden-photo`\n"
        "## 重要缺口与使用边界\n只读记录\n"
        "## 来源登记\n[B001] 不应展示\n"
        "## 已确认求职条件\n只读记录\n",
        encoding="utf-8",
    )
    profile_paths["m1_dir"].mkdir()
    (profile_paths["m1_dir"] / "inventory.md").write_text(
        """# 经历索引
## 分级说明（供你审阅拍板）
### 内部编号
M1 内部索引。
## 主线 1：C 端独立产品与商业化实践
| 深度 | 起止时间 | 资产名称 | 来源位置 | 摘要 |
| --- | --- | --- | --- | --- |
| A 级 | 2026-06 至今 | **E01：绘本工具** | `preview`（历史预览检查点，仅远端）<br/>**线上**：`https://example.org/art`<br/>**本地**：`~/Workspace/fictional art`<br/>[仓库](https://github.com/example/fictional-art) | <strong>整理 &amp; 验证</strong>；<br/>样例流程（F001–F063）(SM-002 审计) [B001] |
| B 级 | 待补 | `样例订阅器` | `E12/E13`、`.worktrees/archive/demo`、`.local/archive/demo`、`GH/example/repo`、`3.89/4.0`、`1/111`、`/opt/bad*path`、`/opt/example/demo`、`fiction/examples` | 核对路线 E12/E13<br/><sup>展示</sup> `.local/reference/demo` |
| C 级（仅索引归档） | - | 已归档样例 | https://example.org/hidden-archive | 旧练习 |
## 主线 2：学术科研与竞赛荣誉
| 项目 | 简介 | 目录 | 年份 | 优先级 |
| --- | --- | --- | --- | --- |
| 模拟研究 | __评估合成数据__<br/>比较结果 | Documents/fictional-study | 2025 年 | 核心 |
## 二、本机 vs GitHub 差集（只读记录，M1 不执行删除）
https://example.org/hidden-diff
## 三、进入 S2 前建议确认的小问题
https://example.org/hidden-question
""",
        encoding="utf-8",
    )
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths,
                        m0_path=tmp_path / "missing.yaml") as port:
        status, _, profile = request(port, "GET", "/api/profile")
        assert status == 200

    assert profile["headline"] == {
        "name": "示例同学", "school": "虚构大学", "major": "信息管理", "graduation": "2028 年",
        "portfolio_url": "https://example.org/audit-portfolio", "summary": "喜欢整理数据。",
    }
    assert profile["profile_sections"] == [
        {"title": "能力", "items": [f"能力 {i}：样例" for i in range(12, 17)]},
    ]
    serialized = json.dumps(profile, ensure_ascii=False)
    for term in ("<br", "**", "__", "`", "F001", "B001", "B004", "E01", "SM-002", "只读记录",
                 "M1", "分级说明", "差集", "小问题", ".worktrees/", ".local/", "E12/E13",
                 "口径", "内部来源", "历史预览检查点", "hidden-", "hello@example.org"):
        assert term not in serialized

    projects = profile["projects"]
    assert [{key: row[key] for key in ("title", "period", "theme", "category", "featured", "summary", "highlights")}
            for row in projects] == [
        dict(title="绘本工具", period="2026-06 至今", theme="C 端独立产品与商业化实践",
             category="产品作品", featured=True, summary="整理 & 验证；样例流程", highlights=[]),
        dict(title="样例订阅器", period="", theme="C 端独立产品与商业化实践",
             category="产品作品", featured=False, summary="核对路线；展示", highlights=[]),
        dict(title="模拟研究", period="2025 年", theme="学术科研与竞赛荣誉",
             category="研究与论文", featured=True, summary="评估合成数据；比较结果", highlights=[]),
    ]
    assert [[link["target"] for link in row["links"]] for row in projects] == [
        ["https://example.org/art", "~/Workspace/fictional art", "https://github.com/example/fictional-art"],
        ["/opt/example/demo", "fiction/examples"],
        ["Documents/fictional-study"],
    ]
    assert {link["target"] for link in profile["external_links"]} == {
        "https://example.org/audit-portfolio", "~/Workspace/fictional art", "https://example.org/art",
        "https://github.com/example/fictional-art", "/opt/example/demo", "fiction/examples", "Documents/fictional-study",
    }


def test_recursive_english_project_tables_skip_private_and_symlinks(tmp_path, profile_paths):
    m1 = profile_paths["m1_dir"]
    nested = m1 / "projects"
    nested.mkdir(parents=True)
    table = ("# Portfolio\n| Project | Summary | Role | Link |\n| --- | --- | --- | --- |\n"
             "| Example | Checked sample data | Analyst | https://github.com/example/report.pdf |\n")
    (nested / "projects.md").write_text(table, encoding="utf-8")
    for dirname in (".hidden", "private"):
        directory = m1 / dirname
        directory.mkdir()
        (directory / "items.md").write_text(table, encoding="utf-8")
    (m1 / "alias.md").symlink_to(nested / "projects.md")
    (m1 / "linked").symlink_to(nested, target_is_directory=True)
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths,
                        m0_path=tmp_path / "missing.yaml") as port:
        profile = request(port, "GET", "/api/profile")[2]
    project, = profile["projects"]
    assert project["title"] == "Example" and project["summary"] == "Checked sample data"
    assert project["highlights"] == ["角色：Analyst"]
    assert project["links"][0]["kind"] == "doc"


@pytest.mark.parametrize(
    ("kind", "label"),
    [("intern", "实习"), ("实习", "实习"), ("fulltime", "全职"), ("parttime", "兼职"), ("social", "社招")],
)
def test_intent_employment_type_alias(tmp_path, profile_paths, kind, label):
    path = tmp_path / "intent.yaml"
    path.write_text(f"version: 2\ncollect:\n  employment_types: [{kind}]\n", encoding="utf-8")
    with running_server(tmp_path / "jobs.db", demo_mode=False, profile_paths=profile_paths, m0_path=path) as port:
        status, _, intent = request(port, "GET", "/api/intent")
    assert status == 200
    assert intent["location"]["employment_types"] == [label]


@pytest.mark.parametrize("automatic", [False, True])
def test_local_intent_overview(tmp_path, profile_paths, automatic):
    path = tmp_path / "intent.yaml"
    path.write_text(
        """version: 2
intent_name: 样例意向
collect:
  cities: [上海, 杭州]
  remote_ok: true
  employment_types: [internship, full_time, campus, part_time]
  channels:
    boss: {enabled: false}
rules:
  daily_salary_min: 150
  filter_outsourcing: exclude
semantic:
  target_roles: 产品实习
  hard_eligibility: 每周四天
target_tracks:
  - id: product
    name: 产品
    priority_tier: primary
    keywords: [需求分析]
    focus: 优先体验方向
""" + ("""workflow:
  m3_trigger: auto_pipeline
  auto_prepare_cap: 7
  delivery:
    email_mode: auto_send
    boss_mode: auto_send
""" if automatic else ""),
        encoding="utf-8",
    )
    db_path = tmp_path / "jobs.db"
    with JobFlowDB(db_path) as db:
        run = db.start_crawl_run("xhs")
        db.finish_crawl_run(run, status="success", fetched_count=1)
    with running_server(db_path, demo_mode=False, profile_paths=profile_paths, m0_path=path) as port:
        status, _, intent = request(port, "GET", "/api/intent")
        assert status == 200
    assert set(intent) == {"demo_mode", "exists", "changed_since_search", "intent_name", "tracks",
                           "location", "focus", "boundaries", "automation"}
    assert intent["exists"] and intent["changed_since_search"] and not intent["demo_mode"]
    assert intent["intent_name"] == "样例意向"
    assert intent["tracks"] == [
        {"name": "产品", "priority": "主方向", "keywords": ["需求分析"], "note": "优先体验方向"},
    ]
    assert intent["location"] == {"cities": ["上海", "杭州"], "remote_ok": True,
                                  "employment_types": ["实习", "全职", "校招", "兼职"]}
    assert set(intent["focus"]) == {"target_roles", "focus_and_exclusions", "hard_eligibility",
                                   "priority_companies", "preferences"}
    assert set(intent["boundaries"]) == {"daily_salary_min", "monthly_salary_min", "freshness_max_days",
                                        "filter_outsourcing", "excluded_title_keywords", "blocked_companies", "languages"}
    assert intent["boundaries"]["daily_salary_min"] == 150
    assert intent["boundaries"]["filter_outsourcing"] == "排除外包岗位"
    serialized = json.dumps(intent, ensure_ascii=False)
    for term in ("M0", "M3", "manual_select", "auto_pipeline", "fill_and_pause", "prefill_only",
                 "draft_only", "auto_send", "internship"):
        assert term not in serialized
    automation = intent["automation"]
    channels = {channel["id"]: channel for channel in automation["channels"]}
    assert set(channels) == {"official", "boss", "xhs", "shixiseng"}
    assert channels["boss"]["enabled"] is False
    assert channels["xhs"]["status"] == "采集成功"
    assert set(automation) == {"m3_trigger_label", "m3_trigger_detail", "delivery", "channels"}
    delivery = {row["id"]: row["mode_label"] for row in automation["delivery"]}
    assert set(delivery) == {"email", "boss", "portal"}
    assert delivery["portal"] == "自动传简历并填表，停在提交前由你核对"
    if automatic:
        assert automation["m3_trigger_label"] == "找到高匹配岗位后自动准备材料"
        assert automation["m3_trigger_detail"] == "单轮最多自动准备 7 份，依然等你逐份审阅通过"
        assert delivery["email"] == "审阅确认后自动发送"
        assert delivery["boss"] == "审阅确认后低频自动发送"
    else:
        assert automation["m3_trigger_label"] == "先挑想投，再按需准备材料"
        assert automation["m3_trigger_detail"] == "你在「查看想投」确认心仪岗位后，再让助手批量制作简历与话术"
        assert delivery["email"] == "审阅确认后存入邮箱草稿箱"
        assert delivery["boss"] == "审阅确认后预填内容供确认"


def test_opportunity_filters_and_actions(board):
    port, path, _, email, boss = board
    status, _, rows = request(
        port, "GET", "/api/opportunities?status=queued&channel=xhs&city=%E4%B8%8A%E6%B5%B7&track=product&q=%E8%B0%83%E7%A0%94",
    )
    assert status == 200
    assert [row["opportunity_id"] for row in rows] == [email]
    assert rows[0]["sources"][0]["apply_target"] == "jobs@example.com"
    assert rows[0]["channel_type"] == "email"
    status, _, detail = request(port, "GET", f"/api/opportunities/{email}")
    assert status == 200 and detail["material"]["email_valid"] and detail["application"] is None

    with JobFlowDB(path) as db:
        with db.write_transaction() as con:
            con.execute("UPDATE opportunities SET admitted=0 WHERE opportunity_id=?", (boss,))
    assert request(port, "GET", "/api/opportunities?status=candidate")[2] == []
    assert len(request(port, "GET", "/api/opportunities?status=candidate&include_all=1")[2]) == 1

    root = f"/api/opportunities/{boss}"
    origin = {"Origin": f"http://localhost:{port}", "Sec-Fetch-Site": "same-origin"}
    assert request(port, "POST", root + "/star", {"starred": True}, origin)[2]["is_starred"]
    assert request(port, "POST", root + "/note", {"note": "核对会议"}, origin)[2]["user_note"] == "核对会议"
    assert request(port, "POST", root + "/status", {"status": "ignored"})[2]["status"] == "ignored"
    status, _, result = request(port, "POST", "/api/opportunities/bulk-status", {
        "opportunity_ids": [boss], "status": "queued", "used_select_all": True,
    })
    assert (status, result) == (200, {"updated": 1, "skipped": 0})
    with JobFlowDB(path) as db:
        assert db.get_meta("auto_pipeline_hint_used_select_all") == "1"
        assert [row["opportunity_id"] for row in list_queued_for_m3(db)] == [boss]
        assert len(list_queued_for_m3(db, include_existing=True)) == 2
    assert request(port, "GET", "/api/summary")[2]["auto_pipeline_hint"]["show"]
    assert request(port, "POST", "/api/meta/dismiss-auto-hint", {})[2]["dismissed"]
    assert not request(port, "GET", "/api/summary")[2]["auto_pipeline_hint"]["show"]
    assert request(port, "GET", "/api/opportunities/missing")[0] == 404


@pytest.mark.parametrize(("method", "header"), [
    ("POST", {"Origin": "http://evil.example"}),
    ("PATCH", {"Origin": "null"}),
    ("PUT", {"Sec-Fetch-Site": "cross-site"}),
    ("DELETE", {"Sec-Fetch-Site": "cross-site"}),
])
def test_cross_site_writes_rejected(board, method, header):
    port, _, _, email, _ = board
    assert request(port, method, f"/api/opportunities/{email}/note", {"note": "blocked"}, header)[0] == 403
    assert request(port, "GET", "/", headers={"Host": f"evil.example:{port}"})[0] == 403
    assert request(port, "GET", f"/api/opportunities/{email}")[2]["user_note"] == ""


def test_material_review_and_application_snapshot(board):
    port, path, _, oid, _ = board
    material = f"/api/materials/{oid}"
    assert request(port, "GET", "/api/materials?review_status=approved")[2] == []
    draft = request(port, "GET", "/api/materials?review_status=draft")[2][0]
    assert draft["opportunity"]["opportunity_id"] == oid
    assert draft["sources"][0]["channel"] == "xhs"
    assert request(port, "PATCH", material, {"email_to": "invalid"})[2]["email_valid"] is False
    edits = {
        "email_to": "apply@example.org", "email_subject": "应聘", "email_body": "您好",
        "attachment_name": "简历.pdf", "greeting_text": "你好", "portal_url": "https://example.org/jobs",
        "portal_answers_json": {"q1": "答复"}, "notes": "复核", "review_status": "draft",
    }
    status, _, saved = request(port, "PATCH", material, edits)
    assert status == 200 and saved["email_valid"] and saved["portal_answers"] == {"q1": "答复"}
    assert request(port, "PATCH", material, {"resume_pdf_path": "/tmp/private.pdf"})[0] == 400
    assert request(port, "POST", material + "/approve", {})[2]["review_status"] == "approved"
    assert request(port, "POST", material + "/approve", {"approved": False})[2]["review_status"] == "draft"
    assert request(port, "POST", material + "/approve", {"approved": True})[2]["review_status"] == "approved"
    assert request(port, "GET", "/api/summary")[2]["counts"]["materials_approved"] == 1

    application = f"/api/applications/{oid}"
    assert request(port, "POST", application + "/mark-applied", {"applied_channel": "email"})[0] == 409
    with JobFlowDB(path) as db:
        db.set_meta(f"delivery.draft:{oid}", '{"state":"draft_saved","channel":"email"}')
    status, _, applied = request(port, "POST", application + "/mark-applied", {"applied_channel": "email"})
    assert status == 200 and applied["content_snapshot"]["email_body"] == "您好"
    assert request(port, "PATCH", material, {"email_body": "之后修改"})[0] == 200
    assert request(port, "POST", application + "/mark-applied", {})[2] == applied
    assert request(port, "PATCH", application, {"stage_note": "面试中"})[2]["stage_note"] == "面试中"
    assert request(port, "PATCH", application, {"stage_note": "周四面试"})[2]["stage_note"] == "周四面试"
    ledger = request(port, "GET", "/api/applications")[2][0]
    assert ledger["opportunity"]["status"] == "applied"
    assert ledger["material"]["email_body"] == "之后修改"
    assert ledger["content_snapshot"]["email_body"] == "您好"
    assert request(port, "GET", f"/api/opportunities/{oid}")[2]["application"]["stage_note"] == "周四面试"
    assert request(port, "POST", f"/api/opportunities/{oid}/status", {"status": "queued"})[0] == 409
    assert request(port, "POST", "/api/opportunities/bulk-status",
                   {"opportunity_ids": [oid], "status": "ignored"})[2]["updated"] == 0
    assert oid not in [row["opportunity_id"] for row in request(port, "GET", "/api/opportunities")[2]]
    assert request(port, "GET", "/api/summary")[2]["counts"]["applied"] == 1


def test_resume_serving_and_traversal(board):
    port, path, allowed, oid, _ = board
    endpoint = f"/api/files/resume/{oid}"
    pdf, png = allowed / "简历.pdf", allowed / "preview.png"
    pdf.write_bytes(b"%PDF-test")
    png.write_bytes(b"\x89PNG\r\n\x1a\n")
    outside = allowed.parent / "outside.pdf"
    outside.write_bytes(b"outside")
    link = allowed / "link.pdf"
    link.symlink_to(outside)
    with JobFlowDB(path) as db:
        db.upsert_material(oid, {"resume_pdf_path": str(pdf), "resume_png_path": str(png)})
    for kind, mime, file in (("pdf", "application/pdf", pdf), ("png", "image/png", png)):
        status, headers, data = request(port, "GET", endpoint + "/" + kind)
        assert status == 200 and data == file.read_bytes()
        assert headers["Content-Type"] == mime and headers["Cache-Control"] == "no-store"
    assert request(port, "GET", endpoint + "/txt")[0] == 404
    assert request(port, "GET", "/api/files/resume/%2e%2e%2foutside/pdf")[0] == 404
    with JobFlowDB(path) as db:
        db.set_meta(f"delivery.draft:{oid}", '{"state":"draft_saved","channel":"email"}')
    assert request(port, "POST", f"/api/applications/{oid}/mark-applied", {})[0] == 200
    nested_link = allowed / "linked"
    nested_link.symlink_to(allowed, target_is_directory=True)
    for bad_path in (allowed / "../outside.pdf", link, nested_link / pdf.name):
        with JobFlowDB(path) as db:
            db.upsert_material(oid, {"resume_pdf_path": str(bad_path)})
        assert request(port, "GET", endpoint + "/pdf?view=material")[0] == 403
        assert request(port, "GET", endpoint + "/pdf?view=application")[2] == pdf.read_bytes()


def test_material_source_priority_and_portal_inspection(tmp_path, monkeypatch):
    assert infer_channel_type({"sources": [
        {"channel": "xhs", "apply_method": "referral_code", "channel_priority": 100, "source_status": "closed"},
        {"channel": "51job", "channel_priority": 65},
    ]}) == "boss"
    assert infer_channel_type({"sources": [{"channel": "xhs", "apply_method": "referral_code"}]}) == ""
    assert infer_channel_type({"sources": [{"channel": "xhs", "apply_method": "portal",
                                            "apply_target": "https://example.org/apply"}]}) == "portal"
    profile = tmp_path / "profile.md"
    assert load_m1_profile_fields(profile) == {}
    profile.write_text(
        '- **姓名**：样例\n| 学校 | 样例大学 |\nphone: "0123456"\n'
        '作品集: [主页](https://example.org/)\n无关: 值\n', encoding="utf-8",
    )
    assert load_m1_profile_fields(profile) == {
        "name": "样例", "school": "样例大学", "phone": "0123456", "portfolio_url": "https://example.org/",
    }
    calls = []
    result = {"status": "success", "fields": [{"id": "f1", "label": "姓名", "required": True}]}

    def inspect(name, config, *, timeout):
        calls.append((name, config["portal_url"], timeout))
        return result

    monkeypatch.setattr("jobflow.m3.portal_inspect.run_ego_script", inspect)
    with JobFlowDB(tmp_path / "portal.db") as db:
        oid = seed(db, "official_portal_ego", "portal", "门户科技",
                   source_url="https://jobs.example.org/list", apply_target="https://jobs.example.org/apply")
        assert inspect_portal_for_opportunity(db, oid, timeout=3) == result
        assert calls == [("portal_inspect", "https://jobs.example.org/apply", 3)]
        saved = db.get_material(oid)
        assert saved["channel_type"] == "portal" and saved["review_status"] == "draft"
        assert saved["portal_schema"] == result
        assert inspect_portal_for_opportunity(db, oid, portal_url="file:///private/file")["status"] == "failed"
        assert len(calls) == 1


def test_platform_route_detail_and_ordering(board):
    port, path, _, email, boss = board
    with JobFlowDB(path) as db:
        xhs_portal = seed(
            db, "xhs", "portal", "样例网申科技", apply_target="https://example.org/apply", published_at="2026-12-10T01:00:00+00:00",
            clean_full_jd="岗位职责：负责调研\n任职要求：每周到岗三天",
            raw_jd="岗位职责：负责调研 任职要求：每周到岗三天",
        )
        official = seed(
            db, "official_direct", "portal", "时区科技", apply_target="https://example.org/apply", published_at="2026-12-10T08:00:00+08:00",
        )
        db.set_status(xhs_portal, "queued")
        with db.write_transaction() as con:
            for oid, first_seen_at in (
                (xhs_portal, "2026-12-13T06:00:00+00:00"),
                (official, "2026-12-12T06:00:00+00:00"),
                (boss, "2026-12-11T06:00:00+00:00"),
                (email, "2026-12-09T06:00:00+00:00"),
            ):
                con.execute("UPDATE opportunities SET first_seen_at=? WHERE opportunity_id=?", (first_seen_at, oid))
        queued = list_queued_for_m3(db)
        assert len(queued) == 1 and queued[0]["opportunity_id"] == xhs_portal
        assert queued[0]["delivery_route_label"] == "官网网申"
        assert queued[0]["source_platform_label"] == "小红书"

    _, _, rows = request(port, "GET", "/api/opportunities?source_platform=xhs&sort=newest")
    assert [row["opportunity_id"] for row in rows] == [xhs_portal, email]
    xhs, email_row = rows
    assert (xhs["source_platform"], xhs["source_platform_label"]) == ("xhs", "小红书")
    assert (xhs["channel_type"], xhs["delivery_route"], xhs["delivery_route_label"]) == ("portal", "portal", "官网网申")
    assert xhs["sources"][0]["platform_label"] == "小红书"
    assert xhs["jd_snippet"] == "负责调研\n每周到岗三天"
    assert email_row["delivery_route"] == "email"
    for route_query in ("channel_type=portal", "delivery_route=portal"):
        filtered = request(port, "GET", f"/api/opportunities?source_platform=xhs&{route_query}")[2]
        assert [row["opportunity_id"] for row in filtered] == [xhs_portal]
    for sort, expected in (
        ("newest", [boss, xhs_portal, official, email]),
        ("first_seen", [xhs_portal, official, boss, email]),
    ):
        rows = request(port, "GET", f"/api/opportunities?sort={sort}")[2]
        assert [row["opportunity_id"] for row in rows] == expected

    _, _, detail = request(port, "GET", f"/api/opportunities/{xhs_portal}")
    assert detail["jd_sections"] == [
        {"title": "岗位职责", "lines": ["负责调研"]},
        {"title": "任职要求", "lines": ["每周到岗三天"]},
    ]
    assert "raw_jd" not in detail
    assert "raw_jd" not in detail["best_source"]
    assert all("raw_jd" not in source for source in detail["sources"])
    status, _, applied = request(port, "POST", f"/api/applications/{xhs_portal}/mark-applied",
                                 {"applied_channel": "shixiseng"})
    assert status == 200 and applied["applied_channel"] == "shixiseng"


def test_filter_funnel_and_individual_rescue(board):
    port, path, _, _, oid = board
    with JobFlowDB(path) as db, db.write_transaction() as con:
        con.execute("UPDATE opportunities SET admitted=0, filter_reason='城市不匹配', matched_track='demo' "
                    "WHERE opportunity_id=?", (oid,))
    query = "/api/opportunities?status=candidate&track=demo&filter_funnel=1"
    payload = request(port, "GET", query)[2]
    assert payload["opportunities"] == []
    assert payload["filter_funnel"] == {
        "admitted_count": 0, "filtered_out_count": 1, "top_reasons": [{"reason": "城市不匹配", "count": 1}],
    }
    assert request(port, "GET", query + "&include_all=1")[2]["opportunities"][0]["opportunity_id"] == oid
    assert request(port, "POST", "/api/opportunities/bulk-status",
                   {"opportunity_ids": [oid], "status": "queued", "used_select_all": True})[2]["updated"] == 0
    assert request(port, "POST", f"/api/opportunities/{oid}/status", {"status": "queued"})[2]["status"] == "queued"


def test_delivery_locks_portal_proof_and_editable_followup(board):
    port, path, _, _, oid = board
    endpoint = f"/api/applications/{oid}/mark-applied"
    proof = {"proof_id": "demo-handoff", "kind": "portal_prefill", "channel": "portal"}
    with JobFlowDB(path) as db:
        db.set_user_note(oid, "周二跟进")
        db.set_meta(f"portal.prefill_proof:{oid}", json.dumps(proof))
    for state in ("sending", "outcome_unknown"):
        with JobFlowDB(path) as db:
            db.set_meta(f"delivery.inflight:{oid}", json.dumps({"state": state, "channel": "portal"}))
        locks = request(port, "GET", "/api/summary")[2]["delivery_locks"]
        assert any(lock["opportunity_id"] == oid and lock["state"] == state for lock in locks)
        assert request(port, "POST", endpoint, {"applied_channel": "portal"})[0] == 409
    with JobFlowDB(path) as db:
        db.set_meta(f"delivery.inflight:{oid}", "")
    for _ in range(2):
        status, _, applied = request(port, "POST", endpoint, {"applied_channel": "portal"})
        assert status == 200
        assert [item["proof_id"] for item in applied["proofs"]].count("demo-handoff") == 1
    assert request(port, "GET", "/api/applications")[2][0]["opportunity"]["user_note"] == "周二跟进"
    assert request(port, "POST", f"/api/opportunities/{oid}/note", {"note": "周五笔试"})[0] == 200
    assert request(port, "GET", "/api/applications")[2][0]["opportunity"]["user_note"] == "周五笔试"
    assert 1 in request(port, "GET", "/api/summary")[2]["company_active_counts"].values()


def test_email_receipt_redacts_raw_sync_error(board):
    port, path, _, oid, _ = board
    proof = {"proof_id": "smtp-receipt", "kind": "email_receipt", "channel": "email",
             "meta": {"transport": "smtp", "status": "sent", "sent_folder_synced": False,
                      "sent_sync_error": "private diagnostic containing an account detail"}}
    with JobFlowDB(path) as db:
        db.record_application(oid, applied_channel="email", proofs=[proof])
    receipt = request(port, "GET", "/api/applications")[2][0]["proofs"][0]
    assert receipt["meta"]["status"] == "sent"
    assert receipt["meta"]["sent_sync_error"] == "imap_sync_failed"


def test_portal_answers_roundtrip(board):
    port, _, _, oid, _ = board
    endpoint = f"/api/materials/{oid}"
    for opened in ({"Why?": "示例"}, [{"question": "Why?", "answer": "示例"}]):
        answers = {"field_answers": {"name": "示例同学"}, "open_answers": opened, "legacy": "旧答复"}
        assert request(port, "PATCH", endpoint, {"portal_answers_json": answers})[2]["portal_answers"] == answers
        assert request(port, "GET", endpoint)[2]["portal_answers"] == answers


def test_workbench_copy_and_csp_assets():
    static = Path(__file__).resolve().parents[1] / "jobflow" / "web" / "static"
    assets = {
        name: (static / name).read_text(encoding="utf-8")
        for name in ("index.html", "styles.css", "app.js", "preview.js")
    }
    forbidden = (
        "<style", "style=", ".style.", "innerhtml", "outerhtml", "insertadjacenthtml",
        "<details", "ego lite", "promptending", "以上仅作参考", "待备料", "投递台账",
        "auto_pipeline", "workflow.m3_trigger", "official_feishu", "official_direct",
        "official_workday", "official_portal_ego",
    )
    for name, source in assets.items():
        for term in forbidden:
            assert term not in source.lower(), (name, term)
        assert re.search(r"M[0-4](?![0-9])", source) is None, name

    html, app = assets["index.html"], assets["app.js"]
    assert "<small>求职助手</small>" in html and "让助手准备材料" in html
    for copy in ("jobflow-tour-v3-demo-done", "jobflow-tour-v3-real-done", "复制发给助手",
                 "手动上传补充附件", "笔试测评", "展开底稿原文"):
        assert copy in app
    assert '[468, 78, "resume", "resume", "简历底稿"]' in app
    for element_id in ("tour-toggle", "tour-overlay", "tour-card", "proof-lightbox"):
        assert html.count(f'id="{element_id}"') == 1
    assert re.search(r'<svg id="tour-overlay"[^>]*\shidden\s*>', html)
    assert 'tourOverlay.removeAttribute("hidden")' in app
    assert 'tourOverlay.setAttribute("hidden", "")' in app
    assert not re.search(r"tourOverlay\.hidden\s*=", app)
