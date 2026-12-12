"""Telegram 投递竞态回归。使用隔离 SQLite、离线 Bot 与受控的请求交错。"""
from __future__ import annotations

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

import telebot

from app.agent.kernel.adapters import TurnView
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.lifecycle import AgentSessionLifecycle
from app.agent.kernel.session import AgentSession
from app.agent.kernel.state_types import StateUpdate
from app.bot import agent_adapter as adapter
from app.bot import agent_delivery as delivery
from app.modules import telegram_notification_center as center
from app.modules.telegram_topic_routing import create_session_callback_route
from tests import test_agent_foreground_delivery as fixtures


class TelegramDeliveryRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.ForegroundDeliveryTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("离线回归禁止联网")))
        self.enterContext(patch("socket.socket.connect_ex", side_effect=AssertionError("离线回归禁止联网")))

    def test_late_rejected_confirmation_preserves_the_successful_card(self) -> None:
        fixture = self.fixture
        source = fixtures.Message(user_id=0, message_id=304)
        source.message_thread_id = 42
        published = delivery.publish_current_plan(
            fixture.runtime, owner=fixtures.OWNER, session_id=fixture.session_id,
            delivery_route=fixtures.ROUTE, request_id="confirm-race-initial-card",
            page=0, edit_message_id=source.message_id,
        )
        self.assertTrue(published and published.delivered)
        token = create_session_callback_route(fixtures.OWNER, fixture.session_id, 42)
        first = fixtures.Call(f"agk:c:{token}:{fixtures.PLAN}", source)
        first.id = "first"
        delayed = fixtures.Call(first.data, source)
        delayed.id = "delayed"
        snapshot_taken = Event()
        release_snapshot = Event()
        load = fixture.store.load
        successful_requests = []

        async def load_with_interleaving(**kwargs):
            state = await load(**kwargs)
            if current_thread().name.startswith("late-confirm") and not snapshot_taken.is_set():
                snapshot_taken.set()
                if not release_snapshot.wait(timeout=5):
                    raise AssertionError("未放行迟到的计划快照")
            return state

        async def confirm(envelope, **_kwargs):
            state = await load(owner=fixtures.OWNER, session_id=fixture.session_id)
            if state.pending_effect_plan_id != fixtures.PLAN:
                return TurnView(fixture.session_id, "rejected", envelope.request_id, "failed",
                                error_code="confirmation_invalid", error_message="确认已处理")
            lease, _ = await fixture.store.begin_turn(
                owner=fixtures.OWNER, session_id=fixture.session_id, request_id=envelope.request_id,
            )
            await fixture.store.commit(lease, updates=(StateUpdate("pending_effect_plan_id", None),))
            fixture.current = None
            successful_requests.append(envelope.request_id)
            return TurnView(
                fixture.session_id, "confirmed", envelope.request_id, "effect_completed",
                effect_result={"ok": True, "status": "success", "summary": "写入成功回执"},
                lifecycle_id=fixture.lifecycle_id,
            )

        fixture.runtime.telegram.confirm = AsyncMock(side_effect=confirm)
        with patch.object(fixture.store, "load", side_effect=load_with_interleaving):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="late-confirm") as executor:
                pending = executor.submit(adapter.handle_agent_callback, fixture.bot, delayed, telebot)
                try:
                    self.assertTrue(snapshot_taken.wait(timeout=5), "迟到回调未取得计划快照")
                    adapter.handle_agent_callback(fixture.bot, first, telebot)
                finally:
                    release_snapshot.set()
                pending.result(timeout=5)
        center.drain_telegram_notifications()

        self.assertEqual(len(successful_requests), 1)
        original_card_edits = [text for text, _chat_id, message_id, _kwargs in fixture.bot.edits
                               if message_id == source.message_id]
        self.assertEqual(len(original_card_edits), 2)
        self.assertIn("写入成功回执", original_card_edits[-1])

    def test_reset_between_turn_and_publish_rejects_the_old_result(self) -> None:
        fixture = self.fixture
        source = fixtures.Message("检查队列", message_id=305)
        source.message_thread_id = 42
        session = SimpleNamespace(
            _start_lock=asyncio.Lock(),
            coordinator=SimpleNamespace(has_protected_turn=AsyncMock(return_value=False)),
            cancel=AsyncMock(),
        )
        lifecycle = AgentSessionLifecycle(
            session=cast(AgentSession, session), store=fixture.store,
            effect_store=cast(ConfirmationEffectPlanStore, SimpleNamespace(revoke_session=Mock())),
            clear_legacy_plans=Mock(),
        )
        fixture.runtime.telegram.query.return_value = TurnView(
            fixture.session_id, "before-reset", "old-request", "success",
            answer="重置前的旧运行结果", lifecycle_id=fixture.lifecycle_id,
        )
        publish = delivery.publish_foreground_turn
        reset_lifecycles = []

        def reset_before_publish(*args, **kwargs):
            reset = asyncio.run(lifecycle.reset(owner=fixtures.OWNER, session_id=fixture.session_id))
            reset_lifecycles.append(reset.lifecycle_id)
            return publish(*args, **kwargs)

        with patch("app.agent.kernel.lifecycle.clear_workspace", return_value=None):
            with patch.object(delivery, "publish_foreground_turn", side_effect=reset_before_publish):
                adapter._execute_query(
                    fixture.bot, telebot, source, chat_id="-100", user_id="7", text=source.text,
                )
        center.drain_telegram_notifications()

        self.assertEqual(len(reset_lifecycles), 1)
        self.assertNotEqual(reset_lifecycles[0], fixture.lifecycle_id)
        outgoing = [text for text, *_ in fixture.bot.edits]
        outgoing.extend(text for _, text, _ in fixture.bot.sent)
        outgoing.extend(text for text, _ in fixture.bot.replies)
        self.assertFalse(any("重置前的旧运行结果" in text for text in outgoing), outgoing)

    def test_rate_limited_old_page_cannot_replace_the_newly_displayed_page(self) -> None:
        fixture = self.fixture

        def publish(page: int):
            return delivery.publish_current_plan(
                fixture.runtime, owner=fixtures.OWNER, session_id=fixture.session_id,
                delivery_route=fixtures.ROUTE, request_id=f"page-{page}", page=page, edit_message_id=303,
            )

        fixture.bot.edit_error = fixtures.TelegramAPIErrorFixture(429)
        first = publish(0)
        assert first is not None
        self.assertEqual(first.status, "retry_wait")
        fixture.bot.edit_error = None
        second = publish(1)
        assert second is not None
        self.assertTrue(second.delivered)

        fixture.ready()
        center.drain_telegram_notifications()

        self.assertEqual(len(fixture.bot.edits), 1)
        self.assertIn("第 2/", fixture.bot.edits[0][0])
        self.assertEqual([row["status"] for row in fixture.rows()], ["suppressed", "sent"])

    def test_new_receipt_fallback_send_keeps_older_receipt_from_reappearing(self) -> None:
        fixture = self.fixture

        def publish(delivery_id: str, text: str):
            return delivery.publish_payload({
                "version": 1, "owner": fixtures.OWNER, "session_id": fixture.session_id,
                "lifecycle_id": fixture.lifecycle_id, "delivery_id": delivery_id,
                "delivery_route": fixtures.ROUTE, "parts": [{"html": text, "edit_message_id": 310}],
            })

        fixture.bot.edit_error = fixtures.TelegramAPIErrorFixture(429)
        self.assertEqual(publish("original-receipt", "旧回执").status, "retry_wait")
        rejected = fixtures.TelegramAPIErrorFixture(400)
        rejected.result_json["description"] = "Bad Request: message to edit not found"
        fixture.bot.edit_error = rejected
        self.assertTrue(publish("replacement-receipt", "新回执").delivered)
        self.assertNotEqual(fixture.rows()[-1]["message_id"], 310, "新回执须真实降级为另一条消息")

        fixture.ready()
        center.drain_telegram_notifications()

        self.assertEqual([text for _, text, _ in fixture.bot.sent], ["新回执"])
        self.assertEqual([row["status"] for row in fixture.rows()], ["suppressed", "sent"])
