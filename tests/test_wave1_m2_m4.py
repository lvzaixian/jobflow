from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import smtplib
import subprocess
from unittest.mock import Mock

import pytest

from jobflow import lifecycle
from jobflow.collectors import ego_collect, official_runner
from jobflow.db import JobFlowDB
from jobflow.dedup import find_possible_duplicate_hints, upsert_source_and_opportunity
from jobflow.delivery import boss_delivery, email_delivery, portal_delivery
from jobflow.m0 import M0Config, TargetTrack
from jobflow.models import RawSourceRecord
from jobflow.normalize import utc_now_iso
from jobflow.safety import SafetyGuard


JD = "参与产品需求分析，负责用户调研、原型设计和数据分析，协助团队交付项目。"


def add(db, label, *, channel="boss"):
    oid, *_ = upsert_source_and_opportunity(db, RawSourceRecord(
        channel, label, f"https://example.test/{label}", "Acme", f"产品实习生 {label}", JD,
    ))
    return oid


def test_committed_eval_ranks_and_queues_with_durable_cohort_cap(tmp_path):
    path = tmp_path / "jobs.db"
    m0 = M0Config(target_tracks=[TargetTrack("primary", "产品", priority_tier="primary", keywords=["产品"])])
    m0.workflow.m3_trigger = "auto_pipeline"
    m0.workflow.auto_prepare_cap = 1
    with JobFlowDB(path) as db:
        conflict, low, eligible, backlog, applied, manual = [
            add(db, str(index), channel="manual" if index == 5 else "boss") for index in range(6)
        ]
        db.record_application(applied, applied_channel="email")
        with db.write_transaction() as con:
            con.execute("UPDATE opportunities SET tags_json=? WHERE opportunity_id=?",
                        (json.dumps(["急招", "直招邮箱", "旧AI标签", "待AI评估"]), conflict))
        for oid in (conflict, low, eligible, applied, manual):
            db.set_meta(f"m2.cohort:{oid}", "earlier-refresh")
        db.set_meta(lifecycle.ROUND_COHORT_KEY, "[]")
        packet = [{"opportunity_id": oid, "ai_fit_level": fit, "matched_track": "primary"}
                  for oid, fit in ((conflict, 3), (low, 1), (eligible, 3), (backlog, 3), (applied, 3), (manual, 3))]
        packet[0].update(tags=[], hard_conflict_flag=True)
        assert lifecycle.apply_auto_pipeline_queue(db, m0, opportunity_ids=[backlog]) == []
        result = lifecycle.apply_eval_and_queue(db, packet, m0)
        assert result["auto_queued_ids"] == [eligible]
        assert set(result["evaluated_ids"]) == {conflict, low, eligible, backlog, manual}
        assert result["skipped_applied_count"] == 1
        row = db.get_opportunity(conflict)
        assert row["status"] == "candidate"
        assert set(row["tags"]) == {"直招邮箱", "急招", "硬条件存疑"}
        assert row["rank_breakdown"]["track_priority"] == 8
        assert row["rank_breakdown"]["risk_penalty"] == -10
        assert db.set_status(eligible, "candidate")
    with JobFlowDB(path) as db:
        assert lifecycle.apply_eval_and_queue(db, packet, m0)["auto_queued_ids"] == []


def test_evaluation_queue_reserves_cap_across_connections(tmp_path):
    path = tmp_path / "jobs.db"
    m0 = M0Config(target_tracks=[TargetTrack("products", "产品", keywords=["产品"])])
    m0.workflow.m3_trigger = "auto_pipeline"
    m0.workflow.auto_prepare_cap = 1
    with JobFlowDB(path) as db:
        ids = [add(db, str(index)) for index in (1, 2)]
        for oid in ids:
            db.set_meta(f"m2.cohort:{oid}", "run-x")

    def evaluate(oid):
        with JobFlowDB(path) as db:
            return lifecycle.apply_eval_and_queue(db, [{"opportunity_id": oid, "ai_fit_level": 3}], m0)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(len(result["auto_queued_ids"]) for result in pool.map(evaluate, ids)) == 1


def test_manual_record_reconcile_and_preserve_permanent_application(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        oid = add(db, "one")
        key = f"delivery.inflight:{oid}"
        intent = {"channel": "email", "state": "sending", "batch_id": "batch", "message_id": "<private@example.test>"}
        db.set_meta(key, json.dumps(intent))
        with pytest.raises(ValueError, match="m4 reconcile"):
            db.manual_record_application(oid, channel="other")
        with pytest.raises(ValueError, match="正在进行"):
            db.reconcile_delivery_lock(oid, outcome="retry")
        assert db.list_delivery_locks()[0]["message_id_present"]
        assert "private@example.test" not in str(db.list_delivery_locks())
        original = {"proof_id": "receipt", "kind": "email_receipt"}
        db.record_application(oid, applied_channel="email", proofs=[original])
        assert json.loads(db.get_meta(key)) == intent
        intent["state"] = "outcome_unknown"
        db.set_meta(key, json.dumps(intent))
        with pytest.raises(ValueError, match="m4 reconcile"):
            db.manual_record_application(oid, channel="email")
        app = db.reconcile_delivery_lock(oid, outcome="sent", note="在邮箱中已核实")
        assert app["proofs"][0] == original
        assert app["proofs"][1]["kind"] == "manual_attestation"
        assert app["proofs"][1]["meta"]["message_id"] == intent["message_id"]
        assert db.get_opportunity(oid)["status"] == "applied"
        assert db.list_delivery_locks() == []
        assert db.company_active_application_counts() == {"acme": 1}
        db.update_application_stage(oid, "未通过")
        assert db.company_active_application_counts() == {}


def test_portal_proof_promotion_repairs_existing_application_without_pii(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        oid = add(db, "portal")
        db.record_application(oid, applied_channel="portal")
        key = f"portal.prefill_proof:{oid}"
        proof = {"proof_id": "prefill-01", "kind": "portal_prefill", "meta": {
            "read_back_diff": [{"field_id": "f2", "reason": "mismatch_detected",
                                "actual": "private value", "expected": "private value"}],
        }}
        for _ in range(2):
            db.set_meta(key, json.dumps(proof))
            result = db.manual_record_application(oid, channel="portal", source="web")
            assert [item["proof_id"] for item in result["proofs"]] == ["prefill-01"]
            assert "private value" not in str(result)
            assert not db.get_meta(key)


def test_unknown_retry_and_legacy_boss_lock(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        oid = add(db, "legacy")
        db.set_meta(f"boss.delivery_unknown:{oid}", "1")
        assert db.list_delivery_locks()[0]["state"] == "outcome_unknown"
        assert db.reconcile_delivery_lock(oid, outcome="retry")["status"] == "retry_cleared"
        assert db.get_application(oid) is None
        assert db.list_delivery_locks() == []


def test_local_registry_overlay_and_missing_company_diagnostics(tmp_path, monkeypatch):
    base = tmp_path / "config" / "official_registry.yaml"
    base.parent.mkdir()
    base.write_text("companies:\n- {slug: acme, company_name: Acme, adapter: lever}\n"
                    '- {slug: "off", company_name: Disabled, adapter: ashby}\n', encoding="utf-8")
    local = tmp_path / ".local" / "official_registry.yaml"
    local.parent.mkdir()
    local.write_text("companies:\n- {slug: acme, company_name: Acme Labs}\n"
                     '- {slug: "off", enabled: false}\n'
                     "- {slug: later, company_name: Later, adapter: portal_ego, url: 'https://jobs.example.test'}\n",
                     encoding="utf-8")
    monkeypatch.setattr(official_runner, "default_registry_path", lambda: base)
    entries = official_runner.load_official_registry()
    assert [(row["slug"], row["adapter"]) for row in entries] == [("acme", "lever"), ("later", "portal_ego")]
    m0 = M0Config()
    assert [row["slug"] for row in official_runner.select_deferred_companies(m0)] == ["later"]
    m0.collect.official_companies_mode = "include"
    m0.collect.official_companies_list = ["Missing Company"]
    with JobFlowDB(tmp_path / "jobs.db") as db:
        summary = lifecycle.run_official_refresh(db, m0, verify_open=False)
        assert summary["missing_targets"] == ["Missing Company"]
        assert "m2 add-job" in summary["error_summary"]
        db.set_meta("demo_seed", "1")
        local.write_text("intentionally invalid: [", encoding="utf-8")
        assert official_runner.collect_official(db, m0) == []


def test_manual_ingest_has_stable_identity_and_validates_links(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        form = {"company": "Acme", "title": "产品实习生", "jd": JD}
        first = lifecycle.ingest_manual_opportunity(db, **form, url="https://example.test/j?utm_source=chat")
        second = lifecycle.ingest_manual_opportunity(db, **form, url="https://example.test/j")
        assert first["opportunity_id"] == second["opportunity_id"]
        assert first["source_id"] == second["source_id"]
        assert first["created"] and not second["created"]
        assert find_possible_duplicate_hints(db, db.get_opportunity(first["opportunity_id"])) == []
        with pytest.raises(ValueError, match="HTTP"):
            lifecycle.ingest_manual_opportunity(db, **form, url="file:///tmp/local")


def test_browser_rotation_is_persisted_separately_from_coverage(tmp_path, monkeypatch):
    configs = []

    def script(_name, config, **_kw):
        configs.append(config)
        return {"status": "partial", "pages_checked": 1, "details_checked": 0, "next_query_idx": 1,
                "coverage_complete": False, "stop_reason": "max_pages_budget"}

    monkeypatch.setattr(ego_collect, "run_ego_script", script)
    with JobFlowDB(tmp_path / "jobs.db") as db:
        for _ in range(2):
            result = ego_collect._run_collection(SafetyGuard(db), M0Config(), "portal_ego",
                                                 "portal_collect.mjs", {}, timeout=15)
            assert not result["coverage_complete"]
        assert [config["start_company_index"] for config in configs] == [0, 1]


def test_starttls_orders_handshake_before_login_and_requires_tls():
    account = email_delivery.MailAccountConfig("custom", "user@example.test", " sample password ",
                                                smtp_host="smtp.example.test", smtp_port=587,
                                                imap_host="imap.example.test")
    client = Mock()
    client.ehlo.return_value = (250, b"OK")
    client.starttls.return_value = (220, b"OK")
    factory = Mock(return_value=client)
    email_delivery._smtp_connect(account, factory)
    assert [call[0] for call in client.method_calls] == ["ehlo", "starttls", "ehlo", "login"]
    assert client.starttls.call_args.kwargs["context"].check_hostname
    client.login.assert_called_once_with(account.address, " sample password ")
    client.reset_mock()
    client.starttls.side_effect = smtplib.SMTPNotSupportedError()
    with pytest.raises(email_delivery.DeliveryRejectedError):
        email_delivery._smtp_connect(account, factory)
    client.login.assert_not_called()


def test_custom_mail_password_and_named_manifest(tmp_path):
    account = email_delivery.MailAccountConfig("custom", "user@example.test", " test pass ",
                                                smtp_host="smtp.example.test", imap_host="imap.example.test")
    path = tmp_path / "mail.env"
    email_delivery.write_mail_env(account, path=path)
    assert email_delivery.load_mail_account(path).auth_code == " test pass "
    resume = tmp_path / "resume.pdf"
    logo = tmp_path / "original.png"
    resume.write_bytes(b"%PDF-1.4\n")
    logo.write_bytes(b"image")
    extras = [{"path": logo, "name": "Portfolio.png"}]
    mime = email_delivery.build_mime_message(account.address, "", "hr@example.test", "Application",
                                             "Body", resume, "Job.pdf", extra_attachments=extras)
    assert [item.get_filename() for item in mime.iter_attachments()] == ["Job.pdf", "Portfolio.png"]
    files, _ = email_delivery.prepare_gmail_attachments(resume, extras, tmp_path, attachment_name="Job.pdf")
    assert [file.name for file in files] == ["Job.pdf", "Portfolio.png"]


def test_draft_dedup_keeps_provider_identity_until_manual_record(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        oid = add(db, "draft")
        db.upsert_material(oid, {"channel_type": "email", "review_status": "approved"})
        save = Mock(return_value={"status": "draft_saved", "id": "provider-draft"})
        options = {"provider": "gmail", "mailbox": "sender@example.test", "message_id": "<draft>", "save": save}
        first = email_delivery.save_application_draft(db, oid, **options)
        second = email_delivery.save_application_draft(db, oid, **options)
        assert first["delivery_outcome"] == "draft_saved"
        assert second["id"] == "provider-draft" and second["draft_outcome"] == "already_exists"
        save.assert_called_once()
        assert db.get_application(oid) is None
        assert db.manual_record_application(oid, channel="email")["applied_channel"] == "email"
        assert db.list_delivery_locks() == []


def test_boss_quota_reservation_prevents_concurrent_cross_channel_registration(tmp_path):
    with JobFlowDB(tmp_path / "jobs.db") as db:
        ids = [add(db, name) for name in ("job1", "job2")]
        for oid in ids:
            db.upsert_material(oid, {"channel_type": "boss", "review_status": "approved"})
        materials = {oid: db.get_material(oid) for oid in ids}
        safety = SafetyGuard(db)
        manifest = [{"opportunity_id": oid} for oid in ids]
        picked, _, owner, day, _, remaining = boss_delivery._reserve_boss_batch(db, manifest, 1, materials, safety)
        assert remaining == 1 and len(picked) == 1
        with JobFlowDB(db.db_path) as concurrent:
            assert not boss_delivery._reserve_boss_batch(concurrent, manifest, 1, materials, SafetyGuard(concurrent))[0]
            with pytest.raises(ValueError, match="m4 reconcile"):
                concurrent.manual_record_application(ids[0], channel="other")
        boss_delivery._settle_boss_reservations(db, owner, day,
                                               [{"opportunity_id": ids[0], "item_status": "outcome_unknown"}],
                                               safety, completed=True)
        assert db.list_delivery_locks()[0]["state"] == "outcome_unknown"
        assert safety.get_daily_usage("boss", day)["sends"] == 1
        assert db.reconcile_delivery_lock(ids[0], outcome="retry")["status"] == "retry_cleared"
        assert safety.get_daily_usage("boss", day)["sends"] == 0


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required for the script simulation")
def test_boss_prefill_never_clicks_chat():
    filename = Path(boss_delivery.__file__).parents[1] / "scripts" / "boss_send.mjs"
    harness = """
const page = { label: "page-1", url: async () => "https://www.zhipin.com/job_detail/synthetic.html" };
const cfg = { mode: "prefill_only", deadline_ms: Date.now() + 60000, items: [{
  opportunity_id: "sample", source_url: await page.url(), company_name: "Acme", job_title: "Role",
  greeting_text: "Reviewed greeting"
}] };
const webUrl = (text) => new URL(text);
const getWorkPage = async () => page;
const navigate = async () => {};
const checkPage = async () => {};
const normalizedCardText = (text) => String(text).toLowerCase();
const evaluatePage = async () => ({
  jobId: "synthetic", jobTitle: "Role", company: "Acme", continuing: false, history: 0,
  outgoing: [], button: "立即沟通", buttonSelector: "#chat"
});
const clickPage = async () => { throw new Error("chat was clicked"); };
const writeCheckpoint = async () => {};
const finishRun = async (_name, result, work) => {
  await work(cfg, {});
  console.log(JSON.stringify(result));
};
"""
    process = subprocess.run(["node", "--input-type=module"], input=harness + filename.read_text(),
                             text=True, capture_output=True, check=True)
    result = json.loads(process.stdout)
    assert result["results"][0]["item_status"] == "ready_for_manual_chat"
    assert result["results"][0]["greeting_text"] == "Reviewed greeting"
    assert result["kept_pages"] == ["page-1"]


def test_ats_summary_rejects_dynamic_fields_and_values():
    summary = portal_delivery.safe_ats_summary({"unchecked_attachment": True, "read_back_diff": [
        {"field_id": "f1", "reason": "mismatch_detected", "expected": "Private", "actual": "Private"},
        {"field_id": "dynamic@example.test", "reason": "parsed_empty"},
        {"field_id": "f2", "reason": "private"},
    ]})
    assert summary == {"unchecked_attachment": True, "warnings": [],
                       "read_back_diff": [{"field_id": "f1", "reason": "mismatch_detected"}]}


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required for the script simulation")
def test_auth_resume_leaves_delivery_tabs_and_unknown_spaces_untouched():
    filename = Path(boss_delivery.__file__).parents[1] / "scripts" / "auth_session.mjs"
    harness = """
const calls = [];
const spaces = ["jobflow-portal-fill", "jobflow-boss-send", "jobflow-portal-collect",
  "jobflow-portal-fill-123", "unknown", "jobflow-boss-collect"].map((name) => ({
  name, id: name, ownership: "agentDelegatedToUser"
}));
const loadConfig = async () => ({ action: "resume" });
const taskSpaces = async () => spaces;
const takeOverTaskSpace = async (id) => { calls.push(["takeover", id]); return id; };
const finishTask = async (id) => calls.push(["finish", id]);
const finishRun = async () => {
  await cleanHandedOffSpaces(["portal", "boss"]);
  console.log(JSON.stringify(calls));
};
"""
    process = subprocess.run(["node", "--input-type=module"], input=harness + filename.read_text(),
                             text=True, capture_output=True, check=True)
    assert json.loads(process.stdout) == [
        ["takeover", "jobflow-portal-collect"], ["finish", "jobflow-portal-collect"],
        ["takeover", "jobflow-boss-collect"], ["finish", "jobflow-boss-collect"],
    ]


def test_boss_restart_recovers_verified_checkpoint_with_owner(tmp_path):
    path = tmp_path / "jobs.db"
    with JobFlowDB(path) as db:
        oid, *_ = upsert_source_and_opportunity(db, RawSourceRecord(
            "boss", "test", "https://www.zhipin.com/job_detail/test.html", "Acme", "产品实习生", JD,
            apply_method="boss_chat",
        ))
        db.upsert_material(oid, {"channel_type": "boss", "review_status": "approved", "greeting_text": "您好"})
        db.set_meta("auth.platform:boss", json.dumps({
            "logged_in": True, "auto_greeting_disabled": True, "status": "ready", "last_checked_at": utc_now_iso(),
        }))

        def crashed(_name, config):
            assert db.list_delivery_locks()[0]["state"] == "sending"
            Path(config["_checkpoint_path"]).write_text(json.dumps({
                "batch_id": config["batch_id"],
                "results": [{"opportunity_id": oid, "item_status": "verified_sent"}],
            }), encoding="utf-8")
            raise RuntimeError("simulated parent crash")

        with pytest.raises(RuntimeError, match="simulated parent crash"):
            boss_delivery.deliver_boss_batch(db, M0Config(), [oid], mode_override="auto_send",
                                             confirmed=True, runner=crashed)
        assert db.list_delivery_locks()[0]["state"] == "outcome_unknown"

    with JobFlowDB(path) as db:
        untouched = Mock(side_effect=AssertionError("must not resend"))
        result = boss_delivery.deliver_boss_batch(db, M0Config(), [oid], mode_override="auto_send",
                                                  confirmed=True, runner=untouched)
        assert result["status"] == "no_items"
        assert db.get_application(oid)["external_receipt"] == "verified_sent"
        assert db.list_delivery_locks() == []
