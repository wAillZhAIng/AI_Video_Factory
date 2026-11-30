"""Inspect an existing TikTok page without opening or navigating a tab."""
import json
import logging
import sys
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

if __package__:
    from .browser_prepare_worker import inspect_tiktok_page
else:
    from browser_prepare_worker import inspect_tiktok_page


class InspectionFailure(RuntimeError):
    def __init__(self, stage, cause):
        self.stage, self.cause = stage, cause
        super().__init__("TIKTOK_INSPECTION_TRANSPORT_FAILURE")


class InspectionSocket:
    def __init__(self, socket, deadline):
        self.socket, self.deadline = socket, deadline

    def bound_wait(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("TIKTOK_INSPECTION_DEADLINE")
        self.socket.settimeout(min(2, remaining))

    def recv(self, size):
        self.bound_wait()
        return self.socket.recv(size)

    def sendall(self, data):
        self.bound_wait()
        return self.socket.sendall(data)

    def close(self):
        self.socket.close()


class InspectionTransport:
    def __init__(self, transport, deadline):
        self.transport, self.deadline = transport, deadline
        self.stage = "connect"
        self.transport._socket = InspectionSocket(transport._socket, deadline)

    def command(self, method, params=None):
        self.stage = method
        try:
            self.transport._socket.bound_wait()
            result = self.transport.command(method, params)
            self.transport._socket.bound_wait()
            return result
        except (OSError, RuntimeError) as exc:
            raise InspectionFailure(method, type(exc).__name__) from exc

    def close(self):
        self.transport.close()


def _tiktok_targets(pages):
    return [item for item in pages if item.get("type") == "page" and ((urlsplit(item.get("url", "")).hostname or "") == "tiktok.com"
        or (urlsplit(item.get("url", "")).hostname or "").endswith(".tiktok.com"))][:2]


def inspect_existing_targets(pages, client, page_factory, verification_type, *, deadline):
    targets = _tiktok_targets(pages)
    if not targets:
        return {"status": "WAITING_MANUAL", "error_code": "TIKTOK_PAGE_MISSING", "page_count": sum(item.get("type") == "page" for item in pages),
                "message": "原 Chrome 已连接，但没有 TikTok 页面；点击恢复采集环境，复用原 Profile 打开页面后检查登录"}
    failures = []
    for target in targets:
        if time.monotonic() >= deadline:
            break
        current, stage = None, "connect"
        try:
            current = page_factory(target, deadline)
            stage = "verification"
            client._check_verification(current)
            stage = "dom"
            diagnostic = inspect_tiktok_page(current)
            stage = "login"
            if diagnostic["login_page"] or client._needs_tiktok_login(current):
                return {"status": "WAITING_MANUAL", "error_code": "LOGIN_REQUIRED", "message": "TikTok 显示登录页或按钮，请在原 Chrome 窗口登录", **diagnostic}
            if not diagnostic["positive_tiktok_page"]:
                return {"status": "WAITING_MANUAL", "error_code": "TIKTOK_PAGE_NOT_CONFIRMED", "message": "当前标签页未提供真实可用 TikTok 页面证据，请检查原 Chrome 页面", **diagnostic}
            return {"status": "READY", "message": "当前 TikTok 真实页面通过登录与验证码检查", "search_executed": False,
                    "transport_failures": failures, **diagnostic}
        except verification_type:
            return {"status": "WAITING_MANUAL", "error_code": "CAPTCHA_REQUIRED", "message": "TikTok 需要人工完成验证码，现有页面已保留"}
        except InspectionFailure as exc:
            failures.append({"target_id": str(target.get("id", ""))[:80], "stage": exc.stage,
                             "cause": exc.cause, "transport": "local_cdp"})
        except OSError as exc:
            failures.append({"target_id": str(target.get("id", ""))[:80], "stage": stage,
                             "cause": type(exc).__name__, "transport": "local_cdp"})
        finally:
            if current is not None:
                current._transport.close()
    return {"status": "WAITING_MANUAL", "error_code": "TIKTOK_PAGE_UNRESPONSIVE", "checks": failures,
            "message": "最多两个现有 TikTok 标签页均未在有界时间内响应；请在原 Chrome 检查页面后重新检测，不需要重建 Profile",
            "search_executed": False, "paid_requests": 0}


def main():
    root = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(root))
    from src.config import load_config
    config = load_config(root / "config.yaml")
    endpoint = str(config["cdp_endpoint"]).rstrip("/")
    url = urlsplit(endpoint)
    if url.scheme != "http" or url.hostname != "127.0.0.1" or url.username or url.password:
        raise ValueError("EXISTING_LOCAL_CDP_REQUIRED")
    deadline = time.monotonic() + 13
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(endpoint + "/json/list", timeout=3) as response:
        pages = json.load(response)
    if not _tiktok_targets(pages):
        return inspect_existing_targets(pages, None, None, RuntimeError, deadline=deadline)
    from src.browser import BrowserClient, VerificationRequired
    from src.cdp import CDPPage, _WebSocket
    client = BrowserClient(config, root, logging.getLogger("readiness"))
    def page_factory(target, deadline):
        # The legacy constructor floors socket waits at five seconds. This read-only
        # adapter keeps its CDPPage API while bounding only the inspection transport.
        page = CDPPage.__new__(CDPPage)
        page.target_id, page._default_timeout = str(target["id"]), 2000
        target_deadline = min(deadline, time.monotonic()+5)
        transport = _WebSocket(str(target["webSocketDebuggerUrl"]), timeout=min(2, max(.1, deadline-time.monotonic())))
        page._transport = InspectionTransport(transport, target_deadline)
        try:
            page._transport.command("Page.enable")
            page._transport.command("Runtime.enable")
        except InspectionFailure:
            page._transport.close()
            raise
        return page
    return inspect_existing_targets(pages, client, page_factory, VerificationRequired, deadline=deadline)


if __name__ == "__main__":
    try:
        result = main()
    except Exception as exc:
        result = {"status": "WAITING_MANUAL", "error_code": "TIKTOK_CDP_" + type(exc).__name__.upper(),
                  "message": "原浏览器 CDP 检查失败；错误类型=" + type(exc).__name__, "search_executed": False, "paid_requests": 0}
    print(json.dumps(result, ensure_ascii=False))
