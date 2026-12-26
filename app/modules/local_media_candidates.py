"""本地媒体来源中独立媒体条目的只读发现与可恢复删除。"""
from __future__ import annotations

import hashlib
import os
import stat as stat_module
import uuid
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.logger import get_logger
from app.modules.local_media_cleanup import is_probable_sample_video
from app.modules.local_path_mapping import (
    LEGACY_SOURCE_PATH_ERROR,
    PathMappingError,
    assert_within,
    require_container_absolute_path,
)
from app.modules.local_storage import (
    LocalFilesystemAdapter,
    LocalStorageError,
    is_ignored_local_media_directory,
    move_entry_no_replace_at,
)

logger = get_logger(__name__)

LOCAL_MEDIA_TRASH_DIR = ".mediaflux-trash"

_CANDIDATE_DISCOVERY_DEPTH_LIMIT = 16
_DISCOVERY_INCOMPLETE_PREFIX = "目录扫描不完整："
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
TRASH_CONFIGURED_ROOT_ERROR = "该条目是已配置的媒体来源、归档目标或其上级目录"


def _append_discovery_error(errors: list[str], value: object) -> None:
    if isinstance(value, OSError):
        message = f"条目暂时不可读取（{type(value).__name__}）"
    else:
        message = str(value or "").strip() or "部分条目暂时不可读取"
    if message.startswith(_DISCOVERY_INCOMPLETE_PREFIX):
        message = message[len(_DISCOVERY_INCOMPLETE_PREFIX):].strip()
    if message and message not in errors:
        errors.append(message[:240])


def _discovery_error(errors: list[str]) -> str:
    if not errors:
        return ""
    return _DISCOVERY_INCOMPLETE_PREFIX + "；".join(errors[:3])


def _source_root(source) -> Path:
    root = require_container_absolute_path(source.local_root, label="来源目录")
    return assert_within(root, root)


def discover_local_media_candidates(source) -> tuple[list[Path], str]:
    """发现来源内可独立整理的视频单元，避免单集异常阻塞同目录其他媒体。"""
    root, selected, error = _select_source_directory(source)
    if selected is None:
        return [], error
    adapter = LocalFilesystemAdapter(root, cache_directory_names=True)
    errors: list[str] = []
    with adapter.directory_name_scope():
        try:
            candidates = _direct_media_entries(selected, adapter=adapter, errors=errors)
        except LocalStorageError:
            return [], "目录读取失败"
        root_error = _discovery_error(errors)
        errors = []
        if root_error:
            _append_discovery_error(errors, root_error)
        expanded: list[Path] = []
        visited: set[tuple[int, int]] = set()
        for candidate in candidates:
            expanded.extend(
                _expand_media_candidate(
                    candidate,
                    adapter=adapter,
                    depth=0,
                    visited=visited,
                    errors=errors,
                )
            )

    unique = {str(candidate): candidate for candidate in expanded}
    sample_flags: dict[str, bool] = {}
    parents_with_primary: set[Path] = set()
    for candidate in unique.values():
        try:
            is_sample = is_probable_sample_video(candidate, candidate.lstat().st_size)
        except OSError:
            is_sample = False
        sample_flags[str(candidate)] = is_sample
        if not is_sample:
            parents_with_primary.add(candidate.parent)
    filtered = [
        candidate for candidate in unique.values()
        if not (
            sample_flags.get(str(candidate), False)
            and candidate.parent in parents_with_primary
        )
    ]
    return sorted(
        filtered,
        key=lambda item: item.relative_to(root).as_posix().casefold(),
    ), _discovery_error(errors)


def _direct_media_entries(
    directory: Path,
    *,
    adapter: LocalFilesystemAdapter,
    errors: list[str],
) -> dict[Path, bool]:
    """按原枚举顺序返回直接媒体项；值标明是否为包含视频的目录。"""
    try:
        entries = sorted(adapter.directory_entries(directory), key=lambda item: item.name.casefold())
    except OSError as exc:
        raise LocalStorageError(f"目录暂时不可读取: {directory.name}") from exc

    media_entries: dict[Path, bool] = {}
    for candidate in entries:
        if is_ignored_local_media_directory(candidate.name):
            continue
        try:
            info = candidate.lstat()
            if stat_module.S_ISLNK(info.st_mode):
                continue
            is_directory = stat_module.S_ISDIR(info.st_mode)
            if (is_directory or stat_module.S_ISREG(info.st_mode)) and adapter.contains_video(candidate):
                media_entries[candidate] = is_directory
        except (LocalStorageError, OSError) as exc:
            _append_discovery_error(errors, exc)
            continue
    return media_entries


def _expand_media_candidate(
    candidate: Path,
    *,
    adapter: LocalFilesystemAdapter,
    depth: int,
    visited: set[tuple[int, int]],
    errors: list[str],
) -> list[Path]:
    """把纯容器目录展开为互不阻塞的最小稳定媒体单元。"""
    try:
        info = candidate.lstat()
    except OSError as exc:
        _append_discovery_error(errors, exc)
        return []
    if stat_module.S_ISLNK(info.st_mode):
        return []
    if stat_module.S_ISREG(info.st_mode):
        try:
            return [candidate] if adapter.contains_video(candidate) else []
        except (LocalStorageError, OSError) as exc:
            _append_discovery_error(errors, exc)
            return []
    if not stat_module.S_ISDIR(info.st_mode):
        return []

    identity = (info.st_dev, info.st_ino)
    if identity in visited:
        return []
    visited.add(identity)
    if depth >= _CANDIDATE_DISCOVERY_DEPTH_LIMIT:
        try:
            return [item.path for item in adapter.scan(candidate) if item.role == "video"]
        except (LocalStorageError, OSError) as exc:
            _append_discovery_error(errors, exc)
            return [candidate]

    try:
        media_entries = _direct_media_entries(
            candidate,
            adapter=adapter,
            errors=errors,
        )
    except LocalStorageError as exc:
        _append_discovery_error(errors, exc)
        # 上层发现已确认该目录包含视频；瞬时读取失败时保留原有整体候选语义，
        # 不应因为进一步拆分失败而把媒体静默漏掉。
        return [candidate]

    # 扫描任务以主视频为边界：无论外层是作品目录、Season 目录还是分类
    # 目录，都继续展开到具体视频。这样待确认只锁住问题单集，其他视频可
    # 独立完成；作品名、年份和 TMDB 标记仍可从 relative_path 的父目录继承。
    expanded = [path for path, is_directory in media_entries.items() if not is_directory]
    for child in (path for path, is_directory in media_entries.items() if is_directory):
        expanded.extend(
            _expand_media_candidate(
                child,
                adapter=adapter,
                depth=depth + 1,
                visited=visited,
                errors=errors,
            )
        )
    return expanded


def _select_source_directory(source, directory: Path | str | None = None):
    try:
        root = _source_root(source)
        selected_input = (
            require_container_absolute_path(directory, label="目录路径")
            if directory else root
        )
        selected = assert_within(selected_input, root)
        relative_parts = selected.relative_to(root).parts
        if any(is_ignored_local_media_directory(part) for part in relative_parts):
            raise PathMappingError("禁止浏览系统目录、临时目录或 MediaFlux 回收区")
    except PathMappingError as exc:
        message = str(exc)
        if message == LEGACY_SOURCE_PATH_ERROR or "Docker 容器内绝对路径" in message:
            return None, None, message
        return None, None, "目录路径不安全"
    if selected.is_symlink() or not selected.is_dir():
        return None, None, "目录不存在或不可访问"
    return root, selected, ""


def discover_local_media_directory_candidates(
    source, directory: Path | str | None = None,
) -> tuple[list[Path], str, Path | None]:
    """读取来源内指定目录的直接媒体子项，供登录后的本地条目浏览使用。"""
    root, selected, error = _select_source_directory(source, directory)
    if selected is None:
        return [], error, None
    errors: list[str] = []
    try:
        candidates = _direct_media_entries(
            selected, adapter=LocalFilesystemAdapter(root), errors=errors,
        )
    except LocalStorageError:
        return [], "目录读取失败", None
    return list(candidates), _discovery_error(errors), selected


def candidate_payload(
    source, candidate: Path, *, organize_ready: bool, allow_nested: bool = False,
    protected_roots: Collection[Path] = (),
) -> dict[str, Any]:
    """生成供已登录前端使用的条目快照。"""
    root = _source_root(source)
    selected = assert_within(Path(candidate), root)
    relative_parts = selected.relative_to(root).parts
    if any(is_ignored_local_media_directory(part) for part in relative_parts):
        raise PathMappingError("禁止读取系统目录、临时目录或 MediaFlux 回收区")
    if not allow_nested and selected.parent != root:
        raise PathMappingError("仅允许读取来源根目录下的一级条目")
    info = selected.lstat()
    if stat_module.S_ISLNK(info.st_mode):
        raise PathMappingError("禁止读取符号链接")
    if stat_module.S_ISDIR(info.st_mode):
        kind = "directory"
    elif stat_module.S_ISREG(info.st_mode) and LocalFilesystemAdapter.role_for(selected) == "video":
        kind = "video"
    else:
        raise PathMappingError("条目不是可整理的媒体内容")
    protected = contains_configured_root(selected, protected_roots)
    return {
        "source_id": int(source.id),
        "source_name": str(source.name),
        "name": selected.name,
        "path": str(selected),
        "relative_path": selected.relative_to(root).as_posix(),
        "kind": kind,
        "deletable": selected.parent == root and not protected,
        **({"delete_disabled_reason": TRASH_CONFIGURED_ROOT_ERROR} if protected else {}),
        "size": info.st_size if kind == "video" else None,
        "modified_at": datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).isoformat(),
        "organize_ready": organize_ready,
        "identity": {
            # 文件身份是前端回传的透明快照。mtime_ns 与部分 NAS 文件系统的
            # inode/device 会超过 JavaScript Number 的安全整数范围，必须使用
            # 十进制字符串传输，避免浏览器 JSON 往返后被舍入并误报条目变化。
            key: str(value) for key, value in _entry_identity(info).items()
        },
    }


def contains_configured_root(path: Path, protected_roots: Collection[Path]) -> bool:
    return any(root.is_relative_to(path) for root in protected_roots)


def _entry_identity(info: os.stat_result) -> dict[str, int]:
    return {"size": info.st_size, "mtime_ns": info.st_mtime_ns,
            "device": info.st_dev, "inode": info.st_ino}


def _directory_digest(name: str, parent_fd: int) -> str:
    """目录整体移动会携带忽略项和链接本身，因此核对所有条目且不跟随链接。"""
    walk = getattr(os, "fwalk", None)
    if walk is None:
        raise PathMappingError("当前运行环境不支持安全回收操作")
    digest = hashlib.sha256()

    def raise_read_error(exc: OSError) -> None:
        raise LocalStorageError("无法完整核对目录内容，请刷新后重试") from exc

    for directory, subdirs, files, directory_fd in walk(
        name, dir_fd=parent_fd, onerror=raise_read_error, follow_symlinks=False,
    ):
        subdirs.sort()
        relative = os.path.relpath(directory, name)
        for entry in sorted(subdirs + files):
            info = os.stat(entry, dir_fd=directory_fd, follow_symlinks=False)
            digest.update(os.fsencode(os.path.join(relative, entry)) + b"\0")
            digest.update((
                f"{info.st_mode}:{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}\n"
            ).encode())
    return digest.hexdigest()


def _trash_selection(source, path: Path | str) -> tuple[Path, Path]:
    root = _source_root(source)
    selected = assert_within(Path(path), root)
    if selected == root or selected.parent != root:
        raise PathMappingError("仅允许删除来源根目录下的一级媒体条目")
    if is_ignored_local_media_directory(selected.name):
        raise PathMappingError("禁止操作系统目录、临时目录或 MediaFlux 回收区")
    return root, selected


def _verify_trash_identity(info: os.stat_result, expected_identity: dict[str, Any]) -> None:
    for key, current in _entry_identity(info).items():
        value = expected_identity.get(key)
        if value is None or isinstance(value, bool):
            raise PathMappingError("条目快照无效，请刷新后重试")
        try:
            expected = int(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise PathMappingError("条目快照无效，请刷新后重试") from exc
        if expected != current:
            raise PathMappingError("条目在读取后发生变化，请刷新后重试")


def preview_candidate_trash(source, path: Path | str, expected_identity: dict[str, Any]) -> dict[str, Any]:
    root, selected = _trash_selection(source, path)
    root_fd = os.open(root, _DIRECTORY_FLAGS)
    try:
        info = os.stat(selected.name, dir_fd=root_fd, follow_symlinks=False)
        if not stat_module.S_ISDIR(info.st_mode):
            raise PathMappingError("只有媒体目录需要生成回收预览")
        _verify_trash_identity(info, expected_identity)
        digest = _directory_digest(selected.name, root_fd)
        _verify_trash_identity(os.stat(selected.name, dir_fd=root_fd, follow_symlinks=False), expected_identity)
        return {**{key: str(value) for key, value in _entry_identity(info).items()}, "tree_digest": digest}
    finally:
        os.close(root_fd)


def move_candidate_to_trash(source, path: Path | str, expected_identity: dict[str, Any]) -> Path:
    """把与确认快照一致的一级条目原子移动到应用回收区。"""
    root, selected = _trash_selection(source, path)
    trash_root = root / LOCAL_MEDIA_TRASH_DIR
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_name = f"{timestamp}-{uuid.uuid4().hex[:10]}"
    destination_name = selected.name
    destination = trash_root / run_name / destination_name
    root_fd: int | None = None
    trash_fd: int | None = None
    run_fd: int | None = None
    run_created = False
    moved_directory: bool | None = None
    try:
        root_fd = os.open(root, _DIRECTORY_FLAGS)
        try:
            info = os.stat(selected.name, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise FileNotFoundError("本地媒体条目不存在，请刷新后重试") from exc
        if stat_module.S_ISLNK(info.st_mode):
            raise PathMappingError("禁止删除符号链接")
        is_directory = stat_module.S_ISDIR(info.st_mode)
        is_video = stat_module.S_ISREG(info.st_mode) and LocalFilesystemAdapter.role_for(selected) == "video"
        if not (is_directory or is_video):
            raise PathMappingError("条目不是可删除的媒体内容")
        _verify_trash_identity(info, expected_identity)
        tree_digest = expected_identity.get("tree_digest")
        if is_directory:
            if not isinstance(tree_digest, str) or len(tree_digest) != 64:
                raise PathMappingError("缺少目录回收预览，请重新打开确认")
            if _directory_digest(selected.name, root_fd) != tree_digest:
                raise PathMappingError("目录内容在确认期间发生变化，请重新打开确认")
        try:
            os.mkdir(LOCAL_MEDIA_TRASH_DIR, mode=0o700, dir_fd=root_fd)
        except FileExistsError:
            pass
        trash_fd = os.open(LOCAL_MEDIA_TRASH_DIR, _DIRECTORY_FLAGS, dir_fd=root_fd)
        # 每次回收独立短目录，条目保留完整原名，不给合法长 basename 加前缀。
        os.mkdir(run_name, mode=0o700, dir_fd=trash_fd)
        run_created = True
        run_fd = os.open(run_name, _DIRECTORY_FLAGS, dir_fd=trash_fd)
        os.replace(
            selected.name,
            destination_name,
            src_dir_fd=root_fd,
            dst_dir_fd=run_fd,
        )
        moved_directory = is_directory
        published = os.stat(destination_name, dir_fd=run_fd, follow_symlinks=False)
        if _entry_identity(published) != _entry_identity(info) or (
            is_directory and _directory_digest(destination_name, run_fd) != tree_digest
        ):
            raise PathMappingError("条目移动到回收区时发生变化，请重新核对")
        return destination
    except Exception as exc:
        if moved_directory is not None and root_fd is not None and run_fd is not None:
            try:
                move_entry_no_replace_at(
                    destination_name,
                    selected.name,
                    source_dir_fd=run_fd,
                    target_dir_fd=root_fd,
                    is_directory=moved_directory,
                )
            except Exception as restore_exc:
                logger.error(
                    "本地回收失败且未能恢复原位置，条目滞留回收区 trash=%s name=%s type=%s",
                    LOCAL_MEDIA_TRASH_DIR, f"{run_name}/{destination_name}", type(restore_exc).__name__,
                )
        if isinstance(exc, (NotImplementedError, TypeError)):
            raise PathMappingError("当前运行环境不支持安全回收操作") from exc
        raise
    finally:
        if run_fd is not None:
            os.close(run_fd)
        if trash_fd is not None:
            if run_created:
                try:
                    os.rmdir(run_name, dir_fd=trash_fd)
                except OSError:
                    pass  # 已回收或保留的恢复副本使目录非空，不能清除。
            os.close(trash_fd)
        if root_fd is not None:
            os.close(root_fd)
