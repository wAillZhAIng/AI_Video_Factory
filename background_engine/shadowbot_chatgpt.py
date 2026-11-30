"""Run inside the installed 影刀 engine, not the video_auto venv."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import time
from urllib.parse import urlsplit


def save_response(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".part.json")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def fixed_chat_url(value):
    url = urlsplit(str(value))
    if (url.scheme != "https" or url.netloc != "chatgpt.com" or url.query or url.fragment
            or not re.fullmatch(r"/c/[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}/?", url.path)):
        raise ValueError("rpa_fixed_chat_required: rpa_chatgpt_url必须填写生成背景图片的完整/c/对话地址，不使用首页或新聊天")
    return "https://chatgpt.com" + url.path.rstrip("/")


def check_conversation(page, request):
    if fixed_chat_url(page.get_url()) != fixed_chat_url(request["chatgpt_url"]):
        raise RuntimeError("rpa_fixed_chat_mismatch: 当前对话不是配置的固定对话；不发送提示词")


def next_request(queue_dir):
    queue = Path(queue_dir).expanduser().resolve()
    if not queue.is_dir():
        return ""
    for ticket_path in sorted(queue.glob("*.json")):
        if ticket_path.name.endswith(".claim.json"):
            continue
        ticket = json.loads(ticket_path.read_text(encoding="utf-8"))
        execution_id = ticket.get("execution_id", "")
        if not re.fullmatch(r"[a-f0-9]{32}", execution_id) or ticket_path.stem != execution_id:
            raise RuntimeError("rpa_invalid_execution_id")
        claim = queue / f"{execution_id}.claim.json"
        if claim.is_file():
            continue
        request_path = Path(ticket["request_path"]).resolve()
        if not request_path.is_relative_to(queue.parent) or request_path.name != "background_image_request.json":
            raise RuntimeError("rpa_request_outside_output_dir")
        if not request_path.is_file():
            raise RuntimeError("rpa_request_missing")
        request = json.loads(request_path.read_text(encoding="utf-8"))
        if (request.get("identity") != ticket.get("identity") or request.get("execution_id") != execution_id
                or not re.fullmatch(r"[a-f0-9]{64}", request.get("identity", ""))):
            raise RuntimeError("rpa_request_identity_mismatch")
        if (Path(request["response_path"]).resolve() != request_path.parent / "rpa_response.json"
                or Path(request["download_dir"]).resolve() != request_path.parent):
            raise RuntimeError("rpa_response_or_download_outside_job")
        if Path(request["response_path"]).is_file():
            continue
        try:
            descriptor = os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({**ticket, "claimed_at": int(time.time()), "status": "claimed"}, handle, ensure_ascii=False)
        print(f"[RPA CLAIM] 已领取本地任务 {execution_id}", flush=True)
        return str(request_path)
    return ""


SNAPSHOT = """function () {
    const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
    const attrs = e => ({tag:e.tagName,id:e.id,role:e.getAttribute('role'),
        testid:e.getAttribute('data-testid'),label:e.getAttribute('aria-label'),
        placeholder:e.getAttribute('placeholder'),editable:e.getAttribute('contenteditable'),
        disabled:e.disabled,text:(e.innerText || '').slice(0,100)});
    return JSON.stringify({url:location.href,title:document.title,
        text:(document.querySelector('main')?.innerText || '').slice(-3000),
        editors:[...document.querySelectorAll('textarea,[contenteditable=true]')].filter(visible)
            .map(e=>({...attrs(e),input_text:e.value ?? e.innerText ?? e.textContent ?? ''})),
        buttons:[...document.querySelectorAll('button,[role=switch]')].filter(visible).map(attrs),
        images:[...document.querySelectorAll('main img')].map(e=>({src:e.currentSrc,
            alt:e.alt,width:e.naturalWidth,height:e.naturalHeight})),
        turn_keys:[...document.querySelectorAll('main [data-turn-key]')].map(e=>e.getAttribute('data-turn-key'))});
}"""


MARK_CONTROL = """function(element, argument) {
    const spec=JSON.parse(argument), visible=e=>!!(e.offsetWidth||e.offsetHeight||e.getClientRects().length);
    const nodes=[...document.querySelectorAll(spec.editor ? 'textarea,[contenteditable=true]' : 'button,[role=switch],a')].filter(visible);
    const matches=nodes.filter(e=>spec.editor || spec.labels.includes((e.getAttribute('aria-label') || e.getAttribute('title') || e.innerText || '').trim()));
    if(matches.length!==1) return JSON.stringify({count:matches.length});
    matches[0].setAttribute('data-video-auto-control',spec.marker);
    return JSON.stringify({count:1});
}"""


NEW_IMAGE = """function(element, argument) {
    const spec=JSON.parse(argument), baseline=new Set(spec.sources), previousTurns=new Set(spec.turn_keys);
    const turn=[...document.querySelectorAll('main [data-turn-key]')].at(-1);
    const turnKey=turn?.getAttribute('data-turn-key');
    if(!turn || previousTurns.has(turnKey)) return JSON.stringify({count:0,src:null,turn_key:null});
    const images=[...turn.querySelectorAll('[data-testid="generated-image-preview"] img')].filter(e=>
        e.naturalWidth>=512 && e.naturalHeight>=512 && e.currentSrc && !baseline.has(e.currentSrc));
    if(images.length===1) images[0].setAttribute('data-video-auto-image','background');
    return JSON.stringify({count:images.length,src:images.length===1?images[0].currentSrc:null,turn_key:turnKey});
}"""


def control(page, marker, labels=None, editor=False):
    marked = json.loads(page.execute_javascript(MARK_CONTROL,
        argument=json.dumps({"marker": marker, "labels": labels or [], "editor": editor})))
    if marked["count"] != 1:
        raise RuntimeError(f"chatgpt_control_not_unique:{marker}:{marked['count']}; browser preserved")
    return page.find_by_css(f'[data-video-auto-control="{marker}"]', timeout=10)


def check_blocker(snapshot):
    text = snapshot.get("text", "").casefold()
    if any(word in text for word in ("verify you are human", "验证您是人类", "captcha", "安全验证")):
        raise RuntimeError("chatgpt_verification_required: 请在当前Chrome页面人工完成验证")
    if any(word in text for word in ("you've reached", "达到图片生成", "达到图像生成", "达到使用上限", "try again later")):
        raise RuntimeError("chatgpt_image_limit_reached: 账号限制，保留页面等待人工处理")
    if not snapshot.get("editors") and any(b.get("text") in {"登录", "Log in"} for b in snapshot.get("buttons", [])):
        raise RuntimeError("chatgpt_login_required: 请在现有Chrome中登录ChatGPT后重跑，登录由Chrome保存")


INSERT_TEXT = """function(element, argument) {
    const e=document.querySelector('[data-video-auto-control="composer"]');
    if(!e) return null;
    e.focus();
    if(e.isContentEditable) {
        const range=document.createRange(); range.selectNodeContents(e);
        const selection=window.getSelection(); selection.removeAllRanges(); selection.addRange(range);
        if(!document.execCommand('insertText',false,argument)) throw new Error('chatgpt_insert_text_failed');
    } else {
        const prototype=e.tagName==='TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(prototype,'value').set.call(e,argument);
        e.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:argument}));
    }
    return e.value ?? e.innerText ?? e.textContent ?? '';
}"""


def paste_instruction(page, instruction):
    control(page, "composer", editor=True)
    actual = page.execute_javascript(INSERT_TEXT, argument=instruction)
    wanted = re.sub(r"\n+", "\n", instruction.replace("\r\n", "\n")).strip()
    if actual is None or re.sub(r"\n+", "\n", actual.replace("\r\n", "\n")).strip() != wanted:
        raise RuntimeError("chatgpt_paste_verification_failed: 输入结果未确认，请检查保留对话；不自动重发")
    print("[CHATGPT INPUT] 完整提示词已核对", flush=True)


def download_snapshot(folder):
    files = {}
    for path in folder.iterdir():
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} and path.is_file() and not path.is_symlink():
            stat = path.stat()
            files[path.name] = [stat.st_size, stat.st_mtime_ns]
    return files


def download_image(page, request):
    check_conversation(page, request)
    folder = Path(request.get("browser_download_dir") or Path.home() / "Downloads").expanduser().resolve()
    if not folder.is_dir():
        raise RuntimeError("chatgpt_browser_download_dir_missing: 请检查浏览器实际下载目录")
    directory = Path(request["download_dir"]).resolve()
    if not directory.is_dir():
        raise RuntimeError("chatgpt_download_job_missing")
    check_blocker(json.loads(page.execute_javascript(SNAPSHOT)))
    button = control(page, "download", ["下载", "下载图片", "Download", "Download image", "保存", "保存图片", "Save"])
    baseline = download_snapshot(folder)
    save_response(directory / "rpa_ui_state.json", {
        "identity": request["identity"], "execution_id": request.get("execution_id"),
        "status": "download_started", "conversation_url": page.get_url(),
        "browser_download_dir": str(folder), "download_baseline": baseline,
        "download_started_at": time.time()})
    button.click()
    deadline = time.monotonic() + float(request.get("download_timeout_s", 120))
    candidate, stable_since = None, None
    while time.monotonic() < deadline:
        current = download_snapshot(folder)
        changed = [(name, stat) for name, stat in current.items() if baseline.get(name) != stat]
        if len(changed) > 1:
            raise RuntimeError("chatgpt_download_multiple_candidates: 新增图片不唯一，请人工确认；不再次点击下载")
        if changed and changed[0][1][0] > 0 and not (folder / (changed[0][0] + ".crdownload")).exists():
            if changed[0] != candidate:
                candidate, stable_since = changed[0], time.monotonic()
            elif time.monotonic() - stable_since >= 2:
                source = folder / candidate[0]
                target = directory / ("chatgpt_background" + source.suffix.lower())
                try:
                    output = target.open("xb")
                except FileExistsError:
                    raise RuntimeError("chatgpt_download_destination_exists: 已有任务图片保留，请检查检查点；不覆盖或再次下载") from None
                with output, source.open("rb") as original:
                    shutil.copyfileobj(original, output)
                if download_snapshot(folder).get(source.name) != candidate[1]:
                    raise RuntimeError("chatgpt_download_changed_during_copy: 保留文件供人工检查，不再次下载")
                return {"image": str(target.resolve()), "image_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                        "browser_download_path": str(source.resolve()), "conversation_url": page.get_url()}
        else:
            candidate, stable_since = None, None
        time.sleep(0.5)
    raise RuntimeError("chatgpt_download_timeout: 未确认唯一完整图片，请检查保留页面与浏览器下载目录；不再次点击下载")


def generate(page, request):
    page.navigate(request["chatgpt_url"], load_timeout=45)
    ready_deadline = time.monotonic() + 30
    while True:
        snapshot = json.loads(page.execute_javascript(SNAPSHOT))
        check_blocker(snapshot)
        if len(snapshot["editors"]) == 1 and not any(
                button.get("text") == "正在加载个人资料" for button in snapshot["buttons"]):
            break
        if time.monotonic() >= ready_deadline:
            raise RuntimeError("chatgpt_composer_not_ready: 提示词未发送，浏览器保留")
        time.sleep(0.5)
    check_conversation(page, request)
    for button in snapshot["buttons"]:
        if button.get("role") == "switch" and button.get("text", "").strip() in {"聊天", "Chat"}:
            control(page, "chat", ["聊天", "Chat"]).click()
            snapshot = json.loads(page.execute_javascript(SNAPSHOT))
            break
    baseline = {"sources": [image["src"] for image in snapshot["images"]], "turn_keys": snapshot["turn_keys"]}
    ui_state = Path(request["download_dir"]) / "rpa_ui_state.json"
    save_response(ui_state, {"identity": request["identity"], "status": "input_in_progress",
                            "conversation_url": page.get_url()})
    if snapshot["editors"][0].get("input_text", "").strip():
        raise RuntimeError("chatgpt_existing_draft_preserved: 固定对话有未发送草稿，保留内容，请人工确认")
    paste_instruction(page, request["instruction"])
    snapshot = json.loads(page.execute_javascript(SNAPSHOT))
    check_blocker(snapshot)
    if request.get("action") == "input_probe":
        if page.get_url().rstrip("/") != request["chatgpt_url"].rstrip("/"):
            raise RuntimeError("chatgpt_input_probe_changed_conversation: 请检查当前页面，不自动继续")
        return {"input_verified": True, "conversation_url": page.get_url()}
    check_conversation(page, request)
    save_response(ui_state, {"identity": request["identity"], "status": "submitting",
                            "conversation_url": page.get_url()})
    control(page, "send", ["发送提示", "发送提示词", "发送消息", "发送", "Send prompt", "Send message", "Send"]).click()
    save_response(ui_state, {"identity": request["identity"], "status": "submitted", "conversation_url": page.get_url()})
    deadline = time.monotonic() + float(request.get("timeout_s", 600))
    candidate_src = None
    generated_turn = None
    stable_since = None
    while time.monotonic() < deadline:
        snapshot = json.loads(page.execute_javascript(SNAPSHOT))
        check_blocker(snapshot)
        check_conversation(page, request)
        candidate = json.loads(page.execute_javascript(NEW_IMAGE, argument=json.dumps(baseline)))
        if candidate["count"] and candidate.get("turn_key"):
            if generated_turn and generated_turn != candidate["turn_key"]:
                raise RuntimeError("chatgpt_generation_turn_changed: 固定聊天出现另一条新消息，请人工核对；不下载或重发")
            generated_turn = candidate["turn_key"]
        if candidate["count"] > 1:
            raise RuntimeError("chatgpt_multiple_generated_images: 请人工确认图片，当前页面保留")
        if candidate["src"] and candidate["src"] == candidate_src:
            if time.monotonic() - stable_since >= 5:
                break
        else:
            candidate_src, stable_since = candidate["src"], time.monotonic()
        print("[CHATGPT WAIT] 等待背景图片完成", flush=True)
        time.sleep(3)
    else:
        raise RuntimeError("chatgpt_image_timeout: 对话已保留，不自动再次发送提示词")
    page.find_by_css('[data-video-auto-image="background"]').click()
    snapshot = json.loads(page.execute_javascript(SNAPSHOT))
    check_blocker(snapshot)
    return download_image(page, request)


def main(args):
    import xbot
    request_path = Path(args["request_path"])
    request = json.loads(request_path.read_text(encoding="utf-8"))
    response = {"identity": request.get("identity"), "execution_id": request.get("execution_id"), "status": "failed"}
    page = None
    try:
        target_url = fixed_chat_url(request["chatgpt_url"])
        if request.get("action") == "download_probe":
            page = xbot.web.get(url=target_url, mode="chrome", use_wildcard=False,
                                open_page=False, load_timeout=30, silent_running=True)
        else:
            page = xbot.web.get(url=target_url, mode="chrome", use_wildcard=False,
                                open_page=True, page_url=target_url, load_timeout=30,
                                silent_running=True)
        check_conversation(page, request)
        snapshot = json.loads(page.execute_javascript(SNAPSHOT))
        if request.get("action") == "probe":
            baseline = {"sources": [image["src"] for image in snapshot.get("images", [])],
                        "turn_keys": snapshot.get("turn_keys", [])}
            response.update(status="completed", snapshot=snapshot,
                existing_image_check=json.loads(page.execute_javascript(NEW_IMAGE, argument=json.dumps(baseline))))
        elif request.get("action") == "download_probe":
            response.update(download_image(page, request), status="completed")
        else:
            response.update(generate(page, request), status="completed")
    except Exception as exc:
        response["error"] = str(exc)[:1200]
        if page is not None:
            response["conversation_url"] = page.get_url()
    save_response(request["response_path"], response)
    if response["status"] != "completed":
        raise RuntimeError(response["error"])
