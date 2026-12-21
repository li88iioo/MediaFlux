"""媒体追更通知规则、原子 outbox、重试与恢复回归。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from unittest.mock import patch

from tests.support import seed_media_subscription_candidates
from app import database as db
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.modules.media_subscription_notifications import (
    drain_media_subscription_notifications,
)
from app.notifier import TelegramSendResult, render_event
from app.repositories.media_experience import (
    claim_due_notifications,
    get_notification_rule,
    list_notification_outbox,
    mark_notification_sent,
    recover_notifications,
    retry_notification,
    set_notification_rule,
)
from tests.support import IsolatedDatabaseTestCase


class MediaSubscriptionNotificationTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM media_subscription_notification_outbox")
            conn.execute("DELETE FROM telegram_notification_outbox")
            conn.execute("DELETE FROM media_subscription_notification_rules")
            conn.execute("DELETE FROM media_subscription_runs")
            conn.execute("DELETE FROM media_subscriptions")
        self.sid = media_subscriptions_repo.add_media_subscription(
            provider="tmdb",
            external_id="54321",
            tmdb_id="54321",
            media_type="tv",
            title="安全追更标题",
            original_title="PRIVATE ORIGINAL",
            year="2026",
            poster_key="/private/poster.jpg",
            action="confirm",
            download_target="guangya",
            sites=("mikan",),
            enabled=True,
        )

    def _enable_rule(self, **updates: bool) -> None:
        current = get_notification_rule(self.sid)
        assert current is not None
        result = set_notification_rule(
            self.sid,
            expected_rule_revision=int(current["revision"]),
            expected_subscription_revision=int(current["subscription_revision"]),
            updates={"enabled": True, **updates},
        )
        assert (result) is not None

    def _finalize(
        self, *, status: str = "missing", missing_count: int = 1,
        payload: dict | None = None, summary: str = "检查完成",
        expected_count: int = 10, local_count: int | None = None,
        candidate_ids: tuple[int, ...] = (),
    ) -> int:
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(self.sid, "manual")
        assert (run_id) is not None
        get_media_subscription_result = media_subscriptions_repo.get_media_subscription(self.sid)
        assert get_media_subscription_result is not None
        revision = int(get_media_subscription_result["revision"])
        committed = media_subscriptions_repo.finalize_media_subscription_check(
            self.sid,
            run_id,
            status=status,
            run_status=status,
            summary=summary,
            payload=payload or {"status": status},
            interval_minutes=60,
            expected_count=expected_count,
            local_count=expected_count - missing_count if local_count is None else local_count,
            missing_count=missing_count,
            missing_json="[]",
            result_json="{}",
            subscription_revision=revision,
            notification_candidate_ids=candidate_ids,
        )
        self.assertTrue(committed)
        return run_id

    def test_disabled_rule_does_not_enqueue(self) -> None:
        self._finalize()
        self.assertEqual(list_notification_outbox(), [])

    def test_finalize_enqueues_once_in_committed_transaction(self) -> None:
        self._enable_rule(notify_on_missing=True)
        run_id = self._finalize()
        rows = list_notification_outbox()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_key"], f"media-subscription-run:{run_id}:missing")
        self.assertEqual(rows[0]["status"], "pending")

        get_media_subscription_result_2 = media_subscriptions_repo.get_media_subscription(self.sid)
        assert get_media_subscription_result_2 is not None
        revision = int(get_media_subscription_result_2["revision"])
        duplicate = media_subscriptions_repo.finalize_media_subscription_check(
            self.sid,
            run_id,
            status="missing",
            run_status="missing",
            summary="迟到结果",
            payload={},
            interval_minutes=60,
            expected_count=10,
            local_count=9,
            missing_count=1,
            missing_json="[]",
            result_json="{}",
            subscription_revision=revision,
        )
        self.assertFalse(duplicate)
        self.assertEqual(len(list_notification_outbox()), 1)

    def test_stale_run_does_not_enqueue(self) -> None:
        self._enable_rule(notify_on_missing=True)
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(self.sid, "manual")
        assert (run_id) is not None
        get_media_subscription_result_3 = media_subscriptions_repo.get_media_subscription(self.sid)
        assert get_media_subscription_result_3 is not None
        old_revision = int(get_media_subscription_result_3["revision"])
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscriptions SET revision=revision+1,status='new' WHERE id=?",
                (self.sid,),
            )
        committed = media_subscriptions_repo.finalize_media_subscription_check(
            self.sid,
            run_id,
            status="missing",
            run_status="missing",
            summary="旧结果",
            payload={},
            interval_minutes=60,
            expected_count=1,
            local_count=0,
            missing_count=1,
            missing_json="[]",
            result_json="{}",
            subscription_revision=old_revision,
        )
        self.assertFalse(committed)
        self.assertEqual(list_notification_outbox(), [])

    def test_failure_event_is_enqueued_without_error_body(self) -> None:
        self._enable_rule(notify_on_error=True)
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(self.sid, "manual")
        assert (run_id) is not None
        get_media_subscription_result_4 = media_subscriptions_repo.get_media_subscription(self.sid)
        assert get_media_subscription_result_4 is not None
        revision = int(get_media_subscription_result_4["revision"])
        self.assertTrue(media_subscriptions_repo.fail_media_subscription_check(
            self.sid,
            run_id,
            interval_minutes=60,
            error="PRIVATE traceback /private/path token=SECRET",
            subscription_revision=revision,
        ))
        row = list_notification_outbox()[0]
        self.assertEqual(row["event_type"], "error")
        self.assertNotIn("PRIVATE traceback", row["payload_json"])
        self.assertNotIn("SECRET", row["payload_json"])

    def test_recovered_check_notifies_once_and_new_check_can_claim(self) -> None:
        self._enable_rule(notify_on_error=True)
        with patch.object(media_subscriptions_repo, "now", return_value="2000-01-01 00:00:00"):
            self._finalize(status="satisfied", missing_count=0)
        last_completed = media_subscriptions_repo.get_media_subscription(self.sid)
        assert last_completed is not None
        interrupted = media_subscriptions_repo.claim_media_subscription_check_run(self.sid, "manual")
        assert interrupted is not None
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscriptions SET updated_at=datetime('now','localtime','-31 minutes') WHERE id=?",
                (self.sid,),
            )

        self.assertEqual(media_subscriptions_repo.recover_stale_media_subscription_checks(), 1)
        recovered = media_subscriptions_repo.get_media_subscription(self.sid)
        assert recovered is not None
        self.assertEqual(recovered["status"], "error")
        self.assertEqual(recovered["last_checked_at"], last_completed["last_checked_at"])
        self.assertEqual(recovered["local_count"], last_completed["local_count"])
        replacement = media_subscriptions_repo.claim_media_subscription_check_run(self.sid, "scheduler")
        self.assertIsNotNone(replacement)
        self.assertNotEqual(interrupted, replacement)
        self.assertEqual(media_subscriptions_repo.recover_stale_media_subscription_checks(), 0)
        self.assertFalse(media_subscriptions_repo.fail_media_subscription_check(
            self.sid, interrupted, interval_minutes=60, error="迟到的旧检查", subscription_revision=recovered["revision"],
        ))
        runs = media_subscriptions_repo.list_media_subscription_runs(subscription_id=self.sid)
        self.assertEqual([(row["id"], row["status"]) for row in runs[:2]], [
            (replacement, "running"), (interrupted, "failed"),
        ])

        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id", return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(ok=True, message_id=51),
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())
            self.assertTrue(drain_media_subscription_notifications())
        send.assert_called_once()
        event, = list_notification_outbox()
        self.assertEqual((event["run_id"], event["event_type"], event["status"]), (interrupted, "error", "sent"))
        body = render_event(send.call_args.args[0])
        self.assertIn("追更检查异常", body)
        self.assertIn("安全追更标题", body)

    def test_drain_success_is_idempotent_and_safe(self) -> None:
        self._enable_rule(notify_on_missing=True)
        self._finalize()
        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id",
            return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(ok=True, message_id=51),
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())
            self.assertTrue(drain_media_subscription_notifications())
        send.assert_called_once()
        body = render_event(send.call_args.args[0])
        self.assertIn("安全追更标题", body)
        self.assertNotIn("PRIVATE", body)
        self.assertEqual(list_notification_outbox()[0]["status"], "sent")

    def test_satisfied_notifications_preserve_inventory_coverage(self) -> None:
        self._enable_rule(notify_on_satisfied=True)
        for expected, local, inflight in ((10, 8, 2), (10, 9, 1), (10, 10, 0), (0, 0, 0)):
            self._finalize(status="satisfied", missing_count=0, expected_count=expected,
                           local_count=local, payload={"inflight_count": inflight})
        rows = sorted(list_notification_outbox(), key=lambda row: row["id"])
        # 模拟升级前已入队、尚未投递的满足通知。
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscription_notification_outbox "
                "SET payload_json=json_remove(payload_json, '$.inflight_count') WHERE event_key=?",
                (rows[1]["event_key"],),
            )

        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id", return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(ok=True, message_id=52),
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())
            self.assertTrue(drain_media_subscription_notifications())

        self.assertEqual(len(send.call_args_list), 4)
        inflight, legacy, library, unaired = (render_event(call.args[0]) for call in send.call_args_list)
        self.assertEqual(json.loads(rows[0]["payload_json"])["inflight_count"], 2)
        self.assertIn("8/10 项", inflight)
        self.assertIn("等待入库", inflight)
        self.assertIn("2 项", inflight)
        self.assertIn("9/10 项", legacy)
        self.assertIn("入库状态待核对", legacy)
        self.assertNotIn("媒体库已收录", legacy)
        self.assertIn("10/10 项", library)
        self.assertIn("媒体库已收录", library)
        self.assertNotIn("等待入库", library)
        self.assertIn("当前没有检测到缺失内容", unaired)
        self.assertNotIn("媒体库已收录", unaired)
        self.assertEqual({row["status"] for row in list_notification_outbox()}, {"sent"})

    def test_inconclusive_uses_error_rule_and_sends_safe_reason(self) -> None:
        self._enable_rule(notify_on_error=True)
        self._finalize(
            status="inconclusive", missing_count=0,
            summary="Jellyfin 连接失败，请检查媒体库映射",
        )
        rows = list_notification_outbox()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_type"], "inconclusive")

        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id",
            return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(ok=True, message_id=53),
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())

        body = render_event(send.call_args.args[0])
        self.assertIn("追更检查无法得出结论", body)
        self.assertIn("Jellyfin 连接失败", body)

    def test_missing_payload_preserves_candidates_and_auto_submission(self) -> None:
        self._enable_rule(notify_on_missing=True)
        self._finalize(payload={
            "status": "missing",
            "action": "auto",
            "candidate_count": 4,
            "auto_submitted": 2,
        })
        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id",
            return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(ok=True, message_id=54),
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())

        body = render_event(send.call_args.args[0])
        self.assertIn("追更已自动提交下载", body)
        self.assertIn("- <b>🎯 候选：</b> 4 个", body)
        self.assertIn("- <b>🚀 已提交：</b> 2 项", body)

    def test_essential_level_only_notifies_when_mixed_receipts_need_review(self) -> None:
        self._enable_rule()
        payload = {
            "action": "auto", "candidate_count": 6, "auto_submitted": 2,
            "auto_existing": 1, "auto_pending": 3,
        }
        with (
            patch("app.modules.telegram_notification_policy.notification_level", return_value="essential"),
            patch("app.modules.telegram_notification_center.notification_target_chat_id", return_value="100"),
            patch(
                "app.modules.telegram_notification_center.send_event_result",
                return_value=TelegramSendResult(ok=True, message_id=54),
            ) as send,
        ):
            self._finalize(missing_count=6, payload=payload)
            self.assertTrue(drain_media_subscription_notifications())
            send.assert_not_called()
            self._finalize(missing_count=7, payload={**payload, "auto_review": 1})
            self.assertTrue(drain_media_subscription_notifications())

        send.assert_called_once()
        event = send.call_args.args[0]
        self.assertIn("追更下载需要处理", render_event(event))
        self.assertEqual(dict(event.fields)["已提交"], "2 项")
        self.assertEqual(dict(event.fields)["已有下载请求"], "1 项")
        self.assertEqual(dict(event.fields)["提交处理中"], "3 项")
        self.assertEqual(dict(event.fields)["需处理"], "1 项")

    def test_missing_notices_distinguish_scope_from_inventory(self):
        self._enable_rule(notify_on_missing=True)
        for action, scope, hint in (
            ("notify", "not_run", "仅通知"),
            ("confirm", "unavailable", "未能核实"),
            ("confirm", "partial", "部分"),
            ("confirm", "complete", "未找到可用候选"),
        ):
            with self.subTest(scope=scope), patch(
                "app.modules.telegram_notification_center.notification_target_chat_id", return_value="100",
            ), patch(
                "app.modules.telegram_notification_center.send_event_result",
                return_value=TelegramSendResult(ok=True, message_id=55),
            ) as send:
                self._finalize(payload={"action": action, "search_status": scope, "unverified_air_date_count": 2})
                self.assertTrue(drain_media_subscription_notifications())
                body = render_event(send.call_args.args[0])
                self.assertIn(hint, body)
                self.assertIn("2 集播出日期", body)
                if scope != "complete":
                    self.assertNotIn("未找到可用候选", body)

    def _pending_candidates(self):
        self._enable_rule(notify_on_missing=True)
        seed_media_subscription_candidates(
            self.sid, "tmdb:54321:tv:S01E01", season=1, episode=1,
            candidates=[{"result_id": f"id{i}", "site_id": "mikan", "title": f"资源{i}",
                         "download_state": "available"} for i in range(3)],
            expires_at="2099-01-01 00:00:00",
        )
        self._finalize(payload={"action": "confirm", "candidate_count": 3})

    def test_deleted_subscription_cannot_prompt_for_confirmation(self):
        self._pending_candidates()
        self.assertTrue(media_subscriptions_repo.delete_media_subscription(self.sid))
        self.assertEqual(claim_due_notifications(), [])
        self.assertEqual(list_notification_outbox()[0]["status"], "discarded")

    def test_unrelated_episode_cannot_revive_an_expired_candidate_notice(self):
        from app.indexers.models import AggregatedIndexerResult, IndexerItem
        from app.modules.media_subscriptions import MediaSubscriptionService, _ExpectedMedia
        from tests.test_media_subscriptions import check_resource_candidates

        self._enable_rule(notify_on_missing=True)
        service = MediaSubscriptionService()
        row = media_subscriptions_repo.get_media_subscription(self.sid)
        runs = []
        for episode in (1, 2):
            number = f"S01E{episode:02d}"
            target = _ExpectedMedia(f"tmdb:54321:tv:S01E{episode:03d}", season=1, episode=episode)
            item = IndexerItem(
                "mikan", "蜜柑", f"安全追更标题 (2026) {number} 1080p WEB-DL",
                result_id=f"episode-candidate-{episode}", download_state="ready", download_kinds=("magnet",),
                match_reasons=("title_exact", "year_match"), relevance_score=99,
            )
            response = AggregatedIndexerResult(
                query="安全追更标题", page=1, items=[item], sites_attempted=("mikan",), sites_succeeded=("mikan",),
            )
            with patch("app.modules.media_subscriptions.get_indexer_service") as indexer, patch.object(
                service, "_search_resources", return_value=response,
            ):
                indexer.return_value.site_ids_for_scope.return_value = ["mikan"]
                result = asyncio.run(check_resource_candidates(service, row, {}, [target]))
                self.assertEqual(result["candidate_count"], 1)
            runs.append(max(row["id"] for row in list_notification_outbox()))
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscription_candidates SET status='dismissed' WHERE episode=1")
        self.assertEqual([r["id"] for r in claim_due_notifications()], runs[1:])

    def test_candidate_expiration_after_telegram_handoff_prevents_late_prompt(self):
        from app.modules import telegram_notification_center as center
        from app.repositories import telegram_notifications as telegram

        self._pending_candidates()
        with patch.object(center, "notification_target_chat_id", return_value="100"), patch.object(
            center._dispatch_stop, "is_set", return_value=True
        ):
            self.assertTrue(drain_media_subscription_notifications())
        with db.get_conn() as conn:
            key = conn.execute("SELECT event_key FROM telegram_notification_outbox "
                               "WHERE topic='media_subscription' AND status='pending'").fetchone()[0]
            conn.execute("UPDATE media_subscription_candidates SET expires_at='2020-01-01 00:00:00'")
        self.assertEqual(telegram.claim_due_notifications(event_key=key), [])
        row = telegram.get_notification(key)
        assert row is not None
        self.assertEqual(row["status"], "suppressed")

    def test_candidate_count_tracks_original_group_through_handoff_and_telegram_retry(self):
        from app.modules import telegram_notification_center as center
        from app.repositories import telegram_notifications as telegram

        self._enable_rule(notify_on_missing=True)
        ids = seed_media_subscription_candidates(
            self.sid, "tmdb:54321:tv:S01E01", season=1, episode=1,
            candidates=[{"result_id": f"r{i}", "title": f"资源{i}"} for i in range(5)],
            expires_at="2099-01-01 00:00:00",
        )
        # 最后一项来自其它检索，不能抵消本轮失效的候选。
        self._finalize(payload={"action": "confirm", "candidate_count": 4}, candidate_ids=tuple(ids[:4]))
        media_subscriptions_repo.update_media_subscription_candidate(ids[0], status="dismissed")
        with patch.object(center, "notification_target_chat_id", return_value="100"), patch.object(
            center._dispatch_stop, "is_set", return_value=True,
        ):
            self.assertTrue(drain_media_subscription_notifications())
        with db.get_conn() as conn:
            queued = conn.execute("SELECT * FROM telegram_notification_outbox WHERE topic='media_subscription'").fetchone()
            conn.execute("UPDATE media_subscription_candidates SET expires_at='2000-01-01' WHERE id=?", (ids[1],))
        key = queued["event_key"]
        with patch.object(center, "send_event_result", side_effect=[
            TelegramSendResult(ok=False, error="rate limited", status_code=429, retry_after_seconds=60),
            TelegramSendResult(ok=True, message_id=77),
        ]) as send:
            self.assertFalse(center.drain_telegram_notifications(event_key=key))
            media_subscriptions_repo.update_media_subscription_candidate(ids[2], status="submitted")
            self.assertFalse(center.drain_telegram_notifications(event_key=key))
            send.assert_called_once()
            with db.get_conn() as conn:
                conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at=? WHERE event_key=?", (db.now(), key))
            self.assertTrue(center.drain_telegram_notifications(event_key=key))
        events = [center.deserialize_notification_event(queued["event_json"]), *(call.args[0] for call in send.call_args_list)]
        self.assertEqual([dict(event.fields)["候选"] for event in events], ["3 个", "2 个", "1 个"])
        delivered = telegram.get_notification(key)
        assert delivered is not None
        self.assertEqual((delivered["status"], delivered["message_id"], delivered["chat_id"]), ("sent", 77, "100"))
        self.assertEqual(delivered["revision"], delivered["delivered_revision"])
        self.assertEqual(json.loads(list_notification_outbox()[0]["payload_json"])["candidate_count"], 4)

    def test_missing_confirm_candidates_are_reported_as_actionable(self) -> None:
        self._pending_candidates()
        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id",
            return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(ok=True, message_id=55),
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())

        body = render_event(send.call_args.args[0])
        self.assertIn("追更候选待确认", body)
        self.assertIn("- <b>🎯 候选：</b> 3 个", body)
        self.assertIn("媒体追更中确认", body)

    def test_notification_title_is_escaped_for_telegram_html(self) -> None:
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscriptions SET title=? WHERE id=?",
                ("<b>伪装 & <broken", self.sid),
            )
        self._enable_rule(notify_on_missing=True)
        self._finalize()
        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id",
            return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(ok=True, message_id=52),
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())
        body = render_event(send.call_args.args[0])
        self.assertIn("&lt;b&gt;伪装 &amp;", body)
        self.assertIn("&lt;broken", body)
        self.assertNotIn("伪装 & <broken", body)
        self.assertNotIn("<broken", body)

    def test_notification_level_suppression_consumes_legacy_outbox(self) -> None:
        self._enable_rule(notify_on_satisfied=True)
        self._finalize(status="satisfied", missing_count=0)
        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id",
            return_value="100",
        ), patch(
            "app.modules.telegram_notification_policy.config.get_bool",
            return_value=True,
        ), patch(
            "app.modules.telegram_notification_policy.config.get",
            return_value="essential",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
        ) as send:
            self.assertTrue(drain_media_subscription_notifications())

        send.assert_not_called()
        self.assertEqual(list_notification_outbox()[0]["status"], "sent")
        with db.get_conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM telegram_notification_outbox"
            ).fetchone()[0]
        self.assertEqual(total, 0)

    def test_retry_after_recovery_uses_lease_fence(self) -> None:
        self._enable_rule(notify_on_missing=True)
        self._finalize()
        first = claim_due_notifications(limit=1)[0]
        first_generation = int(first["lease_generation"])
        self.assertEqual(recover_notifications(), 0)
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE media_subscription_notification_outbox "
                "SET lease_until='2000-01-01 00:00:00' WHERE id=?",
                (first["id"],),
            )
        self.assertEqual(recover_notifications(), 1)
        second = claim_due_notifications(limit=1)[0]
        second_generation = int(second["lease_generation"])
        self.assertGreater(second_generation, first_generation)
        self.assertFalse(mark_notification_sent(
            first["id"], lease_generation=first_generation
        ))
        self.assertEqual(
            retry_notification(
                first["id"],
                lease_generation=first_generation,
                error="late worker",
            ),
            "stale",
        )
        self.assertTrue(mark_notification_sent(
            second["id"], lease_generation=second_generation
        ))

    def test_retry_respects_telegram_retry_after(self) -> None:
        self._enable_rule(notify_on_missing=True)
        self._finalize()
        with patch(
            "app.modules.telegram_notification_center.notification_target_chat_id",
            return_value="100",
        ), patch(
            "app.modules.telegram_notification_center.send_event_result",
            return_value=TelegramSendResult(
                ok=False, error="rate limited", status_code=429,
                retry_after_seconds=120
            ),
        ):
            # 订阅事务 outbox 只负责可靠移交；Telegram 重试由统一 outbox 接管。
            self.assertTrue(drain_media_subscription_notifications())
        transaction_row = list_notification_outbox()[0]
        self.assertEqual(transaction_row["status"], "sent")
        with db.get_conn() as conn:
            row = dict(conn.execute(
                "SELECT * FROM telegram_notification_outbox"
            ).fetchone())
        self.assertEqual(row["status"], "retry_wait")
        self.assertEqual(int(row["attempts"]), 1)
        self.assertEqual(row["last_error"], "rate limited")
        next_at = datetime.strptime(row["next_attempt_at"], "%Y-%m-%d %H:%M:%S")
        updated = datetime.strptime(row["updated_at"], "%Y-%m-%d %H:%M:%S")
        self.assertGreaterEqual((next_at - updated).total_seconds(), 120)

    def test_scheduler_drains_subscription_transaction_outbox(self) -> None:
        from app.modules.scheduler import STRMScheduler

        with patch(
            "app.modules.media_subscription_notifications.drain_media_subscription_notifications"
        ) as media:
            STRMScheduler._drain_notification_outbox()
        media.assert_called_once_with(limit=20)

    def test_scheduler_recovers_subscription_transaction_outbox(self) -> None:
        from app.modules.scheduler import STRMScheduler

        with patch(
            "app.modules.media_subscription_notifications.recover_media_subscription_notifications"
        ) as media:
            STRMScheduler._recover_notification_outbox()
        media.assert_called_once_with()
