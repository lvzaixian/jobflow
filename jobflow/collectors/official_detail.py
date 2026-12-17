from __future__ import annotations

"""Access checks and bounded public detail requests for official collectors."""

import json
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.error import HTTPError, URLError

from .base import polite_delay
from ..models import RawSourceRecord
from ..normalize import has_jd


def jd_text(value: Any, title: str) -> str:
    """Never promote a repeated title or an unexpected JSON structure into a JD."""
    from .workday import html_to_text

    text = html_to_text(value) if isinstance(value, str) else ""
    return text if has_jd(title, text) else ""


class _InvalidDetail(Exception):
    """A detail response failed validation."""


class AccessPaused(Exception):
    """The public site requires verification or has stopped serving requests."""


def check_access(response: Any) -> None:
    if not isinstance(response, dict):
        return
    codes = {str(response.get(key)) for key in ("code", "status")}
    if "429" in codes:
        raise AccessPaused("429 频控")
    message = " ".join(str(response.get(k) or "") for k in ("msg", "message", "error"))
    if (codes & {"401", "403"} or response.get("need_verify") or response.get("captcha")
            or re.search(r"验证码|安全验证|人机验证|滑块|请登录|频繁|限流|captcha|verification|too many requests",
                         message, re.I)):
        raise AccessPaused("访问受限或需要验证")


def request_failure(exc: Exception) -> Tuple[str, bool]:
    """Describe the failure without persisting server messages or response bodies."""
    code = getattr(exc, "code", None)
    if isinstance(exc, AccessPaused):
        return str(exc), True
    if isinstance(exc, _InvalidDetail):
        return str(exc), False
    if code in (401, 403, 429):
        return f"HTTP {code} 访问受限", True
    if isinstance(exc, json.JSONDecodeError) and exc.doc.lstrip().startswith("<"):
        return "接口返回网页，可能需要验证", True
    return (f"HTTP {code}" if isinstance(code, int) else type(exc).__name__), False


class DetailRequests:
    """One budget per company run. Only retry transient transport failures once."""

    def __init__(self, known_ids: Set[str], limit: int, delay: Tuple[float, float], errors: List[str]):
        self.known_ids = known_ids
        self.limit = limit
        self.delay = delay
        self.errors = errors
        self.fetches = self.skipped_known = self.retries = 0
        self.paused = False
        self.capped = False

    def failed(self, where: str, exc: Exception) -> None:
        reason, paused = request_failure(exc)
        self.paused = self.paused or paused
        self.errors.append(f"{where}: {reason}" + ("，已暂停" if self.paused else ""))

    def fetch(self, rec: RawSourceRecord, request: Callable[[], Any],
              *, key: str = "") -> Optional[Dict[str, Any]]:
        def read_detail():
            result = request()
            check_access(result)
            if (not isinstance(result, dict) or result.get("code") != 0
                    or result.get("success") is False):
                raise _InvalidDetail("详情接口未成功")
            data = result.get("data")
            if key and isinstance(data, dict):
                data = data.get(key)
            if not isinstance(data, dict) or str(data.get("id")) != rec.source_external_id.partition(":")[2]:
                raise _InvalidDetail("详情缺失或职位 ID 不匹配")
            return data

        return self.run(rec, read_detail)

    def run(self, rec: RawSourceRecord, request: Callable[[], Any], *, retry: bool = True) -> Any:
        external_id = rec.source_external_id
        if external_id in self.known_ids:
            rec.skip_detail_refresh = True
            self.skipped_known += 1
            return None
        if self.paused:
            return None
        for attempt in range(2 if retry else 1):
            if self.fetches >= self.limit:
                if not self.capped:
                    self.errors.append("已达详情请求上限，保留线索待补采")
                    self.capped = True
                return None
            self.fetches += 1
            self.retries += attempt
            polite_delay(*self.delay)
            try:
                return request()
            except Exception as exc:
                transient = (exc.code in (408, 500, 502, 503, 504) if isinstance(exc, HTTPError)
                             else isinstance(exc, (TimeoutError, ConnectionError, URLError)))
                if retry and not attempt and transient and self.fetches < self.limit:
                    continue
                self.failed(external_id, exc)
                return None

    def meta(self) -> Dict[str, int]:
        return {"detail_fetches": self.fetches, "detail_skipped_known": self.skipped_known,
                "detail_retries": self.retries}
