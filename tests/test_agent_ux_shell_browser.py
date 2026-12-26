"""真实 Jinja/base 外壳的 Agent 布局回归；所有浏览器请求只由本地夹具处理。"""
from __future__ import annotations

import json
import mimetypes
import os
import unittest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Browser
from urllib.parse import unquote, urlsplit

from tests import test_agent_kernel_browser as browser_support
from tests import test_agent_page as page_support
from tests.support import InitializedWebTestCase


@unittest.skipIf(browser_support.sync_playwright is None, '系统环境未安装 Playwright')
class AgentShellBrowserCase(InitializedWebTestCase):
    browser: Browser
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from app import database as db

        db.init_db()
        case = page_support.AgentPageTests('test_authenticated_agent_renders_stable_semantic_shell')
        try:
            case.setUp()
            try:
                case._login()
                response = case.client.get('/agent', follow_redirects=False)
                if response.status_code != 200:
                    raise AssertionError(f'Agent 页面夹具加载失败: {response.status_code}')
                cls.html = response.text
            finally:
                case.tearDown()
        finally:
            if not case.doCleanups():
                raise AssertionError('页面夹具注册清理失败')
        browser_support.AgentKernelBrowserTests.setUpClass.__func__(cls)
        cls.static_root = Path(os.getenv('MEDIAFLUX_BROWSER_STATIC_ROOT') or browser_support.ROOT / 'app/static').resolve()

    def make_shell(self, viewport, *, history, next_actions=None):
        context = self.browser.new_context(viewport=viewport)
        self.addCleanup(context.close)
        unexpected = []
        errors = []
        assets = {}

        def route(request):
            url = urlsplit(request.request.url)
            path = unquote(url.path)
            if url.netloc == 'testserver' and path == '/agent':
                request.fulfill(status=200, content_type='text/html', body=self.html)
                return
            if url.netloc == 'testserver' and path.startswith('/static/'):
                asset = (self.static_root / path.removeprefix('/static/')).resolve()
                if asset.is_relative_to(self.static_root) and asset.is_file():
                    assets.setdefault(path, asset.read_bytes())
                    request.fulfill(status=200, content_type=mimetypes.guess_type(str(asset))[0] or 'application/octet-stream', body=assets[path])
                    return
            unexpected.append(request.request.url)
            request.abort()

        context.route('**/*', route)
        context.route_web_socket('**/*', lambda websocket: websocket.close())
        config = {
            'sessions': {'draft_scope': 'a' * 64, 'sessions': [
                {'session_id': 'session_shell_0000000001', 'title': '媒体库排障', 'message_count': 3},
            ] if history else []},
            'nextActionsDelayMs': 250,
            'nextActions': {'snapshot_status': 'attention', 'actions': next_actions if next_actions is not None else [
                {'id': f'action-{i}', 'title': f'查看待办 {i}', 'description': '仅查看本地记录', 'prompt': f'查看待办 {i}'} for i in range(3)
            ]},
        }
        mock = browser_support.MOCK_FETCH.replace('window.renderLucideIcons = () => {};', '')
        context.add_init_script(f'({mock})({json.dumps(config, ensure_ascii=False)});')
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto('http://testserver/agent')
        page.wait_for_function("document.querySelector('#agentSessionList').getAttribute('aria-busy') === 'false'")
        return page, unexpected, errors



class AgentUXShellBrowserTests(AgentShellBrowserCase):
    def test_two_quick_checks_stay_centered_with_their_own_draft_controls(self):
        actions = [
            {'id': 'review_strm', 'title': '检查 STRM 失败项', 'prompt': '分析 STRM 同步失败项'},
            {'id': 'review_local_media', 'title': '检查本地媒体', 'prompt': '诊断本地媒体'},
        ]
        for width in (1360, 390, 320):
            with self.subTest(width=width):
                page, unexpected, errors = self.make_shell({'width': width, 'height': 869}, history=False, next_actions=actions)
                page.wait_for_function("document.querySelector('#agentStartActions').getAttribute('aria-busy') === 'false'")
                page.evaluate('async () => { await document.fonts.ready; }')
                composer = page.locator('#agentComposer').bounding_box()
                assert composer is not None
                pairs = []
                for action in actions:
                    group = page.get_by_role('group', name=action['title'], exact=True)
                    check = group.get_by_role('button', name='只读检查：' + action['title'], exact=True)
                    draft = group.get_by_role('button', name='填入草稿：' + action['title'], exact=True)
                    left, right = check.bounding_box(), draft.bounding_box()
                    assert left and right
                    self.assertAlmostEqual(left['x'] + left['width'], right['x'], delta=.5)
                    self.assertAlmostEqual(left['y'], right['y'], delta=.5)
                    self.assertGreaterEqual(min(left['height'], right['width'], right['height']), 44)
                    self.assertTrue(check.locator('span').evaluate('e => e.scrollWidth <= e.clientWidth'))
                    pairs.append((left['x'], right['x'] + right['width'], left['y']))
                self.assertAlmostEqual(pairs[0][0] + pairs[1][1], 2 * composer['x'] + composer['width'], delta=1)
                if width == 1360:
                    self.assertEqual(pairs[0][2], pairs[1][2])
                    self.assertLess(pairs[0][1], pairs[1][0])
                else:
                    self.assertEqual(pairs[0][:2], pairs[1][:2])
                    self.assertLess(pairs[0][2] + 44, pairs[1][2])
                page.get_by_role('button', name='只读检查：检查本地媒体').focus()
                page.keyboard.press('Tab')
                self.assertTrue(page.get_by_role('button', name='填入草稿：检查本地媒体').evaluate(
                    'node => node === document.activeElement && getComputedStyle(node).outlineStyle !== "none"'
                ))
                page.keyboard.press('Enter')
                self.assertEqual(page.locator('#agentPrompt').input_value(), '诊断本地媒体')
                self.assertFalse(page.evaluate("window.__kernelCalls.some(c => c.url === '/api/agent/query')"))
                self.assertEqual((unexpected, errors), ([], []))

    def test_empty_telegram_notice_stays_compact_when_switching_conversations(self):
        for viewport in ({'width': 1920, 'height': 1080}, {'width': 390, 'height': 844}, {'width': 320, 'height': 568}):
            with self.subTest(viewport=viewport):
                page, unexpected, errors = self.make_shell(viewport, history=False)
                page.evaluate("""() => {
                    const cfg = window.__kernelConfig;
                    cfg.sessions.main_session_id = 'session_shell_0000000001';
                    cfg.sessionDetails = {session_shell_0000000001: {
                        messages: [{role: 'assistant', content: 'Web 会话回复'}],
                    }};
                    cfg.channels = [
                        {key: 'c'.repeat(32), title: '新对话'},
                        {key: 'd'.repeat(32), title: '有消息的话题'},
                    ];
                    cfg.channelDetails = {
                        ['c'.repeat(32)]: {read_only: true, messages: []},
                        ['d'.repeat(32)]: {read_only: true, messages: [{role: 'assistant', content: 'Telegram 会话回复'}]},
                    };
                }""")
                browser_support.open_sessions(page)
                page.locator(f'[data-channel-open="{"c" * 32}"]').click()
                browser_support.wait_rail_settled(page)
                page.locator('.agent-console.is-channel.is-empty').wait_for()
                notice = page.locator('#agentChannelNotice')
                bounds = notice.bounding_box()
                console = page.locator('.agent-console').bounding_box()
                assert bounds is not None and console is not None
                self.assertLess(bounds['height'], 130)
                self.assertLessEqual(abs(bounds['y'] + bounds['height'] / 2 - console['y'] - console['height'] / 2), 1)
                self.assertLessEqual(bounds['width'], min(700, viewport['width'] - 40))
                self.assertEqual(notice.locator('strong').inner_text(), '暂无可显示的消息')
                self.assertNotIn('已从 Telegram 同步', notice.inner_text())
                self.assertTrue(page.locator('#agentComposer').is_hidden())
                self.assertTrue(page.locator('.agent-empty-intro').is_hidden())
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), viewport['width'])
                if output := os.getenv('MEDIAFLUX_UI_SCREENSHOTS'):
                    page.screenshot(path=str(Path(output) / f'telegram-empty-{viewport["width"]}.png'))

                browser_support.open_sessions(page)
                self.assertEqual(page.locator('#agentChannels').get_attribute('aria-label'), 'Telegram')
                self.assertEqual(page.locator('#agentChannels .agent-session-group-title').inner_text(), 'Telegram')
                page.locator(f'[data-channel-open="{"d" * 32}"]').click()
                browser_support.wait_rail_settled(page)
                page.get_by_text('Telegram 会话回复', exact=True).wait_for()
                self.assertEqual(notice.locator('strong').inner_text(), '只能查看')
                self.assertIn('已从 Telegram 同步', notice.inner_text())
                self.assertTrue(page.locator('#agentComposer').is_hidden())
                bounds = notice.bounding_box()
                assert bounds is not None
                self.assertLess(bounds['height'], 130)
                self.assertGreater(bounds['y'], console['y'] + console['height'] / 2)

                browser_support.open_sessions(page)
                page.locator(f'[data-channel-open="{"c" * 32}"]').click()
                page.locator('.agent-console.is-channel.is-empty').wait_for()
                self.assertEqual(notice.locator('strong').inner_text(), '暂无可显示的消息')
                browser_support.open_sessions(page)
                page.locator('#agentMainChat').click()
                browser_support.wait_rail_settled(page)
                page.get_by_text('Web 会话回复', exact=True).wait_for()
                self.assertTrue(notice.is_hidden())
                self.assertTrue(page.locator('#agentComposer').is_visible())
                self.assertEqual(unexpected, [])
                self.assertEqual(errors, [])

    def test_real_shell_keeps_composer_centered_and_auxiliary_content_separate(self):
        for viewport in ({'width': 1280, 'height': 800}, {'width': 390, 'height': 844}, {'width': 320, 'height': 360}):
            for history in (False, True):
                with self.subTest(viewport=viewport, history=history):
                    page, unexpected, errors = self.make_shell(viewport, history=history)
                    before = page.locator('#agentComposer').bounding_box()
                    assert before is not None
                    page.wait_for_function("document.querySelector('#agentStartActions').getAttribute('aria-busy') === 'false'")
                    page.evaluate('async () => { await document.fonts.ready; }')
                    after = page.locator('#agentComposer').bounding_box()
                    assert after is not None
                    workspace = page.locator('.agent-workbench').bounding_box()
                    assert workspace is not None
                    console = page.locator('.agent-console').bounding_box()
                    assert console is not None
                    self.assertLessEqual(abs(console['height'] - workspace['height']), 0.5)
                    self.assertLessEqual(abs(after['y'] + after['height'] / 2 - workspace['y'] - workspace['height'] / 2), 0.5)
                    self.assertLessEqual(abs(before['y'] - after['y']), 0.5)
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), viewport['width'])
                    self.assertEqual(page.locator('#agentResponseStatus').evaluate('(node) => getComputedStyle(node).position'), 'absolute')
                    drawer = page.locator('#toggleAgentRail').is_visible()
                    browser_support.open_sessions(page)
                    self.assertEqual(page.locator('#agent-session-heading').inner_text(), '会话')
                    self.assertTrue(page.locator('#agentMainChat').is_visible())
                    if drawer:
                        self.assertTrue(page.locator('#agent-session-heading').evaluate('(node) => document.activeElement === node'))
                    self.assertEqual(page.locator('.agent-session-item').count(), 1 if history else 0)
                    self.assertEqual(unexpected, [])
                    self.assertEqual(errors, [])


class AgentSessionStopBrowserTests(AgentShellBrowserCase):
    def session_stop_shell(self, viewport, snapshot=None):
        page, unexpected, errors = self.make_shell(viewport, history=True)
        page.evaluate("""snapshot => {
            const id = 'session_shell_0000000001';
            window.__kernelConfig.sessionDetails = {[id]: {
                messages: [{role: 'assistant', content: '已保存的任务结果。'}],
                active_turn: {request_id: 'shell-request', turn_id: 'shell-turn', generation: 1, status: 'running', protected: false},
                ...snapshot,
            }};
            window.__sessionStopCalls = [];
            window.__sessionStopResolvers = [];
            window.__stopResult = {ok: true, status: 'stopped', stopped: true, model_turn: 'not_running'};
            window.__stopHttpStatus = 200;
            const original = window.fetch;
            window.fetch = async (url, options = {}) => {
                if (new URL(String(url), location.href).pathname !== '/api/agent/session/stop') return original(url, options);
                const body = JSON.parse(options.body);
                window.__sessionStopCalls.push(body);
                return new Promise(resolve => {
                    window.__completeSessionStop = () => {
                        Object.assign(window.__kernelConfig.sessionDetails[body.session_id] ||= {}, window.__stopSnapshot || {});
                        resolve(new Response(JSON.stringify(window.__stopResult), {
                            status: window.__stopHttpStatus, headers: {'Content-Type': 'application/json'},
                        }));
                    };
                    window.__sessionStopResolvers.push(window.__completeSessionStop);
                });
            };
        }""", snapshot or {})
        browser_support.open_sessions(page)
        page.locator('[data-session-open="session_shell_0000000001"]').click()
        page.locator('.agent-message-assistant').first.wait_for()
        page.evaluate('async () => { await document.fonts.ready; }')
        self.assertEqual(page.locator('#agentStopSession').count(), 1)
        self.assertEqual(page.locator('#agentStop').count(), 0)
        return page, unexpected, errors

    def test_pending_stop_does_not_block_another_session_or_apply_its_late_receipt(self):
        for width in (1280, 390):
            for status in (200, 503):
                with self.subTest(width=width, status=status):
                    page, unexpected, errors = self.session_stop_shell({'width': width, 'height': 844})
                    page.locator('#agentStopSession').click()
                    browser_support.open_sessions(page)
                    page.locator('#agentNewSession').click()
                    page.locator('#agentPrompt').fill('B的新消息')
                    send = page.locator('#agentSend')
                    self.assertTrue(send.is_visible(), 'A 的 stop 挂起不得遮住 B 的发送入口')
                    self.assertTrue(send.is_enabled())
                    page.evaluate('window.__kernelConfig.holdQueryOpen = true')
                    page.locator('#agentPrompt').press('Enter')
                    page.wait_for_function("window.__kernelCalls.filter(c => c.url === '/api/agent/query').length === 1")
                    query = page.evaluate("JSON.parse(window.__kernelCalls.find(c => c.url === '/api/agent/query').body)")
                    self.assertNotEqual(query['session_id'], 'session_shell_0000000001')
                    page.locator('#agentPrompt').fill('B保留的草稿')
                    before = page.locator('#agentTranscript').inner_text()
                    page.evaluate("""status => {
                        window.__stopHttpStatus = status;
                        window.__stopResult = status === 200 ? {ok: true, status: 'stopped', stopped: true} : {error: 'A停止失败'};
                        window.__sessionStopResolvers[0]();
                    }""", status)
                    page.wait_for_timeout(100)
                    self.assertEqual(page.locator('#agentTranscript').inner_text(), before)
                    self.assertEqual(page.locator('#agentPrompt').input_value(), 'B保留的草稿')
                    self.assertEqual(page.evaluate("window.__kernelCalls.filter(c => c.url === '/api/agent/query').length"), 1)
                    self.assertNotIn('停止', page.locator('#agentResponseStatus').inner_text())
                    self.assertEqual(len(page.evaluate('window.__sessionStopCalls')), 1)
                    self.assertEqual((unexpected, errors), ([], []))

    def test_late_stop_cannot_release_another_sessions_pending_stop(self):
        for width in (1280, 390):
            for status in (200, 503):
                with self.subTest(width=width, status=status):
                    page, unexpected, errors = self.session_stop_shell({'width': width, 'height': 844})
                    button = page.locator('#agentStopSession')
                    button.click()
                    browser_support.open_sessions(page)
                    page.locator('#agentNewSession').click()
                    page.evaluate('window.__kernelConfig.holdQueryOpen = true')
                    page.locator('#agentPrompt').fill('B自己的任务')
                    page.locator('#agentPrompt').press('Enter')
                    page.wait_for_function("window.__kernelCalls.some(c => c.url === '/api/agent/query')")
                    query = page.evaluate("JSON.parse(window.__kernelCalls.find(c => c.url === '/api/agent/query').body)")
                    button.click()
                    button.evaluate("node => node.dispatchEvent(new MouseEvent('click', {bubbles: true}))")
                    page.locator('#agentPrompt').fill('B自己的草稿')
                    page.locator('#agentPrompt').press('Enter')
                    status_before = page.locator('#agentResponseStatus').inner_text()
                    page.evaluate("""status => {
                        window.__stopHttpStatus = status;
                        window.__sessionStopResolvers[0]();
                    }""", status)
                    page.wait_for_timeout(100)
                    self.assertTrue(button.is_disabled(), 'A 的迟到释放不得解锁 B 的 stop')
                    self.assertEqual(button.get_attribute('aria-busy'), 'true')
                    self.assertEqual(page.locator('#agentResponseStatus').inner_text(), status_before)
                    self.assertEqual(page.locator('#agentPrompt').input_value(), 'B自己的草稿')
                    self.assertEqual(page.evaluate('window.__sessionStopCalls'), [
                        {'session_id': 'session_shell_0000000001'}, {'session_id': query['session_id']},
                    ])
                    page.evaluate("""query => {
                        window.__stopHttpStatus = 200;
                        window.__stopSnapshot = {active_turn: null, pending_effect_count: 0,
                            messages: [{role: 'user', content: query.message}],
                            last_turn: {request_id: query.request_id, turn_id: `turn-${query.request_id}`,
                                status: 'cancelled', message: 'B已核实停止'}};
                        window.__sessionStopResolvers[1]();
                    }""", query)
                    button.wait_for(state='hidden')
                    self.assertTrue(page.locator('#agentSend').is_enabled())
                    self.assertEqual(page.locator('#agentPrompt').input_value(), 'B自己的草稿')
                    self.assertEqual(page.evaluate("window.__kernelCalls.filter(c => c.url === '/api/agent/query').length"), 1)
                    self.assertEqual((unexpected, errors), ([], []))

    def test_returning_to_completed_session_waits_for_its_pending_stop_before_query(self):
        for width in (1280, 390):
            with self.subTest(width=width):
                page, unexpected, errors = self.session_stop_shell({'width': width, 'height': 844})
                page.locator('#agentStopSession').click()
                browser_support.open_sessions(page)
                page.locator('#agentNewSession').click()
                page.evaluate('window.__kernelConfig.holdQueryOpen = true')
                page.locator('#agentPrompt').fill('B任务')
                page.locator('#agentPrompt').press('Enter')
                page.wait_for_function("window.__kernelCalls.some(c => c.url === '/api/agent/query')")
                page.locator('#agentStopSession').click()
                page.evaluate("""() => {
                    Object.assign(window.__kernelConfig.sessionDetails.session_shell_0000000001, {
                        active_turn: null, messages: [{role: 'assistant', content: 'A原轮次已完成'}],
                        last_turn: {request_id: 'shell-request', turn_id: 'shell-turn', status: 'completed'},
                    });
                }""")
                browser_support.open_sessions(page)
                page.locator('[data-session-open="session_shell_0000000001"]').click()
                page.get_by_text('A原轮次已完成', exact=True).wait_for()
                page.locator('#agentPrompt').fill('A新任务必须等旧停止回执')
                self.assertTrue(page.locator('#agentSend').is_disabled(), '旧 stop 按 session_id 生效，不能先发新轮次')
                self.assertTrue(page.locator('#agentStopSession').is_disabled())
                self.assertEqual(page.locator('[data-agent-action-key]').count(), 3)
                self.assertTrue(page.locator('[data-agent-action-key]').evaluate_all('buttons => buttons.every(button => button.disabled)'))
                page.locator('#agentPrompt').press('Enter')
                self.assertEqual(page.evaluate("window.__kernelCalls.filter(c => c.url === '/api/agent/query').length"), 1)
                self.assertEqual(len(page.evaluate('window.__sessionStopCalls')), 2)
                status_before = page.locator('#agentResponseStatus').inner_text()
                page.evaluate('window.__sessionStopResolvers[0]()')
                page.wait_for_function("!document.querySelector('#agentSend').disabled")
                self.assertEqual(page.locator('#agentResponseStatus').inner_text(), status_before)
                self.assertEqual(page.locator('#appToastContainer').inner_text(), '')
                page.locator('#agentPrompt').press('Enter')
                page.wait_for_function("window.__kernelCalls.filter(c => c.url === '/api/agent/query').length === 2")
                self.assertEqual(page.evaluate("JSON.parse(window.__kernelCalls.filter(c => c.url === '/api/agent/query')[1].body).session_id"),
                                 'session_shell_0000000001')
                self.assertEqual(len(page.evaluate('window.__sessionStopCalls')), 2)
                self.assertEqual((unexpected, errors), ([], []))

    def test_send_stop_share_rightmost_slot_without_layout_shift(self):
        for width, height in ((320, 667), (390, 844), (1280, 800)):
            with self.subTest(width=width):
                page, unexpected, errors = self.session_stop_shell({'width': width, 'height': height})
                stop = page.locator('#agentStopSession')
                send = page.locator('#agentSend')
                self.assertTrue(stop.is_visible())
                self.assertTrue(send.is_hidden())
                slot = page.locator('.agent-submit-slot')
                self.assertEqual(slot.locator('button:visible').count(), 1)
                self.assertTrue(slot.locator('#agentCancelMagnet').is_hidden())
                self.assertEqual(stop.locator('..').get_attribute('class'), 'agent-submit-slot')
                self.assertEqual(stop.locator('svg').get_attribute('data-lucide'), 'square')
                expected_color = stop.evaluate("node => { const probe = document.createElement('span'); probe.style.color = 'var(--danger)'; node.append(probe); const color = getComputedStyle(probe).color; probe.remove(); return color; }")
                self.assertEqual(stop.evaluate('(node) => getComputedStyle(node).color'), expected_color)
                if output := os.getenv('MEDIAFLUX_UI_SCREENSHOTS'):
                    page.locator('#agentComposer').screenshot(path=str(Path(output) / f'stop-{width}.png'))
                page.locator('#agentPrompt').fill('未发送的草稿')
                page.mouse.move(0, 0)
                bounds = [page.locator(selector).bounding_box() for selector in ('#agentComposer', '.agent-submit-slot')]
                stop.focus()
                page.keyboard.press('Enter')
                page.wait_for_function("document.querySelector('#agentStopSession').disabled")
                stop.evaluate("node => node.dispatchEvent(new MouseEvent('click', {bubbles: true}))")
                page.locator('#agentPrompt').press('Enter')
                self.assertEqual(page.evaluate('window.__sessionStopCalls'), [{'session_id': 'session_shell_0000000001'}])
                page.evaluate("""() => {
                    window.__stopSnapshot = {active_turn: null, pending_effect_count: 0,
                        last_turn: {request_id: 'shell-request', turn_id: 'shell-turn', status: 'cancelled', message: '已停止'}};
                    window.__completeSessionStop();
                }""")
                stop.wait_for(state='hidden')
                self.assertTrue(send.is_visible())
                self.assertEqual(slot.locator('button:visible').count(), 1)
                self.assertTrue(slot.locator('#agentCancelMagnet').is_hidden())
                self.assertTrue(send.is_enabled())
                self.assertEqual(page.locator('#agentPrompt').input_value(), '未发送的草稿')
                page.mouse.move(0, 0)
                page.evaluate('() => Promise.all(document.getAnimations().map(a => a.finished.catch(() => {})))')
                for selector, before in zip(('#agentComposer', '.agent-submit-slot'), bounds):
                    assert before is not None
                    after = page.locator(selector).bounding_box()
                    assert after is not None
                    for key in ('x', 'y', 'width', 'height'):
                        self.assertAlmostEqual(before[key], after[key], delta=0.5)
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                self.assertNotIn('/api/agent/query', [call['url'] for call in page.evaluate('window.__kernelCalls')])
                self.assertEqual(unexpected, [])
                self.assertEqual(errors, [])

    def test_idle_background_wait_keeps_sending_available_and_can_be_stopped(self):
        for width in (320, 390, 1280):
            with self.subTest(width=width):
                page, unexpected, errors = self.session_stop_shell({'width': width, 'height': 844}, {
                    'active_turn': None, 'pending_effect_count': 1,
                    'last_turn': {'request_id': 'background', 'turn_id': 'background-turn', 'status': 'waiting'},
                })
                stop = page.get_by_role('button', name='停止任务')
                send = page.locator('#agentSend')
                slot = page.locator('.agent-submit-slot')
                self.assertTrue(stop.is_enabled())
                self.assertTrue(send.is_hidden())
                slot_bounds = slot.bounding_box()
                assert slot_bounds is not None
                page.locator('#agentPrompt').fill('继续问一个问题')
                self.assertTrue(send.is_visible())
                self.assertTrue(send.is_enabled())
                stop_bounds, send_bounds = stop.bounding_box(), send.bounding_box()
                assert stop_bounds is not None
                assert send_bounds is not None
                expected_size = 44 if width <= 680 else 38
                for bounds in (stop_bounds, send_bounds):
                    self.assertEqual((bounds['width'], bounds['height']), (expected_size, expected_size))
                self.assertLessEqual(stop_bounds['x'] + stop_bounds['width'], send_bounds['x'])

                stop.focus()
                page.keyboard.press('Enter')
                self.assertTrue(stop.is_disabled())
                self.assertTrue(send.is_hidden())
                self.assertEqual(slot.bounding_box(), slot_bounds)
                stop.evaluate("node => node.dispatchEvent(new MouseEvent('click', {bubbles: true}))")
                self.assertEqual(page.evaluate('window.__sessionStopCalls'), [{'session_id': 'session_shell_0000000001'}])
                page.evaluate("""() => {
                    window.__stopSnapshot = {pending_effect_count: 0,
                        last_turn: {request_id: 'background', turn_id: 'background-turn',
                            status: 'cancelled', message: '后台续行已停止'}};
                    window.__completeSessionStop();
                }""")
                page.get_by_text('后台续行已停止', exact=True).wait_for()
                self.assertTrue(stop.is_hidden())
                self.assertTrue(send.is_enabled())
                self.assertEqual(send.bounding_box(), send_bounds)
                self.assertEqual(slot.bounding_box(), slot_bounds)
                self.assertEqual(page.locator('#agentPrompt').input_value(), '继续问一个问题')
                self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                self.assertNotIn('/api/agent/query', [call['url'] for call in page.evaluate('window.__kernelCalls')])
                self.assertEqual((unexpected, errors), ([], []))

    def test_session_stop_reports_running_uncancellable_and_unconfirmed_results(self):
        page, unexpected, errors = self.session_stop_shell({'width': 390, 'height': 844})
        original_messages = page.locator('.agent-message-assistant').count()
        self.assertEqual(original_messages, 2)  # 已保存回复 + 正在运行的回复
        for status, expected in (
            ('stopping', '仍在'), ('partially_stopping', '不可取消'),
            ('partial', '不可取消'), ('critical_pending', '不可中断'),
            ('superseded', '无法确认'), ('stop_unconfirmed', '尚未确认'),
            ('unexpected_status', '尚未确认'),
        ):
            with self.subTest(status=status):
                page.evaluate("status => { window.__stopResult = {ok: true, status, stopped: false, uncancellable: []}; }", status)
                page.get_by_role('button', name='停止任务', exact=True).click()
                page.evaluate('window.__completeSessionStop()')
                page.wait_for_function("document.querySelector('#agentStopSession').getAttribute('aria-busy') === 'false'")
                text = page.locator('.app-toast-message').last.inner_text()
                self.assertIn(expected, text)
                self.assertNotIn('已撤回', text)
                self.assertNotIn('全部已停止', text)
                self.assertEqual(page.locator('.agent-message-assistant').count(), original_messages)
        self.assertEqual(unexpected, [])
        self.assertEqual(errors, [])

    def test_session_stop_error_allows_retry_and_ignores_response_after_session_switch(self):
        page, unexpected, errors = self.session_stop_shell({'width': 1280, 'height': 800})
        button = page.get_by_role('button', name='停止任务', exact=True)
        page.evaluate("() => { window.__stopHttpStatus = 503; window.__stopResult = {error: '本地停止入口暂不可用'}; }")
        button.click()
        page.evaluate('window.__completeSessionStop()')
        page.wait_for_function("document.querySelector('#agentStopSession').getAttribute('aria-busy') === 'false'")
        self.assertTrue(button.is_enabled())
        self.assertIn('尚未确认', page.locator('.app-toast-message').last.inner_text())
        page.evaluate("() => { window.__stopHttpStatus = 200; window.__stopResult = {ok: true, status: 'stopped', stopped: true}; }")
        button.click()
        page.locator('#agentNewSession').click()
        page.locator('#agentPrompt').fill('新会话草稿')
        page.evaluate('window.__completeSessionStop()')
        page.wait_for_function("document.querySelector('#agentStopSession').getAttribute('aria-busy') === 'false'")
        self.assertEqual(page.locator('#agentPrompt').input_value(), '新会话草稿')
        self.assertEqual(page.locator('.agent-message').count(), 0)
        self.assertNotIn('会话任务已停止', page.locator('#appToastContainer').inner_text())
        self.assertEqual(len(page.evaluate('window.__sessionStopCalls')), 2)
        self.assertEqual(unexpected, [])
        self.assertEqual(errors, [])

    def test_session_stop_remains_reachable_during_protected_turn(self):
        active = {'request_id': 'protected-request', 'turn_id': 'protected-turn',
                  'generation': 3, 'status': 'running', 'protected': True}
        page, unexpected, errors = self.session_stop_shell({'width': 390, 'height': 844}, {'active_turn': active})
        self.assertTrue(page.locator('#agentSend').is_disabled())
        page.evaluate("() => { window.__stopResult = {ok: true, status: 'critical_pending', stopped: false, model_turn: 'critical_pending'}; }")
        page.get_by_role('button', name='停止任务', exact=True).click()
        page.evaluate('window.__completeSessionStop()')
        page.wait_for_function("document.querySelector('#agentStopSession').getAttribute('aria-busy') === 'false'")
        self.assertIn('不可中断', page.locator('.app-toast-message').last.inner_text())
        self.assertTrue(page.locator('#agentSend').is_disabled())
        self.assertEqual(page.evaluate('window.__sessionStopCalls'), [{'session_id': 'session_shell_0000000001'}])
        self.assertEqual(unexpected, [])
        self.assertEqual(errors, [])

    def test_session_stop_waits_for_foreground_terminal_without_wildcard_query_cancel(self):
        page, unexpected, errors = self.session_stop_shell({'width': 390, 'height': 844}, {'active_turn': None})
        page.evaluate("() => { window.__kernelConfig.queryEvents = []; window.__kernelConfig.holdQueryOpen = true; }")
        page.locator('#agentPrompt').fill('继续只读检查')
        page.locator('#agentSend').click()
        page.wait_for_function("document.querySelector('#agentSend').getAttribute('aria-busy') === 'true'")
        page.evaluate("""() => {
            const call = window.__kernelCalls.findLast(call => call.url === '/api/agent/query');
            const request = JSON.parse(call.body);
            window.__foregroundRequest = request;
            window.__kernelConfig.sessionDetails[request.session_id] = {
                messages: [{role: 'assistant', content: '已保存的任务结果。'}, {role: 'user', content: request.message}],
                active_turn: {request_id: request.request_id, turn_id: `turn-${request.request_id}`,
                    generation: 2, status: 'cancelling', protected: false},
            };
            window.__stopResult = {ok: true, status: 'stopping', stopped: false, model_turn: 'stop_requested'};
        }""")
        page.get_by_role('button', name='停止任务', exact=True).click()
        page.evaluate('window.__completeSessionStop()')
        page.wait_for_function("document.querySelector('#agentStopSession').getAttribute('aria-busy') === 'false'")
        self.assertIn('仍在', page.locator('.app-toast-message').last.inner_text())
        self.assertEqual(page.locator('.agent-cancelled').count(), 0)
        self.assertTrue(page.locator('#agentSend').is_disabled())
        page.evaluate("""() => {
            const request = window.__foregroundRequest;
            Object.assign(window.__kernelConfig.sessionDetails[request.session_id], {
                active_turn: null,
                last_turn: {request_id: request.request_id, turn_id: `turn-${request.request_id}`,
                    status: 'cancelled', message: '本轮已取消'},
            });
        }""")
        page.locator('.agent-cancelled').wait_for()
        self.assertEqual(page.locator('.agent-message-user').count(), 1)
        self.assertEqual(page.locator('.agent-message-assistant').count(), 2)
        paths = [call['url'] for call in page.evaluate('window.__kernelCalls')]
        self.assertNotIn('/api/agent/query/cancel', paths)
        self.assertEqual(unexpected, [])
        self.assertEqual(errors, [])
