"""Gemini fixed-conversation RPA adapter for Shadowbot.

Keeps the exact same ticket, probe, and duplicate-billing safety contract as
factory_shadowbot_chatgpt.py without modifying the read-only legacy consumer.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import time
from urllib.parse import urlsplit

GEMINI_FIXED_PATH_RE = re.compile(r"^(?:/u/\d+)?/app/[A-Za-z0-9_-]{8,64}/?$")
HANDLER_FINGERPRINT = "gemini-rpa-v1"

SYSTEM_PAGE_DEBUGGER_ERROR = "Message:不能对系统页面启动Debugger,请确认目标网页是否正确\nCode:1,StackTrace:"


def is_gemini_url(value: str) -> bool:
    url = urlsplit(str(value or "").strip())
    return url.scheme == "https" and url.netloc == "gemini.google.com"


def fixed_gemini_url(value: str) -> str:
    url = urlsplit(str(value or "").strip())
    if url.scheme != "https" or url.netloc != "gemini.google.com" or not GEMINI_FIXED_PATH_RE.fullmatch(url.path):
        raise ValueError(
            "rpa_fixed_chat_required: Gemini 必须填写具体固定对话地址（如 https://gemini.google.com/u/1/app/<id>），不使用首页"
        )
    return "https://gemini.google.com" + url.path.rstrip("/")


def check_gemini_conversation(page, request) -> str:
    actual = fixed_gemini_url(page.get_url())
    expected = fixed_gemini_url(request["chatgpt_url"])
    if actual != expected:
        raise RuntimeError("rpa_fixed_chat_mismatch: 当前 Gemini 对话不是配置的固定对话；不发送提示词")
    return actual


GEMINI_SNAPSHOT = """function () {
    const visible = e => {
        if (!e) return false;
        const style = window.getComputedStyle(e);
        if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const attrs = e => ({
        tag: e.tagName,
        id: e.id || '',
        cls: String(e.className || '').slice(0, 120),
        role: e.getAttribute('role'),
        testid: e.getAttribute('data-test-id') || e.getAttribute('data-testid'),
        label: e.getAttribute('aria-label') || e.getAttribute('mattooltip'),
        placeholder: e.getAttribute('data-placeholder') || e.getAttribute('placeholder'),
        editable: e.getAttribute('contenteditable'),
        disabled: !!(e.disabled || e.getAttribute('aria-disabled') === 'true'),
        text: (e.innerText || '').trim().slice(0, 120)
    });
    const editorNodes = [...document.querySelectorAll('rich-textarea .ql-editor[contenteditable="true"], [contenteditable="true"][role="textbox"], textarea')]
        .filter(visible);
    const seenEditors = [];
    for (const node of editorNodes) {
        if (!seenEditors.some(other => other === node || other.contains(node) || node.contains(other))) {
            seenEditors.push(node);
        }
    }
    const turnNodes = [...document.querySelectorAll('.conversation-container, conversation-container')];
    const turnKeys = turnNodes.map((e, i) => e.id || ('gemini-turn-' + i));
    const root = document.querySelector('chat-window') || document.querySelector('main') || document.body;
    const alerts = [...document.querySelectorAll('[role="alert"], .mat-mdc-snack-bar-container, simple-snack-bar')]
        .filter(visible)
        .map(e => (e.innerText || '').trim())
        .filter(Boolean)
        .slice(-10);
    return JSON.stringify({
        url: location.href,
        title: document.title,
        text: (root?.innerText || '').slice(-3500),
        editors: seenEditors.map(e => ({
            ...attrs(e),
            input_text: (e.value ?? e.innerText ?? e.textContent ?? '').replace(/\\u200b/g, '')
        })),
        buttons: [...document.querySelectorAll('button, [role="button"]')].filter(visible).map(attrs),
        images: [...document.querySelectorAll('model-response img, generated-image img, single-image img, chat-window img, main img')]
            .filter(e => (e.naturalWidth >= 256 && e.naturalHeight >= 256))
            .map(e => ({
                src: e.currentSrc || e.src || '',
                alt: e.alt || '',
                width: e.naturalWidth,
                height: e.naturalHeight
            })),
        turn_keys: turnKeys,
        dom_counts: {
            containers: turnNodes.length,
            user_queries: document.querySelectorAll('user-query').length,
            model_responses: document.querySelectorAll('model-response').length,
            generated_images: document.querySelectorAll('generated-image, single-image').length,
            download_btns: document.querySelectorAll('download-generated-image-button, button[data-test-id*="download"], button[aria-label*="下载"], button[aria-label*="Download"]').length
        },
        page_alerts: alerts
    });
}"""


GEMINI_CHECK_UNSUBMITTED = """function (element, argument) {
    const request = JSON.parse(argument);
    const normalize = s => String(s || '').replace(/\\s+/g, ' ').trim();
    const wanted = normalize(request.instruction);
    const containers = [...document.querySelectorAll('.conversation-container, conversation-container')];
    const turnKeys = containers.map((e, i) => e.id || ('gemini-turn-' + i));
    const matches = [];
    containers.forEach((c, i) => {
        const q = c.querySelector('user-query') || c;
        const text = normalize(q.innerText || q.textContent || '');
        if (text && wanted && text.includes(wanted)) {
            matches.push(turnKeys[i]);
        }
    });
    return JSON.stringify({
        url: location.href,
        turn_count: containers.length,
        turn_keys: turnKeys,
        instruction_count: matches.length,
        prompt_turn_key: matches.length === 1 ? matches[0] : (matches.length > 1 ? matches[matches.length - 1] : null)
    });
}"""


GEMINI_INSERT_TEXT = """function (element, argument) {
    const visible = e => {
        if (!e) return false;
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const editors = [...document.querySelectorAll('rich-textarea .ql-editor[contenteditable="true"], [contenteditable="true"][role="textbox"], textarea')].filter(visible);
    if (editors.length !== 1) return null;
    const e = editors[0];
    e.focus();
    if (e.isContentEditable) {
        const range = document.createRange();
        range.selectNodeContents(e);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        document.execCommand('delete', false, null);
        if (!document.execCommand('insertText', false, argument)) {
            e.textContent = argument;
            e.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: argument}));
        }
    } else {
        const proto = e.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
        Object.getOwnPropertyDescriptor(proto, 'value').set.call(e, argument);
        e.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: argument}));
    }
    return (e.value ?? e.innerText ?? e.textContent ?? '').replace(/\\u200b/g, '');
}"""


GEMINI_CLICK_SEND = """function () {
    const visible = e => {
        if (!e) return false;
        const style = window.getComputedStyle(e);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const sendLabels = new Set(['发送消息', '发送提示', '发送提示词', '发送', '提交', 'Send message', 'Send prompt', 'Send', 'Submit']);
    const candidates = [
        ...document.querySelectorAll('button.send-button, button[data-test-id="send-button"]'),
        ...[...document.querySelectorAll('button')].filter(b => {
            const label = (b.getAttribute('aria-label') || b.getAttribute('mattooltip') || b.innerText || '').trim();
            return sendLabels.has(label);
        })
    ].filter((b, i, arr) => arr.indexOf(b) === i && visible(b) && !b.disabled && b.getAttribute('aria-disabled') !== 'true');
    if (candidates.length !== 1) {
        return JSON.stringify({clicked: false, count: candidates.length});
    }
    candidates[0].click();
    return JSON.stringify({clicked: true, count: 1});
}"""


GEMINI_CHECK_TURN_IMAGE = """function (element, argument) {
    const spec = JSON.parse(argument);
    const baseline = new Set(spec.sources || []);
    const previousTurns = new Set(spec.turn_keys || []);
    const expectedTurnKey = spec.prompt_turn_key || null;
    const containers = [...document.querySelectorAll('.conversation-container, conversation-container')];
    let target = null;
    let targetKey = null;
    if (expectedTurnKey) {
        containers.forEach((c, i) => {
            const k = c.id || ('gemini-turn-' + i);
            if (k === expectedTurnKey) {
                target = c;
                targetKey = k;
            }
        });
    }
    if (!target && containers.length) {
        const last = containers[containers.length - 1];
        const lastKey = last.id || ('gemini-turn-' + (containers.length - 1));
        if (!previousTurns.has(lastKey)) {
            target = last;
            targetKey = lastKey;
        }
    }
    if (!target) {
        return JSON.stringify({count: 0, src: null, turn_key: null, generating: false, response_text: ''});
    }
    const resp = target.querySelector('model-response') || target;
    const stopBtn = [...document.querySelectorAll('button')].find(b => {
        const r = b.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return false;
        const label = (b.getAttribute('aria-label') || b.getAttribute('mattooltip') || b.innerText || '').trim().toLowerCase();
        return label.includes('停止') || label.includes('stop response') || label.includes('stop generating');
    });
    const imgs = [...resp.querySelectorAll('generated-image img, single-image img, img')]
        .filter(e => {
            const src = e.currentSrc || e.src || '';
            return e.complete && e.naturalWidth >= 512 && e.naturalHeight >= 512 && src && !baseline.has(src);
        });
    const uniqueBySrc = [];
    const seen = new Set();
    for (const img of imgs) {
        const src = img.currentSrc || img.src || '';
        if (!seen.has(src)) {
            seen.add(src);
            uniqueBySrc.push(img);
        }
    }
    uniqueBySrc.forEach((img, idx) => {
        if (idx === 0) img.setAttribute('data-video-auto-gemini-image', 'background');
    });
    return JSON.stringify({
        count: uniqueBySrc.length,
        src: uniqueBySrc.length >= 1 ? (uniqueBySrc[0].currentSrc || uniqueBySrc[0].src || '') : null,
        width: uniqueBySrc.length >= 1 ? uniqueBySrc[0].naturalWidth : 0,
        height: uniqueBySrc.length >= 1 ? uniqueBySrc[0].naturalHeight : 0,
        turn_key: targetKey,
        generating: !!stopBtn,
        response_text: (resp.innerText || '').trim().slice(0, 600)
    });
}"""


GEMINI_CLICK_DOWNLOAD = """function (element, argument) {
    const spec = JSON.parse(argument);
    const targetTurnKey = spec.turn_key || null;
    const visible = e => {
        if (!e) return false;
        const style = window.getComputedStyle(e);
        if (style.display === 'none' || style.visibility === 'hidden') return false;
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const isDownloadBtn = b => {
        const label = (b.getAttribute('aria-label') || b.getAttribute('mattooltip') || b.getAttribute('data-test-id') || b.innerText || '').trim().toLowerCase();
        return label.includes('download') || label.includes('下载');
    };
    let scope = document;
    if (targetTurnKey) {
        const containers = [...document.querySelectorAll('.conversation-container, conversation-container')];
        containers.forEach((c, i) => {
            const k = c.id || ('gemini-turn-' + i);
            if (k === targetTurnKey) scope = c.querySelector('model-response') || c;
        });
    }
    // Hover over generated-image container first so overlay buttons render
    const imgContainer = scope.querySelector('generated-image, single-image, [data-video-auto-gemini-image="background"]');
    if (imgContainer) {
        imgContainer.dispatchEvent(new MouseEvent('mouseenter', {bubbles: true}));
        imgContainer.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
    }
    const directBtns = [
        ...scope.querySelectorAll('download-generated-image-button button, button[data-test-id*="download"]'),
        ...[...scope.querySelectorAll('button')].filter(isDownloadBtn)
    ].filter((b, i, arr) => arr.indexOf(b) === i && !b.disabled);
    const visibleDirect = directBtns.filter(visible);
    if (visibleDirect.length >= 1) {
        visibleDirect[0].click();
        return JSON.stringify({clicked: true, mode: 'inline_visible', count: visibleDirect.length});
    }
    if (directBtns.length >= 1) {
        directBtns[0].click();
        return JSON.stringify({clicked: true, mode: 'inline_dom', count: directBtns.length});
    }
    // Fallback: click image to open lightbox modal, then caller can retry download
    const img = scope.querySelector('[data-video-auto-gemini-image="background"]') || scope.querySelector('generated-image img, single-image img');
    if (img && spec.open_lightbox) {
        img.click();
        return JSON.stringify({clicked: false, opened_lightbox: true, count: 0});
    }
    // Check global lightbox overlay for a download button
    const overlayBtns = [...document.querySelectorAll('.cdk-overlay-container button, [role="dialog"] button')]
        .filter(b => visible(b) && isDownloadBtn(b) && !b.disabled);
    if (overlayBtns.length >= 1) {
        overlayBtns[0].click();
        return JSON.stringify({clicked: true, mode: 'lightbox', count: overlayBtns.length});
    }
    return JSON.stringify({clicked: false, opened_lightbox: false, count: 0});
}"""


GEMINI_CLOSE_LIGHTBOX = """function () {
    const visible = e => {
        if (!e) return false;
        const r = e.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
    };
    const closeBtn = [...document.querySelectorAll('.cdk-overlay-container button, [role="dialog"] button')].find(b => {
        if (!visible(b)) return false;
        const label = (b.getAttribute('aria-label') || b.getAttribute('mattooltip') || b.innerText || '').trim().toLowerCase();
        return label.includes('关闭') || label.includes('close');
    });
    if (closeBtn) {
        closeBtn.click();
        return true;
    }
    document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', code: 'Escape', keyCode: 27, bubbles: true}));
    return false;
}"""


def _check_gemini_blocker(snapshot: dict, extra_text: str = "") -> None:
    text = (str(snapshot.get("text", "")) + "\n" + str(extra_text or "")).casefold()
    alerts = " ".join(str(a) for a in (snapshot.get("page_alerts") or [])).casefold()
    combined = text + "\n" + alerts
    if any(w in combined for w in ("verify you are human", "验证您是人类", "captcha", "安全验证", "人机验证")):
        raise RuntimeError("chatgpt_verification_required: 请在当前Chrome页面人工完成Gemini验证")
    if any(w in combined for w in (
        "you've reached", "reached your limit", "can't generate any more images",
        "达到图片生成", "达到图像生成", "达到使用上限", "无法生成更多图片", "生成图片次数已达上限",
        "try again later",
    )):
        raise RuntimeError("chatgpt_image_limit_reached: Gemini 账号生图限流，保留页面等待冷却")
    if not snapshot.get("editors") and any(
        str(b.get("text", "")).strip().casefold() in {"登录", "登入", "sign in", "log in"}
        for b in (snapshot.get("buttons") or [])
    ):
        raise RuntimeError("chatgpt_login_required: 请在现有Chrome中登录Gemini后重跑")


def _attach_gemini_page(xbot, target_url: str, *, open_if_missing: bool = True):
    """Attach to an existing Gemini fixed conversation tab (even if URL has query params)."""
    try:
        return xbot.web.get(
            url=target_url + "*",
            mode="chrome",
            use_wildcard=True,
            open_page=False,
            load_timeout=0,
            silent_running=True,
        )
    except Exception as exc:
        msg = str(exc).replace("\r\n", "\n")
        if not open_if_missing and not msg.startswith(SYSTEM_PAGE_DEBUGGER_ERROR):
            raise
        if not re.search(r"\bCode:108\b", msg) and not msg.startswith(SYSTEM_PAGE_DEBUGGER_ERROR) and not open_if_missing:
            raise
        page = xbot.web.get(
            url=target_url,
            mode="chrome",
            use_wildcard=False,
            open_page=True,
            page_url=target_url,
            load_timeout=0,
            silent_running=True,
        )
        time.sleep(2.0)
        return page


GEMINI_EXPORT_BOUND_PNG = """function (element, argument) {
    const spec = JSON.parse(argument);
    const targetTurnKey = spec.turn_key || null;
    const expectedSrc = spec.src || null;
    let scope = document;
    if (targetTurnKey) {
        const containers = [...document.querySelectorAll('.conversation-container, conversation-container')];
        containers.forEach((c, i) => {
            const k = c.id || ('gemini-turn-' + i);
            if (k === targetTurnKey) scope = c.querySelector('model-response') || c;
        });
    }
    const imgs = [...scope.querySelectorAll('generated-image img, single-image img, img')]
        .filter(e => {
            const src = e.currentSrc || e.src || '';
            return e.complete && e.naturalWidth >= 512 && e.naturalHeight >= 512 && (!expectedSrc || src === expectedSrc);
        });
    if (!imgs.length) return JSON.stringify({status: 'MISSING'});
    const img = imgs[0];
    try {
        const canvas = document.createElement('canvas');
        canvas.width = img.naturalWidth;
        canvas.height = img.naturalHeight;
        const ctx = canvas.getContext('2d');
        ctx.drawImage(img, 0, 0);
        const data = canvas.toDataURL('image/png');
        return JSON.stringify({
            status: 'READY',
            src: img.currentSrc || img.src || '',
            width: img.naturalWidth,
            height: img.naturalHeight,
            data: data
        });
    } catch (err) {
        return JSON.stringify({status: 'CANVAS_ERROR', error: String(err)});
    }
}"""


def _download_gemini_image(page, legacy, request: dict, turn_key: str, expected_src: str | None = None) -> dict:
    check_gemini_conversation(page, request)
    directory = Path(request["download_dir"]).resolve()
    if not directory.is_dir():
        raise RuntimeError("chatgpt_download_job_missing")

    # Primary: direct lossless natural-pixel PNG export from the verified same-origin blob/image
    target_png = directory / "chatgpt_background.png"
    if target_png.exists() or target_png.is_symlink():
        raise RuntimeError("chatgpt_download_destination_exists: 已有任务图片保留，不覆盖")
    exported = json.loads(page.execute_javascript(
        GEMINI_EXPORT_BOUND_PNG,
        argument=json.dumps({"turn_key": turn_key, "src": expected_src}),
    ))
    prefix = "data:image/png;base64,"
    if (exported.get("status") == "READY"
            and min(exported.get("width", 0), exported.get("height", 0)) >= 512
            and str(exported.get("data", "")).startswith(prefix)):
        pixels = base64.b64decode(exported["data"][len(prefix):], validate=True)
        if pixels.startswith(b"\x89PNG\r\n\x1a\n"):
            with target_png.open("xb") as output:
                output.write(pixels)
            return {
                "image": str(target_png.resolve()),
                "image_sha256": hashlib.sha256(pixels).hexdigest(),
                "conversation_url": fixed_gemini_url(page.get_url()),
                "download_mode": "gemini_bound_natural_pixels_png",
                "export_width": exported["width"],
                "export_height": exported["height"],
                "resized": False,
            }

    # Fallback: native browser download button
    folder = Path(request.get("browser_download_dir") or Path.home() / "Downloads").expanduser().resolve()
    if not folder.is_dir():
        raise RuntimeError("chatgpt_browser_download_dir_missing: 请检查浏览器实际下载目录")
    baseline = legacy.download_snapshot(folder)
    legacy.save_response(directory / "rpa_ui_state.json", {
        "identity": request["identity"],
        "execution_id": request.get("execution_id"),
        "status": "download_started",
        "conversation_url": fixed_gemini_url(page.get_url()),
        "browser_download_dir": str(folder),
        "download_baseline": baseline,
        "download_started_at": time.time(),
    })

    # Try inline download button first; if not found, open lightbox and click download there.
    res = json.loads(page.execute_javascript(
        GEMINI_CLICK_DOWNLOAD,
        argument=json.dumps({"turn_key": turn_key, "open_lightbox": True}),
    ))
    opened_lightbox = False
    if not res.get("clicked"):
        if res.get("opened_lightbox"):
            opened_lightbox = True
            time.sleep(1.0)
            res2 = json.loads(page.execute_javascript(
                GEMINI_CLICK_DOWNLOAD,
                argument=json.dumps({"turn_key": turn_key, "open_lightbox": False}),
            ))
            if not res2.get("clicked"):
                page.execute_javascript(GEMINI_CLOSE_LIGHTBOX)
                raise RuntimeError("chatgpt_control_not_unique:download:0; Gemini未找到下载按钮，浏览器已保留")
        else:
            raise RuntimeError("chatgpt_control_not_unique:download:0; Gemini未找到下载按钮，浏览器已保留")

    deadline = time.monotonic() + float(request.get("download_timeout_s", 120))
    candidate, stable_since = None, None
    try:
        while time.monotonic() < deadline:
            current = legacy.download_snapshot(folder)
            changed = [(name, stat) for name, stat in current.items() if baseline.get(name) != stat]
            if len(changed) > 1:
                raise RuntimeError("chatgpt_download_multiple_candidates: 新增图片不唯一，请人工确认；不再次点击下载")
            if changed and changed[0][1][0] > 0 and not (folder / (changed[0][0] + ".crdownload")).exists():
                if changed[0] != candidate:
                    candidate, stable_since = changed[0], time.monotonic()
                elif time.monotonic() - stable_since >= 2:
                    source = folder / candidate[0]
                    target = directory / ("chatgpt_background" + source.suffix.lower())
                    if target.exists():
                        raise RuntimeError("chatgpt_download_destination_exists: 已有任务图片保留，不覆盖")
                    with target.open("xb") as output, source.open("rb") as original:
                        shutil.copyfileobj(original, output)
                    if legacy.download_snapshot(folder).get(source.name) != candidate[1]:
                        raise RuntimeError("chatgpt_download_changed_during_copy: 保留文件供人工检查")
                    return {
                        "image": str(target.resolve()),
                        "image_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                        "browser_download_path": str(source.resolve()),
                        "conversation_url": fixed_gemini_url(page.get_url()),
                        "download_mode": "gemini_native_download",
                    }
            else:
                candidate, stable_since = None, None
            time.sleep(0.5)
        raise RuntimeError("chatgpt_download_timeout: 未确认唯一完整Gemini图片，请检查页面与下载目录；不再次点击下载")
    finally:
        if opened_lightbox:
            try:
                page.execute_javascript(GEMINI_CLOSE_LIGHTBOX)
            except Exception:
                pass


def run_gemini(legacy, request_path: Path, request: dict, *, download_only: bool = False) -> dict:
    import xbot

    response = {
        "identity": request["identity"],
        "execution_id": request["execution_id"],
        "status": "failed",
        "handler_fingerprint": HANDLER_FINGERPRINT,
    }
    try:
        target_url = fixed_gemini_url(request["chatgpt_url"])
        page = _attach_gemini_page(xbot, target_url, open_if_missing=(request.get("action") in {"probe", "generate"}))
        deadline = time.monotonic() + 30
        while True:
            try:
                canonical = check_gemini_conversation(page, request)
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        response["conversation_url"] = canonical

        snapshot = json.loads(page.execute_javascript(GEMINI_SNAPSHOT))
        # Wait briefly for Gemini SPA to hydrate conversation history (turns/title)
        hydrate_deadline = time.monotonic() + 12
        while time.monotonic() < hydrate_deadline:
            if snapshot.get("editors") and (snapshot.get("turn_keys") or snapshot.get("title", "").strip() != "Google Gemini"):
                break
            time.sleep(0.8)
            snapshot = json.loads(page.execute_javascript(GEMINI_SNAPSHOT))
        if request.get("action") == "probe":
            probe_deadline = time.monotonic() + 20
            while not snapshot.get("editors") and time.monotonic() < probe_deadline:
                time.sleep(1.0)
                snapshot = json.loads(page.execute_javascript(GEMINI_SNAPSHOT))
            response["snapshot"] = snapshot
            check_gemini_conversation(page, request)
            _check_gemini_blocker(snapshot)
            response.update(status="completed", snapshot=snapshot)
            legacy.save_response(request["response_path"], response)
            return response

        # Download-only recovery for a previously submitted Gemini request
        ui_state_path = request_path.parent / "rpa_ui_state.json"
        if download_only or ui_state_path.is_file():
            evidence = json.loads(page.execute_javascript(
                GEMINI_CHECK_UNSUBMITTED,
                argument=json.dumps(request, ensure_ascii=False),
            ))
            prompt_turn_key = evidence.get("prompt_turn_key")
            receipt_path = request_path.parent / "rpa_submit_receipt.json"
            if not prompt_turn_key and receipt_path.is_file():
                try:
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    baseline_keys = set(receipt.get("baseline_turn_keys") or [])
                    new_keys = [k for k in (evidence.get("turn_keys") or []) if k and k not in baseline_keys]
                    if len(new_keys) == 1:
                        prompt_turn_key = new_keys[0]
                    elif receipt.get("prompt_turn_key") in (evidence.get("turn_keys") or []):
                        prompt_turn_key = receipt.get("prompt_turn_key")
                except Exception:
                    pass
            if not prompt_turn_key:
                raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: Gemini 未确认已提交提示词轮次，保留页面不重发")
            candidate = json.loads(page.execute_javascript(
                GEMINI_CHECK_TURN_IMAGE,
                argument=json.dumps({"sources": [], "turn_keys": [], "prompt_turn_key": prompt_turn_key}),
            ))
            if candidate.get("count", 0) < 1 or not candidate.get("src"):
                raise RuntimeError("FACTORY_RPA_IMAGE_IDENTITY_UNCONFIRMED: Gemini 该轮未检测到已生成图片，保留页面不重发")
            downloaded = _download_gemini_image(page, legacy, request, prompt_turn_key, expected_src=candidate.get("src"))
            response.update(downloaded, status="completed", paid_requests=0, recovery="download_only")
            legacy.save_response(request["response_path"], response)
            return response

        # Normal generate flow
        ready_deadline = time.monotonic() + 30
        while True:
            snapshot = json.loads(page.execute_javascript(GEMINI_SNAPSHOT))
            _check_gemini_blocker(snapshot)
            if len(snapshot.get("editors") or []) == 1 and not snapshot["editors"][0].get("disabled"):
                break
            if time.monotonic() >= ready_deadline:
                raise RuntimeError("chatgpt_composer_not_ready: Gemini 输入框未就绪，提示词未发送")
            time.sleep(0.5)

        if str(snapshot["editors"][0].get("input_text", "")).strip():
            raise RuntimeError("chatgpt_existing_draft_preserved: Gemini 固定对话存在未发送草稿，保留内容请人工确认")

        before = json.loads(page.execute_javascript(
            GEMINI_CHECK_UNSUBMITTED,
            argument=json.dumps(request, ensure_ascii=False),
        ))
        if before.get("instruction_count", 0) != 0:
            raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: Gemini 固定对话已有相同提示词历史，未再次发送")

        baseline = {
            "sources": [img["src"] for img in (snapshot.get("images") or []) if img.get("src")],
            "turn_keys": list(before.get("turn_keys") or []),
        }
        legacy.save_response(ui_state_path, {
            "identity": request["identity"],
            "status": "input_in_progress",
            "conversation_url": canonical,
        })

        actual = page.execute_javascript(GEMINI_INSERT_TEXT, argument=request["instruction"])
        wanted_norm = re.sub(r"\n+", "\n", request["instruction"].replace("\r\n", "\n")).strip()
        actual_norm = re.sub(r"\n+", "\n", str(actual or "").replace("\r\n", "\n")).strip()
        if actual is None or actual_norm != wanted_norm:
            raise RuntimeError("chatgpt_paste_verification_failed: Gemini 输入结果未核对一致，不自动发送")
        print("[GEMINI INPUT] 完整提示词已核对", flush=True)

        check_gemini_conversation(page, request)
        legacy.save_response(ui_state_path, {
            "identity": request["identity"],
            "status": "submitting",
            "conversation_url": canonical,
        })

        # Wait briefly for send button to become enabled, then click once
        send_deadline = time.monotonic() + 15
        sent = False
        while time.monotonic() < send_deadline:
            res = json.loads(page.execute_javascript(GEMINI_CLICK_SEND))
            if res.get("clicked"):
                sent = True
                break
            time.sleep(0.5)
        if not sent:
            raise RuntimeError("UNKNOWN_EXTERNAL_REQUEST: Gemini 发送按钮未就绪，保留草稿未发送")

        legacy.save_response(ui_state_path, {
            "identity": request["identity"],
            "status": "submitted",
            "conversation_url": canonical,
        })

        # Confirm prompt turn appeared in conversation
        ack_deadline = time.monotonic() + 30
        prompt_turn_key = None
        while time.monotonic() < ack_deadline:
            after = json.loads(page.execute_javascript(
                GEMINI_CHECK_UNSUBMITTED,
                argument=json.dumps(request, ensure_ascii=False),
            ))
            tk = after.get("prompt_turn_key")
            if tk and tk not in baseline["turn_keys"]:
                prompt_turn_key = tk
                break
            time.sleep(0.5)

        legacy.save_response(request_path.parent / "rpa_submit_receipt.json", {
            "identity": request["identity"],
            "execution_id": request["execution_id"],
            "conversation_url": canonical,
            "status": "acknowledged" if prompt_turn_key else "submitted_unacked",
            "baseline_turn_keys": baseline["turn_keys"],
            "prompt_turn_key": prompt_turn_key,
            "acknowledged_at": time.time(),
        })

        # Wait for Gemini to finish generating the image in the new turn
        gen_deadline = time.monotonic() + float(request.get("timeout_s", 600))
        candidate_src = None
        candidate_turn = prompt_turn_key
        stable_since = None
        while time.monotonic() < gen_deadline:
            check_gemini_conversation(page, request)
            snap = json.loads(page.execute_javascript(GEMINI_SNAPSHOT))
            cand = json.loads(page.execute_javascript(
                GEMINI_CHECK_TURN_IMAGE,
                argument=json.dumps({**baseline, "prompt_turn_key": prompt_turn_key}),
            ))
            _check_gemini_blocker(snap, extra_text=cand.get("response_text", ""))
            if cand.get("turn_key"):
                candidate_turn = cand["turn_key"]
            if cand.get("src") and not cand.get("generating"):
                if cand["src"] == candidate_src:
                    if time.monotonic() - stable_since >= 4:
                        break
                else:
                    candidate_src = cand["src"]
                    stable_since = time.monotonic()
            else:
                candidate_src = None
                stable_since = None
            print("[GEMINI WAIT] 等待背景图片生成完成", flush=True)
            time.sleep(3)
        else:
            raise RuntimeError("chatgpt_image_timeout: Gemini 生图超时，对话已保留，不自动重发")

        downloaded = _download_gemini_image(page, legacy, request, candidate_turn or prompt_turn_key, expected_src=candidate_src)
        response.update(downloaded, status="completed", generated_turn_key=candidate_turn, generated_src=candidate_src)
    except Exception as exc:
        response["error"] = str(exc)[:1200]
    legacy.save_response(request["response_path"], response)
    if response["status"] != "completed":
        print("[GEMINI RPA WAITING] 当前票据未完成；回执已保存，不重发未知请求", flush=True)
    return response
