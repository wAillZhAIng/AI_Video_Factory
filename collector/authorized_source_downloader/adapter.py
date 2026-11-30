from __future__ import annotations

import csv
import hashlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from src.downloader import probe_video_quality


_SOURCE_TYPES = {"creator_original", "creator_authorized_url", "tiktok_data_portability"}
_CLEAN_ATTESTATIONS = {"creator_original_clean", "owner_export_clean"}
_SOURCE_POLICY = "authorized_original"


class AuthorizedSourceError(RuntimeError):
    def __init__(self, reason: str, stale_path: Path | None = None):
        super().__init__(reason)
        self.reason = reason
        self.stale_path = stale_path


@dataclass(frozen=True)
class AuthorizedSource:
    video_id: str
    source_url: str
    source_type: str
    source_label: str
    authorization_reference: str
    watermark_attestation: str

    @property
    def source_fingerprint(self) -> str:
        return hashlib.sha256(self.source_url.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuthorizedDownload:
    path: Path
    source_policy: str
    source_type: str
    source_label: str
    authorization_reference: str
    watermark_attestation: str
    source_fingerprint: str
    sha256: str


def manifest_fingerprint(path: str | Path) -> str:
    path = Path(path)
    if not path.is_file():
        return "missing"
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "unreadable"


def _enabled(value: str) -> bool:
    return value.strip().casefold() in {"1", "true", "yes", "on"}


def _allowed_hosts(value: str) -> set[str]:
    return {host.strip().casefold() for host in value.split(",") if host.strip()}


def _source_for(manifest_path: Path, video_id: str, allowed_hosts: str) -> AuthorizedSource:
    if not manifest_path.is_file():
        raise AuthorizedSourceError("authorized_original_manifest_missing")
    try:
        with manifest_path.open(newline="", encoding="utf-8-sig") as handle:
            rows = [row for row in csv.DictReader(handle) if str(row.get("video_id", "")).strip() == str(video_id)]
    except (OSError, csv.Error):
        raise AuthorizedSourceError("authorized_original_manifest_invalid") from None
    if len(rows) != 1:
        raise AuthorizedSourceError("authorized_original_unavailable" if not rows else "authorized_original_duplicate_video_id")

    row = rows[0]
    source_type = str(row.get("source_type", "")).strip().casefold()
    if source_type not in _SOURCE_TYPES:
        raise AuthorizedSourceError("authorized_original_source_type_invalid")
    if not _enabled(str(row.get("rights_confirmed", ""))):
        raise AuthorizedSourceError("authorized_original_rights_not_confirmed")
    watermark_attestation = str(row.get("watermark_attestation", "")).strip().casefold()
    if watermark_attestation not in _CLEAN_ATTESTATIONS:
        raise AuthorizedSourceError("authorized_original_watermark_attestation_missing")
    source_label = " ".join(str(row.get("source_label", "")).split())[:200]
    if not source_label:
        raise AuthorizedSourceError("authorized_original_source_label_missing")
    authorization_reference = " ".join(str(row.get("authorization_reference", "")).split())[:200]
    if not authorization_reference:
        raise AuthorizedSourceError("authorized_original_authorization_reference_missing")
    source_url = str(row.get("source_url", "")).strip()
    parsed = urllib.parse.urlparse(source_url)
    hosts = _allowed_hosts(allowed_hosts)
    if parsed.scheme != "https" or not parsed.hostname or not hosts or parsed.hostname.casefold() not in hosts:
        raise AuthorizedSourceError("authorized_original_source_not_allowed")
    return AuthorizedSource(str(video_id), source_url, source_type, source_label, authorization_reference, watermark_attestation)


def _quality_passes(quality: dict[str, int], min_short_side: int, min_long_side: int, min_video_bitrate: int) -> bool:
    return (
        min(quality["width"], quality["height"]) >= max(0, min_short_side)
        and max(quality["width"], quality["height"]) >= max(0, min_long_side)
        and quality["video_bitrate"] >= max(0, min_video_bitrate)
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _existing_download(path: Path, source: AuthorizedSource, min_short_side: int, min_long_side: int, min_video_bitrate: int) -> AuthorizedDownload | None:
    try:
        metadata = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
        quality = probe_video_quality(path)
    except (OSError, TypeError, ValueError):
        return None
    if (
        not isinstance(metadata, dict)
        or metadata.get("source_policy") != _SOURCE_POLICY
        or metadata.get("source_fingerprint") != source.source_fingerprint
        or not _quality_passes(quality, min_short_side, min_long_side, min_video_bitrate)
    ):
        return None
    return AuthorizedDownload(
        path,
        _SOURCE_POLICY,
        source.source_type,
        source.source_label,
        source.authorization_reference,
        source.watermark_attestation,
        source.source_fingerprint,
        str(metadata.get("source_sha256") or _sha256(path)),
    )


def _fetch(source: AuthorizedSource, target: Path, timeout_s: int, allowed_hosts: str) -> None:
    request = urllib.request.Request(source.source_url, headers={"User-Agent": "TikTokAutoAuthorizedSource/1.0"})
    with urllib.request.urlopen(request, timeout=timeout_s) as response, target.open("wb") as handle:
        final_url = response.geturl()
        final_host = urllib.parse.urlparse(final_url).hostname
        if final_host is None or final_host.casefold() not in _allowed_hosts(allowed_hosts):
            raise AuthorizedSourceError("authorized_original_redirect_not_allowed")
        while True:
            block = response.read(1024 * 1024)
            if not block:
                return
            handle.write(block)


def download_authorized_source(
    manifest_path: str | Path,
    video_id: str,
    output_dir: str | Path,
    allowed_hosts: str,
    timeout_s: int,
    retries: int,
    retry_backoff_s: float,
    min_file_bytes: int,
    min_short_side: int,
    min_long_side: int,
    min_video_bitrate: int,
) -> AuthorizedDownload:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"{video_id}.mp4"
    temporary = target.with_suffix(".part")
    stale_path = target if target.exists() else None
    try:
        source = _source_for(Path(manifest_path), video_id, allowed_hosts)
    except AuthorizedSourceError as exc:
        exc.stale_path = stale_path
        raise

    existing = _existing_download(target, source, min_short_side, min_long_side, min_video_bitrate) if target.exists() else None
    if existing is not None:
        return existing

    failures: list[str] = []
    for attempt in range(max(0, retries) + 1):
        try:
            temporary.unlink(missing_ok=True)
            _fetch(source, temporary, timeout_s, allowed_hosts)
            if temporary.stat().st_size < max(0, min_file_bytes):
                raise RuntimeError("too_small")
            quality = probe_video_quality(temporary)
            if not _quality_passes(quality, min_short_side, min_long_side, min_video_bitrate):
                raise AuthorizedSourceError("authorized_original_quality_below_minimum")
            sha256 = _sha256(temporary)
            temporary.replace(target)
            return AuthorizedDownload(
                target,
                _SOURCE_POLICY,
                source.source_type,
                source.source_label,
                source.authorization_reference,
                source.watermark_attestation,
                source.source_fingerprint,
                sha256,
            )
        except AuthorizedSourceError as exc:
            temporary.unlink(missing_ok=True)
            exc.stale_path = stale_path
            raise
        except (OSError, ValueError, urllib.error.URLError, urllib.error.HTTPError) as exc:
            temporary.unlink(missing_ok=True)
            failures.append(type(exc).__name__)
            if attempt < max(0, retries):
                time.sleep(max(0.0, retry_backoff_s) * (attempt + 1))
    detail = ",".join(dict.fromkeys(failures)) or "download_failed"
    raise AuthorizedSourceError(f"authorized_original_download_failed:{detail}", stale_path)
