"""准入前只展示无副作用的错误；任何已准入结果都保持可靠投递边界。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import telebot

from app import database as db
from app.agent.kernel import bootstrap
from app.agent.kernel.adapters import ApprovalView, TurnView
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.transports import TransportInputError
from app.bot import agent_adapter as adapter, agent_delivery as delivery
from app.bot.progress import TelegramProgress
from tests.support import isolated_test_database
from tests.telegram_delivery_test_harness import delivered_foreground_parts, offline_telegram_delivery
from tests.test_agent_kernel_core import ScriptedModel
from tests.test_agent_kernel_telegram_adapter import FakeBot, Message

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
def test_admission_error_fallback_checks_original_owner_topic_and_current_access(case, violation):
    progress = _progress()
    route = dict(ROUTE)
    if violation == "different_chat":
        route["chat_id"] = "-200"
    elif violation == "different_topic":
        route["message_thread_id"] = 43
    with patch.object(delivery, "telegram_owner_route_access", return_value="unauthorized" if violation == "revoked" else "allowed"):
        if violation == "different_chat":
            with pytest.raises(TransportInputError):
                delivery.publish_foreground_turn(SimpleNamespace(store=case.store), _rejection(),
                    owner=OWNER, session_id=SID, delivery_route=route, progress=progress)
        else:
            result = delivery.publish_foreground_turn(SimpleNamespace(store=case.store), _rejection(),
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
