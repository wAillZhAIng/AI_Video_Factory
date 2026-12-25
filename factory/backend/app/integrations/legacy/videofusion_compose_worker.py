"""Run VideoFusion Studio composition on registered Factory media."""

import argparse
import hashlib
import json
import math
import re
from fractions import Fraction
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

if __package__:
    from .video_worker import base_result, digest, emit, load_legacy, safe, write_json
    from app.integrations.media_contract import (command, composition_mother_identity, decode_verify, decode_verify_fast,
                                                 paired_verify, probe, verify_composition_audio,
                                                 verify_composition_timeline, verify_reconstructed_composition)
    from app.integrations.factory_background_composition import render_background
    from app.integrations.file_lock import lock_file
else:
    # This worker is intentionally executable as a script by the Factory
    # adapter. Add Factory's backend root before importing the neutral media
    # contract; never import the cutout service or retired Comfy worker.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from video_worker import base_result, digest, emit, load_legacy, safe, write_json
    from app.integrations.media_contract import (command, composition_mother_identity, decode_verify, decode_verify_fast,
                                                 paired_verify, probe, verify_composition_audio,
                                                 verify_composition_timeline, verify_reconstructed_composition)
    from app.integrations.factory_background_composition import render_background
    from app.integrations.file_lock import lock_file

RENDERER = Path(__file__).resolve().parents[1] / "factory_background_composition.py"
MEDIA_CONTRACT = Path(__file__).resolve().parents[1] / "media_contract.py"
ENGINE = "VideoFusion Studio"


def implementation_fingerprint():
    return {"renderer_sha256": digest(RENDERER), "adapter_sha256": digest(Path(__file__)),
            "validation_sha256": digest(MEDIA_CONTRACT),
            "ffmpeg": ffmpeg_version(), "audio_ffmpeg": ffmpeg_version(audio_ffmpeg()), "engine": ENGINE}


def audio_ffmpeg():
    # Composition owns its decoder; it must not reach into the Jianying
    # cutout package or an external Studio checkout for an executable.
    return "ffmpeg"


def ffmpeg_version(executable="ffmpeg"):
    ffmpeg = shutil.which(executable)
    if not ffmpeg:
        raise ValueError("VideoFusion Studio 需要本机 FFmpeg")
    return subprocess.check_output([ffmpeg, "-version"], timeout=10).decode().splitlines()[0]


def compose_settings(config):
    short_side = int(config.get("output_short_side", 1080))
    crf = int(config.get("output_crf", 18))
    if short_side <= 0 or not 0 <= crf <= 51:
        raise ValueError("VideoFusion Studio 合成尺寸或编码质量无效")
    return {"short_side": short_side, "crf": crf}


def readiness(config):
    result = base_result("readiness", {})
    compose_settings(config)
    identity = implementation_fingerprint()
    filters = subprocess.check_output(["ffmpeg", "-hide_banner", "-filters"], timeout=10).decode()
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], timeout=10).decode()
    filter_names = {line.split()[1] for line in filters.splitlines() if len(line.split()) > 1}
    encoder_names = {line.split()[1] for line in encoders.splitlines() if len(line.split()) > 1}
    ready = {"overlay", "alphamerge", "scale", "loop"} <= filter_names and {"libx264", "aac"} <= encoder_names
    result.update(status="READY" if ready else "NOT_CONNECTED", metadata={"business_executed": False,
        "paid_requests": 0, "checks": [
            {"name": "VideoFusion Studio", "status": "READY" if ready else "MISSING", "ok": ready,
             "message": "VideoFusion Studio 本地叠加与编码已就绪" if ready else "FFmpeg 缺少 VideoFusion Studio 合成所需的滤镜或编码器",
             "implementation": identity},
            {"name": "Configuration", "status": "READY", "ok": True, "message": "合成读取审核通过的 RGB 与 Alpha"}]})
    return result


_FAST_DIGEST_MIN_BYTES = 4 * 1024 * 1024


def verified_digest(path: Path, storage: Path) -> str:
    """Stat-guarded persistent SHA-256 cache for multi-GB lossless FFV1 masters across 20 ordinals."""
    resolved = Path(path).resolve(strict=True)
    try:
        st = resolved.stat()
    except OSError:
        return digest(resolved)
    if st.st_size < _FAST_DIGEST_MIN_BYTES or not resolved.is_relative_to(storage):
        return digest(resolved)
    cache_dir = storage / "faceswap_cache"
    cache_file = cache_dir / ".verified_digests.json"
    lock_path = cache_dir / ".verified_digests.lock"
    sig = [int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns), int(getattr(st, "st_ctime_ns", 0))]
    key = str(resolved)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as lock:
            lock_file(lock)
            entries = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.is_file() else {}
            hit = entries.get(key)
            if isinstance(hit, dict) and hit.get("sig") == sig and isinstance(hit.get("sha256"), str) and len(hit["sha256"]) == 64:
                return hit["sha256"]
    except (OSError, ValueError, TypeError):
        pass
    computed = digest(resolved)
    try:
        with lock_path.open("a") as lock:
            lock_file(lock)
            entries = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.is_file() else {}
            if not isinstance(entries, dict):
                entries = {}
            if len(entries) >= 256:
                for old_key in list(entries.keys())[:64]:
                    entries.pop(old_key, None)
            entries[key] = {"sig": sig, "sha256": computed}
            write_json(cache_file, entries)
    except (OSError, ValueError, TypeError):
        pass
    return computed


def _extract_job_ordinal(job) -> int:
    if isinstance(job, dict):
        raw_ord = job.get("ordinal")
        if isinstance(raw_ord, int) and raw_ord >= 1:
            return raw_ord
        raw_id = str(job.get("id") or "")
        digits = re.sub(r"\D+", "", raw_id)
        if digits:
            return max(1, int(digits))
    return 1


def owned_media(value, storage):
    raw = Path(value)
    path = raw.resolve(strict=True)
    if raw.is_symlink() or not path.is_relative_to(storage) or not path.is_file():
        raise ValueError("videofusion_composition_media_outside_storage")
    return path



def verified_import_evidence(context, person, reference, manifest, manifest_path, media, storage):
    """Reuse the full decode of the exact imported tracks after their SHA checks."""
    if (person.get("source_system") != "VideoFusionStudio"
            or reference.get("full_decode_verified") is not True
            or manifest.get("schema") != "factory.foreground.v1"
            or manifest.get("status") != "READY"
            or manifest.get("workflow_source") != "videofusion_studio"
            or manifest.get("task_id") != context["task_id"]
            or manifest.get("context_id") != context["context_id"]
            or manifest.get("alpha_mode") != "straight"
            or manifest.get("presentation_timestamps_verified") is not True):
        return False

    def read_bound_json(path, filename, sha256):
        resolved = owned_media(path, storage)
        if resolved != manifest_path.parent / filename:
            raise ValueError("import_evidence_path_mismatch")
        raw = resolved.read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise ValueError("import_evidence_hash_mismatch")
        return json.loads(raw)

    try:
        proof = manifest["videofusion_handoff"]
        if (proof["input_rgb_sha256"] != person["sha256"]
                or proof["input_alpha_sha256"] != reference["alpha_sha256"]
                or reference["workflow_sha256"] != manifest["workflow_sha256"]
                or reference["frame_hashes_sha256"] != manifest["frame_hashes_sha256"]
                or reference["time_mapping_sha256"] != manifest["time_mapping_sha256"]):
            return False
        recipe = read_bound_json(manifest["workflow_path"], "import_recipe.json", manifest["workflow_sha256"])
        if (recipe.get("schema") not in {"factory.manual-import.v1", "factory.jianying-export-import.v1"}
                or recipe.get("videofusion_exported_tracks_reused") is not True):
            return False
        frames = media["frame_count"]
        for recorded in (manifest["media"], manifest["rgb_media"], manifest["alpha_media"]):
            if (any(recorded[key] != media[key] for key in ("frame_count", "width", "height"))
                    or not math.isfinite(recorded["fps"]) or abs(recorded["fps"] - media["fps"]) > .001):
                return False
        if (frames <= 0 or media["codec"] != "ffv1" or media["pix_fmt"] != "gbrp16le"
                or manifest["rgb_media"]["codec"] != "ffv1" or manifest["rgb_media"]["pix_fmt"] != "gbrp16le"
                or manifest["alpha_media"]["codec"] != "ffv1" or manifest["alpha_media"]["pix_fmt"] != "gray16le"
                or manifest["alpha_media"]["audio"] or manifest["rgb_media"]["audio"] != media["audio"]):
            return False
        hashes = read_bound_json(reference["frame_hashes_path"], "frame_hashes.json", manifest["frame_hashes_sha256"])
        mapping = read_bound_json(reference["time_mapping_path"], "time_mapping.json", manifest["time_mapping_sha256"])
        if (hashes.get("algorithm") != "sha256" or hashes.get("rgb_pixel_format") != "rgb48le"
                or hashes.get("alpha_pixel_format") != "gray16le"
                or any(not isinstance(hashes[track], list) or len(hashes[track]) != frames
                       or any(not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
                              for value in hashes[track]) for track in ("rgb", "alpha"))
                or mapping.get("source_sha256") != person["sha256"]):
            return False
        timestamps = mapping["normalized_frame_timestamps_s"]
        return (isinstance(timestamps, list) and len(timestamps) == frames
                and timestamps == mapping["alpha_frame_timestamps_s"] == mapping["original_frame_timestamps_s"]
                and all(type(value) in (int, float) and math.isfinite(value)
                        and abs(value - index / media["fps"]) <= .0015 for index, value in enumerate(timestamps)))
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return False

def pcm_sha256(path):
    return command([audio_ffmpeg(), "-v", "error", "-xerror", "-i", str(path), "-map", "0:a:0",
                    "-c:a", "pcm_s16le", "-f", "hash", "-hash", "sha256", "-"]).decode().strip()


def mux_audio(visual, rgb, original, media, output):
    master_pcm = pcm_sha256(rgb)
    original_audio = probe(original)["audio"]
    mother_audio = media["audio"]
    if len(mother_audio) != 1:
        raise ValueError("videofusion_composition_requires_one_mother_audio_track")
    source_aac = bool(len(original_audio) == 1 and original_audio[0]["codec_name"] == "aac"
        and all(original_audio[0][key] == mother_audio[0][key] for key in ("sample_rate", "channels"))
        and abs(float(original_audio[0]["start_time"]) - float(mother_audio[0]["start_time"]))
            <= 1 / int(mother_audio[0]["sample_rate"])
        and pcm_sha256(original) == master_pcm)
    source = original if source_aac else rgb
    rate = Fraction(media["fps_rational"])
    command([audio_ffmpeg(), "-nostdin", "-n", "-v", "error", "-copyts", "-i", str(visual), "-i", str(source),
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "copy" if source_aac else "alac",
             "-video_track_timescale", str(rate.numerator), "-movflags", "+faststart", str(output)])
    if pcm_sha256(output) != master_pcm:
        raise ValueError("videofusion_composition_audio_content_mismatch")
    validation = {"source": "bound_source_aac" if source_aac else "mother_rgb", "pcm_sha256": master_pcm,
                  "pcm_identical": True, "codec": "aac" if source_aac else "alac"}
    if source_aac:
        preserved = verify_composition_audio(original, output)
        validation.update({key: preserved[key] for key in ("packet_count", "packets_identical")})
    return validation


def _faceswap_identity_part(faceswap_cfg):
    if not isinstance(faceswap_cfg, dict) or not faceswap_cfg.get("enabled"):
        return {"enabled": False}
    plan = faceswap_cfg.get("face_plan") or {}
    return {
        "enabled": True,
        "generation": faceswap_cfg.get("generation", 1),
        "mode": plan.get("mode"),
        "selection_version": plan.get("selection_version"),
        "face_id": plan.get("face_id"),
        "face_sha256": plan.get("face_sha256"),
        "seed": plan.get("seed"),
        "settings": faceswap_cfg.get("settings"),
    }


def _render_with_faceswap(faceswap_cfg, *, rgb, alpha, background, original, storage,
                          rgb_sha256, alpha_sha256, bg_sha256, source_sha256, has_source_audio,
                          output, work, root, width, height, source_width, source_height,
                          fps, frame_count, crf, context):
    # Keep the venv python symlink intact (do not .resolve()) so Python sees pyvenv.cfg / site-packages.
    python_path = Path(faceswap_cfg["python_path"]).expanduser()
    if not python_path.is_file():
        raise FileNotFoundError(f"FACESWAP_PYTHON_MISSING: {python_path}")
    script_path = Path(faceswap_cfg["script_path"]).resolve(strict=True)
    ordinal = _extract_job_ordinal(context.get("job"))
    lane_idx = (ordinal - 1) % 2
    compute_lane = "gpu" if lane_idx == 0 else "ane"
    base_lock = Path(faceswap_cfg["lock_path"]).resolve()
    lock_path = base_lock.parent / ("gpu_lane_0.lock" if lane_idx == 0 else "ane_lane_1.lock")
    req_path = work / "faceswap_stream_request.json"
    out_path = work / "faceswap_stream_result.json"
    req_payload = {
        "task_id": context["task_id"],
        "prompt_id": (context.get("job") or {}).get("id"),
        "ordinal": ordinal,
        "country": context.get("country") or "",
        "rgb_path": str(rgb),
        "rgb_sha256": rgb_sha256,
        "alpha_path": str(alpha),
        "alpha_sha256": alpha_sha256,
        "background_path": str(background),
        "background_sha256": bg_sha256,
        "audio_source_path": str(original),
        "source_sha256": source_sha256,
        "has_source_audio": bool(has_source_audio),
        "storage_root": str(storage),
        "dedup_v2": True,
        "target_fps": 30.0,
        "output_path": str(output),
        "work_dir": str(work),
        "cache_root": str(faceswap_cfg["cache_root"]),
        "width": width,
        "height": height,
        "source_width": source_width,
        "source_height": source_height,
        "fps_rational": fps,
        "frame_count": frame_count,
        "crf": crf,
        "overrides": {**(faceswap_cfg.get("settings") or {}), "compute_lane": compute_lane},
        "face_plan": faceswap_cfg["face_plan"],
    }
    write_json(req_path, req_payload)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        lock_file(lock)
        proc = subprocess.run(
            [str(python_path), "-B", str(script_path), "--request", str(req_path), "--output", str(out_path)],
            cwd=str(script_path.parent),
            capture_output=True,
            text=True,
        )
    if not out_path.is_file():
        raise RuntimeError("FACESWAP_STREAM_COMPOSE_NO_OUTPUT:" + (proc.stderr or proc.stdout)[-600:])
    receipt = json.loads(out_path.read_text(encoding="utf-8"))
    if receipt.get("status") != "READY":
        raise RuntimeError(f"{receipt.get('error_code', 'FACESWAP_STREAM_COMPOSE_FAILED')}: {receipt.get('message', '')}")
    # Rewrite path references to final composition directory ``root`` so they stay valid after work.rename(root).
    if receipt.get("target_face_path"):
        receipt["target_face_path"] = str(root / Path(receipt["target_face_path"]).name)
    if receipt.get("target_embedding_path"):
        receipt["target_embedding_path"] = str(root / Path(receipt["target_embedding_path"]).name)
    if receipt.get("receipt_path"):
        receipt["receipt_path"] = str(root / Path(receipt["receipt_path"]).name)
    for face_item in receipt.get("faces") or []:
        if face_item.get("path"):
            face_item["path"] = str(root / Path(face_item["path"]).name)
    return {
        "engine": "faceswap.stream_compose.v1",
        "fps_rational": fps,
        "frame_count": frame_count,
        "width": width,
        "height": height,
        "faceswap_receipt": receipt,
    }


def compose(context, directory, storage, config):
    person, background = context["person_asset"], context["background_asset"]
    reference = person["legacy_reference"]
    rgb = owned_media(person.get("external_path") or person["storage_path"], storage)
    alpha = owned_media(reference["alpha_path"], storage)
    still = owned_media(background.get("external_path") or background["storage_path"], storage)
    mother_manifest = owned_media(reference["manifest_path"], storage)
    original = owned_media(context["source_video"], storage)
    emit(context, "compose", "校验 VideoFusion Studio 合成所需的原片、RGB、Alpha 与背景", progress=5)
    files = ((rgb, person["sha256"]), (alpha, reference["alpha_sha256"]),
             (still, background["sha256"]), (mother_manifest, reference["manifest_sha256"]),
             (original, reference["source_sha256"]))
    if (reference.get("alpha_mode", "straight") != "straight"
            or any(verified_digest(path, storage) != expected for path, expected in files)):
        raise ValueError("videofusion_composition_input_identity_mismatch")
    source_manifest = json.loads(mother_manifest.read_text())
    if person.get("source_system") == "VideoFusionStudio" and Path(source_manifest["bound_source_path"]).resolve() != original:
        raise ValueError("videofusion_composition_source_path_mismatch")
    media = probe(rgb)
    source_inputs = composition_mother_identity(person, reference, media)
    imported_evidence = verified_import_evidence(context, person, reference, source_manifest, mother_manifest, media, storage)
    if not imported_evidence:
        paired_verify(rgb, alpha, media)
    settings = compose_settings(config)
    fingerprint = implementation_fingerprint()
    faceswap_cfg = context.get("faceswap") or {}
    faceswap_identity = _faceswap_identity_part(faceswap_cfg)
    identity = hashlib.sha256(json.dumps({"task_id": context["task_id"], "context_id": context["context_id"],
        "person_asset_id": person["id"], "background_asset_id": background["id"], "job": context.get("job"),
        "inputs": [sha for _, sha in files], "settings": settings, "implementation": fingerprint,
        "faceswap": faceswap_identity, "dedup_pipeline": "tier_b_v2" if faceswap_cfg.get("enabled") else "legacy"},
        sort_keys=True).encode()).hexdigest()
    root = directory / "compositions" / identity
    if root.exists():
        manifest = json.loads((root / "manifest.json").read_text())
        output = root / "Composite.mp4"
        if (manifest["input_fingerprint"] != identity or manifest["implementation_hashes"] != fingerprint
                or manifest["status"] != "READY" or not manifest["full_decode_verified"]
                or digest(output) != manifest["output_sha256"]):
            raise ValueError("videofusion_composition_cache_mismatch")
        return manifest, root, True

    root.parent.mkdir(parents=True, exist_ok=True)
    if faceswap_cfg.get("enabled"):
        # Standardize exact 9:16 (1080x1920) or 16:9 (1920x1080) to eliminate odd source aspect ratios (e.g. 1080x1926)
        short = max(2, round(settings["short_side"] / 2) * 2)
        long_side = max(2, round((short * 16 / 9) / 2) * 2)
        width, height = (short, long_side) if media["height"] >= media["width"] else (long_side, short)
    else:
        scale = settings["short_side"] / min(media["width"], media["height"])
        width, height = (max(2, round(media[key] * scale / 2) * 2) for key in ("width", "height"))
    with TemporaryDirectory(prefix="." + identity + ".", dir=root.parent) as staging:
        work = Path(staging)
        output = work / "Composite.mp4"
        reconstructed = False
        if faceswap_cfg.get("enabled"):
            emit(context, "compose", "正在执行 Tier-B 一体化换脸、动态背景、音频重配与时间轴重构（30fps）", progress=20)
            render = _render_with_faceswap(
                faceswap_cfg, rgb=rgb, alpha=alpha, background=still, original=original, storage=storage,
                rgb_sha256=person["sha256"], alpha_sha256=reference["alpha_sha256"],
                bg_sha256=background["sha256"], source_sha256=reference["source_sha256"],
                has_source_audio=bool(media["audio"]),
                output=output, work=work, root=root, width=width, height=height,
                source_width=media["width"], source_height=media["height"],
                fps=media["fps_rational"], frame_count=media["frame_count"],
                crf=settings["crf"], context=context,
            )
            fs_receipt = render.get("faceswap_receipt") or {}
            reconstructed = bool(fs_receipt.get("timeline_reconstructed"))
            audio = fs_receipt.get("audio_reconstruction") if reconstructed else (
                mux_audio(output, rgb, original, media, output) if media["audio"] else None
            )
        else:
            visual = work / "Visual.mp4" if media["audio"] else output
            emit(context, "compose", "VideoFusion Studio 正在叠加人像与背景", progress=20)
            render = render_background(rgb=rgb, alpha=alpha, background=still, output=visual, width=width, height=height,
                fps=media["fps_rational"], frame_count=media["frame_count"], source_width=media["width"],
                source_height=media["height"], crf=settings["crf"])
            fs_receipt = None
            audio = mux_audio(visual, rgb, original, media, output) if media["audio"] else None
            if audio:
                visual.unlink()
        emit(context, "compose", "校验成片完整解码、封装规范与音画合规", progress=90)
        output_media = probe(output)
        if reconstructed:
            decode_verify_fast(output, duration=output_media.get("duration") or 0.0)
            timeline = verify_reconstructed_composition(output, media, output_media, expected_size=(width, height), expected_fps=30.0)
        else:
            decode_verify(output)
            timeline = verify_composition_timeline(output, media, output_media)
        if ((output_media["width"], output_media["height"], output_media["codec"]) != (width, height, "h264")
                or any(verified_digest(path, storage) != expected for path, expected in files)):
            raise ValueError("videofusion_composition_media_changed_or_output_invalid")
        manifest = {"schema": "factory.composition.v1", "status": "READY", "renderer": ENGINE,
            "task_id": context["task_id"], "context_id": context["context_id"], "processing_run_id": context["run_id"],
            "execution_scope": context.get("execution_scope", "PRODUCTION"), "person_asset_id": person["id"],
            "person_version": reference.get("version"), "background_asset_id": background["id"],
            "rgb_sha256": person["sha256"], "alpha_sha256": reference["alpha_sha256"],
            "background_sha256": background["sha256"], "input_fingerprint": identity,
            "implementation_hashes": fingerprint, "render": render, "cutout_inference_executions": 0,
            "input_verification": "verified_videofusion_import" if imported_evidence else "complete_decode_and_alignment",
            "new_comfy_submissions": 0, "output_sha256": digest(output), "source_media": media,
            "output_media": output_media, **source_inputs, "audio_validation": audio, "timeline_validation": timeline,
            "timeline_reconstructed": reconstructed, "dedup_pipeline": "tier_b_v2" if reconstructed else "legacy",
            "alpha_mode": "straight", "full_decode_verified": True, "created_at": time.time()}
        if fs_receipt:
            manifest["faceswap"] = {
                "schema": fs_receipt.get("schema"),
                "face_source": fs_receipt.get("face_source"),
                "face_id": fs_receipt.get("face_id"),
                "face_name": fs_receipt.get("face_name"),
                "target_face_path": fs_receipt.get("target_face_path"),
                "target_face_sha256": fs_receipt.get("target_face_sha256"),
                "target_embedding_path": fs_receipt.get("target_embedding_path"),
                "swap_coverage_ratio": fs_receipt.get("swap_coverage_ratio"),
                "compose_generation": faceswap_cfg.get("generation", 1),
                "analysis_cache_key": fs_receipt.get("analysis_cache_key"),
            }
        write_json(work / "manifest.json", manifest)
        work.rename(root)
    return manifest, root, False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy-root", type=Path, required=True)
    parser.add_argument("--stage", choices=("compose", "readiness"), required=True)
    parser.add_argument("--context", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--factory-storage-root", type=Path, required=True)
    args = parser.parse_args()
    context = json.loads(args.context.read_text())
    result = base_result(args.stage, context)
    result["provider"] = ENGINE
    try:
        config = load_legacy(args.legacy_root)
        if args.stage == "readiness":
            result.update(readiness(config), provider=ENGINE)
        else:
            manifest, directory, cached = compose(context, args.directory.resolve(), args.factory_storage_root.resolve(), config)
            manifest_path = directory / "manifest.json"
            fs_meta = manifest.get("faceswap") or {}
            result["assets"] = [{"asset_type": "COMPOSITION_VIDEO", "path": str(directory / "Composite.mp4"),
                "sha256": manifest["output_sha256"], "source_system": ENGINE,
                "legacy_reference": {"manifest_path": str(manifest_path), "manifest_sha256": digest(manifest_path),
                    **{key: manifest[key] for key in ("input_fingerprint", "rgb_sha256", "alpha_sha256", "cutout_inference_executions")},
                    **({k: fs_meta[k] for k in ("face_source", "face_id", "face_name", "target_face_path",
                                                 "target_face_sha256", "target_embedding_path",
                                                 "swap_coverage_ratio", "compose_generation") if k in fs_meta} if fs_meta else {})}}]
            result["metadata"] = {"renderer": ENGINE, "manifest_path": str(manifest_path),
                                  "full_decode_verified": True, "cache_hit": cached}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as error:
        transient_local = isinstance(error, (RuntimeError, subprocess.SubprocessError))
        result.update(status="FAILED", error_code="VIDEOFUSION_COMPOSE_FAILED",
                      error_message=safe(str(error)), retryable=transient_local)
    write_json(args.result, result)
    return 0 if result["status"] == "READY" else 1


if __name__ == "__main__":
    raise SystemExit(main())
