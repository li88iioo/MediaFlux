"""真实 Chromium：编辑/限定信任复用原工作台，普通 Web 会话保持隔离；网络仅本地fixture。"""
from __future__ import annotations

import json
import re
import time
import unittest
from types import SimpleNamespace
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.sync_api import Browser

from tests import test_agent_kernel_browser as support


def approval(plan_id="editable-original"):
    return {"plan_id": plan_id, "tool_name": "watchlist.add", "effect": "WRITE",
            "confirmation": {"action": "加入探索收藏"},
            "preview": {"summary": "待确认的本地收藏"}, "expires_at": "2099-10-17T12:05:00+00:00",
            "editing": {"schema": {"type": "object", "properties": {"label": {"type": "string"}}}, "values": {"label": "A"}},
            "trust_eligible": True, "trust_scope": {"provider": "tmdb", "media_type": "tv"}}


ACTION_FETCH = """config => {
    const original = window.fetch;
    window.__actionConfig = config;
    window.fetch = async (url, options = {}) => {
        const path = new URL(url, location.href).pathname;
        const headers = Object.fromEntries(new Headers(options.headers || {}).entries());
        window.__headers ||= [];
        window.__headers.push({path, headers, body: options.body || ''});
        let payload, status = 200;
        if (path === '/api/agent/actions/confirm/edit') {
            payload = config.edit || {plan: null}; status = config.editStatus || 200;
        } else if (path === '/api/agent/actions/confirm/discard' && config.discard) {
            payload = config.discard;
        } else if (path === '/api/agent/actions/trust') {
            payload = JSON.parse(options.body).operation === 'revoke' ? {active: false} : config.trust;
        } else return original(url, options);
        window.__kernelCalls.push({url: path, method: options.method || 'GET', body: options.body || ''});
        if (config.hold) await new Promise(resolve => { window.__releaseAction = resolve; });
        return new Response(JSON.stringify(payload), {status, headers: {'Content-Type': 'application/json'}});
    };
}"""


@unittest.skipIf(support.sync_playwright is None, "需要 Playwright")
class ConfirmationEditBrowserTests(unittest.TestCase):
    browser: Browser
    source: str
    styles: str

    @classmethod
    def setUpClass(cls):
        support.AgentKernelBrowserTests.setUpClass.__func__(cls)

    make_page = support.AgentKernelBrowserTests.make_page

    def page(self, *, width=390, extra=None, action=None):
        config = {"sessions": {"sessions": [{"session_id": support.SESSION_ID, "title": "编辑测试"}]},
                  "sessionDetails": {support.SESSION_ID: {"messages": [{"role": "user", "content": "收藏A"}], "pending_approval": approval()}},
                  **(extra or {})}
        page = self.make_page(config, stored_session=support.SESSION_ID, viewport={"width": width, "height": 844})
        page.locator('.agent-confirmation-card').wait_for()
        page.evaluate(ACTION_FETCH, action or {})
        return page

    def test_quota_card_keeps_cancel_and_requires_a_manual_click_after_cold_restore(self):
        import pytest
        from fastapi.testclient import TestClient
        from playwright.sync_api import expect

        from app import config
        from app.agent import rate_limit
        from app.agent.kernel.model import ModelEvent, ModelEventType
        from app.agent.owner_routes import web_kernel_owner
        from app.agent.transports import WebKernelTransport
        from app.main import create_app
        from app.repositories.discovery import get_media_watchlist
        from tests.support import initialized_web_runtime
        from tests.test_agent_confirmation_rate_limit import ConfirmationQuotaRig
        from tests.test_agent_page import AgentPageTests

        self.enterContext(initialized_web_runtime())
        monkeypatch = self.enterContext(pytest.MonkeyPatch.context())
        rig = ConfirmationQuotaRig()
        rig.watchlist(monkeypatch, "101", "102", "103")
        rig.model.rounds.append([ModelEvent(ModelEventType.TEXT_DELTA, text="收藏回执已保存。"),
                                 ModelEvent(ModelEventType.FINISH, finish_reason="stop")])
        monkeypatch.setattr(rate_limit, "agent_rate_limiter", rate_limit.AgentRateLimiter(
            shared=True, wall_clock=lambda: rig.now))
        username, password = config.web_credentials()
        scope = {"owner": web_kernel_owner(username), "session_id": support.SESSION_ID}
        session = rig.session()

        def runtime_for(current):
            return SimpleNamespace(session=current, web=WebKernelTransport(current), store=current.state_store)

        runtime = runtime_for(session)
        monkeypatch.setattr("app.routes.agent_api.get_agent_kernel_runtime", lambda: runtime)
        client = self.enterContext(TestClient(create_app(start_background=False)))
        login = client.get("/login")
        authenticated = client.post("/login", data={"csrf_token": AgentPageTests._csrf_token(login),
            "username": username, "password": password}, follow_redirects=False)
        self.assertEqual(authenticated.status_code, 302)
        csrf = {"x-csrf-token": AgentPageTests._csrf_token(client.get("/agent"))}
        initial = client.post("/api/agent/query", headers=csrf, json={"session_id": scope["session_id"],
            "message": "先预览测试收藏 101", "stream": False})
        self.assertEqual(initial.status_code, 200, initial.text)
        authorized = client.post("/api/agent/actions/trust", headers=csrf, json={"session_id": scope["session_id"],
            "operation": "grant", "plan_id": initial.json()["approval"]["plan_id"], "tool_name": rig.tool.name,
            "scope": {"provider": "tmdb", "media_type": "tv"}, "max_actions": 5, "ttl_seconds": 300})
        self.assertEqual(authorized.status_code, 200, authorized.text)
        self.assertTrue(authorized.json()["active"])
        rig.exhaust_confirmed_bucket(scope["owner"])

        requests = []
        context = self.browser.new_context(viewport={"width": 390, "height": 844}, service_workers="block")
        self.addCleanup(context.close)

        def relay(route):
            request = route.request
            url = urlsplit(request.url)
            if url.netloc != "testserver":
                route.abort()
                return
            if request.method == "POST":
                requests.append((url.path, request.post_data_json))
            response = client.request(request.method, url.path + (f"?{url.query}" if url.query else ""),
                headers={k: v for k, v in request.headers.items() if k in {"content-type", "x-csrf-token", "x-agent-request-id"}},
                content=request.post_data_buffer, follow_redirects=False)
            route.fulfill(status=response.status_code, content_type=response.headers.get("content-type"), body=response.content)

        context.route("**/*", relay)
        context.route_web_socket("**/*", lambda websocket: websocket.close())
        context.add_init_script(f"""(() => {{
            const readClock = Date.now, start = readClock();
            localStorage.setItem('mediaflux.agent.kernel.session.v1', {json.dumps(scope['session_id'])});
            Date.now = () => Number(localStorage.getItem('quota-test-clock') || {rig.now * 1000}) + readClock() - start;
        }})()""")
        page = context.new_page()
        page.goto("http://testserver/agent")
        prompt = page.locator("#agentPrompt")
        card = page.locator(".agent-confirmation-card:not(.is-expired)")
        confirm = card.locator("[data-effect-confirm]")
        cancel = card.locator("[data-effect-cancel]")
        wait = card.locator(".agent-confirmation-preflight")
        confirm_path = "/api/agent/actions/confirm"

        def advance(seconds):
            rig.now += seconds
            page.evaluate("now => localStorage.setItem('quota-test-clock', String(now))", rig.now * 1000)

        def remaining_seconds():
            match = re.search(r"(\d+) 秒后", wait.inner_text())
            assert match is not None
            return int(match[1])

        prompt.fill("把测试收藏 102 加入探索收藏")
        page.locator("#agentSend").click()
        expect(wait).to_have_text(re.compile(r"自动执行受限，未执行 · \d+ 秒后可手动确认"))
        first_seconds = remaining_seconds()
        auto_plan = confirm.get_attribute("data-effect-confirm")
        expect(confirm).to_be_disabled()
        expect(cancel).to_be_enabled()
        self.assertIsNone(get_media_watchlist("tmdb", "102", "tv"))

        advance(30)
        runtime = runtime_for(rig.session())
        page.set_viewport_size({"width": 320, "height": 844})
        page.reload()
        expect(wait).to_contain_text("自动执行受限，未执行")
        self.assertEqual(confirm.get_attribute("data-effect-confirm"), auto_plan)
        self.assertLess(remaining_seconds(), first_seconds - 20)
        expect(confirm).to_be_disabled()
        expect(cancel).to_be_enabled()
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth === innerWidth"))
        cancel.click()
        expect(page.get_by_text("本次计划已取消，没有执行任何写操作。", exact=True)).to_be_visible()
        self.assertIsNone(get_media_watchlist("tmdb", "102", "tv"))
        self.assertFalse(any(url == confirm_path for url, _ in requests))

        revoke = page.get_by_role("button", name="撤销预授权", exact=True)
        revoke.click()
        expect(revoke).to_have_count(0)
        prompt.fill("把测试收藏 103 加入探索收藏")
        page.locator("#agentSend").click()
        expect(confirm).to_be_enabled()
        manual_plan = confirm.get_attribute("data-effect-confirm")
        self.assertNotEqual(manual_plan, auto_plan)
        confirm.click()
        expect(wait).to_have_text(re.compile(r"确认受限，未执行 · \d+ 秒后可手动确认"))
        expect(confirm).to_be_disabled()
        expect(cancel).to_be_enabled()
        self.assertIsNone(get_media_watchlist("tmdb", "103", "tv"))

        runtime = runtime_for(rig.session())
        page.reload()
        expect(wait).to_contain_text("确认受限，未执行")
        self.assertEqual(confirm.get_attribute("data-effect-confirm"), manual_plan)
        expect(page.locator(".agent-result-card.is-error")).to_have_count(0)
        controls = card.locator(".agent-confirmation-actions")
        before = controls.bounding_box()
        advance(46)
        expect(confirm).to_be_enabled()
        expect(cancel).to_be_enabled()
        after = controls.bounding_box()
        assert before is not None and after is not None
        self.assertEqual((after["width"], after["height"]), (before["width"], before["height"]))
        self.assertEqual([payload["plan_id"] for url, payload in requests if url == confirm_path], [manual_plan])
        self.assertIsNone(get_media_watchlist("tmdb", "103", "tv"))
        confirm.click()
        expect(page.get_by_text("收藏回执已保存。", exact=True)).to_be_visible()
        self.assertIsNotNone(get_media_watchlist("tmdb", "103", "tv"))
        self.assertEqual([payload["plan_id"] for url, payload in requests if url == confirm_path], [manual_plan, manual_plan])

    def test_keyboard_cancel_editor_and_trust_never_send_or_leave_dirty_confirm(self):
        page = self.page()
        editor = page.locator('.agent-confirmation-editor').filter(has=page.get_by_text('修改参数', exact=True))
        editor.locator('summary').click()
        field = editor.locator('input')
        field.fill('B')
        self.assertTrue(page.locator('[data-effect-confirm]').is_disabled())
        field.press('Escape')
        self.assertFalse(editor.evaluate('node => node.open'))
        self.assertEqual(field.input_value(), 'A')
        self.assertFalse(page.locator('[data-effect-confirm]').is_disabled())
        self.assertTrue(editor.locator('summary').evaluate('node => node === document.activeElement'))
        trust = page.locator('.agent-confirmation-editor').filter(has=page.get_by_text('限定低风险预授权（默认关闭）', exact=True))
        trust.locator('summary').click()
        trust.locator('input').first.check()
        trust.locator('input').first.press('Escape')
        self.assertFalse(trust.evaluate('node => node.open'))
        self.assertFalse(trust.locator('input').first.is_checked())
        self.assertEqual(page.evaluate("window.__kernelCalls.filter(c => c.url.endsWith('/edit') || c.url.endsWith('/trust')).length"), 0)

    def test_edit_only_sends_patch_and_new_card_replaces_old(self):
        new = approval('editable-replacement')
        new['editing']['values']['label'] = 'B'
        page = self.page(action={"edit": {"plan": new, "old_plan_invalidated": True}})
        editor = page.locator('.agent-confirmation-editor').first
        editor.locator('summary').click()
        editor.locator('input').fill('B')
        editor.locator('button[type=submit]').click()
        page.locator('[data-effect-confirm="editable-replacement"]').wait_for()
        self.assertEqual(page.locator('[data-effect-confirm="editable-original"]').count(), 0)
        call = page.evaluate("window.__kernelCalls.find(c => c.url.endsWith('/edit'))")
        body = json.loads(call['body'])
        self.assertEqual(body['arguments'], {'label': 'B'})
        self.assertEqual(body['session_id'], support.SESSION_ID)
        self.assertNotIn('/api/agent/actions/confirm', [c['url'] for c in page.evaluate('window.__kernelCalls')])

    def test_stale_confirmation_reads_current_card_without_resubmitting(self):
        sid, other = support.SESSION_ID, 'session_kernel_browser_0002'
        receipt = '已保存上一项操作的回执'
        for scenario in ('replacement', 'same_ticket', 'switched'):
            with self.subTest(scenario=scenario):
                page = self.page(extra={
                    'sessions': {'sessions': [{'session_id': sid, 'title': '原会话'}, {'session_id': other, 'title': '另一个会话'}]},
                    'sessionDetails': {
                        sid: {'messages': [{'role': 'assistant', 'content': receipt}], 'pending_approval': approval()},
                        other: {'messages': [{'role': 'user', 'content': '不同会话的消息'}]},
                    },
                    'confirmEvents': [support._event(1, 'turn.failed', {
                        'code': 'confirmation_invalid', 'message': '确认计划已过期或已被使用',
                    })],
                })
                page.set_default_timeout(5000)
                page.get_by_text(receipt, exact=True).evaluate("node => { node.dataset.preexistingReceipt = 'true'; }")
                page.locator('#agentPrompt').fill('未发送的草稿')
                page.evaluate("""([sid, pending]) => {
                    window.__kernelConfig.sessionDetails[sid].pending_approval = pending;
                    const original = window.fetch;
                    window.fetch = async (url, options = {}) => {
                        const response = await original(url, options);
                        if (url === '/api/agent/sessions/' + sid && options.headers?.['X-Agent-Request-Id']) {
                            await new Promise(resolve => { window.__releaseStaleSnapshot = resolve; });
                        }
                        return response;
                    };
                }""", [sid, approval('current-plan' if scenario != 'same_ticket' else 'editable-original')])
                page.locator('[data-effect-confirm="editable-original"]').click()
                page.wait_for_function('typeof window.__releaseStaleSnapshot === "function"')
                page.get_by_text('确认计划已过期或已被使用', exact=True).wait_for()
                if scenario == 'switched':
                    support.open_sessions(page)
                    page.locator(f'[data-session-open="{other}"]').click()
                    page.get_by_text('不同会话的消息', exact=True).wait_for()
                page.evaluate('async () => { window.__releaseStaleSnapshot(); await new Promise(requestAnimationFrame); }')
                page.wait_for_function("document.querySelector('#agentSend').getAttribute('aria-busy') === 'false'")
                current = page.locator('[data-effect-confirm="current-plan"]')
                if scenario == 'replacement':
                    self.assertTrue(current.is_enabled())
                else:
                    self.assertEqual(current.count(), 0)
                self.assertEqual(page.locator('[data-effect-confirm="editable-original"]').count(), 0)
                if scenario != 'switched':
                    self.assertEqual(page.locator('[data-preexisting-receipt]').inner_text(), receipt)
                    self.assertEqual(page.locator('#agentPrompt').input_value(), '未发送的草稿')
                    self.assertTrue(page.get_by_text('确认计划已过期或已被使用', exact=True).is_visible())
                calls = page.evaluate("window.__kernelCalls.filter(c => c.url === '/api/agent/actions/confirm').map(c => JSON.parse(c.body))")
                self.assertEqual([(c['session_id'], c['plan_id']) for c in calls], [(sid, 'editable-original')])
                page.close()

    def test_late_card_actions_do_not_unlock_another_sessions_query(self):
        first = support.SESSION_ID
        second = 'session_kernel_browser_0002'
        for action in ('edit', 'trust'):
            with self.subTest(action=action):
                page = self.page(extra={
                    'sessions': {'sessions': [{'session_id': first, 'title': '会话A'}, {'session_id': second, 'title': '会话B'}]},
                    'sessionDetails': {
                        first: {'messages': [{'role': 'user', 'content': '会话A记录'}], 'pending_approval': approval()},
                        second: {'messages': [{'role': 'user', 'content': '会话B记录'}]},
                    },
                    'holdQueryOpen': True,
                    'queryEvents': [support._event(1, 'turn.started', {'kind': 'query'})],
                }, action={'hold': True, 'edit': {'plan': approval('replacement-in-A')}, 'trust': {'active': False}})
                editor = page.locator('.agent-confirmation-editor').nth(int(action == 'trust'))
                editor.locator('summary').click()
                if action == 'edit':
                    editor.locator('input').fill('B')
                    editor.locator('button[type=submit]').click()
                else:
                    editor.get_by_role('button', name='撤销本会话预授权').click()
                page.wait_for_function('() => typeof window.__releaseAction === "function"')
                support.open_sessions(page)
                page.locator(f'[data-session-open="{second}"]').click()
                page.get_by_text('会话B记录', exact=True).wait_for()
                page.locator('#agentPrompt').fill('查询B')
                page.locator('#agentSend').click()
                page.wait_for_function("() => window.__kernelCalls.some(call => call.url === '/api/agent/query')")
                page.evaluate('async () => { window.__releaseAction(); await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame); }')
                page.locator('#agentPrompt').fill('第二条请求')
                page.locator('#agentPrompt').press('Enter')
                self.assertEqual(page.locator('#agentSend').get_attribute('aria-busy'), 'true')
                self.assertTrue(page.locator('#agentStopSession').is_visible())
                self.assertEqual(page.locator('[data-plan-id="replacement-in-A"]').count(), 0)
                bodies = page.evaluate("window.__kernelCalls.filter(call => call.url === '/api/agent/query').map(call => JSON.parse(call.body))")
                self.assertEqual([(body['session_id'], body['message']) for body in bodies], [(second, '查询B')])
                page.close()

    def test_reopening_current_session_keeps_in_flight_edit(self):
        sid = support.SESSION_ID
        for status in (200, 503):
            with self.subTest(snapshot_status=status):
                page = self.page(action={'hold': True, 'edit': {'plan': approval('edited-current')}})
                editor = page.locator('.agent-confirmation-editor').first
                editor.locator('summary').click()
                editor.locator('input').fill('B')
                editor.locator('button[type=submit]').click()
                page.wait_for_function('typeof window.__releaseAction === "function"')
                if status == 503:
                    page.evaluate("""id => {
                        const original = window.fetch;
                        window.fetch = (url, options) => url === '/api/agent/sessions/' + id
                            ? Promise.resolve(new Response(JSON.stringify({error: '会话读取暂时失败'}), {status: 503}))
                            : original(url, options);
                    }""", sid)
                support.open_sessions(page)
                page.locator(f'[data-session-open="{sid}"]').click()
                if status == 503:
                    page.get_by_text('会话读取暂时失败', exact=True).wait_for()
                    support.close_sessions(page)
                else:
                    support.wait_rail_settled(page)
                self.assertEqual(page.locator('#agentSend').get_attribute('aria-busy'), 'true')
                page.evaluate('window.__releaseAction()')
                page.locator('[data-effect-confirm="edited-current"]').wait_for()
                self.assertEqual(page.locator('#agentSend').get_attribute('aria-busy'), 'false')
                self.assertEqual(page.locator('[data-effect-confirm="editable-original"]').count(), 0)
                page.close()

    def test_discard_reconciles_only_the_same_ticket_after_navigation(self):
        first, second = support.SESSION_ID, 'session_kernel_browser_0002'
        other_recovery = f'/api/agent/sessions/{second}/task-recovery'
        count_recovery = 'url => window.__kernelCalls.filter(call => call.url === url).length'
        for case in ('same_ticket', 'replacement', 'already_processed', 'late_snapshot'):
            with self.subTest(case=case):
                page = self.page(extra={
                    'sessions': {'sessions': [{'session_id': first, 'title': '会话A'}, {'session_id': second, 'title': '会话B'}]},
                    'sessionDetails': {
                        first: {'messages': [{'role': 'user', 'content': '会话A记录'}], 'pending_approval': approval()},
                        second: {'messages': [{'role': 'user', 'content': '会话B记录'}],
                                 'pending_approval': approval('conversation-b-plan')},
                    },
                }, action={'hold': True, 'discard': {'discarded': case != 'already_processed'}})
                page.locator('[data-effect-cancel="editable-original"]').click()
                page.wait_for_function('typeof window.__releaseAction === "function"')
                support.open_sessions(page)
                page.locator(f'[data-session-open="{second}"]').click()
                self.assertTrue(page.locator('[data-effect-confirm="conversation-b-plan"]').is_enabled())
                if case == 'replacement':
                    page.evaluate("""([sid, plan]) => {
                        window.__kernelConfig.sessionDetails[sid].pending_approval = plan;
                    }""", [first, approval('new-plan-in-a')])
                if case == 'late_snapshot':
                    page.evaluate("""id => {
                        const original = window.fetch;
                        window.fetch = async (url, options) => {
                            const response = await original(url, options);
                            if (url === '/api/agent/sessions/' + id) {
                                await new Promise(resolve => { window.__releaseSnapshot = resolve; });
                            }
                            return response;
                        };
                    }""", first)
                support.open_sessions(page)
                page.locator(f'[data-session-open="{first}"]').click()
                if case == 'late_snapshot':
                    page.wait_for_function('typeof window.__releaseSnapshot === "function"')
                    reads = page.evaluate(count_recovery, other_recovery)
                    page.evaluate('async () => { window.__releaseAction(); await new Promise(requestAnimationFrame); }')
                    self.assertTrue(page.locator('[data-effect-confirm="conversation-b-plan"]').is_enabled())
                    self.assertEqual(page.evaluate(count_recovery, other_recovery), reads)
                    page.evaluate('window.__releaseSnapshot()')
                page.get_by_text('会话A记录', exact=True).wait_for()
                old = page.locator('[data-effect-confirm="editable-original"]')
                if case not in ('replacement', 'late_snapshot'):
                    self.assertTrue(old.is_disabled())
                if case != 'late_snapshot':
                    page.evaluate('async () => { window.__releaseAction(); await new Promise(requestAnimationFrame); await new Promise(requestAnimationFrame); }')
                self.assertEqual(old.count(), 0)
                if case == 'replacement':
                    self.assertTrue(page.locator('[data-effect-confirm="new-plan-in-a"]').is_enabled())
                    self.assertEqual(page.get_by_text('已取消', exact=True).count(), 0)
                elif case != 'late_snapshot':
                    expected = '计划已失效' if case == 'already_processed' else '已取消'
                    self.assertTrue(page.get_by_text(expected, exact=True).is_visible())
                    if case == 'already_processed':
                        self.assertEqual(page.get_by_text('已取消', exact=True).count(), 0)
                requests = page.evaluate("window.__kernelCalls.filter(c => c.url.endsWith('/discard')).map(c => JSON.parse(c.body))")
                self.assertEqual([(r['session_id'], r['plan_id']) for r in requests], [(first, 'editable-original')])
                page.close()

    def test_failed_or_no_change_edit_explicitly_invalidates_original_card(self):
        for action, message in [({"edit": {"plan": None}}, '旧卡已失效'),
                                ({"editStatus": 409, "edit": {"error": "预检拒绝", "old_plan_invalidated": True}}, '修改失败，旧卡已失效')]:
            with self.subTest(action=action):
                page = self.page(action=action)
                editor = page.locator('.agent-confirmation-editor').first
                editor.locator('summary').click()
                editor.locator('input').fill('B')
                editor.locator('button[type=submit]').click()
                page.locator('.agent-confirmation-card.is-expired').wait_for()
                self.assertIn(message, editor.inner_text())
                self.assertTrue(page.locator('[data-effect-confirm]').is_disabled())
                self.assertNotIn('/api/agent/actions/confirm', [c['url'] for c in page.evaluate('window.__kernelCalls')])

    def test_explicit_trust_grant_persists_outside_card_and_revoke_or_switch_hides_it(self):
        grant = {"active": True, "tool_name": "watchlist.add", "scope": {"provider": "tmdb", "media_type": "tv"},
                 "remaining": 5, "expires_at": time.time() + 300}
        page = self.page(action={"trust": grant})
        trust = page.locator('.agent-confirmation-editor').nth(1)
        trust.locator('summary').click()
        self.assertIn('允许动作：加入探索收藏', trust.inner_text())
        self.assertNotIn('检索媒体信息', trust.inner_text())
        trust.locator('button[type=submit]').click()
        self.assertEqual(page.evaluate("window.__kernelCalls.filter(c => c.url.endsWith('/trust')).length"), 0)
        for checkbox in trust.locator('input[type=checkbox]').all():
            checkbox.check()
        trust.locator('select').nth(0).select_option('5')
        trust.locator('select').nth(1).select_option('300')
        trust.locator('button[type=submit]').click()
        bar = page.locator('.agent-scoped-trust-bar').filter(has_text='剩余 5 次')
        bar.wait_for()
        body = json.loads(page.evaluate("window.__kernelCalls.find(c => c.url.endsWith('/trust')).body"))
        self.assertEqual(body['scope'], grant['scope'])
        self.assertEqual(body['tool_name'], grant['tool_name'])
        self.assertEqual(body['max_actions'], 5)
        self.assertEqual(body['ttl_seconds'], 300)
        self.assertEqual(page.locator('#agentComposer button, #agentComposer a').count(), 4)
        page.locator('[data-effect-cancel]').click()
        page.locator('.agent-cancelled').wait_for()
        self.assertTrue(bar.is_visible())
        bounding_box_result = bar.locator('button').bounding_box()
        assert bounding_box_result is not None
        self.assertGreaterEqual(bounding_box_result['height'], 44)
        bar.locator('button').click()
        page.wait_for_function("() => ![...document.querySelectorAll('.agent-scoped-trust-bar')].some(n => !n.hidden)")
        page.close()
        page = self.page(extra={"sessionDetails": {support.SESSION_ID: {"messages": [{"role": "user", "content": "A"}], "pending_approval": approval(), "scoped_trust": grant}}})
        page.locator('.agent-scoped-trust-bar').filter(has_text='剩余 5 次').wait_for()
        support.open_sessions(page)
        page.locator('#agentNewSession').click()
        self.assertFalse(page.locator('.agent-scoped-trust-bar').filter(has_text='剩余 5 次').is_visible())

    def test_mobile_editor_and_trust_busy_layout_stays_within_half_pixel(self):
        for width in (320, 360, 390):
            for index in (0, 1):
                with self.subTest(width=width, editor=index):
                    page = self.page(width=width, action={"hold": True, "trust": {"active": False}})
                    details = page.locator('.agent-confirmation-editor').nth(index)
                    details.locator('summary').click()
                    if index == 0:
                        details.locator('input').fill('B')
                    else:
                        for checkbox in details.locator('input[type=checkbox]').all():
                            checkbox.check()
                        details.locator('select').nth(0).select_option('5')
                        details.locator('select').nth(1).select_option('300')
                    measure = """node => {
                        const form = node.querySelector('form'), r = form.getBoundingClientRect();
                        return {height:r.height, buttons:[...form.querySelectorAll('button')].map(b => {const v=b.getBoundingClientRect(); return {x:v.x-r.x,y:v.y-r.y,width:v.width,height:v.height};}),
                          overflow:document.documentElement.scrollWidth-innerWidth,
                          controls:[...node.querySelectorAll('input:not([type=checkbox]),select,button,summary')].map(c=>c.getBoundingClientRect().height)};
                    }"""
                    before = details.evaluate(measure)
                    details.locator('form').evaluate('form => form.requestSubmit()')
                    page.wait_for_function('() => typeof window.__releaseAction === "function"')
                    after = details.evaluate(measure)
                    self.assertLessEqual(after['overflow'], .5)
                    self.assertTrue(all(height >= 44 for height in before['controls']))
                    self.assertLessEqual(abs(before['height'] - after['height']), .5)
                    for first, second in zip(before['buttons'], after['buttons']):
                        self.assertTrue(all(abs(first[key] - second[key]) <= .5 for key in first))
                    page.evaluate('window.__releaseAction()')
                    page.close()

    def test_removed_tg_handoff_has_no_entry_or_authority_over_web_sessions(self):
        from playwright.sync_api import expect

        legacy = {'binding_id': 'b' * 64, 'session_id': 'tg_handoff_browser_session_01',
                  'source': 'telegram', 'expires_at': time.time() + 1800}
        key = 'mediaflux.agent.handoff.v1.' + 'a' * 64
        events = [support._event(1, 'turn.started', {'kind': 'query'}),
                  support._event(2, 'turn.completed', {'status': 'success', 'answer': '只读结束'})]
        page = self.page(extra={'queryEvents': events})
        page.evaluate('([key, value]) => sessionStorage.setItem(key, JSON.stringify(value))', [key, legacy])
        config = page.evaluate('window.__kernelConfig')
        page.add_init_script(f'({support.MOCK_FETCH})({json.dumps(config)}); ({ACTION_FETCH})({{}});')
        page.reload()
        page.add_style_tag(content=self.styles)
        page.add_script_tag(content=self.source)
        page.locator('.agent-confirmation-card').wait_for()
        self.assertIn('收藏A', page.locator('#agentTranscript').inner_text())
        support.open_sessions(page)
        self.assertEqual(page.locator('#agentHandoffPanel, [data-handoff-active]').count(), 0)
        self.assertEqual(page.get_by_text('TG 单会话续接', exact=True).count(), 0)
        support.close_sessions(page)
        for count, message in enumerate(('只读查询', '新的Web查询'), 1):
            if count == 2:
                support.open_sessions(page)
                page.locator('#agentNewSession').click()
            page.locator('#agentPrompt').fill(message)
            expect(page.locator('#agentSend')).to_be_enabled()
            page.locator('#agentSend').click()
            page.wait_for_function(f"() => window.__headers.filter(c=>c.path==='/api/agent/query').length==={count}")
            page.wait_for_function("() => document.querySelector('#agentSend').getAttribute('aria-busy') === 'false'")
        calls = page.evaluate('window.__headers')
        queries = [json.loads(call['body']) for call in calls if call['path'] == '/api/agent/query']
        self.assertEqual([row['message'] for row in queries], ['只读查询', '新的Web查询'])
        self.assertEqual(queries[0]['session_id'], support.SESSION_ID)
        self.assertNotEqual(queries[1]['session_id'], support.SESSION_ID)
        self.assertIn('/api/agent/sessions/' + support.SESSION_ID, [call['path'] for call in calls])
        for call in calls:
            self.assertNotIn('x-agent-handoff', call['headers'])
            self.assertFalse(call['path'].startswith('/api/agent/handoffs/'))
            self.assertNotIn(legacy['session_id'], call['path'] + call['body'])
        self.assertEqual(page.evaluate('key => JSON.parse(sessionStorage.getItem(key))', key), legacy)

    def test_confirmation_execution_collapses_both_same_session_forms(self):
        page = self.page(extra={'confirmEvents': [support._event(1, 'turn.started', {'kind': 'confirmation'})], 'holdConfirmOpen': True})
        for details in page.locator('.agent-confirmation-card .agent-confirmation-editor').all():
            details.locator('summary').click()
        page.locator('[data-effect-confirm]').click()
        page.locator('.agent-confirmation-executing').wait_for()
        self.assertEqual(page.locator('.agent-confirmation-editor[open]').count(), 0)
        self.assertEqual(page.locator('.agent-confirmation-card input:enabled,.agent-confirmation-card select:enabled').count(), 0)
