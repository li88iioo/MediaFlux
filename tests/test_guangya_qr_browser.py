"""真实 Chrome 中验证光鸭扫码 UI。页面、静态文件和所有 API 请求均由离线夹具提供。"""

from __future__ import annotations

import base64
import io
import mimetypes
import os
import threading
import unittest
from collections import deque
from pathlib import Path
from typing import Literal
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import segno
from jinja2 import Environment, FileSystemLoader

from app import config
from app.modules import guangya_login

from .test_agent_kernel_browser import _chromium_executable, sync_playwright
from .test_agent_session_files_browser import _local_app
from .test_ui_edit_session_recovery_browser import REPLY_GATE

if sync_playwright is not None:
    from playwright.sync_api import expect

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app/static"
ORIGIN = "http://offline.invalid"
API = "/api/guangya"
QR = API + "/qr/"
CSRF = "offline-qr-csrf"
VALID = {"has_access_token": True, "has_refresh_token": True, "valid": True, "validation_status": "valid"}
QR_SIZE = 61 * 8


def qr_image() -> str:
    # 与正式票据接近的 URL 长度及模块密度，地址仅供本地 UI 测试。
    address = "https://example.invalid/activate?device_code=" + "a" * 103
    code = segno.make(address, version=9, micro=False, error="m")
    with io.BytesIO() as png:
        code.save(png, kind="png", border=4, scale=8)
        return "data:image/png;base64," + base64.b64encode(png.getvalue()).decode("ascii")


def status(name, seconds=0, interval=0):
    return {"status": name, "expires_in": seconds, "interval": interval}


@unittest.skipIf(sync_playwright is None, "未安装 Playwright")
class GuangYaQrBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert sync_playwright is not None
        playwright = cls.enterClassContext(sync_playwright())
        executable = _chromium_executable(playwright)
        if executable is None:
            raise unittest.SkipTest("未找到 Chrome 或 Chromium")
        cls.browser = playwright.chromium.launch(
            executable_path=executable, headless=True,
            args=[
                "--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "--no-proxy-server",
            ],
        )
        cls.addClassCleanup(cls.browser.close)
        cls.image = qr_image()
        env = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
        cls.html = env.get_template("guangya.html").render(
            active="guangya", app_version="offline-qr", discovery_enabled=False, agent_enabled=False,
            csrf_token=lambda: CSRF, static_url=lambda name: "/static/" + name,
            url_for=lambda name: "/" + name.split(".")[-1],
        )

    def setUp(self):
        self.qr_calls = []
        self.token_writes = []
        self.sms_posts = []
        self.qr_replies = {"start": deque(), "poll": deque(), "cancel": deque()}
        self.dir_replies = {}
        self.dir_reads = []
        self.validations = 0
        self.valid = False
        self.has_token = False
        self.errors, self.unexpected, self.contract_errors = [], [], []
        self.starting_views = 0

    def route_request(self, route):
        request = route.request
        url = urlsplit(request.url)
        path = unquote(url.path)
        if url.netloc == "offline.invalid":
            if request.method == "GET":
                if path == "/guangya":
                    self.starting_views += 1
                    route.fulfill(content_type="text/html", body=self.html)
                    return
                if path == "/dashboard":
                    route.fulfill(content_type="text/html", body="<title>离线看板</title>")
                    return
                if path.startswith("/static/"):
                    asset = (STATIC / path.removeprefix("/static/")).resolve()
                    if asset.is_relative_to(STATIC) and asset.is_file():
                        route.fulfill(
                            body=asset.read_bytes(),
                            content_type=mimetypes.guess_type(asset)[0] or "application/octet-stream",
                        )
                        return
                if path == API + "/capabilities":
                    route.fulfill(json={"sdk_available": True, "proxy_enabled": True})
                    return
                if path == API + "/dirs" and url.query in self.dir_replies:
                    self.dir_reads.append(url.query)
                    code, payload = self.dir_replies[url.query]
                    route.fulfill(status=code, json=payload)
                    return
            if request.method == "POST":
                if path == API + "/token/validate":
                    self.validations += 1
                    route.fulfill(json=VALID if self.valid else {
                        "has_access_token": self.has_token, "has_refresh_token": False,
                        "valid": False, "validation_status": "invalid",
                    })
                    return
                if path in (API + "/send_sms", API + "/login", API + "/token/clear"):
                    self.token_writes.append(path)
                    if path.endswith("/send_sms"):
                        self.sms_posts.append(("send", request.post_data_json))
                        route.fulfill(json={"success": True, "expires_in": 300, "is_user": True})
                        return
                    if path.endswith("/login"):
                        self.sms_posts.append(("login", request.post_data_json))
                        self.enable_new_account()
                    self.has_token = False
                    route.fulfill(json={"success": True})
                    return
                action = path.removeprefix(QR)
                if path.startswith(QR) and not url.query and action in self.qr_replies:
                    if (request.headers.get("content-type") != "application/json" or
                            request.headers.get("x-csrf-token") != CSRF or
                            request.headers.get("cookie") != "session=offline-web-session"):
                        self.contract_errors.append(action)
                    self.qr_calls.append((action, request.post_data_json))
                    if self.qr_replies[action]:
                        code, payload = self.qr_replies[action].popleft()
                    elif action == "cancel":
                        code, payload = 200, status("cancelled")
                    else:
                        code, payload = 500, {"error": "额外请求"}
                        self.unexpected.append(action)
                    route.fulfill(status=code, json=payload)
                    return
        self.unexpected.append(request.method + " " + request.url)
        route.abort()

    def open_page(self, width=1280, *, color_scheme: Literal["light", "dark"] = "light"):
        self.mobile = width < 600
        context = self.browser.new_context(
            viewport={"width": width, "height": 844 if self.mobile else 900},
            color_scheme=color_scheme, is_mobile=self.mobile, has_touch=self.mobile,
            service_workers="block", reduced_motion="reduce",
        )
        self.addCleanup(context.close)
        context.add_cookies([{"name": "session", "value": "offline-web-session", "url": ORIGIN}])
        context.add_init_script(REPLY_GATE)
        context.route("**/*", self.route_request)
        context.route_web_socket("**/*", lambda ws: ws.close())
        self.page = context.new_page()
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.set_default_timeout(4000)
        self.page.goto(ORIGIN + "/guangya")
        expect(self.page.locator("#gyStatusLoggedIn" if self.valid else "#gyStatusLoggedOut")).to_be_visible()
        self.page.clock.install()
        return context

    def tearDown(self):
        self.assertEqual(self.errors, [], "页面脚本不能报错")
        self.assertEqual(self.unexpected, [], "所有请求都必须局限于离线夹具")
        self.assertEqual(self.contract_errors, [], "扫码必须使用带会话与 CSRF 的 POST JSON")

    def activate(self, locator):
        locator.tap() if self.mobile else locator.click()

    def button(self, name):
        return self.page.get_by_role("button", name=name, exact=True)

    def hold(self, action, key):
        self.page.evaluate("item => uiHoldReplies.push(item)", {"path": QR + action, "key": key})

    def wait_held(self, key):
        self.page.wait_for_function("key => uiReplyGates[key]?.ready", arg=key)

    def release(self, key):
        self.page.evaluate("key => uiReplyGates[key].release()", key)
        self.page.wait_for_function("key => uiReplyGates[key].delivered", arg=key)

    def add_start(self, login_id, seconds=119, interval=2):
        self.qr_replies["start"].append(
            (200, {**status("waiting", seconds, interval), "login_id": login_id, "image": self.image})
        )

    def start(self, login_id, seconds=119, interval=2):
        self.add_start(login_id, seconds, interval)
        self.activate(self.page.locator("#gyQrStartBtn"))
        self.wait_for_picture()

    def wait_for_picture(self):
        expect(self.page.get_by_role("img", name="光鸭登录二维码")).to_be_visible()
        self.page.wait_for_function("document.getElementById('gyQrImage').naturalWidth === " + str(QR_SIZE))

    def wait_for_root(self):
        expect(self.page.get_by_text("新账号根目录", exact=True)).to_be_visible()
        expect(self.page.locator("#gyBreadcrumb")).to_have_text("根目录")
        expect(self.page.locator("#gyStatusLoggedOut")).to_be_hidden()

    def enable_new_account(self):
        self.valid = True
        self.dir_replies["parent_id=0"] = (200, [{"file_id": "new", "name": "新账号根目录", "is_dir": True}])

    def boxes(self, selectors):
        return self.page.evaluate(
            """selectors => selectors.map(selector => {
                const {x, y, width, height} = document.querySelector(selector).getBoundingClientRect();
                return [x + scrollX, y + scrollY, width, height];
            })""", selectors,
        )

    def assert_same_boxes(self, selectors, original):
        for selector, before, after in zip(selectors, original, self.boxes(selectors), strict=True):
            for origin, current in zip(before, after, strict=True):
                self.assertAlmostEqual(origin, current, delta=0.5, msg=selector)

    def test_long_qr_layout_is_stable_on_desktop_and_narrow_touch_screens(self):
        for width in (1280, 390, 320):
            with self.subTest(width=width):
                context = self.open_page(width, color_scheme="dark" if width == 320 else "light")
                self.add_start(f"layout-{width}", interval=10)
                self.hold("start", "layout")
                expect(self.button("扫码登录")).to_be_enabled()
                expect(self.button("短信登录")).to_be_enabled()
                expect(self.button("取消扫码")).to_be_hidden()
                self.assertTrue(self.page.locator("#gyQrPlaceholder").evaluate("img => img.naturalWidth > 0"))
                self.assertNotIn(self.button("扫码登录").evaluate("el => getComputedStyle(el).backgroundColor"),
                                 ("transparent", "rgba(0, 0, 0, 0)"))
                expect(self.page.get_by_label("手机号", exact=True)).to_be_hidden()
                expect(self.page.get_by_role("img", name="光鸭登录二维码")).to_be_hidden()
                details = self.page.locator("#gyAuthSideTitle")
                expect(self.page.get_by_text("/gylogin", exact=True)).to_be_hidden()
                self.activate(details)
                expect(self.page.get_by_text("/gylogin", exact=True)).to_be_visible()
                expect(self.page.get_by_text("无需先清除 Token。", exact=False)).to_be_visible()
                self.activate(details)
                self.assertEqual(self.qr_calls, [])

                shared = ["#gyStatusLoggedOut", ".gy-qr-frame", "#gyAuthSideTitle", ".gy-auth-bottom"]
                controls = [*shared, ".gy-auth-methods", "#gyQrStartBtn"]
                shared_boxes = self.boxes(shared)
                initial = self.boxes(controls)
                self.activate(self.button("扫码登录"))
                self.wait_held("layout")
                expect(self.button("生成中…")).to_be_disabled()
                self.page.locator("#gyQrStartBtn").evaluate("button => button.click()")
                self.assertEqual(self.qr_calls, [("start", {})])
                self.assert_same_boxes(controls, initial)

                self.release("layout")
                self.wait_for_picture()
                expect(self.page.get_by_role("timer")).to_have_text("剩余 01:59")
                expect(self.button("刷新二维码")).to_be_enabled()
                self.assert_same_boxes(controls, initial)
                self.assertLessEqual(self.page.evaluate("document.documentElement.scrollWidth"), width)
                rectangle = self.page.locator("#gyQrImage").bounding_box()
                assert rectangle is not None
                self.assertEqual((rectangle["width"], rectangle["height"]), (232, 232))
                self.assertGreaterEqual(rectangle["x"], 0)
                self.assertLessEqual(rectangle["x"] + rectangle["width"], width)
                self.assertIsNone(self.page.evaluate("""() => {
                    const stores = JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)]);
                    return ['layout-', 'data:image/png'].find(secret => stores.includes(secret)) ?? null;
                }"""))
                evidence = os.getenv("GUANGYA_QR_SCREENSHOT_DIR")
                if evidence and width in (1280, 390):
                    target = Path(evidence)
                    target.mkdir(parents=True, exist_ok=True)
                    name = "desktop" if width == 1280 else "mobile"
                    self.page.screenshot(path=str(target / f"guangya-qr-{name}.png"))

                with self.page.expect_response("**" + QR + "cancel"):
                    self.activate(self.button("短信登录"))
                expect(self.page.get_by_label("手机号", exact=True)).to_be_visible()
                expect(self.button("发送验证码")).to_be_enabled()
                self.assert_same_boxes(shared, shared_boxes)
                self.assertEqual(self.qr_calls, [("start", {}), ("cancel", {"login_id": f"layout-{width}"})])
                self.qr_calls.clear()
                context.close()

    def test_poll_is_serial_honors_server_interval_and_success_reopens_root(self):
        self.valid = True
        self.dir_replies = {
            "parent_id=0": (200, [{"file_id": "old", "name": "旧账号目录", "is_dir": True}]),
            "parent_id=old": (200, [{"file_id": "nested", "name": "旧账号子目录", "is_dir": True}]),
            "parent_id=nested": (409, {"error": "已失效", "error_code": "guangya_login_required"}),
        }
        self.open_page()
        self.page.get_by_title("打开 旧账号目录", exact=True).click()
        self.page.get_by_title("打开 旧账号子目录", exact=True).click()
        expect(self.page.locator("#gyLoginReason")).to_contain_text("已失效")
        self.start("for-root")
        self.qr_replies["poll"].append((200, status("waiting", 90, 5)))
        self.hold("poll", "slow")
        self.page.clock.fast_forward(2000)
        self.wait_held("slow")
        self.page.clock.fast_forward(6000)
        self.assertEqual(self.qr_calls, [("start", {}), ("poll", {"login_id": "for-root"})])

        self.release("slow")
        expect(self.page.get_by_role("timer")).to_have_text("剩余 01:30")
        self.page.clock.run_for(3900)
        self.assertEqual(len(self.qr_calls), 2)
        self.enable_new_account()
        self.qr_replies["poll"].append((200, status("completed")))
        self.page.clock.fast_forward(1300)
        self.wait_for_root()
        self.assertEqual(self.qr_calls, [("start", {}), *[("poll", {"login_id": "for-root"})] * 2])
        self.assertEqual(self.dir_reads, ["parent_id=0", "parent_id=old", "parent_id=nested", "parent_id=0"])
        self.assertEqual(self.starting_views, 2)

    def test_switch_during_start_cancels_late_ticket_and_blocks_sms_writes(self):
        self.open_page(390)
        self.add_start("late-start")
        self.hold("start", "issue")
        self.hold("cancel", "retire")
        self.activate(self.button("扫码登录"))
        self.wait_held("issue")
        self.activate(self.button("短信登录"))
        notice = self.page.locator("#gySmsQrNotice")
        expect(notice).to_be_visible()
        expect(notice).to_have_text("正在核对扫码结果…")
        phone = self.page.get_by_label("手机号", exact=True)
        phone.fill("13000000000")
        phone.press("Enter")
        expect(self.button("发送验证码")).to_be_disabled()
        self.assertEqual(self.token_writes, [])
        self.release("issue")
        self.wait_held("retire")
        self.activate(self.button("返回登录方式"))
        expect(self.button("核对中…")).to_be_disabled()
        expect(self.page.locator("#gyQrImage")).not_to_have_attribute("src", self.image)

        self.release("retire")
        expect(self.button("重新生成二维码")).to_be_enabled()
        self.start("fresh")
        self.assertEqual(self.qr_calls, [
            ("start", {}), ("cancel", {"login_id": "late-start"}), ("start", {}),
        ])

    def test_refresh_cancels_first_and_ignores_late_reply_after_cancelled(self):
        self.has_token = True
        self.open_page()
        self.start("first")
        self.qr_replies["poll"].append((200, status("waiting", 100, 2)))
        self.hold("poll", "old-poll")
        self.page.clock.fast_forward(2000)
        self.wait_held("old-poll")
        self.hold("cancel", "cancel-old")
        self.activate(self.button("刷新二维码"))
        self.wait_held("cancel-old")
        expect(self.button("核对中…")).to_be_disabled()
        expect(self.button("取消扫码")).to_be_disabled()
        expect(self.page.locator("#gyClearLoginTokenBtn")).to_be_disabled()
        expect(self.page.locator("#gyQrImage")).to_be_hidden()
        self.page.clock.fast_forward(5000)
        self.assertEqual(self.qr_calls, [("start", {}), ("poll", {"login_id": "first"}), ("cancel", {"login_id": "first"})])

        self.add_start("replacement", interval=10)
        self.release("cancel-old")
        self.wait_for_picture()
        self.assertTrue(self.page.evaluate("uiReplyGates['old-poll'].aborted"))
        self.release("old-poll")
        expect(self.button("刷新二维码")).to_be_enabled()
        self.assertEqual(self.qr_calls[-1], ("start", {}))
        self.assertEqual(len(self.qr_calls), 4)
        self.assertEqual(self.starting_views, 1)

    def test_cancel_can_report_committed_login_and_never_unlocks_other_writes(self):
        self.has_token = True
        self.open_page(390)
        self.start("committed")
        self.qr_replies["poll"].append((502, {"error": "模拟断线"}))
        self.hold("poll", "lost-poll")
        self.page.clock.fast_forward(2000)
        self.wait_held("lost-poll")
        self.qr_replies["cancel"].append((200, status("completed")))
        self.hold("cancel", "committed-cancel")
        self.activate(self.button("取消扫码"))
        self.wait_held("committed-cancel")
        expect(self.page.locator("#gyQrStatus")).to_have_text("正在核对扫码结果…")
        expect(self.page.locator("#gyClearLoginTokenBtn")).to_be_disabled()
        self.activate(self.button("短信登录"))
        phone = self.page.get_by_label("手机号", exact=True)
        phone.fill("13000000000")
        phone.press("Enter")
        expect(self.button("发送验证码")).to_be_disabled()
        self.assertEqual(self.token_writes, [])

        self.release("lost-poll")
        self.enable_new_account()
        self.page.evaluate("uiReplyGates['committed-cancel'].release()")
        self.wait_for_root()
        self.assertEqual(self.qr_calls, [
            ("start", {}), ("poll", {"login_id": "committed"}), ("cancel", {"login_id": "committed"}),
        ])
        self.assertEqual(self.token_writes, [])

    def test_poll_terminal_completion_wins_after_countdown_reaches_zero(self):
        self.open_page()
        self.start("slow-completed", seconds=6)
        self.qr_replies["poll"].append((200, status("completed")))
        self.hold("poll", "completed")
        self.hold("cancel", "expiry-check")
        self.qr_replies["cancel"].append((503, {"error": "模拟核对请求丢失"}))
        self.page.clock.fast_forward(2000)
        self.wait_held("completed")
        self.page.clock.fast_forward(4500)
        self.wait_held("expiry-check")
        expect(self.page.get_by_role("timer")).to_be_hidden()
        expect(self.page.locator("#gyQrStatus")).to_have_text("正在核对扫码结果…")

        self.release("completed")
        expect(self.page.locator("#gyQrStatus")).to_have_text("登录成功，正在打开云盘…")
        expect(self.button("短信登录")).to_be_disabled()
        self.assertEqual(self.starting_views, 1)
        self.enable_new_account()
        self.page.evaluate("uiReplyGates['expiry-check'].release()")
        self.wait_for_root()
        self.assertEqual(self.qr_calls[-1], ("cancel", {"login_id": "slow-completed"}))

    def test_unknown_cancellation_can_recheck_then_expiry_allows_explicit_retry(self):
        self.open_page()
        self.start("expiring", seconds=5, interval=10)
        self.qr_replies["cancel"].append((502, {"error": "模拟断线"}))
        self.page.clock.fast_forward(5100)
        expect(self.button("核对登录结果")).to_be_enabled()
        expect(self.page.locator("#gyQrStatus")).to_have_text("扫码结果暂未确认，请重新核对。")
        expect(self.page.locator("#gyQrImage")).to_be_hidden()
        self.activate(self.button("核对登录结果"))
        expect(self.page.locator("#gyQrStatus")).to_have_text("二维码已过期，请重新生成。")
        self.start("after-expiry")
        self.assertEqual(self.qr_calls, [
            ("start", {}), ("cancel", {"login_id": "expiring"}),
            ("cancel", {"login_id": "expiring"}), ("start", {}),
        ])

    def test_server_terminal_failures_release_ticket_for_a_new_attempt(self):
        self.open_page()
        self.qr_replies["start"].append((502, {"error": "模拟服务不可用"}))
        self.activate(self.button("扫码登录"))
        expect(self.page.locator("#gyQrStatus")).to_contain_text("二维码生成失败")
        for terminal, message in (
            ("denied", "拒绝了本次登录"), ("stale", "本次登录已失效"),
            ("failed", "扫码登录失败"), ("expired", "二维码已过期"),
            ("cancelled", "本次扫码已停止"),
        ):
            with self.subTest(terminal=terminal):
                self.start(terminal)
                self.qr_replies["poll"].append((200, status(terminal)))
                self.page.clock.fast_forward(2000)
                expect(self.page.locator("#gyQrStatus")).to_contain_text(message)
                expect(self.page.locator("#gyQrImage")).to_be_hidden()
                expect(self.button("重新生成二维码")).to_be_enabled()
                self.assertEqual(self.qr_calls[-2:], [("start", {}), ("poll", {"login_id": terminal})])
        self.assertEqual(len(self.qr_calls), 11)

    def test_returning_to_login_after_other_device_authorized_opens_root(self):
        self.open_page(390)
        self.enable_new_account()
        self.page.evaluate("""() => {
            document.dispatchEvent(new Event('visibilitychange'));
            window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}));
        }""")
        self.wait_for_root()
        self.assertEqual(self.validations, 3)  # 首检、回页、重载后的首检。
        self.assertEqual(self.dir_reads, ["parent_id=0"])
        self.assertEqual(self.token_writes, [])

    def test_stale_qr_after_other_device_authorized_opens_root(self):
        self.open_page(390)
        self.start("old-ticket")
        self.enable_new_account()
        self.qr_replies["poll"].append((200, status("stale")))
        self.page.clock.fast_forward(2000)
        self.wait_for_root()
        self.assertEqual(self.qr_calls, [("start", {}), ("poll", {"login_id": "old-ticket"})])
        self.assertEqual(self.dir_reads, ["parent_id=0"])
        self.assertEqual(self.token_writes, [])

    def test_late_passive_validation_yields_to_sms_login_intent(self):
        self.open_page(390)
        self.enable_new_account()
        self.page.evaluate("""() => {
            uiHoldReplies.push({path: '/api/guangya/token/validate', key: 'passive'});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        self.wait_held("passive")
        self.activate(self.button("短信登录"))
        phone = self.page.get_by_label("手机号", exact=True)
        phone.fill("13000000000")
        self.release("passive")
        expect(phone).to_have_value("13000000000")
        expect(self.page.locator("#gyStatusLoggedOut")).to_be_visible()
        self.assertTrue(self.page.evaluate("uiReplyGates.passive.aborted"))
        self.assertEqual(self.dir_reads, [])
        self.assertEqual(self.token_writes, [])

    def test_editing_sent_phone_requires_a_fresh_sms_before_login(self):
        self.open_page(390)
        self.activate(self.button("短信登录"))
        phone = self.page.get_by_label("手机号", exact=True)
        code = self.page.locator("#gyCode")
        phone.fill("13000000000")
        self.activate(self.button("发送验证码"))
        expect(code).to_be_visible()
        code.fill("123456")
        phone.fill("13100000000")
        expect(code).to_be_hidden()
        expect(code).to_have_value("")
        expect(self.page.locator("#gyLoginBtn")).to_be_disabled()
        expect(self.page.locator("#gyMsg")).to_contain_text("请重新发送验证码")
        self.assertEqual(self.sms_posts, [("send", {"phone": "13000000000"})])

        self.activate(self.button("发送验证码"))
        expect(code).to_be_visible()
        code.fill("654321")
        self.activate(self.button("登录"))
        self.wait_for_root()
        self.assertEqual(self.sms_posts[1:], [
            ("send", {"phone": "13100000000"}),
            ("login", {"phone": "13100000000", "code": "654321"}),
        ])

    def test_editing_phone_during_send_discards_late_challenge_even_after_editing_back(self):
        self.open_page(390)
        self.activate(self.button("短信登录"))
        phone = self.page.get_by_label("手机号", exact=True)
        phone.fill("13000000000")
        self.page.evaluate("uiHoldReplies.push({path: '/api/guangya/send_sms', key: 'sms'})")
        self.activate(self.button("发送验证码"))
        self.wait_held("sms")
        phone.fill("13100000000")
        phone.fill("13000000000")
        self.page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.assertEqual(self.validations, 1)
        self.release("sms")
        expect(self.page.locator("#gyCode")).to_be_hidden()
        expect(self.page.locator("#gyLoginBtn")).to_be_disabled()
        expect(self.page.locator("#gyMsg")).to_contain_text("请重新发送验证码")
        expect(self.button("发送验证码")).to_be_enabled()
        self.assertEqual(self.sms_posts, [("send", {"phone": "13000000000"})])

    def test_leaving_page_sends_cancel_for_issued_ticket(self):
        # Chrome 卸载页面后可能不再把 keepalive 请求交给 Playwright 路由。
        # 直接在本机 MF 服务端验证请求经过登录、CSRF 校验，且只取消原会话的票据。
        arrived = threading.Event()
        ticket = guangya_login.QRLogin("before-navigation", base64.b64decode(self.image.split(",")[1]), 120, 20)

        def cancelled(_owner, _login_id):
            arrived.set()
            return status("cancelled")

        with (
            _local_app() as origin,
            patch.object(guangya_login, "start", return_value=ticket) as issue,
            patch.object(guangya_login, "cancel", side_effect=cancelled) as cancel,
            self.browser.new_context(viewport={"width": 1280, "height": 900}) as context,
        ):
            self.page = page = context.new_page()
            page.set_default_timeout(6000)
            page.on("pageerror", lambda error: self.errors.append(str(error)))
            page.goto(origin + "/login")
            username, password = config.web_credentials()
            page.locator("#login-username").fill(username)
            page.locator("#login-password").fill(password)
            page.get_by_role("button", name="验证凭证进入系统").click()
            page.wait_for_load_state("load")
            page.goto(origin + "/guangya")
            self.button("扫码登录").click()
            self.wait_for_picture()
            page.get_by_role("link", name="看板", exact=True).click()
            self.assertTrue(arrived.wait(4))
            page.go_back()
            expect(self.button("扫码登录")).to_be_enabled()
            expect(page.locator("#gyQrImage")).to_be_hidden()
            issue.assert_called_once()
            cancel.assert_called_once_with(issue.call_args.args[0], ticket.login_id)
