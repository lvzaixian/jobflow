from __future__ import annotations

from typing import Any, Dict, Optional
from urllib.parse import urlsplit

from jobflow.db import JobFlowDB
from jobflow.ego_runner import run_ego_script
from jobflow.m3.materials import EMAIL_SOURCES, infer_channel_type, save_material_bundle


def _is_web_url(value: str) -> bool:
    if not isinstance(value, str) or any(character.isspace() for character in value):
        return False
    try:
        parsed = urlsplit(value)
        return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                and parsed.username is None and parsed.password is None)
    except ValueError:
        return False


def inspect_portal_for_opportunity(
    db: JobFlowDB, opportunity_id: str, *, portal_url: Optional[str] = None, timeout: float = 90.0,
) -> Dict[str, Any]:
    opp = db.get_opportunity(opportunity_id)
    if opp is None:
        return {"status": "failed", "error": "Opportunity not found"}
    if portal_url is None:
        for source in db.get_sources_for_opportunity(opportunity_id):
            if (source["source_status"] != "open" or source["apply_method"] in EMAIL_SOURCES
                    or infer_channel_type({"sources": [source]}) != "portal"):
                continue
            portal_url = next((url for url in (source["apply_target"], source["source_url"])
                               if _is_web_url(url)), None)
            if portal_url:
                break
    if not portal_url or not _is_web_url(portal_url):
        return {"status": "failed", "error": "No valid portal URL"}

    result = run_ego_script("portal_inspect", {
        "task_name": "jobflow-portal-inspect", "portal_url": portal_url,
        "company_name": opp["company_name"], "job_title": opp["job_title"],
    }, timeout=timeout)
    if result.get("status") == "success":
        payload = {"portal_url": portal_url, "portal_schema_json": result}
        if db.get_material(opportunity_id) is None:
            payload["channel_type"] = "portal"
        save_material_bundle(db, opportunity_id, payload)
    return result
