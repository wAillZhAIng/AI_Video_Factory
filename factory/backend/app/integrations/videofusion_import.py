"""Import human-approved VideoFusion cutouts into Factory's verified person queue."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import math
import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from app.config import RUNTIME_ROOT
from app.domain import find, new_id, now
from app.history_retirement import require_execution
from app.integrations.asset_registry import file_hash
from app.integrations.contracts import CollectorInput
from app.integrations.completed_videos import PERSON_APPROVAL_POLICY
from app.integrations.external_budget import ExternalBudgetExceeded
from app.integrations.jianying_export_import import JianyingExportPersonImporter
from app.integrations.source_queue_guards import SourceQueueGuards
from app.integrations.videofusion_admission import VideoFusionAdmission
from app.integrations.videofusion_production_permit import bind_production_permit
from app.integrations.videofusion_source_evidence import (
    factory_operator_source_adopted, factory_watermark_source_approved, operator_source_adopted, source_admission_kind,
)
from app.integrations.videofusion_contract import (
    AUTOMATIC_COMPOSITION_POLICY, AUTOMATIC_CUTOUT_REVIEW, AUTOMATIC_PACKET_SCHEMA,
    AUTOMATIC_POLICY_ID, AUTOMATIC_POLICY_SCHEMA, AUTOMATIC_PRODUCTION_SCHEMA,
    automatic_packet_review_valid,
)


PACKET_SCHEMA = "videofusion.person-approved.v1"
VERSION_PACKET_SCHEMA = "videofusion.person-approved.v2"
VERSION_QUEUE_KEY = "videofusion_version_imports"
# VideoFusion's local, decoded FFV1 tracks can be much larger than the
# compressed upload. Only these two tracks from a verified packet use this cap.
MAX_EXPORTED_TRACK_BYTES = 32 * 1024 ** 3
EXPORTED_TRACK_KEYS = frozenset({"person_rgb_video", "person_alpha_video", "person_rgba_video"})


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _approval_version_id(packet: dict) -> str:
    identity = {"schema": "videofusion.person-approval-version.v1",
        "source_handoff_id": packet.get("source_handoff_id"), "source_sha256": packet.get("source_sha256"),
        "video_fusion_job_id": packet.get("video_fusion_job_id"), "person_rgba_sha256": packet.get("person_rgba_sha256")}
    if any(not isinstance(identity[key], str) or not re.fullmatch(r"[0-9a-f]{64}", identity[key])
           for key in ("source_handoff_id", "source_sha256", "person_rgba_sha256")):
        raise HTTPException(422, "VIDEO_FUSION_VERSION_IDENTITY_INVALID")
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


class VideoFusionImportService:
    def __init__(self, repository, production, settings, *, person_importer=None):
        """Consume a verified embedded-Jianying packet.

        Importing a person never uses a manual-composition service, route, or
        state machine.  The explicit signature intentionally prevents a stale
        caller from passing a legacy renderer back into this handoff boundary.
        """
        self.repository = repository
        self.production = production
        self.settings = settings
        self.person_importer = person_importer or JianyingExportPersonImporter(production)
        self.admission = VideoFusionAdmission(repository, production.registry, settings)
        # The embedded cutout service and Factory watcher share this one
        # workbench-owned directory.  An inherited environment value may point
        # at an old standalone checkout, so it is deliberately ignored.
        self.root = (RUNTIME_ROOT / "approved").resolve()
        self._stop = asyncio.Event()
        self._seen: dict[str, tuple[int, int]] = {}
        self._retry_after: dict[str, tuple[tuple[int, int], float]] = {}
        self._import_lock = asyncio.Lock()

    def _allowed(self, path: Path) -> Path:
        path = path.expanduser()
        if path.is_symlink():
            raise HTTPException(403, "VIDEO_FUSION_PACKET_SYMLINK")
        path = path.resolve(strict=True)
        if not path.is_file() or not path.is_relative_to(self.root):
            raise HTTPException(403, "VIDEO_FUSION_PACKET_ROOT_INVALID")
        return path

    def _read_packet(self, packet_path: str | Path) -> tuple[Path, dict]:
        raw_path = Path(packet_path).expanduser()
        if raw_path.parent.is_symlink() or ".." in raw_path.parts:
            raise HTTPException(403, "VIDEO_FUSION_PACKET_ROOT_INVALID")
        path = self._allowed(raw_path)
        if (path.name != "videofusion_approval.json" or path.parent.parent != self.root
                or not re.fullmatch(r"[a-f0-9]{64}", path.parent.name)):
            raise HTTPException(403, "VIDEO_FUSION_PACKET_ROOT_INVALID")
        try:
            limit = 256 * 1024
            with path.open("rb") as stream:
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("packet too large")
            packet = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise HTTPException(422, "VIDEO_FUSION_PACKET_INVALID") from exc
        if (not isinstance(packet, dict)
                or packet.get("schema") not in {PACKET_SCHEMA, VERSION_PACKET_SCHEMA, AUTOMATIC_PACKET_SCHEMA}
                or packet.get("status") != "READY"):
            raise HTTPException(422, "VIDEO_FUSION_PACKET_SCHEMA_INVALID")
        handoff_id = packet.get("handoff_id")
        automatic = packet.get("schema") == AUTOMATIC_PACKET_SCHEMA
        versioned = packet.get("schema") in {VERSION_PACKET_SCHEMA, AUTOMATIC_PACKET_SCHEMA}
        if (packet.get("approval_version_id") if versioned else handoff_id) != path.parent.name:
            raise HTTPException(422, "VIDEO_FUSION_HANDOFF_ID_INVALID")
        for key, pattern in (("context_id", r"[a-f0-9]{16,64}"), ("video_id", r"[0-9]{1,30}"),
                             ("video_fusion_job_id", r"[a-f0-9]{32}")):
            if not isinstance(packet.get(key), str) or not re.fullmatch(pattern, packet[key]):
                raise HTTPException(422, "VIDEO_FUSION_PACKET_IDENTITY_INVALID")
        try:
            source_identity = CollectorInput(country=packet["country"], keyword=packet["keyword"],
                product_images=["packet"], context_id=packet["context_id"], video_id=packet["video_id"],
                video_url=packet["video_url"])
            if not source_identity.video_url or source_identity.country != packet["country"] or source_identity.keyword != packet["keyword"]:
                raise ValueError("incomplete identity")
        except (ValueError, KeyError, TypeError) as exc:
            raise HTTPException(422, "VIDEO_FUSION_PACKET_IDENTITY_INVALID") from exc
        identity = "|".join((str(packet.get("context_id") or ""), str(packet.get("video_id") or ""),
                             str(packet.get("source_sha256") or "")))
        if hashlib.sha256(identity.encode("utf-8")).hexdigest() != handoff_id:
            raise HTTPException(409, "VIDEO_FUSION_HANDOFF_IDENTITY_MISMATCH")
        if versioned and (packet.get("source_handoff_id") != handoff_id
                or packet.get("approval_version_id") != _approval_version_id(packet)):
            raise HTTPException(409, "VIDEO_FUSION_VERSION_IDENTITY_MISMATCH")
        if source_admission_kind(packet) is None:
            raise HTTPException(409, "VIDEO_FUSION_SOURCE_ADMISSION_INVALID")
        review = packet.get("video_fusion_review")
        if automatic:
            if not automatic_packet_review_valid(packet):
                raise HTTPException(409, "VIDEO_FUSION_AUTOMATIC_RECEIPT_INVALID")
            self._verify_automatic_source_entry(packet)
        elif (not isinstance(review, dict) or review.get("confirmed_person_review") is not True
              or review.get("handoff_id") != handoff_id
              or review.get("video_fusion_job_id") != packet.get("video_fusion_job_id")
              or review.get("source_sha256") != packet.get("source_sha256")
              or review.get("result_sha256") != packet.get("person_rgba_sha256")):
            raise HTTPException(409, "VIDEO_FUSION_REVIEW_RECEIPT_INVALID")
        paths = {}
        for key, hash_key in (("source_video", "source_sha256"), ("person_rgb_video", "person_rgb_sha256"),
                              ("person_alpha_video", "person_alpha_sha256"), ("person_rgba_video", "person_rgba_sha256")):
            filename = packet.get(key)
            if not isinstance(filename, str) or not filename or Path(filename).name != filename or filename in {".", ".."}:
                raise HTTPException(422, "VIDEO_FUSION_MEDIA_PATH_INVALID")
            candidate = self._allowed(path.parent / filename)
            limit = MAX_EXPORTED_TRACK_BYTES if key in EXPORTED_TRACK_KEYS else self.settings.manual_import_max_bytes
            if candidate.stat().st_size > limit:
                raise HTTPException(413, "VIDEO_FUSION_PACKET_MEDIA_TOO_LARGE")
            if (candidate.parent != path.parent or not candidate.stat().st_size
                    or _sha256(candidate) != packet.get(hash_key)):
                raise HTTPException(409, "VIDEO_FUSION_MEDIA_HASH_MISMATCH")
            paths[key] = candidate
        if len(set(paths.values())) != len(paths):
            raise HTTPException(422, "VIDEO_FUSION_MEDIA_PATH_INVALID")
        packet["_verified_paths"] = paths
        packet["_packet_sha256"] = hashlib.sha256(raw).hexdigest()
        packet["_versioned"] = versioned
        packet["_automatic"] = automatic
        packet["_ticket_id"] = packet["approval_version_id"] if versioned else handoff_id
        return path, packet

    def _verify_automatic_source_entry(self, packet):
        """Bind an automatic export to the exact Factory manifest row it ran."""
        root = Path(self.settings.storage_root).resolve()
        manifest = root / "videofusion-reviewed-sources.json"
        try:
            if manifest.is_symlink() or manifest.resolve(strict=True).parent != root:
                raise ValueError("manifest path")
            raw = manifest.read_bytes()
            if len(raw) > 8 * 1024 * 1024:
                raise ValueError("manifest size")
            document = json.loads(raw)
            if document.get("schema") != "factory.videofusion-reviewed-sources.v1" or not isinstance(document.get("entries"), list):
                raise ValueError("manifest schema")
            entries = [row for row in document["entries"] if isinstance(row, dict)
                       and row.get("handoff_id") == packet["handoff_id"]
                       and row.get("source_sha256") == packet["source_sha256"]
                       and row.get("context_id") == packet["context_id"]
                       and row.get("video_id") == packet["video_id"]]
            if len(entries) != 1:
                raise ValueError("manifest identity")
            entry = entries[0]
            encoded = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            if hashlib.sha256(encoded).hexdigest() != packet.get("source_entry_sha256"):
                raise ValueError("manifest digest")
            if any(entry.get(key) != packet.get(key) for key in ("country", "keyword", "video_url", "authorization", "screening", "reference_images")):
                raise ValueError("manifest binding")
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise HTTPException(409, "VIDEO_FUSION_AUTOMATIC_SOURCE_ENTRY_INVALID") from exc

    def _resolve_packet_source(self, packet, *, already_imported):
        if not packet.get("_versioned") or source_admission_kind(packet) in {"factory-operator", "factory-watermark"}:
            return self.admission.resolve(packet, already_imported=already_imported)
        state = self.repository.state()
        existing = self.admission._matching_task(state, packet)
        if existing is None:
            return self.admission.resolve(packet, already_imported=already_imported)
        try:
            require_execution(state, task_ids=[existing[0]["id"]])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        # Source admission is stable; packet SHA is now checked per result
        # version. Revalidate the same source/product/admission evidence rather
        # than rewriting the first admission's historical packet binding.
        self.admission._trusted_entry(packet)
        return self.admission._verify_existing(existing, packet)

    @staticmethod
    def _waitable_version_error(error):
        detail = str(getattr(error, "detail", ""))
        return isinstance(error, HTTPException) and error.status_code == 409 and (
            detail.startswith(("VIDEO_FUSION_TASK_BUSY", "TASK_ALREADY_RUNNING", "UNKNOWN_EXTERNAL_REQUEST", "UNKNOWN_EXTERNAL_RESULT")))

    def _version_record(self, task_id, packet):
        task = find(self.repository.state(), "tasks", task_id)
        return task.get("context", {}).get("production", {}).get(VERSION_QUEUE_KEY, {}).get(packet["_ticket_id"])

    def _save_version_state(self, task_id, source, packet_file, packet, *, status, reason=None,
                            asset_id=None, review_id=None, response=None):
        def save(current):
            task = find(current, "tasks", task_id)
            source_asset = find(current, "assets", source["id"])
            if source_asset.get("task_id") != task_id or source_asset.get("sha256") != packet["source_sha256"]:
                raise HTTPException(409, "VIDEO_FUSION_IMPORT_BINDING_CHANGED")
            entries = task.setdefault("context", {}).setdefault("production", {}).setdefault(VERSION_QUEUE_KEY, {})
            record = entries.get(packet["_ticket_id"])
            if record and (record.get("packet_sha256") != packet["_packet_sha256"]
                    or record.get("source_asset_id") != source["id"]):
                raise HTTPException(409, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED")
            if record is None:
                record = entries[packet["_ticket_id"]] = {"approval_version_id": packet["_ticket_id"],
                    "source_handoff_id": packet["handoff_id"], "packet_sha256": packet["_packet_sha256"],
                    "packet_path": str(packet_file), "source_asset_id": source["id"],
                    "source_sha256": packet["source_sha256"], "video_fusion_job_id": packet["video_fusion_job_id"],
                    "result_sha256": packet["person_rgba_sha256"], "created_at": now()}
            record.update(status=status, wait_reason=reason, updated_at=now())
            if asset_id is not None:
                record["asset_id"] = asset_id
            if review_id is not None:
                record["review_id"] = review_id
            if response is not None:
                record["response"] = response
        self.repository.mutate(save)

    def _waiting_version(self, task, source, packet_file, packet, error, *, asset_id=None, review_id=None):
        status = "IMPORTED_WAITING_PRODUCTION" if asset_id else "WAITING_IMPORT"
        response = {"status": status, "packet_path": str(packet_file), "handoff_id": packet["handoff_id"],
            "source_handoff_id": packet["handoff_id"], "approval_version_id": packet["_ticket_id"],
            "task_id": task["id"], "asset_id": asset_id, "review_id": review_id,
            "wait_reason": str(error.detail), "adopted": False if not asset_id else None}
        self._save_version_state(task["id"], source, packet_file, packet, status=status,
            reason=str(error.detail), asset_id=asset_id, review_id=review_id)
        return response

    def _pending_version_path(self, packet):
        # The lightweight watcher can be constructed in read-only bootstrap
        # checks before a repository is attached.  Such a watcher has no
        # persisted version queue to consult, so it must not claim a packet is
        # pending merely because that optional dependency is absent.
        if not hasattr(self, "repository"):
            return False
        key = packet.parent.name
        return any(record.get("packet_path") == str(packet.resolve())
                   and record.get("status") in {"WAITING_IMPORT", "IMPORTED_WAITING_PRODUCTION"}
                   for task in self.repository.state().get("tasks", [])
                   for identifier, record in task.get("context", {}).get("production", {}).get(VERSION_QUEUE_KEY, {}).items()
                   if identifier == key)

    def _prior_import(self, handoff_id: str):
        return next((row for row in self.repository.state().get("audits", [])
                     if row.get("action") in {"videofusion.person_imported", "videofusion.person_auto_imported"}
                     and row.get("entity_id") == handoff_id), None)

    def _recover_uploaded_asset(self, task_id: str, packet: dict):
        """Find an upload that completed before its handoff audit was committed."""
        matches = []
        for asset in self.repository.state().get("assets", []):
            if (asset.get("task_id") != task_id or asset.get("type") != "person"
                    or asset.get("source_system") not in {"VideoFusionPersonImport", "FactoryManualUpload"}
                    or asset.get("registry_status") != "registered"):
                continue
            reference = asset.get("legacy_reference", {})
            try:
                manifest_path = self.production.registry.allowed_path(reference["manifest_path"])
                if not manifest_path.is_file() or file_hash(manifest_path) != reference.get("manifest_sha256"):
                    continue
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (HTTPException, OSError, ValueError, KeyError):
                continue
            if (manifest.get("workflow_source") in {"jianying_export_import", "manual_import"}
                    and manifest.get("source_sha256") == packet.get("person_rgb_sha256")
                    and manifest.get("alpha_source_sha256") == packet.get("person_alpha_sha256")):
                matches.append(asset)
        if len(matches) > 1:
            raise HTTPException(409, "VIDEO_FUSION_IMPORT_RECOVERY_AMBIGUOUS")
        return matches[0] if matches else None

    def _check_task_available(self, current, task, source, *, uploaded_asset_id=None, packet=None, allow_version_replacement=False):
        task_id = task["id"]
        try:
            require_execution(current, task_ids=[task_id])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        production = task.get("context", {}).get("production", {})
        bound_person = production.get("current_person_asset_id")
        if bound_person and bound_person != uploaded_asset_id:
            previous = next((row for row in current["assets"] if row["id"] == bound_person), {})
            proof = previous.get("legacy_reference", {}).get("videofusion_handoff", {})
            if not (allow_version_replacement and packet and packet.get("_versioned")
                    and previous.get("task_id") == task_id and previous.get("source_system") == "VideoFusionStudio"
                    and proof.get("handoff_id") == packet["handoff_id"] and proof.get("source_sha256") == source["sha256"]):
                raise HTTPException(409, "VIDEO_FUSION_PERSON_VERSION_CONFLICT")
        factory_adopted = bool(packet and factory_operator_source_adopted(task, source, packet))
        if packet and source_admission_kind(packet) == "factory-operator" and not factory_adopted:
            raise HTTPException(409, "VIDEO_FUSION_FACTORY_OPERATOR_ADOPTION_CHANGED")
        if packet and packet.get("_versioned") and task["status"] in {"RUNNING", "QUEUED"}:
            raise HTTPException(409, "VIDEO_FUSION_TASK_BUSY")
        allowed_statuses = {"COLLECTED", "WAITING_REVIEW", "FAILED"}
        if packet and packet.get("_versioned"):
            allowed_statuses.update({"COMPLETED", "WAITING_MANUAL"})
        if (task["status"] not in allowed_statuses
                or production.get("requested_action") in {"pause", "cancel"}
                or production.get("asset_family_deleted")
                or (task.get("collector_result", {}).get("decision") != "accepted"
                    and not operator_source_adopted(task, source)
                    and not (packet and factory_watermark_source_approved(current, task, source, packet)))
                or (not factory_adopted and any(
                    row.get("asset_id", source["id"]) == source["id"] and row.get("status") in {"pending", "manual", "rejected"}
                    for row in task.get("context", {}).get("source_watermark_reviews", [])))):
            raise HTTPException(409, "VIDEO_FUSION_TASK_NOT_READY")
        if (any(row["task_id"] == task_id and row["status"] in {"queued", "running", "verifying"}
                for row in current["runs"])
                or any(SourceQueueGuards.batch_busy_for_task(row, task_id)
                       for row in current["batches"])
                or any(group.get("status") == "ACTIVE"
                       and not (owner.get("id") == task_id and task.get("status") in {"FAILED", "WAITING_REVIEW", "COMPLETED"})
                       and any(item.get("task_id") == task_id
                       for item in group.get("items", [])[group.get("cursor", 0):])
                       for owner in current["tasks"] for group in owner.get("context", {}).get("person_serial_queues", []))):
            raise HTTPException(409, "VIDEO_FUSION_TASK_BUSY")
        self.production._assert_manual_person_no_unknown_external(current, task_id, source)

    def _bind_import(self, task, source, asset, packet):
        handoff_id = packet["handoff_id"]
        ticket_id = packet["_ticket_id"]
        automatic = packet.get("_automatic") is True
        # This is the registered-asset proof contract consumed by the existing
        # registry/production workers, independent of the export envelope.
        proof = {"schema": AUTOMATIC_PACKET_SCHEMA if automatic else PACKET_SCHEMA, "handoff_id": handoff_id,
                 "packet_sha256": packet["_packet_sha256"], "source_asset_id": source["id"],
                 "source_sha256": packet["source_sha256"], "bound_source_sha256": source["sha256"],
                 "context_id": packet["context_id"],
                 "video_id": packet["video_id"],
                 "input_rgb_sha256": packet["person_rgb_sha256"], "input_alpha_sha256": packet["person_alpha_sha256"],
                 "registered_rgb_sha256": asset["sha256"],
                 "registered_alpha_sha256": asset.get("legacy_reference", {}).get("alpha_sha256"),
                 "rgba_sha256": packet["person_rgba_sha256"], "reviewed_at": packet["video_fusion_review"].get("reviewed_at"),
                 "video_fusion_job_id": packet["video_fusion_job_id"],
                 "authorization": packet["authorization"], "screening": packet["screening"]}
        if packet.get("_versioned"):
            proof.update(packet_schema=packet["schema"], source_handoff_id=handoff_id, approval_version_id=ticket_id)
        if automatic:
            # This is a machine-verifiable export receipt, never a rewritten
            # human review.  Persist exactly the evidence that passed Studio's
            # alpha gate so every downstream boundary can revalidate it.
            proof.update(policy_id=AUTOMATIC_POLICY_ID, decision_type="AUTOMATIC_EXPORT_POLICY",
                         human_review="NOT_REQUIRED", source_entry_sha256=packet["source_entry_sha256"],
                         alpha_quality=copy.deepcopy(packet["video_fusion_review"]["alpha_quality"]))
        if source_admission_kind(packet) == "factory-operator":
            proof["reference_images"] = packet["reference_images"]
        review_id = None

        def bind(current):
            nonlocal review_id
            live_task = find(current, "tasks", task["id"])
            live_source = next((row for row in current["assets"] if row["id"] == source["id"]), None)
            live_asset = next((row for row in current["assets"] if row["id"] == asset["id"]), None)
            if (not live_source or live_source.get("sha256") != packet["source_sha256"]
                    or not live_asset or live_asset.get("task_id") != task["id"] or live_asset.get("type") != "person"):
                raise HTTPException(409, "VIDEO_FUSION_IMPORT_BINDING_CHANGED")
            self._check_task_available(current, live_task, live_source, uploaded_asset_id=asset["id"], packet=packet)
            reference = live_asset.setdefault("legacy_reference", {})
            original_manifest_path = self.production.registry.allowed_path(reference["manifest_path"])
            manifest = json.loads(original_manifest_path.read_text(encoding="utf-8"))
            if (manifest.get("workflow_source") not in {"jianying_export_import", "manual_import"}
                    or manifest.get("source_sha256") != packet["person_rgb_sha256"]
                    or manifest.get("alpha_source_sha256") != packet["person_alpha_sha256"]
                    or reference.get("alpha_sha256") != manifest.get("alpha_sha256")):
                raise HTTPException(409, "VIDEO_FUSION_IMPORT_MEDIA_BINDING_INVALID")
            manifest.update({"bound_source_path": str(self.production.registry.content(live_source["id"])[0]),
                "bound_source_sha256": live_source["sha256"], "bound_source_asset_id": live_source["id"],
                "handoff_id": handoff_id, "handoff_source_sha256": packet["source_sha256"],
                "workflow_source": "videofusion_studio", "videofusion_handoff": proof})
            manifest_path = original_manifest_path.with_name("videofusion_manifest.json")
            temporary_manifest = manifest_path.with_name(".videofusion_manifest.part")
            temporary_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary_manifest.replace(manifest_path)
            manifest_hash = file_hash(manifest_path)
            reference.update({"manifest_path": str(manifest_path), "source_asset_id": live_source["id"], "source_sha256": live_source["sha256"],
                "manifest_sha256": manifest_hash, "handoff_id": handoff_id,
                "videofusion_handoff": proof})
            production = live_task["context"]["production"]
            live_asset["source_system"] = "VideoFusionStudio"
            live_task["context"].setdefault("production", {})["current_person_asset_id"] = live_asset["id"]
            if automatic:
                # The Jianying import creates a short-lived import placeholder
                # before this immutable export receipt is bound.  Preserve it
                # as superseded evidence rather than inventing a human review.
                reviews = [row for row in current["reviews"] if row.get("task_id") == task["id"]
                           and row.get("asset_id") == live_asset["id"]]
                placeholder = [row for row in reviews if row.get("status") == "pending"
                               and row.get("issues") in (["VIDEOFUSION_IMPORT_PENDING"], ["MANUAL_PERSON_UPLOAD"])
                               and not row.get("note")]
                if len(reviews) != 1 or len(placeholder) != 1:
                    raise HTTPException(409, "VIDEO_FUSION_AUTOMATIC_REVIEW_CONFLICT")
                placeholder[0].update(status="superseded", issues=["AUTOMATIC_ALPHA_RECEIPT"],
                                      note="已由剪映精细抠像 Alpha 验收回执取代；不是人工审核记录。")
                production.pop("manual_person_review", None)
                production.get("manual_person_reviews", {}).pop(live_asset["id"], None)
                policy = {"schema": AUTOMATIC_POLICY_SCHEMA, "policy_id": AUTOMATIC_POLICY_ID,
                    "handoff_id": handoff_id, "approval_version_id": ticket_id,
                    "receipt_sha256": packet["_packet_sha256"], "source_entry_sha256": packet["source_entry_sha256"],
                    "person_asset_id": live_asset["id"], "source_asset_id": live_source["id"],
                    "source_sha256": live_source["sha256"], "cutout_review": AUTOMATIC_CUTOUT_REVIEW,
                    "composition_review": AUTOMATIC_COMPOSITION_POLICY, "created_at": now()}
                existing_policy = production.get("videofusion_policy")
                if existing_policy and existing_policy != policy:
                    if (
                        existing_policy.get("handoff_id") == handoff_id
                        and existing_policy.get("source_sha256") == live_source["sha256"]
                        and existing_policy.get("approval_version_id") != ticket_id
                    ):
                        production.setdefault("videofusion_policy_history", []).append(existing_policy)
                    else:
                        raise HTTPException(409, "VIDEO_FUSION_AUTOMATIC_POLICY_CHANGED")
                production["videofusion_policy"] = policy
                authorization = {"schema": AUTOMATIC_PRODUCTION_SCHEMA, "policy_id": AUTOMATIC_POLICY_ID,
                    "handoff_id": handoff_id, "approval_version_id": ticket_id,
                    "receipt_sha256": packet["_packet_sha256"], "source_entry_sha256": packet["source_entry_sha256"],
                    "task_id": live_task["id"], "person_asset_id": live_asset["id"],
                    "source_asset_id": live_source["id"], "source_sha256": live_source["sha256"],
                    "stages": ["prompt", "background"], "status": "AUTHORIZED", "created_at": now()}
                existing_authorization = production.get("automatic_production_authorized")
                if existing_authorization and existing_authorization != authorization:
                    if (
                        existing_authorization.get("handoff_id") == handoff_id
                        and existing_authorization.get("source_sha256") == live_source["sha256"]
                        and existing_authorization.get("approval_version_id") != ticket_id
                    ):
                        production.setdefault("automatic_production_authorized_history", []).append(existing_authorization)
                    else:
                        raise HTTPException(409, "VIDEO_FUSION_AUTOMATIC_AUTHORIZATION_CHANGED")
                production["automatic_production_authorized"] = authorization
                production.update(automatic=True, review_approved=False, retry=False, automatic_alpha_passed=True)
                for key in ("requested_stage", "requested_prompt_id", "requested_person_asset_id"):
                    production.pop(key, None)
                live_task.update(status="COLLECTED", current_stage="prompt", updated_at=now())
                review_id = None
                action = "videofusion.person_auto_imported"
                status = "AUTOMATIC_ALPHA_PASSED"
                message_payload = {"asset_id": live_asset["id"], "review_id": None,
                    "packet_sha256": packet["_packet_sha256"], "status": status,
                    "approval_version_id": ticket_id, "handoff_id": handoff_id,
                    "source_entry_sha256": packet["source_entry_sha256"],
                    "policy_id": AUTOMATIC_POLICY_ID}
            else:
                review = next((row for row in current["reviews"] if row["task_id"] == task["id"]
                               and row["asset_id"] == live_asset["id"] and row["status"] in {"pending", "manual", "approved"}), None)
                if review is None:
                    review = {"id": new_id("review"), "task_id": task["id"], "asset_id": live_asset["id"],
                              "status": "pending", "issues": ["VIDEOFUSION_PERSON_REVIEW"], "note": "等待 VideoFusion 纯人像审核回执"}
                    current["reviews"].append(review)
                review_id = review["id"]
                record = live_task.setdefault("context", {}).setdefault("production", {}).setdefault("manual_person_reviews", {}).setdefault(live_asset["id"], {})
                record.update({"review_id": review_id, "person_asset_id": live_asset["id"], "person_sha256": live_asset["sha256"],
                    "alpha_sha256": reference.get("alpha_sha256"), "manifest_sha256": manifest_hash,
                    "source_asset_id": live_source["id"], "source_sha256": live_source["sha256"],
                    "mode": "HUMAN_PERSON_ACCEPTANCE", "videofusion_handoff": proof})
                production["manual_person_review"] = dict(record)
                production["videofusion_policy"] = {"schema": "factory.videofusion-policy.v1", "handoff_id": handoff_id,
                    "person_asset_id": live_asset["id"], "person_review_id": review_id,
                    "source_asset_id": live_source["id"], "source_sha256": live_source["sha256"],
                    "cutout_review": "HUMAN_REQUIRED", "composition_review": PERSON_APPROVAL_POLICY,
                    "created_at": now()}
                action = "videofusion.person_imported"
                status = "IMPORTED"
                message_payload = {"asset_id": live_asset["id"], "review_id": review_id,
                    "packet_sha256": packet["_packet_sha256"], "status": status}
            imported = next((row for row in current["audits"] if row.get("action") == action
                             and row.get("entity_id") == ticket_id), None)
            message = json.dumps(message_payload, ensure_ascii=False)
            if imported:
                if json.loads(imported.get("message") or "{}").get("packet_sha256") != packet["_packet_sha256"]:
                    raise HTTPException(409, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED")
            else:
                current["audits"].append({"id": "videofusion-" + ticket_id, "task_id": task["id"],
                    "action": action, "entity_id": ticket_id,
                    "message": message, "created_at": now()})
            if packet.get("_versioned"):
                # Commit the recoverable import identity with its audit. This is
                # operational state; the packet and human receipt stay immutable.
                entries = production.setdefault(VERSION_QUEUE_KEY, {})
                record = entries.get(ticket_id)
                if not record or record.get("packet_sha256") != packet["_packet_sha256"]:
                    raise HTTPException(409, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED")
                record.update(status="IMPORTED_WAITING_PRODUCTION", asset_id=live_asset["id"],
                              review_id=review_id, updated_at=now(), wait_reason=None)
            return review_id

        self.repository.mutate(bind)
        return review_id

    async def import_packet(self, packet_path: str | Path):
        async with self._import_lock:
            return await self._import_packet(packet_path)

    async def _import_packet(self, packet_path: str | Path):
        if self.settings.app_mode != "integration":
            raise HTTPException(409, "INTEGRATION_MODE_REQUIRED")
        packet_file, packet = await asyncio.to_thread(self._read_packet, packet_path)
        previous = await asyncio.to_thread(self._prior_import, packet["_ticket_id"])
        packet_sha256 = packet["_packet_sha256"]
        if previous:
            try:
                prior = json.loads(previous.get("message") or "{}")
                if prior.get("packet_sha256") != packet_sha256:
                    raise HTTPException(409, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED")
            except (ValueError, TypeError) as exc:
                raise HTTPException(409, "VIDEO_FUSION_IMPORT_RECEIPT_INVALID") from exc
        task, source = await asyncio.to_thread(self._resolve_packet_source, packet, already_imported=previous is not None)
        versioned = packet.get("_versioned")
        if versioned:
            record = await asyncio.to_thread(self._version_record, task["id"], packet)
            if record and (record.get("packet_sha256") != packet_sha256 or record.get("source_asset_id") != source["id"]):
                raise HTTPException(409, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED")
            if record is None:
                await asyncio.to_thread(self._save_version_state, task["id"], source, packet_file, packet,
                                        status="WAITING_IMPORT")
        if previous:
            try:
                current = await asyncio.to_thread(self.repository.state)
                asset = next(row for row in current["assets"] if row["id"] == prior["asset_id"]
                             and row["task_id"] == task["id"] and row["source_system"] == "VideoFusionStudio")
                review_id = prior["review_id"]
                if previous["task_id"] != task["id"]:
                    raise ValueError("receipt task mismatch")
            except (ValueError, KeyError, StopIteration) as exc:
                raise HTTPException(409, "VIDEO_FUSION_IMPORT_RECEIPT_INVALID") from exc
            if versioned and record and record.get("status") == "QUEUED" and record.get("response"):
                saved = record["response"]
                proof = asset.get("legacy_reference", {}).get("videofusion_handoff", {})
                if (not isinstance(saved, dict) or saved.get("task_id") != task["id"]
                        or saved.get("asset_id") != asset["id"] or saved.get("review_id") != review_id
                        or saved.get("approval_version_id") != packet["_ticket_id"]
                        or proof.get("approval_version_id") != packet["_ticket_id"]
                        or proof.get("packet_sha256") != packet_sha256):
                    raise HTTPException(409, "VIDEO_FUSION_IMPORT_RECEIPT_INVALID")
                # This is a read of the original immutable decision, including
                # when a newer reviewed result has since become current.
                return saved
        else:
            asset = await asyncio.to_thread(self._recover_uploaded_asset, task["id"], packet)
            current = await asyncio.to_thread(self.repository.state)
            try:
                await asyncio.to_thread(self._check_task_available, current, find(current, "tasks", task["id"]), source,
                    uploaded_asset_id=asset["id"] if asset else None, packet=packet, allow_version_replacement=versioned)
                if asset is None:
                    result = await self.person_importer.import_exported_person(task["id"], packet, MAX_EXPORTED_TRACK_BYTES)
                    asset = result["asset"]
                review_id = await asyncio.to_thread(self._bind_import, task, source, asset, packet)
            except HTTPException as exc:
                if not versioned or not self._waitable_version_error(exc):
                    raise
                return await asyncio.to_thread(self._waiting_version, task, source, packet_file, packet, exc,
                    asset_id=asset["id"] if asset else None)
        live = await asyncio.to_thread(self.repository.state)
        live_task = find(live, "tasks", task["id"])
        try:
            require_execution(live, task_ids=[live_task["id"]])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        current_id = live_task.get("context", {}).get("production", {}).get("current_person_asset_id")
        automatic = packet.get("_automatic") is True
        if versioned:
            # A queue decision may have committed just before a client/process
            # interruption. Read its exact receipt before checking busy state;
            # never enqueue that version again or reselect an older mother.
            decision = (await asyncio.to_thread(self.production._automatic_person_production_receipt,
                live, asset["id"], packet["_ticket_id"])) if automatic else await asyncio.to_thread(
                    self.production._person_version_production_receipt, live, asset["id"], asset["id"], review_id)
            if decision:
                response = {"status": "QUEUED", "packet_path": str(packet_file), "handoff_id": packet["handoff_id"],
                    "source_handoff_id": packet["handoff_id"], "approval_version_id": packet["_ticket_id"],
                    "task_id": task["id"], "asset_id": asset["id"], "review_id": review_id, "decision": decision}
                await asyncio.to_thread(self._save_version_state, task["id"], source, packet_file, packet,
                    status="QUEUED", asset_id=asset["id"], review_id=review_id, response=response)
                return response
            if current_id != asset["id"]:
                raise HTTPException(409, "VIDEO_FUSION_PERSON_VERSION_CONFLICT")
            if not automatic:
                try:
                    await asyncio.to_thread(self._check_task_available, live, live_task, source,
                        uploaded_asset_id=asset["id"], packet=packet)
                except HTTPException as exc:
                    if not self._waitable_version_error(exc):
                        raise
                    return await asyncio.to_thread(self._waiting_version, task, source, packet_file, packet, exc,
                        asset_id=asset["id"], review_id=review_id)
        if automatic:
            try:
                decision = await self.production.accept_videofusion_automatic_person(asset["id"], packet["_ticket_id"])
            except HTTPException as exc:
                if not versioned or not self._waitable_version_error(exc):
                    raise
                return await asyncio.to_thread(self._waiting_version, task, source, packet_file, packet, exc,
                    asset_id=asset["id"], review_id=None)
            response = {"status": "QUEUED", "packet_path": str(packet_file), "handoff_id": packet["handoff_id"],
                "source_handoff_id": packet["handoff_id"], "approval_version_id": packet["_ticket_id"],
                "task_id": task["id"], "asset_id": asset["id"], "review_id": None,
                "automatic_receipt_id": packet["_ticket_id"], "decision": decision}
            await asyncio.to_thread(self._save_version_state, task["id"], source, packet_file, packet,
                status="QUEUED", asset_id=asset["id"], review_id=None, response=response)
            return response
        try:
            if current_id == asset["id"]:
                await asyncio.to_thread(bind_production_permit, self.settings, packet, live_task,
                    find(live, "assets", source["id"]), find(live, "assets", asset["id"]), review_id)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, ExternalBudgetExceeded) as exc:
            # The production queue enforces the active authorization independently.
            logging.getLogger(__name__).warning("VideoFusion production permit could not be applied: %s", type(exc).__name__)
        try:
            decision = await self.production.person_version_decision(asset["id"], {
                "action": "approve", "confirmed_person_review": True, "continue_production": True,
                "expected_current_person_asset_id": current_id, "review_id": review_id,
                "note": "VideoFusion 本地抠像完成并通过纯人像人工审核后自动接续背景生产"})
        except HTTPException as exc:
            if not versioned or not self._waitable_version_error(exc):
                raise
            return await asyncio.to_thread(self._waiting_version, task, source, packet_file, packet, exc,
                asset_id=asset["id"], review_id=review_id)
        response = {"status": "QUEUED", "packet_path": str(packet_file), "handoff_id": packet["handoff_id"],
            "task_id": task["id"], "asset_id": asset["id"], "review_id": review_id, "decision": decision}
        if versioned:
            response.update(source_handoff_id=packet["handoff_id"], approval_version_id=packet["_ticket_id"])
            await asyncio.to_thread(self._save_version_state, task["id"], source, packet_file, packet,
                status="QUEUED", asset_id=asset["id"], review_id=review_id, response=response)
        return response

    def _approved_since(self, packet, started_at):
        with self._allowed(packet).open("rb") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError("packet too large")
        data = json.loads(raw)
        # The automatic Jianying handoff intentionally has no synthetic human
        # ``reviewed_at``.  A real, newly exported, alpha-passed packet is
        # instead identified by its immutable automatic receipt and the file
        # creation/update time.  This keeps historical packets dormant after a
        # Factory restart while allowing a packet written by the current
        # embedded Studio process to be consumed.
        if isinstance(data, dict) and data.get("schema") == AUTOMATIC_PACKET_SCHEMA:
            if not automatic_packet_review_valid(data):
                return False
            try:
                return self._allowed(packet).stat().st_mtime >= started_at
            except OSError:
                return False
        review = data.get("video_fusion_review") if isinstance(data, dict) else None
        reviewed_at = review.get("reviewed_at") if isinstance(review, dict) else None
        if type(reviewed_at) not in (int, float):
            return False
        try:
            return math.isfinite(reviewed_at) and reviewed_at >= started_at
        except OverflowError:
            return False

    async def watch(self):
        started_at = time.time()
        resume_existing = self.settings.automatic_recovery_enabled and self.settings.production_recovery_enabled
        self.root.mkdir(parents=True, exist_ok=True)
        if not resume_existing:
            # Real execution admits new approvals, not unfinished packets from a previous run.
            for packet in self.root.glob("*/videofusion_approval.json"):
                try:
                    if self._pending_version_path(packet):
                        continue
                    info = packet.stat()
                    self._seen[str(packet)] = (info.st_mtime_ns, info.st_size)
                except OSError:
                    continue
        while not self._stop.is_set():
            for packet in sorted(self.root.glob("*/videofusion_approval.json")):
                if not re.fullmatch(r"[a-f0-9]{64}", packet.parent.name) or packet.parent.is_symlink():
                    continue
                try:
                    stat = packet.stat()
                except OSError:
                    continue
                marker = (stat.st_mtime_ns, stat.st_size)
                key = str(packet)
                retry_marker, retry_at = self._retry_after.get(key, (None, 0))
                if (self._seen.get(key) == marker or retry_marker == marker
                        and asyncio.get_running_loop().time() < retry_at):
                    continue
                try:
                    # A restarted cutout exporter can create a new file for an old review.
                    if not resume_existing and not self._pending_version_path(packet) and not self._approved_since(packet, started_at):
                        self._seen[key] = marker
                        logging.getLogger(__name__).info("Historical VideoFusion approval awaits explicit import: %s", packet)
                        continue
                    result = await self.import_packet(packet)
                    if isinstance(result, dict) and result.get("status") in {"WAITING_IMPORT", "IMPORTED_WAITING_PRODUCTION"}:
                        self._retry_after[key] = (marker, asyncio.get_running_loop().time() + 30)
                    else:
                        self._seen[key] = marker
                        self._retry_after.pop(key, None)
                except (HTTPException, OSError, ValueError, KeyError) as exc:
                    logging.getLogger(__name__).warning("VideoFusion handoff is waiting for recovery: %s", exc)
                    self._retry_after[key] = (marker, asyncio.get_running_loop().time() + 30)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=5)
            except asyncio.TimeoutError:
                continue

    async def shutdown(self):
        self._stop.set()


def create_videofusion_import_router(service):
    router = APIRouter(prefix="/api/integrations/videofusion", tags=["videofusion"])

    @router.post("/import", status_code=202)
    async def import_packet(request: Request):
        body = await request.json()
        if not isinstance(body, dict) or not body.get("packet_path"):
            raise HTTPException(422, "VIDEO_FUSION_PACKET_PATH_REQUIRED")
        return await service.import_packet(body["packet_path"])

    return router
