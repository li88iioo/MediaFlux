from __future__ import annotations

import base64
import json
import shutil
import unittest
from contextlib import contextmanager
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional browser dependency
    sync_playwright = None

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "app/static/js/discovery.js"
PROFILE_DIALOG = ROOT / "app/templates/_media_profile_dialog.html"
STYLES = ROOT / "app/static/css/main.css"


@unittest.skipIf(sync_playwright is None, "未安装 Playwright")
class IndexerProgressBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        assert sync_playwright is not None
        cls.playwright = cls.enterClassContext(sync_playwright())
        executable = next(
            (
                path
                for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
                if (path := shutil.which(name))
            ),
            None,
        )
        if not executable:
            raise unittest.SkipTest("未找到可用的本机 Chrome/Chromium")
        cls.browser = cls.playwright.chromium.launch(
            executable_path=executable,
            headless=True,
            args=["--no-sandbox"],
        )
        cls.addClassCleanup(cls.browser.close)
        cls.script = SCRIPT.read_text(encoding="utf-8")
        cls.dialog = PROFILE_DIALOG.read_text(encoding="utf-8")
        cls.styles = STYLES.read_text(encoding="utf-8")

    @contextmanager
    def open_profile(self, *, json_payload=None, search_content_type=None, resource_focus=False):
        html = f"""<!doctype html>
        <html><head><meta name="viewport" content="width=device-width, initial-scale=1">
        <style>{self.styles}</style></head><body>
        <a id="profileLink" data-media-profile-link
           href="/discovery?detail_provider=tmdb&amp;detail_type=movie&amp;detail_id=123{'&amp;resource_focus=1' if resource_focus else ''}">打开条目 123</a>
        <a id="profileLink2" data-media-profile-link
           href="/discovery?detail_provider=tmdb&amp;detail_type=movie&amp;detail_id=456">打开条目 456</a>
        <div data-discovery-root data-discovery-profile-host="true">
            <div hidden>
                <div id="discovery-source-tabs"></div><div id="discovery-filter-region"></div>
                <form id="discovery-search-form"><input id="discovery-search-query"><button id="discovery-search-submit"></button></form>
                <span id="discovery-provider-status"></span><div id="discovery-sections"></div>
                <div id="discovery-grid"></div><div id="discovery-stage"></div>
                <button id="discovery-refresh"></button>
                <div id="discovery-load-more-row"><button id="discovery-load-more"></button></div>
                <div id="discovery-page-sentinel"></div>
            </div>
            <div id="discovery-live"></div>
            {self.dialog}
        </div></body></html>"""
        with self.browser.new_context(viewport={"width": 1100, "height": 850}) as context:
            page = context.new_page()
            page_errors = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.route(
                "http://mediaflux.test/**",
                lambda route: route.fulfill(
                    status=200,
                    headers={"Content-Type": "text/html; charset=utf-8"},
                    body=html,
                ),
            )
            page.goto("http://mediaflux.test/discovery", wait_until="domcontentloaded")
            page.evaluate(
                """fixtures => {
                window.__resourceSearchRequests = [];
                window.__streamControllers = [];
                window.__abortedSearches = [];
                window.__readerCancelCalls = [];
                const nativeGetReader = ReadableStream.prototype.getReader;
                ReadableStream.prototype.getReader = function(...args) {
                    const requestIndex = window.__resourceSearchRequests.length - 1;
                    const reader = nativeGetReader.apply(this, args);
                    const nativeCancel = reader.cancel.bind(reader);
                    reader.cancel = reason => {
                        window.__readerCancelCalls.push(requestIndex);
                        return nativeCancel(reason);
                    };
                    return reader;
                };
                window.__searchMode = fixtures.jsonPayload ? 'json' : 'stream';
                window.__detail = id => ({detail: {
                    provider: 'tmdb', media_type: 'movie', external_id: id,
                    tmdb_id: Number(id), title: `测试作品 ${id}`, year: '2024'
                }});
                window.renderLucideIcons = () => {};
                window.fetch = async (input, options = {}) => {
                    const url = String(input);
                    if (url.startsWith('/api/discovery/detail/')) {
                        const id = url.split('/').pop();
                        return new Response(JSON.stringify(window.__detail(id)), {
                            headers: {'Content-Type': 'application/json'}
                        });
                    }
                    if (url === '/api/indexers/search') {
                        const index = window.__resourceSearchRequests.length;
                        window.__resourceSearchRequests.push({
                            url, method: options.method, headers: options.headers,
                            body: options.body, signal: options.signal
                        });
                        if (window.__searchMode === 'json') {
                            return new Response(JSON.stringify(fixtures.jsonPayload), {
                                headers: {'Content-Type': fixtures.searchContentType || 'application/json; charset=utf-8'}
                            });
                        }
                        return new Response(new ReadableStream({
                            start(controller) {
                                window.__streamControllers[index] = controller;
                                options.signal?.addEventListener('abort', () => {
                                    window.__abortedSearches.push(index);
                                    try { controller.error(new DOMException('Aborted', 'AbortError')); } catch (_) {}
                                }, {once: true});
                            }
                        }), {headers: {'Content-Type': 'text/event-stream; charset=utf-8'}});
                    }
                    if (url === '/api/indexers/download') {
                        return new Response(JSON.stringify({ok: false, error: '模拟提交失败状态'}), {
                            headers: {'Content-Type': 'application/json'}
                        });
                    }
                    return new Response('{}', {headers: {'Content-Type': 'application/json'}});
                };
                window.__pushChunks = (index, chunks) => {
                    const controller = window.__streamControllers[index];
                    chunks.forEach(chunk => controller.enqueue(Uint8Array.from(atob(chunk), char => char.charCodeAt(0))));
                };
                window.__finishStream = index => window.__streamControllers[index].close();
            }""",
                {"jsonPayload": json_payload, "searchContentType": search_content_type},
            )
            page.add_script_tag(content=self.script)
            page.locator("#profileLink").click()
            page.wait_for_function("window.__resourceSearchRequests.length === 1")
            self.assertEqual(page_errors, [])
            request = page.evaluate("window.__resourceSearchRequests[0]")
            self.assertEqual(request["url"], "/api/indexers/search")
            self.assertEqual(request["method"], "POST")
            self.assertEqual(request["headers"]["Accept"], "text/event-stream")
            self.assertEqual(json.loads(request["body"])["title"], "测试作品 123")
            yield page

    @staticmethod
    def progress_payload(items, site_statuses, *, complete=False):
        return {"items": items, "site_statuses": site_statuses, "complete": complete}

    def test_missing_result_after_reload_points_to_search_instead_of_download_reconciliation(self):
        from playwright.sync_api import expect

        page = self.enterContext(self.open_profile(json_payload=self.progress_payload(
            [{"result_id": "old", "site_id": "nyaa", "title": "旧结果", "download_state": "ready",
              "download_kinds": ["magnet"]}], [], complete=True,
        )))
        page.evaluate("""() => {
            const fetchFixture = window.fetch;
            window.fetch = async (url, options) => {
                if (url !== '/api/indexers/download') return fetchFixture(url, options);
                await new Promise(resolve => { window.finishDownload = resolve; });
                return new Response(JSON.stringify({code: 'result_not_found', error: '资源结果不存在'}), {
                    status: 404, headers: {'Content-Type': 'application/json'}
                });
            };
        }""")
        row = page.locator('[data-resource-result-id="old"]')
        action = row.locator('[data-resource-submit-target="qb"]')
        batch = page.locator('[data-resource-batch-target="qb"]')
        row.locator(".discovery-resource-select").check()
        expect(batch).to_be_enabled()
        action.click()
        page.wait_for_function("typeof window.finishDownload === 'function'")
        expect(batch).to_be_disabled()
        page.evaluate("window.finishDownload()")
        expect(row.locator(".discovery-resource-item-status")).to_contain_text("重新检索")
        expect(row.locator(".discovery-resource-select")).not_to_be_checked()
        expect(action).to_be_disabled()

    def push_event(self, page, index, event, payload, *, split_utf8=False):
        frame = f"event:{event}\r\ndata:{json.dumps(payload, ensure_ascii=False)}\r\n\r\n".encode("utf-8")
        if split_utf8:
            marker = "结果".encode("utf-8")
            offset = frame.index(marker) + 1
            chunks = [frame[:offset], frame[offset:offset + 1], frame[offset + 1:]]
        else:
            midpoint = max(1, len(frame) // 2)
            chunks = [frame[:midpoint], frame[midpoint:]]
        encoded = [base64.b64encode(chunk).decode("ascii") for chunk in chunks]
        page.evaluate("args => window.__pushChunks(args.index, args.chunks)", {"index": index, "chunks": encoded})

    def test_progress_updates_in_place_and_diagnostics_stay_quiet(self):
        page = self.enterContext(self.open_profile())
        first_items = [
            {"result_id": "r1", "site_id": "alpha", "site_name": "Alpha", "title": "首批结果一", "published_at": "2024-01-01T00:00:00Z", "source_url": "https://alpha.test/1"},
            {"result_id": "r2", "site_id": "alpha", "site_name": "Alpha", "title": "首批结果二", "published_at": "2023-01-01T00:00:00Z", "source_url": "https://alpha.test/2"},
        ]
        self.push_event(page, 0, "progress", self.progress_payload(first_items, [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
            {"site_id": "beta", "site_name": "Beta", "status": "searching"},
        ]), split_utf8=True)
        page.locator("[data-resource-result-id='r1']").wait_for()
        page.locator("[data-resource-result-id='r2']").wait_for()
        self.assertEqual(
            page.locator("[data-resource-result-id]").evaluate_all("rows => rows.map(row => row.dataset.resourceResultId)"),
            ["r1", "r2"],
        )
        self.assertIn("正在搜索", page.locator(".discovery-resource-site-status[aria-live='polite']").inner_text())
        self.assertTrue(page.locator("[data-resource-result-id='r1'] .discovery-resource-select").is_visible())
        self.assertEqual(page.locator(".discovery-resource-site-details.is-visible").count(), 0)
        page.evaluate("window.__firstResourceRow = document.querySelector('[data-resource-result-id=\"r1\"]')")
        page.locator("[data-resource-result-id='r1'] .discovery-resource-select").check()
        page.locator("[data-resource-result-id='r1'] [data-resource-submit-target='qb']").click()
        page.locator("[data-resource-result-id='r1'] .discovery-resource-item-status").get_by_text("模拟提交失败状态").wait_for()

        second_items = [
            {**first_items[0], "title": "首批结果一（已更新）", "published_at": "2031-01-01T00:00:00Z"},
            {**first_items[1], "title": "首批结果二（已更新）", "published_at": "2030-01-01T00:00:00Z"},
            {"result_id": "r3", "site_id": "gamma", "site_name": "Gamma", "title": "后续新增结果", "published_at": "2040-01-01T00:00:00Z", "source_url": "https://gamma.test/3"},
        ]
        self.push_event(page, 0, "progress", self.progress_payload(second_items, [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
            {"site_id": "beta", "site_name": "Beta", "status": "error", "diagnostics": [
                {"site_id": "beta", "site_name": "Beta", "status": "error", "count": 0, "cached": True, "code": "timeout", "message": "响应超时"}
            ]},
            {"site_id": "gamma", "site_name": "Gamma", "status": "success"},
        ]))
        page.locator("[data-resource-result-id='r3']").wait_for()
        self.assertEqual(
            page.locator("[data-resource-result-id]").evaluate_all("rows => rows.map(row => row.dataset.resourceResultId)"),
            ["r1", "r2", "r3"],
        )
        self.assertTrue(page.evaluate("window.__firstResourceRow === document.querySelector('[data-resource-result-id=\"r1\"]')"))
        self.assertTrue(page.locator("[data-resource-result-id='r1'] .discovery-resource-select").is_checked())
        self.assertIn("模拟提交失败状态", page.locator("[data-resource-result-id='r1'] .discovery-resource-item-status").inner_text())
        self.assertEqual(page.locator("[data-resource-result-id='r1'] h4").inner_text(), "首批结果一（已更新）")
        self.assertEqual(page.locator(".discovery-resource-site-details.is-visible").count(), 0)

        page.locator("[data-resource-site-filter='beta']").focus()
        diagnostics = page.locator(".discovery-resource-site-details.is-visible")
        diagnostics.wait_for()
        self.assertIn("响应超时", diagnostics.inner_text())
        self.assertIn("timeout", diagnostics.inner_text())
        self.assertIn("0 条", diagnostics.inner_text())
        self.assertIn("来自缓存", diagnostics.inner_text())

        self.push_event(page, 0, "complete", self.progress_payload(second_items, [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
            {"site_id": "beta", "site_name": "Beta", "status": "error", "diagnostics": [
                {"site_id": "beta", "site_name": "Beta", "status": "error", "count": 0, "cached": True, "code": "timeout", "message": "响应超时"}
            ]},
            {"site_id": "gamma", "site_name": "Gamma", "status": "success"},
        ], complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(0)")
        summary = page.locator(".discovery-resource-site-status[aria-live='polite']")
        page.wait_for_function("() => [...document.querySelectorAll('.discovery-resource-site-status[aria-live=\"polite\"]')].some(el => el.innerText.includes('搜索完成'))")
        self.assertEqual(summary.evaluate("el => el.firstChild.textContent"), "检索")
        text_content = summary.get_attribute("aria-label")
        assert text_content is not None
        self.assertIn("搜索完成", text_content)
        text_content = summary.get_attribute("title")
        assert text_content is not None
        self.assertIn("搜索完成", text_content)
        self.assertTrue(summary.evaluate("el => el.classList.contains('is-success')"))
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 3)

    def test_resource_focus_is_not_stolen_when_background_search_finishes(self):
        page = self.enterContext(self.open_profile(resource_focus=True))
        page.wait_for_timeout(60)
        first = {"result_id": "focused", "site_id": "alpha", "title": "Demo", "download_state": "ready", "download_kinds": ["magnet"]}
        self.push_event(page, 0, "progress", self.progress_payload([first], [{"site_id": "alpha", "status": "success"}]))
        checkbox = page.locator("[data-resource-result-id='focused'] .discovery-resource-select")
        checkbox.wait_for()
        checkbox.check()
        checkbox.focus()
        page.evaluate("window.__focusedCheckbox = document.activeElement")
        self.push_event(page, 0, "complete", self.progress_payload([first], [{"site_id": "alpha", "status": "success"}], complete=True))
        page.wait_for_timeout(120)
        self.assertTrue(page.evaluate("document.activeElement === window.__focusedCheckbox"))
        self.assertTrue(checkbox.is_checked())

    def test_late_correct_match_sorts_before_noise_without_losing_selection_or_focus(self):
        page = self.enterContext(self.open_profile())
        self.assertEqual(page.locator("[data-resource-sort]").input_value(), "relevance_desc")
        statuses = [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}]
        noise = [{"result_id": f"noise-{i}", "site_id": "alpha", "title": f"无关作品{i}",
                  "match_priority": 3, "relevance_score": 95, "published_at": "2026-10-05T00:00:00Z"}
                 for i in range(10)]
        self.push_event(page, 0, "progress", self.progress_payload(noise, statuses))
        selected = page.locator("[data-resource-result-id='noise-0'] .discovery-resource-select")
        selected.wait_for()
        selected.check()
        selected.focus()
        page.evaluate("window.__selectedRow = document.activeElement.closest('[data-resource-result-id]'); window.__selectedTop = window.__selectedRow.getBoundingClientRect().top")
        correct = {"result_id": "correct", "site_id": "alpha", "title": "起义.2026.1080p", "match_priority": 0,
                   "relevance_score": 83, "published_at": "2026-01-01T00:00:00Z"}
        self.push_event(page, 0, "complete", self.progress_payload([*noise, correct], statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(0)")
        self.assertEqual(page.locator("[data-resource-result-id]").first.get_attribute("data-resource-result-id"), "correct")
        self.assertTrue(selected.is_checked())
        self.assertTrue(page.evaluate("document.activeElement.closest('[data-resource-result-id]') === window.__selectedRow"))
        self.assertLessEqual(abs(page.evaluate("window.__selectedRow.getBoundingClientRect().top - window.__selectedTop")), 1)
        page.locator("[data-resource-sort]").select_option("published_desc")
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        self.push_event(page, 1, "complete", self.progress_payload([*noise, correct], statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(1)")
        self.assertEqual(page.locator("[data-resource-result-id]").first.get_attribute("data-resource-result-id"), "correct")
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 11)

    def test_resort_transfers_selection_only_to_the_same_resource_new_reference(self):
        page = self.enterContext(self.open_profile())
        statuses = [{"site_id": "alpha", "status": "success"}]
        first = {"result_id": "old", "resource_key": "hash-a", "site_id": "alpha", "title": "相同标题", "download_state": "ready"}
        self.push_event(page, 0, "complete", self.progress_payload([first], statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(0)")
        page.locator("[data-resource-result-id='old'] .discovery-resource-select").check()
        page.locator("[data-resource-sort]").select_option("size_desc")
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        fresh = [{**first, "result_id": "new-b", "resource_key": "hash-b"}, {**first, "result_id": "new-a"}]
        self.push_event(page, 1, "complete", self.progress_payload(fresh, statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(1)")
        self.assertTrue(page.locator("[data-resource-result-id='new-a'] .discovery-resource-select").is_checked())
        self.assertFalse(page.locator("[data-resource-result-id='new-b'] .discovery-resource-select").is_checked())
        self.assertIn("已选 1 条", page.locator("[data-resource-batch-summary]").inner_text())
        self.assertFalse(page.locator("[data-resource-batch-target='qb']").is_disabled())
        # 等待下一轮排序期间取消勾选，后到的同资源不可再自动恢复选择。
        page.locator("[data-resource-sort]").select_option("published_desc")
        page.wait_for_function("window.__resourceSearchRequests.length === 3")
        page.locator("[data-resource-result-id='new-a'] .discovery-resource-select").uncheck()
        self.push_event(page, 2, "complete", self.progress_payload([{**first, "result_id": "third-a"}], statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(2)")
        self.assertFalse(page.locator("[data-resource-result-id='third-a'] .discovery-resource-select").is_checked())
        self.assertIn("已选 0 条", page.locator("[data-resource-batch-summary]").inner_text())

    def test_source_order_uses_server_snapshot_order_instead_of_arrival_or_score(self):
        page = self.enterContext(self.open_profile())
        page.locator("[data-resource-sort]").select_option("source_order")
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        statuses = [{"site_id": "alpha", "status": "success"}]
        early = {"result_id": "early", "site_id": "alpha", "title": "先到且高分", "relevance_score": 99, "match_priority": 0}
        later = {"result_id": "later", "site_id": "alpha", "title": "源站本来排在前面", "relevance_score": 1, "match_priority": 3}
        self.push_event(page, 1, "progress", self.progress_payload([early], statuses))
        page.locator("[data-resource-result-id='early']").wait_for()
        self.push_event(page, 1, "complete", self.progress_payload([later, early], statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(1)")
        self.assertEqual(page.locator("[data-resource-result-id]").evaluate_all("rows => rows.map(row => row.dataset.resourceResultId)"), ["later", "early"])

    def test_completion_count_includes_retained_earlier_candidates(self):
        page = self.enterContext(self.open_profile())
        statuses = [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}]
        self.push_event(page, 0, "progress", self.progress_payload([
            {"result_id": "early", "site_id": "alpha", "title": "先返回的候选"},
        ], statuses))
        page.locator("[data-resource-result-id='early']").wait_for()
        self.push_event(page, 0, "complete", self.progress_payload([
            {"result_id": "later", "site_id": "alpha", "title": "最终排序截断后的候选"},
        ], statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(0)")
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 2)
        text_content = page.locator(".discovery-resource-site-status[aria-live='polite']").get_attribute("aria-label")
        assert text_content is not None
        self.assertIn("本轮 2 条结果", text_content)

    def test_candidate_cap_is_information_not_failure_or_hidden_load_more(self):
        page = self.enterContext(self.open_profile())
        payload = self.progress_payload([
            {"result_id": "r1", "site_id": "alpha", "title": "Demo"},
        ], [{"site_id": "alpha", "site_name": "Alpha", "status": "success", "message": "达到候选上限，可细化条件"}], complete=True)
        payload["truncated"] = True
        payload["has_more"] = False
        self.push_event(page, 0, "complete", payload)
        page.wait_for_function("window.__readerCancelCalls.includes(0)")
        progress = page.locator(".discovery-resource-site-status[aria-live='polite']")
        text_content = progress.get_attribute("aria-label")
        assert text_content is not None
        self.assertIn("候选上限", text_content)
        text_content = progress.get_attribute("aria-label")
        assert text_content is not None
        self.assertNotIn("失败", text_content)
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 1)

    def test_source_diagnostic_focus_survives_progress_and_completion(self):
        page = self.enterContext(self.open_profile())
        items = [{"result_id": "r1", "site_id": "alpha", "title": "资源"}]
        statuses = [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
            {"site_id": "beta", "site_name": "Beta", "status": "error", "message": "响应超时", "retryable": True},
        ]
        self.push_event(page, 0, "progress", self.progress_payload(items, statuses))
        page.locator("[data-resource-result-id='r1']").wait_for()
        page.locator("[data-resource-site-filter='beta']").focus()
        self.push_event(page, 0, "complete", self.progress_payload(items, statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(0)")
        self.assertEqual(page.evaluate("document.activeElement.getAttribute('data-resource-site-filter')"), "beta")
        self.assertTrue(page.locator("[data-resource-site-retry='beta']").is_visible())

    def test_close_cancels_old_search_and_stale_snapshot_cannot_cross_detail(self):
        page = self.enterContext(self.open_profile())
        self.push_event(page, 0, "progress", self.progress_payload([
            {"result_id": "stale", "site_id": "alpha", "site_name": "Alpha", "title": "旧作品迟到结果"}
        ], [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}]))
        page.locator("[data-discovery-dialog-close]").first.click()
        page.wait_for_function("window.__abortedSearches.includes(0)")
        page.locator("#profileLink2").click()
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        page.wait_for_timeout(350)
        self.assertEqual(page.locator("[data-resource-result-id='stale']").count(), 0)
        self.push_event(page, 1, "progress", self.progress_payload([
            {"result_id": "fresh", "site_id": "beta", "site_name": "Beta", "title": "新作品结果"}
        ], [{"site_id": "beta", "site_name": "Beta", "status": "success"}]))
        page.locator("[data-resource-result-id='fresh']").wait_for()
        self.assertEqual(page.locator("[data-resource-result-id]").evaluate_all("rows => rows.map(row => row.dataset.resourceResultId)"), ["fresh"])

    def test_disconnect_keeps_delivered_results_and_never_reports_complete(self):
        page = self.enterContext(self.open_profile())
        self.push_event(page, 0, "progress", self.progress_payload([
            {"result_id": "kept", "site_id": "alpha", "site_name": "Alpha", "title": "已到达结果"}
        ], [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}]))
        page.locator("[data-resource-result-id='kept']").wait_for()
        page.evaluate("window.__finishStream(0)")
        page.wait_for_function("window.__readerCancelCalls.includes(0)")
        notice = page.locator("[data-resource-notice]")
        notice.wait_for(state="visible")
        self.assertIn("本次搜索未完成", notice.inner_text())
        self.assertTrue(page.locator("[data-resource-result-id='kept']").is_visible())
        progress = page.locator(".discovery-resource-site-status[aria-live='polite']")
        self.assertIn("本次搜索未完成", progress.inner_text())
        self.assertNotIn("搜索完成", progress.inner_text())

    def test_empty_progress_snapshot_keeps_skeleton_until_delayed_first_results(self):
        page = self.enterContext(self.open_profile())
        self.push_event(page, 0, "progress", self.progress_payload([], [
            {"site_id": "alpha", "site_name": "Alpha", "status": "searching"},
        ]))
        progress = page.locator(".discovery-resource-site-status[aria-live='polite']")
        page.wait_for_function("el => el?.getAttribute('aria-label')?.includes('正在搜索站点')", arg=progress.element_handle())
        self.assertIn("正在搜索站点", progress.inner_text())
        self.assertTrue(progress.evaluate("el => el.classList.contains('is-pending')"))
        skeletons = page.locator("[data-discovery-resource-list] .discovery-resource-row.is-skeleton")
        self.assertEqual(skeletons.count(), 4)
        self.assertEqual(page.locator("[data-resource-search-empty]").count(), 0)
        page.wait_for_timeout(120)
        self.assertEqual(skeletons.count(), 4)
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 0)

        self.push_event(page, 0, "progress", self.progress_payload([
            {"result_id": "late-result", "site_id": "alpha", "site_name": "Alpha", "title": "稍后到达"},
        ], [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}]))
        page.locator("[data-resource-result-id='late-result']").wait_for()
        self.assertEqual(skeletons.count(), 0)
        self.assertEqual(page.locator("[data-resource-search-empty]").count(), 0)
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 1)

    def test_progress_chip_keeps_filter_positions_and_row_focus_stable(self):
        page = self.enterContext(self.open_profile())
        first = [{"result_id": "stable", "site_id": "alpha", "site_name": "Alpha", "title": "稳定首批结果"}]
        self.push_event(page, 0, "progress", self.progress_payload(first, [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
            {"site_id": "beta", "site_name": "Beta", "status": "searching"},
        ]))
        row = page.locator("[data-resource-result-id='stable']")
        row.wait_for()
        checkbox = row.locator(".discovery-resource-select")
        checkbox.focus()
        page.evaluate("""() => {
            const row = document.querySelector('[data-resource-result-id="stable"]');
            const all = document.querySelector('[data-resource-site-filter=""]');
            const rect = row.getBoundingClientRect();
            window.__stableStreamNodes = {
                row, checkbox: row.querySelector('.discovery-resource-select'),
                rowX: rect.x, rowY: rect.y,
                allX: all.getBoundingClientRect().x,
            };
        }""")

        self.push_event(page, 0, "progress", self.progress_payload([
            *first,
            {"result_id": "later", "site_id": "beta", "site_name": "Beta", "title": "后续新增结果"},
        ], [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
            {"site_id": "beta", "site_name": "Beta", "status": "success"},
        ]))
        page.locator("[data-resource-result-id='later']").wait_for()
        self.assertTrue(page.evaluate("""() => {
            const saved = window.__stableStreamNodes;
            const row = document.querySelector('[data-resource-result-id="stable"]');
            const rect = row.getBoundingClientRect();
            const all = document.querySelector('[data-resource-site-filter=""]');
            return saved.row === row
                && saved.checkbox === row.querySelector('.discovery-resource-select')
                && document.activeElement === saved.checkbox
                && Math.abs(saved.rowX - rect.x) < 0.5
                && Math.abs(saved.rowY - rect.y) < 0.5
                && Math.abs(saved.allX - all.getBoundingClientRect().x) < 0.5;
        }"""))
        progress = page.locator(".discovery-resource-site-status[aria-live='polite']")
        self.assertEqual(progress.evaluate("el => el.firstChild.textContent"), "检索")
        text_content = progress.get_attribute("aria-label")
        assert text_content is not None
        self.assertIn("已找到 2 条", text_content)
        text_content = progress.get_attribute("title")
        assert text_content is not None
        self.assertIn("已找到 2 条", text_content)

    def test_same_context_empty_partial_refresh_preserves_selected_old_result(self):
        page = self.enterContext(self.open_profile())
        initial = [{"result_id": "old", "site_id": "alpha", "site_name": "Alpha", "title": "旧结果"}]
        self.push_event(page, 0, "progress", self.progress_payload(initial, [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
        ]))
        row = page.locator("[data-resource-result-id='old']")
        row.wait_for()
        checkbox = row.locator(".discovery-resource-select")
        checkbox.check()
        self.push_event(page, 0, "complete", self.progress_payload(initial, [
            {"site_id": "alpha", "site_name": "Alpha", "status": "success"},
        ], complete=True))
        page.wait_for_timeout(50)
        page.locator("[data-resource-sort]").select_option("seeders_desc")
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        previous_row = row.element_handle()

        self.push_event(page, 1, "progress", self.progress_payload([], [
            {"site_id": "alpha", "site_name": "Alpha", "status": "searching"},
        ]))
        self.assertTrue(row.is_visible())
        self.assertTrue(checkbox.is_checked())
        self.assertEqual(page.locator("[data-resource-search-empty]").count(), 0)

        self.push_event(page, 1, "complete", self.progress_payload([], [
            {"site_id": "alpha", "site_name": "Alpha", "status": "empty"},
            {"site_id": "beta", "site_name": "Beta", "status": "error", "message": "超时"},
        ], complete=True))
        notice = page.locator("[data-resource-notice]")
        notice.wait_for(state="visible")
        self.assertIn("本轮检索不完整，未取得新结果", notice.inner_text())
        self.assertIn("已保留 1 条现有结果", notice.inner_text())
        self.assertTrue(page.evaluate("row => row === document.querySelector('[data-resource-result-id=old]')", previous_row))
        self.assertTrue(checkbox.is_checked())
        summary = page.locator(".discovery-resource-site-status[aria-live='polite']")
        text_content = summary.get_attribute("aria-label")
        assert text_content is not None
        self.assertNotIn("本轮 1 条结果", text_content)

    def test_sse_terminal_error_is_not_a_site_snapshot_and_keeps_results(self):
        page = self.enterContext(self.open_profile())
        self.push_event(page, 0, "progress", self.progress_payload([
            {"result_id": "kept", "site_id": "alpha", "site_name": "Alpha", "title": "已到达结果"},
        ], [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}]))
        row = page.locator("[data-resource-result-id='kept']")
        row.wait_for()
        checkbox = row.locator(".discovery-resource-select")
        checkbox.check()
        page.evaluate("window.__keptRow = document.querySelector('[data-resource-result-id=kept]')")
        self.push_event(page, 0, "complete", self.progress_payload([
            {"result_id": "kept", "site_id": "alpha", "site_name": "Alpha", "title": "已到达结果"},
        ], [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}], complete=True))
        page.wait_for_timeout(50)
        page.locator("[data-resource-sort]").select_option("seeders_desc")
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        self.push_event(page, 1, "error", {"error": "服务端终止", "code": "service_failed"})
        page.wait_for_function("window.__readerCancelCalls.includes(1)")

        notice = page.locator("[data-resource-notice]")
        notice.wait_for(state="visible")
        self.assertIn("服务端终止", notice.inner_text())
        self.assertIn("service_failed", notice.inner_text())
        self.assertIn("已保留 1 条已显示结果", notice.inner_text())
        self.assertTrue(page.evaluate("() => window.__keptRow === document.querySelector('[data-resource-result-id=kept]')"))
        self.assertTrue(checkbox.is_checked())
        text_content = page.locator("[data-resource-site-filter='alpha']").get_attribute("aria-label")
        assert text_content is not None
        self.assertNotIn("服务端终止", text_content)
        text_content = page.locator(".discovery-resource-site-status[aria-live='polite']").get_attribute("aria-label")
        assert text_content is not None
        self.assertNotIn("搜索完成", text_content)

    def test_non_json_content_type_is_not_parsed_as_json(self):
        payload = {
            "items": [{"result_id": "must-not-appear", "site_id": "alpha", "site_name": "Alpha", "title": "不能被当 JSON"}],
            "site_statuses": [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}],
        }
        page = self.enterContext(self.open_profile(json_payload=payload, search_content_type="text/plain; charset=utf-8"))
        page.locator(".discovery-resource-state.is-error").wait_for()
        self.assertEqual(page.locator("[data-resource-result-id='must-not-appear']").count(), 0)

    def test_empty_search_summary_distinguishes_searching_partial_and_failure(self):
        cases = (
            (
                [{"site_id": "alpha", "site_name": "Alpha", "status": "searching"}],
                "搜索结束 · 部分站点未成功或未完成",
                "is-pending",
            ),
            (
                [
                    {"site_id": "alpha", "site_name": "Alpha", "status": "empty"},
                    {"site_id": "beta", "site_name": "Beta", "status": "error"},
                ],
                "部分站点未成功",
                "is-pending",
            ),
            (
                [
                    {"site_id": "alpha", "site_name": "Alpha", "status": "error"},
                    {"site_id": "beta", "site_name": "Beta", "status": "error"},
                ],
                "综合搜索失败",
                "is-error",
            ),
            (
                [
                    {"site_id": "sukebei", "site_name": "Sukebei", "status": "disabled"},
                    {"site_id": "btbtla", "site_name": "BTBtla", "status": "error"},
                ],
                "综合搜索失败",
                "is-error",
            ),
        )
        for statuses, expected_text, expected_class in cases:
            payload = {"items": [], "site_statuses": statuses}
            with self.subTest(expected_text=expected_text), self.open_profile(json_payload=payload) as page:
                page.wait_for_function(
                    "text => [...document.querySelectorAll('.discovery-resource-site-status[aria-live=\"polite\"]')].some(el => el.innerText.includes(text))",
                    arg=expected_text,
                )
                summary = page.locator(".discovery-resource-site-status[aria-live='polite']")
                self.assertIn(expected_text, summary.inner_text())
                self.assertTrue(summary.evaluate("(el, className) => el.classList.contains(className)", expected_class))

    def test_manual_site_label_fallback_uses_current_product_name(self):
        page = self.enterContext(self.open_profile(json_payload={
            "items": [], "site_statuses": [{"site_id": "btbtla", "status": "empty"}],
        }))
        chip = page.locator("[data-resource-site-filter='btbtla']")
        chip.wait_for()
        self.assertEqual(chip.inner_text(), "综合 0")

    def test_media_profile_uses_manual_catalogue_from_real_search_service(self):
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        from typing import cast
        from unittest.mock import AsyncMock

        from app.indexers.config import (
            AGENT_ONLY_INDEXER_SITE_IDS,
            INDEXER_SITE_DEFINITIONS,
        )
        from app.indexers.models import IndexerCapabilities, IndexerItem, IndexerPage
        from app.indexers.providers.base import IndexerAdapter
        from app.indexers.registry import IndexerRegistry
        from app.indexers.result_store import IndexerResultStore
        from app.indexers.service import IndexerService, search_payload

        adapters = {
            site_id: SimpleNamespace(
                site_id=site_id, site_name=name, default_enabled=True,
                capabilities=IndexerCapabilities(False, ("magnet",)),
                search=AsyncMock(return_value=IndexerPage(items=[IndexerItem(
                    site_id=site_id, site_name=name, title="测试作品 123",
                )], page=1, has_more=False, pagination_supported=False)),
            )
            for site_id, name in INDEXER_SITE_DEFINITIONS
        }
        service = IndexerService(
            registry=IndexerRegistry(cast(dict[str, IndexerAdapter], adapters)), result_store=IndexerResultStore(),
        )

        async def search():
            try:
                return search_payload(service, await service.search("测试作品 123"))
            finally:
                await service.aclose()

        with ThreadPoolExecutor(max_workers=1) as worker:
            payload = worker.submit(lambda: asyncio.run(search())).result(timeout=10)
        expected = {"nyaa", "mikan", "btbtla", "tpb", "sukebei"}
        self.assertEqual(set(payload["sites_attempted"]), expected)
        self.assertEqual({site["site_id"] for site in payload["site_statuses"]}, expected)
        for site_id in AGENT_ONLY_INDEXER_SITE_IDS:
            adapters[site_id].search.assert_not_called()
        page = self.enterContext(self.open_profile(json_payload=payload))
        page.locator("[data-resource-site-filter='btbtla']").wait_for()
        self.assertEqual(set(page.locator("[data-resource-site-filter]").evaluate_all(
            "els => els.map(el => el.dataset.resourceSiteFilter).filter(Boolean)"
        )), expected)
        self.assertEqual(page.locator("[data-resource-site-filter='btbtla']").inner_text(), "综合 1")
        for site_id in AGENT_ONLY_INDEXER_SITE_IDS:
            self.assertEqual(page.locator(f"[data-resource-site-filter='{site_id}']").count(), 0)

    def test_independent_site_labels_and_diagnostics_use_provider_site_names(self):
        site_names = {
            'btbtla': '综合',
            'nyaa': 'Nyaa',
            'mikan': 'Mikan',
            'tpb': 'The Pirate Bay',
        }
        items = [
            {'result_id': f'{site_id}-result', 'site_id': site_id, 'site_name': site_name,
             'title': f'{site_name} 独立结果'}
            for site_id, site_name in site_names.items()
        ]
        statuses = [
            {'site_id': site_id, 'site_name': site_name, 'status': 'error' if site_id == 'btbtla' else 'success',
             **({'message': '源站响应超时', 'diagnostics': [
                 {'site_id': site_id, 'site_name': site_name, 'status': 'error',
                  'code': 'timeout', 'message': '请求超时'}], 'retryable': True} if site_id == 'btbtla' else {})}
            for site_id, site_name in site_names.items()
        ]
        page = self.enterContext(self.open_profile(json_payload={'items': items, 'site_statuses': statuses}))
        for site_id, site_name in site_names.items():
            row = page.locator(f"[data-resource-result-id='{site_id}-result']")
            row.wait_for()
            self.assertEqual(row.locator('.discovery-resource-site').inner_text(), site_name)
            self.assertIn(site_name, page.locator(f"[data-resource-site-filter='{site_id}']").inner_text())

        btbtla_filter = page.locator("[data-resource-site-filter='btbtla']")
        btbtla_filter.focus()
        diagnostics = page.locator('.discovery-resource-site-details')
        page.wait_for_function("el => el.classList.contains('is-visible')", arg=diagnostics.element_handle())
        self.assertIn('综合：源站响应超时', diagnostics.inner_text())
        self.assertIn('综合：请求超时', diagnostics.inner_text())

        page.locator("[data-resource-site-filter='nyaa']").click()
        self.assertEqual(page.locator('.discovery-resource-head-hint').inner_text(), '（Nyaa）')
        self.assertTrue(page.locator("[data-resource-result-id='nyaa-result']").is_visible())
        self.assertFalse(page.locator("[data-resource-result-id='btbtla-result']").is_visible())

    def test_btbtla_pagination_appends_without_losing_selection_or_site_filter(self):
        page = self.enterContext(self.open_profile())
        btbtla_first = {
            'result_id': 'btbtla-page-1', 'site_id': 'btbtla', 'site_name': '综合',
            'title': '较新资源', 'download_state': 'ready',
        }
        nyaa_first = {
            'result_id': 'nyaa-page-1', 'site_id': 'nyaa', 'site_name': 'Nyaa',
            'title': 'Nyaa资源', 'download_state': 'ready',
        }
        first_page = self.progress_payload(
            [btbtla_first, nyaa_first], [
                {'site_id': 'btbtla', 'site_name': '综合', 'status': 'success', 'has_more': True},
                {'site_id': 'nyaa', 'site_name': 'Nyaa', 'status': 'success', 'has_more': False},
            ], complete=True)
        first_page['has_more'] = True
        self.push_event(page, 0, 'complete', first_page)
        page.wait_for_function('window.__readerCancelCalls.includes(0)')

        selected = page.locator("[data-resource-result-id='btbtla-page-1'] .discovery-resource-select")
        selected.check()
        page.locator("[data-resource-site-filter='btbtla']").click()
        self.assertTrue(page.locator("[data-resource-site-filter='btbtla']").get_attribute('aria-pressed') == 'true')
        self.assertFalse(page.locator("[data-resource-result-id='nyaa-page-1']").is_visible())

        page.locator('.discovery-resource-load-more').click()
        page.wait_for_function('window.__resourceSearchRequests.length === 2')
        next_request = page.evaluate('JSON.parse(window.__resourceSearchRequests[1].body)')
        self.assertEqual(next_request['page'], 2)
        self.assertEqual(next_request['sites'], ['btbtla'])
        btbtla_early = {
            'result_id': 'btbtla-page-2', 'site_id': 'btbtla', 'site_name': '综合',
            'title': '较早资源', 'download_state': 'ready',
        }
        next_page = self.progress_payload(
            [btbtla_early], [
                {'site_id': 'btbtla', 'site_name': '综合', 'status': 'success', 'has_more': False},
            ], complete=True)
        next_page['has_more'] = False
        self.push_event(page, 1, 'complete', next_page)
        page.wait_for_function('window.__readerCancelCalls.includes(1)')

        self.assertEqual(page.locator("[data-resource-result-id='btbtla-page-1']").count(), 1)
        self.assertTrue(selected.is_checked())
        self.assertTrue(page.locator("[data-resource-site-filter='btbtla']").get_attribute('aria-pressed') == 'true')
        self.assertEqual(page.locator('.discovery-resource-head-hint').inner_text(), '（综合）')
        visible_ids = page.locator('[data-resource-result-id]:visible').evaluate_all(
            "rows => rows.map(row => row.dataset.resourceResultId)")
        self.assertCountEqual(visible_ids, ['btbtla-page-1', 'btbtla-page-2'])
        self.assertEqual(page.locator("[data-resource-result-id='nyaa-page-1']").count(), 1)
        self.assertTrue(page.locator("[data-resource-result-id='nyaa-page-1']").is_hidden())
        self.assertFalse(page.locator('[data-resource-pagination]').is_visible())
        self.assertEqual(page.locator("[data-resource-result-id='btbtla-page-1']").get_attribute('data-resource-result-id'), 'btbtla-page-1')

    def test_repeated_resource_on_next_page_keeps_selection_and_submits_latest_reference_once(self):
        page = self.enterContext(self.open_profile())
        page.evaluate("""() => {
            window.appConfirm = async () => true;
            const fetch = window.fetch;
            window.batchRequests = [];
            window.fetch = (url, options) => {
                if (url !== '/api/indexers/download/batch') return fetch(url, options);
                const request = JSON.parse(options.body);
                window.batchRequests.push(request);
                return Promise.resolve(new Response(JSON.stringify({items: request.result_ids.map(result_id =>
                    ({result_id, ok: true, status: 'submitted', succeeded: ['qb', 'guangya']}))}),
                    {headers: {'Content-Type': 'application/json'}}));
            };
        }""")
        first = {"result_id": "page-one-a", "resource_key": "stable-a", "site_id": "nyaa",
                 "title": "同名候选", "download_state": "ready"}
        statuses = [{"site_id": "nyaa", "site_name": "Nyaa", "status": "success", "has_more": True}]
        self.push_event(page, 0, "complete", self.progress_payload([first], statuses, complete=True))
        selected = page.locator("[data-resource-result-id='page-one-a'] .discovery-resource-select")
        selected.check()
        page.locator(".discovery-resource-load-more").click()
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        fresh = {**first, "result_id": "page-two-a", "seeders": 10}
        other = {**first, "result_id": "page-two-b", "resource_key": "stable-b"}
        statuses[0]["has_more"] = False
        self.push_event(page, 1, "complete", self.progress_payload([fresh, other], statuses, complete=True))
        page.wait_for_function("window.__readerCancelCalls.includes(1)")
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 2)
        self.assertTrue(selected.is_checked())
        page.locator("[data-resource-result-id='page-two-b'] .discovery-resource-select").check()
        page.locator("[data-resource-batch-target='both']").click()
        page.wait_for_function("window.batchRequests.length === 1")
        self.assertEqual(page.evaluate("window.batchRequests"),
                         [{"result_ids": ["page-two-a", "page-two-b"], "target": "both"}])
        page.wait_for_function("document.querySelectorAll('.discovery-resource-select:checked').length === 0", timeout=3000)

    def test_site_retry_resumes_failed_page_and_keeps_other_site_pagination(self):
        page = self.enterContext(self.open_profile())
        load_more = page.locator(".discovery-resource-load-more")
        names = {"btbtla": "综合", "nyaa": "Nyaa"}

        def complete(index, requested_page, *, next_sites=(), done_sites=(), failed_sites=()):
            items, statuses = [], []
            for site_id in (*next_sites, *done_sites, *failed_sites):
                failed = site_id in failed_sites
                has_more = None if failed else site_id in next_sites
                statuses.append({
                    "site_id": site_id, "site_name": names[site_id],
                    "status": "error" if failed else "success",
                    "message": "请求超时" if failed else "", "retryable": failed,
                    "pagination_supported": True, "requested_page": requested_page,
                    "has_more": has_more, "next_page": requested_page + 1 if has_more else None,
                })
                if not failed:
                    items.append({
                        "result_id": f"{site_id}-{requested_page}", "site_id": site_id,
                        "title": f"{names[site_id]} 第 {requested_page} 页", "download_state": "ready",
                    })
            payload = self.progress_payload(items, statuses, complete=True)
            payload.update(page=requested_page, has_more=bool(next_sites))
            self.push_event(page, index, "complete", payload)
            page.wait_for_function("index => window.__readerCancelCalls.includes(index)", arg=index)

        def request(index, trigger, expected):
            trigger.click()
            page.wait_for_function("count => window.__resourceSearchRequests.length === count", arg=index + 1)
            payload = page.evaluate("index => JSON.parse(window.__resourceSearchRequests[index].body)", index)
            self.assertEqual((payload["page"], payload["sites"]), expected)

        complete(0, 1, next_sites=("btbtla", "nyaa"))
        original = page.locator("[data-resource-result-id='btbtla-1'] .discovery-resource-select")
        original.check()
        request(1, load_more, (2, ["btbtla", "nyaa"]))
        complete(1, 2, next_sites=("nyaa",), failed_sites=("btbtla",))
        request(2, load_more, (3, ["nyaa"]))
        complete(2, 3, next_sites=("nyaa",))

        page.locator("[data-resource-site-filter='btbtla']").focus()
        request(3, page.locator("[data-resource-site-retry='btbtla']"), (2, ["btbtla"]))
        complete(3, 2, next_sites=("btbtla",))
        self.assertTrue(original.is_checked())
        page.locator("[data-resource-site-filter='btbtla']").click()
        self.assertTrue(page.locator("[data-resource-result-id='btbtla-2']").is_visible())
        self.assertTrue(page.locator("[data-resource-result-id='nyaa-3']").is_hidden())

        request(4, load_more, (3, ["btbtla"]))
        complete(4, 3, done_sites=("btbtla",))
        request(5, load_more, (4, ["nyaa"]))
        complete(5, 4, done_sites=("nyaa",))
        self.assertTrue(original.is_checked())
        self.assertFalse(load_more.is_visible())
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 7)

    def test_partial_page_retry_keeps_selected_resources_and_recovers_missing_row(self):
        from playwright.sync_api import expect

        page = self.enterContext(self.open_profile())
        site = {"site_id": "btbtla", "status": "success", "has_more": True}
        a = {"result_id": "first-a", "site_id": "btbtla", "resource_key": "known-a",
             "title": "已知资源 A", "download_state": "ready"}
        b = {**a, "result_id": "partial-b", "resource_key": "known-b", "title": "已知资源 B"}
        c = {**a, "result_id": "recovered-c", "resource_key": "known-c", "title": "恢复资源 C"}
        self.push_event(page, 0, "complete", self.progress_payload([a], [site], complete=True))
        first = page.locator("[data-resource-result-id='first-a'] .discovery-resource-select")
        first.check()
        page.locator(".discovery-resource-load-more").click()
        page.wait_for_function("window.__resourceSearchRequests.length === 2")
        partial = {**site, "status": "partial", "has_more": False, "requested_page": 2,
                   "retryable": True, "code": "timeout", "message": "已保留取得的资源，站点响应超时"}
        self.push_event(page, 1, "complete", self.progress_payload([b], [partial], complete=True))
        second = page.locator("[data-resource-result-id='partial-b'] .discovery-resource-select")
        second.check()
        page.locator("[data-resource-site-filter='btbtla']").click()
        page.locator("[data-resource-site-retry='btbtla']").click()
        page.wait_for_function("window.__resourceSearchRequests.length === 3")
        retry = page.evaluate("JSON.parse(window.__resourceSearchRequests[2].body)")
        self.assertEqual((retry["page"], retry["sites"], retry["retry"]), (2, ["btbtla"], True))
        complete = self.progress_payload([dict(b, result_id="fresh-b"), c],
                                         [{**site, "has_more": False}], complete=True)
        self.push_event(page, 2, "complete", complete)
        expect(page.locator("[data-resource-result-id='recovered-c']")).to_be_visible()
        expect(first).to_be_checked()
        expect(second).to_be_checked()
        expect(page.locator("[data-resource-result-id]")).to_have_count(3)

    def test_later_page_keeps_earlier_retry_and_can_continue_after_recovery(self):
        from playwright.sync_api import expect

        page = self.enterContext(self.open_profile())
        load_more = page.locator(".discovery-resource-load-more")
        retry = page.locator("[data-resource-site-retry='btbtla']")

        def complete(index, number, result_id, *, more=False, partial=False):
            item = {"result_id": result_id, "resource_key": result_id, "site_id": "btbtla",
                    "title": result_id, "download_state": "ready"}
            status = {"site_id": "btbtla", "status": "partial" if partial else "success",
                      "message": "详情超时" if partial else "", "retryable": partial,
                      "requested_page": number, "has_more": more, "pagination_supported": True}
            payload = self.progress_payload([item], [status], complete=True)
            self.push_event(page, index, "complete", payload | {"page": number, "has_more": more})
            page.wait_for_function("i => window.__readerCancelCalls.includes(i)", arg=index)

        complete(0, 1, "page-one", more=True, partial=True)
        selected = page.locator("[data-resource-result-id='page-one'] .discovery-resource-select")
        selected.check()
        load_more.click()
        complete(1, 2, "page-two")
        page.locator("[data-resource-site-filter='btbtla']").focus()
        expect(retry).to_be_visible(timeout=1500)
        expect(page.locator("[data-discovery-resource-sites]")).to_contain_text("部分")
        expect(selected).to_be_checked()
        expect(load_more).to_be_hidden()
        retry.click()
        body = page.evaluate("JSON.parse(window.__resourceSearchRequests.at(-1).body)")
        self.assertEqual((body["page"], body["sites"], body["retry"]), (1, ["btbtla"], True))
        complete(2, 1, "page-one", more=True)
        expect(retry).to_have_count(0)
        expect(selected).to_be_checked()
        expect(load_more).to_be_visible()
        load_more.click()
        self.assertEqual(page.evaluate("JSON.parse(window.__resourceSearchRequests.at(-1).body).page"), 2)
        complete(3, 2, "page-two", more=True)
        load_more.click()
        self.assertEqual(page.evaluate("JSON.parse(window.__resourceSearchRequests.at(-1).body).page"), 3)
        complete(4, 3, "restored-overflow")
        expect(page.locator("[data-resource-result-id='restored-overflow']")).to_be_visible()
        expect(load_more).to_be_hidden()
        expect(selected).to_be_checked()

    def test_resort_restores_later_page_selection_and_batches_only_fresh_references(self):
        from playwright.sync_api import expect

        page = self.enterContext(self.open_profile())
        page.evaluate("""() => {
            window.appConfirm = async () => true;
            const fetch = window.fetch;
            window.batchRequests = [];
            window.fetch = (url, options) => {
                if (url !== '/api/indexers/download/batch') return fetch(url, options);
                const request = JSON.parse(options.body);
                window.batchRequests.push(request);
                return Promise.resolve(new Response(JSON.stringify({items: request.result_ids.map(result_id =>
                    ({result_id, ok: true, status: 'submitted', succeeded: ['qb']}))}),
                    {headers: {'Content-Type': 'application/json'}}));
            };
        }""")
        def complete(index, number, result_id, key, *, more=False, extra=()):
            item = {"result_id": result_id, "resource_key": key, "site_id": "btbtla",
                    "title": key, "download_state": "ready"}
            status = {"site_id": "btbtla", "status": "success", "requested_page": number,
                      "has_more": more, "pagination_supported": True}
            payload = self.progress_payload([item, *extra], [status], complete=True)
            self.push_event(page, index, "complete", payload | {"page": number, "has_more": more})
            page.wait_for_function("i => window.__readerCancelCalls.includes(i)", arg=index)

        def checkbox(result_id):
            return page.locator(f"[data-resource-result-id='{result_id}'] .discovery-resource-select")

        load_more = page.locator(".discovery-resource-load-more")
        summary = page.locator("[data-resource-batch-summary]")
        batch = page.locator("[data-resource-batch-target='qb']")
        complete(0, 1, "old-one", "one", more=True)
        checkbox("old-one").check()
        load_more.click()
        missing = {"result_id": "old-missing", "resource_key": "missing", "site_id": "btbtla",
                   "title": "待核对资源", "download_state": "ready"}
        complete(1, 2, "old-two", "two", extra=[missing])
        checkbox("old-two").check()
        checkbox("old-missing").check()
        page.locator("[data-resource-sort]").select_option("size_desc")
        complete(2, 1, "new-one", "one", more=True)
        expect(checkbox("new-one")).to_be_checked()
        expect(summary).to_contain_text("待重新核对 2 条", timeout=1500)
        expect(batch).to_be_disabled()
        load_more.click()
        complete(3, 2, "new-two", "two")
        expect(checkbox("new-two")).to_be_checked(timeout=1500)
        expect(summary).to_contain_text("本轮未找到 1 条")
        expect(batch).to_be_disabled()
        page.get_by_role("button", name="清除待核对").click()
        expect(summary).to_contain_text("已选 2 条")
        batch.click()
        page.wait_for_function("window.batchRequests.length === 1")
        self.assertEqual(page.evaluate("window.batchRequests"),
                         [{"result_ids": ["new-one", "new-two"], "target": "qb"}])

    def test_resort_keeps_source_with_same_hash_and_freezes_batch_confirmation(self):
        from playwright.sync_api import expect

        page = self.enterContext(self.open_profile())
        page.evaluate("""() => {
            const fetch = window.fetch;
            window.batchRequests = [];
            window.appConfirm = async options => {
                window.batchConfirmation = [options.title, options.message];
                return true;
            };
            window.fetch = (url, options) => {
                if (url !== '/api/indexers/download/batch') return fetch(url, options);
                window.batchRequests.push(JSON.parse(options.body));
                return Promise.resolve(new Response('{"items":[]}', {headers: {'Content-Type': 'application/json'}}));
            };
        }""")

        def complete(index, page_number, site, result_id, title, *, more=False):
            resource = {"result_id": result_id, "resource_key": "same-hash", "site_id": site,
                        "title": title, "download_state": "ready"}
            status = {"site_id": "nyaa", "status": "success", "requested_page": page_number,
                      "has_more": more, "pagination_supported": True}
            payload = self.progress_payload([resource], [status], complete=True)
            self.push_event(page, index, "complete", payload | {"page": page_number, "has_more": more})
            page.wait_for_function("i => window.__readerCancelCalls.includes(i)", arg=index)

        complete(0, 1, "nyaa", "original", "第一来源", more=True)
        page.locator("[data-resource-site-filter='nyaa']").click()
        page.get_by_role("checkbox", name="选择资源 第一来源").check()
        page.locator("[data-resource-sort]").select_option("size_asc")
        complete(1, 1, "mikan", "mirror", "同一资源的另一来源", more=True)
        target = page.locator("[data-resource-batch-target='qb']")
        expect(page.locator("[data-resource-batch-summary]")).to_contain_text("待重新核对 1 条")
        expect(target).to_be_disabled()
        page.locator(".discovery-resource-load-more").click()
        complete(2, 2, "nyaa", "restored", "第一来源")
        expect(page.get_by_role("checkbox", name="选择资源 第一来源")).to_be_checked()
        expect(target).to_be_enabled()
        target.click()
        page.wait_for_function("window.batchRequests.length === 1")
        self.assertEqual(page.evaluate("window.batchConfirmation"), ["提交 1 条资源？", "目标：qBittorrent\nNyaa · 第一来源"])
        self.assertEqual(page.evaluate("window.batchRequests"), [{"result_ids": ["restored"], "target": "qb"}])

    def test_json_response_remains_a_single_complete_snapshot(self):
        payload = {
            "items": [{"result_id": "json-result", "site_id": "alpha", "site_name": "Alpha", "title": "JSON 兼容结果"}],
            "site_statuses": [{"site_id": "alpha", "site_name": "Alpha", "status": "success"}],
        }
        page = self.enterContext(self.open_profile(json_payload=payload))
        page.locator("[data-resource-result-id='json-result']").wait_for()
        summary = page.locator(".discovery-resource-site-status[aria-live='polite']")
        self.assertIn("搜索完成", summary.inner_text())
        self.assertTrue(summary.evaluate("el => el.classList.contains('is-success')"))
        self.assertEqual(page.locator("[data-resource-result-id]").count(), 1)


if __name__ == "__main__":
    unittest.main()
