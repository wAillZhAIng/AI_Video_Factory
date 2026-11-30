"""Preserve the verification of old RPA holds when their local media is deleted."""
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from app.integrations.existing_background_adoption import reconciled_existing_background
from app.integrations.explicit_background_retry import reconciled_explicit_background_retry


RETIREMENT_ACTION = "asset.background_receipts_retained"


def _read_evidence(path, root):
    if (not path.is_absolute() or path != path.resolve() or not path.is_relative_to(root)
            or any(part.is_symlink() for part in (path, *path.parents) if part.is_relative_to(root))):
        raise ValueError("RPA_RECEIPT_PATH_UNVERIFIED")
    raw = path.read_bytes()
    return json.loads(raw), hashlib.sha256(raw).hexdigest()


def _receipt(storage, execution, request_path, identity):
    if not re.fullmatch(r"[a-f0-9]{32}", execution) or not re.fullmatch(r"[a-f0-9]{64}", identity):
        raise ValueError("RPA_RECEIPT_IDENTITY_UNVERIFIED")
    root = Path(storage).resolve() / "rpa"
    path = Path(request_path)
    if path.name != "background_image_request.json":
        raise ValueError("RPA_RECEIPT_PATH_UNVERIFIED")
    ticket_path = root / "rpa_queue" / f"{execution}.json"
    response_path = path.with_name("rpa_response.json")
    ticket, ticket_hash = _read_evidence(ticket_path, root)
    request, request_hash = _read_evidence(path, root)
    response, response_hash = _read_evidence(response_path, root)
    if (ticket.get("request_path") != str(path)
            or any(row.get("execution_id") != execution or row.get("identity") != identity
                   for row in (ticket, request, response))):
        raise ValueError("RPA_RECEIPT_IDENTITY_UNVERIFIED")
    claims = []
    for claim_path in sorted(ticket_path.parent.glob(f"{execution}*.claim.json")):
        claim, digest = _read_evidence(claim_path, root)
        if (claim.get("execution_id") != execution or claim.get("identity") != identity
                or claim.get("request_path") != str(path)):
            raise ValueError("RPA_RECEIPT_CLAIM_UNVERIFIED")
        claims.append({"path": str(claim_path), "sha256": digest})
    return {"execution_id": execution, "identity": identity, "request_path": str(path),
            "ticket_path": str(ticket_path), "response_path": str(response_path),
            "ticket_sha256": ticket_hash, "request_sha256": request_hash, "response_sha256": response_hash,
            "claims": claims}


def capture_background_receipts(state, task, storage):
    """Replay the existing proofs while source, person and image still exist."""
    production = task.get("context", {}).get("production", {})
    if production.get("asset_family_deleted"):
        archived = _task_archives(state, task, storage)
        if not archived and any(production.get(key, {}).get("status") == "CONSUMED"
                for key in ("existing_background_adoption", "explicit_background_retry")):
            raise ValueError("RPA_RECEIPT_PROOF_UNVERIFIED")
        return archived
    archived = []
    for key, validator in (("existing_background_adoption", reconciled_existing_background),
                           ("explicit_background_retry", reconciled_explicit_background_retry)):
        record = production.get(key, {})
        if record.get("status") != "CONSUMED":
            continue
        proof = validator(state, task, storage_root=storage, verify_media=True)
        if not proof:
            raise ValueError("RPA_RECEIPT_PROOF_UNVERIFIED")
        if key == "existing_background_adoption":
            binding = record["binding"]
            tickets = (
                (proof["original_execution_id"], record["basis"]["request_path"], binding["identity"]),
                (proof["export_execution_id"], record["export_request_path"], binding["export_identity"]),
            )
        else:
            tickets = (
                (proof["original_execution_id"], proof["original_request_path"], proof["original_identity"]),
                (proof["new_execution_id"], proof["new_request_path"], proof["new_identity"]),
            )
        archived.append({"task_id": task["id"], "original_run_id": proof["original_run_id"],
                         "tickets": [_receipt(storage, *ticket) for ticket in tickets]})
    return archived


def verify_receipt_groups(groups, storage):
    for group in groups:
        if not all(_receipt(storage, row["execution_id"], row["request_path"], row["identity"]) == row
                   for row in group["tickets"]):
            raise ValueError("RPA_RECEIPT_IDENTITY_CHANGED")
    return groups


def _verified_groups(task, audit_id, message, storage):
    """Recognize only verified receipts retained by a committed family deletion."""
    marker = task.get("context", {}).get("production", {}).get("asset_family_deleted", {})
    if (task.get("status") not in {"CANCELLED", "QUARANTINED"} or marker.get("audit_id") != audit_id
            or marker.get("status") != "INVALIDATED"):
        return []
    verified = []
    for group in json.loads(message)["groups"]:
        try:
            if (group["task_id"] != task["id"] or not group["original_run_id"]
                    or len(group["tickets"]) != 2):
                continue
            if all(_receipt(storage, row["execution_id"], row["request_path"], row["identity"]) == row
                   for row in group["tickets"]):
                verified.append(group)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return verified


def _task_archives(state, task, storage):
    if not task or task.get("status") not in {"CANCELLED", "QUARANTINED"}:
        return []
    audit_id = task.get("context", {}).get("production", {}).get("asset_family_deleted", {}).get("audit_id")
    audits = state.get("audits", [])
    if not audit_id or not any(audit.get("id") == audit_id and audit.get("action") == "asset.family_delete" for audit in audits):
        return []
    for audit in audits:
        if (audit.get("action") == RETIREMENT_ACTION and audit.get("task_id") == task["id"]
                and audit.get("entity_id") == audit_id):
            return _verified_groups(task, audit_id, audit["message"], storage)
    return []


def retired_background_run(state, task, run, storage):
    if (run.get("stage") != "background" or run.get("provider") != "BackgroundRPAAdapter"
            or run.get("error_code") != "UNKNOWN_EXTERNAL_REQUEST" or run.get("status") not in {"failed", "waiting_review"}):
        return False
    return any(group["original_run_id"] == run["id"] for group in _task_archives(state, task, storage))


def retired_background_ticket_requests(db, storage):
    """The historical hold scanner reads the exact retained ticket identities."""
    verified = {}
    for task_id, audit_id, message, status, production in db.execute(
        """SELECT a.task_id, a.entity_id, a.message, t.status, json_extract(t.context, '$.production.asset_family_deleted')
           FROM audit_logs a JOIN tasks t ON t.id = a.task_id
           JOIN audit_logs deletion ON deletion.id = a.entity_id AND deletion.action = 'asset.family_delete'
           WHERE a.action = ? AND t.status IN ('CANCELLED', 'QUARANTINED')""", (RETIREMENT_ACTION,)
    ):
        task = {"id": task_id, "status": status, "context": {"production": {"asset_family_deleted": json.loads(production or "{}")}}}
        for group in _verified_groups(task, audit_id, message, storage):
            for receipt in group["tickets"]:
                verified[receipt["execution_id"]] = {"request_path": receipt["request_path"], "identity": receipt["identity"]}
    return verified


def load_retired_background_tickets(factory_root, storage):
    config_path = Path(factory_root) / "config/launcher.local.json"
    try:
        config = json.loads(config_path.read_text()) if config_path.is_file() else {}
        database = Path(config.get("database_path") or Path(factory_root).parent / ".runtime/factory.sqlite")
        if not database.is_absolute():
            database = Path(factory_root) / database
        if database.is_symlink() or not database.is_file():
            return {}
        with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=10) as db:
            return retired_background_ticket_requests(db, storage)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        return {}
