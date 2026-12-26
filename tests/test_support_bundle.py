from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from pathlib import Path
from threading import Event
from unittest.mock import patch

from app.modules.runtime_diagnostics import DiagnosticCheck, DiagnosticReport
from app.modules.support_bundle import create_support_bundle
from app.runtime_paths import RuntimePaths
from app.version import BuildInfo


class SupportBundleTests(unittest.TestCase):
    def _paths(self, root: Path) -> RuntimePaths:
        return RuntimePaths(
            program_dir=root / "program",
            data_dir=root / "data",
            config_dir=root / "config",
            cache_dir=root / "cache",
            log_dir=root / "logs",
            strm_dir=root / "strm-data",
            trash_dir=root / "trash",
        )

    def test_default_output_uses_writable_cwd_or_instance_support_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            paths = self._paths(Path(temporary))
            paths.program_dir.mkdir()
            with chdir(paths.program_dir), patch(
                "app.modules.support_bundle.run_diagnostics", return_value=DiagnosticReport(())
            ):
                for writable, expected in ((False, paths.data_dir / "support"), (True, paths.program_dir)):
                    with self.subTest(writable=writable), patch("os.access", return_value=writable):
                        destination = create_support_bundle(paths)
                        self.assertEqual(destination.parent, expected.resolve())
                        self.assertTrue(zipfile.is_zipfile(destination))

    def test_bundle_rejects_authoritative_runtime_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            paths = self._paths(Path(temporary))
            paths.ensure_writable_dirs()
            paths.database_path.write_bytes(b"database")
            paths.env_file.write_text("WEB_PORT=1258\n", encoding="utf-8")
            paths.token_file.write_text('{"token":"keep"}', encoding="utf-8")

            with patch("app.modules.support_bundle.run_diagnostics") as diagnostics:
                for target in (
                    paths.database_path,
                    paths.env_file,
                    paths.token_file,
                ):
                    with self.subTest(target=target.name):
                        original = target.read_bytes()
                        with self.assertRaisesRegex(
                            Exception,
                            "支持包输出不能覆盖 MediaFlux 运行文件",
                        ):
                            create_support_bundle(paths, output=target)
                        self.assertEqual(target.read_bytes(), original)
            diagnostics.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "文件别名验证仅在 POSIX 环境执行")
    def test_bundle_rejects_runtime_file_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.ensure_writable_dirs()
            paths.token_file.write_text('{"token":"keep"}', encoding="utf-8")
            symlink = root / "token-alias.zip"
            symlink.symlink_to(paths.token_file)
            hardlink = root / "token-hardlink.zip"
            os.link(paths.token_file, hardlink)

            for target in (symlink, hardlink):
                with self.subTest(target=target.name):
                    with self.assertRaisesRegex(
                        Exception,
                        "支持包输出不能覆盖 MediaFlux 运行文件",
                    ):
                        create_support_bundle(paths, output=target)
            self.assertEqual(
                paths.token_file.read_text(encoding="utf-8"),
                '{"token":"keep"}',
            )

    def test_bundle_is_redacted_and_excludes_sensitive_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.config_dir.mkdir(parents=True)
            paths.log_dir.mkdir(parents=True)
            paths.data_dir.mkdir(parents=True)
            paths.env_file.write_text(
                "WEB_PASSWORD=top-secret-password\n"
                "API_KEY=top-secret-key\n"
                "DOUBAN_DBCL2=top-secret-dbcl2\n"
                "TRACKER_PASSKEY=top-secret-passkey\n"
                "JELLYFIN_SESSION_ID=top-secret-session\n"
                "AGENT_LLM_API_URL=https://alice:url-secret@example.invalid/v1"
                "?token=query-secret\n"
                "NORMAL_VALUE=visible\n",
                encoding="utf-8",
            )
            paths.token_file.write_text('{"token":"top-secret-token"}', encoding="utf-8")
            paths.database_path.parent.mkdir(parents=True, exist_ok=True)
            paths.database_path.write_bytes(b"top-secret-database")
            (paths.log_dir / "app.log").write_text(
                "Authorization: Bearer top-secret-bearer\n"
                "Authorization: Token custom-auth-secret\nnormal log line\n",
                encoding="utf-8",
            )
            output = root / "support.zip"
            report = DiagnosticReport(
                (
                    DiagnosticCheck(
                        "runtime",
                        "ok",
                        "Authorization: Bearer xyz",
                    ),
                )
            )
            build = BuildInfo("MediaFlux", "1.2.3", "abc", "now", "3.12", "test", "source")

            with (
                patch("app.modules.support_bundle.run_diagnostics", return_value=report),
                patch("app.modules.support_bundle.BuildInfo.current", return_value=build),
            ):
                destination = create_support_bundle(paths, output=output)

            self.assertEqual(destination, output.resolve())
            with zipfile.ZipFile(destination) as archive:
                names = set(archive.namelist())
                self.assertEqual(
                    names,
                    {
                        "build-info.json",
                        "runtime.json",
                        "diagnostics.json",
                        "config-redacted.json",
                        "logs.txt",
                    },
                )
                payload = b"\n".join(archive.read(name) for name in sorted(names))
                config = json.loads(archive.read("config-redacted.json"))

            for secret in (
                b"top-secret-password",
                b"top-secret-key",
                b"top-secret-token",
                b"top-secret-database",
                b"top-secret-bearer",
                b"custom-auth-secret",
                b"top-secret-dbcl2",
                b"top-secret-passkey",
                b"top-secret-session",
                b"url-secret",
                b"query-secret",
                b"Bearer xyz",
            ):
                self.assertNotIn(secret, payload)
            self.assertEqual(config["values"]["WEB_PASSWORD"], "********")
            self.assertEqual(config["values"]["API_KEY"], "********")
            self.assertEqual(config["values"]["DOUBAN_DBCL2"], "********")
            self.assertEqual(config["values"]["TRACKER_PASSKEY"], "********")
            self.assertEqual(config["values"]["JELLYFIN_SESSION_ID"], "********")
            self.assertEqual(
                config["values"]["AGENT_LLM_API_URL"],
                "https://********@example.invalid/v1?token=********",
            )
            self.assertEqual(config["values"]["NORMAL_VALUE"], "visible")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_bundle_survives_missing_config_and_log(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            output = root / "support.zip"
            report = DiagnosticReport((DiagnosticCheck("runtime", "warning", "有限诊断"),))
            with patch("app.modules.support_bundle.run_diagnostics", return_value=report):
                create_support_bundle(paths, output=output)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(archive.read("logs.txt"), b"")
                self.assertEqual(json.loads(archive.read("config-redacted.json"))["values"], {})

    def test_support_command_does_not_recover_a_config_being_published(self) -> None:
        from app import config
        from app.cli import main

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.ensure_writable_dirs()
            output = root / "support.zip"
            old = b"WEB_PORT=1258\n"
            paths.env_file.write_bytes(old)
            captured = Event()
            resume = Event()
            capture = config._capture_existing_target

            def hold_capture(target: Path) -> Path:
                backup = capture(target)
                captured.set()
                if not resume.wait(10):
                    raise TimeoutError("config save fixture did not resume")
                return backup

            with (
                ThreadPoolExecutor(max_workers=1) as worker,
                patch.object(config, "_capture_existing_target", side_effect=hold_capture),
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
            ):
                saving = worker.submit(config.update_env_file, paths.env_file, {"WEB_PORT": "2345"}, expected=old)
                try:
                    self.assertTrue(captured.wait(10))
                    snapshot = list(paths.config_dir.glob(".user.env.recovery.*.bak"))
                    self.assertEqual(len(snapshot), 1)
                    self.assertEqual(main(["support-bundle", "--output", str(output)]), 0)
                    self.assertFalse(paths.env_file.exists())
                    self.assertEqual(snapshot[0].read_bytes(), old)
                finally:
                    resume.set()
                self.assertEqual(saving.result(timeout=10).data["WEB_PORT"], "2345")
            with zipfile.ZipFile(output) as archive:
                reading = json.loads(archive.read("config-redacted.json"))
                self.assertEqual(reading["values"], {})
                self.assertTrue(reading["read_error"])

    def test_support_command_uses_one_config_snapshot_for_values_and_endpoint(self) -> None:
        from app import config
        from app.cli import main

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.ensure_writable_dirs()
            output = root / "support.zip"
            settings = (
                "MEDIAFLUX_INITIALIZED=1\nENV_WEB_PASSPORT=operator\n"
                "ENV_WEB_PASSWORD=example-secret\nWEB_HOST=127.0.0.1\nWEB_PORT="
            )
            paths.env_file.write_text(settings + "10001\n")
            read = config.read_env_snapshot_no_recovery

            def read_then_replace(path: Path, *, max_bytes: int | None = None):
                captured = read(path, max_bytes=max_bytes)
                config.write_env_file(path, {**captured[1], "WEB_PORT": "10002"}, replace=True)
                return captured

            with (
                patch("app.runtime_paths.get_runtime_paths", return_value=paths),
                patch("app.modules.support_bundle.run_diagnostics", return_value=DiagnosticReport(())) as diagnostics,
                patch.dict(os.environ, {"MEDIAFLUX_CONTAINER": "0", "WEB_HOST": "", "WEB_PORT": ""}),
                patch.object(config, "read_env_snapshot_no_recovery", side_effect=read_then_replace) as snapshot,
            ):
                self.assertEqual(main(["support-bundle", "--output", str(output)]), 0)
            snapshot.assert_called_once()
            diagnostics.assert_called_once_with(paths, host="127.0.0.1", port=10001)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(json.loads(archive.read("config-redacted.json"))["values"]["WEB_PORT"], "10001")
                self.assertEqual(json.loads(archive.read("runtime.json"))["service_endpoint"]["port"], 10001)
            self.assertEqual(read(paths.env_file)[1]["WEB_PORT"], "10002")

    @unittest.skipUnless(os.name == "posix", "支持包在 POSIX 收录日志内容")
    def test_bundle_declares_active_log_scope_and_exported_record_times(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.log_dir.mkdir(parents=True)
            rotated = paths.log_dir / "app.log.2026-12-07"
            rotated.write_text("2026-12-07 23:59:00.001 | ERROR   | app.worker | rotated\n")
            entries = (
                "2026-12-08 00:00:00.000 | WARNING | app.worker | first\n"
                "2026-12-08 00:00:01.123 | INFO    | app.worker | last\n"
            )
            (paths.log_dir / "app.log").write_text(entries)
            with patch("app.modules.support_bundle.run_diagnostics", return_value=DiagnosticReport(())):
                output = create_support_bundle(paths, output=root / "support.zip", log_lines=6)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(archive.read("logs.txt").decode(), entries)
                capture = json.loads(archive.read("runtime.json"))["log_capture"]
            self.assertEqual(capture["source"], "app.log")
            self.assertFalse(capture["includes_rotated_files"])
            self.assertEqual(capture["first_record_time"], "2026-12-08 00:00:00.000")
            self.assertEqual(capture["last_record_time"], "2026-12-08 00:00:01.123")
            self.assertEqual(capture["lines"], 2)
            self.assertTrue(capture["captured_at"])

    @unittest.skipUnless(os.name == "posix", "支持包在 POSIX 收录日志内容")
    def test_bundle_retains_complete_records_while_another_line_is_written(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.log_dir.mkdir(parents=True)
            log = paths.log_dir / "app.log"
            complete = b"2026-12-08 00:00:00.001 | ERROR   | app.worker | complete\n"
            later = "2026-12-08 00:00:01.001 | ERROR   | app.worker | 新记录\n".encode()
            split = later.index("新".encode())
            with patch("app.modules.support_bundle.run_diagnostics", return_value=DiagnosticReport(())):
                for count in (split, split + 1, len(later)):
                    with self.subTest(partial_bytes=count):
                        log.write_bytes(complete + later[:count])
                        output = create_support_bundle(paths, output=root / "support.zip", log_lines=1)
                        with zipfile.ZipFile(output) as archive:
                            content = archive.read("logs.txt")
                            capture = json.loads(archive.read("runtime.json"))["log_capture"]
                        finished = count == len(later)
                        self.assertTrue(content.endswith(later if finished else complete))
                        if not finished:
                            self.assertNotIn(later[:split], content)
                        self.assertEqual((capture["status"], capture["lines"]), ("captured", 1))
                        expected_time = "2026-12-08 00:00:01.001" if finished else "2026-12-08 00:00:00.001"
                        self.assertEqual(capture["last_record_time"], expected_time)
                        self.assertTrue(capture["truncated"])

                for invalid in (b"fully written invalid utf8 \xff\n", b"binary \x00\n"):
                    with self.subTest(invalid=invalid):
                        log.write_bytes(complete + invalid)
                        output = create_support_bundle(paths, output=root / "support.zip", log_lines=300)
                        with zipfile.ZipFile(output) as archive:
                            capture = json.loads(archive.read("runtime.json"))["log_capture"]
                        self.assertEqual((capture["status"], capture["lines"]), ("omitted", 0))

    @unittest.skipUnless(os.name == "posix", "符号链接保护仅在 POSIX 环境验证")
    def test_bundle_refuses_to_follow_log_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.log_dir.mkdir(parents=True)
            external = root / "external-secret.log"
            external.write_text("token=symlink-secret-value\n", encoding="utf-8")
            (paths.log_dir / "app.log").symlink_to(external)
            output = root / "support.zip"
            report = DiagnosticReport((DiagnosticCheck("runtime", "ok", "正常"),))

            with patch("app.modules.support_bundle.run_diagnostics", return_value=report):
                create_support_bundle(paths, output=output)

            with zipfile.ZipFile(output) as archive:
                log_payload = archive.read("logs.txt")
            self.assertNotIn(b"symlink-secret-value", log_payload)
            self.assertIn("不是普通文件", log_payload.decode("utf-8"))

    def test_bundle_bounds_oversized_config(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.config_dir.mkdir(parents=True)
            paths.env_file.write_bytes(b"SAFE_VALUE=" + b"x" * (1024 * 1024 + 1))
            output = root / "support.zip"
            report = DiagnosticReport((DiagnosticCheck("runtime", "ok", "正常"),))

            with patch("app.modules.support_bundle.run_diagnostics", return_value=report):
                create_support_bundle(paths, output=output)

            with zipfile.ZipFile(output) as archive:
                config = json.loads(archive.read("config-redacted.json"))
            self.assertEqual(config["values"], {})
            self.assertEqual(config["read_error"], "ConfigFileTooLargeError")

    @unittest.skipUnless(os.name == "posix", "符号链接保护仅在 POSIX 环境验证")
    def test_bundle_rejects_symlinked_output_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            real_output = root / "real-output"
            real_output.mkdir()
            linked_output = root / "linked-output"
            linked_output.symlink_to(real_output, target_is_directory=True)

            with self.assertRaisesRegex(Exception, "输出目录"):
                create_support_bundle(
                    paths, output=linked_output / "new-directory" / "support.zip"
                )
            self.assertFalse((real_output / "new-directory").exists())

    @unittest.skipUnless(os.name == "posix", "目录 FD 保护仅在 POSIX 环境验证")
    def test_log_directory_replacement_cannot_escape_open_directory_fd(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.log_dir.mkdir(parents=True)
            (paths.log_dir / "app.log").write_text("safe log\n", encoding="utf-8")
            external = root / "external"
            external.mkdir()
            (external / "app.log").write_text("external-secret\n", encoding="utf-8")
            original_open = __import__(
                "app.modules.support_bundle", fromlist=["_open_directory_fd"]
            )._open_directory_fd

            replaced = False

            def open_then_replace(path):
                nonlocal replaced
                descriptor = original_open(path)
                if path == paths.log_dir and not replaced:
                    moved = root / "logs-original"
                    paths.log_dir.rename(moved)
                    paths.log_dir.symlink_to(external, target_is_directory=True)
                    replaced = True
                return descriptor

            output = root / "support.zip"
            report = DiagnosticReport((DiagnosticCheck("runtime", "ok", "正常"),))
            with patch(
                "app.modules.support_bundle._open_directory_fd",
                side_effect=open_then_replace,
            ), patch(
                "app.modules.support_bundle.run_diagnostics", return_value=report
            ):
                create_support_bundle(paths, output=output)

            with zipfile.ZipFile(output) as archive:
                logs = archive.read("logs.txt")
            self.assertIn(b"safe log", logs)
            self.assertNotIn(b"external-secret", logs)

    def test_bundle_bounds_oversized_log_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.log_dir.mkdir(parents=True)
            oversized = "x" * (1024 * 1024 + 100) + " token=oversized-secret"
            (paths.log_dir / "app.log").write_text(oversized, encoding="utf-8")
            output = root / "support.zip"
            report = DiagnosticReport((DiagnosticCheck("runtime", "ok", "正常"),))

            with patch("app.modules.support_bundle.run_diagnostics", return_value=report):
                create_support_bundle(paths, output=output)

            with zipfile.ZipFile(output) as archive:
                log_payload = archive.read("logs.txt")
            self.assertLess(len(log_payload), 4096)
            self.assertNotIn(b"oversized-secret", log_payload)
            self.assertIn("已截取末尾内容", log_payload.decode("utf-8"))

    def test_bundle_keeps_complete_line_at_tail_byte_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            paths.log_dir.mkdir(parents=True)
            log = paths.log_dir / "app.log"
            tail = b"first in trace\nlast in trace\n"
            with (
                patch("app.modules.support_bundle._MAX_LOG_BYTES", len(tail)),
                patch("app.modules.support_bundle.run_diagnostics", return_value=DiagnosticReport(())),
            ):
                for prefix, expected in ((b"discarded\n", tail), (b"partial ", b"last in trace\n")):
                    with self.subTest(prefix=prefix):
                        log.write_bytes(prefix + tail)
                        output = create_support_bundle(paths, output=root / "support.zip", log_lines=2)
                        with zipfile.ZipFile(output) as archive:
                            payload = archive.read("logs.txt")
                        if os.name == "posix":
                            self.assertEqual(payload.split(b"\n", 1)[1], expected)
                        else:
                            self.assertIn("未收录应用日志", payload.decode())

    def test_bundle_creates_missing_explicit_output_parents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = self._paths(root)
            output = root / "exports" / "nested" / "support.zip"
            report = DiagnosticReport((DiagnosticCheck("runtime", "ok", "正常"),))

            with patch(
                "app.modules.support_bundle.run_diagnostics",
                return_value=report,
            ):
                result = create_support_bundle(paths, output=output)

            self.assertEqual(result, output)
            self.assertTrue(output.is_file())



if __name__ == "__main__":
    unittest.main()
