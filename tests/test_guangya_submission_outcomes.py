"""光鸭离线提交部分成功/未知终态的防重复提交回归测试。"""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from app.modules.download_dispatcher import (
    _submit_guangya,
    dispatch_missing_targets,
    dispatch_request,
    public_dispatch_summary,
)
from app.modules.download_tracker import DownloadTracker
from app.repositories import download_requests as download_requests_repo
from tests.support import assert_present, isolated_test_database


class GuangYaSubmissionOutcomeTests(unittest.TestCase):
    @staticmethod
    def _request_row(request_id: int = 91) -> dict:
        return {
            "id": request_id,
            "title": "Partial Batch",
            "source_value": "magnet:?xt=urn:btih:partial",
            "kind": "magnet",
            "torrent_data": None,
            "qb_status": "",
            "gy_status": "",
        }

    @staticmethod
    def _partial_result() -> dict:
        return {
            "ok": False,
            "partial_success": True,
            "outcome_unknown": True,
            "task_ids": ["gy-accepted"],
            "batch_count": 2,
            "selected_count": 24,
            "error": "第 2 批返回超时，部分任务可能已经提交",
            "decision": {"target_dir_id": "target", "target_dir_name": "下载"},
            "staging": {"isolated": True, "parent_id": "parent", "name": "MF-91"},
        }

    def _create_partial_request(self) -> int:
        self.enterContext(isolated_test_database())
        request_id, _ = download_requests_repo.create_download_request(
            "partial-batch", "magnet", "Partial Batch", "magnet:?xt=urn:btih:" + "a" * 40,
        )
        return request_id

    def _assert_partial_outcome(self, request_id: int, result: dict) -> None:
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "submitted")
        self.assertTrue(result["outcome_unknown"])
        self.assertTrue(result["review_required"])
        saved = assert_present(download_requests_repo.get_download_request(request_id))
        self.assertEqual((saved["status"], saved["gy_status"]), ("submitted", "outcome_unknown"))
        self.assertIsNone(saved["completed_at"])
        self.assertEqual(saved["gy_task_id"], "gy-accepted")
        self.assertEqual(json.loads(saved["gy_task_ids"]), ["gy-accepted"])
        self.assertEqual(saved["gy_batch_count"], 2)
        logs = download_requests_repo.download_log_page(source="guangya")["items"]
        self.assertEqual(
            [(row["request_id"], row["status"], row["backend_task_id"]) for row in logs],
            [(request_id, "outcome_unknown", "gy-accepted")],
        )

    def test_dispatch_request_preserves_partial_submission_as_outcome_unknown(self):
        request_id = self._create_partial_request()
        with patch("app.modules.download_dispatcher.submit_offline", return_value=self._partial_result()) as submit:
            result = dispatch_request(request_id, "guangya")
            replay = dispatch_request(request_id, "guangya")

        self.assertTrue(replay["duplicate"])
        submit.assert_called_once()
        self._assert_partial_outcome(request_id, result)

    def test_dispatch_missing_target_preserves_partial_submission_as_outcome_unknown(self):
        request_id = self._create_partial_request()
        qb_task_id = "a" * 40
        self.assertTrue(download_requests_repo.claim_download_request(request_id, "qb", qb_save_path="/downloads"))
        self.assertEqual(download_requests_repo.finalize_download_request_submission(
            request_id, ("qb",), qb_status="submitted", qb_task_id=qb_task_id,
        ), "submitted")
        with patch("app.modules.download_dispatcher.submit_offline", return_value=self._partial_result()) as submit:
            result = dispatch_missing_targets(request_id, "guangya", qb_runtime_config={})
            replay = dispatch_missing_targets(request_id, "guangya", qb_runtime_config={})

        self.assertTrue(result["handled"])
        self.assertTrue(replay["duplicate"])
        submit.assert_called_once()
        self._assert_partial_outcome(request_id, result)
        saved = assert_present(download_requests_repo.get_download_request(request_id))
        self.assertEqual((saved["qb_status"], saved["qb_task_id"]), ("submitted", qb_task_id))

    def test_torrent_submission_passes_original_bytes_to_guangya_resolver(self):
        torrent_data = b"private-torrent-bytes"
        row = {
            "id": 95,
            "title": "Torrent upload",
            "source_value": "magnet:?xt=urn:btih:" + "a" * 40,
            "kind": "torrent",
            "torrent_data": torrent_data,
        }
        with patch(
            "app.modules.download_dispatcher.submit_offline",
            return_value={"ok": True, "task_ids": ["gy-task"]},
        ) as submit:
            result = _submit_guangya(row)

        self.assertTrue(result["ok"])
        self.assertEqual(result["task_id"], "gy-task")
        self.assertEqual(submit.call_args.kwargs["torrent_data"], torrent_data)

    def test_staging_is_persisted_before_offline_provider_submission(self):
        row = self._request_row(96)

        def submit_side_effect(*_args, **kwargs):
            kwargs["on_staging_created"]({
                "id": "stage-96",
                "parent_id": "parent",
                "parent_name": "下载",
                "name": "MF-96-Partial-Batch",
            })
            return {"ok": True, "task_ids": ["gy-task"]}

        with patch(
            "app.modules.download_dispatcher.submit_offline",
            side_effect=submit_side_effect,
        ), patch(
            "app.repositories.download_requests.bind_download_request_guangya_staging",
            return_value=True,
        ) as bind:
            result = _submit_guangya(row)

        self.assertTrue(result["ok"])
        bind.assert_called_once_with(
            96,
            staging_id="stage-96",
            parent_id="parent",
            staging_name="MF-96-Partial-Batch",
            target_name="下载 / MF-96-Partial-Batch",
        )

    def test_staging_persistence_rejection_stops_offline_submission(self):
        row = self._request_row(97)

        def submit_side_effect(*_args, **kwargs):
            kwargs["on_staging_created"]({
                "id": "stage-97",
                "parent_id": "parent",
                "parent_name": "下载",
                "name": "MF-97-Partial-Batch",
            })

        with patch(
            "app.modules.download_dispatcher.submit_offline",
            side_effect=submit_side_effect,
        ), patch(
            "app.repositories.download_requests.bind_download_request_guangya_staging",
            return_value=False,
        ):
            with self.assertRaisesRegex(RuntimeError, "请求已失效"):
                _submit_guangya(row)

    def test_public_failure_keeps_content_rejection_without_raw_provider_details(self):
        for succeeded in ([], ["qb"]):
            for error in (
                "文件违规",
                "guangya: 文件违规",
                "guangya: 光鸭任务创建失败: 文件违规 <b>private</b> "
                "https://private.example/file?token=secret magnet:?xt=urn:btih:private",
            ):
                with self.subTest(succeeded=succeeded, error=error):
                    summary = public_dispatch_summary({
                        "succeeded": succeeded, "failed": ["guangya"], "error": error,
                    })
                    self.assertEqual(summary["error"], "光鸭返回：文件违规")
                    self.assertEqual(summary["status"], "partial" if succeeded else "failed")
                    self.assertEqual(summary["succeeded"], succeeded)
                    self.assertEqual(summary["failed"], ["guangya"])
                    self.assertEqual(summary["ok"], bool(succeeded))
                    self.assertEqual(public_dispatch_summary(summary), summary)
                    self.assertNotIn("private", json.dumps(summary))
                    self.assertNotIn("secret", json.dumps(summary))

    def test_content_rejection_does_not_override_unknown_or_duplicate_outcome(self):
        for outcome in (
            {"outcome_unknown": True},
            {"review_required": True},
            {"status": "manual_review"},
            {"duplicate": True, "existing_status": "submitted"},
        ):
            with self.subTest(outcome=outcome):
                summary = public_dispatch_summary({
                    "succeeded": [], "failed": ["guangya"],
                    "error": "guangya: 文件违规", **outcome,
                })
                self.assertEqual(summary["status"], "duplicate" if outcome.get("duplicate") else "manual_review")
                self.assertNotIn("unknown_targets", summary)
                self.assertNotIn("文件违规", summary["error"])
                if not outcome.get("duplicate"):
                    self.assertIn("勿直接重复提交", summary["error"])

    def test_public_unknown_targets_requires_per_target_evidence_and_filters_backend_names(self):
        raw = {"status": "manual_review", "succeeded": ["qb"], "failed": ["guangya"],
               "unknown_targets": ["qb", "guangya", "guangya", "both", ["fake"], {"private": "value"}]}
        filtered = public_dispatch_summary(raw)
        self.assertEqual(filtered["unknown_targets"], ["guangya"])
        self.assertEqual(public_dispatch_summary(filtered), filtered)

        # 旧的原始结果可能仍有目标证据；仅有根状态或文本的回执无法指认目标。
        legacy = {key: value for key, value in raw.items() if key != "unknown_targets"}
        self.assertNotIn("unknown_targets", public_dispatch_summary({**legacy, "results": {"guangya": True}}))
        self.assertEqual(public_dispatch_summary({**legacy, "results": {
            "guangya": {"ok": False, "partial_success": True, "task_ids": ["private-id"]},
            "other": {"ok": False, "outcome_unknown": True},
        }}), filtered)

    def test_public_failure_distinguishes_torrent_from_magnet_resolution(self):
        summary = public_dispatch_summary({
            "ok": False,
            "status": "failed",
            "succeeded": [],
            "failed": ["guangya"],
            "error": "guangya: 种子文件未解析到可验证文件列表（尝试 1 次）",
        })

        self.assertEqual(summary["error"], "光鸭种子未解析到有效文件列表")

    def test_tracker_reconciles_unknown_submission_with_known_task_id(self):
        tracker = DownloadTracker()
        row = {
            **self._request_row(93),
            "status": "submitted",
            "gy_status": "outcome_unknown",
            "gy_task_id": "gy-accepted",
            "gy_task_ids": json.dumps(["gy-accepted"]),
            "gy_batch_count": 1,
            "organize_started": 1,
        }
        task = {"id": "gy-accepted", "status": "completed", "progress": 1.0}
        with patch(
            "app.modules.download_tracker.apply_download_tracker_update", side_effect=lambda snapshot, **fields: {**snapshot, **fields}
        ) as update, patch.object(tracker, "_update_backend_log"), patch.object(
            tracker, "_notify_completion"
        ):
            tracker._update_request(row, [], [task], qb_available=False, gy_available=True)

        self.assertEqual(update.call_args.kwargs["gy_status"], "completed")
        self.assertEqual(update.call_args.kwargs["status"], "completed")

    def test_tracker_routes_incomplete_batch_identity_to_manual_review(self):
        tracker = DownloadTracker()
        row = {
            **self._request_row(94),
            "status": "submitted",
            "gy_status": "outcome_unknown",
            "gy_task_id": "gy-accepted",
            "gy_task_ids": json.dumps(["gy-accepted"]),
            "gy_batch_count": 2,
            "organize_started": 0,
        }
        task = {"id": "gy-accepted", "status": "downloading", "progress": 0.5}
        with patch(
            "app.modules.download_tracker.apply_download_tracker_update", side_effect=lambda snapshot, **fields: {**snapshot, **fields}
        ) as update, patch.object(tracker, "_update_backend_log"), patch.object(
            tracker, "_notify_completion"
        ):
            tracker._update_request(row, [], [task], qb_available=False, gy_available=True)

        self.assertEqual(update.call_args.kwargs["gy_status"], "manual_review")
        self.assertEqual(update.call_args.kwargs["status"], "manual_review")
        self.assertIn("勿直接重复提交", update.call_args.kwargs["error"])


if __name__ == "__main__":
    unittest.main()
