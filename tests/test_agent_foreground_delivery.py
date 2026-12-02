"""前台真实 SQLite outbox/当前冻结计划/恢复控制集成；所有 Bot/模型均离线。"""
from __future__ import annotations

import asyncio
import json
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
from app.repositories.telegram_notifications import recover_notifications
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
        return TurnView(self.session_id, "turn-foreground", "request-foreground", "approval_required", approval=self.approval())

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
        result = center._publish(f"agent-continuation:{digest}:0", NotificationEvent("Media Agent", state="agent_continuation_reply"),
            topic="agent", importance="result", chat_id=ROUTE["chat_id"], thread=False, topic_enabled=True,
            deliver_now=False, delivery_route=ROUTE, agent_continuation_delivery=first_part)
        self.assertTrue(result.accepted)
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
            factory = EventFactory(session_id=kwargs["session_id"], turn_id="task-resumed", request_id=kwargs["request_id"])
            yield factory.create(AgentEventType.TURN_STARTED)
            yield factory.create(AgentEventType.TURN_COMPLETED, status="success", answer="已沿用检查点处理。")

        self.runtime.session.resume_task = resume
        source = Message(user_id=0, message_id=312)
        source.message_thread_id = 42
        adapter.handle_agent_callback(self.bot, Call(markup.keyboard[0][0].callback_data, source), telebot)
        self.assertEqual(calls, [{"owner": OWNER, "session_id": self.session_id, "task_id": task["task_id"],
            "epoch": 1, "revision": 2, "grant": True, "request_id": "tgcb_callback-1", "channel": "telegram", "delivery_route": ROUTE}])
        self.assertIn("已沿用检查点处理", self.bot.edits[-1][0])
        self.assertEqual(self.rows()[0]["status"], "sent")
        self.runtime.telegram.query.assert_not_called()

    def test_recovery_complete_label_requires_goal_verification(self):
        task = {**self.task_view(), "status": "complete", "budget_exhausted": False, "grant": {},
                "verification_scope": "receipt_only", "goal_verified": False}
        self.assertIn("完整业务目标仍需核验", recovery.task_text(task))
        self.assertIn("已核验约定结果", recovery.task_text({**task, "verification_scope": "scoped_contracts", "goal_verified": True}))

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
