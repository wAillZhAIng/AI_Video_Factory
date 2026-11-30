"""Read-only source eligibility guards for the Jianying intake queue.

These checks intentionally contain no model, repair or worker behavior.  They
let the embedded Jianying queue validate a retained source without loading the
retired Factory AI-cutout implementation.
"""

from fastapi import HTTPException

from app.domain import find


STOPPED = {"PAUSED", "CANCELLED", "REJECTED", "QUARANTINED", "SKIPPED"}


class SourceQueueGuards:
    @staticmethod
    def source(state, task, source_asset_id):
        source = find(state, "assets", source_asset_id)
        sources = [row for row in state["assets"]
                   if row["task_id"] == task["id"] and row["type"] == "source"
                   and row.get("registry_status") == "registered"
                   and row.get("legacy_reference", {}).get("execution_scope") != "TECHNICAL_VALIDATION"]
        if not sources or sources[-1]["id"] != source["id"] or not source.get("sha256"):
            raise HTTPException(409, "JIANYING_QUEUE_SOURCE_CHANGED：请选择当前已登记的真实原片")
        if str(source.get("status", "")).lower() in {"rejected", "failed", "media_deleted"}:
            raise HTTPException(409, "JIANYING_QUEUE_SOURCE_INELIGIBLE")
        if any(row.get("asset_id") == source["id"] and row.get("status") == "rejected"
               for row in state.get("reviews", [])):
            raise HTTPException(409, "JIANYING_QUEUE_SOURCE_REJECTED")
        return source

    @staticmethod
    def held(task):
        context = task.get("context", {})
        production = context.get("production", {})
        if task.get("execution_mode") != "integration" or task.get("status") in STOPPED:
            return True
        return bool(production.get("asset_family_deleted") or production.get("requested_action") in {"pause", "cancel"}
                    or context.get("production_strategy") == "manual_compose"
                    or context.get("manual_compose", {}).get("auto_resume_required")
                    or production.get("local_person_adoption", {}).get("mode") == "LOCAL_MANUAL_ONLY")

    @staticmethod
    def unknown(state, task_id):
        return any(row["task_id"] == task_id and
                   any(str(row.get(field) or "").upper().startswith("UNKNOWN_EXTERNAL")
                       for field in ("status", "error_code"))
                   for row in state["runs"])
