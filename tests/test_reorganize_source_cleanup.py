"""重新整理成功后复用来源/下载隔离目录收尾；数据库与云盘完全隔离。"""
from __future__ import annotations

from typing import cast
from app.clients.guangya import GuangYaClient
from app.modules.scraper import TMDBScraper

import json
import sqlite3
import threading
import tempfile
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace
from time import monotonic, sleep
from unittest.mock import patch

from app import config
from app import database as db
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import download_requests as download_requests_repo
from app.repositories import strm as strm_repo
from app.repositories import organize_history as organize_history_repo
from app.clients.guangya import GuangYaFile, GuangYaReadRejected
from app.modules.directory_scrape import FixedMatchScraper
from app.modules.organize import OrganizeRules, Organizer
from app.modules.organize_correction import OrganizeCorrectionService
from app.modules.process_lock import CrossProcessLock
from app.modules.scraper import MatchResult
from tests.support import IsolatedDatabaseTestCase, isolated_test_database, release_parse_result


class _Cloud:
    supports_guarded_empty_directory_delete = True
    iter_dir = GuangYaClient.iter_dir

    def __init__(self):
        self.nodes: dict[str, GuangYaFile] = {}
        self.deleted: list[str] = []
        self.fail_empty_scan = ""
        self.fail_delete = ""
        self.fail_move = False
        self.directory_sequence = 0
        self.add("incoming", "0", "Incoming", is_dir=True)
        self.add("source", "incoming", "Synthetic source", is_dir=True)
        self.add("leaf", "source", "Season 1", is_dir=True)
        self.add("target", "0", "Archive", is_dir=True)
        self.add("video", "leaf", "Original.S01E01.mkv")

    def add(self, file_id, parent_id, name, *, is_dir=False):
        self.nodes[file_id] = GuangYaFile(
            file_id, name, is_dir, 0 if is_dir else 100,
            f"etag-{file_id}", parent_id, updated_at=100,
        )

    def file_info(self, file_id):
        return replace(self.nodes[file_id]) if file_id in self.nodes else None

    def list_dir(self, parent_id):
        return self._directory_children(parent_id)

    def _directory_children(self, parent_id):
        if parent_id not in self.nodes:
            raise FileNotFoundError(parent_id)
        items = [replace(item) for item in self.nodes.values() if item.parent_id == parent_id]
        if parent_id == self.fail_empty_scan and not items:
            raise RuntimeError("synthetic scan failure")
        return items

    def _iter_directory_pages(self, parent_id, page_size, should_stop):
        items = self._directory_children(parent_id or "0")
        for start in range(0, max(len(items), 1), page_size):
            if should_stop and should_stop():
                return
            yield iter(items[start:start + page_size]), len(items)

    def _touch(self, parent_id):
        parent = self.nodes[parent_id]
        parent.updated_at += 1
        parent.etag = f"directory-version-{parent.updated_at}"

    def create_dir(self, name, parent_id):
        self.directory_sequence += 1
        file_id = f"created-{self.directory_sequence}"
        self.add(file_id, parent_id, name, is_dir=True)
        self._touch(parent_id)
        return file_id

    def move(self, file_ids, parent_id):
        if self.fail_move and parent_id != "leaf":
            raise RuntimeError("synthetic move failure")
        for file_id in file_ids:
            item = self.nodes[file_id]
            self._touch(item.parent_id)
            item.parent_id = parent_id
            self._touch(parent_id)
        return True

    def rename(self, file_id, name):
        self.nodes[file_id].name = name
        self._touch(self.nodes[file_id].parent_id)
        return True

    def delete_empty_directory(self, file_id, *, expected_etag="", expected_updated_at=0):
        info = self.file_info(file_id)
        if info is None or not info.is_dir or self.list_dir(file_id):
            raise RuntimeError("directory is not empty")
        if expected_etag != info.etag or expected_updated_at != info.updated_at:
            raise RuntimeError("stale directory version")
        if file_id == self.fail_delete:
            raise RuntimeError("synthetic delete failure")
        self.nodes.pop(file_id)
        self._touch(info.parent_id)
        self.deleted.append(file_id)
        return True

    def delete(self, file_ids):
        # 失败补偿只会清理本次创建的目标目录，不可用于成功后的来源清理。
        for file_id in file_ids:
            if not file_id.startswith("created-"):
                raise AssertionError("unguarded source delete")
            info = self.file_info(file_id)
            assert info is not None
            self.delete_empty_directory(
                file_id, expected_etag=info.etag, expected_updated_at=info.updated_at,
            )


class _Scraper:
    def match_from_tmdb(self, tmdb_id, media_type):
        return MatchResult(
            tmdb_id=tmdb_id, media_type=media_type, title="Corrected series", year="2026",
            confidence=1.0, locked=True, provider="tmdb", external_id=tmdb_id,
        )

    def parse_media(self, filename, parent_path="", match=None):
        return release_parse_result(
            {"type": "tv", "season": 1, "episode": 1},
            filename=filename, parent_path=parent_path,
        )

    def get_detail(self, tmdb_id, media_type, *, force_refresh=False):
        return {"genres": [], "origin_country": ["US"], "original_language": "en"}

    def confirm(self, *args, **kwargs):
        return None


class ReorganizeSourceCleanupTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        with db.get_conn() as conn:
            for table in (
                "download_staging_reconcile", "organize_confirmations", "download_request_keys",
                "download_requests", "organize_log", "organize_delete_audit",
                "strm_change_queue", "strm_index", "strm_path_cleanup", "strm_metadata_queue",
            ):
                conn.execute(f"DELETE FROM {table}")
        self.cloud = _Cloud()
        self.rules = OrganizeRules(
            target_dir_id="target", region_split=False, year_split=False,
            clean_empty=True, link_strm=False, notify_enabled=False,
            library_notify=False, nsfw_enabled=False,
        )
        self.permanent_sources = [{"id": "incoming", "name": "Incoming"}]
        self.strm_sources = [{"id": "target", "name": "Archive"}]
        self.enterContext(patch("app.modules.strm.get", side_effect=self._config))
        config_patch = patch.object(config, "get", side_effect=self._config)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        rules_patch = patch.object(OrganizeRules, "from_config", return_value=self.rules)
        rules_patch.start()
        self.addCleanup(rules_patch.stop)
        self.service = OrganizeCorrectionService(client=cast(GuangYaClient, self.cloud), scraper=cast(TMDBScraper, _Scraper()))
        self.addCleanup(self.service.close)
        video = self.cloud.nodes["video"]
        self.log_id = db.add_organize_log(
            source="guangya", original_path="Synthetic source/Season 1", new_path="",
            file_id=video.file_id, status="failed", source_dir_id="source",
            original_parent_id=video.parent_id, original_name=video.name,
            current_parent_id=video.parent_id, current_name=video.name,
            media_type="tv", title="Original", legacy_incomplete=False,
        )
        self._add_item("video", "video")

    def _config(self, key, default=""):
        if key == "GY_ORGANIZE_SOURCE_DIRS":
            return json.dumps(self.permanent_sources)
        if key == "GY_STRM_SOURCE_DIRS":
            return json.dumps(self.strm_sources)
        return default

    def _add_item(self, file_id, role):
        item = self.cloud.nodes[file_id]
        db.add_organize_log_items(self.log_id, [{
            "file_id": item.file_id, "role": role,
            "original_parent_id": item.parent_id, "original_name": item.name,
            "current_parent_id": item.parent_id, "current_name": item.name,
            "size": item.size, "etag": item.etag, "status": "failed",
        }])

    def _reorganize(self):
        get_organize_log_result = db.get_organize_log(self.log_id)
        assert get_organize_log_result is not None
        version = int(get_organize_log_result["version"])
        preview = self.service.preview_reorganize(self.log_id, "4242", "tv")
        return self.service._execute_reorganize(self.log_id, f"bug1-operation-{version}", version, preview)

    def _staging(self, *, status="expired", extra_files=None):
        request_id, _ = download_requests_repo.create_download_request("bug1-staging", "magnet")
        download_requests_repo.update_download_request(
            request_id, targets="guangya", status="completed", gy_status="completed", gy_isolated=1,
            gy_target_dir="source", gy_staging_parent_dir="incoming", gy_staging_name="Synthetic source",
            gy_staging_cleanup_status="retained", organize_started=1,
            organize_status="requires_manual", organize_task_id="bug1-task", gy_task_id="cloud-task",
        )
        token = "bug1-confirmation"
        video = self.cloud.nodes["video"]
        organize_confirmations_repo.create_organize_confirmation(
            token=token, fingerprint=token, chat_id="synthetic-chat", source_name="Synthetic source",
            directory_path="Season 1", organize_task_id="bug1-task", payload={
                "source_dir_id": "source", "source_parent_id": "leaf",
                "organize_task_id": "bug1-task", "download_request_ids": [request_id],
                "rules": {"clean_empty": self.rules.clean_empty},
                "files": [{"file_id": video.file_id, "parent_id": video.parent_id,
                           "size": video.size, "etag": video.etag}, *(extra_files or [])],
            }, expires_at="2099-01-01 00:00:00",
        )
        # 重整会原地更新旧日志；确认时间必须明确早于成功步骤，不能依赖同秒顺序。
        with db.get_conn() as conn:
            conn.execute("UPDATE organize_confirmations SET created_at='2026-01-01 00:00:00' WHERE token=?", (token,))
        organize_confirmations_repo.update_organize_confirmation(token, status=status)
        lock = CrossProcessLock("guangya-organize", directory=self.test_db_path.parent)
        self.assertTrue(lock.acquire(blocking=False))
        self.addCleanup(lock.release)
        manager_patch = patch("app.modules.organize_tasks.get_organize_manager",
                              return_value=SimpleNamespace(_lock=lock))
        manager_patch.start()
        self.addCleanup(manager_patch.stop)
        return request_id, token

    def test_success_cleans_nested_source_and_temporary_root_after_commit(self):
        result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertEqual(self.cloud.deleted, ["leaf", "source"])
        self.assertIn("incoming", self.cloud.nodes)
        self.assertIn("target", self.cloud.nodes)
        log = db.get_organize_log(self.log_id)
        assert log is not None
        self.assertEqual((log["status"], log["operation_type"]), ("success", "reorganize"))
        self.assertEqual(self.cloud.nodes["video"].parent_id, result["target_dir_id"])
        with db.get_conn() as conn:
            audits = conn.execute("SELECT file_id,file_name,parent_id,status FROM organize_delete_audit ORDER BY id").fetchall()
        self.assertEqual([(row["file_id"], row["file_name"], row["parent_id"], row["status"]) for row in audits],
                         [("leaf", "Season 1", "source", "success"),
                          ("source", "Synthetic source", "incoming", "success")])

    def test_log_correction_recycles_known_ads_only_in_the_vacated_release(self):
        from tests.test_release_promo_cleanup import PROMO_STEM

        self.cloud.add("ad", "leaf", PROMO_STEM + ".mp4")
        self.cloud.add("sibling", "source", "Unrelated", is_dir=True)
        self.cloud.add("other-ad", "sibling", PROMO_STEM + ".mp4")
        self.cloud.add("unrelated-empty", "source", "Unrelated empty", is_dir=True)

        def recycle(file_ids):
            self.assertEqual(file_ids, ["ad"])
            self.assertNotEqual(self.cloud.nodes["video"].parent_id, "leaf")
            self.cloud.nodes.pop("ad")
            self.cloud._touch("leaf")
            self.cloud.deleted.append("ad")
            return True

        with patch.object(self.cloud, "delete", side_effect=recycle):
            result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertEqual(self.cloud.deleted, ["ad", "leaf"])
        self.assertIn("other-ad", self.cloud.nodes)
        self.assertIn("unrelated-empty", self.cloud.nodes)
        self.assertEqual(result["empty_dirs_cleaned"], 1)
        self.assertTrue(self.service.return_to_source(
            self.log_id, "restore-after-ads", self.service.detail(self.log_id)["version"],
        )["success"])
        restored = self.cloud.nodes[self.cloud.nodes["video"].parent_id]
        self.assertEqual((restored.parent_id, restored.name), ("source", "Season 1"))

    def test_cleaned_source_is_recreated_for_return_with_companions(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError

        self.cloud.add("subtitle", "leaf", "Original.S01E01.zh.srt")
        self._add_item("subtitle", "subtitle")
        self._reorganize()
        self.assertEqual(self.cloud.deleted, ["leaf", "source"])
        # 成员详情暂缺已记录的内容证据时，整组必须留在归档位置。
        archived = {key: replace(value) for key, value in self.cloud.nodes.items()}
        version = self.service.detail(self.log_id)["version"]
        for field in ("size", "etag"):
            with self.subTest(field=field):
                file_info = self.cloud.file_info

                def incomplete(file_id):
                    remote = file_info(file_id)
                    if remote is not None and file_id == "subtitle":
                        return replace(remote, size=0) if field == "size" else replace(remote, etag="")
                    return remote

                with patch.object(self.cloud, "file_info", side_effect=incomplete):
                    with self.assertRaisesRegex(DirectoryScrapeConflictError, "文件大小|文件校验值"):
                        self.service.return_to_source(self.log_id, "incomplete-detail", version)
                self.assertEqual(self.cloud.nodes, archived)
                detail = self.service.detail(self.log_id)
                self.assertEqual((detail["status"], detail["version"]), ("success", version))
        result = self.service.return_to_source(
            self.log_id, "return-cleaned", version,
        )
        self.assertTrue(result['success'])
        parent = self.cloud.file_info(self.cloud.nodes['video'].parent_id)
        assert parent is not None
        file_info_result = self.cloud.file_info(parent.parent_id)
        assert file_info_result is not None
        self.assertEqual((parent.name, file_info_result.name),
                         ('Season 1', 'Synthetic source'))
        self.assertEqual(self.cloud.nodes['subtitle'].parent_id, parent.file_id)
        self.assertEqual(self.cloud.nodes['video'].name, 'Original.S01E01.mkv')
        get_organize_log_result_2 = db.get_organize_log(self.log_id)
        assert get_organize_log_result_2 is not None
        self.assertEqual(get_organize_log_result_2['current_parent_id'], parent.file_id)
        self.assertNotIn('leaf', self.cloud.nodes)

    def test_return_terminal_write_failure_is_inside_compensation_boundary(self):
        self.rules.clean_empty = False
        self._reorganize()
        archived = replace(self.cloud.nodes["video"])
        update = db.update_organize_log
        for mode in ("sql-error", "false-result"):
            with self.subTest(mode=mode):
                def fail_terminal(log_id, **fields):
                    if fields.get("status") == "reverted":
                        if mode == "false-result":
                            return False
                        raise sqlite3.OperationalError("terminal receipt unavailable")
                    return update(log_id, **fields)
                with patch.object(db, "update_organize_log", side_effect=fail_terminal), patch.object(
                    self.service, "_run_post_actions",
                ) as post, patch.object(self.service, "_cleanup_empty_directories") as cleanup:
                    with self.assertRaises((sqlite3.OperationalError, RuntimeError)):
                        self.service.return_to_source(self.log_id, mode, self.service.detail(self.log_id)["version"])
                post.assert_not_called()
                cleanup.assert_not_called()
                detail = self.service.detail(self.log_id)
                self.assertEqual(detail["status"], "failed")
                self.assertEqual(self.cloud.nodes["video"], archived)
                self.assertEqual(detail["items"][0]["current_parent_id"], archived.parent_id)
                self.assertEqual([step["status"] for step in detail["operations"]
                                  if step["operation_token"] == mode], ["rolled_back"])

    def _return_under_persistent_lock(self, *, startup=False, incomplete=False):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
        from app.modules.organize_tasks import OrganizeTaskManager

        self.rules.clean_empty = False
        self._reorganize()
        manager = OrganizeTaskManager()
        blocker = sqlite3.connect(db.resolve_db_path(), isolation_level=None)
        update = db.update_organize_log
        connect = db._connect

        def short_timeout(*, setup_wal=True):
            conn = connect(setup_wal=setup_wal)
            conn.execute("PRAGMA busy_timeout=30")
            return conn

        def contend(log_id, **fields):
            if fields.get("status") == "reverted":
                blocker.execute("BEGIN IMMEDIATE")
            return update(log_id, **fields)

        try:
            with patch.object(db, "_connect", side_effect=short_timeout):
                with patch.object(db, "update_organize_log", side_effect=contend), patch.object(
                    self.cloud, "move", wraps=self.cloud.move,
                ) as move, patch.object(self.service, "_run_post_actions") as post:
                    with self.assertRaises(DirectoryScrapeConflictError):
                        self.service.return_to_source(self.log_id, "locked-return", self.service.detail(self.log_id)["version"])
                # 锁直到原调用退出才释放；无法记账时没有反向补偿，不伪装成完成。
                self.assertTrue(blocker.in_transaction)
                self.assertEqual(self.service.detail(self.log_id)["status"], "returning")
                self.assertEqual(self.cloud.nodes["video"].parent_id, "leaf")
                self.assertEqual(move.call_count, 1)
                post.assert_not_called()
                blocker.rollback()
                if incomplete:
                    steps = organize_history_repo.list_organize_operation_steps(self.log_id)
                    step_id = next(step["id"] for step in steps if step["operation_token"] == "locked-return")
                    organize_history_repo.finish_organize_operation_step(step_id, "running", "补偿意图已提交，结果尚未核验")
                if startup:
                    db.init_db()
                else:
                    # 持有同一写锁时不能收束别的进程尚在执行的日志。
                    self.assertTrue(manager._lock.acquire(blocking=False))
                    try:
                        manager._retry_task_settlement()
                        self.assertEqual(self.service.detail(self.log_id)["status"], "returning")
                    finally:
                        manager._lock.release()
                    manager.resume()
                    manager._settlement_retry_at = 0
                    manager._operation_queue_wakeup.set()
                    deadline = monotonic() + 3
                    while monotonic() < deadline and self.service.detail(self.log_id)["status"] == "returning":
                        sleep(0.01)
                detail = self.service.detail(self.log_id)
                self.assertEqual(detail["status"], "interrupted" if incomplete else "reverted")
                self.assertTrue(detail["allowed_actions"]["preview"])
                if incomplete:
                    self.assertIn("重新核验", detail["error"])
                else:
                    self.assertEqual(detail["current_parent_id"], "leaf")
                    self.assertEqual(detail["current_name"], "Original.S01E01.mkv")
                    self.assertIn("未执行", detail["error"])
                    self.assertIn("STRM", detail["error"])
                self.assertEqual(self.cloud.nodes["video"].parent_id, "leaf")
        finally:
            blocker.rollback()
            blocker.close()
            manager.shutdown(timeout=2)
            if manager._operation_dispatcher:
                manager._operation_dispatcher.join(2)

    def test_return_receipt_recovers_after_lock_outlives_original_call(self):
        self._return_under_persistent_lock()

    def test_return_receipt_startup_uses_same_completed_step_evidence(self):
        self._return_under_persistent_lock(startup=True)

    def test_return_receipt_does_not_promote_unverified_compensation(self):
        self._return_under_persistent_lock(incomplete=True)

    def test_confirmation_cleanup_receipts_preserve_return_with_companions(self):
        from app.modules.organize_confirmations import _cleanup_confirmed_source

        self.cloud.add("subtitle", "leaf", "Original.S01E01.zh.srt")
        self._add_item("subtitle", "subtitle")
        # 入库沿真实事务执行，改由确认入口收尾，验证使用同一种可回退删除审计。
        with patch.object(self.service, "_finalize_reorganized_source", return_value=[]):
            self.assertTrue(self._reorganize()["success"])
        stats = {"moved": 1}
        _cleanup_confirmed_source(
            {"source_dir_id": "source", "source_parent_id": "leaf"},
            self.service.organizer, self.rules, stats,
        )
        self.assertEqual(self.cloud.deleted, ["leaf", "source"])
        self.assertEqual(stats["empty_dirs_cleaned"], 2)
        result = self.service.return_to_source(
            self.log_id, "return-confirmed-cleanup", self.service.detail(self.log_id)["version"],
        )
        self.assertTrue(result["success"])
        parent = self.cloud.file_info(self.cloud.nodes["video"].parent_id)
        assert parent is not None
        file_info_result_2 = self.cloud.file_info(parent.parent_id)
        assert file_info_result_2 is not None
        self.assertEqual((parent.name, file_info_result_2.name),
                         ("Season 1", "Synthetic source"))
        self.assertEqual(self.cloud.nodes["subtitle"].parent_id, parent.file_id)

    def test_cleaned_source_is_recreated_for_revert(self):
        self._reorganize()
        self.assertTrue(self.service.revert_latest(
            self.log_id, "undo-cleaned", self.service.detail(self.log_id)['version'],
        )['success'])
        parent = self.cloud.file_info(self.cloud.nodes['video'].parent_id)
        assert parent is not None
        self.assertEqual(parent.name, 'Season 1')
        self.assertEqual(self.cloud.nodes['video'].name, 'Original.S01E01.mkv')
        self.assertNotIn('leaf', self.cloud.nodes)

    def test_skipped_correction_enqueues_only_its_archive_and_companions(self):
        self.rules.link_strm = True
        self.cloud.add("subtitle", "leaf", "Original.S01E01.zh.srt")
        self._add_item("subtitle", "subtitle")
        db.update_organize_log(self.log_id, status="skipped")
        with patch("app.modules.strm.get", side_effect=lambda key, default="":
                   json.dumps([{"id": "target", "name": "Archive"}, {"id": "nsfw", "name": "NSFW"}])
                   if key == "GY_STRM_SOURCE_DIRS" else default), patch(
            "app.modules.organize.get", side_effect=lambda key, default="": {
                "GY_STRM_BASE_URL": "http://synthetic.invalid", "STRM_ROOT": "/synthetic/strm",
            }.get(key, default),
        ), patch("app.modules.scheduler.get_scheduler") as scheduler:
            scheduler.return_value.trigger.return_value = {"ok": True, "queued": True}
            result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertEqual(result["warnings"], [])
        options = scheduler.return_value.trigger.call_args.kwargs
        self.assertEqual(options.get("sync_mode"), "fast")
        self.assertEqual(options.get("selected_source_ids"), ["target"])
        changes = options["organize_changes"]
        self.assertEqual({(row["file_id"], row["kind"], row["action"]) for row in changes},
                         {("video", "video", "upsert"), ("subtitle", "metadata", "upsert")})
        self.assertTrue(all(row["parent_id"] == result["target_dir_id"] for row in changes))
        self.assertTrue(all(row["name"] == self.cloud.nodes[row["file_id"]].name for row in changes))

    def test_corrections_report_rejected_strm_handoff_without_replaying_cloud_writes(self):
        self.rules.link_strm = True
        actions = (
            self._reorganize,
            lambda: self.service.return_to_source(
                self.log_id, 'return-strm-rejected', self.service.detail(self.log_id)['version'],
            ),
            self._reorganize,
            lambda: self.service.revert_latest(
                self.log_id, 'revert-strm-rejected', self.service.detail(self.log_id)['version'],
            ),
        )
        with patch('app.modules.organize.get', side_effect=lambda key, default='': {
            'GY_STRM_BASE_URL': 'http://synthetic.invalid', 'STRM_ROOT': '/synthetic/strm',
        }.get(key, default)), patch('app.modules.scheduler.get_scheduler') as scheduler:
            scheduler.return_value.trigger.return_value = {
                'ok': False, 'error': 'STRM 调度器正在停止',
            }
            for index, action in enumerate(actions, start=1):
                result = action()
                with self.subTest(action=index):
                    self.assertTrue(result['success'])
                    self.assertIn('STRM 调度器正在停止', '；'.join(result['warnings']))
                    self.assertEqual(scheduler.return_value.trigger.call_count, index)
                    detail = self.service.detail(self.log_id)
                    self.assertEqual(detail['status'], 'success' if index % 2 else 'reverted')
                    self.assertEqual(detail['current_name'], self.cloud.nodes['video'].name)
        self.assertEqual(self.cloud.nodes['video'].name, 'Original.S01E01.mkv')

    def test_correction_strm_handoff_distinguishes_queued_skipped_and_failed(self):
        self.rules.link_strm = True
        with patch('app.modules.organize.get', side_effect=lambda key, default='': {
            'GY_STRM_BASE_URL': 'http://synthetic.invalid', 'STRM_ROOT': '/synthetic/strm',
        }.get(key, default)), patch('app.modules.scheduler.get_scheduler') as scheduler:
            trigger = scheduler.return_value.trigger
            for receipt in ({'ok': True, 'queued': True}, {'ok': False, 'skipped': True}):
                with self.subTest(receipt=receipt):
                    trigger.return_value = receipt
                    self.assertEqual(self._reorganize()["warnings"], [])
            trigger.side_effect = RuntimeError('synthetic queue failure')
            warnings = self._reorganize()["warnings"]
            self.assertIn('STRM 联动启动失败', '；'.join(warnings))
            trigger.reset_mock()
            self.rules.link_strm = False
            self.assertEqual(self.service._run_post_actions(items=[], rules=self.rules, transitions=[]), [])
            trigger.assert_not_called()

    def test_correction_incremental_creates_moves_and_retires_only_selected_strm(self):
        from app.modules.strm import STRM_SUBDIR, sync_strm_incremental

        self.rules.link_strm = True
        outcomes = []
        batches = []
        paged_directory_ids = []
        with tempfile.TemporaryDirectory() as root:
            def submit(_trigger, **options):
                changes = options["organize_changes"]
                batches.append(changes)
                self.assertEqual(options["sync_mode"], "fast")
                # 允许精准分页核对，仍禁止退回全量目录读取。
                with (
                    patch.object(self.cloud, "list_dir", side_effect=AssertionError("不应全量扫描")),
                    patch.object(self.cloud, "_iter_directory_pages", wraps=self.cloud._iter_directory_pages) as pages,
                ):
                    for source_id in options["selected_source_ids"]:
                        result = sync_strm_incremental(
                            source_id, changes, "http://synthetic.invalid", root,
                            client=cast(GuangYaClient, self.cloud),
                        )
                        self.assertFalse(result["fallback_required"], result)
                        outcomes.append(result)
                paged_directory_ids.append([call.args[0] for call in pages.call_args_list])
                return {"ok": True}

            def archive_chain():
                chain = []
                directory_id = self.cloud.nodes["video"].parent_id
                while directory_id != "0":
                    chain.append(directory_id)
                    directory_id = self.cloud.nodes[directory_id].parent_id
                return list(reversed(chain))

            with patch("app.modules.organize.get", side_effect=lambda key, default="": {
                "GY_STRM_BASE_URL": "http://synthetic.invalid", "STRM_ROOT": root,
            }.get(key, default)), patch("app.modules.scheduler.get_scheduler") as scheduler:
                scheduler.return_value.trigger.side_effect = submit
                self.assertEqual(self._reorganize()["warnings"], [])
                first = list((Path(root) / STRM_SUBDIR).rglob("*.strm"))
                self.assertEqual(len(first), 1)
                original_archive = archive_chain()
                self.assertEqual(len(original_archive), 4)
                # 改分类后重新整理，同 file_id 旧路径应退休，只有新路径留下。
                self.rules.year_split = True
                self.assertEqual(self._reorganize()["warnings"], [])
                current = list((Path(root) / STRM_SUBDIR).rglob("*.strm"))
                self.assertEqual(len(current), 1)
                self.assertNotEqual(current, first)
                self.assertFalse(first[0].exists())
                current_archive = archive_chain()
                self.assertEqual(len(current_archive), 5)
                self.assertEqual((original_archive[0], current_archive[0]), ("target", "target"))
                result = self.service.return_to_source(
                    self.log_id, "return-incremental", self.service.detail(self.log_id)["version"],
                )
                self.assertEqual(result["warnings"], [])
                self.assertEqual(paged_directory_ids, [[], original_archive, current_archive])
                self.assertEqual(list((Path(root) / STRM_SUBDIR).rglob("*.strm")), [])
                self.assertEqual(strm_repo.list_strm_index("guangya:target"), [])
                self.assertEqual(batches[-1][0]["action"], "remove")
                self.assertTrue(self.cloud.file_info("video"))
            self.assertTrue(all(item["scanned_files"] == 0 for item in outcomes))

    def test_pending_upsert_is_superseded_when_return_happens_before_sync(self):
        self.rules.link_strm = True
        def submit(_trigger, **options):
            strm_repo.enqueue_strm_change_targets(options["organize_changes"])
            return {"ok": True, "queued": True}
        with patch("app.modules.organize.get", side_effect=lambda key, default="": {
            "GY_STRM_BASE_URL": "http://synthetic.invalid", "STRM_ROOT": "/synthetic/strm",
        }.get(key, default)), patch("app.modules.scheduler.get_scheduler") as scheduler:
            scheduler.return_value.trigger.side_effect = submit
            self.assertEqual(self._reorganize()["warnings"], [])
            result = self.service.return_to_source(
                self.log_id, "return-pending", self.service.detail(self.log_id)["version"],
            )
            self.assertEqual(result["warnings"], [])
        with db.get_conn() as conn:
            changes = [item for row in conn.execute("SELECT pending_changes_json FROM strm_change_queue")
                       for item in json.loads(row[0])]
        self.assertEqual([(row["source_id"], row["file_id"], row["action"]) for row in changes],
                         [("target", "video", "remove")])

    def test_revert_between_sources_preserves_both_scopes_and_final_identity(self):
        self.rules.link_strm = True
        self.strm_sources.append({"id": "incoming", "name": "Incoming"})
        with patch("app.modules.organize.get", side_effect=lambda key, default="": {
            "GY_STRM_BASE_URL": "http://synthetic.invalid", "STRM_ROOT": "/synthetic/strm",
        }.get(key, default)), patch("app.modules.scheduler.get_scheduler") as scheduler:
            scheduler.return_value.trigger.return_value = {"ok": True, "queued": True}
            self.assertEqual(self._reorganize()["warnings"], [])
            first = scheduler.return_value.trigger.call_args.kwargs["organize_changes"]
            self.assertEqual({(row["source_id"], row["action"]) for row in first},
                             {("incoming", "remove"), ("target", "upsert")})
            result = self.service.revert_latest(
                self.log_id, "revert-scopes", self.service.detail(self.log_id)["version"],
            )
            self.assertEqual(result["warnings"], [])
            after = scheduler.return_value.trigger.call_args.kwargs["organize_changes"]
            self.assertEqual({(row["source_id"], row["action"]) for row in after},
                             {("incoming", "upsert"), ("target", "remove")})
            self.assertTrue(all(row["name"] == "Original.S01E01.mkv" for row in after))

    def test_batch_corrections_keep_each_files_incremental_target(self):
        from tests.test_logs_batch_correction import _OfflineScraper

        self.service.scraper = cast(TMDBScraper, _OfflineScraper())
        self.service.organizer.scraper = self.service.scraper
        self.rules.link_strm = True
        first_id = self.log_id
        self.cloud.add("video-2", "leaf", "Original.S01E02.mkv")
        self.log_id = db.add_organize_log(
            source="guangya", original_path="Synthetic source/Season 1", new_path="",
            file_id="video-2", status="skipped", source_dir_id="source",
            original_parent_id="leaf", original_name="Original.S01E02.mkv",
            current_parent_id="leaf", current_name="Original.S01E02.mkv",
            media_type="tv", title="Original", legacy_incomplete=False,
        )
        self._add_item("video-2", "video")
        entries = [{"log_id": log_id, "expected_version": self.service.detail(log_id)["version"],
                    "operation_token": f"batch-incremental-{log_id}"} for log_id in (first_id, self.log_id)]
        candidate = {"tmdb_id": "4242", "media_type": "tv"}
        preview = self.service.preview_batch(entries, candidate)
        def submit(_trigger, **options):
            self.assertEqual(options["selected_source_ids"], ["target"])
            strm_repo.enqueue_strm_change_targets(options["organize_changes"])
            return {"ok": True, "queued": True}
        with patch("app.modules.organize.get", side_effect=lambda key, default="": {
            "GY_STRM_BASE_URL": "http://synthetic.invalid", "STRM_ROOT": "/synthetic/strm",
        }.get(key, default)), patch("app.modules.scheduler.get_scheduler") as scheduler:
            scheduler.return_value.trigger.side_effect = submit
            result = self.service.run_batch("reorganize", entries, candidate=candidate,
                                            preview_digest=preview["preview_digest"])
        self.assertTrue(result["success"], result)
        with db.get_conn() as conn:
            changes = [item for row in conn.execute("SELECT pending_changes_json FROM strm_change_queue")
                       for item in json.loads(row[0])]
        self.assertEqual({row["file_id"] for row in changes}, {"video", "video-2"})
        self.assertTrue(all(row["action"] == "upsert" for row in changes))

    def test_unknown_source_ancestry_does_not_turn_completed_move_into_full_scan(self):
        self.rules.link_strm = True
        # 上游详情读不出祖先，但操作涉及的文件/父目录本身可正常核验。
        original_info = self.cloud.file_info
        with patch.object(self.cloud, "file_info", side_effect=lambda key:
                          None if key == "incoming" else original_info(key)), patch(
            "app.modules.scheduler.get_scheduler",
        ) as scheduler:
            result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertIn("STRM/Jellyfin 后处理未受理", "；".join(result["warnings"]))
        scheduler.assert_not_called()

    def test_reorganize_after_return_cleans_restored_source_and_can_return_again(self):
        self._reorganize()
        self.service.return_to_source(self.log_id, 'return-first', self.service.detail(self.log_id)['version'])
        restored_leaf = self.cloud.nodes['video'].parent_id
        restored_source = self.cloud.nodes[restored_leaf].parent_id
        self.assertTrue(self._reorganize()['success'])
        self.assertNotIn(restored_leaf, self.cloud.nodes)
        self.assertNotIn(restored_source, self.cloud.nodes)
        self.assertTrue(self.service.return_to_source(
            self.log_id, 'return-second', self.service.detail(self.log_id)['version'],
        )['success'])
        leaf = self.cloud.file_info(self.cloud.nodes['video'].parent_id)
        assert leaf is not None
        self.assertEqual(leaf.name, 'Season 1')
        file_info_result_3 = self.cloud.file_info(leaf.parent_id)
        assert file_info_result_3 is not None
        self.assertEqual(file_info_result_3.name, 'Synthetic source')

    def test_failed_request_does_not_recover_when_remote_member_changed_after_move(self):
        request_id, _ = self._staging()
        download_requests_repo.update_download_request(request_id, organize_started=-1, organize_status='failed')
        move = self.cloud.move
        def changed_after_move(ids, parent):
            result = move(ids, parent)
            self.cloud.nodes['video'].etag = 'external-content-change'
            return result
        with patch.object(self.cloud, 'move', side_effect=changed_after_move):
            self.assertTrue(self._reorganize()['success'])
        get_download_request_result = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result is not None
        self.assertEqual(get_download_request_result['organize_started'], -1)
        self.assertIn('source', self.cloud.nodes)

    def test_return_restores_audited_deleted_directories_when_provider_rejects_old_ids(self):
        self._reorganize()
        read = self.cloud.file_info

        def reject_deleted(file_id):
            if file_id not in self.cloud.nodes:
                raise GuangYaReadRejected("file_info", code="149")
            return read(file_id)

        with patch.object(self.cloud, "file_info", side_effect=reject_deleted):
            result = self.service.return_to_source(
                self.log_id, "return-provider-149", self.service.detail(self.log_id)["version"],
            )
        self.assertTrue(result["success"])
        leaf = self.cloud.nodes[self.cloud.nodes["video"].parent_id]
        parent = self.cloud.nodes[leaf.parent_id]
        self.assertEqual((leaf.name, parent.name, parent.parent_id),
                         ("Season 1", "Synthetic source", "incoming"))

    def test_restore_read_rejection_never_bypasses_parent_or_receipt_proofs(self):
        self._reorganize()
        read, listing = self.cloud.file_info, self.cloud.list_dir
        original_parent = self.cloud.nodes["video"].parent_id
        count = self.cloud.directory_sequence
        for case in ("other_code", "parent_info", "parent_list", "invalid_receipt"):
            with self.subTest(case=case):
                if case == "invalid_receipt":
                    with db.get_conn() as conn:
                        conn.execute("UPDATE organize_delete_audit SET status='failed' WHERE file_id='leaf'")

                def reject(file_id, scenario=case):
                    if file_id not in self.cloud.nodes or (scenario == "parent_info" and file_id == "incoming"):
                        raise GuangYaReadRejected("file_info", code="101" if scenario == "other_code" else "149")
                    return read(file_id)

                def reject_list(file_id, scenario=case):
                    if scenario == "parent_list" and file_id == "incoming":
                        raise GuangYaReadRejected("list_dir", code="149")
                    return listing(file_id)

                with (
                    patch.object(self.cloud, "file_info", side_effect=reject),
                    patch.object(self.cloud, "list_dir", side_effect=reject_list),
                    self.assertRaises(GuangYaReadRejected),
                ):
                    self.service.return_to_source(
                        self.log_id, f"blocked-{case}", self.service.detail(self.log_id)["version"],
                    )
                self.assertEqual(self.cloud.directory_sequence, count)
                self.assertEqual(self.cloud.nodes["video"].parent_id, original_parent)

    def test_restore_still_rejects_audited_directory_moved_by_external_actor(self):
        self._reorganize()
        self.cloud.add("elsewhere", "0", "Other", is_dir=True)
        self.cloud.add("source", "elsewhere", "Synthetic source", is_dir=True)
        count = self.cloud.directory_sequence
        with self.assertRaisesRegex(RuntimeError, "外部移动或改名"):
            self.service.return_to_source(
                self.log_id, "externally-restored", self.service.detail(self.log_id)["version"],
            )
        self.assertEqual(self.cloud.directory_sequence, count)
        self.assertEqual(self.cloud.nodes["source"].parent_id, "elsewhere")

    def test_return_reuses_persisted_restore_receipt_after_file_failure(self):
        self._reorganize()
        self.cloud.fail_move = True
        with self.assertRaisesRegex(RuntimeError, 'synthetic move failure'):
            self.service.return_to_source(self.log_id, 'first-return', self.service.detail(self.log_id)['version'])
        created_count = self.cloud.directory_sequence
        self.cloud.fail_move = False
        self.assertTrue(self.service.return_to_source(
            self.log_id, 'retry-return', self.service.detail(self.log_id)['version'],
        )['success'])
        self.assertEqual(self.cloud.directory_sequence, created_count)

    def test_return_rejects_same_name_directory_without_restore_receipt(self):
        self._reorganize()
        self.cloud.add('external', 'incoming', 'Synthetic source', is_dir=True)
        before = self.cloud.nodes['video'].parent_id
        with self.assertRaisesRegex(RuntimeError, '同名'):
            self.service.return_to_source(self.log_id, 'collision', self.service.detail(self.log_id)['version'])
        self.assertEqual(self.cloud.nodes['video'].parent_id, before)
        self.assertEqual(self.cloud.list_dir('external'), [])

    def test_failed_cleanup_keeps_existing_original_directory_returnable_without_recreation(self):
        self.cloud.fail_delete = 'leaf'
        self._reorganize()
        self.assertIn('leaf', self.cloud.nodes)
        count = self.cloud.directory_sequence
        self.assertTrue(self.service.return_to_source(
            self.log_id, 'return-retained', self.service.detail(self.log_id)['version'],
        )['success'])
        self.assertEqual(self.cloud.nodes['video'].parent_id, 'leaf')
        self.assertEqual(self.cloud.directory_sequence, count)

    def test_return_never_builds_without_successful_complete_delete_receipt(self):
        self._reorganize()
        with db.get_conn() as conn:
            conn.execute("UPDATE organize_delete_audit SET file_name='空目录 leaf',parent_id='' WHERE file_id='leaf'")
        count = self.cloud.directory_sequence
        with self.assertRaisesRegex(RuntimeError, '清理凭据'):
            self.service.return_to_source(self.log_id, 'incomplete', self.service.detail(self.log_id)['version'])
        self.assertEqual(self.cloud.directory_sequence, count)

    def test_unknown_restore_response_is_not_replayed_or_adopted_by_name(self):
        self._reorganize()
        create = self.cloud.create_dir
        def lose_response(name, parent):
            create(name, parent)
            raise TimeoutError('unknown create')
        with (
            patch.object(self.cloud, 'create_dir', side_effect=lose_response),
            self.assertRaisesRegex(TimeoutError, 'unknown create'),
        ):
            self.service.return_to_source(self.log_id, 'lost-create', self.service.detail(self.log_id)['version'])
        count = self.cloud.directory_sequence
        with self.assertRaisesRegex(RuntimeError, '结果未知'):
            self.service.return_to_source(self.log_id, 'retry-create', self.service.detail(self.log_id)['version'])
        self.assertEqual(self.cloud.directory_sequence, count)

    def test_stale_version_cannot_create_restore_directories(self):
        version = self.service.detail(self.log_id)['version']
        self._reorganize()
        count = self.cloud.directory_sequence
        with self.assertRaisesRegex(RuntimeError, '版本'):
            self.service.return_to_source(self.log_id, 'stale', version)
        self.assertEqual(self.cloud.directory_sequence, count)

    def test_failed_request_recovers_only_after_actual_success_and_empty_source(self):
        request_id, token = self._staging()
        download_requests_repo.update_download_request(request_id, organize_started=-1, organize_status='failed', organize_error='move failed')
        result = self._reorganize()
        self.assertTrue(result['success'])
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row['organize_status'], row['organize_started'], row['organize_error']), ('completed', 1, ''))
        get_organize_confirmation_result = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result is not None
        self.assertEqual(get_organize_confirmation_result['status'], 'completed')
        self.assertEqual(row['gy_staging_cleanup_status'], 'completed')
        self.assertEqual(self.cloud.deleted, ['leaf', 'source'])

    def test_failed_request_with_no_confirmation_recovers_and_cleans_source(self):
        request_id, token = self._staging()
        with db.get_conn() as conn:
            conn.execute('DELETE FROM organize_confirmations WHERE token=?', (token,))
        download_requests_repo.update_download_request(request_id, organize_started=-1, organize_status='failed')
        self.assertTrue(self._reorganize()['success'])
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row['organize_status'], row['organize_started'], row['gy_staging_cleanup_status']),
                         ('completed', 1, 'completed'))

    def test_failed_request_keeps_failure_when_unlogged_file_remains(self):
        request_id, _ = self._staging()
        download_requests_repo.update_download_request(request_id, organize_started=-1, organize_status='failed')
        self.cloud.add('unlogged', 'leaf', 'unlogged.mkv')
        self.assertTrue(self._reorganize()['success'])
        get_download_request_result_2 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_2 is not None
        self.assertEqual(get_download_request_result_2['organize_status'], 'failed')
        self.assertIn('source', self.cloud.nodes)
        self.assertIn('unlogged', self.cloud.nodes)

    def test_request_cancelled_during_reorganize_is_not_resurrected(self):
        request_id, _ = self._staging()
        download_requests_repo.update_download_request(request_id, organize_started=-1, organize_status='failed')
        move = self.cloud.move
        def cancel_after_move(ids, parent):
            result = move(ids, parent)
            download_requests_repo.update_download_request(request_id, status='cancelled')
            return result
        with patch.object(self.cloud, 'move', side_effect=cancel_after_move):
            self.assertTrue(self._reorganize()['success'])
        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row['status'], row['organize_status'], row['organize_started']), ('cancelled', 'failed', -1))
        self.assertIn('source', self.cloud.nodes)

    def test_permanent_source_root_is_preserved_but_empty_child_is_cleaned(self):
        self.permanent_sources.append({"id": "source", "name": "Synthetic source"})
        self._reorganize()
        self.assertEqual(self.cloud.deleted, ["leaf"])
        self.assertIn("source", self.cloud.nodes)

    def test_source_added_to_permanent_config_during_cleanup_is_preserved(self):
        add_audit = db.add_organize_delete_audit

        def configure_source_after_intent(**fields):
            audit_id = add_audit(**fields)
            if fields["trigger"] == "empty_dir_cleanup" and fields["file_id"] == "source":
                self.permanent_sources.append({"id": "source", "name": "Synthetic source"})
            return audit_id

        with (
            patch("app.modules.organize.get", side_effect=self._config),
            patch.object(db, "add_organize_delete_audit", side_effect=configure_source_after_intent),
        ):
            result = self._reorganize()

        self.assertTrue(result["success"])
        self.assertEqual(self.cloud.nodes["video"].parent_id, result["target_dir_id"])
        self.assertEqual(self.cloud.deleted, ["leaf"])
        self.assertIn("source", self.cloud.nodes)
        with db.get_conn() as conn:
            audit = conn.execute(
                "SELECT status FROM organize_delete_audit WHERE file_id='source'"
            ).fetchone()
        assert audit is not None
        self.assertEqual(audit["status"], "blocked")

    def test_disabled_cleanup_retains_all_source_directories(self):
        self.rules.clean_empty = False
        self.assertTrue(self._reorganize()["success"])
        self.assertEqual(self.cloud.deleted, [])

    def test_remaining_unselected_file_preserves_source_tree(self):
        self.cloud.add("unselected", "leaf", "readme.txt")
        self.assertTrue(self._reorganize()["success"])
        self.assertEqual(self.cloud.deleted, [])
        self.assertIn("unselected", self.cloud.nodes)

    def test_all_companions_are_moved_before_source_cleanup(self):
        self.cloud.add("subtitle", "leaf", "Original.S01E01.zh.srt")
        self._add_item("subtitle", "subtitle")
        result = self._reorganize()
        self.assertEqual(self.cloud.nodes["subtitle"].parent_id, result["target_dir_id"])
        self.assertEqual(self.cloud.deleted, ["leaf", "source"])

    def test_move_failure_never_cleans_source_or_closes_confirmation(self):
        self._staging()
        self.cloud.fail_move = True
        with self.assertRaisesRegex(RuntimeError, "synthetic move failure"):
            self._reorganize()
        self.assertIn("source", self.cloud.nodes)
        self.assertIn("leaf", self.cloud.nodes)
        self.assertEqual(self.cloud.nodes["video"].parent_id, "leaf")
        get_organize_confirmation_result_2 = organize_confirmations_repo.get_organize_confirmation("bug1-confirmation")
        assert get_organize_confirmation_result_2 is not None
        self.assertEqual(get_organize_confirmation_result_2["status"], "expired")

    def test_scan_failure_retains_source_without_rolling_back_success(self):
        self.cloud.fail_empty_scan = "leaf"
        result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertTrue(result["warnings"])
        self.assertEqual(self.cloud.deleted, [])
        get_organize_log_result_3 = db.get_organize_log(self.log_id)
        assert get_organize_log_result_3 is not None
        self.assertEqual(get_organize_log_result_3["status"], "success")

    def test_delete_failure_is_audited_and_does_not_roll_back_reorganize(self):
        result, delete = self._client_directory_delete("fs_delete_empty", {"code": 409, "message": "目录禁止回收"})
        leaf = self.cloud.nodes["leaf"]
        delete.assert_called_once_with("leaf", expected_etag=leaf.etag, expected_updated_at=leaf.updated_at)
        self.assertTrue(result["success"])
        self.assertIn("目录禁止回收", " ".join(result["warnings"]))
        self.assertEqual(self.cloud.deleted, [])
        self.assertEqual(self.cloud.nodes["video"].parent_id, result["target_dir_id"])
        with db.get_conn() as conn:
            audit, = conn.execute("SELECT status,error FROM organize_delete_audit WHERE file_id='leaf'")
        self.assertEqual(audit["status"], "failed")
        self.assertIn("目录禁止回收", audit["error"])

    def _client_directory_delete(self, method, response):
        from unittest.mock import Mock

        provider = GuangYaClient(token_file=self.test_db_path.with_name("offline-delete.json"))
        self.addCleanup(provider.close)
        delete = Mock(side_effect=[response])
        with (
            patch.object(provider, "_raw", SimpleNamespace(**{method: delete})),
            patch.object(provider, "file_info", side_effect=self.cloud.file_info),
            patch.object(provider, "list_dir", side_effect=self.cloud.list_dir),
            patch.object(self.cloud, "delete_empty_directory", provider.delete_empty_directory),
        ):
            return self._reorganize(), delete

    def test_guarded_directory_delete_rejection_is_definitive(self):
        result, delete = self._client_directory_delete("fs_delete", {"code": 409, "message": "目录禁止回收"})
        delete.assert_called_once_with(["leaf"])
        self.assertTrue(result["success"])
        self.assertIn("目录禁止回收", " ".join(result["warnings"]))
        with db.get_conn() as conn:
            audit, = conn.execute("SELECT status FROM organize_delete_audit WHERE file_id='leaf'")
        self.assertEqual(audit["status"], "failed")

    def test_directory_delete_timeout_is_not_a_rejection(self):
        result, delete = self._client_directory_delete("fs_delete_empty", TimeoutError("409"))
        delete.assert_called_once()
        self.assertTrue(result["success"])
        self.assertIn("待人工核对", " ".join(result["warnings"]))
        with db.get_conn() as conn:
            audit, = conn.execute("SELECT status,error FROM organize_delete_audit WHERE file_id='leaf'")
        self.assertEqual(audit["status"], "interrupted")
        self.assertIn("超时", audit["error"])

    def test_unconfirmed_directory_delete_keeps_archive_and_requires_review_without_retry(self):
        self.cloud.fail_delete = "leaf"
        with patch.object(self.cloud, "delete_empty_directory", wraps=self.cloud.delete_empty_directory) as delete:
            result = self._reorganize()
        delete.assert_called_once()
        self.assertTrue(result["success"])
        self.assertIn("待人工核对", " ".join(result["warnings"]))
        self.assertEqual(self.cloud.deleted, [])
        self.assertEqual(self.cloud.nodes["video"].parent_id, result["target_dir_id"])
        with db.get_conn() as conn:
            audit, = conn.execute("SELECT status,error FROM organize_delete_audit WHERE file_id='leaf'")
        self.assertEqual(audit["status"], "interrupted")
        self.assertIn("勿重复提交", audit["error"])

    def test_staging_confirmation_is_closed_before_safe_cleanup(self):
        request_id, token = self._staging()
        result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertEqual(self.cloud.deleted, ["leaf", "source"])
        confirmation = organize_confirmations_repo.get_organize_confirmation(token)
        assert confirmation is not None
        self.assertEqual(confirmation["status"], "completed")
        receipt = json.loads(confirmation["result_json"])
        self.assertEqual(receipt["previous_confirmation"]["status"], "expired")
        self.assertEqual(receipt["_downstream"], {
            "strm": "未启用", "media_refresh": "未触发", "partial": False, "error": "",
        })
        request = download_requests_repo.get_download_request(request_id)
        assert request is not None
        self.assertEqual((request["organize_status"], request["gy_staging_cleanup_status"]),
                         ("completed", "completed"))
        with db.get_conn() as conn:
            states = conn.execute("SELECT status FROM download_staging_reconcile").fetchall()
        self.assertEqual([row["status"] for row in states], ["completed"])

    def test_unresolved_staging_confirmation_blocks_generic_cleanup(self):
        request_id, token = self._staging(status="pending", extra_files=[{
            "file_id": "not-reorganized", "parent_id": "leaf", "size": 100,
        }])
        result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertEqual(self.cloud.deleted, [])
        get_organize_confirmation_result_3 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_3 is not None
        self.assertEqual(get_organize_confirmation_result_3["status"], "pending")
        get_download_request_result_3 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_3 is not None
        self.assertEqual(get_download_request_result_3["organize_status"], "requires_manual")

    def test_disabled_staging_cleanup_still_closes_confirmation_and_request(self):
        self.rules.clean_empty = False
        request_id, token = self._staging()
        self.assertTrue(self._reorganize()["success"])
        self.assertEqual(self.cloud.deleted, [])
        get_organize_confirmation_result_4 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_4 is not None
        self.assertEqual(get_organize_confirmation_result_4["status"], "completed")
        request = download_requests_repo.get_download_request(request_id)
        assert request is not None
        self.assertEqual(request["organize_status"], "completed")
        self.assertEqual(request["gy_staging_cleanup_status"], "skipped")

    def test_completed_staging_without_confirmation_uses_existing_safe_cleanup(self):
        request_id, token = self._staging()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_confirmations WHERE token=?", (token,))
        download_requests_repo.update_download_request(request_id, organize_status="completed")
        self.assertTrue(self._reorganize()["success"])
        self.assertEqual(self.cloud.deleted, ["leaf", "source"])
        get_download_request_result_4 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_4 is not None
        self.assertEqual(get_download_request_result_4["gy_staging_cleanup_status"], "completed")

    def test_completed_staging_with_already_completed_confirmation_is_cleaned(self):
        request_id, token = self._staging(status="completed")
        organize_confirmations_repo.update_organize_confirmation(token, result_json=json.dumps({"moved": 1, "failed": 0}))
        download_requests_repo.update_download_request(request_id, organize_status="completed")
        self.assertTrue(self._reorganize()["success"])
        self.assertEqual(self.cloud.deleted, ["leaf", "source"])
        get_organize_confirmation_result_5 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_5 is not None
        self.assertEqual(get_organize_confirmation_result_5["status"], "completed")
        get_download_request_result_5 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_5 is not None
        self.assertEqual(get_download_request_result_5["gy_staging_cleanup_status"], "completed")

    def test_manual_staging_without_confirmation_evidence_is_not_force_completed(self):
        request_id, token = self._staging()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_confirmations WHERE token=?", (token,))
        self.assertTrue(self._reorganize()["success"])
        self.assertEqual(self.cloud.deleted, [])
        request = download_requests_repo.get_download_request(request_id)
        assert request is not None
        self.assertEqual((request["organize_status"], request["gy_staging_cleanup_status"]),
                         ("requires_manual", "retained"))

    def test_source_inside_staging_cannot_bypass_confirmation_protection(self):
        request_id, token = self._staging()
        with db.get_conn() as conn:
            conn.execute("UPDATE organize_log SET source_dir_id='leaf' WHERE id=?", (self.log_id,))
        self.assertTrue(self._reorganize()["success"])
        self.assertEqual(self.cloud.deleted, [])
        get_organize_confirmation_result_6 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_6 is not None
        self.assertEqual(get_organize_confirmation_result_6["status"], "expired")
        get_download_request_result_6 = download_requests_repo.get_download_request(request_id)
        assert get_download_request_result_6 is not None
        self.assertEqual(get_download_request_result_6["organize_status"], "requires_manual")

    def test_unsupported_safe_delete_preserves_directories_and_success(self):
        self.cloud.supports_guarded_empty_directory_delete = False
        result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertTrue(result["warnings"])
        self.assertEqual(self.cloud.deleted, [])
        get_organize_log_result_4 = db.get_organize_log(self.log_id)
        assert get_organize_log_result_4 is not None
        self.assertEqual(get_organize_log_result_4["status"], "success")

    def test_failed_business_commit_does_not_run_cleanup_or_confirmation_hook(self):
        self._staging()
        self.assertTrue(db.update_organize_log(
            self.log_id, release_parse_json=json.dumps({"recognition_parent_path": "Synthetic source/Season 1"}),
        ))
        # 在实际 SQLite 结算时模拟更新未命中，保留领取、文件移动与补偿的正常路径。
        with db.get_conn() as conn:
            conn.execute("""
                CREATE TRIGGER reject_reorganize_success BEFORE UPDATE OF status ON organize_log
                WHEN OLD.status='reorganizing' AND NEW.status='success' AND NEW.operation_type='reorganize'
                BEGIN SELECT RAISE(IGNORE); END
            """)
        try:
            with patch(
                "app.repositories.organize_history.reconcile_reorganized_confirmations",
            ) as hook, self.assertRaisesRegex(RuntimeError, "重整业务结果未能持久化"):
                self._reorganize()
        finally:
            with db.get_conn() as conn:
                conn.execute("DROP TRIGGER reject_reorganize_success")
        hook.assert_not_called()
        self.assertNotIn("source", self.cloud.deleted)
        self.assertNotIn("leaf", self.cloud.deleted)
        self.assertEqual(self.cloud.nodes["video"].parent_id, "leaf")
        self.assertEqual(self.cloud.nodes["video"].name, "Original.S01E01.mkv")
        self.assertEqual(self.service.detail(self.log_id)["status"], "failed")
        with db.get_conn() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM tmdb_lock WHERE raw_name=? AND parent_path=?",
                ("Original.S01E01.mkv", "Synthetic source/Season 1"),
            ).fetchone())
        get_organize_confirmation_result_7 = organize_confirmations_repo.get_organize_confirmation("bug1-confirmation")
        assert get_organize_confirmation_result_7 is not None
        self.assertEqual(get_organize_confirmation_result_7["status"], "expired")

    def test_confirmation_hook_failure_preserves_source_and_reports_warning(self):
        with patch(
            "app.repositories.organize_history.reconcile_reorganized_confirmations",
            side_effect=RuntimeError("synthetic hook failure"),
        ):
            result = self._reorganize()
        self.assertTrue(result["success"])
        self.assertTrue(result["warnings"])
        self.assertEqual(self.cloud.deleted, [])
        get_organize_log_result_5 = db.get_organize_log(self.log_id)
        assert get_organize_log_result_5 is not None
        self.assertEqual(get_organize_log_result_5["status"], "success")


class OrganizeCleanupCancellationTests(IsolatedDatabaseTestCase):
    def _fixture(self):
        cloud = _Cloud()
        cloud.add("empty-a", "leaf", "Empty A", is_dir=True)
        cloud.add("empty-b", "leaf", "Empty B", is_dir=True)
        rules = OrganizeRules(
            target_dir_id="target", small_file_mb=0, region_split=False, year_split=False,
            clean_empty=True, link_strm=False, notify_enabled=False, library_notify=False,
            media_info_enabled=False, media_probe_enabled=False,
        )
        scraper = _Scraper()
        organizer = Organizer(
            client=cast(GuangYaClient, cloud),
            scraper=FixedMatchScraper(
                cast(TMDBScraper, scraper), scraper.match_from_tmdb("4242", "tv"),
                scraper.get_detail("4242", "tv"),
            ),
        )
        self.addCleanup(organizer.close)
        return cloud, organizer, rules

    def test_move_creates_the_archive_receipt_and_recycles_release_promos_in_the_same_run(self):
        cloud, organizer, rules = self._fixture()
        marker = "【更多无水印高品质资源请访问 www.Butailing.com】" * 2
        promos = {"ad-doc": "DOC", "ad-mkv": "MKV", "ad-mp4": "MP4"}
        for file_id, ext in promos.items():
            cloud.add(file_id, "leaf", f"{marker}.{ext}")

        def recycle_files(file_ids):
            for file_id in file_ids:
                self.assertIn(file_id, promos)
                self.assertEqual(cloud.nodes.pop(file_id).parent_id, "leaf")
                cloud._touch("leaf")
            return True

        with patch.object(cloud, "delete", side_effect=recycle_files):
            _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
        self.assertEqual((stats["moved"], stats["need_confirm"], stats["failed"]), (1, 0, 0))
        self.assertEqual(stats["promo_files_recycled"], 3)
        self.assertNotIn("leaf", cloud.nodes)
        self.assertIn("source", cloud.nodes)
        self.assertNotEqual(cloud.nodes["video"].parent_id, "leaf")

    def test_cleanup_cancel_boundaries_preserve_remaining_dirs_and_retry(self):
        for grouping in (True, False):
            for stop_at in ("none", "after_move", "first_cleanup"):
                with self.subTest(grouping=grouping, stop_at=stop_at), isolated_test_database():
                    cloud, organizer, rules = self._fixture()
                    cancel = threading.Event()
                    original_move = cloud.move
                    original_delete = cloud.delete_empty_directory
                    original_list = cloud.list_dir
                    reads_after_cancel = []

                    def move(ids, parent):
                        result = original_move(ids, parent)
                        if stop_at == "after_move":
                            cancel.set()
                        return result

                    def delete(directory_id, **kwargs):
                        result = original_delete(directory_id, **kwargs)
                        if stop_at == "first_cleanup" and len(cloud.deleted) == 1:
                            cancel.set()
                        return result

                    def list_dir(directory_id):
                        if cancel.is_set():
                            reads_after_cancel.append(directory_id)
                        return original_list(directory_id)

                    with patch.object(cloud, "move", side_effect=move), patch.object(
                        cloud, "delete_empty_directory", side_effect=delete,
                    ), patch.object(cloud, "list_dir", side_effect=list_dir):
                        _, stats = organizer.organize(
                            "source", rules, dry_run=False, post_actions=False,
                            cancel_event=cancel, group_pipeline=grouping,
                        )
                    expected_deleted = {
                        "none": ["empty-a", "empty-b", "leaf"],
                        "after_move": [], "first_cleanup": ["empty-a"],
                    }[stop_at]
                    self.assertEqual(cloud.deleted, expected_deleted)
                    self.assertEqual(stats.get("empty_dirs_cleaned", 0), len(expected_deleted))
                    self.assertEqual(stats["moved"], 1)
                    self.assertEqual(stats["failed"], 0)
                    self.assertEqual(stats["stopped"], int(stop_at != "none"))
                    self.assertEqual(reads_after_cancel, [])
                    self.assertNotEqual(cloud.nodes["video"].parent_id, "leaf")
                    for directory_id in {"empty-a", "empty-b", "leaf"} - set(expected_deleted):
                        self.assertIn(directory_id, cloud.nodes)
                    if grouping:
                        self.assertEqual([row["status"] for row in stats["source_groups"]],
                                         ["completed" if stop_at == "none" else "stopped"])

                    # 重试只收尾保留的空目录，不重放已经成功的媒体移动。
                    cancel.clear()
                    with patch.object(cloud, "move", wraps=original_move) as move_again:
                        _, retry = organizer.organize(
                            "source", rules, dry_run=False, post_actions=False,
                            cancel_event=cancel, group_pipeline=grouping,
                        )
                    move_again.assert_not_called()
                    self.assertEqual(retry["moved"], 0)
                    self.assertEqual(retry["stopped"], 0)
                    self.assertEqual(cloud.deleted, ["empty-a", "empty-b", "leaf"])
                    self.assertTrue({"source", "incoming", "target", "video"} <= cloud.nodes.keys())

    def test_cleanup_rechecks_cancel_after_reads_and_audit_before_provider(self):
        for grouping in (True, False):
            for stop_at in ("file_info", "audit_intent"):
                with self.subTest(grouping=grouping, stop_at=stop_at), isolated_test_database():
                    cloud, organizer, rules = self._fixture()
                    cancel = threading.Event()
                    original_info = cloud.file_info
                    original_audit = db.add_organize_delete_audit

                    def file_info(file_id):
                        result = original_info(file_id)
                        if stop_at == "file_info" and file_id == "empty-a" and cloud.nodes["video"].parent_id != "leaf":
                            cancel.set()
                        return result

                    def add_audit(**fields):
                        audit_id = original_audit(**fields)
                        if stop_at == "audit_intent" and fields.get("trigger") == "empty_dir_cleanup":
                            cancel.set()
                        return audit_id

                    with patch.object(cloud, "file_info", side_effect=file_info), patch.object(
                        db, "add_organize_delete_audit", side_effect=add_audit,
                    ), patch.object(cloud, "delete_empty_directory", wraps=cloud.delete_empty_directory) as delete:
                        _, stats = organizer.organize(
                            "source", rules, dry_run=False, post_actions=False,
                            cancel_event=cancel, group_pipeline=grouping,
                        )
                    delete.assert_not_called()
                    self.assertEqual((stats["moved"], stats["stopped"], stats["failed"]), (1, 1, 0))
                    self.assertEqual(stats.get("empty_dir_cleanup_failed", 0), 0)
                    self.assertTrue({"empty-a", "empty-b", "leaf"} <= cloud.nodes.keys())
                    with db.get_conn() as conn:
                        audits = conn.execute("SELECT status FROM organize_delete_audit").fetchall()
                    self.assertEqual([row["status"] for row in audits], ["blocked"])

    def test_cancel_after_final_directory_delete_preserves_completed_work(self):
        for grouping in (True, False):
            with self.subTest(grouping=grouping), isolated_test_database():
                cloud, organizer, rules = self._fixture()
                cancel = threading.Event()
                original_delete = cloud.delete_empty_directory

                def delete(directory_id, **kwargs):
                    result = original_delete(directory_id, **kwargs)
                    if directory_id == "leaf":
                        cancel.set()
                    return result

                with patch.object(cloud, "delete_empty_directory", side_effect=delete):
                    _, stats = organizer.organize(
                        "source", rules, dry_run=False, post_actions=False,
                        cancel_event=cancel, group_pipeline=grouping,
                    )
                self.assertEqual(cloud.deleted, ["empty-a", "empty-b", "leaf"])
                self.assertTrue(cancel.is_set())
                self.assertEqual((stats["moved"], stats["stopped"], stats["failed"]), (1, 0, 0))
                if grouping:
                    self.assertEqual([row["status"] for row in stats["source_groups"]], ["completed"])
