#!/usr/bin/env python3
"""Push newly discovered high-fit JobFlow opportunities to a Feishu group bot.

Pure standard library. The JobFlow database is opened read-only. Only the
FEISHU_WEBHOOK value from .local/notify.env is used for outbound delivery;
the webhook URL, cookies, mailbox credentials and private profile fields are
never logged or printed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sqlite3
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / ".local" / "jobflow.db"
DEFAULT_STATE = ROOT / ".local" / "notify_state.json"
DEFAULT_ENV = ROOT / ".local" / "notify.env"
DEFAULT_LOG = ROOT / ".local" / "notify.log"
LIMIT = 10
EXCLUDED_STATUS = ("applied", "ignored", "expired")
TEST_TEXT = "JobFlow 飞书推送链路自检（测试消息）"


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def log_event(log_path: Path, level: str, message: str) -> None:
    """Append a sanitized line; message must never contain secrets."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    line = f"{now_iso()} | {level} | {message}\n"
    fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def load_state(state_path: Path) -> dict[str, Any] | None:
    if not state_path.exists():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("cursor"), str):
            return data
    except (OSError, ValueError):
        pass
    return None


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state["last_run_at"] = now_iso()
    write_private(state_path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def read_webhook(env_path: Path) -> str | None:
    if not env_path.exists():
        return None
    mode = stat.S_IMODE(env_path.stat().st_mode)
    if mode & 0o077:
        raise PermissionError("notify_env_permissions")
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() == "FEISHU_WEBHOOK":
            url = value.strip().strip('"\'')
            if url.startswith(("https://", "http://")) and len(url) > 12:
                return url
    return None


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError("db_missing")
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def max_first_seen(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT MAX(first_seen_at) FROM opportunities").fetchone()
    return str(row[0] or "") if row else ""


def query_new(conn: sqlite3.Connection, cursor: str, limit: int = LIMIT) -> list[dict[str, Any]]:
    rows = conn.execute(
        """WITH ranked_sources AS (
               SELECT opportunity_id, source_url,
                      ROW_NUMBER() OVER (
                          PARTITION BY opportunity_id
                          ORDER BY channel_priority ASC, first_seen_at ASC
                      ) AS rn
               FROM sources
               WHERE source_url != ''
           )
           SELECT o.opportunity_id, o.company_name, o.job_title, o.salary_text,
                  o.city, o.ai_brief, o.composite_rank, o.first_seen_at, rs.source_url
           FROM opportunities o
           LEFT JOIN ranked_sources rs
                  ON rs.opportunity_id = o.opportunity_id AND rs.rn = 1
           WHERE o.first_seen_at > ?
             AND o.admitted = 1
             AND o.ai_fit_level >= 2
             AND o.status NOT IN ('applied', 'ignored', 'expired')
           ORDER BY o.composite_rank DESC, o.first_seen_at DESC, o.opportunity_id ASC
           LIMIT ?""",
        (cursor, limit),
    ).fetchall()
    return [
        {
            "id": oid,
            "company": company or "",
            "title": title or "",
            "salary": salary or "",
            "city": city or "",
            "ai_brief": brief or "",
            "rank": rank,
            "first_seen_at": first_seen or "",
            "link": link or "",
        }
        for oid, company, title, salary, city, brief, rank, first_seen, link in rows
    ]


def query_watermark(conn: sqlite3.Connection, cursor: str) -> str:
    row = conn.execute(
        """SELECT MAX(first_seen_at) FROM opportunities
           WHERE first_seen_at > ?
             AND admitted = 1
             AND ai_fit_level >= 2
             AND status NOT IN ('applied', 'ignored', 'expired')""",
        (cursor,),
    ).fetchone()
    return str(row[0] or "") if row else ""


def format_message(jobs: list[dict[str, Any]]) -> str:
    lines = [f"JobFlow 新增高匹配岗位（{len(jobs)} 条）"]
    for idx, job in enumerate(jobs, 1):
        lines.append(
            f"{idx}. 公司：{job['company']} | 岗位：{job['title']} | "
            f"薪资：{job['salary'] or '面议'} | 城市：{job['city'] or '未标注'}"
        )
        lines.append(f"   链接：{job['link'] or '无'}")
        lines.append(f"   ai_brief：{job['ai_brief'] or '无'}")
    return "\n".join(lines)


def post_text(webhook: str, text: str) -> tuple[bool, str]:
    body = json.dumps({"msg_type": "text", "content": {"text": text}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            code = 0
            raw = resp.read().decode("utf-8", errors="replace")
            if raw:
                try:
                    payload = json.loads(raw)
                    code = payload.get("code", payload.get("StatusCode", 0))
                except ValueError:
                    return False, f"http={resp.status} bad_json"
            if resp.status == 200 and str(code) in ("0", "None"):
                return True, f"http={resp.status} code={code}"
            return False, f"http={resp.status} code={code}"
    except urllib.error.HTTPError as exc:
        return False, f"http={exc.code}"
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return False, "network_or_response_error"


def send_with_retry(webhook: str, text: str) -> tuple[bool, str]:
    ok, detail = post_text(webhook, text)
    if ok:
        return True, detail
    retry_detail = post_text(webhook, text)[1]
    return False, f"attempt1={detail} attempt2={retry_detail}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--env", type=Path, default=DEFAULT_ENV)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG)
    parser.add_argument("--test", action="store_true", help="send a test message to the configured webhook")
    parser.add_argument("--dry-run", action="store_true", help="show new jobs without sending or writing cursor")
    args = parser.parse_args(argv)

    try:
        webhook = read_webhook(args.env)
    except PermissionError:
        log_event(args.log, "ERROR", "notify_env_permissions")
        print("ERROR notify_env_permissions", file=sys.stderr)
        return 2

    if args.test:
        if not webhook:
            log_event(args.log, "ERROR", "webhook_missing")
            print("ERROR webhook_missing", file=sys.stderr)
            return 2
        ok, detail = send_with_retry(webhook, TEST_TEXT)
        if not ok:
            log_event(args.log, "ERROR", f"test_send_failed {detail}")
            print(f"test_send_failed {detail}", file=sys.stderr)
            return 1
        log_event(args.log, "INFO", "test_message_sent")
        print(f"test_message_sent {detail}")
        return 0

    try:
        conn = connect_readonly(args.db)
    except FileNotFoundError:
        log_event(args.log, "ERROR", "db_missing")
        return 2
    try:
        state = load_state(args.state)
        if state is None:
            cursor = max_first_seen(conn)
            if not args.dry_run:
                save_state(args.state, {"cursor": cursor, "last_sent": 0})
                log_event(args.log, "INFO", "cursor_init")
            print(f"cursor_init cursor={cursor or 'empty'}")
            return 0

        cursor = state["cursor"]
        jobs = query_new(conn, cursor, LIMIT)
        if not jobs:
            log_event(args.log, "INFO", "no_new_jobs")
            print("no_new_jobs")
            return 0

        if args.dry_run:
            for job in jobs:
                print(f"{job['id']} | {job['company']} | {job['title']} | {job['first_seen_at']}")
            print(f"unseen={len(jobs)} dry_run=1")
            return 0

        if not webhook:
            log_event(args.log, "ERROR", f"webhook_missing unseen={len(jobs)}")
            print("ERROR webhook_missing", file=sys.stderr)
            return 2

        text = format_message(jobs)
        ok, detail = send_with_retry(webhook, text)
        if not ok:
            log_event(args.log, "ERROR", f"send_failed count={len(jobs)} {detail}")
            print(f"send_failed {detail}", file=sys.stderr)
            return 1

        watermark = query_watermark(conn, cursor) or max(job["first_seen_at"] for job in jobs)
        state["cursor"] = watermark
        state["last_sent"] = len(jobs)
        save_state(args.state, state)
        log_event(args.log, "INFO", f"sent count={len(jobs)} cursor={watermark}")
        print(f"sent count={len(jobs)} cursor={watermark}")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
