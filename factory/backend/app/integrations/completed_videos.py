"""Export only fully verified VideoFusion composition batches to monthly folders."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from app.config import RUNTIME_ROOT
from app.integrations.asset_registry import file_hash
from app.integrations.videofusion_contract import (
    AUTOMATIC_COMPOSITION_POLICY, AUTOMATIC_CUTOUT_REVIEW, AUTOMATIC_POLICY_ID,
    AUTOMATIC_POLICY_SCHEMA, AUTOMATIC_PRODUCTION_SCHEMA, automatic_proof_valid,
)


ARCHIVE_SCHEMA = "factory.videofusion-completed.v1"
PERSON_APPROVAL_POLICY = "AUTOMATIC_AFTER_VERIFIED_PERSON_APPROVAL"
LEGACY_PASS_POLICY = "AUTOMATIC_AFTER_QUALITY_PASS"
COMPOSITION_REVIEW_POLICIES = frozenset({PERSON_APPROVAL_POLICY, LEGACY_PASS_POLICY, AUTOMATIC_COMPOSITION_POLICY})
LOG = logging.getLogger(__name__)


def verified_person_quality_checkpoint(policy, checkpoint):
    """A verified composition and its source-person geometry are separate results."""
    if policy.get("schema") == AUTOMATIC_POLICY_SCHEMA:
        return ((checkpoint.get("status"), checkpoint.get("geometry_status")) == ("PASS", "PASS")
                and checkpoint.get("person_quality_acceptance") is None
                and checkpoint.get("person_quality_review_id") is None)
    return ((checkpoint.get("status"), checkpoint.get("geometry_status")) == ("PASS", "PASS")
            or policy.get("composition_review") == PERSON_APPROVAL_POLICY
            and (checkpoint.get("status"), checkpoint.get("geometry_status")) == ("VERIFIED", "FAIL")
            and checkpoint.get("person_quality_acceptance") == "HUMAN_APPROVAL"
            and checkpoint.get("person_quality_review_id") == policy.get("person_review_id"))


def verified_composition_manifest(storage, task, source, person, background, composition):
    """Check full decode, timeline and input/output bindings from the renderer."""
    path = Path(composition["legacy_reference"]["manifest_path"])
    resolved = path.resolve(strict=True)
    if path.is_symlink() or not resolved.is_relative_to(storage.resolve()):
        raise ValueError("COMPOSITION_MANIFEST_OUTSIDE_FACTORY")
    data = resolved.read_bytes()
    manifest = json.loads(data)
    reference = person["legacy_reference"]
    frame_count = person["probe_metadata"]["frame_count"]
    expected = {
        "schema": "factory.composition.v1",
        "status": "READY",
        "full_decode_verified": True,
        "cutout_inference_executions": 0,
        "task_id": task["id"],
        "context_id": task["context"]["task_context"]["context_id"],
        "person_asset_id": person["id"],
        "background_asset_id": background["id"],
        "rgb_sha256": person["sha256"],
        "alpha_sha256": reference["alpha_sha256"],
        "source_sha256": source["sha256"],
        "background_sha256": background["sha256"],
        "output_sha256": composition["sha256"],
    }
    reconstructed = bool(manifest.get("timeline_reconstructed"))
    out_frame_count = manifest.get("output_media", {}).get("frame_count")
    frames_ok = (manifest.get("source_media", {}).get("frame_count") == frame_count
                 and (bool(out_frame_count and out_frame_count > 0) if reconstructed else out_frame_count == frame_count))
    if (not frame_count or reference.get("source_sha256") != source["sha256"]
            or person.get("source_system") == "VideoFusionStudio" and
               reference.get("videofusion_handoff", {}).get("bound_source_sha256") != source["sha256"]
            or manifest.get("full_decode_verified") is not True
            or manifest.get("execution_scope", "PRODUCTION") != "PRODUCTION"
            or any(manifest.get(key) != value for key, value in expected.items())
            or not frames_ok):
        raise ValueError("COMPOSITION_MANIFEST_EVIDENCE_MISMATCH")
    return hashlib.sha256(data).hexdigest()


def _owned_directory(path):
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError("COMPLETED_VIDEO_ARCHIVE_DIRECTORY_INVALID")
    return path


def _matches(path, digest):
    return not path.is_symlink() and path.is_file() and file_hash(path) == digest


def _archive_identity(receipt):
    return hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class CompletedVideoArchive:
    def __init__(self, repository, storage_root, archive_root=None, *, asset_archive=None):
        self.repository = repository
        self.storage = Path(storage_root).resolve()
        configured = os.environ.get("VIDEOFUSION_COMPLETED_ROOT")
        self.root = Path(archive_root or configured or RUNTIME_ROOT / "completed").expanduser().absolute()
        self.receipts = self.storage / "completed_video_receipts"
        self.asset_archive = asset_archive
        self.stop = asyncio.Event()
        self._reported = set()

    def _receipt_already_saved(self, identity):
        receipt = self.receipts / (identity + ".json")
        if not receipt.is_file() or receipt.is_symlink():
            return False
        try:
            return json.loads(receipt.read_text())["receipt_sha256"] == identity
        except (OSError, ValueError, KeyError, TypeError):
            return False

    @staticmethod
    def _asset(assets, identifier, task_id, kind, digest):
        row = assets[identifier]
        if (row.get("task_id") != task_id or row.get("type") != kind or row.get("registry_status") != "registered"
                or row.get("status", "").lower() in {"failed", "rejected", "media_deleted", "mock"}
                or row.get("legacy_reference", {}).get("execution_scope", "PRODUCTION") != "PRODUCTION"
                or row.get("legacy_reference", {}).get("superseded_by_person_asset_id")
                or row.get("sha256") != digest or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("COMPLETED_VIDEO_ARCHIVE_ASSET_INVALID")
        return row

    def _verified_files(self, state, group, receipt):
        task_id = receipt["task_id"]
        task = next(row for row in state["tasks"] if row["id"] == task_id)
        batch = next(row for row in state["batches"] if row["id"] == receipt["batch_id"])
        production = task["context"]["production"]
        policy = production["videofusion_policy"]
        first = production["first_composition"]
        automatic = policy.get("schema") == AUTOMATIC_POLICY_SCHEMA
        assets = {row["id"]: row for row in state["assets"]}
        if (task.get("execution_mode") != "integration" or task.get("status") != "COMPLETED"
                or task.get("current_stage") != "final" or production.get("asset_family_deleted")
                or batch.get("status") != "COMPLETED" or batch.get("active_task_id") is not None
                or batch.get("task_ids") != [task_id]
                or not any(item.get("task_id") == task_id and item.get("status") == "COMPLETED"
                           and item.get("stage") == "final" for item in batch["items"])
                or not any(row.get("task_id") == task_id and row.get("action") == "production.person_serial_completed"
                           and row.get("entity_id") == group["id"] for row in state["audits"])
                or policy.get("composition_review") not in COMPOSITION_REVIEW_POLICIES
                or production.get("current_person_asset_id") != receipt["person_asset_id"]
                or first.get("fingerprint") != receipt["first_fingerprint"]
                or not verified_person_quality_checkpoint(policy, first)
                or first.get("human_review") != "NOT_REQUIRED"
                or first.get("policy_id") != receipt["handoff_id"]
                or first.get("composition_review_mode") != "AUTOMATIC_POLICY"
                or task["context"]["task_context"]["context_id"] != receipt["context_id"]):
            raise ValueError("COMPLETED_VIDEO_ARCHIVE_RECEIPT_INVALID")
        if automatic:
            try:
                source_candidate = assets[receipt["source_asset_id"]]
                person_candidate = assets[receipt["person_asset_id"]]
                proof = person_candidate.get("legacy_reference", {}).get("videofusion_handoff", {})
                authorization = production["automatic_production_authorized"]
                exact_policy = {
                    "policy_id": AUTOMATIC_POLICY_ID, "person_asset_id": receipt["person_asset_id"],
                    "source_asset_id": receipt["source_asset_id"], "source_sha256": receipt["source_sha256"],
                    "cutout_review": AUTOMATIC_CUTOUT_REVIEW,
                    "composition_review": AUTOMATIC_COMPOSITION_POLICY,
                    "approval_version_id": receipt["approval_version_id"],
                    "receipt_sha256": receipt["receipt_sha256"],
                    "source_entry_sha256": receipt["source_entry_sha256"],
                }
                exact_authorization = {
                    "schema": AUTOMATIC_PRODUCTION_SCHEMA, "policy_id": AUTOMATIC_POLICY_ID,
                    "handoff_id": policy["handoff_id"], "approval_version_id": receipt["approval_version_id"],
                    "receipt_sha256": receipt["receipt_sha256"], "source_entry_sha256": receipt["source_entry_sha256"],
                    "task_id": task_id, "person_asset_id": receipt["person_asset_id"],
                    "source_asset_id": receipt["source_asset_id"], "source_sha256": receipt["source_sha256"],
                    "stages": ["prompt", "background"], "status": "AUTHORIZED",
                }
                imports = [row for row in state["audits"] if row.get("task_id") == task_id
                           and row.get("action") == "videofusion.person_auto_imported"
                           and row.get("entity_id") == receipt["approval_version_id"]]
                imported = json.loads(imports[0].get("message") or "{}") if len(imports) == 1 else {}
                if (policy.get("schema") != AUTOMATIC_POLICY_SCHEMA
                        or any(policy.get(key) != value for key, value in exact_policy.items())
                        or not automatic_proof_valid(policy, proof, person_candidate, source_candidate)
                        or any(authorization.get(key) != value for key, value in exact_authorization.items())
                        or imported.get("packet_sha256") != receipt["receipt_sha256"]
                        or imported.get("status") != "AUTOMATIC_ALPHA_PASSED"
                        or imported.get("asset_id") != receipt["person_asset_id"]
                        or imported.get("review_id") is not None
                        or receipt.get("automatic_policy_id") != AUTOMATIC_POLICY_ID
                        or receipt.get("person_review_id") is not None):
                    raise ValueError("automatic receipt")
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_AUTOMATIC_RECEIPT_CHANGED") from None
        else:
            if (not any(row.get("task_id") == task_id and row.get("action") == "review.approve"
                        and row.get("entity_id") == receipt.get("person_review_id") for row in state["audits"])
                    or policy.get("schema") != "factory.videofusion-policy.v1"
                    or policy.get("cutout_review") != "HUMAN_REQUIRED"
                    or any(policy.get(key) != receipt.get(key) for key in
                           ("handoff_id", "person_asset_id", "person_review_id", "source_asset_id", "source_sha256"))):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_RECEIPT_INVALID")
            review = next((row for row in state["reviews"] if row.get("id") == receipt.get("person_review_id")), None)
            if (not review or review.get("task_id") != task_id or review.get("asset_id") != receipt["person_asset_id"]
                    or review.get("status") != "approved"):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_PERSON_REVIEW_CHANGED")
        if not automatic and first.get("geometry_status") == "FAIL":
            report_path = Path(first["quality_report_path"])
            if (report_path.is_symlink() or not report_path.resolve(strict=True).is_relative_to(self.storage)
                    or file_hash(report_path) != first["quality_report_sha256"]):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_QUALITY_REPORT_CHANGED")
            report = json.loads(report_path.read_text(encoding="utf-8"))
            if (report.get("status") != "FAIL" or report.get("fingerprint") != first["quality_fingerprint"]
                    or report.get("input_sha256") != receipt["alpha_sha256"]):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_QUALITY_REPORT_CHANGED")
        prompts = {row["id"]: row for row in state["prompts"]}
        source = self._asset(assets, receipt["source_asset_id"], task_id, "source", receipt["source_sha256"])
        person = self._asset(assets, receipt["person_asset_id"], task_id, "person", receipt["rgb_sha256"])
        if (person.get("source_system") != "VideoFusionStudio" or (not automatic and person.get("status") != "approved")
                or person["legacy_reference"].get("alpha_sha256") != receipt["alpha_sha256"]
                or person["legacy_reference"].get("videofusion_handoff", {}).get("handoff_id") != receipt["handoff_id"]):
            raise ValueError("COMPLETED_VIDEO_ARCHIVE_PERSON_BINDING_CHANGED")
        entries = receipt["assets"]
        skipped = receipt.get("skipped_ordinals", [])
        for ordinal in skipped:
            matches=[row for row in production.get("background_skips",{}).values()
                     if row.get("ordinal")==ordinal and row.get("schema")=="factory.background-skip.v1"
                     and row.get("task_id")==task_id and row.get("person_asset_id")==person["id"]
                     and row.get("batch_id")==batch["id"] and row.get("queue_id")==group["id"]
                     and any(a.get("task_id")==task_id and a.get("entity_id")==row.get("run_id")
                             and a.get("action")=="production.background_ordinal_skipped" for a in state["audits"])]
            if len(matches)!=1 or prompts[matches[0]["prompt_id"]].get("ordinal")!=ordinal or prompts[matches[0]["prompt_id"]].get("task_id")!=task_id:
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_SKIP_INVALID")
        if (not entries or skipped!=sorted(set(skipped)) or any(type(i) is not int or i not in range(1,21) for i in skipped)
                or [entry.get("ordinal") for entry in entries] != [i for i in range(1,21) if i not in skipped]
                or len({entry["composition_id"] for entry in entries}) != len(entries)
                or entries[0]["composition_id"] != first.get("composition_asset_id")
                or entries[0]["manifest_sha256"] != first.get("manifest_sha256")):
            raise ValueError("COMPLETED_VIDEO_ARCHIVE_SEQUENCE_INVALID")
        files = []
        for entry in entries:
            prompt = prompts[entry["prompt_id"]]
            if (prompt.get("task_id") != task_id or prompt.get("status") != "READY"
                    or prompt.get("ordinal") != entry["ordinal"]):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_PROMPT_INVALID")
            background = self._asset(assets, entry["background_id"], task_id, "background", entry["background_sha256"])
            composition = self._asset(assets, entry["composition_id"], task_id, "compose", entry["composition_sha256"])
            if (any(asset["legacy_reference"].get("prompt_id") != prompt["id"] for asset in (background, composition))
                    or verified_composition_manifest(self.storage, task, source, person, background, composition) != entry["manifest_sha256"]):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_MANIFEST_INVALID")
            path = Path(composition["storage_path"])
            if (path.suffix.lower() != ".mp4" or path.is_symlink() or not path.resolve(strict=True).is_relative_to(self.storage)
                    or not path.is_file() or not path.stat().st_size
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", task_id)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", composition["id"])):
                raise ValueError("COMPLETED_VIDEO_ARCHIVE_FILE_INVALID")
            name = f'{task_id}__BG{entry["ordinal"]:02d}__{composition["id"]}.mp4'
            files.append((path, name, composition["sha256"]))
        return files

    def _archive(self, state, group, receipt, identity):
        files = self._verified_files(state, group, receipt)
        finished = datetime.fromisoformat(receipt["completed_at"])
        if finished.tzinfo is None:
            raise ValueError("COMPLETED_VIDEO_ARCHIVE_DATE_INVALID")
        month = finished.astimezone().strftime("%Y-%m")
        _owned_directory(self.root)
        staging = _owned_directory(self.root / ".staging")
        output = _owned_directory(self.root / month)
        saved = []
        with tempfile.TemporaryDirectory(prefix=identity + ".", dir=staging) as directory:
            temporary = Path(directory)
            pending = []
            for source, name, digest in files:
                target = output / name
                if target.exists() or target.is_symlink():
                    if not _matches(target, digest):
                        raise ValueError("COMPLETED_VIDEO_ARCHIVE_TARGET_CONFLICT")
                else:
                    temp = temporary / name
                    with source.open("rb") as reader, temp.open("xb") as writer:
                        shutil.copyfileobj(reader, writer, length=1024 * 1024)
                        writer.flush()
                        os.fsync(writer.fileno())
                    if not _matches(temp, digest):
                        raise ValueError("COMPLETED_VIDEO_ARCHIVE_OUTPUT_HASH_MISMATCH")
                    pending.append((temp, target, digest))
                saved.append({"filename": name, "sha256": digest})
            for temp, target, digest in pending:
                try:
                    os.link(temp, target, follow_symlinks=False)
                except FileExistsError:
                    if not _matches(target, digest):
                        raise ValueError("COMPLETED_VIDEO_ARCHIVE_TARGET_CONFLICT")
        _owned_directory(self.receipts)
        record = {"schema": ARCHIVE_SCHEMA, "receipt_sha256": identity, "task_id": receipt["task_id"],
                  "batch_id": receipt["batch_id"], "completed_at": receipt["completed_at"],
                  "directory": str(output), "files": saved}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=identity, suffix=".part",
                                         dir=self.receipts, delete=False) as writer:
            temp = Path(writer.name)
            try:
                json.dump(record, writer, ensure_ascii=False, indent=2)
                writer.flush()
                os.fsync(writer.fileno())
            except Exception:
                temp.unlink(missing_ok=True)
                raise
        try:
            temp.replace(self.receipts / (identity + ".json"))
        finally:
            temp.unlink(missing_ok=True)

    def reconcile(self):
        state = self.repository.state()
        for task in state["tasks"]:
            for group in task.get("context", {}).get("person_serial_queues", []):
                for receipt in group.get("completed", []):
                    if receipt.get("archive_schema") != ARCHIVE_SCHEMA:
                        continue
                    identity = _archive_identity({"completion": receipt, "destination": str(self.root)})
                    if self._receipt_already_saved(identity):
                        continue
                    try:
                        self._archive(state, group, receipt, identity)
                    except (OSError, ValueError, KeyError, TypeError, StopIteration, AttributeError) as exc:
                        if identity not in self._reported:
                            LOG.warning("Completed video archive pending for %s: %s", receipt.get("task_id"), exc)
                            self._reported.add(identity)
                    else:
                        self._reported.discard(identity)

    async def watch(self):
        while not self.stop.is_set():
            if self.asset_archive is not None:
                try:
                    await asyncio.to_thread(self.asset_archive.reconcile)
                except Exception:
                    LOG.exception("Asset video archive reconciliation failed")
            try:
                await asyncio.to_thread(self.reconcile)
            except Exception:
                LOG.exception("Completed video archive reconciliation failed")
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=30)
            except TimeoutError:
                continue
