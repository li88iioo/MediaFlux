"""MediaFlux 本地备份、校验与原子恢复。"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import zlib
from contextlib import closing, contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import IO, TYPE_CHECKING, Any, TypedDict

from app.private_files import protect_private_stream
from app.runtime_paths import RuntimePaths, protected_runtime_output_target
from app.version import BuildInfo

if TYPE_CHECKING:
    from app.agent.feature_gate import RuntimeFence
    from app.modules.process_lock import CrossProcessLock


BACKUP_FORMAT_VERSION = 3
_BACKUP_BUSY_SECONDS = 10.0
_FULL_SNAPSHOT_REQUIRED = {"database/mediaflux.db", "config/user.env"}
_GUANGYA_TOKEN = "data/guangya_token.json"
_GUANGYA_GENERATION = "data/guangya_token.json.generation"
_OPTIONAL_PAYLOADS = {_GUANGYA_TOKEN, _GUANGYA_GENERATION}
_LEGACY_PAYLOADS = _FULL_SNAPSHOT_REQUIRED | {_GUANGYA_TOKEN}
_ALLOWED_PAYLOADS = _FULL_SNAPSHOT_REQUIRED | _OPTIONAL_PAYLOADS


class BackupError(RuntimeError):
    """备份无法被安全创建、校验或恢复。"""


@dataclass(frozen=True)
class BackupManifest:
    payload: dict[str, Any]

    @property
    def entries(self) -> tuple[dict[str, Any], ...]:
        raw = self.payload.get("entries", [])
        return tuple(item for item in raw if isinstance(item, dict))

    def as_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(self.payload, ensure_ascii=False))


def _safe_read_regular(path: Path) -> bytes | None:
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise BackupError(f"拒绝读取非普通单链接文件：{path}")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise BackupError(f"备份源在读取期间变为不安全文件：{path}")
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise BackupError(f"备份源在读取期间被替换：{path}")
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(descriptor)


def _parse_guangya_generation(payload: bytes) -> int:
    try:
        generation = int(payload.decode("utf-8").strip())
        if generation >= 0:
            return generation
    except ValueError:
        pass
    raise BackupError("光鸭登录世代文件无效")


def _snapshot_guangya_credentials(paths: RuntimePaths) -> dict[str, bytes]:
    from app.clients.guangya import _shared_token_process_lock

    mapping = _restore_mapping(paths)
    lock = _shared_token_process_lock(paths.token_file)
    if not lock.acquire():
        raise BackupError("无法锁定光鸭登录记录以创建备份")
    try:
        token = _safe_read_regular(mapping[_GUANGYA_TOKEN])
        generation = _safe_read_regular(mapping[_GUANGYA_GENERATION])
    finally:
        lock.release()
    credentials = {}
    if token is not None:
        credentials[_GUANGYA_TOKEN] = token
        # 仍在使用早期登录文件的实例读到的是世代 0，也要明确记录。
        if generation is None:
            generation = b"0"
    if generation is not None:
        credentials[_GUANGYA_GENERATION] = generation
    return credentials


def _sqlite_backup_file(
    path: Path,
    target_path: Path,
    source_connection: sqlite3.Connection | None = None,
) -> int | None:
    """在线一致性快照留在私有临时目录，避免把整个库装入内存。"""
    from app.database import readonly_connection

    if source_connection is None and not path.exists():
        return None
    try:
        source_context = (
            readonly_connection(path.resolve(), timeout=0)
            if source_connection is None else nullcontext(source_connection)
        )
        with source_context as source, closing(sqlite3.connect(target_path)) as target:
            # backup 会在 BUSY/LOCKED 后自行重试。只限制等锁，不中断大库的正常复制。
            deadline = time.monotonic() + _BACKUP_BUSY_SECONDS

            def check_busy(status: int, _remaining: int, _total: int) -> None:
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() >= deadline:
                    raise BackupError("SQLite 数据库持续被占用，已取消本次备份，请稍后重试")

            source.backup(target, progress=check_busy)
            return _validated_schema_version(target)
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite 在线备份失败：{exc}") from exc


def _validated_schema_version(connection: sqlite3.Connection) -> int:
    from app.database import has_mediaflux_history

    if not has_mediaflux_history(connection):
        raise BackupError("备份数据库缺少可识别的 MediaFlux 整理日志结构")
    if (connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or connection.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise BackupError("备份数据库完整性校验失败")
    return int(connection.execute("PRAGMA user_version").fetchone()[0])


def _snapshot_authorization(
    payloads: dict[str, Path],
) -> tuple[RuntimeFence | None, dict[str, str] | None]:
    """创建、校验和还原使用同一组快照字节核对配置与授权。"""
    from app.agent.feature_gate import RUNTIME_FENCE_KEY, read_runtime_fence
    from app.env_file import read_env_bytes

    env = payloads.get("config/user.env")
    try:
        values = read_env_bytes(env.read_bytes()) if env is not None else None
    except (OSError, ValueError) as exc:
        raise BackupError("备份 user.env 无法解析") from exc
    token = payloads.get(_GUANGYA_TOKEN)
    if token is not None:
        try:
            if not isinstance(json.loads(token.read_text(encoding="utf-8")), dict):
                raise ValueError("expected object")
        except (OSError, ValueError, RecursionError) as exc:
            raise BackupError("备份 guangya_token.json 无法解析为登录记录") from exc
    generation = payloads.get(_GUANGYA_GENERATION)
    if generation is not None:
        _parse_guangya_generation(generation.read_bytes())
    database = payloads.get("database/mediaflux.db")
    if database is None:
        return None, values
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
            settings = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_kv'")
            if not settings.fetchone() or not conn.execute(
                "SELECT 1 FROM settings_kv WHERE key=?", (RUNTIME_FENCE_KEY,)
            ).fetchone():
                return None, values
            fence = read_runtime_fence(conn)
    except (RuntimeError, sqlite3.Error) as exc:
        raise BackupError("备份运行授权记录损坏") from exc
    if fence.phase != "stable":
        raise BackupError("备份运行授权处于未完成变更状态")
    return fence, values


def _entry(name: str, path: Path) -> dict[str, Any]:
    fingerprint = _regular_file_fingerprint(path)
    if fingerprint is None:
        raise BackupError(f"备份快照不存在：{name}")
    return {"name": name, **fingerprint}


def _copy_stream(source: IO[bytes], target: IO[bytes]) -> dict[str, Any]:
    """复制与哈希共享同一批有界字节，供校验暂存和事务恢复使用。"""
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(1024 * 1024):
        target.write(chunk)
        size += len(chunk)
        digest.update(chunk)
    return {"size": size, "sha256": digest.hexdigest()}


def _default_backup_path(paths: RuntimePaths, reason: str) -> Path:
    safe_reason = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in reason).strip("-")
    safe_reason = safe_reason[:40] or "manual"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return paths.backup_dir / f"mediaflux-{stamp}-{safe_reason}-{uuid.uuid4().hex[:8]}.zip"


def create_backup(
    paths: RuntimePaths,
    *,
    output: Path | None = None,
    reason: str = "manual",
    source_connection: sqlite3.Connection | None = None,
    include_settings: bool = True,
) -> Path:
    """在配置与恢复锁内创建同一代快照，包括 SQLite 的 WAL 状态。"""
    with (
        config_snapshot_guard(paths),
        _backup_operation_guard(paths),
        tempfile.TemporaryDirectory(prefix="mediaflux-sqlite-backup-") as temporary,
    ):
        if _read_restore_journal(paths) is not None:
            raise BackupError("上次恢复尚未结束，请启动服务完成恢复后再创建备份")
        destination = (Path(output) if output is not None else _default_backup_path(paths, reason)).expanduser().resolve()
        protected = protected_runtime_output_target(paths, destination)
        generation_path = _restore_mapping(paths)[_GUANGYA_GENERATION]
        if destination == generation_path.resolve() or (
            destination.exists() and generation_path.exists() and destination.samefile(generation_path)
        ):
            protected = generation_path
        if protected is not None:
            raise BackupError(f"备份输出不能覆盖 MediaFlux 运行文件：{protected.name}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        payloads: dict[str, Path] = {}
        database_snapshot = Path(temporary) / "mediaflux.db"
        schema_version = _sqlite_backup_file(paths.database_path, database_snapshot, source_connection)
        if schema_version is not None:
            payloads["database/mediaflux.db"] = database_snapshot
        if include_settings:
            settings = _snapshot_guangya_credentials(paths)
            env = _safe_read_regular(paths.env_file)
            if env is not None:
                settings["config/user.env"] = env
            for name, payload in settings.items():
                staged = Path(temporary) / Path(name).name
                staged.write_bytes(payload)
                payloads[name] = staged
        full_snapshot = _FULL_SNAPSHOT_REQUIRED <= payloads.keys()
        if not full_snapshot and _GUANGYA_TOKEN not in payloads:
            # 部分包不删除目标登录记录，也不能给目标账号安装源实例的世代。
            payloads.pop(_GUANGYA_GENERATION, None)
        if not payloads:
            raise BackupError("没有可备份的 MediaFlux 数据")

        _snapshot_authorization(payloads)
        if not full_snapshot and destination.exists():
            # 轮换只读取旧包中央目录，无需重新解压数据库。
            try:
                with zipfile.ZipFile(destination) as prior:
                    prior_names = set(prior.namelist())
            except (OSError, zipfile.BadZipFile) as exc:
                raise BackupError("无法核对已有备份，部分备份请使用新的输出路径") from exc
            if (prior_names & _ALLOWED_PAYLOADS) - payloads.keys():
                raise BackupError("已有备份包含本次缺失的数据库、配置或登录记录，已保留原包；部分备份请另存")
        build = BuildInfo.current()
        manifest = {
            "format_version": BACKUP_FORMAT_VERSION,
            "scope": "full" if full_snapshot else "partial",
            "absent_entries": sorted(_ALLOWED_PAYLOADS - payloads.keys()) if full_snapshot else [],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "reason": (reason or "manual")[:100],
            "build": build.as_dict(),
            "database_schema_version": schema_version or 0,
            "entries": [_entry(name, payloads[name]) for name in sorted(payloads)],
        }
        manifest_payload = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")

        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent, delete=False
            ) as handle:
                temporary_path = Path(handle.name)
                try:
                    os.chmod(temporary_path, 0o600)
                except OSError:
                    pass
                with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr("manifest.json", manifest_payload)
                    for name in sorted(payloads):
                        archive.write(payloads[name], name)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary_path, destination)
            temporary_path = None
            _fsync_directory(destination.parent)
        except (OSError, zipfile.BadZipFile) as exc:
            raise BackupError(str(exc)) from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return destination


def _safe_archive_name(name: str) -> str:
    pure = PurePosixPath(name)
    if not name or pure.is_absolute() or ".." in pure.parts or "\\" in name:
        raise BackupError(f"备份包含不安全路径：{name}")
    normalized = str(pure)
    if normalized not in _ALLOWED_PAYLOADS and normalized != "manifest.json":
        raise BackupError(f"备份包含未授权条目：{name}")
    return normalized


def _verify_sqlite(path: Path) -> int:
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            return _validated_schema_version(connection)
    except sqlite3.Error as exc:
        raise BackupError(f"备份数据库无法读取：{exc}") from exc


def _verify_and_stage(
    archive_path: Path,
    staging_paths: dict[str, Path],
) -> tuple[BackupManifest, dict[str, Path], RuntimeFence | None, dict[str, str] | None]:
    """打开归档一次，校验并流式写入调用方持有的暂存文件。"""
    path = Path(archive_path).expanduser().resolve()
    payloads: dict[str, Path] = {}
    try:
        with zipfile.ZipFile(path) as archive:
            raw_names = archive.namelist()
            if len(raw_names) != len(set(raw_names)):
                raise BackupError("备份包含重复条目")
            names = {_safe_archive_name(name) for name in raw_names}
            if "manifest.json" not in names:
                raise BackupError("备份缺少 manifest.json")
            try:
                manifest = json.loads(archive.read("manifest.json"))
            except (ValueError, KeyError) as exc:
                raise BackupError("备份 manifest 无效") from exc
            if not isinstance(manifest, dict) or manifest.get("format_version") not in {1, 2, BACKUP_FORMAT_VERSION}:
                raise BackupError("不支持的备份格式版本")
            version = manifest["format_version"]
            allowed = _ALLOWED_PAYLOADS if version == BACKUP_FORMAT_VERSION else _LEGACY_PAYLOADS
            entries = manifest.get("entries")
            if not isinstance(entries, list) or not entries:
                raise BackupError("备份 manifest 没有有效条目")
            expected_names: set[str] = set()
            for entry in entries:
                if not isinstance(entry, dict):
                    raise BackupError("备份 manifest 条目无效")
                name = _safe_archive_name(str(entry.get("name") or ""))
                if name == "manifest.json" or name in expected_names:
                    raise BackupError("备份 manifest 条目重复")
                if name not in allowed:
                    raise BackupError(f"此备份版本不支持条目：{name}")
                expected_names.add(name)
                expected_size = int(entry.get("size", -1))
                if archive.getinfo(name).file_size != expected_size:
                    raise BackupError(f"备份条目大小不匹配：{name}")
                staged = staging_paths[name]
                staged.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(name) as source, _open_private(staged) as target:
                    fingerprint = _copy_stream(source, target)
                if fingerprint["size"] != expected_size:
                    raise BackupError(f"备份条目大小不匹配：{name}")
                if fingerprint["sha256"] != str(entry.get("sha256") or ""):
                    raise BackupError(f"备份条目哈希不匹配：{name}")
                payloads[name] = staged
            if names != expected_names | {"manifest.json"}:
                raise BackupError("备份内容与 manifest 不一致")
            # v1 缺条目仅表示未备份。后续版本的完整快照须覆盖该版本的受管文件。
            absent = manifest.get("absent_entries", [])
            if version == 1:
                if "absent_entries" in manifest or "scope" in manifest:
                    raise BackupError("历史备份不能声明文件缺席")
            else:
                scope = manifest.get("scope")
                if scope not in {"full", "partial"} or not isinstance(absent, list):
                    raise BackupError("备份快照范围无效")
                if any(not isinstance(name, str) or name not in allowed for name in absent):
                    raise BackupError("备份缺席条目无效")
                if len(absent) != len(set(absent)) or expected_names & set(absent):
                    raise BackupError("备份条目与缺席状态冲突")
                if scope == "full":
                    if (
                        not _FULL_SNAPSHOT_REQUIRED <= expected_names
                        or expected_names | set(absent) != allowed
                    ):
                        raise BackupError("完整备份缺少受管文件状态")
                elif absent:
                    raise BackupError("部分备份不能声明文件缺席")
            if version == BACKUP_FORMAT_VERSION:
                if _GUANGYA_TOKEN in payloads and _GUANGYA_GENERATION not in payloads:
                    raise BackupError("备份登录记录缺少对应的光鸭登录世代")
                if manifest["scope"] == "partial" and _GUANGYA_GENERATION in payloads and _GUANGYA_TOKEN not in payloads:
                    raise BackupError("部分备份的光鸭世代缺少对应的登录记录")
            database_payload = payloads.get("database/mediaflux.db")
            if database_payload is not None:
                actual_schema_version = _verify_sqlite(database_payload)
                try:
                    manifest_schema_version = int(manifest.get("database_schema_version", -1))
                except (TypeError, ValueError) as exc:
                    raise BackupError("备份数据库版本字段无效") from exc
                if manifest_schema_version != actual_schema_version:
                    raise BackupError("备份数据库版本与 manifest 不一致")
    except FileNotFoundError as exc:
        raise BackupError(f"备份文件不存在：{path}") from exc
    except (zipfile.BadZipFile, EOFError, zlib.error) as exc:
        raise BackupError("备份不是有效 ZIP 文件") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise BackupError("备份 manifest 与归档内容不一致") from exc
    fence, values = _snapshot_authorization(payloads)
    return BackupManifest(manifest), payloads, fence, values


def verify_backup(archive_path: Path) -> BackupManifest:
    """验证条目白名单、哈希和 SQLite 完整性，不触碰运行数据。"""
    with tempfile.TemporaryDirectory(prefix="mediaflux-backup-verify-") as temporary:
        staging_paths = {name: Path(temporary) / name for name in _ALLOWED_PAYLOADS}
        manifest, *_ = _verify_and_stage(archive_path, staging_paths)
        return manifest


_RESTORE_JOURNAL_VERSION = 2
_RESTORE_STAGING_VERSION = 3
_RESTORE_JOURNAL_NAME = ".mediaflux-restore.journal.json"
_UNSUPPORTED_DIRECTORY_FSYNC_ERRNOS = {
    errno.EINVAL,
    errno.ENOTSUP,
    errno.EOPNOTSUPP,
}


def _restore_mapping(paths: RuntimePaths) -> dict[str, Path]:
    return {
        "database/mediaflux.db": paths.database_path,
        "config/user.env": paths.env_file,
        _GUANGYA_TOKEN: paths.token_file,
        _GUANGYA_GENERATION: paths.token_file.with_name(f".{paths.token_file.name}.generation"),
    }


def _restore_journal_path(paths: RuntimePaths) -> Path:
    return paths.data_dir / _RESTORE_JOURNAL_NAME


def _restore_journal_temporary(paths: RuntimePaths) -> Path:
    return paths.data_dir / f"{_RESTORE_JOURNAL_NAME}.tmp"


def _restore_artifacts(target: Path, transaction_id: str) -> tuple[Path, Path]:
    prefix = f".{target.name}.restore.{transaction_id}"
    return target.parent / f"{prefix}.tmp", target.parent / f"{prefix}.bak"


def _fsync_directory(directory: Path) -> None:
    if os.name == "nt":  # pragma: no cover - Windows 不支持目录 fsync
        return
    try:
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError as exc:
        if exc.errno in _UNSUPPORTED_DIRECTORY_FSYNC_ERRNOS:
            return
        raise BackupError(f"无法打开恢复目录进行持久化：{directory}") from exc
    try:
        os.fsync(descriptor)
    except OSError as exc:
        if exc.errno not in _UNSUPPORTED_DIRECTORY_FSYNC_ERRNOS:
            raise BackupError(f"恢复目录持久化失败：{directory}") from exc
    finally:
        os.close(descriptor)


def _regular_file_fingerprint(path: Path, *, sync: bool = False) -> dict[str, Any] | None:
    """安全读取普通单链接文件的大小与哈希；不存在时返回 None。"""
    try:
        if path.is_symlink():
            raise BackupError(f"拒绝访问符号链接文件：{path}")
        before = os.lstat(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(before.st_mode) or not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise BackupError(f"拒绝访问非普通单链接文件：{path}")
    flags = (os.O_RDWR if sync else os.O_RDONLY) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1:
            raise BackupError(f"恢复文件在读取期间变为不安全文件：{path}")
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise BackupError(f"恢复文件在读取期间被替换：{path}")
        if sync:
            os.fsync(descriptor)
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
        return {"size": size, "sha256": digest.hexdigest()}
    finally:
        os.close(descriptor)


def _open_private(path: Path) -> IO[bytes]:
    handle = open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600))
    protect_private_stream(handle)
    return handle


def _validate_transaction_id(value: Any) -> str:
    text = str(value or "").strip().lower()
    try:
        parsed = uuid.UUID(hex=text)
    except (ValueError, AttributeError) as exc:
        raise BackupError("恢复 journal 的事务标识无效") from exc
    if parsed.hex != text:
        raise BackupError("恢复 journal 的事务标识无效")
    return text


def _validate_fingerprint(value: Any, *, allow_none: bool = False) -> dict[str, Any] | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, dict) or set(value) != {"size", "sha256"}:
        raise BackupError("恢复 journal 的文件指纹无效")
    size = value.get("size")
    digest = str(value.get("sha256") or "")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise BackupError("恢复 journal 的文件大小无效")
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest.lower()):
        raise BackupError("恢复 journal 的文件哈希无效")
    return {"size": size, "sha256": digest.lower()}


def _validated_journal(paths: RuntimePaths, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise BackupError("恢复 journal 格式无效")
    version = payload.get("version")
    phase = str(payload.get("phase") or "")
    staging = phase == "staging"
    versions = (_RESTORE_STAGING_VERSION,) if staging else (1, _RESTORE_JOURNAL_VERSION)
    if type(version) is not int or version not in versions:
        raise BackupError("恢复 journal 格式无效")
    if not staging and phase not in {"prepared", "committed"}:
        raise BackupError("恢复 journal 阶段无效")
    transaction_id = _validate_transaction_id(payload.get("transaction_id"))
    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, list) or (not staging and not raw_entries):
        raise BackupError("恢复 journal 没有有效条目")
    if staging and raw_entries:
        raise BackupError("恢复 journal 暂存阶段不能包含正式发布条目")
    mapping = _restore_mapping(paths)
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_entries:
        if not isinstance(raw, dict) or set(raw) != {"name", "had_target", "old", "new"}:
            raise BackupError("恢复 journal 条目无效")
        name = str(raw.get("name") or "")
        if name not in mapping or name in seen or version == 1 and name == _GUANGYA_GENERATION:
            raise BackupError("恢复 journal 包含未知或重复条目")
        seen.add(name)
        had_target = raw.get("had_target")
        if not isinstance(had_target, bool):
            raise BackupError("恢复 journal 的旧文件状态无效")
        old = _validate_fingerprint(raw.get("old"), allow_none=not had_target)
        if had_target and old is None:
            raise BackupError("恢复 journal 缺少旧文件指纹")
        if not had_target and raw.get("old") is not None:
            raise BackupError("恢复 journal 的旧文件指纹冲突")
        new = _validate_fingerprint(
            raw.get("new"),
            allow_none=version >= 2 and name in _OPTIONAL_PAYLOADS,
        )
        entries.append({
            "name": name,
            "had_target": had_target,
            "old": old,
            "new": new,
        })
    return {
        "version": version,
        "transaction_id": transaction_id,
        "phase": phase,
        "entries": entries,
    }


def _read_restore_journal(paths: RuntimePaths) -> dict[str, Any] | None:
    path = _restore_journal_path(paths)
    raw = _safe_read_regular(path)
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise BackupError("恢复 journal 无法解析") from exc
    return _validated_journal(paths, payload)


def _write_restore_journal(paths: RuntimePaths, journal: dict[str, Any]) -> None:
    validated = _validated_journal(paths, journal)
    path = _restore_journal_path(paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    _regular_file_fingerprint(path)
    temporary = _restore_journal_temporary(paths)
    payload = json.dumps(validated, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with _open_private(temporary) as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_directory(path.parent)


def _delete_restore_journal(paths: RuntimePaths) -> None:
    path = _restore_journal_path(paths)
    if _regular_file_fingerprint(path) is None:
        return
    path.unlink()
    _fsync_directory(path.parent)


def _unlink_matching(path: Path, expected: dict[str, Any] | None) -> None:
    actual = _regular_file_fingerprint(path)
    if actual is None:
        return
    if actual != expected:
        raise BackupError(f"拒绝删除内容不匹配的恢复临时文件：{path}")
    path.unlink()
    _fsync_directory(path.parent)


def _unlink_unpublished(path: Path) -> None:
    """仅回收事务拥有但尚无完整内容指纹的文件。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise BackupError(f"拒绝删除不安全的恢复文件：{path}")
    path.unlink()
    _fsync_directory(path.parent)


def _cleanup_database_sidecars(database: Path) -> None:
    for suffix in ("-wal", "-shm", "-journal"):
        _unlink_unpublished(database.with_name(database.name + suffix))


def _recover_staging(paths: RuntimePaths, journal: dict[str, Any]) -> None:
    for name, target in _restore_mapping(paths).items():
        temporary, previous = _restore_artifacts(target, journal["transaction_id"])
        if os.path.lexists(previous):
            raise BackupError(f"恢复仍在暂存阶段，但已存在原文件副本：{previous}")
        if name == "database/mediaflux.db":
            _cleanup_database_sidecars(temporary)
        _unlink_unpublished(temporary)
    _delete_restore_journal(paths)


def _recover_prepared(paths: RuntimePaths, journal: dict[str, Any]) -> None:
    mapping = _restore_mapping(paths)
    transaction_id = journal["transaction_id"]
    for entry in reversed(journal["entries"]):
        target = mapping[entry["name"]]
        temporary, backup = _restore_artifacts(target, transaction_id)
        current = _regular_file_fingerprint(target)
        previous = _regular_file_fingerprint(backup)
        old = entry["old"]
        new = entry["new"]
        if entry["had_target"]:
            if previous is not None:
                if previous != old:
                    raise BackupError(f"恢复旧文件副本内容不匹配：{backup}")
                if current is None or current == new:
                    os.replace(backup, target)
                    _fsync_directory(target.parent)
                elif current == old:
                    backup.unlink()
                    _fsync_directory(backup.parent)
                else:
                    raise BackupError(f"恢复目标已被外部修改：{target}")
            elif current != old:
                if current == new:
                    raise BackupError(f"恢复目标旧版本缺失，无法安全回滚：{target}")
                raise BackupError(f"恢复目标状态无法判定：{target}")
        else:
            if previous is not None:
                raise BackupError(f"原本不存在的恢复目标出现旧副本：{backup}")
            if current is not None:
                if current != new:
                    raise BackupError(f"恢复目标已被外部创建或修改：{target}")
                target.unlink()
                _fsync_directory(target.parent)
        _unlink_matching(temporary, new)
    _delete_restore_journal(paths)


def _recover_committed(paths: RuntimePaths, journal: dict[str, Any]) -> None:
    mapping = _restore_mapping(paths)
    transaction_id = journal["transaction_id"]
    restored_database = False
    for entry in journal["entries"]:
        target = mapping[entry["name"]]
        temporary, backup = _restore_artifacts(target, transaction_id)
        if _regular_file_fingerprint(target) != entry["new"]:
            raise BackupError(f"已提交的恢复目标内容不匹配：{target}")
        _unlink_matching(temporary, entry["new"])
        if entry["had_target"]:
            _unlink_matching(backup, entry["old"])
        elif _regular_file_fingerprint(backup) is not None:
            raise BackupError(f"原本不存在的恢复目标出现旧副本：{backup}")
        restored_database = restored_database or entry["name"] == "database/mediaflux.db"
    if restored_database:
        _cleanup_database_sidecars(paths.database_path)
        formats = sys.modules.get("app.modules.recognition.formats")
        invalidate_cache = getattr(formats, "invalidate_cache", None)
        if callable(invalidate_cache):
            invalidate_cache()
    _delete_restore_journal(paths)


def _recover_pending_restore_unlocked(paths: RuntimePaths) -> str | None:
    journal = _read_restore_journal(paths)
    _unlink_unpublished(_restore_journal_temporary(paths))
    if journal is None:
        return None
    phase = journal["phase"]
    if phase == "staging":
        _recover_staging(paths, journal)
    elif phase == "prepared":
        _recover_prepared(paths, journal)
    else:
        _recover_committed(paths, journal)
    return phase


@contextmanager
def _backup_operation_guard(paths: RuntimePaths):
    from app.modules.process_lock import CrossProcessLock

    lock = CrossProcessLock("backup-restore", directory=paths.data_dir)
    if not lock.acquire(blocking=True):  # pragma: no cover - blocking lock returns true or raises
        raise BackupError("另一个备份恢复任务正在运行")
    try:
        yield
    finally:
        lock.release()


_CONFIG_SNAPSHOT_OWNERS = threading.local()


@contextmanager
def config_snapshot_guard(paths: RuntimePaths):
    """串行配置快照；仅同进程、同线程、同实际锁文件可嵌套复用。"""
    from app.modules.process_lock import CrossProcessLock

    lock = CrossProcessLock("config-snapshot", directory=paths.data_dir)
    identity = (os.getpid(), threading.get_ident(), lock.path.resolve())
    owners = getattr(_CONFIG_SNAPSHOT_OWNERS, "active", None)
    if owners is None:
        owners = _CONFIG_SNAPSHOT_OWNERS.active = set()
    if identity in owners:
        yield
        return
    if not lock.acquire(blocking=True):  # pragma: no cover - blocking lock returns true or raises
        raise BackupError("另一个配置保存或备份任务正在运行")
    try:
        owners.add(identity)
        yield
    finally:
        owners.discard(identity)
        # A fork child may unwind an inherited context, but must never LOCK_UN
        # the parent's open-file-description. Abnormal-parent-exit descriptor
        # cleanup is deliberately not a general fork-lifecycle contract here.
        if os.getpid() == identity[0]:
            lock.release()


class _RuntimeLifecycleEntry(TypedDict):
    lock: CrossProcessLock
    references: int


_RUNTIME_LIFECYCLE_REGISTRY_LOCK = threading.RLock()
_RUNTIME_LIFECYCLE_REGISTRY: dict[tuple[int, str], _RuntimeLifecycleEntry] = {}


def _runtime_lifecycle_key(paths: RuntimePaths) -> tuple[int, str]:
    return os.getpid(), str(Path(paths.data_dir).expanduser().resolve())


@contextmanager
def runtime_lifecycle_guard(paths: RuntimePaths):
    """独占服务进程生命周期，同一进程内的多个 ASGI 上下文共享租约。"""
    from app.modules.process_lock import CrossProcessLock

    key = _runtime_lifecycle_key(paths)
    with _RUNTIME_LIFECYCLE_REGISTRY_LOCK:
        entry = _RUNTIME_LIFECYCLE_REGISTRY.get(key)
        if entry is None:
            lock = CrossProcessLock("runtime-lifecycle", directory=paths.data_dir)
            if not lock.acquire(blocking=False):
                # 该守卫服务于「启动服务」；恢复备份走
                # _exclusive_runtime_lifecycle_guard，提示语不可混用。
                raise BackupError(
                    "同一数据目录已有 MediaFlux 实例在运行，已拒绝重复启动；"
                    "请先停止正在运行的实例后重试"
                )
            try:
                from app.modules.runtime_layout import require_runtime_layout

                require_runtime_layout(paths)
            except BaseException:
                lock.release()
                raise
            entry = _RuntimeLifecycleEntry(lock=lock, references=0)
            _RUNTIME_LIFECYCLE_REGISTRY[key] = entry
        entry["references"] = entry["references"] + 1

    release_lock = None
    try:
        yield
    finally:
        with _RUNTIME_LIFECYCLE_REGISTRY_LOCK:
            current = _RUNTIME_LIFECYCLE_REGISTRY.get(key)
            if current is not entry:  # pragma: no cover - internal invariant
                raise RuntimeError("runtime lifecycle registry corrupted")
            current["references"] = current["references"] - 1
            if current["references"] == 0:
                _RUNTIME_LIFECYCLE_REGISTRY.pop(key, None)
                release_lock = current["lock"]
        if release_lock is not None:
            release_lock.release()


@contextmanager
def _exclusive_runtime_lifecycle_guard(paths: RuntimePaths):
    """恢复专用的非重入生命周期锁；即使同进程服务在运行也必须拒绝。"""
    from app.modules.process_lock import CrossProcessLock

    lock = CrossProcessLock("runtime-lifecycle", directory=paths.data_dir)
    if not lock.acquire(blocking=False):
        raise BackupError("MediaFlux 服务正在运行，请先停止服务后再恢复备份")
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _offline_restore_guard(paths: RuntimePaths):
    # 固定顺序：服务生命周期 -> 配置快照 -> 备份恢复，避免恢复 user.env
    # 与配置发布并发，也不与在线备份形成反向锁序。
    with _exclusive_runtime_lifecycle_guard(paths):
        with config_snapshot_guard(paths):
            with _backup_operation_guard(paths):
                yield


def recover_pending_restore(
    paths: RuntimePaths,
    *,
    lifecycle_lock_held: bool = False,
) -> bool:
    """在数据库打开前恢复被中断的多文件恢复事务。"""
    if lifecycle_lock_held:
        with config_snapshot_guard(paths):
            with _backup_operation_guard(paths):
                return _recover_pending_restore_unlocked(paths) is not None
    with _offline_restore_guard(paths):
        return _recover_pending_restore_unlocked(paths) is not None


def _publish_restore_files(
    paths: RuntimePaths,
    journal: dict[str, Any],
    payloads: dict[str, Path],
    absent_entries: list[str],
) -> None:
    mapping = _restore_mapping(paths)
    transaction_id = journal["transaction_id"]
    entries: list[dict[str, Any]] = []
    for name in (*payloads, *absent_entries):
        target = mapping[name]
        old = _regular_file_fingerprint(target)
        temporary, previous = _restore_artifacts(target, transaction_id)
        if os.path.lexists(previous):
            raise BackupError(f"恢复事务原文件副本已存在：{target}")
        staged = name in payloads
        new = _regular_file_fingerprint(temporary, sync=staged)
        if staged != (new is not None):
            raise BackupError(f"恢复暂存文件与归档状态不匹配：{target}")
        if staged:
            _fsync_directory(temporary.parent)
        entries.append({"name": name, "had_target": old is not None, "old": old, "new": new})

    journal.update(version=_RESTORE_JOURNAL_VERSION, phase="prepared", entries=entries)
    _write_restore_journal(paths, journal)
    for entry in entries:
        target = mapping[entry["name"]]
        temporary, previous = _restore_artifacts(target, transaction_id)
        current = _regular_file_fingerprint(target)
        if current != entry["old"]:
            raise BackupError(f"恢复目标在发布前被修改：{target}")
        if entry["had_target"]:
            os.replace(target, previous)
            _fsync_directory(target.parent)
        if entry["new"] is not None:
            os.replace(temporary, target)
            _fsync_directory(target.parent)
    journal["phase"] = "committed"
    _write_restore_journal(paths, journal)
    _recover_committed(paths, journal)


def _prepare_restored_database(
    paths: RuntimePaths,
    manifest: BackupManifest,
    database_payload: Path | None,
    fence: RuntimeFence | None,
    env_values: dict[str, str] | None,
) -> None:
    from app import config
    from app.agent.feature_gate import RUNTIME_FENCE_VERSION, _write_fence
    from app.database import SCHEMA_VERSION

    if database_payload is None:
        raise BackupError("完整恢复要求备份包含数据库")
    # schema 由已经完成哈希和完整性校验的暂存数据库核准。
    backup_schema_version = int(manifest.payload["database_schema_version"])
    if backup_schema_version > SCHEMA_VERSION:
        raise BackupError(
            f"备份数据库版本 {backup_schema_version} 高于当前程序支持的 {SCHEMA_VERSION}，已拒绝降级恢复"
        )

    with closing(sqlite3.connect(database_payload)) as restored, restored:
        # 恢复只发布一个数据库文件，授权也在这份已核验的数据库中重新绑定。
        if restored.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise BackupError("恢复数据库无法退出 WAL 模式")
        if fence is not None:
            if env_values is None:
                try:
                    env_payload, env_values = config.read_env_snapshot_no_recovery(paths.env_file)
                except (OSError, ValueError, config.AtomicPublishError) as exc:
                    raise BackupError("无法安全读取恢复后的 user.env，已拒绝恢复") from exc
                if env_payload is None:
                    raise BackupError("备份未包含 user.env，且现有配置不存在，无法绑定恢复授权")
            rebound = replace(
                fence,
                incarnation=uuid.uuid4().hex,
                epoch=1,
                config_digest=config._runtime_digest(env_values, legacy=fence.v != RUNTIME_FENCE_VERSION),
            )
            _write_fence(restored, rebound)
    _cleanup_database_sidecars(database_payload)


def _stage_unbound_guangya_generation(paths: RuntimePaths, database: Path, staged: Path) -> None:
    """没有源登录世代证据时，给恢复后的运行时分配独立世代，原回执保持待核验。"""
    previous = _safe_read_regular(_restore_mapping(paths)[_GUANGYA_GENERATION])
    current = 0
    if previous is not None:
        with suppress(BackupError):
            current = _parse_guangya_generation(previous)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
        columns = {column[1] for column in connection.execute("PRAGMA table_info(organize_operation_steps)")}
        if {"action", "state_before_json"} <= columns:
            retained, = connection.execute("""
                SELECT MAX(generation) FROM (
                    SELECT CASE WHEN json_valid(state_before_json)
                        THEN json_extract(state_before_json, '$.credential_generation') END AS generation
                      FROM organize_operation_steps WHERE action='delete'
                ) WHERE typeof(generation)='integer'
            """).fetchone()
            current = max(current, retained or 0)
    # 与其他实例的正常递增世代区分，并留出精确 JSON 整数范围内的后续递增空间。
    fresh = (1 << 51) + (uuid.uuid4().int % (1 << 51))
    with _open_private(staged) as handle:
        handle.write(str(max(current, fresh) + 1).encode("ascii"))


def restore_backup(paths: RuntimePaths, archive_path: Path) -> BackupManifest:
    """完整验证后事务替换数据库、配置与光鸭登录快照。调用方必须先停止服务。"""
    with _offline_restore_guard(paths):
        _recover_pending_restore_unlocked(paths)
        transaction_id = uuid.uuid4().hex
        journal: dict[str, Any] = {
            "version": _RESTORE_STAGING_VERSION,
            "transaction_id": transaction_id,
            "phase": "staging",
            "entries": [],
        }
        staging_paths = {
            name: _restore_artifacts(target, transaction_id)[0]
            for name, target in _restore_mapping(paths).items()
        }
        manifest: BackupManifest | None = None
        try:
            # 暂存归档数据前同步事务标识。核验直接写在目标文件系统，冷启动和
            # 重试都能定位未完成的文件，也不再在系统临时目录重复解包。
            _write_restore_journal(paths, journal)
            manifest, payloads, fence, env_values = _verify_and_stage(archive_path, staging_paths)
            database = payloads.get("database/mediaflux.db")
            _prepare_restored_database(paths, manifest, database, fence, env_values)
            absent = manifest.payload.get("absent_entries", [])
            if _GUANGYA_GENERATION not in payloads and _GUANGYA_GENERATION not in absent:
                generation = staging_paths[_GUANGYA_GENERATION]
                _stage_unbound_guangya_generation(paths, staging_paths["database/mediaflux.db"], generation)
                payloads[_GUANGYA_GENERATION] = generation
            _publish_restore_files(paths, journal, payloads, absent)
            return manifest
        except Exception as exc:
            try:
                phase = _recover_pending_restore_unlocked(paths)
                if phase is None and journal["phase"] == "committed":
                    # 日志已在收尾中删除，补齐目录同步后才确认提交完成。
                    _recover_committed(paths, journal)
                    _fsync_directory(paths.data_dir)
                    phase = "committed"
            except Exception as recovery_exc:
                raise BackupError(f"恢复事务未能自动收尾：{type(recovery_exc).__name__}") from exc
            if phase == "committed" and manifest is not None:
                return manifest
            if isinstance(exc, BackupError):
                raise
            raise BackupError(f"恢复过程中发生错误：{exc}") from exc
        except BaseException:
            if journal["phase"] == "staging":
                with suppress(Exception):
                    _recover_pending_restore_unlocked(paths)
            raise
