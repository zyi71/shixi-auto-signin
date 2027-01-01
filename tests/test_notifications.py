from contextlib import redirect_stdout
from datetime import datetime, timedelta
import base64
import hashlib
import hmac
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import opener


WEBHOOK = "https://oapi.dingtalk.com/robot/send?access_token=fixture-token"
SECRET = "SECfixture-signing-secret"


class NotificationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        environment = {
            "SHIXI_DINGTALK_WEBHOOK": WEBHOOK,
            "SHIXI_DINGTALK_SECRET": SECRET,
            "SHIXI_USERNAME": "notification-fixture",
            "SHIXI_PASSWORD": "fixture-password",
            "SHIXI_LATITUDE": "",
            "SHIXI_LONGITUDE": "",
        }
        settings = patch.dict(os.environ, environment)
        settings.start()
        self.addCleanup(settings.stop)
        self.now = datetime(2027, 1, 1, 18, 0, tzinfo=opener.SCHOOL_TIMEZONE)
        clock = patch.object(opener, "school_now", return_value=self.now)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        transport = patch.object(opener, "urlopen")
        self.transport = transport.start()
        self.addCleanup(transport.stop)
        self.response = MagicMock()
        self.response.__enter__.return_value.read.return_value = b'{"errcode":0,"errmsg":"ok"}'
        self.transport.return_value = self.response

    def result(self, slot=1, status="signed"):
        return {
            "status": status, "mode": "submit", "slot": slot,
            "message": "已核对当天该次签到记录。",
            "attendance": [
                {"slot": 1, "signed": True, "time": "2027-01-01 09:00:12"},
                {
                    "slot": 2, "signed": slot == 2,
                    "time": "2027-01-01 18:00:15" if slot == 2 else None,
                },
            ],
        }

    def main(self, *arguments):
        output = io.StringIO()
        with redirect_stdout(output):
            code = opener.main([
                "--env-file", str(self.data / "unused.env"),
                "--data-dir", str(self.data), *arguments,
            ])
        serialized = output.getvalue()
        self.assertNotIn("fixture-token", serialized)
        self.assertNotIn(SECRET, serialized)
        return code, json.loads(serialized)

    def test_signed_utf8_message_and_success_response(self):
        with patch.object(opener.time, "time", return_value=1700000000):
            notification = opener.notify_dingtalk(self.result(slot=2), self.data)
        self.assertEqual(notification, {"status": "sent"})
        request = self.transport.call_args.args[0]
        query = parse_qs(urlsplit(request.full_url).query)
        expected = hmac.new(
            SECRET.encode(), ("1700000000000\n" + SECRET).encode(), hashlib.sha256
        ).digest()
        self.assertEqual(query["timestamp"], ["1700000000000"])
        self.assertEqual(query["sign"], [base64.b64encode(expected).decode()])
        self.assertEqual(query["access_token"], ["fixture-token"])
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(self.transport.call_args.kwargs["timeout"], 15)
        payload = json.loads(request.data)
        self.assertEqual(payload["msgtype"], "text")
        self.assertEqual(payload["at"], {"isAtAll": False})
        self.assertIn("执行状态 签到成功", payload["text"]["content"])
        self.assertIn("第二次签到 已完成 2027-01-01 18:00:15", payload["text"]["content"])
        history = (self.data / "notifications.json").read_text(encoding="utf-8")
        self.assertNotIn("fixture-token", history)
        self.assertNotIn(SECRET, history)

    def test_webhook_without_signing_secret(self):
        with patch.dict(os.environ, {"SHIXI_DINGTALK_SECRET": ""}):
            notification = opener.notify_dingtalk(self.result(), self.data)
        self.assertEqual(notification["status"], "sent")
        query = parse_qs(urlsplit(self.transport.call_args.args[0].full_url).query)
        self.assertNotIn("sign", query)
        self.assertNotIn("timestamp", query)

    def test_success_and_already_signed_share_delivery_history(self):
        self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "sent")
        repeated = self.result(status="already_signed")
        repeated["message"] = "当天该次签到已完成。"
        self.assertEqual(opener.notify_dingtalk(repeated, self.data)["status"], "already_sent")
        self.assertEqual(opener.notify_dingtalk(self.result(slot=2), self.data)["status"], "sent")
        self.assertEqual(self.transport.call_count, 2)

    def test_failure_is_reported_once_and_recovery_is_reported(self):
        failure = {
            "status": "login_failed", "mode": "submit", "slot": 1,
            "message": "学校返回账号或密码有误。", "stage": "logging_in",
        }
        self.assertEqual(opener.notify_dingtalk(failure, self.data)["status"], "sent")
        message = json.loads(self.transport.call_args.args[0].data)["text"]["content"]
        self.assertIn("签到异常", message)
        self.assertIn(failure["message"], message)
        self.assertEqual(opener.notify_dingtalk(failure, self.data)["status"], "already_sent")
        self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "sent")
        self.assertEqual(self.transport.call_count, 2)

    def test_status_query_pushes_updated_daily_records(self):
        first = self.result(status="opened")
        first.update(mode="open", slot=None)
        self.assertEqual(opener.notify_dingtalk(first, self.data)["status"], "sent")
        self.assertEqual(opener.notify_dingtalk(first, self.data)["status"], "already_sent")
        updated = self.result(slot=2, status="opened")
        updated.update(mode="open", slot=None)
        self.assertEqual(opener.notify_dingtalk(updated, self.data)["status"], "sent")
        self.assertEqual(self.transport.call_count, 2)

    def test_failed_delivery_can_be_retried(self):
        self.transport.side_effect = [URLError(WEBHOOK + SECRET), self.response]
        failed = opener.notify_dingtalk(self.result(), self.data)
        self.assertEqual(failed["status"], "failed")
        self.assertNotIn("fixture-token", json.dumps(failed))
        self.assertNotIn(SECRET, json.dumps(failed))
        self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "sent")
        self.assertEqual(self.transport.call_count, 2)

    def test_api_rejection_and_malformed_responses(self):
        for reply, reason in [
            ({"errcode": 310000, "errmsg": WEBHOOK + SECRET}, "robot_rejected"),
            ({"errcode": False}, "invalid_response"),
            ({}, "invalid_response"),
            ([], "invalid_response"),
        ]:
            with self.subTest(reply=type(reply).__name__, reason=reason):
                self.response.__enter__.return_value.read.return_value = json.dumps(reply).encode()
                failed = opener.notify_dingtalk(self.result(), self.data)
                self.assertEqual((failed["status"], failed["reason"]), ("failed", reason))
                self.assertNotIn(SECRET, json.dumps(failed))
                self.assertFalse((self.data / "notifications.json").exists())
        self.response.__enter__.return_value.read.return_value = b"invalid-json"
        failed = opener.notify_dingtalk(self.result(), self.data)
        self.assertEqual(failed["reason"], "invalid_response")

    def test_http_and_incomplete_response_errors_are_recorded(self):
        for error in [HTTPError(WEBHOOK, 503, SECRET, {}, None), IncompleteRead(b"")]:
            with self.subTest(error=type(error).__name__):
                self.transport.side_effect = error
                failed = opener.notify_dingtalk(self.result(), self.data)
                self.assertEqual(failed["status"], "failed")
                self.assertNotIn(SECRET, json.dumps(failed))
                self.assertNotIn("fixture-token", json.dumps(failed))

    def test_invalid_webhook_is_reported_before_network_access(self):
        for webhook in ("not-a-url", "https://example.invalid/robot/send", "https://oapi.dingtalk.com/robot/send"):
            with self.subTest(webhook=webhook):
                failed = opener.post_dingtalk(webhook, SECRET, "实习签到通知")
                self.assertEqual(failed, {"status": "failed", "reason": "invalid_webhook"})
        self.transport.assert_not_called()

    def test_missing_webhook_and_skipped_runs_do_not_send(self):
        with patch.dict(os.environ, {"SHIXI_DINGTALK_WEBHOOK": ""}):
            self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "not_configured")
        for status in ("not_due", "busy"):
            self.assertEqual(opener.notify_dingtalk({"status": status}, self.data)["status"], "skipped")
        self.transport.assert_not_called()

    def test_corrupt_history_and_next_day_are_supported(self):
        (self.data / "notifications.json").write_text("invalid-json", encoding="utf-8")
        self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "sent")
        self.clock.return_value = self.now + timedelta(days=1)
        self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "sent")
        self.assertEqual(self.transport.call_count, 2)
        history = json.loads((self.data / "notifications.json").read_text(encoding="utf-8"))
        self.assertEqual(history["date"], "2027-01-02")

    def test_changed_account_and_webhook_receive_their_own_status(self):
        opener.notify_dingtalk(self.result(), self.data)
        with patch.dict(os.environ, {"SHIXI_USERNAME": "another-fixture"}):
            self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "sent")
        with patch.dict(os.environ, {"SHIXI_DINGTALK_WEBHOOK": WEBHOOK.replace("fixture-token", "another-token")}):
            self.assertEqual(opener.notify_dingtalk(self.result(), self.data)["status"], "sent")
        self.assertEqual(self.transport.call_count, 3)

    def test_delivery_history_write_failure_reports_actual_delivery(self):
        with patch.object(opener, "write_json", side_effect=PermissionError):
            notification = opener.notify_dingtalk(self.result(), self.data)
        self.assertEqual(notification, {"status": "sent_unrecorded", "reason": "history_write_failed"})
        self.transport.assert_called_once()

    def test_concurrent_notification_is_skipped(self):
        with opener.exclusive_run(self.data, "notification.lock"):
            notification = opener.notify_dingtalk(self.result(), self.data)
            code, result = self.main("--test-notification")
            self.assertEqual((code, result["notification"]["status"]), (3, "skipped"))
        self.assertEqual(notification["reason"], "notification_busy")
        self.transport.assert_not_called()

    def test_connection_test_uses_normal_cli_without_browser(self):
        with patch.object(opener, "sync_playwright") as browser:
            for _ in range(2):
                code, result = self.main("--test-notification")
                self.assertEqual((code, result["notification"]["status"]), (0, "sent"))
            browser.assert_not_called()
        self.assertEqual(self.transport.call_count, 2)
        message = json.loads(self.transport.call_args.args[0].data)["text"]["content"]
        self.assertIn("消息连接测试", message)
        self.assertNotIn("签到成功", message)

    def test_connection_test_requires_webhook(self):
        with patch.dict(os.environ, {"SHIXI_DINGTALK_WEBHOOK": ""}):
            code, result = self.main("--test-notification")
        self.assertEqual((code, result["notification"]["status"]), (2, "not_configured"))
        self.transport.assert_not_called()

    def test_early_configuration_failure_is_notified(self):
        with patch.object(opener, "sync_playwright") as browser:
            code, result = self.main("--mode", "submit")
        self.assertEqual((code, result["status"]), (1, "configuration_error"))
        self.assertEqual(result["notification"]["status"], "sent")
        self.transport.assert_called_once()
        browser.assert_not_called()


if __name__ == "__main__":
    unittest.main()
