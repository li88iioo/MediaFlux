"""候选引用、Telegram 投递与原卡重试的跨轮行为。"""
from __future__ import annotations

import asyncio
import json
import time
from copy import copy
from types import SimpleNamespace

import pytest
import requests
import telebot

from app.agent import rate_limit
from app.agent.domains.resources.selection import _target_options as product_target_options
from app.agent.feature_gate import initialize_runtime_fence
from app.agent.kernel.bootstrap import _capture_creation_binding
from app.agent.kernel.continuation import deliver_continuation_result
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.ports.mediaflux_policy import MediaFluxAuthorizationPolicy, MediaFluxToolRateLimiter
from app.agent.kernel.session import AgentSession
from app.agent.owner_routes import web_kernel_owner
from app.agent.transports import TelegramKernelTransport
from app.bot import agent_adapter, agent_delivery
from app.indexers import downloads
from app.indexers.downloads import download_target_readiness as product_target_readiness
from app.indexers.downloads import preview_indexer_download_batch as product_download_preview
from app.modules.telegram_notification_center import deliver_agent_continuation_group
from tests import test_agent_candidate_reply_recovery as cases
from tests.test_agent_native_read_wait import NativeModel
from tests.test_agent_telegram_candidate_resume import _task
from tests.test_agent_telegram_card_recovery import candidate_messages, outbox_part, reopen, source

native = cases.native
rig = cases.rig


def web(rig, session, message, request_id, **fields):
    response = rig.client.post("/api/agent/query", json={
        "session_id": session, "message": message, "request_id": request_id, "stream": False, **fields,
    })
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("channel,action", [
    ("web", "resumes"), ("telegram", "resumes"),
    ("web", "stopped"), ("telegram", "stopped"),
    ("web", "withdrawn"), ("telegram", "withdrawn"), ("telegram", "expired-keyboard"),
])
def test_read_quota_wait_preserves_authenticated_candidate_scope(rig, native, monkeypatch, channel, action):
    initialize_runtime_fence()
    clock = [time.time()]
    park_at = (int(clock[0]) // 60 + 2) * 60 + 1
    if action == "expired-keyboard":
        clock[0] = float(park_at - 895)
        display_clock = SimpleNamespace(time=lambda: clock[0])
        monkeypatch.setattr("app.agent.domains.resources.selection.time", display_clock)
        monkeypatch.setattr("app.agent.kernel.ports.resource_presentation.time", display_clock)
        monkeypatch.setattr("app.bot.agent_candidates.time", display_clock)
    monkeypatch.setattr(native.store, "_clock", lambda: clock[0])
    monkeypatch.setattr(rate_limit.agent_rate_limiter, "_wall_clock", lambda: clock[0])
    rig.session.continuation_binding = _capture_creation_binding()
    frontier = rig.session.pipeline
    monkeypatch.setattr(frontier, "rate_limiter", MediaFluxToolRateLimiter())
    monkeypatch.setattr(frontier, "authorization", MediaFluxAuthorizationPolicy())
    rig.session.model = cases.presenter(cases.A)
    if channel == "web":
        owner, session = web_kernel_owner("isolated-review"), "candidate_continuity"
        opened = web(rig, session, "找版本并展示。", "open-card")
        card = opened["candidate_view"]
        quote = {"text": opened["answer"], "candidate_ref": card["ref"]}
    else:
        opened = rig.send("找版本并展示。")
        card = opened.candidate_view
        quote = rig.answer_for(opened, cases.A)
        state = rig.load()
        owner, session = state.owner, state.session_id
        if action == "expired-keyboard":
            quote = copy(rig.card_for(opened, field="candidate_ref"))
            quote.text = ""
            clock[0] = float(park_at)
    target_id = cases.candidate_id(card)
    scope = {"owner": owner, "session_id": session}
    seen_pages = []
    search = native.service.search_media

    async def counted(request, *args, **kwargs):
        seen_pages.append(request.page)
        return await search(request, *args, **kwargs)

    monkeypatch.setattr(native.service, "search_media", counted)
    _, limit, cost = rate_limit.tool_rate_limit_policy("resources.search")
    assert any(not rate_limit.consume_agent_tool(owner, "resources.search").allowed for _ in range(limit // cost + 1))
    goal = "引用这个搜索答复，先核对第 2 页，再按这张原卡的第 1 项预览光鸭下载，等我确认。"
    preview_code = f"print(mf.resources.download([{target_id!r}], target='guangya'))"
    rig.session.model = NativeModel([f"print(mf.session.start_task(**{_task(goal)!r}))",
                                    f"print(len(mf.resources.search({cases.A!r}, page=2)['items']))"])
    status = (web(rig, session, goal, "quoted-search", reply_to=quote)["status"] if channel == "web"
              else rig.send(goal, reply=quote).status)
    parked = asyncio.run(native.store.load(**scope)).metadata["read_wait"]
    assert status == "waiting" and not seen_pages and parked["sdk_read"]["method"] == "resources.search"

    if action == "stopped":
        if channel == "web":
            response = rig.client.post("/api/agent/session/stop", json={"session_id": session})
            assert response.status_code == 200 and response.json()["status"] == "stopped"
        else:
            agent_adapter.handle_agent_stop(rig.bot, source("/agent_stop"))
            assert "当前会话活动已终结" in rig.bot.replies[-1][0]

    clock[0] = parked["due_at"]
    assert (clock[0] >= card["expires_at"]) == (action == "expired-keyboard")
    cold_store = SQLiteKernelStore(secret_provider=lambda: cases.resource_tests.SECRET, clock=lambda: clock[0])
    pipeline = native.pipeline(cold_store)
    pipeline.authorization = frontier.authorization
    pipeline.rate_limiter = frontier.rate_limiter
    steps = ["print(mf.resources.present([]))", preview_code] if action == "withdrawn" else [preview_code]
    model = NativeModel(steps)
    cold = AgentSession(model=model, catalog=pipeline.catalog, pipeline=pipeline, state_store=cold_store, journal=cold_store)
    cold.continuation_binding = rig.session.continuation_binding
    runtime = SimpleNamespace(store=cold_store, session=cold, telegram=TelegramKernelTransport(cold))
    monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
    monkeypatch.setattr("app.agent.kernel.bootstrap.get_agent_kernel_runtime", lambda: runtime)
    assert asyncio.run(cold.resume_wait(candidate=parked)) == (action != "stopped")
    state = asyncio.run(cold_store.load(**scope))
    if action == "stopped":
        assert state.metadata["read_wait"]["state"] == "cancelled"
        assert not seen_pages and not model.requests and not state.pending_effect_plan_id
        rig.preview.assert_not_called()
        return

    assert seen_pages == [2]
    if action == "withdrawn":
        assert state.metadata["ux_candidate_view"] is None and not state.pending_effect_plan_id
        rig.preview.assert_not_called()
        return
    if action == "expired-keyboard":
        assert not state.pending_effect_plan_id
        assert model.requests and '"resource_candidate_reply":' in model.requests[0].system_prompt
        rig.preview.assert_not_called()
        return

    assert state.metadata["ux_candidate_view"]["ref"] == card["ref"]
    plan = asyncio.run(pipeline.get_pending_plan(**scope))
    assert plan is not None and plan.arguments["result_ids"] == [target_id] and plan.arguments["target"] == "guangya"
    assert model.requests and '"resource_candidates":' in model.requests[0].system_prompt
    rig.preview.assert_called_once()
    if channel == "telegram":
        (delivery,) = state.metadata["continuation_deliveries"].values()
        assert delivery["delivery_route"] == {"chat_id": "-100", "message_thread_id": 9}
        assert asyncio.run(deliver_continuation_result(
            cold_store, delivery, prepare_delivery=agent_adapter.prepare_agent_continuation_delivery,
            publish_delivery=agent_adapter.publish_agent_continuation_delivery,
        ))
        row = outbox_part(delivery["delivery_id"], "approval")
        assert deliver_agent_continuation_group(row["event_key"]).delivered
        delivered = outbox_part(delivery["delivery_id"], "approval")
        physical_card = rig.bot.visible[delivered["message_id"]]
        assert physical_card.reply_markup and physical_card.message_thread_id == 9
        approval = json.loads(delivered["event_json"])["_agent_continuation_delivery"]["approval"]
        assert approval["plan_id"] == plan.plan_id
    assert not asyncio.run(cold.resume_wait(candidate=parked)) and seen_pages == [2]


def test_telegram_can_redisplay_a_candidate_suppressed_by_text_delivery(rig, native, monkeypatch):
    model = cases.presenter(cases.A)
    model.answer = "\n".join(f"分段答复 {i:02} " + "已逐项核对每个版本的字幕和分辨率。" * 7 for i in range(55))
    send = rig.bot.send_message
    unknown = []

    def lose_text_receipt(chat_id, text, **kwargs):
        message = send(chat_id, text, **kwargs)
        if "分段答复" in text and not unknown:
            unknown.append(message.message_id)
            raise requests.ReadTimeout("Telegram accepted this text but its response was lost")
        return message

    with monkeypatch.context() as fault:
        fault.setattr(rig.bot, "send_message", lose_text_receipt)
        opened = rig.send("找可点选的版本，逐项给出说明。", model=model)
    original = outbox_part("foreground:" + opened.turn_id, "candidate_ref")
    assert unknown and original["status"] == "suppressed" and not candidate_messages(rig.bot)
    assert not rig.load().metadata.get("ux_candidate_draft")
    visible = set(rig.bot.visible)
    _, cold_model = reopen(native, monkeypatch)
    command = source("/agent_plan candidates")
    agent_delivery.handle_agent_plan(rig.bot, command, telebot)
    (recovered,) = candidate_messages(rig.bot)
    assert recovered.message_thread_id == 9
    assert set(rig.bot.visible) - visible == {recovered.message_id}, "只能补发候选卡，不能重发正文"
    state = rig.load()
    assert state.metadata["ux_candidate_view"]["expires_at"] == opened.candidate_view["expires_at"]
    assert state.metadata["ux_candidate_draft"]["candidate_ref"] == opened.candidate_view["ref"]
    assert outbox_part("foreground:" + opened.turn_id, "candidate_ref") == original
    agent_delivery.handle_agent_plan(rig.bot, command, telebot)
    assert candidate_messages(rig.bot) == [recovered] and not cold_model.mock_calls
    assert any("/agent_plan candidates" in text for text, _ in rig.bot.replies)
    rig.preview.assert_not_called()


@pytest.mark.parametrize("channel", ["web", "telegram"])
def test_temporary_download_preflight_failure_leaves_the_same_choice_retryable(rig, monkeypatch, channel):
    logged_in = [True]
    monkeypatch.setattr("app.agent.domains.resources.selection._target_options", product_target_options)
    monkeypatch.setattr(downloads, "download_target_readiness", product_target_readiness)
    monkeypatch.setattr(downloads, "GuangYaClient", lambda: SimpleNamespace(logged_in=logged_in[0]))

    def lose_login(*args, **kwargs):
        logged_in[0] = False
        return product_download_preview(*args, **kwargs)

    if channel == "web":
        session = "candidate_preview_retry"
        opened = web(rig, session, "找候选。", "open-card")
        card = opened["candidate_view"]
        selection = {"ref": card["selection_ref"], "positions": [1], "target": "guangya"}
        with monkeypatch.context() as fault:
            fault.setattr(rig.preview, "side_effect", lose_login)
            failed = web(rig, session, "预览第一项", "first-preview", selection=selection)
        assert failed["error"]["code"] == "not_configured"
        logged_in[0] = True
        retried = web(rig, session, "重试原选择", "second-preview", selection=selection)
        assert retried["status"] == "approval_required"
        pending = rig.pending(owner=web_kernel_owner("isolated-review"), sid=session)
    else:
        opened = rig.send("找候选。")
        card = opened.candidate_view
        message = rig.card_for(opened, field="candidate_ref")
        assert rig.click(message, "e") == "选择已更新"
        assert rig.click(message, "i1") == "选择已更新"
        preview_button = cases.button_data(message, action="p")
        with monkeypatch.context() as fault:
            fault.setattr(rig.preview, "side_effect", lose_login)
            assert rig.click(message, "p") == "正在预检，尚未下载"
        assert rig.observed[-1].error_code == "not_configured" and not rig.pending()
        assert "上次预检时目标尚未就绪" in message.text and message.reply_markup
        assert cases.button_data(message, action="p") != preview_button
        logged_in[0] = True
        assert "状态已更新" in rig.click(message, data=preview_button)
        rig.preview.assert_called_once()
        assert rig.click(message, "p") == "正在预检，尚未下载"
        pending = rig.pending()
    assert pending is not None and pending.arguments["result_ids"] == [cases.candidate_id(card)]
    assert pending.arguments["target"] == "guangya" and rig.preview.call_count == 2
