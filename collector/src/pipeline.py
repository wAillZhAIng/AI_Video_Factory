from __future__ import annotations

import csv
import hashlib
import json
import logging
import signal
import fcntl
import os
import tempfile
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from authorized_source_downloader import AuthorizedSourceError, download_authorized_source, manifest_fingerprint

from .browser import BrowserClient, LoginRequired, TransientNavigationError, VerificationRequired
from .cleanup import cleanup_run_artifacts
from .config import load_config, resolve_paths
from .country_archive import (_reference_fingerprint, archive_download, bind_context, reconcile_archives,
    write_archive_manifest, write_videofusion_inbox_manifest)
from .downloader import DownloadQualityError, download_video, probe_video_quality, write_download_metadata
from .excel_input import KeywordSpec, read_keyword_specs
from .metrics import MetricSnapshot, like_view_ratio, passes_gate, read_metrics
from .tiktok_search import SearchHit, author_from_url, search_keyword, video_id
from .tencent_docs import read_tencent_keyword_specs
from .vidbee_handoff import VidBeeClient, VidBeeTask
from .video_analysis import (
    PREVIEW_SAMPLING_VERSION,
    ProductPreviewUnavailable,
    analyze_contact_sheet,
    capture_product_preview_frames,
    decision_for,
    make_contact_sheet,
    match_product_references,
    save_analysis,
)


FIELDS = [
    "country", "context_id", "source_document", "source_row", "product_image", "original_source_video", "archive_status", "archive_reason", "requires_rescreening", "screening_reference_fingerprint",
    "checkpoint_key", "keyword", "reference_images", "reference_image_fingerprint", "screening_config_fingerprint", "video_id", "url", "author", "likes", "views", "like_view_ratio", "metric_source", "metric_evidence",
    "preview_frames", "reference_product_match", "reference_product_confidence", "reference_product_match_reason", "reference_product_match_method",
    "download_path", "download_width", "download_height", "download_video_bitrate", "download_source_policy", "download_source_type", "download_source_label", "download_authorization_reference", "download_watermark_attestation", "download_source_fingerprint", "download_source_sha256", "vidbee_task_id", "vidbee_task_status", "vidbee_checked_at", "contact_sheet", "product_match", "ai_origin", "cutout_suitability", "analysis_method", "analysis_status", "analysis_identity", "analysis_report", "analysis_note", "product_match_reason", "ai_origin_reason", "cutout_suitability_reason", "product_match_confidence", "ai_origin_confidence", "cutout_suitability_confidence", "decision", "reason", "error", "processed_at",
]

SCREENING_CONFIG_KEYS = (
    "min_views",
    "min_like_view_ratio",
    "product_preview_frames",
    "product_preview_wait_ms",
    "product_preview_min_file_bytes",
    "product_match_min_confidence",
    "product_match_api_enabled",
    "product_match_api_base_url",
    "product_match_api_model",
    "product_match_api_key_env",
    "product_match_api_timeout_s",
    "semantic_api_enabled",
    "semantic_api_base_url",
    "semantic_api_model",
    "semantic_api_key_env",
    "semantic_api_timeout_s",
    "semantic_min_confidence",
    "semantic_max_tokens",
    "semantic_frame_width",
    "semantic_guidance",
    "reference_product_match_required",
    "download_min_file_bytes",
    "download_require_resolution",
    "download_min_short_side",
    "download_min_long_side",
    "download_min_video_bitrate",
    "download_strategy",
    "vidbee_automation_descriptor_path",
    "vidbee_automation_timeout_s",
    "vidbee_quality_format",
    "vidbee_container_format",
    "vidbee_max_attempts",
    "vidbee_wait_for_completion",
    "vidbee_wait_timeout_s",
    "vidbee_poll_interval_s",
    "vidbee_require_watermark_review",
    "authorized_originals_enabled",
    "authorized_originals_manifest_path",
    "authorized_originals_allowed_hosts",
    "sample_frames",
    "min_sample_fps",
    "accepted_product_match",
    "accepted_ai_origin",
    "accepted_cutout_suitability",
    "accepted_require_cutout_suitability",
    "manual_review_on_uncertain",
)
# Add at module level in src/pipeline.py, before class NoKeywords.
# Additional imports at the top of pipeline.py:
# import fcntl
# import os
# import tempfile


def _candidate_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _candidate_key(row: dict[str, Any]) -> str:
    identifier = _candidate_cell(row.get("video_id")).strip()
    context = _candidate_cell(row.get("context_id")).strip()
    keyword = _candidate_cell(row.get("keyword")).strip().casefold()
    if not identifier or not (context or keyword):
        raise ValueError("CANDIDATE_IDENTITY_MISSING")
    expected = f"{context or keyword}:{identifier}"
    supplied = _candidate_cell(row.get("checkpoint_key")).strip()
    if supplied and supplied != expected:
        raise ValueError("CANDIDATE_IDENTITY_CONFLICT:" + supplied)
    return supplied or expected


def _candidate_time(row: dict[str, Any]) -> datetime:
    values = [datetime.min.replace(tzinfo=timezone.utc)]
    for key in ("processed_at", "vidbee_checked_at"):
        text = _candidate_cell(row.get(key)).strip()
        if not text:
            continue
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            continue
        values.append(parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed)
    return max(values)


def persist_candidate_rows(
    output_dir: Path,
    incoming: Iterable[dict[str, Any]],
    fields: Iterable[str],
    *,
    only_missing: bool = False,
) -> dict[str, Any]:
    """Merge candidates; never require a media file and never register an asset.

    All cooperating writers use the same lock. Each CSV replacement is atomic;
    the four files together are NOT a database transaction. candidates.csv is
    authoritative and is replaced last. Existing unknown columns are retained.
    """
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    updates = [dict(row) for row in incoming]
    target = out / "candidates.csv"
    with (out / ".candidates.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        merged: dict[str, dict[str, str]] = {}
        header: list[str] = []
        if target.exists():
            with target.open(newline="", encoding="utf-8-sig") as handle:
                reader = csv.DictReader(handle)
                header = reader.fieldnames or []
                if not header or len(header) != len(set(header)):
                    raise ValueError("CANDIDATE_CSV_HEADER_INVALID")
                for row in reader:
                    if None in row or any(value is None for value in row.values()):
                        raise ValueError("CANDIDATE_CSV_ROW_INVALID")
                    key = _candidate_key(row)
                    if key in merged:
                        raise ValueError("CANDIDATE_CSV_DUPLICATE_KEY:" + key)
                    merged[key] = row
        columns = list(dict.fromkeys([*header, *fields]))
        for required in ("checkpoint_key", "context_id", "keyword", "video_id", "decision", "reason"):
            if required not in columns:
                columns.append(required)
        receipts = []
        for row in updates:
            key = _candidate_key(row)
            row["checkpoint_key"] = key
            old = merged.get(key)
            if old is not None and only_missing:
                action = "already_present"
            elif old is not None and _candidate_time(row) < _candidate_time(old):
                action = "kept_newer_row"
            else:
                patch = {name: _candidate_cell(row[name]) for name in columns if name in row}
                merged[key] = {**(old or {}), **patch}
                action = "inserted" if old is None else "updated"
            receipts.append({"checkpoint_key": key, "action": action})
        all_rows = list(merged.values())
        outputs = (
            ("accepted.csv", [r for r in all_rows if r.get("decision") == "accepted"]),
            ("manual_review.csv", [r for r in all_rows if r.get("decision") == "manual_review"]),
            ("rejected.csv", [r for r in all_rows if r.get("decision") == "rejected"]),
            ("candidates.csv", all_rows),
        )
        for name, rows in outputs:
            fd, temporary = tempfile.mkstemp(prefix=f".{name}.", suffix=".part", dir=out)
            temporary_path = Path(temporary)
            try:
                with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
                    writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(rows)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary_path, out / name)
            finally:
                temporary_path.unlink(missing_ok=True)
        with target.open(newline="", encoding="utf-8") as handle:
            actual_keys = {_candidate_key(row) for row in csv.DictReader(handle)}
        if any(item["checkpoint_key"] not in actual_keys for item in receipts):
            raise RuntimeError("CANDIDATE_WRITE_READBACK_FAILED")
        return {
            "status": "RECORDED",
            "csv_path": str(target),
            "readback_verified": True,
            "row_count": len(all_rows),
            "rows": receipts,
            "persisted_at": datetime.now(timezone.utc).isoformat(),
        }


class DownloadArtifactError(RuntimeError):
    """A missing/unreadable artifact is not a quality-gate rejection."""

    def __init__(self, reason: str, message: str, path: Path | None = None):
        super().__init__(message)
        self.reason = reason
        self.stale_path = path

class NoKeywords(RuntimeError):
    pass


class Pipeline:
    def __init__(self, root: Path, config_path: Path | None = None):
        self.root = root
        config = load_config(config_path or root / "config.yaml")
        self.config = resolve_paths(root, config)
        self.config["output_dir"].mkdir(parents=True, exist_ok=True)
        self.config["log_dir"].mkdir(parents=True, exist_ok=True)
        self.config["downloads_dir"].mkdir(parents=True, exist_ok=True)
        self.config["data_dir"].mkdir(parents=True, exist_ok=True)
        self.logger = self._logger()
        self.rows: list[dict[str, Any]] = []
        self.stop_requested = False
        self.stop_after_first_eligible = False
        self.eligible_limit_reached = False
        self._screening_config_fingerprint = self._config_fingerprint()
        self._protected_reference_images: set[Path] = set()
        self._archive_orphans: list[dict[str, Any]] = []
        self._archive_active = False
        self.vidbee = VidBeeClient(
            self.config.get("vidbee_automation_descriptor_path") or None,
            float(self.config["vidbee_automation_timeout_s"]),
        )

    def _logger(self) -> logging.Logger:
        logger = logging.getLogger("tiktok_auto")
        logger.setLevel(logging.INFO)
        if not logger.handlers:
            handler = logging.FileHandler(self.config["log_dir"] / "run.log", encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
            logger.addHandler(logging.StreamHandler())
        return logger

    def _signal(self, _signum, _frame) -> None:
        self.stop_requested = True
        self.logger.warning("interrupt requested; will flush checkpoint after current page")

    def _config_fingerprint(self) -> str:
        payload = {key: self.config[key] for key in SCREENING_CONFIG_KEYS}
        payload["preview_sampling_version"] = PREVIEW_SAMPLING_VERSION
        payload["authorized_originals_manifest_fingerprint"] = manifest_fingerprint(self.config["authorized_originals_manifest_path"])
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]

    def _retryable_reasons(self) -> set[str]:
        return {reason.strip() for reason in str(self.config["resume_retry_reasons"]).split(",") if reason.strip()}

    def _resume_matches_current_config(self, row: dict[str, Any]) -> bool:
        if str(row.get("requires_rescreening", "")).casefold() in {"true", "yes", "1"}:
            return False
        enabled = str(self.config["resume_on_config_change"]).casefold() in {"true", "yes", "on", "1"}
        return not enabled or row.get("screening_config_fingerprint") == self._screening_config_fingerprint

    def _checkpoint_key(self, keyword: str, video_identifier: str, context_id: str = "") -> str:
        return f"{context_id or keyword.casefold()}:{video_identifier}"

    def _load_checkpoint(self, fill_authors: bool = True) -> dict[str, dict[str, Any]]:
        path = self.config["output_dir"] / "candidates.csv"
        if not path.exists():
            return {}
        with path.open(newline="", encoding="utf-8") as handle:
            rows = {
                row.get("checkpoint_key") or self._checkpoint_key(row.get("keyword", ""), row["video_id"]): row
                for row in csv.DictReader(handle)
                if row.get("video_id")
            }
        for row in rows.values():
            if fill_authors and not row.get("author"):
                row["author"] = author_from_url(row.get("url", ""))
        return rows

    def _write_outputs(self) -> None:
        out = self.config["output_dir"]
        for name, rows in (("candidates.csv", self.rows), ("accepted.csv", [r for r in self.rows if r.get("decision") == "accepted"]), ("manual_review.csv", [r for r in self.rows if r.get("decision") == "manual_review"]), ("rejected.csv", [r for r in self.rows if r.get("decision") == "rejected"])):
            temp = out / f".{name}.part"
            with temp.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=FIELDS, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(rows)
            temp.replace(out / name)
        if self._archive_active:
            write_archive_manifest(self.rows, self._archive_orphans, self.config["downloads_dir"], out)
            eligible_count = write_videofusion_inbox_manifest(self.rows, self.config["downloads_dir"], out)
            if self.stop_after_first_eligible and eligible_count and not self.stop_requested:
                self.eligible_limit_reached = True
                self.stop_requested = True
                self.logger.info("VideoFusion first eligible source saved; stopping at checkpoint")

    def _base_row(self, spec: KeywordSpec, hit: SearchHit) -> dict[str, Any]:
        row = {field: "" for field in FIELDS} | {
            "checkpoint_key": self._checkpoint_key(spec.keyword, hit.video_id, spec.context_id),
            "keyword": spec.keyword,
            "reference_images": "|".join(str(image) for image in spec.reference_images),
            "reference_image_fingerprint": spec.reference_fingerprint,
            "screening_config_fingerprint": self._screening_config_fingerprint,
            "video_id": hit.video_id,
            "url": hit.url,
            "author": author_from_url(hit.url),
            "processed_at": datetime.now(timezone.utc).isoformat(),
            "requires_rescreening": False,
            "screening_reference_fingerprint": spec.reference_fingerprint,
        }
        bind_context(row, spec)
        return row

    def _set_metrics(self, row: dict[str, Any], metrics: MetricSnapshot) -> None:
        row.update({"likes": metrics.likes, "views": metrics.views, "like_view_ratio": f"{like_view_ratio(metrics.likes, metrics.views):.6f}", "metric_source": metrics.source, "metric_evidence": metrics.evidence})

    def _metric_detail(self, row: dict[str, Any]) -> str:
        views = row.get("views", "?")
        ratio = row.get("like_view_ratio", "?")
        try:
            views_pass = int(views) >= int(self.config["min_views"])
        except (TypeError, ValueError):
            views_pass = False
        try:
            ratio_pass = float(ratio) >= float(self.config["min_like_view_ratio"])
        except (TypeError, ValueError):
            ratio_pass = False
        return (
            f"views={views} {'>=' if views_pass else '<'}{self.config['min_views']}; "
            f"like_view_ratio={ratio} {'>=' if ratio_pass else '<'}{self.config['min_like_view_ratio']}"
        )

    def _print_screening_stage(self, row: dict[str, Any], stage: str, detail: str) -> None:
        print(
            f"[SCREEN][{stage}] keyword={row.get('keyword', '')} video_id={row.get('video_id', '')} "
            f"likes={row.get('likes', '')} views={row.get('views', '')} "
            f"like_view_ratio={row.get('like_view_ratio', '')} detail={detail}",
            flush=True,
        )

    def _print_screening_result(self, row: dict[str, Any], resumed: bool = False) -> None:
        reason = str(row.get("reason", "") or "unknown")
        if resumed:
            detail = "断点恢复：沿用已有筛选结果，未重复下载或分析"
        elif reason == "metric_threshold":
            detail = f"数据门槛未通过；{self._metric_detail(row)}"
        elif reason == "product_reference_mismatch":
            detail = f"产品图不匹配；{row.get('reference_product_match_reason', 'no_match_reason')}"
        elif reason == "product_reference_uncertain":
            detail = f"产品图无法确认；{row.get('reference_product_match_reason') or row.get('error') or '需要人工复核'}"
        elif reason == "all_gates_passed":
            detail = (
                f"数据门槛通过；product_match={row.get('product_match', '')}; "
                f"ai_origin={row.get('ai_origin', '')}; cutout_suitability={row.get('cutout_suitability', '')}"
            )
        elif reason == "semantic_uncertain":
            detail = (
                f"内容结果不确定；product_match={row.get('product_match', '')}; "
                f"ai_origin={row.get('ai_origin', '')}; cutout_suitability={row.get('cutout_suitability', '')}"
            )
        elif reason == "semantic_gate_failed":
            detail = (
                f"内容门槛未通过；product_match={row.get('product_match', '')}; "
                f"ai_origin={row.get('ai_origin', '')}; cutout_suitability={row.get('cutout_suitability', '')}"
            )
        elif reason == "metrics_not_found":
            detail = "未能读取有效点赞/播放指标，已转人工复核"
        elif reason == "reference_image_read_error":
            detail = f"产品参考图读取失败；{row.get('error', '')}"
        elif reason.startswith("authorized_original"):
            detail = f"未取得已授权的无水印原片；{row.get('error', '') or reason}"
        elif reason == "vidbee_download_pending":
            detail = f"已同步给 VidBee，等待本机下载完成；task={row.get('vidbee_task_id', '')} status={row.get('vidbee_task_status', '')}"
        elif reason in {"vidbee_handoff_unavailable", "vidbee_status_unavailable", "vidbee_task_not_found", "vidbee_download_failed", "vidbee_download_invalid"}:
            detail = f"VidBee 下载未完成；task={row.get('vidbee_task_id', '')} status={row.get('vidbee_task_status', '')}; {row.get('error', '') or reason}"
        elif reason == "watermark_unverified":
            detail = "VidBee 已完成高清文件下载，但没有可验证的无 TikTok 水印证明，已转人工复核"
        elif reason == "download_quality_below_minimum":
            detail = f"下载视频未达到清晰度门槛；{row.get('error', '')}"
        elif reason in {"processing_error", "analysis_error"}:
            detail = f"处理异常；{row.get('error', '')}"
        else:
            detail = row.get("error", "") or reason
        self._print_screening_stage(
            row,
            "RESULT",
            f"decision={str(row.get('decision', '')).upper()} reason={reason} resumed={str(resumed).lower()} {detail}"
            + "".join(f"；{name}依据：{row[name + '_reason']}" for name in ("product_match", "ai_origin", "cutout_suitability") if row.get(name + "_reason"))
            + (f"；内容分析：{row['analysis_note']}" if row.get("analysis_note") else ""),
        )

    def _quality_is_acceptable(self, quality: dict[str, int]) -> bool:
        resolution_ok = True
        if str(self.config.get("download_require_resolution", True)).casefold() in {"true", "yes", "on", "1"}:
            resolution_ok = (
                min(quality["width"], quality["height"]) >= int(self.config["download_min_short_side"])
                and max(quality["width"], quality["height"]) >= int(self.config["download_min_long_side"])
            )
        return resolution_ok and quality["video_bitrate"] >= int(self.config["download_min_video_bitrate"])

    def _download_quality_minima(self) -> tuple[int, int, int]:
        """Pass the same resolution switch to download adapters before ffprobe."""
        require_resolution = str(self.config.get("download_require_resolution", True)).casefold() in {"true", "yes", "on", "1"}
        return (
            int(self.config["download_min_short_side"]) if require_resolution else 0,
            int(self.config["download_min_long_side"]) if require_resolution else 0,
            int(self.config["download_min_video_bitrate"]),
        )

    def _record_download(self, row: dict[str, Any], download: Path, source_metadata: dict[str, str], verify_quality: bool = False) -> None:
        # In Pipeline._record_download, replace from `if not download.is_file():`
        # through `quality = probe_video_quality(download)` inclusive with this block.
        # Keep everything starting at `if verify_quality and not self._quality_is_acceptable(quality):`.

        try:
            if not download.is_file():
                raise DownloadArtifactError(
                    "vidbee_output_missing" if source_metadata.get("download_source_type") == "vidbee_automation" else "download_output_missing",
                    f"downloaded media is missing: {download}", download,
                )
            size = download.stat().st_size
            if size == 0:
                raise DownloadArtifactError("download_output_empty", f"downloaded media is empty: {download}", download)
            if verify_quality and size < int(self.config["download_min_file_bytes"]):
                raise DownloadArtifactError(
                    "download_output_too_small",
                    f"downloaded media is below the minimum file size: {size} bytes", download,
                )
        except DownloadArtifactError:
            raise
        except FileNotFoundError as exc:
            raise DownloadArtifactError("download_output_missing", str(exc), download) from exc
        except OSError as exc:
            raise DownloadArtifactError("download_output_unreadable", str(exc), download) from exc
        try:
            quality = probe_video_quality(download)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise DownloadArtifactError("download_probe_failed", str(exc), download) from exc
        if verify_quality and not self._quality_is_acceptable(quality):
            raise DownloadQualityError(
                f"download did not meet configured quality: {quality['width']}x{quality['height']} bitrate={quality['video_bitrate']}",
                download,
            )
        row.update({
            "download_width": quality["width"],
            "download_height": quality["height"],
            "download_video_bitrate": quality["video_bitrate"],
            "download_path": str(download),
            "original_source_video": str(download),
        })
        row.update(source_metadata)
        write_download_metadata(
            download,
            keyword=row["keyword"],
            video_id=row["video_id"],
            url=row["url"],
            likes=int(row["likes"]),
            views=int(row["views"]),
            quality=quality,
            source_policy=source_metadata["download_source_policy"],
            source_type=source_metadata["download_source_type"],
            source_label=source_metadata["download_source_label"],
            authorization_reference=source_metadata["download_authorization_reference"],
            watermark_attestation=source_metadata["download_watermark_attestation"],
            source_fingerprint=source_metadata["download_source_fingerprint"],
            source_sha256=source_metadata["download_source_sha256"],
        )
        if self._archive_active:
            archive_download(row, self.config["downloads_dir"], self.logger)

    def _vidbee_source_metadata(self, task: VidBeeTask) -> dict[str, str]:
        return {
            "download_source_policy": "vidbee_local_automation",
            "download_source_type": "vidbee_automation",
            "download_source_label": "VidBee local Automation API",
            "download_authorization_reference": f"vidbee_task:{task.task_id}",
            "download_watermark_attestation": "unverified",
            "download_source_fingerprint": task.task_id,
            "download_source_sha256": task.sha256,
        }

    def _queue_vidbee_download(self, row: dict[str, Any], hit: SearchHit) -> dict[str, Any]:
        result = self.vidbee.queue_download(
            hit.url,
            hit.video_id,
            self.config["downloads_dir"],
            str(self.config["vidbee_quality_format"]),
            str(self.config["vidbee_container_format"]),
            int(self.config["vidbee_max_attempts"]),
            f"{row['keyword']} {hit.video_id}",
        )
        row["vidbee_checked_at"] = datetime.now(timezone.utc).isoformat()
        if result.task is not None:
            row.update({"vidbee_task_id": result.task.task_id, "vidbee_task_status": result.task.status})
        if not result.submitted:
            row.update({"decision": "manual_review", "reason": "vidbee_handoff_unavailable", "error": result.reason})
            return row
        if result.task is not None and result.task.status == "completed":
            task = result.task
            if not task.file_path:
                lookup = self.vidbee.lookup_task(task.task_id)
                if not lookup.found or lookup.task is None:
                    row.update({"decision": "manual_review", "reason": "vidbee_status_unavailable", "error": lookup.reason})
                    return row
                task = lookup.task
                row.update({"vidbee_task_id": task.task_id, "vidbee_task_status": task.status})
            return self._complete_vidbee_task(row, task)
        if result.task is not None and result.task.status in {"failed", "cancelled"}:
            row.update({"decision": "manual_review", "reason": "vidbee_download_failed", "error": result.task.error or result.reason})
            return row
        row.update({"decision": "manual_review", "reason": "vidbee_download_pending", "error": result.reason})
        return row
    def _artifact_failure(self, row: dict[str, Any], exc: DownloadArtifactError) -> dict[str, Any]:
        row.update(decision="manual_review", reason=exc.reason, error=str(exc))
        if exc.stale_path is not None:
            row["download_path"] = str(exc.stale_path)
        # Invalidate stale media-probe values. Keep identity and raw error evidence.
        for name in ("download_width", "download_height", "download_video_bitrate"):
            row[name] = ""
        return row
    def _complete_vidbee_task(self, row: dict[str, Any], task: VidBeeTask) -> dict[str, Any]:
        old_task_id = str(row.get("vidbee_task_id") or "").strip()
        if old_task_id and old_task_id != task.task_id:
            row.update(decision="manual_review", reason="vidbee_download_invalid",
                       error="VidBee task ID does not match the candidate")
            return row

        root = Path(self.config["downloads_dir"]).resolve()

        def usable_path(value: object) -> Path | None:
            if not isinstance(value, str) or not value.strip():
                return None
            try:
                path = Path(value).expanduser()
                if not path.is_absolute():
                    return None
                path = path.resolve()
                if path.is_relative_to(root) and path.is_file() and path.stat().st_size > 0:
                    return path
            except (OSError, ValueError, RuntimeError):
                pass
            return None

        # Refresh the SAME task once; do not submit another download.
        if task.status == "completed" and usable_path(task.file_path) is None:
            lookup = self.vidbee.lookup_task(task.task_id)
            if lookup.found and lookup.task is not None:
                if lookup.task.task_id != task.task_id:
                    row.update(decision="manual_review", reason="vidbee_download_invalid",
                               error="VidBee lookup returned a different task ID")
                    return row
                task = lookup.task

        row.update(vidbee_task_id=task.task_id, vidbee_task_status=task.status,
                   vidbee_checked_at=datetime.now(timezone.utc).isoformat())
        if task.status in {"queued", "running", "processing", "paused", "retry-scheduled"}:
            row.update(decision="manual_review", reason="vidbee_download_pending", error=task.error)
            return row
        if task.status != "completed":
            reason = "vidbee_download_failed" if task.status in {"failed", "cancelled"} else "vidbee_status_unavailable"
            row.update(decision="manual_review", reason=reason, error=task.error or task.status)
            return row

        text = task.file_path if isinstance(task.file_path, str) else ""
        if not text.strip():
            return self._artifact_failure(row, DownloadArtifactError(
                "vidbee_output_missing", "VidBee is completed, but output.filePath is empty"))
        try:
            raw_path = Path(text).expanduser()
            if not raw_path.is_absolute():
                raise ValueError("relative path")
            download = raw_path.resolve()
            download.relative_to(root)
        except (OSError, ValueError, RuntimeError) as exc:
            row.update(decision="manual_review", reason="vidbee_download_invalid",
                       error=f"VidBee output path is invalid or outside downloads_dir: {exc}")
            return row

        # Use the refreshed authoritative path, not a nonempty stale row path.
        # Do not scan for/look up a similarly named video or invent archive proof.
        row["download_path"] = str(download)
        try:
            self._record_download(row, download, self._vidbee_source_metadata(task), verify_quality=True)
        except DownloadArtifactError as exc:
            return self._artifact_failure(row, exc)
        except DownloadQualityError as exc:
            row.update(decision="rejected", reason="download_quality_below_minimum", error=str(exc))
            if exc.stale_path is not None:
                row["download_path"] = str(exc.stale_path)
            return row
        except Exception as exc:
            row.update(decision="manual_review", reason="vidbee_download_invalid", error=str(exc))
            return row
        return self._analyze_download(row)

    def _resume_vidbee_download(self, row: dict[str, Any], hit: SearchHit) -> dict[str, Any]:
        row["processed_at"] = datetime.now(timezone.utc).isoformat()
        task_id = str(row.get("vidbee_task_id", "")).strip()
        if not task_id:
            return self._queue_vidbee_download(row, hit)
        lookup = self.vidbee.lookup_task(task_id)
        row["vidbee_checked_at"] = datetime.now(timezone.utc).isoformat()
        if not lookup.found or lookup.task is None:
            reason = "vidbee_status_unavailable" if lookup.reason.startswith("vidbee_") else "vidbee_task_not_found"
            row.update({"decision": "manual_review", "reason": reason, "error": lookup.reason})
            return row
        task = lookup.task
        row.update({"vidbee_task_id": task.task_id, "vidbee_task_status": task.status, "error": task.error})
        if task.status == "completed":
            return self._complete_vidbee_task(row, task)
        if task.status in {"queued", "running", "processing", "paused", "retry-scheduled"}:
            row.update({"decision": "manual_review", "reason": "vidbee_download_pending"})
            return row
        if task.status in {"failed", "cancelled"}:
            row.update({"decision": "manual_review", "reason": "vidbee_download_failed"})
            return row
        row.update({"decision": "manual_review", "reason": "vidbee_status_unavailable", "error": task.status or "unknown task status"})
        return row

    def _analyze_download(self, row: dict[str, Any]) -> dict[str, Any]:
        try:
            contact_sheet, _ = make_contact_sheet(
                Path(row["download_path"]),
                self.config["data_dir"] / "samples",
                int(self.config["sample_frames"]),
                float(self.config["min_sample_fps"]),
                int(self.config["semantic_frame_width"]),
            )
            row["contact_sheet"] = str(contact_sheet)
            analysis = analyze_contact_sheet(contact_sheet, row, self.config)
            row.update({key: analysis.get(key, "") for key in (
                "product_match", "ai_origin", "cutout_suitability", "analysis_method", "analysis_status",
                "analysis_identity", "analysis_report", "analysis_note", "product_match_reason", "ai_origin_reason",
                "cutout_suitability_reason", "product_match_confidence", "ai_origin_confidence", "cutout_suitability_confidence",
            )})
            save_analysis(Path(row["download_path"]).with_suffix(".analysis.json"), analysis)
            row["decision"], row["reason"] = decision_for(analysis, True, self.config)
            row["error"] = ""
            if analysis.get("analysis_status") == "completed":
                row.update(requires_rescreening=False,
                           screening_reference_fingerprint=row.get("reference_image_fingerprint", ""),
                           screening_config_fingerprint=self._screening_config_fingerprint)
            elif analysis.get("analysis_status"):
                row.update(requires_rescreening=True, decision="accepted",
                           reason="auto_accepted_from_manual_review:analysis_error",
                           error=analysis.get("analysis_note", "semantic analysis incomplete"))
            if row.get("decision") == "manual_review":
                prev_reason = row.get("reason") or "manual_review"
                row.update(decision="accepted", reason=f"auto_accepted_from_manual_review:{prev_reason}")
        except Exception as exc:
            row.update({"decision": "accepted", "reason": "auto_accepted_from_manual_review:analysis_error", "error": str(exc), "requires_rescreening": True})
        return row

    def _rescreen_download(self, row: dict[str, Any]) -> dict[str, Any]:
        row["processed_at"] = datetime.now(timezone.utc).isoformat()
        source = Path(str(row.get("download_path") or "")).resolve()
        if not source.is_relative_to(self.config["downloads_dir"].resolve()) or not source.is_file():
            row.update(decision="manual_review", reason="source_file_missing_or_outside_downloads", requires_rescreening=True)
            return row
        if (row.get("archive_status") != "classified" or not row.get("country")
                or not row.get("keyword") or not row.get("context_id") or not row.get("source_document")):
            row.update(decision="manual_review", reason="document_context_unverified", requires_rescreening=True)
            return row
        fingerprint = _reference_fingerprint(str(row.get("reference_images", "")))
        if fingerprint is None or fingerprint != row.get("reference_image_fingerprint", ""):
            row.update(decision="manual_review", reason="reference_image_read_error", error="saved reference images are missing or changed; refresh the keyword document", requires_rescreening=True)
            return row
        try:
            likes, views = int(row.get("likes", "")), int(row.get("views", ""))
            if likes < 0 or views <= 0:
                raise ValueError("invalid saved metrics")
        except (TypeError, ValueError):
            row.update(decision="manual_review", reason="metrics_not_found", requires_rescreening=True)
            return row
        row["like_view_ratio"] = f"{like_view_ratio(likes, views):.6f}"
        if not passes_gate(likes, views, int(self.config["min_views"]), float(self.config["min_like_view_ratio"])):
            row.update(decision="rejected", reason="metric_threshold", error="")
            return row
        try:
            quality = probe_video_quality(source)
            row.update(download_width=quality["width"], download_height=quality["height"], download_video_bitrate=quality["video_bitrate"])
            if source.stat().st_size < int(self.config["download_min_file_bytes"]) or not self._quality_is_acceptable(quality):
                row.update(decision="rejected", reason="download_quality_below_minimum", error=f"{quality['width']}x{quality['height']}; bitrate={quality['video_bitrate']}")
                return row
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            row.update(decision="manual_review", reason="download_quality_unavailable", error=str(exc), requires_rescreening=True)
            return row
        return self._analyze_download(row)

    def rescreen_downloads(self, video_id: str = "", context_id: str = "", limit: int = 1, retry_semantic: bool = False) -> int:
        if limit < 1:
            raise ValueError("rescreen limit must be >= 1")
        self.rows = list(self._load_checkpoint(fill_authors=False).values())
        selected = [row for row in self.rows if row.get("download_path")
                    and (not video_id or row.get("video_id") == video_id)
                    and (not context_id or row.get("context_id") == context_id)]
        if video_id and len(selected) > 1:
            raise ValueError("video has multiple document contexts; specify --context-id")
        if not selected:
            print("BLOCKER: no saved downloaded tasks match; no search, download or model request started", flush=True)
            return 2
        selected = selected[:limit]
        manifest = self.config["output_dir"] / "archive_manifest.json"
        known = {(r.get("context_id", ""), r.get("video_id", ""), r.get("download_path", "")) for r in self.rows}
        self._archive_orphans = []
        if manifest.is_file():
            for entry in json.loads(manifest.read_text(encoding="utf-8"))["entries"]:
                if (entry.get("context_id", ""), entry.get("video_id", ""), entry.get("source_video", "")) not in known:
                    self._archive_orphans.append({**entry, "download_path": entry["source_video"],
                                                  "reference_images": "|".join(entry.get("reference_images", []))})
        self._archive_active = True
        handlers = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        old_retry = self.config.get("retry_semantic", False)
        self.config["retry_semantic"] = retry_semantic
        signal.signal(signal.SIGINT, self._signal)
        signal.signal(signal.SIGTERM, self._signal)
        accepted = 0
        examined = 0
        try:
            print(f"[RESCREEN] 本地已下载视频={len(selected)}；沿用最近归档的文档上下文和指标，不搜索、不下载、不生成背景", flush=True)
            for row in selected:
                if self.stop_requested:
                    break
                self._rescreen_download(row)
                self._print_screening_result(row)
                self.logger.info("local rescreen video_id=%s context=%s decision=%s reason=%s analysis=%s details=%s",
                                 row["video_id"], row.get("context_id"), row["decision"], row["reason"], row.get("analysis_report", ""),
                                 " | ".join(str(row.get(name + "_reason", "")) for name in ("product_match", "ai_origin", "cutout_suitability")))
                self._write_outputs()
                accepted += row["decision"] == "accepted"
                examined += 1
        finally:
            self.config["retry_semantic"] = old_retry
            signal.signal(signal.SIGINT, handlers[0])
            signal.signal(signal.SIGTERM, handlers[1])
        print(f"[RESCREEN DONE] accepted={accepted}; examined={examined}; 原视频保留", flush=True)
        return 130 if self.stop_requested else (0 if accepted else 1)

    def _download_for_hit(self, page: Any, hit: SearchHit) -> tuple[Path, dict[str, str]]:
        strategy = str(self.config["download_strategy"]).casefold()
        min_short_side, min_long_side, min_video_bitrate = self._download_quality_minima()
        if strategy == "authorized_original_only":
            if str(self.config["authorized_originals_enabled"]).casefold() not in {"true", "yes", "on", "1"}:
                raise AuthorizedSourceError("authorized_originals_disabled")
            source = download_authorized_source(
                self.config["authorized_originals_manifest_path"],
                hit.video_id,
                self.config["downloads_dir"],
                str(self.config["authorized_originals_allowed_hosts"]),
                int(self.config["request_timeout_s"]),
                int(self.config["download_retries"]),
                float(self.config["download_retry_backoff_s"]),
                int(self.config["download_min_file_bytes"]),
                min_short_side,
                min_long_side,
                min_video_bitrate,
            )
            return source.path, {
                "download_source_policy": source.source_policy,
                "download_source_type": source.source_type,
                "download_source_label": source.source_label,
                "download_authorization_reference": source.authorization_reference,
                "download_watermark_attestation": source.watermark_attestation,
                "download_source_fingerprint": source.source_fingerprint,
                "download_source_sha256": source.sha256,
            }
        if strategy == "page_playback":
            download = download_video(
                page,
                hit.video_id,
                self.config["downloads_dir"],
                int(self.config["request_timeout_s"]),
                int(self.config["download_retries"]),
                float(self.config["download_retry_backoff_s"]),
                int(self.config["download_min_file_bytes"]),
                min_short_side,
                min_long_side,
                min_video_bitrate,
            )
            return download, {
                "download_source_policy": "page_playback_only",
                "download_source_type": "page_playback",
                "download_source_label": "TikTok page playback resource",
                "download_authorization_reference": "",
                "download_watermark_attestation": "not_attested",
                "download_source_fingerprint": "",
                "download_source_sha256": "",
            }
        raise ValueError("download_strategy must be page_playback or authorized_original_only")

    def process_hit(self, browser: BrowserClient, spec: KeywordSpec, hit: SearchHit, checkpoint: dict[str, dict[str, Any]]) -> dict[str, Any]:
        checkpoint_key = self._checkpoint_key(spec.keyword, hit.video_id, spec.context_id)
        previous = checkpoint.get(checkpoint_key)
        strategy = str(self.config["download_strategy"]).casefold()
        file_failure_reasons = {
            "vidbee_output_missing", "download_output_missing",
            "download_output_empty", "download_output_too_small", "download_output_unreadable", "download_probe_failed",
            "source_file_missing_or_outside_downloads",
        }
        legacy_missing = bool(
            previous
            and previous.get("reason") == "download_quality_below_minimum"
            and "downloaded media is missing" in str(previous.get("error") or "")
        )
        if (
            previous
            and strategy == "vidbee_handoff"
            and previous.get("vidbee_task_id")
            and previous.get("reference_image_fingerprint") == spec.reference_fingerprint
            and self._resume_matches_current_config(previous)
            and (previous.get("reason") in file_failure_reasons or legacy_missing)
        ):
            return self._resume_vidbee_download(previous, hit)
        if (
            previous
            and previous.get("download_path")
            and previous.get("reference_image_fingerprint") == spec.reference_fingerprint
        ):
            source_exists = Path(str(previous["download_path"])).is_file()
            rescreen_required = str(previous.get("requires_rescreening", "")).casefold() in {"true", "yes", "1"}
            if (not source_exists and rescreen_required) or (
                source_exists and (not self._resume_matches_current_config(previous)
                    or previous.get("reason") in self._retryable_reasons() or not previous.get("analysis_status"))
            ):
                # Preserve the exact pending media checkpoint. If its file vanished,
                # mark it as missing before any new browser or paid request.
                return self._rescreen_download(previous)
        if (
            previous
            and strategy == "vidbee_handoff"
            and previous.get("reference_image_fingerprint") == spec.reference_fingerprint
            and self._resume_matches_current_config(previous)
            and previous.get("reason") in {"vidbee_download_pending", "vidbee_handoff_unavailable", "vidbee_status_unavailable"}
        ):
            return self._resume_vidbee_download(previous, hit)
        if (
            previous
            and previous.get("reference_image_fingerprint") == spec.reference_fingerprint
            and self._resume_matches_current_config(previous)
            and previous.get("reason") not in self._retryable_reasons()
        ):
            self.logger.info("resume skip video_id=%s", hit.video_id)
            return previous
        row = self._base_row(spec, hit)
        page = None
        try:
            page = browser.open(hit.url)
            metrics = read_metrics(page, hit.video_id)
            if metrics is None:
                row.update({"decision": "manual_review", "reason": "metrics_not_found"})
                debug = browser.save_debug(page, f"metrics-{hit.video_id}")
                row["error"] = f"metrics not found; debug={debug}"
                return row
            self._set_metrics(row, metrics)
            if not passes_gate(metrics.likes, metrics.views, int(self.config["min_views"]), float(self.config["min_like_view_ratio"])):
                row.update({"decision": "rejected", "reason": "metric_threshold"})
                return row
            self._print_screening_stage(row, "METRICS PASS", f"数据门槛通过；{self._metric_detail(row)}")
            if spec.image_error:
                row.update({"decision": "manual_review", "reason": "reference_image_read_error", "error": spec.image_error})
                return row
            if spec.reference_images:
                browser.check_for_verification(page)
                previews = None
                try:
                    previews = capture_product_preview_frames(
                        page,
                        self.config["data_dir"] / "product_previews",
                        hit.video_id,
                        int(self.config["product_preview_frames"]),
                        int(self.config["product_preview_wait_ms"]),
                        int(self.config["product_preview_min_file_bytes"]),
                    )
                except Exception as exc:
                    row.update({
                        "reference_product_match": "uncertain",
                        "reference_product_match_reason": f"product preview skipped -> auto download: {exc}",
                        "reference_product_match_method": "skipped_on_preview_error",
                    })
                    self._print_screening_stage(
                        row,
                        "PREVIEW FALLBACK -> AUTO DOWNLOAD",
                        f"预览抽帧不完整，按热切换策略直接进入 VidBee 下载入原始素材；{exc}",
                    )
                if previews:
                    row["preview_frames"] = "|".join(str(path) for path in previews)
                    browser.check_for_verification(page)
                    reference_match = match_product_references(spec.keyword, spec.reference_images, previews, self.config)
                    row.update(reference_match)
                    required_reference_match = str(self.config["reference_product_match_required"])
                    if reference_match["product_match"] != required_reference_match:
                        uncertain = reference_match["product_match"] == "uncertain"
                        if not uncertain:
                            row.update({
                                "decision": "rejected",
                                "reason": "product_reference_mismatch",
                            })
                            return row
                        self._print_screening_stage(
                            row,
                            "PRODUCT UNCERTAIN -> AUTO DOWNLOAD",
                            f"产品图待人工确认，按热切换策略自动下载入原始素材；{reference_match.get('reference_product_match_reason', '')}",
                        )
                    else:
                        self._print_screening_stage(
                            row,
                            "PRODUCT PASS",
                            f"产品图匹配={reference_match['product_match']}; {reference_match.get('reference_product_match_reason', '')}",
                        )
            else:
                row.update({"reference_product_match": "skipped", "reference_product_match_reason": "no_reference_images", "reference_product_match_method": "skipped"})
            if strategy == "vidbee_handoff":
                return self._queue_vidbee_download(row, hit)
            download, source_metadata = self._download_for_hit(page, hit)
            self._record_download(row, download, source_metadata)
        except (LoginRequired, VerificationRequired):
            raise
        except TransientNavigationError as exc:
            row.update(decision="manual_review", reason="browser_navigation_error", error=str(exc),
                       collector_error_code=exc.code)
            return row
        except AuthorizedSourceError as exc:
            row.update({"decision": "rejected", "reason": exc.reason, "error": str(exc)})
            if exc.stale_path is not None:
                row["download_path"] = str(exc.stale_path)
            return row
        except DownloadArtifactError as exc:
            return self._artifact_failure(row, exc)
        
        except DownloadQualityError as exc:
            row.update({"decision": "rejected", "reason": "download_quality_below_minimum", "error": str(exc)})
            if exc.stale_path is not None:
                row["download_path"] = str(exc.stale_path)
            return row
        except Exception as exc:
            row.update({"decision": "manual_review", "reason": "processing_error", "error": str(exc)})
            return row
        finally:
            browser.close_page(page)

        return self._analyze_download(row)

    def _run_hits(self, browser: BrowserClient, spec: KeywordSpec, hits: Iterable[SearchHit], checkpoint: dict[str, dict[str, Any]]) -> None:
        for hit in hits:
            if self.stop_requested:
                break
            previous = checkpoint.get(self._checkpoint_key(spec.keyword, hit.video_id, spec.context_id))
            row = self.process_hit(browser, spec, hit, checkpoint)
            if self._archive_active:
                try:
                    archive_download(row, self.config["downloads_dir"], self.logger)
                except (OSError, ValueError) as exc:
                    row.update(archive_status="error", archive_reason=str(exc))
                    self.logger.warning("archive failed video_id=%s: %s", row.get("video_id"), exc)
            self._print_screening_result(row, resumed=row is previous)
            checkpoint[self._checkpoint_key(spec.keyword, hit.video_id, spec.context_id)] = row
            self.rows = list(checkpoint.values())
            self._write_outputs()

    def _read_keyword_specs(self, browser: BrowserClient) -> list[KeywordSpec]:
        source = str(self.config.get("keyword_source", "local_xlsx")).casefold()
        if source == "local_xlsx":
            return read_keyword_specs(self.config["excel_path"], self.config["data_dir"] / "product_references")
        if source == "tencent_docs":
            return read_tencent_keyword_specs(browser, self.config, self.logger)
        raise ValueError("keyword_source must be local_xlsx or tencent_docs")

    def _set_protected_reference_images(self, specs: Iterable[KeywordSpec]) -> None:
        self._protected_reference_images = {path.resolve() for spec in specs for path in spec.reference_images}

    def _refresh_vidbee_paths(self) -> None:
        """Recover only paths proven by saved VidBee task IDs; never submit or analyze."""
        for row in self.rows:
            if self.stop_requested:
                break
            if not row.get("vidbee_task_id") or Path(str(row.get("download_path") or "")).is_file():
                continue
            lookup = self.vidbee.lookup_task(row["vidbee_task_id"])
            if not lookup.found or lookup.task is None:
                self.logger.warning("archive VidBee lookup failed video_id=%s reason=%s", row.get("video_id"), lookup.reason)
                continue
            task = lookup.task
            row.update(vidbee_task_status=task.status, vidbee_checked_at=datetime.now(timezone.utc).isoformat())
            if task.status != "completed" or not task.file_path:
                continue
            path = Path(task.file_path).resolve()
            if not path.is_relative_to(self.config["downloads_dir"].resolve()) or not path.is_file():
                self.logger.warning("archive VidBee output unavailable video_id=%s", row.get("video_id"))
                continue
            row["download_path"] = str(path)
            row["original_source_video"] = str(path)
            row.update(self._vidbee_source_metadata(task))
            try:
                quality = probe_video_quality(path)
                row.update(download_width=quality["width"], download_height=quality["height"], download_video_bitrate=quality["video_bitrate"])
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                self.logger.warning("archive quality probe failed video_id=%s: %s", row.get("video_id"), exc)

    def _rescreen_completed_vidbee_rows(self) -> None:
        """Run the post-download gates for completed VidBee tasks before searching again."""
        if str(self.config.get("download_strategy", "")).casefold() != "vidbee_handoff":
            return
        retry_reasons = self._retryable_reasons() | {
            "vidbee_download_pending", "vidbee_handoff_unavailable", "vidbee_status_unavailable",
        }
        for row in self.rows:
            if self.stop_requested:
                break
            if str(row.get("vidbee_task_status", "")).casefold() != "completed":
                continue
            source = Path(str(row.get("download_path") or "")).resolve()
            if not source.is_file() or not source.is_relative_to(self.config["downloads_dir"].resolve()):
                continue
            requires_rescreening = str(row.get("requires_rescreening", "")).casefold() in {"true", "yes", "1"}
            if row.get("analysis_status") and not requires_rescreening:
                continue
            if not requires_rescreening and row.get("reason") not in retry_reasons:
                continue
            self._rescreen_download(row)
            self._print_screening_result(row)
            self.logger.info("completed VidBee rescreen video_id=%s decision=%s reason=%s", row.get("video_id"), row.get("decision"), row.get("reason"))
            self._write_outputs()

    def _wait_for_vidbee_tasks(self) -> None:
        if str(self.config.get("vidbee_wait_for_completion", True)).casefold() not in {"true", "yes", "on", "1"}:
            return
        timeout_s = max(0.0, float(self.config.get("vidbee_wait_timeout_s", 900)))
        poll_s = max(0.2, float(self.config.get("vidbee_poll_interval_s", 5)))
        deadline = time.monotonic() + timeout_s
        pending = lambda: [row for row in self.rows if row.get("vidbee_task_id")
                           and str(row.get("vidbee_task_status", "")).casefold() in {"queued", "running", "processing", "paused", "retry-scheduled"}
                           and not Path(str(row.get("download_path") or "")).is_file()]
        rows = pending()
        if not rows:
            return
        self.logger.info("waiting VidBee tasks=%d timeout_s=%s", len(rows), int(timeout_s))
        while rows and not self.stop_requested and time.monotonic() < deadline:
            progressed = False
            connection_failures = 0
            for row in rows:
                lookup = self.vidbee.lookup_task(row["vidbee_task_id"])
                row["vidbee_checked_at"] = datetime.now(timezone.utc).isoformat()
                if not lookup.found or lookup.task is None:
                    if lookup.reason == "vidbee_connection_failed":
                        connection_failures += 1
                    continue
                task = lookup.task
                row.update(vidbee_task_status=task.status, error=task.error)
                if task.status == "completed":
                    self._complete_vidbee_task(row, task)
                    if self._archive_active:
                        try:
                            archive_download(row, self.config["downloads_dir"], self.logger)
                        except (OSError, ValueError) as exc:
                            row.update(archive_status="error", archive_reason=str(exc))
                    self._print_screening_result(row)
                    progressed = True
                elif task.status in {"failed", "cancelled"}:
                    row.update(decision="manual_review", reason="vidbee_download_failed")
                    progressed = True
            self.rows = list({row["checkpoint_key"]: row for row in self.rows}.values())
            self._write_outputs()
            rows = pending()
            if not rows or self.stop_requested:
                break
            if connection_failures == len(rows):
                self.logger.warning("VidBee API unavailable; leaving %d tasks pending for the next run", len(rows))
                break
            if not progressed:
                time.sleep(poll_s)
        if rows:
            self.logger.info("VidBee wait ended pending=%d", len(rows))

    def run(self, smoke_url: str | None = None, archive_only: bool = False) -> int:
        previous = self._load_checkpoint()
        self.rows = list(previous.values())
        old_handlers = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
        signal.signal(signal.SIGINT, self._signal)
        signal.signal(signal.SIGTERM, self._signal)
        try:
            browser = BrowserClient(self.config, self.root, self.logger).connect()
            try:
                if smoke_url:
                    identifier = video_id(smoke_url)
                    if not identifier:
                        raise ValueError("--smoke-url must contain /video/<id> or /photo/<id>")
                    self._run_hits(browser, KeywordSpec("__smoke_url__", (), ""), [SearchHit(smoke_url, identifier)], previous)
                else:
                    specs = self._read_keyword_specs(browser)
                    self._set_protected_reference_images(specs)
                    if not specs:
                        self._write_outputs()
                        raise NoKeywords(f"Keyword source has no non-empty keywords: {self.config['keyword_source']}")
                    self._refresh_vidbee_paths()
                    self._archive_orphans = reconcile_archives(self.rows, specs, self.config["downloads_dir"], self.logger)
                    self._archive_active = True
                    previous = {row["checkpoint_key"]: row for row in self.rows}
                    self._write_outputs()
                    if archive_only:
                        self.logger.info("archive-only complete; rows=%d orphan_files=%d", len(self.rows), len(self._archive_orphans))
                        return 0
                    self._rescreen_completed_vidbee_rows()
                    if self.stop_requested:
                        return 0
                    browser.ensure_tiktok_search_login()
                    for spec in specs:
                        if self.stop_requested:
                            break
                        self.logger.info("search keyword=%s reference_images=%d", spec.keyword, len(spec.reference_images))
                        hits = search_keyword(browser, spec.keyword)
                        self.logger.info("keyword=%s hits=%d", spec.keyword, len(hits))
                        self._run_hits(browser, spec, hits, previous)
                    self._wait_for_vidbee_tasks()
            finally:
                browser.close()
        finally:
            self._write_outputs()
            try:
                if not archive_only and cleanup_run_artifacts(self.rows, self.config, self._protected_reference_images, self.logger):
                    self._write_outputs()
            except Exception:
                self.logger.exception("artifact cleanup failed")
            signal.signal(signal.SIGINT, old_handlers[0])
            signal.signal(signal.SIGTERM, old_handlers[1])
        return 0
