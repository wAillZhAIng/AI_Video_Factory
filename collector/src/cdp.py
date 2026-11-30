from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def _http_json(endpoint: str, path: str, method: str = "GET") -> Any:
    request = urllib.request.Request(endpoint.rstrip("/") + path, method=method)
    # macOS may expose a system HTTP proxy that is appropriate for TikTok but
    # cannot proxy Chrome's localhost DevTools endpoint.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


class _WebSocket:
    """Small synchronous WebSocket client for Chrome's local CDP endpoint."""

    def __init__(self, url: str, timeout: float = 30.0):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
            raise ValueError(f"unsupported CDP websocket URL: {url}")
        self._socket = socket.create_connection((parsed.hostname, parsed.port or (443 if parsed.scheme == "wss" else 80)), timeout=timeout)
        self._socket.settimeout(timeout)
        if parsed.scheme == "wss":
            raise ValueError("wss CDP endpoints are not supported")
        path = parsed.path or "/"
        if parsed.query:
            path += f"?{parsed.query}"
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port or 80}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._socket.sendall(request)
        response = self._read_http_headers()
        if not response.startswith(b"HTTP/1.1 101"):
            self.close()
            raise RuntimeError(f"CDP websocket handshake failed: {response[:200]!r}")
        self._next_id = 0

    def _read_http_headers(self) -> bytes:
        data = bytearray()
        while b"\r\n\r\n" not in data:
            chunk = self._socket.recv(4096)
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > 64 * 1024:
                raise RuntimeError("CDP websocket handshake headers are too large")
        return bytes(data)

    def _read_exact(self, size: int) -> bytes:
        data = bytearray()
        while len(data) < size:
            chunk = self._socket.recv(size - len(data))
            if not chunk:
                raise RuntimeError("CDP websocket closed unexpectedly")
            data.extend(chunk)
        return bytes(data)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        length = len(payload)
        if length < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
        elif length <= 0xFFFF:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._socket.sendall(header + mask + masked)

    def _read_frame(self) -> tuple[bool, int, bytes]:
        first, second = struct.unpack("!BB", self._read_exact(2))
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        masked = bool(second & 0x80)
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        return bool(first & 0x80), first & 0x0F, payload

    def send(self, message: dict[str, Any]) -> None:
        self._send_frame(0x1, json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def receive(self) -> dict[str, Any]:
        parts: list[bytes] = []
        text_message = False
        while True:
            final, frame_opcode, payload = self._read_frame()
            if frame_opcode == 0x8:
                raise RuntimeError("CDP websocket closed")
            if frame_opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if frame_opcode == 0xA:
                continue
            if frame_opcode in {0x1, 0x0}:
                if frame_opcode == 0x1:
                    text_message = True
                parts.append(payload)
                if final and text_message:
                    return json.loads(b"".join(parts).decode("utf-8"))

    def command(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        command_id = self._next_id
        self.send({"id": command_id, "method": method, "params": params or {}})
        while True:
            response = self.receive()
            if response.get("id") != command_id:
                continue
            if "error" in response:
                error = response["error"]
                raise RuntimeError(f"CDP {method} failed: {error.get('message', error)}")
            return response.get("result", {})

    def close(self) -> None:
        if getattr(self, "_socket", None) is not None:
            try:
                self._send_frame(0x8, b"")
            except (OSError, RuntimeError):
                pass
            try:
                self._socket.close()
            finally:
                self._socket = None


def _visible_script(selector: str) -> str:
    visible = ":visible" in selector
    selector = selector.replace(":visible", "")
    return (
        "(() => {"
        f"const nodes = Array.from(document.querySelectorAll({json.dumps(selector)}));"
        "const visible = e => { const s = getComputedStyle(e); const r = e.getBoundingClientRect(); "
        "return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0' && r.width > 0 && r.height > 0; };"
        f"return nodes{'.filter(visible)' if visible else ''};"
        "})()"
    )


class CDPLocator:
    def __init__(self, page: "CDPPage", selector: str, index: int | None = None):
        self.page = page
        self.selector = selector
        self.index = index

    @property
    def first(self) -> "CDPLocator":
        return self.nth(0)

    def nth(self, index: int) -> "CDPLocator":
        return CDPLocator(self.page, self.selector, index)

    def _element_script(self, body: str) -> str:
        nodes = _visible_script(self.selector)
        return f"(() => {{ const nodes = {nodes}; const element = nodes[{self.index if self.index is not None else 0}]; if (!element) return null; {body} }})()"

    def count(self) -> int:
        return int(self.page._evaluate(f"({_visible_script(self.selector)}).length") or 0)

    def inner_text(self, timeout: int | None = None) -> str:
        return str(self.page._evaluate(self._element_script("return element.innerText || '';")) or "")

    def text_content(self, timeout: int | None = None) -> str | None:
        value = self.page._evaluate(self._element_script("return element.textContent;"))
        return None if value is None else str(value)

    def get_attribute(self, name: str, timeout: int | None = None) -> str | None:
        value = self.page._evaluate(self._element_script(f"return element.getAttribute({json.dumps(name)});"))
        return None if value is None else str(value)

    def evaluate_all(self, expression: str) -> Any:
        nodes = _visible_script(self.selector)
        return self.page._evaluate(f"(() => {{ const els = {nodes}; const fn = ({expression}); return fn(els); }})()")

    def all(self) -> list["CDPLocator"]:
        return [self.nth(index) for index in range(self.count())]


class CDPPage:
    def __init__(self, target: dict[str, Any], timeout_ms: int = 60_000):
        self.target_id = str(target["id"])
        self._transport = _WebSocket(str(target["webSocketDebuggerUrl"]), timeout=max(timeout_ms / 1000, 5))
        self._default_timeout = timeout_ms
        self._transport.command("Page.enable")
        self._transport.command("Runtime.enable")

    def _evaluate(self, expression: str) -> Any:
        result = self._transport.command(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True, "userGesture": True},
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            raise RuntimeError(details.get("text") or details.get("exception", {}).get("description", "CDP evaluation failed"))
        remote = result.get("result", {})
        if remote.get("subtype") == "error" or remote.get("description", "").startswith("Error"):
            raise RuntimeError(remote.get("description", "CDP evaluation failed"))
        if "value" in remote:
            return remote["value"]
        if remote.get("unserializableValue") == "undefined":
            return None
        return None

    def evaluate(self, expression: str, argument: Any = None) -> Any:
        if argument is None:
            script = f"({expression})()" if "=>" in expression or expression.lstrip().startswith("function") else expression
        else:
            script = f"({expression})({json.dumps(argument, ensure_ascii=False)})"
        result = self._transport.command(
            "Runtime.evaluate",
            {"expression": script, "returnByValue": True, "awaitPromise": True, "userGesture": True},
        )
        if result.get("exceptionDetails"):
            details = result["exceptionDetails"]
            raise RuntimeError(details.get("text") or details.get("exception", {}).get("description", "CDP evaluation failed"))
        remote = result.get("result", {})
        if remote.get("type") == "object" and remote.get("subtype") == "error":
            raise RuntimeError(remote.get("description", "CDP evaluation failed"))
        if "value" in remote:
            return remote["value"]
        return None

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int | None = None) -> None:
        timeout_s = (timeout or self._default_timeout) / 1000
        previous = self.url
        deadline = time.monotonic() + timeout_s
        self.navigation_retry_count = 0
        for attempt in range(2):
            navigation = self._transport.command("Page.navigate", {"url": url})
            error = navigation.get("errorText")
            if not error:
                break
            if (error != "net::ERR_ABORTED" or attempt or urllib.parse.urlsplit(url).scheme not in {"http", "https"}
                    or time.monotonic() + 0.5 >= deadline):
                raise RuntimeError("Chrome navigation failed: " + error)
            # A new macOS target can abort its first navigation while settling.
            # First let a committed same-origin redirect finish; otherwise retry
            # this URL once on the same target. Never loop or mask network errors.
            time.sleep(0.5)
            current = self.url
            if (current != previous and urllib.parse.urlsplit(current).netloc == urllib.parse.urlsplit(url).netloc
                    and self._evaluate("document.readyState") in {"interactive", "complete"}):
                return
            self.navigation_retry_count = 1
        while time.monotonic() < deadline:
            try:
                current = self.url
                state = self._evaluate("document.readyState")
                committed = current == url or current != previous
                if committed and current != "about:blank" and state in {"interactive", "complete"}:
                    return
            except RuntimeError:
                pass
            time.sleep(0.1)
        raise TimeoutError(f"timed out navigating to {url}")

    def wait_for_timeout(self, milliseconds: int) -> None:
        time.sleep(milliseconds / 1000)

    def set_default_timeout(self, timeout: int) -> None:
        self._default_timeout = timeout

    @property
    def url(self) -> str:
        return str(self._evaluate("location.href") or "")

    def title(self) -> str:
        return str(self._evaluate("document.title") or "")

    def content(self) -> str:
        return str(self._evaluate("document.documentElement ? document.documentElement.outerHTML : ''") or "")

    def capture_screenshot(self, clip: dict[str, float] | None = None) -> bytes:
        params: dict[str, Any] = {"format": "jpeg", "quality": 90, "captureBeyondViewport": False}
        if clip is not None:
            width = float(clip.get("width", 0))
            height = float(clip.get("height", 0))
            if width <= 0 or height <= 0:
                raise ValueError("screenshot clip must have a positive width and height")
            layout = self._transport.command("Page.getLayoutMetrics")
            viewport = layout.get("cssVisualViewport") or layout.get("visualViewport") or {}
            params["clip"] = {
                "x": float(clip.get("x", 0)) + float(viewport.get("pageX", 0)),
                "y": float(clip.get("y", 0)) + float(viewport.get("pageY", 0)),
                "width": width,
                "height": height,
                "scale": 1,
            }
        result = self._transport.command("Page.captureScreenshot", params)
        data = result.get("data")
        if not isinstance(data, str):
            raise RuntimeError("CDP Page.captureScreenshot returned no image data")
        return base64.b64decode(data)

    def set_download_path(self, download_path: str) -> None:
        self._transport.command("Page.setDownloadBehavior", {"behavior": "allow", "downloadPath": download_path})

    def hover_at(self, x: float, y: float) -> None:
        self._transport.command("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none", "buttons": 0, "pointerType": "mouse"})

    def click_at(self, x: float, y: float) -> None:
        params = {"x": x, "y": y, "button": "left", "pointerType": "mouse"}
        self.hover_at(x, y)
        self._transport.command("Input.dispatchMouseEvent", params | {"type": "mousePressed", "buttons": 1, "clickCount": 1})
        self._transport.command("Input.dispatchMouseEvent", params | {"type": "mouseReleased", "buttons": 0, "clickCount": 1})

    def fetch_bytes(self, url: str, max_bytes: int) -> bytes:
        result = self.evaluate(
            """async ({ url, maxBytes }) => {
                const response = await fetch(url, { credentials: 'include' });
                const bytes = new Uint8Array(await response.arrayBuffer());
                if (bytes.length > maxBytes) {
                    return { status: response.status, error: `response exceeds ${maxBytes} bytes` };
                }
                let binary = '';
                for (let offset = 0; offset < bytes.length; offset += 0x8000) {
                    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
                }
                return {
                    status: response.status,
                    contentType: response.headers.get('content-type') || '',
                    data: btoa(binary),
                };
            }""",
            {"url": url, "maxBytes": max_bytes},
        )
        if not isinstance(result, dict):
            raise RuntimeError("Tencent Docs export returned no response")
        status = int(result.get("status") or 0)
        if not 200 <= status < 300:
            raise RuntimeError(result.get("error") or f"Tencent Docs export returned HTTP {status}")
        encoded = result.get("data")
        if not isinstance(encoded, str):
            raise RuntimeError(result.get("error") or "Tencent Docs export returned no file data")
        return base64.b64decode(encoded)

    def locator(self, selector: str) -> CDPLocator:
        return CDPLocator(self, selector)

    def close(self) -> None:
        try:
            self._transport.close()
        finally:
            try:
                _http_json(self._endpoint, f"/json/close/{urllib.parse.quote(self.target_id)}")
            except Exception:
                pass

    def bind_endpoint(self, endpoint: str) -> None:
        self._endpoint = endpoint


class CDPContext:
    def __init__(self, endpoint: str):
        self.endpoint = endpoint.rstrip("/")

    def new_page(self) -> CDPPage:
        target = None
        try:
            target = _http_json(self.endpoint, "/json/new?about:blank", method="PUT")
        except urllib.error.HTTPError as exc:
            if exc.code != 405:
                raise
            target = _http_json(self.endpoint, "/json/new?about:blank")
        page = CDPPage(target)
        page.bind_endpoint(self.endpoint)
        return page


class CDPBrowser:
    def __init__(self, endpoint: str):
        self.endpoint = endpoint.rstrip("/")
        self.contexts = [CDPContext(self.endpoint)]

    def connect(self) -> None:
        _http_json(self.endpoint, "/json/version")

    def close(self) -> None:
        return None
