"""元数据已安装后的完成交接故障不能消耗下载重试并终止恢复。"""

from __future__ import annotations

from typing import Any

from app.clients.guangya import GuangYaClient
from typing import cast

import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import strm as strm_repo
from app.repositories import strm_request_ownership as strm_request_ownership_repo
from app.clients.guangya import GuangYaFile
from app.modules import strm
from app.modules.strm import STRM_SUBDIR
from app.modules.strm_metadata_worker import STRMMetadataWorker
from tests.support import isolated_test_database
from tests.test_strm_metadata_queue import _Response, _TreeClient


class StrmMetadataCommitRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.database_path = self.enterContext(isolated_test_database("mediaflux.db"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.remote = GuangYaFile("meta", "Movie.nfo", False, 8, "m1", "source")
        self.client = _TreeClient({"source": [self.remote]})
        self.job: dict[str, Any] = {
            "source_id": "source",
            "source_name": "整理",
            "file_id": self.remote.file_id,
            "parent_id": self.remote.parent_id,
            "filename": self.remote.name,
            "etag": self.remote.etag,
            "size": self.remote.size,
            "rel_dir": "Movie",
            "target_rel_path": f"{STRM_SUBDIR}/Movie/Movie.nfo",
        }
        self.target = self.root / STRM_SUBDIR / "Movie" / "Movie.nfo"
        self.worker = STRMMetadataWorker()
        self.worker._client = cast(GuangYaClient, self.client)
        self.enterContext(
            patch("app.modules.strm_metadata_worker.get_bool", return_value=True)
        )
        self.enterContext(
            patch(
                "app.modules.strm_metadata_worker.get",
                side_effect=lambda key, default="": {
                    "STRM_ROOT": str(self.root),
                    "STRM_METADATA_EXTS": "nfo",
                }.get(key, default),
            )
        )
        self.enterContext(patch.object(self.worker, "_flush_media_refresh"))

    def queue_row(self):
        return dict(strm_repo.list_strm_metadata_queue()[0])

    def make_due(self):
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE strm_metadata_queue SET next_attempt_at='2000-01-01 00:00:00'"
            )

    def fail_manual_job(self):
        self.job.update(rel_dir="", target_rel_path=f"{STRM_SUBDIR}/Movie.nfo")
        self.target = self.root / STRM_SUBDIR / "Movie.nfo"
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        with patch("app.modules.strm.requests.get", side_effect=OSError("isolated download failure")):
            self.worker._process_one()
        self.assertEqual(self.queue_row()["status"], "failed")

    def retry_manually(self, failure_id: int | None = None):
        runtime = {
            "sources": strm.plan_strm_sources([{"id": "source", "name": "整理"}], prefixes={"source": ""}),
            "strm_root": str(self.root), "base_url": "http://play.invalid", "media_server_refresh": True,
            "video_exts": ("mkv",), "metadata_enabled": True, "metadata_exts": ("nfo",), "skip_threshold_mb": 0,
        }
        client = cast(GuangYaClient, self.client)
        if failure_id is not None:
            return strm.retry_strm_failures([failure_id], "test", client=client, runtime_config=runtime)
        return strm.retry_all_strm_failures("source", "metadata", "test", client=client, runtime_config=runtime)

    def _assert_removed_source_download_is_discarded(self, *, download_fails):
        db.reconcile_configured_strm_sources(
            [{"id": "source", "name": "整理"}], str(self.root),
        )
        strm_repo.enqueue_strm_metadata_jobs([self.job])

        def remove_source(*args, **kwargs):
            # requests.get 在真实领取后、最终文件替换前执行；此时不持有写锁。
            self.assertTrue(strm.STRM_OPERATION_LOCK.acquire(blocking=False))
            try:
                with db.reconcile_strm_retired_sources_transaction(
                    [], [("source", "整理", str(self.root))],
                    configured_sources=[], configured_strm_root=str(self.root),
                ):
                    pass
            finally:
                strm.STRM_OPERATION_LOCK.release()
            if download_fails:
                raise OSError("isolated download interrupted after removal")
            return _Response()

        with patch("app.modules.strm.requests.get", side_effect=remove_source) as download:
            self.assertTrue(self.worker._process_one())
        self.assertGreaterEqual(download.call_count, 1)
        self.assertEqual(self.queue_row()["status"], "cancelled")
        self.assertEqual(self.queue_row()["attempts"], 0)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.root.rglob("*.part")), [])
        self.assertEqual(strm_repo.list_strm_index("guangya-meta:source"), [])
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
        self.assertEqual(db.list_strm_failures(status="open"), [])
        self.assertEqual(self.worker._completed_session, 0)
        self.assertEqual(self.worker._failed_session, 0)
        self.assertFalse(self.worker._process_one())

    def test_source_removed_during_download_cannot_publish_file(self):
        self._assert_removed_source_download_is_discarded(download_fails=False)

    def test_source_removed_during_download_cannot_publish_failure(self):
        self._assert_removed_source_download_is_discarded(download_fails=True)

    def _assert_directory_rename_reversal_fences_inflight_metadata(self, *, incremental: bool):
        metadata = GuangYaFile("meta", "Movie.nfo", False, 8, "m1", "folder")
        client = _TreeClient({"folder": [metadata]})
        self.worker._client = cast(GuangYaClient, client)

        def rename_folder(name: str):
            folder = GuangYaFile("folder", name, True, parent_id="source")
            client.tree["source"] = [folder]
            client.info[folder.file_id] = folder

        options = dict(
            source_dir_id="source", base_url="http://play.invalid", strm_root=str(self.root),
            client=cast(GuangYaClient, client), metadata_exts={"nfo"},
        )
        rename_folder("Movie")
        self.assertEqual(strm.sync_strm(**options)["metadata_queued"], 1)
        with patch("app.modules.strm.requests.get", return_value=_Response()):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.target.read_bytes(), b"metadata")
        strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())

        rename_folder("Temporary")
        self.assertEqual(strm.sync_strm(**options)["metadata_queued"], 1)
        obsolete_target = self.target.parent.with_name("Temporary") / self.target.name
        self.assertTrue(self.queue_row()["target_rel_path"].endswith("Temporary/Movie.nfo"))

        prepare = strm.prepare_strm_metadata_job
        scan_result = {}

        def restore_directory_before_commit(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            self.assertEqual(self.queue_row()["status"], "running")
            rename_folder("Movie")
            if incremental:
                result = strm.sync_strm_incremental(changes=[{
                    "source_id": "source", "kind": "metadata", "action": "upsert", "file_id": "meta", "parent_id": "folder",
                    "name": "Movie.nfo", "etag": "m1", "size": 8, "rel_dir": "Movie",
                }], **options)
            else:
                result = strm.sync_strm(**options)
            scan_result.update(result)
            return prepared

        with patch("app.modules.strm_metadata_worker.prepare_strm_metadata_job", side_effect=restore_directory_before_commit), \
             patch("app.modules.strm.requests.get", return_value=_Response()):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(scan_result["metadata_skipped"], 1)
        self.assertFalse(scan_result.get("fallback_required"), scan_result.get("fallback_reason"))
        self.assertFalse(obsolete_target.exists(), "旧任务复活了已经撤销的云端目录名")
        self.assertEqual(self.target.read_bytes(), b"metadata")
        index = strm_repo.list_strm_index("guangya-meta:source")
        self.assertEqual([(row["file_id"], row["strm_path"]) for row in index], [("meta", str(self.target))])
        self.assertEqual(self.queue_row()["status"], "cancelled")
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
        self.assertEqual(db.list_strm_failures(status="open"), [])

    def test_full_scan_fences_inflight_metadata_after_directory_renamed_back(self):
        self._assert_directory_rename_reversal_fences_inflight_metadata(incremental=False)

    def test_incremental_fences_inflight_metadata_after_directory_renamed_back(self):
        self._assert_directory_rename_reversal_fences_inflight_metadata(incremental=True)

    def _assert_full_scan_fences_displaced_download(self, *, winner_installed: bool, stop_after_match: bool = False):
        winner = GuangYaFile("winner", "Movie .nfo", False, 12, "m2", "source")
        target = self.root / STRM_SUBDIR / "Movie.nfo"
        cloud = _TreeClient({"source": [self.remote, winner]})
        self.worker._client = cast(GuangYaClient, cloud)
        winner_response = _Response()
        winner_response.headers = {"Content-Length": "12"}
        self.enterContext(patch.object(
            winner_response, "iter_content", side_effect=lambda chunk_size: iter((b"new metadata",)),
        ))

        def scan(files, **kwargs):
            cloud.tree["source"] = files
            self.assertTrue(strm.STRM_OPERATION_LOCK.acquire(blocking=False))
            try:
                return strm.sync_strm(
                    "source", "http://play.invalid", str(self.root),
                    client=cast(GuangYaClient, cloud), metadata_exts={"nfo"},
                    clean_invalid=False, clean_empty_dirs=False, deferred_cleanup_actions=[], **kwargs,
                )
            finally:
                strm.STRM_OPERATION_LOCK.release()

        if winner_installed:
            self.assertEqual(scan([winner])["metadata_queued"], 1)
            with patch("app.modules.strm.requests.get", return_value=winner_response):
                self.assertTrue(self.worker._process_one())
            strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())
        self.assertEqual(scan([self.remote])["metadata_queued"], 1)

        scan_stats = {}

        def rescan_during_download(*args, **kwargs):
            files = [self.remote, winner]
            scan_options = {}
            if stop_after_match:
                files.append(GuangYaFile("later", "ZZ.nfo", False, 8, "z1", "source"))
                stop = False

                def progress(stage, completed, total, detail):
                    nonlocal stop
                    if stage == "metadata" and completed == 1:
                        stop = True

                scan_options = {"on_progress": progress, "should_stop": lambda: stop}
            scan_stats.update(scan(files, **scan_options))
            return _Response()

        with patch("app.modules.strm.requests.get", side_effect=rescan_during_download) as download:
            self.assertTrue(self.worker._process_one())
        download.assert_called_once()
        self.assertEqual(scan_stats["stopped"], stop_after_match)
        if stop_after_match:
            self.assertEqual(scan_stats["stop_stage"], "metadata-queue")
        self.assertEqual(scan_stats["metadata_queued"], int(not winner_installed))
        self.assertEqual(scan_stats["metadata_skipped"], 1 + int(winner_installed))
        if winner_installed:
            self.assertEqual(target.read_bytes(), b"new metadata")
        else:
            self.assertFalse(target.exists(), "obsolete in-flight task published the displaced metadata")
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

        restarted = STRMMetadataWorker()
        restarted._client = cast(GuangYaClient, cloud)
        with patch("app.modules.strm.requests.get", return_value=winner_response) as download:
            self.assertEqual(restarted._process_one(), not winner_installed)
            self.assertFalse(restarted._process_one())
        self.assertEqual(download.call_count, int(not winner_installed))
        self.assertEqual(target.read_bytes(), b"new metadata")
        self.assertEqual({row["file_id"]: row["status"] for row in strm_repo.list_strm_metadata_queue()},
                         {self.remote.file_id: "cancelled", winner.file_id: "completed"})
        self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], [winner.file_id])

    def test_full_scan_fences_displaced_download_when_new_winner_is_queued(self):
        self._assert_full_scan_fences_displaced_download(winner_installed=False)

    def test_full_scan_fences_displaced_download_when_winner_is_already_installed(self):
        self._assert_full_scan_fences_displaced_download(winner_installed=True)

    def test_stopped_full_scan_fences_displaced_download_after_matching_installed_winner(self):
        self._assert_full_scan_fences_displaced_download(winner_installed=True, stop_after_match=True)

    def test_incremental_keeps_installed_winner_when_old_queue_folder_moves(self):
        film = GuangYaFile("film", "Film", True, parent_id="source")
        alias = GuangYaFile("alias", "Film {metatube-x}", True, parent_id="source")
        installed = GuangYaFile("installed", "Movie.nfo", False, 8, "m2", film.file_id)
        older = GuangYaFile("older", "Movie.nfo", False, 8, "m1", alias.file_id)
        client = _TreeClient({"source": [film], film.file_id: [installed]})
        self.worker._client = cast(GuangYaClient, client)
        options = dict(source_dir_id="source", base_url="http://play.invalid", strm_root=str(self.root),
                       client=self.worker._client, metadata_exts={"nfo"})
        target = self.root / STRM_SUBDIR / "Film" / "Movie.nfo"
        self.assertEqual(strm.sync_strm(**options)["metadata_queued"], 1)
        with patch("app.modules.strm.requests.get", return_value=_Response()):
            self.assertTrue(self.worker._process_one())
        strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())

        client.tree.update({"source": [alias], alias.file_id: [older]})
        client.info.update({alias.file_id: alias, older.file_id: older})
        self.assertEqual(strm.sync_strm(**options)["metadata_queued"], 1)
        self.assertEqual(target.read_bytes(), b"metadata")
        claimed = strm_repo.claim_due_strm_metadata_jobs(owner="stopped-worker")[0]
        self.assertEqual(claimed["file_id"], older.file_id)
        self.assertEqual(claimed["target_rel_path"], str(target.relative_to(self.root)))
        self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 1)

        archive = GuangYaFile(alias.file_id, "Archive", True, parent_id="source")
        client.tree["source"] = [film, archive]
        client.info[alias.file_id] = archive
        stats = strm.sync_strm_incremental(changes=[{
            "source_id": "source", "kind": "metadata", "action": "upsert", "file_id": installed.file_id,
            "parent_id": installed.parent_id, "name": installed.name, "etag": installed.etag,
            "size": installed.size, "rel_dir": "Film",
        }], **options)
        self.assertFalse(stats["fallback_required"], stats["fallback_reason"])
        self.assertEqual(stats["metadata_skipped"], 1)

        response = _Response()
        restarted = STRMMetadataWorker()
        restarted._client = self.worker._client
        with patch.object(response, "iter_content", return_value=iter((b"old data",))), \
             patch("app.modules.strm.requests.get", return_value=response) as download:
            worked = restarted._process_one()
        self.assertEqual(target.read_bytes(), b"metadata")
        self.assertFalse(worked)
        download.assert_not_called()
        self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], [installed.file_id])
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_manual_retry_preserves_installed_winner_and_recovers_after_it_leaves(self):
        self.fail_manual_job()
        failure_id = int(db.list_strm_failures(status="open")[0]["id"])
        winner = GuangYaFile("winner", "Movie .nfo", False, 12, "m2", "source")
        self.client.tree["source"].append(winner)
        self.client.info[winner.file_id] = winner
        scan = strm.sync_strm("source", "http://play.invalid", str(self.root),
                              client=cast(GuangYaClient, self.client), metadata_exts={"nfo"})
        self.assertEqual(scan["metadata_queued"], 1)
        response = _Response()
        response.headers = {"Content-Length": "12"}
        with patch.object(response, "iter_content", return_value=iter((b"new metadata",))), \
             patch("app.modules.strm.requests.get", return_value=response):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.target.read_bytes(), b"new metadata")
        refresh = strm_repo.list_strm_refresh_entries()

        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            result = self.retry_manually(failure_id)
        self.assertEqual(self.target.read_bytes(), b"new metadata")
        download.assert_not_called()
        self.assertEqual((result["resolved"], result["deferred"]), (0, 1))
        self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], [winner.file_id])
        self.assertEqual(strm_repo.list_strm_refresh_entries(), refresh)

        archive = GuangYaFile("archive", "Archive", True, parent_id="source")
        moved = GuangYaFile(winner.file_id, winner.name, False, winner.size, winner.etag, archive.file_id)
        self.client.tree["source"].remove(winner)
        self.client.tree["source"].append(archive)
        self.client.tree[archive.file_id] = [moved]
        self.client.info[winner.file_id] = moved
        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            result = self.retry_manually(failure_id)
        download.assert_called_once()
        self.assertEqual(result["resolved"], 1)
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], [self.remote.file_id])

    def test_manual_retry_preserves_new_queue_choice_for_same_target(self):
        self.fail_manual_job()
        replacement = GuangYaFile("replacement", "Movie .nfo", False, 7, "m2", "source")
        self.client.tree["source"] = [replacement]
        self.client.info[replacement.file_id] = replacement
        scan = strm.sync_strm("source", "http://play.invalid", str(self.root),
                              client=cast(GuangYaClient, self.client), metadata_exts={"nfo"})
        self.assertEqual(scan["metadata_queued"], 1)
        self.client.tree["source"].append(self.remote)
        queue = strm_repo.list_strm_metadata_queue()

        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            result = self.retry_manually()
        self.assertFalse(self.target.exists())
        download.assert_not_called()
        self.assertEqual((result["resolved"], result["deferred"]), (0, 1))
        self.assertEqual(strm_repo.list_strm_metadata_queue(), queue)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

        response = _Response()
        response.headers = {"Content-Length": "7"}
        with patch.object(response, "iter_content", return_value=iter((b"current",))), \
             patch("app.modules.strm.requests.get", return_value=response):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.target.read_bytes(), b"current")
        self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], [replacement.file_id])

    def test_manual_retry_recovers_when_failed_replacement_has_left_the_source(self):
        self.fail_manual_job()
        failure_id = int(db.list_strm_failures(status="open")[0]["id"])
        departed = GuangYaFile("departed", "Movie .nfo", False, 12, "m2", "source")
        self.client.tree["source"].append(departed)
        self.client.info[departed.file_id] = departed
        enqueue = strm_repo.enqueue_strm_metadata_jobs
        with patch.object(strm_repo, "enqueue_strm_metadata_jobs", side_effect=lambda jobs, **kw: enqueue(jobs, max_attempts=1, **kw)):
            scan = strm.sync_strm("source", "http://play.invalid", str(self.root),
                                  client=cast(GuangYaClient, self.client), metadata_exts={"nfo"})
        self.assertEqual(scan["metadata_queued"], 1)
        with patch("app.modules.strm.requests.get", side_effect=OSError("replacement download failed")):
            self.assertTrue(self.worker._process_one())
        self.assertEqual({r["file_id"]: r["status"] for r in strm_repo.list_strm_metadata_queue()},
                         {self.remote.file_id: "cancelled", departed.file_id: "failed"})
        self.client.tree["source"].remove(departed)
        self.client.info.pop(departed.file_id)

        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            outcome = self.retry_manually(failure_id)
        self.assertEqual((outcome["resolved"], outcome["deferred"]), (1, 0))
        self.assertEqual(self.target.read_bytes(), b"metadata")
        download.assert_called_once()
        self.assertEqual({r["file_id"]: r["status"] for r in strm_repo.list_strm_metadata_queue()},
                         {self.remote.file_id: "cancelled", departed.file_id: "cancelled"})

    def test_manual_recovery_closes_failed_job_without_requeuing_installed_file(self):
        self.fail_manual_job()
        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            result = self.retry_manually()
        self.assertEqual(result["resolved"], 1)
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual(download.call_count, 1)
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(strm_repo.count_strm_metadata_jobs()["failed"], 0)
        self.assertEqual(db.list_strm_failures(status="open"), [])
        self.assertEqual(len(strm_repo.list_strm_refresh_entries()), 1)
        self.assertEqual(strm_repo.claim_due_strm_metadata_jobs(owner="after-repair"), [])

    def test_manual_recovery_keeps_original_refresh_scope_and_request_owner(self):
        from app.repositories.strm_request_ownership import refresh_work_key

        request, _ = download_requests_repo.create_download_request("manual-recovery-owner", "magnet")
        owners = strm_request_ownership_repo.current_strm_request_owners([request])
        media_root = str(self.root / STRM_SUBDIR)
        self.job["refresh_policy"] = {"media_root": media_root, "allow_emby": False, "request_owners": owners}
        self.fail_manual_job()
        with patch("app.modules.strm.requests.get", return_value=_Response()):
            result = self.retry_manually()
        self.assertEqual(result["resolved"], 1)
        self.assertEqual(self.queue_row()["status"], "completed")
        with db.get_conn() as conn:
            work = list(conn.execute("SELECT request_id,work_key FROM strm_request_work WHERE kind='refresh'"))
        # 根下单文件只刷新文件本身，不把人工恢复扩大为全媒体根扫描。
        refresh_target = str(self.target)
        self.assertEqual([(row["request_id"], row["work_key"]) for row in work], [(request, refresh_work_key(refresh_target, False))])
        self.assertIn((refresh_target, False), [(event["path"], event["allow_emby"]) for event in strm_repo.list_strm_refresh_entries()])

    def test_manual_recovery_ack_failure_rolls_back_and_reuses_installed_file(self):
        self.fail_manual_job()
        with db.get_conn() as conn:
            conn.execute("CREATE TRIGGER reject_manual_refresh BEFORE INSERT ON strm_refresh_outbox BEGIN SELECT RAISE(ABORT,'isolated refresh failure'); END")
        with patch("app.modules.strm.requests.get", return_value=_Response()):
            result = self.retry_manually()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual(self.queue_row()["status"], "failed")
        self.assertEqual(len(db.list_strm_failures(status="open")), 1)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER reject_manual_refresh")
        with patch("app.modules.strm.requests.get", side_effect=AssertionError("installed metadata must not download again")) as download:
            result = self.retry_manually()
        self.assertEqual(result["resolved"], 1)
        download.assert_not_called()
        self.assertEqual(self.queue_row()["status"], "completed")

    def test_manual_recovery_does_not_ack_cancelled_active_or_newer_snapshot(self):
        self.fail_manual_job()
        original_ack = strm.resolve_strm_failure_with_refresh
        for state in ("cancelled", "running", "queued", "changed", "relocated"):
            with self.subTest(state=state):
                with db.get_conn() as conn:
                    conn.execute("UPDATE strm_metadata_queue SET status='failed',etag='m1'")
                    conn.execute("UPDATE strm_failures SET status='open'")
                def changed_ack(*args, **kwargs):
                    with db.get_conn() as conn:
                        if state == "changed":
                            conn.execute("UPDATE strm_metadata_queue SET etag='m2',revision=revision+1")
                        elif state == "relocated":
                            conn.execute("UPDATE strm_metadata_queue SET refresh_policy_json=?", (json.dumps({"media_root": str(self.root / "old-root")}),))
                        else:
                            conn.execute("UPDATE strm_metadata_queue SET status=?", (state,))
                    return original_ack(*args, **kwargs)
                with patch.object(strm, "resolve_strm_failure_with_refresh", side_effect=changed_ack), patch("app.modules.strm.requests.get", return_value=_Response()):
                    result = self.retry_manually()
                self.assertEqual(result["resolved"], 1)
                self.assertEqual(self.queue_row()["status"], "failed" if state in {"changed", "relocated"} else state)
                self.assertEqual(self.target.read_bytes(), b"metadata")

    def test_extension_rejection_settles_only_its_claimed_snapshot(self):
        for change in ("unchanged", "revision", "lease"):
            with self.subTest(change=change):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM strm_metadata_queue")
                strm_repo.enqueue_strm_metadata_jobs([{**self.job, "filename": "Movie.jpg", "target_rel_path": "整理/Movie/Movie.jpg"}])
                successor = []
                claim = strm_repo.claim_due_strm_metadata_jobs

                def claim_then_change(*args, **kwargs):
                    jobs = claim(*args, **kwargs)
                    # 在真实领取后制造版本/租约变化，不依赖配置预检的读取顺序。
                    if change == "revision":
                        strm_repo.enqueue_strm_metadata_jobs([self.job])
                    elif change == "lease":
                        strm_repo.recover_stale_strm_metadata_jobs(force=True, owner=self.worker._owner)
                        successor.extend(claim(owner="successor"))
                    return jobs
                with (
                    patch.object(strm_repo, "claim_due_strm_metadata_jobs", side_effect=claim_then_change),
                    patch("app.modules.strm_metadata_worker.prepare_strm_metadata_job") as prepare,
                ):
                    self.assertTrue(self.worker._process_one())
                prepare.assert_not_called()
                row = self.queue_row()
                self.assertEqual(row["status"], {"unchanged": "cancelled", "revision": "queued", "lease": "running"}[change])
                self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
                self.assertEqual(db.list_strm_failures(status="open"), [])
                self.assertEqual(self.worker._completed_session, 0)
                self.assertEqual(self.worker._failed_session, 0)
                self.assertFalse(self.target.exists())
                if change == "unchanged":
                    self.assertIn("扩展名", row["last_error"])
                elif change == "revision":
                    self.assertEqual(row["filename"], "Movie.nfo")
                    self.assertEqual(row["last_error"], "")
                    with patch("app.modules.strm.requests.get", return_value=_Response()):
                        self.assertTrue(self.worker._process_one())
                    self.assertEqual(self.queue_row()["status"], "completed")
                    self.assertEqual(self.target.read_bytes(), b"metadata")
                    self.target.unlink()
                    self.worker._completed_session = 0
                    with db.get_conn() as conn:
                        conn.execute("DELETE FROM strm_index")
                        conn.execute("DELETE FROM strm_refresh_outbox")
                else:
                    self.assertEqual(row["lease_owner"], "successor")
                    self.assertEqual(row["lease_generation"], successor[0]["lease_generation"])

    def test_completed_file_at_attempt_limit_retries_handoff_without_redownloading(
        self,
    ):
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER fail_metadata_refresh BEFORE INSERT ON strm_refresh_outbox BEGIN SELECT RAISE(ABORT,'isolated-refresh-store'); END"
            )
        with patch(
            "app.modules.strm.requests.get", return_value=_Response()
        ) as download:
            self.assertTrue(self.worker._process_one())
        self.assertEqual(download.call_count, 1)
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual(len(strm_repo.list_strm_index("guangya-meta:source")), 1)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
        self.assertEqual(self.queue_row()["status"], "retry_wait")
        self.assertEqual(self.queue_row()["attempts"], 0)
        with db.get_conn() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM strm_failures").fetchone()[0], 0
            )
            conn.execute("DROP TRIGGER fail_metadata_refresh")
        self.make_due()
        with patch(
            "app.modules.strm.requests.get",
            side_effect=AssertionError("installed metadata must not download again"),
        ) as download:
            self.assertTrue(self.worker._process_one())
        download.assert_not_called()
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertIn(
            str(self.target), {row["path"] for row in strm_repo.list_strm_refresh_entries()}
        )
        self.assertEqual(self.worker._failed_session, 0)
        self.assertEqual(self.worker._completed_session, 1)

    def test_real_download_failure_still_exhausts_budget_and_records_failure(self):
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        with patch(
            "app.modules.strm.requests.get",
            side_effect=OSError("isolated download failure"),
        ):
            self.assertTrue(self.worker._process_one())
        self.assertFalse(self.target.exists())
        self.assertEqual(self.queue_row()["status"], "failed")
        self.assertEqual(self.queue_row()["attempts"], 1)
        self.assertEqual(len(db.list_strm_failures(status="open")), 1)
        self.assertEqual(self.worker._failed_session, 1)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_six_ack_failures_keep_prior_attempt_count_without_download_breaker(self):
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=2)
        with db.get_conn() as conn:
            conn.execute("UPDATE strm_metadata_queue SET attempts=1")
            conn.execute(
                "CREATE TRIGGER fail_repeated_ack BEFORE UPDATE OF status ON strm_metadata_queue WHEN new.status='completed' BEGIN SELECT RAISE(ABORT,'isolated-ack-store'); END"
            )
        with patch(
            "app.modules.strm.requests.get", return_value=_Response()
        ) as download:
            for _ in range(6):
                self.make_due()
                self.assertTrue(self.worker._process_one())
                self.assertEqual(self.queue_row()["status"], "retry_wait")
                self.assertEqual(self.queue_row()["attempts"], 1)
            self.assertEqual(download.call_count, 1)
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual(self.worker._consecutive_failures, 0)
        self.assertEqual(self.worker._failed_session, 0)
        self.assertEqual(self.worker._breaker_until, 0)
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER fail_repeated_ack")
        self.make_due()
        with patch(
            "app.modules.strm.requests.get",
            side_effect=AssertionError("must reuse installation"),
        ):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(self.queue_row()["attempts"], 0)

    def record_old_failure(self):
        return db.record_strm_failure(
            source_id="source",
            source_name="整理",
            file_id="meta",
            parent_id="source",
            filename="Movie.nfo",
            action="metadata",
            rel_dir="Movie",
            target_rel_path=self.job["target_rel_path"],
            error="previous transfer error",
        )

    def test_failure_ledger_ack_refresh_and_completion_share_one_transaction(self):
        self.record_old_failure()
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER fail_old_failure_ack BEFORE UPDATE OF status ON strm_failures WHEN new.status='resolved' BEGIN SELECT RAISE(ABORT,'isolated-ledger-store'); END"
            )
        with patch("app.modules.strm.requests.get", return_value=_Response()):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual(self.queue_row()["status"], "retry_wait")
        self.assertEqual(self.queue_row()["attempts"], 0)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
        self.assertEqual(len(db.list_strm_failures(status="open")), 1)
        self.assertEqual(db.list_strm_failures(status="resolved"), [])
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER fail_old_failure_ack")
        self.make_due()
        with patch(
            "app.modules.strm.requests.get",
            side_effect=AssertionError("must reuse installation"),
        ):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(db.list_strm_failures(status="open"), [])
        self.assertEqual(len(db.list_strm_failures(status="resolved")), 1)
        self.assertEqual(len(strm_repo.list_strm_refresh_entries()), 1)

    def test_superseded_postcommit_error_never_changes_new_revision_or_owner(self):
        import sqlite3

        for interruption in ("revision", "cancel", "lease"):
            with self.subTest(interruption=interruption):
                with db.get_conn() as conn:
                    for table in (
                        "strm_metadata_queue",
                        "strm_index",
                        "strm_failures",
                        "strm_refresh_outbox",
                    ):
                        conn.execute(f"DELETE FROM {table}")
                self.target.unlink(missing_ok=True)
                self.record_old_failure()
                strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)

                def interrupt(*_args, interruption=interruption, **_kwargs):
                    if interruption == "revision":
                        strm_repo.enqueue_strm_metadata_jobs(
                            [{**self.job, "etag": "new-version"}]
                        )
                    elif interruption == "cancel":
                        strm_repo.cancel_strm_metadata_job(
                            "source", "meta", reason="source removed"
                        )
                    else:
                        strm_repo.recover_stale_strm_metadata_jobs(
                            force=True, owner=self.worker._owner
                        )
                        self.assertEqual(
                            len(strm_repo.claim_due_strm_metadata_jobs(owner="successor")), 1
                        )
                    raise sqlite3.OperationalError("isolated stale completion")

                with (
                    patch.object(
                        strm_repo, "settle_strm_metadata_job", side_effect=interrupt
                    ),
                    patch("app.modules.strm.requests.get", return_value=_Response()),
                ):
                    self.assertTrue(self.worker._process_one())
                row = self.queue_row()
                self.assertEqual(
                    row["status"],
                    {"revision": "queued", "cancel": "cancelled", "lease": "running"}[
                        interruption
                    ],
                )
                self.assertEqual(row["attempts"], 0)
                if interruption == "lease":
                    self.assertEqual(row["lease_owner"], "successor")
                self.assertEqual(self.worker._failed_session, 0)
                self.assertEqual(len(db.list_strm_failures(status="open")), 1)
                self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_changed_revision_success_does_not_ack_the_new_failure_ledger(self):
        from app.modules import strm_metadata_worker as metadata

        self.record_old_failure()
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        original = metadata.commit_strm_metadata_job

        def commit_then_revise(*args, **kwargs):
            result = original(*args, **kwargs)
            strm_repo.enqueue_strm_metadata_jobs([{**self.job, "etag": "new-version"}])
            return result

        with (
            patch.object(
                metadata, "commit_strm_metadata_job", side_effect=commit_then_revise
            ),
            patch("app.modules.strm.requests.get", return_value=_Response()),
        ):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "queued")
        self.assertEqual(self.queue_row()["etag"], "new-version")
        self.assertEqual(len(db.list_strm_failures(status="open")), 1)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def crash_after_install(self, stage="before_ack", *, check_empty_refresh=True):
        import subprocess
        import sys

        script = r"""
import tests
import os, socket, sys
from pathlib import Path
from unittest.mock import patch
from app import database as db
from app.clients.guangya import GuangYaFile
from app.modules.strm_metadata_worker import STRMMetadataWorker
from tests.test_strm_metadata_queue import _Response, _TreeClient
socket.socket.connect=lambda *_a,**_k: (_ for _ in ()).throw(AssertionError("external connection forbidden"))
db.configure_database(Path(sys.argv[1]),test_mode=True)
worker=STRMMetadataWorker()
worker._client=_TreeClient({"source":[GuangYaFile("meta","Movie.nfo",False,8,"m1","source")]})
checkpoint={"after_index":"app.modules.strm._delete_owned_file","after_delete":"app.modules.strm.recover_pending_paths","after_refresh":"app.repositories.strm.delete_strm_path_cleanup","before_ack":"app.repositories.strm.settle_strm_metadata_job"}[sys.argv[3]]
with patch("app.modules.strm_metadata_worker.get_bool",return_value=True), patch("app.modules.strm_metadata_worker.get",side_effect=lambda key,default="": {"STRM_ROOT":sys.argv[2],"STRM_METADATA_EXTS":"nfo"}.get(key,default)), patch("app.modules.strm.requests.get",return_value=_Response()), patch(checkpoint,side_effect=lambda *_a,**_k: os._exit(79)):
 worker._process_one()
raise AssertionError("crash checkpoint not reached")
"""
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.database_path), str(self.root), stage],
            timeout=20,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 79, result.stderr)
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual(self.queue_row()["status"], "running")
        if check_empty_refresh:
            self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def queue_move(self, *, enabled=True, allow_emby=True):
        old = self.root / STRM_SUBDIR / "Old" / "Movie.nfo"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_bytes(b"metadata")
        strm_repo.upsert_strm_index(
            "guangya-meta:source", "meta", "m1", 8, old.name,
            str(old), strm._content_fingerprint(old),
        )
        self.target = self.root / STRM_SUBDIR / "New" / "Movie.nfo"
        self.job.update(
            rel_dir="New", target_rel_path=f"{STRM_SUBDIR}/New/Movie.nfo",
            refresh_policy={
                "media_root": str(self.root / STRM_SUBDIR),
                "enabled": enabled, "allow_emby": allow_emby,
            },
        )
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        return old

    def assert_move_restart(self, stage):
        old = self.queue_move()
        preview_before_install = strm_repo.capture_strm_metadata_backlog()
        self.assertEqual(preview_before_install["count"], 1)
        self.crash_after_install(stage, check_empty_refresh=False)
        self.assertEqual(json.loads(self.queue_row()["refresh_handoff_json"])["path"], str(self.target))
        entries = {row["path"] for row in strm_repo.list_strm_refresh_entries()}
        self.assertTrue(
            str(old) in entries or strm_repo.list_strm_path_cleanup("guangya-meta:source"),
            "确认旧凭据前必须先持久化刷新",
        )
        self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 1)
        self.assertEqual(strm_repo.capture_strm_metadata_backlog()["count"], 0)
        with self.assertRaisesRegex(ValueError, "队列已变化"):
            strm_repo.cancel_strm_metadata_backlog(preview_before_install)
        with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse installed bytes")):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertFalse(old.exists())
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertEqual(
            {row["path"] for row in strm_repo.list_strm_refresh_entries()},
            {str(old), str(self.target)},
        )
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())
        self.assertFalse(self.worker._process_one())
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_move_exit_after_index_recovers_without_scan_or_download(self):
        self.assert_move_restart("after_index")

    def test_move_restart_completes_installed_metadata_when_cloud_lookup_fails(self):
        old = self.queue_move(allow_emby=False)
        self.record_old_failure()
        self.crash_after_install("after_index", check_empty_refresh=False)
        self.assertTrue(old.is_file())
        self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 1)

        with (
            patch.object(self.client, "file_info", side_effect=OSError("isolated cloud lookup outage")) as lookup,
            patch("app.modules.strm.requests.get") as download,
        ):
            self.assertTrue(self.worker._process_one())

        self.assertEqual((self.queue_row()["status"], self.queue_row()["attempts"]), ("completed", 0))
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertFalse(old.exists())
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        self.assertEqual(db.list_strm_failures(status="open"), [])
        self.assertEqual(len(db.list_strm_failures(status="resolved")), 1)
        self.assertEqual(
            {(entry["path"], entry["allow_emby"]) for entry in strm_repo.list_strm_refresh_entries()},
            {(str(old), 0), (str(self.target), 0)},
        )
        lookup.assert_not_called()
        download.assert_not_called()

    def test_move_restart_preserves_user_edited_installed_metadata(self):
        old = self.queue_move()
        self.crash_after_install("after_index", check_empty_refresh=False)
        self.target.write_bytes(b"user-nfo")
        self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 1)

        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            self.assertTrue(self.worker._process_one())

        download.assert_called_once()
        self.assertEqual(self.queue_row()["status"], "failed")
        self.assertEqual(self.target.read_bytes(), b"user-nfo")
        self.assertEqual(old.read_bytes(), b"metadata")
        self.assertEqual(len(strm_repo.list_strm_path_cleanup("guangya-meta:source")), 1)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_v49_upgrade_keeps_legacy_policy_and_only_backfills_installed_handoffs(self):
        states = {
            "waiting": "retry_wait", "interrupted": "running",
            "old-path": "retry_wait", "unstarted": "queued", "new-revision": "running",
            "missing-file": "retry_wait", "modified-file": "retry_wait",
            "relative-index": "retry_wait", "legacy-root": "retry_wait",
            "unbound-index": "retry_wait",
        }
        media_root = self.root / STRM_SUBDIR
        policy = json.dumps({"media_root": str(media_root), "allow_emby": False}, ensure_ascii=False, indent=2)
        policies = {
            file_id: "{}" if file_id in {"legacy-root", "unbound-index"} else policy
            for file_id in states
        }
        for file_id, status in states.items():
            filename = f"{file_id}.nfo"
            rel_path = Path(STRM_SUBDIR, filename)
            strm_repo.enqueue_strm_metadata_jobs([{
                **self.job, "file_id": file_id, "filename": filename, "target_rel_path": str(rel_path),
            }])
            installed_path = media_root / "Old" / filename if file_id == "old-path" else self.root / rel_path
            installed_path.parent.mkdir(parents=True, exist_ok=True)
            installed_path.write_bytes(b"metadata")
            fingerprint = strm._content_fingerprint(installed_path)
            indexed_path = rel_path if file_id in {"relative-index", "unbound-index"} else installed_path
            strm_repo.upsert_strm_index(
                "guangya-meta:source", file_id, "m1", 8, filename, str(indexed_path), fingerprint,
            )
            if file_id == "missing-file":
                installed_path.unlink()
            elif file_id == "modified-file":
                installed_path.write_bytes(b"modified")
            with db.get_conn() as conn:
                conn.execute(
                    "UPDATE strm_metadata_queue SET status=?,last_attempt_at=?,dirty=?,refresh_policy_json=? WHERE file_id=?",
                    (status, db.now() if status != "queued" else None, int(file_id == "new-revision"), policies[file_id], file_id),
                )
        with db.get_conn() as conn:
            conn.execute("ALTER TABLE strm_metadata_queue DROP COLUMN refresh_handoff_json")
            conn.execute("PRAGMA user_version=49")

        db.init_db()
        db.init_db()
        with db.get_conn() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], db.SCHEMA_VERSION)
        rows = {row["file_id"]: row for row in strm_repo.list_strm_metadata_queue()}
        self.assertEqual({key: row["status"] for key, row in rows.items()}, states)
        self.assertEqual({key: row["refresh_policy_json"] for key, row in rows.items()}, policies)
        protected = {
            "waiting": str(media_root / "waiting.nfo"),
            "interrupted": str(media_root / "interrupted.nfo"),
            "relative-index": str(Path(STRM_SUBDIR, "relative-index.nfo")),
            "legacy-root": str(media_root / "legacy-root.nfo"),
        }
        self.assertEqual(
            {key: json.loads(row["refresh_handoff_json"])["path"] for key, row in rows.items() if row["refresh_handoff_json"]},
            protected,
        )
        self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 2)
        frozen = strm_repo.capture_strm_metadata_backlog()
        self.assertEqual(frozen["count"], len(states) - len(protected))
        self.assertEqual(strm_repo.cancel_strm_metadata_backlog(frozen), len(states) - len(protected))
        self.assertEqual(
            {row["file_id"] for row in strm_repo.list_strm_metadata_queue(status="retry_wait")},
            set(protected),
        )

    def test_move_exit_after_delete_recovers_without_scan_or_download(self):
        self.assert_move_restart("after_delete")

    def test_move_exit_after_refresh_before_receipt_ack_is_replayable(self):
        self.assert_move_restart("after_refresh")

    def test_move_exit_before_job_ack_keeps_old_directory_refresh(self):
        self.assert_move_restart("before_ack")

    def test_normal_move_uses_receipts_once_and_refreshes_both_directories(self):
        old = self.queue_move()
        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            self.assertTrue(self.worker._process_one())
        self.assertEqual(download.call_count, 1)
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        self.assertEqual(
            {row["path"] for row in strm_repo.list_strm_refresh_entries()},
            {str(old), str(self.target)},
        )

    def test_move_old_refresh_failure_preserves_receipt_and_download_budget(self):
        old = self.queue_move()
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER fail_old_refresh BEFORE INSERT ON strm_refresh_outbox "
                "WHEN new.path LIKE '%/Old/Movie.nfo' BEGIN SELECT RAISE(ABORT,'old-refresh-store'); END"
            )
        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            self.worker._process_one()
        self.assertEqual(download.call_count, 1)
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertFalse(old.exists())
        self.assertNotEqual(self.queue_row()["status"], "completed")
        self.assertEqual(self.queue_row()["attempts"], 0)
        self.assertEqual(self.worker._failed_session, 0)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
        self.assertEqual(len(strm_repo.list_strm_path_cleanup("guangya-meta:source")), 1)
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER fail_old_refresh")
        self.make_due()
        with patch("app.modules.strm.requests.get", side_effect=AssertionError("must not redownload")):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        self.assertEqual(
            {row["path"] for row in strm_repo.list_strm_refresh_entries()},
            {str(old), str(self.target)},
        )

    def test_move_ack_failure_after_receipt_confirmation_keeps_old_refresh(self):
        old = self.queue_move()
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER fail_move_ack BEFORE UPDATE OF status ON strm_metadata_queue "
                "WHEN new.status='completed' BEGIN SELECT RAISE(ABORT,'move-ack-store'); END"
            )
        with patch("app.modules.strm.requests.get", return_value=_Response()):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "retry_wait")
        self.assertEqual(self.queue_row()["attempts"], 0)
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        self.assertEqual(
            {row["path"] for row in strm_repo.list_strm_refresh_entries()}, {str(old)},
        )
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER fail_move_ack")
        self.make_due()
        with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse installed bytes")):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(
            {row["path"] for row in strm_repo.list_strm_refresh_entries()},
            {str(old), str(self.target)},
        )

    def test_move_stop_before_receipt_handoff_keeps_task_and_receipt(self):
        old = self.queue_move()
        original = strm.recover_pending_paths

        def stop_then_recover(*args, **kwargs):
            self.worker._stop_event.set()
            return original(*args, **kwargs)

        with patch.object(strm, "recover_pending_paths", side_effect=stop_then_recover), patch("app.modules.strm.requests.get", return_value=_Response()):
            self.assertFalse(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "retry_wait")
        self.assertEqual(self.queue_row()["attempts"], 0)
        self.assertEqual(len(strm_repo.list_strm_path_cleanup("guangya-meta:source")), 1)
        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
        self.worker._stop_event.clear()
        with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse installed bytes")):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        self.assertEqual(
            {row["path"] for row in strm_repo.list_strm_refresh_entries()},
            {str(old), str(self.target)},
        )

    def test_receipt_ack_failure_retries_handoff_without_spending_download_budget(self):
        old = self.queue_move()
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER fail_receipt_ack BEFORE DELETE ON strm_path_cleanup "
                "BEGIN SELECT RAISE(ABORT,'fixture-receipt-ack'); END"
            )
        with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
            self.worker._process_one()
        download.assert_called_once()
        self.assertEqual(self.target.read_bytes(), b"metadata")
        self.assertFalse(old.exists())
        self.assertEqual(len(strm_repo.list_strm_path_cleanup("guangya-meta:source")), 1)
        self.assertEqual({row["path"] for row in strm_repo.list_strm_refresh_entries()}, {str(old)})
        row = self.queue_row()
        self.assertEqual((row["status"], row["attempts"]), ("retry_wait", 0))
        self.assertEqual(db.count_strm_failures(status="open"), 0)

        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER fail_receipt_ack")
        self.make_due()
        with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse installed bytes")):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
        self.assertEqual({row["path"] for row in strm_repo.list_strm_refresh_entries()}, {str(old), str(self.target)})

    def test_moved_receipt_recovery_keeps_frozen_refresh_policy(self):
        for enabled, allow_emby in ((False, False), (True, False)):
            with self.subTest(enabled=enabled, allow_emby=allow_emby):
                old = self.queue_move(enabled=enabled, allow_emby=allow_emby)
                self.crash_after_install("after_index", check_empty_refresh=False)
                self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 1)
                with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse installed bytes")):
                    self.assertTrue(self.worker._process_one())
                self.assertEqual(self.queue_row()["status"], "completed")
                entries = strm_repo.list_strm_refresh_entries()
                self.assertEqual(
                    {row["path"] for row in entries},
                    {str(old), str(self.target)} if enabled else set(),
                )
                self.assertTrue(all(not row["allow_emby"] for row in entries))
                self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
                with db.get_conn() as conn:
                    for table in ("strm_metadata_queue", "strm_index", "strm_refresh_outbox"):
                        conn.execute(f"DELETE FROM {table}")
                self.target.unlink()

    def test_moved_receipt_handoff_does_not_ack_new_revision_cancel_or_lease(self):
        original = strm_repo.settle_strm_metadata_job
        for change in ("revision", "cancel", "lease"):
            with self.subTest(change=change):
                old = self.queue_move()

                def change_then_settle(*args, change=change, **kwargs):
                    if change == "revision":
                        strm_repo.enqueue_strm_metadata_jobs([{**self.job, "etag": "new"}])
                    elif change == "cancel":
                        strm_repo.cancel_strm_metadata_job("source", "meta", reason="removed")
                    else:
                        strm_repo.recover_stale_strm_metadata_jobs(force=True, owner=self.worker._owner)
                        self.assertEqual(len(strm_repo.claim_due_strm_metadata_jobs(owner="successor")), 1)
                    return original(*args, **kwargs)

                with patch.object(strm_repo, "settle_strm_metadata_job", side_effect=change_then_settle), patch("app.modules.strm.requests.get", return_value=_Response()):
                    self.assertTrue(self.worker._process_one())
                row = self.queue_row()
                self.assertEqual(row["status"], {"revision": "queued", "cancel": "cancelled", "lease": "running"}[change])
                self.assertEqual(row["attempts"], 0)
                if change == "lease":
                    self.assertEqual(row["lease_owner"], "successor")
                self.assertEqual(
                    {entry["path"] for entry in strm_repo.list_strm_refresh_entries()},
                    {str(old)},
                    "已落盘旧目录变化持久交接，但不能提前确认新目录或继任任务",
                )
                self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
                with db.get_conn() as conn:
                    for table in ("strm_metadata_queue", "strm_index", "strm_path_cleanup", "strm_refresh_outbox"):
                        conn.execute(f"DELETE FROM {table}")
                self.target.unlink()

    def test_move_cancelled_or_reclaimed_before_commit_keeps_old_installation(self):
        for change in ("revision", "cancel", "lease"):
            with self.subTest(change=change):
                old = self.queue_move()

                def prepare_then_change(*args, change=change, **kwargs):
                    result = strm.prepare_strm_metadata_job(*args, **kwargs)
                    if change == "revision":
                        strm_repo.enqueue_strm_metadata_jobs([{**self.job, "etag": "new"}])
                    elif change == "cancel":
                        strm_repo.cancel_strm_metadata_job("source", "meta", reason="removed")
                    else:
                        strm_repo.recover_stale_strm_metadata_jobs(force=True, owner=self.worker._owner)
                        self.assertEqual(len(strm_repo.claim_due_strm_metadata_jobs(owner="successor")), 1)
                    return result

                with patch("app.modules.strm_metadata_worker.prepare_strm_metadata_job", side_effect=prepare_then_change), patch("app.modules.strm.requests.get", return_value=_Response()):
                    self.assertTrue(self.worker._process_one())
                self.assertEqual(old.read_bytes(), b"metadata")
                self.assertFalse(self.target.exists())
                self.assertEqual(strm_repo.list_strm_index("guangya-meta:source")[0]["strm_path"], str(old))
                self.assertEqual(strm_repo.list_strm_path_cleanup("guangya-meta:source"), [])
                self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
                row = self.queue_row()
                self.assertEqual(row["status"], {"revision": "queued", "cancel": "cancelled", "lease": "running"}[change])
                if change == "lease":
                    self.assertEqual(row["lease_owner"], "successor")
                with db.get_conn() as conn:
                    for table in ("strm_metadata_queue", "strm_index"):
                        conn.execute(f"DELETE FROM {table}")

    def test_move_restart_preserves_edited_old_file_and_other_source_owner(self):
        for change in ("edited", "other_owner"):
            with self.subTest(change=change):
                old = self.queue_move()
                self.crash_after_install("after_index", check_empty_refresh=False)
                if change == "edited":
                    old.write_bytes(b"user-edited")
                else:
                    strm_repo.upsert_strm_index(
                        "guangya-meta:other", "owner", "other", 8, old.name,
                        str(old), strm._content_fingerprint(old),
                    )
                self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 1)
                with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse installed bytes")):
                    self.assertTrue(self.worker._process_one())
                self.assertEqual(old.read_bytes(), b"user-edited" if change == "edited" else b"metadata")
                self.assertEqual(self.target.read_bytes(), b"metadata")
                self.assertEqual(self.queue_row()["status"], "completed")
                self.assertEqual(
                    len(strm_repo.list_strm_path_cleanup("guangya-meta:source")),
                    int(change == "edited"),
                )
                if change == "other_owner":
                    self.assertEqual(strm_repo.list_strm_index("guangya-meta:other")[0]["strm_path"], str(old))
                self.assertEqual(
                    {entry["path"] for entry in strm_repo.list_strm_refresh_entries()},
                    {str(self.target)},
                )
                with db.get_conn() as conn:
                    for table in ("strm_metadata_queue", "strm_index", "strm_path_cleanup", "strm_refresh_outbox"):
                        conn.execute(f"DELETE FROM {table}")
                self.target.unlink()

    def recover_without_download(self, expected_refresh_count=1):
        self.assertEqual(strm_repo.recover_stale_strm_metadata_jobs(force=True), 1)
        with patch(
            "app.modules.strm.requests.get",
            side_effect=AssertionError("restart must reuse committed bytes"),
        ):
            self.assertTrue(self.worker._process_one())
        self.assertEqual(self.queue_row()["status"], "completed")
        self.assertEqual(db.list_strm_failures(status="open"), [])
        self.assertEqual(len(strm_repo.list_strm_refresh_entries()), expected_refresh_count)

    def assert_refresh_policy_survives_crash(self, *, enabled, allow_emby):
        strm_repo.enqueue_strm_metadata_jobs([{
            **self.job,
            "refresh_policy": {
                "media_root": str(self.root / STRM_SUBDIR),
                "enabled": enabled, "allow_emby": allow_emby,
            },
        }], max_attempts=1)
        self.crash_after_install()
        self.recover_without_download(expected_refresh_count=int(enabled))
        self.assertEqual(
            [entry["allow_emby"] for entry in strm_repo.list_strm_refresh_entries()],
            [allow_emby] if enabled else [],
        )

    def test_real_exit_keeps_refresh_disabled_after_restart(self):
        self.assert_refresh_policy_survives_crash(enabled=False, allow_emby=False)

    def test_real_exit_keeps_emby_disabled_after_restart(self):
        self.assert_refresh_policy_survives_crash(enabled=True, allow_emby=False)

    def test_real_exit_after_install_before_ack_recovers_without_repeating_download(
        self,
    ):
        self.record_old_failure()
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        self.crash_after_install()
        self.assertEqual(len(db.list_strm_failures(status="open")), 1)
        self.recover_without_download()
        self.assertFalse(self.worker._process_one())

    def test_zip_restores_pending_installation_handoff_and_old_failure_together(self):
        from app.modules import backup
        from tests.test_ten_pass_process_restore_audit import runtime_paths

        self.record_old_failure()
        strm_repo.enqueue_strm_metadata_jobs([self.job], max_attempts=1)
        self.crash_after_install()
        paths = runtime_paths(self.database_path)
        archive = backup.create_backup(paths, reason="metadata-installed-before-ack")
        backup.verify_backup(archive)
        self.recover_without_download()
        strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())
        backup.restore_backup(paths, archive)
        db.init_db()
        self.assertEqual(self.queue_row()["status"], "running")
        self.assertEqual(len(db.list_strm_failures(status="open")), 1)
        self.recover_without_download()
