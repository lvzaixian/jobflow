from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, List, Optional


_SECTION_NAMES = (
    "岗位职责", "工作职责", "工作内容", "职位描述", "岗位描述", "职位职责", "职责描述",
    "任职要求", "任职资格", "职位要求", "岗位要求", "职位资格", "候选人要求", "基础要求", "核心要求",
    "加分项", "优先条件", "岗位亮点", "你将获得", "我们提供", "薪资福利", "实习福利", "实习收获",
    "工作地点", "实习时间", "实习要求", "投递方式", "简历投递", "报名方式",
    "关于我们", "关于团队", "团队介绍", "项目背景", "招募对象", "我们期待这样的你",
    "What you'll be doing", "What we need to see", "Ways to stand out from the crowd",
    "Your Responsibilities", "Key Responsibilities", "Responsibilities",
    "Job Description", "Minimum Qualifications", "Basic Qualifications",
    "Preferred Qualifications", "Qualifications", "Requirements",
    "Nice to have", "Benefits", "About Us", "About the Team", "About the Role",
)
_CORE_GLUED_ZH = (
    "岗位职责", "工作职责", "职位描述", "岗位描述", "任职要求", "任职资格", "职位要求", "岗位要求",
    "加分项", "关于我们", "关于团队", "项目背景", "招募对象", "我们期待这样的你",
)
_ZH_NAMES = "|".join(sorted((name for name in _SECTION_NAMES if not name.isascii()), key=len, reverse=True))
_ZH_GLUED = "|".join(sorted(_CORE_GLUED_ZH, key=len, reverse=True))
_EN_NAMES = "|".join(sorted((name for name in _SECTION_NAMES if name.isascii()), key=len, reverse=True))
_BRACKETED = r"【[^【】\n]+】"
_NUMBER = r"(?:[0-9]{1,3}(?:[、）]|\.(?=[^\S\n]))|（[0-9]{1,3}）)"
_RANGE_STOP = r"周月年天日一二三四五六七八九十初高大小早晚前后左右上下内外0-9A-Za-z"
_COMPACT_DASH = (
    rf"(?:(?<=[:：。！？?!;；])-(?=[A-Za-z\u4e00-\u9fff])"
    rf"|(?<=[\u4e00-\u9fff])(?<![{_RANGE_STOP}])-(?=[\u4e00-\u9fff]))"
)
_LIST = rf"(?:(?<![0-9.]){_NUMBER}|[①-⑩]|[•·](?=[^\S\n])|(?<!-)-(?=[^\S\n])|{_COMPACT_DASH})"
_HEADING = (
    rf"(?:{_BRACKETED}"
    rf"|(?:(?:{_ZH_NAMES})|(?<![A-Za-z])(?:{_EN_NAMES}))(?=[:：\s]|$|{_LIST})"
    rf"|(?:(?<=^)|(?<=[。！？?!；;]))(?:{_ZH_GLUED})(?=[\u4e00-\u9fff]{{2,8}}[:：]|[\u4e00-\u9fff])"
    rf"|(?<=[a-z])(?-i:{_EN_NAMES})(?=[:：]))"
)
_SUBLABEL = r"(?<=[。！？?!；;])(?=[\u4e00-\u9fff]{2,8}[:：])"
_TOKENS = re.compile(
    rf"https?://[^\s<>【】。，；：]+|(?P<heading>{_HEADING})|(?P<marker>{_LIST})|(?P<sublabel>{_SUBLABEL})", re.I,
)
_SECTION = re.compile(rf"^(?P<title>{_HEADING})[^\S\n]*[:：]?", re.I)
_DOUBLE_BULLET = re.compile(r"(\s*)[•·]\s+(?=[-*•·]\s|\d+[.、）])")


def format_jd(text: str) -> str:
    """Lay out headings and list items while leaving all non-whitespace intact."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    while True:
        formatted = _layout(text)
        if formatted == text:
            return formatted
        # A new line ending can reveal a heading immediately before a split.
        text = formatted


def _layout(text: str) -> str:
    lines = []
    for line in text.split("\n"):
        pieces = []
        pos = 0
        for token in _TOKENS.finditer(line):
            group = token.lastgroup
            if not group:
                continue
            start, end = token.start(), token.end()
            if start < pos:
                continue
            if group == "marker" and (doubled := _DOUBLE_BULLET.match(line, pos)) and doubled.end() == start:
                continue
            # Avoid breaking CJK-dash-CJK inside very short clauses (e.g. "线上-线下").
            if group == "marker" and line[start:end] == "-" and start > 0 and line[start - 1] not in ":：。！？?!;；":
                if start - pos < 12 and not line[pos:].lstrip().startswith("-"):
                    continue
            if line[pos:start].strip():
                pieces.append(line[pos:start].rstrip())
                pos = start
            # Split immediately after a heading + optional colon when content is glued onto the same line.
            if group == "heading":
                after = end
                if after < len(line) and line[after] in ":：":
                    after += 1
                if line[after:].strip():
                    pieces.append(line[pos:after].rstrip())
                    pos = after
                    while pos < len(line) and line[pos] in " \t":
                        pos += 1
        pieces.append(line[pos:].rstrip())
        lines.append("\n".join(pieces))
    return re.sub(r"\n{4,}", "\n\n\n", "\n".join(lines))


def _section_match(line: str) -> Optional[re.Match[str]]:
    match = _SECTION.match(line)
    if match and (match["title"].startswith("【") or match[0].endswith((":", "："))
                  or match.end() == len(line) or match.end() > match.end("title")
                  or re.match(_LIST, line[match.end():])):
        return match
    return None


def parse_jd_sections(text: str) -> List[Dict[str, Any]]:
    sections = []
    section = {"title": "岗位详情", "lines": []}
    explicit = False
    for line in format_jd(text).split("\n"):
        if not line.strip():
            continue
        heading = _section_match(line.lstrip())
        if heading:
            if explicit or section["lines"]:
                sections.append(section)
            explicit = True
            section = {"title": heading["title"].strip("【】"), "lines": []}
            if not (line := line.lstrip()[heading.end():].lstrip()):
                continue
        if doubled := _DOUBLE_BULLET.match(line):
            line = doubled[1] + line[doubled.end():]
        if not re.search(r"[0-9A-Za-z\u4e00-\u9fff]", line):
            continue
        section["lines"].append(line)
    sections.append(section)
    return sections


def jd_summary_snippet(text: str, max_chars: int = 120) -> str:
    if max_chars <= 0:
        return ""
    lines = [line.strip() for section in parse_jd_sections(text) for line in section["lines"]]
    preview = "\n".join(lines[:2])
    if len(preview) <= max_chars:
        return preview
    return preview[:max_chars - 1].rstrip() + "…"


def _compact(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


_APPLY_FACTS = (
    re.compile(r"[\w.%+-]+\s*(?:@|\[at\]|\(at\)|（at）|＠)\s*[A-Za-z0-9.-]+\.[A-Za-z]{2,}", re.I | re.ASCII),
    re.compile(r"(?:简历命名(?:格式)?|附件命名(?:格式)?|邮件主题|邮件标题|命名格式|email subject)"
               r"[^\S\n]*[:：]?[^\S\n]*([^\n。；;【】]+)", re.I),
    re.compile(r"(?:投递截止|报名截止|截止|deadline)(?:日期|时间)?[^\S\n]*[:：]?[^\S\n]*"
               r"([^\n。；;【】]+)", re.I),
    re.compile(r"(?:微信(?:号)?|WeChat|[vw]x)\s*[:：是为+]?\s*([A-Za-z][\w-]{4,24}|\d{6,15})", re.I | re.ASCII),
    re.compile(r"(?:内推码|推荐码|邀请码|referral\s*code)\s*[:：是为]?\s*([A-Za-z0-9_-]{4,24})", re.I),
    re.compile(r"https?://[^\s<>\[\]【】（）。，；、)]+", re.I),
)


def _apply_facts(text: str) -> Dict[tuple[int, str], str]:
    matches = sorted(
        (match.start(), kind, match) for kind, pattern in enumerate(_APPLY_FACTS)
        for match in pattern.finditer(text)
    )
    facts = {}
    for _, kind, match in matches:
        fact = match[0].rstrip(" .,，")
        value = match[1] if match.lastindex else fact
        if kind in (1, 2):
            value = value.strip(" :：")
            if not value:
                continue
        key = _compact(value)
        if kind == 0:
            key = re.sub(r"\[at\]|\(at\)", "@", key)
        facts.setdefault((kind, key), fact)
    return facts


_POSTER_MARKER = re.compile(
    r"(?:\[图片文字[ \t]*\d*\]?|【海报(?:内容|补充投递信息|原文（待轻扫去重）)】)[ \t]*[:：]?"
)
_OCR_PREFIX = re.compile(
    r"^(?:(?:海报图|图)\s*\d+\s*[:：]\s*|原帖第\s*\d+\s*图为[^。；;]*[。；;]?\s*)+"
)
_POSTER_SENTENCE = re.compile(r"[^。；;]*[。；;]|[^。；;]+")
_MISSING_FIELD = re.compile(r"未(?:注明|提及|给出|写明|明确)|均未在图片中注明|当前官网岗位编号及开放情况待核")
_POSTER_NAVIGATION = re.compile(r"(?:扫描图片二维码查看职位详情|图片标注正在热招)[。；;！!]*")
_HEADER_ECHO = re.compile(r"(公司|岗位|工作城市)\s*[:：]\s*([^。；;]+)[。；;]?")
_HEADER_LENGTHS = {"公司": 30, "岗位": 40, "工作城市": 30}
_SALARY_AMOUNT = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:[kKwW万千]\b|元|人民币)|[¥￥$]\s*\d)", re.ASCII,
)
_CONCRETE_DUTY = re.compile(
    r"(?:^|[，,：:])\s*(?:[-*•·]|\d+[.、）])?\s*(?:主要|需要|将)?"
    r"(?:负责|参与|协助|支持|维护|设计|开发|撰写|跟进|整理|搭建|建设|完成|开展|分析|研究)"
    r"\s*(?!\s*(?:未|是否))[^。；;，,：:\s]{2,}"
)
_APPLY_LABEL = re.compile(
    r"(?:(?:投递|报名|申请|联系|收件)?(?:邮箱|邮件|链接|网址)|"
    r"(?:投递|简历|报名)方式|简历投递|投递入口|请(?:将简历)?发送至|"
    r"请投递至|发送至|投递至|email|e-mail)[\s:：]*", re.I,
)


def _clean_poster(poster: str, body: str) -> str:
    lines = []
    for line in _POSTER_MARKER.sub("\n", poster).splitlines():
        line = _OCR_PREFIX.sub("", line.strip())
        kept = []
        for part in _POSTER_SENTENCE.findall(line):
            sentence = part.strip()
            if _POSTER_NAVIGATION.fullmatch(_compact(sentence)):
                continue
            has_concrete_detail = (
                _APPLY_FACTS[0].search(sentence) or _APPLY_FACTS[-1].search(sentence)
                or _SALARY_AMOUNT.search(unicodedata.normalize("NFKC", sentence))
                or _CONCRETE_DUTY.search(sentence)
            )
            if not has_concrete_detail:
                if _MISSING_FIELD.search(sentence):
                    continue
                echo = _HEADER_ECHO.fullmatch(sentence)
                if echo and len(echo[2].strip()) <= _HEADER_LENGTHS[echo[1]]:
                    if len(body) >= 60 or _compact(echo[2]) in body:
                        continue
            kept.append(part)
        if cleaned := "".join(kept).strip():
            lines.append(cleaned)
    return format_jd("\n".join(lines))


def _bigrams(text: str) -> set[tuple[str, str]]:
    return set(zip(text, text[1:]))


def _bigram_overlap(text: str, body_pairs: set[tuple[str, str]]) -> float:
    pairs = _bigrams(text)
    return len(pairs & body_pairs) / len(pairs) if pairs else 0.0


def _poster_difference(body: str, poster: str) -> tuple[float, List[str], List[str]]:
    compact_body = _compact(body)
    body_pairs = _bigrams(compact_body)
    body_facts = _apply_facts(body)
    facts = [fact for key, fact in _apply_facts(poster).items()
             if key not in body_facts and key[1] not in compact_body]
    unique_lines = []
    seen = set()
    for line in poster.splitlines():
        compact_line = _compact(line)
        if (not compact_line or compact_line in seen or compact_line in compact_body
                or _bigram_overlap(compact_line, body_pairs) >= 0.75):
            continue
        unique_lines.append(line)
        seen.add(compact_line)
    return _bigram_overlap(_compact(poster), body_pairs), unique_lines, facts


def _has_substantive_lines(lines: List[str]) -> bool:
    for line in lines:
        if (heading := _section_match(line)) and heading.end() == len(line):
            continue
        for pattern in _APPLY_FACTS:
            line = pattern.sub("", line)
        line = _APPLY_LABEL.sub("", line)
        if any(char.isalnum() for char in line):
            return True
    return False


def _join_jd(body: str, extra: str) -> str:
    return format_jd("\n\n".join(part for part in (body.rstrip(), extra) if part)).rstrip()


def _append_apply_facts(body: str, facts: List[str]) -> str:
    for line in reversed(body.splitlines()):
        if heading := _section_match(line.lstrip()):
            if heading["title"].strip("【】") == "投递方式":
                return format_jd(body.rstrip() + "\n" + "\n".join(facts))
            break
    return _join_jd(body, "投递方式\n" + "\n".join(facts))


def _fold_poster(body: str, lines: List[str], facts: List[str]) -> str:
    poster = "\n".join(lines)
    merged = _join_jd(body, poster)
    included = _apply_facts(poster)
    missing = [fact for fact in facts if _apply_facts(fact).keys() - included.keys()]
    return _append_apply_facts(merged, missing) if missing else merged


def clean_xhs_jd(text: str) -> str:
    """Fold useful OCR content from historical Xiaohongshu poster blocks into the JD."""
    body, *blocks = _POSTER_MARKER.split(text)
    body = format_jd(body).rstrip()
    if not blocks:
        return body
    poster = _clean_poster("\n".join(blocks), _compact(body))
    ratio, lines, facts = _poster_difference(body, poster)
    if not _has_substantive_lines(lines):
        if not facts:
            return body
        if ratio >= 0.72:
            return _append_apply_facts(body, facts)
    return _fold_poster(body, lines, facts)


def analyze_xhs_poster_overlap(body: str, poster_text: str) -> Dict[str, Any]:
    body = clean_xhs_jd(body)
    clean_body = _compact(body)
    poster = _clean_poster(poster_text, clean_body)
    ratio, lines, facts = _poster_difference(body, poster)
    merged = body
    if not poster:
        decision = "body_only"
    elif len(clean_body) < 40 or ratio < 0.20:
        decision = "append_full"
        merged = _join_jd(body, poster)
    elif not _has_substantive_lines(lines):
        decision = "append_apply_facts" if facts else "body_only"
        if facts:
            merged = _append_apply_facts(body, facts)
    else:
        decision = "needs_llm_merge"
        merged = _fold_poster(body, lines, facts)
    return {
        "overlap_ratio": ratio,
        "decision": decision,
        "merged_jd": merged,
        "needs_jd_dedup": decision == "needs_llm_merge",
        "incremental_apply_facts": facts,
    }
