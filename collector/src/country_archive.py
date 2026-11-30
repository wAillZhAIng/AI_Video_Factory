from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .excel_input import KeywordSpec


VIDEO_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
CONTEXT_FIELDS = ("country", "context_id", "source_row", "source_document")


def country_folder(country: str) -> str:
    if not country.strip():
        return "未分类"
    normalized = unicodedata.normalize("NFC", country.strip())
    safe = re.sub(r'[\x00-\x1f/\\:*?"<>|]', "_", normalized).strip(". ")[:80]
    if not safe:
        safe = "country"
    if safe != country or safe.casefold() != safe or safe == "未分类":
        safe += "--" + hashlib.sha256(country.encode("utf-8")).hexdigest()[:12]
    return safe


def bind_context(row: dict[str, Any], spec: KeywordSpec) -> None:
    row.update({field: getattr(spec, field) for field in CONTEXT_FIELDS})
    row["reference_images"] = "|".join(str(path) for path in spec.reference_images)
    row["reference_image_fingerprint"] = spec.reference_fingerprint
    row["product_image"] = str(spec.reference_images[0]) if spec.reference_images else ""
    row["checkpoint_key"] = f"{spec.context_id or spec.keyword.casefold()}:{row['video_id']}"


def _reference_hashes(value: str) -> set[str] | None:
    paths = [Path(item) for item in value.split("|") if item]
    try:
        return {hashlib.sha256(path.read_bytes()).hexdigest() for path in paths}
    except OSError:
        return None


def _reference_fingerprint(value: str) -> str | None:
    hashes = _reference_hashes(value)
    if hashes is None:
        return None
    if not hashes:
        return ""
    hashes = sorted(hashes)
    return hashlib.sha256("\n".join(hashes).encode("utf-8")).hexdigest()[:16]


def match_context(row: dict[str, Any], specs: Iterable[KeywordSpec]) -> tuple[KeywordSpec | None, str]:
    specs = list(specs)
    context_id = row.get("context_id")
    if context_id:
        matches = [spec for spec in specs if spec.context_id == context_id]
        if len(matches) == 1:
            if matches[0].image_error:
                return None, "reference_image_error"
            return matches[0], "context_id"
        # Reference edits change context_id; preserve a unique, already proven
        # document/country/keyword association, never infer a different market.
        matches = [spec for spec in specs if row.get("source_document") and row.get("country")
                   and spec.source_document == row["source_document"] and spec.country == row["country"]
                   and spec.keyword.casefold() == str(row.get("keyword", "")).strip().casefold()]
        if len(matches) == 1 and not matches[0].image_error:
            return matches[0], "updated_document_references"
        return None, "context_not_in_document"
    matches = [spec for spec in specs if spec.keyword.casefold() == str(row.get("keyword", "")).strip().casefold()]
    if not matches:
        return None, "keyword_not_in_document"
    if len(matches) != 1:
        old_hashes = _reference_hashes(str(row.get("reference_images", "")))
        exact = [spec for spec in matches if old_hashes and old_hashes == _reference_hashes("|".join(str(path) for path in spec.reference_images))]
        if len(exact) == 1:
            matches = exact
        else:
            return None, "ambiguous_keyword"
    spec = matches[0]
    if spec.image_error:
        return None, "reference_image_error"
    fingerprint = _reference_fingerprint(str(row.get("reference_images", "")))
    if fingerprint != spec.reference_fingerprint:
        old_hashes = _reference_hashes(str(row.get("reference_images", "")))
        current_hashes = _reference_hashes("|".join(str(path) for path in spec.reference_images))
        if old_hashes and current_hashes and old_hashes < current_hashes:
            return spec, "legacy_reference_subset"
        # The trusted saved keyword establishes the country when its current row
        # is unique; missing old images cannot establish current screening validity.
        return spec, "legacy_reference_unverified"
    return spec, "unique_keyword_and_reference"


def _atomic_json(path: Path, value: Any) -> None:
    temp = path.with_name(f".{path.name}.part")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def archive_download(row: dict[str, Any], downloads_dir: Path, logger: logging.Logger | None = None) -> None:
    value = row.get("original_source_video") or row.get("download_path")
    if not value:
        return
    source = Path(str(value)).resolve()
    root = downloads_dir.resolve()
    # Older runs could delete the VidBee master after creating the country
    # hard link.  The saved archive path is still a durable, proven source;
    # use it instead of downgrading the row to ``missing``.
    if not source.is_file() and row.get("download_path"):
        archived_source = Path(str(row["download_path"])).resolve()
        if archived_source.is_file() and archived_source.is_relative_to(root):
            source = archived_source
    try:
        source.relative_to(root)
    except ValueError:
        row.update(archive_status="unclassified", archive_reason="source_outside_downloads")
        return
    if not source.is_file():
        row.update(archive_status="missing", archive_reason="source_file_missing")
        return
    classified = bool(row.get("country") and row.get("context_id") and row.get("archive_status") != "unclassified")
    folder = root / (country_folder(str(row["country"])) if classified else "未分类")
    folder.mkdir(exist_ok=True)
    if folder.is_symlink() or folder.resolve().parent != root:
        raise ValueError(f"archive folder is not a direct local downloads directory: {folder}")
    identity = str(row.get("context_id") or hashlib.sha256(str(source).encode()).hexdigest()[:24])
    if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity) is None:
        identity = hashlib.sha256(identity.encode()).hexdigest()[:24]
    identifier = re.sub(r"[^A-Za-z0-9_-]", "_", str(row.get("video_id") or "unknown"))[:80]
    target = folder / f"{identifier}__{identity}{source.suffix.lower()}"
    if target.is_symlink():
        raise ValueError(f"archive target cannot be a symlink: {target}")
    if target.exists():
        if not os.path.samefile(source, target):
            row.update(archive_status="unclassified", archive_reason="archive_target_conflict")
            return
    else:
        os.link(source, target)
    row.update({"original_source_video": str(source), "download_path": str(target),
                "archive_status": "classified" if classified else "unclassified"})
    if classified:
        row["archive_reason"] = "document_context"
        # Remove only our earlier unclassified hard link, never the source/master.
        unclassified = root / "未分类"
        if unclassified.is_dir() and not unclassified.is_symlink():
            for alias in unclassified.glob(f"*{source.suffix.lower()}"):
                sidecar = alias.with_suffix(".archive.json")
                if alias != source and not alias.is_symlink() and sidecar.is_file() and os.path.samefile(alias, source):
                    try:
                        saved = json.loads(sidecar.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if saved.get("original_source_video") == str(source) and saved.get("archive_status") == "unclassified":
                        alias.unlink()
                        sidecar.unlink()
    elif not row.get("archive_reason"):
        row["archive_reason"] = "country_missing"
    if logger is not None:
        logger.info("archive country=%s keyword=%s video_id=%s status=%s reason=%s path=%s",
                    row.get("country") or "未分类", row.get("keyword", ""), row.get("video_id", ""),
                    row["archive_status"], row["archive_reason"], target)


def manifest_entry(row: dict[str, Any]) -> dict[str, Any]:
    images = [image for image in str(row.get("reference_images", "")).split("|") if image]
    keys = ("country", "context_id", "keyword", "video_id", "url", "source_document", "source_row",
            "original_source_video", "reference_image_fingerprint", "decision", "reason", "product_match",
            "ai_origin", "cutout_suitability", "download_watermark_attestation", "download_width",
            "download_height", "download_source_type", "archive_status", "archive_reason", "contact_sheet", "screening_reference_fingerprint")
    return {key: row.get(key, "") for key in keys} | {
        "product_image": images[0] if images else "", "reference_images": images,
        "source_video": str(row.get("download_path", "")),
        "requires_rescreening": str(row.get("requires_rescreening", "")).casefold() in {"true", "1", "yes"},
    }


def write_archive_manifest(rows: Iterable[dict[str, Any]], orphans: Iterable[dict[str, Any]], downloads_dir: Path, output_dir: Path) -> None:
    entries = []
    for row in [*rows, *orphans]:
        if not row.get("download_path"):
            continue
        entry = manifest_entry(row)
        if not Path(entry["source_video"]).is_file():
            entry.update(archive_status="missing", archive_reason="source_file_missing")
        elif entry["archive_status"] in {"classified", "unclassified"} and row.get("original_source_video") and Path(entry["source_video"]).resolve().is_relative_to(downloads_dir.resolve()):
            _atomic_json(Path(entry["source_video"]).with_suffix(".archive.json"), entry)
        entries.append(entry)
    entries.sort(key=lambda row: (row["country"], row["keyword"], row["video_id"], row["source_video"]))
    _atomic_json(output_dir / "archive_manifest.json", {"schema_version": 1, "downloads_dir": str(downloads_dir), "entries": entries})


def write_videofusion_inbox_manifest(rows: Iterable[dict[str, Any]], downloads_dir: Path, output_dir: Path) -> int:
    """Publish only accepted, authorized source videos for VideoFusion cutout selection."""
    allowed_source_types = {"creator_original", "creator_authorized_url", "tiktok_data_portability"}
    allowed_watermark_attestations = {"creator_original_clean", "owner_export_clean"}
    entries = []
    for row in rows:
        if row.get("decision") != "accepted" or row.get("archive_status") not in {"classified", "unclassified"}:
            continue
        source = Path(str(row.get("download_path") or "")).expanduser()
        if not source.is_file() or source.is_symlink():
            continue
        try:
            source = source.resolve(strict=True)
            if not source.is_relative_to(downloads_dir.resolve()):
                continue
        except (OSError, ValueError):
            continue
        source_type = str(row.get("download_source_type") or "").strip()
        authorization_reference = str(row.get("download_authorization_reference") or "").strip()
        watermark_attestation = str(row.get("download_watermark_attestation") or "").strip()
        if (source_type not in allowed_source_types or not authorization_reference
                or watermark_attestation not in allowed_watermark_attestations):
            continue
        references = [Path(value).expanduser() for value in str(row.get("reference_images") or "").split("|") if value]
        if not references or any(not path.is_file() or path.is_symlink() for path in references):
            continue
        reference_rows = []
        project_root = downloads_dir.resolve().parent
        for reference in references:
            try:
                resolved = reference.resolve(strict=True)
                if not resolved.is_relative_to(project_root):
                    raise ValueError("reference_outside_download_root")
                reference_rows.append({"path": str(resolved), "sha256": _file_sha256(resolved)})
            except (OSError, ValueError):
                reference_rows = []
                break
        if not reference_rows:
            continue
        source_sha256 = _file_sha256(source)
        if row.get("download_source_sha256") and row["download_source_sha256"] != source_sha256:
            continue
        identity = hashlib.sha256("|".join((str(row.get("context_id") or ""),
            str(row.get("video_id") or ""), source_sha256)).encode("utf-8")).hexdigest()
        entries.append({
            "handoff_id": identity,
            "country": str(row.get("country") or "未分类"),
            "keyword": str(row.get("keyword") or ""),
            "context_id": str(row.get("context_id") or ""),
            "source_document": str(row.get("source_document") or ""),
            "source_row": int(row.get("source_row") or 0),
            "video_id": str(row.get("video_id") or ""),
            "video_url": str(row.get("url") or ""),
            "author": str(row.get("author") or ""),
            "source_video": str(source),
            "source_sha256": source_sha256,
            "reference_images": reference_rows,
            "authorization": {"source_type": source_type,
                "authorization_reference": authorization_reference,
                "watermark_attestation": watermark_attestation},
            "screening": {"decision": "accepted", "product_match": row.get("product_match"),
                "ai_origin": row.get("ai_origin"), "cutout_suitability": row.get("cutout_suitability")},
        })
    entries.sort(key=lambda item: (item["country"], item["keyword"], item["video_id"], item["handoff_id"]))
    _atomic_json(output_dir / "videofusion_inbox.json", {
        "schema": "tiktok-auto.videofusion-inbox.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "downloads_dir": str(downloads_dir.resolve()),
        "entries": entries,
    })
    return len(entries)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def reconcile_archives(rows: list[dict[str, Any]], specs: list[KeywordSpec], downloads_dir: Path, logger: logging.Logger | None = None) -> list[dict[str, Any]]:
    for row in rows:
        spec, reason = match_context(row, specs)
        if spec is not None:
            screened_reference = row.get("screening_reference_fingerprint", row.get("reference_image_fingerprint", ""))
            if (reason in {"legacy_reference_subset", "legacy_reference_unverified", "updated_document_references"}
                    or row.get("reference_image_fingerprint", "") != spec.reference_fingerprint
                    or screened_reference != spec.reference_fingerprint):
                row["screening_reference_fingerprint"] = (
                    row.get("screening_reference_fingerprint")
                    or _reference_fingerprint(str(row.get("reference_images", "")))
                    or row.get("reference_image_fingerprint", "")
                )
                row["screening_config_fingerprint"] = ""
                row["requires_rescreening"] = True
            bind_context(row, spec)
            row.update(archive_status="classified" if spec.country else "unclassified", archive_reason="document_context" if spec.country else "country_missing")
        else:
            row.update(archive_status="unclassified", archive_reason=reason)
        try:
            archive_download(row, downloads_dir, logger)
        except (OSError, ValueError) as exc:
            row.update(archive_status="error", archive_reason=str(exc))
            if logger is not None:
                logger.warning("archive failed video_id=%s: %s", row.get("video_id"), exc)
    known_files = set()
    for row in rows:
        for key in ("download_path", "original_source_video"):
            path = Path(str(row.get(key) or ""))
            if path.is_file():
                stat = path.stat()
                known_files.add((stat.st_dev, stat.st_ino))
    orphans = []
    for source in sorted(downloads_dir.rglob("*")):
        if source.suffix.lower() not in VIDEO_SUFFIXES or not source.is_file() or source.is_symlink():
            continue
        stat = source.stat()
        if (stat.st_dev, stat.st_ino) in known_files:
            continue
        known_files.add((stat.st_dev, stat.st_ino))
        row: dict[str, Any] = {"download_path": str(source), "decision": "manual_review", "reason": "legacy_video_requires_screening"}
        metadata = source.with_suffix(".json")
        if metadata.is_file():
            try:
                saved = json.loads(metadata.read_text(encoding="utf-8"))
                row.update({key: saved.get(key, "") for key in ("keyword", "video_id", "url", "reference_images")})
            except (OSError, ValueError, AttributeError):
                pass
        spec, reason = match_context(row, specs)
        if spec is not None:
            bind_context(row, spec)
        else:
            row.update(archive_status="unclassified", archive_reason=reason)
        try:
            archive_download(row, downloads_dir, logger)
        except (OSError, ValueError) as exc:
            row.update(archive_status="error", archive_reason=str(exc))
            if logger is not None:
                logger.warning("archive orphan failed source=%s: %s", source, exc)
        orphans.append(row)
    return orphans
