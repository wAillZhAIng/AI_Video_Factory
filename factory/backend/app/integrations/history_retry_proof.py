"""Narrow read-only proof of the two known pre-input failures.

This does not authorize a request, consume a claim, mutate files, or prove
conversation history is complete.  Callers must independently validate the
queue, user authorization, budget and live page before any submission.
"""
import hashlib
import json
from pathlib import Path

_FIRST_HANDLER = '02c3dc239e21'
_SECOND_HANDLER = '9389dab0e1c5'
_SECOND_ERROR = 'UNKNOWN_EXTERNAL_REQUEST: 固定对话历史未确认或已有相同提示词；未再次发送'
_FIRST_ERROR = 'Message:不能对系统页面启动Debugger,请确认目标网页是否正确\nCode:1'


def validate_history_retry_chain(request_path, queue_dir, expected):
    try:
        path = Path(request_path)
        if path.is_symlink() or path.name != 'background_image_request.json' or not path.is_file():
            return None
        root = path.parent
        files = {n: root/n for n in ('rpa_response.json','background_image.json','one_click_download_repair.json')}
        if any(p.is_symlink() or not p.is_file() for p in files.values()):
            return None
        request = json.loads(path.read_text())
        response = json.loads(files['rpa_response.json'].read_text())
        sidecar = json.loads(files['background_image.json'].read_text())
        permit = json.loads(files['one_click_download_repair.json'].read_text())
        identity = request['identity']; execution = request['execution_id']
        if any(request.get(k) != expected.get(k) for k in ('identity','execution_id')):
            return None
        if request.get('action') != 'generate' or Path(request.get('response_path','')).resolve() != files['rpa_response.json'].resolve():
            return None
        if any(response.get(k) != request.get(k) or sidecar.get(k) != request.get(k) or permit.get(k) != request.get(k) for k in ('identity','execution_id')):
            return None
        if (response.get('status') != 'failed' or response.get('handler_fingerprint') != _SECOND_HANDLER
                or response.get('recovery') != 'before_submit' or response.get('budget_reservation_reused') is not True
                or response.get('error') != _SECOND_ERROR or response.get('conversation_url','').rstrip('/') != request.get('chatgpt_url','').rstrip('/')):
            return None
        original_hash = permit.get('source_response_sha256','')
        if len(original_hash)!=64:
            return None
        archive=root/('rpa_response_presubmit_'+original_hash[:16]+'.json')
        if archive.is_symlink() or not archive.is_file() or hashlib.sha256(archive.read_bytes()).hexdigest()!=original_hash:
            return None
        original=json.loads(archive.read_text())
        if (set(original)!={'identity','execution_id','status','handler_fingerprint','error'}
                or any(original.get(k)!=request.get(k) for k in ('identity','execution_id'))
                or original.get('status')!='failed' or original.get('handler_fingerprint')!=_FIRST_HANDLER
                or not str(original.get('error','')).replace('\r\n','\n').startswith(_FIRST_ERROR)):
            return None
        if (sidecar.get('status')!='failed' or sidecar.get('error')!=original.get('error')
                or sidecar.get('instruction')!=request.get('instruction') or sidecar.get('execution_mode')!='manual_workflow'
                or Path(sidecar.get('request_path','')).resolve()!=path.resolve()
                or permit.get('action')!='resume_before_submit' or permit.get('paid_requests')!=0
                or permit.get('handler_fingerprint')!=_SECOND_HANDLER):
            return None
        for name in ('rpa_ui_state.json','rpa_presubmit_checkpoint.json','rpa_submit_receipt.json','rpa_generated_image.json','background.png','chatgpt_background.png'):
            if (root/name).exists():
                return None
        if any(root.glob('chatgpt_background.*')):
            return None
        queue=Path(queue_dir)
        for suffix in ('.json','.claim.json','.presubmit-recovery.claim.json'):
            claim_path=queue/(execution+suffix)
            if claim_path.is_symlink() or not claim_path.is_file():
                return None
            claim=json.loads(claim_path.read_text())
            if any(claim.get(k)!=request.get(k) for k in ('identity','execution_id')) or Path(claim.get('request_path','')).resolve()!=path.resolve():
                return None
            if suffix=='.presubmit-recovery.claim.json' and (claim.get('handler_fingerprint')!=_SECOND_HANDLER or claim.get('action')!='resume_before_submit' or claim.get('budget_reservation_reused') is not True):
                return None
        return {'identity':identity,'execution_id':execution,'original_response_sha256':original_hash,'current_response_sha256':hashlib.sha256(files['rpa_response.json'].read_bytes()).hexdigest(),'status':'PROVEN_BEFORE_INPUT','history_complete':False}
    except (OSError, ValueError, KeyError, TypeError):
        return None
