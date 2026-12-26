from __future__ import annotations

from typing import cast
from app.clients.guangya import GuangYaClient

import hashlib
import json
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import AbstractContextManager, ExitStack, nullcontext
from pathlib import Path
from unittest.mock import patch

from app import database as db
from app.repositories import strm as strm_repo
from app.clients.guangya import GuangYaFile
from app.modules import strm as strm_module
from tests.support import IsolatedDatabaseTestCase, isolated_test_database

from app.modules.strm import (
    STRM_SUBDIR,
    generate_strm,
    safe_path_component,
    sync_strm,
)
from app.modules.strm_metadata_worker import STRMMetadataWorker
from tests.support import PagedDirectoryTestMixin


class _TreeClient(PagedDirectoryTestMixin):
    credentials_current = True
    logged_in = True

    def __init__(self, tree):
        self.tree = tree

    def list_dir(self, file_id):
        value = self.tree[file_id]
        if isinstance(value, Exception):
            raise value
        return value

    def file_info(self, file_id):
        expected = str(file_id)
        for entries in self.tree.values():
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if str(entry.file_id) == expected:
                    return entry
        return None

    @staticmethod
    def get_download_url(file_id):
        return f"https://download.invalid/{file_id}"


class _Response:
    def __init__(self, payload: bytes, tracker=None, *, headers=None, chunks=None):
        self.payload = payload
        self.tracker = tracker
        self.headers = headers or {}
        self.chunks = chunks

    def __enter__(self):
        if self.tracker:
            self.tracker.enter()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.tracker:
            self.tracker.exit()
        return False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size):
        if self.tracker:
            time.sleep(0.04)
        yield from self.chunks if self.chunks is not None else (self.payload,)


def _cleanup_source_indexes(source_id: str) -> None:
    for source_key in (f"guangya:{source_id}", f"guangya-meta:{source_id}"):
        rows = strm_repo.list_strm_index(source_key)
        strm_repo.delete_strm_index_ids(source_key, [row["file_id"] for row in rows])


def _drain_metadata_jobs(client, root: str, metadata_exts: set[str]) -> int:
    """用正式持久队列 worker 完成本测试已排队的元数据。"""
    worker = STRMMetadataWorker()
    worker._client = client
    processed = 0
    values = {
        "STRM_ROOT": root,
        "STRM_METADATA_EXTS": ",".join(sorted(metadata_exts)),
    }
    with patch(
        "app.modules.strm_metadata_worker.get_bool", return_value=True
    ), patch(
        "app.modules.strm_metadata_worker.get",
        side_effect=lambda key, default="": values.get(key, default),
    ), patch.object(worker, "_flush_media_refresh"):
        while worker._process_one():
            processed += 1
            if processed > 1000:
                raise AssertionError("STRM 元数据测试队列未能收敛")
    return processed


class StrmHardeningTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM strm_metadata_queue")
            conn.execute("DELETE FROM strm_refresh_outbox")

    def test_conflicting_extensions_stop_full_and_incremental_before_touching_media(self):
        for mode in ("full", "incremental"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                source_id = "conflict-" + mode
                file = GuangYaFile("video", "Movie.mkv", False, 100, "e", source_id)
                client = _TreeClient({source_id: [file]})
                sync_strm(source_id, "http://play.invalid", root, client=cast(GuangYaClient, client))
                target = Path(root) / STRM_SUBDIR / "Movie.strm"
                before = target.read_bytes()
                index = [dict(row) for row in strm_repo.list_strm_index(f"guangya:{source_id}")]
                options = dict(source_dir_id=source_id, base_url="http://play.invalid", strm_root=root,
                               client=cast(GuangYaClient, client), video_exts={".MKV"}, metadata_exts={"mkv", "nfo"})
                with patch.object(client, "iter_dir", wraps=client.iter_dir) as scan, \
                     patch.object(client, "file_info", wraps=client.file_info) as lookup:
                    with self.assertRaisesRegex(ValueError, "不能重复"):
                        if mode == "full":
                            sync_strm(**options)
                        else:
                            strm_module.sync_strm_incremental(**options, changes=[{
                                "source_id": source_id, "file_id": "video", "name": file.name,
                                "parent_id": source_id, "kind": "video", "action": "upsert",
                            }])
                scan.assert_not_called()
                lookup.assert_not_called()
                self.assertEqual(target.read_bytes(), before)
                self.assertEqual([dict(row) for row in strm_repo.list_strm_index(f"guangya:{source_id}")], index)
                self.assertEqual(strm_repo.list_strm_metadata_queue(), [])

    def test_source_prefix_collision_keeps_legacy_owner_and_is_order_stable(self):
        raw = [
            {"id": "directory-ABC123", "name": "Series"},
            {"id": "directory-ZYX999", "name": "Series"},
            {"id": "directory-QWE777", "name": "Series (ABC123)"},
        ]
        sources, error = strm_module.parse_strm_sources(raw)
        self.assertEqual(error, "")

        planned = strm_module.plan_strm_sources(sources)
        by_id = {row["id"]: row["rel_prefix"] for row in planned}
        self.assertEqual(by_id["directory-ABC123"], "Series (ABC123)")
        self.assertEqual(by_id["directory-ZYX999"], "Series (ZYX999)")
        self.assertNotEqual(
            by_id["directory-ABC123"], by_id["directory-QWE777"]
        )
        self.assertEqual(
            len({safe_path_component(prefix) for prefix in by_id.values()}),
            len(by_id),
        )

        reversed_sources, error = strm_module.parse_strm_sources(list(reversed(raw)))
        self.assertEqual(error, "")
        self.assertEqual(
            {row["id"]: row["rel_prefix"] for row in
             strm_module.plan_strm_sources(reversed_sources)},
            by_id,
        )

        # 来源没有前缀冲突时继续沿用既有路径；同 ID 重复仍保留解析器的
        # first-wins 行为，而不是生成第二个映射。
        self.assertEqual(
            [row["rel_prefix"] for row in strm_module.plan_strm_sources([
                {"id": "movies", "name": "Movies"},
                {"id": "series", "name": "Series"},
            ])],
            ["Movies", "Series"],
        )
        duplicate_ids, error = strm_module.parse_strm_sources([
            {"id": "same-source", "name": "Original"},
            {"id": "same-source", "name": "Renamed duplicate"},
        ])
        self.assertEqual(error, "")
        self.assertEqual(duplicate_ids, [{"id": "same-source", "name": "Original"}])
        self.assertEqual(
            strm_module.plan_strm_sources(duplicate_ids)[0]["rel_prefix"], "Original"
        )

    def test_removing_source_keeps_existing_video_and_metadata_paths(self):
        self.enterContext(isolated_test_database())
        sources = [{"id": "stable", "name": "整理"}, {"id": "retired", "name": "NSFW"}]
        client = _TreeClient({
            "stable": [GuangYaFile("show", "动漫", True, parent_id="stable")],
            "show": [
                GuangYaFile("video", "Movie.mkv", False, 100, "v1", "show"),
                GuangYaFile("meta", "Movie.nfo", False, 4, "m1", "show"),
            ],
        })
        with tempfile.TemporaryDirectory() as root:
            # 旧版快照没有目录分配；升级必须固化多来源原路径。
            db.kv_set(db._STRM_SOURCE_SNAPSHOT_KEY, json.dumps({
                "version": 1, "strm_root": root, "sources": sources,
            }))
            db.reconcile_configured_strm_sources(sources, root)
            with patch("app.modules.strm.requests.get", return_value=_Response(b"data")):
                first = sync_strm(
                    "stable", "http://example", root, client=cast(GuangYaClient, client),
                    rel_prefix=db.get_strm_source_prefixes(sources)["stable"],
                    metadata_exts={"nfo"},
                )
                self.assertEqual(first["generated"], 1)
                self.assertEqual(_drain_metadata_jobs(client, root, {"nfo"}), 1)
            media_dir = Path(root) / STRM_SUBDIR / "整理" / "动漫"
            paths = [media_dir / "Movie.strm", media_dir / "Movie.nfo"]
            original = [(p.read_bytes(), p.stat().st_mtime_ns) for p in paths]
            with db.reconcile_strm_retired_sources_transaction(
                ["stable"], [("retired", "NSFW", root)], configured_sources=sources[:1],
                configured_strm_root=root, previous_sources=sources,
            ):
                pass
            # 再次启动不能把唯一来源改成平铺布局；页面、重试和同步读取同一映射。
            db.reconcile_configured_strm_sources(sources[:1], root)
            with patch("app.modules.strm.get", return_value=json.dumps(sources[:1])):
                planned, error = strm_module.configured_strm_source_plans()
            self.assertEqual(error, "")
            self.assertEqual(planned[0]["rel_prefix"], "整理")
            again = sync_strm(
                "stable", "http://example", root, client=cast(GuangYaClient, client),
                rel_prefix=planned[0]["rel_prefix"], metadata_exts={"nfo"},
            )
            retired = strm_module.clean_retired_strm_sources({"stable"})
            self.assertEqual(again["generated"], 0, again)
            self.assertEqual(again["cleaned"], 0, again)
            self.assertEqual(again["metadata_queued"], 0, again)
            self.assertEqual(retired["blocked"], 0)
            self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in paths], original)

    def test_source_add_rename_readd_preserves_assigned_directories(self):
        self.enterContext(isolated_test_database())
        old = [{"id": "old", "name": "整理"}]
        db.reconcile_configured_strm_sources(old, "/data/strm")
        self.assertEqual(db.get_strm_source_prefixes(old), {"old": "整理"})
        added = [*old, {"id": "new", "name": "NSFW"}]
        with db.reconcile_strm_retired_sources_transaction(
            ["old", "new"], [], configured_sources=added, previous_sources=old,
        ):
            pass
        assigned = db.get_strm_source_prefixes(added)
        self.assertEqual(assigned, {"old": "整理", "new": "NSFW"})
        renamed = [{"id": "old", "name": "别名"}, {"id": "new", "name": "新别名"}]
        db.reconcile_configured_strm_sources(renamed, "/data/strm")
        self.assertEqual(db.get_strm_source_prefixes(renamed), assigned)
        db.reconcile_configured_strm_sources(old, "/data/strm")
        replacement = [*old, {"id": "another", "name": "NSFW"}]
        db.reconcile_configured_strm_sources(replacement, "/data/strm")
        reserved = db.get_strm_source_prefixes(replacement)
        self.assertEqual(reserved["new"], "NSFW")
        self.assertNotEqual(reserved["another"], "NSFW")
        db.reconcile_configured_strm_sources(added, "/data/strm")
        self.assertEqual(db.get_strm_source_prefixes(added)["new"], "NSFW")

    def test_new_source_avoids_existing_unmanaged_directory(self):
        self.enterContext(isolated_test_database())
        sources = [{"id": "old", "name": "整理"}, {"id": "new", "name": "NSFW"}]
        client = _TreeClient({
            "old": [GuangYaFile("category", "NSFW", True, parent_id="old")],
            "category": [GuangYaFile("old-video", "Movie.mkv", False, 100, "a", "category")],
            "new": [GuangYaFile("new-video", "Movie.mkv", False, 100, "b", "new")],
        })
        with tempfile.TemporaryDirectory() as root:
            db.reconcile_configured_strm_sources(sources[:1], root)
            sync_strm("old", "http://example", root, rel_prefix="整理", client=cast(GuangYaClient, client))
            original = Path(root) / STRM_SUBDIR / "整理" / "NSFW" / "Movie.strm"
            payload = original.read_bytes()
            (Path(root) / STRM_SUBDIR / "NSFW").mkdir()
            with db.reconcile_strm_retired_sources_transaction(
                ["old", "new"], [], configured_sources=sources,
                configured_strm_root=root, previous_sources=sources[:1],
            ):
                pass
            prefixes = db.get_strm_source_prefixes(sources)
            self.assertEqual(prefixes["old"], "整理")
            self.assertNotEqual(prefixes["new"], "NSFW")
            result = sync_strm(
                "new", "http://example", root, client=cast(GuangYaClient, client),
                rel_prefix=prefixes["new"],
            )
            self.assertEqual(result["generated"], 1, result)
            self.assertEqual(result["failed"], 0, result)
            self.assertEqual(original.read_bytes(), payload)
            db.reconcile_configured_strm_sources(sources, root)
            self.assertEqual(db.get_strm_source_prefixes(sources), prefixes)

    def test_full_sync_adopts_copied_library_after_a_numbered_directory_was_used(self):
        self.enterContext(isolated_test_database())
        source = "1926237371362619423"
        sources = [{"id": source, "name": "整理"}]
        file = GuangYaFile("1969243189619372086", "影片.mkv", False, 20000000, "A" * 40, "season")
        tree = _TreeClient({source: [GuangYaFile("season", "剧集", True, parent_id=source)], "season": [file]})
        with tempfile.TemporaryDirectory() as root:
            original = generate_strm(file, "整理/剧集", "http://old-nas:1258", root)
            payload = original.read_bytes()
            artwork = original.with_name("poster.jpg")
            artwork.write_bytes(b"Jellyfin poster")
            subtitle = original.with_suffix(".srt")
            subtitle.write_bytes(b"local subtitle")
            sidecars = [(p, p.read_bytes(), p.stat().st_mtime_ns) for p in (artwork, subtitle)]
            unmanaged = original.with_name("private.strm")
            unmanaged.write_text("https://example.invalid/video")
            db.reconcile_configured_strm_sources(sources, root)
            numbered = db.get_strm_source_prefixes(sources)[source]
            self.assertIn(f"[source {source}]", numbered)

            def full():
                return sync_strm(source, "http://new-nas:1258", root, client=cast(GuangYaClient, tree),
                                 rel_prefix=db.get_strm_source_prefixes(sources)[source])

            first = full()
            self.assertNotIn("adopted_prefix", first)
            numbered_file = Path(root) / STRM_SUBDIR / numbered / "剧集" / original.name
            self.assertTrue(numbered_file.exists())
            self.assertEqual(original.read_bytes(), payload)
            unmanaged.unlink()
            with patch.object(db, "_save_strm_source_snapshot", side_effect=RuntimeError("commit interrupted")):
                with self.assertRaisesRegex(RuntimeError, "commit interrupted"):
                    full()
            self.assertEqual(db.get_strm_source_prefixes(sources)[source], numbered)
            self.assertEqual(strm_repo.list_strm_index(f"guangya:{source}")[0]["strm_path"], str(numbered_file))
            self.assertEqual(original.read_bytes(), payload)

            fixed = full()
            self.assertEqual(fixed.get("adopted_prefix"), "整理", fixed)
            self.assertEqual(fixed["failed"], 0, fixed)
            self.assertTrue(original.read_text().startswith("http://new-nas:1258/playgy/"))
            self.assertFalse(numbered_file.exists())
            db.reconcile_configured_strm_sources(sources, root)
            stamp = original.stat().st_mtime_ns
            self.assertEqual(full()["generated"], 0)
            self.assertEqual(original.stat().st_mtime_ns, stamp)
            for path, content, mtime in sidecars:
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), (content, mtime))

    def test_copied_library_is_reused_on_first_complete_scan_without_data_directory(self):
        self.enterContext(isolated_test_database())
        source = "1926237371362619423"
        sources = [{"id": source, "name": "整理"}]
        file = GuangYaFile("1969243189619372086", "Movie.mkv", False, 20000000, "B" * 40, source)
        with tempfile.TemporaryDirectory() as root:
            pointer = generate_strm(file, "整理", "http://old-nas", root)
            small = GuangYaFile("trailer", "Trailer.mp4", False, 1024, "C" * 40, source)
            trailer = generate_strm(small, "整理", "http://old-nas", root)
            subtitle = trailer.with_suffix(".srt")
            subtitle.write_bytes(b"local subtitle")
            previous = pointer.read_bytes()
            with db.reconcile_strm_retired_sources_transaction(
                [source], [], configured_sources=sources, configured_strm_root=root, previous_sources=[],
            ):
                pass
            assigned = db.get_strm_source_prefixes(sources)[source]
            fallback = pointer.parent.with_name(assigned)
            client = _TreeClient({source: [file, small, GuangYaFile("dir", "子目录", True, parent_id=source)],
                                  "dir": RuntimeError("云端读取失败")})
            options = dict(client=cast(GuangYaClient, client), rel_prefix=assigned, skip_threshold_mb=10)
            partial = sync_strm(source, "http://new-nas", root, **options)
            self.assertTrue(partial["clean_skipped"])
            self.assertEqual(pointer.read_bytes(), previous)
            self.assertFalse(fallback.exists())
            self.assertTrue(trailer.is_file())
            client.tree["dir"] = []
            finished = sync_strm(source, "http://new-nas", root, **options)
            self.assertEqual(finished.get("adopted_prefix"), "整理", finished)
            self.assertTrue(pointer.read_text().startswith("http://new-nas/playgy/"))
            self.assertFalse(trailer.exists())
            self.assertEqual(subtitle.read_bytes(), b"local subtitle")
            self.assertFalse(fallback.exists())

    def test_configured_root_alias_reuses_copied_directory_and_cleans_old_pointer(self):
        source = {"id": "alias-source", "name": "电影"}
        video = GuangYaFile("video", "Movie.mkv", False, 20000000, "etag", source["id"])
        client = cast(GuangYaClient, _TreeClient({source["id"]: [video]}))
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "physical"
            root = output.with_name("configured")
            output.mkdir()
            root.symlink_to(output, target_is_directory=True)
            copied = generate_strm(video, source["name"], "http://old.invalid", str(output))
            subtitle = copied.with_suffix(".srt")
            subtitle.write_bytes(b"local subtitle")
            db.reconcile_configured_strm_sources([source], str(root))
            assigned = db.get_strm_source_prefixes([source])[source["id"]]
            self.assertNotEqual(assigned, source["name"])

            def sync():
                prefix = db.get_strm_source_prefixes([source])[source["id"]]
                return sync_strm(source["id"], "http://new.invalid", str(root), client=client, rel_prefix=prefix)

            result = sync()
            self.assertEqual(result.get("adopted_prefix"), source["name"], result)
            self.assertTrue(copied.read_text().startswith("http://new.invalid/playgy/"))
            self.assertEqual(subtitle.read_bytes(), b"local subtitle")
            self.assertFalse(copied.parent.with_name(assigned).exists())
            self.assertEqual(strm_repo.list_strm_index("guangya:alias-source")[0]["strm_path"], str(copied))
            self.assertFalse(result.get("recovery_pending"), result)

            duplicate = copied.with_name("历史副本.strm")
            duplicate.write_bytes(copied.read_bytes())
            result = sync()
            self.assertFalse(duplicate.exists(), result)
            self.assertTrue(copied.exists())
            self.assertEqual(strm_repo.list_strm_path_cleanup("guangya:alias-source"), [])

    def test_copied_pointer_changed_after_directory_check_is_preserved(self):
        from app.modules import strm_adoption

        self.enterContext(isolated_test_database())
        source = "1926237371362619423"
        sources = [{"id": source, "name": "整理"}]
        video = GuangYaFile("1970000000000000000", "Movie.mkv", False, 20000000, "A" * 40, source)
        with tempfile.TemporaryDirectory() as root:
            pointer = generate_strm(video, "整理", "http://old-nas", root)
            db.reconcile_configured_strm_sources(sources, root)
            verify = strm_adoption.verify_strm_adoption

            def edit_after_verification(*args, **kwargs):
                rows = verify(*args, **kwargs)
                pointer.write_bytes(b"edited during calibration")
                return rows

            with patch.object(strm_adoption, "verify_strm_adoption", side_effect=edit_after_verification):
                result = sync_strm(source, "http://new-nas", root,
                                   client=cast(GuangYaClient, _TreeClient({source: [video]})),
                                   rel_prefix=db.get_strm_source_prefixes(sources)[source])
            self.assertEqual(result["failed"], 1)
            self.assertEqual(pointer.read_bytes(), b"edited during calibration")

    def test_nested_selected_directory_uses_its_name_without_cloud_ancestors(self):
        self.enterContext(isolated_test_database())
        sources = [{"id": "nested-movies", "name": "电影"}]
        client = _TreeClient({
            "cloud-root": [GuangYaFile("archive", "整理", True, parent_id="cloud-root")],
            "archive": [GuangYaFile("nested-movies", "电影", True, parent_id="archive")],
            "nested-movies": [GuangYaFile("film", "影片", True, parent_id="nested-movies")],
            "film": [GuangYaFile("video", "Movie.mkv", False, 100, "etag", "film")],
        })
        with tempfile.TemporaryDirectory() as root:
            db.reconcile_configured_strm_sources(sources, root)
            with patch.object(strm_module, "get", return_value=json.dumps(sources)):
                plans, error = strm_module.configured_strm_source_plans()
            self.assertEqual(error, "")
            stats = sync_strm("nested-movies", "http://example", root,
                              rel_prefix=plans[0]["rel_prefix"], client=cast(GuangYaClient, client))
            self.assertEqual(stats["generated"], 1)
            output = Path(root) / STRM_SUBDIR
            self.assertTrue((output / "电影" / "影片" / "Movie.strm").is_file())
            self.assertFalse((output / "整理").exists())

    def test_empty_snapshot_prefix_is_corrected_without_moving_existing_media(self):
        self.enterContext(isolated_test_database())
        sources = [{"id": "archive", "name": "整理"}, {"id": "test", "name": "测试1"}]
        client = _TreeClient({
            "archive": [GuangYaFile("film", "电影", True, parent_id="archive")],
            "film": [GuangYaFile("video", "Movie.mkv", False, 100, "v1", "film"),
                     GuangYaFile("meta", "Movie.nfo", False, 4, "m1", "film")],
            "test": [GuangYaFile("test-video", "Test.mkv", False, 100, "v2", "test")],
        })
        with tempfile.TemporaryDirectory() as root:
            with patch("app.modules.strm.requests.get", return_value=_Response(b"data")):
                sync_strm("archive", "http://example", root, client=cast(GuangYaClient, client),
                          rel_prefix="整理", metadata_exts={"nfo"})
                _drain_metadata_jobs(client, root, {"nfo"})
            sync_strm("test", "http://example", root, client=cast(GuangYaClient, client), rel_prefix="测试1")
            db.kv_set(db._STRM_SOURCE_SNAPSHOT_KEY, json.dumps({
                "version": 1, "strm_root": root, "sources": sources,
                "local_prefixes": {"archive": "", "test": "测试1"},
            }))
            output = Path(root) / STRM_SUBDIR
            poster = output / "整理" / "电影" / "poster.jpg"
            poster.write_bytes(b"locally scraped artwork")
            before = {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in poster.parent.iterdir()}
            other = output / "测试1" / "Test.strm"
            other_before = (other.read_bytes(), other.stat().st_mtime_ns)
            with db.get_conn() as conn:
                index_before = [dict(row) for row in conn.execute("SELECT * FROM strm_index ORDER BY id")]
                jobs_before = [dict(row) for row in conn.execute("SELECT * FROM strm_metadata_queue ORDER BY id")]
            db.reconcile_configured_strm_sources(sources, root)
            self.assertEqual(db.get_strm_source_prefixes(sources), {"archive": "整理", "test": "测试1"})
            self.assertFalse((output / "电影").exists())
            with db.get_conn() as conn:
                self.assertEqual([dict(row) for row in conn.execute("SELECT * FROM strm_index ORDER BY id")], index_before)
                self.assertEqual([dict(row) for row in conn.execute("SELECT * FROM strm_metadata_queue ORDER BY id")], jobs_before)
            with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse metadata")):
                again = sync_strm("archive", "http://example", root, client=cast(GuangYaClient, client),
                                  rel_prefix="整理", metadata_exts={"nfo"})
            self.assertEqual((again["generated"], again["cleaned"], again["metadata_queued"]), (0, 0, 0))
            db.reconcile_configured_strm_sources(sources, root)
            after = output / "整理" / "电影"
            self.assertEqual({path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in after.iterdir()}, before)
            self.assertEqual((other.read_bytes(), other.stat().st_mtime_ns), other_before)

    def test_same_name_sources_with_equal_id_suffixes_get_stable_unique_prefixes(self):
        sources = [
            {"id": "source-a-abc123", "name": "同名"},
            {"id": "source-b-abc123", "name": "同名"},
        ]
        planned = strm_module.plan_strm_sources(sources)
        by_id = {row["id"]: row["rel_prefix"] for row in planned}

        self.assertEqual(by_id["source-a-abc123"], "同名 (abc123)")
        self.assertNotEqual(by_id["source-a-abc123"], by_id["source-b-abc123"])
        self.assertEqual(
            len({safe_path_component(prefix) for prefix in by_id.values()}), 2
        )
        self.assertEqual(
            {row["id"]: row["rel_prefix"] for row in
             strm_module.plan_strm_sources(list(reversed(sources)))},
            by_id,
        )

    def test_same_suffix_upgrade_defers_legacy_owner_handoff_until_cleanup(self):
        source_a, source_b = "source-a-abc123", "source-b-abc123"
        sources = [
            {"id": source_a, "name": "同名"},
            {"id": source_b, "name": "同名"},
        ]
        plans = strm_module.plan_strm_sources(sources)
        by_id = {row["id"]: row for row in plans}
        files = {
            source_id: GuangYaFile(
                f"video-{source_id}", "Movie.mkv", False, 100,
                f"etag-{source_id}", source_id,
            )
            for source_id in (source_a, source_b)
        }
        client = _TreeClient({source_id: [file] for source_id, file in files.items()})
        base_url = "http://example"

        try:
            with tempfile.TemporaryDirectory() as root:
                # 旧顺序下 B 先占据末六位 prefix；新稳定规划把该 prefix 分给 A。
                legacy_path = generate_strm(
                    files[source_b], "同名 (abc123)", base_url, root,
                )
                strm_repo.upsert_strm_index(
                    f"guangya:{source_b}", files[source_b].file_id,
                    files[source_b].etag, files[source_b].size, files[source_b].name,
                    str(legacy_path),
                    f"sha256:{hashlib.sha256(legacy_path.read_bytes()).hexdigest()}",
                )

                first_a = sync_strm(
                    source_a, base_url, root, client=cast(GuangYaClient, client),
                    rel_prefix=by_id[source_a]["rel_prefix"], source_name="同名",
                    clean_empty_dirs=False,
                )
                self.assertEqual(first_a["generated"], 0)
                self.assertEqual(first_a["failed"], 1)
                self.assertIn(
                    f"/playgy/{files[source_b].file_id}/",
                    legacy_path.read_text(encoding="utf-8"),
                )
                self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_a}"), [])

                # 旧 owner 先搬到新 prefix 并清理旧路径后，A 下一轮才能安全恢复。
                moved_b = sync_strm(
                    source_b, base_url, root, client=cast(GuangYaClient, client),
                    rel_prefix=by_id[source_b]["rel_prefix"], source_name="同名",
                    clean_empty_dirs=False,
                )
                moved_path = (
                    Path(root) / STRM_SUBDIR
                    / safe_path_component(by_id[source_b]["rel_prefix"])
                    / "Movie.strm"
                )
                self.assertEqual(moved_b["generated"], 1)
                self.assertEqual(moved_b["cleaned"], 1)
                self.assertFalse(legacy_path.exists())
                self.assertTrue(moved_path.is_file())
                self.assertIn(
                    f"/playgy/{files[source_b].file_id}/",
                    moved_path.read_text(encoding="utf-8"),
                )

                recovered_a = sync_strm(
                    source_a, base_url, root, client=cast(GuangYaClient, client),
                    rel_prefix=by_id[source_a]["rel_prefix"], source_name="同名",
                    clean_empty_dirs=False,
                )
                self.assertEqual(recovered_a["generated"], 1)
                self.assertTrue(legacy_path.is_file())
                self.assertIn(
                    f"/playgy/{files[source_a].file_id}/",
                    legacy_path.read_text(encoding="utf-8"),
                )
                self.assertTrue(moved_path.is_file())
        finally:
            _cleanup_source_indexes(source_a)
            _cleanup_source_indexes(source_b)

    def test_source_prefix_upgrade_sync_is_idempotent_repairs_and_cleans_per_owner(self):
        raw = [
            {"id": "directory-ABC123", "name": "Series"},
            {"id": "directory-ZYX999", "name": "Series"},
            {"id": "directory-QWE777", "name": "Series (ABC123)"},
        ]
        sources, error = strm_module.parse_strm_sources(raw)
        self.assertEqual(error, "")
        plans = strm_module.plan_strm_sources(sources)
        by_id = {row["id"]: row for row in plans}
        self.assertEqual(by_id["directory-ABC123"]["rel_prefix"], "Series (ABC123)")
        source_ids = [row["id"] for row in plans]
        files = {
            source_id: GuangYaFile(
                f"video-{source_id}", "Movie.mkv", False, 100,
                f"etag-{source_id}", source_id,
            )
            for source_id in source_ids
        }
        client = _TreeClient({source_id: [file] for source_id, file in files.items()})
        base_url = "http://example"
        source_a = "directory-ABC123"
        source_b = "directory-ZYX999"
        source_c = "directory-QWE777"

        try:
            with tempfile.TemporaryDirectory() as root:
                # 模拟升级前已成功落盘的首来源：保留其旧 prefix 和索引所有权。
                legacy_path = generate_strm(
                    files[source_a], by_id[source_a]["rel_prefix"], base_url, root,
                )
                legacy_payload = legacy_path.read_bytes()
                strm_repo.upsert_strm_index(
                    f"guangya:{source_a}", files[source_a].file_id,
                    files[source_a].etag, files[source_a].size, files[source_a].name,
                    str(legacy_path),
                    f"sha256:{hashlib.sha256(legacy_payload).hexdigest()}",
                )

                paths = {
                    source_id: Path(root) / STRM_SUBDIR
                    / safe_path_component(by_id[source_id]["rel_prefix"])
                    / "Movie.strm"
                    for source_id in source_ids
                }
                self.assertEqual(len(set(paths.values())), 3)

                first_pass = {}
                for plan in plans:
                    source_id = plan["id"]
                    first_pass[source_id] = sync_strm(
                        source_id, base_url, root, client=cast(GuangYaClient, client),
                        rel_prefix=plan["rel_prefix"], source_name=plan["name"],
                        clean_empty_dirs=False,
                    )
                self.assertEqual(first_pass[source_a]["skipped"], 1)
                self.assertEqual(first_pass[source_a]["generated"], 0)
                self.assertEqual(first_pass[source_b]["generated"], 1)
                self.assertEqual(first_pass[source_c]["generated"], 1)
                self.assertEqual(paths[source_a], legacy_path)

                for source_id, path in paths.items():
                    self.assertTrue(path.is_file(), source_id)
                    self.assertIn(
                        f"/playgy/{files[source_id].file_id}/",
                        path.read_text(encoding="utf-8"),
                    )

                second_pass = {
                    plan["id"]: sync_strm(
                        plan["id"], base_url, root, client=cast(GuangYaClient, client),
                        rel_prefix=plan["rel_prefix"], source_name=plan["name"],
                        clean_empty_dirs=False,
                    )
                    for plan in plans
                }
                for result in second_pass.values():
                    self.assertEqual(result["generated"], 0)
                    self.assertEqual(result["skipped"], 1)

                # 缺失修复只重建该来源；另外两个来源的文件和索引保持不变。
                paths[source_c].unlink()
                repaired = sync_strm(
                    source_c, base_url, root, client=cast(GuangYaClient, client),
                    rel_prefix=by_id[source_c]["rel_prefix"],
                    source_name=by_id[source_c]["name"], clean_empty_dirs=False,
                )
                self.assertEqual(repaired["generated"], 1)
                self.assertTrue(paths[source_c].is_file())
                self.assertTrue(paths[source_a].is_file())
                self.assertTrue(paths[source_b].is_file())

                # 删除来源 B 的远端文件，只清理 B 的目标与命名空间。
                client.tree[source_b] = []
                removed = sync_strm(
                    source_b, base_url, root, client=cast(GuangYaClient, client),
                    rel_prefix=by_id[source_b]["rel_prefix"],
                    source_name=by_id[source_b]["name"], clean_empty_dirs=False,
                )
                self.assertEqual(removed["cleaned"], 1)
                self.assertFalse(paths[source_b].exists())
                self.assertTrue(paths[source_a].is_file())
                self.assertTrue(paths[source_c].is_file())
                self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_b}"), [])
                self.assertEqual(len(strm_repo.list_strm_index(f"guangya:{source_a}")), 1)
                self.assertEqual(len(strm_repo.list_strm_index(f"guangya:{source_c}")), 1)
        finally:
            for source_id in source_ids:
                _cleanup_source_indexes(source_id)

    def test_standard_strm_name_matches_sidecar_basename(self):
        video = GuangYaFile("video", "Show.S01E01.mkv", False, 100, "etag")
        sidecar = GuangYaFile("nfo", "Show.S01E01.nfo", False, 10, "meta")

        with tempfile.TemporaryDirectory() as root:
            strm_path = generate_strm(video, "剧集/Show/Season 1", "http://example", root)
            metadata_path = strm_module._metadata_target(
                sidecar, "剧集/Show/Season 1", root
            )

        self.assertEqual(strm_path.name, "Show.S01E01.strm")
        self.assertEqual(metadata_path.name, "Show.S01E01.nfo")
        self.assertEqual(strm_path.stem, metadata_path.stem)

    def test_metatube_identity_is_hidden_from_local_strm_and_metadata_paths(self):
        tag = "{metatube-javbus-ssis001}"
        video = GuangYaFile(
            "video", f"SSIS-001 (2024) {tag}.mp4", False, 100, "etag"
        )
        sidecar = GuangYaFile(
            "nfo", f"SSIS-001 (2024) {tag}.nfo", False, 10, "meta"
        )
        rel_dir = f"成人内容/SSIS-001 (2024) {tag}"

        with tempfile.TemporaryDirectory() as root:
            strm_path = generate_strm(video, rel_dir, "http://example", root)
            metadata_path = strm_module._metadata_target(sidecar, rel_dir, root)

        self.assertEqual(
            strm_path.relative_to(Path(root)).as_posix(),
            "光鸭云盘/成人内容/SSIS-001 (2024)/SSIS-001 (2024).strm",
        )
        self.assertEqual(
            metadata_path.relative_to(Path(root)).as_posix(),
            "光鸭云盘/成人内容/SSIS-001 (2024)/SSIS-001 (2024).nfo",
        )

    def test_clean_title_identity_is_hidden_from_local_strm_and_metadata_paths(self):
        tag = "{clean_title-ATID-675}"
        video = GuangYaFile("video", f"ATID-675 {tag}.mp4", False, 100, "etag")
        sidecar = GuangYaFile("nfo", f"ATID-675 {tag}.nfo", False, 10, "meta")
        rel_dir = f"成人内容/ATID-675 {tag}"

        with tempfile.TemporaryDirectory() as root:
            strm_path = generate_strm(video, rel_dir, "http://example", root)
            metadata_path = strm_module._metadata_target(sidecar, rel_dir, root)

        self.assertEqual(
            strm_path.relative_to(Path(root)).as_posix(),
            "光鸭云盘/成人内容/ATID-675/ATID-675.strm",
        )
        self.assertEqual(
            metadata_path.relative_to(Path(root)).as_posix(),
            "光鸭云盘/成人内容/ATID-675/ATID-675.nfo",
        )

    def test_legacy_empty_prefix_and_missing_fingerprint_migrate_verified_pointer(self):
        for changed in (False, True):
            with self.subTest(remote_changed=changed), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                old = GuangYaFile("video", "Movie.mkv", False, 100, "old", "film")
                current = GuangYaFile("video", "Renamed.mkv", False, 200, "new", "film") if changed else old
                old_path = generate_strm(old, "Film", "http://play.invalid", root)
                strm_repo.upsert_strm_index("guangya:source", old.file_id, old.etag, old.size, old.name,
                                           str(old_path.relative_to(root)), "")
                protected = [old_path.with_suffix(".srt"), old_path.parent / "poster.jpg"]
                for path in protected:
                    path.write_bytes(b"user owned sidecar")
                before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in protected]
                sources = [{"id": "source", "name": "Source"}]
                db.kv_set(db._STRM_SOURCE_SNAPSHOT_KEY, json.dumps({
                    "version": 1, "strm_root": root, "sources": sources,
                    "local_prefixes": {"source": ""},
                }))
                db.reconcile_configured_strm_sources(sources, root)
                prefix = db.get_strm_source_prefixes(sources)["source"]
                self.assertEqual(prefix, "Source")
                client = _TreeClient({"source": [GuangYaFile("film", "Film", True, parent_id="source")], "film": [current]})
                stats = sync_strm("source", "http://play.invalid", root, client=cast(GuangYaClient, client), rel_prefix=prefix)
                target = strm_module._strm_target(current, "Source/Film", root)
                self.assertEqual((stats["generated"], stats["failed"], stats["cleaned"]), (1, 0, 1), stats)
                self.assertFalse(old_path.exists())
                self.assertEqual(target.read_text(), strm_module.build_play_url("http://play.invalid", current.file_id, current.etag, current.size, current.name))
                row = strm_repo.list_strm_index("guangya:source")[0]
                self.assertEqual(row["strm_path"], str(target))
                self.assertEqual(row["content_fingerprint"], strm_module._content_fingerprint(target))
                self.assertTrue(all(Path(path).is_absolute() for path in stats["changed_strm_paths"]), stats)
                self.assertEqual(strm_repo.list_strm_path_cleanup("guangya:source"), [])
                self.assertEqual([(path.read_bytes(), path.stat().st_mtime_ns) for path in protected], before)
                strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())
                target_before = (target.read_bytes(), target.stat().st_mtime_ns)
                db.reconcile_configured_strm_sources(sources, root)
                again = sync_strm("source", "http://play.invalid", root, client=cast(GuangYaClient, client), rel_prefix=prefix)
                self.assertEqual((again["generated"], again["failed"], again["cleaned"]), (0, 0, 0), again)
                self.assertEqual((target.read_bytes(), target.stat().st_mtime_ns), target_before)
                self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_legacy_missing_fingerprint_does_not_claim_changed_identity_or_metadata_path(self):
        for mismatch in ("id", "etag", "size", "name", "host", "signature", "manual", "metadata-path"):
            with self.subTest(mismatch=mismatch), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                file = GuangYaFile("video", "Movie.mkv", False, 100, "etag", "source")
                old_path = generate_strm(file, "", "http://play.invalid", root)
                if mismatch == "metadata-path":
                    renamed = old_path.with_suffix(".jpg")
                    old_path.rename(renamed)
                    old_path = renamed
                payload = strm_module.build_play_url(
                    "http://other.invalid" if mismatch == "host" else "http://play.invalid",
                    "other" if mismatch == "id" else file.file_id,
                    "other" if mismatch == "etag" else file.etag,
                    200 if mismatch == "size" else file.size,
                    "Other.mkv" if mismatch == "name" else file.name,
                ).encode()
                if mismatch == "signature":
                    payload = payload[:-1] + (b"0" if payload[-1:] != b"0" else b"1")
                elif mismatch == "manual":
                    payload = b"https://user.invalid/hand-edited-video"
                old_path.write_bytes(payload)
                strm_repo.upsert_strm_index("guangya:source", file.file_id, file.etag, file.size, file.name,
                                           str(old_path.relative_to(root)), "")
                before = dict(strm_repo.list_strm_index("guangya:source")[0])
                stats = sync_strm("source", "http://play.invalid", root, rel_prefix="Source",
                                  client=cast(GuangYaClient, _TreeClient({"source": [file]})))
                self.assertEqual(stats["failed"], 1, stats)
                self.assertEqual(old_path.read_bytes(), payload)
                self.assertFalse((Path(root) / STRM_SUBDIR / "Source/Movie.strm").exists())
                self.assertEqual(dict(strm_repo.list_strm_index("guangya:source")[0]), before)
                self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_legacy_pointer_proof_is_rechecked_before_migration_deletes_old_file(self):
        with isolated_test_database(), tempfile.TemporaryDirectory() as root:
            file = GuangYaFile("video", "Movie.mkv", False, 100, "etag", "source")
            old_path = generate_strm(file, "", "http://play.invalid", root)
            strm_repo.upsert_strm_index("guangya:source", file.file_id, file.etag, file.size, file.name,
                                       str(old_path.relative_to(root)), "")
            read_state = strm_module._read_strm_state

            def edit_after_proof(path, url):
                proof = read_state(path, url)
                if path == old_path and proof[0]:
                    old_path.write_bytes(b"user edited after identity proof")
                return proof

            client = _TreeClient({"source": [file]})
            with patch.object(strm_module, "_read_strm_state", side_effect=edit_after_proof):
                stats = sync_strm("source", "http://play.invalid", root, rel_prefix="Source", client=cast(GuangYaClient, client))
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(old_path.read_bytes(), b"user edited after identity proof")
            self.assertFalse((Path(root) / STRM_SUBDIR / "Source/Movie.strm").exists())
            again = sync_strm("source", "http://play.invalid", root, rel_prefix="Source", client=cast(GuangYaClient, client))
            self.assertEqual(again["failed"], 1)
            self.assertEqual(old_path.read_bytes(), b"user edited after identity proof")

    def test_legacy_missing_fingerprint_migration_works_for_incremental_and_retry(self):
        for mode in ("incremental", "retry"):
            with self.subTest(mode=mode), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                file = GuangYaFile("video", "Movie.mkv", False, 100, "etag", "new-dir")
                old_path = generate_strm(file, "Old", "http://play.invalid", root)
                strm_repo.upsert_strm_index("guangya:source", file.file_id, file.etag, file.size, file.name,
                                           str(old_path.relative_to(root)), "")
                client = _TreeClient({"source": [GuangYaFile("new-dir", "New", True, parent_id="source")], "new-dir": [file]})
                if mode == "incremental":
                    result = strm_module.sync_strm_incremental("source", [{
                        "source_id": "source", "file_id": file.file_id, "parent_id": file.parent_id,
                        "name": file.name, "rel_dir": "New",
                    }], "http://play.invalid", root, client=cast(GuangYaClient, client))
                    self.assertEqual(result["generated"], 1, result)
                    self.assertFalse(result["fallback_required"], result)
                else:
                    identifier = db.record_strm_failure(source_id="source", source_name="Source", file_id=file.file_id,
                        parent_id=file.parent_id, filename=file.name, action="generate", rel_dir="Old",
                        target_rel_path=str(old_path.relative_to(root)), error="historical migration failed")
                    result = strm_module.retry_strm_failures([identifier], "web", client=cast(GuangYaClient, client), runtime_config={
                        "sources": strm_module.plan_strm_sources([{"id": "source", "name": "Source"}], prefixes={"source": ""}),
                        "strm_root": root, "base_url": "http://play.invalid", "video_exts": ("mkv",),
                        "metadata_enabled": False, "metadata_exts": (), "skip_threshold_mb": 0,
                    })
                    self.assertEqual(result["resolved"], 1, result)
                self.assertEqual(result["failed"], 0, result)
                target = Path(root) / STRM_SUBDIR / "New/Movie.strm"
                self.assertTrue(target.is_file())
                self.assertFalse(old_path.exists())
                events = strm_repo.list_strm_refresh_entries()
                changed_paths = result["changed_strm_paths"] if mode == "incremental" else [event["path"] for event in events]
                self.assertTrue(all(Path(path).is_absolute() for path in changed_paths), changed_paths)
                self.assertIn(str(old_path), changed_paths)
                # 完整校准消费可能尚未 ACK 的旧凭据，之后不能持续重放旧路径。
                recovered = sync_strm("source", "http://play.invalid", root, client=cast(GuangYaClient, client))
                self.assertEqual((recovered["failed"], recovered["generated"]), (0, 0))
                self.assertEqual(strm_repo.list_strm_path_cleanup("guangya:source"), [])
                strm_repo.acknowledge_strm_refresh_paths(strm_repo.list_strm_refresh_entries())
                again = sync_strm("source", "http://play.invalid", root, client=cast(GuangYaClient, client))
                self.assertEqual((again["failed"], again["generated"]), (0, 0))
                self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_legacy_pointer_fingerprint_persists_for_process_exit_cleanup_recovery(self):
        from tests.test_strm_move_recovery import BASE_URL, MoveCloud, crash_move, sync

        for stage in ("before_index", "after_index", "after_delete"):
            # 子进程 tests 使用该固定测试密钥；父进程 Web 夹具必须保持相同签名身份。
            with self.subTest(stage=stage), isolated_test_database() as database_path, tempfile.TemporaryDirectory() as root, patch(
                "app.modules.playgy_signing.get_web_secret", return_value="mediaflux-unit-test-secret",
            ):
                file = MoveCloud().file_info("video")
                old_path = generate_strm(file, "Old", BASE_URL, root)
                payload = old_path.read_bytes()
                strm_repo.upsert_strm_index("guangya:source", file.file_id, file.etag, file.size, file.name,
                                           str(old_path.relative_to(root)), "")
                crash_move(database_path, root, stage)
                if stage != "before_index":
                    receipts = strm_repo.list_strm_path_cleanup("guangya:source")
                    self.assertEqual(len(receipts), 1)
                    self.assertEqual(receipts[0]["content_fingerprint"], f"sha256:{hashlib.sha256(payload).hexdigest()}")
                db.init_db()
                recovered = sync(root, "New")
                target = strm_module._strm_target(file, "New", root)
                self.assertEqual(recovered["failed"], 0, recovered)
                self.assertTrue(target.is_file())
                self.assertEqual(target.read_bytes(), payload)
                self.assertFalse(old_path.exists())
                self.assertEqual(strm_repo.list_strm_path_cleanup("guangya:source"), [])
                self.assertEqual(strm_repo.list_strm_index("guangya:source")[0]["content_fingerprint"], strm_module._content_fingerprint(target))

    def test_full_sync_migrates_indexed_double_suffix_strm(self):
        source_id = f"source-migrate-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        video = GuangYaFile("video", "Movie.mkv", False, 100, "etag", source_id)
        client = _TreeClient({source_id: [video]})
        try:
            with tempfile.TemporaryDirectory() as root:
                old_path = Path(root) / STRM_SUBDIR / "Movie.mkv.strm"
                old_path.parent.mkdir(parents=True)
                payload = strm_module.build_play_url(
                    "http://example", video.file_id, video.etag,
                    video.size, video.name,
                )
                old_path.write_text(payload, encoding="utf-8")
                fingerprint = f"sha256:{hashlib.sha256(payload.encode()).hexdigest()}"
                strm_repo.upsert_strm_index(
                    source_key, video.file_id, video.etag, video.size,
                    video.name, str(old_path), fingerprint,
                )

                result = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    clean_invalid=False,
                )
                new_path = Path(root) / STRM_SUBDIR / "Movie.strm"
                row = strm_repo.list_strm_index(source_key)[0]

                self.assertTrue(new_path.is_file())
                self.assertFalse(old_path.exists())
                self.assertEqual(row["strm_path"], str(new_path))
                self.assertEqual(result["generated"], 1)
                self.assertEqual(result["cleaned"], 1)
        finally:
            _cleanup_source_indexes(source_id)

    def test_long_utf8_names_are_hashed_stably_and_keep_strm_extension(self):
        prefix = "超长中文影视名称" * 40
        first = GuangYaFile("f1", f"{prefix}甲.mkv", False, 100, "e1")
        second = GuangYaFile("f2", f"{prefix}乙.mkv", False, 100, "e2")

        with tempfile.TemporaryDirectory() as root:
            path1 = generate_strm(first, "", "http://example", root)
            again = generate_strm(first, "", "http://example", root)
            path2 = generate_strm(second, "", "http://example", root)

            self.assertEqual(path1, again)
            self.assertNotEqual(path1.name, path2.name)
            self.assertLessEqual(len(path1.name.encode("utf-8")), 255)
            self.assertTrue(path1.name.endswith(".strm"), path1.name)
            self.assertRegex(path1.name, r"~[0-9a-f]{12}\.strm$")
            self.assertFalse(list(path1.parent.glob("*.part")))

    def test_long_video_and_companions_share_the_actual_strm_basename(self):
        source = "long-episode-sidecars"
        stem = "山河入梦" * 20 + ".S01E02CutX"
        sidecars = {"same": ".srt", "forced": ".zho.forced.srt", "episode": ".nfo"}
        payload = b"metadata bytes"
        self.assertEqual(len((stem + ".mkv").encode()), 255)
        client = _TreeClient({source: [
            GuangYaFile("video", stem + ".mkv", False, 150, "v1", source),
            *[GuangYaFile(file_id, stem + suffix, False, len(payload), file_id, source)
              for file_id, suffix in sidecars.items()],
        ]})
        with tempfile.TemporaryDirectory() as root, patch(
            "app.modules.strm.requests.get", side_effect=lambda *_args, **_kwargs: _Response(payload),
        ):
            result = sync_strm(source, "https://media.invalid", root, client=cast(GuangYaClient, client),
                               skip_threshold_mb=0, metadata_exts={"srt", "nfo"})
            self.assertEqual((result["generated"], result["metadata_queued"], result["failed"]), (1, 3, 0))
            self.assertEqual(_drain_metadata_jobs(client, root, {"srt", "nfo"}), 3)
            video = Path(strm_repo.list_strm_index(f"guangya:{source}")[0]["strm_path"])
            indexed = {row["file_id"]: Path(row["strm_path"])
                       for row in strm_repo.list_strm_index(f"guangya-meta:{source}")}
            self.assertEqual(indexed, {file_id: video.with_name(video.stem + suffix)
                                       for file_id, suffix in sidecars.items()})
            self.assertTrue(all(path.read_bytes() == payload for path in indexed.values()))

    def test_long_subtitle_prefers_exact_video_and_requires_a_unique_casefold_match(self):
        source = "long-subtitle-case"
        stem = "冬日长歌" * 18 + ".S01E03"
        suffix = ".eng.forced.srt"
        payload = b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"
        primary = GuangYaFile("video", "ACME." + stem + ".mkv", False, 300, "v1", source)
        alternate = GuangYaFile("alternate", "acme." + stem + ".mkv", False, 300, "v2", source)
        base_url = "https://media.invalid"
        metadata = {"srt"}
        for mode in ("full", "incremental"):
            for label, prefix, videos, owner in (
                ("exact", "ACME", [primary, alternate], primary),
                ("unique", "acme", [primary], primary),
                ("ambiguous", "Acme", [primary, alternate], None),
            ):
                with self.subTest(mode=mode, match=label), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                    subtitle = GuangYaFile("sub", f"{prefix}.{stem}{suffix}", False, len(payload), "s1", source)
                    cloud = _TreeClient({source: videos})
                    client = cast(GuangYaClient, cloud)
                    if mode == "incremental":
                        self.assertEqual(sync_strm(source, base_url, root, client=client)["generated"], len(videos))
                    cloud.tree[source] = [*videos, subtitle]
                    if mode == "full":
                        result = sync_strm(source, base_url, root, client=client, metadata_exts=metadata)
                        self.assertEqual(result["generated"], len(videos))
                    else:
                        result = strm_module.sync_strm_incremental(
                            source, [{"source_id": source, "kind": "metadata", "action": "upsert", **vars(subtitle)}],
                            base_url, root, client=client, metadata_exts=metadata,
                        )
                        self.assertFalse(result["fallback_required"], result)
                    self.assertEqual(result["metadata_queued"], 1)
                    with patch.object(strm_module.requests, "get", return_value=_Response(payload)):
                        self.assertEqual(_drain_metadata_jobs(cloud, root, metadata), 1)
                    indexed = {row["file_id"]: Path(row["strm_path"])
                               for row in strm_repo.list_strm_index(f"guangya:{source}")}
                    sidecar = Path(strm_repo.list_strm_index(f"guangya-meta:{source}")[0]["strm_path"])
                    attached_paths = {video_id for video_id, path in indexed.items()
                                      if path.with_name(path.stem + suffix) == sidecar}
                    self.assertEqual(attached_paths, {owner.file_id} if owner else set())
                    self.assertEqual(sidecar.read_bytes(), payload)

    def test_video_only_incremental_reassigns_existing_long_subtitle(self):
        source = "subtitle-before-video"
        stem = "冬日长歌" * 18 + ".S01E03"
        suffix = ".eng.forced.srt"
        payload = b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"
        primary = GuangYaFile("video", "ACME." + stem + ".mkv", False, 300, "v1", source)
        alternate = GuangYaFile("alternate", "acme." + stem + ".mkv", False, 300, "v2", source)
        subtitle = GuangYaFile("sub", "Acme." + stem + suffix, False, len(payload), "s1", source)
        cloud = _TreeClient({source: [subtitle]})
        client = cast(GuangYaClient, cloud)
        metadata = {"srt"}
        base_url = "https://media.invalid"

        with tempfile.TemporaryDirectory() as root, patch.object(
            strm_module.requests, "get", return_value=_Response(payload),
        ):
            def indexed_subtitle():
                return Path(strm_repo.list_strm_index(f"guangya-meta:{source}")[0]["strm_path"])

            initial = sync_strm(source, base_url, root, client=client, metadata_exts=metadata)
            self.assertEqual(initial["metadata_queued"], 1, initial)
            self.assertEqual(_drain_metadata_jobs(cloud, root, metadata), 1)
            standalone = indexed_subtitle()
            for action, video, members, attached in (
                ("upsert", primary, [primary], True),
                ("upsert", alternate, [primary, alternate], False),
                ("remove", alternate, [primary], True),
            ):
                with self.subTest(action=action, video=video.file_id):
                    before = indexed_subtitle()
                    cloud.tree[source] = [subtitle, *members]
                    result = strm_module.sync_strm_incremental(
                        source, [{"source_id": source, "kind": "video", "action": action, **vars(video)}],
                        base_url, root, client=client, metadata_exts=metadata,
                    )
                    self.assertFalse(result["fallback_required"], result)
                    self.assertEqual(result["metadata_queued"], 1, result)
                    self.assertEqual(_drain_metadata_jobs(cloud, root, metadata), 1)
                    primary_path = Path(strm_repo.list_strm_index(
                        f"guangya:{source}", only_file_ids={primary.file_id},
                    )[0]["strm_path"])
                    expected = primary_path.with_name(primary_path.stem + suffix) if attached else standalone
                    self.assertEqual(indexed_subtitle(), expected)
                    self.assertEqual(expected.read_bytes(), payload)
                    self.assertFalse(before.exists())

    def test_migrates_long_legacy_layout_with_full_scan_or_sidecar_only_incremental(self):
        for stem_bytes, mode in ((208, "full"), (250, "incremental"), (225, "deep"),
                                 (251, "resume"), (250, "old_conflict"), (250, "new_conflict")):
            with self.subTest(stem_bytes=stem_bytes, mode=mode), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                source = "legacy-long"
                base_url = "https://media.invalid"
                suffix = ".S01E02"
                left = stem_bytes - len(suffix)
                stem = "山" * (left // 3) + "x" * (left % 3) + suffix
                self.assertEqual(len(stem.encode()), stem_bytes)
                parts = [f"{index:02d}" + "d" * 253 for index in range(11)] if mode == "deep" else []
                old_folder = Path(root, STRM_SUBDIR, *parts)
                old_folder.mkdir(parents=True)
                rel_dir = "/".join(parts)
                parent = source
                tree = {}
                for index, part in enumerate(parts):
                    child = f"folder-{index}"
                    tree[parent] = [GuangYaFile(child, part, True, parent_id=parent)]
                    parent = child
                subtitle_bytes = b"1\n00:00:00,000 --> 00:00:01,000\nHello\n"
                nfo_bytes = b"<episodedetails><title>Sample</title></episodedetails>"
                video = GuangYaFile("v", stem + ".mkv", False, 150, "v1", parent)
                subtitle = GuangYaFile("srt", stem + ".zho.forced.srt", False, len(subtitle_bytes), "s1", parent)
                nfo = GuangYaFile("nfo", stem + ".nfo", False, len(nfo_bytes), "n1", parent)
                tree[parent] = [video, nfo, subtitle]
                cloud = _TreeClient(tree)
                old_video = old_folder / safe_path_component(stem, extra_suffix=".strm")
                old_nfo = old_folder / safe_path_component(nfo.name)
                old_video.write_text(strm_module.build_play_url(base_url, video.file_id, video.etag, video.size, video.name))
                old_nfo.write_bytes(nfo_bytes)
                manual = old_folder / "user-edited.srt"
                manual.write_bytes(b"keep my custom subtitle")
                new_video = strm_module._strm_target(video, rel_dir, root)
                self.assertNotEqual(old_video, new_video)
                if mode == "deep":
                    self.assertNotEqual(old_video.parent, new_video.parent)
                for namespace, file, legacy in ((f"guangya:{source}", video, old_video),
                                                (f"guangya-meta:{source}", nfo, old_nfo)):
                    # 覆盖历史索引缺指纹，由已验证的播放地址和完整伴随文件回读补齐。
                    strm_repo.upsert_strm_index(namespace, file.file_id, file.etag, file.size, file.name, str(legacy))

                def incremental():
                    return strm_module.sync_strm_incremental(
                        source, [{"source_id": source, "kind": "metadata", "action": "upsert",
                                  "file_id": subtitle.file_id, "parent_id": parent, "name": subtitle.name,
                                  "etag": subtitle.etag, "size": subtitle.size, "rel_dir": rel_dir}],
                        base_url, root, client=cast(GuangYaClient, cloud), skip_threshold_mb=0,
                        metadata_exts={"srt", "nfo"},
                    )

                with patch("app.modules.strm.requests.get", side_effect=lambda url, **_: _Response(
                    subtitle_bytes if url.endswith("/srt") else nfo_bytes,
                )) as get_content:
                    if mode in {"old_conflict", "new_conflict"}:
                        conflict = old_video if mode == "old_conflict" else new_video
                        conflict.parent.mkdir(parents=True, exist_ok=True)
                        conflict.write_bytes(b"manually replaced pointer")
                        result = incremental()
                        self.assertTrue(result["fallback_required"], result)
                        self.assertEqual((result["generated"], result["metadata_queued"]), (0, 0))
                        self.assertEqual(conflict.read_bytes(), b"manually replaced pointer")
                        self.assertTrue(old_video.is_file() and old_nfo.is_file())
                        self.assertEqual(strm_repo.list_strm_index(f"guangya:{source}")[0]["strm_path"], str(old_video))
                        get_content.assert_not_called()
                        continue
                    if mode == "resume":
                        with patch.object(strm_repo, "enqueue_strm_metadata_jobs", side_effect=OSError("queue temporarily unavailable")):
                            interrupted = incremental()
                        self.assertTrue(interrupted["fallback_required"] and new_video.is_file() and old_nfo.is_file())
                    if mode == "full":
                        result = sync_strm(source, base_url, root, client=cast(GuangYaClient, cloud),
                                           skip_threshold_mb=0, metadata_exts={"srt", "nfo"})
                    else:
                        result = incremental()
                    self.assertFalse(result.get("fallback_required"), result)
                    self.assertEqual((result["generated"], result["metadata_queued"]), (int(mode != "resume"), 2))
                    self.assertEqual(_drain_metadata_jobs(cloud, root, {"srt", "nfo"}), 2)
                    self.assertEqual(incremental()["metadata_skipped"], 1)
                self.assertEqual(new_video.with_name(new_video.stem + ".zho.forced.srt").read_bytes(), subtitle_bytes)
                self.assertEqual(new_video.with_suffix(".nfo").read_bytes(), nfo_bytes)
                self.assertEqual(manual.read_bytes(), b"keep my custom subtitle")
                self.assertFalse(old_video.exists() or old_nfo.exists())
                for namespace, expected_paths in (
                    (f"guangya:{source}", {new_video}),
                    (f"guangya-meta:{source}", {new_video.with_suffix(".nfo"), new_video.with_name(new_video.stem + ".zho.forced.srt")}),
                ):
                    self.assertEqual({Path(row["strm_path"]) for row in strm_repo.list_strm_index(namespace)}, expected_paths)
                    self.assertEqual(strm_repo.list_strm_path_cleanup(namespace), [])

    def test_incremental_remove_promotes_same_path_video_from_old_directory(self):
        primary = GuangYaFile("primary", "Movie.mkv", False, 900, "primary-etag", "season")
        alternate = GuangYaFile("alternate", "Movie.mp4", False, 600, "alternate-etag", "season")
        tree = {"source": [GuangYaFile("season", "Season 1", True, parent_id="source")],
                "season": [primary, alternate]}
        client = cast(GuangYaClient, _TreeClient(tree))
        base_url = "https://play.invalid"
        with isolated_test_database(), tempfile.TemporaryDirectory() as root:
            sync_strm("source", base_url, root, client=client, video_exts={"mkv", "mp4"})
            path = Path(root, STRM_SUBDIR, "Season 1", "Movie.strm")
            self.assertIn("/playgy/primary/", path.read_text())
            tree["season"] = [alternate]
            result = strm_module.sync_strm_incremental("source", [
                {"source_id": "source", "kind": "video", "action": "remove", "file_id": primary.file_id,
                 "parent_id": "unrelated", "rel_dir": "Season 1", "name": primary.name},
            ], base_url, root, client=client, video_exts={"mkv", "mp4"})

            self.assertFalse(result["fallback_required"], result)
            self.assertEqual((result["generated"], result["cleaned"]), (1, 0))
            self.assertIn("/playgy/alternate/", path.read_text())
            rows = strm_repo.list_strm_index("guangya:source")
            self.assertEqual([(row["file_id"], row["strm_path"]) for row in rows],
                             [("alternate", str(path))])

    def test_incremental_nfo_replacement_preserves_old_owner_until_worker_commits(self):
        previous, replacement = b"<movie><title>Old</title></movie>", b"<movie><title>New</title></movie>"
        old = GuangYaFile("old", "Movie.nfo", False, len(previous), "old-etag", "source")
        new = GuangYaFile("new", "Movie.nfo", False, len(replacement), "new-etag", "source")
        tree = {"source": [old]}
        cloud = _TreeClient(tree)
        client = cast(GuangYaClient, cloud)
        base_url = "https://play.invalid"
        metadata_exts = {"nfo"}
        for separate_batches in (False, True):
            with self.subTest(separate_batches=separate_batches), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                tree["source"] = [old]
                sync_strm("source", base_url, root, client=client, metadata_exts=metadata_exts)
                with patch("app.modules.strm.requests.get", return_value=_Response(previous)):
                    self.assertEqual(_drain_metadata_jobs(cloud, root, metadata_exts), 1)
                tree["source"] = [new]
                add = {"source_id": "source", "kind": "metadata", "action": "upsert", **vars(new)}
                remove = {"source_id": "source", "kind": "metadata", "action": "remove", "file_id": "old"}
                if separate_batches:
                    queued = strm_module.sync_strm_incremental("source", [add], base_url, root, client=client,
                                                               metadata_exts=metadata_exts)
                    self.assertEqual(queued["metadata_queued"], 1)
                result = strm_module.sync_strm_incremental(
                    "source", [remove] if separate_batches else [add, remove], base_url, root, client=client,
                    metadata_exts=metadata_exts,
                )
                self.assertFalse(result["fallback_required"], result)
                self.assertEqual(result["metadata_cleaned"], 0)
                path = Path(root, STRM_SUBDIR, "Movie.nfo")
                with patch("app.modules.strm.requests.get", side_effect=RuntimeError("暂时无法下载")):
                    self.assertEqual(_drain_metadata_jobs(cloud, root, metadata_exts), 1)
                self.assertEqual(path.read_bytes(), previous)
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], ["old"])
                self.assertTrue(any(row["file_id"] == "new" and row["status"] == "retry_wait"
                                    for row in strm_repo.list_strm_metadata_queue()))
                with db.get_conn() as conn:
                    conn.execute("UPDATE strm_metadata_queue SET next_attempt_at=? WHERE file_id='new'", (db.now(),))
                with patch("app.modules.strm.requests.get", return_value=_Response(replacement)):
                    self.assertEqual(_drain_metadata_jobs(cloud, root, metadata_exts), 1)
                self.assertEqual(path.read_bytes(), replacement)
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], ["new"])

    def test_incremental_subtitle_removal_rechecks_the_old_cloud_directory(self):
        previous = b"preferred subtitle contents"
        replacement = b"backup subtitle"
        folder = GuangYaFile("season", "Season 01", True, parent_id="source")
        primary = GuangYaFile("primary", "Silver Pines.zh.srt", False, len(previous), "primary-etag", "season")
        backup = GuangYaFile("backup", "Silver  Pines.zh.srt", False, len(replacement), "backup-etag", "season")
        lesser = GuangYaFile("lesser", "Silver   Pines.zh.srt", False, 1, "lesser-etag", "season")
        for outcome in ("replace", "remove", "unreadable", "ambiguous"):
            with self.subTest(outcome=outcome), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                folders = [folder]
                tree: dict[str, list[GuangYaFile] | Exception] = {"source": folders, "season": [primary, backup, lesser]}
                cloud = _TreeClient(tree)
                client = cast(GuangYaClient, cloud)
                options = dict(source_dir_id="source", base_url="https://play.invalid", strm_root=root,
                               client=client, metadata_exts={"srt"}, rel_prefix="Show")
                self.assertEqual(sync_strm(**options)["metadata_queued"], 1)
                with patch("app.modules.strm.requests.get", return_value=_Response(previous)):
                    self.assertEqual(_drain_metadata_jobs(cloud, root, {"srt"}), 1)
                path = Path(root, STRM_SUBDIR, "Show", "Season 01", primary.name)
                tree["season"] = [backup, lesser] if outcome == "replace" else []
                if outcome == "unreadable":
                    tree["season"] = RuntimeError("无法读取目录")
                elif outcome == "ambiguous":
                    folders.append(GuangYaFile("other", "Season  01", True, parent_id="source"))
                    tree["other"] = []
                change = {"source_id": "source", "kind": "metadata", "action": "remove",
                          "file_id": primary.file_id, "rel_dir": "Season 01", "parent_id": "destination",
                          "name": "Renamed after departure.srt"}
                stats = strm_module.sync_strm_incremental(**options, changes=[change])
                namespace = "guangya-meta:source"
                self.assertEqual(stats["fallback_required"], outcome in {"unreadable", "ambiguous"}, stats)
                self.assertEqual(stats["metadata_cleaned"], int(outcome == "remove"), stats)
                self.assertEqual(stats["metadata_queued"], int(outcome == "replace"), stats)
                if outcome == "remove":
                    self.assertFalse(path.exists())
                    self.assertFalse(strm_repo.list_strm_index(namespace))
                    continue
                self.assertEqual(path.read_bytes(), previous)
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index(namespace)], ["primary"])
                if outcome == "replace":
                    with patch("app.modules.strm.requests.get", return_value=_Response(replacement)) as download:
                        self.assertEqual(_drain_metadata_jobs(cloud, root, {"srt"}), 1)
                        self.assertTrue(download.call_args.args[0].endswith("/backup"))
                    self.assertEqual(path.read_bytes(), replacement)
                    self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index(namespace)], ["backup"])

    def test_incremental_subtitle_rename_promotes_the_old_path_winner(self):
        primary_bytes, backup_bytes = b"preferred subtitle contents", b"backup subtitle"
        primary = GuangYaFile("primary", "Silver Pines.zh.srt", False, len(primary_bytes), "p1", "season")
        backup = GuangYaFile("backup", "Silver  Pines.zh.srt", False, len(backup_bytes), "b1", "season")
        for mode in ("rename", "move", "destination_winner", "enqueue_retry"):
            with self.subTest(mode=mode), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                folders = [GuangYaFile("season", "Season 01", True, parent_id="source"),
                           GuangYaFile("other", "Season 02", True, parent_id="source")]
                tree = {"source": folders, "season": [primary, backup], "other": []}
                destination_bytes = b"an existing preferred subtitle at the destination"
                keeps_destination = mode == "destination_winner"
                if keeps_destination:
                    tree["other"].append(GuangYaFile("winner", "New title.zh.srt", False, len(destination_bytes), "w1", "other"))
                cloud = _TreeClient(tree)
                options = dict(source_dir_id="source", base_url="https://play.invalid", strm_root=root,
                               client=cast(GuangYaClient, cloud), metadata_exts={"srt"})
                initial_count = 1 + int(keeps_destination)
                self.assertEqual(sync_strm(**options)["metadata_queued"], initial_count)
                media = Path(root, STRM_SUBDIR)
                old_path = media / "Season 01" / primary.name
                moves_directory = mode in {"move", "destination_winner"}
                destination = "Season 02" if moves_directory else "Season 01"
                renamed = GuangYaFile("primary", "New title.zh.srt", False, len(primary_bytes), "p1",
                                       "other" if moves_directory else "season")
                new_path = media / destination / renamed.name
                payloads = {"primary": primary_bytes, "backup": backup_bytes, "winner": destination_bytes}

                with patch("app.modules.strm.requests.get",
                           side_effect=lambda url, **_: _Response(payloads[url.rsplit("/", 1)[-1]])):
                    self.assertEqual(_drain_metadata_jobs(cloud, root, {"srt"}), initial_count)
                    self.assertEqual(old_path.read_bytes(), primary_bytes)
                    tree["season"] = [] if keeps_destination else [backup]
                    tree[renamed.parent_id].append(renamed)
                    change = {"source_id": "source", "kind": "metadata", "action": "upsert",
                              "rel_dir": destination, **vars(renamed)}
                    if mode == "enqueue_retry":
                        enqueue = strm_repo.enqueue_strm_metadata_jobs

                        def unavailable(items, **kwargs):
                            if items[0]["file_id"] == "backup":
                                raise OSError("old path queue unavailable")
                            return enqueue(items, **kwargs)

                        with patch.object(strm_repo, "enqueue_strm_metadata_jobs", side_effect=unavailable):
                            self.assertTrue(strm_module.sync_strm_incremental(**options, changes=[change])["fallback_required"])
                        self.assertEqual(_drain_metadata_jobs(cloud, root, {"srt"}), 0)
                        self.assertEqual(old_path.read_bytes(), primary_bytes)
                        self.assertFalse(new_path.exists())
                    result = strm_module.sync_strm_incremental(**options, changes=[change])
                    self.assertFalse(result["fallback_required"], result)
                    queued = 0 if keeps_destination else 2
                    self.assertEqual(result["metadata_queued"], queued, result)
                    if keeps_destination:
                        self.assertFalse(old_path.exists())
                    else:
                        self.assertEqual(old_path.read_bytes(), primary_bytes)
                    self.assertEqual(_drain_metadata_jobs(cloud, root, {"srt"}), queued)
                    if not keeps_destination:
                        self.assertEqual(old_path.read_bytes(), backup_bytes)
                    self.assertEqual(new_path.read_bytes(), destination_bytes if keeps_destination else primary_bytes)
                    self.assertEqual(sync_strm(**options)["metadata_queued"], 0)

    def test_incremental_subtitle_uses_full_scan_winner_and_revokes_losing_lease(self):
        preferred, alternate = b"subtitle longer verified content", b"other"
        large = GuangYaFile("large", "Silver Pines.zh.srt", False, len(preferred), "large-etag", "source")
        small = GuangYaFile("small", "Silver  Pines.zh.srt", False, len(alternate), "small-etag", "source")
        tree = {"source": [small]}
        cloud = _TreeClient(tree)
        client = cast(GuangYaClient, cloud)
        base_url = "https://play.invalid"
        metadata_exts = {"srt"}
        with isolated_test_database(), tempfile.TemporaryDirectory() as root:
            sync_strm("source", base_url, root, client=client, metadata_exts=metadata_exts)
            lease, = strm_repo.claim_due_strm_metadata_jobs(owner="old-worker")
            tree["source"].append(large)
            result = strm_module.sync_strm_incremental("source", [
                {"source_id": "source", "kind": "metadata", "action": "upsert", **vars(small)},
            ], base_url, root, client=client, metadata_exts=metadata_exts)
            self.assertFalse(result["fallback_required"], result)
            self.assertFalse(strm_repo.strm_metadata_job_is_current(
                lease["id"], expected_owner="old-worker", expected_revision=lease["revision"],
                expected_lease_generation=lease["lease_generation"],
            ))
            with patch("app.modules.strm.requests.get", return_value=_Response(preferred)) as download:
                self.assertEqual(_drain_metadata_jobs(cloud, root, metadata_exts), 1)
                self.assertTrue(download.call_args.args[0].endswith("/large"))
            self.assertEqual(Path(root, STRM_SUBDIR, large.name).read_bytes(), preferred)
            self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index("guangya-meta:source")], ["large"])
            replay = strm_module.sync_strm_incremental("source", [
                {"source_id": "source", "kind": "metadata", "action": "upsert", **vars(small)},
            ], base_url, root, client=client, metadata_exts=metadata_exts)
            self.assertFalse(replay["fallback_required"], replay)
            self.assertEqual((replay["metadata_queued"], replay["metadata_skipped"]), (0, 1))
            self.assertEqual(Path(root, STRM_SUBDIR, large.name).read_bytes(), preferred)

    def test_incremental_metadata_ranks_colliding_paths_across_changed_directories(self):
        preferred, alternate = b"preferred subtitle content", b"other"
        large = GuangYaFile("large", "Movie.zh.srt", False, len(preferred), "large-etag", "dir-a")
        small = GuangYaFile("small", "Movie.zh.srt", False, len(alternate), "small-etag", "dir-b")
        cloud = _TreeClient({
            "source": [GuangYaFile("dir-a", "Silver Pines", True, parent_id="source"),
                       GuangYaFile("dir-b", "Silver  Pines", True, parent_id="source")],
            "dir-a": [large], "dir-b": [small],
        })
        with isolated_test_database(), tempfile.TemporaryDirectory() as root:
            result = strm_module.sync_strm_incremental("source", [
                {"source_id": "source", "kind": "metadata", "action": "upsert",
                 "rel_dir": "Silver  Pines", **vars(small)},
                {"source_id": "source", "kind": "metadata", "action": "upsert",
                 "rel_dir": "Silver Pines", **vars(large)},
            ], "https://play.invalid", root, client=cast(GuangYaClient, cloud), metadata_exts={"srt"})
            self.assertFalse(result["fallback_required"], result)
            self.assertEqual(result["metadata_queued"], 1)
            with patch("app.modules.strm.requests.get", return_value=_Response(preferred)) as download:
                self.assertEqual(_drain_metadata_jobs(cloud, root, {"srt"}), 1)
                self.assertTrue(download.call_args.args[0].endswith("/large"))
            self.assertEqual(Path(root, STRM_SUBDIR, "Silver Pines", large.name).read_bytes(), preferred)

    def test_remote_directory_components_cannot_escape_root(self):
        source_id = f"source-{uuid.uuid4().hex}"
        dangerous_dir = GuangYaFile("dir-1", "../危险\\目录", True, parent_id=source_id)
        video = GuangYaFile("video-1", "片名/正片.mkv", False, 100, "etag", "dir-1")
        client = _TreeClient({source_id: [dangerous_dir], "dir-1": [video]})
        try:
            with tempfile.TemporaryDirectory() as root:
                result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                self.assertEqual(result["generated"], 1)
                generated = list((Path(root) / STRM_SUBDIR).rglob("*.strm"))
                self.assertEqual(len(generated), 1)
                self.assertTrue(generated[0].resolve().is_relative_to((Path(root) / STRM_SUBDIR).resolve()))
                self.assertNotIn("..", generated[0].relative_to(Path(root) / STRM_SUBDIR).parts)
                self.assertRegex(generated[0].name, r"^片名_正片~[0-9a-f]{12}\.strm$")
        finally:
            _cleanup_source_indexes(source_id)

    def test_old_tagged_and_new_nsfw_directories_share_existing_strm_arbitration(self):
        source_id = f"nsfw-names-{uuid.uuid4().hex}"
        client = _TreeClient({
            source_id: [
                GuangYaFile("old", "SSIS-001 (2024) {metatube-javbus-ssis001}", True, parent_id=source_id),
                GuangYaFile("new", "SSIS-001 (2024)", True, parent_id=source_id),
            ],
            "old": [GuangYaFile("old-video", "SSIS-001.2024.mp4", False, 100, "old-etag", "old")],
            "new": [GuangYaFile("new-video", "SSIS-001.2024.mp4", False, 200, "new-etag", "new")],
        })
        try:
            with tempfile.TemporaryDirectory() as root:
                result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                generated = list((Path(root) / STRM_SUBDIR).rglob("*.strm"))
                self.assertEqual(len(generated), 1)
                self.assertEqual(result["duplicates_skipped"], 1)
                self.assertEqual(generated[0].parent.name, "SSIS-001 (2024)")
                self.assertIn("/playgy/new-video/", generated[0].read_text(encoding="utf-8"))
        finally:
            _cleanup_source_indexes(source_id)

    def test_same_target_name_selects_larger_then_stable_file_id_tiebreak(self):
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        files = [
            GuangYaFile("small", "Movie.mkv", False, 100, "small-etag", source_id),
            GuangYaFile("z-large", "Movie.mkv", False, 200, "z-etag", source_id),
            GuangYaFile("a-large", "Movie.mkv", False, 200, "a-etag", source_id),
        ]
        client = _TreeClient({source_id: files})
        try:
            with tempfile.TemporaryDirectory() as root:
                result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                target = Path(root) / STRM_SUBDIR / "Movie.strm"
                self.assertEqual(result["total"], 3)
                self.assertEqual(result["generated"], 1)
                self.assertEqual(result["duplicates_skipped"], 2)
                self.assertIn("/playgy/a-large/", target.read_text(encoding="utf-8"))
                rows = strm_repo.list_strm_index(source_key)
                self.assertEqual([row["file_id"] for row in rows], ["a-large"])
        finally:
            _cleanup_source_indexes(source_id)

    def test_candidate_fold_preserves_first_seen_on_exact_tie(self):
        first = GuangYaFile("same", "Movie.mkv", False, 100, "etag", "first")
        second = GuangYaFile("same", "Movie.mkv", False, 100, "etag", "second")
        target = Path("/library/Movie.mkv.strm")
        winners = {}

        strm_module._record_candidate(winners, target, (first, "first-dir"))
        strm_module._record_candidate(winners, target, (second, "second-dir"))

        winner, rel_dir, duplicate_count = winners[str(target)]
        self.assertIs(winner, first)
        self.assertEqual(rel_dir, "first-dir")
        self.assertEqual(duplicate_count, 1)

    def test_generate_stop_keeps_all_scanned_duplicate_statistics(self):
        source_id = f"source-{uuid.uuid4().hex}"
        files = [
            GuangYaFile("a-small", "A.mkv", False, 100, "a1", source_id),
            GuangYaFile("a-large", "A.mkv", False, 200, "a2", source_id),
            GuangYaFile("b-small", "B.mkv", False, 100, "b1", source_id),
            GuangYaFile("b-large", "B.mkv", False, 200, "b2", source_id),
        ]
        client = _TreeClient({source_id: files})
        phase = {"generate": False}

        def on_progress(stage, _completed, _total, _message):
            if stage == "generate":
                phase["generate"] = True

        try:
            with tempfile.TemporaryDirectory() as root:
                result = sync_strm(
                    source_id,
                    "http://example",
                    root,
                    client=cast(GuangYaClient, client),
                    on_progress=on_progress,
                    should_stop=lambda: phase["generate"],
                )
            self.assertTrue(result["stopped"])
            self.assertEqual(result["stop_stage"], "generate")
            self.assertEqual(result["duplicates_skipped"], 2)
            self.assertEqual(result["skipped"], 2)
        finally:
            _cleanup_source_indexes(source_id)

    def test_winner_change_rewrites_shared_path_without_stale_cleanup_deleting_it(self):
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        tree = {
            source_id: [GuangYaFile("old", "Movie.mkv", False, 100, "old", source_id)]
        }
        client = _TreeClient(tree)
        try:
            with tempfile.TemporaryDirectory() as root:
                sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                tree[source_id] = [GuangYaFile("new", "Movie.mkv", False, 200, "new", source_id)]
                result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))

                target = Path(root) / STRM_SUBDIR / "Movie.strm"
                self.assertTrue(target.exists())
                self.assertIn("/playgy/new/", target.read_text(encoding="utf-8"))
                self.assertEqual(result["cleaned"], 0)
                rows = strm_repo.list_strm_index(source_key)
                self.assertEqual([row["file_id"] for row in rows], ["new"])
        finally:
            _cleanup_source_indexes(source_id)

    def test_metadata_download_rejects_declared_and_streamed_oversize_payloads(self):
        file = GuangYaFile("meta", "poster.jpg", False, 4, "etag", "root")
        cases = (
            _Response(b"", headers={"Content-Length": "5"}),
            _Response(b"", chunks=[b"123", b"45"]),
        )
        for response in cases:
            with self.subTest(response=response), tempfile.TemporaryDirectory() as root, \
                    patch("app.modules.strm._metadata_file_limit", return_value=4), \
                    patch("app.modules.strm.requests.get", return_value=response):
                with self.assertRaises(ValueError):
                    strm_module.prepare_metadata_download(
                        file,
                        "",
                        root,
                        download_url="https://download.invalid/meta",
                    )
                self.assertFalse(list(Path(root).rglob("*.part")))

    def test_metadata_download_rejects_oversize_remote_file_before_request(self):
        file = GuangYaFile("meta", "poster.jpg", False, 5, "etag", "root")
        with tempfile.TemporaryDirectory() as root, \
                patch("app.modules.strm._metadata_file_limit", return_value=4), \
                patch("app.modules.strm.requests.get") as request:
            with self.assertRaises(ValueError):
                strm_module.prepare_metadata_download(
                    file,
                    "",
                    root,
                    download_url="https://download.invalid/meta",
                )
        request.assert_not_called()

    def test_metadata_download_enforces_total_deadline(self):
        file = GuangYaFile("meta", "poster.jpg", False, 4, "etag", "root")
        response = _Response(b"", chunks=[b"12", b"34"])
        with tempfile.TemporaryDirectory() as root, \
                patch("app.modules.strm._metadata_file_limit", return_value=4), \
                patch("app.modules.strm._metadata_download_deadline_seconds", return_value=1), \
                patch("app.modules.strm.time.monotonic", side_effect=[0.0, 0.0, 0.5, 1.5]), \
                patch("app.modules.strm.requests.get", return_value=response):
            with self.assertRaises(TimeoutError):
                strm_module.prepare_metadata_download(
                    file,
                    "",
                    root,
                    download_url="https://download.invalid/meta",
                )
            self.assertFalse(list(Path(root).rglob("*.part")))

    def test_index_and_cleanup_database_calls_stay_on_coordinator_thread(self):
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        client = _TreeClient({
            source_id: [
                GuangYaFile("video", "Movie.mkv", False, 100, "v", source_id),
                GuangYaFile("meta", "Movie.nfo", False, 4, "m", source_id),
            ]
        })
        client.get_download_url = lambda file_id: "https://download.invalid/meta"
        coordinator = threading.get_ident()
        call_threads = []
        original_upsert = strm_repo.upsert_strm_index
        original_list = strm_repo.list_strm_index
        original_delete = strm_repo.delete_strm_index_ids

        def record(callable_):
            def wrapper(*args, **kwargs):
                call_threads.append(threading.get_ident())
                return callable_(*args, **kwargs)
            return wrapper

        try:
            with tempfile.TemporaryDirectory() as root, \
                    patch("app.modules.strm.requests.get", return_value=_Response(b"nfo")), \
                    patch("app.repositories.strm.upsert_strm_index", side_effect=record(original_upsert)), \
                    patch("app.repositories.strm.list_strm_index", side_effect=record(original_list)), \
                    patch("app.repositories.strm.delete_strm_index_ids", side_effect=record(original_delete)):
                sync_strm(
                    source_id,
                    "http://example",
                    root,
                    client=cast(GuangYaClient, client),
                    metadata_exts={"nfo"},
                )
            self.assertTrue(call_threads)
            self.assertEqual(set(call_threads), {coordinator})
        finally:
            for cleanup_key in (source_key, f"guangya-meta:{source_id}"):
                rows = original_list(cleanup_key)
                original_delete(cleanup_key, [row["file_id"] for row in rows])

    def test_failed_winner_install_preserves_old_file_and_index_and_skips_cleanup(self):
        """新赢家安装任一步失败，都必须回滚到旧赢家并熔断 stale cleanup。"""
        original_upsert = strm_repo.upsert_strm_index
        original_delete = strm_repo.delete_strm_index_ids
        original_replace = Path.replace

        for stage in ("generate", "replace", "upsert", "old_index"):
            with self.subTest(stage=stage):
                source_id = f"source-{stage}-{uuid.uuid4().hex}"
                source_key = f"guangya:{source_id}"
                tree = {
                    source_id: [GuangYaFile("old", "Movie.mkv", False, 100, "old-etag", source_id)]
                }
                client = _TreeClient(tree)
                try:
                    with tempfile.TemporaryDirectory() as root:
                        first = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                        self.assertEqual(first["generated"], 1)
                        target = Path(root) / STRM_SUBDIR / "Movie.strm"
                        old_text = target.read_text(encoding="utf-8")
                        tree[source_id] = [
                            GuangYaFile("new", "Movie.mkv", False, 200, "new-etag", source_id)
                        ]

                        patches: list[AbstractContextManager[object]] = []
                        if stage == "generate":
                            patches.append(patch("app.modules.strm.generate_strm", side_effect=OSError("generate failed")))
                        elif stage == "replace":
                            def fail_new_replace(path_obj, destination):
                                if path_obj.name.endswith(".part") and Path(destination) == target:
                                    raise OSError("replace failed")
                                return original_replace(path_obj, destination)
                            patches.append(patch.object(Path, "replace", new=fail_new_replace))
                        elif stage == "upsert":
                            def fail_new_upsert(source, file_id, *args, **kwargs):
                                if file_id == "new":
                                    raise RuntimeError("upsert failed")
                                return original_upsert(source, file_id, *args, **kwargs)
                            patches.append(patch("app.repositories.strm.upsert_strm_index", side_effect=fail_new_upsert))
                        else:
                            def fail_conflict_transaction(source, file_id, *args, **kwargs):
                                if file_id == "new" and tuple(
                                    kwargs.get("conflicting_file_ids") or ()
                                ) == ("old",):
                                    raise RuntimeError("old index delete failed")
                                return original_upsert(source, file_id, *args, **kwargs)
                            patches.append(patch(
                                "app.repositories.strm.upsert_strm_index",
                                side_effect=fail_conflict_transaction,
                            ))

                        with ExitStack() as patch_stack:
                            for current_patch in patches:
                                patch_stack.enter_context(current_patch)
                            try:
                                result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                                raised = None
                            except Exception as exc:
                                result = {}
                                raised = exc

                        self.assertIsNone(raised, f"{stage} 不应把事务异常抛出: {raised}")
                        self.assertTrue(result.get("clean_skipped"), stage)
                        self.assertTrue(target.exists(), stage)
                        self.assertEqual(target.read_text(encoding="utf-8"), old_text, stage)
                        rows = strm_repo.list_strm_index(source_key)
                        self.assertEqual([row["file_id"] for row in rows], ["old"], stage)
                finally:
                    for cleanup_key in (source_key, f"guangya-meta:{source_id}"):
                        rows = strm_repo.list_strm_index(cleanup_key)
                        original_delete(cleanup_key, [row["file_id"] for row in rows])

    def test_old_path_unlink_failure_rolls_back_new_path_and_index(self):
        """同一 file_id 改名时，旧路径删除失败必须完整回滚。"""
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        tree = {
            source_id: [GuangYaFile("same-id", "Old.mkv", False, 100, "old-etag", source_id)]
        }
        client = _TreeClient(tree)
        original_unlink = Path.unlink
        try:
            with tempfile.TemporaryDirectory() as root:
                sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                old_path = Path(root) / STRM_SUBDIR / "Old.strm"
                old_text = old_path.read_text(encoding="utf-8")
                new_path = Path(root) / STRM_SUBDIR / "New.strm"
                tree[source_id] = [
                    GuangYaFile("same-id", "New.mkv", False, 120, "new-etag", source_id)
                ]

                old_inode = old_path.stat().st_ino
                failed = []

                def fail_old_unlink(path_obj, *args, **kwargs):
                    if path_obj.is_file() and path_obj.stat().st_ino == old_inode:
                        failed.append(path_obj)
                        raise OSError("old path unlink failed")
                    return original_unlink(path_obj, *args, **kwargs)

                with patch.object(Path, "unlink", new=fail_old_unlink):
                    result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))

                self.assertTrue(result["clean_skipped"])
                self.assertEqual(len(failed), 1, "必须实际触发原文件删除失败")
                self.assertTrue(old_path.exists())
                self.assertEqual(old_path.read_text(encoding="utf-8"), old_text)
                self.assertFalse(new_path.exists())
                rows = strm_repo.list_strm_index(source_key)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["file_id"], "same-id")
                self.assertEqual(rows[0]["etag"], "old-etag")
                self.assertEqual(rows[0]["strm_path"], str(old_path))
        finally:
            _cleanup_source_indexes(source_id)

    def test_windows_reserved_and_forbidden_components_are_sanitized_stably(self):
        for raw in ("CON", "con.txt", "AUX.", "bad:name?x*", "trailing. "):
            with self.subTest(raw=raw):
                cleaned = safe_path_component(raw)
                self.assertEqual(cleaned, safe_path_component(raw))
                self.assertFalse(any(char in cleaned for char in '<>:"/\\|?*'))
                self.assertFalse(cleaned.endswith((" ", ".")))
                stem = cleaned.split(".", 1)[0].upper()
                self.assertNotIn(stem, {
                    "CON", "PRN", "AUX", "NUL",
                    *(f"COM{i}" for i in range(1, 10)),
                    *(f"LPT{i}" for i in range(1, 10)),
                })
        self.assertNotEqual(safe_path_component("CON"), safe_path_component("_CON"))

    def test_full_scan_ignores_remote_directory_cycles(self):
        source_id = f"source-{uuid.uuid4().hex}"
        calls = {}

        class CountingClient(_TreeClient):
            def list_dir(self, file_id):
                calls[file_id] = calls.get(file_id, 0) + 1
                return super().list_dir(file_id)

        client = CountingClient({
            source_id: [GuangYaFile("dir-a", "A", True, parent_id=source_id)],
            "dir-a": [
                GuangYaFile(source_id, "root-loop", True, parent_id="dir-a"),
                GuangYaFile("video-a", "Episode.mkv", False, 10, "etag", "dir-a"),
            ],
        })
        try:
            with tempfile.TemporaryDirectory() as root:
                result = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client), clean_invalid=False,
                )
            self.assertEqual(result["generated"], 1)
            self.assertEqual(result["directories"], 2)
            self.assertEqual(calls, {source_id: 1, "dir-a": 1})
        finally:
            _cleanup_source_indexes(source_id)

    def test_full_scan_handles_directory_depth_beyond_python_recursion_limit(self):
        source_id = f"source-{uuid.uuid4().hex}"
        tree = {}
        current = source_id
        depth = 1100
        for index in range(depth):
            child = f"dir-{index}"
            tree[current] = [GuangYaFile(child, "d", True, parent_id=current)]
            current = child
        tree[current] = []
        client = _TreeClient(tree)
        try:
            with tempfile.TemporaryDirectory() as root:
                result = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client), clean_invalid=False,
                )
            self.assertEqual(result["directories"], depth + 1)
            self.assertEqual(result["failed"], 0)
        finally:
            _cleanup_source_indexes(source_id)

    def test_retry_lookup_ignores_cycles_per_source(self):
        source_id = f"source-{uuid.uuid4().hex}"
        calls = {}

        class CountingClient(_TreeClient):
            def list_dir(self, file_id):
                calls[file_id] = calls.get(file_id, 0) + 1
                return super().list_dir(file_id)

        client = CountingClient({
            source_id: [GuangYaFile("dir-a", "A", True, parent_id=source_id)],
            "dir-a": [
                GuangYaFile(source_id, "root-loop", True, parent_id="dir-a"),
                GuangYaFile("wanted", "Episode.mkv", False, 10, "etag", "dir-a"),
            ],
        })
        lookup = strm_module._locate_retry_files(
            client, [{"id": source_id, "rel_prefix": ""}], {(source_id, "wanted")},
        )
        self.assertIn((source_id, "wanted"), lookup.located)
        self.assertFalse(lookup.scan_incomplete)
        self.assertFalse(lookup.stopped)
        self.assertEqual(calls, {source_id: 1, "dir-a": 1})

    def test_retry_lookup_enforces_directory_entry_and_deadline_budgets(self):
        cases = (
            (
                "directories",
                {
                    "source": [GuangYaFile("child", "Child", True, parent_id="source")],
                    "child": [GuangYaFile("wanted", "Episode.mkv", False, 10, "e", "child")],
                },
                (1, 100, 100, 60),
                None,
            ),
            (
                "entries",
                {
                    "source": [
                        GuangYaFile("other", "Other.mkv", False, 10, "o", "source"),
                        GuangYaFile("wanted", "Episode.mkv", False, 10, "e", "source"),
                    ],
                },
                (100, 1, 100, 60),
                None,
            ),
            (
                "deadline",
                {
                    "source": [GuangYaFile("wanted", "Episode.mkv", False, 10, "e", "source")],
                },
                (100, 100, 100, 1),
                (0.0, 2.0),
            ),
        )
        for reason, tree, limits, clock_values in cases:
            with self.subTest(reason=reason), patch(
                "app.modules.strm._scan_limits", return_value=limits
            ):
                client = _TreeClient(tree)
                clock = (
                    patch(
                        "app.modules.strm.time.monotonic",
                        side_effect=lambda values=iter(clock_values or ()): next(values, 2.0),
                    )
                    if clock_values is not None
                    else nullcontext()
                )
                with clock:
                    lookup = strm_module._locate_retry_files(
                        client, [{"id": "source", "rel_prefix": ""}], {("source", "wanted")},
                    )
                self.assertNotIn(("source", "wanted"), lookup.located)
                self.assertTrue(lookup.scan_incomplete)
                self.assertEqual(lookup.scan_limit_reason, reason)
                self.assertLessEqual(lookup.entries, limits[1])

    def test_retry_lookup_applies_entry_budget_before_advancing_iter_dir(self):
        class PagingClient:
            def __init__(self):
                self.yielded = 0

            def iter_dir(self, _file_id, *, should_stop=None, max_items=None):
                if should_stop and should_stop():
                    return
                for index in range(3):
                    self.yielded += 1
                    yield GuangYaFile(
                        f"other-{index}", f"Other-{index}.mkv", False,
                        10, str(index), "source",
                    )

        client = PagingClient()
        with patch("app.modules.strm._scan_limits", return_value=(100, 1, 100, 60)):
            lookup = strm_module._locate_retry_files(
                client, [{"id": "source", "rel_prefix": ""}], {("source", "wanted")},
            )

        self.assertEqual(client.yielded, 1)
        self.assertEqual(lookup.entries, 1)
        self.assertTrue(lookup.scan_incomplete)
        self.assertEqual(lookup.scan_limit_reason, "entries")

    def test_cleaned_names_always_get_raw_name_hash_to_avoid_component_collisions(self):
        """只要发生清洗，就必须用原名哈希区分清洗前不同的组件。"""
        escaped = safe_path_component("Movie\\Cut.mkv", extra_suffix=".strm")
        literal = safe_path_component("Movie_Cut.mkv", extra_suffix=".strm")
        self.assertNotEqual(escaped, literal)
        self.assertEqual(escaped, safe_path_component("Movie\\Cut.mkv", extra_suffix=".strm"))
        self.assertRegex(escaped, r"^Movie_Cut~[0-9a-f]{12}\.mkv\.strm$")
        self.assertEqual(literal, "Movie_Cut.mkv.strm")

        source_id = f"source-{uuid.uuid4().hex}"
        client = _TreeClient({
            source_id: [
                GuangYaFile("dir-a", "Season\\Cut", True, parent_id=source_id),
                GuangYaFile("dir-b", "Season_Cut", True, parent_id=source_id),
            ],
            "dir-a": [GuangYaFile("video-a", "Episode.mkv", False, 10, "a", "dir-a")],
            "dir-b": [GuangYaFile("video-b", "Episode.mkv", False, 10, "b", "dir-b")],
        })
        try:
            with tempfile.TemporaryDirectory() as root:
                result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))
                generated = list((Path(root) / STRM_SUBDIR).rglob("*.strm"))
                self.assertEqual(result["generated"], 2)
                self.assertEqual(len(generated), 2)
                self.assertEqual(len({path.parent.name for path in generated}), 2)
        finally:
            _cleanup_source_indexes(source_id)

    def test_metadata_same_size_new_identity_refreshes_content_and_index_state(self):
        """同名元数据的 file_id/etag 改变时，不能仅凭尺寸相同跳过。"""
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya-meta:{source_id}"
        tree = {
            source_id: [GuangYaFile("meta-old", "poster.jpg", False, 8, "etag-old", source_id)]
        }
        client = _TreeClient(tree)
        client.get_download_url = lambda file_id: f"https://download.invalid/{file_id}"

        def fake_get(url, stream, timeout):
            payload = b"old-data" if url.endswith("meta-old") else b"new-data"
            return _Response(payload)

        try:
            with tempfile.TemporaryDirectory() as root, patch(
                "app.modules.strm.requests.get", side_effect=fake_get
            ):
                first = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )
                self.assertEqual(first["metadata_queued"], 1)
                self.assertEqual(_drain_metadata_jobs(client, root, {"jpg"}), 1)
                target = Path(root) / STRM_SUBDIR / "poster.jpg"
                self.assertEqual(target.read_bytes(), b"old-data")

                tree[source_id] = [
                    GuangYaFile("meta-new", "poster.jpg", False, 8, "etag-new", source_id)
                ]
                second = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )
                self.assertEqual(second["metadata_queued"], 1)
                self.assertEqual(_drain_metadata_jobs(client, root, {"jpg"}), 1)

                self.assertEqual(second["metadata_skipped"], 0)
                self.assertEqual(target.read_bytes(), b"new-data")
                rows = strm_repo.list_strm_index(source_key)
                self.assertEqual([row["file_id"] for row in rows], ["meta-new"])
                self.assertEqual(rows[0]["etag"], "etag-new")
                self.assertEqual(rows[0]["strm_path"], str(target))
        finally:
            _cleanup_source_indexes(source_id)

    def test_metadata_index_failure_restores_previous_content_and_state(self):
        """元数据文件已下载但索引提交失败时，必须恢复旧文件和旧索引。"""
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya-meta:{source_id}"
        tree = {
            source_id: [GuangYaFile("meta-old", "poster.jpg", False, 8, "etag-old", source_id)]
        }
        client = _TreeClient(tree)
        client.get_download_url = lambda file_id: f"https://download.invalid/{file_id}"
        original_upsert = strm_repo.upsert_strm_index

        def fake_get(url, stream, timeout):
            return _Response(b"old-data" if url.endswith("meta-old") else b"new-data")

        try:
            with tempfile.TemporaryDirectory() as root, patch(
                "app.modules.strm.requests.get", side_effect=fake_get
            ):
                sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )
                self.assertEqual(_drain_metadata_jobs(client, root, {"jpg"}), 1)
                target = Path(root) / STRM_SUBDIR / "poster.jpg"
                old_text = target.read_bytes()
                tree[source_id] = [
                    GuangYaFile("meta-new", "poster.jpg", False, 8, "etag-new", source_id)
                ]

                def fail_new_upsert(source, file_id, *args, **kwargs):
                    if file_id == "meta-new":
                        raise RuntimeError("metadata upsert failed")
                    return original_upsert(source, file_id, *args, **kwargs)

                with patch(
                    "app.repositories.strm.upsert_strm_index", side_effect=fail_new_upsert
                ):
                    result = sync_strm(
                        source_id, "http://example", root, client=cast(GuangYaClient, client),
                        metadata_exts={"jpg"},
                    )
                    self.assertEqual(result["metadata_queued"], 1)
                    self.assertEqual(_drain_metadata_jobs(client, root, {"jpg"}), 1)

                self.assertTrue(target.exists())
                self.assertEqual(target.read_bytes(), old_text)
                rows = strm_repo.list_strm_index(source_key)
                self.assertEqual([row["file_id"] for row in rows], ["meta-old"])
                queue = [
                    dict(row) for row in strm_repo.list_strm_metadata_queue()
                    if row["file_id"] == "meta-new"
                ]
                self.assertEqual(queue[0]["status"], "retry_wait")
        finally:
            _cleanup_source_indexes(source_id)

    def test_disabling_metadata_sync_preserves_downloaded_file_and_index(self):
        """关闭 metadata_exts 后不得扫描或清理独立元数据 namespace。"""
        source_id = f"source-{uuid.uuid4().hex}"
        metadata_key = f"guangya-meta:{source_id}"
        tree = {
            source_id: [GuangYaFile("poster", "poster.jpg", False, 4, "etag", source_id)]
        }
        client = _TreeClient(tree)
        client.get_download_url = lambda file_id: f"https://download.invalid/{file_id}"

        try:
            with tempfile.TemporaryDirectory() as root, patch(
                "app.modules.strm.requests.get", return_value=_Response(b"data")
            ):
                enabled = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )
                self.assertEqual(enabled["metadata_queued"], 1)
                self.assertEqual(_drain_metadata_jobs(client, root, {"jpg"}), 1)
                target = Path(root) / STRM_SUBDIR / "poster.jpg"
                self.assertTrue(target.exists())

                disabled = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts=set(),
                )

                self.assertEqual(disabled["metadata_total"], 0)
                self.assertEqual(disabled["metadata_cleaned"], 0)
                self.assertTrue(target.exists())
                rows = strm_repo.list_strm_index(metadata_key)
                self.assertEqual([row["file_id"] for row in rows], ["poster"])
                self.assertEqual(rows[0]["strm_path"], str(target))
        finally:
            _cleanup_source_indexes(source_id)

    def test_complete_enabled_scan_cleans_video_and_metadata_with_split_stats(self):
        """完整成功扫描时分别清理失效 STRM 与元数据并拆分统计。"""
        source_id = f"source-{uuid.uuid4().hex}"
        video_key = f"guangya:{source_id}"
        metadata_key = f"guangya-meta:{source_id}"
        tree: dict[str, list[GuangYaFile] | Exception] = {
            source_id: [
                GuangYaFile("video", "Movie.mkv", False, 100, "video-etag", source_id),
                GuangYaFile("poster", "poster.jpg", False, 4, "meta-etag", source_id),
            ]
        }
        client = _TreeClient(tree)
        client.get_download_url = lambda file_id: f"https://download.invalid/{file_id}"

        try:
            with tempfile.TemporaryDirectory() as root, patch(
                "app.modules.strm.requests.get", return_value=_Response(b"data")
            ):
                sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )
                self.assertEqual(_drain_metadata_jobs(client, root, {"jpg"}), 1)
                video_path = Path(root) / STRM_SUBDIR / "Movie.strm"
                metadata_path = Path(root) / STRM_SUBDIR / "poster.jpg"
                tree[source_id] = []

                result = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )

                self.assertEqual(result["cleaned"], 1)
                self.assertEqual(result["metadata_cleaned"], 1)
                self.assertFalse(video_path.exists())
                self.assertFalse(metadata_path.exists())
                self.assertEqual(strm_repo.list_strm_index(video_key), [])
                self.assertEqual(strm_repo.list_strm_index(metadata_key), [])
        finally:
            _cleanup_source_indexes(source_id)

    def test_remote_scan_failure_preserves_both_namespaces(self):
        """任一远端目录扫描失败时，视频和元数据 namespace 都禁止清理。"""
        source_id = f"source-{uuid.uuid4().hex}"
        video_key = f"guangya:{source_id}"
        metadata_key = f"guangya-meta:{source_id}"
        tree: dict[str, list[GuangYaFile] | Exception] = {
            source_id: [
                GuangYaFile("video", "Movie.mkv", False, 100, "video-etag", source_id),
                GuangYaFile("poster", "poster.jpg", False, 4, "meta-etag", source_id),
            ]
        }
        client = _TreeClient(tree)
        client.get_download_url = lambda file_id: f"https://download.invalid/{file_id}"

        try:
            with tempfile.TemporaryDirectory() as root, patch(
                "app.modules.strm.requests.get", return_value=_Response(b"data")
            ):
                sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )
                self.assertEqual(_drain_metadata_jobs(client, root, {"jpg"}), 1)
                video_path = Path(root) / STRM_SUBDIR / "Movie.strm"
                metadata_path = Path(root) / STRM_SUBDIR / "poster.jpg"
                tree[source_id] = [
                    GuangYaFile("broken-dir", "Broken", True, parent_id=source_id)
                ]
                tree["broken-dir"] = RuntimeError("scan failed")

                result = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts={"jpg"},
                )

                self.assertTrue(result["clean_skipped"])
                self.assertEqual(result["cleaned"], 0)
                self.assertEqual(result["metadata_cleaned"], 0)
                self.assertTrue(video_path.exists())
                self.assertTrue(metadata_path.exists())
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index(video_key)], ["video"])
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index(metadata_key)], ["poster"])
        finally:
            _cleanup_source_indexes(source_id)

    def test_legacy_metadata_rows_in_video_namespace_are_preserved_conservatively(self):
        """旧版混合 namespace 中非 STRM 记录不能因迁移猜测被删除。"""
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        client = _TreeClient({source_id: []})

        try:
            with tempfile.TemporaryDirectory() as root:
                legacy_metadata = Path(root) / STRM_SUBDIR / "legacy.jpg"
                stale_strm = Path(root) / STRM_SUBDIR / "stale.mkv.strm"
                legacy_metadata.parent.mkdir(parents=True)
                legacy_metadata.write_bytes(b"legacy")
                stale_strm.write_text("old", encoding="utf-8")
                strm_repo.upsert_strm_index(
                    source_key, "legacy-meta", "meta-etag", 6,
                    "legacy.jpg", str(legacy_metadata),
                )
                strm_repo.upsert_strm_index(
                    source_key, "stale-video", "video-etag", 3,
                    "stale.mkv", str(stale_strm),
                )

                result = sync_strm(
                    source_id, "http://example", root, client=cast(GuangYaClient, client),
                    metadata_exts=set(),
                )

                self.assertEqual(result["cleaned"], 0)
                self.assertEqual(result["metadata_cleaned"], 0)
                self.assertTrue(result["clean_skipped"])
                self.assertTrue(legacy_metadata.exists())
                self.assertTrue(stale_strm.exists())
                rows = strm_repo.list_strm_index(source_key)
                self.assertEqual(
                    [row["file_id"] for row in rows],
                    ["legacy-meta", "stale-video"],
                )
        finally:
            _cleanup_source_indexes(source_id)

    def test_deep_relative_paths_are_stably_compressed_within_byte_budget(self):
        """完整相对路径超预算时必须稳定压缩目录组件而不是触发 ENAMETOOLONG。"""
        file = GuangYaFile("deep", "Final.Movie.2160p.mkv", False, 100, "etag")
        component = "非常深的中文目录" * 12
        rel_dir = "/".join(f"{index:02d}-{component}" for index in range(36))

        with tempfile.TemporaryDirectory() as root:
            first = generate_strm(file, rel_dir, "http://example", root)
            second = generate_strm(file, rel_dir, "http://example", root)
            relative = first.relative_to(Path(root))
            budget = getattr(strm_module, "MAX_RELATIVE_PATH_BYTES", 3072)

            self.assertEqual(first, second)
            self.assertTrue(first.exists())
            self.assertLessEqual(len(str(relative).encode("utf-8")), budget)
            self.assertTrue(first.name.endswith(".strm"))
            self.assertTrue(any(part.startswith("~path-") for part in relative.parts))

    def test_any_directory_scan_failure_disables_stale_cleanup_for_whole_round(self):
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        stale_id = "stale"
        failing_dir = GuangYaFile("broken-dir", "Broken", True, parent_id=source_id)
        video = GuangYaFile("new", "New.mkv", False, 100, "new", source_id)
        client = _TreeClient({
            source_id: [video, failing_dir],
            "broken-dir": RuntimeError("scan failed"),
        })
        try:
            with tempfile.TemporaryDirectory() as root:
                stale_path = Path(root) / STRM_SUBDIR / "Stale.mkv.strm"
                stale_path.parent.mkdir(parents=True)
                stale_path.write_text("old", encoding="utf-8")
                strm_repo.upsert_strm_index(source_key, stale_id, "e", 1, "Stale.mkv", str(stale_path))

                result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))

                self.assertTrue(result["clean_skipped"])
                self.assertTrue(result["scan_incomplete"])
                self.assertEqual(result["generated"], 0)
                self.assertFalse((Path(root) / STRM_SUBDIR / "New.strm").exists())
                self.assertTrue(stale_path.exists())
                self.assertEqual([row["file_id"] for row in strm_repo.list_strm_index(source_key)], [stale_id])
        finally:
            _cleanup_source_indexes(source_id)

    def test_scan_budget_aborts_before_generation_and_preserves_existing_index(self):
        source_id = f"source-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        client = _TreeClient({
            source_id: [
                GuangYaFile("new-a", "A.mkv", False, 100, "a", source_id),
                GuangYaFile("new-b", "B.mkv", False, 100, "b", source_id),
            ]
        })
        try:
            with tempfile.TemporaryDirectory() as root:
                stale_path = Path(root) / STRM_SUBDIR / "Stale.mkv.strm"
                stale_path.parent.mkdir(parents=True)
                stale_path.write_text("old", encoding="utf-8")
                strm_repo.upsert_strm_index(source_key, "stale", "e", 1, "Stale.mkv", str(stale_path))

                with patch("app.modules.strm._scan_limits", return_value=(100, 1, 100, 60)):
                    result = sync_strm(source_id, "http://example", root, client=cast(GuangYaClient, client))

                self.assertTrue(result["scan_incomplete"])
                self.assertEqual(result["scan_limit_reason"], "entries")
                self.assertEqual(result["generated"], 0)
                self.assertTrue(result["clean_skipped"])
                self.assertTrue(stale_path.exists())
                self.assertFalse((Path(root) / STRM_SUBDIR / "A.strm").exists())
                self.assertEqual(
                    [row["file_id"] for row in strm_repo.list_strm_index(source_key)],
                    ["stale"],
                )
        finally:
            _cleanup_source_indexes(source_id)


class StrmSnapshotOwnershipTests(IsolatedDatabaseTestCase):
    """直接覆盖账号快照投影与历史索引归属校验，不启动完整同步。"""

    def setUp(self):
        super().setUp()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM strm_index")

    @staticmethod
    def _record_history(source_key: str, file_id: str) -> None:
        strm_repo.upsert_strm_index(
            source_key, file_id, "etag", 1, f"{file_id}.nfo", f"/{file_id}.strm",
        )

    def test_virtual_zero_root_nested_closure_and_same_name_directories(self):
        snapshot = {
            "account": GuangYaFile("account", "账号目录", True, parent_id="0"),
            "source": GuangYaFile("source", "来源", True, parent_id="account"),
            "sibling": GuangYaFile("sibling", "其他来源", True, parent_id="account"),
            "season-a": GuangYaFile("season-a", "Season", True, parent_id="source"),
            "season-b": GuangYaFile("season-b", "Season", True, parent_id="source"),
            "episode-a": GuangYaFile("episode-a", "A.mkv", False, parent_id="season-a"),
            "episode-b": GuangYaFile("episode-b", "B.mkv", False, parent_id="season-b"),
            "sibling-video": GuangYaFile(
                "sibling-video", "Else.mkv", False, parent_id="sibling",
            ),
        }

        # "0" 是虚拟根，不要求 snapshot 中存在 file_id="0" 的目录对象。
        account_root = strm_module._source_snapshot_directories(snapshot, "0", {})
        self.assertEqual(
            [item.file_id for item in account_root["0"]], ["account"],
        )

        observed = {
            "source": strm_module._directory_fingerprint(
                [snapshot["season-a"], snapshot["season-b"]],
            ),
            "season-a": strm_module._directory_fingerprint([snapshot["episode-a"]]),
            "season-b": strm_module._directory_fingerprint([snapshot["episode-b"]]),
        }
        source_dirs = strm_module._source_snapshot_directories(
            snapshot, "source", observed,
        )

        self.assertEqual(set(source_dirs), {"source", "season-a", "season-b"})
        self.assertEqual(
            {item.file_id for item in source_dirs["source"]}, {"season-a", "season-b"},
        )
        self.assertEqual(
            [item.file_id for item in source_dirs["season-a"]], ["episode-a"],
        )
        self.assertEqual(
            [item.file_id for item in source_dirs["season-b"]], ["episode-b"],
        )
        self.assertNotIn("sibling-video", {
            item.file_id for files in source_dirs.values() for item in files
        })

    def test_missing_source_root_and_reachable_source_cycle_are_rejected(self):
        with self.subTest("missing root"), self.assertRaises(RuntimeError):
            strm_module._source_snapshot_directories({}, "missing-source", {})

        with self.subTest("source is not a directory"):
            snapshot = {
                "source": GuangYaFile("source", "not-a-directory", False),
            }
            with self.assertRaises(RuntimeError):
                strm_module._source_snapshot_directories(snapshot, "source", {})

        with self.subTest("reachable cycle"):
            snapshot = {
                # source -> branch -> tail -> source；所有节点从来源可达。
                "source": GuangYaFile("source", "来源", True, parent_id="tail"),
                "branch": GuangYaFile("branch", "分支", True, parent_id="source"),
                "tail": GuangYaFile("tail", "尾部", True, parent_id="branch"),
            }
            with self.assertRaises(RuntimeError):
                strm_module._source_snapshot_directories(snapshot, "source", {})

    def test_changed_observed_directory_fingerprint_is_rejected(self):
        source = GuangYaFile("source", "来源", True)
        child = GuangYaFile("video", "Movie.mkv", False, parent_id="source")
        second_child = GuangYaFile("video-2", "Other.mkv", False, parent_id="source")
        snapshot = {
            source.file_id: source,
            child.file_id: child,
            second_child.file_id: second_child,
        }

        observed = strm_module._directory_fingerprint([child, second_child])
        child.md5 = "a" * 32
        self.assertEqual(observed, strm_module._directory_fingerprint([second_child, child]))
        with self.assertRaises(RuntimeError):
            strm_module._source_snapshot_directories(
                snapshot, "source", {"source": strm_module._directory_fingerprint([])},
            )

    def test_metadata_namespace_historical_orphan_blocks_cleanup(self):
        source_id = "metadata-orphan-source"
        snapshot = {
            source_id: GuangYaFile(source_id, "来源", True),
            "legacy-meta": GuangYaFile(
                "legacy-meta", "Movie.nfo", False, parent_id="missing-parent",
            ),
        }
        source_key = f"guangya-meta:{source_id}"
        self._record_history(source_key, "legacy-meta")

        # 真实 SQLite 索引行用于确保 metadata 命名空间也参与归属核验。
        self.assertEqual(
            [row["file_id"] for row in strm_repo.list_strm_index(source_key)], ["legacy-meta"],
        )
        with self.assertRaises(RuntimeError):
            strm_module._source_snapshot_directories(snapshot, source_id, {})

    def test_reachable_outside_history_is_allowed_but_unprovable_ownership_is_not(self):
        source_id = "current-source"
        source = GuangYaFile(source_id, "当前来源", True)
        inside = GuangYaFile("inside-video", "Current.mkv", False, parent_id=source_id)
        outside_dir = GuangYaFile("other-root", "其他目录", True, parent_id="0")
        outside_nested = GuangYaFile("outside-nested", "子目录", True, parent_id="other-root")
        retired = GuangYaFile("retired-video", "Retired.mkv", False, parent_id="outside-nested")
        reachable_snapshot = {
            item.file_id: item
            for item in (source, inside, outside_dir, outside_nested, retired)
        }
        source_key = f"guangya:{source_id}"
        self._record_history(source_key, retired.file_id)

        # 来源外但可沿目录链回到虚拟根的旧条目可安全退休，不进入当前来源图。
        directories = strm_module._source_snapshot_directories(
            reachable_snapshot, source_id, {},
        )
        self.assertEqual(set(directories), {source_id})
        self.assertEqual([item.file_id for item in directories[source_id]], [inside.file_id])

        invalid_cases = {
            "missing owner": {
                "legacy": GuangYaFile("legacy", "Old.mkv", False, parent_id="missing"),
            },
            "non-directory parent": {
                "owner-file": GuangYaFile("owner-file", "Not a folder", False),
                "legacy": GuangYaFile("legacy", "Old.mkv", False, parent_id="owner-file"),
            },
            "ancestry cycle": {
                "cycle-a": GuangYaFile("cycle-a", "A", True, parent_id="cycle-b"),
                "cycle-b": GuangYaFile("cycle-b", "B", True, parent_id="cycle-a"),
                "legacy": GuangYaFile("legacy", "Old.mkv", False, parent_id="cycle-a"),
            },
        }
        for label, malformed in invalid_cases.items():
            with self.subTest(label=label):
                with db.get_conn() as conn:
                    conn.execute("DELETE FROM strm_index")
                self._record_history(source_key, "legacy")
                snapshot = {source_id: source, **malformed}
                with self.assertRaises(RuntimeError):
                    strm_module._source_snapshot_directories(snapshot, source_id, {})


if __name__ == "__main__":
    unittest.main()
