"""看板订阅统计与媒体追更工作流状态的回归测试。

覆盖两个真实观察到的问题：
- 顶栏「订阅」只统计 RSS 源，漏掉媒体追更订阅
- 准入已完成但下载请求行仍停在 submitted 时，订阅永远显示「已推送」
"""
from __future__ import annotations

from app import database as db
from app.modules.media_subscriptions import MediaSubscriptionService
from app.repositories import download_requests as downloads
from app.repositories import media_subscriptions as subscriptions
from tests.support import (
    IsolatedDatabaseTestCase,
    assert_present,
    seed_media_subscription_candidates,
)


class AutomationSubscriptionCountTests(IsolatedDatabaseTestCase):
    """看板「订阅」必须是全站订阅总量。"""

    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM rss_items")
            conn.execute("DELETE FROM media_subscriptions")

    @staticmethod
    def _add_media_subscription(title: str, tmdb_id: str, *, enabled: int = 1) -> None:
        stamp = db.now()
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO media_subscriptions(tmdb_id,media_type,title,enabled,"
                "created_at,updated_at) VALUES(?,'tv',?,?,?,?)",
                (tmdb_id, title, enabled, stamp, stamp),
            )

    def test_media_subscriptions_are_counted_in_the_total(self):
        self._add_media_subscription("师兄啊师兄", "218642")
        self._add_media_subscription("光阴之外", "281233")

        summary = db.get_dashboard_automation_summary()

        self.assertEqual(summary["rss_subscriptions"], 0)
        self.assertEqual(summary["media_subscriptions"], 2)
        self.assertEqual(summary["subscriptions_total"], 2)

    def test_disabled_media_subscriptions_are_excluded(self):
        self._add_media_subscription("已暂停", "1", enabled=0)

        summary = db.get_dashboard_automation_summary()

        self.assertEqual(summary["media_subscriptions"], 0)
        self.assertEqual(summary["subscriptions_total"], 0)

    def test_total_covers_both_kinds(self):
        self._add_media_subscription("师兄啊师兄", "218642")
        stamp = db.now()
        with db.get_conn() as conn:
            conn.execute(
                "INSERT INTO rss_items(name,urls,enabled,created_at,updated_at) VALUES(?,?,1,?,?)",
                ("动漫源", "https://example.invalid/rss", stamp, stamp),
            )

        summary = db.get_dashboard_automation_summary()

        self.assertEqual(summary["rss_subscriptions"], 1)
        self.assertEqual(summary["media_subscriptions"], 1)
        self.assertEqual(summary["subscriptions_total"], 2)


class SubscriptionWorkflowTerminalAdmissionTests(IsolatedDatabaseTestCase):
    """终态准入不得继续占用「进行中」工作流。"""

    media_key = "tmdb:218642:tv:S01E154"

    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM media_download_admissions")
            conn.execute("DELETE FROM media_subscription_candidates")
            conn.execute("DELETE FROM download_requests")
            conn.execute("DELETE FROM media_subscriptions")
        stamp = db.now()
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO media_subscriptions(tmdb_id,media_type,title,enabled,"
                "status,missing_count,created_at,updated_at) "
                "VALUES('218642','tv','师兄啊师兄',1,'satisfied',0,?,?)",
                (stamp, stamp),
            )
            assert cur.lastrowid is not None
            self.subscription_id = cur.lastrowid

    def _candidate(self, result_id: str) -> int:
        [candidate_id] = seed_media_subscription_candidates(
            self.subscription_id, self.media_key, season=1, episode=154,
            candidates=[{"result_id": result_id, "site_id": "mikan", "title": "S01E154", "download_state": "ready"}],
            expires_at="2099-01-01 00:00:00",
        )
        return candidate_id

    def _admission(
        self, admission_status: str, request_status: str, *, candidate_id: int | None = None,
    ) -> tuple[int, int]:
        stamp = db.now()
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO download_requests(request_key,kind,title,status,gy_status,targets,created_at,updated_at) "
                "VALUES(?,'magnet','师兄啊师兄 S01E154',?,?,'guangya',?,?)",
                (f"key-{admission_status}-{stamp}", request_status, request_status, stamp, stamp),
            )
            assert cur.lastrowid is not None
            request_id = cur.lastrowid
            cur = conn.execute(
                "INSERT INTO media_download_admissions(media_key,tmdb_id,media_type,"
                "season,episode,subscription_id,request_id,candidate_id,target_scope,status,created_at,updated_at) "
                "VALUES(?,'218642','tv',1,154,?,?,?,'guangya',?,?,?)",
                (self.media_key, self.subscription_id, request_id, candidate_id, admission_status, stamp, stamp),
            )
            assert cur.lastrowid is not None
            if candidate_id:
                conn.execute("UPDATE media_subscription_candidates SET status='submitted',request_id=? WHERE id=?",
                             (request_id, candidate_id))
            return request_id, cur.lastrowid

    def _workflow(self):
        return subscriptions.list_media_subscription_workflows([self.subscription_id])[self.subscription_id]

    def test_completed_admission_with_stale_request_reports_no_active_work(self):
        self._admission("completed", "submitted")

        workflow = self._workflow()

        self.assertEqual(workflow["submitted_count"], 0)
        self.assertEqual(workflow["downloading_count"], 0)
        self.assertEqual(workflow["processing_count"], 0)

    def test_released_and_cancelled_admissions_are_terminal_too(self):
        for status in ("released", "cancelled"):
            with self.subTest(admission_status=status):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM media_download_admissions")
                    conn.execute("DELETE FROM download_requests")
                self._admission(status, "submitted")

                self.assertEqual(self._workflow()["submitted_count"], 0)

    def test_in_flight_admission_is_still_reported(self):
        self._admission("submitted", "submitted")

        self.assertEqual(self._workflow()["submitted_count"], 1)

    def test_failed_admission_is_still_reported(self):
        self._admission("failed", "failed")

        self.assertEqual(self._workflow()["failed_count"], 1)

    def test_downloading_admission_is_still_reported(self):
        self._admission("downloading", "downloading")

        self.assertEqual(self._workflow()["downloading_count"], 1)

    def test_cleared_review_requires_a_confirmed_single_target_admission(self):
        service = MediaSubscriptionService()
        candidate_id = self._candidate("historical-confirmed")
        request_id, admission_id = self._admission("completed", "manual_review", candidate_id=candidate_id)
        downloads.update_download_request(request_id, error="旧下载回执未核验")
        subscriptions.update_media_download_admission(admission_id, error="旧准入提示", completed_at=db.now())
        subscriptions.update_media_subscription_config(self.subscription_id, enabled=False)
        self.assertEqual(self._workflow()["review_request_ids"], [request_id])
        self.assertEqual(downloads.clear_download_request_attentions([request_id])["cleared"], [request_id])

        workflow = service.get_subscription(self.subscription_id)["workflow"]
        self.assertEqual((workflow["primary"], workflow["active_count"]), ("paused", 0))
        self.assertEqual((workflow["attention_reasons"], workflow["review_request_ids"]), ([], []))
        [candidate] = service.list_candidates(self.subscription_id)
        delivery = candidate["delivery"]
        self.assertEqual((delivery["phase"], delivery["request_status"], delivery["error"]),
                         ("completed", "manual_review", ""))
        self.assertEqual(delivery["request_id"], request_id)
        self.assertEqual(assert_present(downloads.get_download_request(request_id))["error"], "旧下载回执未核验")

        for case in ("unverified", "other_backend", "target_failed"):
            with self.subTest(case=case):
                subscriptions.update_media_download_admission(
                    admission_id, status="processing" if case == "unverified" else "completed",
                )
                downloads.update_download_request(
                    request_id, targets="both" if case == "other_backend" else "guangya",
                    qb_status="outcome_unknown" if case == "other_backend" else "",
                    gy_status="failed" if case == "target_failed" else "manual_review",
                )
                with db.get_conn() as conn:
                    conn.execute("UPDATE media_download_admissions SET target_scope=? WHERE id=?",
                                 ("both" if case == "other_backend" else "guangya", admission_id))
                [candidate] = service.list_candidates(self.subscription_id)
                self.assertIn(candidate["delivery"]["phase"], {"manual_review", "failed"})
                workflow = self._workflow()
                self.assertEqual(workflow["manual_review_count"] + workflow["failed_count"], 1)

    def test_skipped_organize_with_failed_strm_keeps_admission_until_media_is_verified(self):
        candidate_id = self._candidate("skipped-delivery")
        request_id, admission_id = self._admission("processing", "completed", candidate_id=candidate_id)
        replacement_id = self._candidate("would-be-repeat-download")
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET action='auto',status='satisfied' WHERE id=?", (self.subscription_id,))
        reason = "本次自动整理已跳过，文件保留在来源目录"
        downloads.update_download_request_and_sync_media_admission(
            request_id, organize_status="skipped", organize_started=1, organize_error=reason,
        )
        original = next(row for row in MediaSubscriptionService().list_candidates(self.subscription_id)
                        if row["id"] == candidate_id)
        self.assertEqual((original["delivery"]["phase"], original["delivery"]["error"]), ("organize_skipped", reason))
        workflow = MediaSubscriptionService().get_subscription(self.subscription_id)["workflow"]
        self.assertEqual((workflow["primary"], workflow["active_count"], workflow["processing_count"]), ("organize_skipped", 0, 0))
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET status='checking' WHERE id=?", (self.subscription_id,))
        self.assertEqual(MediaSubscriptionService().get_subscription(self.subscription_id)["workflow"]["primary"], "checking")
        downloads.update_download_request_and_sync_media_admission(
            request_id, strm_status="failed", strm_error="同步失败夹具",
        )
        subscriptions.reconcile_media_download_admissions(self.subscription_id, ())
        [owner] = subscriptions.list_active_media_download_admissions(self.subscription_id)
        self.assertEqual((owner["id"], owner["status"]), (admission_id, "processing"))
        self.assertIsNone(subscriptions.claim_media_download_admission(
            media_key=self.media_key, tmdb_id="218642", media_type="tv", season=1, episode=154,
            subscription_id=self.subscription_id, subscription_revision=1, candidate_id=replacement_id,
            require_active_check=True, automatic_target="guangya",
        ))
        subscriptions.reconcile_media_download_admissions(self.subscription_id, (self.media_key,))
        self.assertEqual(subscriptions.list_active_media_download_admissions(self.subscription_id), [])
        original = next(row for row in MediaSubscriptionService().list_candidates(self.subscription_id)
                        if row["id"] == candidate_id)
        self.assertEqual(original["delivery"]["phase"], "postprocess_failed")
        self.assertIn("同步失败夹具", original["delivery"]["error"])

    def test_acknowledged_skipped_organize_supersedes_only_stale_failure_display(self):
        from app.indexers.runtime import get_indexer_service
        from tests.test_indexer_service import item

        candidate_id = self._candidate("old-failed-then-skipped")
        request_id, admission_id = self._admission("failed", "manual_review", candidate_id=candidate_id)
        reason = "本次已跳过整理，文件保留在来源目录"
        subscriptions.update_media_download_admission(admission_id, error="旧的内部测试原因")
        self.assertEqual(downloads.clear_download_request_attentions([request_id])["cleared"], [request_id])
        downloads.update_download_request(
            request_id, status="completed", gy_status="completed",
            organize_started=1, organize_status="skipped", organize_error=reason,
        )
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET status='satisfied' WHERE id=?", (self.subscription_id,))
        service = MediaSubscriptionService()
        [candidate] = service.list_candidates(self.subscription_id)
        self.assertEqual((candidate["delivery"]["phase"], candidate["delivery"]["error"]), ("organize_skipped", reason))
        workflow = service.get_subscription(self.subscription_id)["workflow"]
        self.assertEqual((workflow["primary"], workflow["failed_count"], workflow["active_count"]), ("organize_skipped", 0, 0))
        self.assertEqual(subscriptions.list_active_media_download_admissions(self.subscription_id), [])
        with db.get_conn() as conn:
            admission = conn.execute("SELECT status,error FROM media_download_admissions WHERE id=?", (admission_id,)).fetchone()
            self.assertEqual(tuple(admission), ("failed", "旧的内部测试原因"))
            conn.execute("UPDATE media_subscriptions SET status='error' WHERE id=?", (self.subscription_id,))
        self.assertEqual(service.get_subscription(self.subscription_id)["workflow"]["primary"], "error")
        subscriptions.update_media_subscription_config(self.subscription_id, enabled=False)
        self.assertEqual(service.get_subscription(self.subscription_id)["workflow"]["primary"], "paused")
        subscriptions.update_media_subscription_config(self.subscription_id, enabled=True)
        ready = get_indexer_service().result_store.put(item("nyaa", "下一集候选"))
        seed_media_subscription_candidates(
            self.subscription_id, "tmdb:218642:tv:S01E155", season=1, episode=155,
            candidates=[{"result_id": ready, "title": "下一集候选", "download_state": "ready"}],
            expires_at="2099-01-01 00:00:00",
        )
        with db.get_conn() as conn:
            conn.execute("UPDATE media_subscriptions SET status='missing',missing_count=1 WHERE id=?", (self.subscription_id,))
        self.assertEqual(service.get_subscription(self.subscription_id)["workflow"]["primary"], "candidate_waiting_confirm")

        downloads.update_download_request(request_id, strm_status="failed", strm_error="当前 STRM 失败")
        candidate = next(row for row in service.list_candidates(self.subscription_id) if row["id"] == candidate_id)
        self.assertEqual(candidate["delivery"]["phase"], "postprocess_failed")
        self.assertIn("当前 STRM 失败", candidate["delivery"]["error"])


if __name__ == "__main__":
    import unittest

    unittest.main()
