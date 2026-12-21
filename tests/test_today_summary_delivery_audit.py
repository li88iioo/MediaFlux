"""今日摘要的全量业务结果贯通 Agent 与原有主动通知队列。"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from app import database as db
from app.modules.media_subscription_notifications import today_summary
from app.modules import media_automation_rules as automation
from app.repositories import media_automation_rules as rules
from app.repositories import download_requests, local_media, rss
from tests.support import IsolatedDatabaseTestCase


class TodaySummaryDeliveryAuditTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        # 今日汇总应在规则实际到期时领取，避免测试执行时刻早于 21 点。
        self.clock = datetime.now().astimezone().replace(hour=21, minute=0, second=0, microsecond=0)
        self.stamp = self.clock.strftime("%Y-%m-%d 12:00:00")
        with db.get_conn() as conn:
            for table in (
                "media_automation_rules",
                "media_subscription_runs",
                "local_media_tasks",
                "rss_entries",
                "download_log",
            ):
                conn.execute(f"DELETE FROM {table}")
            # 今日较早的失败不能被后续80条成功挤出异常摘要。
            conn.execute(
                "INSERT INTO download_log(source,title,status,created_at) VALUES('qb','Earlier failure','failed',?)",
                (self.stamp,),
            )
            conn.executemany(
                "INSERT INTO download_log(source,title,status,created_at) VALUES('qb',?,'success',?)",
                [(f"Later success {i}", self.stamp) for i in range(80)],
            )

    @staticmethod
    def _rule(errors_only=False):
        return {
            "id": "audit-rule",
            "revision": 1,
            "settings": {"hour": 21, "minute": 0, "errors_only": errors_only},
        }

    def test_agent_and_daily_notification_use_the_same_complete_counts(self) -> None:
        result = today_summary()
        self.assertEqual(result["event_count"], 81)
        self.assertEqual(result["downloads"], {"success": 80, "failed": 1})
        delivery = automation._daily_summary(self._rule(), self.clock)
        event = delivery.notification
        assert event is not None
        fields = dict(event.fields)
        assert isinstance(fields["下载"], str)
        self.assertIn("成功 80", fields["下载"])
        self.assertIn("失败 1", fields["下载"])
        self.assertIn("全部", str(event.footer))
        self.assertNotIn("每类最多 50", str(event.footer))
        self.assertLessEqual(len(result["content_titles"]), 8)

    def test_midnight_does_not_mix_two_days_in_one_delivery(self):
        # 批次在昨晚领取，轮到日报时系统已跨过午夜。
        tick = (self.clock - timedelta(days=1)).replace(hour=23, minute=59, second=59)
        day = tick.date().isoformat()
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO download_log(source,title,status,created_at) VALUES('qb','昨日任务','cancelled',?)",
                (f"{day} 20:00:00",),
            )
        delivery = automation._daily_summary(self._rule(), tick)
        self.assertTrue(delivery.logical_key.endswith(day))
        assert delivery.notification is not None
        fields = dict(delivery.notification.fields)
        self.assertEqual(fields["日期"], day)
        self.assertEqual(fields["下载"], "取消 1")
        self.assertEqual(fields["相关作品"], "昨日任务")
        recovered = automation._daily_summary(self._rule(), tick + timedelta(hours=2))
        self.assertEqual(recovered.logical_key, delivery.logical_key)
        self.assertEqual(recovered.notification, delivery.notification)
        self.assertEqual(recovered.next_run_at, self.clock.isoformat())
        self.assertEqual(today_summary()["event_count"], 81)

    def test_errors_only_includes_older_failure_without_unrelated_titles(self) -> None:
        delivery = automation._daily_summary(self._rule(True), self.clock)
        event = delivery.notification
        assert event is not None
        self.assertEqual(delivery.importance, "error")
        self.assertEqual(dict(event.fields)["下载"], "失败 1")
        self.assertNotIn("相关作品", dict(event.fields))
        self.assertEqual(
            automation._daily_summary(self._rule(True), self.clock).logical_key,
            delivery.logical_key,
        )

    def test_daily_alert_includes_open_manual_reviews_and_unstamped_failures(self):
        source_id = local_media.create_local_media_source("测试来源", "default", "/fixture", "/fixture")
        for status in ("failed", "requires_manual", "waiting_stable"):
            task_id, _ = local_media.admit_local_media_task(source_id, "", f"/fixture/{status}")
            local_media.update_local_media_task(task_id, status=status, completed_at=None)
        download_requests.add_download_log("guangya", status="manual_review")
        download_requests.add_download_log("qb", status="cancelled")
        summary = today_summary()
        self.assertEqual(summary["local_media_tasks"], {"failed": 1, "attention": 1})
        self.assertEqual(summary["downloads"], {"success": 80, "failed": 1, "attention": 1, "cancelled": 1})
        event = automation._daily_summary(self._rule(True), self.clock).notification
        assert event is not None
        for label in ("本地整理", "下载"):
            self.assertCountEqual(str(dict(event.fields)[label]).split(" · "), ["失败 1", "需关注 1"])
        with db.get_conn() as conn:
            conn.execute("UPDATE local_media_tasks SET updated_at='2000-01-01 01:00:00'")
        self.assertEqual(today_summary()["local_media_tasks"], {})

    def test_uncertain_transfers_are_attention_not_failure_or_progress(self):
        request, _ = download_requests.create_share_transfer_request("today-share", title="转存")
        self.assertTrue(download_requests.finish_share_transfer_request(
            request, attempt=0, success=False, target_dir_id="10", target_dir_name="归档", title="转存",
            failure_status="manual_review",
        ))
        sid = rss.add_rss_subscription("测试", "https://example.invalid/feed")
        uncertain = []
        for code in ("guangya_outcome_unknown", "qb_outcome_unknown", "submission_outcome_unknown", "qb_rejected"):
            eid = int(rss.add_rss_entry_with_media(sid, code, code)["id"])
            rss.record_rss_entry_failure(eid, code, False)
            if code != "qb_rejected":
                uncertain.append(eid)
        summary = today_summary()
        self.assertEqual(summary["downloads"], {"success": 80, "failed": 1, "attention": 1})
        self.assertEqual(summary["rss_entries"], {"attention": 3, "failed": 1})
        event = automation._daily_summary(self._rule(True), self.clock).notification
        assert event is not None
        self.assertIn("需关注 1", str(dict(event.fields)["下载"]))
        self.assertIn("需关注 3", str(dict(event.fields)["RSS"]))
        self.assertEqual(rss.update_rss_entries_processed(uncertain, True), 3)
        self.assertEqual(today_summary()["rss_entries"], {"skipped": 3, "failed": 1})

    def test_rss_accepted_entry_uses_its_own_delivery_outcome(self):
        sid = rss.add_rss_subscription("测试", "https://example.invalid/feed")
        eid = int(rss.add_rss_entry_with_media(sid, "第一集", "episode")["id"])
        self.assertTrue(rss.claim_rss_entry(eid))
        rss.bind_rss_entry_download(eid, "today-rss", "guangya")
        request, _ = download_requests.create_download_request("today-rss", "magnet", initial_targets="both")
        download_requests.update_download_request(request, status="submitted", gy_status="submitted", qb_status="failed")
        self.assertEqual(today_summary()["rss_entries"], {"downloaded": 1})
        download_requests.update_download_request(request, status="completed", gy_status="completed", organize_status="failed")
        entry = rss.get_rss_entry(eid)
        assert entry is not None
        self.assertTrue(entry["delivery_failed"])
        self.assertEqual(today_summary()["rss_entries"], {"failed": 1})
        download_requests.update_download_request(request, organize_status="completed")
        self.assertEqual(today_summary()["rss_entries"], {"downloaded": 1})

    def test_repeat_tick_hands_complete_summary_to_existing_center_only_once(
        self,
    ) -> None:
        rule = rules.save_rule(
            "audit-owner",
            kind="daily_summary",
            settings=self._rule(True)["settings"],
            enabled=True,
            next_run_at=self.clock.isoformat(),
        )
        with (
            patch.object(automation, "is_agent_enabled", return_value=True),
            patch.object(
                automation,
                "_authorized_notification_chat",
                return_value="synthetic-chat",
            ),
            patch.object(
                automation,
                "publish_notification_event",
                return_value=Mock(status="queued"),
            ) as publish,
        ):
            self.assertEqual(automation.drain_automation_rules(now=self.clock), 1)
            self.assertEqual(automation.drain_automation_rules(now=self.clock), 0)
        publish.assert_called_once()
        assert rule is not None
        self.assertIn(rule["id"], publish.call_args.args[0])
        self.assertEqual(dict(publish.call_args.args[1].fields)["下载"], "失败 1")
        self.assertFalse(publish.call_args.kwargs["deliver_now"])
