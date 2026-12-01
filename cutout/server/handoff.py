"""Automatic-only Factory handoff for verified Jianying cutout results.

This module accepts a source only after the Factory manifest validates it and
publishes a packet only after a Jianying Alpha-quality receipt passes.  It has
no human-approval or alternate-cutout packet path.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path


SOURCE_TYPES = {"creator_original", "creator_authorized_url", "tiktok_data_portability"}
CLEAN_ATTESTATIONS = {"creator_original_clean", "owner_export_clean"}
INBOX_SCHEMA = "tiktok-auto.videofusion-inbox.v1"
AUTO_HANDOFF_SCHEMA = "videofusion.person-automatic.v1"
AUTO_REVIEW_SCHEMA = "videofusion.person-automatic-review.v1"
AUTOMATIC_POLICY_ID = "jianying-fine-export-v1"


def _link_or_copy(source: Path, destination: Path) -> None:
    """Prefer an APFS/POSIX hardlink on the same filesystem so multi-GB masters are not duplicated."""
    if not source.is_symlink():
        try:
            os.link(source, destination)
            return
        except OSError:
            pass
    shutil.copy2(source, destination)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def approval_version_id(*, source_handoff_id, source_sha256, video_fusion_job_id, person_rgba_sha256):
    """Return the immutable result identity used as the packet directory."""
    for value in (source_handoff_id, source_sha256, person_rgba_sha256):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
            raise ValueError("HANDOFF_VERSION_IDENTITY_INVALID")
    if not isinstance(video_fusion_job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", video_fusion_job_id):
        raise ValueError("HANDOFF_VERSION_IDENTITY_INVALID")
    payload = {
        "schema": "videofusion.person-approval-version.v1",
        "source_handoff_id": source_handoff_id,
        "source_sha256": source_sha256,
        "video_fusion_job_id": video_fusion_job_id,
        "person_rgba_sha256": person_rgba_sha256,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _ffprobe_binary(ffmpeg) -> str:
    binary = Path(ffmpeg).expanduser()
    sibling = binary.with_name("ffprobe") if binary.parent != Path(".") else None
    if sibling is not None and sibling.is_file():
        return str(sibling)
    found = shutil.which("ffprobe")
    if not found:
        raise ValueError("CUTOUT_FFPROBE_MISSING")
    return found


def _video_time_base(path: Path, ffmpeg) -> str:
    completed = subprocess.run(
        [_ffprobe_binary(ffmpeg), "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=time_base", "-of", "json", str(path)],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        clock = Fraction(json.loads(completed.stdout)["streams"][0]["time_base"])
        if clock <= 0 or clock.denominator > 2**31 - 1 or clock.numerator > 2**31 - 1:
            raise ValueError("invalid clock")
    except (ValueError, KeyError, IndexError, TypeError, ZeroDivisionError) as exc:
        raise ValueError("CUTOUT_TIME_BASE_INVALID") from exc
    return f"{clock.numerator}/{clock.denominator}"


def _has_alpha_channel(path: Path, ffmpeg) -> bool:
    path = Path(path)
    if path.suffix.lower() != ".mov" or path.is_symlink() or not path.is_file():
        return False
    try:
        completed = subprocess.run(
            [_ffprobe_binary(ffmpeg), "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,profile,pix_fmt", "-of", "json", str(path)],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        stream = json.loads(completed.stdout)["streams"][0]
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError, IndexError, TypeError):
        return False
    return (
        stream.get("codec_name") == "prores"
        and stream.get("profile") in {"4444", "4444xq"}
        and str(stream.get("pix_fmt") or "").startswith(("yuva", "gbrap", "rgba", "argb", "bgra", "abgr"))
    )


def _alpha_decoder_args(path: Path) -> list[str]:
    if Path(path).suffix.lower() != ".mov":
        raise ValueError("CUTOUT_RESULT_FORMAT_UNSUPPORTED")
    return []


def default_inbox_path() -> Path:
    configured = os.environ.get("TIKTOK_AUTO_VIDEOFUSION_INBOX")
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(__file__).resolve().parents[2] / "collector" / "output" / "videofusion_inbox.json").resolve()


class HandoffStore:
    """Read Factory-verified source rows and write immutable automatic packets."""

    def __init__(self, inbox_path: Path, export_root: Path, trusted_downloads_root: Path | None = None):
        self.inbox_path = Path(inbox_path).expanduser().resolve()
        self.export_root = Path(export_root).expanduser().resolve()
        trusted = trusted_downloads_root or os.environ.get("TIKTOK_AUTO_DOWNLOADS_DIR")
        self.trusted_downloads_root = Path(
            trusted or (Path(__file__).resolve().parents[2] / "collector" / "downloads")
        ).expanduser().resolve()

    @property
    def operator_path(self):
        configured = os.environ.get("VIDEOFUSION_OPERATOR_SOURCES")
        return Path(configured).expanduser() if configured else Path(__file__).resolve().parents[2] / ".runtime" / "operator_sources.json"

    def entries(self) -> list[dict]:
        automatic = self._entries(self.inbox_path)
        operator = self._entries(self.operator_path, operator=True)
        by_id = {row["handoff_id"]: row for row in automatic}
        by_id.update({row["handoff_id"]: row for row in operator})
        return list(by_id.values())

    def entry_for(self, handoff_id: str):
        if not isinstance(handoff_id, str) or not re.fullmatch(r"[0-9a-f]{64}", handoff_id):
            return None
        return next((row for row in self.entries() if row.get("handoff_id") == handoff_id), None)

    def _entries(self, path: Path, *, operator=False) -> list[dict]:
        try:
            if path.is_symlink():
                raise ValueError("VIDEO_FUSION_MANIFEST_SYMLINK")
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("TIKTOK_INBOX_UNREADABLE") from exc
        if not isinstance(payload, dict) or payload.get("schema") != INBOX_SCHEMA or not isinstance(payload.get("entries"), list):
            raise ValueError("TIKTOK_INBOX_SCHEMA_INVALID")
        declared = Path(str(payload.get("downloads_dir") or "")).expanduser()
        if declared.is_symlink():
            raise ValueError("TIKTOK_DOWNLOAD_ROOT_INVALID")
        downloads = declared.resolve()
        if not downloads.is_dir() or downloads != self.trusted_downloads_root:
            raise ValueError("TIKTOK_DOWNLOAD_ROOT_INVALID")
        accepted = []
        for row in payload["entries"]:
            if not isinstance(row, dict):
                continue
            try:
                source = self._verified_source(row, downloads, operator=operator)
                references = self._verified_references(row, downloads)
                identity = "|".join(str(row.get(key) or "") for key in ("context_id", "video_id", "source_sha256"))
                if hashlib.sha256(identity.encode("utf-8")).hexdigest() != row.get("handoff_id"):
                    continue
                entry_digest = hashlib.sha256(json.dumps(
                    row, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")).hexdigest()
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                continue
            accepted.append({
                **{key: row.get(key) for key in (
                    "handoff_id", "country", "keyword", "context_id", "source_document", "source_row",
                    "video_id", "video_url", "author", "screening", "authorization",
                )},
                "source_video": str(source),
                "source_sha256": row["source_sha256"],
                "source_entry_sha256": entry_digest,
                "reference_images": references,
            })
        return accepted

    def _verified_source(self, row: dict, downloads: Path, *, operator=False) -> Path:
        auth = row.get("authorization", {})
        operator_adopted = (
            operator
            and row.get("screening", {}).get("decision") == "operator_adopted"
            and auth.get("source_type") == "operator_selected_local"
            and auth.get("watermark_attestation") == "not_independently_verified"
            and isinstance(auth.get("authorization_reference"), str)
            and bool(auth["authorization_reference"].strip())
        )
        if not operator_adopted and (
            row.get("screening", {}).get("decision") != "accepted"
            or auth.get("source_type") not in SOURCE_TYPES
            or not auth.get("authorization_reference")
            or auth.get("watermark_attestation") not in CLEAN_ATTESTATIONS
        ):
            raise ValueError("SOURCE_ADMISSION_NOT_VERIFIED")
        source = Path(row["source_video"]).expanduser()
        if source.is_symlink() or not source.is_file():
            raise ValueError("SOURCE_FILE_MISSING")
        source = source.resolve(strict=True)
        if not source.is_relative_to(downloads) or sha256(source) != row.get("source_sha256"):
            raise ValueError("SOURCE_HASH_OR_ROOT_MISMATCH")
        return source

    def _verified_references(self, row: dict, downloads: Path) -> list[dict]:
        references = row.get("reference_images")
        if not isinstance(references, list) or not references:
            raise ValueError("PRODUCT_REFERENCE_MISSING")
        results = []
        project_root = downloads.parent
        for item in references:
            if not isinstance(item, dict):
                raise ValueError("PRODUCT_REFERENCE_MISSING")
            path = Path(str(item.get("path") or "")).expanduser()
            if path.is_symlink() or not path.is_file():
                raise ValueError("PRODUCT_REFERENCE_MISSING")
            path = path.resolve(strict=True)
            if not path.is_relative_to(project_root) or sha256(path) != item.get("sha256"):
                raise ValueError("PRODUCT_REFERENCE_HASH_OR_ROOT_MISMATCH")
            results.append({"path": str(path), "sha256": item["sha256"]})
        return results

    @staticmethod
    def _entry_metadata(entry: dict) -> dict:
        return {key: entry.get(key) for key in (
            "country", "keyword", "context_id", "video_id", "video_url", "source_document", "source_row",
            "authorization", "screening", "reference_images",
        )}

    @staticmethod
    def _automatic_review_valid(review: dict, job: dict, entry: dict) -> bool:
        quality = review.get("alpha_quality") if isinstance(review, dict) else None
        gate = job.get("quality_gate") or (job.get("timings") or {}).get("acceptance_gate")
        coverage = quality.get("mean_foreground_coverage") if isinstance(quality, dict) else None
        if not isinstance(quality, dict) or not isinstance(gate, dict):
            return False
        if (
            review.get("schema") != AUTO_REVIEW_SCHEMA
            or review.get("human_review") != "NOT_REQUIRED"
            or review.get("decision_type") != "AUTOMATIC_EXPORT_POLICY"
            or review.get("policy_id") != AUTOMATIC_POLICY_ID
            or review.get("handoff_status") != "EXPORT_PENDING"
            or review.get("handoff_id") != entry.get("handoff_id")
            or review.get("source_handoff_id") != entry.get("handoff_id")
            or review.get("source_sha256") != entry.get("source_sha256")
            or review.get("source_entry_sha256") != entry.get("source_entry_sha256")
            or review.get("result_sha256") != job.get("result_sha256")
            or review.get("person_rgba_sha256") != job.get("result_sha256")
            or review.get("video_fusion_job_id") != job.get("id")
            or quality.get("schema") != "videofusion.alpha-quality-gate.v1"
            or quality.get("status") != "passed" or quality.get("passed") is not True
            or type(quality.get("frames")) is not int or quality["frames"] <= 0
            or type(quality.get("transparent_frames")) is not int or not 0 <= quality["transparent_frames"] <= quality["frames"]
            or type(quality.get("opaque_frames")) is not int or not 0 <= quality["opaque_frames"] <= quality["frames"]
            or isinstance(coverage, bool) or not isinstance(coverage, (int, float)) or not math.isfinite(coverage) or not 0 < coverage <= 1
            or quality.get("source_sha256") != entry.get("source_sha256")
            or quality.get("result_sha256") != job.get("result_sha256")
            or quality.get("person_rgba_sha256") != job.get("result_sha256")
            or gate.get("passed") is not True
        ):
            return False
        return all(quality.get(key) == gate.get(key) for key in (
            "frames", "transparent_frames", "opaque_frames", "mean_foreground_coverage",
        ))

    @staticmethod
    def _track_integrity(directory: Path, packet: dict) -> bool:
        for key in ("source", "person_rgba", "person_rgb", "person_alpha"):
            filename = packet.get(key + "_video")
            if not isinstance(filename, str) or Path(filename).name != filename:
                return False
            track = directory / filename
            if track.is_symlink() or not track.is_file() or sha256(track) != packet.get(key + "_sha256"):
                return False
        return True

    def _existing_packet(self, destination: Path, *, entry: dict, job: dict, review: dict, identity: str) -> dict:
        receipt = destination / "videofusion_approval.json"
        try:
            if destination.is_symlink() or not receipt.is_file() or receipt.is_symlink():
                raise ValueError
            packet = json.loads(receipt.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise ValueError("HANDOFF_DESTINATION_CONFLICT") from exc
        nested = packet.get("video_fusion_review") if isinstance(packet, dict) else None
        alpha = nested.get("alpha_quality") if isinstance(nested, dict) else None
        required = {
            "schema": AUTO_HANDOFF_SCHEMA,
            "status": "READY",
            "handoff_id": entry["handoff_id"],
            "source_handoff_id": entry["handoff_id"],
            "approval_version_id": identity,
            "source_sha256": entry["source_sha256"],
            "person_rgba_sha256": job["result_sha256"],
            "video_fusion_job_id": job["id"],
            "decision_type": "AUTOMATIC_EXPORT_POLICY",
            "policy_id": AUTOMATIC_POLICY_ID,
            "human_review": "NOT_REQUIRED",
            "source_entry_sha256": entry["source_entry_sha256"],
        }
        expected_nested = {
            **review,
            "status": "READY",
            "handoff_status": "EXPORTED",
            "approval_version_id": identity,
        }
        if (
            not isinstance(packet, dict)
            or any(packet.get(key) != value for key, value in required.items())
            or any(packet.get(key) != value for key, value in self._entry_metadata(entry).items())
            or not isinstance(nested, dict)
            or any(nested.get(key) != value for key, value in expected_nested.items() if key != "alpha_quality")
            or not isinstance(alpha, dict)
            or any(alpha.get(key) != review["alpha_quality"].get(key) for key in review["alpha_quality"])
            or nested.get("alpha_quality") != packet.get("alpha_quality")
            or alpha.get("person_rgb_sha256") != packet.get("person_rgb_sha256")
            or alpha.get("person_alpha_sha256") != packet.get("person_alpha_sha256")
            or not self._track_integrity(destination, packet)
        ):
            raise ValueError("HANDOFF_DESTINATION_CONFLICT")
        return packet | {"packet_path": str(receipt)}

    def export_approved(self, *, entry: dict, job: dict, review: dict, ffmpeg="ffmpeg") -> dict:
        """Write one immutable automatic packet after all bindings revalidate."""
        if not isinstance(entry, dict) or not isinstance(job, dict) or not isinstance(review, dict):
            raise ValueError("AUTOMATIC_HANDOFF_BINDING_MISMATCH")
        if job.get("status") != "done" or not self._automatic_review_valid(review, job, entry):
            raise ValueError("AUTOMATIC_ALPHA_QUALITY_EVIDENCE_REQUIRED")
        operator = entry.get("screening", {}).get("decision") == "operator_adopted"
        if operator and self.entry_for(entry.get("handoff_id")) != entry:
            raise ValueError("OPERATOR_SOURCE_RECEIPT_CHANGED")
        source = self._verified_source(entry, self.trusted_downloads_root, operator=operator)
        result = Path(str(job.get("result_path") or "")).expanduser()
        if result.is_symlink() or not result.is_file():
            raise ValueError("CUTOUT_RESULT_MISSING")
        result = result.resolve(strict=True)
        if result.suffix.lower() != ".mov":
            raise ValueError("CUTOUT_RESULT_FORMAT_UNSUPPORTED")
        if sha256(result) != job.get("result_sha256"):
            raise ValueError("CUTOUT_RESULT_HASH_MISMATCH")
        if not _has_alpha_channel(result, ffmpeg):
            raise ValueError("CUTOUT_RESULT_HAS_NO_ALPHA")
        source_hash = entry.get("source_sha256")
        if job.get("media_sha256") != source_hash:
            raise ValueError("CUTOUT_SOURCE_IDENTITY_MISMATCH")
        identity = approval_version_id(
            source_handoff_id=entry["handoff_id"], source_sha256=source_hash,
            video_fusion_job_id=job["id"], person_rgba_sha256=job["result_sha256"],
        )
        self.export_root.mkdir(parents=True, exist_ok=True)
        destination = self.export_root / identity
        if destination.exists() or destination.is_symlink():
            return self._existing_packet(destination, entry=entry, job=job, review=review, identity=identity)
        temporary = Path(tempfile.mkdtemp(prefix=f".{identity}.", suffix=".part", dir=self.export_root))
        try:
            original_name = "source" + source.suffix.lower()
            rgba_name = "person-rgba.mov"
            rgb_name = "person-rgb.mkv"
            alpha_name = "person-alpha.mkv"
            _link_or_copy(source, temporary / original_name)
            _link_or_copy(result, temporary / rgba_name)
            if sha256(temporary / original_name) != source_hash or sha256(temporary / rgba_name) != job["result_sha256"]:
                raise ValueError("HANDOFF_INPUT_CHANGED")
            time_base = _video_time_base(temporary / rgba_name, ffmpeg)
            common = [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-n", "-threads", "0",
                      *_alpha_decoder_args(temporary / rgba_name), "-i", str(temporary / rgba_name)]
            subprocess.run(
                [*common, "-i", str(temporary / original_name), "-map", "0:v:0", "-map", "1:a:0?",
                 "-vf", "format=gbrp16le", "-c:a", "pcm_s16le", "-fps_mode:v", "passthrough",
                 "-enc_time_base:v", time_base, "-c:v", "ffv1", "-level", "3", "-slices", "16", "-threads", "0",
                 str(temporary / rgb_name)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            subprocess.run(
                [*common, "-map", "0:v:0", "-vf", "format=rgba,alphaextract,format=gray16le", "-an",
                 "-fps_mode:v", "passthrough", "-enc_time_base:v", time_base, "-c:v", "ffv1", "-level", "3",
                 "-slices", "16", "-threads", "0", str(temporary / alpha_name)],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            if not (temporary / rgb_name).is_file() or not (temporary / alpha_name).is_file():
                raise ValueError("CUTOUT_RGB_ALPHA_EXPORT_FAILED")
            alpha_quality = {
                **review["alpha_quality"],
                "person_rgb_sha256": sha256(temporary / rgb_name),
                "person_alpha_sha256": sha256(temporary / alpha_name),
            }
            packet_review = {
                **review,
                "status": "READY",
                "handoff_status": "EXPORTED",
                "approval_version_id": identity,
                "alpha_quality": alpha_quality,
            }
            packet = {
                "schema": AUTO_HANDOFF_SCHEMA,
                "status": "READY",
                "handoff_id": entry["handoff_id"],
                "source_handoff_id": entry["handoff_id"],
                "approval_version_id": identity,
                "source_video": original_name,
                "source_sha256": sha256(temporary / original_name),
                "person_rgba_video": rgba_name,
                "person_rgba_sha256": sha256(temporary / rgba_name),
                "person_rgba_format": "prores-4444-alpha",
                "person_rgba_mime_type": "video/quicktime",
                "person_rgb_video": rgb_name,
                "person_rgb_sha256": sha256(temporary / rgb_name),
                "person_alpha_video": alpha_name,
                "person_alpha_sha256": sha256(temporary / alpha_name),
                "video_fusion_job_id": job["id"],
                "video_fusion_review": packet_review,
                "decision_type": "AUTOMATIC_EXPORT_POLICY",
                "policy_id": AUTOMATIC_POLICY_ID,
                "human_review": "NOT_REQUIRED",
                "source_entry_sha256": entry["source_entry_sha256"],
                "alpha_quality": alpha_quality,
                **self._entry_metadata(entry),
            }
            receipt = temporary / "videofusion_approval.json"
            receipt.write_text(json.dumps(packet, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(destination)
            return packet | {"packet_path": str(destination / receipt.name)}
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
