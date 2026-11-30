"""Read-only contracts for an explicitly adopted, independently generated image.

This module does not establish that a user approved an image or that a capture
was performed by the authorized worker. The caller must derive ``binding`` and
``original`` from current, independently verified production records, verify
ownership and source of the capture request and response, and repeat these
checks at the transaction boundary. Nothing here mutates the original ticket.
"""
from __future__ import annotations

import hashlib
import json
import re
import struct
import io
import subprocess
import zlib
from pathlib import Path
from datetime import datetime

_SHA = re.compile(r'^[a-f0-9]{64}$')
_EXEC = re.compile(r'^[a-f0-9]{32}$')
_CHAT = re.compile(r'^https://chatgpt\.com/c/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$')
LEDGER_SELECTION_POLICY = 'target-authorization-first-v1'
_ORIGINAL_HASHES = ('request_sha256', 'submit_receipt_sha256', 'presubmit_checkpoint_sha256',
    'source_response_sha256', 'original_claim_sha256', 'download_claim_sha256', 'reservation_ledger_sha256')
_BINDING_HASHES = ('rgb_sha256', 'alpha_sha256', 'manifest_sha256', 'source_sha256', 'instruction_sha256', 'export_identity')
_BINDING_IDS = ('task_id', 'run_id', 'batch_id', 'queue_id', 'prompt_id', 'confirmation_id',
    'person_asset_id', 'source_asset_id', 'manual_review_id', 'first_review_id',
    'original_prompt_turn_key', 'adopted_turn_key')


def _require(condition, code='ADOPTION_EVIDENCE_INVALID'):
    if not condition:
        raise ValueError(code)


def _read(path, *, limit):
    p = Path(path)
    _require(not p.is_symlink() and p.is_file(), 'ADOPTION_EVIDENCE_FILE_MISSING')
    try:
        with p.open('rb') as handle:
            before = handle.seek(0, 2)
            _require(0 < before <= limit, 'ADOPTION_EVIDENCE_FILE_SIZE')
            handle.seek(0)
            data = handle.read(limit + 1)
            _require(len(data) == before and len(data) <= limit, 'ADOPTION_EVIDENCE_FILE_CHANGED')
        return data
    except OSError as exc:
        raise ValueError('ADOPTION_EVIDENCE_FILE_MISSING') from exc


def _document(path, digest):
    _require(isinstance(digest, str) and bool(_SHA.fullmatch(digest)))
    data = _read(path, limit=8 * 1024 * 1024)
    _require(hashlib.sha256(data).hexdigest() == digest, 'ADOPTION_EVIDENCE_HASH_CHANGED')
    try:
        value = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError('ADOPTION_EVIDENCE_JSON_INVALID') from exc
    _require(isinstance(value, dict))
    return value


def _normal(value):
    return re.sub(r'\s+', ' ', value).strip() if isinstance(value, str) else ''


def _canonical_digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def _matching_reservation(storage_root, original):
    """Locate exactly one original authorization and reservation, read only."""
    root=Path(storage_root).resolve()/'external_budget'
    _require(not root.is_symlink() and root.is_dir(), 'ADOPTION_LEDGER_MISSING')
    matches=[];authorizations=0
    for path in root.glob('*.json'):
        if path.name=='active.json':
            continue
        raw=_read(path,limit=8*1024*1024)
        try: ledger=json.loads(raw)
        except (UnicodeDecodeError,json.JSONDecodeError) as exc:
            raise ValueError('ADOPTION_LEDGER_INVALID') from exc
        _require(isinstance(ledger,dict),'ADOPTION_LEDGER_INVALID')
        if ledger.get('authorization_id') != original.get('reservation_authorization_id'):
            continue
        authorizations+=1
        _require(isinstance(ledger.get('requests'),list),'ADOPTION_LEDGER_INVALID')
        entries=[entry for entry in ledger['requests'] if isinstance(entry,dict)
            and entry.get('family')=='background' and entry.get('request_key')==original.get('reservation_key')]
        for entry in entries:matches.append((path,raw,ledger,entry))
    _require(authorizations==1 and len(matches)==1,'ADOPTION_LEDGER_RESERVATION_CHANGED')
    _require(matches[0][3].get('status')=='RESERVED','ADOPTION_LEDGER_RESERVATION_CHANGED')
    return matches[0]


def capture_original_ledger(storage_root, original_evidence):
    """Return the original raw ledger and one stable reservation digest.

    The registering caller creates the immutable snapshot after validating this
    value. The function itself makes no filesystem writes.
    """
    _require(isinstance(original_evidence,dict))
    _,raw,_,entry=_matching_reservation(storage_root,original_evidence)
    _require(hashlib.sha256(raw).hexdigest()==original_evidence.get('reservation_ledger_sha256'),
             'ADOPTION_LEDGER_CHANGED_BEFORE_REGISTRATION')
    return raw,_canonical_digest(entry)


def _verify_png_decode(data):
    """Decode the entire bounded PNG; imported lazily for SDK-only consumers."""
    try:
        from PIL import Image
    except ImportError:
        try:
            result = subprocess.run(['ffmpeg','-nostdin','-v','error','-xerror','-threads','1',
                '-f','image2pipe','-c:v','png','-i','pipe:0','-frames:v','1','-f','null','-'],
                input=data,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,timeout=30,check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ValueError('ADOPTION_IMAGE_DECODE_FAILED') from exc
        _require(result.returncode == 0, 'ADOPTION_IMAGE_DECODE_FAILED')
        return
    try:
        with Image.open(io.BytesIO(data)) as image:
            _require(image.format == 'PNG', 'ADOPTION_IMAGE_DECODE_FAILED')
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    except Exception as exc:
        raise ValueError('ADOPTION_IMAGE_DECODE_FAILED') from exc


def _quota_text(text):
    """Require explicit image-limit and inability statements, not generic warnings."""
    s = _normal(text).casefold()
    limit = ('上限' in s or '限额' in s or 'limit' in s or 'quota' in s)
    image = ('图像' in s or '图片' in s or 'image' in s)
    failed = ('无法' in s or '未能' in s or '不能' in s or 'cannot' in s or "can't" in s or 'unable' in s)
    return bool(s and limit and image and failed)


def validate_capture_permission(request_path, permit_path, expected_binding):
    """Check persisted consent against the exact independent export request.

    The caller must independently obtain ``expected_binding`` from the current
    PENDING_CAPTURE intent, and recheck approval, asset and task state. This
    function reads files only; it never creates a claim or sends a request.
    """
    _require(isinstance(expected_binding, dict))
    b = expected_binding
    _require(b.get('decision') == 'ADOPT_EXISTING_IMAGE'
             and all(isinstance(b.get(k), str) and b[k].strip() for k in _BINDING_IDS)
             and all(isinstance(b.get(k), str) and _SHA.fullmatch(b[k]) for k in _BINDING_HASHES)
             and bool(_CHAT.fullmatch(str(b.get('conversation_url') or '')))
             and bool(_EXEC.fullmatch(str(b.get('original_execution_id') or '')))
             and bool(_EXEC.fullmatch(str(b.get('export_execution_id') or '')))
             and b['original_execution_id'] != b['export_execution_id']
             and b['original_prompt_turn_key'] != b['adopted_turn_key'])
    request_file, permit_file = Path(request_path), Path(permit_path)
    _require(request_file.name == 'background_image_request.json'
             and permit_file.name == 'approved_existing_image_permit.json'
             and request_file.resolve().parent == permit_file.resolve().parent)
    request_bytes, permit_bytes = _read(request_file, limit=8*1024*1024), _read(permit_file, limit=8*1024*1024)
    try:
        request, permit = json.loads(request_bytes), json.loads(permit_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError('ADOPTION_PERMISSION_JSON_INVALID') from exc
    _require(isinstance(request, dict) and isinstance(permit, dict))
    material = {'action':'adopt_approved_existing_image', 'execution_id':b['export_execution_id'],
        **{k:b[k] for k in ('confirmation_id','task_id','prompt_id','original_execution_id',
            'original_prompt_turn_key','adopted_turn_key','instruction_sha256','conversation_url')}}
    identity = hashlib.sha256(json.dumps(material,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
    _require(identity == b['export_identity'] and request.get('schema') == 'factory.approved-existing-image-request.v1'
             and request.get('action') == material['action'] and request.get('identity') == identity
             and request.get('execution_id') == b['export_execution_id'] and request.get('binding') == b
             and type(request.get('paid_requests')) is int and request['paid_requests'] == 0)
    for key in ('confirmation_id','task_id','prompt_id','original_execution_id','original_prompt_turn_key','adopted_turn_key','instruction_sha256'):
        _require(request.get(key) == b[key])
    _require(request.get('chatgpt_url') == b['conversation_url']
             and hashlib.sha256(_normal(request.get('instruction')).encode()).hexdigest() == b['instruction_sha256'])
    original_file = Path(request.get('original_request_path') or '')
    original_bytes = _read(original_file, limit=8*1024*1024)
    _require(hashlib.sha256(original_bytes).hexdigest() == request.get('original_request_sha256') == b.get('request_sha256'))
    try:
        original_request = json.loads(original_bytes)
    except (UnicodeDecodeError,json.JSONDecodeError) as exc:
        raise ValueError('ADOPTION_ORIGINAL_REQUEST_INVALID') from exc
    _require(isinstance(original_request, dict) and original_request.get('action') == 'generate'
             and original_request.get('execution_id') == b['original_execution_id']
             and original_request.get('identity') == b.get('identity')
             and original_request.get('chatgpt_url') == b['conversation_url']
             and original_request.get('instruction') == request.get('instruction'))
    directory = request_file.resolve().parent
    _require(Path(request.get('download_dir') or '').resolve() == directory
             and Path(request.get('response_path') or '').resolve() == directory/'rpa_response.json')
    _require(permit.get('schema') == 'factory.approved-existing-image-permit.v1'
             and permit.get('action') == material['action'] and permit.get('binding') == b
             and permit.get('request_sha256') == hashlib.sha256(request_bytes).hexdigest()
             and type(permit.get('paid_requests')) is int and permit['paid_requests'] == 0)
    for key in ('identity','execution_id','confirmation_id','task_id','prompt_id'):
        _require(permit.get(key) == request.get(key))
    return {'request_sha256':hashlib.sha256(request_bytes).hexdigest(), 'identity':identity,
            'execution_id':b['export_execution_id'], 'paid_requests':0}


def validate_adoption(binding, original_evidence, export_evidence, image_path):
    """Validate one export without registering assets or resolving old failures.

    Original and export execution IDs must be independently bound by a caller
    that has verified the corresponding original proof, user decision and new
    capture claim against current production state. DOM role metadata may be
    unavailable; this is recorded honestly and never represented as AI PASS.
    """
    _require(all(isinstance(x, dict) for x in (binding, original_evidence, export_evidence)))
    b, old, out = binding, original_evidence, export_evidence
    _require(all(isinstance(b.get(k), str) and b[k].strip() for k in _BINDING_IDS))
    _require(all(isinstance(b.get(k), str) and _SHA.fullmatch(b[k]) for k in _BINDING_HASHES))
    _require(type(b.get('cursor')) is int and b['cursor'] >= 0)
    _require(b.get('decision') == 'ADOPT_EXISTING_IMAGE' and bool(_CHAT.fullmatch(str(b.get('conversation_url') or ''))))
    _require(bool(_EXEC.fullmatch(str(b.get('original_execution_id') or '')))
             and bool(_EXEC.fullmatch(str(b.get('export_execution_id') or '')))
             and b['original_execution_id'] != b['export_execution_id']
             and b['original_prompt_turn_key'] != b['adopted_turn_key'])
    _require(old.get('late_bound_image_recovery') is True and old.get('lookup_only') is True
             and old.get('completed') is False and old.get('execution_id') == b['original_execution_id']
             and old.get('prompt_turn_key') == b['original_prompt_turn_key'] and old.get('prompt_id') == b['prompt_id']
             and bool(_SHA.fullmatch(str(old.get('identity') or '')))
             and all(isinstance(old.get(k), str) and _SHA.fullmatch(old[k]) for k in _ORIGINAL_HASHES)
             and all(isinstance(old.get(k), str) and old[k] for k in ('reservation_key', 'reservation_authorization_id')))
    _require(all(b.get(k) == old.get(k) for k in ('identity', *_ORIGINAL_HASHES,
                                                   'reservation_key','reservation_authorization_id')))
    baseline = old.get('baseline_turn_keys')
    _require(isinstance(baseline, list) and len(baseline) == len(set(baseline))
             and all(isinstance(x, str) and x for x in baseline)
             and b['original_prompt_turn_key'] not in baseline and b['adopted_turn_key'] not in baseline)
    _require(out.get('schema') == 'factory.approved-existing-image-export.v1' and out.get('status') == 'READY'
             and out.get('action') == 'adopt_approved_existing_image' and type(out.get('paid_requests')) is int
             and out['paid_requests'] == 0 and out.get('resized') is False
             and out.get('identity') == b['export_identity'] and out.get('execution_id') == b['export_execution_id']
             and out.get('original_execution_id') == b['original_execution_id'])
    for field in ('confirmation_id', 'task_id', 'prompt_id', 'conversation_url', 'instruction_sha256',
                  'original_prompt_turn_key', 'adopted_turn_key'):
        _require(out.get(field) == b[field])
    image, dom, quota, claim = (Path(image_path), Path(out.get('dom_evidence_path') or ''),
        Path(out.get('original_evidence_path') or ''), Path(out.get('claim_path') or ''))
    _require(str(out.get('image') or '') and Path(out['image']).resolve() == image.resolve())
    _require(dom.resolve().parent == image.resolve().parent == quota.resolve().parent)
    _require(claim.name == b['export_execution_id'] + '.claim.json')
    recorded_claim = _document(claim, out.get('claim_sha256'))
    _require(recorded_claim.get('schema') == 'factory.approved-existing-image-claim.v1'
             and recorded_claim.get('identity') == b['export_identity']
             and recorded_claim.get('execution_id') == b['export_execution_id']
             and recorded_claim.get('confirmation_id') == b['confirmation_id']
             and recorded_claim.get('action') == out['action']
             and recorded_claim.get('task_id') == b['task_id'] and recorded_claim.get('prompt_id') == b['prompt_id']
             and type(recorded_claim.get('paid_requests')) is int and recorded_claim['paid_requests'] == 0)
    for key in ('request_path','request_sha256','permit_path','permit_sha256'):
        _require(isinstance(out.get(key),str) and out[key] and recorded_claim.get(key)==out[key])
    request_path,permit_path=Path(out['request_path']),Path(out['permit_path'])
    _require(request_path.resolve().parent == image.resolve().parent
             and hashlib.sha256(_read(request_path,limit=8*1024*1024)).hexdigest()==out['request_sha256']
             and hashlib.sha256(_read(permit_path,limit=8*1024*1024)).hexdigest()==out['permit_sha256'])
    validate_capture_permission(request_path,permit_path,b)
    request=json.loads(_read(request_path,limit=8*1024*1024))
    original_path=Path(request['original_request_path']).resolve()
    _require(original_path.parent.name.startswith('BG') and original_path.parents[2].name==b['task_id']
             and original_path.parents[3].name=='backgrounds' and original_path.parents[4].name=='rpa'
             and claim.resolve().parent == original_path.parents[4]/'rpa_queue')
    quota_observation = _document(quota, out.get('original_evidence_sha256'))
    evidence = _document(dom, out.get('dom_evidence_sha256'))
    _require(quota_observation.get('schema') == 'factory.original-quota-observation.v1'
             and quota_observation.get('conversation_url') == b['conversation_url']
             and evidence.get('schema') == 'factory.approved-existing-image-dom.v1')
    before, after = evidence.get('before'), evidence.get('after')
    _require(isinstance(before, dict) and isinstance(after, dict) and before == after
             and before.get('status') == 'READY' and before.get('url') == b['conversation_url'])
    prior, chosen = before.get('original'), before.get('adopted')
    _require(isinstance(prior, dict) and isinstance(chosen, dict) and quota_observation.get('turn') == prior)
    _require(type(prior.get('turn_index')) is int and type(chosen.get('turn_index')) is int
             and 0 <= prior['turn_index'] < chosen['turn_index'])
    _require(prior.get('turn_key') == b['original_prompt_turn_key'] and prior.get('quota_exhausted') is True
             and type(prior.get('image_count')) is int and prior['image_count'] == 0
             and _quota_text(prior.get('quota_text')))
    _require(chosen.get('turn_key') == b['adopted_turn_key']
             and chosen.get('source_scope') == 'SAME_EXPLICIT_TURN_PAIR' and chosen.get('author_role') == 'UNVERIFIED'
             and type(chosen.get('image_count')) is int and chosen['image_count'] == 1
             and type(chosen.get('candidate_count')) is int and chosen['candidate_count'] == 1
             and chosen.get('image_complete') is True and isinstance(chosen.get('src'), str) and chosen['src'])
    for row in (prior, chosen):
        _require(type(row.get('container_count')) is int and row['container_count'] == 1
                 and type(row.get('prompt_exact_count')) is int and row['prompt_exact_count'] == 1)
    instruction = _normal(chosen.get('instruction_normalized'))
    observed = _normal(prior.get('observed_turn_text'))
    quota_text = _normal(prior.get('quota_text'))
    _require(instruction and hashlib.sha256(instruction.encode()).hexdigest() == b['instruction_sha256']
             and _normal(prior.get('instruction_normalized')) == instruction
             and instruction in observed and quota_text in observed and quota_text not in instruction)
    data = _read(image, limit=50 * 1024 * 1024)
    _require(isinstance(out.get('image_sha256'), str) and bool(_SHA.fullmatch(out['image_sha256']))
             and hashlib.sha256(data).hexdigest() == out['image_sha256'], 'ADOPTION_IMAGE_HASH_CHANGED')
    _require(len(data) >= 33 and data[:8] == b'\x89PNG\r\n\x1a\n' and data[8:16] == b'\x00\x00\x00\rIHDR'
             and zlib.crc32(data[12:29]) == struct.unpack('>I', data[29:33])[0], 'ADOPTION_IMAGE_INVALID')
    width, height = struct.unpack('>II', data[16:24])
    _require(width >= 512 and height >= 512 and width * height <= 100_000_000
             and type(out.get('export_width')) is int and type(out.get('export_height')) is int
             and (width, height) == (out['export_width'], out['export_height'])
             and (width, height) == (chosen.get('width'), chosen.get('height')), 'ADOPTION_IMAGE_DIMENSIONS_CHANGED')
    _verify_png_decode(data)
    old_keys = ('identity', 'execution_id', 'prompt_turn_key', *_ORIGINAL_HASHES,
                'reservation_key', 'reservation_authorization_id', 'baseline_turn_keys')
    identity = {'binding':{k:b[k] for k in (*_BINDING_IDS, *_BINDING_HASHES, 'cursor','decision',
        'original_execution_id','export_execution_id','conversation_url')},
        'original':{k:old[k] for k in old_keys}, 'image_sha256':out['image_sha256'],
        'dom_evidence_sha256':out['dom_evidence_sha256'],'quota_evidence_sha256':out['original_evidence_sha256'],
        'claim_sha256':out['claim_sha256'],'request_sha256':out['request_sha256'],'permit_sha256':out['permit_sha256']}
    return {'status':'VALIDATED','source_system':'MANUAL_EXTERNAL_RETRY',
        'original_execution_id':b['original_execution_id'],'export_execution_id':b['export_execution_id'],
        'original_prompt_turn_key':b['original_prompt_turn_key'],'adopted_turn_key':b['adopted_turn_key'],
        'image_sha256':out['image_sha256'],'adoption_key':hashlib.sha256(json.dumps(identity,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
        'original_result':'QUOTA_NO_IMAGE','paid_requests':0}


def _hash_file(path):
    p=Path(path)
    _require(not p.is_symlink() and p.is_file(), 'ADOPTION_MEDIA_MISSING')
    try:
        digest=hashlib.sha256()
        with p.open('rb') as handle:
            for chunk in iter(lambda:handle.read(4*1024*1024), b''):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError as exc:
        raise ValueError('ADOPTION_MEDIA_MISSING') from exc


def _ledger_replay(storage_root, binding, resolution, capture_directory):
    snapshot=Path(resolution.get('ledger_snapshot_path') or '')
    _require(snapshot.resolve()==capture_directory.resolve()/'original-ledger-snapshot.json')
    raw=_read(snapshot,limit=8*1024*1024)
    _require(hashlib.sha256(raw).hexdigest()==resolution.get('ledger_snapshot_sha256')==binding.get('reservation_ledger_sha256'))
    try: previous=json.loads(raw)
    except (UnicodeDecodeError,json.JSONDecodeError) as exc:raise ValueError('ADOPTION_LEDGER_INVALID') from exc
    _require(isinstance(previous,dict) and previous.get('authorization_id')==binding.get('reservation_authorization_id')
             and isinstance(previous.get('requests'),list))
    entries=[r for r in previous['requests'] if isinstance(r,dict) and r.get('family')=='background'
             and r.get('request_key')==binding.get('reservation_key')]
    _require(len(entries)==1 and entries[0].get('status')=='RESERVED'
             and _canonical_digest(entries[0])==resolution.get('ledger_entry_sha256'))
    _,_,live,entry=_matching_reservation(storage_root,binding)
    _require(_canonical_digest(entry)==resolution['ledger_entry_sha256'])
    _require({k:v for k,v in live.items() if k!='requests'}=={k:v for k,v in previous.items() if k!='requests'})
    old_requests=previous['requests'];new_requests=live['requests']
    _require(len(new_requests)>=len(old_requests) and new_requests[:len(old_requests)]==old_requests)
    seen=set()
    for row in new_requests:
        _require(isinstance(row,dict) and isinstance(row.get('family'),str) and row['family']
                 and isinstance(row.get('request_key'),str) and row['request_key'])
        key=(row['family'],row['request_key']);_require(key not in seen);seen.add(key)
    for row in new_requests[len(old_requests):]:
        _require(row.get('status')=='RESERVED' and isinstance(row.get('reserved_at'),str) and row['reserved_at'])
        try:
            parsed=datetime.fromisoformat(row['reserved_at'].replace('Z','+00:00'))
            _require(parsed.tzinfo is not None)
        except ValueError as exc:
            raise ValueError('ADOPTION_LEDGER_APPEND_INVALID') from exc


def _exact_row(rows,identifier):
    result=[r for r in rows if isinstance(r,dict) and r.get('id')==identifier]
    _require(len(result)==1)
    return result[0]


def _approved_review(state, task_id, review_id, asset_id):
    review=_exact_row(state.get('reviews',[]),review_id)
    _require(review.get('task_id')==task_id and review.get('asset_id')==asset_id and review.get('status')=='approved')
    relevant=[row for row in state.get('reviews',[]) if isinstance(row,dict)
              and row.get('task_id')==task_id and row.get('asset_id')==asset_id]
    def review_order(pair):
        parts=str(pair[1].get('id') or '').split('-')
        timestamp=parts[1] if len(parts)>1 and parts[1].isdigit() else ''
        created=''.join(c for c in str(pair[1].get('created_at') or '') if c.isdigit())[:20]
        return created or timestamp,pair[0]
    _require(max(enumerate(relevant),key=review_order)[1].get('id')==review_id)
    _require(any(a.get('task_id')==task_id and a.get('action')=='review.approve' and a.get('entity_id')==review_id
                 for a in state.get('audits',[]) if isinstance(a,dict)))


def reconciled_existing_background(state, task, *, storage_root, verify_media=False):
    """Replay a consumed independent-image adoption without clearing UNKNOWN.

    A caller supplies one consistent DB snapshot. This function reads saved
    evidence and registered asset paths, but does not acquire production locks,
    mutate state, submit work or rely on the current queue cursor/batch status.
    The one exception it returns is scoped to the verified original ticket.
    """
    try:
        _require(isinstance(state,dict) and isinstance(task,dict) and task.get('execution_mode')=='integration')
        production=task.get('context',{}).get('production',{})
        record=production.get('existing_background_adoption') or {}
        b=record.get('binding') or {}; basis=record.get('basis') or {}; resolution=record.get('resolution') or {}
        _require(record.get('status')=='CONSUMED' and record.get('decision')=='ADOPT_EXISTING_IMAGE'
                 and record.get('authority')=='EXPLICIT_USER_CHOICE' and b.get('decision')==record['decision']
                 and record.get('confirmation_id')==b.get('confirmation_id') and b.get('task_id')==task.get('id')
                 and production.get('current_person_asset_id')==b.get('person_asset_id')
                 and not production.get('asset_family_deleted') and isinstance(basis,dict)
                 and all(b.get(k)==v for k,v in basis.items()))
        _require(resolution.get('schema')=='factory.manual-external-retry-resolution.v1'
                 and resolution.get('original_run_id')==b.get('run_id')
                 and resolution.get('original_execution_id')==b.get('original_execution_id')
                 and resolution.get('export_execution_id')==b.get('export_execution_id')
                 and isinstance(resolution.get('validated_at'),str) and resolution['validated_at'])
        run=_exact_row(state.get('runs',[]),b['run_id'])
        _require(run.get('task_id')==task['id'] and run.get('stage')=='background'
                 and run.get('provider')=='BackgroundRPAAdapter' and run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST'
                 and run.get('status') in {'failed','waiting_review'})
        batch=_exact_row(state.get('batches',[]),b['batch_id'])
        _require(batch.get('task_ids')==[task['id']] and len(batch.get('items',[]))==1
                 and batch['items'][0].get('task_id')==task['id'])
        groups=[g for t in state.get('tasks',[]) for g in t.get('context',{}).get('person_serial_queues',[])
                if g.get('id')==b.get('queue_id')]
        _require(len(groups)==1 and type(b.get('cursor')) is int and type(groups[0].get('cursor')) is int
                 and groups[0]['cursor']>=b['cursor']>=0 and b['cursor']<len(groups[0].get('items',[])))
        item=groups[0]['items'][b['cursor']]
        for k in ('task_id','person_asset_id','rgb_sha256','alpha_sha256','source_asset_id','source_sha256','manual_review_id'):
            _require(item.get(k)==b.get(k))
        _require(not item.get('ordinary_review_id'))
        assets=state.get('assets',[]);person=_exact_row(assets,b['person_asset_id']);source=_exact_row(assets,b['source_asset_id'])
        image=_exact_row(assets,resolution['image_asset_id'])
        for asset,kind in ((person,'person'),(source,'source'),(image,'background')):
            _require(asset.get('task_id')==task['id'] and asset.get('type')==kind and asset.get('registry_status')=='registered'
                     and str(asset.get('status') or '').lower() not in {'failed','rejected','media_deleted'})
        _require(person.get('status')=='approved' and person.get('sha256')==b['rgb_sha256']
                 and source.get('sha256')==b['source_sha256'] and image.get('sha256')==resolution.get('image_sha256')
                 and image.get('source_system')=='MANUAL_EXTERNAL_RETRY')
        pref=person.get('legacy_reference') or {};iref=image.get('legacy_reference') or {}
        _require(all(pref.get(k)==b.get(k) for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256'))
                 and not pref.get('superseded_by_person_asset_id') and iref.get('prompt_id')==b.get('prompt_id')
                 and bool(_SHA.fullmatch(str(iref.get('factory_fingerprint') or ''))))
        manual=production.get('manual_person_review') or {}
        _require(manual.get('mode')=='HUMAN_PERSON_ACCEPTANCE' and manual.get('review_id')==b.get('manual_review_id')
                 and manual.get('person_asset_id')==b['person_asset_id'] and manual.get('person_sha256')==b['rgb_sha256']
                 and all(manual.get(k)==b.get(k) for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256')))
        _approved_review(state,task['id'],b['manual_review_id'],person['id'])
        first=production.get('first_composition') or {}
        _require(first.get('status') in {'PASS','VERIFIED'} and first.get('human_review')=='APPROVED'
                 and first.get('review_id')==b.get('first_review_id') and first.get('person_asset_id')==person['id']
                 and first.get('source_sha256')==source['sha256'] and first.get('rgb_sha256')==person['sha256']
                 and first.get('alpha_sha256')==pref['alpha_sha256'])
        first_asset=_exact_row(assets,first['composition_asset_id'])
        _require(first_asset.get('task_id')==task['id'] and first_asset.get('type')=='compose'
                 and first_asset.get('registry_status')=='registered' and first_asset.get('sha256')==first.get('composition_sha256')
                 and str(first_asset.get('status') or '').lower() not in {'failed','rejected','media_deleted'}
                 and not (first_asset.get('legacy_reference') or {}).get('superseded_by_person_asset_id'))
        first_background=_exact_row(assets,first['background_asset_id'])
        _require(first_background.get('task_id')==task['id'] and first_background.get('type')=='background'
                 and first_background.get('registry_status')=='registered'
                 and first_background.get('sha256')==first.get('background_sha256')
                 and str(first_background.get('status') or '').lower() not in {'failed','rejected','media_deleted'})
        _approved_review(state,task['id'],b['first_review_id'],first_asset['id'])
        prompt=_exact_row(state.get('prompts',[]),b['prompt_id'])
        _require(prompt.get('task_id')==task['id'] and prompt.get('status')=='READY' and prompt.get('ordinal')==9)
        manual_image=iref.get('manual_external_retry') or {}
        expected_ref={'confirmation_id':b['confirmation_id'],'original_run_id':b['run_id'],
            'original_execution_id':b['original_execution_id'],'export_execution_id':b['export_execution_id'],
            'adoption_key':resolution['adoption_key'],'response_path':resolution['response_path'],
            'response_sha256':resolution['response_sha256']}
        _require(manual_image==expected_ref)
        root=Path(storage_root).resolve();capture_request=Path(record['export_request_path'])
        capture_directory=root/'rpa'/'existing_image_adoptions'/task['id']/b['export_execution_id']
        _require(not any(path.is_symlink() for path in (capture_directory,capture_directory.parent,capture_directory.parent.parent))
                 and capture_request.resolve()==capture_directory/'background_image_request.json'
                 and Path(resolution['response_path']).resolve()==capture_directory/'rpa_response.json')
        response=_document(resolution['response_path'],resolution['response_sha256'])
        _require(bool(image.get('external_path') or image.get('storage_path'))
                 and Path(image.get('external_path') or image['storage_path']).resolve()==Path(response.get('image') or '').resolve())
        handler_sha=record.get('capture_handler_sha256')
        _require(isinstance(handler_sha,str) and _SHA.fullmatch(handler_sha)
                 and response.get('capture_handler_sha256')==handler_sha
                 and response.get('capture_policy')=='approved-existing-turn-pair-capture-v1')
        _ledger_replay(root,b,resolution,capture_directory)
        from app.integrations import factory_shadowbot_chatgpt as desktop
        _require(Path(desktop.rpa_storage_root()).resolve()==root/'rpa')
        original_path=Path(basis['request_path'])
        request_path,request=desktop.read_request(original_path)
        original=desktop.late_submitted_download_proof(request_path,request)
        _require(original and original.get('completed') is False and original.get('late_bound_image_recovery') is True)
        original={**original,'reservation_ledger_sha256':binding_ledger_sha(b,resolution),'prompt_id':b['prompt_id']}
        validated=validate_adoption(b,original,response,response['image'])
        _require(validated.get('adoption_key')==resolution.get('adoption_key')
                 and validated.get('image_sha256')==resolution.get('image_sha256'))
        if verify_media:
            for asset,expected in ((person,b['rgb_sha256']),(source,b['source_sha256']),(image,resolution['image_sha256'])):
                _require(_hash_file(asset.get('external_path') or asset['storage_path'])==expected)
            _require(_hash_file(pref['alpha_path'])==b['alpha_sha256'] and _hash_file(pref['manifest_path'])==b['manifest_sha256'])
            _require(_hash_file(first_background.get('external_path') or first_background['storage_path'])==first['background_sha256']
                     and _hash_file(first_asset.get('external_path') or first_asset['storage_path'])==first['composition_sha256'])
        return {'original_run_id':b['run_id'],'original_execution_id':b['original_execution_id'],
                'export_execution_id':b['export_execution_id'],'image_asset_id':image['id'],'adoption_key':validated['adoption_key']}
    except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,ImportError):
        return None


def binding_ledger_sha(binding, resolution):
    _require(binding.get('reservation_ledger_sha256')==resolution.get('ledger_snapshot_sha256'))
    return binding['reservation_ledger_sha256']
