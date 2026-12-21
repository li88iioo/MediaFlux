"""真实 SQLite、原生 SDK 与 Web/TG 入口的过期票据恢复回归。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

import pytest
import telebot

from app.agent.feature_gate import initialize_runtime_fence
from app.agent.kernel.bootstrap import _capture_creation_binding
from app.agent.kernel.model import ModelEvent, ModelEventType
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.session import AgentSession
from app.agent.kernel.session_service import SessionService
from app.agent.transports import WebKernelTransport
from app.bot import agent_adapter, agent_delivery, agent_recovery
from app.routes import agent_api
from tests import test_agent_candidate_reply_recovery as cases
from tests.test_agent_kernel_telegram_adapter import Message

native = cases.native
rig = cases.rig

_GOAL = "先查找候选并预览第一项，请保留后续核对进度。"
_SESSION = "confirmation_expiry_web"


class ContinueModel:
    def __init__(self):
        self.requests = []

    async def stream(self, request, *, cancellation):
        self.requests.append(request)
        yield ModelEvent(ModelEventType.TEXT_DELTA, text="已从持久检查点继续，只核对。")
        yield ModelEvent(ModelEventType.FINISH, finish_reason="stop")


def _message(text, number):
    message = Message(text, chat_id=-100, user_id=7, message_id=number)
    message.message_thread_id = 9
    return message


def _prepare_confirmation(rig, monkeypatch):
    initialize_runtime_fence()
    rig.session.continuation_binding = _capture_creation_binding()
    clock = [time.time()]
    monkeypatch.setattr(rig.session.pipeline.effect_store.store, "_clock", lambda: clock[0])
    args = {"root_goal": _GOAL, "source": _GOAL, "constraints": ["只预览，等待用户确认"], "obligations": [
        {"id": "component", "description": "随后核对下载器配置", "required": True,
         "acceptance": {"kind": "observed_component", "component": "qbittorrent"}},
    ]}
    rig.session.model = cases.resource_tests.ScriptModel(
        "from mf import resources, session\n"
        f"session.start_task(**{args!r})\n"
        "items = resources.search(title='Checkpoint Harbour')['items']\n"
        "identity = items[0]['result_id']\n"
        "resources.present([identity])\n"
        "resources.download([identity], target='guangya')\n"
    )
    return clock


@pytest.mark.parametrize("resolution", ["cancelled", "expired", "lookup_failed"])
def test_web_recovery_uses_actual_confirmation_validity(rig, native, monkeypatch, resolution):
    clock = _prepare_confirmation(rig, monkeypatch)
    preview = rig.client.post("/api/agent/query", json={
        "session_id": _SESSION, "request_id": "expiry-preview", "message": _GOAL, "stream": False,
    })
    assert preview.status_code == 200 and preview.json()["status"] == "approval_required", preview.text
    owner = agent_api.web_kernel_owner("isolated-review")
    plan = rig.pending(owner=owner, sid=_SESSION)
    assert plan and plan.plan_id == preview.json()["approval"]["plan_id"]
    path = f"/api/agent/sessions/{_SESSION}"
    rig.session.model = model = ContinueModel()

    def state():
        return asyncio.run(native.store.load(owner=owner, session_id=_SESSION))

    def recovery():
        response = rig.client.get(path + "/task-recovery")
        assert response.status_code == 200, response.text
        return response.json()["task_recovery"]

    def resume(checkpoint, request_id, **changes):
        return rig.client.post("/api/agent/tasks/resume", json={
            "session_id": _SESSION, "request_id": request_id, "stream": False, "grant": False,
            **{key: checkpoint[key] for key in ("task_id", "epoch", "revision")}, **changes,
        })

    during = recovery()
    original = state()
    assert during["reason"] == "confirmation_pending" and not during["can_resume"]
    still_pending = resume(during, "expiry-still-pending")
    assert still_pending.status_code == 409
    assert still_pending.json()["error"]["code"] == "task_confirmation_pending"
    assert state() == original and not model.requests

    if resolution == "cancelled":
        discarded = rig.client.post("/api/agent/actions/confirm/discard", json={
            "session_id": _SESSION, "request_id": "expiry-discard", "plan_id": plan.plan_id,
        })
        assert discarded.status_code == 200 and discarded.json()["discarded"] is True
    else:
        clock[0] = plan.expires_at + 1
        assert rig.client.get(path).json()["pending_approval"] is None
        if resolution == "lookup_failed":
            def unavailable(**_kwargs):
                raise sqlite3.OperationalError("isolated confirmation store failure")

            with monkeypatch.context() as fault:
                fault.setattr(rig.session.pipeline.effect_store, "get_active_plan", unavailable)
                unknown = recovery()
                assert unknown["reason"] == "confirmation_unavailable"
                assert not unknown["can_resume"] and not unknown["grant"]["available"]
                refused = resume(unknown, "expiry-lookup-failed")
                assert refused.status_code == 409
                assert refused.json()["error"]["code"] == "task_confirmation_unavailable"
                assert state() == original and not model.requests
        assert state() == original  # 查状态不写会话，是否授予准入仍由写入口判断。
        stale = resume(during, "expiry-stale-task", revision=during["revision"] + 1)
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "task_resume_stale"
        assert state() == original and not model.requests

    ready = recovery()
    assert ready["reason"] == "ready" and ready["can_resume"], ready
    resumed = resume(ready, "expiry-resume")
    assert resumed.status_code == 200 and resumed.json()["status"] in {"success", "partial"}, resumed.text
    assert state().pending_effect_plan_id == ""
    assert "pending_effect_binding" not in state().metadata and "pending_effect_goal" not in state().metadata
    assert len(model.requests) == 1 and rig.preview.call_count == 1

    old_confirm = rig.client.post("/api/agent/actions/confirm", json={
        "session_id": _SESSION, "plan_id": plan.plan_id, "request_id": "expiry-old-confirm",
    })
    assert old_confirm.status_code == 409
    assert len(model.requests) == 1


def test_telegram_expired_confirmation_exposes_working_resume_button(rig, monkeypatch):
    clock = _prepare_confirmation(rig, monkeypatch)
    preview = rig.send(_GOAL)
    assert preview.status == "approval_required" and preview.approval
    plan = rig.pending()
    assert plan and plan.plan_id == preview.approval.plan_id
    old_card = rig.card_for(preview, field="approval")

    def task(number):
        agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", number), telebot)
        return rig.bot.sent[-1]

    _, during, options = task(31001)
    assert "已有冻结计划等待确认" in during and options.get("reply_markup") is None
    clock[0] = plan.expires_at + 1
    agent_delivery.handle_agent_plan(rig.bot, _message("/agent_plan", 31002), telebot)
    assert "当前没有可确认的冻结计划" in rig.bot.replies[-1][0]

    def unavailable(**_kwargs):
        raise sqlite3.OperationalError("isolated confirmation store failure")

    with monkeypatch.context() as fault:
        fault.setattr(rig.session.pipeline.effect_store, "get_active_plan", unavailable)
        _, unknown, options = task(31003)
        assert "暂时无法核对确认计划" in unknown and options.get("reply_markup") is None

    _, ready, options = task(31004)
    assert "点击按钮后从持久进度继续" in ready and options["reply_markup"] is not None
    assert rig.load().pending_effect_plan_id == plan.plan_id
    recovery_card = next(message for message in reversed(rig.bot.visible.values())
                         if message.text == ready and message.reply_markup is not None)
    rig.session.model = model = ContinueModel()
    assert "正在恢复已保存的任务" in rig.click(recovery_card, prefix="agk:t:")
    assert len(model.requests) == 1 and rig.preview.call_count == 1
    assert not rig.load().pending_effect_plan_id
    before_old_click = rig.load()
    assert "已处理或被替代" in rig.click(old_card, prefix="agk:x:")
    assert rig.load() == before_old_click and len(model.requests) == 1


def test_web_expired_preview_can_reselect_the_same_batch_after_cold_start(rig, native, monkeypatch):
    def query(request_id, **data):
        response = rig.client.post("/api/agent/query", json={
            "session_id": _SESSION, "request_id": request_id, "stream": False, **data,
        })
        assert response.status_code == 200, response.text
        return response.json()

    published = query("candidate-search", message=f"查找 {cases.A} 并展示候选")
    candidate = published["candidate_view"]
    assert candidate, published

    def choose(request_id, position):
        return query(request_id, message=f"预览第 {position} 项", selection={
            "ref": candidate["selection_ref"], "positions": [position], "target": "guangya",
        })

    first = choose("candidate-first", 1)
    assert first["status"] == "approval_required", first
    owner = agent_api.web_kernel_owner("isolated-review")
    scope = {"owner": owner, "session_id": _SESSION}
    old = rig.pending(owner=owner, sid=_SESSION)
    assert old.plan_id == first["approval"]["plan_id"]
    assert time.time() < old.expires_at < candidate["expires_at"]

    store = SQLiteKernelStore(secret_provider=lambda: cases.resource_tests.SECRET)
    pipeline = native.pipeline(store)
    clock = [time.time()]
    monkeypatch.setattr(pipeline.effect_store.store, "_clock", lambda: clock[0])
    model = ContinueModel()
    session = AgentSession(model=model, catalog=pipeline.catalog, pipeline=pipeline, state_store=store, journal=store)
    runtime = cases.NS(store=store, session=session, web=WebKernelTransport(session))
    monkeypatch.setattr(agent_api, "get_agent_kernel_runtime", lambda: runtime)

    before = asyncio.run(store.load(**scope))
    still_pending = choose("candidate-before-expiry", 2)
    assert still_pending["error"]["code"] == "selection_invalid"
    assert asyncio.run(store.load(**scope)) == before and rig.preview.call_count == 1

    clock[0] = old.expires_at + 1
    restored = rig.client.get(f"/api/agent/sessions/{_SESSION}").json()
    assert restored["pending_approval"] is None
    assert asyncio.run(store.load(**scope)) == before
    retried = choose("candidate-after-expiry", 2)
    assert retried["status"] == "approval_required", retried
    replacement = asyncio.run(pipeline.get_pending_plan(**scope))
    assert replacement.plan_id != old.plan_id
    assert replacement.arguments["result_ids"] == [cases.candidate_id(candidate, 2)]
    assert not model.requests and rig.preview.call_count == 2


def test_telegram_candidate_recovery_command_reaches_native_sdk_and_model(rig, monkeypatch):
    pending_plan = SessionService.pending_plan
    receipts = []

    async def record(service, *args, **kwargs):
        result = await pending_plan(service, *args, **kwargs)
        receipts.append(result)
        return result

    monkeypatch.setattr(SessionService, "pending_plan", record)
    rig.session.interaction_status_provider = agent_delivery.interaction_status
    started = rig.send("查找并展示候选。", model=cases.presenter(cases.A))
    assert started.candidate_view
    model = cases.resource_tests.ScriptModel(
        "from mf import session\n"
        "print(session.pending_plan('inspect')['data']['interaction']['recovery']['candidate_command'])\n"
    )
    assert rig.send("刚才的卡片如果没有看到，我能用什么命令查看？", model=model).status == "success"
    owner, sid, _ = agent_adapter._session_for_source("-100", "7", _message("read", 31010))
    receipt, = receipts
    assert receipt["ok"] and not receipt["data"]["pending"]
    expected = "/agent_plan candidates"
    recovery = receipt["data"]["interaction"]["recovery"]
    assert recovery["plan_command"] == "/agent_plan" and recovery["candidate_command"] == expected
    fact_line = next(line for line in model.requests[0].system_prompt.splitlines() if line.startswith("宿主通道事实"))
    assert json.loads(fact_line[fact_line.index("{"):])["recovery"]["candidate_command"] == expected
    latest_tool = next(message for message in reversed(model.requests[-1].messages) if message.role == "tool")
    assert expected in str(latest_tool.content)

    before = rig.load().metadata["ux_candidate_view"]["ref"]
    agent_delivery.handle_agent_plan(rig.bot, _message(expected, 31011), telebot)
    assert "批选" in rig.bot.sent[-1][1] and rig.bot.sent[-1][2].get("reply_markup") is not None
    assert rig.load().metadata["ux_candidate_view"]["ref"] == before

    for channel, command in (("web", expected), ("telegram", expected + " extra")):
        rig.session.interaction_status_provider = lambda **_kwargs: {"recovery": {"candidate_command": command}}
        status = asyncio.run(rig.session.interaction_status(owner=owner, session_id=sid, channel=channel))
        assert "candidate_command" not in status["recovery"]

