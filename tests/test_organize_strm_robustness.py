from __future__ import annotations

from threading import Thread

from typing import cast
from app.clients.guangya import GuangYaClient
from starlette.requests import Request
from app.modules.scraper import TMDBScraper

import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import unittest.mock
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import database as db
from app.repositories import strm as strm_repo
from app.clients.guangya import GuangYaFile
from app.modules.directory_scrape_errors import DirectoryScrapeStateError
from app.modules.guangya_compensation import (
    GuangYaCompensationError,
    restore_guangya_file,
)
from app.modules.organize import (
    OrganizeContext, OrganizePlan, OrganizePlanningResult, OrganizeRules, Organizer,
)
from app.modules.organize_execution import execute_organize_plans
from app.modules.scraper import MatchResult
from app.modules.strm import STRM_SUBDIR, sync_strm
from app.modules.strm_notifications import append_change, relative_change
from app.routes import proxy as proxy_routes
from app.routes.proxy import play_gy
from tests.support import IsolatedDatabaseTestCase
from tests.support import PagedDirectoryTestMixin


class _TreeClient(PagedDirectoryTestMixin):
    credentials_current = True
    logged_in = True

    def __init__(self, tree: dict[str, list[GuangYaFile]]) -> None:
        self.tree = tree

    def list_dir(self, file_id: str) -> list[GuangYaFile]:
        return self.tree.get(file_id, [])


class _MetadataClient(_TreeClient):
    def file_info(self, file_id: str) -> GuangYaFile | None:
        return next(
            (
                item
                for values in self.tree.values()
                for item in values
                if item.file_id == file_id
            ),
            None,
        )

    def get_download_url(self, file_id: str) -> str:
        return f"https://storage.invalid/{file_id}?signature=secret"


class _Response:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self) -> None:
        return None

    def iter_content(self, chunk_size: int):
        yield self.payload


class OrganizeRobustnessTests(IsolatedDatabaseTestCase):
    def test_archive_target_inside_source_is_rejected(self) -> None:
        source = GuangYaFile("source", "来源", True, parent_id="0")
        child = GuangYaFile("child", "归档", True, parent_id="source")
        client = type(
            "Client",
            (),
            {"file_info": lambda _self, file_id: {"source": source, "child": child}.get(file_id)},
        )()
        organizer = Organizer(client=client, scraper=cast(TMDBScraper, object()))

        with self.assertRaisesRegex(DirectoryScrapeStateError, "归档目标位于来源目录内"):
            organizer._validate_target_outside_source("source", "child")

    def test_companion_is_rolled_back_when_rename_fails_after_move(self) -> None:
        from dataclasses import replace

        operations: list[tuple] = []
        companion = GuangYaFile("sub", "Movie.nfo", False, 10, "sub-etag", "source-id")

        # 真实可变快照：既验证发起了回源请求，也验证文件最后确实回到原名/原目录。
        remote = {
            "video": GuangYaFile("video", "Movie.mkv", False, 100, "video-etag", "source-id"),
            "sub": replace(companion),
        }

        class Client:
            def file_info(self, file_id: str):
                item = remote.get(file_id)
                return replace(item) if item is not None else None

            def list_dir(self, file_id: str):
                return [replace(item) for item in remote.values() if item.parent_id == file_id]

            def move(self, file_ids: list[str], target_id: str):
                operations.append(("move", tuple(file_ids), target_id))
                for file_id in file_ids:
                    remote[file_id].parent_id = target_id
                return True

            def rename(self, file_id: str, name: str):
                operations.append(("rename", file_id, name))
                if file_id == "sub":
                    raise RuntimeError("companion rename failed")
                remote[file_id].name = name
                return True

        plan = OrganizePlan(
            file_id="video",
            original_name="Movie.mkv",
            original_path="source",
            original_parent_id="source-id",
            size=100,
            etag="video-etag",
            match=MatchResult(
                tmdb_id="1", title="Movie", year="2026", media_type="movie"
            ),
            main_category="电影",
            new_name="Movie.2026.mkv",
            target_path="电影/Movie (2026) {tmdb-1}",
        )
        stats = {
            "moved": 0,
            "renamed": 0,
            "rename_failed": 0,
            "metadata_moved": 0,
            "stopped": 0,
            "skipped": 0,
            "conflict": 0,
            "failed": 0,
            "subtitle_moved": 0,
            "subtitle_skipped": 0,
            "subtitle_reasons": [],
            "skip_reasons": [],
        }
        organizer = Organizer(client=cast(GuangYaClient, Client()), scraper=cast(TMDBScraper, object()))

        with patch.object(organizer, "_ensure_dir_chain", return_value="target-id"), patch(
            "app.modules.organize.add_organize_log", return_value=1
        ), patch("app.modules.organize.add_organize_log_items"):
            execute_organize_plans(organizer,
                [plan],
                OrganizeRules(target_dir_id="archive", rename_enabled=True),
                stats,
                {"source": [companion]},
                None,
                source_dir_id="source-id",
            )

        self.assertIn(("move", ("sub",), "target-id"), operations)
        self.assertIn(("move", ("sub",), "source-id"), operations)
        self.assertIn(("move", ("video",), "source-id"), operations)
        self.assertEqual(stats["renamed"], 0)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual((remote["video"].parent_id, remote["video"].name), ("source-id", "Movie.mkv"))
        self.assertEqual((remote["sub"].parent_id, remote["sub"].name), ("source-id", "Movie.nfo"))

    def test_successful_move_emits_trusted_strm_change_manifest(self) -> None:
        class Client:
            @staticmethod
            def file_info(_file_id: str):
                return GuangYaFile(
                    "video", "Movie.mkv", False, 100, "video-etag", "source-id"
                )

            @staticmethod
            def list_dir(_file_id: str):
                return []

            @staticmethod
            def move(_file_ids: list[str], _target_id: str):
                return True

            @staticmethod
            def rename(_file_id: str, _name: str):
                return True

        plan = OrganizePlan(
            file_id="video", original_name="Movie.mkv", original_path="incoming",
            original_parent_id="source-id", size=100, etag="video-etag",
            match=MatchResult(tmdb_id="1", title="Movie", year="2026", media_type="movie"),
            main_category="电影", new_name="Movie.2026.mkv",
            target_path="电影/Movie (2026) {tmdb-1}",
            media_probe_pending=True,
        )
        stats = {
            "moved": 0, "renamed": 0, "rename_failed": 0,
            "metadata_moved": 0, "stopped": 0, "skipped": 0,
            "conflict": 0, "failed": 0, "subtitle_moved": 0,
            "subtitle_skipped": 0, "subtitle_reasons": [], "skip_reasons": [],
            "scan_errors": [], "strm_changes": [], "strm_force_full": False,
        }
        organizer = Organizer(client=cast(GuangYaClient, Client()), scraper=cast(TMDBScraper, object()))
        probe_worker = unittest.mock.Mock()
        from app.modules.organize_probe_notifications import build_notification_context

        notification_context = build_notification_context(task_id="web-batch", chat_id="private-chat")
        with patch.object(organizer, "_ensure_dir_chain", return_value="target-id"), patch.object(
            organizer, "_resolve_variant_conflict", return_value=(None, "none", "")
        ), patch.object(organizer, "_write_organize_audit", return_value=1), patch(
            "app.repositories.organize_probe.enqueue_organize_probe_completion",
            return_value=9,
        ) as enqueue_probe, patch(
            "app.modules.organize_probe_worker.get_organize_probe_worker",
            return_value=probe_worker,
        ):
            execute_organize_plans(organizer,
                [plan],
                OrganizeRules(
                    target_dir_id="archive", rename_enabled=True,
                    nsfw_metatube_token="server-secret",
                ),
                stats, {}, None, source_dir_id="source-id",
                notification_context=notification_context,
            )

        self.assertEqual(stats["notification_context"], notification_context)
        self.assertEqual(enqueue_probe.call_args.kwargs["notification_context"], notification_context)
        self.assertNotIn("notification_context", enqueue_probe.call_args.kwargs["rules"])
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(stats["media_probe_background_queued"], 1)
        self.assertFalse(stats["strm_force_full"])
        enqueue_probe.assert_called_once()
        self.assertEqual(enqueue_probe.call_args.args, (1,))
        self.assertEqual(enqueue_probe.call_args.kwargs["source_id"], "archive")
        self.assertEqual(
            enqueue_probe.call_args.kwargs["rel_dir"],
            "电影/Movie (2026) {tmdb-1}",
        )
        self.assertTrue(enqueue_probe.call_args.kwargs["rules"]["media_probe_enabled"])
        self.assertNotIn("nsfw_metatube_token", enqueue_probe.call_args.kwargs["rules"])
        self.assertNotIn("server-secret", str(enqueue_probe.call_args.kwargs["rules"]))
        probe_worker.wake.assert_called_once_with()
        self.assertEqual(stats["strm_changes"], [{
            "source_id": "archive", "kind": "video", "action": "upsert",
            "file_id": "video", "rel_dir": "电影/Movie (2026) {tmdb-1}",
            "name": "Movie.2026.mkv", "etag": "video-etag", "size": 100,
            "parent_id": "target-id",
        }])

    def test_post_organize_link_forwards_manifest_to_scheduler(self) -> None:
        stats = {
            "moved": 1,
            "strm_changes": [{
                "source_id": "archive", "kind": "video", "action": "upsert",
                "file_id": "video",
            }],
            "strm_force_full": False,
        }
        scheduler = unittest.mock.Mock()
        scheduler.trigger.return_value = {"ok": True}
        values = {"GY_STRM_BASE_URL": "http://media.invalid", "STRM_ROOT": "/tmp/strm"}
        with patch(
            "app.modules.organize.get", side_effect=lambda key, default="": values.get(key, default)
        ), patch("app.modules.scheduler.get_scheduler", return_value=scheduler):
            for refresh_enabled in (True, False):
                with self.subTest(refresh_enabled=refresh_enabled):
                    scheduler.reset_mock()
                    rules = OrganizeRules(
                        link_strm=True, notify_enabled=True, strm_detail_notify=True,
                        emby_refresh=refresh_enabled,
                    )
                    Organizer._post_organize_link(stats, rules, download_request_ids=[7])
                    scheduler.trigger.assert_called_once_with(
                        "organize", notify_override=True, detail_notify_override=True,
                        media_server_refresh_override=refresh_enabled, download_request_ids=[7],
                        organize_changes=stats["strm_changes"], force_full=False,
                    )
        assert isinstance(stats['strm'], dict)
        self.assertTrue(stats["strm"]["ok"])

    def test_pending_confirmations_debounce_strm_link(self) -> None:
        stats = {
            "moved": 1,
            "need_confirm": 2,
            "strm_changes": [{
                "source_id": "archive", "kind": "video",
                "file_id": "video", "action": "upsert",
            }],
        }
        rules = OrganizeRules(link_strm=True)
        with patch(
            "app.modules.organize.get",
            side_effect=lambda key, default="": (
                "30" if key == "GY_ORGANIZE_PENDING_STRM_DEBOUNCE_SECONDS" else default
            ),
        ), patch.object(Organizer, "_post_organize_link") as post_link:
            Organizer.trigger_post_actions(
                stats, rules, notify_result=False,
            )

        post_link.assert_called_once()
        self.assertEqual(post_link.call_args.kwargs["debounce_seconds"], 30.0)

    def test_partial_organize_does_not_trigger_strm_link(self) -> None:
        stats = {"moved": 1, "failed": 1, "scan_errors": []}
        rules = OrganizeRules(link_strm=True)
        with patch.object(Organizer, "_post_organize_link") as post_link, patch.object(
            Organizer, "_publish_or_update_task_summary"
        ):
            Organizer.trigger_post_actions(stats, rules)

        post_link.assert_not_called()
        assert isinstance(stats['strm'], dict)
        self.assertTrue(stats["strm"]["skipped"])

    def test_audit_failure_does_not_trigger_strm_link(self) -> None:
        stats = {"moved": 1, "failed": 0, "scan_errors": [], "audit_failures": 1}
        rules = OrganizeRules(link_strm=True)
        with patch.object(Organizer, "_post_organize_link") as post_link, patch.object(
            Organizer, "_publish_or_update_task_summary"
        ):
            Organizer.trigger_post_actions(stats, rules)

        post_link.assert_not_called()
        assert isinstance(stats['strm'], dict)
        self.assertTrue(stats["strm"]["skipped"])

    def test_stale_remote_snapshot_fails_before_creating_target_or_moving(self) -> None:
        operations: list[tuple] = []

        class Client:
            def file_info(self, _file_id: str):
                return GuangYaFile(
                    "video", "Movie-renamed.mkv", False, 100, "etag-new", "source-id"
                )

            def list_dir(self, _file_id: str):
                operations.append(("list", _file_id))
                return []

            def move(self, file_ids: list[str], target_id: str):
                operations.append(("move", tuple(file_ids), target_id))
                return True

            def rename(self, file_id: str, name: str):
                operations.append(("rename", file_id, name))
                return True

        plan = OrganizePlan(
            file_id="video", original_name="Movie.mkv", original_path="source",
            original_parent_id="source-id", size=100, etag="etag-old",
            match=MatchResult(tmdb_id="1", title="Movie", year="2026", media_type="movie"),
            main_category="电影", new_name="Movie.2026.mkv",
            target_path="电影/Movie (2026) {tmdb-1}",
        )
        stats = {
            "moved": 0, "renamed": 0, "rename_failed": 0,
            "metadata_moved": 0, "stopped": 0, "skipped": 0,
            "conflict": 0, "failed": 0, "subtitle_moved": 0,
            "subtitle_skipped": 0, "subtitle_reasons": [], "skip_reasons": [],
        }
        organizer = Organizer(client=cast(GuangYaClient, Client()), scraper=cast(TMDBScraper, object()))

        with patch.object(organizer, "_ensure_dir_chain") as ensure_target:
            execute_organize_plans(organizer,
                [plan], OrganizeRules(target_dir_id="archive"), stats, {}, None,
                source_dir_id="source-id",
            )

        ensure_target.assert_not_called()
        self.assertEqual(operations, [])
        self.assertEqual(stats["failed"], 1)
        latest = dict(db.list_organize_logs(limit=1)[0])
        self.assertEqual(latest["status"], "failed")
        self.assertIn("预览后发生变化", latest["error"])

    def test_remote_restore_requires_manual_review_without_blind_writes_when_lookup_fails(self) -> None:
        """状态不可读不能证明补偿完成，也不应盲目回放云端改名/移动。"""

        operations: list[tuple] = []

        class Client:
            def file_info(self, _file_id: str):
                raise TimeoutError("lookup timeout")

            def rename(self, file_id: str, name: str):
                operations.append(("rename", file_id, name))
                return True

            def move(self, file_ids: list[str], target_id: str):
                operations.append(("move", tuple(file_ids), target_id))
                return True

        item = GuangYaFile("video", "Movie.mkv", False, 100, "etag", "source")
        with self.assertRaisesRegex(GuangYaCompensationError, "人工核验"):
            restore_guangya_file(Client(), item, operation_locations=[("target", "Movie.mkv")])
        self.assertEqual(operations, [])

    def test_restore_does_not_move_a_file_taken_over_between_compensation_steps(self) -> None:
        from dataclasses import replace
        from unittest.mock import Mock

        expected = GuangYaFile("video", "Movie.mkv", False, 100, "etag", "source")
        before = replace(expected, name="Renamed.mkv", parent_id="target")
        user_copy = replace(expected, parent_id="saved")
        client = Mock()
        client.file_info.side_effect = [before, user_copy]
        with self.assertRaises(GuangYaCompensationError) as error:
            restore_guangya_file(client, expected, operation_locations=[("target", "Renamed.mkv")])
        self.assertEqual(error.exception.snapshot, user_copy)
        client.rename.assert_called_once_with("video", "Movie.mkv")
        client.move.assert_not_called()

    def test_remote_restore_waits_for_visibility_without_repeating_writes(self) -> None:
        from dataclasses import replace
        from unittest.mock import Mock

        expected = GuangYaFile("video", "Movie.mkv", False, 100, "etag", "source")
        before = replace(expected, name="Renamed.mkv", parent_id="target")
        for states, error in (
            ([before, before, expected], None),
            ([before] * 6, "补偿结果不一致"),
            ([before, before, replace(expected, etag="other-content")], "内容身份已变化"),
        ):
            with self.subTest(error=error), patch("app.modules.guangya_compensation.time.sleep") as sleep:
                client = Mock()
                client.file_info.side_effect = [before, *states]
                client.rename.return_value = client.move.return_value = True
                locations = [(before.parent_id, before.name)]
                if error:
                    with self.assertRaisesRegex(GuangYaCompensationError, error):
                        restore_guangya_file(client, expected, operation_locations=locations)
                else:
                    self.assertEqual(restore_guangya_file(client, expected, operation_locations=locations), expected)
                client.rename.assert_called_once_with("video", "Movie.mkv")
                client.move.assert_called_once_with(["video"], "source")
                self.assertEqual(client.file_info.call_count, 1 + len(states))
                self.assertLessEqual(sum(call.args[0] for call in sleep.call_args_list), 3.75)


class StrmRobustnessTests(IsolatedDatabaseTestCase):
    def _cleanup(self, source_id: str) -> None:
        for key in (f"guangya:{source_id}", f"guangya-meta:{source_id}"):
            rows = strm_repo.list_strm_index(key)
            strm_repo.delete_strm_index_ids(key, [row["file_id"] for row in rows])

    def test_full_sync_rejects_preexisting_symlink_escape(self) -> None:
        source_id = f"symlink-{uuid.uuid4().hex}"
        file = GuangYaFile("video", "Movie.mkv", False, 100, "etag", source_id)
        try:
            with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
                output = Path(root) / STRM_SUBDIR
                try:
                    output.symlink_to(Path(outside), target_is_directory=True)
                    if not output.is_symlink() and not os.path.islink(output):
                        self.skipTest("symlink unavailable on this platform")
                except OSError as exc:
                    self.skipTest(f"symlink unavailable: {exc}")
                with self.assertRaisesRegex(ValueError, "超出配置根目录"):
                    sync_strm(
                        source_id,
                        "http://media.invalid",
                        root,
                        client=cast(GuangYaClient, _TreeClient({source_id: [file]})),
                        clean_invalid=False,
                    )
                self.assertEqual(list(Path(outside).iterdir()), [])
        finally:
            self._cleanup(source_id)

    def test_full_sync_never_deletes_historical_index_path_outside_current_root(self) -> None:
        source_id = f"outside-index-{uuid.uuid4().hex}"
        source_key = f"guangya:{source_id}"
        file = GuangYaFile("video", "Renamed.mkv", False, 200, "new-etag", source_id)
        try:
            with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
                outside_path = Path(outside) / "Movie.mkv.strm"
                outside_path.write_text("keep", encoding="utf-8")
                strm_repo.upsert_strm_index(
                    source_key,
                    file.file_id,
                    "old-etag",
                    100,
                    "Movie.mkv",
                    str(outside_path),
                )

                result = sync_strm(
                    source_id,
                    "http://media.invalid",
                    root,
                    client=cast(GuangYaClient, _TreeClient({source_id: [file]})),
                    clean_invalid=False,
                )

                self.assertEqual(result["generated"], 1)
                self.assertTrue(outside_path.is_file())
                row = strm_repo.list_strm_index(source_key)[0]
                self.assertEqual(
                    Path(row["strm_path"]),
                    Path(root) / STRM_SUBDIR / "Renamed.strm",
                )
        finally:
            self._cleanup(source_id)

    def test_full_metadata_sync_removes_old_path_after_remote_rename(self) -> None:
        source_id = f"metadata-rename-{uuid.uuid4().hex}"
        source_key = f"guangya-meta:{source_id}"
        file = GuangYaFile("nfo", "Renamed.nfo", False, 7, "new-etag", source_id)
        try:
            with tempfile.TemporaryDirectory() as root:
                old_path = Path(root) / STRM_SUBDIR / "Old.nfo"
                old_path.parent.mkdir(parents=True)
                old_path.write_bytes(b"old")
                strm_repo.upsert_strm_index(
                    source_key,
                    file.file_id,
                    "old-etag",
                    3,
                    "Old.nfo",
                    str(old_path),
                    f"sha256:{hashlib.sha256(b'old').hexdigest()}",
                )
                client = _MetadataClient({source_id: [file]})
                result = sync_strm(
                    source_id,
                    "http://media.invalid",
                    root,
                    client=cast(GuangYaClient, client),
                    metadata_exts={"nfo"},
                    clean_invalid=False,
                )
                from app.modules.strm_metadata_worker import STRMMetadataWorker

                worker = STRMMetadataWorker()
                worker._client = cast(GuangYaClient, client)
                with patch(
                    "app.modules.strm_metadata_worker.get_bool", return_value=True
                ), patch(
                    "app.modules.strm_metadata_worker.get",
                    side_effect=lambda key, default="": {
                        "STRM_ROOT": root,
                        "STRM_METADATA_EXTS": "nfo",
                    }.get(key, default),
                ), patch(
                    "app.modules.strm.requests.get",
                    return_value=_Response(b"newdata"),
                ):
                    self.assertTrue(worker._process_one())

                new_path = Path(root) / STRM_SUBDIR / "Renamed.nfo"
                self.assertEqual(result["metadata_generated"], 0)
                self.assertEqual(result["metadata_queued"], 1)
                self.assertEqual(
                    strm_repo.list_strm_metadata_queue()[0]["status"], "completed"
                )
                self.assertFalse(old_path.exists())
                self.assertEqual(new_path.read_bytes(), b"newdata")
                self.assertEqual(Path(strm_repo.list_strm_index(source_key)[0]["strm_path"]), new_path)
        finally:
            self._cleanup(source_id)

    def test_notification_change_redacts_signed_url_and_secret(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / STRM_SUBDIR / "Movie.strm"
            change = relative_change(
                "failed",
                target,
                root,
                error="download https://storage.invalid/file?signature=secret token=hidden",
            )
            stats: dict = {}
            append_change(stats, change)

        serialized = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn("storage.invalid", serialized)
        self.assertNotIn("secret", serialized)
        self.assertNotIn("hidden", serialized)
        self.assertIn("URL 已隐藏", serialized)

    def test_metadata_cross_rename_fails_closed_without_overwriting_files(self) -> None:
        source_id = f"metadata-swap-{uuid.uuid4().hex}"
        source_key = f"guangya-meta:{source_id}"
        first = GuangYaFile("first", "B.nfo", False, 5, "etag-b", source_id)
        second = GuangYaFile("second", "A.nfo", False, 5, "etag-a", source_id)
        try:
            with tempfile.TemporaryDirectory() as root:
                output = Path(root) / STRM_SUBDIR
                output.mkdir(parents=True)
                path_a = output / "A.nfo"
                path_b = output / "B.nfo"
                path_a.write_bytes(b"old-a")
                path_b.write_bytes(b"old-b")
                strm_repo.upsert_strm_index(source_key, first.file_id, "old-a", 5, "A.nfo", str(path_a))
                strm_repo.upsert_strm_index(source_key, second.file_id, "old-b", 5, "B.nfo", str(path_b))

                with patch("app.modules.strm.requests.get") as request_get:
                    result = sync_strm(
                        source_id,
                        "http://media.invalid",
                        root,
                        client=cast(GuangYaClient, _MetadataClient({source_id: [first, second]})),
                        metadata_exts={"nfo"},
                        clean_invalid=False,
                    )

                self.assertEqual(result["metadata_generated"], 0)
                self.assertEqual(result["metadata_failed"], 2)
                self.assertEqual(path_a.read_bytes(), b"old-a")
                self.assertEqual(path_b.read_bytes(), b"old-b")
                request_get.assert_not_called()
        finally:
            self._cleanup(source_id)

    def test_notification_labels_also_redact_secret_query_values(self) -> None:
        stats: dict = {}
        append_change(stats, {
            "action": "failed",
            "directory": "Anime?token=directory-secret",
            "filename": "Movie?signature=file-secret.strm",
        })

        serialized = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn("directory-secret", serialized)
        self.assertNotIn("file-secret", serialized)
        self.assertIn("********", serialized)


class PlayGyRouteRobustnessTests(unittest.TestCase):
    def setUp(self) -> None:
        from app.modules import media_proxy

        runtime = media_proxy._SignedMediaProbeExecutorRuntime()
        self.enterContext(patch.object(media_proxy, "_signed_media_probe_runtime", runtime))
        self.addCleanup(runtime.shutdown)
        proxy_routes._playgy_signed_urls.clear()

    @staticmethod
    def _signed_args(file_id: str = "file", etag: str = "etag", size: str = "1") -> dict:
        from app.modules.playgy_signing import sign_playgy

        return {"v": "1", "sig": sign_playgy(file_id, etag, size)}

    def test_redirect_disables_cache_and_referrer(self) -> None:
        client = type(
            "Client",
            (),
            {
                "logged_in": True, "download_url_cache_context": ("fixture", False),
                "get_download_url": lambda _self, _file_id, **_kwargs: "https://storage.invalid/file?signature=secret",
            },
        )()
        with patch("app.modules.media_proxy.GuangYaClient", return_value=client):
            response = play_gy("file", "etag", "1", "Movie.mkv", **self._signed_args())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")

    def test_redirect_short_caches_signed_url_and_bounds_provider_call(self) -> None:
        calls: list[dict] = []

        class Client:
            logged_in = True
            download_url_cache_context: tuple[str, bool] = ("fixture", False)

            def get_download_url(self, _file_id: str, **kwargs) -> str:
                calls.append(kwargs)
                return "https://storage.invalid/file?signature=secret"

        with patch("app.modules.media_proxy.GuangYaClient", return_value=Client()):
            first = play_gy("cached", "etag", "1", "Movie.mkv", **self._signed_args("cached"))
            second = play_gy("cached", "etag", "1", "Movie.mkv", **self._signed_args("cached"))

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(len(calls), 1)
        self.assertGreater(calls[0]["timeout"], 0)
        self.assertLessEqual(calls[0]["timeout"], proxy_routes.PLAYGY_SIGNED_URL_TIMEOUT_SECONDS)
        self.assertTrue(calls[0]["raise_timeout"])

    def test_cache_scope_changes_with_provider_token_and_bound_user_agent(self) -> None:
        calls: list[tuple[str, str]] = []

        class Client:
            logged_in = True
            download_url_cache_context: tuple[str, bool] = ("fixture", False)

            def __init__(self, token: str):
                self.token = token
                self.download_url_cache_context = (token, True)

            def get_download_url(self, file_id: str, **_kwargs) -> str:
                calls.append((self.token, file_id))
                return f"https://storage.invalid/{self.token}/{file_id}"

        first_request = SimpleNamespace(headers={"user-agent": "Player/A"})
        second_request = SimpleNamespace(headers={"user-agent": "Player/B"})
        with patch(
            "app.modules.media_proxy.GuangYaClient",
            side_effect=[Client("token-a"), Client("token-b"), Client("token-b")],
        ):
            first = play_gy(
                "scoped", "etag", "1", "Movie.mkv",
                request=cast(Request, first_request), **self._signed_args("scoped"),
            )
            second = play_gy(
                "scoped", "etag", "1", "Movie.mkv",
                request=cast(Request, first_request), **self._signed_args("scoped"),
            )
            third = play_gy(
                "scoped", "etag", "1", "Movie.mkv",
                request=cast(Request, second_request), **self._signed_args("scoped"),
            )

        self.assertEqual(first.headers["location"], "https://storage.invalid/token-a/scoped")
        self.assertEqual(second.headers["location"], "https://storage.invalid/token-b/scoped")
        self.assertEqual(third.headers["location"], "https://storage.invalid/token-b/scoped")
        self.assertEqual(calls, [
            ("token-a", "scoped"),
            ("token-b", "scoped"),
            ("token-b", "scoped"),
        ])

    def test_cache_shares_user_agents_without_sdk_capability_flag(self) -> None:
        calls: list[tuple[str, str]] = []

        class Client:
            logged_in = True
            download_url_cache_context: tuple[str, bool] = ("fixture", False)

            def __init__(self, token: str):
                self.token = token
                self.download_url_cache_context = (token, False)

            def get_download_url(self, file_id: str, **_kwargs) -> str:
                calls.append((self.token, file_id))
                return f"https://storage.invalid/{len(calls)}/{file_id}"

        request_a = SimpleNamespace(headers={"user-agent": "Player/A"})
        request_b = SimpleNamespace(headers={"user-agent": "Player/B"})
        with patch(
            "app.modules.media_proxy.GuangYaClient",
            side_effect=[Client("same-token"), Client("same-token"), Client("same-token")],
        ):
            first = play_gy(
                "ua-scoped", "etag", "1", "Movie.mkv",
                request=cast(Request, request_a), **self._signed_args("ua-scoped"),
            )
            second = play_gy(
                "ua-scoped", "etag", "1", "Movie.mkv",
                request=cast(Request, request_b), **self._signed_args("ua-scoped"),
            )
            repeated = play_gy(
                "ua-scoped", "etag", "1", "Movie.mkv",
                request=cast(Request, request_b), **self._signed_args("ua-scoped"),
            )

        self.assertEqual(first.headers["location"], "https://storage.invalid/1/ua-scoped")
        self.assertEqual(second.headers["location"], "https://storage.invalid/1/ua-scoped")
        self.assertEqual(repeated.headers["location"], "https://storage.invalid/1/ua-scoped")
        self.assertEqual(calls, [("same-token", "ua-scoped")])

    def test_provider_timeout_returns_retryable_gateway_timeout(self) -> None:
        class Client:
            logged_in = True
            download_url_cache_context: tuple[str, bool] = ("fixture", False)

            def get_download_url(self, _file_id: str, **_kwargs) -> str:
                raise TimeoutError("signed provider secret")

        with patch("app.modules.media_proxy.GuangYaClient", return_value=Client()):
            response = play_gy("slow", "etag", "1", "Movie.mkv", **self._signed_args("slow"))

        self.assertEqual(response.status_code, 504)
        self.assertEqual(json.loads(bytes(response.body)), {"error": "光鸭播放地址获取超时"})
        self.assertNotIn("secret", bytes(response.body).decode("utf-8"))

    def test_missing_direct_url_does_not_fall_back_to_local_filename_search(self) -> None:
        client = type(
            "Client",
            (),
            {"logged_in": True, "download_url_cache_context": ("fixture", False), "get_download_url": lambda _self, _file_id, **_kwargs: ""},
        )()
        with patch("app.modules.media_proxy.GuangYaClient", return_value=client):
            response = play_gy("file", "etag", "1", "Movie.mkv", **self._signed_args())

        self.assertEqual(response.status_code, 404)

    def test_exception_response_does_not_expose_provider_details(self) -> None:
        class Client:
            logged_in = True
            download_url_cache_context: tuple[str, bool] = ("fixture", False)

            def get_download_url(self, _file_id: str, **_kwargs) -> str:
                raise RuntimeError("https://storage.invalid/file?signature=secret")

        with patch("app.modules.media_proxy.GuangYaClient", return_value=Client()):
            response = play_gy("file", "etag", "1", "Movie.mkv", **self._signed_args())

        payload = json.loads(bytes(response.body))
        self.assertEqual(response.status_code, 500)
        self.assertEqual(payload, {"error": "光鸭播放地址获取失败"})
        self.assertNotIn("storage.invalid", bytes(response.body).decode("utf-8"))

    def test_invalid_signature_is_rejected_before_provider_call(self) -> None:
        with patch("app.modules.media_proxy.GuangYaClient") as client:
            response = play_gy("file", "etag", "1", "Movie.mkv", v="1", sig="0" * 64)

        self.assertEqual(response.status_code, 403)
        client.assert_not_called()

    def test_constructor_wait_has_deadline_and_holds_capacity_until_closed(self) -> None:
        from app.modules import media_proxy

        for view in ("", "variants"):
            with self.subTest(view=view):
                entered, release, closed = threading.Event(), threading.Event(), threading.Event()
                client = SimpleNamespace(
                    logged_in=True, download_url_cache_context=("fixture", False),
                    get_download_url=unittest.mock.Mock(), playback_info=unittest.mock.Mock(),
                    close=closed.set,
                )

                def construct():
                    entered.set()
                    self.assertTrue(release.wait(2))
                    return client

                with (
                    patch.object(media_proxy, "GuangYaClient", side_effect=construct),
                    patch.object(media_proxy, "_signed_media_probe_worker_capacity", threading.BoundedSemaphore(1)),
                    patch.object(media_proxy, "_SIGNED_MEDIA_PROBE_QUEUE_TIMEOUT_SECONDS", 0.005),
                    patch.object(proxy_routes, "PLAYGY_SIGNED_URL_TIMEOUT_SECONDS", 0.05),
                ):
                    try:
                        response = play_gy("file", "etag", "1", "Movie.mkv", view=view, **self._signed_args())
                        self.assertTrue(entered.is_set())
                        self.assertEqual(response.status_code, 504)
                        self.assertFalse(closed.is_set())
                        second = play_gy("file", "etag", "1", "Movie.mkv", view=view, **self._signed_args())
                        self.assertEqual(second.status_code, 503)
                    finally:
                        release.set()
                        self.assertTrue(closed.wait(2))
                client.get_download_url.assert_not_called()
                client.playback_info.assert_not_called()
                self.assertEqual(proxy_routes._playgy_signed_urls.entry_count, 0)


class OrganizeTaskManagerRobustnessTests(IsolatedDatabaseTestCase):
    def test_worker_start_failure_releases_operation_lock(self) -> None:
        from app.modules.organize_tasks import OrganizeTaskManager

        manager = OrganizeTaskManager()
        with patch("app.modules.organize_tasks.Organizer._validate_target_outside_source"), patch(
            "app.modules.organize_tasks.threading.Thread.start",
            side_effect=RuntimeError("thread unavailable"),
        ):
            result = manager.start(
                [{"id": "source", "name": "来源"}],
                OrganizeRules(target_dir_id="archive"),
            )

        self.assertFalse(result["ok"])
        self.assertEqual(manager.task_status()["status"], "failed")
        self.assertTrue(manager._lock.acquire(blocking=False))
        manager._lock.release()

class StrmSchedulerRobustnessTests(IsolatedDatabaseTestCase):
    def test_stop_waits_for_run_blocking_caller_thread(self) -> None:
        from app.modules.scheduler import STRMScheduler

        started = threading.Event()
        release = threading.Event()

        class BlockingScheduler(STRMScheduler):
            def _execute_locked(self, trigger_type: str, run_id: int) -> dict:
                started.set()
                release.wait(timeout=2)
                try:
                    return {"ok": True, "trigger_type": trigger_type}
                finally:
                    with self._state_lock:
                        if self._worker is threading.current_thread():
                            self._worker = None
                        self._running = False
                        self._current_trigger = ""
                        self._run_options = {}
                    self._run_lock.release()

        scheduler = BlockingScheduler()
        result: dict = {}
        caller = threading.Thread(
            target=lambda: result.update(scheduler.run_blocking("telegram"))
        )
        caller.start()
        self.assertTrue(started.wait(timeout=1))
        stopper = threading.Thread(target=lambda: scheduler.stop(timeout=2))
        stopper.start()
        self.assertTrue(stopper.is_alive())
        release.set()
        caller.join(timeout=2)
        stopper.join(timeout=2)
        self.assertFalse(caller.is_alive())
        self.assertFalse(stopper.is_alive())
        self.assertTrue(result["ok"])

    def test_stop_rejects_new_strm_workers(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        scheduler.stop(timeout=0)
        result = scheduler.trigger("manual")
        self.assertFalse(result["ok"])
        self.assertIn("正在停止", result["error"])

    def test_organize_trigger_is_coalesced_instead_of_dropped_while_busy(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        started: list[tuple[str, dict]] = []

        def fake_start(trigger_type: str, options: dict) -> dict:
            started.append((trigger_type, dict(options)))
            scheduler._run_lock.release()
            return {"ok": True, "message": "started"}

        self.assertTrue(scheduler._run_lock.acquire(blocking=False))
        with patch.object(scheduler, "_start_locked_worker", side_effect=fake_start):
            result = scheduler.trigger(
                "organize",
                notify_override=True,
                detail_notify_override=True,
                media_server_refresh_override=True,
                download_request_ids=[1],
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "same", "action": "upsert",
                }],
            )
            self.assertTrue(result["ok"])
            self.assertTrue(result["queued"])
            updated = scheduler.trigger(
                "organize",
                notify_override=False,
                detail_notify_override=False,
                media_server_refresh_override=False,
                download_request_ids=[2, 1],
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "same", "action": "remove",
                }],
            )
            self.assertTrue(updated["ok"])
            self.assertTrue(updated["queued"])
            pending_status = scheduler.status()
            self.assertTrue(pending_status["pending_organize"])
            self.assertEqual(pending_status["pending_organize_changes"], 1)
            self.assertEqual(pending_status["pending_organize_requests"], 2)
            self.assertEqual(pending_status["pending_organize_chats"], 0)
            scheduler._run_lock.release()
            if scheduler._pending_thread:
                scheduler._pending_thread.join(timeout=2)

        self.assertEqual(started[0][0], "organize")
        self.assertTrue(started[0][1]["notify_override"])
        self.assertTrue(started[0][1]["detail_notify_override"])
        self.assertTrue(started[0][1]["uses_default_notification_scope"])
        self.assertTrue(started[0][1]["has_silent_notification_scope"])
        self.assertFalse(started[0][1]["media_server_refresh_override"])
        self.assertEqual(started[0][1]["download_request_ids"], [1, 2])
        self.assertEqual(started[0][1]["organize_changes"], [{
            "source_id": "archive", "kind": "video",
            "file_id": "same", "action": "remove",
        }])
        final_status = scheduler.status()
        self.assertFalse(final_status["pending_organize"])
        self.assertEqual(final_status["pending_organize_changes"], 0)
        self.assertEqual(final_status["pending_organize_requests"], 0)
        self.assertEqual(final_status["pending_organize_chats"], 0)

    def test_organize_debounce_coalesces_rapid_triggers_before_worker_start(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        started = threading.Event()
        captured: list[tuple[str, dict]] = []

        def fake_start(trigger_type: str, options: dict) -> dict:
            captured.append((trigger_type, dict(options)))
            scheduler._run_lock.release()
            started.set()
            return {"ok": True, "message": "started"}

        with patch.object(
            scheduler, "_persist_change_targets", return_value=True,
        ), patch.object(
            strm_repo, "reschedule_strm_change_targets",
            side_effect=lambda changes, **_kwargs: len(strm_repo.group_changes_by_target(changes)),
        ), patch.object(
            scheduler, "_start_locked_worker", side_effect=fake_start,
        ):
            first = scheduler.trigger(
                "organize",
                chat_id="100",
                debounce_seconds=0.12,
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "first", "action": "upsert",
                }],
            )
            self.assertTrue(first["queued"])
            waiter = scheduler._pending_thread
            self.assertFalse(started.wait(timeout=0.04))

            second = scheduler.trigger(
                "organize",
                chat_id="200",
                debounce_seconds=0.12,
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "second", "action": "upsert",
                }],
            )
            self.assertTrue(second["queued"])
            self.assertFalse(started.wait(timeout=0.04))
            self.assertTrue(started.wait(timeout=1.0))
            if waiter:
                waiter.join(timeout=1)

        self.assertEqual(len(captured), 1)
        trigger_type, options = captured[0]
        self.assertEqual(trigger_type, "organize")
        self.assertEqual(options["chat_ids"], ["100", "200"])
        self.assertEqual(options["selected_source_ids"], [])
        self.assertEqual(
            {item["file_id"] for item in options["organize_changes"]},
            {"first", "second"},
        )

    def test_organize_queue_merges_selected_source_ids_without_boolean_coercion(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        started = threading.Event()
        captured: list[dict] = []

        def fake_start(_trigger_type: str, options: dict) -> dict:
            captured.append(dict(options))
            scheduler._run_lock.release()
            started.set()
            return {"ok": True, "message": "started"}

        with patch.object(
            scheduler, "_persist_change_targets", return_value=True,
        ), patch.object(
            strm_repo, "reschedule_strm_change_targets",
            side_effect=lambda changes, **_kwargs: len(strm_repo.group_changes_by_target(changes)),
        ), patch.object(
            scheduler, "_start_locked_worker", side_effect=fake_start,
        ):
            scheduler.trigger(
                "organize", debounce_seconds=0.12,
                selected_source_ids=["source-a"],
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "first", "action": "upsert",
                }],
            )
            scheduler.trigger(
                "organize", debounce_seconds=0.12,
                selected_source_ids=["source-b", "source-a"],
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "second", "action": "upsert",
                }],
            )
            self.assertTrue(started.wait(timeout=1.0))

        self.assertEqual(len(captured), 1)
        self.assertEqual(
            captured[0]["selected_source_ids"], ["source-a", "source-b"]
        )

    def test_legacy_boolean_selected_source_scope_is_treated_as_unscoped(self) -> None:
        from app.modules.scheduler import _normalize_selected_source_ids

        self.assertEqual(_normalize_selected_source_ids(False), [])
        self.assertEqual(_normalize_selected_source_ids(True), [])
        self.assertEqual(
            _normalize_selected_source_ids(["source-a", "source-a", "source-b"]),
            ["source-a", "source-b"],
        )

    def test_existing_quiet_window_absorbs_non_debounced_organize_trigger(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        started = threading.Event()
        captured: list[dict] = []

        def fake_start(_trigger_type: str, options: dict) -> dict:
            captured.append(dict(options))
            scheduler._run_lock.release()
            started.set()
            return {"ok": True, "message": "started"}

        with patch.object(
            scheduler, "_persist_change_targets", return_value=True,
        ), patch.object(
            strm_repo, "reschedule_strm_change_targets",
            side_effect=lambda changes, **_kwargs: len(strm_repo.group_changes_by_target(changes)),
        ), patch.object(
            scheduler, "_start_locked_worker", side_effect=fake_start,
        ):
            first = scheduler.trigger(
                "organize", debounce_seconds=0.12,
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "first", "action": "upsert",
                }],
            )
            self.assertTrue(first["queued"])
            waiter = scheduler._pending_thread
            second = scheduler.trigger(
                "organize",
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "second", "action": "upsert",
                }],
            )
            self.assertTrue(second["queued"])
            self.assertFalse(started.wait(timeout=0.04))
            self.assertTrue(started.wait(timeout=1.0))
            if waiter:
                waiter.join(timeout=1)

        self.assertEqual(len(captured), 1)
        self.assertEqual(
            {item["file_id"] for item in captured[0]["organize_changes"]},
            {"first", "second"},
        )

    def test_start_does_not_clear_stop_while_pending_waiter_is_alive(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        scheduler._stop_event.set()
        scheduler._pending_thread = cast(Thread, SimpleNamespace(is_alive=lambda: True))

        scheduler.start()

        self.assertTrue(scheduler._stop_event.is_set())
        self.assertIsNone(scheduler._thread)

    def test_start_does_not_clear_stop_while_worker_is_alive(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        scheduler._stop_event.set()
        scheduler._worker = cast(Thread, SimpleNamespace(is_alive=lambda: True))

        scheduler.start()

        self.assertTrue(scheduler._stop_event.is_set())
        self.assertIsNone(scheduler._thread)

    def test_recovered_change_queue_suppresses_unscoped_notifications(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        with patch.object(
            strm_repo, "recover_stale_strm_change_targets", return_value=0,
        ), patch.object(
            strm_repo, "count_pending_strm_change_targets", return_value=1,
        ), patch.object(
            strm_repo, "seconds_until_next_strm_change_target", return_value=12.5,
        ), patch.object(
            scheduler, "_schedule_persisted_change_queue", return_value={"ok": True},
        ) as schedule:
            scheduler._recover_change_queue()

        schedule.assert_called_once_with(12.5)

    def test_persisted_queue_internal_wait_is_not_clamped_and_uses_fast_mode(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        with patch.object(
            scheduler, "_queue_organize_trigger", return_value={"ok": True},
        ) as queue:
            scheduler._schedule_persisted_change_queue(240.0)

        options = queue.call_args.args[0]
        self.assertEqual(queue.call_args.kwargs["debounce_seconds"], 240.0)
        self.assertEqual(options["sync_mode"], "fast")
        self.assertFalse(options["notify_override"])
        self.assertFalse(options["detail_notify_override"])
        self.assertTrue(options["has_silent_notification_scope"])

    def test_scheduler_loop_fallback_requeues_persisted_changes(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        with patch.object(
            strm_repo, "seconds_until_next_strm_change_target", return_value=42.0,
        ), patch.object(
            scheduler, "_schedule_persisted_change_queue", return_value={"ok": True},
        ) as schedule:
            scheduler._drain_persisted_change_queue()

        schedule.assert_called_once_with(42.0)

    def test_waiter_start_failure_is_recoverable_by_scheduler_loop(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        change = {
            "source_id": "archive", "kind": "video",
            "file_id": "waiter-failure", "action": "upsert",
        }
        with patch("app.modules.scheduler.threading.Thread.start", side_effect=RuntimeError("no thread")):
            result = scheduler.trigger(
                "organize", debounce_seconds=8, organize_changes=[change],
            )

        self.assertFalse(result["ok"])
        self.assertEqual(strm_repo.count_pending_strm_change_targets(), 1)
        with patch.object(
            scheduler, "_schedule_persisted_change_queue", return_value={"ok": True},
        ) as schedule:
            scheduler._drain_persisted_change_queue()

        schedule.assert_called_once()

    def test_worker_start_failure_is_recoverable_by_scheduler_loop(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        change = {
            "source_id": "archive", "kind": "video",
            "file_id": "worker-failure", "action": "upsert",
        }
        with patch("app.modules.scheduler.threading.Thread.start", side_effect=RuntimeError("no thread")):
            result = scheduler.trigger("organize", organize_changes=[change])

        self.assertFalse(result["ok"])
        self.assertEqual(strm_repo.count_pending_strm_change_targets(), 1)
        with patch.object(
            scheduler, "_schedule_persisted_change_queue", return_value={"ok": True},
        ) as schedule:
            scheduler._drain_persisted_change_queue()

        schedule.assert_called_once()

    def test_realtime_organize_preempts_a_long_internal_queue_wait(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        scheduler._pending_organize_options = {
            "notify_override": False,
            "detail_notify_override": False,
            "download_request_ids": [],
            "organize_changes": [],
            "force_full": False,
            "sync_mode": "fast",
            "chat_ids": [],
            "uses_default_notification_scope": False,
            "has_silent_notification_scope": True,
            "persisted_queue_only": True,
        }
        scheduler._pending_organize_deadline = time.monotonic() + 240
        started = threading.Event()
        captured: list[dict] = []

        def fake_start(_trigger_type: str, options: dict) -> dict:
            captured.append(dict(options))
            scheduler._run_lock.release()
            started.set()
            return {"ok": True, "message": "started"}

        with patch.object(
            scheduler, "_persist_change_targets", return_value=True,
        ) as persist, patch.object(
            strm_repo, "reschedule_strm_change_targets",
            side_effect=lambda changes, **_kwargs: len(strm_repo.group_changes_by_target(changes)),
        ), patch.object(
            scheduler, "_start_locked_worker", side_effect=fake_start,
        ):
            result = scheduler.trigger(
                "organize",
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "fresh", "action": "upsert",
                }],
            )
            self.assertTrue(result["queued"])
            self.assertTrue(started.wait(timeout=1.0))

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["sync_mode"], "auto")
        self.assertFalse(captured[0]["persisted_queue_only"])
        self.assertFalse(captured[0]["has_silent_notification_scope"])
        persist.assert_called_once_with(
            [{
                "source_id": "archive", "kind": "video",
                "file_id": "fresh", "action": "upsert",
            }],
            not_before_seconds=0.0,
        )

    def test_default_and_explicit_chat_batch_preserves_both_scopes(self) -> None:
        from app.modules.scheduler import STRMScheduler

        scheduler = STRMScheduler()
        started = threading.Event()
        captured: list[dict] = []

        def fake_start(_trigger_type: str, options: dict) -> dict:
            captured.append(dict(options))
            scheduler._run_lock.release()
            started.set()
            return {"ok": True, "message": "started"}

        with patch.object(
            scheduler, "_persist_change_targets", return_value=True,
        ), patch.object(
            strm_repo, "reschedule_strm_change_targets",
            side_effect=lambda changes, **_kwargs: len(strm_repo.group_changes_by_target(changes)),
        ), patch.object(
            scheduler, "_start_locked_worker", side_effect=fake_start,
        ):
            scheduler.trigger(
                "organize", debounce_seconds=0.12,
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "default", "action": "upsert",
                }],
            )
            scheduler.trigger(
                "organize", chat_id="100", debounce_seconds=0.12,
                organize_changes=[{
                    "source_id": "archive", "kind": "video",
                    "file_id": "explicit", "action": "upsert",
                }],
            )
            self.assertTrue(started.wait(timeout=1.0))

        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0]["chat_ids"], ["100"])
        self.assertTrue(captured[0]["uses_default_notification_scope"])
        self.assertFalse(captured[0]["has_silent_notification_scope"])

    def test_cross_chat_strm_notifications_hide_shared_details(self) -> None:
        from app.modules import scheduler as scheduler_module

        stats = {
            "generated": 1,
            "failed": 0,
            "metadata_failed": 0,
            "cleaned": 0,
            "metadata_cleaned": 0,
            "changes": [{"path": "动漫/Private.Show/Private.S01E01.strm"}],
        }
        with patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            return_value=True,
        ) as send, patch("app.modules.telegram_notification_center.publish_notification_event", side_effect=send), patch(
            "app.modules.telegram_notification_policy.allows_notification",
            return_value=True,
        ):
            scheduler_module.STRMScheduler._notify_success(
                stats,
                {"jellyfin": True},
                1.0,
                "organize",
                [{"id": "source"}],
                "/private/strm-root",
                notify_override=True,
                chat_ids=["100", "200"],
            )
            scheduler_module.STRMScheduler._notify_details(
                stats,
                "organize",
                enabled_override=True,
                chat_ids=["100", "200"],
            )

        self.assertEqual(send.call_count, 2)
        for call in send.call_args_list:
            event = call.args[1]
            rendered = str(event)
            self.assertIn("多个整理请求", rendered)
            self.assertNotIn("Private.Show", rendered)
            self.assertNotIn("/private/strm-root", rendered)

    def test_default_and_explicit_chat_notifications_hide_shared_details(self) -> None:
        from app.modules import scheduler as scheduler_module

        stats = {
            "generated": 1,
            "failed": 0,
            "metadata_failed": 0,
            "cleaned": 0,
            "metadata_cleaned": 0,
            "changes": [{"path": "动漫/Private.Show/Private.S01E01.strm"}],
        }
        with patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            return_value=True,
        ) as send, patch("app.modules.telegram_notification_center.publish_notification_event", side_effect=send), patch(
            "app.modules.telegram_notification_policy.allows_notification",
            return_value=True,
        ), patch.object(
            scheduler_module, "get", return_value="default-chat",
        ):
            scheduler_module.STRMScheduler._notify_success(
                stats,
                {"jellyfin": True},
                1.0,
                "organize",
                [{"id": "source"}],
                "/private/strm-root",
                notify_override=True,
                chat_ids=["100"],
                uses_default_notification_scope=True,
            )
            scheduler_module.STRMScheduler._notify_details(
                stats,
                "organize",
                enabled_override=True,
                chat_ids=["100"],
                uses_default_notification_scope=True,
            )

        self.assertEqual(send.call_count, 2)
        self.assertEqual(
            {call.kwargs.get("chat_id", "default") for call in send.call_args_list},
            {"100", "default"},
        )
        for call in send.call_args_list:
            rendered = str(call.args[1])
            self.assertIn("多个整理请求", rendered)
            self.assertNotIn("Private.Show", rendered)
            self.assertNotIn("/private/strm-root", rendered)

    def test_silent_and_explicit_chat_notifications_hide_shared_details(self) -> None:
        from app.modules import scheduler as scheduler_module

        stats = {
            "generated": 1,
            "failed": 0,
            "metadata_failed": 0,
            "cleaned": 0,
            "metadata_cleaned": 0,
            "changes": [{"path": "动漫/Recovered.Private/Recovered.S01E01.strm"}],
        }
        with patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            return_value=True,
        ) as send, patch("app.modules.telegram_notification_center.publish_notification_event", side_effect=send), patch(
            "app.modules.telegram_notification_policy.allows_notification",
            return_value=True,
        ):
            scheduler_module.STRMScheduler._notify_success(
                stats,
                {},
                1.0,
                "organize",
                [{"id": "source"}],
                "/private/strm-root",
                notify_override=True,
                chat_ids=["100"],
                uses_default_notification_scope=False,
                has_silent_notification_scope=True,
            )
            scheduler_module.STRMScheduler._notify_details(
                stats,
                "organize",
                enabled_override=True,
                chat_ids=["100"],
                uses_default_notification_scope=False,
                has_silent_notification_scope=True,
            )
            scheduler_module.STRMScheduler._notify_failure(
                "secret backend path /private/recovered",
                "organize",
                notify_override=True,
                chat_ids=["100"],
                uses_default_notification_scope=False,
                has_silent_notification_scope=True,
            )

        self.assertEqual(send.call_count, 2)
        for call in send.call_args_list:
            rendered = str(call.args[1])
            self.assertIn("多个整理请求", rendered)
            self.assertNotIn("Recovered.Private", rendered)
            self.assertNotIn("secret backend path", rendered)

    def test_persisted_extra_changes_are_treated_as_unscoped(self) -> None:
        from app.modules.scheduler import _claimed_changes_extend_notification_scope

        requested = [{
            "source_id": "archive", "kind": "video",
            "file_id": "current", "action": "upsert",
        }]
        same_scope = [dict(requested[0])]
        recovered = [
            *same_scope,
            {
                "source_id": "archive", "kind": "video",
                "file_id": "recovered", "action": "upsert",
            },
        ]

        self.assertFalse(
            _claimed_changes_extend_notification_scope(requested, same_scope)
        )
        self.assertTrue(
            _claimed_changes_extend_notification_scope(requested, recovered)
        )

        moved_elsewhere = [{
            "source_id": "archive", "kind": "video",
            "file_id": "current", "action": "upsert",
            "rel_dir": "动漫/Private Old/Season 1",
            "name": "Old.S01E01.mkv",
        }]
        current_location = [{
            "source_id": "archive", "kind": "video",
            "file_id": "current", "action": "upsert",
            "rel_dir": "动漫/Public New/Season 1",
            "name": "New.S01E01.mkv",
        }]
        self.assertTrue(
            _claimed_changes_extend_notification_scope(
                current_location, moved_elsewhere,
            )
        )

    def test_task_run_initialization_failure_releases_operation_lock(self) -> None:
        from app.modules import scheduler as scheduler_module

        scheduler = scheduler_module.STRMScheduler()
        self.addCleanup(scheduler.stop, 2.0)
        with patch.object(
            scheduler_module.db, "add_task_run", side_effect=RuntimeError("db down"),
        ), patch.object(scheduler, "_settle_change_targets"), patch.object(
            scheduler, "_notify_failure",
        ):
            result = scheduler.run_blocking("manual")

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "db down")
        self.assertTrue(scheduler._run_lock.acquire(blocking=False))
        scheduler._run_lock.release()

    def test_per_file_failures_persist_partial_task_state(self) -> None:
        from app.modules import scheduler as scheduler_module

        scheduler = scheduler_module.STRMScheduler()
        self.addCleanup(scheduler.stop, 2.0)
        partial_stats = {
            "total": 1,
            "generated": 0,
            "skipped": 0,
            "failed": 1,
            "metadata_total": 0,
            "metadata_generated": 0,
            "metadata_skipped": 0,
            "metadata_failed": 0,
            "metadata_cleaned": 0,
            "cleaned": 0,
            "clean_skipped": True,
            "empty_dirs_cleaned": 0,
            "directories": 1,
            "scan_elapsed_seconds": 0.1,
            "metadata_elapsed_seconds": 0.0,
            "error_samples": ["生成失败"],
            "changes": [],
            "omitted_count": 0,
        }
        sources = [{
            "id": "source-partial",
            "name": "来源",
            "rel_prefix": "",
            "source_key": "guangya:source-partial",
            "metadata_source_key": "guangya-meta:source-partial",
        }]
        values = {
            "GY_STRM_BASE_URL": "http://media.invalid",
            "STRM_ROOT": "/tmp/strm-partial",
        }
        with patch.object(scheduler, "validate_config", return_value=""), patch.object(
            scheduler, "_source_dirs", return_value=sources
        ), patch.object(scheduler, "_video_exts", return_value={"mkv"}), patch.object(
            scheduler, "_metadata_exts", return_value=set()
        ), patch.object(scheduler, "_refresh_media_servers", return_value={}), patch.object(
            scheduler, "_notify_success"
        ), patch.object(scheduler, "_notify_details"), patch(
            "app.modules.scheduler.sync_strm", return_value=partial_stats
        ), patch(
            "app.modules.scheduler.get",
            side_effect=lambda key, default="": values.get(key, default),
        ), patch("app.modules.scheduler.get_int", return_value=0):
            result = scheduler.run_blocking("manual")

        self.assertTrue(result["ok"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["source_runtime"][0]["status"], "partial")
        get_last_task_run_result = db.get_last_task_run("strm_sync")
        assert get_last_task_run_result is not None
        self.assertEqual(get_last_task_run_result["status"], "partial")


class OrganizeTraversalBudgetTests(IsolatedDatabaseTestCase):
    class RecordingTreeClient(PagedDirectoryTestMixin):
        def __init__(self, tree):
            self.tree = tree
            self.calls = []

        def list_dir(self, file_id: str):
            self.calls.append(file_id)
            return self.tree.get(file_id, [])

    @staticmethod
    def _dir(file_id: str, name: str, parent_id: str) -> GuangYaFile:
        return GuangYaFile(file_id, name, True, parent_id=parent_id)

    def test_scan_groups_root_and_top_level_directories_without_splitting_nested_paths(self) -> None:
        mib = 1024 * 1024
        root_video = GuangYaFile("root-video", "Root.S01E01.mkv", False, 100 * mib, parent_id="root")
        group_a = self._dir("group-a", "作品 A", "root")
        group_b = self._dir("group-b", "作品 B", "root")
        nested = self._dir("nested-a", "Season 01", "group-a")
        a_video = GuangYaFile("a-video", "A.S01E01.mkv", False, 100 * mib, parent_id="nested-a")
        b_video = GuangYaFile("b-video", "B.S01E01.mkv", False, 100 * mib, parent_id="group-b")
        client = self.RecordingTreeClient({
            "root": [group_a, group_b, root_video],
            "group-a": [nested],
            "nested-a": [a_video],
            "group-b": [b_video],
        })
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, object()))
        stats = organizer._initial_stats()

        result = organizer._scan_source(
            OrganizeContext(source_dir_id="root", source_name="待整理"),
            OrganizeRules(),
            stats,
        )

        groups = {
            item.file.file_id: (item.source_group_id, item.source_group_path)
            for item in result.scanned_videos
        }
        self.assertEqual(groups["root-video"], ("root", "__root__"))
        self.assertEqual(groups["a-video"], ("group-a", "作品 A"))
        self.assertEqual(groups["b-video"], ("group-b", "作品 B"))

    def test_negative_max_files_keeps_legacy_fail_closed_semantics(self) -> None:
        video = GuangYaFile("video", "Episode.01.mkv", False, 1024, parent_id="root")
        client = self.RecordingTreeClient({"root": [video]})
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, object()))

        with patch("app.modules.organize.execute_organize_plans") as execute:
            plans, stats = organizer.organize(
                "root", OrganizeRules(), dry_run=False, max_files=-1,
                post_actions=False,
            )

        self.assertEqual(plans, [])
        self.assertEqual(stats["total"], 0)
        self.assertEqual(client.calls, [])
        execute.assert_called_once()
        self.assertIs(execute.call_args.args[0], organizer)
        self.assertEqual(execute.call_args.args[1], [])

    def test_positive_max_files_marks_preview_incomplete(self) -> None:
        videos = [
            GuangYaFile(
                f"video-{index}", f"Episode.{index:02d}.mkv", False,
                1024 * 1024 * 1024, parent_id="root",
            )
            for index in range(1, 4)
        ]
        client = self.RecordingTreeClient({"root": videos})
        scraper = type("Scraper", (), {
            "match": lambda _self, _name, _parent="", **_kwargs: MatchResult(
                tmdb_id="1", title="Example", year="2026", media_type="tv",
                confidence=1.0, status="matched", matched_by="test",
            )
        })()
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=scraper)

        with patch.object(
            organizer, "_build_plans",
            return_value=OrganizePlanningResult([], {}),
        ):
            _plans, stats = organizer.organize(
                "root", OrganizeRules(), dry_run=True, max_files=1,
            )

        self.assertEqual(stats["total"], 1)
        self.assertFalse(stats["scan_complete"])
        self.assertEqual(stats["scan_limited"], 1)
        self.assertEqual(stats["scan_limit_kind"], "max_files")

    def test_positive_max_files_blocks_cloud_writes(self) -> None:
        videos = [
            GuangYaFile(
                f"video-{index}", f"Episode.{index:02d}.mkv", False,
                1024 * 1024 * 1024, parent_id="root",
            )
            for index in range(1, 3)
        ]
        client = self.RecordingTreeClient({"root": videos})
        scraper = type("Scraper", (), {
            "match": lambda _self, _name, _parent="", **_kwargs: MatchResult(
                tmdb_id="1", title="Example", year="2026", media_type="tv",
                confidence=1.0, status="matched", matched_by="test",
            )
        })()
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=scraper)

        with patch("app.modules.organize.execute_organize_plans") as execute, self.assertRaisesRegex(
            RuntimeError, "文件数量上限"
        ):
            organizer.organize(
                "root", OrganizeRules(), dry_run=False, max_files=1, post_actions=False,
            )

        execute.assert_not_called()

    def test_cancelled_scan_does_not_read_root_directory(self) -> None:
        cancel_event = threading.Event()
        cancel_event.set()
        video = GuangYaFile("video", "Episode.01.mkv", False, 1024, parent_id="root")
        client = self.RecordingTreeClient({"root": [video]})
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, object()))

        plans, stats = organizer.organize(
            "root", OrganizeRules(), dry_run=True, cancel_event=cancel_event,
        )

        self.assertEqual(plans, [])
        self.assertEqual(client.calls, [])
        self.assertEqual(stats["stopped"], 1)
        self.assertEqual(stats["scan_dirs"], 0)
        self.assertEqual(stats["scan_list_dir_calls"], 0)

    def test_organize_depth_budget_marks_preview_incomplete(self) -> None:
        root = self._dir("d1", "一层", "root")
        second = self._dir("d2", "二层", "d1")
        client = self.RecordingTreeClient({"root": [root], "d1": [second], "d2": []})
        organizer = Organizer(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, object()), traversal_limits=(1, 10, 100)
        )

        plans, stats = organizer.organize("root", OrganizeRules(), dry_run=True)

        self.assertEqual(plans, [])
        self.assertEqual(client.calls, ["root", "d1"])
        self.assertFalse(stats["scan_complete"])
        self.assertEqual(stats["scan_limited"], 1)
        self.assertEqual(stats["scan_limit_kind"], "depth")
        self.assertEqual(stats["scan_dirs"], 2)
        self.assertTrue(any("安全上限" in item for item in stats["scan_errors"]))

    def test_organize_deduplicates_directory_ids_and_terminates_cycle(self) -> None:
        duplicate_a = self._dir("dup", "入口 A", "root")
        duplicate_b = self._dir("dup", "入口 B", "root")
        cycle = self._dir("root", "回到根目录", "dup")
        client = self.RecordingTreeClient({
            "root": [duplicate_a, duplicate_b],
            "dup": [cycle],
        })
        organizer = Organizer(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, object()), traversal_limits=(8, 10, 100)
        )

        _plans, stats = organizer.organize("root", OrganizeRules(), dry_run=True)

        self.assertEqual(client.calls, ["root", "dup"])
        self.assertTrue(stats["scan_complete"])
        self.assertEqual(stats["scan_limited"], 0)
        self.assertEqual(stats["scan_dirs"], 2)
        self.assertEqual(stats["scan_duplicate_dirs"], 2)

    def test_organize_entry_budget_fails_closed_before_cloud_writes(self) -> None:
        files = [
            GuangYaFile(f"f{index}", f"note-{index}.txt", False, 1, parent_id="root")
            for index in range(3)
        ]
        client = self.RecordingTreeClient({"root": files})
        organizer = Organizer(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, object()), traversal_limits=(8, 10, 2)
        )

        with patch("app.modules.organize.execute_organize_plans") as execute, self.assertRaisesRegex(
            RuntimeError, "扫描超过安全上限"
        ):
            organizer.organize(
                "root", OrganizeRules(), dry_run=False, require_complete_scan=True
            )

        execute.assert_not_called()

    def test_clean_empty_budget_aborts_without_deleting_directories(self) -> None:
        child = self._dir("child", "子目录", "root")
        grandchild = self._dir("grandchild", "孙目录", "child")
        client = self.RecordingTreeClient({
            "root": [child],
            "child": [grandchild],
            "grandchild": [],
        })
        organizer = Organizer(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, object()), traversal_limits=(1, 10, 100)
        )

        with patch(
            "app.modules.organize.execute_recycle_bin_delete"
        ) as recycle, self.assertRaisesRegex(RuntimeError, "扫描超过安全上限"):
            organizer.clean_empty_dirs("root")

        recycle.assert_not_called()
        self.assertEqual(client.calls, ["root", "child"])
