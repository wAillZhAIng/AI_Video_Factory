from __future__ import annotations

import json
import logging
import socket
import subprocess
import time
from urllib.parse import urlsplit
from pathlib import Path
from typing import Any

from .cdp import CDPBrowser, CDPPage


class VerificationRequired(RuntimeError):
    pass


class LoginRequired(RuntimeError):
    pass


class TransientNavigationError(RuntimeError):
    code = "TIKTOK_NETWORK_ERR_CONNECTION_CLOSED"


_LOGIN_BUTTONS = "#top-right-login-button:visible, #top-right-action-bar-login-button:visible"
_CONNECTION_CLOSED = "Chrome navigation failed: net::ERR_CONNECTION_CLOSED"


class BrowserClient:
    def __init__(self, config: dict[str, Any], root: Path, logger: logging.Logger):
        self.config = config
        self.root = root
        self.logger = logger
        self.browser: CDPBrowser | None = None
        self.context = None
        self._chrome_process: subprocess.Popen[bytes] | None = None
        self._manual_page: CDPPage | None = None
        self._manual_action_required = False
        self.keep_chrome_running = bool(config.get("keep_chrome_running", False))

    def _debug_target(self) -> tuple[str, int]:
        endpoint = urlsplit(str(self.config["cdp_endpoint"]))
        if (endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "localhost"}
                or endpoint.username or endpoint.password or endpoint.path not in {"", "/"}
                or endpoint.query or endpoint.fragment or not endpoint.port):
            raise ValueError("Chrome CDP must be an explicit localhost HTTP port")
        return endpoint.hostname, endpoint.port

    def _connect(self) -> None:
        self._debug_target()
        endpoint = str(self.config["cdp_endpoint"])
        self.browser = CDPBrowser(endpoint)
        try:
            self.browser.connect()
        except Exception:
            self._start_debug_chrome()
            self.browser = CDPBrowser(endpoint)
            try:
                self.browser.connect()
            except Exception as exc:
                raise RuntimeError(f"unable to connect to Chrome CDP at {endpoint}: {exc}") from exc
        self.context = self.browser.contexts[0]

    def _start_debug_chrome(self) -> None:
        profile = Path(self.config["profile_path"]).resolve()
        chrome = Path(self.config.get("chrome_executable") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        host, port = self._debug_target()
        if not chrome.is_file():
            raise RuntimeError(f"Google Chrome not found at {chrome}")
        self.logger.info("starting existing Chrome profile with localhost CDP: %s", profile)
        self._chrome_process = subprocess.Popen(
            [str(chrome), f"--user-data-dir={profile}", f"--remote-debugging-port={port}", "--no-first-run", "--no-default-browser-check"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                with socket.create_connection((host, int(port)), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.5)
        raise RuntimeError("Chrome did not expose localhost CDP; close the existing Chrome window and retry, preserving the profile")

    def connect(self) -> "BrowserClient":
        self._connect()
        return self

    def _check_verification(self, page: CDPPage) -> None:
        text = page.locator("body").inner_text(timeout=5000).casefold()
        markers = ("captcha", "安全验证", "验证后继续", "验证您不是机器人", "verify you are human", "robot check")
        if any(marker.casefold() in text for marker in markers):
            raise VerificationRequired("TikTok presented a verification challenge; complete it manually in the preserved Chrome window")

    def check_for_verification(self, page: CDPPage) -> None:
        try:
            self._check_verification(page)
        except VerificationRequired:
            self._preserve_manual_page(page)
            raise

    def _preserve_manual_page(self, page: CDPPage) -> None:
        self._manual_page = page
        self._manual_action_required = True

    def preserve_manual_page(self, page: CDPPage) -> None:
        self._preserve_manual_page(page)

    def _needs_tiktok_login(self, page: CDPPage) -> bool:
        return bool(page.locator(_LOGIN_BUTTONS).count())

    def ensure_tiktok_search_login(self) -> None:
        if self.context is None:
            self.connect()
        page = self.context.new_page()
        page.set_default_timeout(int(self.config.get("search_timeout_ms", 60000)))
        try:
            page.goto("https://www.tiktok.com/", wait_until="domcontentloaded", timeout=int(self.config.get("search_timeout_ms", 60000)))
            page.wait_for_timeout(int(self.config.get("page_wait_ms", 7000)))
            self._check_verification(page)
            if self._needs_tiktok_login(page):
                page.goto("https://www.tiktok.com/login", wait_until="domcontentloaded", timeout=int(self.config.get("search_timeout_ms", 60000)))
                page.wait_for_timeout(int(self.config.get("page_wait_ms", 7000)))
                self._preserve_manual_page(page)
                profile = Path(self.config["profile_path"]).resolve()
                raise LoginRequired(
                    f"TikTok is not signed in. Log in once in the preserved Chrome window using {profile}, then rerun python run.py. "
                    "Chrome keeps the session in that profile; this project does not store passwords or export cookies."
                )
        except (LoginRequired, VerificationRequired):
            self._preserve_manual_page(page)
            raise
        except Exception:
            self.close_page(page)
            raise
        else:
            self.close_page(page)

    def open(self, url: str) -> CDPPage:
        if self.context is None:
            self.connect()
        try:
            return self._open_page(url)
        except TransientNavigationError:
            # A fresh tab can recover a closed connection before any processing starts.
            self.logger.info("Retrying Chrome navigation once after net::ERR_CONNECTION_CLOSED")
            return self._open_page(url)

    def _open_page(self, url: str) -> CDPPage:
        page = self.context.new_page()
        timeout = int(self.config.get("search_timeout_ms", 60000))
        page.set_default_timeout(timeout)
        try:
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            except RuntimeError as exc:
                if str(exc) == _CONNECTION_CLOSED:
                    raise TransientNavigationError(_CONNECTION_CLOSED) from exc
                raise
            page.wait_for_timeout(int(self.config.get("page_wait_ms", 7000)))
            self._check_verification(page)
            return page
        except (VerificationRequired, LoginRequired):
            self._preserve_manual_page(page)
            raise
        except Exception as exc:
            if "net::ERR_ABORTED" in str(exc):
                self._preserve_manual_page(page)
            else:
                self.close_page(page)
            raise

    def save_debug(self, page: CDPPage, name: str) -> Path:
        debug_dir = Path(self.config["data_dir"]) / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        stem = "".join(char if char.isalnum() or char in "-_" else "_" for char in name)[:80]
        path = debug_dir / f"{stem}.json"
        payload = {"url": page.url, "title": page.title(), "body": page.locator("body").inner_text(timeout=5000), "html": page.content()}
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def close_page(self, page: CDPPage | None) -> None:
        if page is not None and page is not self._manual_page:
            try:
                page.close()
            except Exception:
                pass

    def close(self) -> None:
        if self.browser is not None:
            self.browser.close()
            self.browser = None
        if self._chrome_process is not None and self._chrome_process.poll() is None:
            if self._manual_action_required or self.keep_chrome_running:
                reason = "manual login or verification" if self._manual_action_required else "reuse by automation"
                self.logger.info("keeping Chrome open for %s", reason)
            else:
                self._chrome_process.terminate()
