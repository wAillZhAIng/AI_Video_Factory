from __future__ import annotations

import logging
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from src.browser import BrowserClient, TransientNavigationError, VerificationRequired


class _Locator:
    def __init__(self, count: int):
        self._count = count

    def count(self) -> int:
        return self._count


class _Page:
    def __init__(self, count: int):
        self.count = count
        self.selector = ""

    def locator(self, selector: str) -> _Locator:
        self.selector = selector
        return _Locator(self.count)


class BrowserLoginStateTest(unittest.TestCase):
    def test_configured_local_port_is_used_to_start_chrome(self):
        client = BrowserClient(
            {"profile_path": "chrome-profile", "chrome_executable": __file__,
             "cdp_endpoint": "http://127.0.0.1:9322"}, Path("."), logging.getLogger("test_browser"))
        with patch("src.browser.subprocess.Popen") as launch, patch("src.browser.socket.create_connection") as connect:
            client._start_debug_chrome()
        self.assertIn("--remote-debugging-port=9322", launch.call_args.args[0])
        connect.assert_called_once_with(("127.0.0.1", 9322), timeout=0.5)

    def test_nonlocal_cdp_cannot_open_remote_browser_session(self):
        client = BrowserClient({"cdp_endpoint": "http://browser.example:9322"}, Path("."), logging.getLogger("test_browser"))
        with patch("src.browser.CDPBrowser") as browser:
            with self.assertRaisesRegex(ValueError, "localhost"):
                client.connect()
            browser.assert_not_called()

    def test_observed_tiktok_login_buttons_require_login(self) -> None:
        client = BrowserClient({"profile_path": "chrome-profile"}, Path("."), logging.getLogger("test_browser"))
        page = _Page(1)
        self.assertTrue(client._needs_tiktok_login(page))
        self.assertIn("top-right-login-button", page.selector)
        self.assertIn("top-right-action-bar-login-button", page.selector)

    def test_no_observed_login_button_means_signed_in(self) -> None:
        client = BrowserClient({"profile_path": "chrome-profile"}, Path("."), logging.getLogger("test_browser"))
        self.assertFalse(client._needs_tiktok_login(_Page(0)))

    def test_close_terminates_chrome_started_by_default_client(self) -> None:
        client = BrowserClient({"profile_path": "chrome-profile"}, Path("."), logging.getLogger("test_browser"))
        client.browser = Mock()
        client._chrome_process = Mock()
        client._chrome_process.poll.return_value = None

        client.close()

        client._chrome_process.terminate.assert_called_once_with()

    def test_close_keeps_started_chrome_for_explicit_reuse(self) -> None:
        client = BrowserClient({"profile_path": "chrome-profile", "keep_chrome_running": True}, Path("."), logging.getLogger("test_browser"))
        client.browser = Mock()
        client._chrome_process = Mock()
        client._chrome_process.poll.return_value = None

        client.close()

        client._chrome_process.terminate.assert_not_called()


    def test_unresolved_abort_preserves_page_for_manual_inspection(self):
        client = BrowserClient({"profile_path": "chrome-profile"}, Path("."), logging.getLogger("test_browser"))
        page = Mock()
        page.goto.side_effect = RuntimeError("Chrome navigation failed: net::ERR_ABORTED")
        client.context = Mock()
        client.context.new_page.return_value = page
        with self.assertRaisesRegex(RuntimeError, "ERR_ABORTED"):
            client.open("https://www.tiktok.com/")
        page.close.assert_not_called()
        self.assertIs(client._manual_page, page)

    def test_connection_closed_retries_same_url_in_fresh_page(self):
        client = BrowserClient({"profile_path": "chrome-profile"}, Path("."), logging.getLogger("test_browser"))
        first, second = Mock(), Mock()
        first.goto.side_effect = RuntimeError("Chrome navigation failed: net::ERR_CONNECTION_CLOSED")
        second.locator.return_value.inner_text.return_value = "TikTok video page"
        client.context = Mock()
        client.context.new_page.side_effect = [first, second]
        url = "https://www.tiktok.com/@author/video/1234"

        self.assertIs(client.open(url), second)

        for page in (first, second):
            page.goto.assert_called_once_with(url, wait_until="domcontentloaded", timeout=60000)
        first.close.assert_called_once_with()
        second.close.assert_not_called()

    def test_second_connection_failure_raises_stable_code_and_closes_both_pages(self):
        client = BrowserClient({"profile_path": "chrome-profile"}, Path("."), logging.getLogger("test_browser"))
        first, second = Mock(), Mock()
        client.context = Mock()
        client.context.new_page.side_effect = [first, second]
        for page in (first, second):
            page.goto.side_effect = RuntimeError("Chrome navigation failed: net::ERR_CONNECTION_CLOSED")

        with self.assertRaises(TransientNavigationError) as raised:
            client.open("https://www.tiktok.com/")

        self.assertEqual(raised.exception.code, "TIKTOK_NETWORK_ERR_CONNECTION_CLOSED")
        self.assertEqual(client.context.new_page.call_count, 2)
        for page in (first, second):
            page.close.assert_called_once_with()

    def test_retry_page_still_preserves_verification_challenge(self):
        client = BrowserClient({"profile_path": "chrome-profile"}, Path("."), logging.getLogger("test_browser"))
        first, second = Mock(), Mock()
        first.goto.side_effect = RuntimeError("Chrome navigation failed: net::ERR_CONNECTION_CLOSED")
        second.locator.return_value.inner_text.return_value = "Verify you are human"
        client.context = Mock()
        client.context.new_page.side_effect = [first, second]

        with self.assertRaises(VerificationRequired):
            client.open("https://www.tiktok.com/")

        first.close.assert_called_once_with()
        second.close.assert_not_called()
        self.assertIs(client._manual_page, second)


if __name__ == "__main__":
    unittest.main()
