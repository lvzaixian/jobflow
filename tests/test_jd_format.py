import pytest

from jobflow.db import JobFlowDB
from jobflow.dedup import upsert_source_and_opportunity
from jobflow.jd_format import (
    analyze_xhs_poster_overlap,
    clean_xhs_jd,
    format_jd,
    jd_summary_snippet,
    parse_jd_sections,
)
from jobflow.models import RawSourceRecord
from jobflow.normalize import hash_normalized_jd


BOSS = (
    "岗位职责：1、维护 3.14 版报价，跟进 2026-12-14 交付；2、建设 A/B-test 指标。"
    "任职要求：①掌握 Python 3.11.2；②熟悉 end-to-end 测试。"
)
WORKDAY = (
    "Job Description:维护系统并支持客户。Responsibilities:1. 调整 3.14% 费率；"
    "2. 支持 2026-12-14 上线。Qualifications:使用 Python 3.11.2 和 end-to-end 测试。"
)


@pytest.mark.parametrize("dense", [BOSS, WORKDAY])
def test_dense_jds_are_lossless_and_idempotent(dense):
    formatted = format_jd(dense)
    assert "\n" not in dense and formatted.count("\n") >= 3
    assert "".join(formatted.split()) == "".join(dense.split())
    assert format_jd(formatted) == formatted
    for literal in ("3.14", "2026-12-14", "3.11.2", "end-to-end"):
        assert literal in formatted


def test_jd_sections_and_summary():
    sections = parse_jd_sections(BOSS)
    assert [section["title"] for section in sections] == ["岗位职责", "任职要求"]
    assert sections[0]["lines"] == ["1、维护 3.14 版报价，跟进 2026-12-14 交付；", "2、建设 A/B-test 指标。"]
    assert [section["title"] for section in parse_jd_sections(WORKDAY)] == [
        "Job Description", "Responsibilities", "Qualifications",
    ]
    assert jd_summary_snippet(BOSS) == "\n".join(sections[0]["lines"])
    assert jd_summary_snippet(BOSS, 12) == jd_summary_snippet(BOSS)[:11].rstrip() + "…"
    assert jd_summary_snippet(BOSS, 0) == ""


@pytest.mark.parametrize(("line", "expected"), [
    ("• - 框架建设", "- 框架建设"),
    ("· - 体验落地", "- 体验落地"),
    ("• • 框架建设", "• 框架建设"),
    ("· 1、体验落地", "1、体验落地"),
])
def test_duplicate_bullets_are_removed_only_for_display(line, expected):
    jd = f"工作职责：{line}"
    assert "".join(format_jd(jd).split()) == "".join(jd.split())
    assert format_jd(format_jd(jd)) == format_jd(jd)
    assert parse_jd_sections(jd) == [{"title": "工作职责", "lines": [expected]}]


BODY = (
    "参与产品的需求调研分析和功能迭代，整理客户反馈，协助设计师完成交互方案，"
    "配合工程师进行版本验收，跟踪核心活跃指标并撰写周报和复盘。"
)
MARKERS = ("[图片文字", "【海报内容】", "【海报补充投递信息】", "【海报原文（待轻扫去重）】")
BOILERPLATE = (
    "公司:小红书。\n岗位:产品实习生。\n工作城市:上海。"
    "岗位职责、任职要求、实习时长、出勤、薪资、投递方式及邮件主题或简历命名规则未注明;"
    "未注明截止或招满。\n扫描图片二维码查看职位详情。图片标注正在热招。"
)


@pytest.mark.parametrize(("poster", "decision", "retained"), [
    (BODY, "body_only", ""),
    (BODY + "\na@b.example", "append_apply_facts", "a@b.example"),
    (BODY[:32] + "掌握统计建模与原型设计，能独立组织访谈并验证实验假设。", "needs_llm_merge", "验证实验假设"),
    ("录音整理、汉语转写，工作地点：宁波。", "append_full", "汉语转写"),
])
def test_poster_overlap_decisions(poster, decision, retained):
    outcome = analyze_xhs_poster_overlap(BODY, poster)
    assert outcome["decision"] == decision
    assert outcome["needs_jd_dedup"] == (decision == "needs_llm_merge")
    assert retained in outcome["merged_jd"]
    assert outcome["merged_jd"].count(BODY) == 1
    assert not any(marker in outcome["merged_jd"] for marker in MARKERS)
    if decision == "append_apply_facts":
        assert outcome["incremental_apply_facts"] == ["a@b.example"]
        assert outcome["merged_jd"].endswith("投递方式\na@b.example")


@pytest.mark.parametrize("marker", ["[图片文字1]", *MARKERS[1:]])
def test_clean_xhs_drops_duplicate_poster_and_missing_fields(marker):
    jd = f"{BODY}\n\n{marker}\n{BODY}\n{BOILERPLATE}"
    assert clean_xhs_jd(jd) == format_jd(BODY)
    result = analyze_xhs_poster_overlap(BODY, f"{marker}\n{BODY}\n{BOILERPLATE}")
    assert result["merged_jd"] == format_jd(BODY)
    assert result["overlap_ratio"] == 1.0
    assert result["incremental_apply_facts"] == []


def test_clean_xhs_merges_supplemental_posters():
    intro = "帮朋友转发一下，感兴趣的可以看看。"
    jd = (
        f"{intro}\n[图片文字1]\n海报图3:实习补贴 240元/天,Base上海。\n"
        "[图片文字2]\n海报图4:投递邮箱 hr@example.com。\n"
        "图4：简历命名格式：姓名-学校-可到岗日期。\n\n"
    )
    expected = format_jd(
        f"{intro}\n\n实习补贴 240元/天,Base上海。\n"
        "投递邮箱 hr@example.com。\n简历命名格式：姓名-学校-可到岗日期。"
    )
    assert clean_xhs_jd(jd) == expected
    assert clean_xhs_jd(expected) == expected


def test_clean_xhs_keeps_full_jd_after_casual_intro():
    intro = "岗位jd在p3，感兴趣可以看看。"
    duties = "工作职责\n- 负责用户访谈和需求整理。\n任职要求\n- 本科及以上，熟悉数据分析。"
    jd = (
        f"{intro}\n[图片文字1]\n"
        "原帖第 3 图为发布者当时的岗位截图,当前官网岗位编号及开放情况待核。\n"
        f"{duties}"
    )
    expected = format_jd(f"{intro}\n\n{duties}")
    assert clean_xhs_jd(jd) == expected
    assert clean_xhs_jd(expected) == expected
    assert analyze_xhs_poster_overlap(intro, jd.split("[图片文字1]", 1)[1])["merged_jd"] == expected


def test_clean_xhs_drops_a_heading_when_its_poster_content_is_all_duplicate():
    assert clean_xhs_jd(f"{BODY}\n[图片文字1]\n工作职责\n{BODY}") == format_jd(BODY)


def test_clean_xhs_appends_unique_facts_to_existing_apply_section():
    body = f"{BODY}\n投递方式\n原邮箱 old@example.ai"
    poster = f"{BODY}\n投递邮箱 old@example.ai\n投递邮箱 new@example.ai"
    expected = f"{body}\nnew@example.ai"
    assert clean_xhs_jd(f"{body}\n【海报内容】\n{poster}") == expected
    assert clean_xhs_jd(expected) == expected
    assert analyze_xhs_poster_overlap(body, poster)["merged_jd"] == expected


def test_clean_xhs_removes_duplicate_lines_and_retains_concrete_details():
    jd = (
        f"{BODY}\n[图片文字1]\n{BODY}\n"
        "未明确薪资上限，实习补贴 240元/天；实习时长未写明。\n"
        "出勤未明确，负责搭建实验平台。\n"
        "未注明截止，投递请访问 https://example.ai/jobs。"
    )
    clean = clean_xhs_jd(jd)
    assert clean.count(BODY) == 1
    assert "240元/天" in clean
    assert "负责搭建实验平台" in clean
    assert "https://example.ai/jobs" in clean
    assert "实习时长未写明" not in clean
    assert clean_xhs_jd(clean) == clean


def test_clean_xhs_without_poster_uses_standard_formatter():
    assert clean_xhs_jd(BOSS + "\n\n") == format_jd(BOSS)


def test_parse_jd_sections_skips_standalone_decorative_emoji_lines():
    sections = parse_jd_sections("✨\n岗位亮点\n参与用户访谈\n📝\n工作内容\n整理研究结论")
    assert sections == [
        {"title": "岗位亮点", "lines": ["参与用户访谈"]},
        {"title": "工作内容", "lines": ["整理研究结论"]},
    ]


@pytest.mark.parametrize("channel", ["xhs", "boss"])
def test_backfill_cleans_xhs_jds_and_preserves_raw_backup(tmp_path, channel):
    original = f"{BODY}\n【海报内容】\n{BODY}\n{BOILERPLATE}"
    with JobFlowDB(tmp_path / "jobs.db") as db:
        oid, *_ = upsert_source_and_opportunity(db, RawSourceRecord(
            channel, "note-1", "https://example.test/note/1", "样例科技", "产品实习生", original,
        ))
        with db.write_transaction() as con:
            con.execute("UPDATE sources SET raw_jd='', clean_full_jd=? WHERE opportunity_id=?", (original, oid))
            con.execute("UPDATE opportunities SET clean_full_jd=? WHERE opportunity_id=?", (original, oid))
        assert db.backfill_formatted_jds() == {
            "sources_updated": 1, "opportunities_updated": 1, "xhs_cleaned": 2,
        }
        source, = db.get_sources_for_opportunity(oid)
        assert source["raw_jd"] == original
        assert source["clean_full_jd"] == format_jd(BODY)
        opportunity = db.get_opportunity(oid)
        assert opportunity["clean_full_jd"] == format_jd(BODY)
        assert opportunity["jd_hash"] == hash_normalized_jd(format_jd(BODY))
        assert db.backfill_formatted_jds() == {
            "sources_updated": 0, "opportunities_updated": 0, "xhs_cleaned": 0,
        }


def test_apply_eval_merged_jd_keeps_source_raw_jd(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        oid, *_ = upsert_source_and_opportunity(db, RawSourceRecord(
            "xhs", "note-1", "https://example.test/note/1", "样例科技", "产品实习生", BOSS,
        ))
        original, = db.get_sources_for_opportunity(oid)
        assert original["raw_jd"] == BOSS
        assert db.apply_eval_results([{
            "opportunity_id": oid, "ai_fit_level": 3, "merged_jd": WORKDAY,
        }], "m0")["updated"] == 1
        assert db.get_opportunity(oid)["clean_full_jd"] == format_jd(WORKDAY)
        assert db.get_sources_for_opportunity(oid) == [original]
