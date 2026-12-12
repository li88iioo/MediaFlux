from __future__ import annotations

from typing import cast
from app.clients.tmdb import TMDBClient

import json
import subprocess
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import database as db
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_probe as media_probe_repo
from app.clients.ai_recognition import AIRecognitionInput, AIRecognitionResult
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.discovery.models import ProviderTimeout
from app.modules.download_tracker import DownloadTracker
from app.modules.download_staging_snapshot import read_staging_snapshot
from app.modules.media_probe import ProbeBudget, probe_media_profile
from app.modules.organize import OrganizePlan, OrganizeRules, Organizer
from app.modules.organize_tasks import OrganizeTaskManager
from app.modules.scraper import (
    MatchResult,
    TMDBScraper,
    verified_automatic_identity_proof,
)
from tests.support import IsolatedDatabaseTestCase, release_parse_result


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload


class _ImmediateThread:
    def __init__(self, *, target, args=(), **_kwargs):
        self.target = target
        self.args = args

    def start(self):
        self.target(*self.args)

    def is_alive(self):
        return False


def _immediate_operation_manager() -> SimpleNamespace:
    def start_operation(_operation, _reference, callback, **_kwargs):
        callback()
        return {"ok": True, "task_id": "operation-task"}

    return SimpleNamespace(start_operation=Mock(side_effect=start_operation))


class AutoOrganizeHardeningTests(IsolatedDatabaseTestCase):
    def test_requires_manual_request_cannot_reenter_download_admission(self):
        request_id, _ = download_requests_repo.create_download_request("manual-staging-reentry-fixture", "magnet")
        download_requests_repo.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed",
            gy_isolated=1, gy_target_dir="stage", gy_staging_cleanup_status="retained",
            organize_started=1, organize_status="requires_manual", organize_task_id="old-task",
        )

        self.assertFalse(download_requests_repo.claim_download_request_organize(request_id))
        get_download_request_result = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result is not None
        self.assertEqual(get_download_request_result["organize_status"], "requires_manual")
        self.assertIn("stage", download_requests_repo.list_protected_guangya_staging_ids())

    def test_moved_staging_cannot_reuse_a_previous_stable_snapshot(self):
        tracker = DownloadTracker()
        row = {
            "id": 7, "gy_isolated": 1, "gy_target_dir": "stage",
            "gy_staging_parent_dir": "old-parent", "gy_staging_name": "MF-7-Fixture",
            "gy_status": "completed", "gy_settle_stable_count": 2,
            "gy_settle_snapshot": "old-stable-snapshot",
        }
        cloud = SimpleNamespace(
            logged_in=True, close=Mock(), file_info=Mock(return_value=GuangYaFile(
                "stage", "MF-7-Fixture", True, parent_id="new-parent",
            )),
        )
        with patch("app.modules.download_tracker.GuangYaClient", return_value=cloud), patch.object(
            tracker, "_fail_settle",
        ) as fail, patch("app.modules.download_tracker.read_staging_snapshot") as scan:
            self.assertFalse(tracker._staging_ready_for_organize(row))

        scan.assert_not_called()
        self.assertIn("身份已变化", fail.call_args.args[1])

    def test_download_staging_identity_is_bound_before_provider_write(self):
        request_id, created = download_requests_repo.create_download_request(
            "staging-bind-before-provider",
            "magnet",
            title="Bound staging",
            source_value="magnet:?xt=urn:btih:" + "a" * 40,
        )
        self.assertTrue(created)
        download_requests_repo.update_download_request(
            request_id,
            targets="guangya",
            status="submitting",
            gy_status="submitting",
        )

        self.assertTrue(download_requests_repo.bind_download_request_guangya_staging(
            request_id,
            staging_id="stage-bound",
            parent_id="parent",
            staging_name="MF-stage-bound",
            target_name="下载 / MF-stage-bound",
        ))
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row["gy_target_dir"], "stage-bound")
        self.assertEqual(row["gy_staging_parent_dir"], "parent")
        self.assertEqual(row["gy_staging_cleanup_status"], "pending")

        download_requests_repo.update_download_request(request_id, status="cancelled", gy_status="cancelled")
        self.assertFalse(download_requests_repo.bind_download_request_guangya_staging(
            request_id,
            staging_id="stage-late",
            parent_id="parent",
            staging_name="MF-stage-late",
            target_name="下载 / MF-stage-late",
        ))

    def test_staging_finalize_claim_is_identity_bound_and_leased(self):
        request_id, _ = download_requests_repo.create_download_request(
            "staging-finalize-lease",
            "magnet",
            title="Finalize staging",
            source_value="magnet:?xt=urn:btih:" + "b" * 40,
        )
        download_requests_repo.update_download_request(
            request_id,
            targets="guangya",
            status="completed",
            gy_status="completed",
            gy_isolated=1,
            gy_target_dir="stage-finalize",
            gy_staging_parent_dir="parent",
            gy_staging_name="MF-stage-finalize",
            gy_staging_cleanup_status="pending",
        )

        self.assertTrue(download_requests_repo.claim_download_request_staging_finalize(
            request_id,
            staging_id="stage-finalize",
            parent_id="parent",
            staging_name="MF-stage-finalize",
        ))
        self.assertFalse(download_requests_repo.claim_download_request_staging_finalize(
            request_id,
            staging_id="stage-finalize",
            parent_id="parent",
            staging_name="MF-stage-finalize",
        ))
        self.assertFalse(download_requests_repo.claim_download_request_staging_finalize(
            request_id,
            staging_id="wrong-stage",
            parent_id="parent",
            staging_name="MF-stage-finalize",
        ))

    def test_active_isolated_download_staging_is_globally_protected(self):
        protected_id, _ = download_requests_repo.create_download_request(
            "protected-download-staging",
            "magnet",
            source_value="magnet:?xt=urn:btih:" + "c" * 40,
        )
        completed_id, _ = download_requests_repo.create_download_request(
            "completed-download-staging",
            "magnet",
            source_value="magnet:?xt=urn:btih:" + "d" * 40,
        )
        download_requests_repo.update_download_request(
            protected_id,
            gy_isolated=1,
            gy_target_dir="stage-protected",
            gy_staging_cleanup_status="retained",
        )
        download_requests_repo.update_download_request(
            completed_id,
            gy_isolated=1,
            gy_target_dir="stage-cleaned",
            gy_staging_cleanup_status="completed",
        )

        self.assertEqual(
            download_requests_repo.list_protected_guangya_staging_ids(),
            {"stage-protected"},
        )


    def test_web_rules_override_is_rejected_instead_of_creating_second_authority(self):
        from app.routes.guangya_api import _build_rules

        # 旧页面固定发送的空对象不构成覆盖，仍读取唯一的持久化配置。
        rules = _build_rules({"target_dir_id": "target", "rules": {}})
        self.assertEqual(rules.target_dir_id, "target")

        with self.assertRaisesRegex(ValueError, "不支持请求级 rules 覆盖"):
            _build_rules({
                "target_dir_id": "target",
                "rules": {"automatic_match_preset": "aggressive"},
            })

    def test_empty_directory_cleanup_requires_explicit_safe_capability(self):
        delete_empty = Mock()
        organizer = Organizer(
            client=cast(GuangYaClient, SimpleNamespace(delete_empty_directory=delete_empty)),
            scraper=cast(TMDBScraper, object()),
        )

        report = organizer._clean_empty_dirs_report([
            ("empty-dir", 2, "dir-etag", 123),
        ])

        self.assertEqual(report["cleaned"], 0)
        self.assertEqual(report["unsupported"], 1)
        self.assertIn("不支持安全空目录清理", report["reasons"][0])
        delete_empty.assert_not_called()

    def test_multibatch_selection_without_all_task_ids_is_not_auto_trackable(self):
        raw = Mock()
        raw.request.side_effect = [
            _Response({"code": 0, "data": {"taskId": "task-a"}}),
            _Response({"code": 0, "data": {}}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            client = GuangYaClient(token_file=Path(tmp) / "missing-token.json")
            raw.token = ""
            raw.refresh_token_value = ""
            raw.token_expires_at = None
            client._raw = raw

            result = client.add_offline_selection("magnet:?xt=urn:btih:test", "target", list(range(501)))

        self.assertFalse(result["ok"])
        self.assertTrue(result["partial_success"])
        self.assertTrue(result["tracking_incomplete"])
        self.assertEqual(result["task_ids"], ["task-a"])

    def test_tracker_waits_for_all_persisted_guangya_tasks(self):
        tracker = DownloadTracker()
        row = {
            "id": 7, "title": "Batch", "status": "downloading", "chat_id": "100",
            "qb_status": "", "gy_status": "downloading", "qb_task_id": "",
            "gy_task_id": "gy-1", "gy_task_ids": json.dumps(["gy-1", "gy-2"]),
            "gy_batch_count": 2, "source_value": "magnet:?xt=urn:btih:test",
            "organize_started": 0, "gy_target_dir": "source", "gy_target_name": "Batch",
        }
        one_done = [
            {"id": "gy-1", "status": "completed", "progress": 1},
            {"id": "gy-2", "status": "downloading", "progress": 0.5},
        ]
        all_done = [
            {"id": "gy-1", "status": "completed", "progress": 1},
            {"id": "gy-2", "status": "completed", "progress": 1},
        ]
        with patch.object(tracker, "_start_organize") as start, patch.object(
            tracker, "_update_backend_log"
        ), patch("app.modules.download_tracker.apply_download_tracker_update", side_effect=lambda snapshot, **fields: {**snapshot, **fields}) as update, patch(
            "app.modules.download_tracker.DownloadTracker._publish_lifecycle"
        ):
            tracker._update_request(row, [], one_done)
            self.assertEqual(update.call_args.kwargs["gy_status"], "downloading")
            start.assert_not_called()
            tracker._update_request(row, [], all_done)
            self.assertEqual(update.call_args.kwargs["gy_status"], "completed")
            start.assert_called_once_with({**row, **update.call_args.kwargs})

    def test_tracker_waits_for_expected_staging_files_before_organize(self):
        tracker = DownloadTracker()
        row = {
            "id": 71, "title": "Batch", "status": "downloading", "chat_id": "100",
            "qb_status": "", "gy_status": "downloading", "qb_task_id": "",
            "gy_task_id": "gy-1", "gy_task_ids": json.dumps(["gy-1"]),
            "gy_batch_count": 1, "source_value": "magnet:?xt=urn:btih:test",
            "organize_started": 0, "organize_status": "",
            "gy_target_dir": "staging", "gy_target_name": "Batch",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-71", "gy_expected_file_count": 13,
            "gy_settle_attempts": 0, "gy_settle_snapshot": "",
            "gy_settle_stable_count": 0,
        }
        done = [{"id": "gy-1", "status": "completed", "progress": 1}]
        client = SimpleNamespace(
            logged_in=True,
            file_info=Mock(return_value=GuangYaFile(
                "staging", "MF-71", True, parent_id="parent", etag="dir",
            )),
            list_dir=Mock(return_value=[
                GuangYaFile(f"f-{index}", f"Episode-{index}.mkv", False, 1024, f"e-{index}", "staging")
                for index in range(3)
            ]),
        )
        with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch.object(
            tracker, "_start_organize"
        ) as start, patch.object(tracker, "_update_backend_log"), patch(
            "app.modules.download_tracker.apply_download_tracker_update",
            side_effect=lambda snapshot, **fields: {**snapshot, **fields},
        ) as update, patch("app.modules.download_tracker.DownloadTracker._publish_lifecycle"):
            tracker._update_request(row, [], done)

        start.assert_not_called()
        settle_updates = [call.kwargs for call in update.call_args_list if call.kwargs.get("organize_status") == "settling"]
        self.assertEqual(len(settle_updates), 1)
        self.assertEqual(settle_updates[0]["gy_settle_observed_file_count"], 3)
        self.assertIn("3/13", settle_updates[0]["organize_error"])

    def test_tracker_starts_organize_after_expected_staging_files_arrive(self):
        tracker = DownloadTracker()
        files = [
            GuangYaFile(f"f-{index}", f"Episode-{index}.mkv", False, 1024, f"e-{index}", "staging")
            for index in range(3)
        ]
        snapshot_client = SimpleNamespace(list_dir=Mock(return_value=files))
        _, settled_snapshot, _ = read_staging_snapshot(cast(GuangYaClient, snapshot_client), "staging")
        row = {
            "id": 72, "title": "Batch", "status": "downloading", "chat_id": "100",
            "qb_status": "", "gy_status": "downloading", "qb_task_id": "",
            "gy_task_id": "gy-1", "gy_task_ids": json.dumps(["gy-1"]),
            "gy_batch_count": 1, "source_value": "magnet:?xt=urn:btih:test",
            "organize_started": 0, "organize_status": "settling",
            "gy_target_dir": "staging", "gy_target_name": "Batch",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-72", "gy_expected_file_count": 3,
            "gy_settle_attempts": 1, "gy_settle_snapshot": settled_snapshot,
            "gy_settle_stable_count": 1,
        }
        done = [{"id": "gy-1", "status": "completed", "progress": 1}]
        client = SimpleNamespace(
            logged_in=True,
            file_info=Mock(return_value=GuangYaFile(
                "staging", "MF-72", True, parent_id="parent", etag="dir",
            )),
            list_dir=Mock(return_value=files),
        )
        with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch.object(
            tracker, "_start_organize"
        ) as start, patch.object(tracker, "_update_backend_log"), patch(
            "app.modules.download_tracker.apply_download_tracker_update",
            side_effect=lambda snapshot, **fields: {**snapshot, **fields},
        ) as persist, patch("app.modules.download_tracker.DownloadTracker._publish_lifecycle"):
            tracker._update_request(row, [], done)

        completed, settled = persist.call_args_list
        start.assert_called_once_with({**row, **completed.kwargs})
        self.assertEqual(settled.args[0], start.call_args.args[0])
        self.assertEqual(settled.kwargs["organize_status"], "queued")

    def test_tracker_does_not_start_when_expected_count_is_visible_but_snapshot_is_new(self):
        tracker = DownloadTracker()
        row = {
            "id": 73, "title": "Batch", "status": "downloading", "chat_id": "100",
            "qb_status": "", "gy_status": "downloading", "qb_task_id": "",
            "gy_task_id": "gy-1", "gy_task_ids": json.dumps(["gy-1"]),
            "gy_batch_count": 1, "source_value": "magnet:?xt=urn:btih:test",
            "organize_started": 0, "organize_status": "settling",
            "gy_target_dir": "staging", "gy_target_name": "Batch",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-73", "gy_expected_file_count": 3,
            "gy_settle_attempts": 1, "gy_settle_snapshot": "",
            "gy_settle_stable_count": 0,
        }
        done = [{"id": "gy-1", "status": "completed", "progress": 1}]
        client = SimpleNamespace(
            logged_in=True,
            file_info=Mock(return_value=GuangYaFile(
                "staging", "MF-73", True, parent_id="parent", etag="dir",
            )),
            list_dir=Mock(return_value=[
                GuangYaFile(f"f-{index}", f"Episode-{index}.mkv", False, 1024, f"e-{index}", "staging")
                for index in range(3)
            ]),
        )
        with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch.object(
            tracker, "_start_organize"
        ) as start, patch.object(tracker, "_update_backend_log"), patch(
            "app.modules.download_tracker.apply_download_tracker_update",
            side_effect=lambda snapshot, **fields: {**snapshot, **fields},
        ) as update, patch("app.modules.download_tracker.DownloadTracker._publish_lifecycle"):
            tracker._update_request(row, [], done)

        start.assert_not_called()
        settle = next(
            call.kwargs for call in update.call_args_list
            if call.kwargs.get("organize_status") == "settling"
        )
        self.assertEqual(settle["gy_settle_stable_count"], 1)
        self.assertEqual(settle["strm_status"], "")

    def test_tracker_matches_unverified_magnet_by_unique_staging_directory(self):
        row = {
            "gy_task_id": "", "title": "磁力任务", "source_value": "magnet:?xt=urn:btih:test",
            "gy_target_dir": "staging-21", "gy_isolated": 1,
        }
        tasks = [
            {"id": "a", "name": "磁力任务", "target_dir": "staging-other", "raw": {}},
            {"id": "b", "name": "磁力任务", "target_dir": "staging-21", "raw": {}},
        ]

        match_gy_result = DownloadTracker._match_gy(row, tasks)
        assert match_gy_result is not None
        self.assertEqual(match_gy_result["id"], "b")

    def test_tracker_promotes_single_staged_item_when_auto_organize_is_unconfigured(self):
        tracker = DownloadTracker()
        row = {
            "id": 74, "title": "Movie Release", "chat_id": "",
            "gy_target_dir": "staging", "gy_target_name": "MF staging",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-74-Movie-Release",
        }
        staging_before = GuangYaFile(
            "staging", "MF-74-Movie-Release", True, parent_id="parent", etag="before",
        )
        child = GuangYaFile("video", "Movie.Release.mkv", False, parent_id="staging")
        moved = GuangYaFile("video", "Movie.Release.mkv", False, parent_id="parent")
        staging_after = GuangYaFile(
            "staging", "MF-74-Movie-Release", True, parent_id="parent",
            etag="after", updated_at=123,
        )
        client = SimpleNamespace(
            logged_in=True,
            file_info=Mock(side_effect=[staging_before, moved, staging_after]),
            list_dir=Mock(side_effect=[[child], [staging_before]]),
            move=Mock(return_value=True),
            rename=Mock(return_value=True),
            supports_guarded_empty_directory_delete=True,
            delete_empty_directory=Mock(return_value=True),
        )
        _, row["gy_settle_snapshot"], _ = read_staging_snapshot(cast(GuangYaClient, client), "staging", [child])
        manager = _immediate_operation_manager()
        with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch(
            "app.modules.download_tracker.get",
            side_effect=lambda key, default="": "" if key == "GY_ORGANIZE_TARGET_DIR" else default,
        ), patch("app.modules.download_tracker.get_organize_manager", return_value=manager), patch.object(
            download_requests_repo, "claim_download_request_staging_finalize", return_value=True,
        ), patch.object(download_requests_repo, "get_download_request", return_value=row), patch(
            "app.modules.download_tracker.apply_download_tracker_update", side_effect=lambda row, **fields: {**row, **fields}
        ) as update:
            tracker._start_organize(row)

        client.move.assert_called_once_with(["video"], "parent")
        client.delete_empty_directory.assert_called_once_with(
            "staging", expected_etag="after", expected_updated_at=123,
        )
        self.assertEqual(update.call_args.kwargs["gy_target_dir"], "parent")
        self.assertEqual(update.call_args.kwargs["gy_isolated"], 0)
        self.assertEqual(update.call_args.kwargs["gy_staging_cleanup_status"], "completed")
        self.assertEqual(update.call_args.kwargs["organize_status"], "skipped")
        self.assertIsNone(update.call_args.kwargs["organize_next_retry_at"])

    def test_tracker_renames_multi_item_staging_to_release_name_without_flattening(self):
        tracker = DownloadTracker()
        row = {
            "id": 75, "title": "Show Release", "chat_id": "",
            "gy_target_dir": "staging", "gy_target_name": "MF staging",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-75-Show-Release",
        }
        before = GuangYaFile(
            "staging", "MF-75-Show-Release", True, parent_id="parent", etag="before",
        )
        after = GuangYaFile(
            "staging", "Show Release", True, parent_id="parent", etag="after",
        )
        children = [
            GuangYaFile("e1", "Episode.S01E01.mkv", False, parent_id="staging"),
            GuangYaFile("e2", "Episode.S01E02.mkv", False, parent_id="staging"),
        ]
        client = SimpleNamespace(
            logged_in=True,
            file_info=Mock(side_effect=[before, after]),
            list_dir=Mock(side_effect=[children, [before], children, [after]]),
            move=Mock(return_value=True),
            rename=Mock(return_value=True),
        )
        _, row["gy_settle_snapshot"], _ = read_staging_snapshot(cast(GuangYaClient, client), "staging", children)
        manager = _immediate_operation_manager()
        with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch(
            "app.modules.download_tracker.get",
            side_effect=lambda key, default="": "" if key == "GY_ORGANIZE_TARGET_DIR" else default,
        ), patch("app.modules.download_tracker.get_organize_manager", return_value=manager), patch.object(
            download_requests_repo, "claim_download_request_staging_finalize", return_value=True,
        ), patch.object(download_requests_repo, "get_download_request", return_value=row), patch(
            "app.modules.download_tracker.apply_download_tracker_update", side_effect=lambda row, **fields: {**row, **fields}
        ) as update:
            tracker._start_organize(row)

        client.move.assert_not_called()
        client.rename.assert_called_once_with("staging", "Show Release")
        self.assertEqual(update.call_args.kwargs["gy_target_dir"], "staging")
        self.assertEqual(update.call_args.kwargs["gy_target_name"], "Show Release")
        self.assertEqual(update.call_args.kwargs["gy_isolated"], 0)
        self.assertEqual(update.call_args.kwargs["gy_staging_cleanup_status"], "completed")
        self.assertIsNone(update.call_args.kwargs["organize_next_retry_at"])

    def test_tracker_retains_staging_when_final_target_name_conflicts(self):
        tracker = DownloadTracker()
        row = {
            "id": 76, "title": "Show Release", "chat_id": "",
            "gy_target_dir": "staging", "gy_target_name": "MF staging",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-76-Show-Release",
        }
        staging = GuangYaFile(
            "staging", "MF-76-Show-Release", True, parent_id="parent", etag="before",
        )
        children = [
            GuangYaFile("e1", "Episode.S01E01.mkv", False, parent_id="staging"),
            GuangYaFile("e2", "Episode.S01E02.mkv", False, parent_id="staging"),
        ]
        conflict = GuangYaFile("existing", "Show Release", True, parent_id="parent")
        client = SimpleNamespace(
            logged_in=True,
            file_info=Mock(return_value=staging),
            list_dir=Mock(side_effect=[children, [staging, conflict]]),
            move=Mock(), rename=Mock(),
        )
        _, row["gy_settle_snapshot"], _ = read_staging_snapshot(cast(GuangYaClient, client), "staging", children)
        manager = _immediate_operation_manager()
        with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch(
            "app.modules.download_tracker.get",
            side_effect=lambda key, default="": "" if key == "GY_ORGANIZE_TARGET_DIR" else default,
        ), patch("app.modules.download_tracker.get_organize_manager", return_value=manager), patch.object(
            download_requests_repo, "claim_download_request_staging_finalize", return_value=True,
        ), patch.object(download_requests_repo, "get_download_request", return_value=row), patch(
            "app.modules.download_tracker.apply_download_tracker_update"
        ) as update:
            tracker._start_organize(row)

        client.move.assert_not_called()
        client.rename.assert_not_called()
        self.assertEqual(update.call_args.kwargs["gy_staging_cleanup_status"], "retained")
        self.assertIn("同名资源目录", update.call_args.kwargs["gy_staging_cleanup_error"])

    def test_tracker_releases_staging_finalize_lease_when_writer_is_busy(self):
        tracker = DownloadTracker()
        row = {
            "id": 77, "title": "Busy", "chat_id": "",
            "gy_target_dir": "staging", "gy_target_name": "MF staging",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-77-Busy",
        }
        manager = SimpleNamespace(
            start_operation=Mock(return_value={"ok": False, "error": "网盘整理任务正在运行"})
        )
        with patch(
            "app.modules.download_tracker.get",
            side_effect=lambda key, default="": "" if key == "GY_ORGANIZE_TARGET_DIR" else default,
        ), patch("app.modules.download_tracker.get_organize_manager", return_value=manager), patch.object(
            download_requests_repo, "claim_download_request_staging_finalize", return_value=True,
        ), patch("app.modules.download_tracker.GuangYaClient") as client_cls, patch.object(
            download_requests_repo, "update_download_request"
        ) as update:
            tracker._start_organize(row)

        client_cls.assert_not_called()
        self.assertEqual(update.call_args.kwargs["organize_status"], "queued")
        self.assertIn("正在运行", update.call_args.kwargs["organize_error"])
        assert (update.call_args.kwargs["organize_next_retry_at"]) is not None

    def test_staging_closeout_retries_only_transient_reads_and_rechecks_after_restart(self):
        after_write = {"uncertain_write", "readback_timeout", "changed_members", "late_collision", "old_name"}
        for case in ("recovered", "collision", "relocated", "exhausted", "permanent_read", *sorted(after_write)):
            with self.subTest(case=case):
                rid, _ = download_requests_repo.create_download_request(f"stage-closeout-{case}", "magnet", title="Release")
                stage = GuangYaFile(f"stage-{rid}", f"MF-{rid}", True, parent_id="parent")
                children = [GuangYaFile(str(i), f"Episode-{i}.mkv", False, size=i, parent_id=stage.file_id) for i in (1, 2)]
                current = stage
                parent_reads = 0

                def list_dir(parent_id):
                    nonlocal parent_reads
                    if parent_id == stage.file_id:
                        return children
                    self.assertEqual(parent_id, stage.parent_id)
                    parent_reads += 1
                    if case == "permanent_read":
                        raise ValueError("invalid parent response")
                    if case == "exhausted" or (parent_reads == 1 and case not in after_write):
                        raise TimeoutError("parent read failed")
                    if case == "collision" or (case == "late_collision" and parent_reads > 1):
                        return [current, GuangYaFile("other", "Release", True, parent_id="parent")]
                    return [current]

                def rename(file_id, name):
                    nonlocal current
                    self.assertEqual((file_id, name), (stage.file_id, "Release"))
                    if case != "old_name":
                        current = GuangYaFile(file_id, name, True, parent_id="parent")
                    if case in after_write - {"readback_timeout"}:
                        raise TimeoutError("rename was applied but response lost")
                    return True

                def file_info(_id):
                    if case == "readback_timeout" and current.name == "Release" and client.file_info.call_count == 3:
                        raise TimeoutError("post-write check unavailable")
                    return current

                client = SimpleNamespace(
                    logged_in=True, file_info=Mock(side_effect=file_info), list_dir=list_dir,
                    rename=Mock(side_effect=rename), move=Mock(),
                )
                _, snapshot, _ = read_staging_snapshot(cast(GuangYaClient, client), stage.file_id)
                download_requests_repo.update_download_request(
                    rid, targets="guangya", status="completed", gy_status="completed",
                    organize_status="queued", gy_target_dir=stage.file_id, gy_isolated=1,
                    gy_staging_parent_dir=stage.parent_id, gy_staging_name=stage.name,
                    gy_settle_stable_count=2, gy_settle_snapshot=snapshot,
                )

                def row():
                    value = download_requests_repo.get_download_request(rid)
                    assert value is not None
                    return value

                with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch(
                    "app.modules.download_tracker.get_organize_manager", return_value=_immediate_operation_manager(),
                ), patch("app.modules.download_tracker.get", side_effect=lambda _key, default="": default), patch.object(
                    DownloadTracker, "_notify_completion",
                ):
                    old_snapshot = row()
                    self.assertEqual(DownloadTracker().run_once(), 1)
                    if case != "permanent_read":
                        waiting = row()
                        self.assertEqual((waiting["organize_status"], waiting["organize_attempts"]), ("queued", 1))
                        self.assertIn("TimeoutError", waiting["organize_error"])
                        self.assertTrue(waiting["organize_next_retry_at"])
                        self.assertEqual(DownloadTracker().run_once(), 0)
                        if case == "readback_timeout":
                            # 先前轮次的落稳回执晚到，不得覆盖已记录的改名凭据。
                            DownloadTracker()._schedule_settle(
                                old_snapshot, observed=0, snapshot="", error="late response",
                            )
                            DownloadTracker()._retain_staging_without_organize(old_snapshot, "late failure")
                            self.assertEqual(dict(row()), dict(waiting))
                        if case == "changed_members":
                            children.pop()
                        if case == "relocated":
                            current = GuangYaFile(stage.file_id, stage.name, True, parent_id="other-parent")
                        db.init_db()
                        for _ in range(4 if case == "exhausted" else 1):
                            download_requests_repo.update_download_request(rid, organize_next_retry_at=None)
                            self.assertEqual(DownloadTracker().run_once(), 1)
                    final = row()
                    self.assertEqual(DownloadTracker().run_once(), 0)
                    self.assertEqual(dict(row()), dict(final))

                client.move.assert_not_called()
                self.assertEqual(client.rename.call_count, int(case in after_write or case == "recovered"))
                self.assertEqual(final["gy_status"], "completed")
                if case in {"recovered", "uncertain_write", "readback_timeout"}:
                    self.assertEqual(final["gy_target_name"], "Release")
                    self.assertEqual((final["gy_staging_cleanup_status"], final["gy_isolated"]), ("completed", 0))
                elif case == "relocated":
                    self.assertIn("身份", final["organize_error"])
                else:
                    self.assertEqual((final["gy_staging_cleanup_status"], final["gy_isolated"]), ("retained", 1))
                    if case == "exhausted":
                        self.assertEqual(parent_reads, 5)
                    elif case == "collision":
                        self.assertIn("同名", final["gy_staging_cleanup_error"])

    def test_staging_writer_rechecks_settled_members_and_recovers_single_move(self):
        for case in ("replaced", "missing", "new_parent", "timeout", "read_failed", "moved_again"):
            with self.subTest(case=case):
                rid, _ = download_requests_repo.create_download_request(f"staging-{case}", "magnet", title="Release")
                stage = GuangYaFile(f"stage-{rid}", f"MF-{rid}", True, parent_id="parent")
                video = GuangYaFile("video", "Movie.mkv", False, size=41, etag="original", parent_id=stage.file_id)
                extra = GuangYaFile("extra", "Second.mkv", False, parent_id=stage.file_id)
                changed = case in ("replaced", "missing", "new_parent")
                children = [video, extra] if changed else [video]
                replacement = GuangYaFile("other", video.name, False, size=video.size, parent_id=stage.file_id)
                published = GuangYaFile(video.file_id, video.name, False, size=video.size, etag=video.etag,
                                        parent_id="other-parent" if case == "moved_again" else "parent")
                def move(ids, parent):
                    self.assertEqual((ids, parent), (["video"], "parent"))
                    children.clear()
                    if case != "read_failed":
                        raise TimeoutError("lost response")

                def info(fid):
                    if fid == stage.file_id:
                        return stage
                    if case == "read_failed" and client.file_info.call_count == 3:
                        raise TimeoutError("read unavailable")
                    return published

                def list_dir(fid):
                    if fid == stage.file_id:
                        return list(children)
                    if fid == "folder":
                        return [video, extra]
                    return [stage]

                client = SimpleNamespace(logged_in=True, list_dir=list_dir, file_info=Mock(side_effect=info),
                    move=Mock(side_effect=move), rename=Mock(), supports_guarded_empty_directory_delete=True,
                    delete_empty_directory=Mock(return_value=True))
                _, digest, _ = read_staging_snapshot(cast(GuangYaClient, client), stage.file_id)
                download_requests_repo.update_download_request(
                    rid, targets="guangya", status="completed", gy_status="completed", organize_status="queued",
                    gy_target_dir=stage.file_id, gy_isolated=1, gy_staging_parent_dir=stage.parent_id,
                    gy_staging_name=stage.name, gy_settle_stable_count=2, gy_settle_snapshot=digest,
                    gy_expected_file_count=len(children),
                )

                def row():
                    result = download_requests_repo.get_download_request(rid)
                    assert result is not None
                    return result

                with patch("app.modules.download_tracker.GuangYaClient", return_value=client), patch(
                    "app.modules.download_tracker.get_organize_manager", return_value=_immediate_operation_manager(),
                ), patch("app.modules.download_tracker.get", side_effect=lambda _key, default="": default), patch.object(
                    DownloadTracker, "_notify_completion",
                ):
                    tracker = DownloadTracker()
                    self.assertTrue(tracker._staging_ready_for_organize(row()))
                    if changed:
                        children[:] = {"replaced": [replacement, extra], "missing": [video],
                                       "new_parent": [GuangYaFile("folder", "Folder", True, parent_id=stage.file_id)]}[case]
                    tracker._start_organize(row())
                    client.rename.assert_not_called()
                    if changed:
                        client.move.assert_not_called()
                        self.assertEqual((row()["organize_status"], row()["gy_settle_stable_count"]), ("settling", 1))
                        client.delete_empty_directory.assert_not_called()
                    else:
                        self.assertTrue(row()["organize_next_retry_at"])
                        db.init_db()
                        download_requests_repo.update_download_request(rid, organize_next_retry_at=None)
                        DownloadTracker().run_once()
                        client.move.assert_called_once()
                        if case == "moved_again":
                            self.assertEqual(row()["gy_staging_cleanup_status"], "retained")
                            client.delete_empty_directory.assert_not_called()
                        else:
                            self.assertEqual((row()["gy_target_dir"], row()["gy_isolated"]), ("parent", 0))
                            self.assertEqual(row()["gy_staging_cleanup_status"], "completed")
                            client.delete_empty_directory.assert_called_once()
                    download_requests_repo.update_download_request(rid, organize_started=-1)

    def test_tracker_does_not_write_stale_staging_snapshot(self):
        tracker = DownloadTracker()
        row = {
            "id": 78, "title": "Stale", "chat_id": "",
            "gy_target_dir": "staging", "gy_target_name": "MF staging",
            "gy_isolated": 1, "gy_staging_parent_dir": "parent",
            "gy_staging_name": "MF-78-Stale",
        }
        current = {**row, "gy_target_dir": "already-finalized", "gy_isolated": 0}
        manager = _immediate_operation_manager()
        with patch(
            "app.modules.download_tracker.get",
            side_effect=lambda key, default="": "" if key == "GY_ORGANIZE_TARGET_DIR" else default,
        ), patch("app.modules.download_tracker.get_organize_manager", return_value=manager), patch.object(
            download_requests_repo, "claim_download_request_staging_finalize", return_value=True,
        ), patch.object(download_requests_repo, "get_download_request", return_value=current), patch(
            "app.modules.download_tracker.GuangYaClient"
        ) as client_cls, patch.object(download_requests_repo, "update_download_request") as update:
            tracker._start_organize(row)

        client_cls.assert_not_called()
        update.assert_not_called()

    def test_tracker_respects_organize_backoff_while_other_backend_is_downloading(self):
        tracker = DownloadTracker()
        row = {
            "id": 8, "title": "Both", "status": "downloading", "chat_id": "100",
            "qb_status": "downloading", "gy_status": "completed", "qb_task_id": "qb-1",
            "gy_task_id": "gy-1", "gy_task_ids": "[]", "gy_batch_count": 0,
            "source_value": "magnet:?xt=urn:btih:test", "organize_started": 0,
            "organize_status": "queued", "gy_target_dir": "source", "gy_target_name": "Both",
            "organize_next_retry_at": (
                datetime.now() + timedelta(minutes=5)
            ).strftime("%Y-%m-%d %H:%M:%S"),
        }
        with patch.object(tracker, "_start_organize") as start, patch.object(
            tracker, "_update_backend_log"
        ), patch("app.modules.download_tracker.apply_download_tracker_update", side_effect=lambda snapshot, **fields: {**snapshot, **fields}), patch(
            "app.modules.download_tracker.DownloadTracker._publish_lifecycle"
        ):
            tracker._update_request(row, [], [])

        start.assert_not_called()

    def test_tracker_does_not_fallback_to_title_when_qb_hash_is_persisted(self):
        row = {"qb_task_id": "expected-hash", "title": "Same title"}
        tasks = [SimpleNamespace(hash="other-hash", name="Same title")]

        self.assertIsNone(DownloadTracker._match_qb(row, tasks))

    def test_tracker_does_not_claim_a_legacy_task_by_title_without_identity(self):
        row = {"qb_task_id": "", "title": "Same title"}
        task = SimpleNamespace(hash="other-hash", name="Same title")

        self.assertIsNone(DownloadTracker._match_qb(row, [task]))

    def test_tracker_does_not_title_match_http_submission_without_task_id(self):
        row = {"kind": "http", "qb_task_id": "", "title": "Same title"}
        task = SimpleNamespace(hash="other-hash", name="Same title")

        self.assertIsNone(DownloadTracker._match_qb(row, [task]))

    def test_tracker_marks_untrackable_ed2k_submission_for_manual_review(self):
        tracker = DownloadTracker()
        row = {
            "id": 91, "kind": "ed2k", "title": "Legacy link",
            "status": "submitted", "chat_id": "",
            "qb_status": "submitted", "gy_status": "",
            "qb_task_id": "", "gy_task_id": "", "organize_started": 0,
        }
        with patch.object(tracker, "_update_backend_log"), patch.object(
            tracker, "_notify_completion"
        ), patch("app.modules.download_tracker.apply_download_tracker_update", side_effect=lambda snapshot, **fields: {**snapshot, **fields}) as update:
            tracker._update_request(row, [], [], qb_available=True, gy_available=False)

        self.assertEqual(update.call_args.kwargs["qb_status"], "manual_review")
        self.assertEqual(update.call_args.kwargs["status"], "manual_review")
        self.assertIn("未返回可跟踪任务标识", update.call_args.kwargs["error"])

    def test_tracker_does_not_fallback_when_guangya_id_is_persisted(self):
        row = {
            "gy_task_id": "expected-id", "title": "Same title",
            "source_value": "magnet:?xt=urn:btih:same",
        }
        tasks = [{
            "id": "other-id", "name": "Same title",
            "raw": {"url": "magnet:?xt=urn:btih:same"},
        }]

        self.assertIsNone(DownloadTracker._match_gy(row, tasks))

    def test_tracker_recovers_legacy_guangya_by_source_but_never_title(self):
        row = {
            "gy_task_id": "", "title": "Same title",
            "source_value": "magnet:?xt=urn:btih:same",
        }
        source_task = {
            "id": "source-match", "name": "Other",
            "raw": {"url": "magnet:?xt=urn:btih:same"},
        }
        title_task = {"id": "title-match", "name": "Same title", "raw": {}}

        self.assertIs(DownloadTracker._match_gy(row, [source_task, title_task]), source_task)
        self.assertIsNone(DownloadTracker._match_gy(row, [source_task, {**source_task, "id": "duplicate-source"}]))
        row["source_value"] = ""
        self.assertIsNone(DownloadTracker._match_gy(row, [source_task, title_task]))

    def test_automatic_plan_requires_strict_confidence(self):
        scraper = Mock()
        scraper.supports_parent_path = True
        scraper.match.return_value = MatchResult(
            tmdb_id="100", title="Example", year="2026", media_type="movie",
            confidence=0.75, status="matched", need_confirm=False,
        )
        organizer = Organizer(client=Mock(), scraper=scraper)
        file = GuangYaFile("f", "Example.2026.mkv", False, 100, "etag", "source")

        plan = organizer._plan_one(file, "", OrganizeRules(), automatic=True)

        self.assertEqual(plan.action, "skip")
        assert plan.match is not None
        self.assertTrue(plan.match.need_confirm)
        self.assertIn("90%", plan.note)

    @staticmethod
    def _verified_episode_match(*, target_episode: int = 3) -> MatchResult:
        validation = {
            "required": True,
            "passed": True,
            "season": 1,
            "episode": target_episode,
            "episode_count": 12,
            "reason": "episode_verified",
        }
        return MatchResult(
            tmdb_id="9001",
            external_id="9001",
            provider="tmdb",
            title="Example Show",
            year="2024",
            media_type="tv",
            confidence=0.85,
            threshold=0.9,
            status="low_confidence",
            need_confirm=True,
            error="匹配置信度 85% 低于严格模式阈值 90%",
            metadata={
                "verified_automatic_identity_proof": {
                    "version": 2,
                    "kind": "tmdb_tv_episode_identity",
                    "provider": "tmdb",
                    "external_id": "9001",
                    "media_type": "tv",
                    "confidence": 0.85,
                    "recognition_threshold": 0.9,
                    "automatic_match_preset": "balanced",
                    "global_threshold": 0.9,
                    "strong_title_score": 0.85,
                    "candidate_count": 1,
                    "candidate_gap": 1.0,
                    "decision_constraints": [],
                    "selected_constraints": [],
                    "expected_year": "",
                    "candidate_year": "2024",
                    "source_title_key": "exampleshow",
                    "matched_title_key": "exampleshow",
                    "source_position": {"season": 1, "episode": 3},
                    "target_position": {
                        "season": 1, "episode": target_episode,
                    },
                    "position_validation": validation,
                },
            },
        )

    @staticmethod
    def _proof_scraper(match: MatchResult) -> TMDBScraper:
        client = SimpleNamespace(
            api_key="test-key",
            base_url="https://tmdb.test/3",
            config_error="",
            session=None,
        )
        scraper = TMDBScraper(client=cast(TMDBClient, client))
        scraper.match_mode = "strict"
        scraper.get_detail = Mock(return_value={
            "id": 9001,
            "genres": [],
            "origin_country": [],
            "first_air_date": "2024-01-01",
            "seasons": [{"season_number": 1, "episode_count": 12}],
        })
        scraper.match = Mock(return_value=match)
        return scraper

    def test_verified_low_score_episode_can_pass_only_in_automatic_planning(self):
        match = self._verified_episode_match()
        scraper = self._proof_scraper(match)
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Example.Show.S01E03.1080p.mkv", False, 100, "etag", "source"
        )

        automatic = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )
        manual = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=False
        )

        self.assertNotEqual(automatic.action, "skip")
        assert automatic.match is not None
        self.assertEqual(automatic.match.status, "matched")
        self.assertFalse(automatic.match.need_confirm)
        self.assertEqual((automatic.season, automatic.episode), (1, 3))
        self.assertEqual(
            automatic.match.metadata[
                "verified_automatic_identity_proof_accepted"
            ]["episode"],
            3,
        )
        self.assertEqual(manual.action, "skip")
        assert manual.match is not None
        self.assertTrue(manual.match.need_confirm)

    def test_automatic_final_position_refreshes_stale_tmdb_detail_once(self):
        match = MatchResult(
            tmdb_id="9001",
            external_id="9001",
            provider="tmdb",
            title="Example Show",
            year="2024",
            media_type="tv",
            confidence=1.0,
            threshold=0.9,
            status="matched",
            need_confirm=False,
        )
        scraper = self._proof_scraper(match)
        cast(Mock, scraper.get_detail).side_effect = [
            {
                "id": 9001,
                "genres": [],
                "origin_country": [],
                "seasons": [{"season_number": 1, "episode_count": 12}],
            },
            {
                "id": 9001,
                "genres": [],
                "origin_country": [],
                "seasons": [{"season_number": 1, "episode_count": 13}],
            },
        ]
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Example.Show.S01E13.1080p.mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertNotEqual(plan.action, "skip")
        self.assertEqual((plan.season, plan.episode), (1, 13))
        assert plan.match is not None
        self.assertTrue(plan.match.metadata["tmdb_detail_force_refreshed"])
        self.assertEqual(cast(Mock, scraper.get_detail).call_count, 2)
        self.assertEqual(
            cast(Mock, scraper.get_detail).call_args_list[-1].kwargs.get("force_refresh"), True
        )

    def test_verified_bare_episode_proof_uses_tmdb_validated_season_one(self):
        match = self._verified_episode_match()
        match.threshold = 0.6
        proof = match.metadata["verified_automatic_identity_proof"]
        proof["recognition_threshold"] = 0.6
        proof["source_position"] = {"season": None, "episode": 3}
        scraper = self._proof_scraper(match)
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Example Show - 03 [1080p].mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertNotEqual(plan.action, "skip")
        self.assertEqual((plan.season, plan.episode), (1, 3))
        assert plan.match is not None
        self.assertEqual(plan.match.status, "matched")
        self.assertFalse(plan.match.need_confirm)

    def test_verified_bare_absolute_episode_proof_uses_mapped_tmdb_position(self):
        match = self._verified_episode_match(target_episode=1073)
        proof = match.metadata["verified_automatic_identity_proof"]
        validation = {
            "required": True,
            "passed": True,
            "season": 2,
            "episode": 1073,
            "episode_count": 1100,
            "reason": "episode_verified",
        }
        mapping = {
            "source_season": None,
            "source_episode": 1173,
            "target_season": 2,
            "target_episode": 1073,
            "mode": "absolute",
            "reason": "absolute_episode_mapping",
            "confidence": 1.0,
            "range_start": None,
            "range_end": None,
            "changed": True,
            "label": "按绝对集数映射",
        }
        proof["source_position"] = {"season": None, "episode": 1173}
        proof["target_position"] = {"season": 2, "episode": 1073}
        proof["position_validation"] = validation
        proof["episode_mapping"] = mapping
        match.metadata["episode_mapping"] = mapping
        scraper = self._proof_scraper(match)
        scraper.get_detail = Mock(return_value={
            "id": 9001,
            "genres": [],
            "origin_country": [],
            "first_air_date": "2024-01-01",
            "seasons": [
                {"season_number": 1, "episode_count": 100},
                {"season_number": 2, "episode_count": 1100},
            ],
        })
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Example Show - 1173 [1080p].mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertNotEqual(plan.action, "skip")
        self.assertIsNone(match.metadata["episode_mapping"]["source_season"])
        self.assertEqual(match.metadata["episode_mapping"]["source_episode"], 1173)
        self.assertEqual((plan.season, plan.episode), (2, 1073))
        assert plan.match is not None
        self.assertEqual(plan.match.status, "matched")
        self.assertFalse(plan.match.need_confirm)

    @staticmethod
    def _merged_cour_episodes():
        episodes = []
        first_start = datetime(2026, 1, 11)
        second_start = datetime(2026, 7, 5)
        for number in range(1, 26):
            aired_on = (
                first_start + timedelta(days=7 * (number - 1))
                if number <= 12
                else second_start + timedelta(days=7 * (number - 13))
            )
            episodes.append({
                "episode_number": number,
                "air_date": aired_on.date().isoformat(),
            })
        return episodes

    def test_explicit_tmdb_marker_maps_publisher_second_cour_into_merged_season(self):
        client = SimpleNamespace(
            api_key="test-key",
            base_url="https://tmdb.test/3",
            config_error="",
            session=None,
        )
        scraper = TMDBScraper(client=cast(TMDBClient, client))
        scraper.get_detail = Mock(return_value={
            "id": 278043,
            "name": "正相反的你与我",
            "first_air_date": "2026-01-11",
            "genres": [{"id": 16, "name": "动画"}],
            "origin_country": ["JP"],
            "seasons": [{"season_number": 1, "episode_count": 25}],
        })
        scraper.get_tv_season_detail = Mock(return_value={
            "season_number": 1,
            "episodes": self._merged_cour_episodes(),
        })
        match = MatchResult(
            tmdb_id="278043",
            external_id="278043",
            provider="tmdb",
            title="正相反的你与我",
            year="2026",
            media_type="tv",
            confidence=1.0,
            threshold=0.9,
            status="matched",
            need_confirm=False,
        )
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f",
            "You.and.I.Are.Polar.Opposites.S02E06.tmdb278043.mkv",
            False, 100, "etag", "source",
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertEqual(plan.action, "move")
        self.assertEqual((plan.source_season, plan.source_episode), (2, 6))
        self.assertEqual((plan.season, plan.episode), (1, 18))
        self.assertIn("Season 1", plan.target_path)
        self.assertIn("S01E18", plan.new_name)
        assert plan.episode_mapping is not None
        self.assertEqual(
            plan.episode_mapping.reason,
            "publisher_cour_mapped_to_merged_tmdb_season",
        )
        scraper.get_tv_season_detail.assert_called_once_with("278043", 1)

    def test_explicit_tmdb_marker_does_not_map_merged_season_without_hiatus(self):
        client = SimpleNamespace(
            api_key="test-key",
            base_url="https://tmdb.test/3",
            config_error="",
            session=None,
        )
        scraper = TMDBScraper(client=cast(TMDBClient, client))
        scraper.get_detail = Mock(return_value={
            "id": 278043,
            "name": "正相反的你与我",
            "first_air_date": "2026-01-11",
            "genres": [{"id": 16, "name": "动画"}],
            "origin_country": ["JP"],
            "seasons": [{"season_number": 1, "episode_count": 25}],
        })
        scraper.get_tv_season_detail = Mock(return_value={
            "season_number": 1,
            "episodes": [
                {
                    "episode_number": number,
                    "air_date": (
                        datetime(2026, 1, 11) + timedelta(days=7 * (number - 1))
                    ).date().isoformat(),
                }
                for number in range(1, 26)
            ],
        })
        match = MatchResult(
            tmdb_id="278043", external_id="278043", provider="tmdb",
            title="正相反的你与我", year="2026", media_type="tv",
            confidence=1.0, threshold=0.9, status="matched", need_confirm=False,
        )
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Show.S02E06.tmdb278043.mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertEqual(plan.action, "skip")
        assert plan.match is not None
        self.assertTrue(plan.match.need_confirm)
        self.assertIn("季号", plan.note)

    def test_explicit_tmdb_marker_rejects_mismatched_internal_tmdb_id(self):
        client = SimpleNamespace(
            api_key="test-key",
            base_url="https://tmdb.test/3",
            config_error="",
            session=None,
        )
        scraper = TMDBScraper(client=cast(TMDBClient, client))
        scraper.get_detail = Mock(return_value={})
        scraper.get_tv_season_detail = Mock(return_value={})
        match = MatchResult(
            tmdb_id="999",
            external_id="278043",
            provider="tmdb",
            title="错误结果",
            year="2026",
            media_type="tv",
            confidence=1.0,
            threshold=0.9,
            status="matched",
            need_confirm=False,
        )
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Show.S02E06.tmdb278043.mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertEqual(plan.action, "skip")
        assert plan.match is not None
        self.assertTrue(plan.match.need_confirm)
        self.assertIn("999/278043", plan.note)
        scraper.get_detail.assert_not_called()
        scraper.get_tv_season_detail.assert_not_called()

    def test_merged_cour_mapping_requires_automatic_explicit_marker(self):
        detail = {
            "id": 278043,
            "name": "正相反的你与我",
            "first_air_date": "2026-01-11",
            "genres": [{"id": 16, "name": "动画"}],
            "origin_country": ["JP"],
            "seasons": [{"season_number": 1, "episode_count": 25}],
        }
        for filename, automatic in (
            ("You.and.I.Are.Polar.Opposites.S02E06.mkv", True),
            ("You.and.I.Are.Polar.Opposites.S02E06.tmdb278043.mkv", False),
        ):
            with self.subTest(filename=filename, automatic=automatic):
                client = SimpleNamespace(
                    api_key="test-key",
                    base_url="https://tmdb.test/3",
                    config_error="",
                    session=None,
                )
                scraper = TMDBScraper(client=cast(TMDBClient, client))
                scraper.get_detail = Mock(return_value=detail)
                scraper.get_tv_season_detail = Mock(return_value={
                    "season_number": 1,
                    "episodes": self._merged_cour_episodes(),
                })
                match = MatchResult(
                    tmdb_id="278043",
                    external_id="278043",
                    provider="tmdb",
                    title="正相反的你与我",
                    year="2026",
                    media_type="tv",
                    confidence=1.0,
                    threshold=0.9,
                    status="matched",
                    need_confirm=False,
                )
                organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
                file = GuangYaFile(
                    "f", filename, False, 100, "etag", "source"
                )

                plan = organizer._plan_one(
                    file, "", OrganizeRules(), match_override=match,
                    automatic=automatic,
                )

                self.assertEqual(plan.action, "skip")
                self.assertNotEqual(
                    getattr(plan.episode_mapping, "reason", ""),
                    "publisher_cour_mapped_to_merged_tmdb_season",
                )
                scraper.get_tv_season_detail.assert_not_called()

    def test_verified_episode_proof_fails_closed_when_final_position_differs(self):
        match = self._verified_episode_match(target_episode=4)
        scraper = self._proof_scraper(match)
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Example.Show.S01E03.1080p.mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertEqual(plan.action, "skip")
        self.assertIn("最终季集位置不一致", plan.note)
        assert plan.match is not None
        self.assertTrue(plan.match.need_confirm)

    def test_verified_episode_proof_is_not_directory_cacheable(self):
        match = self._verified_episode_match()

        assert (verified_automatic_identity_proof(match)) is not None
        self.assertFalse(Organizer._cacheable_directory_match(match))

    def test_verified_episode_proof_rejects_threshold_binding_mismatch(self):
        match = self._verified_episode_match()
        match.threshold = 0.6

        self.assertIsNone(verified_automatic_identity_proof(match))

    def test_verified_episode_proof_accepts_bound_loose_recognition_threshold(self):
        match = self._verified_episode_match()
        match.threshold = 0.6
        match.metadata["verified_automatic_identity_proof"][
            "recognition_threshold"
        ] = 0.6

        assert (verified_automatic_identity_proof(match)) is not None

    def test_verified_episode_proof_rejects_nonfinite_numeric_fields(self):
        for field, value in (
            ("confidence", float("nan")),
            ("candidate_gap", float("inf")),
            ("strong_title_score", float("-inf")),
        ):
            with self.subTest(field=field):
                match = self._verified_episode_match()
                proof = match.metadata["verified_automatic_identity_proof"]
                if field == "confidence":
                    match.confidence = value
                    proof["confidence"] = value
                else:
                    proof[field] = value
                self.assertIsNone(verified_automatic_identity_proof(match))

    def test_verified_episode_proof_fails_closed_when_detail_identity_missing_or_differs(self):
        for detail_id in (None, 9002):
            with self.subTest(detail_id=detail_id):
                match = self._verified_episode_match()
                scraper = self._proof_scraper(match)
                detail = dict(cast(Mock, scraper.get_detail).return_value)
                if detail_id is None:
                    detail.pop("id", None)
                else:
                    detail["id"] = detail_id
                cast(Mock, scraper.get_detail).return_value = detail
                organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
                file = GuangYaFile(
                    "f", "Example.Show.S01E03.1080p.mkv", False, 100, "etag", "source"
                )

                plan = organizer._plan_one(
                    file, "", OrganizeRules(), match_override=match, automatic=True
                )

                self.assertEqual(plan.action, "skip")
                assert plan.match is not None
                self.assertTrue(plan.match.need_confirm)
                self.assertIn("最终季集位置不一致", plan.note)

    def test_verified_episode_proof_fails_closed_when_match_ids_diverge(self):
        match = self._verified_episode_match()
        match.tmdb_id = "9002"
        scraper = self._proof_scraper(match)
        cast(Mock, scraper.get_detail).return_value["id"] = 9002
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Example.Show.S01E03.1080p.mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertEqual(plan.action, "skip")
        assert plan.match is not None
        self.assertTrue(plan.match.need_confirm)

    def test_verified_target_season_year_proof_rechecks_current_detail(self):
        match = self._verified_episode_match()
        proof = match.metadata["verified_automatic_identity_proof"]
        mapping = {
            "source_season": 1,
            "source_episode": 3,
            "target_season": 1,
            "target_episode": 3,
            "changed": False,
            "mode": "identity",
            "confidence": 1.0,
            "reason": "identity",
        }
        proof["episode_mapping"] = mapping
        proof["expected_year"] = "2025"
        proof["target_season_year_evidence"] = {
            "kind": "tmdb_tv_target_season_air_year",
            "tmdb_id": "9001",
            "media_type": "tv",
            "expected_year": "2025",
            "source_season": 1,
            "source_episode": 3,
            "target_season": 1,
            "target_episode": 3,
            "season_air_date": "2025-01-05",
            "position_validation": dict(proof["position_validation"]),
            "episode_mapping": dict(mapping),
        }
        scraper = self._proof_scraper(match)
        cast(Mock, scraper.get_detail).return_value["seasons"] = [{
            "season_number": 1,
            "episode_count": 12,
            "air_date": "2024-01-05",
        }]
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=scraper)
        file = GuangYaFile(
            "f", "Example.Show.2025.S01E03.1080p.mkv", False, 100, "etag", "source"
        )

        plan = organizer._plan_one(
            file, "", OrganizeRules(), match_override=match, automatic=True
        )

        self.assertEqual(plan.action, "skip")
        assert plan.match is not None
        self.assertTrue(plan.match.need_confirm)
        self.assertIn("最终季集位置不一致", plan.note)

    def test_unresolved_sequel_gate_only_uses_nearest_media_directory(self):
        scraper = Mock()
        scraper.supports_parent_path = True
        scraper.match.return_value = MatchResult(
            tmdb_id="200", title="Normal Show", year="2026", media_type="tv",
            confidence=1.0, status="matched", need_confirm=False,
        )
        scraper.parse_media = Mock(side_effect=lambda filename, parent_path="", match=None: release_parse_result(
            {"title": "Normal Show", "season": None, "episode": 1, "type": "tv"},
            filename=filename, parent_path=parent_path,
        ))
        scraper.get_detail.return_value = {
            "genres": [], "origin_country": [], "first_air_date": "2026-01-01",
            "seasons": [{"season_number": 1, "episode_count": 12}],
        }
        organizer = Organizer(client=Mock(), scraper=scraper)

        normal = organizer._plan_one(
            GuangYaFile("normal", "Normal Show - 01.mkv", False, 100, "e", "p"),
            "/downloads/Part 2/Normal Show", OrganizeRules(), automatic=True,
        )
        unresolved = organizer._plan_one(
            GuangYaFile(
                "unresolved", "Example Show Part 2 - 01.mkv", False, 100, "e", "p"
            ),
            "/downloads/Example Show Part 2", OrganizeRules(), automatic=True,
        )

        self.assertNotEqual(normal.action, "skip")
        self.assertEqual(normal.season, 1)
        self.assertEqual(unresolved.action, "skip")
        assert unresolved.match is not None
        self.assertTrue(unresolved.match.need_confirm)
        self.assertIn("无法安全确定 TMDB 季号", unresolved.note)

    def test_tmdb_circuit_stops_repeated_transport_failures(self):
        client = SimpleNamespace(
            api_key="key", base_url="https://tmdb.example", config_error="", session=None,
            search=Mock(side_effect=ProviderTimeout("timeout")),
        )
        scraper = TMDBScraper(client=cast(TMDBClient, client))

        for index in range(3):
            self.assertEqual(scraper.search(f"Title {index}", "2026", "movie"), [])
        self.assertEqual(scraper.search("Title 4", "2026", "movie"), [])

        self.assertEqual(client.search.call_count, 3)
        self.assertEqual(scraper._last_search_status, "request_error")
        self.assertGreaterEqual(scraper.performance_snapshot()["tmdb_circuit_rejections"], 1)

    def test_probe_failure_cache_and_budget_prevent_repeat_work(self):
        unique = uuid.uuid4().hex
        file = GuangYaFile(
            f"probe-failure-{unique}", "Example.mkv", False, 100,
            f"etag-{unique}", "source",
        )
        client = SimpleNamespace(get_download_url=Mock(return_value="https://example/video"))
        budget = ProbeBudget(1)
        with patch("app.modules.media_probe.subprocess.run", side_effect=subprocess.TimeoutExpired("ffprobe", 5)) as run:
            self.assertIsNone(probe_media_profile(file, client, enabled=True, timeout=5, budget=budget))
            self.assertIsNone(probe_media_profile(file, client, enabled=True, timeout=5, budget=budget))

        self.assertEqual(run.call_count, 1)
        self.assertEqual(client.get_download_url.call_count, 1)
        self.assertEqual(budget.attempted, 1)
        self.assertEqual(budget.failure_cache_hits, 1)

    def test_probe_uses_configured_executable_and_retries_transient_signed_url_once(self):
        file = GuangYaFile("retry-probe", "Retry.mkv", False, 100, "etag", "source")
        client = SimpleNamespace(get_download_url=Mock(side_effect=[
            "https://example/first?token=secret",
            "https://example/second?token=secret2",
        ]))
        payload = json.dumps({
            "streams": [
                {"codec_type": "video", "codec_name": "hevc", "width": 1920,
                 "height": 1080, "avg_frame_rate": "24/1", "color_transfer": "bt709"},
                {"codec_type": "audio", "codec_name": "aac", "channels": 2},
            ]
        })
        first = subprocess.CalledProcessError(
            1, ["ffprobe"], stderr="Server returned 403 Forbidden for https://example/first?token=secret"
        )
        success = subprocess.CompletedProcess(["ffprobe"], 0, stdout=payload, stderr="")
        budget = ProbeBudget(2)
        with patch.dict("os.environ", {"MEDIAFLUX_FFPROBE": "/opt/mediaflux/ffprobe"}), patch(
            "app.modules.media_probe.subprocess.run", side_effect=[first, success]
        ) as run, patch.object(media_probe_repo, "get_media_probe_cache", return_value=""), patch.object(
            media_probe_repo, "upsert_media_probe_cache"
        ):
            profile = probe_media_profile(file, client, enabled=True, timeout=5, budget=budget)

        assert (profile) is not None
        self.assertEqual(profile.render(), "1080p.SDR.H.265.24fps.AAC.2.0")
        self.assertEqual(client.get_download_url.call_count, 2)
        self.assertEqual(run.call_count, 2)
        # Windows 会把 POSIX 路径规范化为反斜杠，按路径语义比较。
        self.assertEqual(
            Path(run.call_args_list[0].args[0][0]),
            Path("/opt/mediaflux/ffprobe"),
        )
        self.assertEqual(budget.attempted, 2)

    def test_probe_does_not_retry_non_transient_ffprobe_failure(self):
        file = GuangYaFile("bad-codec-probe", "Broken.mkv", False, 100, "etag", "source")
        client = SimpleNamespace(get_download_url=Mock(return_value="https://example/video?token=secret"))
        failure = subprocess.CalledProcessError(
            1, ["ffprobe"], stderr="Invalid data found when processing input"
        )
        with patch("app.modules.media_probe.subprocess.run", side_effect=failure) as run, patch.object(
            media_probe_repo, "get_media_probe_cache", return_value=""
        ), patch.object(media_probe_repo, "upsert_media_probe_cache"):
            self.assertIsNone(probe_media_profile(file, client, enabled=True))

        self.assertEqual(run.call_count, 1)
        self.assertEqual(client.get_download_url.call_count, 1)

    def _completed_staging_fixture(self):
        root = "cleanup-stage-" + uuid.uuid4().hex
        info = SimpleNamespace(file_id=root, name="MF-7", parent_id="parent", is_dir=True,
                               etag="dir-etag", updated_at=123)
        client = SimpleNamespace(
            list_dir=Mock(side_effect=lambda id_: [info] if id_ == "parent" else []),
            file_info=Mock(return_value=info), supports_guarded_empty_directory_delete=True,
            delete_empty_directory=Mock(return_value=True),
        )
        request_id, _ = download_requests_repo.create_download_request(root, "magnet")
        download_requests_repo.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed",
            gy_isolated=1, gy_target_dir=root, gy_staging_parent_dir="parent", gy_staging_name="MF-7",
            gy_staging_cleanup_status="retained", organize_status="completed", organize_started=1,
        )
        return SimpleNamespace(client=client), request_id, root, info

    def test_completed_isolated_staging_is_deleted_only_after_empty_recheck(self):
        organizer, request_id, root, _info = self._completed_staging_fixture()
        report = OrganizeTaskManager._cleanup_download_staging(
            cast(GuangYaClient, organizer.client), [request_id], [{"id": root, "name": "MF-7"}],
            rules=OrganizeRules(clean_empty=True),
        )
        self.assertEqual(report["cleaned"], 1)
        organizer.client.delete_empty_directory.assert_called_once_with(
            root, expected_etag="dir-etag", expected_updated_at=123,
        )
        get_download_request_result_2 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_2 is not None
        self.assertEqual(get_download_request_result_2["gy_staging_cleanup_status"], "completed")

    def test_completed_isolated_staging_is_retained_without_atomic_delete_capability(self):
        organizer, request_id, root, _info = self._completed_staging_fixture()
        organizer.client.supports_guarded_empty_directory_delete = False
        report = OrganizeTaskManager._cleanup_download_staging(
            cast(GuangYaClient, organizer.client), [request_id], [{"id": root, "name": "MF-7"}],
            rules=OrganizeRules(clean_empty=True),
        )
        self.assertEqual(report["unsupported"], 1)
        organizer.client.delete_empty_directory.assert_not_called()
        get_download_request_result_3 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_3 is not None
        self.assertEqual(get_download_request_result_3["gy_staging_cleanup_status"], "retained")

    def test_completed_isolated_staging_cleanup_failure_is_persisted(self):
        organizer, request_id, root, _info = self._completed_staging_fixture()
        organizer.client.delete_empty_directory.side_effect = RuntimeError("version changed")
        report = OrganizeTaskManager._cleanup_download_staging(
            cast(GuangYaClient, organizer.client), [request_id], [{"id": root, "name": "MF-7"}],
            rules=OrganizeRules(clean_empty=True),
        )
        self.assertEqual(report["delete_failures"], 1)
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row["gy_staging_cleanup_status"], "failed")
        self.assertIn("结果未确认", row["gy_staging_cleanup_error"])

    def test_completed_isolated_staging_is_retained_on_identity_mismatch(self):
        organizer, request_id, root, info = self._completed_staging_fixture()
        info.name = "other"
        report = OrganizeTaskManager._cleanup_download_staging(
            cast(GuangYaClient, organizer.client), [request_id], [{"id": root, "name": "MF-7"}],
            rules=OrganizeRules(clean_empty=True),
        )
        self.assertGreater(report["unavailable"], 0)
        organizer.client.delete_empty_directory.assert_not_called()
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row["gy_staging_cleanup_status"], "retained")
        self.assertIn("身份", row["gy_staging_cleanup_error"])

    def test_download_task_propagates_automatic_mode_to_organizer(self):
        organizer = Mock()
        organizer.organize.return_value = ([], {
            "total": 1, "moved": 0, "failed": 0, "scan_errors": [],
            "replacement_cleanup_failed": 0, "strm_changes": [],
        })
        manager = OrganizeTaskManager()
        with patch("app.modules.organize_tasks.Organizer", return_value=organizer), patch(
            "app.modules.organize_tasks.threading.Thread", _ImmediateThread
        ):
            result = manager.start(
                [{"id": "source", "name": "来源"}],
                OrganizeRules(target_dir_id="archive"),
                trigger_type="download",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(manager.task_status()["status"], "completed")
        self.assertTrue(organizer.organize.call_args.kwargs["automatic"])

    def test_telegram_task_propagates_automatic_mode_to_organizer(self):
        organizer = Mock()
        organizer.organize.return_value = ([], {
            "total": 1, "moved": 0, "failed": 0, "scan_errors": [],
            "replacement_cleanup_failed": 0, "strm_changes": [],
        })
        manager = OrganizeTaskManager()
        with patch("app.modules.organize_tasks.Organizer", return_value=organizer), patch(
            "app.modules.organize_tasks.threading.Thread", _ImmediateThread
        ):
            result = manager.start(
                [{"id": "source", "name": "来源"}],
                OrganizeRules(target_dir_id="archive"),
                trigger_type="telegram",
            )

        self.assertTrue(result["ok"])
        self.assertEqual(manager.task_status()["status"], "completed")
        self.assertTrue(organizer.organize.call_args.kwargs["automatic"])

    def test_stopped_organize_remains_in_history_without_requesting_redownload(self):
        request_id, _created = download_requests_repo.create_download_request(
            "stopped-organize", "magnet", title="Stopped", initial_targets="guangya",
            source_value="magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
        )
        download_requests_repo.update_download_request(
            request_id, status="completed", gy_status="completed",
            organize_started=1, organize_status="running",
        )
        manager = OrganizeTaskManager()
        manager._lock.acquire()
        run_id = db.add_task_run("guangya_organize", "download", result=json.dumps({"task_id": "stop-task"}))
        download_requests_repo.update_download_request(request_id, organize_task_id="stop-task", organize_run_id=run_id, strm_status="pending")
        manager._task = {"id": "stop-task", "run_id": run_id, "status": "running", "stats": {}}
        organizer = Mock()
        organizer._validate_target_outside_source = Mock()

        def stop_during_organize(*_args, **_kwargs):
            manager._cancel_event.set()
            return [], {
                "total": 1, "moved": 0, "failed": 0, "scan_errors": [],
                "replacement_cleanup_failed": 0, "empty_dir_cleanup_failed": 0,
                "source_dir_cleanup_failed": 0, "audit_failures": 0,
                "strm_changes": [],
            }

        organizer.organize.side_effect = stop_during_organize
        with patch("app.modules.organize_tasks.Organizer", return_value=organizer) as organizer_cls, patch.object(
            manager, "_wake_download_tracker"
        ):
            organizer_cls.trigger_post_actions = Mock()
            organizer_cls.notify_task_results = Mock()
            manager._run(
                "stop-task", run_id, [{"id": "source", "name": "来源"}],
                OrganizeRules(target_dir_id="archive"),
                download_request_ids=[request_id], trigger_type="download",
            )

        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row["organize_status"], "stopped")
        self.assertEqual(row["organize_started"], -1)
        self.assertEqual(row["strm_status"], "skipped")
        self.assertIn("勿直接重复执行", row["organize_error"])
        attention_ids = {
            int(item["id"]) for item in download_requests_repo.list_download_requests_requiring_attention()
        }
        self.assertNotIn(request_id, attention_ids)
        history = download_requests_repo.list_download_request_summaries(scope="recent")
        summary = next(item for item in history["items"] if item["request_number"] == request_id)
        self.assertTrue(any(item["key"] == "organize" for item in summary["postprocess_issues"]))
        self.assertIn("勿直接重复执行", summary["error"])

    def test_conflict_preview_uses_initialized_shared_listing_cache(self):
        organizer = Organizer(client=Mock(), scraper=Mock())
        plan = OrganizePlan(
            file_id="f", original_name="Movie.mkv", original_path="Movie.mkv",
            match=MatchResult(tmdb_id="1", media_type="movie"),
            target_path="电影/Movie (2026) {tmdb-1}", new_name="Movie.2026.mkv",
        )
        with patch.object(organizer, "_apply_identity_guards"), patch.object(
            organizer, "_find_existing_dir_chain", return_value=None
        ) as find:
            organizer._preview_conflicts([plan], OrganizeRules(target_dir_id="archive"))

        self.assertEqual(plan.action, "move")
        self.assertEqual(plan.conflict_decision, "new")
        assert isinstance(find.call_args.args[2], dict)

    def test_credits_detail_failures_share_circuit_and_success_resets_it(self):
        client = SimpleNamespace(
            api_key="key", base_url="https://tmdb.example", config_error="", session=None,
            get=Mock(side_effect=[
                ProviderTimeout("one"), ProviderTimeout("two"), ProviderTimeout("three"),
                {"id": 5, "credits": {}}, ProviderTimeout("after-recovery"),
                {"id": 7, "credits": {}},
            ]),
        )
        scraper = TMDBScraper(client=cast(TMDBClient, client))
        for tmdb_id in ("1", "2", "3"):
            self.assertEqual(scraper.get_detail_with_credits(tmdb_id, "movie"), {})
        self.assertEqual(scraper.get_detail_with_credits("4", "movie"), {})
        self.assertEqual(client.get.call_count, 3)

        with scraper._tmdb_state_lock:
            scraper._tmdb_circuit_open_until = 0.0
        self.assertEqual(scraper.get_detail_with_credits("5", "movie")["id"], 5)
        self.assertEqual(scraper.get_detail_with_credits("6", "movie"), {})
        self.assertEqual(scraper.get_detail_with_credits("7", "movie")["id"], 7)
        self.assertEqual(client.get.call_count, 6)

    def test_probe_download_url_failure_is_negative_cached(self):
        file = GuangYaFile("url-f", "Broken.mkv", False, 100, "etag", "source")
        client = SimpleNamespace(get_download_url=Mock(side_effect=RuntimeError("offline")))

        self.assertIsNone(probe_media_profile(file, client, enabled=True))
        self.assertIsNone(probe_media_profile(file, client, enabled=True))

        self.assertEqual(client.get_download_url.call_count, 1)

    def test_ai_different_inputs_do_not_share_global_network_lock(self):
        scraper = TMDBScraper(client=cast(TMDBClient, SimpleNamespace(
            api_key="key", base_url="https://tmdb.example", session=None,
        )))
        client_key = ("https://ai.example/v1/chat/completions", "model", "", 5, "")
        first_started = threading.Event()
        second_started = threading.Event()
        release = threading.Event()

        def recognize(value):
            if value.normalized_title == "first":
                first_started.set()
            else:
                second_started.set()
            release.wait(timeout=2)
            return AIRecognitionResult(
                value.normalized_title, "", 2026, "movie", None, None, (), 0.9
            )

        def client_factory(**_kwargs):
            return SimpleNamespace(recognize=recognize)

        results = []
        with patch("app.modules.scraper.AIRecognitionClient", side_effect=client_factory):
            threads = [
                threading.Thread(target=lambda name=name: results.append(
                    scraper._recognize_with_ai_cache(
                        AIRecognitionInput(normalized_title=name),
                        client_key=client_key, cache_key=name,
                    )
                ))
                for name in ("first", "second")
            ]
            threads[0].start()
            self.assertTrue(first_started.wait(timeout=1))
            threads[1].start()
            self.assertTrue(second_started.wait(timeout=1))
            release.set()
            for thread in threads:
                thread.join(timeout=2)

        self.assertEqual({item.title for item in results}, {"first", "second"})

    def test_queue_position_keeps_user_selected_items_after_candidate_ttl(self):
        expired_at = (datetime.now() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")
        valid_at = (datetime.now() + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        old_id = organize_confirmations_repo.create_organize_confirmation(
            token="old", fingerprint="old", chat_id="1", source_name="source",
            directory_path="old", payload={}, expires_at=expired_at,
        )
        new_id = organize_confirmations_repo.create_organize_confirmation(
            token="new", fingerprint="new", chat_id="1", source_name="source",
            directory_path="new", payload={}, expires_at=valid_at,
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET status='queued',queued_at=? WHERE id IN (?,?)",
                (db.now(), old_id, new_id),
            )

        self.assertEqual(organize_confirmations_repo.get_organize_confirmation_queue_position(new_id), 1)
        get_organize_confirmation_result = organize_confirmations_repo.get_organize_confirmation("old")
        assert get_organize_confirmation_result is not None
        self.assertEqual(get_organize_confirmation_result["status"], "queued")


if __name__ == "__main__":
    unittest.main()
