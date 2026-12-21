"""本地确认额度由真实 SQLite 内核判定，Telegram 投递使用离线夹具。"""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import database as db
from app.agent import rate_limit
from app.agent.confirmation import SQLiteConfirmationStore
from app.agent.errors import ToolPipelineError
from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.ports.mediaflux_effects import MediaFluxEffectLifecycle
from app.agent.kernel.ports.mediaflux_policy import MediaFluxToolRateLimiter
from app.agent.kernel.session import AgentSession
from app.agent.kernel.tool_calls import PreparedEffect
from app.agent.models import ToolResult
from app.agent.transports import QueryEnvelope, TelegramKernelTransport
from app.bot import agent_adapter, agent_delivery
from tests.support import initialized_web_runtime, isolated_test_database
from tests.test_agent_kernel_core import ScriptedModel
from tests.test_agent_kernel_telegram_adapter import TELEBOT, Call, FakeBot, Message, terminal


@pytest.mark.parametrize("after_claim", [False, True], ids=["local-preflight", "after-write"])
def test_confirmation_quota_only_preserves_original_card_when_execution_never_started(monkeypatch, after_claim):
    attempts = []

    def no_network(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("Telegram 确认测试禁止出站")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr("app.modules.web_secret.get_web_secret", lambda: "tg-confirm-quota-fixture")
    monkeypatch.setattr(agent_adapter, "telegram_agent_access", lambda *_: "allowed")
    monkeypatch.setattr(agent_adapter, "agent_rate_limiter", SimpleNamespace(allow=lambda *_args, **_kwargs: True))
    publish = Mock(side_effect=terminal)
    settle = Mock()
    monkeypatch.setattr(agent_delivery, "publish_foreground_turn", publish)
    monkeypatch.setattr(agent_adapter, "_settle_candidate_draft", settle)

    owner = agent_adapter.telegram_agent_owner(-100, 7)
    session_id = agent_adapter.telegram_agent_session_id(-100, 7)
    scope = {"owner": owner, "session_id": session_id}
    tool_name = "downloads.submit"
    clock = [2_100_000_000.25]
    quota = rate_limit.AgentRateLimiter(shared=True, wall_clock=lambda: clock[0])
    monkeypatch.setattr(rate_limit, "agent_rate_limiter", quota)

    def execute(_arguments, fingerprint, _context):
        assert fingerprint == "fixture-fingerprint"
        with db.get_conn() as conn:
            conn.execute("INSERT INTO fixture_writes(value) VALUES ('submitted')")
        if after_claim:
            raise ToolPipelineError("执行已开始，后端返回调用频率限制", code="rate_limited")
        return ToolResult(True, "completed", "离线夹具已提交")

    def write_count():
        with db.get_conn() as conn:
            return conn.execute("SELECT count(*) FROM fixture_writes").fetchone()[0]

    tool = KernelToolSpec(
        name=tool_name, domain="downloads", description="离线确认夹具", effect=ToolEffect.WRITE,
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        prepare=lambda *_: PreparedEffect(preview={"summary": "离线下载夹具"}, snapshot_fingerprint="fixture-fingerprint"),
        execute_confirmed=execute,
    )
    model = ScriptedModel([
        [ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall("fixture-submit", tool_name, {})),
         ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")],
        [ModelEvent(ModelEventType.TEXT_DELTA, text="离线回执已生成。"),
         ModelEvent(ModelEventType.FINISH, finish_reason="stop")],
    ])

    def make_runtime():
        store = SQLiteKernelStore(secret_provider=lambda: "tg-confirm-quota-fixture")
        catalog = ToolCatalog([tool])
        pipeline = ToolPipeline(catalog=catalog, state_store=store, rate_limiter=MediaFluxToolRateLimiter(),
                                effect_store=ConfirmationEffectPlanStore(SQLiteConfirmationStore(clock=lambda: clock[0]),
                                                                         record_actions=True),
                                effect_lifecycle=MediaFluxEffectLifecycle())
        session = AgentSession(model=model, catalog=catalog, state_store=store, journal=store, pipeline=pipeline)
        return SimpleNamespace(store=store, telegram=TelegramKernelTransport(session), pipeline=pipeline)

    with isolated_test_database("tg-confirm-quota.db"):
        with db.get_conn() as conn:
            conn.execute("CREATE TABLE fixture_writes(value TEXT NOT NULL)")
        runtime = make_runtime()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        view = asyncio.run(runtime.telegram.query(QueryEnvelope(**scope, message="预览离线下载夹具")))
        assert view.approval is not None
        plan_id = view.approval.plan_id
        markup = agent_adapter._approval_markup(TELEBOT, view.approval, **scope, message_thread_id=41)
        original = Message("原确认卡", chat_id=-100, user_id=0, message_id=33)
        original.message_thread_id, original.reply_markup = 41, markup
        confirm = next(button.callback_data for button in markup.buttons if button.text == "确认执行")
        call = Call(confirm, original)
        bot = FakeBot()

        if not after_claim:
            _, limit, _ = rate_limit.tool_rate_limit_policy(tool_name)
            for _ in range(limit):
                assert rate_limit.consume_agent_tool(owner, tool_name, scope_suffix="confirmed").allowed

        agent_adapter.handle_agent_callback(bot, call, TELEBOT)
        if after_claim:
            assert write_count() == 1
            assert not bot.replies and publish.call_count == settle.call_count == 1
            assert any(edit[2] == original.message_id and "频率限制" in edit[0] for edit in bot.edits)
            assert asyncio.run(runtime.pipeline.get_pending_plan(**scope)) is None
        else:
            assert write_count() == 0 and len(model.requests) == 1
            publish.assert_not_called()
            settle.assert_not_called()
            assert all(edit[2] != original.message_id for edit in bot.edits)
            assert original.reply_markup is markup
            assert len(bot.replies) == 1
            notice, kwargs = bot.replies[0]
            assert kwargs["message_thread_id"] == 41
            assert "确认频率已达上限" in notice and "未执行业务操作" in notice
            assert "原确认卡" in notice and "75 秒" in notice
            pending = asyncio.run(runtime.pipeline.get_pending_plan(**scope))
            assert pending is not None and pending.plan_id == plan_id
            with db.get_conn() as conn:
                assert conn.execute("SELECT count(*) FROM telegram_notification_outbox").fetchone()[0] == 0

            clock[0] += 76
            runtime = make_runtime()
            call.id = "after-quota-window"
            agent_adapter.handle_agent_callback(bot, call, TELEBOT)
            assert write_count() == 1
            assert publish.call_count == settle.call_count == 1
            assert any(edit[2] == original.message_id for edit in bot.edits)
            assert asyncio.run(runtime.pipeline.get_pending_plan(**scope)) is None
    assert not attempts


def test_automatic_quota_renders_on_delivered_card_and_cold_resend_keeps_cancellation(monkeypatch):
    import telebot

    from app.repositories.discovery import get_media_watchlist
    from tests.telegram_delivery_test_harness import delivered_foreground_parts, offline_telegram_delivery
    from tests.test_agent_candidate_reply_recovery import VisibleBot, button_data
    from tests.test_agent_confirmation_rate_limit import ConfirmationQuotaRig

    with initialized_web_runtime():
        rig = ConfirmationQuotaRig()
        rig.watchlist(monkeypatch, "101", "102")
        monkeypatch.setattr(rate_limit, "agent_rate_limiter", rate_limit.AgentRateLimiter(
            shared=True, wall_clock=lambda: rig.now))
        bot = VisibleBot()

        def reopen():
            session = rig.session()
            return SimpleNamespace(store=session.state_store, session=session, telegram=TelegramKernelTransport(session))

        runtime = reopen()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        with offline_telegram_delivery(bot, chat_id=-100, user_id=7):
            message = Message("把测试收藏 102 加入探索收藏", message_id=34)
            message.message_thread_id = 41
            owner, session_id, _ = agent_adapter._session_for_source(-100, 7, message)
            scope = {"owner": owner, "session_id": session_id}
            asyncio.run(rig.grant_watchlist(runtime.session, **scope))
            rig.exhaust_confirmed_bucket(owner)
            view = agent_adapter._execute_query(bot, telebot, message, chat_id="-100", user_id="7", text=message.text)
            assert view.approval is not None
            [(row, part)] = delivered_foreground_parts(**scope, turn_id=view.turn_id)
            initial = bot.visible[row["message_id"]]
            assert "自动执行频率已达上限，尚未执行业务操作" in initial.text
            assert part["approval"]["confirmation_retry"]["origin"] == "automatic"
            assert button_data(initial, prefix="agk:c:").endswith(view.approval.plan_id)
            assert button_data(initial, prefix="agk:x:").endswith(view.approval.plan_id)

            early = Call(button_data(initial, prefix="agk:c:"), initial)
            original_text = initial.text
            agent_adapter.handle_agent_callback(bot, early, telebot)
            assert "确认频率已达上限" in bot.replies[-1][0] and "也可在原卡取消" in bot.replies[-1][0]
            assert initial.text == original_text
            assert get_media_watchlist("tmdb", "102", "tv") is None

            runtime = reopen()
            resend = Call(button_data(initial, prefix="agk:r:"), initial)
            resend.id = "cold-quota-resend"
            agent_adapter.handle_agent_callback(bot, resend, telebot)
            [restored] = [item for item in bot.visible.values() if item.reply_markup and item is not initial]
            assert restored.message_thread_id == 41
            assert "确认频率已达上限，本次未执行业务操作" in restored.text and "后可在有效期内手动确认" in restored.text
            cancel = Call(button_data(restored, prefix="agk:x:"), restored)
            assert cancel.data.endswith(view.approval.plan_id)
            cancel.id = "cold-quota-cancel"
            agent_adapter.handle_agent_callback(bot, cancel, telebot)
            assert bot.answers[-1][1] == "已取消"
            assert asyncio.run(runtime.session.pipeline.get_pending_plan(**scope)) is None
            assert not initial.reply_markup and not restored.reply_markup
            assert get_media_watchlist("tmdb", "102", "tv") is None and len(rig.model.requests) == 2
