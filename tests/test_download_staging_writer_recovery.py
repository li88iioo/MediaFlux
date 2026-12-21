"""光鸭下载 Writer、确认重扫和收尾回执的 SQLite 行为回归。"""

import json
from contextlib import ExitStack
from dataclasses import replace
from threading import Event, current_thread
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

import pytest

from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.modules import download_dispatcher as dispatcher
from app.modules import download_staging_reconcile as staging_worker
from app.modules import download_tracker as tracker_module
from app.modules import organize as organize_module
from app.modules import organize_confirmations as confirmations
from app.modules import telegram_notification_center as center
from app.modules.download_staging_snapshot import read_staging_snapshot
from app.modules.download_tracker import DownloadTracker
from app.modules.organize import OrganizeRules
from app.modules.organize_tasks import OrganizeTaskManager
from app.modules.process_lock import CrossProcessLock
from app.modules.scraper import MatchResult, TMDBScraper
from app.notifier import NotificationEvent, TelegramSendResult
from app.repositories.activity import timeline_snapshot
from app.repositories import download_requests as downloads
from app.repositories import organize_confirmations as claims
from app.repositories.download_staging import staging_confirmation_summary
from tests.support import isolated_test_database
from tests.test_download_staging_cleanup_lifecycle import _CloudTree
from tests.test_organize_confirmation_ownership import _offline_drive, _tmdb_detail


@pytest.mark.parametrize(("change", "expected_count"), [
    ("unchanged", 2), ("notification", 2), ("remove", 2), ("replace", 2), ("reparent", 2),
    ("relocated_after_qb_retry", 2),
    ("during_planning", 2), ("late_group", 0), ("late_group", 2), ("completion_read_error", 2),
    ("late_version", 3), ("later_scan_failure", 3),
    ("parallel_late_version", 3), ("parallel_scan_failure", 3),
    ("late_reparent", 3), ("late_group_reparent", 3), ("late_pending_reparent", 3),
])
def test_auto_writer_rechecks_settled_members_before_write_and_completion(tmp_path, change, expected_count):
    with isolated_test_database(), ExitStack() as stack:
        cloud = _offline_drive(tmp_path)
        relocated = change == "relocated_after_qb_retry"
        cloud.add_directory("inbox", parent_id="0")
        cloud.add_directory("stage", parent_id="inbox", name="MF-release")
        interrupted = change in {
            "late_version", "later_scan_failure", "parallel_late_version", "parallel_scan_failure",
            "late_reparent", "late_group_reparent", "late_pending_reparent",
        }
        parallel = change.startswith("parallel_")
        for i in range(1, 4 if interrupted else 3):
            file_id = f"v{i}"
            parent = "stage"
            if change == "late_group" or interrupted:
                parent = f"group-{i}"
                cloud.add_directory(parent, parent_id="stage")
            cloud.add_file(file_id, f"Fictional.Series.S01E{i:02}.mkv", parent_id=parent)
            cloud.files[file_id]["size"] = 800_000_000
        if change == "unchanged":
            cloud.add_file("readme", "readme.txt", parent_id="stage")
        item = dispatcher.DownloadInput("magnet", "Fixture", f"magnet:?xt=urn:btih:{'a' * 40}")
        request_id = int(dispatcher.create_request(item, "", "", origin="web")["id"])
        tracker = tracker_module.DownloadTracker()
        observed_count, digest, _ = read_staging_snapshot(cast(GuangYaClient, cloud), "stage")
        downloads.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed",
            organize_status="settling", gy_target_dir="stage", gy_isolated=1,
            gy_staging_parent_dir="inbox", gy_staging_name="MF-release",
            gy_staging_cleanup_status="pending", gy_settle_stable_count=1,
            gy_settle_snapshot=digest, gy_expected_file_count=expected_count,
        )
        if relocated:
            downloads.update_download_request(
                request_id, targets="both", status="manual_review", qb_status="manual_review",
                organize_status="requires_manual",
                organize_started=1, gy_staging_cleanup_status="retained",
            )
            with (
                patch.object(dispatcher, "_submit_qb", return_value={"ok": True, "task_id": "a" * 40}) as qb,
                patch.object(dispatcher, "_submit_guangya") as gy,
            ):
                retry = dispatcher.resubmit_download_request(request_id, "qb", qb_runtime_config={"url": "http://qb.invalid"})
                assert retry["ok"] and retry["created"]
                qb.assert_called_once()
                gy.assert_not_called()
            original = downloads.get_download_request(request_id)
            assert original is not None
            assert (original["status"], original["qb_status"], original["gy_status"]) == (
                "resubmitted", "resubmitted", "completed",
            )
            db.init_db()
            cloud.directory_parents["stage"] = "source"
            stats = {"protected_staging_dirs": [{"source_dir_id": "source", "file_id": "stage",
                                                "path": "source/MF-release", "reason": "受保护"}]}
            assert tracker_module.resume_relocated_staging(
                cloud, stats, source_ids={"source"}, nsfw_source_ids=set(),
            ) == [request_id]
        manager = OrganizeTaskManager()
        rules = OrganizeRules(target_dir_id="archive", clean_empty=False, link_strm=interrupted,
                              notify_enabled=False, small_file_mb=0)

        def config_value(key, default=""):
            return "archive" if key == "GY_ORGANIZE_TARGET_DIR" else default

        stack.enter_context(patch.object(tracker_module, "GuangYaClient", return_value=cloud))
        stack.enter_context(patch.object(organize_module, "GuangYaClient", return_value=cloud))
        stack.enter_context(patch.object(tracker_module, "get_organize_manager", return_value=manager))
        stack.enter_context(patch.object(tracker_module, "get", side_effect=config_value))
        stack.enter_context(patch.object(OrganizeRules, "from_config", return_value=rules))
        stack.enter_context(patch.object(OrganizeRules, "for_source", return_value=rules))
        stack.enter_context(patch.object(TMDBScraper, "get_detail", _tmdb_detail))
        stack.enter_context(patch.object(TMDBScraper, "get_detail_with_credits", _tmdb_detail))
        matched = MatchResult(
            tmdb_id="11", title="Fictional Series", year="2001", media_type="tv",
            confidence=1.0, locked=True, provider="tmdb", external_id="11",
        )

        def match(filename, *_args, **_kwargs):
            if change == "late_pending_reparent" and "S01E02" in filename:
                return replace(matched, locked=False, need_confirm=True, confidence=0.6,
                               status="low_confidence", error="需核对匹配")
            return replace(matched)

        stack.enter_context(patch.object(TMDBScraper, "match", side_effect=match))

        def request():
            row = downloads.get_download_request(request_id)
            assert row is not None
            return row

        def replace_first_episode():
            cloud.files.pop("v1")
            cloud.add_file("replacement", "Fictional.Series.S01E03.mkv", parent_id="stage")
            cloud.files["replacement"]["size"] = 800_000_000

        original = tracker._staging_ready_for_organize
        execute = organize_module.Organizer._run_execution_stage
        read_request = downloads.get_download_request

        def advance_notification_after_read(request_id):
            row = read_request(request_id)
            if row is not None and row["organize_status"] == "starting":
                downloads.update_download_request(request_id, notification_attempts=row["notification_attempts"] + 1)
            return row

        def settle_then_change(row):
            ready = original(row)
            assert ready and request()["gy_settle_observed_file_count"] == observed_count
            if change in {"remove", "replace"}:
                replace_first_episode()
                if change == "remove":
                    cloud.files.pop("v2")
            elif change == "reparent":
                cloud.directory_parents["stage"] = "0"
            return ready

        def change_after_planning(organizer, *args, **kwargs):
            replace_first_episode()
            return execute(organizer, *args, **kwargs)

        def after_group_execution(organizer, *args, **kwargs):
            execute(organizer, *args, **kwargs)
            if "v3" not in cloud.files:
                assert archived() == ["v1"]
                cloud.add_directory("group-3", parent_id="stage")
                cloud.add_file("v3", "Fictional.Series.S01E03.mkv", parent_id="group-3")
                cloud.files["v3"]["size"] = 800_000_000

        first_written = Event()

        def interrupt_after_first_group(organizer, *args, **kwargs):
            execute(organizer, *args, **kwargs)
            if archived() == ["v1"]:
                if change.endswith("late_version"):
                    cloud.files["v2"]["size"] += 1
                elif change.endswith("reparent"):
                    directory = "stage" if change == "late_reparent" else "group-2"
                    cloud.directory_parents[directory] = "0"
                first_written.set()

        def archived():
            with db.get_conn() as conn:
                return [row["file_id"] for row in conn.execute(
                    "SELECT file_id FROM organize_log WHERE source='guangya' AND status='success' ORDER BY id",
                )]

        def tick(expected_requests=1):
            assert tracker.run_once() == expected_requests
            worker = manager._worker
            if worker:
                worker.join(8)
                assert not worker.is_alive()

        def verify_snapshot(client, root_id):
            if change == "completion_read_error" and archived() == ["v1", "v2"]:
                raise OSError("fixture: final snapshot unavailable")
            return read_staging_snapshot(client, root_id)

        if change not in {"late_group", "completion_read_error"} and not interrupted and not relocated:
            stack.enter_context(patch.object(tracker, "_staging_ready_for_organize", side_effect=settle_then_change))
        stack.enter_context(patch.object(tracker, "_notify_completion"))
        snapshot = stack.enter_context(patch("app.modules.organize_tasks.read_staging_snapshot", side_effect=verify_snapshot))
        if change == "during_planning":
            stack.enter_context(patch.object(organize_module.Organizer, "_run_execution_stage", change_after_planning))
        elif change == "late_group":
            stack.enter_context(patch.object(organize_module.Organizer, "_run_execution_stage", after_group_execution))
        elif interrupted:
            list_dir = cloud.list_dir

            def list_with_failure(directory_id):
                if directory_id == "group-2":
                    if parallel and current_thread().name.startswith("organize-plan"):
                        assert first_written.wait(5)
                    if change.endswith("scan_failure") and first_written.is_set():
                        raise OSError("fixture: next group cannot be read")
                return list_dir(directory_id)

            stack.enter_context(patch("app.modules.organize_tasks.resolve_organize_workers", return_value=2 if parallel else 1))
            stack.enter_context(patch.object(cloud, "list_dir", side_effect=list_with_failure))
            stack.enter_context(patch.object(organize_module.Organizer, "_run_execution_stage", interrupt_after_first_group))
            original_get = organize_module.get
            strm_config = {"GY_STRM_BASE_URL": "http://127.0.0.1", "STRM_ROOT": str(tmp_path / "strm")}
            stack.enter_context(patch.object(organize_module, "get", side_effect=lambda key, default="": (
                strm_config[key] if key in strm_config else original_get(key, default)
            )))
        strm_scheduler = Mock()
        strm_scheduler.trigger.return_value = {"ok": True, "queued": True}
        stack.enter_context(patch("app.modules.scheduler.get_scheduler", return_value=strm_scheduler))
        if change == "notification":
            stack.enter_context(patch.object(downloads, "get_download_request", side_effect=advance_notification_after_read))
        if relocated:
            stack.enter_context(patch.object(tracker, "_qb_tasks", return_value=(False, [])))
            tick(2)
            assert request()["gy_settle_stable_count"] == 1
            assert archived() == []
            downloads.update_download_request(request_id, organize_next_retry_at=None)
            tick(2)
        else:
            tick()

        actual = request()
        if change in {"unchanged", "notification", "relocated_after_qb_retry"}:
            assert snapshot.call_count == 2
            moved = [item[1] for item in cloud.write_calls if item[0] == "move"]
            assert sorted(moved) == ["v1", "v2"]
            assert actual["organize_status"] == "completed"
            if change == "notification":
                assert actual["notification_attempts"] == 1
            if relocated:
                assert actual["status"] == actual["qb_status"] == "resubmitted"
                assert tracker.run_once() == 1  # 只有独立重试的 qB 请求还在轮询。
                evidence = timeline_snapshot("download", request_id)["data"]["organize_evidence"]
                assert evidence["status"] == "recorded" and not evidence["historical"]
                assert {file["file_id"] for file in evidence["files"]} == {"v1", "v2"}
                assert sorted(item[1] for item in cloud.write_calls if item[0] == "move") == ["v1", "v2"]
        elif interrupted:
            assert archived() == ["v1"]
            assert [item[1] for item in cloud.write_calls if item[0] == "move"] == ["v1"]
            assert (actual["organize_status"], actual["organize_started"]) == ("partial", -1)
            run = db.get_task_run(actual["organize_run_id"])
            assert run is not None and run["status"] == "partial"
            result = json.loads(run["result"])
            assert result["counters"]["moved"] == 1
            source = result["sources"][0]
            assert source["status"] == "partial"
            assert [group["status"] for group in source["stats"]["source_groups"]] == [
                "completed", "failed", "stopped",
            ]
            assert result["scan_complete"] is False
            assert not result["confirmation_groups"] and not result["confirmations"]
            assert result["counters"]["need_confirm"] == 0
            with db.get_conn() as conn:
                assert not conn.execute("SELECT token FROM organize_confirmations").fetchall()
            strm_scheduler.trigger.assert_called_once()
            handoff = strm_scheduler.trigger.call_args.kwargs
            assert not handoff["force_full"] and handoff["download_request_ids"] == [request_id]
            assert [item["file_id"] for item in handoff["organize_changes"]] == ["v1"]
        elif change in {"late_group", "completion_read_error"}:
            assert archived() == ["v1", "v2"]
            first_run = db.get_task_run(actual["organize_run_id"])
            assert first_run is not None and first_run["status"] == "partial"
            assert json.loads(first_run["result"])["counters"]["moved"] == 2
            if change == "completion_read_error":
                assert (actual["organize_status"], actual["organize_started"]) == ("partial", -1)
                assert "核实" in actual["organize_error"]
                return
            assert (actual["organize_status"], actual["organize_started"]) == ("settling", 0)
            assert not actual["gy_settle_snapshot"] and actual["gy_expected_file_count"] == 0
            assert actual["gy_settle_stable_count"] == 0 and not actual["organize_finished_at"]
            assert cloud.files["v3"]["parent_id"] == "group-3"
            tick()
            assert request()["gy_settle_stable_count"] == 1
            assert archived() == ["v1", "v2"]
            downloads.update_download_request(request_id, organize_next_retry_at=None)
            tick()
            assert [item[1] for item in cloud.write_calls if item[0] == "move"] == ["v1", "v2", "v3"]
            assert archived() == ["v1", "v2", "v3"]
            assert request()["organize_status"] == "completed"
        else:
            assert cloud.write_calls == []
            assert (actual["organize_status"], actual["organize_started"]) == ("settling", 0)
            assert not actual["gy_settle_snapshot"] and actual["gy_settle_stable_count"] == 0
            assert actual["organize_next_retry_at"]
            with db.get_conn() as conn:
                assert not conn.execute("SELECT token FROM organize_confirmations").fetchall()
                run = conn.execute("SELECT status,finished_at FROM task_runs WHERE id=?",
                                   (actual["organize_run_id"],)).fetchone()
            assert run["status"] == "skipped" and run["finished_at"]


@pytest.mark.parametrize("replacement", ["identical", "full", "partial", "split"])
def test_only_covered_superseded_members_stop_blocking_download_cleanup(replacement):
    with isolated_test_database() as path:
        request_id, _ = downloads.create_download_request("isolated-rescan", "magnet")
        downloads.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed",
            gy_isolated=1, gy_target_dir="stage", gy_staging_parent_dir="source",
            gy_staging_name="MF-case", gy_staging_cleanup_status="retained",
            gy_staging_cleanup_error="有待人工确认的媒体",
            organize_started=1, organize_status="requires_manual",
        )
        rules = OrganizeRules(target_dir_id="target", clean_empty=True, link_strm=False)
        cloud = _CloudTree()  # original staging root is empty after the successful archive

        def create(candidate, member_ids):
            group = {
                "identity": "Fictional Series", "source_dir_id": "stage",
                "source_parent_id": "stage", "directory": "/source/MF-case",
                "files": [{"file_id": member, "name": f"{member}.mkv",
                           "parent_id": "stage", "size": 41, "season": 1, "episode": index}
                          for index, member in enumerate(member_ids, 1)],
                "candidates": [{"provider": "tmdb", "tmdb_id": candidate,
                                "title": "Fictional Series", "year": "2021", "media_type": "tv"}],
                "download_request_ids": [request_id],
            }
            return confirmations.create_confirmation_actions(
                group, rules, chat_id="100", notification_suppressed=True,
            )[0].callback_data.split(":")[1]

        member_ids = ["first", "second"]
        with patch.object(confirmations.feature_gate, "recognition_review_enabled", return_value=False):
            old = create("11", member_ids)
            selected = member_ids if replacement in {"identical", "full"} else ["first"]
            new = create("11" if replacement == "identical" else "22", selected)
        expired = claims.get_organize_confirmation(old)
        assert expired is not None and expired["status"] == "expired"
        assert json.loads(expired["result_json"])["resolution"] == "superseded"

        def finish(token, count):
            confirmations.start_confirmation(token, 0, chat_id="100", dispatch=False)
            assert claims.claim_queued_organize_confirmation(token) is not None
            claims.complete_organize_confirmation_with_delivery(
                token, result_json=json.dumps({"moved": count, "total": count}),
                event_json="", chat_id="100", message_id=None, enqueue_delivery=False,
            )

        finish(new, len(selected))
        if replacement == "split":
            with patch.object(confirmations.feature_gate, "recognition_review_enabled", return_value=False):
                new = create("33", ["second"])
            finish(new, 1)
        db.init_db()
        tally = staging_confirmation_summary("stage")
        lock = CrossProcessLock("guangya-organize", directory=path.parent)
        assert lock.acquire(blocking=False)
        try:
            with patch("app.modules.organize_tasks.config.get", side_effect=lambda _key, default="": default):
                staging_worker.reconcile_with_client(cloud, rules=rules, writer_lock=lock, confirmation_token=new)
        finally:
            lock.release()
        with db.get_conn() as conn:
            job = conn.execute(
                "SELECT q.status FROM download_staging_reconcile q "
                "JOIN organize_confirmations c ON c.id=q.confirmation_id WHERE q.request_id=? AND c.token=?",
                (request_id, new),
            ).fetchone()
        row = downloads.get_download_request(request_id)
        assert row is not None and job is not None
        if replacement == "partial":
            assert tally == {"total": 2, "completed": 1, "pending": 0, "failed": 1}
            assert (job["status"], row["organize_status"], row["gy_staging_cleanup_status"]) == (
                "blocked", "requires_manual", "retained",
            )
            assert cloud.deleted == []
        else:
            completed = 2 if replacement == "split" else 1
            assert tally == {"total": completed, "completed": completed, "pending": 0, "failed": 0}
            assert (job["status"], row["organize_status"], row["gy_staging_cleanup_status"]) == (
                "completed", "completed", "completed",
            )
            assert cloud.deleted == ["stage"]


@pytest.mark.parametrize("change", ["new_writer", "late_busy", "notification", "source_move", "source_rename", "target_recycle"])
def test_download_only_writer_respects_current_owner_and_permanent_roots(change):
    with isolated_test_database():
        request_id, _ = downloads.create_download_request("staging-handoff", "magnet", title="Release")
        stage = GuangYaFile("stage", "MF-stage", True, parent_id="inbox", etag="v1")
        video = GuangYaFile("video", "Episode.mkv", False, size=41, parent_id="stage")
        objects = {stage.file_id: stage, video.file_id: video}
        if change == "source_rename":
            objects["extra"] = replace(video, file_id="extra", name="Episode2.mkv")
        config = {}
        previous = {}

        def move(ids, parent):
            objects[ids[0]] = replace(video, parent_id=parent)
            if change == "target_recycle":
                config["GY_ORGANIZE_TARGET_DIR"] = "stage"

        cloud = SimpleNamespace(
            logged_in=True, file_info=objects.get, close=lambda: None,
            list_dir=lambda parent: [item for item in objects.values() if item.parent_id == parent],
            move=Mock(side_effect=move), rename=Mock(), delete_empty_directory=Mock(return_value=True),
            supports_guarded_empty_directory_delete=True,
        )
        _, digest, _ = read_staging_snapshot(cast(GuangYaClient, cloud), "stage")
        downloads.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed",
            organize_status="queued", gy_isolated=1, gy_target_dir="stage", gy_staging_parent_dir="inbox",
            gy_staging_name=stage.name, gy_staging_cleanup_status="pending", gy_settle_stable_count=2,
            gy_settle_snapshot=digest,
        )

        def request():
            row = downloads.get_download_request(request_id)
            assert row is not None
            return dict(row)

        def run_writer(_name, _reference, callback, **_):
            if change in {"new_writer", "late_busy"}:
                downloads.update_download_request(request_id, organize_started=1, organize_status="running",
                                                  organize_task_id="takeover", organize_next_retry_at=None)
                previous.update(request())
                if change == "late_busy":
                    return {"ok": False, "error": "网盘整理任务正在运行"}
            elif change.startswith("source_"):
                config["GY_ORGANIZE_SOURCE_DIRS"] = '[{"id":"stage","name":"Permanent"}]'
            elif change == "notification":
                downloads.update_download_request(request_id, notification_delivery_status="sent")
            return callback()

        with (
            patch.object(tracker_module, "get_organize_manager", return_value=SimpleNamespace(start_operation=run_writer)),
            patch.object(tracker_module, "GuangYaClient", return_value=cloud),
            patch.object(tracker_module, "get", side_effect=config.get),
            patch("app.config.get", side_effect=config.get),
        ):
            DownloadTracker()._start_organize(request())
        if previous:
            assert request() == previous
        elif change == "notification":
            assert request()["gy_staging_cleanup_status"] == "completed"
            assert request()["notification_delivery_status"] == "pending"  # 原消息等待更新收尾结果
            cloud.move.assert_called_once()
            cloud.delete_empty_directory.assert_called_once()
            return
        else:
            assert request()["gy_staging_cleanup_status"] == "retained"
        assert cloud.move.call_count == int(change == "target_recycle")
        cloud.rename.assert_not_called()
        cloud.delete_empty_directory.assert_not_called()


@pytest.mark.parametrize("interrupt", ["no", "success", "unbound", "failed_audit", "restored"])
def test_staging_move_recovery_checks_bound_recycle_audit(interrupt):
    class ProcessStopped(BaseException):
        pass

    with isolated_test_database():
        request_id, _ = downloads.create_download_request("isolated-cleanup", "magnet", title="Release")
        objects = {
            "stage": GuangYaFile("stage", "MF-stage", True, parent_id="inbox"),
            "episode": GuangYaFile("episode", "Episode.mkv", False, size=41,
                                   etag="probe", parent_id="stage"),
        }
        writes = []

        def list_dir(parent_id):
            return [item for item in objects.values() if item.parent_id == parent_id]

        def move(ids, parent):
            assert (ids, parent) == (["episode"], "inbox")
            writes.append("move")
            objects["episode"] = replace(objects["episode"], parent_id=parent)

        def delete_empty(folder, **_):
            assert folder == "stage" and list_dir(folder) == []
            writes.append("recycle")
            del objects[folder]

        cloud = SimpleNamespace(logged_in=True, file_info=objects.get, list_dir=list_dir,
                                supports_guarded_empty_directory_delete=True, move=move,
                                delete_empty_directory=delete_empty, close=lambda: None)
        _, digest, _ = read_staging_snapshot(cast(GuangYaClient, cloud), "stage")
        downloads.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed",
            organize_status="queued", gy_target_dir="stage", gy_isolated=1,
            gy_staging_parent_dir="inbox", gy_staging_name="MF-stage",
            gy_staging_cleanup_status="pending", gy_settle_stable_count=1,
            gy_settle_snapshot=digest, gy_expected_file_count=1,
        )

        def run_writer(_name, _reference, callback, **_):
            return callback()

        def fault(row, **fields):
            if fields.get("gy_staging_cleanup_status") == "completed":
                raise ProcessStopped()
            return downloads.apply_download_tracker_update(row, **fields)

        def request():
            row = downloads.get_download_request(request_id)
            assert row is not None
            return row

        with ExitStack() as stack:
            for hook, value in (
                ("GuangYaClient", cloud),
                ("get_organize_manager", SimpleNamespace(start_operation=run_writer)),
            ):
                stack.enter_context(patch.object(tracker_module, hook, return_value=value))
            stack.enter_context(patch.object(tracker_module, "get", side_effect=lambda _key, default="": default))
            if interrupt != "no":
                with (
                    patch.object(tracker_module, "apply_download_tracker_update", side_effect=fault),
                    pytest.raises(ProcessStopped),
                ):
                    DownloadTracker().run_once()
                assert request()["gy_settle_snapshot"].startswith("move:v1:")
                assert request()["gy_staging_cleanup_status"] == "pending"
                assert db.list_organize_delete_audits()[0]["status"] == "success"
                receipt = request()["gy_settle_snapshot"]
                move, _, audit_id = receipt.rpartition(":audit:")
                assert audit_id.isdecimal()
                if interrupt == "unbound":
                    downloads.update_download_request(request_id, gy_settle_snapshot=move)
                elif interrupt == "failed_audit":
                    db.update_organize_delete_audit(int(audit_id), status="failed")
                elif interrupt == "restored":
                    objects["stage"] = GuangYaFile("stage", "MF-stage", True, parent_id="inbox")
                db.init_db()
                downloads.update_download_request(request_id, organize_next_retry_at=None)
            assert DownloadTracker().run_once() == 1
            actual = request()
            assert DownloadTracker().run_once() == 0

        assert writes == ["move", "recycle"]
        assert objects["episode"].parent_id == "inbox"
        assert ("stage" in objects) == (interrupt == "restored")
        audit = db.list_organize_delete_audits()
        assert [(item["file_id"], item["trigger"], item["status"]) for item in audit] == [
            ("stage", "download_staging_finalize", "failed" if interrupt == "failed_audit" else "success"),
        ]
        fields = tuple(actual[key] for key in ("gy_target_dir", "gy_isolated", "gy_staging_cleanup_status"))
        if interrupt in {"unbound", "failed_audit", "restored"}:
            assert fields == ("stage", 1, "retained")
            assert actual["gy_staging_cleanup_error"]
        else:
            assert fields == ("inbox", 0, "completed")


@pytest.mark.parametrize("rescan", ["no", "before_handoff", "after_handoff", "lease", "unseen"])
def test_rescan_updates_original_confirmation_instead_of_sending_old_acceptance(rescan):
    send = Mock(return_value=TelegramSendResult(True, message_id=71))
    edit = Mock(return_value=TelegramSendResult(True, message_id=71))
    with isolated_test_database(), patch.object(
        confirmations.feature_gate, "recognition_review_enabled", return_value=False,
    ), patch.multiple(
        center, allows_notification=Mock(return_value=True), _dispatch_stop=Event(),
        wake_telegram_notification_dispatcher=Mock(),
        send_event_result=send, edit_event_result=edit,
    ):
        def create(candidate, files):
            group = {
                "identity": "Fictional Series", "source_dir_id": "source",
                "source_parent_id": "source", "directory": "/incoming", "reason": "低置信度",
                "files": [{"file_id": file_id, "name": f"Series.S01E{idx:02d}.mkv",
                           "parent_id": "source", "size": 41, "season": 1, "episode": idx}
                          for file_id, idx in files],
                "candidates": [{"tmdb_id": candidate, "title": "Fictional Series", "year": "2021",
                                "provider": "tmdb", "media_type": "tv", "score": 0.7}],
            }
            actions = confirmations.create_confirmation_actions(
                group, OrganizeRules(target_dir_id="archive", notify_enabled=True),
                source_name="source", chat_id="100",
            )
            return actions[0].callback_data.split(":")[1], actions

        old, actions = create("11", [("first", 1), ("shared", 2)])
        assert confirmations.publish_confirmation_event(
            NotificationEvent("待确认", actions=actions), chat_id="100", token=old, deliver_now=rescan != "unseen",
        )
        confirmations.start_confirmation(old, 0, chat_id="100", dispatch=False)
        original = claims.get_organize_confirmation(old)
        assert original is not None and original["status"] == "queued"
        if rescan == "after_handoff":
            assert confirmations._dispatch_due_confirmation_delivery(old)
        lease = None
        if rescan == "lease":
            lease = claims.claim_due_organize_confirmation_delivery(current_time=db.now(), stale_before="", token=old)
            assert lease is not None
        if rescan != "no":
            new, _ = create("22", [("shared", 2), ("third", 3)])
            successor = claims.get_organize_confirmation(new)
            assert successor is not None and successor["status"] == "pending"
            assert claims.claim_queued_organize_confirmation(old) is None
            original = claims.get_organize_confirmation(old)
            assert original is not None and original["status"] == "expired"

        if lease is not None:
            event = confirmations.deserialize_notification_event(lease["event_json"])
            assert not confirmations.publish_confirmation_event(
                event, chat_id="100", token=old, deliver_now=False,
                expected_confirmation_delivery=(lease["id"], lease["lease_generation"]),
            )
        assert confirmations._dispatch_due_confirmation_delivery(old) == (rescan != "unseen")
        center.drain_telegram_notifications()
        if rescan == "unseen":
            send.assert_not_called()
            edit.assert_not_called()
            return
        send.assert_called_once()
        edit.assert_called_once()
        sent = edit.call_args
        event = sent.args[0]
        thread = center.get_notification_thread_snapshot(
            confirmations.confirmation_notification_thread(old, {}), topic="confirmation", chat_id="100",
        )
        assert thread and thread.status == "sent" and thread.event.title == event.title
        assert sent.kwargs["message_id"] == 71
        if rescan == "no":
            assert event.title == "✅ 已选择：Fictional Series"
            assert dict(event.fields)["处理状态"] == "已接纳，尚未完成"
        else:
            assert event.title == "♻️ 待确认项已被新候选替代"
            assert not event.actions and dict(event.fields)["处理状态"] == "原确认已撤下"
        assert not confirmations._dispatch_due_confirmation_delivery(old)
