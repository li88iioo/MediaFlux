"""认证 Web 恢复协议和真实前端恢复控件；无模型、网络或媒体副作用。"""
from __future__ import annotations

import json
import shutil
import subprocess
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.agent.kernel.events import AgentEventType, EventFactory
from app.routes import agent_api

OWNER = "webk:v1:" + "b" * 64
SESSION = "session_recovery_fixture"


class RecoverySession:
    def __init__(self):
        self.reads = []
        self.resumes = []

    async def task_recovery(self, **kwargs):
        self.reads.append(kwargs)
        return {"task_id": "task-fixture", "epoch": 1, "revision": 2, "can_resume": False,
                "budget_exhausted": True, "grant": {"available": True, "remaining_grants": 2}}

    async def resume_task(self, **kwargs):
        self.resumes.append(kwargs)
        factory = EventFactory(session_id=kwargs["session_id"], turn_id="recovery-turn", request_id=kwargs["request_id"])
        yield factory.create(AgentEventType.TURN_STARTED)
        yield factory.create(AgentEventType.TURN_COMPLETED, status="partial", answer="已沿用检查点继续处理。")


@pytest.fixture
def recovery_client():
    session = RecoverySession()
    app = FastAPI()
    app.include_router(agent_api.router)
    with (patch.object(agent_api, "require_api_login") as login,
          patch.object(agent_api, "_require_enabled"), patch.object(agent_api, "_owner", return_value=OWNER),
          patch.object(agent_api, "_check_rate_limit"),
          patch.object(agent_api, "get_agent_kernel_runtime", return_value=types.SimpleNamespace(session=session)),
          TestClient(app) as client):
        yield client, session, login


def request_body(**extra):
    return {"session_id": SESSION, "task_id": "task-fixture", "epoch": 1, "revision": 2,
            "request_id": "web-explicit-action-1", "grant": True, "stream": False, **extra}


def test_task_recovery_is_authenticated_read_only_and_has_no_store_cache(recovery_client):
    client, session, login = recovery_client
    response = client.get(f"/api/agent/sessions/{SESSION}/task-recovery")
    assert response.status_code == 200
    assert response.json()["task_recovery"]["grant"]["available"] is True
    assert response.headers["Cache-Control"] == "private, no-store"
    assert session.reads == [{"owner": OWNER, "session_id": SESSION}]
    assert session.resumes == []
    login.assert_called_once()


def test_resume_carries_explicit_budget_authorization_and_fixed_web_owner(recovery_client):
    client, session, _ = recovery_client
    response = client.post("/api/agent/tasks/resume", json=request_body())
    assert response.status_code == 200
    assert response.json()["status"] == "partial"
    assert session.resumes == [{"owner": OWNER, "session_id": SESSION, "task_id": "task-fixture",
        "epoch": 1, "revision": 2, "request_id": "web-explicit-action-1", "grant": True,
        "channel": "web", "delivery_route": {}}]


@pytest.mark.parametrize("change", [
    {"grant": "true"}, {"grant": 1}, {"epoch": True}, {"revision": 0}, {"request_id": ""},
    {"owner": "tg:v1:-100\x1f7"}, {"delivery_route": {"chat_id": "-100"}}, {"stream": "true"},
])
def test_resume_rejects_forged_identity_route_or_ambiguous_authorization(recovery_client, change):
    client, session, _ = recovery_client
    assert client.post("/api/agent/tasks/resume", json=request_body(**change)).status_code == 400
    assert session.resumes == []


def test_resume_requires_fresh_authenticated_request_and_explicit_grant_field(recovery_client):
    client, session, login = recovery_client
    data = request_body()
    data.pop("grant")
    assert client.post("/api/agent/tasks/resume", json=data).status_code == 400
    login.side_effect = HTTPException(status_code=401, detail="login required")
    assert client.post("/api/agent/tasks/resume", json=request_body()).status_code == 401
    assert client.get(f"/api/agent/sessions/{SESSION}/task-recovery").status_code == 401
    assert session.resumes == []
    assert session.reads == []


def test_resume_stream_keeps_native_event_protocol_and_request_identity(recovery_client):
    client, session, _ = recovery_client
    response = client.post("/api/agent/tasks/resume", json=request_body(stream=True, grant=False))
    assert response.status_code == 200
    events = [json.loads(line) for line in response.text.splitlines()]
    assert [event["type"] for event in events] == ["turn.started", "turn.completed"]
    assert all(event["request_id"] == "web-explicit-action-1" for event in events)
    assert session.resumes[-1]["grant"] is False


def test_web_controls_show_explicit_grant_for_exhaustion_and_never_on_telegram_mirror():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable")
    source = (Path(__file__).resolve().parents[1] / "app/static/js/agent.js").read_text()
    functions = source.split("    let taskRecoveryBar = null;", 1)[1].split("    async function sendQuery(", 1)[0]
    program = """
        let taskRecoveryBar = null, viewingChannel = '';
        const document = {createElement: tag => ({tag, children: [], append(...items) { this.children.push(...items); },
            setAttribute() {}, addEventListener() {}, remove() {}})};
        const composer = {before() {}};
    """ + functions + """
        let input = '';
        for await (const chunk of process.stdin) input += chunk;
        const results = JSON.parse(input).map(item => {
            viewingChannel = item.mirror ? 'telegram-read-only' : '';
            renderTaskRecovery(item.task, {});
            return taskRecoveryBar ? taskRecoveryBar.children.map(node => node.textContent) : [];
        });
        process.stdout.write(JSON.stringify(results));
    """
    task = {"task_id": "task-fixture", "status": "partial", "can_resume": False, "budget_exhausted": True,
            "grant": {"available": True, "remaining_grants": 2}}
    cases = [{"task": task}, {"task": {**task, "grant": {"available": False}}},
             {"task": task, "mirror": True}, {"task": {**task, "status": "complete"}},
             {"task": {**task, "budget": {"used": {"token": 1_000_000, "active": 900},
                        "limit": {"model": None, "tool": None, "token": 1_000_000, "active": 900}},
                       "grant": {**task["grant"], "increment": {"model": None, "tool": None, "token": 1_000_000, "active": 900}}}}]
    result = subprocess.run([node, "--input-type=module", "-e", program], input=json.dumps(cases),
                            text=True, capture_output=True, check=True, timeout=15)
    output = json.loads(result.stdout)
    assert "追加一轮预算并继续（剩余 2 次）" in output[0]
    assert all("追加一轮预算并继续" not in text for text in output[1])
    assert output[2:4] == [[], []]
    assert "估算 Token 额度 1000000" in output[4][0]
    assert "活跃执行秒 900" in output[4][0]
    assert "不代表实际计费用量" in output[4][0]


def test_web_recovery_reads_coalesce_inflight_and_reject_cancelled_or_foreign_results():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable")
    from tests.test_agent_task_consumer_controls import shape

    source = (Path(__file__).resolve().parents[1] / "app/static/js/agent.js").read_text()
    classifier = "function classifyPublicTask(" + source.split("    function classifyPublicTask(", 1)[1].split(
        "    function clearTaskSnapshot(", 1
    )[0]
    loader = "let taskRecoveryBar = null;" + source.split("    let taskRecoveryBar = null;", 1)[1].split(
        "    function renderTaskRecovery(", 1
    )[0]
    program = """
        import assert from 'node:assert/strict';
        const window = globalThis;
        let sessionId = 'saved-session', sessionLoadGeneration = 1;
        let viewingChannel = '', busy = false, initialRestore = false;
        const calls = [], renders = [];
        function isCurrentSessionOwner(owner) {
            return owner.sessionId === sessionId && owner.sessionGeneration === sessionLoadGeneration;
        }
        function fetchJSON(url, options) {
            return new Promise(resolve => calls.push({url, options, resolve}));
        }
        function renderTaskRecovery(task, owner) { renders.push({task, owner}); }
    """ + classifier + loader + """
        let input = '';
        for await (const chunk of process.stdin) input += chunk;
        const task = JSON.parse(input);
        updateTaskRecoverySnapshot(task);
        const first = loadTaskRecovery(), duplicate = loadTaskRecovery();
        assert.equal(calls.length, 1);
        assert.equal(calls[0].options.cache, 'no-store');
        calls[0].resolve({session_id: sessionId, task_recovery: {grant: {remaining_grants: 2}}});
        await Promise.all([first, duplicate]);
        assert.equal(renders.length, 1);

        // 在途合并不是缓存：显式刷新同一 task/revision 仍取得最新预算。
        const refreshed = loadTaskRecovery();
        assert.equal(calls.length, 2);
        calls[1].resolve({session_id: sessionId, task_recovery: {grant: {remaining_grants: 1}}});
        await refreshed;
        assert.equal(renders.at(-1).task.grant.remaining_grants, 1);

        const oldRevision = loadTaskRecovery();
        updateTaskRecoverySnapshot({...task, revision: task.revision + 1});
        assert.equal(calls[2].options.signal.aborted, true);
        calls[2].resolve({session_id: sessionId, task_recovery: {grant: {remaining_grants: 2}}});
        await oldRevision;
        assert.equal(renders.length, 2);

        const oldSession = loadTaskRecovery();
        sessionId = 'different-session';
        sessionLoadGeneration++;
        clearTaskRecovery();
        assert.equal(calls[3].options.signal.aborted, true);
        calls[3].resolve({session_id: 'saved-session', task_recovery: {can_resume: true}});
        await oldSession;
        assert.equal(renders.length, 2);
        viewingChannel = 'telegram-mirror';
        await loadTaskRecovery();
        assert.equal(calls.length, 4);

        viewingChannel = '';
        updateTaskRecoverySnapshot(null);
        await loadTaskRecovery();
        updateTaskRecoverySnapshot({...task, status: 'complete', remaining_obligation_ids: [],
            obligations: task.obligations.map(item => ({...item, state: 'verified'}))});
        await loadTaskRecovery();
        assert.equal(calls.length, 4);

        // 旧快照未提供 task 仍核对恢复，但跨会话响应没有展示权。
        updateTaskRecoverySnapshot(undefined);
        const unknown = loadTaskRecovery();
        assert.equal(calls.length, 5);
        calls[4].resolve({session_id: 'foreign-session', task_recovery: {can_resume: true}});
        await unknown;
        assert.equal(renders.length, 2);
        process.stdout.write('verified');
    """
    result = subprocess.run([node, "--input-type=module", "-e", program], input=json.dumps(shape()),
                            text=True, capture_output=True, check=True, timeout=15)
    assert result.stdout == "verified"
