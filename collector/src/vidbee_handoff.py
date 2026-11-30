from __future__ import annotations

import json
import sqlite3
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


DEFAULT_DESCRIPTOR_PATH = Path.home() / "Library" / "Application Support" / "VidBee" / "automation.json"
JsonRequester = Callable[[str, str, dict[str, Any] | None, str | None, float], dict[str, Any]]


class VidBeeApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class VidBeeTask:
    task_id: str
    status: str
    file_path: str = ""
    sha256: str = ""
    error: str = ""


@dataclass(frozen=True)
class VidBeeHandoffResult:
    submitted: bool
    reason: str
    task: VidBeeTask | None = None


@dataclass(frozen=True)
class VidBeeTaskLookup:
    found: bool
    reason: str
    task: VidBeeTask | None = None


def _valid_http_url(value: object) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip() or any(char.isspace() for char in value):
        return None
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return value


def _request_json(url: str, method: str, payload: dict[str, Any] | None, token: str | None, timeout_s: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise VidBeeApiError(f"http_{exc.code}") from exc
    except urllib.error.URLError as exc:
        raise VidBeeApiError("connection_failed") from exc
    except OSError as exc:
        raise VidBeeApiError("connection_failed") from exc
    try:
        decoded = json.loads(body)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise VidBeeApiError("invalid_response") from exc
    if not isinstance(decoded, dict):
        raise VidBeeApiError("invalid_response")
    return decoded

# A. At module level in src/vidbee_handoff.py, replace _task_from_value() in full.

def _task_from_value(value: object) -> VidBeeTask | None:
    if not isinstance(value, dict):
        return None

    def text(item: object) -> str:
        return item.strip() if isinstance(item, str) else ""

    task_id = text(value.get("id"))
    status = text(value.get("status")).casefold()
    if not task_id:
        return None
    output = value.get("output") if isinstance(value.get("output"), dict) else {}
    last_error = value.get("lastError") if isinstance(value.get("lastError"), dict) else {}
    error = text(last_error.get("rawMessage") or last_error.get("category") or value.get("statusReason"))
    return VidBeeTask(
        task_id=task_id,
        status=status,
        file_path=text(output.get("filePath")),
        sha256=text(output.get("sha256")),
        error=error,
    )


class VidBeeClient:
    """Small client for VidBee's local, loopback-only Automation API."""

    def __init__(self, descriptor_path: str | Path | None = None, timeout_s: float = 15, requester: JsonRequester | None = None):
        self.descriptor_path = Path(descriptor_path).expanduser() if descriptor_path else DEFAULT_DESCRIPTOR_PATH
        self.timeout_s = max(1.0, float(timeout_s))
        self.requester = requester or _request_json
        self._endpoint: str | None = None
        self._token = ""
        self._token_expires_at = 0

    def _api_endpoint(self) -> str:
        if self._endpoint:
            return self._endpoint
        try:
            descriptor = json.loads(self.descriptor_path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise VidBeeApiError("descriptor_missing") from exc
        if not isinstance(descriptor, dict) or descriptor.get("host") != "127.0.0.1":
            raise VidBeeApiError("descriptor_invalid")
        try:
            port = int(descriptor.get("port", 0))
        except (TypeError, ValueError) as exc:
            raise VidBeeApiError("descriptor_invalid") from exc
        if not 1 <= port <= 65535:
            raise VidBeeApiError("descriptor_invalid")
        self._endpoint = f"http://127.0.0.1:{port}/automation/v1"
        return self._endpoint

    def _call(self, path: str, method: str, payload: dict[str, Any] | None = None, token: str | None = None) -> dict[str, Any]:
        return self.requester(f"{self._api_endpoint()}{path}", method, payload, token, self.timeout_s)

    def _local_task(self, task_id: str = "", group_key: str = "") -> VidBeeTask | None:
        """Read completed task metadata when VidBee is closed.

        VidBee's loopback API is authoritative while it is running. Its local
        SQLite task journal is only a recovery fallback for already-finished
        tasks, so a stopped VidBee process cannot strand a file that is already
        present in this project's downloads directory.
        """
        database = self.descriptor_path.parent / "vidbee.db"
        if not database.is_file() or (not task_id and not group_key):
            return None
        clauses = []
        values: list[str] = []
        if task_id:
            clauses.append("id = ?")
            values.append(task_id)
        else:
            clauses.append("group_key = ?")
            values.append(group_key)
        query = (
            "SELECT id, status, status_reason, output_json, last_error_json "
            "FROM tasks WHERE " + " AND ".join(clauses) + " ORDER BY updated_at DESC LIMIT 1"
        )
        try:
            with sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=0.5) as connection:
                record = connection.execute(query, values).fetchone()
        except (OSError, sqlite3.Error):
            return None
        if not record:
            return None
        output: dict[str, Any] = {}
        error: dict[str, Any] = {}
        try:
            if record[3]:
                decoded = json.loads(record[3])
                if isinstance(decoded, dict):
                    output = decoded
            if record[4]:
                decoded = json.loads(record[4])
                if isinstance(decoded, dict):
                    error = decoded
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return _task_from_value({
            "id": record[0],
            "status": record[1],
            "statusReason": record[2],
            "output": output,
            "lastError": error,
        })

    def _health(self) -> None:
        payload = self._call("/health", "GET")
        if payload.get("ok") is not True:
            raise VidBeeApiError("health_failed")

    def _handshake(self) -> None:
        payload = self._call("/handshake", "POST", {})
        token = payload.get("token")
        if not isinstance(token, str) or not token:
            raise VidBeeApiError("handshake_failed")
        self._token = token
        try:
            self._token_expires_at = int(payload.get("expiresAt", 0))
        except (TypeError, ValueError):
            self._token_expires_at = 0

    def _authorized(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        now_ms = int(time.time() * 1000)
        if not self._token or self._token_expires_at <= now_ms + 5_000:
            self._handshake()
        try:
            return self._call(path, "POST", payload, self._token)
        except VidBeeApiError as exc:
            if str(exc) != "http_401":
                raise
        self._token = ""
        self._token_expires_at = 0
        self._handshake()
        return self._call(path, "POST", payload, self._token)

    def _existing_task(self, group_key: str) -> VidBeeTask | None:
        try:
            payload = self._authorized("/list", {"groupKey": group_key, "limit": 10})
            records = payload.get("tasks")
            if not isinstance(records, list):
                raise VidBeeApiError("invalid_response")
            for record in records:
                task = _task_from_value(record.get("task") if isinstance(record, dict) else None)
                if task is not None:
                    return task
        except VidBeeApiError:
            return self._local_task(group_key=group_key)
        return None

    def queue_download(
        self,
        video_url: object,
        video_id: object,
        downloads_dir: str | Path,
        quality_format: str,
        container_format: str,
        max_attempts: int,
        title: str = "",
    ) -> VidBeeHandoffResult:
        url = _valid_http_url(video_url)
        identifier = str(video_id).strip()
        if url is None or not identifier:
            return VidBeeHandoffResult(False, "invalid_url_or_video_id")
        try:
            self._health()
            group_key = f"tiktok-auto:{identifier}"
            existing = self._existing_task(group_key)
            if existing is not None:
                # Refresh the same completed task, even if its old path is nonempty.
                # submitted=True means handoff to an existing task, NOT file success.
                if existing.status == "completed":
                    lookup = self.lookup_task(existing.task_id)
                    if not lookup.found or lookup.task is None:
                        return VidBeeHandoffResult(False, "existing_task_lookup_failed", existing)
                    if lookup.task.task_id != existing.task_id:
                        return VidBeeHandoffResult(False, "existing_task_identity_mismatch", existing)
                    existing = lookup.task
                return VidBeeHandoffResult(True, "existing_task", existing)
            payload = {
                "input": {
                    "url": url,
                    "kind": "video",
                    "title": title,
                    "options": {
                        "type": "video",
                        "format": quality_format,
                        "customDownloadPath": str(Path(downloads_dir).resolve()),
                        "containerFormat": container_format,
                        "origin": "tiktok_auto",
                    },
                },
                "groupKey": group_key,
                "maxAttempts": max(1, int(max_attempts)),
            }
            response = self._authorized("/add", payload)
            task_id = str(response.get("id", "")).strip()
            if not task_id:
                raise VidBeeApiError("invalid_response")
            return VidBeeHandoffResult(True, "queued", VidBeeTask(task_id, "queued"))
        except VidBeeApiError as exc:
            return VidBeeHandoffResult(False, f"vidbee_{exc}")

    def lookup_task(self, task_id: object) -> VidBeeTaskLookup:
        identifier = str(task_id).strip()
        if not identifier:
            return VidBeeTaskLookup(False, "invalid_task_id")
        try:
            self._health()
            payload = self._authorized("/get", {"id": identifier})
        except VidBeeApiError as exc:
            local = self._local_task(task_id=identifier)
            if local is not None:
                return VidBeeTaskLookup(True, "local_db", local)
            return VidBeeTaskLookup(False, f"vidbee_{exc}")
        task = _task_from_value(payload.get("task"))
        if task is None:
            return VidBeeTaskLookup(False, "task_not_found")
        return VidBeeTaskLookup(True, "ok", task)
