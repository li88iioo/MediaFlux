"""生成本地、脱敏且可复现的 MediaFlux 支持诊断包。"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.defaults import DEFAULT_WEB_PORT
from app.modules.runtime_diagnostics import (
    DiagnosticCheck,
    DiagnosticReport,
    run_diagnostics,
)
from app.private_files import protect_private_file, protect_private_stream
from app.runtime_paths import RuntimePaths, protected_runtime_output_target
from app.security import redact_config
from app.sensitive_data import is_sensitive_key, redact_sensitive_text
from app.version import BuildInfo


class SupportBundleError(RuntimeError):
    """支持诊断包无法安全生成。"""


_MAX_CONFIG_BYTES = 1024 * 1024
_MAX_LOG_BYTES = 1024 * 1024
_MAX_LOG_LINE_CHARS = 64 * 1024
_LOG_RECORD_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) \| ")
_WINDOWS_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _redact_payload(payload: Any, *, key: str = "") -> Any:
    """递归清理诊断 JSON，避免异常消息或扩展字段绕过脱敏。"""
    if key and payload not in (None, "") and is_sensitive_key(key):
        return "********"
    if isinstance(payload, dict):
        return {
            str(item_key): _redact_payload(item_value, key=str(item_key))
            for item_key, item_value in payload.items()
        }
    if isinstance(payload, (list, tuple)):
        return [_redact_payload(item) for item in payload]
    if isinstance(payload, str):
        return redact_sensitive_text(payload)
    return payload


def _json_bytes(payload: Any) -> bytes:
    safe_payload = _redact_payload(payload)
    rendered = json.dumps(safe_payload, ensure_ascii=False, indent=2, sort_keys=True)
    return f"{rendered}\n".encode()


def _display_path(path: Path) -> str:
    """隐藏常见用户主目录前缀，同时保留足够的排障信息。"""
    value = str(path)
    try:
        home = str(Path.home())
    except RuntimeError:
        return value
    if home and (value == home or value.startswith(home + os.sep)):
        return "~" + value[len(home) :]
    return value


def _has_reparse_point(metadata: os.stat_result) -> bool:
    attributes = int(getattr(metadata, "st_file_attributes", 0) or 0)
    return bool(attributes & _WINDOWS_REPARSE_POINT)


def _is_link_like(metadata: os.stat_result) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or _has_reparse_point(metadata)


def _same_identity(left: os.stat_result, right: os.stat_result) -> bool:
    left_identity = (left.st_dev, left.st_ino)
    right_identity = (right.st_dev, right.st_ino)
    if os.name == "nt" and (not left.st_ino or not right.st_ino):
        return False
    return left_identity == right_identity


def _absolute_path_without_links(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path)))


def _ensure_directory_chain(path: Path) -> None:
    """逐级创建缺失目录，并拒绝任一级链接、reparse point 或特殊文件。"""
    absolute = _absolute_path_without_links(path)
    parts = absolute.parts
    if not parts:
        raise SupportBundleError("输出目录无效")
    current = Path(parts[0])
    for part in parts[1:]:
        current /= part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
            except OSError as exc:
                raise SupportBundleError(
                    f"无法创建支持包输出目录：{type(exc).__name__}"
                ) from exc
            try:
                metadata = current.lstat()
            except OSError as exc:
                raise SupportBundleError(
                    f"无法验证支持包输出目录：{type(exc).__name__}"
                ) from exc
            try:
                os.chmod(current, 0o700)
            except OSError:
                pass
        except OSError as exc:
            raise SupportBundleError(
                f"无法验证支持包输出目录：{type(exc).__name__}"
            ) from exc
        if _is_link_like(metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise SupportBundleError("支持包输出目录不能包含链接或特殊文件")


def _validate_directory_chain(path: Path) -> os.stat_result:
    """拒绝输出路径任一已存在的符号链接或 Windows reparse point。"""
    absolute = _absolute_path_without_links(path)
    parts = absolute.parts
    if not parts:
        raise SupportBundleError("输出目录无效")
    current = Path(parts[0])
    for part in parts[1:]:
        current /= part
        try:
            metadata = current.lstat()
        except OSError as exc:
            raise SupportBundleError(
                f"无法验证支持包输出目录：{type(exc).__name__}"
            ) from exc
        if _is_link_like(metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise SupportBundleError("支持包输出目录不能包含链接或特殊文件")
    try:
        return absolute.lstat()
    except OSError as exc:
        raise SupportBundleError(
            f"无法验证支持包输出目录：{type(exc).__name__}"
        ) from exc


def _open_directory_fd(path: Path) -> int:
    """在 POSIX 上逐级、不跟随链接地打开目录。"""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise SupportBundleError("当前平台无法安全打开日志目录")
    absolute = _absolute_path_without_links(path)
    parts = absolute.parts
    flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | os.O_NOFOLLOW
    )
    descriptor = os.open(parts[0], flags)
    try:
        for part in parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except Exception:
        os.close(descriptor)
        raise


@dataclass(frozen=True)
class _LogCapture:
    status: str
    text: str = ""
    lines: int = 0
    first_record_time: str | None = None
    last_record_time: str | None = None
    truncated: bool = False


def _tail_redacted_log(path: Path, limit: int) -> _LogCapture:
    if os.name != "posix":
        return _LogCapture("omitted", "[当前平台为避免目录链接竞态，未收录应用日志]\n")

    directory_fd = -1
    file_fd = -1
    chunks: list[bytes] = []
    try:
        directory_fd = _open_directory_fd(path.parent)
        path_metadata = os.stat(
            path.name, dir_fd=directory_fd, follow_symlinks=False
        )
        if _is_link_like(path_metadata) or not stat.S_ISREG(path_metadata.st_mode):
            return _LogCapture("omitted", "[应用日志不是普通文件，已跳过]\n")

        flags = (
            os.O_RDONLY
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        file_fd = os.open(path.name, flags, dir_fd=directory_fd)
        opened_metadata = os.fstat(file_fd)
        if (
            not stat.S_ISREG(opened_metadata.st_mode)
            or not _same_identity(path_metadata, opened_metadata)
        ):
            return _LogCapture("omitted", "[应用日志读取期间发生变化，已跳过]\n")

        # 多读窗口前一个字节，区分已完整落在窗口内的首行和被截断的行。
        truncated = opened_metadata.st_size > _MAX_LOG_BYTES
        remaining = min(opened_metadata.st_size, _MAX_LOG_BYTES + 1)
        os.lseek(file_fd, opened_metadata.st_size - remaining, os.SEEK_SET)
        while remaining > 0:
            chunk = os.read(file_fd, min(remaining, 64 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except FileNotFoundError:
        return _LogCapture("missing")
    except (OSError, SupportBundleError) as exc:
        return _LogCapture("omitted", f"[无法安全读取应用日志：{type(exc).__name__}]\n")
    finally:
        for descriptor in (file_fd, directory_fd):
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass

    raw = b"".join(chunks)
    if truncated:
        raw = raw.partition(b"\n")[2]
    if b"\x00" in raw:
        return _LogCapture("omitted", "[应用日志包含二进制内容，已跳过]\n")
    complete_end = raw.rfind(b"\n") + 1
    incomplete_tail = complete_end < len(raw)
    try:
        decoded = raw[:complete_end].decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return _LogCapture("omitted", "[应用日志不是有效 UTF-8，已跳过]\n")

    prefix = "[日志过长，已截取末尾内容]\n" if truncated else ""
    if incomplete_tail:
        prefix += "[末行尚未写完，已跳过]\n"
    lines = decoded.splitlines()
    truncated = truncated or incomplete_tail or len(lines) > limit
    selected = lines[-limit:]
    records: list[str] = []
    timestamps: list[str] = []
    for line in selected:
        if len(line) > _MAX_LOG_LINE_CHARS:
            records.append("[超长日志行已跳过]\n")
            truncated = True
            continue
        if match := _LOG_RECORD_TIME.match(line):
            timestamps.append(match[1])
        records.append(redact_sensitive_text(line) + "\n")
    return _LogCapture(
        "captured", prefix + "".join(records), len(selected),
        timestamps[0] if timestamps else None, timestamps[-1] if timestamps else None, truncated,
    )


def _read_config_snapshot(paths: RuntimePaths) -> tuple[dict[str, str], str]:
    try:
        from app.config import read_env_snapshot_no_recovery

        payload, values = read_env_snapshot_no_recovery(paths.env_file, max_bytes=_MAX_CONFIG_BYTES)
    except Exception as exc:  # noqa: BLE001 - 配置损坏时仍必须生成最小支持包。
        return {}, type(exc).__name__
    return values, "FileNotFoundError" if payload is None else ""


def _validate_destination(destination: Path) -> None:
    try:
        metadata = destination.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise SupportBundleError(
            f"无法验证支持包输出路径：{type(exc).__name__}"
        ) from exc
    if _is_link_like(metadata) or not stat.S_ISREG(metadata.st_mode):
        raise SupportBundleError("支持包输出路径不能是链接或特殊文件")


def _write_archive_stream(temporary, files: dict[str, bytes]) -> os.stat_result:
    """收紧权限后写入并落盘归档，返回写入前的文件身份供调用方复核。"""
    if not protect_private_stream(temporary):
        raise SupportBundleError("无法收紧支持包临时文件权限")
    temporary_metadata = os.fstat(temporary.fileno())
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)
    temporary.flush()
    os.fsync(temporary.fileno())
    return temporary_metadata


def _write_private_archive_posix(destination: Path, files: dict[str, bytes]) -> None:
    directory_fd = -1
    temporary_name: str = ""
    try:
        directory_fd = _open_directory_fd(destination.parent)
        for _ in range(16):
            candidate = f".{destination.name}.{secrets.token_hex(8)}.tmp"
            flags = (
                os.O_RDWR
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            try:
                descriptor = os.open(
                    candidate, flags, 0o600, dir_fd=directory_fd
                )
            except FileExistsError:
                continue
            temporary_name = candidate
            break
        else:
            raise SupportBundleError("无法创建唯一的支持包临时文件")

        with os.fdopen(descriptor, "w+b") as temporary:
            temporary_metadata = _write_archive_stream(temporary, files)
            if not _same_identity(temporary_metadata, os.fstat(temporary.fileno())):
                raise SupportBundleError("支持包临时文件在写入期间发生变化")

        try:
            existing = os.stat(
                destination.name, dir_fd=directory_fd, follow_symlinks=False
            )
        except FileNotFoundError:
            pass
        else:
            if _is_link_like(existing) or not stat.S_ISREG(existing.st_mode):
                raise SupportBundleError("支持包输出路径不能是链接或特殊文件")

        os.replace(
            temporary_name,
            destination.name,
            src_dir_fd=directory_fd,
            dst_dir_fd=directory_fd,
        )
        temporary_name = ""
        published = os.stat(
            destination.name, dir_fd=directory_fd, follow_symlinks=False
        )
        if (
            _is_link_like(published)
            or not stat.S_ISREG(published.st_mode)
            or not _same_identity(temporary_metadata, published)
        ):
            try:
                os.unlink(destination.name, dir_fd=directory_fd)
            except OSError:
                pass
            raise SupportBundleError("无法安全发布支持包文件")
        os.fsync(directory_fd)
    except (OSError, zipfile.BadZipFile, SupportBundleError) as exc:
        if temporary_name and directory_fd >= 0:
            try:
                os.unlink(temporary_name, dir_fd=directory_fd)
            except OSError:
                pass
        if isinstance(exc, SupportBundleError):
            raise
        raise SupportBundleError(str(exc)) from exc
    finally:
        if directory_fd >= 0:
            os.close(directory_fd)


def _write_private_archive_path(destination: Path, files: dict[str, bytes]) -> None:
    """Windows 回退：托盘默认写入当前用户 LOCALAPPDATA 私有目录。"""
    temporary_name: str = ""
    try:
        parent_metadata = _validate_directory_chain(destination.parent)
        with tempfile.NamedTemporaryFile(
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as temporary:
            temporary_name = temporary.name
            temporary_metadata = _write_archive_stream(temporary, files)

        temporary_path = Path(temporary_name)
        closed_metadata = temporary_path.lstat()
        current_parent = destination.parent.lstat()
        if (
            _is_link_like(closed_metadata)
            or not stat.S_ISREG(closed_metadata.st_mode)
            or not _same_identity(temporary_metadata, closed_metadata)
            or _is_link_like(current_parent)
            or not stat.S_ISDIR(current_parent.st_mode)
            or not _same_identity(parent_metadata, current_parent)
        ):
            raise SupportBundleError("支持包路径在发布前发生变化")
        os.replace(temporary_path, destination)
        published = destination.lstat()
        if (
            _is_link_like(published)
            or not stat.S_ISREG(published.st_mode)
            or not _same_identity(temporary_metadata, published)
            or not protect_private_file(destination)
        ):
            destination.unlink(missing_ok=True)
            raise SupportBundleError("无法安全发布支持包文件")
    except (OSError, zipfile.BadZipFile, SupportBundleError) as exc:
        if temporary_name:
            try:
                Path(temporary_name).unlink(missing_ok=True)
            except OSError:
                pass
        if isinstance(exc, SupportBundleError):
            raise
        raise SupportBundleError(str(exc)) from exc


def _write_private_archive(destination: Path, files: dict[str, bytes]) -> None:
    if os.name == "posix":
        _write_private_archive_posix(destination, files)
    else:
        _write_private_archive_path(destination, files)


def create_support_bundle(
    paths: RuntimePaths,
    *,
    output: Path | None = None,
    host: str = "0.0.0.0",
    port: int = DEFAULT_WEB_PORT,
    resolve_endpoint: Callable[[dict[str, str]], tuple[str, int, DiagnosticCheck | None]] | None = None,
    log_lines: int = 300,
) -> Path:
    """创建支持包；不包含数据库、token 或原始 user.env。"""
    if output is None:
        directory = Path.cwd() if os.access(".", os.W_OK | os.X_OK) else paths.data_dir / "support"
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        output = directory / f"mediaflux-support-{stamp}.zip"
    destination = _absolute_path_without_links(Path(output).expanduser())
    protected = protected_runtime_output_target(paths, destination)
    if protected is not None:
        raise SupportBundleError(
            f"支持包输出不能覆盖 MediaFlux 运行文件：{protected.name}"
        )
    _ensure_directory_chain(destination.parent)
    _validate_directory_chain(destination.parent)
    _validate_destination(destination)

    config_values, config_error = _read_config_snapshot(paths)
    extra_checks = []
    if resolve_endpoint is not None:
        host, port, endpoint_check = resolve_endpoint(config_values)
        if endpoint_check is not None:
            extra_checks.append(endpoint_check)
    if config_error:
        missing = config_error == "FileNotFoundError"
        extra_checks.append(DiagnosticCheck(
            "config_snapshot", "warning" if missing else "error",
            "未读到 user.env 快照，配置可能尚未初始化或正在保存。" if missing else f"无法读取 user.env 快照：{config_error}。",
            "请在配置保存完成后重新生成支持包。" if missing else "检查 user.env 的格式和读取权限。",
        ))
    try:
        report = run_diagnostics(paths, host=host, port=port)
    except Exception as exc:  # noqa: BLE001 - 诊断失败不应阻断支持包生成。
        report = DiagnosticReport(
            (
                DiagnosticCheck(
                    "diagnostics_runtime",
                    "error",
                    f"运行诊断失败：{type(exc).__name__}",
                    "请查看 logs.txt 中的本地日志。",
                ),
            )
        )
    if extra_checks:
        report = DiagnosticReport((*report.checks, *extra_checks))

    log_path = paths.log_dir / "app.log"
    log_limit = max(1, min(log_lines, 1000))
    log = _tail_redacted_log(log_path, log_limit)
    captured_at = datetime.now(timezone.utc).isoformat()
    runtime = {
        "paths": {
            "program_dir": _display_path(paths.program_dir),
            "data_dir": _display_path(paths.data_dir),
            "config_dir": _display_path(paths.config_dir),
            "cache_dir": _display_path(paths.cache_dir),
            "log_dir": _display_path(paths.log_dir),
            "strm_dir": _display_path(paths.strm_dir),
            "trash_dir": _display_path(paths.trash_dir),
        },
        "service_endpoint": {"host": host, "port": port},
        "generated_at": captured_at,
        "log_capture": {
            "source": log_path.name,
            "includes_rotated_files": False,
            "captured_at": captured_at,
            "status": log.status,
            "line_limit": log_limit,
            "lines": log.lines,
            "first_record_time": log.first_record_time,
            "last_record_time": log.last_record_time,
            "truncated": log.truncated,
        },
        "privacy": {
            "local_only": True,
            "excluded": ["database", "tokens", "raw user.env", "media file listings"],
        },
    }
    config_payload = {
        "values": redact_config(config_values),
        "read_error": config_error,
        "redacted": True,
    }
    files = {
        "build-info.json": _json_bytes(BuildInfo.current().as_dict()),
        "runtime.json": _json_bytes(runtime),
        "diagnostics.json": _json_bytes(report.as_dict()),
        "config-redacted.json": _json_bytes(config_payload),
        "logs.txt": log.text.encode(),
    }

    _write_private_archive(destination, files)
    return destination
