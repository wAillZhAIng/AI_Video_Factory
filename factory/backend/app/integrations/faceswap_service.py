"""Scheme A post-cutout face-swap service, Face Library management, and per-asset face selection."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.config import STUDIO_ROOT
from app.domain import audit, find, now
from app.integrations.file_lock import lock_file

FACESWAP_ROOT = STUDIO_ROOT / "faceswap"
REQUIRED_MODELS = (
    "retinaface_10g", "arcface_w600k_r50", "fairface",
    "hyperswap_1a_256", "xseg_3", "bisenet_resnet_34", "gfpgan_1.4",
)
MODEL_FILES = {
    "retinaface_10g": "retinaface_10g.onnx",
    "arcface_w600k_r50": "arcface_w600k_r50.onnx",
    "fairface": "fairface.onnx",
    "hyperswap_1a_256": "hyperswap_1a_256.onnx",
    "xseg_3": "xseg_3.onnx",
    "bisenet_resnet_34": "bisenet_resnet_34.onnx",
    "gfpgan_1.4": "gfpgan_1.4.onnx",
}
DEFAULT_SETTINGS = {
    "enabled": True,
    "multi_host_mode": "primary_only",
    "enhancer_enabled": False,
    "enhancer_blend": 0.55,
    "yaw_fade_start_deg": 50.0,
    "yaw_fade_end_deg": 65.0,
    "occlusion_skip_visible": 0.32,
    "temp_dir": "",
    "swap_passes": 2,
    "frame_stride_60fps": 2,
    "color_match_strength": 0.65,
    "max_host_similarity": 0.35,
}
LOCK_NAME = "gpu_compute.lock"
FACE_LIBRARY_LOCK = "face_library.lock"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}


class FaceSwapSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    multi_host_mode: str = Field(default="primary_only", pattern=r"^(primary_only|swap_top_two)$")
    enhancer_enabled: bool = False
    enhancer_blend: float = Field(default=0.55, ge=0, le=1)
    yaw_fade_start_deg: float = Field(default=50.0, ge=20, le=85)
    yaw_fade_end_deg: float = Field(default=65.0, ge=25, le=90)
    occlusion_skip_visible: float = Field(default=0.32, ge=0.05, le=0.6)
    temp_dir: str = Field(default="", max_length=1024)
    swap_passes: int = Field(default=2, ge=1, le=2)
    frame_stride_60fps: int = Field(default=2, ge=1, le=2)
    color_match_strength: float = Field(default=0.65, ge=0, le=1)
    max_host_similarity: float = Field(default=0.35, ge=0.1, le=0.9)


class GenerateLibraryFacesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    country: str = Field(default="", max_length=80)
    gender: str = Field(default="female", pattern=r"^(female|male)$")
    age_group: str = Field(default="20s", pattern=r"^(20s|30s|40s\+)$")
    count: int = Field(default=1, ge=1, le=20)
    style_prompt: str = Field(default="", max_length=400)
    name_prefix: str = Field(default="", max_length=80)


class UpdateLibraryFaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=120)
    country: str | None = Field(default=None, max_length=80)
    gender: str | None = Field(default=None, pattern=r"^(female|male)$")
    age_group: str | None = Field(default=None, pattern=r"^(20s|30s|40s\+)$")
    enabled: bool | None = None
    tags: list[str] | None = None


class SaveAssetFaceSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    face_ids: list[str] = Field(default_factory=list, max_length=50)


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(path: Path, data: dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=f".{path.name}.", delete=False, encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        temporary = Path(handle.name)
    temporary.replace(path)


class FaceSwapService:
    def __init__(self, repository, settings, *, project_root: Path | None = None):
        self.repository, self.settings = repository, settings
        self.root = Path(project_root).resolve() if project_root else FACESWAP_ROOT
        self.storage = Path(settings.storage_root).resolve()
        self.base = self.storage / "faceswap"
        self.cache_root = self.storage / "faceswap_cache"
        self.library_root = self.storage / "face_library"
        self.library_index_path = self.library_root / "index.json"
        self.library_lock_path = self.library_root / FACE_LIBRARY_LOCK
        self.lock_path = self.storage.parent / LOCK_NAME
        self.settings_path = self.base / "settings.json"

    # ------------------------------------------------------------------ settings / status
    def load_settings(self) -> dict:
        values = dict(DEFAULT_SETTINGS)
        try:
            values.update(json.loads(self.settings_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        return FaceSwapSettings.model_validate({k: v for k, v in values.items() if k in DEFAULT_SETTINGS}).model_dump()

    def save_settings(self, values: dict) -> dict:
        checked = FaceSwapSettings.model_validate(values).model_dump()
        if checked["yaw_fade_end_deg"] <= checked["yaw_fade_start_deg"]:
            raise HTTPException(422, "FACESWAP_YAW_RANGE_INVALID")
        _atomic_write_json(self.settings_path, checked)
        return checked

    def python(self) -> Path:
        return self.root / ".venv" / "bin" / "python"

    def status(self) -> dict:
        models = {name: (self.root / "models" / MODEL_FILES[name]).is_file() for name in REQUIRED_MODELS}
        python_ready = self.python().is_file()
        mflux = (self.root / ".venv" / "bin" / "mflux-generate-z-image-turbo").is_file()
        ready = python_ready and all(models.values()) and mflux
        settings = self.load_settings()
        return {
            "enabled": settings["enabled"],
            "ready": ready,
            "python_ready": python_ready,
            "mflux_ready": mflux,
            "models": models,
            "missing_models": [k for k, v in models.items() if not v],
            "settings": settings,
            "library_count": len(self._read_library_unlocked()),
            "message": "本机换脸环境就绪（抠像后流式换脸+叠背景）" if ready else "本机换脸环境未就绪（缺少 Python 3.12 环境、模型或本地生图命令），将不执行换脸",
        }

    def is_enabled(self) -> bool:
        return bool(self.load_settings()["enabled"])

    def is_ready(self) -> bool:
        return bool(self.status()["ready"])

    # ------------------------------------------------------------------ face library
    def _read_library_unlocked(self) -> list[dict]:
        try:
            data = json.loads(self.library_index_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("faces"), list):
                return data["faces"]
        except (OSError, ValueError):
            pass
        return []

    def _mutate_library(self, mutator):
        self.library_root.mkdir(parents=True, exist_ok=True)
        with self.library_lock_path.open("a") as lock:
            lock_file(lock)
            faces = self._read_library_unlocked()
            result = mutator(faces)
            _atomic_write_json(self.library_index_path, {"schema": "face_library.v1", "faces": faces})
            return result

    def _run_library_cli(self, argv: list[str]) -> dict:
        if not self.python().is_file():
            raise HTTPException(409, "FACESWAP_ENV_NOT_READY：缺少 faceswap/.venv Python 3.12 环境")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a") as lock:
            lock_file(lock)
            result = subprocess.run(
                [str(self.python()), "-B", str(self.root / "face_library_cli.py"), *argv],
                cwd=self.root,
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        return result

    def list_library(self, *, country: str | None = None, gender: str | None = None,
                     age_group: str | None = None, enabled: bool | None = None, q: str | None = None) -> dict:
        faces = self._read_library_unlocked()
        filtered = []
        query = (q or "").strip().lower()
        for row in faces:
            if country and (row.get("country") or "").strip().lower() != country.strip().lower():
                continue
            if gender and row.get("gender") != gender:
                continue
            if age_group and row.get("age_group") != age_group:
                continue
            if enabled is not None and bool(row.get("enabled", True)) is not enabled:
                continue
            if query:
                hay = f"{row.get('name', '')} {row.get('country', '')} {row.get('gender', '')} {row.get('age_group', '')} {' '.join(row.get('tags') or [])}".lower()
                if query not in hay:
                    continue
            filtered.append({**row, "image_url": f"/api/faceswap/library/{row['face_id']}/image"})
        filtered.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return {"items": filtered, "total": len(filtered)}

    def face_image_path(self, face_id: str) -> Path:
        if not re.fullmatch(r"face-[a-f0-9]{16}", face_id):
            raise HTTPException(404, "FACE_LIBRARY_NOT_FOUND")
        entry = next((row for row in self._read_library_unlocked() if row.get("face_id") == face_id), None)
        if not entry:
            raise HTTPException(404, "FACE_LIBRARY_NOT_FOUND")
        path = Path(entry.get("face_path") or "")
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(self.library_root):
            raise HTTPException(404, "FACE_LIBRARY_IMAGE_NOT_FOUND")
        return path.resolve()

    def upload_face(self, file_bytes: bytes, filename: str, *, name: str, country: str = "",
                    gender: str | None = None, age_group: str | None = None, tags: list[str] | None = None) -> dict:
        if not file_bytes or len(file_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(422, "FACE_LIBRARY_IMAGE_SIZE_INVALID")
        suffix = Path(filename or "").suffix.lower() or ".png"
        if suffix not in IMAGE_EXTENSIONS:
            raise HTTPException(422, "FACE_LIBRARY_IMAGE_FORMAT_INVALID：只支持 png/jpg/jpeg/webp")
        face_id = "face-" + uuid.uuid4().hex[:16]
        entry_dir = self.library_root / face_id
        with tempfile.TemporaryDirectory(prefix="face-upload-") as staging:
            tmp = Path(staging)
            raw_img = tmp / ("upload" + suffix)
            raw_img.write_bytes(file_bytes)
            meta_path = tmp / "meta.json"
            meta_path.write_text(json.dumps({"gender": gender or None, "age_group": age_group or None}), encoding="utf-8")
            out_path = tmp / "result.json"
            proc = self._run_library_cli([
                "--mode", "ingest",
                "--image", str(raw_img),
                "--output-dir", str(entry_dir),
                "--meta", str(meta_path),
                "--output", str(out_path),
            ])
            try:
                payload = json.loads(out_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                shutil.rmtree(entry_dir, ignore_errors=True)
                raise HTTPException(409, "FACE_LIBRARY_INGEST_FAILED：" + (proc.stderr or "")[-300:])
            if payload.get("status") != "READY":
                shutil.rmtree(entry_dir, ignore_errors=True)
                raise HTTPException(422, f"{payload.get('error_code', 'FACE_LIBRARY_GATE_FAILED')}：{payload.get('message', '请上传清晰正脸照片')}")

        record = {
            "face_id": face_id,
            "name": name.strip() or f"上传人脸 {face_id[-4:]}",
            "country": country.strip(),
            "gender": payload["gender"],
            "age_bucket": payload["age_bucket"],
            "age_group": payload["age_group"],
            "source": "upload",
            "enabled": True,
            "tags": [t.strip() for t in (tags or []) if t.strip()],
            "face_path": payload["face_path"],
            "face_sha256": payload["face_sha256"],
            "embedding_path": payload["embedding_path"],
            "embedding_sha256": payload["embedding_sha256"],
            "use_count": 0,
            "created_at": now(),
        }
        self._mutate_library(lambda faces: faces.append(record))
        return {**record, "image_url": f"/api/faceswap/library/{face_id}/image"}

    def generate_library_faces(self, payload: dict) -> dict:
        req = GenerateLibraryFacesRequest.model_validate(payload).model_dump()
        if not self.is_ready():
            raise HTTPException(409, "FACESWAP_ENV_NOT_READY：" + self.status()["message"])
        existing_paths = [
            row["embedding_path"] for row in self._read_library_unlocked()
            if row.get("embedding_path") and Path(row["embedding_path"]).is_file()
        ]
        seed = int(uuid.uuid4().int % 1_000_000) + 17
        with tempfile.TemporaryDirectory(prefix="face-lib-gen-") as staging:
            tmp = Path(staging)
            req_path = tmp / "request.json"
            out_path = tmp / "result.json"
            req_path.write_text(json.dumps({
                **req,
                "seed": seed,
                "library_root": str(self.library_root),
                "existing_embedding_paths": existing_paths,
            }, ensure_ascii=False), encoding="utf-8")
            proc = self._run_library_cli(["--mode", "generate", "--request", str(req_path), "--output", str(out_path)])
            try:
                result = json.loads(out_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raise HTTPException(409, "FACE_LIBRARY_GENERATE_FAILED：" + (proc.stderr or "")[-300:])
            if result.get("status") != "READY":
                raise HTTPException(409, f"{result.get('error_code', 'FACESWAP_FACE_GENERATION_FAILED')}：{result.get('message', '')}")

        prefix = (req.get("name_prefix") or "").strip() or (req.get("country") or "AI")
        created_records = []
        for idx, item in enumerate(result.get("created") or [], 1):
            rec = {
                "face_id": item["face_id"],
                "name": f"{prefix}-{item['gender']}-{item['age_group']}-{item['face_id'][-4:]}" if len(result.get("created") or []) == 1 else f"{prefix}-{idx:02d}-{item['face_id'][-4:]}",
                "country": item["country"],
                "gender": item["gender"],
                "age_bucket": item["age_group"],
                "age_group": item["age_group"],
                "source": "ai_generated",
                "enabled": True,
                "tags": ["AI生成"],
                "seed": item.get("seed"),
                "prompt": item.get("prompt"),
                "face_path": item["face_path"],
                "face_sha256": item["face_sha256"],
                "embedding_path": item["embedding_path"],
                "embedding_sha256": item["embedding_sha256"],
                "use_count": 0,
                "created_at": now(),
            }
            created_records.append(rec)
        self._mutate_library(lambda faces: faces.extend(created_records))
        return {
            "created": [{**r, "image_url": f"/api/faceswap/library/{r['face_id']}/image"} for r in created_records],
            "count": len(created_records),
        }

    def update_face(self, face_id: str, patch: dict) -> dict:
        checked = UpdateLibraryFaceRequest.model_validate(patch).model_dump(exclude_none=True)

        def mutate(faces):
            row = next((f for f in faces if f.get("face_id") == face_id), None)
            if row is None:
                raise HTTPException(404, "FACE_LIBRARY_NOT_FOUND")
            row.update(checked)
            row["updated_at"] = now()
            return dict(row)

        updated = self._mutate_library(mutate)
        return {**updated, "image_url": f"/api/faceswap/library/{face_id}/image"}

    def delete_face(self, face_id: str) -> dict:
        def mutate(faces):
            idx = next((i for i, f in enumerate(faces) if f.get("face_id") == face_id), None)
            if idx is None:
                raise HTTPException(404, "FACE_LIBRARY_NOT_FOUND")
            return faces.pop(idx)

        removed = self._mutate_library(mutate)
        entry_dir = self.library_root / face_id
        if entry_dir.exists() and entry_dir.resolve().is_relative_to(self.library_root):
            shutil.rmtree(entry_dir, ignore_errors=True)

        def scrub_tasks(state):
            for task in state.get("tasks", []):
                ctx = task.get("context") or {}
                for container_key in ("face_selection",):
                    sel = ctx.get(container_key)
                    if isinstance(sel, dict) and face_id in (sel.get("face_ids") or []):
                        sel["face_ids"] = [fid for fid in sel["face_ids"] if fid != face_id]
                        if not sel["face_ids"]:
                            sel["mode"] = "auto_new"
                per_asset = ctx.get("asset_face_selections")
                if isinstance(per_asset, dict):
                    for sel in per_asset.values():
                        if isinstance(sel, dict) and face_id in (sel.get("face_ids") or []):
                            sel["face_ids"] = [fid for fid in sel["face_ids"] if fid != face_id]
                            if not sel["face_ids"]:
                                sel["mode"] = "auto_new"

        self.repository.mutate(scrub_tasks)
        return {"deleted": True, "face_id": removed["face_id"]}

    # ------------------------------------------------------------------ per-asset selection & Scheme A dispatch
    def _selection_for_task_asset(self, state, task: dict, asset: dict) -> dict:
        ctx = task.get("context") or {}
        per_asset = ctx.get("asset_face_selections") or {}
        raw = per_asset.get(asset["id"])
        if raw is None and asset.get("type") == "person":
            src_id = (asset.get("legacy_reference") or {}).get("source_asset_id")
            if src_id:
                raw = per_asset.get(src_id)
        if raw is None:
            raw = ctx.get("face_selection")
        raw = raw if isinstance(raw, dict) else {}
        library_map = {row["face_id"]: row for row in self._read_library_unlocked()}
        valid_ids = [fid for fid in (raw.get("face_ids") or []) if fid in library_map and library_map[fid].get("enabled", True)]
        mode = "library" if valid_ids else "auto_new"
        faces = [
            {
                "face_id": library_map[fid]["face_id"],
                "name": library_map[fid].get("name"),
                "country": library_map[fid].get("country"),
                "gender": library_map[fid].get("gender"),
                "age_group": library_map[fid].get("age_group"),
                "source": library_map[fid].get("source"),
                "image_url": f"/api/faceswap/library/{fid}/image",
            }
            for fid in valid_ids
        ]
        return {
            "asset_id": asset["id"],
            "asset_type": asset["type"],
            "task_id": task["id"],
            "mode": mode,
            "face_ids": valid_ids,
            "faces": faces,
            "version": raw.get("version"),
            "updated_at": raw.get("updated_at"),
        }

    def get_face_selection(self, asset_id: str) -> dict:
        state = self.repository.state()
        asset = next((a for a in state["assets"] if a["id"] == asset_id), None)
        if asset is None or asset.get("type") not in {"source", "person"}:
            raise HTTPException(404, "ASSET_NOT_FOUND：仅支持原始视频或纯人像视频设置人脸选择")
        task = find(state, "tasks", asset["task_id"])
        return self._selection_for_task_asset(state, task, asset)

    def save_face_selection(self, asset_id: str, face_ids: list[str]) -> dict:
        deduped = list(dict.fromkeys(fid.strip() for fid in face_ids if isinstance(fid, str) and fid.strip()))
        library_map = {row["face_id"]: row for row in self._read_library_unlocked()}
        for fid in deduped:
            entry = library_map.get(fid)
            if entry is None:
                raise HTTPException(404, f"FACE_LIBRARY_NOT_FOUND:{fid}")
            if not entry.get("enabled", True):
                raise HTTPException(409, f"FACE_LIBRARY_DISABLED:{fid}")
            for p_key in ("face_path", "embedding_path"):
                p = Path(entry.get(p_key) or "")
                if p.is_symlink() or not p.is_file() or not p.resolve().is_relative_to(self.library_root):
                    raise HTTPException(409, f"FACE_LIBRARY_MEDIA_MISSING:{fid}")

        state = self.repository.state()
        asset = next((a for a in state["assets"] if a["id"] == asset_id and a.get("registry_status") == "registered"), None)
        if asset is None or asset.get("type") not in {"source", "person"}:
            raise HTTPException(404, "ASSET_NOT_FOUND：仅支持已登记的原始视频或纯人像视频")
        task_id = asset["task_id"]
        version = uuid.uuid4().hex[:12]
        record = {
            "mode": "library" if deduped else "auto_new",
            "face_ids": deduped,
            "asset_id": asset_id,
            "version": version,
            "updated_at": now(),
        }

        def mutate(current):
            row = find(current, "tasks", task_id)
            ctx = row.setdefault("context", {})
            ctx["face_selection"] = dict(record)
            ctx.setdefault("asset_face_selections", {})[asset_id] = dict(record)
            if asset.get("type") == "person":
                prod = ctx.setdefault("production", {})
                has_compositions = any(a.get("task_id") == task_id and a.get("type") == "compose" for a in current.get("assets", []))
                if has_compositions:
                    prod["compose_generation"] = prod.get("compose_generation", 1) + 1
            msg = f"保存人脸选择：{len(deduped)} 张人脸库人脸" if deduped else "恢复默认：每次自动生成全新人脸"
            audit(current, "faceswap.selection.saved", asset_id, msg, task_id)

        self.repository.mutate(mutate)
        return self.get_face_selection(asset_id)

    def resolve_compose_face_plan(self, task: dict, person: dict, prompt: dict, *, state: dict | None = None) -> dict:
        state = self.repository.state() if state is None else state
        selection = self._selection_for_task_asset(state, task, person)
        ordinal = int(prompt.get("ordinal") or 1)
        if selection["mode"] == "library" and selection["face_ids"]:
            library_map = {row["face_id"]: row for row in self._read_library_unlocked()}
            face_id = selection["face_ids"][(ordinal - 1) % len(selection["face_ids"])]
            entry = library_map[face_id]
            return {
                "mode": "library",
                "selection_version": selection.get("version") or "library",
                "face_id": face_id,
                "face_name": entry.get("name") or face_id,
                "face_path": entry["face_path"],
                "face_sha256": entry["face_sha256"],
                "embedding_path": entry["embedding_path"],
                "embedding_sha256": entry["embedding_sha256"],
            }

        generation = task.get("context", {}).get("production", {}).get("compose_generation", 1)
        seed_raw = hashlib.sha256(f"{task['id']}:{person['id']}:{generation}:{ordinal}".encode()).hexdigest()[:8]
        seed = (int(seed_raw, 16) % 900_000) + 100
        # Collect target embeddings already generated for earlier ordinals of the same person & generation so all 20 auto faces differ.
        exclude_paths = []
        for asset in state.get("assets", []):
            if asset.get("task_id") != task["id"] or asset.get("type") != "compose":
                continue
            ref = asset.get("legacy_reference") or {}
            if ref.get("person_asset_id") != person["id"] or ref.get("compose_generation", 1) != generation:
                continue
            emb_path = ref.get("target_embedding_path")
            if emb_path and Path(emb_path).is_file():
                exclude_paths.append(emb_path)
        return {
            "mode": "auto_new",
            "selection_version": selection.get("version") or f"auto:{generation}",
            "seed": seed,
            "country": task.get("country") or "",
            "exclude_embedding_paths": exclude_paths,
        }

    def compose_fingerprint_token(self, task: dict, person: dict, prompt: dict, *, state: dict | None = None) -> dict:
        settings = self.load_settings()
        plan = self.resolve_compose_face_plan(task, person, prompt, state=state)
        return {
            "enabled": settings["enabled"],
            "settings": {k: settings[k] for k in (
                "multi_host_mode", "enhancer_enabled", "enhancer_blend",
                "yaw_fade_start_deg", "yaw_fade_end_deg", "occlusion_skip_visible",
                "swap_passes", "frame_stride_60fps", "color_match_strength", "max_host_similarity",
            )},
            "mode": plan["mode"],
            "selection_version": plan.get("selection_version"),
            "face_id": plan.get("face_id"),
            "face_sha256": plan.get("face_sha256"),
            "seed": plan.get("seed"),
        }

    def build_compose_payload(self, task: dict, person: dict, prompt: dict, *, state: dict | None = None) -> dict:
        settings = self.load_settings()
        if not settings["enabled"]:
            return {"enabled": False}
        if not self.python().is_file():
            raise HTTPException(409, "FACESWAP_ENV_NOT_READY：本机换脸 Python 3.12 环境未就绪")
        plan = self.resolve_compose_face_plan(task, person, prompt, state=state)
        return {
            "enabled": True,
            "script_path": str(self.root / "stream_compose.py"),
            "python_path": str(self.python()),
            "lock_path": str(self.lock_path),
            "cache_root": str(self.cache_root),
            "settings": settings,
            "face_plan": plan,
            "generation": task.get("context", {}).get("production", {}).get("compose_generation", 1),
        }

    def task_summary(self, task_id: str) -> dict:
        state = self.repository.state()
        task = find(state, "tasks", task_id)
        ctx = task.get("context") or {}
        prod = ctx.get("production") or {}
        person_id = prod.get("current_person_asset_id")
        target_asset = next((a for a in state["assets"] if a["id"] == person_id), None)
        if target_asset is None:
            target_asset = next((a for a in reversed(state["assets"]) if a["task_id"] == task_id and a["type"] == "source" and a.get("registry_status") == "registered"), None)
        selection = self._selection_for_task_asset(state, task, target_asset) if target_asset else {"mode": "auto_new", "face_ids": [], "faces": []}
        compositions = []
        for asset in state.get("assets", []):
            if asset.get("task_id") != task_id or asset.get("type") != "compose":
                continue
            ref = asset.get("legacy_reference") or {}
            compositions.append({
                "asset_id": asset["id"],
                "prompt_id": ref.get("prompt_id"),
                "face_source": ref.get("face_source"),
                "face_id": ref.get("face_id"),
                "face_name": ref.get("face_name"),
                "swap_coverage_ratio": ref.get("swap_coverage_ratio"),
                "target_face_url": f"/api/faceswap/assets/{asset['id']}/target-face" if ref.get("target_face_path") else None,
            })
        return {"task_id": task_id, "selection": selection, "compositions": compositions}

    def compose_target_face_path(self, asset_id: str) -> Path:
        state = self.repository.state()
        asset = next((a for a in state["assets"] if a["id"] == asset_id and a["type"] == "compose"), None)
        if not asset:
            raise HTTPException(404, "FACESWAP_MEDIA_NOT_FOUND")
        raw = (asset.get("legacy_reference") or {}).get("target_face_path")
        if not raw:
            raise HTTPException(404, "FACESWAP_MEDIA_NOT_FOUND")
        path = Path(raw)
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(self.storage):
            raise HTTPException(404, "FACESWAP_MEDIA_NOT_FOUND")
        return path.resolve()


def create_faceswap_router(service: FaceSwapService):
    router = APIRouter(prefix="/api/faceswap", tags=["faceswap"])

    @router.get("/settings")
    def get_settings():
        return service.load_settings()

    @router.put("/settings")
    def put_settings(payload: FaceSwapSettings):
        return service.save_settings(payload.model_dump())

    @router.get("/status")
    def get_status():
        return service.status()

    @router.get("/library")
    def list_library(country: str | None = None, gender: str | None = None, age_group: str | None = None,
                     enabled: bool | None = None, q: str | None = None):
        return service.list_library(country=country, gender=gender, age_group=age_group, enabled=enabled, q=q)

    @router.post("/library/upload")
    async def upload_face(
        file: UploadFile = File(...),
        name: str = Form(""),
        country: str = Form(""),
        gender: str | None = Form(None),
        age_group: str | None = Form(None),
        tags: str = Form(""),
    ):
        data = await file.read(MAX_UPLOAD_BYTES + 1)
        tag_list = [t.strip() for t in re.split(r"[,，\s]+", tags) if t.strip()] if tags else []
        return await asyncio.to_thread(
            service.upload_face,
            data,
            file.filename or "upload.png",
            name=name,
            country=country,
            gender=gender or None,
            age_group=age_group or None,
            tags=tag_list,
        )

    @router.post("/library/generate")
    async def generate_faces(payload: GenerateLibraryFacesRequest):
        return await asyncio.to_thread(service.generate_library_faces, payload.model_dump())

    @router.patch("/library/{face_id}")
    def update_face(face_id: str, payload: UpdateLibraryFaceRequest):
        return service.update_face(face_id, payload.model_dump(exclude_none=True))

    @router.delete("/library/{face_id}")
    def delete_face(face_id: str):
        return service.delete_face(face_id)

    @router.get("/library/{face_id}/image")
    def face_image(face_id: str):
        return FileResponse(service.face_image_path(face_id))

    @router.get("/assets/{asset_id}/face-selection")
    def get_asset_face_selection(asset_id: str):
        return service.get_face_selection(asset_id)

    @router.put("/assets/{asset_id}/face-selection")
    def put_asset_face_selection(asset_id: str, payload: SaveAssetFaceSelectionRequest):
        return service.save_face_selection(asset_id, payload.face_ids)

    @router.get("/tasks/{task_id}/summary")
    def task_summary(task_id: str):
        return service.task_summary(task_id)

    @router.get("/assets/{asset_id}/target-face")
    def compose_target_face(asset_id: str):
        return FileResponse(service.compose_target_face_path(asset_id))

    return router
