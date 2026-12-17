from __future__ import annotations

"""Text normalization, entity canonicalization, date/salary/HR parsers for M2."""

from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple
import unicodedata


SHANGHAI_TZ = timezone(timedelta(hours=8))

COMPANY_ALIASES: Dict[str, str] = {
    "bytedance": "字节跳动",
    "字节跳动": "字节跳动",
    "字节": "字节跳动",
    "抖音集团": "字节跳动",
    "nio": "蔚来",
    "蔚来": "蔚来",
    "蔚来汽车": "蔚来",
    "上海蔚来": "蔚来",
    "上海蔚来汽车": "蔚来",
    "nio蔚来": "蔚来",
    "蔚来nio": "蔚来",
    "nvidia": "英伟达",
    "英伟达": "英伟达",
    "英伟达中国": "英伟达",
    "xiaohongshu": "小红书",
    "小红书": "小红书",
    "行吟信息": "小红书",
    "meituan": "美团",
    "美团": "美团",
    "三快": "美团",
    "baidu": "百度",
    "百度": "百度",
    "bilibili": "哔哩哔哩",
    "b站": "哔哩哔哩",
    "哔哩哔哩": "哔哩哔哩",
    "tencent": "腾讯",
    "腾讯": "腾讯",
    "mihoyo": "米哈游",
    "米哈游": "米哈游",
    "kuaishou": "快手",
    "快手": "快手",
    "xpeng": "小鹏",
    "小鹏": "小鹏",
    "小鹏汽车": "小鹏",
    "dewu": "得物",
    "得物": "得物",
    "得物app": "得物",
    "insta360": "影石",
    "影石": "影石",
    "影石insta360": "影石",
    "影石创新": "影石",
    "bambulab": "拓竹",
    "bambu lab": "拓竹",
    "拓竹": "拓竹",
    "拓竹科技": "拓竹",
    "amazon": "亚马逊",
    "亚马逊": "亚马逊",
    "亚马逊中国": "亚马逊",
    "aws": "亚马逊",
    "minimax": "minimax",
    "稀宇科技": "minimax",
    "intel": "intel",
    "英特尔": "intel",
    "intel中国": "intel",
    "adobe": "adobe",
    "adobe中国": "adobe",
    "ebay": "ebay",
    "ebay中国": "ebay",
    "salesforce": "salesforce",
    "salesforce中国": "salesforce",
    "pingcap": "pingcap",
    "平凯星辰": "pingcap",
    "vertexlab": "vertexlab",
    "springbrand": "springbrand",
    "soloco": "soloco",
    "taptap": "taptap",
    "心动网络": "taptap",
}

_ALIAS_PREFIXES = sorted(((alias, canon) for alias, canon in COMPANY_ALIASES.items() if len(alias) >= 3),
                         key=lambda pair: -len(pair[0]))

COMPANY_SUFFIX_RE = re.compile(
    r"(?:（[^）]*）|\([^)]*\)|"
    r"股份有限公司|有限责任公司|网络科技有限公司|信息科技有限公司|电子科技有限公司|"
    r"科技有限公司|信息技术有限公司|技术有限公司|有限公司|集团|中国区|中国|"
    r"\binc\.?|\bcorp\.?|\bltd\.?|\bco\.?)$",
    re.IGNORECASE,
)

CITY_ALIASES: Dict[str, str] = {
    "shanghai": "上海",
    "上海": "上海",
    "上海市": "上海",
    "beijing": "北京",
    "北京": "北京",
    "北京市": "北京",
    "shenzhen": "深圳",
    "深圳": "深圳",
    "深圳市": "深圳",
    "hangzhou": "杭州",
    "杭州": "杭州",
    "杭州市": "杭州",
    "guangzhou": "广州",
    "广州": "广州",
    "广州市": "广州",
    "suzhou": "苏州",
    "苏州": "苏州",
    "苏州市": "苏州",
    "nanjing": "南京",
    "南京": "南京",
    "南京市": "南京",
    "chengdu": "成都",
    "成都": "成都",
    "成都市": "成都",
    "wuhan": "武汉",
    "武汉": "武汉",
    "xian": "西安",
    "xi'an": "西安",
    "西安": "西安",
    "chongqing": "重庆",
    "重庆": "重庆",
    "tianjin": "天津",
    "天津": "天津",
    "hefei": "合肥",
    "合肥": "合肥",
    "hong kong": "香港",
    "hongkong": "香港",
    "香港": "香港",
    "singapore": "新加坡",
    "新加坡": "新加坡",
    "remote": "远程",
    "virtual": "远程",
    "virtual china": "远程",
    "远程": "远程",
    "线上": "远程",
    "不限": "远程",
    "全国": "远程",
}

KNOWN_CN_CITIES = (
    "上海", "北京", "深圳", "杭州", "广州", "苏州", "南京", "成都", "武汉", "西安",
    "重庆", "天津", "合肥", "厦门", "宁波", "无锡", "珠海", "香港", "新加坡",
)

WATERMARK_RE = re.compile(r"(?:kanzhun|BOSS直聘|boss直聘)", re.IGNORECASE)
LEADING_BOSS_DESC_RE = re.compile(r"^\s*boss\s*职位描述\s*[:：]?\s*", re.IGNORECASE)
DECORATIVE_BRACKET_RE = re.compile(
    r"[\[\]【】()（）]\s*(?:急招|热招|内推|实习继任|继任|日常实习|暑期实习|实习|校招|"
    r"上海|北京|深圳|杭州|广州|苏州|南京|成都|远程|线上|202\d届?|2[6-9]届|"
    r"base\s*[^\s\]】)）]{1,8})\s*[\[\]【】()（）]",
    re.IGNORECASE,
)


def now_shanghai() -> datetime:
    return datetime.now(SHANGHAI_TZ)


def utc_now_iso(now: Optional[datetime] = None) -> str:
    dt = now or now_shanghai()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI_TZ)
    return dt.isoformat(timespec="seconds")


def clean_text(text: str) -> str:
    """Apply NFKC normalization and remove BOSS anti-scrape watermarks without truncating."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text))
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\u200b", "").replace("\ufeff", "")
    s = LEADING_BOSS_DESC_RE.sub("", s)
    s = WATERMARK_RE.sub("", s)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in s.split("\n")]
    out_lines: List[str] = []
    blank_run = 0
    for line in lines:
        if not line:
            blank_run += 1
            if blank_run <= 1 and out_lines:
                out_lines.append("")
        else:
            blank_run = 0
            out_lines.append(line)
    return "\n".join(out_lines).strip()


def compute_jd_hash(clean_full_jd: str) -> str:
    """Stable SHA-256 hash ignoring cosmetic whitespace differences."""
    return hash_normalized_jd(clean_text(clean_full_jd))


_HEADING = re.compile(r"^(?:【?(?:岗位职责|职位描述|职位职责|工作内容|岗位描述|工作职责|职位要求|任职要求|岗位要求)】?|Job Description)\s*[:：]?\s*", re.I)
_LIST_ONLY = re.compile(r"[^\n]+\nLocation: *[^\n]+\n[A-Z]{0,8}[-_]?\d[\w.-]*", re.I)


def has_jd(title: str, body: str) -> bool:
    """Reject known list placeholders, never use a length cutoff for actual duties."""
    if not body or not body.strip():
        return False
    text = body.strip()
    if "\n" in text and _LIST_ONLY.fullmatch(text):
        return False

    def compact(line):
        return "".join(line.split()).casefold().strip("。.-—:•·")

    role = compact(clean_text(title))
    placeholders = {"", role, "暂无", "暂无描述", "暂无岗位描述", "待补充", "n/a", "null", "none"}
    for line in text.splitlines():
        # Inspect the first substantive line only, including for long multi-paragraph JDs.
        line = unicodedata.normalize("NFKC", line).replace("\u200b", "").replace("\ufeff", "").strip()
        if not line.lower().startswith("location:") and compact(_HEADING.sub("", line)) not in placeholders:
            return True
    return False


def hash_normalized_jd(text: str) -> str:
    """Same whitespace contract for callers that already normalized their input."""
    collapsed = "".join(text.split())
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()


def normalize_company(name: str) -> str:
    """Canonicalize company name for conservative cross-channel matching."""
    if not name:
        return ""
    s = unicodedata.normalize("NFKC", str(name)).strip()
    low = re.sub(r"\s+", " ", s).lower()
    if low in COMPANY_ALIASES:
        return COMPANY_ALIASES[low]
    compact = re.sub(r"[\s·\-_/()（）]+", "", low)
    if compact in COMPANY_ALIASES:
        return COMPANY_ALIASES[compact]

    cleaned = s
    for _ in range(3):
        nxt = COMPANY_SUFFIX_RE.sub("", cleaned).strip(" -·/_()（）")
        if nxt == cleaned or not nxt:
            break
        cleaned = nxt
    cleaned_low = re.sub(r"\s+", " ", cleaned).lower()
    if cleaned_low in COMPANY_ALIASES:
        return COMPANY_ALIASES[cleaned_low]
    cleaned_compact = re.sub(r"[\s·\-_/()（）]+", "", cleaned_low)
    if cleaned_compact in COMPANY_ALIASES:
        return COMPANY_ALIASES[cleaned_compact]

    # Prefix match for known aliases like "NIO蔚来-..." or "字节跳动-抖音"
    for alias, canon in _ALIAS_PREFIXES:
        if cleaned_compact.startswith(alias):
            return canon
    return cleaned_compact or low


def normalize_title(title: str) -> str:
    """Normalize title by stripping decorative location/urgency wrappers while keeping role & team words."""
    if not title:
        return ""
    s = unicodedata.normalize("NFKC", str(title)).strip()
    # Strip repeated decorative brackets like 【急招】 [上海] （实习）
    for _ in range(3):
        nxt = DECORATIVE_BRACKET_RE.sub(" ", s)
        if nxt == s:
            break
        s = nxt
    s = re.sub(r"^(?:急招|热招|内推|实习继任|继任)[:：\-|\s]+", "", s)
    s = re.sub(r"[-—|]\s*(?:202\d|上海|北京|深圳|杭州|广州|日常实习|暑期实习)\s*$", "", s)
    s = re.sub(r"\bbase\s*(?:上海|北京|深圳|杭州|广州)\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[\s\-_/|·•,，、:：()（）\[\]【】]+", " ", s).strip().lower()
    # Remove trailing generic suffix only if preceded by role words
    s = re.sub(r"\s+", " ", s)
    return s


def normalize_city_tokens(city_text: str) -> List[str]:
    """Extract canonical city names from bilingual/compound location strings."""
    if not city_text:
        return []
    s = unicodedata.normalize("NFKC", str(city_text)).strip()
    if not s:
        return []
    low_full = s.lower()
    if "virtual china" in low_full or "remote" in low_full:
        tokens = ["远程"]
    else:
        tokens = []

    raw_parts = re.split(r"[,，/、;；|·•\n]+|\s+-\s+|\s+", s)
    for part in raw_parts:
        p = part.strip("()（）[]【】.- ")
        if not p:
            continue
        pl = p.lower()
        if pl in {"china", "prc", "cn", "中国", "mainland", "locations"} or re.fullmatch(r"\d+", pl):
            continue
        if pl in CITY_ALIASES:
            canon = CITY_ALIASES[pl]
            if canon not in tokens:
                tokens.append(canon)
            continue
        matched = False
        for cn_city in KNOWN_CN_CITIES:
            if cn_city in p:
                if cn_city not in tokens:
                    tokens.append(cn_city)
                matched = True
        if not matched:
            for en_k, cn_v in CITY_ALIASES.items():
                if en_k.isascii() and len(en_k) >= 4 and en_k in pl:
                    if cn_v not in tokens:
                        tokens.append(cn_v)
                    matched = True
                    break
            if not matched and len(p) <= 12 and not p.isdigit():
                if p not in tokens:
                    tokens.append(p)
    return tokens


def detect_language(text: str) -> str:
    """Detect whether text is primarily Chinese ('zh') or English ('en')."""
    if not text:
        return "zh"
    cjk = 0
    for _ in re.finditer(r"[\u4e00-\u9fff]", text):
        cjk += 1
        if cjk >= 8:
            return "zh"
    latin = len(re.findall(r"[A-Za-z]", text))
    return "en" if latin >= 20 and latin > cjk * 3 else "zh"


def parse_hr_active_days(text: str) -> Optional[int]:
    """Parse BOSS HR active string into conservative max inactive days."""
    if not text:
        return None
    s = unicodedata.normalize("NFKC", str(text)).strip()
    if not s:
        return None
    if any(k in s for k in ("在线", "刚刚", "今日", "今天", "分钟前", "小时前")):
        return 0
    if "昨日" in s or "昨天" in s:
        return 1
    m = re.search(r"(\d+)\s*[日天]内", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*周内", s)
    if m:
        return int(m.group(1)) * 7
    if "本周" in s:
        return 7
    m = re.search(r"(\d+)\s*个?月内", s)
    if m:
        return int(m.group(1)) * 30
    if "本月" in s:
        return 30
    if "半年" in s:
        return 180
    if "年" in s:
        return 365
    return None


def parse_salary_bounds(salary_text: str) -> Tuple[Optional[float], Optional[float], str]:
    """Parse salary string into (min_val, max_val, unit) where unit is daily / monthly_k / unknown."""
    if not salary_text:
        return None, None, "unknown"
    s = unicodedata.normalize("NFKC", str(salary_text)).strip()
    if not s or "面议" in s or "薪资面议" in s:
        return None, None, "unknown"

    # Daily rate: 200-300元/天, 250/天, 400–500元/日
    m_day = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:[-~–—至到]\s*(\d+(?:\.\d+)?))?\s*元?\s*[/／每]\s*[天日]",
        s,
    )
    if m_day:
        lo = float(m_day.group(1))
        hi = float(m_day.group(2)) if m_day.group(2) else lo
        return lo, max(lo, hi), "daily"

    # Monthly K: 4-6K, 15-25k·14薪
    m_k = re.search(r"(\d+(?:\.\d+)?)\s*(?:[-~–—至到]\s*(\d+(?:\.\d+)?))?\s*[kK千]", s)
    if m_k:
        lo = float(m_k.group(1))
        hi = float(m_k.group(2)) if m_k.group(2) else lo
        return lo, max(lo, hi), "monthly_k"

    # Monthly RMB: 4000-6000元/月
    m_m = re.search(
        r"(\d{3,6})\s*(?:[-~–—至到]\s*(\d{3,6}))?\s*元?\s*[/／每]\s*月",
        s,
    )
    if m_m:
        lo = float(m_m.group(1)) / 1000.0
        hi = (float(m_m.group(2)) / 1000.0) if m_m.group(2) else lo
        return lo, max(lo, hi), "monthly_k"

    return None, None, "unknown"


def detect_outsourcing(company: str, title: str, jd: str) -> str:
    """Fallback local outsourcing detector aligned with BossHunter clean/suspected/confirmed enum."""
    blob = f"{company}\n{title}\n{jd}"
    confirmed_pats = ("劳务派遣", "第三方派遣", "外包驻场", "签署外包合同", "外包编制", "人力外包")
    if any(p in blob for p in confirmed_pats):
        return "confirmed"
    suspected_pats = ("外包", "驻场", "外派", "od岗", "非正式编制")
    low = blob.lower()
    if any(p in low for p in suspected_pats):
        return "suspected"
    return "clean"


def parse_datetime_iso(value: Any, *, now: Optional[datetime] = None) -> Optional[str]:
    """Normalize heterogeneous timestamps into ISO-8601 string or None if undisclosed."""
    if value is None:
        return None
    ref = now or now_shanghai()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=SHANGHAI_TZ)

    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1e11:  # milliseconds epoch
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, tz=SHANGHAI_TZ)
        return dt.isoformat(timespec="seconds")

    s = unicodedata.normalize("NFKC", str(value)).strip()
    if not s:
        return None

    # Pure numeric string epoch
    if re.fullmatch(r"\d{10,13}", s):
        return parse_datetime_iso(int(s), now=ref)

    low = s.lower()
    if re.search(r"30\+\s*(?:days?|天)", low) or "未披露" in s or "unknown" == low:
        return None

    # ISO-8601
    try:
        iso_cand = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_cand)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SHANGHAI_TZ)
        return dt.isoformat(timespec="seconds")
    except ValueError:
        pass

    # YYYY-MM-DD / YYYY/MM/DD
    m_ymd = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?$", s)
    if m_ymd:
        y, mo, d = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        hh = int(m_ymd.group(4) or 0)
        mm = int(m_ymd.group(5) or 0)
        ss = int(m_ymd.group(6) or 0)
        return datetime(y, mo, d, hh, mm, ss, tzinfo=SHANGHAI_TZ).isoformat(timespec="seconds")

    # English month date: "October  7, 2026"
    norm_spaces = re.sub(r"\s+", " ", s)
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            dt = datetime.strptime(norm_spaces, fmt).replace(tzinfo=SHANGHAI_TZ)
            return dt.isoformat(timespec="seconds")
        except ValueError:
            pass

    # Relative Chinese/English
    if "刚刚" in s or "just now" in low or "posted today" in low or s == "今天":
        return ref.isoformat(timespec="seconds")
    if "昨天" in s or "yesterday" in low:
        return (ref - timedelta(days=1)).isoformat(timespec="seconds")

    m_hr = re.search(r"(\d+)\s*(?:小时前|hours?\s+ago)", low)
    if m_hr:
        return (ref - timedelta(hours=int(m_hr.group(1)))).isoformat(timespec="seconds")

    m_min = re.search(r"(\d+)\s*(?:分钟前|minutes?\s+ago)", low)
    if m_min:
        return (ref - timedelta(minutes=int(m_min.group(1)))).isoformat(timespec="seconds")

    m_day = re.search(r"(\d+)\s*(?:天前|日前|days?\s+ago)", low)
    if m_day:
        return (ref - timedelta(days=int(m_day.group(1)))).isoformat(timespec="seconds")

    # MM-DD (infer most recent valid year <= ref)
    m_md = re.fullmatch(r"(\d{1,2})-(\d{1,2})", s)
    if m_md:
        mo, d = int(m_md.group(1)), int(m_md.group(2))
        try:
            cand = datetime(ref.year, mo, d, tzinfo=SHANGHAI_TZ)
            if cand > ref + timedelta(days=1):
                cand = datetime(ref.year - 1, mo, d, tzinfo=SHANGHAI_TZ)
            return cand.isoformat(timespec="seconds")
        except ValueError:
            return None

    return None
