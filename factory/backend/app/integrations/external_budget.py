"""Reserve authorized paid calls, preserving unknown requests across approvals."""
import hashlib
import json
import os
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

from app.history_retirement import require_execution
from app.integrations.file_lock import lock_file
from app.integrations.collection_identity import identity_for

CLOUD_POLICY_FILENAME = "configured-cloud-apis.json"
CLOUD_LEDGER_DIRECTORY = "_cloud-api"


class ExternalBudgetExceeded(RuntimeError):
    pass


def configured_cloud_api_policy(storage_root, family, *, collector=False):
    """The local operator's policy covers the model API stages only."""
    scope = "background" if family == "prompt" else "collector" if collector and family == "vision" else None
    if scope is None:
        return None
    storage = Path(storage_root).resolve()
    policy = storage / "external_budget" / CLOUD_LEDGER_DIRECTORY / CLOUD_POLICY_FILENAME
    managed_config = storage / "model-config" / f"{scope}.json"
    # Worker setup validates the saved model configuration before starting.
    if managed_config.is_file() and policy.is_file():
        return policy
    return None


def request_ledgers(storage_root, family):
    directory = Path(storage_root).resolve() / "external_budget"
    for path in directory.glob("*.json"):
        if path.name not in {"active.json", "collector-vision.json"}:
            yield path
    if family in {"vision", "prompt"}:
        yield from (directory / CLOUD_LEDGER_DIRECTORY / family).glob("*.json")


def _family_task_ids(approved, family):
    """Optional stage-specific scope; absent families retain the original scope."""
    scopes = approved.get("task_ids_by_family", {})
    if not isinstance(scopes, dict) or any(
            key not in approved.get("limits", {}) or not isinstance(values, list)
            or any(not isinstance(value, str) or not value for value in values)
            for key, values in scopes.items()):
        raise ExternalBudgetExceeded("EXTERNAL_AUTHORIZATION_REQUIRED")
    return scopes.get(family, approved.get("task_ids"))


def _authorization_path(directory, family, collector):
    policy = configured_cloud_api_policy(directory.parent, family, collector=collector)
    if policy is not None:
        return policy
    path = directory / "collector-vision.json"
    return path if collector and family == "vision" and path.is_file() else directory / "active.json"


def authorization_status(storage_root, family, task_id=None, *, collector=False):
    directory = Path(storage_root).resolve() / "external_budget"
    result = {"ready": False, "status": "WAITING_MANUAL", "family": family, "task_id": task_id,
        "error_code": "EXTERNAL_AUTHORIZATION_REQUIRED", "paid_requests_submitted": 0,
        "message": "缺少当前采集费用授权；配置 API Key 不等于授权付费。已完成指标和历史结果保留，不会重交请求。"}
    try:
        authorization = _authorization_path(directory, family, collector)
        raw = authorization.read_bytes()
        approved = json.loads(raw)
        result["sha256"] = hashlib.sha256(raw).hexdigest()
        limits = approved.get("limits", {})
        if (approved.get("status") != "APPROVED" or not isinstance(approved.get("id"), str) or not approved["id"]
                or not isinstance(limits, dict) or family not in limits):
            return result
        if (approved.get("scope") == "COLLECTOR_PRODUCT_AND_SEMANTIC_ANALYSIS_ONLY"
                and not (collector and family == "vision")):
            return result
        tasks = _family_task_ids(approved, family)
        if tasks is not None and (not isinstance(tasks, list) or any(not isinstance(value, str) for value in tasks)):
            return result
        result.update(authorization_id=approved.get("id"), task_ids=tasks)
        if task_id and tasks is not None and task_id not in tasks:
            return {**result, "error_code": "EXTERNAL_TASK_NOT_AUTHORIZED",
                "message": "当前费用许可不包含此任务；请明确授权此批次及调用上限，再继续原批次。不会重新创建任务、重复成功或 UNKNOWN 请求。"}
        limit = limits[family]
        if (limit is None and approved.get("limit_policy") != "UNLIMITED_USER_AUTHORIZED"
                or limit is not None and (type(limit) is not int or limit < 0)):
            return result
        used = 0
        for path in request_ledgers(storage_root, family):
            ledger = json.loads(path.read_text())
            if ledger.get("authorization_id") == approved.get("id"):
                used += sum(row.get("family") == family for row in ledger.get("requests", []))
        result.update(limit=limit, reserved=used, remaining=None if limit is None else max(0, limit-used))
        if limit is not None and used >= limit:
            return {**result, "error_code": "EXTERNAL_BUDGET_EXHAUSTED",
                "message": "当前采集费用授权已用尽；等待新的明确许可。历史结果与原任务保留，不会自动扩大额度或重试未知请求。"}
        message = ("云端模型 API 已允许不限次数调用。" if authorization.name == CLOUD_POLICY_FILENAME
                   else "费用许可已核实；只读检查未预留额度或调用模型。")
        return {**result, "ready": True, "status": "READY", "error_code": None, "message": message}
    except (OSError, ValueError, TypeError, AttributeError, ExternalBudgetExceeded):
        return result


def inherit_collector_authorization(storage_root, state, root_task_id, *, dry_run=False):
    """Verify discovery lineage, persisting derived vision scope only on execution."""
    require_execution(state, task_ids=[root_task_id])
    tasks = {row["id"]: row for row in state["tasks"]}
    root = tasks.get(root_task_id, {})
    context = root.get("context", {}).get("task_context", {})
    search = root.get("context", {}).get("collection_search", {})
    identifiers = search.get("task_ids", [])
    if isinstance(identifiers, list) and all(isinstance(identifier, str) for identifier in identifiers):
        require_execution(state, task_ids=identifiers)
    storage = Path(storage_root).resolve()
    directory = storage / "external_budget"
    authorization = _authorization_path(directory, "vision", True)
    if not authorization.is_file():
        return {"status": "NOT_AUTHORIZED", "task_ids": []}
    with (nullcontext() if dry_run else (directory / "ledger.lock").open("a")) as lock:
        if lock is not None:
            lock_file(lock)
        authorization_raw = authorization.read_bytes()
        approved = json.loads(authorization_raw)
        roots = approved.get("root_task_ids", [])
        if (approved.get("status") != "APPROVED" or not isinstance(roots, list)
                or root_task_id not in roots or not isinstance(approved.get("task_ids"), list)
                or root_task_id not in approved["task_ids"] or set(approved.get("limits", {})) != {"vision"}):
            return {"status": "NOT_AUTHORIZED", "task_ids": []}
        if approved["limits"]["vision"] is None and approved.get("limit_policy") != "UNLIMITED_USER_AUTHORIZED":
            raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_POLICY_INVALID")
        if (root.get("execution_mode") != "integration" or root.get("status") in {"CANCELLED", "SKIPPED"}
                or not context.get("context_id") or search.get("status") != "READY"
                or not isinstance(identifiers, list) or len(set(identifiers)) != len(identifiers)):
            raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_DISCOVERY_INVALID")
        if not identifiers:
            return {"status": "NOT_REQUIRED", "task_ids": []}
        if root_task_id not in identifiers:
            raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_ROOT_INVALID")
        run = next((row for row in state["runs"] if row["id"] == search.get("run_id")), {})
        if (run.get("task_id") != root_task_id or run.get("provider") != "LegacyCollectorDiscoveryAdapter"
                or run.get("stage") != "collector" or run.get("status") != "success"
                or run.get("exit_code") != 0 or not run.get("pid") or not run.get("finished_at")):
            raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_RUN_INVALID")
        expected_directory = (storage / "projects" / root["project_id"] / "tasks" / root_task_id / "metadata" / run["id"]).resolve()
        path = Path(search.get("result_path") or "")
        if (not expected_directory.is_relative_to(storage) or path.name != "collector-discovery.json"
                or not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(expected_directory)
                or any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(storage))):
            raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_RESULT_INVALID")
        raw = path.read_bytes()
        result = json.loads(raw)
        if (result.get("status") != "READY" or result.get("error_code") or result.get("paid_requests") != 0
                or result.get("download_submission_count") != 0
                or any(result.get(key) != context.get(key) for key in ("task_id", "country", "keyword", "context_id"))):
            raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_RESULT_INVALID")
        hits = {str(row["video_id"]): row["url"] for row in result.get("hits", [])}
        ordinals = {identifier: index + 1 for index, identifier in enumerate(hits)}
        if len(hits) != search.get("discovered_count"):
            raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_RESULT_CHANGED")
        proof = []
        shared = {key: value for key, value in context.items() if key not in {"task_id", "video_id", "video_url"}}
        for identifier in identifiers:
            task = tasks.get(identifier, {})
            child = task.get("context", {}).get("task_context", {})
            source = task.get("context", {}).get("collection_source", {})
            child_shared = {key: value for key, value in child.items() if key not in {"task_id", "video_id", "video_url"}}
            if (task.get("execution_mode") != "integration" or task.get("status") in {"CANCELLED", "SKIPPED"}
                    or child.get("task_id") != identifier or child_shared != shared
                    or any(task.get(key) != root.get(key) for key in ("project_id", "country", "keyword", "product_id"))
                    or task.get("context", {}).get("production_rules") != root.get("context", {}).get("production_rules")
                    or source.get("root_task_id") != root_task_id or source.get("discovery_run_id") != run["id"]
                    or source.get("context_id") != context["context_id"] or source.get("video_id") != child.get("video_id")
                    or source.get("video_url") != child.get("video_url") or hits.get(child.get("video_id")) != child.get("video_url")
                    or source.get("ordinal") != ordinals.get(child.get("video_id"))):
                raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_CHILD_CONTEXT_INVALID")
            identity = identity_for(child.get("video_id"), child.get("video_url"))
            canonical = next((row for row in state.get("collection_identities", []) if identity and row["id"] == identity["id"]), {})
            bound = task.get("context", {}).get("collection_identity", {})
            if (not identity or source.get("source_id") != identity["id"] or canonical.get("canonical_task_id") != identifier
                    or canonical.get("native_video_id") != child["video_id"] or canonical.get("platform") != "tiktok"
                    or bound.get("source_identity_key") != identity["id"] or bound.get("canonical_task_id") != identifier
                    or bound.get("status") != "CANONICAL"):
                raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_SOURCE_IDENTITY_INVALID")
            if identifier == root_task_id:
                continue
            bindings = [row for row in state.get("legacy_bindings", []) if row["task_id"] == identifier]
            if not any(row.get("source_system") == "TikTok_Auto" and row.get("video_id") == child["video_id"]
                    and all(row.get(key) == child[key] for key in ("project_id", "product_id", "context_id", "source_document", "source_row"))
                    for row in bindings):
                raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_LEGACY_BINDING_INVALID")
            proof.append({"family": "vision", "root_task_id": root_task_id, "task_id": identifier,
                "discovery_run_id": run["id"], "source_id": identity["id"], "video_id": child["video_id"],
                "context_id": context["context_id"], "discovery_result_sha256": hashlib.sha256(raw).hexdigest(),
                "context_sha256": hashlib.sha256(json.dumps(child, ensure_ascii=False, sort_keys=True).encode()).hexdigest()})
        history = approved.setdefault("derived_task_scopes", [])
        changed = False
        for entry in proof:
            previous = next((row for row in history if row.get("task_id") == entry["task_id"]), None)
            if previous and any(previous.get(key) != value for key, value in entry.items()):
                raise ExternalBudgetExceeded("COLLECTOR_AUTHORIZATION_SCOPE_CHANGED")
            if not previous:
                history.append({**entry, "derived_at": datetime.now(timezone.utc).isoformat()})
                changed = True
            if entry["task_id"] not in approved["task_ids"]:
                approved["task_ids"].append(entry["task_id"])
                changed = True
        if dry_run:
            covered = _family_task_ids(approved, "vision")
            return {"status": "READY", "authorization_id": approved["id"],
                "authorization_sha256": hashlib.sha256(authorization_raw).hexdigest(),
                "task_ids": [row["task_id"] for row in proof if row["task_id"] in covered]}
        if changed:
            temporary = authorization.with_suffix(".pending")
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(approved, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(authorization)
        return {"status": "READY", "authorization_id": approved["id"], "root_task_id": root_task_id,
            "discovery_run_id": run["id"], "task_ids": [row["task_id"] for row in proof], "changed": changed}


def reserve(storage_root, family, request_key, *, collector=False):
    directory = Path(storage_root).resolve() / "external_budget"
    authorization = _authorization_path(directory, family, collector)
    if not authorization.is_file():
        raise ExternalBudgetExceeded("EXTERNAL_AUTHORIZATION_REQUIRED")
    with (directory / "ledger.lock").open("a") as lock:
        lock_file(lock)
        approved = json.loads(authorization.read_text())
        if approved.get("status") != "APPROVED" or family not in approved.get("limits", {}):
            raise ExternalBudgetExceeded("EXTERNAL_AUTHORIZATION_REQUIRED")
        if (approved.get("scope") == "COLLECTOR_PRODUCT_AND_SEMANTIC_ANALYSIS_ONLY"
                and not (collector and family == "vision")):
            raise ExternalBudgetExceeded("EXTERNAL_AUTHORIZATION_REQUIRED")
        tasks = _family_task_ids(approved, family)
        if tasks is not None and (not isinstance(tasks, list)
                or request_key.partition(":")[0] not in tasks):
            raise ExternalBudgetExceeded("EXTERNAL_TASK_NOT_AUTHORIZED")
        ledger_directory = directory
        if authorization.name == CLOUD_POLICY_FILENAME:
            ledger_directory = directory / CLOUD_LEDGER_DIRECTORY / family
            ledger_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        ledger = ledger_directory / (approved["id"] + ".json")
        state = json.loads(ledger.read_text()) if ledger.is_file() else {"authorization_id": approved["id"], "requests": []}
        for path in request_ledgers(storage_root, family):
            history = json.loads(path.read_text())
            if any(row["family"] == family and row["request_key"] == request_key for row in history.get("requests", [])):
                raise ExternalBudgetExceeded("UNKNOWN_EXTERNAL_REQUEST: reservation already consumed; verify the saved result before retry")
        limit = approved["limits"][family]
        if limit is None and approved.get("limit_policy") != "UNLIMITED_USER_AUTHORIZED":
            raise ExternalBudgetExceeded("EXTERNAL_AUTHORIZATION_REQUIRED")
        if limit is not None and sum(row["family"] == family for row in state["requests"]) >= limit:
            raise ExternalBudgetExceeded("EXTERNAL_BUDGET_EXHAUSTED:" + family)
        record = {"family": family, "request_key": request_key, "reserved_at": datetime.now(timezone.utc).isoformat(), "status": "RESERVED"}
        state["requests"].append(record)
        temporary = ledger.with_suffix(".pending")
        with temporary.open("w") as handle:
            json.dump(state, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(ledger)
        return record
