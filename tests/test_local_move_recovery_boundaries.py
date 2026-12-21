"""移动已发布与回滚占用之间的真实文件系统异常边界。"""
from __future__ import annotations

from typing import cast
from app.modules.scraper import TMDBScraper

import errno
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from app.repositories import local_media as local_media_repo
from app.modules.local_media_service import LocalMediaPostMoveError, LocalMediaService
from app.modules.local_move_transaction import LocalMoveError, LocalMoveTransaction
from app.modules.local_storage import LocalFilesystemAdapter
from app.modules.local_storage import move_entry_no_replace_at
from app.modules.scraper import MatchResult
from tests.support import IsolatedDatabaseTestCase
from tests.test_local_media_service import FakeScraper
from tests.test_local_move_transaction import Plan


class LocalMoveRecoveryBoundariesTests(IsolatedDatabaseTestCase):
    def test_mount_boundary_falls_back_to_verified_copy_when_devices_match(self):
        with tempfile.TemporaryDirectory() as raw:
            src, dst = Path(raw) / "source", Path(raw) / "library"
            src.mkdir()
            dst.mkdir()
            source, target = src / "Movie.mkv", dst / "Movie.mkv"
            source.write_bytes(b"media across mount boundary")
            plan = Plan(LocalFilesystemAdapter(src).snapshot(source), target)
            task_source_id = local_media_repo.create_local_media_source(
                name="mount-boundary", qb_profile="", qb_path_prefix="", local_root=str(src), owner="admin",
            )
            task_id, _ = local_media_repo.admit_local_media_task(
                task_source_id, "", str(source), owner="admin", trigger="manual",
            )
            self.assertTrue(LocalFilesystemAdapter.same_filesystem(source, target))

            def separate_mounts(origin, destination):
                if origin.parent.resolve() != destination.parent.resolve():
                    raise OSError(errno.EXDEV, "separate mounts of the same device")
                return move_entry_no_replace_at(origin, destination)

            with patch("app.modules.local_move_transaction.move_entry_no_replace_at", side_effect=separate_mounts):
                result = LocalMoveTransaction([src], [dst], task_id=task_id).execute([plan])
            self.assertTrue(result.moved[0].cross_filesystem)
            self.assertFalse(source.exists())
            self.assertEqual(target.read_bytes(), b"media across mount boundary")
            self.assertEqual(
                [(step["action"], step["status"]) for step in local_media_repo.list_local_media_operation_steps(task_id)],
                [("copy_verify_delete", "completed")],
            )

    def test_cross_filesystem_rollback_preserves_source_metadata_and_earlier_artifacts(self):
        for artifact in (False, True):
            with self.subTest(previous_artifact=artifact), tempfile.TemporaryDirectory() as raw:
                src, dst = Path(raw) / "source", Path(raw) / "library"
                src.mkdir()
                dst.mkdir()
                source, second = src / "A.mkv", src / "B.mkv"
                source.write_bytes(b"original")
                second.write_bytes(b"second")
                source.chmod(0o640)
                os.utime(source, ns=(1_000_000_000, 2_000_000_000))
                target = dst / source.name
                (dst / second.name).write_bytes(b"occupied")
                transaction = LocalMoveTransaction([src], [dst])
                previous = transaction._temporary_path(source, "rollback")
                if artifact:
                    previous.write_bytes(b"previous recovery copy")
                adapter = LocalFilesystemAdapter(src)
                plans = [Plan(adapter.snapshot(item), dst / item.name) for item in (source, second)]

                with patch.object(LocalFilesystemAdapter, "same_filesystem", return_value=False):
                    with self.assertRaises(LocalMoveError) as caught:
                        transaction.execute(plans)

                if artifact:
                    self.assertTrue(caught.exception.rollback_errors)
                    self.assertEqual(previous.read_bytes(), b"previous recovery copy")
                    self.assertEqual(target.read_bytes(), b"original")
                    self.assertFalse(source.exists())
                else:
                    self.assertEqual(caught.exception.rollback_errors, [])
                    self.assertEqual(source.read_bytes(), b"original")
                    self.assertEqual(source.stat().st_mtime_ns, 2_000_000_000)
                    self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o640)
                    self.assertFalse(target.exists())
                    self.assertFalse(previous.exists())

    def test_cross_filesystem_close_error_preserves_source_and_replaced_media(self):
        open_file = Path.open

        @contextmanager
        def fail_on_close(path):
            with open_file(path, "xb") as stream:
                yield stream
            raise OSError(errno.EIO, "close reported a late write error")

        for action, stage in (("move", "partial"), ("replace", "partial"), ("move", "rollback")):
            with self.subTest(action=action, stage=stage), tempfile.TemporaryDirectory() as raw:
                src, dst = Path(raw) / "source", Path(raw) / "library"
                src.mkdir()
                dst.mkdir()
                source, target = src / "Movie.mkv", dst / "Movie.mkv"
                source.write_bytes(b"original source")
                adapter = LocalFilesystemAdapter(src)
                plans = [Plan(adapter.snapshot(source), target, action=action)]
                expected_source = {source.name: b"original source"}
                expected_library = {}
                if action == "replace":
                    target.write_bytes(b"original library media")
                    expected_library[target.name] = b"original library media"
                if stage == "rollback":
                    second = src / "Other.mkv"
                    second.write_bytes(b"second source")
                    occupied = dst / second.name
                    occupied.write_bytes(b"existing destination")
                    plans.append(Plan(adapter.snapshot(second), occupied))
                    expected_source[second.name] = b"second source"
                    expected_library.update({target.name: b"original source", occupied.name: b"existing destination"})
                def open_with_fault(path, mode="r", *args, marker=f".mediaflux-{stage}-", **kwargs):
                    if mode == "xb" and marker in path.name:
                        return fail_on_close(path)
                    return open_file(path, mode, *args, **kwargs)

                with (
                    patch.object(LocalFilesystemAdapter, "same_filesystem", return_value=False),
                    patch.object(Path, "open", new=open_with_fault),
                    self.assertRaisesRegex(LocalMoveError, "close reported a late write error"),
                ):
                    LocalMoveTransaction([src], [dst]).execute(plans)

                self.assertEqual(
                    [{path.name: path.read_bytes() for path in root.iterdir()} for root in (src, dst)],
                    [expected_source, expected_library],
                )

    def test_manual_cross_disk_archive_preserves_source_if_target_changes_during_retirement(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            src, dst = root / "source", root / "library"
            src.mkdir()
            dst.mkdir()
            video = src / "Movie.2026.mkv"
            video.write_bytes(b"original source media")
            replacement = root / "external.mkv"
            replacement.write_bytes(b"independent library media")
            source_id = local_media_repo.create_local_media_source("retirement-target", "", "", str(src))
            local_media_repo.upsert_local_library_target(source_id, "movie", str(dst))
            service = LocalMediaService(scraper=cast(TMDBScraper, FakeScraper(MatchResult(
                tmdb_id="1", title="Movie", year="2026", media_type="movie", confidence=1.0,
            ))))
            self.addCleanup(service.close)

            with patch("app.modules.local_media_service.probe_local_media_profile", return_value=None):
                inspection = service.inspect_source("admin", source_id, video)
                inspection_id = inspection["inspection_id"]
                preview = service.preview("admin", inspection_id, "1", "movie")
                target = Path(preview["plans"][0]["target_path"])
                task_id = service.create_manual_task("admin", inspection_id, preview_digest=preview["preview_digest"])

                def replace_during_retirement(origin, destination):
                    move_entry_no_replace_at(origin, destination)
                    if ".mediaflux-retire-" in Path(destination).name:
                        self.assertEqual(target.read_bytes(), b"original source media")
                        replacement.replace(target)

                with (
                    patch.object(LocalFilesystemAdapter, "same_filesystem", return_value=False),
                    patch("app.modules.local_move_transaction.move_entry_no_replace_at",
                          side_effect=replace_during_retirement),
                ):
                    with self.assertRaises(LocalMediaPostMoveError):
                        service.execute_task("admin", task_id)

            self.assertEqual(target.read_bytes(), b"independent library media")
            task = local_media_repo.get_local_media_task(task_id)
            assert task is not None
            self.assertTrue(video.exists(), f"原视频已丢失，任务状态为 {task.status}")
            self.assertEqual(video.read_bytes(), b"original source media")
            self.assertEqual(list(src.iterdir()), [video])
            self.assertEqual(task.status, "requires_manual")
            steps = local_media_repo.list_local_media_operation_steps(task_id)
            self.assertEqual([(step["action"], step["status"]) for step in steps], [("copy_verify_delete", "failed")])
            self.assertEqual(local_media_repo.delete_local_media_tasks([task_id])["deleted"], 0)

    def test_identity_read_after_publication_restores_new_and_old_media(self):
        for action in ('move', 'replace'):
            for persistent in (False, True):
                with self.subTest(action=action, persistent=persistent), tempfile.TemporaryDirectory() as raw:
                    root = Path(raw)
                    src, dst = root / 'source', root / 'library'
                    src.mkdir(); dst.mkdir()
                    source, target = src / 'Movie.mkv', dst / 'Movie.mkv'
                    source.write_bytes(b'only-new-copy')
                    identity = source.stat()
                    if action == 'replace':
                        target.write_bytes(b'old-library-copy')
                    plan = Plan(LocalFilesystemAdapter(src).snapshot(source), target, action=action)
                    real_lstat = Path.lstat
                    faults = []

                    def fail_published_lstat(path, *args, **kwargs):
                        info = real_lstat(path, *args, **kwargs)
                        if ((persistent or not faults) and not source.exists()
                                and str(path).startswith('/proc/self/fd/')
                                and (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino)):
                            faults.append(True)
                            raise OSError(errno.EIO, 'injected post-publication identity read')
                        return info

                    with patch.object(Path, 'lstat', new=fail_published_lstat):
                        with self.assertRaises(LocalMoveError) as caught:
                            LocalMoveTransaction([src], [dst]).execute([plan])
                    self.assertTrue(faults)
                    if persistent:
                        self.assertTrue(caught.exception.rollback_errors)
                        self.assertEqual(target.read_bytes(), b'only-new-copy')
                    else:
                        self.assertEqual(caught.exception.rollback_errors, [])
                        self.assertEqual(source.read_bytes(), b'only-new-copy')
                        if action == 'replace':
                            self.assertEqual(target.read_bytes(), b'old-library-copy')
                        else:
                            self.assertFalse(target.exists())
                        self.assertEqual(list(dst.glob('.*.mediaflux-replaced-*')), [])

    def test_outer_service_records_rollback_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as raw:
            src, dst = Path(raw) / 'source', Path(raw) / 'library'
            src.mkdir(); dst.mkdir()
            source = src / 'Movie.2026.mkv'
            source.write_bytes(b'only-new-copy')
            identity = source.stat()
            source_id = local_media_repo.create_local_media_source(name='recovery-boundary', qb_profile='',
                qb_path_prefix='', local_root=str(src), owner='admin')
            local_media_repo.upsert_local_library_target(source_id, 'movie', str(dst), owner='admin')
            service = LocalMediaService(scraper=cast(TMDBScraper, FakeScraper(MatchResult(
                tmdb_id='1', title='Movie', year='2026', media_type='movie', confidence=1.0))))
            real_lstat = Path.lstat
            faults = []

            def fail_published_lstat(path, *args, **kwargs):
                info = real_lstat(path, *args, **kwargs)
                if (not faults and not source.exists() and str(path).startswith('/proc/self/fd/')
                        and (info.st_dev, info.st_ino) == (identity.st_dev, identity.st_ino)):
                    faults.append(True)
                    raise OSError(errno.EIO, 'injected one-shot identity failure')
                return info

            try:
                with patch('app.modules.local_media_service.probe_local_media_profile', return_value=None), \
                     patch.object(Path, 'lstat', new=fail_published_lstat):
                    inspection = service.inspect_source('admin', source_id, source)
                    preview = service.preview('admin', inspection['inspection_id'], '1', 'movie')
                    task_id = service.create_manual_task(
                        'admin', inspection['inspection_id'], preview_digest=preview['preview_digest'],
                    )
                    with self.assertRaises(LocalMoveError) as caught:
                        service.execute_task('admin', task_id)
            finally:
                service.close()
            self.assertEqual(faults, [True])
            self.assertEqual(caught.exception.rollback_errors, [])
            self.assertEqual(source.read_bytes(), b'only-new-copy')
            get_local_media_task_result = local_media_repo.get_local_media_task(task_id, owner='admin')
            assert get_local_media_task_result is not None
            self.assertEqual(get_local_media_task_result.status, 'failed')
            self.assertEqual([r['status'] for r in local_media_repo.list_local_media_operation_steps(
                task_id, owner='admin')], ['rolled_back'])

    def test_rollback_never_overwrites_source_created_after_precheck(self):
        for same_fs in (True, False):
            with self.subTest(same_fs=same_fs), tempfile.TemporaryDirectory() as raw:
                src, dst = Path(raw) / 'source', Path(raw) / 'library'
                src.mkdir(); dst.mkdir()
                source, second = src / 'A.mkv', src / 'B.mkv'
                source.write_bytes(b'original'); second.write_bytes(b'second')
                target = dst / 'A.mkv'
                (dst / 'B.mkv').write_bytes(b'occupied')
                adapter = LocalFilesystemAdapter(src)
                plans = [Plan(adapter.snapshot(p), dst / p.name) for p in (source, second)]
                txn = LocalMoveTransaction([src], [dst])
                injected = []

                def filesystem_probe(*args):
                    if txn._moved and not source.exists():
                        source.write_bytes(b'new-independent-download')
                        injected.append(True)
                    return same_fs

                with patch.object(LocalFilesystemAdapter, 'same_filesystem', side_effect=filesystem_probe):
                    with self.assertRaises(LocalMoveError) as caught:
                        txn.execute(plans)
                self.assertEqual(injected, [True])
                self.assertEqual(source.read_bytes(), b'new-independent-download')
                self.assertEqual(target.read_bytes(), b'original')
                self.assertTrue(caught.exception.rollback_errors)
                self.assertEqual(list(src.glob('.*.mediaflux-rollback-*')), [])

    def test_archive_and_rollback_preserve_entries_created_before_rename(self):
        for phase in ('retire', 'backup', 'restore'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as raw:
                src, dst = Path(raw) / 'source', Path(raw) / 'library'
                src.mkdir()
                dst.mkdir()
                source, target, old = src / 'new.mkv', dst / 'new.mkv', dst / 'old.mkv'
                second, occupied = src / 'second.mkv', dst / 'second.mkv'
                source.write_bytes(b'new media')
                old.write_bytes(b'original library media')
                txn = LocalMoveTransaction([src], [dst])
                backup = txn._temporary_path(old, 'replaced')
                contended_path = {
                    'retire': txn._temporary_path(source, 'retire'), 'backup': backup, 'restore': old,
                }[phase]
                storage = LocalFilesystemAdapter(src)
                plans = [Plan(storage.snapshot(source), target)]
                if phase != 'retire':
                    plans = [Plan(storage.snapshot(source), target, action='replace', retire_target=old)]
                if phase == 'restore':
                    second.write_bytes(b'second source')
                    occupied.write_bytes(b'existing destination')
                    plans.append(Plan(storage.snapshot(second), occupied))

                def occupy_before_move(move, origin, destination):
                    if Path(destination).parent.resolve() / Path(destination).name == contended_path:
                        if not contended_path.exists():
                            contended_path.write_bytes(b'independent media')
                    return move(origin, destination)

                real_replace = os.replace
                with patch.object(LocalFilesystemAdapter, 'same_filesystem', return_value=phase != 'retire'), \
                     patch('app.modules.local_move_transaction.os.replace',
                           side_effect=lambda a, b: occupy_before_move(real_replace, a, b)), \
                     patch('app.modules.local_move_transaction.move_entry_no_replace_at',
                           side_effect=lambda a, b: occupy_before_move(move_entry_no_replace_at, a, b)):
                    with self.assertRaises(LocalMoveError) as caught:
                        txn.execute(plans)
                self.assertEqual(contended_path.read_bytes(), b'independent media')
                self.assertEqual(source.read_bytes(), b'new media')
                self.assertFalse(target.exists())
                if phase == 'restore':
                    self.assertTrue(caught.exception.rollback_errors)
                    self.assertEqual(backup.read_bytes(), b'original library media')
                    self.assertEqual(second.read_bytes(), b'second source')
                    self.assertEqual(occupied.read_bytes(), b'existing destination')
                else:
                    self.assertFalse(caught.exception.rollback_errors)
                    self.assertEqual(old.read_bytes(), b'original library media')

    def test_rollback_requires_the_original_identity_when_target_is_missing(self):
        for original_restored in (True, False):
            with self.subTest(original_restored=original_restored), tempfile.TemporaryDirectory() as raw:
                src, dst = Path(raw) / 'source', Path(raw) / 'library'
                src.mkdir()
                dst.mkdir()
                source, second = src / 'first.mkv', src / 'second.mkv'
                target, occupied = dst / source.name, dst / second.name
                relocated = dst / 'relocated.mkv'
                source.write_bytes(b'original media')
                second.write_bytes(b'second source')
                occupied.write_bytes(b'occupied')
                task_source = local_media_repo.create_local_media_source(
                    name=f'missing-rollback-target-{original_restored}',
                    qb_profile='', qb_path_prefix='', local_root=str(src),
                )
                task_id, _ = local_media_repo.admit_local_media_task(task_source, '', str(src), trigger='manual')
                txn = LocalMoveTransaction([src], [dst], task_id=task_id)
                snapshot = LocalFilesystemAdapter(src).snapshot
                move_one = txn._move_one

                def move_with_external_change(plan, index):
                    if index == 2:
                        target.rename(source if original_restored else relocated)
                        if not original_restored:
                            source.write_bytes(b'new download')
                    return move_one(plan, index)

                with patch.object(txn, '_move_one', side_effect=move_with_external_change):
                    with self.assertRaises(LocalMoveError) as caught:
                        txn.execute([Plan(snapshot(source), target), Plan(snapshot(second), occupied)])
                steps = local_media_repo.list_local_media_operation_steps(task_id)
                self.assertFalse(target.exists())
                self.assertEqual(source.read_bytes(), b'original media' if original_restored else b'new download')
                self.assertEqual(steps[0]['status'], 'rolled_back' if original_restored else 'failed')
                self.assertEqual(bool(caught.exception.rollback_errors), not original_restored)
                if not original_restored:
                    self.assertEqual(relocated.read_bytes(), b'original media')

    def test_cross_filesystem_identity_failure_keeps_source_and_restores_old_target(self):
        for action in ('move', 'replace'):
            with self.subTest(action=action), tempfile.TemporaryDirectory() as raw:
                src, dst = Path(raw) / 'source', Path(raw) / 'library'
                src.mkdir(); dst.mkdir()
                source, target = src / 'Movie.mkv', dst / 'Movie.mkv'
                source.write_bytes(b'original-copy-source')
                if action == 'replace':
                    target.write_bytes(b'old-library-copy')
                plan = Plan(LocalFilesystemAdapter(src).snapshot(source), target, action=action)
                txn = LocalMoveTransaction([src], [dst])
                real_require = txn._require_identity
                faults = []

                def fail_target_read(path, expected, *, label):
                    if label == '事务目标' and not faults:
                        self.assertTrue(source.exists())
                        self.assertEqual(target.read_bytes(), b'original-copy-source')
                        faults.append(True)
                        raise OSError(errno.EIO, 'injected copy-publication identity failure')
                    return real_require(path, expected, label=label)

                with patch.object(LocalFilesystemAdapter, 'same_filesystem', return_value=False), \
                     patch.object(txn, '_require_identity', side_effect=fail_target_read):
                    with self.assertRaises(LocalMoveError) as caught:
                        txn.execute([plan])
                self.assertEqual(faults, [True])
                self.assertEqual(caught.exception.rollback_errors, [])
                self.assertEqual(source.read_bytes(), b'original-copy-source')
                if action == 'replace':
                    self.assertEqual(target.read_bytes(), b'old-library-copy')
                else:
                    self.assertFalse(target.exists())
                self.assertEqual(list(dst.glob('.*.mediaflux-*')), [])
