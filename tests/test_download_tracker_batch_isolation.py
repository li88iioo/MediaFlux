"""下载跟踪批次隔离：坏数据不阻断其他请求，持久游标跨重建后仍可重试。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from app import database as db
from app.modules import download_dispatcher
from app.repositories import download_requests as download_requests_repo
from app.modules.download_tracker import _TRACKER_CURSOR_KEY, DownloadTracker
from tests.support import IsolatedDatabaseTestCase, isolated_test_database


class DownloadTrackerBatchIsolationTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM download_request_keys")
            conn.execute("DELETE FROM download_requests")
            conn.execute("DELETE FROM download_log")
        db.kv_set(_TRACKER_CURSOR_KEY, "0")
        for name in ("_run_staging_reconciliation_if_due", "_run_torrent_data_cleanup_if_due"):
            mock = patch.object(DownloadTracker, name, return_value=0)
            mock.start()
            self.addCleanup(mock.stop)
        for name in ("_notify_completion", "_start_local_import", "_publish_lifecycle"):
            mock = patch.object(DownloadTracker, name)
            mock.start()
            self.addCleanup(mock.stop)

    def _request(self, title: str) -> int:
        request_id, _ = download_requests_repo.create_download_request(title, "magnet", title=title)
        download_requests_repo.update_download_request(
            request_id, status="submitted", qb_status="submitted", qb_task_id=title,
        )
        return request_id

    @staticmethod
    def _task(title: str, progress=0.5):
        return SimpleNamespace(hash=title, name=title, progress=progress, state="downloading")

    def test_malformed_task_does_not_starve_batch_or_lose_retry_after_restart(self) -> None:
        bad = self._request("bad")
        good = self._request("good")
        with patch.object(
            DownloadTracker, "_qb_tasks", return_value=(True, [self._task("bad", "invalid"), self._task("good")]),
        ):
            self.assertEqual(DownloadTracker().run_once(), 2)
        get_download_request_result = download_requests_repo.get_download_request(bad)
        assert get_download_request_result is not None
        self.assertEqual(get_download_request_result["qb_status"], "submitted")
        get_download_request_result_2 = download_requests_repo.get_download_request(good)
        assert get_download_request_result_2 is not None
        self.assertEqual(get_download_request_result_2["qb_status"], "downloading")
        self.assertEqual(db.kv_get(_TRACKER_CURSOR_KEY), str(good))

        # 模拟重启：新 tracker 使用同一持久游标；坏记录恢复后会绕回处理。
        with patch.object(
            DownloadTracker, "_qb_tasks", return_value=(True, [self._task("bad"), self._task("good")]),
        ):
            self.assertEqual(DownloadTracker().run_once(), 2)
            self.assertEqual(DownloadTracker().run_once(), 2)
        get_download_request_result_3 = download_requests_repo.get_download_request(bad)
        assert get_download_request_result_3 is not None
        self.assertEqual(get_download_request_result_3["qb_status"], "downloading")
        get_download_request_result_4 = download_requests_repo.get_download_request(good)
        assert get_download_request_result_4 is not None
        self.assertEqual(get_download_request_result_4["qb_status"], "downloading")

    def test_one_database_failure_does_not_skip_other_requests(self) -> None:
        first = self._request("first")
        second = self._request("second")
        actual = DownloadTracker._update_request
        seen = []

        def process(tracker, row, *args, **kwargs):
            seen.append(row["id"])
            if row["id"] == first:
                raise RuntimeError("isolated state transition failure")
            return actual(tracker, row, *args, **kwargs)

        with (
            patch.object(DownloadTracker, "_update_request", process),
            patch.object(DownloadTracker, "_qb_tasks", return_value=(True, [self._task("first"), self._task("second")])),
        ):
            self.assertEqual(DownloadTracker().run_once(), 2)
        self.assertEqual(seen, [first, second])
        get_download_request_result_5 = download_requests_repo.get_download_request(second)
        assert get_download_request_result_5 is not None
        self.assertEqual(get_download_request_result_5["qb_status"], "downloading")
        self.assertEqual(db.kv_get(_TRACKER_CURSOR_KEY), str(second))

    def test_guangya_partial_batch_is_polled_after_restart_until_remaining_task_finishes(self) -> None:
        for final_state, expected in (("failed", "failed"), ("completed", "manual_review")):
            with self.subTest(final_state=final_state), isolated_test_database():
                request_id = self._request("gy-batch")
                download_requests_repo.update_download_request(
                    request_id, targets="guangya", qb_status="", gy_status="submitted",
                    gy_task_id="gy-1", gy_task_ids='["gy-1","gy-2"]', gy_batch_count=2,
                )
                failed = {"id": "gy-1", "status": "failed", "progress": 0}
                live = {"id": "gy-2", "status": "downloading", "progress": 0.4}
                with (
                    patch.object(DownloadTracker, "_gy_tasks", side_effect=[
                        (True, [failed, live]), (True, [failed, {**live, "status": final_state}]),
                    ]) as tasks,
                    patch.object(DownloadTracker, "_qb_tasks") as qb,
                    patch.object(DownloadTracker, "_start_organize") as organize,
                ):
                    self.assertEqual(DownloadTracker().run_once(), 1)
                    get_download_request_result_6 = download_requests_repo.get_download_request(request_id)
                    assert get_download_request_result_6 is not None
                    self.assertEqual(get_download_request_result_6["gy_status"], "downloading")
                    self.assertEqual(DownloadTracker().run_once(), 1)
                get_download_request_result_7 = download_requests_repo.get_download_request(request_id)
                assert get_download_request_result_7 is not None
                self.assertEqual(get_download_request_result_7["gy_status"], expected)
                self.assertEqual(tasks.call_count, 2)
                qb.assert_not_called()
                organize.assert_not_called()

    def test_guangya_mixed_batch_recovers_log_and_request_together_after_restart(self) -> None:
        item = download_dispatcher.normalize_download_url("magnet:?xt=urn:btih:" + "d" * 40)
        request_id = download_dispatcher.create_request(item, "", "gy-batch-restart")["id"]
        submit = self.enterContext(patch.object(download_dispatcher, "_submit_guangya", return_value={
            "ok": True, "task_id": "gy-1", "task_ids": ["gy-1", "gy-2"], "batch_count": 2,
        }))
        self.assertTrue(download_dispatcher.dispatch_request(request_id, "guangya")["ok"])

        failed = {"id": "gy-1", "status": "failed", "progress": 0}
        live = {"id": "gy-2", "status": "downloading", "progress": 0.4}
        completed = {**live, "status": "completed", "progress": 1}
        with (
            patch.object(DownloadTracker, "_gy_tasks", side_effect=[
                (True, [failed, live]), (True, [failed, completed]), (True, [failed, completed]),
            ]) as tasks,
            patch.object(DownloadTracker, "_start_organize") as organize,
        ):
            self.assertEqual(DownloadTracker().run_once(), 1)
            with db.get_conn() as conn:
                conn.execute(
                    "CREATE TRIGGER reject_terminal_log BEFORE UPDATE OF status ON download_log "
                    "WHEN NEW.source='guangya' AND NEW.status='manual_review' "
                    "BEGIN SELECT RAISE(ABORT, 'isolated log write failure'); END"
                )
            self.assertEqual(DownloadTracker().run_once(), 1)
            interrupted = download_requests_repo.get_download_request(request_id)
            with db.get_conn() as conn:
                conn.execute("DROP TRIGGER reject_terminal_log")
            db.init_db()
            DownloadTracker().run_once()

        row = download_requests_repo.get_download_request(request_id)
        assert row is not None and interrupted is not None
        log = download_requests_repo.list_download_logs(source="guangya")[0]
        self.assertEqual((row["status"], row["gy_status"], log["status"], log["progress"]), (
            "manual_review", "manual_review", "manual_review", 0.5,
        ))
        self.assertEqual((interrupted["status"], interrupted["gy_status"]), ("downloading", "downloading"))
        self.assertEqual(tasks.call_count, 3)
        retry = download_dispatcher.resubmit_download_request(request_id, "guangya")
        self.assertFalse(retry["ok"])
        self.assertIn("重复下载", retry["error"])
        with patch.object(download_dispatcher, "download_resubmit_capabilities", return_value={
            "guangya": {"enabled": True},
        }):
            stale_retry = download_dispatcher.resubmit_download_request(request_id, "guangya")
        self.assertTrue(stale_retry.get("retry_blocked"), stale_retry)
        self.assertEqual(dict(download_requests_repo.get_download_request(request_id) or {}), dict(row))
        submit.assert_called_once()
        organize.assert_not_called()

    def test_process_interrupt_is_not_swallowed_or_marked_as_finished_batch(self) -> None:
        self._request("interrupted")
        with (
            patch.object(DownloadTracker, "_qb_tasks", return_value=(True, [])),
            patch.object(DownloadTracker, "_update_request", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            DownloadTracker().run_once()
        self.assertEqual(db.kv_get(_TRACKER_CURSOR_KEY), "0")
