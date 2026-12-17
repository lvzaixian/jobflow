"""Local-only fields for filling application forms."""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat
from typing import Any, Iterator

import yaml

from .paths import SENSITIVE_PROFILE_PATH, atomic_write_text


_PERSONAL_SECTIONS = ("identity", "contact", "emergency_contact")
_SECTIONS = (*_PERSONAL_SECTIONS, "portal_defaults")
_TEMPLATE_KEYS = {
    "identity": ("full_name", "id_type", "id_number"),
    "contact": ("phone", "email", "address"),
    "emergency_contact": ("name", "relationship", "phone"),
    "portal_defaults": ("auto_accept_privacy_policy", "source_survey_preference"),
}
_PLACEHOLDER = re.compile(r"\{\{sensitive\.([\w-]+)\.([\w-]+)\}\}")


def _profile_path(path: Path | None) -> Path:
    return Path(path).expanduser() if path is not None else SENSITIVE_PROFILE_PATH


def _read_profile(path: Path) -> dict | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, yaml.YAMLError):
        return None
    if data is None:
        return {}
    if not isinstance(data, dict) or any(
        section in data and not isinstance(data[section], dict) for section in _SECTIONS
    ):
        return None
    return data


def load_sensitive_profile(path: Path | None = None) -> dict:
    return _read_profile(_profile_path(path)) or {}


def save_sensitive_profile(data: dict, path: Path | None = None) -> Path:
    target = _profile_path(path)
    atomic_write_text(target, yaml.safe_dump(data, allow_unicode=True, sort_keys=False), mode=0o600)
    return target


def _has_scalar(value: Any) -> bool:
    return (value is not None and not isinstance(value, (dict, list, tuple, set, bytes))
            and (not isinstance(value, str) or bool(value.strip())))


def _scalar_values(value: Any, active: set | None = None) -> Iterator[Any]:
    # YAML aliases may point back to a parent container.
    if isinstance(value, (dict, list, tuple, set)):
        active = set() if active is None else active
        if id(value) in active:
            return
        active.add(id(value))
        try:
            for item in value.values() if isinstance(value, dict) else value:
                yield from _scalar_values(item, active)
        finally:
            active.remove(id(value))
    elif _has_scalar(value):
        yield value


def _personal_values(profile: dict) -> Iterator[Any]:
    for section, fields in profile.items():
        if section != "portal_defaults":
            yield from _scalar_values(fields)


def count_sensitive_profile_fields(path: Path | None = None, *, demo_mode: bool = False) -> int:
    if demo_mode:
        return 4
    return sum(_has_scalar(value) for value in _personal_values(load_sensitive_profile(path)))


def resolve_sensitive_placeholders(payload: Any, profile: dict | None = None) -> Any:
    selected = load_sensitive_profile() if profile is None else profile

    def substitute(match: re.Match) -> str:
        section, key = match.groups()
        fields = selected.get(section)
        value = fields.get(key) if isinstance(fields, dict) else None
        return str(value) if _has_scalar(value) else ""

    def resolve(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [resolve(item) for item in value]
        if isinstance(value, tuple):
            return tuple(resolve(item) for item in value)
        if isinstance(value, str):
            return _PLACEHOLDER.sub(substitute, value)
        return value

    return resolve(payload)


def collect_redaction_values(path: Path | None = None) -> list[str]:
    profile = load_sensitive_profile(path)
    values = set()
    for section, fields in profile.items():
        if section == "portal_defaults":
            continue
        for value in _scalar_values(fields):
            text = str(value).strip()
            if text and (section not in _PERSONAL_SECTIONS or len(text) >= 4
                         or not isinstance(value, str)):
                values.add(text)
        if section in _PERSONAL_SECTIONS:
            for value in fields.values():
                if isinstance(value, (dict, list, tuple, set)):
                    values.update(str(item).strip() for item in _scalar_values(value))
    return sorted(values, key=lambda value: (-len(value), value))


def redact_sensitive(value: Any, path: Path | None = None) -> Any:
    """Remove local profile values from diagnostic strings, keys and scalar values."""
    secrets = collect_redaction_values(path)
    pattern = re.compile("|".join(map(re.escape, secrets))) if secrets else None

    def scrub(item):
        if isinstance(item, dict):
            return {scrub(key): scrub(value) for key, value in item.items()}
        if isinstance(item, (list, tuple)):
            return type(item)(scrub(value) for value in item)
        if isinstance(item, str):
            return pattern.sub("[redacted]", item) if pattern else item
        return "[redacted]" if str(item) in secrets else item

    return scrub(value)


def sensitive_profile_health(path: Path | None = None) -> dict:
    target = _profile_path(path)
    try:
        info = target.stat()
    except OSError:
        info = None
    profile = _read_profile(target) if info and stat.S_ISREG(info.st_mode) else None
    selected = profile or {}
    statuses = {}
    for section, keys in _TEMPLATE_KEYS.items():
        for key in keys:
            value = selected.get(section, {}).get(key)
            statuses[f"{section}.{key}"] = (
                any(True for _ in _scalar_values(value)) if key == "source_survey_preference" else _has_scalar(value)
            )
    return {
        "exists": info is not None,
        "mode_ok": bool(info and (os.name != "posix" or stat.S_IMODE(info.st_mode) == 0o600)),
        "parse_ok": profile is not None,
        "fields_count": sum(1 for _ in _personal_values(selected)),
        "filled_template_keys": [key for key, filled in statuses.items() if filled],
        "template_key_status": statuses,
    }
