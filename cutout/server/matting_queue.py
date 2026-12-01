"""Durable Jianying-only FIFO queue for automatic Factory handoff.

Only one state machine exists here: a verified Factory source-manifest row
travels through Jianying fine matting, the automatic Alpha-quality gate, and
the Factory receipt exporter.
"""
from __future__ import annotations

import copy
import json
import math
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path


JIAN_YING_MODE = "jianying-fine"
_ACTIVE_STATES = {
    "queued", "running", "handoff_pending", "handoff_failed", "handed_off",
    "quality_failed", "failed", "recovery_blocked",
}
_RECOVERY_HISTORY_LIMIT = 4
_RECOVERY_RESUME_ACTIVE_STATES = {
    "queued", "running", "handoff_pending", "handoff_failed", "recovery_blocked",
}
# A duplicate archive is durable history, not a state that may be made
# executable again during queue boot.  The original fields remain in the
# archive snapshot so the matching imported media/job directory can be cleaned
# later only after a separate filesystem maintenance operation.
_ARCHIVED_DUPLICATE_STATUS = "archived_duplicate"
_ARCHIVE_SCHEMA = "videofusion.jianying-queue-duplicate-archive.v1"
_CANONICAL_LIVE_OR_RESULT_STATES = {
    "queued", "running", "handoff_pending", "handoff_failed", "handed_off", "quality_failed",
}
DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY = "direct-open-draft-receipt-v2"
DIRECT_OPEN_DRAFT_RECEIPT_V3_STRATEGY = "direct-open-draft-receipt-v3"
_DIRECT_OPEN_DRAFT_RECEIPT_FAILURE_MARKERS = (
    "JIAN_YING_TIMELINE_SOURCE_UNVERIFIED",
    "JIAN_YING_OPEN_EVENT_TIMELINE_UNVERIFIED",
)
_DIRECT_OPEN_DRAFT_RECEIPT_LEGACY_FAILURE = (
    "JIAN_YING_TIMELINE_ACTION_FAILED:",
    "JIAN_YING_MEDIA_BIN_SOURCE_AMBIGUOUS",
)


def _hex_id(value, length=32):
    return isinstance(value, str) and len(value) == length and re.fullmatch(r"[0-9a-f]+", value) is not None


def _sha256_hex(value):
    """Return whether *value* is a canonical lowercase SHA-256 digest."""
    return _hex_id(value, 64)


def _entry_is_automatic(entry):
    return (
        isinstance(entry, dict)
        and entry.get("automatic_handoff") is True
        and _hex_id(entry.get("handoff_id"), 64)
        and _hex_id(entry.get("source_sha256"), 64)
        and _hex_id(entry.get("source_entry_sha256"), 64)
        and isinstance(entry.get("options"), dict)
        and entry["options"].get("mode") == JIAN_YING_MODE
    )


def _created_at_sort_key(entry, index):
    """Return a stable first-submission ordering for an identity.

    A Factory handoff identity represents one immutable source-manifest row.
    If an older queue file contains duplicate attempts for that identity, the
    original submission remains canonical even after it failed.  New submits
    must report that saved state instead of silently creating another desktop
    import attempt.
    """
    created_at = entry.get("created_at")
    timestamp = float(created_at) if isinstance(created_at, (int, float)) and not isinstance(created_at, bool) else None
    return (timestamp if timestamp is not None and math.isfinite(timestamp) else float("inf"), index)


def _direct_open_draft_receipt_repair_eligible(entry):
    """Whether a failed early import may use the one v2 direct-open repair.

    The v2 strategy changes *how an already opened Jianying timeline is
    evidenced*: it binds the exact media tile to a freshly created active
    draft timeline rather than requiring the installed build to expose a
    timeline clip in AX. It is not a generic retry.
    """
    message = str((entry or {}).get("message") or "")
    repair_count = (entry or {}).get("direct_open_draft_receipt_repair_count", 0)
    exact_failure = (
        any(marker in message for marker in _DIRECT_OPEN_DRAFT_RECEIPT_FAILURE_MARKERS)
        or all(marker in message for marker in _DIRECT_OPEN_DRAFT_RECEIPT_LEGACY_FAILURE)
    )
    return (
        _entry_is_automatic(entry)
        and entry.get("identity") == entry.get("handoff_id")
        and entry.get("status") == "failed"
        and type(repair_count) is int
        and repair_count == 0
        and entry.get("import_strategy_revision") != DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY
        and type(entry.get("progress")) is int
        and 0 <= entry["progress"] <= 5
        and exact_failure
        and not any(entry.get(key) is not None for key in (
            "review", "quality_gate", "result_sha256", "result_path",
        ))
    )


def _direct_open_draft_receipt_v3_repair_eligible(entry):
    """Whether a consumed v2 repair may use one direct-only v3 repair.

    v3 is intentionally narrower than a retry: it only applies to an
    immutable Factory handoff that reached a restart-blocked, pre-matting
    state after its one v2 repair was consumed. It carries no fallback
    import behavior and cannot be armed more than once.
    """
    repair_count = (entry or {}).get("direct_open_draft_receipt_v3_repair_count", 0)
    return (
        _entry_is_automatic(entry)
        and entry.get("identity") == entry.get("handoff_id")
        and entry.get("status") == "recovery_blocked"
        and entry.get("recovery_required") is True
        and entry.get("import_strategy_revision") == DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY
        and entry.get("direct_open_draft_receipt_repair_strategy") == DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY
        and entry.get("direct_open_draft_receipt_repair_count") == 1
        and type(repair_count) is int
        and repair_count == 0
        and type(entry.get("progress")) is int
        and 0 <= entry["progress"] <= 5
        and not any(entry.get(key) is not None for key in (
            "review", "quality_gate", "result_sha256", "result_path",
        ))
    )


def _recovery_resume_eligible(entry):
    """Whether a blocked row still has its one explicit resume available.

    A restart after that bounded resume has already been consumed is historical
    evidence, not runnable work. Treating it as active would hide a later,
    uniquely eligible direct-only repair for the same immutable source.
    """
    resume_count = (entry or {}).get("resume_import_count", 0)
    return (
        _entry_is_automatic(entry)
        and entry.get("status") == "recovery_blocked"
        and entry.get("recovery_required") is True
        and type(resume_count) is int
        and resume_count == 0
    )


def _entry_has_live_or_result_state(entry):
    """Return true only for a record that must block duplicate archiving."""
    return _entry_is_automatic(entry) and entry.get("status") in _CANONICAL_LIVE_OR_RESULT_STATES


def _has_result_or_quality_evidence(entry, job):
    """Return true if an identity has progressed beyond early import failure."""
    if any((entry or {}).get(key) is not None for key in (
        "review", "quality_gate", "result_sha256", "result_path",
    )):
        return True
    return any((job or {}).get(key) is not None for key in (
        "review", "quality_gate", "result_sha256", "result_path",
    ))


def _canonical_identity_entry(entries, handoff_id):
    """Find the one durable row to report for a handoff identity.

    Duplicate history can already exist from the pre-idempotency queue.  We
    never discard that evidence here.  On a later submit, however, we surface
    the only row that can safely make progress before falling back to the
    earliest retained record:

    1. live work or a durable result/hand-off record,
    2. one explicitly resumable recovery-blocked record,
    3. the exact, one-shot direct-only v3 repair,
    4. the exact, one-shot direct-open draft-receipt v2 repair,
    5. the earliest unarchived durable history, then
    6. an archived history record solely to prevent a new duplicate submit.
    """
    candidates = [
        (index, row)
        for index, row in enumerate(entries)
        if _entry_is_automatic(row) and row.get("handoff_id") == handoff_id
    ]
    if not candidates:
        return None
    live_or_result = [pair for pair in candidates if _entry_has_live_or_result_state(pair[1])]
    if live_or_result:
        _, entry = min(live_or_result, key=lambda pair: _created_at_sort_key(pair[1], pair[0]))
        return entry
    resumable = [pair for pair in candidates if _recovery_resume_eligible(pair[1])]
    if resumable:
        _, entry = min(resumable, key=lambda pair: _created_at_sort_key(pair[1], pair[0]))
        return entry
    direct_open_v3_repairable = [
        pair for pair in candidates if _direct_open_draft_receipt_v3_repair_eligible(pair[1])
    ]
    if direct_open_v3_repairable:
        _, entry = min(direct_open_v3_repairable, key=lambda pair: _created_at_sort_key(pair[1], pair[0]))
        return entry
    direct_open_repairable = [
        pair for pair in candidates if _direct_open_draft_receipt_repair_eligible(pair[1])
    ]
    if direct_open_repairable:
        _, entry = min(direct_open_repairable, key=lambda pair: _created_at_sort_key(pair[1], pair[0]))
        return entry
    retained = [pair for pair in candidates if pair[1].get("status") != _ARCHIVED_DUPLICATE_STATUS]
    _, entry = min(retained or candidates, key=lambda pair: _created_at_sort_key(pair[1], pair[0]))
    return entry


def _archive_safe_duplicate_failure(entry, job):
    """Whether one duplicate is inert enough for later disk reclamation.

    This is deliberately stricter than merely testing ``status == failed``.
    A result, a quality decision, a hand-off state, or a job that could still
    be running is never classified as archive-safe.  The archive operation
    only handles old import-stage attempts that stopped before Jianying could
    produce a person result.
    """
    if not _entry_is_automatic(entry) or entry.get("status") not in {"failed", "recovery_blocked"}:
        return False
    if entry.get("status") == "recovery_blocked":
        resume_count = entry.get("resume_import_count", 0)
        if type(resume_count) is not int or resume_count < 1:
            return False
    progress = entry.get("progress")
    if type(progress) is not int or not 0 <= progress <= 5:
        return False
    if any(entry.get(key) is not None for key in ("review", "quality_gate", "result_sha256", "result_path")):
        return False
    if not isinstance(job, dict) or not job:
        return True
    if job.get("media_id") not in {None, entry.get("media_id")}:
        return False
    if job.get("status") not in {"error", "failed", "cancelled", "aborted", "recovery_blocked", None}:
        return False
    return not any(job.get(key) is not None for key in ("result_sha256", "result_path", "quality_gate", "review"))


def _automatic_receipt(entry, job_id, result, gate):
    """Create a non-human receipt only after an immutable Alpha gate passes."""
    source_sha256 = entry.get("source_sha256")
    source_entry_sha256 = entry.get("source_entry_sha256")
    result_sha256 = result.get("result_sha256") if isinstance(result, dict) else None
    frames = gate.get("frames") if isinstance(gate, dict) else None
    transparent_frames = gate.get("transparent_frames") if isinstance(gate, dict) else None
    opaque_frames = gate.get("opaque_frames") if isinstance(gate, dict) else None
    coverage = gate.get("mean_foreground_coverage") if isinstance(gate, dict) else None
    if (
        not _entry_is_automatic(entry)
        or not isinstance(result, dict)
        or result.get("status") != "done"
        or result.get("id") != job_id
        or result.get("media_id") != entry.get("media_id")
        or result.get("media_sha256") != source_sha256
        or not isinstance(gate, dict)
        or gate.get("passed") is not True
        or type(frames) is not int
        or frames <= 0
        or type(transparent_frames) is not int
        or not 0 <= transparent_frames <= frames
        or type(opaque_frames) is not int
        or not 0 <= opaque_frames <= frames
        or isinstance(coverage, bool)
        or not isinstance(coverage, (int, float))
        or not math.isfinite(float(coverage))
        or not 0 < float(coverage) <= 1
        or not _hex_id(job_id)
        or not _hex_id(result_sha256, 64)
    ):
        return None
    alpha_quality = {
        "schema": "videofusion.alpha-quality-gate.v1",
        "status": "passed",
        "passed": True,
        "frames": frames,
        "transparent_frames": transparent_frames,
        "opaque_frames": opaque_frames,
        "mean_foreground_coverage": coverage,
        "source_sha256": source_sha256,
        "result_sha256": result_sha256,
        "person_rgba_sha256": result_sha256,
    }
    return {
        "schema": "videofusion.person-automatic-review.v1",
        "human_review": "NOT_REQUIRED",
        "decision_type": "AUTOMATIC_EXPORT_POLICY",
        "policy_id": "jianying-fine-export-v1",
        "handoff_status": "EXPORT_PENDING",
        "handoff_id": entry["handoff_id"],
        "source_handoff_id": entry["handoff_id"],
        "source_sha256": source_sha256,
        "source_entry_sha256": source_entry_sha256,
        "result_sha256": result_sha256,
        "person_rgba_sha256": result_sha256,
        "video_fusion_job_id": job_id,
        "alpha_quality": alpha_quality,
    }


class MattingQueue:
    """Serialize verified originals through Jianying and one automatic exporter."""

    _SAVE_RETRY_SECONDS = 1.0
    _TRANSIENT_UI_ERROR_PREFIXES = (
        "JIAN_YING_OPEN_EVENT_TIMELINE_UNVERIFIED",
        "JIAN_YING_NAMED_AX_PRESS_TIMEOUT",
        "JIAN_YING_NAMED_AX_PRESS_FAILED",
        "JIAN_YING_MEDIA_BIN_QUERY_FAILED",
        "JIAN_YING_MEDIA_BIN_SOURCE_NOT_VISIBLE",
        "JIAN_YING_ACTIVE_DRAFT_AMBIGUOUS",
        "JIAN_YING_AX_UNRESPONSIVE",
        "JIAN_YING_EXPORT_AX_QUERY_FAILED",
        "JIAN_YING_EXPORT_DIALOG_NOT_OPENED",
        "JIAN_YING_EXPORT_DIALOG_TIMEOUT",
        "JIAN_YING_MATTING_STATE_QUERY_FAILED",
        "JIAN_YING_FINE_OPTION_",
        "JIAN_YING_FINE_MODE_",
        "AXPress ",
        "Command '['osascript'",
        "Command '['swift'",
    )
    _ANY_PROGRESS_TRANSIENT_UI_PREFIXES = (
        "JIAN_YING_AX_UNRESPONSIVE",
        "JIAN_YING_EXPORT_AX_QUERY_FAILED",
        "JIAN_YING_EXPORT_DIALOG_NOT_OPENED",
        "JIAN_YING_EXPORT_DIALOG_TIMEOUT",
        "JIAN_YING_MATTING_STATE_QUERY_FAILED",
        "Command '['osascript'",
        "Command '['swift'",
    )

    def __init__(
        self,
        path: Path,
        run_job,
        jobs: dict,
        jobs_lock: threading.RLock,
        *,
        run_export=None,
        recover=True,
        transient_ui_retries: int = 0,
        transient_ui_retry_delay_s: float = 25.0,
    ):
        self.path = Path(path)
        self.run_job = run_job
        self.run_export = run_export
        self.jobs = jobs
        self.transient_ui_retries = max(0, int(transient_ui_retries))
        self.transient_ui_retry_delay_s = max(0.0, float(transient_ui_retry_delay_s))
        self.jobs_lock = jobs_lock
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.export_wake = threading.Event()
        self.stop = threading.Event()
        self.worker = None
        self.export_worker = None
        self._blocked_entry = None
        self._storage_message = None
        self._recovered = False
        self.entries = self._load() if recover else self._load_preserved_snapshot()
        self._flush_recovery()

    def _load_preserved_snapshot(self):
        data = json.loads(self.path.read_text(encoding="utf-8"))
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list) or any(not isinstance(row, dict) for row in entries):
            raise ValueError("MATTE_QUEUE_INDEX_INVALID")
        return [dict(row) for row in entries]

    @staticmethod
    def _disable_legacy_entry(item):
        """Keep historical data visible but make old execution permanently inert."""
        progress = item.get("progress")
        item.update(
            status="recovery_blocked",
            progress=progress if type(progress) is int else 0,
            legacy_execution_disabled=True,
            message="历史非剪映自动抠像记录已保留，不会执行或进入背景交接",
        )
        return item

    def _reconcile_completed(self, item, job, status):
        gate = job.get("quality_gate") or (job.get("timings") or {}).get("acceptance_gate")
        if isinstance(gate, dict) and gate.get("passed") is False:
            item.update(
                status="quality_failed",
                progress=100,
                quality_gate=gate,
                message="Alpha 质量门禁未通过：" + str(gate.get("reason") or "结果不会进入背景交接"),
            )
            return
        receipt = _automatic_receipt(item, item["job_id"], job, gate)
        if receipt is None:
            item.update(
                status="quality_failed",
                progress=100,
                quality_gate=gate if isinstance(gate, dict) else None,
                message="自动背景交接已阻止：缺少绑定的通过级 Alpha 质检或原片交接凭证",
            )
            return
        if status == "handoff_failed":
            receipt["handoff_status"] = "EXPORT_FAILED"
        item.update(
            status=status if status == "handoff_failed" else "handoff_pending",
            progress=100,
            review=receipt,
            result_sha256=job["result_sha256"],
            quality_gate=gate,
            message=("自动交接失败，保留结果等待重新封装" if status == "handoff_failed"
                     else "剪映导出与 Alpha 质检通过，等待自动背景交接"),
        )

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError("MATTE_QUEUE_INDEX_INVALID")
        restored, seen_entries, seen_jobs = [], set(), set()
        for raw in data["entries"]:
            if not isinstance(raw, dict) or not _hex_id(raw.get("media_id")):
                continue
            item = dict(raw)
            if not _hex_id(item.get("id")) or item["id"] in seen_entries:
                item["id"] = uuid.uuid4().hex
            seen_entries.add(item["id"])
            if not _entry_is_automatic(item):
                restored.append(self._disable_legacy_entry(item))
                self._recovered |= item != raw
                continue
            item["identity"] = item["handoff_id"]
            status = item.get("status")
            if status == _ARCHIVED_DUPLICATE_STATUS:
                # An archive has no runnable job and must survive restart
                # unchanged.  It still participates as historical identity
                # evidence so a later submit cannot manufacture a fresh
                # Jianying import for the same source binding.
                restored.append(item)
                self._recovered |= item != raw
                continue
            if status not in _ACTIVE_STATES:
                restored.append(self._disable_legacy_entry(item))
                self._recovered |= item != raw
                continue
            if type(item.get("attempt")) is not int or item["attempt"] < 0:
                item["attempt"] = 0
            old_job_id = item.get("job_id")
            valid_job_id = _hex_id(old_job_id) and old_job_id not in seen_jobs
            with self.jobs_lock:
                job = dict(self.jobs.get(old_job_id) or {}) if valid_job_id else {}
            same_media = not job or job.get("media_id") == item["media_id"]
            completed = same_media and job.get("status") == "done"
            if completed:
                self._reconcile_completed(item, job, status)
            elif status == "running":
                # A UI click cannot be safely replayed after restart.
                item.update(
                    status="recovery_blocked",
                    recovery_required=True,
                    message="应用重启时剪映作业未完成；为避免重复导入，任务已保留且未重启",
                )
            elif status == "queued" and (
                item.get("recovery_resume_armed") is True
                or item.get("import_panel_repair_armed") is True
                or item.get("direct_open_draft_receipt_repair_armed") is True
                or item.get("direct_open_draft_receipt_v3_repair_armed") is True
            ):
                # An explicit recovery click was persisted, but this process
                # did not claim the job before restarting. Do not turn that
                # one click into an automatic replay during boot.
                item.update(
                    status="recovery_blocked",
                    recovery_required=True,
                    recovery_resume_armed=False,
                    import_panel_repair_armed=False,
                    direct_open_draft_receipt_repair_armed=False,
                    direct_open_draft_receipt_v3_repair_armed=False,
                    message="显式恢复或直开草稿回执修复尚未启动即遇到应用重启；任务已保留且不会自动重新导入",
                )
            elif status == "queued":
                if not valid_job_id or not same_media:
                    item["job_id"] = uuid.uuid4().hex
                self._register_job(item["job_id"], item)
            elif not valid_job_id or not same_media:
                item["job_id"] = None
            if _hex_id(item.get("job_id")):
                seen_jobs.add(item["job_id"])
            self._recovered |= item != raw
            restored.append(item)
        return restored

    def _register_job(self, job_id, entry):
        with self.jobs_lock:
            current = self.jobs.get(job_id)
            if current and current.get("status") == "done":
                return
            self.jobs[job_id] = {
                "id": job_id,
                "kind": "matting",
                "status": "queued",
                "progress": 0,
                "message": "等待剪映智能精细抠像",
                "media_id": entry["media_id"],
                "handoff_id": entry["handoff_id"],
            }

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps({"schema": "videofusion.jianying-queue.v1", "entries": self.entries}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def _flush_recovery(self):
        if not self._recovered:
            return True
        try:
            self._save()
        except OSError:
            self._storage_message = "队列恢复状态写入失败；将自动重试"
            return False
        self._recovered = False
        self._storage_message = None
        return True

    def _transition(self, entry, **changes):
        before = dict(entry)
        entry.update(changes)
        try:
            self._save()
        except Exception:
            entry.clear()
            entry.update(before)
            raise

    def _show_storage_message(self, row):
        if self._storage_message and (self._recovered or row.get("id") == self._blocked_entry):
            row["message"] = self._storage_message
            row["persistence_pending"] = True

    def start(self):
        with self.lock:
            if self.run_export and not (self.export_worker and self.export_worker.is_alive()):
                self.stop.clear()
                self.export_worker = threading.Thread(target=self._work_exports, name="videofusion-handoff-export", daemon=True)
                self.export_worker.start()
                self.export_wake.set()
            if self.worker and self.worker.is_alive():
                return
            self.stop.clear()
            self.worker = threading.Thread(target=self._work, name="videofusion-jianying-queue", daemon=True)
            self.worker.start()
            self.wake.set()

    def enqueue(self, media_id: str, options: dict, *, handoff_id: str | None = None,
                source_sha256: str | None = None, source_entry_sha256: str | None = None,
                manual_retry: bool = False):
        if not _hex_id(media_id) or not _hex_id(handoff_id, 64):
            raise ValueError("MATTE_QUEUE_VERIFIED_HANDOFF_REQUIRED")
        if not _hex_id(source_sha256, 64) or not _hex_id(source_entry_sha256, 64):
            raise ValueError("MATTE_QUEUE_SOURCE_BINDING_REQUIRED")
        if not isinstance(options, dict) or options.get("mode") != JIAN_YING_MODE:
            raise ValueError("MATTE_QUEUE_JIANYING_MODE_REQUIRED")
        with self.lock:
            # A failed Jianying attempt is still the durable record for this
            # exact Factory handoff.  Treating only active states as a
            # duplicate used to create fresh UI imports on every resubmit,
            # which made recovery ambiguous and could repeatedly import the
            # same source into Jianying.  The first verified submission is
            # therefore canonical regardless of its current terminal state,
            # unless the operator explicitly requested a manual retry of a
            # terminal failure.
            existing = _canonical_identity_entry(self.entries, handoff_id)
            if existing:
                binding = (
                    existing.get("media_id"),
                    existing.get("source_sha256"),
                    existing.get("source_entry_sha256"),
                )
                requested_binding = (media_id, source_sha256, source_entry_sha256)
                if binding != requested_binding:
                    raise ValueError("MATTE_QUEUE_IDENTITY_BINDING_CONFLICT")
                if manual_retry is True and existing.get("status") in {
                    "failed", "quality_failed", "recovery_blocked", "handed_off", "handoff_failed",
                }:
                    if not self._flush_recovery():
                        raise OSError("MATTE_QUEUE_RECOVERY_PERSISTENCE_PENDING")
                    snapshot = copy.deepcopy(existing)
                    history = list(existing.get("recovery_attempt_history") or [])
                    history.append({
                        "recorded_at": time.time(),
                        "entry": {
                            key: snapshot.get(key)
                            for key in ("job_id", "status", "progress", "attempt", "message", "created_at")
                            if key in snapshot
                        },
                        "reason": "operator_manual_retry",
                    })
                    new_job_id = uuid.uuid4().hex
                    existing.update({
                        "status": "queued",
                        "job_id": new_job_id,
                        "progress": 0,
                        "message": "已保留上次失败记录；等待剪映智能精细抠像重试",
                        "recovery_attempt_history": history[-10:],
                        "manual_retried_at": time.time(),
                        "recovery_required": False,
                    })
                    try:
                        self._save()
                    except Exception:
                        existing.clear()
                        existing.update(snapshot)
                        raise
                    self._register_job(new_job_id, existing)
                    response = dict(existing)
                    self.start()
                    self.wake.set()
                    return response, True
                return dict(existing), False
            entry = {
                "id": uuid.uuid4().hex,
                "identity": handoff_id,
                "handoff_id": handoff_id,
                "automatic_handoff": True,
                "media_id": media_id,
                "source_sha256": source_sha256,
                "source_entry_sha256": source_entry_sha256,
                "options": {"mode": JIAN_YING_MODE},
                "status": "queued",
                "job_id": uuid.uuid4().hex,
                "progress": 0,
                "attempt": 0,
                "created_at": time.time(),
                "message": "等待剪映智能精细抠像",
            }
            if not self._flush_recovery():
                raise OSError("MATTE_QUEUE_RECOVERY_PERSISTENCE_PENDING")
            self.entries.append(entry)
            try:
                self._save()
            except Exception:
                self.entries.pop()
                raise
            self._register_job(entry["job_id"], entry)
            response = dict(entry)
        self.start()
        self.wake.set()
        return response, True

    def _view(self, item):
        row = dict(item)
        job_id = row.get("job_id")
        with self.jobs_lock:
            job = dict(self.jobs.get(job_id) or {})
        if row.get("status") == "running" and job_id:
            row["progress"] = job.get("progress", row.get("progress", 0))
            row["message"] = job.get("message", row.get("message", "正在处理"))
        if job.get("result_sha256"):
            row.setdefault("result_sha256", job["result_sha256"])
        timing = job.get("timings") or {}
        if isinstance(timing.get("mode"), str):
            row["result_mode"] = timing["mode"]
        if isinstance(timing.get("export_profile_verified"), bool):
            row["export_profile_verified"] = timing["export_profile_verified"]
        if timing.get("source_duration"):
            row["duration"] = timing["source_duration"]
        row["direct_open_draft_receipt_v3_repair_eligible"] = (
            _direct_open_draft_receipt_v3_repair_eligible(row)
        )
        self._show_storage_message(row)
        return row

    def get(self):
        with self.lock:
            return [self._view(item) for item in self.entries]

    def find(self, entry_id: str):
        with self.lock:
            entry = next((row for row in self.entries if row.get("id") == entry_id), None)
            if entry is None:
                return None
            result = self._view(entry)
            if result.get("job_id"):
                with self.jobs_lock:
                    result["job"] = dict(self.jobs.get(result["job_id"]) or {})
            return result

    def archive_duplicate_failures(self, handoff_id, *, canonical_entry_id):
        """Atomically mark inert pre-idempotency duplicates for later cleanup.

        This method intentionally does *not* remove a job directory, imported
        media file, or in-memory job.  It merely writes a durable, complete
        archive record under the queue lock and returns the terminal job ids
        whose artifacts can be reclaimed by a separately authorized storage
        maintainer.  The caller must name the canonical row it inspected; a
        stale or forged choice fails closed rather than archiving the wrong
        identity.
        """
        if not _hex_id(handoff_id, 64) or not _hex_id(canonical_entry_id):
            raise ValueError("MATTE_QUEUE_ARCHIVE_IDENTITY_REQUIRED")
        with self.lock:
            canonical = _canonical_identity_entry(self.entries, handoff_id)
            if canonical is None:
                raise ValueError("MATTE_QUEUE_ARCHIVE_IDENTITY_NOT_FOUND")
            if canonical.get("id") != canonical_entry_id:
                raise ValueError("MATTE_QUEUE_ARCHIVE_CANONICAL_MISMATCH")
            if canonical.get("status") == _ARCHIVED_DUPLICATE_STATUS:
                raise ValueError("MATTE_QUEUE_ARCHIVE_CANONICAL_RETIRED")
            if not self._flush_recovery():
                raise OSError("MATTE_QUEUE_RECOVERY_PERSISTENCE_PENDING")

            with self.jobs_lock:
                jobs_by_id = {str(key): dict(value) for key, value in self.jobs.items() if isinstance(value, dict)}
            candidates = []
            for entry in self.entries:
                if entry is canonical or entry.get("handoff_id") != handoff_id:
                    continue
                job_id = entry.get("job_id")
                job = jobs_by_id.get(str(job_id), {}) if _hex_id(job_id) else {}
                if _archive_safe_duplicate_failure(entry, job):
                    candidates.append((entry, job))
            if not candidates:
                return {
                    "schema": _ARCHIVE_SCHEMA,
                    "handoff_id": handoff_id,
                    "canonical_entry_id": canonical_entry_id,
                    "archived_entry_ids": [],
                    "archive_safe_job_ids": [],
                }

            before = copy.deepcopy(self.entries)
            archived_at = time.time()
            archived_entry_ids, safe_job_ids = [], []
            for entry, _job in candidates:
                snapshot = copy.deepcopy(entry)
                job_id = snapshot.get("job_id")
                if _hex_id(job_id):
                    safe_job_ids.append(job_id)
                core = {
                    key: snapshot[key]
                    for key in (
                        "id", "identity", "handoff_id", "automatic_handoff", "media_id", "source_sha256",
                        "source_entry_sha256", "options", "created_at", "attempt", "progress",
                    )
                    if key in snapshot
                }
                entry.clear()
                entry.update({
                    **core,
                    "status": _ARCHIVED_DUPLICATE_STATUS,
                    "archive": {
                        "schema": _ARCHIVE_SCHEMA,
                        "archived_at": archived_at,
                        "reason": "pre_idempotency_duplicate_import_failure",
                        "canonical_entry_id": canonical_entry_id,
                        "archive_safe_job_id": job_id if _hex_id(job_id) else None,
                        "original_entry": snapshot,
                    },
                })
                archived_entry_ids.append(snapshot["id"])
            try:
                self._save()
            except Exception:
                self.entries[:] = before
                raise
            return {
                "schema": _ARCHIVE_SCHEMA,
                "handoff_id": handoff_id,
                "canonical_entry_id": canonical_entry_id,
                "archived_entry_ids": archived_entry_ids,
                "archive_safe_job_ids": safe_job_ids,
            }

    def retry_export(self, entry_id, job_id):
        with self.lock:
            entry = next((row for row in self.entries if row.get("id") == entry_id), None)
            review = (entry or {}).get("review") or {}
            if (
                not entry
                or not _entry_is_automatic(entry)
                or entry.get("status") != "handoff_failed"
                or entry.get("job_id") != job_id
                or review.get("handoff_status") != "EXPORT_FAILED"
                or not self.run_export
            ):
                raise ValueError("当前人像没有可重试的自动交接。")
            if not self._flush_recovery():
                raise OSError("MATTE_QUEUE_RECOVERY_PERSISTENCE_PENDING")
            self._transition(
                entry,
                status="handoff_pending",
                review={**review, "handoff_status": "EXPORT_PENDING"},
                message="自动交接失败，等待重新封装",
            )
            response = self._view(entry)
        self.start()
        self.export_wake.set()
        return response

    @staticmethod
    def _recovery_attempt_snapshot(entry, job):
        """Preserve bounded evidence before an operator resumes an import.

        The record retains the interrupted state needed for diagnosis, rather
        than raw media paths, frames, or an unbounded copy of the job payload.
        """
        entry_evidence = {
            key: entry[key]
            for key in (
                "job_id", "status", "progress", "attempt", "message",
                "created_at", "recovery_required", "result_sha256",
            )
            if key in entry
        }
        job_evidence = {
            key: job[key]
            for key in ("id", "status", "progress", "message", "media_id", "handoff_id")
            if key in job
        }
        return {
            "recorded_at": time.time(),
            "entry": entry_evidence,
            "job": job_evidence,
            "reason": "operator_explicit_resume_import",
        }

    def resume_import(self, entry_id, job_id, *, automated_handoff):
        """Queue one explicit, post-inspection re-import of an interrupted job.

        Service startup never calls this method. The operator must submit the
        exact saved entry/job pair and attest to the automatic Factory handoff.
        A new job id prevents any late result from the interrupted attempt
        being confused with the resumed attempt.
        """
        if not _hex_id(entry_id) or not _hex_id(job_id) or automated_handoff is not True:
            raise ValueError("MATTE_QUEUE_RECOVERY_EXPLICIT_HANDOFF_REQUIRED")
        with self.lock:
            entry = next((row for row in self.entries if row.get("id") == entry_id), None)
            if (
                not entry
                or not _entry_is_automatic(entry)
                or entry.get("status") != "recovery_blocked"
                or entry.get("recovery_required") is not True
                or entry.get("job_id") != job_id
            ):
                raise ValueError("MATTE_QUEUE_RECOVERY_ENTRY_NOT_RESUMABLE")
            resume_count = entry.get("resume_import_count", 0)
            if type(resume_count) is not int or resume_count != 0:
                # A second click must never become a loop of duplicate
                # Jianying imports after another interrupted start.
                raise ValueError("MATTE_QUEUE_RECOVERY_RETRY_LIMIT_REACHED")
            duplicate = next((row for row in self.entries
                              if row is not entry
                              and row.get("identity") == entry.get("identity")
                              and _entry_is_automatic(row)
                              and row.get("status") in _RECOVERY_RESUME_ACTIVE_STATES), None)
            if duplicate is not None:
                raise ValueError("MATTE_QUEUE_RECOVERY_ACTIVE_IDENTITY_EXISTS")
            if not self._flush_recovery():
                raise OSError("MATTE_QUEUE_RECOVERY_PERSISTENCE_PENDING")
            with self.jobs_lock:
                old_job = dict(self.jobs.get(job_id) or {})
                new_job_id = uuid.uuid4().hex
                while new_job_id in self.jobs:
                    new_job_id = uuid.uuid4().hex
            previous_history = entry.get("recovery_attempt_history")
            history = [dict(item) for item in previous_history[-_RECOVERY_HISTORY_LIMIT:]
                       if isinstance(item, dict)] if isinstance(previous_history, list) else []
            history.append(self._recovery_attempt_snapshot(entry, old_job))
            history = history[-_RECOVERY_HISTORY_LIMIT:]
            self._transition(
                entry,
                job_id=new_job_id,
                status="queued",
                progress=0,
                recovery_required=False,
                recovery_resume_armed=True,
                resume_import_count=resume_count + 1,
                recovery_attempt_history=history,
                resumed_at=time.time(),
                message="已由操作员确认重新导入剪映；等待唯一一次恢复执行",
            )
            self._register_job(new_job_id, entry)
            response = self._view(entry)
        self.start()
        self.wake.set()
        return response

    def retry_import_via_direct_open_draft_receipt(
        self,
        entry_id,
        job_id,
        *,
        automated_handoff,
        strategy_revision,
    ):
        """Apply one source-code-versioned direct-open evidence repair.

        This replaces neither generic restart recovery nor the named
        Import-panel repair. The entry remains the same immutable Factory
        handoff; only its job id changes after a bounded snapshot of the prior
        early-failure evidence has been persisted.
        """
        if (
            not _hex_id(entry_id)
            or not _hex_id(job_id)
            or automated_handoff is not True
            or strategy_revision != DIRECT_OPEN_DRAFT_RECEIPT_STRATEGY
        ):
            raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_ATTESTATION_REQUIRED")
        with self.lock:
            entry = next((row for row in self.entries if row.get("id") == entry_id), None)
            if (
                not entry
                or entry.get("job_id") != job_id
                or not _direct_open_draft_receipt_repair_eligible(entry)
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_NOT_ELIGIBLE")
            peers = [
                row for row in self.entries
                if _entry_is_automatic(row) and row.get("identity") == entry.get("identity")
            ]
            binding = (
                entry.get("media_id"), entry.get("source_sha256"), entry.get("source_entry_sha256"),
            )
            if any(
                (row.get("media_id"), row.get("source_sha256"), row.get("source_entry_sha256")) != binding
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_BINDING_CONFLICT")
            if any(
                row is not entry
                and (_entry_has_live_or_result_state(row) or _recovery_resume_eligible(row))
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_ACTIVE_IDENTITY_EXISTS")
            with self.jobs_lock:
                peer_jobs = {
                    str(row.get("id")): dict(self.jobs.get(row.get("job_id")) or {})
                    for row in peers
                }
            if any(
                row is not entry
                and peer_jobs.get(str(row.get("id")), {}).get("status") in {"queued", "running", "done"}
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_ACTIVE_IDENTITY_EXISTS")
            if any(
                _has_result_or_quality_evidence(row, peer_jobs.get(str(row.get("id")), {}))
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_RESULT_EVIDENCE_EXISTS")
            current = _canonical_identity_entry(self.entries, entry["handoff_id"])
            if current is not entry:
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_CANONICAL_MISMATCH")
            old_job = peer_jobs.get(str(entry.get("id")), {})
            if old_job.get("status") not in {
                None, "error", "failed", "cancelled", "aborted", "recovery_blocked",
            }:
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_ACTIVE_JOB_EXISTS")
            if not self._flush_recovery():
                raise OSError("MATTE_QUEUE_RECOVERY_PERSISTENCE_PENDING")
            with self.jobs_lock:
                new_job_id = uuid.uuid4().hex
                while new_job_id in self.jobs:
                    new_job_id = uuid.uuid4().hex
            history = entry.get("recovery_attempt_history")
            history = [dict(item) for item in history[-_RECOVERY_HISTORY_LIMIT:]
                       if isinstance(item, dict)] if isinstance(history, list) else []
            evidence = self._recovery_attempt_snapshot(entry, old_job)
            evidence.update({
                "reason": "operator_explicit_direct_open_draft_receipt_repair",
                "strategy_revision": strategy_revision,
            })
            history.append(evidence)
            resume_count = entry.get("resume_import_count", 0)
            if type(resume_count) is not int or resume_count < 0:
                resume_count = 0
            self._transition(
                entry,
                job_id=new_job_id,
                status="queued",
                progress=0,
                recovery_required=False,
                recovery_resume_armed=False,
                import_panel_repair_armed=False,
                direct_open_draft_receipt_repair_armed=True,
                direct_open_draft_receipt_repair_count=1,
                direct_open_draft_receipt_repair_strategy=strategy_revision,
                import_strategy_revision=strategy_revision,
                # Do not leave a generic resume token usable if this explicit
                # repair is interrupted before its worker claims the job.
                resume_import_count=max(1, resume_count),
                recovery_attempt_history=history[-_RECOVERY_HISTORY_LIMIT:],
                repaired_at=time.time(),
                message="已确认使用剪映直开草稿回执修复；等待唯一一次新策略执行",
            )
            self._register_job(new_job_id, entry)
            response = self._view(entry)
        self.start()
        self.wake.set()
        return response

    def retry_import_via_direct_open_draft_receipt_v3(
        self,
        entry_id,
        job_id,
        *,
        automated_handoff,
        strategy_revision,
    ):
        """Apply the one permitted direct-only repair after consumed v2 work.

        v3 intentionally reuses neither generic resume nor any legacy
        import-panel route. It preserves the original immutable binding and
        snapshots the prior v2 interruption before issuing one fresh job id.
        """
        if (
            not _hex_id(entry_id)
            or not _hex_id(job_id)
            or automated_handoff is not True
            or strategy_revision != DIRECT_OPEN_DRAFT_RECEIPT_V3_STRATEGY
        ):
            raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_ATTESTATION_REQUIRED")
        with self.lock:
            entry = next((row for row in self.entries if row.get("id") == entry_id), None)
            if (
                not entry
                or entry.get("job_id") != job_id
                or not _direct_open_draft_receipt_v3_repair_eligible(entry)
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_NOT_ELIGIBLE")
            peers = [
                row for row in self.entries
                if _entry_is_automatic(row) and row.get("identity") == entry.get("identity")
            ]
            binding = (
                entry.get("media_id"), entry.get("source_sha256"), entry.get("source_entry_sha256"),
            )
            if any(
                (row.get("media_id"), row.get("source_sha256"), row.get("source_entry_sha256")) != binding
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_BINDING_CONFLICT")
            if any(
                row is not entry
                and (_entry_has_live_or_result_state(row) or _recovery_resume_eligible(row))
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_ACTIVE_IDENTITY_EXISTS")
            with self.jobs_lock:
                peer_jobs = {
                    str(row.get("id")): dict(self.jobs.get(row.get("job_id")) or {})
                    for row in peers
                }
            if any(
                row is not entry
                and peer_jobs.get(str(row.get("id")), {}).get("status") in {"queued", "running", "done"}
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_ACTIVE_IDENTITY_EXISTS")
            if any(
                _has_result_or_quality_evidence(row, peer_jobs.get(str(row.get("id")), {}))
                for row in peers
            ):
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_RESULT_EVIDENCE_EXISTS")
            current = _canonical_identity_entry(self.entries, entry["handoff_id"])
            if current is not entry:
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_CANONICAL_MISMATCH")
            old_job = peer_jobs.get(str(entry.get("id")), {})
            if old_job.get("status") not in {
                None, "error", "failed", "cancelled", "aborted", "recovery_blocked",
            }:
                raise ValueError("MATTE_QUEUE_DIRECT_OPEN_DRAFT_RECEIPT_V3_ACTIVE_JOB_EXISTS")
            if not self._flush_recovery():
                raise OSError("MATTE_QUEUE_RECOVERY_PERSISTENCE_PENDING")
            with self.jobs_lock:
                new_job_id = uuid.uuid4().hex
                while new_job_id in self.jobs:
                    new_job_id = uuid.uuid4().hex
            history = entry.get("recovery_attempt_history")
            history = [dict(item) for item in history[-_RECOVERY_HISTORY_LIMIT:]
                       if isinstance(item, dict)] if isinstance(history, list) else []
            evidence = self._recovery_attempt_snapshot(entry, old_job)
            evidence.update({
                "reason": "operator_explicit_direct_open_draft_receipt_v3_repair",
                "strategy_revision": strategy_revision,
            })
            history.append(evidence)
            resume_count = entry.get("resume_import_count", 0)
            if type(resume_count) is not int or resume_count < 0:
                resume_count = 0
            self._transition(
                entry,
                job_id=new_job_id,
                status="queued",
                progress=0,
                recovery_required=False,
                recovery_resume_armed=False,
                import_panel_repair_armed=False,
                direct_open_draft_receipt_repair_armed=False,
                direct_open_draft_receipt_v3_repair_armed=True,
                direct_open_draft_receipt_v3_repair_count=1,
                direct_open_draft_receipt_v3_repair_strategy=strategy_revision,
                import_strategy_revision=strategy_revision,
                resume_import_count=max(1, resume_count),
                recovery_attempt_history=history[-_RECOVERY_HISTORY_LIMIT:],
                repaired_at=time.time(),
                message="已确认使用剪映直开草稿回执 v3 修复；等待唯一一次直接导入执行",
            )
            self._register_job(new_job_id, entry)
            response = self._view(entry)
        self.start()
        self.wake.set()
        return response

    def _finished_export(self, entry, review, result):
        """Validate the exporter result before claiming Factory received it."""
        if not isinstance(result, dict):
            return None, "交接导出未返回受验证票据；已保留结果"
        packet_path = result.get("packet_path")
        exported = result.get("review")
        required = {
            "schema": "videofusion.person-automatic-review.v1",
            "status": "READY",
            "human_review": "NOT_REQUIRED",
            "decision_type": "AUTOMATIC_EXPORT_POLICY",
            "policy_id": "jianying-fine-export-v1",
            "handoff_status": "EXPORTED",
            "handoff_id": entry["handoff_id"],
            "source_handoff_id": entry["handoff_id"],
            "source_sha256": entry["source_sha256"],
            "source_entry_sha256": entry["source_entry_sha256"],
            "result_sha256": review["result_sha256"],
            "person_rgba_sha256": review["result_sha256"],
            "video_fusion_job_id": entry["job_id"],
        }
        if not isinstance(packet_path, str) or not packet_path or not isinstance(exported, dict):
            return None, "交接导出未返回受验证票据；已保留结果"
        if any(exported.get(key) != value for key, value in required.items()):
            return None, "自动交接票据绑定不完整；已保留结果"
        exported_aq = exported.get("alpha_quality")
        review_aq = review.get("alpha_quality")
        allowed_extra_aq_keys = {"person_rgb_sha256", "person_alpha_sha256"}
        if (
            not isinstance(exported_aq, dict)
            or not isinstance(review_aq, dict)
            or any(exported_aq.get(k) != v for k, v in review_aq.items())
            or not set(exported_aq.keys()).issubset(set(review_aq.keys()) | allowed_extra_aq_keys)
            or any(
                k in allowed_extra_aq_keys and k not in review_aq and not _sha256_hex(exported_aq.get(k))
                for k in exported_aq
            )
        ):
            return None, "自动交接票据 Alpha 质量证据不一致；已保留结果"
        return {**review, **exported, "packet_path": packet_path}, "已自动交接背景生产"

    def _work_exports(self):
        while not self.stop.is_set():
            self.export_wake.wait()
            self.export_wake.clear()
            while not self.stop.is_set():
                with self.lock:
                    entry = next((row for row in self.entries
                                  if row.get("status") == "handoff_pending"
                                  and _entry_is_automatic(row)
                                  and (row.get("review") or {}).get("handoff_status") == "EXPORT_PENDING"), None)
                    if entry is None:
                        break
                    review = dict(entry["review"])
                    job_id = entry.get("job_id")
                    with self.jobs_lock:
                        job = dict(self.jobs.get(job_id) or {})
                try:
                    exported = self.run_export(review, job)
                    result, message = self._finished_export(entry, review, exported)
                except Exception as exc:
                    result = None
                    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
                        raw_err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, (bytes, bytearray)) else str(exc.stderr)
                        tail = raw_err.strip().splitlines()[-1] if raw_err.strip() else ""
                        detail = f"CalledProcessError: {tail}" if tail else type(exc).__name__
                    else:
                        detail = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                    message = "自动背景交接失败（" + detail[:160] + "）；已保留结果"
                if result is None:
                    result = {**review, "handoff_status": "EXPORT_FAILED"}
                    target_status = "handoff_failed"
                else:
                    target_status = "handed_off"
                while not self.stop.is_set():
                    with self.lock:
                        if (entry.get("status") != "handoff_pending"
                                or entry.get("job_id") != job_id
                                or entry.get("review") != review):
                            break
                        try:
                            self._transition(entry, status=target_status, review=result, message=message)
                        except OSError:
                            pass
                        else:
                            break
                    self.stop.wait(self._SAVE_RETRY_SECONDS)

    def _work(self):
        while not self.stop.is_set():
            self.wake.wait()
            self.wake.clear()
            while not self.stop.is_set():
                with self.lock:
                    if not self._flush_recovery():
                        entry = None
                    else:
                        ready = [row for row in self.entries
                                 if row.get("status") == "queued" and _entry_is_automatic(row)]
                        entry = min(ready, key=lambda row: row.get("created_at", 0)) if ready else None
                        if entry is not None:
                            try:
                                self._transition(
                                    entry,
                                    status="running",
                                    progress=0,
                                    attempt=entry["attempt"] + 1,
                                    recovery_resume_armed=False,
                                    import_panel_repair_armed=False,
                                    direct_open_draft_receipt_v3_repair_armed=False,
                                    message="正在启动剪映智能精细抠像",
                                )
                            except OSError:
                                self._blocked_entry = entry["id"]
                                self._storage_message = "队列启动状态写入失败；将自动重试，尚未启动抠像"
                                entry = None
                            else:
                                self._blocked_entry = self._storage_message = None
                if entry is None:
                    break
                job_id = entry["job_id"]
                failure = None
                try:
                    self.run_job(job_id, entry["media_id"], dict(entry["options"]))
                except Exception as exc:
                    failure = str(exc)[:300] or type(exc).__name__
                with self.jobs_lock:
                    result = dict(self.jobs.get(job_id) or {})
                if result.get("status") == "done":
                    gate = result.get("quality_gate") or (result.get("timings") or {}).get("acceptance_gate")
                    receipt = _automatic_receipt(entry, job_id, result, gate)
                    if receipt is None:
                        changes = {
                            "status": "quality_failed",
                            "progress": 100,
                            "quality_gate": gate if isinstance(gate, dict) else None,
                            "message": "Alpha 质量门禁未通过或自动交接证据不完整；结果不会进入背景交接",
                        }
                    else:
                        changes = {
                            "status": "handoff_pending",
                            "progress": 100,
                            "quality_gate": gate,
                            "review": receipt,
                            "result_sha256": result["result_sha256"],
                            "message": "剪映导出与 Alpha 质检通过，等待自动背景交接",
                        }
                else:
                    err_msg = failure or result.get("message") or "剪映智能精细抠像失败"
                    prog = int(result.get("progress") or 0)
                    retry_count = int(entry.get("transient_ui_retry_count") or 0)
                    is_transient_pre_matting = (
                        self.transient_ui_retries > 0
                        and retry_count < self.transient_ui_retries
                        and (
                            (prog <= 10 and any(err_msg.startswith(prefix) for prefix in self._TRANSIENT_UI_ERROR_PREFIXES))
                            or any(err_msg.startswith(prefix) for prefix in self._ANY_PROGRESS_TRANSIENT_UI_PREFIXES)
                        )
                    )
                    if is_transient_pre_matting and not self.stop.is_set():
                        next_retry = retry_count + 1
                        if self.transient_ui_retry_delay_s > 0:
                            self.stop.wait(self.transient_ui_retry_delay_s)
                        if not self.stop.is_set():
                            with self.jobs_lock:
                                new_job_id = uuid.uuid4().hex
                                while new_job_id in self.jobs:
                                    new_job_id = uuid.uuid4().hex
                            changes = {
                                "status": "queued",
                                "progress": 0,
                                "job_id": new_job_id,
                                "transient_ui_retry_count": next_retry,
                                "message": f"瞬时 UI 冲突，已自动排队第 {next_retry}/{self.transient_ui_retries} 次重试（{err_msg[:80]}）",
                            }
                            with self.lock:
                                self._register_job(new_job_id, entry)
                        else:
                            changes = {
                                "status": "failed",
                                "progress": prog,
                                "message": err_msg,
                            }
                    else:
                        changes = {
                            "status": "failed",
                            "progress": prog,
                            "message": err_msg,
                        }
                while not self.stop.is_set():
                    with self.lock:
                        try:
                            self._transition(entry, **changes)
                        except OSError:
                            self._blocked_entry = entry["id"]
                            self._storage_message = "抠像结果状态写入失败；将自动重试保存"
                        else:
                            self._blocked_entry = self._storage_message = None
                            break
                    self.stop.wait(self._SAVE_RETRY_SECONDS)
                if entry.get("status") == "queued":
                    self.wake.set()
                elif entry.get("status") == "handoff_pending":
                    self.start()
                    self.export_wake.set()

    def shutdown(self):
        with self.lock:
            self.stop.set()
            self.wake.set()
            self.export_wake.set()
