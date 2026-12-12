"""前台真实 SQLite outbox/当前冻结计划/恢复控制集成；所有 Bot/模型均离线。"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import types
import unittest
from copy import deepcopy
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import requests
import telebot

from app import database as db
from app.agent.kernel.adapters import TurnView
from app.agent.kernel.capabilities import ToolEffect
from app.agent.kernel.events import AgentEventType, EventFactory
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.session_guard import session_scope_guard
from app.agent.kernel.state_types import StateUpdate
from app.agent.kernel.tool_calls import EffectPlan
from app.agent.transports import TransportInputError
from app.bot import agent_adapter as adapter
from app.bot import agent_delivery as delivery
from app.bot import agent_recovery as recovery
from app.bot import progress as progress_module
from app.modules import telegram_notification_center as center
from app.modules.telegram_topic_routing import resolve_session_callback_route
from app.notifier import NotificationEvent
from app.repositories.telegram_notifications import (
    claim_due_notifications,
    purge_notifications,
    recover_notifications,
    upsert_notification,
)
from tests.support import isolated_test_database
from tests.test_agent_continuation_telegram import TelegramAPIErrorFixture
from tests.test_agent_kernel_telegram_adapter import Call, FakeBot, Message

OWNER = "tg:v1:-100\x1f7"
PLAN = "plan_1234567890abcdef"
ROUTE: dict[str, Any] = {"chat_id": "-100", "message_thread_id": 42}


class DeliveryBot(FakeBot):
    def __init__(self):
        super().__init__()
        self.send_error = None
        self.edit_error = None
        self.send_attempts = []
        self.edit_attempts = []

    def send_message(self, chat_id, text, **kwargs):
        self.send_attempts.append((chat_id, text, kwargs))
        if self.send_error:
            raise self.send_error
        return super().send_message(chat_id, text, **kwargs)

    def edit_message_text(self, text, chat_id, message_id, **kwargs):
        self.edit_attempts.append((text, chat_id, message_id, kwargs))
        if self.edit_error:
            raise self.edit_error
        return super().edit_message_text(text, chat_id, message_id, **kwargs)


class ForegroundDeliveryTests(unittest.TestCase):
    current: EffectPlan | None

    def setUp(self):
        self.enterContext(isolated_test_database("foreground-delivery.db"))
        self.bot = DeliveryBot()
        self.values = {"TG_CHAT_ID": "-100", "TG_AGENT_ALLOWED_USER_IDS": "7", "AGENT_LLM_ENABLED": "1", "TG_AGENT_ENABLED": "1"}
        self.enterContext(patch.object(adapter.config, "get", side_effect=lambda key, default="": self.values.get(key, default)))
        self.enterContext(patch.object(adapter.agent_rate_limiter, "allow", return_value=True))
        self.enterContext(patch.object(center, "wake_telegram_notification_dispatcher", return_value=False))
        self.enterContext(patch("app.notifier.get_bot", return_value=self.bot))
        self.enterContext(patch("app.modules.telegram_model_preferences.get_telegram_model_preference", return_value=""))
        stopped = center._dispatch_stop.is_set()
        center._dispatch_stop.clear()
        self.addCleanup(center._dispatch_stop.set if stopped else center._dispatch_stop.clear)
        self.store = SQLiteKernelStore()
        self.session_id = adapter.telegram_agent_session_id(-100, 7)
        lease, state = asyncio.run(self.store.begin_turn(owner=OWNER, session_id=self.session_id, request_id="fixture"))
        asyncio.run(self.store.commit(lease, updates=(StateUpdate("pending_effect_plan_id", PLAN),)))
        self.lifecycle_id = state.lifecycle_id
        operations = [{"op": "relocate", "source_path": "/动漫/" + "原始长目录" * 55 + f"/BOX 01/{n:02}.mkv",
                       "target_path": "/动漫/假面骑士Kiva/Season 01", "new_name": f"假面骑士Kiva - S01E{n:02}.mkv"}
                      for n in range(1, 50)]
        self.plan = EffectPlan(PLAN, OWNER, self.session_id, state.generation, "cloud.change", ToolEffect.WRITE,
                               {"operations": operations}, "frozen-snapshot",
                               {"summary": "整理 49 项", "data": {"operations": operations, "count": 49}}, time.time() + 600)
        self.current = self.plan

        async def pending(**_kwargs):
            return self.current if self.current and self.current.expires_at > time.time() else None

        self.pipeline = types.SimpleNamespace(get_pending_plan=AsyncMock(side_effect=pending))
        self.runtime = types.SimpleNamespace(store=self.store, session=types.SimpleNamespace(pipeline=self.pipeline),
                                             telegram=types.SimpleNamespace(query=AsyncMock()))
        self.enterContext(patch.object(adapter, "get_agent_kernel_runtime", return_value=self.runtime))

    def approval(self):
        return adapter._approval_from_delivery(self.plan.public_approval_dict())

    def view(self):
        return TurnView(self.session_id, "turn-foreground", "request-foreground", "approval_required",
                        approval=self.approval(), lifecycle_id=self.lifecycle_id)

    def rows(self):
        with db.get_conn() as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM telegram_notification_outbox ORDER BY id")]

    def ready(self):
        with db.get_conn() as conn:
            conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at='2000-01-01 00:00:00' WHERE status='retry_wait'")

    def payload(self):
        return adapter.prepare_agent_continuation_delivery(self.view().to_dict(), owner=OWNER, session_id=self.session_id,
            delivery_route=ROUTE, delivery_id="frozen-delivery", lifecycle_id=self.lifecycle_id)

    def test_foreground_429_recovers_original_card_with_buttons_after_restart_without_model(self):
        self.runtime.telegram.query.return_value = self.view()
        source = Message("按目录整理", message_id=301)
        source.message_thread_id = 42
        self.bot.edit_error = TelegramAPIErrorFixture(429)
        adapter._execute_query(self.bot, telebot, source, chat_id="-100", user_id="7", text=source.text)
        self.assertEqual(self.rows()[0]["status"], "retry_wait")
        self.assertEqual(progress_module._load_pending(), [])
        self.bot.edit_error = None
        recover_notifications()
        self.ready()
        center.drain_telegram_notifications(limit=100)
        self.assertTrue(all(row["status"] == "sent" for row in self.rows()))
        markup = self.bot.edits[-1][3]["reply_markup"]
        self.assertIn("确认执行", [button.text for row in markup.keyboard for button in row])
        self.assertIn("有效期至", self.bot.edits[-1][0])
        self.runtime.telegram.query.assert_awaited_once()

    def test_all_remaining_parts_and_approval_survive_second_part_429(self):
        payload = self.payload()
        payload["parts"].insert(0, {"html": "完整前段事实"})
        payload["parts"].insert(1, {"html": "必须送达的中段"})
        payload["parts"][0]["edit_message_id"] = 300
        self.bot.send_error = TelegramAPIErrorFixture(429)
        result = delivery.publish_payload(payload)
        self.assertTrue(result.accepted)
        self.assertEqual([row["status"] for row in self.rows()], ["sent", "retry_wait", "pending"])
        self.assertEqual(len(self.bot.edits), 1)
        self.bot.send_error = None
        self.ready()
        recover_notifications()
        center.drain_telegram_notifications(limit=100)
        self.assertEqual([text for _, text, _ in self.bot.sent][0], "必须送达的中段")
        self.assertIsNotNone(self.bot.sent[-1][2]["reply_markup"])
        self.assertEqual(len(self.bot.edits), 1, "已经送达的前段不重放")

    def test_unknown_new_send_is_not_retried_but_explicit_republish_keeps_plan_and_ttl(self):
        self.bot.send_error = requests.ReadTimeout("fixture result unknown")
        delivery.publish_payload(self.payload())
        self.assertEqual(self.rows()[0]["status"], "outcome_unknown")
        self.assertEqual(delivery.interaction_status(owner=OWNER, session_id=self.session_id, channel="telegram",
                         delivery_route=ROUTE, plan_id=PLAN)["delivery"]["state"], "outcome_unknown")
        self.bot.send_error = None
        recover_notifications()
        center.drain_telegram_notifications(limit=100)
        self.assertEqual(len(self.bot.send_attempts), 1)
        before = deepcopy(self.plan.public_approval_dict()), deepcopy(self.plan.arguments), self.plan.expires_at
        result = delivery.publish_current_plan(self.runtime, owner=OWNER, session_id=self.session_id,
                    delivery_route=ROUTE, request_id="explicit-republish", expected_plan_id=PLAN)
        assert result is not None
        self.assertTrue(result.delivered)
        self.assertEqual(before, (self.plan.public_approval_dict(), self.plan.arguments, self.plan.expires_at))
        self.runtime.telegram.query.assert_not_called()

    def test_delivery_id_cannot_replace_frozen_content_or_append_a_new_tail(self):
        payload = self.payload()
        self.assertTrue(center.publish_agent_continuation_parts(payload).accepted)
        original = self.rows()
        for change in ("content", "tail"):
            altered = deepcopy(payload)
            if change == "content":
                altered["parts"][-1]["approval"]["preview"]["summary"] = "不同的操作范围"
            else:
                altered["parts"].append({"html": "不能附加的操作"})
            self.assertFalse(center.publish_agent_continuation_parts(altered).accepted)
            self.assertEqual(self.rows(), original)

    def legacy_prefix(self, *, trusted_seed: bool):
        view = TurnView(self.session_id, "legacy-continuation", "legacy-request", "success", answer="已核实的原始事实。" * 900)
        payload = adapter.prepare_agent_continuation_delivery(view.to_dict(), owner=OWNER, session_id=self.session_id,
            delivery_route=ROUTE, delivery_id="legacy-continuation", lifecycle_id=self.lifecycle_id)
        digest = center._continuation_digest(OWNER, self.session_id, payload["delivery_id"])
        first_part = {**payload["parts"][0], **{key: payload[key] for key in
                      ("version", "owner", "session_id", "delivery_id", "lifecycle_id", "delivery_route")}}
        event_key = center._event_key("event", "agent", f"agent-continuation:{digest}:0", ROUTE["chat_id"])
        stored = json.loads(center.serialize_notification_event(NotificationEvent("Media Agent", state="agent_continuation_reply")))
        stored.update(_delivery_route=ROUTE, _agent_continuation_delivery=first_part)
        self.assertIsNotNone(upsert_notification(event_key, topic="agent", importance="result",
                                 chat_id=ROUTE["chat_id"], event_json=json.dumps(stored)))
        if trusted_seed:
            from tests.test_agent_continuation_delivery_identity import _signed_payload

            state = asyncio.run(self.store.load(owner=OWNER, session_id=self.session_id))
            saved = state.to_payload()
            saved["metadata"]["continuation_deliveries"] = {payload["delivery_id"]: {
                "kind": "delivery", "owner": OWNER, "session_id": self.session_id,
                "delivery_id": payload["delivery_id"], "delivery_view": view.to_dict(), "delivery_route": ROUTE,
                "due_at": time.time(), "expires_at": time.time() + 600,
            }}
            _signed_payload(self.store, state, saved)
        return payload

    def test_upgrade_fills_only_the_original_signed_continuation_seed_tail_atomically(self):
        payload = self.legacy_prefix(trusted_seed=True)
        self.assertGreater(len(payload["parts"]), 1)
        center.drain_telegram_notifications()
        first_receipt = self.rows()[0]["message_id"]
        self.assertEqual(len(self.bot.sent), 1)
        original = self.rows()
        with db.get_conn() as conn:
            conn.execute("CREATE TRIGGER fixture_upgrade_failure BEFORE INSERT ON telegram_notification_outbox "
                         "WHEN NEW.event_key LIKE '%:1:%' BEGIN SELECT RAISE(ABORT,'fixture upgrade interruption'); END")
        self.assertFalse(asyncio.run(adapter.publish_agent_continuation_delivery(payload)).accepted)
        self.assertEqual(self.rows(), original, "补尾段与冻结原前缀 manifest 必须一起回滚")
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER fixture_upgrade_failure")
        result = asyncio.run(adapter.publish_agent_continuation_delivery(payload))
        self.assertTrue(result.accepted)
        rows = self.rows()
        self.assertEqual(len(rows), len(payload["parts"]))
        self.assertEqual((rows[0]["message_id"], rows[0]["status"]), (first_receipt, "sent"))
        manifests = [json.loads(row["event_json"])["_agent_continuation_delivery"] for row in rows]
        self.assertEqual({part["reply_parts_total"] for part in manifests}, {len(payload["parts"])})
        self.assertEqual(len({part["reply_digest"] for part in manifests}), 1)
        center.drain_telegram_notifications(limit=100)
        self.assertEqual(len(self.bot.sent), len(payload["parts"]))
        self.runtime.telegram.query.assert_not_called()
        extended = deepcopy(payload)
        extended["parts"].append({"html": "不可扩增"})
        self.assertFalse(asyncio.run(adapter.publish_agent_continuation_delivery(extended)).accepted)

    def test_upgrade_without_seed_or_with_changed_prefix_cannot_expand_existing_group(self):
        payload = self.legacy_prefix(trusted_seed=False)
        original = self.rows()
        self.assertFalse(asyncio.run(adapter.publish_agent_continuation_delivery(payload)).accepted)
        self.assertEqual(self.rows(), original)
        # 即使有可信原 seed，已持久前缀与它不一致也必须保留原组而非覆盖。
        with db.get_conn() as conn:
            conn.execute("DELETE FROM telegram_notification_outbox")
        payload = self.legacy_prefix(trusted_seed=True)
        with db.get_conn() as conn:
            row = self.rows()[0]
            stored = json.loads(row["event_json"])
            stored["_agent_continuation_delivery"]["html"] += "改动了原前缀"
            conn.execute("UPDATE telegram_notification_outbox SET event_json=? WHERE id=?", (json.dumps(stored), row["id"]))
        original = self.rows()
        self.assertFalse(asyncio.run(adapter.publish_agent_continuation_delivery(payload)).accepted)
        self.assertEqual(self.rows(), original)

    def test_missing_edit_target_then_unknown_new_send_never_reuses_the_old_message_id(self):
        payload = self.payload()
        payload["parts"][0]["edit_message_id"] = 300
        rejected = TelegramAPIErrorFixture(400)
        rejected.result_json["description"] = "Bad Request: message to edit not found"
        self.bot.edit_error = rejected
        self.bot.send_error = requests.ReadTimeout("fixture fallback outcome unknown")
        result = delivery.publish_payload(payload)
        self.assertEqual(result.status, "outcome_unknown")
        self.assertLessEqual(self.rows()[0]["message_id"], 0)
        self.assertEqual(len(self.bot.edit_attempts), 1)
        self.assertEqual(len(self.bot.send_attempts), 1)
        self.bot.edit_error = self.bot.send_error = None
        recover_notifications()
        self.ready()
        center.drain_telegram_notifications()
        self.assertEqual(len(self.bot.edit_attempts), 1)
        self.assertEqual(len(self.bot.send_attempts), 1)

    def test_stale_card_recovery_drops_buttons_for_expiry_and_replacement(self):
        for current in (replace(self.plan, expires_at=time.time() - 1), replace(self.plan, plan_id="new_plan_1234567890"), None):
            with self.subTest(current=current.plan_id if current else None):
                payload = self.payload()
                payload["delivery_id"] += str(len(self.rows()))
                center.publish_agent_continuation_parts(payload)
                self.current = current
                center.drain_telegram_notifications(limit=100)
                self.assertIsNone(self.bot.sent[-1][2]["reply_markup"])
                self.assertIn("不代表执行结果", self.bot.sent[-1][1])

    def test_whitelist_revocation_blocks_recovery_before_any_bot_io(self):
        center.publish_agent_continuation_parts(self.payload())
        self.values["TG_AGENT_ALLOWED_USER_IDS"] = "8"
        center.drain_telegram_notifications()
        self.assertEqual(self.bot.send_attempts, [])
        self.assertEqual(self.rows()[0]["status"], "failed")
        self.assertEqual(self.rows()[0]["last_error"], "AgentDeliveryUnauthorized")

    def test_plan_cannot_be_republished_in_another_topic_even_with_shared_session(self):
        center.publish_agent_continuation_parts(self.payload())
        with self.assertRaises(TransportInputError):
            delivery.publish_current_plan(self.runtime, owner=OWNER, session_id=self.session_id,
                delivery_route={"chat_id": "-100", "message_thread_id": 43}, request_id="wrong-topic")
        self.assertEqual(len(self.rows()), 1)

    def test_all_49_long_path_targets_are_visible_and_detail_controls_bind_owner_thread(self):
        pages = delivery.plan_detail_pages(self.approval())
        text = "\n".join(pages)
        self.assertGreater(len(pages), 1)
        for index in range(1, 50):
            self.assertIn(f"假面骑士Kiva - S01E{index:02}.mkv", text)
            self.assertIn(self.plan.arguments["operations"][index - 1]["source_path"], text)
        summary = "\n".join(adapter._preview_lines(self.approval()))
        self.assertIn("假面骑士Kiva - S01E01.mkv", summary)
        self.assertIn("49 项", summary)
        self.assertIn("UTC", summary)
        result = delivery.publish_current_plan(self.runtime, owner=OWNER, session_id=self.session_id,
            delivery_route=ROUTE, request_id="page-one", page=0, edit_message_id=300)
        assert result is not None
        self.assertTrue(result.delivered)
        buttons = [button for row in self.bot.edits[-1][3]["reply_markup"].keyboard for button in row]
        next_page = next(button for button in buttons if button.text == "下一页")
        match = adapter._CALLBACK_RE.fullmatch(next_page.callback_data)
        assert match is not None
        self.assertEqual(resolve_session_callback_route(OWNER, match["route"], 42), self.session_id)
        self.assertEqual(resolve_session_callback_route(OWNER, match["route"], 43), "")
        self.assertLessEqual(len(next_page.callback_data.encode()), 64)

    def test_progress_restart_cannot_overwrite_a_persisted_handoff(self):
        source = Message(message_id=302)
        source.message_thread_id = 42
        progress = progress_module.TelegramProgress(self.bot, telebot, "-100", "Media Agent", source_message=source,
                                                    prefer_persistent_message=True).begin("旧进度")
        with patch.object(progress, "handoff", side_effect=SystemExit("crash before progress cleanup")):
            with self.assertRaises(SystemExit):
                delivery.publish_payload(self.payload(), progress=progress)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(progress_module.recover_stale_operations(self.bot, telebot), 1)
        self.assertEqual(self.bot.edits, [], "通用进度恢复不能覆写已移交 outbox 的卡片")
        progress.handoff()
        center.drain_telegram_notifications()
        self.assertIsNotNone(self.bot.edits[-1][3]["reply_markup"])

    def test_final_delivery_hands_off_progress_before_dispatch_and_enqueues_once(self):
        source = Message(message_id=302)
        source.message_thread_id = 42
        progress = progress_module.TelegramProgress(self.bot, telebot, "-100", "Media Agent", source_message=source,
                                                    prefer_persistent_message=True).begin("旧进度")

        drain = center.drain_telegram_notifications

        def wake():
            self.assertFalse(progress.update("迟到的进度"))
            return drain(limit=1)

        # The foreground sender cannot acquire the lock, so the accepted reply must wake dispatch.
        with patch.object(center, "enqueue_agent_delivery_parts", wraps=center.enqueue_agent_delivery_parts) as enqueue:
            with patch.object(center, "drain_telegram_notifications", return_value=False):
                with patch.object(center, "wake_telegram_notification_dispatcher", side_effect=wake) as dispatcher:
                    published = delivery.publish_payload(self.payload(), progress=progress)
                self.assertTrue(published.accepted)
                dispatcher.assert_called_once()
            enqueue.assert_called_once()
        self.assertEqual(self.rows()[0]["status"], "sent")
        self.assertIsNotNone(self.bot.edits[-1][3]["reply_markup"])

    def test_session_can_advance_while_delivery_is_in_telegram_transport(self):
        original_edit = self.bot.edit_message_text
        next_id = "plan_abcdef1234567890"
        generations = []

        def edit(*args, **kwargs):
            if not generations:
                with session_scope_guard(OWNER, self.session_id):
                    pass  # 普通会话事务可在出站期间取得原锁。
                lease, state = asyncio.run(self.store.begin_turn(
                    owner=OWNER, session_id=self.session_id, request_id="new-plan",
                ))
                asyncio.run(self.store.commit(lease, updates=(StateUpdate("pending_effect_plan_id", next_id),)))
                generations.append(state.generation)
                self.current = replace(self.plan, plan_id=next_id)
                newer = adapter._approval_from_delivery(self.current.public_approval_dict())
                view = TurnView(self.session_id, "next-plan", "new-plan", "approval_required",
                                approval=newer, lifecycle_id=state.lifecycle_id)
                source = Message(message_id=300)
                source.message_thread_id = 42
                result = delivery.publish_foreground_turn(
                    self.runtime, view, owner=OWNER, session_id=self.session_id, delivery_route=ROUTE,
                    progress=adapter._ExistingMessageProgress(self.bot, source),
                )
                self.assertTrue(result.accepted and result.queued)
            return original_edit(*args, **kwargs)

        with patch.object(self.bot, "edit_message_text", side_effect=edit):
            published = delivery.publish_current_plan(self.runtime, owner=OWNER, session_id=self.session_id,
                delivery_route=ROUTE, request_id="independent-session", page=0, edit_message_id=300)
            self.assertTrue(center.drain_telegram_notifications(limit=1))
        self.assertTrue(published and published.delivered)
        callbacks = [button.callback_data for row in self.bot.edits[-1][3]["reply_markup"].inline_keyboard for button in row]
        self.assertTrue(any(code.endswith(next_id) and code.startswith("agk:c:") for code in callbacks))
        self.assertFalse(any(PLAN in code for code in callbacks))

    def test_reset_after_session_read_still_invalidates_frozen_delivery_identity(self):
        prepare = adapter.prepare_agent_continuation_delivery
        new_lifecycles = []

        def reset_before_enqueue(*args, **kwargs):
            reset = asyncio.run(self.store.reset_session(owner=OWNER, session_id=self.session_id))
            new_lifecycles.append(reset.lifecycle_id)
            return prepare(*args, **kwargs)

        with patch.object(adapter, "prepare_agent_continuation_delivery", side_effect=reset_before_enqueue):
            published = delivery.publish_foreground_turn(
                self.runtime, self.view(), owner=OWNER, session_id=self.session_id,
                delivery_route=ROUTE, progress=None,
            )
        self.assertNotEqual(new_lifecycles, [self.lifecycle_id])
        (row,) = self.rows()
        self.assertEqual(json.loads(row["event_json"])["_agent_continuation_delivery"]["lifecycle_id"], self.lifecycle_id)
        self.assertEqual(published.status, "suppressed")
        self.assertEqual(self.bot.sent + self.bot.edits + self.bot.replies, [])

    def test_rate_limited_plan_page_never_overwrites_confirmation_receipt(self):
        source = Message(user_id=0, message_id=303)
        source.message_thread_id = 42
        self.bot.edit_error = TelegramAPIErrorFixture(429)
        result = delivery.publish_current_plan(self.runtime, owner=OWNER, session_id=self.session_id,
            delivery_route=ROUTE, request_id="delayed-page", page=0, edit_message_id=source.message_id)
        self.assertEqual(result.status if result else None, "retry_wait")
        self.bot.edit_error = None
        self.current = None
        progress = adapter._ExistingMessageProgress(self.bot, source)
        view = TurnView(self.session_id, "executed", "confirm", "success", answer="写入已完成",
                        lifecycle_id=self.lifecycle_id)
        receipt = delivery.publish_foreground_turn(self.runtime, view, owner=OWNER, session_id=self.session_id,
                                                  delivery_route=ROUTE, progress=progress)
        self.assertTrue(receipt.delivered)
        last_edit = self.bot.edits[-1]
        self.ready()
        center.drain_telegram_notifications()
        self.assertEqual(self.bot.edits[-1], last_edit)
        self.assertIn("写入已完成", last_edit[0])
        self.assertEqual([row["status"] for row in self.rows()], ["suppressed", "sent"])

    def test_late_retry_of_previous_receipt_cannot_edit_newer_receipt(self):
        # Telegram 虽已展示卡片，客户端仍可能在收到 HTTP 响应前超时。
        self.bot.edit_error = requests.Timeout()
        old = {**self.payload(), "parts": [{"html": "上一条回执", "edit_message_id": 310}]}
        self.assertEqual(delivery.publish_payload(old).status, "retry_wait")
        self.bot.edit_error = None
        new = {**self.payload(), "delivery_id": "next-receipt",
               "parts": [{"html": "最新回执", "edit_message_id": 310}]}
        self.assertTrue(delivery.publish_payload(new).delivered)
        self.ready()
        self.assertFalse(center.drain_telegram_notifications())
        self.assertEqual([attempt[0] for attempt in self.bot.edit_attempts], ["上一条回执", "最新回执"])
        self.assertEqual(self.rows()[0]["last_error"], "AgentContinuationMessageSuperseded")

    def test_expired_queued_page_already_has_an_edit_target_but_does_not_edit(self):
        self.bot.edit_error = TelegramAPIErrorFixture(429)
        delivery.publish_current_plan(self.runtime, owner=OWNER, session_id=self.session_id,
            delivery_route=ROUTE, request_id="page-before-expiry", page=0, edit_message_id=301)
        self.bot.edit_error = None
        self.current = None
        self.ready()
        self.assertFalse(center.drain_telegram_notifications())
        self.assertEqual(len(self.bot.edit_attempts), 1)
        self.assertEqual(self.rows()[0]["last_error"], "AgentPlanPageObsolete")

    def test_terminal_prefix_closes_unsendable_parts_and_allows_retention_cleanup(self):
        for terminal in ("rejected", "send_unknown", "restart", "lease_expired", "historical_failed"):
            with self.subTest(terminal=terminal):
                payload = {**self.payload(), "delivery_id": terminal, "parts": [{"html": "one"}, {"html": "two"}]}
                center.publish_agent_continuation_parts(payload)
                first, tail = self.rows()
                if terminal in {"rejected", "send_unknown"}:
                    self.bot.send_error = (TelegramAPIErrorFixture(403) if terminal == "rejected" else requests.Timeout())
                    center.drain_telegram_notifications(limit=1)
                    self.bot.send_error = None
                else:
                    claim_due_notifications(limit=1, event_key=first["event_key"])
                    if terminal == "lease_expired":
                        with db.get_conn() as conn:
                            conn.execute("UPDATE telegram_notification_outbox SET updated_at='2000-01-01 00:00:00' WHERE id=?", (first["id"],))
                        self.assertEqual(claim_due_notifications(limit=1, event_key=tail["event_key"]), [])
                    else:
                        if terminal == "historical_failed":
                            with db.get_conn() as conn:
                                conn.execute("UPDATE telegram_notification_outbox SET status='failed' WHERE id=?", (first["id"],))
                        recover_notifications()
                expected = "failed" if terminal in {"rejected", "historical_failed"} else "outcome_unknown"
                self.assertEqual([row["status"] for row in self.rows()], [expected, "suppressed"])
                self.assertEqual(claim_due_notifications(limit=1, event_key=tail["event_key"]), [])
                with db.get_conn() as conn:
                    conn.execute("UPDATE telegram_notification_outbox SET updated_at='2000-01-01 00:00:00'")
                self.assertEqual(purge_notifications(), 2)

    def test_expired_detail_callback_does_not_plan_again_or_extend_ttl(self):
        markup = adapter._approval_markup(telebot, self.approval(), owner=OWNER, session_id=self.session_id,
                                          message_thread_id=42, bind_session=True)
        detail = next(button for row in markup.keyboard for button in row if button.text == "查看完整计划")
        self.current = replace(self.plan, expires_at=time.time() - 1)
        source = Message(user_id=0, message_id=303)
        source.message_thread_id = 42
        adapter.handle_agent_callback(self.bot, Call(detail.callback_data, source), telebot)
        self.runtime.telegram.query.assert_not_called()
        self.assertEqual(self.rows(), [])
        self.assertIn("原计划已过期", self.bot.sent[-1][1])

    def task_view(self) -> dict[str, Any]:
        return {"task_id": "task-fixture", "epoch": 1, "revision": 2, "status": "partial", "can_resume": False,
                "budget_exhausted": True, "reason": "budget_exhausted", "goal_verified": False,
                "verification_scope": "scoped_contracts", "task": {"root_goal": "继续整理已核实文件"},
                "budget": {"used": {"model": 12, "tool": 30}, "limit": {"model": 12, "tool": 30}},
                "grant": {"available": True, "remaining_grants": 2, "increment": {"model": 12, "tool": 30}}}

    def test_exhausted_task_offers_explicit_grant_even_when_plain_resume_is_false(self):
        task = self.task_view()
        markup = asyncio.run(recovery.task_markup(self.runtime, telebot, owner=OWNER,
                              session_id=self.session_id, route=ROUTE, task=task))
        assert markup is not None
        self.assertEqual(markup.keyboard[0][0].text, "追加一轮预算并继续")
        text = recovery.task_text(task)
        self.assertIn("模型轮次：12/12", text)
        self.assertIn("工具调用 30", text)
        self.assertIn("剩余可追加次数：2", text)
        unavailable = deepcopy(task)
        unavailable["grant"]["available"] = False
        self.assertIsNone(asyncio.run(recovery.task_markup(self.runtime, telebot, owner=OWNER,
                          session_id=self.session_id, route=ROUTE, task=unavailable)))
        unavailable["grant"]["blocked_reason"] = "configured_limit_below_spent"
        self.assertIn("本次未消耗追加次数", recovery.task_text(unavailable))

    def test_task_callback_rejects_other_thread_and_tampered_grant_before_resume(self):
        task = self.task_view()
        markup = asyncio.run(recovery.task_markup(self.runtime, telebot, owner=OWNER,
                              session_id=self.session_id, route=ROUTE, task=task))
        assert markup is not None
        button = markup.keyboard[0][0]
        self.runtime.session.resume_task = AsyncMock()
        source = Message(user_id=0, message_id=310)
        source.message_thread_id = 43
        adapter.handle_agent_callback(self.bot, Call(button.callback_data, source), telebot)
        self.runtime.session.resume_task.assert_not_called()
        self.assertIn("不属于当前话题", self.bot.answers[-1][1])
        source.message_thread_id = 42
        adapter.handle_agent_callback(self.bot, Call(button.callback_data[:-1] + "r", source), telebot)
        self.runtime.session.resume_task.assert_not_called()
        self.assertIn("恢复按钮已过期", self.bot.answers[-1][1])

    def test_task_read_only_command_does_not_grant_or_call_model(self):
        self.runtime.session.task_recovery = AsyncMock(return_value=self.task_view())
        self.runtime.session.resume_task = AsyncMock()
        source = Message("/agent_task", message_id=311)
        source.message_thread_id = 42
        recovery.handle_agent_task(self.bot, source, telebot)
        self.runtime.session.task_recovery.assert_awaited_once_with(owner=OWNER, session_id=self.session_id)
        self.runtime.session.resume_task.assert_not_called()
        self.runtime.telegram.query.assert_not_called()
        self.assertIsNotNone(self.bot.sent[-1][2]["reply_markup"])

    def test_delayed_task_receipt_never_offers_a_grant_for_a_different_task_or_checkpoint(self):
        original = self.task_view()
        view = TurnView(self.session_id, "old-task-turn", "old-task-request", "partial", answer="原任务的检查结果", task=original)
        payload = adapter.prepare_agent_continuation_delivery(view.to_dict(), owner=OWNER, session_id=self.session_id,
            delivery_route=ROUTE, delivery_id="old-task-delivery", lifecycle_id=self.lifecycle_id)
        center.publish_agent_continuation_parts(payload)
        current = {**original, "revision": 3}
        self.runtime.session.task_recovery = AsyncMock(return_value=current)
        center.drain_telegram_notifications()
        self.assertIsNone(self.bot.sent[-1][2]["reply_markup"])
        self.assertIn("这份旧回执不提供续行授权", self.bot.sent[-1][1])

    def test_explicit_task_grant_callback_passes_exact_snapshot_and_receipt_uses_outbox(self):
        task = self.task_view()
        markup = asyncio.run(recovery.task_markup(self.runtime, telebot, owner=OWNER,
                              session_id=self.session_id, route=ROUTE, task=task))
        assert markup is not None
        calls = []

        async def resume(**kwargs):
            calls.append(kwargs)
            factory = EventFactory(session_id=kwargs["session_id"], turn_id="task-resumed", request_id=kwargs["request_id"],
                                   lifecycle_id=self.lifecycle_id)
            yield factory.create(AgentEventType.TURN_STARTED)
            yield factory.create(AgentEventType.TURN_COMPLETED, status="success", answer="已沿用检查点处理。")

        self.runtime.session.resume_task = resume
        source = Message(user_id=0, message_id=312)
        source.message_thread_id = 42
        adapter.handle_agent_callback(self.bot, Call(markup.keyboard[0][0].callback_data, source), telebot)
        call, = calls
        self.assertTrue(call.pop("request_id"))
        self.assertEqual(call, {"owner": OWNER, "session_id": self.session_id, "task_id": task["task_id"],
            "epoch": 1, "revision": 2, "grant": True, "channel": "telegram", "delivery_route": ROUTE})
        self.assertIn("已沿用检查点处理", self.bot.edits[-1][0])
        self.assertNotEqual(self.bot.edits[-1][2], source.message_id, "续行仍应保留原部分报告")
        self.assertEqual(self.rows()[0]["status"], "sent")
        self.runtime.telegram.query.assert_not_called()

    def test_task_callback_passes_executor_stop_to_admitted_turn(self):
        markup = asyncio.run(recovery.task_markup(self.runtime, telebot, owner=OWNER,
                              session_id=self.session_id, route=ROUTE, task=self.task_view()))
        self.assertIsNotNone(markup)
        source = Message(user_id=0, message_id=312)
        source.message_thread_id = 42
        entered = threading.Event()
        cancelled = asyncio.Event()
        requests = []

        async def resume(**kwargs):
            requests.append(kwargs["request_id"])
            factory = EventFactory(session_id=kwargs["session_id"], turn_id="task-resumed", request_id=kwargs["request_id"],
                                   lifecycle_id=self.lifecycle_id)
            yield factory.create(AgentEventType.TURN_STARTED)
            entered.set()
            await asyncio.wait_for(cancelled.wait(), 2)
            yield factory.create(AgentEventType.TURN_CANCELLED, reason="service_stopping")

        async def cancel(**_scope):
            cancelled.set()
            return True

        self.runtime.session.resume_task = resume
        self.runtime.session.cancel = AsyncMock(side_effect=cancel)
        executor = adapter.TelegramAgentExecutor()
        executor.start()
        self.addCleanup(executor.stop)
        action = Call(markup.keyboard[0][0].callback_data, source)
        executor.submit(adapter.handle_agent_callback, self.bot, action, telebot)
        self.assertTrue(entered.wait(2))
        self.assertTrue(executor.stop(timeout=1))
        request_id, = requests
        self.runtime.session.cancel.assert_awaited_once_with(
            owner=OWNER, session_id=self.session_id, request_id=request_id,
        )

    def test_recovery_complete_label_requires_verified_declared_checks(self):
        task = {**self.task_view(), "status": "complete", "budget_exhausted": False, "grant": {},
                "verification_scope": "receipt_only", "goal_verified": False}
        self.assertIn("完整业务目标仍需核验", recovery.task_text(task))
        self.assertIn("已核验约定结果", recovery.task_text({**task, "verification_scope": "scoped_contracts", "goal_verified": True}))
        checks_only = {**task, "verification_scope": "scoped_contracts", "declared_checks_verified": True}
        self.assertIn("已核验约定结果", recovery.task_text(checks_only))
        exhausted = {**task, "budget_exhausted": True, "reason": "no_active_task"}
        self.assertNotIn("缩小剩余任务范围", recovery.task_text(exhausted))

    def test_default_token_and_active_budgets_show_usage_and_explicit_increment(self):
        task = self.task_view()
        limits = {"model": None, "tool": None, "token": 1_000_000, "active": 900}
        task["budget"] = {"used": {"model": 12, "tool": 30, "token": 1_000_000, "active": 900}, "limit": limits}
        task["grant"]["increment"] = limits
        text = recovery.task_text(task)
        self.assertIn("估算 Token 额度：1,000,000/1,000,000", text)
        self.assertIn("活跃执行秒：900/900", text)
        self.assertIn("本次追加上限：估算 Token 额度 1,000,000，活跃执行秒 900", text)
        self.assertIn("不代表实际计费用量", text)
        self.assertNotIn("None", text)
