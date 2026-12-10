"""Start only the existing Factory consumer through Shadowbot's official local API.

No UI synthesis, account changes, extension changes, or paid request creation.
"""
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

from app.integrations.file_lock import lock_file
from app.integrations.rpa_probe import write_json

APP_ID = os.environ.get("STUDIO_SHADOWBOT_APP_ID", "")
APP_NAME = os.environ.get("STUDIO_SHADOWBOT_APP_NAME", "VideoAutomationStudio 背景队列")
FACTORY_ENTRY_SHA256 = "6631639ece4c543a6726d5a9cb73ab2e995610f50406e629436cfd6f2d88c6a1"


def _installed_entry():
    value = os.environ.get("STUDIO_SHADOWBOT_ENTRY_PATH", "")
    path = Path(value).expanduser()
    return path if value and path.is_absolute() else Path(__file__).with_name(".shadowbot-entry-unconfigured")


class ShadowbotRejected(ValueError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ShadowbotLocalClient:
    def __init__(self):
        path = Path.home()/"Library/Application Support/Shadowbot/shadowbot-cli/instance.json"
        if path.is_symlink() or path.stat().st_size > 16384:
            raise ValueError("RPA_LOCAL_DISCOVERY_INVALID")
        value = json.loads(path.read_text())
        if (value.get("hostname") != "127.0.0.1" or type(value.get("port")) is not int
                or not 1 <= value["port"] <= 65535 or not value.get("token")):
            raise ValueError("RPA_LOCAL_DISCOVERY_INVALID")
        self.base = "http://127.0.0.1:"+str(value["port"])
        self.token = value["token"]
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        health = self.request("GET", "/api/v1/system/health")
        if health.get("pid") != value.get("pid") or health.get("instanceId") != value.get("instanceId"):
            raise ValueError("RPA_LOCAL_INSTANCE_CHANGED")

    def request(self, method, path, body=None):
        if not path.startswith("/api/v1/") or "//" in path:
            raise ValueError("RPA_LOCAL_ENDPOINT_INVALID")
        request = urllib.request.Request(self.base+path, method=method,
            headers={"Authorization":"Bearer "+self.token,"Content-Type":"application/json"},
            data=json.dumps(body).encode() if body is not None else None)
        with self.opener.open(request, timeout=15) as response:
            raw=response.read(2*1024*1024+1)
        if len(raw)>2*1024*1024:
            raise ValueError("RPA_LOCAL_RESPONSE_TOO_LARGE")
        result=json.loads(raw)
        if result.get("code") != 0:
            raise ShadowbotRejected("RPA_LOCAL_API_REJECTED_"+str(result.get("code")))
        return result.get("data") or {}


def _verified_late_download_recovery(storage_root, expected, *, require_permit=True):
    """Match only an ACK-bound download intent, never permission to send again."""
    if (not isinstance(expected, dict) or expected.get('late_bound_image_recovery') is not True
            or expected.get('lookup_only') is not True):
        return None
    try:
        from app.integrations import factory_shadowbot_chatgpt as desktop
        storage = Path(storage_root).resolve()
        path = Path(expected['request_path'])
        if path.is_symlink() or not path.resolve().is_relative_to(storage/'rpa/backgrounds'):
            return None
        request_path, request = desktop.read_request(path)
        proof = desktop.late_submitted_download_proof(request_path, request)
        if (not proof or proof.get('late_bound_image_recovery') is not True or proof.get('lookup_only') is not True
                or Path(proof.get('request_path', '')).resolve() != request_path.resolve()
                or expected.get('acknowledged_browser_frame_error') != proof.get('acknowledged_browser_frame_error')
                or any(expected.get(key) != proof.get(key) for key in ('reconnect_turn_key','reconnect_diagnostic_sha256'))
                or any((not proof.get(key) and not (key == 'download_claim_sha256'
                           and proof.get('acknowledged_browser_frame_error') is True))
                       or expected.get(key) != proof.get(key)
                       for key in desktop.LATE_DOWNLOAD_PROOF_KEYS)):
            return None
        if require_permit:
            permit_path = request_path.parent/'one_click_download_repair.json'
            if permit_path.is_symlink() or not permit_path.is_file():
                return None
            permit = json.loads(permit_path.read_text())
            if (not isinstance(permit, dict) or permit.get('late_bound_image_recovery') is not True
                    or permit.get('lookup_only') is not True or permit.get('action') != 'resume_download_only'
                    or type(permit.get('paid_requests')) is not int or permit['paid_requests'] != 0
                    or permit.get('handler_fingerprint') != desktop.HANDLER_FINGERPRINT
                    or Path(permit.get('request_path', '')).resolve() != request_path.resolve()
                    or any(permit.get(key) != proof.get(key) for key in desktop.LATE_DOWNLOAD_PROOF_KEYS)
                    or not desktop.download_repair_permitted(request_path.parent, request,
                                                             expected_action='resume_download_only')):
                return None
        return proof
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _explicit_retry_desktop():
    """New methods must use current bytes even in a long-lived SDK consumer."""
    source=Path(__file__).with_name('factory_shadowbot_chatgpt.py')
    if source.is_symlink() or not source.is_file():raise ValueError('EXPLICIT_RETRY_HANDLER_UNAVAILABLE')
    spec=importlib.util.spec_from_file_location('factory_background_retry_desktop_current',source)
    desktop=importlib.util.module_from_spec(spec);spec.loader.exec_module(desktop)
    return desktop


def _zero_submit_preflight_maintenance(storage,task_id,*,_authorized=False):
    """Fresh, exact local failure evidence; grants no submission permission."""
    try:
        storage=Path(storage).resolve();desktop=_explicit_retry_desktop()
        database=desktop.rpa_database_path()
        if database.is_symlink() or not database.is_file():return None
        with sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=180) as db:
            rows=db.execute("SELECT json_extract(context,'$.production.explicit_background_retry.binding.new_execution_id') FROM tasks WHERE id=?",(task_id,)).fetchall()
        if len(rows)!=1 or not re.fullmatch(r'[a-f0-9]{32}',str(rows[0][0] or '')):return None
        execution=rows[0][0];snapshots=list(desktop._explicit_retry_db_snapshots(storage,execution=execution))
        if len(snapshots)!=1:return None
        state,task,record=snapshots[0]
        if task.get('id')!=task_id:return None
        b=record.get('binding') or {};contract=desktop._explicit_retry_contract()
        verifier=contract.authorized_preflight_resume_proof if _authorized else contract.zero_submit_preflight_proof
        proof=verifier(state,task,storage_root=storage)
        if not proof:
            guard_verifier=getattr(contract,'authorized_guard_resume_proof' if _authorized else 'zero_submit_guard_proof',None)
            if guard_verifier:proof=guard_verifier(state,task,storage_root=storage)
        if not proof or proof.get('binding')!=b or proof.get('execution_id')!=execution or proof.get('task_id')!=task_id:return None
        path=Path(proof['request_path']);expected=storage/'rpa/approved_background_retries'/task_id/b['once_key']/execution/'background_image_request.json'
        if (path.is_symlink() or path.resolve()!=expected or proof.get('identity')!=b.get('new_identity')
                or proof.get('run_id')!=b.get('new_run_id')):return None
        return proof
    except (OSError,ValueError,KeyError,TypeError,AttributeError,ImportError,sqlite3.Error):
        return None


def _zero_submit_maintenance_ticket_requests(storage,expected,*,authorized=False):
    if not isinstance(expected,dict):return None
    actual=_zero_submit_preflight_maintenance(storage,expected.get('task_id'),**({'_authorized':True} if authorized else {}))
    if not actual or actual!=expected:return None
    return {actual['execution_id']:{'request_path':actual['request_path'],'identity':actual['identity']}}


def _sent_image_recovery_maintenance(storage,task_id,*,_authorized=False):
    """Fresh, exact local failure evidence; grants no submission permission."""
    try:
        storage=Path(storage).resolve();desktop=_explicit_retry_desktop()
        database=desktop.rpa_database_path()
        if database.is_symlink() or not database.is_file():return None
        with sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=180) as db:
            rows=db.execute("SELECT json_extract(context,'$.production.explicit_background_retry.binding.new_execution_id') FROM tasks WHERE id=?",(task_id,)).fetchall()
        if len(rows)!=1 or not re.fullmatch(r'[a-f0-9]{32}',str(rows[0][0] or '')):return None
        execution=rows[0][0];snapshots=list(desktop._explicit_retry_db_snapshots(storage,execution=execution))
        if len(snapshots)!=1:return None
        state,task,record=snapshots[0]
        if task.get('id')!=task_id:return None
        b=record.get('binding') or {};contract=desktop._explicit_retry_contract()
        verifier=contract.authorized_image_recovery_proof if _authorized else contract.sent_image_recovery_proof
        proof=verifier(state,task,storage_root=storage)
        if not proof or proof.get('binding')!=b or proof.get('execution_id')!=execution or proof.get('task_id')!=task_id:return None
        path=Path(proof['request_path']);expected=storage/'rpa/approved_background_retries'/task_id/b['once_key']/execution/'background_image_request.json'
        if (path.is_symlink() or path.resolve()!=expected or proof.get('identity')!=b.get('new_identity')
                or proof.get('run_id')!=b.get('new_run_id')):return None
        return proof
    except (OSError,ValueError,KeyError,TypeError,AttributeError,ImportError,sqlite3.Error):
        return None


def _sent_image_maintenance_ticket_requests(storage,expected,*,authorized=False):
    if not isinstance(expected,dict):return None
    actual=_sent_image_recovery_maintenance(storage,expected.get('task_id'),**({'_authorized':True} if authorized else {}))
    if not actual or actual!=expected:return None
    return {actual['execution_id']:{'request_path':actual['request_path'],'identity':actual['identity']}}


def _reconciled_explicit_retry_ticket_requests(storage):
    """Only a fully successful independent retry resolves its exact old hold."""
    try:
        storage=Path(storage).resolve()
        desktop=_explicit_retry_desktop()
        contract=desktop._explicit_retry_contract();verified={}
        for state,task,record in desktop._explicit_retry_db_snapshots(storage,consumed=True):
            b=record['binding']
            proof=contract.reconciled_explicit_background_retry(state,task,storage_root=storage,verify_media=False)
            if not proof:continue
            expected={'original_run_id':b['original_run_id'],'original_execution_id':b['original_execution_id'],
                'new_run_id':b['new_run_id'],'new_execution_id':b['new_execution_id'],'once_key':b['once_key']}
            if any(proof.get(k)!=v for k,v in expected.items()) or b['new_execution_id']==b['original_execution_id']:continue
            old=Path(proof['original_request_path']);new=Path(proof['new_request_path'])
            if (old.is_symlink() or new.is_symlink() or not old.resolve().is_relative_to(storage/'rpa/backgrounds')
                    or new.resolve()!=storage/'rpa/approved_background_retries'/task['id']/b['once_key']/b['new_execution_id']/'background_image_request.json'):
                continue
            response=new.parent/'rpa_response.json'
            if response.is_symlink() or not response.is_file():continue
            result=json.loads(response.read_text())
            if (result.get('status')!='READY' or result.get('execution_id')!=b['new_execution_id']
                    or result.get('identity')!=proof.get('new_identity')):continue
            verified[b['original_execution_id']]={'request_path':str(old.resolve()),'identity':proof['original_identity']}
            verified[b['new_execution_id']]={'request_path':str(new.resolve()),'identity':proof['new_identity']}
        return verified
    except (OSError,ValueError,KeyError,TypeError,AttributeError,ImportError,sqlite3.Error):
        return {}


def _authorized_explicit_retry_ticket_requests(storage,expected):
    """One consent permits only its prepared independent send, never a probe."""
    try:
        desktop=_explicit_retry_desktop()
        b=expected['binding'];path=Path(b['new_request_path'])
        actual,request,live=desktop._approved_background_retry_permission(path)
        if live!=b or actual!=path.resolve():return None
        response=path.parent/'rpa_response.json'
        if response.exists():
            if response.is_symlink():return None
            value=json.loads(response.read_text())
            if value.get('status')!='READY':return None
            desktop._explicit_retry_contract().validate_retry_result(b,value,value['image'])
        elif (path.parent/'submission_once.json').exists():
            return None  # A send may have happened; never restart an unknown attempt.
        old=Path(b['original_request_path'])
        if (old.is_symlink() or not old.resolve().is_relative_to(storage/'rpa/backgrounds')
                or b['original_execution_id']==b['new_execution_id']):return None
        return {b['original_execution_id']:{'request_path':str(old.resolve()),'identity':b['original_identity']},
            b['new_execution_id']:{'request_path':str(actual),'identity':request['identity']}}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,ImportError,sqlite3.Error):
        return None


def _authorized_image_recovery_ticket_requests(storage,expected):
    """One consent permits only its prepared independent send, never a probe."""
    try:
        desktop=_explicit_retry_desktop()
        b=expected['binding'];path=Path(b['new_request_path'])
        actual,request,live,proof=desktop._image_recovery_permission(path)
        if live!=b or actual!=path.resolve():return None
        response=path.parent/'rpa_response.json'
        if response.exists():
            if response.is_symlink():return None
            value=json.loads(response.read_text())
            if value.get('status')!='READY':return None
            desktop._explicit_retry_contract().validate_retry_result(b,value,value['image'])
        old=Path(b['original_request_path'])
        if (old.is_symlink() or not old.resolve().is_relative_to(storage/'rpa/backgrounds')
                or b['original_execution_id']==b['new_execution_id']):return None
        return {b['original_execution_id']:{'request_path':str(old.resolve()),'identity':b['original_identity']},
            b['new_execution_id']:{'request_path':str(actual),'identity':request['identity']}}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,ImportError,sqlite3.Error):
        return None


def _reconciled_existing_ticket_requests(storage):
    """Read only consumed, fully replayed independent-image resolutions.

    Keep historical UNKNOWN responses intact. Only the original request and its
    separately approved capture may be excluded, after the shared canonical
    validator verifies current approvals, registered image and file evidence.
    """
    try:
        from app.integrations import factory_shadowbot_chatgpt as desktop
        from app.integrations.existing_background_adoption import reconciled_existing_background
        database=desktop.rpa_database_path()
        if database.is_symlink() or not database.is_file():return {}
        def document(row):
            value=dict(row)
            for key in ('legacy_reference','probe_metadata','issues','task_ids','items','summary',
                        'input_assets','output_assets','input_refs','output_refs','command','resource_usage'):
                if isinstance(value.get(key),str):
                    try:value[key]=json.loads(value[key])
                    except ValueError:pass
            return value
        verified={}
        with sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=180) as db:
            db.row_factory=sqlite3.Row
            db.execute('BEGIN')
            rows=db.execute("SELECT id,status,current_stage,execution_mode,json_extract(context,'$.production') production,json_extract(context,'$.task_context') task_context,json_extract(context,'$.person_serial_queues') queues FROM tasks WHERE json_extract(context,'$.production.existing_background_adoption.status')='CONSUMED'").fetchall()
            if not rows:return _reconciled_explicit_retry_ticket_requests(storage)
            queues=[{'id':x['id'],'context':{'person_serial_queues':json.loads(x['queues'])}}
                for x in db.execute("SELECT id,json_extract(context,'$.person_serial_queues') queues FROM tasks WHERE json_type(context,'$.person_serial_queues')='array'")]
            for row in rows:
                task={k:row[k] for k in ('id','status','current_stage','execution_mode')}
                task['context']={'production':json.loads(row['production'] or '{}'),
                    'task_context':json.loads(row['task_context'] or '{}'),
                    'person_serial_queues':json.loads(row['queues'] or '[]')}
                record=task['context']['production']['existing_background_adoption']
                binding=record['binding'];resolution=record['resolution']
                if binding.get('task_id')!=task['id']:continue
                state={'tasks':[task]+[x for x in queues if x['id']!=task['id']]}
                for key,table in (('assets','video_assets'),('reviews','reviews'),('audits','audit_logs')):
                    state[key]=[document(x) for x in db.execute('SELECT * FROM '+table+' WHERE task_id=?',(task['id'],))]
                state['runs']=[document(x) for x in db.execute('SELECT * FROM processing_runs WHERE id=? AND task_id=?',
                    (binding['run_id'],task['id']))]
                state['batches']=[document(x) for x in db.execute('SELECT * FROM production_batches WHERE id=?',(binding['batch_id'],))]
                state['prompts']=[document(x) for x in db.execute('SELECT * FROM prompts WHERE id=? AND task_id=?',
                    (binding['prompt_id'],task['id']))]
                proof=reconciled_existing_background(state,task,storage_root=storage,verify_media=False)
                expected={'original_run_id':binding['run_id'],'original_execution_id':binding['original_execution_id'],
                    'export_execution_id':binding['export_execution_id'],'image_asset_id':resolution['image_asset_id'],
                    'adoption_key':resolution['adoption_key']}
                if not proof or any(proof.get(k)!=v for k,v in expected.items()):continue
                original=Path(record['basis']['request_path'])
                export=Path(record['export_request_path'])
                if (original.is_symlink() or export.is_symlink()
                        or not original.resolve().is_relative_to(storage/'rpa/backgrounds')
                        or export.resolve()!=storage/'rpa/existing_image_adoptions'/task['id']/binding['export_execution_id']/'background_image_request.json'):
                    continue
                for execution,path,identity in ((binding['original_execution_id'],original,binding['identity']),
                        (binding['export_execution_id'],export,binding['export_identity'])):
                    verified[execution]={'request_path':str(path.resolve()),'identity':identity}
        verified.update(_reconciled_explicit_retry_ticket_requests(storage))
        return verified
    except (OSError,ValueError,KeyError,TypeError,AttributeError,ImportError,sqlite3.Error):
        return {}


def _completed_adoption_ticket_requests(storage, expected):
    """Temporary registration boundary for one fresh, approved unpaid export."""
    try:
        from app.integrations import factory_shadowbot_chatgpt as desktop
        from app.integrations.existing_background_adoption import validate_adoption
        binding,original,response=(expected[k] for k in ('binding','original','export_response'))
        original_path=Path(original['request_path'])
        if original_path.is_symlink() or not original_path.resolve().is_relative_to(storage/'rpa/backgrounds'):return None
        old_path,request=desktop.read_request(original_path)
        live=desktop.late_submitted_download_proof(old_path,request)
        if (not live or live.get('completed') is not False
                or any(live.get(k)!=original.get(k) for k in desktop.LATE_DOWNLOAD_PROOF_KEYS)):
            return None
        live={**live,'prompt_id':binding['prompt_id']}
        capture=storage/'rpa/existing_image_adoptions'/binding['task_id']/binding['export_execution_id']/'background_image_request.json'
        path,new_request,current=desktop._approved_existing_capture_permission(capture)
        if current!=binding or path!=capture:return None
        response_path=Path(new_request['response_path'])
        if (response_path.is_symlink() or json.loads(response_path.read_text())!=response
                or response.get('capture_policy')!=desktop.APPROVED_EXISTING_POLICY
                or response.get('capture_handler_sha256')!=hashlib.sha256(Path(desktop.__file__).read_bytes()).hexdigest()):
            return None
        validated=validate_adoption(binding,live,response,response['image'])
        if validated.get('status')!='VALIDATED':return None
        return {binding['original_execution_id']:{'request_path':str(old_path),'identity':binding['identity']},
            binding['export_execution_id']:{'request_path':str(path),'identity':binding['export_identity']}}
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return None


def unresolved_business_tickets(storage_root, *, allowed_system_presubmit=None, require_recovery_permit=True, allowed_history_hold=None, allowed_completed_adoption=None, allowed_explicit_retry=None, allowed_zero_submit_maintenance=None, allowed_authorized_preflight=None, allowed_sent_image_maintenance=None, allowed_authorized_image_recovery=None, allowed_image_recovery=None, allowed_background_skip=None):
    """Return a reason if the global consumer could encounter an unconfirmed job.

    This is deliberately independent of task_id. A probe-only action must not
    start a consumer that could claim even the selected task's business ticket.
    """
    storage = Path(storage_root).resolve()
    output = storage / 'rpa'
    if output.is_symlink() or not output.resolve().is_relative_to(storage):
        return 'RPA_QUEUE_IDENTITY_INVALID'
    queue = output / 'rpa_queue'
    if queue.is_symlink() or (queue.exists() and not queue.is_dir()):
        return 'RPA_QUEUE_IDENTITY_INVALID'
    if not queue.exists():
        return None
    try:
        from app.integrations import factory_shadowbot_chatgpt as desktop
        from app.integrations.retired_background_receipts import load_retired_background_tickets

        reconciled=_reconciled_existing_ticket_requests(storage)
        reconciled.update(load_retired_background_tickets(desktop.FACTORY_ROOT, storage))
        from app.integrations.background_skip import skipped_ticket_requests, verified_ticket
        reconciled.update(skipped_ticket_requests(desktop.rpa_database_path(), storage))
        if allowed_background_skip is not None:
            ticket = verified_ticket(allowed_background_skip, storage)
            if not ticket:
                return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            reconciled[ticket['execution_id']] = {k:ticket[k] for k in ('identity','request_path')}
        if any(v is not None for v in (allowed_sent_image_maintenance,allowed_authorized_image_recovery,allowed_image_recovery)):
            if (sum(v is not None for v in (allowed_sent_image_maintenance,allowed_authorized_image_recovery,allowed_image_recovery))!=1
                    or any(v is not None for v in (allowed_explicit_retry,allowed_history_hold,allowed_completed_adoption,allowed_zero_submit_maintenance,allowed_authorized_preflight))
                    or allowed_system_presubmit is not None and allowed_system_presubmit.get('lookup_only') is not True):
                return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            if allowed_image_recovery is not None:
                scoped=_authorized_image_recovery_ticket_requests(storage,allowed_image_recovery)
            else:
                scoped=_sent_image_maintenance_ticket_requests(storage,allowed_authorized_image_recovery if allowed_authorized_image_recovery is not None else allowed_sent_image_maintenance,authorized=allowed_authorized_image_recovery is not None)
            if not scoped:return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            reconciled.update(scoped)
        if allowed_authorized_preflight is not None:
            if (allowed_zero_submit_maintenance is not None or allowed_explicit_retry is not None or allowed_history_hold is not None or allowed_completed_adoption is not None
                    or allowed_system_presubmit is not None and allowed_system_presubmit.get('lookup_only') is not True):
                return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            authorized=_zero_submit_maintenance_ticket_requests(storage,allowed_authorized_preflight,authorized=True)
            if not authorized:return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            reconciled.update(authorized)
        if allowed_zero_submit_maintenance is not None:
            if (allowed_explicit_retry is not None or allowed_history_hold is not None or allowed_completed_adoption is not None
                    or allowed_system_presubmit is not None and allowed_system_presubmit.get('lookup_only') is not True):
                return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            zero=_zero_submit_maintenance_ticket_requests(storage,allowed_zero_submit_maintenance)
            if not zero:return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            reconciled.update(zero)
        if allowed_explicit_retry is not None:
            approved=_authorized_explicit_retry_ticket_requests(storage,allowed_explicit_retry)
            if not approved:return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            reconciled.update(approved)
        if allowed_completed_adoption is not None:
            completed=_completed_adoption_ticket_requests(storage,allowed_completed_adoption)
            if not completed:return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            reconciled.update(completed)
        allowed_id = None
        if allowed_history_hold is not None:
            from app.integrations.approved_history_retry import approval, read_journal
            from app.integrations.history_retry_proof import validate_history_retry_chain
            proof = allowed_history_hold
            path = Path(proof['request_path'])
            if path.is_symlink() or not path.resolve().is_relative_to(output / 'backgrounds'):
                return 'RPA_QUEUE_IDENTITY_INVALID'
            verified = validate_history_retry_chain(path, queue, proof)
            journal = read_journal(storage, proof['execution_id'])
            if (not approval(storage, proof) or not (verified or journal and journal.get('status') == 'PREPARED')
                    or verified and verified.get('current_response_sha256') != proof.get('current_response_sha256')):
                return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            allowed_id = proof['execution_id']
        if allowed_system_presubmit is not None:
            # Only the exact one-click verified pre-submission ticket may be
            # excluded; every other unresolved business ticket remains a hold.
            from app.integrations import factory_shadowbot_chatgpt as desktop
            path = Path(allowed_system_presubmit['request_path'])
            if path.is_symlink() or not path.resolve().is_relative_to(output.resolve()):
                return 'RPA_QUEUE_IDENTITY_INVALID'
            request_path, request = desktop.read_request(path)
            lookup_only = bool(allowed_system_presubmit.get('lookup_only'))
            if lookup_only:
                window_failure = desktop.submitted_window_image_failure(request_path, request)
                multiple_failure = desktop.submitted_multiple_image_failure(request_path, request)
                late_failure = _verified_late_download_recovery(storage, allowed_system_presubmit,
                    require_permit=require_recovery_permit)
                permit_valid = (desktop.multiple_image_recovery_permitted(request_path.parent, request)
                                if multiple_failure else
                                desktop.download_repair_permitted(request_path.parent, request,
                                                                  expected_action='resume_download_only'))
                if (any(request.get(k) != allowed_system_presubmit.get(k) for k in ('identity', 'execution_id'))
                    or not (window_failure or multiple_failure or late_failure)
                    or allowed_system_presubmit.get('late_bound_image_recovery') is True and not late_failure
                    or require_recovery_permit and not permit_valid):
                    return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
                allowed_id=request['execution_id']
            system_send = bool(allowed_system_presubmit.get('system_send_recovery'))
            approved_send = system_send and desktop._approved_history_retry_module().window_retry_proof(storage,path,request)
            if not lookup_only and (any(request.get(k) != allowed_system_presubmit.get(k) for k in ('identity','execution_id'))
                    or allowed_system_presubmit.get('source_handler_fingerprint') != desktop.SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER
                    or not system_send and allowed_system_presubmit.get('source_response_sha256') != hashlib.sha256((request_path.parent/'rpa_response.json').read_bytes()).hexdigest()
                    or not (approved_send if system_send else desktop.system_page_presubmit_recovery(request_path, request))
                    or (require_recovery_permit and not desktop.download_repair_permitted(request_path.parent, request, expected_action='resume_send_only' if system_send else 'resume_before_submit'))):
                return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            allowed_id = request['execution_id']
        paths = sorted(queue.glob('*.json'))
        tickets = {}
        for path in paths:
            if path.is_symlink():
                return 'RPA_QUEUE_IDENTITY_INVALID'
            if path.name.endswith('.claim.json'):
                continue
            execution_id = path.stem
            if not re.fullmatch(r'[a-f0-9]{32}', execution_id):
                return 'RPA_QUEUE_IDENTITY_INVALID'
            ticket = json.loads(path.read_text())
            request_path = Path(ticket['request_path'])
            if (request_path.is_symlink() or not request_path.resolve().is_relative_to(output.resolve())
                    or request_path.name != 'background_image_request.json'):
                return 'RPA_QUEUE_IDENTITY_INVALID'
            request = json.loads(request_path.read_text())
            if (ticket.get('execution_id') == execution_id
                    and request.get('execution_id') != execution_id
                    and request.get('identity') == ticket.get('identity')
                    and (queue / f'{execution_id}.claim.json').is_file()):
                # Superseded claimed ticket whose job directory already moved to a newer attempt.
                continue
            if (ticket.get('execution_id') != execution_id or request.get('execution_id') != execution_id
                    or request.get('identity') != ticket.get('identity')
                    or not re.fullmatch(r'[a-f0-9]{64}', str(request.get('identity', '')))):
                return 'RPA_QUEUE_IDENTITY_INVALID'
            tickets[execution_id] = (ticket, request_path.resolve())
            resolution=reconciled.get(execution_id)
            if resolution and resolution=={'request_path':str(request_path.resolve()),'identity':request['identity']}:
                continue
            if request.get('action') == 'probe':
                chatgpt_url = request.get('chatgpt_url', '')
                expected = hashlib.sha256(json.dumps({'action':'probe','execution_id':execution_id,
                    'chatgpt_url':chatgpt_url}, sort_keys=True).encode()).hexdigest()
                directory = output / 'probes' / execution_id
                if (not re.fullmatch(r'https://chatgpt\.com/c/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', str(chatgpt_url))
                        or request['identity'] != expected or request_path.resolve() != directory / 'background_image_request.json'
                        or Path(request.get('response_path', '')).resolve() != directory / 'rpa_response.json'
                        or Path(request.get('download_dir', '')).resolve() != directory):
                    return 'RPA_QUEUE_IDENTITY_INVALID'
                continue
            response_path = request_path.parent / 'rpa_response.json'
            if response_path.is_symlink() or not response_path.is_file():
                return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
            response = json.loads(response_path.read_text())
            if (response.get('status') != 'completed' or response.get('identity') != request['identity']
                    or response.get('execution_id') != execution_id):
                if execution_id != allowed_id:
                    return 'RPA_BUSINESS_REQUEST_UNCONFIRMED'
        for path in paths:
            if not path.name.endswith('.claim.json'):
                continue
            match = re.fullmatch(r'([a-f0-9]{32})(?:\.(download-recovery(?:-[a-f0-9]{12}|-ack-frame|-ack-rebind)?|send-recovery-[a-f0-9]{12}|presubmit-recovery(?:-[a-f0-9]{12})?))?\.claim\.json', path.name)
            if not match:
                return 'RPA_QUEUE_IDENTITY_INVALID'
            execution_id, suffix = match.groups()
            claim = json.loads(path.read_text())
            if execution_id in tickets:
                ticket, request_path = tickets[execution_id]
                if (claim.get('identity') != ticket['identity'] or claim.get('execution_id') != execution_id
                        or Path(claim.get('request_path', '')).resolve() != request_path):
                    return 'RPA_QUEUE_IDENTITY_INVALID'
            else:
                # A superseded attempt whose ticket was cleaned up when a later
                # attempt completed in the same job directory may leave a
                # historical recovery claim. Accept it only when its archived
                # request matches verbatim and the directory's active response
                # is already completed.
                req_path = Path(claim.get('request_path', ''))
                if (claim.get('execution_id') != execution_id
                        or not re.fullmatch(r'[a-f0-9]{64}', str(claim.get('identity', '')))
                        or req_path.is_symlink()
                        or not req_path.resolve().is_relative_to(output.resolve())
                        or req_path.name != 'background_image_request.json'
                        or not req_path.is_file()):
                    return 'RPA_QUEUE_IDENTITY_INVALID'
                cur_req = json.loads(req_path.read_text())
                cur_resp_path = req_path.parent / 'rpa_response.json'
                if cur_resp_path.is_symlink() or not cur_resp_path.is_file():
                    return 'RPA_QUEUE_IDENTITY_INVALID'
                cur_resp = json.loads(cur_resp_path.read_text())
                if (cur_resp.get('status') != 'completed'
                        or cur_resp.get('execution_id') != cur_req.get('execution_id')
                        or cur_resp.get('identity') != cur_req.get('identity')):
                    return 'RPA_QUEUE_IDENTITY_INVALID'
                archived_match = False
                for attempt_file in req_path.parent.glob('background_image_request_attempt_*.json'):
                    if attempt_file.is_symlink() or not attempt_file.is_file():
                        continue
                    archived_req = json.loads(attempt_file.read_text())
                    if (archived_req.get('execution_id') == execution_id
                            and archived_req.get('identity') == claim.get('identity')):
                        archived_match = True
                        break
                if not archived_match:
                    return 'RPA_QUEUE_IDENTITY_INVALID'
            if suffix:
                expected_action = ('resume_download_only' if suffix.startswith('download-recovery') else
                                   'resume_send_only' if suffix.startswith('send-recovery') else 'resume_before_submit')
                if claim.get('action') != expected_action or claim.get('paid_requests') != 0:
                    return 'RPA_QUEUE_IDENTITY_INVALID'
                fingerprint = re.search(r'-([a-f0-9]{12})$', suffix)
                if fingerprint and claim.get('handler_fingerprint') != fingerprint.group(1):
                    return 'RPA_QUEUE_IDENTITY_INVALID'
                if suffix in {'download-recovery-ack-frame','download-recovery-ack-rebind'} and (
                        not re.fullmatch(r'[a-f0-9]{12}',str(claim.get('handler_fingerprint','')))
                        or claim.get('budget_reservation_reused') is not True):
                    return 'RPA_QUEUE_IDENTITY_INVALID'
        return None
    except (OSError, ValueError, TypeError, KeyError):
        return 'RPA_QUEUE_IDENTITY_INVALID'


def _accepted_empty_name_consumer(running, receipt, factory, *, allow_named=False):
    """Missing display name is acceptable only for the exact accepted pinned entry."""
    task_id = running.get('taskId')
    allowed_names = (APP_NAME, '') if allow_named else ('',)
    if (running.get('appId') != APP_ID or running.get('appName') not in allowed_names
            or not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', task_id)
            or receipt.is_symlink() or not receipt.is_file()):
        return None
    try:
        raw = receipt.read_bytes(); accepted = json.loads(raw)
        result = accepted.get('result') or {}
        if (accepted.get('status') != 'START_ACCEPTED' or accepted.get('app_id') != APP_ID
                or accepted.get('action') != 'START_FACTORY_CONSUMER'
                or type(accepted.get('paid_requests')) is not int or accepted.get('paid_requests') != 0
                or result.get('accepted') is not True or result.get('taskId') != task_id
                or result.get('appId') not in {None, APP_ID}):
            return None
        expected = factory/'scripts/shadowbot_factory_task.py'
        installed = _installed_entry()
        if (expected.is_symlink() or installed.is_symlink() or not expected.is_file() or not installed.is_file()
                or hashlib.sha256(expected.read_bytes()).hexdigest() != FACTORY_ENTRY_SHA256
                or hashlib.sha256(installed.read_bytes()).hexdigest() != FACTORY_ENTRY_SHA256):
            raise ValueError('RPA_FACTORY_ENTRY_CHANGED')
        return {'app_id': APP_ID, 'task_id': task_id, 'basis': 'accepted_task_and_verified_entry',
                'entry_sha256': FACTORY_ENTRY_SHA256, 'receipt_sha256': hashlib.sha256(raw).hexdigest()}
    except (OSError, json.JSONDecodeError, TypeError, AttributeError):
        return None


def ensure_factory_consumer(storage_root, factory_root, task_id, *, client=None, probe_only=False, prepare_probe=None, expected_business_recovery=None, verify_late_download=None):
    """Called only by the one-click repair after current-task authorization."""
    storage, factory = Path(storage_root).resolve(), Path(factory_root).resolve()
    output=storage/"rpa"
    if probe_only and (output.is_symlink() or not output.resolve().is_relative_to(storage)):
        return {"ready":False,"error_code":"RPA_QUEUE_IDENTITY_INVALID","message":"影刀队列根目录无效；未启动消费者"}
    output.mkdir(parents=True,exist_ok=True)
    with (output/"consumer-repair.lock").open("a") as lock:
        lock_file(lock)
        receipt=output/"consumer-repair.json"
        late_download = (isinstance(expected_business_recovery, dict)
                         and expected_business_recovery.get('late_bound_image_recovery') is True)
        if expected_business_recovery is not None:
            blocked = unresolved_business_tickets(storage, allowed_system_presubmit=expected_business_recovery)
            if blocked:
                return {"ready":False,"error_code":blocked,"message":"存在其它未确认业务票据或原票据已变化；未启动消费者"}
            if late_download and Path(expected_business_recovery['request_path']).parent.parent.parent.name != task_id:
                return {"ready":False,"error_code":"RPA_BUSINESS_RECOVERY_TASK_CHANGED",
                        "message":"仅下载恢复与当前任务身份不一致；未观察或启动业务"}
        if probe_only:
            blocked = unresolved_business_tickets(storage)
            if blocked:
                return {"ready":False,"error_code":blocked,"message":"影刀队列存在未确认业务票据；未启动消费者，也未发送提示词"}
        client=client or ShadowbotLocalClient()
        state=client.request("GET","/api/v1/system/state")
        if not state.get("loggedIn"):
            return {"ready":False,"error_code":"RPA_LOGIN_REQUIRED","message":"影刀尚未登录；未启动消费者"}
        running=state.get("task",{}).get("running")
        queue_length=state.get("task",{}).get("queueLength",0)
        def late_start_verified():
            try:
                from app.integrations import factory_shadowbot_chatgpt as desktop
                _, request = desktop.read_request(Path(expected_business_recovery['request_path']))
                return (callable(verify_late_download) and verify_late_download() is True
                        and desktop._configured_probe_conversation(request['chatgpt_url'])
                        and not unresolved_business_tickets(storage, allowed_system_presubmit=expected_business_recovery))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return False
        if running or queue_length:
            if (late_download and not queue_length and isinstance(running, dict)
                    and running.get('appId') == APP_ID and running.get('appName') in (APP_NAME, '')):
                try:
                    consumer_identity = _accepted_empty_name_consumer(running, receipt, factory, allow_named=True)
                except ValueError:
                    return {"ready":False,"error_code":"RPA_FACTORY_ENTRY_CHANGED",
                            "message":"迟到图片的现有消费者入口未通过固定哈希核验；未接续业务"}
                if consumer_identity is None:
                    return {"ready":False,"error_code":"RPA_TASK_ALREADY_RUNNING",
                            "message":"空名称消费者缺少同身份启动回执；未接续仅下载恢复"}
                # The GET can race a ticket or permit change. Revalidate the
                # exact exception and every other queue entry before observing.
                blocked = unresolved_business_tickets(storage, allowed_system_presubmit=expected_business_recovery)
                if blocked:
                    return {"ready":False,"error_code":blocked,
                            "message":"仅下载票据或其它业务状态已变化；未接续业务"}
                if not late_start_verified():
                    return {"ready":False,"error_code":"RPA_LATE_DOWNLOAD_EVIDENCE_CHANGED",
                            "message":"原票据、人工审核或固定对话未通过复核；未接续或重新生成"}
                return {"ready":False,"observe_recovery":True,"paid_requests":0,
                        "consumer_identity":consumer_identity,
                        "message":"已核验现有 Factory 消费者与原票据，仅等待原图下载；未投递探针、重启或重新生成"}
            if (expected_business_recovery is not None and not queue_length and isinstance(running, dict)
                    and running.get('appId') == APP_ID and running.get('appName') == APP_NAME and running.get('taskId')):
                expected=factory/"scripts/shadowbot_factory_task.py"
                installed=_installed_entry()
                if (not expected.is_file() or not installed.is_file()
                        or hashlib.sha256(expected.read_bytes()).digest()!=hashlib.sha256(installed.read_bytes()).digest()):
                    return {"ready":False,"error_code":"RPA_FACTORY_ENTRY_CHANGED","message":"影刀 Factory 入口与项目源码不一致；未接续业务"}
                return {"ready":False,"observe_recovery":True,"paid_requests":0,
                        "message":"现有 Factory 消费者运行中，等待原票据安全恢复；不启动第二个任务"}
            # The official API exposes appId/appName for a running task. Only
            # the exact Factory loop may receive another *unpaid* probe; never
            # modify or start another Shadowbot task.
            if (probe_only and not queue_length and isinstance(running, dict)
                    and running.get('appId') == APP_ID and running.get('appName') in (APP_NAME, '')
                    and running.get('taskId') and prepare_probe is not None):
                consumer_identity = None
                if running.get('appName') == '':
                    try:
                        consumer_identity = _accepted_empty_name_consumer(running, receipt, factory)
                    except ValueError:
                        return {"ready":False,"error_code":"RPA_FACTORY_ENTRY_CHANGED","message":"空名称影刀任务的 Factory 入口未通过精确哈希核验；未投递探针"}
                    if consumer_identity is None:
                        return {"ready":False,"error_code":"RPA_TASK_ALREADY_RUNNING","message":"现有空名称任务缺少同身份启动证据；未投递探针或启动其它任务"}
                expected=factory/"scripts/shadowbot_factory_task.py"
                installed=_installed_entry()
                if (not expected.is_file() or not installed.is_file()
                        or hashlib.sha256(expected.read_bytes()).digest()!=hashlib.sha256(installed.read_bytes()).digest()):
                    return {"ready":False,"error_code":"RPA_FACTORY_ENTRY_CHANGED","message":"影刀 Factory 入口与项目源码不一致；未投递探针"}
                try:
                    prepare_probe(consumer_running=True)
                except ValueError as exc:
                    return {"ready":False,"error_code":str(exc),"message":"正在运行的影刀无法安全更换旧对话探针；保留原记录"}
                blocked = unresolved_business_tickets(storage)
                if blocked:
                    return {"ready":False,"error_code":blocked,"message":"影刀队列状态已变化；未启动或恢复业务请求"}
                return {"ready":False,"observe_probe":True,"paid_requests":0,
                        **({'consumer_identity':consumer_identity} if consumer_identity else {}),
                        "message":"已向正在运行的 Factory 消费者投递无付费探针；未启动第二个影刀任务"}
            # Any existing task owns the desktop slot. Never start a parallel loop.
            return {"ready":False,"error_code":"RPA_TASK_ALREADY_RUNNING","message":"影刀已有任务执行；仅等待现有消费者探针，不并行启动"}
        if late_download:
            if not late_start_verified():
                return {"ready":False,"error_code":"RPA_LATE_DOWNLOAD_EVIDENCE_CHANGED",
                        "message":"原票据、人工审核或固定对话未通过复核；未启动消费者或重新生成"}
        from app.integrations import factory_shadowbot_chatgpt as desktop
        from app.integrations.background_skip import skipped_ticket_requests
        skipped = skipped_ticket_requests(desktop.rpa_database_path(), storage)
        for ticket_path in (output/"rpa_queue").glob("*.json"):
            if ".claim" in ticket_path.name:
                continue
            ticket=json.loads(ticket_path.read_text())
            request_path=Path(ticket["request_path"]).resolve()
            if not request_path.is_relative_to(output) or request_path.name!="background_image_request.json":
                raise ValueError("RPA_QUEUE_IDENTITY_INVALID")
            request=json.loads(request_path.read_text())
            if request.get("action")=="probe":
                continue
            if skipped.get(request.get('execution_id')) == {'identity':request.get('identity'),'request_path':str(request_path)}:
                continue
            if task_id in request_path.parts:
                continue
            response_path=request_path.parent/"rpa_response.json"
            response=json.loads(response_path.read_text()) if response_path.is_file() else {}
            if (response.get("status")!="completed" or response.get("identity")!=request.get("identity")
                    or response.get("execution_id")!=request.get("execution_id")):
                return {"ready":False,"error_code":"RPA_OTHER_PENDING_REQUEST","message":"影刀队列存在其它任务未确认请求；保留队列，不启动全局消费者"}
        if receipt.is_file():
            previous=json.loads(receipt.read_text())
            if previous.get("status")=="START_REQUESTED":
                return {"ready":False,"error_code":"RPA_START_RESULT_UNKNOWN","message":"影刀启动请求回执未知；保留原请求，不重复启动消费者"}
            if (probe_only or expected_business_recovery is not None) and previous.get('status') == 'START_ACCEPTED':
                result = previous.get('result') or {}
                task_id_old = result.get('taskId')
                if (previous.get('app_id') != APP_ID or result.get('accepted') is not True
                        or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', str(task_id_old or ''))):
                    return {"ready":False,"error_code":"RPA_START_RESULT_UNKNOWN","message":"已接受的影刀任务身份不完整；不重复启动"}
                try:
                    prior = client.request('GET', '/api/v1/tasks/' + str(task_id_old))
                    terminal = (prior.get('taskId') == task_id_old and prior.get('appId') == APP_ID
                                and str(prior.get('status', '')).lower() in {'completed','success','failed','cancelled','canceled','stopped','error'})
                except ShadowbotRejected as exc:
                    # Shadowbot prunes old tasks. A recent 404 can be an API
                    # propagation delay; only an old 404 plus a second idle
                    # observation permits a new start.
                    terminal = False
                    if str(exc) == 'RPA_LOCAL_API_REJECTED_4041' and time.time()-receipt.stat().st_mtime > 120:
                        second = client.request('GET', '/api/v1/system/state')
                        terminal = (second.get('loggedIn') is True and not second.get('task', {}).get('running')
                                    and not second.get('task', {}).get('queueLength', 0))
                if not terminal:
                    return {"ready":False,"error_code":"RPA_START_ACCEPTED_PENDING","message":"影刀上次启动已接受但尚未证实结束；等待状态同步，不重复启动"}
        # Confirm the intended installed code module before changing Studio.
        expected=factory/"scripts/shadowbot_factory_task.py"
        installed=_installed_entry()
        if (not expected.is_file() or not installed.is_file()
                or hashlib.sha256(expected.read_bytes()).digest()!=hashlib.sha256(installed.read_bytes()).digest()
                or late_download and (expected.is_symlink() or installed.is_symlink()
                    or hashlib.sha256(expected.read_bytes()).hexdigest()!=FACTORY_ENTRY_SHA256)):
            return {"ready":False,"error_code":"RPA_FACTORY_ENTRY_CHANGED","message":"影刀 Factory 入口与项目源码不一致；未启动其它流程"}
        # Never synchronize or close an unrelated application being edited.
        studio=any(row.get("page")=="pages/Studio" for row in state.get("rendererWindows",[]))
        if studio:
            current=client.request("GET","/api/v1/operator/app/current")
            if current.get("appId")!=APP_ID or current.get("name")!=APP_NAME:
                return {"ready":False,"error_code":"RPA_OTHER_APP_EDITING","message":"影刀正在编辑其它应用；保留窗口，不改变其它流程"}
            if any(row.get("page")=="pages/StudioDebugController" for row in state.get("rendererWindows",[])):
                return {"ready":False,"error_code":"RPA_FACTORY_DEBUG_SESSION_ACTIVE","paid_requests":0,
                    "message":"影刀的「VideoAutomationStudio 背景队列」仍在调试运行。请点击调试控制条上的停止，再在背景页点一键修复。原图片票据已保留。"}
        if probe_only and prepare_probe is not None:
            prepare_probe()  # The desktop slot is idle and no business ticket is unresolved.
        if studio:
            try:
                client.request("POST","/api/v1/operator/app/current/save")
                client.request("POST","/api/v1/operator/app/current/sync-close")
            except ShadowbotRejected as exc:
                if str(exc) != "RPA_LOCAL_API_REJECTED_4091":
                    raise
                # The debug controller can open after the first status read.
                # Do not start a main flow until the application is truly idle.
                latest = client.request("GET","/api/v1/system/state")
                windows = {row.get("page") for row in latest.get("rendererWindows",[])}
                if "pages/StudioDebugController" in windows:
                    return {"ready":False,"error_code":"RPA_FACTORY_DEBUG_SESSION_ACTIVE","paid_requests":0,
                        "message":"影刀调试占用编辑器，请停止当前 Factory 调试后再点一键修复；原图片票据已保留。"}
                if ("pages/Studio" in windows or latest.get("loggedIn") is not True
                        or latest.get("task",{}).get("running") or latest.get("task",{}).get("queueLength",0)):
                    return {"ready":False,"error_code":"RPA_FACTORY_EDITOR_BUSY","paid_requests":0,
                        "message":"影刀未确认关闭 Factory 编辑器。请关闭编辑器后再点一键修复；保留原票据，未重复启动。"}
        if probe_only:
            blocked = unresolved_business_tickets(storage)
            if blocked:
                return {"ready":False,"error_code":blocked,"message":"影刀队列状态已变化；未启动消费者，也未发送提示词"}
        if expected_business_recovery is not None:
            blocked = unresolved_business_tickets(storage, allowed_system_presubmit=expected_business_recovery)
            if blocked:
                return {"ready":False,"error_code":blocked,"message":"原票据或其它业务状态已变化；未启动消费者"}
        if late_download:
            if not late_start_verified():
                return {"ready":False,"error_code":"RPA_LATE_DOWNLOAD_EVIDENCE_CHANGED",
                        "message":"启动前原票据或审核身份变化；未启动消费者或重新生成"}
            current = client.request("GET", "/api/v1/system/state")
            if (current.get('loggedIn') is not True or current.get('task',{}).get('running')
                    or current.get('task',{}).get('queueLength',0)):
                return {"ready":False,"error_code":"RPA_TASK_ALREADY_RUNNING",
                        "message":"影刀状态已变化；未重复启动消费者"}
        intent={"status":"START_REQUESTED","app_id":APP_ID,"action":"START_FACTORY_CONSUMER","paid_requests":0}
        write_json(receipt,intent)
        try:
            result=client.request("POST","/api/v1/tasks",{"appId":APP_ID,"appType":"developed","inputs":{}})
        except ShadowbotRejected:
            write_json(receipt,{**intent,"status":"REJECTED"})
            raise
        # Network/unknown outcomes intentionally leave START_REQUESTED in place.
        write_json(receipt,{**intent,"status":"START_ACCEPTED","result":result})
        return {"ready":False,"started":True,"app_id":APP_ID,"known_bug_id":"BG-RPA-CONSUMER",'paid_requests':0,
            "message":"已通过影刀官方本机接口启动 Factory 主流程；未创建付费生成请求","result":result}
