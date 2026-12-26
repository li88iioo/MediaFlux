from __future__ import annotations

from tests.support import assert_present

from typing import cast
from app.clients.guangya import GuangYaClient

import hashlib
import json
import sqlite3
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import strm as strm_repo
from app.clients.guangya import GuangYaFile
from app.modules.organize import OrganizeRules
from app.modules.organize_tasks import OrganizeTaskManager
from app.modules.scheduler import STRMScheduler
from app.modules.strm import (
    STRM_SUBDIR,
    build_play_url,
    clean_invalid_strm,
    clean_retired_strm_sources,
    generate_strm,
    sync_strm,
)
from tests.support import IsolatedDatabaseTestCase, PagedDirectoryTestMixin, isolated_test_database


class _TreeClient(PagedDirectoryTestMixin):
    credentials_current = True
    logged_in = True

    def __init__(self, tree):
        self.tree = tree

    def list_dir(self, file_id):
        return self.tree.get(file_id, [])

    def file_info(self, file_id):
        for children in self.tree.values():
            for item in children:
                if str(item.file_id) == str(file_id):
                    return item
        return None

    def get_download_url(self, file_id):
        return f"https://storage.invalid/{file_id}"


def _process_metadata_once(worker, root: str, extensions: str = "jpg") -> bool:
    with patch(
        "app.modules.strm_metadata_worker.get_bool", return_value=True
    ), patch(
        "app.modules.strm_metadata_worker.get",
        side_effect=lambda key, default="": {
            "STRM_ROOT": root,
            "STRM_METADATA_EXTS": extensions,
        }.get(key, default),
    ):
        return worker._process_one()


class P2StrmOwnershipTests(IsolatedDatabaseTestCase):
    @staticmethod
    def _fingerprint(payload: bytes) -> str:
        return f"sha256:{hashlib.sha256(payload).hexdigest()}"

    def test_shared_path_cleanup_preserves_other_source_and_does_not_refresh(self) -> None:
        from app.modules import strm

        for mode in ("full", "incremental", "retired"):
            for metadata in (False, True):
                for active_file_id in ("shared", "other"):
                    with self.subTest(mode=mode, metadata=metadata, owner=active_file_id), \
                            isolated_test_database(), tempfile.TemporaryDirectory() as root:
                        prefix = "guangya-meta:" if metadata else "guangya:"
                        namespace = prefix + "old"
                        path = Path(root) / STRM_SUBDIR / ("shared.nfo" if metadata else "shared.strm")
                        path.parent.mkdir(parents=True)
                        payload = b"shared generated content"
                        path.write_bytes(payload)
                        for source, file_id in ((namespace, "shared"), (prefix + "active", active_file_id)):
                            strm_repo.upsert_strm_index(source, file_id, "etag", len(payload), path.name,
                                                       str(path), self._fingerprint(payload))
                        policy = strm_repo.StrmRefreshPolicy(media_root=str(path.parent), allow_emby=False)
                        if mode == "full":
                            result = clean_invalid_strm(root, source_key=namespace, valid_ids=set(),
                                                        clean_empty_dirs=False, refresh_policy=policy)
                            removed = result["removed_paths"]
                        elif mode == "retired":
                            db.enqueue_strm_retired_source("old", "old", root)
                            result = clean_retired_strm_sources({"active"}, clean_empty_dirs=False,
                                                               refresh_policy=policy)
                            removed = result["removed_paths"]
                        else:
                            result = strm.sync_strm_incremental("old", [{"source_id": "old", "file_id": "shared", "action": "remove",
                                "kind": "metadata" if metadata else "video"}], "http://play.invalid", root,
                                client=cast(GuangYaClient, _TreeClient({"old": []})), metadata_exts={"nfo"},
                                refresh_policy=policy)
                            self.assertFalse(result["fallback_required"], result)
                            removed = result.get("changed_strm_paths", [])
                        self.assertEqual(path.read_bytes(), payload)
                        self.assertEqual(result["cleaned"], 0)
                        self.assertEqual(result.get("metadata_cleaned", 0), 0)
                        self.assertEqual(removed, [])
                        self.assertEqual(strm_repo.list_strm_index(namespace), [])
                        self.assertEqual(len(strm_repo.list_strm_index(prefix + "active")), 1)
                        self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_cleanup_commit_failure_restores_file_and_index(self) -> None:
        from app.modules import strm

        for mode in ("full", "incremental", "retired"):
            for failure in ("index", "refresh"):
                with self.subTest(mode=mode, failure=failure), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                    path = Path(root) / STRM_SUBDIR / "Movie.strm"
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b"owned content")
                    strm_repo.upsert_strm_index("guangya:old", "video", "etag", 13, "Movie.mkv",
                                               str(path), strm._content_fingerprint(path))
                    before = dict(strm_repo.list_strm_index("guangya:old")[0])
                    policy = strm_repo.StrmRefreshPolicy(media_root=str(path.parent), allow_emby=False)
                    event = "DELETE ON strm_index" if failure == "index" else "INSERT ON strm_refresh_outbox"
                    with db.get_conn() as conn:
                        conn.execute(f"CREATE TRIGGER reject_cleanup BEFORE {event} BEGIN SELECT RAISE(FAIL, 'cleanup commit failed'); END")
                    if mode == "incremental":
                        result = strm.sync_strm_incremental("old", [{"source_id": "old", "file_id": "video",
                            "action": "remove", "kind": "video"}], "http://play.invalid", root,
                            client=cast(GuangYaClient, _TreeClient({"old": []})), refresh_policy=policy)
                        self.assertTrue(result["fallback_required"], result)
                        self.assertEqual(result["changed_strm_paths"], [])
                    else:
                        with self.assertRaises(sqlite3.DatabaseError):
                            if mode == "retired":
                                db.enqueue_strm_retired_source("old", "old", root)
                                clean_retired_strm_sources(set(), clean_empty_dirs=False, refresh_policy=policy)
                            else:
                                clean_invalid_strm(root, source_key="guangya:old", valid_ids=set(),
                                                   clean_empty_dirs=False, refresh_policy=policy)
                    self.assertEqual(path.read_bytes(), b"owned content")
                    row = dict(strm_repo.list_strm_index("guangya:old")[0])
                    self.assertEqual({key: row[key] for key in before if key != "created_at"},
                                     {key: value for key, value in before.items() if key != "created_at"})
                    self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_failed_rollback_keeps_backup_and_restores_other_files(self) -> None:
        from app.modules import strm

        with isolated_test_database(), tempfile.TemporaryDirectory() as root:
            base = Path(root) / STRM_SUBDIR
            base.mkdir()
            paths = [base / f"{index}.strm" for index in range(2)]
            for index, path in enumerate(paths):
                path.write_bytes(f"owned-{index}".encode())
                strm_repo.upsert_strm_index("guangya:old", str(index), "etag", 7, path.name,
                                           str(path), strm._content_fingerprint(path))
            with db.get_conn() as conn:
                conn.execute("CREATE TRIGGER reject_cleanup BEFORE DELETE ON strm_index "
                             "BEGIN SELECT RAISE(FAIL, 'cleanup commit failed'); END")
            restore = strm.move_entry_no_replace_at
            attempts = []

            def fail_first_restore(backup, target):
                attempts.append(target)
                if target == paths[0]:
                    raise PermissionError("first restore denied")
                return restore(backup, target)

            with patch.object(strm, "move_entry_no_replace_at", fail_first_restore), \
                    self.assertRaises(ExceptionGroup) as errors:
                clean_invalid_strm(root, source_key="guangya:old", valid_ids=set(), clean_empty_dirs=False)
            self.assertCountEqual(attempts, paths)
            self.assertIsInstance(errors.exception.exceptions[0], sqlite3.IntegrityError)
            self.assertIsInstance(errors.exception.exceptions[1], PermissionError)
            self.assertFalse(paths[0].exists())
            self.assertEqual(paths[1].read_bytes(), b"owned-1")
            backups = list(base.glob(".mediaflux-*.backup"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), b"owned-0")
            self.assertEqual(len(strm_repo.list_strm_index("guangya:old")), 2)
            self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_full_cleanup_queries_only_bounded_path_batches(self) -> None:
        with isolated_test_database(), tempfile.TemporaryDirectory() as root:
            base = Path(root) / STRM_SUBDIR
            base.mkdir()
            items = [{"file_id": str(index), "strm_path": str(base / f"{index}.strm")} for index in range(1201)]
            strm_repo.upsert_strm_index_batch("guangya:old", items)
            strm_repo.upsert_strm_index_batch("guangya:active", items)
            with patch.object(strm_repo, "list_strm_path_owners", wraps=strm_repo.list_strm_path_owners) as owners, \
                    patch.object(strm_repo, "delete_strm_index_ids", wraps=strm_repo.delete_strm_index_ids) as commits:
                result = clean_invalid_strm(root, source_key="guangya:old", valid_ids=set(), clean_empty_dirs=False)
            self.assertEqual(result["checked"], len(items))
            self.assertEqual(result["removed_paths"], [])
            self.assertEqual(strm_repo.list_strm_index("guangya:old"), [])
            self.assertEqual(len(strm_repo.list_strm_index("guangya:active")), len(items))
            self.assertLessEqual(owners.call_count, 3)
            self.assertLessEqual(commits.call_count, 3)
            with db.get_conn() as conn:
                plans = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN SELECT * FROM strm_index WHERE strm_path IN (?,?)",
                                                       (items[0]["strm_path"], items[-1]["strm_path"]))]
            self.assertTrue(any("idx_strm_index_path" in plan for plan in plans), plans)

    def test_shared_cleanup_matches_absolute_and_legacy_relative_paths(self) -> None:
        from app.modules import strm

        for mode in ("full", "incremental", "retired"):
            for relative_source in ("old", "active"):
                with self.subTest(mode=mode, relative=relative_source), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                    path = Path(root) / STRM_SUBDIR / "Shared.strm"
                    path.parent.mkdir(parents=True)
                    path.write_bytes(b"shared")
                    for source in ("old", "active"):
                        stored = str(path.relative_to(root)) if source == relative_source else str(path)
                        strm_repo.upsert_strm_index(f"guangya:{source}", "same-id", "etag", 6, "Shared.mkv",
                                                   stored, strm._content_fingerprint(path))
                    policy = strm_repo.StrmRefreshPolicy(media_root=str(path.parent), allow_emby=False)
                    if mode == "full":
                        result = clean_invalid_strm(root, source_key="guangya:old", valid_ids=set(),
                                                   clean_empty_dirs=False, refresh_policy=policy)
                        self.assertFalse(result["skipped"], result)
                    elif mode == "retired":
                        db.enqueue_strm_retired_source("old", "old", root)
                        result = clean_retired_strm_sources({"active"}, clean_empty_dirs=False, refresh_policy=policy)
                        self.assertEqual(result["blocked"], 0, result)
                    else:
                        result = strm.sync_strm_incremental("old", [{"source_id": "old", "file_id": "same-id",
                            "action": "remove", "kind": "video"}], "http://play.invalid", root,
                            client=cast(GuangYaClient, _TreeClient({"old": []})), refresh_policy=policy)
                        self.assertFalse(result["fallback_required"], result)
                    self.assertEqual(result["cleaned"], 0)
                    self.assertEqual(result.get("removed_paths", result.get("changed_strm_paths")), [])
                    self.assertEqual(path.read_bytes(), b"shared")
                    self.assertEqual(strm_repo.list_strm_index("guangya:old"), [])
                    self.assertEqual(len(strm_repo.list_strm_index("guangya:active")), 1)
                    self.assertEqual(strm_repo.list_strm_refresh_entries(), [])

    def test_shared_stale_path_across_batches_commits_only_processed_owners(self) -> None:
        for stop_after_batch in (False, True):
            with self.subTest(stop=stop_after_batch), isolated_test_database(), tempfile.TemporaryDirectory() as root:
                path = Path(root) / STRM_SUBDIR / "Shared.strm"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"owned")
                strm_repo.upsert_strm_index_batch("guangya:old", [
                    {"file_id": str(index), "strm_path": str(path), "content_fingerprint": self._fingerprint(b"owned")}
                    for index in range(503)])
                checks = 0

                def stopped():
                    nonlocal checks
                    checks += 1
                    return stop_after_batch and checks > 1

                policy = strm_repo.StrmRefreshPolicy(media_root=str(path.parent), allow_emby=False)
                result = clean_invalid_strm(root, source_key="guangya:old", valid_ids=set(), clean_empty_dirs=False,
                                           should_stop=stopped, refresh_policy=policy)
                if stop_after_batch:
                    self.assertTrue(result["stopped"])
                    self.assertEqual(result["cleaned"], 0)
                    self.assertEqual(result["removed_paths"], [])
                    self.assertEqual(path.read_bytes(), b"owned")
                    self.assertEqual(len(strm_repo.list_strm_index("guangya:old")), 3)
                    self.assertEqual(strm_repo.list_strm_refresh_entries(), [])
                    result = clean_invalid_strm(root, source_key="guangya:old", valid_ids=set(),
                                               clean_empty_dirs=False, refresh_policy=policy)
                self.assertEqual(result["cleaned"], 1)
                self.assertEqual(result["removed_paths"], [str(path)])
                self.assertFalse(path.exists())
                self.assertEqual(strm_repo.list_strm_index("guangya:old"), [])
                self.assertEqual(len(strm_repo.list_strm_refresh_entries()), 1)

    def test_retired_source_deletes_only_fingerprinted_owned_file(self) -> None:
        source_id = f"retired-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Movie.strm"
            target.parent.mkdir(parents=True)
            payload = b"http://localhost/playgy/file-1/etag/1/Movie.mkv"
            target.write_bytes(payload)
            strm_repo.upsert_strm_index(
                f"guangya:{source_id}", "file-1", "etag", 1, "Movie.mkv",
                str(target), self._fingerprint(payload),
            )
            db.enqueue_strm_retired_source(source_id, "旧来源", root)

            result = clean_retired_strm_sources(set())

            self.assertEqual(result["cleaned"], 1)
            self.assertFalse(target.exists())
            self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_id}"), [])
            self.assertFalse(any(row["source_id"] == source_id for row in db.list_strm_retired_sources()))

    def test_invalid_cleanup_reports_missing_managed_path_idempotently(self) -> None:
        source_id = f"missing-stale-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Series" / "Missing.strm"
            target.parent.mkdir(parents=True)
            strm_repo.upsert_strm_index(
                source_key, "missing-video", "etag", 1, "Missing.mkv",
                str(target), self._fingerprint(b"formerly-owned"),
            )

            first = clean_invalid_strm(
                root, source_key=source_key, valid_ids=set(), clean_empty_dirs=False,
            )
            second = clean_invalid_strm(
                root, source_key=source_key, valid_ids=set(), clean_empty_dirs=False,
            )

        self.assertEqual(first["cleaned"], 0)
        self.assertEqual(first["removed_paths"], [str(target)])
        self.assertEqual(second["cleaned"], 0)
        self.assertEqual(second["removed_paths"], [])
        self.assertEqual(strm_repo.list_strm_index(source_key), [])

    def test_invalid_cleanup_does_not_report_shared_active_or_external_path(self) -> None:
        source_id = f"shared-stale-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            shared = Path(root) / STRM_SUBDIR / "Series" / "Shared.strm"
            shared.parent.mkdir(parents=True)
            strm_repo.upsert_strm_index(
                source_key, "stale", "etag", 1, "Shared.mkv", str(shared), "",
            )
            strm_repo.upsert_strm_index(
                source_key, "active", "etag", 1, "Shared.mkv", str(shared), "",
            )
            active = clean_invalid_strm(
                root, source_key=source_key, valid_ids={"active"}, clean_empty_dirs=False,
            )
            self.assertEqual(active["removed_paths"], [])
            self.assertEqual(
                [row["file_id"] for row in strm_repo.list_strm_index(source_key)], ["active"],
            )

            external_key = f"guangya:{source_id}-external"
            external = Path(outside) / "Outside.strm"
            external.parent.mkdir(parents=True, exist_ok=True)
            strm_repo.upsert_strm_index(
                external_key, "outside", "etag", 1, "Outside.mkv", str(external), "",
            )
            blocked = clean_invalid_strm(
                root, source_key=external_key, valid_ids=set(), clean_empty_dirs=False,
            )

        self.assertTrue(blocked["skipped"])
        self.assertEqual(blocked["removed_paths"], [])
        self.assertEqual(len(strm_repo.list_strm_index(external_key)), 1)

    def test_retired_source_reports_missing_managed_path_idempotently(self) -> None:
        source_id = f"retired-missing-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Series" / "Missing.strm"
            target.parent.mkdir(parents=True)
            strm_repo.upsert_strm_index(
                source_key, "missing-video", "etag", 1, "Missing.mkv",
                str(target), self._fingerprint(b"formerly-owned"),
            )
            db.enqueue_strm_retired_source(source_id, "缺失文件来源", root)

            first = clean_retired_strm_sources(set(), clean_empty_dirs=False)
            second = clean_retired_strm_sources(set(), clean_empty_dirs=False)

        self.assertEqual(first["cleaned"], 0)
        self.assertGreaterEqual(first["index_cleaned"], 1)
        self.assertEqual(first["removed_paths"], [str(target.resolve())])
        self.assertEqual(second["removed_paths"], [])
        self.assertEqual(strm_repo.list_strm_index(source_key), [])
        self.assertFalse(any(
            row["source_id"] == source_id for row in db.list_strm_retired_sources()
        ))

    def test_retired_source_does_not_report_missing_shared_or_external_path(self) -> None:
        retired_id = f"retired-shared-{uuid.uuid4().hex}"
        active_id = f"active-shared-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            shared = Path(root) / STRM_SUBDIR / "Shared.strm"
            shared.parent.mkdir(parents=True)
            strm_repo.upsert_strm_index(
                f"guangya:{retired_id}", "retired-file", "etag", 1,
                "Shared.mkv", str(shared), "",
            )
            strm_repo.upsert_strm_index(
                f"guangya:{active_id}", "active-file", "etag", 1,
                "Shared.mkv", str(shared), "",
            )
            db.enqueue_strm_retired_source(retired_id, "共享路径来源", root)
            shared_result = clean_retired_strm_sources(
                {active_id}, clean_empty_dirs=False,
            )

            external_id = f"retired-external-{uuid.uuid4().hex}"
            external = Path(outside) / "Outside.strm"
            strm_repo.upsert_strm_index(
                f"guangya:{external_id}", "external-file", "etag", 1,
                "Outside.mkv", str(external), "",
            )
            db.enqueue_strm_retired_source(external_id, "越界来源", root)
            external_result = clean_retired_strm_sources(set(), clean_empty_dirs=False)

        self.assertEqual(shared_result["removed_paths"], [])
        self.assertEqual(strm_repo.list_strm_index(f"guangya:{active_id}")[0]["file_id"], "active-file")
        self.assertEqual(external_result["removed_paths"], [])
        self.assertEqual(external_result["blocked"], 1)
        self.assertEqual(len(strm_repo.list_strm_index(f"guangya:{external_id}")), 1)
        strm_repo.delete_strm_index_ids(f"guangya:{external_id}", ["external-file"])
        db.delete_strm_retired_source(external_id)

    def test_retired_source_preserves_locally_modified_metadata(self) -> None:
        source_id = f"retired-meta-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "poster.jpg"
            target.parent.mkdir(parents=True)
            original = b"mediaflux-owned"
            target.write_bytes(b"user-modified!")
            strm_repo.upsert_strm_index(
                f"guangya-meta:{source_id}", "poster-1", "etag", len(original),
                "poster.jpg", str(target), self._fingerprint(original),
            )
            db.enqueue_strm_retired_source(source_id, "旧元数据来源", root)

            result = clean_retired_strm_sources(set())

            self.assertEqual(result["cleaned"], 0)
            self.assertEqual(result["blocked"], 1)
            self.assertTrue(target.exists())
            self.assertEqual(len(strm_repo.list_strm_index(f"guangya-meta:{source_id}")), 1)
            self.assertTrue(any(row["source_id"] == source_id for row in db.list_strm_retired_sources()))
            strm_repo.delete_strm_index_ids(f"guangya-meta:{source_id}", ["poster-1"])
            db.delete_strm_retired_source(source_id)

    def test_sync_repairs_locally_modified_indexed_strm(self) -> None:
        source_id = f"modified-{uuid.uuid4().hex}"
        video = GuangYaFile("video-1", "Movie.mkv", False, 1024, "etag-1", source_id)
        source_key = f"guangya:{source_id}"
        with tempfile.TemporaryDirectory() as root:
            first = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [video]})),
            )
            target = next((Path(root) / STRM_SUBDIR).rglob("*.strm"))
            target.write_text("broken-address", encoding="utf-8")

            second = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [video]})),
            )
            row = strm_repo.list_strm_index(source_key)[0]
            expected = build_play_url(
                "http://localhost:1258", video.file_id, video.etag,
                video.size, video.name,
            )

            self.assertEqual(first["generated"], 1)
            self.assertEqual(second["generated"], 1)
            self.assertEqual(second["updated"], 1)
            self.assertEqual(second["failed"], 0)
            self.assertEqual(target.read_text(encoding="utf-8"), expected)
            self.assertEqual(row["etag"], "etag-1")
            self.assertEqual(row["content_fingerprint"], self._fingerprint(expected.encode()))

    def test_sync_preserves_unknown_same_name_strm_without_index(self) -> None:
        source_id = f"unknown-{uuid.uuid4().hex}"
        video = GuangYaFile("video-1", "Movie.mkv", False, 1024, "etag-1", source_id)
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Movie.strm"
            target.parent.mkdir(parents=True)
            target.write_text("user-owned", encoding="utf-8")

            stats = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [video]})),
            )

            self.assertEqual(stats["generated"], 0)
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "user-owned")
            self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_id}"), [])

    def test_full_sync_preserves_unindexed_tgto_strm_and_local_sidecars(self) -> None:
        source_id = f"tgto-{uuid.uuid4().hex}"
        video = GuangYaFile("video-1", "Movie.mkv", False, 1024, "etag-1", source_id)
        with tempfile.TemporaryDirectory() as root:
            target_dir = Path(root) / STRM_SUBDIR
            target_dir.mkdir(parents=True)
            strm_target = target_dir / "Movie.strm"
            nfo_target = target_dir / "Movie.nfo"
            poster_target = target_dir / "poster.jpg"
            strm_target.write_text("https://tgto.invalid/play/video-1", encoding="utf-8")
            nfo_target.write_text("<movie><title>Movie</title></movie>", encoding="utf-8")
            poster_target.write_bytes(b"tgto-poster")

            stats = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [video]})),
                metadata_exts={"nfo", "jpg"},
            )

            self.assertEqual(stats["generated"], 0)
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(
                strm_target.read_text(encoding="utf-8"),
                "https://tgto.invalid/play/video-1",
            )
            self.assertEqual(
                nfo_target.read_text(encoding="utf-8"),
                "<movie><title>Movie</title></movie>",
            )
            self.assertEqual(poster_target.read_bytes(), b"tgto-poster")
            self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_id}"), [])
            self.assertEqual(strm_repo.list_strm_index(f"guangya-meta:{source_id}"), [])

    def test_incremental_rename_preserves_modified_old_path_and_index(self) -> None:
        from app.modules.strm import sync_strm_incremental

        source_id = f"rename-modified-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        original = GuangYaFile("video-1", "Old.mkv", False, 100, "etag-1", "parent")
        renamed = GuangYaFile("video-1", "New.mkv", False, 100, "etag-2", "parent")

        class _IncrementalClient:
            def file_info(self, file_id):
                return renamed if file_id == renamed.file_id else None

        with tempfile.TemporaryDirectory() as root:
            old_path = generate_strm(original, "电影/Test", "http://localhost:1258", root)
            strm_repo.upsert_strm_index(
                source_key, original.file_id, original.etag, original.size, original.name,
                str(old_path), self._fingerprint(old_path.read_bytes()),
            )
            old_path.write_text("user-owned", encoding="utf-8")
            stats = sync_strm_incremental(
                source_id, [{
                    "source_id": source_id, "kind": "video", "action": "upsert",
                    "file_id": renamed.file_id, "rel_dir": "电影/Test",
                    "name": renamed.name, "etag": renamed.etag, "size": renamed.size,
                    "parent_id": renamed.parent_id,
                }], "http://localhost:1258", root, client=cast(GuangYaClient, _IncrementalClient()),
            )
            rows = strm_repo.list_strm_index(source_key)
            new_paths = list((Path(root) / STRM_SUBDIR).rglob("New.strm"))

            self.assertTrue(stats["fallback_required"])
            self.assertEqual(old_path.read_text(encoding="utf-8"), "user-owned")
            self.assertEqual(new_paths, [])
            self.assertEqual(rows[0]["strm_path"], str(old_path))

    def test_invalid_cleanup_preserves_modified_file_and_index(self) -> None:
        source_id = f"cleanup-modified-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "stale.strm"
            target.parent.mkdir(parents=True)
            original = b"mediaflux-owned"
            target.write_bytes(original)
            strm_repo.upsert_strm_index(
                source_key, "stale", "etag", len(original), "stale.mkv",
                str(target), self._fingerprint(original),
            )
            target.write_bytes(b"user-owned")

            result = clean_invalid_strm(root, source_key=source_key, valid_ids=set())

            self.assertTrue(result["skipped"])
            self.assertEqual(result["ownership_blocked"], 1)
            self.assertTrue(target.exists())
            self.assertEqual(len(strm_repo.list_strm_index(source_key)), 1)

    def test_full_metadata_sync_preserves_locally_modified_target(self) -> None:
        source_id = f"metadata-modified-{uuid.uuid4().hex}"
        source_key = f"guangya-meta:{source_id}"
        metadata = GuangYaFile("poster", "poster.jpg", False, 8, "etag-2", source_id)
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "poster.jpg"
            target.parent.mkdir(parents=True)
            original = b"original"
            target.write_bytes(original)
            strm_repo.upsert_strm_index(
                source_key, metadata.file_id, "etag-1", len(original), metadata.name,
                str(target), self._fingerprint(original),
            )
            target.write_bytes(b"modified")

            stats = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [metadata]})), metadata_exts={"jpg"},
            )
            row = strm_repo.list_strm_index(source_key)[0]

            self.assertEqual(stats["metadata_generated"], 0)
            self.assertEqual(stats["metadata_failed"], 1)
            self.assertEqual(target.read_bytes(), b"modified")
            self.assertEqual(row["etag"], "etag-1")

    def test_sync_cancellation_stops_before_generation_and_cleanup(self) -> None:
        source_id = f"cancel-{uuid.uuid4().hex}"
        video = GuangYaFile("video-1", "Movie.mkv", False, 1024, "etag", source_id)
        with tempfile.TemporaryDirectory() as root, patch(
            "app.modules.strm.clean_invalid_strm"
        ) as cleanup:
            stats = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [video]})),
                should_stop=lambda: True,
            )

        self.assertTrue(stats["stopped"])
        self.assertEqual(stats["stop_stage"], "scan")
        self.assertEqual(stats["generated"], 0)
        cleanup.assert_not_called()
        self.assertEqual(strm_repo.list_strm_index(f"guangya:{source_id}"), [])


class P2SchedulerCancellationTests(IsolatedDatabaseTestCase):
    def test_stopped_source_skips_refresh_and_persists_skipped_run(self) -> None:
        scheduler = STRMScheduler()
        scheduler._run_lock.acquire()
        source = {"id": "source", "name": "来源", "rel_prefix": ""}
        stopped_stats = {
            "total": 1, "generated": 0, "skipped": 0, "failed": 0,
            "metadata_total": 0, "metadata_generated": 0,
            "metadata_skipped": 0, "metadata_failed": 0,
            "metadata_cleaned": 0, "cleaned": 0, "clean_skipped": True,
            "empty_dirs_cleaned": 0, "directories": 1,
            "scan_elapsed_seconds": 0.01, "metadata_elapsed_seconds": 0.0,
            "error_samples": [], "changes": [], "omitted_count": 0,
            "stopped": True, "stop_stage": "generate",
        }
        with patch.object(scheduler, "validate_config", return_value=""), patch.object(
            scheduler, "_source_dirs", return_value=[source]
        ), patch("app.modules.scheduler.clean_retired_strm_sources", return_value={}), patch(
            "app.modules.scheduler.sync_strm", return_value=stopped_stats
        ), patch.object(scheduler, "_refresh_media_servers") as refresh, patch(
            "app.modules.scheduler.get", side_effect=lambda key, default="": {
                "GY_STRM_BASE_URL": "http://localhost:1258",
                "STRM_ROOT": "/tmp/strm-root",
            }.get(key, default)
        ):
            result = scheduler._execute_locked("manual", db.add_task_run("strm_sync", "manual"))

        self.assertTrue(result["ok"])
        self.assertTrue(result["stopped"])
        refresh.assert_not_called()
        get_last_task_run_result = db.get_last_task_run("strm_sync")
        assert get_last_task_run_result is not None
        self.assertEqual(get_last_task_run_result["status"], "skipped")

class P2RecoveryAndRaceTests(IsolatedDatabaseTestCase):
    def test_organize_request_is_marked_running_before_worker_start(self) -> None:
        manager = OrganizeTaskManager()
        observed = {"started": False}

        class Thread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                observed["started"] = True
                assert any(
                    call.args[0] == 42
                    and call.kwargs.get("organize_status") == "running"
                    and call.kwargs.get("strm_status") == "pending"
                    for call in update.call_args_list
                )

        with patch.object(manager._lock, "acquire", return_value=True), patch.object(
            manager._lock, "release"
        ), patch("app.modules.organize_tasks.Organizer"), patch(
            "app.modules.organize_tasks.db.add_task_run", return_value=77
        ), patch(
            "app.repositories.download_requests.update_claimed_download_organize"
        ) as update, patch(
            "app.modules.organize_tasks.threading.Thread", Thread
        ):
            result = manager.start(
                [{"id": "source", "name": "来源"}],
                OrganizeRules(target_dir_id="target"),
                trigger_type="download",
                download_request_ids=[42],
            )

        self.assertTrue(result["ok"])
        self.assertEqual(result["run_id"], 77)
        self.assertTrue(observed["started"])

    def test_queued_strm_request_is_persisted_before_waiter_start(self) -> None:
        scheduler = STRMScheduler()
        observed = {"started": False}
        request_id, _ = download_requests_repo.create_download_request(
            f"strm-before-waiter-{uuid.uuid4().hex}", "http", title="排队测试",
        )

        class Thread:
            def __init__(self, *args, **kwargs):
                pass

            def is_alive(self):
                return False

            def start(self):
                observed["started"] = True
                # 检查真实SQLite提交，而不是绑定旧的无围栏更新函数。
                get_download_request_result = download_requests_repo.get_download_request(request_id)
                assert get_download_request_result is not None
                assert get_download_request_result["strm_status"] == "queued"

        with patch("app.modules.scheduler.threading.Thread", Thread):
            result = scheduler._queue_organize_trigger({"download_request_ids": [request_id]})

        self.assertTrue(result["ok"])
        self.assertTrue(result["queued"])
        self.assertTrue(observed["started"])

    def test_init_db_marks_interrupted_pipeline_states_for_review(self) -> None:
        request_id, _ = download_requests_repo.create_download_request(
            f"recovery-{uuid.uuid4().hex}", "http", title="恢复测试"
        )
        download_requests_repo.update_download_request(
            request_id, organize_started=1, organize_status="running",
            strm_status="queued",
        )
        organize_run = db.add_task_run("guangya_organize", "download")
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE task_runs SET result=? WHERE id=?",
                (
                    json.dumps({
                        "task_id": "legacy-task",
                        "current_source": "待整理/动漫",
                        "stats": {"total": 4, "moved": 3},
                        "source_results": [{"id": "root"}],
                    }, ensure_ascii=False),
                    organize_run,
                ),
            )
        strm_run = db.add_task_run("strm_sync", "organize")

        db.init_db()

        row = download_requests_repo.get_download_request(request_id)
        assert row is not None
        self.assertEqual(row["organize_started"], -1)
        self.assertEqual(row["organize_status"], "failed")
        self.assertEqual(row["strm_status"], "failed")
        with db.get_conn() as conn:
            organize_row = conn.execute(
                "SELECT status,result,error FROM task_runs WHERE id=?", (organize_run,)
            ).fetchone()
            self.assertEqual(organize_row["status"], "failed")
            organize_result = json.loads(organize_row["result"])
            self.assertEqual(organize_result["schema_version"], 1)
            self.assertEqual(organize_result["status"], "failed")
            self.assertEqual(organize_result["task_id"], "legacy-task")
            self.assertEqual(organize_result["current_source"], "待整理/动漫")
            self.assertEqual(organize_result["counters"]["moved"], 3)
            self.assertEqual(organize_result["sources"], [{"id": "root"}])
            self.assertEqual(organize_result["error"], organize_row["error"])
            self.assertEqual(
                conn.execute("SELECT status FROM task_runs WHERE id=?", (strm_run,)).fetchone()[0],
                "failed",
            )

    def test_pending_strm_requests_are_closed_when_scheduler_stops(self) -> None:
        scheduler = STRMScheduler()
        request_ids = [download_requests_repo.create_download_request(
            f"strm-stop-{uuid.uuid4().hex}", "http", title="关停测试",
        )[0] for _ in range(2)]
        scheduler._pending_organize_options = {"download_request_ids": request_ids}
        scheduler._stop_event.set()
        scheduler._wait_and_run_pending_organize()

        self.assertEqual(
            [assert_present(download_requests_repo.get_download_request(request_id))["strm_status"] for request_id in request_ids],
            ["stopped", "stopped"],
        )

    def test_legacy_unfingerprinted_strm_is_fail_closed_on_retirement(self) -> None:
        source_id = f"legacy-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Legacy.strm"
            target.parent.mkdir(parents=True)
            target.write_text(
                "http://localhost/playgy/file-legacy/etag/1/Legacy.mkv",
                encoding="utf-8",
            )
            strm_repo.upsert_strm_index(
                f"guangya:{source_id}", "file-legacy", "etag", 1,
                "Legacy.mkv", str(target), "",
            )
            db.enqueue_strm_retired_source(source_id, "历史来源", root)

            result = clean_retired_strm_sources(set())

            self.assertEqual(result["cleaned"], 0)
            self.assertEqual(result["blocked"], 1)
            self.assertTrue(target.exists())

    def test_retirement_checks_stop_between_owned_files(self) -> None:
        source_id = f"stop-retire-{uuid.uuid4().hex}"
        with tempfile.TemporaryDirectory() as root:
            base = Path(root) / STRM_SUBDIR
            base.mkdir(parents=True)
            for index in range(2):
                payload = f"owned-{index}".encode()
                target = base / f"{index}.jpg"
                target.write_bytes(payload)
                strm_repo.upsert_strm_index(
                    f"guangya-meta:{source_id}", f"file-{index}", "etag",
                    len(payload), target.name, str(target),
                    f"sha256:{hashlib.sha256(payload).hexdigest()}",
                )
            db.enqueue_strm_retired_source(source_id, "待停止来源", root)
            checks = 0

            def should_stop() -> bool:
                nonlocal checks
                checks += 1
                return checks >= 3

            result = clean_retired_strm_sources(set(), should_stop=should_stop)

            self.assertTrue(result["stopped"])
            self.assertTrue(any(path.is_file() for path in base.iterdir()))
            self.assertTrue(any(row["source_id"] == source_id for row in db.list_strm_retired_sources()))

class P2MetadataCancellationTests(IsolatedDatabaseTestCase):
    def test_metadata_cancellation_restores_previous_file_without_failure_ledger(self) -> None:
        from app.modules.strm_metadata_worker import STRMMetadataWorker

        source_id = f"meta-cancel-{uuid.uuid4().hex}"
        remote = GuangYaFile("poster-1", "poster.jpg", False, 7, "new-etag", source_id)

        class Client(_TreeClient):
            pass

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size):
                yield b"new"
                worker._stop_event.set()
                yield b"data"

        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "poster.jpg"
            target.parent.mkdir(parents=True)
            old_payload = b"old-poster"
            target.write_bytes(old_payload)
            strm_repo.upsert_strm_index(
                f"guangya-meta:{source_id}", remote.file_id, "old-etag",
                len(old_payload), remote.name, str(target),
                f"sha256:{hashlib.sha256(old_payload).hexdigest()}",
            )
            client = Client({source_id: [remote]})
            stats = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, client), metadata_exts={"jpg"},
            )
            worker = STRMMetadataWorker()
            worker._client = cast(GuangYaClient, client)
            with patch("app.modules.strm.requests.get", return_value=Response()):
                worked = _process_metadata_once(worker, root)

            self.assertFalse(worked)
            self.assertEqual(stats["metadata_queued"], 1)
            self.assertEqual(stats["metadata_failed"], 0)
            self.assertEqual(target.read_bytes(), old_payload)
            row = strm_repo.list_strm_index(f"guangya-meta:{source_id}")[0]
            self.assertEqual(row["etag"], "old-etag")
            self.assertEqual(db.list_strm_failures(status="open"), [])
            self.assertEqual(
                strm_repo.list_strm_metadata_queue()[0]["status"], "retry_wait"
            )


class P2OwnershipRaceRegressionTests(IsolatedDatabaseTestCase):
    @staticmethod
    def _fingerprint(payload: bytes) -> str:
        return f"sha256:{hashlib.sha256(payload).hexdigest()}"

    def test_video_changed_after_backup_is_not_overwritten_or_restored(self) -> None:
        import app.modules.strm as strm_module

        source_id = f"video-race-{uuid.uuid4().hex}"
        original = GuangYaFile("video-1", "Movie.mkv", False, 100, "etag-1", source_id)
        changed = GuangYaFile("video-1", "Movie.mkv", False, 200, "etag-2", source_id)
        source_key = f"guangya:{source_id}"
        with tempfile.TemporaryDirectory() as root:
            sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [original]})),
            )
            target = next((Path(root) / STRM_SUBDIR).rglob("*.strm"))
            original_copy = strm_module._copy_backup
            changed_once = {"done": False}

            def copy_then_modify(path):
                backup = original_copy(path)
                if Path(path) == target and not changed_once["done"]:
                    target.write_text("user-during-sync", encoding="utf-8")
                    changed_once["done"] = True
                return backup

            with patch("app.modules.strm._copy_backup", side_effect=copy_then_modify):
                stats = sync_strm(
                    source_id, "http://localhost:1258", root,
                    client=cast(GuangYaClient, _TreeClient({source_id: [changed]})),
                )

            self.assertEqual(stats["generated"], 0)
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "user-during-sync")
            row = strm_repo.list_strm_index(source_key)[0]
            self.assertEqual(row["etag"], "etag-1")

    def test_external_write_after_install_is_not_overwritten_by_rollback(self) -> None:

        source_id = f"rollback-race-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        original = GuangYaFile("video-1", "Movie.mkv", False, 100, "etag-1", source_id)
        changed = GuangYaFile("video-1", "Movie.mkv", False, 200, "etag-2", source_id)
        with tempfile.TemporaryDirectory() as root:
            sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, _TreeClient({source_id: [original]})),
            )
            target = next((Path(root) / STRM_SUBDIR).rglob("*.strm"))
            def fail_after_external_write(*args, **kwargs):
                target.write_text("user-after-install", encoding="utf-8")
                raise RuntimeError("index unavailable")

            with patch(
                "app.repositories.strm.upsert_strm_index",
                side_effect=fail_after_external_write,
            ):
                stats = sync_strm(
                    source_id, "http://localhost:1258", root,
                    client=cast(GuangYaClient, _TreeClient({source_id: [changed]})),
                )

            self.assertEqual(stats["generated"], 0)
            self.assertEqual(stats["failed"], 1)
            self.assertEqual(target.read_text(encoding="utf-8"), "user-after-install")
            row = strm_repo.list_strm_index(source_key)[0]
            self.assertEqual(row["etag"], "etag-1")

    def test_full_metadata_changed_after_backup_is_not_overwritten_by_rollback(self) -> None:
        import app.modules.strm as strm_module
        from app.modules.strm_metadata_worker import STRMMetadataWorker

        source_id = f"meta-race-{uuid.uuid4().hex}"
        source_key = f"guangya-meta:{source_id}"
        remote = GuangYaFile("poster", "poster.jpg", False, len(b"new-poster"), "etag-2", source_id)

        class Client(_TreeClient):
            def get_download_url(self, file_id):
                return "https://storage.invalid/poster"

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size):
                yield b"new-poster"

        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "poster.jpg"
            target.parent.mkdir(parents=True)
            original = b"old-poster"
            target.write_bytes(original)
            strm_repo.upsert_strm_index(
                source_key, remote.file_id, "etag-1", len(original), remote.name,
                str(target), self._fingerprint(original),
            )
            publish = strm_module.move_entry_no_replace_at
            changed_once = {"done": False}

            def save_before_install(source, destination):
                if destination == target and source.suffix == ".part":
                    # 原文件已移到事务备份。模拟编辑器在发布和补偿前抢先保存。
                    self.assertFalse(target.exists())
                    self.assertEqual(source.read_bytes(), b"new-poster")
                    target.write_bytes(b"user-during-download")
                    changed_once["done"] = True
                return publish(source, destination)

            client = Client({source_id: [remote]})
            stats = sync_strm(
                source_id, "http://localhost:1258", root,
                client=cast(GuangYaClient, client), metadata_exts={"jpg"},
            )
            worker = STRMMetadataWorker()
            worker._client = cast(GuangYaClient, client)
            with patch(
                "app.modules.strm.move_entry_no_replace_at", side_effect=save_before_install
            ), patch("app.modules.strm.requests.get", return_value=Response()):
                worked = _process_metadata_once(worker, root)

            self.assertTrue(worked)
            self.assertTrue(changed_once["done"], "必须实际进入安装期外部改写窗口")
            self.assertEqual(stats["metadata_generated"], 0)
            self.assertEqual(stats["metadata_queued"], 1)
            self.assertEqual(stats["metadata_failed"], 0)
            self.assertEqual(target.read_bytes(), b"user-during-download")
            self.assertEqual([p.read_bytes() for p in target.parent.glob(".mediaflux-*.backup")], [original])
            self.assertFalse(list(target.parent.glob(".mediaflux-*.part")))
            row = strm_repo.list_strm_index(source_key)[0]
            self.assertEqual(row["etag"], "etag-1")
            self.assertEqual(row["content_fingerprint"], self._fingerprint(original))
            self.assertEqual(
                strm_repo.list_strm_metadata_queue()[0]["status"], "retry_wait"
            )
            failures = db.list_strm_failures(
                status="open", source_id=source_id, action="metadata"
            )
            self.assertEqual(len(failures), 1)

    def test_invalid_cleanup_rechecks_ownership_immediately_before_delete(self) -> None:
        source_id = f"cleanup-race-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "stale.strm"
            target.parent.mkdir(parents=True)
            owned = b"mediaflux-owned"
            target.write_bytes(owned)
            strm_repo.upsert_strm_index(
                source_key, "stale", "etag", len(owned), "stale.mkv",
                str(target), self._fingerprint(owned),
            )
            replace = Path.replace
            checks = {"count": 0}

            def modify_before_final_check(path, destination):
                if path == target and destination.suffix == ".backup":
                    checks["count"] += 1
                    path.write_bytes(b"user-before-delete")
                return replace(path, destination)

            with patch.object(Path, "replace", modify_before_final_check):
                result = clean_invalid_strm(
                    root, source_key=source_key, valid_ids=set()
                )

            self.assertEqual(checks["count"], 1)
            self.assertTrue(result["skipped"])
            self.assertEqual(result["blocked_paths"], [str(target)])
            self.assertEqual(result["removed_paths"], [])
            self.assertEqual(target.read_bytes(), b"user-before-delete")
            self.assertEqual(len(strm_repo.list_strm_index(source_key)), 1)
