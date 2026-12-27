"""下载状态归一化与 Tracker 快照竞争的隔离回归，不连接真实下载器。"""

from __future__ import annotations

from tests.support import seed_media_subscription_candidates

import json
import socket
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.modules import download_dispatcher
from app.modules.download_tracker import DownloadTracker, _QBTaskIndex
from app.modules.telegram_download_lifecycle import build_download_lifecycle_event
from app.repositories.download_requests import apply_download_tracker_update
from tests.support import isolated_test_database


class DownloadTrackerStateRaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(isolated_test_database())
        for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"), (socket, "getaddrinfo")):
            self.enterContext(patch.object(owner, name, side_effect=AssertionError("禁止外联")))
        self.tracker = DownloadTracker()
        self.notify = self.enterContext(
            patch.object(self.tracker, "_notify_completion")
        )
        self.local_import = self.enterContext(
            patch.object(self.tracker, "_start_local_import")
        )
        self.organize = self.enterContext(patch.object(self.tracker, "_start_organize"))
        self.staging = self.enterContext(
            patch.object(self.tracker, "_staging_ready_for_organize", return_value=True)
        )

    @staticmethod
    def _qb_task(progress: float = 1.0):
        return SimpleNamespace(
            hash="a" * 40,
            name="Tracker race",
            progress=progress,
            state="uploading" if progress == 1.0 else "downloading",
            content_path="/isolated-download/Tracker race.mkv",
            added_on=1,
        )

    @staticmethod
    def _request(**fields) -> int:
        item = download_dispatcher.DownloadInput(
            kind="magnet",
            title="Tracker race",
            source_value="magnet:?xt=urn:btih:" + "a" * 40,
        )
        request_id, _ = download_requests_repo.create_download_request(
            download_dispatcher.request_key(item),
            item.kind,
            title=item.title,
            source_value=item.source_value,
        )
        download_requests_repo.update_download_request(
            request_id,
            status="submitted",
            targets="both",
            qb_status="submitted",
            qb_task_id="a" * 40,
            gy_status="submitted",
            gy_task_id="gy-1",
            gy_task_ids='["gy-1"]',
            gy_batch_count=1,
        )
        if fields:
            download_requests_repo.update_download_request(request_id, **fields)
        return request_id

    @staticmethod
    def _bind_admission(request_id: int) -> int:
        subscription_id = media_subscriptions_repo.add_media_subscription(
            provider="tmdb",
            external_id="1",
            tmdb_id="1",
            media_type="tv",
            title="Tracker race",
            monitor_mode="missing",
            action="confirm",
            download_target="guangya",
            check_interval_minutes=60,
        )
        candidate_id = seed_media_subscription_candidates(
            subscription_id,
            "tmdb:1:tv:S01E001",
            season=1,
            episode=1,
            candidates=[{"result_id": "race-result", "title": "Tracker race"}],
            expires_at="2099-01-01 00:00:00",
        )[0]
        admission_id = media_subscriptions_repo.claim_media_download_admission(
            media_key="tmdb:1:tv:S01E001",
            tmdb_id="1",
            media_type="tv",
            subscription_id=subscription_id,
            candidate_id=candidate_id,
            season=1,
            episode=1,
            subscription_revision=1,
        )
        assert admission_id is not None
        media_subscriptions_repo.begin_media_download_dispatch(
            admission_id,
            subscription_id=subscription_id,
            subscription_revision=1,
        )
        download_requests_repo.bind_media_download_admission_request(admission_id, request_id)
        return subscription_id

    def test_official_cloud_states_override_progress_and_directory_creation(self) -> None:
        # 官方云添加：0 排队 / 1 进行中 / 2 完成 / 3 失败 / 4 取消 / 5 部分完成。
        for state, expected in ((0, "downloading"), (1, "downloading"), (2, "completed"),
                                (3, "failed"), (4, "failed"), (5, "manual_review"),
                                (99, "downloading")):
            for progress in (0, 1, 100):
                with self.subTest(state=state, progress=progress):
                    task = GuangYaClient._to_offline_task({
                        "taskId": "gy-1", "status": state, "progress": progress,
                        "fileId": "already-created-empty-directory", "isDir": True,
                        "totalSize": 4096,
                    })
                    self.assertEqual(self.tracker._gy_task_state(task), expected)
                    if expected != "completed":
                        self.assertNotEqual(task["status_kind"], "done")
                        self.assertEqual(task["downloaded"], 0)

    def test_long_running_cloud_download_waits_until_provider_finishes(self) -> None:
        for task_ids in ('[]', '["gy-1"]'):
            with self.subTest(task_ids=task_ids), isolated_test_database():
                self.organize.reset_mock()
                self.staging.reset_mock()
                request_id = self._request(
                    targets="guangya", qb_status="", gy_task_ids=task_ids,
                    created_at="2000-01-01 00:00:00", gy_isolated=1,
                )
                subscription_id = self._bind_admission(request_id)
                for state in (0, 1, 1):
                    task = GuangYaClient._to_offline_task({
                        "taskId": "gy-1", "status": state, "fileId": "empty-dir", "isDir": True,
                    })
                    self.tracker._update_request(
                        download_requests_repo.get_download_request(request_id), [], [task], qb_available=False,
                    )
                    row = download_requests_repo.get_download_request(request_id)
                    assert row is not None
                    self.assertEqual((row["status"], row["gy_status"]), ("downloading", "downloading"))
                    self.assertIsNone(row["completed_at"])
                    self.assertEqual(row["notification_event_status"], "")
                    event = build_download_lifecycle_event(row, probe_progress={})
                    self.assertEqual(event.state, "processing")
                    self.assertNotIn("下载完成", str(event.title))
                    self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)
                self.organize.assert_not_called()
                self.staging.assert_not_called()
                self.tracker._update_request(
                    row, [], self._gy_batch(2), qb_available=False,
                )
                get_download_request_result = download_requests_repo.get_download_request(request_id)
                assert get_download_request_result is not None
                self.assertEqual(get_download_request_result["gy_status"], "completed")
                self.staging.assert_called_once()
                self.organize.assert_called_once()

    def test_partial_cloud_result_retains_admission_and_never_organizes(self) -> None:
        for task_ids, error in (
            ('[]', ''), ('["gy-1"]', ''),
            ('[]', '光鸭错误 112：参数错误'), ('["gy-1"]', '光鸭错误 112：参数错误'),
        ):
            with self.subTest(task_ids=task_ids, error=error), isolated_test_database():
                request_id = self._request(targets="guangya", qb_status="", gy_task_ids=task_ids)
                subscription_id = self._bind_admission(request_id)
                download_requests_repo.add_download_log(source="guangya", request_id=request_id)
                tasks = [GuangYaClient._to_offline_task({
                    "taskId": "gy-1", "status": 5,
                    "errCode": 112 if error else "", "errMsg": "参数错误" if error else "",
                })]
                self.tracker._update_request(
                    download_requests_repo.get_download_request(request_id), [], tasks, qb_available=False,
                )
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual((row["status"], row["gy_status"]), ("manual_review", "manual_review"))
                expected_error = error or (
                    "光鸭下载仅部分完成，已停止自动整理，请人工核验" if task_ids == '[]'
                    else "光鸭下载存在失败或部分完成任务，已停止自动整理，请人工核验"
                )
                self.assertEqual(row["error"], expected_error)
                self.assertEqual(download_requests_repo.list_download_logs()[0]["error"], expected_error)
                self.assertEqual(json.loads(row["notification_payload_json"])["error"], expected_error)
                self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)
                self.organize.assert_not_called()
                self.staging.assert_not_called()

    def test_guangya_failure_codes_use_same_classification_end_to_end(self) -> None:
        for state in (3, "3", 4, "4", -1, "-1", "failed", "error", "cancelled", "invalid"):
            with self.subTest(state=state):
                task = GuangYaClient._to_offline_task(
                    {"taskId": "gy-1", "status": state, "progress": 20}
                )
                self.assertEqual(task["status_kind"], "failed")
                self.assertEqual(self.tracker._gy_task_state(task), "failed")

    def test_guangya_explicit_failure_wins_over_full_progress(self) -> None:
        for state in (3, "3", 4, "4", -1, "-1", "failed", "error"):
            with self.subTest(state=state):
                task = GuangYaClient._to_offline_task(
                    {"taskId": "gy-1", "status": state, "progress": 100}
                )
                self.assertEqual(task["status_kind"], "failed")
                self.assertEqual(self.tracker._gy_task_state(task), "failed")
                # 兼容旧调用方只提供 status/progress 的字典，不能另走不同分类规则。
                self.assertEqual(
                    self.tracker._gy_task_state({"status": state, "progress": 1.0}),
                    "failed",
                )

    def test_failed_task_preserves_safe_provider_error_but_success_drops_it(self) -> None:
        raw = {"taskId": "failed-single", "status": 3, "errCode": 112, "errMsg": "参数错误"}
        task = GuangYaClient._to_offline_task(raw)
        self.assertEqual(task["error_code"], "112")
        self.assertEqual(task["error"], "光鸭错误 112：参数错误")
        task = GuangYaClient._to_offline_task({**raw, "errMsg": "参数错误 https://example.test/?token=private-secret"})
        self.assertNotIn("private-secret", task["error"])
        self.assertNotIn("https://", task["error"])
        for status in (0, 1, 2):
            task = GuangYaClient._to_offline_task({**raw, "status": status})
            self.assertEqual((task["error_code"], task["error"]), ("", ""))

    def test_guangya_failure_releases_admission_without_organizing(self) -> None:
        self.notify.side_effect = DownloadTracker._notify_completion
        for task_ids, error in (
            ('[]', ''), ('["gy-1"]', ''),
            ('[]', '光鸭错误 112：参数错误'), ('["gy-1"]', '光鸭错误 112：参数错误'),
        ):
            with self.subTest(task_ids=task_ids, error=error), isolated_test_database():
                request_id = self._request(
                    targets="guangya", qb_status="", gy_task_ids=task_ids
                )
                subscription_id = self._bind_admission(request_id)
                download_requests_repo.add_download_log(source="guangya", request_id=request_id)
                task = GuangYaClient._to_offline_task(
                    {"taskId": "gy-1", "status": 3, "progress": 20,
                     "errCode": 112 if error else "", "errMsg": "参数错误" if error else ""}
                )
                with patch.object(DownloadTracker, "_publish_lifecycle", return_value=True) as publish:
                    for _ in range(2):
                        self.tracker._update_request(
                            download_requests_repo.get_download_request(request_id), [], [task], qb_available=False
                        )
                    publish.assert_called_once_with(request_id)
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual(
                    (row["status"], row["gy_status"]), ("failed", "failed")
                )
                expected_error = error or (
                    "光鸭下载失败，请人工核验" if task_ids == '[]'
                    else "光鸭下载存在失败或部分完成任务，已停止自动整理，请人工核验"
                )
                self.assertEqual(row["error"], expected_error)
                logs = download_requests_repo.list_download_logs()
                self.assertEqual(len(logs), 1)
                self.assertEqual((logs[0]["status"], logs[0]["error"]), ("failed", expected_error))
                self.assertTrue(logs[0]["completed_at"])
                self.assertEqual(json.loads(row["notification_payload_json"])["error"], expected_error)
                self.assertEqual(row["notification_delivery_status"], "sent")
                self.assertEqual(build_download_lifecycle_event(row).footer, expected_error)
                self.assertNotIn(request_id, {r["id"] for r in download_requests_repo.list_active_download_requests()})
                self.assertEqual(
                    media_subscriptions_repo.list_active_media_download_admissions(subscription_id), []
                )
                self.organize.assert_not_called()
                self.staging.assert_not_called()

    @staticmethod
    def _gy_batch(*states):
        return [
            GuangYaClient._to_offline_task({"taskId": f"gy-{index}", "status": state, "progress": 0})
            for index, state in enumerate(states, 1) if state is not None
        ]

    def test_guangya_batch_failure_keeps_live_admission_and_blocks_resource_retry(self) -> None:
        item = download_dispatcher.normalize_download_url("magnet:?xt=urn:btih:" + "d" * 40)
        request_id = download_dispatcher.create_request(item, "", "batch-repro")["id"]
        with (
            patch.object(download_dispatcher, "get", side_effect=lambda key, default="": default),
            patch.object(download_dispatcher, "analyze_offline_url", return_value=SimpleNamespace(allowed=True)),
            patch.object(download_dispatcher, "_recover_guangya_magnet_torrent", return_value=None),
            patch.object(download_dispatcher, "_submit_guangya", return_value={
                "ok": True, "task_ids": ["gy-1", "gy-2"], "batch_count": 2,
            }) as submit,
        ):
            self.assertTrue(download_dispatcher.dispatch_request(request_id, "guangya")["ok"])
            subscription_id = self._bind_admission(request_id)
            tasks = self._gy_batch(4, 0)
            tasks[0] = GuangYaClient._to_offline_task({
                "taskId": "gy-1", "status": 4, "errCode": 112, "errMsg": "参数错误",
            })
            self.tracker._update_request(
                download_requests_repo.get_download_request(request_id), [], tasks, qb_available=False,
            )
            row = download_requests_repo.get_download_request(request_id)
            active = media_subscriptions_repo.list_active_media_download_admissions(subscription_id)
            retry = download_dispatcher.resubmit_download_request(request_id, "guangya")

        assert row is not None
        self.assertEqual((row["status"], row["gy_status"]), ("downloading", "downloading"))
        self.assertEqual(row["error"], "光鸭错误 112：参数错误")
        self.assertEqual(download_requests_repo.list_download_logs()[0]["error"], row["error"])
        self.assertIsNone(row["completed_at"])
        self.assertEqual(len(active), 1)
        self.assertFalse(retry["ok"])
        submit.assert_called_once()
        self.organize.assert_not_called()
        self.staging.assert_not_called()

    def test_guangya_batch_terminal_state_requires_every_batch_to_be_known(self) -> None:
        cases = (
            ((4, 4), "", 2, "failed"),
            ((4, 0), "", 2, "downloading"),
            ((4, "unknown"), "", 2, "downloading"),
            ((4, None), "", 2, "submitted"),
            ((4, None), "2000-01-01 00:00:00", 2, "manual_review"),
            ((4, 2), "", 2, "manual_review"),
            ((1, 0), "", 2, "downloading"),
            ((2, 2), "", 2, "completed"),
            ((1, 1), "", 2, "downloading"),
            ((5, 2), "", 2, "manual_review"),
            ((5, 1), "", 2, "downloading"),
            ((4, 0), "", 3, "manual_review"),
        )
        for states, missing_since, batch_count, expected in cases:
            with self.subTest(states=states, missing_since=missing_since, batch_count=batch_count), isolated_test_database():
                self.organize.reset_mock()
                self.staging.reset_mock()
                request_id = self._request(
                    targets="guangya", qb_status="", gy_task_ids='["gy-1","gy-2"]',
                    gy_batch_count=batch_count, gy_task_missing_since=missing_since or None,
                )
                subscription_id = self._bind_admission(request_id)
                self.tracker._update_request(
                    download_requests_repo.get_download_request(request_id), [], self._gy_batch(*states), qb_available=False,
                )
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual((row["status"], row["gy_status"]), (expected, expected))
                self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), int(expected != "failed"))
                if expected == "completed":
                    self.organize.assert_called_once()
                else:
                    self.organize.assert_not_called()
                    self.staging.assert_not_called()
                if expected in {"submitted", "downloading"}:
                    assert row is not None
                    self.assertIsNone(row["completed_at"])
                    self.assertEqual(row["notification_event_status"], "")

    def test_guangya_batch_mixed_terminal_does_not_report_success_with_completed_qb(self) -> None:
        request_id = self._request(
            qb_status="completed", local_import_status="completed",
            gy_task_ids='["gy-1","gy-2"]', gy_batch_count=2,
        )
        subscription_id = self._bind_admission(request_id)
        download_requests_repo.add_download_log(source="guangya", request_id=request_id)
        tasks = self._gy_batch(4, 2)
        tasks[0] = GuangYaClient._to_offline_task({
            "taskId": "gy-1", "status": 4, "errCode": 112, "errMsg": "参数错误",
        })
        tasks[1].update(error_code="999", error="已完成任务的旧错误")
        self.tracker._update_request(
            download_requests_repo.get_download_request(request_id), [], tasks, qb_available=False,
        )
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["status"], row["gy_status"]), ("manual_review", "manual_review"))
        self.assertEqual(row["notification_event_status"], "manual_review")
        self.assertEqual(row["qb_status"], "completed")
        self.assertEqual(row["error"], "光鸭错误 112：参数错误")
        self.assertEqual(download_requests_repo.list_download_logs()[0]["error"], row["error"])
        self.assertEqual(json.loads(row["notification_payload_json"])["error"], row["error"])
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)
        self.organize.assert_not_called()

    def test_guangya_batch_errors_are_deduplicated_without_affecting_qb_or_retrying(self) -> None:
        request_id = self._request(
            gy_task_ids='["gy-1","gy-2","gy-3","gy-4"]', gy_batch_count=4,
        )
        subscription_id = self._bind_admission(request_id)
        download_requests_repo.add_download_log(source="guangya", request_id=request_id)
        download_requests_repo.add_download_log(source="qb", request_id=request_id, error="原 qB 回执说明")
        tasks = [
            GuangYaClient._to_offline_task({
                "taskId": f"gy-{index}", "status": state, "errCode": code, "errMsg": message,
            })
            for index, (state, code, message) in enumerate((
                (3, 112, "参数错误"), (5, 404, "资源不存在"),
                (3, 112, "参数错误"), (2, 999, "已完成任务的旧错误"),
            ), 1)
        ]
        expected_error = "光鸭错误 112：参数错误；光鸭错误 404：资源不存在"
        self.notify.side_effect = DownloadTracker._notify_completion
        with (
            patch.object(DownloadTracker, "_publish_lifecycle", return_value=True) as publish,
            patch.object(download_dispatcher, "_submit_guangya") as submit,
        ):
            for _ in range(2):
                self.tracker._update_request(
                    download_requests_repo.get_download_request(request_id), [self._qb_task(0.5)], tasks,
                )
            submit.assert_not_called()
            publish.assert_called_once_with(request_id)
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["status"], row["gy_status"], row["qb_status"]),
                         ("manual_review", "manual_review", "downloading"))
        self.assertEqual(row["error"], expected_error)
        logs = {log["source"]: log for log in download_requests_repo.list_download_logs()}
        self.assertEqual((logs["guangya"]["status"], logs["guangya"]["error"]),
                         ("manual_review", expected_error))
        self.assertEqual((logs["qb"]["status"], logs["qb"]["error"], logs["qb"]["completed_at"]),
                         ("downloading", "原 qB 回执说明", None))
        self.assertEqual(json.loads(row["notification_payload_json"])["error"], expected_error)
        self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)
        self.organize.assert_not_called()

    def test_completed_guangya_clears_old_errors_but_preserves_qb_failure(self) -> None:
        for task_ids, qb_status in (('[]', ''), ('["gy-1"]', 'completed'), ('["gy-1"]', 'failed')):
            with self.subTest(task_ids=task_ids, qb_status=qb_status), isolated_test_database():
                old_error = "qb: 下载失败" if qb_status == "failed" else "光鸭错误 112：参数错误"
                request_id = self._request(
                    targets="both" if qb_status else "guangya", qb_status=qb_status,
                    local_import_status="completed", gy_task_ids=task_ids, error=old_error,
                )
                previous = download_requests_repo.add_download_log(
                    source="guangya", request_id=request_id, status="failed", error="前一次提交失败",
                )
                latest = download_requests_repo.add_download_log(source="guangya", request_id=request_id, error=old_error)
                tasks = self._gy_batch(2)
                tasks[0].update(error_code="112", error="已完成任务的旧错误")
                self.tracker._update_request(
                    download_requests_repo.get_download_request(request_id), [], tasks, qb_available=False,
                )
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                expected_error = old_error if qb_status == "failed" else ""
                self.assertEqual((row["status"], row["gy_status"], row["qb_status"]),
                                 ("completed", "completed", qb_status))
                self.assertEqual(row["error"], expected_error)
                logs = {log["id"]: log for log in download_requests_repo.list_download_logs()}
                self.assertEqual((logs[latest]["status"], logs[latest]["error"]), ("success", ""))
                self.assertTrue(logs[latest]["completed_at"])
                self.assertEqual((logs[previous]["status"], logs[previous]["error"]), ("failed", "前一次提交失败"))
                self.assertEqual(json.loads(row["notification_payload_json"])["error"], expected_error)

    def test_guangya_batch_without_id_list_cannot_collapse_to_one_terminal_task(self) -> None:
        for state in (4, 2):
            with self.subTest(state=state), isolated_test_database():
                request_id = self._request(
                    targets="guangya", qb_status="", gy_task_ids="[]", gy_batch_count=2, gy_isolated=1,
                )
                subscription_id = self._bind_admission(request_id)
                self.tracker._update_request(
                    download_requests_repo.get_download_request(request_id), [], self._gy_batch(state), qb_available=False,
                )
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual((row["status"], row["gy_status"]), ("manual_review", "manual_review"))
                self.assertEqual((row["gy_task_ids"], row["gy_batch_count"]), ("[]", 2))
                self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)
                self.organize.assert_not_called()

    def test_guangya_batch_still_allows_only_failed_qb_to_retry_in_place(self) -> None:
        request_id = self._request(qb_status="failed", gy_task_ids='["gy-1","gy-2"]', gy_batch_count=2)
        self.tracker._update_request(
            download_requests_repo.get_download_request(request_id), [], self._gy_batch(4, 0), qb_available=False,
        )
        with (
            patch.object(download_dispatcher, "get", side_effect=lambda key, default="": "http://qb.invalid" if key == "QB_URL" else default),
            patch.object(download_dispatcher, "analyze_offline_url", return_value=SimpleNamespace(allowed=True)),
            patch.object(download_dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "a" * 40}) as qb,
            patch.object(download_dispatcher, "_submit_guangya") as gy,
        ):
            result = download_dispatcher.resubmit_download_request(request_id, "qb")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["created"])
        self.assertEqual(result["request_id"], request_id)
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["gy_status"], row["gy_task_ids"]), ("downloading", '["gy-1","gy-2"]'))
        qb.assert_called_once()
        gy.assert_not_called()

    def test_guangya_batch_unavailable_backend_does_not_finalize_stale_snapshot(self) -> None:
        for task_ids in ('["gy-1","gy-2"]', "[]"):
            with self.subTest(task_ids=task_ids), isolated_test_database():
                request_id = self._request(
                    targets="guangya", qb_status="", gy_task_ids=task_ids, gy_batch_count=2,
                    gy_task_missing_since="2000-01-01 00:00:00",
                )
                subscription_id = self._bind_admission(request_id)
                self.tracker._update_request(
                    download_requests_repo.get_download_request(request_id), [], self._gy_batch(4, 4),
                    qb_available=False, gy_available=False,
                )
                row = download_requests_repo.get_download_request(request_id)
                assert row is not None
                self.assertEqual((row["status"], row["gy_status"]), ("submitted", "submitted"))
                self.assertIsNone(row["completed_at"])
                self.assertEqual(len(media_subscriptions_repo.list_active_media_download_admissions(subscription_id)), 1)
                self.organize.assert_not_called()

    def test_stale_snapshot_cannot_revive_successfully_resubmitted_request(
        self,
    ) -> None:
        request_id = self._request(
            status="manual_review", qb_status="downloading", gy_status="manual_review"
        )
        snapshot = download_requests_repo.get_download_request(request_id)
        with (
            patch.object(
                download_dispatcher,
                "download_resubmit_capabilities",
                return_value={"guangya": {"enabled": True}},
            ),
            patch.object(
                download_dispatcher,
                "_submit_guangya",
                return_value={
                    "ok": True,
                    "task_id": "new-gy",
                    "task_ids": ["new-gy"],
                    "batch_count": 1,
                },
            ),
        ):
            result = download_dispatcher.resubmit_download_request(
                request_id, "guangya"
            )
        self.assertTrue(result["ok"])
        get_download_request_result_2 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_2 is not None
        self.assertEqual(get_download_request_result_2["status"], "resubmitted")
        with patch.object(download_requests_repo, "_update_backend_logs_conn") as backend_log:
            self.tracker._update_request(
                snapshot, [self._qb_task(0.5)], [], gy_available=False
            )
            get_download_request_result_3 = download_requests_repo.get_download_request(request_id)
            assert get_download_request_result_3 is not None
            self.assertEqual(
                get_download_request_result_3["status"], "resubmitted"
            )
            self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(), 0)
            backend_log.assert_not_called()
            self.notify.assert_not_called()

        # 冲突只丢弃旧观察；下一轮必须继续跟踪没有被接管的 qB，不能一刀切停掉旧请求。
        self.tracker._update_request(
            download_requests_repo.get_download_request(request_id),
            _QBTaskIndex([self._qb_task()], downloader_url="http://qb.invalid"),
            [],
            gy_available=False,
        )
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(
            (row["status"], row["qb_status"], row["gy_status"]),
            ("resubmitted", "completed", "resubmitted"),
        )
        self.assertNotIn(
            request_id, {row["id"] for row in download_requests_repo.list_active_download_requests()}
        )
        self.local_import.assert_called_once()
        self.assertEqual(self.local_import.call_args.args[0]["qb_status"], "completed")

    def test_cancelled_request_rejects_stale_and_current_snapshot_side_effects(
        self,
    ) -> None:
        request_id = self._request()
        old_snapshot = download_requests_repo.get_download_request(request_id)
        download_requests_repo.update_download_request(
            request_id, status="cancelled", qb_status="cancelled", gy_status="cancelled"
        )
        cancelled_snapshot = download_requests_repo.get_download_request(request_id)
        done = GuangYaClient._to_offline_task({"taskId": "gy-1", "status": 2})
        with patch.object(download_requests_repo, "_update_backend_logs_conn") as backend_log:
            for snapshot in (old_snapshot, cancelled_snapshot):
                self.tracker._update_request(snapshot, [self._qb_task()], [done])
                get_download_request_result_4 = download_requests_repo.get_download_request(request_id)
                assert get_download_request_result_4 is not None
                self.assertEqual(
                    get_download_request_result_4["status"], "cancelled"
                )
            backend_log.assert_not_called()
        self.local_import.assert_not_called()
        self.organize.assert_not_called()
        self.staging.assert_not_called()
        self.notify.assert_not_called()

    def test_normal_qb_completion_handoff_uses_persisted_completed_row(self) -> None:
        request_id = self._request(targets="qb", gy_status="")
        self.tracker._update_request(
            download_requests_repo.get_download_request(request_id),
            _QBTaskIndex([self._qb_task()], downloader_url="http://qb.invalid"),
            [],
            gy_available=False,
        )
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["status"], row["qb_status"]), ("completed", "completed"))
        self.local_import.assert_called_once()
        handed_off = self.local_import.call_args.args[0]
        self.assertEqual(
            (handed_off["status"], handed_off["qb_status"]), ("completed", "completed")
        )
        self.assertEqual(handed_off["notification_event_status"], "completed")
        self.assertTrue(row["qb_completion_identity"])
        self.assertEqual(handed_off["qb_completion_identity"], row["qb_completion_identity"])

    def test_provider_status_is_authoritative_without_progress_fallback(self) -> None:
        for state, progress, expected in (
            (1, 0, "downloading"),
            ("2", 0, "completed"),
            (3, 0, "failed"),
            ("done", 0, "completed"),
            (0, 20, "downloading"),
            ("unknown", 100, "downloading"),
            ("unknown", "invalid", "downloading"),
        ):
            with self.subTest(state=state, progress=progress):
                task = GuangYaClient._to_offline_task(
                    {"status": state, "progress": progress}
                )
                self.assertEqual(self.tracker._gy_task_state(task), expected)
                self.assertEqual(
                    task["status_kind"],
                    "done" if expected == "completed" else "failed" if expected == "failed" else "running",
                )

    def test_progress_only_poll_updates_log_without_touching_request(self) -> None:
        request_id = self._request(targets="qb", gy_status="")
        download_requests_repo.add_download_log(source="qb", request_id=request_id)
        with patch.object(db, "now", return_value="2026-12-27 04:14:25"):
            self.tracker._update_request(
                download_requests_repo.get_download_request(request_id), [self._qb_task(0.25)], [],
            )
        snapshot = download_requests_repo.get_download_request(request_id)
        assert snapshot is not None
        self.assertEqual(snapshot["qb_status"], "downloading")
        with patch.object(db, "now", return_value="2026-12-27 04:14:26"):
            self.tracker._update_request(snapshot, [self._qb_task(0.75)], [])
        self.assertEqual(download_requests_repo.list_download_logs()[0]["progress"], 0.75)
        self.assertEqual(download_requests_repo.get_download_request(request_id), snapshot)

    def test_same_second_backend_identity_change_rejects_observation(self) -> None:
        request_id = self._request(targets="qb", gy_status="")
        snapshot = download_requests_repo.get_download_request(request_id)
        # 模拟同一秒内后端认领更替，不能把秒级 updated_at 当成 CAS 版本。
        with db.get_conn() as conn:
            assert snapshot is not None
            conn.execute(
                "UPDATE download_requests SET qb_task_id=?,updated_at=? WHERE id=?",
                ("b" * 40, snapshot["updated_at"], request_id),
            )
        self.tracker._update_request(
            snapshot, [self._qb_task()], [], gy_available=False
        )
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["qb_task_id"], row["qb_status"]), ("b" * 40, "submitted"))
        self.local_import.assert_not_called()
        self.notify.assert_not_called()

    def test_cancellation_at_persistence_boundary_prevents_all_side_effects(
        self,
    ) -> None:
        request_id = self._request()
        log_id = download_requests_repo.add_download_log(
            source="qb", request_id=request_id, status="submitted"
        )
        snapshot = download_requests_repo.get_download_request(request_id)

        def cancel_then_persist(expected, **fields):
            download_requests_repo.update_download_request(request_id, status="cancelled")
            return apply_download_tracker_update(expected, **fields)

        with patch(
            "app.modules.download_tracker.apply_download_tracker_update",
            side_effect=cancel_then_persist,
        ):
            self.tracker._update_request(
                snapshot,
                [self._qb_task()],
                [GuangYaClient._to_offline_task({"taskId": "gy-1", "status": 2})],
            )
        get_download_request_result_5 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_5 is not None
        self.assertEqual(get_download_request_result_5["status"], "cancelled")
        with db.get_conn() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM download_log WHERE id=?", (log_id,)
                ).fetchone()[0],
                "submitted",
            )
        self.local_import.assert_not_called()
        self.organize.assert_not_called()
        self.staging.assert_not_called()
        self.notify.assert_not_called()

    def test_log_failure_keeps_both_backends_pollable_without_repeating_handoff(self):
        request_id = self._request()
        tasks = _QBTaskIndex([self._qb_task()], downloader_url="http://qb.invalid")
        for source in ("qb", "guangya"):
            download_requests_repo.add_download_log(source=source, request_id=request_id)
        row = download_requests_repo.get_download_request(request_id)
        done = GuangYaClient._to_offline_task({"taskId": "gy-1", "status": 2})
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER fail_log BEFORE UPDATE OF status ON download_log "
                "WHEN NEW.source='qb' AND NEW.status='success' "
                "BEGIN SELECT RAISE(ABORT, 'log unavailable'); END"
            )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "log unavailable"):
            self.tracker._update_request(row, tasks, [done])
        self.assertEqual(download_requests_repo.get_download_request(request_id), row)
        self.assertEqual([r["status"] for r in download_requests_repo.list_download_logs()], ["submitted"] * 2)
        self.local_import.assert_not_called()
        self.organize.assert_not_called()
        self.notify.assert_not_called()
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER fail_log")
        self.tracker._update_request(row, tasks, [done])
        self.assertEqual([r["status"] for r in download_requests_repo.list_download_logs()], ["success"] * 2)
        self.local_import.assert_called_once()
        self.organize.assert_called_once()
        self.notify.assert_called_once()

    def test_admission_projection_failure_rolls_back_before_logs_or_handoff(
        self,
    ) -> None:
        request_id = self._request(targets="qb", gy_status="")
        subscription_id = self._bind_admission(request_id)
        snapshot = download_requests_repo.get_download_request(request_id)
        log_id = download_requests_repo.add_download_log(
            source="qb", request_id=request_id, status="submitted"
        )
        with (
            patch(
                "app.repositories.media_subscriptions._sync_media_download_admissions_conn",
                side_effect=RuntimeError("isolated projection failure"),
            ),
            self.assertRaisesRegex(RuntimeError, "isolated projection failure"),
        ):
            self.tracker._update_request(
                snapshot, [self._qb_task()], [], gy_available=False
            )
        get_download_request_result_8 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_8 is not None
        assert snapshot is not None
        self.assertEqual(dict(get_download_request_result_8), dict(snapshot))
        self.assertEqual(
            media_subscriptions_repo.list_active_media_download_admissions(subscription_id)[0]["status"],
            "dispatching",
        )
        with db.get_conn() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM download_log WHERE id=?", (log_id,)
                ).fetchone()[0],
                "submitted",
            )
        self.local_import.assert_not_called()
        self.notify.assert_not_called()

    def test_changed_postprocessing_state_rejects_stale_handoff(self) -> None:
        request_id = self._request(
            targets="qb", gy_status="", qb_status="completed", status="completed"
        )
        snapshot = download_requests_repo.get_download_request(request_id)
        download_requests_repo.update_download_request(request_id, local_import_status="completed")
        self.tracker._update_request(
            snapshot, [self._qb_task()], [], gy_available=False
        )
        get_download_request_result_6 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_6 is not None
        self.assertEqual(
            get_download_request_result_6["local_import_status"], "completed"
        )
        self.local_import.assert_not_called()
        self.notify.assert_not_called()

    def test_notification_handoff_uses_only_the_active_repository_api(self) -> None:
        from app.repositories import download_requests

        self.assertFalse(hasattr(db, "renew_download_request_notification_lease"))
        self.assertFalse(hasattr(download_requests, "renew_download_request_notification_lease"))

    def test_notification_outbox_owns_transport_retries_after_tracker_handoff(self) -> None:
        import threading
        from app.modules import telegram_notification_center as center
        from app.notifier import TelegramSendResult

        request_id = self._request(
            status="completed", targets="qb", qb_status="completed", gy_status="",
            notification_event_status="completed", notification_delivery_status="pending",
        )
        with db.get_conn() as conn:
            conn.execute("UPDATE download_requests SET chat_id='100' WHERE id=?", (request_id,))
        with (
            patch.object(center, "_dispatch_stop", threading.Event()),
            patch.object(center, "allows_notification", return_value=True),
            patch.object(center, "send_event_result", side_effect=[
                TelegramSendResult(False, status_code=500, error="ServerError"),
                TelegramSendResult(True, message_id=101),
            ]) as transport,
        ):
            DownloadTracker._notify_completion(download_requests_repo.get_download_request(request_id), "completed", "", {})
            request = download_requests_repo.get_download_request(request_id)
            assert request is not None
            self.assertEqual(request["notification_delivery_status"], "sent")
            self.assertEqual(request["notification_attempts"], 0)
            with db.get_conn() as conn:
                outbox = conn.execute("SELECT * FROM telegram_notification_outbox").fetchone()
                self.assertEqual(outbox["status"], "retry_wait")
                self.assertEqual(outbox["attempts"], 1)
                conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at='2000-01-01 00:00:00'")
            DownloadTracker._notify_completion(request, "completed", "", {})
            self.assertEqual(transport.call_count, 1)
            self.assertTrue(center.drain_telegram_notifications())
            self.assertEqual(transport.call_count, 2)
            with db.get_conn() as conn:
                outbox = conn.execute("SELECT * FROM telegram_notification_outbox").fetchone()
                self.assertEqual((outbox["status"], outbox["message_id"]), ("sent", 101))
            center.drain_telegram_notifications()
            self.assertEqual(transport.call_count, 2)

    def test_tracker_retries_if_outbox_persistence_fails(self) -> None:
        from app.modules import telegram_notification_center as center

        request_id = self._request(
            status="failed", qb_status="failed", gy_status="failed",
            notification_event_status="failed", notification_delivery_status="pending",
        )
        with db.get_conn() as conn:
            conn.execute("UPDATE download_requests SET chat_id='100' WHERE id=?", (request_id,))
        with patch.object(center, "upsert_notification", side_effect=RuntimeError("outbox unavailable")):
            DownloadTracker._notify_completion(download_requests_repo.get_download_request(request_id), "failed", "failed", {})
        request = download_requests_repo.get_download_request(request_id)
        assert request is not None
        self.assertEqual(request["notification_delivery_status"], "retry_wait")
        self.assertEqual(request["notification_attempts"], 1)
        self.assertTrue(request["notification_next_retry_at"])
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM telegram_notification_outbox").fetchone()[0], 0)

    def test_resubmitted_request_can_finish_existing_notification_delivery(
        self,
    ) -> None:
        request_id = self._request(
            status="resubmitted",
            qb_status="completed",
            gy_status="resubmitted",
            local_import_status="completed",
            notification_delivery_status="pending",
            notification_event_status="manual_review",
            notification_next_retry_at=None,
        )
        self.notify.side_effect = DownloadTracker._notify_completion
        with patch.object(
            self.tracker.__class__, "_publish_lifecycle", return_value=True
        ):
            self.tracker._update_request(
                download_requests_repo.get_download_request(request_id),
                [],
                [],
                qb_available=False,
                gy_available=False,
            )
        get_download_request_result_7 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_7 is not None
        self.assertEqual(
            get_download_request_result_7["notification_delivery_status"], "sent"
        )
        self.assertNotIn(
            request_id, {row["id"] for row in download_requests_repo.list_active_download_requests()}
        )
        persisted = self.notify.call_args.args[0]
        self.assertEqual(persisted["status"], "resubmitted")

    def test_other_backend_manual_review_does_not_strand_cloud_settle_retry(self):
        self._check_dual_target_cloud_settle_retry(clear_attention=False)

    def test_acknowledging_qb_attention_preserves_cloud_settle_retry(self):
        self._check_dual_target_cloud_settle_retry(clear_attention=True)

    def _check_dual_target_cloud_settle_retry(self, *, clear_attention: bool):
        request_id = self._request(
            status="manual_review", qb_status="manual_review", gy_status="submitted",
            gy_isolated=1, gy_target_dir="stage", gy_staging_parent_dir="parent",
            gy_staging_name="stage", gy_expected_file_count=1,
            notification_delivery_status="sent",
        )
        cloud = SimpleNamespace(
            logged_in=True,
            file_info=lambda _: GuangYaFile("stage", "stage", True, parent_id="parent"),
            list_dir=lambda _: [GuangYaFile("file", "media.mkv", False, size=100, etag="stable", parent_id="stage")],
        )
        self.staging.side_effect = lambda row: DownloadTracker._staging_ready_for_organize(self.tracker, row)
        self.organize.side_effect = lambda row: download_requests_repo.claim_download_request_organize(int(row["id"]))
        self.notify.side_effect = DownloadTracker._notify_completion
        with (
            patch.object(self.tracker, "_run_staging_reconciliation_if_due", return_value=0),
            patch.object(self.tracker, "_run_torrent_data_cleanup_if_due", return_value=0),
            patch.object(self.tracker, "_gy_tasks", return_value=(True, [{"id": "gy-1", "status": "completed", "progress": 1.0}])) as gy_poll,
            patch.object(self.tracker, "_qb_tasks") as qb_poll,
            patch("app.modules.download_tracker.GuangYaClient", return_value=cloud),
            patch("app.modules.download_tracker.close_guangya_client"),
            patch.object(DownloadTracker, "_publish_lifecycle", return_value=True),
        ):
            self.assertEqual(self.tracker.run_once(), 1)
            row = download_requests_repo.get_download_request(request_id)
            assert row is not None
            self.assertEqual((row["status"], row["gy_status"], row["organize_status"]), ("manual_review", "completed", "settling"))
            self.assertEqual(row["notification_delivery_status"], "sent")
            self.organize.assert_not_called()
            self.assertNotIn(request_id, {r["id"] for r in download_requests_repo.list_active_download_requests()})
            if clear_attention:
                result = download_requests_repo.clear_download_request_attentions([request_id])
                self.assertEqual(result["cleared"], [request_id])
                self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request_id), 0)
            download_requests_repo.update_download_request(request_id, organize_next_retry_at="2000-01-01 00:00:00")
            self.assertEqual(self.tracker.run_once(), 1)
            self.organize.assert_called_once()
            row = download_requests_repo.get_download_request(request_id)
            assert row is not None
            self.assertEqual(row["status"], "manual_review")
            self.assertEqual(row["gy_settle_stable_count"], 2)
            self.assertEqual(row["organize_started"], 1)
            self.assertEqual(self.tracker.run_once(), 0)
            gy_poll.assert_called_once()
            qb_poll.assert_not_called()

    def test_cloud_followup_selection_and_claim_share_terminal_guards(self):
        for fields in (
            {}, {"status": "manual_review"}, {"targets": "qb"},
            {"status": "cancelled"}, {"status": "resubmitted"}, {"status": "failed"},
            {"organize_started": -1}, {"organize_started": 1},
            {"organize_status": "cleared"}, {"organize_status": "resubmitted"},
            {"attention_cleared_at": "2026-10-06 00:00:00"}, {"gy_status": "manual_review"},
        ):
            with self.subTest(fields=fields):
                values = dict(status="completed", targets="both", qb_status="manual_review", gy_status="completed",
                    organize_started=0, organize_status="", attention_cleared_at="", notification_delivery_status="sent")
                values.update(fields)
                request_id = self._request(**values)
                # 告警裁决字段不允许通过普通状态更新器写入；此处种入历史行夹具。
                with db.get_conn() as conn:
                    conn.execute("UPDATE download_requests SET attention_cleared_at=? WHERE id=?", (values["attention_cleared_at"], request_id))
                selected = request_id in {row["id"] for row in download_requests_repo.list_active_download_requests()}
                self.assertEqual(selected, download_requests_repo.claim_download_request_organize(request_id))
                self.assertEqual(selected, not fields or fields == {"status": "manual_review"})

    def test_cancelled_request_is_not_polled_for_stale_notification_or_import(
        self,
    ) -> None:
        request_id = self._request(
            status="cancelled",
            qb_status="completed",
            local_import_status="pending",
            notification_delivery_status="pending",
            notification_event_status="completed",
            notification_next_retry_at=None,
        )
        for cursor in (0, request_id):
            self.assertNotIn(
                request_id,
                {
                    row["id"]
                    for row in download_requests_repo.list_active_download_requests(
                        include_local_import=True,
                        after_id=cursor,
                        wrap=True,
                    )
                },
            )


if __name__ == "__main__":
    unittest.main()
