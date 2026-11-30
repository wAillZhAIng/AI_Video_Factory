"""Bind an existing operator authorization to a verified VideoFusion import."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.domain import now
from app.integrations.external_budget import _family_task_ids
from app.integrations.file_lock import lock_file


PERMIT_FILE = "videofusion_production_permit.json"
PERMIT_SCHEMA = "videofusion.production-permit.v1"
PRODUCTION_SCOPE = "PROMPT_AND_BACKGROUND_FOR_APPROVED_PERSON_ONLY"
LIMIT_POLICY = "UNLIMITED_USER_AUTHORIZED"
FAMILIES = ("prompt", "background")
IDENTITY_FIELDS = ("handoff_id", "context_id", "video_id", "source_sha256", "video_fusion_job_id")


def _read_private_permit(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        return None
    with path.open("rb") as stream:
        data = json.loads(stream.read(16 * 1024))
    if not isinstance(data, dict) or data.get("schema") != PERMIT_SCHEMA:
        return None
    if (data.get("limit_policy") != LIMIT_POLICY or data.get("limits") != dict.fromkeys(FAMILIES)
            or not isinstance(data.get("previous_authorization_id"), str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", data["previous_authorization_id"])
            or not isinstance(data.get("previous_task_id"), str)
            or not re.fullmatch(r"tsk-[a-zA-Z0-9_-]{1,124}", data["previous_task_id"])):
        return None
    return data


def _matches_binding(permit, packet, task, source, asset, review_id):
    if any(not permit.get(field) or permit[field] != packet.get(field) for field in IDENTITY_FIELDS):
        return False
    policy = task.get("context", {}).get("production", {}).get("videofusion_policy", {})
    proof = asset.get("legacy_reference", {}).get("videofusion_handoff", {})
    review = packet.get("video_fusion_review", {})
    return (review.get("confirmed_person_review") is True
            and review.get("handoff_id") == permit["handoff_id"]
            and review.get("video_fusion_job_id") == permit["video_fusion_job_id"]
            and review.get("source_sha256") == permit["source_sha256"]
            and review.get("result_sha256") == packet.get("person_rgba_sha256")
            and source.get("task_id") == task["id"] == asset.get("task_id")
            and source.get("sha256") == permit["source_sha256"]
            and policy.get("source_asset_id") == source["id"]
            and policy.get("person_asset_id") == asset["id"]
            and policy.get("person_review_id") == review_id
            and policy.get("handoff_id") == permit["handoff_id"]
            and asset.get("source_system") == "VideoFusionStudio"
            and proof.get("packet_sha256") == packet.get("_packet_sha256")
            and all(proof.get(field) == permit[field] for field in IDENTITY_FIELDS))


def _set_authorization(active, task_id, permit):
    if active.is_symlink():
        return False
    if active.is_file():
        authorization = json.loads(active.read_text(encoding="utf-8"))
        if (authorization.get("status") != "APPROVED" or authorization.get("scope") != PRODUCTION_SCOPE
                or authorization.get("limit_policy") != LIMIT_POLICY
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", authorization.get("id", ""))
                or any(family not in authorization.get("limits", {}) or authorization["limits"][family] is not None
                       for family in FAMILIES)):
            return False
    else:
        authorization = {"id": "auth-videofusion-" + permit["handoff_id"][:24], "status": "APPROVED",
            "scope": PRODUCTION_SCOPE, "limit_policy": LIMIT_POLICY, "limits": dict.fromkeys(FAMILIES),
            "task_ids": [], "approved_at": now(), "unknown_request_policy": "VERIFY_BEFORE_RETRY"}

    scoped = {family: _family_task_ids(authorization, family) for family in FAMILIES}
    if any(not isinstance(ids, list) for ids in scoped.values()):
        return False
    proof = {field: permit[field] for field in IDENTITY_FIELDS}
    proof.update(task_id=task_id, previous_task_id=permit["previous_task_id"],
                 previous_authorization_id=permit["previous_authorization_id"])
    bindings = authorization.setdefault("videofusion_bound_permits", {})
    previous = bindings.get(permit["handoff_id"])
    if previous is not None and previous != proof:
        return False
    if previous is not None and all(task_id in ids for ids in scoped.values()):
        return True
    task_ids_by_family = authorization.setdefault("task_ids_by_family", {})
    for family, ids in scoped.items():
        task_ids_by_family[family] = ids if task_id in ids else [*ids, task_id]
    bindings[permit["handoff_id"]] = proof

    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=active.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(authorization, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(active)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def bind_production_permit(settings, packet, task, source, asset, review_id):
    """Consume a task-scoped permit only after the matching approved packet is persisted."""
    if settings.app_mode != "integration" or getattr(settings, "integration_dry_run", True):
        return False
    storage = Path(settings.storage_root).resolve()
    permit_path = storage.parent / PERMIT_FILE
    directory = storage / "external_budget"
    if not permit_path.is_file() or directory.is_symlink():
        return False
    directory.mkdir(exist_ok=True)
    with (directory / "ledger.lock").open("a") as lock:
        lock_file(lock)
        permit = _read_private_permit(permit_path)
        if permit is None or not _matches_binding(permit, packet, task, source, asset, review_id):
            return False
        applied = permit_path.with_suffix(".applied.json")
        if applied.exists() or applied.is_symlink():
            return False
        if not _set_authorization(directory / "active.json", task["id"], permit):
            return False
        permit_path.replace(applied)
        return True
