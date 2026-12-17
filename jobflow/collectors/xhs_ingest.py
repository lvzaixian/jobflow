from __future__ import annotations

"""Xiaohongshu ego-lite structured batch ingestion, validation, and template generator for M2."""

from datetime import datetime, timedelta
import hashlib
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
import unicodedata
import urllib.parse

from .base import batch_outcome, infer_employment_type, source_fields
from ..db import JobFlowDB, to_json
from ..dedup import ingest_records
from ..jd_format import analyze_xhs_poster_overlap, format_jd
from ..m0 import M0Config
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


XHS_BATCH_SCHEMA_VERSION = "m2.xhs_batch.v1"

_XHS_TRACKING_PARAMS = {
    "xsec_token",
    "xsec_source",
    "source",
    "xhsshare",
    "share_from_user_hidden",
    "appuid",
    "apptime",
    "share_id",
    "share_channel",
    "spm",
    "token",
    "access_token",
    "refresh_token",
    "cookie",
    "sessionid",
}

_XHS_NOTE_PATH_PATTERNS = (
    re.compile(r"/explore/([A-Za-z0-9_-]{6,64})"),
    re.compile(r"/discovery/item/([A-Za-z0-9_-]{6,64})"),
    re.compile(r"/user/profile/[^/]+/([A-Za-z0-9_-]{6,64})"),
)

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_OBFUSCATED_EMAIL_RE = re.compile(
    r"(?:邮箱|投递|发送至|发至|简历发|mail|email)\s*[:：]?\s*"
    r"([A-Za-z0-9._%+-]+)\s*(?:\[at\]|\(at\)|（at）|#|＠)\s*([A-Za-z0-9.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
_REFERRAL_CODE_RE = re.compile(
    r"(?:内推码|推荐码|邀请码|referral\s*code)\s*[:：是为]?\s*([A-Za-z0-9_-]{4,24})",
    re.IGNORECASE,
)
_WECHAT_ID_RE = re.compile(
    r"(?:微信(?:号)?|[vVwW][xX]|WeChat)\s*[:：是为+]?\s*([A-Za-z][A-Za-z0-9_-]{4,24}|\d{6,15})"
)
_WECHAT_CUE_RE = re.compile(r"(?:加微信|加\s*[vVwW][xX]|微信号|微信联系|联系微信)")
_DM_CUE_RE = re.compile(r"(?:私信|后台联系|主页联系|滴滴|滴我|\bdd\b|评论区留言|评论踢)", re.IGNORECASE)
_EXTERNAL_URL_RE = re.compile(r"https?://[^\s<>\"'\]）)]+", re.IGNORECASE)

_APPLY_METHOD_ALIASES: Dict[str, str] = {
    "email": "email",
    "mail": "email",
    "邮箱": "email",
    "referral_code": "referral_code",
    "referral": "referral_code",
    "neitui": "referral_code",
    "内推": "referral_code",
    "内推码": "referral_code",
    "wechat": "wechat",
    "wx": "wechat",
    "vx": "wechat",
    "weixin": "wechat",
    "微信": "wechat",
    "dm": "dm",
    "private_message": "dm",
    "私信": "dm",
    "portal": "portal",
    "link": "portal",
    "url": "portal",
    "官网": "portal",
    "网申": "portal",
}

_CLOSED_BASE_KEYWORDS = (
    "已招满",
    "已招到",
    "岗位已关闭",
    "职位已关闭",
    "已停止招聘",
    "停止招聘",
    "已结束",
    "招满了",
    "招满啦",
    "已关闭",
    "暂缓招聘",
    "hc已满",
    "hc满了",
    "已找到继任",
    "已找到人",
    "已停招",
    "已下架",
    "帖子已删除",
    "已关帖",
)
_CLOSED_DIRECT_KEYWORDS = ("不再招", "不招了")
_NEGATION_PREFIX = r"(?<!未)(?<!没)(?<!没有)(?<!尚未)(?<!还未)(?<!还没)(?<!暂未)(?<!不)"
_CLOSED_PATTERNS = tuple(
    re.compile(f"{_NEGATION_PREFIX}{re.escape(kw)}", re.IGNORECASE) for kw in _CLOSED_BASE_KEYWORDS
) + tuple(re.compile(re.escape(kw), re.IGNORECASE) for kw in _CLOSED_DIRECT_KEYWORDS) + (
    re.compile(rf"{_NEGATION_PREFIX}已关(?=$|[\s。！!，,；;）)】\]])"),
)

_URGENT_KEYWORDS = ("急招", "继任", "尽快到岗", "立刻入职", "马上入职", "速来", "急寻", "急缺", "urgent")
_UNDATED_EXPLICIT_URGENT = ("急招", "继任")

_APPLY_REQ_LINE_RE = re.compile(
    r"(?:邮件标题|邮件主题|简历命名|命名格式|附件命名|备注格式|主题格式|"
    r"email\s+subject|file\s+name|filename\s+format)", re.I,
)


def _ensure_tz(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=SHANGHAI_TZ)
    return dt


def canonicalize_xhs_url(url: str, note_id: str = "") -> Tuple[str, str]:
    """Canonicalize an XHS note URL and extract its note_id, stripping tracking query params.

    Returns (canonical_url, resolved_note_id).
    """
    raw_url = str(url or "").strip()
    explicit_id = str(note_id or "").strip()
    if explicit_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", explicit_id):
        raise ValueError("Invalid XHS note ID")
    extracted_id = ""

    if not raw_url:
        if explicit_id:
            return f"https://www.xiaohongshu.com/explore/{explicit_id}", explicit_id
        return "", ""

    parsed = urllib.parse.urlsplit(raw_url)
    path = parsed.path or ""
    for pat in _XHS_NOTE_PATH_PATTERNS:
        m = pat.search(path)
        if m:
            extracted_id = m.group(1).strip()
            break

    resolved_id = explicit_id or extracted_id

    kept_params: List[Tuple[str, str]] = []
    if parsed.query:
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
            kl = k.strip().lower()
            if kl in _XHS_TRACKING_PARAMS or kl.startswith("utm_"):
                continue
            kept_params.append((k, v))
    clean_query = urllib.parse.urlencode(kept_params)

    if parsed.username is not None or parsed.scheme not in ("", "https", "http"):
        raise ValueError("Invalid XHS note URL")
    host_low = parsed.hostname or ""
    is_xhs_host = host_low == "xiaohongshu.com" or host_low.endswith(".xiaohongshu.com")
    is_xhs_host = is_xhs_host or (not host_low and bool(extracted_id))

    if is_xhs_host and resolved_id:
        base_url = f"https://www.xiaohongshu.com/explore/{resolved_id}"
        canonical = f"{base_url}?{clean_query}" if clean_query else base_url
        return canonical, resolved_id

    if resolved_id and (host_low == "xhslink.com" or host_low.endswith(".xhslink.com")):
        return f"https://www.xiaohongshu.com/explore/{resolved_id}", resolved_id

    canonical = urllib.parse.urlunsplit(
        (parsed.scheme or "https", parsed.netloc, parsed.path, clean_query, parsed.fragment if parsed.fragment.startswith("/") else "")
    )
    return canonical, resolved_id


def parse_xhs_published_at(raw: Any, reference_now: datetime) -> Optional[str]:
    """Parse Xiaohongshu publish/edit timestamps (ISO, relative Chinese, MM-DD, YYYY-MM-DD)."""
    if raw is None:
        return None
    ref = _ensure_tz(reference_now)

    if isinstance(raw, (int, float)):
        return parse_datetime_iso(raw, now=ref)

    s = unicodedata.normalize("NFKC", str(raw)).strip()
    if not s:
        return None

    # Strip common XHS display prefixes & IP location suffixes
    s = re.sub(r"^(?:编辑于|发布于|更新于)\s*", "", s)
    s = re.sub(r"\s*(?:IP属地[:：]?\s*\S+)$", "", s, flags=re.IGNORECASE)
    s = s.strip()
    if not s:
        return None

    # 1. Direct ISO-8601 attempt first (before stripping trailing tokens)
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}", s):
        iso_direct = parse_datetime_iso(s, now=ref)
        if iso_direct:
            return iso_direct

    # 2. Relative Chinese patterns (even with trailing province/city like "3小时前 上海")
    if "刚刚" in s:
        return ref.isoformat(timespec="seconds")

    m_min = re.search(r"(\d+)\s*分钟前", s)
    if m_min:
        return (ref - timedelta(minutes=int(m_min.group(1)))).isoformat(timespec="seconds")

    m_hr = re.search(r"(\d+)\s*小时前", s)
    if m_hr:
        return (ref - timedelta(hours=int(m_hr.group(1)))).isoformat(timespec="seconds")

    m_day = re.search(r"(\d+)\s*[天日]前", s)
    if m_day:
        return (ref - timedelta(days=int(m_day.group(1)))).isoformat(timespec="seconds")

    m_rel_day = re.search(r"(今天|今日|昨天|昨日|前天)(?:\s+(\d{1,2}):(\d{2}))?", s)
    if m_rel_day:
        word = m_rel_day.group(1)
        offset = 0 if word in ("今天", "今日") else (1 if word in ("昨天", "昨日") else 2)
        target = ref - timedelta(days=offset)
        if m_rel_day.group(2) is not None and m_rel_day.group(3) is not None:
            hh, mm = int(m_rel_day.group(2)), int(m_rel_day.group(3))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                target = target.replace(hour=hh, minute=mm, second=0, microsecond=0)
        return target.isoformat(timespec="seconds")

    # 3. YYYY-MM-DD / YYYY/MM/DD / YYYY年MM月DD日 (possibly followed by city)
    m_ymd = re.match(
        r"^(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?(?:[T ](\d{1,2}):(\d{2})(?::(\d{2}))?)?(?:\s+[\u4e00-\u9fff]{2,8})?$",
        s,
    )
    if m_ymd:
        y, mo, d = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        hh = int(m_ymd.group(4) or 0)
        mm = int(m_ymd.group(5) or 0)
        ss = int(m_ymd.group(6) or 0)
        try:
            return datetime(y, mo, d, hh, mm, ss, tzinfo=ref.tzinfo).isoformat(timespec="seconds")
        except ValueError:
            return None

    # 4. MM-DD / MM/DD / MM月DD日 (possibly followed by city)
    m_md = re.match(
        r"^(\d{1,2})[-/月](\d{1,2})日?(?:\s+(\d{1,2}):(\d{2}))?(?:\s+[\u4e00-\u9fff]{2,8})?$",
        s,
    )
    if m_md:
        mo, d = int(m_md.group(1)), int(m_md.group(2))
        hh = int(m_md.group(3) or 0)
        mm = int(m_md.group(4) or 0)
        try:
            cand = datetime(ref.year, mo, d, hh, mm, 0, tzinfo=ref.tzinfo)
            if cand > ref + timedelta(days=1):
                cand = datetime(ref.year - 1, mo, d, hh, mm, 0, tzinfo=ref.tzinfo)
            return cand.isoformat(timespec="seconds")
        except ValueError:
            return None

    return parse_datetime_iso(s, now=ref)


def _extract_email(text: str) -> str:
    m = _EMAIL_RE.search(text)
    if m:
        return m.group(0).strip()
    m_obf = _OBFUSCATED_EMAIL_RE.search(text)
    if m_obf:
        return f"{m_obf.group(1).strip()}@{m_obf.group(2).strip()}"
    return ""


def _extract_referral_code(text: str) -> str:
    m = _REFERRAL_CODE_RE.search(text)
    return m.group(1).strip() if m else ""


def _extract_wechat_id(text: str) -> str:
    m = _WECHAT_ID_RE.search(text)
    return m.group(1).strip() if m else ""


def _extract_portal_url(text: str) -> str:
    for m in _EXTERNAL_URL_RE.finditer(text):
        u = m.group(0).rstrip(".,;。，；）)")
        low = u.lower()
        if "xiaohongshu.com" in low or "xhslink.com" in low:
            continue
        return u
    return ""


def detect_xhs_apply_info(post: Dict[str, Any], combined_text: str) -> Tuple[str, str]:
    """Determine (apply_method, apply_target) from explicit fields or auto-extracted contact cues."""
    norm_text = unicodedata.normalize("NFKC", str(combined_text or ""))

    raw_method = str(post.get("apply_method") or "").strip().lower()
    explicit_method = _APPLY_METHOD_ALIASES.get(raw_method, "")
    explicit_target = str(post.get("apply_target") or "").strip()

    if explicit_method:
        if explicit_target:
            return explicit_method, explicit_target
        if explicit_method == "email":
            return "email", _extract_email(norm_text)
        if explicit_method == "referral_code":
            return "referral_code", _extract_referral_code(norm_text)
        if explicit_method == "wechat":
            return "wechat", _extract_wechat_id(norm_text)
        if explicit_method == "portal":
            return "portal", _extract_portal_url(norm_text)
        return explicit_method, ""

    if explicit_target:
        if _EMAIL_RE.fullmatch(explicit_target):
            return "email", explicit_target
        if explicit_target.lower().startswith(("http://", "https://")):
            return "portal", explicit_target

    email = _extract_email(norm_text)
    if email:
        return "email", email

    ref_code = _extract_referral_code(norm_text)
    if ref_code:
        return "referral_code", ref_code

    wx_id = _extract_wechat_id(norm_text)
    if wx_id:
        return "wechat", wx_id
    if _WECHAT_CUE_RE.search(norm_text):
        return "wechat", ""

    if _DM_CUE_RE.search(norm_text):
        return "dm", explicit_target

    portal_url = _extract_portal_url(norm_text)
    if portal_url:
        return "portal", portal_url

    return "", explicit_target


def _coerce_str_list(val: Any, *, preserve_whitespace: bool = False) -> List[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val if preserve_whitespace else val.strip()] if val.strip() else []
    if isinstance(val, (list, tuple)):
        out: List[str] = []
        for item in val:
            if isinstance(item, dict):
                txt = str(item.get("text") or item.get("content") or item.get("comment") or "")
            else:
                txt = str(item or "")
            if txt.strip():
                out.append(txt if preserve_whitespace else txt.strip())
        return out
    return []


def detect_xhs_closed(combined_text: str, replies: List[str]) -> bool:
    """Detect explicit closure signals in post content or author replies while guarding negations."""
    chunks = [unicodedata.normalize("NFKC", str(combined_text or ""))]
    for r in _coerce_str_list(replies):
        chunks.append(unicodedata.normalize("NFKC", r))

    for chunk in chunks:
        if not chunk:
            continue
        for pat in _CLOSED_PATTERNS:
            if pat.search(chunk):
                return True
    return False


def detect_xhs_urgent(
    title: str,
    combined_text: str,
    published_iso: Optional[str],
    reference_now: datetime,
) -> bool:
    """Detect urgent/successor recruitment posts published within 48h (or undated with explicit 急招/继任)."""
    blob = unicodedata.normalize("NFKC", f"{title or ''}\n{combined_text or ''}")
    blob_low = blob.lower()

    if not any(kw in blob_low for kw in _URGENT_KEYWORDS):
        return False

    if not published_iso:
        return any(kw in blob for kw in _UNDATED_EXPLICIT_URGENT)

    ref = _ensure_tz(reference_now)
    try:
        pub_dt = datetime.fromisoformat(str(published_iso).replace("Z", "+00:00"))
        pub_dt = _ensure_tz(pub_dt)
    except ValueError:
        return any(kw in blob for kw in _UNDATED_EXPLICIT_URGENT)

    age = ref - pub_dt
    return age <= timedelta(hours=48)


def _xhs_channel_priority(apply_method: str) -> int:
    m = (apply_method or "").strip().lower()
    if m in ("email", "referral_code"):
        return 100
    if m in ("dm", "wechat"):
        return 60
    if m == "portal":
        return 40
    return default_channel_priority("xhs", m)


def _resolve_xhs_employment_type(raw_val: Any, title: str, jd: str) -> str:
    s = str(raw_val or "").strip().lower()
    mapping = {
        "实习": "internship",
        "intern": "internship",
        "internship": "internship",
        "校招": "campus",
        "应届": "campus",
        "campus": "campus",
        "社招": "full_time",
        "全职": "full_time",
        "full_time": "full_time",
        "兼职": "part_time",
        "part_time": "part_time",
        "unknown": "unknown",
    }
    if s in mapping:
        return mapping[s]
    return infer_employment_type(title, s)


def _extract_apply_requirements(post: Dict[str, Any], combined_text: str) -> str:
    explicit = str(post.get("naming_rule") or post.get("apply_requirements") or "").strip()
    if explicit:
        return clean_text(explicit)
    matched_lines: List[str] = []
    for line in unicodedata.normalize("NFKC", combined_text).splitlines():
        trimmed = line.strip()
        if trimmed and _APPLY_REQ_LINE_RE.search(trimmed):
            if trimmed not in matched_lines:
                matched_lines.append(trimmed)
    return "；".join(matched_lines[:3])


def _merge_xhs_jd(body_text: str, poster_text: str, pinned_comment: str) -> Dict[str, Any]:
    analysis = analyze_xhs_poster_overlap(body_text, poster_text)
    if pinned_comment and pinned_comment not in body_text:
        merged = analysis["merged_jd"].rstrip()
        analysis["merged_jd"] = format_jd(f"{merged}\n\n【作者置顶评论】\n{pinned_comment}".lstrip("\n"))
    return analysis


def _build_xhs_extra_evidence(
    author_name: str,
    pinned_comment: str,
    author_replies: List[str],
) -> str:
    parts: List[str] = []
    if author_name:
        parts.append(f"作者: {author_name}")
    if pinned_comment:
        parts.append(f"置顶评论: {clean_text(pinned_comment)}")
    if author_replies:
        cleaned_replies = [clean_text(r) for r in author_replies if clean_text(r)]
        if cleaned_replies:
            parts.append("作者回复: " + " | ".join(cleaned_replies))
    return "\n".join(parts)


def parse_xhs_batch_payload(
    payload: Any,
    *,
    reference_now: Optional[datetime] = None,
    poster_texts: Optional[Dict[str, str]] = None,
) -> CollectorResult:
    """Validate and convert an m2.xhs_batch.v1 payload into a CollectorResult."""
    if isinstance(payload, list):
        batch_meta: Dict[str, Any] = {}
        posts_raw: Any = payload
    elif isinstance(payload, dict):
        batch_meta = payload
        schema_ver = str(payload.get("schema_version") or "").strip()
        if schema_ver and schema_ver != XHS_BATCH_SCHEMA_VERSION:
            return CollectorResult(
                channel="xhs",
                status="failed",
                records=[],
                error_summary=f"小红书批次 schema_version 必须为 {XHS_BATCH_SCHEMA_VERSION}",
                meta={"schema_version": schema_ver},
            )
        posts_raw = payload.get("posts")
        if posts_raw is None:
            posts_raw = payload.get("items")
        if posts_raw is None:
            posts_raw = []
    else:
        return CollectorResult(
            channel="xhs",
            status="failed",
            records=[],
            error_summary="小红书批次格式无效：根节点必须为 JSON 对象或数组",
        )

    if not isinstance(posts_raw, list):
        return CollectorResult(
            channel="xhs",
            status="failed",
            records=[],
            error_summary="小红书批次格式无效：posts 必须为数组",
        )

    if reference_now is not None:
        ref = _ensure_tz(reference_now)
    else:
        collected_at_raw = batch_meta.get("collected_at")
        parsed_collected = parse_datetime_iso(collected_at_raw) if collected_at_raw else None
        if parsed_collected:
            ref = _ensure_tz(datetime.fromisoformat(parsed_collected.replace("Z", "+00:00")))
        else:
            ref = now_shanghai()

    records: List[RawSourceRecord] = []
    skipped_invalid = 0
    poster_texts = poster_texts or {}

    for post in posts_raw:
        if not isinstance(post, dict):
            skipped_invalid += 1
            continue

        raw_url = str(post.get("url") or post.get("source_url") or post.get("note_url") or "").strip()
        raw_note_id = str(
            post.get("note_id") or post.get("source_external_id") or post.get("id") or ""
        ).strip()
        try:
            canon_url, note_id = canonicalize_xhs_url(raw_url, raw_note_id)
        except ValueError:
            skipped_invalid += 1
            continue

        post_headline = clean_text(str(post.get("title") or ""))
        title = clean_text(str(post.get("job_title") or post.get("title") or ""))
        company = clean_text(str(post.get("company_name") or post.get("company") or ""))
        body_text = str(post.get("body_text") or post.get("body") or post.get("content") or post.get("jd") or "")
        image_ocr_texts = _coerce_str_list(
            post.get("image_ocr_texts")
            if post.get("image_ocr_texts") is not None
            else (post.get("image_texts") or post.get("ocr_texts")),
            preserve_whitespace=True,
        )
        poster_paths = _coerce_str_list(post.get("poster_paths"))
        poster_keys = [note_id, *poster_paths, *(Path(path).name for path in poster_paths)]
        image_ocr_texts.extend(poster_texts[key] for key in dict.fromkeys(poster_keys) if key and poster_texts.get(key))
        raw_pinned = str(post.get("pinned_comment") or "")
        pinned_comment = raw_pinned.strip()
        author_name = str(post.get("author_name") or post.get("author") or "").strip()
        author_replies = _coerce_str_list(
            post.get("author_replies")
            if post.get("author_replies") is not None
            else post.get("replies")
        )

        poster_text = "\n\n".join(dict.fromkeys(image_ocr_texts))
        analysis = _merge_xhs_jd(body_text, poster_text, pinned_comment)
        clean_full_jd = analysis["merged_jd"]
        raw_jd = "\n\n".join(part for part in (body_text, *image_ocr_texts, raw_pinned) if part)
        combined_parts = [post_headline, title, body_text, poster_text, pinned_comment] + author_replies
        combined_text = "\n".join(p for p in combined_parts if p)
        is_closed = (
            bool(post.get("is_closed"))
            or str(post.get("source_status") or "").strip().lower() == "closed"
            or detect_xhs_closed(combined_text, author_replies)
        )
        if not title and not clean_full_jd.strip() and not (is_closed and note_id):
            skipped_invalid += 1
            continue

        if not note_id:
            digest = hashlib.sha1(
                f"{canon_url}|{company}|{title}|{clean_full_jd[:200]}".encode("utf-8")
            ).hexdigest()[:12]
            note_id = f"xhs_{digest}"
            if not canon_url:
                canon_url = f"https://www.xiaohongshu.com/explore/{note_id}"

        published_iso = parse_xhs_published_at(
            post.get("published_at") or post.get("publish_time") or post.get("published_text"),
            ref,
        )
        apply_method, apply_target = detect_xhs_apply_info(post, combined_text)
        apply_requirements = _extract_apply_requirements(post, format_jd(combined_text))
        raw_evidence = {
            "needs_jd_dedup": analysis["needs_jd_dedup"],
            "overlap_ratio": analysis["overlap_ratio"],
            "incremental_apply_facts": analysis["incremental_apply_facts"],
            "body_text": body_text,
            "poster_text": poster_text,
        }
        if is_closed:
            raw_evidence["closure_reason"] = "xhs_post_closed"
        channel_priority = _xhs_channel_priority(apply_method)

        source_status = "closed" if is_closed else "open"

        is_urgent = (not is_closed) and detect_xhs_urgent(
            f"{post_headline} {title}".strip(), combined_text, published_iso, ref
        )

        extra_tags: List[str] = []
        for t in _coerce_str_list(post.get("extra_tags") or post.get("tags")):
            if t not in extra_tags:
                extra_tags.append(t)
        if is_urgent and "急招" not in extra_tags:
            extra_tags.append("急招")

        raw_outsourcing = str(post.get("outsourcing_level") or "").strip().lower()
        outsourcing_level = (
            raw_outsourcing
            if raw_outsourcing in ("clean", "suspected", "confirmed")
            else detect_outsourcing(company, title, clean_full_jd)
        )

        city = clean_text(str(post.get("city") or post.get("location") or ""))
        salary_text = clean_text(str(post.get("salary_text") or post.get("salary") or ""))
        attendance_terms = clean_text(str(post.get("attendance_terms") or post.get("attendance") or ""))
        employment_type = _resolve_xhs_employment_type(post.get("employment_type"), title, clean_full_jd)
        language = str(post.get("language") or "").strip().lower() or detect_language(
            f"{title}\n{clean_full_jd}"
        )
        extra_evidence = _build_xhs_extra_evidence(author_name, pinned_comment, author_replies)
        if post_headline and post_headline != title:
            headline_line = f"原帖标题: {post_headline}"
            extra_evidence = f"{headline_line}\n{extra_evidence}" if extra_evidence else headline_line

        records.append(
            RawSourceRecord(
                channel="xhs",
                source_external_id=note_id,
                source_url=canon_url,
                company_name=company,
                job_title=title,
                clean_full_jd=clean_full_jd,
                raw_jd=raw_jd,
                city=city,
                employment_type=employment_type,
                **source_fields(post),
                salary_text=salary_text,
                attendance_terms=attendance_terms,
                language=language,
                published_at=published_iso,
                apply_method=apply_method,
                apply_target=apply_target,
                naming_rule=apply_requirements,
                hr_active="",
                hr_active_days=None,
                outsourcing_level=outsourcing_level,
                extra_evidence=extra_evidence,
                channel_priority=channel_priority,
                source_status=source_status,
                is_urgent_hint=is_urgent,
                extra_tags=extra_tags,
                raw_evidence=raw_evidence,
            )
        )

    batch_status, error_summary = batch_outcome(batch_meta, skipped_invalid, len(records))
    if batch_status in ("failed", "skipped_not_installed", "skipped_no_chrome"):
        records = []
    return CollectorResult(
        channel="xhs",
        status=batch_status,
        records=records,
        error_summary=error_summary,
        meta={
            "schema_version": str(batch_meta.get("schema_version") or XHS_BATCH_SCHEMA_VERSION),
            "reference_now": ref.isoformat(timespec="seconds"),
            "post_count": len(posts_raw),
            "parsed_count": len(records),
            "skipped_invalid": skipped_invalid,
            "truncated": bool(batch_meta.get("truncated")),
        },
    )


def export_known_xhs_note_ids(db: JobFlowDB) -> List[str]:
    return sorted(db.known_external_ids(["xhs"])["xhs"])


def ingest_xhs_posts(
    db: JobFlowDB,
    m0: M0Config,
    posts: List[Dict[str, Any]],
    *,
    poster_texts: Optional[Dict[str, str]] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    parsed = parse_xhs_batch_payload(posts, poster_texts=poster_texts)
    # Give closure evidence precedence over an earlier copy of the same post.
    closed = {record.source_external_id: record for record in parsed.records
              if record.source_status == "closed"}
    records = [record for record in parsed.records if record.source_external_id not in closed]
    existing = {}
    if closed:
        rows = db._connection.execute("""
            SELECT s.source_external_id, o.status FROM sources s
            JOIN opportunities o ON o.opportunity_id=s.opportunity_id
            WHERE s.channel='xhs' AND s.source_external_id IN (SELECT value FROM json_each(?))
        """, (to_json(list(closed)),))
        existing = {row["source_external_id"]: row["status"] for row in rows}
    for note_id, record in closed.items():
        if note_id in existing:
            # A short closure notice must not replace the stored title, company, or JD.
            records.append(RawSourceRecord(
                channel="xhs", source_external_id=note_id, source_url="", company_name="",
                job_title="", clean_full_jd="", source_status="closed", skip_detail_refresh=True,
                raw_evidence=record.raw_evidence,
            ))
        elif record.job_title or record.clean_full_jd:
            records.append(record)
    stats = ingest_records(db, records, run_id=run_id, m0_cfg=m0)
    expired = 0
    candidates = [note_id for note_id, status in existing.items() if status == "candidate"]
    if candidates:
        expired = db._connection.execute("""
            SELECT COUNT(DISTINCT o.opportunity_id) FROM sources s
            JOIN opportunities o ON o.opportunity_id=s.opportunity_id
            WHERE s.channel='xhs' AND o.status='expired'
            AND s.source_external_id IN (SELECT value FROM json_each(?))
        """, (to_json(candidates),)).fetchone()[0]
    return {
        **stats,
        "status": parsed.status,
        "error_summary": parsed.error_summary,
        "fetched_count": len({record.source_external_id for record in records}),
        "expired_count": expired,
    }
