import unittest
from unittest.mock import Mock, patch
from src.cdp import CDPPage


class NavigationTests(unittest.TestCase):
    def page(self):
        page = CDPPage.__new__(CDPPage)
        page._default_timeout = 1000
        page._transport = Mock()
        return page

    def test_reports_navigation_failure_instead_of_success_on_blank_page(self):
        page = self.page()
        page._evaluate = Mock(return_value="about:blank")
        page._transport.command.return_value = {"errorText": "net::ERR_CONNECTION_CLOSED"}
        with self.assertRaisesRegex(RuntimeError, "ERR_CONNECTION_CLOSED"):
            page.goto("https://www.tiktok.com/")

    def test_waits_for_navigation_commit_before_accepting_ready_document(self):
        page = self.page()
        page._transport.command.return_value = {"loaderId": "new-document"}
        page._evaluate = Mock(side_effect=["about:blank", "about:blank", "complete", "https://www.tiktok.com/", "interactive"])
        with patch("src.cdp.time.sleep"):
            page.goto("https://www.tiktok.com/")
        self.assertEqual(page._evaluate.call_count, 5)


    def test_first_aborted_blank_target_retries_once_then_waits_for_real_page(self):
        page = self.page()
        page._transport.command.side_effect = [{"errorText": "net::ERR_ABORTED"}, {"loaderId": "new-document"}]
        page._evaluate = Mock(side_effect=["about:blank", "about:blank", "https://www.tiktok.com/", "complete"])
        with patch("src.cdp.time.sleep"):
            page.goto("https://www.tiktok.com/", timeout=3000)
        self.assertEqual(page.navigation_retry_count, 1)
        self.assertEqual(page._transport.command.call_count, 2)

    def test_aborted_but_committed_same_origin_does_not_reload(self):
        page = self.page()
        page._transport.command.return_value = {"errorText": "net::ERR_ABORTED"}
        page._evaluate = Mock(side_effect=["about:blank", "https://www.tiktok.com/login", "complete"])
        with patch("src.cdp.time.sleep"):
            page.goto("https://www.tiktok.com/", timeout=3000)
        self.assertEqual(page._transport.command.call_count, 1)
        self.assertEqual(page.navigation_retry_count, 0)

    def test_repeated_abort_is_bounded_and_never_becomes_success(self):
        page = self.page()
        page._transport.command.return_value = {"errorText": "net::ERR_ABORTED"}
        page._evaluate = Mock(return_value="about:blank")
        with patch("src.cdp.time.sleep"), self.assertRaisesRegex(RuntimeError, "ERR_ABORTED"):
            page.goto("https://www.tiktok.com/", timeout=3000)
        self.assertEqual(page._transport.command.call_count, 2)

    def test_other_origin_after_abort_is_not_accepted_as_navigation_success(self):
        page = self.page()
        page._transport.command.side_effect = [{"errorText": "net::ERR_ABORTED"}, {"errorText": "net::ERR_CONNECTION_CLOSED"}]
        page._evaluate = Mock(side_effect=["about:blank", "https://other.example/"])
        with patch("src.cdp.time.sleep"), self.assertRaisesRegex(RuntimeError, "ERR_CONNECTION_CLOSED"):
            page.goto("https://www.tiktok.com/", timeout=3000)
        self.assertEqual(page._transport.command.call_count, 2)


if __name__ == "__main__":
    unittest.main()
