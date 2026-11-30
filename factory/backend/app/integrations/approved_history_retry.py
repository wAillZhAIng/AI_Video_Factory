"""Explicitly authorized re-arm of one proven pre-input recovery chain.

All old receipts and claims are retained in a durable journal. No provider call
or fee reservation occurs here. Ordinary unknown requests never enter this path.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, value):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.pending')
    with temp.open('w') as f:
        json.dump(value,f,ensure_ascii=False,sort_keys=True); f.flush(); os.fsync(f.fileno())
    os.replace(temp,path)
    fd=os.open(path.parent,os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def _load_prover():
    path=Path(__file__).with_name('history_retry_proof.py')
    spec=importlib.util.spec_from_file_location('factory_history_retry_proof',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def approval(storage, proof):
    try:
        p=Path(storage)/'rpa/history_retry_authorizations.json'
        if p.is_symlink() or not p.is_file():return False
        data=json.loads(p.read_text()).get(proof['execution_id'],{})
        return (data.get('status')=='APPROVED' and data.get('scope')=='SAME_TICKET_RETRY_WITH_DUPLICATE_RISK_ACCEPTED'
            and all(data.get(k)==proof.get(k) for k in ('identity','execution_id','current_response_sha256','source_response_sha256')))
    except (OSError,ValueError,KeyError,TypeError):return False


def journal_path(storage, execution):
    if len(execution)!=32 or any(x not in '0123456789abcdef' for x in execution):raise ValueError('INVALID_EXECUTION')
    return Path(storage)/'rpa/approved-history-retries'/execution/'journal.json'


def read_journal(storage, execution):
    p=journal_path(storage,execution)
    if p.is_symlink() or p.parent.is_symlink() or not p.is_file():return None
    j=json.loads(p.read_text())
    if j.get('execution_id')!=execution or j.get('status') not in {'PREPARED','REARMED'}:return None
    if not approval(storage,j) or len(j.get('files',[]))!=4:return None
    base=p.parent.resolve()
    for row in j['files']:
        archived=base/row['backup']
        if archived.parent!=base or archived.is_symlink() or not archived.is_file() or sha(archived)!=row['sha256']:return None
    return j


def pending_for_task(storage, task_id):
    try:
        root=Path(storage)/'rpa/approved-history-retries'
        matches=[]
        for p in root.glob('*/journal.json'):
            j=read_journal(storage,p.parent.name)
            if j and j.get('task_id')==task_id and j['status']=='PREPARED':matches.append(j)
        if len(matches)!=1:return None
        return matches[0]
    except (OSError,ValueError,KeyError,TypeError):return None


def prepare(storage, task_id, run_id, proof):
    storage=Path(storage).resolve();path=Path(proof['request_path']).resolve()
    if not path.is_relative_to(storage/'rpa/backgrounds'):raise ValueError('RETRY_PATH_OUTSIDE_STORAGE')
    current=_load_prover().validate_history_retry_chain(path,storage/'rpa/rpa_queue',proof)
    if not current or current['current_response_sha256']!=proof['current_response_sha256'] or current['original_response_sha256']!=proof['source_response_sha256'] or not approval(storage,proof):
        raise ValueError('HISTORY_RETRY_EVIDENCE_CHANGED')
    jp=journal_path(storage,proof['execution_id'])
    if jp.exists():
        existing=read_journal(storage,proof['execution_id'])
        if not existing or existing.get('task_id')!=task_id or existing.get('run_id')!=run_id:raise ValueError('HISTORY_RETRY_JOURNAL_CHANGED')
        return existing
    jp.parent.mkdir(parents=True,exist_ok=True)
    originals=[path.parent/'rpa_response.json',path.parent/('rpa_response_presubmit_'+proof['source_response_sha256'][:16]+'.json'),
        path.parent/'one_click_download_repair.json',storage/'rpa/rpa_queue'/(proof['execution_id']+'.presubmit-recovery.claim.json')]
    rows=[]
    for index,p in enumerate(originals):
        name='receipt-'+str(index)+'.json';target=jp.parent/name;raw=p.read_bytes()
        if target.exists():
            if target.is_symlink() or target.read_bytes()!=raw:raise ValueError('HISTORY_RETRY_BACKUP_CHANGED')
        else:
            with target.open('xb') as f:f.write(raw);f.flush();os.fsync(f.fileno())
        rows.append({'active':str(p),'backup':name,'sha256':hashlib.sha256(raw).hexdigest()})
    j={**proof,'task_id':task_id,'run_id':run_id,'status':'PREPARED','request_sha256':sha(path),'files':rows}
    write(jp,j)
    return j


def resume(storage, execution):
    storage=Path(storage).resolve();j=read_journal(storage,execution)
    if not j:raise ValueError('HISTORY_RETRY_JOURNAL_INVALID')
    path=Path(j['request_path']).resolve();jp=journal_path(storage,execution)
    if not path.is_relative_to(storage/'rpa/backgrounds') or sha(path)!=j['request_sha256']:raise ValueError('HISTORY_RETRY_REQUEST_CHANGED')
    # Each move is repeatable after a crash. A previous receipt is never erased.
    for index,row in enumerate(j['files']):
        p=Path(row['active']);retired=jp.parent/('retired-'+str(index)+'.json')
        expected=(path.parent/'rpa_response.json' if index==0 else path.parent/('rpa_response_presubmit_'+j['source_response_sha256'][:16]+'.json') if index==1 else path.parent/'one_click_download_repair.json' if index==2 else storage/'rpa/rpa_queue'/(execution+'.presubmit-recovery.claim.json'))
        if p!=expected:raise ValueError('HISTORY_RETRY_JOURNAL_PATH_CHANGED')
        if retired.is_symlink():raise ValueError('HISTORY_RETRY_ARCHIVE_SYMLINK')
        if retired.exists():
            if sha(retired)!=row['sha256']:raise ValueError('HISTORY_RETRY_ARCHIVE_CHANGED')
            continue
        if not p.is_file() or p.is_symlink() or sha(p)!=row['sha256']:raise ValueError('HISTORY_RETRY_ACTIVE_CHANGED')
        os.replace(p,retired)
    response=path.parent/'rpa_response.json';original=jp.parent/j['files'][1]['backup']
    if response.exists() and sha(response)!=j['source_response_sha256']:raise ValueError('HISTORY_RETRY_RESPONSE_CHANGED')
    if not response.exists():
        temp=response.with_suffix('.restore')
        with temp.open('wb') as f:f.write(original.read_bytes());f.flush();os.fsync(f.fileno())
        os.replace(temp,response)
    j['status']='REARMED';write(jp,j)
    return j


def permit_id(storage, request_path, request):
    try:
        j=read_journal(storage,request['execution_id'])
        if (not j or j['status']!='REARMED' or j['identity']!=request['identity']
                or Path(j['request_path']).resolve()!=Path(request_path).resolve()):return None
        return j['current_response_sha256']
    except (OSError,ValueError,KeyError,TypeError):return None


def authorized_before_send(storage, request_path, request):
    try:
        p=Path(request_path);j=read_journal(storage,request['execution_id'])
        permit=json.loads((p.parent/'one_click_download_repair.json').read_text())
        return (j is not None and j['status']=='REARMED' and j['identity']==request['identity']
            and sha(p)==j['request_sha256'] and (sha(p.parent/'rpa_response.json')==j['source_response_sha256'] or window_retry_proof(storage,p,request))
            and permit.get('approved_history_retry_id')==j['current_response_sha256'])
    except (OSError,ValueError,KeyError,TypeError):return False


def window_retry_proof(storage, request_path, request):
    """Exact authorized SDK window lookup failure; live draft/history rechecked later."""
    try:
        p=Path(request_path);j=read_journal(storage,request['execution_id'])
        if not j or j['status']!='REARMED' or j['identity']!=request['identity'] or sha(p)!=j['request_sha256']:return False
        values={n:json.loads((p.parent/n).read_text()) for n in ['rpa_response.json','rpa_submit_receipt.json','rpa_presubmit_checkpoint.json','rpa_ui_state.json']}
        if any(any(v.get(k)!=request[k] for k in ['identity','execution_id']) for n,v in values.items() if n!='rpa_ui_state.json'):return False
        if values['rpa_ui_state.json'].get('identity')!=request['identity']:return False
        response=values['rpa_response.json'];receipt=values['rpa_submit_receipt.json'];checkpoint=values['rpa_presubmit_checkpoint.json'];ui=values['rpa_ui_state.json']
        direct_window=(response.get('handler_fingerprint')=='5e9708358b97' and str(response.get('error','')).replace('\r\n','\n').startswith('Message:未找到窗口\nCode:100,StackTrace:'))
        history_wait=False
        if response.get('handler_fingerprint')=='5f1a8fdfc79c' and response.get('error')=='UNKNOWN_EXTERNAL_REQUEST: 固定对话历史未确认或已有相同提示词；未再次发送':
            for archived in journal_path(storage,request['execution_id']).parent.glob('send-failure-*.json'):
                old=json.loads(archived.read_text())
                if (archived.name=='send-failure-'+sha(archived)+'.json' and old.get('handler_fingerprint')=='5e9708358b97'
                    and old.get('identity')==request['identity'] and old.get('execution_id')==request['execution_id']
                    and str(old.get('error','')).replace('\r\n','\n').startswith('Message:未找到窗口\nCode:100,StackTrace:')):history_wait=True
        return (response.get('status')=='failed' and (direct_window or history_wait)
            and response.get('budget_reservation_reused') is True and response.get('recovery')=='before_submit'
            and receipt.get('status')=='click_pending' and receipt.get('baseline_turn_keys')==checkpoint.get('turn_keys')
            and checkpoint.get('status')=='verified_not_submitted' and checkpoint.get('instruction_count')==0
            and bool(checkpoint.get('turn_keys')) and ui.get('status')=='submitting'
            and all(v.get(k,'').rstrip('/')==request['chatgpt_url'].rstrip('/') for v,k in [(response,'conversation_url'),(receipt,'conversation_url'),(checkpoint,'url'),(ui,'conversation_url')])
            and not any((p.parent/n).exists() for n in ['rpa_generated_image.json','background.png','chatgpt_background.png']))
    except (OSError,ValueError,KeyError,TypeError):return False
