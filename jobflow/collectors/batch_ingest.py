from __future__ import annotations

"""Zero-dependency platform-agnostic AI browser batch ingestion (`m2.generic_batch.v1`).

Covers Moka encrypted portals, recruitment boards (BOSS / Shixiseng /
Nowcoder), and any browser-visible career pages via a strict read-only JSON contract.
"""

from datetime import datetime
import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

from .base import batch_outcome, infer_employment_type, source_fields
from .xhs_ingest import parse_xhs_published_at
from ..jd_format import format_jd
from ..models import (
    CollectorResult,
    RawSourceRecord,
    default_channel_priority,
)
from ..normalize import (
    SHANGHAI_TZ,
    clean_text,
    detect_language,
    detect_outsourcing,
    now_shanghai,
    parse_datetime_iso,
)


GENERIC_BATCH_SCHEMA_VERSION = "m2.generic_batch.v1"

_TRACKING_PARAMS = {
    "spm",
    "from",
    "source",
    "share_id",
    "share_channel",
    "xsec_token",
    "xsec_source",
    "ka",
    "lid",
    "securityid",
    "sessionid",
    "token",
    "access_token",
    "refresh_token",
    "cookie",
    "fbclid",
    "gclid",
}

_PLATFORM_SLUG_RE = re.compile(r"[^a-z0-9_]+")

_EMPLOYMENT_MAP: Dict[str, str] = {
    "实习": "internship",
    "intern": "internship",
    "internship": "internship",
    "校招": "campus",
    "应届": "campus",
    "campus": "campus",
    "社招": "full_time",
    "全职": "full_time",
    "full_time": "full_time",
    "full-time": "full_time",
    "兼职": "part_time",
    "part_time": "part_time",
    "part-time": "part_time",
    "unknown": "unknown",
}


def normalize_platform_slug(raw: Any) -> str:
    """Normalize a source_platform string into a safe channel identifier."""
    s = str(raw or "").strip().lower().replace("-", "_")
    s = _PLATFORM_SLUG_RE.sub("_", s).strip("_")
    return s or "custom"


def strip_tracking_url(url: str) -> str:
    """Strip noisy tracking query parameters while preserving functional job identifiers."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username is not None:
        return ""
    kept: List[Tuple[str, str]] = []
    if parsed.query:
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
            kl = k.strip().lower()
            if kl in _TRACKING_PARAMS or kl.startswith("utm_"):
                continue
            kept.append((k, v))
    clean_query = urllib.parse.urlencode(kept)
    return urllib.parse.urlunsplit((parsed.scheme or "https", parsed.netloc, parsed.path, clean_query, parsed.fragment if parsed.fragment.startswith("/") else ""))


def _ensure_tz(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=SHANGHAI_TZ)


def _resolve_employment_type(raw_val: Any, title: str, jd: str) -> str:
    s = str(raw_val or "").strip().lower()
    if s in _EMPLOYMENT_MAP:
        return _EMPLOYMENT_MAP[s]
    return infer_employment_type(title, s)


def _coerce_tags(val: Any) -> List[str]:
    if not val:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    if isinstance(val, (list, tuple)):
        out: List[str] = []
        for x in val:
            s = str(x or "").strip()
            if s and s not in out:
                out.append(s)
        return out
    return []


def parse_generic_batch_payload(
    payload: Any,
    *,
    reference_now: Optional[datetime] = None,
    preserve_external_ids: bool = False,
) -> CollectorResult:
    """Validate and convert an `m2.generic_batch.v1` JSON payload into a CollectorResult."""
    if not isinstance(payload, dict):
        return CollectorResult(
            channel="batch:custom",
            status="failed",
            records=[],
            error_summary="通用批次 JSON 根节点必须为对象（dict）",
        )

    schema_ver = str(payload.get("schema_version") or "").strip()
    if schema_ver != GENERIC_BATCH_SCHEMA_VERSION:
        return CollectorResult(
            channel="batch:custom",
            status="failed",
            records=[],
            error_summary=f"通用批次 schema_version 必须为 {GENERIC_BATCH_SCHEMA_VERSION}",
            meta={"schema_version": schema_ver},
        )

    platform = normalize_platform_slug(payload.get("source_platform") or payload.get("channel") or "custom")
    run_channel = f"batch:{platform}"

    items_raw = payload.get("items")
    if items_raw is None:
        items_raw = payload.get("jobs")
    if not isinstance(items_raw, list):
        return CollectorResult(
            channel=run_channel,
            status="failed",
            records=[],
            error_summary="通用批次格式无效：items 必须为数组",
        )

    if reference_now is not None:
        ref = _ensure_tz(reference_now)
    else:
        collected_at_raw = payload.get("collected_at")
        parsed_collected = parse_datetime_iso(collected_at_raw) if collected_at_raw else None
        if parsed_collected:
            ref = _ensure_tz(datetime.fromisoformat(parsed_collected.replace("Z", "+00:00")))
        else:
            ref = now_shanghai()

    records: List[RawSourceRecord] = []
    skipped_invalid = 0

    for item in items_raw:
        if not isinstance(item, dict):
            skipped_invalid += 1
            continue

        item_platform = normalize_platform_slug(item.get("source_platform") or item.get("channel") or platform)
        company = clean_text(str(item.get("company_name") or item.get("company") or ""))
        title = clean_text(str(item.get("job_title") or item.get("title") or ""))
        jd_text = str(item.get("clean_full_jd") or item.get("jd") or item.get("description") or "")
        raw_jd = str(item.get("raw_jd") or jd_text)
        clean_jd = format_jd(jd_text)
        if not title and not clean_jd.strip():
            skipped_invalid += 1
            continue

        raw_url = str(item.get("source_url") or item.get("url") or "").strip()
        apply_target = str(item.get("apply_target") or "").strip()
        try:
            source_url = strip_tracking_url(raw_url)
            if raw_url and not source_url:
                raise ValueError("Invalid source URL")
            if apply_target.lower().startswith(("http:", "https:")):
                apply_target = strip_tracking_url(apply_target)
        except ValueError:
            skipped_invalid += 1
            continue
        raw_ext_id = str(item.get("external_id") or item.get("source_external_id") or item.get("id") or "").strip()
        if not raw_ext_id:
            digest = hashlib.sha1(
                f"{item_platform}|{source_url}|{company}|{title}|{clean_text(jd_text)[:160]}".encode("utf-8")
            ).hexdigest()[:12]
            raw_ext_id = f"auto_{digest}"
        source_external_id = (raw_ext_id if preserve_external_ids or ":" in raw_ext_id
                              else f"{item_platform}:{raw_ext_id}")
        if not source_url:
            source_url = f"https://batch.local/{item_platform}/{urllib.parse.quote(raw_ext_id)}"

        city = clean_text(str(item.get("city") or item.get("location") or ""))
        salary_text = clean_text(str(item.get("salary_text") or item.get("salary") or ""))
        attendance_terms = clean_text(str(item.get("attendance_terms") or item.get("attendance") or ""))
        employment_type = _resolve_employment_type(item.get("employment_type"), title, clean_jd)
        language = str(item.get("language") or "").strip().lower() or detect_language(f"{title}\n{clean_jd}")

        pub_raw = item.get("published_at") if item.get("published_at") is not None else item.get("publish_time")
        published_iso = parse_xhs_published_at(pub_raw, ref) if pub_raw is not None else None

        apply_method = str(item.get("apply_method") or ("portal" if item_platform.startswith("official_") else "")).strip().lower()
        apply_target = apply_target or source_url
        apply_requirements = clean_text(str(item.get("naming_rule") or item.get("apply_requirements") or ""))
        extra_evidence = clean_text(str(item.get("extra_evidence") or ""))
        hr_active = clean_text(str(item.get("hr_active") or ""))

        raw_out = str(item.get("outsourcing_level") or "").strip().lower()
        outsourcing = (
            raw_out
            if raw_out in ("clean", "suspected", "confirmed")
            else detect_outsourcing(company, title, clean_jd)
        )

        raw_src_status = str(item.get("source_status") or "open").strip().lower()
        source_status = "closed" if raw_src_status == "closed" or bool(item.get("is_closed")) else "open"

        extra_tags = _coerce_tags(item.get("extra_tags") or item.get("tags"))
        is_urgent = bool(item.get("is_urgent_hint") or item.get("is_urgent") or ("急招" in extra_tags))

        raw_prio = item.get("channel_priority")
        try:
            prio = int(raw_prio) if raw_prio is not None else default_channel_priority(item_platform, apply_method)
        except (ValueError, TypeError, OverflowError):
            skipped_invalid += 1
            continue

        records.append(
            RawSourceRecord(
                channel=item_platform,
                source_external_id=source_external_id,
                source_url=source_url,
                company_name=company or "未知公司",
                job_title=title or "未命名岗位",
                clean_full_jd=clean_jd,
                raw_jd=raw_jd,
                city=city,
                employment_type=employment_type,
                **source_fields(item),
                salary_text=salary_text,
                attendance_terms=attendance_terms,
                language=language,
                published_at=published_iso,
                apply_method=apply_method,
                apply_target=apply_target,
                naming_rule=apply_requirements,
                hr_active=hr_active,
                outsourcing_level=outsourcing,
                extra_evidence=extra_evidence,
                channel_priority=prio,
                source_status=source_status,
                is_urgent_hint=is_urgent,
                extra_tags=extra_tags,
            )
        )

    batch_status, error_summary = batch_outcome(payload, skipped_invalid, len(records))
    if batch_status in ("failed", "skipped_not_installed", "skipped_no_chrome"):
        records = []
    return CollectorResult(
        channel=run_channel,
        status=batch_status,
        records=records,
        error_summary=error_summary,
        meta={
            "schema_version": schema_ver or GENERIC_BATCH_SCHEMA_VERSION,
            "source_platform": platform,
            "reference_now": ref.isoformat(timespec="seconds"),
            "item_count": len(items_raw),
            "parsed_count": len(records),
            "skipped_invalid": skipped_invalid,
            "truncated": bool(payload.get("truncated")),
        },
    )
