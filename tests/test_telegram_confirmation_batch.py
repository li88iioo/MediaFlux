"""TG 批次使用真实公共服务、隔离 SQLite 和通知 outbox；不连接 TG/云盘。"""
from __future__ import annotations

import json
import hashlib
from dataclasses import replace
from datetime import datetime, timedelta
from sqlite3 import Row
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from requests import ReadTimeout

from app import database as db, notifier
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import telegram_notifications as notification_repo
from app.bot import handlers
from app.modules import organize_confirmation_batches as service
from app.modules import organize_confirmations as confirmations
from app.modules import telegram_confirmation_batch as batch
from app.modules import telegram_notification_center as notifications
from app.modules.organize import Organizer, OrganizeRules
from app.modules.telegram_notification_policy import NotificationTopic
from app.notifier import NotificationEvent, TelegramSendResult, render_event
from tests.support import FakeTelegramBot, IsolatedDatabaseTestCase, fake_telebot_types
from app.agent import feature_gate


class TelegramConfirmationBatchTests(IsolatedDatabaseTestCase):
    def setUp(self):
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_confirmation_delivery_outbox")
            conn.execute("DELETE FROM organize_confirmations")
            conn.execute("DELETE FROM telegram_notification_outbox")
        was_stopped = notifications._dispatch_stop.is_set()
        notifications._dispatch_stop.clear()
        self.addCleanup(notifications._dispatch_stop.set if was_stopped else notifications._dispatch_stop.clear)
        self.review_enabled = self.agent_enabled = self.enterContext(
            patch.object(feature_gate, "recognition_review_enabled", return_value=False))
        self.enterContext(patch.object(confirmations, "wake_recognition_review_dispatcher", return_value=False))
        self.enterContext(patch.object(confirmations, "wake_confirmation_dispatcher", return_value=False))
        self.dispatch = self.enterContext(patch.object(confirmations, "_dispatch_next_queued_confirmation", return_value={"idle": True}))
        self.enterContext(patch.object(notifications, "wake_telegram_notification_dispatcher"))
        self.enterContext(patch.object(notifications, "allows_notification", return_value=True))
        self.sent = self.enterContext(patch.object(notifications, "send_event_result", return_value=TelegramSendResult(True, message_id=77)))
        self.edited = self.enterContext(patch.object(notifications, "edit_event_result", return_value=TelegramSendResult(True, message_id=77)))
        self.rules = OrganizeRules.from_config().for_source("source")
        self.batch_id = "a" * 32

    def _group(self, index: int) -> dict:
        return {
            "_confirmation_batch": self.batch_id, "identity": f"媒体 {index}",
            "source_name": "隔离下载", "source_dir_id": "source",
            "directory": f"目录 {index}", "source_parent_id": f"parent-{index}",
            "reason": "需要人工核对候选", "files": [{
                "file_id": f"video-{index}", "parent_id": f"parent-{index}",
                "name": f"Show.{index}.S01E01.mkv", "size": 100,
                "season": 1, "episode": 1,
            }],
            "candidates": [{
                "tmdb_id": str(100 + index * 2 + candidate), "provider": "tmdb",
                "title": f"候选 {index}-{candidate}", "year": "2026", "media_type": "tv",
            } for candidate in range(2)],
        }

    def _create(self, count=2, *, start=0, chat_id="100") -> list[str]:
        return [confirmations.create_confirmation_actions(
            self._group(index), self.rules, chat_id=chat_id,
        )[0].callback_data.split(":")[1] for index in range(start, start + count)]

    def _confirmation(self, token: str) -> Row:
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None, f"确认记录不存在：{token}"
        return row

    def _review(self, token: str, *, index=0, status="approved") -> None:
        organize_confirmations_repo.update_organize_confirmation(
            token, review_status=status,
            review_result_json=json.dumps({
                "candidate_index": index, "summary": "核对季集后建议选择", "confidence": 0.92,
            }, ensure_ascii=False),
        )

    def _snapshot(self, *, chat_id="100"):
        snapshot = notifications.get_notification_thread_snapshot(
            f"confirmation-batch:{self.batch_id}", topic=NotificationTopic.CONFIRMATION,
            chat_id=chat_id,
        )
        assert snapshot is not None
        return snapshot

    def _action(self, label: str) -> str:
        for action in self._snapshot().event.actions:
            assert isinstance(action.label, str)
            if action.label.startswith(label):
                return action.callback_data
        raise AssertionError(f"未找到按钮：{label}")

    def _callback(self, data: str, *, chat_id="100", message_id=77) -> str:
        return batch.handle_batch_callback(data, chat_id=chat_id, message_id=message_id)

    def _deliver_batch_without_receipt(self):
        sender = SimpleNamespace(id=900)
        bot = Mock()
        bot.get_me.return_value = sender
        message = SimpleNamespace(chat=SimpleNamespace(id=100), message_id=77, from_user=sender)

        def accepted_then_lost(chat_id, text, *, reply_markup):
            self.assertEqual(chat_id, "100")
            message.text = text
            message.reply_markup = reply_markup
            raise ReadTimeout("Telegram accepted the summary but lost the response")

        def edit(text, chat_id, message_id, *, reply_markup):
            self.assertEqual((chat_id, message_id), ("100", 77))
            message.text = text
            message.reply_markup = reply_markup
            return message

        bot.send_message.side_effect = accepted_then_lost
        bot.edit_message_text.side_effect = edit
        self.enterContext(patch.object(notifier, "get_bot", return_value=bot))
        self.sent.side_effect = notifier.send_event_result
        self.edited.side_effect = notifier.edit_event_result
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        self.assertEqual((self._snapshot().status, self._snapshot().message_id), ("outcome_unknown", 0))
        return bot, message

    def _press(self, bot, message, data):
        handlers._handle_organize_batch_callback(bot, SimpleNamespace(
            id="callback", data=data, from_user=SimpleNamespace(id=100), message=message,
        ))
        return bot.answer_callback_query.call_args.args[1]

    def test_lost_first_receipt_refreshes_original_batch_without_replaying_approval(self):
        first, second = self._create()
        self._review(first)
        bot, message = self._deliver_batch_without_receipt()
        approval = self._action("确认全部已核验建议")
        refresh = self._action("刷新摘要")
        details = self._action("查看")
        event_key = notifications.notification_thread_event_key(
            f"confirmation-batch:{self.batch_id}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
        )
        before = [dict(self._confirmation(token)) for token in (first, second)]

        for data in (approval, details):
            self.assertIn("刷新摘要", self._press(bot, message, data))
        notification_repo.recover_notifications()
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        self.assertFalse(notifications.drain_telegram_notifications(event_key=event_key))
        bot.send_message.assert_called_once()
        bot.edit_message_text.assert_not_called()

        edit = bot.edit_message_text.side_effect

        def click_while_editing(*args, **kwargs):
            self.assertIn("刷新摘要", self._press(bot, message, approval))
            self.assertIn("刷新摘要", self._press(bot, message, refresh))
            bot.edit_message_text.assert_called_once()
            self.assertEqual(before, [dict(self._confirmation(token)) for token in (first, second)])
            return edit(*args, **kwargs)

        with patch.object(service, "submit_choices", wraps=service.submit_choices) as submit:
            bot.edit_message_text.side_effect = click_while_editing
            self.assertIn("摘要已恢复", self._press(bot, message, refresh))
            bot.edit_message_text.assert_called_once()
            bot.edit_message_text.side_effect = edit
            self.assertEqual((self._snapshot().status, self._snapshot().message_id), ("sent", 77))
            self.assertEqual(before, [dict(self._confirmation(token)) for token in (first, second)])
            self.assertIn("请查看后重新确认", self._press(bot, message, approval))
            submit.assert_not_called()
            new_approval = self._action("确认全部已核验建议")
            self.assertNotEqual(new_approval, approval)
            self.assertIn("已接纳 1 组", self._press(bot, message, new_approval))
            submit.assert_called_once()

        self.assertEqual((self._confirmation(first)["status"], self._confirmation(second)["status"]),
                         ("queued", "pending"))
        bot.send_message.assert_called_once()
        self.assertTrue(all(call.args[1:] == ("100", 77) for call in bot.edit_message_text.call_args_list))

    def test_unknown_batch_refresh_requires_the_original_button_message_and_route(self):
        self._create()
        bot, message = self._deliver_batch_without_receipt()
        refresh = self._action("刷新摘要")
        before = self._snapshot()
        for changes in (
            {"chat": SimpleNamespace(id=200)}, {"message_thread_id": 9},
            {"forward_origin": object()}, {"from_user": SimpleNamespace(id=901)},
            {"reply_markup": None}, {"message_thread_id": 0},
        ):
            with self.subTest(changes=changes):
                self._press(bot, SimpleNamespace(**(vars(message) | changes)), refresh)
                self.assertEqual(before, self._snapshot())
                bot.edit_message_text.assert_not_called()
        self.assertTrue(notifications.publish_notification_thread(
            "another-message", NotificationEvent("其他通知"), topic=NotificationTopic.CONFIRMATION,
            chat_id="100", preferred_message_id=88, deliver_now=False,
        ))
        self._press(bot, SimpleNamespace(**(vars(message) | {"message_id": 88})), refresh)
        self.assertEqual(before, self._snapshot())
        bot.edit_message_text.assert_not_called()
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", message_id=88, deliver_now=True))
        self.assertEqual(before, self._snapshot())
        bot.send_message.assert_called_once()

    def test_unknown_batch_recovery_read_timeout_retries_the_updated_summary_in_place(self):
        first, _second = self._create()
        bot, message = self._deliver_batch_without_receipt()
        refresh = self._action("刷新摘要")
        organize_confirmations_repo.update_organize_confirmation(first, status="completed")
        edit = bot.edit_message_text.side_effect

        def edited_then_lost(*args, **kwargs):
            edit(*args, **kwargs)
            raise ReadTimeout("Telegram applied the edit but lost the response")

        bot.edit_message_text.side_effect = edited_then_lost
        self.assertIn("刷新摘要", self._press(bot, message, refresh))
        recovering = self._snapshot()
        self.assertEqual((recovering.status, recovering.message_id, recovering.delivered_revision), ("retry_wait", 77, 0))
        self.assertIn("待确认 1 · 整理完成 1", message.text)

        bot.edit_message_text.side_effect = edit
        after_retry = (datetime.now() + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        with patch.object(db, "now", return_value=after_retry):
            notification_repo.recover_notifications()
            self.assertTrue(notifications.drain_telegram_notifications(limit=1))
        self.assertTrue(self._snapshot().current_revision_delivered)
        self.assertEqual(self._snapshot().message_id, 77)
        self.assertEqual(bot.edit_message_text.call_count, 2)
        bot.send_message.assert_called_once()

    def test_unknown_batch_manual_refresh_never_falls_back_to_sending(self):
        self._create()
        bot, message = self._deliver_batch_without_receipt()
        refresh = self._action("刷新摘要")

        class CannotEdit(Exception):
            result_json = {"error_code": 400, "description": "Bad Request: message to edit not found"}

        bot.edit_message_text.side_effect = CannotEdit
        self.assertIn("Web", self._press(bot, message, refresh))
        self.assertEqual(self._snapshot().message_id, 77)
        notification_repo.recover_notifications()
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        bot.send_message.assert_called_once()
        self.assertGreaterEqual(bot.edit_message_text.call_count, 1)

    def test_hundred_groups_persist_before_one_summary_without_agent_or_default_choice(self):
        groups = [self._group(index) for index in range(100)]
        with patch.object(service, "list_confirmations", wraps=service.list_confirmations) as listing, patch.object(
            confirmations, "publish_confirmation_event",
        ) as single_publish, patch.object(organize_confirmations_repo, "activate_organize_confirmation_reviews") as activation:
            self.assertTrue(Organizer._deliver_task_confirmation_groups(
                groups, self.rules, chat_id="100", organize_task_id="task-100",
            ))
        single_publish.assert_not_called()
        activation.assert_not_called()
        listing.assert_called_once()
        self.assertEqual(listing.call_args.kwargs["page_size"], 1000)
        self.assertEqual(listing.call_args.kwargs["status"], "all")
        with db.get_conn() as conn:
            rows = conn.execute("SELECT * FROM organize_confirmations").fetchall()
            threads = conn.execute("SELECT * FROM telegram_notification_outbox").fetchall()
        self.assertEqual(len(rows), 100)
        self.assertEqual(len(threads), 1)
        payloads = [json.loads(row["payload_json"]) for row in rows]
        ids = {payload["_confirmation_batch"] for payload in payloads}
        self.assertEqual(len(ids), 1)
        self.assertRegex(next(iter(ids)), r"^[0-9a-f]{16,32}$")
        self.assertTrue(all(payload["review_only"] for payload in payloads))
        self.assertTrue(all(row["status"] == "pending" and row["selected_index"] is None for row in rows))
        self.assertTrue(all(row["review_status"] == "" for row in rows))
        self.assertEqual(threads[0]["thread_key"], f"confirmation-batch:{next(iter(ids))}")
        self.assertEqual(self.sent.call_count, 1)
        self.assertNotIn("STRM 状态", dict(self.sent.call_args.args[0].fields))
        self.edited.assert_not_called()
        self.assertTrue(all(len(action.callback_data.encode()) <= 64 for action in self.sent.call_args.args[0].actions))

    def test_agent_reviews_activate_only_after_all_groups_and_summary_are_persisted(self):
        self.review_enabled.return_value = True
        activate = organize_confirmations_repo.activate_organize_confirmation_reviews

        def activate_after_publish(tokens):
            with db.get_conn() as conn:
                rows = conn.execute("SELECT token,review_status FROM organize_confirmations").fetchall()
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM telegram_notification_outbox").fetchone()[0], 1)
            self.assertEqual(len(rows), 3)
            self.assertCountEqual(tokens, [row["token"] for row in rows])
            self.assertTrue(all(row["review_status"] == "waiting" for row in rows))
            return activate(tokens)

        with patch.object(
            organize_confirmations_repo, "activate_organize_confirmation_reviews", side_effect=activate_after_publish,
        ) as activation:
            self.assertTrue(Organizer._deliver_task_confirmation_groups(
                [self._group(index) for index in range(3)], self.rules, chat_id="100",
            ))
        activation.assert_called_once()
        self.assertTrue(all(self._confirmation(token)["review_status"] == "pending"
                            for token in activation.call_args.args[0]))
        self.dispatch.assert_not_called()

    def test_rejected_summary_keeps_all_frozen_groups_without_activating_reviews(self):
        self.review_enabled.return_value = True
        with patch.object(batch, "publish_batch_summary", return_value=False), patch.object(
            organize_confirmations_repo, "activate_organize_confirmation_reviews",
        ) as activation:
            self.assertFalse(Organizer._deliver_task_confirmation_groups(
                [self._group(index) for index in range(2)], self.rules, chat_id="100",
            ))
        activation.assert_not_called()
        with db.get_conn() as conn:
            rows = conn.execute("SELECT status,review_status FROM organize_confirmations").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row["status"] == "pending" and row["review_status"] == "waiting" for row in rows))

    def test_pagination_details_and_legacy_selection_keep_same_message(self):
        tokens = self._create(13)
        completed = json.dumps({"_downstream": {"strm": "完成", "media_refresh": "Jellyfin 请求已受理"}})
        for token in tokens[7:]:
            organize_confirmations_repo.update_organize_confirmation(token, status="completed", result_json=completed)
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        summary = self._snapshot().event
        self.assertIn(("媒体组", "13"), summary.fields)
        self.assertIn(("分页", "1/2"), summary.fields)
        self.assertIn("媒体 6 · 待确认", render_event(summary))
        self.assertNotIn("媒体 12 ·", render_event(summary))
        self._callback(self._action("下一页"))
        self.assertIn(("分页", "2/2"), self._snapshot().event.fields)
        self._callback(self._action("查看"))
        detail = self._snapshot()
        choice = next(action.callback_data for action in detail.event.actions if action.callback_data.startswith("orgc:") and action.callback_data.endswith(":1"))
        token = choice.split(":")[1]
        bot = Mock()
        handlers._handle_organize_confirmation_callback(bot, SimpleNamespace(
            id="callback", data=choice, from_user=SimpleNamespace(id=9),
            message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=77),
        ))
        row = self._confirmation(token)
        self.assertEqual(row["selected_index"], 1)
        self.assertEqual(row["status"], "queued")
        self.assertEqual(json.loads(row["payload_json"])["_telegram_message_id"], 77)
        bot.edit_message_text.assert_not_called()
        self.assertEqual(self._snapshot().message_id, 77)
        self.assertEqual(self.sent.call_count, 1)
        self.assertTrue(all(call.kwargs["message_id"] == 77 for call in self.edited.call_args_list))
        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        assert delivery is not None
        self.assertEqual(delivery["status"], "sent")
        self._callback(self._action("返回批次"))
        self.assertIn(("分页", "2/2"), self._snapshot().event.fields)
        for token in tokens[5:7]:
            organize_confirmations_repo.update_organize_confirmation(token, status="completed", result_json=completed)
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        clamped = self._snapshot().event
        self.assertNotIn("分页", dict(clamped.fields))
        self.assertIn("媒体 4 · 待确认", render_event(clamped))
        self.assertIn("媒体 0 · 待确认", render_event(clamped))
        self.assertFalse(any(action.label in {"上一页", "下一页"} for action in clamped.actions))
        self.assertEqual(self._snapshot().message_id, 77)

    def test_frozen_digest_rejects_new_suggestion_then_only_submits_displayed_choices(self):
        first, second, untouched = self._create(3)
        self._review(first)
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        old_approval = self._action("确认全部已核验建议")
        self._review(second, index=1)
        with patch.object(service, "submit_choices", wraps=service.submit_choices) as submit:
            with self.assertRaisesRegex(ValueError, "建议已变化"):
                self._callback(old_approval)
            submit.assert_not_called()
            approval = self._action("确认全部已核验建议")
            self.assertNotEqual(approval, old_approval)
            self.assertIn("已接纳 2 组", self._callback(approval))
            self.assertEqual(submit.call_count, 1)
            self.assertEqual({entry["confirmation_id"]: entry["candidate_index"] for entry in submit.call_args.args[0]}, {first: 0, second: 1})
            with self.assertRaisesRegex(ValueError, "建议已变化"):
                self._callback(approval)
            self.assertEqual(submit.call_count, 1)
        self.assertEqual(self._confirmation(untouched)["status"], "pending")
        self.assertIsNone(self._confirmation(untouched)["selected_index"])
        self.assertEqual(self._confirmation(first)["status"], "queued")
        self.assertEqual(self._confirmation(second)["status"], "queued")
        self.dispatch.assert_not_called()

    def test_review_updates_coalesce_and_final_abstention_publishes_pending_manual_item(self):
        first, last = self._create()
        self._review(first, status="running")
        self._review(last, status="pending")
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        initial = self._snapshot()
        self._review(first)
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertEqual(self._snapshot().revision, initial.revision)
        self._review(last, index=None, status="abstained")
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertEqual(self._snapshot().revision, initial.revision + 1)
        self.assertTrue(self._action("确认全部已核验建议"))
        self.assertEqual(self._confirmation(last)["status"], "pending")
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertEqual(self._snapshot().revision, initial.revision + 1)
        self.edited.assert_not_called()
        notifications.drain_telegram_notifications(limit=1)
        self.assertEqual(self.edited.call_count, 1)
        self.assertEqual(self.sent.call_count, 1)

    def test_summary_reports_review_progress_without_resending_per_group(self):
        first, second, manual = self._create(3)
        self._review(first, status="running")
        self._review(second, status="pending")
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        self.assertTrue(str(dict(self._snapshot().event.fields)["Agent 复核"]).startswith("已完成 0/2 组"))
        revision = self._snapshot().revision
        self._review(first)
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertEqual(self._snapshot().revision, revision)
        self._callback(self._action("刷新摘要"))
        self.assertTrue(str(dict(self._snapshot().event.fields)["Agent 复核"]).startswith("已完成 1/2 组"))
        self.assertEqual(self._confirmation(manual)["review_status"], "")

    def test_summary_and_detail_distinguish_scheduled_review_phases(self):
        next_attempt = "2099-12-01 08:30:00"
        phases = (("retry", "等待自动重试"), ("daily_budget", "等待次日研究额度"),
                  ("continuation", "整组复核继续排队"))
        for token, (kind, _) in zip(self._create(len(phases)), phases, strict=True):
            organize_confirmations_repo.update_organize_confirmation(
                token, review_status="pending",
                review_result_json=json.dumps({"retry": {"kind": kind, "next_attempt_at": next_attempt}}),
            )
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        summary = self._snapshot().event
        for index, (_, label) in enumerate(phases):
            with self.subTest(label=label):
                self.assertIn(f"{label} · {next_attempt}", render_event(summary))
                action, = [action for action in summary.actions
                           if isinstance(action.label, str) and action.label.endswith(f" · 媒体 {index}")]
                self._callback(action.callback_data)
                self.assertIn(f"{label} · {next_attempt}", render_event(self._snapshot().event))
                self._callback(self._action("返回批次"))

    def test_review_progress_keeps_confirmed_groups_in_the_total(self):
        done, running = self._create(2)
        self._review(done)
        self._review(running, status="running")
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        self.assertTrue(str(dict(self._snapshot().event.fields)["Agent 复核"]).startswith("已完成 1/2 组"))
        self.assertIn("已接纳 1 组", self._callback(self._action("确认全部已核验建议")))
        self.assertEqual(self._confirmation(done)["status"], "queued")
        self.assertTrue(str(dict(self._snapshot().event.fields)["Agent 复核"]).startswith("已完成 1/2 组"))

    def test_web_reselection_during_tap_never_queues_the_old_suggestion(self):
        token, _other = self._create(2)
        self._review(token)
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        approval = self._action("确认全部已核验建议")
        original = service.submit_choices

        def web_saves_first(entries, digest, **kwargs):
            service.save_selection(token, 1)
            return original(entries, digest, **kwargs)

        with patch.object(service, "submit_choices", side_effect=web_saves_first):
            with self.assertRaisesRegex(ValueError, "预览已变化"):
                self._callback(approval)
        row = self._confirmation(token)
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["selected_index"])
        self.assertEqual(json.loads(row["review_result_json"])["candidate_index"], 1)
        self.dispatch.assert_not_called()

    def test_readonly_review_button_preserves_approved_choice_and_never_executes(self):
        first, second = self._create()
        nsfw_rules = replace(self.rules, nsfw_enabled=True, nsfw_exclusive=True)
        empty = confirmations.create_confirmation_actions(
            {**self._group(2), "candidates": []}, nsfw_rules, chat_id="100",
        )[0].callback_data.split(":")[1]
        discoverable = confirmations.create_confirmation_actions(
            {**self._group(4), "candidates": []}, self.rules, chat_id="100",
        )[0].callback_data.split(":")[1]
        queued, = self._create(1, start=3)
        organize_confirmations_repo.update_organize_confirmation(queued, status="queued")
        self._review(first, index=1)
        self.review_enabled.return_value = True
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        summary = self._snapshot().event
        self.assertIn("媒体 2 · 待确认", render_event(summary))
        self.assertIn("暂无候选", render_event(summary))
        self.assertIn("有候选的组可打开详情手动选择", str(summary.footer))
        self.assertIn("纠正识别", str(summary.footer))
        with patch.object(service, "request_reviews", wraps=service.request_reviews) as reviews:
            notice = self._callback(self._action("请求 Agent 只读复核（3 组）"))
        reviews.assert_called_once()
        self.assertCountEqual(reviews.call_args.args[0], [first, second, discoverable])
        self.assertEqual(reviews.call_args.kwargs["chat_id"], "100")
        self.assertIn("只读复核", notice)
        self.assertIn("不可用 0 组", notice)
        self.assertEqual(self._confirmation(empty)["review_status"], "")
        self.assertEqual(self._confirmation(queued)["review_status"], "")
        self.assertEqual(self._confirmation(second)["review_status"], "pending")
        discovery_row = self._confirmation(discoverable)
        self.assertEqual(discovery_row["review_status"], "pending")
        self.assertTrue(json.loads(discovery_row["payload_json"])["discover_candidates"])
        first_row = self._confirmation(first)
        self.assertEqual(first_row["review_status"], "approved")
        self.assertEqual(json.loads(first_row["review_result_json"])["candidate_index"], 1)
        self.assertTrue(all(self._confirmation(token)["status"] == "pending"
                            for token in (first, second, empty, discoverable)))
        self.dispatch.assert_not_called()

    def test_web_search_updates_an_existing_single_card_with_the_review_result(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.modules.agent_recognition_review import RecognitionReviewDecision
        from app.routes import logs_api

        app = FastAPI()
        app.include_router(logs_api.router)
        self.enterContext(patch.object(logs_api, "require_api_login"))
        client = self.enterContext(TestClient(app))
        self.review_enabled.return_value = True
        outcomes = {
            "abstained": "TMDB 未找到匹配的作品", "failed": "搜索失败，请稍后重试",
            "approved": "已核验候选，等待人工确认",
        }
        for index, (status, summary) in enumerate(outcomes.items()):
            with self.subTest(status=status):
                approved = status == "approved"
                group = self._group(index)
                group.pop("_confirmation_batch")
                candidate, _ = group["candidates"]
                group["candidates"] = []
                self.assertTrue(Organizer._deliver_task_confirmation_groups([group], self.rules, chat_id="100"))
                [token] = service.list_confirmations(q=group["directory"], chat_id="100")["confirmation_ids"]
                thread = f"confirmation:{token}"
                before = notifications.get_notification_thread_snapshot(thread, topic=NotificationTopic.CONFIRMATION, chat_id="100")
                assert before is not None
                self.assertEqual(before.message_id, 77)
                self.assertIn("暂无候选", render_event(before.event))
                self.assertEqual([action.callback_data for action in before.event.actions], [f"orgc:{token}:skip"])
                queued = self._confirmation(token)
                queued_payload = json.loads(queued["payload_json"])
                self.assertEqual((queued["status"], queued["review_status"], queued["review_attempts"]),
                                 ("pending", "pending", 0))
                self.assertTrue(queued_payload["review_only"] and queued_payload["discover_candidates"])
                self.assertNotIn("_batch_auto_confirm", queued_payload)
                self.assertIsNone(queued["selected_index"])

                # 建卡已授权只读补搜。Web 重复请求复用同一轮，不重新排队、扩期或选中候选。
                request = {"confirmation_ids": [token]}
                offered = client.post("/api/logs/organize/confirmations/review", json=request)
                self.assertEqual(offered.status_code, 200, offered.text)
                self.assertEqual(offered.json(), {"requested": 0, "unchanged": 1, "unavailable": 0})
                still_queued = self._confirmation(token)
                self.assertEqual(
                    tuple(still_queued[key] for key in ("payload_json", "expires_at", "review_attempts", "selected_index")),
                    tuple(queued[key] for key in ("payload_json", "expires_at", "review_attempts", "selected_index")),
                )
                claimed = organize_confirmations_repo.claim_next_organize_confirmation_review()
                assert claimed is not None
                self.assertEqual(claimed["token"], token)
                self.assertEqual(claimed["review_attempts"], 1)
                decision = RecognitionReviewDecision(
                    status=status, candidate_index=0 if approved else None, summary=summary,
                    discovered_candidates=[candidate] if approved else [],
                )
                with patch("app.modules.agent_recognition_review.review_confirmation_payload", return_value=decision):
                    self.assertEqual(confirmations._process_recognition_review_row(claimed), decision.status)
                [view] = client.post("/api/logs/organize/confirmations/query", json=request).json()["items"]
                self.assertEqual((view["status"], view["review_status"], view["review_summary"]),
                                 ("pending", decision.status, decision.summary))
                self.assertIsNone(view["selected_index"])

                after = notifications.get_notification_thread_snapshot(thread, topic=NotificationTopic.CONFIRMATION, chat_id="100")
                assert after is not None
                self.assertEqual(after.revision, before.revision + 1)
                self.assertEqual(after.message_id, before.message_id)
                self.assertIn(decision.summary, render_event(after.event))
                expected = [f"orgc:{token}:0"] if approved else []
                self.assertEqual([action.callback_data for action in after.event.actions], [*expected, f"orgc:{token}:skip"])
                if approved:
                    self.assertIn(candidate["title"], render_event(after.event))
                    self.assertNotIn("暂无候选", render_event(after.event))
                key = notifications.notification_thread_event_key(thread, topic=NotificationTopic.CONFIRMATION, chat_id="100")
                self.assertEqual(notifications.drain_telegram_notifications(limit=1, event_key=key), 1)
                self.assertEqual(self.edited.call_args.kwargs["message_id"], before.message_id)
        self.assertEqual(self.sent.call_count, len(outcomes))
        self.assertEqual(self.edited.call_count, len(outcomes))
        self.dispatch.assert_not_called()

    def test_empty_group_discovery_reports_progress_and_keeps_no_match_pending(self):
        self.review_enabled.return_value = True
        group = self._group(0)
        group.update(
            reason="未找到可用元数据", candidates=[], files=[
                {**group["files"][0], "file_id": f"episode-{episode}", "episode": episode}
                for episode in range(1, 9)
            ],
        )
        token = confirmations.create_confirmation_actions(group, self.rules, chat_id="100")[0].callback_data.split(":")[1]
        created = self._confirmation(token)
        created_payload = json.loads(created["payload_json"])
        self.assertEqual(created["review_status"], "waiting")
        self.assertTrue(created_payload["review_only"] and created_payload["discover_candidates"])
        self.assertNotIn("_batch_auto_confirm", created_payload)
        self.assertIsNone(organize_confirmations_repo.claim_next_organize_confirmation_review())
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        summary = self._snapshot().event
        self.assertIn(("媒体组", "1"), summary.fields)
        scope = "第 1 季 · E01–E08 · 共 8 个视频"
        self.assertIn(f"媒体 0 · 待确认 · {scope} · 暂无候选", render_event(summary))
        self.assertIn("整理日志 → 批量审阅光鸭待确认", str(summary.footer))
        self.assertIn("纠正识别", str(summary.footer))
        self.assertIn("整组文件", str(summary.footer))
        self.assertNotIn("手动选择", str(summary.footer))
        self.assertIn("已完成 0/1 组", str(dict(summary.fields)["Agent 复核"]))
        self.assertIn("查找候选待发起", render_event(summary))
        self.assertIn("查找候选", str(summary.footer))
        # 低层建卡先保留 waiting；显式复核按钮可激活尚未由任务投递流程激活的记录。
        self.assertEqual(self._confirmation(token)["review_status"], "waiting")

        notice = self._callback(self._action("请求 Agent 只读复核（1 组）"))
        self.assertIn("新请求 1 组", notice)
        requested = self._confirmation(token)
        payload = json.loads(requested["payload_json"])
        self.assertTrue(payload["review_only"] and payload["discover_candidates"])
        self.assertEqual(requested["review_status"], "pending")
        self.assertEqual(requested["expires_at"], created["expires_at"])
        self.assertIsNone(requested["selected_index"])
        queued = self._snapshot().event
        self.assertIn("查找候选已排队", render_event(queued))
        self.assertIn("已完成 0/1 组", str(dict(queued.fields)["Agent 复核"]))

        claimed = organize_confirmations_repo.claim_next_organize_confirmation_review()
        assert claimed is not None
        self.assertEqual(claimed["token"], token)
        self._callback(self._action("刷新摘要"))
        self.assertIn("查找候选进行中", render_event(self._snapshot().event))
        no_match = "本轮未找到可核验的候选，仍待确认。"
        self.assertIsNotNone(organize_confirmations_repo.save_organize_confirmation_review(
            claimed, status="abstained", result={"reason_code": "no_candidate", "summary": no_match},
        ))
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        summary = self._snapshot().event
        self.assertIn(no_match, render_event(summary))
        self.assertFalse(any(":a:" in action.callback_data for action in summary.actions))
        self.assertEqual(self._confirmation(token)["status"], "pending")

        self._callback(self._action("查看"))
        detail = self._snapshot().event
        self.assertIn(("涉及文件", scope), detail.fields)
        self.assertIn("纠正识别", str(detail.footer))
        self.assertNotIn("选择候选", str(detail.footer))
        self.assertIn(no_match, render_event(detail))
        group_actions = [action.callback_data for action in detail.actions if action.callback_data.startswith("orgc:")]
        self.assertEqual(group_actions, [f"orgc:{token}:skip"])
        self.assertEqual(self._snapshot().message_id, 77)
        self.sent.assert_called_once()
        self.dispatch.assert_not_called()

        organize_confirmations_repo.update_organize_confirmation(
            token, review_result_json=json.dumps({"reason_code": "no_match"}),
        )
        self._callback(self._action("返回批次摘要"))
        self.assertIn("本轮未提供可用候选，仍待确认。", render_event(self._snapshot().event))
        self._callback(self._action("请求 Agent"))
        retried = render_event(self._snapshot().event)
        self.assertIn("查找候选已排队", retried)
        self.assertNotIn("仍待确认。", retried)

        claimed = organize_confirmations_repo.claim_next_organize_confirmation_review()
        assert claimed is not None
        self.assertEqual(claimed["token"], token)
        self.assertIsNotNone(organize_confirmations_repo.save_organize_confirmation_review(
            claimed, status="approved", result={"candidate_index": 1, "summary": "找到并核验候选"},
            discovered_candidates=self._group(0)["candidates"],
        ))
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertIn("建议：候选 0-1", render_event(self._snapshot().event))
        self._callback(self._action("查看"))
        self.assertEqual(self._action("选择 2 · 候选 0-1"), f"orgc:{token}:1")
        self.assertEqual(self._confirmation(token)["status"], "pending")
        self.dispatch.assert_not_called()

    def test_startup_updates_interrupted_reviews_on_the_original_batch_message(self):
        self.review_enabled.return_value = True
        tokens = [confirmations.create_confirmation_actions(
            {**self._group(index), "candidates": []}, self.rules, chat_id="100",
        )[0].callback_data.split(":")[1] for index in range(2)]
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        self._callback(self._action("请求 Agent"))
        before = self._snapshot()
        self.assertIn("查找候选已排队", render_event(before.event))

        # 调度按最近领取时间轮转，每组仍累计三次中断；第一组终态已落盘，第二组最后一次尚在运行。
        for attempt in range(1, 4):
            for token in tokens:
                claimed = organize_confirmations_repo.claim_next_organize_confirmation_review()
                assert claimed is not None
                self.assertEqual((claimed["token"], claimed["review_attempts"]), (token, attempt))
                self.assertIsNone(organize_confirmations_repo.claim_next_organize_confirmation_review())
                if token == tokens[0] or attempt < 3:
                    recovered, _failed = organize_confirmations_repo.recover_interrupted_organize_confirmation_reviews()
                    self.assertEqual(recovered, 1)
        self.assertEqual([self._confirmation(token)["review_status"] for token in tokens], ["failed", "running"])
        self.assertTrue(all(self._confirmation(token)["review_attempts"] == 3 for token in tokens))

        stop = Event()
        stop.set()
        confirmations._recognition_review_loop(stop_event=stop)
        after = self._snapshot()
        self.assertEqual((after.message_id, after.revision), (before.message_id, before.revision + 1))
        self.assertEqual(render_event(after.event).count("Agent 复核连续中断"), 2)
        self.assertTrue(all(self._confirmation(token)["review_status"] == "failed" for token in tokens))
        self.assertTrue(all(self._confirmation(token)["status"] == "pending" for token in tokens))
        self.assertTrue(all(self._confirmation(token)["selected_index"] is None for token in tokens))
        self.assertIsNone(organize_confirmations_repo.claim_next_organize_confirmation_review())
        confirmations._recognition_review_loop(stop_event=stop)
        self.assertEqual(self._snapshot().revision, after.revision)
        key = notifications.notification_thread_event_key(
            f"confirmation-batch:{self.batch_id}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
        )
        self.edited.reset_mock()
        self.assertEqual(notifications.drain_telegram_notifications(limit=1, event_key=key), 1)
        self.assertEqual(self.edited.call_args.kwargs["message_id"], before.message_id)
        self.sent.assert_called_once()
        self.dispatch.assert_not_called()

    def test_group_scope_preserves_seasons_and_gaps_from_saved_positions(self):
        group = self._group(0)
        group["files"] = [
            {**group["files"][0], "file_id": f"video-{index}", "season": season, "episode": episode}
            for index, (season, episode) in enumerate(((1, 1), (1, 3), (2, 1), (None, None)))
        ]
        confirmations.create_confirmation_actions(group, self.rules, chat_id="100")
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        scope = "第 1 季 · E01、E03 · 第 2 季 · E01 · 共 4 个视频"
        self.assertIn(scope, render_event(self._snapshot().event))
        self._callback(self._action("查看"))
        self.assertIn(("涉及文件", scope), self._snapshot().event.fields)

    def test_old_nsfw_group_uses_saved_source_policy_even_without_candidates(self):
        group = self._group(0)
        group["candidates"] = []
        group["files"][0]["episode"] = 61
        nsfw_rules = replace(self.rules, nsfw_enabled=True, nsfw_exclusive=True)
        token = confirmations.create_confirmation_actions(group, nsfw_rules, chat_id="100")[0].callback_data.split(":")[1]
        self.assertTrue(json.loads(self._confirmation(token)["payload_json"])["rules"]["nsfw_exclusive"])
        self.review_enabled.return_value = True
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        event = self._snapshot().event
        self.assertFalse(any(":r:" in action.callback_data for action in event.actions))
        summary = render_event(event)
        self.assertIn("共 1 个视频", summary)
        self.assertNotIn("E61", summary)
        with patch.object(service, "request_reviews") as reviews:
            for enabled in (True, False):
                self.review_enabled.return_value = enabled
                with self.subTest(review_enabled=enabled):
                    notice = self._callback(f"orgb:{token}:r:1")
                    self.assertIn("暂无候选", notice)
                    self.assertIn("纠正识别", notice)
            reviews.assert_not_called()
        self.assertEqual(self._confirmation(token)["review_status"], "")
        self._callback(self._action("查看"))
        self.assertIn(("涉及文件", "共 1 个视频"), self._snapshot().event.fields)

    def test_group_without_candidates_does_not_keep_finished_reviews_waiting(self):
        first, second = self._create()
        group = {**self._group(2), "candidates": [], "allow_skip_terminal": True}
        self.review_enabled.return_value = True
        nsfw_rules = replace(self.rules, nsfw_enabled=True, nsfw_exclusive=True)
        actions = confirmations.create_confirmation_actions(group, nsfw_rules, chat_id="100")
        token = actions[0].callback_data.split(":")[1]
        self.assertEqual(self._confirmation(token)["review_status"], "")
        self._review(token, index=None, status="running")  # 旧记录残留的复核状态
        self._review(first, status="running")
        self._review(second, status="pending")
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        before = self._snapshot().revision
        self.assertTrue(str(dict(self._snapshot().event.fields)["Agent 复核"]).startswith("已完成 0/2 组"))
        self._review(first)
        self._review(second, index=None, status="abstained")
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertGreater(self._snapshot().revision, before)
        self.assertTrue(self._action("确认全部已核验建议"))

    def test_lost_queue_receipt_does_not_tell_the_user_to_resubmit(self):
        from sqlite3 import OperationalError

        first, second = self._create()
        for token in (first, second):
            self._review(token)
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        original = confirmations.start_confirmation

        def lose_receipt(token, index, **kwargs):
            receipt = original(token, index, **kwargs)
            if token == first:
                raise OperationalError("lost acknowledgement")
            return receipt

        with patch.object(confirmations, "start_confirmation", side_effect=lose_receipt):
            notice = self._callback(self._action("确认全部已核验建议"))
        self.assertEqual([self._confirmation(token)["status"] for token in (first, second)], ["queued", "queued"])
        self.assertIn("已接纳 1 组", notice)
        self.assertIn("1 组待核对", notice)
        self.assertNotIn("未提交", notice)
        self.assertNotIn("重试", notice)

    def test_partial_submission_reports_each_outcome_and_keeps_rejected_group_pending(self):
        first, second = self._create()
        for token in (first, second):
            self._review(token)
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        original = confirmations.start_confirmation

        def start(token, index, **kwargs):
            if token == first:
                raise ValueError("此组已被其他请求取得所有权")
            return original(token, index, **kwargs)

        with patch.object(confirmations, "start_confirmation", side_effect=start):
            notice = self._callback(self._action("确认全部已核验建议"))
        self.assertIn("已接纳 1 组，未提交 1 组", notice)
        self.assertIn("此组已被其他请求取得所有权", notice)
        self.assertEqual(self._confirmation(first)["status"], "pending")
        self.assertEqual(self._confirmation(second)["status"], "queued")
        self.dispatch.assert_not_called()

    def test_episode_mapping_requires_web_while_ordinary_suggestions_can_be_approved(self):
        ordinary, mapped = self._create()
        for token in (ordinary, mapped):
            self._review(token)
        original = service.preview_choices
        mappings = [{"file_index": 0, "source_season": 1, "source_episode": 1, "target_season": 2, "target_episode": 3}]

        def preview(entries, **kwargs):
            result = original(entries, **kwargs)
            for item in result["items"]:
                if item["confirmation_id"] == mapped:
                    item["episode_mappings"] = mappings
                    result["digest"] = hashlib.sha256((result["digest"] + json.dumps(mappings)).encode()).hexdigest()
            return result

        with patch.object(service, "preview_choices", side_effect=preview):
            batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
            summary = self._snapshot().event
            self.assertIn("季集映射", render_event(summary))
            self.assertIn("S01E01 → S02E03", render_event(summary))
            assert isinstance(summary.footer, str)
            self.assertIn("Web", summary.footer)
            self.assertIn("已接纳 1 组", self._callback(self._action("确认已核验的普通建议")))
            self.assertEqual(self._confirmation(ordinary)["status"], "queued")
            self.assertEqual(self._confirmation(mapped)["status"], "pending")
            self.assertIsNone(self._confirmation(mapped)["selected_index"])
            self.assertFalse(any(":a:" in action.callback_data for action in self._snapshot().event.actions))
            self._callback(f"orgb:{mapped}:d:1")
            detail = self._snapshot().event
            self.assertIn("S01E01 → S02E03", render_event(detail))
            self.assertFalse(any(action.callback_data.startswith("orgc:") and not action.callback_data.endswith(":skip") for action in detail.actions))
        self.dispatch.assert_not_called()

    def test_one_tap_confirms_verified_suggestions_across_pages_and_leaves_the_rest_manual(self):
        tokens = self._create(8)
        manual = tokens[0]
        for token in tokens[1:]:
            self._review(token)
        organize_confirmations_repo.save_organize_confirmation_selection(tokens[1], 1)
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        self.assertIn("2", str(dict(self._snapshot().event.fields)["分页"]))
        with patch.object(service, "submit_choices", wraps=service.submit_choices) as submit:
            self.assertIn("已接纳 7 组", self._callback(self._action("确认全部已核验建议（7 组）")))
            submitted = {entry["confirmation_id"]: entry["candidate_index"] for entry in submit.call_args.args[0]}
        self.assertEqual(set(submitted), set(tokens[1:]))
        self.assertEqual(submitted[tokens[1]], 1)
        self.assertTrue(all(self._confirmation(token)["status"] == "queued" for token in tokens[1:]))
        self.assertEqual(self._confirmation(manual)["status"], "pending")
        self.assertIsNone(self._confirmation(manual)["selected_index"])
        self.assertFalse(any(":a:" in action.callback_data for action in self._snapshot().event.actions))
        self.dispatch.assert_not_called()

    def test_one_unverifiable_suggestion_is_listed_without_blocking_the_rest_of_the_batch(self):
        broken, healthy = self._create()
        for token in (broken, healthy):
            self._review(token)
        original = service.preview_choices

        def preview(entries, **kwargs):
            if any(entry["confirmation_id"] == broken for entry in entries):
                raise ValueError("季集研究证据已变化，请重新复核或保存人工选择")
            return original(entries, **kwargs)

        with patch.object(service, "preview_choices", side_effect=preview):
            batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
            rendered = render_event(self._snapshot().event)
            self.assertIn("媒体 0 暂不可批量确认：季集研究证据已变化", rendered)
            self.assertNotIn("建议暂不可提交", rendered)
            self.assertIn("已接纳 1 组", self._callback(self._action("确认全部已核验建议（1 组）")))
        self.assertEqual(self._confirmation(healthy)["status"], "queued")
        self.assertEqual(self._confirmation(broken)["status"], "pending")
        self.assertIsNone(self._confirmation(broken)["selected_index"])

    def test_batch_with_only_unverifiable_suggestions_offers_no_bulk_approval(self):
        (only,) = self._create(1)
        self._create(1, start=1)
        self._review(only)
        with patch.object(service, "preview_choices", side_effect=ValueError("整理规则已变化，请重新整理生成候选")):
            batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        event = self._snapshot().event
        self.assertIn("暂不可批量确认：整理规则已变化", render_event(event))
        self.assertFalse(any(":a:" in action.callback_data for action in event.actions))

    def test_wrong_chat_message_anchor_and_malformed_callbacks_cannot_mutate_batch(self):
        tokens = self._create()
        self.review_enabled.return_value = True
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        callback = self._action("查看")
        review = self._action("请求 Agent")
        revision = self._snapshot().revision
        for data, chat, message in (
            (callback, "200", 77), (callback, "100", 88),
            (review, "200", 77), (review, "100", 88), (f"orgb:{tokens[0]}:r:0", "100", 77),
            ("orgb:missing:p:1", "100", 77), ("orgb:token:p:0", "100", 77),
            ("orgb:" + "x" * 80 + ":p:1", "100", 77),
        ):
            with self.subTest(data=data, chat=chat, message=message), self.assertRaises(ValueError):
                self._callback(data, chat_id=chat, message_id=message)
        self.assertEqual(self._snapshot().revision, revision)
        self.assertTrue(all(self._confirmation(token)["status"] == "pending" for token in tokens))
        self.assertTrue(all(self._confirmation(token)["review_status"] == "" for token in tokens))
        self.assertEqual(self.sent.call_count, 1)
        self.edited.assert_not_called()

    def test_truncated_batch_explicitly_requires_web_and_refuses_batch_actions(self):
        tokens = self._create()
        self._review(tokens[0])
        self.agent_enabled.return_value = True
        original = service.list_confirmations

        def truncated(**kwargs):
            return {**original(**kwargs), "selection_truncated": True}

        with patch.object(service, "list_confirmations", side_effect=truncated):
            batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
            event = self._snapshot().event
            assert isinstance(event.footer, str)
            self.assertIn("超过 1000", event.footer)
            self.assertIn("Web 分批", event.footer)
            self.assertFalse(any(":a:" in action.callback_data or ":r:" in action.callback_data for action in event.actions))
            for action, value in (("r", "1"), ("a", "a" * 16)):
                with self.subTest(action=action), self.assertRaisesRegex(ValueError, "超过 1000"):
                    self._callback(f"orgb:{tokens[0]}:{action}:{value}")

    def test_over_thousand_groups_persist_without_silently_reviewing_only_a_subset(self):
        self.review_enabled.return_value = True
        with patch.object(organize_confirmations_repo, "activate_organize_confirmation_reviews") as activation:
            self.assertTrue(Organizer._deliver_task_confirmation_groups(
                [self._group(index) for index in range(1001)], self.rules, chat_id="100",
            ))
        activation.assert_not_called()
        event = self.sent.call_args.args[0]
        self.assertIn("超过 1000", event.footer)
        self.assertIn("Web 分批", event.footer)
        self.assertFalse(any(":a:" in action.callback_data or ":r:" in action.callback_data for action in event.actions))
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM organize_confirmations").fetchone()[0], 1001)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM telegram_notification_outbox").fetchone()[0], 1)

    def test_downstream_partial_waiting_complete_and_detail_survive_queue_completion(self):
        tokens = self._create(4)
        downstream = (
            {"strm": "已完成", "media_refresh": "Jellyfin 请求已受理 / Emby 刷新失败", "partial": True, "error": "媒体库暂不可用"},
            {"strm": "完成", "media_refresh": "Jellyfin 已刷新 / Emby 待重试（等待配置恢复）"},
            {"strm": "已完成", "media_refresh": "Jellyfin 已刷新 / Emby 完成"},
            {"strm": "完成", "media_refresh": "Jellyfin 请求已受理"},
        )
        for index, (token, receipt) in enumerate(zip(tokens, downstream)):
            result: dict = {"_downstream": receipt}
            if index == 3:
                result["failed"] = 1
            organize_confirmations_repo.update_organize_confirmation(token, status="completed", result_json=json.dumps(result, ensure_ascii=False))
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        summary = self._snapshot().event
        fields = dict(summary.fields)
        self.assertNotIn("STRM 状态", fields)
        self.assertNotIn("媒体库刷新", fields)
        progress = fields["进度"]
        assert isinstance(progress, str)
        self.assertIn("整理完成 4", progress)
        rendered = render_event(summary)
        self.assertIn("媒体 0 · 整理完成\n媒体库刷新：Emby 刷新失败", rendered)
        self.assertIn("媒体 1 · 整理完成\n媒体库刷新：Emby 待重试（等待配置恢复）", rendered)
        self.assertIn("媒体 3 · 整理部分完成\n整理：失败 1", rendered)
        self.assertNotIn("媒体 2 ·", rendered)
        self.assertNotIn("Jellyfin", rendered)
        self._callback(next(action.callback_data for action in summary.actions if action.callback_data.startswith(f"orgb:{tokens[0]}:d:")))
        detail = self._snapshot().event
        self.assertIn(("STRM 状态", "已完成"), detail.fields)
        self.assertIn(("媒体库刷新", "Jellyfin 请求已受理 / Emby 刷新失败"), detail.fields)
        self.assertIn("媒体库暂不可用", render_event(detail))
        self.assertFalse(any(action.callback_data.startswith("orgc:") for action in detail.actions))
        for legacy in ("已刷新", "完成"):
            with self.subTest(legacy=legacy):
                confirmations.update_confirmation_lifecycle_downstream(
                    tokens[0], chat_id="100", strm_status="完成", media_refresh=f"Jellyfin {legacy} / Emby 刷新失败",
                    partial=True, error="媒体库暂不可用",
                )
                self.assertIn(("媒体库刷新", "Jellyfin 请求已受理 / Emby 刷新失败"), self._snapshot().event.fields)
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertEqual(self._snapshot().event.lifecycle["confirmation_batch"]["detail_token"], tokens[0])

    def test_refresh_closes_log_correction_without_a_linked_downstream_receipt(self):
        corrected, skipped = self._create(2)
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        old_refresh = self._action("刷新摘要")
        organize_confirmations_repo.update_organize_confirmation(
            skipped, status="cancelled", result_json=json.dumps({"resolution": "skipped"}),
        )
        organize_confirmations_repo.update_organize_confirmation(
            corrected, status="completed", result_json=json.dumps({
                "resolution": "reorganized", "moved": 1, "organize_log_ids": [16592],
            }),
        )
        self._callback(old_refresh)
        event = self._snapshot().event
        self.assertEqual(event.title, "整理批次已结束")
        self.assertIn("未关联", render_event(event))
        self.assertNotIn("等待回执", render_event(event))
        self.assertEqual(event.actions, ())
        self.assertEqual(self._snapshot().message_id, 77)
        confirmations.update_confirmation_lifecycle_downstream(
            corrected, chat_id="100", strm_status="完成", media_refresh="Jellyfin 请求已受理",
        )
        self.assertEqual(self._snapshot().event.title, "✅ 整理批次已完成")
        self.assertNotIn("未关联", render_event(self._snapshot().event))

    def test_completed_strm_and_refresh_handoff_close_batch_without_claiming_library_completion(self):
        tokens = self._create(3)
        for token in tokens:
            organize_confirmations_repo.update_organize_confirmation(token, status="completed")
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        waiting = render_event(self._snapshot().event)
        self.assertIn("媒体 0 · 整理完成\nSTRM：等待回执\n媒体库刷新：等待回执", waiting)
        for token in tokens:
            confirmations.update_confirmation_lifecycle_downstream(
                token, chat_id="100", strm_status="完成", media_refresh="Jellyfin 请求已受理 / Emby 已排队",
            )
        event = self._snapshot().event
        self.assertEqual(event.title, "✅ 整理批次已完成")
        self.assertEqual(event.fields, (("媒体组", "3"), ("进度", "整理完成 3")))
        self.assertEqual(event.lines, ())
        self.assertEqual(event.actions, ())
        assert isinstance(event.footer, str)
        self.assertIn("收到后台刷新回执", event.footer)
        self.assertNotIn("等待回执", render_event(event))
        revision = self._snapshot().revision
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertEqual(self._snapshot().revision, revision)
        for token in tokens:
            confirmations.update_confirmation_lifecycle_downstream(
                token, chat_id="100", strm_status="完成", media_refresh="Jellyfin 请求已受理 / Emby 完成",
            )
        finished = self._snapshot().event
        self.assertEqual(finished.title, "✅ 整理批次已完成")
        self.assertEqual(finished.fields, event.fields)
        self.assertEqual(finished.lines, ())
        self.assertEqual(finished.actions, ())
        self.assertNotIn("收到后台刷新回执", str(finished.footer))
        notifications.drain_telegram_notifications(limit=1)
        self.sent.assert_called_once()
        self.assertEqual(self.edited.call_args.kwargs["message_id"], 77)
        self.assertEqual(self.edited.call_args.args[0], finished)

    def test_restart_projects_saved_refresh_receipt_onto_original_mixed_batch(self):
        from app.modules.organize_tasks import OrganizeTaskManager

        self.rules = replace(self.rules, notify_enabled=True, target_dir_id="archive")
        archived, skipped, failed = self._create(3)
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        for token in (archived, failed):
            organize_confirmations_repo.claim_organize_confirmation(token, chat_id="100", selected_index=0)
            self.assertIsNotNone(organize_confirmations_repo.claim_queued_organize_confirmation(token))
        organize_confirmations_repo.fail_organize_confirmation_with_delivery(
            failed, error="归档失败", event_json="", chat_id="100", message_id=77, enqueue_delivery=False,
        )
        self.assertEqual(service.skip_confirmations([skipped], chat_id="100")["skipped"], 1)
        self.assertEqual(notifications.drain_telegram_notifications(), 1)
        payload, candidate, _ = confirmations._selected_candidate(self._confirmation(archived))
        confirmations._complete_cloud_archive_receipt(
            archived, payload, candidate, {"total": 1, "moved": 1}, chat_id="100", actor="human",
        )
        self.assertTrue(confirmations._dispatch_due_confirmation_delivery(archived))
        self.assertEqual(notifications.drain_telegram_notifications(), 1)
        self.assertIn("STRM：等待回执", render_event(self._snapshot().event))

        # 模拟后台回执保存后、更新原批次消息前进程退出。
        with patch.object(confirmations, "_publish_confirmation_downstream", side_effect=OSError):
            with self.assertRaises(OSError):
                confirmations.update_confirmation_lifecycle_downstream(
                    archived, chat_id="100", strm_status="完成", media_refresh="Jellyfin 请求已受理",
                    strm_run_id=99,
                )
        db.init_db()
        manager = OrganizeTaskManager()
        self.addCleanup(manager.shutdown)
        with patch.object(OrganizeRules, "from_config", return_value=self.rules), patch.object(
            Organizer, "trigger_post_actions",
        ) as handoff:
            manager._retry_task_settlement()
            self.assertEqual(notifications.drain_telegram_notifications(), 1)
            final = self._snapshot()
            self.assertEqual(final.event.lifecycle["confirmation_batch"]["progress"],
                             {"completed": 1, "cancelled": 1, "failed": 1})
            self.assertEqual(final.event.lifecycle["confirmation_batch"]["downstream"],
                             {"completed": 1, "partial": 1, "submitted": 0, "waiting": 0})
            self.assertIn("归档失败", render_event(final.event))
            self.assertEqual(self.edited.call_args.kwargs["message_id"], 77)
            self.assertEqual(final.message_id, 77)
            manager._retry_task_settlement()
            self.assertFalse(confirmations.update_confirmation_lifecycle_downstream(
                archived, chat_id="100", strm_status="失败", media_refresh="未触发", strm_run_id=98,
            ))
            self.assertEqual(self._snapshot().revision, final.revision)
            handoff.assert_not_called()
        self.sent.assert_called_once()
        self.assertIsNone(organize_confirmations_repo.next_cloud_archive_settlement(token=archived))

    def test_batch_shows_cleanup_failures_and_keeps_normal_retention_quiet(self):
        tokens = self._create(4)
        outcomes = (
            {"source_dir_cleanup_failed": 1, "empty_dir_cleanup_reasons": ["非空目录已保留", "源目录收尾失败：来源父链无法确认"]},
            {"empty_dir_cleanup_failed": 2, "empty_dir_cleanup_reasons": ["空目录读取失败"]},
            {"empty_dir_cleanup_reasons": ["非空目录已保留"]},
            {"empty_dirs_cleaned": 1},
        )
        for token, result in zip(tokens, outcomes):
            organize_confirmations_repo.update_organize_confirmation(
                token, status="completed", result_json=json.dumps({
                    **result, "moved": 1, "_downstream": {"strm": "未启用", "media_refresh": "未触发"},
                }, ensure_ascii=False),
            )
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        event = self._snapshot().event
        text = render_event(event)
        self.assertEqual(event.title, "⚠️ 整理批次部分完成")
        self.assertIn("媒体 0 · 整理部分完成\n整理：源目录清理失败 1", text)
        self.assertIn("来源父链无法确认", text)
        self.assertIn("媒体 1 · 整理部分完成\n整理：空目录清理失败 2", text)
        self.assertNotIn("非空目录已保留", text)
        self.assertNotIn("媒体 2 ·", text)
        self.assertNotIn("媒体 3 ·", text)

    def test_new_run_with_same_summary_rejects_inflight_old_receipt(self):
        tokens = self._create(2)
        for token, run_id in zip(tokens, (1, 999)):
            organize_confirmations_repo.update_organize_confirmation(token, status="completed")
            confirmations.update_confirmation_lifecycle_downstream(
                token, chat_id="100", strm_status="完成", media_refresh="Jellyfin 已排队", strm_run_id=run_id,
            )
        baseline = self._snapshot()
        read_items = batch._batch_items
        interleaved = False
        new_snapshot = None

        def read_old_then_publish_new(*args, **kwargs):
            nonlocal interleaved, new_snapshot
            result = read_items(*args, **kwargs)
            if not interleaved:
                interleaved = True
                self.assertTrue(confirmations.update_confirmation_lifecycle_downstream(
                    tokens[0], chat_id="100", strm_status="完成", media_refresh="Jellyfin 已排队", strm_run_id=2,
                ))
                new_snapshot = self._snapshot()
            return result

        with patch.object(batch, "_batch_items", side_effect=read_old_then_publish_new):
            self.assertTrue(confirmations.update_confirmation_lifecycle_downstream(
                tokens[0], chat_id="100", strm_status="完成", media_refresh="旧运行失败",
                partial=True, error="旧运行失败", strm_run_id=1,
            ))
        assert new_snapshot is not None
        self.assertEqual(new_snapshot.event.fields, baseline.event.fields)
        self.assertGreater(new_snapshot.revision, baseline.revision)
        self.assertEqual(self._snapshot(), new_snapshot)
        item = service.list_confirmations(batch_id=self.batch_id, status="all")["items"]
        self.assertEqual(sorted(i["downstream_run_id"] for i in item), [2, 999])

    def test_single_receipt_recovery_removes_only_its_own_refresh_warning(self):
        for index, original_title in enumerate(("整理完成", "⚠️ 整理部分完成")):
            with self.subTest(original_title=original_title):
                group = self._group(index)
                group.pop("_confirmation_batch")
                token = confirmations.create_confirmation_actions(group, self.rules, chat_id="100")[0].callback_data.split(":")[1]
                organize_confirmations_repo.update_organize_confirmation(token, status="completed")
                self.assertTrue(confirmations.publish_confirmation_event(
                    NotificationEvent(original_title, footer="原整理说明"), token=token, chat_id="100", deliver_now=False,
                ))
                confirmations.update_confirmation_lifecycle_downstream(
                    token, chat_id="100", strm_status="完成", media_refresh="刷新失败",
                    partial=True, error="旧刷新错误", strm_run_id=1,
                )
                confirmations.update_confirmation_lifecycle_downstream(
                    token, chat_id="100", strm_status="完成", media_refresh="Jellyfin 已刷新", strm_run_id=2,
                )
                current = notifications.get_notification_thread_snapshot(
                    f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                )
                assert current is not None
                self.assertEqual((current.event.title, current.event.footer), (original_title, "原整理说明"))

    def test_single_receipt_cas_rechecks_authoritative_run_after_publish_conflict(self):
        for index, refresh in enumerate(("Jellyfin 已排队", "Jellyfin 已刷新")):
            with self.subTest(refresh=refresh):
                group = self._group(index)
                group.pop("_confirmation_batch")
                token = confirmations.create_confirmation_actions(group, self.rules, chat_id="100")[0].callback_data.split(":")[1]
                organize_confirmations_repo.update_organize_confirmation(token, status="completed")
                self.assertTrue(confirmations.publish_confirmation_event(
                    NotificationEvent("整理完成", fields=(("STRM 状态", "等待"),)),
                    token=token, chat_id="100", deliver_now=False,
                ))
                confirmations.update_confirmation_lifecycle_downstream(
                    token, chat_id="100", strm_status="完成", media_refresh=refresh, strm_run_id=1,
                )
                publish = confirmations.publish_confirmation_event
                interleaved = False
                newer = None

                def publish_old_after_new(event, **kwargs):
                    nonlocal interleaved, newer
                    if not interleaved:
                        interleaved = True
                        self.assertTrue(confirmations.update_confirmation_lifecycle_downstream(
                            token, chat_id="100", strm_status="完成", media_refresh=refresh, strm_run_id=2,
                        ))
                        newer = notifications.get_notification_thread_snapshot(
                            f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                        )
                    return publish(event, **kwargs)

                with patch.object(confirmations, "publish_confirmation_event", side_effect=publish_old_after_new):
                    self.assertFalse(confirmations.update_confirmation_lifecycle_downstream(
                        token, chat_id="100", strm_status="完成", media_refresh="旧运行失败",
                        partial=True, error="旧运行失败", strm_run_id=1,
                    ))
                assert newer is not None
                self.assertEqual(notifications.get_notification_thread_snapshot(
                    f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                ), newer)
                self.assertEqual(newer.event.lifecycle["confirmation_downstream"]["run_id"], 2)

    def test_only_actionable_groups_keep_details_and_unsettled_strm_keeps_refresh(self):
        tokens = self._create(3)
        for token in tokens[1:]:
            organize_confirmations_repo.update_organize_confirmation(token, status="completed")
        confirmations.update_confirmation_lifecycle_downstream(
            tokens[1], chat_id="100", strm_status="完成", media_refresh="未启用或无目标",
        )
        confirmations.update_confirmation_lifecycle_downstream(
            tokens[2], chat_id="100", strm_status="已排队", media_refresh="等待 STRM 完成",
        )
        event = self._snapshot().event
        self.assertTrue(any(f"orgb:{tokens[0]}:d:" in action.callback_data for action in event.actions))
        self.assertFalse(any(f"orgb:{tokens[1]}:d:" in action.callback_data for action in event.actions))
        self.assertIn("媒体 2 · 整理完成\nSTRM：已排队\n媒体库刷新：等待 STRM 完成", render_event(event))
        self.assertNotIn("媒体 1 ·", render_event(event))
        self.assertTrue(any(action.label == "刷新摘要" for action in event.actions))
        assert isinstance(event.title, str)
        self.assertIn("待确认", event.title)

    def test_refresh_handoff_never_finishes_unsettled_or_failed_strm_and_closes_detail_in_place(self):
        token = self._create(1)[0]
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        self._callback(f"orgb:{token}:d:1")
        organize_confirmations_repo.update_organize_confirmation(token, status="completed")
        for strm, refresh in (("", "Jellyfin 已排队"), ("未完成", "Jellyfin 已排队"),
                              ("后台规格补全进行中", "Jellyfin 已排队"),
                              ("完成", "Jellyfin 已排队 / Emby 未完成"),
                              ("完成", "Jellyfin 已排队 / Emby 失败")):
            with self.subTest(strm=strm, refresh=refresh):
                confirmations.update_confirmation_lifecycle_downstream(
                    token, chat_id="100", strm_status=strm, media_refresh=refresh,
                )
                self.assertNotEqual(self._snapshot().event.title, "✅ 整理批次已完成")
                self.assertTrue(self._snapshot().event.actions)
        confirmations.update_confirmation_lifecycle_downstream(
            token, chat_id="100", strm_status="完成", media_refresh="Jellyfin 已排队 / Emby 已跳过",
        )
        event = self._snapshot().event
        self.assertEqual(event.title, "✅ 整理批次已完成")
        self.assertEqual(event.actions, ())
        self.assertEqual(event.lifecycle["confirmation_batch"]["detail_token"], "")
        notifications.drain_telegram_notifications(limit=1)
        self.sent.assert_called_once()
        self.assertEqual(self.edited.call_args.args[0].actions, ())
        self.assertEqual(self.edited.call_args.kwargs["message_id"], 77)

    def test_disabled_no_changes_and_rejected_handoffs_always_settle_confirmation(self):
        for stats, rules, configured, result, expected, partial in (
            ({"moved": 1}, OrganizeRules(link_strm=False), True, None, "未启用", False),
            ({"moved": 0}, OrganizeRules(link_strm=True), True, None, "无变更", False),
            ({"moved": 1}, OrganizeRules(link_strm=True), False, None, "启动失败", True),
            ({"moved": 1}, OrganizeRules(link_strm=True), True,
             {"ok": False, "error": "STRM 调度器正在停止"}, "启动失败", True),
            ({"moved": 1}, OrganizeRules(link_strm=True), True, {"ok": False}, "启动失败", True),
        ):
            with self.subTest(expected=expected, configured=configured):
                token = self._create(1)[0]
                organize_confirmations_repo.update_organize_confirmation(token, status="completed")
                values = {"GY_STRM_BASE_URL": "http://media.invalid", "STRM_ROOT": "/tmp/strm"} if configured else {}
                with patch("app.modules.organize.get", side_effect=lambda key, default="": values.get(key, default)), \
                        patch("app.modules.scheduler.get_scheduler") as scheduler:
                    scheduler.return_value.trigger.return_value = result
                    Organizer.trigger_post_actions(stats, rules, notify_result=False, notification_threads=[{
                        "topic": "confirmation", "thread_key": f"confirmation:{token}",
                        "token": token, "chat_id": "100", "topic_enabled": True,
                    }])
                downstream = json.loads(self._confirmation(token)["result_json"])["_downstream"]
                self.assertEqual(downstream["strm"], expected)
                self.assertEqual(downstream["partial"], partial)
                self.assertEqual(downstream["media_refresh"], "未触发")
                event = self._snapshot().event
                if partial:
                    self.assertIn(f"STRM：{expected}", render_event(event))
                    self.assertNotIn("媒体库刷新：未触发", render_event(event))
                else:
                    self.assertEqual(event.title, "✅ 整理批次已完成")
                    self.assertEqual(event.lines, ())

    def test_outbox_retries_failed_send_without_new_thread_and_rejects_stale_revision(self):
        tokens = self._create()
        self.sent.return_value = TelegramSendResult(False, status_code=503, error="unavailable")
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True))
        initial = self._snapshot()
        self.assertEqual(initial.status, "retry_wait")
        self.assertTrue(batch.publish_batch_summary(self.batch_id, chat_id="100"))
        self.assertEqual(self._snapshot().revision, initial.revision)
        self._review(tokens[0])
        self.assertFalse(batch.publish_batch_summary(self.batch_id, chat_id="100", expected_revision=initial.revision + 1))
        self.assertEqual(self._snapshot().revision, initial.revision)
        self.sent.return_value = TelegramSendResult(True, message_id=77)
        with db.get_conn() as conn:
            conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at=?", (db.now(),))
        notifications.drain_telegram_notifications(limit=1)
        self.assertEqual(self._snapshot().message_id, 77)
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM telegram_notification_outbox").fetchone()[0], 1)

    def test_confirmation_leases_update_one_batch_thread_but_cannot_cross_batch_or_chat(self):
        tokens = self._create()
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        self._create(1, start=10, chat_id="200")
        original_batch_id = self.batch_id
        self.batch_id = "b" * 32
        other_batch_id = self.batch_id
        self._create(1, start=20)
        self.batch_id = original_batch_id
        for token in tokens:
            confirmations.start_confirmation(token, 0, chat_id="100", dispatch=False)
        revisions = []
        for token in tokens:
            delivery = organize_confirmations_repo.claim_due_organize_confirmation_delivery(
                current_time=db.now(), stale_before=(datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"), token=token,
            )
            assert delivery is not None
            lease = (delivery["id"], delivery["lease_generation"])
            self.assertTrue(batch.publish_batch_summary(
                self.batch_id, chat_id="100", expected_confirmation_delivery=lease,
            ))
            revision = self._snapshot().revision
            revisions.append(revision)
            self.assertFalse(batch.publish_batch_summary(
                other_batch_id, chat_id="100", expected_confirmation_delivery=lease,
            ))
            self.assertFalse(batch.publish_batch_summary(
                self.batch_id, chat_id="200", expected_confirmation_delivery=lease,
            ))
            self.assertFalse(batch.publish_batch_summary(
                self.batch_id, chat_id="100", expected_confirmation_delivery=(lease[0], lease[1] + 1),
            ))
            self.assertFalse(batch.publish_batch_summary(
                self.batch_id, chat_id="100", expected_confirmation_delivery=lease, expected_revision=revision + 1,
            ))
            self.assertEqual(self._snapshot().revision, revision)
            self.assertTrue(organize_confirmations_repo.complete_organize_confirmation_delivery(
                lease[0], sent_at=db.now(), expected_lease_generation=lease[1],
            ))
            self.assertFalse(batch.publish_batch_summary(
                self.batch_id, chat_id="100", expected_confirmation_delivery=lease,
            ))
        self.assertEqual(self._snapshot().message_id, 77)
        self.assertEqual(self.sent.call_count, 1)
        self.assertEqual(revisions[0], revisions[1])
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM telegram_notification_outbox").fetchone()[0], 1)

    def test_leased_batch_thread_requires_actual_confirmation_payload_and_both_chats(self):
        first, _second = self._create()
        batch.publish_batch_summary(self.batch_id, chat_id="100", deliver_now=True)
        confirmations.start_confirmation(first, 0, chat_id="100", dispatch=False)
        delivery = organize_confirmations_repo.claim_due_organize_confirmation_delivery(
            current_time=db.now(), stale_before=(datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S"), token=first,
        )
        assert delivery is not None
        lease = (delivery["id"], delivery["lease_generation"])
        row = self._confirmation(first)
        initial = self._snapshot()
        for payload, confirmation_chat, delivery_chat in (
            ("{}", "100", "100"), ("[]", "100", "100"), ("invalid-json", "100", "100"),
            (json.dumps({"_confirmation_batch": "x" * 32}), "100", "100"),
            (row["payload_json"], "200", "100"), (row["payload_json"], "100", "200"),
        ):
            with self.subTest(payload=payload, confirmation_chat=confirmation_chat, delivery_chat=delivery_chat):
                with db.get_conn() as conn:
                    conn.execute("UPDATE organize_confirmations SET payload_json=?,chat_id=? WHERE token=?", (payload, confirmation_chat, first))
                    conn.execute("UPDATE organize_confirmation_delivery_outbox SET chat_id=? WHERE id=?", (delivery_chat, delivery["id"]))
                result = notifications.publish_notification_thread(
                    f"confirmation-batch:{self.batch_id}", NotificationEvent("不能越权改写"),
                    topic=NotificationTopic.CONFIRMATION, chat_id="100", deliver_now=False,
                    expected_confirmation_delivery=lease,
                )
                self.assertFalse(result)
                self.assertEqual(self._snapshot().revision, initial.revision)
                self.assertEqual(self._snapshot().event, initial.event)


class TelegramBatchRegistrationTests(IsolatedDatabaseTestCase):
    def test_registered_batch_callback_uses_existing_group_write_guard(self):
        class CallbackBot(FakeTelegramBot):
            def answer_callback_query(self, *args, **kwargs):
                pass

        bot = CallbackBot()
        values = {"TG_CHAT_ID": "-100", "TG_AGENT_ALLOWED_USER_IDS": "9"}
        with patch("app.bot.agent_adapter.AGENT_EXECUTOR.start", return_value=True), patch.object(
            handlers, "get", side_effect=lambda key, default="": values.get(key, default),
        ), patch("app.bot.agent_adapter.config.get", side_effect=lambda key, default="": values.get(key, default)), patch.object(
            handlers, "_handle_organize_batch_callback",
        ) as callback:
            handlers._register_commands(bot, fake_telebot_types())
            registered = next(handler for filters, handler in bot.callback_handlers
                              if filters["func"](SimpleNamespace(data="orgb:token:p:1")))
            call = SimpleNamespace(id="callback", data="orgb:token:p:1", from_user=SimpleNamespace(id=10),
                                   message=SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=77))
            registered(call)
            callback.assert_not_called()
            call.from_user.id = 9
            registered(call)
            callback.assert_called_once_with(bot, call)

    def test_batch_handler_only_acknowledges_and_reports_errors_without_direct_send_or_edit(self):
        bot = Mock()
        call = SimpleNamespace(id="callback", data="orgb:token:p:1", from_user=SimpleNamespace(id=9),
                               message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=77))
        with patch.object(batch, "handle_batch_callback", return_value="已刷新批次摘要") as callback:
            handlers._handle_organize_batch_callback(bot, call)
        callback.assert_called_once()
        self.assertEqual(callback.call_args.args, (call.data,))
        self.assertEqual((callback.call_args.kwargs["chat_id"], callback.call_args.kwargs["message_id"]), ("100", 77))
        bot.answer_callback_query.assert_called_once_with("callback", "已刷新批次摘要")
        bot.send_message.assert_not_called()
        bot.edit_message_text.assert_not_called()
