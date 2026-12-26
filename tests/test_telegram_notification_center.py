"""统一 Telegram 通知中心的幂等、线程更新与按钮保留契约。"""
from __future__ import annotations

import asyncio
import json
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

from starlette.requests import Request
from starlette.responses import JSONResponse
from telebot.types import InlineKeyboardMarkup

from app import database as db
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.repositories import agent_download_verification as agent_download_verification_repo
from app.modules import telegram_notification_center as notification_center
from app.modules.telegram_notification_center import (
    deserialize_notification_event,
    drain_telegram_notifications,
    get_notification_thread_snapshot,
    notification_thread_event_key,
    publish_agent_interaction_reply,
    publish_notification_event,
    publish_notification_thread,
    serialize_notification_event,
)
from app.modules.telegram_notification_policy import (
    NotificationImportance,
    NotificationTopic,
)
from app.notifier import (
    NotificationAction,
    NotificationEvent,
    TelegramSendResult,
    render_event,
    telegram_text_length,
)
from app.repositories.telegram_notifications import (
    claim_due_notifications,
    fail_notification,
    get_notification,
    retry_notification,
    suppress_notification,
    upsert_notification,
)
from app.routes.api import save_config
from tests.support import IsolatedDatabaseTestCase, authenticated_session, preserve_web_auth_config


class TelegramNotificationCenterTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        self._dispatcher_was_stopped = notification_center._dispatch_stop.is_set()
        notification_center._dispatch_stop.clear()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM telegram_notification_outbox")

    def tearDown(self) -> None:
        if self._dispatcher_was_stopped:
            notification_center._dispatch_stop.set()
        else:
            notification_center._dispatch_stop.clear()

    @contextmanager
    def _agent_switches(
        self,
        *,
        agent_enabled: bool = True,
        telegram_enabled: bool = True,
        notifications_enabled: bool = True,
        notification_level: str = "standard",
        chat_id: str = "100",
    ):
        values = {
            "AGENT_LLM_ENABLED": "1" if agent_enabled else "0",
            "TG_AGENT_ENABLED": "1" if telegram_enabled else "0",
            "TG_NOTIFICATION_ENABLED": "1" if notifications_enabled else "0",
            "TG_CHAT_ID": chat_id,
            "TG_AGENT_ALLOWED_USER_IDS": "456",
        }
        current_get = notification_center.config.get

        def get(key, default=""):
            return values[key] if key in values else current_get(key, default)

        with patch.object(
            notification_center.config, "get", side_effect=get,
        ), patch(
            "app.modules.telegram_notification_policy.notifications_enabled",
            return_value=notifications_enabled,
        ), patch(
            "app.modules.telegram_notification_policy.notification_level",
            return_value=notification_level,
        ):
            yield

    def _effect_delivery(self, plan_id: str, *, chat_id: str = "100"):
        from app.agent.kernel.persistence import SQLiteKernelStore

        owner, session_id = f"tg:v1:{chat_id}\x1f456", "notification-session"
        _, state = asyncio.run(SQLiteKernelStore().begin_turn(
            owner=owner, session_id=session_id, request_id=plan_id,
        ))
        delivery = {"version": 1, "owner": owner, "session_id": session_id,
                    "delivery_id": plan_id, "lifecycle_id": state.lifecycle_id,
                    "delivery_route": {"chat_id": chat_id}}
        return notification_center._effect_delivery_key(delivery), delivery

    def test_round_trip_keeps_actions_and_rendering_flags(self) -> None:
        event = NotificationEvent(
            "待确认",
            fields=(("媒体", "测试"),),
            lines=("候选 1",),
            footer="请选择",
            actions=(NotificationAction("确认", "orgc:token:0"),),
            layout="relaxed",
            field_emojis=False,
            state="running",
        )
        restored = deserialize_notification_event(serialize_notification_event(event))
        self.assertEqual(restored, event)
        self.assertEqual(restored.actions[0].callback_data, "orgc:token:0")

    @patch("app.notifier.get_bot")
    def test_thread_replays_button_layout_from_outbox(self, get_bot) -> None:
        bot = get_bot.return_value
        bot.send_message.return_value = SimpleNamespace(message_id=93)
        event = NotificationEvent(
            "待确认",
            actions=(
                NotificationAction("候选一", "orgc:token:0"),
                NotificationAction("候选二", "orgc:token:1"),
            ),
        )
        options = {"topic": NotificationTopic.CONFIRMATION, "chat_id": "100"}
        thread_key = "confirmation:button-layout"
        initial = publish_notification_thread(thread_key, event, **options, deliver_now=False)
        self.assertTrue(initial.accepted)
        row = get_notification(initial.event_key)
        assert row is not None
        self.assertNotIn("action_columns", json.loads(row["event_json"]))
        bot.send_message.assert_not_called()

        self.assertTrue(drain_telegram_notifications(event_key=initial.event_key))
        bot.send_message.assert_called_once()
        first_markup = bot.send_message.call_args.kwargs["reply_markup"]
        assert isinstance(first_markup, InlineKeyboardMarkup)
        first_button = {"text": "候选一", "callback_data": "orgc:token:0"}
        second_button = {"text": "候选二", "callback_data": "orgc:token:1"}
        self.assertEqual(first_markup.to_dict()["inline_keyboard"], [[first_button], [second_button]])

        updated = publish_notification_thread(
            thread_key, replace(event, action_columns=2), **options, deliver_now=False,
        )
        self.assertTrue(updated.accepted)
        self.assertEqual(updated.event_key, initial.event_key)
        row = get_notification(updated.event_key)
        assert row is not None
        self.assertEqual(json.loads(row["event_json"])["action_columns"], 2)
        bot.edit_message_text.assert_not_called()

        self.assertTrue(drain_telegram_notifications(event_key=updated.event_key))
        bot.send_message.assert_called_once()
        bot.edit_message_text.assert_called_once()
        self.assertEqual(bot.edit_message_text.call_args.args[1:], ("100", 93))
        updated_markup = bot.edit_message_text.call_args.kwargs["reply_markup"]
        assert isinstance(updated_markup, InlineKeyboardMarkup)
        self.assertEqual(updated_markup.to_dict()["inline_keyboard"], [[first_button, second_button]])

    def test_agent_interaction_requires_both_agent_switches(self) -> None:
        key, delivery = self._effect_delivery("plan-1", chat_id="-100123")
        for agent_enabled, telegram_enabled in ((False, True), (True, False)):
            with self.subTest(
                agent_enabled=agent_enabled, telegram_enabled=telegram_enabled,
            ), self._agent_switches(
                agent_enabled=agent_enabled,
                telegram_enabled=telegram_enabled,
                chat_id="-100123",
            ):
                outcome = publish_agent_interaction_reply(
                    key,
                    NotificationEvent("任务已完成"),
                    delivery=delivery,
                )

            self.assertFalse(outcome.accepted)
            self.assertFalse(outcome.delivered)
            self.assertEqual(outcome.status, "disabled")
            self.assertIsNone(get_notification(outcome.event_key))

    def test_agent_interaction_requires_bounded_agent_effect_namespace(self) -> None:
        _, delivery = self._effect_delivery("invalid-key")
        invalid_keys = (
            "ordinary:task-1",
            "agent-effect:",
            "agent-effect:" + ("x" * 240),
            "agent-effect:" + chr(0xD800),
        )
        with self._agent_switches():
            for logical_key in invalid_keys:
                with self.subTest(logical_key=logical_key[:32]):
                    outcome = publish_agent_interaction_reply(
                        logical_key,
                        NotificationEvent("无效任务键"),
                        delivery=delivery,
                    )
                    self.assertFalse(outcome.accepted)
                    self.assertFalse(outcome.delivered)
                    self.assertEqual(outcome.status, "invalid_key")
        with db.get_conn() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM telegram_notification_outbox"
                ).fetchone()[0],
                0,
            )

    def test_agent_interaction_rejects_missing_or_non_numeric_chat_without_default(self) -> None:
        key, delivery = self._effect_delivery("plan-chat")
        with self._agent_switches(), patch.object(
            notification_center,
            "notification_target_chat_id",
            return_value="configured-default-chat",
        ) as target_chat:
            for chat_id in (None, "", "  ", "default", "+123", "12.3"):
                with self.subTest(chat_id=chat_id):
                    outcome = publish_agent_interaction_reply(
                        key,
                        NotificationEvent("任务已完成"),
                        delivery={**delivery, "delivery_route": {"chat_id": chat_id}},
                    )
                    self.assertFalse(outcome.accepted)
                    self.assertFalse(outcome.delivered)
                    self.assertEqual(outcome.status, "invalid_delivery_route")
        target_chat.assert_not_called()
        with db.get_conn() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM telegram_notification_outbox"
                ).fetchone()[0],
                0,
            )

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_agent_interaction_bypasses_notification_policy_after_reload(
        self, sender, editor,
    ) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=151)
        policy_cases = (
            (False, "standard"),
            (True, "essential"),
        )
        for index, (notifications_enabled, level) in enumerate(policy_cases):
            key, delivery = self._effect_delivery(f"plan-reload-{index}", chat_id="-100151")
            with self.subTest(
                notifications_enabled=notifications_enabled, level=level,
            ), self._agent_switches(
                notifications_enabled=notifications_enabled,
                notification_level=level,
                chat_id="-100151",
            ):
                outcome = publish_agent_interaction_reply(
                    key,
                    NotificationEvent("可信终态", lines=("已完成",)),
                    delivery=delivery,
                    deliver_now=False,
                )
                self.assertTrue(outcome.accepted)
                self.assertTrue(outcome.queued)
                saved = get_notification(outcome.event_key)
                assert saved is not None
                restored = deserialize_notification_event(saved["event_json"])
                self.assertEqual(saved["topic"], NotificationTopic.AGENT.value)
                self.assertTrue(outcome.event_key.startswith(
                    "tg:event:agent:agent-effect:"
                ))
                self.assertEqual(restored.state, "agent_effect_reply")
                lines = []
                for line in restored.lines:
                    assert isinstance(line, str)
                    lines.append(line)
                self.assertTrue(any(
                    line.startswith("任务标识：agent-effect-") for line in lines
                ))

                # 从持久 outbox 重新 claim/deserialize/dispatch，不依赖发布进程内状态。
                self.assertTrue(
                    notification_center.drain_telegram_notifications(
                        event_key=outcome.event_key,
                    )
                )
                delivered = get_notification(outcome.event_key)
                assert delivered is not None
                self.assertEqual(delivered["status"], "sent")
                self.assertFalse(outcome.delivered)

        self.assertEqual(sender.call_count, 2)
        self.assertEqual(sender.call_args.kwargs["chat_id"], "-100151")
        editor.assert_not_called()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_agent_interaction_is_suppressed_after_session_removal(self, sender) -> None:
        from app.agent.kernel.persistence import SQLiteKernelStore

        key, delivery = self._effect_delivery("plan-session-removed")
        with self._agent_switches():
            queued = publish_agent_interaction_reply(
                key,
                NotificationEvent("可信终态"),
                delivery=delivery,
                deliver_now=False,
            )
        self.assertTrue(queued.queued)

        asyncio.run(SQLiteKernelStore().delete_session(
            owner=delivery["owner"], session_id=delivery["session_id"],
        ))
        with self._agent_switches():
            notification_center.drain_telegram_notifications(
                event_key=queued.event_key,
            )

        row = get_notification(queued.event_key)
        assert row is not None
        self.assertEqual(row["status"], "suppressed")
        self.assertEqual(row["last_error"], "AgentInteractionSessionMissing")
        sender.assert_not_called()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_agent_interaction_current_check_error_retries_without_suppressing(
        self, sender,
    ) -> None:
        key, delivery = self._effect_delivery("plan-session-check-error")
        with self._agent_switches():
            queued = publish_agent_interaction_reply(
                key,
                NotificationEvent("可信终态"),
                delivery=delivery,
                deliver_now=False,
            )
        self.assertTrue(queued.queued)

        with self._agent_switches(), patch(
            "app.agent.kernel.persistence.SQLiteKernelStore.load_existing_session",
            side_effect=RuntimeError("temporary state read failure"),
        ):
            self.assertFalse(notification_center.drain_telegram_notifications(
                event_key=queued.event_key,
            ))

        row = get_notification(queued.event_key)
        assert row is not None
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(
            row["last_error"],
            "RuntimeError",
        )
        self.assertNotEqual(row["status"], "suppressed")
        sender.assert_not_called()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_interaction_dispatch_stops_if_either_agent_switch_closes(self, sender) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=161)
        for index, (agent_enabled, telegram_enabled) in enumerate(
            ((False, True), (True, False))
        ):
            key, delivery = self._effect_delivery(f"plan-disabled-{index}")
            with self.subTest(
                agent_enabled=agent_enabled, telegram_enabled=telegram_enabled,
            ), self._agent_switches():
                queued = publish_agent_interaction_reply(
                    key, NotificationEvent("可信终态"),
                    delivery=delivery, deliver_now=False,
                )
            self.assertTrue(queued.queued)

            with self._agent_switches(
                agent_enabled=agent_enabled,
                telegram_enabled=telegram_enabled,
                notifications_enabled=False,
            ):
                notification_center.drain_telegram_notifications(
                    event_key=queued.event_key,
                )
            row = get_notification(queued.event_key)
            assert row is not None
            self.assertEqual(row["status"], "suppressed")
            self.assertFalse(queued.delivered)

        sender.assert_not_called()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_agent_interaction_duplicate_is_immutable_and_not_claimed_delivered(
        self, sender,
    ) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=171)
        key, delivery = self._effect_delivery("plan-idempotent")
        with self._agent_switches(notifications_enabled=False):
            first = publish_agent_interaction_reply(
                key, NotificationEvent("第一次回执"),
                delivery=delivery, deliver_now=True,
            )
            get_notification_result = get_notification(first.event_key)
            assert get_notification_result is not None
            first_payload = get_notification_result["event_json"]
            duplicate = publish_agent_interaction_reply(
                key, NotificationEvent("不能覆盖第一次"),
                delivery=delivery, deliver_now=True,
            )

        self.assertTrue(first.accepted)
        self.assertTrue(first.delivered)
        self.assertTrue(duplicate.accepted)
        self.assertFalse(duplicate.delivered)
        self.assertEqual(duplicate.status, "sent")
        get_notification_result_2 = get_notification(first.event_key)
        assert get_notification_result_2 is not None
        self.assertEqual(get_notification_result_2["event_json"], first_payload)
        self.assertEqual(sender.call_count, 1)

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_concurrent_agent_interaction_duplicate_has_one_delivery_claim(self, sender) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=181)
        key, delivery = self._effect_delivery("plan-concurrent")
        real_get = notification_center.get_notification
        first_reads = 0
        read_lock = threading.Lock()
        both_prechecked = threading.Barrier(2)

        def synchronized_get(event_key):
            nonlocal first_reads
            row = real_get(event_key)
            with read_lock:
                first_reads += 1
                wait_for_other = first_reads <= 2
            if wait_for_other:
                both_prechecked.wait(timeout=2.0)
            return row

        outcomes = {}

        def publish(name, title):
            outcomes[name] = publish_agent_interaction_reply(
                key, NotificationEvent(title),
                delivery=delivery, deliver_now=True,
            )

        with self._agent_switches(), patch.object(
            notification_center, "get_notification", side_effect=synchronized_get,
        ), patch.object(notification_center, "wake_telegram_notification_dispatcher"):
            workers = [
                threading.Thread(target=publish, args=("first", "回执 A")),
                threading.Thread(target=publish, args=("second", "回执 B")),
            ]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=3.0)

        self.assertTrue(all(not worker.is_alive() for worker in workers))
        self.assertEqual(sender.call_count, 1)
        self.assertEqual(sum(result.delivered for result in outcomes.values()), 1)
        self.assertTrue(all(result.accepted for result in outcomes.values()))
        get_notification_result_3 = get_notification(next(iter(outcomes.values())).event_key)
        assert get_notification_result_3 is not None
        saved = deserialize_notification_event(
            get_notification_result_3["event_json"]
        )
        self.assertIn(saved.title, {"回执 A", "回执 B"})

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_agent_interaction_unknown_first_send_is_never_replayed(self, sender) -> None:
        sender.return_value = TelegramSendResult(
            ok=False, status_code=408, error="ReadTimeout",
        )
        key, delivery = self._effect_delivery("plan-unknown")
        with self._agent_switches(notifications_enabled=False):
            first = publish_agent_interaction_reply(
                key, NotificationEvent("可信终态"),
                delivery=delivery, deliver_now=True,
            )
            again = publish_agent_interaction_reply(
                key, NotificationEvent("重复请求"),
                delivery=delivery, deliver_now=True,
            )
            notification_center.drain_telegram_notifications(
                event_key=first.event_key,
            )

        row = get_notification(first.event_key)
        self.assertTrue(first.accepted)
        self.assertFalse(first.delivered)
        self.assertEqual(first.status, "outcome_unknown")
        self.assertTrue(again.accepted)
        self.assertFalse(again.delivered)
        assert row is not None
        self.assertEqual(row["status"], "outcome_unknown")
        self.assertEqual(int(row["message_id"] or 0), 0)
        sender.assert_called_once()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_interaction_bypass_requires_topic_key_prefix_and_state(self, sender) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=191)
        marker = NotificationEvent("应按普通策略处理", state="agent_effect_reply")
        cases = (
            (
                "tg:event:agent:agent-effect:wrong-topic:abc",
                "system",
                marker,
            ),
            (
                notification_center._event_key("event", "agent", "ordinary:key", "100"),
                "agent",
                marker,
            ),
            (
                notification_center._event_key(
                    "event", "agent", "agent-effect:wrong-state", "100",
                ),
                "agent",
                NotificationEvent("应按普通策略处理", state="ordinary"),
            ),
        )
        with self._agent_switches(notifications_enabled=False):
            for event_key, topic, event in cases:
                upsert_notification(
                    event_key,
                    topic=topic,
                    importance="result",
                    chat_id="100",
                    event_json=serialize_notification_event(event),
                )
                notification_center.drain_telegram_notifications(
                    event_key=event_key,
                )
                get_notification_result_4 = get_notification(event_key)
                assert get_notification_result_4 is not None
                self.assertEqual(get_notification_result_4["status"], "suppressed")
        sender.assert_not_called()

    def test_ordinary_agent_topic_notification_still_obeys_notification_policy(self) -> None:
        with self._agent_switches(notifications_enabled=False):
            outcome = publish_notification_event(
                "ordinary-agent-notice", NotificationEvent("主动通知"),
                topic=NotificationTopic.AGENT, chat_id="100",
            )
        self.assertFalse(outcome.accepted)
        self.assertFalse(outcome.delivered)
        self.assertEqual(outcome.status, "disabled")

    def test_serialization_converges_dynamic_objects_to_safe_strings(self) -> None:
        restored = deserialize_notification_event(serialize_notification_event(
            NotificationEvent(
                title=Path("/tmp/poster"),
                fields=(("路径", Path("/tmp/media")),),
                lines=(Path("/tmp/line"),),
            )
        ))

        self.assertEqual(restored.title, "/tmp/poster")
        self.assertEqual(restored.fields, (("路径", "/tmp/media"),))
        self.assertEqual(restored.lines, ("/tmp/line",))

    def test_invalid_and_oversized_logical_keys_are_safely_bounded(self) -> None:
        invalid = publish_notification_event(
            "   ", NotificationEvent("无效"),
            topic=NotificationTopic.SYSTEM, chat_id="100", deliver_now=False,
        )
        self.assertFalse(invalid.accepted)
        self.assertEqual(invalid.status, "invalid_key")

        raw_key = "payload:" + ('{"title":"敏感示例"}' * 200)
        bounded = publish_notification_event(
            raw_key, NotificationEvent("有效"),
            topic=NotificationTopic.SYSTEM, chat_id="100", deliver_now=False,
        )
        self.assertTrue(bounded.accepted)
        self.assertLessEqual(len(bounded.event_key.encode("utf-8")), 160)
        self.assertNotIn("title", bounded.event_key)
        self.assertNotIn("敏感示例", bounded.event_key)

        thread = publish_notification_thread(
            raw_key, NotificationEvent("线程"),
            topic=NotificationTopic.SYSTEM, chat_id="100", deliver_now=False,
        )
        thread_row = get_notification(thread.event_key)
        assert thread_row is not None
        self.assertTrue(str(thread_row["thread_key"]).startswith("sha256:"))
        self.assertNotIn("敏感示例", str(thread_row["thread_key"]))

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_one_shot_event_is_idempotent(self, sender) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=81)
        event = NotificationEvent("订阅更新")
        first = publish_notification_event(
            "subscription:1:missing", event,
            topic=NotificationTopic.MEDIA_SUBSCRIPTION, chat_id="100",
        )
        second = publish_notification_event(
            "subscription:1:missing", event,
            topic=NotificationTopic.MEDIA_SUBSCRIPTION, chat_id="100",
        )
        self.assertTrue(first.delivered)
        self.assertTrue(second.delivered)
        sender.assert_called_once()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_inflight_delivery_is_not_reclaimed_by_parallel_drain(self, sender) -> None:
        started = threading.Event()
        release = threading.Event()
        calls = 0
        call_lock = threading.Lock()

        def deliver(_event, **_kwargs):
            nonlocal calls
            with call_lock:
                calls += 1
                current = calls
            if current == 1:
                started.set()
                release.wait(2.0)
            return TelegramSendResult(ok=True, message_id=80 + current)

        sender.side_effect = deliver
        result = {}

        def publish() -> None:
            result["outcome"] = publish_notification_thread(
                "local-media:12",
                NotificationEvent("本地媒体整理失败"),
                topic=NotificationTopic.LOCAL_MEDIA,
                importance=NotificationImportance.ERROR,
                chat_id="100",
            )

        worker = threading.Thread(target=publish)
        worker.start()
        self.assertTrue(started.wait(1.0))
        try:
            key = notification_thread_event_key(
                "local-media:12", topic=NotificationTopic.LOCAL_MEDIA, chat_id="100",
            )
            self.assertFalse(drain_telegram_notifications(event_key=key))
        finally:
            release.set()
            worker.join(2.0)

        self.assertFalse(worker.is_alive())
        self.assertTrue(result["outcome"].delivered)
        sender.assert_called_once()
        row = get_notification(key)
        assert row is not None
        self.assertEqual(row["lease_generation"], 1)
        self.assertEqual(row["message_id"], 81)

    def test_repeated_dispatcher_start_does_not_recover_live_leases(self) -> None:
        live_thread = SimpleNamespace(is_alive=lambda: True)
        stop_event = threading.Event()
        wake_event = threading.Event()
        with patch.object(notification_center, "_dispatch_thread", live_thread), patch.object(
            notification_center, "_dispatch_stop", stop_event,
        ), patch.object(
            notification_center, "_dispatch_wakeup", wake_event,
        ), patch.object(
            notification_center, "recover_notifications",
        ) as recover:
            notification_center.start_telegram_notification_dispatcher()

        recover.assert_not_called()
        self.assertTrue(wake_event.is_set())

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_essential_level_still_closes_existing_action_thread(
        self, sender, editor,
    ) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=91)
        editor.return_value = TelegramSendResult(ok=True, message_id=91)
        with patch(
            "app.modules.telegram_notification_policy.notification_level",
            return_value="essential",
        ):
            initial = publish_notification_thread(
                "confirmation:essential",
                NotificationEvent(
                    "待确认",
                    actions=(NotificationAction("确认", "orgc:token:0"),),
                ),
                topic=NotificationTopic.CONFIRMATION,
                importance=NotificationImportance.ACTION,
                chat_id="100",
            )
            terminal = publish_notification_thread(
                "confirmation:essential",
                NotificationEvent("已完成", footer="按钮已失效"),
                topic=NotificationTopic.CONFIRMATION,
                importance=NotificationImportance.RESULT,
                chat_id="100",
            )

        self.assertTrue(initial.delivered)
        self.assertTrue(terminal.delivered)
        sender.assert_called_once()
        editor.assert_called_once()
        self.assertEqual(tuple(editor.call_args.args[0].actions), ())

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_downgraded_level_blocks_replacement_after_old_card_edit_fails(self, sender, editor) -> None:
        from app.modules.telegram_organize_lifecycle import (
            publish_organize_lifecycle,
            update_organize_lifecycle_downstream,
        )

        sender.return_value = TelegramSendResult(ok=True, message_id=91)
        editor.return_value = TelegramSendResult(
            ok=False, status_code=400, error="Bad Request: message to edit not found",
        )
        with self._agent_switches(notification_level="standard"):
            initial = publish_organize_lifecycle("deleted-card", {"moved": 1}, source_name="来源", chat_id="100")
        self.assertTrue(initial.delivered)

        with self._agent_switches(notification_level="essential"):
            terminal = update_organize_lifecycle_downstream(
                "deleted-card", chat_id="100", strm_status="完成", media_refresh="已刷新", strm_run_id=42,
            )
            drain_telegram_notifications(event_key=initial.event_key)

        self.assertTrue(terminal.accepted)
        self.assertEqual(terminal.event_key, initial.event_key)
        self.assertEqual(editor.call_args.kwargs["message_id"], 91)
        editor.assert_called_once()
        sender.assert_called_once()
        row = get_notification(initial.event_key)
        assert row is not None
        self.assertEqual((row["status"], row["last_error"]), ("suppressed", "NotificationPolicyDisabled"))

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_web_skip_supersedes_first_action_card_at_essential_level(self, sender, editor):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.modules.organize_confirmations import publish_confirmation_event
        from app.routes import logs_api

        app = FastAPI()
        app.include_router(logs_api.router)
        editor.return_value = TelegramSendResult(ok=True, message_id=91)
        with (
            patch.object(logs_api, "require_api_login"), TestClient(app) as client,
            self._agent_switches(notification_level="essential"),
        ):
            for phase, final_status in (
                ("queued", "suppressed"), ("sending", "sent"),
                ("retry_wait", "suppressed"), ("outcome_unknown", "outcome_unknown"),
            ):
                with self.subTest(phase=phase):
                    token = f"essential-skip-{phase}"
                    organize_confirmations_repo.create_organize_confirmation(
                        token=token, fingerprint=token, chat_id="100", source_name="来源", directory_path="/剧集",
                        payload={"allow_skip_terminal": True, "files": [{"file_id": token}]},
                        expires_at="2099-01-01 00:00:00",
                    )
                    key = notification_thread_event_key(
                        f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                    )

                    def skip():
                        response = client.post("/api/logs/organize/confirmations/skip", json={"confirmation_ids": [token]})
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json()["skipped"], 1)

                    def send(*args, **kwargs):
                        if phase == "sending":
                            skip()  # 消息已发出，Telegram 的消息 ID 尚未回到 outbox。
                        if phase == "retry_wait":
                            return TelegramSendResult(False, status_code=429, retry_after_seconds=60)
                        if phase == "outcome_unknown":
                            return TelegramSendResult(False, error="ReadTimeout")
                        return TelegramSendResult(ok=True, message_id=91)

                    sender.reset_mock()
                    editor.reset_mock()
                    sender.side_effect = send
                    action = NotificationEvent("待确认", actions=(NotificationAction("跳过", f"orgc:{token}:skip"),))
                    self.assertTrue(publish_confirmation_event(action, token=token, chat_id="100", deliver_now=phase != "queued"))
                    if phase != "sending":
                        skip()
                    drain_telegram_notifications(event_key=key)
                    row = get_notification(key)
                    handoff = organize_confirmations_repo.get_organize_confirmation_delivery(token)
                    assert row is not None and handoff is not None
                    self.assertEqual((handoff["status"], row["status"], row["revision"]), ("sent", final_status, 2))
                    self.assertEqual(deserialize_notification_event(row["event_json"]).actions, ())
                    self.assertEqual(sender.call_count, int(phase != "queued"))
                    self.assertEqual(editor.call_count, int(phase == "sending"))
                    if phase == "sending":
                        self.assertEqual(editor.call_args.kwargs["message_id"], 91)
                        self.assertEqual(editor.call_args.args[0].actions, ())
                    if phase == "outcome_unknown":
                        self.assertEqual(row["delivered_revision"], 0)

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_newer_thread_revision_survives_prior_unknown_edit(
        self, sender, editor,
    ) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=92)
        self.assertTrue(publish_notification_thread(
            "organize:unknown-revision",
            NotificationEvent("初始状态"),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
        ).delivered)

        started = threading.Event()
        release = threading.Event()
        edits = 0

        def edit(_event, **_kwargs):
            nonlocal edits
            edits += 1
            if edits == 1:
                started.set()
                release.wait(2.0)
                return TelegramSendResult(
                    ok=False, status_code=408, error="ReadTimeout", message_id=92,
                )
            return TelegramSendResult(ok=True, message_id=92)

        editor.side_effect = edit
        worker = threading.Thread(target=lambda: publish_notification_thread(
            "organize:unknown-revision",
            NotificationEvent("中间状态"),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
        ))
        worker.start()
        self.assertTrue(started.wait(1.0))
        publish_notification_thread(
            "organize:unknown-revision",
            NotificationEvent("最新终态"),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
        )
        release.set()
        worker.join(2.0)

        key = notification_thread_event_key(
            "organize:unknown-revision",
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
        )
        pending = get_notification(key)
        assert pending is not None
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["revision"], 3)
        self.assertTrue(drain_telegram_notifications(event_key=key))
        final = get_notification(key)
        assert final is not None
        self.assertEqual(final["status"], "sent")
        self.assertEqual(final["delivered_revision"], 3)
        self.assertEqual(editor.call_count, 2)

    def test_stale_permanent_failure_requeues_newer_revision(self) -> None:
        event_key = "test:stale-failure"
        upsert_notification(
            event_key,
            thread_key="organize:stale-failure",
            topic="organize",
            importance="result",
            chat_id="100",
            event_json=serialize_notification_event(NotificationEvent("revision 1")),
            replace=True,
        )
        claimed = claim_due_notifications(limit=1, event_key=event_key)[0]
        upsert_notification(
            event_key,
            thread_key="organize:stale-failure",
            topic="organize",
            importance="result",
            chat_id="100",
            event_json=serialize_notification_event(NotificationEvent("revision 2")),
            replace=True,
        )

        self.assertTrue(fail_notification(
            claimed["id"],
            lease_generation=claimed["lease_generation"],
            claimed_revision=claimed["revision"],
            error="TelegramRequestRejected",
        ))
        row = get_notification(event_key)
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["revision"], 2)
        self.assertEqual(row["attempts"], 0)

    def test_stale_suppression_does_not_consume_newer_revision(self) -> None:
        event_key = "test:stale-suppression"
        upsert_notification(
            event_key,
            thread_key="organize:stale-suppression",
            topic="organize",
            importance="detail",
            chat_id="100",
            event_json=serialize_notification_event(NotificationEvent("revision 1")),
            replace=True,
        )
        claimed = claim_due_notifications(limit=1, event_key=event_key)[0]
        upsert_notification(
            event_key,
            thread_key="organize:stale-suppression",
            topic="organize",
            importance="result",
            chat_id="100",
            event_json=serialize_notification_event(NotificationEvent("revision 2")),
            replace=True,
        )

        self.assertTrue(suppress_notification(
            claimed["id"],
            lease_generation=claimed["lease_generation"],
            claimed_revision=claimed["revision"],
        ))
        row = get_notification(event_key)
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["revision"], 2)
        self.assertEqual(row["delivered_revision"], 0)

    def test_retry_exhaustion_does_not_fail_newer_revision(self) -> None:
        event_key = "test:stale-retry"
        upsert_notification(
            event_key,
            thread_key="organize:stale-retry",
            topic="organize",
            importance="result",
            chat_id="100",
            event_json=serialize_notification_event(NotificationEvent("revision 1")),
            replace=True,
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE telegram_notification_outbox SET attempts=6 WHERE event_key=?",
                (event_key,),
            )
        claimed = claim_due_notifications(limit=1, event_key=event_key)[0]
        upsert_notification(
            event_key,
            thread_key="organize:stale-retry",
            topic="organize",
            importance="result",
            chat_id="100",
            event_json=serialize_notification_event(NotificationEvent("revision 2")),
            replace=True,
        )

        status = retry_notification(
            claimed["id"],
            lease_generation=claimed["lease_generation"],
            claimed_revision=claimed["revision"],
            error="TelegramUnavailable",
        )
        self.assertEqual(status, "pending")
        row = get_notification(event_key)
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["revision"], 2)
        self.assertEqual(row["attempts"], 0)

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_unknown_fallback_send_drops_stale_message_identity_and_never_replays(
        self, sender, editor,
    ) -> None:
        sender.side_effect = [
            TelegramSendResult(ok=True, message_id=193),
            TelegramSendResult(ok=False, status_code=408, error="ReadTimeout"),
        ]
        editor.return_value = TelegramSendResult(
            ok=False,
            status_code=400,
            error="Bad Request: message to edit not found",
        )
        thread_key = "organize:fallback-unknown"
        first = publish_notification_thread(
            thread_key,
            NotificationEvent("initial"),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
        )
        self.assertTrue(first.delivered)

        second = publish_notification_thread(
            thread_key,
            NotificationEvent("terminal"),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
        )
        self.assertTrue(second.accepted)
        self.assertFalse(second.delivered)
        row = get_notification(second.event_key)
        assert row is not None
        self.assertEqual(row["status"], "outcome_unknown")
        self.assertEqual(int(row["message_id"] or 0), 0)

        publish_notification_thread(
            thread_key,
            NotificationEvent("newer terminal"),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
        )
        row = get_notification(second.event_key)
        assert row is not None
        self.assertEqual(row["status"], "outcome_unknown")
        self.assertEqual(row["revision"], 3)
        self.assertEqual(int(row["message_id"] or 0), 0)
        self.assertEqual(sender.call_count, 2)
        self.assertEqual(editor.call_count, 1)

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_restart_does_not_replay_replacement_after_rejected_edit(self, sender, editor):
        class WorkerInterrupted(BaseException):
            pass

        delivered = []

        def send(event, **_kwargs):
            delivered.append(event.title)
            if delivered == ["已入队", "整理完成"]:
                raise WorkerInterrupted
            return TelegramSendResult(ok=True, message_id=192 + len(delivered))

        sender.side_effect = send
        editor.return_value = TelegramSendResult(
            ok=False, status_code=400, error="Bad Request: message to edit not found",
        )
        options = {"topic": NotificationTopic.CONFIRMATION, "chat_id": "100"}
        first = publish_notification_thread("confirmation:restart", NotificationEvent("已入队"), **options)
        self.assertTrue(first.delivered)
        result = publish_notification_thread(
            "confirmation:restart", NotificationEvent("整理完成"), **options, deliver_now=False,
        )
        with self.assertRaises(WorkerInterrupted):
            drain_telegram_notifications(event_key=result.event_key)
        self.assertEqual(notification_center.recover_notifications(), 1)
        publish_notification_thread(
            "confirmation:restart", NotificationEvent("整理完成，已核验"),
            **options, preferred_message_id=193, deliver_now=False,
        )
        drain_telegram_notifications(event_key=result.event_key)
        self.assertEqual(delivered, ["已入队", "整理完成"])
        recovered = get_notification(result.event_key)
        assert recovered is not None
        self.assertEqual(recovered["status"], "outcome_unknown")
        editor.return_value = TelegramSendResult(ok=True, message_id=194)
        replacement = publish_notification_thread(
            "confirmation:restart", NotificationEvent("整理完成，已核验"),
            **options, preferred_message_id=194,
        )
        self.assertTrue(replacement.delivered)
        self.assertEqual(editor.call_args.kwargs["message_id"], 194)
        self.assertEqual(delivered, ["已入队", "整理完成"])

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_thread_is_bounded_to_one_editable_text_message(self, sender) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=93)
        result = publish_notification_thread(
            "system:long-thread",
            NotificationEvent(
                "长生命周期",
                lines=("超长详情" * 1500,),
                image_url="https://example.invalid/poster.jpg",
            ),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
        )
        self.assertTrue(result.delivered)
        delivered_event = sender.call_args.args[0]
        self.assertEqual(delivered_event.image_url, "")
        self.assertLessEqual(telegram_text_length(render_event(delivered_event)), 3800)
        self.assertIn("完整详情请在 Web", str(delivered_event.footer))

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_thread_with_non_bmp_text_is_bounded_by_utf16_units(self, sender) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=94)
        result = publish_notification_thread(
            "system:emoji-thread",
            NotificationEvent("😀" * 500, lines=(("😀" * 3000),)),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
        )

        self.assertTrue(result.delivered)
        delivered_event = sender.call_args.args[0]
        self.assertLessEqual(telegram_text_length(render_event(delivered_event)), 3800)

    def test_long_action_label_is_normalized_without_losing_action(self) -> None:
        result = publish_notification_event(
            "long-action-label",
            NotificationEvent(
                "待确认",
                actions=(NotificationAction("😀" * 80, "orgc:token:0"),),
            ),
            topic=NotificationTopic.CONFIRMATION,
            importance=NotificationImportance.ACTION,
            chat_id="100",
            deliver_now=False,
        )

        self.assertTrue(result.accepted)
        row = get_notification(result.event_key)
        assert row is not None
        restored = deserialize_notification_event(row["event_json"])
        self.assertEqual(restored.actions[0].callback_data, "orgc:token:0")
        self.assertEqual(telegram_text_length(restored.actions[0].label), 64)

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_action_event_with_only_invalid_buttons_is_rejected(self, sender) -> None:
        result = publish_notification_event(
            "invalid-actions",
            NotificationEvent(
                "待确认",
                actions=(NotificationAction("确认", "x" * 65),),
            ),
            topic=NotificationTopic.CONFIRMATION,
            importance=NotificationImportance.ACTION,
            chat_id="100",
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.status, "invalid_actions")
        sender.assert_not_called()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_permanent_telegram_4xx_fails_without_retry(self, sender) -> None:
        sender.return_value = TelegramSendResult(
            ok=False, status_code=403, error="Forbidden",
        )
        result = publish_notification_event(
            "forbidden",
            NotificationEvent("不可投递"),
            topic=NotificationTopic.SYSTEM,
            importance=NotificationImportance.ERROR,
            chat_id="100",
        )
        row = get_notification(result.event_key)
        self.assertEqual(result.status, "failed")
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_corrupt_persisted_event_fails_once_without_retry(self, sender) -> None:
        result = publish_notification_event(
            "corrupt-event",
            NotificationEvent("稍后损坏"),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
            deliver_now=False,
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE telegram_notification_outbox SET event_json='{',"
                "next_attempt_at=? WHERE event_key=?",
                (db.now(), result.event_key),
            )

        self.assertFalse(drain_telegram_notifications(event_key=result.event_key))
        row = get_notification(result.event_key)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("InvalidEventPayload", row["last_error"])
        sender.assert_not_called()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_structurally_corrupt_payload_fails_once_without_retry(self, sender) -> None:
        result = publish_notification_event(
            "corrupt-event-shape",
            NotificationEvent("稍后损坏"),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
            deliver_now=False,
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE telegram_notification_outbox "
                "SET event_json=?,next_attempt_at=? WHERE event_key=?",
                ('{"title":"损坏","lines":1}', db.now(), result.event_key),
            )

        self.assertFalse(drain_telegram_notifications(event_key=result.event_key))
        row = get_notification(result.event_key)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("InvalidEventPayload", row["last_error"])
        sender.assert_not_called()

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_legacy_caption_thread_falls_back_to_new_text_message(
        self, sender, editor,
    ) -> None:
        editor.return_value = TelegramSendResult(
            ok=False,
            status_code=400,
            error="Bad Request: there is no text in the message to edit",
            message_id=41,
        )
        sender.return_value = TelegramSendResult(ok=True, message_id=42)

        result = publish_notification_thread(
            "legacy-caption",
            NotificationEvent("迁移后的文本终态"),
            topic=NotificationTopic.CONFIRMATION,
            importance=NotificationImportance.RESULT,
            chat_id="100",
            preferred_message_id=41,
        )

        self.assertTrue(result.delivered)
        editor.assert_called_once()
        sender.assert_called_once()
        get_notification_result_5 = get_notification(result.event_key)
        assert get_notification_result_5 is not None
        self.assertEqual(get_notification_result_5["message_id"], 42)

    def test_recovery_retries_known_edits_but_quarantines_unknown_first_send(self) -> None:
        first_send = publish_notification_event(
            "interrupted-first-send",
            NotificationEvent("首次发送"),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
            deliver_now=False,
        )
        edit = publish_notification_thread(
            "interrupted-edit",
            NotificationEvent("线程编辑"),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
            preferred_message_id=77,
            deliver_now=False,
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE telegram_notification_outbox SET status='sending' "
                "WHERE event_key IN (?,?)",
                (first_send.event_key, edit.event_key),
            )

        self.assertEqual(notification_center.recover_notifications(), 2)
        unknown_row = get_notification(first_send.event_key)
        retry_row = get_notification(edit.event_key)
        assert unknown_row is not None
        self.assertEqual(unknown_row["status"], "outcome_unknown")
        self.assertEqual(unknown_row["last_error"], "DeliveryOutcomeUnknown")
        assert retry_row is not None
        self.assertEqual(retry_row["status"], "retry_wait")
        self.assertEqual(retry_row["last_error"], "ProcessInterrupted")

    def test_stale_lease_quarantines_unknown_first_send_but_reclaims_known_edit(self) -> None:
        first_send = publish_notification_event(
            "stale-first-send",
            NotificationEvent("首次发送"),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
            deliver_now=False,
        )
        edit = publish_notification_thread(
            "stale-edit",
            NotificationEvent("线程编辑"),
            topic=NotificationTopic.SYSTEM,
            chat_id="100",
            preferred_message_id=88,
            deliver_now=False,
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE telegram_notification_outbox SET status='sending',"
                "updated_at='2000-01-01 00:00:00' WHERE event_key IN (?,?)",
                (first_send.event_key, edit.event_key),
            )

        claimed = claim_due_notifications(limit=10)

        self.assertEqual([row["event_key"] for row in claimed], [edit.event_key])
        unknown_row = get_notification(first_send.event_key)
        assert unknown_row is not None
        self.assertEqual(unknown_row["status"], "outcome_unknown")
        self.assertEqual(unknown_row["last_error"], "DeliveryOutcomeUnknown")
        self.assertEqual(unknown_row["lease_generation"], 1)
        self.assertEqual(claimed[0]["message_id"], 88)

    def test_periodic_purge_is_throttled_for_long_running_dispatcher(self) -> None:
        with patch.object(notification_center, "_next_purge_at", 0.0), patch.object(
            notification_center.time,
            "monotonic",
            side_effect=[100.0, 101.0, 100.0 + notification_center._PURGE_INTERVAL_SECONDS + 1],
        ), patch.object(
            notification_center, "purge_notifications", return_value=3,
        ) as purge:
            self.assertEqual(notification_center._maybe_purge_notifications(), 3)
            self.assertEqual(notification_center._maybe_purge_notifications(), 0)
            self.assertEqual(notification_center._maybe_purge_notifications(), 3)

        self.assertEqual(purge.call_count, 2)

    def test_media_detail_bounding_uses_logarithmic_render_search(self) -> None:
        from app.modules import telegram_media_projection as projection

        blocks = tuple(f"媒体 {index} " + ("x" * 80) for index in range(2048))
        original_render = projection.render_event
        with patch.object(
            projection, "render_event", wraps=original_render,
        ) as renderer:
            event = projection.attach_bounded_media_details(
                NotificationEvent("整理完成"), blocks,
            )

        self.assertLess(renderer.call_count, 20)
        self.assertTrue(event.lines)
        last_line = event.lines[-1]
        assert isinstance(last_line, str)
        self.assertIn("未展开", last_line)

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_thread_updates_same_message_and_preserves_buttons(self, sender, editor) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=42)
        editor.return_value = TelegramSendResult(ok=True, message_id=42)
        initial = NotificationEvent(
            "待确认",
            actions=(NotificationAction("选择", "orgc:abc:0"),),
        )
        terminal = NotificationEvent("整理完成")

        first = publish_notification_thread(
            "confirmation:abc", initial,
            topic=NotificationTopic.CONFIRMATION,
            importance=NotificationImportance.ACTION,
            chat_id="100",
        )
        second = publish_notification_thread(
            "confirmation:abc", terminal,
            topic=NotificationTopic.CONFIRMATION,
            importance=NotificationImportance.RESULT,
            chat_id="100",
        )

        self.assertTrue(first.delivered)
        self.assertTrue(second.delivered)
        sender.assert_called_once()
        editor.assert_called_once()
        self.assertEqual(editor.call_args.kwargs["message_id"], 42)
        key = notification_thread_event_key(
            "confirmation:abc", topic=NotificationTopic.CONFIRMATION, chat_id="100",
        )
        row = get_notification(key)
        assert row is not None
        self.assertEqual(row["message_id"], 42)
        self.assertEqual(row["revision"], 2)
        self.assertEqual(row["delivered_revision"], 2)
        self.assertEqual(row["status"], "sent")

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_thread_snapshot_distinguishes_queued_and_delivered_revisions(
        self, sender, editor,
    ) -> None:
        sender.return_value = TelegramSendResult(ok=True, message_id=43)
        editor.return_value = TelegramSendResult(ok=True, message_id=43)
        thread_key = "organize:snapshot"

        first = publish_notification_thread(
            thread_key,
            NotificationEvent("整理完成", fields=(("STRM", "已排队"),)),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
            deliver_now=False,
        )
        queued = get_notification_thread_snapshot(
            thread_key, topic=NotificationTopic.ORGANIZE, chat_id="100",
        )
        self.assertTrue(first.queued)
        assert (queued) is not None
        self.assertFalse(queued.current_revision_delivered)
        self.assertEqual(queued.revision, 1)
        self.assertEqual(queued.delivered_revision, 0)

        self.assertTrue(drain_telegram_notifications(event_key=first.event_key))
        delivered = get_notification_thread_snapshot(
            thread_key, topic=NotificationTopic.ORGANIZE, chat_id="100",
        )
        assert delivered is not None
        self.assertTrue(delivered.current_revision_delivered)

        second = publish_notification_thread(
            thread_key,
            NotificationEvent("整理完成", fields=(("STRM", "完成"),)),
            topic=NotificationTopic.ORGANIZE,
            chat_id="100",
            deliver_now=False,
        )
        updating = get_notification_thread_snapshot(
            thread_key, topic=NotificationTopic.ORGANIZE, chat_id="100",
        )
        self.assertTrue(second.queued)
        assert updating is not None
        self.assertFalse(updating.current_revision_delivered)
        self.assertEqual(updating.revision, 2)
        self.assertEqual(updating.delivered_revision, 1)

        self.assertTrue(drain_telegram_notifications(event_key=second.event_key))
        final = get_notification_thread_snapshot(
            thread_key, topic=NotificationTopic.ORGANIZE, chat_id="100",
        )
        assert final is not None
        self.assertTrue(final.current_revision_delivered)
        self.assertEqual(final.revision, 2)
        self.assertEqual(final.delivered_revision, 2)

    def test_global_switch_rejects_proactive_event_without_creating_outbox(self) -> None:
        with patch(
            "app.modules.telegram_notification_policy.config.get_bool",
            return_value=False,
        ):
            outcome = publish_notification_event(
                "disabled-event",
                NotificationEvent("不应发送"),
                topic=NotificationTopic.SYSTEM,
                chat_id="100",
            )
        self.assertFalse(outcome.accepted)
        self.assertEqual(outcome.status, "disabled")
        with db.get_conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM telegram_notification_outbox"
            ).fetchone()[0]
        self.assertEqual(total, 0)

    def test_bound_original_edit_refusal_does_not_publish_a_replacement(self) -> None:
        thread = "download:original-receipt-test"
        with (
            patch.object(notification_center, "send_event_result", return_value=TelegramSendResult(
                ok=True, message_id=86,
            )) as send,
            patch.object(notification_center, "edit_event_result", return_value=TelegramSendResult(
                ok=False, error="Bad Request: message can't be edited", status_code=400,
            )) as edit,
        ):
            self.assertTrue(publish_notification_thread(
                thread, NotificationEvent("等待 STRM"), topic="download", chat_id="100",
            ).delivered)
            original = get_notification_thread_snapshot(thread, topic="download", chat_id="100")
            assert original is not None and original.original_edit_target is not None
            outcome = publish_notification_thread(
                thread, NotificationEvent("STRM 完成"), topic="download", chat_id="100",
                expected_revision=original.revision, expected_edit_target=original.original_edit_target,
            )
            self.assertEqual(outcome.status, "suppressed")
            self.assertFalse(drain_telegram_notifications(event_key=outcome.event_key))
        row = get_notification(outcome.event_key)
        assert row is not None
        self.assertEqual((row["message_id"], row["last_error"]), (86, "OriginalMessageUnavailable"))
        send.assert_called_once()
        edit.assert_called_once()
        self.assertEqual(edit.call_args.kwargs, {"chat_id": "100", "message_id": 86})

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_dispatch_rechecks_level_and_suppresses_downgraded_detail(self, sender) -> None:
        with patch(
            "app.modules.telegram_notification_policy.config.get_bool",
            return_value=True,
        ), patch(
            "app.modules.telegram_notification_policy.config.get",
            return_value="detailed",
        ):
            outcome = publish_notification_event(
                "detail-event",
                NotificationEvent("技术明细"),
                topic=NotificationTopic.STRM,
                importance=NotificationImportance.DETAIL,
                chat_id="100",
                deliver_now=False,
            )
        self.assertTrue(outcome.queued)
        with patch(
            "app.modules.telegram_notification_policy.config.get_bool",
            return_value=True,
        ), patch(
            "app.modules.telegram_notification_policy.config.get",
            return_value="standard",
        ):
            self.assertTrue(drain_telegram_notifications(event_key=outcome.event_key))
        sender.assert_not_called()
        get_notification_result_6 = get_notification(outcome.event_key)
        assert get_notification_result_6 is not None
        self.assertEqual(get_notification_result_6["status"], "suppressed")

    def test_strm_retry_rechecks_category_before_first_send(self) -> None:
        settings = {"STRM_NOTIFY_ENABLED": True, "TG_NOTIFICATION_ENABLED": True}
        with (
            patch("app.modules.telegram_notification_policy.config.get_bool", side_effect=settings.get),
            patch.object(db, "now", return_value="2026-12-25 23:59:55") as now,
            patch.object(notification_center, "send_event_result", return_value=TelegramSendResult(
                ok=False, error="TelegramRateLimited", status_code=429, retry_after_seconds=2,
            )) as send,
        ):
            queued = publish_notification_thread(
                "strm-run:36:manual", NotificationEvent("STRM 完成"),
                topic=NotificationTopic.STRM, chat_id="100",
            )
            row = get_notification(queued.event_key)
            assert row is not None and row["status"] == "retry_wait" and not row["message_id"]
            now.return_value = "2026-12-26 00:00:20"
            settings["STRM_NOTIFY_ENABLED"] = False
            drain_telegram_notifications(event_key=queued.event_key)
            row = get_notification(queued.event_key)
            assert row is not None and row["status"] == "suppressed" and not row["message_id"]
            self.assertEqual(row["delivered_revision"], 0)
            settings["STRM_NOTIFY_ENABLED"] = True
            db.init_db(default_notification_chat_id="100")
            drain_telegram_notifications(event_key=queued.event_key)
        send.assert_called_once()

    def test_strm_category_off_keeps_existing_edit_but_prevents_new_message(self) -> None:
        for editable in (True, False):
            with self.subTest(editable=editable):
                settings = {"STRM_NOTIFY_ENABLED": True, "TG_NOTIFICATION_ENABLED": True}
                key = f"strm-run:{41 if editable else 42}:manual"
                result = (
                    TelegramSendResult(ok=True, message_id=21) if editable else
                    TelegramSendResult(ok=False, error="Bad Request: message can't be edited", status_code=400)
                )
                with (
                    patch("app.modules.telegram_notification_policy.config.get_bool", side_effect=settings.get),
                    patch.object(notification_center, "send_event_result", return_value=TelegramSendResult(
                        ok=True, message_id=21,
                    )) as send,
                    patch.object(notification_center, "edit_event_result", return_value=result) as edit,
                ):
                    sent = publish_notification_thread(
                        key, NotificationEvent("媒体库已排队"), topic=NotificationTopic.STRM, chat_id="100",
                    )
                    self.assertTrue(sent.delivered)
                    update = publish_notification_thread(
                        key, NotificationEvent("媒体库已完成"), topic=NotificationTopic.STRM, chat_id="100",
                        deliver_now=False,
                    )
                    settings["STRM_NOTIFY_ENABLED"] = False
                    drain_telegram_notifications(event_key=update.event_key)
                    completed = get_notification(update.event_key)
                    assert completed is not None
                    self.assertEqual(completed["status"], "sent" if editable else "suppressed")
                    self.assertEqual(completed["revision"], 2)
                    self.assertEqual(completed["delivered_revision"], 2 if editable else 1)
                    if editable:
                        self.assertEqual(completed["message_id"], 21)
                    settings["STRM_NOTIFY_ENABLED"] = True
                    drain_telegram_notifications(event_key=update.event_key)
                send.assert_called_once()
                self.assertEqual(edit.call_args.kwargs, {"chat_id": "100", "message_id": 21})
                edit.assert_called_once()

    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_retry_keeps_single_outbox_row(self, sender) -> None:
        sender.side_effect = [
            TelegramSendResult(ok=False, error="temporary", status_code=503),
            TelegramSendResult(ok=True, message_id=7),
        ]
        outcome = publish_notification_thread(
            "download:9", NotificationEvent("处理中"),
            topic=NotificationTopic.DOWNLOAD, chat_id="100",
            deliver_now=True,
        )
        self.assertTrue(outcome.accepted)
        self.assertTrue(outcome.queued)
        key = outcome.event_key
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE telegram_notification_outbox SET next_attempt_at=? WHERE event_key=?",
                (db.now(), key),
            )
        self.assertTrue(drain_telegram_notifications(event_key=key))
        row = get_notification(key)
        assert row is not None
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["message_id"], 7)

    def test_manual_confirmation_edit_recovery_delivers_the_previously_blocked_tail(self) -> None:
        from app.bot.agent_adapter import prepare_agent_continuation_delivery
        from app.repositories.telegram_notifications import (
            _MAX_ATTEMPTS,
            AGENT_DELIVERY_PREFIX_TERMINATED,
            get_agent_continuation_group,
            requeue_agent_confirmation_edit,
        )
        from tests.telegram_delivery_test_harness import offline_telegram_delivery

        plan_id = "multipart-confirmation"
        _, identity = self._effect_delivery(plan_id)
        route = {"chat_id": "100", "message_thread_id": 9}
        payload = prepare_agent_continuation_delivery(
            {"session_id": identity["session_id"], "turn_id": "long-receipt", "status": "success",
             "answer": "\n\n".join(f"条目 {index} " + "已归档" * 100 for index in range(29)),
             "effect_result": {"ok": True, "summary": "整理完成"}},
            owner=identity["owner"], session_id=identity["session_id"],
            lifecycle_id=identity["lifecycle_id"], delivery_route=route, delivery_id="foreground:long-receipt",
        )
        self.assertEqual(len(payload["parts"]), 3)
        payload["parts"][0].update(edit_message_id=91, confirmed_plan_id=plan_id, confirmed_approval_id=7)
        bot = Mock()
        bot.edit_message_text.side_effect = TimeoutError("edit interrupted")
        bot.send_message.side_effect = [SimpleNamespace(message_id=92), SimpleNamespace(message_id=93)]

        with offline_telegram_delivery(bot, chat_id=100, user_id=456):
            published = notification_center.publish_agent_continuation_parts(payload, wake=False)
            self.assertTrue(published.queued)
            started = datetime.now()
            for attempt in range(_MAX_ATTEMPTS):
                now = (started + timedelta(hours=attempt + 1)).strftime("%Y-%m-%d %H:%M:%S")
                with patch.object(db, "now", return_value=now):
                    self.assertFalse(drain_telegram_notifications(limit=1))
            first, *tail = get_agent_continuation_group(published.event_key)
            self.assertEqual((first["status"], first["attempts"]), ("failed", _MAX_ATTEMPTS))
            self.assertEqual([part["last_error"] for part in tail], [AGENT_DELIVERY_PREFIX_TERMINATED] * 2)
            bot.send_message.assert_not_called()

            self.assertTrue(requeue_agent_confirmation_edit(
                event_key=first["event_key"], owner=identity["owner"], session_id=identity["session_id"],
                lifecycle_id=identity["lifecycle_id"], plan_id=plan_id, route=route, message_id=91,
            ))
            bot.edit_message_text.side_effect = None
            bot.edit_message_text.return_value = SimpleNamespace(message_id=91)
            recovered = notification_center.deliver_agent_continuation_group(published.event_key)

            self.assertTrue(recovered.delivered)
            rows = get_agent_continuation_group(published.event_key)
            self.assertEqual([(row["status"], row["message_id"]) for row in rows], [("sent", n) for n in (91, 92, 93)])
            self.assertEqual([call.kwargs["text"] for call in bot.send_message.call_args_list],
                             [part["html"] for part in payload["parts"][1:]])
            self.assertEqual([call.kwargs["message_thread_id"] for call in bot.send_message.call_args_list], [9, 9])
            self.assertTrue(notification_center.deliver_agent_continuation_group(published.event_key).delivered)
            self.assertEqual(bot.edit_message_text.call_count, _MAX_ATTEMPTS + 1)
            self.assertEqual(bot.send_message.call_count, 2)

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_confirmation_thread_keeps_token_and_receives_downstream_result(
        self, sender, editor,
    ) -> None:
        from app.modules.organize_confirmations import publish_confirmation_event
        from app.modules.scheduler import _publish_linked_notification_threads

        sender.return_value = TelegramSendResult(ok=True, message_id=73)
        editor.return_value = TelegramSendResult(ok=True, message_id=73)
        token = "confirm-token"
        organize_confirmations_repo.create_organize_confirmation(
            token=token,
            fingerprint="fingerprint",
            chat_id="100",
            source_name="光鸭云盘",
            directory_path="/动漫",
            payload={"files": [{"file_id": "1"}]},
            expires_at="2099-01-01 00:00:00",
        )
        initial = NotificationEvent(
            "待确认",
            fields=(("媒体", "测试动画"),),
            actions=(NotificationAction("确认", f"orgc:{token}:0"),),
        )
        self.assertTrue(publish_confirmation_event(
            initial, chat_id="100", token=token,
        ))
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET status='completed' WHERE token=?",
                (token,),
            )

        accepted = _publish_linked_notification_threads(
            {"notification_threads": [{
                "topic": "confirmation",
                "thread_key": f"confirmation:{token}",
                "token": token,
                "chat_id": "100",
                "topic_enabled": True,
            }]},
            strm_status="完成",
            media_refresh="Jellyfin 完成",
        )

        self.assertTrue(accepted)
        sender.assert_called_once()
        editor.assert_called_once()
        final_event = editor.call_args.args[0]
        self.assertIn(("STRM 状态", "完成 ✅"), final_event.fields)
        self.assertIn(("媒体库刷新", "Jellyfin 完成 🎯"), final_event.fields)
        self.assertEqual(final_event.actions, ())

    def test_qb_path_mapping_failure_reports_partial_ingest(self) -> None:
        from app.modules.telegram_download_lifecycle import (
            build_download_lifecycle_event,
        )

        request_id, _ = download_requests_repo.create_download_request(
            "tg-qb-path-mapping-failure", "magnet", title="测试剧", chat_id="100",
        )
        reason = "qB 完成路径未匹配任何已启用的本地媒体来源"
        download_requests_repo.update_download_request(
            request_id,
            status="completed",
            qb_status="completed",
            local_import_status="failed",
            local_import_error=reason,
        )

        event = build_download_lifecycle_event(download_requests_repo.get_download_request(request_id))

        self.assertEqual(event.title, "⚠️ 下载入库部分完成")
        self.assertIn(("下载", "qB 完成"), event.fields)
        self.assertIn(("本地整理", "失败"), event.fields)
        self.assertEqual(event.footer, reason)

    def test_download_without_archive_evidence_never_claims_ingest_completed(self) -> None:
        from app.modules.telegram_download_lifecycle import (
            build_download_lifecycle_event,
        )

        cases = (
            ({"status": "completed", "qb_status": "completed"}, "✅ 下载完成", "downloaded"),
            ({"status": "completed", "gy_status": "completed", "organize_status": "starting"}, "⏳ 下载与入库处理中", "processing"),
            ({"status": "completed", "qb_status": "completed", "local_import_status": "planned"}, "⏳ 下载与入库处理中", "processing"),
            ({"status": "submitting", "qb_status": "completed", "gy_status": "submitting", "local_import_status": "completed"}, "⏳ 下载与入库处理中", "processing"),
        )
        for index, (fields, title, state) in enumerate(cases):
            with self.subTest(fields=fields):
                request_id, _ = download_requests_repo.create_download_request(f"tg-archive-evidence-{index}", "magnet", title="任务", chat_id="100")
                download_requests_repo.update_download_request(request_id, **fields)
                event = build_download_lifecycle_event(download_requests_repo.get_download_request(request_id), probe_progress={})
                self.assertEqual(event.title, title)
                self.assertEqual(event.state, state)
                if fields.get("organize_status") == "starting":
                    self.assertIn(("光鸭整理", "启动中"), event.fields)

    def test_local_archive_reference_uses_exact_integer_identity(self) -> None:
        from app.modules.telegram_download_lifecycle import (
            build_download_lifecycle_event,
        )

        task_id = 2**53 + 1
        with patch.object(local_media_repo, "get_local_media_task", return_value=None) as lookup:
            event = build_download_lifecycle_event({
                "id": 0, "status": "completed", "local_import_status": "completed",
                "local_import_target": f"local-media-task:{task_id}",
            }, probe_progress={})
        lookup.assert_called_once_with(task_id)
        self.assertEqual(dict(event.fields)["本地整理"], "完成")

    def test_manual_attention_keeps_action_priority_when_probe_fails(self) -> None:
        from app.modules.telegram_download_lifecycle import publish_download_lifecycle

        request_id, _ = download_requests_repo.create_download_request("tg-probe-attention", "magnet", title="任务", chat_id="100")
        download_requests_repo.update_download_request(request_id, status="completed", qb_status="completed", local_import_status="requires_manual")
        with patch("app.modules.telegram_download_lifecycle._load_probe_progress", return_value={"total": 1, "failed": 1}), patch(
            "app.modules.telegram_download_lifecycle.publish_notification_thread"
        ) as publish:
            publish_download_lifecycle(request_id, deliver_now=False)
        self.assertEqual(publish.call_args.kwargs["importance"], NotificationImportance.ACTION)
        self.assertEqual(publish.call_args.args[1].state, "attention")

    def test_skipped_local_import_does_not_claim_ingest_completed(self) -> None:
        from app.modules.telegram_download_lifecycle import (
            build_download_lifecycle_event,
        )

        request_id, _ = download_requests_repo.create_download_request(
            "tg-skipped-local-import", "magnet", title="测试剧", chat_id="100",
        )
        reason = "未命中可整理的本地媒体内容"
        download_requests_repo.update_download_request(
            request_id,
            status="completed",
            qb_status="completed",
            local_import_status="skipped",
            local_import_error=reason,
        )

        event = build_download_lifecycle_event(download_requests_repo.get_download_request(request_id))

        self.assertEqual(event.title, "✅ 下载完成（自动入库已跳过）")
        self.assertIn(("下载", "qB 完成"), event.fields)
        self.assertIn(("本地整理", "已跳过"), event.fields)
        self.assertEqual(event.footer, reason)

    def test_download_skipped_strm_projects_persisted_reason_and_only_no_change_renames_title(self) -> None:
        from app.modules.telegram_download_lifecycle import build_download_lifecycle_event

        request_id, _ = download_requests_repo.create_download_request(
            "tg-strm-skipped-reason", "magnet", title="测试剧", chat_id="100",
        )
        cases = (
            ("skipped", "无变更", "completed", "✅ 下载与整理完成", "已跳过（无变更）"),
            ("skipped", "整理未产生需要同步的媒体变更", "completed", "✅ 下载与整理完成", "已跳过（无变更）"),
            ("skipped", "未启用", "completed", "✅ 下载与入库完成", "已跳过（未启用）"),
            ("skipped", "", "completed", "✅ 下载与入库完成", "已跳过"),
            ("completed", "无变更", "completed", "✅ 下载与入库完成", "完成"),
            ("skipped", "无变更", "failed", "⚠️ 下载入库部分完成", "已跳过（无变更）"),
        )
        for strm_status, reason, organize_status, title, label in cases:
            with self.subTest(strm_status=strm_status, reason=reason, organize_status=organize_status):
                download_requests_repo.update_download_request(
                    request_id, status="completed", gy_status="completed",
                    organize_status=organize_status, strm_status=strm_status, strm_error=reason,
                    organize_error="整理失败" if organize_status == "failed" else "",
                )
                event = build_download_lifecycle_event(
                    download_requests_repo.get_download_request(request_id), probe_progress={},
                )
                self.assertEqual(event.title, title)
                self.assertEqual(dict(event.fields)["STRM"], label)
                self.assertEqual(dict(event.fields)["下载"], "光鸭 完成")
                if organize_status == "failed":
                    self.assertEqual(event.footer, "整理失败")

    def test_download_no_change_uses_current_organize_source_facts(self) -> None:
        from app.modules.organize_results import build_organize_result
        from app.modules.telegram_download_lifecycle import build_download_lifecycle_event

        request_id, _ = download_requests_repo.create_download_request(
            "tg-strm-skipped-source-facts", "magnet", title="测试剧", chat_id="100",
        )
        task_id = "organize-download-sources"
        run_id = db.add_task_run("guangya_organize", "download")
        result = build_organize_result(
            {"duplicate_recycled": 3, "moved": 2}, status="completed", task_id=task_id,
            source_results=[
                {"id": "recycled", "stats": {"moved": 0, "duplicate_recycled": 2}},
                {"id": "empty", "stats": {"moved": 0}},
                {"id": "moved", "stats": {"moved": 1}},
                {"id": "mixed", "stats": {"moved": 1, "duplicate_recycled": 1}},
            ],
        )
        db.finish_task_run(run_id, "success", result=json.dumps(result))
        run = db.get_task_run(run_id)
        assert run is not None
        finished_at = run["finished_at"]
        reorganized_at = (datetime.fromisoformat(finished_at) + timedelta(seconds=1)).isoformat(sep=" ")
        organized_title = "✅ 下载与整理完成"
        imported_title = "✅ 下载与入库完成"
        cases = (
            ("recycled", task_id, finished_at, organized_title, "完成（本轮该来源回收 2 项同版本媒体，保留已有版本）"),
            ("empty", task_id, finished_at, organized_title, "完成"),
            ("unrelated", task_id, finished_at, organized_title, "完成"),
            ("recycled", task_id, reorganized_at, organized_title, "完成"),
            ("recycled", "other-task", finished_at, organized_title, "完成"),
            ("moved", task_id, finished_at, imported_title, "完成"),
            ("mixed", task_id, finished_at, imported_title, "完成（本轮该来源回收 1 项同版本媒体，保留已有版本）"),
        )
        for source, organizer_task, request_finished_at, title, archive in cases:
            with self.subTest(source=source, task=organizer_task, finished_at=request_finished_at):
                download_requests_repo.update_download_request(
                    request_id, status="completed", gy_status="completed", gy_target_dir=source,
                    organize_started=1, organize_status="completed", organize_task_id=organizer_task,
                    organize_run_id=run_id, organize_finished_at=request_finished_at,
                    strm_status="skipped", strm_error="无变更",
                )
                event = build_download_lifecycle_event(
                    download_requests_repo.get_download_request(request_id), probe_progress={},
                )
                self.assertEqual(event.title, title)
                self.assertIn(("光鸭整理", archive), event.fields)
                self.assertIn(("STRM", "已跳过（无变更）"), event.fields)

    @patch("app.modules.telegram_notification_center.edit_event_result")
    @patch("app.modules.telegram_notification_center.send_event_result")
    def test_download_pipeline_collapses_into_one_message(self, sender, editor) -> None:
        from app.modules.agent_download_verification_notifications import dump_download_verification_payload
        from app.modules.telegram_download_lifecycle import publish_download_lifecycle

        sender.return_value = TelegramSendResult(ok=True, message_id=99)
        editor.return_value = TelegramSendResult(ok=True, message_id=99)
        request_id, _ = download_requests_repo.create_download_request(
            "tg-lifecycle", "magnet", title="测试剧", chat_id="100", origin="agent",
        )
        download_requests_repo.update_download_request(
            request_id, targets="qb", status="completed", qb_status="completed",
            organize_status="running", strm_status="pending",
        )
        first = publish_download_lifecycle(request_id, stats={
            "media_items": [{
                "title": "测试剧", "year": "2026", "media_type": "tv",
                "season": 1, "episode": 3,
            }],
        })
        download_requests_repo.update_download_request(
            request_id, organize_status="completed", strm_status="completed",
        )
        self.assertEqual(agent_download_verification_repo.enqueue_agent_download_verification(request_id, targets=[{'title': '测试剧', 'tmdb_id': '123', 'season': 1, 'episode': 3, 'as_of': '2026-10-26'}], owner='tg:v1:100\x1f456', chat_id='100'), "queued")
        job = agent_download_verification_repo.claim_due_agent_download_verification()
        assert job is not None
        self.assertTrue(agent_download_verification_repo.finish_agent_download_verification(
            request_id, status="visible", result="visible", attempts=1, next_check_at=db.now(),
            expected_lease_generation=job["lease_generation"],
            payload_json=dump_download_verification_payload(targets=[{'title': '测试剧', 'season': 1, 'episode': 3, 'result': 'visible'}], status='visible', result='visible', attempts=1), targets=[{**target, "result": 'visible'} for target in job["targets"]]))
        second = publish_download_lifecycle(
            request_id, media_refresh="Jellyfin 已刷新",
        )
        self.assertTrue(first.delivered)
        self.assertTrue(second.delivered)
        sender.assert_called_once()
        editor.assert_called_once()
        final_event = editor.call_args.args[0]
        self.assertIn("下载与入库完成", final_event.title)
        self.assertIn(("媒体库", "Jellyfin 已刷新"), final_event.fields)
        self.assertIn(("入库复核", "目标剧集已在媒体库中可见"), final_event.fields)
        self.assertTrue(any("S01E03" in line for line in final_event.lines))
        self.assertEqual(render_event(final_event).splitlines().count("---"), 1)

        snapshot = get_notification_thread_snapshot("download:" + str(request_id), topic="download", chat_id="100")
        assert snapshot is not None
        self.assertTrue(publish_download_lifecycle(request_id).delivered)
        self.assertEqual(get_notification_thread_snapshot(
            "download:" + str(request_id), topic="download", chat_id="100",
        ), snapshot)
        editor.assert_called_once()


class DownloadVerificationProjectionTests(IsolatedDatabaseTestCase):
    """真实复核队列/通知 outbox；只替换外部查询和 Telegram 发送。"""

    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM agent_download_verification_notification_outbox")
            conn.execute("DELETE FROM agent_download_verifications")
            conn.execute("DELETE FROM telegram_notification_outbox")
            conn.execute("DELETE FROM download_requests")
        for target in ("socket.socket.connect", "socket.socket.connect_ex", "socket.create_connection"):
            self.enterContext(patch(target, side_effect=AssertionError("R07 forbids network")))
        self.enterContext(patch("app.modules.telegram_notification_policy.notifications_enabled", return_value=True))
        self.enterContext(patch("app.modules.telegram_notification_policy.notification_level", return_value="standard"))
        self.enterContext(patch.object(notification_center, "notification_target_chat_id", return_value="100"))
        self.enterContext(patch.object(notification_center, "wake_telegram_notification_dispatcher"))
        self.enterContext(patch.object(notification_center, "_dispatch_stop", threading.Event()))
        self.sender = self.enterContext(patch.object(
            notification_center, "send_event_result", return_value=TelegramSendResult(True, message_id=701),
        ))
        self.editor = self.enterContext(patch.object(
            notification_center, "edit_event_result", return_value=TelegramSendResult(True, message_id=701),
        ))
        for module in ("agent_download_verification_scheduler", "agent_download_verification_notifications"):
            self.enterContext(patch(
                f"app.modules.{module}.telegram_owner_route_is_currently_authorized", return_value=True,
            ))

    def _request(self, key: str) -> int:
        request_id, _ = download_requests_repo.create_download_request(
            key, "magnet", title="测试剧 S01E03", chat_id="100", origin="agent",
        )
        download_requests_repo.update_download_request(
            request_id, targets="qb", status="completed", qb_status="completed",
            local_import_status="completed", strm_status="completed",
            notification_event_status="completed", notification_delivery_status="retry_wait",
            notification_next_retry_at="2000-01-01 00:00:00",
        )
        return request_id

    def _verify(self, request_id: int, *, visible: bool) -> None:
        from app.agent.models import ToolResult
        from app.modules.agent_download_verification_scheduler import DownloadLibraryVerificationScheduler

        self.assertEqual(agent_download_verification_repo.enqueue_agent_download_verification(request_id, targets=[{'title': '测试剧', 'tmdb_id': '123', 'season': 1, 'episode': 3, 'as_of': '2026-10-26'}], owner='tg:v1:100\x1f456', chat_id='100'), "queued")
        current = datetime.now() + timedelta(seconds=1)
        result = ToolResult(True, "up_to_date" if visible else "updates_available", "isolated audit", data={
            "missing_count": 0 if visible else 1,
            "missing_sample": [] if visible else [{"season": 1, "episode": 3}],
            "missing_sample_truncated": False,
            "episodes": [{"season": 1, "episode": 3, "aired": True, "local": visible}],
        })
        scheduler = DownloadLibraryVerificationScheduler(
            audit_executor=lambda _arguments: (result, 1), max_attempts=1, clock=lambda: current,
        )
        # 真实入口先等待一个完整 tracker 周期，再查询媒体库并发布终态。
        self.assertEqual(scheduler.run_once(), 1)
        current += timedelta(seconds=31)
        self.assertEqual(scheduler.run_once(), 1)
        row = agent_download_verification_repo.get_agent_download_verification(request_id)
        assert row is not None
        self.assertEqual(row["status"], "visible" if visible else "attention")
        queued = agent_download_verification_repo.list_agent_download_verification_notifications()
        self.assertEqual(queued[-1]["status"], "sent")

    def _snapshot(self, request_id: int):
        snapshot = get_notification_thread_snapshot(
            f"download:{request_id}", topic=NotificationTopic.DOWNLOAD, chat_id="100",
        )
        assert snapshot is not None
        row = get_notification(notification_thread_event_key(
            f"download:{request_id}", topic=NotificationTopic.DOWNLOAD, chat_id="100",
        ))
        assert row is not None
        self.assertEqual(row["revision"], row["delivered_revision"])
        return snapshot

    def test_r07_terminal_verification_survives_plain_strm_and_tracker_retries(self) -> None:
        from app.modules.download_tracker import DownloadTracker
        from app.modules.scheduler import _publish_linked_notification_threads
        from app.modules.telegram_download_lifecycle import publish_download_lifecycle

        for visible in (False, True):
            with self.subTest(visible=visible):
                request_id = self._request(f"r07-late-producers-{visible}")
                self._verify(request_id, visible=visible)
                before = self._snapshot(request_id)
                expected_state = "completed" if visible else "attention"
                expected_result = dict(before.event.fields)["入库复核"]
                self.assertEqual(before.event.state, expected_state)

                self.assertTrue(publish_download_lifecycle(request_id).delivered)
                plain = self._snapshot(request_id)
                self.assertEqual(plain.event.state, expected_state)
                self.assertEqual(dict(plain.event.fields).get("入库复核"), expected_result)

                self.assertTrue(_publish_linked_notification_threads(
                    {"download_request_ids": [request_id]}, strm_status="完成", media_refresh="Jellyfin 已排队",
                ))
                linked = self._snapshot(request_id)
                self.assertEqual(linked.event.state, expected_state)
                self.assertEqual(dict(linked.event.fields).get("入库复核"), expected_result)
                self.assertEqual(dict(linked.event.fields)["媒体库"], "Jellyfin 已排队")

                # 真实 tracker.run_once 自行筛出已完成但通知待重试的请求并领取/ACK。
                tracker = DownloadTracker()
                with patch.object(tracker, "_qb_tasks", return_value=(False, [])), patch.object(
                    tracker, "_run_staging_reconciliation_if_due", return_value=0,
                ), patch.object(tracker, "_run_torrent_data_cleanup_if_due", return_value=0):
                    self.assertEqual(tracker.run_once(), 1)
                retried = self._snapshot(request_id)
                self.assertEqual(retried.event.state, expected_state)
                self.assertEqual(dict(retried.event.fields).get("入库复核"), expected_result)
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual(row["notification_delivery_status"], "sent")
                durable = agent_download_verification_repo.get_agent_download_verification(request_id)
                assert durable is not None
                self.assertEqual(durable["status"], "visible" if visible else "attention")

    def test_r07_latest_persisted_generation_replaces_old_message_and_payload(self) -> None:
        from app.modules.agent_download_verification_notifications import (
            dump_download_verification_payload,
        )
        from app.modules.agent_download_verification_scheduler import DownloadLibraryVerificationScheduler
        from app.modules.telegram_download_lifecycle import publish_download_lifecycle

        request_id = self._request("r07-new-generation")
        self._verify(request_id, visible=False)
        old = agent_download_verification_repo.get_agent_download_verification(request_id)
        assert old is not None
        old_generation = old["lease_generation"]
        self.assertEqual(self._snapshot(request_id).event.state, "attention")

        for status, result, label, expected_state in (
            ("visible", "visible", "目标剧集已在媒体库中可见", "completed"),
            ("attention", "missing", "目标剧集仍未在媒体库中出现", "attention"),
        ):
            with self.subTest(new_status=status):
                # 夹具重新准入复核；之后使用生产领取/结算，不伪造新租约。
                with db.get_conn() as conn:
                    conn.execute(
                        "UPDATE agent_download_verifications SET status='retry_wait',next_check_at=? WHERE request_id=?",
                        (db.now(), request_id),
                    )
                self.assertTrue(publish_download_lifecycle(request_id).delivered)
                waiting = self._snapshot(request_id).event
                self.assertEqual(waiting.state, "processing")
                self.assertEqual(dict(waiting.fields)["入库复核"], "等待复核重试")

                job = agent_download_verification_repo.claim_due_agent_download_verification()
                assert job is not None
                self.assertGreater(job["lease_generation"], old_generation)
                old_generation = job["lease_generation"]
                self.assertTrue(publish_download_lifecycle(request_id).delivered)
                running = self._snapshot(request_id).event
                self.assertEqual(running.state, "processing")
                self.assertEqual(dict(running.fields)["入库复核"], "复核中")
                self.assertTrue(agent_download_verification_repo.finish_agent_download_verification(
                    request_id, status=status, result=result, attempts=2, next_check_at=db.now(),
                    expected_lease_generation=job["lease_generation"],
                    payload_json=dump_download_verification_payload(targets=[{'title': '测试剧', 'season': 1, 'episode': 3, 'result': result}], status=status, result=result, attempts=2), targets=[{**target, "result": result} for target in job["targets"]]))
                self.assertTrue(publish_download_lifecycle(request_id).delivered)
                current = self._snapshot(request_id)
                self.assertEqual(current.event.state, expected_state)
                self.assertEqual(dict(current.event.fields)["入库复核"], label)

                # 夹具重新排入旧代 outbox 载荷；真实消费仍须读取当前复核事实。
                stale_payload = dump_download_verification_payload(targets=[{'title': '测试剧', 'season': 1, 'episode': 3, 'result': 'missing' if status == 'visible' else 'visible'}], status='attention' if status == 'visible' else 'visible', result='missing' if status == 'visible' else 'visible', attempts=1)
                with db.get_conn() as conn:
                    conn.execute(
                        "UPDATE agent_download_verification_notification_outbox "
                        "SET status='retry_wait',payload_json=?,next_attempt_at=? WHERE request_id=?",
                        (stale_payload, db.now(), request_id),
                    )
                self.assertEqual(DownloadLibraryVerificationScheduler().dispatch_notification_once(), 1)
                latest = self._snapshot(request_id)
                self.assertEqual(latest.event.state, expected_state)
                self.assertEqual(dict(latest.event.fields)["入库复核"], label)

    def test_r07_without_verification_keeps_existing_download_projection(self) -> None:
        from app.modules.telegram_download_lifecycle import publish_download_lifecycle

        request_id = self._request("r07-no-verification")
        self.assertTrue(publish_download_lifecycle(request_id).delivered)
        completed = self._snapshot(request_id)
        self.assertEqual(completed.event.state, "completed")
        self.assertEqual(completed.event.title, "✅ 下载与入库完成")
        self.assertNotIn("入库复核", dict(completed.event.fields))
        download_requests_repo.update_download_request(request_id, local_import_status="", strm_status="")
        self.assertTrue(publish_download_lifecycle(request_id).delivered)
        downloaded = self._snapshot(request_id)
        self.assertEqual(downloaded.event.state, "downloaded")
        self.assertNotIn("入库复核", dict(downloaded.event.fields))


class TelegramNotificationSettingsTests(unittest.TestCase):
    @staticmethod
    def _request():
        return SimpleNamespace(
            session=authenticated_session(),
            app=SimpleNamespace(state=SimpleNamespace(
                background_services_enabled=False,
                media_proxy_manager=None,
            )),
        )

    def test_settings_expose_stable_global_switch_and_level_control(self) -> None:
        template = Path("app/templates/settings.html").read_text(encoding="utf-8")
        script = Path("app/static/js/settings.js").read_text(encoding="utf-8")
        self.assertEqual(template.count('data-key="TG_NOTIFICATION_ENABLED"'), 1)
        self.assertEqual(template.count('data-key="TG_NOTIFICATION_LEVEL"'), 1)
        for value in ("essential", "standard", "detailed"):
            self.assertIn(f'<option value="{value}"', template)
        from app.routes.api import _UI_DEFAULTS

        # 未配置时由 /api/config 回填后端默认值，前端不再自带副本。
        self.assertEqual((_UI_DEFAULTS["TG_NOTIFICATION_ENABLED"], _UI_DEFAULTS["TG_NOTIFICATION_LEVEL"]), ("1", "standard"))
        self.assertNotIn("configDefaults", script)

    def test_config_api_normalizes_switch_and_rejects_unknown_level(self) -> None:
        with patch(
            "app.routes.api.config.get", side_effect=preserve_web_auth_config(lambda _key, default="": default),
        ), patch("app.routes.api.config.set_and_save") as persist, patch(
            "app.services.clear_dashboard_cache"
        ):
            response = save_config(cast(Request, self._request()), {
                "TG_NOTIFICATION_ENABLED": "true",
                "TG_NOTIFICATION_LEVEL": "DETAILED",
            })
        self.assertEqual(response, {"success": True})
        persist.assert_called_once_with({
            "TG_NOTIFICATION_ENABLED": "1",
            "TG_NOTIFICATION_LEVEL": "detailed",
        })

        with patch("app.routes.api.config.set_and_save") as rejected:
            response = save_config(
                cast(Request, self._request()), {"TG_NOTIFICATION_LEVEL": "verbose"}
            )
        assert isinstance(response, JSONResponse)
        self.assertEqual(response.status_code, 400)
        rejected.assert_not_called()


if __name__ == "__main__":
    unittest.main()
