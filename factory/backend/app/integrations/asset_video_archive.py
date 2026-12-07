"""Archive the registered production videos shown in the asset library."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.integrations.asset_registry import file_hash
from app.integrations.completed_videos import _owned_directory
from app.integrations.file_lock import lock_file


FOLDERS = {"compose": "合成视频", "final": "最终视频"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}
LOG = logging.getLogger(__name__)


class AssetVideoArchive:
    def __init__(self, repository, registry, root, timezone_name):
        self.repository = repository
        self.registry = registry
        self.root = Path(root).expanduser().absolute()
        self.timezone = ZoneInfo(timezone_name)
        destination_key = hashlib.sha256(str(self.root).encode()).hexdigest()[:20]
        self.receipts = Path(registry.settings.storage_root).resolve() / "asset_video_archive" / destination_key
        self._verified = {}
        self._reported = set()

    def reconcile(self):
        """Reserve names in generation order and publish each hash-verified file."""
        days = defaultdict(list)
        assets = self.repository.read_assets(scope="production", asset_types=tuple(FOLDERS))
        for asset in assets:
            if (asset["registry_status"] != "registered"
                    or asset["status"].casefold() in {"mock", "failed", "cancelled", "rejected", "media_deleted"}):
                continue
            try:
                created = datetime.fromisoformat(asset["created_at"])
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                created = created.astimezone(timezone.utc)
                suffix = Path(asset.get("external_path") or asset["storage_path"]).suffix.lower()
                digest, size = asset["sha256"], asset["size"]
                if (suffix not in VIDEO_EXTENSIONS or not re.fullmatch(r"[a-f0-9]{64}", digest)
                        or not isinstance(size, int) or size <= 0):
                    raise ValueError("invalid video registration")
            except (KeyError, ValueError, TypeError) as exc:
                self._warn(asset["id"], exc)
                continue
            day = created.astimezone(self.timezone).date()
            days[asset["type"], day].append((created, asset["id"], suffix, digest, size))

        _owned_directory(self.root)
        for name in FOLDERS.values():
            _owned_directory(self.root / name)
        _owned_directory(self.receipts)
        counts = dict.fromkeys(FOLDERS, 0)
        lease = self.receipts / "archive.lock"
        if lease.is_symlink():
            raise ValueError("invalid archive lock")
        with lease.open("a+b") as handle:
            lock_file(handle)
            for (kind, day), entries in sorted(days.items()):
                token = f"{kind}/{day}"
                try:
                    counts[kind] += self._archive_day(kind, day, sorted(entries))
                except (OSError, ValueError, TypeError, KeyError) as exc:
                    self._warn(token, exc)
                else:
                    self._reported.discard(token)
        return counts

    def _archive_day(self, kind, day, entries):
        folder = _owned_directory(self.root / FOLDERS[kind] / day.strftime("%Y-%m-%d"))
        index = self.receipts / f"{kind}-{day}.json"
        if index.is_symlink():
            raise ValueError("invalid archive receipt")
        names = json.loads(index.read_text(encoding="utf-8")) if index.exists() else {}
        if not isinstance(names, dict):
            raise ValueError("invalid archive receipt")
        used = set()
        for receipt in names.values():
            name = receipt["filename"]
            if (not re.fullmatch(r"[0-9]{4,}\.[a-z0-9]+", name) or Path(name).suffix not in VIDEO_EXTENSIONS
                    or int(Path(name).stem) in used):
                raise ValueError("invalid archive filename receipt")
            used.add(int(Path(name).stem))
        used.update(int(path.stem) for path in folder.iterdir()
                    if path.stem.isascii() and path.stem.isdecimal())
        sequence = max(used, default=0)
        planned = {}
        dirty = False
        for created, asset_id, suffix, digest, size in entries:
            old = names.get(asset_id)
            if old is None:
                sequence += 1
            identity = {"filename": old["filename"] if old else f"{sequence:04d}{suffix}",
                        "created_at": created.isoformat(), "sha256": digest, "size": size}
            if old is None:
                names[asset_id] = dict(identity)
                dirty = True
            elif any(old.get(key) != identity[key] for key in identity):
                self._warn(asset_id, ValueError("asset identity changed after archive numbering"))
                continue
            planned[asset_id] = names[asset_id]
        if dirty:
            # Save the numbers before copying so retries and restarts fill the
            # original slots, even if a file was unavailable during this pass.
            self._write_index(index, names)

        archived = 0
        published_dirty = False
        for asset_id, receipt in planned.items():
            try:
                status = self._archive_file(asset_id, folder / receipt["filename"], receipt)
            except (OSError, ValueError, HTTPException) as exc:
                self._warn(asset_id, exc)
            else:
                self._reported.discard(asset_id)
                if status == "published":
                    if not receipt.get("published_at"):
                        receipt["published_at"] = datetime.now(timezone.utc).isoformat()
                        published_dirty = True
                    archived += 1
        if published_dirty:
            self._write_index(index, names)
        return archived

    def _write_index(self, index, names):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.receipts, delete=False) as writer:
            temporary = Path(writer.name)
            try:
                json.dump(names, writer, ensure_ascii=False, indent=2)
                writer.flush()
                os.fsync(writer.fileno())
                temporary.replace(index)
            finally:
                temporary.unlink(missing_ok=True)

    def _archive_file(self, asset_id, target, receipt):
        digest, size = receipt["sha256"], receipt["size"]
        if not target.exists() and not target.is_symlink():
            if receipt.get("published_at"):
                # One-time export semantics: once an archived file was already
                # published and verified, cutting/moving/deleting it from the
                # user's video folder must not resurrect a duplicate copy.
                self._verified.pop(target, None)
                return "removed_after_publish"
            source, _ = self.registry.content(asset_id)
            with tempfile.TemporaryDirectory(prefix=".archive-", dir=target.parent) as directory:
                partial = Path(directory) / target.name
                with source.open("rb") as reader, partial.open("xb") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                    writer.flush()
                    os.fsync(writer.fileno())
                if partial.stat().st_size != size or file_hash(partial) != digest:
                    raise ValueError("source video differs from its registry hash")
                try:
                    os.link(partial, target, follow_symlinks=False)
                except FileExistsError:
                    pass

        if target.is_symlink() or not target.is_file() or target.stat().st_size != size:
            raise ValueError("archive file is missing or conflicts with its receipt")
        stat = target.stat()
        stamp = (digest, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if self._verified.get(target) != stamp:
            if file_hash(target) != digest:
                raise ValueError("archive hash conflicts with its asset receipt")
            self._verified[target] = stamp
        return "published"

    def archive_path_for(self, asset, *, reconcile_if_missing=True):
        """Return the unified YYYY-MM-DD archived video path for a compose/final asset."""
        kind = asset.get("type")
        if kind not in FOLDERS:
            return None
        if (asset.get("registry_status") != "registered"
                or str(asset.get("status", "")).casefold() in {"mock", "failed", "cancelled", "rejected", "media_deleted"}):
            return None
        try:
            created = datetime.fromisoformat(asset["created_at"])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            day = created.astimezone(self.timezone).date()
        except (KeyError, ValueError, TypeError):
            return None

        def _lookup():
            index = self.receipts / f"{kind}-{day}.json"
            if not index.is_file() or index.is_symlink():
                return None, False
            names = json.loads(index.read_text(encoding="utf-8"))
            receipt = names.get(asset["id"]) if isinstance(names, dict) else None
            if not isinstance(receipt, dict) or not receipt.get("filename"):
                return None, False
            published = bool(receipt.get("published_at"))
            candidate = (self.root / FOLDERS[kind] / day.strftime("%Y-%m-%d") / receipt["filename"]).resolve()
            if not candidate.is_relative_to(self.root.resolve()) or candidate.is_symlink() or not candidate.is_file():
                return None, published
            return candidate, published

        found, published = _lookup()
        if found is None and not published and reconcile_if_missing:
            self.reconcile()
            found, _ = _lookup()
        return found

    def _warn(self, key, exc):
        if key not in self._reported:
            LOG.warning("Asset video archive pending for %s: %s", key, exc)
            self._reported.add(key)
