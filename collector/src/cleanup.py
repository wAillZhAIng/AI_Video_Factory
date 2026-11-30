from __future__ import annotations

import time
from collections.abc import Iterable, MutableMapping
from pathlib import Path
from typing import Any


def _enabled(value: Any) -> bool:
    return str(value).casefold() in {"true", "yes", "on", "1"}


def _config_path(config: dict[str, Any], key: str) -> Path | None:
    value = config.get(key)
    if not value:
        return None
    path = Path(str(value))
    if not path.is_absolute():
        return None
    return path.resolve()


def _path_in_root(value: str | Path, root: Path) -> Path | None:
    path = Path(str(value))
    if not path.is_absolute():
        return None
    try:
        path = path.parent.resolve() / path.name
    except OSError:
        return None
    try:
        path.relative_to(root)
    except ValueError:
        return None
    if path.is_symlink():
        return path
    try:
        path.resolve().relative_to(root)
    except ValueError:
        return None
    return path


def _is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _protected_paths(paths: Iterable[str | Path]) -> set[Path]:
    protected: set[Path] = set()
    for value in paths:
        if not value:
            continue
        path = Path(str(value))
        if path.is_absolute():
            protected.add(path.resolve())
    return protected


def _row_paths(row: MutableMapping[str, Any], key: str) -> list[str]:
    value = row.get(key, "")
    return [item for item in str(value).split("|") if item]


def _retained_artifacts(rows: Iterable[MutableMapping[str, Any]]) -> set[Path]:
    retained: set[Path] = set()
    for row in rows:
        if str(row.get("decision", "")).casefold() not in {"accepted", "manual_review"}:
            continue
        for value in _row_paths(row, "download_path"):
            path = Path(value)
            if not path.is_absolute():
                continue
            path = path.resolve()
            retained.update({path, path.with_suffix(".json"), path.with_suffix(".analysis.json")})
        for key in ("contact_sheet", "preview_frames"):
            for value in _row_paths(row, key):
                path = Path(value)
                if path.is_absolute():
                    retained.add(path.resolve())
    return retained


def _is_protected(path: Path, protected: set[Path], references_dir: Path) -> bool:
    if _is_under(path, references_dir):
        return True
    return path.resolve() in protected


def _unlink(path: Path, logger: Any) -> bool:
    if not path.is_file() and not path.is_symlink():
        return False
    try:
        path.unlink()
    except OSError as exc:
        if logger is not None:
            logger.warning("cleanup could not remove %s: %s", path, exc)
        return False
    if logger is not None:
        logger.info("cleanup removed %s", path)
    return True


def _cleanup_download(row: MutableMapping[str, Any], downloads_dir: Path, protected: set[Path], references_dir: Path, logger: Any) -> bool:
    # A country archive is the durable handoff to video_auto.  It is a hard
    # link to the VidBee/page-download master, so rejected screening decisions
    # must not erase the archive or its CSV/manifest identity.
    if str(row.get("archive_status", "")).casefold() in {"classified", "unclassified"}:
        return False
    value = str(row.get("download_path", "")).strip()
    path = _path_in_root(value, downloads_dir) if value else None
    if path is None or _is_protected(path, protected, references_dir):
        return False

    for candidate in (path, path.with_suffix(".json"), path.with_suffix(".analysis.json")):
        safe_candidate = _path_in_root(candidate, downloads_dir)
        if safe_candidate is not None and not _is_protected(safe_candidate, protected, references_dir):
            _unlink(safe_candidate, logger)
    row["download_path"] = ""
    return True


def _cleanup_contact_sheet(row: MutableMapping[str, Any], samples_dir: Path, protected: set[Path], references_dir: Path, logger: Any) -> bool:
    value = str(row.get("contact_sheet", "")).strip()
    path = _path_in_root(value, samples_dir) if value else None
    if path is None or _is_protected(path, protected, references_dir):
        return False

    _unlink(path, logger)
    if path.resolve() not in protected:
        for frame in path.parent.glob("frame-*.jpg"):
            safe_frame = _path_in_root(frame, samples_dir)
            if safe_frame is not None and not _is_protected(safe_frame, protected, references_dir):
                _unlink(safe_frame, logger)
    row["contact_sheet"] = ""
    return True


def _cleanup_previews(row: MutableMapping[str, Any], previews_dir: Path, protected: set[Path], references_dir: Path, logger: Any) -> bool:
    values = _row_paths(row, "preview_frames")
    if not values:
        return False

    remaining: list[str] = []
    changed = False
    for value in values:
        path = _path_in_root(value, previews_dir)
        if path is None or _is_protected(path, protected, references_dir):
            remaining.append(value)
            continue
        changed = _unlink(path, logger) or changed
        changed = True
    updated = "|".join(remaining)
    if str(row.get("preview_frames", "")) != updated:
        row["preview_frames"] = updated
        changed = True
    return changed


def _cleanup_partials(root: Path, protected: set[Path], references_dir: Path, logger: Any) -> bool:
    if not root.is_dir():
        return False
    changed = False
    for pattern in ("*.part", "*.crdownload"):
        for candidate in root.rglob(pattern):
            path = _path_in_root(candidate, root)
            if path is not None and not _is_protected(path, protected, references_dir):
                changed = _unlink(path, logger) or changed
    return changed


def _cleanup_debug(data_dir: Path, protected: set[Path], references_dir: Path, retention_days: int, logger: Any) -> bool:
    if retention_days <= 0:
        return False
    debug_dir = data_dir / "debug"
    if not debug_dir.is_dir():
        return False
    cutoff = time.time() - retention_days * 24 * 60 * 60
    changed = False
    for candidate in debug_dir.rglob("*"):
        path = _path_in_root(candidate, debug_dir)
        if path is None or _is_protected(path, protected, references_dir):
            continue
        try:
            expired = path.is_file() and path.stat().st_mtime < cutoff
        except OSError as exc:
            if logger is not None:
                logger.warning("cleanup could not inspect %s: %s", path, exc)
            continue
        if expired:
            changed = _unlink(path, logger) or changed
    return changed


def cleanup_run_artifacts(
    rows: Iterable[MutableMapping[str, Any]],
    config: dict[str, Any],
    protected_reference_images: Iterable[str | Path],
    logger: Any,
) -> bool:
    """Delete only disposable terminal-run artifacts inside configured data roots."""
    if not _enabled(config.get("cleanup_enabled", False)):
        return False

    downloads_dir = _config_path(config, "downloads_dir")
    data_dir = _config_path(config, "data_dir")
    if downloads_dir is None or data_dir is None:
        if logger is not None:
            logger.warning("cleanup skipped because downloads_dir or data_dir is not an absolute path")
        return False

    row_list = list(rows)
    references_dir = data_dir / "product_references"
    protected = _protected_paths(protected_reference_images)
    protected.update(_retained_artifacts(row_list))
    # VidBee owns the original path; country archives are hard links to that file.
    protected.update(_protected_paths(row.get("original_source_video", "") for row in row_list))
    changed = False

    if _enabled(config.get("cleanup_rejected_artifacts", False)):
        for row in row_list:
            if str(row.get("decision", "")).casefold() != "rejected":
                continue
            changed = _cleanup_download(row, downloads_dir, protected, references_dir, logger) or changed
            changed = _cleanup_contact_sheet(row, data_dir / "samples", protected, references_dir, logger) or changed
            changed = _cleanup_previews(row, data_dir / "product_previews", protected, references_dir, logger) or changed

    if _enabled(config.get("cleanup_partial_files", False)):
        # VidBee is asynchronous and may still be writing even after this process exits.
        if str(config.get("download_strategy", "")).casefold() != "vidbee_handoff":
            changed = _cleanup_partials(downloads_dir, protected, references_dir, logger) or changed
        changed = _cleanup_partials(data_dir, protected, references_dir, logger) or changed

    if _enabled(config.get("cleanup_tencent_docs_export", False)):
        for value in (config.get("tencent_docs_cache_path"), data_dir / "产品链接.xlsx"):
            if not value:
                continue
            path = _path_in_root(value, data_dir)
            if path is not None and not _is_protected(path, protected, references_dir):
                changed = _unlink(path, logger) or changed

    try:
        retention_days = int(config.get("debug_retention_days", 0))
    except (TypeError, ValueError):
        retention_days = 0
    changed = _cleanup_debug(data_dir, protected, references_dir, retention_days, logger) or changed
    return changed
