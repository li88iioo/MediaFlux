"""准入前只展示无副作用的错误；任何已准入结果都保持可靠投递边界。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import telebot

from app import config, database as db
from app.agent.kernel import bootstrap
from app.agent.kernel.adapters import ApprovalView, TurnView
from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.session_guard import session_scope_guard
from app.agent.transports import TransportInputError
from app.bot import agent_adapter as adapter, agent_delivery as delivery
from app.bot.progress import TelegramProgress
from app.discovery.models import MediaCard
from app.discovery.service import DiscoveryService
from app.repositories.discovery import list_media_watchlist
from tests.support import initialized_web_runtime, isolated_test_database
from tests.telegram_delivery_test_harness import delivered_foreground_parts, offline_telegram_delivery
from tests.test_agent_kernel_core import ScriptedModel
from tests.test_agent_kernel_telegram_adapter import Call, FakeBot, Message
from tests.test_agent_session_result import native_workspace as native_workspace  # noqa: PLC0414

OWNER = "tg:v1:-100\x1f7"
SID = adapter.telegram_agent_session_id(-100, 7)
ROUTE = {"chat_id": "-100", "message_thread_id": 42}


@pytest.fixture
def case():
    bot = FakeBot()
    with isolated_test_database("admission-delivery.db"), offline_telegram_delivery(bot, chat_id=-100, user_id=7):
        store = SQLiteKernelStore()
        yield SimpleNamespace(bot=bot, store=store)


def _rejection(**changes):
    return replace(TurnView(SID, "admission-error", "query-error", "failed", event_count=1,
        error_code="workspace_unavailable", error_message="代码工作区隔离不可用，请检查用户命名空间与沙箱权限。"), **changes)


def _rows():
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM telegram_notification_outbox")]


def _progress():
    return SimpleNamespace(chat_id="-100", message_thread_id=42, finish=Mock(return_value=True))


def test_real_admission_error_closes_original_topic_without_fabricating_session(case):
    model = ScriptedModel([])
    reason = "代码工作区隔离不可用。请检查系统用户命名空间及沙箱权限。"
    with patch.object(bootstrap, "workspace_unavailable_reason", return_value=reason):
        runtime = bootstrap.build_agent_kernel_runtime(model=model, store=case.store)
    source = Message("查看运行状态", message_id=981)
    source.message_thread_id = 42
    with patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime), \
         patch.object(adapter.agent_rate_limiter, "allow", return_value=True):
        view = adapter._execute_query(case.bot, telebot, source, chat_id="-100", user_id="7", text=source.text)
    assert view.status == "failed" and view.error_code == "workspace_unavailable" and view.event_count == 1
    assert model.requests == []
    assert reason in case.bot.edits[-1][0]
    assert case.bot.edits[-1][1] == "-100" and case.bot.edits[-1][3]["reply_markup"] is None
    assert all(kwargs["message_thread_id"] == 42 for _, _, kwargs in case.bot.sent)
    assert case.store.load_existing_session(owner=OWNER, session_id=view.session_id) is None
    assert _rows() == [], "准入拒绝不能伪造持久会话或已入队结果"


@pytest.mark.parametrize("changes", [
    {"approval": ApprovalView("plan_1234567890abcdef", "cloud.change", "WRITE", {}, {}, "2099-01-01T00:00:00Z")},
    {"effect_result": {"ok": True, "summary": "云盘已提交"}},
    {"task": {}},
    {"candidate_view": {"items": [{"result_id": "candidate-1"}]}},
    {"tool_calls": ("agent.run_code",)},
    {"answer": "业务结果"},
    {"status": "partial"},
    {"event_count": 2},
    {"error_code": "internal_error"},
])
def test_unpersisted_business_result_never_uses_admission_error_fallback(case, changes):
    progress = _progress()
    with pytest.raises(TransportInputError):
        delivery.publish_foreground_turn(SimpleNamespace(store=case.store), _rejection(**changes),
            owner=OWNER, session_id=SID, delivery_route=ROUTE, progress=progress)
    progress.finish.assert_not_called()
    assert _rows() == [] and case.store.load_existing_session(owner=OWNER, session_id=SID) is None


@pytest.mark.parametrize("violation", ["different_chat", "different_topic", "revoked"])
@pytest.mark.parametrize("existing_session", [False, True])
def test_admission_error_fallback_checks_original_owner_topic_and_current_access(case, violation, existing_session):
    progress = _progress()
    route = dict(ROUTE)
    view = _rejection()
    if existing_session:
        asyncio.run(case.store.begin_turn(owner=OWNER, session_id=SID, request_id="original"))
        view = _rejection(error_code="effect_in_progress")
    if violation == "different_chat":
        route["chat_id"] = "-200"
    elif violation == "different_topic":
        route["message_thread_id"] = 43
    with patch.object(delivery, "telegram_owner_route_access", return_value="unauthorized" if violation == "revoked" else "allowed"):
        if violation == "different_chat":
            with pytest.raises(TransportInputError):
                delivery.publish_foreground_turn(SimpleNamespace(store=case.store), view,
                    owner=OWNER, session_id=SID, delivery_route=route, progress=progress)
        else:
            result = delivery.publish_foreground_turn(SimpleNamespace(store=case.store), view,
                owner=OWNER, session_id=SID, delivery_route=route, progress=progress)
            assert not result.accepted
    progress.finish.assert_not_called()
    assert _rows() == []


def test_existing_session_failure_uses_outbox_and_never_direct_error_fallback(case):
    _, state = asyncio.run(case.store.begin_turn(owner=OWNER, session_id=SID, request_id="admitted"))
    progress = TelegramProgress(case.bot, telebot, "-100", "既有请求", mode="edit", message_id=991,
        message_thread_id=42)
    with patch.object(progress, "finish", wraps=progress.finish) as direct_finish:
        with pytest.raises(TransportInputError, match="生命周期"):
            delivery.publish_foreground_turn(SimpleNamespace(store=case.store), _rejection(),
                owner=OWNER, session_id=SID, delivery_route=ROUTE, progress=progress)
        assert _rows() == []
        result = delivery.publish_foreground_turn(SimpleNamespace(store=case.store), _rejection(lifecycle_id=state.lifecycle_id),
            owner=OWNER, session_id=SID, delivery_route=ROUTE, progress=progress)
        direct_finish.assert_not_called()
    assert result.accepted and result.delivered
    delivered_foreground_parts(owner=OWNER, session_id=SID, turn_id="admission-error")
    assert case.bot.edits[-1][2] == 991 and "沙箱权限" in case.bot.edits[-1][0]


@pytest.fixture
def watchlist_approval(monkeypatch, native_workspace):
    bot = FakeBot()
    with initialized_web_runtime(), offline_telegram_delivery(bot, chat_id=-100, user_id=7):
        config.set_and_save({"TG_CHAT_ID": "-100", "TG_AGENT_ALLOWED_USER_IDS": "7",
                             "TG_AGENT_ENABLED": "1", "DISCOVERY_ENABLED": "1"})
        monkeypatch.setattr(DiscoveryService, "get_detail", lambda *_: MediaCard(
            provider="tmdb", media_type="tv", external_id="914", title="等待确认回归",
        ))
        model = ScriptedModel([[
            ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
                "watchlist", "agent.run_code",
                {"code": "from mf import watchlist\nwatchlist.add('tmdb', 'tv', '914')"},
            )),
            ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls"),
        ], [
            ModelEvent(ModelEventType.TEXT_DELTA, text="已按回执核对收藏。"),
            ModelEvent(ModelEventType.FINISH, finish_reason="stop"),
        ]])
        runtime = bootstrap.build_agent_kernel_runtime(model=model)
        monkeypatch.setattr(adapter, "get_agent_kernel_runtime", lambda: runtime)
        source = Message("收藏这部剧", message_id=982)
        source.message_thread_id = 42
        view = adapter._execute_query(bot, telebot, source, chat_id="-100", user_id="7", text=source.text)
        assert view.approval is not None, view
        assert view.approval.tool_name == "watchlist.add"
        assert list_media_watchlist() == []
        parts = delivered_foreground_parts(turn_id=view.turn_id)
        card_id = parts[-1][0]["message_id"]
        text, _, _, markup = next(edit for edit in bot.edits if edit[2] == card_id and edit[3].get("reply_markup"))
        button = next(button for row in markup["reply_markup"].inline_keyboard for button in row
                      if button.callback_data.startswith("agk:c:"))
        card = Message(text, user_id=0, message_id=card_id)
        card.message_thread_id = 42
        click = Call(button.callback_data, card)
        yield bot, model, runtime, view, card_id, click


def test_stop_latched_during_session_lock_rejects_the_delivered_approval(watchlist_approval):
    bot, model, runtime, view, card_id, click = watchlist_approval
    scope = {"owner": OWNER, "session_id": view.session_id}
    stop = Message("/stop", message_id=985)
    stop.message_thread_id = 42
    assert asyncio.run(runtime.session.activity(**scope)) is None
    with session_scope_guard(**scope, kind="delivery"):
        # 模拟投递 worker 持有同一会话锁时，独立处理 /stop。
        with ThreadPoolExecutor(max_workers=1) as workers:
            workers.submit(adapter.handle_agent_stop, bot, stop).result(timeout=8)
        state = asyncio.run(runtime.store.load(**scope))
        assert state.metadata["stop_requested_generation"] == state.generation
        assert state.pending_effect_plan_id == view.approval.plan_id

    current_plan = asyncio.run(runtime.session.pipeline.get_pending_plan_from_state(state))
    adapter.handle_agent_callback(bot, click, telebot)
    assert list_media_watchlist() == [], "旧确认卡在停止标记保存后仍写入了探索收藏"
    assert current_plan is None and len(model.requests) == 1
    after = asyncio.run(runtime.store.load(**scope))
    assert not after.pending_effect_plan_id and not after.metadata.get("confirmed_publication")
    delivery.recover_plan_settlements(ROUTE["chat_id"])
    from app.modules.telegram_notification_center import drain_telegram_notifications

    drain_telegram_notifications()
    assert any(delivery.PLAN_CANCELLED_TEXT in body and message_id == card_id and not options.get("reply_markup")
               for body, _, message_id, options in bot.edits)


def test_stop_before_ticket_claim_prevents_the_write(monkeypatch, watchlist_approval):
    bot, model, runtime, view, card_id, click = watchlist_approval
    entered, release = Event(), Event()
    claim = runtime.session.pipeline.effect_store.claim

    def claim_after_stop(**kwargs):
        entered.set()
        assert release.wait(8)
        return claim(**kwargs)

    monkeypatch.setattr(runtime.session.pipeline.effect_store, "claim", claim_after_stop)
    scope = {"owner": OWNER, "session_id": view.session_id}
    stop = Message("/stop", message_id=985)
    stop.message_thread_id = 42
    with ThreadPoolExecutor(max_workers=1) as workers:
        confirming = workers.submit(adapter.handle_agent_callback, bot, click, telebot)
        try:
            assert entered.wait(8)
            adapter.handle_agent_stop(bot, stop)
            stopped = asyncio.run(runtime.store.load(**scope))
            assert stopped.metadata["stop_requested_generation"] == stopped.generation
            assert stopped.pending_effect_plan_id == view.approval.plan_id
            assert not stopped.metadata.get("confirmed_publication")
        finally:
            release.set()
        confirming.result(timeout=8)

    assert list_media_watchlist() == []
    assert len(model.requests) == 1
    current = asyncio.run(runtime.store.load(**scope))
    assert not current.pending_effect_plan_id and not current.metadata.get("confirmed_publication")
    delivery.recover_plan_settlements(ROUTE["chat_id"])
    from app.modules.telegram_notification_center import drain_telegram_notifications

    drain_telegram_notifications()
    assert any(delivery.PLAN_CANCELLED_TEXT in body and message_id == card_id and not options.get("reply_markup")
               for body, _, message_id, options in bot.edits)


def test_message_during_real_sdk_confirmation_explains_that_it_was_not_admitted(monkeypatch, watchlist_approval):
    bot, model, runtime, view, card_id, click = watchlist_approval
    held, release = Event(), Event()
    add_watchlist = DiscoveryService.add_watchlist
    writes = []

    def write_after_message(card, *, expected_absent=False):
        held.set()
        assert release.wait(10)
        writes.append(card.external_id)
        return add_watchlist(card, expected_absent=expected_absent)

    monkeypatch.setattr(DiscoveryService, "add_watchlist", staticmethod(write_after_message))
    scope = {"owner": OWNER, "session_id": view.session_id}
    followup = Message("再问一次收藏状态", message_id=983)
    followup.message_thread_id = 42
    with ThreadPoolExecutor(max_workers=1) as workers:
        confirming = workers.submit(adapter.handle_agent_callback, bot, click, telebot)
        try:
            assert held.wait(10), (bot.answers, bot.replies, bot.edits)
            before = asyncio.run(runtime.store.load(**scope))
            outbox_before = _rows()
            first_edit_count = len(bot.edits)
            first_send_count = len(bot.sent)
            assert adapter.handle_agent_message(bot, telebot, followup)
            events = asyncio.run(runtime.store.list_events(**scope))
            rejected = [event for event in events if event["request_id"] == adapter._request_id(followup, followup.text)]
            assert [event["payload"]["code"] for event in rejected] == ["effect_in_progress"]
            assert asyncio.run(runtime.store.load(**scope)) == before
            assert _rows() == outbox_before and list_media_watchlist() == [] and len(model.requests) == 1
            busy_edits = bot.edits[first_edit_count:]
            assert all(options["message_thread_id"] == 42 for _, _, options in bot.sent[first_send_count:])
        finally:
            release.set()
            confirming.result(timeout=10)

    assert writes == ["914"]
    assert [row["external_id"] for row in list_media_watchlist()] == ["914"]
    assert any("加入探索收藏" in body and message_id == card_id for body, _, message_id, _ in bot.edits)
    adapter.handle_agent_callback(bot, click, telebot)
    assert writes == ["914"] and len(model.requests) == 2
    assert any("已确认的写操作正在执行" in body and message_id != card_id
               for body, _, message_id, _ in busy_edits), busy_edits
