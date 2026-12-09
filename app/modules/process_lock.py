"""线程与跨进程共用的文件锁。

MediaFlux 的整理与 STRM 写操作可能由 Web、Telegram、定时器或独立
ASGI 进程触发。仅使用 ``threading.Lock`` 无法阻止多个进程同时修改同一
远端目录或 STRM 根目录，因此这里提供与 ``threading.Lock`` 相同的最小
``acquire/release`` 接口，并叠加操作系统文件锁。
"""
from __future__ import annotations

import errno
import os
import sys
import threading
from pathlib import Path
from typing import BinaryIO

from app import database as db
from app.runtime_paths import RuntimeLayoutError

LIFECYCLE_LOCK_NAME = ".mediaflux-runtime-lifecycle.lock"


def lock_path(directory: Path, filename: str) -> Path:
    # 跨版本启动/恢复互斥的唯一锚点，永不搬迁，也不另建第二把锁。
    if filename == LIFECYCLE_LOCK_NAME:
        return directory / filename
    return directory / "runtime" / "locks" / filename


class CrossProcessLock:
    """可跨线程释放的文件锁。独立实例可在同一路径取得共享锁。"""

    def __init__(self, name: str, *, directory: str | Path | None = None, shared: bool = False) -> None:
        safe_name = "".join(
            char if char.isalnum() or char in {"-", "_"} else "-"
            for char in (name or "operation")
        ).strip("-") or "operation"
        self._name = safe_name
        self._directory = Path(directory).expanduser().resolve() if directory else None
        self._shared = shared
        self._thread_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._handle: BinaryIO | None = None
        self._release_by_close = False

    @property
    def path(self) -> Path:
        directory = self._directory or db.resolve_db_path().parent
        return lock_path(directory, f".mediaflux-{self._name}.lock")

    def acquire(self, blocking: bool = True) -> bool:
        if not self._thread_lock.acquire(blocking=blocking):
            return False
        handle: BinaryIO | None = None
        try:
            target = self.path
            directory = self._directory or db.resolve_db_path().parent
            legacy = directory / target.name
            if target != legacy and legacy.exists():
                raise RuntimeLayoutError(
                    "检测到旧锁布局，请先停止所有 MediaFlux 进程，再运行 "
                    "python mediaflux.py runtime-migrate（使用相同数据目录配置）"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            handle = target.open("a+b")
            self._acquire_file_lock(handle, blocking=blocking, shared=self._shared)
            with self._state_lock:
                self._handle = handle
            return True
        except (BlockingIOError, PermissionError, OSError) as exc:
            if handle is not None:
                handle.close()
            self._thread_lock.release()
            if self._is_busy_error(exc):
                return False
            raise
        except BaseException:
            # KeyboardInterrupt/SystemExit 也必须释放进程内锁；否则同一实例会永久死锁。
            if handle is not None:
                handle.close()
            self._thread_lock.release()
            raise

    def fileno_for_child(self) -> int:
        """供受信子进程的 pass_fds 使用，最后一个持有者关闭后才释放 flock。"""
        if os.name == "posix":
            with self._state_lock:
                handle = self._handle
                if handle is None:
                    raise RuntimeError("cannot pass an unlocked lock")
                self._release_by_close = True
                return handle.fileno()
        raise RuntimeError("passing a file lock requires POSIX flock")

    def release(self) -> None:
        with self._state_lock:
            handle = self._handle
            self._handle = None
            release_by_close = self._release_by_close
            self._release_by_close = False
        if handle is None:
            raise RuntimeError("release unlocked lock")
        try:
            if not release_by_close:
                self._release_file_lock(handle)
        finally:
            handle.close()
            self._thread_lock.release()

    @staticmethod
    def _is_busy_error(exc: BaseException) -> bool:
        return getattr(exc, "winerror", None) == 33 or getattr(exc, "errno", None) in {
            errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK,
        }

    @staticmethod
    def _acquire_file_lock(handle: BinaryIO, *, blocking: bool, shared: bool = False) -> None:
        if sys.platform == "win32":  # pragma: no cover - Windows CI/package runtime
            flags = 0 if shared else 0x2  # LOCKFILE_EXCLUSIVE_LOCK
            if not blocking:
                flags |= 0x1  # LOCKFILE_FAIL_IMMEDIATELY
            _windows_lock_first_byte(handle, flags=flags)
        else:
            import fcntl

            flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
            if not blocking:
                flags |= fcntl.LOCK_NB
            fcntl.flock(handle.fileno(), flags)

    @staticmethod
    def _release_file_lock(handle: BinaryIO) -> None:
        if sys.platform == "win32":  # pragma: no cover - Windows CI/package runtime
            _windows_lock_first_byte(handle, flags=None)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


if sys.platform == "win32":  # pragma: no cover - Windows CI/package runtime
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _WindowsOverlapped(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    def _windows_lock_first_byte(handle: BinaryIO, *, flags: int | None) -> None:
        """在同一个字节上加共享或独占锁，flags 为 None 时解锁。"""
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        pointer = ctypes.POINTER(_WindowsOverlapped)
        region = ctypes.byref(_WindowsOverlapped())
        native_handle = msvcrt.get_osfhandle(handle.fileno())
        if flags is None:
            operation = kernel32.UnlockFileEx
            operation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, pointer]
            args = (native_handle, 0, 1, 0, region)
        else:
            operation = kernel32.LockFileEx
            operation.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, pointer,
            ]
            args = (native_handle, flags, 0, 1, 0, region)
        operation.restype = wintypes.BOOL
        if not operation(*args):
            raise ctypes.WinError(ctypes.get_last_error())
