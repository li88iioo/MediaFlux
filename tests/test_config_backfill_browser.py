"""配置回填与保存：真实应用 + Chromium，全离线。

页面、静态资源和 /api 请求全部转发给进程内 TestClient 上的真实应用（真实安装、
user.env、路由、模板与 JS）；进程内对外 socket 连接被禁止。验证缺失默认、显式空值
和非标准真值经 GET → fillConfigFields 回填的结果，以及 Cron 清空后保存被拒绝、草稿
保留、配置文件不变。
"""
from __future__ import annotations

import json
import os
import socket
import unittest
from queue import Queue
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from app import config, database as db
from app.clients.base import DashboardData
from app.defaults import DEFAULT_BOOL_CONFIG_VALUES
from app.main import create_app
from tests.support import FakeTelegramBot, initialized_web_runtime

try:
    from .test_agent_kernel_browser import _chromium_executable, sync_playwright
    from .test_config_empty_values_api import login, write_raw
except ImportError:
    from test_agent_kernel_browser import _chromium_executable, sync_playwright
    from test_config_empty_values_api import login, write_raw

ORIGIN = "http://app.test"
ORGANIZE_DEFAULT_ON = frozenset(key for key, value in DEFAULT_BOOL_CONFIG_VALUES.items() if key.startswith("GY_ORGANIZE_") and value)
READY = {
    "/organize": "document.getElementById('saveOrganizeConfigBtn')?.getAttribute('aria-busy') === 'false'",
    "/organize-rules": "document.getElementById('saveOrganizeConfigBtn')?.getAttribute('aria-busy') === 'false'",
    "/guangya/strm": "!document.getElementById('saveStrmBtn')?.disabled",
    "/guangya/offline": "!document.getElementById('saveOfflineBtn')?.disabled",
    "/settings": "document.getElementById('settingsForm')?.getAttribute('aria-busy') === 'false'",
    "/rss": "typeof rssSubsLoaded !== 'undefined' && rssSubsLoaded === true",
    "/": "!!document.querySelector('[data-open-media-config]')",
}
# 让已取消的 HTTP 请求仍可完成，以便验证页面对迟到响应的判断。
DELIVER_STALE_CRON_VALIDATIONS = """
(() => {
    const original = window.fetch.bind(window);
    window.cronValidationResponses = [];
    window.fetch = async (url, options) => {
        if (url !== '/api/strm/schedule/validate') return original(url, options);
        const response = await original(url, {...options, signal: undefined});
        const expression = JSON.parse(options.body).cron;
        const json = response.json.bind(response);
        response.json = async () => {
            const data = await json();
            requestAnimationFrame(() => window.cronValidationResponses.push(expression));
            return data;
        };
        return response;
    };
})();
"""


@unittest.skipIf(sync_playwright is None, "未安装 Playwright")
class ConfigBackfillBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert sync_playwright is not None
        cls.playwright = cls.enterClassContext(sync_playwright())
        executable = _chromium_executable(cls.playwright)
        if executable is None:
            raise unittest.SkipTest("未找到 Chromium")
        cls.browser = cls.playwright.chromium.launch(
            executable_path=executable, headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-background-networking"],
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.enterContext(initialized_web_runtime())
        real_connect = socket.socket.connect

        def offline_connect(sock, address):
            host = address[0] if isinstance(address, tuple) else str(address)
            if host not in {"127.0.0.1", "::1", "localhost"}:
                raise OSError("offline browser test: outbound connection blocked")
            return real_connect(sock, address)

        self.enterContext(patch.object(socket.socket, "connect", offline_connect))
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        self.addCleanup(self.client.close)
        login(self.client)  # 真实登录；页面脚本自带 CSRF 头，经代理原样转发
        self.config_posts: list[tuple[int, dict]] = []
        self.errors: list[str] = []
        self.unexpected: list[str] = []
        self.context = self.browser.new_context(
            viewport={"width": 1280, "height": 900}, service_workers="block", reduced_motion="reduce",
        )
        self.addCleanup(self.context.close)
        self.context.route("**/*", self._proxy)

    def tearDown(self):
        self.assertEqual(self.errors, [], "页面不能有未处理脚本异常")
        self.assertEqual(self.unexpected, [], "浏览器只能访问本地应用")

    def _proxy(self, route):
        request = route.request
        url = urlsplit(request.url)
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            self.unexpected.append(request.url)
            route.abort()
            return
        headers = {
            key: value for key, value in request.headers.items()
            if key.lower() in {"content-type", "x-csrf-token", "accept"}
        }
        response = self.client.request(
            request.method, url.path + (f"?{url.query}" if url.query else ""),
            content=request.post_data_buffer, headers=headers, follow_redirects=False,
        )
        if request.method == "POST" and url.path == "/api/config":
            self.config_posts.append((response.status_code, request.post_data_json))
        route.fulfill(
            status=response.status_code,
            headers={"content-type": response.headers.get("content-type", "application/octet-stream")},
            body=response.content,
        )

    def _open(self, path: str, *, width: int | None = None):
        page = self.context.new_page()
        if width is not None:
            page.set_viewport_size({"width": width, "height": 844})
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto(ORIGIN + path)
        page.wait_for_function(READY[path.split("#")[0]])
        return page

    @staticmethod
    def _write(**values: str) -> None:
        write_raw(**values)

    @staticmethod
    def _checked(page, key: str) -> bool:
        return page.locator(f'[data-key="{key}"]').first.is_checked()

    def _publish_organize_summary(self, status: str, *sources: dict) -> None:
        from app.modules.organize_scheduler import OrganizeScheduler
        from app.modules.organize_tasks import OrganizeTaskManager, _merge_source_stats

        # 模拟来源执行回执，由实际任务汇总、状态接口和模板送入 Chromium。
        stats: dict = {}
        for source in sources:
            _merge_source_stats(stats, source)
        manager = OrganizeTaskManager()
        manager._task = {
            "id": "fixture-organize", "status": status, "stats": stats,
            "message": "整理任务部分完成" if status == "partial" else "整理任务已完成",
            "current_source": "整理来源", "error": "",
        }
        scheduler = OrganizeScheduler(manager=manager)
        scheduler._active_task_id = manager._task["id"]
        self.enterContext(patch("app.modules.organize_tasks.get_organize_manager", return_value=manager))
        self.enterContext(patch("app.modules.organize_scheduler.get_organize_scheduler", return_value=scheduler))

    def _publish_partial_cleanup(self) -> None:
        self._publish_organize_summary(
            "partial",
            {
                "moved": 18, "skipped": 0, "failed": 0, "empty_dirs_cleaned": 0,
                "empty_dir_cleanup_not_empty": 20, "empty_dir_cleanup_failed": 5,
                "empty_dir_cleanup_reasons": ["光鸭目录分页条目数与总数不一致，读取不完整"],
            },
            {"moved": 6, "source_dir_cleanup_not_empty": 1},
            {"moved": 4, "source_dir_cleanup_failed": 1},
        )

    def test_organize_preview_discloses_scan_limits_and_rechecks_rules_after_confirmation(self):
        from playwright.sync_api import expect
        from app.modules.organize_models import OrganizePlan
        from app.modules.organize_tasks import get_organize_manager

        self._write(
            GY_ORGANIZE_SOURCE_DIRS='[{"id":"100","name":"剧A"},{"id":"200","name":"剧B"}]',
            GY_ORGANIZE_TARGET_DIR="300", GY_ORGANIZE_TARGET_DIR_NAME="归档",
            GY_ORGANIZE_RECYCLE_DUPLICATES_ENABLED="0",
        )
        headers = login(self.client)
        scan = self.enterContext(patch("app.modules.organize_service.Organizer")).return_value
        scan.organize.side_effect = [
            ([], {"total": 0, "scan_complete": False, "scan_errors": ["读取失败"]}),
            ([], {"total": 0}),
            ([OrganizePlan("v1", "A.mkv", "/A.mkv", action="move")], {"total": 1}),
            ([], {"total": 0}),
        ]
        start = self.enterContext(patch.object(get_organize_manager(), "start"))
        page = self._open("/organize")
        stats = page.locator("#previewStats")
        page.locator("#previewBtn").click()
        expect(stats).to_contain_text("未能完整读取")
        page.locator("#r_maxfiles").fill("1")
        expect(stats).to_be_hidden()
        page.locator("#previewBtn").click()
        expect(stats).to_contain_text("上限")
        with page.expect_response("**/api/config"):
            page.get_by_role("button", name="移除 剧A").click()
        expect(page.locator("#previewCard")).to_be_hidden()
        page.locator("#previewBtn").click()
        expect(stats).to_be_visible()
        page.locator("#runOrganizeBtn").click()
        dialog = page.locator("#appConfirmModal")
        expect(dialog).to_contain_text("剧B（200）")
        expect(dialog).not_to_contain_text("剧A")
        expect(dialog).to_contain_text("归档（300）")
        page.get_by_placeholder("ORGANIZE").fill("ORGANIZE")
        self.client.post("/api/config", headers=headers,
                         json={"GY_ORGANIZE_RECYCLE_DUPLICATES_ENABLED": "1"}).raise_for_status()
        with page.expect_response("**/api/guangya/organize/run") as result:
            page.locator("#appConfirmSubmit").click()
        self.assertEqual(result.value.status, 409)
        self.assertIn("重新预览", result.value.json()["error"])
        start.assert_not_called()

    def test_regex_preview_does_not_force_sample_type_or_save_after_form_edits(self):
        from playwright.sync_api import expect
        from app.modules.tmdb_regex_rules import list_rules

        page = self._open("/organize-rules")
        page.locator("#openTmdbRegexRulesBtn").click()
        page.locator("#newTmdbRegexRuleBtn").click()
        for key, value in (("RuleName", "Window"), ("RulePattern", "Window"), ("TmdbId", "456")):
            page.locator("#tmdbRegex" + key).fill(value)
        sample = page.locator("#tmdbRegexSampleFilename")
        sample.fill("Window.2024.mkv")
        page.locator("#tmdbRegexMediaType").select_option("tv")
        save = page.locator("#saveTmdbRegexRuleBtn")
        save.click()
        expect(page.locator("#tmdbRegexSamplePreview")).to_contain_text("样例未命中")
        sample.fill("Window.S01E02.mkv")
        target = page.locator("#tmdbRegexTmdbId")

        def edit_during_preview(route):
            target.fill("789")
            self._proxy(route)

        page.route("**/api/tools/tmdb-regex-rules/preview", edit_during_preview)
        with patch("app.routes.tools_api._validate_tmdb_regex_target", return_value={
            "tmdb_id": "456", "title": "Window", "media_type": "tv",
        }):
            save.click()
            expect(page.locator("#tmdbRegexRuleFormState")).to_contain_text("内容已变更")
        expect(target).to_have_value("789")
        self.assertEqual(list_rules(), [])

    def test_organize_partial_cleanup_shows_real_aggregate_and_fits_narrow_screens(self):
        from playwright.sync_api import expect

        self._publish_partial_cleanup()
        page = self._open("/organize")
        tag = page.locator("#organizeStateTag")
        detail = page.locator("#organizeStatusDetail")
        icon = page.locator("#organizeStatusIcon")
        expect(tag).to_have_text("部分完成")
        expect(icon.locator("svg.lucide-triangle-alert")).to_be_visible(timeout=1200)
        self.assertFalse(tag.evaluate("el => el.classList.contains('is-success')"))
        for fragment in ("已移动 28", "已清理 0 个空目录", "判为非空，保留 21 个目录", "空目录清理失败 6 个", "分页条目数"):
            expect(detail).to_contain_text(fragment, timeout=1200)
        expect(detail).not_to_contain_text("失败 0")
        tile = page.locator("#organizeStatusBox")
        run = page.locator("#runOrganizeBtn")
        expect(run).to_be_enabled()
        expect(page.locator("#stopOrganizeBtn")).to_be_disabled()
        expect(page.locator("#cleanEmptyBtn")).to_be_enabled()
        for width in (1280, 390, 320):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 900})
                tile.scroll_into_view_if_needed()
                tile_box = tile.bounding_box()
                assert tile_box is not None
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                for item in (tag, icon, detail):
                    box = item.bounding_box()
                    assert box is not None
                    self.assertGreaterEqual(box["x"], tile_box["x"])
                    self.assertLessEqual(box["x"] + box["width"], tile_box["x"] + tile_box["width"])
                if width < 600:
                    detail_box = detail.bounding_box()
                    assert detail_box is not None
                    self.assertGreater(detail_box["width"], tile_box["width"] * 0.8)
        text_node = detail.evaluate_handle("el => el.firstChild")
        run_box = run.bounding_box()
        with page.expect_response("**/api/guangya/organize/status") as refresh:
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        self.assertIsNone(refresh.value.finished())
        page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        self.assertTrue(detail.evaluate("(el, node) => el.firstChild === node", text_node))
        self.assertEqual(run.bounding_box(), run_box)

    def test_organize_completed_cleanup_keeps_nonempty_and_protected_roots_out_of_failures(self):
        from playwright.sync_api import expect

        self._publish_organize_summary(
            "completed",
            {
                "moved": 3, "skipped": 0, "failed": 0, "empty_dirs_cleaned": 2, "source_dir_cleaned": 1,
                "empty_dir_cleanup_not_empty": 1,
            },
            {
                "moved": 1, "empty_dirs_cleaned": 1, "source_dir_cleanup_protected": 1,
                "empty_dir_cleanup_reasons": ["配置的来源根目录按安全策略保留，仅清理其中的空子目录"],
            },
        )
        page = self._open("/organize")
        expect(page.locator("#organizeStateTag")).to_have_text("已完成")
        expect(page.locator("#organizeStatusIcon svg.lucide-check-circle-2")).to_be_visible(timeout=1200)
        detail = page.locator("#organizeStatusDetail")
        for fragment in ("已清理 3 个空目录", "判为非空，保留 1 个目录", "来源根目录按安全策略保留"):
            expect(detail).to_contain_text(fragment, timeout=1200)
        expect(detail).not_to_contain_text("失败")

    def test_organize_scheduled_partial_cleanup_shows_the_same_summary(self):
        from playwright.sync_api import expect

        self._write(GY_ORGANIZE_SCHEDULE_ENABLED="1")
        self._publish_partial_cleanup()
        page = self._open("/organize-rules#delivery")
        page.set_viewport_size({"width": 320, "height": 900})
        detail = page.locator("#organizeScheduleLast")
        expect(detail).to_be_visible()
        for fragment in ("最近结果：部分完成", "判为非空，保留 21 个目录", "空目录清理失败 6 个", "分页条目数"):
            expect(detail).to_contain_text(fragment, timeout=1200)
        expect(detail).not_to_contain_text("失败 0")
        self.assertTrue(detail.evaluate("""el => {
            const box = el.parentElement.getBoundingClientRect();
            const row = el.closest('.organize-cron-flex-row').getBoundingClientRect();
            return el.getBoundingClientRect().bottom <= box.bottom && box.width >= row.width - 1;
        }"""))
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 320)

    def test_settings_same_document_links_and_history_select_panel_without_losing_draft(self):
        from playwright.sync_api import expect

        page = self._open("/settings#console")
        username = page.locator('[data-key="ENV_WEB_PASSPORT"]')
        username.fill("unsaved-draft")
        page.evaluate("location.hash = 'telegram'")
        expect(page.locator('[data-settings-panel="telegram"]')).to_be_visible()
        expect(page.locator('[data-settings-target="telegram"]')).to_have_attribute("aria-selected", "true")
        page.go_back()
        expect(page.locator('[data-settings-panel="console"]')).to_be_visible()
        expect(username).to_have_value("unsaved-draft")
        page.evaluate("location.hash = 'not-a-panel'")
        expect(page.locator('[data-settings-panel="console"]')).to_be_visible()
        page.wait_for_function("location.hash === '#console'")

    def test_connection_tests_do_not_reuse_credentials_cleared_in_the_form(self):
        from playwright.sync_api import expect

        self._write(TG_BOT_TOKEN="123:stored-token", TG_CHAT_ID="456", TMDB_API_KEY="stored-tmdb-key")
        with patch("app.modules.telegram_connection_test.send_test_message", return_value=SimpleNamespace(message_id=1)) as send:
            page = self._open("/settings#telegram")
            page.locator('#testTelegramBtn').click()
            expect(page.locator('[data-settings-panel="telegram"] [data-settings-state]')).to_contain_text('测试消息已发送')
            send.assert_called_once_with("123:stored-token", "456")
            page.locator('[data-key="TG_BOT_TOKEN"]').locator('..').locator('.secret-input-clear').click()
            page.locator('#testTelegramBtn').click()
            expect(page.locator('[data-settings-panel="telegram"] [data-settings-state]')).to_contain_text('Bot Token')
            self.assertEqual(send.call_count, 1)
            page.locator('[data-key="TG_BOT_TOKEN"]').fill("789:draft-token")
            page.locator('[data-key="TG_CHAT_ID"]').fill("")
            page.locator('#testTelegramBtn').click()
            expect(page.locator('[data-settings-panel="telegram"] [data-settings-state]')).to_contain_text('Chat ID')
            self.assertEqual(send.call_count, 1)
        page.close()
        page = self._open("/settings#metadata")
        page.locator('#tmdbApiKeyInput').locator('..').locator('.secret-input-clear').click()
        with patch("app.routes.tools_api.requests.get") as get:
            page.locator('#testTmdbBtn').click()
            expect(page.locator('#tmdbConnectionState')).to_contain_text('API Key')
            get.assert_not_called()

    def test_model_diagnostics_follow_cleared_key_before_saving(self):
        from playwright.sync_api import expect

        self._write(
            AGENT_LLM_API_URL="https://original.example.invalid/v1",
            AGENT_LLM_API_KEY="stored-test-key",
            AGENT_LLM_MODEL="fixture-model",
        )
        page = self._open("/settings#agent")
        key = page.locator('[data-key="AGENT_LLM_API_KEY"]')
        key.locator("..").get_by_role("button", name="清除已保存凭据").click()
        draft_url = "https://draft.example.invalid/v1"
        page.locator('[data-key="AGENT_LLM_API_URL"]').fill(draft_url)
        state = page.locator("#agentModelState")
        with patch("app.routes.tools_api.fetch_ai_models", return_value=["fixture-model"]) as models, patch(
            "app.routes.tools_api._test_ai_provider", return_value={"protocol": "chat_completions"}
        ) as probe:
            page.locator("#fetchAgentModelsBtn").click()
            expect(page.locator("#agentModelPickerModal")).to_be_visible()
            page.keyboard.press("Escape")
            page.locator("#testAgentModelBtn").click()
            expect(state).to_have_attribute("data-tone", "warning")
        for call in (models.await_args, probe.await_args):
            assert call is not None
            self.assertEqual((call.kwargs["base_url"], call.kwargs["api_key"]), (draft_url, ""))
        self.assertEqual(self.config_posts, [])
        self.assertEqual(config.get("AGENT_LLM_API_KEY"), "stored-test-key")

    def test_model_picker_tracks_provider_without_losing_manual_model_draft(self):
        from playwright.sync_api import expect

        self._write(AGENT_LLM_API_URL="https://first.example.invalid/v1", AGENT_LLM_MODEL="manual-model")
        page = self._open("/settings#agent")
        picker = page.locator("#agentModelPickerModal")
        options = picker.get_by_role("option")
        suggestions = page.locator("#agentLlmModelOptions option")
        with patch("app.routes.tools_api.fetch_ai_models", side_effect=[["first-only"], ["second-only"]]) as fetch:
            page.locator("#fetchAgentModelsBtn").click()
            expect(options).to_have_text(["first-only"])
            page.keyboard.press("Escape")
            model = page.locator("#agentLlmModel")
            model.fill("my-draft")
            page.locator("#openAgentModelPickerBtn").click()
            expect(options).to_have_text(["first-only"])
            page.keyboard.press("Escape")

            page.locator('[data-key="AGENT_LLM_API_URL"]').fill("https://second.example.invalid/v1")
            page.locator("#openAgentModelPickerBtn").click()
            expect(picker).to_be_visible()
            self.assertEqual(options.all_text_contents(), ["my-draft"])
            self.assertEqual(suggestions.count(), 0)
            page.keyboard.press("Escape")
            page.locator("#fetchAgentModelsBtn").click()
            expect(options).to_have_text(["second-only"])
            expect(suggestions).to_have_attribute("value", "second-only")
            options.click()
            expect(model).to_have_value("second-only")
            self.assertEqual(fetch.await_count, 2)
        self.assertEqual(self.config_posts, [])
        panel = page.locator('[data-settings-panel="agent"]')
        panel.locator("[data-save-settings]").click()
        expect(panel.locator("[data-settings-state]")).to_contain_text("当前分区已保存")
        self.assertEqual(len(self.config_posts), 1)
        page.reload()
        expect(model).to_have_value("second-only")
        expect(panel.locator('[data-key="AGENT_LLM_API_URL"]')).to_have_value("https://second.example.invalid/v1")

    def _open_cache_policy_with_pending_receipt(self):
        from playwright.sync_api import expect

        key = "DOWNLOAD_TORRENT_RETENTION_DAYS"
        self._write(**{key: "30"})
        page = self.context.new_page()
        page.goto(ORIGIN + "/downloads")
        opener = page.locator("#torrentCachePolicyBtn")
        days = page.locator("#torrentCacheRetentionDays")
        save = page.locator("#torrentCachePolicySave")
        opener.click()
        expect(days).to_have_value("30")
        days.fill("45")
        # 延迟已持久化的 POST 回执。页面重开后的 GET 仍单独经过真实加载流程。
        page.evaluate("""() => {
            const send = window.fetch;
            window.fetch = async (...args) => {
                const response = await send(...args);
                if (args[0] !== '/api/config' || args[1]?.method !== 'POST') return response;
                window.fetch = send;
                const body = await response.text();
                await new Promise(resolve => { window.releaseReceipt = resolve; });
                return new Response(body, {status: response.status});
            };
            const saveConfig = window.saveAppConfig;
            window.receiptHandled = new Promise(done => {
                window.saveAppConfig = (...args) => saveConfig(...args).finally(done);
            });
        }""")
        save.click()
        page.wait_for_function("typeof window.releaseReceipt === 'function'")
        self.assertEqual(config.get(key), "45")
        page.keyboard.press("Escape")
        return page

    def test_cache_policy_late_save_cannot_unlock_a_failed_reopen(self):
        from playwright.sync_api import expect

        page = self._open_cache_policy_with_pending_receipt()
        opener = page.locator("#torrentCachePolicyBtn")
        days = page.locator("#torrentCacheRetentionDays")
        save = page.locator("#torrentCachePolicySave")
        status = page.locator("#torrentCachePolicyState")
        page.route("**/api/config", lambda route: route.fulfill(status=503, json={"error": "策略暂时不可读"}), times=1)
        opener.click()
        expect(status).to_contain_text("策略暂时不可读")
        page.evaluate("async () => { window.releaseReceipt(); await window.receiptHandled; }")
        expect(save).to_be_disabled()
        expect(days).not_to_be_editable()
        expect(status).to_contain_text("策略暂时不可读")
        days.press("Enter")
        self.assertEqual(self.config_posts, [(200, {"DOWNLOAD_TORRENT_RETENTION_DAYS": "45"})])

        page.keyboard.press("Escape")
        opener.click()
        expect(days).to_have_value("45")
        expect(save).to_be_enabled()

    def test_cache_policy_reopened_form_saves_against_its_own_loaded_value(self):
        from playwright.sync_api import expect

        key = "DOWNLOAD_TORRENT_RETENTION_DAYS"
        page = self._open_cache_policy_with_pending_receipt()
        other = self.context.new_page()
        other.goto(ORIGIN + "/downloads")
        other.locator("#torrentCachePolicyBtn").click()
        other.locator("#torrentCacheRetentionDays").fill("60")
        other.locator("#torrentCachePolicySave").click()
        expect(other.locator("#torrentCachePolicyState")).to_have_text("已保存")
        other.close()
        page.locator("#torrentCachePolicyBtn").click()
        days = page.locator("#torrentCacheRetentionDays")
        expect(days).to_have_value("60")
        page.evaluate("async () => { window.releaseReceipt(); await window.receiptHandled; }")
        days.fill("45")
        with page.expect_response(lambda res: res.request.method == "POST" and res.url.endswith("/api/config")):
            days.press("Enter")
        self.assertEqual((self.config_posts[-1], config.get(key)), ((200, {key: "45"}), "45"))

    def test_downloader_url_save_rejects_an_invalid_draft_and_accepts_its_correction(self):
        from playwright.sync_api import expect

        saved_url = "http://192.0.2.10:8080"
        draft_url = "192.0.2.20:8080"
        self._write(QB_URL=saved_url, QB_CATEGORY="old")
        before = config.ENV_FILE.read_bytes()
        page = self._open("/settings#downloads")
        panel = page.locator('[data-settings-panel="downloads"]')
        url = panel.locator('[data-key="QB_URL"]')
        category = panel.locator('[data-key="QB_CATEGORY"]')
        save = panel.get_by_role("button", name="保存下载器设置")
        state = panel.locator("[data-settings-state]")
        url.fill(draft_url)
        category.fill("new")
        panel.get_by_role("button", name="测试客户端连接").click()
        diagnostic = panel.locator("#qbDiagnosticText")
        expect(diagnostic).to_contain_text("qBittorrent HTTP(S)")
        save.click()
        expect(save).to_be_enabled()
        self.assertEqual(
            (self.config_posts[-1][0], config.get("QB_URL"), config.get("QB_CATEGORY")),
            (400, saved_url, "old"),
            state.inner_text(),
        )
        self.assertEqual(config.ENV_FILE.read_bytes(), before)
        expect(state).to_have_text(diagnostic.inner_text())
        expect(url).to_have_value(draft_url)
        expect(category).to_have_value("new")

        corrected_url = "http://" + draft_url
        url.fill(corrected_url)
        save.click()
        expect(state).to_have_text("当前分区已保存")
        self.assertEqual(self.config_posts[-1], (200, {"QB_URL": corrected_url, "QB_CATEGORY": "new"}))
        self.assertEqual((config.get("QB_URL"), config.get("QB_CATEGORY")), (corrected_url, "new"))

        url.fill("")
        save.click()
        expect(save).to_be_enabled()
        self.assertEqual(self.config_posts[-1], (200, {"QB_URL": ""}))
        self.assertEqual(config.get("QB_URL"), "")

    def test_qb_auth_preview_matches_saved_draft_and_cleared_key(self):
        from playwright.sync_api import expect

        self._write(QB_API_KEY="stored-test-key")
        page = self._open("/settings#downloads")
        key = page.locator('[data-key="QB_API_KEY"]')
        preview = page.locator("#qbAuthModePreview")
        expect(preview).to_have_text("API Key")
        key.locator("..").get_by_role("button", name="清除已保存凭据").click()
        expect(preview).to_have_text("密码认证")
        key.fill("replacement-test-key")
        expect(preview).to_have_text("API Key")
        page.locator('[data-settings-panel="downloads"] [data-save-settings]').click()
        expect(key).to_have_attribute("data-secret-state", "saved")
        expect(preview).to_have_text("API Key")
        self.assertEqual(config.get("QB_API_KEY"), "replacement-test-key")

    def test_dashboard_media_test_reuses_saved_credential_only_at_saved_address(self):
        from playwright.sync_api import expect

        address = "http://jellyfin.example.invalid:8096"
        self._write(JELLYFIN_URL=address, JELLYFIN_API_KEY="stored-test-key", JELLYFIN_ENABLED="1")
        page = self._open("/")
        page.locator(".dashboard-config-button[data-open-media-config]").click()
        page.locator('#mediaConfigModal [data-tab-target="jellyfin"]').click()
        key = page.locator('[data-key="JELLYFIN_API_KEY"]')
        expect(key).to_have_attribute("data-secret-state", "saved")
        expect(key).to_have_value("")
        action = page.locator('[data-test-media="jellyfin"]')
        state = page.locator('[data-tab-panel="jellyfin"] [data-save-state]')
        url = page.locator('[data-key="JELLYFIN_URL"]')
        reply = SimpleNamespace(status_code=200, raise_for_status=lambda: None,
                                json=lambda: {"ServerName": "fixture-media", "Version": "12.0.0"})
        with patch("app.routes.api.requests.get", return_value=reply) as get:
            action.click()
            expect(state).to_contain_text("fixture-media")
            self.assertIn("stored-test-key", get.call_args.kwargs["headers"]["Authorization"])
            url.fill("http://other.example.invalid:8096")
            action.click()
            expect(state).to_contain_text("请重新输入")
            url.fill(address)
            key.locator("..").get_by_role("button", name="清除已保存凭据").click()
            action.click()
            expect(state).to_have_text("请输入有效的访问凭据")
            self.assertEqual(get.call_count, 1)
            key.fill("replacement-test-key")
            action.click()
            expect(state).to_contain_text("fixture-media")
            self.assertIn("replacement-test-key", get.call_args.kwargs["headers"]["Authorization"])
        self.assertEqual(self.config_posts, [])

    def test_organize_both_views_show_missing_defaults_explicit_empty_and_truthy_text(self):
        self._write(
            GY_ORGANIZE_EMBY_REFRESH="", GY_ORGANIZE_CLEAN_EMPTY="", GY_ORGANIZE_SCHEDULE_CRON="",
            GY_ORGANIZE_REGION_SPLIT=" y ",
        )
        rules = self._open("/organize-rules")
        self.assertFalse(self._checked(rules, "GY_ORGANIZE_EMBY_REFRESH"))
        self.assertFalse(self._checked(rules, "GY_ORGANIZE_CLEAN_EMPTY"))
        self.assertTrue(self._checked(rules, "GY_ORGANIZE_REGION_SPLIT"))
        self.assertTrue(rules.locator("#r_region").evaluate("input => input.defaultChecked"))
        self.assertFalse(self._checked(rules, "GY_ORGANIZE_YEAR_SPLIT"))
        self.assertTrue(self._checked(rules, "GY_ORGANIZE_LINK_STRM"))
        self.assertEqual(rules.locator("#r_conflict").input_value(), "2")
        self.assertTrue(rules.locator('#r_conflict option[value="2"]').evaluate("option => option.defaultSelected"))
        self.assertEqual(rules.locator('[data-key="GY_ORGANIZE_SCHEDULE_CRON"]').input_value(), "")

        execute = self._open("/organize")
        self.assertFalse(self._checked(execute, "GY_ORGANIZE_CLEAN_EMPTY"))
        self.assertEqual(self.config_posts, [], "仅加载页面不能写配置")
        self.assertIn("GY_ORGANIZE_EMBY_REFRESH=''", config.ENV_FILE.read_text(encoding="utf-8"))

        self._write(GY_ORGANIZE_YEAR_SPLIT="1")
        rules.reload()
        rules.wait_for_function(READY["/organize-rules"])
        self.assertTrue(self._checked(rules, "GY_ORGANIZE_YEAR_SPLIT"))
        self.assertTrue(rules.locator("#r_year").evaluate("input => input.defaultChecked"))
        self.assertEqual(self.config_posts, [], "回填历史值不能写配置")

        strategy = rules.locator("#r_conflict")
        for value in ("1", "3"):
            with self.subTest(strategy=value):
                rules.locator('[data-tab-target="policy"]').click()
                strategy.select_option(value)
                rules.locator("#saveOrganizeConfigBtn").click()
                rules.wait_for_function("document.getElementById('organizeSaveState')?.classList.contains('is-success')")
                status, changes = self.config_posts[-1]
                self.assertEqual(status, 200)
                self.assertEqual(changes["GY_ORGANIZE_CONFLICT_STRATEGY"], value)
                self.assertTrue(changes.keys().isdisjoint({"GY_ORGANIZE_REGION_SPLIT", "GY_ORGANIZE_YEAR_SPLIT"}))
                self.assertEqual(config.all_items()["GY_ORGANIZE_CONFLICT_STRATEGY"], value)
                rules.reload()
                rules.wait_for_function(READY["/organize-rules"])
                self.assertEqual(strategy.input_value(), value)
                self.assertEqual(strategy.locator("option[selected]").get_attribute("value"), value)
        self.assertEqual(config.all_items()["GY_ORGANIZE_REGION_SPLIT"], " y ")
        self.assertEqual(config.all_items()["GY_ORGANIZE_YEAR_SPLIT"], "1")

    def test_defaults_are_api_owned_and_recommended_extensions_do_not_use_saved_values(self):
        from app.modules.organize_rules import DEFAULT_ORGANIZE_VIDEO_EXTS

        pages = (
            ("/settings", "#settingsForm", ("AGENT_LLM_CONTEXT_WINDOW_TOKENS", "TAVILY_MAX_RESULTS", "AGENT_LLM_TIMEOUT_SECONDS", "AGENT_EPISODE_RESEARCH_DAILY_LIMIT")),
            ("/guangya/strm", "#strmForm", ("STRM_METADATA_EXTS", "STRM_VIDEO_EXTS", "STRM_SKIP_THRESHOLD_MB")),
            ("/organize-rules", "#organizeWorkspace", (
                "GY_ORGANIZE_VIDEO_EXTS", "GY_ORGANIZE_METADATA_EXTS", "GY_ORGANIZE_SMALL_FILE_MB",
                "GY_ORGANIZE_NSFW_CATEGORY_NAME", "GY_ORGANIZE_NSFW_TIMEOUT_SECONDS",
                "GY_ORGANIZE_CONFLICT_STRATEGY", "GY_ORGANIZE_AUTOMATIC_MATCH_PRESET",
            )),
        )
        custom = {
            "GY_ORGANIZE_VIDEO_EXTS": "mp4", "GY_ORGANIZE_SMALL_FILE_MB": "0",
            "GY_ORGANIZE_AUTOMATIC_MATCH_PRESET": "aggressive", "STRM_METADATA_EXTS": "nfo,webp",
            "AGENT_LLM_TIMEOUT_SECONDS": "60", "OFFLINE_ALLOWED_EXTS": "mp4,mkv,exe",
        }
        for width, updates in ((1280, {}), (390, custom)):
            with self.subTest(width=width):
                self._write(**updates)
                before = config.ENV_FILE.read_bytes()
                expected = self.client.get("/api/config").json()
                for path, form, keys in pages:
                    page = self._open(path)
                    page.set_viewport_size({"width": width, "height": 900})
                    for key in keys:
                        self.assertEqual(page.locator(f'[data-key="{key}"]').input_value(), expected[key], key)
                    if path == "/organize-rules" and not updates:
                        self.assertFalse(self._checked(page, "GY_ORGANIZE_REGION_SPLIT"))
                        self.assertFalse(self._checked(page, "GY_ORGANIZE_YEAR_SPLIT"))
                    dirty = page.locator(form).evaluate("node => collectConfigFields(node)")
                    self.assertFalse(set(keys) & set(dirty), dirty)
                    if path == "/organize-rules" and updates:
                        page.locator('[data-extension-editor="video"] .organize-ext-reset').click()
                        self.assertEqual(page.locator('#r_video_exts').input_value(), ','.join(DEFAULT_ORGANIZE_VIDEO_EXTS))
                    page.close()
                # SSR 与 JS 使用同一组扩展名，首帧不先显示空标签再跳成全量。
                response = self.client.get("/guangya/offline")
                for ext in expected["OFFLINE_ALLOWED_EXTS"].split(","):
                    self.assertIn(f'aria-label="删除 {ext}"', response.text)
                self.assertEqual(config.ENV_FILE.read_bytes(), before)
        self.assertEqual(self.config_posts, [], "回填及恢复推荐仅修改草稿")

    def test_organize_rules_rejects_clearing_cron_and_keeps_draft(self):
        self._write(GY_ORGANIZE_SCHEDULE_ENABLED="1")  # Cron 输入只在启用定时后可编辑
        rules = self._open("/organize-rules")
        rules.locator('[data-tab-target="delivery"]').click()
        cron = rules.locator('[data-key="GY_ORGANIZE_SCHEDULE_CRON"]')
        self.assertEqual(cron.input_value(), "0 4 * * *")
        before = config.ENV_FILE.read_bytes()
        cron.fill("")
        rules.locator("#saveOrganizeConfigBtn").click()
        rules.wait_for_function("document.getElementById('organizeSaveState')?.classList.contains('is-error')")
        self.assertEqual([status for status, _ in self.config_posts], [400])
        submitted = self.config_posts[0][1]
        self.assertEqual(submitted["GY_ORGANIZE_SCHEDULE_CRON"], "")
        # 布尔开关已由 GET 回填且未改动，稀疏保存不能把它们带上。
        self.assertFalse([key for key in submitted if key in ORGANIZE_DEFAULT_ON], submitted)
        self.assertIn("GY_ORGANIZE_SCHEDULE_CRON", rules.locator("#organizeSaveState").inner_text())
        self.assertEqual(cron.input_value(), "", "失败后保留草稿")
        self.assertEqual(config.ENV_FILE.read_bytes(), before)
        cron.fill("30 5 * * *")
        rules.locator("#saveOrganizeConfigBtn").click()
        rules.wait_for_function("document.getElementById('organizeSaveState')?.classList.contains('is-success')")
        self.assertEqual(self.config_posts[-1][0], 200)
        self.assertEqual(self.config_posts[-1][1]["GY_ORGANIZE_SCHEDULE_CRON"], "30 5 * * *")
        self.assertEqual(config.get("GY_ORGANIZE_SCHEDULE_CRON"), "30 5 * * *")

    def test_guangya_forms_lock_until_config_retry_and_save_only_the_draft(self):
        from playwright.sync_api import expect

        cases = (
            ("/guangya/strm", "strm", "STRM_SKIP_THRESHOLD_MB"),
            ("/guangya/offline", "offline", "OFFLINE_MIN_FILE_MB"),
        )
        for width, status, response in ((1440, 503, {"error": "配置暂不可用"}),
                                        (390, 200, {"__managed_fields": []})):
            for path, prefix, key in cases:
                with self.subTest(path=path, width=width):
                    self._write(**{key: "250", "OFFLINE_EXCLUDE_KEYWORDS": "CAM,sample",
                                   "GY_STRM_BASE_URL": "http://saved.example.invalid:1258"})
                    before = len(self.config_posts)
                    page = self.context.new_page()
                    # 只拦截首次读取、重试读取和首次保存。最终保存直接走真实接口，
                    # request 事件到达时路由回调可能尚未运行，不能立即取出该请求。
                    loads, saves = [], []

                    def hold_config(route, request, reads=loads, writes=saves):
                        (reads if request.method == "GET" else writes).append(route)

                    page.route("**/api/config", hold_config, times=3)
                    page.set_viewport_size({"width": width, "height": 900})
                    page.on("pageerror", lambda error: self.errors.append(str(error)))
                    page.set_default_timeout(5000)
                    with page.expect_request("**/api/config"):
                        page.goto(ORIGIN + path, wait_until="domcontentloaded")
                    field = page.locator(f'[data-key="{key}"]')
                    save = page.locator(f"#save{prefix.title()}Btn")
                    state = page.locator(f"#{prefix}SaveState")
                    retry = page.get_by_role("button", name="重试读取配置")
                    expect(field).to_be_disabled()
                    expect(save).to_be_disabled()
                    loads.pop().fulfill(status=status, json=response)
                    expect(state).to_have_class("is-error")
                    expect(field).to_be_disabled()
                    expect(save).to_be_disabled()
                    save.evaluate("button => button.dispatchEvent(new MouseEvent('click'))")
                    self.assertEqual(saves, [])

                    with page.expect_request("**/api/config"):
                        retry.click()
                    expect(field).to_be_disabled()
                    loads.pop().fallback()
                    expect(field).to_be_editable()
                    expect(field).to_have_value("250")
                    expect(save).to_be_enabled()
                    expect(state).not_to_have_class("is-error")

                    field.fill("-1")
                    save.click()
                    expect(state).to_have_class("is-error")
                    expect(field).to_have_value("-1")
                    self.assertEqual(saves, [])

                    field.fill("1")
                    with page.expect_request("**/api/config"):
                        save.click()
                    expect(save).to_be_disabled()
                    field.fill("0")
                    saves.pop().fulfill(status=503, json={"error": "配置暂时无法保存"})
                    expect(state).to_have_text("配置暂时无法保存")
                    expect(field).to_be_editable()
                    expect(field).to_have_value("0")
                    with page.expect_request("**/api/config"):
                        save.click()
                    expect(state).to_have_class("is-success")
                    self.assertEqual(self.config_posts[before:], [(200, {key: "0"})])
                    page.close()

    def test_strm_live_scan_pages_through_the_real_schedule_api(self):
        from playwright.sync_api import expect

        from app.modules.scheduler import STRMScheduler

        self._write(
            GY_STRM_SOURCE_DIRS='[{"id":"fixture-source","name":"测试来源"}]',
            GY_STRM_BASE_URL="http://media.invalid", STRM_ROOT=str(config.PATHS.strm_dir),
        )
        scheduler = STRMScheduler()
        events: Queue[tuple[str, int, int, str] | None] = Queue()
        started = Event()

        def fake_sync(*, on_progress, **kwargs):
            on_progress("scan", 0, 1, "扫描云端目录")
            started.set()
            while (event := events.get(timeout=20)) is not None:
                on_progress(*event)
            return {"scan_pages": 1234}

        with (
            patch("app.routes.strm_api.get_scheduler", return_value=scheduler),
            patch("app.modules.scheduler.sync_strm", side_effect=fake_sync),
            patch.object(scheduler, "_refresh_media_servers", return_value={}),
        ):
            self.assertTrue(scheduler.trigger("manual", sync_mode="full")["ok"])
            try:
                self.assertTrue(started.wait(5))
                page = self._open("/guangya/strm#schedule", width=320)
                expect(page.locator("#strmTabButton_schedule")).to_have_attribute("aria-selected", "true")
                expect(page.locator("#strmTab_schedule")).to_be_visible()
                expect(page.locator("#strmTab_config")).to_be_hidden()
                phase = page.locator("#strmProgressStage")
                count = page.locator("#strmProgressCount")
                latest = page.locator("#strmHistoryList .strm-run-state").first
                expect(latest).to_have_text("同步中")
                header = page.locator(".strm-runtime-status-box .status-box-head")
                bar = page.locator("#strmProgressBar")
                expect(count).to_have_text("正在读取")
                initial = header.bounding_box()
                assert initial is not None

                events.put(("scan_pages", 1234, 0, "读取全账号清单"))
                expect(phase).to_have_text("读取全账号清单")
                expect(count).to_have_text(f"已读 {page.evaluate('(1234).toLocaleString()')} 页")
                expect(bar).to_have_css("transform", "matrix(0, 0, 0, 1, 0, 0)")
                reading = header.bounding_box()
                assert reading is not None
                self.assertAlmostEqual(reading["height"], initial["height"], delta=2)

                events.put(("scan", 7, 10, "复核云端来源目录"))
                expect(phase).to_have_text("复核云端来源目录")
                expect(count).to_have_text("7 / 10 · 70%")
                known = header.bounding_box()
                assert known is not None
                self.assertAlmostEqual(known["height"], initial["height"], delta=2)
                for width in (390, 1280, 320):
                    page.set_viewport_size({"width": width, "height": 844})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                self.assertEqual(header.bounding_box(), known)
            finally:
                events.put(None)
                self.assertTrue(scheduler._run_released_event.wait(8))

            expect(phase).to_have_text("同步完成")
            expect(latest).to_have_text("已完成")
            expect(count).to_have_text("1 / 1 · 100%")
            expect(page.locator("#runStrmFullBtn")).to_be_enabled()
        self.assertEqual(self.config_posts, [])

    def test_strm_diagnostics_load_while_config_is_pending_and_survive_failure(self):
        from playwright.sync_api import expect

        config_requests = []
        diagnostics = []
        ledger = []
        run_detail = []
        self.context.route("**/api/config", lambda route: config_requests.append(route))
        self.context.route("**/api/strm/index-diagnostics", lambda route: diagnostics.append(route))
        self.context.route("**/api/strm/failures*", lambda route: ledger.append(route))
        self.context.route("**/api/strm/run-detail", lambda route: run_detail.append(route))
        page = self.context.new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.set_default_timeout(5000)
        with page.expect_request("**/api/strm/index-diagnostics"), page.expect_request("**/api/strm/failures*"):
            page.goto(ORIGIN + "/guangya/strm#diagnostics", wait_until="domcontentloaded")
        total = page.locator('[data-strm-diagnostic="video.total"]')
        expect(total).to_have_text("—")
        diagnostics.pop().fulfill(json={"video": {"total": 7, "existing": 7, "missing": 0}})
        ledger.pop().fulfill(json={"items": [], "summary": {}, "pagination": {"page": 1}})
        expect(total).to_have_text("7")
        expect(page.locator("#strmFailureList")).to_have_attribute("aria-busy", "false")
        expect(page.locator("#strmTab_diagnostics")).not_to_contain_text("同步运行")
        self.assertFalse(run_detail)
        with page.expect_request("**/api/strm/run-detail"), page.expect_request("**/api/strm/runs?*"):
            page.evaluate("location.hash='strmRunDetailCard'")
        expect(page.locator("#strmTabButton_schedule")).to_have_attribute("aria-selected", "true")
        expect(page.locator("#strmHistoryList")).to_contain_text("暂无运行记录")
        run_detail.pop().fulfill(status=503, json={"error": "敏感详情不应出现在页面"})
        config_requests.pop().fulfill(status=503, json={"error": "配置暂不可用"})
        expect(page.locator("#strmSaveState")).to_have_class("is-error")
        expect(total).to_have_text("7")
        expect(page.locator("#refreshStrmIndexDiagnosticBtn")).to_be_enabled()
        expect(page.locator("#strmRunDetailReasons")).to_contain_text("运行详情暂不可用")
        expect(page.locator("#strmRunDetailReasons")).not_to_contain_text("敏感详情")
        expect(page.locator("#refreshStrmRunDetailBtn")).to_be_enabled()
        page.keyboard.press("Escape")
        expect(page.locator("#strmRunDetailCard")).to_be_hidden()
        page.locator("#strmTabButton_diagnostics").click()
        expect(total).to_be_visible()
        self.assertEqual(self.config_posts, [])

    def _seed_strm_dashboard_run(self, *, failure_count=0):
        board = DashboardData(
            server_name="离线媒体库", server_type="jellyfin", online=True,
            updated_at="2026-12-26T03:00:00+08:00",
        )
        self.enterContext(patch("app.routes.pages.get_cached_dashboards_or_stubs", return_value=([board], True)))
        cleanup = "整轮扫描未完整或存在异常，已跳过删除型清理、来源退役与空目录清理"
        scan_error = "光鸭目录分页总数发生变化，读取不完整"
        raw_reference = "9000000000000000777"
        result = {
            "stats": {"failed": 1, "clean_skipped": True, "error_samples": [
                cleanup, f"整理/扫描目录 {raw_reference}：{scan_error}",
            ]},
            "sources": [{"id": raw_reference, "name": "整理", "local_dir": "/private/fixture-strm", "stats": {
                "failed": 1, "scan_incomplete": True, "scan_limit_reason": "directory_error",
                "error_samples": [f"扫描目录 {raw_reference}：{scan_error}"],
            }}],
            "source_runtime": [{"id": raw_reference, "name": "整理", "status": "partial"}],
            "base_url": "https://secret.example.invalid/fixture?token=DO_NOT_RENDER",
            "mode": "full",
        }
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO task_runs(id,task_name,trigger_type,status,started_at,finished_at,result) "
                "VALUES(2714,'strm_sync','organize','partial','2026-12-26 03:00:00','2026-12-26 03:01:04',?)",
                (json.dumps(result, ensure_ascii=False),),
            )
        for index in range(failure_count):
            db.record_strm_failure(
                source_id=raw_reference, source_name="整理", file_id=f"file-{index}", parent_id="parent",
                filename=f"样例{index}.mkv", action="generate", rel_dir="", target_rel_path=f"样例{index}.strm",
                error="生成失败",
            )

    def test_strm_dashboard_run_only_links_to_exact_details_on_desktop_and_mobile(self):
        from playwright.sync_api import expect

        self._seed_strm_dashboard_run()
        held = []
        detail_path = "/guangya/strm?run_id=2714#strmRunDetailCard"
        self.context.route("**/api/strm/run-detail?run_id=2714", lambda route: held.append(route))
        for width, selector in (
            (1440, "[data-dashboard-issues-link]"),
            (390, ".dashboard-automation-status .dashboard-fact-item[href*='/guangya/strm']"),
            (320, ".dashboard-automation-status .dashboard-fact-item[href*='/guangya/strm']"),
        ):
            with self.subTest(width=width):
                requests = []
                page = self.context.new_page()
                page.set_default_timeout(5000)
                page.set_viewport_size({"width": width, "height": 720 if width == 320 else 844})
                page.on("pageerror", lambda error: self.errors.append(str(error)))
                page.on("request", lambda request: requests.append((request.method, urlsplit(request.url).path))
                        if urlsplit(request.url).path.startswith("/api/strm/") else None)
                page.goto(ORIGIN + "/")
                link = page.locator(selector)
                expect(link).to_contain_text("部分完成")
                expect(link).to_have_attribute("href", detail_path)
                self.assertNotIn("1 STRM", " ".join(link.inner_text().split()))
                if width == 320:
                    new_run_id = db.add_task_run("strm_sync", "manual")
                    db.finish_task_run(new_run_id, "success", result="{}")
                with page.expect_request("**/api/strm/run-detail?run_id=2714"):
                    link.click()
                page.wait_for_url(ORIGIN + detail_path)
                detail = page.locator("#strmRunDetailCard")
                expect(detail).to_be_focused()
                expect(page.locator("#strmTabButton_schedule")).to_have_attribute("aria-selected", "true")
                expect(detail).to_contain_text("正在读取运行详情")
                expect(page.locator("#strmHistoryList")).to_have_attribute("aria-busy", "false")
                expect(page.locator("#strmTab_diagnostics")).to_be_hidden()
                before = detail.bounding_box()
                refresh_before = page.locator("#refreshStrmRunDetailBtn").bounding_box()
                held.pop().fallback()
                expect(detail).to_contain_text("#2714")
                expect(detail).to_contain_text("2026-12-26 03:01:04")
                expect(detail).to_contain_text("整理")
                expect(detail).to_contain_text("光鸭目录分页总数发生变化，读取不完整")
                expect(detail).to_contain_text("已跳过删除型清理、来源退役与空目录清理")
                expect(detail).not_to_contain_text("待重试")
                expect(detail.locator('[data-strm-stat="failed"]')).to_have_text("1")
                expect(detail.locator('[data-strm-stat="created"]')).to_have_text("—")
                expect(page.locator("#strmRunDetailNext")).to_have_text("请稍后再执行完整校准，无需改动云盘文件。")
                expect(page.locator("#strmRunDetailReasons")).to_be_in_viewport(ratio=1)
                expect(page.locator("#strmRunDetailNext")).to_be_in_viewport(ratio=1)
                self.assertNotRegex(detail.inner_html(), r"9000000000000000777|/private/fixture-strm|DO_NOT_RENDER")
                self.assertEqual(page.locator("#refreshStrmRunDetailBtn").bounding_box(), refresh_before)
                assert before is not None
                after = detail.bounding_box()
                assert after is not None
                self.assertAlmostEqual(after["y"], before["y"], delta=2)
                self.assertAlmostEqual(after["height"], before["height"], delta=2)
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                expect(page.locator("#runStrmFullBtn")).to_be_enabled()
                self.assertCountEqual(requests, [
                    ("GET", "/api/strm/run-detail"), ("GET", "/api/strm/runs"),
                    ("GET", "/api/strm/schedule"), ("POST", "/api/strm/schedule/validate"),
                ])
                detail.get_by_role("link", name="前往完整校准").click()
                expect(detail).to_be_hidden()
                page.wait_for_url(ORIGIN + "/guangya/strm#strmSyncActions")
                expect(page.locator("#strmTabButton_schedule")).to_have_attribute("aria-selected", "true")
                expect(page.locator("#runStrmFullBtn")).to_be_in_viewport(ratio=1)
                page.go_back()
                expect(detail).to_be_focused()
                expect(detail).to_contain_text("#2714")
                self.assertEqual(requests.count(("GET", "/api/strm/run-detail")), 1)
                self.assertFalse([path for method, path in requests if method != "GET" and path != "/api/strm/schedule/validate"])
                page.close()

    def test_strm_empty_detail_keeps_keyboard_focus_on_controls_without_a_dialog_outline(self):
        from playwright.sync_api import expect

        page = self._open("/guangya/strm#strmRunDetailCard")
        dialog = page.locator("#strmRunDetailCard")
        expect(dialog).to_contain_text("暂无记录")
        expect(dialog).to_be_focused()
        self.assertEqual(dialog.evaluate("node => getComputedStyle(node).outlineStyle"), "none")
        expect(dialog.locator(".strm-detail-stats")).to_be_hidden()
        expect(dialog.locator(".strm-detail-times")).to_be_hidden()
        expect(page.locator("#clearStrmRunBtn")).to_be_hidden()
        page.keyboard.press("Tab")
        refresh = page.locator("#refreshStrmRunDetailBtn")
        expect(refresh).to_be_focused()
        self.assertNotEqual(refresh.evaluate("node => getComputedStyle(node).outlineStyle"), "none")
        run_id = db.add_task_run("strm_sync", "manual")
        db.finish_task_run(run_id, "partial", result=json.dumps({
            "stats": {"scan_incomplete": True, "error_samples": ["整理/扫描目录 9876543210：光鸭来源目录快照缺少有效total"]},
        }))
        page.keyboard.press("Enter")
        expect(dialog).to_contain_text("光鸭未返回有效的目录总数")
        expect(dialog).not_to_contain_text("分页总数发生变化")
        expect(dialog).not_to_contain_text("9876543210")
        expect(dialog).to_contain_text("无需改动云盘文件")
        expect(dialog.locator(".strm-detail-stats")).to_be_visible()
        expect(refresh).to_be_focused()
        self.assertEqual(dialog.evaluate("node => getComputedStyle(node).outlineStyle"), "none")
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(page.locator("#strmTabButton_schedule")).to_be_focused()

    def test_strm_history_rejects_late_details_and_preserves_focus_on_refresh_failure(self):
        from playwright.sync_api import expect

        self._seed_strm_dashboard_run()
        newer = db.add_task_run("strm_sync", "cron")
        db.finish_task_run(newer, "success", result=json.dumps({"mode": "full", "elapsed_seconds": 1145.2}))
        held = []
        self.context.route("**/api/strm/run-detail?run_id=2714", lambda route: held.append(route))
        page = self._open("/guangya/strm#schedule")
        # 让已关闭详情的响应迟到，即使底层没有及时中止，也不能覆盖另一次运行。
        page.evaluate("""() => {
            const real = window.fetch;
            window.fetch = async (url, options) => {
                if (window.holdRefresh && url.includes('run-detail?run_id=')) {
                    window.holdRefresh = false;
                    return new Promise((_, reject) => options.signal.addEventListener('abort', () => {
                        window.refreshAborted = true;
                        reject(options.signal.reason);
                    }));
                }
                if (!url.endsWith('run-detail?run_id=2714')) return real(url, options);
                const response = await real(url, {...options, signal:undefined});
                const json = response.json.bind(response);
                response.json = async () => {
                    const data = await json();
                    requestAnimationFrame(() => window.firstRunDelivered=true);
                    return data;
                };
                return response;
            };
        }""")
        first = page.locator('[data-run-id="2714"]')
        second = page.locator(f'[data-run-id="{newer}"]')
        detail = page.locator("#strmRunDetailCard")
        with page.expect_request("**/api/strm/run-detail?run_id=2714"):
            first.click()
        expect(detail).to_contain_text("正在读取运行详情")
        page.keyboard.press("Escape")
        page.wait_for_url(ORIGIN + "/guangya/strm#schedule")
        expect(first).to_be_focused()
        second.press("Enter")
        expect(detail).to_contain_text("19 分 5 秒")
        held.pop().fallback()
        page.wait_for_function("window.firstRunDelivered === true")
        expect(detail).to_contain_text(f"#{newer}")
        expect(detail).not_to_contain_text("分页总数")
        # 刷新中返回并再次前进，不能复用禁用按钮或把上个请求当成此次刷新。
        refresh = page.locator("#refreshStrmRunDetailBtn")
        page.evaluate("window.holdRefresh = true")
        refresh.click()
        expect(refresh).to_be_disabled()
        page.go_back()
        expect(detail).to_be_hidden()
        self.assertTrue(page.evaluate("window.refreshAborted"))
        page.go_forward()
        expect(detail).to_contain_text(f"#{newer}")
        expect(refresh).to_be_enabled()
        expect(page.locator("#clearStrmRunBtn")).to_be_enabled()
        page.keyboard.press("Escape")
        page.wait_for_url(ORIGIN + "/guangya/strm#schedule")
        expect(second).to_be_focused()
        bounds = second.bounding_box()
        page.route("**/api/strm/runs?*", lambda route: route.fulfill(status=503, body="private"), times=1)
        page.locator("#refreshStrmHistoryBtn").click()
        expect(page.locator("#strmHistoryList")).to_have_attribute("aria-busy", "false")
        self.assertEqual(second.bounding_box(), bounds)
        expect(first).to_contain_text("部分完成")
        page.goto(ORIGIN + "/guangya/strm?run_id=9999#strmRunDetailCard")
        expect(detail).to_contain_text("未找到这次")
        expect(detail).not_to_contain_text(f"#{newer}")
        expect(page.locator("#clearStrmRunBtn")).to_be_hidden()
        self.assertEqual(self.config_posts, [])

    def test_strm_clear_history_confirms_only_the_chosen_finished_runs(self):
        from playwright.sync_api import expect

        self._seed_strm_dashboard_run(failure_count=1)
        for _ in range(5):
            db.finish_task_run(db.add_task_run("strm_sync", "cron"), "success")
        active_id = db.add_task_run("strm_sync", "manual")
        page = self._open("/guangya/strm#schedule", width=320)
        posted: list[dict] = []
        page.on("request", lambda req: posted.append(json.loads(req.post_data or "{}"))
                if req.url.endswith("/api/strm/runs/clear") else None)
        detail = page.locator("#strmRunDetailCard")
        rows = page.locator("#strmHistoryList button")
        page_no = page.locator("#strmHistoryPage")
        more = page.locator("#strmHistoryMore summary")
        single = page.locator("#clearStrmRunBtn")
        bulk = page.locator("#clearStrmHistoryBtn")
        confirm = page.locator("#appConfirmSubmit")
        message = page.locator("#appConfirmMessage")
        expect(rows).to_have_count(6)
        expect(page_no).to_have_text("1 / 2")
        rows.first.click()
        expect(detail).to_contain_text("任务尚未结束")
        expect(single).to_be_hidden()
        page.keyboard.press("Escape")
        page.wait_for_url(ORIGIN + "/guangya/strm#schedule")
        page.locator("#strmHistoryNext").click()
        expect(rows).to_have_count(1)
        rows.first.click()
        single.click()
        expect(message).to_contain_text("#2714")
        page.locator("#appConfirmCancel").click()
        expect(single).to_be_focused()
        self.assertFalse(posted)
        # 浏览器返回后，上一个详情页打开的确认不能再提交。
        single.click()
        page.go_back()
        expect(detail).to_be_hidden()
        confirm.click()
        expect(message).to_be_hidden()
        self.assertFalse(posted)
        rows.first.click()
        single.click()
        confirm.click()
        expect(detail).to_be_hidden()
        expect(page_no).to_have_text("1 / 1")
        expect(rows).to_have_count(6)
        expect(rows.first).to_be_focused()
        self.assertEqual(posted, [{"run_id": 2714, "confirm": True}])
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        more.click()
        expect(bulk).to_be_visible()
        page.keyboard.press("Escape")
        expect(bulk).to_be_hidden()
        expect(more).to_be_focused()
        more.click()
        bulk.click()
        expect(message).to_contain_text("已结束的 5 条")
        expect(message).to_contain_text("失败台账")
        # 确认中有任务结束，不允许把新结束的记录一起清除。
        db.finish_task_run(active_id, "success")
        with page.expect_response("**/api/strm/runs/clear") as stale:
            confirm.click()
        self.assertEqual(stale.value.status, 409)
        expect(page.locator("#strmHistoryScope")).to_have_text("全部页面 · 已结束 6 条")
        expect(rows).to_have_count(6)
        page.set_viewport_size({"width": 1072, "height": 869})
        other = db.add_task_run("strm_sync", "manual")
        page.locator("#refreshStrmHistoryBtn").click()
        expect(page_no).to_have_text("1 / 2")
        more.click()
        bulk.click()
        expect(message).to_contain_text("所有页面中已结束的 6 条")
        confirm.click()
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text(f"#{other}")
        expect(bulk).to_be_disabled()
        self.assertTrue(posted[-1]["all"])
        self.assertNotEqual(posted[1]["snapshot"], posted[-1]["snapshot"])
        self.assertEqual(len(posted), 3)
        page.goto(ORIGIN + "/guangya/strm?run_id=2714#strmRunDetailCard")
        expect(detail).to_contain_text("已从运行历史移除")
        expect(detail).to_contain_text("光鸭目录分页总数")
        expect(single).to_be_hidden()
        self.assertEqual(self.config_posts, [])

    def test_strm_dashboard_file_failures_land_on_ledger_without_run_data(self):
        from playwright.sync_api import expect

        self._seed_strm_dashboard_run(failure_count=2)
        page = self._open("/")
        requests = []
        page.on("request", lambda request: requests.append((request.method, urlsplit(request.url).path))
                if urlsplit(request.url).path.startswith("/api/strm/") else None)
        path = "/guangya/strm#strmFailureLedgerCard"
        links = page.locator("[data-dashboard-issues-link]")
        lower = page.locator(".dashboard-automation-status .dashboard-fact-item[href*='/guangya/strm']")
        for link in (links, lower):
            expect(link).to_have_attribute("href", path)
        expect(links.locator("b")).to_have_text("2")
        expect(lower).to_contain_text("STRM 待重试 2 项")
        expect(lower).to_contain_text("部分完成")
        page.set_viewport_size({"width": 390, "height": 844})
        lower.click()
        page.wait_for_url(ORIGIN + path)
        ledger = page.locator("#strmFailureLedgerCard")
        expect(ledger).to_be_focused()
        expect(ledger.get_by_text("样例0.mkv")).to_be_in_viewport()
        expect(ledger.get_by_text("样例1.mkv")).to_be_visible()
        expect(page.locator("#strmTabButton_diagnostics")).to_have_attribute("aria-selected", "true")
        expect(page.locator("#strmTab_diagnostics")).not_to_contain_text("同步运行")
        expect(ledger).not_to_contain_text("#2714")
        expect(page.locator("#strmFailureSummary")).to_contain_text("待处理 2")
        for width in (1072, 390, 320):
            with self.subTest(width=width):
                page.set_viewport_size({"width": width, "height": 844})
                self.assertTrue(ledger.evaluate("""node => {
                    const toolbar = node.querySelector('.strm-failure-inline-bar');
                    const controls = [...toolbar.querySelectorAll('label,select,button')].map(el=>el.getBoundingClientRect());
                    const bounds = toolbar.getBoundingClientRect();
                    return controls.every((a,i)=>a.left>=bounds.left-1 && a.right<=bounds.right+1 &&
                        controls.slice(i+1).every(b=>a.right<=b.left||b.right<=a.left||a.bottom<=b.top||b.bottom<=a.top));
                }"""))
                self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        self.assertCountEqual(requests, [
            ("GET", "/api/strm/failures"), ("GET", "/api/strm/index-diagnostics"),
        ])

    def test_strm_threshold_defaults_to_10_and_saved_zero_survives_reload(self):
        page = self._open("/guangya/strm")
        threshold = page.locator('[data-key="STRM_SKIP_THRESHOLD_MB"]')
        self.assertEqual(threshold.input_value(), "10")
        self.assertEqual(threshold.get_attribute("value"), "10")

        threshold.fill("0")
        page.locator("#saveStrmBtn").click()
        page.wait_for_function("document.getElementById('strmSaveState')?.classList.contains('is-success')")
        self.assertEqual(
            [(status, payload.get("STRM_SKIP_THRESHOLD_MB")) for status, payload in self.config_posts],
            [(200, "0")],
        )
        self.assertEqual(config.all_items()["STRM_SKIP_THRESHOLD_MB"], "0")
        page.reload()
        page.wait_for_function(READY["/guangya/strm"])
        self.assertEqual(threshold.input_value(), "0")
        self.assertEqual(threshold.get_attribute("value"), "0")

    def test_strm_page_keeps_explicit_empty_and_rejects_clearing_cron(self):
        self._write(STRM_SCHEDULE_CRON="")
        page = self._open("/guangya/strm")
        cron = page.locator('[data-key="STRM_SCHEDULE_CRON"]')
        self.assertEqual(cron.input_value(), "", "历史空 Cron 保持可见，不自动补值")
        self.assertEqual(self.config_posts, [])

        self._write(STRM_SCHEDULE_CRON="0 4 * * *", STRM_SCHEDULE_ENABLED="1")
        page = self._open("/guangya/strm")
        page.locator("#strmTabButton_schedule").click()
        self.assertEqual(page.url, ORIGIN + "/guangya/strm#schedule")
        before = config.ENV_FILE.read_bytes()
        page.locator('[data-key="STRM_SCHEDULE_CRON"]').fill("   ")
        page.locator("#saveStrmBtn").click()
        page.wait_for_function("document.getElementById('strmSaveState')?.classList.contains('is-error')")
        self.assertEqual([status for status, _ in self.config_posts], [400])
        self.assertEqual(page.locator('[data-key="STRM_SCHEDULE_CRON"]').input_value(), "   ")
        self.assertEqual(config.ENV_FILE.read_bytes(), before)

    def test_strm_cron_preview_keeps_the_latest_generation_for_the_same_expression(self):
        from playwright.sync_api import expect

        self._write(STRM_SCHEDULE_CRON="0 4 * * *")
        expression = "15 5 * * *"
        latest = "2035-02-03 05:15:00"
        held = []

        def hold_expression(route):
            if route.request.post_data_json["cron"] != expression:
                route.fallback()
            elif held:
                route.fulfill(json={"valid": True, "next_run": latest})
            else:
                held.append(route)

        self.context.add_init_script(DELIVER_STALE_CRON_VALIDATIONS)
        self.context.route("**/api/strm/schedule/validate", hold_expression)
        page = self._open("/guangya/strm#schedule")
        cron = page.locator("#strmCron")
        preview = page.locator("#cronPreview")
        expect(preview).to_contain_text("下次运行")

        def validates_expression(request):
            return request.url.endswith("/schedule/validate") and request.post_data_json["cron"] == expression

        with page.expect_request(validates_expression):
            cron.fill(expression)
        cron.fill("invalid cron")
        expect(preview).to_contain_text("格式无效")
        with page.expect_request(validates_expression):
            cron.fill(expression)
        expect(preview).to_contain_text(latest)
        held.pop().fulfill(status=500, json={"error": "迟到的校验失败"})
        page.wait_for_function(
            "value => window.cronValidationResponses.filter(result => result === value).length === 2", arg=expression,
        )
        expect(preview).to_contain_text(latest)
        self.assertEqual(cron.input_value(), expression)

    def test_offline_and_settings_use_the_shared_truth_values(self):
        self._write(
            OFFLINE_MAGNET_ENABLED="", AGENT_STREAM_DISPLAY_ENABLED=" YES ",
            WEB_READ_ENABLED="", WEB_SEARCH_ENABLED="y",
            GY_ORGANIZE_NOTIFY_ENABLED="On", STRM_NOTIFY_ENABLED="",
        )
        offline = self._open("/guangya/offline")
        self.assertFalse(self._checked(offline, "OFFLINE_MAGNET_ENABLED"), "显式空值不能被页面重新勾选")
        self.assertTrue(self._checked(offline, "OFFLINE_ED2K_ENABLED"), "缺失键由 GET 回填默认开启")
        settings = self._open("/settings")
        self.assertTrue(self._checked(settings, "AGENT_STREAM_DISPLAY_ENABLED"))
        self.assertFalse(self._checked(settings, "WEB_READ_ENABLED"))
        self.assertTrue(self._checked(settings, "WEB_SEARCH_ENABLED"))
        self.assertTrue(self._checked(settings, "GY_ORGANIZE_NOTIFY_ENABLED"))
        self.assertTrue(self._checked(settings, "GY_ORGANIZE_STRM_DETAIL_NOTIFY"), "缺失通知键使用后端默认")
        self.assertFalse(self._checked(settings, "STRM_NOTIFY_ENABLED"), "通知移至设置页，显式空仍为关闭")
        self.assertEqual(self.config_posts, [])

    def test_rss_cloud_target_states_follow_offline_configuration(self):
        for values, name, directory_id in (
            ({}, "未配置", ""),
            ({"RSS_GY_TARGET_DIR": "123"}, "默认目录", "123"),
            ({"OFFLINE_TARGET_DIR": "456", "OFFLINE_TARGET_DIR_NAME": "离线"}, "离线", "456"),
            ({"OFFLINE_TARGET_DIR": "", "RSS_GY_TARGET_DIR": "123"}, "未配置", ""),
            ({"OFFLINE_TARGET_DIR": "0", "OFFLINE_TARGET_DIR_NAME": "旧目录"}, "根目录", "0"),
        ):
            with self.subTest(values=values):
                config.set_and_save(dict.fromkeys(("RSS_GY_TARGET_DIR", "OFFLINE_TARGET_DIR", "OFFLINE_TARGET_DIR_NAME"), None))
                self._write(**values)
                page = self._open("/rss#rss")
                page.locator(".subscription-rss-create").first.click()
                page.locator("#f_method").select_option("guangya")
                self.assertFalse(page.locator("#rssQbPathRow").is_visible())
                target = page.locator("#rssGyTargetValue")
                self.assertTrue(target.is_visible())
                self.assertEqual(target.locator("strong").inner_text(), f"离线转存默认目录：{name}" if directory_id else "未配置")
                self.assertEqual(page.locator("#f_gy_target").input_value(), "", "展示默认目录不能将其固定到订阅")
                page.evaluate("renderRssTarget('789','手选目录')")
                self.assertEqual(target.locator("strong").inner_text(), "手选目录")
                self.assertEqual(page.locator("#f_gy_target").input_value(), "789")
                page.close()
        self.assertEqual(self.config_posts, [])

    def test_download_settings_have_one_category_and_no_global_path_or_target(self):
        for width in (1280, 390):
            with self.subTest(width=width):
                config.set_and_save({"QB_CATEGORY": None, "TG_QB_CATEGORY": None})
                self._write(RSS_QB_CATEGORY="rss-old", RSS_QB_SAVE_PATH="/rss-old", TG_QB_SAVE_PATH="/tg-old")
                page = self._open("/settings#downloads")
                page.set_viewport_size({"width": width, "height": 900})
                page.locator('[data-settings-target="downloads"]').click()
                field = page.locator('[data-key="QB_CATEGORY"]')
                self.assertEqual(field.input_value(), "rss-old")
                for removed in ("TG_QB_CATEGORY", "RSS_QB_CATEGORY", "TG_QB_SAVE_PATH", "RSS_QB_SAVE_PATH", "RSS_DOWNLOAD_METHOD"):
                    self.assertEqual(page.locator(f'[data-key="{removed}"]').count(), 0)
                for category in ("shared", ""):
                    field.fill(category)
                    before = len(self.config_posts)
                    page.locator('#settings-panel-downloads [data-save-settings]').click()
                    page.wait_for_function("document.querySelector('#settings-panel-downloads [data-settings-state]')?.classList.contains('is-success')")
                    self.assertEqual(self.config_posts[before:], [(200, {"QB_CATEGORY": category})])
                    page.reload()
                    page.wait_for_function(READY["/settings"])
                    self.assertEqual(field.input_value(), category)
                self.assertEqual(config.get("RSS_QB_CATEGORY"), "rss-old", "旧值保留但不能覆盖新键显式空值")
                self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), width)
                page.close()
        with patch.object(config, "has_external_override", side_effect=lambda key: key == "QB_CATEGORY"):
            page = self._open("/settings#downloads")
        self.assertTrue(page.locator('[data-key="QB_CATEGORY"]').is_disabled())

    def test_rss_explicit_targets_hide_unrelated_fields_and_keep_saved_paths(self):
        from app.repositories import rss as rss_repo
        self._write(RSS_DOWNLOAD_METHOD="guangya", RSS_QB_SAVE_PATH="/obsolete", QB_URL="")
        legacy_id = rss_repo.add_rss_subscription("旧订阅", "https://example.com/rss", download_method="")
        for width in (1280, 390):
            page = self._open("/rss#rss")
            page.set_viewport_size({"width": width, "height": 900})
            page.locator(".subscription-rss-create").first.click()
            self.assertEqual(page.locator("#f_method option").count(), 2)
            self.assertEqual(page.locator("#f_method").input_value(), "qb", "新订阅不再继承历史全局目标")
            self.assertTrue(page.locator("#rssQbPathRow").is_visible())
            self.assertFalse(page.locator("#rssGyTargetRow").is_visible())
            self.assertNotIn("未配置 qBittorrent", page.locator("#rssQbPathRow").inner_text())
            self.assertEqual(page.locator("#f_qb_path").input_value(), "")
            page.locator("#f_qb_path").fill("/subscription")
            page.locator("#f_method").select_option("guangya")
            self.assertFalse(page.locator("#rssQbPathRow").is_visible())
            page.locator("#f_method").select_option("qb")
            self.assertEqual(page.locator("#f_qb_path").input_value(), "/subscription")
            page.evaluate("closeSubForm()")
            page.evaluate("id=>editSub(id)", legacy_id)
            self.assertEqual(page.locator("#f_method").input_value(), "guangya", "历史继承订阅按原有效目标回显")
            page.close()

    def test_watchlist_tracks_pause_and_resume_from_manage_subscription(self):
        from app.repositories import discovery, media_subscriptions
        from playwright.sync_api import expect

        subscription_id = media_subscriptions.add_media_subscription(
            provider="tmdb", external_id="728", tmdb_id="728", media_type="movie", title="收藏样片",
        )
        discovery.add_media_watchlist("tmdb", "728", "movie", title="收藏样片")
        page = self._open("/rss#rss")
        watchlist = page.locator("#subscriptionTabWatchlist")
        badge = page.locator('#subscriptionWatchlist [data-external-id="728"] .subscription-status')
        watchlist.click()
        expect(badge).to_have_text("已订阅 · 待首次检查")

        with patch("app.routes.subscriptions_api._wake_scheduler"):
            for action, enabled, label in (("暂停媒体订阅", False, "已暂停"), ("启用媒体订阅", True, "待首次检查")):
                page.get_by_role("button", name="管理订阅").click()
                card = page.locator(f'[data-subscription-id="{subscription_id}"]')
                with page.expect_response(lambda res: res.request.method == "PUT") as update:
                    card.get_by_role("button", name=action).click()
                self.assertTrue(update.value.ok)
                stored = media_subscriptions.get_media_subscription(subscription_id)
                assert stored is not None
                self.assertEqual(bool(stored["enabled"]), enabled)
                expect(card.locator(".subscription-status")).to_have_text(label)
                watchlist.click()
                expect(badge).to_have_text("已订阅 · " + label)

    def test_rss_save_without_qb_opens_configuration_dialog_and_keeps_draft(self):
        from app.repositories import rss as rss_repo

        self._write(QB_URL="")
        page = self._open("/rss#rss")
        page.locator(".subscription-rss-create").first.click()
        page.locator("#f_name").fill("待配置订阅")
        page.locator("#f_urls").fill("https://example.com/rss")
        page.locator("#f_qb_path").fill("/download/custom")
        page.locator("#saveBtn").click()
        page.locator("#appConfirmModal").wait_for(state="visible")
        self.assertEqual(page.locator("#appConfirmTitle").inner_text(), "未配置 qBittorrent")
        self.assertEqual(page.locator("#appConfirmSubmit").inner_text(), "前往配置")
        self.assertEqual(rss_repo.list_rss_subscriptions(), [])
        page.locator("#appConfirmCancel").click()
        self.assertEqual(page.locator("#f_name").input_value(), "待配置订阅")
        self.assertEqual(page.locator("#f_qb_path").input_value(), "/download/custom")
        page.wait_for_function("!document.getElementById('saveBtn').disabled")
        page.locator("#saveBtn").click()
        page.locator("#appConfirmSubmit").click()
        page.wait_for_url(ORIGIN + "/settings#downloads")
        self.assertEqual(rss_repo.list_rss_subscriptions(), [])

    def test_media_agent_switch_greys_dependents_and_keeps_their_values(self):
        self._write(
            AGENT_LLM_ENABLED="0", AGENT_LIBRARY_PATROL_ENABLED="1", AGENT_RECOGNITION_REVIEW_ENABLED="1",
            AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED="1",
            AI_RECOGNITION_ENABLED="1", TG_AGENT_ENABLED="1", TG_NOTIFICATION_ENABLED="1",
            TG_BOT_TOKEN="123:fixture-token", TG_CHAT_ID="-100", TG_AGENT_ALLOWED_USER_IDS="9",
            AGENT_DOWNLOAD_VERIFICATION_NOTIFY_ENABLED="1",
            AGENT_LLM_API_URL="https://model.invalid/v1", AGENT_LLM_MODEL="fixture-model",
        )
        page = self._open("/settings#agent")
        dependents = ("AGENT_LIBRARY_PATROL_ENABLED", "AGENT_RECOGNITION_REVIEW_ENABLED",
                      "AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED", "AI_RECOGNITION_ENABLED",
                      "TG_AGENT_ENABLED", "AGENT_DOWNLOAD_VERIFICATION_NOTIFY_ENABLED")

        def state(key):
            field = page.locator(f'[data-key="{key}"]').first
            return field.is_checked(), field.is_disabled()

        # 总开关关闭：跨分区的依赖项都变灰但保留已存值；连接配置、Tavily 与总开关本身仍可编辑。
        for key in dependents:
            self.assertEqual(state(key), (True, True), key)
        for key in ("AGENT_LLM_API_URL", "TAVILY_API_KEY", "AGENT_LLM_ENABLED"):
            self.assertFalse(page.locator(f'[data-key="{key}"]').first.is_disabled(), key)

        page.locator('label.toggle:has([data-key="AGENT_LLM_ENABLED"])').click()
        for key in dependents:
            self.assertEqual(state(key), (True, False), key)
        # 清空模型名后，依赖模型连接的复核与 AI 回退重新变灰，其余 Agent 功能不受影响。
        page.locator('[data-key="AGENT_LLM_MODEL"]').fill("")
        self.assertEqual(state("AGENT_RECOGNITION_REVIEW_ENABLED"), (True, True))
        self.assertEqual(state("AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"), (True, True))
        self.assertEqual(state("AI_RECOGNITION_ENABLED"), (True, True))
        self.assertEqual(state("AGENT_LIBRARY_PATROL_ENABLED"), (True, False))
        page.locator('[data-key="AGENT_LLM_MODEL"]').fill("fixture-model")

        page.locator("#settings-panel-agent [data-save-settings]").click()
        page.wait_for_function(
            "document.querySelector('#settings-panel-agent [data-settings-state]')?.classList.contains('is-success')"
        )
        self.assertEqual(self.config_posts, [(200, {"AGENT_LLM_ENABLED": "1"})])
        self.assertEqual(config.get("AGENT_LIBRARY_PATROL_ENABLED"), "1")

        page.locator('#settings-tab-metadata').click()
        review = page.get_by_role('region', name='Agent 主动复核', exact=True)
        self.assertTrue(review.is_visible())
        self.assertIn('手动请求始终只读', review.inner_text())
        help_button = review.get_by_role('button', name='Agent 主动复核说明', exact=True)
        help_button.click()
        copy = page.get_by_role('tooltip').inner_text()
        self.assertIn('单组通过快照和季集校验后才可自动确认', copy)
        self.assertIn('多组默认提供建议，可单独授权批量自动处理', copy)
        self.assertIn('不确定则保留人工按钮', copy)
        help_button.press('Escape')
        batch_help_button = review.get_by_role('button', name='批量复核通过后自动归档说明', exact=True)
        batch_help_button.click()
        self.assertIn('默认关闭', page.get_by_role('tooltip').inner_text())
        batch_help_button.press('Escape')
        self.assertEqual(state("AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"), (True, False))
        review.locator('label.toggle:has([data-key="AGENT_RECOGNITION_REVIEW_ENABLED"])').click()
        self.assertEqual(state("AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"), (True, True))
        review.locator('label.toggle:has([data-key="AGENT_RECOGNITION_REVIEW_ENABLED"])').click()
        self.assertEqual(state("AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"), (True, False))
        self.assertEqual(config.get("AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED"), "1")

    def test_environment_managed_indexer_sites_are_read_only(self):
        from playwright.sync_api import expect

        key = "INDEXER_ENABLED_SITES"
        self._write(INDEXER_ENABLED_SITES="btbtla", INDEXER_BTBTLA_MIN_INTERVAL_SECONDS="5")
        with patch.dict(os.environ, {key: "nyaa"}), patch.object(
            config, "_STARTUP_ENV_OVERRIDES", config._STARTUP_ENV_OVERRIDES | {key},
        ):
            page = self._open("/settings#discovery")
            options = page.locator("[data-indexer-site]")
            for option in options.all():
                expect(option).to_be_disabled()
            expect(page.locator("#indexerSiteSource")).to_have_text("环境托管")
            expect(page.locator('[data-indexer-site="nyaa"]')).to_be_checked()
            mikan = page.locator('[data-indexer-site="mikan"]')
            mikan.locator("..").click(force=True)
            expect(mikan).not_to_be_checked()
            page.locator('[data-key="INDEXER_BTBTLA_MIN_INTERVAL_SECONDS"]').fill("8")
            page.locator('[data-settings-panel="discovery"] [data-save-settings]').click()
            expect(page.locator('[data-settings-panel="discovery"] [data-settings-state]')).to_have_text("当前分区已保存")
            self.assertEqual(self.config_posts, [(200, {"INDEXER_BTBTLA_MIN_INTERVAL_SECONDS": "8"})])
            self.assertEqual(config.all_items()[key], "btbtla")
            self.assertEqual(config.get(key), "nyaa")

    def test_shared_telegram_allowlist_can_be_saved_and_revoked_with_agent_off(self):
        from app.bot.handlers import _reject_unauthorized_group_write, _reject_unauthorized_resource_search

        key = "TG_AGENT_ALLOWED_USER_IDS"
        message = SimpleNamespace(chat=SimpleNamespace(id=-100), from_user=SimpleNamespace(id=9))
        for width in (1280, 390):
            with self.subTest(width=width):
                config.set_and_save({"AGENT_LLM_ENABLED": "1"})
                self._write(AGENT_LLM_ENABLED="0", TG_AGENT_ENABLED="0", TG_CHAT_ID="-100", TG_AGENT_ALLOWED_USER_IDS="")
                self.assertEqual(config.get("AGENT_LLM_ENABLED"), "0")
                page = self._open("/settings#telegram")
                page.set_viewport_size({"width": width, "height": 900})
                page.locator('[data-settings-target="telegram"]').click()
                field = page.locator(f'[data-key="{key}"]')
                field.wait_for(state="visible")
                self.assertTrue(field.is_visible())
                self.assertFalse(field.is_disabled())
                for value, rejected in (("9", False), ("", True)):
                    field.fill(value)
                    before = len(self.config_posts)
                    page.locator('#settings-panel-telegram [data-save-settings]').click()
                    page.wait_for_function("document.querySelector('#settings-panel-telegram [data-settings-state]')?.classList.contains('is-success')")
                    self.assertEqual(self.config_posts[before:], [(200, {key: value})])
                    self.assertEqual(config.get(key), value)
                    self.assertEqual(config.get("AGENT_LLM_ENABLED"), "0")
                    self.assertEqual(config.get("TG_AGENT_ENABLED"), "0")
                    self.assertEqual(_reject_unauthorized_resource_search(FakeTelegramBot(), message), rejected, f"effective chat={config.get('TG_CHAT_ID')} allowlist={config.get(key)}")
                    self.assertEqual(_reject_unauthorized_group_write(FakeTelegramBot(), message), rejected)
                    page.reload()
                    page.wait_for_function(READY["/settings"])
                    self.assertEqual(field.input_value(), value)
                    self.assertFalse(field.is_disabled())
                page.close()
        with patch.object(config, "has_external_override", side_effect=lambda field: field == key):
            page = self._open("/settings#telegram")
        self.assertTrue(page.locator(f'[data-key="{key}"]').is_disabled(), "移除父依赖不能解除环境托管")
        self.assertEqual(page.evaluate("collectConfigFields(document.getElementById('settings-panel-telegram'))"), {})

if __name__ == "__main__":
    unittest.main()
