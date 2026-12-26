from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from app import database
from app.modules.backup import (
    BackupError,
    create_backup,
    recover_pending_restore,
    restore_backup,
    runtime_lifecycle_guard,
    verify_backup,
)
from app.modules.process_lock import CrossProcessLock
from app.runtime_paths import RuntimePaths


HISTORY_TABLE = (
    "CREATE TABLE organize_log(id INTEGER PRIMARY KEY, source TEXT, original_path TEXT, "
    "new_path TEXT, status TEXT, created_at TEXT)"
)


def create_history_db(path: Path) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(HISTORY_TABLE)


def make_paths(root: Path) -> RuntimePaths:
    return RuntimePaths(
        program_dir=root / "program",
        data_dir=root / "data",
        config_dir=root / "config",
        cache_dir=root / "cache",
        log_dir=root / "logs",
        strm_dir=root / "strm",
        trash_dir=root / "trash",
    )


# Both exec generations install their own stdlib guard before tests/app import.
_LIFECYCLE_EXEC_BOOTSTRAP = r"""
import os
from pathlib import Path
import socket
import sys
sys.dont_write_bytecode = True
root = Path(sys.argv[1]).resolve()
for key in list(os.environ):
    if key.startswith(('MEDIAFLUX_', 'ENV_WEB_', 'WEB_', 'APP_ENV', 'AGENT_', 'PYTHON')):
        os.environ.pop(key)
os.environ.update(
    MEDIAFLUX_DATA_DIR=str(root / 'data'),
    MEDIAFLUX_CONFIG_DIR=str(root / 'config'),
    MEDIAFLUX_CACHE_DIR=str(root / 'cache'),
    MEDIAFLUX_LOG_DIR=str(root / 'logs'),
    MEDIAFLUX_STRM_DIR=str(root / 'strm'),
    MEDIAFLUX_DISABLE_FILE_LOGGING='1', MEDIAFLUX_CONTAINER='1',
    AGENT_LLM_ENABLED='0', APP_ENV='production',
)
assert not any(n == 'app' or n.startswith('app.') for n in sys.modules)
def audit(event, args):
    if event in ('socket.connect', 'socket.bind', 'socket.sendto', 'socket.sendmsg') and args[0].family != socket.AF_UNIX:
        raise AssertionError('exec inet denied')
    if event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo'):
        raise AssertionError('exec DNS denied')
sys.addaudithook(audit)
with socket.socket() as probe:
    for action in (lambda: socket.getaddrinfo('localhost', 80), lambda: probe.bind(('127.0.0.1', 0))):
        try:
            action()
        except AssertionError:
            pass
        else:
            raise AssertionError('missing exec guard')
print('EXEC_GUARD_VERIFIED', os.getpid(), flush=True)
"""

_LIFECYCLE_RESTORE_SCRIPT = _LIFECYCLE_EXEC_BOOTSTRAP + r"""
import tests
import asyncio
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from app import config, database as db
from app.modules import backup, media_proxy
from app.runtime_paths import RuntimePaths

root = Path(sys.argv[1])
archive = Path(sys.argv[2])
stop_succeeds = sys.argv[3] == "1"
paths = RuntimePaths(root / "program", root / "data", root / "config", root / "cache", root / "logs", root / "strm", root / "trash")
from tests.support import initialized_web_runtime
import atexit
os.environ['ENV_WEB_PASSWORD'] = 'lifecycle-fixture-password'
installation = initialized_web_runtime(paths)
installation.__enter__()
atexit.register(installation.__exit__, None, None, None)
assert Path(config.__file__).resolve().is_relative_to(Path.cwd())
db.kv_set("audit.restore_boundary", "archived-state")
backup.create_backup(paths, output=archive)
db.kv_set("audit.restore_boundary", "live-before-stop")

started = threading.Event()
release = threading.Event()
worker_errors = []
worker = None

def write_after_stop_timeout():
    started.set()
    if not release.wait(20):
        worker_errors.append("worker release timeout")
        return
    db.kv_set("audit.restore_boundary", "late-worker-write")

def start_workers():
    global worker
    worker = threading.Thread(target=write_after_stop_timeout, daemon=True)
    worker.start()
    assert started.wait(5)

def stop_workers():
    if not stop_succeeds:
        return False
    release.set()
    worker.join(5)
    return not worker.is_alive()

class FakeProxyManager:
    async def start(self):
        return None
    async def stop(self):
        return None

import app.main as main
async def exercise():
    with (
        patch.object(main, "start_background_services", side_effect=start_workers),
        patch.object(main, "stop_background_services", side_effect=stop_workers),
        patch.object(media_proxy, "get_media_proxy_manager", return_value=FakeProxyManager()),
        patch.object(media_proxy, "start_signed_media_probe_runtime"),
        patch.object(media_proxy, "shutdown_signed_media_probe_runtime", return_value=True),
    ):
        async with main.app.router.lifespan_context(main.app):
            assert worker.is_alive()

asyncio.run(exercise())
main.app.state.release_startup_lifecycle_guard()
main.app.state.release_startup_lifecycle_guard()
restore_script = sys.argv[4] + r'''
import tests
import sys
from pathlib import Path
from app.modules.backup import BackupError, restore_backup
from app.runtime_paths import RuntimePaths
root = Path(sys.argv[1])
paths = RuntimePaths(root / "program", root / "data", root / "config", root / "cache", root / "logs", root / "strm", root / "trash")
try:
    restore_backup(paths, Path(sys.argv[2]))
except BackupError as exc:
    if "服务正在运行" not in str(exc):
        raise
    print("restore blocked by live lifecycle")
    raise SystemExit(27)
print("restore succeeded")
'''
restored = subprocess.run([sys.executable, "-B", "-c", restore_script, str(root), str(archive)], capture_output=True, text=True, timeout=30)
assert "EXEC_GUARD_VERIFIED" in restored.stdout, restored.stdout + restored.stderr
if stop_succeeds:
    assert restored.returncode == 0, restored.stdout + restored.stderr
    assert db.kv_get("audit.restore_boundary") == "archived-state"
else:
    assert restored.returncode == 27, restored.stdout + restored.stderr
    assert worker.is_alive()
    release.set()
    worker.join(5)
    assert not worker.is_alive()
    assert not worker_errors, worker_errors
    assert db.kv_get("audit.restore_boundary") == "late-worker-write"
"""


class BackupTests(unittest.TestCase):
    def _run_lifecycle_restore_case(self, root: Path, *, stop_succeeds: bool) -> Path:
        archive = root / "synthetic-backup.zip"
        completed = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                _LIFECYCLE_RESTORE_SCRIPT,
                str(root),
                str(archive),
                "1" if stop_succeeds else "0",
                _LIFECYCLE_EXEC_BOOTSTRAP,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("EXEC_GUARD_VERIFIED", completed.stdout)
        return archive

    def test_failed_stop_keeps_restore_blocked_until_old_writer_process_exits(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = self._run_lifecycle_restore_case(root, stop_succeeds=False)
            paths = make_paths(root)
            previous_path = database.DB_PATH
            previous_test_mode = database._configured_test_mode
            try:
                database.configure_database(paths.database_path, test_mode=True)
                self.assertEqual(database.kv_get("audit.restore_boundary"), "late-worker-write")
                restore_backup(paths, archive)
                database.configure_database(paths.database_path, test_mode=True)
                self.assertEqual(database.kv_get("audit.restore_boundary"), "archived-state")
            finally:
                database.configure_database(previous_path, test_mode=previous_test_mode)

    def test_successful_lifespan_stop_releases_restore_guard(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._run_lifecycle_restore_case(root, stop_succeeds=True)

    def test_inconsistent_snapshot_preserves_last_verified_archive(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()
            create_history_db(paths.database_path)
            archive = create_backup(paths)
            previous = archive.read_bytes()
            with closing(sqlite3.connect(paths.database_path)) as connection:
                connection.execute("PRAGMA foreign_keys=OFF")
                connection.execute("CREATE TABLE child(parent REFERENCES organize_log(id))")
                connection.execute("INSERT INTO child VALUES (42)")
                connection.commit()
            for output in (archive, None):
                with self.subTest(output=output), self.assertRaisesRegex(BackupError, "完整性校验失败"):
                    create_backup(paths, output=output)
            self.assertEqual(list(paths.backup_dir.glob("*.zip")), [archive])
            self.assertEqual(archive.read_bytes(), previous)
            self.assertEqual(verify_backup(archive).entries[0]["name"], "database/mediaflux.db")

    def test_create_backup_rejects_authoritative_runtime_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()
            create_history_db(paths.database_path)
            paths.env_file.write_text("WEB_PORT=1258\n", encoding="utf-8")
            paths.token_file.write_text('{"token":"keep"}', encoding="utf-8")

            for target in (
                paths.database_path,
                paths.env_file,
                paths.token_file,
            ):
                with self.subTest(target=target.name):
                    original = target.read_bytes()
                    with self.assertRaisesRegex(
                        BackupError,
                        "备份输出不能覆盖 MediaFlux 运行文件",
                    ):
                        create_backup(paths, output=target)
                    self.assertEqual(target.read_bytes(), original)

    @unittest.skipUnless(os.name == "posix", "文件别名验证仅在 POSIX 环境执行")
    def test_create_backup_rejects_runtime_file_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = make_paths(root)
            paths.ensure_writable_dirs()
            paths.env_file.write_text("WEB_PORT=1258\n", encoding="utf-8")

            symlink = root / "config-alias.zip"
            symlink.symlink_to(paths.env_file)
            hardlink = root / "config-hardlink.zip"
            os.link(paths.env_file, hardlink)

            for target in (symlink, hardlink):
                with self.subTest(target=target.name):
                    with self.assertRaisesRegex(
                        BackupError,
                        "备份输出不能覆盖 MediaFlux 运行文件",
                    ):
                        create_backup(paths, output=target)
            self.assertEqual(
                paths.env_file.read_text(encoding="utf-8"),
                "WEB_PORT=1258\n",
            )

    def test_create_app_recovers_pending_restore_before_reading_session_secret(self) -> None:
        from tests.support import initialized_web_runtime
        self.enterContext(initialized_web_runtime())
        from app import main

        events: list[str] = []

        @contextmanager
        def lifecycle_guard(_paths):
            events.append("lock")
            yield

        with patch(
            "app.modules.backup.runtime_lifecycle_guard",
            side_effect=lifecycle_guard,
        ), patch(
            "app.modules.backup.recover_pending_restore",
            side_effect=lambda *_args, **_kwargs: events.append("recover") or True,
        ), patch.object(
            main,
            "_secret_key",
            side_effect=lambda: events.append("secret") or "test-secret",
        ):
            main.create_app(start_background=False)

        self.assertLess(events.index("recover"), events.index("secret"))

    def test_background_app_holds_startup_lifecycle_until_lifespan_or_launcher_releases(self) -> None:
        from tests.support import initialized_web_runtime
        self.enterContext(initialized_web_runtime())
        from app import main

        events: list[str] = []

        @contextmanager
        def lifecycle_guard(_paths):
            events.append("enter")
            try:
                yield
            finally:
                events.append("exit")

        with patch(
            "app.modules.backup.runtime_lifecycle_guard",
            side_effect=lifecycle_guard,
        ), patch(
            "app.modules.backup.recover_pending_restore",
            return_value=False,
        ), patch.object(main, "_secret_key", return_value="test-secret"):
            app = main.create_app(start_background=True)
            self.assertEqual(events, ["enter"])
            app.state.release_startup_lifecycle_guard()
            app.state.release_startup_lifecycle_guard()

        self.assertEqual(events, ["enter", "exit"])

    def test_background_app_releases_startup_guard_when_late_construction_fails(self) -> None:
        from tests.support import initialized_web_runtime
        self.enterContext(initialized_web_runtime())
        from app import main

        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()
            self.enterContext(initialized_web_runtime(paths))
            with patch.object(main.config, "PATHS", paths), patch.object(
                main, "_secret_key", return_value="test-secret"
            ), patch.object(
                main,
                "FastAPI",
                side_effect=RuntimeError("late app construction failure"),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "late app construction failure"
                ):
                    main.create_app(start_background=True)

            # 工厂失败发生在进入 ASGI lifespan 之前，真实文件锁也必须已释放。
            lock = CrossProcessLock("runtime-lifecycle", directory=paths.data_dir)
            try:
                self.assertTrue(lock.acquire(blocking=False))
            finally:
                lock.release()

    def test_normal_startup_guard_unregisters_atexit_callback_when_released(self) -> None:
        from tests.support import initialized_web_runtime
        self.enterContext(initialized_web_runtime())
        from app import main

        @contextmanager
        def lifecycle_guard(_paths):
            yield

        with patch(
            "app.modules.backup.runtime_lifecycle_guard",
            side_effect=lifecycle_guard,
        ), patch(
            "app.modules.backup.recover_pending_restore",
            return_value=False,
        ), patch.object(
            main, "_secret_key", return_value="test-secret"
        ), patch.object(
            main.atexit, "register"
        ) as register, patch.object(
            main.atexit, "unregister"
        ) as unregister:
            app = main.create_app(start_background=True)
            callback = app.state.release_startup_lifecycle_guard
            register.assert_called_once_with(callback)
            callback()
            callback()

        unregister.assert_called_once_with(callback)

    def test_runtime_lifecycle_is_reentrant_within_process_but_keeps_file_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()

            with runtime_lifecycle_guard(paths):
                with runtime_lifecycle_guard(paths):
                    contender = CrossProcessLock(
                        "runtime-lifecycle", directory=paths.data_dir
                    )
                    self.assertFalse(contender.acquire(blocking=False))
                contender = CrossProcessLock(
                    "runtime-lifecycle", directory=paths.data_dir
                )
                self.assertFalse(contender.acquire(blocking=False))

            contender = CrossProcessLock(
                "runtime-lifecycle", directory=paths.data_dir
            )
            self.assertTrue(contender.acquire(blocking=False))
            contender.release()

    def test_restore_refuses_while_runtime_lifecycle_is_held(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()
            create_history_db(paths.database_path)
            archive = create_backup(paths)

            with runtime_lifecycle_guard(paths):
                with self.assertRaisesRegex(BackupError, "服务正在运行"):
                    restore_backup(paths, archive)

    def test_create_backup_waits_for_shared_backup_restore_operation_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()
            create_history_db(paths.database_path)
            held = CrossProcessLock("backup-restore", directory=paths.data_dir)
            self.assertTrue(held.acquire(blocking=False))
            finished = threading.Event()
            result: list[Path] = []

            def run() -> None:
                result.append(create_backup(paths))
                finished.set()

            thread = threading.Thread(target=run)
            thread.start()
            try:
                time.sleep(0.05)
                self.assertFalse(finished.is_set())
            finally:
                held.release()
            thread.join(2)

            self.assertFalse(thread.is_alive())
            self.assertTrue(finished.is_set())
            self.assertTrue(result[0].is_file())

    def test_pending_restore_uses_fixed_lifecycle_config_backup_lock_order(self) -> None:
        from app.modules import backup as backup_module

        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            events: list[str] = []

            @contextmanager
            def guard(label: str):
                events.append(f"{label}-enter")
                try:
                    yield
                finally:
                    events.append(f"{label}-exit")

            with patch.object(
                backup_module,
                "_exclusive_runtime_lifecycle_guard",
                side_effect=lambda _paths: guard("lifecycle"),
            ), patch.object(
                backup_module,
                "config_snapshot_guard",
                side_effect=lambda _paths: guard("config"),
            ), patch.object(
                backup_module,
                "_backup_operation_guard",
                side_effect=lambda _paths: guard("backup"),
            ):
                self.assertFalse(recover_pending_restore(paths))

        self.assertEqual(
            events,
            [
                "lifecycle-enter",
                "config-enter",
                "backup-enter",
                "backup-exit",
                "config-exit",
                "lifecycle-exit",
            ],
        )

    def test_config_publish_waits_until_database_and_env_backup_snapshot_complete(self) -> None:
        from app import config as app_config
        from app.modules import backup as backup_module

        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()
            connection = sqlite3.connect(paths.database_path)
            connection.execute(HISTORY_TABLE)
            connection.execute("CREATE TABLE sample(value TEXT)")
            connection.execute("INSERT INTO sample VALUES ('old')")
            connection.commit()
            connection.close()
            paths.env_file.write_text("BACKUP_LOCK_TEST='old' # mediaflux-literal\n", encoding="utf-8")
            expected = paths.env_file.read_bytes()
            snapshot_started = threading.Event()
            release_snapshot = threading.Event()
            database_write_started = threading.Event()
            guard_attempted = threading.Event()
            config_finished = threading.Event()
            worker_errors = []
            archive_paths: list[Path] = []
            original_snapshot = backup_module._sqlite_backup_file

            def slow_snapshot(*args, **kwargs):
                snapshot_started.set()
                self.assertTrue(release_snapshot.wait(2))
                return original_snapshot(*args, **kwargs)

            def run_backup() -> None:
                archive_paths.append(create_backup(paths, reason="consistent"))

            def publish_config() -> None:
                try:
                    guard_attempted.set()
                    with app_config.runtime_config_publication({"BACKUP_LOCK_TEST": "new"}):
                        writer = sqlite3.connect(paths.database_path, timeout=2)
                        try:
                            writer.execute("UPDATE sample SET value='new'")
                            database_write_started.set()
                            app_config.update_runtime_env_file(
                                paths.env_file,
                                {"BACKUP_LOCK_TEST": "new"},
                                expected=expected,
                            )
                            writer.commit()
                        finally:
                            writer.close()
                    config_finished.set()
                except BaseException as exc:
                    worker_errors.append(exc)

            previous = os.environ.pop("BACKUP_LOCK_TEST", None)
            from tests.support import isolated_test_database
            from app.agent.feature_gate import initialize_runtime_fence
            try:
                with isolated_test_database(), patch.object(app_config, "_cache", None), patch.object(app_config, "PATHS", paths), patch.object(
                    app_config, "ENV_FILE", paths.env_file
                ), patch.object(
                    app_config, "_STARTUP_ENV_OVERRIDES", frozenset()
                ), patch.object(
                    backup_module, "_sqlite_backup_file", side_effect=slow_snapshot
                ):
                    database.configure_database(paths.database_path, test_mode=True)
                    database.init_db()
                    initialize_runtime_fence()
                    backup_thread = threading.Thread(target=run_backup)
                    backup_thread.start()
                    config_thread = threading.Thread(target=publish_config)
                    try:
                        self.assertTrue(snapshot_started.wait(2))
                        config_thread.start()
                        self.assertTrue(guard_attempted.wait(2))
                        self.assertFalse(database_write_started.is_set())
                        self.assertFalse(config_finished.is_set())
                    finally:
                        release_snapshot.set()
                        backup_thread.join(2)
                        if config_thread.ident is not None:
                            config_thread.join(2)
            finally:
                if previous is None:
                    os.environ.pop("BACKUP_LOCK_TEST", None)
                else:
                    os.environ["BACKUP_LOCK_TEST"] = previous

            self.assertFalse(backup_thread.is_alive())
            self.assertFalse(config_thread.is_alive())
            self.assertEqual(worker_errors, [])
            self.assertTrue(config_finished.is_set())
            with zipfile.ZipFile(archive_paths[0]) as archive:
                self.assertEqual(archive.read("config/user.env"), expected)
                archived_database = Path(directory) / "archived.db"
                archived_database.write_bytes(archive.read("database/mediaflux.db"))
            archived = sqlite3.connect(archived_database)
            try:
                self.assertEqual(
                    archived.execute("SELECT value FROM sample").fetchone()[0],
                    "old",
                )
            finally:
                archived.close()
            self.assertIn("BACKUP_LOCK_TEST='new'", paths.env_file.read_text(encoding="utf-8"))
            live = sqlite3.connect(paths.database_path)
            try:
                self.assertEqual(live.execute("SELECT value FROM sample").fetchone()[0], "new")
            finally:
                live.close()

    def test_create_verify_and_restore_preserves_sqlite_env_and_token(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = make_paths(root)
            paths.ensure_writable_dirs()
            connection = sqlite3.connect(paths.database_path)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(f"PRAGMA user_version={database.SCHEMA_VERSION}")
            connection.execute(HISTORY_TABLE)
            connection.execute("CREATE TABLE sample(value TEXT)")
            connection.execute("INSERT INTO sample VALUES ('before')")
            connection.commit()
            paths.env_file.write_text("WEB_PORT=12370\n", encoding="utf-8")
            paths.token_file.write_text('{"token":"secret"}', encoding="utf-8")
            generation = paths.token_file.with_name(".guangya_token.json.generation")
            generation.write_text("4", encoding="utf-8")

            archive = create_backup(paths, reason="unit", source_connection=connection)
            manifest = verify_backup(archive)
            self.assertEqual(
                manifest.payload["database_schema_version"],
                database.SCHEMA_VERSION,
            )
            self.assertEqual(len(manifest.entries), 4)

            connection.close()
            sqlite3.connect(paths.database_path).execute("DROP TABLE sample").connection.close()
            paths.env_file.write_text("WEB_PORT=9999\n", encoding="utf-8")
            paths.token_file.unlink()
            generation.write_text("17", encoding="utf-8")

            restored = restore_backup(paths, archive)
            self.assertEqual(restored.payload["format_version"], 3)
            self.assertEqual(paths.env_file.read_text(encoding="utf-8"), "WEB_PORT=12370\n")
            self.assertEqual(json.loads(paths.token_file.read_text(encoding="utf-8"))["token"], "secret")
            self.assertEqual(generation.read_text(encoding="utf-8"), "4")
            check = sqlite3.connect(paths.database_path)
            try:
                self.assertEqual(check.execute("SELECT value FROM sample").fetchone()[0], "before")
            finally:
                check.close()

    def test_restore_rejects_future_schema_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = make_paths(root / "source")
            source.ensure_writable_dirs()
            source_db = sqlite3.connect(source.database_path)
            source_db.execute(
                f"PRAGMA user_version={database.SCHEMA_VERSION + 1}"
            )
            source_db.execute(HISTORY_TABLE)
            source_db.execute("CREATE TABLE future_data(value TEXT)")
            source_db.execute("INSERT INTO future_data VALUES ('future')")
            source_db.commit()
            source_db.close()
            archive = create_backup(source)

            target = make_paths(root / "target")
            target.ensure_writable_dirs()
            target_db = sqlite3.connect(target.database_path)
            target_db.execute("CREATE TABLE current_data(value TEXT)")
            target_db.execute("INSERT INTO current_data VALUES ('keep')")
            target_db.commit()
            target_db.close()
            target.env_file.write_text("WEB_PORT=1258\n", encoding="utf-8")

            with self.assertRaisesRegex(BackupError, "已拒绝降级恢复"):
                restore_backup(target, archive)

            check = sqlite3.connect(target.database_path)
            try:
                self.assertEqual(
                    check.execute("SELECT value FROM current_data").fetchone()[0],
                    "keep",
                )
                self.assertIsNone(
                    check.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='future_data'"
                    ).fetchone()
                )
            finally:
                check.close()
            self.assertEqual(
                target.env_file.read_text(encoding="utf-8"),
                "WEB_PORT=1258\n",
            )

    def test_restore_rejects_partial_archive_without_touching_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = make_paths(root / "source")
            source.ensure_writable_dirs()
            source.env_file.write_text("WEB_PORT=9999\n", encoding="utf-8")
            archive = create_backup(source)
            self.assertEqual(
                [entry["name"] for entry in verify_backup(archive).entries],
                ["config/user.env"],
            )

            target = make_paths(root / "target")
            target.ensure_writable_dirs()
            target_db = sqlite3.connect(target.database_path)
            target_db.execute("CREATE TABLE current_data(value TEXT)")
            target_db.execute("INSERT INTO current_data VALUES ('keep')")
            target_db.commit()
            target_db.close()
            target.env_file.write_text("WEB_PORT=1258\n", encoding="utf-8")

            with self.assertRaisesRegex(BackupError, "完整恢复要求备份包含数据库"):
                restore_backup(target, archive)

            check = sqlite3.connect(target.database_path)
            try:
                self.assertEqual(
                    check.execute("SELECT value FROM current_data").fetchone()[0],
                    "keep",
                )
            finally:
                check.close()
            self.assertEqual(
                target.env_file.read_text(encoding="utf-8"),
                "WEB_PORT=1258\n",
            )

    def test_verify_rejects_hash_tampering_and_extra_paths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = make_paths(root)
            paths.ensure_writable_dirs()
            create_history_db(paths.database_path)
            archive = create_backup(paths)
            with zipfile.ZipFile(archive, "a") as handle:
                handle.writestr("unexpected.txt", b"bad")
            with self.assertRaises(BackupError):
                verify_backup(archive)

    def test_restore_rejects_symlink_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_paths = make_paths(root / "source")
            source_paths.ensure_writable_dirs()
            create_history_db(source_paths.database_path)
            source_paths.env_file.write_text("WEB_PORT=12370\n", encoding="utf-8")
            archive = create_backup(source_paths)

            target_paths = make_paths(root / "target")
            target_paths.ensure_writable_dirs()
            real = root / "outside.env"
            real.write_text("safe", encoding="utf-8")
            try:
                target_paths.env_file.symlink_to(real)
            except OSError:
                self.skipTest("环境不支持创建符号链接")
            if not target_paths.env_file.is_symlink():
                self.skipTest("环境未生成真实符号链接")
            with self.assertRaises(BackupError):
                restore_backup(target_paths, archive)
            self.assertEqual(real.read_text(encoding="utf-8"), "safe")

    def test_restore_reads_verified_archive_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trusted = make_paths(root / "trusted")
            trusted.ensure_writable_dirs()
            create_history_db(trusted.database_path)
            trusted.env_file.write_text("WEB_PORT=12370\n", encoding="utf-8")
            trusted_archive = create_backup(trusted)

            replacement = make_paths(root / "replacement")
            replacement.ensure_writable_dirs()
            create_history_db(replacement.database_path)
            replacement.env_file.write_text("WEB_PORT=9999\n", encoding="utf-8")
            replacement_archive = create_backup(replacement)

            target = make_paths(root / "target")
            target.ensure_writable_dirs()
            target.env_file.write_text("WEB_PORT=1\n", encoding="utf-8")

            real_zip_file = zipfile.ZipFile
            trusted_reader = real_zip_file(trusted_archive)
            replacement_reader = real_zip_file(replacement_archive)
            try:
                with patch(
                    "app.modules.backup.zipfile.ZipFile",
                    side_effect=(trusted_reader, replacement_reader),
                ) as archive_open:
                    restore_backup(target, trusted_archive)
                self.assertEqual(archive_open.call_count, 1)
                self.assertEqual(
                    target.env_file.read_text(encoding="utf-8"),
                    "WEB_PORT=12370\n",
                )
            finally:
                trusted_reader.close()
                replacement_reader.close()

    def test_hot_journal_restore_preserves_content_and_recovers_each_phase(self) -> None:
        for phase in ("complete", "prepared", "committed"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, target = make_paths(root / "source"), make_paths(root / "target")
                for paths, value, port in ((source, "new", 12370), (target, "old", 1)):
                    paths.ensure_writable_dirs()
                    with closing(sqlite3.connect(paths.database_path)) as conn, conn:
                        conn.execute(HISTORY_TABLE)
                        conn.execute("CREATE TABLE sample(value TEXT)")
                        conn.executemany("INSERT INTO sample VALUES (?)", [(value + "x" * 8000,)] * 200)
                    paths.env_file.write_text(f"WEB_PORT={port}\n", encoding="utf-8")
                    paths.token_file.write_text(json.dumps({"token": value}), encoding="utf-8")
                archive = create_backup(source)

                # 小缓存强制未提交页落盘；进程直接退出，留下真正需要回滚的热日志。
                crash = subprocess.run(
                    [sys.executable, "-B", "-c", """
import os, sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.execute('PRAGMA journal_mode=DELETE')
conn.execute('PRAGMA cache_size=5')
conn.execute('BEGIN IMMEDIATE')
conn.execute("UPDATE sample SET value='uncommitted-' || value")
os._exit(0)
""", str(target.database_path)],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(crash.returncode, 0, crash.stdout + crash.stderr)
                sqlite_journal = Path(str(target.database_path) + "-journal")
                original_journal = sqlite_journal.read_bytes()
                self.assertEqual(original_journal[:8], bytes.fromhex("d9d505f920a163d7"))

                restore_journal = target.data_dir / ".mediaflux-restore.journal.json"
                real_replace = os.replace

                def replace_then_interrupt(source_path, destination_path):
                    result = real_replace(source_path, destination_path)
                    if Path(destination_path) == target.database_path and Path(source_path).name.endswith(".tmp"):
                        raise KeyboardInterrupt("simulated power loss after database publication")
                    return result

                if phase == "complete":
                    restore_backup(target, archive)
                else:
                    interruption = (
                        patch("app.modules.backup.os.replace", side_effect=replace_then_interrupt)
                        if phase == "prepared" else patch(
                            "app.modules.backup._recover_committed",
                            side_effect=KeyboardInterrupt("simulated cleanup interruption"),
                        )
                    )
                    with interruption, self.assertRaises(KeyboardInterrupt):
                        restore_backup(target, archive)
                    self.assertEqual(json.loads(restore_journal.read_text(encoding="utf-8"))["phase"], phase)
                    self.assertEqual(sqlite_journal.read_bytes(), original_journal)
                    self.assertTrue(recover_pending_restore(target))

                retained_journal = sqlite_journal.exists()
                if phase == "prepared":
                    self.assertEqual(sqlite_journal.read_bytes(), original_journal)
                expected_value, expected_port = ("old", 1) if phase == "prepared" else ("new", 12370)
                with closing(sqlite3.connect(target.database_path)) as check:
                    self.assertEqual(check.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 200)
                    self.assertEqual(check.execute(
                        "SELECT COUNT(*) FROM sample WHERE value=?", (expected_value + "x" * 8000,),
                    ).fetchone()[0], 200)
                    self.assertEqual(check.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(retained_journal, phase == "prepared")
                self.assertEqual(target.env_file.read_text(encoding="utf-8"), f"WEB_PORT={expected_port}\n")
                self.assertEqual(json.loads(target.token_file.read_text(encoding="utf-8")), {"token": expected_value})
                self.assertFalse(restore_journal.exists())
                self.assertFalse(recover_pending_restore(target))

    def test_create_backup_fsyncs_archive_and_destination_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = make_paths(Path(directory))
            paths.ensure_writable_dirs()
            create_history_db(paths.database_path)

            from app.modules import backup as backup_module

            with patch(
                "app.modules.backup.os.fsync", wraps=os.fsync
            ) as file_fsync, patch(
                "app.modules.backup._fsync_directory",
                wraps=backup_module._fsync_directory,
            ) as directory_fsync:
                archive = create_backup(paths)

            self.assertTrue(archive.is_file())
            self.assertTrue(file_fsync.called)
            directory_fsync.assert_called_with(archive.parent)



if __name__ == "__main__":
    unittest.main()
