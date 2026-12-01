"""Admit a verified VideoFusion source without dispatching production."""
from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import subprocess
from pathlib import Path

from fastapi import HTTPException

from app.domain import audit, new_id, now
from app.history_retirement import require_execution
from app.integrations.asset_registry import file_hash, probe_media
from app.integrations.collection_identity import claim_identity, lookup_identity, task_identity
from app.integrations.contracts import CollectorInput, TaskContext
from app.integrations.videofusion_source_evidence import (
    OPERATOR_DECISION, OPERATOR_REASON, factory_operator_source_adopted, factory_watermark_source_approved, source_admission_kind,
)
from app.storage import StoragePaths


INBOX_SCHEMA = "tiktok-auto.videofusion-inbox.v1"
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
IMAGE_CODECS = {".png": "png", ".jpg": "mjpeg", ".jpeg": "mjpeg", ".webp": "webp"}
MAX_INBOX_BYTES = 64 * 1024 * 1024
MAX_REFERENCE_BYTES = 20 * 1024 * 1024
SOURCE_STAGES = {"collector", "analysis", "download"}
PRODUCTION_STAGES = ("collector", "analysis", "download", "cutout", "person", "prompt", "background", "compose", "quality", "review", "final", "publish")


def _text(value, limit):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit and value.strip() == value


def _checked_file(value, root, extensions, limit):
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("PATH_NOT_ABSOLUTE")
    raw = Path(value)
    if raw.is_symlink() or ".." in raw.parts:
        raise ValueError("PATH_NOT_OWNED")
    path = raw.resolve(strict=True)
    if (not path.is_relative_to(root) or not path.is_file()
            or path.suffix.lower() not in extensions or not 0 < path.stat().st_size <= limit):
        raise ValueError("PATH_NOT_OWNED")
    return path


def _copy_checked(source, target, expected, limit):
    digest, written = hashlib.sha256(), 0
    with source.open("rb") as reader:
        for chunk in iter(lambda: reader.read(1024 * 1024), b""):
            written += len(chunk)
            if written > limit:
                raise ValueError("VIDEO_FUSION_MEDIA_TOO_LARGE")
            digest.update(chunk)
    if written == 0 or digest.hexdigest() != expected:
        raise ValueError("VIDEO_FUSION_MEDIA_HASH_MISMATCH")
    if target.exists() or target.is_symlink():
        raise FileExistsError(str(target))
    if not source.is_symlink():
        try:
            os.link(source, target)
            return
        except OSError:
            pass
    with source.open("rb") as reader, target.open("xb") as writer:
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
        writer.flush()
        os.fsync(writer.fileno())


class VideoFusionAdmission:
    def __init__(self, repository, registry, settings):
        self.repository, self.registry, self.settings = repository, registry, settings

    def _matching_task(self, state, packet):
        """Match the current exact source only; never override a canonical video owner."""
        context_id, video_id, source_hash = (packet[key] for key in ("context_id", "video_id", "source_sha256"))
        asset_adoption = source_admission_kind(packet) == "factory-operator"
        try:
            canonical = lookup_identity(state, video_id, packet.get("video_url"))
        except ValueError as exc:
            raise HTTPException(409, "VIDEO_FUSION_TASK_IDENTITY_CONFLICT") from exc
        matches = []
        for task in state.get("tasks", []):
            context = task.get("context", {}).get("task_context", {})
            if task.get("execution_mode") != "integration" or context.get("context_id") != context_id:
                continue
            sources = [row for row in state.get("assets", []) if row.get("task_id") == task["id"]
                and row.get("type") == "source" and row.get("registry_status") == "registered"
                and row.get("legacy_reference", {}).get("execution_scope") != "TECHNICAL_VALIDATION"]
            if not sources or sources[-1].get("sha256") != source_hash:
                continue
            source = sources[-1]
            try:
                identity = task_identity(task, state)
            except ValueError as exc:
                raise HTTPException(409, "VIDEO_FUSION_TASK_IDENTITY_CONFLICT") from exc
            source_status = str(source.get("status", "")).lower()
            if (not identity or identity["native_video_id"] != video_id
                    or source_status in {"failed", "media_deleted"}
                    or (source_status == "rejected" and not (asset_adoption and factory_operator_source_adopted(task, source)))
                    or task.get("country") != packet.get("country") or task.get("keyword") != packet.get("keyword")):
                raise HTTPException(409, "VIDEO_FUSION_TASK_SOURCE_CHANGED")
            matches.append((task, source))
        if len(matches) > 1:
            raise HTTPException(409, "VIDEO_FUSION_TASK_SOURCE_NOT_UNIQUE")
        if canonical and (not matches or canonical["canonical_task_id"] != matches[0][0]["id"]):
            raise HTTPException(409, "VIDEO_FUSION_CANONICAL_SOURCE_CONFLICT")
        return matches[0] if matches else None

    def _trusted_entry(self, packet):
        root = self.settings.legacy_tiktok_auto_root.resolve()
        kind = source_admission_kind(packet)
        if kind == "operator":
            inbox = Path(os.environ.get("VIDEOFUSION_OPERATOR_SOURCES") or
                Path(self.settings.storage_root).parent / "operator_sources.json").expanduser()
        elif kind == "collector":
            inbox = Path(os.environ.get("TIKTOK_AUTO_VIDEOFUSION_INBOX") or root / "output" / "videofusion_inbox.json").expanduser()
        else:
            raise HTTPException(409, "VIDEO_FUSION_SOURCE_ADMISSION_INVALID")
        try:
            if inbox.is_symlink() or not 0 < inbox.stat().st_size <= MAX_INBOX_BYTES:
                raise ValueError("VIDEO_FUSION_INBOX_INVALID")
            raw = inbox.read_bytes()
            if len(raw) > MAX_INBOX_BYTES:
                raise ValueError("VIDEO_FUSION_INBOX_INVALID")
            manifest = json.loads(raw)
            if not isinstance(manifest, dict):
                raise ValueError("VIDEO_FUSION_INBOX_INVALID")
            declared = Path(manifest["downloads_dir"])
            downloads = Path(os.environ.get("TIKTOK_AUTO_DOWNLOADS_DIR") or root / "downloads").expanduser().resolve()
            if (manifest.get("schema") != INBOX_SCHEMA or not isinstance(manifest.get("entries"), list)
                    or not declared.is_absolute() or declared.is_symlink() or declared.resolve(strict=True) != downloads):
                raise ValueError("VIDEO_FUSION_INBOX_INVALID")
            entries = [entry for entry in manifest["entries"] if isinstance(entry, dict) and entry.get("handoff_id") == packet["handoff_id"]]
            if len(entries) != 1:
                raise ValueError("VIDEO_FUSION_INBOX_ENTRY_NOT_UNIQUE")
            entry = entries[0]
            keys = ("country", "keyword", "context_id", "video_id", "video_url", "source_sha256", "authorization", "screening", "reference_images")
            if source_admission_kind(entry) != kind or any(entry.get(key) != packet.get(key) for key in keys):
                raise ValueError("VIDEO_FUSION_INBOX_ENTRY_CHANGED")
            for key in ("source_document", "source_row"):
                if key in packet and packet[key] != entry.get(key):
                    raise ValueError("VIDEO_FUSION_INBOX_ENTRY_CHANGED")
            if (not _text(entry.get("source_document"), 4096) or type(entry.get("source_row")) is not int
                    or entry["source_row"] < 0 or entry["country"] == "未分类"):
                raise ValueError("VIDEO_FUSION_PRODUCT_CONTEXT_MISSING")
            source = _checked_file(entry["source_video"], downloads, VIDEO_EXTENSIONS, self.settings.manual_import_max_bytes)
            if file_hash(source) != entry["source_sha256"]:
                raise ValueError("VIDEO_FUSION_INBOX_SOURCE_CHANGED")
            references = entry["reference_images"]
            if not isinstance(references, list) or not 1 <= len(references) <= 6:
                raise ValueError("VIDEO_FUSION_PRODUCT_REFERENCES_MISSING")
            checked = []
            for reference in references:
                path = _checked_file(reference["path"], downloads.parent, IMAGE_CODECS, MAX_REFERENCE_BYTES)
                expected = reference["sha256"]
                if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
                    raise ValueError("VIDEO_FUSION_PRODUCT_REFERENCE_HASH_INVALID")
                checked.append((path, expected))
            data = CollectorInput(country=entry["country"], keyword=entry["keyword"],
                product_images=[str(path) for path, _ in checked], source_document=entry["source_document"],
                source_row=entry["source_row"], context_id=entry["context_id"], video_id=entry["video_id"],
                video_url=entry["video_url"])
            if (data.country != entry["country"] or data.keyword != entry["keyword"] or not data.video_url
                    or not _text(entry["video_url"], 2000)):
                raise ValueError("VIDEO_FUSION_PRODUCT_CONTEXT_INVALID")
            return entry, checked, hashlib.sha256(raw).hexdigest(), kind
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if kind == "operator":
                raise HTTPException(409, "VIDEO_FUSION_OPERATOR_SOURCE_EVIDENCE_INVALID") from exc
            raise HTTPException(409, "VIDEO_FUSION_TIKTOK_INBOX_EVIDENCE_INVALID") from exc

    def _reference_path(self, path):
        try:
            return self.registry.read_path(path)
        except ValueError:
            project = self.settings.legacy_tiktok_auto_root.resolve()
            downloads = Path(os.environ.get("TIKTOK_AUTO_DOWNLOADS_DIR") or project / "downloads").expanduser().resolve()
            return _checked_file(path, downloads.parent, IMAGE_CODECS, MAX_REFERENCE_BYTES)

    def _verify_existing(self, match, packet):
        task, source = match
        context = task["context"]["task_context"]
        refs = packet.get("reference_images")
        try:
            content, _ = self.registry.content(source["id"])
            if file_hash(content) != source["sha256"]:
                raise ValueError("source digest")
            if (not isinstance(refs, list) or not refs or len(refs) > 6
                    or sorted({file_hash(self._reference_path(path)) for path in context["product_images"]})
                    != sorted({ref["sha256"] for ref in refs})):
                raise ValueError("product reference digest")
        except (OSError, ValueError, TypeError, KeyError, HTTPException) as exc:
            raise HTTPException(409, "VIDEO_FUSION_TASK_MEDIA_CONTEXT_CHANGED") from exc
        return task, source

    def resolve(self, packet, *, already_imported=False):
        state = self.repository.state()
        existing = self._matching_task(state, packet)
        if existing:
            try:
                require_execution(state, task_ids=[existing[0]["id"]])
            except ValueError as exc:
                raise HTTPException(409, str(exc)) from exc
        kind = source_admission_kind(packet)
        if kind == "factory-watermark":
            if not existing or not factory_watermark_source_approved(state, *existing, packet):
                raise HTTPException(409, "VIDEO_FUSION_WATERMARK_REVIEW_CHANGED")
            return self._verify_existing(existing, packet)
        if kind == "factory-operator":
            if not existing or not factory_operator_source_adopted(*existing, packet):
                raise HTTPException(409, "VIDEO_FUSION_FACTORY_OPERATOR_ADOPTION_CHANGED")
            return self._verify_existing(existing, packet)
        if existing:
            self._verify_admission_identity(existing[0], packet, already_imported=already_imported)
            return self._verify_existing(existing, packet)
        entry, references, inbox_hash, kind = self._trusted_entry(packet)
        operator = kind == "operator"
        source_system = "VideoFusionStudio" if operator else "TikTok_Auto"
        if not state.get("projects"):
            raise HTTPException(409, "VIDEO_FUSION_FACTORY_PROJECT_REQUIRED")
        project_id = state["projects"][0]["id"]
        task_id, product_id, source_id, run_id = (new_id(prefix) for prefix in ("tsk", "prd", "ast", "run"))
        root = Path(self.settings.storage_root).resolve()
        folder = Path(StoragePaths(root).task_paths(project_id, task_id)["source"]) / run_id
        source_input = packet["_verified_paths"]["source_video"]
        suffix = source_input.suffix.lower()
        if suffix not in VIDEO_EXTENSIONS:
            raise HTTPException(422, "VIDEO_FUSION_SOURCE_FORMAT_INVALID")
        source_path = folder / ("Source" + suffix)
        folder.mkdir(parents=True, exist_ok=False)
        try:
            _copy_checked(source_input, source_path, entry["source_sha256"], self.settings.manual_import_max_bytes)
            media = probe_media(source_path, count_frames=True)
            if not media.get("frame_count") or any(not math.isfinite(media[key]) or media[key] <= 0 for key in ("fps", "duration")):
                raise ValueError("VIDEO_FUSION_SOURCE_METADATA_INVALID")
            product_images = []
            for index, (original, expected) in enumerate(references, 1):
                image = folder / ("Product-%02d" % index + original.suffix.lower())
                _copy_checked(original, image, expected, MAX_REFERENCE_BYTES)
                checked = probe_media(image, count_frames=True)
                if checked.get("codec") != IMAGE_CODECS[image.suffix] or checked.get("frame_count") != 1:
                    raise ValueError("VIDEO_FUSION_PRODUCT_IMAGE_INVALID")
                product_images.append(str(image))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            shutil.rmtree(folder)
            raise HTTPException(422, "VIDEO_FUSION_LOCAL_MEDIA_VERIFICATION_FAILED") from exc

        timestamp = now()
        context = TaskContext(task_id=task_id, project_id=project_id, country=entry["country"],
            keyword=entry["keyword"], product_id=product_id, product_images=product_images,
            source_document=entry["source_document"], source_row=entry["source_row"], context_id=entry["context_id"],
            video_id=entry["video_id"], video_url=entry["video_url"]).model_dump(exclude_none=True)
        proof = {"schema": INBOX_SCHEMA, "kind": kind, "handoff_id": entry["handoff_id"], "inbox_sha256": inbox_hash,
            "packet_sha256": packet["_packet_sha256"], "authorization": entry["authorization"], "screening": entry["screening"],
            "context_id": entry["context_id"], "video_id": entry["video_id"],
            "source_sha256": entry["source_sha256"], "reference_images": [
                {"path": copied, "sha256": expected} for copied, (_, expected) in zip(product_images, references)]}
        result = {**context, "decision": OPERATOR_DECISION if operator else "accepted",
            "decision_reason": OPERATOR_REASON if operator else "videofusion_verified_tiktok_inbox",
            "download_status": "completed", "legacy_vidbee_task_id": None, "legacy_result_reference": proof}
        task = {"id": task_id, "project_id": project_id, "country": entry["country"], "keyword": entry["keyword"],
            "product_id": product_id, "source_video_id": new_id("source"), "current_stage": "person", "status": "COLLECTED",
            "progress": 0, "thumbnail": "", "created_at": timestamp, "updated_at": timestamp, "execution_mode": "integration",
            "context": {"task_context": context, "videofusion_source_admission": proof}, "collector_result": result}
        source = {"id": source_id, "task_id": task_id, "type": "source", "asset_type": "SOURCE_VIDEO",
            "name": source_path.name, "thumbnail": "", **{key: media[key] for key in ("width", "height", "fps", "duration", "codec")},
            "country": task["country"], "keyword": task["keyword"], "status": "downloaded", "storage_path": str(source_path),
            "external_path": str(source_path), "created_at": timestamp, "sha256": entry["source_sha256"], "size": source_path.stat().st_size,
            "mime_type": mimetypes.guess_type(source_path.name)[0] or "application/octet-stream", "source_system": source_system,
            "source_url": context["video_url"], "legacy_video_id": context["video_id"], "legacy_context_id": context["context_id"],
            "registry_status": "registered", "legacy_reference": {"videofusion_source_admission": proof,
                "processing_run_id": run_id, "version": 1, "full_decode_verified": True},
            "probe_metadata": {**media, "full_decode_verified": True}}

        def commit(current):
            matched = self._matching_task(current, packet)
            if matched:
                return matched
            if not any(row["id"] == project_id for row in current["projects"]):
                raise HTTPException(409, "VIDEO_FUSION_FACTORY_PROJECT_CHANGED")
            current["products"].append({"id": product_id, "name": task["keyword"], "country": task["country"],
                "image": product_images[0], "url": "", "binding_reference": "",
                "description": "人工选用素材的商品参考" if operator else "TikTok_Auto 已筛选素材的商品参考",
                "status": "active", "keywords": [task["keyword"]]})
            current["tasks"].append(task)
            current["assets"].append(source)
            if claim_identity(current, task_id, context["video_id"], context["video_url"])["duplicate"]:
                raise HTTPException(409, "VIDEO_FUSION_CANONICAL_SOURCE_CONFLICT")
            current["legacy_bindings"].append({"id": new_id("bind"), "task_id": task_id, "project_id": project_id,
                "product_id": product_id, "source_system": source_system, "context_id": context["context_id"],
                "source_document": context["source_document"], "source_row": context["source_row"], "video_id": context["video_id"],
                "source_path": str(source_path), "sha256": source["sha256"], "legacy_reference": proof, "created_at": timestamp})
            current["stages"].extend({"id": task_id + "-" + name, "task_id": task_id, "name": name,
                "status": "skipped" if operator and name in {"collector", "analysis"} else
                    "success" if name in SOURCE_STAGES else "not_connected" if name == "publish" else "pending",
                "start_time": None, "end_time": timestamp if name in SOURCE_STAGES else None,
                "duration": 0, "retry_count": 0, "error": None} for name in PRODUCTION_STAGES)
            current["runs"].append({"id": run_id, "task_id": task_id, "stage": "download",
                "provider": "VideoFusionSourceAdmission", "status": "success", "progress": 100,
                "created_at": timestamp, "finished_at": timestamp,
                "logs": ["核验人工选用记录、原片完整解码及商品图；保留原筛选结果和水印核验状态" if operator else
                    "核验 TikTok_Auto 清单、原片完整解码及商品图；复用原文件，未启动下载或外部请求"],
                "idempotency_key": entry["handoff_id"] + ":source-admission",
                "resource_info": {"source_asset_id": source_id, "source_sha256": source["sha256"], "new_downloads": 0}})
            audit(current, "videofusion.source_admitted", entry["handoff_id"], json.dumps(proof, ensure_ascii=False), task_id)
            return task, source

        try:
            admitted = self.repository.mutate(commit)
        except Exception:
            shutil.rmtree(folder)
            raise
        if admitted[0]["id"] != task_id:
            shutil.rmtree(folder)
            self._verify_admission_identity(admitted[0], packet, already_imported=already_imported)
            return self._verify_existing(admitted, packet)
        return admitted

    def _verify_admission_identity(self, task, packet, *, already_imported):
        saved = task.get("context", {}).get("videofusion_source_admission")
        if saved:
            if (saved.get("handoff_id") != packet["handoff_id"]
                    or saved.get("packet_sha256") != packet["_packet_sha256"]):
                raise HTTPException(409, "VIDEO_FUSION_HANDOFF_PACKET_CHANGED")
        elif not already_imported:
            # Verify the source receipt independently of a matching historical task.
            self._trusted_entry(packet)
