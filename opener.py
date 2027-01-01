"""Log in to the internship platform and open its sign-in page."""

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import struct
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import uuid
import zlib

from dotenv import load_dotenv
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import TimeoutError as BrowserTimeout
from playwright.sync_api import sync_playwright


HOME_URL = "https://shixi.jxxdxy.edu.cn:7779/appH5/index.html"
PLATFORM_HOST = "shixi.jxxdxy.edu.cn"
AUTH_HOST = "authserver.jxxdxy.edu.cn"
LOGIN_ERROR = re.compile("用户名.*密码.*有误|用户名或密码错误|账号或密码错误")
SIGNIN_FRAME = 'iframe[src*="/appH5/hybrid/html/sign.html"]'
SCHOOL_TIMEZONE = timezone(timedelta(hours=8), "UTC+08:00")
SUCCESS_STATUSES = {"opened", "prepared", "signed", "already_signed", "not_due"}


@dataclass
class Config:
    username: str = field(default="", repr=False)
    password: str = field(default="", repr=False)
    data_dir: Path = Path("data")
    browser_channel: str = ""
    headed: bool = False
    timeout_ms: int = 60000
    mode: str = "open"
    slot: int | None = None
    latitude: float | None = field(default=None, repr=False)
    longitude: float | None = field(default=None, repr=False)
    proof_path: Path | None = None


class JobError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class RunBusy(Exception):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def school_now():
    return datetime.now(SCHOOL_TIMEZONE)


def scheduled_slot(first_time, second_time, now=None):
    try:
        first = datetime.strptime(first_time, "%H:%M").time()
        second = datetime.strptime(second_time, "%H:%M").time()
    except (TypeError, ValueError) as error:
        raise JobError("configuration_error", "请配置两个 HH:MM 格式的北京时间。") from error
    if first >= second:
        raise JobError("configuration_error", "第二次签到时间需要晚于第一次。")
    current = (now or school_now()).timetz().replace(tzinfo=None)
    if current < first:
        return None
    return 1 if current < second else 2


def validate_coordinates(config):
    if config.latitude is None and config.longitude is None:
        return
    if config.latitude is None or config.longitude is None:
        raise JobError("configuration_error", "定位经纬度需要同时配置。")
    if not math.isfinite(config.latitude) or not math.isfinite(config.longitude):
        raise JobError("configuration_error", "定位经纬度需要是有效数字。")
    if not -90 <= config.latitude <= 90 or not -180 <= config.longitude <= 180:
        raise JobError("configuration_error", "定位经纬度超出有效范围。")


def write_blank_proof(path):
    def chunk(name, content):
        checksum = zlib.crc32(name + content)
        return struct.pack("!I", len(content)) + name + content + struct.pack("!I", checksum)

    width = height = 128
    pixels = (b"\x00" + b"\xff\xff\xff" * width) * height
    header = struct.pack("!2I5B", width, height, 8, 2, 0, 0, 0)
    content = b"\x89PNG\r\n\x1a\n"
    content += chunk(b"IHDR", header)
    content += chunk(b"IDAT", zlib.compress(pixels))
    content += chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def safe_route(url):
    parsed = urlsplit(url)
    fragment = parsed.fragment.split("?", 1)[0]
    suffix = "#" + fragment if fragment else ""
    return parsed.path + suffix


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def exclusive_run(data_dir, lock_name="run.lock"):
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / lock_name).open("a+b") as handle:
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RunBusy from error
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_session(path, username):
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        account = saved["account"]
        state = saved["storage_state"]
        if username and username != account:
            return None, username
        if not isinstance(state["cookies"], list) or not isinstance(state["origins"], list):
            return None, username
        return state, account
    except (OSError, ValueError, KeyError, TypeError):
        return None, username


def dingtalk_message(result, now):
    labels = {
        "signed": "签到成功",
        "already_signed": "该次签到已完成",
        "opened": "签到状态已读取",
        "prepared": "提交前准备通过",
        "notification_test": "消息连接测试",
    }
    slots = {1: "第一次签到", 2: "第二次签到"}
    lines = [
        "实习签到通知",
        "北京时间 " + now.strftime("%Y-%m-%d %H:%M:%S"),
        "本次任务 " + slots.get(result.get("slot"), "状态检查"),
        "执行状态 " + labels.get(result["status"], "签到异常"),
    ]
    for item in result.get("attendance", []):
        state = "已完成 " + (item.get("time") or "") if item["signed"] else "待签到"
        lines.append(slots[item["slot"]] + " " + state.strip())
    if result.get("message"):
        lines.append("详情 " + result["message"][:500])
    return "\n".join(lines)


def post_dingtalk(webhook, secret, text):
    try:
        endpoint = urlsplit(webhook)
        if (
            endpoint.scheme != "https"
            or endpoint.hostname != "oapi.dingtalk.com"
            or endpoint.path != "/robot/send"
        ):
            return {"status": "failed", "reason": "invalid_webhook"}
        parameters = dict(parse_qsl(endpoint.query, keep_blank_values=True))
        if not parameters.get("access_token"):
            return {"status": "failed", "reason": "invalid_webhook"}
        if secret:
            milliseconds = str(int(time.time() * 1000))
            signature = hmac.new(
                secret.encode("utf-8"),
                (milliseconds + "\n" + secret).encode("utf-8"),
                hashlib.sha256,
            ).digest()
            parameters.update(
                timestamp=milliseconds, sign=base64.b64encode(signature).decode("ascii")
            )
        endpoint = urlunsplit(endpoint._replace(query=urlencode(parameters)))
        payload = json.dumps({
            "msgtype": "text",
            "text": {"content": text},
            "at": {"isAtAll": False},
        }, ensure_ascii=False).encode("utf-8")
        request = Request(
            endpoint, data=payload, method="POST",
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        with urlopen(request, timeout=15) as response:
            reply = json.loads(response.read().decode("utf-8"))
        if not isinstance(reply, dict) or type(reply.get("errcode")) is not int:
            return {"status": "failed", "reason": "invalid_response"}
        if reply["errcode"] != 0:
            return {"status": "failed", "reason": "robot_rejected", "error_code": reply["errcode"]}
        return {"status": "sent"}
    except HTTPError as error:
        return {"status": "failed", "reason": "http_error", "http_status": error.code}
    except (URLError, OSError, HTTPException) as error:
        return {"status": "failed", "reason": "network_error", "error_type": type(error).__name__}
    except ValueError:
        return {"status": "failed", "reason": "invalid_response"}


def notify_dingtalk(result, data_dir, force=False):
    if result["status"] in {"not_due", "busy"}:
        return {"status": "skipped", "reason": result["status"]}
    webhook = os.getenv("SHIXI_DINGTALK_WEBHOOK", "").strip()
    secret = os.getenv("SHIXI_DINGTALK_SECRET", "").strip()
    if not webhook:
        return {"status": "not_configured"}
    now = school_now()
    try:
        with exclusive_run(data_dir, "notification.lock"):
            message = dingtalk_message(result, now)
            if force:
                return post_dingtalk(webhook, secret, message)
            path = data_dir / "notifications.json"
            try:
                history = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                history = {}
            today = now.date().isoformat()
            if (
                not isinstance(history, dict)
                or history.get("date") != today
                or not isinstance(history.get("sent"), dict)
            ):
                history = {"date": today, "sent": {}}
            _, account = read_session(
                data_dir / "session.json", os.getenv("SHIXI_USERNAME", "").strip()
            )
            completed = result["status"] in {"signed", "already_signed"}
            identity = {
                "target": webhook,
                "account": account,
                "slot": result.get("slot"),
                "status": "completed" if completed else result["status"],
            }
            if completed:
                identity["record"] = next(
                    (
                        item.get("time") for item in result.get("attendance", [])
                        if item["slot"] == result.get("slot")
                    ),
                    None,
                )
            else:
                identity.update(
                    mode=result.get("mode"), stage=result.get("stage"),
                    message=result.get("message"),
                    attendance=result.get("attendance"),
                )
            key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode("utf-8")).hexdigest()
            if key in history["sent"]:
                return {"status": "already_sent"}
            notification = post_dingtalk(webhook, secret, message)
            if notification["status"] == "sent":
                history["sent"][key] = now.isoformat(timespec="seconds")
                try:
                    write_json(path, history)
                except OSError:
                    return {"status": "sent_unrecorded", "reason": "history_write_failed"}
            return notification
    except RunBusy:
        return {"status": "skipped", "reason": "notification_busy"}
    except OSError as error:
        return {"status": "failed", "reason": "history_unavailable", "error_type": type(error).__name__}


def authenticate(page, config, result):
    signin = page.get_by_text("签到", exact=True)
    password = page.locator("#password:visible")
    captcha = page.locator(
        "#captchaResponse:visible, #dynamicCode:visible, #dynamicCodeCaptchaResponse:visible"
    )
    signin.or_(password).first.wait_for(state="visible", timeout=config.timeout_ms)
    if signin.is_visible():
        if urlsplit(page.url).hostname != PLATFORM_HOST:
            raise JobError("unexpected_page", "登录后跳转到了预期域名之外。")
        result["session_reused"] = True
        return
    if urlsplit(page.url).hostname != AUTH_HOST:
        raise JobError("unexpected_page", "当前登录页面的域名与学校认证域名不符。")
    if not config.username or not config.password:
        raise JobError("auth_required", "需要在环境变量中配置学校账号和密码。")
    if captcha.count():
        raise JobError("verification_required", "学校要求验证码或动态码，请查看截图。")
    result["stage"] = "logging_in"
    page.wait_for_load_state("load", timeout=config.timeout_ms)
    username = page.locator("#username:visible")
    username.fill("")
    username.press_sequentially(config.username, delay=60)
    password.fill("")
    password.press_sequentially(config.password, delay=60)
    password.press("Tab")
    if captcha.count():
        raise JobError("verification_required", "学校要求进一步验证，请查看截图。")
    result["login_performed"] = True
    page.get_by_role("button", name="登录", exact=True).click()
    rejected = page.get_by_text(LOGIN_ERROR)
    try:
        signin.or_(rejected).or_(captcha).first.wait_for(
            state="visible", timeout=config.timeout_ms
        )
    except BrowserTimeout as error:
        raise JobError(
            "authentication_incomplete", "登录未完成，请查看截图中的提示。"
        ) from error
    if rejected.count():
        raise JobError("login_failed", "学校返回：您提供的用户名或者密码有误。")
    if captcha.count():
        raise JobError("verification_required", "学校要求进一步验证，请查看截图。")
    if urlsplit(page.url).hostname != PLATFORM_HOST or not signin.is_visible():
        raise JobError("authentication_incomplete", "尚未进入学生实习首页。")


def open_signin_page(page, config):
    previous_url = page.url
    with page.expect_response(
        lambda response: urlsplit(response.url).path.endswith("/getStuDailyClock"),
        timeout=config.timeout_ms,
    ) as daily_response:
        page.get_by_text("签到", exact=True).click()
    page.wait_for_url(
        lambda url: url != previous_url,
        wait_until="domcontentloaded",
        timeout=config.timeout_ms,
    )
    current = urlsplit(page.url)
    if current.hostname != PLATFORM_HOST or not current.path.startswith("/appH5/"):
        raise JobError("unexpected_page", "签到入口没有打开平台的移动端页面。")
    form = page.frame_locator(SIGNIN_FRAME)
    form.locator(".signList .item .signTitle").nth(1).wait_for(
        state="visible", timeout=config.timeout_ms
    )
    if not daily_response.value.ok:
        raise JobError("data_unavailable", "当天签到记录加载失败，请查看运行截图。")
    form.locator(".loading").wait_for(state="hidden", timeout=config.timeout_ms)
    text = form.locator("body").inner_text()
    if "定位权限被拒绝" in text:
        return "location_permission_denied"
    return None


def read_day_state(form):
    titles = form.locator(".signList .item .signTitle").all_inner_texts()
    if len(titles) != 2:
        raise JobError("data_unavailable", "页面中的两次签到记录尚未加载完成。")
    today = school_now().date().isoformat()
    states = []
    for slot, title in enumerate(titles, start=1):
        signed = "未签到" not in title
        clock = re.search(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}", title)
        if signed and (clock is None or not clock.group().startswith(today)):
            raise JobError("stale_page", "页面签到记录的日期与当前北京时间不一致。")
        states.append({"slot": slot, "signed": signed, "time": clock.group() if clock else None})
    return states


def selected_slot(states, requested):
    if requested is None:
        requested = 1 if not states[0]["signed"] else 2
    if states[requested - 1]["signed"]:
        return requested, True
    if requested == 2 and not states[0]["signed"]:
        raise JobError("first_required", "页面显示第一次签到仍未完成，第二次任务等待核对。")
    return requested, False


def upload_proof(page, form, path, config):
    if not path.is_file():
        raise JobError("configuration_error", "配置的签到证明图片不存在。")
    with page.expect_response(
        lambda response: urlsplit(response.url).path.endswith("/common/uploadFileUrl"),
        timeout=config.timeout_ms,
    ) as upload_response:
        form.locator('input[type="file"]').set_input_files(str(path))
    if not upload_response.value.ok:
        raise JobError("upload_failed", "签到证明上传失败，请查看运行截图。")
    preview = form.locator('.custom-form .image-wrap img:not([src*="icon_camera"])')
    try:
        preview.wait_for(state="visible", timeout=config.timeout_ms)
        form.locator(".loading").wait_for(state="hidden", timeout=config.timeout_ms)
    except BrowserTimeout as error:
        raise JobError("upload_failed", "上传后页面没有显示证明图片预览。") from error


def wait_for_location(form, config):
    button = form.locator(".signBtn").filter(has_text="安全打卡")
    address = form.locator(".custom-form .form-item").filter(
        has_text="我的位置"
    ).locator(".value .text").first
    try:
        button.wait_for(state="visible", timeout=config.timeout_ms)
        address.filter(has_text=re.compile(r"\S")).wait_for(
            state="visible", timeout=config.timeout_ms
        )
    except BrowserTimeout as error:
        raise JobError("location_unavailable", "定位坐标或地址尚未就绪，请查看运行截图。") from error
    form.locator(".loading").wait_for(state="hidden", timeout=config.timeout_ms)
    return button


def read_attempts(path):
    if not path.exists():
        return {}
    try:
        attempts = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(attempts, dict):
            raise ValueError
        return attempts
    except (OSError, ValueError) as error:
        raise JobError("state_error", "提交记录无法读取，请结合网站记录核对后恢复。") from error


def submission_key(account, slot):
    account_key = hashlib.sha256(account.encode("utf-8")).hexdigest()[:16]
    return account_key + ":" + school_now().date().isoformat() + ":" + str(slot)


def check_previous_attempt(config, account, slot):
    attempts = read_attempts(config.data_dir / "attendance.json")
    if attempts.get(submission_key(account, slot), {}).get("status") in {"pending", "unknown", "signed"}:
        raise JobError("submission_uncertain", "已有该次提交记录，请结合网站记录核对，避免重复提交。")


def submit_signin(page, form, config, account, slot, result):
    ledger = config.data_dir / "attendance.json"
    attempts = read_attempts(ledger)
    key = submission_key(account, slot)
    check_previous_attempt(config, account, slot)
    before = read_day_state(form)
    if before[slot - 1]["signed"]:
        return "already_signed"
    selected_slot(before, slot)
    button = wait_for_location(form, config)
    attempts[key] = {"status": "pending", "time": timestamp()}
    write_json(ledger, attempts)
    result["submission_attempted"] = True
    try:
        button.click()
        title = form.locator(".signList .item .signTitle").nth(slot - 1)
        title.filter(has_text=re.compile(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}")).wait_for(
            state="visible", timeout=config.timeout_ms
        )
        after = read_day_state(form)
        if not after[slot - 1]["signed"]:
            raise BrowserTimeout("Sign-in record has not updated")
        attempts[key] = {"status": "signed", "time": after[slot - 1]["time"]}
        write_json(ledger, attempts)
        result["attendance"] = after
        return "signed"
    except (BrowserError, JobError) as error:
        attempts[key] = {"status": "unknown", "time": timestamp()}
        write_json(ledger, attempts)
        raise JobError("submission_uncertain", "提交后记录尚未确认，请先核对网站的当天签到状态。") from error


def process_signin(page, config, account, result):
    form = page.frame_locator(SIGNIN_FRAME)
    states = read_day_state(form)
    result["attendance"] = states
    if config.mode == "open":
        return "opened", "已打开签到页面并读取当天两次记录。"
    slot, already_signed = selected_slot(states, config.slot)
    result["slot"] = slot
    if already_signed:
        return "already_signed", "当天该次签到已完成。"
    if config.mode == "submit":
        check_previous_attempt(config, account, slot)
        result["stage"] = "waiting_for_location"
        wait_for_location(form, config)
        result["location_ready"] = True
    proof = config.proof_path or write_blank_proof(config.data_dir / "blank-proof.png")
    result["stage"] = "uploading_proof"
    upload_proof(page, form, proof, config)
    result["proof_uploaded"] = True
    if config.mode == "prepare":
        result["stage"] = "waiting_for_location"
        wait_for_location(form, config)
        result["location_ready"] = True
    if config.mode == "prepare":
        return "prepared", "证明图片已上传，定位就绪，当前停在提交前。"
    result["stage"] = "submitting_signin"
    status = submit_signin(page, form, config, account, slot, result)
    return status, "已核对当天该次签到记录。"


def run_job(config):
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:8]
    run_dir = config.data_dir / "runs" / run_id
    run_dir.mkdir(parents=True)
    result = {
        "run_id": run_id,
        "started_at": timestamp(),
        "status": "error",
        "stage": "starting_browser",
        "login_performed": False,
        "session_reused": False,
        "mode": config.mode,
        "slot": config.slot,
        "proof_uploaded": False,
        "submission_attempted": False,
    }
    page = None
    browser = None
    try:
        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch(
                    channel=config.browser_channel or None, headless=not config.headed
                )
                storage_state, account = read_session(
                    config.data_dir / "session.json", config.username
                )
                context_options = {
                    "locale": "zh-CN",
                    "viewport": {"width": 430, "height": 932},
                    "timezone_id": "Asia/Shanghai",
                }
                if config.latitude is not None:
                    context_options["geolocation"] = {
                        "latitude": config.latitude, "longitude": config.longitude, "accuracy": 30,
                    }
                try:
                    context = browser.new_context(**context_options, storage_state=storage_state)
                except BrowserError:
                    if storage_state is None:
                        raise
                    context = browser.new_context(**context_options)
                home = urlsplit(HOME_URL)
                context.grant_permissions(["geolocation"], origin=home.scheme + "://" + home.netloc)
                result["geolocation_permission"] = "granted"
                result["location_source"] = "configured_coordinates" if config.latitude is not None else "browser"
                page = context.new_page()
                page.set_default_timeout(config.timeout_ms)
                page.set_default_navigation_timeout(config.timeout_ms)
                result["stage"] = "opening_home"
                page.goto(HOME_URL, wait_until="domcontentloaded")
                authenticate(page, config, result)
                write_json(
                    config.data_dir / "session.json",
                    {"account": config.username or account, "storage_state": context.storage_state()},
                )
                result["stage"] = "opening_signin"
                page_notice = open_signin_page(page, config)
                if page_notice:
                    result["page_notice"] = page_notice
                status, message = process_signin(page, config, config.username or account, result)
                result.update(status=status, stage="finished", message=message)
            except JobError as error:
                result.update(status=error.status, message=str(error))
            except BrowserTimeout:
                result.update(status="timeout", message="页面加载或导航超时，请查看运行截图。")
            except Exception as error:
                result.update(
                    status="error",
                    message="浏览器执行失败。请检查依赖、网络和运行目录。",
                    error_type=type(error).__name__,
                )
            finally:
                if page is not None and not page.is_closed():
                    result["route"] = safe_route(page.url)
                    try:
                        page.screenshot(
                            path=str(run_dir / "page.png"),
                            full_page=True,
                            mask=[page.locator("input[type=password], #passwordEncrypt")],
                            timeout=min(config.timeout_ms, 15000),
                        )
                        result["screenshot"] = "runs/" + run_id + "/page.png"
                    except BrowserError:
                        result["screenshot_error"] = True
                        if result["status"] in {"opened", "prepared"}:
                            result.update(status="capture_failed", message="签到页面处理完成，截图保存失败。")
                if browser is not None:
                    browser.close()
    except Exception as error:
        result.update(status="error", message="浏览器运行环境初始化失败。", error_type=type(error).__name__)
    result["finished_at"] = timestamp()
    result["notification"] = notify_dingtalk(result, config.data_dir)
    write_json(run_dir / "result.json", result)
    write_json(config.data_dir / "latest.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="实习平台每日两次签到，支持打开、提交前检查和提交。")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--headed", action="store_true", help="本地调试时显示浏览器")
    parser.add_argument("--mode", choices=["open", "prepare", "submit"], default="open")
    parser.add_argument("--slot", choices=["first", "second"])
    parser.add_argument("--scheduled", action="store_true", help="根据两个北京时间选择当前应执行的签到")
    parser.add_argument("--test-notification", action="store_true", help="发送一条钉钉连接测试消息")
    args = parser.parse_args(argv)
    load_dotenv(args.env_file, override=False)
    data_dir = args.data_dir or Path(os.getenv("SHIXI_DATA_DIR", "./data"))
    requested_slot = {"first": 1, "second": 2}.get(args.slot)
    try:
        if args.test_notification:
            result = {
                "status": "notification_test",
                "mode": "notification_test",
                "message": "钉钉消息推送连接测试。",
            }
        else:
            latitude = os.getenv("SHIXI_LATITUDE", "").strip()
            longitude = os.getenv("SHIXI_LONGITUDE", "").strip()
            proof = os.getenv("SHIXI_PROOF_PATH", "").strip()
            if args.mode == "submit" and requested_slot is None and not args.scheduled:
                raise JobError("configuration_error", "提交任务需要指定 first、second 或使用定时选择。")
            if args.scheduled:
                if requested_slot is not None:
                    raise JobError("configuration_error", "定时选择与手动指定次数需要分别运行。")
                requested_slot = scheduled_slot(
                    os.getenv("SHIXI_FIRST_TIME", ""), os.getenv("SHIXI_SECOND_TIME", "")
                )
                if requested_slot is None:
                    print(json.dumps({
                        "status": "not_due",
                        "message": "尚未到北京时间的首次签到时间。",
                    }, ensure_ascii=False))
                    return 0
            config = Config(
                username=os.getenv("SHIXI_USERNAME", "").strip(),
                password=os.getenv("SHIXI_PASSWORD", ""),
                data_dir=data_dir,
                browser_channel=os.getenv("SHIXI_BROWSER_CHANNEL", "").strip(),
                headed=args.headed,
                mode=args.mode,
                slot=requested_slot,
                latitude=float(latitude) if latitude else None,
                longitude=float(longitude) if longitude else None,
                proof_path=Path(proof) if proof else None,
            )
            validate_coordinates(config)
            with exclusive_run(config.data_dir):
                result = run_job(config)
    except ValueError:
        result = {"status": "configuration_error", "message": "定位经纬度需要填写有效数字。"}
    except JobError as error:
        result = {"status": error.status, "message": str(error)}
    except RunBusy:
        result = {"status": "busy", "message": "同一运行目录已有任务正在执行。"}
    except OSError as error:
        result = {"status": "error", "message": "无法访问运行目录。", "error_type": type(error).__name__}
    result.setdefault("mode", args.mode)
    result.setdefault("slot", requested_slot)
    if "notification" not in result:
        result["notification"] = notify_dingtalk(result, data_dir, force=args.test_notification)
    print(json.dumps(result, ensure_ascii=False))
    if args.test_notification:
        if result["notification"]["status"] == "not_configured":
            return 2
        if result["notification"]["status"] == "skipped":
            return 3
    if result["status"] in SUCCESS_STATUSES or result["status"] == "notification_test":
        if result["notification"]["status"] in {"failed", "sent_unrecorded"}:
            return 4
        return 0
    if result["status"] in {"auth_required", "login_failed", "verification_required", "authentication_incomplete"}:
        return 2
    if result["status"] == "busy":
        return 3
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
