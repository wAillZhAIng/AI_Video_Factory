"""Match a saved background Run to its original RPA ticket; no provider calls."""
import hashlib
import json
from pathlib import Path

import yaml

from app.integrations import factory_shadowbot_chatgpt as desktop
from app.integrations.asset_registry import file_hash, probe_media
from app.integrations.background_skip import recorded_background_skip, settled_skip_ticket
from app.integrations.legacy.video_worker import entry_for


def bound_download_proof(settings, state, task, run, *, for_skip=False):
    try:
        if (run.get('stage') != 'background' or run.get('provider') != 'BackgroundRPAAdapter'
                or not for_skip and run.get('error_code') not in {'BACKGROUND_IMAGE_IDENTITY_UNCONFIRMED', 'BACKGROUND_DOWNLOAD_PENDING',
                    'BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION', 'LEGACY_STAGE_FAILED','UNKNOWN_EXTERNAL_REQUEST'}):
            return None
        if not for_skip and recorded_background_skip(state, task, run):
            return None
        storage = Path(settings.storage_root).resolve()
        directory = Path(run['stdout_log_path']).resolve().parent.parent
        if directory.name != run['id'] or not directory.is_relative_to(storage):
            return None
        context = json.loads((directory/'context.json').read_text())
        current = task['context']['task_context']
        if (context.get('run_id') != run['id'] or context.get('task_id') != task['id']
                or any(context.get(k) != current.get(k) for k in ('context_id','country','keyword','product_id'))):
            return None
        job = context['job']
        prompts = [p for p in state['prompts'] if p['task_id'] == task['id'] and p['status'] == 'READY'
            and f"BG{p['ordinal']:02d}" == job['id'] and p['prompt'] == job['prompt']
            and p['negative_prompt'] == job['negative_prompt'] and p['scene_type'] == job['scene']]
        if len(prompts) != 1:
            return None
        source = Path(context['source_video']).resolve()
        source_sha = file_hash(source)
        if not any(a['task_id']==task['id'] and a['type']=='source' and a.get('registry_status')=='registered'
                   and a.get('sha256')==source_sha for a in state['assets']):
            return None
        media = probe_media(source)
        # Compare today's configuration before entering the ordinary cached stage.
        config = yaml.safe_load((Path(settings.legacy_video_auto_root)/'config.yaml').read_text())
        identity = hashlib.sha256(json.dumps({'entry':entry_for(context),'job':job,'source_sha256':source_sha,
            'app_id':config['rpa_app_id'],'chatgpt_url':config['rpa_chatgpt_url'],
            'width':media['width'],'height':media['height']},sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        path = storage/'rpa/backgrounds'/task['id']/identity/job['id']/'background_image_request.json'
        request_path, request = desktop.read_request(path)
        if str(request.get('chatgpt_url','')).rstrip('/') != str(config.get('rpa_chatgpt_url','')).rstrip('/'):
            return None
        sidecar=json.loads((request_path.parent/'background_image.json').read_text())
        if sidecar.get('app_id') != config.get('rpa_app_id') or sidecar.get('instruction') != request.get('instruction'):
            return None
        fission_round = int(context.get('fission_round') or 1)
        round_suffix = f"\n（第{fission_round}轮裂变新背景）" if fission_round > 1 else ""
        expected_instruction = (f"请直接生成一张背景图片，单张静态实景摄影图，用于{context['country']}市场的"
            f"{context['keyword']}产品人像视频背景。画幅比例 {media['width']}:{media['height']}。"
            "画面中不要出现人物、手、产品、包装、品牌Logo、水印或文字；中央留出人物位置。"
            "不要生成视频、拼图或多张图片。场景要求：\n" + job['prompt'] +
            "\n避免以下内容：\n" + job['negative_prompt'] + round_suffix)
        if request['instruction'] != expected_instruction:
            return None
        if for_skip:
            ticket = settled_skip_ticket(storage, request_path, request)
            return {'ticket':ticket, 'prompt_id':prompts[0]['id'], 'ordinal':prompts[0]['ordinal']} if ticket else None
        from app.integrations.empty_history_repair import proof as empty_history_proof
        empty=empty_history_proof(request_path,storage)
        if empty:
            return {**empty,'prompt_id':prompts[0]['id'],'ordinal':prompts[0]['ordinal'],'completed':False,
                    'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
        late = desktop.late_submitted_download_proof(request_path, request)
        if late:
            return {**late, 'prompt_id':prompts[0]['id'], 'ordinal':prompts[0]['ordinal'],
                    'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
        permit_path=request_path.parent/'one_click_download_repair.json'
        if ((request_path.parent/'late_bound_download_intent.json').exists()
                or permit_path.is_file() and json.loads(permit_path.read_text()).get('late_bound_image_recovery')):
            return None  # A failed strict late proof cannot fall through to a weaker generic import.
        if run.get('error_code')=='UNKNOWN_EXTERNAL_REQUEST':
            if desktop.submitted_multiple_image_failure(request_path, request):
                return {'request_path':str(request_path),'identity':request['identity'],'execution_id':request['execution_id'],
                    'prompt_id':prompts[0]['id'],'ordinal':prompts[0]['ordinal'],'completed':False,'lookup_only':True,
                    'multiple_images_recovery':True,'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
            if not desktop.completed_multiple_image_recovery(request_path, request):
                return None
        # A previously claimed recovery that failed before its history gate is
        # diagnostic-only. It must never be mistaken for permission to retry.
        intent = task.get('context', {}).get('production', {}).get('system_background_recovery', {})
        response_path = request_path.parent/'rpa_response.json'
        if response_path.is_file() and not response_path.is_symlink():
            response=json.loads(response_path.read_text()); fingerprint=response.get('handler_fingerprint')
            known_errors={'9389dab0e1c5':'UNKNOWN_EXTERNAL_REQUEST: 固定对话历史未确认或已有相同提示词；未再次发送',
                          desktop.HANDLER_FINGERPRINT:'UNKNOWN_EXTERNAL_REQUEST: 固定对话历史完整性未确认；未输入或发送'}
            if (intent.get('status')=='PENDING' and intent.get('run_id')==run['id']
                    and intent.get('identity')==request['identity'] and intent.get('execution_id')==request['execution_id']
                    and intent.get('prompt_id')==prompts[0]['id'] and response.get('identity')==request['identity']
                    and response.get('execution_id')==request['execution_id'] and response.get('status')=='failed'
                    and fingerprint in known_errors and response.get('recovery')=='before_submit'
                    and response.get('budget_reservation_reused') is True and response.get('error')==known_errors[fingerprint]):
                source_sha=intent.get('source_response_sha256',''); archive=request_path.parent/('rpa_response_presubmit_'+source_sha[:16]+'.json')
                permit=json.loads((request_path.parent/'one_click_download_repair.json').read_text())
                original=json.loads(archive.read_text())
                queue=desktop.rpa_storage_root()/'rpa_queue';files=[queue/(request['execution_id']+suffix) for suffix in ('.json','.claim.json','.presubmit-recovery.claim.json')]
                claims=[json.loads(item.read_text()) for item in files]
                if (sidecar.get('status')=='failed' and sidecar.get('identity')==request['identity']
                        and sidecar.get('execution_id')==request['execution_id'] and sidecar.get('execution_mode')=='manual_workflow'
                        and Path(sidecar.get('request_path','')).resolve()==request_path
                        and sidecar.get('error')==original.get('error')
                        and set(original)=={'identity','execution_id','status','handler_fingerprint','error'}
                        and len(source_sha)==64 and archive.is_file() and not archive.is_symlink() and file_hash(archive)==source_sha
                        and original.get('identity')==request['identity'] and original.get('execution_id')==request['execution_id']
                        and original.get('handler_fingerprint')==desktop.SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER
                        and original.get('status')=='failed' and str(original.get('error','')).replace('\r\n','\n').startswith(desktop.SYSTEM_PAGE_DEBUGGER_ERROR)
                        and permit.get('identity')==request['identity'] and permit.get('execution_id')==request['execution_id']
                        and permit.get('handler_fingerprint')==fingerprint and permit.get('action')=='resume_before_submit'
                        and permit.get('source_response_sha256')==source_sha and permit.get('paid_requests')==0
                        and all(not item.is_symlink() and val.get('identity')==request['identity'] and val.get('execution_id')==request['execution_id']
                                and Path(val.get('request_path','')).resolve()==request_path for item,val in zip(files,claims))
                        and claims[-1].get('handler_fingerprint')==fingerprint and claims[-1].get('action')=='resume_before_submit'
                        and claims[-1].get('paid_requests')==0 and claims[-1].get('budget_reservation_reused') is True
                        and not any((request_path.parent/name).exists() for name in ('rpa_ui_state.json','rpa_presubmit_checkpoint.json','rpa_submit_receipt.json','rpa_generated_image.json','background.png','chatgpt_background.png'))
                        and not any(request_path.parent.glob('chatgpt_background.*'))):
                    return {'request_path':str(request_path),'identity':request['identity'],'execution_id':request['execution_id'],
                            'prompt_id':prompts[0]['id'],'history_hold':True,'completed':False,
                            'source_response_sha256':source_sha,'current_response_sha256':file_hash(response_path)}
        system_presubmit = desktop.system_page_presubmit_recovery(request_path,request)
        if system_presubmit:
            # The request must already have exactly one matching paid reservation;
            # recovery must never create a second one or use a different task/job.
            key = task['id'] + ':' + identity + ':' + job['id']
            matches = []
            for ledger_path in (storage/'external_budget').glob('*.json'):
                if ledger_path.name == 'active.json': continue
                ledger = json.loads(ledger_path.read_text())
                for row in ledger.get('requests', []):
                    if row.get('family') == 'background' and row.get('request_key') == key:
                        matches.append((ledger_path, ledger, row))
            if len(matches) != 1 or matches[0][2].get('status') != 'RESERVED' or not matches[0][1].get('authorization_id'):
                return None
            return {'request_path':str(request_path),'identity':request['identity'],'execution_id':request['execution_id'],
                'prompt_id':prompts[0]['id'],'ordinal':prompts[0]['ordinal'],'completed':False,'system_presubmit':True,
                'handler_fingerprint':desktop.HANDLER_FINGERPRINT,'source_handler_fingerprint':desktop.SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER,
                'source_response_sha256':file_hash(request_path.parent/'rpa_response.json'),
                'reservation_key':key,'reservation_authorization_id':matches[0][1]['authorization_id'],
                'reservation_ledger_sha256':file_hash(matches[0][0])}
        send_ready = desktop.send_recovery(request_path,request)
        if send_ready:
            if desktop._approved_history_retry_module().window_retry_proof(storage,request_path,request):
                prior=json.loads((request_path.parent/'one_click_download_repair.json').read_text())
                keep={k:prior[k] for k in ['source_handler_fingerprint','source_response_sha256','reservation_key','reservation_authorization_id','reservation_ledger_sha256']}
                return {**keep,'request_path':str(request_path),'identity':request['identity'],'execution_id':request['execution_id'],
                    'prompt_id':prompts[0]['id'],'ordinal':prompts[0]['ordinal'],'completed':False,'send_ready':True,
                    'system_send_recovery':True,'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
            return {'request_path':str(request_path),'identity':request['identity'],'execution_id':request['execution_id'],
                'prompt_id':prompts[0]['id'],'ordinal':prompts[0]['ordinal'],'completed':False,'send_ready':True,
                'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
        if desktop.submitted_window_image_failure(request_path,request):
            return {'request_path':str(request_path),'identity':request['identity'],'execution_id':request['execution_id'],
                'prompt_id':prompts[0]['id'],'ordinal':prompts[0]['ordinal'],'completed':False,'lookup_only':True,
                'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
        generated = json.loads((request_path.parent/'rpa_generated_image.json').read_text())
        if (generated.get('identity')!=request['identity'] or generated.get('execution_id')!=request['execution_id']
                or generated.get('conversation_url','').rstrip('/')!=request['chatgpt_url'].rstrip('/')
                or generated.get('prompt_matches') is not True or generated.get('prompt_count')!=1
                or generated.get('count')!=1 or not generated.get('turn_key') or not generated.get('src')):
            return None
        response_path = request_path.parent/'rpa_response.json'
        response = json.loads(response_path.read_text())
        completed = (response.get('status')=='completed' and response.get('identity')==request['identity']
                     and response.get('execution_id')==request['execution_id'])
        if completed:
            image = Path(response['image']).resolve()
            if (image.parent != request_path.parent or image.is_symlink() or not image.is_file()
                    or file_hash(image)!=response.get('image_sha256')):
                return None
        elif not desktop.download_recovery(request_path,request):
            return None
        result = {'request_path':str(request_path),'identity':request['identity'],'execution_id':request['execution_id'],
                  'prompt_id':prompts[0]['id'],'ordinal':prompts[0]['ordinal'],'completed':completed,
                  'handler_fingerprint':desktop.HANDLER_FINGERPRINT}
        if completed:
            result.update(image_sha256=response['image_sha256'], response_sha256=file_hash(response_path))
            archives=list(request_path.parent.glob('rpa_response_presubmit_*.json'))
            if response.get('recovery') == 'before_submit' and response.get('budget_reservation_reused') is True and len(archives)==1:
                archive=archives[0]
                if archive.is_symlink(): return None
                raw=archive.read_bytes(); original=json.loads(raw);source_sha=hashlib.sha256(raw).hexdigest()
                system_origin = (archive.name=='rpa_response_presubmit_'+source_sha[:16]+'.json'
                        and set(original)=={'identity','execution_id','status','handler_fingerprint','error'}
                        and original.get('identity')==request['identity'] and original.get('execution_id')==request['execution_id']
                        and original.get('status')=='failed' and original.get('handler_fingerprint')==desktop.SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER
                        and str(original.get('error','')).replace('\r\n','\n').startswith(desktop.SYSTEM_PAGE_DEBUGGER_ERROR))
                permit_path=request_path.parent/'one_click_download_repair.json'
                permit_value=json.loads(permit_path.read_text()) if permit_path.is_file() else {}
                if (permit_value.get('action') == 'resume_before_submit' or permit_value.get('system_send_recovery')) and not system_origin:
                    return None
                if system_origin:
                    permit=permit_value
                    checkpoint=json.loads((request_path.parent/'rpa_presubmit_checkpoint.json').read_text())
                    submission=json.loads((request_path.parent/'rpa_submit_receipt.json').read_text())
                    if ((permit.get('action')=='resume_before_submit' or permit.get('action')=='resume_send_only' and permit.get('system_send_recovery') and permit.get('approved_history_retry_id') and desktop._approved_history_retry_module().permit_id(storage,request_path,request)==permit.get('approved_history_retry_id')) and permit.get('paid_requests')==0
                            and permit.get('identity')==request['identity'] and permit.get('execution_id')==request['execution_id']
                            and permit.get('source_response_sha256')==source_sha
                            and permit.get('source_handler_fingerprint')==desktop.SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER
                            and permit.get('handler_fingerprint')==response.get('handler_fingerprint')
                            and checkpoint.get('identity')==request['identity'] and checkpoint.get('execution_id')==request['execution_id']
                            and checkpoint.get('status')=='verified_not_submitted' and checkpoint.get('instruction_count')==0
                            and submission.get('identity')==request['identity'] and submission.get('execution_id')==request['execution_id']
                            and submission.get('status')=='acknowledged'):
                        result['system_recovery_completed']=True
                    else:
                        return None
        return result
    except (OSError, ValueError, KeyError, TypeError):
        return None


def permit_bound_download(proof):
    """Only the repair dispatcher writes this intent; the consumer claims once."""
    from app.integrations.rpa_probe import write_json
    path = Path(proof['request_path']).parent/'one_click_download_repair.json'
    record = {**proof,'action':'resume_before_submit' if proof.get('system_presubmit') else 'resume_send_only' if proof.get('send_ready') else 'resume_download_only','paid_requests':0}
    if proof.get('late_bound_image_recovery'):
        # Durable narrow intent prevents a stripped flag from downgrading this
        # exact ACK-bound recovery to an older generic download permission.
        marker=path.parent/'late_bound_download_intent.json'
        value={k:proof[k] for k in desktop.LATE_DOWNLOAD_PROOF_KEYS}
        value.update(action='resume_download_only',paid_requests=0)
        if marker.exists():
            if marker.is_symlink() or json.loads(marker.read_text())!=value:
                raise ValueError('LATE_DOWNLOAD_INTENT_CHANGED')
        else:
            with marker.open('x',encoding='utf-8') as output:
                json.dump(value,output,ensure_ascii=False,sort_keys=True)
    if proof.get('multiple_images_recovery'):
        record['selection_policy'] = 'first_ordered_candidate'
    if proof.get('system_presubmit') or proof.get('system_send_recovery'):
        from app.integrations.approved_history_retry import permit_id
        request_path, request = desktop.read_request(proof['request_path'])
        approved = permit_id(desktop.rpa_storage_root().parent, request_path, request)
        if approved:
            record['approved_history_retry_id'] = approved
    if path.is_file() and json.loads(path.read_text()) == record:
        return
    write_json(path, record)
