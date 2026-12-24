"""Factory desktop entry point; the verified legacy consumer stays read-only."""

import hashlib
import base64
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
import time

FACTORY_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_ROOT = FACTORY_ROOT.parent / ".runtime"
LEGACY_CONSUMER = FACTORY_ROOT.parent / "background_engine/shadowbot_chatgpt.py"
LEGACY_SHA256 = "65136b117031afe119e249ad3ee3d2101f2693474ec7a98675f95cfc46747187"
DOWNLOAD_NOT_READY = "chatgpt_control_not_unique:download:0"
IMAGE_TIMEOUT = "chatgpt_image_timeout"
DOWNLOAD_TIMEOUT = "chatgpt_download_timeout"
FILE_DIALOG_ERROR = "Message:can't get FileDialog\nCode:100"
IDENTITY_UNCONFIRMED = "FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED"
GALLERY_LOAD_PENDING = "FACTORY_RPA_GALLERY_LOAD_PENDING"
MULTIPLE_IMAGES_ERROR = "chatgpt_multiple_generated_images"
HANDLER_FINGERPRINT = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
PRE_SUBMIT_LOAD_ERROR = "Message:网页加载失败，请取消勾选等待页面加载完成\nCode:1,StackTrace:"
SYSTEM_PAGE_DEBUGGER_ERROR = "Message:不能对系统页面启动Debugger,请确认目标网页是否正确\nCode:1,StackTrace:"
# Only this exact historical handler is proven to set conversation_url before any submission.
SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER = "02c3dc239e21"

# Exact attributes observed on the user's loaded fixed-conversation composer.
def _confirmed_composer(editor):
    return (editor.get('tag') == 'DIV' and editor.get('id') == ''
            and editor.get('role') == 'textbox' and editor.get('editable') == 'true'
            and editor.get('label') == '询问 ChatGPT')


_AUTOCOMPLETE_GHOST_RE = re.compile(r"(?:按\s*Tab\s*键接受|press\s*tab\s*to\s*accept)\s*$", re.IGNORECASE)


def _real_draft_text(text):
    cleaned = str(text or "").strip()
    if not cleaned or _AUTOCOMPLETE_GHOST_RE.search(cleaned):
        return ""
    return cleaned


def _strip_ghost_from_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return snapshot
    editors = snapshot.get("editors")
    if isinstance(editors, list):
        for editor in editors:
            if isinstance(editor, dict) and "input_text" in editor:
                raw = str(editor.get("input_text") or "")
                if raw.strip() and not _real_draft_text(raw):
                    editor["input_text"] = ""
    return snapshot

PROBE_VISIBLE_ALERTS = """function () {
    const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
    const alerts=[...document.querySelectorAll('[role=alert]')].filter(visible)
        .slice(0,20).map(e => (e.innerText || '').slice(0,400));
    const usage=[...document.querySelectorAll('[role="progressbar"][aria-label="已使用量"], progress[aria-label="已使用量"]')].filter(visible);
    if(usage.some(e=>e.tagName==='PROGRESS' ? e.max>0 && e.value>=e.max :
        e.hasAttribute('aria-valuenow') && Number(e.getAttribute('aria-valuenow'))>=Number(e.getAttribute('aria-valuemax')||100)))
        alerts.push('factory_model_usage_exhausted');
    return JSON.stringify(alerts);
}"""


def _visible_alerts(page):
    alerts = json.loads(page.execute_javascript(PROBE_VISIBLE_ALERTS))
    if not isinstance(alerts, list) or any(not isinstance(item, str) for item in alerts):
        raise RuntimeError('CHATGPT_ALERT_EVIDENCE_INVALID: 页面安全状态未确认；未发送')
    return alerts


def _business_page_guard(page, legacy, snapshot):
    legacy.check_blocker(snapshot)
    alerts = ' '.join(_visible_alerts(page)).casefold()
    if 'factory_model_usage_exhausted' in alerts:
        raise RuntimeError('chatgpt_usage_exhausted: 当前模型额度已耗尽，保留任务进度；未发送')
    if any(word in alerts for word in ('verify you are human', '验证您是人类', 'captcha', '安全验证')):
        raise RuntimeError('chatgpt_verification_required: 页面安全验证未完成；未发送')
    if any(word in alerts for word in ("you've reached", '达到图片生成', '达到图像生成', '达到使用上限', 'try again later')):
        raise RuntimeError('chatgpt_image_limit_reached: 页面显示使用限制；未发送')
    labels = {str(b.get('text', '')).strip().casefold() for b in snapshot.get('buttons', [])}
    if (labels & {'登录', '登入', 'log in', 'sign in', '免费注册', 'sign up', 'sign up for free'}
            or any(word in alerts for word in ('log in', 'sign in', '登录', '登入', 'sign up', '免费注册'))):
        raise RuntimeError('chatgpt_login_required: 页面登录未确认；未发送')
    if any(word in alerts for word in ('something went wrong', 'failed to load', '加载失败', '网络错误')):
        raise RuntimeError('chatgpt_page_error: 页面加载错误；未发送')


def _configured_probe_conversation(target_url):
    """Only reopen the user's configured fixed conversation for an unpaid probe."""
    config_path = LEGACY_CONSUMER.parent / 'config.yaml'
    try:
        values = []
        for line in config_path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            key, sep, value = line.partition(':')
            if sep and key.strip() == 'rpa_chatgpt_url':
                values.append(value.split(' #', 1)[0].strip().strip('"\'').rstrip('/'))
        return (len(values) == 1 and values[0] == target_url.rstrip('/')
                and (bool(re.fullmatch(r'https://chatgpt\.com/c/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', values[0]))
                     or bool(re.fullmatch(r'https://gemini\.google\.com(?:/u/\d+)?/app/[A-Za-z0-9_-]{8,64}', values[0]))))
    except (OSError, UnicodeError):
        return False

CHECK_UNSUBMITTED = """function(element, argument) {
    const request=JSON.parse(argument), normalize=s=>s.replace(/\\s+/g,' ').trim();
    const turns=[...document.querySelectorAll('[data-turn-key]')];
    const matches=turns.filter(e=>normalize(e.textContent||'').includes(normalize(request.instruction)));
    return JSON.stringify({url:location.href,turn_count:turns.length,
        turn_keys:turns.map(e=>e.getAttribute('data-turn-key')),
        instruction_count:matches.length,prompt_turn_key:matches.length===1 ? matches[0].getAttribute('data-turn-key') : null});
}"""

def _observe_history_without_submission(page, legacy, request, initial, *, wait_seconds=4):
    """Bounded read-only observation; absence in a partial DOM is not proof."""
    samples=[]; current=initial; deadline=time.monotonic()+wait_seconds
    while True:
        url_ok=(str(current.get('url','')).rstrip('/')==request['chatgpt_url'].rstrip('/'))
        keys=current.get('turn_keys')
        samples.append({'url_matches':url_ok,'turn_count':current.get('turn_count'),
            'instruction_count':current.get('instruction_count'),
            'turn_keys_sha256':hashlib.sha256(json.dumps(keys,ensure_ascii=False).encode()).hexdigest() if isinstance(keys,list) else None})
        if not url_ok or time.monotonic()>=deadline or len(samples)>=5:break
        time.sleep(min(1,max(0,deadline-time.monotonic())))
        legacy.check_conversation(page,request)
        snap=json.loads(page.execute_javascript(legacy.SNAPSHOT));_business_page_guard(page,legacy,snap)
        current=json.loads(page.execute_javascript(CHECK_UNSUBMITTED,argument=json.dumps(request,ensure_ascii=False)))
    return {'samples':samples,'history_complete':'UNVERIFIED','paid_requests':0}


DIAGNOSE_IMAGE = """function(element, argument) {
    const request=JSON.parse(argument), normalize=s=>s.replace(/\\s+/g,' ').trim();
    const wanted=normalize(request.instruction), visible=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
    const describe=e=>({tag:e.tagName,testid:e.getAttribute('data-testid'),
        turn_key:e.getAttribute('data-turn-key'),role:e.getAttribute('data-message-author-role'),visible:visible(e)});
    const turns=[...document.querySelectorAll('[data-turn-key]')];
    const images=[...document.querySelectorAll('img')].filter(visible);
    return JSON.stringify({galleries:[...document.querySelectorAll('[data-testid="generated-image-gallery"]')].slice(-2).map(g=>({nodes:[g,...g.querySelectorAll('*')].slice(0,60).map(e=>({tag:e.tagName,role:e.getAttribute('role'),testid:e.getAttribute('data-testid'),class_name:String(e.className).slice(0,180),has_background:getComputedStyle(e).backgroundImage!=='none',width:e.width||null,height:e.height||null,child_count:e.childElementCount,shadow:!!e.shadowRoot,rect_width:e.getBoundingClientRect().width,rect_height:e.getBoundingClientRect().height}))})),main_count:document.querySelectorAll('main').length,
        main_turn_count:document.querySelectorAll('main [data-turn-key]').length,
        turn_count:turns.length,instruction_length:wanted.length,
        conversation_turn_count:document.querySelectorAll('[data-testid^="conversation-turn-"]').length,
        message_role_count:document.querySelectorAll('[data-message-author-role]').length,
        generated_preview_count:document.querySelectorAll('[data-testid="generated-image-preview"]').length,
        turns:turns.slice(-6).map(e=>({...describe(e),text_length:normalize(e.textContent||'').length,
            prompt_matches:normalize(e.textContent||'').includes(wanted),
            roles:[...e.querySelectorAll('[data-message-author-role]')].map(n=>n.getAttribute('data-message-author-role')),
            testids:[...e.querySelectorAll('[data-testid]')].map(n=>n.getAttribute('data-testid')).slice(-24)})),
        messages:[...document.querySelectorAll('[data-message-author-role]')].slice(-6).map(e=>({...describe(e),
            text_length:normalize(e.textContent||'').length,prompt_matches:normalize(e.textContent||'').includes(wanted)})),
        images:images.slice(-12).map(e=>({...describe(e),alt_length:(e.alt||'').length,
            width:e.naturalWidth,height:e.naturalHeight,source_scheme:(e.currentSrc||'').split(':')[0],
            ancestors:[e.parentElement,e.parentElement?.parentElement,e.parentElement?.parentElement?.parentElement]
                .filter(Boolean).map(describe)}))});
}"""

BIND_IMAGE = """function(element, argument) {
    const request=JSON.parse(argument), normalize=s=>s.replace(/\\s+/g,' ').trim();
    const turns=[...document.querySelectorAll('[data-turn-key]')];
    const wanted=normalize(request.instruction);
    const matches=wanted ? turns.filter(e=>normalize(e.textContent||'').includes(wanted)) : [];
    let promptTurn=matches.length===1 ? matches[0] : null;
    let reboundFrom=null;
    if(request.expected_prompt_turn_key && promptTurn?.getAttribute('data-turn-key')!==request.expected_prompt_turn_key) {
        const key=promptTurn?.getAttribute('data-turn-key'), text=normalize(promptTurn?.textContent||'');
        const canRebind=request.ack_frame_reconnect===true && Array.isArray(request.baseline_turn_keys)
            && key && !request.baseline_turn_keys.includes(key)
            && (!request.reconnect_turn_key || key===request.reconnect_turn_key)
            && turns.filter(e=>e.getAttribute('data-turn-key')===key).length===1
            && !turns.some(e=>e.getAttribute('data-turn-key')===request.expected_prompt_turn_key)
            && text.split(wanted).length===2
            && promptTurn.querySelectorAll('[data-testid="generated-image-gallery"]').length===1;
        if(canRebind) reboundFrom=request.expected_prompt_turn_key;
        else promptTurn=null;
    }
    const gallerySelector='[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]';
    const galleries=turn=>turn ? [...turn.querySelectorAll(gallerySelector)] : [];
    const previews=turn=>turn ? [...turn.querySelectorAll('[data-testid="generated-image-preview"] img, [data-testid="generated-image-gallery"] img')] : [];
    let imageTurn=promptTurn;
    if(promptTurn && !galleries(promptTurn).length && !previews(promptTurn).length) {
        const next=turns[turns.indexOf(promptTurn)+1];
        const nextIsUser=next && (next.getAttribute('data-message-author-role')==='user'
            || next.querySelectorAll('[data-message-author-role="user"]').length);
        const nextIsAssistant=next && (next.getAttribute('data-message-author-role')==='assistant'
            || next.querySelectorAll('[data-message-author-role="assistant"]').length
            || /^已生成图像\\s*\\d*$/.test(normalize(next.textContent||'')));
        imageTurn=next && !nextIsUser && nextIsAssistant && (galleries(next).length || previews(next).length) ? next : null;
    }
    const roots=galleries(imageTurn);
    const imageNodes=previews(imageTurn);
    const images=imageNodes.filter(e=>e.naturalWidth>=512 && e.naturalHeight>=512 && e.currentSrc);
    // Fresh SPA pages defer real images until their bound gallery enters the viewport.
    // Scroll only the unique gallery belonging to the exact original prompt.
    if(promptTurn && imageTurn && roots.length===1 && images.length===0)
        roots[0].scrollIntoView({block:'center',behavior:'instant'});
    const promptMatches=!!promptTurn && !!imageTurn;
    document.querySelectorAll('[data-factory-background-image]').forEach(e=>e.removeAttribute('data-factory-background-image'));
    const selectFirst=request.select_first_image===true;
    const selected=images.length===1 ? images[0] : selectFirst && images.length>1 ? images[0] : null;
    if(promptMatches && selected) {
        selected.setAttribute('data-factory-background-image','background');
    }
    const viewerOpen=[...document.querySelectorAll('[role="dialog"]')]
        .some(e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length));
    return JSON.stringify({prompt_matches:promptMatches,prompt_count:matches.length,count:selected ? 1 : images.length,
        candidate_count:images.length,selection_policy:selectFirst && images.length>1 ? 'first_ordered_candidate' : null,
        gallery_count:roots.length,image_node_count:imageNodes.length,
        load_state:promptMatches && roots.length===1 && imageNodes.length===0 ? 'GALLERY_PLACEHOLDER' :
            promptMatches && roots.length===1 && imageNodes.length===1 && images.length===0 ? 'IMAGE_LOADING' :
            promptMatches && selected ? 'READY' : 'UNCONFIRMED',
        viewer_open:viewerOpen,
        prompt_turn_key:promptMatches ? promptTurn.getAttribute('data-turn-key') : null,
        turn_key:imageTurn?.getAttribute('data-turn-key')||null,
        src:selected ? selected.currentSrc : null, rebound_from_prompt_turn_key:reboundFrom});
}"""

VERIFY_VIEWER = """function(element, argument) {
    const expected=JSON.parse(argument), visible=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
    const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
    const images=dialogs.flatMap(e=>[...e.querySelectorAll('img')]).filter(e=>visible(e)
        && !e.closest('button') && e.naturalWidth>=512 && e.naturalHeight>=512 && e.currentSrc);
    return JSON.stringify({viewer_open:dialogs.length>0,count:images.length,
        matches:images.length===1 && images[0].currentSrc===expected.src,
        images:images.map(e=>({src:e.currentSrc,alt:e.alt,
            width:e.naturalWidth,height:e.naturalHeight,
            rendered_width:e.getBoundingClientRect().width,rendered_height:e.getBoundingClientRect().height,
            testid:e.getAttribute('data-testid'),in_button:!!e.closest('button'),
            ancestors:[e.parentElement,e.parentElement?.parentElement,e.parentElement?.parentElement?.parentElement]
                .filter(Boolean).map(n=>({tag:n.tagName,testid:n.getAttribute('data-testid'),role:n.getAttribute('role')}))}))});
}"""


EXPORT_VIEWER_PNG = """function(element, argument) {
    const expected=JSON.parse(argument), visible=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
    const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
    const images=dialogs.flatMap(e=>[...e.querySelectorAll('img')]).filter(e=>visible(e)
        && !e.closest('button') && e.naturalWidth>=512 && e.naturalHeight>=512 && e.currentSrc);
    if(images.length!==1 || images[0].currentSrc!==expected.src || !images[0].complete)
        return JSON.stringify({status:'UNCONFIRMED',count:images.length});
    const image=images[0], canvas=document.createElement('canvas');
    canvas.width=image.naturalWidth; canvas.height=image.naturalHeight;
    canvas.getContext('2d').drawImage(image,0,0);
    return JSON.stringify({status:'READY',src:image.currentSrc,width:canvas.width,height:canvas.height,
        data:canvas.toDataURL('image/png')});
}"""


# Export only the uniquely bound original turn, never a screen capture or gallery thumbnail.
EXPORT_BOUND_PNG = """function(element, argument) {
    const expected=JSON.parse(argument);
    const bound=JSON.parse((BIND_FUNCTION)(null,JSON.stringify(expected.request)));
    if(!bound.prompt_matches || bound.prompt_count!==1 || bound.count!==1
        || bound.src!==expected.src || bound.turn_key!==expected.turn_key
        || bound.prompt_turn_key!==expected.prompt_turn_key)
        return JSON.stringify({status:'UNCONFIRMED'});
    const images=[...document.querySelectorAll('[data-factory-background-image="background"]')];
    if(images.length!==1 || !images[0].complete || images[0].currentSrc!==expected.src)
        return JSON.stringify({status:'UNCONFIRMED'});
    const image=images[0],canvas=document.createElement('canvas');
    canvas.width=image.naturalWidth;canvas.height=image.naturalHeight;
    canvas.getContext('2d').drawImage(image,0,0);
    return JSON.stringify({status:'READY',src:image.currentSrc,width:canvas.width,height:canvas.height,
        data:canvas.toDataURL('image/png')});
}""".replace('BIND_FUNCTION', BIND_IMAGE)


APPROVED_RETRY_ACTION = 'approved_background_retry'
APPROVED_RETRY_POLICY = 'approved-background-retry-new-turn-v1'
EXPLICIT_RETRY_DATABASE_TIMEOUT_SECONDS = 180.0
PREFLIGHT_RESUME_ACTION = 'resume_approved_background_retry_preflight'
PREFLIGHT_RESUME_POLICY = 'bg10-same-claim-sqlite-preflight-resume-v1'
GUARD_RESUME_ACTION = 'resume_approved_background_retry_guard'
GUARD_RESUME_POLICY = 'bg10-same-claim-canonical-lock-guard-resume-v1'
APPROVED_RETRY_ORIGINAL_TURN = '5f6d6fda-732c-4bc2-8283-7270e308a217'

RETRY_HISTORY = """function(element, argument) {
 const r=JSON.parse(argument),norm=s=>String(s||'').replace(/\\s+/g,' ').trim(),wanted=norm(r.instruction);
 const all=[...document.querySelectorAll('[data-turn-key]')],key=n=>n.getAttribute('data-turn-key');
 const turns=all.filter(n=>{for(let p=n.parentElement;p;p=p.parentElement)if(key(p)===key(n))return false;return true;});
 const keys=turns.map(key),matches=[];
 for(const turn of turns){const exact=[turn,...turn.querySelectorAll('*')].filter(n=>norm(n.textContent)===wanted && ![...(n.children||[])].some(c=>norm(c.textContent)===wanted));
  if(exact.length)matches.push({turn_key:key(turn),prompt_exact_count:exact.length,instruction_normalized:exact.length===1?norm(exact[0].textContent):null});}
 return JSON.stringify({url:location.href,turn_keys:keys,duplicate_turn_keys:keys.length!==new Set(keys).size,matches});
}"""

RETRY_BIND_IMAGE = """function(element, argument) {
 const r=JSON.parse(argument),norm=s=>String(s||'').replace(/\\s+/g,' ').trim(),wanted=norm(r.instruction);
 const all=[...document.querySelectorAll('[data-turn-key]')],key=n=>n.getAttribute('data-turn-key');
 const turns=all.filter(n=>key(n)===r.expected_prompt_turn_key).filter(n=>{for(let p=n.parentElement;p;p=p.parentElement)if(key(p)===key(n))return false;return true;});
 const turn=turns.length===1?turns[0]:null;
 if(!turn)return JSON.stringify({status:turns.length?'UNCONFIRMED':'WAITING',url:location.href,turn_key:r.expected_prompt_turn_key,container_count:turns.length});
 const exact=[turn,...turn.querySelectorAll('*')].filter(n=>norm(n.textContent)===wanted && ![...(n.children||[])].some(c=>norm(c.textContent)===wanted));
 const roots=[...turn.querySelectorAll('[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]')];
 const images=[...new Set(roots.flatMap(n=>[...n.querySelectorAll('img')]))];
 const image=images.length===1?images[0]:null;
 const ready=exact.length===1 && !!image?.complete && image.naturalWidth>=512 && image.naturalHeight>=512 && !!(image.currentSrc||image.src);
 return JSON.stringify({status:ready?'READY':images.length>1||exact.length>1?'UNCONFIRMED':'WAITING',url:location.href,
  turn_key:r.expected_prompt_turn_key,new_ack_turn_key:r.expected_prompt_turn_key,container_count:1,prompt_exact_count:exact.length,
  instruction_normalized:exact.length===1?norm(exact[0].textContent):null,source_scope:'SAME_EXPLICIT_NEW_TURN_PAIR',author_role:'UNVERIFIED',
  image_count:images.length,candidate_count:images.length,image_complete:!!image?.complete,src:image?(image.currentSrc||image.src):null,width:image?.naturalWidth||0,height:image?.naturalHeight||0});
}"""

RETRY_EXPORT_IMAGE = """function(element, argument) {
 const e=JSON.parse(argument),before=JSON.parse((BIND)(null,JSON.stringify(e.request)));
 if(before.status!=='READY'||JSON.stringify(before)!==JSON.stringify(e.evidence))return JSON.stringify({status:'UNCONFIRMED'});
 const nodes=[...document.querySelectorAll('[data-turn-key]')].filter(n=>n.getAttribute('data-turn-key')===e.request.expected_prompt_turn_key);
 const images=[...new Set(nodes.flatMap(n=>[...n.querySelectorAll('[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]')].flatMap(g=>[...g.querySelectorAll('img')])))]
  .filter(n=>(n.currentSrc||n.src)===before.src);
 if(images.length!==1||!images[0].complete)return JSON.stringify({status:'UNCONFIRMED'});
 const canvas=document.createElement('canvas');canvas.width=images[0].naturalWidth;canvas.height=images[0].naturalHeight;
 canvas.getContext('2d').drawImage(images[0],0,0);const data=canvas.toDataURL('image/png');
 const after=JSON.parse((BIND)(null,JSON.stringify(e.request)));
 return JSON.stringify({status:JSON.stringify(before)===JSON.stringify(after)?'READY':'UNCONFIRMED',before,after,data});
}""".replace('BIND',RETRY_BIND_IMAGE)


def _explicit_retry_contract():
    path=Path(__file__).with_name('explicit_background_retry.py')
    if path.is_symlink() or not path.is_file():raise ValueError('EXPLICIT_RETRY_CONTRACT_UNAVAILABLE')
    spec=importlib.util.spec_from_file_location('factory_explicit_background_retry_contract',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def _explicit_retry_namespace(path):
    return (Path(path).absolute().is_relative_to(rpa_storage_root()/'approved_background_retries')
        or Path(path).resolve().is_relative_to(rpa_storage_root()/'approved_background_retries'))


def build_approved_background_retry_request(binding,instruction,directory):
    identity=_explicit_retry_contract().retry_identity(binding)
    if (binding.get('new_identity')!=identity or hashlib.sha256(re.sub(r'\s+',' ',instruction).strip().encode()).hexdigest()!=binding['instruction_sha256']):
        raise ValueError('EXPLICIT_RETRY_BINDING_CHANGED')
    directory=Path(directory).resolve()
    return {'schema':'factory.approved-background-retry-request.v1','action':APPROVED_RETRY_ACTION,
        'identity':identity,'execution_id':binding['new_execution_id'],
        **{k:binding[k] for k in ('once_key','consent_id','task_id','prompt_id','original_execution_id','instruction_sha256')},
        'chatgpt_url':binding['conversation_url'],'conversation_url':binding['conversation_url'],'instruction':instruction,
        'binding':json.loads(json.dumps(binding)),'download_dir':str(directory),'response_path':str(directory/'rpa_response.json'),
        'max_submissions':1,'timeout_s':600}


def _explicit_retry_db_snapshots(storage,*,execution=None,consumed=False):
    database = rpa_database_path()
    if database.is_symlink() or not database.is_file():raise ValueError('EXPLICIT_RETRY_DATABASE_INVALID')
    def parsed(row):
        v=dict(row)
        for k in ('legacy_reference','probe_metadata','issues','task_ids','items','summary','collector_result','command','resource_usage','resource_info','input_assets','output_assets','input_refs','output_refs'):
            if isinstance(v.get(k),str):
                try:v[k]=json.loads(v[k])
                except ValueError:pass
        return v
    with sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=EXPLICIT_RETRY_DATABASE_TIMEOUT_SECONDS) as db:
        db.row_factory=sqlite3.Row;db.execute('BEGIN')
        predicate="json_extract(context,'$.production.explicit_background_retry.status')='CONSUMED'" if consumed else "json_extract(context,'$.production.explicit_background_retry.binding.new_execution_id')=?"
        rows=db.execute("SELECT id,status,current_stage,execution_mode,project_id,source_video_id,country,keyword,collector_result,json_extract(context,'$.production') production,json_extract(context,'$.task_context') tc,json_extract(context,'$.source_watermark_reviews') wr,json_extract(context,'$.production_rules') rules,json_extract(context,'$.person_serial_queues') queues FROM tasks WHERE "+predicate,() if consumed else (execution,)).fetchall()
        queue_owners=[{'id':r['id'],'context':{'person_serial_queues':json.loads(r['queues'])}} for r in db.execute("SELECT id,json_extract(context,'$.person_serial_queues') queues FROM tasks WHERE json_type(context,'$.person_serial_queues')='array'")]
        hold_tasks={r['id']:dict(r) for r in db.execute("SELECT id,status,current_stage,execution_mode FROM tasks WHERE id IN (SELECT task_id FROM processing_runs WHERE lower(status) IN ('queued','running','verifying','unknown_external_request','unknown_external_result') OR error_code LIKE 'UNKNOWN_EXTERNAL%')")}
        for owner in queue_owners:
            hold_tasks.setdefault(owner['id'],{'id':owner['id']})['context']=owner['context']
        for row in rows:
            task={k:row[k] for k in ('id','status','current_stage','execution_mode','project_id','source_video_id','country','keyword')}
            task['collector_result']=json.loads(row['collector_result'] or '{}')
            task['context']={'production':json.loads(row['production'] or '{}'),'task_context':json.loads(row['tc'] or '{}'),
                'source_watermark_reviews':json.loads(row['wr'] or '[]'),'production_rules':json.loads(row['rules'] or '{}'),'person_serial_queues':json.loads(row['queues'] or '[]')}
            record=task['context']['production']['explicit_background_retry'];binding=record['binding']
            state={'tasks':[task]+[v for v in hold_tasks.values() if v['id']!=task['id']]}
            for key,table in (('assets','video_assets'),('reviews','reviews'),('audits','audit_logs'),('prompts','prompts')):
                state[key]=[parsed(v) for v in db.execute('SELECT * FROM '+table+' WHERE task_id=?',(task['id'],))]
            state['runs']=[parsed(v) for v in db.execute("SELECT * FROM processing_runs WHERE task_id=? OR lower(status) IN ('queued','running','verifying','unknown_external_request','unknown_external_result') OR error_code LIKE 'UNKNOWN_EXTERNAL%'",(task['id'],))]
            state['batches']=[parsed(v) for v in db.execute("SELECT * FROM production_batches WHERE id=? OR status IN ('QUEUED','RUNNING') OR EXISTS(SELECT 1 FROM json_each(task_ids) WHERE value=?)",(binding['batch_id'],task['id']))]
            yield state,task,record


def _approved_background_retry_permission(request_path,*,include_resume=False,include_guard=False,require_unsubmitted=False):
    path=Path(request_path)
    if path.is_symlink() or not path.is_file():raise ValueError('EXPLICIT_RETRY_REQUEST_INVALID')
    request=json.loads(path.read_text());storage=rpa_storage_root().parent
    if request.get('action')!=APPROVED_RETRY_ACTION:raise ValueError('EXPLICIT_RETRY_ACTION_INVALID')
    for key,pattern in (('task_id',r'[A-Za-z0-9_-]{1,128}'),('once_key',r'[a-f0-9]{64}'),('execution_id',r'[a-f0-9]{32}')):
        if not re.fullmatch(pattern,str(request.get(key,''))):raise ValueError('EXPLICIT_RETRY_PATH_INVALID')
    expected=storage/'rpa/approved_background_retries'/request['task_id']/request['once_key']/request['execution_id']/'background_image_request.json'
    if path.resolve()!=expected or any(p.is_symlink() for p in (path,*path.parents[:5])):raise ValueError('EXPLICIT_RETRY_PATH_INVALID')
    snapshots=list(_explicit_retry_db_snapshots(storage,execution=request['execution_id']))
    if len(snapshots)!=1:raise ValueError('EXPLICIT_RETRY_PERMISSION_MISSING')
    state,task,record=snapshots[0];binding=record.get('binding') or {};contract=_explicit_retry_contract()
    if (record.get('status')!='PENDING_SUBMISSION' or request.get('binding')!=binding
            or binding.get('task_id')!=task['id'] or binding.get('new_execution_id')!=request['execution_id']
            or binding.get('once_key')!=request['once_key'] or contract.retry_identity(binding)!=request.get('identity')):
        raise ValueError('EXPLICIT_RETRY_PERMISSION_CHANGED')
    if contract.validate_retry_state(state,task,binding,storage_root=storage) is not True:
        raise ValueError('EXPLICIT_RETRY_STATE_CHANGED')
    contract.validate_retry_permission(path,path.parent/'approved_background_retry_permit.json',binding)
    resume=record.get('preflight_resume');proof=None
    resume_permit=path.parent/'preflight_resume_permit.json'
    resume_claim=rpa_storage_root()/'approved_background_retry_claims'/(binding['once_key']+'.preflight-resume.claim.json')
    if resume or resume_permit.exists() or resume_claim.exists() or list(path.parent.glob('rpa_response_preflight_database_locked_*.json')):
        if not isinstance(resume,dict):raise ValueError('PREFLIGHT_RESUME_PERMISSION_MISSING')
        proof=contract.validate_preflight_resume(path.resolve(),binding,expected_resume=resume,require_unsubmitted=require_unsubmitted)
        _read_preflight_resume_claim(path.resolve(),request,proof,required=resume_claim.exists() or (path.parent/'submission_once.json').exists())
    guard=record.get('guard_resume');guard_proof=None
    guard_permit=path.parent/'guard_resume_permit.json'
    guard_claim=rpa_storage_root()/'approved_background_retry_claims'/(binding['once_key']+'.guard-resume.claim.json')
    if guard or guard_permit.exists() or guard_claim.exists() or list(path.parent.glob('rpa_response_guard_unconfirmed_*.json')):
        if not isinstance(guard,dict):raise ValueError('GUARD_RESUME_PERMISSION_MISSING')
        guard_proof=contract.validate_guard_resume(path.resolve(),binding,expected_guard=guard,require_unsubmitted=require_unsubmitted)
        _read_guard_resume_claim(path.resolve(),request,guard_proof,required=guard_claim.exists() or (path.parent/'submission_once.json').exists())
    if include_guard:return path.resolve(),request,binding,guard_proof
    return (path.resolve(),request,binding,proof) if include_resume else (path.resolve(),request,binding)


def _approved_retry_queue_safe(binding):
    # Deliberately separate from permission: runtime replays permission without
    # recursing into this file-queue guard. No SDK or consumer start occurs.
    source=Path(__file__).with_name('shadowbot_runtime_repair.py')
    spec=importlib.util.spec_from_file_location('factory_explicit_retry_runtime',source)
    runtime=importlib.util.module_from_spec(spec);spec.loader.exec_module(runtime)
    reason=runtime.unresolved_business_tickets(rpa_storage_root().parent,allowed_explicit_retry={'binding':binding})
    if reason:raise ValueError(reason)
    return True


def _retry_fsync_directory(path):
    path=Path(path)
    if path.is_symlink() or not path.is_dir():raise ValueError('EXPLICIT_RETRY_DIRECTORY_INVALID')
    flags=os.O_RDONLY|getattr(os,'O_DIRECTORY',0)|getattr(os,'O_NOFOLLOW',0)
    descriptor=os.open(path,flags)
    try:os.fsync(descriptor)
    finally:os.close(descriptor)


def _retry_sync_directory_tree(path):
    # Synchronize every new namespace component through the existing storage
    # root. File fsync alone does not persist its directory entry after power loss.
    path=Path(path)
    if path.is_symlink():raise ValueError('EXPLICIT_RETRY_DIRECTORY_INVALID')
    path=path.resolve();root=rpa_storage_root().resolve();stop=root.parent
    if not path.resolve().is_relative_to(root):raise ValueError('EXPLICIT_RETRY_DIRECTORY_OUTSIDE_STORAGE')
    while True:
        _retry_fsync_directory(path)
        if path==stop:return
        path=path.parent


def _assert_preflight_unsubmitted(directory):
    names=('submission_once.json','rpa_submit_receipt.json','background.png','dom_evidence.json','rpa_generated_image.json','rpa_ui_state.json')
    if any((directory/name).exists() or (directory/name).is_symlink() for name in names):
        raise ValueError('PREFLIGHT_RESUME_SEND_EVIDENCE_EXISTS')
    if any(directory.glob('*.png')) or any(directory.glob('*.jpg')) or any(directory.glob('*.webp')):
        raise ValueError('PREFLIGHT_RESUME_IMAGE_EXISTS')


def _read_preflight_resume_claim(path,request,proof,*,required=True):
    marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.preflight-resume.claim.json')
    if not marker.exists() and not required:return None
    def sha(p):
        if p.is_symlink() or not p.is_file():raise ValueError('PREFLIGHT_RESUME_CLAIM_EVIDENCE_MISSING')
        return hashlib.sha256(p.read_bytes()).hexdigest()
    permit=path.parent/'preflight_resume_permit.json';base=rpa_storage_root()/'rpa_queue'/(request['execution_id']+'.claim.json')
    once=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.claim.json')
    raw=marker.read_bytes() if not marker.is_symlink() else b'';claim=json.loads(raw)
    expected={'schema':'factory.approved-background-retry-preflight-resume-claim.v1','action':PREFLIGHT_RESUME_ACTION,
        'policy':PREFLIGHT_RESUME_POLICY,'key':proof['key'],
        **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},
        'request_path':str(path),'request_sha256':sha(path),'permit_path':str(permit),'permit_sha256':sha(permit),
        'failed_response_path':proof['failed_response_path'],'failed_response_sha256':proof['failed_response_sha256'],
        'original_claim_path':str(base),'original_claim_sha256':sha(base),
        'original_once_claim_path':str(once),'original_once_claim_sha256':sha(once),
        'max_submissions':1,'no_new_reservation':True}
    if any(claim.get(k)!=v for k,v in expected.items()) or sha(base)!=sha(once):raise ValueError('PREFLIGHT_RESUME_CLAIM_CHANGED')
    return {'key':proof['key'],'policy':PREFLIGHT_RESUME_POLICY,'permit_path':str(permit),'permit_sha256':sha(permit),
        'claim_path':str(marker),'claim_sha256':hashlib.sha256(raw).hexdigest(),
        'failed_response_path':proof['failed_response_path'],'failed_response_sha256':proof['failed_response_sha256']}


def _claim_preflight_resume(queue,ticket):
    path,request=read_request(ticket['request_path'])
    marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.preflight-resume.claim.json')
    if marker.exists() or (path.parent/'rpa_response.json').exists():return None
    path,request,binding,proof=_approved_background_retry_permission(path,include_resume=True,require_unsubmitted=True)
    if not proof:raise ValueError('PREFLIGHT_RESUME_PERMISSION_MISSING')
    if any(ticket.get(k)!=request.get(k) for k in ('identity','execution_id','task_id','prompt_id','consent_id','once_key')):raise ValueError('PREFLIGHT_RESUME_TICKET_CHANGED')
    _assert_preflight_unsubmitted(path.parent);_approved_retry_queue_safe(binding)
    permit=path.parent/'preflight_resume_permit.json';base=queue/(request['execution_id']+'.claim.json')
    once=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.claim.json')
    def sha(p):
        if p.is_symlink() or not p.is_file():raise ValueError('PREFLIGHT_RESUME_EVIDENCE_MISSING')
        return hashlib.sha256(p.read_bytes()).hexdigest()
    if sha(base)!=sha(once):raise ValueError('PREFLIGHT_RESUME_ORIGINAL_CLAIM_CHANGED')
    claim={'schema':'factory.approved-background-retry-preflight-resume-claim.v1','action':PREFLIGHT_RESUME_ACTION,
        'policy':PREFLIGHT_RESUME_POLICY,'key':proof['key'],
        **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},
        'request_path':str(path),'request_sha256':sha(path),'permit_path':str(permit),'permit_sha256':sha(permit),
        'failed_response_path':proof['failed_response_path'],'failed_response_sha256':proof['failed_response_sha256'],
        'original_claim_path':str(base),'original_claim_sha256':sha(base),
        'original_once_claim_path':str(once),'original_once_claim_sha256':sha(once),
        'claimed_at':time.time(),'max_submissions':1,'no_new_reservation':True}
    try:descriptor=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:return None
    with os.fdopen(descriptor,'w',encoding='utf-8') as handle:json.dump(claim,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
    _retry_sync_directory_tree(marker.parent)
    return str(path)


def _preflight_resume_evidence(path,request,*,require_unsubmitted=False):
    if not (path.parent/'preflight_resume_permit.json').exists():return None
    actual,live,binding,proof=_approved_background_retry_permission(path,include_resume=True,require_unsubmitted=require_unsubmitted)
    if actual!=path or live!=request or not proof:raise ValueError('PREFLIGHT_RESUME_PERMISSION_CHANGED')
    if require_unsubmitted:_assert_preflight_unsubmitted(path.parent)
    return _read_preflight_resume_claim(path,request,proof)


def _read_guard_resume_claim(path,request,proof,*,required=True):
    marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.guard-resume.claim.json')
    if not marker.exists() and not required:return None
    def sha(p):
        if p.is_symlink() or not p.is_file():raise ValueError('GUARD_RESUME_CLAIM_EVIDENCE_MISSING')
        return hashlib.sha256(p.read_bytes()).hexdigest()
    permit=path.parent/'guard_resume_permit.json';base=rpa_storage_root()/'rpa_queue'/(request['execution_id']+'.claim.json')
    once=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.claim.json')
    raw=marker.read_bytes() if not marker.is_symlink() else b'';claim=json.loads(raw)
    expected={'schema':'factory.approved-background-retry-guard-resume-claim.v1','action':GUARD_RESUME_ACTION,
        'policy':GUARD_RESUME_POLICY,'key':proof['key'],
        **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},
        'request_path':str(path),'request_sha256':sha(path),'permit_path':str(permit),'permit_sha256':sha(permit),
        'failed_response_path':proof['failed_response_path'],'failed_response_sha256':proof['failed_response_sha256'],
        'original_claim_path':str(base),'original_claim_sha256':sha(base),
        'original_once_claim_path':str(once),'original_once_claim_sha256':sha(once),
        **{k:proof[k] for k in ('prior_resume_key','prior_permit_path','prior_permit_sha256','prior_claim_path','prior_claim_sha256','prior_failed_response_path','prior_failed_response_sha256')},
        'max_submissions':1,'no_new_reservation':True}
    if any(claim.get(k)!=v for k,v in expected.items()) or sha(base)!=sha(once):raise ValueError('GUARD_RESUME_CLAIM_CHANGED')
    return {'key':proof['key'],'policy':GUARD_RESUME_POLICY,'permit_path':str(permit),'permit_sha256':sha(permit),
        'claim_path':str(marker),'claim_sha256':hashlib.sha256(raw).hexdigest(),
        'failed_response_path':proof['failed_response_path'],'failed_response_sha256':proof['failed_response_sha256']}


def _claim_guard_resume(queue,ticket):
    path,request=read_request(ticket['request_path'])
    marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.guard-resume.claim.json')
    if marker.exists() or (path.parent/'rpa_response.json').exists():return None
    path,request,binding,proof=_approved_background_retry_permission(path,include_guard=True,require_unsubmitted=True)
    if not proof:raise ValueError('GUARD_RESUME_PERMISSION_MISSING')
    if any(ticket.get(k)!=request.get(k) for k in ('identity','execution_id','task_id','prompt_id','consent_id','once_key')):raise ValueError('GUARD_RESUME_TICKET_CHANGED')
    _assert_preflight_unsubmitted(path.parent);_approved_retry_queue_safe(binding)
    permit=path.parent/'guard_resume_permit.json';base=queue/(request['execution_id']+'.claim.json')
    once=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.claim.json')
    def sha(p):
        if p.is_symlink() or not p.is_file():raise ValueError('GUARD_RESUME_EVIDENCE_MISSING')
        return hashlib.sha256(p.read_bytes()).hexdigest()
    if sha(base)!=sha(once):raise ValueError('GUARD_RESUME_ORIGINAL_CLAIM_CHANGED')
    claim={'schema':'factory.approved-background-retry-guard-resume-claim.v1','action':GUARD_RESUME_ACTION,
        'policy':GUARD_RESUME_POLICY,'key':proof['key'],
        **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},
        'request_path':str(path),'request_sha256':sha(path),'permit_path':str(permit),'permit_sha256':sha(permit),
        'failed_response_path':proof['failed_response_path'],'failed_response_sha256':proof['failed_response_sha256'],
        'original_claim_path':str(base),'original_claim_sha256':sha(base),
        'original_once_claim_path':str(once),'original_once_claim_sha256':sha(once),
        'claimed_at':time.time(),**{k:proof[k] for k in ('prior_resume_key','prior_permit_path','prior_permit_sha256','prior_claim_path','prior_claim_sha256','prior_failed_response_path','prior_failed_response_sha256')},
        'max_submissions':1,'no_new_reservation':True}
    try:descriptor=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:return None
    with os.fdopen(descriptor,'w',encoding='utf-8') as handle:json.dump(claim,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
    _retry_sync_directory_tree(marker.parent)
    return str(path)


def _guard_resume_evidence(path,request,*,require_unsubmitted=False):
    if not (path.parent/'guard_resume_permit.json').exists():return None
    actual,live,binding,proof=_approved_background_retry_permission(path,include_guard=True,require_unsubmitted=require_unsubmitted)
    if actual!=path or live!=request or not proof:raise ValueError('GUARD_RESUME_PERMISSION_CHANGED')
    if require_unsubmitted:_assert_preflight_unsubmitted(path.parent)
    return _read_guard_resume_claim(path,request,proof)


def _next_approved_background_retry(queue):
    for ticket_path in sorted(queue.glob('*.json')):
        if ticket_path.name.endswith('.claim.json') or ticket_path.is_symlink():continue
        ticket=json.loads(ticket_path.read_text());risk_path=_explicit_retry_namespace(ticket.get('request_path',''))
        if ticket.get('action')!=APPROVED_RETRY_ACTION:
            if risk_path:raise ValueError('EXPLICIT_RETRY_NAMESPACE_DOWNGRADE')
            continue
        execution=ticket.get('execution_id','')
        if not re.fullmatch(r'[a-f0-9]{32}',execution) or ticket_path.stem!=execution:raise ValueError('EXPLICIT_RETRY_TICKET_CHANGED')
        base=queue/(execution+'.claim.json')
        if base.exists():
            if (Path(ticket['request_path']).parent/'image_recovery_permit.json').exists():
                selected=_claim_image_recovery(queue,ticket)
                if selected:return selected
                continue
            if (Path(ticket['request_path']).parent/'guard_resume_permit.json').exists():
                selected=_claim_guard_resume(queue,ticket)
                if selected:return selected
                continue
            if (Path(ticket['request_path']).parent/'preflight_resume_permit.json').exists():
                selected=_claim_preflight_resume(queue,ticket)
                if selected:return selected
            continue
        path,request,binding=_approved_background_retry_permission(ticket['request_path'])
        _approved_retry_queue_safe(binding)
        if any(ticket.get(k)!=request.get(k) for k in ('identity','execution_id','task_id','prompt_id','consent_id','once_key')):raise ValueError('EXPLICIT_RETRY_TICKET_CHANGED')
        once_directory=rpa_storage_root()/'approved_background_retry_claims';once_directory.mkdir(parents=True,exist_ok=True)
        once=once_directory/(request['once_key']+'.claim.json')
        if once.exists() or (path.parent/'rpa_response.json').exists():continue
        permit=path.parent/'approved_background_retry_permit.json'
        claim={'schema':'factory.approved-background-retry-claim.v1','action':APPROVED_RETRY_ACTION,
            **{k:request[k] for k in ('identity','execution_id','task_id','prompt_id','consent_id','once_key')},
            'request_path':str(path),'request_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
            'permit_path':str(permit),'permit_sha256':hashlib.sha256(permit.read_bytes()).hexdigest(),'claimed_at':time.time(),'max_submissions':1,
            'original_execution_id':request['original_execution_id'],'instruction_sha256':request['instruction_sha256'],'conversation_url':request['chatgpt_url']}
        try:fd=os.open(once,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        except FileExistsError:continue
        with os.fdopen(fd,'w',encoding='utf-8') as handle:json.dump(claim,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
        _retry_sync_directory_tree(once_directory)
        try:os.link(once,base)
        except FileExistsError:continue
        _retry_sync_directory_tree(queue)
        return str(path)
    return None


def _retry_retained_tail_ack(baseline,after,request):
    old=baseline.get('turn_keys');keys=after.get('turn_keys')
    if (not isinstance(old,list) or not old or len(old)!=len(set(old)) or any(not isinstance(k,str) or not k for k in old)
            or not isinstance(keys,list) or len(keys)!=len(set(keys)) or any(not isinstance(k,str) or not k for k in keys)
            or baseline.get('duplicate_turn_keys') or after.get('duplicate_turn_keys')
            or baseline.get('url','').rstrip('/')!=request['chatgpt_url'].rstrip('/')
            or after.get('url','').rstrip('/')!=request['chatgpt_url'].rstrip('/') or old[-1] not in keys):
        raise ValueError('EXPLICIT_RETRY_HISTORY_UNCONFIRMED')
    anchor=old[-1];index=keys.index(anchor);retained=keys[:index+1];known=set(old)
    if len(retained)>len(old) or retained!=old[-len(retained):] or any(k in known for k in keys[index+1:]):
        raise ValueError('EXPLICIT_RETRY_HISTORY_UNCONFIRMED')
    fresh=[m for m in after.get('matches',[]) if m.get('turn_key') not in known]
    wanted=re.sub(r'\s+',' ',request['instruction']).strip()
    if len(fresh)>1 or any(m.get('prompt_exact_count')!=1 or m.get('instruction_normalized')!=wanted
            or m.get('turn_key') not in keys or keys.index(m['turn_key'])<=index
            or m.get('turn_key')==APPROVED_RETRY_ORIGINAL_TURN for m in fresh):
        raise ValueError('EXPLICIT_RETRY_ACK_AMBIGUOUS')
    key=fresh[0]['turn_key'] if fresh else None
    return {'baseline_turn_keys':old,'history':after,'retained_baseline_suffix':retained,'anchor_key':anchor,
        'anchor_index':index,'baseline_suffix_start_index':len(old)-len(retained),
        'new_ack_turn_key':key,'new_turn_index':keys.index(key) if key else None}


def _retry_new_ack(baseline,after,request):
    return _retry_retained_tail_ack(baseline,after,request)['new_ack_turn_key']


def _execute_approved_background_retry(request_path):
    path,request,binding=_approved_background_retry_permission(request_path);directory=path.parent;response_path=directory/'rpa_response.json'
    if response_path.exists():return json.loads(response_path.read_text())
    queue_claim=rpa_storage_root()/'rpa_queue'/(request['execution_id']+'.claim.json')
    once_claim=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.claim.json')
    permit=directory/'approved_background_retry_permit.json'
    def raw_hash(p):
        if p.is_symlink() or not p.is_file():raise ValueError('EXPLICIT_RETRY_EVIDENCE_MISSING')
        return hashlib.sha256(p.read_bytes()).hexdigest()
    claim_hash=raw_hash(queue_claim)
    if raw_hash(once_claim)!=claim_hash:raise ValueError('EXPLICIT_RETRY_ONCE_CLAIM_CHANGED')
    claim=json.loads(queue_claim.read_text())
    if (claim.get('action')!=APPROVED_RETRY_ACTION or claim.get('request_sha256')!=raw_hash(path)
            or claim.get('permit_sha256')!=raw_hash(permit) or any(claim.get(k)!=request[k] for k in ('identity','execution_id','task_id','prompt_id','consent_id','once_key'))):
        raise ValueError('EXPLICIT_RETRY_CLAIM_CHANGED')
    response={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN','action':APPROVED_RETRY_ACTION,
        **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id','original_execution_id','instruction_sha256')},
        'conversation_url':request['chatgpt_url'],'capture_policy':APPROVED_RETRY_POLICY,'handler_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'external_submission_count':0,'billing_status':'UNCONFIRMED','request_path':str(path),'request_sha256':raw_hash(path),
        'permit_path':str(permit),'permit_sha256':raw_hash(permit),'claim_path':str(queue_claim),'claim_sha256':claim_hash,
        'once_claim_path':str(once_claim),'once_claim_sha256':claim_hash}
    resumed=_preflight_resume_evidence(path,request)
    if resumed:response['preflight_resume']=resumed
    guarded=_guard_resume_evidence(path,request)
    if guarded:
        if not resumed:raise ValueError('GUARD_RESUME_PRIOR_EVIDENCE_MISSING')
        response['guard_resume']=guarded
    def write(name,value):
        target=directory/name
        with target.open('x',encoding='utf-8') as handle:json.dump(value,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
        if name=='submission_once.json':_retry_sync_directory_tree(directory)
        return str(target),raw_hash(target)
    try:
        if (directory/'submission_once.json').exists():raise ValueError('EXPLICIT_RETRY_SUBMISSION_ALREADY_INTENDED')
        if not _configured_probe_conversation(request['chatgpt_url']):raise ValueError('EXPLICIT_RETRY_FIXED_CHAT_CHANGED')
        import xbot
        legacy=legacy_consumer();page=xbot.web.get(url=request['chatgpt_url'],mode='chrome',use_wildcard=False,open_page=False,load_timeout=0,silent_running=True)
        def page_state():
            if page.get_url().rstrip('/')!=request['chatgpt_url'].rstrip('/'):raise ValueError('EXPLICIT_RETRY_FIXED_CHAT_CHANGED')
            snap=json.loads(page.execute_javascript(legacy.SNAPSHOT));_business_page_guard(page,legacy,snap)
            visible_text=re.sub(r'\s+',' ',str(snap.get('text',''))).casefold()
            if any(x in visible_text for x in ('请检查网络连接','check your network connection','未收到chatgpt','未收到 chatgpt')):
                raise ValueError('EXPLICIT_RETRY_NETWORK_ERROR_VISIBLE')
            editors=snap.get('editors') or []
            if len(editors)!=1 or not _confirmed_composer(editors[0]) or editors[0].get('disabled'):raise ValueError('EXPLICIT_RETRY_COMPOSER_UNCONFIRMED')
            history=json.loads(page.execute_javascript(RETRY_HISTORY,argument=json.dumps(request,ensure_ascii=False)))
            if not history.get('turn_keys') or history.get('duplicate_turn_keys') or history.get('url','').rstrip('/')!=request['chatgpt_url'].rstrip('/'):
                raise ValueError('EXPLICIT_RETRY_HISTORY_UNCONFIRMED')
            draft=re.sub(r'\s+',' ',str(editors[0].get('input_text',''))).strip();wanted=re.sub(r'\s+',' ',request['instruction']).strip()
            if draft and draft!=wanted:raise ValueError('EXPLICIT_RETRY_DIFFERENT_DRAFT_PRESERVED')
            return snap,history,draft
        _,baseline,draft=page_state()
        if any(row.get('prompt_exact_count')!=1 for row in baseline.get('matches',[])):
            raise ValueError('EXPLICIT_RETRY_OLD_PROMPT_AMBIGUOUS')
        # Late old results always take priority over a new generation.
        for row in baseline.get('matches',[]):
            observed=json.loads(page.execute_javascript(RETRY_BIND_IMAGE,argument=json.dumps({**request,'expected_prompt_turn_key':row['turn_key']},ensure_ascii=False)))
            if observed.get('status')=='READY':
                p,h=write('original_available.json',{'schema':'factory.retry-original-available.v1','history':baseline,'original':observed})
                response.update(status='NO_SUBMISSION_ORIGINAL_AVAILABLE',original_available_path=p,original_available_sha256=h)
                raise ValueError('EXPLICIT_RETRY_ORIGINAL_RESULT_AVAILABLE')
        if not draft:raise ValueError('EXPLICIT_RETRY_EMPTY_DRAFT_PRESERVED')
        button=legacy.control(page,'send',['发送提示','发送提示词','发送消息','发送','Send prompt','Send message','Send'])
        _approved_background_retry_permission(path)
        _approved_retry_queue_safe(binding)
        _,latest,draft=page_state()
        if latest!=baseline or not draft:raise ValueError('EXPLICIT_RETRY_SEND_BOUNDARY_CHANGED')
        for row in latest.get('matches',[]):
            observed=json.loads(page.execute_javascript(RETRY_BIND_IMAGE,argument=json.dumps({**request,'expected_prompt_turn_key':row['turn_key']},ensure_ascii=False)))
            if observed.get('status')=='READY':
                p,h=write('original_available.json',{'schema':'factory.retry-original-available.v1','history':latest,'original':observed})
                response.update(status='NO_SUBMISSION_ORIGINAL_AVAILABLE',original_available_path=p,original_available_sha256=h)
                raise ValueError('EXPLICIT_RETRY_ORIGINAL_RESULT_AVAILABLE')
        intent={'schema':'factory.approved-background-retry-submission.v1','action':APPROVED_RETRY_ACTION,
            **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},
            'request_sha256':response['request_sha256'],'permit_sha256':response['permit_sha256'],'claim_sha256':claim_hash,
            'baseline':latest,'draft_sha256':hashlib.sha256(draft.encode()).hexdigest(),'status':'CLICK_INTENT','max_submissions':1}
        if resumed:
            if _preflight_resume_evidence(path,request,require_unsubmitted=True)!=resumed:raise ValueError('PREFLIGHT_RESUME_EVIDENCE_CHANGED')
            intent.update(preflight_resume_key=resumed['key'],preflight_resume_claim_sha256=resumed['claim_sha256'])
        if guarded:
            if _guard_resume_evidence(path,request,require_unsubmitted=True)!=guarded:raise ValueError('GUARD_RESUME_EVIDENCE_CHANGED')
            intent.update(guard_resume_key=guarded['key'],guard_resume_claim_sha256=guarded['claim_sha256'])
        ip,ih=write('submission_once.json',intent);response.update(submission_intent_path=ip,submission_intent_sha256=ih,external_submission_count=1)
        button.click(simulative=False)
        ack=None;deadline=time.monotonic()+30
        while ack is None:
            legacy.check_conversation(page,request);_business_page_guard(page,legacy,json.loads(page.execute_javascript(legacy.SNAPSHOT)))
            current=json.loads(page.execute_javascript(RETRY_HISTORY,argument=json.dumps(request,ensure_ascii=False)))
            ack=_retry_new_ack(latest,current,request)
            if ack is None:
                if time.monotonic()>=deadline:raise ValueError('EXPLICIT_RETRY_NEW_ACK_UNCONFIRMED')
                time.sleep(.5)
        ap,ah=write('rpa_submit_receipt.json',{'schema':'factory.approved-background-retry-ack.v1','status':'acknowledged','action':APPROVED_RETRY_ACTION,
            **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},
            'conversation_url':request['chatgpt_url'],'baseline_turn_keys':latest['turn_keys'],'prompt_turn_key':ack,'new_ack_turn_key':ack,'history':current,'acknowledged_at':time.time()})
        response.update(submit_receipt_path=ap,submit_receipt_sha256=ah,new_ack_turn_key=ack,baseline_turn_keys=latest['turn_keys'])
        bound_request={**request,'expected_prompt_turn_key':ack};deadline=time.monotonic()+min(1200,max(30,float(request.get('timeout_s',600))))
        while True:
            legacy.check_conversation(page,request);_business_page_guard(page,legacy,json.loads(page.execute_javascript(legacy.SNAPSHOT)))
            before=json.loads(page.execute_javascript(RETRY_BIND_IMAGE,argument=json.dumps(bound_request,ensure_ascii=False)))
            if before.get('status')=='UNCONFIRMED':raise ValueError('EXPLICIT_RETRY_IMAGE_AMBIGUOUS')
            if before.get('status')=='READY':break
            if time.monotonic()>=deadline:raise ValueError('EXPLICIT_RETRY_IMAGE_TIMEOUT')
            time.sleep(2)
        exported=json.loads(page.execute_javascript(RETRY_EXPORT_IMAGE,argument=json.dumps({'request':bound_request,'evidence':before},ensure_ascii=False)))
        after=json.loads(page.execute_javascript(RETRY_BIND_IMAGE,argument=json.dumps(bound_request,ensure_ascii=False)))
        if exported.get('status')!='READY' or exported.get('before')!=before or exported.get('after')!=before or after!=before:raise ValueError('EXPLICIT_RETRY_IMAGE_CHANGED')
        if not str(exported.get('data','')).startswith('data:image/png;base64,'):raise ValueError('EXPLICIT_RETRY_PNG_INVALID')
        pixels=base64.b64decode(exported['data'].partition(',')[2],validate=True)
        if (len(pixels)>32*1024*1024 or pixels[:8]!=b'\x89PNG\r\n\x1a\n' or pixels[12:16]!=b'IHDR'
                or int.from_bytes(pixels[16:20],'big')!=before['width'] or int.from_bytes(pixels[20:24],'big')!=before['height']):raise ValueError('EXPLICIT_RETRY_PNG_INVALID')
        _approved_background_retry_permission(path)
        if raw_hash(path)!=response['request_sha256'] or raw_hash(permit)!=response['permit_sha256']:raise ValueError('EXPLICIT_RETRY_PERMISSION_BYTES_CHANGED')
        image=directory/'background.png'
        with image.open('xb') as handle:handle.write(pixels)
        dp,dh=write('dom_evidence.json',{'schema':'factory.approved-background-retry-dom.v1','baseline':latest,'before':before,'after':after})
        response.update(status='READY',image=str(image),image_sha256=hashlib.sha256(pixels).hexdigest(),export_width=before['width'],export_height=before['height'],resized=False,
            dom_evidence_path=dp,dom_evidence_sha256=dh)
    except Exception as exc:
        response.update(error_code='EXPLICIT_RETRY_RESULT_UNCONFIRMED',error=type(exc).__name__+': '+str(exc)[:1000])
    temp=directory/'rpa_response.pending.json'
    with temp.open('x',encoding='utf-8') as handle:json.dump(response,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
    os.link(temp,response_path);temp.unlink()
    return response


def run_approved_background_retry(request_path):
    try:
        return _execute_approved_background_retry(request_path)
    except Exception as exc:
        # A revoked/changed preflight after atomic claim must terminate visibly;
        # it never creates another claim or invokes SDK. Only our exact fixed
        # once/base claim pair is eligible for this diagnostic receipt.
        path=Path(request_path)
        if path.is_symlink() or not _explicit_retry_namespace(path):raise
        directory=path.resolve().parent;execution=directory.name;once=directory.parent.name
        if (not re.fullmatch(r'[a-f0-9]{32}',execution) or not re.fullmatch(r'[a-f0-9]{64}',once)
                or path.resolve()!=rpa_storage_root()/'approved_background_retries'/directory.parent.parent.name/once/execution/'background_image_request.json'):
            raise
        claim_path=rpa_storage_root()/'rpa_queue'/(execution+'.claim.json')
        once_path=rpa_storage_root()/'approved_background_retry_claims'/(once+'.claim.json')
        if any(p.is_symlink() or not p.is_file() for p in (claim_path,once_path)):raise
        raw=claim_path.read_bytes()
        if once_path.read_bytes()!=raw:raise
        claim=json.loads(raw)
        if (claim.get('schema')!='factory.approved-background-retry-claim.v1' or claim.get('action')!=APPROVED_RETRY_ACTION
                or claim.get('execution_id')!=execution or claim.get('once_key')!=once
                or claim.get('task_id')!=directory.parent.parent.name or claim.get('request_path')!=str(path.resolve())):raise
        target=directory/'rpa_response.json'
        if target.exists():
            if target.is_symlink():raise
            return json.loads(target.read_text())
        value={'schema':'factory.approved-background-retry-result.v1','status':'UNKNOWN','action':APPROVED_RETRY_ACTION,
            **{k:claim[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id','original_execution_id','instruction_sha256','conversation_url')},
            'capture_policy':APPROVED_RETRY_POLICY,'handler_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            'external_submission_count':int((directory/'submission_once.json').exists()),'billing_status':'UNCONFIRMED',
            'request_path':claim['request_path'],'request_sha256':claim['request_sha256'],
            'permit_path':claim['permit_path'],'permit_sha256':claim['permit_sha256'],
            'claim_path':str(claim_path),'claim_sha256':hashlib.sha256(raw).hexdigest(),
            'once_claim_path':str(once_path),'once_claim_sha256':hashlib.sha256(raw).hexdigest(),
            'error_code':'EXPLICIT_RETRY_PREFLIGHT_CHANGED','error':type(exc).__name__+': '+str(exc)[:1000]}
        temp=directory/'rpa_response.preflight.pending.json'
        with temp.open('x',encoding='utf-8') as handle:json.dump(value,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
        os.link(temp,target);temp.unlink();return value


IMAGE_RECOVERY_ACTION='resume_approved_background_retry_image_recovery'
IMAGE_RECOVERY_POLICY='bg10-same-intent-retained-tail-image-recovery-v1'


def _image_recovery_permission(request_path,*,require_unrecovered=False):
    path,request=read_request(request_path)
    if request.get('action')!=APPROVED_RETRY_ACTION:raise ValueError('IMAGE_RECOVERY_ACTION_INVALID')
    if path.resolve()!=rpa_storage_root()/'approved_background_retries'/request['task_id']/request['once_key']/request['execution_id']/'background_image_request.json':raise ValueError('IMAGE_RECOVERY_PATH_INVALID')
    snapshots=list(_explicit_retry_db_snapshots(rpa_storage_root().parent,execution=request['execution_id']))
    if len(snapshots)!=1:raise ValueError('IMAGE_RECOVERY_PERMISSION_MISSING')
    state,task,record=snapshots[0];binding=record.get('binding') or {};recovery=record.get('image_recovery') or {};contract=_explicit_retry_contract()
    if (record.get('status')!='PENDING_IMAGE_RECOVERY' or recovery.get('status')!='PENDING'
            or request.get('binding')!=binding or binding.get('new_execution_id')!=request['execution_id']
            or binding.get('task_id')!=task['id'] or contract.retry_identity(binding)!=request['identity']):raise ValueError('IMAGE_RECOVERY_PERMISSION_CHANGED')
    contract.validate_retry_permission(path,path.parent/'approved_background_retry_permit.json',binding)
    if contract.validate_image_recovery_state(state,task,binding,rpa_storage_root().parent) is not True:raise ValueError('IMAGE_RECOVERY_STATE_CHANGED')
    proof=contract.validate_image_recovery(path,binding,expected_recovery=recovery,require_unrecovered=require_unrecovered)
    return path,request,binding,proof


def _image_recovery_queue_safe(binding):
    source=Path(__file__).with_name('shadowbot_runtime_repair.py');spec=importlib.util.spec_from_file_location('factory_readonly_image_runtime',source)
    runtime=importlib.util.module_from_spec(spec);spec.loader.exec_module(runtime)
    reason=runtime.unresolved_business_tickets(rpa_storage_root().parent,allowed_image_recovery={'binding':binding})
    if reason:raise ValueError(reason)


def _image_recovery_claim_fields(path,request,proof):
    def sha(p):
        p=Path(p)
        if p.is_symlink() or not p.is_file():raise ValueError('IMAGE_RECOVERY_EVIDENCE_MISSING')
        return hashlib.sha256(p.read_bytes()).hexdigest()
    base=rpa_storage_root()/'rpa_queue'/(request['execution_id']+'.claim.json');once=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.claim.json')
    permit=path.parent/'image_recovery_permit.json';intent=path.parent/'submission_once.json'
    if sha(base)!=sha(once) or sha(intent)!=proof['intent_sha256']:raise ValueError('IMAGE_RECOVERY_ORIGINAL_EVIDENCE_CHANGED')
    return {'schema':'factory.approved-background-retry-image-recovery-claim.v1','action':IMAGE_RECOVERY_ACTION,'policy':IMAGE_RECOVERY_POLICY,'key':proof['key'],
        **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},
        'request_path':str(path),'request_sha256':sha(path),'permit_path':str(permit),'permit_sha256':sha(permit),
        'failed_response_path':proof['failed_response_path'],'failed_response_sha256':proof['failed_response_sha256'],
        'intent_path':str(intent),'intent_sha256':sha(intent),'original_claim_path':str(base),'original_claim_sha256':sha(base),
        'original_once_claim_path':str(once),'original_once_claim_sha256':sha(once),
        'preflight_claim_path':proof['preflight_resume']['claim_path'],'preflight_claim_sha256':sha(proof['preflight_resume']['claim_path']),
        'guard_claim_path':proof['guard_resume']['claim_path'],'guard_claim_sha256':sha(proof['guard_resume']['claim_path']),
        'max_submissions':0,'paid_requests':0,'new_external_submissions':0,'download_only':True,'no_new_reservation':True}


def _claim_image_recovery(queue,ticket):
    path,request=read_request(ticket['request_path']);marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.image-recovery.claim.json')
    if marker.exists() or (path.parent/'rpa_response.json').exists():return None
    path,request,binding,proof=_image_recovery_permission(path,require_unrecovered=True)
    if any(ticket.get(k)!=request.get(k) for k in ('identity','execution_id','task_id','prompt_id','consent_id','once_key')):raise ValueError('IMAGE_RECOVERY_TICKET_CHANGED')
    _image_recovery_queue_safe(binding);claim=_image_recovery_claim_fields(path,request,proof);claim['claimed_at']=time.time()
    try:fd=os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    except FileExistsError:return None
    with os.fdopen(fd,'w',encoding='utf-8') as handle:json.dump(claim,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
    _retry_sync_directory_tree(marker.parent);return str(path)


def _image_recovery_evidence(path,request,proof):
    marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.image-recovery.claim.json')
    if marker.is_symlink() or not marker.is_file():raise ValueError('IMAGE_RECOVERY_CLAIM_MISSING')
    raw=marker.read_bytes();claim=json.loads(raw);expected=_image_recovery_claim_fields(path,request,proof)
    if any(claim.get(k)!=v for k,v in expected.items()):raise ValueError('IMAGE_RECOVERY_CLAIM_CHANGED')
    return {'key':proof['key'],'policy':IMAGE_RECOVERY_POLICY,'permit_path':expected['permit_path'],'permit_sha256':expected['permit_sha256'],
        'claim_path':str(marker),'claim_sha256':hashlib.sha256(raw).hexdigest(),'failed_response_path':proof['failed_response_path'],
        'failed_response_sha256':proof['failed_response_sha256'],'intent_path':expected['intent_path'],'intent_sha256':expected['intent_sha256']}


def _publish_image_recovery_response(directory,response):
    target=directory/'rpa_response.json'
    if target.exists():return json.loads(target.read_text())
    temp=directory/'rpa_image_recovery_response.pending.json'
    with temp.open('x',encoding='utf-8') as handle:json.dump(response,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
    os.link(temp,target);_retry_sync_directory_tree(directory);temp.unlink();return response


def _readonly_image_page_guard(page,snapshot):
    # An already-completed image needs no generation quota or composer. Keep
    # login/security/network holds while never touching an input control.
    alerts=' '.join(_visible_alerts(page)).casefold();text=str(snapshot.get('text','')).casefold()
    if any(word in text+' '+alerts for word in ('verify you are human','验证您是人类','captcha','安全验证')):
        raise ValueError('chatgpt_verification_required')
    labels={str(b.get('text','')).strip().casefold() for b in snapshot.get('buttons',[])}
    if labels & {'登录','登入','log in','sign in','免费注册','sign up','sign up for free'} or any(w in alerts for w in ('log in','sign in','登录','登入')):
        raise ValueError('chatgpt_login_required')
    if any(w in alerts for w in ('something went wrong','failed to load','加载失败','网络错误','请检查网络连接','check your network connection','未收到chatgpt','未收到 chatgpt')):
        raise ValueError('chatgpt_page_error')


def _execute_image_recovery(request_path):
    path,request,binding,proof=_image_recovery_permission(request_path);directory=path.parent
    existing=directory/'rpa_response.json'
    if existing.exists():return json.loads(existing.read_text())
    evidence=_image_recovery_evidence(path,request,proof)
    response=json.loads(Path(proof['failed_response_path']).read_text());response.pop('error',None);response.pop('error_code',None)
    response.update(status='UNKNOWN',handler_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),image_recovery=evidence,
        paid_requests=0,new_external_submissions=0,recovery_action=IMAGE_RECOVERY_ACTION)
    def write(name,doc):
        target=directory/name
        with target.open('x',encoding='utf-8') as handle:json.dump(doc,handle,ensure_ascii=False,sort_keys=True);handle.flush();os.fsync(handle.fileno())
        _retry_sync_directory_tree(directory);return str(target),hashlib.sha256(target.read_bytes()).hexdigest()
    try:
        _image_recovery_queue_safe(binding)
        if not _configured_probe_conversation(request['chatgpt_url']):raise ValueError('IMAGE_RECOVERY_FIXED_CHAT_CHANGED')
        import xbot
        legacy=legacy_consumer();page=xbot.web.get(url=request['chatgpt_url'],mode='chrome',use_wildcard=False,open_page=False,load_timeout=0,silent_running=True)
        intent_path=directory/'submission_once.json';intent=json.loads(intent_path.read_text());baseline=intent['baseline']
        deadline=time.monotonic()+min(1200,max(30,float(request.get('timeout_s',600))))
        while True:
            if page.get_url().rstrip('/')!=request['chatgpt_url'].rstrip('/'):raise ValueError('IMAGE_RECOVERY_FIXED_CHAT_CHANGED')
            _readonly_image_page_guard(page,json.loads(page.execute_javascript(legacy.SNAPSHOT)))
            history=json.loads(page.execute_javascript(RETRY_HISTORY,argument=json.dumps(request,ensure_ascii=False)))
            causal=_retry_retained_tail_ack(baseline,history,request)
            if causal['new_ack_turn_key']:break
            if time.monotonic()>=deadline:raise ValueError('IMAGE_RECOVERY_NEW_TURN_UNCONFIRMED')
            time.sleep(1)
        ack={'schema':'factory.approved-background-retry-retained-tail-ack.v1','status':'observed','action':IMAGE_RECOVERY_ACTION,
            **{k:request[k] for k in ('identity','execution_id','once_key','consent_id','task_id','prompt_id')},**causal,
            'conversation_url':request['chatgpt_url'],'original_intent_path':str(intent_path),'original_intent_sha256':proof['intent_sha256'],
            'source_scope':'SAME_EXPLICIT_NEW_TURN_PAIR','author_role':'UNVERIFIED'}
        ap,ah=write('rpa_image_recovery_ack.json',ack);key=causal['new_ack_turn_key']
        response.update(submit_receipt_path=ap,submit_receipt_sha256=ah,new_ack_turn_key=key,baseline_turn_keys=baseline['turn_keys'])
        bound={**request,'expected_prompt_turn_key':key}
        while True:
            if page.get_url().rstrip('/')!=request['chatgpt_url'].rstrip('/'):raise ValueError('IMAGE_RECOVERY_FIXED_CHAT_CHANGED')
            _readonly_image_page_guard(page,json.loads(page.execute_javascript(legacy.SNAPSHOT)))
            before=json.loads(page.execute_javascript(RETRY_BIND_IMAGE,argument=json.dumps(bound,ensure_ascii=False)))
            if before.get('status')=='UNCONFIRMED':raise ValueError('IMAGE_RECOVERY_IMAGE_AMBIGUOUS')
            if before.get('status')=='READY':break
            if time.monotonic()>=deadline:raise ValueError('IMAGE_RECOVERY_IMAGE_TIMEOUT')
            time.sleep(2)
        _,_,live,checked=_image_recovery_permission(path)
        if live!=binding or _image_recovery_evidence(path,request,checked)!=evidence:raise ValueError('IMAGE_RECOVERY_PERMISSION_CHANGED')
        _image_recovery_queue_safe(binding)
        exported=json.loads(page.execute_javascript(RETRY_EXPORT_IMAGE,argument=json.dumps({'request':bound,'evidence':before},ensure_ascii=False)))
        after=json.loads(page.execute_javascript(RETRY_BIND_IMAGE,argument=json.dumps(bound,ensure_ascii=False)))
        if exported.get('status')!='READY' or exported.get('before')!=before or exported.get('after')!=before or after!=before:raise ValueError('IMAGE_RECOVERY_IMAGE_CHANGED')
        if not str(exported.get('data','')).startswith('data:image/png;base64,'):raise ValueError('IMAGE_RECOVERY_PNG_INVALID')
        pixels=base64.b64decode(exported['data'].partition(',')[2],validate=True)
        if len(pixels)>32*1024*1024 or pixels[:8]!=b'\x89PNG\r\n\x1a\n' or pixels[12:16]!=b'IHDR' or int.from_bytes(pixels[16:20],'big')!=before['width'] or int.from_bytes(pixels[20:24],'big')!=before['height']:raise ValueError('IMAGE_RECOVERY_PNG_INVALID')
        image=directory/'background.png'
        with image.open('xb') as handle:handle.write(pixels);handle.flush();os.fsync(handle.fileno())
        _retry_sync_directory_tree(directory)
        dp,dh=write('dom_evidence.json',{'schema':'factory.approved-background-retry-dom.v1','baseline':baseline,'before':before,'after':after})
        response.update(status='READY',image=str(image),image_sha256=hashlib.sha256(pixels).hexdigest(),export_width=before['width'],export_height=before['height'],resized=False,dom_evidence_path=dp,dom_evidence_sha256=dh)
    except Exception as exc:response.update(error_code='EXPLICIT_RETRY_IMAGE_RECOVERY_UNCONFIRMED',error=type(exc).__name__+': '+str(exc)[:1000])
    return _publish_image_recovery_response(directory,response)


def run_image_recovery(request_path):
    try:return _execute_image_recovery(request_path)
    except Exception as exc:
        path,request=read_request(request_path);directory=path.parent
        marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.image-recovery.claim.json')
        if marker.is_symlink() or not marker.is_file():raise
        raw=marker.read_bytes();claim=json.loads(raw)
        if claim.get('action')!=IMAGE_RECOVERY_ACTION or claim.get('request_path')!=str(path) or claim.get('execution_id')!=request['execution_id']:raise
        response=json.loads(Path(claim['failed_response_path']).read_text());response.update(status='UNKNOWN',paid_requests=0,new_external_submissions=0,recovery_action=IMAGE_RECOVERY_ACTION,
            handler_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),error_code='EXPLICIT_RETRY_IMAGE_RECOVERY_UNCONFIRMED',error=type(exc).__name__+': '+str(exc)[:1000],
            image_recovery={'key':claim['key'],'policy':IMAGE_RECOVERY_POLICY,'permit_path':claim['permit_path'],'permit_sha256':claim['permit_sha256'],
                'claim_path':str(marker),'claim_sha256':hashlib.sha256(raw).hexdigest(),'failed_response_path':claim['failed_response_path'],'failed_response_sha256':claim['failed_response_sha256'],
                'intent_path':claim['intent_path'],'intent_sha256':claim['intent_sha256']})
        return _publish_image_recovery_response(directory,response)


APPROVED_EXISTING_ACTION = 'adopt_approved_existing_image'
APPROVED_EXISTING_POLICY = 'approved-existing-turn-pair-capture-v1'

BIND_APPROVED_EXISTING_IMAGE = """function(element, argument) {
    const request=JSON.parse(argument), norm=s=>String(s||'').replace(/\\s+/g,' ').trim();
    const wanted=norm(request.instruction), turns=[...document.querySelectorAll('[data-turn-key]')];
    const key=n=>n.getAttribute('data-turn-key');
    const canonical=wantedKey=>turns.filter(n=>key(n)===wantedKey).filter(n=>{
        for(let p=n.parentElement;p;p=p.parentElement)if(key(p)===wantedKey)return false;
        return true;
    });
    const describe=wantedKey=>{
        const matches=canonical(wantedKey), turn=matches.length===1?matches[0]:null;
        if(!turn)return {turn_key:wantedKey,container_count:matches.length};
        const nodes=[turn,...turn.querySelectorAll('*')];
        const prompts=nodes.filter(n=>norm(n.textContent)===wanted &&
            ![...(n.children||[])].some(c=>norm(c.textContent)===wanted));
        const galleries=[...turn.querySelectorAll('[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]')];
        const images=[...new Set(galleries.flatMap(g=>[...g.querySelectorAll('img')]))];
        const image=images.length===1?images[0]:null;
        const observed=norm(turn.textContent), q1='你已达到 Free 套餐的图像生成请求上限。',
            q2='这次未能调用图像生成工具，因此暂时无法为你生成这张梳妆台背景图。';
        const quotaStart=observed.indexOf(q1), quotaEnd=observed.indexOf(q2,Math.max(0,quotaStart));
        const quotaObserved=quotaStart>=0 && quotaEnd>quotaStart;
        const roles=[...new Set([turn,...turn.querySelectorAll('[data-message-author-role]')]
            .map(n=>n.getAttribute('data-message-author-role')).filter(Boolean))];
        return {turn_key:wantedKey,turn_index:turns.indexOf(turn),container_count:1,prompt_exact_count:prompts.length,
            instruction_normalized:prompts.length===1?norm(prompts[0].textContent):null,
            observed_turn_text:observed,quota_exhausted:quotaObserved,
            quota_text:quotaObserved?observed.slice(quotaStart,quotaEnd+q2.length):'',
            roles,author_role:'UNVERIFIED',source_scope:'SAME_EXPLICIT_TURN_PAIR',
            image_count:images.length,candidate_count:images.length,
            src:image?(image.currentSrc||image.src||null):null,
            width:image?image.naturalWidth:0,height:image?image.naturalHeight:0,
            image_complete:!!image?.complete};
    };
    const original=describe(request.original_prompt_turn_key), adopted=describe(request.adopted_turn_key);
    const ready=location.href.replace(/\\/$/,'')===request.chatgpt_url.replace(/\\/$/,'') && !!wanted &&
        request.original_prompt_turn_key!==request.adopted_turn_key &&
        original.container_count===1 && adopted.container_count===1 &&
        original.turn_index>=0 && original.turn_index<adopted.turn_index &&
        original.prompt_exact_count===1 && adopted.prompt_exact_count===1 &&
        original.instruction_normalized===wanted && adopted.instruction_normalized===wanted &&
        original.quota_exhausted===true && original.image_count===0 &&
        adopted.image_count===1 && adopted.candidate_count===1 && !!adopted.src && adopted.image_complete &&
        adopted.width>=512 && adopted.height>=512;
    return JSON.stringify({status:ready?'READY':'UNCONFIRMED',url:location.href,original,adopted});
}"""

EXPORT_APPROVED_EXISTING_IMAGE = """function(element, argument) {
    const expected=JSON.parse(argument), request=expected.request;
    const before=JSON.parse((BIND_FUNCTION)(null,JSON.stringify(request)));
    if(before.status!=='READY'||JSON.stringify(before)!==JSON.stringify(expected.evidence))
        return JSON.stringify({status:'UNCONFIRMED'});
    const turns=[...document.querySelectorAll('[data-turn-key]')].filter(n=>n.getAttribute('data-turn-key')===request.adopted_turn_key);
    const images=[...new Set(turns.flatMap(t=>[...t.querySelectorAll('[data-testid="generated-image-gallery"], [data-testid="generated-image-preview"]')]
        .flatMap(g=>[...g.querySelectorAll('img')])))]
        .filter(n=>(n.currentSrc||n.src)===before.adopted.src);
    if(images.length!==1||!images[0].complete)return JSON.stringify({status:'UNCONFIRMED'});
    const image=images[0],canvas=document.createElement('canvas');
    canvas.width=image.naturalWidth;canvas.height=image.naturalHeight;
    canvas.getContext('2d').drawImage(image,0,0);
    const data=canvas.toDataURL('image/png'),after=JSON.parse((BIND_FUNCTION)(null,JSON.stringify(request)));
    if(JSON.stringify(before)!==JSON.stringify(after))return JSON.stringify({status:'UNCONFIRMED'});
    return JSON.stringify({status:'READY',src:before.adopted.src,width:canvas.width,height:canvas.height,data,before,after});
}""".replace('BIND_FUNCTION', BIND_APPROVED_EXISTING_IMAGE)


def approved_existing_image_identity(binding):
    material={'action':APPROVED_EXISTING_ACTION,'execution_id':binding['export_execution_id'],
        **{k:binding[k] for k in ('confirmation_id','task_id','prompt_id','original_execution_id',
            'original_prompt_turn_key','adopted_turn_key','instruction_sha256','conversation_url')}}
    return hashlib.sha256(json.dumps(material,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def build_approved_existing_image_request(binding, original_request_path, instruction, directory):
    directory=Path(directory).resolve();original=Path(original_request_path)
    identity=approved_existing_image_identity(binding)
    if (not re.fullmatch(r'[a-f0-9]{32}',binding['export_execution_id'])
            or binding['export_execution_id']==binding['original_execution_id']
            or binding['adopted_turn_key']==binding['original_prompt_turn_key']
            or binding.get('export_identity')!=identity or binding.get('decision')!='ADOPT_EXISTING_IMAGE'
            or hashlib.sha256(re.sub(r'\s+',' ',instruction).strip().encode()).hexdigest()!=binding['instruction_sha256']
            or original.is_symlink() or not original.is_file()):
        raise ValueError('EXISTING_IMAGE_ADOPTION_BINDING_INVALID')
    original_sha=hashlib.sha256(original.read_bytes()).hexdigest()
    if binding.get('request_sha256') and binding['request_sha256']!=original_sha:
        raise ValueError('EXISTING_IMAGE_ADOPTION_ORIGINAL_CHANGED')
    return {'schema':'factory.approved-existing-image-request.v1','action':APPROVED_EXISTING_ACTION,
        'identity':identity,'execution_id':binding['export_execution_id'],
        **{k:binding[k] for k in ('confirmation_id','task_id','prompt_id','original_execution_id',
            'original_prompt_turn_key','adopted_turn_key','instruction_sha256')},
        'chatgpt_url':binding['conversation_url'],'instruction':instruction,'binding':json.loads(json.dumps(binding)),
        'original_request_path':str(original.resolve()),'original_request_sha256':original_sha,
        'download_dir':str(directory),'response_path':str(directory/'rpa_response.json'),'paid_requests':0}


def _existing_adoption_contract():
    path=Path(__file__).with_name('existing_background_adoption.py')
    if path.is_symlink() or not path.is_file():raise ValueError('EXISTING_IMAGE_ADOPTION_VALIDATOR_UNAVAILABLE')
    spec=importlib.util.spec_from_file_location('factory_existing_image_adoption_contract',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def _approved_existing_capture_business_state(db, task_id, binding, manual, first, contract):
    """Recheck only the saved source, approvals and stopped original work."""
    def require(value):
        if not value:raise ValueError('EXISTING_IMAGE_ADOPTION_BUSINESS_STATE_CHANGED')
    assets={row['id']:dict(row) for row in db.execute('SELECT * FROM video_assets WHERE task_id=? AND id IN (?,?,?,?)',
        (task_id,binding['person_asset_id'],binding['source_asset_id'],first.get('composition_asset_id'),first.get('background_asset_id')))}
    person=assets.get(binding['person_asset_id'],{});source=assets.get(binding['source_asset_id'],{})
    for asset,kind in ((person,'person'),(source,'source')):
        require(asset.get('task_id')==task_id and asset.get('type')==kind and asset.get('registry_status')=='registered'
            and str(asset.get('status') or '').lower() not in {'failed','rejected','media_deleted'})
    ref=json.loads(person.get('legacy_reference') or '{}')
    require(person.get('status')=='approved' and person.get('sha256')==binding['rgb_sha256']
        and source.get('sha256')==binding['source_sha256'] and not ref.get('superseded_by_person_asset_id')
        and all(ref.get(k)==binding[k] for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256')))
    require(manual.get('mode')=='HUMAN_PERSON_ACCEPTANCE' and manual.get('review_id')==binding['manual_review_id']
        and manual.get('person_asset_id')==person['id'] and manual.get('person_sha256')==binding['rgb_sha256']
        and all(manual.get(k)==binding[k] for k in ('alpha_sha256','manifest_sha256','source_asset_id','source_sha256')))
    require(first.get('status') in {'PASS','VERIFIED'} and first.get('human_review')=='APPROVED'
        and first.get('review_id')==binding['first_review_id'] and first.get('person_asset_id')==person['id']
        and all(first.get(k)==binding[k] for k in ('source_sha256','rgb_sha256','alpha_sha256')))
    for key,kind,sha_key in (('composition_asset_id','compose','composition_sha256'),('background_asset_id','background','background_sha256')):
        asset=assets.get(first.get(key),{})
        require(asset.get('task_id')==task_id and asset.get('type')==kind and asset.get('registry_status')=='registered'
            and str(asset.get('status') or '').lower() not in {'failed','rejected','media_deleted'}
            and asset.get('sha256')==first.get(sha_key) and bool(first.get(sha_key)))
    reviews=[dict(row) for row in db.execute('SELECT * FROM reviews WHERE task_id=? AND asset_id IN (?,?)',
        (task_id,person['id'],first['composition_asset_id']))]
    audits=[dict(row) for row in db.execute('SELECT * FROM audit_logs WHERE task_id=? AND entity_id IN (?,?)',
        (task_id,binding['manual_review_id'],binding['first_review_id']))]
    contract._approved_review({'reviews':reviews,'audits':audits},task_id,binding['manual_review_id'],person['id'])
    contract._approved_review({'reviews':reviews,'audits':audits},task_id,binding['first_review_id'],first['composition_asset_id'])
    batch=db.execute('SELECT status FROM production_batches WHERE id=?',(binding['batch_id'],)).fetchone()
    require(batch and batch['status'] in {'COMPLETED','COMPLETED_WITH_ERRORS'})
    require(not db.execute("SELECT 1 FROM production_batches b WHERE upper(status) IN ('PAUSED','CANCELLED','CANCELED','QUEUED','RUNNING') AND EXISTS(SELECT 1 FROM json_each(b.task_ids) WHERE value=?) LIMIT 1",(task_id,)).fetchone())
    prompt=db.execute('SELECT task_id,status,ordinal FROM prompts WHERE id=?',(binding['prompt_id'],)).fetchone()
    require(prompt and prompt['task_id']==task_id and prompt['status']=='READY' and prompt['ordinal']==9)
    original=db.execute('SELECT task_id,stage,provider,status,error_code FROM processing_runs WHERE id=?',(binding['run_id'],)).fetchone()
    require(original and original['task_id']==task_id and original['stage']=='background'
        and original['provider']=='BackgroundRPAAdapter' and original['status'] in {'failed','waiting_review'}
        and original['error_code']=='UNKNOWN_EXTERNAL_REQUEST')
    require(not db.execute("SELECT 1 FROM processing_runs WHERE task_id=? AND id<>? AND (lower(status) IN ('queued','running','verifying','unknown','outcome_unknown') OR upper(coalesce(error_code,'')) LIKE '%UNKNOWN%') LIMIT 1",
        (task_id,binding['run_id'])).fetchone())


def _approved_existing_capture_permission(request_path):
    path=Path(request_path)
    if path.is_symlink() or not path.is_file():raise ValueError('EXISTING_IMAGE_ADOPTION_REQUEST_INVALID')
    request=json.loads(path.read_text());storage=rpa_storage_root().parent
    expected=storage/'rpa/existing_image_adoptions'/request['task_id']/request['execution_id']/'background_image_request.json'
    if (path.resolve()!=expected.resolve() or not path.resolve().is_relative_to(storage/'rpa/existing_image_adoptions')
            or not re.fullmatch(r'[a-f0-9]{32}',request['execution_id'])
            or any(p.is_symlink() for p in (expected.parent,expected.parent.parent,expected.parent.parent.parent))
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',request['task_id'])
            or request['action']!=APPROVED_EXISTING_ACTION):raise ValueError('EXISTING_IMAGE_ADOPTION_REQUEST_INVALID')
    database = rpa_database_path()
    if database.is_symlink():raise ValueError('EXISTING_IMAGE_ADOPTION_DATABASE_INVALID')
    contract=_existing_adoption_contract()
    with sqlite3.connect(database.resolve().as_uri()+'?mode=ro',uri=True,timeout=3) as db:
        db.row_factory=sqlite3.Row;db.execute('BEGIN')
        row=db.execute("SELECT status,execution_mode,current_stage,json_extract(context,'$.production.current_person_asset_id') person,json_extract(context,'$.production.existing_background_adoption') adoption,json_extract(context,'$.production.manual_person_review') manual,json_extract(context,'$.production.first_composition') first,json_extract(context,'$.production.requested_action') requested_action FROM tasks WHERE id=?",(request['task_id'],)).fetchone()
        if (not row or row['status'] in {'PAUSED','CANCELLED','CANCELED','STOPPED','REJECTED','QUARANTINED','SKIPPED'}
                or row['execution_mode']!='integration' or row['current_stage']!='background'
                or row['requested_action'] in {'pause','cancel','stop'}):
            raise ValueError('EXISTING_IMAGE_ADOPTION_TASK_CHANGED')
        intent=json.loads(row['adoption'] or '{}');binding=intent.get('binding') or {}
        if (intent.get('status')!='PENDING_CAPTURE' or intent.get('decision')!='ADOPT_EXISTING_IMAGE'
                or intent.get('authority')!='EXPLICIT_USER_CHOICE' or intent.get('confirmation_id')!=request.get('confirmation_id')
                or Path(intent.get('export_request_path','')).resolve()!=path.resolve()
                or row['person']!=binding.get('person_asset_id') or request.get('binding')!=binding
                or approved_existing_image_identity(binding)!=request.get('identity')):
            raise ValueError('EXISTING_IMAGE_ADOPTION_PERMISSION_CHANGED')
        _approved_existing_capture_business_state(db,request['task_id'],binding,json.loads(row['manual'] or '{}'),
            json.loads(row['first'] or '{}'),contract)
    contract.validate_capture_permission(path,path.parent/'approved_existing_image_permit.json',binding)
    return path.resolve(),request,binding


def _next_approved_existing_image_capture(queue):
    for ticket_path in sorted(queue.glob('*.json')):
        if ticket_path.name.endswith('.claim.json') or ticket_path.is_symlink():continue
        ticket=json.loads(ticket_path.read_text())
        if ticket.get('action')!=APPROVED_EXISTING_ACTION:continue
        execution=ticket.get('execution_id','')
        if not re.fullmatch(r'[a-f0-9]{32}',execution) or ticket_path.stem!=execution:
            raise ValueError('EXISTING_IMAGE_ADOPTION_TICKET_CHANGED')
        # Consumed tickets remain immutable history even after their DB intent
        # leaves PENDING_CAPTURE. Never revalidate/reclaim them on later polls.
        if (queue/(execution+'.claim.json')).exists():continue
        path,request,_=_approved_existing_capture_permission(ticket['request_path'])
        if (ticket_path.stem!=request['execution_id'] or any(ticket.get(k)!=request.get(k)
                for k in ('identity','execution_id','confirmation_id','task_id','prompt_id'))):
            raise ValueError('EXISTING_IMAGE_ADOPTION_TICKET_CHANGED')
        claim_path=queue/(request['execution_id']+'.claim.json')
        if claim_path.exists() or Path(request['response_path']).exists():continue
        claim={'schema':'factory.approved-existing-image-claim.v1','action':APPROVED_EXISTING_ACTION,
            **{k:request[k] for k in ('identity','execution_id','confirmation_id','task_id','prompt_id')},
            'request_path':str(path),'request_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
            'permit_path':str(path.parent/'approved_existing_image_permit.json'),
            'permit_sha256':hashlib.sha256((path.parent/'approved_existing_image_permit.json').read_bytes()).hexdigest(),
            'claimed_at':time.time(),'paid_requests':0}
        try:
            fd=os.open(claim_path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        except FileExistsError:continue
        with os.fdopen(fd,'w',encoding='utf-8') as handle:json.dump(claim,handle,ensure_ascii=False,sort_keys=True)
        return str(path)
    return None


def run_approved_existing_image_capture(request_path):
    path,request,binding=_approved_existing_capture_permission(request_path)
    directory=path.parent;response_path=directory/'rpa_response.json'
    if response_path.exists():return json.loads(response_path.read_text())
    claim_path=rpa_storage_root()/'rpa_queue'/(request['execution_id']+'.claim.json')
    if claim_path.is_symlink() or not claim_path.is_file():raise ValueError('EXISTING_IMAGE_ADOPTION_NOT_CLAIMED')
    claim=json.loads(claim_path.read_text())
    permit_path=directory/'approved_existing_image_permit.json'
    request_sha=hashlib.sha256(path.read_bytes()).hexdigest()
    permit_sha=hashlib.sha256(permit_path.read_bytes()).hexdigest()
    if (claim.get('action')!=APPROVED_EXISTING_ACTION or type(claim.get('paid_requests')) is not int or claim['paid_requests']!=0
            or claim.get('request_sha256')!=request_sha or claim.get('permit_sha256')!=permit_sha
            or Path(claim.get('permit_path','')).resolve()!=permit_path
            or Path(claim.get('request_path','')).resolve()!=path
            or any(claim.get(k)!=request[k] for k in ('identity','execution_id','confirmation_id','task_id','prompt_id'))):
        raise ValueError('EXISTING_IMAGE_ADOPTION_CLAIM_CHANGED')
    response={'schema':'factory.approved-existing-image-export.v1','status':'UNKNOWN','action':APPROVED_EXISTING_ACTION,
        **{k:request[k] for k in ('identity','execution_id','confirmation_id','task_id','prompt_id',
            'original_execution_id','original_prompt_turn_key','adopted_turn_key','instruction_sha256')},
        'conversation_url':request['chatgpt_url'],'claim_path':str(claim_path),
        'request_path':str(path),'request_sha256':request_sha,'permit_path':str(permit_path),'permit_sha256':permit_sha,
        'original_request_path':request.get('original_request_path'),
        'original_request_sha256':request.get('original_request_sha256'),
        'claim_sha256':hashlib.sha256(claim_path.read_bytes()).hexdigest(),'paid_requests':0,
        'capture_policy':APPROVED_EXISTING_POLICY,'capture_handler_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    try:
        if not _configured_probe_conversation(request['chatgpt_url']):raise ValueError('EXISTING_IMAGE_ADOPTION_FIXED_CHAT_CHANGED')
        import xbot
        page=xbot.web.get(url=request['chatgpt_url'],mode='chrome',use_wildcard=False,open_page=False,load_timeout=0,silent_running=True)
        if page.get_url().rstrip('/')!=request['chatgpt_url'].rstrip('/'):raise ValueError('EXISTING_IMAGE_ADOPTION_FIXED_CHAT_CHANGED')
        before=json.loads(page.execute_javascript(BIND_APPROVED_EXISTING_IMAGE,argument=json.dumps(request,ensure_ascii=False)))
        if before.get('status')!='READY':raise ValueError('EXISTING_IMAGE_ADOPTION_TURN_UNCONFIRMED')
        exported=json.loads(page.execute_javascript(EXPORT_APPROVED_EXISTING_IMAGE,argument=json.dumps({'request':request,'evidence':before},ensure_ascii=False)))
        after=json.loads(page.execute_javascript(BIND_APPROVED_EXISTING_IMAGE,argument=json.dumps(request,ensure_ascii=False)))
        if (exported.get('status')!='READY' or exported.get('before')!=before or exported.get('after')!=before or after!=before
                or exported.get('src')!=before['adopted']['src'] or exported.get('width')!=before['adopted']['width']
                or exported.get('height')!=before['adopted']['height'] or not str(exported.get('data','')).startswith('data:image/png;base64,')):
            raise ValueError('EXISTING_IMAGE_ADOPTION_EXPORT_CHANGED')
        pixels=base64.b64decode(exported['data'].partition(',')[2],validate=True)
        if (len(pixels)>32*1024*1024 or pixels[:8]!=b'\x89PNG\r\n\x1a\n'
                or pixels[12:16]!=b'IHDR' or int.from_bytes(pixels[16:20],'big')!=exported['width']
                or int.from_bytes(pixels[20:24],'big')!=exported['height']):
            raise ValueError('EXISTING_IMAGE_ADOPTION_PNG_INVALID')
        _approved_existing_capture_permission(path)  # Cancellation/current-version gate before publishing.
        if (hashlib.sha256(path.read_bytes()).hexdigest()!=request_sha
                or hashlib.sha256(permit_path.read_bytes()).hexdigest()!=permit_sha):
            raise ValueError('EXISTING_IMAGE_ADOPTION_PERMISSION_BYTES_CHANGED')
        def write(name,value):
            target=directory/name
            with target.open('x',encoding='utf-8') as handle:json.dump(value,handle,ensure_ascii=False,sort_keys=True)
            return str(target),hashlib.sha256(target.read_bytes()).hexdigest()
        image=directory/'adopted_background.png'
        with image.open('xb') as handle:handle.write(pixels)
        original_path,original_sha=write('original_evidence.json',{'schema':'factory.original-quota-observation.v1',
            'conversation_url':request['chatgpt_url'],'turn':before['original']})
        dom_path,dom_sha=write('dom_evidence.json',{'schema':'factory.approved-existing-image-dom.v1','before':before,'after':after})
        response.update(status='READY',image=str(image),image_sha256=hashlib.sha256(pixels).hexdigest(),
            export_width=exported['width'],export_height=exported['height'],resized=False,
            source_scope='SAME_EXPLICIT_TURN_PAIR',author_role='UNVERIFIED',
            original_evidence_path=original_path,original_evidence_sha256=original_sha,
            dom_evidence_path=dom_path,dom_evidence_sha256=dom_sha)
    except Exception as exc:
        response.update(error_code='EXISTING_IMAGE_CAPTURE_UNCONFIRMED',error=type(exc).__name__+': '+str(exc)[:1000])
    with response_path.open('x',encoding='utf-8') as handle:json.dump(response,handle,ensure_ascii=False,sort_keys=True)
    return response


def _approved_history_retry_module():
    path = Path(__file__).with_name('approved_history_retry.py')
    spec = importlib.util.spec_from_file_location('factory_approved_history_retry', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _approved_history_retry(request_path, request):
    try:
        return _approved_history_retry_module().authorized_before_send(rpa_storage_root().parent, request_path, request)
    except (OSError, ValueError, KeyError, TypeError):
        return False


LATE_DOWNLOAD_PROOF_KEYS = ('identity', 'execution_id', 'prompt_turn_key', 'request_sha256',
    'submit_receipt_sha256', 'presubmit_checkpoint_sha256', 'source_response_sha256',
    'original_claim_sha256', 'download_claim_sha256', 'reservation_key',
    'reservation_authorization_id', 'reservation_ledger_sha256')

ACK_FRAME_CLAIM_SUFFIX = '.download-recovery-ack-frame.claim.json'
ACK_REBIND_CLAIM_SUFFIX = '.download-recovery-ack-rebind.claim.json'


def browser_frame_error(message):
    return bool(re.match(
        r'Message:executeFunc\s*:\s*runtime error occured\. tabId \d+ frameId 0, '
        r'error message: Frame with ID 0 is showing error page(?:\s|$)', str(message)))


def _ack_frame_origin(response, request):
    return (response.get('status') == 'failed'
            and browser_frame_error(response.get('error'))
            and response.get('recovery') is None
            and response.get('conversation_url','').rstrip('/') == request['chatgpt_url'].rstrip('/'))


def late_submitted_download_proof(request_path, request):
    """Read-only proof of a late image for one already acknowledged request.

    A missing early generated-image receipt is expected here. The original
    timeout, failed automatic download, ACK, claim and paid reservation remain
    immutable. This proves permission to look up an image, never to send again.
    """
    try:
        request_path = Path(request_path)
        directory = request_path.parent
        storage = rpa_storage_root().parent
        if (request_path.is_symlink() or request.get('action') != 'generate'
                or not request_path.resolve().is_relative_to(storage/'rpa/backgrounds')
                or directory.name not in {f'BG{n:02d}' for n in range(1,21)}
                or Path(request.get('response_path','')).resolve() != directory/'rpa_response.json'
                or Path(request.get('download_dir','')).resolve() != directory):
            return None
        def read(path):
            if path.is_symlink() or not path.is_file():
                raise ValueError('late download evidence unavailable')
            raw = path.read_bytes()
            return json.loads(raw), hashlib.sha256(raw).hexdigest()
        response, response_sha = read(directory/'rpa_response.json')
        archive_path = directory/('rpa_response_'+request['execution_id']+'_download_control_failed.json')
        direct_frame = _ack_frame_origin(response, request)
        if direct_frame and not archive_path.exists() and not archive_path.is_symlink():
            archive, archive_sha = response, response_sha
        else:
            archive, archive_sha = read(archive_path)
        ack_frame = _ack_frame_origin(archive, request)
        receipt, receipt_sha = read(directory/'rpa_submit_receipt.json')
        checkpoint, checkpoint_sha = read(directory/'rpa_presubmit_checkpoint.json')
        ui, _ = read(directory/'rpa_ui_state.json')
        conversation = request['chatgpt_url'].rstrip('/')
        records = (response, archive, receipt, checkpoint)
        if (any(any(row.get(k) != request.get(k) for k in ('identity','execution_id')) for row in records)
                or ui.get('identity') != request['identity'] or ui.get('execution_id') not in {None,request['execution_id']}
                or archive.get('status') != 'failed'
                or not (ack_frame or str(archive.get('error','')).startswith(IMAGE_TIMEOUT))
                or (direct_frame and (not ack_frame or response_sha != archive_sha))
                or (not direct_frame and (response.get('recovery') != 'download_only' or response.get('paid_requests') != 0))
                or receipt.get('status') != 'acknowledged'
                or receipt.get('conversation_url','').rstrip('/') != conversation
                or ui.get('status') not in {'submitted','image_verified','download_started'}
                or ui.get('conversation_url','').rstrip('/') != conversation
                or checkpoint.get('status') != 'verified_not_submitted' or checkpoint.get('instruction_count') != 0
                or checkpoint.get('url','').rstrip('/') != conversation):
            return None
        baseline, prompt_turn = receipt.get('baseline_turn_keys'), receipt.get('prompt_turn_key')
        if (not isinstance(baseline,list) or any(not isinstance(x,str) or not x for x in baseline)
                or len(baseline) != len(set(baseline)) or not isinstance(prompt_turn,str) or not prompt_turn
                or prompt_turn in baseline or checkpoint.get('turn_keys') != baseline):
            return None
        completed = response.get('status') == 'completed'
        if not completed and not direct_frame and (response.get('status') != 'failed'
                or not ack_frame and not str(response.get('error','')).startswith((IDENTITY_UNCONFIRMED, GALLERY_LOAD_PENDING))):
            return None
        queue = rpa_storage_root()/'rpa_queue'
        claim_shas = []
        suffixes = ('.json','.claim.json') if ack_frame else ('.json','.claim.json','.download-recovery.claim.json')
        for suffix in suffixes:
            claim, sha = read(queue/(request['execution_id']+suffix))
            if (any(claim.get(k) != request.get(k) for k in ('identity','execution_id'))
                    or Path(claim.get('request_path','')).resolve() != request_path.resolve()):
                return None
            if suffix == '.download-recovery.claim.json' and (claim.get('action') != 'resume_download_only'
                    or claim.get('paid_requests') != 0):
                return None
            claim_shas.append(sha)
        task_id = directory.parent.parent.name
        reservation_key = task_id+':'+directory.parent.name+':'+directory.name
        reservations = []
        for ledger_path in (storage/'external_budget').glob('*.json'):
            if ledger_path.name == 'active.json':
                continue
            ledger, ledger_sha = read(ledger_path)
            for row in ledger.get('requests',[]):
                if row.get('family') == 'background' and row.get('request_key') == reservation_key:
                    reservations.append((ledger, ledger_sha, row))
        if reservations:
            if (len(reservations) != 1 or reservations[0][2].get('status') != 'RESERVED'
                    or not reservations[0][0].get('authorization_id')):
                return None
            reservation_auth_id = reservations[0][0]['authorization_id']
            reservation_ledger_sha = reservations[0][1]
        else:
            active, active_sha = read(storage/'external_budget'/'active.json')
            limits = active.get('limits')
            if (active.get('status') != 'APPROVED'
                    or active.get('limit_policy') != 'UNLIMITED_USER_AUTHORIZED'
                    or not isinstance(active.get('id'), str) or not active.get('id')
                    or not isinstance(limits, dict) or 'background' not in limits
                    or limits.get('background') is not None):
                return None
            reservation_auth_id = active['id']
            reservation_ledger_sha = active_sha
        result = {'request_path':str(request_path.resolve()), 'identity':request['identity'],
            'execution_id':request['execution_id'], 'late_bound_image_recovery':True, 'lookup_only':True,
            'completed':completed, 'prompt_turn_key':prompt_turn, 'baseline_turn_keys':baseline,
            'request_sha256':hashlib.sha256(request_path.read_bytes()).hexdigest(),
            'submit_receipt_sha256':receipt_sha, 'presubmit_checkpoint_sha256':checkpoint_sha,
            'source_response_sha256':archive_sha, 'current_response_sha256':response_sha,
            'original_claim_sha256':claim_shas[1], 'download_claim_sha256':None if ack_frame else claim_shas[2],
            'reservation_key':reservation_key, 'reservation_authorization_id':reservation_auth_id,
            'reservation_ledger_sha256':reservation_ledger_sha}
        if ack_frame:
            result['acknowledged_browser_frame_error'] = True
            result['lookup_attempted'] = not direct_frame
            if not completed and not direct_frame:
                # An earlier exact-ACK lookup may have proved the browser assigned
                # a new persisted ID. Allow a single distinct read-only export.
                prior_claim, _ = read(queue/(request['execution_id']+ACK_FRAME_CLAIM_SUFFIX))
                diagnostic_name = Path(str(response.get('error','')).partition('只读诊断=')[2]).name
                if (str(response.get('error','')).startswith(IDENTITY_UNCONFIRMED+':')
                        and re.fullmatch(r'rpa_dom_diagnostic_\d+\.json',diagnostic_name)
                        and prior_claim.get('identity') == request['identity']
                        and prior_claim.get('execution_id') == request['execution_id']
                        and prior_claim.get('action') == 'resume_download_only'
                        and prior_claim.get('paid_requests') == 0
                        and prior_claim.get('handler_fingerprint') == response.get('handler_fingerprint')
                        and Path(prior_claim.get('request_path','')).resolve() == request_path.resolve()
                        and response.get('frame_recovery_claim_suffix') != ACK_REBIND_CLAIM_SUFFIX):
                    diagnostic, diagnostic_sha = read(directory/diagnostic_name)
                    turns = diagnostic.get('turns', [])
                    matches = [t for t in turns if t.get('prompt_matches') is True]
                    if (diagnostic.get('identity') == request['identity'] and diagnostic.get('execution_id') == request['execution_id']
                            and diagnostic.get('handler_fingerprint') == response.get('handler_fingerprint')
                            and diagnostic.get('paid_requests') == 0 and diagnostic.get('turn_count') == len(turns)
                            and len(matches)==1 and not any(t.get('turn_key')==prompt_turn for t in turns)
                            and matches[0].get('turn_key') and matches[0]['turn_key'] not in baseline
                            and 'generated-image-gallery' in matches[0].get('testids',[])):
                        result.update(lookup_attempted=False,reconnect_turn_key=matches[0]['turn_key'],
                                      reconnect_diagnostic_sha256=diagnostic_sha)
        generated_path = directory/'rpa_generated_image.json'
        if completed:
            generated, _ = read(generated_path)
            image = Path(response.get('image',''))
            if (any(generated.get(k) != request.get(k) for k in ('identity','execution_id'))
                    or generated.get('conversation_url','').rstrip('/') != conversation
                    or generated.get('prompt_matches') is not True or generated.get('prompt_count') != 1
                    or generated.get('count') != 1 or generated.get('candidate_count',1) != 1
                    or generated.get('selection_policy') not in {None,''}
                    or (generated.get('prompt_turn_key') != prompt_turn
                        and not (ack_frame and generated.get('rebound_from_prompt_turn_key') == prompt_turn
                            and generated.get('prompt_turn_key') == generated.get('turn_key')))
                    or not generated.get('turn_key')
                    or generated.get('turn_key') in baseline or not generated.get('src')
                    or response.get('generated_turn_key') != generated.get('turn_key')
                    or response.get('generated_src') != generated.get('src')
                    or response.get('conversation_url','').rstrip('/') != conversation
                    or image.is_symlink() or image.resolve().parent != directory or not image.is_file()
                    or hashlib.sha256(image.read_bytes()).hexdigest() != response.get('image_sha256')):
                return None
            permit, _ = read(directory/'one_click_download_repair.json')
            marker, _ = read(directory/'late_bound_download_intent.json')
            if (permit.get('action') != 'resume_download_only' or permit.get('paid_requests') != 0
                    or permit.get('late_bound_image_recovery') is not True
                    or marker.get('action') != 'resume_download_only' or marker.get('paid_requests') != 0
                    or any(permit.get(k) != result.get(k) or marker.get(k) != result.get(k) for k in LATE_DOWNLOAD_PROOF_KEYS)):
                return None
            claim_suffix = response.get('frame_recovery_claim_suffix') if ack_frame else '.download-recovery-'+str(permit.get('handler_fingerprint',''))+'.claim.json'
            if ack_frame and (claim_suffix not in {ACK_FRAME_CLAIM_SUFFIX,ACK_REBIND_CLAIM_SUFFIX}
                    or claim_suffix == ACK_REBIND_CLAIM_SUFFIX and (not permit.get('reconnect_turn_key')
                        or generated.get('prompt_turn_key') != permit['reconnect_turn_key'])):
                return None
            recovery_claim, _ = read(queue/(request['execution_id']+claim_suffix))
            if (any(recovery_claim.get(k) != request.get(k) for k in ('identity','execution_id'))
                    or Path(recovery_claim.get('request_path','')).resolve() != request_path.resolve()
                    or recovery_claim.get('handler_fingerprint') != permit.get('handler_fingerprint')
                    or response.get('handler_fingerprint') not in {permit.get('handler_fingerprint'), HANDLER_FINGERPRINT}
                    or recovery_claim.get('action') != 'resume_download_only' or recovery_claim.get('paid_requests') != 0
                    or recovery_claim.get('budget_reservation_reused') is not True):
                return None
            result.update(image_sha256=response['image_sha256'], response_sha256=response_sha)
        elif generated_path.exists() or any((directory/name).exists() for name in ('background.png','chatgpt_background.png')):
            return None
        return result
    except (OSError,ValueError,KeyError,TypeError):
        return None


def download_repair_permitted(directory, request, *, expected_action=None):
    path = directory / "one_click_download_repair.json"
    if not path.is_file():
        return False
    permit = json.loads(path.read_text())
    if not (permit.get("identity") == request["identity"]
            and permit.get("execution_id") == request["execution_id"]
            and permit.get("handler_fingerprint") == HANDLER_FINGERPRINT
            and permit.get("action") in {"resume_download_only", "resume_send_only", "resume_before_submit"} and permit.get("paid_requests") == 0):
        return False
    if permit.get('approved_history_retry_id') and not _approved_history_retry(directory/'background_image_request.json', request):
        return False
    if expected_action is not None and permit.get('action') != expected_action:
        return False
    late_proof = late_submitted_download_proof(directory/'background_image_request.json', request)
    marker_path=directory/'late_bound_download_intent.json'
    if permit.get('late_bound_image_recovery') or late_proof or marker_path.exists():
        if marker_path.is_symlink() or not marker_path.is_file():
            return False
        marker=json.loads(marker_path.read_text())
        return bool(permit.get('late_bound_image_recovery') is True and permit.get('action') == 'resume_download_only'
                    and late_proof and marker.get('action')=='resume_download_only' and marker.get('paid_requests')==0
                    and all(permit.get(k) == late_proof.get(k) and marker.get(k) == late_proof.get(k)
                            for k in LATE_DOWNLOAD_PROOF_KEYS))
    if permit.get('action') == 'resume_before_submit':
        try:
            return (permit.get('source_handler_fingerprint') == SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER
                    and permit.get('source_response_sha256') == hashlib.sha256((directory/'rpa_response.json').read_bytes()).hexdigest())
        except OSError:
            return False
    return True


GALLERY_RELOAD_POLICY = 'same-ack-gallery-readonly-load-v1'


def _bound_gallery_unloaded(evidence, late):
    """An unloaded exact ACK gallery is different from an ambiguous image."""
    return bool(late and evidence.get('prompt_matches') is True
        and evidence.get('prompt_count') == 1 and evidence.get('count') == 0
        and evidence.get('candidate_count') == 0 and evidence.get('gallery_count') == 1
        and evidence.get('image_node_count') in {0, 1}
        and evidence.get('load_state') in {'GALLERY_PLACEHOLDER', 'IMAGE_LOADING'}
        and evidence.get('prompt_turn_key') == late.get('prompt_turn_key')
        and evidence.get('turn_key') and evidence.get('turn_key') not in late.get('baseline_turn_keys', [])
        and evidence.get('viewer_open') is False)


def _recover_late_gallery_load(page, legacy, request_path, request, evidence, late, *, wait_seconds=90):
    """One durable GET-only reload of an already acknowledged original result.

    Called only after the ordinary download wait observed the exact gallery
    without a usable image. The stable marker consumes navigation before it
    happens, including across handler upgrades or a crash. It never authorizes
    submission, a new reservation, a different turn, or a weaker image binding.
    """
    if not _bound_gallery_unloaded(evidence, late):
        return evidence
    path = Path(request_path)
    bound_request = {**request, 'expected_prompt_turn_key':late['prompt_turn_key']}
    wanted = legacy.fixed_chat_url(request['chatgpt_url'])
    keys = (*LATE_DOWNLOAD_PROOF_KEYS, 'request_path', 'baseline_turn_keys')

    def verify_permission():
        current = late_submitted_download_proof(path, request)
        if (not current or any(current.get(k) != late.get(k) for k in keys)
                or not download_repair_permitted(path.parent, request, expected_action='resume_download_only')):
            raise RuntimeError(IDENTITY_UNCONFIRMED + ': 原图片加载恢复许可或提交凭据变化')
        legacy.check_conversation(page, request)
        if legacy.fixed_chat_url(page.get_url()) != wanted:
            raise RuntimeError(IDENTITY_UNCONFIRMED + ': 原图片加载恢复地址变化')

    verify_permission()
    snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
    try:
        _business_page_guard(page, legacy, snapshot)
    except RuntimeError as exc:
        # Reloading an existing result may recover a page network/load alert;
        # login, usage and human verification blockers remain hard holds.
        if not str(exc).startswith('chatgpt_page_error:'):
            raise
    editors = snapshot.get('editors') or []
    labels = {str(b.get(key,'')).strip().casefold() for b in snapshot.get('buttons',[])
              for key in ('text','label')}
    if (len(editors) != 1 or not _confirmed_composer(editors[0]) or editors[0].get('disabled')
            or _real_draft_text(editors[0].get('input_text', ''))
            or any(label == '停止' or any(token in label for token in
                ('stop generating','stop streaming','停止生成','停止流式','停止回答')) for label in labels)):
        raise RuntimeError(GALLERY_LOAD_PENDING + ': 保留草稿或活动生成，未重新加载或发送')
    # Rebind immediately before consuming the one reload, so a changed image,
    # duplicate prompt or another turn cannot be refreshed by stale evidence.
    before = json.loads(page.execute_javascript(BIND_IMAGE, argument=json.dumps(bound_request,ensure_ascii=False)))
    if not _bound_gallery_unloaded(before, late):
        return before
    marker = path.parent/'gallery_load_recovery_once.json'
    binding = {k:late[k] for k in LATE_DOWNLOAD_PROOF_KEYS}
    intent = {**binding, 'request_path':str(path.resolve()), 'conversation_url':wanted,
        'policy':GALLERY_RELOAD_POLICY, 'handler_fingerprint':HANDLER_FINGERPRINT,
        'action':'reload_original_conversation_readonly', 'status':'NAVIGATION_INTENT_CONSUMED',
        'paid_requests':0, 'new_external_submissions':0, 'max_navigations':1,
        'load_state_before':before['load_state'], 'consumed_at':time.time()}
    verify_permission()
    try:
        descriptor = os.open(marker, os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0), 0o600)
    except FileExistsError:
        # A crash after intent consumption is not permission for another GET.
        # A later genuine loaded result still follows the normal export path.
        raise RuntimeError(GALLERY_LOAD_PENDING + ': 原票据只读加载恢复已领取；未再次刷新或发送')
    with os.fdopen(descriptor,'w',encoding='utf-8') as handle:
        json.dump(intent,handle,ensure_ascii=False,sort_keys=True)
        handle.flush();os.fsync(handle.fileno())
    _retry_fsync_directory(path.parent)
    outcome = {**binding,'policy':GALLERY_RELOAD_POLICY,'paid_requests':0,'new_external_submissions':0,
        'handler_fingerprint':HANDLER_FINGERPRINT,'status':'WAITING','navigation_attempted':False}
    try:
        verify_permission()
        outcome['navigation_attempted'] = True
        page.navigate(wanted,load_timeout=0)
        deadline = time.monotonic()+min(90,max(0,float(wait_seconds)))
        while True:
            verify_permission()
            snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
            _business_page_guard(page,legacy,snapshot)
            after = json.loads(page.execute_javascript(BIND_IMAGE,argument=json.dumps(bound_request,ensure_ascii=False)))
            outcome.update(load_state_after=after.get('load_state'),prompt_count=after.get('prompt_count'),
                prompt_turn_key=after.get('prompt_turn_key'),image_turn_key=after.get('turn_key'),
                candidate_count=after.get('candidate_count'))
            if (after.get('prompt_count',0)>1 or after.get('candidate_count',0)>1
                    or after.get('count',0)>1 or after.get('prompt_matches') and
                    (after.get('prompt_turn_key')!=late['prompt_turn_key'] or after.get('turn_key') in late['baseline_turn_keys'])):
                raise RuntimeError(IDENTITY_UNCONFIRMED + ': 重新读取后原消息或图片归属不唯一')
            if after.get('prompt_matches') and after.get('count')==1:
                outcome['status']='READY'
                return after
            if time.monotonic()>=deadline:
                raise RuntimeError(GALLERY_LOAD_PENDING + ': 原请求图片仍在加载；保留回执，不重新生成')
            time.sleep(min(1,max(0,deadline-time.monotonic())))
    except Exception as exc:
        outcome.update(status='UNCONFIRMED',error=str(exc)[:600])
        raise
    finally:
        outcome['inspected_at']=time.time()
        outcome_path=path.parent/('gallery_load_recovery_outcome_'+str(time.time_ns())+'.json')
        with outcome_path.open('x',encoding='utf-8') as handle:
            json.dump(outcome,handle,ensure_ascii=False,sort_keys=True)


def multiple_image_recovery_permitted(directory, request):
    """Allow one-click download-only selection from this exact submitted turn."""
    try:
        permit = json.loads((directory / 'one_click_download_repair.json').read_text())
        # f0a83882e7ac / 5ac47ab7932e / 3a5fd0be0529 / 2907eb98a411 are prior handler fingerprints
        # that may still be cached in a running Factory server when issuing a permit.
        accepted_fingerprints = {HANDLER_FINGERPRINT, 'f0a83882e7ac', '5ac47ab7932e', '3a5fd0be0529', '2907eb98a411'}
        valid = (permit.get('identity') == request['identity']
            and permit.get('execution_id') == request['execution_id']
            and permit.get('handler_fingerprint') in accepted_fingerprints
            and permit.get('action') == 'resume_download_only'
            and permit.get('paid_requests') == 0
            and permit.get('selection_policy') == 'first_ordered_candidate')
        return valid and (not permit.get('approved_history_retry_id')
            or _approved_history_retry(directory/'background_image_request.json', request))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def completed_multiple_image_recovery(request_path, request):
    """Prove the exact first image from an acknowledged multi-image turn was downloaded."""
    try:
        directory = Path(request_path).parent
        if not multiple_image_recovery_permitted(directory, request):
            return False
        response = json.loads((directory / 'rpa_response.json').read_text())
        permit = json.loads((directory / 'one_click_download_repair.json').read_text())
        ui = json.loads((directory / 'rpa_ui_state.json').read_text())
        receipt = json.loads((directory / 'rpa_submit_receipt.json').read_text())
        checkpoint = json.loads((directory / 'rpa_presubmit_checkpoint.json').read_text())
        generated = json.loads((directory / 'rpa_generated_image.json').read_text())
        baseline = receipt.get('baseline_turn_keys')
        prompt_turn = receipt.get('prompt_turn_key')
        conversation = request.get('chatgpt_url', '').rstrip('/')
        records = (response, receipt, checkpoint, generated)
        if (request.get('action') != 'generate'
                or any(any(value.get(k) != request.get(k) for k in ('identity', 'execution_id')) for value in records)
                or ui.get('identity') != request.get('identity')
                or ui.get('execution_id') != request.get('execution_id')
                or response.get('status') != 'completed'
                or response.get('recovery') != 'download_only'
                or response.get('paid_requests') != 0
                or response.get('handler_fingerprint') not in {permit.get('handler_fingerprint'), HANDLER_FINGERPRINT}
                or response.get('conversation_url', '').rstrip('/') != conversation
                or receipt.get('status') != 'acknowledged'
                or receipt.get('conversation_url', '').rstrip('/') != conversation
                or not isinstance(baseline, list) or not prompt_turn or prompt_turn in baseline
                or generated.get('conversation_url', '').rstrip('/') != conversation
                or generated.get('prompt_matches') is not True
                or generated.get('prompt_count') != 1 or generated.get('count') != 1
                or generated.get('paid_requests') != 0
                or generated.get('selection_policy') not in {'first_ordered_candidate', None}
                or generated.get('turn_key') != prompt_turn
                or generated.get('prompt_turn_key') != prompt_turn
                or response.get('generated_turn_key') != prompt_turn
                or response.get('generated_src') != generated.get('src')
                or ui.get('status') != 'image_verified'
                or ui.get('conversation_url', '').rstrip('/') != conversation
                or ui.get('target_path') != str(directory / 'chatgpt_background.png')
                or checkpoint.get('url', '').rstrip('/') != conversation
                or checkpoint.get('status') != 'verified_not_submitted'
                or checkpoint.get('instruction_count') != 0):
            return False
        for suffix in ('.json', '.claim.json'):
            ticket_path = rpa_storage_root() / 'rpa_queue' / (request['execution_id'] + suffix)
            if ticket_path.is_symlink() or not ticket_path.is_file():
                return False
            ticket = json.loads(ticket_path.read_text())
            if (ticket.get('identity') != request['identity']
                    or ticket.get('execution_id') != request['execution_id']
                    or Path(ticket.get('request_path', '')).resolve() != Path(request_path).resolve()):
                return False
        image_path = directory / 'chatgpt_background.png'
        if (image_path.is_symlink() or not image_path.is_file()
                or Path(response.get('image', '')).resolve() != image_path.resolve()
                or not re.fullmatch(r'[a-f0-9]{64}', str(response.get('image_sha256', '')))
                or hashlib.sha256(image_path.read_bytes()).hexdigest() != response['image_sha256']):
            return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def legacy_consumer():
    if hashlib.sha256(LEGACY_CONSUMER.read_bytes()).hexdigest() != LEGACY_SHA256:
        raise RuntimeError("FACTORY_RPA_LEGACY_CONSUMER_CHANGED")
    spec = importlib.util.spec_from_file_location("factory_readonly_legacy_chatgpt", LEGACY_CONSUMER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # Current ChatGPT renders conversation turns outside the main element.
    module.SNAPSHOT = module.SNAPSHOT.replace("main [data-turn-key]", "[data-turn-key]").replace("main img", "[data-turn-key] img").replace("document.querySelector('main')?.innerText", "document.body.innerText")
    module.SNAPSHOT = module.SNAPSHOT.replace("disabled:e.disabled,text:", "marker:e.getAttribute('data-video-auto-control'),disabled:e.disabled,text:").replace(
        "turn_keys:", "marked_controls:[...document.querySelectorAll('[data-video-auto-control]')].map(e=>({...attrs(e),visible:visible(e)})),turn_keys:")
    module.MARK_CONTROL = module.MARK_CONTROL.replace("matches[0].setAttribute", "document.querySelectorAll('[data-video-auto-control]').forEach(e=>{if(e.getAttribute('data-video-auto-control')===spec.marker)e.removeAttribute('data-video-auto-control');});\n    matches[0].setAttribute")
    module.NEW_IMAGE = module.NEW_IMAGE.replace("main [data-turn-key]", "[data-turn-key]")
    module.NEW_IMAGE = module.NEW_IMAGE.replace(
        "if(images.length===1) images[0].setAttribute('data-video-auto-image','background');\n    return JSON.stringify({count:images.length,src:images.length===1?images[0].currentSrc:null,turn_key:turnKey});",
        "document.querySelectorAll('[data-video-auto-image]').forEach(e=>e.removeAttribute('data-video-auto-image'));\n    if(images.length>=1) images[0].setAttribute('data-video-auto-image','background');\n    return JSON.stringify({count:images.length>=1?1:0,src:images.length>=1?images[0].currentSrc:null,turn_key:turnKey});",
    )
    return module


def rpa_database_path(factory_root=None):
    root = Path(factory_root or FACTORY_ROOT)
    launcher = root / "config/launcher.local.json"
    config = json.loads(launcher.read_text(encoding="utf-8")) if launcher.is_file() else {}
    value = config.get("database_path") or root.parent / ".runtime/factory.sqlite"
    path = Path(value).expanduser()
    return path if path.is_absolute() else root / path


def rpa_storage_root():
    launcher = FACTORY_ROOT / "config/launcher.local.json"
    if launcher.is_file():
        config = json.loads(launcher.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("FACTORY_RPA_LAUNCHER_CONFIG_INVALID")
        acceptance = config.get("environment", "acceptance" if os.name == "nt" else "production") == "acceptance"
        value = config.get("storage_root", "storage/windows-acceptance" if acceptance else "storage")
    else:
        value = os.environ.get("STORAGE_ROOT", str(RUNTIME_ROOT / "storage"))
    if not isinstance(value, str) or not value.strip():
        raise ValueError("FACTORY_RPA_STORAGE_ROOT_INVALID")
    storage = Path(value).expanduser()
    if not storage.is_absolute():
        storage = FACTORY_ROOT / storage
    return (storage / "rpa").resolve()


def read_request(request_path):
    if _explicit_retry_namespace(request_path) and Path(request_path).is_symlink():
        raise ValueError("EXPLICIT_RETRY_NAMESPACE_SYMLINK")
    path = Path(request_path).resolve()
    if not path.is_relative_to(rpa_storage_root()) or path.name != "background_image_request.json":
        raise ValueError("FACTORY_RPA_REQUEST_OUTSIDE_STORAGE")
    request = json.loads(path.read_text(encoding="utf-8"))
    if _explicit_retry_namespace(path) and request.get("action")!=APPROVED_RETRY_ACTION:
        raise ValueError("EXPLICIT_RETRY_NAMESPACE_DOWNGRADE")
    if (not re.fullmatch(r"[a-f0-9]{32}", request.get("execution_id", ""))
            or not re.fullmatch(r"[a-f0-9]{64}", request.get("identity", ""))
            or Path(request["response_path"]).resolve() != path.parent / "rpa_response.json"
            or Path(request["download_dir"]).resolve() != path.parent):
        raise ValueError("FACTORY_RPA_REQUEST_IDENTITY_INVALID")
    if request.get("action") == "generate":
        state = json.loads((path.parent / "background_image.json").read_text())
        identity = hashlib.sha256(json.dumps({"instruction": request["instruction"], "app_id": state["app_id"]},
                                             ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if (identity != request["identity"] or state.get("identity") != identity
                or state.get("execution_id") != request["execution_id"] or state.get("instruction") != request["instruction"]):
            raise ValueError("FACTORY_RPA_GENERATION_IDENTITY_CHANGED")
    return path, request


def submitted_window_image_failure(request_path, request):
    """A received prompt followed by the known legacy preview window error; download only."""
    try:
        d=request_path.parent
        response=json.loads((d/'rpa_response.json').read_text());ui=json.loads((d/'rpa_ui_state.json').read_text())
        receipt=json.loads((d/'rpa_submit_receipt.json').read_text());checkpoint=json.loads((d/'rpa_presubmit_checkpoint.json').read_text())
        if (response.get('status')=='failed' and response.get('recovery')=='download_only' and response.get('paid_requests')==0
            and str(response.get('error','')).startswith(('rpa_fixed_chat_required:',IDENTITY_UNCONFIRMED))):
            if any(response.get(k)!=request[k] for k in ['identity','execution_id']):return False
            archived=d/('rpa_response_'+request['execution_id']+'_download_control_failed.json')
            if archived.is_symlink() or not archived.is_file():return False
            response=json.loads(archived.read_text())
        if (request.get('action')!='generate' or response.get('status')!='failed'
            or response.get('handler_fingerprint')!='5c77b407c72b'
            or not str(response.get('error','')).replace('\r\n','\n').startswith('Message:未找到窗口\nCode:100,StackTrace:')
            or ui.get('status')!='submitted' or receipt.get('status')!='acknowledged'
            or not receipt.get('prompt_turn_key') or receipt['prompt_turn_key'] in receipt.get('baseline_turn_keys',[])
            or checkpoint.get('status')!='verified_not_submitted' or checkpoint.get('instruction_count')!=0):return False
        if any(any(v.get(k)!=request[k] for k in ['identity','execution_id']) for v in [response,receipt,checkpoint]) or ui.get('identity')!=request['identity']:return False
        if any(v.get(k,'').rstrip('/')!=request['chatgpt_url'].rstrip('/') for v,k in [(response,'conversation_url'),(receipt,'conversation_url'),(ui,'conversation_url'),(checkpoint,'url')]):return False
        for suffix in ['.json','.claim.json']:
            ticket=json.loads((rpa_storage_root()/'rpa_queue'/(request['execution_id']+suffix)).read_text())
            if any(ticket.get(k)!=request[k] for k in ['identity','execution_id']) or Path(ticket.get('request_path','')).resolve()!=request_path:return False
        return not (d/'chatgpt_background.png').exists()
    except (OSError,ValueError,KeyError,TypeError):return False


def submitted_multiple_image_failure(request_path, request):
    """Prove that one acknowledged exact-prompt turn is eligible for download-only recovery."""
    try:
        directory = request_path.parent
        response = json.loads((directory / 'rpa_response.json').read_text())
        ui = json.loads((directory / 'rpa_ui_state.json').read_text())
        receipt = json.loads((directory / 'rpa_submit_receipt.json').read_text())
        checkpoint = json.loads((directory / 'rpa_presubmit_checkpoint.json').read_text())
        baseline = receipt.get('baseline_turn_keys')
        prompt_turn = receipt.get('prompt_turn_key')
        if (request.get('action') != 'generate'
                or response.get('status') != 'failed'
                or not str(response.get('error', '')).startswith(MULTIPLE_IMAGES_ERROR)
                or any(value.get(k) != request.get(k) for value in (response, receipt, checkpoint)
                       for k in ('identity', 'execution_id'))
                or ui.get('identity') != request.get('identity')
                or ui.get('execution_id') not in {None, request.get('execution_id')}
                or ui.get('status') != 'submitted'
                or ui.get('conversation_url', '').rstrip('/') != request.get('chatgpt_url', '').rstrip('/')
                or receipt.get('status') != 'acknowledged'
                or receipt.get('conversation_url', '').rstrip('/') != request.get('chatgpt_url', '').rstrip('/')
                or checkpoint.get('url', '').rstrip('/') != request.get('chatgpt_url', '').rstrip('/')
                or checkpoint.get('status') != 'verified_not_submitted'
                or checkpoint.get('instruction_count') != 0
                or not isinstance(baseline, list) or not prompt_turn or prompt_turn in baseline):
            return False
        queue = rpa_storage_root() / 'rpa_queue'
        for suffix in ('.json', '.claim.json'):
            ticket_path = queue / (request['execution_id'] + suffix)
            if ticket_path.is_symlink() or not ticket_path.is_file():
                return False
            ticket = json.loads(ticket_path.read_text())
            if (ticket.get('identity') != request['identity'] or ticket.get('execution_id') != request['execution_id']
                    or Path(ticket.get('request_path', '')).resolve() != request_path):
                return False
        return (not any((directory / name).exists() for name in
                        ('rpa_generated_image.json', 'chatgpt_background.png', 'background.png'))
                and not any(directory.glob('chatgpt_background.*')))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def download_recovery(request_path, request):
    directory = request_path.parent
    response_path, ui_path = directory / "rpa_response.json", directory / "rpa_ui_state.json"
    if not response_path.is_file() or not ui_path.is_file() or request.get("action") != "generate":
        return False
    response, ui = json.loads(response_path.read_text()), json.loads(ui_path.read_text())
    if _ack_frame_origin(response, request) or (directory/'late_bound_download_intent.json').is_file() and (
            rpa_storage_root()/'rpa_queue'/(request['execution_id']+ACK_FRAME_CLAIM_SUFFIX)).is_file():
        frame = late_submitted_download_proof(request_path, request)
        if frame and frame.get('acknowledged_browser_frame_error'):
            permit = directory/'one_click_download_repair.json'
            return bool(not frame['lookup_attempted'] and not frame['completed']
                and download_repair_permitted(directory, request, expected_action='resume_download_only')
                and all(json.loads(permit.read_text()).get(k)==frame.get(k) for k in
                    ('current_response_sha256','reconnect_turn_key','reconnect_diagnostic_sha256')))
    if (rpa_storage_root()/'rpa_queue'/(request['execution_id']+ACK_FRAME_CLAIM_SUFFIX)).exists():
        return False  # The original acknowledged frame repair was already attempted.
    if submitted_window_image_failure(request_path,request):return True
    submitted = (response.get("identity") == request["identity"] and response.get("execution_id") == request["execution_id"]
        and response.get("status") == "failed"
        and ui.get("identity") == request["identity"]
        and (ui.get("status") in {"submitted", "image_verified"}
             or ui.get("status") == "download_started" and (
                 str(response.get("error", "")).startswith(DOWNLOAD_TIMEOUT)
                 or response.get("error") == FILE_DIALOG_ERROR
                    and ui.get("download_mode") == "Shadowbot.WebElement.download"
                    and ui.get("target_path") == str(directory / "chatgpt_background.png")))
        and ui.get("execution_id") in {None, request["execution_id"]}
        and ui.get("conversation_url", "").rstrip("/") == request["chatgpt_url"].rstrip("/"))
    if not submitted:
        return False
    queue = rpa_storage_root() / "rpa_queue"
    for suffix in (".json", ".claim.json"):
        path = queue / (request["execution_id"] + suffix)
        if not path.is_file():
            return False
        record = json.loads(path.read_text())
        if (record.get("identity") != request["identity"] or record.get("execution_id") != request["execution_id"]
                or Path(record.get("request_path", "")).resolve() != request_path):
            return False
    if str(response.get("error", "")).startswith((DOWNLOAD_NOT_READY, IMAGE_TIMEOUT)):
        return True
    if (str(response.get('error', '')).startswith(MULTIPLE_IMAGES_ERROR)
            and response.get('status') == 'failed' and ui.get('status') == 'submitted'
            and multiple_image_recovery_permitted(directory, request)):
        return True
    generated_path = directory / "rpa_generated_image.json"
    if (str(response.get("error", "")).startswith((IDENTITY_UNCONFIRMED, GALLERY_LOAD_PENDING, DOWNLOAD_TIMEOUT, FILE_DIALOG_ERROR))
            and generated_path.is_file() and response.get("recovery") in {None, "download_only"}
            and response.get("paid_requests", 0) == 0):
        generated = json.loads(generated_path.read_text())
        if (generated.get("identity") == request["identity"] and generated.get("execution_id") == request["execution_id"]
                and generated.get("conversation_url", "").rstrip("/") == request["chatgpt_url"].rstrip("/")
                and generated.get("prompt_matches") is True and generated.get("prompt_count") == 1
                and generated.get("count") == 1 and generated.get("turn_key") and generated.get("src")):
            return True
    if (not str(response.get("error", "")).startswith((IDENTITY_UNCONFIRMED, GALLERY_LOAD_PENDING))
            or response.get("recovery") != "download_only" or response.get("paid_requests") != 0):
        return False
    archive = directory / ("rpa_response_" + request["execution_id"] + "_download_control_failed.json")
    claims = [queue / (request["execution_id"] + suffix) for suffix in (".claim.json", ".download-recovery.claim.json")]
    if not archive.is_file() or not all(path.is_file() for path in claims):
        return False
    original = json.loads(archive.read_text())
    if (original.get("identity") != request["identity"] or original.get("execution_id") != request["execution_id"]
            or original.get("status") != "failed" or not str(original.get("error", "")).startswith((DOWNLOAD_NOT_READY, IMAGE_TIMEOUT))):
        return False
    for path in claims:
        claim = json.loads(path.read_text())
        if (claim.get("identity") != request["identity"] or claim.get("execution_id") != request["execution_id"]
                or Path(claim.get("request_path", "")).resolve() != request_path):
            return False
    recovery_claim = json.loads(claims[1].read_text())
    return recovery_claim.get("action") == "resume_download_only" and recovery_claim.get("paid_requests") == 0


def send_recovery(request_path, request):
    """Known selector failure or explicitly authorized SDK window failure."""
    if _approved_history_retry_module().window_retry_proof(rpa_storage_root().parent, request_path, request):
        return True
    d = request_path.parent
    try:
        response = json.loads((d/"rpa_response.json").read_text())
        ui = json.loads((d/"rpa_ui_state.json").read_text())
        checkpoint = json.loads((d/"rpa_presubmit_checkpoint.json").read_text())
        if (request.get("action") != "generate" or response.get("status") != "failed"
                or not str(response.get("error", "")).startswith("chatgpt_control_not_unique:send:0")
                or any((d/name).exists() for name in ("rpa_submit_receipt.json", "rpa_generated_image.json", "background.png", "chatgpt_background.png"))
                or ui.get("identity") != request["identity"] or ui.get("status") != "submitting"
                or checkpoint.get("status") != "verified_not_submitted" or checkpoint.get("instruction_count") != 0
                or not checkpoint.get("turn_keys")):
            return False
        for value in (response, checkpoint):
            if any(value.get(k) != request[k] for k in ("identity", "execution_id")):
                return False
        for value,key in ((response,"conversation_url"),(ui,"conversation_url"),(checkpoint,"url")):
            if value.get(key, "").rstrip("/") != request["chatgpt_url"].rstrip("/"):
                return False
        for suffix in (".json", ".claim.json"):
            ticket=json.loads((rpa_storage_root()/"rpa_queue"/(request["execution_id"]+suffix)).read_text())
            if any(ticket.get(k)!=request[k] for k in ("identity","execution_id")) or Path(ticket["request_path"]).resolve()!=request_path:
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def next_request(queue_dir):
    queue = Path(queue_dir).resolve()
    if not queue.is_relative_to(rpa_storage_root()):
        raise ValueError("FACTORY_RPA_QUEUE_OUTSIDE_STORAGE")
    approved_retry=_next_approved_background_retry(queue)
    if approved_retry:return approved_retry
    adopted=_next_approved_existing_image_capture(queue)
    if adopted:return adopted
    legacy = legacy_consumer()
    for ticket_path in sorted(queue.glob("*.json")):
        if ticket_path.name.endswith(".claim.json"):
            continue
        ticket = json.loads(ticket_path.read_text())
        raw_execution_id = str(ticket.get("execution_id", ""))
        raw_claim_path = queue / (raw_execution_id + ".claim.json") if raw_execution_id else None
        raw_request_path = Path(str(ticket.get("request_path", ""))) if ticket.get("request_path") else None
        if raw_claim_path is not None and raw_claim_path.is_file() and (
                raw_request_path is None or not raw_request_path.is_file()):
            continue
        try:
            request_path, request = read_request(ticket["request_path"])
        except FileNotFoundError:
            if raw_claim_path is not None and raw_claim_path.is_file():
                continue
            raise
        if request.get('action') in {APPROVED_EXISTING_ACTION,APPROVED_RETRY_ACTION}:
            continue
        claim_path = queue / (request["execution_id"] + ".claim.json")
        before_submit = presubmit_recovery(request_path, request)
        before_send = send_recovery(request_path, request)
        if before_send and not download_repair_permitted(request_path.parent, request, expected_action='resume_send_only'):
            continue
        if (before_submit and system_page_presubmit_recovery(request_path, request)
                and not download_repair_permitted(request_path.parent, request, expected_action='resume_before_submit')):
            continue
        if (ticket_path.stem != request["execution_id"] or ticket.get("identity") != request["identity"]
                or not claim_path.is_file() or not (before_send or before_submit or download_recovery(request_path, request))):
            continue
        if _request_background_skipped(request_path, request):
            continue
        claim = json.loads(claim_path.read_text())
        if any(claim.get(key) != ticket.get(key) for key in ("identity", "execution_id", "request_path")):
            raise ValueError("FACTORY_RPA_RECOVERY_CLAIM_MISMATCH")
        response = json.loads(Path(request["response_path"]).read_text())
        suffix = ".download-recovery.claim.json"
        if before_send:
            suffix = ".send-recovery-" + HANDLER_FINGERPRINT + ".claim.json"
        elif before_submit:
            if system_page_presubmit_recovery(request_path, request):
                if list(queue.glob(request['execution_id']+'.presubmit-recovery*.claim.json')):
                    continue  # An earlier handler may still own this exact ticket.
                # Stable name serializes all future handler versions for this ticket.
                suffix = ".presubmit-recovery.claim.json"
            else:
                suffix = ".presubmit-recovery-" + HANDLER_FINGERPRINT + ".claim.json"
        elif _ack_frame_origin(response, request) or (request_path.parent/'late_bound_download_intent.json').is_file() and (
                queue/(request['execution_id']+ACK_FRAME_CLAIM_SUFFIX)).is_file():
            # A stable claim allows only one read-only attempt across upgrades.
            suffix = ACK_FRAME_CLAIM_SUFFIX if _ack_frame_origin(response,request) else ACK_REBIND_CLAIM_SUFFIX
        elif submitted_window_image_failure(request_path,request) or str(response.get("error", "")).startswith((IDENTITY_UNCONFIRMED, GALLERY_LOAD_PENDING, DOWNLOAD_TIMEOUT, FILE_DIALOG_ERROR)):
            # A code update must not itself retry a failed production request.
            if not download_repair_permitted(request_path.parent, request, expected_action='resume_download_only'):
                continue
            suffix = ".download-recovery-" + HANDLER_FINGERPRINT + ".claim.json"
        recovery_path = queue / (request["execution_id"] + suffix)
        try:
            descriptor = os.open(recovery_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({**ticket, "action": "resume_send_only" if before_send else "resume_before_submit" if before_submit else "resume_download_only", "claimed_at": int(time.time()),
                       "handler_fingerprint": HANDLER_FINGERPRINT, "paid_requests": 0,
                       "budget_reservation_reused": True}, handle)
        print("[RPA RECOVERY] 继续同一未提交票据；先核实固定对话，无新增费用预留" if before_submit else
              "[RPA RECOVERY] 继续已提交请求的图片下载；不重新发送提示词", flush=True)
        return str(request_path)
    return legacy.next_request(str(queue))


def _request_background_skipped(request_path, request):
    if request.get('action') != 'generate':
        return False
    database = Path(rpa_database_path())
    if not database.is_file():
        return False
    last_error = None
    for attempt in range(5):
        try:
            # This module is loaded directly by Shadowbot, without Factory's
            # Python environment. A skipped claim is never delivered again.
            with sqlite3.connect(database.as_uri()+'?mode=ro',uri=True,timeout=15) as db:
                db.execute("PRAGMA busy_timeout = 15000")
                return db.execute("""
                    SELECT 1 FROM tasks t JOIN json_each(t.context,'$.production.background_skips') j
                    JOIN audit_logs a ON a.task_id=t.id AND a.entity_id=json_extract(j.value,'$.run_id')
                        AND a.action='production.background_ordinal_skipped'
                    WHERE t.id=? AND json_extract(j.value,'$.ticket.execution_id')=?
                        AND json_extract(j.value,'$.ticket.identity')=?
                        AND json_extract(j.value,'$.ticket.request_path')=? LIMIT 1
                    """,(request_path.parent.parent.parent.name,request['execution_id'],request['identity'],str(request_path))).fetchone() is not None
        except sqlite3.OperationalError as exc:
            last_error = exc
            if any(marker in str(exc).lower() for marker in ('locked', 'busy')) and attempt < 4:
                time.sleep(0.5 * (attempt + 1))
                continue
            raise RuntimeError('FACTORY_BACKGROUND_SKIP_LEDGER_UNAVAILABLE') from None
        except sqlite3.Error:
            # An existing SQLite ledger that cannot be read is unsafe to dispatch.
            raise RuntimeError('FACTORY_BACKGROUND_SKIP_LEDGER_UNAVAILABLE') from None
    if last_error is not None:
        raise RuntimeError('FACTORY_BACKGROUND_SKIP_LEDGER_UNAVAILABLE') from None
    return False


def _system_recovery_budget_valid(request_path, request):
    """Recheck approval and the unique original reservation, without reserving again."""
    try:
        permit=json.loads((request_path.parent/'one_click_download_repair.json').read_text())
        key=permit.get('reservation_key'); auth_id=permit.get('reservation_authorization_id')
        if not isinstance(key,str) or not auth_id or ':' not in key: return False
        task_id=key.partition(':')[0]
        directory=rpa_storage_root().parent/'external_budget'
        approved=json.loads((directory/'active.json').read_text())
        if approved.get('status')!='APPROVED' or approved.get('id')!=auth_id: return False
        if approved.get('scope')=='COLLECTOR_PRODUCT_AND_SEMANTIC_ANALYSIS_ONLY': return False
        scopes=approved.get('task_ids_by_family',{})
        if not isinstance(scopes,dict): return False
        tasks=scopes.get('background',approved.get('task_ids'))
        if tasks is not None and (not isinstance(tasks,list) or task_id not in tasks): return False
        limits=approved.get('limits',{})
        if not isinstance(limits,dict) or 'background' not in limits: return False
        limit=limits['background']
        if (limit is None and approved.get('limit_policy')!='UNLIMITED_USER_AUTHORIZED'
                or limit is not None and (type(limit) is not int or limit<0)): return False
        found=[]; used=0
        for ledger_path in directory.glob('*.json'):
            if ledger_path.name=='active.json': continue
            if ledger_path.is_symlink(): return False
            ledger=json.loads(ledger_path.read_text())
            if ledger.get('authorization_id')==auth_id:
                used += sum(row.get('family')=='background' for row in ledger.get('requests',[]))
            for row in ledger.get('requests',[]):
                if row.get('family')=='background' and row.get('request_key')==key:
                    found.append((ledger_path,ledger,row))
        return (len(found)==1 and (limit is None or used <= limit)
                and found[0][1].get('authorization_id')==auth_id
                and found[0][2].get('status')=='RESERVED'
                and hashlib.sha256(found[0][0].read_bytes()).hexdigest()==permit.get('reservation_ledger_sha256'))
    except (OSError,ValueError,TypeError,KeyError):
        return False


def _system_recovery_db_valid(request_path, request):
    """Read a consistent Factory SQLite snapshot before entering or sending text.

    A missing/invalid DB, changed queue/person review, or unresolved cloud
    request fails closed. This function never mutates the DB or dispatches work.
    """
    connection=None
    try:
        permit=json.loads((request_path.parent/'one_click_download_repair.json').read_text())
        task_id=str(permit.get('reservation_key','')).partition(':')[0]
        run_id=permit.get('recovery_run_id');queue_id=permit.get('recovery_queue_id');cursor=permit.get('recovery_cursor')
        if not task_id or not run_id or not queue_id or type(cursor) is not int:return False
        database=rpa_database_path()
        if database.is_symlink() or not database.is_file():return False
        database=database.resolve()
        if not database.is_relative_to(FACTORY_ROOT.parent.resolve()):return False
        connection=sqlite3.connect(database.as_uri()+'?mode=ro',uri=True,timeout=2)
        connection.execute('PRAGMA query_only=ON');version_before=connection.execute('PRAGMA data_version').fetchone()[0];connection.execute('BEGIN')
        task_rows=connection.execute('SELECT id,status,execution_mode,context FROM tasks').fetchall()
        tasks={row[0]:{'id':row[0],'status':row[1],'execution_mode':row[2],'context':json.loads(row[3] or '{}')} for row in task_rows}
        task=tasks.get(task_id)
        if not task or task['execution_mode']!='integration' or str(task['status']).upper() not in {'FAILED','WAITING_MANUAL','WAITING_REVIEW'}:return False
        contexts=[g for t in tasks.values() for g in t['context'].get('person_serial_queues',[]) if g.get('status')=='ACTIVE']
        if len(contexts)!=1:return False
        group=contexts[0];items=group.get('items',[])
        if (group.get('id')!=queue_id or group.get('cursor')!=cursor or not 0<=cursor<len(items)
                or items[cursor].get('task_id')!=task_id):return False
        item=items[cursor];production=task['context'].get('production',{});intent=production.get('system_background_recovery',{})
        if (intent.get('status')!='PENDING' or intent.get('run_id')!=run_id or intent.get('queue_id')!=queue_id
                or intent.get('cursor')!=cursor or intent.get('identity')!=request['identity']
                or intent.get('execution_id')!=request['execution_id'] or intent.get('prompt_id')!=permit.get('prompt_id')
                or intent.get('source_response_sha256')!=permit.get('source_response_sha256')
                or production.get('asset_family_deleted')):return False
        manual=production.get('manual_person_review',{})
        if (not item.get('manual_review_id') or manual.get('review_id')!=item['manual_review_id']
                or manual.get('person_asset_id')!=item.get('person_asset_id')
                or production.get('current_person_asset_id')!=item.get('person_asset_id')
                or manual.get('source_asset_id')!=item.get('source_asset_id')
                or manual.get('source_sha256')!=item.get('source_sha256')):return False
        source=connection.execute('SELECT sha256,registry_status,storage_path,legacy_reference FROM video_assets WHERE id=? AND task_id=? AND type=?',
                                  (item['source_asset_id'],task_id,'source')).fetchone()
        person=connection.execute('SELECT sha256,registry_status,status,legacy_reference,storage_path,external_path FROM video_assets WHERE id=? AND task_id=? AND type=?',
                                  (item['person_asset_id'],task_id,'person')).fetchone()
        review=connection.execute('SELECT status FROM reviews WHERE id=? AND task_id=? AND asset_id=?',
                                  (item['manual_review_id'],task_id,item['person_asset_id'])).fetchone()
        if not source or source[0]!=item['source_sha256'] or source[1]!='registered' or not review or review[0]!='approved' or not person:return False
        ref=json.loads(person[3] or '{}');source_ref=json.loads(source[3] or '{}')
        audit=connection.execute('SELECT 1 FROM audit_logs WHERE task_id=? AND action=? AND entity_id=? LIMIT 1', (task_id,'review.approve',item['manual_review_id'])).fetchone()
        if (not audit or ref.get('execution_scope')=='TECHNICAL_VALIDATION' or source_ref.get('execution_scope')=='TECHNICAL_VALIDATION'
                or person[1]!='registered' or str(person[2] or '').lower()!='approved'
                or ref.get('superseded_by_person_asset_id') or person[0]!=item.get('rgb_sha256')
                or person[0]!=manual.get('person_sha256') or ref.get('alpha_sha256')!=item.get('alpha_sha256')
                or ref.get('alpha_sha256')!=manual.get('alpha_sha256') or not ref.get('manifest_sha256')
                or ref.get('manifest_sha256')!=manual.get('manifest_sha256')
                or ref.get('source_asset_id')!=item['source_asset_id'] or ref.get('source_sha256')!=item['source_sha256']):return False
        def verified_file(value, expected):
            if not isinstance(value,str) or not value or not expected:return False
            path=Path(value).expanduser()
            if not path.is_absolute() or path.is_symlink() or not path.is_file():return False
            h=hashlib.sha256()
            with path.open('rb') as handle:
                for block in iter(lambda:handle.read(1024*1024),b''):h.update(block)
            return h.hexdigest()==expected
        if (not verified_file(source[2],item['source_sha256'])
                or not verified_file(person[5] or person[4],item['rgb_sha256'])
                or not verified_file(ref.get('alpha_path'),item['alpha_sha256'])
                or not verified_file(ref.get('manifest_path'),manual['manifest_sha256'])):return False
        for batch_status, ids in connection.execute('SELECT status,task_ids FROM production_batches'):
            batch_tasks=json.loads(ids or '[]')
            if not isinstance(batch_tasks,list):return False
            status=str(batch_status or '').upper()
            if status in {'QUEUED','RUNNING'} or status=='PAUSED' and task_id in batch_tasks:return False
        runs=connection.execute('SELECT id,task_id,stage,status,provider,error_code FROM processing_runs').fetchall()
        if any(str(row[3] or '').lower() in {'queued','running','verifying'} for row in runs):return False
        original=[r for r in runs if r[0]==run_id and r[1]==task_id]
        if len(original)!=1:return False
        if original[0][2]!='background' or original[0][3]!='failed' or original[0][4]!='BackgroundRPAAdapter' or original[0][5]!='LEGACY_STAGE_FAILED':return False
        for _,owner,stage,status,provider,code in runs:
            unknown=str(code or '').upper().startswith('UNKNOWN_EXTERNAL') or str(status or '').upper() in {'UNKNOWN_EXTERNAL_REQUEST','UNKNOWN_EXTERNAL_RESULT'}
            if not unknown:continue
            other=tasks.get(owner)
            if not (owner and owner!=task_id and other and str(other['status']).upper()=='QUARANTINED'
                    and str(stage or '').lower()=='collector' and provider=='LegacyCollectorAdapter'):return False
        waiting=production.get('waiting',{}) or {}
        if any(str(waiting.get(k) or '').upper().startswith('UNKNOWN_EXTERNAL') for k in ('reason','status','error_code')):return False
        if any(str(x.get('status') or '').upper() in {'STARTED','UNKNOWN','OUTCOME_UNKNOWN'} for x in production.get('ai_composition_checks',[])):return False
        sha=item['source_sha256']
        for row in task['context'].get('post_pixel_hand_reviews',[]):
            identity=row.get('identity',{})
            if (identity.get('source_sha256')==sha and identity.get('review_identity',{}).get('provider')=='cloud'
                    and (row.get('status')=='OUTCOME_UNKNOWN' or row.get('external_request_in_flight') is True)):return False
        for row in task['context'].get('ai_cleanup_resume_attempts',[]):
            if (row.get('source_sha256')==sha and row.get('review_identity',{}).get('provider')=='cloud'
                    and (row.get('status')=='OUTCOME_UNKNOWN' or row.get('external_request_in_flight') is True)):return False
        for job in task['context'].get('ai_cutout_jobs',[]):
            if job.get('provider')!='cloud' or job.get('source_sha256')!=sha or job.get('status')!='FAILED':continue
            code=str(job.get('error_code') or '')
            if code in {'VISION_TIMEOUT','VISION_CONNECTION_FAILED','AI_VISION_TIMEOUT','UNKNOWN_EXTERNAL_RESULT'} or code.startswith('VISION_HTTP_5'):return False
            if code in {'AI_INTERRUPTED','AI_TOTAL_TIMEOUT'}:
                directory=Path(job['directory'])
                if not directory.is_dir():return False
                for path in directory.glob('**/model/**/request.json'):
                    value=json.loads(path.read_text())
                    if value.get('provider')=='cloud' and not (path.parent/'response.json').is_file():return False
        connection.commit()
        # A long hash must not validate a stale snapshot if another connection
        # changed queue, review, media identity or task status meanwhile.
        return connection.execute('PRAGMA data_version').fetchone()[0] == version_before
    except (OSError,ValueError,TypeError,KeyError,IndexError,sqlite3.Error):
        return False
    finally:
        if connection is not None:connection.close()


def _system_recovery_queue_clear(request_path, request):
    """At send time, require a well-formed queue and no other unknown business."""
    try:
        queue = rpa_storage_root()/'rpa_queue'; paths=sorted(queue.glob('*.json')); tickets={}
        for ticket_path in paths:
            if ticket_path.is_symlink(): return False
            if ticket_path.name.endswith('.claim.json'): continue
            if not re.fullmatch(r'[a-f0-9]{32}',ticket_path.stem): return False
            ticket = json.loads(ticket_path.read_text())
            other_path, other = read_request(ticket['request_path'])
            if (ticket_path.stem != other.get('execution_id') or ticket.get('identity') != other.get('identity')
                    or ticket.get('execution_id') != other.get('execution_id')): return False
            tickets[other['execution_id']] = (ticket,other_path)
            if other.get('action') == 'probe':
                expected = hashlib.sha256(json.dumps({'action':'probe','execution_id':other['execution_id'],
                    'chatgpt_url':other.get('chatgpt_url','')},sort_keys=True).encode()).hexdigest()
                if (other.get('identity') != expected or other_path != rpa_storage_root()/'probes'/other['execution_id']/'background_image_request.json'):
                    return False
                continue
            if other.get('execution_id') == request['execution_id']:
                if other_path != request_path or other.get('identity') != request['identity']: return False
                continue
            response_path=other_path.parent/'rpa_response.json'
            if response_path.is_symlink() or not response_path.is_file(): return False
            response=json.loads(response_path.read_text())
            if (response.get('status')!='completed' or response.get('identity')!=other.get('identity')
                    or response.get('execution_id')!=other.get('execution_id')): return False
        if request['execution_id'] not in tickets: return False
        for path in paths:
            if not path.name.endswith('.claim.json'): continue
            match=re.fullmatch(r'([a-f0-9]{32})(?:\.(download-recovery(?:-[a-f0-9]{12})?|send-recovery-[a-f0-9]{12}|presubmit-recovery(?:-[a-f0-9]{12})?))?\.claim\.json',path.name)
            if not match or match.group(1) not in tickets: return False
            execution_id,suffix=match.groups();ticket,ticket_request=tickets[execution_id];claim=json.loads(path.read_text())
            if (claim.get('identity')!=ticket['identity'] or claim.get('execution_id')!=execution_id
                    or Path(claim.get('request_path','')).resolve()!=ticket_request): return False
            if suffix:
                expected_action=('resume_download_only' if suffix.startswith('download-recovery') else
                                 'resume_send_only' if suffix.startswith('send-recovery') else 'resume_before_submit')
                if claim.get('action')!=expected_action or claim.get('paid_requests')!=0:return False
                fingerprint=re.search(r'-([a-f0-9]{12})$',suffix)
                if fingerprint and claim.get('handler_fingerprint')!=fingerprint.group(1):return False
                if suffix=='presubmit-recovery' and claim.get('handler_fingerprint')!=HANDLER_FINGERPRINT:
                    if not (claim.get('handler_fingerprint')=='5e9708358b97' and execution_id==request['execution_id'] and _approved_history_retry_module().window_retry_proof(rpa_storage_root().parent,request_path,request)):return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def system_page_presubmit_recovery(request_path, request):
    """Prove this exact old handler failed before obtaining a page; never infer UNKNOWN as failed."""
    try:
        directory = request_path.parent
        response_path = Path(request['response_path'])
        if (request.get('action') != 'generate' or response_path != directory/'rpa_response.json'
                or not response_path.is_file() or response_path.is_symlink()
                or any((directory/name).exists() for name in ('rpa_ui_state.json','rpa_presubmit_checkpoint.json',
                    'rpa_submit_receipt.json','rpa_generated_image.json','background.png','chatgpt_background.png'))
                or any(directory.glob('chatgpt_background.*')) or any(directory.glob('rpa_response_presubmit_*.json'))):
            return False
        allowed_files = {'background_image.json','background_image_request.json','rpa_response.json','one_click_download_repair.json'}
        if any(entry.is_symlink() or not entry.is_file() or entry.name not in allowed_files for entry in directory.iterdir()):
            return False
        response = json.loads(response_path.read_text())
        sidecar = json.loads((directory/'background_image.json').read_text())
        if (sidecar.get('status') != 'failed' or sidecar.get('error') != response.get('error')
                or sidecar.get('identity') != request.get('identity') or sidecar.get('execution_id') != request.get('execution_id')
                or sidecar.get('instruction') != request.get('instruction') or sidecar.get('execution_mode') != 'manual_workflow'
                or Path(sidecar.get('request_path','')).resolve() != request_path):
            return False
        if (set(response) != {'identity','execution_id','status','handler_fingerprint','error'}
                or response.get('identity') != request['identity'] or response.get('execution_id') != request['execution_id']
                or response.get('status') != 'failed' or response.get('handler_fingerprint') != SYSTEM_PAGE_PROVEN_PRE_SUBMIT_HANDLER
                or not str(response.get('error','')).replace('\r\n','\n').startswith(SYSTEM_PAGE_DEBUGGER_ERROR)):
            return False
        queue = rpa_storage_root()/'rpa_queue'
        for suffix in ('.json','.claim.json'):
            path=queue/(request['execution_id']+suffix)
            if not path.is_file() or path.is_symlink(): return False
            ticket=json.loads(path.read_text())
            if (ticket.get('identity') != request['identity'] or ticket.get('execution_id') != request['execution_id']
                    or Path(ticket.get('request_path','')).resolve() != request_path): return False
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def presubmit_recovery(request_path, request):
    if system_page_presubmit_recovery(request_path, request):
        return True
    directory = request_path.parent
    response_path = Path(request["response_path"])
    if (request.get("action") != "generate" or not response_path.is_file()
            or any((directory / name).exists() for name in ("rpa_ui_state.json", "rpa_generated_image.json", "background.png"))
            or any(directory.glob("chatgpt_background.*"))):
        return False
    response = json.loads(response_path.read_text())
    if (response.get("identity") != request["identity"] or response.get("execution_id") != request["execution_id"]
            or response.get("status") != "failed" or not str(response.get("error", "")).startswith(PRE_SUBMIT_LOAD_ERROR)
            or "IsLoadCompleted" not in response.get("error", "")
            or response.get("conversation_url", "").rstrip("/") != request["chatgpt_url"].rstrip("/")):
        return False
    queue = rpa_storage_root() / "rpa_queue"
    for suffix in (".json", ".claim.json"):
        path = queue / (request["execution_id"] + suffix)
        if not path.is_file():
            return False
        ticket = json.loads(path.read_text())
        if (ticket.get("identity") != request["identity"] or ticket.get("execution_id") != request["execution_id"]
                or Path(ticket.get("request_path", "")).resolve() != request_path):
            return False
    return True


class VerifiedInlinePreview:
    def __init__(self,page,legacy,request):self.page,self.legacy,self.request=page,legacy,request
    def click(self):
        self.legacy.check_conversation(self.page,self.request)
        bound_request = {**self.request, 'select_first_image': True} if self.request.get('select_first_image') is not False else self.request
        bound=json.loads(self.page.execute_javascript(BIND_IMAGE,argument=json.dumps(bound_request,ensure_ascii=False)))
        if not bound.get('prompt_matches') or bound.get('prompt_count')!=1 or bound.get('count')!=1 or not bound.get('src'):
            raise RuntimeError(IDENTITY_UNCONFIRMED+': 预览未绑定唯一原提示词图片；未打开其它图片')
        # download() exports these verified natural pixels directly; no viewer/window click.


class ExistingConversation:
    def __init__(self, page, legacy, request, *, system_recovery=False):
        self.page, self.legacy, self.request = page, legacy, request
        self.system_recovery = system_recovery

    def navigate(self, url, *, load_timeout=20):
        if self.legacy.fixed_chat_url(url) != self.legacy.fixed_chat_url(self.request["chatgpt_url"]):
            raise RuntimeError("FACTORY_RPA_FIXED_CHAT_CHANGED")
        self.legacy.check_conversation(self.page, self.request)

    def execute_javascript(self, script, argument=None):
        if script == self.legacy.INSERT_TEXT:
            if self.system_recovery:
                request_path = Path(self.request['download_dir'])/'background_image_request.json'
                if (not _configured_probe_conversation(self.legacy.fixed_chat_url(self.request['chatgpt_url']))
                        or not download_repair_permitted(request_path.parent, self.request, expected_action='resume_before_submit')
                        or not _system_recovery_queue_clear(request_path, self.request)
                        or not _system_recovery_budget_valid(request_path, self.request)
                        or not _system_recovery_db_valid(request_path, self.request)):
                    raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 输入前原票据、额度或其它业务状态变化；未输入')
            self.legacy.check_conversation(self.page, self.request)
            snapshot = json.loads(self.page.execute_javascript(self.legacy.SNAPSHOT))
            _business_page_guard(self.page, self.legacy, snapshot)
            editors = snapshot.get('editors') or []
            if (len(editors) != 1 or not _confirmed_composer(editors[0]) or editors[0].get('disabled')
                    or _real_draft_text(editors[0].get('input_text', ''))):
                raise RuntimeError('CHATGPT_COMPOSER_NOT_READY: 输入前页面状态变化；未发送')
            raw_before = str(editors[0].get('input_text', ''))
            if raw_before.strip() and not _real_draft_text(raw_before):
                # Dismiss ChatGPT's inline gray Tab-accept autocomplete before INSERT_TEXT:
                # dispatch Escape AND perform a real empty DOM edit so ProseMirror drops
                # any ghost decoration node before execCommand('insertText') runs.
                self.page.execute_javascript(
                    """function() {
                        const e = document.querySelector('[data-video-auto-control="composer"]');
                        if (!e) return false;
                        e.focus();
                        for (const t of ['keydown', 'keyup']) {
                            e.dispatchEvent(new KeyboardEvent(t, {key:'Escape', code:'Escape', keyCode:27, which:27, bubbles:true, cancelable:true}));
                        }
                        if (e.isContentEditable) {
                            const r = document.createRange(); r.selectNodeContents(e);
                            const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r);
                            document.execCommand('insertText', false, ' ');
                            const r2 = document.createRange(); r2.selectNodeContents(e);
                            sel.removeAllRanges(); sel.addRange(r2);
                            document.execCommand('delete', false, null);
                        }
                        return true;
                    }"""
                )
                time.sleep(0.2)
            actual = self.page.execute_javascript(script, argument=argument)
            wanted_norm = re.sub(r"\n+", "\n", str(argument or "").replace("\r\n", "\n")).strip()
            actual_norm = re.sub(r"\n+", "\n", str(actual or "").replace("\r\n", "\n")).strip() if actual is not None else ""
            if actual_norm != wanted_norm and not _real_draft_text(actual):
                time.sleep(0.25)
                actual = self.page.execute_javascript(script, argument=argument)
            return actual
        if argument is None:
            raw = self.page.execute_javascript(script)
            if script == self.legacy.SNAPSHOT and isinstance(raw, str):
                try:
                    return json.dumps(_strip_ghost_from_snapshot(json.loads(raw)), ensure_ascii=False)
                except Exception:
                    return raw
            return raw
        return self.page.execute_javascript(script, argument=argument)

    def find_by_css(self, selector, **kwargs):
        if selector == '[data-video-auto-image="background"]':
            return VerifiedInlinePreview(self.page,self.legacy,self.request)
        return self.page.find_by_css(selector,**kwargs)

    def __getattr__(self, name):
        return getattr(self.page, name)


class ConfirmedSend:
    def __init__(self, page, button, legacy, request, *, system_recovery=False):
        self.page, self.button, self.legacy, self.request = page, button, legacy, request
        self.system_recovery = system_recovery

    def click(self):
        page, legacy, request = self.page, self.legacy, self.request
        argument = json.dumps(request, ensure_ascii=False)
        ready_deadline = time.monotonic() + 30
        while True:
            legacy.check_conversation(page, request)
            snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
            _business_page_guard(page, legacy, snapshot)
            if json.loads(page.execute_javascript(VERIFY_VIEWER, argument=json.dumps({'src': None}))).get('viewer_open'):
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 图片查看器仍遮挡输入框；未点击发送')
            editors = snapshot.get('editors', [])
            if (len(editors) != 1 or not _confirmed_composer(editors[0]) or editors[0].get('disabled')
                    or re.sub(r'\s+', ' ', str(editors[0].get('input_text', ''))).strip()
                    != re.sub(r'\s+', ' ', request['instruction']).strip()):
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 当前草稿与本票据不一致；未点击发送')
            controls = [item for item in snapshot.get('marked_controls', []) if item.get('marker') == 'send']
            if len(controls) == 1 and controls[0].get('visible') and not controls[0].get('disabled'):
                break
            if time.monotonic() >= ready_deadline:
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 发送控件尚未可用；未点击，保留当前草稿')
            time.sleep(.5)
        before = json.loads(page.execute_javascript(CHECK_UNSUBMITTED, argument=argument))
        legacy.check_conversation(page, request)
        if before.get('instruction_count') != 0:
            raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 提示词已有历史，未再次点击发送')
        if self.system_recovery:
            request_path = Path(request['download_dir'])/'background_image_request.json'
            if (not _configured_probe_conversation(legacy.fixed_chat_url(request['chatgpt_url']))
                    or not download_repair_permitted(request_path.parent, request, expected_action='resume_send_only' if send_recovery(request_path,request) else 'resume_before_submit')
                    or not _system_recovery_queue_clear(request_path, request)
                    or not _system_recovery_budget_valid(request_path, request)
                    or not _system_recovery_db_valid(request_path, request)):
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 发送前原票据、额度或其它业务状态变化；未点击发送')
            # Hashing media can take time: all page evidence must be refreshed
            # after the final slow gate, immediately before recording the click.
            legacy.check_conversation(page, request)
            final_snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
            _business_page_guard(page, legacy, final_snapshot)
            if json.loads(page.execute_javascript(VERIFY_VIEWER, argument=json.dumps({'src': None}))).get('viewer_open'):
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 图片查看器遮挡输入框；未点击发送')
            final_editors = final_snapshot.get('editors', [])
            final_controls = [item for item in final_snapshot.get('marked_controls', []) if item.get('marker') == 'send']
            if (len(final_editors) != 1 or not _confirmed_composer(final_editors[0]) or final_editors[0].get('disabled')
                    or re.sub(r'\s+', ' ', str(final_editors[0].get('input_text', ''))).strip()
                    != re.sub(r'\s+', ' ', request['instruction']).strip()
                    or len(final_controls) != 1 or not final_controls[0].get('visible') or final_controls[0].get('disabled')):
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 发送前草稿或控件变化；未点击发送')
            final_before = json.loads(page.execute_javascript(CHECK_UNSUBMITTED, argument=argument))
            legacy.check_conversation(page, request)
            if (final_before.get('instruction_count') != 0 or final_before.get('turn_count') != before.get('turn_count')
                    or final_before.get('turn_keys') != before.get('turn_keys') or not isinstance(final_before.get('turn_keys'), list)
                    or not final_before.get('turn_count')):
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 发送前对话历史变化；未点击发送')
            before = final_before
        receipt = {'identity': request['identity'], 'execution_id': request['execution_id'],
                   'conversation_url': page.get_url(), 'status': 'click_pending',
                   'baseline_turn_keys': before.get('turn_keys', []), 'checked_at': time.time()}
        path = Path(request['download_dir']) / 'rpa_submit_receipt.json'
        legacy.save_response(path, receipt)
        self.button.click(simulative=False)
        deadline = time.monotonic() + 30
        while True:
            legacy.check_conversation(page, request)
            snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
            legacy.check_blocker(snapshot)
            evidence = json.loads(page.execute_javascript(CHECK_UNSUBMITTED, argument=argument))
            if (evidence.get('instruction_count') == 1 and evidence.get('prompt_turn_key')
                    and evidence['prompt_turn_key'] not in receipt['baseline_turn_keys']):
                legacy.save_response(path, {**receipt, 'status': 'acknowledged',
                    'prompt_turn_key': evidence['prompt_turn_key'], 'acknowledged_at': time.time()})
                return
            if evidence.get('instruction_count', 0) > 1 or time.monotonic() >= deadline:
                legacy.save_response(path, {**receipt, 'status': 'unconfirmed', 'checked_at': time.time(),
                    'instruction_count': evidence.get('instruction_count'),
                    'turn_keys': evidence.get('turn_keys', [])})
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 未确认新的提示词消息；保留草稿和页面，不重复点击发送')
            time.sleep(.5)


def ensure_fixed_page_ready(xbot, page, legacy, request):
    """SDK attachment may return a temporary/system page; never enter text there."""
    def transient(exc):return str(exc).startswith(('rpa_fixed_chat_required:','rpa_fixed_chat_mismatch:'))
    try:
        legacy.check_conversation(page,request)
        return page
    except Exception as exc:
        if not transient(exc):raise
    target=legacy.fixed_chat_url(request['chatgpt_url'])
    if not _configured_probe_conversation(target):raise RuntimeError('FACTORY_RPA_FIXED_CHAT_CHANGED')
    page=xbot.web.get(url=target,mode='chrome',use_wildcard=False,open_page=True,page_url=target,load_timeout=0,silent_running=True)
    deadline=time.monotonic()+30
    while True:
        try:
            legacy.check_conversation(page,request)
            return page
        except Exception as exc:
            if not transient(exc) or time.monotonic()>=deadline:raise
        time.sleep(.5)


def run_existing_conversation(legacy, request_path, request, *, recovery=False, system_recovery_expected=False):
    import xbot
    response = {"identity": request["identity"], "execution_id": request["execution_id"], "status": "failed", "handler_fingerprint": HANDLER_FINGERPRINT}
    system_presubmit = bool(recovery is True and system_page_presubmit_recovery(request_path, request)
                            and download_repair_permitted(request_path.parent, request, expected_action='resume_before_submit'))
    if system_recovery_expected and not system_presubmit:
        raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原票据或一键许可变化；未连接页面')
    if recovery:
        previous = Path(request["response_path"]).read_bytes()
        archive = request_path.parent / ("rpa_response_presubmit_" + hashlib.sha256(previous).hexdigest()[:16] + ".json")
        if recovery == 'send_ready' and _approved_history_retry_module().window_retry_proof(rpa_storage_root().parent,request_path,request):
            archive = _approved_history_retry_module().journal_path(rpa_storage_root().parent,request['execution_id']).parent / ('send-failure-'+hashlib.sha256(previous).hexdigest()+'.json')
        if not archive.exists():
            with archive.open("xb") as handle:
                handle.write(previous)
        response.update(recovery="before_submit", budget_reservation_reused=True)
    try:
        # Installed Shadowbot SDK documents load_timeout=0 as no load-complete wait.
        # A usable SPA composer, not every resource finishing, is the execution gate.
        target_url = legacy.fixed_chat_url(request["chatgpt_url"])
        try:
            page = xbot.web.get(url=target_url, mode="chrome", use_wildcard=False,
                                open_page=False, load_timeout=0, silent_running=True)
        except Exception as exc:
            # Shadowbot sometimes attaches to Chrome's internal page instead
            # of searching the requested conversation. Only this exact SDK
            # failure on an unpaid, configured probe may open the fixed URL.
            system_probe = (request.get('action') == 'probe' and recovery is False
                            and str(exc).replace('\r\n', '\n').startswith(SYSTEM_PAGE_DEBUGGER_ERROR)
                            and _configured_probe_conversation(target_url))
            system_initial = (request.get('action')=='generate' and recovery is False
                              and not Path(request['response_path']).exists()
                              and not (request_path.parent/'rpa_ui_state.json').exists()
                              and str(exc).replace('\r\n','\n').startswith(SYSTEM_PAGE_DEBUGGER_ERROR)
                              and _configured_probe_conversation(target_url))
            system_recovery = ((system_presubmit or recovery == 'send_ready' and _approved_history_retry_module().window_retry_proof(rpa_storage_root().parent,request_path,request))
                               and str(exc).replace('\r\n', '\n').startswith(SYSTEM_PAGE_DEBUGGER_ERROR)
                               and _configured_probe_conversation(target_url))
            if not re.search(r"\bCode:108\b", str(exc)) and not (system_probe or system_recovery or system_initial):
                raise
            page = xbot.web.get(url=target_url, mode="chrome", use_wildcard=False,
                                open_page=True, page_url=target_url, load_timeout=0, silent_running=True)
            page.find_by_css("main", timeout=30)
        page=ensure_fixed_page_ready(xbot,page,legacy,request)
        response["conversation_url"] = page.get_url()
        snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
        if request.get("action") == "probe":
            # Keep the same attached tab while the SPA replaces its temporary
            # composer. The deadline bounds sleeps/polls, not a blocked SDK call.
            deadline = time.monotonic() + 50
            login_labels = {"登录", "登入", "log in", "sign in", "免费注册", "sign up", "sign up for free"}
            while True:
                if (any(str(b.get('label') or '').strip() in {'关闭查看器', 'Close viewer'} for b in snapshot.get('buttons', []))
                        and not any(e.get('id') == 'prompt-textarea' for e in (snapshot.get('editors') or []))):
                    page.execute_javascript("""() => {
                        const btn = Array.from(document.querySelectorAll('button')).find(
                            b => ['关闭查看器', 'Close viewer'].includes((b.getAttribute('aria-label') || b.innerText || '').trim())
                        );
                        if (btn) btn.click();
                    }""")
                    time.sleep(0.5)
                    snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
                response['snapshot'] = snapshot  # preserve the latest evidence on failures too
                legacy.check_conversation(page, request)
                if legacy.fixed_chat_url(snapshot.get('url', '')) != target_url:
                    raise RuntimeError('rpa_fixed_chat_mismatch: 探针页面地址变化，未发送提示词')
                snapshot['page_alerts'] = _visible_alerts(page)
                legacy.check_blocker(snapshot)
                labels = {str(b.get('text', '')).strip().casefold() for b in snapshot.get('buttons', [])}
                alerts = ' '.join(str(a) for a in snapshot.get('page_alerts', [])).casefold()
                editors = snapshot.get('editors') or []
                if (labels & login_labels or any(word in alerts for word in ('verify you are human', '验证您是人类', 'captcha', '安全验证',
                        "you've reached", '达到图片生成', '达到图像生成', '达到使用上限', 'try again later',
                        'log in', 'sign in', '登录', '登入', 'sign up', '免费注册',
                        'something went wrong', 'failed to load', '加载失败', '网络错误'))
                        or len(editors) != 1 or editors[0].get('id') != 'pending-conversation-input'
                        or _real_draft_text(editors[0].get('input_text', '')) or time.monotonic() >= deadline):
                    break
                time.sleep(min(2, max(0, deadline - time.monotonic())))
                snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
            # NEW_IMAGE mutates the page; probing must only read it.
            response.update(status="completed", snapshot=_strip_ghost_from_snapshot(snapshot))
        else:
            _business_page_guard(page, legacy, snapshot)
            evidence = json.loads(page.execute_javascript(CHECK_UNSUBMITTED, argument=json.dumps(request, ensure_ascii=False)))
            editors = snapshot.get("editors", [])
            if system_presubmit and not _approved_history_retry(request_path, request):
                # A nonempty rendered DOM cannot establish complete history.
                # Record only bounded, non-content evidence and hold the ticket.
                try:
                    response['history_observation'] = _observe_history_without_submission(page, legacy, request, evidence)
                except Exception as exc:
                    response['history_observation'] = {'history_complete':'UNVERIFIED','paid_requests':0,
                        'observation_error':type(exc).__name__}
                raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: 固定对话历史完整性未确认；未输入或发送")
            if ((system_presubmit or recovery == 'send_ready') and _approved_history_retry(request_path, request)) or (request.get('action')=='generate' and recovery is False):
                deadline = time.monotonic() + 90
                while not evidence.get('turn_count') and time.monotonic() < deadline:
                    legacy.check_conversation(page, request)
                    snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
                    _business_page_guard(page, legacy, snapshot)
                    if (request.get('action')=='generate' and recovery is False and not locals().get('history_reloaded')
                            and deadline-time.monotonic()<60):
                        current_editors=snapshot.get('editors') or []
                        if len(current_editors)==1 and not _real_draft_text(current_editors[0].get('input_text', '')):
                            history_reloaded=True
                            page.navigate(target_url,load_timeout=0)
                            page=ensure_fixed_page_ready(xbot,page,legacy,request)
                    time.sleep(1)
                    evidence = json.loads(page.execute_javascript(CHECK_UNSUBMITTED, argument=json.dumps(request, ensure_ascii=False)))
                snapshot = json.loads(page.execute_javascript(legacy.SNAPSHOT))
                _business_page_guard(page, legacy, snapshot)
                editors = snapshot.get('editors', [])
            if (evidence.get("url", "").rstrip("/") != request["chatgpt_url"].rstrip("/")
                    or not evidence.get("turn_count") or evidence.get("instruction_count") != 0):
                response['send_readiness'] = {k:evidence.get(k) for k in ['turn_count','instruction_count','url']}
                raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: 固定对话历史未确认或已有相同提示词；未再次发送")
            if len(editors) != 1 or not _confirmed_composer(editors[0]) or editors[0].get("disabled"):
                raise RuntimeError("FACTORY_RPA_COMPOSER_NOT_READY: 固定对话输入框未就绪；未发送")
            draft = re.sub(r"\s+", " ", _real_draft_text(editors[0].get("input_text", ""))).strip()
            if recovery == "send_ready":
                checkpoint = json.loads((request_path.parent/"rpa_presubmit_checkpoint.json").read_text())
                if ((evidence.get("turn_keys") != checkpoint.get("turn_keys") and not _approved_history_retry(request_path,request))
                        or draft != re.sub(r"\s+", " ", request["instruction"]).strip()):
                    raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: 原草稿或固定对话历史变化，未点击发送")
                fresh = json.loads(page.execute_javascript(legacy.SNAPSHOT))
                legacy.check_conversation(page, request)
                _business_page_guard(page, legacy, fresh)
                editors = fresh.get('editors') or []
                if (len(editors) != 1 or not _confirmed_composer(editors[0]) or editors[0].get('disabled')
                        or re.sub(r'\s+', ' ', str(editors[0].get('input_text', ''))).strip()
                           != re.sub(r'\s+', ' ', request['instruction']).strip()):
                    raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 发送前输入框或草稿变化；未点击发送')
                labels=["发送提示", "发送提示词", "发送消息", "发送", "Send prompt", "Send message", "Send"]
                legacy.control(page, "send", labels).click()
                legacy.save_response(request_path.parent/"rpa_ui_state.json", {
                    "identity":request["identity"], "execution_id":request["execution_id"],
                    "status":"submitted", "conversation_url":page.get_url()})
                deadline=time.monotonic()+float(request.get("timeout_s",600))
                stable_src, stable_at = None, time.monotonic()
                while True:
                    legacy.check_conversation(page, request)
                    legacy.check_blocker(json.loads(page.execute_javascript(legacy.SNAPSHOT)))
                    bound=json.loads(page.execute_javascript(BIND_IMAGE,argument=json.dumps(request,ensure_ascii=False)))
                    if bound.get("prompt_count",0)>1 or bound.get("count",0)>1:
                        raise RuntimeError(IDENTITY_UNCONFIRMED+": 多条提示词或图片，保留原提交")
                    if bound.get("prompt_matches") and bound.get("count")==1 and bound.get("src"):
                        if bound["src"]!=stable_src:
                            stable_src, stable_at=bound["src"],time.monotonic()
                        elif time.monotonic()-stable_at>=5:
                            response.update(legacy.download_image(page,request),status="completed")
                            break
                    if time.monotonic()>=deadline:
                        raise RuntimeError(IMAGE_TIMEOUT+": 保留原提交，不重发")
                    time.sleep(2)
                legacy.save_response(request["response_path"],response)
                return response
            if draft:
                raise RuntimeError("CHATGPT_EXISTING_DRAFT: 固定对话草稿保留；未发送")
            if system_presubmit and (not _configured_probe_conversation(target_url)
                                     or not download_repair_permitted(request_path.parent, request, expected_action='resume_before_submit')
                                     or not _system_recovery_queue_clear(request_path, request)
                                     or not _system_recovery_budget_valid(request_path, request)
                                     or not _system_recovery_db_valid(request_path, request)):
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原票据、额度或其它业务状态变化；未发送')
            legacy.save_response(request_path.parent / "rpa_presubmit_checkpoint.json", {
                **evidence, "identity": request["identity"], "execution_id": request["execution_id"],
                "status": "verified_not_submitted", "checked_at": time.time(), "recovery": recovery,
                "handler_fingerprint": HANDLER_FINGERPRINT, "paid_requests": 0})
            response.update(legacy.generate(ExistingConversation(page, legacy, request, system_recovery=system_presubmit), request), status="completed")
    except Exception as exc:
        response["error"] = str(exc)[:1200]
    legacy.save_response(request["response_path"], response)
    if response["status"] != "completed":
        print("[RPA WAITING] 当前票据未完成；回执已保存，不重发未知请求", flush=True)
    return response


def download_to_job(page, request, legacy, select_control, expected):
    """Serialize the verified displayed image at natural dimensions, without file dialogs."""
    directory = Path(request["download_dir"]).resolve()
    target = directory / "chatgpt_background.png"
    if not directory.is_dir() or target.exists() or target.is_symlink():
        raise RuntimeError("FACTORY_RPA_DOWNLOAD_DESTINATION_EXISTS_OR_INVALID: existing files preserved")
    inline = bool(expected.get("request"))
    mode = "verified_bound_turn_natural_pixels_png" if inline else "verified_viewer_natural_pixels_png"
    legacy.save_response(directory / "rpa_ui_state.json", {
        "identity": request["identity"], "execution_id": request["execution_id"],
        "status": "image_verified", "conversation_url": page.get_url(),
        "download_mode": mode, "target_path": str(target),
        "download_started_at": time.time()})
    exported = json.loads(page.execute_javascript(EXPORT_BOUND_PNG if inline else EXPORT_VIEWER_PNG, argument=json.dumps(expected)))
    prefix = "data:image/png;base64,"
    if (exported.get("status") != "READY" or exported.get("src") != expected["src"]
            or min(exported.get("width", 0), exported.get("height", 0)) < 512
            or not str(exported.get("data", "")).startswith(prefix)):
        raise RuntimeError(IDENTITY_UNCONFIRMED + ": verified viewer pixels are unavailable; no file or new generation")
    pixels = base64.b64decode(exported["data"][len(prefix):], validate=True)
    if not pixels.startswith(b"\x89PNG\r\n\x1a\n"):
        raise RuntimeError(IDENTITY_UNCONFIRMED + ": exported bitmap is not a PNG")
    with target.open("xb") as output:
        output.write(pixels)
    return {"image": str(target), "image_sha256": hashlib.sha256(pixels).hexdigest(),
        "conversation_url": page.get_url(), "download_mode": mode,
        "export_width": exported["width"], "export_height": exported["height"], "resized": False}


def main(args):
    request_path, request = read_request(args["request_path"])
    if _request_background_skipped(request_path, request):
        return {"status":"skipped","execution_id":request["execution_id"],"paid_requests":0}
    if request.get('action')==APPROVED_RETRY_ACTION:
        marker=rpa_storage_root()/'approved_background_retry_claims'/(request['once_key']+'.image-recovery.claim.json')
        if (request_path.parent/'image_recovery_permit.json').exists() or marker.exists():return run_image_recovery(request_path)
        return run_approved_background_retry(Path(args['request_path']))
    if request.get('action')==APPROVED_EXISTING_ACTION:
        return run_approved_existing_image_capture(Path(args['request_path']))
    if str(request.get("chatgpt_url", "")).strip().startswith("https://gemini.google.com/"):
        import importlib, sys
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import factory_shadowbot_gemini
        factory_shadowbot_gemini = importlib.reload(factory_shadowbot_gemini)
        return factory_shadowbot_gemini.run_gemini(
            legacy_consumer(),
            request_path,
            request,
            download_only=bool(args.get("download_only")),
        )
    system_recovery_requested = system_page_presubmit_recovery(request_path, request)
    legacy = legacy_consumer()
    original_control, original_download = legacy.control, legacy.download_image
    bound_image = None

    def control(page, marker, labels=None, editor=False):
        if marker == 'send':
            deadline = time.monotonic()+30
            while True:
                legacy.check_conversation(page, request)
                legacy.check_blocker(json.loads(page.execute_javascript(legacy.SNAPSHOT)))
                try:
                    return ConfirmedSend(page, original_control(page, marker, labels, editor), legacy, request,
                                         system_recovery=system_recovery_requested or _approved_history_retry_module().window_retry_proof(rpa_storage_root().parent, request_path, request))
                except RuntimeError as exc:
                    if not str(exc).startswith("chatgpt_control_not_unique:send:0") or time.monotonic()>=deadline:
                        raise
                    time.sleep(.5)
        if marker != "download":
            return original_control(page, marker, labels, editor)
        deadline = time.monotonic() + min(120, float(request.get("download_timeout_s", 120)))
        while True:
            legacy.check_conversation(page, request)
            legacy.check_blocker(json.loads(page.execute_javascript(legacy.SNAPSHOT)))
            viewer = json.loads(page.execute_javascript(VERIFY_VIEWER, argument=json.dumps(bound_image)))
            if not viewer.get("matches"):
                raise RuntimeError(IDENTITY_UNCONFIRMED + ": 下载前图片查看器与原提示词图片不一致；未下载或重新生成")
            try:
                return original_control(page, marker, labels, editor)
            except RuntimeError as exc:
                if not str(exc).startswith(DOWNLOAD_NOT_READY) or time.monotonic() >= deadline:
                    raise
                time.sleep(.5)

    def download(page, value):
        nonlocal bound_image
        permit_path = request_path.parent/'one_click_download_repair.json'
        permit = json.loads(permit_path.read_text()) if permit_path.is_file() else {}
        response_path=Path(value['response_path'])
        saved_response=json.loads(response_path.read_text()) if response_path.is_file() else {}
        late_attempt = (permit.get('late_bound_image_recovery') or (request_path.parent/'late_bound_download_intent.json').exists() or
            saved_response.get('recovery')=='download_only' and saved_response.get('paid_requests')==0
            and str(saved_response.get('error','')).startswith((IDENTITY_UNCONFIRMED, GALLERY_LOAD_PENDING))
            and not (request_path.parent/'rpa_generated_image.json').exists()
            and (request_path.parent/('rpa_response_'+value['execution_id']+'_download_control_failed.json')).is_file())
        select_first = (not late_attempt) or multiple_image_recovery_permitted(request_path.parent, value)
        bound_request = {**value, 'select_first_image': True} if select_first else value
        late = late_submitted_download_proof(request_path, value) if late_attempt else None
        if late_attempt:
            if not late or not download_repair_permitted(request_path.parent, value, expected_action='resume_download_only'):
                raise RuntimeError(IDENTITY_UNCONFIRMED+': 原提交回执或仅下载许可变化')
            bound_request = {**value, 'expected_prompt_turn_key':late['prompt_turn_key']}
            if late.get('acknowledged_browser_frame_error'):
                bound_request.update(ack_frame_reconnect=True, baseline_turn_keys=late['baseline_turn_keys'],
                                     reconnect_turn_key=late.get('reconnect_turn_key'))
        evidence = json.loads(page.execute_javascript(BIND_IMAGE, argument=json.dumps(bound_request, ensure_ascii=False)))
        deadline=time.monotonic()+50
        while (evidence.get('prompt_count',0)<=1 and evidence.get('count',0)<=1
               and not (evidence.get('prompt_matches') and evidence.get('count')==1) and time.monotonic()<deadline):
            legacy.check_conversation(page,value)
            legacy.check_blocker(json.loads(page.execute_javascript(legacy.SNAPSHOT)))
            time.sleep(1)
            evidence=json.loads(page.execute_javascript(BIND_IMAGE,argument=json.dumps(bound_request,ensure_ascii=False)))
        if late and _bound_gallery_unloaded(evidence, late):
            evidence = _recover_late_gallery_load(page, legacy, request_path, value, evidence, late)
        diagnostics = json.loads(page.execute_javascript(DIAGNOSE_IMAGE, argument=json.dumps(value, ensure_ascii=False)))
        diagnostics.update(identity=value["identity"], execution_id=value["execution_id"], inspected_at=time.time(),
                           handler_fingerprint=HANDLER_FINGERPRINT, prompt_matches=evidence.get("prompt_matches"),
                           prompt_turn_key=evidence.get("prompt_turn_key"), bound_turn_key=evidence.get("turn_key"),
                           bound_image_count=evidence.get("count"), paid_requests=0)
        diagnostic_path = request_path.parent / ("rpa_dom_diagnostic_" + str(time.time_ns()) + ".json")
        legacy.save_response(diagnostic_path, diagnostics)
        if (not evidence.get("prompt_matches") or evidence.get("count") != 1 or not evidence.get("turn_key")
                or late and ((evidence.get('prompt_turn_key') != late['prompt_turn_key']
                        and not (late.get('acknowledged_browser_frame_error')
                            and evidence.get('rebound_from_prompt_turn_key') == late['prompt_turn_key']
                            and evidence.get('prompt_turn_key') == evidence.get('turn_key')))
                    or evidence.get('turn_key') in late['baseline_turn_keys'] or evidence.get('candidate_count',1) != 1)):
            code = GALLERY_LOAD_PENDING if _bound_gallery_unloaded(evidence, late) else IDENTITY_UNCONFIRMED
            raise RuntimeError(code + ": 保留页面，不下载历史图或重新生成；只读诊断=" + str(diagnostic_path))
        evidence.update(identity=value["identity"], execution_id=value["execution_id"], conversation_url=page.get_url(),
                        verified_at=time.time(), paid_requests=0)
        legacy.save_response(request_path.parent / "rpa_generated_image.json", evidence)
        bound_image = {"src": evidence["src"]}
        if evidence.get("viewer_open"):
            viewer = json.loads(page.execute_javascript(VERIFY_VIEWER, argument=json.dumps(bound_image)))
            legacy.save_response(request_path.parent / ("rpa_viewer_diagnostic_" + str(time.time_ns()) + ".json"),
                                 {**viewer, "identity": value["identity"], "execution_id": value["execution_id"],
                                  "bound_src": evidence["src"], "handler_fingerprint": HANDLER_FINGERPRINT, "paid_requests": 0})
            if not viewer.get("matches"):
                raise RuntimeError(IDENTITY_UNCONFIRMED + ": 已打开其它图片查看器；保留页面，不下载或重新生成")
        else:
            # The original preview already contains the full natural bitmap.
            # Rebind inside export to catch a turn/source change before writing.
            expected = {**evidence, "request": bound_request}
            downloaded = download_to_job(page, value, legacy, control, expected)
            legacy.check_conversation(page, value)
            after = json.loads(page.execute_javascript(BIND_IMAGE, argument=json.dumps(bound_request, ensure_ascii=False)))
            if any(after.get(k) != evidence.get(k) for k in ("src", "turn_key", "prompt_turn_key")):
                raise RuntimeError(IDENTITY_UNCONFIRMED + ": 下载后原提示词图片变化；保留文件，不继续下一条")
            return {**downloaded, "generated_turn_key": evidence["turn_key"], "generated_src": evidence["src"],
                    "viewer_closed": not after.get("viewer_open")}
        downloaded = download_to_job(page, value, legacy, control, bound_image)
        viewer = json.loads(page.execute_javascript(VERIFY_VIEWER, argument=json.dumps(bound_image)))
        if not viewer.get('matches'):
            raise RuntimeError(IDENTITY_UNCONFIRMED + ': 下载后查看器身份变化；保留已下载图片，不关闭其它查看器')
        original_control(page, 'close_viewer', ['关闭查看器']).click(simulative=False)
        deadline = time.monotonic() + 15
        while json.loads(page.execute_javascript(VERIFY_VIEWER, argument=json.dumps(bound_image))).get('viewer_open'):
            if time.monotonic() >= deadline:
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原图已下载但查看器未关闭；保留文件，不继续发送下一条')
            time.sleep(.5)
        return {**downloaded, "generated_turn_key": evidence["turn_key"], "generated_src": evidence["src"], "viewer_closed": True}

    legacy.control, legacy.download_image = control, download
    try:
        if send_recovery(request_path, request):
            if args.get("download_only"):
                raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: 仅下载入口不能发送草稿")
            return run_existing_conversation(legacy, request_path, request, recovery="send_ready")
        if presubmit_recovery(request_path, request):
            if system_page_presubmit_recovery(request_path, request):
                claim_path = rpa_storage_root()/'rpa_queue'/(request['execution_id']+'.presubmit-recovery.claim.json')
                if not download_repair_permitted(request_path.parent, request, expected_action='resume_before_submit') or claim_path.is_symlink() or not claim_path.is_file():
                    raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 系统页故障须先通过一键修复并领取原票据')
                claims = list((rpa_storage_root()/'rpa_queue').glob(request['execution_id']+'.presubmit-recovery*.claim.json'))
                if claims != [claim_path]:
                    raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原票据已有其他恢复领取，不能并行提交')
                claim = json.loads(claim_path.read_text())
                if (claim.get('action') != 'resume_before_submit' or claim.get('paid_requests') != 0
                        or claim.get('identity') != request['identity'] or claim.get('execution_id') != request['execution_id']
                        or claim.get('handler_fingerprint') != HANDLER_FINGERPRINT
                        or Path(claim.get('request_path','')).resolve() != request_path):
                    raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原票据恢复领取凭据不一致')
            if args.get("download_only"):
                raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: 仅下载入口不能提交尚未发送的提示词")
            if system_recovery_requested:
                return run_existing_conversation(legacy, request_path, request, recovery=True, system_recovery_expected=True)
            return run_existing_conversation(legacy, request_path, request, recovery=True)
        if download_recovery(request_path, request):
            import xbot
            late_proof = late_submitted_download_proof(request_path, request)
            ack_frame = bool(late_proof and late_proof.get('acknowledged_browser_frame_error'))
            if ack_frame:
                suffix = ACK_REBIND_CLAIM_SUFFIX if late_proof.get('reconnect_turn_key') else ACK_FRAME_CLAIM_SUFFIX
                claim = rpa_storage_root()/'rpa_queue'/(request['execution_id']+suffix)
                if claim.is_symlink() or not claim.is_file():
                    raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原对话仅下载恢复尚未领取')
                receipt = json.loads(claim.read_text())
                if (any(receipt.get(k) != request[k] for k in ('identity','execution_id'))
                        or Path(receipt.get('request_path','')).resolve() != request_path
                        or receipt.get('action') != 'resume_download_only' or receipt.get('paid_requests') != 0
                        or receipt.get('handler_fingerprint') != HANDLER_FINGERPRINT):
                    raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原对话仅下载恢复领取凭据变化')
            previous = Path(request["response_path"]).read_bytes()
            if ack_frame and hashlib.sha256(previous).hexdigest() != late_proof['current_response_sha256']:
                raise RuntimeError('UNKNOWN_EXTERNAL_REQUEST: 原对话错误回执变化')
            archive = request_path.parent / ("rpa_response_" + request["execution_id"] + "_download_control_failed.json")
            if not archive.is_file():
                with archive.open("xb") as handle:
                    handle.write(previous)
            elif archive.read_bytes() != previous:
                prior = request_path.parent / ("rpa_response_download_recovery_" + hashlib.sha256(previous).hexdigest()[:16] + ".json")
                if not prior.exists():
                    with prior.open("xb") as handle:
                        handle.write(previous)
            permit_fp = HANDLER_FINGERPRINT
            if multiple_image_recovery_permitted(request_path.parent, request):
                try:
                    permit_fp = json.loads((request_path.parent / 'one_click_download_repair.json').read_text()).get('handler_fingerprint') or HANDLER_FINGERPRINT
                except (OSError, ValueError, TypeError):
                    permit_fp = HANDLER_FINGERPRINT
            response = {"identity": request["identity"], "execution_id": request["execution_id"], "status": "failed",
                        "recovery": "download_only", "handler_fingerprint": permit_fp, "paid_requests": 0}
            if ack_frame:
                response['frame_recovery_claim_suffix'] = suffix
            try:
                target = legacy.fixed_chat_url(request["chatgpt_url"])
                if ack_frame:
                    if not _configured_probe_conversation(target):
                        raise RuntimeError('FACTORY_RPA_FIXED_CHAT_CHANGED')
                    # The previous frame was a Chrome error page. Reopen the configured
                    # conversation once for a read-only lookup of the acknowledged turn.
                    page = xbot.web.get(url=target, mode='chrome', use_wildcard=False,
                        open_page=True, page_url=target, load_timeout=0, silent_running=True)
                    legacy.check_conversation(page, request)
                else:
                    try:
                        page = xbot.web.get(url=target, mode="chrome", use_wildcard=False,
                                            open_page=False, load_timeout=0, silent_running=True)
                    except Exception as exc:
                        if (not str(exc).replace('\r\n','\n').startswith(SYSTEM_PAGE_DEBUGGER_ERROR)
                            or not _configured_probe_conversation(target)
                            or not download_repair_permitted(request_path.parent,request,expected_action='resume_download_only')):raise
                        page=xbot.web.get(url=target,mode='chrome',use_wildcard=False,
                            open_page=True,page_url=target,load_timeout=0,silent_running=True)
                    page=ensure_fixed_page_ready(xbot,page,legacy,request)
                response.update(download(page, request), status="completed")
            except Exception as exc:
                response["error"] = str(exc)[:1200]
            legacy.save_response(request["response_path"], response)
            if response["status"] != "completed":
                if response["error"].startswith((IDENTITY_UNCONFIRMED, GALLERY_LOAD_PENDING)):
                    print("[RPA WAITING] 原图片仍在加载；只读恢复已保存，未重新生成" if response["error"].startswith(GALLERY_LOAD_PENDING) else
                          "[RPA WAITING] 图片身份待确认；只读诊断已保存，未下载或重新生成", flush=True)
                    return response
                raise RuntimeError(response["error"])
            return response
        else:
            if args.get("download_only") or (request.get("action") == "generate" and (request_path.parent / "rpa_ui_state.json").exists()):
                raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: 旧提交不满足安全仅下载恢复条件，未再次发送提示词")
            if request.get("action") == "generate" and Path(request["response_path"]).exists():
                raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: 已有回执不满足提交前恢复条件；未再次发送提示词")
            if request.get("action") in {"generate", "probe"}:
                return run_existing_conversation(legacy, request_path, request)
            return legacy.main(args)
    finally:
        legacy.control, legacy.download_image = original_control, original_download
