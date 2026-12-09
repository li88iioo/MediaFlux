"""Standard installed-database startup must preserve a real pre-migration backup."""
import sqlite3
import zipfile
from contextlib import closing, contextmanager
from unittest.mock import patch

import pytest

from app.agent import feature_gate as gate
from app.modules import backup
from tests.test_setup_bootstrap import cold_run, initialize
from tests.test_setup_bootstrap_support import first_run_case


def _cold_installed_lifespan(start_background: bool) -> bool:
    from fastapi.testclient import TestClient

    from app import config, database
    from app.agent import feature_gate
    from app.modules import backup

    with database.get_conn() as conn:
        conn.execute(
            "INSERT INTO organize_log(source, original_path, new_path, status, created_at) "
            "VALUES ('guangya', 'source.mkv', 'target.mkv', 'reorganizing', CURRENT_TIMESTAMP)"
        )
    archive = backup.create_backup(config.PATHS)

    def assert_recovery(status):
        with database.readonly_connection(database.resolve_db_path()) as conn:
            assert conn.execute('SELECT status FROM organize_log').fetchone()[0] == status

    with patch.object(database, 'init_db', wraps=database.init_db) as init:
        from app import main

        application = main.app
        if start_background:
            with pytest.raises(backup.BackupError, match='服务正在运行'):
                backup.restore_backup(config.PATHS, archive)
        else:
            application.state.release_startup_lifecycle_guard()
            application = main.create_app(start_background=False)

        init.assert_not_called()
        assert_recovery('reorganizing')

        # 构造成功后配置仍可能被外部编辑，进入 lifespan 时必须先重新查证。
        original_config = config.ENV_FILE.read_bytes()
        config.ENV_FILE.write_bytes(original_config + b'\nWEB_HOST=127.0.0.2\n')
        try:
            with pytest.raises(feature_gate.RuntimeFenceError, match='runtime_snapshot_mismatch'), TestClient(application):
                pytest.fail('startup admitted after configuration drift')
            init.assert_not_called()
            assert not application.state.ready
            assert getattr(application.state, 'activate_runtime', None) is None
            assert not backup._RUNTIME_LIFECYCLE_REGISTRY
            assert_recovery('reorganizing')
        finally:
            config.ENV_FILE.write_bytes(original_config)

        with (
            patch.object(main, 'start_background_services') as start,
            patch.object(main, 'stop_background_services', return_value=True) as stop,
        ):
            with TestClient(application) as client:
                assert client.get('/readyz').status_code == 200
                init.assert_called_once()
                assert_recovery('interrupted')
                with pytest.raises(backup.BackupError, match='服务正在运行'):
                    backup.restore_backup(config.PATHS, archive)
                assert client.portal is not None
                activate = application.state.activate_runtime
                assert callable(activate)
                client.portal.call(activate)
                init.assert_called_once()
            assert not backup._RUNTIME_LIFECYCLE_REGISTRY

            # 退出后恢复真实备份，再进入同一应用应再次完成启动恢复。
            backup.restore_backup(config.PATHS, archive)
            assert_recovery('reorganizing')
            with TestClient(application) as client:
                assert client.get('/readyz').status_code == 200
                assert init.call_count == 2
                assert_recovery('interrupted')
            assert start.call_count == stop.call_count == (2 if start_background else 0)
            assert not backup._RUNTIME_LIFECYCLE_REGISTRY
    return True


@pytest.mark.parametrize('start_background', [False, True])
def test_cold_installed_lifespan_initializes_once_and_guards_restore(tmp_path, start_background):
    assert initialize(tmp_path) == {'result': 0}
    assert cold_run(tmp_path, _cold_installed_lifespan, start_background) == {'result': True}


@pytest.mark.parametrize('secret', [True, False], ids=['lifespan', 'pre-secret'])
@pytest.mark.parametrize('start_background', [False, True])
def test_standard_legacy_startup_backup_and_restart(secret, start_background):
    with first_run_case() as case:
        from fastapi.testclient import TestClient

        # 先在空目录加载模块级应用，随后测量此处创建的应用。
        from app import main

        case.paths.ensure_writable_dirs()
        case.paths.env_file.write_text(
            'MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=admin\n'
            'ENV_WEB_PASSWORD=synthetic-password\n'
            + ('WEB_SECRET_KEY=synthetic-secret\n' if secret else '')
        )
        case._reload_runtime_modules()
        path = case.paths.database_path
        with closing(sqlite3.connect(path)) as conn:
            conn.execute('CREATE TABLE organize_log (id INTEGER PRIMARY KEY, source TEXT NOT NULL, original_path TEXT NOT NULL, new_path TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL)')
            conn.execute("INSERT INTO organize_log VALUES (1, 'guangya', 'old', 'new', 'success', '2020-01-01')")
            conn.commit()
        before_config = case.paths.env_file.read_bytes()
        assert not case.database._test_mode_enabled()
        assert case.database.resolve_db_path().resolve() == path.resolve()
        observed = []
        real_backup = backup.create_backup
        real_get_conn = case.database.get_conn

        def observe_backup(*args, **kwargs):
            assert kwargs['include_settings'] is True
            assert isinstance(kwargs['source_connection'], sqlite3.Connection)
            return real_backup(*args, **kwargs)

        @contextmanager
        def observe_conn(*args, **kwargs):
            with real_get_conn(*args, **kwargs) as conn:
                conn.set_trace_callback(observed.append)
                yield conn

        with (
            patch.object(backup, 'create_backup', side_effect=observe_backup) as create,
            patch.object(case.database, 'get_conn', side_effect=observe_conn),
            patch.object(case.database, 'init_db', wraps=case.database.init_db) as init,
            patch.object(main, 'start_background_services'),
            patch.object(main, 'stop_background_services', return_value=True),
        ):
            application = main.create_app(start_background=start_background)
            assert init.call_count == (0 if secret else 1)
            assert case.config.get('WEB_SECRET_KEY')
            with TestClient(application) as client:
                assert client.get('/readyz').status_code == 200
                init.assert_called_once()
                with case.database.get_conn() as conn:
                    fence = gate.read_runtime_fence(conn)
                    assert fence.phase == 'stable'
                    assert conn.execute('PRAGMA user_version').fetchone()[0] > 0
                    assert tuple(conn.execute('SELECT original_path, new_path FROM organize_log WHERE id=1').fetchone()) == ('old', 'new')
            archives = list(case.paths.backup_dir.glob('*.zip'))
            assert len(archives) == 1
            with zipfile.ZipFile(archives[0]) as z:
                assert z.read('config/user.env') == before_config
                olddb = path.parent / 'archive-check.db'
                olddb.write_bytes(z.read('database/mediaflux.db'))
            with closing(sqlite3.connect(olddb)) as conn:
                assert conn.execute('PRAGMA user_version').fetchone()[0] == 0
                assert tuple(conn.execute('SELECT original_path, new_path FROM organize_log WHERE id=1').fetchone()) == ('old', 'new')
                assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('organize_log',)]
            with TestClient(application) as client:
                assert client.get('/readyz').status_code == 200
                with case.database.get_conn() as conn:
                    assert gate.read_runtime_fence(conn) == fence
            assert list(case.paths.backup_dir.glob('*.zip')) == archives
            assert create.call_count == 1
            assert init.call_count == 2
            assert len([sql for sql in observed if sql.startswith('INSERT INTO settings_kv') and gate.RUNTIME_FENCE_KEY in sql]) == 1


@pytest.mark.parametrize('secret', [True, False], ids=['lifespan', 'pre-secret'])
def test_migration_backup_failure_cancels_startup_without_fence(secret):
    with first_run_case() as case:
        import app.main  # noqa: F401 - 先在空目录加载模块级应用。

        case.paths.ensure_writable_dirs()
        case.paths.env_file.write_text(
            'MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=admin\n'
            'ENV_WEB_PASSWORD=synthetic-password\n'
            + ('WEB_SECRET_KEY=synthetic-secret\n' if secret else '')
        )
        case._reload_runtime_modules()
        with closing(sqlite3.connect(case.paths.database_path)) as conn:
            conn.execute('CREATE TABLE organize_log (id INTEGER PRIMARY KEY, source TEXT NOT NULL, original_path TEXT NOT NULL, new_path TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL)')
            conn.commit()
        before_config = case.paths.env_file.read_bytes()
        client = case._new_client() if secret else None
        with (
            patch.object(backup, '_sqlite_backup_file', side_effect=backup.BackupError('synthetic archive failure')),
            pytest.raises(RuntimeError, match='synthetic archive failure'),
            client or case._new_client(),
        ):
            pytest.fail('startup admitted without backup')
        with closing(sqlite3.connect(case.paths.database_path)) as conn:
            assert conn.execute('PRAGMA user_version').fetchone()[0] == 0
            assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [('organize_log',)]
        assert case.paths.env_file.read_bytes() == before_config
        assert not (case.paths.config_dir / '.web-secret-key').exists()
        from app.modules.process_lock import CrossProcessLock
        lock = CrossProcessLock('config-snapshot', directory=case.paths.data_dir)
        assert lock.acquire(blocking=False)
        lock.release()
        with client or case._new_client() as recovered:
            assert recovered.get('/readyz').status_code == 200
        assert case.config.get('WEB_SECRET_KEY')
