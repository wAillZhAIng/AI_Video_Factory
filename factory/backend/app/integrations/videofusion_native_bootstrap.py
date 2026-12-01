"""Connect Factory-reviewed originals to the installed VideoFusion workbench."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace


FACTORY_SCHEMA = "factory.videofusion-reviewed-sources.v1"
SOURCE_TYPE = "factory_watermark_review"
WATERMARK_ATTESTATION = "human_full_video_watermark_free"
OPERATOR_SOURCE_TYPE = "factory_operator_adoption"
OPERATOR_WATERMARK_ATTESTATION = "not_independently_verified"
OPERATOR_SCREENING = {"decision": "operator_adopted", "decision_reason": "asset_workflow_manual_start"}
FACTORY_SOURCE_TYPES = (SOURCE_TYPE, OPERATOR_SOURCE_TYPE)
MANIFEST_NAME = "videofusion-reviewed-sources.json"
MAX_MANIFEST_SIZE = 8 * 1024 * 1024
MAX_SOURCE_SIZE = 2 * 1024 * 1024 * 1024
MAX_REFERENCE_SIZE = 20 * 1024 * 1024


def _sha256(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _checked_file(value, root, max_size):
    if not isinstance(value, str):
        raise ValueError("FACTORY_MEDIA_PATH_INVALID")
    path = Path(value)
    if not path.is_absolute() or path.is_symlink() or ".." in path.parts:
        raise ValueError("FACTORY_MEDIA_PATH_INVALID")
    path = path.resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file() or not 0 < path.stat().st_size <= max_size:
        raise ValueError("FACTORY_MEDIA_PATH_INVALID")
    return path


def _matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _valid_entry(row, root):
    authorization = row.get("authorization", {})
    screening = row.get("screening", {})
    if (not isinstance(authorization, dict) or not isinstance(screening, dict)
            or not _matches(authorization.get("task_id"), r"tsk-[A-Za-z0-9-]+")
            or not _matches(authorization.get("source_asset_id"), r"ast-[A-Za-z0-9-]+")
            or not _matches(row.get("context_id"), r"[a-f0-9]{16,64}")
            or not _matches(row.get("video_id"), r"[0-9]{1,30}")
            or not _matches(row.get("source_sha256"), r"[a-f0-9]{64}")):
        raise ValueError("FACTORY_SOURCE_ADMISSION_INVALID")
    source_type = authorization.get("source_type")
    watermark = (source_type == SOURCE_TYPE and authorization.get("watermark_attestation") == WATERMARK_ATTESTATION
                 and screening.get("decision") == "manual_review"
                 and _matches(authorization.get("authorization_reference"), r"review-[A-Za-z0-9-]+")
                 and _matches(authorization.get("review_fingerprint"), r"[a-f0-9]{64}"))
    operator = (source_type == OPERATOR_SOURCE_TYPE
                and authorization.get("watermark_attestation") == OPERATOR_WATERMARK_ATTESTATION
                and screening == OPERATOR_SCREENING
                and _matches(authorization.get("authorization_reference"), r"adoption-[A-Za-z0-9-]+")
                and _matches(authorization.get("adoption_fingerprint"), r"[a-f0-9]{64}"))
    if not (watermark or operator):
        raise ValueError("FACTORY_SOURCE_ADMISSION_INVALID")

    identity = "|".join(row[key] for key in ("context_id", "video_id", "source_sha256"))
    if hashlib.sha256(identity.encode()).hexdigest() != row.get("handoff_id"):
        raise ValueError("FACTORY_HANDOFF_IDENTITY_INVALID")
    source = _checked_file(row.get("source_video"), root, MAX_SOURCE_SIZE)
    relative = source.relative_to(root).parts
    if (not 6 <= len(relative) <= 8 or relative[0] != "projects"
            or relative[2:5] != ("tasks", authorization["task_id"], "source")
            or watermark and (len(relative) != 7 or relative[5] != row["source_sha256"])
            or _sha256(source) != row["source_sha256"]):
        raise ValueError("FACTORY_SOURCE_BINDING_INVALID")
    refs = row.get("reference_images")
    if not isinstance(refs, list) or not 1 <= len(refs) <= 6:
        raise ValueError("FACTORY_REFERENCES_INVALID")
    references = []
    for ref in refs:
        if not isinstance(ref, dict) or not _matches(ref.get("sha256"), r"[a-f0-9]{64}"):
            raise ValueError("FACTORY_REFERENCES_INVALID")
        path = _checked_file(ref.get("path"), root, MAX_REFERENCE_SIZE)
        if _sha256(path) != ref["sha256"]:
            raise ValueError("FACTORY_REFERENCES_INVALID")
        references.append({"path": str(path), "sha256": ref["sha256"]})
    if operator:
        adoption = {key: row[key] for key in ("screening", "context_id", "video_id", "handoff_id", "source_sha256")}
        adoption["reference_images"] = references
        adoption["authorization"] = {key: value for key, value in authorization.items() if key != "adoption_fingerprint"}
        encoded = json.dumps(adoption, ensure_ascii=False, sort_keys=True).encode()
        if hashlib.sha256(encoded).hexdigest() != authorization["adoption_fingerprint"]:
            raise ValueError("FACTORY_OPERATOR_ADOPTION_FINGERPRINT_CHANGED")

    entry_digest = hashlib.sha256(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    fields = ("handoff_id", "country", "keyword", "context_id", "source_document", "source_row", "video_id", "video_url",
              "author", "screening", "authorization", "source_sha256")
    return ({key: row.get(key) for key in fields}
            | {"source_video": str(source), "source_entry_sha256": entry_digest, "reference_images": references})



def _reviewed_entries(path, root):
    if path.is_symlink():
        raise ValueError("FACTORY_WATERMARK_MANIFEST_SYMLINK")
    try:
        with path.open("rb") as handle:
            payload = handle.read(MAX_MANIFEST_SIZE + 1)
    except FileNotFoundError:
        return []
    if len(payload) > MAX_MANIFEST_SIZE:
        raise ValueError("FACTORY_WATERMARK_MANIFEST_TOO_LARGE")
    data = json.loads(payload)
    if not isinstance(data, dict) or data.get("schema") != FACTORY_SCHEMA or not isinstance(data.get("entries"), list):
        raise ValueError("FACTORY_WATERMARK_MANIFEST_INVALID")
    entries = {}
    for row in data["entries"]:
        if not isinstance(row, dict):
            continue
        try:
            entry = _valid_entry(row, root)
        except (ValueError, OSError):
            continue
        if entry["handoff_id"] in entries:
            raise ValueError("FACTORY_WATERMARK_HANDOFF_NOT_UNIQUE")
        entries[entry["handoff_id"]] = entry
    return list(entries.values())


class _ManifestWatch:
    """Expose both manifests to the native server's inbox change check."""

    def __init__(self, collector, reviewed):
        self.collector = collector
        self.reviewed = reviewed

    @staticmethod
    def _signature(path):
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    def stat(self):
        stamps = (self._signature(self.collector), self._signature(self.reviewed))
        return SimpleNamespace(st_mtime_ns=stamps, st_size=sum(stamp[2] for stamp in stamps if stamp is not None))

    def read_text(self, **kwargs):
        return self.collector.read_text(**kwargs)

    def is_symlink(self):
        return self.collector.is_symlink() or self.reviewed.is_symlink()


def reviewed_handoff_store(native_store, storage_root):
    root = Path(storage_root).resolve(strict=True)
    manifest = root / MANIFEST_NAME

    class ReviewedHandoffStore(native_store):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.inbox_path = _ManifestWatch(self.inbox_path, manifest)

        def entries(self):
            reviewed = _reviewed_entries(manifest, root)
            entries = {row["handoff_id"]: row for row in reviewed}
            entries.update({row["handoff_id"]: row for row in super().entries()})
            # Preserve the provenance of an explicit click if the same source
            # is also present in the automatic collector inbox.
            entries.update({row["handoff_id"]: row for row in reviewed
                            if row["authorization"]["source_type"] == OPERATOR_SOURCE_TYPE})
            return list(entries.values())

        def _verified_source(self, row, downloads, *, operator=False):
            source_type = row.get("authorization", {}).get("source_type")
            if source_type not in FACTORY_SOURCE_TYPES:
                return super()._verified_source(row, downloads, operator=operator)
            reviewed = _reviewed_entries(manifest, root)
            matched = (row in reviewed) if "source_entry_sha256" in row else any(
                {k: v for k, v in item.items() if k != "source_entry_sha256"} == row for item in reviewed
            )
            if not matched:
                raise ValueError("FACTORY_WATERMARK_HANDOFF_CHANGED" if source_type == SOURCE_TYPE
                                 else "FACTORY_OPERATOR_HANDOFF_CHANGED")
            return Path(row["source_video"])

    return ReviewedHandoffStore


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--videofusion-root", required=True, type=Path)
    parser.add_argument("--factory-storage-root", required=True, type=Path)
    args, native_args = parser.parse_known_args()
    server = args.videofusion_root.resolve(strict=True) / "server"
    sys.path.insert(0, str(server))
    native = importlib.import_module("main")
    if Path(native.__file__).resolve() != server / "main.py":
        raise RuntimeError("VideoFusion server origin does not match the configured application")
    native.HandoffStore = reviewed_handoff_store(native.HandoffStore, args.factory_storage_root)
    sys.argv = [str(server / "main.py"), *native_args]
    native.main()


if __name__ == "__main__":
    main()
