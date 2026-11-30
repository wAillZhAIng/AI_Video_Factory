"""Exact, operator-approved exclusions from an automatic background sequence."""
import json
from pathlib import Path
import sqlite3
from urllib.parse import quote

from app.integrations.retired_background_receipts import _receipt


def settled_skip_ticket(storage, request_path, request):
    """A generation/download claim is no longer writing its final response."""
    try:
        req_path = Path(request_path)
        resp_path = req_path.with_name("rpa_response.json")
        if (not resp_path.exists()
                and not req_path.with_name("rpa_submit_receipt.json").exists()
                and not req_path.with_name("rpa_presubmit_checkpoint.json").exists()):
            root = Path(storage).resolve() / "rpa"
            execution = request["execution_id"]
            identity = request["identity"]
            ticket_path = root / "rpa_queue" / f"{execution}.json"
            claim_path = root / "rpa_queue" / f"{execution}.claim.json"
            if (request.get("action") == "generate" and ticket_path.is_file() and claim_path.is_file()
                    and not ticket_path.is_symlink() and not claim_path.is_symlink()):
                import hashlib
                t_raw, r_raw, c_raw = ticket_path.read_bytes(), req_path.read_bytes(), claim_path.read_bytes()
                ticket = json.loads(t_raw)
                if (ticket.get("request_path") == str(req_path)
                        and ticket.get("execution_id") == execution and ticket.get("identity") == identity):
                    claim = json.loads(c_raw)
                    if (claim.get("execution_id") == execution and claim.get("identity") == identity
                            and claim.get("request_path") == str(req_path)):
                        return {
                            "execution_id": execution,
                            "identity": identity,
                            "request_path": str(req_path),
                            "ticket_path": str(ticket_path),
                            "response_path": None,
                            "ticket_sha256": hashlib.sha256(t_raw).hexdigest(),
                            "request_sha256": hashlib.sha256(r_raw).hexdigest(),
                            "response_sha256": None,
                            "claims": [{"path": str(claim_path), "sha256": hashlib.sha256(c_raw).hexdigest()}],
                        }
            return None
        record = _receipt(storage, request["execution_id"], str(request_path), request["identity"])
        path = Path(record["response_path"])
        result = json.loads(path.read_text())
        original_claim = Path(record["ticket_path"]).with_suffix(".claim.json")
        if (request.get("action") != "generate" or result.get("status") != "failed"
                or str(original_claim) not in {c["path"] for c in record["claims"]}
                or any(Path(c["path"]).stat().st_mtime_ns > path.stat().st_mtime_ns for c in record["claims"])):
            return None
        return record
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def verified_ticket(record, storage):
    try:
        if record.get("schema") != "factory.background-skip.v1":
            return None
        ticket = record["ticket"]
        path = Path(ticket["request_path"])
        if (path.parent.name != f'BG{record["ordinal"]:02d}'
                or path.parent.parent.parent.name != record["task_id"]
                or settled_skip_ticket(storage, path, json.loads(path.read_text())) != ticket):
            return None
        return ticket
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def recorded_background_skip(state, task, run):
    """Find the operator's audited decision, even if a ticket needs revalidation."""
    if run.get("task_id") != task["id"] or run.get("status") not in {"failed", "waiting_review", "cancelled"}:
        return None
    if not any(a.get("task_id") == task["id"] and a.get("action") == "production.background_ordinal_skipped"
               and a.get("entity_id") == run["id"] for a in state.get("audits", [])):
        return None
    skips = task.get("context", {}).get("production", {}).get("background_skips", {})
    return next((record for prompt_id, record in skips.items() if record.get("schema") == "factory.background-skip.v1"
                 and record.get("task_id") == task["id"] and record.get("run_id") == run["id"]
                 and record.get("stage") == run.get("stage") and record.get("prompt_id") == prompt_id), None)


def skipped_background_run(state, task, run, storage):
    if run.get("stage") != "background" or run.get("provider") != "BackgroundRPAAdapter":
        return False
    record = recorded_background_skip(state, task, run)
    return bool(record and verified_ticket(record, storage))


def skipped_ticket_requests(database, storage):
    """Global RPA admission ignores only exact, durably skipped, terminal tickets."""
    out = {}
    try:
        dburi = "file:" + quote(str(Path(database).resolve()), safe="/") + "?mode=ro"
        with sqlite3.connect(dburi,uri=True,timeout=1) as db:
            rows = db.execute("""
                SELECT t.id, a.entity_id, j.value FROM tasks t
                JOIN json_each(t.context, '$.production.background_skips') j
                JOIN audit_logs a ON a.task_id=t.id AND a.entity_id=json_extract(j.value,'$.run_id')
                    AND a.action='production.background_ordinal_skipped'
                JOIN processing_runs r ON r.id=a.entity_id AND r.task_id=t.id
                    AND r.provider='BackgroundRPAAdapter' AND r.stage='background'
                    AND r.status IN ('failed','waiting_review','cancelled')
                """)
            for task_id, run_id, data in rows:
                row=json.loads(data)
                if row.get("task_id") == task_id and row.get("run_id") == run_id:
                    ticket=verified_ticket(row,storage)
                    if ticket:
                        out[ticket["execution_id"]] = {k:ticket[k] for k in ("identity","request_path")}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return {}
    return out
