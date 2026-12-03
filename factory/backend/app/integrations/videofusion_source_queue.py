"""Dispatch verified originals to the installed VideoFusion Studio."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, HTTPException

from app.config import STUDIO_ROOT
from app.domain import audit, find, new_id, now
from app.history_retirement import blocked_ids
from app.integrations.asset_registry import file_hash
from app.integrations.collector_review import verified_video_url
from app.integrations.production_service import DEFAULT_POLICY
from app.integrations.source_queue_guards import SourceQueueGuards
from app.integrations.source_review import fingerprint
from app.integrations.source_snapshot import is_snapshot, verify_snapshot
from app.integrations.videofusion_source_evidence import (
    FACTORY_OPERATOR_ADOPTION_KEY, FACTORY_OPERATOR_REASON, FACTORY_OPERATOR_SOURCE_TYPE, OPERATOR_DECISION,
    factory_operator_adoption_fingerprint, factory_operator_source_adopted,
)

MANIFEST_SCHEMA = "factory.videofusion-reviewed-sources.v1"
PROVIDER = "videofusion-studio"
ENGINE = "jianying-ui-rpa"
KEY = "review_production_queue"
PRODUCTION_ENGINES = frozenset({ENGINE})
JIAN_YING_ALPHA_SOURCES = frozenset({
    "jianying_embedded_alpha", "jianying_pixel_mask", "jianying_native_export_alpha",
})


def _jianying_capability_state(engine, backend):
    """Return separately verified RPA execution and export-profile capabilities."""
    receipt = backend.get("capability_receipt") if isinstance(backend, dict) else None
    implementation = "server.jianying_ui_matting.run_jianying_fine_ui"
    if (
        not isinstance(engine, dict)
        or not isinstance(backend, dict)
        or engine.get("id") != ENGINE
        or backend.get("id") != ENGINE
        or engine.get("implementation") != implementation
        or backend.get("implementation") != implementation
        or not isinstance(receipt, dict)
        or receipt.get("engine_id", ENGINE) != ENGINE
        or receipt.get("provider", "jianying-app-ui") not in {"jianying-app-ui", ENGINE}
        or engine.get("automatic_matting_mode") != "jianying-fine"
        or engine.get("capability_receipt") != receipt
    ):
        return {"execution_capable": False, "export_profile_verified": False}
    profile = receipt.get("export_profile")
    alpha = receipt.get("alpha")
    if not isinstance(alpha, dict):
        return {"execution_capable": False, "export_profile_verified": False}
    # Export-profile capability is optional for starting RPA execution; it is
    # independently required before the native result can enter review or
    # background production.
    if not isinstance(profile, dict):
        profile = {}
    resolution = str(profile.get("resolution") or "").casefold().replace(" ", "")
    frame_rate = str(profile.get("frame_rate") or "").casefold().replace("fps", "").replace("帧", "").strip()
    try:
        fps_verified = float(frame_rate) == 60.0
    except ValueError:
        fps_verified = False
    alpha_verified = alpha.get("verified") is True and alpha.get("source") in JIAN_YING_ALPHA_SOURCES
    export_profile_verified = (
        profile.get("verified") is True
        and profile.get("ultra_clear") is True
        and "1080p" in resolution
        and fps_verified
    )
    return {
        "execution_capable": alpha_verified,
        "export_profile_verified": export_profile_verified,
    }


# Only states emitted by the automatic Jianying/Alpha-gate contract may cross
# the Factory boundary.  Historic human-review states are retained as history
# but are never treated as approval evidence or a background-production gate.
NATIVE_STATES = {"queued", "running", "quality_failed", "failed", "handoff_pending", "handed_off", "handoff_failed", "recovery_blocked"}
LEGACY_MANUAL_STATES = frozenset({"awaiting_review", "approved"})
ACTIVE_RUN = {"queued", "running", "verifying"}
ACTIVE_BATCH = {"QUEUED", "RUNNING", "PAUSED"}
OPERATOR_ORIGIN = "ASSET_OPERATOR"
LOGGER = logging.getLogger(__name__)


def _hex(value, width):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{%d}" % width, value))


def _receipt(entry):
    keys = ("queue_id", "task_id", "source_asset_id", "source_sha256", "status", "provider", "origin", "review_id",
            "adoption_id", "message", "created_at", "error_code", "handoff_id", "native_queue_entry_id", "native_status", "job_id",
            "dispatch_recovery_attempts", "native_receipt_history", "operator_retry_attempts", "manual_retry_requested",
            "backend_execution")
    return {key: entry[key] for key in keys if key in entry}


def _legacy_cloud_result_unknown(task, source):
    """Read historical records without importing or invoking the retired AI path.

    A source with an unresolved old cloud request is not safe to submit to the
    new Jianying queue, but that safety check must not keep the old Factory
    cutout service alive.  This intentionally only reads persisted evidence.
    """
    context = task.get("context", {})
    source_sha256 = source.get("sha256")
    for attempt in context.get("production", {}).get("ai_composition_checks", []):
        identity = attempt.get("identity", {})
        vision = identity.get("vision_identity") or {}
        if (identity.get("sha256", {}).get("source") == source_sha256
                and vision.get("provider") == "cloud" and attempt.get("status") in {"STARTED", "UNKNOWN"}):
            return True
    for attempt in context.get("post_pixel_hand_reviews", []):
        identity = attempt.get("identity", {})
        if (identity.get("source_sha256") == source_sha256
                and identity.get("review_identity", {}).get("provider") == "cloud"
                and (attempt.get("status") == "OUTCOME_UNKNOWN" or attempt.get("external_request_in_flight") is True)):
            return True
    for attempt in context.get("ai_cleanup_resume_attempts", []):
        if (attempt.get("source_sha256") == source_sha256
                and (attempt.get("status") == "OUTCOME_UNKNOWN" or attempt.get("external_request_in_flight") is True)
                and attempt.get("review_identity", {}).get("provider") == "cloud"):
            return True
    for job in context.get("ai_cutout_jobs", []):
        if (job.get("provider") != "cloud" or job.get("source_sha256") != source_sha256
                or job.get("status") != "FAILED"):
            continue
        code = str(job.get("error_code") or "")
        if code in {"VISION_TIMEOUT", "VISION_CONNECTION_FAILED", "AI_VISION_TIMEOUT", "UNKNOWN_EXTERNAL_RESULT"} or code.startswith("VISION_HTTP_5"):
            return True
        if code in {"AI_INTERRUPTED", "AI_TOTAL_TIMEOUT"}:
            directory = Path(job.get("directory") or "")
            try:
                for request in directory.glob("**/model/**/request.json"):
                    value = json.loads(request.read_text())
                    if value.get("provider") == "cloud" and not (request.parent / "response.json").is_file():
                        return True
            except (OSError, ValueError, TypeError):
                return True
    return False


class VideoFusionSourceQueue:
    def __init__(self, production, runtime):
        self.production = production
        self.repository = production.repository
        self.settings = production.settings
        self.storage = Path(self.settings.storage_root).resolve()
        self.manifest = self.storage / "videofusion-reviewed-sources.json"
        self.origin = f"http://127.0.0.1:{runtime.port}"
        self.event = asyncio.Event()
        self.worker = None
        self.closing = False
        self.verified_files = {}

    def _native_data_root(self):
        # Factory and the embedded cutout runtime own one durable queue.  An
        # inherited environment value may point at an old standalone checkout
        # and must never redirect a material-page click there.
        return (STUDIO_ROOT / ".runtime" / "cutout").resolve()

    def start(self, *, resume_existing=True):
        if self.worker is None and not self.settings.integration_dry_run:
            self.worker = asyncio.create_task(self._loop(), name="videofusion-source-intake")

    def wake(self):
        self.event.set()

    async def shutdown(self):
        self.closing = True
        self.wake()
        if self.worker is not None:
            await self.worker

    @staticmethod
    def _retired_or_held(state, task, retired=None):
        if retired is None:
            retired, _ = blocked_ids(state)
        return task["id"] in retired or SourceQueueGuards.held(task)

    @staticmethod
    def _has_existing_cutout(state, task, *, explicit=False):
        context = task["context"]
        if explicit:
            # An old failed run must not prevent the user from selecting the
            # original for the current engine. Existing usable results do.
            legacy = any(str(job.get("status")).upper() not in {"FAILED", "CANCELLED", "REJECTED", "STOPPED"}
                         for job in context.get("ai_cutout_jobs", []))
            existing = any(row.get("task_id") == task["id"] and row.get("type") == "person"
                           and row.get("registry_status") == "registered"
                           and str(row.get("status")).lower() not in {"failed", "rejected", "media_deleted"}
                           and row.get("legacy_reference", {}).get("execution_scope") != "TECHNICAL_VALIDATION"
                           for row in state["assets"])
        else:
            legacy = bool(context.get("ai_cutout_jobs"))
            existing = any(run["task_id"] == task["id"] and run.get("stage") in {"cutout", "person"} for run in state["runs"])
        return bool(legacy or existing or context.get("production", {}).get("current_person_asset_id")
                    or any(row.get("task_id") == task["id"] for owner in state["tasks"]
                           for group in owner.get("context", {}).get("person_serial_queues", []) if group.get("status") == "ACTIVE"
                           for row in group["items"][group["cursor"]:]))

    @staticmethod
    def _approval(state, task, source, review_id):
        if not any(review["id"] == review_id and review["task_id"] == task["id"] and review["asset_id"] == source["id"]
                   and review.get("issues") == ["WATERMARK_UNVERIFIED"] and review.get("status") == "approved"
                   for review in state["reviews"]):
            return None
        record = next((value for value in task["context"].get("source_watermark_reviews", [])
                       if value.get("review_id") == review_id and value.get("asset_id") == source["id"]), None)
        if not record or record.get("status") != "approved" or record.get("operator") != "review_ui_confirmation":
            return None
        evidence = record.get("evidence") or {}
        result = task.get("collector_result") or {}
        context = task["context"].get("task_context") or {}
        if (record.get("confirmed_full_video_watermark_free") is not True or evidence.get("scope") != "SOURCE_WATERMARK_ONLY"
                or evidence.get("task_context") != context or context.get("task_id") != task["id"]
                or evidence.get("source_asset_id") != source["id"] or evidence.get("source_video_id") != task.get("source_video_id")
                or not _hex(source.get("sha256"), 64) or evidence.get("source_sha256") != source["sha256"]
                or evidence.get("full_decode_verified") is not True or evidence.get("source_size") != source.get("size")
                or evidence.get("legacy_video_id") != context.get("video_id") or source.get("legacy_video_id") != context.get("video_id")
                or evidence.get("legacy_video_url") != context.get("video_url") or source.get("legacy_context_id") != context.get("context_id")
                or evidence.get("production_rules_sha256") != task["context"].get("production_rules", {}).get("sha256")
                or result.get("decision_reason") != "watermark_unverified" or result.get("download_status") != "completed"
                or result.get("error_code") or fingerprint(result) != evidence.get("collector_result_sha256")
                or fingerprint(evidence) != record.get("fingerprint")):
            return None
        return record

    def record_source_approval(self, state, current_task, source_asset_id, review_id):
        policy = {**DEFAULT_POLICY, **state.get("settings", {}).get("production_policy", {})}
        if (not policy["auto_advance"] or not self.settings.production_recovery_enabled
                or self._retired_or_held(state, current_task) or current_task["status"] == "COMPLETED"
                or self._has_existing_cutout(state, current_task) or SourceQueueGuards.unknown(state, current_task["id"])):
            return None
        try:
            source = SourceQueueGuards.source(state, current_task, source_asset_id)
        except HTTPException:
            return None
        if not self._approval(state, current_task, source, review_id) or _legacy_cloud_result_unknown(current_task, source):
            return None
        prior = current_task["context"].get(KEY)
        if prior:
            if (prior.get("review_id") == review_id and prior.get("source_asset_id") == source_asset_id
                    and prior.get("source_sha256") == source["sha256"]):
                return _receipt(prior)
            if prior.get("status") in {"QUEUED", "DISPATCHING", "DISPATCHED"}:
                return None
        timestamp = now()
        entry = {"queue_id": new_id("review_queue"), "task_id": current_task["id"], "source_asset_id": source_asset_id,
                 "source_sha256": source["sha256"], "provider": PROVIDER, "origin": "WATERMARK", "review_id": review_id,
                 "status": "QUEUED", "created_at": timestamp, "enabled_at": timestamp,
                 "message": "原片无水印审核已保存，等待交接给 VideoFusion Studio。"}
        current_task["context"][KEY] = entry
        audit(state, "review_queue.enqueued", entry["queue_id"], entry["message"], current_task["id"])
        return _receipt(entry)

    @staticmethod
    def _asset_result(task, source, status, message, *, route=None, code=None, accepted=False, entry=None):
        return {"task_id": task["id"], "asset_id": source["id"], "accepted": accepted, "status": status,
                "code": code or status, "route": route or "/tasks/" + quote(task["id"], safe=""),
                "message": message, **({"queue_entry": _receipt(entry)} if entry else {})}

    @staticmethod
    def _operator_source(state, task, source):
        latest = next((row for row in reversed(state["assets"])
                       if row.get("task_id") == task["id"] and row.get("type") == "source"
                       and row.get("registry_status") == "registered"
                       and row.get("legacy_reference", {}).get("execution_scope") != "TECHNICAL_VALIDATION"), None)
        if (not latest or latest["id"] != source["id"] or not _hex(source.get("sha256"), 64)
                or source.get("status") in {"failed", "media_deleted"}):
            raise HTTPException(409, "VIDEOFUSION_SOURCE_CHANGED：请选择当前有有效文件的原片。")
        return source

    def _asset_start_check(self, state, asset_id):
        self.production._history_guard(asset_id=asset_id, state=state)
        source = find(state, "assets", asset_id)
        task = find(state, "tasks", source["task_id"])
        if source.get("type") != "source" or source.get("registry_status") != "registered":
            raise HTTPException(404, "SOURCE_ASSET_NOT_FOUND：请选择已登记的原始视频。")
        if task.get("execution_mode") != "integration":
            raise HTTPException(409, "REAL_TASK_REQUIRED：该原片没有真实生产任务。")
        effective = {**task, "status": "COLLECTED"} if task["status"] in {"QUARANTINED", "REJECTED"} else task
        if self._retired_or_held(state, effective) or task["context"].get("collection_identity", {}).get("status") == "DUPLICATE_SKIPPED":
            return task, source, self._asset_result(task, source, "BLOCKED", "当前任务已暂停、停止或采用手动生产。请查看任务详情。",
                                                    code="TASK_NOT_AVAILABLE")
        source = self._operator_source(state, task, source)
        if SourceQueueGuards.unknown(state, task["id"]) or _legacy_cloud_result_unknown(task, source):
            return task, source, self._asset_result(task, source, "BLOCKED", "现有外部请求的结果仍待核对。",
                                                    code="UNKNOWN_EXTERNAL_REQUEST")
        return task, source, None

    def _operator_manifest_entry(self, state, task, source, marker=None):
        context = task["context"]["task_context"]
        path = self._verified_file(source.get("external_path") or source["storage_path"], source["sha256"], size=source.get("size"))
        owner = self.storage / "projects" / task["project_id"] / "tasks" / task["id"] / "source"
        metadata = source.get("probe_metadata") or {}
        if (not path.is_relative_to(owner) or path == owner
                or not (metadata.get("full_decode_verified") is True or source.get("legacy_reference", {}).get("full_decode_verified") is True)
                or not verified_video_url(context.get("video_url"), context.get("video_id"))
                or source.get("source_url") != context["video_url"]):
            raise ValueError("VIDEOFUSION_OPERATOR_SOURCE_INVALID")
        if marker is None and is_snapshot(source):
            verify_snapshot(self.settings, task, source, state["runs"])
        ref_paths = context["product_images"]
        if not isinstance(ref_paths, list) or not 1 <= len(ref_paths) <= 6:
            raise ValueError("VIDEOFUSION_PRODUCT_REFERENCES_MISSING")
        if marker is None:
            refs = []
            for name in ref_paths:
                ref = Path(name)
                if (not ref.is_absolute() or ref.resolve(strict=True) != ref or not ref.is_relative_to(self.storage)
                        or ref.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"} or not 0 < ref.stat().st_size <= 20 * 1024 ** 2):
                    raise ValueError("VIDEOFUSION_REFERENCE_CONTEXT_CHANGED")
                digest = file_hash(ref)
                self._verified_file(name, digest)
                refs.append({"path": name, "sha256": digest})
            identity = {key: context[key] for key in ("context_id", "video_id")}
            identity["source_sha256"] = source["sha256"]
            handoff_id = hashlib.sha256("|".join(identity.values()).encode()).hexdigest()
            authorization = {"source_type": FACTORY_OPERATOR_SOURCE_TYPE, "watermark_attestation": "not_independently_verified",
                             "authorization_reference": new_id("adoption"), "task_id": task["id"], "source_asset_id": source["id"]}
            marker = {**identity, "handoff_id": handoff_id, "reference_images": refs, "authorization": authorization,
                      "screening": {"decision": OPERATOR_DECISION, "decision_reason": FACTORY_OPERATOR_REASON}}
            authorization["adoption_fingerprint"] = factory_operator_adoption_fingerprint(marker)
        else:
            for ref in marker["reference_images"]:
                self._verified_file(ref["path"], ref["sha256"])
        if not factory_operator_source_adopted({**task, "context": {**task["context"], FACTORY_OPERATOR_ADOPTION_KEY: marker}}, source):
            raise ValueError("VIDEOFUSION_OPERATOR_SOURCE_BINDING_CHANGED")
        return {**{key: context[key] for key in ("country", "keyword", "source_document", "source_row", "video_url")},
                **marker, "source_video": str(path)}

    def _queue_adoption(self, state, task, source):
        packet = self._operator_manifest_entry(state, task, source)
        marker = {key: value for key, value in packet.items()
                  if key in ("authorization", "screening", "context_id", "video_id", "handoff_id", "source_sha256", "reference_images")}
        adoption_id = marker["authorization"]["authorization_reference"]
        stamp = now()
        entry = {"queue_id": new_id("review_queue"), "task_id": task["id"], "source_asset_id": source["id"],
                 "source_sha256": source["sha256"], "provider": PROVIDER, "origin": OPERATOR_ORIGIN, "adoption_id": adoption_id,
                 "handoff_id": packet["handoff_id"], "status": "QUEUED", "created_at": stamp, "enabled_at": stamp,
                 "message": "人工选用已保存，等待 VideoFusion 精细抠像。"}
        audit(state, "videofusion.asset_source_adopted", adoption_id,
              json.dumps({"asset_id": source["id"], "previous_status": task["status"],
                          "collector_decision": (task.get("collector_result") or {}).get("decision"), "adoption": marker},
                         ensure_ascii=False, sort_keys=True), task["id"])
        task["context"].update({FACTORY_OPERATOR_ADOPTION_KEY: marker, KEY: entry})
        task.update(status="COLLECTED", current_stage="cutout", updated_at=stamp)
        return entry

    @staticmethod
    def _busy(state, task_id):
        return (any(run.get("task_id") == task_id and str(run.get("status")).lower() in ACTIVE_RUN for run in state["runs"])
                or any(SourceQueueGuards.batch_busy_for_task(batch, task_id)
                       for batch in state["batches"]))

    def _asset_intake(self, state, task, source, *, save=False):
        def result(status, message, **kwargs):
            return self._asset_result(task, source, status, message, **kwargs)
        task_id, asset_id = task["id"], source["id"]
        task_context = task["context"]
        queue_route = "/cutout"
        if task["status"] == "COMPLETED":
            return result("COMPLETED", "该原片的生产已完成，可查看现有成片。")

        entry = task_context.get(KEY)
        if entry and (entry.get("source_asset_id") != asset_id or entry.get("source_sha256") != source["sha256"]):
            return result("BLOCKED", "现有入队回执属于另一个原片版本，请查看任务详情。", code="VIDEOFUSION_SOURCE_BINDING_CHANGED")
        if entry and entry.get("provider") != PROVIDER:
            return result("BLOCKED", "这条原片已有旧抠像任务记录，请先查看该任务的处理结果。", code="LEGACY_CUTOUT_RECORD_EXISTS")

        if entry:
            try:
                packet = self._bound_packet(state, task, source, entry)
            except (OSError, ValueError, KeyError, TypeError):
                return result("BLOCKED", "原片、商品图或已有交接回执无法核验。",
                              code="VIDEOFUSION_SOURCE_EVIDENCE_CHANGED")
            if not packet or entry.get("handoff_id") not in (None, packet["handoff_id"]):
                return result("BLOCKED", "现有入队回执与当前原片不一致。", code="VIDEOFUSION_SOURCE_BINDING_CHANGED")
            if entry.get("error_code") == "VIDEOFUSION_EXPORT_PROFILE_UNVERIFIED":
                return result("BLOCKED", entry.get("message") or "剪映导出规格尚未核实，不能进入人物审核或背景生产。",
                              route=queue_route, code="VIDEOFUSION_EXPORT_PROFILE_UNVERIFIED", entry=entry)
            status = entry.get("native_status")
            if status in {"queued", "running"}:
                return result(status.upper(), entry["message"], route=queue_route, accepted=True, entry=entry)
            if status in LEGACY_MANUAL_STATES:
                return result("BLOCKED", "历史人工审核状态不能作为当前自动链路的通过依据；旧结果已保留，等待剪映精细抠像的真实 Alpha 门禁回执。",
                              route=queue_route, code="VIDEOFUSION_LEGACY_MANUAL_STATUS", entry=entry)
            if status == "quality_failed":
                return result("BLOCKED", "剪映精细抠像结果已保留，但真实 Alpha 质量门禁未通过；不会进入背景生产。",
                              route=queue_route, code="VIDEOFUSION_CUTOUT_QUALITY_FAILED", entry=entry)
            if status == "handoff_pending":
                return result("HANDOFF_PENDING", "剪映精细抠像已通过 Alpha 质量门禁，正在向背景生产交接。",
                              route=queue_route, accepted=True, entry=entry)
            if status == "handed_off":
                waiting = (task.get("context", {}).get("production") or {}).get("waiting") or {}
                if task.get("status") in {"WAITING_REVIEW", "WAITING_MANUAL", "FAILED"}:
                    wait_code = waiting.get("reason") or f"TASK_{task.get('status')}"
                    wait_msg = waiting.get("message") or "剪映抠像已交接，但下游生产已暂停或失败；请查看任务详情处理，不会静默重复提交。"
                    wait_stage = waiting.get("stage") or task.get("current_stage", "quality")
                    route = self.production.workflow_route(task_id, wait_stage) if wait_stage in {"quality", "review", "prompt", "background", "compose"} else f"/tasks/{task_id}"
                    return result("BLOCKED", f"剪映抠像已交接，但当前任务停留在 {task.get('status')}（{wait_code}）：{wait_msg}",
                                  route=route, code=wait_code, entry=entry)
                stage = task.get("current_stage", "prompt")
                route = self.production.workflow_route(task_id, stage) if stage in {"prompt", "background", "compose"} else f"/background?task={task_id}"
                return result("BACKGROUND_QUEUED", "剪映 Alpha 验收已真实交接；背景与合成队列正在按同一任务推进。",
                              route=route, accepted=True, entry=entry)
            if status == "handoff_failed":
                return result("BLOCKED", "剪映抠像结果已保留，但自动背景交接失败；请使用对应的一键修复核对票据，系统不会重复提交。",
                              route=queue_route, code="VIDEOFUSION_HANDOFF_FAILED", entry=entry)
            if status == "recovery_blocked":
                return result("BLOCKED", entry.get("message") or "剪映作业上次中断并已保留现场，请先核对后再处理。",
                              route=queue_route, code="VIDEOFUSION_RECOVERY_REQUIRED", entry=entry)
            if status == "failed":
                if not save:
                    return None
                if self._busy(state, task_id):
                    return result("BLOCKED", "该任务仍有处理中的操作；请等待完成后再重试。", route=queue_route,
                                  code="TASK_BUSY", entry=entry)
                history = list(entry.get("native_receipt_history", []))
                if entry.get("native_queue_entry_id") or entry.get("job_id"):
                    history.append({"queue_entry_id": entry.get("native_queue_entry_id"),
                                    "job_id": entry.get("job_id"), "status": status})
                attempts = entry.get("operator_retry_attempts", 0)
                if not isinstance(attempts, int) or attempts < 0:
                    attempts = 0
                entry = dict(entry)
                entry.update(status="QUEUED", native_status=None, native_queue_entry_id=None, job_id=None,
                             error_code=None, manual_retry_requested=True,
                             operator_retry_attempts=attempts + 1, native_receipt_history=history[-5:],
                             message="已保留上次失败记录；按同一原片 handoff 重新排队。")
                task_context[KEY] = entry
                audit(state, "review_queue.videofusion.retry_requested", entry["queue_id"], entry["message"], task_id)
                return result("QUEUED", entry["message"], route=queue_route, accepted=True, entry=entry)
            if entry["status"] in {"DISPATCHING", "DISPATCHED"}:
                return result("DISPATCH_PENDING", "正在核对现有 VideoFusion 入队回执。", route=queue_route, entry=entry)

        if self._busy(state, task_id) or self._has_existing_cutout(state, task, explicit=not entry or entry.get("origin") == OPERATOR_ORIGIN):
            stage = task.get("current_stage", "")
            route = self.production.workflow_route(task_id, stage) if stage in {"prompt", "background", "compose", "review"} else None
            return result("BLOCKED", "已有执行或人像记录，请查看原任务的当前阶段。", route=route, code="TASK_HAS_EXISTING_WORK")
        if self.closing or self.settings.integration_dry_run or not self.settings.production_recovery_enabled:
            return result("BLOCKED", "当前任务或自动推进配置尚未允许入队。", code="VIDEOFUSION_QUEUE_NOT_READY")
        if not save and not entry:
            return None
        try:
            saved = entry or self._queue_adoption(state, task, source)
        except (OSError, KeyError, TypeError, ValueError):
            return result("BLOCKED", "无法核验原片文件或已有商品上下文。请查看该素材的任务详情。",
                          code="VIDEOFUSION_SOURCE_EVIDENCE_CHANGED")
        if not saved or saved.get("status") != "QUEUED":
            return result("BLOCKED", "当前原片未取得有效排队回执。", code="VIDEOFUSION_QUEUE_NOT_READY")
        return result("QUEUED", "已登记到 VideoFusion 精细抠像队列，等待本机串行调度。", route=queue_route,
                      accepted=True, entry=saved)

    async def start_from_asset(self, asset_id):
        def check(state, *, save=False):
            task, source, blocked = self._asset_start_check(state, asset_id)
            return blocked or self._asset_intake(state, task, source, save=save)

        result = await asyncio.to_thread(lambda: check(self.repository.state()))
        if result is None:
            result = await asyncio.to_thread(self.repository.mutate, lambda state: check(state, save=True))
        if result["status"] in {"QUEUED", "RUNNING", "DISPATCH_PENDING"}:
            self.wake()
        return result

    async def enqueue(self, task_id, request):
        raise HTTPException(409, "VIDEOFUSION_SOURCE_REVIEW_REQUIRED：请通过已核验的原片水印审核交接")

    def get(self, task_id):
        task = self.repository.read_task(task_id)
        entry = (task or {}).get("context", {}).get(KEY)
        if not entry:
            raise HTTPException(404, "REVIEW_QUEUE_ENTRY_NOT_FOUND")
        return _receipt(entry)

    def _verified_file(self, filename, expected, *, size=None, mtime=None):
        if not isinstance(filename, str) or not _hex(expected, 64):
            raise ValueError("VIDEOFUSION_SOURCE_FILE_IDENTITY_INVALID")
        candidate = Path(filename)
        path = candidate.resolve(strict=True)
        if (not candidate.is_absolute() or candidate != path or not path.is_relative_to(self.storage)
                or not path.is_file()):
            raise ValueError("VIDEOFUSION_SOURCE_FILE_PATH_INVALID")
        before = path.stat()
        if (size is not None and size != before.st_size) or (mtime is not None and mtime != before.st_mtime_ns):
            raise ValueError("VIDEOFUSION_SOURCE_FILE_CHANGED")
        def key_for(stat):
            return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, expected)

        key = key_for(before)
        if self.verified_files.get(path) != key:
            if file_hash(path) != expected or key_for(path.stat()) != key:
                raise ValueError("VIDEOFUSION_SOURCE_FILE_CHANGED")
            if len(self.verified_files) >= 1024:
                self.verified_files.clear()
            self.verified_files[path] = key
        return path

    def _manifest_entry(self, state, task, source, approval):
        evidence = approval["evidence"]
        context = evidence["task_context"]
        bound_path = source.get("external_path") or source["storage_path"]
        if bound_path != evidence.get("source_path"):
            raise ValueError("VIDEOFUSION_SOURCE_PATH_CHANGED")
        path = self._verified_file(bound_path, source["sha256"], size=evidence["source_size"], mtime=evidence["source_mtime_ns"])
        check = approval.get("verification") or {}
        proof_path = self._verified_file(check.get("path"), check.get("sha256"))
        proof = json.loads(proof_path.read_bytes())
        proof_run = next((run for run in state["runs"] if run["id"] == check.get("verification_run_id")), {})
        proof_result = proof.get("result") or {}
        if (proof_run.get("task_id") != task["id"] or proof_run.get("stage") != "download" or proof_run.get("status") != "success"
                or proof.get("run_id") != proof_run["id"] or proof.get("evidence") != evidence or proof_result.get("status") != "READY"
                or any(proof.get(key) != 0 for key in ("search_count", "download_submission_count", "paid_requests"))
                or proof_result.get("asset", {}).get("sha256") != source["sha256"]
                or proof_result.get("asset", {}).get("path") != str(path)):
            raise ValueError("VIDEOFUSION_SOURCE_VERIFICATION_CHANGED")
        reference_images = evidence["product_image_hashes"]
        if not reference_images or [row["path"] for row in reference_images] != context["product_images"]:
            raise ValueError("VIDEOFUSION_REFERENCE_CONTEXT_CHANGED")
        for row in reference_images:
            self._verified_file(row["path"], row["sha256"])
        handoff_id = hashlib.sha256("|".join((context["context_id"], context["video_id"], source["sha256"])).encode()).hexdigest()
        return {**{key: context[key] for key in ("country", "keyword", "context_id", "source_document", "source_row", "video_id", "video_url")},
                "handoff_id": handoff_id, "source_video": str(path), "source_sha256": source["sha256"], "reference_images": reference_images,
                "screening": {"decision": "manual_review", "decision_reason": "watermark_unverified"},
                "authorization": {"source_type": "factory_watermark_review", "authorization_reference": approval["review_id"],
                                  "watermark_attestation": "human_full_video_watermark_free", "source_asset_id": source["id"],
                                  "task_id": task["id"], "review_fingerprint": approval["fingerprint"]}}

    def _write_manifest(self, entries):
        payload = json.dumps({"schema": MANIFEST_SCHEMA, "entries": entries}, ensure_ascii=False, sort_keys=True).encode()
        if self.manifest.is_file() and not self.manifest.is_symlink() and self.manifest.read_bytes() == payload:
            return
        with tempfile.NamedTemporaryFile(dir=self.storage, prefix=".videofusion-reviewed-", delete=False) as handle:
            staged = Path(handle.name)
            try:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                staged.replace(self.manifest)
            finally:
                staged.unlink(missing_ok=True)

    def _bound_packet(self, state, task, source, entry):
        if entry.get("origin") == OPERATOR_ORIGIN:
            if not factory_operator_source_adopted(task, source):
                return None
            marker = task["context"][FACTORY_OPERATOR_ADOPTION_KEY]
            if entry.get("adoption_id") == marker["authorization"]["authorization_reference"]:
                return self._operator_manifest_entry(state, task, source, marker)
        if entry.get("origin") == "WATERMARK":
            approved = self._approval(state, task, source, entry["review_id"])
            if approved:
                return self._manifest_entry(state, task, source, approved)
        return None

    def _entry_source(self, state, task, entry):
        if entry.get("origin") == OPERATOR_ORIGIN:
            return self._operator_source(state, task, find(state, "assets", entry["source_asset_id"]))
        return SourceQueueGuards.source(state, task, entry["source_asset_id"])

    @staticmethod
    def _recorded_native_mode(entry):
        execution = entry.get("backend_execution")
        if not isinstance(execution, dict):
            execution = {}
        return execution.get("matting_mode") or execution.get("mode") or entry.get("native_mode")

    @classmethod
    def _needs_canonicalization(cls, entry):
        """Whether a persisted entry names a retired cutout contract.

        A new, unclaimed queue entry has no engine receipt yet and is already
        canonical.  Only a concrete incompatible engine/mode or an old
        human-review native status is eligible for the controlled reset below.
        """
        execution = entry.get("backend_execution")
        engine_id = execution.get("engine_id") if isinstance(execution, dict) else None
        mode = cls._recorded_native_mode(entry)
        return (engine_id not in {None, ENGINE}
                or mode not in {None, "jianying-fine"}
                or entry.get("native_status") in LEGACY_MANUAL_STATES)

    @staticmethod
    def _matching_native_rows(rows, packet, media_id):
        return [row for row in rows if row.get("handoff_id") == packet["handoff_id"]
                and row.get("media_id") == media_id]

    def _canonicalize_legacy_entry(self, expected, packet, native_rows, media_id):
        """Retire a stale engine receipt without treating it as approval.

        This is intentionally narrower than generic retry: it requires a
        verified source packet, no unknown/busy task, no active native job for
        the same handoff, and one of the explicitly retired engine/manual
        markers.  The old identifiers stay in bounded history so an operator
        can diagnose them, while only a fresh canonical Jianying job may move
        toward automatic background production.
        """
        if not self._needs_canonicalization(expected):
            return expected
        matches = self._matching_native_rows(native_rows, packet, media_id)
        active = [row for row in matches if row.get("status") in ACTIVE_RUN]
        if active:
            # An active task may represent a request whose outcome is not yet
            # known.  Do not clear its receipt or submit another job.
            return self._update(expected, {
                "error_code": "VIDEOFUSION_LEGACY_NATIVE_ACTIVE",
                "message": "发现同一原片的旧原生抠像仍在运行；保留其回执，未切换或重复提交。",
            })
        unsupported = [row for row in matches if row.get("status") not in NATIVE_STATES | {"verifying"}]
        if unsupported:
            return self._update(expected, {
                "error_code": "VIDEOFUSION_LEGACY_NATIVE_STATUS",
                "message": "发现无法核验的旧原生抠像状态；保留记录，未自动采纳或重发。",
            })
        canonical_rows = []
        for row in matches:
            try:
                candidate = self._native_receipt([row], packet, media_id)
            except ValueError:
                continue
            if candidate is not None:
                canonical_rows.append(candidate)
        if len(canonical_rows) > 1:
            return self._update(expected, {
                "error_code": "VIDEOFUSION_QUEUE_IDENTITY_AMBIGUOUS",
                "message": "同一原片存在多个可核验的剪映队列回执；保留记录，未切换或重复提交。",
            })
        canonical_native = canonical_rows[0] if canonical_rows else None

        def change(state):
            task = find(state, "tasks", expected["task_id"])
            entry = task.get("context", {}).get(KEY)
            if (entry != expected or self._retired_or_held(state, task)
                    or SourceQueueGuards.unknown(state, task["id"])
                    or self._busy(state, task["id"])):
                return None
            source = self._entry_source(state, task, entry)
            if (source.get("sha256") != entry.get("source_sha256")
                    or not self._bound_packet(state, task, source, entry)
                    or _legacy_cloud_result_unknown(task, source)
                    or not self._needs_canonicalization(entry)):
                return None
            execution = entry.get("backend_execution") if isinstance(entry.get("backend_execution"), dict) else {}
            history = list(entry.get("native_receipt_history") or [])
            legacy = {
                "queue_entry_id": entry.get("native_queue_entry_id"),
                "job_id": entry.get("job_id"),
                "status": entry.get("native_status"),
                "engine_id": execution.get("engine_id"),
                "mode": self._recorded_native_mode(entry),
                "retired_at": now(),
                "reason": "retired_cutout_engine_or_manual_status",
            }
            if any(legacy.get(key) is not None for key in ("queue_entry_id", "job_id", "status", "engine_id", "mode")):
                history.append(legacy)
            canonicalization = {
                "version": "jianying-fine-entry-canonicalization-v1",
                "at": now(),
                "reason": "retired_cutout_engine_or_manual_status",
            }
            if canonical_native is not None:
                rebound = {
                    **entry,
                    "native_queue_entry_id": None,
                    "backend_execution": {
                        "engine_id": ENGINE,
                        "matting_mode": "jianying-fine",
                        "canonicalized_from": legacy,
                    },
                }
                entry.update(self._native_record_values(
                    rebound, packet, canonical_native,
                    export_profile_verified=canonical_native.get("export_profile_verified"), allow_rebind=True,
                ))
                entry.update(native_receipt_history=history[-5:], canonicalization=canonicalization,
                             dispatch_recovery_attempts=0)
            else:
                entry.update({
                    "provider": PROVIDER,
                    "handoff_id": packet["handoff_id"],
                    "status": "QUEUED",
                    "native_status": None,
                    "native_queue_entry_id": None,
                    "job_id": None,
                    "backend_execution": None,
                    "manual_retry_requested": False,
                    "dispatch_recovery_attempts": 0,
                    "native_receipt_history": history[-5:],
                    "canonicalization": canonicalization,
                    "error_code": None,
                    "message": "旧抠像引擎回执已隔离；将按同一原片证据交由内嵌剪映精细抠像队列重新核验。",
                })
            audit(state, "review_queue.videofusion.canonicalized", entry["queue_id"], entry["message"], task["id"])
            return dict(entry)

        return self.repository.mutate(change)

    def _stage(self):
        state = self.repository.state()
        retired, _ = blocked_ids(state)
        selectable = []
        for task in state["tasks"]:
            entry = task.get("context", {}).get(KEY) or {}
            if (entry.get("provider") != PROVIDER
                    or entry.get("origin") not in {"WATERMARK", OPERATOR_ORIGIN} or entry.get("task_id") != task["id"]
                    or self._retired_or_held(state, task, retired) or SourceQueueGuards.unknown(state, task["id"])):
                continue
            already_sent = entry.get("status") in {"DISPATCHING", "DISPATCHED"} or bool(entry.get("native_queue_entry_id"))
            explicit = entry["origin"] == OPERATOR_ORIGIN
            if task["status"] == "COMPLETED" or (not already_sent and self._has_existing_cutout(state, task, explicit=explicit)):
                continue
            try:
                source = self._entry_source(state, task, entry)
                if entry["source_sha256"] != source["sha256"] or _legacy_cloud_result_unknown(task, source):
                    continue
                packet = self._bound_packet(state, task, source, entry)
                if not packet or entry.get("handoff_id") not in (None, packet["handoff_id"]):
                    continue
            except (OSError, ValueError, KeyError, TypeError, HTTPException):
                continue
            selectable.append((entry, packet))
        selectable.sort(key=lambda pair: (pair[0]["created_at"], pair[0]["queue_id"]))
        self._write_manifest([packet for _, packet in selectable])
        return selectable

    def _update(self, expected, values, *, claim=False):
        if all(expected.get(key) == value for key, value in values.items()):
            return expected

        def change(state):
            task = find(state, "tasks", expected["task_id"])
            entry = task["context"].get(KEY)
            if entry != expected or self._retired_or_held(state, task) or SourceQueueGuards.unknown(state, task["id"]):
                return None
            source = self._entry_source(state, task, entry)
            if (source["sha256"] != entry["source_sha256"] or not self._bound_packet(state, task, source, entry)
                    or _legacy_cloud_result_unknown(task, source)):
                return None
            explicit = entry["origin"] == OPERATOR_ORIGIN
            if claim and (self.closing or not self.settings.production_recovery_enabled
                          or (not explicit and not state["settings"].get("production_policy", {}).get("auto_advance", DEFAULT_POLICY["auto_advance"]))
                          or task["status"] not in {"COLLECTED", "WAITING_REVIEW"} or self._has_existing_cutout(state, task, explicit=explicit)
                          or self._busy(state, task["id"])):
                return None
            entry.update(values)
            audit(state, "review_queue.videofusion." + entry["status"].lower(), entry["queue_id"], entry["message"], task["id"])
            return dict(entry)

        return self.repository.mutate(change)

    @staticmethod
    def _native_receipt(rows, packet, media_id):
        candidates = [row for row in rows if row.get("handoff_id") == packet["handoff_id"]]
        if not candidates:
            return None
        active = [row for row in candidates if row.get("status") != "failed"]
        if len(active) > 1 or any(row.get("media_id") != media_id for row in candidates):
            raise ValueError("VIDEOFUSION_QUEUE_IDENTITY_AMBIGUOUS")
        native = (active or candidates)[-1]
        if (native.get("status") not in NATIVE_STATES or not _hex(native.get("id"), 32)
                or (native.get("status") != "recovery_blocked" and not _hex(native.get("job_id"), 32))
                or (native.get("status") == "recovery_blocked" and native.get("job_id") is not None and not _hex(native.get("job_id"), 32))
                or (native.get("options") or {}).get("mode") != "jianying-fine"):
            raise ValueError("VIDEOFUSION_QUEUE_RECEIPT_INVALID")
        verified = native.get("export_profile_verified")
        return native | {"export_profile_verified": verified if isinstance(verified, bool) else None}

    @staticmethod
    def _native_record_values(entry, packet, native, *, export_profile_verified=None, allow_rebind=False):
        if not allow_rebind and entry.get("native_queue_entry_id") not in (None, native["id"]):
            raise ValueError("VIDEOFUSION_QUEUE_ENTRY_CHANGED")
        status = native["status"]
        profile_gate_failed = status in {"handoff_pending", "handed_off"} and export_profile_verified is not True
        message = {"queued": "已进入 VideoFusion Studio 抠像队列。", "running": "VideoFusion Studio 正在抠像。",
                   "quality_failed": "VideoFusion Studio 已保留抠像结果，质量未通过，等待人工查看与修复。",
                   "failed": "VideoFusion Studio 抠像失败，请查看该次运行。",
                   "handoff_pending": "剪映精细抠像已通过 Alpha 质量门禁，正在自动封装背景交接。",
                   "handed_off": "剪映精细抠像已通过 Alpha 质量门禁并已交接背景生产。",
                   "handoff_failed": "剪映精细抠像结果已保留，但自动背景交接失败。",
                   "recovery_blocked": "应用重启时剪映作业未完成，已保留原记录并暂停自动重试。"}[status]
        execution = dict(entry.get("backend_execution") or {})
        execution["export_profile_verified"] = export_profile_verified if isinstance(export_profile_verified, bool) else None
        if profile_gate_failed:
            message = "剪映 RPA 返回了可审核状态，但 1080p60/一键超清导出规格未核实；保留原结果，不进入人工通过或背景生产。"
        return {"provider": PROVIDER, "handoff_id": packet["handoff_id"], "status": "DISPATCHED",
                "native_status": status, "native_queue_entry_id": native["id"], "job_id": native["job_id"],
                "manual_retry_requested": False,
                "backend_execution": execution,
                "error_code": "VIDEOFUSION_EXPORT_PROFILE_UNVERIFIED" if profile_gate_failed else None,
                "message": message}

    def _record_native(self, entry, packet, native, *, export_profile_verified=None):
        return self._update(entry, self._native_record_values(
            entry, packet, native, export_profile_verified=export_profile_verified
        ))

    def _client(self):
        return httpx.AsyncClient(base_url=self.origin, trust_env=False, follow_redirects=False, timeout=30)

    async def _advance(self):
        staged = await asyncio.to_thread(self._stage)
        await self._dispatch(staged)

    async def _dispatch(self, staged):
        if not staged or self.closing:
            return
        async with self._client() as client:
            health = (await client.get("/api/health")).raise_for_status().json()
            expected_data_root = self._native_data_root()
            actual_data_root = health.get("data_root")
            try:
                identity_matches = (isinstance(actual_data_root, str)
                                    and Path(actual_data_root).expanduser().resolve() == expected_data_root)
            except (OSError, RuntimeError, ValueError):
                identity_matches = False
            if not identity_matches:
                message = ("VideoFusion 服务身份不匹配：其数据目录未证明为当前工作台的原生队列目录；"
                           "为避免向错误实例重复提交，暂不派发。")
                for entry, _ in staged:
                    if entry.get("status") in {"QUEUED", "DISPATCHING", "DISPATCHED"}:
                        await asyncio.to_thread(self._update, entry, {
                            "error_code": "VIDEOFUSION_RUNTIME_IDENTITY_MISMATCH", "message": message})
                return
            engine = health.get("engine") or {}
            engine_id = engine.get("id")
            backend = engine.get("backend") or {}
            engine_sha = engine.get("sha256")
            capability = _jianying_capability_state(engine, backend)
            rpa_execution_ready = capability["execution_capable"]
            if (health.get("cutout_only") is not True
                    or engine_id not in PRODUCTION_ENGINES
                    or engine.get("automatic_matting_mode") != "jianying-fine"
                    or engine.get("execution_ready") is not True
                    or backend.get("id") != engine_id
                    or backend.get("execution_ready") is not True
                    or backend.get("review_required") is not False
                    or backend.get("production_safe") is not False
                    or backend.get("independent") is not True
                    or backend.get("automatic_handoff_after_alpha_quality_gate") is not True
                    or engine.get("review_required") is not False
                    or engine.get("automatic_handoff_after_alpha_quality_gate") is not True
                    or engine.get("fallback_backend") is not None
                    or backend.get("fallback_allowed") is not False
                    # A parity failure is evidence against equivalence, not a
                    # failure of the UI RPA executor itself. It may still run
                    # as an explicitly unverified candidate only because this
                    # handoff always lands in the existing exact-person review.
                    or backend.get("parity_status") not in {"unverified", "failed"}
                    or backend.get("fine_status") != "unverified"
                    or not rpa_execution_ready
                    ):
                requested = engine.get("requested_backend") or backend
                reason = requested.get("reason") or backend.get("reason") or "剪映 RPA 能力回执、来源或待审候选契约不完整。"
                message = f"等待剪映 UI RPA 执行器：当前 {engine_id or '未知'}；{reason}"
                for entry, _ in staged:
                    if entry.get("status") == "QUEUED":
                        await asyncio.to_thread(self._update, entry, {
                            "error_code": "VIDEOFUSION_FINE_BACKEND_NOT_READY", "message": message})
                return
            media = (await client.get("/api/handoff")).raise_for_status().json()["media"]
            queue = (await client.get("/api/matting-queue")).raise_for_status().json()["entries"]
            for entry, packet in staged:
                matching = [row for row in media if row.get("handoff_id") == packet["handoff_id"]
                            and row.get("source_sha256") == packet["source_sha256"]
                            and (entry["origin"] != OPERATOR_ORIGIN or all(
                                row.get(key) == packet[key] for key in ("authorization", "screening")))]
                if len(matching) != 1 or not _hex(matching[0].get("id"), 32):
                    if entry["status"] in {"QUEUED", "DISPATCHING"}:
                        return
                    continue
                media_id = matching[0]["id"]
                try:
                    if self._needs_canonicalization(entry):
                        canonical = await asyncio.to_thread(self._canonicalize_legacy_entry, entry, packet, queue, media_id)
                        if not canonical:
                            # A concurrent change, a busy task or a source-evidence
                            # mismatch means the old receipt remains authoritative
                            # enough to block re-submission until it is resolved.
                            continue
                        entry = canonical
                        if self._needs_canonicalization(entry):
                            # The only possible outcome here is a retained active
                            # or unknown legacy native row.  Never POST a second
                            # job while it is present.
                            continue
                        if entry.get("native_queue_entry_id"):
                            # A current canonical native receipt was found and
                            # rebound atomically above. It already owns this
                            # handoff; nothing may be submitted again.
                            continue
                        # The canonicalization gate established that any old rows
                        # for this handoff are terminal. They are history, not a
                        # current Jianying receipt, so do not let them prevent the
                        # one idempotent canonical submission below.
                        queue = [row for row in queue if row not in self._matching_native_rows(queue, packet, media_id)]
                    native = self._native_receipt(queue, packet, media_id)
                    if native and not (native.get("status") == "failed"
                                       and entry.get("manual_retry_requested") is True
                                       and entry.get("status") == "QUEUED"):
                        await asyncio.to_thread(self._record_native, entry, packet, native,
                                                export_profile_verified=native.get("export_profile_verified"))
                        continue
                except ValueError as exc:
                    LOGGER.info("VideoFusion source handoff entry skipped (%s): %s", entry.get("task_id"), exc)
                    continue
                retryable_missing = (
                    entry.get("status") == "DISPATCHING"
                    or (entry.get("status") == "DISPATCHED" and entry.get("native_status") in {"queued", "running"})
                )
                if retryable_missing:
                    attempts = entry.get("dispatch_recovery_attempts", 0)
                    if not isinstance(attempts, int) or attempts < 0:
                        attempts = 0
                    if attempts >= 1:
                        await asyncio.to_thread(self._update, entry, {
                            "error_code": "VIDEOFUSION_NATIVE_RECEIPT_NOT_VISIBLE",
                            "message": "原生服务缺少此前确认的队列回执；已完成一次幂等恢复核对，请检查 VideoFusion 服务数据目录与持久化日志。"})
                        continue

                    history = list(entry.get("native_receipt_history", []))
                    if entry.get("native_queue_entry_id") or entry.get("job_id"):
                        history.append({"queue_entry_id": entry.get("native_queue_entry_id"),
                                        "job_id": entry.get("job_id"),
                                        "status": entry.get("native_status")})
                    # A prior receipt is retained for diagnosis but is no longer
                    # authoritative after the exact handoff identity vanished.
                    # Re-enqueue is safe only because VideoFusion deduplicates
                    # active entries by this handoff_id under its queue lock.
                    claimed = await asyncio.to_thread(self._update, entry, {
                        "status": "DISPATCHING", "native_status": None,
                        "native_queue_entry_id": None, "job_id": None,
                        "native_receipt_history": history[-5:],
                        "dispatch_recovery_attempts": attempts + 1,
                        "error_code": None,
                        "message": "未找到同一原片交接的原生队列回执，正在按原 handoff 身份执行一次幂等恢复。"
                    }, claim=True)
                    if not claimed:
                        return
                    reply = (await client.post("/api/matting", json={"id": media_id, "handoff_id": packet["handoff_id"],
                                                                      "automated_handoff": True})).raise_for_status().json()
                    queue = (await client.get("/api/matting-queue")).raise_for_status().json()["entries"]
                    native = self._native_receipt(queue, packet, media_id)
                    if native and native["id"] == reply.get("queue_entry_id") and native["job_id"] == reply.get("job_id"):
                        await asyncio.to_thread(self._record_native, claimed, packet, native,
                                                export_profile_verified=native.get("export_profile_verified"))
                    else:
                        await asyncio.to_thread(self._update, claimed, {
                            "error_code": "VIDEOFUSION_NATIVE_RECEIPT_NOT_VISIBLE",
                            "message": "同一 handoff 的恢复提交已返回，但原生队列未返回可核验的匹配回执；任务保持待核对状态。"})
                    return
                if entry.get("status") == "DISPATCHING":
                    return
                if entry["status"] != "QUEUED" or self.closing:
                    continue
                claimed = await asyncio.to_thread(self._update, entry, {
                    "provider": PROVIDER, "status": "DISPATCHING", "handoff_id": packet["handoff_id"],
                    "backend_execution": {
                        "engine_id": engine_id, "model_sha256": engine_sha,
                        "matting_mode": "jianying-fine",
                        "canonical_profile_sha256": backend.get("canonical_profile_sha256"),
                        "review_required": False, "automatic_handoff_after_alpha_quality_gate": True,
                        "parity_status": backend.get("parity_status"),
                        "fine_status": backend.get("fine_status", "unverified"),
                        "execution_capable": True,
                        "export_profile_verified": None,
                        "export_profile_capability_advertised": capability["export_profile_verified"],
                        "capability_receipt": backend.get("capability_receipt"),
                    },
                    "message": "正在确认 VideoFusion Studio 入队回执。"}, claim=True)
                if not claimed:
                    return
                # Once claimed, recover through the native queue only. A dropped
                # HTTP response does not prove that the POST was not executed.
                reply = (await client.post("/api/matting", json={
                    "id": media_id,
                    "handoff_id": packet["handoff_id"],
                    "automated_handoff": True,
                    "manual_retry": bool(claimed.get("manual_retry_requested") is True),
                })).raise_for_status().json()
                queue = (await client.get("/api/matting-queue")).raise_for_status().json()["entries"]
                native = self._native_receipt(queue, packet, media_id)
                if native and native["id"] == reply.get("queue_entry_id") and native["job_id"] == reply.get("job_id"):
                    await asyncio.to_thread(self._record_native, claimed, packet, native,
                                            export_profile_verified=native.get("export_profile_verified"))
                return

    async def _loop(self):
        while not self.closing:
            self.event.clear()
            try:
                await self._advance()
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, HTTPException) as exc:
                LOGGER.info("VideoFusion source handoff waiting: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self.event.wait(), 5)
            except TimeoutError:
                continue


def create_videofusion_source_queue_router(intake):
    """Expose read status while blocking the retired direct AI queue API."""
    router = APIRouter(prefix="/api/review-production-queue", tags=["jianying-source-queue"])

    @router.post("/tasks/{task_id}", status_code=409)
    async def enqueue(task_id: str):
        await intake.enqueue(task_id, None)
        raise AssertionError("unreachable")

    @router.get("/tasks/{task_id}")
    async def status(task_id: str):
        return await asyncio.to_thread(intake.get, task_id)

    return router
