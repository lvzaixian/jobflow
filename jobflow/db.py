from __future__ import annotations

"""SQLite persistence and legacy M2 migration."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import random
import re
import sqlite3
import tempfile
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence
import uuid

from .jd_format import clean_xhs_jd, format_jd
from .models import MISSING_JD, VALID_STATUSES
from .normalize import hash_normalized_jd, now_shanghai, utc_now_iso
from .paths import default_db_path, safe_json_loads


SCHEMA_VERSION = 3


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS opportunities (
    opportunity_id    TEXT PRIMARY KEY,
    company_name      TEXT NOT NULL,
    company_norm      TEXT NOT NULL,
    job_title         TEXT NOT NULL,
    title_norm        TEXT NOT NULL,
    city              TEXT NOT NULL DEFAULT '',
    employment_type   TEXT NOT NULL DEFAULT 'unknown',
    salary_text       TEXT NOT NULL DEFAULT '',
    attendance_terms  TEXT NOT NULL DEFAULT '',
    language          TEXT NOT NULL DEFAULT 'zh',
    clean_full_jd     TEXT NOT NULL DEFAULT '',
    jd_hash           TEXT NOT NULL DEFAULT '',
    best_channel_prio INTEGER NOT NULL DEFAULT 10,
    admitted          INTEGER NOT NULL DEFAULT 1,
    filter_stage      TEXT NOT NULL DEFAULT '',
    filter_reason     TEXT NOT NULL DEFAULT '',
    matched_track     TEXT NOT NULL DEFAULT '',
    eval_status       TEXT NOT NULL DEFAULT 'pending',  -- pending|matched|excluded|stale|needs_review
    eval_reason       TEXT NOT NULL DEFAULT '',
    eval_digest       TEXT NOT NULL DEFAULT '',
    ai_fit_level      INTEGER NOT NULL DEFAULT 0,       -- 0..3
    composite_rank    REAL NOT NULL DEFAULT 0.0,
    rank_breakdown    TEXT NOT NULL DEFAULT '{}',
    tags_json         TEXT NOT NULL DEFAULT '[]',
    ai_brief          TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'candidate'
        CHECK(status IN ('candidate','queued','applied','ignored','expired')),
    is_starred        INTEGER NOT NULL DEFAULT 0,
    user_note         TEXT NOT NULL DEFAULT '',
    missing_streak    INTEGER NOT NULL DEFAULT 0,
    earliest_pub_at   TEXT,
    first_seen_at     TEXT NOT NULL,
    last_verified_at  TEXT NOT NULL,
    jd_changed_at     TEXT,
    status_updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    source_id           TEXT PRIMARY KEY,
    opportunity_id      TEXT NOT NULL REFERENCES opportunities(opportunity_id) ON DELETE CASCADE,
    channel             TEXT NOT NULL,
    channel_priority    INTEGER NOT NULL DEFAULT 20,
    source_external_id  TEXT NOT NULL,
    source_url          TEXT NOT NULL DEFAULT '',
    raw_title           TEXT NOT NULL DEFAULT '',
    raw_company         TEXT NOT NULL DEFAULT '',
    clean_full_jd       TEXT NOT NULL DEFAULT '',
    city                TEXT NOT NULL DEFAULT '',
    salary_text         TEXT NOT NULL DEFAULT '',
    attendance_terms    TEXT NOT NULL DEFAULT '',
    language            TEXT NOT NULL DEFAULT '',
    requisition_id      TEXT NOT NULL DEFAULT '',
    requisition_issuer  TEXT NOT NULL DEFAULT '',
    team                TEXT NOT NULL DEFAULT '',
    eligibility         TEXT NOT NULL DEFAULT '',
    employment_type     TEXT NOT NULL DEFAULT 'unknown',
    published_at        TEXT,
    apply_method        TEXT NOT NULL DEFAULT '',       -- email|referral_code|boss_chat|portal|dm|wechat
    apply_target        TEXT NOT NULL DEFAULT '',       -- email address, URL, referral code, etc.
    naming_rule         TEXT NOT NULL DEFAULT '',       -- mapped from old apply_requirements
    hr_active           TEXT NOT NULL DEFAULT '',
    hr_active_days      INTEGER,
    outsourcing_level   TEXT NOT NULL DEFAULT 'clean',
    is_urgent_hint      INTEGER NOT NULL DEFAULT 0,
    raw_evidence_json   TEXT NOT NULL DEFAULT '{}',
    first_seen_at       TEXT NOT NULL,
    last_seen_at        TEXT NOT NULL,
    last_run_id         TEXT,
    last_verified_at    TEXT NOT NULL DEFAULT '',
    raw_jd              TEXT NOT NULL DEFAULT '',
    source_status       TEXT NOT NULL DEFAULT 'open',   -- open|closed
    UNIQUE(channel, source_external_id)
);

CREATE TABLE IF NOT EXISTS materials (
    opportunity_id      TEXT PRIMARY KEY REFERENCES opportunities(opportunity_id) ON DELETE CASCADE,
    channel_type        TEXT NOT NULL CHECK(channel_type IN ('email','boss','portal')),
    resume_pdf_path     TEXT NOT NULL DEFAULT '',
    resume_png_path     TEXT NOT NULL DEFAULT '',
    resume_bundle_dir   TEXT NOT NULL DEFAULT '',
    email_to            TEXT NOT NULL DEFAULT '',
    email_subject       TEXT NOT NULL DEFAULT '',
    email_body          TEXT NOT NULL DEFAULT '',
    attachment_name     TEXT NOT NULL DEFAULT '',
    greeting_text       TEXT NOT NULL DEFAULT '',
    portal_url          TEXT NOT NULL DEFAULT '',
    portal_schema_json  TEXT NOT NULL DEFAULT '{}',
    portal_answers_json TEXT NOT NULL DEFAULT '{}',
    review_status       TEXT NOT NULL DEFAULT 'draft' CHECK(review_status IN ('draft','approved')),
    notes               TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    extra_attachments_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS applications (
    opportunity_id        TEXT PRIMARY KEY REFERENCES opportunities(opportunity_id) ON DELETE CASCADE,
    applied_channel       TEXT NOT NULL,                -- email|boss|portal|zhilian|51job|liepin|other
    applied_at            TEXT NOT NULL,
    resume_snapshot_path  TEXT NOT NULL DEFAULT '',
    content_snapshot_json TEXT NOT NULL DEFAULT '{}',
    stage_note            TEXT NOT NULL DEFAULT '已投',  -- 已投|面试中|已结束 (or free text)
    external_receipt      TEXT NOT NULL DEFAULT '',
    updated_at            TEXT NOT NULL,
    proofs_json           TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS crawl_runs (
    run_id        TEXT PRIMARY KEY,
    channel       TEXT NOT NULL,
    m0_search_hash TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL,                        -- success|partial|shortage|paused_risk|auth_expired|skipped|failed
    fetched_count INTEGER NOT NULL DEFAULT 0,
    new_count     INTEGER NOT NULL DEFAULT 0,
    updated_count INTEGER NOT NULL DEFAULT 0,
    expired_count INTEGER NOT NULL DEFAULT 0,
    pages_checked INTEGER NOT NULL DEFAULT 0,
    stop_reason   TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    meta_json     TEXT NOT NULL DEFAULT '{}',
    started_at    TEXT NOT NULL,
    finished_at   TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_jobflow_company ON opportunities(company_norm);
CREATE INDEX IF NOT EXISTS idx_jobflow_status_rank ON opportunities(status, composite_rank DESC);
CREATE INDEX IF NOT EXISTS idx_jobflow_sources_opp ON sources(opportunity_id);
CREATE INDEX IF NOT EXISTS idx_jobflow_runs_channel ON crawl_runs(channel, started_at DESC);
"""

OPPORTUNITY_LIST_COLUMNS = """
    opportunity_id, company_name, company_norm, job_title, title_norm, city, employment_type,
    salary_text, attendance_terms, language, jd_hash, best_channel_prio, admitted, filter_stage,
    filter_reason, matched_track, eval_status, eval_reason, eval_digest, ai_fit_level,
    composite_rank, rank_breakdown, tags_json, ai_brief, status, is_starred, user_note,
    missing_streak, earliest_pub_at, first_seen_at, last_verified_at, jd_changed_at, status_updated_at
"""
SOURCE_LIST_COLUMNS = """
    source_id, opportunity_id, channel, channel_priority, source_external_id, source_url,
    raw_title, raw_company, city, salary_text, attendance_terms, language, requisition_id,
    requisition_issuer, team, eligibility, employment_type, published_at, apply_method,
    apply_target, naming_rule, hr_active, hr_active_days, outsourcing_level, is_urgent_hint,
    first_seen_at, last_seen_at, last_run_id, last_verified_at, source_status
"""
RUN_SUMMARY_COLUMNS = (
    "run_id", "channel", "status", "fetched_count", "new_count", "updated_count",
    "expired_count", "pages_checked", "stop_reason", "error_summary", "started_at", "finished_at",
)


def is_sqlite_busy(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", 0) or 0
    message = str(exc).lower()
    # SQLite primary result codes BUSY (5) and LOCKED (6). Python 3.9 lacks these constants.
    return ((code & 0xFF) in (5, 6)
            or message.startswith(("database is locked", "database is busy",
                                   "database table is locked", "database schema is locked")))


JSON_COLUMNS = {
    "tags_json": "tags",
    "rank_breakdown": "rank_breakdown",
    "raw_evidence_json": "raw_evidence",
    "portal_schema_json": "portal_schema",
    "portal_answers_json": "portal_answers",
    "extra_attachments_json": "extra_attachments",
    "content_snapshot_json": "content_snapshot",
    "proofs_json": "proofs",
    "meta_json": "meta",
}
_LIST_JSON_COLUMNS = {"tags_json", "extra_attachments_json", "proofs_json"}


def to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _json_value(raw: Any, default: Any) -> Any:
    value = safe_json_loads(raw, default)
    return value if isinstance(value, type(default)) else default


def safe_ats_summary(row: dict) -> dict:
    reasons = {"parsed_empty", "mismatch_detected", "unchecked_existing_upload", "manual_section_present",
               "max_length_exceeded"}

    def entries(key):
        items = row.get(key)
        if not isinstance(items, list):
            return []
        return [{"field_id": item["field_id"], "reason": item["reason"]}
                for item in items if isinstance(item, dict)
                and isinstance(item.get("field_id"), str)
                and re.fullmatch(r"f[1-9][0-9]*|resume|optional_sections", item["field_id"])
                and isinstance(item.get("reason"), str) and item["reason"] in reasons]

    return {"read_back_diff": entries("read_back_diff"), "warnings": entries("warnings"),
            "unchecked_attachment": row.get("unchecked_attachment", True) is not False}


def _safe_portal_proof(proof):
    if not isinstance(proof, dict) or proof.get("kind") not in ("portal_prefill", "portal_readback"):
        return proof
    allowed = ("proof_id", "kind", "channel", "label", "captured_at", "relative_path", "sha256", "media_type")
    meta = proof.get("meta")
    sanitized = {key: proof[key] for key in allowed if key in proof}
    if isinstance(meta, dict):
        sanitized["meta"] = safe_ats_summary(meta)
    return sanitized


def _row_dict(row: sqlite3.Row | Dict[str, Any]) -> Dict[str, Any]:
    data = dict(row)
    for column, name in JSON_COLUMNS.items():
        if column in data:
            data[name] = _json_value(data[column], [] if column in _LIST_JSON_COLUMNS else {})
    if "proofs" in data:
        proofs = [_safe_portal_proof(proof) for proof in data["proofs"]]
        data.update(proofs=proofs, proofs_json=to_json(proofs))
    if "applied_channel" in data and not data.get("proofs") and data.get("external_receipt"):
        data["proofs"] = [{
            "proof_id": "legacy_receipt", "kind": "legacy_receipt",
            "channel": data["applied_channel"], "label": "历史回执",
            "captured_at": data["applied_at"], "meta": {"receipt": data["external_receipt"]},
        }]
    return data


def _upsert(con: sqlite3.Connection, table: str, key: str, data: Dict[str, Any]) -> None:
    # Identifiers come from schema columns or local literals. Values are always bound.
    columns = ",".join(data)
    marks = ",".join("?" for _ in data)
    updates = ",".join(f"{name}=excluded.{name}" for name in data if name != key)
    condition = " WHERE opportunities.status!='applied'" if table == "opportunities" else ""
    con.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks}) "
                f"ON CONFLICT({key}) DO UPDATE SET {updates}{condition}", tuple(data.values()))


class JobFlowDB:
    default_busy_timeout_ms = 15_000

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path is not None else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(self.db_path, timeout=self.default_busy_timeout_ms / 1000)
        self._connection.row_factory = sqlite3.Row
        try:
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.execute("PRAGMA synchronous=NORMAL")
            if self._connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                self._connection.execute("PRAGMA journal_mode=WAL").fetchone()
            self.init_schema()
        except BaseException:
            self.close()
            raise

    def init_schema(self) -> None:
        con = self._connection
        version = con.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ValueError(f"Unsupported JobFlow database version: {version}")
        if version == SCHEMA_VERSION:
            has_meta = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
            if has_meta and self.get_meta("schema_version") == str(SCHEMA_VERSION):
                return
        with self.write_transaction() as con:
            # Recheck after taking the writer lock in case another process migrated first.
            version = con.execute("PRAGMA user_version").fetchone()[0]
            existing = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "decisions" in existing or ("opportunities" in existing and "meta" not in existing):
                raise ValueError("Use migrate_from_legacy_m2 with a separate JobFlow database")
            meta_version = self.get_meta("schema_version") if "meta" in existing else ""
            if version > SCHEMA_VERSION or meta_version not in ("", "2", str(SCHEMA_VERSION)):
                raise ValueError(f"Unsupported JobFlow database version: {meta_version or version}")
            if version == SCHEMA_VERSION and meta_version == str(SCHEMA_VERSION):
                return
            current_version = int(meta_version) if meta_version else version
            if (0 < current_version < SCHEMA_VERSION and str(self.db_path) != ":memory:"
                    and self.db_path.exists()
                    and ("meta" not in existing or self.get_meta("demo_seed") != "1")):
                self._backup_before_upgrade()

            for statement in (SCHEMA_SQL + INDEX_SQL).split(";"):
                if statement.strip():
                    con.execute(statement)
            for table, additions in {
                "sources": {"last_verified_at": "''", "raw_jd": "''"},
                "materials": {"extra_attachments_json": "'[]'"},
                "applications": {"proofs_json": "'[]'"},
            }.items():
                columns = {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
                for name, default in additions.items():
                    if name not in columns:
                        con.execute(f"ALTER TABLE {table} ADD COLUMN {name} TEXT NOT NULL DEFAULT {default}")
            now = utc_now_iso()
            defaults = {
                "last_full_m0_hash": "",
                "last_full_run_at": "",
                "adoption_history_json": "[]",
                "auto_pipeline_hint_dismissed": "0",
            }
            con.executemany("INSERT OR IGNORE INTO meta VALUES (?, ?, ?)",
                            ((key, value, now) for key, value in defaults.items()))
            con.execute("""
                INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """, (str(SCHEMA_VERSION), now))
            con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _backup_before_upgrade(self) -> None:
        directory = self.db_path.parent / "backups"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        prefix = f"jobflow-pre-v{SCHEMA_VERSION}-"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        destination = directory / f"{prefix}{stamp}.db"
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
        try:
            if os.name == "posix":
                temporary.chmod(0o600)
            # A separate reader can back up the committed v2 snapshot while this connection
            # holds the writer lock. Using the transaction's connection would block backup().
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=self.default_busy_timeout_ms / 1000)) as source:
                with closing(sqlite3.connect(temporary)) as snapshot:
                    source.backup(snapshot)
                    snapshot.execute("PRAGMA journal_mode=DELETE").fetchone()
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
        for older in sorted(directory.glob(f"{prefix}*.db"), reverse=True)[5:]:
            older.unlink(missing_ok=True)

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> JobFlowDB:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @contextmanager
    def write_transaction(
        self, *, max_attempts: int = 3, busy_timeout_ms: Optional[int] = None,
    ) -> Iterator[sqlite3.Connection]:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        con = self._connection
        if busy_timeout_ms is not None:
            previous_timeout = con.execute("PRAGMA busy_timeout").fetchone()[0]
            con.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        try:
            with con:
                for attempt in range(max_attempts):
                    try:
                        con.execute("BEGIN IMMEDIATE")
                        break
                    except sqlite3.OperationalError as exc:
                        if not is_sqlite_busy(exc) or attempt == max_attempts - 1:
                            raise
                        base = min(0.25, 0.05 * 2**attempt)
                        time.sleep(random.uniform(base, min(0.25, 2 * base)))
                yield con
        finally:
            if busy_timeout_ms is not None:
                con.execute(f"PRAGMA busy_timeout={previous_timeout}")

    def get_meta(self, key: str, default: str = "") -> str:
        row = self._connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        if key == "schema_version" and value != str(SCHEMA_VERSION):
            raise ValueError("Unsupported JobFlow database version")
        with self.write_transaction() as con:
            _upsert(con, "meta", "key", {"key": key, "value": value, "updated_at": utc_now_iso()})

    def get_opportunity(self, opportunity_id: str) -> Optional[Dict[str, Any]]:
        row = self._connection.execute(
            "SELECT * FROM opportunities WHERE opportunity_id=?", (opportunity_id,)
        ).fetchone()
        return _row_dict(row) if row else None

    def get_sources_for_opportunity(self, opportunity_id: str) -> List[Dict[str, Any]]:
        rows = self._connection.execute(
            "SELECT * FROM sources WHERE opportunity_id=? ORDER BY channel_priority DESC, source_id",
            (opportunity_id,),
        )
        return [_row_dict(row) for row in rows]

    def get_sources_for_opportunities(
        self, opportunity_ids: Sequence[str], *, include_raw: bool = True,
    ) -> Dict[str, List[Dict[str, Any]]]:
        result: Dict[str, List[Dict[str, Any]]] = {oid: [] for oid in opportunity_ids}
        ids = list(result)
        columns = "*" if include_raw else SOURCE_LIST_COLUMNS
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = self._connection.execute(f"""
                SELECT {columns} FROM sources WHERE opportunity_id IN ({marks})
                ORDER BY opportunity_id, channel_priority DESC, source_id
            """, chunk)
            for row in rows:
                result[row["opportunity_id"]].append(_row_dict(row))
        return result

    def get_known_source_ids(
        self, channel: str, *, require_complete_jd: bool = False, min_jd_len: int = 80,
    ) -> set[str]:
        rows = self._connection.execute("""
            SELECT source_external_id, clean_full_jd FROM sources WHERE channel=? AND source_status='open'
        """, (channel,))
        if not require_complete_jd:
            return {row["source_external_id"] for row in rows}
        return {
            row["source_external_id"] for row in rows
            if (jd := row["clean_full_jd"].strip()) and jd != MISSING_JD
            and len(jd) >= min_jd_len
        }

    def list_opportunities(
        self, *, status: Optional[str] = None, statuses: Optional[List[str]] = None,
        channel: Optional[str] = None, city: Optional[str] = None, track: Optional[str] = None,
        search: Optional[str] = None, only_admitted: bool = True, limit: int = 200, offset: int = 0,
        only_admitted_candidates: bool = False, opportunity_ids: Optional[Sequence[str]] = None,
        include_full_jd: bool = True,
    ) -> List[Dict[str, Any]]:
        where, args = [], []
        if only_admitted:
            where.append("o.admitted=1")
        if only_admitted_candidates:
            where.append("(o.status != 'candidate' OR o.admitted = 1)")
        if status is not None:
            where.append("o.status=?")
            args.append(status)
        if statuses is not None:
            where.append("o.status IN (SELECT value FROM json_each(?))")
            args.append(to_json(statuses))
        if channel is not None:
            where.append("EXISTS (SELECT 1 FROM sources s WHERE s.opportunity_id=o.opportunity_id AND s.channel=?)")
            args.append(channel)
        if city is not None:
            where.append("instr(',' || replace(o.city, '，', ',') || ',', ',' || ? || ',')>0")
            args.append(city)
        if track is not None:
            where.append("o.matched_track=? COLLATE NOCASE")
            args.append(track)
        if search is not None:
            where.append("instr(lower(o.company_name || ' ' || o.job_title || ' ' || o.clean_full_jd),lower(?))>0")
            args.append(search.strip())
        predicate = " AND ".join(where) or "1"
        columns = "o.*" if include_full_jd else OPPORTUNITY_LIST_COLUMNS
        order = "o.is_starred DESC, o.composite_rank DESC, o.first_seen_at DESC, o.opportunity_id"
        limit, offset = max(0, limit), max(0, offset)
        if opportunity_ids is None:
            rows = self._connection.execute(f"""
                SELECT {columns} FROM opportunities o WHERE {predicate}
                ORDER BY {order} LIMIT ? OFFSET ?
            """, (*args, limit, offset))
            return [_row_dict(row) for row in rows]

        ids = list(dict.fromkeys(opportunity_ids))
        matches = []
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            matches.extend(self._connection.execute(f"""
                SELECT {columns} FROM opportunities o
                WHERE o.opportunity_id IN ({marks}) AND {predicate}
            """, (*chunk, *args)))
        matches.sort(key=lambda row: row["opportunity_id"])
        matches.sort(key=lambda row: (row["is_starred"], row["composite_rank"], row["first_seen_at"]),
                     reverse=True)
        return [_row_dict(row) for row in matches[offset:offset + limit]]

    def get_opportunity_jds(self, opportunity_ids: Sequence[str]) -> Dict[str, tuple[str, str]]:
        result = {}
        for start in range(0, len(opportunity_ids), 500):
            chunk = opportunity_ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            result.update((row["opportunity_id"], (row["jd_hash"], row["clean_full_jd"]))
                          for row in self._connection.execute(f"""
                              SELECT opportunity_id, jd_hash, clean_full_jd FROM opportunities
                              WHERE opportunity_id IN ({marks})
                          """, chunk))
        return result

    def set_status(self, opportunity_id: str, new_status: str, *, force: bool = False) -> bool:
        if new_status not in VALID_STATUSES:
            raise ValueError("Invalid opportunity status")
        with self.write_transaction() as con:
            cursor = con.execute("""
                UPDATE opportunities SET status=?, status_updated_at=?
                WHERE opportunity_id=? AND status!=? AND (status!='applied' OR ?)
            """, (new_status, utc_now_iso(), opportunity_id, new_status, force))
            return cursor.rowcount > 0

    def bulk_set_status(self, opportunity_ids: List[str], new_status: str) -> Dict[str, int]:
        if new_status not in VALID_STATUSES:
            raise ValueError("Invalid opportunity status")
        ids = list(dict.fromkeys(opportunity_ids))
        with self.write_transaction() as con:
            cursor = con.execute("""
                UPDATE opportunities SET status=?, status_updated_at=?
                WHERE opportunity_id IN (SELECT value FROM json_each(?))
                    AND status NOT IN ('applied', ?)
            """, (new_status, utc_now_iso(), to_json(ids), new_status))
            return {"updated": cursor.rowcount, "skipped": len(ids) - cursor.rowcount}

    def toggle_star(self, opportunity_id: str, starred: Optional[bool] = None) -> bool:
        with self.write_transaction() as con:
            con.execute("UPDATE opportunities SET is_starred=COALESCE(?, NOT is_starred) WHERE opportunity_id=?",
                        (starred, opportunity_id))
            row = con.execute("SELECT is_starred FROM opportunities WHERE opportunity_id=?", (opportunity_id,)).fetchone()
            return bool(row and row[0])

    def set_user_note(self, opportunity_id: str, note: str) -> None:
        with self.write_transaction() as con:
            con.execute("UPDATE opportunities SET user_note=? WHERE opportunity_id=?", (note, opportunity_id))

    def known_external_ids(self, channels: Optional[List[str]] = None) -> Dict[str, set]:
        result = {channel: set() for channel in channels or []}
        for row in self._connection.execute("""
            SELECT channel, source_external_id FROM sources
            WHERE ? IS NULL OR channel IN (SELECT value FROM json_each(?))
        """, (None if channels is None else 1, to_json(channels))):
            result.setdefault(row["channel"], set()).add(row["source_external_id"])
        return result

    def mark_missing_and_expire(
        self, *, seen_opportunity_ids: set, channel_prefix: Optional[str] = None,
        missing_runs_to_expire: int = 3, freshness_max_days: Optional[int] = 21,
        freshness_requires_streak: bool = False,
    ) -> int:
        if missing_runs_to_expire < 1:
            raise ValueError("missing_runs_to_expire must be positive")
        now = now_shanghai()
        cutoff = None
        if not freshness_requires_streak and freshness_max_days is not None:
            cutoff = now - timedelta(days=freshness_max_days)
        with self.write_transaction() as con:
            # A scoped scan cannot mark a live opportunity missing on behalf of another channel.
            where = """
                status='candidate' AND (? IS NULL OR (
                    EXISTS (SELECT 1 FROM sources s WHERE s.opportunity_id=o.opportunity_id
                            AND substr(s.channel,1,length(?))=?)
                    AND NOT EXISTS (SELECT 1 FROM sources s WHERE s.opportunity_id=o.opportunity_id
                            AND s.source_status='open' AND substr(s.channel,1,length(?))!=?)
                ))
            """
            scope = (channel_prefix,) * 5
            seen = to_json(list(seen_opportunity_ids))
            con.execute(f"""UPDATE opportunities AS o SET missing_streak=0 WHERE {where}
                         AND opportunity_id IN (SELECT value FROM json_each(?))""", (*scope, seen))
            # Execute the scan as a single update so streak and status advance together.
            cursor = con.execute(f"""
                UPDATE opportunities AS o SET missing_streak=missing_streak+1,
                    status='expired', status_updated_at=?
                WHERE {where} AND opportunity_id NOT IN (SELECT value FROM json_each(?))
                AND (missing_streak+1>=? OR julianday(last_verified_at)<julianday(?))
            """, (utc_now_iso(now), *scope, seen, missing_runs_to_expire,
                  cutoff.isoformat() if cutoff is not None else None))
            expired = cursor.rowcount
            con.execute(f"""UPDATE opportunities AS o SET missing_streak=missing_streak+1 WHERE {where}
                         AND opportunity_id NOT IN (SELECT value FROM json_each(?))""", (*scope, seen))
            return expired

    def export_pending_eval(self, limit: int = 80) -> List[Dict[str, Any]]:
        rows = self._connection.execute("""
            SELECT * FROM opportunities WHERE admitted=1 AND status IN ('candidate','queued')
                AND eval_status IN ('pending','stale') AND trim(clean_full_jd)!=''
            ORDER BY is_starred DESC, composite_rank DESC, first_seen_at DESC, opportunity_id LIMIT ?
        """, (max(0, limit),))
        pending = [_row_dict(row) for row in rows]
        sources = self.get_sources_for_opportunities([row["opportunity_id"] for row in pending])
        for row in pending:
            attached = sources[row["opportunity_id"]]
            row["source_eligibility"] = list(dict.fromkeys(s["eligibility"] for s in attached if s["eligibility"]))
            row["apply_methods"] = list(dict.fromkeys(s["apply_method"] for s in attached if s["apply_method"]))
            flagged = [source["raw_evidence"] for source in attached
                       if source["raw_evidence"].get("needs_jd_dedup") is True]
            row["needs_jd_dedup"] = bool(flagged)
            if flagged:
                row["body_snippet"] = flagged[0].get("body_text", "")[:600]
                row["poster_snippet"] = flagged[0].get("poster_text", "")[:600]
        return pending

    def apply_eval_results(self, results: List[Dict[str, Any]], m0_search_hash: str, *, m0=None) -> Dict[str, Any]:
        from .dedup import load_opportunity
        from .ranker import compute_composite_rank

        if isinstance(results, dict):
            if results.get("m0_search_hash", m0_search_hash) != m0_search_hash:
                results = []
            else:
                results = results.get("results", results.get("opportunities", []))
        objective = {"直招邮箱", "内推", "急招", "可能外包", "信息待补"}
        placeholders = {"待AI评估", "评估已失效", "待核"}
        evaluated_ids = []
        updated = excluded = skipped_applied = 0
        seen = set()
        with self.write_transaction() as con:
            for item in results:
                if not isinstance(item, dict) or not isinstance(item.get("opportunity_id"), str):
                    continue
                oid = item["opportunity_id"]
                if oid in seen:
                    continue
                seen.add(oid)
                row = self.get_opportunity(oid)
                if not row:
                    continue
                if row["status"] == "applied":
                    skipped_applied += 1
                    continue
                if (row["status"] not in ("candidate", "queued") or row["filter_stage"] == "L1_rule"
                        or not row["clean_full_jd"].strip()
                        or item.get("jd_hash", row["jd_hash"]) != row["jd_hash"]
                        or item.get("m0_search_hash", m0_search_hash) != m0_search_hash):
                    continue
                fit = item.get("ai_fit_level", 0)
                admitted = item.get("admitted")
                state = item.get("eval_status") or (
                    "excluded" if admitted is False else "matched" if fit else "needs_review"
                )
                if state == "conflict":
                    state = "excluded"
                if (type(fit) is not int or not 0 <= fit <= 3
                        or state not in ("matched", "excluded", "needs_review")
                        or (state == "matched" and not fit)):
                    continue
                if admitted is not None and (type(admitted) is not bool or admitted != (state != "excluded")):
                    continue
                reason = item.get("eval_reason", item.get("filter_reason", ""))
                brief = item.get("ai_brief", "")
                track = item.get("matched_track", "")
                tags = item.get("tags", item.get("extra_tags", []))
                if (not all(isinstance(value, str) for value in (reason, brief, track))
                        or not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags)):
                    continue
                explicit = "tags" in item or "extra_tags" in item
                tags = [tag for tag in row["tags"] if not explicit or tag in objective] + tags
                tags = [tag for tag in tags if tag not in placeholders]
                if state == "needs_review":
                    tags.append("待核")
                if item.get("hard_conflict_flag") is True:
                    tags.append("硬条件存疑")
                fit = fit if state == "matched" else 0
                rank = item.get("composite_rank")
                breakdown = item.get("rank_breakdown", row["rank_breakdown"])
                if (not isinstance(breakdown, dict)
                        or any(not isinstance(key, str) or not _finite_number(value)
                               for key, value in breakdown.items())
                        or (rank is not None and not _finite_number(rank))):
                    continue
                if rank is None and m0 is not None:
                    raw = con.execute("SELECT * FROM opportunities WHERE opportunity_id=?", (oid,)).fetchone()
                    opportunity = load_opportunity(con, raw)
                    opportunity.ai_fit_level = fit
                    opportunity.matched_track = track if state == "matched" else ""
                    rank, breakdown = compute_composite_rank(opportunity, opportunity.sources, m0, tags)
                if rank is None:
                    previous_semantic = row["rank_breakdown"].get("ai_semantic")
                    if not _finite_number(previous_semantic):
                        previous_semantic = row["ai_fit_level"] * 30
                    rank = row["composite_rank"] - previous_semantic + fit * 30
                    risk_delta = 10 * (("硬条件存疑" in row["tags"]) - ("硬条件存疑" in tags))
                    if risk_delta:
                        breakdown = {**breakdown, "risk_penalty": breakdown.get("risk_penalty", 0) + risk_delta}
                        rank += risk_delta
                breakdown = dict(breakdown)
                breakdown["ai_semantic"] = float(fit * 30)
                merged_jd = item.get("merged_jd")
                jd, jd_hash = row["clean_full_jd"], row["jd_hash"]
                if isinstance(merged_jd, str) and merged_jd.strip():
                    jd = format_jd(merged_jd)
                    jd_hash = hash_normalized_jd(jd)
                con.execute("""
                    UPDATE opportunities SET admitted=?, filter_stage=?, filter_reason=?, matched_track=?,
                        eval_status=?, eval_reason=?, eval_digest=?, ai_fit_level=?, ai_brief=?, tags_json=?,
                        composite_rank=?, rank_breakdown=?, clean_full_jd=?, jd_hash=?
                    WHERE opportunity_id=? AND status IN ('candidate','queued')
                """, (state != "excluded", "L2_ai" if state == "excluded" else "",
                      reason if state == "excluded" else "", track if state == "matched" else "",
                      state, reason, m0_search_hash, fit, brief, to_json(list(dict.fromkeys(tags))),
                      round(rank, 2), to_json(breakdown), jd, jd_hash, oid))
                evaluated_ids.append(oid)
                updated += 1
                excluded += int(state == "excluded")
        return {"updated": updated, "rejected": excluded, "skipped": len(results) - updated,
                "skipped_applied_count": skipped_applied, "evaluated_ids": evaluated_ids}

    def _require_material_editable(self, opportunity_id: str) -> None:
        if any(intent["state"] in ("sending", "outcome_unknown")
               for _, _, _, intent in self._delivery_locks(opportunity_id)):
            raise ValueError("投递正在进行或结果待核对，请等待或运行 m4 reconcile 后再修改材料")

    def upsert_material(self, opportunity_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        with self.write_transaction() as con:
            self._require_material_editable(opportunity_id)
            previous = con.execute(
                "SELECT * FROM materials WHERE opportunity_id=?", (opportunity_id,)
            ).fetchone()
            now = utc_now_iso()
            columns = {row["name"] for row in con.execute("PRAGMA table_info(materials)")}
            values = {key: value for key, value in data.items()
                      if key in columns - {"opportunity_id", "created_at", "updated_at"}}
            for column in ("portal_schema_json", "portal_answers_json", "extra_attachments_json"):
                name = JSON_COLUMNS[column]
                if column not in values and name in data:
                    values[column] = to_json(data[name])
                if column in values:
                    raw = values[column]
                    invalid = object()
                    decoded = safe_json_loads(raw, invalid) if isinstance(raw, str) else raw
                    if column == "extra_attachments_json" and decoded is None:
                        decoded = []
                    if decoded is invalid or (column == "extra_attachments_json" and not isinstance(decoded, list)):
                        raise ValueError(f"Invalid JSON value for {column}")
                    values[column] = to_json(decoded)
            saved = dict(previous) if previous else {"opportunity_id": opportunity_id, "created_at": now}
            saved.update(values, updated_at=now)
            _upsert(con, "materials", "opportunity_id", saved)
            return _row_dict(con.execute(
                "SELECT * FROM materials WHERE opportunity_id=?", (opportunity_id,)
            ).fetchone())

    def get_material(self, opportunity_id: str) -> Optional[Dict[str, Any]]:
        row = self._connection.execute(
            "SELECT * FROM materials WHERE opportunity_id=?", (opportunity_id,)
        ).fetchone()
        return _row_dict(row) if row else None

    def list_materials(self, *, review_status: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self._connection.execute("""
            SELECT * FROM materials WHERE ? IS NULL OR review_status=? ORDER BY updated_at DESC, opportunity_id
        """, (review_status, review_status))
        return [_row_dict(row) for row in rows]

    def set_material_review_status(self, opportunity_id: str, review_status: str) -> bool:
        if review_status not in ("approved", "draft"):
            raise ValueError("Invalid material review status")
        with self.write_transaction() as con:
            self._require_material_editable(opportunity_id)
            return con.execute("UPDATE materials SET review_status=?, updated_at=? WHERE opportunity_id=?",
                               (review_status, utc_now_iso(), opportunity_id)).rowcount > 0

    def record_application(
        self, opportunity_id: str, *, applied_channel: str, resume_snapshot_path: str = "",
        content_snapshot: Optional[Dict[str, Any]] = None, stage_note: str = "已投",
        external_receipt: str = "", proofs: list[dict] | None = None,
    ) -> Dict[str, Any]:
        with self.write_transaction() as con:
            return self._record_application(con, opportunity_id, applied_channel=applied_channel,
                                            resume_snapshot_path=resume_snapshot_path,
                                            content_snapshot=content_snapshot, stage_note=stage_note,
                                            external_receipt=external_receipt, proofs=proofs)

    def _record_application(
        self, con, opportunity_id, *, applied_channel, resume_snapshot_path="", content_snapshot=None,
        stage_note="已投", external_receipt="", proofs=None,
    ):
        now = utc_now_iso()
        previous = con.execute(
            "SELECT * FROM applications WHERE opportunity_id=?", (opportunity_id,)
        ).fetchone()
        snapshot = to_json(content_snapshot) if content_snapshot is not None else (
            previous["content_snapshot_json"] if previous else "{}"
        )
        data = {
            "opportunity_id": opportunity_id, "applied_channel": applied_channel,
            "applied_at": previous["applied_at"] if previous else now,
            "resume_snapshot_path": resume_snapshot_path or (previous["resume_snapshot_path"] if previous else ""),
            "content_snapshot_json": snapshot,
            "stage_note": previous["stage_note"] if previous and stage_note == "已投" else stage_note,
            "external_receipt": external_receipt or (previous["external_receipt"] if previous else ""),
            "proofs_json": to_json([_safe_portal_proof(proof) for proof in proofs]) if proofs is not None else (
                previous["proofs_json"] if previous else "[]"
            ),
            "updated_at": now,
        }
        _upsert(con, "applications", "opportunity_id", data)
        con.execute("""UPDATE opportunities SET status='applied', status_updated_at=?
                       WHERE opportunity_id=? AND status!='applied'""", (now, opportunity_id))
        return _row_dict(data)

    def get_application(self, opportunity_id: str) -> Optional[Dict[str, Any]]:
        row = self._connection.execute(
            "SELECT * FROM applications WHERE opportunity_id=?", (opportunity_id,),
        ).fetchone()
        return _row_dict(row) if row else None

    def _delivery_locks(self, opportunity_id=None):
        prefixes = ("delivery.inflight", "boss.delivery_unknown", "delivery.draft")
        if opportunity_id is None:
            rows = self._connection.execute("""
                SELECT key, value, updated_at FROM meta
                WHERE key GLOB 'delivery.inflight:*' OR key GLOB 'boss.delivery_unknown:*'
                   OR key GLOB 'delivery.draft:*' ORDER BY key
            """)
        else:
            rows = self._connection.execute(
                "SELECT key, value, updated_at FROM meta WHERE key IN (?, ?, ?)",
                tuple(f"{prefix}:{opportunity_id}" for prefix in prefixes),
            )
        for row in rows:
            if not row["value"]:
                continue
            prefix, oid = row["key"].split(":", 1)
            raw = safe_json_loads(row["value"], {})
            intent = dict(raw) if isinstance(raw, dict) else {}
            if prefix == "boss.delivery_unknown":
                intent.update(channel="boss", state="outcome_unknown")
            elif prefix == "delivery.draft":
                intent.setdefault("channel", "email")
                intent.setdefault("state", "draft_saved")
            state = intent.get("state")
            if state not in ("sending", "outcome_unknown", "handoff", "draft_saved", "manual"):
                intent["state"] = "outcome_unknown"
            yield row["key"], oid, row["updated_at"], intent

    def list_delivery_locks(self) -> list[dict]:
        return [
            {"opportunity_id": oid, "channel": intent.get("channel")
             if intent.get("channel") in ("email", "boss", "portal") else "other",
             "state": intent["state"], "updated_at": updated_at,
             "batch_id": intent.get("batch_id") if isinstance(intent.get("batch_id"), str) else "",
             "message_id_present": bool(intent.get("message_id"))}
            for _, oid, updated_at, intent in self._delivery_locks()
        ]

    def company_active_application_counts(self) -> dict[str, int]:
        return dict(self._connection.execute("""
            SELECT o.company_norm, count(*) FROM applications a JOIN opportunities o USING (opportunity_id)
            WHERE lower(trim(a.stage_note)) NOT IN
                ('closed','rejected','withdrawn','已关闭','已拒绝','未通过','已结束','已终止','已撤回','已婉拒')
            GROUP BY o.company_norm
        """))

    def _record_attested(self, con, oid, channel, previous, proofs, *, note="", external_receipt=""):
        material = self.get_material(oid) if previous is None else None
        if material and material["channel_type"] != channel:
            material = None
        keys = {"email": ("email_to", "email_subject", "email_body", "attachment_name"),
                "boss": ("greeting_text",), "portal": ("portal_url", "portal_answers")}
        snapshot = {key: material[key] for key in keys[channel]} if material else None
        if material and material.get("resume_png_path"):
            snapshot["resume_png_path"] = material["resume_png_path"]
        combined = list(previous["proofs"]) if previous else []
        ids = {proof.get("proof_id") for proof in combined if isinstance(proof, dict)}
        for proof in proofs:
            if not isinstance(proof, dict):
                raise ValueError("投递证明格式无效")
            proof_id = proof.get("proof_id")
            if proof_id and proof_id in ids:
                continue
            combined.append(proof)
            if proof_id:
                ids.add(proof_id)
        return self._record_application(con, oid, applied_channel=channel,
                                        resume_snapshot_path=material["resume_pdf_path"] if material else "",
                                        content_snapshot=snapshot, proofs=combined, stage_note=note or "已投",
                                        external_receipt=external_receipt)

    def manual_record_application(
        self, opportunity_id: str, *, channel: str, note: str = "", extra_proofs: list[dict] | None = None,
        source: str = "cli", external_receipt: str = "", allowed_states: tuple[str, ...] = ("handoff", "draft_saved", "manual"),
    ) -> dict:
        oid = opportunity_id
        manual_channels = ("zhilian", "51job", "liepin", "shixiseng", "other", "manual", "wechat", "dm", "referral_code")
        if channel not in ("email", "boss", "portal", *manual_channels):
            raise ValueError("无效的投递渠道")
        with self.write_transaction() as con:
            if not self.get_opportunity(oid):
                raise ValueError("岗位不存在")
            locks = list(self._delivery_locks(oid))
            if any(intent["state"] in ("sending", "outcome_unknown") for _, _, _, intent in locks):
                raise ValueError("自动投递正在进行或结果待核对，请等待或运行 m4 reconcile")
            matching = [(key, intent) for key, _, _, intent in locks if intent.get("channel") == channel]
            if any(intent["state"] not in allowed_states for _, intent in matching):
                raise ValueError("登记状态与当前投递锁不匹配")
            previous = self.get_application(oid)
            if previous and previous["applied_channel"] != channel:
                raise ValueError("登记渠道与现有投递记录不匹配")
            portal_key = f"portal.prefill_proof:{oid}"
            prefill = safe_json_loads(self.get_meta(portal_key), {}) if channel == "portal" else {}
            handoff = "handoff" in allowed_states and channel == "portal" and (
                prefill or self.get_meta(f"portal.prefill_page:{oid}")
            )
            if not (previous or matching or handoff or (channel in manual_channels and "manual" in allowed_states)):
                if locks:
                    raise ValueError("登记渠道与当前投递锁不匹配")
                raise ValueError("当前渠道没有可登记的人工交接或草稿")
            proofs = list(extra_proofs or [])
            if isinstance(prefill, dict) and prefill.get("proof_id"):
                proofs.append(_safe_portal_proof({**prefill, "kind": "portal_prefill", "channel": "portal"}))
            readback_key = f"portal.prefill_readback:{oid}"
            readback = safe_json_loads(self.get_meta(readback_key), {}) if channel == "portal" else {}
            if isinstance(readback, dict) and readback:
                safe_summary = safe_ats_summary(readback)
                proof_digest = uuid.uuid5(uuid.NAMESPACE_URL, to_json([oid, safe_summary])).hex
                proofs.append({"proof_id": f"readback-{proof_digest}", "kind": "portal_readback",
                               "channel": "portal", "meta": safe_summary, "captured_at": utc_now_iso()})
            if not previous or note:
                proofs.append({"proof_id": f"manual-{channel}-{uuid.uuid4().hex}", "kind": "manual_attestation",
                               "channel": channel, "captured_at": utc_now_iso(), "meta": {"source": source, "note": note}})
            saved = self._record_attested(con, oid, channel, previous, proofs, note=note,
                                          external_receipt=external_receipt)
            keys = [(key,) for key, _ in matching]
            if readback:
                keys.append((readback_key,))
            if isinstance(prefill, dict) and prefill.get("proof_id"):
                keys.append((portal_key,))
            con.executemany("DELETE FROM meta WHERE key=?", keys)
            return saved

    def reconcile_delivery_lock(
        self, opportunity_id: str, *, outcome: str, note: str = "", extra_proofs: list[dict] | None = None,
    ) -> dict:
        if outcome not in ("sent", "retry"):
            raise ValueError("对账结果须为 sent 或 retry")
        oid = opportunity_id
        with self.write_transaction() as con:
            locks = list(self._delivery_locks(oid))
            if any(intent["state"] == "sending" for _, _, _, intent in locks):
                raise ValueError("自动投递正在进行，请等待批次结束再对账")
            unknown = [(key, intent) for key, _, _, intent in locks if intent["state"] == "outcome_unknown"]
            if not unknown or not self.get_opportunity(oid):
                raise ValueError("没有待核对的投递锁")
            channels = {intent.get("channel") for _, intent in unknown}
            if len(channels) != 1 or not channels <= {"email", "boss", "portal"}:
                raise ValueError("待核对的投递锁渠道不明确")
            channel = channels.pop()
            previous = self.get_application(oid)
            if previous and previous["applied_channel"] != channel:
                raise ValueError("待核对渠道与现有投递记录不匹配")
            now = utc_now_iso()
            correlation = {"outcome": outcome, "note": note, "channel": channel, "confirmed_at": now,
                           "intents": [intent for _, intent in unknown]}
            _upsert(con, "meta", "key", {"key": f"delivery.reconciled:{oid}:{uuid.uuid4().hex}",
                                         "value": to_json(correlation), "updated_at": now})
            if outcome == "sent":
                attestation = {"proof_id": f"reconciled-{uuid.uuid4().hex}", "kind": "manual_attestation",
                               "channel": channel, "captured_at": now,
                               "meta": {"note": note, "message_id": next(
                                   (intent["message_id"] for _, intent in unknown if intent.get("message_id")), ""
                               )}}
                saved = self._record_attested(con, oid, channel, previous, [*(extra_proofs or []), attestation])
            else:
                if channel == "boss" and not previous:
                    quota_days = {intent["quota_day"] for _, intent in unknown
                                  if isinstance(intent.get("quota_day"), str)
                                  and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", intent["quota_day"])}
                    for day in quota_days:
                        usage_key = f"safety.usage:boss:{day}"
                        usage = _json_value(self.get_meta(usage_key), {})
                        if type(usage.get("sends")) is int and usage["sends"] > 0:
                            usage["sends"] -= 1
                            _upsert(con, "meta", "key", {"key": usage_key, "value": to_json(usage), "updated_at": now})
                saved = {"opportunity_id": oid, "status": "applied" if previous else "retry_cleared"}
            con.executemany("DELETE FROM meta WHERE key=?", [(key,) for key, _ in unknown])
            return saved

    def pending_material_counts(self) -> Dict[str, int]:
        counts = {"draft": 0, "approved": 0}
        counts.update(self._connection.execute("""
            SELECT m.review_status, count(*)
            FROM materials m JOIN opportunities o USING (opportunity_id)
            WHERE o.status != 'applied' GROUP BY m.review_status
        """))
        return counts

    def list_applications(self) -> List[Dict[str, Any]]:
        rows = self._connection.execute("SELECT * FROM applications ORDER BY applied_at DESC, opportunity_id")
        return [_row_dict(row) for row in rows]

    def append_application_proof(self, opportunity_id: str, proof: dict) -> bool:
        with self.write_transaction() as con:
            # The opportunity ID is the primary key of the application ledger.
            row = con.execute("SELECT proofs_json FROM applications WHERE opportunity_id=?",
                              (opportunity_id,)).fetchone()
            if row is None:
                return False
            proofs = _json_value(row["proofs_json"], [])
            proofs.append(_safe_portal_proof(proof))
            con.execute("UPDATE applications SET proofs_json=?, updated_at=? WHERE opportunity_id=?",
                        (to_json(proofs), utc_now_iso(), opportunity_id))
            return True

    def update_application_stage(self, opportunity_id: str, stage_note: str) -> bool:
        with self.write_transaction() as con:
            return con.execute("UPDATE applications SET stage_note=?, updated_at=? WHERE opportunity_id=?",
                               (stage_note, utc_now_iso(), opportunity_id)).rowcount > 0

    def start_crawl_run(self, channel: str, m0_search_hash: str = "") -> str:
        run_id = f"run_{uuid.uuid4().hex}"
        with self.write_transaction() as con:
            con.execute("""
                INSERT INTO crawl_runs(run_id, channel, m0_search_hash, status, started_at)
                VALUES (?, ?, ?, 'running', ?)
            """, (run_id, channel, m0_search_hash, utc_now_iso()))
        return run_id

    def finish_crawl_run(
        self, run_id: str, *, status: str, fetched_count: int = 0, new_count: int = 0,
        updated_count: int = 0, expired_count: int = 0, pages_checked: int = 0, stop_reason: str = "",
        error_summary: str = "", meta: Optional[Dict[str, Any]] = None,
    ) -> None:
        with self.write_transaction() as con:
            con.execute("""
                UPDATE crawl_runs SET status=?, fetched_count=?, new_count=?, updated_count=?, expired_count=?,
                    pages_checked=?, stop_reason=?, error_summary=?, meta_json=?, finished_at=? WHERE run_id=?
            """, (status, fetched_count, new_count, updated_count, expired_count, pages_checked, stop_reason,
                  error_summary, to_json(meta or {}), utc_now_iso(), run_id))

    def cleanup_stale_running_crawls(self, max_age_minutes: int = 30) -> int:
        now = now_shanghai()
        cutoff = now - timedelta(minutes=max_age_minutes)
        with self.write_transaction() as con:
            return con.execute("""
                UPDATE crawl_runs SET status='failed', stop_reason='interrupted', finished_at=?
                WHERE status='running' AND julianday(started_at)<julianday(?)
            """, (utc_now_iso(now), utc_now_iso(cutoff))).rowcount

    def latest_runs_by_channel(self, *, include_meta: bool = True) -> Dict[str, Dict[str, Any]]:
        columns = "r.*" if include_meta else ", ".join(f"r.{key}" for key in RUN_SUMMARY_COLUMNS)
        rows = self._connection.execute(f"""
            SELECT {columns} FROM (SELECT DISTINCT channel FROM crawl_runs) channels
            JOIN crawl_runs r ON r.rowid = (
                SELECT rowid FROM crawl_runs WHERE channel = channels.channel
                ORDER BY started_at DESC, rowid DESC LIMIT 1
            )
            ORDER BY r.started_at DESC, r.rowid DESC
        """)
        return {row["channel"]: _row_dict(row) for row in rows}

    def dashboard_summary(
        self, current_m0_hash: str, workflow_cfg: Dict[str, Any], *, include_run_meta: bool = True,
    ) -> Dict[str, Any]:
        counts = {status: 0 for status in sorted(VALID_STATUSES)}
        rows = self._connection.execute("""
            SELECT status, count(*) AS n FROM opportunities
            WHERE status!='candidate' OR admitted=1 GROUP BY status
        """)
        counts.update((row["status"], row["n"]) for row in rows)
        materials = {"draft": 0, "approved": 0}
        materials.update(self._connection.execute("SELECT review_status, count(*) FROM materials GROUP BY review_status"))
        adopted = _json_value(self.get_meta("adoption_history_json"), [])
        last_hash = self.get_meta("last_full_m0_hash")
        return {
            "counts": counts,
            "materials": materials,
            "application_count": self._connection.execute("SELECT count(*) FROM applications").fetchone()[0],
            "latest_runs_by_channel": (self.latest_runs_by_channel() if include_run_meta
                                       else self.latest_runs_by_channel(include_meta=False)),
            "m0_changed": current_m0_hash != last_hash,
            "current_m0_hash": current_m0_hash,
            "last_full_m0_hash": last_hash,
            "last_full_run_at": self.get_meta("last_full_run_at"),
            "adoption_history": adopted,
            "auto_pipeline_hint_dismissed": self.get_meta("auto_pipeline_hint_dismissed", "0") == "1",
            "workflow": dict(workflow_cfg),
        }

    def batch_record_verifications(self, outcomes: Sequence[Dict[str, Any]]) -> Dict[str, int]:
        counts = {"still_open": 0, "newly_closed": 0, "uncertain": 0, "expired": 0}
        checked = {}
        with self.write_transaction() as con:
            for outcome in outcomes:
                status = outcome["status"]
                if status not in ("still_open", "newly_closed", "uncertain"):
                    raise ValueError(f"Invalid verification status: {status}")
                source_id, oid = outcome["source_id"], outcome["opportunity_id"]
                stamp = outcome["verified_at"]
                source = con.execute("""
                    SELECT raw_evidence_json FROM sources WHERE source_id=? AND opportunity_id=?
                """, (source_id, oid)).fetchone()
                if source is None:
                    continue
                con.execute("UPDATE sources SET last_verified_at=? WHERE source_id=?", (stamp, source_id))
                if status == "newly_closed":
                    evidence = _json_value(source["raw_evidence_json"], {})
                    if outcome.get("reason"):
                        evidence["closure_reason"] = outcome["reason"]
                    con.execute("""
                        UPDATE sources SET source_status='closed', raw_evidence_json=? WHERE source_id=?
                    """, (to_json(evidence), source_id))
                elif status == "still_open":
                    con.execute("""
                        UPDATE opportunities SET last_verified_at=? WHERE opportunity_id=?
                        AND (last_verified_at='' OR julianday(last_verified_at)<=julianday(?))
                    """, (stamp, oid, stamp))
                counts[status] += 1
                checked[oid] = stamp
            for oid, stamp in checked.items():
                counts["expired"] += con.execute("""
                    UPDATE opportunities SET status='expired', status_updated_at=?
                    WHERE opportunity_id=? AND status='candidate'
                    AND NOT EXISTS (SELECT 1 FROM sources WHERE opportunity_id=? AND source_status='open')
                """, (stamp, oid, oid)).rowcount
        return counts

    def batch_mark_contacted(
        self, opportunity_ids: Sequence[str], *, channel: str = "boss", note: str = "已在 BOSS 沟通",
    ) -> int:
        now = utc_now_iso()
        ids = to_json(list(opportunity_ids))
        with self.write_transaction() as con:
            con.execute("""
                INSERT INTO applications (opportunity_id, applied_channel, applied_at, stage_note, updated_at)
                SELECT opportunity_id, ?, ?, ?, ? FROM opportunities
                WHERE status!='applied' AND opportunity_id IN (SELECT value FROM json_each(?))
                ON CONFLICT(opportunity_id) DO NOTHING
            """, (channel, now, note, now, ids))
            return con.execute("""
                UPDATE opportunities SET status='applied', status_updated_at=?
                WHERE status!='applied' AND opportunity_id IN (SELECT value FROM json_each(?))
            """, (now, ids)).rowcount

    def repair_orphan_sources(self) -> Dict[str, int]:
        with self.write_transaction() as con:
            removed = con.execute("""
                DELETE FROM sources WHERE opportunity_id NOT IN (SELECT opportunity_id FROM opportunities)
            """).rowcount
            violations = sum(1 for _ in con.execute("PRAGMA foreign_key_check"))
        return {"removed_orphans": removed, "fk_violations_after": violations}

    def backfill_formatted_jds(self) -> Dict[str, int]:
        sources = opportunities = xhs_cleaned = 0
        xhs_opportunity_ids = set()
        with self.write_transaction() as con:
            for row in con.execute("SELECT source_id, opportunity_id, channel, raw_jd, clean_full_jd FROM sources"):
                original = row["clean_full_jd"]
                is_xhs = row["channel"] == "xhs" or "[图片文字" in original or "【海报" in original
                if is_xhs:
                    xhs_opportunity_ids.add(row["opportunity_id"])
                clean = clean_xhs_jd(original) if is_xhs else format_jd(original)
                raw = row["raw_jd"] or original
                if (raw, clean) != (row["raw_jd"], original):
                    con.execute("UPDATE sources SET raw_jd=?, clean_full_jd=? WHERE source_id=?",
                                (raw, clean, row["source_id"]))
                    sources += 1
                    xhs_cleaned += int(is_xhs and clean != original)
            for row in con.execute("SELECT opportunity_id, clean_full_jd FROM opportunities"):
                original = row["clean_full_jd"]
                is_xhs = row["opportunity_id"] in xhs_opportunity_ids or "[图片文字" in original or "【海报" in original
                clean = clean_xhs_jd(original) if is_xhs else format_jd(original)
                if clean != original:
                    con.execute("UPDATE opportunities SET clean_full_jd=?, jd_hash=? WHERE opportunity_id=?",
                                (clean, hash_normalized_jd(clean), row["opportunity_id"]))
                    opportunities += 1
                    xhs_cleaned += int(is_xhs)
        return {"sources_updated": sources, "opportunities_updated": opportunities, "xhs_cleaned": xhs_cleaned}

    def mark_source_closed(self, source_id: str, *, reason: str = "") -> bool:
        with self.write_transaction() as con:
            row = con.execute("SELECT * FROM sources WHERE source_id=?", (source_id,)).fetchone()
            if not row or row["source_status"] == "closed":
                return False
            evidence = _json_value(row["raw_evidence_json"], {})
            if reason:
                evidence["closure_reason"] = reason
            now = utc_now_iso()
            con.execute("UPDATE sources SET source_status='closed', raw_evidence_json=?, last_verified_at=? WHERE source_id=?",
                        (to_json(evidence), now, source_id))
            con.execute("UPDATE opportunities SET last_verified_at=? WHERE opportunity_id=?",
                        (now, row["opportunity_id"]))
            con.execute("""
                UPDATE opportunities SET status='expired', status_updated_at=?
                WHERE opportunity_id=? AND status='candidate'
                AND NOT EXISTS (SELECT 1 FROM sources WHERE opportunity_id=? AND source_status='open')
            """, (now, row["opportunity_id"], row["opportunity_id"]))
            return True

    def refresh_source_verified(self, source_id: str) -> bool:
        with self.write_transaction() as con:
            row = con.execute("SELECT opportunity_id FROM sources WHERE source_id=? AND source_status='open'",
                              (source_id,)).fetchone()
            if not row:
                return False
            now = utc_now_iso()
            con.execute("UPDATE sources SET last_seen_at=?, last_verified_at=? WHERE source_id=?", (now, now, source_id))
            con.execute("UPDATE opportunities SET last_verified_at=? WHERE opportunity_id=?",
                        (now, row["opportunity_id"]))
            return True


def _read_legacy_rows(con: sqlite3.Connection, table: str) -> Iterator[Dict[str, Any]]:
    for row in con.execute(f"SELECT * FROM {table}"):
        yield dict(row)


def _insert_migrated(
    con: sqlite3.Connection, table: str, columns: set, data: Dict[str, Any],
) -> None:
    keys = [name for name in data if name in columns]
    marks = ",".join("?" for _ in keys)
    con.execute(f"INSERT INTO {table} ({','.join(keys)}) VALUES ({marks})",
                tuple(data[name] for name in keys))


def _copy_legacy(legacy: sqlite3.Connection, target: JobFlowDB) -> Dict[str, int]:
    """Copy the legacy snapshot as one transaction. Identity collisions abort the copy."""
    tables = {row[0] for row in legacy.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    required = {"opportunities", "sources", "decisions", "crawl_runs"}
    if not required.issubset(tables):
        raise ValueError("The source is missing legacy M2 tables")
    decisions = {row["opportunity_id"]: row for row in _read_legacy_rows(legacy, "decisions")}
    status_map = {"shortlisted": "queued", "ignored": "ignored"}
    counts = {table: 0 for table in sorted(required)}
    counts["decisions"] = len(decisions)
    with target.write_transaction() as con:
        columns = {table: {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}
                   for table in ("opportunities", "sources", "crawl_runs")}
        for row in _read_legacy_rows(legacy, "opportunities"):
            oid = row["opportunity_id"]
            decision = decisions.pop(oid, {})
            choice = decision.get("user_decision")
            status = "expired" if row.get("active_status") == "closed" else status_map.get(choice, "candidate")
            extra = {key: value for key, value in row.items() if key not in columns["opportunities"]}
            row.update(status=status, is_starred=decision.get("is_starred", 0),
                       user_note=decision.get("user_note", ""),
                       status_updated_at=decision.get("decided_at") or row.get("last_verified_at")
                       or row["first_seen_at"])
            _insert_migrated(con, "opportunities", columns["opportunities"], row)
            if decision:
                extra["decision"] = decision
            if extra:
                con.execute("INSERT INTO meta VALUES (?, ?, ?)",
                            (f"legacy_m2.opportunity:{oid}", to_json(extra), row["status_updated_at"]))
            counts["opportunities"] += 1
        if decisions:
            raise ValueError("Legacy decisions reference missing opportunities")

        for row in _read_legacy_rows(legacy, "sources"):
            extra = {key: value for key, value in row.items() if key not in columns["sources"]}
            evidence = _json_value(row.get("raw_evidence_json"), {})
            if extra:
                evidence["legacy_m2"] = extra
            if "extra_evidence" in extra:
                evidence.setdefault("extra_evidence", extra["extra_evidence"])
            if extra.get("extra_tags_json"):
                evidence.setdefault("extra_tags", _json_value(extra["extra_tags_json"], []))
            if "employment_type_raw" in extra:
                evidence.setdefault("employment_type_raw", extra["employment_type_raw"])
            row.update(naming_rule=row.get("apply_requirements", row.get("naming_rule", "")),
                       raw_evidence_json=to_json(evidence))
            _insert_migrated(con, "sources", columns["sources"], row)
            counts["sources"] += 1

        for row in _read_legacy_rows(legacy, "crawl_runs"):
            extra = {key: value for key, value in row.items() if key not in columns["crawl_runs"]}
            meta = _json_value(row.get("meta_json"), {})
            status = row["status"]
            if status.startswith("skipped_"):
                extra["status"] = status
                status = "skipped"
            if extra:
                # A legacy payload may already use this key. Preserve it with the legacy columns.
                if "legacy_m2" in meta:
                    extra["meta_legacy_m2"] = meta["legacy_m2"]
                meta["legacy_m2"] = extra
            promoted = {key: meta[key] for key, expected_type in (
                ("m0_search_hash", str), ("pages_checked", int), ("expired_count", int), ("stop_reason", str),
            ) if key not in row and type(meta.get(key)) is expected_type}
            row.update(status=status, new_count=row.get("new_opp_count", row.get("new_count", 0)),
                       meta_json=to_json(meta), **promoted)
            _insert_migrated(con, "crawl_runs", columns["crawl_runs"], row)
            counts["crawl_runs"] += 1
    return counts


def migrate_from_legacy_m2(
    legacy_db_path: Path, target_db_path: Path, *, backup_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    legacy_path = Path(legacy_db_path).expanduser().resolve(strict=True)
    target_path = Path(target_db_path).expanduser().resolve()
    if legacy_path == target_path or (target_path.exists() and target_path.samefile(legacy_path)):
        raise ValueError("Migration requires a separate target database")

    backup_path = None
    # SQLite's online backup API captures committed pages even when the source has a live WAL.
    with closing(sqlite3.connect(legacy_path.as_uri() + "?mode=ro", uri=True, timeout=5)) as legacy:
        if backup_dir is not None:
            directory = Path(backup_dir).expanduser().resolve()
            directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(prefix="legacy-m2-", suffix=".db", dir=directory,
                                             delete=False) as backup_file:
                backup_path = Path(backup_file.name)
        with closing(sqlite3.connect(backup_path or ":memory:")) as snapshot:
            try:
                legacy.backup(snapshot)
                if backup_path is not None:
                    snapshot.execute("PRAGMA journal_mode=DELETE").fetchone()
            except BaseException:
                if backup_path is not None:
                    backup_path.unlink(missing_ok=True)
                raise
            snapshot.row_factory = sqlite3.Row
            with JobFlowDB(target_path) as target:
                counts = _copy_legacy(snapshot, target)
    return {**counts, "backup_path": str(backup_path) if backup_path is not None else None}
