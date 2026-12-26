"""光鸭目录/文件操作菜单的真实浏览器行为回归测试。"""
from __future__ import annotations

import shutil
import textwrap
import unittest
from pathlib import Path
from typing import TypedDict

from jinja2 import Environment, FileSystemLoader, nodes

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - 由显式 system python3 门禁执行
    sync_playwright = None


ROOT = Path(__file__).resolve().parents[1]
APP_SOURCE = (ROOT / "app/static/js/app.js").read_text("utf-8")
APP_MODAL_SCRIPT = APP_SOURCE[
    APP_SOURCE.index("    const modalStack = [];"):
    APP_SOURCE.index("\n\n    const confirmModal")
]
POSITION_SCRIPT = (ROOT / "app/static/js/media-scrape-position.js").read_text("utf-8")
SCRIPT = (ROOT / "app/static/js/guangya-directory-scrape.js").read_text("utf-8")
MAIN_STYLES = (ROOT / "app/static/css/main.css").read_text("utf-8")
STYLES = (ROOT / "app/static/css/guangya-directory-scrape.css").read_text("utf-8")
HARNESS = textwrap.dedent(
    """
    <!doctype html>
    <meta charset="utf-8">
    <style>
        * { box-sizing: border-box; }
        body { margin: 0; }
        .content { transform: translateY(10px); }
        #gyDirectoryContextMenu {
            position: fixed;
            width: 120px;
            padding: 0;
            border: 0;
        }
        #gyDirectoryContextMenu[hidden],
        #gyDirectoryContextMenu button[hidden],
        #gyScrapeModal[hidden] {
            display: none;
        }
        #gyDirectoryContextMenu button {
            display: block;
            width: 120px;
            height: 20px;
            min-height: 20px;
            margin: 0;
            padding: 0;
            border: 0;
        }
        .test-action {
            position: fixed;
            width: 20px;
            height: 20px;
            margin: 0;
            padding: 0;
            border: 0;
        }
    </style>
    <main class="content">
        <div id="gyDirectoryContextMenu" role="menu" hidden>
            <button type="button" role="menuitem" data-scrape-action="manual">manual</button>
            <button type="button" role="menuitem" data-scrape-action="auto">auto</button>
            <button type="button" role="menuitem" data-browser-action="delete-item" hidden>delete</button>
        </div>
        __SCRAPE_MODAL__
    </main>
    """
)


class _BoundRow(TypedDict):
    row: str
    action: str
    index: int


@unittest.skipIf(sync_playwright is None, "system Python 未安装 Playwright")
class GuangYaDirectoryScrapeBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = Environment(loader=FileSystemLoader(str(ROOT / "app/templates")), autoescape=True)
        template = env.parse((ROOT / "app/templates/guangya.html").read_text("utf-8"))
        assignment = next(node for node in template.find_all(nodes.Assign)
                          if getattr(node.target, "name", "") == "media_scrape")
        assert isinstance(assignment.node, nodes.Expr)
        cls.modal_markup = env.get_template("_media_scrape_modal.html").render(
            media_scrape=assignment.node.as_const(),
        )
        cls.browser_path = next(
            (
                path
                for path in (
                    shutil.which("google-chrome"),
                    shutil.which("google-chrome-stable"),
                    shutil.which("chromium"),
                    shutil.which("chromium-browser"),
                )
                if path
            ),
            None,
        )
        if not cls.browser_path:
            raise unittest.SkipTest("未找到可用的本机 Chrome/Chromium")
        assert sync_playwright is not None
        cls.playwright = sync_playwright().start()
        try:
            cls.browser = cls.playwright.chromium.launch(
                headless=True,
                executable_path=cls.browser_path,
                args=["--no-sandbox"],
            )
        except Exception as exc:
            cls.playwright.stop()
            raise unittest.SkipTest(f"无法启动本机浏览器: {exc}") from exc

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()
        super().tearDownClass()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 1280, "height": 900})
        self.page_errors: list[str] = []
        self.page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        self._load_harness()

    def _load_harness(self):
        self.page.set_content(HARNESS.replace("__SCRAPE_MODAL__", self.modal_markup))
        self.page.add_style_tag(content=MAIN_STYLES)
        self.page.add_style_tag(content=STYLES)
        self.page.evaluate(
            """
            () => {
                const values = {left: 40, top: 30, width: 400, height: 300};
                const viewport = window.visualViewport;
                Object.defineProperties(viewport, {
                    offsetLeft: {configurable: true, get: () => values.left},
                    offsetTop: {configurable: true, get: () => values.top},
                    width: {configurable: true, get: () => values.width},
                    height: {configurable: true, get: () => values.height},
                });
                window.__viewportValues = values;
                window.__rows = [];
                window.__requests = [];
                window.renderLucideIcons = () => {};
                window.appAlert = async () => true;
                window.appConfirm = async () => false;
                window.fetch = async (path, options = {}) => {
                    const body = options.body ? JSON.parse(options.body) : null;
                    window.__requests.push({path, body});
                    if (path.endsWith('/inspect')) {
                        return {
                            ok: true,
                            json: async () => ({
                                inspection_id: 'inspection-1',
                                directory: {id: 'parent-a', name: '媒体'},
                                suggested_query: 'The Ghost in the Shell',
                                media_type: 'tv',
                                season: 1,
                                episode: 3,
                                season_inferred: true,
                                counts: {video: 1, subtitle: 0, metadata: 0},
                                ...(window.__inspection || {}),
                                archive_target: {id: 'archive', name: '媒体库'},
                            }),
                        };
                    }
                    if (path.endsWith('/search')) {
                        return {
                            ok: true,
                            json: async () => ({candidates: window.__candidates || [{
                                tmdb_id: '255358',
                                media_type: 'tv',
                                title: '攻壳机动队',
                                score: 0.95,
                            }]}),
                        };
                    }
                    if (path.endsWith('/preview')) {
                        return {
                            ok: true,
                            json: async () => ({
                                preview_id: 'preview-1',
                                plans: [],
                                archive_target: {id: 'archive', name: '媒体库'},
                                ...(window.__preview || {}),
                            }),
                        };
                    }
                    return {ok: true, json: async () => ({})};
                };
                window.__bindItem = ({isDirectory, isVideo = false, left, top}) => {
                    const index = window.__rows.length;
                    const row = document.createElement('div');
                    row.id = `row-${index}`;
                    const action = document.createElement('button');
                    action.id = `action-${index}`;
                    action.className = 'test-action';
                    action.style.left = `${left}px`;
                    action.style.top = `${top}px`;
                    action.setAttribute('aria-expanded', 'false');
                    let falseWrites = 0;
                    const setAttribute = action.setAttribute.bind(action);
                    action.setAttribute = (name, value) => {
                        if (name === 'aria-expanded' && value === 'false') falseWrites += 1;
                        return setAttribute(name, value);
                    };
                    row.appendChild(action);
                    document.body.appendChild(row);
                    const item = {
                        file_id: `item-${index}`,
                        name: `item-${index}`,
                        is_dir: isDirectory,
                        is_video: isVideo,
                    };
                    window.GuangYaDirectoryScrapeUI.bindMediaRow(row, item, action);
                    const record = {
                        row,
                        action,
                        falseWrites: () => falseWrites,
                    };
                    window.__rows.push(record);
                    return {row: `#${row.id}`, action: `#${action.id}`, index};
                };
            }
            """
        )
        self.page.add_script_tag(content=APP_MODAL_SCRIPT)
        self.page.add_script_tag(content=POSITION_SCRIPT)
        self.page.add_script_tag(content=SCRIPT)
        self.assertEqual(self.page_errors, [])

    def tearDown(self):
        self.page.close()

    def _bind(
        self,
        *,
        is_directory: bool,
        left: int,
        top: int,
        is_video: bool = False,
    ) -> _BoundRow:
        return self.page.evaluate(
            "options => window.__bindItem(options)",
            {
                "isDirectory": is_directory,
                "isVideo": is_video,
                "left": left,
                "top": top,
            },
        )

    def _menu_position(self) -> tuple[float, float]:
        position = self.page.evaluate(
            """
            () => {
                const menu = document.getElementById('gyDirectoryContextMenu');
                return {left: parseFloat(menu.style.left), top: parseFloat(menu.style.top)};
            }
            """
        )
        return position["left"], position["top"]

    def _open_button(self, binding: _BoundRow) -> None:
        self.page.eval_on_selector(binding["action"], "element => element.click()")

    def _open_context(self, binding: _BoundRow, *, x: int, y: int) -> None:
        self.page.eval_on_selector(
            binding["row"],
            """
            (element, point) => element.dispatchEvent(new MouseEvent('contextmenu', {
                bubbles: true,
                cancelable: true,
                clientX: point.x,
                clientY: point.y,
            }))
            """,
            {"x": x, "y": y},
        )

    def _close_menu(self) -> None:
        self.page.evaluate("window.GuangYaDirectoryScrapeUI.closeMenu()")

    def _open_manual_directory(self) -> None:
        binding = self._bind(is_directory=True, left=120, top=100)
        self.page.locator(binding["action"]).click()
        self.page.locator('[data-scrape-action="manual"]').click()
        self.page.locator('.gy-scrape-candidate').first.wait_for()

    def _hold_scrape_replies(self, endpoint: str) -> None:
        self.page.evaluate(
            """
            endpoint => {
                const fetch = window.fetch;
                window.__heldReplies ||= {};
                window.__heldReplies[endpoint] = [];
                window.fetch = async (path, options = {}) => {
                    if (!path.endsWith(endpoint)) return fetch(path, options);
                    window.__requests.push({path, body: JSON.parse(options.body)});
                    let deliver;
                    const body = new Promise(resolve => { deliver = resolve; });
                    const response = {ok: true, json: () => body};
                    // 故意在 abort 后仍交付，覆盖已读取响应无法撤回的竞态。
                    window.__heldReplies[endpoint].push({
                        signal: options.signal,
                        reply: ({ok, data}) => { response.ok = ok; deliver(data); },
                    });
                    return response;
                };
            }
            """,
            endpoint,
        )

    def _reply_scrape(self, endpoint: str, index: int, *, ok: bool = True, **data) -> None:
        self.page.evaluate(
            """({endpoint, index, ok, data}) =>
                window.__heldReplies[endpoint][index].reply({ok, data})""",
            {"endpoint": endpoint, "index": index, "ok": ok, "data": data},
        )

    def _assert_preview_idle(self) -> None:
        self.assertEqual(self.page.locator('#gyScrapeDetail').get_attribute('aria-busy'), 'false')
        self.assertEqual(self.page.locator('#gyScrapeDetail .is-spinning').count(), 0)
        self.assertNotIn('正在核对文件与归档目标', self.page.locator('#gyScrapeDetail').inner_text())
        self.assertEqual(self.page_errors, [])

    def test_preview_failure_stops_loading_and_same_candidate_can_retry(self):
        self._hold_scrape_replies('/preview')
        self._open_manual_directory()
        candidate = self.page.locator('.gy-scrape-candidate').first
        # 列表操作按钮即使恰好位于候选下方，也不能盖住弹窗。
        self.assertTrue(candidate.evaluate("""node => {
            const box = node.getBoundingClientRect();
            const x = box.x + box.width / 2;
            const y = box.y + box.height / 2;
            const action = document.querySelector('.test-action');
            action.style.left = `${x - 10}px`;
            action.style.top = `${y - 10}px`;
            return node.contains(document.elementFromPoint(x, y));
        }"""))
        candidate.click()
        self.assertEqual(self.page.locator('#gyScrapeDetail').get_attribute('aria-busy'), 'true')
        self.assertEqual(self.page.locator('#gyScrapeDetail .is-spinning').count(), 1)
        self.assertTrue(self.page.locator('#gyScrapeRunBtn').is_disabled())

        self._reply_scrape('/preview', 0, ok=False, error='无法确认归档目标，请重试')
        self.page.wait_for_function("document.getElementById('gyScrapeStatus').textContent === '预览失败'")
        self._assert_preview_idle()
        self.assertIn('无法确认归档目标，请重试', self.page.locator('#gyScrapeDetail').inner_text())
        self.assertEqual(candidate.get_attribute('aria-pressed'), 'true')
        self.assertTrue(self.page.locator('#gyScrapeRunBtn').is_disabled())

        candidate.click()
        self.assertEqual(self.page.locator('#gyScrapeDetail').get_attribute('aria-busy'), 'true')
        self._reply_scrape('/preview', 1, preview_id='retry-preview', plans=[{
            'file_id': 'video-1', 'original_name': '原始视频.mkv',
            'new_name': '攻壳机动队.S01E01.mkv', 'target_path': '攻壳机动队/Season 01',
            'action': 'move', 'season': 1, 'episode': 1,
        }])
        self.page.wait_for_function("document.getElementById('gyScrapeStatus').textContent === '预览完成 · 1 项'")
        self._assert_preview_idle()
        self.assertFalse(self.page.locator('#gyScrapeRunBtn').is_disabled())
        self.assertEqual(self.page.locator('.gy-scrape-map-row').count(), 1)

    def test_candidate_meta_appears_once_and_original_title_only_when_distinct(self):
        self.page.evaluate("""() => { window.__candidates = [
            {tmdb_id: '1', media_type: 'movie', title: '嗜血破晓', original_title: 'Daybreakers', year: 2010},
            {tmdb_id: '2', media_type: 'tv', title: 'Daybreakers', original_title: 'Daybreakers', year: 2019},
            {tmdb_id: '3', media_type: 'movie', title: '破晓时分'},
        ]; }""")
        self._open_manual_directory()
        lines = self.page.locator('.gy-scrape-candidate-copy').evaluate_all(
            "nodes => nodes.map(node => [...node.children].map(child => child.textContent))"
        )
        self.assertEqual(lines, [
            ['嗜血破晓', 'Daybreakers', '电影 · 2010 · TMDB 1'],
            ['Daybreakers', '剧集 · 2019 · TMDB 2'],
            ['破晓时分', '电影 · 年份未知 · TMDB 3'],
        ])

    def test_switching_candidates_keeps_current_loading_when_old_preview_fails(self):
        self.page.evaluate("""() => { window.__candidates = [
            {tmdb_id: '1', media_type: 'tv', title: '候选甲'},
            {tmdb_id: '2', media_type: 'tv', title: '候选乙'},
        ]; }""")
        self._hold_scrape_replies('/preview')
        self._open_manual_directory()
        self.page.locator('.gy-scrape-candidate').nth(0).click()
        self.page.locator('.gy-scrape-candidate').nth(1).click()
        self.assertTrue(self.page.evaluate("window.__heldReplies['/preview'][0].signal.aborted"))
        self._reply_scrape('/preview', 0, ok=False, error='旧候选失败')
        self.assertEqual(self.page.locator('#gyScrapeStatus').inner_text(), '正在生成预览')
        self.assertEqual(self.page.locator('#gyScrapeDetail').get_attribute('aria-busy'), 'true')
        self.assertEqual(self.page.locator('#gyScrapeDetail .is-spinning').count(), 1)
        self.assertIn('候选乙', self.page.locator('#gyScrapeDetail').inner_text())
        self._reply_scrape('/preview', 1, preview_id='second-preview', plans=[])
        self.page.wait_for_function("document.getElementById('gyScrapeStatus').textContent === '预览完成 · 0 项'")
        self._assert_preview_idle()
        self.assertFalse(self.page.locator('#gyScrapeRunBtn').is_disabled())

    def test_editing_conditions_stops_preview_and_ignores_late_success(self):
        self._hold_scrape_replies('/preview')
        self._open_manual_directory()
        self.page.locator('.gy-scrape-candidate').first.click()
        self.page.locator('#gyScrapeQuery').fill('新的搜索条件')
        self._assert_preview_idle()
        self.assertTrue(self.page.evaluate("window.__heldReplies['/preview'][0].signal.aborted"))
        self._reply_scrape('/preview', 0, preview_id='obsolete-preview', plans=[])
        self.assertEqual(self.page.locator('#gyScrapeStatus').inner_text(), '搜索条件已更新')
        self.assertTrue(self.page.locator('#gyScrapeRunBtn').is_disabled())
        self._assert_preview_idle()

    def test_search_failure_stops_preview_and_search_retry_recovers(self):
        self._hold_scrape_replies('/preview')
        self._open_manual_directory()
        self.page.locator('.gy-scrape-candidate').first.click()
        self._hold_scrape_replies('/search')
        self.page.locator('#gyScrapeSearchBtn').click()
        self._assert_preview_idle()
        self._reply_scrape('/search', 0, ok=False, error='搜索服务暂时不可用')
        self.page.wait_for_function("!document.getElementById('gyScrapeSearchBtn').disabled")
        self.assertEqual(self.page.locator('#gyScrapeStatus').inner_text(), '搜索失败')
        self.assertIn('搜索服务暂时不可用', self.page.locator('#gyScrapeDetail').inner_text())
        self.assertNotIn('is-loading', self.page.locator('#gyScrapeCandidates').get_attribute('class') or '')
        self._reply_scrape('/preview', 0, preview_id='obsolete-preview', plans=[])
        self.assertEqual(self.page.locator('#gyScrapeStatus').inner_text(), '搜索失败')
        self.assertTrue(self.page.locator('#gyScrapeRunBtn').is_disabled())

        self.page.locator('#gyScrapeSearchBtn').click()
        self._reply_scrape('/search', 1, candidates=[{
            'tmdb_id': '3', 'media_type': 'movie', 'title': '重试候选',
        }])
        self.page.wait_for_function("document.getElementById('gyScrapeStatus').textContent === '请选择候选'")
        self.page.locator('.gy-scrape-candidate').click()
        self._reply_scrape('/preview', 1, preview_id='retry-preview', plans=[])
        self.page.wait_for_function("document.getElementById('gyScrapeStatus').textContent === '预览完成 · 0 项'")
        self._assert_preview_idle()
        self.assertFalse(self.page.locator('#gyScrapeRunBtn').is_disabled())

    def test_search_cleanup_survives_selecting_candidate_during_search(self):
        self._hold_scrape_replies('/preview')
        self._open_manual_directory()
        self._hold_scrape_replies('/search')
        self.page.locator('#gyScrapeSearchBtn').click()
        self.page.locator('.gy-scrape-candidate').first.click()
        self._reply_scrape('/preview', 0, preview_id='current-preview', plans=[])
        self.page.wait_for_function("document.getElementById('gyScrapeStatus').textContent === '预览完成 · 0 项'")
        self._reply_scrape('/search', 0, ok=False, error='旧搜索失败')
        self.assertFalse(self.page.locator('#gyScrapeSearchBtn').is_disabled())
        self.assertNotIn('is-loading', self.page.locator('#gyScrapeCandidates').get_attribute('class') or '')
        self.assertEqual(self.page.locator('#gyScrapeStatus').inner_text(), '预览完成 · 0 项')
        self._assert_preview_idle()

    def test_replacing_inflight_search_restores_current_mode_label(self):
        self.page.route("**/*", lambda route: route.fulfill(body="", content_type="text/html"))
        for nsfw_only, label in ((False, '搜索'), (True, '识别番号')):
            with self.subTest(nsfw_only=nsfw_only):
                self.page.goto("http://mediaflux.test/scrape")
                self._load_harness()
                self.page.evaluate("nsfwOnly => { window.__inspection = {nsfw_only: nsfwOnly}; }", nsfw_only)
                self._open_manual_directory()
                self._hold_scrape_replies('/search')
                query = self.page.locator('#gyScrapeQuery')
                button = self.page.locator('#gyScrapeSearchBtn')
                self.assertEqual(button.inner_text().strip(), label)

                query.fill('旧查询')
                query.press('Enter')
                self.page.wait_for_function("window.__heldReplies['/search'].length === 1")
                query.fill('新查询')
                query.press('Enter')
                self.page.wait_for_function("window.__heldReplies['/search'].length === 2")
                self.assertTrue(self.page.evaluate("window.__heldReplies['/search'][0].signal.aborted"))
                self.assertTrue(button.is_disabled())
                self.assertEqual(button.inner_text().strip(), '搜索中')

                self._reply_scrape('/search', 1, candidates=[{
                    'tmdb_id': '2', 'media_type': 'movie', 'title': '新查询候选',
                }])
                self.page.wait_for_function("!document.getElementById('gyScrapeSearchBtn').disabled")
                self._reply_scrape('/search', 0, candidates=[{
                    'tmdb_id': '1', 'media_type': 'movie', 'title': '旧查询候选',
                }])
                candidates = self.page.locator('.gy-scrape-candidate')
                self.assertEqual(candidates.count(), 1)
                self.assertIn('新查询候选', candidates.inner_text())
                self.assertEqual(self.page.locator('#gyScrapeStatus').inner_text(), '请选择候选')
                self.assertEqual(button.inner_text().strip(), label)
                self.assertEqual(self.page_errors, [])

    def test_close_stops_preview_and_late_reply_cannot_change_reopened_dialog(self):
        self._hold_scrape_replies('/preview')
        self._open_manual_directory()
        self.page.locator('.gy-scrape-candidate').first.click()
        self.page.locator('#gyScrapeCloseBtn').click()
        self.assertTrue(self.page.locator('#gyScrapeModal').is_hidden())
        self._assert_preview_idle()
        self.assertTrue(self.page.locator('#gyScrapeRunBtn').is_disabled())

        self._open_manual_directory()
        self._assert_preview_idle()
        self.page.locator('.gy-scrape-candidate').first.click()
        self._reply_scrape('/preview', 0, ok=False, error='已关闭预览的旧错误')
        self.assertEqual(self.page.locator('#gyScrapeStatus').inner_text(), '正在生成预览')
        self.assertEqual(self.page.locator('#gyScrapeDetail').get_attribute('aria-busy'), 'true')
        self._reply_scrape('/preview', 1, preview_id='reopened-preview', plans=[])
        self.page.wait_for_function("document.getElementById('gyScrapeStatus').textContent === '预览完成 · 0 项'")
        self._assert_preview_idle()

    def test_button_and_context_anchors_use_visual_viewport_offsets(self):
        binding = self._bind(is_directory=True, left=300, top=80)

        self._open_button(binding)
        self.assertEqual(self._menu_position(), (200, 106))

        self._close_menu()
        self._open_context(binding, x=100, y=100)
        self.assertEqual(self._menu_position(), (100, 100))

    def test_menu_flips_and_clamps_to_eight_pixel_visual_viewport_margin(self):
        binding = self._bind(is_directory=True, left=418, top=300)

        self._open_button(binding)
        self.assertEqual(self._menu_position(), (312, 234))

        self._close_menu()
        self._open_context(binding, x=438, y=328)
        self.assertEqual(self._menu_position(), (312, 262))

        self._close_menu()
        self._open_context(binding, x=42, y=32)
        self.assertEqual(self._menu_position(), (48, 38))

    def test_menu_rules_match_for_action_button_and_context_menu(self):
        cases = (
            (True, False, ["manual", "auto", "delete-item"], "manual"),
            (False, True, ["manual", "auto", "delete-item"], "manual"),
            (False, False, ["delete-item"], "delete-item"),
        )
        for case_index, (is_directory, is_video, actions, focused) in enumerate(cases):
            binding = self._bind(
                is_directory=is_directory,
                is_video=is_video,
                left=200,
                top=80 + case_index * 40,
            )
            for opener in ("button", "context"):
                with self.subTest(
                    is_directory=is_directory,
                    is_video=is_video,
                    opener=opener,
                ):
                    if opener == "button":
                        self._open_button(binding)
                    else:
                        self._open_context(binding, x=220, y=100 + case_index * 40)
                    state = self.page.evaluate(
                        """
                        () => ({
                            actions: [...document.querySelectorAll(
                                '#gyDirectoryContextMenu [role="menuitem"]:not([hidden])'
                            )].map(button => (
                                button.dataset.scrapeAction || button.dataset.browserAction
                            )),
                            focused: document.activeElement.dataset.scrapeAction
                                || document.activeElement.dataset.browserAction,
                        })
                        """
                    )
                    self.assertEqual(
                        state,
                        {"actions": actions, "focused": focused},
                    )
                    self._close_menu()

    def test_inspect_payload_uses_exactly_one_scope_key(self):
        directory = self._bind(is_directory=True, left=200, top=80)
        self._open_button(directory)
        self.page.evaluate(
            "() => document.querySelector('[data-scrape-action=\"manual\"]').click()"
        )
        self.page.wait_for_function(
            "() => window.__requests.some(request => request.path.endsWith('/inspect'))"
        )
        directory_request = self.page.evaluate(
            "() => window.__requests.find(request => request.path.endsWith('/inspect'))"
        )
        self.assertEqual(directory_request["body"], {"directory_id": "item-0"})

        self.page.evaluate(
            """
            () => {
                document.getElementById('gyScrapeModal').hidden = true;
                window.__requests = [];
            }
            """
        )
        video = self._bind(
            is_directory=False,
            is_video=True,
            left=200,
            top=120,
        )
        self._open_context(video, x=220, y=140)
        self.page.evaluate(
            "() => document.querySelector('[data-scrape-action=\"manual\"]').click()"
        )
        self.page.wait_for_function(
            "() => window.__requests.some(request => request.path.endsWith('/inspect'))"
        )
        file_request = self.page.evaluate(
            "() => window.__requests.find(request => request.path.endsWith('/inspect'))"
        )
        self.assertEqual(file_request["body"], {"file_id": "item-1"})
        self.assertEqual(self.page_errors, [])

    def test_episode_fields_support_file_episode_and_directory_season_override(self):
        video = self._bind(is_directory=False, is_video=True, left=200, top=120)
        self._open_button(video)
        self.page.evaluate(
            "() => document.querySelector('[data-scrape-action=\"manual\"]').click()"
        )
        self.page.wait_for_function("() => !document.getElementById('gyScrapeModal').hidden")

        file_state = self.page.evaluate(
            """
            () => ({
                query: document.getElementById('gyScrapeQuery').value,
                mediaType: document.getElementById('gyScrapeType').value,
                hidden: document.getElementById('gyScrapeEpisodeFields').hidden,
                season: document.getElementById('gyScrapeSeason').value,
                episode: document.getElementById('gyScrapeEpisode').value,
            })
            """
        )
        self.assertEqual(file_state, {
            "query": "The Ghost in the Shell",
            "mediaType": "tv",
            "hidden": False,
            "season": "1",
            "episode": "3",
        })

        self.page.fill('#gyScrapeSeason', '0')
        self.page.locator('.gy-scrape-candidate').first.click()
        self.page.wait_for_function(
            "() => window.__requests.some(request => request.path.endsWith('/preview'))"
        )
        preview_request = self.page.evaluate(
            "() => window.__requests.find(request => request.path.endsWith('/preview'))"
        )
        self.assertEqual(preview_request["body"]["season"], 0)
        self.assertEqual(preview_request["body"]["episode"], 3)

        self.page.select_option('#gyScrapeType', 'movie')
        self.assertTrue(
            self.page.evaluate("() => document.getElementById('gyScrapeEpisodeFields').hidden")
        )

        self.page.evaluate(
            """
            () => {
                document.getElementById('gyScrapeModal').hidden = true;
                window.__requests = [];
                window.__inspection = {
                    suggested_query: 'Arifureta Shokugyou de Sekai Saikyou',
                    media_type: 'tv',
                    season: 2,
                    episode: null,
                    season_inferred: false,
                    counts: {video: 13, subtitle: 0, metadata: 0},
                };
            }
            """
        )
        directory = self._bind(is_directory=True, left=200, top=160)
        self._open_button(directory)
        self.page.evaluate(
            "() => document.querySelector('[data-scrape-action=\"manual\"]').click()"
        )
        self.page.wait_for_function("() => !document.getElementById('gyScrapeModal').hidden")
        directory_state = self.page.evaluate(
            """
            () => ({
                hidden: document.getElementById('gyScrapeEpisodeFields').hidden,
                seasonHidden: document.getElementById('gyScrapeSeasonField').hidden,
                episodeHidden: document.getElementById('gyScrapeEpisodeField').hidden,
                season: document.getElementById('gyScrapeSeason').value,
            })
            """
        )
        self.assertEqual(directory_state, {
            "hidden": False,
            "seasonHidden": False,
            "episodeHidden": True,
            "season": "2",
        })
        self.page.locator('.gy-scrape-candidate').first.click()
        self.page.wait_for_function(
            "() => window.__requests.some(request => request.path.endsWith('/preview'))"
        )
        directory_preview = self.page.evaluate(
            "() => window.__requests.find(request => request.path.endsWith('/preview'))"
        )
        self.assertEqual(directory_preview["body"]["season"], 2)
        self.assertNotIn("episode", directory_preview["body"])
        self.assertEqual(self.page_errors, [])

    def test_season_only_inspection_does_not_send_partial_episode_override(self):
        self.page.evaluate(
            """
            () => {
                window.__inspection = {
                    suggested_query: 'The Ghost in the Shell',
                    media_type: 'tv',
                    season: 1,
                    episode: null,
                    season_inferred: false,
                };
            }
            """
        )
        video = self._bind(is_directory=False, is_video=True, left=200, top=120)
        self._open_button(video)
        self.page.evaluate(
            "() => document.querySelector('[data-scrape-action=\"manual\"]').click()"
        )
        self.page.wait_for_function("() => !document.getElementById('gyScrapeModal').hidden")
        self.page.locator('.gy-scrape-candidate').first.click()
        self.page.wait_for_function(
            "() => window.__requests.some(request => request.path.endsWith('/preview'))"
        )
        preview_request = self.page.evaluate(
            "() => window.__requests.find(request => request.path.endsWith('/preview'))"
        )
        self.assertNotIn("season", preview_request["body"])
        self.assertNotIn("episode", preview_request["body"])
        self.assertEqual(self.page_errors, [])

    def test_pending_video_is_visible_and_never_hidden_in_archive_summary(self):
        self.page.evaluate(
            """
            () => {
                window.__inspection = {
                    counts: {video: 12, video_total: 13, pending_video: 1, subtitle: 0, metadata: 0},
                    pending_videos: [{
                        file_id: 'unknown',
                        name: 'x.mp4',
                        relative_dir: '',
                        reason: '无法从文件名确认媒体归属，已保留在源目录',
                    }],
                };
                window.__preview = {
                    plans: [{file_id: 'e1', action: 'move', new_name: 'Example.Show.S01E01.mkv'}],
                    pending_videos: window.__inspection.pending_videos,
                };
            }
            """
        )
        directory = self._bind(is_directory=True, left=200, top=120)
        self._open_button(directory)
        self.page.evaluate(
            '() => document.querySelector(\'[data-scrape-action="manual"]\').click()'
        )
        self.page.wait_for_function("() => !document.getElementById('gyScrapeModal').hidden")

        self.assertEqual(
            self.page.locator('#gyScrapeInspectionSummary').text_content(),
            '12 可刮削 · 1 待确认',
        )
        text_content = self.page.locator('#gyScrapeInspectionHint').text_content()
        assert text_content is not None
        self.assertIn('不会移动', text_content)
        self.page.wait_for_selector('.gy-scrape-candidate')
        self.page.locator('.gy-scrape-candidate').click()
        self.page.wait_for_function(
            "() => document.getElementById('gyScrapePlanSummary').textContent.includes('1 个待确认不移动')"
        )
        text_content = self.page.locator('#gyScrapeDetail').text_content()
        assert text_content is not None
        self.assertIn('x.mp4（不会移动）', text_content)
        self.assertEqual(self.page_errors, [])

    def test_naming_preview_renders_every_plan_without_more_placeholder(self):
        self.page.evaluate(
            """
            () => {
                window.__inspection = {
                    counts: {video: 12, subtitle: 1, metadata: 0},
                    pending_videos: [{
                        file_id: 'pending', name: 'x.mp4', relative_dir: '',
                        reason: '无法确认媒体归属',
                    }],
                };
                window.__preview = {
                    plans: Array.from({length: 12}, (_, index) => ({
                        file_id: `e${index + 1}`,
                        action: 'move',
                        new_name: `Example.Show.S01E${String(index + 1).padStart(2, '0')}.mkv`,
                        target_path: '剧集/Example Show/Season 1',
                    })),
                    companion_plans: [{
                        file_id: 'subtitle', role: 'subtitle',
                        target_name: 'Example.Show.S01E01.zh.ass',
                    }],
                    pending_videos: window.__inspection.pending_videos,
                };
            }
            """
        )
        directory = self._bind(is_directory=True, left=200, top=120)
        self._open_button(directory)
        self.page.evaluate(
            '() => document.querySelector(\'[data-scrape-action="manual"]\').click()'
        )
        self.page.wait_for_function("() => !document.getElementById('gyScrapeModal').hidden")
        self.page.wait_for_selector('.gy-scrape-candidate')
        self.page.locator('.gy-scrape-candidate').click()
        self.page.wait_for_function(
            "() => document.getElementById('gyScrapeDetail').textContent.includes('S01E12')"
        )

        rows = self.page.locator('#gyScrapeDetail .gy-scrape-plan-files > div')
        self.assertEqual(rows.count(), 14)
        detail = self.page.locator('#gyScrapeDetail').text_content()
        assert detail is not None
        self.assertIn('Example.Show.S01E12.mkv', detail)
        self.assertIn('Example.Show.S01E01.zh.ass', detail)
        self.assertIn('x.mp4（不会移动）', detail)
        self.assertNotIn('未展开', detail)
        self.assertNotIn('更多', detail)
        self.assertEqual(self.page_errors, [])

    def test_directory_search_shares_control_row_at_mobile_and_desktop_widths(self):
        for width in (320, 390, 650, 760, 1280):
            with self.subTest(width=width):
                page = self.browser.new_page(viewport={"width": width, "height": 900})
                try:
                    page.set_content('<html data-theme="light"><body>' + self.modal_markup + '</body></html>')
                    page.add_style_tag(content=MAIN_STYLES)
                    page.add_style_tag(content=STYLES)
                    page.add_style_tag(content="*, *::before, *::after { animation: none !important; transition: none !important; }")
                    page.add_script_tag(path=str(ROOT / "app/static/js/lucide.min.js"))
                    page.evaluate("""() => {
                        document.querySelector('#gyScrapeModal').hidden = false;
                        document.querySelector('#gyScrapeEpisodeFields').hidden = false;
                        document.querySelector('#gyScrapeEpisodeFields').classList.add('is-season-only');
                        document.querySelector('#gyScrapeEpisodeField').hidden = true;
                        document.querySelector('#gyScrapeType').value = 'tv';
                        document.querySelector('#gyScrapeQuery').value = 'Angel Beats!';
                        document.querySelector('#gyScrapeSeason').value = '1';
                        window.lucide.createIcons();
                    }""")
                    ids = ('gyScrapeType', 'gyScrapeNumbering', 'gyScrapeSeason', 'gyScrapeSearchBtn')
                    boxes = [page.locator('#' + name).bounding_box() for name in ids]
                    for box in boxes:
                        assert box is not None
                        assert boxes[0] is not None
                        self.assertAlmostEqual(box['y'], boxes[0]['y'], delta=1)
                        self.assertAlmostEqual(box['height'], boxes[0]['height'], delta=1)
                        self.assertGreaterEqual(box['x'], 0)
                        self.assertLessEqual(box['x'] + box['width'], width)
                    for left, right in zip(boxes, boxes[1:]):
                        assert left is not None
                        assert right is not None
                        self.assertLessEqual(left['x'] + left['width'], right['x'])
                    button = page.locator('#gyScrapeSearchBtn')
                    button.evaluate("node => { node.disabled = true; node.querySelector('span').textContent = '搜索中'; }")
                    self.assertEqual(button.bounding_box(), boxes[-1])
                    page.evaluate("document.querySelector('#gyScrapeEpisodeFields').hidden = true")
                    movie, search = page.locator('#gyScrapeType').bounding_box(), button.bounding_box()
                    assert movie is not None
                    assert search is not None
                    self.assertAlmostEqual(movie['y'], search['y'], delta=1)
                finally:
                    page.close()

    def test_production_css_keeps_menu_and_scrape_controls_compact_and_equal_height(self):
        page = self.browser.new_page(viewport={"width": 1000, "height": 700})
        try:
            page.set_content(
                """
                <div class="gy-directory-context-menu" id="menu">
                    <button><span>删除</span></button>
                </div>
                <section class="gy-scrape-dialog">
                    <div class="gy-scrape-searchbar">
                        <label><span>名称</span><input class="form-input" id="query"></label>
                        <label><span>类型</span><select class="form-select" id="type"><option>剧集</option></select></label>
                        <div class="gy-scrape-episode-fields">
                            <label><span>季</span><input class="form-input" id="season"></label>
                            <label><span>集</span><input class="form-input" id="episode"></label>
                        </div>
                        <button class="btn" id="search">搜索</button>
                    </div>
                    <div class="gy-scrape-footer-actions">
                        <button class="jump-btn" id="gyScrapeCancelBtn">取消</button>
                        <button class="btn" id="gyScrapeRunBtn">确认并开始刮削</button>
                    </div>
                </section>
                """
            )
            page.add_style_tag(content=STYLES)
            dimensions = page.evaluate(
                """
                () => ({
                    menuWidth: document.getElementById('menu').getBoundingClientRect().width,
                    menuItemHeight: document.querySelector('#menu button').getBoundingClientRect().height,
                    heights: ['query', 'type', 'season', 'episode', 'search',
                              'gyScrapeCancelBtn', 'gyScrapeRunBtn'].map(
                        id => document.getElementById(id).getBoundingClientRect().height
                    ),
                    cancelWidth: document.getElementById('gyScrapeCancelBtn').getBoundingClientRect().width,
                    runWidth: document.getElementById('gyScrapeRunBtn').getBoundingClientRect().width,
                })
                """
            )
            self.assertEqual(dimensions["menuWidth"], 220)
            self.assertEqual(dimensions["menuItemHeight"], 48)
            self.assertEqual(dimensions["heights"], [42] * 7)
            self.assertEqual(dimensions["cancelWidth"], 80)
            self.assertEqual(dimensions["runWidth"], 160)
        finally:
            page.close()

    def test_escape_and_viewport_events_close_menu_without_duplicate_side_effects(self):
        binding = self._bind(is_directory=True, left=200, top=80)

        self._open_button(binding)
        self.page.keyboard.press("Escape")
        escape_state = self.page.evaluate(
            """
            index => {
                const record = window.__rows[index];
                return {
                    hidden: document.getElementById('gyDirectoryContextMenu').hidden,
                    expanded: record.action.getAttribute('aria-expanded'),
                    focused: document.activeElement === record.action,
                    falseWrites: record.falseWrites(),
                };
            }
            """,
            binding["index"],
        )
        self.assertEqual(
            escape_state,
            {"hidden": True, "expanded": "false", "focused": True, "falseWrites": 1},
        )

        for event_name, expected_writes in (("scroll", 2), ("resize", 3)):
            self._open_button(binding)
            self.page.evaluate(
                "eventName => window.visualViewport.dispatchEvent(new Event(eventName))",
                event_name,
            )
            viewport_state = self.page.evaluate(
                """
                index => {
                    const record = window.__rows[index];
                    return {
                        hidden: document.getElementById('gyDirectoryContextMenu').hidden,
                        expanded: record.action.getAttribute('aria-expanded'),
                        falseWrites: record.falseWrites(),
                    };
                }
                """,
                binding["index"],
            )
            self.assertEqual(
                viewport_state,
                {"hidden": True, "expanded": "false", "falseWrites": expected_writes},
            )

        self.page.evaluate(
            """
            () => {
                window.visualViewport.dispatchEvent(new Event('scroll'));
                window.dispatchEvent(new Event('resize'));
                document.dispatchEvent(new Event('scroll'));
            }
            """
        )
        self.assertEqual(
            self.page.evaluate(
                "index => window.__rows[index].falseWrites()",
                binding["index"],
            ),
            3,
        )

        self._open_button(binding)
        self.page.evaluate("window.dispatchEvent(new Event('resize'))")
        self.assertEqual(
            self.page.get_attribute(binding["action"], "aria-expanded"),
            "false",
        )

        self._open_button(binding)
        self.page.evaluate("document.dispatchEvent(new Event('scroll'))")
        self.assertEqual(
            self.page.get_attribute(binding["action"], "aria-expanded"),
            "false",
        )


    def test_scrape_modal_uses_shared_focus_lifecycle(self):
        binding = self._bind(is_directory=False, is_video=True, left=200, top=120)
        self._open_button(binding)
        self.page.locator('[data-scrape-action="manual"]').click()
        self.page.wait_for_function("() => !document.getElementById('gyScrapeModal').hidden")
        self.page.wait_for_function("() => document.activeElement === document.getElementById('gyScrapeQuery')")
        self.assertTrue(self.page.evaluate("document.body.classList.contains('modal-open')"))

        self.page.keyboard.press("Escape")
        self.page.wait_for_function("() => document.getElementById('gyScrapeModal').hidden")
        self.assertFalse(self.page.evaluate("document.body.classList.contains('modal-open')"))
        self.assertTrue(self.page.evaluate(
            "selector => document.activeElement === document.querySelector(selector)",
            binding["action"],
        ))

    def test_task_polling_distinguishes_strm_rejection_from_failed_cloud_moves(self):
        binding = self._bind(is_directory=True, left=180, top=80)
        self.page.evaluate("""() => {
            window.appConfirm = async () => true;
            window.__alerts = [];
            window.appAlert = async (value) => { window.__alerts.push(value); };
            const originalFetch = window.fetch;
            window.fetch = async (path, options = {}) => {
                if (String(path).endsWith('/run')) {
                    return {ok: true, json: async () => ({task_id: 'handoff-test'})};
                }
                if (String(path) === '/api/guangya/organize/status?task_ids=handoff-test') {
                    return {ok: true, json: async () => ({tasks: [{
                        id: 'handoff-test', status: 'partial', result: {stats: {
                            moved: 1, failed: 0, strm: {ok: false, error: 'STRM 调度器正在停止'},
                        }},
                    }]})};
                }
                return originalFetch(path, options);
            };
        }""")
        self._open_button(binding)
        self.page.locator('[data-scrape-action="auto"]').click()
        self.page.wait_for_function("() => window.__alerts.some(item => item.title === '目录刮削部分完成')")
        alert = self.page.evaluate("window.__alerts.find(item => item.title === '目录刮削部分完成')")
        self.assertIn("STRM 调度器正在停止", alert["message"])
        self.assertIn("无需重复整理", alert["message"])
        self.assertNotIn("1 项处理失败", alert["message"])
        self.assertFalse(self.page_errors)

    def test_task_polling_shares_one_status_request_for_concurrent_tasks(self):
        first = self._bind(is_directory=True, left=180, top=80)
        second = self._bind(is_directory=True, left=220, top=120)
        self.page.evaluate(
            """
            () => {
                window.appConfirm = async () => true;
                window.__statusRequests = 0;
                window.__runTasks = 0;
                window.__reloads = 0;
                window.gyNavigator = {
                    state: () => ({id: ''}),
                    reload: async () => { window.__reloads += 1; },
                };
                const originalFetch = window.fetch;
                window.fetch = async (path, options = {}) => {
                    if (String(path).endsWith('/run')) {
                        window.__runTasks += 1;
                        const taskId = `task-${window.__runTasks}`;
                        window.__requests.push({path: String(path), body: JSON.parse(options.body || '{}')});
                        return {ok: true, json: async () => ({task_id: taskId})};
                    }
                    if (String(path).startsWith('/api/guangya/organize/status?')) {
                        window.__statusRequests += 1;
                        const ids = new URLSearchParams(path.split('?')[1]).get('task_ids').split(',');
                        return {
                            ok: true,
                            json: async () => ({
                                tasks: ids.map(id => ({
                                    id,
                                    status: 'completed',
                                    result: {stats: {}},
                                })),
                            }),
                        };
                    }
                    return originalFetch(path, options);
                };
                const nativeSetTimeout = window.setTimeout.bind(window);
                const nativeClearTimeout = window.clearTimeout.bind(window);
                const pending = new Map();
                let timerId = 10000;
                window.setTimeout = (callback, delay, ...args) => {
                    if (delay === 0 || delay === 1000) {
                        timerId += 1;
                        pending.set(timerId, () => callback(...args));
                        return timerId;
                    }
                    return nativeSetTimeout(callback, delay, ...args);
                };
                window.clearTimeout = (id) => {
                    if (!pending.delete(id)) nativeClearTimeout(id);
                };
                window.__pendingPollCount = () => pending.size;
                window.__runNextPoll = () => {
                    const next = pending.entries().next().value;
                    if (!next) return false;
                    pending.delete(next[0]);
                    next[1]();
                    return true;
                };
            }
            """
        )

        self._open_button(first)
        self.page.locator('[data-scrape-action="auto"]').click()
        self.page.wait_for_function("() => window.__runTasks === 1")
        self._open_button(second)
        self.page.locator('[data-scrape-action="auto"]').click()
        self.page.wait_for_function("() => window.__runTasks === 2")
        self.assertEqual(self.page.evaluate("window.__pendingPollCount()"), 1)

        self.assertTrue(self.page.evaluate("window.__runNextPoll()"))
        self.page.wait_for_function(
            "() => document.getElementById('action-0').dataset.state === 'done'"
            " && document.getElementById('action-1').dataset.state === 'done'"
        )
        self.assertEqual(self.page.evaluate("window.__statusRequests"), 1)
        self.assertEqual(self.page.evaluate("window.__reloads"), 1)
        self.assertEqual(self.page.evaluate("window.__pendingPollCount()"), 0)

    def test_task_polling_pauses_while_hidden_and_pagehide_disposes_the_old_loop(self):
        first = self._bind(is_directory=True, left=180, top=80)
        second = self._bind(is_directory=True, left=220, top=120)
        self.page.evaluate(
            """
            () => {
                window.appConfirm = async () => true;
                window.__hiddenForTest = false;
                Object.defineProperty(document, 'hidden', {
                    configurable: true,
                    get: () => window.__hiddenForTest,
                });
                window.__statusRequests = 0;
                window.__runTasks = 0;
                window.__terminalTasks = new Set();
                const originalFetch = window.fetch;
                window.fetch = async (path, options = {}) => {
                    if (String(path).endsWith('/run')) {
                        window.__runTasks += 1;
                        return {ok: true, json: async () => ({task_id: `task-${window.__runTasks}`})};
                    }
                    if (String(path).startsWith('/api/guangya/organize/status?')) {
                        window.__statusRequests += 1;
                        return {
                            ok: true,
                            json: async () => ({
                                tasks: [...window.__terminalTasks].map(id => ({
                                    id,
                                    status: 'completed',
                                    result: {stats: {}},
                                })),
                            }),
                        };
                    }
                    return originalFetch(path, options);
                };
                const nativeSetTimeout = window.setTimeout.bind(window);
                const nativeClearTimeout = window.clearTimeout.bind(window);
                const pending = new Map();
                let timerId = 20000;
                window.__clearedPoll = null;
                window.setTimeout = (callback, delay, ...args) => {
                    if (delay === 0 || delay === 1000) {
                        timerId += 1;
                        pending.set(timerId, () => callback(...args));
                        return timerId;
                    }
                    return nativeSetTimeout(callback, delay, ...args);
                };
                window.clearTimeout = (id) => {
                    const callback = pending.get(id);
                    if (callback) {
                        window.__clearedPoll = callback;
                        pending.delete(id);
                    } else {
                        nativeClearTimeout(id);
                    }
                };
                window.__pendingPollCount = () => pending.size;
                window.__runNextPoll = () => {
                    const next = pending.entries().next().value;
                    if (!next) return false;
                    pending.delete(next[0]);
                    next[1]();
                    return true;
                };
            }
            """
        )

        self._open_button(first)
        self.page.locator('[data-scrape-action="auto"]').click()
        self.page.wait_for_function("() => window.__runTasks === 1")
        self.assertEqual(self.page.evaluate("window.__pendingPollCount()"), 1)
        self.page.evaluate("""() => {
            window.__hiddenForTest = true;
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        self.assertEqual(self.page.evaluate("window.__pendingPollCount()"), 0)
        self.assertEqual(self.page.evaluate("window.__statusRequests"), 0)

        self.page.evaluate("""() => {
            window.__terminalTasks.add('task-1');
            window.__hiddenForTest = false;
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
        self.assertEqual(self.page.evaluate("window.__pendingPollCount()"), 1)
        self.assertTrue(self.page.evaluate("window.__runNextPoll()"))
        self.page.wait_for_function("() => document.getElementById('action-0').dataset.state === 'done'")
        self.assertEqual(self.page.evaluate("window.__statusRequests"), 1)

        self._open_button(second)
        self.page.locator('[data-scrape-action="auto"]').click()
        self.page.wait_for_function("() => window.__runTasks === 2")
        self.assertEqual(self.page.evaluate("window.__pendingPollCount()"), 1)
        self.page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        self.assertEqual(self.page.evaluate("window.__pendingPollCount()"), 0)
        self.page.evaluate("window.__clearedPoll?.()")
        self.assertEqual(self.page.evaluate("window.__statusRequests"), 1)


    def test_reload_resumes_polling_the_accepted_scrape_id(self):
        self.page.route("**/*", lambda route: route.fulfill(body="", content_type="text/html"))
        self.page.goto("http://mediaflux.test/scrape")
        self._load_harness()
        self.page.evaluate("""() => {
            window.appConfirm = async () => true;
            const originalFetch = window.fetch;
            window.fetch = async (path, options = {}) => {
                if (path.endsWith('/run')) {
                    return {ok: true, json: async () => ({task_id: 'durable-task', queued: true})};
                }
                if (path.includes('/organize/status?')) {
                    return {ok: true, json: async () => ({tasks: [{id: 'durable-task', status: 'queued'}]})};
                }
                return originalFetch(path, options);
            };
        }""")
        row = self._bind(is_directory=True, left=180, top=80)
        self._open_button(row)
        self.page.locator('[data-scrape-action="auto"]').click()
        self.page.wait_for_function("() => sessionStorage.getItem('mediaflux.directory-scrape.active-tasks')?.includes('durable-task')")

        self.page.reload()
        self._load_harness()
        self.page.evaluate("""() => {
            const originalFetch = window.fetch;
            window.__resumed = [];
            window.fetch = async (path, options = {}) => {
                if (path.includes('/organize/status?')) {
                    window.__resumed.push(path);
                    return {ok: true, json: async () => ({tasks: [{id: 'durable-task', status: 'completed'}]})};
                }
                return originalFetch(path, options);
            };
        }""")
        restored = self._bind(is_directory=True, left=180, top=80)
        self.page.locator(restored["action"] + '[data-state="done"]').wait_for()
        self.assertEqual(self.page.evaluate("window.__resumed"), [
            "/api/guangya/organize/status?task_ids=durable-task",
        ])
        self.assertFalse(self.page.evaluate("!!sessionStorage.getItem('mediaflux.directory-scrape.active-tasks')"))
        self.assertFalse(self.page_errors)

    def test_reload_resumes_accepted_delete_without_resubmitting(self):
        self.page.route("**/*", lambda route: route.fulfill(body="", content_type="text/html"))
        self.page.clock.install()
        task_responses = """
            task => {
                window.__alerts = [];
                window.__reloads = 0;
                window.appConfirm = async () => true;
                window.appAlert = async alert => { window.__alerts.push(alert); };
                window.gyNavigator = {
                    state: () => ({id: 'parent-a'}),
                    reload: async () => { window.__reloads += 1; },
                };
                const fetch = window.fetch;
                window.fetch = async (path, options = {}) => {
                    if (path === '/api/guangya/delete-item') {
                        const accepted = await fetch(path, options);
                        const {confirmation_id: id} = JSON.parse(options.body);
                        return {...accepted, json: async () => ({task_id: id})};
                    }
                    if (path.startsWith('/api/guangya/organize/status?')) {
                        const response = await fetch(path, options);
                        return {...response, json: async () => ({tasks: [task]})};
                    }
                    return fetch(path, options);
                };
            }
        """
        for is_directory, task, alert_type, title, message in (
            (True, {"id": "delete-directory", "status": "failed", "error": "云端未完成删除"},
             'error', '目录删除失败', '云端未完成删除'),
            (False, {"id": "delete-file", "status": "completed"},
             'success', '文件已删除', 'item-0 已移入光鸭回收站。'),
        ):
            with self.subTest(status=task["status"]):
                self.page.goto("http://mediaflux.test/scrape")
                self._load_harness()
                self.page.evaluate(task_responses, task)
                row = self._bind(is_directory=is_directory, left=180, top=80)
                self._open_button(row)
                self.page.locator('[data-browser-action="delete-item"]').click()
                self.assertEqual(self.page.evaluate("window.__requests.map(({path}) => path)"), [
                    "/api/guangya/delete-item",
                ])

                identifier = self.page.evaluate("window.__requests[0].body.confirmation_id")
                self.assertRegex(identifier, r"^[0-9a-f]{32}$")
                task = {**task, "id": identifier}
                self.page.reload()
                self._load_harness()
                self.page.evaluate(task_responses, task)
                restored = self._bind(is_directory=is_directory, left=180, top=80)
                self._open_button(restored)
                menu_closed_while_pending = self.page.locator('#gyDirectoryContextMenu').is_hidden()
                self.page.clock.run_for(3300)
                self.assertEqual(self.page.evaluate("window.__requests"), [
                    {"path": f"/api/guangya/organize/status?task_ids={task['id']}", "body": None},
                ])
                self.assertTrue(menu_closed_while_pending)
                self.assertEqual(self.page.evaluate("window.__alerts"), [
                    {"type": alert_type, "title": title, "message": message},
                ])
                self.assertEqual(self.page.evaluate("window.__reloads"), int(task["status"] == "completed"))
                self.assertFalse(self.page.evaluate("!!sessionStorage.getItem('mediaflux.directory-scrape.active-tasks')"))
                self.assertFalse(self.page_errors)

    def test_poll_timeout_keeps_both_tasks_until_their_backend_receipts(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        first = self._bind(is_directory=True, left=100, top=80)
        second = self._bind(is_directory=True, left=120, top=170)
        self.page.evaluate("""() => {
            window.appConfirm = async () => true;
            window.__alerts = [];
            window.appAlert = async (message) => { window.__alerts.push(message); };
            window.__accepted = 0;
            window.__statusReads = [];
            const nativeFetch = window.fetch;
            window.fetch = async (path, options = {}) => {
                if (path.endsWith('/run')) {
                    return {ok: true, json: async () => ({task_id: 'task-' + (++window.__accepted)})};
                }
                if (!path.includes('/organize/status?')) return nativeFetch(path, options);
                const ids = new URLSearchParams(path.split('?')[1]).get('task_ids');
                window.__statusReads.push(ids);
                if (window.__statusReads.length === 1) {
                    return new Promise((_resolve, reject) => {
                        options.signal.addEventListener('abort', () => reject(new DOMException('timed out', 'AbortError')));
                    });
                }
                return {ok: true, json: async () => ({tasks: [
                    {id: 'task-1', status: 'completed'},
                    {id: 'task-2', status: 'failed', error: '写入被拒绝'},
                ]})};
            };
        }""")
        for binding in (first, second):
            self._open_button(binding)
            self.page.locator('[data-scrape-action="auto"]').click()
        first_action = self.page.locator(first["action"])
        second_action = self.page.locator(second["action"])
        first_action.locator("xpath=self::*[@data-state='syncing']").wait_for(timeout=12000)
        self.assertEqual(second_action.get_attribute("data-state"), "syncing")
        self.assertIn("正在重试", first_action.get_attribute("aria-description") or "")
        self.assertEqual(self.page.evaluate("window.__alerts"), [])

        first_action.locator("xpath=self::*[@data-state='done']").wait_for()
        self.assertEqual(second_action.get_attribute("data-state"), "error")
        self.assertEqual(self.page.evaluate("window.__accepted"), 2)
        self.assertEqual(self.page.evaluate("window.__statusReads"), ["task-1,task-2"] * 2)
        self.assertEqual(self.page.evaluate("window.__alerts"), [
            {"type": "error", "title": "目录刮削失败", "message": "写入被拒绝"},
        ])
        self.assertFalse(self.page_errors)


if __name__ == "__main__":
    unittest.main()
