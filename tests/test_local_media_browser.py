"""本地媒体页面结构、导航和稳定占位契约。"""
from __future__ import annotations

import mimetypes
import re
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader

from app.main import create_app
from app.repositories import local_media as local_media_repo
from tests import test_agent_kernel_browser as browser_support
from tests.support import IsolatedDatabaseTestCase, initialized_web_runtime

if TYPE_CHECKING:
    from playwright.sync_api import Browser


class LocalMediaBrowserTests(IsolatedDatabaseTestCase):
    def test_page_has_four_stable_work_areas_and_navigation(self):
        self.enterContext(initialized_web_runtime())
        with TestClient(create_app(start_background=False)) as client:
            login = client.get("/login")
            search_result = re.search(r'name="csrf_token"\s+value="([^"]+)"', login.text)
            assert search_result is not None
            token = search_result.group(1)
            response = client.post(
                "/login", data={"username": "admin", "password": "123456", "csrf_token": token},
                follow_redirects=False,
            )
            self.assertEqual(response.status_code, 302)
            page = client.get("/local-media")
        self.assertEqual(page.status_code, 200)
        for marker in (
            'id="lmSourcesSection"', 'id="lmMediaItems"', 'id="lmReviewList"',
            'id="lmTaskList"', 'id="lmSourceModal"', 'id="lmItemContextMenu"',
            'id="lmScrapeModal"', 'id="lmSearchQuery"', 'id="lmExecuteBtn"',
            'id="lmScrapeEpisodeFields"', 'id="lmScrapeSeason"', 'id="lmScrapeEpisode"',
            'id="lmTaskSearch"', 'id="lmTaskSelectAll"', 'id="lmClearTasksBtn"',
            'id="lmTaskDetailModal"', 'id="lmTaskDetailBody"',
            'id="lmMediaPathbar"', 'id="lmMediaBrowseHome"',
            'id="lmMediaBreadcrumb"', 'id="lmMediaBrowseUp"',
            'id="lmPickLocalRootBtn"', 'id="lmSourceMediaType"',
            'id="lmSourceEnabled"', 'qB 自动整理',
            '<option value="true">开启</option>', '<option value="false">关闭</option>',
            '<option value="nsfw">成人番号（仅 MetaTube）</option>',
            'class="lm-source-routing-row"',
            'js/local-media.js', 'css/local-media.css',
        ):
            self.assertIn(marker, page.text)
        for removed_marker in (
            'id="lmStableSeconds"', 'id="lmScanMinutes"', 'id="lmScanEnabled"',
            '>稳定等待<', '>扫描间隔<', '>定时扫描<',
        ):
            self.assertNotIn(removed_marker, page.text)
        self.assertIn("本地媒体", page.text)
        self.assertIn("整理日志", page.text)
        self.assertNotIn("<span>整理任务</span>", page.text)
        self.assertIn("正在读取来源配置", page.text)
        self.assertRegex(page.text, re.compile(r'class="[^"]*\blocal-media-page\b[^"]*"'))
        self.assertIn('class="app-modal lm-modal"', page.text)
        self.assertIn("来源目录（容器内路径）", page.text)
        self.assertIn("/media/downloads", page.text)
        for legacy_marker in (
            'data-windows-package', 'id="lmSmbAuthSection"', 'id="lmSmbUser"',
            'id="lmSmbPass"', "SMB 网络共享", "NAS 访问账号",
        ):
            self.assertNotIn(legacy_marker, page.text)
        self.assertNotIn("下载完成，直接进入媒体库", page.text)
        self.assertNotIn("LOCAL MEDIA PIPELINE", page.text)
        self.assertNotIn("硬链接", page.text)
        self.assertNotIn("复制模式", page.text)
        js = Path("app/static/js/local-media.js").read_text(encoding="utf-8")
        self.assertIn("/api/local-media/directories", js)
        self.assertNotIn("/api/local-media/media-servers", js)
        self.assertIn("/api/local-media/items", js)
        self.assertIn("/api/local-media/items/delete", js)
        self.assertIn("function openScrapeForItem", js)
        self.assertIn("function loadMediaDirectory", js)
        self.assertIn("data-open-directory", js)
        self.assertIn("data-media-breadcrumb", js)
        self.assertIn("mediaItemsUrl()", js)
        self.assertIn("itemRequestSerial === mediaBrowseRequestSerial", js)
        self.assertIn("仅来源根目录一级条目可移入回收区", js)
        self.assertIn("function filteredTasks()", js)
        self.assertIn("function updateTaskSelectionState", js)
        self.assertIn("function openTaskDetail", js)
        self.assertIn("function clearSelectedTasks", js)
        self.assertIn("data-task-detail", js)
        self.assertIn("method: 'DELETE'", js)
        self.assertIn("confirm: 'CLEAR'", js)
        self.assertNotIn("data-target-library", js)
        self.assertIn("归档映射", js)
        self.assertIn("成人番号专用", js)
        self.assertIn("MetaTube 精确识别", js)
        self.assertIn("activeNsfwSource", js)
        self.assertIn("lmSourceMode", page.text)
        self.assertNotIn("row.dataset.libraryRequest", js)
        self.assertIn('id="lmTaskMore"', page.text)
        self.assertIn("taskDisplayLimit = 60", js)
        self.assertIn("function schedulePoll()", js)
        self.assertIn("document.addEventListener('visibilitychange'", js)
        self.assertIn("let refreshQueued = false", js)
        self.assertIn("if (refreshing) return refreshPromise", js)
        self.assertIn("while (refreshQueued)", js)
        self.assertIn("refreshQueued = true", js)
        for contract in (
            "let previewRequestSerial = 0",
            "let searchRequestSerial = 0",
            "let appliedPreviewContext = null",
            "function invalidatePreview()",
            "requestSerial !== previewRequestSerial",
            "inspection?.inspection_id !== context.inspectionId",
            "positionControls.payload(mediaType",
            "appliedPreviewContext = Object.freeze",
            "preview_digest: confirmedPreview.preview_digest",
            "const firstLoad = !hasLoadedLocalMedia",
            "hasLoadedLocalMedia = Object.values(loadedResources).some(Boolean)",
            "await settleInitialLoading()",
            "function renderInitialResourceFailure(resource, message)",
            "renderInitialResourceFailure('sources', resources.sources.error?.message)",
            "if (currentManual && window.appAlert)",
        ):
            self.assertIn(contract, js)
        self.assertNotIn("if (refreshing) return;", js)
        self.assertNotIn("setInterval(() => loadAll(false), 10000)", js)
        self.assertNotIn('id="lmManualSource"', page.text)
        self.assertNotIn('id="lmManualPath"', page.text)
        self.assertNotIn('id="lmPickManualPathBtn"', page.text)
        css = Path("app/static/css/local-media.css").read_text(encoding="utf-8")
        self.assertIn(".lm-media-list", css)
        self.assertIn(".lm-item-context-menu", css)
        self.assertIn(".lm-scrape-workspace", css)
        self.assertIn(".lm-scrape-episode-fields", css)
        self.assertIn(".lm-task-search", css)
        self.assertIn(".lm-task-detail-dialog", css)
        self.assertIn(".lm-task-actions", css)
        self.assertIn(".lm-form-grid-3", css)
        self.assertIn(".lm-source-routing-row", css)
        self.assertIn("grid-template-columns: minmax(260px, 1.75fr) minmax(160px, .72fr) minmax(140px, .55fr)", css)
        self.assertIn("grid-template-columns: minmax(340px, 35%) minmax(0, 1fr)", css)
        self.assertNotIn(".lm-source-trigger-control", css)
        self.assertNotIn(".lm-source-head-toggle", css)
        self.assertNotRegex(css, r"\.lm-media-row:hover\s*\{[^}]*transform")

    def test_background_poll_keeps_expensive_item_refresh_opt_in(self):
        js = Path("app/static/js/local-media.js").read_text(encoding="utf-8")

        poll_block = js[
            js.index("function schedulePoll()"):
            js.index("function sourceCard(")
        ]
        self.assertIn("await loadAll(false);", poll_block)
        self.assertNotIn("includeItems", poll_block)
        for contract in (
            "let queuedItemRefresh = false",
            "function loadAll(manual = false, {includeItems = false} = {})",
            "queuedItemRefresh = queuedItemRefresh || includeItems",
            "const shouldLoadItems = queuedItemRefresh",
            "queuedItemRefresh = false",
            "const collectedResources = {}",
            "resources: outcomeResources",
            "loadAll(true, {includeItems: true})",
            "loadAll(false, {includeItems: currentTab === 'manual'})",
            "loadAll(false, {includeItems: true})",
        ):
            self.assertIn(contract, js)
        self.assertNotIn("const shouldLoadItems = currentTab === 'manual' || currentManual", js)
        self.assertGreaterEqual(js.count("loadAll(false, {includeItems: true})"), 6)

    def test_item_context_menu_ignores_initial_browser_viewport_event_and_restores_focus(self):
        js = Path("app/static/js/local-media.js").read_text(encoding="utf-8")

        for contract in (
            "let itemContextMenuOpenedAt = 0",
            "function closeItemContextMenu({restoreFocus = false} = {})",
            "const returnFocus = activeContextTrigger",
            "returnFocus.focus({preventScroll: true})",
            "function closeItemContextMenuAfterViewportChange(event)",
            "event?.isTrusted",
            "performance.now() - itemContextMenuOpenedAt < 160",
            "itemContextMenuOpenedAt = performance.now()",
            "window.visualViewport?.addEventListener('scroll', closeItemContextMenuAfterViewportChange)",
            "window.visualViewport?.addEventListener('resize', closeItemContextMenuAfterViewportChange)",
            "document.addEventListener('scroll', closeItemContextMenuAfterViewportChange, true)",
            "closeItemContextMenu({restoreFocus: true})",
        ):
            self.assertIn(contract, js)
        self.assertNotIn("window.addEventListener('scroll', closeItemContextMenu, true)", js)

    def test_execute_submits_only_the_confirmed_preview_identity(self):
        js = Path("app/static/js/local-media.js").read_text(encoding="utf-8")
        execute = js.split("async function execute()", 1)[1].split("async function ", 1)[0]
        payload = execute.split("body: JSON.stringify({", 1)[1].split("}),", 1)[0]
        self.assertIn("inspection_id: confirmedContext.inspectionId", payload)
        self.assertIn("preview_digest: confirmedPreview.preview_digest", payload)
        for field in ("tmdb_id:", "media_type:", "season:", "episode:", "rules_snapshot:"):
            self.assertNotIn(field, payload)

    def test_scrape_modal_uses_shared_modal_lifecycle(self):
        js = Path("app/static/js/local-media.js").read_text(encoding="utf-8")

        self.assertIn("const scrapeLifecycle = window.createAppModal($('lmScrapeModal')", js)
        self.assertIn("onRequestClose: closeScrape", js)
        self.assertIn("scrapeLifecycle.open(trigger, {initialFocus: $('lmScrapeCloseBtn')})", js)
        self.assertIn("scrapeLifecycle.close()", js)
        self.assertNotIn("else if (!$('lmScrapeModal').hidden) closeScrape()", js)


@unittest.skipIf(browser_support.sync_playwright is None, '系统环境未安装 Playwright')
class LocalMediaSourceEditorBrowserTests(unittest.TestCase):
    browser: Browser

    @classmethod
    def setUpClass(cls):
        browser_support.AgentKernelBrowserTests.setUpClass.__func__(cls)

    @contextmanager
    def source_browser(self, width):
        with tempfile.TemporaryDirectory(prefix='mediaflux-source-editor-') as directory:
            root = Path(directory)
            for name in ('下载', 'library/动漫', 'library/电影', 'library/备用'):
                (root / name).mkdir(parents=True)
            with (
                initialized_web_runtime(),
                patch('app.modules.local_directory_browser._configured_roots', return_value=[root]),
                patch('app.modules.local_media_service._local_source_reload', return_value=True),
                TestClient(create_app(start_background=False)) as client,
                self.browser.new_context(
                    viewport={'width': width, 'height': 800},
                    has_touch=width < 760, reduced_motion='reduce', service_workers='block',
                ) as context,
            ):
                match = re.search(r'name="csrf_token"\s+value="([^"]+)"', client.get('/login').text)
                assert match is not None
                login = client.post('/login', data={
                    'username': 'admin', 'password': '123456', 'csrf_token': match.group(1),
                }, follow_redirects=False)
                self.assertEqual(login.status_code, 302)
                writes, errors, unexpected = [], [], []

                def serve(route):
                    request = route.request
                    url = urlsplit(request.url)
                    if url.netloc != 'testserver':
                        unexpected.append(request.url)
                        route.abort()
                        return
                    headers = {key: value for key, value in request.headers.items()
                               if key in {'content-type', 'x-csrf-token', 'accept'}}
                    response = client.request(
                        request.method, url.path + (f'?{url.query}' if url.query else ''),
                        content=request.post_data_buffer, headers=headers, follow_redirects=False,
                    )
                    if request.method in {'POST', 'PUT'} and url.path.startswith('/api/local-media/sources'):
                        writes.append((response.status_code, request.post_data_json))
                    route.fulfill(status=response.status_code, body=response.content,
                                  content_type=response.headers.get('content-type', 'application/octet-stream'))

                context.route('**/*', serve)
                context.route_web_socket('**/*', lambda socket: socket.close())
                page = context.new_page()
                page.set_default_timeout(4000)
                page.on('pageerror', lambda error: errors.append(str(error)))
                yield page, root, client, writes
                self.assertEqual(errors, [])
                self.assertEqual(unexpected, [])

    def choose_directory(self, page, button_id, mount, directory):
        trigger = page.locator(button_id)
        trigger.click()
        picker = page.locator('#localMediaDirModal')
        picker.wait_for()
        choose = picker.get_by_role('button', name='选择当前目录', exact=True)
        self.assertTrue(choose.is_disabled())
        for name in (mount.name, *directory.relative_to(mount).parts):
            picker.get_by_title(f'进入 {name}', exact=True).click()
        choose.click()
        picker.wait_for(state='detached')
        self.assertTrue(trigger.evaluate('button => document.activeElement === button'))

    @staticmethod
    def archive_mode(page, mode):
        page.locator(f'input[name="lmArchiveMode"][value="{mode}"]').check()

    def assert_editor_fits(self, page, width):
        dialog = page.locator('#lmSourceModal [role="dialog"]')
        bounds = dialog.bounding_box()
        assert bounds is not None
        self.assertGreaterEqual(bounds['x'], 0)
        self.assertGreaterEqual(bounds['y'], 0)
        self.assertLessEqual(bounds['x'] + bounds['width'], width)
        self.assertLessEqual(bounds['y'] + bounds['height'], 800)
        self.assertTrue(dialog.locator('.lm-dialog-body').evaluate('node => node.scrollWidth <= node.clientWidth'))
        save = dialog.get_by_role('button', name='保存来源', exact=True)
        self.assertTrue(save.is_visible())

    def test_phone_recycle_confirms_the_directory_snapshot_and_rejects_new_nested_files(self):
        with self.source_browser(390) as (page, root, _client, _writes):
            incoming = root / "下载"
            local_media_repo.create_local_media_source("回收来源", "", "", str(incoming))
            episode = incoming / "待回收" / "Season 01" / "Show.S01E01.mkv"
            episode.parent.mkdir(parents=True)
            episode.write_bytes(b"original")
            page.goto("http://testserver/local-media#manual")
            menu = page.get_by_role("button", name="打开 待回收 操作菜单")
            menu.click()
            page.locator('[data-item-action="delete"]').click()
            confirmation = page.locator("#appConfirmModal")
            confirmation.wait_for()
            self.assertTrue(episode.exists())
            self.assertTrue(confirmation.get_by_role("button", name="移入回收区").is_visible())
            fresh = episode.with_name("Show.S01E02.mkv")
            fresh.write_bytes(b"new after confirmation")
            confirmation.get_by_role("button", name="移入回收区").click()
            notification = page.locator("#appMessageModal")
            notification.get_by_text("目录内容在确认期间发生变化", exact=False).wait_for()
            self.assertEqual(episode.read_bytes(), b"original")
            self.assertEqual(fresh.read_bytes(), b"new after confirmation")
            self.assertFalse((incoming / ".mediaflux-trash").exists())
            notification.get_by_role("button", name="知道了").click()

            menu.click()
            page.locator('[data-item-action="delete"]').click()
            confirmation.get_by_role("button", name="移入回收区").click()
            notification.get_by_text("已移入回收区", exact=True).wait_for()
            self.assertFalse(episode.exists())
            (recovered,) = (incoming / ".mediaflux-trash").rglob(fresh.name)
            self.assertEqual(recovered.read_bytes(), b"new after confirmation")

    def test_no_target_edit_and_new_total_library(self):
        with self.source_browser(1280) as (page, root, client, writes):
            source_id = local_media_repo.create_local_media_source('浏览来源', 'qb', '', str(root / '下载'))
            page.goto('http://testserver/local-media#sources')
            page.locator(f'[data-edit-source="{source_id}"]').click()
            preview = page.locator('#lmSourceArchivePreviewPath')
            self.assertEqual(preview.inner_text(), '未配置归档目标')
            page.locator('#lmSourceName').fill('浏览来源改名')
            page.locator('#lmSaveSourceBtn').click()
            page.locator('#lmSourceGrid').get_by_text('浏览来源改名', exact=True).wait_for()
            status, payload = writes[0]
            self.assertEqual(status, 200)
            self.assertNotIn('targets', payload)
            self.assertNotIn('qb_profile', payload)
            saved = client.get('/api/local-media/sources').json()['sources'][0]
            self.assertEqual((saved['targets'], saved['qb_profile']), ([], 'qb'))

            page.locator('#lmAddSourceBtn').click()
            page.locator('#lmSourceName').fill('总库来源')
            self.choose_directory(page, '#lmPickLocalRootBtn', root, root / '下载')
            self.archive_mode(page, 'library')
            page.locator('#lmSourceArchivePath').fill(str(root / '下载'))
            page.locator('#lmSaveSourceBtn').click()
            self.assertEqual(len(writes), 1)
            self.choose_directory(page, '#lmPickArchivePathBtn', root, root / 'library')
            self.assertEqual(preview.inner_text(), f'{root}/library/〈分类〉/〈作品目录〉')
            self.assert_editor_fits(page, 1280)
            page.locator('#lmSaveSourceBtn').click()
            page.locator('#lmSourceGrid').get_by_text('总库来源', exact=True).wait_for()
            status, payload = writes[1]
            self.assertEqual(status, 200)
            self.assertIs(payload['enabled'], True)
            self.assertEqual(payload['targets'], [{'category': 'default', 'path': str(root / 'library')}])

    def test_specialized_directory_guesses_last_component_and_accepts_correction_on_phone(self):
        with self.source_browser(320) as (page, root, _client, writes):
            page.goto('http://testserver/local-media#sources')
            page.locator('#lmAddSourceMobileBtn').tap()
            page.locator('#lmSourceName').fill('专类来源')
            page.locator('#lmLocalRoot').fill(str(root / '下载'))
            self.archive_mode(page, 'category')
            self.choose_directory(page, '#lmPickArchivePathBtn', root, root / 'library/备用')
            category = page.locator('#lmSourceArchiveCategory')
            self.assertEqual(category.input_value(), '')
            page.locator('#lmSaveSourceBtn').tap()
            self.assertEqual(writes, [])
            path = root / 'library/动漫'
            self.choose_directory(page, '#lmPickArchivePathBtn', root, path)
            self.assertEqual(category.input_value(), 'anime')
            category.select_option('tv')
            self.assertEqual(page.locator('#lmSourceArchivePreviewPath').inner_text(), f'{path}/〈作品目录〉')
            self.assert_editor_fits(page, 320)
            page.locator('#lmSaveSourceBtn').tap()
            card = page.locator('.lm-source-card').filter(has_text='专类来源')
            card.wait_for()
            status, payload = writes[0]
            self.assertEqual(status, 200)
            self.assertEqual(payload['targets'], [{'category': 'tv', 'path': str(path)}])
            card.get_by_role('button', name='编辑', exact=True).tap()
            self.assertEqual(category.input_value(), 'tv')
            page.locator('#lmSourceArchivePath').fill(f'{path}/')
            self.assertEqual(category.input_value(), 'tv')
            page.locator('#lmSaveSourceBtn').tap()
            page.locator('#lmSourceModal').wait_for(state='hidden')
            self.assertNotIn('targets', writes[1][1])

    def test_in_place_follows_source_and_disables_qb_only_while_selected(self):
        with self.source_browser(390) as (page, root, client, writes):
            page.goto('http://testserver/local-media#sources')
            preview = page.locator('#lmSourceArchivePreviewPath')
            category = page.locator('#lmSourceArchiveCategory')
            qb = page.locator('#lmSourceEnabled')
            for name, path, expected_category, suffix in (
                ('总库原地', root / 'library', 'default', '〈分类〉/〈作品目录〉'),
                ('动漫原地', root / 'library/动漫', 'anime', '〈作品目录〉'),
            ):
                with self.subTest(category=expected_category):
                    page.locator('#lmAddSourceMobileBtn').tap()
                    page.locator('#lmSourceName').fill(name)
                    self.archive_mode(page, 'in-place')
                    self.assertTrue(qb.is_disabled())
                    self.assertEqual(qb.input_value(), 'false')
                    self.assertEqual(preview.inner_text(), '请选择来源目录')
                    self.choose_directory(page, '#lmPickLocalRootBtn', root, path)
                    self.assertEqual(category.input_value(), expected_category)
                    self.assertEqual(preview.inner_text(), f'{path}/{suffix}')
                    self.archive_mode(page, 'library')
                    self.assertTrue(qb.is_enabled())
                    self.assertEqual(qb.input_value(), 'true')
                    self.archive_mode(page, 'in-place')
                    self.assert_editor_fits(page, 390)
                    if expected_category == 'anime':
                        category.select_option('tv')
                        self.assertIn('仅整理匹配分类', page.locator('#lmSourceArchiveNote').inner_text())
                    page.locator('#lmSaveSourceBtn').tap()
                    page.locator('#lmSourceGrid').get_by_text(name, exact=True).wait_for()
                    status, payload = writes[-1]
                    self.assertEqual(status, 200)
                    self.assertIs(payload['enabled'], False)
                    self.assertEqual(payload['local_root'], str(path))
                    self.assertEqual(payload['targets'], [{
                        'category': 'tv' if expected_category == 'anime' else 'default', 'path': str(path),
                    }])
            self.assertEqual([source['enabled'] for source in client.get('/api/local-media/sources').json()['sources']],
                             [False, False])

    def test_legacy_targets_survive_ordinary_edit_and_explicit_replacement_keeps_matching_binding(self):
        with self.source_browser(390) as (page, root, client, writes):
            source_id = local_media_repo.create_local_media_source('历史来源', 'default', '', str(root / '下载'))
            anime_path = root / 'library/动漫'
            local_media_repo.upsert_local_library_target(
                source_id, 'anime', str(anime_path),
                provider='jellyfin', library_id='anime-id', library_name='番剧', server_path='/srv/anime',
            )
            local_media_repo.upsert_local_library_target(source_id, 'movie', str(root / 'library/电影'))
            old_targets = client.get('/api/local-media/sources').json()['sources'][0]['targets']
            page.goto('http://testserver/local-media#sources')
            edit = page.locator(f'[data-edit-source="{source_id}"]')
            edit.tap()
            rows = page.locator('#lmSourceArchiveExisting li')
            self.assertEqual(rows.count(), 2)
            self.assertIn(str(anime_path), rows.first.inner_text())
            self.assertIn(str(root / 'library/电影'), rows.last.inner_text())
            page.locator('#lmSourceName').fill('历史来源改名')
            page.locator('#lmSaveSourceBtn').tap()
            page.locator('#lmSourceGrid').get_by_text('历史来源改名', exact=True).wait_for()
            self.assertEqual(writes[0][0], 200)
            self.assertNotIn('targets', writes[0][1])
            self.assertNotIn('qb_profile', writes[0][1])
            source = client.get('/api/local-media/sources').json()['sources'][0]
            self.assertEqual((source['targets'], source['qb_profile']), (old_targets, 'default'))

            edit.tap()
            self.archive_mode(page, 'category')
            page.locator('#lmSourceArchivePath').fill(str(anime_path))
            notice = page.locator('#lmSourceArchiveReplaceNotice')
            self.assertIn('现有 2 条归档映射', notice.inner_text())
            page.locator('#lmRestoreArchiveBtn').tap()
            rows.first.wait_for(state='visible')
            self.archive_mode(page, 'category')
            self.choose_directory(page, '#lmPickArchivePathBtn', root, anime_path)
            page.locator('#lmSaveSourceBtn').tap()
            self.assertIn(str(anime_path), page.locator('#appConfirmMessage').inner_text())
            page.locator('#appConfirmCancel').tap()
            self.assertEqual(len(writes), 1)
            self.assertTrue(notice.is_visible())
            page.locator('#lmSaveSourceBtn').tap()
            page.get_by_role('button', name='替换并保存', exact=True).tap()
            page.locator('#lmSourceModal').wait_for(state='hidden')
            status, payload = writes[1]
            self.assertEqual(status, 200)
            self.assertEqual(payload['targets'], [{'category': 'anime', 'path': str(anime_path)}])
            saved_targets = client.get('/api/local-media/sources').json()['sources'][0]['targets']
            self.assertEqual(len(saved_targets), 1)
            self.assertEqual({key: saved_targets[0][key] for key in (
                'category', 'path', 'provider', 'library_id', 'library_name', 'server_path',
            )}, {
                'category': 'anime', 'path': str(anime_path), 'provider': 'jellyfin',
                'library_id': 'anime-id', 'library_name': '番剧', 'server_path': '/srv/anime',
            })


@unittest.skipIf(browser_support.sync_playwright is None, '系统环境未安装 Playwright')
class LocalMediaExecutionBrowserTests(unittest.TestCase):
    browser: Browser

    @classmethod
    def setUpClass(cls):
        browser_support.AgentKernelBrowserTests.setUpClass.__func__(cls)
        env = Environment(loader=FileSystemLoader(browser_support.ROOT / 'app/templates'), autoescape=True)
        cls.html = env.get_template('local_media.html').render(
            active='local_media', app_version='offline-execute-test', discovery_enabled=False,
            agent_enabled=False, csrf_token=lambda: 'fake', static_url=lambda value: '/static/' + value,
            url_for=lambda name: '/' + name.split('.')[-1],
        )

    @contextmanager
    def make_page(self, width):
        with self.browser.new_context(
            viewport={'width': width, 'height': 844}, reduced_motion='reduce', service_workers='block',
        ) as context:
            errors, unexpected = [], []

            def route(request):
                url = urlsplit(request.request.url)
                path = unquote(url.path)
                if url.netloc == 'local-media.test' and path == '/local-media':
                    request.fulfill(body=self.html, content_type='text/html')
                    return
                if url.netloc == 'local-media.test' and path.startswith('/static/'):
                    asset = (browser_support.ROOT / 'app' / path.lstrip('/')).resolve()
                    if asset.is_relative_to(browser_support.ROOT / 'app/static') and asset.is_file():
                        request.fulfill(body=asset.read_bytes(), content_type=mimetypes.guess_type(str(asset))[0] or 'application/octet-stream')
                        return
                unexpected.append(request.request.url)
                request.abort()

            context.route('**/*', route)
            context.route_web_socket('**/*', lambda websocket: websocket.close())
            context.add_init_script(r"""(() => {
            const fixture = window.__lmFixture = {
                calls: [], executes: [], refreshes: [], holdRefresh: false, failResources: [], previewSerial: 0,
                previews: [], holdPreview: false, previewResponses: [], retries: [],
            };
            const json = (body, status = 200) => new Response(JSON.stringify(body), {
                status, headers: {'Content-Type': 'application/json'},
            });
            const items = ['A', 'B'].map(name => ({
                source_id: 1, source_name: '离线来源', name: name + '.mp4', path: '/fixture/' + name + '.mp4',
                kind: 'video', size: 1024, organize_ready: true, deletable: true, identity: {size: 1024, mtime_ns: 1},
            }));
            const resources = {
                sources: {sources: [{id: 1, name: '离线来源', enabled: true, media_type: 'movie', local_root: '/fixture',
                    targets: [{path: '/archive', category: 'movie'}]}]},
                tasks: {tasks: [], has_more: false}, items: {items, sources: []},
            };
            fixture.resources = resources;
            window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), location.href).pathname;
                const body = JSON.parse(options.body || '{}');
                fixture.calls.push({path, body});
                if (/^\/api\/local-media\/tasks\/\d+\/retry-qb-removal$/.test(path)) {
                    fixture.retries.push({path, body});
                    const task = resources.tasks.tasks.find(item => path.endsWith(`/${item.id}/retry-qb-removal`));
                    if (fixture.retries.length === 1) return json({status: 'completed', qb_removed: false});
                    if (task) { task.qb_retirement_retryable = false; }
                    return json({status: 'completed', qb_removed: true});
                }
                if (/^\/api\/local-media\/tasks\/\d+\/retry$/.test(path)) {
                    fixture.retries.push({path, body});
                    const task = resources.tasks.tasks.find(item => path.endsWith(`/${item.id}/retry`));
                    if (task) { task.status = 'recognizing'; task.interrupted_write = false; }
                    return json({queued: true});
                }
                const resource = path.split('/').pop();
                if (path.startsWith('/api/local-media/') && resource in resources) {
                    const reply = () => fixture.failResources.includes(resource)
                        ? json({error: resource + '刷新失败'}, 503) : json(resources[resource]);
                    return fixture.holdRefresh ? new Promise(resolve => fixture.refreshes.push(() => resolve(reply()))) : reply();
                }
                if (path === '/api/local-media/inspect') return json({
                    inspection_id: body.path, selected_name: body.path.split('/').pop(), selected_kind: 'file',
                    video_count: 1, file_count: 1, suggested_query: body.path,
                });
                if (path === '/api/local-media/preview') {
                    const result = json(fixture.previewResponses.shift() || {status: 'planned',
                        preview_digest: `digest:${body.inspection_id}:${++fixture.previewSerial}`,
                        plans: [{target_path: `/archive/${body.inspection_id.split('/').pop()}.${fixture.previewSerial}`,
                            target_name: body.inspection_id.split('/').pop(), action: 'move', role: 'video'}],
                    });
                    return fixture.holdPreview ? new Promise(resolve => fixture.previews.push(() => resolve(result))) : result;
                }
                if (path === '/api/local-media/execute') return new Promise(resolve => fixture.executes.push(
                    (result, status = 200) => resolve(json(result, status)),
                ));
                throw new Error('unexpected fake request: ' + path);
            };
        })();""")
            page = context.new_page()
            page.set_default_timeout(3000)
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto('http://local-media.test/local-media#manual')
            page.locator('[data-open-item-menu]').first.wait_for()
            page.evaluate('() => document.fonts.ready')
            yield page, unexpected, errors

    @staticmethod
    def open_plan(page, index):
        page.locator('[data-open-item-menu]').nth(index).click()
        page.locator('[data-item-action="auto"]').click()
        page.wait_for_function("!document.querySelector('#lmExecuteBtn').disabled && document.querySelector('#lmScrapeStatus').textContent === '计划已就绪'")

    def test_conflicting_in_place_preview_displays_review_reason_and_prevents_execution(self):
        conflict = {'source_name': 'A.mp4', 'reason': '原地整理目标已被占用，已保留现有文件'}
        plan = {'target_path': '/fixture/其他节目/B.mp4', 'target_name': 'B.mp4', 'action': 'move', 'role': 'video'}
        for status, plans in (('requires_manual', []), ('planned', [plan])):
            with self.subTest(status=status), self.make_page(390) as (page, unexpected, errors):
                page.evaluate("""() => {
                    const source = window.__lmFixture.resources.sources.sources[0];
                    source.targets[0].path = source.local_root;
                    source.enabled = false;
                }""")
                page.locator('#lmRefreshBtn').click()
                page.locator('#appMessageClose').click()
                page.evaluate('result => window.__lmFixture.previewResponses.push(result)', {
                    'status': status, 'plans': plans, 'pending_confirmations': [conflict],
                })
                page.locator('[data-open-item-menu]').first.click()
                page.locator('[data-item-action="auto"]').click()
                notice = page.locator('#lmScrapeDetail').get_by_text('待人工核对', exact=True)
                notice.wait_for()
                detail = page.locator('#lmScrapeDetail').inner_text()
                self.assertIn('A.mp4 · 原地整理目标已被占用，已保留现有文件', detail)
                self.assertNotIn('覆盖', detail)
                self.assertTrue(page.locator('#lmExecuteBtn').is_disabled())
                self.assertEqual(page.evaluate('window.__lmFixture.executes'), [])
                self.assertEqual((unexpected, errors), ([], []))

    def test_external_target_preview_and_confirmation_show_only_actual_replacements(self):
        actions = [
            {'target_path': '/archive/A.mp4', 'target_name': 'A.mp4', 'action': 'replace', 'role': 'video'},
            {'target_path': '/archive/B.mp4', 'target_name': 'B.mp4', 'action': 'skip', 'role': 'video'},
        ]
        with self.make_page(1280) as (page, unexpected, errors):
            page.evaluate('result => window.__lmFixture.previewResponses.push(result)', {
                'status': 'planned', 'plans': actions,
            })
            self.open_plan(page, 0)
            self.assertEqual(page.locator('#lmPlanSummary').inner_text(), '1 项覆盖 · 1 项保留')
            page.locator('#lmExecuteBtn').click()
            self.assertIn('1 个将覆盖现有文件，保留 1 个文件', page.locator('#appConfirmMessage').inner_text())
            page.locator('#appConfirmCancel').click()
            self.assertEqual(page.evaluate('window.__lmFixture.executes'), [])
            self.assertEqual((unexpected, errors), ([], []))

    def test_expired_preview_rechecks_original_item_and_requires_fresh_confirmation(self):
        for width, receipt in ((1280, 'changed'), (390, 'expired'), (320, 'mixed')):
            with self.subTest(width=width, receipt=receipt), self.make_page(width) as (page, unexpected, errors):
                from_task = receipt == 'mixed'
                endpoint = '/api/local-media/tasks/7/inspect' if from_task else '/api/local-media/inspect'
                payload = {} if from_task else {'source_id': 1, 'path': '/fixture/A.mp4'}
                first_inspection = {'path': endpoint, 'body': payload}
                page.evaluate("""endpoint => {
                    const fixture = window.__lmFixture;
                    const fetchFixture = window.fetch.bind(window);
                    const responds = (result, status = 200) => new Response(JSON.stringify(result), {
                        status, headers: {'Content-Type': 'application/json'},
                    });
                    fixture.inspections = [];
                    fixture.freshInspections = [];
                    window.fetch = async (url, options) => {
                        const path = new URL(String(url), location.href).pathname;
                        if (path === '/api/local-media/search') {
                            return responds({candidates: [{tmdb_id: '42', title: '选定剧集', media_type: 'tv'}]});
                        }
                        if (path === endpoint) {
                            fixture.inspections.push({path, body: JSON.parse(options.body)});
                            if (fixture.inspections.length > 1) {
                                return new Promise(resolve => fixture.freshInspections.push(
                                    (result, status) => resolve(responds(result, status)),
                                ));
                            }
                            if (path === '/api/local-media/tasks/7/inspect') {
                                return responds({
                                    inspection_id: '/fixture/A.mp4', source_id: 1, selected_name: 'A.mp4',
                                    selected_kind: 'file', video_count: 1, file_count: 1, media_type: 'tv',
                                });
                            }
                        }
                        return fetchFixture(url, options);
                    };
                }""", endpoint)
                if from_task:
                    page.evaluate("""() => window.__lmFixture.resources.tasks.tasks = [
                        {id: 7, status: 'requires_manual', content_name: 'A.mp4', media_type: 'tv', source_name: '来源'},
                    ]""")
                    page.locator('#lmRefreshBtn').click()
                    page.locator('#appMessageClose').click()
                    page.locator('#lmTabReviewBtn').click()
                    page.locator('#lmReviewList [data-review-task="7"]').click()
                else:
                    page.locator('[data-open-item-menu]').first.click()
                    page.locator('[data-item-action="search"]').click()
                page.locator('[data-candidate="0"]').wait_for()
                page.locator('#lmMediaType').select_option('tv')
                page.locator('#lmScrapeSeason').fill('2')
                page.locator('#lmScrapeEpisode').fill('3')
                page.locator('#lmScrapeNumbering').select_option('standard')
                page.locator('[data-candidate="0"]').click()
                page.wait_for_function("!document.getElementById('lmExecuteBtn').disabled")
                original_button = page.locator('#lmAutoPreviewBtn').bounding_box()
                assert original_button is not None
                self.start_execute(page)
                if receipt == 'changed':
                    self.release_execute(page, 'repreview', in_current_modal=True)
                    reason = '原计划需重新确认'
                elif receipt == 'expired':
                    reason = '检查记录不存在或已过期'
                    page.evaluate('reason => window.__lmFixture.executes[0]({error: reason}, 400)', reason)
                else:
                    reason = '仍有一组媒体需要人工核对'
                    page.evaluate("""reason => window.__lmFixture.executes[0]({
                        status: 'requires_manual', task_id: 1, reason,
                        preview: {status: 'planned', pending_confirmations: [{reason}]},
                    })""", reason)
                page.locator('#lmScrapeDetail').get_by_text(reason, exact=True).wait_for()
                self.assertTrue(page.locator('#lmExecuteBtn').is_disabled())
                retry = page.get_by_role('button', name='重新预览', exact=True)
                retry_box = retry.bounding_box()
                assert retry_box is not None
                self.assertEqual(retry_box['width'], original_button['width'])
                self.assertLessEqual(retry_box['x'] + retry_box['width'], width)
                retry.click()
                page.wait_for_function('window.__lmFixture.freshInspections.length === 1')
                self.assertTrue(retry.is_disabled())
                retry.evaluate('button => button.click()')
                self.assertEqual(page.evaluate('window.__lmFixture.inspections'), [first_inspection, first_inspection])
                self.assertEqual(len(page.evaluate('window.__lmFixture.executes')), 1)
                if receipt == 'expired':
                    failure = '暂时无法读取来源目录'
                    page.evaluate('error => window.__lmFixture.freshInspections[0]({error}, 400)', failure)
                    page.locator('#lmScrapeDetail').get_by_text(failure, exact=True).wait_for()
                    retry.click()
                    page.wait_for_function('window.__lmFixture.freshInspections.length === 2')
                page.evaluate('window.__lmFixture.holdPreview = true')
                page.evaluate("""() => window.__lmFixture.freshInspections.at(-1)({
                    inspection_id: '/fixture/A.mp4:新的检查', selected_name: 'A.mp4',
                    selected_kind: 'file', source_id: 1, video_count: 1, file_count: 1,
                })""")
                page.wait_for_function('window.__lmFixture.previews.length === 1')
                self.assertTrue(retry.is_disabled())
                self.assertTrue(page.locator('#lmExecuteBtn').is_disabled())
                page.evaluate('window.__lmFixture.previews[0]()')
                page.wait_for_function("!document.getElementById('lmExecuteBtn').disabled")
                calls = page.evaluate('window.__lmFixture.calls')
                preliminary = [call['body'] for call in calls if call['path'] == '/api/local-media/preview']
                selected = {'tmdb_id': '42', 'media_type': 'tv', 'season': 2, 'episode': 3,
                            'numbering_mode': 'standard'}
                self.assertEqual(preliminary, [
                    {**selected, 'inspection_id': '/fixture/A.mp4'},
                    {**selected, 'inspection_id': '/fixture/A.mp4:新的检查'},
                ])
                self.assertEqual(page.locator('#lmScrapeSeason').input_value(), '2')
                self.assertEqual(page.locator('#lmScrapeEpisode').input_value(), '3')
                self.assertEqual(page.locator('#lmScrapeNumbering').input_value(), 'standard')
                self.assertEqual(len(page.evaluate('window.__lmFixture.executes')), 1)
                page.locator('#lmExecuteBtn').click()
                page.locator('#appConfirmSubmit').wait_for()
                self.assertEqual(len(page.evaluate('window.__lmFixture.executes')), 1)
                page.locator('#appConfirmSubmit').click()
                page.wait_for_function('window.__lmFixture.executes.length === 2')
                submitted = page.evaluate("""() => window.__lmFixture.calls
                    .filter(call => call.path === '/api/local-media/execute').map(call => call.body)""")
                self.assertEqual(submitted, [
                    {'inspection_id': '/fixture/A.mp4', 'preview_digest': 'digest:/fixture/A.mp4:1'},
                    {'inspection_id': '/fixture/A.mp4:新的检查', 'preview_digest': 'digest:/fixture/A.mp4:新的检查:2'},
                ])
                self.release_execute(page, 'completed', 1)
                page.locator('#lmScrapeModal').wait_for(state='hidden')
                self.assertEqual((unexpected, errors), ([], []))

    def test_late_reinspection_cannot_preview_in_a_new_workspace(self):
        with self.make_page(390) as (page, unexpected, errors):
            self.open_plan(page, 0)
            self.start_execute(page)
            self.release_execute(page, 'repreview', in_current_modal=True)
            page.evaluate("""() => {
                const fixture = window.__lmFixture;
                const fetchFixture = window.fetch.bind(window);
                window.fetch = async (url, options) => {
                    if (url === '/api/local-media/inspect' && JSON.parse(options.body).path === '/fixture/A.mp4') {
                        return new Promise(resolve => {
                            fixture.finishReinspection = () => resolve(new Response(JSON.stringify({
                                inspection_id: '/fixture/A.mp4:late', selected_name: 'A.mp4', selected_kind: 'file',
                                source_id: 1, video_count: 1, file_count: 1,
                            })));
                        });
                    }
                    return fetchFixture(url, options);
                };
            }""")
            page.get_by_role('button', name='重新预览', exact=True).click()
            page.wait_for_function('Boolean(window.__lmFixture.finishReinspection)')
            page.locator('#lmScrapeCloseBtn').click()
            self.open_plan(page, 1)
            close = page.locator('#lmScrapeCloseBtn')
            close.focus()
            before = self.plan_snapshot(page)
            page.evaluate("""() => {
                window.__lmFixture.finishReinspection();
                return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            }""")
            self.assertEqual(self.plan_snapshot(page), before)
            self.assertTrue(close.evaluate('node => document.activeElement === node'))
            inspections = page.evaluate("""() => window.__lmFixture.calls
                .filter(call => call.path === '/api/local-media/preview').map(call => call.body.inspection_id)""")
            self.assertEqual(inspections, ['/fixture/A.mp4', '/fixture/B.mp4'])
            self.assertEqual((unexpected, errors), ([], []))

    def test_interrupted_write_retry_requires_user_confirmation_on_both_views(self):
        for width in (390, 1280):
            with self.subTest(width=width), self.make_page(width) as (page, unexpected, errors):
                page.evaluate("""() => {
                    window.__lmFixture.resources.tasks.tasks = [
                        {id: 7, status: 'requires_manual', interrupted_write: true, content_name: 'Interrupted.mkv', source_name: '来源', clearable: true},
                        {id: 8, status: 'failed', interrupted_write: false, content_name: 'Failed.mkv', source_name: '来源', clearable: true},
                    ];
                }""")
                page.locator('#lmRefreshBtn').click()
                page.locator('#appMessageClose').click()
                page.locator('#lmTabReviewBtn').click()
                recovery = page.locator('#lmReviewList [data-retry="7"]')
                recovery.wait_for()
                self.assertEqual(recovery.inner_text(), '核验重试')
                self.assertEqual(page.locator('#lmReviewList [data-review-task="7"]').count(), 0)
                recovery.click()
                self.assertTrue(page.locator('#appConfirmSubmit').is_disabled())
                page.locator('#appConfirmCancel').click()
                self.assertEqual(page.evaluate('window.__lmFixture.retries'), [])
                page.locator('#lmTabTasksBtn').click()
                page.locator('#lmTaskList [data-retry="7"]').click()
                page.locator('#appConfirmVerifyInput').fill('RETRY')
                page.locator('#appConfirmSubmit').click()
                page.wait_for_function('window.__lmFixture.retries.length === 1')
                self.assertEqual(page.evaluate('window.__lmFixture.retries[0].body'), {'confirm_interrupted_write': True})
                page.locator('#lmTaskList [data-retry="8"]').click()
                page.wait_for_function('window.__lmFixture.retries.length === 2')
                self.assertEqual(page.evaluate('window.__lmFixture.retries[1].body'), {})
                self.assertEqual(unexpected, [])
                self.assertEqual(errors, [])

    def test_task_detail_groups_rollback_and_replacement_by_attempt(self):
        for width in (320, 1280):
            with self.subTest(width=width), self.make_page(width) as (page, unexpected, errors):
                page.evaluate("""() => {
                    const task = {id: 9, status: 'completed', content_name: 'Archived.mkv'};
                    const step = (attempt, step_index, status) => ({
                        attempt, step_index, status, action: 'rename', current_attempt: attempt === 2,
                    });
                    const resources = window.__lmFixture.resources;
                    resources.tasks.tasks = [task];
                    resources['9'] = {task, items: [], steps: [
                        step(1, 1, 'rolled_back'), step(1, 2, 'failed'),
                        step(2, 1, 'completed'), step(2, 2, 'completed'),
                    ]};
                }""")
                page.locator('#lmRefreshBtn').click()
                page.locator('#appMessageClose').click()
                page.locator('#lmTabTasksBtn').click()
                page.locator('[data-task-detail="9"]').click()
                modal = page.locator('#lmTaskDetailModal')
                modal.get_by_text('第 2 次执行').wait_for()
                self.assertIn('历史尝试', modal.inner_text())
                self.assertIn('当前尝试', modal.inner_text())
                groups = modal.locator('.lm-task-step-list')
                self.assertEqual(groups.count(), 2)
                self.assertIn('已回滚', groups.nth(0).inner_text())
                self.assertIn('失败', groups.nth(0).inner_text())
                self.assertEqual(groups.nth(1).get_by_text('已完成', exact=False).count(), 2)
                for group in groups.all():
                    self.assertEqual(group.locator('.lm-task-step-index').all_text_contents(), ['1', '2'])
                    self.assertTrue(group.evaluate('node => node.scrollWidth <= node.clientWidth'))
                self.assertEqual(unexpected, [])
                self.assertEqual(errors, [])

    def test_completed_qb_archive_retries_only_seed_removal(self):
        for width in (320, 1280):
            with self.subTest(width=width), self.make_page(width) as (page, unexpected, errors):
                page.evaluate("""() => {
                    window.__lmFixture.resources.tasks.tasks = [
                        {id: 9, status: 'completed', qb_retirement_retryable: true, content_name: 'Archived.mkv'},
                    ];
                }""")
                page.locator('#lmRefreshBtn').click()
                page.locator('#appMessageClose').click()
                page.locator('#lmTabReviewBtn').click()
                retry = page.locator('#lmReviewList [data-retry-qb-removal="9"]')
                retry.click()
                self.assertIn('保留文件', page.locator('#appConfirmModal').inner_text())
                page.locator('#appConfirmCancel').click()
                self.assertEqual(page.evaluate('window.__lmFixture.retries'), [])
                page.locator('#lmTabTasksBtn').click()
                page.locator('#lmTaskList [data-retry-qb-removal="9"]').click()
                page.locator('#appConfirmSubmit').click()
                page.wait_for_function('window.__lmFixture.retries.length === 1')
                self.assertEqual(page.evaluate('window.__lmFixture.retries'), [
                    {'path': '/api/local-media/tasks/9/retry-qb-removal', 'body': {}},
                ])
                page.locator('#appMessageModal').wait_for(state='visible')
                self.assertIn('待核对', page.locator('#appMessageTitle').inner_text())
                page.locator('#appMessageClose').click()
                page.locator('#lmTaskList [data-retry-qb-removal="9"]').click()
                page.locator('#appConfirmSubmit').click()
                page.locator('#lmTaskList [data-retry-qb-removal="9"]').wait_for(state='detached')
                self.assertEqual(page.evaluate('window.__lmFixture.retries.length'), 2)
                self.assertIn('已完成', page.locator('#lmTaskList [data-task-row="9"]').inner_text())
                self.assertFalse(page.evaluate('document.documentElement.scrollWidth > innerWidth'))
                self.assertEqual((unexpected, errors), ([], []))

    @staticmethod
    def start_execute(page, count=1):
        page.locator('#lmExecuteBtn').click()
        page.locator('#appConfirmSubmit').click()
        page.wait_for_function('count => window.__lmFixture.executes.length === count', arg=count)

    @staticmethod
    def plan_snapshot(page):
        return page.evaluate("""() => ({
            detail: document.querySelector('#lmScrapeDetail').innerHTML,
            path: document.querySelector('#lmScrapeItemPath').textContent,
            summary: document.querySelector('#lmPlanSummary').textContent,
            target: document.querySelector('#lmScrapeTarget').textContent,
            label: document.querySelector('#lmExecuteBtn').textContent,
            disabled: document.querySelector('#lmExecuteBtn').disabled,
            hasPlan: document.querySelector('.lm-scrape-dialog').classList.contains('has-plan'),
            bounds: document.querySelector('#lmScrapeDetail').getBoundingClientRect().toJSON(),
        })""")

    @staticmethod
    def release_execute(page, outcome, index=0, *, in_current_modal=False):
        page.evaluate("""({outcome, index}) => {
            const result = outcome === 'error' ? {error: '执行请求失败'} : outcome === 'repreview'
                ? {status: 'requires_manual', repreview_required: true, preview: {reason: '原计划需重新确认'}}
                : {status: 'completed', moved: ['media.mp4'], deleted_junk: []};
            window.__lmFixture.executes[index](result, outcome === 'error' ? 503 : 200);
        }""", {'outcome': outcome, 'index': index})
        if outcome == 'repreview' and in_current_modal:
            page.get_by_role('button', name='重新预览', exact=True).wait_for()
        else:
            page.locator('.app-toast-message').last.wait_for()

    def assert_plan_unchanged(self, page, before):
        self.assertTrue(page.locator('#lmScrapeModal').is_visible())
        self.assertEqual(self.plan_snapshot(page), before)
        self.assertTrue(page.locator('#lmScrapeCloseBtn').evaluate('node => document.activeElement === node'))
        self.assertTrue(page.locator('.app-toast-message').last.evaluate("""node => {
            const rect = node.getBoundingClientRect();
            return node.closest('.app-toast').contains(document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
        }"""), '真实 toast 必须显示在新刮削弹窗上方')

    def test_desktop_movie_searchbar_collapses_hidden_episode_column(self):
        page, unexpected, errors = self.enterContext(self.make_page(1440))
        self.open_plan(page, 0)
        self.assertTrue(page.locator('#lmScrapeEpisodeFields').is_hidden())
        bar = page.locator('.lm-scrape-searchbar')
        box, search, auto = bar.bounding_box(), page.locator('#lmSearchBtn').bounding_box(), page.locator('#lmAutoPreviewBtn').bounding_box()
        assert box and search and auto
        padding = bar.evaluate('node => parseFloat(getComputedStyle(node).paddingRight)')
        # 隐藏的季集列曾把“自动匹配”拉到 300px 以上，并在搜索按钮右侧留出空列。
        self.assertAlmostEqual(box['x'] + box['width'] - padding, search['x'] + search['width'], delta=1)
        self.assertLessEqual(auto['width'], 140)
        self.assertEqual((unexpected, errors), ([], []))

    def test_late_execution_receipts_keep_new_plan_and_focus(self):
        for width in (1280, 390):
            for outcome in ('completed', 'error', 'repreview'):
                with self.subTest(width=width, outcome=outcome), self.make_page(width) as (page, unexpected, errors):
                    self.open_plan(page, 0)
                    self.start_execute(page)
                    page.locator('#lmScrapeCloseBtn').click()
                    self.open_plan(page, 1)
                    page.locator('#lmScrapeCloseBtn').focus()
                    before = self.plan_snapshot(page)
                    self.release_execute(page, outcome)
                    if outcome != 'error':
                        page.wait_for_function("window.__lmFixture.calls.filter(c => c.path === '/api/local-media/items').length > 1")
                    self.assert_plan_unchanged(page, before)
                    toast = page.locator('.app-toast-message').last.inner_text()
                    self.assertIn('A.mp4', toast)
                    self.assertIn({'completed': '已移动 1 项', 'error': '整理失败', 'repreview': '原计划需重新确认'}[outcome], toast)
                    self.assertEqual(page.evaluate("window.__lmFixture.calls.filter(c => c.path === '/api/local-media/execute').map(c => c.body)"),
                                     [{'inspection_id': '/fixture/A.mp4', 'preview_digest': 'digest:/fixture/A.mp4:1'}])
                    self.assertEqual((unexpected, errors), ([], []))

    def test_old_receipt_cannot_release_another_plan_execution(self):
        for width in (1280, 390):
            for outcome in ('completed', 'error', 'repreview'):
                with self.subTest(width=width, outcome=outcome), self.make_page(width) as (page, unexpected, errors):
                    self.open_plan(page, 0)
                    self.start_execute(page)
                    page.locator('#lmScrapeCloseBtn').click()
                    self.open_plan(page, 1)
                    self.start_execute(page, 2)
                    page.locator('#lmScrapeCloseBtn').focus()
                    before = self.plan_snapshot(page)
                    self.assertTrue(before['disabled'])
                    self.assertIn('整理中', before['label'])
                    self.release_execute(page, outcome)
                    self.assert_plan_unchanged(page, before)
                    self.assertEqual(page.evaluate('window.__lmFixture.executes.length'), 2)
                    self.release_execute(page, 'completed', 1)
                    page.locator('#lmScrapeModal').wait_for(state='hidden')
                    self.assertIn('B.mp4', page.locator('.app-toast-message').last.inner_text())
                    self.assertEqual(page.evaluate('window.__lmFixture.executes.length'), 2)
                    self.assertEqual((unexpected, errors), ([], []))

    def test_same_file_reopen_and_new_preview_keep_their_own_plan(self):
        for width in (1280, 390):
            for change in ('reopen', 'preview'):
                with self.subTest(width=width, change=change), self.make_page(width) as (page, unexpected, errors):
                    self.open_plan(page, 0)
                    self.start_execute(page)
                    if change == 'reopen':
                        page.locator('#lmScrapeCloseBtn').click()
                        self.open_plan(page, 0)
                    else:
                        bounds = page.locator('#lmScrapeDetail').bounding_box()
                        page.evaluate('window.__lmFixture.holdPreview = true')
                        page.locator('#lmAutoPreviewBtn').click()
                        page.wait_for_function('window.__lmFixture.previews.length === 1')
                        self.assertIn('has-plan', page.locator('.lm-scrape-dialog').get_attribute('class') or '')
                        self.assertEqual(page.locator('#lmScrapeDetail').bounding_box(), bounds)
                        page.evaluate('window.__lmFixture.previews[0]()')
                        page.wait_for_function("!document.querySelector('#lmExecuteBtn').disabled")
                    page.locator('#lmScrapeCloseBtn').focus()
                    before = self.plan_snapshot(page)
                    self.assertIn('.2', before['target'])
                    self.assertIn('确认并开始整理', before['label'])
                    self.release_execute(page, 'completed')
                    self.assert_plan_unchanged(page, before)
                    self.assertEqual(page.evaluate('window.__lmFixture.executes.length'), 1)
                    self.assertEqual((unexpected, errors), ([], []))

    def test_success_refresh_delay_and_resource_failure_keep_new_plan(self):
        for width in (1280, 390):
            for failed in ([], ['sources'], ['sources', 'tasks', 'items']):
                with self.subTest(width=width, failed=failed), self.make_page(width) as (page, unexpected, errors):
                    self.open_plan(page, 0)
                    self.start_execute(page)
                    page.evaluate('window.__lmFixture.holdRefresh = true')
                    self.release_execute(page, 'completed')
                    page.wait_for_function('window.__lmFixture.refreshes.length === 3')
                    page.locator('#lmScrapeModal').wait_for(state='hidden')
                    self.open_plan(page, 1)
                    page.locator('#lmScrapeCloseBtn').focus()
                    before = self.plan_snapshot(page)
                    page.evaluate("""failed => {
                        window.__lmFixture.failResources = failed;
                        window.__lmFixture.holdRefresh = false;
                        window.__lmFixture.refreshes.splice(0).forEach(release => release());
                    }""", failed)
                    page.evaluate('() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
                    self.assert_plan_unchanged(page, before)
                    messages = page.locator('.app-toast-message').all_text_contents()
                    self.assertTrue(any('A.mp4' in text and '整理完成' in text and '已移动 1 项' in text for text in messages))
                    self.assertFalse(any('整理失败' in text for text in messages))
                    if failed:
                        self.assertIn('刷新失败', page.locator('#lmRefreshBtn').get_attribute('title') or '')
                    self.assertEqual(page.evaluate('window.__lmFixture.executes.length'), 1)
                    self.assertEqual((unexpected, errors), ([], []))

    def test_current_repreview_invalidates_plan_and_current_error_restores_retry(self):
        for width in (1280, 390):
            for outcome in ('repreview', 'error'):
                with self.subTest(width=width, outcome=outcome), self.make_page(width) as (page, unexpected, errors):
                    self.open_plan(page, 0)
                    self.start_execute(page)
                    self.release_execute(page, outcome, in_current_modal=True)
                    self.assertTrue(page.locator('#lmScrapeModal').is_visible())
                    self.assertEqual(page.locator('#lmExecuteBtn').is_disabled(), outcome == 'repreview')
                    self.assertIn('确认并开始整理', page.locator('#lmExecuteBtn').inner_text())
                    self.assertEqual('has-plan' in (page.locator('.lm-scrape-dialog').get_attribute('class') or ''), outcome != 'repreview')
                    self.assertEqual(page.evaluate('window.__lmFixture.executes.length'), 1)
                    self.assertEqual((unexpected, errors), ([], []))
