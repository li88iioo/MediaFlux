"""GCID 重试凭据与明细随 SQLite/ZIP 恢复；未知结果保留，不猜测重放。"""

from __future__ import annotations

import multiprocessing
import os
import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from app import database as db
from app.modules import gcid_import
from app.modules.backup import create_backup, recover_pending_restore, restore_backup
from app.runtime_paths import RuntimePaths
from tests.support import isolated_test_database
from tests.test_gcid_import_api import (
    TEST_ACCOUNT_KEY,
    TEST_FILE_MD5,
    FakeImporter,
    FakeOutcome,
    _manifest,
    mock_importer,
)


def _exit_during_retry(
    database_path: Path, task_id: int, marker: Path, *, after_receipts: bool = False
) -> None:
    class Importer:
        def import_file(self, *, path, **kwargs):
            marker.write_text(path, encoding="utf-8")
            if after_receipts:
                return FakeOutcome(True, remote_file_id="restored-b")
            os._exit(73)

    db.configure_database(database_path, test_mode=True)
    with (
        mock_importer(Importer()),
        patch.object(gcid_import.notifier, "notify_gcid_import_started"),
    ):
        if after_receipts:
            with patch.object(gcid_import, "_finish_task", side_effect=lambda task_id: os._exit(73)):
                gcid_import.retry_task(task_id, operation_token="interrupted")
        else:
            gcid_import.retry_task(task_id, operation_token="interrupted")


class GCIDHistoryRecoveryAuditTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(gcid_import.reset_runtime_state)
        self.enterContext(patch.object(
            gcid_import, "_open_importer",
            side_effect=AssertionError("恢复历史的重放读取不得请求写入器"),
        ))
        self.enterContext(patch.object(gcid_import, "_preview_account_key", return_value=TEST_ACCOUNT_KEY))
        self.enterContext(patch.object(gcid_import.notifier, "notify_gcid_import_started"))
        self.enterContext(patch.object(gcid_import.notifier, "notify_gcid_import_finished"))

    @staticmethod
    def _run_initial():
        preview = gcid_import.create_preview(_manifest(), target_dir_id="target", owner_id="owner")
        return gcid_import.run_preview(
            preview_id=preview["preview_id"], target_dir_id="target", owner_id="owner",
            manifest_digest=preview["manifest_digest"], operation_token="initial",
        )

    @contextmanager
    def _fail_task_final_write(self):
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER reject_gcid_final BEFORE UPDATE OF status ON gcid_import_tasks "
                "WHEN NEW.status IN ('success','partial_success','failed') "
                "BEGIN SELECT RAISE(ABORT, 'final write failed'); END"
            )
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "final write failed"):
                yield
        finally:
            with db.get_conn() as conn:
                conn.execute("DROP TRIGGER reject_gcid_final")
        gcid_import.reset_runtime_state()
        db.init_db()

    @staticmethod
    def _task(*, extra_failure=False):
        items = [
            {
                "path": "Film/A.mkv", "size": 1, "gcid": "a", "status": "success",
                "remote_file_id": "existing-a",
            },
            {"path": "Film/B.mkv", "size": 1, "gcid": "b", "md5": TEST_FILE_MD5, "status": "failed"},
        ]
        if extra_failure:
            items.append({"path": "Film/C.mkv", "size": 1, "gcid": "c", "status": "failed"})
        task_id = db.create_gcid_import_task(
            operation_token="historical-initial",
            manifest_digest="a" * 64,
            target_dir_id="target",
            target_account_key=TEST_ACCOUNT_KEY,
            file_count=len(items),
            total_size=len(items),
            items=items,
        )
        db.update_gcid_import_task(
            task_id, status="partial_success", success_count=1, failed_count=len(items) - 1,
        )
        return task_id

    def test_final_write_failure_recovers_mixed_and_all_failed_receipts_for_both_attempts(self):
        paths = ["Movies/A.mkv", "Movies/B.mkv"]
        for retry in (False, True):
            for first_succeeded in (False, True):
                with self.subTest(retry=retry, first_succeeded=first_succeeded), isolated_test_database("mediaflux.db"):
                    task_id = None
                    if retry:
                        initial = FakeImporter({path: [FakeOutcome(False)] for path in paths})
                        with mock_importer(initial):
                            first, _ = self._run_initial()
                        self.assertEqual(first["status"], "failed")
                        task_id = first["id"]

                    failures = paths[1:] if first_succeeded else paths
                    writer = FakeImporter({
                        path: [FakeOutcome(False, error_code="not_matched")] for path in failures
                    })
                    with mock_importer(writer), self._fail_task_final_write():
                        if task_id is not None:
                            gcid_import.retry_task(task_id, operation_token="first-retry")
                        else:
                            self._run_initial()
                    raw, = db.list_gcid_import_tasks()
                    self.assertEqual(raw["status"], "running")
                    task_id = raw["id"]
                    self.assertEqual([call["path"] for call in writer.calls], paths)
                    receipts = db.list_gcid_import_items(task_id)
                    self.assertEqual(
                        [row["status"] for row in receipts],
                        ["success" if first_succeeded else "failed", "failed"],
                    )

                    recovered, = gcid_import.list_tasks()
                    self.assertEqual(recovered["status"], "partial_success" if first_succeeded else "failed")
                    settled = db.get_gcid_import_task(task_id)
                    assert settled is not None
                    self.assertEqual(settled["status"], recovered["status"])
                    self.assertEqual(
                        (recovered["success_count"], recovered["failed_count"]),
                        (len(paths) - len(failures), len(failures)),
                    )
                    self.assertEqual((recovered["unknown_count"], recovered["pending_count"]), (0, 0))
                    self.assertEqual([item["path"] for item in recovered["failed_samples"]], failures)
                    self.assertTrue(recovered["can_retry"])
                    self.assertEqual(db.list_gcid_import_items(task_id), receipts)
                    if retry:
                        replay = gcid_import.retry_task(task_id, operation_token="first-retry")
                    else:
                        replay = self._run_initial()
                    self.assertEqual(replay, (recovered, True))

                    next_writer = FakeImporter()
                    with mock_importer(next_writer):
                        final, replayed = gcid_import.retry_task(task_id, operation_token="next-retry")
                    self.assertFalse(replayed)
                    self.assertEqual(final["status"], "success")
                    self.assertEqual([call["path"] for call in next_writer.calls], failures)
                    if first_succeeded:
                        self.assertEqual(db.list_gcid_import_items(task_id)[0], receipts[0])
                    self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 1, "retained": 0})

    def test_new_retry_recovers_and_retries_only_failed_items_without_history_poll(self):
        with isolated_test_database("mediaflux.db"):
            task_id = self._task()
            first_retry = FakeImporter({"Film/B.mkv": [FakeOutcome(False, error_code="not_matched")]})
            with mock_importer(first_retry), self._fail_task_final_write():
                gcid_import.retry_task(task_id, operation_token="lost-final")

            next_writer = FakeImporter()
            with mock_importer(next_writer):
                task, replayed = gcid_import.retry_task(task_id, operation_token="fresh")
            self.assertFalse(replayed)
            self.assertEqual(task["status"], "success")
            self.assertEqual([call["path"] for call in next_writer.calls], ["Film/B.mkv"])
            self.assertEqual(gcid_import.retry_task(task_id, operation_token="lost-final"), (task, True))

    def test_cleanup_recovers_failed_receipts_without_history_poll(self):
        with isolated_test_database("mediaflux.db"):
            writer = FakeImporter({"Movies/B.mkv": [FakeOutcome(False, error_code="not_matched")]})
            with mock_importer(writer), self._fail_task_final_write():
                self._run_initial()
            self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 1, "retained": 0})
            self.assertEqual(db.list_gcid_import_tasks(), [])

    def test_receipt_for_only_part_of_retry_cannot_settle_old_failures(self):
        with isolated_test_database("mediaflux.db"):
            task_id = self._task(extra_failure=True)
            with db.get_conn() as conn:
                conn.execute(
                    "CREATE TRIGGER reject_second_intent BEFORE UPDATE OF status ON gcid_import_items "
                    "WHEN NEW.status='running' AND OLD.path='Film/C.mkv' "
                    "BEGIN SELECT RAISE(ABORT, 'second intent failed'); END"
                )
            writer = FakeImporter({"Film/B.mkv": [FakeOutcome(False, error_code="not_matched")]})
            with mock_importer(writer), self.assertRaisesRegex(sqlite3.IntegrityError, "second intent failed"):
                gcid_import.retry_task(task_id, operation_token="unfinished-retry")
            gcid_import.reset_runtime_state()
            db.init_db()

            self.assertEqual([call["path"] for call in writer.calls], ["Film/B.mkv"])
            self.assertEqual(
                [row["status"] for row in db.list_gcid_import_items(task_id)],
                ["success", "failed", "failed"],
            )
            current, = gcid_import.list_tasks()
            self.assertEqual(current["status"], "interrupted")
            self.assertFalse(current["can_retry"])
            for token in ("unfinished-retry", "fresh"):
                self.assertEqual(gcid_import.retry_task(task_id, operation_token=token), (current, True))
            self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 0, "retained": 1})

    def test_missing_receipts_are_unknown_and_cannot_be_retried_or_cleared(self):
        for retained in (0, 1):
            with self.subTest(retained=retained), isolated_test_database("mediaflux.db"):
                writer = FakeImporter({"Movies/A.mkv": [FakeOutcome(False, error_code="not_matched")]})
                with mock_importer(writer), self._fail_task_final_write():
                    self._run_initial()
                raw, = db.list_gcid_import_tasks()
                with db.get_conn() as conn:
                    conn.execute(
                        "DELETE FROM gcid_import_items WHERE task_id=? AND (path='Movies/B.mkv' OR ?=0)",
                        (raw["id"], retained),
                    )
                current, = gcid_import.list_tasks()
                self.assertEqual(current["status"], "interrupted")
                self.assertEqual((current["unknown_count"], current["pending_count"]), (2 - retained, 0))
                self.assertFalse(current["can_retry"])
                self.assertEqual(self._run_initial(), (current, True))
                self.assertEqual(gcid_import.retry_task(raw["id"], operation_token="fresh"), (current, True))
                self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 0, "retained": 1})

    def test_sqlite_zip_restore_keeps_retry_receipt_and_successful_item_identity(self):
        with isolated_test_database("mediaflux.db") as database_path:
            task_id = self._task()
            original_items = db.list_gcid_import_items(task_id)
            fake = FakeImporter({"Film/B.mkv": [FakeOutcome(False)]})
            with mock_importer(fake):
                first, replayed = gcid_import.retry_task(
                    task_id, operation_token="saved-retry"
                )
            self.assertFalse(replayed)
            self.assertEqual(first["status"], "partial_success")
            root = database_path.parent
            paths = RuntimePaths(
                root / "program",
                root,
                root,
                root / "cache",
                root / "logs",
                root / "strm",
                root / "trash",
            )
            paths.ensure_writable_dirs()
            paths.env_file.write_text("WEB_PORT=1258\n", encoding="utf-8")
            archive = create_backup(paths)
            db.kv_set(gcid_import._RETRY_REPLAY_KEY, "[]")
            db.update_gcid_import_task(task_id, status="success", failed_count=0)
            restore_backup(paths, archive)
            db.configure_database(database_path, test_mode=True)
            db.init_db()
            gcid_import.reset_runtime_state()
            self.assertFalse(recover_pending_restore(paths))
            # 恢复后的重放仅返回已保存的结果。
            old, replayed = gcid_import.retry_task(task_id, operation_token="saved-retry")
            self.assertTrue(replayed)
            self.assertEqual(old["status"], "partial_success")
            success = FakeImporter()
            with mock_importer(success):
                final, replayed = gcid_import.retry_task(
                    task_id, operation_token="explicit-new-retry"
                )
            self.assertFalse(replayed)
            self.assertEqual(final["status"], "success")
            self.assertEqual(
                [(call["path"], call["md5"]) for call in success.calls],
                [("Film/B.mkv", TEST_FILE_MD5)],
            )
            self.assertEqual(
                [row["id"] for row in db.list_gcid_import_items(task_id)],
                [row["id"] for row in original_items],
            )
            self.assertEqual(
                dict(db.list_gcid_import_items(task_id)[0]), dict(original_items[0])
            )

    def test_interrupted_retry_keeps_unknown_and_unattempted_previous_failure_without_replay(self):
        with isolated_test_database("mediaflux.db") as database_path:
            task_id = self._task(extra_failure=True)
            marker = database_path.with_suffix(".provider")
            worker = multiprocessing.get_context("spawn").Process(
                target=_exit_during_retry, args=(database_path, task_id, marker),
            )
            worker.start()
            try:
                worker.join(15)
                self.assertEqual(worker.exitcode, 73)
            finally:
                if worker.is_alive():
                    worker.kill()
                    worker.join(5)
                worker.close()
            self.assertEqual(marker.read_text(encoding="utf-8"), "Film/B.mkv")
            gcid_import.reset_runtime_state()
            db.init_db()
            current, = gcid_import.list_tasks()
            self.assertEqual(current["status"], "interrupted")
            self.assertEqual((current["success_count"], current["unknown_count"], current["failed_count"]), (1, 1, 1))
            self.assertFalse(current["can_retry"])
            for token in ("interrupted", "different-token"):
                with self.subTest(token=token):
                    self.assertEqual(gcid_import.retry_task(task_id, operation_token=token), (current, True))
            self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 0, "retained": 1})
            self.assertEqual(
                [row["status"] for row in db.list_gcid_import_items(task_id)],
                ["success", "running", "failed"],
            )

    def test_process_exit_after_all_success_receipts_can_recover_and_clear(self):
        with isolated_test_database("mediaflux.db") as database_path:
            task_id = self._task()
            marker = database_path.with_suffix(".provider")
            worker = multiprocessing.get_context("spawn").Process(
                target=_exit_during_retry, args=(database_path, task_id, marker),
                kwargs={"after_receipts": True},
            )
            worker.start()
            try:
                worker.join(15)
                self.assertEqual(worker.exitcode, 73)
            finally:
                if worker.is_alive():
                    worker.kill()
                    worker.join(5)
                worker.close()
            self.assertEqual(marker.read_text(encoding="utf-8"), "Film/B.mkv")
            items = db.list_gcid_import_items(task_id)
            self.assertEqual(
                [(item["status"], item["remote_file_id"]) for item in items],
                [("success", "existing-a"), ("success", "restored-b")],
            )
            gcid_import.reset_runtime_state()
            db.init_db()
            current, = gcid_import.list_tasks()
            self.assertEqual(
                (current["status"], current["success_count"], current["unknown_count"]),
                ("success", 2, 0),
            )
            self.assertEqual(gcid_import.retry_task(task_id, operation_token="interrupted"), (current, True))
            self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 1, "retained": 0})
            self.assertEqual(db.list_gcid_import_items(task_id), [])

    def test_history_cleanup_waits_for_active_owner_before_recovering_success(self):
        with isolated_test_database("mediaflux.db"):
            task_id = self._task()
            lock = gcid_import._task_lock(task_id)
            self.assertTrue(lock.acquire(blocking=False))
            try:
                db.update_gcid_import_task(task_id, status="running")
                item, = db.list_gcid_import_items(task_id, "failed")
                gcid_import._update_item(item["id"], status="success", remote_file_id="restored-b")
                task, = gcid_import.list_tasks()
                self.assertEqual((task["status"], task["success_count"]), ("running", 2))
                self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 0, "retained": 1})
            finally:
                lock.release()
            self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 1, "retained": 0})
            self.assertEqual(db.list_gcid_import_items(task_id), [])

    def test_retry_receipt_write_failure_rolls_back_admission_before_private_call(self):
        with isolated_test_database("mediaflux.db"):
            task_id = self._task()
            get_gcid_import_task_result = db.get_gcid_import_task(task_id)
            assert get_gcid_import_task_result is not None
            before = dict(get_gcid_import_task_result)
            before_ledger = db.kv_get(gcid_import._RETRY_REPLAY_KEY)
            fake = FakeImporter()
            with mock_importer(fake):
                with patch.object(
                    gcid_import,
                    "_write_retry_replays",
                    side_effect=sqlite3.OperationalError(
                        "synthetic receipt storage failure"
                    ),
                ):
                    with self.assertRaises(sqlite3.OperationalError):
                        gcid_import.retry_task(
                            task_id, operation_token="receipt-failure"
                        )
                self.assertEqual(fake.calls, [])
                get_gcid_import_task_result_2 = db.get_gcid_import_task(task_id)
                assert get_gcid_import_task_result_2 is not None
                self.assertEqual(dict(get_gcid_import_task_result_2), before)
                self.assertEqual(
                    db.kv_get(gcid_import._RETRY_REPLAY_KEY), before_ledger
                )
                final, replayed = gcid_import.retry_task(
                    task_id, operation_token="receipt-failure"
                )
            self.assertFalse(replayed)
            self.assertEqual(final["status"], "success")
            self.assertEqual(len(fake.calls), 1)

    def test_item_intent_failure_leaves_prior_failure_without_a_provider_write(self):
        with isolated_test_database("mediaflux.db"):
            task_id = self._task()
            with db.get_conn() as conn:
                conn.execute(
                    "CREATE TRIGGER reject_gcid_intent BEFORE UPDATE OF status ON gcid_import_items "
                    "WHEN NEW.status='running' BEGIN SELECT RAISE(ABORT, 'intent failed'); END"
                )
            writer = FakeImporter()
            with mock_importer(writer), self.assertRaisesRegex(sqlite3.IntegrityError, "intent failed"):
                gcid_import.retry_task(task_id, operation_token="no-item-intent")
            self.assertEqual(writer.calls, [])
            current, = gcid_import.list_tasks()
            self.assertEqual((current["status"], current["unknown_count"], current["failed_count"]), ("interrupted", 0, 1))

    def test_retry_completion_write_failure_rolls_back_the_last_item_receipt(self):
        with isolated_test_database("mediaflux.db"):
            task_id = self._task()
            with db.get_conn() as conn:
                conn.execute(
                    "CREATE TRIGGER reject_gcid_completion BEFORE UPDATE OF value ON settings_kv "
                    "WHEN NEW.key LIKE 'gcid_import.retry_receipts:v1:%' AND NEW.value='complete' "
                    "BEGIN SELECT RAISE(ABORT, 'completion write failed'); END"
                )
            writer = FakeImporter()
            with mock_importer(writer), self.assertRaisesRegex(sqlite3.IntegrityError, "completion write failed"):
                gcid_import.retry_task(task_id, operation_token="lost-receipt")
            self.assertEqual([call["path"] for call in writer.calls], ["Film/B.mkv"])
            gcid_import.reset_runtime_state()
            db.init_db()

            self.assertEqual([row["status"] for row in db.list_gcid_import_items(task_id)], ["success", "running"])
            current, = gcid_import.list_tasks()
            self.assertEqual((current["status"], current["unknown_count"]), ("interrupted", 1))
            self.assertFalse(current["can_retry"])
            for token in ("lost-receipt", "fresh-token"):
                self.assertEqual(gcid_import.retry_task(task_id, operation_token=token), (current, True))
            self.assertEqual(gcid_import.clear_finished_tasks(), {"deleted": 0, "retained": 1})

    def test_corrupted_historical_retry_ledger_is_not_overwritten_or_bypassed(self):
        with isolated_test_database("mediaflux.db"):
            task_id = self._task()
            get_gcid_import_task_result_3 = db.get_gcid_import_task(task_id)
            assert get_gcid_import_task_result_3 is not None
            before = dict(get_gcid_import_task_result_3)
            fake = FakeImporter()
            for raw in ('{"broken":', "{}", '[[true,"token"]]', '[[1,""]]'):
                with self.subTest(raw=raw), mock_importer(fake):
                    db.kv_set(gcid_import._RETRY_REPLAY_KEY, raw)
                    with self.assertRaisesRegex(ValueError, "凭据损坏"):
                        gcid_import.retry_task(task_id, operation_token="new")
                    self.assertEqual(db.kv_get(gcid_import._RETRY_REPLAY_KEY), raw)
                    get_gcid_import_task_result_4 = db.get_gcid_import_task(task_id)
                    assert get_gcid_import_task_result_4 is not None
                    self.assertEqual(dict(get_gcid_import_task_result_4), before)
            self.assertEqual(fake.calls, [])
