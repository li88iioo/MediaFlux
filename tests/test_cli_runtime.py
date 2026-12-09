"""生产 CLI 的运行时行为。"""
from __future__ import annotations

import io
import json
import os
import platform
import runpy
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app.cli import main
from app.runtime_paths import RuntimePaths
from app.version import BuildInfo


class _Response:
    def __init__(self, body: bytes) -> None:
        self.body = body

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self) -> bytes:
        return self.body


class CliRuntimeTests(unittest.TestCase):
    PROJECT_ROOT = Path(__file__).resolve().parents[1]
    RESULT_PREFIX = "TASK3_RESULT="

    def _run_probe(
        self,
        script: str,
        *,
        env: dict[str, str],
        runtime_root: Path,
    ) -> dict[str, object]:
        with tempfile.TemporaryDirectory() as temporary_directory:
            source_root = Path(temporary_directory) / "source-copy"
            shutil.copytree(self.PROJECT_ROOT / "app", source_root / "app")
            shutil.copy2(self.PROJECT_ROOT / "mediaflux.py", source_root / "mediaflux.py")
            # 只加载 Web helper，不执行 tests 包级运行目录覆盖。
            helper_package = source_root / "tests"
            helper_package.mkdir()
            (helper_package / "__init__.py").write_text("", encoding="utf-8")
            shutil.copy2(
                self.PROJECT_ROOT / "tests" / "test_setup_bootstrap_support.py",
                helper_package / "test_setup_bootstrap_support.py",
            )

            environment = os.environ.copy()
            for name in (
                "MEDIAFLUX_DATA_DIR",
                "MEDIAFLUX_CONFIG_DIR",
                "MEDIAFLUX_CACHE_DIR",
                "MEDIAFLUX_LOG_DIR",
                "MEDIAFLUX_STRM_DIR",
                "MEDIAFLUX_TEST_MODE",
                "MEDIAFLUX_TEST_DB_PATH",
                "MEDIAFLUX_INITIALIZED",
                "MEDIAFLUX_TESTING",
                "MEDIAFLUX_CONTAINER",
                "MEDIAFLUX_ALLOW_REMOTE_SETUP",
                "WEB_SECRET_KEY",
                "APP_ENV",
                "ENV_WEB_PASSPORT",
                "ENV_WEB_PASSWORD",
                "WEB_HOST",
            ):
                environment.pop(name, None)
            self.assertTrue(runtime_root.is_absolute())
            environment.update(env)
            environment.update(
                {
                    "MEDIAFLUX_DATA_DIR": str(runtime_root),
                    "MEDIAFLUX_CONFIG_DIR": str(runtime_root / "config"),
                    "MEDIAFLUX_CACHE_DIR": str(runtime_root / "cache"),
                    "MEDIAFLUX_LOG_DIR": str(runtime_root / "logs"),
                    "MEDIAFLUX_STRM_DIR": str(runtime_root / "strm-data"),
                    "PYTHONPATH": os.pathsep.join(
                        (str(source_root), environment.get("PYTHONPATH", ""))
                    ),
                }
            )
            prelude = '''import socket, sys
assert not any(n == 'app' or n.startswith('app.') for n in sys.modules)
def audit(event, args):
    if event in ('socket.connect', 'socket.bind', 'socket.sendto', 'socket.sendmsg') and args[0].family != socket.AF_UNIX:
        raise AssertionError('exec inet denied')
    if event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr', 'socket.getnameinfo'):
        raise AssertionError('exec DNS denied')
sys.addaudithook(audit)
'''
            result = subprocess.run(
                [sys.executable, "-B", "-c", prelude + textwrap.dedent(script) + "\nfrom pathlib import Path\nassert all(Path(m.__file__).resolve().is_relative_to(Path.cwd()) for n,m in sys.modules.items() if (n == 'app' or n.startswith('app.')) and getattr(m, '__file__', None))\n"],
                cwd=source_root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertFalse(
                (source_root / "db").exists(),
                "CLI subprocess created a default source-checkout db directory",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            line = next(
                (line for line in result.stdout.splitlines() if line.startswith(self.RESULT_PREFIX)),
                None,
            )
            assert (line) is not None, result.stdout + result.stderr
            return json.loads(line.removeprefix(self.RESULT_PREFIX))


    def _probe_start(
        self,
        args: list[str],
        *,
        runtime_root: Path,
        web_host: str | None,
        web_port: int,
        user_env: str | None = None,
        initialized: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> dict[str, object]:
        if initialized:
            settings = {"ENV_WEB_PASSPORT": "admin", "ENV_WEB_PASSWORD": "correct-horse", "WEB_SECRET_KEY": "task3-cli-runtime-secret-32-bytes-or-more"}
            settings.update(dict(line.split("=", 1) for line in (user_env or "").splitlines() if "=" in line))
            result = self._run_probe(
                """
                import json, os
                from app.runtime_paths import RuntimePaths
                from tests.test_setup_bootstrap_support import initialize_paths
                initialize_paths(RuntimePaths.from_environment(), json.loads(os.environ["PROBE_SETTINGS"]))
                print("TASK3_RESULT=" + json.dumps({"exit_code": 0}))
                """, env={"PROBE_SETTINGS": json.dumps(settings)}, runtime_root=runtime_root,
            )
            self.assertEqual(result["exit_code"], 0)
        return self._run_probe(
            """
            import json
            import os
            import sys
            from unittest.mock import patch

            import app.cli as cli

            app_main_before_start = "app.main" in sys.modules
            with patch("uvicorn.run") as uvicorn_run:
                exit_code = cli.main(json.loads(os.environ["TASK3_ARGS"]))

            from app import config, database, logger

            call = uvicorn_run.call_args.kwargs
            if os.environ["PROBE_INITIALIZED"] == "0":
                from fastapi.testclient import TestClient
                with TestClient(uvicorn_run.call_args.args[0]) as client:
                    assert client.get('/readyz').status_code == 503
                    page = client.get('/setup')
                    assert page.status_code == 200
                    assert 'name="username"' in page.text
                    assert 'name="password_confirm"' in page.text
                    assert 'name="setup_code"' not in page.text
                assert not database.resolve_db_path().exists()
                assert not config.PATHS.env_file.exists()
                assert not (config.PATHS.config_dir / '.web-secret-key').exists()
            result = {
                "exit_code": exit_code,
                "app_main_before_start": app_main_before_start,
                "app_main_after_start": "app.main" in sys.modules,
                "web_app_is_global": uvicorn_run.call_args.args[0] is sys.modules["app.main"].app,
                "app_env": os.environ.get("APP_ENV"),
                "host": call["host"],
                "port": call["port"],
                "workers": call["workers"],
                "log_config_is_none": call["log_config"] is None,
                "access_log": call["access_log"],
                "data_dir": str(config.PATHS.data_dir),
                "config_dir": str(config.PATHS.config_dir),
                "cache_dir": str(config.PATHS.cache_dir),
                "database_path": str(database.resolve_db_path()),
                "log_dir": str(logger.LOG_DIR),
                "strm_dir": str(config.PATHS.strm_dir),
            }
            print("TASK3_RESULT=" + json.dumps(result))
            """,
            env={
                **({"WEB_HOST": web_host} if web_host is not None else {}),
                "TASK3_ARGS": json.dumps(args),
                "WEB_PORT": str(web_port),
                "PROBE_INITIALIZED": "1" if initialized else "0",
                "WEB_SECRET_KEY": "task3-cli-runtime-secret-32-bytes-or-more",
                "APP_ENV": "development",
                **(extra_env or {}),
            },
            runtime_root=runtime_root,
        )

    def test_cli_help_only_lists_normal_runtime_commands(self) -> None:
        from app.cli import build_parser

        help_text = build_parser().format_help()
        self.assertIn("start", help_text)
        self.assertIn("backup", help_text)
        self.assertNotIn("initialize", help_text)

    def test_version_command_is_machine_readable(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = main(["version", "--json"])

        payload = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertEqual(
            set(payload),
            {"name", "version", "commit", "build_time", "python", "platform", "package", "arch"},
        )

    def test_start_uses_delayed_config_and_binds_real_path_consumers(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "runtime-data"
            result = self._probe_start(
                ["start", "--data-dir", str(data_dir)],
                runtime_root=data_dir,
                web_host="127.0.0.9",
                web_port=23456,
            )

            self.assertFalse(result["app_main_before_start"])
            self.assertTrue(result["app_main_after_start"])
            self.assertEqual(result["host"], "127.0.0.9")
            self.assertEqual(result["port"], 23456)
            self.assertEqual(result["workers"], 1)
            self.assertEqual(result["data_dir"], str(data_dir))
            self.assertEqual(result["config_dir"], str(data_dir / "config"))
            self.assertEqual(result["cache_dir"], str(data_dir / "cache"))
            self.assertEqual(result["database_path"], str(data_dir / "db" / "mediaflux.db"))
            self.assertEqual(result["log_dir"], str(data_dir / "logs"))
            self.assertEqual(result["strm_dir"], str(data_dir / "strm-data"))

    def test_fresh_start_defaults_to_loopback_without_external_host(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "runtime-data"
            result = self._probe_start(
                ["start", "--data-dir", str(data_dir)],
                runtime_root=data_dir,
                web_host=None,
                web_port=23456,
                initialized=False,
            )

        self.assertEqual(result["host"], "127.0.0.1")
        self.assertFalse(result["app_main_before_start"])
        self.assertTrue(result["app_main_after_start"])
        self.assertTrue(result["web_app_is_global"])
        self.assertTrue(result["log_config_is_none"])
        self.assertFalse(result["access_log"])

    def test_fresh_start_allows_explicit_remote_setup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "data"
            result = self._probe_start(
                ["start", "--data-dir", str(root)],
                runtime_root=root,
                web_host="0.0.0.0",
                web_port=1258,
                initialized=False,
                extra_env={"MEDIAFLUX_ALLOW_REMOTE_SETUP": "1"},
            )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["host"], "0.0.0.0")
        self.assertTrue(result["web_app_is_global"])

    def test_fresh_start_rejects_non_loopback_environment_host(self) -> None:
        from app import cli

        with patch.dict(os.environ, {"WEB_HOST": "0.0.0.0", "MEDIAFLUX_CONTAINER": "",
                                    "MEDIAFLUX_ALLOW_REMOTE_SETUP": ""}, clear=False), patch(
            "app.modules.first_run.needs_initialization", return_value=True
        ), patch("uvicorn.run") as run:
            exit_code = cli._start(None, 1258, None)

        self.assertEqual(exit_code, 2)
        run.assert_not_called()

    def test_start_recovers_before_config_reads_and_holds_lifecycle_through_uvicorn(self) -> None:
        import app.main
        from app import cli, config
        from app.modules import first_run

        events: list[str] = []
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        paths = RuntimePaths.from_environment({"MEDIAFLUX_DATA_DIR": str(root), "MEDIAFLUX_CONFIG_DIR": str(root / "config")})
        from app.modules.backup import runtime_lifecycle_guard as real_lifecycle_guard

        @contextmanager
        def lifecycle_guard(_paths):
            with real_lifecycle_guard(_paths):
                events.append("lock-enter")
                try:
                    yield
                finally:
                    events.append("lock-exit")

        web_app = SimpleNamespace(
            state=SimpleNamespace(
                release_startup_lifecycle_guard=lambda: events.append("app-release")
            )
        )
        environment = dict(os.environ)
        with patch.dict(os.environ, {"MEDIAFLUX_CONTAINER": "1"}), patch("app.cli.get_runtime_paths", return_value=paths), patch(
            "app.modules.backup.runtime_lifecycle_guard",
            side_effect=lifecycle_guard,
        ), patch(
            "app.modules.backup.recover_pending_restore",
            side_effect=lambda *_args, **_kwargs: events.append("recover") or True,
        ), patch.object(
            config,
            "reload_after_restore",
            side_effect=lambda: events.append("config-reload"),
        ), patch.object(
            first_run,
            "refresh_startup_state",
            side_effect=lambda: events.append("first-run-refresh"),
        ), patch.object(
            first_run,
            "resolve_bind_host",
            side_effect=lambda _host: events.append("host") or "127.0.0.1",
        ), patch.object(
            config,
            "flask_port",
            side_effect=lambda: events.append("port") or 1258,
        ), patch.object(
            app.main, "app", web_app
        ), patch(
            "uvicorn.run",
            side_effect=lambda *_args, **_kwargs: events.append("uvicorn"),
        ):
            self.assertEqual(cli._start(None, None, None), 0)
            self.assertEqual(os.environ["APP_ENV"], "production")

        self.assertEqual(dict(os.environ), environment)
        self.assertEqual(
            events,
            [
                "lock-enter",
                "recover",
                "config-reload",
                "first-run-refresh",
                "host",
                "port",
                "uvicorn",
                "app-release",
                "lock-exit",
            ],
        )

    def test_initialized_start_uses_persisted_host_after_delayed_import(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "runtime-data"
            result = self._probe_start(
                ["start", "--data-dir", str(data_dir)],
                runtime_root=data_dir,
                web_host=None,
                web_port=23456,
                user_env=(
                    "WEB_HOST=0.0.0.0\nMEDIAFLUX_INITIALIZED=1\n"
                    "ENV_WEB_PASSPORT=admin\nENV_WEB_PASSWORD=correct-horse\n"
                ),
            )

        self.assertEqual(result["host"], "0.0.0.0")

    def test_explicit_start_host_and_port_override_config(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "runtime-data"
            result = self._probe_start(
                [
                    "start",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--data-dir",
                    str(data_dir),
                ],
                runtime_root=data_dir,
                web_host="127.0.0.9",
                web_port=23456,
            )

        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["host"], "127.0.0.1")
        self.assertEqual(result["port"], 0)
        self.assertEqual(result["workers"], 1)
        self.assertTrue(result["log_config_is_none"])
        self.assertFalse(result["access_log"])

    def test_status_and_open_use_the_same_reachable_address(self) -> None:
        for host, expected in (("", "127.0.0.1"), ("0.0.0.0", "127.0.0.1"),
                               ("::", "[::1]"), ("::1", "[::1]"), ("127.0.0.9", "127.0.0.9")):
            with (
                tempfile.TemporaryDirectory() as root,
                self.subTest(host=host),
                patch.dict(os.environ, {"WEB_HOST": host, "MEDIAFLUX_CONFIG_DIR": root}, clear=True),
                patch("urllib.request.OpenerDirector.open", return_value=_Response(b'{"status":"ok"}')) as request,
                patch("app.cli.webbrowser.open", return_value=True) as browser,
                redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(main(["status"]), 0)
                self.assertEqual(main(["open"]), 0)
            url = f"http://{expected}:1258/"
            self.assertEqual(request.call_args.args[0], url + "healthz")
            browser.assert_called_once_with(url, new=2)
            self.assertEqual(output.getvalue().splitlines(), ["MediaFlux is healthy", url])

    def test_status_and_open_reject_invalid_endpoint_before_access(self) -> None:
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, {"MEDIAFLUX_CONFIG_DIR": root, "WEB_PORT": "invalid"}, clear=True),
            patch("urllib.request.OpenerDirector.open", return_value=_Response(b'{"status":"ok"}')) as request,
            patch("app.cli.webbrowser.open", return_value=True) as browser,
        ):
            for command in ("status", "open"):
                for options in ([], ["--port", "0"], ["--port", "65536"]):
                    with self.subTest(command=command, options=options), redirect_stderr(io.StringIO()) as error:
                        self.assertEqual(main([command, *options]), 2)
                        self.assertIn("WEB_PORT", error.getvalue())
            request.assert_not_called()
            browser.assert_not_called()

    def test_status_uses_source_config_port_or_container_internal_port(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            paths.config_dir.mkdir(parents=True)
            paths.env_file.write_text("MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=admin\nENV_WEB_PASSWORD=fixture1\nWEB_HOST=127.0.0.9\nWEB_PORT=24567\n", encoding="utf-8")
            for container, expected_port in (("0", 24567), ("1", 1258)):
                output = io.StringIO()
                with (
                    self.subTest(container=container),
                    patch.dict(os.environ, {"MEDIAFLUX_CONTAINER": container}, clear=True),
                    patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                    patch("urllib.request.OpenerDirector.open", return_value=_Response(b'{"status":"ok"}')) as request,
                    redirect_stdout(output),
                ):
                    self.assertEqual(main(["status"]), 0)
                    self.assertEqual(request.call_args.args[0], f"http://127.0.0.9:{expected_port}/healthz")
                    self.assertEqual(output.getvalue().strip(), "MediaFlux is healthy")

    def test_readiness_distinguishes_background_startup_from_health(self) -> None:
        for status, identity, result in (
            ("starting", {}, 1), ("ok", {}, 1), ("ready", {}, 0),
            ("ready", {"service": "MediaFlux"}, 0), ("ready", {"service": "OtherService"}, 1),
        ):
            body = json.dumps({"status": status, **identity}).encode()
            with (
                self.subTest(status=status),
                patch("urllib.request.OpenerDirector.open", return_value=_Response(body)) as request,
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(main(["status", "--ready", "--host", "::1", "--port", "1258"]), result)
                self.assertEqual(request.call_args.args[0], "http://[::1]:1258/readyz")

    def test_status_rejects_non_object_and_malformed_responses_uniformly(self) -> None:
        for body in (b"[]", b"not-json", IncompleteRead(b'{"st', 12)):
            with self.subTest(body=body):
                output = io.StringIO()
                response = _Response(b"")
                with (
                    patch("urllib.request.OpenerDirector.open", return_value=response),
                    patch.object(response, "read", side_effect=[body]),
                    redirect_stdout(output),
                ):
                    exit_code = main(["status"])

                self.assertEqual(exit_code, 1)
                self.assertEqual(output.getvalue().strip(), "MediaFlux health check failed")

    def test_doctor_warning_only_result_uses_temporary_runtime_paths(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            output = io.StringIO()
            with (
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report) as diagnostics,
                redirect_stdout(output),
            ):
                exit_code = main(["doctor", "--host", "127.0.0.8", "--port", "24567"])

        self.assertEqual(exit_code, 0)
        diagnostics.assert_called_once_with(
            paths, source_paths=(), target_paths=(), host="127.0.0.8", port=24567
        )
        self.assertIn("doctor", output.getvalue().lower())

    def test_doctor_uses_configured_host_and_port_after_runtime_paths(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            paths.config_dir.mkdir()
            paths.env_file.write_text("MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=admin\nENV_WEB_PASSWORD=fixture1\nWEB_HOST=127.0.0.9\nWEB_PORT=24678\n")
            output = io.StringIO()
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report) as diagnostics,
                redirect_stdout(output),
            ):
                exit_code = main(["doctor"])

        self.assertEqual(exit_code, 0)
        diagnostics.assert_called_once_with(
            paths, source_paths=(), target_paths=(), host="127.0.0.9", port=24678
        )

    def test_doctor_default_endpoint_reads_existing_env_file_without_importing_app_config(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            paths.config_dir.mkdir()
            paths.env_file.write_text("MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=admin\nENV_WEB_PASSWORD=fixture1\nWEB_HOST=127.0.0.9\nWEB_PORT=24678\n")
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            output = io.StringIO()
            with (
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report) as diagnostics,
                redirect_stdout(output),
            ):
                exit_code = main(["doctor", "--json"])

        self.assertEqual(exit_code, 0)
        diagnostics.assert_called_once_with(
            paths, source_paths=(), target_paths=(), host="127.0.0.9", port=24678
        )
        self.assertNotIn("runtime_config", {check["key"] for check in json.loads(output.getvalue())})

    def test_doctor_resolves_source_environment_and_container_ports(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            paths.config_dir.mkdir()
            paths.env_file.write_text("MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=admin\nENV_WEB_PASSWORD=fixture1\nWEB_HOST=127.0.0.9\nWEB_PORT=24678\n")
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            for container, args, expected_port in (
                ("0", [], 24567),
                ("1", [], 1258),
                ("1", ["--port", "24568"], 24568),
            ):
                environment = {"MEDIAFLUX_CONTAINER": container, "WEB_HOST": "127.0.0.7", "WEB_PORT": "24567"}
                with (
                    self.subTest(container=container, args=args),
                    patch.dict(os.environ, environment, clear=True),
                    patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                    patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report) as diagnostics,
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(main(["doctor", *args]), 0)
                    diagnostics.assert_called_once_with(
                        paths, source_paths=(), target_paths=(), host="127.0.0.7", port=expected_port
                    )

    def test_doctor_invalid_env_file_returns_runtime_config_error_as_json(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            paths.config_dir.mkdir()
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            for content, expected in (
                ("WEB_PORT=not-a-port\n", "user.env 中的 WEB_PORT"),
                ("WEB_PORT=23456\ninvalid setting\n", "user.env 第 2 行格式无效"),
            ):
                paths.env_file.write_text(content, encoding="utf-8")
                with (
                    self.subTest(content=content),
                    patch.dict(os.environ, {}, clear=True),
                    patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                    patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report),
                    redirect_stdout(io.StringIO()) as output,
                ):
                    self.assertEqual(main(["doctor", "--json"]), 1)
                    check = next(row for row in json.loads(output.getvalue()) if row["key"] == "runtime_config")
                    self.assertEqual(check["status"], "error")
                    self.assertIn(expected, check["message"])

    def test_doctor_unreadable_config_path_returns_runtime_config_error_as_json(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            paths.config_dir.mkdir()
            paths.env_file.mkdir()
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            output = io.StringIO()
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report),
                redirect_stdout(output),
            ):
                exit_code = main(["doctor", "--json"])

        checks = json.loads(output.getvalue())
        self.assertEqual(exit_code, 1)
        self.assertEqual(next(check for check in checks if check["key"] == "runtime_config")["status"], "error")

    def test_doctor_absent_config_dir_uses_defaults_without_creating_it(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "missing-config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            output = io.StringIO()
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report) as diagnostics,
                redirect_stdout(output),
            ):
                exit_code = main(["doctor"])

        self.assertEqual(exit_code, 0)
        self.assertFalse(paths.config_dir.exists())
        diagnostics.assert_called_once_with(
            paths, source_paths=(), target_paths=(), host="127.0.0.1", port=1258
        )

    def test_first_run_doctor_rejects_disallowed_configured_remote_host(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticReport

        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"MEDIAFLUX_CONFIG_DIR": root, "WEB_HOST": "0.0.0.0",
                         "MEDIAFLUX_ALLOW_REMOTE_SETUP": "0"}, clear=True,
        ), patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=DiagnosticReport(())):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["doctor", "--strict-startup", "--host", "0.0.0.0", "--port", "19136"]), 1)
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["doctor", "--strict-startup", "--json"]), 1)
            [error] = json.loads(output.getvalue())
            self.assertEqual((error["key"], error["status"]), ("runtime_config", "error"))
            self.assertIn("首次初始化", error["message"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["doctor", "--strict-startup", "--host", "127.0.0.1"]), 0)

    def test_doctor_explicit_empty_host_overrides_environment_host(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            output = io.StringIO()
            with (
                patch.dict(os.environ, {"WEB_HOST": "127.0.0.7"}, clear=True),
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report) as diagnostics,
                redirect_stdout(output),
            ):
                exit_code = main(["doctor", "--host", "", "--port", "24567"])

        self.assertEqual(exit_code, 0)
        diagnostics.assert_called_once_with(
            paths, source_paths=(), target_paths=(), host="", port=24567
        )

    def test_doctor_shared_parser_honors_literal_and_last_assignment(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            paths.config_dir.mkdir()
            paths.env_file.write_text(
                "MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=admin\nENV_WEB_PASSWORD=fixture1\n"
                "WEB_HOST='127.0.0.8' # mediaflux-literal\n"
                "WEB_HOST=127.0.0.9\n"
                "WEB_PORT='24678' # mediaflux-literal\n",
                encoding="utf-8",
            )
            report = DiagnosticReport((DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),))
            output = io.StringIO()
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report) as diagnostics,
                redirect_stdout(output),
            ):
                exit_code = main(["doctor"])

        self.assertEqual(exit_code, 0)
        diagnostics.assert_called_once_with(
            paths, source_paths=(), target_paths=(), host="127.0.0.9", port=24678
        )

    def test_doctor_strict_startup_promotes_only_default_port_warning(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            report = DiagnosticReport((
                DiagnosticCheck("default_service_port", "warning", "端口已被占用", "停止占用进程"),
                DiagnosticCheck("ffprobe", "warning", "未找到 ffprobe"),
            ))
            output = io.StringIO()
            with (
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report),
                redirect_stdout(output),
            ):
                exit_code = main([
                    "doctor", "--json", "--strict-startup",
                    "--host", "0.0.0.0", "--port", "1258",
                ])

        checks = {item["key"]: item for item in json.loads(output.getvalue())}
        self.assertEqual(exit_code, 1)
        self.assertEqual(checks["default_service_port"]["status"], "error")
        self.assertEqual(
            checks["default_service_port"]["message"],
            "启动前检查失败：端口已被占用",
        )
        self.assertEqual(checks["ffprobe"]["status"], "warning")

    def test_doctor_runtime_paths_value_error_is_json_without_traceback(self) -> None:
        output = io.StringIO()
        with (
            patch("app.runtime_paths.get_runtime_paths", side_effect=ValueError("relative config path")),
            redirect_stdout(output),
        ):
            exit_code = main(["doctor", "--json"])

        checks = json.loads(output.getvalue())
        self.assertEqual(exit_code, 1)
        self.assertEqual(checks, [
            {
                "key": "runtime_config",
                "status": "error",
                "message": "当前执行身份无法解析运行路径：relative config path。",
                "suggestion": "检查运行目录相关环境变量是否为有效绝对路径。",
            }
        ])

    def test_doctor_error_result_returns_nonzero_without_host_dependencies(self) -> None:
        from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            paths = RuntimePaths(
                program_dir=root / "program",
                data_dir=root / "data",
                config_dir=root / "config",
                cache_dir=root / "cache",
                log_dir=root / "logs",
                strm_dir=root / "strm-data",
                trash_dir=root / "trash",
            )
            report = DiagnosticReport((DiagnosticCheck("database_dir", "error", "数据库目录不可写"),))
            output = io.StringIO()
            with (
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.runtime_diagnostics.run_diagnostics", return_value=report),
                redirect_stdout(output),
            ):
                exit_code = main(["doctor", "--json", "--host", "127.0.0.8", "--port", "24567"])

        self.assertEqual(exit_code, 1)
        self.assertEqual(json.loads(output.getvalue())[0]["status"], "error")

    def test_build_info_uses_embedded_package_type_not_environment_spoofing(self) -> None:
        with patch.dict(
            os.environ,
            {
                "MEDIAFLUX_BUILD_COMMIT": "abc123",
                "MEDIAFLUX_BUILD_TIME": "2026-07-28T00:00:00Z",
                "MEDIAFLUX_PACKAGE": "appimage",
            },
            clear=False,
        ), patch("app.version.EMBEDDED_PACKAGE_TYPE", "system"), patch(
            # 本例只测缺少 JSON manifest 时的回退；隔离镜像内真实构建信息。
            "app.version._embedded_build_info", return_value={}
        ):
            info = BuildInfo.current()
        self.assertEqual(info.commit, "abc123")
        self.assertEqual(info.build_time, "2026-07-28T00:00:00Z")
        self.assertEqual(info.package, "system")
        self.assertEqual(info.arch, platform.machine())

    def test_build_info_manifest_wins_over_fallback_environment(self) -> None:
        embedded = {
            "version": "1.2.3",
            "commit": "embedded-commit",
            "build_time": "2026-07-28T00:00:00Z",
            "package": "docker",
            "arch": "aarch64",
        }
        with (
            patch.dict(
                os.environ,
                {
                    "MEDIAFLUX_BUILD_COMMIT": "spoofed-commit",
                    "MEDIAFLUX_BUILD_TIME": "spoofed-time",
                    "MEDIAFLUX_PACKAGE": "appimage",
                },
                clear=False,
            ),
            patch("app.version.EMBEDDED_PACKAGE_TYPE", "source"),
            patch("app.version._embedded_build_info", return_value=embedded),
        ):
            info = BuildInfo.current()
        for field, expected in embedded.items():
            with self.subTest(field=field):
                self.assertEqual(getattr(info, field), expected)

    def test_entrypoints_propagate_cli_exit_codes(self) -> None:
        cases = ((self.PROJECT_ROOT / "mediaflux.py", None),)
        for path, expected_args in cases:
            with self.subTest(path=path.name), patch("app.cli.main", return_value=17) as cli_main:
                with self.assertRaises(SystemExit) as exited:
                    runpy.run_path(str(path), run_name="__main__")

                self.assertEqual(exited.exception.code, 17)
                if expected_args is None:
                    cli_main.assert_called_once_with()
                else:
                    cli_main.assert_called_once_with(expected_args)


    def test_container_fresh_start_uses_global_web_app_in_production(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "data"
            result = self._probe_start(
                ["start", "--data-dir", str(root)],
                runtime_root=root,
                web_host=None,
                web_port=1258,
                initialized=False,
                extra_env={"MEDIAFLUX_CONTAINER": "1", "APP_ENV": "development"},
            )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["host"], "0.0.0.0")
        self.assertEqual(result["workers"], 1)
        self.assertEqual(result["app_env"], "production")
        self.assertTrue(result["web_app_is_global"])

    def test_container_can_keep_first_setup_on_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "data"
            result = self._probe_start(
                ["start", "--data-dir", str(root)],
                runtime_root=root,
                web_host=None,
                web_port=1258,
                initialized=False,
                extra_env={"MEDIAFLUX_CONTAINER": "1", "MEDIAFLUX_ALLOW_REMOTE_SETUP": "0"},
            )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["host"], "127.0.0.1")
        self.assertTrue(result["web_app_is_global"])

    def test_container_credentials_without_installed_storage_do_not_create_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "data"
            result = self._probe_start(
                ["start", "--data-dir", str(root)],
                runtime_root=root,
                web_host=None,
                web_port=1258,
                initialized=False,
                extra_env={
                    "MEDIAFLUX_CONTAINER": "1",
                    "ENV_WEB_PASSPORT": "admin",
                    "ENV_WEB_PASSWORD": "correct-horse",
                },
            )
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["host"], "0.0.0.0")
        self.assertEqual(result["app_env"], "production")
        self.assertTrue(result["web_app_is_global"])

    def test_dockerfile_marks_container_and_uses_fixed_internal_healthcheck(self) -> None:
        dockerfile = (self.PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("MEDIAFLUX_CONTAINER=1", dockerfile)
        self.assertIn("python mediaflux.py status --ready --port 1258", dockerfile)
        self.assertNotRegex(dockerfile, r"os\.environ.*WEB_PORT")
        self.assertNotIn("127.0.0.1:1258/healthz", dockerfile)


if __name__ == "__main__":
    unittest.main()
