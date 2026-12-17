from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any, Dict

from .db import JobFlowDB, to_json
from .jd_format import format_jd, jd_summary_snippet
from .m0 import M0Config
from .models import default_channel_priority
from .normalize import compute_jd_hash, normalize_company, normalize_title, now_shanghai, utc_now_iso


_JOBS = (
    ("星屿纸舟", "AI 产品实习生", "上海", "boss", "candidate", 96, "为虚构的图书检索助手设计反馈入口，整理测试样本并跟踪检索命中率。"),
    ("弦雾画室", "用户研究实习生", "杭州", "xhs", "candidate", 89, "参与画材订阅产品的访谈招募、主题编码和研究报告撰写。"),
    ("青栎月台", "数据分析实习生", "北京", "official", "candidate", 84, "为模拟轨道展馆清洗预约数据，编写 SQL 报表并核对口径。"),
    ("回声浮岛", "产品运营实习生", "深圳", "boss", "candidate", 78, "协助桌游配对产品维护活动日历，复盘报名到到场转化。"),
    ("云袋灯塔", "内容策略实习生", "成都", "xhs", "candidate", 71, "为虚构的自然音频应用整理推荐标签并评估新用户引导文案。"),
    ("苔钟工坊", "交互设计实习生", "广州", "official", "queued", 88, "用原型验证植物养护任务的提醒流程，记录可用性测试问题。"),
    ("薄荷潮汐", "商业分析实习生", "上海", "boss", "queued", 80, "为虚构的试饮配送服务分析留存与订单结构，输出周报。"),
    ("栗灯邮局", "社区产品实习生", "杭州", "xhs", "queued", 94, "负责虚构的互寄明信片社区反馈归类、功能验证与发布复盘。"),
    ("纸鸥像素", "AI 体验实习生", "上海", "boss", "queued", 91, "为故事插画草稿工具编写体验用例，跟进创作者编辑流程中的失败点。"),
    ("银蕨气象舱", "数据产品实习生", "南京", "official", "queued", 90, "为模拟园艺气象站维护指标字典，验证告警规则并起草仪表盘需求。"),
    ("微鲸印记", "增长分析实习生", "北京", "xhs", "applied", 86, "分析虚构的拓印体验课报名漏斗，维护活动归因与问卷样本。"),
    ("赤砂书梯", "项目运营实习生", "苏州", "official", "applied", 81, "为虚构的流动书柜项目核对补给节点与志愿者排班。"),
    ("岚墨纽扣", "产品测试实习生", "厦门", "boss", "expired", 74, "为模拟纽扣图案生成器编写回归清单并核对导出规格。"),
    ("雾镜麦田", "供应链运营实习生", "武汉", "official", "ignored", 59, "维护虚构的微型麦田模型套装库存，核对退换货表格。"),
    ("栖湾声谱", "算法实习生", "上海", "shixiseng", "candidate", 83, "为虚构的候鸟观测应用整理音频样本并评估分类结果。"),
)
_EMAIL_ATTACHMENTS_JSON = to_json([{
    "name": "校园交换活动作品集.pdf", "path": "demo://attachments/portfolio.pdf",
    "size_bytes": 245760, "demo": True,
}])
_MATERIALS = {
    "demo-08": ("email", "approved", {"email_to": "careers@chestnut-post.example",
                                     "email_subject": "应聘社区产品实习生｜林小岚",
                                     "email_body": "您好，我想申请社区产品实习岗位。曾整理校园交换活动的反馈并参与报名流程测试。随信附上简历。",
                                     "extra_attachments_json": _EMAIL_ATTACHMENTS_JSON}),
    "demo-09": ("boss", "approved", {"greeting_text": "曾为校园绘本工具整理 40 条体验用例，并梳理 6 类编辑卡点。每周可到岗 4 天，希望参与贵司的 AI 产品体验研究。"}),
    "demo-10": ("portal", "draft", {
        "portal_url": "https://silverfern-weather.example/apply/data-intern",
        "portal_schema_json": to_json({
            "has_resume_upload": True, "upload_accept": ".pdf",
            "fields": [
                {"id": "name", "label": "姓名", "type": "text", "required": True, "category": "basic"},
                {"id": "school", "label": "学校", "type": "text", "required": True, "category": "education"},
                {"id": "availability", "label": "每周到岗", "type": "select", "required": True,
                 "options": ["3 天", "4 天", "5 天"]},
                {"id": "start_date", "label": "最早到岗日期", "type": "date", "required": True},
            ],
            "open_questions": [{"id": "q1", "question": "你如何验证告警指标？", "required": True, "max_length": 300}],
        }),
        "portal_answers_json": to_json({
            "name": "林小岚", "school": "浮岛理工学院", "availability": "4 天",
            "q1": "先定义异常窗口，再用标注样本比较误报与漏报。",
        }),
    }),
}
_TABLES = ("opportunities", "sources", "materials", "applications", "crawl_runs", "meta")


def _demo_proofs(method: str, seen: str) -> list[dict]:
    if method == "email":
        # The email application also has a synthetic follow-up through BOSS.
        return [
            {"proof_id": "demo-email-receipt", "kind": "email_receipt", "channel": "email",
             "label": "邮件发送回执", "captured_at": seen, "demo": True,
             "meta": {"message_id": "<demo-11@jobflow.example>", "folder": "已发送", "append_uid": "42", "sent_folder_synced": True}},
            {"proof_id": "demo-boss-chat", "kind": "boss_chat", "channel": "boss",
             "label": "BOSS 跟进沟通", "captured_at": seen, "demo": True,
             "meta": {"message": "您好，我已通过邮件发送材料。感谢查阅！"}},
        ]
    return [{"proof_id": "demo-portal-proof", "kind": "portal_prefill", "channel": "portal",
             "label": "官网网申填表留档", "captured_at": seen, "demo": True,
             "meta": {"form": "项目运营实习生"}}]


def seed_demo_db(db_path: Path, reset: bool = True) -> Dict[str, Any]:
    """Seed a dedicated demo database and reset only databases owned by the demo."""
    db_path = Path(db_path).expanduser().resolve()
    now = now_shanghai()
    stamp = utc_now_iso(now)
    search_hash = M0Config().m0_search_hash()
    with JobFlowDB(db_path) as db, db.write_transaction() as con:
        if db.get_meta("demo_seed") == "1":
            if not reset:
                for row in con.execute("""
                    SELECT opportunity_id, applied_channel, applied_at FROM applications
                    WHERE proofs_json='[]' AND ((opportunity_id='demo-11' AND applied_channel='email')
                                            OR (opportunity_id='demo-12' AND applied_channel='portal'))
                """).fetchall():
                    proofs = _demo_proofs(row["applied_channel"], row["applied_at"])
                    con.execute("UPDATE applications SET proofs_json=? WHERE opportunity_id=?",
                                (to_json(proofs), row["opportunity_id"]))
                con.execute("""
                    UPDATE materials SET extra_attachments_json=?
                    WHERE opportunity_id='demo-08' AND channel_type='email' AND extra_attachments_json='[]'
                """, (_EMAIL_ATTACHMENTS_JSON,))
                return _summary(con, db_path)
            if con.execute("SELECT 1 FROM opportunities WHERE opportunity_id NOT LIKE 'demo-%'").fetchone():
                raise ValueError("Demo database contains opportunities outside the demo")
            con.execute("DELETE FROM opportunities")
            con.execute("DELETE FROM crawl_runs")
            con.execute("DELETE FROM meta WHERE key NOT IN ('schema_version', 'demo_seed')")
        elif any(con.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in _TABLES[:-1]):
            raise ValueError("Choose an empty or dedicated demo database")

        for index, (company, role, city, channel, status, score, jd) in enumerate(_JOBS, 1):
            oid = f"demo-{index:02}"
            seen = utc_now_iso(now - timedelta(days=28 if status == "expired" else index % 7))
            method = {"boss": "boss_chat", "xhs": "email"}.get(channel, "portal")
            if oid == "demo-05":
                method = "portal"
            raw_jd = f"岗位职责：1. {jd}任职要求：1. 每周到岗 4 天，至少实习 3 个月。"
            jd = format_jd(raw_jd)
            priority = default_channel_priority(channel, method)
            con.execute("""
                INSERT INTO opportunities (
                    opportunity_id, company_name, company_norm, job_title, title_norm, city, employment_type,
                    salary_text, attendance_terms, clean_full_jd, jd_hash, best_channel_prio, eval_status,
                    ai_fit_level, composite_rank, ai_brief, status, first_seen_at, last_verified_at, status_updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'internship', ?, ?, ?, ?, ?, 'matched', ?, ?, ?, ?, ?, ?, ?)
            """, (oid, company, normalize_company(company), role, normalize_title(role), city,
                  f"{160 + index * 10} 元/天", "每周 4 天，至少 3 个月", jd, compute_jd_hash(jd), priority,
                  3 if score >= 90 else 2 if score >= 75 else 1, score, jd_summary_snippet(jd), status, seen, stamp, stamp))
            url = f"https://{channel}.jobflow.example/jobs/{oid}"
            target = f"{oid}@jobflow.example" if method == "email" else url
            if oid in _MATERIALS:
                material_channel, review, data = _MATERIALS[oid]
                target = data.get("email_to", data.get("portal_url", target))
                material = {
                    "opportunity_id": oid, "channel_type": material_channel, "review_status": review,
                    "resume_pdf_path": f"demo://resumes/{oid}.pdf", "attachment_name": f"林小岚_{role}.pdf",
                    "created_at": stamp, "updated_at": stamp, **data,
                }
                con.execute(f"INSERT INTO materials ({', '.join(material)}) VALUES "
                            f"({', '.join('?' for _ in material)})", tuple(material.values()))
            con.execute("""
                INSERT INTO sources (source_id, opportunity_id, channel, channel_priority, source_external_id,
                    source_url, raw_title, raw_company, clean_full_jd, city, first_seen_at, last_seen_at,
                    apply_method, apply_target, source_status, raw_jd)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (f"src-{oid}", oid, channel, priority, oid, url, role, company, jd, city, seen, stamp,
                  method, target, "closed" if status == "expired" else "open", raw_jd))
            if status == "applied":
                snapshot = ({"email_to": target, "email_subject": f"应聘{role}", "email_body": "您好，随信附上简历。"}
                            if method == "email" else {"portal_url": target, "portal_answers": {"每周到岗": "4 天"}})
                con.execute("""
                    INSERT INTO applications (
                        opportunity_id, applied_channel, applied_at, resume_snapshot_path,
                        content_snapshot_json, stage_note, external_receipt, updated_at, proofs_json
                    ) VALUES (?, ?, ?, ?, ?, '已投', ?, ?, ?)
                """, (oid, method, seen, f"demo://resumes/{oid}.pdf", to_json(snapshot),
                      f"模拟回执-{index}", stamp, to_json(_demo_proofs(method, seen))))

        for index, (channel, fetched, new, updated) in enumerate(
            (("official", 18, 5, 3), ("boss", 12, 5, 2), ("xhs", 8, 4, 1), ("shixiseng", 3, 1, 0))
        ):
            con.execute("""
                INSERT INTO crawl_runs (run_id, channel, m0_search_hash, status, fetched_count, new_count,
                    updated_count, expired_count, pages_checked, stop_reason, started_at, finished_at)
                VALUES (?, ?, ?, 'success', ?, ?, ?, ?, ?, 'completed', ?, ?)
            """, (f"demo-run-{channel}", channel, search_hash, fetched, new, updated, int(channel == "boss"),
                  5 - index, utc_now_iso(now - timedelta(minutes=8 - index * 2)), stamp))
        con.executemany("INSERT OR REPLACE INTO meta VALUES (?, ?, ?)", (
            ("demo_seed", "1", stamp), ("last_full_m0_hash", search_hash, stamp), ("last_full_run_at", stamp, stamp),
            ("adoption_history_json", to_json([{"run_at": stamp, "new_matched": 12, "queued_or_applied": 7,
                                               "rate": 7 / 12, "used_select_all": False}]), stamp),
            ("auto_pipeline_hint_dismissed", "0", stamp),
        ))
        return _summary(con, db_path)


def _summary(con, db_path: Path) -> Dict[str, Any]:
    return {"status": "success", "db_path": str(db_path), **{
        table: con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in _TABLES
    }}
