from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
from datetime import datetime
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import URLError
from urllib.parse import parse_qs

import opener


USERNAME = "test-student"
PASSWORD = "test-password."


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, text, status=200, **headers):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        for key, value in headers.items():
            self.send_header(key.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(text.encode("utf-8"))

    def login_html(self, error=""):
        captcha = '<input id="captchaResponse" placeholder="验证码">' if self.server.captcha else ""
        return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
        <title>统一身份认证</title><body><p>{error}</p>
        <form action="/authserver/login" method="post">
        <input id="username" name="username" autocomplete="username">
        <input id="password" name="password" type="password" autocomplete="current-password"
          onkeydown="document.getElementById('keyboard').value='yes'">
        <input type="hidden" id="keyboard" name="keyboard" value="no">
        {captcha}<button type="submit">登录</button></form></body></html>"""

    def do_GET(self):
        if self.path.endswith("/getStuDailyClock"):
            today = opener.school_now().date().isoformat()
            rows = [today + " 09:00:00" if signed else None for signed in self.server.signed]
            self.respond(json.dumps({"rows": rows}))
            return
        if self.path.startswith("/proof.png"):
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self.wfile.write(self.server.proof_bytes)
            return
        if self.path.startswith("/authserver/login"):
            self.respond(self.login_html())
            return
        if self.path.startswith("/appH5/hybrid/html/sign.html"):
            if self.server.empty_signin:
                self.respond("<html><body></body></html>")
                return
            notice = "定位权限被拒绝：请允许获取位置" if self.server.location_denied else ""
            button = "点击重新定位" if self.server.location_denied else "安全打卡"
            geolocation_script = ""
            if self.server.require_geolocation:
                button = "定位中"
                geolocation_script = """
                  navigator.permissions.query({name:'geolocation'}).then(permission => {
                    if(permission.state !== 'granted') return;
                    navigator.geolocation.getCurrentPosition(position => {
                      const c = position.coords;
                      if(c.latitude===1.25 && c.longitude===-2.5) {
                        document.querySelector('.signBtn').innerText='安全打卡';
                      }
                    });
                  });
                """
            self.respond(f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
            <title>签到</title><body><div class="custom-form">
            <div class="form-item"><p>我的位置</p>
            <div class="value"><span class="text" id="location-address"></span>
            <span class="text">地图定位提示</span></div></div>
            <p>签到证明</p>
            <input type="file" id="file" onchange="upload(this.files[0])">
            <div class="image-wrap"><img class="image" src="/icon_camera.png"></div></div>
            <p>{notice}</p><div class="signList"></div><div class="loading">加载中</div>
            <button class="signBtn" onclick="submitSign()">{button}</button>
            <script>
            function loadRows() {{
              document.querySelector('.loading').style.display = 'block';
              return fetch('/practice/autonomyClock/getStuDailyClock').then(r=>r.json()).then(data=>{{
                document.querySelector('.signList').innerHTML = data.rows.map((row,i)=>
                  '<div class="item"><div class="signTitle">第'+(i===0?'一':'二')+'次签到 '+(row||'未签到')+'</div></div>'
                ).join('');
                document.querySelector('.loading').style.display = 'none';
                if (data.rows.every(Boolean)) {{
                  document.querySelector('.custom-form').style.display = 'none';
                  document.querySelector('.signBtn').style.display = 'none';
                }}
              }});
            }}
            function upload(file) {{
              let body = new FormData(); body.append('file',file);
              document.querySelector('.loading').style.display='block';
              fetch('/common/uploadFileUrl',{{method:'POST',body}}).then(r=>{{
                if(!r.ok) throw Error('upload'); return r.json();
              }}).then(data=>{{
                document.querySelector('.image').src=data.url;
              }}).finally(()=>document.querySelector('.loading').style.display='none');
            }}
            function submitSign() {{
              const address = document.querySelector('#location-address').innerText;
              fetch('/submit',{{method:'POST',body:JSON.stringify({{clockAddress:address}})}})
                .then(r=>{{if(r.ok) return loadRows()}});
            }}
            setTimeout(() => {{
              document.querySelector('#location-address').innerText='模拟签到地址';
            }}, {self.server.location_address_delay});
            loadRows();
            {geolocation_script}
            </script></body></html>""")
            return
        if self.path.startswith("/appH5/"):
            if "session=fixture-session" not in self.headers.get("Cookie", ""):
                self.respond("", 302, Location="/authserver/login")
                return
            self.respond("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
            <title>实习首页</title><body><main id="app">
            <p>个人实习任务</p><a href="#/pages/signin/index">签到</a></main>
            <script>function render() {
              if (location.hash === '#/pages/signin/index') {
                document.title = '签到';
                document.getElementById('app').innerHTML = '<h1>签到</h1><iframe src="/appH5/hybrid/html/sign.html"></iframe>';
              }
            } window.addEventListener('hashchange', render); render();</script>
            </body></html>""")
            return
        self.respond("not found", 404)

    def do_POST(self):
        raw_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path.startswith("/common/uploadFileUrl"):
            self.server.uploads += 1
            if self.server.upload_fails:
                self.respond("upload failed", status=500)
            else:
                self.respond(json.dumps({"id": "fixture-file", "url": "/proof.png"}))
            return
        if self.path.startswith("/submit"):
            self.server.submissions += 1
            self.server.submitted_addresses.append(json.loads(raw_body)["clockAddress"])
            for index, signed in enumerate(self.server.signed):
                if not signed:
                    self.server.signed[index] = True
                    break
            if self.server.lost_reply:
                self.respond("reply unavailable", status=503)
            else:
                self.respond("success")
            return
        self.server.login_attempts += 1
        values = parse_qs(raw_body.decode())
        keyboard_ready = not self.server.require_keyboard or values.get("keyboard") == ["yes"]
        if values.get("username") == [USERNAME] and values.get("password") == [PASSWORD] and keyboard_ready:
            self.respond(
                "", 302, Location="/appH5/index.html#/pages/index/index",
                Set_Cookie="session=fixture-session; HttpOnly; Path=/",
            )
        else:
            self.respond(self.login_html("您提供的用户名或者密码有误"))


class BrowserFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.server.login_attempts = 0
        cls.server.submissions = 0
        cls.server.captcha = False
        cls.server.require_keyboard = False
        cls.server.empty_signin = False
        cls.server.location_denied = False
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.data = Path(self.directory.name)
        self.server.login_attempts = 0
        self.server.submissions = 0
        self.server.captcha = False
        self.server.require_keyboard = False
        self.server.empty_signin = False
        self.server.location_denied = False
        self.server.signed = [False, False]
        self.server.uploads = 0
        self.server.upload_fails = False
        self.server.lost_reply = False
        self.server.require_geolocation = False
        self.server.location_address_delay = 0
        self.server.submitted_addresses = []
        self.server.proof_bytes = opener.write_blank_proof(self.data / "fixture.png").read_bytes()

    def execute(
        self, username=USERNAME, password=PASSWORD, mode="open", slot=None,
        expected_submissions=0, coordinates=None, webhook="",
    ):
        output = io.StringIO()
        original_config = opener.Config
        channel = os.getenv("TEST_BROWSER_CHANNEL", "msedge" if os.name == "nt" else "")
        base = "http://127.0.0.1:" + str(self.server.server_port)
        environment = {
            "SHIXI_USERNAME": username,
            "SHIXI_PASSWORD": password,
            "SHIXI_BROWSER_CHANNEL": channel,
            "SHIXI_LATITUDE": "",
            "SHIXI_LONGITUDE": "",
            "SHIXI_PROOF_PATH": "",
            "SHIXI_DINGTALK_WEBHOOK": webhook,
            "SHIXI_DINGTALK_SECRET": "",
        }
        if coordinates:
            environment["SHIXI_LATITUDE"] = str(coordinates[0])
            environment["SHIXI_LONGITUDE"] = str(coordinates[1])
        with patch.dict(os.environ, environment), \
             patch.object(opener, "HOME_URL", base + "/appH5/index.html"), \
             patch.object(opener, "PLATFORM_HOST", "127.0.0.1"), \
             patch.object(opener, "AUTH_HOST", "127.0.0.1"), \
             patch.object(opener, "Config", side_effect=lambda **args: original_config(**args, timeout_ms=5000)), \
             redirect_stdout(output):
            arguments = ["--env-file", str(self.data / "unused.env"), "--data-dir", str(self.data), "--mode", mode]
            if slot:
                arguments += ["--slot", slot]
            code = opener.main(arguments)
        result = json.loads(output.getvalue())
        self.assertNotIn(PASSWORD, output.getvalue())
        self.assertNotIn(USERNAME, output.getvalue())
        self.assertEqual(self.server.submissions, expected_submissions)
        if result["status"] != "busy":
            self.assertEqual(json.loads((self.data / "latest.json").read_text(encoding="utf-8")), result)
            self.assertTrue((self.data / result["screenshot"]).is_file())
        return code, result

    def test_completed_day_without_entry_form_can_be_read(self):
        self.server.signed = [True, True]
        code, result = self.execute()
        self.assertEqual(code, 0)
        self.assertEqual(result["status"], "opened")
        self.assertTrue(all(item["signed"] for item in result["attendance"]))
        self.assertEqual(self.server.uploads, 0)

    def test_login_navigation_and_session_reuse(self):
        code, result = self.execute()
        self.assertEqual((code, result["status"]), (0, "opened"))
        self.assertTrue(result["login_performed"])
        self.assertTrue(result["route"].endswith("#/pages/signin/index"))
        self.assertTrue((self.data / "session.json").is_file())
        code, result = self.execute(password="")
        self.assertEqual((code, result["status"]), (0, "opened"))
        self.assertTrue(result["session_reused"])
        self.assertFalse(result["login_performed"])
        self.assertEqual(self.server.login_attempts, 1)

    def test_rejected_password_is_reported_after_one_attempt(self):
        code, result = self.execute(password="incorrect-fixture-password")
        self.assertEqual((code, result["status"]), (2, "login_failed"))
        self.assertEqual(self.server.login_attempts, 1)
        self.assertFalse((self.data / "session.json").exists())

    def test_login_triggers_keyboard_handlers_before_submit(self):
        self.server.require_keyboard = True
        code, result = self.execute()
        self.assertEqual((code, result["status"]), (0, "opened"))
        self.assertEqual(self.server.login_attempts, 1)

    def test_empty_embedded_page_reports_timeout(self):
        self.server.empty_signin = True
        code, result = self.execute()
        self.assertEqual((code, result["status"]), (1, "timeout"))

    def test_location_denial_is_reported_with_open_page(self):
        self.server.location_denied = True
        code, result = self.execute()
        self.assertEqual((code, result["status"]), (0, "opened"))
        self.assertEqual(result["page_notice"], "location_permission_denied")

    def test_preparation_uploads_blank_proof_for_second_slot(self):
        self.server.signed = [True, False]
        code, result = self.execute(mode="prepare", slot="second")
        self.assertEqual((code, result["status"]), (0, "prepared"))
        self.assertEqual(result["slot"], 2)
        self.assertTrue(result["proof_uploaded"])
        self.assertTrue(result["location_ready"])
        self.assertEqual(self.server.uploads, 1)

    def test_daily_two_submissions_and_retry_skips(self):
        code, first = self.execute(mode="submit", slot="first", expected_submissions=1)
        self.assertEqual((code, first["status"]), (0, "signed"))
        self.assertEqual(self.server.signed, [True, False])
        code, duplicate = self.execute(mode="submit", slot="first", expected_submissions=1)
        self.assertEqual((code, duplicate["status"]), (0, "already_signed"))
        code, second = self.execute(mode="submit", slot="second", expected_submissions=2)
        self.assertEqual((code, second["status"]), (0, "signed"))
        code, duplicate = self.execute(mode="submit", slot="second", expected_submissions=2)
        self.assertEqual((code, duplicate["status"]), (0, "already_signed"))
        self.assertEqual(self.server.uploads, 2)
        self.assertEqual(self.server.signed, [True, True])

    def test_second_slot_waits_for_first_slot(self):
        code, result = self.execute(mode="submit", slot="second")
        self.assertEqual((code, result["status"]), (1, "first_required"))
        self.assertEqual(self.server.uploads, 0)

    def test_submission_waits_for_resolved_address(self):
        self.server.location_address_delay = 1800
        code, result = self.execute(mode="submit", slot="first", expected_submissions=1)
        self.assertEqual((code, result["status"]), (0, "signed"))
        self.assertEqual(self.server.submitted_addresses, ["模拟签到地址"])

    def test_notification_retry_preserves_completed_signin(self):
        webhook = "https://oapi.dingtalk.com/robot/send?access_token=fixture-notification-token"
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"errcode":0}'
        with patch.object(opener, "urlopen", side_effect=[URLError(webhook), response]) as transport:
            code, signed = self.execute(
                mode="submit", slot="first", expected_submissions=1, webhook=webhook,
            )
            self.assertEqual((code, signed["status"]), (4, "signed"))
            self.assertEqual(signed["notification"]["status"], "failed")
            self.assertTrue(signed["attendance"][0]["signed"])
            code, recovered = self.execute(
                mode="submit", slot="first", expected_submissions=1, webhook=webhook,
            )
            self.assertEqual((code, recovered["status"]), (0, "already_signed"))
            self.assertEqual(recovered["notification"]["status"], "sent")
            code, repeated = self.execute(
                mode="submit", slot="first", expected_submissions=1, webhook=webhook,
            )
            self.assertEqual((code, repeated["notification"]["status"]), (0, "already_sent"))
            self.assertEqual(transport.call_count, 2)
        self.assertEqual(self.server.submissions, 1)
        self.assertEqual(self.server.uploads, 1)
        self.assertNotIn("fixture-notification-token", json.dumps(signed))

    def test_address_timeout_stops_before_upload(self):
        self.server.location_address_delay = 10000
        code, result = self.execute(mode="submit", slot="first")
        self.assertEqual((code, result["status"]), (1, "location_unavailable"))
        self.assertEqual(self.server.uploads, 0)

    def test_failed_upload_does_not_submit(self):
        self.server.upload_fails = True
        code, result = self.execute(mode="submit", slot="first")
        self.assertEqual((code, result["status"]), (1, "upload_failed"))

    def test_location_failure_preserves_uploaded_proof_and_reports(self):
        self.server.location_denied = True
        code, result = self.execute(mode="prepare", slot="first")
        self.assertEqual((code, result["status"]), (1, "location_unavailable"))
        self.assertTrue(result["proof_uploaded"])

    def test_lost_reply_is_reconciled_from_website_on_retry(self):
        self.server.lost_reply = True
        code, result = self.execute(mode="submit", slot="first", expected_submissions=1)
        self.assertEqual((code, result["status"]), (1, "submission_uncertain"))
        self.server.lost_reply = False
        code, result = self.execute(mode="submit", slot="first", expected_submissions=1)
        self.assertEqual((code, result["status"]), (0, "already_signed"))

    def test_uncertain_attempt_waits_for_reconciliation_before_upload(self):
        attempts = {opener.submission_key(USERNAME, 1): {"status": "unknown", "time": opener.timestamp()}}
        opener.write_json(self.data / "attendance.json", attempts)
        code, result = self.execute(mode="submit", slot="first")
        self.assertEqual((code, result["status"]), (1, "submission_uncertain"))
        self.assertEqual(self.server.uploads, 0)

    def test_submit_with_unavailable_location_stops_before_upload(self):
        self.server.location_denied = True
        code, result = self.execute(mode="submit", slot="first")
        self.assertEqual((code, result["status"]), (1, "location_unavailable"))
        self.assertEqual(self.server.uploads, 0)

    def test_configured_location_is_available_with_geolocation_permission(self):
        self.server.require_geolocation = True
        code, result = self.execute(mode="prepare", slot="first", coordinates=(1.25, -2.5))
        self.assertEqual((code, result["status"]), (0, "prepared"))
        self.assertEqual(result["geolocation_permission"], "granted")
        self.assertEqual(result["location_source"], "configured_coordinates")
        self.assertTrue(result["location_ready"])

    def test_missing_credentials_request_configuration(self):
        code, result = self.execute(username="", password="")
        self.assertEqual((code, result["status"]), (2, "auth_required"))
        self.assertEqual(self.server.login_attempts, 0)

    def test_visible_captcha_is_reported(self):
        self.server.captcha = True
        code, result = self.execute()
        self.assertEqual((code, result["status"]), (2, "verification_required"))
        self.assertEqual(self.server.login_attempts, 0)

    def test_expired_session_logs_in_again(self):
        saved = {
            "account": USERNAME,
            "storage_state": {
                "cookies": [{
                    "name": "session", "value": "expired", "domain": "127.0.0.1",
                    "path": "/", "expires": -1, "httpOnly": True,
                    "secure": False, "sameSite": "Lax",
                }],
                "origins": [],
            },
        }
        opener.write_json(self.data / "session.json", saved)
        code, result = self.execute()
        self.assertEqual((code, result["status"]), (0, "opened"))
        self.assertTrue(result["login_performed"])
        self.assertEqual(self.server.login_attempts, 1)

    def test_corrupted_session_recovers_through_login(self):
        (self.data / "session.json").write_text('{"account":', encoding="utf-8")
        code, result = self.execute()
        self.assertEqual((code, result["status"]), (0, "opened"))
        self.assertTrue(result["login_performed"])

    def test_overlapping_run_preserves_previous_result(self):
        sentinel = {"status": "previous-result"}
        opener.write_json(self.data / "latest.json", sentinel)
        with opener.exclusive_run(self.data):
            code, result = self.execute()
        self.assertEqual((code, result["status"]), (3, "busy"))
        self.assertEqual(json.loads((self.data / "latest.json").read_text()), sentinel)


class StorageTests(unittest.TestCase):
    def test_two_schedule_slots_use_beijing_time(self):
        now = datetime(2027, 1, 1, 7, 0, tzinfo=opener.SCHOOL_TIMEZONE)
        self.assertIsNone(opener.scheduled_slot("08:00", "17:00", now))
        self.assertEqual(opener.scheduled_slot("08:00", "17:00", now.replace(hour=8)), 1)
        self.assertEqual(opener.scheduled_slot("08:00", "17:00", now.replace(hour=17)), 2)

    def test_invalid_schedule_is_reported(self):
        for first, second in [("", ""), ("17:00", "08:00"), ("08:00", "08:00")]:
            with self.assertRaises(opener.JobError):
                opener.scheduled_slot(first, second)

    def test_coordinates_require_both_values_and_valid_ranges(self):
        opener.validate_coordinates(opener.Config(latitude=29.0, longitude=116.0))
        for latitude, longitude in [(29.0, None), (91.0, 116.0), (29.0, 181.0), (float("nan"), 116.0)]:
            with self.assertRaises(opener.JobError):
                opener.validate_coordinates(opener.Config(latitude=latitude, longitude=longitude))

    def test_blank_proof_is_a_white_png(self):
        with tempfile.TemporaryDirectory() as directory:
            path = opener.write_blank_proof(Path(directory) / "blank.png")
            content = path.read_bytes()
            self.assertEqual(content[:8], b"\x89PNG\r\n\x1a\n")
            self.assertGreater(len(content), 100)

    def test_routes_remove_ticket_and_fragment_parameters(self):
        route = opener.safe_route(
            "https://shixi.jxxdxy.edu.cn:7779/appH5/index.html?ticket=private#/pages/signin/index?task=private"
        )
        self.assertEqual(route, "/appH5/index.html#/pages/signin/index")

    def test_changed_account_discards_old_session(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.json"
            opener.write_json(path, {
                "account": "old-student", "storage_state": {"cookies": [], "origins": []},
            })
            state, account = opener.read_session(path, USERNAME)
            self.assertIsNone(state)
            self.assertEqual(account, USERNAME)

    def test_atomic_write_replaces_old_json_without_temporary_files(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            opener.write_json(path, {"status": "old"})
            opener.write_json(path, {"status": "new"})
            self.assertEqual(json.loads(path.read_text()), {"status": "new"})
            self.assertEqual([item.name for item in path.parent.iterdir()], ["result.json"])


if __name__ == "__main__":
    unittest.main()
