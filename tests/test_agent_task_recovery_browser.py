"""真实 Agent 页面上的恢复读取与显式额度授权；全部 API 使用离线响应。"""
from __future__ import annotations

import copy
import json

from tests.test_agent_confirmation_edit_browser import approval
from tests.test_agent_kernel_browser import MOCK_FETCH, _event
from tests.test_agent_task_consumer_controls import shape
from tests.test_agent_ux_shell_browser import AgentShellBrowserCase


SESSION = "session_recovery_browser_0001"
CHANNEL = "telegram-recovery-fixture"


def recovery_view(*, revision=2, available=True):
    return {
        "task_id": "opaque", "epoch": 1, "revision": revision, "status": "partial",
        "can_resume": False, "budget_exhausted": True, "reason": "budget_exhausted",
        "budget": {
            "used": {"model": None, "tool": None, "token": 1_000_000, "active": 900},
            "limit": {"model": None, "tool": None, "token": 1_000_000, "active": 900},
        },
        "grant": {
            "available": available, "remaining_grants": 2 if available else 0,
            "increment": {"model": None, "tool": None, "token": 1_000_000, "active": 900},
        },
    }


RECOVERY_FETCH = r"""
() => {
    const fixtureFetch = window.fetch;
    window.__recoveryDeferred = [];
    window.__recoveryReturned = 0;
    window.fetch = async (url, options = {}) => {
        const path = String(url);
        if (path === '/api/agent/tasks/resume') {
            window.__kernelCalls.push({url: path, method: options.method, body: options.body});
            const request = JSON.parse(options.body);
            const events = window.__kernelConfig.resumeEvents.map(event => ({
                ...event, session_id: request.session_id, request_id: request.request_id,
                turn_id: `turn-${request.request_id}`,
            }));
            return new Response(events.map(event => JSON.stringify(event) + '\n').join(''), {
                headers: {'Content-Type': 'application/x-ndjson'},
            });
        }
        const response = await fixtureFetch(url, options);
        if (/^\/api\/agent\/sessions\/[^/]+\/task-recovery$/.test(path)
            && window.__kernelConfig.deferRecovery) {
            // 故意忽略 abort，响应内容在请求时冻结，检验迟到结果也不能跨会话或覆盖新任务。
            const pending = {signal: options.signal, release: null};
            window.__recoveryDeferred.push(pending);
            await new Promise(resolve => { pending.release = resolve; });
            window.__recoveryReturned++;
        }
        return response;
    };
}
"""


class AgentTaskRecoveryBrowserTests(AgentShellBrowserCase):
    def recovery_page(self, task="missing", *, recovery=None, deferred=False, viewport=None, pending_approval=None):
        page, unexpected, errors = self.make_shell(viewport or {"width": 1280, "height": 800}, history=False)
        self.addCleanup(self.assertEqual, unexpected, [])
        self.addCleanup(self.assertEqual, errors, [])
        detail: dict = {"messages": [{"role": "assistant", "content": "任务已保存。"}]}
        if task != "missing":
            detail["task"] = task
        if pending_approval:
            detail["pending_approval"] = pending_approval
        config = {
            "sessions": {"draft_scope": "a" * 64, "sessions": [{"session_id": SESSION, "title": "恢复任务"}]},
            "sessionDetails": {SESSION: detail},
            "taskRecoveryBySession": {SESSION: recovery},
            "deferRecovery": deferred,
            "channels": [{"key": CHANNEL, "title": "Telegram 只读镜像", "message_count": 1}],
            "channelDetails": {CHANNEL: {"messages": [{"role": "assistant", "content": "Telegram 原会话"}]}},
        }
        mock = MOCK_FETCH.replace("window.renderLucideIcons = () => {};", "")
        page.context.add_init_script(
            f"({mock})({json.dumps(config, ensure_ascii=False)});"
            f"({RECOVERY_FETCH})();"
            f"localStorage.setItem('mediaflux.agent.kernel.session.v1.'+'a'.repeat(64), '{SESSION}');"
        )
        page.reload()
        page.wait_for_function("!document.querySelector('.agent-console').classList.contains('is-restoring')")
        page.get_by_text("任务已保存。", exact=True).wait_for()
        return page

    def recovery_calls(self, page):
        return page.evaluate(r"window.__kernelCalls.filter(call => /^\/api\/agent\/sessions\/[^/]+\/task-recovery$/.test(call.url))")

    def test_discard_refreshes_recovery_and_ignores_the_old_read(self):
        task = shape()
        waiting = {**recovery_view(), "reason": "confirmation_pending", "budget_exhausted": False}
        ready = {**waiting, "reason": "ready", "can_resume": True, "revision": 3, "task": {**task, "revision": 3}}
        plan = approval("recovery-discard")
        page = self.recovery_page(task, recovery=waiting, deferred=True, pending_approval=plan,
                                  viewport={"width": 390, "height": 844})
        page.wait_for_function("window.__recoveryDeferred.length === 1")
        page.evaluate("""([session, value]) => {
            window.__kernelConfig.taskRecoveryBySession[session] = value;
            window.__kernelConfig.deferRecovery = false;
        }""", [SESSION, ready])

        resume = page.get_by_role("button", name="从已保存进度继续", exact=True)
        self.assertEqual(resume.count(), 0)
        page.locator('[data-effect-cancel="recovery-discard"]').click()
        page.get_by_text("本次计划已取消，没有执行任何写操作。", exact=True).wait_for()
        resume.wait_for(timeout=3000)
        self.assertEqual(len(self.recovery_calls(page)), 2)
        self.assertTrue(page.evaluate("window.__recoveryDeferred[0].signal.aborted"))
        page.evaluate("window.__recoveryDeferred[0].release()")
        page.wait_for_function("window.__recoveryReturned === 1")
        self.assertTrue(resume.is_visible())
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)

        complete = {**task, "status": "complete", "revision": 4, "remaining_obligation_ids": []}
        page.evaluate("event => window.__kernelConfig.resumeEvents = [event]",
                      _event(1, "turn.completed", {"status": "success", "answer": "已从保存进度继续。", "task": complete}))
        resume.click()
        page.get_by_text("已从保存进度继续。", exact=True).wait_for()
        requests = page.evaluate("window.__kernelCalls.filter(({url}) => url === '/api/agent/tasks/resume')")
        self.assertEqual(len(requests), 1)
        self.assertEqual(json.loads(requests[0]["body"])["revision"], 3)

    def test_unavailable_confirmation_status_can_refresh_into_plain_resume(self):
        unavailable = {**recovery_view(available=False), "reason": "confirmation_unavailable",
                       "budget_exhausted": False}
        page = self.recovery_page(shape(), recovery=unavailable, viewport={"width": 390, "height": 844})
        bar = page.locator(".agent-task-recovery")
        bar.get_by_text("暂时无法核对确认计划", exact=False).wait_for()
        self.assertEqual(bar.get_by_role("button").count(), 1)

        checkpoint = {**unavailable, "reason": "checkpoint_write_unavailable",
                      "recovery_message": "已显示最后保存的任务进度和预算。暂时无法更新检查点，请稍后刷新再继续。"}
        page.evaluate("({session, value}) => window.__kernelConfig.taskRecoveryBySession[session] = value",
                      {"session": SESSION, "value": checkpoint})
        bar.get_by_role("button", name="刷新任务状态", exact=True).click()
        bar.get_by_text(checkpoint["recovery_message"], exact=False).wait_for(timeout=5000)
        self.assertIn("活跃执行秒 900/900", bar.inner_text())
        self.assertEqual(bar.get_by_role("button").count(), 1)
        self.assertFalse(any(call["url"] == "/api/agent/tasks/resume" for call in page.evaluate("window.__kernelCalls")))

        ready = {**unavailable, "reason": "ready", "can_resume": True}
        page.evaluate("({session, value}) => window.__kernelConfig.taskRecoveryBySession[session] = value",
                      {"session": SESSION, "value": ready})
        bar.get_by_role("button", name="刷新任务状态", exact=True).click()
        bar.get_by_role("button", name="从已保存进度继续", exact=True).wait_for()
        self.assertNotIn("暂时无法核对确认计划", bar.inner_text())
        self.assertNotIn(checkpoint["recovery_message"], bar.inner_text())

    def test_restore_coalesces_only_inflight_recovery_and_refresh_reads_fresh_budget(self):
        page = self.recovery_page(shape(), recovery=recovery_view(), deferred=True)
        page.wait_for_function("window.__recoveryDeferred.length === 1")
        self.assertEqual(len(self.recovery_calls(page)), 1)
        self.assertEqual(page.locator(".agent-task-recovery").count(), 0)
        page.evaluate("() => { window.__kernelConfig.deferRecovery = false; window.__recoveryDeferred[0].release(); }")
        bar = page.locator(".agent-task-recovery")
        bar.get_by_role("button", name="追加一轮预算并继续（剩余 2 次）", exact=True).wait_for()
        self.assertIn("估算 Token 额度 1000000/1000000", bar.inner_text())
        self.assertIn("活跃执行秒 900/900", bar.inner_text())
        self.assertIn("不代表实际计费用量", bar.inner_text())
        page.evaluate("({session, value}) => window.__kernelConfig.taskRecoveryBySession[session] = value",
                      {"session": SESSION, "value": recovery_view(available=False)})
        bar.get_by_role("button", name="刷新任务状态", exact=True).click()
        page.get_by_text("当前任务预算已用完，不能再次追加。", exact=False).wait_for()
        self.assertEqual(len(self.recovery_calls(page)), 2)
        self.assertEqual(bar.get_by_role("button").count(), 1)
        self.assertFalse(any(call["url"] == "/api/agent/tasks/resume" for call in page.evaluate("window.__kernelCalls")))

    def test_only_explicit_click_grants_exact_saved_task_then_completed_task_stops_reads(self):
        page = self.recovery_page(shape(), recovery=recovery_view())
        grant = page.get_by_role("button", name="追加一轮预算并继续（剩余 2 次）", exact=True)
        grant.wait_for()
        complete = copy.deepcopy(shape())
        complete.update(revision=3, status="complete", remaining_obligation_ids=[],
                        goal_verified=True, verification_scope="scoped_contracts")
        complete["obligations"][0]["state"] = "verified"
        page.evaluate("events => window.__kernelConfig.resumeEvents = events", [
            _event(1, "turn.started", {"kind": "query"}),
            _event(2, "turn.completed", {"status": "success", "answer": "已继续核验完成。", "task": complete}),
        ])
        self.assertFalse(any(call["url"] == "/api/agent/tasks/resume" for call in page.evaluate("window.__kernelCalls")))
        grant.click()
        page.get_by_text("已继续核验完成。", exact=True).wait_for()
        page.wait_for_function("document.querySelector('#agentSend').getAttribute('aria-busy') === 'false'")
        calls = page.evaluate("window.__kernelCalls.filter(call => call.url === '/api/agent/tasks/resume')")
        self.assertEqual(len(calls), 1)
        body = json.loads(calls[0]["body"])
        self.assertEqual({key: body[key] for key in ("session_id", "task_id", "epoch", "revision", "grant", "stream")},
                         {"session_id": SESSION, "task_id": "opaque", "epoch": 1, "revision": 2, "grant": True, "stream": True})
        self.assertTrue(body["request_id"])
        self.assertEqual(len(self.recovery_calls(page)), 1)
        self.assertEqual(page.locator(".agent-task-recovery").count(), 0)
        self.assertEqual(page.locator("#agentTaskSnapshot").get_attribute("data-verification-scope"), "verified")

    def test_rejected_resume_reloads_recovery_in_place_and_accepts_updated_revision(self):
        task = shape()
        page = self.recovery_page(task, recovery=recovery_view(), viewport={"width": 390, "height": 844})
        bar = page.locator(".agent-task-recovery")
        grant = bar.get_by_role("button", name="追加一轮预算并继续（剩余 2 次）", exact=True)
        grant.wait_for()
        fresh = recovery_view(revision=3)
        fresh["grant"]["remaining_grants"] = 1
        fresh["task"] = {**task, "revision": 3, "root_goal": "核验最新配置"}
        events = [_event(1, "turn.failed", {"code": "task_resume_stale", "task": None,
            "message": "任务或检查点已变化，请重新查看任务恢复入口。"})]
        page.evaluate("""([id, view, events]) => {
            const config = window.__kernelConfig;
            config.taskRecoveryBySession[id] = view;
            config.deferRecovery = true;
            config.resumeEvents = events;
        }""", [SESSION, fresh, events])
        grant.click()
        page.get_by_text(events[0]["payload"]["message"], exact=True).wait_for()
        page.wait_for_function("window.__recoveryDeferred.length === 1")
        self.assertEqual(page.locator("#agentTaskSnapshot").get_attribute("data-task-status"), "partial")
        page.evaluate("() => { window.__kernelConfig.deferRecovery = false; window.__recoveryDeferred[0].release(); }")
        updated = bar.get_by_role("button", name="追加一轮预算并继续（剩余 1 次）", exact=True)
        updated.wait_for()
        self.assertTrue(bar.get_by_role("button", name="刷新任务状态").is_visible())
        self.assertEqual(len(self.recovery_calls(page)), 2)
        self.assertIn("核验最新配置", page.locator("#agentTaskSnapshot").text_content() or "")
        updated.click()
        page.wait_for_function("window.__kernelCalls.filter(call => call.url === '/api/agent/tasks/resume').length === 2")
        requests = page.evaluate("window.__kernelCalls.filter(call => call.url === '/api/agent/tasks/resume')")
        self.assertEqual([json.loads(request["body"])["revision"] for request in requests], [2, 3])

    def test_explicit_empty_and_finished_snapshots_skip_reads_but_legacy_unknown_still_recovers(self):
        complete = copy.deepcopy(shape())
        complete.update(status="complete", remaining_obligation_ids=[])
        complete["obligations"][0]["state"] = "verified"
        for task in (None, complete, "missing"):
            with self.subTest(task=task):
                page = self.recovery_page(task, recovery=recovery_view())
                if task == "missing":
                    page.get_by_role("button", name="追加一轮预算并继续（剩余 2 次）", exact=True).wait_for()
                    self.assertEqual(len(self.recovery_calls(page)), 1)
                else:
                    self.assertEqual(self.recovery_calls(page), [])
                    self.assertEqual(page.locator(".agent-task-recovery").count(), 0)

    def test_navigation_aborts_old_read_and_ignored_abort_cannot_restore_controls(self):
        for target in ("new", "telegram"):
            with self.subTest(target=target):
                page = self.recovery_page(shape(), recovery=recovery_view(), deferred=True)
                page.wait_for_function("window.__recoveryDeferred.length === 1")
                if target == "new":
                    page.locator("#agentNewSession").click()
                    self.assertEqual(page.locator("#agentTranscript").inner_text(), "")
                else:
                    page.locator(f'[data-channel-open="{CHANNEL}"]').click()
                    page.get_by_text("Telegram 原会话", exact=True).wait_for()
                    self.assertTrue(page.locator("#agentComposer").is_hidden())
                self.assertTrue(page.evaluate("window.__recoveryDeferred[0].signal.aborted"))
                page.evaluate("() => window.__recoveryDeferred[0].release()")
                page.wait_for_function("window.__recoveryReturned === 1")
                page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                self.assertEqual(page.locator(".agent-task-recovery").count(), 0)
                self.assertEqual(len(self.recovery_calls(page)), 1)
                self.assertFalse(any(call["url"] == "/api/agent/tasks/resume" for call in page.evaluate("window.__kernelCalls")))
