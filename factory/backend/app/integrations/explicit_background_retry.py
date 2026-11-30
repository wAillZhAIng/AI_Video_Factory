"""Strict evidence contracts for one explicitly authorized BG10 retry.

No network, business writes or provider calls occur in this module.  Callers
must keep the original request and its unknown outcome unchanged.
"""
import hashlib
import json
import re
from pathlib import Path

POLICY = 'bg10-explicit-risk-new-submit-v1'
ACTION = 'approved_background_retry'
TASK = 'tsk-20261030133950088911-5488ce0a'
ORIGINAL_RUN = 'run-20261104113022991255-4c65f8b1'
ORIGINAL_EXEC = '8976e1039e96451894e7227173c3b1ac'
PROMPT = 'prompt-20261103165557647426-48a50da8'
INSTRUCTION_SHA = '8f0d172517532fa2415199d037d56ccadf479b12bf4ae91ce43e588b0e565ad4'
ORIGINAL_IDENTITY = 'dc6a5601892a39c3d2e759ae9b995d0599997035545f400e49cb5a254a268072'
CHAT = 'https://chatgpt.com/c/00000000-0000-0000-0000-000000000000'
SHA = re.compile(r'^[a-f0-9]{64}$')
EXEC = re.compile(r'^[a-f0-9]{32}$')
KEYS = ('task_id','prompt_id','original_run_id','original_execution_id','original_identity',
        'instruction_sha256','conversation_url','batch_id','queue_id','cursor','source_asset_id',
        'source_sha256','person_asset_id','rgb_sha256','alpha_sha256','manifest_sha256',
        'manual_review_id','first_review_id','watermark_review_id','watermark_fingerprint',
        'original_request_sha256','original_ack_sha256','original_checkpoint_sha256',
        'original_prompt_turn_key','original_ui_sha256','original_claim_sha256','original_ticket_sha256','original_response_sha256','original_archived_response_sha256',
        'original_download_claim_sha256','original_version_claim_sha256','original_initial_diagnostic_sha256','original_diagnostic_sha256',
        'original_reservation_authorization_id','original_reservation_key','original_reservation_entry_sha256')

def require(value, message='EXPLICIT_RETRY_EVIDENCE_INVALID'):
    if not value: raise ValueError(message)

def digest(value):
    return hashlib.sha256(json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def once_key(binding):
    require(isinstance(binding,dict) and all(k in binding and binding[k] not in (None,'') for k in KEYS))
    require(binding['task_id']==TASK and binding['prompt_id']==PROMPT and binding['original_run_id']==ORIGINAL_RUN
            and binding['original_execution_id']==ORIGINAL_EXEC and binding['original_identity']==ORIGINAL_IDENTITY
            and binding['instruction_sha256']==INSTRUCTION_SHA and binding['conversation_url']==CHAT
            and binding['original_prompt_turn_key']=='5f6d6fda-732c-4bc2-8283-7270e308a217')
    for k in KEYS:
        if k.endswith('_sha256') or k=='watermark_fingerprint': require(bool(SHA.fullmatch(str(binding[k]))))
    require(type(binding['cursor']) is int and binding['cursor']>=0)
    return digest({'policy':POLICY,'binding':{k:binding[k] for k in KEYS}})

def retry_identity(binding):
    require(binding.get('new_identity')==binding.get('original_identity')==ORIGINAL_IDENTITY)
    require(binding.get('once_key')==once_key(binding))
    return ORIGINAL_IDENTITY

def _read(path, max_size=16*1024*1024):
    p=Path(path);require(not p.is_symlink() and p.is_file())
    with p.open('rb') as f:
        data=f.read(max_size+1)
    require(0<len(data)<=max_size)
    return data

def _doc(path):
    result=json.loads(_read(path));require(isinstance(result,dict));return result

def validate_retry_permission(request_path,permit_path,expected_binding):
    require(isinstance(expected_binding,dict));b=expected_binding
    identity=retry_identity(b);require(bool(EXEC.fullmatch(str(b.get('new_execution_id') or ''))))
    require(b['new_execution_id']!=ORIGINAL_EXEC and b.get('consent_id') and b.get('new_run_id'))
    request_path=Path(request_path);permit_path=Path(permit_path)
    original_path=Path(b['original_files']['request']);original=_doc(original_path)
    old_state=_doc(original_path.parent/'background_image.json')
    require(str(request_path)==b.get('new_request_path') and permit_path==request_path.parent/'approved_background_retry_permit.json')
    raw=_read(request_path);request=json.loads(raw);permit=_doc(permit_path)
    common={'action':ACTION,'identity':identity,'execution_id':b['new_execution_id'],'once_key':b['once_key'],
            'consent_id':b['consent_id'],'task_id':TASK,'prompt_id':PROMPT}
    require(request.get('schema')=='factory.approved-background-retry-request.v1'
            and permit.get('schema')=='factory.approved-background-retry-permit.v1'
            and all(request.get(k)==v and permit.get(k)==v for k,v in common.items())
            and request.get('binding')==b and permit.get('binding')==b
            and request.get('original_execution_id')==ORIGINAL_EXEC
            and request.get('chatgpt_url')==CHAT and request.get('conversation_url')==CHAT
            and request.get('instruction_sha256')==INSTRUCTION_SHA
            and isinstance(request.get('instruction'),str) and request['instruction']==original.get('instruction')
            and hashlib.sha256(json.dumps({'instruction':request['instruction'],'app_id':old_state.get('app_id')},ensure_ascii=False,sort_keys=True).encode()).hexdigest()==identity
            and hashlib.sha256(' '.join(request['instruction'].split()).encode()).hexdigest()==INSTRUCTION_SHA
            and permit.get('request_sha256')==hashlib.sha256(raw).hexdigest()
            and permit.get('max_submissions')==1
            and str(request.get('download_dir'))==str(request_path.parent)
            and str(request.get('response_path'))==str(request_path.parent/'rpa_response.json'))
    for name in ('new_reservation_key','new_reservation_authorization_id','new_reservation_entry_sha256'):
        require(isinstance(permit.get(name),str) and permit[name])
    require(bool(SHA.fullmatch(permit['new_reservation_entry_sha256']))
            and all(permit[name]==b.get(name) for name in ('new_reservation_key','new_reservation_authorization_id','new_reservation_entry_sha256')))
    return request

def _one(rows, identifier):
    found=[r for r in rows if isinstance(r,dict) and r.get('id')==identifier];require(len(found)==1);return found[0]

def _review(state,b,review_id,asset_id):
    row=_one(state.get('reviews',[]),review_id)
    require(row.get('task_id')==b['task_id'] and row.get('asset_id')==asset_id and row.get('status')=='approved')
    relevant=[x for x in state.get('reviews',[]) if x.get('task_id')==b['task_id'] and x.get('asset_id')==asset_id]
    def order(x):
        parts=str(x[1].get('id') or '').split('-');created=''.join(c for c in str(x[1].get('created_at') or '') if c.isdigit())[:20]
        return created or (parts[1] if len(parts)>1 and parts[1].isdigit() else ''),x[0]
    require(relevant and max(enumerate(relevant),key=order)[1].get('id')==review_id)
    require(any(a.get('task_id')==b['task_id'] and a.get('action')=='review.approve' and a.get('entity_id')==review_id for a in state.get('audits',[])))

def _file_sha(path):
    path=Path(path);require(not path.is_symlink() and path.is_file());h=hashlib.sha256()
    with path.open('rb') as f:
        while True:
            block=f.read(1024*1024)
            if not block:break
            h.update(block)
    return h.hexdigest()


def _verify_original_artifacts(b, storage_root):
    root=Path(storage_root).resolve();directory=root/'rpa'/'backgrounds'/TASK/'25da467d3069fcf354ca4ef2598b9e8028b823e57a80005e6a410d66635aeb4e'/'BG10'
    files=b.get('original_files') or {}
    expected={
        'request':(directory/'background_image_request.json','original_request_sha256'),
        'ack':(directory/'rpa_submit_receipt.json','original_ack_sha256'),
        'checkpoint':(directory/'rpa_presubmit_checkpoint.json','original_checkpoint_sha256'),
        'ui':(directory/'rpa_ui_state.json','original_ui_sha256'),
        'ticket':(root/'rpa'/'rpa_queue'/(ORIGINAL_EXEC+'.json'),'original_ticket_sha256'),
        'claim':(root/'rpa'/'rpa_queue'/(ORIGINAL_EXEC+'.claim.json'),'original_claim_sha256'),
        'download_claim':(root/'rpa'/'rpa_queue'/(ORIGINAL_EXEC+'.download-recovery.claim.json'),'original_download_claim_sha256'),
        'version_claim':(root/'rpa'/'rpa_queue'/(ORIGINAL_EXEC+'.download-recovery-907b78c51b2f.claim.json'),'original_version_claim_sha256'),
        'response':(directory/'rpa_response.json','original_response_sha256'),
        'archived_response':(directory/'rpa_response_download_recovery_483c64d578746dc1.json','original_archived_response_sha256'),
        'initial_diagnostic':(directory/'rpa_dom_diagnostic_1793792515841696000.json','original_initial_diagnostic_sha256'),
        'diagnostic':(directory/'rpa_dom_diagnostic_1793802066435834000.json','original_diagnostic_sha256'),
    }
    require(set(files)==set(expected) and b.get('original_request_path')==files.get('request')
            and not any(p.is_symlink() for p in (directory,directory.parent,directory.parent.parent,root/'rpa'/'rpa_queue')))
    for name,(path,hash_field) in expected.items():
        require(files[name]==str(path) and hashlib.sha256(_read(path)).hexdigest()==b[hash_field])
    req=_doc(expected['request'][0]);ack=_doc(expected['ack'][0]);checkpoint=_doc(expected['checkpoint'][0]);ui=_doc(expected['ui'][0]);claim=_doc(expected['claim'][0])
    for row in (req,ack,checkpoint,claim):
        require(row.get('execution_id')==ORIGINAL_EXEC and row.get('identity')==ORIGINAL_IDENTITY)
    require(ui.get('identity')==ORIGINAL_IDENTITY)
    for name in ('ticket','download_claim','version_claim'):
        row=_doc(expected[name][0]);require(row.get('execution_id')==ORIGINAL_EXEC and row.get('identity')==ORIGINAL_IDENTITY
            and row.get('request_path')==str(expected['request'][0])
            and (name=='ticket' or row.get('action')=='resume_download_only'))
    require(req.get('chatgpt_url')==CHAT and hashlib.sha256(' '.join(req.get('instruction','').split()).encode()).hexdigest()==INSTRUCTION_SHA
            and ack.get('status')=='acknowledged' and ack.get('prompt_turn_key')=='5f6d6fda-732c-4bc2-8283-7270e308a217'
            and checkpoint.get('status')=='verified_not_submitted' and ui.get('status')=='submitted')


def _verify_reservations(b, storage_root, *, require_active):
    from datetime import datetime
    directory=Path(storage_root).resolve()/'external_budget';require(directory.is_dir() and not directory.is_symlink())
    snapshot=Path(b['original_ledger_snapshot_path']);require(snapshot==Path(b['new_request_path']).parent/'original-ledger-snapshot.json')
    previous=_checked_document(snapshot,b['original_ledger_snapshot_sha256'])
    require(previous.get('authorization_id')==b['original_reservation_authorization_id'] and isinstance(previous.get('requests'),list))
    previous_entries=[r for r in previous['requests'] if isinstance(r,dict) and r.get('family')=='background'
                      and r.get('request_key')==b['original_reservation_key']]
    require(len(previous_entries)==1 and previous_entries[0].get('status')=='RESERVED'
            and digest(previous_entries[0])==b['original_reservation_entry_sha256'])
    for prefix in ('original','new'):
        authorization=b[prefix+'_reservation_authorization_id'];key=b[prefix+'_reservation_key'];expected=b[prefix+'_reservation_entry_sha256']
        matches=[];ledgers=[]
        for path in directory.glob('*.json'):
            if path.name=='active.json':continue
            doc=_doc(path)
            if doc.get('authorization_id')!=authorization:continue
            ledgers.append(doc);require(isinstance(doc.get('requests'),list))
            matches += [x for x in doc['requests'] if isinstance(x,dict) and x.get('family')=='background' and x.get('request_key')==key]
        require(len(ledgers)==1 and len(matches)==1 and matches[0].get('status')=='RESERVED' and digest(matches[0])==expected)
        if prefix=='original':
            live=ledgers[0];old_rows=previous['requests'];rows=live['requests']
            require({k:v for k,v in live.items() if k!='requests'}=={k:v for k,v in previous.items() if k!='requests'}
                    and len(rows)>=len(old_rows) and rows[:len(old_rows)]==old_rows)
            seen=set()
            for row in rows:
                require(isinstance(row,dict) and isinstance(row.get('family'),str) and row['family'] and isinstance(row.get('request_key'),str) and row['request_key'])
                identity=(row['family'],row['request_key']);require(identity not in seen);seen.add(identity)
            for row in rows[len(old_rows):]:
                require(row.get('status')=='RESERVED' and isinstance(row.get('reserved_at'),str))
                require(datetime.fromisoformat(row['reserved_at'].replace('Z','+00:00')).tzinfo is not None)
    require(b['original_reservation_key']!=b['new_reservation_key'])
    if require_active:
        active=_doc(directory/'active.json');limits=active.get('limits');scopes=active.get('task_ids_by_family',{})
        require(isinstance(limits,dict) and isinstance(scopes,dict)
                and all(k in limits and isinstance(v,list) and all(isinstance(x,str) and x for x in v) for k,v in scopes.items()))
        task_ids=scopes.get('background',active.get('task_ids'));limit=limits.get('background')
        require(active.get('id')==b['new_reservation_authorization_id'] and active.get('status')=='APPROVED'
                and active.get('scope')!='COLLECTOR_PRODUCT_AND_SEMANTIC_ANALYSIS_ONLY' and 'background' in limits
                and (task_ids is None or isinstance(task_ids,list) and all(isinstance(x,str) for x in task_ids) and TASK in task_ids)
                and (limit is None and active.get('limit_policy')=='UNLIMITED_USER_AUTHORIZED'
                     or type(limit) is int and limit>=0))
        if limit is not None:
            used=0
            for path in directory.glob('*.json'):
                if path.name=='active.json':continue
                doc=_doc(path)
                if doc.get('authorization_id')==active['id']:
                    require(isinstance(doc.get('requests'),list));used+=sum(r.get('family')=='background' for r in doc['requests'] if isinstance(r,dict))
            # Our unique reservation is already included; do not require a second slot.
            require(used<=limit)


def _validate_retry_state(state,task,binding,storage_root,*,completed=False,verify_media=True):
    """Replay shared binding. Completed mode never widens send admission."""
    b=binding;require(b.get('once_key')==once_key(b) and task.get('id')==TASK)
    expected_request=Path(storage_root).resolve()/'rpa'/'approved_background_retries'/TASK/b['once_key']/b['new_execution_id']/'background_image_request.json'
    require(Path(b['new_request_path'])==expected_request and not any(p.is_symlink() for p in (expected_request,*expected_request.parents[:5])))
    production=task.get('context',{}).get('production',{});record=production.get('explicit_background_retry') or {}
    require(record.get('status')==('CONSUMED' if completed else 'PENDING_SUBMISSION') and record.get('authority')=='EXPLICIT_USER_CHOICE'
            and record.get('binding')==b and record.get('consent_id')==b.get('consent_id')
            and record.get('policy')==POLICY and record.get('scope')=='BG10_SAME_PROMPT_NEW_REQUEST_DUPLICATE_RISK_ACCEPTED'
            and record.get('user_message')=='允许 BG10 重新提交一次'
            and isinstance(record.get('basis'),dict) and all(b.get(k)==v for k,v in record['basis'].items())
            and not production.get('asset_family_deleted') and production.get('current_person_asset_id')==b['person_asset_id'])
    resume=record.get('preflight_resume')
    if resume:
        validate_preflight_resume(b['new_request_path'],b,expected_resume=resume,require_pending=not completed)
    guard=record.get('guard_resume')
    if guard:
        validate_guard_resume(b['new_request_path'],b,expected_guard=guard,require_pending=not completed)
    if not completed:
        require(task.get('status')=='WAITING_MANUAL' and task.get('current_stage')=='background'
                and production.get('requested_action') not in {'pause','cancel','stop'})
        waiting=production.get('waiting') or {};require(waiting.get('reason')=='UNKNOWN_EXTERNAL_REQUEST' and waiting.get('prompt_id')==PROMPT)
        require(not any(str(item.get('status') or '').upper() in {'STARTED','UNKNOWN'}
                        for item in production.get('ai_composition_checks',[]) if isinstance(item,dict)),
                'EXPLICIT_RETRY_AI_RESULT_UNCONFIRMED')
    original=_one(state.get('runs',[]),ORIGINAL_RUN)
    require(original.get('task_id')==TASK and original.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST'
            and original.get('status') in {'failed','waiting_review'})
    newrun=_one(state.get('runs',[]),b['new_run_id'])
    require(newrun.get('task_id')==TASK and newrun.get('stage')=='background'
            and newrun.get('provider')=='BackgroundRPAAdapter' and str(newrun.get('status') or '').lower() in ({'success'} if completed else {'queued','running'})
            and not newrun.get('error_code') and (not completed or newrun.get('exit_code')==0)
            and (newrun.get('resource_info') or {}).get('explicit_background_retry')=={'once_key':b['once_key'],'execution_id':b['new_execution_id']})
    if not completed:require(not any(str(r.get('status') or '').lower() in {'queued','running','verifying'} and r.get('id')!=b.get('new_run_id') for r in state.get('runs',[])))
    # The old BG09 exception must itself be replayed, not trusted by ID.
    import sys
    backend=str(Path(storage_root).resolve().parent/'backend')
    if backend not in sys.path:sys.path.insert(0,backend)
    from app.integrations.existing_background_adoption import reconciled_existing_background
    prior=reconciled_existing_background(state,task,storage_root=storage_root)
    require(prior and prior.get('original_run_id'))
    allowed={ORIGINAL_RUN,prior['original_run_id']}
    if not completed:
        tasks={row.get('id'):row for row in state.get('tasks',[]) if row.get('id')}
        for r in state.get('runs',[]):
            uncertain=(str(r.get('error_code') or '').upper().startswith('UNKNOWN_EXTERNAL')
                       or str(r.get('status') or '').upper() in {'UNKNOWN_EXTERNAL_REQUEST','UNKNOWN_EXTERNAL_RESULT'})
            if not uncertain or r.get('id') in allowed:continue
            other_id=r.get('task_id');other=tasks.get(other_id)
            quarantined=(other_id and other_id!=TASK and other and str(other.get('status') or '').upper()=='QUARANTINED'
                         and str(r.get('stage') or '').lower()=='collector' and r.get('provider')=='LegacyCollectorAdapter')
            require(quarantined,'EXPLICIT_RETRY_OTHER_UNKNOWN')
        require(not any(x.get('status') in {'QUEUED','RUNNING'} or x.get('status')=='PAUSED' and TASK in x.get('task_ids',[]) for x in state.get('batches',[])))
    batch=_one(state.get('batches',[]),b['batch_id']);require(batch.get('task_ids')==[TASK] and (completed or batch.get('status')=='COMPLETED_WITH_ERRORS'))
    group=next((q for t in state.get('tasks',[]) for q in t.get('context',{}).get('person_serial_queues',[]) if q.get('id')==b['queue_id']),None)
    require(group and type(group.get('cursor')) is int and group.get('cursor')>=b['cursor']
            and (completed or group.get('status')=='ACTIVE' and group.get('cursor')==b['cursor'])
            and group['items'][b['cursor']].get('task_id')==TASK)
    item=group['items'][b['cursor']]
    require(all(item.get(k)==b[k] for k in ('task_id','source_asset_id','source_sha256','person_asset_id','rgb_sha256','alpha_sha256','manual_review_id'))
            and not item.get('ordinary_review_id'))
    for name,kind,sha_name in (('source_asset_id','source','source_sha256'),('person_asset_id','person','rgb_sha256')):
        asset=_one(state.get('assets',[]),b[name]);require(asset.get('task_id')==TASK and asset.get('type')==kind and asset.get('registry_status')=='registered' and asset.get('sha256')==b[sha_name] and asset.get('status') not in {'failed','rejected','media_deleted'})
    person=_one(state['assets'],b['person_asset_id']);ref=person.get('legacy_reference') or {}
    require(all(ref.get(k)==b[k] for k in ('source_asset_id','source_sha256','alpha_sha256','manifest_sha256')))
    source=_one(state['assets'],b['source_asset_id'])
    latest_source=next((a for a in reversed(state['assets']) if a.get('task_id')==TASK and a.get('type')=='source'
                        and a.get('registry_status')=='registered' and (a.get('legacy_reference') or {}).get('execution_scope')!='TECHNICAL_VALIDATION'),None)
    require(latest_source and latest_source.get('id')==b['source_asset_id'])
    if verify_media:
        require(_file_sha(source.get('external_path') or source['storage_path'])==b['source_sha256']
                and _file_sha(person.get('external_path') or person['storage_path'])==b['rgb_sha256']
                and _file_sha(ref['alpha_path'])==b['alpha_sha256'] and _file_sha(ref['manifest_path'])==b['manifest_sha256'])
    manual=production.get('manual_person_review') or {};require(manual.get('review_id')==b['manual_review_id'] and manual.get('person_asset_id')==b['person_asset_id'] and manual.get('mode')=='HUMAN_PERSON_ACCEPTANCE'
            and manual.get('person_sha256')==b['rgb_sha256']
            and all(manual.get(k)==b[k] for k in ('source_asset_id','source_sha256','alpha_sha256','manifest_sha256')))
    first=production.get('first_composition') or {};require(first.get('review_id')==b['first_review_id'] and first.get('human_review')=='APPROVED' and first.get('person_asset_id')==b['person_asset_id'])
    require(first.get('status') in {'PASS','VERIFIED'} and first.get('source_sha256')==b['source_sha256']
            and first.get('rgb_sha256')==b['rgb_sha256'] and first.get('alpha_sha256')==b['alpha_sha256'])
    for key,sha_key in (('composition_asset_id','composition_sha256'),('background_asset_id','background_sha256')):
        asset=_one(state['assets'],first[key]);require(asset.get('task_id')==TASK and asset.get('registry_status')=='registered'
            and asset.get('status') not in {'failed','rejected','media_deleted'} and asset.get('sha256')==first[sha_key]
            and (not verify_media or _file_sha(asset.get('external_path') or asset['storage_path'])==first[sha_key]))
    _review(state,b,b['manual_review_id'],b['person_asset_id']);_review(state,b,b['first_review_id'],first['composition_asset_id'])
    watermark_records=task.get('context',{}).get('source_watermark_reviews',[])
    require(not any(w.get('status') in {'pending','manual'} and w.get('asset_id',b['source_asset_id'])==b['source_asset_id'] for w in watermark_records))
    watermark=[w for w in watermark_records if w.get('review_id')==b['watermark_review_id']]
    require(len(watermark)==1 and watermark[0].get('status')=='approved' and watermark[0].get('fingerprint')==b['watermark_fingerprint'] and watermark[0].get('confirmed_full_video_watermark_free') is True)
    watermark_review=_one(state.get('reviews',[]),b['watermark_review_id'])
    require(watermark_review.get('task_id')==TASK and watermark_review.get('asset_id')==b['source_asset_id']
            and watermark_review.get('status')=='approved' and watermark_review.get('issues')==['WATERMARK_UNVERIFIED'])
    prompt=_one(state.get('prompts',[]),PROMPT);require(prompt.get('task_id')==TASK and prompt.get('status')=='READY' and prompt.get('ordinal')==10)
    _verify_original_artifacts(b,storage_root);_verify_reservations(b,storage_root,require_active=not completed)
    return True

def validate_retry_state(state,task,binding,storage_root):
    return _validate_retry_state(state,task,binding,storage_root,completed=False,verify_media=True)

def _checked_document(path,expected):
    data=_read(path);require(hashlib.sha256(data).hexdigest()==expected)
    result=json.loads(data);require(isinstance(result,dict));return result


def _png_dimensions(data):
    import struct,zlib
    require(data[:8]==b'\x89PNG\r\n\x1a\n');pos=8;idat=[];width=height=None;seen_end=False;seen_header=False
    while pos<len(data):
        require(pos+12<=len(data));length=struct.unpack('>I',data[pos:pos+4])[0];kind=data[pos+4:pos+8];end=pos+12+length
        require(end<=len(data));body=data[pos+8:pos+8+length];crc=struct.unpack('>I',data[pos+8+length:end])[0]
        require(zlib.crc32(kind+body)&0xffffffff==crc)
        if kind==b'IHDR':
            require(not seen_header and length==13 and pos==8);seen_header=True
            width,height,depth,color,compression,filtering,interlace=struct.unpack('>IIBBBBB',body)
            require(512<=width<=10000 and 512<=height<=10000 and width*height<=40000000
                    and depth==8 and color in (2,6) and compression==0 and filtering==0 and interlace==0)
        elif kind==b'IDAT':require(seen_header and not seen_end);idat.append(body)
        elif kind==b'IEND':require(length==0 and end==len(data));seen_end=True
        pos=end
    require(seen_header and seen_end and idat)
    stride=width*(4 if color==6 else 3)+1;expected=stride*height
    try:
        dec=zlib.decompressobj();raw=dec.decompress(b''.join(idat),expected+1)
    except zlib.error as exc:
        raise ValueError('EXPLICIT_RETRY_PNG_INVALID') from exc
    require(len(raw)==expected and dec.eof and not dec.unused_data and not dec.unconsumed_tail
            and all(raw[i*stride]<=4 for i in range(height)))
    return width,height


def validate_retry_result(binding,response,image_path):
    b=binding;identity=retry_identity(b);require(isinstance(response,dict))
    request_path=Path(b['new_request_path']);directory=request_path.parent
    require(directory.name==b['new_execution_id'] and directory.parent.name==b['once_key']
            and directory.parent.parent.name==TASK and directory.parent.parent.parent.name=='approved_background_retries')
    root=directory.parent.parent.parent.parent.parent;permit_path=directory/'approved_background_retry_permit.json'
    request=validate_retry_permission(request_path,permit_path,b)
    common={'action':ACTION,'identity':identity,'execution_id':b['new_execution_id'],'once_key':b['once_key'],
            'consent_id':b['consent_id'],'task_id':TASK,'prompt_id':PROMPT}
    require(response.get('schema')=='factory.approved-background-retry-result.v1' and response.get('status')=='READY'
            and all(response.get(k)==v for k,v in common.items()) and response.get('original_execution_id')==ORIGINAL_EXEC
            and response.get('conversation_url')==CHAT and response.get('instruction_sha256')==INSTRUCTION_SHA
            and response.get('capture_policy')=='approved-background-retry-new-turn-v1'
            and response.get('external_submission_count')==1 and response.get('billing_status')=='UNCONFIRMED'
            and bool(SHA.fullmatch(str(response.get('handler_sha256') or ''))))
    image_recovery=response.get('image_recovery')
    evidence={
        'request':request_path,
        'permit':permit_path,
        'claim':root/'rpa'/'rpa_queue'/(b['new_execution_id']+'.claim.json'),
        'once_claim':root/'rpa'/'approved_background_retry_claims'/(b['once_key']+'.claim.json'),
        'submission_intent':directory/'submission_once.json',
        'submit_receipt':directory/('rpa_image_recovery_ack.json' if image_recovery else 'rpa_submit_receipt.json'),
        'dom_evidence':directory/'dom_evidence.json',
    }
    docs={}
    for name,path in evidence.items():
        require(response.get(name+'_path')==str(path) and bool(SHA.fullmatch(str(response.get(name+'_sha256') or ''))))
        docs[name]=_checked_document(path,response[name+'_sha256'])
    require(response['claim_sha256']==response['once_claim_sha256'] and docs['claim']==docs['once_claim'])
    claim=docs['claim'];intent=docs['submission_intent'];ack=docs['submit_receipt'];dom=docs['dom_evidence']
    require(claim.get('schema')=='factory.approved-background-retry-claim.v1' and all(claim.get(k)==v for k,v in common.items())
            and claim.get('request_path')==str(request_path) and claim.get('permit_path')==str(permit_path)
            and claim.get('request_sha256')==response['request_sha256'] and claim.get('permit_sha256')==response['permit_sha256']
            and claim.get('max_submissions')==1)
    require(intent.get('schema')=='factory.approved-background-retry-submission.v1' and all(intent.get(k)==v for k,v in common.items())
            and intent.get('request_sha256')==response['request_sha256'] and intent.get('permit_sha256')==response['permit_sha256']
            and intent.get('claim_sha256')==response['claim_sha256'] and intent.get('status')=='CLICK_INTENT'
            and intent.get('draft_sha256')==INSTRUCTION_SHA and intent.get('max_submissions')==1)
    resume_response=response.get('preflight_resume')
    require(bool(resume_response)==bool(intent.get('preflight_resume_key')))
    if resume_response:
        _verify_preflight_result(b,resume_response,intent)
    guard_response=response.get('guard_resume')
    require(bool(guard_response)==bool(intent.get('guard_resume_key')))
    if guard_response:
        require(bool(resume_response))
        _verify_guard_result(b,guard_response,intent,resume_response)
    baseline=intent.get('baseline') or {};keys=baseline.get('turn_keys');history=ack.get('history') or {};afterkeys=history.get('turn_keys')
    wanted=' '.join(request['instruction'].split())
    if image_recovery:
        new=_validate_observed_image_ack(b,response,image_recovery,intent,ack,wanted,common)
    else:
        new=ack.get('prompt_turn_key');require(isinstance(keys,list) and keys and len(keys)==len(set(keys))
                and baseline.get('url')==CHAT and baseline.get('duplicate_turn_keys') is False
                and isinstance(afterkeys,list) and len(afterkeys)==len(set(afterkeys)) and afterkeys[:len(keys)]==keys
                and isinstance(new,str) and new not in keys and new!=b['original_prompt_turn_key']
                and ack.get('schema')=='factory.approved-background-retry-ack.v1' and ack.get('status')=='acknowledged'
                and all(ack.get(k)==v for k,v in common.items()) and ack.get('conversation_url')==CHAT
                and ack.get('baseline_turn_keys')==keys and response.get('baseline_turn_keys')==keys
                and response.get('new_ack_turn_key')==new and ack.get('new_ack_turn_key')==new
                and history.get('url')==CHAT and history.get('duplicate_turn_keys') is False)
        fresh=[m for m in history.get('matches',[]) if m.get('turn_key') not in keys]
        require(len(fresh)==1 and fresh[0].get('turn_key')==new and fresh[0].get('instruction_normalized')==wanted
                and fresh[0].get('prompt_exact_count')==1 and new in afterkeys)
    before=dom.get('before') or {};after=dom.get('after') or {}
    require(dom.get('schema')=='factory.approved-background-retry-dom.v1' and dom.get('baseline')==baseline and before==after
            and before.get('status')=='READY' and before.get('url')==CHAT and before.get('turn_key')==new
            and before.get('new_ack_turn_key')==new and before.get('container_count')==1 and before.get('prompt_exact_count')==1
            and before.get('instruction_normalized')==wanted and before.get('source_scope')=='SAME_EXPLICIT_NEW_TURN_PAIR'
            and before.get('author_role')=='UNVERIFIED' and before.get('image_count')==1 and before.get('candidate_count')==1
            and before.get('image_complete') is True and isinstance(before.get('src'),str) and before['src'])
    image_path=Path(image_path);require(image_path==directory/'background.png' and response.get('image')==str(image_path))
    raw=_read(image_path,max_size=32*1024*1024);sha=hashlib.sha256(raw).hexdigest();width,height=_png_dimensions(raw)
    require(sha==response.get('image_sha256') and width==before.get('width')==response.get('export_width')
            and height==before.get('height')==response.get('export_height') and response.get('resized') is False)
    return {'status':'VALIDATED','image_sha256':sha,'new_ack_turn_key':new,'result_key':digest(response)}

def reconciled_explicit_background_retry(state,task,*,storage_root,verify_media=False):
    """Return only the exact original exception after a fully proven new result."""
    try:
        production=task.get('context',{}).get('production',{});record=production.get('explicit_background_retry') or {}
        b=record.get('binding') or {};resolution=record.get('resolution') or {}
        require(_validate_retry_state(state,task,b,storage_root,completed=True,verify_media=verify_media))
        require(resolution.get('schema')=='factory.explicit-background-retry-resolution.v1'
                and all(resolution.get(k)==b.get(k) for k in ('consent_id','once_key','original_run_id','original_execution_id',
                    'new_run_id','new_execution_id','new_identity'))
                and isinstance(resolution.get('validated_at'),str) and resolution['validated_at'])
        directory=Path(b['new_request_path']).parent;response_path=directory/'rpa_response.json'
        require(resolution.get('response_path')==str(response_path))
        response=_checked_document(response_path,resolution['response_sha256'])
        image=_one(state.get('assets',[]),resolution['image_asset_id']);ref=image.get('legacy_reference') or {}
        require(image.get('task_id')==TASK and image.get('type')=='background' and image.get('registry_status')=='registered'
                and image.get('status') not in {'failed','rejected','media_deleted'}
                and image.get('source_system')=='FACTORY_EXPLICIT_BG_RETRY' and image.get('sha256')==resolution['image_sha256']
                and ref.get('processing_run_id')==b['new_run_id'] and ref.get('prompt_id')==PROMPT
                and bool(SHA.fullmatch(str(ref.get('factory_fingerprint') or ''))))
        provenance={k:b[k] for k in ('consent_id','once_key','original_run_id','original_execution_id','new_run_id','new_execution_id')}
        provenance.update(result_key=resolution['result_key'],response_path=str(response_path),response_sha256=resolution['response_sha256'])
        require(ref.get('explicit_background_retry')==provenance)
        image_path=image.get('external_path') or image.get('storage_path');require(image_path and str(Path(image_path))==response.get('image'))
        resumed=record.get('preflight_resume')
        require(bool(resumed)==bool(response.get('preflight_resume')))
        if resumed:
            require(resumed.get('status') in {'PENDING','COMPLETED'}
                    and response['preflight_resume'].get('key')==resumed.get('key'))
            validate_preflight_resume(b['new_request_path'],b,expected_resume=resumed,require_pending=False)
        guarded=record.get('guard_resume')
        require(bool(guarded)==bool(response.get('guard_resume')))
        if guarded:
            require(guarded.get('status') in {'PENDING','COMPLETED'}
                    and response['guard_resume'].get('key')==guarded.get('key'))
            validate_guard_resume(b['new_request_path'],b,expected_guard=guarded,require_pending=False)
        recovered=record.get('image_recovery')
        require(bool(recovered)==bool(response.get('image_recovery')))
        if recovered:
            require(recovered.get('status') in {'PENDING','COMPLETED','CONSUMED'}
                    and response['image_recovery'].get('key')==recovered.get('key'))
            validate_image_recovery(b['new_request_path'],b,expected_recovery=recovered,require_pending=False)
        verified=validate_retry_result(b,response,image_path)
        require(verified.get('result_key')==resolution['result_key'] and verified.get('image_sha256')==resolution['image_sha256']
                and verified.get('new_ack_turn_key')==resolution['new_ack_turn_key'])
        return {'original_run_id':b['original_run_id'],'original_execution_id':b['original_execution_id'],
                'original_request_path':b['original_files']['request'],'original_identity':b['original_identity'],
                'new_run_id':b['new_run_id'],'new_execution_id':b['new_execution_id'],'new_request_path':b['new_request_path'],
                'new_identity':b['new_identity'],'image_asset_id':image['id'],'once_key':b['once_key']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError,OverflowError):
        return None

PREFLIGHT_RESUME_POLICY = 'bg10-same-claim-sqlite-preflight-resume-v1'
PREFLIGHT_RESUME_ACTION = 'resume_approved_background_retry_preflight'
PREFLIGHT_FAILED_HANDLER = '99601b7b0dde36bffa4bb6936ea980e26239957c1ecf9169a3a14c646de0b7db'

def _preflight_zero_files(directory):
    # All potential signs of a real click, ACK, capture or second resume must
    # be absent; symlinks count as present even when they point nowhere.
    for name in ('submission_once.json','rpa_submit_receipt.json','background.png','dom_evidence.json',
                 'original_available.json','rpa_response.pending.json','rpa_response.preflight.pending.json'):
        path=directory/name
        require(not path.exists() and not path.is_symlink(),'PREFLIGHT_RESUME_SEND_EVIDENCE_PRESENT')

def _preflight_original_receipt(request_path,binding,response_path,*,require_unsubmitted=True):
    b=binding;path=Path(request_path);directory=path.parent
    validate_retry_permission(path,directory/'approved_background_retry_permit.json',b)
    response=_doc(response_path);require(response.get('schema')=='factory.approved-background-retry-result.v1'
        and response.get('status')=='UNKNOWN' and response.get('error_code')=='EXPLICIT_RETRY_PREFLIGHT_CHANGED'
        and response.get('error')=='OperationalError: database is locked'
        and type(response.get('external_submission_count')) is int and response['external_submission_count']==0
        and response.get('billing_status')=='UNCONFIRMED' and response.get('capture_policy')=='approved-background-retry-new-turn-v1'
        and response.get('handler_sha256')==PREFLIGHT_FAILED_HANDLER)
    common={'action':ACTION,'identity':b['new_identity'],'execution_id':b['new_execution_id'],
            'once_key':b['once_key'],'consent_id':b['consent_id'],'task_id':b['task_id'],
            'prompt_id':b['prompt_id'],'original_execution_id':b['original_execution_id'],
            'instruction_sha256':b['instruction_sha256'],'conversation_url':b['conversation_url']}
    require(all(response.get(k)==v for k,v in common.items()))
    root=directory.parent.parent.parent.parent.parent
    paths={'request':path,'permit':directory/'approved_background_retry_permit.json',
           'claim':root/'rpa/rpa_queue'/(b['new_execution_id']+'.claim.json'),
           'once_claim':root/'rpa/approved_background_retry_claims'/(b['once_key']+'.claim.json')}
    docs={}
    for name,expected in paths.items():
        require(response.get(name+'_path')==str(expected) and isinstance(response.get(name+'_sha256'),str))
        docs[name]=_checked_document(expected,response[name+'_sha256'])
    require(response['claim_sha256']==response['once_claim_sha256'] and docs['claim']==docs['once_claim'])
    claim=docs['claim'];require(claim.get('schema')=='factory.approved-background-retry-claim.v1'
        and all(claim.get(k)==v for k,v in common.items()) and claim.get('max_submissions')==1
        and claim.get('request_path')==str(path) and claim.get('permit_path')==str(paths['permit'])
        and claim.get('request_sha256')==response['request_sha256'] and claim.get('permit_sha256')==response['permit_sha256'])
    if require_unsubmitted:_preflight_zero_files(directory)
    raw=_read(response_path);sha=hashlib.sha256(raw).hexdigest()
    key=digest({'policy':PREFLIGHT_RESUME_POLICY,'once_key':b['once_key'],'execution_id':b['new_execution_id'],
                'failed_response_sha256':sha,'claim_sha256':response['claim_sha256']})
    archive=directory/('rpa_response_preflight_database_locked_'+sha[:16]+'.json')
    return {'key':key,'policy':PREFLIGHT_RESUME_POLICY,'failed_response_path':str(archive),
            'failed_response_sha256':sha,'base_claim_sha256':response['claim_sha256'],
            'request_sha256':response['request_sha256'],'original_permit_sha256':response['permit_sha256']}

def preflight_failure_evidence(state,task,storage_root):
    """Read-only gate for the one known local zero-send failure."""
    production=task.get('context',{}).get('production',{});record=production.get('explicit_background_retry') or {}
    b=record.get('binding') or {};require(record.get('status')=='UNKNOWN' and not record.get('preflight_resume'))
    run=_one(state.get('runs',[]),b['new_run_id'])
    require(run.get('task_id')==TASK and run.get('status')=='waiting_review'
            and run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST' and run.get('pid') is None
            and run.get('error_message')=='新请求结果未知；保留原记录，不自动再次发送')
    directory=Path(b['new_request_path']).parent;response=directory/'rpa_response.json'
    proof=_preflight_original_receipt(b['new_request_path'],b,response)
    resume_claim=Path(storage_root).resolve()/'rpa/approved_background_retry_claims'/(b['once_key']+'.preflight-resume.claim.json')
    for path in (Path(proof['failed_response_path']),directory/'preflight_resume_permit.json',resume_claim):
        require(not path.exists() and not path.is_symlink(),'PREFLIGHT_RESUME_ALREADY_USED')
    # Reuse the actual sender guard on a private snapshot; only the proven
    # current local error is adjusted in memory. Persisted failures are untouched.
    selected={**task,'context':{**task.get('context',{}),'production':{**production}}}
    selected_record={**record,'status':'PENDING_SUBMISSION'}
    selected['context']['production']['explicit_background_retry']=selected_record
    run_copy={**run,'status':'queued','error_code':None,'error_message':None}
    snapshot={**state,'tasks':[selected if x.get('id')==task['id'] else x for x in state.get('tasks',[])],
              'runs':[run_copy if x.get('id')==run['id'] else x for x in state.get('runs',[])]}
    require(validate_retry_state(snapshot,selected,b,storage_root) is True)
    return {**proof,'task_id':task['id'],'run_id':run['id'],'execution_id':b['new_execution_id'],
            'once_key':b['once_key'],'consent_id':b['consent_id'],'prompt_id':b['prompt_id'],
            'request_path':b['new_request_path'],'identity':b['new_identity'],'binding':b,
            'original_response_path':str(response)}

def validate_preflight_resume(request_path,expected_binding,*,expected_resume=None,require_pending=True,require_unsubmitted=False):
    """Recheck archived preflight failure and precise one-shot resume permit."""
    b=expected_binding;directory=Path(request_path).parent
    require(isinstance(expected_resume,dict) and (not require_pending or expected_resume.get('status')=='PENDING'))
    response_path=Path(expected_resume['failed_response_path'])
    proof=_preflight_original_receipt(request_path,b,response_path,require_unsubmitted=require_unsubmitted)
    require(all(expected_resume.get(k)==v for k,v in proof.items()))
    permit_path=directory/'preflight_resume_permit.json';permit=_checked_document(permit_path,expected_resume['permit_sha256'])
    require(expected_resume.get('permit_path')==str(permit_path)
            and permit.get('schema')=='factory.approved-background-retry-preflight-resume.v1'
            and permit.get('action')==PREFLIGHT_RESUME_ACTION and permit.get('policy')==PREFLIGHT_RESUME_POLICY
            and permit.get('binding')==b and permit.get('max_submissions')==1 and permit.get('no_new_reservation') is True
            and all(permit.get(k)==v for k,v in proof.items())
            and permit.get('request_path')==str(Path(request_path))
            and permit.get('request_sha256')==proof['request_sha256']
            and permit.get('original_permit_path')==str(directory/'approved_background_retry_permit.json')
            and permit.get('original_permit_sha256')==proof['original_permit_sha256']
            and permit.get('base_claim_path')==str(directory.parent.parent.parent.parent/'rpa_queue'/(b['new_execution_id']+'.claim.json'))
            and permit.get('once_claim_path')==str(directory.parent.parent.parent.parent/'approved_background_retry_claims'/(b['once_key']+'.claim.json'))
            and permit.get('base_claim_sha256')==proof['base_claim_sha256'] and permit.get('once_claim_sha256')==proof['base_claim_sha256']
            and all(permit.get(k)==b.get(source) for k,source in (
                ('identity','new_identity'),('execution_id','new_execution_id'),('once_key','once_key'),
                ('consent_id','consent_id'),('task_id','task_id'),('prompt_id','prompt_id'))))
    return proof


def zero_submit_preflight_proof(state,task,*,storage_root):
    """Narrow read-only maintenance evidence; never authorizes submission."""
    try:
        proof=preflight_failure_evidence(state,task,storage_root)
        return {**proof,'response_sha256':proof['failed_response_sha256'],'claim_sha256':proof['base_claim_sha256']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError):
        return None


def _verify_preflight_result(binding, evidence, intent=None):
    """Bind an eventual success to the preserved preflight and unique claim."""
    require(isinstance(evidence,dict));b=binding;directory=Path(b['new_request_path']).parent
    root=directory.parent.parent.parent.parent.parent
    claim_path=root/'rpa/approved_background_retry_claims'/(b['once_key']+'.preflight-resume.claim.json')
    permit_path=directory/'preflight_resume_permit.json'
    require(evidence.get('policy')==PREFLIGHT_RESUME_POLICY and evidence.get('permit_path')==str(permit_path)
            and evidence.get('claim_path')==str(claim_path) and isinstance(evidence.get('failed_response_path'),str))
    old=_preflight_original_receipt(b['new_request_path'],b,evidence['failed_response_path'],require_unsubmitted=False)
    require(evidence.get('key')==old['key'] and evidence.get('failed_response_path')==old['failed_response_path']
            and evidence.get('failed_response_sha256')==old['failed_response_sha256'])
    permit=_checked_document(permit_path,evidence['permit_sha256']);claim=_checked_document(claim_path,evidence['claim_sha256'])
    synthetic_resume={**old,'status':'PENDING','permit_path':str(permit_path),'permit_sha256':evidence['permit_sha256']}
    validate_preflight_resume(b['new_request_path'],b,expected_resume=synthetic_resume,require_pending=True)
    require(permit.get('action')==PREFLIGHT_RESUME_ACTION and permit.get('binding')==b
            and permit.get('key')==old['key'] and permit.get('failed_response_sha256')==old['failed_response_sha256'])
    common={'action':PREFLIGHT_RESUME_ACTION,'policy':PREFLIGHT_RESUME_POLICY,'key':old['key'],
            'identity':b['new_identity'],'execution_id':b['new_execution_id'],'once_key':b['once_key'],
            'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id']}
    require(claim.get('schema')=='factory.approved-background-retry-preflight-resume-claim.v1'
            and all(claim.get(k)==v for k,v in common.items()) and claim.get('request_path')==b['new_request_path']
            and claim.get('request_sha256')==old['request_sha256'] and claim.get('permit_path')==str(permit_path)
            and claim.get('permit_sha256')==evidence['permit_sha256'] and claim.get('max_submissions')==1
            and claim.get('no_new_reservation') is True and claim.get('failed_response_path')==old['failed_response_path']
            and claim.get('failed_response_sha256')==old['failed_response_sha256']
            and claim.get('original_claim_path')==str(root/'rpa/rpa_queue'/(b['new_execution_id']+'.claim.json'))
            and claim.get('original_once_claim_path')==str(root/'rpa/approved_background_retry_claims'/(b['once_key']+'.claim.json'))
            and claim.get('original_claim_sha256')==old['base_claim_sha256'] and claim.get('original_once_claim_sha256')==old['base_claim_sha256']
            and (intent is None or intent.get('preflight_resume_key')==old['key'] and intent.get('preflight_resume_claim_sha256')==evidence['claim_sha256']))
    return True

def authorized_preflight_resume_proof(state,task,*,storage_root):
    """Only the committed, unpublished zero-send recovery transition.

    This proof is for the service's file-queue prepublish check; it never
    authorizes the consumer to send or establishes a result.
    """
    try:
        production=task.get('context',{}).get('production',{});record=production.get('explicit_background_retry') or {}
        resume=record.get('preflight_resume') or {};b=record.get('binding') or {}
        require(record.get('status')=='UNKNOWN' and resume.get('status')=='AUTHORIZED'
                and resume.get('policy')==PREFLIGHT_RESUME_POLICY)
        run=_one(state.get('runs',[]),b['new_run_id'])
        require(run.get('task_id')==TASK and run.get('status')=='waiting_review' and run.get('pid') is None
                and run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST'
                and run.get('error_message')=='新请求结果未知；保留原记录，不自动再次发送')
        directory=Path(b['new_request_path']).parent;archive=Path(resume['failed_response_path'])
        original=directory/'rpa_response.json';sidecar=directory/'preflight_resume_permit.json'
        claim=Path(storage_root).resolve()/'rpa/approved_background_retry_claims'/(b['once_key']+'.preflight-resume.claim.json')
        for path in (original,sidecar,claim):require(not path.exists() and not path.is_symlink())
        proof=_preflight_original_receipt(b['new_request_path'],b,archive)
        require(all(resume.get(k)==v for k,v in proof.items()))
        selected={**task,'context':{**task.get('context',{}),'production':{**production}}}
        selected_record={**record,'status':'PENDING_SUBMISSION'};selected_record.pop('preflight_resume',None)
        selected['context']['production']['explicit_background_retry']=selected_record
        run_copy={**run,'status':'queued','error_code':None,'error_message':None}
        snapshot={**state,'tasks':[selected if x.get('id')==task['id'] else x for x in state.get('tasks',[])],
                  'runs':[run_copy if x.get('id')==run['id'] else x for x in state.get('runs',[])]}
        require(validate_retry_state(snapshot,selected,b,storage_root) is True)
        return {**proof,'task_id':task['id'],'run_id':run['id'],'execution_id':b['new_execution_id'],
                'once_key':b['once_key'],'consent_id':b['consent_id'],'prompt_id':b['prompt_id'],
                'request_path':b['new_request_path'],'identity':b['new_identity'],'binding':b,
                'original_response_path':str(original),'response_sha256':proof['failed_response_sha256'],
                'claim_sha256':proof['base_claim_sha256']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError):
        return None

GUARD_RESUME_POLICY='bg10-same-claim-canonical-lock-guard-resume-v1'
GUARD_RESUME_ACTION='resume_approved_background_retry_guard'
GUARD_FAILED_HANDLER='b6990f201be04640fdf5a1fe3ca684aaeb6fdd50b216fa0d54aafd29b0d89a22'
GUARD_FAILED_RESPONSE_SHA='7a012683bb8f75a0a8755aec942f2941fcd66a01f3c96b236ce72e1a7f5c3e75'

def _guard_failure_receipt(binding,prior_resume,response_path,*,require_unsubmitted=True):
    """Replay both exact pre-send failures and all pre-existing claims."""
    b=binding;directory=Path(b['new_request_path']).parent
    require(isinstance(prior_resume,dict) and prior_resume.get('status')=='PENDING')
    prior=validate_preflight_resume(b['new_request_path'],b,expected_resume=prior_resume,
                                    require_pending=True,require_unsubmitted=require_unsubmitted)
    raw=_read(response_path);sha=hashlib.sha256(raw).hexdigest()
    require(sha==GUARD_FAILED_RESPONSE_SHA,'GUARD_RESUME_FAILURE_CHANGED')
    response=json.loads(raw);require(isinstance(response,dict) and response.get('schema')=='factory.approved-background-retry-result.v1'
        and response.get('status')=='UNKNOWN' and response.get('error_code')=='EXPLICIT_RETRY_RESULT_UNCONFIRMED'
        and response.get('error')=='ValueError: RPA_BUSINESS_REQUEST_UNCONFIRMED'
        and type(response.get('external_submission_count')) is int and response['external_submission_count']==0
        and response.get('billing_status')=='UNCONFIRMED' and response.get('capture_policy')=='approved-background-retry-new-turn-v1'
        and response.get('handler_sha256')==GUARD_FAILED_HANDLER)
    old=_doc(prior['failed_response_path'])
    for name in ('action','identity','execution_id','once_key','consent_id','task_id','prompt_id',
                 'original_execution_id','instruction_sha256','conversation_url','request_path','request_sha256',
                 'permit_path','permit_sha256','claim_path','claim_sha256','once_claim_path','once_claim_sha256'):
        require(response.get(name)==old.get(name))
    previous=response.get('preflight_resume');require(isinstance(previous,dict))
    require(all(previous.get(k)==prior_resume.get(k) for k in ('key','policy','permit_path','permit_sha256','failed_response_path','failed_response_sha256')))
    _verify_preflight_result(b,previous,None)
    require(previous.get('key')==prior['key'])
    sha_expected=hashlib.sha256(raw).hexdigest()
    key=digest({'policy':GUARD_RESUME_POLICY,'once_key':b['once_key'],'execution_id':b['new_execution_id'],
                'failed_response_sha256':sha_expected,'prior_resume_key':previous['key'],
                'prior_claim_sha256':previous['claim_sha256']})
    return {'key':key,'policy':GUARD_RESUME_POLICY,
        'failed_response_path':str(directory/('rpa_response_guard_unconfirmed_'+sha_expected[:16]+'.json')),
        'failed_response_sha256':sha_expected,'original_response_path':str(directory/'rpa_response.json'),
        'prior_preflight_resume':prior_resume,'prior_resume_key':previous['key'],'prior_permit_path':previous['permit_path'],
        'prior_permit_sha256':previous['permit_sha256'],'prior_claim_path':previous['claim_path'],
        'prior_claim_sha256':previous['claim_sha256'],'prior_failed_response_path':previous['failed_response_path'],
        'prior_failed_response_sha256':previous['failed_response_sha256'],'request_sha256':prior['request_sha256'],
        'original_permit_sha256':prior['original_permit_sha256'],'base_claim_sha256':prior['base_claim_sha256']}

def _guard_projected_state(state,task,record,run):
    production=task['context']['production'];selected={**task,'context':{**task['context'],'production':{**production}}}
    selected_record={**record,'status':'PENDING_SUBMISSION'};selected_record.pop('guard_resume',None)
    selected['context']['production']['explicit_background_retry']=selected_record
    run_copy={**run,'status':'queued','error_code':None,'error_message':None}
    return {**state,'tasks':[selected if x.get('id')==task['id'] else x for x in state.get('tasks',[])],
            'runs':[run_copy if x.get('id')==run['id'] else x for x in state.get('runs',[])]},selected

def guard_failure_evidence(state,task,storage_root):
    production=task.get('context',{}).get('production',{});record=production.get('explicit_background_retry') or {}
    b=record.get('binding') or {};prior=record.get('preflight_resume') or {}
    require(record.get('status')=='UNKNOWN' and not record.get('guard_resume') and prior.get('status')=='PENDING')
    run=_one(state.get('runs',[]),b['new_run_id'])
    require(run.get('task_id')==TASK and run.get('status')=='waiting_review' and run.get('pid') is None
            and run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST'
            and run.get('error_message')=='新请求结果未知；保留原记录，不自动再次发送')
    directory=Path(b['new_request_path']).parent;response=directory/'rpa_response.json'
    proof=_guard_failure_receipt(b,prior,response)
    claim=Path(storage_root).resolve()/'rpa/approved_background_retry_claims'/(b['once_key']+'.guard-resume.claim.json')
    for path in (Path(proof['failed_response_path']),directory/'guard_resume_permit.json',claim):
        require(not path.exists() and not path.is_symlink(),'GUARD_RESUME_ALREADY_USED')
    snapshot,selected=_guard_projected_state(state,task,record,run)
    require(validate_retry_state(snapshot,selected,b,storage_root) is True)
    return {**proof,'task_id':task['id'],'run_id':run['id'],'execution_id':b['new_execution_id'],
        'once_key':b['once_key'],'consent_id':b['consent_id'],'prompt_id':b['prompt_id'],
        'request_path':b['new_request_path'],'identity':b['new_identity'],'binding':b}

def zero_submit_guard_proof(state,task,*,storage_root):
    try:
        proof=guard_failure_evidence(state,task,storage_root)
        return {**proof,'response_sha256':proof['failed_response_sha256'],'claim_sha256':proof['prior_claim_sha256']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError):return None

def authorized_guard_resume_proof(state,task,*,storage_root):
    try:
        production=task.get('context',{}).get('production',{});record=production.get('explicit_background_retry') or {}
        guard=record.get('guard_resume') or {};b=record.get('binding') or {};prior=record.get('preflight_resume') or {}
        require(record.get('status')=='UNKNOWN' and guard.get('status')=='AUTHORIZED' and guard.get('policy')==GUARD_RESUME_POLICY)
        run=_one(state.get('runs',[]),b['new_run_id'])
        require(run.get('task_id')==TASK and run.get('status')=='waiting_review' and run.get('pid') is None
                and run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST'
                and run.get('error_message')=='新请求结果未知；保留原记录，不自动再次发送')
        directory=Path(b['new_request_path']).parent;archive=Path(guard['failed_response_path'])
        claim=Path(storage_root).resolve()/'rpa/approved_background_retry_claims'/(b['once_key']+'.guard-resume.claim.json')
        for path in (directory/'rpa_response.json',directory/'guard_resume_permit.json',claim):
            require(not path.exists() and not path.is_symlink())
        proof=_guard_failure_receipt(b,prior,archive)
        require(all(guard.get(k)==v for k,v in proof.items()))
        snapshot,selected=_guard_projected_state(state,task,record,run)
        require(validate_retry_state(snapshot,selected,b,storage_root) is True)
        return {**proof,'task_id':task['id'],'run_id':run['id'],'execution_id':b['new_execution_id'],
            'once_key':b['once_key'],'consent_id':b['consent_id'],'prompt_id':b['prompt_id'],
            'request_path':b['new_request_path'],'identity':b['new_identity'],'binding':b,
            'response_sha256':proof['failed_response_sha256'],'claim_sha256':proof['prior_claim_sha256']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError):return None

def validate_guard_resume(request_path,binding,*,expected_guard=None,require_pending=True,require_unsubmitted=False):
    b=binding;directory=Path(request_path).parent
    require(isinstance(expected_guard,dict) and (not require_pending or expected_guard.get('status')=='PENDING'))
    # The first continuation remains independently replayable; its record is
    # exactly the one embedded in this second, immutable permit.
    prior=expected_guard.get('prior_preflight_resume');require(isinstance(prior,dict))
    proof=_guard_failure_receipt(b,prior,expected_guard['failed_response_path'],require_unsubmitted=require_unsubmitted)
    require(all(expected_guard.get(k)==v for k,v in proof.items()))
    permit_path=directory/'guard_resume_permit.json';permit=_checked_document(permit_path,expected_guard['permit_sha256'])
    require(expected_guard.get('permit_path')==str(permit_path)
        and permit.get('schema')=='factory.approved-background-retry-guard-resume.v1'
        and permit.get('action')==GUARD_RESUME_ACTION and permit.get('binding')==b
        and permit.get('prior_preflight_resume')==prior and permit.get('max_submissions')==1
        and permit.get('no_new_reservation') is True and all(permit.get(k)==v for k,v in proof.items())
        and all(permit.get(k)==b.get(source) for k,source in (('identity','new_identity'),('execution_id','new_execution_id'),
            ('once_key','once_key'),('consent_id','consent_id'),('task_id','task_id'),('prompt_id','prompt_id'))))
    return proof

def _verify_guard_result(binding,evidence,intent,prior_evidence):
    require(isinstance(evidence,dict));b=binding;directory=Path(b['new_request_path']).parent
    root=directory.parent.parent.parent.parent.parent;permit_path=directory/'guard_resume_permit.json'
    claim_path=root/'rpa/approved_background_retry_claims'/(b['once_key']+'.guard-resume.claim.json')
    require(evidence.get('policy')==GUARD_RESUME_POLICY and evidence.get('permit_path')==str(permit_path)
            and evidence.get('claim_path')==str(claim_path))
    permit=_checked_document(permit_path,evidence['permit_sha256']);claim=_checked_document(claim_path,evidence['claim_sha256'])
    prior=permit.get('prior_preflight_resume');require(isinstance(prior,dict))
    proof=_guard_failure_receipt(b,prior,evidence['failed_response_path'],require_unsubmitted=False)
    require(evidence.get('key')==proof['key'] and evidence.get('failed_response_sha256')==proof['failed_response_sha256']
            and evidence.get('failed_response_path')==proof['failed_response_path']
            and prior_evidence.get('key')==proof['prior_resume_key'] and prior_evidence.get('claim_sha256')==proof['prior_claim_sha256'])
    expected={**proof,'status':'PENDING','permit_path':str(permit_path),'permit_sha256':evidence['permit_sha256'],'prior_preflight_resume':prior}
    validate_guard_resume(b['new_request_path'],b,expected_guard=expected,require_unsubmitted=False)
    common={'action':GUARD_RESUME_ACTION,'policy':GUARD_RESUME_POLICY,'key':proof['key'],
            'identity':b['new_identity'],'execution_id':b['new_execution_id'],'once_key':b['once_key'],
            'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id']}
    require(claim.get('schema')=='factory.approved-background-retry-guard-resume-claim.v1'
        and all(claim.get(k)==v for k,v in common.items()) and claim.get('request_path')==b['new_request_path']
        and claim.get('request_sha256')==proof['request_sha256'] and claim.get('permit_path')==str(permit_path)
        and claim.get('permit_sha256')==evidence['permit_sha256'] and claim.get('failed_response_path')==proof['failed_response_path']
        and claim.get('failed_response_sha256')==proof['failed_response_sha256']
        and claim.get('original_claim_path')==str(root/'rpa/rpa_queue'/(b['new_execution_id']+'.claim.json'))
        and claim.get('original_claim_sha256')==proof['base_claim_sha256']
        and claim.get('original_once_claim_path')==str(root/'rpa/approved_background_retry_claims'/(b['once_key']+'.claim.json'))
        and claim.get('original_once_claim_sha256')==proof['base_claim_sha256']
        and all(claim.get(k)==proof[k] for k in ('prior_resume_key','prior_permit_path','prior_permit_sha256',
            'prior_claim_path','prior_claim_sha256','prior_failed_response_path','prior_failed_response_sha256'))
        and claim.get('max_submissions')==1 and claim.get('no_new_reservation') is True
        and intent.get('guard_resume_key')==proof['key'] and intent.get('guard_resume_claim_sha256')==evidence['claim_sha256'])
    return True

IMAGE_RECOVERY_POLICY='bg10-same-intent-retained-tail-image-recovery-v1'
IMAGE_RECOVERY_ACTION='resume_approved_background_retry_image_recovery'
IMAGE_RECOVERY_FAILED_HANDLER='b9183d9e444787a1e65ec7b729ee3cc5b8afe33a6f25dd82379ef924e07d9fde'
IMAGE_RECOVERY_FAILED_RESPONSE_SHA='69d105ed35391a17e0f25ba496b43ebe4ab3043ef4e17d59e7c0e12c44eecca4'
IMAGE_RECOVERY_INTENT_SHA='9bc01f2f44d39293a75bd1757c2ed8e64117f562b0ca3609ebc3d1fc1aa1ced4'

def _sent_image_failure_receipt(binding,response_path,*,require_unrecovered=True):
    """Prove local post-send hold, never infer remote outcome or grant a send."""
    b=binding;directory=Path(b['new_request_path']).parent;identity=retry_identity(b)
    validate_retry_permission(b['new_request_path'],directory/'approved_background_retry_permit.json',b)
    raw=_read(response_path);sha=hashlib.sha256(raw).hexdigest();require(sha==IMAGE_RECOVERY_FAILED_RESPONSE_SHA)
    response=json.loads(raw);common={'action':ACTION,'identity':identity,'execution_id':b['new_execution_id'],
        'once_key':b['once_key'],'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id']}
    require(response.get('schema')=='factory.approved-background-retry-result.v1' and response.get('status')=='UNKNOWN'
        and response.get('error_code')=='EXPLICIT_RETRY_RESULT_UNCONFIRMED'
        and response.get('error')=='ValueError: EXPLICIT_RETRY_HISTORY_UNCONFIRMED'
        and response.get('handler_sha256')==IMAGE_RECOVERY_FAILED_HANDLER
        and type(response.get('external_submission_count')) is int and response['external_submission_count']==1
        and response.get('billing_status')=='UNCONFIRMED' and response.get('capture_policy')=='approved-background-retry-new-turn-v1'
        and all(response.get(k)==v for k,v in common.items()) and response.get('original_execution_id')==b['original_execution_id']
        and response.get('instruction_sha256')==b['instruction_sha256'] and response.get('conversation_url')==b['conversation_url'])
    root=directory.parent.parent.parent.parent.parent;paths={
        'request':Path(b['new_request_path']),'permit':directory/'approved_background_retry_permit.json',
        'claim':root/'rpa/rpa_queue'/(b['new_execution_id']+'.claim.json'),
        'once_claim':root/'rpa/approved_background_retry_claims'/(b['once_key']+'.claim.json'),
        'submission_intent':directory/'submission_once.json'}
    docs={}
    for name,path in paths.items():
        require(response.get(name+'_path')==str(path) and bool(SHA.fullmatch(str(response.get(name+'_sha256') or ''))))
        docs[name]=_checked_document(path,response[name+'_sha256'])
    require(response['claim_sha256']==response['once_claim_sha256'] and docs['claim']==docs['once_claim']
            and response['submission_intent_sha256']==IMAGE_RECOVERY_INTENT_SHA)
    claim=docs['claim'];intent=docs['submission_intent'];require(claim.get('schema')=='factory.approved-background-retry-claim.v1'
        and all(claim.get(k)==v for k,v in common.items()) and claim.get('max_submissions')==1
        and claim.get('request_path')==str(paths['request']) and claim.get('permit_path')==str(paths['permit'])
        and claim.get('request_sha256')==response['request_sha256'] and claim.get('permit_sha256')==response['permit_sha256'])
    require(intent.get('schema')=='factory.approved-background-retry-submission.v1' and all(intent.get(k)==v for k,v in common.items())
        and intent.get('request_sha256')==response['request_sha256'] and intent.get('permit_sha256')==response['permit_sha256']
        and intent.get('claim_sha256')==response['claim_sha256'] and intent.get('status')=='CLICK_INTENT'
        and intent.get('draft_sha256')==b['instruction_sha256'] and intent.get('max_submissions')==1)
    baseline=intent.get('baseline') or {};turns=baseline.get('turn_keys')
    require(baseline.get('url')==b['conversation_url'] and baseline.get('duplicate_turn_keys') is False
            and isinstance(turns,list) and bool(turns) and len(turns)==len(set(turns))
            and all(isinstance(k,str) and k for k in turns))
    previous=response.get('preflight_resume');guard=response.get('guard_resume')
    require(isinstance(previous,dict) and isinstance(guard,dict))
    _verify_preflight_result(b,previous,intent);_verify_guard_result(b,guard,intent,previous)
    if require_unrecovered:
        for name in ('rpa_submit_receipt.json','rpa_image_recovery_ack.json','background.png','dom_evidence.json',
                     'image_recovery_permit.json','rpa_response.pending.json'):
            path=directory/name;require(not path.exists() and not path.is_symlink())
    key=digest({'policy':IMAGE_RECOVERY_POLICY,'once_key':b['once_key'],'execution_id':b['new_execution_id'],
        'failed_response_sha256':sha,'intent_sha256':response['submission_intent_sha256'],'guard_claim_sha256':guard['claim_sha256']})
    return {'key':key,'policy':IMAGE_RECOVERY_POLICY,'failed_response_sha256':sha,
        'failed_response_path':str(directory/('rpa_response_history_unconfirmed_'+sha[:16]+'.json')),
        'original_response_path':str(directory/'rpa_response.json'),'intent_sha256':response['submission_intent_sha256'],
        'claim_sha256':guard['claim_sha256'],'baseline_turn_keys':turns,'anchor_key':turns[-1],
        'preflight_resume':previous,'guard_resume':guard}

def _sent_projected_state(state,task,record,run):
    production=task['context']['production'];selected={**task,'context':{**task['context'],'production':{**production}}}
    projected={**record,'status':'PENDING_SUBMISSION'};projected.pop('image_recovery',None)
    selected['context']['production']['explicit_background_retry']=projected
    run_copy={**run,'status':'queued','error_code':None,'error_message':None}
    return {**state,'tasks':[selected if x.get('id')==task['id'] else x for x in state.get('tasks',[])],
            'runs':[run_copy if x.get('id')==run['id'] else x for x in state.get('runs',[])]},selected

def sent_image_recovery_evidence(state,task,storage_root):
    record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {};b=record.get('binding') or {}
    require(record.get('status')=='UNKNOWN' and not record.get('image_recovery'))
    run=_one(state.get('runs',[]),b['new_run_id']);require(run.get('task_id')==TASK and run.get('status')=='waiting_review'
        and run.get('pid') is None and run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST'
        and run.get('error_message')=='新请求结果未知；保留原记录，不自动再次发送')
    directory=Path(b['new_request_path']).parent;response=directory/'rpa_response.json'
    proof=_sent_image_failure_receipt(b,response)
    claim=Path(storage_root).resolve()/'rpa/approved_background_retry_claims'/(b['once_key']+'.image-recovery.claim.json')
    for path in (Path(proof['failed_response_path']),claim):require(not path.exists() and not path.is_symlink())
    snapshot,selected=_sent_projected_state(state,task,record,run)
    require(validate_retry_state(snapshot,selected,b,storage_root) is True)
    return {**proof,'binding':b,'task_id':task['id'],'run_id':run['id'],'execution_id':b['new_execution_id'],
            'identity':b['new_identity'],'request_path':b['new_request_path'],'once_key':b['once_key'],
            'consent_id':b['consent_id'],'prompt_id':b['prompt_id']}

def sent_image_recovery_proof(state,task,*,storage_root):
    try:
        proof=sent_image_recovery_evidence(state,task,storage_root)
        return {**proof,'response_sha256':proof['failed_response_sha256']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError):return None

def authorized_image_recovery_proof(state,task,*,storage_root):
    """Only an archived, unpublished read-only observation transition."""
    try:
        record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {};b=record.get('binding') or {}
        recovery=record.get('image_recovery') or {};require(record.get('status')=='UNKNOWN' and recovery.get('status')=='AUTHORIZED'
            and recovery.get('policy')==IMAGE_RECOVERY_POLICY)
        run=_one(state.get('runs',[]),b['new_run_id']);require(run.get('task_id')==TASK and run.get('status')=='waiting_review'
            and run.get('pid') is None and run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST'
            and run.get('error_message')=='新请求结果未知；保留原记录，不自动再次发送')
        directory=Path(b['new_request_path']).parent;response=directory/'rpa_response.json';permit=directory/'image_recovery_permit.json'
        claim=Path(storage_root).resolve()/'rpa/approved_background_retry_claims'/(b['once_key']+'.image-recovery.claim.json')
        for path in (response,permit,claim):require(not path.exists() and not path.is_symlink())
        proof=_sent_image_failure_receipt(b,recovery['failed_response_path'])
        require(all(recovery.get(k)==v for k,v in proof.items()))
        snapshot,selected=_sent_projected_state(state,task,record,run)
        require(validate_retry_state(snapshot,selected,b,storage_root) is True)
        return {**proof,'binding':b,'task_id':task['id'],'run_id':run['id'],'execution_id':b['new_execution_id'],
                'identity':b['new_identity'],'request_path':b['new_request_path'],'once_key':b['once_key'],
                'consent_id':b['consent_id'],'prompt_id':b['prompt_id'],'response_sha256':proof['failed_response_sha256']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError):return None

def validate_image_recovery(request_path,binding,*,expected_recovery=None,require_pending=True,require_unrecovered=False):
    """Replay the original send and this independent download-only permission."""
    b=binding;directory=Path(request_path).parent
    require(isinstance(expected_recovery,dict) and (not require_pending or expected_recovery.get('status')=='PENDING'))
    proof=_sent_image_failure_receipt(b,expected_recovery['failed_response_path'],require_unrecovered=False)
    require(all(expected_recovery.get(k)==v for k,v in proof.items()))
    permit_path=directory/'image_recovery_permit.json';permit=_checked_document(permit_path,expected_recovery['permit_sha256'])
    require(expected_recovery.get('permit_path')==str(permit_path)
        and permit.get('schema')=='factory.approved-background-retry-image-recovery.v1'
        and permit.get('action')==IMAGE_RECOVERY_ACTION and permit.get('binding')==b
        and type(permit.get('max_submissions')) is int and permit['max_submissions']==0
        and type(permit.get('paid_requests')) is int and permit['paid_requests']==0
        and type(permit.get('new_external_submissions')) is int and permit['new_external_submissions']==0
        and permit.get('download_only') is True and permit.get('no_new_reservation') is True
        and all(permit.get(k)==v for k,v in proof.items())
        and all(permit.get(k)==b.get(source) for k,source in (('identity','new_identity'),('execution_id','new_execution_id'),
            ('once_key','once_key'),('consent_id','consent_id'),('task_id','task_id'),('prompt_id','prompt_id'))))
    if require_unrecovered:
        for name in ('rpa_submit_receipt.json','rpa_image_recovery_ack.json','background.png','dom_evidence.json','rpa_response.pending.json'):
            path=directory/name;require(not path.exists() and not path.is_symlink())
    return proof

def validate_image_recovery_state(state,task,binding,storage_root):
    """Recheck current approval and only the already-authorized read-only action."""
    record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {};recovery=record.get('image_recovery') or {}
    require(record.get('status')=='PENDING_IMAGE_RECOVERY' and record.get('binding')==binding and recovery.get('status')=='PENDING')
    validate_image_recovery(binding['new_request_path'],binding,expected_recovery=recovery)
    run=_one(state.get('runs',[]),binding['new_run_id']);require(run.get('status') in {'queued','running'} and not run.get('error_code'))
    snapshot,selected=_sent_projected_state(state,task,record,run)
    require(validate_retry_state(snapshot,selected,binding,storage_root) is True)
    return True

def _validate_observed_image_ack(binding,response,evidence,intent,ack,wanted,common):
    """Verify a read-only observation after virtualized history, never an ACK fiction."""
    require(isinstance(evidence,dict));b=binding;directory=Path(b['new_request_path']).parent
    root=directory.parent.parent.parent.parent.parent;permit_path=directory/'image_recovery_permit.json'
    claim_path=root/'rpa/approved_background_retry_claims'/(b['once_key']+'.image-recovery.claim.json')
    require(evidence.get('policy')==IMAGE_RECOVERY_POLICY and evidence.get('permit_path')==str(permit_path)
        and evidence.get('claim_path')==str(claim_path) and evidence.get('intent_path')==str(directory/'submission_once.json')
        and type(response.get('new_external_submissions')) is int and response['new_external_submissions']==0
        and type(response.get('paid_requests')) is int and response['paid_requests']==0)
    permit=_checked_document(permit_path,evidence['permit_sha256']);claim=_checked_document(claim_path,evidence['claim_sha256'])
    proof=_sent_image_failure_receipt(b,evidence['failed_response_path'],require_unrecovered=False)
    require(evidence.get('key')==proof['key'] and evidence.get('failed_response_path')==proof['failed_response_path']
        and evidence.get('failed_response_sha256')==proof['failed_response_sha256']
        and evidence.get('intent_sha256')==proof['intent_sha256'])
    expected={**proof,'status':'PENDING','permit_path':str(permit_path),'permit_sha256':evidence['permit_sha256']}
    validate_image_recovery(b['new_request_path'],b,expected_recovery=expected,require_unrecovered=False)
    readonly={'action':IMAGE_RECOVERY_ACTION,'policy':IMAGE_RECOVERY_POLICY,'key':proof['key'],
        'identity':b['new_identity'],'execution_id':b['new_execution_id'],'once_key':b['once_key'],
        'consent_id':b['consent_id'],'task_id':b['task_id'],'prompt_id':b['prompt_id']}
    base=root/'rpa/rpa_queue'/(b['new_execution_id']+'.claim.json');once=root/'rpa/approved_background_retry_claims'/(b['once_key']+'.claim.json')
    require(claim.get('schema')=='factory.approved-background-retry-image-recovery-claim.v1'
        and all(claim.get(k)==v for k,v in readonly.items()) and claim.get('request_path')==b['new_request_path']
        and claim.get('request_sha256')==response['request_sha256'] and claim.get('permit_path')==str(permit_path)
        and claim.get('permit_sha256')==evidence['permit_sha256'] and claim.get('failed_response_path')==proof['failed_response_path']
        and claim.get('failed_response_sha256')==proof['failed_response_sha256']
        and claim.get('intent_path')==evidence['intent_path'] and claim.get('intent_sha256')==proof['intent_sha256']
        and claim.get('original_claim_path')==str(base) and claim.get('original_claim_sha256')==response['claim_sha256']
        and claim.get('original_once_claim_path')==str(once) and claim.get('original_once_claim_sha256')==response['once_claim_sha256']
        and claim.get('preflight_claim_path')==proof['preflight_resume']['claim_path']
        and claim.get('preflight_claim_sha256')==proof['preflight_resume']['claim_sha256']
        and claim.get('guard_claim_path')==proof['guard_resume']['claim_path']
        and claim.get('guard_claim_sha256')==proof['guard_resume']['claim_sha256']
        and type(claim.get('max_submissions')) is int and claim['max_submissions']==0
        and type(claim.get('paid_requests')) is int and claim['paid_requests']==0
        and type(claim.get('new_external_submissions')) is int and claim['new_external_submissions']==0
        and claim.get('download_only') is True and claim.get('no_new_reservation') is True)
    baseline=intent.get('baseline') or {};keys=baseline.get('turn_keys');history=ack.get('history') or {};current=history.get('turn_keys')
    suffix=ack.get('retained_baseline_suffix');anchor=ack.get('anchor_key');new=ack.get('new_ack_turn_key')
    require(ack.get('schema')=='factory.approved-background-retry-retained-tail-ack.v1' and ack.get('status')=='observed'
        and ack.get('action')==IMAGE_RECOVERY_ACTION and all(ack.get(k)==v for k,v in common.items() if k!='action')
        and ack.get('conversation_url')==b['conversation_url'] and ack.get('original_intent_path')==str(directory/'submission_once.json')
        and ack.get('original_intent_sha256')==proof['intent_sha256'] and ack.get('baseline_turn_keys')==keys
        and ack.get('source_scope')=='SAME_EXPLICIT_NEW_TURN_PAIR' and ack.get('author_role')=='UNVERIFIED'
        and isinstance(keys,list) and keys and len(keys)==len(set(keys)) and baseline.get('url')==b['conversation_url']
        and baseline.get('duplicate_turn_keys') is False and isinstance(current,list) and len(current)==len(set(current))
        and history.get('url')==b['conversation_url'] and history.get('duplicate_turn_keys') is False
        and isinstance(suffix,list) and suffix and len(suffix)<=len(keys) and suffix==keys[-len(suffix):]
        and current[:len(suffix)]==suffix and anchor==keys[-1]==suffix[-1]
        and type(ack.get('anchor_index')) is int and ack['anchor_index']==len(suffix)-1
        and type(ack.get('baseline_suffix_start_index')) is int and ack['baseline_suffix_start_index']==len(keys)-len(suffix)
        and not any(k in set(keys) for k in current[len(suffix):])
        and isinstance(new,str) and new not in keys and new!=b['original_prompt_turn_key']
        and type(ack.get('new_turn_index')) is int and ack['new_turn_index']>ack['anchor_index']
        and ack['new_turn_index']<len(current) and current[ack['new_turn_index']]==new
        and response.get('baseline_turn_keys')==keys and response.get('new_ack_turn_key')==new)
    fresh=[m for m in history.get('matches',[]) if m.get('turn_key') not in keys]
    require(len(fresh)==1 and fresh[0].get('turn_key')==new and fresh[0].get('instruction_normalized')==wanted
        and fresh[0].get('prompt_exact_count')==1)
    return new
