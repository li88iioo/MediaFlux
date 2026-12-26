from __future__ import annotations

from typing import cast
from app.clients.guangya import GuangYaClient

import hashlib
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from app import database as db
from app.repositories import strm as strm_repo
from app.clients.guangya import DirectoryEntryLimitError, GuangYaFile
from app.modules.scheduler import STRMScheduler, _merge_organize_changes
from app.modules.strm import (
    STRM_SUBDIR,
    _build_index_maps,
    _update_video_index_snapshot,
    clean_retired_strm_sources,
    generate_strm,
    sync_strm,
    sync_strm_incremental,
)
from tests.support import IsolatedDatabaseTestCase, PagedDirectoryTestMixin, isolated_test_database


class _IncrementalClient(PagedDirectoryTestMixin):
    def __init__(
        self,
        files: dict[str, GuangYaFile],
        *,
        list_error: Exception | None = None,
        allow_list: bool = False,
        listed_files: dict[str, GuangYaFile] | None = None,
    ):
        self.files = files
        self.list_calls = 0
        self.file_info_calls = 0
        self.list_error = list_error
        self.allow_list = allow_list
        self.listed_files = listed_files

    def file_info(self, file_id: str):
        self.file_info_calls += 1
        return self.files.get(file_id)

    def list_dir(self, file_id: str):
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        if not self.allow_list:
            raise AssertionError("小批量精准增量不应扫描目录")
        return [
            file for file in (self.listed_files or self.files).values()
            if (file.parent_id or "") == file_id
        ]

    def get_download_url(self, _file_id: str) -> str:
        raise AssertionError("视频增量不应获取元数据直链")


class _TreeClient(PagedDirectoryTestMixin):
    def __init__(self, tree: dict[str, list[GuangYaFile]]):
        self.tree = tree

    def list_dir(self, file_id: str):
        return list(self.tree.get(file_id, []))


class StrmP2IncrementalTests(IsolatedDatabaseTestCase):
    def setUp(self) -> None:
        # 调度器用例必须彼此隔离：失败结算会持久化重试目标并启动延迟 waiter。
        # 若沿用上一用例的队列，慢速 CI 中 waiter 可能在后续测试期间抢占全局锁。
        with db.get_conn() as conn:
            conn.execute("DELETE FROM strm_change_queue")

    def _new_scheduler(self) -> STRMScheduler:
        scheduler = STRMScheduler()
        self.addCleanup(scheduler.stop, 2.0)
        return scheduler

    @staticmethod
    def _fingerprint(path: Path) -> str:
        return f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}"

    def _run_full_schedule(self, root: str, source: dict, scan, *, process_retirements=False):
        scheduler = self._new_scheduler()
        values = {
            "GY_STRM_BASE_URL": "http://media.invalid",
            "STRM_ROOT": root,
            "STRM_VIDEO_EXTS": "mkv",
            "STRM_METADATA_EXTS": "",
        }
        retirement = clean_retired_strm_sources if process_retirements else Mock(return_value={
            "sources": 0, "blocked": 0, "cleaned": 0,
            "empty_dirs_cleaned": 0, "removed_paths": [],
            "removed_dir_paths": [], "errors": [], "stopped": False,
            "empty_dir_roots": [],
        })
        with patch.object(scheduler, "validate_config", return_value=""), patch(
            "app.modules.scheduler.configured_strm_source_plans",
            return_value=([source], ""),
        ), patch(
            "app.modules.scheduler.sync_strm", side_effect=scan,
        ), patch(
            "app.modules.scheduler.clean_retired_strm_sources", side_effect=retirement,
        ), patch(
            "app.modules.scheduler.clean_empty_strm_dirs",
            return_value={"empty_dirs_cleaned": 0, "removed_dir_paths": [], "stopped": False},
        ), patch(
            "app.modules.scheduler.reconcile_historical_strm",
        ), patch(
            "app.modules.scheduler.get",
            side_effect=lambda key, default="": values.get(key, default),
        ), patch("app.modules.scheduler.get_int", return_value=0), patch(
            "app.modules.scheduler.get_bool", return_value=False,
        ), patch(
            "app.modules.media_refresh_coordinator.enqueue_media_refresh_paths",
            side_effect=RuntimeError("offline test dispatch"),
        ), patch(
            "app.modules.scheduler._publish_linked_notification_threads",
        ), patch.object(scheduler, "_notify_scoped_results"):
            result = scheduler.run_blocking("manual", force_full=True)
        return result

    @staticmethod
    def _empty_stats(**updates) -> dict:
        stats = {
            "total": 0, "generated": 0, "created": 0, "updated": 0,
            "skipped": 0, "failed": 0,
            "metadata_total": 0, "metadata_generated": 0,
            "metadata_skipped": 0, "metadata_failed": 0,
            "metadata_cleaned": 0, "cleaned": 0, "clean_skipped": False,
            "empty_dirs_cleaned": 0, "directories": 0,
            "scan_elapsed_seconds": 0.0, "metadata_elapsed_seconds": 0.0,
            "error_samples": [], "changes": [], "omitted_count": 0,
        }
        stats.update(updates)
        return stats

    def test_dual_index_snapshot_preserves_unrelated_rows_and_clears_all_conflicts(self):
        with tempfile.TemporaryDirectory() as root:
            media_root = Path(root) / STRM_SUBDIR
            media_root.mkdir()
            target = media_root / "target.strm"
            target.write_text("payload", encoding="utf-8")
            rows = [
                {"file_id": "file", "strm_path": str(media_root / "old.strm"), "etag": "1", "size": 1,
                 "filename": "old.mkv", "content_fingerprint": ""},
                {"file_id": "conflict-a", "strm_path": str(target), "etag": "1", "size": 1,
                 "filename": "a.mkv", "content_fingerprint": ""},
                {"file_id": "conflict-b", "strm_path": str(target), "etag": "1", "size": 1,
                 "filename": "b.mkv", "content_fingerprint": ""},
                {"file_id": "other", "strm_path": str(media_root / "other.strm"), "etag": "1", "size": 1,
                 "filename": "other.mkv", "content_fingerprint": ""},
            ]
            by_id, by_path = _build_index_maps(rows, root)
            _update_video_index_snapshot(
                by_id, by_path,
                GuangYaFile("file", "target.mkv", False, 2, "2"), target, strm_root=root,
            )

            self.assertEqual(set(by_id), {"file", "other"})
            self.assertNotIn(str(media_root / "old.strm"), by_path)
            self.assertEqual(set(by_path[str(target)]), {"file"})
            self.assertEqual(set(by_path[str(media_root / "other.strm")]), {"other"})

    def test_incremental_upsert_never_scans_and_second_run_is_current(self):
        source_id = "incremental-source"
        video = GuangYaFile(
            "video-1", "Episode.S01E01.mkv", False, 1024, "etag-1", "target-dir"
        )
        client = _IncrementalClient({video.file_id: video})
        change = {
            "source_id": source_id, "kind": "video", "action": "upsert",
            "file_id": video.file_id, "rel_dir": "剧集/示例/Season 01",
            "name": video.name, "etag": video.etag, "size": video.size,
            "parent_id": video.parent_id,
        }
        with tempfile.TemporaryDirectory() as root:
            first = sync_strm_incremental(
                source_id, [change], "http://media.invalid", root, client=cast(GuangYaClient, client),
            )
            second = sync_strm_incremental(
                source_id, [change], "http://media.invalid", root, client=cast(GuangYaClient, client),
            )
            updated_video = GuangYaFile(
                video.file_id, video.name, False, video.size, "etag-2", video.parent_id
            )
            client.files[video.file_id] = updated_video
            updated_change = {**change, "etag": updated_video.etag}
            third = sync_strm_incremental(
                source_id, [updated_change], "http://media.invalid", root, client=cast(GuangYaClient, client),
            )
            generated = list((Path(root) / STRM_SUBDIR).rglob("*.strm"))

        self.assertEqual(first["generated"], 1)
        self.assertEqual(first["created"], 1)
        self.assertEqual(first["updated"], 0)
        self.assertEqual(first["scanned_files"], 0)
        self.assertEqual(second["skipped"], 1)
        self.assertEqual(third["generated"], 1)
        self.assertEqual(third["created"], 0)
        self.assertEqual(third["updated"], 1)
        self.assertFalse(first["fallback_required"])
        self.assertEqual(client.list_calls, 0)
        self.assertEqual(client.file_info_calls, 3)
        self.assertEqual(len(generated), 1)

    def test_incremental_index_work_is_bounded_by_changes_not_source_size(self):
        for kind, action in (("video", "upsert"), ("video", "remove"),
                             ("metadata", "upsert"), ("metadata", "remove")):
            with self.subTest(kind=kind, action=action):
                costs = []
                for background in (400, 4000):
                    with isolated_test_database(), tempfile.TemporaryDirectory() as root:
                        source = "incremental-cost"
                        namespace = f"guangya{'-meta' if kind == 'metadata' else ''}:{source}"
                        file = GuangYaFile("changed", "Movie.mkv" if kind == "video" else "Movie.nfo",
                                           False, 1024, "etag", source)
                        if kind == "video":
                            target = generate_strm(file, "", "http://media.invalid", root)
                        else:
                            target = Path(root) / STRM_SUBDIR / file.name
                            target.parent.mkdir(parents=True)
                            target.write_bytes(b"m" * file.size)
                        strm_repo.upsert_strm_index(
                            namespace, file.file_id, file.etag, file.size, file.name,
                            str(target), self._fingerprint(target),
                        )
                        with db.get_conn() as conn:
                            conn.executemany(
                                "INSERT INTO strm_index(source,file_id,strm_path,created_at) VALUES(?,?,?,?)",
                                ((f"{prefix}:{source}", f"background-{i}", str(Path(root) / f"unused-{i}"), db.now())
                                 for prefix in ("guangya", "guangya-meta") for i in range(background)),
                            )
                        real_get_conn = db.get_conn
                        steps = [0]

                        @contextmanager
                        def measured():
                            with real_get_conn() as conn:
                                # 排除每个新连接的 schema prepare，不改变业务查询计划。
                                conn.execute("SELECT 1 FROM strm_index LIMIT 0").fetchall()

                                def count():
                                    steps[0] += 1
                                    return 0

                                conn.set_progress_handler(count, 1)
                                yield conn

                        needs_parent = action == "remove" or kind == "metadata"
                        client = _IncrementalClient(
                            {file.file_id: file} if action == "upsert" else {}, allow_list=needs_parent,
                        )
                        with patch.object(db, "get_conn", measured):
                            stats = sync_strm_incremental(
                                source, [{"source_id": source, "kind": kind, "action": action,
                                          "file_id": file.file_id, "name": file.name, "parent_id": source}],
                                "http://media.invalid", root, client=cast(GuangYaClient, client),
                                metadata_exts={"nfo"},
                            )
                        self.assertFalse(stats["fallback_required"], stats)
                        self.assertEqual(target.exists(), action == "upsert")
                        self.assertEqual(stats["skipped" if kind == "video" else "metadata_skipped"],
                                         int(action == "upsert"))
                        self.assertEqual(stats["cleaned" if kind == "video" else "metadata_cleaned"],
                                         int(action == "remove"))
                        self.assertEqual(client.list_calls, int(needs_parent))
                        with db.get_conn() as conn:
                            self.assertEqual(conn.execute(
                                "SELECT COUNT(*) FROM strm_index WHERE file_id LIKE 'background-%'",
                            ).fetchone()[0], 2 * background)
                        costs.append(steps[0])
                self.assertLessEqual(costs[1], costs[0] * 2 + 500,
                                     f"相同单项变化不应随无关索引线性增长，SQLite steps={costs}")

    def test_incremental_threshold_retires_indexed_file_and_refreshes_old_path(self):
        source_id = "incremental-threshold-existing"
        source_key = f"guangya:{source_id}"
        metadata_key = f"guangya-meta:{source_id}"
        large = GuangYaFile(
            "video-1", "Movie.mkv", False, 20 * 1024 * 1024,
            "etag-large", source_id,
        )
        client = _IncrementalClient({large.file_id: large}, allow_list=True)
        change = {
            "source_id": source_id, "kind": "video", "action": "upsert",
            "file_id": large.file_id, "rel_dir": "",
            "name": large.name, "etag": large.etag, "size": large.size,
            "parent_id": large.parent_id,
        }
        with tempfile.TemporaryDirectory() as root:
            first = sync_strm_incremental(
                source_id, [change], "http://media.invalid", root,
                client=cast(GuangYaClient, client), skip_threshold_mb=10,
            )
            old_path = Path(root) / STRM_SUBDIR / "Movie.strm"
            self.assertTrue(old_path.exists())
            metadata_path = old_path.with_suffix(".nfo")
            metadata_path.write_text("metadata", encoding="utf-8")
            strm_repo.upsert_strm_index(
                metadata_key, large.file_id, "metadata-etag",
                metadata_path.stat().st_size, "Movie.nfo", str(metadata_path),
                self._fingerprint(metadata_path),
            )
            small = GuangYaFile(
                large.file_id, large.name, False, 1024 * 1024,
                "etag-small", large.parent_id,
            )
            client.files[small.file_id] = small
            stats = sync_strm_incremental(
                source_id,
                [{**change, "etag": small.etag, "size": small.size}],
                "http://media.invalid", root,
                client=cast(GuangYaClient, client), skip_threshold_mb=10,
            )

            self.assertFalse(old_path.exists())
            self.assertEqual(strm_repo.list_strm_index(source_key), [])
            metadata_rows = strm_repo.list_strm_index(metadata_key)
            self.assertEqual([row["file_id"] for row in metadata_rows], [large.file_id])
            self.assertTrue(metadata_path.exists())

        self.assertEqual(first["generated"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["cleaned"], 1)
        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["changed_strm_paths"], [str(old_path)])
        self.assertEqual(client.list_calls, 1)

    def test_incremental_threshold_reuses_full_scan_winner_or_preserves_old_target(self):
        mb = 1024**2
        folder = GuangYaFile("movies", "Movies", True, parent_id="source")
        large = GuangYaFile("primary", "Movie.mkv", False, 30 * mb, "large", folder.file_id)
        small = GuangYaFile(large.file_id, large.name, False, mb, "small", folder.file_id)
        alternate = GuangYaFile("alternate", "Movie.mp4", False, 20 * mb, "alternate", folder.file_id)
        fallback = GuangYaFile("fallback", "Movie.mkv", False, 15 * mb, "fallback", folder.file_id)
        change = {"source_id": "source", "file_id": small.file_id, "rel_dir": "Movies",
                  "parent_id": small.parent_id, "name": small.name, "etag": small.etag, "size": small.size}

        for scenario in ("complete", "incomplete", "both_shrink", "rerank", "rerank_reversed", "rerank_fresh"):
            with self.subTest(scenario=scenario), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                options = dict(source_dir_id="source", base_url="http://media.invalid", strm_root=root,
                               skip_threshold_mb=10, video_exts={"mkv", "mp4"})
                files = (folder, large, alternate, fallback)
                client = _IncrementalClient({file.file_id: file for file in files}, allow_list=True)
                baseline = sync_strm(**options, client=cast(GuangYaClient, client))
                self.assertEqual(baseline["generated"], 1)
                target = Path(root) / STRM_SUBDIR / "Movies" / "Movie.strm"
                original = target.read_text()
                self.assertIn("/playgy/primary/", original)
                # 列表仍有缩小前的大小，单文件详情已经确认版本变化。
                client.listed_files = dict(client.files)
                client.files[small.file_id] = small
                changes = [change]
                incomplete = scenario == "incomplete"
                if incomplete:
                    client.list_error = DirectoryEntryLimitError("目录未读完")
                winner = alternate
                if scenario == "both_shrink" or scenario.startswith("rerank"):
                    alternate_size = mb if scenario == "both_shrink" else 12 * mb
                    client.files[alternate.file_id] = GuangYaFile(
                        alternate.file_id, alternate.name, False, alternate_size, "small-alternate", alternate.parent_id,
                    )
                    changes.append({**change, "file_id": alternate.file_id, "name": alternate.name,
                                    "etag": "small-alternate", "size": alternate_size})
                    winner = fallback
                if scenario == "rerank_reversed":
                    changes.reverse()
                if scenario == "rerank_fresh":
                    client.listed_files = None

                stats = sync_strm_incremental(**options, changes=changes, client=cast(GuangYaClient, client))
                rows = strm_repo.list_strm_index("guangya:source")
                self.assertEqual(stats["fallback_required"], incomplete, stats)
                if incomplete:
                    self.assertEqual([row["file_id"] for row in rows], [large.file_id])
                    self.assertEqual(target.read_text(), original)
                    self.assertEqual(stats["changed_strm_paths"], [])
                else:
                    self.assertEqual(stats["generated"], 1)
                    self.assertEqual([row["file_id"] for row in rows], [winner.file_id])
                    self.assertIn(f"/playgy/{winner.file_id}/", target.read_text())
                    self.assertEqual(stats["changed_strm_paths"], [str(target)])
                    client.listed_files = None
                    full = sync_strm(**options, client=cast(GuangYaClient, client))
                    self.assertEqual((full["generated"], full["cleaned"]), (0, 0))

    def test_incremental_threshold_without_index_is_idempotent_without_scan(self):
        source_id = "incremental-threshold-new"
        small = GuangYaFile(
            "small-video", "Sample.mkv", False, 1024 * 1024,
            "etag-small", "season-dir",
        )
        client = _IncrementalClient({small.file_id: small})
        change = {
            "source_id": source_id, "kind": "video", "action": "upsert",
            "file_id": small.file_id, "rel_dir": "剧集/Season 01",
            "name": small.name, "etag": small.etag, "size": small.size,
            "parent_id": small.parent_id,
        }
        with tempfile.TemporaryDirectory() as root:
            first = sync_strm_incremental(
                source_id, [change], "http://media.invalid", root,
                client=cast(GuangYaClient, client), skip_threshold_mb=10,
            )
            second = sync_strm_incremental(
                source_id, [change], "http://media.invalid", root,
                client=cast(GuangYaClient, client), skip_threshold_mb=10,
            )
            generated = list((Path(root) / STRM_SUBDIR).rglob("*.strm"))

        self.assertEqual(first["skipped"], 1)
        self.assertEqual(second["skipped"], 1)
        self.assertEqual(first["cleaned"], 0)
        self.assertEqual(second["cleaned"], 0)
        self.assertFalse(first["fallback_required"])
        self.assertFalse(second["fallback_required"])
        self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_id}"), [])
        self.assertEqual(generated, [])
        self.assertEqual(client.list_calls, 0)

    def test_incremental_threshold_delete_failure_preserves_old_file_and_index(self):
        source_id = "incremental-threshold-delete-failure"
        source_key = f"guangya:{source_id}"
        large = GuangYaFile(
            "video-1", "Movie.mkv", False, 20 * 1024 * 1024,
            "etag-large", source_id,
        )
        client = _IncrementalClient({large.file_id: large}, allow_list=True)
        change = {
            "source_id": source_id, "kind": "video", "action": "upsert",
            "file_id": large.file_id, "rel_dir": "",
            "name": large.name, "etag": large.etag, "size": large.size,
            "parent_id": large.parent_id,
        }
        original_unlink = Path.unlink
        with tempfile.TemporaryDirectory() as root:
            sync_strm_incremental(
                source_id, [change], "http://media.invalid", root,
                client=cast(GuangYaClient, client), skip_threshold_mb=10,
            )
            old_path = Path(root) / STRM_SUBDIR / "Movie.strm"
            old_content = old_path.read_text(encoding="utf-8")
            small = GuangYaFile(
                large.file_id, large.name, False, 1024 * 1024,
                "etag-small", large.parent_id,
            )
            client.files[small.file_id] = small

            old_inode = old_path.stat().st_ino
            failed = []

            def fail_old_unlink(path_obj, *args, **kwargs):
                if path_obj.is_file() and path_obj.stat().st_ino == old_inode:
                    failed.append(path_obj)
                    raise OSError("threshold cleanup unlink failed")
                return original_unlink(path_obj, *args, **kwargs)

            with patch.object(Path, "unlink", new=fail_old_unlink):
                stats = sync_strm_incremental(
                    source_id,
                    [{**change, "etag": small.etag, "size": small.size}],
                    "http://media.invalid", root,
                    client=cast(GuangYaClient, client), skip_threshold_mb=10,
                )

            rows = strm_repo.list_strm_index(source_key)
            self.assertEqual(len(failed), 1, "必须实际触发原文件删除失败")
            self.assertTrue(old_path.exists())
            self.assertEqual(old_path.read_text(encoding="utf-8"), old_content)

        self.assertTrue(stats["fallback_required"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["file_id"], large.file_id)
        self.assertEqual(rows[0]["size"], large.size)
        self.assertEqual(rows[0]["strm_path"], str(old_path))
        self.assertEqual(stats["changed_strm_paths"], [])

    def test_incremental_upserts_batch_verify_shared_parent_snapshot(self):
        source_id = "incremental-parent-batch"
        parent_id = "season-dir"
        videos = {
            f"video-{index}": GuangYaFile(
                f"video-{index}",
                f"Episode.S01E{index:02d}.mkv",
                False,
                1024 + index,
                f"etag-{index}",
                parent_id,
            )
            for index in range(1, 7)
        }
        client = _IncrementalClient(videos, allow_list=True)
        changes = [{
            "source_id": source_id,
            "kind": "video",
            "action": "upsert",
            "file_id": video.file_id,
            "rel_dir": "动漫/示例/Season 01",
            "name": video.name,
            "etag": video.etag,
            "size": video.size,
            "parent_id": video.parent_id,
        } for video in videos.values()]

        with tempfile.TemporaryDirectory() as root:
            stats = sync_strm_incremental(
                source_id,
                changes,
                "http://media.invalid",
                root,
                client=cast(GuangYaClient, client),
            )

        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["generated"], 6)
        self.assertEqual(stats["incremental_parent_batches"], 1)
        self.assertEqual(stats["incremental_parent_batch_files"], 6)
        self.assertEqual(stats["incremental_parent_batch_fallbacks"], 0)
        self.assertEqual(stats["incremental_parent_batch_rechecks"], 0)
        self.assertEqual(stats["incremental_file_info_requests"], 0)
        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.file_info_calls, 0)

    def test_incremental_parent_snapshot_failure_falls_back_to_file_info(self):
        source_id = "incremental-parent-fallback"
        parent_id = "season-dir"
        videos = {
            f"video-{index}": GuangYaFile(
                f"video-{index}", f"Episode{index}.mkv", False,
                1024, f"etag-{index}", parent_id,
            )
            for index in range(1, 5)
        }
        client = _IncrementalClient(
            videos,
            list_error=RuntimeError("temporary list failure"),
        )
        changes = [{
            "source_id": source_id,
            "kind": "video",
            "action": "upsert",
            "file_id": video.file_id,
            "rel_dir": "剧集/示例/Season 01",
            "name": video.name,
            "etag": video.etag,
            "size": video.size,
            "parent_id": video.parent_id,
        } for video in videos.values()]

        with tempfile.TemporaryDirectory() as root:
            stats = sync_strm_incremental(
                source_id,
                changes,
                "http://media.invalid",
                root,
                client=cast(GuangYaClient, client),
            )

        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["generated"], 4)
        self.assertEqual(stats["incremental_parent_batches"], 0)
        self.assertEqual(stats["incremental_parent_batch_fallbacks"], 1)
        self.assertEqual(stats["incremental_parent_batch_rechecks"], 0)
        self.assertEqual(stats["incremental_file_info_requests"], 4)
        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.file_info_calls, 4)

    def test_incremental_parent_snapshot_lag_rechecks_file_info(self):
        source_id = "incremental-parent-missing"
        parent_id = "season-dir"
        videos = {
            f"video-{index}": GuangYaFile(
                f"video-{index}", f"Episode{index}.mkv", False,
                1024, f"etag-{index}", parent_id,
            )
            for index in range(1, 5)
        }
        listed_files = {
            file_id: video
            for file_id, video in videos.items()
            if file_id != "video-4"
        }
        client = _IncrementalClient(
            videos,
            allow_list=True,
            listed_files=listed_files,
        )
        changes = [{
            "source_id": source_id,
            "kind": "video",
            "action": "upsert",
            "file_id": video.file_id,
            "rel_dir": "剧集/示例/Season 01",
            "name": video.name,
            "etag": video.etag,
            "size": video.size,
            "parent_id": video.parent_id,
        } for video in videos.values()]

        with tempfile.TemporaryDirectory() as root:
            stats = sync_strm_incremental(
                source_id,
                changes,
                "http://media.invalid",
                root,
                client=cast(GuangYaClient, client),
            )

        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["generated"], 4)
        self.assertEqual(stats["incremental_parent_batches"], 1)
        self.assertEqual(stats["incremental_parent_batch_rechecks"], 1)
        self.assertEqual(stats["incremental_file_info_requests"], 1)
        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.file_info_calls, 1)

    def test_incremental_parent_recheck_still_rejects_missing_remote_file(self):
        source_id = "incremental-parent-removed"
        parent_id = "season-dir"
        remote = {
            f"video-{index}": GuangYaFile(
                f"video-{index}", f"Episode{index}.mkv", False,
                1024, f"etag-{index}", parent_id,
            )
            for index in range(1, 4)
        }
        removed = GuangYaFile(
            "video-4", "Episode4.mkv", False, 1024, "etag-4", parent_id
        )
        client = _IncrementalClient(remote, allow_list=True)
        changes = [{
            "source_id": source_id,
            "kind": "video",
            "action": "upsert",
            "file_id": video.file_id,
            "rel_dir": "剧集/示例/Season 01",
            "name": video.name,
            "etag": video.etag,
            "size": video.size,
            "parent_id": video.parent_id,
        } for video in [*remote.values(), removed]]

        with tempfile.TemporaryDirectory() as root:
            stats = sync_strm_incremental(
                source_id,
                changes,
                "http://media.invalid",
                root,
                client=cast(GuangYaClient, client),
            )

        self.assertTrue(stats["fallback_required"])
        self.assertEqual(stats["failed"], 1)
        self.assertIn("对象已不存在", stats["fallback_reason"])
        self.assertEqual(stats["incremental_parent_batches"], 1)
        self.assertEqual(stats["incremental_parent_batch_rechecks"], 1)
        self.assertEqual(stats["incremental_file_info_requests"], 1)
        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.file_info_calls, 1)

    def test_incremental_upsert_migrates_legacy_double_suffix_path(self):
        source_id = "incremental-double-suffix"
        source_key = f"guangya:{source_id}"
        video = GuangYaFile("video", "Movie.mkv", False, 100, "etag", "target")
        client = _IncrementalClient({video.file_id: video})
        with tempfile.TemporaryDirectory() as root:
            old_path = Path(root) / STRM_SUBDIR / "电影" / "Movie.mkv.strm"
            old_path.parent.mkdir(parents=True)
            payload = generate_strm(
                video, "电影", "http://media.invalid", root
            ).read_text(encoding="utf-8")
            new_path = Path(root) / STRM_SUBDIR / "电影" / "Movie.strm"
            new_path.unlink()
            old_path.write_text(payload, encoding="utf-8")
            strm_repo.upsert_strm_index(
                source_key, video.file_id, video.etag, video.size, video.name,
                str(old_path), self._fingerprint(old_path),
            )

            stats = sync_strm_incremental(
                source_id,
                [{
                    "source_id": source_id, "kind": "video", "action": "upsert",
                    "file_id": video.file_id, "rel_dir": "电影",
                    "name": video.name, "etag": video.etag, "size": video.size,
                    "parent_id": video.parent_id,
                }],
                "http://media.invalid", root, client=cast(GuangYaClient, client),
            )
            row = strm_repo.list_strm_index(source_key)[0]
            old_exists = old_path.exists()
            new_exists = new_path.exists()
            expected_new_path = str(new_path)

        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["created"], 0)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["cleaned"], 1)
        self.assertFalse(old_exists)
        self.assertTrue(new_exists)
        self.assertEqual(row["strm_path"], expected_new_path)

    def test_incremental_rename_removes_old_index_and_old_local_file(self):
        source_id = "incremental-rename"
        source_key = f"guangya:{source_id}"
        old = GuangYaFile("old", "Old.mkv", False, 100, "old-etag", "target")
        new = GuangYaFile("new", "New.mkv", False, 200, "new-etag", "target")
        client = _IncrementalClient({
            new.file_id: new,
            "movies": GuangYaFile("movies", "电影", True, parent_id=source_id),
            "target": GuangYaFile("target", "示例", True, parent_id="movies"),
        }, allow_list=True)
        with tempfile.TemporaryDirectory() as root:
            old_path = generate_strm(old, "电影/示例", "http://media.invalid", root)
            strm_repo.upsert_strm_index(
                source_key, old.file_id, old.etag, old.size, old.name,
                str(old_path), self._fingerprint(old_path),
            )
            stats = sync_strm_incremental(
                source_id,
                [
                    {
                        "source_id": source_id, "kind": "video", "action": "upsert",
                        "file_id": new.file_id, "rel_dir": "电影/示例",
                        "name": new.name, "etag": new.etag, "size": new.size,
                        "parent_id": new.parent_id,
                    },
                    {
                        "source_id": source_id, "kind": "video", "action": "remove",
                        "file_id": old.file_id,
                    },
                ],
                "http://media.invalid", root, client=cast(GuangYaClient, client),
            )
            rows = strm_repo.list_strm_index(source_key)
            new_files = list((Path(root) / STRM_SUBDIR).rglob("New.strm"))
            old_exists = old_path.exists()

        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["cleaned"], 1)
        self.assertFalse(old_exists)
        self.assertEqual([row["file_id"] for row in rows], ["new"])
        self.assertEqual(len(new_files), 1)
        self.assertEqual(client.list_calls, 3)

    def test_full_sync_same_file_id_rename_counts_as_update(self):
        source_id = "full-rename"
        source_key = f"guangya:{source_id}"
        old = GuangYaFile("video", "Old.mkv", False, 100, "old-etag", source_id)
        renamed = GuangYaFile("video", "New.mkv", False, 100, "new-etag", source_id)
        client = _TreeClient({source_id: [renamed]})
        with tempfile.TemporaryDirectory() as root:
            old_path = generate_strm(old, "", "http://media.invalid", root)
            strm_repo.upsert_strm_index(
                source_key, old.file_id, old.etag, old.size, old.name,
                str(old_path), self._fingerprint(old_path),
            )

            stats = sync_strm(
                source_id, "http://media.invalid", root, client=cast(GuangYaClient, client),
                clean_empty_dirs=False,
            )
            new_files = list((Path(root) / STRM_SUBDIR).rglob("New.strm"))
            old_exists = old_path.exists()

        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["created"], 0)
        self.assertEqual(stats["updated"], 1)
        self.assertEqual(stats["cleaned"], 1)
        self.assertFalse(old_exists)
        self.assertEqual(len(new_files), 1)

    def test_incremental_remote_snapshot_change_requests_full_fallback(self):
        source_id = "incremental-stale"
        current = GuangYaFile("video", "Renamed.mkv", False, 100, "new", "target")
        client = _IncrementalClient({current.file_id: current})
        with tempfile.TemporaryDirectory() as root:
            stats = sync_strm_incremental(
                source_id,
                [{
                    "source_id": source_id, "kind": "video", "action": "upsert",
                    "file_id": current.file_id, "rel_dir": "电影",
                    "name": "Original.mkv", "etag": "old", "size": 100,
                    "parent_id": "target",
                }],
                "http://media.invalid", root, client=cast(GuangYaClient, client),
            )

        self.assertTrue(stats["fallback_required"])
        self.assertEqual(stats["failed"], 1)
        self.assertIn("名称已变化", stats["fallback_reason"])

    def test_sync_deletes_every_index_conflict_for_same_target_path(self):
        source_id = "multi-conflict"
        source_key = f"guangya:{source_id}"
        winner = GuangYaFile("winner", "Movie.mkv", False, 300, "winner", source_id)
        for incremental in (False, True):
            with self.subTest(incremental=incremental), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                target = Path(root) / STRM_SUBDIR / "Movie.strm"
                target.parent.mkdir(parents=True)
                target.write_text("old", encoding="utf-8")
                for file_id in ("old-a", "old-b"):
                    strm_repo.upsert_strm_index(
                        source_key, file_id, "old", 1, "Movie.mkv", str(target),
                        f"sha256:{hashlib.sha256(b'old').hexdigest()}",
                    )
                stats = sync_strm_incremental(
                    source_id, [{"source_id": source_id, "file_id": winner.file_id}],
                    "http://media.invalid", root,
                    client=cast(GuangYaClient, _IncrementalClient({winner.file_id: winner}, allow_list=True)),
                ) if incremental else sync_strm(
                    source_id, "http://media.invalid", root,
                    client=cast(GuangYaClient, _TreeClient({source_id: [winner]})),
                )
                rows = strm_repo.list_strm_index(source_key)
                self.assertEqual(stats["generated"], 1)
                self.assertEqual([row["file_id"] for row in rows], ["winner"])

    def test_smaller_or_tied_incremental_duplicate_preserves_full_scan_winner(self):
        for size, winner_id, duplicate_id in ((300, "large", "small"), (100, "a", "z")):
            with self.subTest(winner=winner_id), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                winner = GuangYaFile(winner_id, "Movie.mkv", False, size, "winner", "source")
                duplicate = GuangYaFile(duplicate_id, "Movie.mp4", False, 100, "duplicate", "source")
                options = dict(source_dir_id="source", base_url="http://media.invalid", strm_root=root,
                               video_exts={"mkv", "mp4"})
                full_client = _TreeClient({"source": [duplicate, winner]})
                sync_strm(**options, client=cast(GuangYaClient, full_client))
                target = Path(root) / STRM_SUBDIR / "Movie.strm"
                before = (target.read_bytes(), target.stat().st_mtime_ns)
                strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())
                client = _IncrementalClient({item.file_id: item for item in (duplicate, winner)})
                for _ in range(2):
                    stats = sync_strm_incremental(**options, changes=[{
                        "source_id": "source", "file_id": duplicate.file_id,
                    }], client=cast(GuangYaClient, client))
                    self.assertFalse(stats["fallback_required"], stats)
                    self.assertEqual(stats["generated"], 0)
                    self.assertEqual(stats["duplicates_skipped"], 1)
                    self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), before)
                    self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya:source")], [winner_id])
                    self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
                self.assertEqual(client.list_calls, 0)
                self.assertEqual(sync_strm(**options, client=cast(GuangYaClient, full_client))["generated"], 0)

    def test_incremental_reranks_when_live_index_owner_loses_ground(self):
        for state in ("smaller", "deleted", "renamed"):
            with self.subTest(state=state), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                owner = GuangYaFile("owner", "Movie.mkv", False, 300, "v1", "source")
                alternate = GuangYaFile("alternate", "Movie.mp4", False, 250, "other", "source")
                event = GuangYaFile("event", "Movie.avi", False, 200, "event", "source")
                client = _IncrementalClient({file.file_id: file for file in (owner, alternate)}, allow_list=True)
                options = dict(source_dir_id="source", base_url="http://media.invalid", strm_root=root,
                               video_exts={"mkv", "mp4", "avi"}, client=cast(GuangYaClient, client))
                self.assertEqual(sync_strm(**options)["generated"], 1)
                target = Path(root) / STRM_SUBDIR / "Movie.strm"
                self.assertIn("/playgy/owner/", target.read_text())
                client.files[event.file_id] = event
                changes = [{**vars(event), "source_id": "source", "rel_dir": ""}]
                lists = client.list_calls
                self.assertEqual(sync_strm_incremental(**options, changes=changes)["generated"], 0)
                self.assertEqual(client.list_calls, lists)

                # The directory list can still contain the old version when its detail has changed.
                client.listed_files = dict(client.files)
                if state == "deleted":
                    del client.files[owner.file_id]
                else:
                    client.files[owner.file_id] = GuangYaFile(
                        owner.file_id, "Other.mkv" if state == "renamed" else owner.name, False,
                        150 if state == "smaller" else owner.size, "v2", "source",
                    )
                result = sync_strm_incremental(**options, changes=changes)
                self.assertFalse(result["fallback_required"], result)
                self.assertEqual(result["generated"], 1)
                self.assertIn("/playgy/alternate/", target.read_text())
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya:source")],
                                 [alternate.file_id])
                self.assertEqual(client.list_calls, lists + 1)
                client.listed_files = None
                sync_strm(**options)
                self.assertIn("/playgy/alternate/", target.read_text())

    def test_incremental_uses_live_conflict_instead_of_stale_index_size(self):
        for state in ("deleted", "renamed", "smaller", "moved", "unreadable"):
            with self.subTest(state=state), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                old = GuangYaFile("old", "Movie.mkv", False, 300, "old", "source")
                new = GuangYaFile("new", "Movie.mp4", False, 100, "new", "source")
                options = dict(source_dir_id="source", base_url="http://media.invalid", strm_root=root,
                               video_exts={"mkv", "mp4"})
                sync_strm(**options, client=cast(GuangYaClient, _TreeClient({"source": [old]})))
                target = Path(root) / STRM_SUBDIR / "Movie.strm"
                before = target.read_bytes()
                files = {"new": new}
                if state != "deleted":
                    files["old"] = GuangYaFile("old", "Other.mkv" if state == "renamed" else "Movie.mkv",
                                               False, 50 if state == "smaller" else 300, "fresh",
                                               "elsewhere" if state == "moved" else "source")
                client = _IncrementalClient(files, allow_list=True)
                original_info = client.file_info

                def read_info(file_id):
                    if state == "unreadable" and file_id == "old":
                        raise OSError("isolated conflict lookup unavailable")
                    return original_info(file_id)

                with patch.object(client, "file_info", side_effect=read_info):
                    stats = sync_strm_incremental(**options, changes=[{
                        "source_id": "source", "file_id": "new",
                    }], client=cast(GuangYaClient, client))
                uncertain = state in {"unreadable", "moved"}
                self.assertEqual(stats["fallback_required"], uncertain)
                self.assertEqual(stats["generated"], 0 if uncertain else 1)
                self.assertEqual(target.read_bytes() == before, uncertain)
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya:source")],
                                 ["old"] if uncertain else ["new"])

    def test_incremental_better_candidate_or_changed_filter_replaces_existing_winner(self):
        for reason in ("larger", "same-size-id", "old-type-excluded"):
            with self.subTest(reason=reason), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                old = GuangYaFile("z", "Movie.mkv", False, 100, "old", "source")
                new = GuangYaFile("a", "Movie.mp4", False, 200 if reason == "larger" else 100, "new", "source")
                options = dict(source_dir_id="source", base_url="http://media.invalid", strm_root=root,
                               video_exts={"mkv", "mp4"})
                sync_strm(**options, client=cast(GuangYaClient, _TreeClient({"source": [old]})))
                if reason == "old-type-excluded":
                    options["video_exts"] = {"mp4"}
                    old.size = 300
                stats = sync_strm_incremental(**options, changes=[{
                    "source_id": "source", "file_id": "a",
                }], client=cast(GuangYaClient, _IncrementalClient({"a": new, "z": old},
                                                                  allow_list=reason == "old-type-excluded")))
                self.assertFalse(stats["fallback_required"], stats)
                self.assertEqual(stats["generated"], 1)
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya:source")], ["a"])
                complete = sync_strm(**options, client=cast(GuangYaClient, _TreeClient({"source": [old, new]})))
                self.assertEqual(complete["generated"], 0)

    def test_incremental_losing_rename_cleans_its_old_path_without_touching_winner(self):
        with isolated_test_database(), tempfile.TemporaryDirectory() as root:
            winner = GuangYaFile("winner", "Movie.mkv", False, 300, "winner", "source")
            old = GuangYaFile("loser", "Other.mp4", False, 100, "old", "source")
            options = dict(source_dir_id="source", base_url="http://media.invalid", strm_root=root,
                           video_exts={"mkv", "mp4"})
            sync_strm(**options, client=cast(GuangYaClient, _TreeClient({"source": [winner, old]})))
            target = Path(root) / STRM_SUBDIR / "Movie.strm"
            before = target.read_bytes()
            moved = GuangYaFile("loser", "Movie.mp4", False, 100, "new", "source")
            client = _IncrementalClient({"loser": moved, "winner": winner}, allow_list=True)
            stats = sync_strm_incremental(**options, changes=[{
                "source_id": "source", "file_id": "loser",
            }], client=cast(GuangYaClient, client))
            self.assertFalse(stats["fallback_required"], stats)
            self.assertEqual(stats["generated"], 0)
            self.assertEqual(stats["cleaned"], 1)
            self.assertEqual(target.read_bytes(), before)
            self.assertFalse((target.parent / "Other.strm").exists())
            self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya:source")], ["winner"])
            self.assertEqual(client.list_calls, 1)

    def test_incremental_mutual_rename_keeps_latest_owners_and_relative_old_paths(self):
        source = "incremental-swap"
        namespace = f"guangya:{source}"
        old_files = [GuangYaFile("a", "A.mkv", False, 100, "a", "movie"),
                     GuangYaFile("b", "B.mkv", False, 100, "b", "movie")]
        new_files = [GuangYaFile("a", "B.mkv", False, 100, "new-a", "movie"),
                     GuangYaFile("b", "A.mkv", False, 100, "new-b", "movie")]
        client = _IncrementalClient({
            "movie": GuangYaFile("movie", "Movie", True, parent_id=source),
            **{file.file_id: file for file in new_files},
        }, allow_list=True)
        with tempfile.TemporaryDirectory() as root:
            for file in old_files:
                target = generate_strm(file, "Movie", "http://media.invalid", root)
                stored = str(target.relative_to(root)) if file.file_id == "a" else str(target)
                strm_repo.upsert_strm_index(
                    namespace, file.file_id, file.etag, file.size, file.name,
                    stored, self._fingerprint(target),
                )
            stats = sync_strm_incremental(
                source, [{"source_id": source, "file_id": f" {file.file_id} " if file.file_id == "a" else file.file_id,
                          "rel_dir": "Movie"}
                         for file in new_files],
                "http://media.invalid", root, client=cast(GuangYaClient, client),
            )
            self.assertFalse(stats["fallback_required"], stats)
            self.assertEqual(stats["generated"], 2)
            self.assertEqual(stats["updated"], 1)
            self.assertEqual(stats["created"], 1)
            rows = {row["file_id"]: row for row in strm_repo.list_strm_index(namespace)}
            self.assertEqual(set(rows), {"a", "b"})
            for file in new_files:
                target = Path(rows[file.file_id]["strm_path"])
                expected = generate_strm(file, "Expected", "http://media.invalid", root)
                self.assertEqual(target.read_bytes(), expected.read_bytes())
                self.assertEqual(rows[file.file_id]["content_fingerprint"], self._fingerprint(target))
            self.assertEqual(client.list_calls, 2)

    def test_scheduler_routes_trusted_organize_changes_to_incremental(self):
        scheduler = self._new_scheduler()
        source = {"id": "source", "name": "来源", "rel_prefix": ""}
        changes = [{
            "source_id": "source", "kind": "video", "action": "upsert",
            "file_id": "video", "name": "Movie.mkv",
        }]
        values = {
            "GY_STRM_BASE_URL": "http://media.invalid",
            "STRM_ROOT": "/tmp/p2-incremental",
        }
        incremental_stats = self._empty_stats(
            total=1, skipped=1, mode="incremental",
            fallback_required=False, fallback_reason="",
        )
        with patch.object(scheduler, "validate_config", return_value=""), patch.object(
            scheduler, "_source_dirs", return_value=[source]
        ), patch.object(scheduler, "_video_exts", return_value={"mkv"}), patch.object(
            scheduler, "_metadata_exts", return_value=set()
        ), patch.object(scheduler, "_refresh_media_servers", return_value={}), patch.object(
            scheduler, "_notify_success"
        ), patch.object(scheduler, "_notify_details"), patch(
            "app.modules.scheduler.sync_strm_incremental", return_value=incremental_stats
        ) as incremental, patch("app.modules.scheduler.sync_strm") as full, patch(
            "app.modules.scheduler.get", side_effect=lambda key, default="": values.get(key, default)
        ), patch("app.modules.scheduler.get_int", return_value=0):
            result = scheduler.run_blocking("organize", organize_changes=changes)

        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "incremental")
        self.assertFalse(result["fallback_used"])
        incremental.assert_called_once()
        self.assertNotIn("defer_metadata", incremental.call_args.kwargs)
        full.assert_not_called()

    def test_scheduler_rejects_unconfigured_organize_source_without_full_fallback(self):
        scheduler = self._new_scheduler()
        configured_source = {"id": "configured", "name": "来源", "rel_prefix": ""}
        changes = [{
            "source_id": "unconfigured", "kind": "video", "action": "upsert",
            "file_id": "video", "name": "Movie.mkv",
        }]
        values = {
            "GY_STRM_BASE_URL": "http://media.invalid",
            "STRM_ROOT": "/tmp/p2-source-mismatch",
        }
        with patch.object(scheduler, "validate_config", return_value=""), patch.object(
            scheduler, "_source_dirs", return_value=[configured_source]
        ), patch.object(scheduler, "_video_exts", return_value={"mkv"}), patch.object(
            scheduler, "_metadata_exts", return_value=set()
        ), patch.object(scheduler, "_refresh_media_servers", return_value={}), patch.object(
            scheduler, "_notify_success"
        ), patch.object(scheduler, "_notify_details"), patch(
            "app.modules.scheduler.sync_strm_incremental"
        ) as incremental, patch(
            "app.modules.scheduler.sync_strm"
        ) as full, patch(
            "app.modules.scheduler.get", side_effect=lambda key, default="": values.get(key, default)
        ), patch("app.modules.scheduler.get_int", return_value=0):
            result = scheduler.run_blocking("organize", organize_changes=changes)

        self.assertFalse(result["ok"])
        self.assertIn("STRM 整理联动配置错误", result["error"])
        self.assertIn("未唯一匹配", result["error"])
        incremental.assert_not_called()
        full.assert_not_called()
        self.assertEqual(scheduler.status()["source_runtime"][0]["status"], "failed")

    def test_scheduler_falls_back_to_full_in_same_run(self):
        scheduler = self._new_scheduler()
        source = {"id": "source", "name": "来源", "rel_prefix": ""}
        changes = [{
            "source_id": "source", "kind": "video", "action": "upsert",
            "file_id": "video", "name": "Movie.mkv",
        }]
        values = {
            "GY_STRM_BASE_URL": "http://media.invalid",
            "STRM_ROOT": "/tmp/p2-fallback",
        }
        incremental_stats = self._empty_stats(
            total=1, generated=1, created=1, failed=1,
            mode="incremental", fallback_required=True,
            fallback_reason="远端快照变化",
            directory_requests=3, scan_pages=2, read_retries=2,
            rate_limit_retries=1, read_failures=1,
            read_wait_seconds=1.2, read_wait_max_seconds=0.9,
            read_wait_count=2,
        )
        full_stats = self._empty_stats(
            total=1, generated=1, updated=1, scanned_files=7,
            directory_requests=4, scan_pages=3, read_retries=1,
            rate_limit_retries=1, read_failures=0,
            read_wait_seconds=0.6, read_wait_max_seconds=0.4,
            read_wait_count=1,
        )
        with patch.object(scheduler, "validate_config", return_value=""), patch.object(
            scheduler, "_source_dirs", return_value=[source]
        ), patch(
            "app.modules.scheduler.configured_strm_source_plans",
            return_value=([source], ""),
        ), patch.object(scheduler, "_video_exts", return_value={"mkv"}), patch.object(
            scheduler, "_metadata_exts", return_value=set()
        ), patch.object(scheduler, "_refresh_media_servers", return_value={}), patch.object(
            scheduler, "_notify_success"
        ), patch.object(scheduler, "_notify_details"), patch(
            "app.modules.scheduler.sync_strm_incremental", return_value=incremental_stats
        ) as incremental, patch(
            "app.modules.scheduler.sync_strm", return_value=full_stats
        ) as full, patch(
            "app.modules.scheduler.clean_retired_strm_sources", return_value={}
        ), patch(
            "app.modules.scheduler.get", side_effect=lambda key, default="": values.get(key, default)
        ), patch("app.modules.scheduler.get_int", return_value=0):
            result = scheduler.run_blocking("organize", organize_changes=changes)

        self.assertTrue(result["ok"])
        self.assertEqual(result["mode"], "full_fallback")
        self.assertTrue(result["fallback_used"])
        self.assertEqual(result["fallback_reason"], "远端快照变化")
        self.assertEqual(result["stats"]["created"], 1)
        self.assertEqual(result["stats"]["updated"], 1)
        self.assertEqual(result["stats"]["scanned_files"], 7)
        self.assertEqual(result["stats"]["directory_requests"], 7)
        self.assertEqual(result["stats"]["scan_pages"], 5)
        self.assertEqual(result["stats"]["rate_limit_retries"], 2)
        self.assertEqual(result["stats"]["read_wait_seconds"], 1.8)
        self.assertEqual(result["stats"]["read_wait_max_seconds"], 0.9)
        self.assertEqual(result["stats"]["read_wait_count"], 3)
        incremental.assert_called_once()
        full.assert_called_once()
        get_last_task_run_result = db.get_last_task_run("strm_sync")
        assert get_last_task_run_result is not None
        self.assertEqual(get_last_task_run_result["status"], "success")

    def test_full_schedule_persists_missing_managed_strm_refresh_with_zero_deletes(self):
        source_id = f"missing-refresh-{uuid.uuid4().hex}"
        source = {"id": source_id, "name": "Series", "rel_prefix": ""}
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Series" / "Missing.strm"
            target.parent.mkdir(parents=True)
            strm_repo.upsert_strm_index(
                f"guangya:{source_id}", "missing-video", "etag", 1,
                "Missing.mkv", str(target),
                f"sha256:{hashlib.sha256(b'formerly-owned').hexdigest()}",
            )

            def scan(**kwargs):
                return sync_strm(
                    client=cast(GuangYaClient, _TreeClient({source_id: []})), **kwargs,
                )

            result = self._run_full_schedule(root, source, scan)
            entries = strm_repo.list_strm_refresh_entries()

        self.assertTrue(result["ok"])
        self.assertEqual(result["stats"]["cleaned"], 0)
        self.assertIn(str(target), result["stats"]["changed_strm_paths"])
        self.assertIn(str(target), {entry["path"] for entry in entries})
        self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_id}"), [])

    def test_full_schedule_persists_retired_missing_path_to_refresh_outbox(self):
        active_id = f"active-{uuid.uuid4().hex}"
        retired_id = f"retired-refresh-{uuid.uuid4().hex}"
        source = {"id": active_id, "name": "Series", "rel_prefix": ""}
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Series" / "Retired.strm"
            target.parent.mkdir(parents=True)
            strm_repo.upsert_strm_index(
                f"guangya:{retired_id}", "retired-video", "etag", 1,
                "Retired.mkv", str(target),
                f"sha256:{hashlib.sha256(b'formerly-owned').hexdigest()}",
            )
            db.enqueue_strm_retired_source(retired_id, "已移除来源", root)

            def scan(**kwargs):
                return sync_strm(client=cast(GuangYaClient, _TreeClient({active_id: []})), **kwargs)

            result = self._run_full_schedule(
                root, source, scan, process_retirements=True,
            )
            entries = strm_repo.list_strm_refresh_entries()

        self.assertTrue(result["ok"])
        self.assertEqual(result["stats"]["cleaned"], 0)
        self.assertIn(str(target.resolve()), result["stats"]["changed_strm_paths"])
        self.assertIn(str(target), {entry["path"] for entry in entries})
        self.assertEqual(strm_repo.list_strm_index(f"guangya:{retired_id}"), [])
        self.assertFalse(any(
            row["source_id"] == retired_id for row in db.list_strm_retired_sources()
        ))

    def test_full_schedule_has_no_refresh_without_paths_or_after_unsafe_scan(self):
        scenarios = (
            ("no-change", lambda: STRMScheduler._empty_stats()),
            ("incomplete", lambda: {
                **STRMScheduler._empty_stats(), "scan_incomplete": True, "scan_errors": 1,
            }),
            ("cancelled", lambda: {
                **STRMScheduler._empty_stats(), "stopped": True, "clean_skipped": True,
            }),
        )
        for label, make_stats in scenarios:
            with self.subTest(scenario=label), tempfile.TemporaryDirectory() as root:
                source_id = f"no-refresh-{label}-{uuid.uuid4().hex}"
                source = {"id": source_id, "name": "Series", "rel_prefix": ""}
                result = self._run_full_schedule(
                    root, source, lambda _stats=make_stats, **_kwargs: _stats(),
                )
                root_prefix = str(Path(root) / STRM_SUBDIR)
                self.assertFalse(any(
                    entry["path"].startswith(root_prefix)
                    for entry in strm_repo.list_strm_refresh_entries()
                ))
                self.assertEqual(result["stats"]["changed_strm_paths"], [])

    def test_jellyfin_refresh_skips_when_no_safe_change_target(self):
        values = {
            "JELLYFIN_URL": "http://jellyfin.invalid",
            "JELLYFIN_API_KEY": "secret",
            "STRM_ROOT": "/media/strm",
        }
        with patch(
            "app.modules.scheduler.get_bool",
            side_effect=lambda key, default=False: key == "JELLYFIN_ENABLED",
        ), patch(
            "app.modules.scheduler.get",
            side_effect=lambda key, default="": values.get(key, default),
        ), patch(
            "app.modules.media_refresh_coordinator.enqueue_media_refresh_paths"
        ) as enqueue:
            result = STRMScheduler._refresh_media_servers(
                has_changes=True
            )

        self.assertEqual(result, {})
        enqueue.assert_not_called()

    def test_queue_change_merge_keeps_latest_snapshot_per_file(self):
        merged = _merge_organize_changes(
            [
                {"source_id": "a", "kind": "video", "file_id": "same", "action": "upsert"},
                {"source_id": "a", "kind": "metadata", "file_id": "meta", "action": "upsert"},
            ],
            [
                {"source_id": "a", "kind": "video", "file_id": "same", "action": "remove"},
                {"source_id": "b", "kind": "video", "file_id": "other", "action": "upsert"},
            ],
        )
        keyed = {(row["source_id"], row["kind"], row["file_id"]): row for row in merged}
        self.assertEqual(len(keyed), 3)
        self.assertEqual(keyed[("a", "video", "same")]["action"], "remove")
        self.assertIn(("a", "metadata", "meta"), keyed)
        self.assertIn(("b", "video", "other"), keyed)

    def test_full_scan_backfills_missing_fingerprints_in_one_batch_without_rehash(self):
        source_id = "fingerprint-backfill"
        source_key = f"guangya:{source_id}"
        video = GuangYaFile(
            "video-1", "Episode.mkv", False, 1024, "etag-1", source_id
        )
        client = _TreeClient({source_id: [video]})
        with tempfile.TemporaryDirectory() as root:
            first = sync_strm(
                source_id, "http://media.invalid", root,
                client=cast(GuangYaClient, client), clean_invalid=False, scan_workers=1,
            )
            row = strm_repo.list_strm_index(source_key)[0]
            strm_repo.upsert_strm_index(
                source_key,
                row["file_id"],
                row["etag"],
                row["size"],
                row["filename"],
                row["strm_path"],
                "",
            )
            with patch(
                "app.repositories.strm.upsert_strm_index_batch",
                wraps=strm_repo.upsert_strm_index_batch,
            ) as batch, patch(
                "app.modules.strm._content_fingerprint",
                side_effect=AssertionError("稳定 STRM 不应再次读取计算指纹"),
            ):
                second = sync_strm(
                    source_id, "http://media.invalid", root,
                    client=cast(GuangYaClient, client), clean_invalid=False, scan_workers=1,
                )

            persisted = strm_repo.list_strm_index(source_key)[0]

        self.assertEqual(first["generated"], 1)
        self.assertEqual(first["created"], 1)
        self.assertEqual(first["updated"], 0)
        self.assertEqual(first["scanned_files"], 1)
        self.assertEqual(second["generated"], 0)
        self.assertEqual(second["skipped"], 1)
        batch.assert_called_once()
        self.assertTrue(str(persisted["content_fingerprint"]).startswith("sha256:"))

    def test_incremental_backfill_does_not_revive_displaced_index(self):
        source_id = "incremental-displaced-backfill"
        source_key = f"guangya:{source_id}"
        first = GuangYaFile("a", "Film.mkv", False, 1024, "ea", "parent")
        second = GuangYaFile("b", "Film.mp4", False, 2048, "eb", "parent")
        client = _IncrementalClient({file.file_id: file for file in (first, second)})
        changes = [{
            "source_id": source_id, "kind": "video", "action": "upsert",
            "file_id": file.file_id, "rel_dir": "Film", "name": file.name,
            "etag": file.etag, "size": file.size, "parent_id": file.parent_id,
        } for file in (first, second)]
        with tempfile.TemporaryDirectory() as root:
            target = generate_strm(first, "Film", "http://media.invalid", root)
            strm_repo.upsert_strm_index(
                source_key, first.file_id, first.etag, first.size,
                first.name, str(target), "",
            )
            stats = sync_strm_incremental(
                source_id, changes, "http://media.invalid", root, client=cast(GuangYaClient, client),
            )
            rows = strm_repo.list_strm_index(source_key)
            fingerprint = self._fingerprint(target)

        self.assertEqual(stats["failed"], 0)
        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual([row["file_id"] for row in rows], [second.file_id])
        self.assertEqual(rows[0]["content_fingerprint"], fingerprint)
        self.assertEqual(client.list_calls, 0)
        self.assertEqual(client.file_info_calls, 2)

    def test_incremental_backfills_missing_fingerprints_once_without_rehash(self):
        source_id = "incremental-batch-backfill"
        source_key = f"guangya:{source_id}"
        files = [
            GuangYaFile(f"video-{i}", f"Episode-{i}.mkv", False, 1024, f"e-{i}", source_id)
            for i in range(8)
        ]
        client = _IncrementalClient({file.file_id: file for file in files}, allow_list=True)
        changes = [{
            "source_id": source_id, "kind": "video", "action": "upsert",
            "file_id": file.file_id, "rel_dir": "", "name": file.name,
            "etag": file.etag, "size": file.size, "parent_id": file.parent_id,
        } for file in files]
        with tempfile.TemporaryDirectory() as root:
            expected = {}
            for file in files:
                target = generate_strm(file, "", "http://media.invalid", root)
                expected[file.file_id] = self._fingerprint(target)
                strm_repo.upsert_strm_index(
                    source_key, file.file_id, file.etag, file.size,
                    file.name, str(target), "",
                )
            with patch.object(
                strm_repo, "upsert_strm_index_batch", wraps=strm_repo.upsert_strm_index_batch,
            ) as batch, patch.object(
                strm_repo, "upsert_strm_index", side_effect=AssertionError("稳定文件不应逐条补写"),
            ), patch(
                "app.modules.strm._content_fingerprint",
                side_effect=AssertionError("稳定文件不应重复计算指纹"),
            ):
                stats = sync_strm_incremental(
                    source_id, changes, "http://media.invalid", root, client=cast(GuangYaClient, client),
                )

        self.assertEqual(stats["failed"], 0)
        self.assertFalse(stats["fallback_required"])
        self.assertEqual(stats["generated"], 0)
        self.assertEqual(stats["skipped"], len(files))
        self.assertEqual(
            {row["file_id"]: row["content_fingerprint"] for row in strm_repo.list_strm_index(source_key)},
            expected,
        )
        batch.assert_called_once()
        self.assertEqual(client.list_calls, 1)
        self.assertEqual(client.file_info_calls, 0)
