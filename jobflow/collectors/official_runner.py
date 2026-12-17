from __future__ import annotations

"""Official career portals registry loader, selector, and collector factory."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from time import monotonic
from typing import Any, Dict, List, Optional, Sequence, Set

import yaml

from .ashby import AshbyCollector
from .base import BaseCollector, _COLLECTOR_DEADLINE, official_page_limit
from .direct_json import DirectJsonCollector
from .feishu_ats import FeishuAtsCollector
from .greenhouse import GreenhouseCollector
from .lever import LeverCollector
from .workday import WorkdayCollector
from ..db import JobFlowDB
from ..m0 import M0Config
from ..models import CollectorResult, MISSING_JD
from ..paths import OFFICIAL_REGISTRY_PATH
from ..safety import SafetyGuard

COMPANY_TIMEOUT_SECONDS = 120


def default_registry_path() -> Path:
    return OFFICIAL_REGISTRY_PATH


def _read_registry(registry_path: Optional[Path]) -> Any:
    path = Path(registry_path) if registry_path is not None else default_registry_path()
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _registry_entries(raw: Any) -> list:
    if raw is None:
        return []
    entries = raw.get("companies") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise ValueError("Official registry YAML must contain a 'companies' list")
    return entries


def load_official_registry(
    registry_path: Optional[Path] = None, *, overlay_path: Optional[Path] = None, demo_mode: bool = False,
) -> List[Dict[str, Any]]:
    """Load the official registry, with local overrides on the default registry."""
    raw_entries = _registry_entries(_read_registry(registry_path))
    if not demo_mode and overlay_path is None and registry_path is None:
        overlay_path = default_registry_path().parent.parent / ".local" / "official_registry.yaml"
    if not demo_mode and overlay_path is not None and Path(overlay_path).is_file():
        merged = {item.get("slug"): dict(item) for item in raw_entries if isinstance(item, dict)}
        for item in _registry_entries(_read_registry(overlay_path)):
            if not isinstance(item, dict) or not isinstance(item.get("slug"), str) or not item["slug"].strip():
                raise ValueError("Local registry entry requires a slug")
            slug = item["slug"].strip()
            merged[slug] = {**merged.get(slug, {"batch": 1, "enabled": True}), **item, "slug": slug}
        raw_entries = list(merged.values())

    entries: List[Dict[str, Any]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is False:
            continue
        slug = str(item.get("slug") or "").strip()
        company_name = str(item.get("company_name") or "").strip()
        adapter = str(item.get("adapter") or "").strip().lower()
        if not slug or not company_name or not adapter:
            raise ValueError(f"Registry entry missing slug/company_name/adapter: {item!r}")
        normalized = dict(item)
        normalized["slug"] = slug
        normalized["company_name"] = company_name
        normalized["adapter"] = adapter
        entries.append(normalized)
    return entries


def _matches_target(entry: Dict[str, Any], targets_lower: Set[str]) -> bool:
    slug = str(entry.get("slug") or "").strip().lower()
    name = str(entry.get("company_name") or "").strip().lower()
    return slug in targets_lower or name in targets_lower


def select_companies(
    registry: Sequence[Dict[str, Any]],
    profile: M0Config,
    company_slugs: Optional[List[str]] = None,
    *, missing_targets: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Select enabled direct adapters by explicit slug/name or the M0 selection."""
    enabled_entries = [e for e in registry if isinstance(e, dict) and e.get("enabled") is not False]

    mode = profile.collect.official_companies_mode
    targets = {s.strip().lower() for s in profile.collect.official_companies_list if s.strip()}
    if company_slugs is not None or mode == "include":
        requested = company_slugs if company_slugs is not None else profile.collect.official_companies_list
        requested = list(dict.fromkeys(str(name).strip() for name in requested if str(name).strip()))
        if missing_targets is not None:
            missing_targets.extend(name for name in requested
                                   if not any(_matches_target(entry, {name.lower()}) for entry in enabled_entries))
        return [entry for entry in enabled_entries if _matches_target(entry, {name.lower() for name in requested})]

    if mode == "exclude":
        if not targets:
            return list(enabled_entries)
        return [e for e in enabled_entries if not _matches_target(e, targets)]

    if mode == "all_enabled":
        return list(enabled_entries)

    # Default / all_batch1: all enabled Batch 1 entries
    return [e for e in enabled_entries if int(e.get("batch", 1)) == 1]


def select_deferred_companies(
    m0: M0Config,
    companies: Optional[List[str]] = None,
    *,
    registry_path: Optional[Path] = None,
    demo_mode: bool = False,
) -> List[Dict[str, Any]]:
    """Return registry entries explicitly recommended for the browser collector."""
    if demo_mode:
        return []
    raw = _read_registry(registry_path)
    deferred = raw.get("batch2_deferred", {}) if isinstance(raw, dict) else {}
    if not isinstance(deferred, dict):
        deferred = {}
    entries = [
        entry for group in deferred.values() if isinstance(group, list)
        for entry in group if isinstance(entry, dict)
        if entry.get("browser_batch_recommended") and entry.get("slug") and entry.get("company_name")
    ]
    custom = [entry for entry in load_official_registry(registry_path) if entry["adapter"] == "portal_ego"]
    by_slug = {entry["slug"]: entry for entry in (*entries, *custom)}
    entries = list(by_slug.values())
    requested = companies if companies is not None else m0.collect.official_companies_list
    targets = {slug.strip().lower() for slug in requested if slug.strip()}
    if companies is not None or m0.collect.official_companies_mode == "include":
        return [entry for entry in entries if _matches_target(entry, targets)]
    if m0.collect.official_companies_mode == "exclude":
        return [entry for entry in entries if not _matches_target(entry, targets)]
    return entries


def build_official_collector(entry: Dict[str, Any], **kwargs: Any) -> BaseCollector:
    """Instantiate the matching BaseCollector subclass for a registry entry."""
    adapter = str(entry.get("adapter") or "").strip().lower()
    if adapter == "feishu_ats":
        return FeishuAtsCollector.from_registry_entry(entry, **kwargs)
    if adapter == "workday":
        return WorkdayCollector.from_registry_entry(entry, **kwargs)
    if adapter == "greenhouse":
        return GreenhouseCollector.from_registry_entry(entry, **kwargs)
    if adapter == "lever":
        return LeverCollector.from_registry_entry(entry, **kwargs)
    if adapter == "ashby":
        return AshbyCollector.from_registry_entry(entry, **kwargs)
    if adapter == "direct_json":
        return DirectJsonCollector.from_registry_entry(entry, **kwargs)
    raise ValueError(f"Unsupported official adapter {adapter!r} for company {entry.get('slug')!r}")


def _known_complete_ids(db: JobFlowDB, channel: str) -> Set[str]:
    get_known = getattr(db, "get_known_source_ids", None)
    if get_known is not None:
        return get_known(channel, require_complete_jd=True, min_jd_len=80)
    # The verifier/collector can also run against the pre-migration schema.
    with db.write_transaction() as con:
        rows = con.execute("""
            SELECT source_external_id, clean_full_jd FROM sources
            WHERE channel=? AND source_status='open'
        """, (channel,))
        return {external_id for external_id, jd in rows
                if jd.strip() != MISSING_JD and len("".join(jd.split())) >= 80}


def collect_official(
    db: JobFlowDB,
    m0: M0Config,
    *,
    companies: Optional[List[str]] = None,
    registry_path: Optional[Path] = None,
    max_workers: int = 6,
) -> List[CollectorResult]:
    """Collect companies concurrently and return results in registry order."""
    if db.get_meta("demo_seed") == "1":
        return []
    missing_targets = []
    selected = select_companies(load_official_registry(registry_path), m0, companies,
                                missing_targets=missing_targets)
    selected = [entry for entry in selected if entry.get("adapter") != "portal_ego"]
    diagnostics = []
    if missing_targets:
        diagnostics.append(CollectorResult("official", "skipped", meta={"missing_targets": missing_targets},
            error_summary=f"以下公司不在当前官网注册表中：{'、'.join(missing_targets)}，"
                          "可在 .local/official_registry.yaml 中补充官网链接，或用 m2 add-job 导入单条 JD。"))
    if not selected:
        return diagnostics

    guard = SafetyGuard(db)
    search_hash = m0.m0_search_hash()
    known_by_channel: Dict[str, Set[str]] = {}
    jobs = []
    for entry in selected:
        try:
            collector = build_official_collector(entry)
            channel = collector.known_id_channel
        except Exception as exc:
            jobs.append((entry["slug"], f"official:{entry['slug']}", None, set(), type(exc).__name__, m0, {}, []))
            continue
        if channel not in known_by_channel:
            known_by_channel[channel] = _known_complete_ids(db, channel)
        slug = entry["slug"]
        known_ids = {value for value in known_by_channel[channel] if value.startswith(f"{slug}:")}
        options = {}
        profile = m0
        rotated = []
        if isinstance(collector, (FeishuAtsCollector, DirectJsonCollector, WorkdayCollector)):
            cursor = guard.get_cursor("official", slug, search_hash).get("next_query_idx", 0)
            if isinstance(collector, FeishuAtsCollector):
                options["start_query_index"] = cursor
            else:
                workday = isinstance(collector, WorkdayCollector)
                keywords = collector._resolve_queries(m0) if workday else collector._resolve_keywords(m0, None)
                if len(keywords) > official_page_limit(m0):
                    start = cursor % len(keywords)
                    rotated = keywords[start:] + keywords[:start]
                    if workday:
                        profile = replace(m0, collect=replace(m0.collect, keywords={**m0.collect.keywords, "en": rotated}))
                    else:
                        options["keywords"] = rotated
        jobs.append((slug, channel, collector, known_ids, "", profile, options, rotated))

    def collect_company(job):
        slug, channel, collector, known_ids, build_error, profile, options, rotated = job
        if collector is None:
            result = CollectorResult(channel, "failed", error_summary=build_error)
        else:
            deadline = monotonic() + COMPANY_TIMEOUT_SECONDS
            completed = Queue(maxsize=1)

            def collect_with_deadline():
                token = _COLLECTOR_DEADLINE.set(deadline)
                try:
                    batch = collector.collect(profile, known_external_ids=known_ids, **options)
                except Exception as exc:
                    batch = CollectorResult(channel, "failed", error_summary=type(exc).__name__)
                finally:
                    _COLLECTOR_DEADLINE.reset(token)
                completed.put(batch)

            # A stalled DNS lookup or custom opener can outlive an HTTP timeout.
            # Keep it out of the executor's shutdown join and discard late results.
            Thread(target=collect_with_deadline, daemon=True).start()
            try:
                result = completed.get(timeout=max(0, deadline - monotonic()))
            except Empty:
                result = CollectorResult(channel, "failed", error_summary="TimeoutError",
                                         meta={"stop_reason": "company_timeout"})
        result.channel = channel
        result.meta["company_slug"] = slug
        result.meta.setdefault("pages_checked", 0)
        if rotated:
            coverage = result.meta.get("coverage", [])
            progressed = [item["query"] for item in coverage if item.get("pages_checked")]
            if progressed and progressed[-1] in rotated:
                index = rotated.index(progressed[-1])
                start = options.get("start_query_index")
                if start is None:
                    original = collector._resolve_queries(m0) if isinstance(collector, WorkdayCollector) else (
                        collector._resolve_keywords(m0, None))
                    start = original.index(rotated[0])
                result.meta["next_query_idx"] = (start + index + 1) % len(rotated)
            result.meta["coverage_complete"] = False
            if progressed and result.status == "failed":
                result.status = "partial"
        return result

    with ThreadPoolExecutor(max_workers=min(max_workers, len(selected))) as executor:
        batches = list(executor.map(collect_company, jobs))
    for batch in batches:
        if type(index := batch.meta.get("next_query_idx")) is int:
            guard.update_cursor("official", batch.meta["company_slug"], search_hash, next_query_idx=index)
    return batches + diagnostics
