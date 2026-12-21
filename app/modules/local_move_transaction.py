"""本地媒体同盘/跨盘安全移动事务。"""
from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat as stat_module
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Generator, BinaryIO, Protocol, Sequence

from app.repositories import local_media as local_media_repo
from app.modules.local_path_mapping import assert_within
from app.modules.local_storage import (
    LocalContentChanged,
    LocalFileSnapshot,
    LocalFilesystemAdapter,
    LocalStorageError,
    move_entry_no_replace_at,
)
from app.modules.process_lock import CrossProcessLock


class MovePlanLike(Protocol):
    @property
    def source(self) -> LocalFileSnapshot: ...
    @property
    def target(self) -> Path: ...
    @property
    def role(self) -> str: ...
    @property
    def action(self) -> str: ...
    @property
    def expected_target_identity(self) -> tuple[int, int, int, int] | None: ...
    @property
    def retire_target(self) -> Path | None: ...
    @property
    def expected_retire_identity(self) -> tuple[int, int, int, int] | None: ...


class LocalMoveError(RuntimeError):
    """移动事务失败且已尽力回滚。"""

    def __init__(self, message: str, *, rollback_errors: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.rollback_errors = list(rollback_errors)


@dataclass(frozen=True)
class MovedItem:
    source: Path
    target: Path
    role: str
    cross_filesystem: bool
    published_identity: tuple[int, int, int, int]


@dataclass
class MoveTransactionResult:
    status: str
    moved: list[MovedItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rollback_errors: list[str] = field(default_factory=list)


# 所有本地媒体写事务共用同一把跨线程/跨进程锁。媒体移动频率低，粗粒度串行
# 比按路径派生多把锁更容易避免来源/目标根有交集时的锁遗漏。
_LOCAL_MEDIA_MOVE_LOCK = CrossProcessLock("local-media-move")


class LocalMoveTransaction:
    def __init__(
        self,
        source_roots: Sequence[Path],
        target_roots: Sequence[Path],
        *,
        task_id: int | None = None,
        owner: str = "admin",
        operation_token: str = "",
        chunk_size: int = 4 * 1024 * 1024,
    ) -> None:
        if not source_roots or not target_roots:
            raise ValueError("移动事务必须配置来源和目标白名单")
        self.source_roots = tuple(
            assert_within(Path(root).expanduser().absolute(), Path(root).expanduser().absolute())
            for root in source_roots
        )
        self.target_roots = tuple(
            assert_within(Path(root).expanduser().absolute(), Path(root).expanduser().absolute())
            for root in target_roots
        )
        self.task_id = task_id
        self.owner = (owner or "admin")
        self.operation_token = operation_token or uuid.uuid4().hex
        self.chunk_size = max(64 * 1024, chunk_size)
        self._moved: list[MovedItem] = []
        self._moved_steps: dict[Path, int] = {}
        self._step_ids: dict[int, int] = {}
        self._replaced_backups: dict[
            Path, tuple[Path, tuple[int, int, int, int], Path]
        ] = {}
        self._created_target_dirs: list[tuple[Path, int]] = []

    def _temporary_path(self, path: Path, kind: str) -> Path:
        # 合法 basename 可能已接近 NAME_MAX；内部名称只用有界摘要，
        # 完整源/目标路径继续由事务快照和审计记录持有。
        digest = hashlib.sha256(os.fsencode(f"{self.operation_token}\0{path.name}")).hexdigest()
        return path.with_name(f".{digest[:16]}.mediaflux-{kind}-{digest[16:28]}")

    def verify_restored_move(self, source: Path, target: Path) -> None:
        """已还原的普通移动必须没有目标文件或此操作留下的临时文件。"""
        source = self._within_any(source, self.source_roots)
        target = self._within_any(target, self.target_roots)
        for path in (target, self._temporary_path(target, "partial"),
                     self._temporary_path(source, "retire"), self._temporary_path(source, "rollback")):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise LocalMoveError(f"旧移动目标仍被占用或有临时文件残留: {path.name}")

    @staticmethod
    def _within_any(path: Path, roots: Sequence[Path]) -> Path:
        declared = path.expanduser().absolute()
        errors: list[Exception] = []
        for root in roots:
            try:
                resolved = assert_within(declared, root)
            except Exception as exc:
                errors.append(exc)
                continue
            if resolved != declared:
                raise LocalMoveError(f"移动路径包含符号链接: {path.name}")
            return declared
        raise LocalMoveError("路径不在允许的来源或目标根目录内") from (
            errors[-1] if errors else None
        )

    @contextmanager
    def _pinned_entry(
        self,
        path: Path,
        roots: Sequence[Path],
        *,
        create_parent: bool = False,
        track_created: bool = False,
    ) -> Generator[tuple[Path, Path], None, None]:
        """将最终目录项固定到逐段打开的目录句柄，避免父目录被并发替换。"""
        display = self._within_any(path, roots)
        root = next(
            (
                candidate
                for candidate in sorted(roots, key=lambda item: len(item.parts), reverse=True)
                if display == candidate or candidate in display.parents
            ),
            None,
        )
        if root is None:
            raise LocalMoveError("路径不在允许的来源或目标根目录内")
        relative = display.relative_to(root)
        if not relative.parts:
            raise LocalMoveError("移动事务不能直接操作根目录")
        proc_fd_root = Path("/proc/self/fd")
        if os.name != "posix" or not proc_fd_root.is_dir():
            raise LocalMoveError("当前运行环境不支持目录句柄固定，拒绝执行本地移动")
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        opened: list[int] = []
        current_fd = os.open(root, flags)
        opened.append(current_fd)
        parent = root
        try:
            for part in relative.parts[:-1]:
                parent /= part
                created = False
                try:
                    next_fd = os.open(part, flags, dir_fd=current_fd)
                except FileNotFoundError:
                    if not create_parent:
                        raise
                    try:
                        os.mkdir(part, mode=0o755, dir_fd=current_fd)
                    except FileExistsError:
                        pass
                    else:
                        created = track_created
                    next_fd = os.open(part, flags, dir_fd=current_fd)
                current_fd = next_fd
                if created:
                    # 持有目录句柄直到事务结束，防止原目录删除后 inode 被复用。
                    self._created_target_dirs.append((parent, current_fd))
                else:
                    opened.append(current_fd)
            yield display, proc_fd_root / str(current_fd) / relative.name
        finally:
            for fd in reversed(opened):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _unlink_owned_anchored(
        self,
        path: Path,
        expected: tuple[int, int, int, int],
        *,
        roots: Sequence[Path],
        label: str,
    ) -> None:
        with self._pinned_entry(path, roots) as (_display, pinned):
            self._unlink_owned(pinned, expected, label=label)

    @staticmethod
    def _identity(path: Path) -> tuple[int, int, int, int]:
        return LocalFilesystemAdapter.regular_file_identity(Path(path))

    @classmethod
    def _identity_or_none(cls, path: Path) -> tuple[int, int, int, int] | None:
        try:
            return cls._identity(path)
        except LocalContentChanged:
            return None

    @classmethod
    def _require_identity(
        cls,
        path: Path,
        expected: tuple[int, int, int, int],
        *,
        label: str,
    ) -> tuple[int, int, int, int]:
        current = cls._identity(path)
        if current != expected:
            raise LocalMoveError(f"{label}已被外部修改，拒绝继续操作: {path}")
        return current

    @classmethod
    def _unlink_owned(
        cls,
        path: Path,
        expected: tuple[int, int, int, int],
        *,
        label: str,
    ) -> None:
        current = cls._identity_or_none(path)
        if current is None:
            return
        if current != expected:
            raise LocalMoveError(f"{label}已被外部修改，拒绝删除: {path}")
        Path(path).unlink()

    @staticmethod
    def _identity_from_stat(info: os.stat_result) -> tuple[int, int, int, int]:
        return (
            info.st_size,
            info.st_mtime_ns,
            info.st_dev,
            info.st_ino,
        )

    @contextmanager
    def _open_verified_source(
        self,
        snapshot: LocalFileSnapshot,
        source_path: Path | None = None,
    ) -> Generator[tuple[BinaryIO, os.stat_result], None, None]:
        source = Path(source_path) if source_path is not None else self._within_any(
            snapshot.path, self.source_roots
        )
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(source, flags)
        except FileNotFoundError as exc:
            raise LocalMoveError(f"源文件不存在: {source.name}") from exc
        try:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                info = os.fstat(fd)
                if not stat_module.S_ISREG(info.st_mode):
                    raise LocalMoveError(f"源文件不是普通文件: {source.name}")
                if self._identity_from_stat(info) != snapshot.identity:
                    raise LocalMoveError(f"源文件在处理期间发生变化: {snapshot.relative_path}")
                yield stream, info
                after = os.fstat(fd)
                if self._identity_from_stat(after) != snapshot.identity:
                    raise LocalMoveError(f"源文件在处理期间发生变化: {snapshot.relative_path}")
        finally:
            os.close(fd)

    @staticmethod
    def _quick_fingerprint_stream(
        stream: BinaryIO,
        size: int,
        block_size: int = 1024 * 1024,
    ) -> str:
        digest = hashlib.sha256()
        original = stream.tell()
        try:
            stream.seek(0)
            digest.update(stream.read(block_size))
            if size > block_size:
                stream.seek(max(0, size - block_size))
                digest.update(stream.read(block_size))
        finally:
            stream.seek(original)
        digest.update(str(size).encode())
        return digest.hexdigest()

    @classmethod
    def _quick_fingerprint(cls, path: Path, size: int) -> str:
        before = cls._identity(path)
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            with os.fdopen(fd, "rb", closefd=False) as stream:
                fingerprint = cls._quick_fingerprint_stream(stream, size)
        finally:
            os.close(fd)
        after = cls._identity(path)
        if before != after:
            raise LocalMoveError(f"文件在读取指纹期间发生变化: {Path(path).name}")
        return fingerprint

    @classmethod
    def _publish_no_replace(
        cls,
        source: Path,
        target: Path,
    ) -> tuple[int, int, int, int]:
        """同文件系统原子发布且绝不覆盖已有目标。"""
        source_identity = cls._identity(source)
        try:
            move_entry_no_replace_at(source, target)
        except LocalStorageError as exc:
            raise LocalMoveError(str(exc)) from exc
        return source_identity

    def _record_step(self, index: int, action: str, source: Path, target: Path) -> None:
        if self.task_id is None:
            return
        step_id = local_media_repo.add_local_media_operation_step(
            self.task_id,
            self.operation_token,
            index,
            action,
            str(source),
            str(target),
            owner=self.owner,
        )
        local_media_repo.update_local_media_operation_step(step_id, "running")
        self._step_ids[index] = step_id

    def _finish_step(
        self, index: int, status: str, error: str = "", *, published_identity: tuple[int, int, int, int] | None = None,
    ) -> None:
        step_id = self._step_ids.get(index)
        if step_id is not None and not local_media_repo.update_local_media_operation_step(
            step_id, status, error=error, published_identity=published_identity,
        ):
            raise LocalMoveError("本地媒体移动步骤记录已变化")

    def _finish_compensation_step(self, index: int, status: str, error: str, errors: list[str]) -> None:
        try:
            self._finish_step(index, status, error)
        except Exception as exc:
            errors.append(f"步骤 {index} 的{status}审计未保存: {exc}")

    def _verify_target(
        self,
        source_fingerprint: str,
        target: Path,
        expected_size: int,
    ) -> tuple[int, int, int, int]:
        before = self._identity(target)
        if before[0] != expected_size:
            raise LocalMoveError(f"目标文件大小校验失败: {target.name}")
        if self._quick_fingerprint(target, expected_size) != source_fingerprint:
            raise LocalMoveError(f"目标文件指纹校验失败: {target.name}")
        after = self._identity(target)
        if before != after:
            raise LocalMoveError(f"目标文件在校验期间发生变化: {target.name}")
        return after

    @contextmanager
    def _copy_to_partial(
        self,
        snapshot: LocalFileSnapshot,
        source: Path,
        target: Path,
        *,
        kind: str = "partial",
    ) -> Generator[tuple[Path, str], None, None]:
        if LocalFilesystemAdapter.available_space(target.parent) < snapshot.size:
            raise LocalMoveError(f"目标磁盘空间不足: {target.parent}")
        partial = self._temporary_path(target, kind)
        # 独占创建失败时，既有文件仍归原事务或人工恢复所有。
        with partial.open("xb") as dst:
            try:
                with self._open_verified_source(snapshot, source) as (src, source_info):
                    source_fingerprint = self._quick_fingerprint_stream(src, snapshot.size)
                    src.seek(0)
                    shutil.copyfileobj(src, dst, length=self.chunk_size)
                    dst.flush()
                    os.fsync(dst.fileno())
                    try:
                        os.fchmod(dst.fileno(), stat_module.S_IMODE(source_info.st_mode))
                        os.utime(
                            dst.fileno(),
                            ns=(source_info.st_atime_ns, source_info.st_mtime_ns),
                        )
                    except (OSError, NotImplementedError):
                        # 部分 NAS 不支持完整 POSIX 元数据，内容与身份仍需校验。
                        pass
                identity = self._identity_from_stat(os.fstat(dst.fileno()))
                if self._verify_target(source_fingerprint, partial, snapshot.size) != identity:
                    raise LocalMoveError(f"移动临时文件被替换: {partial.name}")
                self._require_identity(source, snapshot.identity, label="源文件")
                yield partial, source_fingerprint
            except Exception as exc:
                try:
                    self._unlink_owned(
                        partial, self._identity_from_stat(os.fstat(dst.fileno())), label="移动临时文件",
                    )
                except Exception as cleanup_exc:
                    raise LocalMoveError(
                        str(exc), rollback_errors=[*getattr(exc, "rollback_errors", ()), str(cleanup_exc)],
                    ) from exc
                raise

    def _retire_copied_source(
        self,
        snapshot: LocalFileSnapshot,
        source: Path,
        target: Path,
        published_identity: tuple[int, int, int, int],
    ) -> None:
        try:
            self._require_identity(source, snapshot.identity, label="源文件")
        except LocalMoveError as exc:
            raise LocalMoveError(
                f"源文件在处理期间发生变化: {snapshot.relative_path}"
            ) from exc
        retired = self._temporary_path(source, "retire")
        try:
            move_entry_no_replace_at(source, retired)
        except FileExistsError as exc:
            raise FileExistsError(f"发现未清理的来源退役文件: {retired.name}") from exc
        try:
            self._require_identity(retired, snapshot.identity, label="来源退役文件")
            # 来源改名可能跨过一次 NAS 往返，删除前须再次确认归档仍是刚校验的副本。
            self._require_identity(target, published_identity, label="事务目标")
            self._unlink_owned(retired, snapshot.identity, label="来源退役文件")
        except Exception as exc:
            try:
                # 删除也是退役事务的一部分；只有恢复原路径后才能丢弃目标副本。
                self._require_identity(retired, snapshot.identity, label="来源退役文件")
                self._publish_no_replace(retired, source)
                self._require_identity(source, snapshot.identity, label="恢复后的源文件")
            except Exception as restore_exc:
                raise LocalMoveError(
                    str(exc), rollback_errors=[f"{snapshot.path}: {restore_exc}"],
                ) from exc
            raise

    def _backup_replaced_target(
        self,
        retire_display: Path,
        expected_identity: tuple[int, int, int, int],
        *,
        transaction_target: Path,
    ) -> tuple[Path, tuple[int, int, int, int]]:
        """原子退役旧版本，并记录其真实恢复位置供事务回滚。"""
        backup_display = self._temporary_path(retire_display, "replaced")
        with self._pinned_entry(
            retire_display, self.target_roots,
        ) as (_retire_display, retire), self._pinned_entry(
            backup_display, self.target_roots,
        ) as (_backup_display, backup):
            self._require_identity(retire, expected_identity, label="待替换目标")
            try:
                move_entry_no_replace_at(retire, backup)
            except FileExistsError as exc:
                raise FileExistsError(f"发现未清理的替换备份: {backup_display}") from exc
            # rename 成功后先登记可恢复状态；后续身份读取即使瞬态失败，
            # 外层 rollback 仍能找到隐藏备份并尝试恢复原媒体库路径。
            self._replaced_backups[transaction_target] = (
                backup_display,
                expected_identity,
                retire_display,
            )
            try:
                backup_identity = self._identity(backup)
                if backup_identity != expected_identity:
                    raise LocalMoveError(
                        f"待替换目标在备份时发生变化: {retire_display.name}"
                    )
            except Exception:
                try:
                    self._restore_replaced_backup(
                        transaction_target,
                        backup_display,
                        expected_identity,
                        retire_display,
                    )
                except Exception:
                    # 保留登记记录，交给事务级 rollback 再次恢复；若仍失败，
                    # 会明确返回人工核验错误，而不是静默遗留隐藏文件。
                    pass
                raise
        return backup_display, backup_identity

    def _restore_replaced_backup(
        self,
        transaction_target: Path,
        backup_display: Path,
        backup_identity: tuple[int, int, int, int],
        restore_display: Path,
    ) -> None:
        with self._pinned_entry(
            backup_display, self.target_roots,
        ) as (_backup_display, backup), self._pinned_entry(
            restore_display, self.target_roots,
        ) as (_restore_display, restore):
            self._require_identity(backup, backup_identity, label="替换备份")
            try:
                move_entry_no_replace_at(backup, restore)
            except FileExistsError as exc:
                raise LocalMoveError(f"回滚目标路径已被占用: {restore_display}") from exc
            self._require_identity(
                restore,
                backup_identity,
                label="恢复后的替换目标",
            )
        self._replaced_backups.pop(transaction_target, None)

    def _move_one(self, plan: MovePlanLike, index: int) -> MovedItem:
        source_display = self._within_any(plan.source.path, self.source_roots)
        target_display = self._within_any(Path(plan.target), self.target_roots)
        plan_action = str(getattr(plan, "action", "move") or "move")
        if plan_action not in {"move", "replace"}:
            raise LocalMoveError(f"不支持的本地移动动作: {plan_action}")
        retire_value = getattr(plan, "retire_target", None)
        retire_display = (
            self._within_any(Path(retire_value), self.target_roots)
            if retire_value is not None else target_display
        )
        replace_same_path = plan_action == "replace" and retire_display == target_display
        with self._pinned_entry(
            source_display, self.source_roots
        ) as (_source_display, source), self._pinned_entry(
            target_display, self.target_roots, create_parent=True, track_created=True
        ) as (_target_display, target):
            self._require_identity(source, plan.source.identity, label="源文件")
            current_target_identity = self._identity_or_none(target)
            if current_target_identity is not None and plan_action != "replace":
                raise FileExistsError(f"本地媒体库已存在目标文件: {target_display}")
            current_retire_identity: tuple[int, int, int, int] | None = None
            if plan_action == "replace":
                expected_target = (
                    getattr(plan, "expected_target_identity", None)
                    if replace_same_path
                    else getattr(plan, "expected_retire_identity", None)
                )
                if replace_same_path:
                    current_retire_identity = current_target_identity
                else:
                    if current_target_identity is not None:
                        raise LocalMoveError(
                            f"新版本目标在预览后已被占用，请重新生成预览: {target_display.name}"
                        )
                    with self._pinned_entry(
                        retire_display, self.target_roots,
                    ) as (_retire_display, retire):
                        current_retire_identity = self._identity_or_none(retire)
                if current_retire_identity is None:
                    raise LocalMoveError(
                        f"待替换目标已不存在，请重新生成预览: {retire_display.name}"
                    )
                if expected_target is not None and current_retire_identity != expected_target:
                    raise LocalMoveError(
                        f"待替换目标在预览后发生变化，请重新生成预览: {retire_display.name}"
                    )
            same_fs = LocalFilesystemAdapter.same_filesystem(source, target)
            action = "replace" if plan_action == "replace" else (
                "rename" if same_fs else "copy_verify_delete"
            )
            self._record_step(index, action, source_display, target_display)
            with self._open_verified_source(plan.source, source) as (stream, _):
                source_fingerprint = self._quick_fingerprint_stream(stream, plan.source.size)
            self._require_identity(source, plan.source.identity, label="源文件")
            target_created = False
            published_identity: tuple[int, int, int, int] | None = None
            moved: MovedItem | None = None
            backup: Path | None = None
            backup_identity: tuple[int, int, int, int] | None = None
            try:
                if plan_action == "replace":
                    assert current_retire_identity is not None
                    backup_display, backup_identity = self._backup_replaced_target(
                        retire_display,
                        current_retire_identity,
                        transaction_target=target_display,
                    )
                    backup = backup_display
                else:
                    if self._identity_or_none(target) is not None:
                        raise FileExistsError(f"本地媒体库已存在目标文件: {target_display}")
                if same_fs:
                    try:
                        published_identity = self._publish_no_replace(source, target)
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                        # 分开的挂载点可能共享设备号，实际重命名结果优先。
                        same_fs = False
                        if plan_action != "replace":
                            self._record_step(index, "copy_verify_delete", source_display, target_display)
                    else:
                        target_created = True
                        # 发布已消耗源目录项，先登记补偿，再进行任何可能失败的读取。
                        moved = MovedItem(
                            source=source_display,
                            target=target_display,
                            role=plan.role,
                            cross_filesystem=False,
                            published_identity=published_identity,
                        )
                        self._moved.append(moved)
                        self._moved_steps[target_display] = index
                        self._require_identity(target, published_identity, label="事务目标")
                        if published_identity != plan.source.identity:
                            raise LocalMoveError(
                                f"源文件在最终移动前发生变化: {plan.source.relative_path}"
                            )
                        if self._verify_target(source_fingerprint, target, plan.source.size) != published_identity:
                            raise LocalMoveError(f"已发布的目标文件已变化: {target_display.name}")
                if not same_fs:
                    with self._copy_to_partial(
                        plan.source, source, target
                    ) as (partial, copied_fingerprint):
                        if copied_fingerprint != source_fingerprint:
                            raise LocalMoveError(
                                f"源文件在复制准备期间发生变化: {plan.source.relative_path}"
                            )
                        published_identity = self._publish_no_replace(partial, target)
                        target_created = True
                    # 跨盘副本关闭时仍可能报告写入失败。确认关闭和内容校验后才退役原文件。
                    self._require_identity(target, published_identity, label="事务目标")
                    if self._verify_target(source_fingerprint, target, plan.source.size) != published_identity:
                        raise LocalMoveError(f"已发布的目标文件已变化: {target_display.name}")
                    self._retire_copied_source(plan.source, source, target, published_identity)
                    moved = MovedItem(
                        source=source_display,
                        target=target_display,
                        role=plan.role,
                        cross_filesystem=True,
                        published_identity=published_identity,
                    )
                    self._moved.append(moved)
                    self._moved_steps[target_display] = index
                assert moved is not None
                self._finish_step(index, "completed", published_identity=moved.published_identity)
                return moved
            except Exception as exc:
                cleanup_errors = list(getattr(exc, "rollback_errors", ()))
                if target_created and moved is None and published_identity is not None and not cleanup_errors:
                    try:
                        self._unlink_owned(target, published_identity, label="事务目标")
                    except Exception as cleanup_exc:
                        cleanup_errors.append(str(cleanup_exc))
                if moved is None and backup is not None and backup_identity is not None:
                    try:
                        self._restore_replaced_backup(
                            target_display,
                            backup,
                            backup_identity,
                            retire_display,
                        )
                    except Exception as cleanup_exc:
                        cleanup_errors.append(str(cleanup_exc))
                self._finish_compensation_step(
                    index, "failed", "；".join([str(exc), *cleanup_errors]), cleanup_errors,
                )
                if cleanup_errors:
                    raise LocalMoveError(
                        f"{exc}；失败清理需要人工核验: {' | '.join(cleanup_errors)}",
                        rollback_errors=cleanup_errors,
                    ) from exc
                raise

    def _restore_one(self, moved: MovedItem) -> None:
        with self._pinned_entry(
            moved.target, self.target_roots
        ) as (_target_display, target), self._pinned_entry(
            moved.source, self.source_roots, create_parent=True
        ) as (_source_display, source):
            if self._identity_or_none(target) is None:
                source_identity = self._identity_or_none(source)
                if source_identity == moved.published_identity:
                    return
                if source_identity is None:
                    raise LocalMoveError(f"回滚时源和目标均不存在: {moved.source.name}")
                raise LocalMoveError(f"回滚目标已不存在且源路径中的文件不是原文件: {moved.source}")
            self._require_identity(
                target,
                moved.published_identity,
                label="回滚目标",
            )
            if self._identity_or_none(source) is not None:
                raise FileExistsError(f"回滚源路径已被占用: {moved.source}")
            if LocalFilesystemAdapter.same_filesystem(target, source):
                # 占用检查与恢复之间，下载器仍可能创建同名文件；原子拒绝覆盖。
                try:
                    self._publish_no_replace(target, source)
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
                else:
                    self._require_identity(source, moved.published_identity, label="回滚后的源文件")
                    return
            snapshot = LocalFileSnapshot(
                moved.target, moved.target.name, *moved.published_identity, moved.role,
            )
            with self._copy_to_partial(snapshot, target, source, kind="rollback") as (partial, fingerprint):
                restored = self._publish_no_replace(partial, source)
            self._require_identity(source, restored, label="回滚后的源文件")
            self._verify_target(fingerprint, source, snapshot.size)
            self._unlink_owned(
                target,
                moved.published_identity,
                label="回滚目标",
            )

    def rollback(self) -> list[str]:
        errors: list[str] = []
        for moved in reversed(self._moved):
            index = self._moved_steps[moved.target]
            try:
                self._restore_one(moved)
                backup_record = self._replaced_backups.get(moved.target)
                if backup_record is not None:
                    backup, backup_identity, restore_target = backup_record
                    self._restore_replaced_backup(
                        moved.target,
                        backup,
                        backup_identity,
                        restore_target,
                    )
            except Exception as exc:
                errors.append(f"{moved.target}: {exc}")
                self._finish_compensation_step(index, "failed", f"回滚失败: {exc}", errors)
            else:
                self._finish_compensation_step(index, "rolled_back", "", errors)
        # 备份可能在新目标发布前就因身份复核失败而产生，此时尚没有
        # MovedItem。继续恢复所有剩余记录，避免旧媒体只留在隐藏文件中。
        for target, backup_record in list(self._replaced_backups.items()):
            backup, backup_identity, restore_target = backup_record
            try:
                self._restore_replaced_backup(
                    target, backup, backup_identity, restore_target,
                )
            except Exception as exc:
                errors.append(f"{restore_target}: {exc}")
        for path, fd in reversed(self._created_target_dirs):
            try:
                with self._pinned_entry(path, self.target_roots) as (display, entry):
                    current, expected = entry.lstat(), os.fstat(fd)
                    if (
                        display == path and stat_module.S_ISDIR(current.st_mode)
                        and (current.st_dev, current.st_ino) == (expected.st_dev, expected.st_ino)
                    ):
                        entry.rmdir()
            except (FileNotFoundError, NotADirectoryError, LocalMoveError):
                continue
            except OSError as exc:
                if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST, errno.ELOOP}:
                    errors.append(f"{path}: {exc}")
        return errors

    def _execute_locked(self, plans: Sequence[MovePlanLike]) -> MoveTransactionResult:
        sources = {self._within_any(plan.source.path, self.source_roots) for plan in plans}
        if len(sources) != len(plans):
            raise LocalMoveError("移动计划包含重复源文件")
        targets: set[Path] = set()
        retired_targets: set[Path] = set()
        for plan in plans:
            target = self._within_any(Path(plan.target), self.target_roots)
            if target in sources:
                raise LocalMoveError(f"移动计划目标与本批源文件冲突: {target.name}")
            if target in targets:
                raise LocalMoveError(f"移动计划包含重复目标: {target.name}")
            targets.add(target)
            retire_value = getattr(plan, "retire_target", None)
            retired = self._within_any(Path(retire_value), self.target_roots) if retire_value is not None else target
            if plan.action == "replace" and any(
                target.is_relative_to(root) or retired.is_relative_to(root) for root in self.source_roots
            ):
                raise LocalMoveError(f"原地整理禁止替换已有文件: {retired.name}")
            if retired != target:
                if retired in retired_targets:
                    raise LocalMoveError(f"移动计划重复替换同一旧版本: {retired.name}")
                retired_targets.add(retired)
        if targets & retired_targets:
            raise LocalMoveError("移动计划的目标与待替换旧版本冲突")
        self._moved = []
        self._moved_steps = {}
        self._replaced_backups = {}
        try:
            for index, plan in enumerate(plans, start=1):
                self._move_one(plan, index)
            if self._replaced_backups:
                # 后续步骤可能运行较久，丢弃旧版本前须复核整批已发布的文件。
                for moved in self._moved:
                    target = self._within_any(moved.target, self.target_roots)
                    self._require_identity(target, moved.published_identity, label="提交前的事务目标")
            warnings: list[str] = []
            for target, backup_record in list(self._replaced_backups.items()):
                backup, backup_identity, _restore_target = backup_record
                try:
                    self._unlink_owned_anchored(
                        backup,
                        backup_identity,
                        roots=self.target_roots,
                        label="替换备份",
                    )
                    self._replaced_backups.pop(target, None)
                except Exception as exc:
                    warnings.append(f"旧版本备份清理失败: {backup.name}: {exc}")
            return MoveTransactionResult(
                status="requires_manual" if warnings else "completed",
                moved=list(self._moved),
                warnings=warnings,
            )
        except Exception as exc:
            rollback_errors = [*getattr(exc, "rollback_errors", ()), *self.rollback()]
            message = f"本地媒体移动失败: {exc}"
            if rollback_errors:
                message += "；部分回滚失败，需要人工核验: " + " | ".join(rollback_errors)
            raise LocalMoveError(message, rollback_errors=rollback_errors) from exc
        finally:
            for _path, fd in self._created_target_dirs:
                os.close(fd)
            self._created_target_dirs.clear()

    def execute(self, plans: Sequence[MovePlanLike]) -> MoveTransactionResult:
        if not plans:
            raise ValueError("没有可执行的本地媒体移动计划")
        if not _LOCAL_MEDIA_MOVE_LOCK.acquire(blocking=False):
            raise LocalMoveError("已有本地媒体移动正在进行，请稍后重试")
        try:
            return self._execute_locked(plans)
        finally:
            _LOCAL_MEDIA_MOVE_LOCK.release()
