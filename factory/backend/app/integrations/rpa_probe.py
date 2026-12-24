"""Unpaid ticket handshake with the existing Shadowbot desktop consumer."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

CONSUMER_SHA256 = "65136b117031afe119e249ad3ee3d2101f2693474ec7a98675f95cfc46747187"
SYSTEM_PAGE_DEBUGGER_ERROR = "Message:不能对系统页面启动Debugger,请确认目标网页是否正确\nCode:1,StackTrace:"
CHROME_WINDOW_MISSING_ERROR = "Message:打开网页失败，错误消息: No current window\nCode:1,StackTrace:"
EXTENSION_CONNECTION_ERROR = "请先安装影刀自动化扩展程序"
CHATGPT_FIXED_RE = re.compile(r"https://chatgpt\.com/c/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}/?")
GEMINI_FIXED_PATH_RE = re.compile(r"^(?:/u/\d+)?/app/[A-Za-z0-9_-]{8,64}/?$")


def is_gemini_url(value: str) -> bool:
    url = urlsplit(str(value or "").strip())
    return url.scheme == "https" and url.netloc == "gemini.google.com"


def normalize_fixed_chat_url(value: str) -> str:
    raw = str(value or "").strip()
    if CHATGPT_FIXED_RE.fullmatch(raw):
        return raw.rstrip("/")
    url = urlsplit(raw)
    if url.scheme == "https" and url.netloc == "gemini.google.com" and GEMINI_FIXED_PATH_RE.fullmatch(url.path):
        return "https://gemini.google.com" + url.path.rstrip("/")
    raise ValueError("RPA_FIXED_CHAT_REQUIRED")


def _confirmed_composer(editor, *, is_gemini: bool = False):
    if is_gemini:
        return (editor.get('editable') == 'true' or editor.get('tag') == 'TEXTAREA') and not editor.get('disabled')
    # Exact attributes observed on the user's loaded fixed-conversation composer.
    return (editor.get('tag') == 'DIV' and editor.get('id') == ''
            and editor.get('role') == 'textbox' and editor.get('editable') == 'true'
            and editor.get('label') == '询问 ChatGPT')


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".part.json")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def create_probe(storage_root: Path, chatgpt_url: str, consumer_path: Path, *, system_page_retry_of: str | None = None,
                 extension_retry_of: str | None = None) -> dict:
    if system_page_retry_of is not None and not re.fullmatch(r'[a-f0-9]{32}', system_page_retry_of):
        raise ValueError('RPA_PROBE_RETRY_ID_INVALID')
    if extension_retry_of is not None and not re.fullmatch(r'[a-f0-9]{32}', extension_retry_of):
        raise ValueError('RPA_PROBE_RETRY_ID_INVALID')
    if system_page_retry_of is not None and extension_retry_of is not None:
        raise ValueError('RPA_PROBE_RETRY_ID_INVALID')
    # This exact consumer's main has an explicit action == 'probe' branch at lines 294-298.
    # It only reads SNAPSHOT/NEW_IMAGE; a changed consumer cannot receive a probe ticket.
    if hashlib.sha256(Path(consumer_path).read_bytes()).hexdigest() != CONSUMER_SHA256:
        raise ValueError("RPA_UNPAID_PROBE_CONSUMER_CHANGED")
    chatgpt_url = normalize_fixed_chat_url(chatgpt_url)
    storage_root = Path(storage_root).resolve()
    output = (storage_root / "rpa").resolve()
    if not output.is_relative_to(storage_root):
        raise ValueError("RPA_OUTPUT_OUTSIDE_FACTORY")
    execution_id = uuid4().hex
    directory = output / "probes" / execution_id
    identity = hashlib.sha256(json.dumps({"action": "probe", "execution_id": execution_id,
        "chatgpt_url": chatgpt_url.rstrip("/")}, sort_keys=True).encode()).hexdigest()
    request_path, response_path = directory / "background_image_request.json", directory / "rpa_response.json"
    request = {"action": "probe", "identity": identity, "execution_id": execution_id,
        "chatgpt_url": chatgpt_url.rstrip("/"), "response_path": str(response_path), "download_dir": str(directory)}
    write_json(request_path, request)
    ticket = {"identity": identity, "execution_id": execution_id, "request_path": str(request_path)}
    write_json(output / "rpa_queue" / (execution_id + ".json"), ticket)
    state = {**ticket, "created_at": time.time(), "chatgpt_url": request["chatgpt_url"], "action": "probe",
             "consumer_sha256": CONSUMER_SHA256}
    if system_page_retry_of is not None:
        state['system_page_retry_of'] = system_page_retry_of
    if extension_retry_of is not None:
        state['extension_retry_of'] = extension_retry_of
    write_json(output / "probe.json", state)
    return probe_status(storage_root)


def probe_status(storage_root: Path, *, max_age_s=120) -> dict:
    output = Path(storage_root).resolve() / "rpa"
    result = {"status": "WAITING_MANUAL", "ok": False, "desktop_loop": "UNKNOWN", "configured": True,
        "queue_dir": str(output / "rpa_queue"), "paid_requests": 0,
        "message": "等待现有影刀桌面循环领取 Factory 的无付费 probe；不会发送提示词"}
    try:
        state = json.loads((output / "probe.json").read_text())
        execution_id = state["execution_id"]
        if (state.get("action") != "probe" or not re.fullmatch(r"[a-f0-9]{32}", execution_id)
                or state.get("consumer_sha256") != CONSUMER_SHA256):
            raise ValueError("RPA_PROBE_IDENTITY_CONFLICT")
        retry_of = state.get('system_page_retry_of')
        if retry_of is not None and (not isinstance(retry_of, str)
                or not re.fullmatch(r'[a-f0-9]{32}', retry_of) or retry_of == execution_id):
            raise ValueError('RPA_PROBE_IDENTITY_CONFLICT')
        extension_retry_of = state.get('extension_retry_of')
        if extension_retry_of is not None and (not isinstance(extension_retry_of, str)
                or not re.fullmatch(r'[a-f0-9]{32}', extension_retry_of) or extension_retry_of == execution_id
                or retry_of is not None):
            raise ValueError('RPA_PROBE_IDENTITY_CONFLICT')
        directory = output / "probes" / execution_id
        request_path = directory / "background_image_request.json"
        request = json.loads(request_path.read_text())
        if (Path(state["request_path"]).resolve() != request_path or request.get("action") != "probe"
                or request.get("identity") != state["identity"] or request.get("execution_id") != execution_id
                or request.get("chatgpt_url") != state["chatgpt_url"]
                or Path(request["response_path"]).resolve() != directory / "rpa_response.json"
                or Path(request["download_dir"]).resolve() != directory):
            raise ValueError("RPA_PROBE_IDENTITY_CONFLICT")
        result.update(execution_id=execution_id, request_path=str(request_path), age_s=max(0, round(time.time()-state["created_at"], 1)))
        claim_path = output / "rpa_queue" / (execution_id + ".claim.json")
        if not claim_path.is_file():
            if (directory / 'rpa_response.json').exists():
                raise ValueError('RPA_PROBE_RESPONSE_WITHOUT_CLAIM')
            if time.time()-state["created_at"] > max_age_s:
                result.update(status="WAITING_MANUAL", error_code="RPA_PROBE_STALE",
                              message="无付费 probe 尚未领取且已过期；请让影刀领取当前票据后再继续，不重发提示词")
            return result
        claim = json.loads(claim_path.read_text())
        if (claim.get("identity") != state["identity"] or claim.get("execution_id") != execution_id
                or Path(claim["request_path"]).resolve() != request_path
                or claim.get("claimed_at", 0) < int(state["created_at"])-1):
            raise ValueError("RPA_PROBE_CLAIM_CONFLICT")
        result.update(desktop_loop="CLAIMED", claim_path=str(claim_path))
        response_path = directory / "rpa_response.json"
        if not response_path.is_file():
            if time.time()-state["created_at"] > max_age_s:
                result.update(status="WAITING_MANUAL", error_code="RPA_PROBE_STALE",
                              message="旧无付费 probe 已领取但长时间未返回；保留记录，检查后建立新的探针")
            return result
        response_age = time.time()-response_path.stat().st_mtime
        result["proof_age_s"] = max(0, round(response_age, 1))
        response = json.loads(response_path.read_text())
        if response.get("identity") != state["identity"] or response.get("execution_id") != execution_id:
            raise ValueError("RPA_PROBE_RESPONSE_CONFLICT")
        result.update(response_path=str(response_path), desktop_loop="CONNECTED")
        browser_error = str(response.get('error', '')).replace('\r\n', '\n')
        if response.get('status') == 'failed' and browser_error.startswith((SYSTEM_PAGE_DEBUGGER_ERROR, CHROME_WINDOW_MISSING_ERROR)):
            exhausted = bool(state.get('system_page_retry_of'))
            window_missing = browser_error.startswith(CHROME_WINDOW_MISSING_ERROR)
            if window_missing:
                message = ('Chrome 仍无可用窗口；请打开已配置的固定对话后重新检查'
                           if exhausted else 'Chrome 无可用窗口；一键修复会打开已配置的固定对话并重新检查')
            else:
                message = ('影刀仍连接到浏览器系统页；已完成一次无付费重试，请在 Chrome 打开已配置的固定对话后再检查'
                           if exhausted else '影刀连接到浏览器系统页；可一键尝试打开固定对话并重新运行一次无付费探针')
            result.update(status='MISSING', error_code=('RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED' if exhausted else 'RPA_PROBE_SYSTEM_PAGE'),
                          chrome_window_missing=window_missing, message=message)
            return result
        if response.get('status') == 'failed' and EXTENSION_CONNECTION_ERROR in browser_error:
            exhausted = bool(state.get('extension_retry_of'))
            result.update(
                status='MISSING',
                error_code=('RPA_PROBE_EXTENSION_RETRY_EXHAUSTED' if exhausted else 'RPA_PROBE_EXTENSION_CONNECTION'),
                message=('影刀浏览器扩展连接连续失败；保留原回执，请检查 Chrome 扩展是否启用后再重新检查'
                         if exhausted else '影刀浏览器扩展连接在重启后未就绪；一键修复可仅重检一次无付费 probe，不发送提示词'),
            )
            return result
        if response.get("status") != "completed":
            response_error = str(response.get("error", "RPA_PROBE_FAILED"))
            error = response_error.partition(":")[0]
            if not re.fullmatch(r"[A-Za-z_]{1,80}", error):
                error = "RPA_PROBE_FAILED"
            result.update(status="MISSING", error_code=error, message="影刀无付费探针失败；浏览器状态保留，请检查固定对话/登录/权限")
            return result
        if response_age > max_age_s:
            result.update(status="WAITING_MANUAL", error_code="RPA_PROBE_STALE",
                          message="无付费 probe 回执已过期，不能使用历史回执声称影刀当前在线；请在当前固定对话重新领取 probe")
            return result
        snapshot = response.get("snapshot") or {}
        target_is_gemini = is_gemini_url(state["chatgpt_url"])
        try:
            actual_url = normalize_fixed_chat_url(str(snapshot.get("url", "")))
        except ValueError:
            actual_url = str(snapshot.get("url", "")).rstrip("/")
        if actual_url != state["chatgpt_url"]:
            raise ValueError("RPA_FIXED_CHAT_MISMATCH")
        if 'page_alerts' in snapshot and (not isinstance(snapshot['page_alerts'], list)
                or any(not isinstance(a, str) for a in snapshot['page_alerts'])):
            raise ValueError('RPA_PROBE_ALERT_EVIDENCE_INVALID')
        text = str(snapshot.get("text", "")).casefold()
        alerts = ' '.join(str(a) for a in snapshot.get('page_alerts', [])).casefold()
        if any(word in text or word in alerts for word in ("verify you are human", "验证您是人类", "captcha", "安全验证")):
            result.update(error_code="CHATGPT_VERIFICATION_REQUIRED", message="请在现有 Chrome 固定对话人工完成验证")
        elif any(word in text or word in alerts for word in ("you've reached", "reached your limit", "can't generate any more images", "达到图片生成", "达到图像生成", "达到使用上限", "无法生成更多图片", "try again later")):
            result.update(error_code="CHATGPT_LIMIT_REACHED", message="当前页面显示使用限制，未发送提示词")
        elif any(str(button.get("text", "")).strip().casefold() in {
                "登录", "登入", "log in", "sign in", "免费注册", "sign up", "sign up for free"
                } for button in snapshot.get("buttons", [])) or any(word in alerts for word in ('log in', 'sign in', '登录', '登入', 'sign up', '免费注册')):
            result.update(error_code="CHATGPT_LOGIN_REQUIRED",
                          message="Chrome 中的目标账号尚未登录；匿名输入框不能用于固定对话背景生成，未发送提示词")
        elif 'page_alerts' not in snapshot:
            result.update(error_code='CHATGPT_PROBE_RECHECK_REQUIRED', message='旧探针缺少页面安全提示证据；请一键重新检查，未发送提示词')
        elif any(word in alerts for word in ('something went wrong', 'failed to load', '加载失败', '网络错误')):
            result.update(error_code='CHATGPT_PAGE_ERROR', message='固定对话显示加载错误；保留页面，未发送提示词')
        elif not snapshot.get("editors"):
            result.update(error_code="CHATGPT_LOGIN_OR_EDITOR_REQUIRED", message="固定对话输入框不可用，请检查登录或页面加载")
        elif any(
            str(editor.get("input_text", "")).strip()
            and not re.search(r"(?:按\s*Tab\s*键接受|press\s*tab\s*to\s*accept)\s*$", str(editor.get("input_text", "")).strip(), re.IGNORECASE)
            for editor in snapshot["editors"]
        ):
            result.update(error_code="CHATGPT_EXISTING_DRAFT", draft_present=True,
                          message="固定对话存在未发送草稿，内容已保留；需人工确认后才能自动生成")
        elif len(snapshot['editors']) != 1:
            result.update(error_code='CHATGPT_COMPOSER_AMBIGUOUS', message='固定对话存在多个输入框，无法确认唯一输入框；未发送提示词')
        elif snapshot['editors'][0].get("id") == "pending-conversation-input":
            result.update(error_code="CHATGPT_PAGE_LOADING",
                          message="固定对话仍在加载临时输入框；请在对话载入后重新检查，未发送提示词")
        elif snapshot['editors'][0].get("disabled"):
            result.update(error_code="CHATGPT_EDITOR_DISABLED", message="固定对话输入框当前不可用；未发送提示词")
        elif not _confirmed_composer(snapshot['editors'][0], is_gemini=target_is_gemini):
            result.update(error_code='CHATGPT_COMPOSER_UNVERIFIED', message='未识别已验证的固定对话输入框；未发送提示词')
        else:
            provider_name = "Gemini" if target_is_gemini else "ChatGPT"
            result.update(status="READY", ok=True, draft_present=False, message=f"现有影刀已领取无付费 probe，{provider_name} 固定对话和输入框已真实确认")
        return result
    except FileNotFoundError:
        return result
    except (KeyError, OSError, ValueError, TypeError):
        result.update(status="ERROR", error_code="RPA_PROBE_EVIDENCE_INVALID",
                      message="Factory probe 身份或回执证据不一致；未确认就绪")
        return result


def fixed_chat_url_from_config(config_path: Path) -> str:
    """Read only the fixed conversation field, without loading credentials."""
    value = None
    for line in Path(config_path).read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        key, sep, candidate = line.partition(':')
        if sep and key.strip() == 'rpa_chatgpt_url':
            value = candidate.split(' #', 1)[0].strip().strip('"\'').rstrip('/')
    if not value:
        raise ValueError('RPA_FIXED_CHAT_REQUIRED')
    return normalize_fixed_chat_url(value)


def probe_matches_config(storage_root: Path, config_path: Path) -> bool:
    status = probe_status(storage_root)
    if status.get('status') == 'ERROR' or not status.get('execution_id'):
        return False
    state = json.loads((Path(storage_root).resolve() / 'rpa' / 'probe.json').read_text())
    return state.get('chatgpt_url') == fixed_chat_url_from_config(config_path)


def probe_is_genuinely_absent(storage_root: Path) -> bool:
    """An absent state is safe to initialize only without any old queue evidence."""
    storage = Path(storage_root).resolve(); output = storage / 'rpa'
    if output.is_symlink() or not output.resolve().is_relative_to(storage):
        return False
    state = output / 'probe.json'; queue = output / 'rpa_queue'
    if state.exists() or state.is_symlink() or queue.is_symlink():
        return False
    return not queue.exists() or (queue.is_dir() and not any(queue.glob('*.json')))


def prepare_probe_for_consumer(storage_root: Path, config_path: Path, consumer_path: Path, *, consumer_running=False, explicit_recheck_of=None) -> dict:
    """Reuse an unclaimed matching probe; retire obsolete tickets before renewal.

    Caller holds the RPA consumer-repair lock and has checked that Shadowbot has
    no running desktop task. No business request or paid action is created.
    """
    storage = Path(storage_root).resolve(); output = storage / 'rpa'
    if output.is_symlink() or not output.resolve().is_relative_to(storage):
        raise ValueError('RPA_OUTPUT_OUTSIDE_FACTORY')
    url = fixed_chat_url_from_config(config_path)
    if hashlib.sha256(Path(consumer_path).read_bytes()).hexdigest() != CONSUMER_SHA256:
        raise ValueError('RPA_UNPAID_PROBE_CONSUMER_CHANGED')
    status = probe_status(storage)
    if explicit_recheck_of is not None and not status.get('execution_id'):
        raise ValueError('RPA_PROBE_RECHECK_PLAN_CHANGED')
    if not status.get('execution_id') and probe_is_genuinely_absent(storage):
        return create_probe(storage, url, consumer_path)
    if status.get('status') == 'ERROR' or not status.get('execution_id'):
        raise ValueError('RPA_PROBE_EVIDENCE_INVALID')
    state = json.loads((output / 'probe.json').read_text())
    execution_id = state['execution_id']
    if explicit_recheck_of is not None and (explicit_recheck_of != execution_id
            or status.get('error_code') not in {'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED', 'RPA_PROBE_EXTENSION_RETRY_EXHAUSTED', 'CHATGPT_PAGE_LOADING', 'CHATGPT_PROBE_RECHECK_REQUIRED'}
            or state.get('chatgpt_url') != url):
        raise ValueError('RPA_PROBE_RECHECK_PLAN_CHANGED')
    archive = None; ticket = None; claim = None
    if state.get('chatgpt_url') == url:
        if status.get('desktop_loop') != 'CLAIMED' and not status.get('response_path'):
            return status  # Never replace an unclaimed matching ticket.
        if status.get('status') == 'READY':
            return status
        manual_recheck = (status.get('error_code') in {'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED', 'RPA_PROBE_EXTENSION_RETRY_EXHAUSTED', 'CHATGPT_PAGE_LOADING', 'CHATGPT_PROBE_RECHECK_REQUIRED'}
                          and explicit_recheck_of == execution_id)
        if status.get('error_code') not in {'RPA_PROBE_STALE', 'RPA_PROBE_SYSTEM_PAGE', 'RPA_PROBE_EXTENSION_CONNECTION'} and not manual_recheck:
            raise ValueError('RPA_PROBE_RESULT_NOT_RETRYABLE')
    else:
        queue = output / 'rpa_queue'
        ticket = queue / (execution_id + '.json')
        claim = queue / (execution_id + '.claim.json')
        if not claim.exists():
            if consumer_running:
                raise ValueError('RPA_OLD_CHAT_PROBE_PENDING')
            if ticket.is_symlink() or not ticket.is_file():
                raise ValueError('RPA_PROBE_TICKET_MISSING')
            archive = output / 'probes' / execution_id / ('retired-ticket-' + uuid4().hex + '.json')
            ticket.replace(archive)  # Preserve exact bytes outside the live queue.
            if claim.exists():
                raise ValueError('RPA_PROBE_CLAIM_RACED')
    try:
        if state.get('chatgpt_url') == url and status.get('chrome_window_missing') and explicit_recheck_of is None:
            try:
                subprocess.run(['/usr/bin/open', '-b', 'com.google.Chrome', url], check=True, timeout=15)
            except subprocess.SubprocessError as exc:
                raise OSError('RPA_CHROME_WINDOW_OPEN_FAILED') from exc
        return create_probe(storage, url, consumer_path,
                            system_page_retry_of=execution_id if status.get('error_code') in {'RPA_PROBE_SYSTEM_PAGE', 'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED'} else None,
                            extension_retry_of=execution_id if status.get('error_code') in {'RPA_PROBE_EXTENSION_CONNECTION', 'RPA_PROBE_EXTENSION_RETRY_EXHAUSTED'} else None)
    except (OSError, ValueError):
        # On failure keep the old unclaimed probe actionable when it is still
        # safe to do so; never remove a concurrently observed claim.
        if archive is not None and archive.exists() and not ticket.exists() and not claim.exists():
            archive.replace(ticket)
        raise


def refresh_probe(storage_root: Path, chatgpt_url: str, consumer_path: Path, *, wait_s=25) -> dict:
    if hashlib.sha256(Path(consumer_path).read_bytes()).hexdigest() != CONSUMER_SHA256:
        raise ValueError("RPA_UNPAID_PROBE_CONSUMER_CHANGED")
    chatgpt_url = normalize_fixed_chat_url(chatgpt_url)
    output = Path(storage_root).resolve() / "rpa"
    reuse = False
    try:
        state = json.loads((output / "probe.json").read_text())
        execution_id = state["execution_id"]
        if not re.fullmatch(r"[a-f0-9]{32}", execution_id):
            raise ValueError("RPA_PROBE_IDENTITY_CONFLICT")
        response_path = output / "probes" / execution_id / "rpa_response.json"
        same = state.get("action") == "probe" and state.get("chatgpt_url") == chatgpt_url.rstrip("/")
        # A late successful response is usable for its normal 120-second
        # validity window. Replacing it after two seconds starved serial jobs.
        reuse = same and (not response_path.is_file() or time.time()-response_path.stat().st_mtime < 2
            or probe_status(storage_root).get("status") == "READY")
    except FileNotFoundError:
        pass
    if not reuse:
        create_probe(storage_root, chatgpt_url, consumer_path)
    deadline = time.monotonic()+min(25, max(0, wait_s))
    while True:
        result = probe_status(storage_root)
        if result.get("desktop_loop") == "CONNECTED" or result["status"] == "ERROR" or time.monotonic() >= deadline:
            return result
        time.sleep(0.2)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--storage-root", type=Path, required=True)
    parser.add_argument("--legacy-root", type=Path, required=True)
    parser.add_argument("--create", action="store_true")
    args = parser.parse_args()
    if args.create:
        sys.path.insert(0, str(args.legacy_root.resolve()))
        from common import load_config
        config = load_config(args.legacy_root / "config.yaml")
        result = create_probe(args.storage_root, config["rpa_chatgpt_url"], args.legacy_root / "shadowbot_chatgpt.py")
    else:
        result = probe_status(args.storage_root)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
