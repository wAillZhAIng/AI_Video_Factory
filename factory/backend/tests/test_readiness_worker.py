import io
import json
import sys
import time
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

from app.integrations.legacy.readiness_worker import (
    InspectionFailure, InspectionSocket, InspectionTransport, inspect_existing_targets, main,
)


class ExistingTargetReadinessTests(unittest.TestCase):
    def setUp(self):
        self.targets = [{"id": str(i), "type": "page", "url": "https://www.tiktok.com/?token=unit-secret"} for i in range(3)]
        self.created = []
        self.login = self.captcha = False
        self.body = "TikTok For You Following Explore LIVE Upload Search Discover videos and creators"
        self.verification_type = type("VerificationRequired", (RuntimeError,), {})
        self.client = SimpleNamespace(_check_verification=self.verify, _needs_tiktok_login=lambda _: self.login)

    def verify(self, page):
        if self.captcha:
            raise self.verification_type("unit-secret")

    def page(self, target, deadline):
        result = SimpleNamespace(url=target["url"], title=lambda: "TikTok - Make Your Day",
            locator=lambda _: SimpleNamespace(inner_text=lambda **_: self.body),
            evaluate=lambda _: {"navigation_routes": ["/foryou", "/following"], "visible_video": False},
            _transport=SimpleNamespace(close=Mock()))
        self.created.append(result)
        return result

    def inspect(self, factory=None, targets=None):
        return inspect_existing_targets(self.targets if targets is None else targets, self.client,
            factory or self.page, self.verification_type, deadline=time.monotonic()+13)

    def test_frozen_first_target_falls_back_without_opening_or_navigating(self):
        calls = []
        def factory(target, deadline):
            calls.append(target["id"])
            if target["id"] == "0":
                raise InspectionFailure("Page.enable", "TimeoutError")
            return self.page(target, deadline)
        result = self.inspect(factory)
        self.assertEqual(result["status"], "READY")
        self.assertEqual(calls, ["0", "1"])
        self.assertEqual(result["transport_failures"], [{"target_id": "0", "stage": "Page.enable", "cause": "TimeoutError", "transport": "local_cdp"}])
        self.assertFalse(result["search_executed"])
        self.created[0]._transport.close.assert_called_once()
        self.assertNotIn("unit-secret", json.dumps(result))

    def test_two_frozen_targets_are_manual_unresponsive_and_third_is_not_inspected(self):
        factory = Mock(side_effect=TimeoutError("unit-secret traceback"))
        result = self.inspect(factory)
        self.assertEqual(result["error_code"], "TIKTOK_PAGE_UNRESPONSIVE")
        self.assertEqual(result["status"], "WAITING_MANUAL")
        self.assertEqual(factory.call_count, 2)
        self.assertEqual([row["cause"] for row in result["checks"]], ["TimeoutError"]*2)
        self.assertEqual(result["paid_requests"], 0)
        self.assertNotIn("unit-secret", json.dumps(result))

    def test_captcha_never_skips_to_another_healthy_tab(self):
        self.captcha = True
        result = self.inspect()
        self.assertEqual(result["error_code"], "CAPTCHA_REQUIRED")
        self.assertEqual(len(self.created), 1)
        self.created[0]._transport.close.assert_called_once()

    def test_login_never_skips_to_another_healthy_tab(self):
        self.login = True
        result = self.inspect()
        self.assertEqual(result["error_code"], "LOGIN_REQUIRED")
        self.assertEqual(len(self.created), 1)

    def test_readable_but_insufficient_dom_does_not_skip_evidence_gate(self):
        self.body = ""
        result = self.inspect()
        self.assertEqual(result["error_code"], "TIKTOK_PAGE_NOT_CONFIRMED")
        self.assertEqual(len(self.created), 1)
        self.assertFalse(result["positive_tiktok_page"])

    def test_missing_and_expired_deadline_never_connect(self):
        factory = Mock()
        result = self.inspect(factory, [{"type": "page", "url": "https://not-tiktok.com/"}])
        self.assertEqual(result["error_code"], "TIKTOK_PAGE_MISSING")
        factory.assert_not_called()
        result = inspect_existing_targets(self.targets, self.client, factory,
            self.verification_type, deadline=time.monotonic()-1)
        self.assertEqual(result["error_code"], "TIKTOK_PAGE_UNRESPONSIVE")
        factory.assert_not_called()

    def test_main_without_tiktok_target_does_not_import_browser_or_websocket(self):
        config = ModuleType("src.config")
        config.load_config = lambda _path: {"cdp_endpoint": "http://127.0.0.1:9222"}
        pages = [{"type": "page", "url": "https://not-tiktok.com/"},
            {"type": "page", "url": "https://example.com/tiktok.com"},
            {"type": "service_worker", "url": "https://www.tiktok.com/"}]
        opener = SimpleNamespace(open=Mock(return_value=io.BytesIO(json.dumps(pages).encode())))
        modules = {"src.config": config, "src.browser": None, "src.cdp": None}
        with patch.dict(sys.modules, modules), patch.object(sys, "path", sys.path.copy()), \
                patch.object(sys, "argv", ["readiness_worker.py", "/isolated-legacy"]), \
                patch("urllib.request.build_opener", return_value=opener):
            result = main()
        self.assertEqual(result["status"], "WAITING_MANUAL")
        self.assertEqual(result["error_code"], "TIKTOK_PAGE_MISSING")
        self.assertEqual(result["page_count"], 2)
        self.assertEqual(self.created, [])
        opener.open.assert_called_once_with("http://127.0.0.1:9222/json/list", timeout=3)

    def test_dom_programming_failure_is_not_treated_as_transport_fallback(self):
        self.client._check_verification = Mock(side_effect=RuntimeError("DOM programming failure"))
        with self.assertRaisesRegex(RuntimeError, "DOM programming"):
            self.inspect()
        self.assertEqual(len(self.created), 1)
        self.created[0]._transport.close.assert_called_once()


class InspectionDeadlineTests(unittest.TestCase):
    def test_each_receive_has_absolute_deadline_not_just_socket_idle_timeout(self):
        socket = SimpleNamespace(settimeout=Mock(), recv=Mock(return_value=b"event"), close=Mock(), sendall=Mock())
        bounded = InspectionSocket(socket, deadline=5)
        with patch("app.integrations.legacy.readiness_worker.time.monotonic", side_effect=[0, 4.9, 5]):
            self.assertEqual(bounded.recv(2), b"event")
            bounded.recv(2)
            with self.assertRaises(TimeoutError):
                bounded.recv(2)
        self.assertEqual(socket.recv.call_count, 2)
        self.assertEqual(socket.settimeout.call_args_list[0].args, (2,))
        self.assertLess(socket.settimeout.call_args_list[1].args[0], .11)

    def test_transport_records_cdp_stage_and_redacts_original_message(self):
        raw = SimpleNamespace(_socket=SimpleNamespace(settimeout=Mock(), close=Mock()),
            command=Mock(side_effect=TimeoutError("unit-secret")), close=Mock())
        bounded = InspectionTransport(raw, deadline=time.monotonic()+5)
        with self.assertRaises(InspectionFailure) as caught:
            bounded.command("Page.enable")
        self.assertEqual(caught.exception.stage, "Page.enable")
        self.assertEqual(caught.exception.cause, "TimeoutError")
        self.assertNotIn("unit-secret", str(caught.exception))

    def test_deadline_is_checked_before_command_and_after_slow_response(self):
        raw = SimpleNamespace(_socket=SimpleNamespace(settimeout=Mock()), command=Mock(return_value={}), close=Mock())
        bounded = InspectionTransport(raw, deadline=5)
        with patch("app.integrations.legacy.readiness_worker.time.monotonic", return_value=6):
            with self.assertRaises(InspectionFailure):
                bounded.command("Runtime.enable")
        raw.command.assert_not_called()
        with patch("app.integrations.legacy.readiness_worker.time.monotonic", side_effect=[4, 6]):
            with self.assertRaises(InspectionFailure):
                bounded.command("Runtime.enable")
        raw.command.assert_called_once()


if __name__ == "__main__":
    unittest.main()
