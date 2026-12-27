"""STRM 生成模块。

为光鸭云盘视频文件生成 .strm 指针文件，内容指向本服务 302 反代地址：
    {base_url}/playgy/{file_id}/{etag}/{size}/{filename}
播放器（Emby/Jellyfin）扫描 .strm 即可播放，实际流量走光鸭直链。

能力：全量扫描、增量跳过、无效清理、长路径保护和有界元数据并发。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator
from concurrent.futures import (
    FIRST_COMPLETED,
    Future,
    ThreadPoolExecutor,
    wait,
)
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from enum import Enum
from itertools import chain
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode

import httpx
import requests
from requests.adapters import HTTPAdapter, Retry

from app import database as db
from app.repositories import strm as strm_repo
from app.clients.guangya import (
    DirectoryEntryLimitError,
    DirectorySnapshotShortPage,
    DirectoryTotalChangedError,
    GuangYaClient,
    GuangYaFile,
    close_guangya_client,
    directory_fingerprint,
    snapshot_directories,
    SNAPSHOT_MIN_DIRECTORIES,
)
from app.config import get, get_bool, get_int
from app.defaults import DEFAULT_STRM_METADATA_EXTS, DEFAULT_STRM_SKIP_THRESHOLD_MB, DEFAULT_STRM_VIDEO_EXTS
from app.logger import get_logger, redact_sensitive_text
from app.modules.local_storage import move_entry_no_replace_at
from app.modules.process_lock import CrossProcessLock
from app.modules.strm_notifications import append_change, relative_change
from app.modules.strm_recovery import (
    _cleanup_location,
    _cleanup_roots,
    _managed_path,
    reconcile_historical_strm,
    recover_pending_paths,
)
from app.repositories.strm import (
    StrmRefreshPolicy,
    StrmVideoTakeover,
    list_strm_path_cleanup_sources,
    resolve_strm_failure_with_refresh,
    retire_deleted_strm_files,
)

logger = get_logger(__name__)


@contextmanager
def _guangya_client_scope(
    client: GuangYaClient | None,
) -> Generator[GuangYaClient, None, None]:
    """仅释放当前调用内部创建的光鸭客户端。"""
    owned_client = client is None
    runtime_client = client or GuangYaClient(background_reads=True)
    try:
        yield runtime_client
    finally:
        if owned_client:
            close_guangya_client(runtime_client)


# 全局元数据下载 Session 与连接池，复用 TCP 连接以避免 Windows 端口耗尽
_METADATA_SESSION: requests.Session | None = None
_METADATA_SESSION_LOCK = threading.Lock()
_ORIGINAL_REQUESTS_GET = requests.get


def _get_metadata_session() -> requests.Session:
    global _METADATA_SESSION
    if _METADATA_SESSION is None:
        with _METADATA_SESSION_LOCK:
            if _METADATA_SESSION is None:
                session = requests.Session()
                session.headers.update({
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                    "Accept": "*/*",
                    "Connection": "keep-alive",
                })
                retries = Retry(
                    total=3,
                    connect=3,
                    read=2,
                    status_forcelist=[500, 502, 503, 504],
                    raise_on_status=False,
                    backoff_factor=0.3,
                )
                adapter = HTTPAdapter(
                    pool_connections=32,
                    pool_maxsize=32,
                    max_retries=retries,
                )
                session.mount("http://", adapter)
                session.mount("https://", adapter)
                _METADATA_SESSION = session
    return _METADATA_SESSION


def _normalized_absolute(path: Path | str) -> str:
    """按平台安全归一化绝对路径字符串（Windows 下统一小写且解析绝对路径）。"""
    resolved = Path(path).expanduser().resolve(strict=False)
    return os.path.normcase(str(resolved))


# 精准媒体库刷新需要本轮真实变化的 STRM 路径；展示用变化记录会脱敏，
# 无法反推真实路径，因此单独有界记录。
_MAX_TRACKED_CHANGED_PATHS = 5000
_MAX_TRACKED_OVERFLOW_DIRS = 256


def _parent_path_text(path: str) -> str:
    parent = Path(path).parent
    if "/" in path and "\\" not in path:
        return parent.as_posix()
    return str(parent)


def _record_changed_path(
    stats: dict, target: object,
    *, is_directory: bool = False, on_refresh_paths: Callable[[list[str]], object] | None = None,
) -> None:
    paths = stats.setdefault("changed_strm_paths", [])
    if not isinstance(paths, list):
        return
    path = str(target or "")
    if not path:
        return
    if len(paths) >= _MAX_TRACKED_CHANGED_PATHS:
        stats["changed_paths_omitted"] = int(
            stats.get("changed_paths_omitted", 0) or 0
        ) + 1
        overflow_dirs = stats.setdefault("changed_overflow_dirs", [])
        parent = path if is_directory else _parent_path_text(path)
        if not isinstance(overflow_dirs, list):
            raise ValueError("STRM 刷新目录集合无效")
        if parent in overflow_dirs:
            return
        overflow_dirs.append(parent)
        if len(overflow_dirs) > _MAX_TRACKED_OVERFLOW_DIRS:
            # 精确执行意图独立于展示预算；不猜库根、不丢后续独立媒体库。
            # scheduler 注入本轮策略感知的 persist-only sink（禁用/Emby/停止）。
            # 无回调的旧调用没有本轮策略；必须停止并保留批次，禁止自行
            # 猜测 provider/刷新开关，或把这些路径提前交给后台消费者。
            try:
                if on_refresh_paths is None:
                    raise RuntimeError("STRM 刷新执行预算耗尽，但调用者未提供刷新策略")
                on_refresh_paths(list(overflow_dirs))
            except Exception as exc:
                # 保留尚未交接的整个批次；本来源下一项前停止，避免继续落盘
                # 堆积无界内存。收尾仍可从 changed_dirs 重试这批确切变化。
                stats["stopped"] = True
                stats["stop_stage"] = "refresh-persist"
                stats["clean_skipped"] = True
                logger.warning("STRM 刷新意图持久化失败，停止继续生成 type=%s", type(exc).__name__)
            else:
                overflow_dirs.clear()
        return
    paths.append(path)


def _track_change(
    stats: dict, action: str, target, strm_root,
    *, on_refresh_paths: Callable[[list[str]], object] | None = None,
) -> None:
    """记录有界展示变化；执行路径溢出时交给策略感知的持久化回调。"""
    if target and not Path(str(target)).is_absolute():
        managed = _safe_indexed_path(str(target), strm_root)
        if managed is not None:
            target = managed
    append_change(stats, relative_change(action, target, strm_root))
    if action != "removed_dir":
        _record_changed_path(stats, target, on_refresh_paths=on_refresh_paths)


@dataclass(frozen=True)
class CleanupDecision:
    """失效清理的统一安全判定。

    删除是不可逆操作：只有本轮扫描完整、无 Provider 错误、未取消且快照
    自洽时才允许删除未知旧对象。任一条件不成立时只允许更新已确认对象。
    """

    scan_completed: bool = True
    scan_partial: bool = False
    provider_error: bool = False
    cancelled: bool = False
    snapshot_consistent: bool = True
    reasons: tuple[str, ...] = ()

    @property
    def cleanup_allowed(self) -> bool:
        return (
            self.scan_completed
            and not self.scan_partial
            and not self.provider_error
            and not self.cancelled
            and self.snapshot_consistent
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "scan_completed": self.scan_completed,
            "scan_partial": self.scan_partial,
            "provider_error": self.provider_error,
            "cancelled": self.cancelled,
            "snapshot_consistent": self.snapshot_consistent,
            "cleanup_allowed": self.cleanup_allowed,
            "reasons": list(self.reasons),
        }


def evaluate_cleanup_decision(
    stats: dict,
    *,
    scan_errors: int = 0,
    consistency_errors: int = 0,
    cancelled: bool = False,
) -> CleanupDecision:
    """把散落的安全条件收敛成一次可审计判定。"""
    scan_incomplete = bool((stats or {}).get("scan_incomplete"))
    stopped = bool(cancelled or (stats or {}).get("stopped"))
    provider_error = (scan_errors or 0) > 0
    snapshot_consistent = (consistency_errors or 0) == 0
    reasons: list[str] = []
    if scan_incomplete:
        reasons.append(
            str((stats or {}).get("scan_limit_reason") or "") or "云端目录扫描不完整"
        )
    if provider_error:
        reasons.append("云盘目录读取失败")
    if not snapshot_consistent:
        reasons.append("本地 STRM 快照与索引不一致")
    if stopped:
        reasons.append("本轮同步已被取消")
    return CleanupDecision(
        scan_completed=not scan_incomplete,
        scan_partial=scan_incomplete,
        provider_error=provider_error,
        cancelled=stopped,
        snapshot_consistent=snapshot_consistent,
        reasons=tuple(reasons),
    )


def apply_cleanup_decision(stats: dict, decision: CleanupDecision) -> bool:
    """把判定写入统计并返回是否允许清理，保证 Web/TG 口径一致。"""
    stats["cleanup_decision"] = decision.as_dict()
    if not decision.cleanup_allowed:
        stats["clean_skipped"] = True
    return decision.cleanup_allowed


def finalize_changed_paths(stats: dict) -> dict:
    """去重本轮变化文件；changed_dirs 只保留超出精确跟踪上限的溢出目录。"""
    paths = [
        str(item) for item in (stats.get("changed_strm_paths") or []) if str(item)
    ]
    stats["changed_strm_paths"] = list(dict.fromkeys(paths))
    stats["changed_dirs"] = list(dict.fromkeys(
        str(item) for item in (stats.get("changed_overflow_dirs") or []) if str(item)
    ))
    return stats

DEFAULT_VIDEO_EXTS = set(DEFAULT_STRM_VIDEO_EXTS)

DEFAULT_METADATA_EXTS = set(DEFAULT_STRM_METADATA_EXTS)


def parse_strm_extensions(
    value: str | Iterable[str] | None, *, defaults: Iterable[str] = (),
) -> tuple[str, ...]:
    """配置和执行共用扩展名解析，保留顺序，空值沿用调用方默认。"""
    if isinstance(value, str):
        parts = re.split(r"[,，\s]+", value)
    elif value is None:
        parts = ()
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = value
    else:
        raise ValueError("STRM 文件类型必须是扩展名字符串或数组")
    if any(not isinstance(part, str) for part in parts):
        raise ValueError("STRM 文件类型只能包含扩展名字符串")
    normalized = (part.strip().lower().lstrip(".") for part in parts)
    return tuple(dict.fromkeys(part for part in normalized if part)) or tuple(defaults)


def validate_strm_extensions(
    video_exts: str | Iterable[str] | None,
    metadata_exts: str | Iterable[str] | None,
) -> tuple[set[str], set[str]]:
    """视频和正在同步的伴随类型必须互斥，分类前拒绝冲突以保护已生成文件。"""
    video = set(parse_strm_extensions(video_exts, defaults=DEFAULT_STRM_VIDEO_EXTS))
    metadata = set(parse_strm_extensions(metadata_exts))
    overlap = video & metadata
    if overlap:
        raise ValueError(f"STRM 视频与伴随文件类型不能重复: {', '.join(sorted(overlap))}")
    return video, metadata


STRM_SUBDIR = "光鸭云盘"
MAX_PATH_COMPONENT_BYTES = 255
MAX_RELATIVE_PATH_BYTES = 3072
# 给常用的字幕语言、forced/default 标志和扩展名预留空间，后来加字幕仍使用同一基名。
_STRM_STEM_BYTES = MAX_PATH_COMPONENT_BYTES - 48
_SUBTITLE_EXTENSIONS = frozenset({"srt", "ass", "ssa", "sub", "idx", "vtt", "sup", "smi", "sami"})
DEFAULT_SCAN_WORKERS = 15
MAX_SCAN_WORKERS = 32
_SCAN_PROGRESS_INTERVAL = 2.5
# 账号分页异常时，同时限制目录数量和真实请求数，防止少量大目录放大回退成本。
_MAX_UNSTABLE_SOURCE_DIRECTORIES = 512
_MAX_SOURCE_RECHECK_REQUESTS = 2 * _MAX_UNSTABLE_SOURCE_DIRECTORIES
_MAX_MISSING_ID_CHECKS = 32
DEFAULT_VERIFY_WORKERS = 8
MAX_VERIFY_WORKERS = 32
DEFAULT_SCAN_MAX_DIRECTORIES = 100_000
DEFAULT_SCAN_MAX_ENTRIES = 2_000_000
DEFAULT_SCAN_MAX_CANDIDATES = 500_000
DEFAULT_SCAN_DEADLINE_SECONDS = 3_600
DEFAULT_METADATA_MAX_FILE_MB = 64
DEFAULT_METADATA_DEADLINE_SECONDS = 300
_HARD_SCAN_MAX_DIRECTORIES = 1_000_000
_HARD_SCAN_MAX_ENTRIES = 10_000_000
_HARD_SCAN_MAX_CANDIDATES = 2_000_000
_HARD_SCAN_DEADLINE_SECONDS = 21_600
_HARD_METADATA_MAX_FILE_MB = 512
_HARD_METADATA_DEADLINE_SECONDS = 1_800
_HASH_LENGTH = 12
_WINDOWS_RESERVED_COMPONENTS = {"CON", "PRN", "AUX", "NUL"} | {
    f"{prefix}{number}"
    for prefix in ("COM", "LPT")
    for number in range(1, 10)
}
STRM_OPERATION_LOCK = CrossProcessLock("strm-operation")


def _bounded_positive_setting(key: str, default: int, hard_max: int) -> int:
    return max(1, min(get_int(key, default), hard_max))


def _scan_limits() -> tuple[int, int, int, int]:
    """返回全量扫描资源预算；默认足够大，只拦截失控目录树。"""
    return (
        _bounded_positive_setting(
            "STRM_SCAN_MAX_DIRECTORIES",
            DEFAULT_SCAN_MAX_DIRECTORIES,
            _HARD_SCAN_MAX_DIRECTORIES,
        ),
        _bounded_positive_setting(
            "STRM_SCAN_MAX_ENTRIES",
            DEFAULT_SCAN_MAX_ENTRIES,
            _HARD_SCAN_MAX_ENTRIES,
        ),
        _bounded_positive_setting(
            "STRM_SCAN_MAX_CANDIDATES",
            DEFAULT_SCAN_MAX_CANDIDATES,
            _HARD_SCAN_MAX_CANDIDATES,
        ),
        _bounded_positive_setting(
            "STRM_SCAN_DEADLINE_SECONDS",
            DEFAULT_SCAN_DEADLINE_SECONDS,
            _HARD_SCAN_DEADLINE_SECONDS,
        ),
    )


def _metadata_file_limit() -> int:
    return _bounded_positive_setting(
        "STRM_METADATA_MAX_FILE_MB",
        DEFAULT_METADATA_MAX_FILE_MB,
        _HARD_METADATA_MAX_FILE_MB,
    ) * 1024 * 1024


def _metadata_download_deadline_seconds() -> int:
    return _bounded_positive_setting(
        "STRM_METADATA_DEADLINE_SECONDS",
        DEFAULT_METADATA_DEADLINE_SECONDS,
        _HARD_METADATA_DEADLINE_SECONDS,
    )


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节安全裁剪，不产生半个多字节字符。"""
    if max_bytes <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def safe_path_component(
    name: str,
    *,
    extra_suffix: str = "",
    max_bytes: int = MAX_PATH_COMPONENT_BYTES,
) -> str:
    """生成单个安全路径组件。

    只要清洗改变原名，就加入基于原始名称的稳定哈希，避免 ``A\\B`` 与
    ``A_B`` 等名称在清洗后碰撞。超长名称保留扩展名和调用方后缀。
    """
    raw = (name or "")
    cleaned = "".join(
        "_" if char in '/\\<>:"|?*' or ord(char) < 32 else char
        for char in raw
    ).rstrip(" .")
    if cleaned in {"", ".", ".."}:
        cleaned = "_"
    component_stem = cleaned.split(".", 1)[0].upper()
    if component_stem in _WINDOWS_RESERVED_COMPONENTS:
        cleaned = f"_{cleaned}"
    changed = cleaned != raw

    suffix = Path(cleaned).suffix
    stem = cleaned[:-len(suffix)] if suffix else cleaned
    full = f"{cleaned}{extra_suffix}"
    if not changed and len(full.encode("utf-8")) <= max_bytes:
        return full

    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:_HASH_LENGTH]
    marker = f"~{digest}"
    if len(f"{marker}{suffix}{extra_suffix}".encode("utf-8")) >= max_bytes:
        stem, suffix = cleaned, ""
    reserved = len(f"{marker}{suffix}{extra_suffix}".encode("utf-8"))
    stem_budget = max(1, max_bytes - reserved)
    short_stem = _truncate_utf8(stem, stem_budget).rstrip(" .") or "_"
    result = f"{short_stem}{marker}{suffix}{extra_suffix}"
    if len(result.encode("utf-8")) > max_bytes:
        result = _truncate_utf8(result, max_bytes)
    return result


_ADULT_IDENTITY_TAG = re.compile(
    r"\s*[\{\(](?:metatube|clean_title)-[A-Za-z0-9._-]+[\}\)]\s*",
    re.IGNORECASE,
)


def _jellyfin_visible_name(value: str) -> str:
    """移除 Jellyfin 不识别的成人媒体内部身份标记。"""
    cleaned = _ADULT_IDENTITY_TAG.sub(" ", (value or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return re.sub(r"\s+(?=\.[A-Za-z0-9]{1,8}$)", "", cleaned)


def _safe_rel_parts(rel_dir: str) -> list[str]:
    parts = [part for part in (rel_dir or "").replace("\\", "/").split("/") if part]
    return [safe_path_component(_jellyfin_visible_name(part)) for part in parts]


def source_directory_component(rel_prefix: str) -> str:
    """来源分配、目录核验及清理共用生成器实际使用的目录名。"""
    return _safe_rel_parts(safe_path_component(rel_prefix))[0] if rel_prefix.strip() else ""


def _relative_size(parts: list[str]) -> int:
    return len("/".join(parts).encode("utf-8"))


def _bounded_directory_parts(dir_parts: list[str]) -> list[str]:
    """目录预留完整文件名空间，同目录的指针和伴随文件采用同一折叠结果。"""
    directory_budget = MAX_RELATIVE_PATH_BYTES - MAX_PATH_COMPONENT_BYTES - 1
    relative = [STRM_SUBDIR, *dir_parts]
    if _relative_size(relative) <= directory_budget:
        return relative

    digest_source = "/".join(dir_parts)
    marker = f"~path-{hashlib.sha256(digest_source.encode('utf-8')).hexdigest()[:_HASH_LENGTH]}"
    if len(dir_parts) >= 3:
        compressed_dirs = [dir_parts[0], marker, dir_parts[-1]]
    else:
        compressed_dirs = [marker]
    relative = [STRM_SUBDIR, *compressed_dirs]
    if _relative_size(relative) <= directory_budget:
        return relative
    return [STRM_SUBDIR, marker]


def _target_path(strm_root: str, rel_dir: str, filename: str) -> Path:
    parts = _bounded_directory_parts(_safe_rel_parts(rel_dir))
    root = Path(strm_root).expanduser().resolve(strict=False)
    target = root.joinpath(*parts, filename)
    if not target.resolve(strict=False).is_relative_to(root):
        raise ValueError("STRM 输出路径超出配置根目录")
    return target


def _safe_indexed_path(path_text: object, strm_root: str) -> Path | None:
    """仅接受当前输出子树中的路径，允许配置根本身为链接。"""
    value = str(path_text or "").strip()
    if not value:
        return None
    try:
        root = Path(strm_root).expanduser().resolve(strict=False)
        location = _cleanup_location(value, {root: root})
        return location[1] if location is not None else None
    except (ValueError, RuntimeError, OSError):
        return None


def _require_output_path(target: Path, strm_root: str) -> None:
    if _safe_indexed_path(target, strm_root) != target:
        raise _STRMOwnershipError(f"STRM 输出路径已变化、越界或经过链接，请核对 {target}")


def _index_path_aliases(path: Path, strm_root: str) -> tuple[str, str]:
    """安装与归属查询共用当前根下的绝对/历史相对路径。"""
    return str(path), str(path.relative_to(Path(strm_root).expanduser().resolve(strict=False)))


def _strm_stem(stem: str) -> str:
    return safe_path_component(stem, max_bytes=_STRM_STEM_BYTES)


def _visible_video_stem(name: str) -> str:
    visible = _jellyfin_visible_name(name)
    # 去扩展名时保留完整云端名称，路径分隔符由安全组件算法清洗并消歧。
    return visible.removesuffix(Path(visible).suffix)


def _strm_target(file: GuangYaFile, rel_dir: str, strm_root: str) -> Path:
    return _target_path(strm_root, rel_dir, _strm_stem(_visible_video_stem(file.name)) + ".strm")


def _companion_prefixes(name: str) -> Iterator[str]:
    """按最长候选优先匹配真实同目录视频，保留字幕语言及标志。"""
    stem, _, extension = name.rpartition(".")
    extension = extension.casefold()
    if extension == "nfo" and stem:
        yield stem
    elif extension in _SUBTITLE_EXTENSIONS:
        while stem:
            yield stem
            stem = stem.rpartition(".")[0]


@dataclass(frozen=True)
class _VideoStems:
    exact: dict[str, GuangYaFile]
    folded: dict[str, str | None]  # 同一折叠键对应多个原名时为 None。


def _videos_by_stem(files: Iterable[GuangYaFile], video_exts: set[str], threshold_bytes: int) -> _VideoStems:
    videos: dict[str, GuangYaFile] = {}
    for item in files:
        if item.is_dir or item.name.rpartition(".")[2].lower() not in video_exts or 0 < item.size < threshold_bytes:
            continue
        stem = _visible_video_stem(item.name)
        current = videos.get(stem)
        if current is None or _candidate_sort_key((item, "")) < _candidate_sort_key((current, "")):
            videos[stem] = item
    folded: dict[str, str | None] = {}
    for stem in videos:
        key = stem.casefold()
        folded[key] = None if key in folded else stem
    return _VideoStems(videos, folded)


def _is_subtitle(name: str) -> bool:
    return name.rpartition(".")[2].casefold() in _SUBTITLE_EXTENSIONS


def _companion_owner(name: str, videos: _VideoStems) -> tuple[str, str] | None:
    prefixes = tuple(_companion_prefixes(name))
    for prefix in prefixes:
        if prefix in videos.exact:
            return prefix, prefix
    if _is_subtitle(name):
        matches = [(prefix, videos.folded[key]) for prefix in prefixes if (key := prefix.casefold()) in videos.folded]
        if matches:
            prefix, stem = matches[0]
            if len(matches) == 1 and stem is not None:
                return prefix, stem
            logger.warning("字幕 %s 对应多个视频，保留独立文件名", name)
    return None


def _companion_basename(name: str, prefix: str, owner: str) -> str:
    default = safe_path_component(name)
    stem = _strm_stem(owner)
    if stem == prefix and default == name:
        return name
    suffix_budget = MAX_PATH_COMPONENT_BYTES - len(stem.encode("utf-8")) - 1
    tail = safe_path_component(name[len(prefix) + 1:], max_bytes=suffix_budget)
    return f"{stem}.{tail}"


def _metadata_basename(file: GuangYaFile, videos: _VideoStems | None) -> tuple[str, GuangYaFile | None]:
    name = _jellyfin_visible_name(file.name)
    if videos is not None and (match := _companion_owner(name, videos)):
        prefix, stem = match
        return _companion_basename(name, prefix, stem), videos.exact[stem]
    return safe_path_component(name), None


def _metadata_target(file: GuangYaFile, rel_dir: str, strm_root: str, *,
                     video_stems: _VideoStems | None = None) -> Path:
    basename, _ = _metadata_basename(file, video_stems)
    return _target_path(strm_root, rel_dir, basename)


def _incremental_parent_files(
    client: GuangYaClient, parent_id: str,
    snapshots: dict[str, dict[str, GuangYaFile]], should_stop: Callable[[], bool] | None,
) -> dict[str, GuangYaFile]:
    if parent_id not in snapshots:
        snapshots[parent_id] = {
            row.file_id: row for row in client.iter_dir(
                parent_id, should_stop=should_stop, max_items=_INCREMENTAL_PARENT_BATCH_MAX_ITEMS,
            ) if row.file_id
        }
    if should_stop and should_stop():
        raise _STRMStopped("增量目录核对已停止")
    return snapshots[parent_id]


def _metadata_target_for_change(
    file: GuangYaFile, rel_dir: str, strm_root: str, *, client: GuangYaClient,
    video_exts: set[str], threshold_bytes: int, videos_by_parent: dict[str, _VideoStems],
    parent_snapshots: dict[str, dict[str, GuangYaFile]],
    should_stop: Callable[[], bool] | None = None,
) -> tuple[Path, GuangYaFile | None]:
    name = _jellyfin_visible_name(file.name)
    parts = _safe_rel_parts(rel_dir)
    unchanged_short_path = (
        safe_path_component(name, max_bytes=_STRM_STEM_BYTES) == name
        and _bounded_directory_parts(parts) == [STRM_SUBDIR, *parts]
    )
    if not any(_companion_prefixes(name)) or (unchanged_short_path and not _is_subtitle(name)):
        return _metadata_target(file, rel_dir, strm_root), None
    parent_id = file.parent_id or "0"
    if parent_id not in videos_by_parent:
        siblings = _incremental_parent_files(client, parent_id, parent_snapshots, should_stop)
        videos_by_parent[parent_id] = _videos_by_stem(siblings.values(), video_exts, threshold_bytes)
    basename, owner = _metadata_basename(file, videos_by_parent[parent_id])
    return _target_path(strm_root, rel_dir, basename), None if unchanged_short_path and basename == name else owner


def _metadata_job_target(job: dict[str, Any], file: GuangYaFile, rel_dir: str, strm_root: str) -> Path:
    """续跑复用扫描选定的目标，旧任务的展示路径仍须通过目录与文件名校验。"""
    default = _metadata_target(file, rel_dir, strm_root)
    # 先按计划名判断归属。文件系统上的链接由正式写入共用的边界拒绝。
    planned = Path(strm_root).expanduser().resolve(strict=False) / str(job.get("target_rel_path") or "").strip()
    if planned == default or planned.parent != default.parent:
        return default
    name = _jellyfin_visible_name(file.name)
    prefixes = tuple(_companion_prefixes(name))
    if any(_companion_basename(name, prefix, prefix) == planned.name for prefix in prefixes):
        return planned
    if _is_subtitle(name):
        # 原字幕名无法还原大小写不同的视频短名，用同来源 STRM 索引核对已规划的路径。
        video_paths = (
            alias for stem in _companion_prefixes(planned.name)
            for alias in _index_path_aliases(planned.with_name(f"{stem}.strm"), strm_root)
        )
        video_source = f"guangya:{job.get('source_id') or ''}"
        for row in strm_repo.list_strm_path_owners(video_paths):
            if row["source"] != video_source:
                continue
            stem = _visible_video_stem(row["filename"])
            folded_stem = stem.casefold()
            if any(
                prefix.casefold() == folded_stem and _companion_basename(name, prefix, stem) == planned.name
                for prefix in prefixes
            ):
                return planned
    return default


def _metadata_queue_payload(
    file: GuangYaFile,
    rel_dir: str,
    strm_root: str,
    *,
    target: Path | None = None,
    source_id: str,
    source_name: str,
    force: bool = False,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict[str, Any]:
    """生成不含签名直链的持久化元数据任务快照。"""
    target = target if target is not None else _metadata_target(file, rel_dir, strm_root)
    return {
        "source_id": source_id,
        "source_name": (source_name or source_id),
        "file_id": file.file_id,
        "parent_id": (file.parent_id or ""),
        "filename": file.name,
        "etag": (file.etag or ""),
        "size": max(0, (file.size or 0)),
        "rel_dir": (rel_dir or ""),
        "target_rel_path": str(target.relative_to(Path(strm_root).expanduser().resolve())),
        "force": force,
        "refresh_policy": asdict(replace(refresh_policy, run_id=None) if refresh_policy else StrmRefreshPolicy(
            media_root=str((Path(strm_root).expanduser() / STRM_SUBDIR).resolve()),
        )),
    }


def _temporary_path(target: Path, suffix: str = ".part") -> Path:
    return target.with_name(f".mediaflux-{uuid.uuid4().hex}{suffix}")


def _copy_backup(path: Path) -> Optional[Path]:
    if not path.is_file():
        return None
    backup = _temporary_path(path, ".backup")
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, backup)
    return backup


def _discard_backup(backup: Optional[Path]) -> None:
    if not backup:
        return
    try:
        backup.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("清理 STRM 事务备份失败 type=%s", type(exc).__name__)


def _restore_installed_file(
    path: Path,
    backup: Optional[Path],
    installed_fingerprint: str,
    action: str,
) -> bool:
    """仅当路径仍是本次刚写入的内容时回滚，避免覆盖已检测到的外部修改。"""
    if not installed_fingerprint:
        _discard_backup(backup)
        return False
    try:
        installed = _detach_owned_file(
            path, [{"content_fingerprint": installed_fingerprint}], action,
        )
    except _STRMOwnershipError:
        logger.warning("%s回滚已跳过：目标在事务期间被外部修改 %s，原备份 %s", action, path, backup)
        return False
    if installed is None:
        return False
    restored = backup is None or _restore_deleted_file(path, backup, action)
    _discard_backup(installed)
    return restored


def _restore_deleted_file(path: Path, backup: Optional[Path], action: str) -> bool:
    """仅在本次确实删除且路径仍为空时恢复，避免覆盖随后创建的文件。"""
    if backup is None:
        return False
    try:
        move_entry_no_replace_at(backup, path)
    except FileExistsError:
        logger.warning("%s回滚已跳过：原路径已被外部重新创建 %s，备份保留在 %s", action, path, backup)
        return False
    return True


def _delete_owned_file(path: Path, rows, action: str) -> bool:
    """摘下实际目录项，再删除已核实的事务副本。"""
    staged = _detach_owned_file(path, rows, action)
    if staged is None:
        return False
    try:
        staged.unlink()
    except OSError:
        _restore_deleted_file(path, staged, action)
        raise
    return True


def _detach_owned_file(path: Path, rows, action: str) -> Path | None:
    """原子摘下实际文件，在事务私有路径上核对身份与字节。"""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise _STRMOwnershipError(f"{action}：目标不是普通文件，已保留 {path}")
    fd, name = tempfile.mkstemp(prefix=".mediaflux-", suffix=".backup", dir=path.parent)
    os.close(fd)
    staged = Path(name)
    try:
        path.replace(staged)
    except FileNotFoundError:
        _discard_backup(staged)
        return None
    except OSError:
        _discard_backup(staged)
        raise

    fingerprints = {
        _row_field(row, "content_fingerprint", "") for row in rows if row is not None
    }
    try:
        before = staged.lstat()
        if stat.S_ISREG(before.st_mode) and _content_fingerprint(staged) in fingerprints:
            after = staged.lstat()
            if (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns
            ) == (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
            ):
                return staged
    except OSError:
        _restore_deleted_file(path, staged, action)
        raise
    _restore_deleted_file(path, staged, action)
    raise _STRMOwnershipError(
        f"{action}：已停止，本地文件内容与 STRM 索引不一致，请人工核对 {path}"
    )


def _retained_indexed_paths(
    paths: Iterable[str], strm_root: str, *, removing: set[tuple[str, str]] | None = None,
) -> set[str]:
    """按当前根同时查询绝对/历史相对路径；source/file_id 联合标识 owner。"""
    removing = removing or set()
    aliases: dict[str, str] = {}
    for value in paths:
        path = _managed_path(value, strm_root)
        if path is not None:
            canonical = str(path)
            for alias in (value, *_index_path_aliases(path, strm_root)):
                aliases[alias] = canonical
    return {
        aliases[str(row["strm_path"])]
        for row in strm_repo.list_strm_path_owners(aliases)
        if (str(row["source"]), str(row["file_id"])) not in removing
    }


def _row_field(row, key: str, default=""):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _content_fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def _fingerprint_matches(path: Path, fingerprint: object) -> bool:
    value = str(fingerprint or "").strip().lower()
    if len(value) != 71 or not value.startswith("sha256:"):
        return False
    try:
        int(value[7:], 16)
        return path.is_file() and _content_fingerprint(path) == value
    except (OSError, ValueError):
        return False


class _STRMStopped(RuntimeError):
    pass


class _STRMOwnershipError(RuntimeError):
    """本地文件已脱离持久化索引所有权，禁止自动覆盖或删除。"""


def _require_owned_file(path: Path, rows, action: str) -> None:
    """文件存在时必须由至少一条内容指纹一致的索引记录认领。"""
    if not path.is_file():
        return
    if any(
        _fingerprint_matches(path, _row_field(row, "content_fingerprint", ""))
        for row in rows
        if row is not None
    ):
        return
    raise _STRMOwnershipError(
        f"{action}：已停止，本地文件内容与 STRM 索引不一致，请人工核对 {path}"
    )


def _require_file_snapshot(path: Path, fingerprint: str, action: str) -> None:
    """覆盖前复核文件仍是本轮检查到的内容，避免吞掉并发外部写入。"""
    if fingerprint and _fingerprint_matches(path, fingerprint):
        return
    raise _STRMOwnershipError(
        f"{action}：已停止，本地文件在同步期间再次变化，请重新执行同步 {path}"
    )


def _row_snapshot(row) -> dict:
    return {
        "file_id": str(row["file_id"]),
        "etag": str(row["etag"] or ""),
        "size": int(row["size"] or 0),
        "filename": str(row["filename"] or ""),
        "strm_path": str(row["strm_path"] or ""),
        "content_fingerprint": str(_row_field(row, "content_fingerprint", "") or ""),
    }


def _restore_index_row(source_key: str, row: dict) -> None:
    strm_repo.upsert_strm_index(
        source_key,
        row["file_id"],
        row["etag"],
        row["size"],
        row["filename"],
        row["strm_path"],
        row.get("content_fingerprint", ""),
    )


def _rollback_index(
    source_key: str,
    new_file_id: str,
    current_row: Optional[dict],
    conflicting_rows: list[dict],
    index_changed: bool,
) -> None:
    if not index_changed:
        return
    try:
        if current_row:
            _restore_index_row(source_key, current_row)
        else:
            strm_repo.delete_strm_index_ids(source_key, [new_file_id])
        for row in conflicting_rows:
            _restore_index_row(source_key, row)
    except Exception as exc:
        logger.error("回滚 STRM 索引失败 file=%s type=%s", new_file_id, type(exc).__name__)


def build_play_url(base_url: str, file_id: str | int, etag: str,
                   size: str | int, filename: str) -> str:
    """构造 302 反代播放地址。"""
    from app.modules.playgy_signing import encode_playgy_path_token, sign_playgy

    safe_etag = etag or "0"
    safe_size = size or 0
    signature = sign_playgy(file_id, safe_etag, safe_size)
    query_params = {"v": "1", "sig": signature}
    if "/" in str(file_id) or "/" in safe_etag:
        path_file_id = encode_playgy_path_token(str(file_id))
        path_etag = encode_playgy_path_token(safe_etag)
        query_params["enc"] = "b64"
    else:
        path_file_id = str(file_id)
        path_etag = safe_etag
    segments = (path_file_id, path_etag, safe_size, filename)
    encoded_path = "/".join(quote(str(segment), safe="") for segment in segments)
    query = urlencode(query_params)
    return f"{base_url.rstrip('/')}/playgy/{encoded_path}?{query}"


def _read_strm_state(path: Path, expected_url: str) -> tuple[bool, str]:
    """一次读取同时校验播放地址并计算内容指纹。"""
    try:
        payload = path.read_bytes()
    except (OSError, ValueError):
        return False, ""
    if payload != expected_url.encode("utf-8"):
        return False, ""
    return True, f"sha256:{hashlib.sha256(payload).hexdigest()}"


def generate_strm(
    file: GuangYaFile,
    rel_dir: str,
    base_url: str,
    strm_root: str,
    *,
    before_replace: Callable[[Path, str], None] | None = None,
    on_replaced: Callable[[Path, str], None] | None = None,
) -> Path:
    """为单个光鸭文件原子生成 .strm，返回生成路径。"""
    play_url = build_play_url(base_url, file.file_id, file.etag, file.size, file.name)
    target = _strm_target(file, rel_dir, strm_root)
    _require_output_path(target, strm_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = _temporary_path(target)
    try:
        temp.write_text(play_url, encoding="utf-8")
        prepared_fingerprint = _content_fingerprint(temp)
        if before_replace:
            before_replace(target, prepared_fingerprint)
        _require_output_path(target, strm_root)
        temp.replace(target)
        if on_replaced:
            on_replaced(target, prepared_fingerprint)
    finally:
        temp.unlink(missing_ok=True)
    return target


@dataclass(frozen=True)
class PreparedMetadataDownload:
    target: Path
    temp: Path
    fingerprint: str


def prepare_metadata_download(
    file: GuangYaFile,
    rel_dir: str,
    strm_root: str,
    client: Optional[GuangYaClient] = None,
    *,
    target: Path | None = None,
    download_url: str = "",
    should_stop: Callable[[], bool] | None = None,
) -> PreparedMetadataDownload:
    """只把元数据流式下载到同目录临时文件，不触碰正式目标。"""
    byte_limit = _metadata_file_limit()
    declared_file_size = (file.size or 0)
    if declared_file_size < 0 or declared_file_size > byte_limit:
        raise ValueError("元数据文件超过下载大小上限")
    deadline_seconds = _metadata_download_deadline_seconds()
    started = time.monotonic()
    target = target if target is not None else _metadata_target(file, rel_dir, strm_root)
    _require_output_path(target, strm_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = _temporary_path(target)
    requester = (
        requests.get
        if requests.get is not _ORIGINAL_REQUESTS_GET
        else _get_metadata_session().get
    )
    max_retries = 1
    last_exc = None

    for attempt in range(max_retries + 1):
        try:
            if should_stop and should_stop():
                raise _STRMStopped("STRM 元数据后台任务已停止")
            remaining = deadline_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("元数据下载超过总时限")
            url = (download_url or "")
            if not url or (attempt > 0 and client is not None):
                if client is None:
                    raise RuntimeError("缺少元数据下载客户端")
                url = (client.get_download_url(file.file_id) or "")
            if not url:
                raise RuntimeError("无法获取元数据下载直链")
            with requester(
                url,
                stream=True,
                timeout=(min(10.0, remaining), min(30.0, remaining)),
            ) as resp:
                resp.raise_for_status()
                raw_length = str(
                    getattr(resp, "headers", {}).get("Content-Length", "") or ""
                ).strip()
                if raw_length:
                    try:
                        content_length = int(raw_length)
                    except ValueError as exc:
                        raise ValueError("元数据响应 Content-Length 无效") from exc
                    if content_length < 0 or content_length > byte_limit:
                        raise ValueError("元数据响应超过下载大小上限")
                downloaded = 0
                with temp.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=256 * 1024):
                        if should_stop and should_stop():
                            raise _STRMStopped("STRM 元数据后台任务已停止")
                        if time.monotonic() - started > deadline_seconds:
                            raise TimeoutError("元数据下载超过总时限")
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > byte_limit:
                            raise ValueError("元数据实际下载内容超过大小上限")
                        fh.write(chunk)
            if declared_file_size and downloaded != declared_file_size:
                # HTTP framing 只保证响应自身完整，不保证它是云端声明的对象。
                # 作为可重试内容错误处理：不发布临时文件，重新取直链后重试。
                raise RuntimeError("元数据实际下载大小与云端对象不一致")
            return PreparedMetadataDownload(
                target=target,
                temp=temp,
                fingerprint=_content_fingerprint(temp),
            )
        except (_STRMStopped, TimeoutError, ValueError):
            if temp.exists():
                temp.unlink(missing_ok=True)
            raise
        except Exception as exc:
            last_exc = exc
            if temp.exists():
                temp.unlink(missing_ok=True)
            if attempt < max_retries:
                time.sleep(1.0)
                continue
            raise last_exc
    raise RuntimeError("元数据下载未产生结果")


def _candidate_sort_key(candidate: tuple[GuangYaFile, str]) -> tuple:
    file, _rel_dir = candidate
    return (-(file.size or 0), file.file_id, file.etag, file.name)


def _record_candidate(
    winners: dict[str, tuple[GuangYaFile, str, int]],
    target: Path,
    candidate: tuple[GuangYaFile, str],
) -> None:
    """每个目标只保留稳定赢家与重复数，避免全量候选列表驻留。"""
    target_text = str(target)
    current = winners.get(target_text)
    if current is None:
        winners[target_text] = (candidate[0], candidate[1], 0)
        return
    current_candidate = (current[0], current[1])
    winner = candidate if _candidate_sort_key(candidate) < _candidate_sort_key(
        current_candidate
    ) else current_candidate
    winners[target_text] = (winner[0], winner[1], current[2] + 1)


def _directory_metadata_winners(
    files: Iterable[GuangYaFile], rel_dir: str, strm_root: str, video_stems: _VideoStems,
    metadata_exts: set[str], *, exclude: set[str] | frozenset[str] = frozenset(),
) -> dict[str, tuple[GuangYaFile, str, int]]:
    """同一目录快照只按落盘路径分组一次，增量与手动重试沿用全量扫描的排序。"""
    winners: dict[str, tuple[GuangYaFile, str, int]] = {}
    for file in files:
        if not file.is_dir and file.file_id not in exclude and file.name.rpartition(".")[2].lower() in metadata_exts:
            target = _metadata_target(file, rel_dir, strm_root, video_stems=video_stems)
            _record_candidate(winners, target, (file, rel_dir))
    return winners


def _video_fits_target(
    file: GuangYaFile, rel_dir: str, expected: Path, strm_root: str,
    video_exts: set[str], threshold_bytes: int,
) -> bool:
    _, separator, extension = file.name.rpartition(".")
    return (
        not file.is_dir and separator == "." and extension.lower() in video_exts
        and not 0 < file.size < threshold_bytes
        and _strm_target(file, rel_dir, strm_root) == expected
    )


def _video_candidate_wins(
    file: GuangYaFile,
    rel_dir: str,
    expected: Path,
    strm_root: str,
    existing_by_path: dict[str, dict[str, Any]],
    *,
    lookup_file: Callable[[str], GuangYaFile | None],
    video_exts: set[str],
    threshold_bytes: int,
    removed_ids: set[str] | None = None,
) -> bool:
    """增量和重试按完整扫描的排序核验当前目标所有者，不信任历史大小。"""
    candidate_key = _candidate_sort_key((file, rel_dir))
    for owner_id in existing_by_path.get(str(expected), {}):
        if owner_id == file.file_id or owner_id in (removed_ids or ()):
            continue
        current = lookup_file(owner_id)
        if current is None or not _video_fits_target(current, rel_dir, expected, strm_root, video_exts, threshold_bytes):
            continue
        if _candidate_sort_key((current, rel_dir)) >= candidate_key:
            continue
        if (current.parent_id or "") != (file.parent_id or ""):
            raise RuntimeError("STRM 目标竞争对象位置已变化，需要完整校准")
        return False
    return True


def _build_index_maps(existing_rows: list, strm_root: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """视频/元数据共用物理路径桶；原始行保持不变，供历史索引回滚。"""
    by_id: dict[str, Any] = {}
    by_path: dict[str, dict[str, Any]] = {}
    for row in existing_rows:
        file_id = str(_row_field(row, "file_id", "") or "")
        path = _safe_indexed_path(_row_field(row, "strm_path"), strm_root)
        if not file_id:
            continue
        by_id[file_id] = row
        if path is not None:
            by_path.setdefault(str(path), {})[file_id] = row
    return by_id, by_path


def _flush_fingerprint_backfills(
    source_key: str,
    items: list[dict[str, Any]],
    existing_by_id: dict[str, Any],
) -> None:
    """按最终索引过滤并一次补写，避免复活淘汰对象或覆盖迁移后的快照。"""
    current_items = []
    for item in items:
        current = existing_by_id.get(str(item["file_id"]))
        if not current:
            continue
        if (
            str(_row_field(current, "strm_path", "") or "")
            != str(item["strm_path"])
            or str(_row_field(current, "etag", "") or "")
            != str(item["etag"] or "")
            or int(_row_field(current, "size", 0) or 0)
            != int(item["size"] or 0)
        ):
            continue
        current_items.append(item)
    if current_items:
        strm_repo.upsert_strm_index_batch(source_key, current_items)


def _update_video_index_snapshot(
    existing_by_id: dict[str, Any],
    existing_by_path: dict[str, dict[str, Any]],
    file: GuangYaFile,
    expected: Path,
    content_fingerprint: str | None = None,
    *, strm_root: str,
) -> dict[str, Any]:
    """安装成功后 O(1) 维护双索引；同目标路径冲突按 bucket 清理。"""
    file_id = file.file_id
    expected_text = str(expected)
    current = existing_by_id.get(file_id)
    if current is not None:
        previous_path = str(_safe_indexed_path(_row_field(current, "strm_path"), strm_root))
        previous_bucket = existing_by_path.get(previous_path)
        if previous_bucket is not None:
            previous_bucket.pop(file_id, None)
            if not previous_bucket:
                existing_by_path.pop(previous_path, None)
    for conflicting_id in tuple(existing_by_path.get(expected_text, {})):
        if conflicting_id == file_id:
            continue
        existing_by_id.pop(conflicting_id, None)
        existing_by_path[expected_text].pop(conflicting_id, None)
    if not existing_by_path.get(expected_text):
        existing_by_path.pop(expected_text, None)
    snapshot = {
        "file_id": file_id,
        "etag": (file.etag or ""),
        "size": (file.size or 0),
        "filename": (file.name or ""),
        "strm_path": expected_text,
        "content_fingerprint": content_fingerprint or _content_fingerprint(expected),
    }
    existing_by_id[file_id] = snapshot
    existing_by_path.setdefault(expected_text, {})[file_id] = snapshot
    return snapshot


def _recover_retry_video_paths(
    source_key: str, strm_root: str, file_ids: set[str], valid_ids: set[str], *,
    should_stop: Callable[[], bool] | None, refresh_policy: StrmRefreshPolicy | None,
    recovery: dict[str, Any] | None = None,
) -> None:
    if recovery is None:
        recovery = {"cleaned": 0}
    if recover_pending_paths(
        source_key, strm_root, recovery, valid_ids=valid_ids, only_file_ids=file_ids,
        should_stop=should_stop, on_refresh_paths=refresh_policy,
    ):
        return
    if recovery.get("stop_stage") == "recovery-cleanup":
        raise _STRMStopped("旧 STRM 路径交接已取消，保留待重试")
    detail = next(iter(recovery.get("error_samples", ())), "旧 STRM 路径交接未完成")
    raise RuntimeError(detail)


def _settle_video_takeover(
    takeover: StrmVideoTakeover, target: Path, strm_root: str, *,
    should_stop: Callable[[], bool] | None, cleanup_refresh_policy: StrmRefreshPolicy | None,
    retry_failure_id: int | None = None, recovery: dict[str, Any] | None = None,
) -> None:
    if takeover.committed:
        current = strm_repo.list_strm_index(takeover.source, only_file_ids={takeover.file_id})
        if not current or current[0]["strm_path"] != str(target) or current[0]["content_fingerprint"] != takeover.after:
            raise _STRMOwnershipError("STRM 接管后的索引已变化，请核对本地文件")
    else:
        takeover.commit()
    if takeover.failure_id is not None and takeover.failure_id != retry_failure_id:
        policy = takeover.refresh_policy
        assert policy is not None
        scope = {takeover.file_id}
        _recover_retry_video_paths(
            takeover.source, strm_root, scope, scope, should_stop=should_stop,
            refresh_policy=cleanup_refresh_policy, recovery=recovery,
        )
        if not resolve_strm_failure_with_refresh(
            takeover.failure_id, [str(target)] if policy.enabled else [],
            allow_emby=policy.allow_emby, refresh_targets=policy.refresh_targets,
            expected_status="open", takeover_source=takeover.source,
        ):
            raise RuntimeError("STRM 接管原失败项尚在重试，已保留刷新凭据")


def _recover_video_takeovers(
    source_key: str, strm_root: str, *, only_file_ids: set[str] | None = None,
    should_stop: Callable[[], bool] | None = None, retry_failure_id: int | None = None,
) -> None:
    for takeover in strm_repo.list_strm_video_takeovers(source_key):
        if only_file_ids is not None and only_file_ids.isdisjoint((takeover.file_id, *takeover.conflicting_file_ids)):
            continue
        if retry_failure_id is not None and takeover.failure_id not in (None, retry_failure_id):
            continue
        if should_stop and should_stop():
            raise _STRMStopped("STRM 接管恢复已取消")
        target = _safe_indexed_path(takeover.paths[0], strm_root)
        if target is None or str(target) != takeover.paths[0]:
            continue
        observed = _content_fingerprint(target) if target.is_file() else ""
        if observed == takeover.after:
            _settle_video_takeover(
                takeover, target, strm_root, should_stop=should_stop,
                cleanup_refresh_policy=takeover.refresh_policy, retry_failure_id=retry_failure_id,
            )
        else:
            # 尚未替换或已被外部修改，由本轮正常校验决定如何处理原目标。
            if observed and observed != takeover.before:
                logger.warning("STRM 接管恢复保留外部修改 source=%s file=%s", source_key, takeover.file_id)
            takeover.discard()


def _recover_retired_video_takeovers(
    source_key: str, result: dict[str, Any], *,
    should_stop: Callable[[], bool] | None, refresh_policy: StrmRefreshPolicy | None,
) -> list[tuple[StrmVideoTakeover, str]]:
    """先结算已证实的接管，待核验项保留原凭据和关联索引。"""
    takeovers = strm_repo.list_strm_video_takeovers(source_key)
    if not takeovers:
        return []
    roots = _cleanup_roots(source_key, "")
    blocked = []
    for takeover in takeovers:
        if should_stop and should_stop():
            raise _STRMStopped("STRM 退役接管恢复已取消")
        recovery: dict[str, Any] = {"cleaned": 0}
        try:
            location = _cleanup_location(takeover.paths[0], roots)
            if location is None or str(location[1]) != takeover.paths[0] or not (location[0] / STRM_SUBDIR).is_dir():
                raise _STRMOwnershipError("无法核实 STRM 接管的原输出根，已保留凭据")
            root, target = location
            if target.exists() and not target.is_file():
                raise _STRMOwnershipError("STRM 接管目标不再是普通文件，已保留凭据")
            try:
                observed = _content_fingerprint(target)
            except FileNotFoundError:
                observed = ""
            if observed == takeover.after:
                # 安装回执兑现原策略，退役时新删除的旧路径按本轮策略刷新。
                _settle_video_takeover(
                    takeover, target, str(root), should_stop=should_stop,
                    cleanup_refresh_policy=refresh_policy, recovery=recovery,
                )
            elif not observed or (observed == takeover.before and not takeover.committed):
                takeover.discard()
            else:
                raise _STRMOwnershipError("本地文件与 STRM 接管凭据不一致，已保留原索引和文件")
        except _STRMStopped:
            raise
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            blocked.append((takeover, str(exc)))
        finally:
            result["cleaned"] += recovery["cleaned"]
            result["removed_paths"].extend(recovery.get("changed_strm_paths") or [])
        if recovery.get("stop_stage") == "refresh-persist":
            result["stopped"] = True
            break
    return blocked


def _observe_playgy_version(file: GuangYaFile, previous) -> None:
    if previous and file.etag and file.size > 0:
        version = (file.etag, str(file.size))
        previous_version = (str(previous["etag"] or "0"), str(previous["size"] or 0))
        if version != previous_version:
            from app.modules.media_proxy import observe_playgy_file_version

            observe_playgy_file_version(file.file_id, version, previous_version)


def _install_video_candidate(
    file: GuangYaFile,
    rel_dir: str,
    expected: Path,
    base_url: str,
    strm_root: str,
    source_key: str,
    existing_by_id: dict[str, Any],
    existing_by_path: dict[str, dict[str, Any]],
    *, refresh_policy: StrmRefreshPolicy | None = None, verified_fingerprint: str = "",
    failure_id: int | None = None,
) -> tuple[int, str]:
    """事务式安装视频赢家；失败时仅回滚仍由本事务持有的内容。"""
    _require_output_path(expected, strm_root)
    current_raw = existing_by_id.get(file.file_id)
    current = _row_snapshot(current_raw) if current_raw else None
    conflicts = [
        _row_snapshot(row)
        for conflicting_id, row in existing_by_path.get(str(expected), {}).items()
        if conflicting_id != file.file_id
    ]
    previous_path = _safe_indexed_path(
        current["strm_path"] if current else "", strm_root
    )
    target_owners = list(existing_by_path.get(str(expected), {}).values())
    target_fingerprint = verified_fingerprint
    if expected.is_file():
        if previous_path == expected:
            # 已索引文件可自动修复；替换前仍复核快照，保护并发外部写入。
            target_fingerprint = verified_fingerprint or _content_fingerprint(expected)
        elif not target_owners and not _retained_indexed_paths([str(expected)], strm_root):
            # 首次安装和迁移共用恢复判定：全局无所有者且逐字节等于本轮
            # 签名 URL 才补索引与刷新，不能仅凭文件存在认领陌生内容。
            expected_url = build_play_url(base_url, file.file_id, file.etag, file.size, file.name)
            if expected.stat().st_size == len(expected_url.encode("utf-8")):
                _, target_fingerprint = _read_strm_state(expected, expected_url)
    if not target_fingerprint:
        _require_owned_file(expected, target_owners, "覆盖 STRM")
    if previous_path and previous_path != expected and not _retained_indexed_paths(
        [str(previous_path)], strm_root, removing={(source_key, file.file_id)},
    ):
        if current and not current["content_fingerprint"] and previous_path.suffix.lower() == ".strm" and previous_path.is_file():
            # 旧索引身份和签名指针必须逐字节吻合，不能凭存在或空指纹认领。
            previous_url = build_play_url(
                base_url, current["file_id"], current["etag"], current["size"], current["filename"],
            )
            if previous_path.stat().st_size == len(previous_url.encode("utf-8")):
                _, fingerprint = _read_strm_state(previous_path, previous_url)
                if fingerprint:
                    current["content_fingerprint"] = fingerprint
                    # 先持久化已核实的旧指纹；索引迁移随后才能留下可重启恢复的清理凭据。
                    strm_repo.upsert_strm_index_batch(source_key, [current])
        _require_owned_file(previous_path, [current], "删除旧 STRM")
    target_backup = _copy_backup(expected)
    previous_backup = (
        _copy_backup(previous_path)
        if previous_path and previous_path != expected else None
    )

    index_changed = False
    state = {"installed_fingerprint": "", "previous_deleted": False}
    takeover = None
    conflicting_file_ids = tuple(row["file_id"] for row in conflicts)

    def before_replace(target: Path, new_fingerprint: str) -> None:
        nonlocal takeover
        if target != expected:
            raise _STRMOwnershipError("STRM 输出根在同步期间发生变化")
        if target_fingerprint:
            _require_file_snapshot(target, target_fingerprint, "安装 STRM")
        else:
            _require_owned_file(target, target_owners, "覆盖 STRM")
        if conflicting_file_ids:
            before = _content_fingerprint(target) if target.is_file() else ""
            policy = refresh_policy
            if policy is not None and policy.request_owners is not None:
                policy = replace(policy, request_owners=list(policy.request_owners))
            takeover = StrmVideoTakeover(
                source=source_key, paths=_index_path_aliases(target, strm_root),
                file_id=file.file_id, etag=file.etag, size=file.size, filename=file.name,
                before=before, after=new_fingerprint,
                conflicting_file_ids=conflicting_file_ids, refresh_policy=policy,
                failure_id=failure_id,
            ).persist()
            if before:
                _require_file_snapshot(target, before, "安装 STRM")
            elif target.exists() or target.is_symlink():
                raise _STRMOwnershipError(f"安装 STRM：目标已被占用 {target}")

    try:
        generate_strm(
            file, rel_dir, base_url, strm_root,
            before_replace=before_replace,
            on_replaced=lambda _target, fingerprint: state.__setitem__(
                "installed_fingerprint", fingerprint
            ),
        )
        if takeover is not None:
            takeover.commit()
        else:
            strm_repo.upsert_strm_index(
                source_key, file.file_id, file.etag, file.size, file.name, str(expected),
                state["installed_fingerprint"], refresh_policy=refresh_policy if failure_id is None else None,
            )
        index_changed = True
        cleaned = 0
        if previous_path and previous_path != expected and not _retained_indexed_paths([str(previous_path)], strm_root):
            _require_output_path(previous_path, strm_root)
            state["previous_deleted"] = _delete_owned_file(
                previous_path, [current], "删除旧 STRM"
            )
            cleaned = int(state["previous_deleted"])
        _discard_backup(target_backup)
        _discard_backup(previous_backup)
        _observe_playgy_version(file, current)
        return cleaned, (state["installed_fingerprint"] or "")
    except Exception:
        try:
            restored = _restore_installed_file(
                expected, target_backup, state["installed_fingerprint"], "STRM"
            )
            if state["previous_deleted"] and previous_path:
                _restore_deleted_file(previous_path, previous_backup, "旧 STRM")
            else:
                _discard_backup(previous_backup)
            if takeover is not None and (restored or not state["installed_fingerprint"]):
                replace(takeover, committed=index_changed and takeover.failure_id is not None).discard()
        finally:
            _rollback_index(
                source_key, file.file_id, current, conflicts, index_changed
            )
        raise


def _video_generation_is_update(
    file_id: object,
    expected: Path,
    existing_by_id: dict[str, Any],
) -> bool:
    """同一远端文件的内容修复或路径迁移都属于更新，而不是新建。"""
    return expected.is_file() or str(file_id) in existing_by_id


def _can_verify_legacy_metadata_path(current, file: GuangYaFile, previous: Path, target: Path, strm_root: str) -> bool:
    return bool(current and not current["content_fingerprint"] and current["filename"] == file.name
                and previous.suffix.casefold() == target.suffix.casefold()
                and _index_matches(current, file, previous, strm_root))


def _install_metadata_candidate(
    file: GuangYaFile,
    rel_dir: str,
    expected: Path,
    strm_root: str,
    source_key: str,
    existing_rows: list,
    download_url: str,
    client: Optional[GuangYaClient] = None,
    should_stop: Callable[[], bool] | None = None,
    prepared: PreparedMetadataDownload | None = None,
    metadata_claim: dict[str, Any] | None = None,
) -> int:
    """事务式安装元数据；失败时仅回滚仍由本事务持有的内容。"""
    _require_output_path(expected, strm_root)
    current_raw = next(
        (row for row in existing_rows if str(row["file_id"]) == file.file_id),
        None,
    )
    current = _row_snapshot(current_raw) if current_raw else None
    conflicts = [
        _row_snapshot(row) for row in existing_rows
        if str(row["file_id"]) != file.file_id
        and _safe_indexed_path(row["strm_path"], strm_root) == expected
    ]
    previous_path = _safe_indexed_path(
        current["strm_path"] if current else "", strm_root
    )
    target_owners = [
        row for row in existing_rows
        if _safe_indexed_path(_row_field(row, "strm_path"), strm_root) == expected
    ]
    displaced_owners: list[sqlite3.Row] = []
    if (not target_owners and expected.is_file()
            and not _retained_indexed_paths([str(expected)], strm_root)):
        root = Path(strm_root).expanduser().resolve()
        roots = _cleanup_roots(source_key, strm_root)
        displaced_owners = strm_repo.strm_metadata_handoff_owners(
            source_key, _index_path_aliases(expected, strm_root), file,
            str(expected.relative_to(root)), media_root=str(root / STRM_SUBDIR),
        )
        displaced_owners = [
            owner for owner in displaced_owners
            if _cleanup_location(owner["strm_path"], roots) == (root, expected)
        ]
    prepared = prepared or prepare_metadata_download(
        file, rel_dir, strm_root, client,
        target=expected, download_url=download_url, should_stop=should_stop,
    )
    target_backup = previous_backup = None
    index_changed = False
    installation = {"fingerprint": ""}
    previous_deleted = False
    try:
        if prepared.target != expected:
            raise RuntimeError("元数据临时文件目标与任务不一致")
        # 历史伴随文件没有索引时，只能用本次云端完整下载逐字节证明同一内容。
        # 不覆盖、不改变原文件mtime；不同内容仍视为外部文件，不能自动认领。
        adopt = not target_owners and _fingerprint_matches(expected, prepared.fingerprint)
        if previous_path and previous_path != expected:
            if not _retained_indexed_paths([str(previous_path)], strm_root, removing={(source_key, file.file_id)}):
                if (current and _can_verify_legacy_metadata_path(current, file, previous_path, expected, strm_root)
                        and _fingerprint_matches(previous_path, prepared.fingerprint)):
                    # 旧索引只在已下载内容逐字节吻合时补指纹，路径迁移才能留下恢复凭据。
                    current["content_fingerprint"] = prepared.fingerprint
                    strm_repo.upsert_strm_index_batch(source_key, [current])
                _require_owned_file(previous_path, [current], "删除旧元数据")
            previous_backup = _copy_backup(previous_path)
        if adopt:
            _require_file_snapshot(expected, prepared.fingerprint, "认领同内容元数据")
        else:
            _require_output_path(expected, strm_root)
            target_backup = _detach_owned_file(expected, target_owners or displaced_owners[:1], "覆盖元数据")
            try:
                move_entry_no_replace_at(prepared.temp, expected)
            except FileExistsError as exc:
                raise _STRMOwnershipError(f"覆盖元数据：目标已被本地写入，请人工核对 {expected}") from exc
            installation["fingerprint"] = prepared.fingerprint
        strm_repo.upsert_strm_index(
            source_key, file.file_id, file.etag, file.size, file.name, str(expected),
            prepared.fingerprint,
            conflicting_file_ids=tuple(row["file_id"] for row in conflicts),
            metadata_claim=metadata_claim,
        )
        index_changed = True
        if (previous_path and previous_path != expected
                and not _retained_indexed_paths([str(previous_path)], strm_root)
                and not _metadata_path_waits_for_replacement(source_key, previous_path, strm_root, file.file_id)):
            _require_output_path(previous_path, strm_root)
            previous_deleted = _delete_owned_file(previous_path, [current], "删除旧元数据")
        # 索引完成且安装已通过所有写入边界后才确认。中断时旧凭据仍在，
        # 恢复会识别已有新索引归属，不会把已接管路径删掉。
        if displaced_owners:
            strm_repo.delete_strm_path_cleanup([row["id"] for row in displaced_owners])
        _discard_backup(target_backup)
        _discard_backup(previous_backup)
        return int(previous_deleted)
    except Exception:
        try:
            if fingerprint := installation["fingerprint"]:
                _restore_installed_file(expected, target_backup, fingerprint, "元数据")
            elif target_backup is not None:
                _restore_deleted_file(expected, target_backup, "元数据")
            if previous_deleted and previous_path:
                _restore_deleted_file(previous_path, previous_backup, "旧元数据")
            else:
                _discard_backup(previous_backup)
        finally:
            _rollback_index(
                source_key, file.file_id, current, conflicts, index_changed
            )
        raise
    finally:
        prepared.temp.unlink(missing_ok=True)


def _metadata_path_waits_for_replacement(source_key: str, path: Path, strm_root: str, file_id: str) -> bool:
    """退役旧路径前，检查同来源、同输出根和同路径的候补。"""
    root = Path(strm_root).expanduser().resolve()
    return bool(strm_repo.unsettled_strm_metadata_file_ids(
        source_key.removeprefix("guangya-meta:"), str(path.relative_to(root)), {file_id},
        media_root=str(root / STRM_SUBDIR),
    ))


def _prepare_strm_metadata_job_with_client(
    job: dict[str, Any],
    strm_root: str,
    *,
    client: GuangYaClient,
    remote: GuangYaFile | None = None,
    existing_rows: list[sqlite3.Row] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """复核已安装的元数据，或用指定客户端准备下载。"""
    file_id = str(job.get("file_id") or "")
    if not file_id:
        raise ValueError("元数据任务缺少 file_id")
    video_exts, _ = validate_strm_extensions(get("STRM_VIDEO_EXTS", ""), ())
    extension = str(job.get("filename") or "").rsplit(".", 1)[-1].lower()
    if extension in video_exts:
        raise ValueError("视频文件不能作为 STRM 伴随元数据下载")
    if should_stop and should_stop():
        raise _STRMStopped("元数据后台任务已停止")
    expected_snapshot = GuangYaFile(
        file_id=file_id,
        name=str(job.get("filename") or ""),
        is_dir=False,
        size=max(0, int(job.get("size") or 0)),
        etag=str(job.get("etag") or ""),
        parent_id=str(job.get("parent_id") or ""),
    )
    rel_dir = str(job.get("rel_dir") or "")
    expected = _metadata_job_target(job, expected_snapshot, rel_dir, strm_root)
    if existing_rows is None:
        existing_rows = strm_repo.list_strm_installation_rows(
            f"guangya-meta:{job.get('source_id') or ''}", file_id, _index_path_aliases(expected, strm_root)
        )
    current = next((row for row in existing_rows if str(row["file_id"]) == file_id), None)
    installed_fingerprint = (
        current["content_fingerprint"]
        if current is not None and _metadata_state_matches(current, expected_snapshot, expected, strm_root)
        else ""
    )
    handoff = job.get("refresh_handoff_json") if job.get("status") == "running" else ""
    if installed_fingerprint and handoff and json.loads(handoff) == {
        "path": str(expected), "fingerprint": installed_fingerprint,
    }:
        # 安装凭据随索引提交；补交接只需在写锁内再核对租约与文件。
        return {"file": expected_snapshot, "rel_dir": rel_dir, "prepared": None}

    remote = remote if remote is not None else client.file_info(file_id)
    if remote is None or remote.is_dir:
        raise RuntimeError("远端元数据文件不存在")
    for field_name in ("name", "etag", "size", "parent_id"):
        if str(getattr(remote, field_name) or "") != str(
            getattr(expected_snapshot, field_name) or ""
        ):
            raise RuntimeError("远端元数据快照已变化，等待下轮扫描更新队列")
    if installed_fingerprint:
        return {"file": remote, "rel_dir": rel_dir, "prepared": None}
    if handoff:
        # 已安装文件被改写或移除时，这次领取重新进入下载阶段。
        strm_repo.set_strm_metadata_refresh_handoff(job)
    url = (client.get_download_url(file_id) or "")
    if not url:
        raise RuntimeError("无法获取元数据下载直链")
    prepared = prepare_metadata_download(
        remote, rel_dir, strm_root, client,
        target=expected, download_url=url, should_stop=should_stop,
    )
    return {"file": remote, "rel_dir": rel_dir, "prepared": prepared}


def prepare_strm_metadata_job(
    job: dict[str, Any],
    strm_root: str,
    *,
    client: GuangYaClient | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """在不持有 STRM 写锁时校验远端快照并下载到临时文件。"""
    with _guangya_client_scope(client) as runtime_client:
        return _prepare_strm_metadata_job_with_client(
            job,
            strm_root,
            client=runtime_client,
            should_stop=should_stop,
        )


def commit_strm_metadata_job(
    job: dict[str, Any],
    prepared_job: dict[str, Any],
    strm_root: str,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """在 STRM 写锁内原子安装已下载的元数据并更新索引。"""
    file_id = str(job.get("file_id") or "")
    source_id = str(job.get("source_id") or "")
    remote = prepared_job.get("file")
    prepared = prepared_job.get("prepared")
    if not isinstance(remote, GuangYaFile) or (
        prepared is not None and not isinstance(prepared, PreparedMetadataDownload)
    ):
        raise ValueError("元数据准备结果无效")
    rel_dir = str(prepared_job.get("rel_dir") or job.get("rel_dir") or "")
    expected = _metadata_job_target(job, remote, rel_dir, strm_root)
    metadata_source_key = f"guangya-meta:{source_id}"
    existing_rows = strm_repo.list_strm_installation_rows(
        metadata_source_key, file_id, _index_path_aliases(expected, strm_root)
    )
    current = next(
        (row for row in existing_rows if str(row["file_id"]) == file_id), None
    )
    cleaned = 0
    status = "skipped"
    metadata_claim = job if job.get("status") == "running" else None
    if current and _metadata_state_matches(current, remote, expected, strm_root):
        if prepared is not None:
            prepared.temp.unlink(missing_ok=True)
        if metadata_claim is not None:
            strm_repo.set_strm_metadata_refresh_handoff(
                metadata_claim, (str(expected), current["content_fingerprint"]),
            )
    else:
        if prepared is None:
            raise RuntimeError("已安装元数据在准备后发生变化，等待重新下载")
        cleaned = _install_metadata_candidate(
            remote, rel_dir, expected, strm_root, metadata_source_key,
            existing_rows, "", should_stop=should_stop, prepared=prepared, metadata_claim=metadata_claim,
        )
        status = "completed"
    # 正常安装与中断复用只从持久凭据恢复旧路径；冻结策略先提交刷新，
    # 再确认凭据，故随后 ACK 失败或退出也不会丢失旧目录变化。
    recovery = {"metadata_cleaned": 0}
    recover_pending_paths(
        metadata_source_key, strm_root, recovery,
        valid_ids={file_id}, only_file_ids={file_id}, should_stop=should_stop,
        on_refresh_paths=StrmRefreshPolicy(**(
            job.get("refresh_policy") or json.loads(job.get("refresh_policy_json") or "{}")
        )),
    )
    if recovery.get("stopped"):
        raise _STRMStopped("元数据旧路径交接已停止，保留任务待重试")
    # 失败台账与任务 ACK/刷新交接由 settle_strm_metadata_job 同事务确认；
    # 安装器只返回已验证的落盘事实，不能提前关闭尚未交接的旧失败项。
    return {
        "status": status, "file_id": file_id,
        "path": str(expected), "cleaned": cleaned + recovery["metadata_cleaned"],
        "refresh_paths": [str(expected)],
    }


def _remove_indexed_rows(
    source_key: str,
    rows: list[Any],
    strm_root: str,
    *, should_stop: Callable[[], bool] | None = None,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict:
    """三类索引清理共用批量归属、删除前校验及文件/索引/刷新提交边界。"""
    result: dict[str, Any] = {
        "cleaned": 0, "removed_ids": [], "removed_paths": [], "errors": [],
        "unsafe_paths_count": 0, "stopped": False,
    }
    if not rows:
        return result
    root_locations = _cleanup_roots(source_key, strm_root)
    roots = tuple(dict.fromkeys(root_locations.values()))
    primary = roots[0] if roots else None
    available = set()
    for root in roots:
        try:
            if (root / STRM_SUBDIR).is_dir():
                available.add(root)
        except OSError:
            continue
    by_root: dict[Path, list[tuple[Path | None, Any]]] = {}
    for row in rows:
        text = str(row["strm_path"] or "")
        location = _cleanup_location(text, root_locations) if text else ((primary, None) if primary else None)
        if location is None or location[0] not in available:
            result["unsafe_paths_count"] += 1
            result["errors"].append((text, ValueError("STRM 输出根无法核实或访问，或路径经过链接，已保留索引")))
            continue
        root, path = location
        by_root.setdefault(root, []).append((path, row))
    for root in roots:
        scoped = by_root.get(root)
        if not scoped:
            continue
        policy = refresh_policy
        if policy is not None and (not strm_root or root != primary):
            policy = replace(policy, media_root=str(root / STRM_SUBDIR))
        _remove_indexed_rows_at_root(source_key, scoped, str(root), should_stop, policy, result)
        if result["stopped"]:
            break
    return result


def _remove_indexed_rows_at_root(
    source_key: str,
    rows: list[tuple[Path | None, Any]],
    strm_root: str,
    should_stop: Callable[[], bool] | None,
    refresh_policy: StrmRefreshPolicy | None,
    result: dict,
) -> None:
    for start in range(0, len(rows), 500):
        groups: dict[Path | None, list[Any]] = {}
        for path, row in rows[start:start + 500]:
            groups.setdefault(path, []).append(row)
        removing = {(source_key, str(row["file_id"])) for owners in groups.values() for row in owners}
        retained = _retained_indexed_paths((str(path) for path in groups if path), strm_root, removing=removing)
        removed: list[Any] = []
        paths: list[str] = []
        backups: list[tuple[Path, Path | None, bool]] = []
        try:
            for path, owners in groups.items():
                if should_stop and should_stop():
                    result["stopped"] = True
                    break
                backup = None
                try:
                    if path and str(path) not in retained:
                        if (_managed_path(path, strm_root) != path
                                or (path.exists() and not path.is_file())):
                            raise _STRMOwnershipError("目标路径已变化或不是普通文件，已保留原索引")
                        backup = _copy_backup(path)
                        deleted = _delete_owned_file(path, owners, "清理失效 STRM")
                        backups.append((path, backup, deleted))
                        paths.append(str(path))
                    removed.extend(owners)
                except (OSError, RuntimeError, ValueError) as exc:
                    _discard_backup(backup)
                    result["errors"].extend((str(row["strm_path"] or ""), exc) for row in owners)
            if removed:
                strm_repo.delete_strm_index_ids(
                    source_key, [str(row["file_id"]) for row in removed],
                    refresh_policy=refresh_policy, refresh_paths=paths,
                )
        except Exception as commit_error:
            rollback_errors: list[Exception] = []
            for path, backup, deleted in backups:
                try:
                    if deleted:
                        _restore_deleted_file(path, backup, "失效 STRM")
                    else:
                        _discard_backup(backup)
                except OSError as exc:
                    # 单项恢复失败不阻断其余文件；保留此副本供人工恢复。
                    rollback_errors.append(exc)
                    logger.error("STRM 回滚失败，备份已保留 path=%s backup=%s", path, backup)
            try:
                strm_repo.upsert_strm_index_batch(source_key, [_row_snapshot(row) for row in removed])
            except Exception as exc:
                rollback_errors.append(exc)
            if rollback_errors:
                raise ExceptionGroup(
                    "STRM 清理回滚未完成，恢复失败的备份已保留", [commit_error, *rollback_errors],
                ) from commit_error
            raise
        else:
            for _path, backup, _deleted in backups:
                _discard_backup(backup)
        result["cleaned"] += sum(deleted for _path, _backup, deleted in backups)
        result["removed_ids"].extend(str(row["file_id"]) for row in removed)
        result["removed_paths"].extend(paths)
        if result["stopped"]:
            break


def cleanup_deleted_cloud_files(file_ids: set[str], *, refresh_enabled: bool) -> dict:
    """按已确认回收的对象精准收尾，复用旧路径凭据，不扫描云端来源。"""
    stats: dict = {"cleaned": 0, "metadata_cleaned": 0}
    if not file_ids:
        return stats
    if not STRM_OPERATION_LOCK.acquire():
        raise RuntimeError("STRM 写锁不可用")
    try:
        strm_root = get("STRM_ROOT", "").strip()
        stats.update(retire_deleted_strm_files(
            {"file_id": file_id} for file_id in sorted(file_ids)
        ))
        sources = list_strm_path_cleanup_sources(file_ids)
        policy = StrmRefreshPolicy(
            media_root=str(Path(strm_root).expanduser() / STRM_SUBDIR) if strm_root else "",
            enabled=refresh_enabled,
        ).with_current_targets()
        for source in sources:
            recover_pending_paths(
                source, strm_root, stats, valid_ids=set(), only_file_ids=file_ids,
                on_refresh_paths=policy,
            )
    finally:
        STRM_OPERATION_LOCK.release()
    # 只有本次产生刷新意图才唤醒消费者；关闭刷新不启动无关后处理。
    if policy.enabled and stats.get("changed_strm_paths"):
        from app.modules.strm_metadata_worker import get_strm_metadata_worker

        get_strm_metadata_worker().wake()
    return stats


def _incremental_rel_dir(rel_dir: str, rel_prefix: str = "") -> str:
    raw_parts = [
        part for part in (rel_dir or "").replace("\\", "/").split("/")
        if part not in {"", "."}
    ]
    if any(part == ".." for part in raw_parts):
        raise ValueError("STRM 精准增量目录包含非法上级路径")
    parts = [safe_path_component(part) for part in raw_parts]
    prefix = (rel_prefix or "").strip()
    if prefix:
        parts.insert(0, safe_path_component(prefix))
    return str(Path(*parts)) if parts else ""


_INCREMENTAL_PARENT_BATCH_MIN_FILES = 4
_INCREMENTAL_PARENT_BATCH_MAX_ITEMS = 5_000
_INCREMENTAL_PARENT_BATCH_MIN_ITEM_BUDGET = 400
class _RemoteFileState(Enum):
    NOT_PREFETCHED = "not_prefetched"


_REMOTE_FILE_NOT_PREFETCHED = _RemoteFileState.NOT_PREFETCHED


def _validate_incremental_remote_file(
    current: GuangYaFile | None,
    change: dict,
) -> GuangYaFile:
    """验证整理快照仍与远端对象一致。"""
    file_id = str(change.get("file_id") or "").strip()
    if not file_id:
        raise ValueError("STRM 精准增量缺少 file_id")
    if current is None or current.is_dir:
        raise RuntimeError(f"STRM 精准增量对象已不存在：{file_id}")
    expected_name = str(change.get("name") or "")
    expected_etag = str(change.get("etag") or "")
    expected_parent = str(change.get("parent_id") or "")
    expected_size = int(change.get("size") or 0)
    if expected_name and (current.name or "") != expected_name:
        raise RuntimeError(f"STRM 精准增量对象名称已变化：{file_id}")
    if expected_etag and (current.etag or "") != expected_etag:
        raise RuntimeError(f"STRM 精准增量对象版本已变化：{file_id}")
    if expected_size and (current.size or 0) != expected_size:
        raise RuntimeError(f"STRM 精准增量对象大小已变化：{file_id}")
    if expected_parent and (current.parent_id or "") != expected_parent:
        raise RuntimeError(f"STRM 精准增量对象位置已变化：{file_id}")
    return current


def _incremental_remote_file(
    client,
    change: dict,
    *,
    prefetched: GuangYaFile | None | _RemoteFileState = _REMOTE_FILE_NOT_PREFETCHED,
) -> GuangYaFile:
    """读取并验证单个远端对象；父目录快照命中时不再逐文件请求。"""
    file_id = str(change.get("file_id") or "").strip()
    if not file_id:
        raise ValueError("STRM 精准增量缺少 file_id")
    current = (
        client.file_info(file_id)
        if prefetched is _REMOTE_FILE_NOT_PREFETCHED
        else prefetched
    )
    return _validate_incremental_remote_file(current, change)


def _incremental_parent_snapshots(
    client,
    upserts: list[dict],
    stats: dict,
    *,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[dict[str, dict[str, GuangYaFile]], bool]:
    """按父目录合并远端校验，失败时保守回退逐文件 ``file_info``。

    整理完成后常会一次产生几十个同目录变更。旧实现为每个文件单独请求
    ``file_info``；目录完整快照可用一次分页读取验证同组对象。根目录和小组
    仍走原路径，避免为了少量对象读取可能很大的目录。
    """
    grouped: dict[str, list[dict]] = {}
    for change in upserts:
        parent_id = str(change.get("parent_id") or "").strip()
        if not parent_id or parent_id == "0":
            continue
        grouped.setdefault(parent_id, []).append(change)

    snapshots: dict[str, dict[str, GuangYaFile]] = {}
    for parent_id, parent_changes in grouped.items():
        if len(parent_changes) < _INCREMENTAL_PARENT_BATCH_MIN_FILES:
            continue
        if should_stop and should_stop():
            return snapshots, True
        started = time.monotonic()
        try:
            files = list(client.iter_dir(
                parent_id,
                should_stop=should_stop,
                # 小批量变化不应为读取超大目录付出几十页成本；变化越多，
                # 允许的目录预算越高，最多仍受硬上限约束。
                max_items=min(
                    _INCREMENTAL_PARENT_BATCH_MAX_ITEMS,
                    max(
                        _INCREMENTAL_PARENT_BATCH_MIN_ITEM_BUDGET,
                        len(parent_changes) * 8,
                    ),
                ),
            ))
            if should_stop and should_stop():
                return snapshots, True
            snapshots[parent_id] = {
                str(file.file_id): file
                for file in files
                if str(file.file_id or "")
            }
            stats["incremental_parent_batches"] += 1
            stats["incremental_parent_batch_files"] += len(parent_changes)
        except Exception as exc:
            # 批量快照只是优化层。目录过大、分页失败或测试替身不支持时，
            # 继续使用原有逐文件校验，不把优化层故障升级为业务失败。
            stats["incremental_parent_batch_fallbacks"] += 1
            logger.debug(
                "STRM 精准增量父目录批量校验回退 parent=%s files=%s type=%s",
                parent_id,
                len(parent_changes),
                type(exc).__name__,
            )
        finally:
            stats["incremental_parent_batch_elapsed_seconds"] = round(
                float(stats.get(
                    "incremental_parent_batch_elapsed_seconds", 0.0
                ) or 0.0)
                + time.monotonic() - started,
                3,
            )
    return snapshots, False


def _index_matches(row, file: GuangYaFile, expected: Path, strm_root: str) -> bool:
    """全量、精准增量与元数据共享同一索引快照判定。"""
    return bool(
        row
        and str(row["file_id"]) == file.file_id
        and str(row["etag"] or "") == (file.etag or "")
        and int(row["size"] or 0) == (file.size or 0)
        and _safe_indexed_path(row["strm_path"], strm_root) == expected
    )


def _metadata_state_matches(row, file: GuangYaFile, expected: Path, strm_root: str) -> bool:
    return (
        _index_matches(row, file, expected, strm_root)
        and expected.is_file()
        and (not file.size or expected.stat().st_size == file.size)
        and _fingerprint_matches(expected, _row_field(row, "content_fingerprint", ""))
    )


def _append_error_sample(stats: dict, stage: str, subject: object, exc: object) -> None:
    samples = stats.setdefault("error_samples", [])
    if not isinstance(samples, list) or len(samples) >= 3:
        return
    subject_text = str(subject or "").strip() or "未知对象"
    text = redact_sensitive_text(f"{stage} {subject_text}：{exc}")[:300]
    if text and text not in samples:
        samples.append(text)


class _BoundedProgress:
    """按阶段和 10% 桶限流，调用方可以在逐项循环中安全上报。"""

    def __init__(self, callback):
        self.callback = callback
        self._last: dict[str, int] = {}

    def emit(self, stage: str, completed: int, total: int, detail: str) -> None:
        if not self.callback:
            return
        bounded_total = max(1, (total or 0))
        bounded_completed = max(0, min((completed or 0), bounded_total))
        percent = int(bounded_completed * 100 / bounded_total)
        bucket = min(100, (percent // 10) * 10)
        if self._last.get(stage, -1) >= bucket:
            return
        self._last[stage] = bucket
        self._notify(stage, bounded_completed, bounded_total, detail)

    def scan_pages(self, pages: int, detail: str) -> None:
        # 页数包含复核或重读，不能用它计算文件完成率。
        if self.callback and pages > self._last.get("scan_pages", 0):
            self._last["scan_pages"] = pages
            self._notify("scan_pages", pages, 0, detail)

    def _notify(self, stage: str, completed: int, total: int, detail: str) -> None:
        try:
            self.callback(stage, completed, total, detail)
        except Exception as exc:
            logger.warning("STRM 进度回调失败 stage=%s type=%s", stage, type(exc).__name__)


def _failure_target_rel_path(target: Path, strm_root: str) -> str:
    try:
        resolved = target.expanduser().resolve(strict=False)
        root = Path(strm_root).expanduser().resolve(strict=False)
        target_norm = _normalized_absolute(resolved)
        root_norm = _normalized_absolute(root)
        if target_norm == root_norm:
            return "."
        sep = os.sep
        prefix = root_norm if root_norm.endswith(sep) else f"{root_norm}{sep}"
        if target_norm.startswith(prefix):
            rel = str(resolved)[len(str(root)):].lstrip("\\/")
            return Path(rel).as_posix()
        return resolved.relative_to(root).as_posix()
    except (ValueError, Exception):
        return target.name


def _record_failure(
    *, source_id: str, source_name: str, file: GuangYaFile, action: str,
    rel_dir: str, target: Path, strm_root: str, error: object,
) -> int:
    return db.record_strm_failure(
        source_id=source_id, source_name=source_name, file_id=file.file_id,
        parent_id=(file.parent_id or ""), filename=file.name, action=action,
        rel_dir=rel_dir, target_rel_path=_failure_target_rel_path(target, strm_root),
        error=error,
    )


def _flush_failure_resolutions(
    stats: dict, source_id: str,
    pending: dict[str, dict[str, tuple[GuangYaFile, str]]],
    snapshots: dict[str, dict[str, sqlite3.Row]], action: str | None = None,
    *, rel_prefix: str = "",
) -> None:
    """批量确认成功快照；未确认项用既有持久目标重验，不伪报文件生成失败。"""
    actions = (action,) if action else tuple(pending)
    for current_action in actions:
        items = pending[current_action]
        expected = {
            file_id: snapshots[current_action][file_id]
            for file_id in items if file_id in snapshots[current_action]
        }
        if not expected:
            items.clear()
            continue
        started = time.monotonic()
        remaining = expected
        reason = "失败项已更新，旧成功快照不再适用"
        try:
            updated = db.resolve_strm_failures_for_items(
                source_id, tuple(expected), current_action, expected_failures=expected,
            )
            stats["failure_resolve_batches"] = int(
                stats.get("failure_resolve_batches", 0) or 0
            ) + 1
            if updated == len(expected):
                remaining = {}
            else:
                latest = db.get_strm_failure_resolution_snapshot(source_id)[current_action]
                remaining = {file_id: row for file_id, row in expected.items() if file_id in latest}
        except Exception as exc:
            reason = f"失败账本确认失败（{type(exc).__name__}）"
            logger.warning(
                "批量更新 STRM 失败台账失败 source=%s action=%s type=%s",
                source_id, current_action, type(exc).__name__,
            )
        finally:
            if remaining:
                stats["failure_ledger_failed"] = int(stats.get("failure_ledger_failed", 0)) + 1
                changes = []
                prefix = safe_path_component(rel_prefix) if rel_prefix.strip() else ""
                for file_id in remaining:
                    file, rel_dir = items[file_id]
                    if prefix:
                        rel_dir = str(Path(rel_dir).relative_to(prefix))
                        if rel_dir == ".":
                            rel_dir = ""
                    changes.append({
                        "source_id": source_id, "kind": "video" if current_action == "generate" else "metadata",
                        "action": "upsert", "file_id": file_id, "parent_id": file.parent_id,
                        "name": file.name, "etag": file.etag, "size": file.size, "rel_dir": rel_dir,
                        "_revalidation": True,
                    })
                try:
                    strm_repo.enqueue_strm_change_targets(changes, not_before_seconds=60.0)
                except Exception as exc:
                    feedback = f"{reason}；自动重验目标登记失败，可手动重试（{type(exc).__name__}）"
                else:
                    feedback = f"{reason}；成功文件已保留，已登记自动重验目标"
                _append_error_sample(stats, "失败账本待确认", source_id, feedback)
            stats["failure_resolve_elapsed_seconds"] = round(
                float(stats.get("failure_resolve_elapsed_seconds", 0.0) or 0.0)
                + time.monotonic() - started,
                3,
            )
            items.clear()


def _resolve_retired_metadata_failures(
    stats: dict, source_id: str, absent_ids: set[str], snapshot: dict[str, sqlite3.Row],
) -> None:
    candidates = absent_ids & snapshot.keys()
    if not candidates:
        return
    try:
        db.resolve_strm_failures_for_items(
            source_id, candidates, "metadata", expected_failures=snapshot, require_retired_metadata=True,
        )
    except Exception as exc:
        stats["failure_ledger_failed"] += 1
        _append_error_sample(stats, "确认已退役元数据失败记录", source_id, exc)


def _sync_strm_incremental_impl(
    source_dir_id: str,
    changes: list[dict],
    base_url: str,
    strm_root: str,
    client: GuangYaClient,
    video_exts: Optional[set[str]] = None,
    skip_threshold_mb: int = 0,
    rel_prefix: str = "",
    metadata_exts: Optional[set[str]] = None,
    source_name: str = "",
    on_progress=None,
    should_stop: Callable[[], bool] | None = None,
    on_refresh_paths: Callable[[list[str]], object] | None = None,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict:
    """只处理整理成功的最终对象；Client 生命周期由公开入口统一管理。"""
    exts, metadata = validate_strm_extensions(video_exts, metadata_exts)
    threshold_bytes = skip_threshold_mb * 1024 * 1024
    display_source_name = (source_name or rel_prefix or source_dir_id)
    progress = _BoundedProgress(on_progress)
    stats: dict[str, Any] = {
        "total": 0, "generated": 0, "created": 0, "updated": 0,
        "skipped": 0, "failed": 0,
        "duplicates_skipped": 0,
        "metadata_total": 0, "metadata_generated": 0, "metadata_queued": 0,
        "metadata_queue_failed": 0, "metadata_queue_cancelled": 0,
        "metadata_skipped": 0, "metadata_failed": 0,
        "metadata_cleaned": 0, "cleaned": 0, "clean_skipped": False,
        "empty_dirs_cleaned": 0, "directories": 0, "scanned_files": 0,
        "scan_elapsed_seconds": 0.0, "metadata_elapsed_seconds": 0.0,
        "generate_elapsed_seconds": 0.0, "cleanup_elapsed_seconds": 0.0,
        "failure_resolve_batches": 0, "failure_resolve_elapsed_seconds": 0.0,
        "failure_ledger_failed": 0,
        "incremental_parent_batches": 0,
        "incremental_parent_batch_files": 0,
        "incremental_parent_batch_fallbacks": 0,
        "incremental_parent_batch_rechecks": 0,
        "incremental_parent_batch_elapsed_seconds": 0.0,
        "incremental_file_info_requests": 0,
        "error_samples": [], "changes": [], "omitted_count": 0,
        "changed_strm_paths": [], "changed_dirs": [], "changed_paths_omitted": 0,
        "stopped": False, "stop_stage": "", "mode": "incremental",
        "fallback_required": False, "fallback_reason": "",
    }
    pending_resolutions: dict[str, dict[str, tuple[GuangYaFile, str]]] = {"generate": {}, "metadata": {}}
    failure_snapshots = db.get_strm_failure_resolution_snapshot(source_dir_id)
    fingerprint_backfills: list[dict[str, Any]] = []

    def stop_requested(stage: str) -> bool:
        if stats["stopped"]:
            return True
        if should_stop and should_stop():
            stats["stopped"] = True
            stats["stop_stage"] = stage
            stats["clean_skipped"] = True
            return True
        return False

    normalized: dict[tuple[str, str], dict] = {}
    for raw in changes or []:
        if not isinstance(raw, dict):
            stats["fallback_required"] = True
            stats["fallback_reason"] = "整理联动包含无效 STRM 变更项"
            return stats
        if str(raw.get("source_id") or "") != source_dir_id:
            stats["fallback_required"] = True
            stats["fallback_reason"] = "整理联动 STRM 来源与配置不一致"
            return stats
        kind = str(raw.get("kind") or "video").lower()
        action = str(raw.get("action") or "upsert").lower()
        file_id = str(raw.get("file_id") or "").strip()
        if kind not in {"video", "metadata"} or action not in {"upsert", "remove"} or not file_id:
            stats["fallback_required"] = True
            stats["fallback_reason"] = "整理联动 STRM 变更字段不完整"
            return stats
        normalized[(kind, file_id)] = {**raw, "file_id": file_id, "kind": kind, "action": action}

    video_key = f"guangya:{source_dir_id}"
    metadata_key = f"guangya-meta:{source_dir_id}"
    video_by_id: dict[str, Any] = {}
    video_by_path: dict[str, dict[str, Any]] = {}
    upserts = [item for item in normalized.values() if item["action"] == "upsert"]
    removed_video_ids = {file_id for (kind, file_id), item in normalized.items()
                         if kind == "video" and item["action"] == "remove"}
    removed_metadata_ids = {file_id for (kind, file_id), item in normalized.items()
                            if kind == "metadata" and item["action"] == "remove"}
    changed_video_ids = {file_id for kind, file_id in normalized if kind == "video"}
    if changed_video_ids:
        try:
            _recover_video_takeovers(video_key, strm_root, only_file_ids=changed_video_ids, should_stop=should_stop)
        except _STRMStopped:
            stop_requested("recovery-takeover")
            return stats
        except Exception as exc:
            stats["fallback_required"] = True
            stats["fallback_reason"] = f"STRM 接管恢复失败：{redact_sensitive_text(str(exc))}"
            _append_error_sample(stats, "恢复 STRM 接管", source_dir_id, exc)
            return stats
    previous_videos = {
        row["file_id"]: row for row in strm_repo.list_strm_index(video_key, only_file_ids=changed_video_ids)
    } if changed_video_ids else {}
    changed_metadata_ids = {file_id for kind, file_id in normalized if kind == "metadata"}
    previous_metadata = {
        row["file_id"]: row for row in strm_repo.list_strm_index(metadata_key, only_file_ids=changed_metadata_ids)
    } if changed_metadata_ids and metadata else {}
    departed_metadata_ids = set(removed_metadata_ids)
    root = Path(strm_root).expanduser().resolve()
    media_root = str(root / STRM_SUBDIR)
    total_work = len(normalized)
    completed = 0
    generate_started = time.monotonic()
    progress.emit("generate", 0, total_work, "精准更新 STRM")
    parent_snapshots, prefetch_stopped = _incremental_parent_snapshots(
        client,
        upserts,
        stats,
        should_stop=should_stop,
    )
    if prefetch_stopped:
        stats["stopped"] = True
        stats["stop_stage"] = "incremental-prefetch"
        stats["clean_skipped"] = True
        stats["generate_elapsed_seconds"] = round(
            time.monotonic() - generate_started, 3
        )
        return stats

    remote_files: dict[str, GuangYaFile | None] = {}
    video_upserts = {change["file_id"]: change for change in upserts if change["kind"] == "video"}
    updates_by_parent: dict[str, set[str]] = {}
    for file_id, change in video_upserts.items():
        updates_by_parent.setdefault(str(change.get("parent_id") or "").strip(), set()).add(file_id)
    videos_by_parent: dict[str, _VideoStems] = {}
    metadata_by_directory: dict[tuple[str, str], dict[str, tuple[GuangYaFile, str, int]]] = {}
    video_replacements: dict[tuple[str, str], dict[str, tuple[GuangYaFile, str, int]]] = {}
    synced_upserts: set[str] = set()
    checked_companions: set[tuple[str, str]] = set()
    processed_metadata_paths: set[Path] = set()
    metadata_plan: dict[str, tuple[GuangYaFile, str, int]] = {}
    affected_companions: dict[tuple[str, str], set[str]] = {}
    tracks_companions = bool(metadata & (_SUBTITLE_EXTENSIONS | {"nfo"}))

    def track_shortened_companions(parent: str, rel_dir: str, video_name: str) -> None:
        if tracks_companions:
            stem = _visible_video_stem(video_name)
            if _strm_stem(stem) != stem:
                affected_companions.setdefault((parent, rel_dir), set()).add(stem.casefold())

    def lookup_competitor(owner_id: str) -> GuangYaFile | None:
        if owner_id not in remote_files:
            stats["incremental_file_info_requests"] += 1
            remote_files[owner_id] = client.file_info(owner_id)
        return remote_files[owner_id]

    def read_upsert(change: dict) -> GuangYaFile:
        file_id = change["file_id"]
        parent_id = str(change.get("parent_id") or "").strip()
        if file_id in remote_files:
            file = _validate_incremental_remote_file(remote_files[file_id], change)
        elif parent_id in parent_snapshots:
            try:
                file = _incremental_remote_file(client, change, prefetched=parent_snapshots[parent_id].get(file_id))
            except RuntimeError:
                # 目录分页可能短暂落后，详情仍须吻合本次整理的快照。
                stats["incremental_parent_batch_rechecks"] += 1
                file = _validate_incremental_remote_file(lookup_competitor(file_id), change)
        else:
            file = _validate_incremental_remote_file(lookup_competitor(file_id), change)
        remote_files[file_id] = file
        _observe_playgy_version(file, previous_videos.get(file_id))
        return file

    def directory_videos(parent: str) -> _VideoStems:
        if parent not in videos_by_parent:
            siblings = _incremental_parent_files(client, parent, parent_snapshots, should_stop)
            candidates = {file_id: file for file_id, file in siblings.items()
                          if file_id not in video_upserts and file_id not in removed_video_ids}
            # 目录快照可能仍含已移走的视频，或尚未列出新视频。只核实两侧涉及的更新及未知父目录项。
            affected = siblings.keys() & video_upserts.keys()
            affected.update(updates_by_parent.get(parent, ()), updates_by_parent.get("", ()))
            for file_id in sorted(affected):
                file = read_upsert(video_upserts[file_id])
                if (file.parent_id or "0") == parent:
                    candidates[file_id] = file
            videos_by_parent[parent] = _videos_by_stem(candidates.values(), exts, threshold_bytes)
        return videos_by_parent[parent]

    def replacement_video(parent: str, rel_dir: str, target: Path) -> GuangYaFile | None:
        key = (parent, rel_dir)
        if key not in video_replacements:
            winners: dict[str, tuple[GuangYaFile, str, int]] = {}
            for file in directory_videos(parent).exact.values():
                _record_candidate(winners, _strm_target(file, rel_dir, strm_root), (file, rel_dir))
            video_replacements[key] = winners
        winner = video_replacements[key].get(str(target))
        return winner[0] if winner is not None else None

    def load_video_rows(file_id: str, expected: Path) -> None:
        # 仅装载本项及目标冲突；保留本批已核验但尚未补写的指纹，
        # 后续互相迁移/覆盖不能用数据库中的旧快照替换它。
        for row in strm_repo.list_strm_installation_rows(video_key, file_id, _index_path_aliases(expected, strm_root)):
            owner_id = str(row["file_id"])
            if owner_id and owner_id not in video_by_id:
                video_by_id[owner_id] = row
                owner_path = _safe_indexed_path(row["strm_path"], strm_root)
                if owner_path is not None:
                    video_by_path.setdefault(str(owner_path), {})[owner_id] = row

    def sync_video(file: GuangYaFile, rel_dir: str, *, departed_file_id: str = "") -> bool:
        requested = file
        expected = _strm_target(file, rel_dir, strm_root)
        load_video_rows(file.file_id, expected)
        replacement: GuangYaFile | None = file
        departures = {departed_file_id} if departed_file_id else set()
        owner_downgraded = False
        if not departed_file_id:
            parent = file.parent_id or "0"
            directory_corrections: dict[str, GuangYaFile | None] = {}
            for owner_id, row in video_by_path.get(str(expected), {}).items():
                if owner_id in removed_video_ids:
                    departures.add(owner_id)
                    continue
                change = video_upserts.get(owner_id)
                owner = file if owner_id == file.file_id else (
                    read_upsert(change) if change else lookup_competitor(owner_id)
                )
                if owner is not None and not owner.is_dir:
                    _observe_playgy_version(owner, row)
                owner_dir = (
                    _incremental_rel_dir(str(change["rel_dir"] or ""), rel_prefix)
                    if change and "rel_dir" in change else rel_dir
                )
                same_parent = owner is not None and (owner.parent_id or "0") == parent
                if owner is None or not _video_fits_target(owner, owner_dir, expected, strm_root, exts, threshold_bytes):
                    departures.add(owner_id)
                elif not same_parent:
                    raise RuntimeError("STRM 目标竞争对象位置已变化，需要完整校准")
                elif owner.size < int(row["size"] or 0):
                    owner_downgraded = True
                else:
                    continue
                if not change:
                    directory_corrections[owner_id] = owner if same_parent else None
            if departures or owner_downgraded:
                if directory_corrections:
                    siblings = _incremental_parent_files(client, parent, parent_snapshots, should_stop)
                    for owner_id, owner in directory_corrections.items():
                        if owner is None:
                            siblings.pop(owner_id, None)
                        else:
                            siblings[owner_id] = owner
                    videos_by_parent.pop(parent, None)
                    video_replacements.pop((parent, rel_dir), None)
                replacement = replacement_video(parent, rel_dir, expected)
                if replacement and replacement.file_id != file.file_id and replacement.file_id not in video_upserts:
                    file = _validate_incremental_remote_file(lookup_competitor(replacement.file_id), vars(replacement))
                    replacement = file
                    load_video_rows(file.file_id, expected)
                    stats["total"] += 1
        file_id = file.file_id
        if replacement != file or not _video_candidate_wins(
            file, rel_dir, expected, strm_root, video_by_path,
            lookup_file=lookup_competitor, video_exts=exts,
            threshold_bytes=threshold_bytes,
            removed_ids=removed_video_ids | departures if departures else removed_video_ids,
        ):
            stats["duplicates_skipped"] += 1
            stats["skipped"] += 1
            pending_resolutions["generate"][requested.file_id] = (requested, rel_dir)
            return False
        current = video_by_id.get(file_id)
        expected_url = build_play_url(
            base_url, file.file_id, file.etag, file.size, file.name
        )
        content_matches, content_fingerprint = _read_strm_state(
            expected, expected_url
        )
        is_current = _index_matches(current, file, expected, strm_root) and content_matches
        if is_current:
            if str(_row_field(current, "content_fingerprint", "") or "") != content_fingerprint:
                fingerprint_backfills.append({
                    "file_id": file.file_id,
                    "etag": file.etag,
                    "size": file.size,
                    "filename": file.name,
                    "strm_path": str(expected),
                    "content_fingerprint": content_fingerprint,
                })
                _update_video_index_snapshot(
                    video_by_id, video_by_path, file, expected,
                    content_fingerprint, strm_root=strm_root,
                )
            stats["skipped"] += 1
        else:
            is_update = _video_generation_is_update(
                file.file_id, expected, video_by_id
            )
            cleaned, installed_fingerprint = _install_video_candidate(
                file, rel_dir, expected, base_url, strm_root, video_key,
                video_by_id, video_by_path, refresh_policy=refresh_policy,
            )
            stats["cleaned"] += cleaned
            if cleaned and current:
                _track_change(stats, "removed", current["strm_path"], strm_root, on_refresh_paths=on_refresh_paths)
            _update_video_index_snapshot(
                video_by_id, video_by_path, file, expected,
                installed_fingerprint, strm_root=strm_root,
            )
            stats["generated"] += 1
            stats["updated" if is_update else "created"] += 1
            _track_change(stats, "generated", expected, strm_root, on_refresh_paths=on_refresh_paths)
        pending_resolutions["generate"][file_id] = (file, rel_dir)
        if requested.file_id != file_id:
            stats["duplicates_skipped"] += 1
            stats["skipped"] += 1
            pending_resolutions["generate"][requested.file_id] = (requested, rel_dir)
            return False
        return True

    def old_source_path(change: dict, previous, label: str) -> tuple[Path, str, list[str]]:
        old_path = _safe_indexed_path(previous["strm_path"], strm_root)
        if old_path is None or not old_path.is_relative_to(root / STRM_SUBDIR) or not previous["filename"]:
            raise RuntimeError(f"无法核对旧 {label} 的云端目录，需要完整校准")
        prefix = _safe_rel_parts(_incremental_rel_dir("", rel_prefix))
        hint = _incremental_rel_dir(str(change.get("rel_dir") or ""), rel_prefix)
        if "rel_dir" in change and _target_path(strm_root, hint, old_path.name).parent == old_path.parent:
            return old_path, hint, _safe_rel_parts(hint)[len(prefix):]
        indexed = old_path.parent.relative_to(root / STRM_SUBDIR).parts
        if list(indexed[:len(prefix)]) != prefix or any(part.startswith("~path-") for part in indexed):
            raise RuntimeError(f"旧 {label} 路径无法还原到源目录，需要完整校准")
        return old_path, "/".join(indexed), list(indexed[len(prefix):])

    def find_source_parent(parts: list[str], label: str) -> str | None:
        parent = source_dir_id
        for part in parts:
            folders = [
                folder for folder in _incremental_parent_files(client, parent, parent_snapshots, should_stop).values()
                if folder.is_dir and source_directory_component(folder.name) == part
            ]
            if len(folders) > 1:
                raise RuntimeError(f"旧 {label} 目录匹配多个云端位置，需要完整校准")
            if not folders:
                return None
            parent = folders[0].file_id
        return parent

    def promote_video(change: dict, previous, *, moving_to: Path | None = None) -> None:
        _, rel_dir, parts = old_source_path(change, previous, "STRM")
        departed = GuangYaFile(previous["file_id"], previous["filename"], False)
        target = _strm_target(departed, rel_dir, strm_root)
        if target == moving_to:
            return  # 旧文件名规则迁移仍指向同一个逻辑目标。
        parent = find_source_parent(parts, "STRM")
        if parent is None:
            return
        track_shortened_companions(parent, rel_dir, departed.name)
        file = replacement_video(parent, rel_dir, target)
        if file is None or file.file_id in synced_upserts:
            return
        if file.file_id == departed.file_id:
            raise RuntimeError("旧 STRM 目录仍列出已迁移视频，需要完整校准")
        active_change = video_upserts.get(file.file_id)
        if active_change:
            if _incremental_rel_dir(str(active_change.get("rel_dir") or ""), rel_prefix) != rel_dir:
                raise RuntimeError("旧 STRM 的备用视频也已迁移，需要完整校准")
            active_previous = previous_videos.get(file.file_id)
            if moving_to is not None and active_previous and _safe_indexed_path(active_previous["strm_path"], strm_root) != target:
                return  # 另一项也有旧路径，沿本轮各自已经核对的迁移顺序处理。
        verified = lookup_competitor(file.file_id)
        file = _validate_incremental_remote_file(verified, vars(file))
        if active_change:
            _validate_incremental_remote_file(file, active_change)
        stats["total"] += 1
        if sync_video(file, rel_dir, departed_file_id=departed.file_id):
            normalized.setdefault(("video", file.file_id), {"action": "upsert"})
            if active_change:
                synced_upserts.add(file.file_id)

    def metadata_winners(parent_id: str, rel_dir: str) -> dict[str, tuple[GuangYaFile, str, int]]:
        key = (parent_id, rel_dir)
        if key not in metadata_by_directory:
            siblings = _incremental_parent_files(client, parent_id, parent_snapshots, should_stop)
            metadata_by_directory[key] = _directory_metadata_winners(
                siblings.values(), rel_dir, strm_root, directory_videos(parent_id), metadata, exclude=removed_metadata_ids,
            )
        return metadata_by_directory[key]

    def queue_metadata(file: GuangYaFile, rel_dir: str, expected: Path, *, competing: bool) -> None:
        stats["metadata_total"] += 1
        _require_output_path(expected, strm_root)
        if expected in processed_metadata_paths:
            stats["metadata_skipped"] += 1
            return
        file_id = file.file_id
        if competing:
            file = _validate_incremental_remote_file(lookup_competitor(file_id), vars(file))
        job = _metadata_queue_payload(
            file, rel_dir, strm_root, target=expected,
            source_id=source_dir_id, source_name=display_source_name,
            force=True, refresh_policy=refresh_policy,
        )
        owners = strm_repo.list_strm_installation_rows(metadata_key, file_id, _index_path_aliases(expected, strm_root))
        excluded_ids = removed_metadata_ids | {file_id}
        other_ids = strm_repo.unsettled_strm_metadata_file_ids(
            source_dir_id, job["target_rel_path"], excluded_ids, media_root=media_root,
        ) | ({str(row["file_id"]) for row in owners} - excluded_ids)
        if other_ids and _metadata_has_better_candidate(
            file, rel_dir, {"id": source_dir_id, "rel_prefix": rel_prefix}, expected, strm_root,
            client=client, video_exts=exts, metadata_exts=metadata, threshold_bytes=threshold_bytes,
            videos_by_parent=videos_by_parent, parent_snapshots=parent_snapshots,
            metadata_by_directory=metadata_by_directory, other_ids=other_ids, should_stop=should_stop,
        ):
            raise RuntimeError("同一元数据路径存在更优文件，需要完整校准")
        current = next((row for row in owners if str(row["file_id"]) == file_id), None)
        if current and _metadata_state_matches(current, file, expected, strm_root):
            stats["metadata_skipped"] += 1
            pending_resolutions["metadata"][file_id] = (file, rel_dir)
            stats["metadata_queue_cancelled"] += strm_repo.cancel_obsolete_strm_metadata_jobs(
                source_dir_id, [(job, str(expected))],
            )
        else:
            queued = strm_repo.enqueue_strm_metadata_jobs([job], replace_competitors=True)
            if (queued.get("failed", 0) or 0):
                stats["metadata_queue_failed"] += 1
                raise RuntimeError("胜出的元数据替换任务未能入队")
            stats["metadata_queued"] += 1
            stats["metadata_queue_cancelled"] += queued.get("cancelled", 0)
        processed_metadata_paths.add(expected)

    def sync_metadata(file: GuangYaFile, rel_dir: str, expected: Path, *, competing: bool) -> None:
        _, video = _metadata_target_for_change(
            file, rel_dir, strm_root, client=client, video_exts=exts, threshold_bytes=threshold_bytes,
            videos_by_parent=videos_by_parent, parent_snapshots=parent_snapshots, should_stop=should_stop,
        )
        if video is not None:
            parent_id = file.parent_id or "0"
            video_path = _strm_target(video, rel_dir, strm_root)
            owners = strm_repo.list_strm_index(video_key, only_file_ids={video.file_id})
            if not owners:
                raise RuntimeError("伴随文件对应的视频尚无可核对的 STRM，请先同步视频")
            original = _safe_indexed_path(owners[0]["strm_path"], strm_root)
            if original != video_path:
                # 只新增字幕时也可能需要迁移长名视频和已入库的同组元数据。
                video = _validate_incremental_remote_file(lookup_competitor(video.file_id), vars(video))
                stats["total"] += 1
                if not sync_video(video, rel_dir):
                    raise RuntimeError("伴随文件对应的 STRM 目标已由其它视频占用")
            else:
                pointer = build_play_url(base_url, video.file_id, video.etag, video.size, video.name)
                if not _read_strm_state(video_path, pointer)[0]:
                    raise RuntimeError("伴随文件对应的 STRM 已变化，请先同步视频")
            normalized.setdefault(("video", video.file_id), {"action": "upsert"})
            family = (parent_id, video.file_id)
            if family not in checked_companions:
                # 在视频落盘后中断也要继续检查旧伴随文件的索引路径。
                checked_companions.add(family)
                siblings = videos_by_parent[parent_id]
                old_sidecars = {}
                for sibling in parent_snapshots[parent_id].values():
                    if (sibling.is_dir or sibling.file_id == file.file_id
                            or ("metadata", sibling.file_id) in normalized
                            or sibling.name.rpartition(".")[2].lower() not in metadata):
                        continue
                    basename, owner = _metadata_basename(sibling, siblings)
                    if owner and owner.file_id == video.file_id:
                        old_sidecars[sibling.file_id] = basename
                for row in strm_repo.list_strm_index(metadata_key, only_file_ids=set(old_sidecars)):
                    placement = _target_path(strm_root, rel_dir, old_sidecars[str(row["file_id"])])
                    if str(placement) not in metadata_plan and _safe_indexed_path(row["strm_path"], strm_root) != placement:
                        winner, _, duplicates = metadata_winners(parent_id, rel_dir)[str(placement)]
                        queue_metadata(winner, rel_dir, placement, competing=bool(duplicates))
        queue_metadata(file, rel_dir, expected, competing=competing)

    for change in sorted(upserts, key=lambda item: item["kind"] != "video"):
        if stats["fallback_required"]:
            break
        if stop_requested("incremental"):
            _flush_failure_resolutions(stats, source_dir_id, pending_resolutions, failure_snapshots, rel_prefix=rel_prefix)
            stats["generate_elapsed_seconds"] = round(
                time.monotonic() - generate_started, 3
            )
            return stats
        kind = change["kind"]
        file_id = str(change["file_id"])
        if kind == "video" and file_id in synced_upserts:
            completed += 1
            progress.emit("generate", completed, total_work, "精准更新 STRM")
            continue
        try:
            file = read_upsert(change)
            rel_dir = _incremental_rel_dir(
                str(change.get("rel_dir") or ""), rel_prefix
            )
            ext = file.name.rsplit(".", 1)[-1].lower() if "." in file.name else ""
            if kind == "video":
                stats["total"] += 1
                if ext not in exts:
                    raise RuntimeError("精准增量对象不属于已配置视频类型")
                previous = previous_videos.get(file_id)
                if 0 < file.size < threshold_bytes:
                    stats["skipped"] += 1
                    change["action"] = "remove"
                    # 单文件详情已证实不再合格，目录列表可能仍有旧大小。
                    removed_video_ids.add(file_id)
                    continue
                target = _strm_target(file, rel_dir, strm_root)
                # 普通精确更新仍逐文件核对。缩名视频重跑也要恢复中断的伴随文件迁移。
                track_shortened_companions(file.parent_id or "0", rel_dir, file.name)
                if previous and _safe_indexed_path(previous["strm_path"], strm_root) != target:
                    # 备用项先按原路径所有权安装；不可核对时保留原入口待完整校准。
                    promote_video(change, previous, moving_to=target)
                if not sync_video(file, rel_dir):
                    # 同目标的旧索引或重命名前路径仍需按受管文件规则退役。
                    change["action"] = "remove"
                    continue
                synced_upserts.add(file_id)
            else:
                if ext not in metadata:
                    raise RuntimeError("精准增量对象不属于已配置伴随文件类型")
                parent_id = file.parent_id or "0"
                siblings = _incremental_parent_files(client, parent_id, parent_snapshots, should_stop)
                _validate_incremental_remote_file(siblings.get(file_id), vars(file))
                winners = metadata_winners(parent_id, rel_dir)
                expected = _metadata_target(file, rel_dir, strm_root, video_stems=videos_by_parent[parent_id])
                file, _, duplicates = winners[str(expected)]
                previous = previous_metadata.get(file_id)
                if previous and _safe_indexed_path(previous["strm_path"], strm_root) != expected:
                    departed_metadata_ids.add(file_id)
                    if file.file_id != file_id:
                        # 迁移项在新路径落选，原索引须走同一条撤销和接管链路。
                        change["action"] = "remove"
                if str(expected) in metadata_plan:
                    _record_candidate(metadata_plan, expected, (file, rel_dir))
                else:
                    metadata_plan[str(expected)] = (file, rel_dir, duplicates)
        except _STRMStopped:
            stop_requested("incremental")
            break
        except Exception as exc:
            label = str(change.get("name") or file_id)
            logger.warning("STRM 精准增量失败 %s: %s", label, exc)
            key = "metadata_failed" if kind == "metadata" else "failed"
            stats[key] += 1
            stats["fallback_required"] = True
            stats["fallback_reason"] = f"{label}: {redact_sensitive_text(str(exc))}"
            _append_error_sample(stats, "精准增量", label, exc)
            break
        completed += 1
        progress.emit("generate", completed, total_work, "精准更新 STRM")

    # 核对完同批的视频更新后，再为即将退役的入口寻找接管片源。
    for file_id, previous in previous_videos.items():
        if stats["fallback_required"] or stats["stopped"]:
            break
        if file_id not in removed_video_ids:
            continue
        if stop_requested("incremental"):
            break
        try:
            promote_video(normalized[("video", file_id)], previous)
        except _STRMStopped:
            stop_requested("incremental")
            break
        except Exception as exc:
            stats["failed"] += 1
            stats["fallback_required"] = True
            stats["fallback_reason"] = f"核对旧 STRM {file_id} 失败：{redact_sensitive_text(str(exc))}"
            _append_error_sample(stats, "核对旧 STRM", file_id, exc)
            break

    metadata_replacements: dict[str, tuple[GuangYaFile, str, int]] = {}
    for file_id, previous in previous_metadata.items():
        if stats["fallback_required"] or stop_requested("incremental"):
            break
        if file_id not in departed_metadata_ids:
            continue
        try:
            change = normalized[("metadata", file_id)]
            # 使用原索引定位改名、移动或移出前仍需补位的路径。
            old_path, rel_dir, parts = old_source_path(change, previous, "元数据")
            parent = find_source_parent(parts, "元数据")
            if parent is None:
                raise RuntimeError("无法找到旧元数据的云端目录，需要完整校准")
            target = str(old_path)
            replacement = metadata_winners(parent, rel_dir).get(target)
            if replacement is not None:
                file, _, _ = replacement
                if file.file_id == file_id:
                    raise RuntimeError("旧元数据目录仍列出已迁移文件，需要完整校准")
                # 接管也要核对现存赢家，并撤销已排队的同路径竞争项。
                metadata_plan.pop(target, None)
                metadata_replacements[target] = (file, rel_dir, max(1, replacement[2]))
        except _STRMStopped:
            stop_requested("incremental")
            break
        except Exception as exc:
            stats["metadata_failed"] += 1
            stats["fallback_required"] = True
            stats["fallback_reason"] = f"核对旧元数据 {file_id} 失败：{redact_sensitive_text(str(exc))}"
            _append_error_sample(stats, "核对旧元数据", file_id, exc)
            break

    # 视频变化也会改写现有伴随文件的归属，即使没有收到伴随文件自己的事件。
    for (parent, rel_dir), stems in affected_companions.items():
        if stats["fallback_required"] or stop_requested("incremental"):
            break
        try:
            for target, candidate in metadata_winners(parent, rel_dir).items():
                name = _jellyfin_visible_name(candidate[0].name)
                if any(prefix.casefold() in stems for prefix in _companion_prefixes(name)):
                    if target not in metadata_replacements:
                        metadata_plan.setdefault(target, candidate)
        except _STRMStopped:
            stop_requested("incremental")
            break
        except Exception as exc:
            stats["metadata_failed"] += 1
            stats["fallback_required"] = True
            stats["fallback_reason"] = f"核对视频伴随文件失败：{redact_sensitive_text(str(exc))}"
            _append_error_sample(stats, "核对视频伴随文件", rel_dir or "根目录", exc)
            break

    if not stats["fallback_required"] and not stats["stopped"]:
        # 先持久化旧路径接管任务，避免后续入队失败时迁移已落盘、旧路径却无任务。
        for target, (file, rel_dir, duplicates) in (metadata_replacements | metadata_plan).items():
            if stop_requested("incremental"):
                break
            try:
                sync_metadata(file, rel_dir, Path(target), competing=bool(duplicates))
            except _STRMStopped:
                stop_requested("incremental")
                break
            except Exception as exc:
                stats["metadata_failed"] += 1
                stats["fallback_required"] = True
                stats["fallback_reason"] = f"{file.name}: {redact_sensitive_text(str(exc))}"
                _append_error_sample(stats, "精准增量", file.name, exc)
                break

    if not stats["fallback_required"] and not stats["stopped"]:
        for change in tuple(item for item in normalized.values() if item["action"] == "remove"):
            if stop_requested("incremental-cleanup"):
                break
            kind = change["kind"]
            file_id = str(change["file_id"])
            try:
                source_key = metadata_key if kind == "metadata" else video_key
                if kind == "metadata":
                    strm_repo.cancel_strm_metadata_job(
                        source_dir_id, file_id,
                        reason="精准增量确认元数据不再占用原路径",
                    )
                rows = strm_repo.list_strm_index(source_key, only_file_ids={file_id})
                if kind == "metadata" and rows:
                    old_path = _safe_indexed_path(rows[0]["strm_path"], strm_root)
                    if old_path is not None and strm_repo.unsettled_strm_metadata_file_ids(
                        source_dir_id, str(old_path.relative_to(root)), removed_metadata_ids, media_root=media_root,
                    ):
                        rows = []
                cleanup = _remove_indexed_rows(source_key, rows,
                    strm_root, refresh_policy=refresh_policy)
                if cleanup["errors"]:
                    raise cleanup["errors"][0][1]
                if kind == "metadata":
                    stats["metadata_cleaned"] += cleanup["cleaned"]
                else:
                    stats["cleaned"] += cleanup["cleaned"]
                for removed_path in cleanup["removed_paths"]:
                    _track_change(stats, "removed", removed_path, strm_root, on_refresh_paths=on_refresh_paths)
            except _STRMStopped:
                stop_requested("incremental-cleanup")
                break
            except Exception as exc:
                logger.warning("STRM 精准清理失败 file=%s: %s", file_id, exc)
                stats["fallback_required"] = True
                stats["fallback_reason"] = f"清理 {file_id} 失败：{redact_sensitive_text(str(exc))}"
                _append_error_sample(stats, "精准清理", file_id, exc)
                break
            completed += 1
            progress.emit("generate", completed, total_work, "精准更新 STRM")

    _flush_failure_resolutions(stats, source_dir_id, pending_resolutions, failure_snapshots, rel_prefix=rel_prefix)
    _flush_fingerprint_backfills(video_key, fingerprint_backfills, video_by_id)

    if not stats["fallback_required"] and not stats["stopped"] and not stats["failed"]:
        for kind, namespace in (("video", video_key), ("metadata", metadata_key)):
            scoped = {file_id for change_kind, file_id in normalized if change_kind == kind}
            if scoped:
                active_ids = {file_id for file_id in scoped if normalized[(kind, file_id)]["action"] == "upsert"}
                recover_pending_paths(
                    namespace, strm_root, stats, valid_ids=active_ids, only_file_ids=scoped,
                    should_stop=should_stop, on_refresh_paths=on_refresh_paths,
                )
        if not stats["stopped"]:
            _resolve_retired_metadata_failures(
                stats, source_dir_id, removed_metadata_ids, failure_snapshots["metadata"],
            )
    stats["generate_elapsed_seconds"] = round(
        time.monotonic() - generate_started, 3
    )
    progress.emit("complete", 1, 1, "精准同步完成")
    logger.info(
        "STRM 精准同步完成 dir=%s 视频=%s 生成=%s 元数据=%s 回退=%s "
        "目录批次=%s 批量文件=%s 单项复核=%s",
        source_dir_id, stats["total"], stats["generated"],
        stats["metadata_generated"], stats["fallback_required"],
        stats["incremental_parent_batches"],
        stats["incremental_parent_batch_files"],
        stats["incremental_file_info_requests"],
    )
    return stats


def sync_strm_incremental(
    source_dir_id: str,
    changes: list[dict],
    base_url: str,
    strm_root: str,
    client: Optional[GuangYaClient] = None,
    video_exts: Optional[set[str]] = None,
    skip_threshold_mb: int = 0,
    rel_prefix: str = "",
    metadata_exts: Optional[set[str]] = None,
    source_name: str = "",
    on_progress=None,
    should_stop: Callable[[], bool] | None = None,
    on_refresh_paths: Callable[[list[str]], object] | None = None,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict:
    """执行可信变化的精准同步，并释放本函数创建的光鸭连接池。"""
    with _guangya_client_scope(client) as runtime_client:
        return _sync_strm_incremental_impl(
            source_dir_id=source_dir_id,
            changes=changes,
            base_url=base_url,
            strm_root=strm_root,
            client=runtime_client,
            video_exts=video_exts,
            skip_threshold_mb=skip_threshold_mb,
            rel_prefix=rel_prefix,
            metadata_exts=metadata_exts,
            source_name=source_name,
            on_progress=on_progress,
            should_stop=should_stop,
            on_refresh_paths=on_refresh_paths,
            refresh_policy=refresh_policy,
        )


def _source_snapshot_directories(
    snapshot: dict[str, GuangYaFile],
    source_id: str,
    observed: dict[str, tuple[int, str]],
) -> dict[str, list[GuangYaFile]]:
    """在目录投影之外，另核实 STRM 历史对象是否确已移出来源。"""
    directories = snapshot_directories(snapshot, source_id, observed)
    # 来源内历史项追溯到来源根即可；来源外对象须账号根可达才能退役。
    # 断链/非目录父节点/循环不能作为删除证据，无关孤儿不拖垮全部同步。
    resolved = {"0", source_id}
    for namespace in (f"guangya:{source_id}", f"guangya-meta:{source_id}"):
        for row in strm_repo.list_strm_index(namespace):
            file_id = str(row["file_id"])
            if file_id not in snapshot:
                continue
            chain: set[str] = set()
            current = snapshot[file_id].parent_id
            while current not in resolved:
                node = snapshot.get(current)
                if current in chain or node is None or not node.is_dir:
                    raise RuntimeError("光鸭全量快照中的历史对象归属不完整，已阻止清理")
                chain.add(current)
                current = node.parent_id
            resolved.update(chain)
    return directories


def _rebase_strm_candidates(
    candidates: dict[str, tuple[GuangYaFile, str, int]],
    preferred: str, strm_root: str,
    should_stop: Callable[[], bool] | None,
) -> dict[str, tuple[GuangYaFile, str, int]]:
    """复用正常生成的路径规则；新前缀可能改变超长路径的折叠结果。"""
    rebased = {}
    for path, (file, rel_dir, duplicates) in candidates.items():
        if should_stop and should_stop():
            raise ValueError("STRM 目录核对已取消")
        target_dir = str(Path(preferred, *Path(rel_dir).parts[1:]))
        target = str(_target_path(strm_root, target_dir, Path(path).name))
        if target in rebased or duplicates:
            raise ValueError("云端文件映射到同一目标，无法唯一确认目录")
        rebased[target] = (file, target_dir, duplicates)
    return rebased


def _sync_strm_impl(
    source_dir_id: str,
    base_url: str,
    strm_root: str,
    client: GuangYaClient,
    video_exts: Optional[set[str]] = None,
    skip_threshold_mb: int = 0,
    rel_prefix: str = "",
    metadata_exts: Optional[set[str]] = None,
    clean_invalid: bool = True,
    clean_empty_dirs: bool = True,
    deferred_cleanup_actions: list[Callable[[], None]] | None = None,
    scan_workers: int | None = None,
    verify_workers: int | None = None,
    source_name: str = "",
    on_progress=None,
    should_stop: Callable[[], bool] | None = None,
    on_refresh_paths: Callable[[list[str]], object] | None = None,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict:
    """递归扫描光鸭目录，为视频生成 STRM；Client 由公开入口持有。"""
    exts, metadata = validate_strm_extensions(video_exts, metadata_exts)
    threshold_bytes = skip_threshold_mb * 1024 * 1024
    scan_worker_count = max(
        1,
        min(
            (scan_workers or get_int("STRM_SCAN_WORKERS", DEFAULT_SCAN_WORKERS)),
            MAX_SCAN_WORKERS,
        ),
    )
    verify_worker_count = max(
        1,
        min(
            (
                verify_workers
                or get_int("STRM_VERIFY_WORKERS", DEFAULT_VERIFY_WORKERS)
            ),
            MAX_VERIFY_WORKERS,
        ),
    )
    max_directories, max_entries, max_candidates, scan_deadline_seconds = _scan_limits()

    stats: dict[str, Any] = {
        "total": 0, "generated": 0, "created": 0, "updated": 0,
        "skipped": 0, "failed": 0,
        "duplicates_skipped": 0,
        "metadata_total": 0, "metadata_generated": 0, "metadata_queued": 0,
        "metadata_queue_failed": 0, "metadata_queue_cancelled": 0,
        "metadata_skipped": 0, "metadata_failed": 0, "metadata_cleaned": 0,
        "cleaned": 0, "clean_skipped": False, "empty_dirs_cleaned": 0,
        "directories": 0, "scan_entries": 0, "scanned_files": 0,
        "scan_elapsed_seconds": 0.0,
        "directory_requests": 0, "scan_pages": 0, "read_retries": 0,
        "rate_limit_retries": 0, "read_failures": 0,
        "read_wait_seconds": 0.0, "read_wait_max_seconds": 0.0,
        "read_wait_count": 0,
        "request_p50_ms": 0.0, "request_p95_ms": 0.0,
        "request_p99_ms": 0.0,
        "scan_workers_configured": scan_worker_count,
        "scan_workers_peak": 0, "scan_queue_peak": 0,
        "scan_bulk_used": False,
        "verify_workers_configured": verify_worker_count,
        "verified_candidates": 0, "verify_prefiltered": 0,
        "scan_incomplete": False, "scan_limit_reason": "",
        "generate_elapsed_seconds": 0.0, "metadata_elapsed_seconds": 0.0,
        "cleanup_elapsed_seconds": 0.0,
        "failure_resolve_batches": 0, "failure_resolve_elapsed_seconds": 0.0,
        "failure_ledger_failed": 0, "error_samples": [],
        "changes": [], "omitted_count": 0,
        "changed_strm_paths": [], "changed_dirs": [], "changed_paths_omitted": 0,
        "stopped": False, "stop_stage": "",
    }
    source_key = f"guangya:{source_dir_id}"
    metadata_source_key = f"guangya-meta:{source_dir_id}"
    display_source_name = (source_name or rel_prefix or source_dir_id)
    progress = _BoundedProgress(on_progress)
    seen_ids: set[str] = set()
    metadata_seen_ids: set[str] = set()
    cleanup_requested = clean_invalid or deferred_cleanup_actions is not None
    scanned_file_ids: set[str] = set()
    pending_metadata_targets: set[str] = set()
    scan_errors = 0
    consistency_errors = 0
    pending_resolutions: dict[str, dict[str, tuple[GuangYaFile, str]]] = {"generate": {}, "metadata": {}}
    video_candidates: dict[str, tuple[GuangYaFile, str, int]] = {}
    metadata_candidates: dict[str, tuple[GuangYaFile, str, int]] = {}

    prefix = safe_path_component(rel_prefix) if rel_prefix.strip() else ""
    preferred = db.get_strm_adoption_prefix(source_dir_id, strm_root, rel_prefix)
    component = safe_path_component(preferred) if preferred else ""
    filtered_videos: list[tuple[GuangYaFile, str]] = []
    scan_started = time.monotonic()
    scan_deadline = scan_started + scan_deadline_seconds
    scan_abort = threading.Event()
    scan_deadline_hit = threading.Event()
    scan_entry_budget_hit = threading.Event()
    scan_entry_budget_lock = threading.Lock()
    scan_entry_budget_probe_lock = threading.Lock()
    scan_entry_budget_used = 0
    active_scan_workers = 0
    active_scan_workers_lock = threading.Lock()

    def mark_scan_incomplete(reason: str, detail: str) -> None:
        if not stats["scan_incomplete"]:
            stats["scan_limit_reason"] = reason
            _append_error_sample(
                stats,
                "扫描目录",
                source_dir_id,
                RuntimeError(detail),
            )
        stats["scan_incomplete"] = True
        stats["clean_skipped"] = True

    def page_scan_stop_requested() -> bool:
        if scan_abort.is_set() or scan_entry_budget_hit.is_set():
            return True
        if should_stop and should_stop():
            return True
        if time.monotonic() > scan_deadline:
            scan_deadline_hit.set()
            return True
        return False

    def stop_requested(stage: str) -> bool:
        if stats["stopped"]:
            return True
        if should_stop and should_stop():
            stats["stopped"] = True
            stats["stop_stage"] = stage
            stats["clean_skipped"] = True
            return True
        return False

    def scan_tree(initial_dir_id: str, initial_parts: tuple[str, ...]) -> None:
        nonlocal scan_errors
        pending_dirs = deque([(initial_dir_id, initial_parts)])
        visited_dir_ids: set[str] = set()
        candidate_parents: dict[str, str] = {}
        observed_dirs: dict[str, tuple[int, str]] = {}
        snapshot_dirs: dict[str, list[GuangYaFile]] | None = None
        snapshot_threshold: int | None = SNAPSHOT_MIN_DIRECTORIES
        fallback_reason = ""
        recheck_required = False
        verified_ids: set[str] | None = None
        next_progress = scan_started + _SCAN_PROGRESS_INTERVAL

        def recheck_directory(parent: str) -> list[GuangYaFile]:
            expected = observed_dirs[parent]
            current = client.recheck_directory(
                parent, expected[0], should_stop=page_scan_stop_requested,
            )
            if directory_fingerprint(current) != expected:
                raise RuntimeError("光鸭已读取的来源目录在快照期间发生变化")
            return current

        def read_snapshot(request_budget: int):
            try:
                snapshot = client.read_directory_snapshot(
                    request_budget=request_budget, max_items=max_entries, source_id=initial_dir_id,
                    should_stop=page_scan_stop_requested,
                    # 进入快照时没有其它目录在途；协调任务本身占一个扫描槽位。
                    page_executor=executor if scan_worker_count >= 3 else None,
                )
            except DirectoryTotalChangedError as exc:
                # 只有账号通配列表的总数不稳才转入来源复核。来源自身的
                # 分页、归属或内容异常一律终止，不能拿残缺页补全目录。
                if not exc.account_wide:
                    raise
                logger.info("光鸭全账号分页总数不一致，检查来源复核范围 source=%s reason=%s",
                            source_dir_id, exc)
                reason = "total_changed"
            except DirectorySnapshotShortPage as exc:
                # 首页协商出真实页宽后，只有待扫目录足够多才重新估算快照成本。
                if exc.required_requests is not None:
                    return None, exc.required_requests, ""
                if exc.page == 0 and exc.received and exc.total > max_entries:
                    return None, None, ""
                logger.info("光鸭全账号快照缺页，检查来源复核范围 page=%s count=%s total=%s",
                            exc.page, exc.received, exc.total)
                reason = "short_page"
            else:
                directories = None if snapshot is None else _source_snapshot_directories(
                    snapshot, initial_dir_id, observed_dirs,
                )
                return directories, None, ""

            if read_metrics is not None:
                read_metrics.limit_remaining_requests(_MAX_SOURCE_RECHECK_REQUESTS)
            if reason == "short_page" and len(observed_dirs) + request_budget <= _MAX_UNSTABLE_SOURCE_DIRECTORIES:
                # 缺页时先核实切换前的目录，再消费原始待扫队列。留在工作线程，
                # 即使复核较慢，调度线程仍可报告进度并响应取消。
                for parent in observed_dirs:
                    if page_scan_stop_requested():
                        break
                    recheck_directory(parent)
            return None, None, reason

        def list_directory(dir_id: str) -> list[GuangYaFile]:
            nonlocal active_scan_workers, scan_entry_budget_used
            if scan_abort.is_set():
                return []
            with active_scan_workers_lock:
                active_scan_workers += 1
                stats["scan_workers_peak"] = max(
                    int(stats["scan_workers_peak"]), active_scan_workers
                )
            try:
                files = iter(
                    snapshot_dirs[dir_id] if snapshot_dirs is not None
                    else client.iter_dir(
                        dir_id, should_stop=page_scan_stop_requested, max_items=max_entries,
                    )
                )
                collected: list[GuangYaFile] = []
                while True:
                    # 在读取下一个远端条目前原子预留全局配额；空迭代器会
                    # 归还预留。并发 worker 的总读取量因此不会成倍越界。
                    with scan_entry_budget_lock:
                        at_limit = scan_entry_budget_used >= max_entries
                        if not at_limit:
                            scan_entry_budget_used += 1
                    if at_limit:
                        # 只允许一个 worker 做无配额 lookahead，用来区分
                        # “恰好等于上限”与“确实还有更多条目”。最多额外读取
                        # 一个条目，不会随 scan_workers 成倍放大。
                        with scan_entry_budget_probe_lock:
                            if scan_entry_budget_hit.is_set():
                                break
                            try:
                                next(files)
                            except StopIteration:
                                break
                            scan_entry_budget_hit.set()
                        break
                    try:
                        item = next(files)
                    except StopIteration:
                        with scan_entry_budget_lock:
                            scan_entry_budget_used -= 1
                        break
                    except BaseException:
                        with scan_entry_budget_lock:
                            scan_entry_budget_used -= 1
                        raise
                    collected.append(item)
                return collected
            finally:
                with active_scan_workers_lock:
                    active_scan_workers -= 1

        def abort_scan(reason: str = "", detail: str = "") -> None:
            if reason:
                mark_scan_incomplete(reason, detail)
            scan_abort.set()
            pending_dirs.clear()

        with ThreadPoolExecutor(
            max_workers=scan_worker_count,
            thread_name_prefix="strm-dir-scan",
        ) as executor:
            inflight: dict[Future, tuple[str | None, tuple[str, ...]]] = {}
            while (pending_dirs or inflight or recheck_required) and not scan_abort.is_set():
                if stop_requested("scan"):
                    abort_scan()
                    break
                if time.monotonic() > scan_deadline:
                    abort_scan("deadline", "云端目录扫描超过总时限")
                    break
                if fallback_reason != "" and verified_ids is None and (
                    len(visited_dir_ids) + len(pending_dirs) > _MAX_UNSTABLE_SOURCE_DIRECTORIES
                ):
                    stats["failed"] += 1
                    problem = "分页返回的总数不一致" if fallback_reason == "total_changed" else "全账号清单缺页"
                    abort_scan(fallback_reason, (
                        f"光鸭{problem}，来源超过 {_MAX_UNSTABLE_SOURCE_DIRECTORIES} 个目录，"
                        "已停止逐目录复核并保留现有 STRM，请稍后完整校准"
                    ))
                    break

                if not pending_dirs and not inflight:
                    # 账号总数不稳时，只用来源内两份相同的清单证明完整性。
                    # 复核覆盖速查前后所有目录，不重复生成候选或计入扫描量。
                    recheck_required = False
                    verified_ids = {initial_dir_id}
                    candidate_parents.clear()
                    pending_dirs.extend((parent, ()) for parent in observed_dirs)

                # 小来源不探测全账号；大 frontier 的目录请求成本足以覆盖
                # 双轮快照时，改用同一张来源图供下方唯一的候选管道消费。
                want_snapshot = (
                    any(parent is None for parent, _parts in inflight.values())
                    or snapshot_threshold is not None and len(pending_dirs) >= snapshot_threshold
                )
                if want_snapshot and not inflight:
                    inflight[executor.submit(read_snapshot, len(pending_dirs))] = (None, ())
                while not want_snapshot and pending_dirs and len(inflight) < scan_worker_count:
                    dir_id, rel_parts = pending_dirs.popleft()
                    if verified_ids is not None:
                        inflight[executor.submit(recheck_directory, dir_id)] = (dir_id, rel_parts)
                        continue
                    identity = dir_id
                    if identity in visited_dir_ids:
                        continue
                    if len(visited_dir_ids) >= max_directories:
                        abort_scan("directories", "云端目录数量超过扫描上限")
                        break
                    visited_dir_ids.add(identity)
                    future = executor.submit(list_directory, identity)
                    inflight[future] = (identity, rel_parts)
                stats["scan_queue_peak"] = max(
                    int(stats["scan_queue_peak"]), len(pending_dirs) + len(inflight)
                )
                if scan_abort.is_set() or not inflight:
                    continue

                completed, _pending = wait(
                    tuple(inflight), timeout=0.05, return_when=FIRST_COMPLETED
                )
                if on_progress and read_metrics is not None and time.monotonic() >= next_progress:
                    next_progress = time.monotonic() + _SCAN_PROGRESS_INTERVAL
                    pages, phase = read_metrics.page_progress()
                    if verified_ids is not None:
                        detail = "复核云端来源目录"
                    elif recheck_required:
                        detail = "按来源扫描云端目录"
                    else:
                        detail = {"account": "读取全账号清单", "verify": "复核全账号清单",
                                  "root": "核对根目录"}.get(phase, "扫描云端目录")
                    progress.scan_pages(pages, detail)
                if not completed:
                    continue
                for future in completed:
                    dir_id, rel_parts = inflight.pop(future)
                    try:
                        files = future.result()
                    except DirectoryEntryLimitError:
                        abort_scan("entries", "云端目录条目超过扫描上限")
                        break
                    except ValueError:
                        abort_scan()
                        raise
                    except Exception as exc:
                        if stop_requested("scan"):
                            abort_scan()
                            break
                        if scan_deadline_hit.is_set() or time.monotonic() > scan_deadline:
                            abort_scan("deadline", "云端目录扫描超过总时限")
                            break
                        logger.error("列目录失败 %s: %s", dir_id or source_dir_id, exc)
                        stats["failed"] += 1
                        scan_errors += 1
                        if not stats["scan_limit_reason"]:
                            stats["scan_limit_reason"] = (
                                "total_changed" if isinstance(exc, DirectoryTotalChangedError) else "directory_error"
                            )
                        stats["scan_incomplete"] = True
                        stats["clean_skipped"] = True
                        _append_error_sample(stats, "扫描目录", dir_id or source_dir_id, exc)
                        abort_scan()
                        break

                    if scan_entry_budget_hit.is_set():
                        abort_scan("entries", "云端目录条目超过扫描上限")
                        break

                    if scan_deadline_hit.is_set() or time.monotonic() > scan_deadline:
                        abort_scan("deadline", "云端目录扫描超过总时限")
                        break

                    if verified_ids is not None:
                        expected_count = len(verified_ids) + len(files)
                        verified_ids.update(file.file_id for file in files)
                        if len(verified_ids) != expected_count:
                            abort_scan("source_changed", "来源复核发现重复归属或循环目录，等待重新扫描")
                            break
                        total = 2 * len(observed_dirs)
                        progress.emit("scan", total - len(pending_dirs) - len(inflight), total, "复核云端来源目录")
                        continue
                    if dir_id is None:
                        snapshot_dirs, snapshot_threshold, fallback_reason = files
                        stats["scan_bulk_used"] = snapshot_dirs is not None
                        recheck_required = fallback_reason == "total_changed"
                        if snapshot_threshold is None and not recheck_required:
                            observed_dirs.clear()
                        continue
                    if snapshot_threshold is not None or recheck_required:
                        observed_dirs[dir_id] = directory_fingerprint(files)
                    stats["directories"] += 1

                    child_dirs: list[tuple[str, tuple[str, ...]]] = []
                    video_stems = _videos_by_stem(files, exts, threshold_bytes) if metadata else None
                    for file in files:
                        if stop_requested("scan"):
                            abort_scan()
                            break
                        if time.monotonic() > scan_deadline:
                            abort_scan("deadline", "云端目录扫描超过总时限")
                            break
                        stats["scan_entries"] += 1
                        if stats["scan_entries"] > max_entries:
                            abort_scan("entries", "云端目录条目超过扫描上限")
                            break
                        if file.is_dir:
                            child_dirs.append((
                                str(file.file_id),
                                (*rel_parts, safe_path_component(file.name)),
                            ))
                            continue
                        stats["scanned_files"] += 1
                        if cleanup_requested:
                            scanned_file_ids.add(file.file_id)
                        rel_dir = str(Path(*rel_parts)) if rel_parts else ""
                        ext = file.name.rsplit(".", 1)[-1].lower() if "." in file.name else ""
                        if ext in metadata:
                            candidates, count_key = metadata_candidates, "metadata_total"
                            target = _metadata_target(file, rel_dir, strm_root, video_stems=video_stems)
                        elif ext in exts:
                            if threshold_bytes and 0 < file.size < threshold_bytes:
                                # 旧实例的小视频仍可用于核实迁入目录的归属。
                                if preferred and len(filtered_videos) <= max_candidates:
                                    filtered_videos.append((file, str(Path(component, *rel_parts[1:]))))
                                continue
                            candidates, count_key = video_candidates, "total"
                            target = _strm_target(file, rel_dir, strm_root)
                        else:
                            continue
                        if file.file_id and candidate_parents.setdefault(file.file_id, dir_id) != dir_id:
                            abort_scan("source_changed", "扫描期间同一文件出现在两个云端目录，等待重新扫描")
                            break
                        if (
                            str(target) not in candidates
                            and len(video_candidates) + len(metadata_candidates) >= max_candidates
                        ):
                            abort_scan("candidates", "STRM 候选数量超过扫描上限")
                            break
                        stats[count_key] += 1
                        _record_candidate(candidates, target, (file, rel_dir))
                    if not scan_abort.is_set():
                        pending_dirs.extend(child_dirs)
                        if recheck_required:
                            total = len(observed_dirs) + len(pending_dirs) + len(inflight)
                            progress.emit("scan", len(observed_dirs), 2 * total, "按来源扫描云端目录")

            if scan_abort.is_set():
                for future in inflight:
                    future.cancel()
        # 没有总数的单页和空响应都可能缺项。仅对未获双轮证明的来源核对
        # 疑似失效的旧 ID，且在生成、接管及登记任何整轮清理动作之前完成。
        if (
            cleanup_requested and read_metrics is not None and read_metrics.end_without_total
            and snapshot_dirs is None and verified_ids is None and not page_scan_stop_requested()
        ):
            try:
                missing = strm_repo.missing_strm_cleanup_ids(
                    source_dir_id, scanned_file_ids, metadata=bool(metadata), limit=_MAX_MISSING_ID_CHECKS,
                )
                if len(missing) > _MAX_MISSING_ID_CHECKS:
                    raise RuntimeError(f"光鸭清单缺少总数，待核实的旧文件超过 {_MAX_MISSING_ID_CHECKS} 项")
                if missing:
                    read_metrics.limit_remaining_requests(_MAX_MISSING_ID_CHECKS)
                    client.verify_files_departed(missing, visited_dir_ids, should_stop=page_scan_stop_requested)
            except (RuntimeError, ValueError, OSError, sqlite3.Error, httpx.HTTPError) as exc:
                if not page_scan_stop_requested():
                    stats["failed"] += 1
                    abort_scan("source_changed", f"核实疑似失效文件失败，保留现有 STRM。{exc}")
        if (scan_deadline_hit.is_set() or time.monotonic() > scan_deadline) and not stats["stopped"]:
            mark_scan_incomplete("deadline", "云端目录扫描超过总时限")
        stats["scan_entries"] = max(
            int(stats["scan_entries"]), int(scan_entry_budget_used)
        )

    progress.emit("scan", 0, 1, "扫描云端目录")
    begin_metrics = getattr(client, "begin_read_metrics", None)
    end_metrics = getattr(client, "end_read_metrics", None)
    read_metrics = client.begin_read_metrics() if callable(begin_metrics) else None
    try:
        scan_tree(source_dir_id, (prefix,) if prefix else ())
    finally:
        if read_metrics is not None and callable(end_metrics):
            stats.update(client.end_read_metrics(read_metrics))
    stats["scan_elapsed_seconds"] = round(time.monotonic() - scan_started, 3)
    if stop_requested("scan"):
        return stats
    if scan_errors or stats["scan_incomplete"]:
        stats["clean_skipped"] = True
        logger.warning(
            "STRM 扫描不完整，跳过本轮生成、元数据同步与失效清理 "
            "source=%s errors=%s reason=%s entries=%s directories=%s",
            source_dir_id,
            scan_errors,
            stats["scan_limit_reason"],
            stats["scan_entries"],
            stats["directories"],
        )
        return stats

    progress.emit("scan", 1, 1, "扫描云端目录")
    try:
        _recover_video_takeovers(source_key, strm_root, should_stop=should_stop)
    except _STRMStopped:
        stop_requested("recovery-takeover")
        return stats
    except Exception as exc:
        stats["failed"] += 1
        stats["clean_skipped"] = True
        _append_error_sample(stats, "恢复 STRM 接管", source_dir_id, exc)
        return stats

    adopted_fingerprints: dict[str, str] = {}
    if preferred:
        from app.modules.strm_adoption import verify_strm_adoption

        try:
            videos = _rebase_strm_candidates(video_candidates, component, strm_root, should_stop)
            verified = verify_strm_adoption(
                Path(strm_root).expanduser().resolve(strict=False), component,
                chain(
                    ((file, Path(target)) for target, (file, _, _) in videos.items()),
                    ((file, _strm_target(file, folder, strm_root)) for file, folder in filtered_videos),
                ),
                should_stop=should_stop,
            )
            companions = _rebase_strm_candidates(metadata_candidates, component, strm_root, should_stop)
            if stop_requested("scan"):
                return stats
            db.adopt_verified_strm_directory(source_dir_id, strm_root, rel_prefix, preferred, verified)
        except (ValueError, OSError) as exc:
            if stop_requested("scan"):
                return stats
            _append_error_sample(stats, "保留现有 STRM 目录分配", preferred, exc)
            logger.info("STRM 同名目录未接管 source=%s reason=%s", source_dir_id, redact_sensitive_text(str(exc)))
        else:
            video_candidates, metadata_candidates = videos, companions
            adopted_fingerprints = {row["strm_path"]: row["content_fingerprint"] for row in verified}
            rel_prefix = stats["adopted_prefix"] = preferred
            logger.info("STRM 已核实并沿用迁入目录 source=%s prefix=%s files=%d", source_dir_id, preferred, len(verified))

    # 截止、取消和失败扫描在进入落盘阶段前结束，无需访问失败台账。
    failure_snapshots = db.get_strm_failure_resolution_snapshot(source_dir_id)
    existing_rows = strm_repo.list_strm_index(source_key)
    existing_by_id, existing_by_path = _build_index_maps(existing_rows, strm_root)
    fingerprint_backfills: list[dict[str, Any]] = []
    video_progress_total = len(video_candidates)
    for _file, _rel_dir, duplicate_count in video_candidates.values():
        stats["duplicates_skipped"] += duplicate_count
        stats["skipped"] += duplicate_count
    generate_started = time.monotonic()
    progress.emit("generate", 0, video_progress_total, "生成 STRM")
    sorted_video_targets = sorted(video_candidates)
    with ThreadPoolExecutor(
        max_workers=verify_worker_count,
        thread_name_prefix="strm-verify",
    ) as verify_executor:
        for batch_start in range(0, video_progress_total, verify_worker_count):
            prepared_candidates = []
            for target_text in sorted_video_targets[
                batch_start:batch_start + verify_worker_count
            ]:
                file, rel_dir, _duplicate_count = video_candidates[target_text]
                expected = Path(target_text)
                current = existing_by_id.get(file.file_id)
                expected_url = build_play_url(
                    base_url, file.file_id, file.etag, file.size, file.name
                )
                index_matches = _index_matches(current, file, expected, strm_root)
                verify_future = (
                    verify_executor.submit(
                        _read_strm_state, expected, expected_url
                    )
                    if index_matches
                    else None
                )
                if verify_future is None:
                    stats["verify_prefiltered"] += 1
                prepared_candidates.append((
                    target_text, file, rel_dir, expected, current,
                    index_matches, verify_future,
                ))

            # 先等待本批所有只读校验结束，再开始任何文件替换，避免同批
            # 路径迁移或冲突清理与仍在执行的读取互相干扰。
            verification_results = {}
            for prepared in prepared_candidates:
                target_text = prepared[0]
                verify_future = prepared[-1]
                if verify_future is None:
                    continue
                verification_results[target_text] = verify_future.result()
                stats["verified_candidates"] += 1

            for batch_offset, prepared in enumerate(prepared_candidates, 1):
                (
                    target_text, file, rel_dir, expected, current,
                    index_matches, verify_future,
                ) = prepared
                video_completed = batch_start + batch_offset
                if stop_requested("generate"):
                    for remaining in prepared_candidates[batch_offset - 1:]:
                        future = remaining[-1]
                        if future is not None:
                            future.cancel()
                    _flush_failure_resolutions(
                        stats, source_dir_id, pending_resolutions, failure_snapshots, "generate",
                        rel_prefix=rel_prefix,
                    )
                    stats["generate_elapsed_seconds"] = round(
                        time.monotonic() - generate_started, 3
                    )
                    return stats
                if verify_future is not None:
                    content_matches, content_fingerprint = (
                        verification_results[target_text]
                    )
                else:
                    content_matches, content_fingerprint = False, ""
                # 同一批内更早候选可能更新或清理冲突索引，因此提交判定必须
                # 重新读取内存快照；并发线程只负责文件读取，不拥有业务状态。
                current = existing_by_id.get(file.file_id)
                index_matches = _index_matches(current, file, expected, strm_root)
                is_current = (index_matches and content_matches)
                if is_current:
                    if str(
                        _row_field(current, "content_fingerprint", "") or ""
                    ) != content_fingerprint:
                        fingerprint_backfills.append({
                            "file_id": file.file_id,
                            "etag": file.etag,
                            "size": file.size,
                            "filename": file.name,
                            "strm_path": str(expected),
                            "content_fingerprint": content_fingerprint,
                        })
                        _update_video_index_snapshot(
                            existing_by_id, existing_by_path, file, expected,
                            content_fingerprint, strm_root=strm_root,
                        )
                    seen_ids.add(file.file_id)
                    stats["skipped"] += 1
                    pending_resolutions["generate"][file.file_id] = (file, rel_dir)
                    progress.emit(
                        "generate", video_completed, video_progress_total,
                        "生成 STRM",
                    )
                    continue
                try:
                    is_update = _video_generation_is_update(
                        file.file_id, expected, existing_by_id
                    )
                    cleaned, installed_fingerprint = _install_video_candidate(
                        file, rel_dir, expected, base_url, strm_root, source_key,
                        existing_by_id, existing_by_path, refresh_policy=refresh_policy,
                        verified_fingerprint=adopted_fingerprints.get(target_text, ""),
                    )
                    stats["cleaned"] += cleaned
                    if cleaned and current:
                        _track_change(stats, "removed", current["strm_path"], strm_root, on_refresh_paths=on_refresh_paths)
                    seen_ids.add(file.file_id)
                    stats["generated"] += 1
                    stats["updated" if is_update else "created"] += 1
                    pending_resolutions["generate"][file.file_id] = (file, rel_dir)
                    _track_change(stats, "generated", expected, strm_root, on_refresh_paths=on_refresh_paths)
                    _update_video_index_snapshot(
                        existing_by_id, existing_by_path, file, expected,
                        installed_fingerprint, strm_root=strm_root,
                    )
                except Exception as exc:
                    logger.debug("生成 STRM 失败 file=%s type=%s", redact_sensitive_text(file.name)[:160], type(exc).__name__)
                    stats["failed"] += 1
                    consistency_errors += 1
                    _append_error_sample(stats, "生成 STRM", file.name, exc)
                    _record_failure(
                        source_id=source_dir_id,
                        source_name=display_source_name,
                        file=file,
                        action="generate",
                        rel_dir=rel_dir,
                        target=expected,
                        strm_root=strm_root,
                        error=exc,
                    )
                    append_change(
                        stats,
                        relative_change(
                            "failed", expected, strm_root, error=exc
                        ),
                    )
                progress.emit(
                    "generate", video_completed, video_progress_total,
                    "生成 STRM",
                )

    _flush_fingerprint_backfills(source_key, fingerprint_backfills, existing_by_id)
    _flush_failure_resolutions(stats, source_dir_id, pending_resolutions, failure_snapshots, "generate", rel_prefix=rel_prefix)
    stats["generate_elapsed_seconds"] = round(
        time.monotonic() - generate_started, 3
    )

    metadata_started = time.monotonic()
    metadata_progress_total = len(metadata_candidates)
    metadata_progress_completed = 0
    if metadata:
        progress.emit("metadata", 0, metadata_progress_total, "同步元数据")
        existing_metadata_rows = strm_repo.list_strm_index(metadata_source_key)
        metadata_rows_by_id, metadata_rows_by_path = _build_index_maps(existing_metadata_rows, strm_root)
        planned_metadata_targets = {
            target_text: candidate[0].file_id
            for target_text, candidate in metadata_candidates.items()
        }
        if metadata_candidates:
            progress.emit("metadata", 0, metadata_progress_total, "排队伴随元数据")
            queue_batch: list[dict[str, Any]] = []
            queue_files: list[tuple[GuangYaFile, str, Path]] = []
            installed_metadata: list[tuple[dict[str, Any], str]] = []

            def flush_metadata_queue_batch() -> None:
                nonlocal consistency_errors, metadata_progress_completed
                if not queue_batch:
                    return
                try:
                    queued = strm_repo.enqueue_strm_metadata_jobs(queue_batch, replace_competitors=True)
                    failed_count = (queued.get("failed", 0) or 0)
                    stats["metadata_queue_failed"] += failed_count
                    stats["metadata_queued"] += max(0, len(queue_batch) - failed_count)
                    stats["metadata_queue_cancelled"] += queued.get("cancelled", 0)
                except Exception as exc:
                    logger.warning("持久化元数据队列失败 count=%s: %s", len(queue_batch), exc)
                    stats["metadata_failed"] += len(queue_batch)
                    consistency_errors += len(queue_batch)
                    for file, rel_dir, expected in queue_files:
                        _append_error_sample(stats, "排队元数据", file.name, exc)
                        _record_failure(
                            source_id=source_dir_id,
                            source_name=display_source_name,
                            file=file,
                            action="metadata",
                            rel_dir=rel_dir,
                            target=expected,
                            strm_root=strm_root,
                            error=exc,
                        )
                finally:
                    metadata_progress_completed += len(queue_batch)
                    progress.emit(
                        "metadata", metadata_progress_completed,
                        metadata_progress_total, "排队伴随元数据",
                    )
                    queue_batch.clear()
                    queue_files.clear()

            for target_text in sorted(metadata_candidates):
                if stop_requested("metadata-queue"):
                    break  # 先结清已经核验的落盘路径，再退出本轮。
                file, rel_dir, duplicate_count = metadata_candidates[target_text]
                stats["metadata_skipped"] += duplicate_count
                expected = Path(target_text)
                file_id = file.file_id
                current = metadata_rows_by_id.get(file_id)
                metadata_seen_ids.add(file_id)
                previous_path = _safe_indexed_path(
                    current["strm_path"] if current else "", strm_root
                )
                previous_target_owner = (
                    planned_metadata_targets.get(str(previous_path))
                    if previous_path and previous_path != expected
                    else None
                )
                preflight_error: Exception | None = None
                if previous_target_owner and previous_target_owner != file_id:
                    preflight_error = RuntimeError(
                        "检测到元数据路径交叉改名，已为避免覆盖而跳过"
                    )
                else:
                    try:
                        _require_output_path(expected, strm_root)
                        target_owners = metadata_rows_by_path.get(str(expected), {})
                        if target_owners:
                            _require_owned_file(expected, target_owners.values(), "排队元数据覆盖")
                        if (previous_path and previous_path != expected
                                and not _can_verify_legacy_metadata_path(current, file, previous_path, expected, strm_root)):
                            _require_owned_file(
                                previous_path,
                                [current] if current is not None else [],
                                "排队元数据迁移",
                            )
                    except _STRMOwnershipError as exc:
                        # 明知本地文件已由用户修改时不应继续下载并让后台队列
                        # 永久重试；扫描阶段只做所有权预检，不执行第二套写入。
                        preflight_error = exc
                if preflight_error is not None:
                    stats["metadata_failed"] += 1
                    consistency_errors += 1
                    _append_error_sample(
                        stats, "排队元数据", file.name, preflight_error
                    )
                    _record_failure(
                        source_id=source_dir_id,
                        source_name=display_source_name,
                        file=file,
                        action="metadata",
                        rel_dir=rel_dir,
                        target=expected,
                        strm_root=strm_root,
                        error=preflight_error,
                    )
                    append_change(
                        stats,
                        relative_change(
                            "failed", expected, strm_root, error=preflight_error
                        ),
                    )
                    metadata_progress_completed += 1
                    progress.emit(
                        "metadata", metadata_progress_completed,
                        metadata_progress_total, "排队伴随元数据",
                    )
                    continue
                job = _metadata_queue_payload(
                    file, rel_dir, strm_root, target=expected,
                    source_id=source_dir_id, source_name=display_source_name,
                    force=True, refresh_policy=refresh_policy,
                )
                if current and _metadata_state_matches(current, file, expected, strm_root):
                    stats["metadata_skipped"] += 1
                    pending_resolutions["metadata"][file.file_id] = (file, rel_dir)
                    installed_metadata.append((job, str(expected)))
                    metadata_progress_completed += 1
                    progress.emit(
                        "metadata", metadata_progress_completed,
                        metadata_progress_total, "排队伴随元数据",
                    )
                    continue
                queue_batch.append(job)
                queue_files.append((file, rel_dir, expected))
                pending_metadata_targets.add(str(expected))
                if len(queue_batch) >= 500:
                    flush_metadata_queue_batch()
            flush_metadata_queue_batch()
            if installed_metadata:
                try:
                    stats["metadata_queue_cancelled"] += strm_repo.cancel_obsolete_strm_metadata_jobs(
                        source_dir_id, installed_metadata,
                    )
                except Exception as exc:
                    stats["metadata_failed"] += 1
                    consistency_errors += 1
                    _append_error_sample(stats, "撤销过时元数据任务", display_source_name, exc)
    _flush_failure_resolutions(stats, source_dir_id, pending_resolutions, failure_snapshots, "metadata", rel_prefix=rel_prefix)
    stats["metadata_elapsed_seconds"] = round(time.monotonic() - metadata_started, 3)
    if stats["stopped"] or stop_requested("cleanup"):
        return stats

    cleanup_started = time.monotonic()
    if cleanup_requested:
        progress.emit(
            "cleanup", 0, 1,
            "等待整轮清理安全门" if deferred_cleanup_actions is not None else "清理失效索引",
        )
        decision = evaluate_cleanup_decision(
            stats,
            scan_errors=scan_errors,
            consistency_errors=consistency_errors,
        )
        if not apply_cleanup_decision(stats, decision):
            logger.warning(
                "STRM 清理安全门拒绝本轮失效清理 source=%s reasons=%s "
                "scan=%s consistency=%s",
                source_dir_id,
                "; ".join(decision.reasons) or "未知",
                scan_errors,
                consistency_errors,
            )
        else:
            def perform_cleanup() -> None:
                action_started = time.monotonic()
                removed_dir_paths: set[str] = set()
                metadata_queue_cleanup_ready = True
                if metadata:
                    try:
                        stats["metadata_queue_cancelled"] += strm_repo.cancel_stale_strm_metadata_jobs(
                            source_dir_id, metadata_seen_ids
                        )
                    except Exception as exc:
                        metadata_queue_cleanup_ready = False
                        stats["clean_skipped"] = True
                        _append_error_sample(
                            stats, "清理元数据队列", display_source_name, exc
                        )
                        logger.warning(
                            "取消失效元数据队列失败 source=%s type=%s",
                            source_dir_id, type(exc).__name__,
                        )
                cleanup = clean_invalid_strm(
                    strm_root,
                    source_key=source_key,
                    valid_ids=seen_ids,
                    strm_only=True,
                    clean_empty_dirs=False,
                    should_stop=should_stop,
                    refresh_policy=refresh_policy,
                )
                stats["clean_skipped"] = bool(stats["clean_skipped"]) or bool(
                    cleanup.get("skipped")
                )
                for blocked_path, error in cleanup.get("errors", [])[:3]:
                    _append_error_sample(stats, "清理旧 STRM", blocked_path, error)
                stats["cleaned"] += cleanup["cleaned"]
                stats["empty_dirs_cleaned"] += cleanup["empty_dirs_cleaned"]
                for removed_path in cleanup.get("removed_paths", []):
                    _track_change(stats, "removed", removed_path, strm_root, on_refresh_paths=on_refresh_paths)
                removed_dir_paths.update(cleanup.get("removed_dir_paths", []))
                if metadata and metadata_queue_cleanup_ready:
                    # 新 file_id 正在后台替换同一路径时，旧索引仍是当前磁盘文件
                    # 的唯一所有者。必须保留到 worker 原子提交新文件；否则本轮
                    # 清理会先删除旧文件，使下载/索引失败失去可回滚内容。
                    metadata_cleanup_ids = set(metadata_seen_ids)
                    if pending_metadata_targets:
                        metadata_cleanup_ids.update(
                            file_id for path in pending_metadata_targets
                            for file_id in metadata_rows_by_path.get(path, {})
                        )
                    metadata_cleanup = clean_invalid_strm(
                        strm_root,
                        source_key=metadata_source_key,
                        valid_ids=metadata_cleanup_ids,
                        clean_empty_dirs=False,
                        should_stop=should_stop,
                        refresh_policy=refresh_policy,
                    )
                    stats["clean_skipped"] = (
                        stats["clean_skipped"]
                        or bool(metadata_cleanup.get("skipped"))
                    )
                    for blocked_path, error in metadata_cleanup.get("errors", [])[:3]:
                        _append_error_sample(stats, "清理旧元数据", blocked_path, error)
                    stats["metadata_cleaned"] += metadata_cleanup["cleaned"]
                    stats["empty_dirs_cleaned"] += metadata_cleanup["empty_dirs_cleaned"]
                    for removed_path in metadata_cleanup.get("removed_paths", []):
                        _track_change(stats, "removed", removed_path, strm_root, on_refresh_paths=on_refresh_paths)
                    removed_dir_paths.update(metadata_cleanup.get("removed_dir_paths", []))
                if not stats["stopped"]:
                    recover_pending_paths(
                        source_key, strm_root, stats, valid_ids=seen_ids,
                        should_stop=should_stop, on_refresh_paths=on_refresh_paths,
                    )
                    if metadata and metadata_queue_cleanup_ready and not stats["stopped"]:
                        recover_pending_paths(
                            metadata_source_key, strm_root, stats, valid_ids=metadata_seen_ids,
                            should_stop=should_stop, on_refresh_paths=on_refresh_paths,
                        )
                        if not stats["stopped"]:
                            _resolve_retired_metadata_failures(
                                stats, source_dir_id,
                                set(failure_snapshots["metadata"]) - scanned_file_ids,
                                failure_snapshots["metadata"],
                            )
                if deferred_cleanup_actions is None:
                    reconcile_historical_strm(
                        strm_root, base_url,
                        [{"id": source_dir_id, "rel_prefix": rel_prefix}], stats,
                        should_stop=should_stop, on_refresh_paths=on_refresh_paths,
                    )
                if clean_empty_dirs and not stats["clean_skipped"] and not (should_stop and should_stop()):
                    empty_cleanup = clean_empty_strm_dirs(
                        strm_root, should_stop=should_stop
                    )
                    stats["empty_dirs_cleaned"] += int(
                        empty_cleanup.get("empty_dirs_cleaned", 0) or 0
                    )
                    stats["clean_skipped"] = bool(stats["clean_skipped"]) or bool(
                        empty_cleanup.get("stopped")
                    )
                    removed_dir_paths.update(
                        empty_cleanup.get("removed_dir_paths") or []
                    )
                for removed_dir_path in sorted(removed_dir_paths):
                    _track_change(stats, "removed_dir", removed_dir_path, strm_root, on_refresh_paths=on_refresh_paths)
                stats["cleanup_elapsed_seconds"] = round(
                    float(stats.get("cleanup_elapsed_seconds", 0.0) or 0.0)
                    + max(0.0, time.monotonic() - action_started),
                    3,
                )

            if deferred_cleanup_actions is not None:
                deferred_cleanup_actions.append(perform_cleanup)
            else:
                perform_cleanup()
        progress.emit(
            "cleanup", 1, 1,
            "等待整轮清理安全门" if deferred_cleanup_actions is not None else "清理失效索引",
        )
    if deferred_cleanup_actions is None:
        stats["cleanup_elapsed_seconds"] = round(
            max(
                float(stats.get("cleanup_elapsed_seconds", 0.0) or 0.0),
                time.monotonic() - cleanup_started,
            ),
            3,
        )
    progress.emit("complete", 1, 1, "同步完成")
    logger.info(
        f"STRM 同步完成 dir={source_dir_id}: "
        f"视频={stats['total']} 生成={stats['generated']} 跳过={stats['skipped']} 失败={stats['failed']}"
    )
    return stats


def sync_strm(
    source_dir_id: str,
    base_url: str,
    strm_root: str,
    client: Optional[GuangYaClient] = None,
    video_exts: Optional[set[str]] = None,
    skip_threshold_mb: int = 0,
    rel_prefix: str = "",
    metadata_exts: Optional[set[str]] = None,
    clean_invalid: bool = True,
    clean_empty_dirs: bool = True,
    deferred_cleanup_actions: list[Callable[[], None]] | None = None,
    scan_workers: int | None = None,
    verify_workers: int | None = None,
    source_name: str = "",
    on_progress=None,
    should_stop: Callable[[], bool] | None = None,
    on_refresh_paths: Callable[[list[str]], object] | None = None,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict:
    """执行一次全量同步；只关闭本函数创建的光鸭连接池。"""
    with _guangya_client_scope(client) as runtime_client:
        return _sync_strm_impl(
            source_dir_id=source_dir_id,
            base_url=base_url,
            strm_root=strm_root,
            client=runtime_client,
            video_exts=video_exts,
            skip_threshold_mb=skip_threshold_mb,
            rel_prefix=rel_prefix,
            metadata_exts=metadata_exts,
            clean_invalid=clean_invalid,
            clean_empty_dirs=clean_empty_dirs,
            deferred_cleanup_actions=deferred_cleanup_actions,
            scan_workers=scan_workers,
            verify_workers=verify_workers,
            source_name=source_name,
            on_progress=on_progress,
            should_stop=should_stop,
            on_refresh_paths=on_refresh_paths,
            refresh_policy=refresh_policy,
        )


def parse_strm_sources(
    raw,
    *,
    require_nonempty: bool = True,
) -> tuple[list[dict[str, str]], str]:
    items = []
    if raw is not None and (not isinstance(raw, str) or bool(raw.strip())):
        if isinstance(raw, str):
            try:
                items = json.loads(raw)
            except (TypeError, ValueError):
                return [], "GY_STRM_SOURCE_DIRS 不是有效 JSON"
        else:
            items = raw
        if not isinstance(items, list):
            return [], "GY_STRM_SOURCE_DIRS 必须是数组"

    sources: list[dict[str, str]] = []
    for index, item in enumerate(items):
        if isinstance(item, str):
            source_id, name = item.strip(), f"源目录{index + 1}"
        elif isinstance(item, dict):
            source_id = str(item.get("id") or "").strip()
            name = str(item.get("name") or "").strip() or f"源目录{index + 1}"
        else:
            return [], "GY_STRM_SOURCE_DIRS 包含无效来源"
        if not source_id or source_id == "0":
            return [], "STRM 来源 ID 不能为空且不能为根目录"
        if all(row["id"] != source_id for row in sources):
            sources.append({"id": source_id, "name": name})
    if require_nonempty and not sources:
        return [], "未配置光鸭 STRM 源目录"
    return sources, ""


def plan_strm_sources(
    sources: list[dict[str, str]], *, prefixes: dict[str, str] | None = None,
    occupied_prefixes: set[str] | None = None,
) -> list[dict[str, str]]:
    """保留来源已分配的目录；只为新来源分配独立且不冲突的目录。"""
    prefixes = prefixes or {}
    name_counts: dict[str, int] = {}
    for source in sources:
        name = source["name"]
        name_counts[name] = name_counts.get(name, 0) + 1

    planned = []
    for source in sources:
        source_id = source["id"]
        name = source["name"]
        prefix = f"{name} ({source_id[-6:]})" if name_counts[name] > 1 else name
        planned.append({
            "id": source_id,
            "name": name,
            "rel_prefix": prefixes.get(source_id, prefix),
            "source_key": f"guangya:{source_id}",
            "metadata_source_key": f"guangya-meta:{source_id}",
        })

    # 已有本地分类和退役来源均保留目录，新增来源不能抢占。
    seen = {source_directory_component(value) for value in prefixes.values() if value}
    seen.update(occupied_prefixes or ())
    reserved = seen.copy()
    reserved.update(source_directory_component(row["rel_prefix"]) for row in planned if row["rel_prefix"])
    for row in sorted(
        planned, key=lambda item: (name_counts[item["name"]] == 1, item["id"]),
    ):
        if row["id"] in prefixes:
            continue
        component = source_directory_component(row["rel_prefix"])
        if component in seen:
            candidate = f"{row['rel_prefix']} [source {row['id']}]"
            suffix = 1
            component = source_directory_component(candidate)
            while component in reserved:
                suffix += 1
                candidate = f"{row['rel_prefix']} [source {row['id']} #{suffix}]"
                component = source_directory_component(candidate)
            row["rel_prefix"] = candidate
            reserved.add(component)
        seen.add(component)

    return planned


def configured_strm_source_plans() -> tuple[list[dict[str, str]], str]:
    sources, error = parse_strm_sources(get("GY_STRM_SOURCE_DIRS", ""))
    if error:
        return [], error
    return plan_strm_sources(sources, prefixes=db.get_strm_source_prefixes(sources)), ""


def _scope_path(value: object) -> str:
    path = str(value or "").strip().replace("\\", "/")
    parts = [part for part in path.split("/") if part]
    if not path.startswith("/") or len(path) > 2048 or any(part in {".", ".."} for part in parts):
        return ""
    return "/" + "/".join(parts)


def _directory_path_by_id(
    client: GuangYaClient | None, directory_id: str
) -> str:
    """用对象 ID 的祖先链解析目录路径；失败时返回未知，不猜测范围。"""
    current_id = (directory_id or "").strip()
    if not current_id:
        return ""
    if current_id == "0":
        return "/"
    if client is None:
        return ""
    parts: list[str] = []
    visited: set[str] = set()
    try:
        while current_id != "0":
            if current_id in visited:
                return ""
            visited.add(current_id)
            current = client.file_info(current_id)
            if current is None or not current.is_dir or not current.name:
                return ""
            parts.append(current.name)
            current_id = (current.parent_id or "0").strip() or "0"
    except Exception:  # noqa: BLE001 - 范围判定失败只能安全降级
        return ""
    return "/" + "/".join(reversed(parts)) if parts else "/"


def _scope_operation_values(
    item: dict[str, Any],
) -> tuple[set[str], set[str], set[str]]:
    """返回受影响 ID、路径及真实目录 source_path；不读取执行后的云端状态。"""
    op = str(item.get("op") or "").strip().casefold()
    source = item.get("source") if isinstance(item.get("source"), dict) else {}
    ids: set[str] = set()
    paths: set[str] = set()
    source_directory_paths: set[str] = set()
    if op not in {"copy", "create_directory"}:
        ids.update(
            str(source.get(key) or "").strip()
            for key in ("file_id", "parent_id")
        )
        paths.update(
            _scope_path(item.get(key))
            for key in ("source_parent_path", "source_path")
        )
        if bool(source.get("is_dir")):
            source_path = _scope_path(item.get("source_path"))
            if source_path:
                source_directory_paths.add(source_path)
    if op in {"move", "relocate", "copy"}:
        ids.add(str(item.get("target_id") or "").strip())
        paths.update(
            _scope_path(item.get(key))
            for key in ("target_path", "target_create_path")
        )
    if op == "create_directory":
        ids.add(str(item.get("parent_id") or "").strip())
        paths.update(
            _scope_path(item.get(key))
            for key in ("parent_path", "created_path")
        )
    source_parent = _scope_path(item.get("source_parent_path"))
    new_name = str(item.get("new_name") or "").strip()
    if source_parent and new_name and "/" not in new_name and "\\" not in new_name:
        paths.add(f"{source_parent.rstrip('/')}/{new_name}")
    return ids - {""}, paths - {""}, source_directory_paths


def cloud_change_sources(client: GuangYaClient | None) -> dict[str, str] | None:
    """写入前记录已配置来源的目录身份/旧路径；None 表示配置不可确定。"""
    try:
        sources, error = configured_strm_source_plans()
        if error:
            return None
        return {source["id"]: _directory_path_by_id(client, source["id"]) for source in sources}
    except Exception:  # 来源异常不能覆盖真实云端写入结果
        return None


def trigger_cloud_changes(operations: list[dict], *, sources: dict[str, str] | None) -> dict[str, int]:
    """两类云盘变更共用唯一联动：只校准受影响来源，不把新空目录当媒体变化。"""
    changes = [item for item in operations if item.get("op") != "create_directory"]
    if not changes:
        return {"strm_trigger_skipped": 1}
    if sources is None:
        return {"strm_scope_unknown": 1}
    # 已配置但路径暂不可读的来源也需校准；不能把“未知”误当成“不相关”。
    selected = {source_id for source_id, path in sources.items() if not path}
    unknown = bool(selected)
    for item in changes:
        ids, paths, directories = _scope_operation_values(item)
        unknown |= not ids and not paths
        for source_id, root in sources.items():
            if source_id in ids or root and (
                any(root == "/" or path == root or path.startswith(root + "/") for path in paths)
                or any(root == directory or root.startswith(directory + "/") for directory in directories)
            ):
                selected.add(source_id)
    stats: dict[str, Any] = {"strm_scope_unknown": 1} if unknown else {}
    if not selected:
        return stats or {"strm_trigger_skipped": 1}
    try:
        from app.modules.scheduler import get_scheduler
        result = get_scheduler().trigger("organize", sync_mode="full", selected_source_ids=sorted(selected))
        stats["strm_triggered" if result.get("ok") else "strm_trigger_failed"] = 1
    except Exception as exc:
        logger.warning("云盘变更后 STRM 来源校准触发失败 type=%s", type(exc).__name__)
        stats["strm_trigger_failed"] = 1
    return stats


def _retry_filter_config(runtime: dict | None = None) -> dict:
    """补齐旧运行快照缺少的过滤字段；已有冻结值不再读取当前配置。"""
    runtime = runtime or {}
    metadata_enabled = bool(runtime["metadata_enabled"]) if "metadata_enabled" in runtime else get_bool("STRM_METADATA_ENABLED", False)
    video_exts, metadata_exts = validate_strm_extensions(
        runtime["video_exts"] if "video_exts" in runtime else get("STRM_VIDEO_EXTS", ""),
        parse_strm_extensions(
            runtime["metadata_exts"] if "metadata_exts" in runtime else get("STRM_METADATA_EXTS", ""),
            defaults=DEFAULT_STRM_METADATA_EXTS,
        ) if metadata_enabled else (),
    )
    threshold = (
        runtime["skip_threshold_mb"] if "skip_threshold_mb" in runtime
        else get_int("STRM_SKIP_THRESHOLD_MB", DEFAULT_STRM_SKIP_THRESHOLD_MB)
    )
    return {"video_exts": tuple(sorted(video_exts)), "metadata_enabled": metadata_enabled,
            "metadata_exts": tuple(sorted(metadata_exts)), "skip_threshold_mb": max(0, int(threshold))}


def _retry_runtime_config() -> tuple[dict, str]:
    sources, source_error = configured_strm_source_plans()
    if source_error:
        return {}, source_error
    root_text = get("STRM_ROOT", "").strip()
    if not root_text:
        return {}, "未配置 STRM 本地根目录"
    base_url = get("GY_STRM_BASE_URL", "").strip()
    if not base_url:
        return {}, "未配置 STRM 播放服务地址"
    try:
        filters = _retry_filter_config()
    except ValueError as exc:
        return {}, str(exc)
    root = Path(root_text).expanduser().resolve(strict=False)
    if root.exists() and not root.is_dir():
        return {}, "STRM 本地根目录不是目录"
    return {"sources": sources, "strm_root": str(root), "base_url": base_url, **filters}, ""


def capture_strm_retry_runtime_config() -> tuple[dict, str]:
    """冻结一次已解析的 STRM 重试配置，供确认动作在执行时复用。"""
    from app import config

    with config.runtime_config_read_guard():
        runtime, error = _retry_runtime_config()
        return deepcopy(runtime), (error or "")


def strm_failures(status: str = "all", action: str = "", source_id: str = "",
                  limit: int = 200, offset: int = 0) -> dict:
    """读取失败账本完整已保存事实；错误沿用入库脱敏边界，不访问媒体文件或云盘。"""
    if status not in {"all", "open", "retrying", "resolved"}:
        raise ValueError("status 必须是 all、open、retrying 或 resolved")
    if action not in {"", "generate", "metadata"}:
        raise ValueError("action 必须为空、generate 或 metadata")
    if not isinstance(source_id, str):
        raise ValueError("source_id 必须是字符串")
    if type(limit) is not int or not 1 <= limit <= 1000 or type(offset) is not int or offset < 0:
        raise ValueError("limit 必须是 1-1000 的整数，offset 必须是非负整数")
    filters = {"status": status, "action": action, "source_id": source_id.strip()}
    rows, matched, failures = db.query_strm_failures_page(**filters, limit=limit, offset=offset)
    total = matched["total"]
    returned = len(rows)
    has_more = offset + returned < total
    state = "attention" if matched["open"] else "running" if matched["retrying"] else "healthy"
    return {
        "ok": True,
        "status": state,
        "summary": f"读取 {returned} 条 STRM 失败记录，当前筛选共 {total} 条匹配",
        "data": {
            "items": [dict(row) for row in rows],
            "total": total,
            "returned": returned,
            "has_more": has_more,
            "next_offset": offset + returned if has_more else None,
            "filters": filters,
            "matched_failures": matched,
            "status_scope": "filtered",
            "failures": failures,
            "summary_scope": "all",
            "counter_note": "failure_count 是累计记入账本的失败次数，retry_count 是累计被领取重试的次数。"
                            "首次记录失败时 failure_count=1、retry_count=0。",
            "error_representation": "stored_redacted_text",
            "error_storage_limit": 500,
            "error_note": "error 为账本已保存的完整文本；入库时已脱敏并最多保留500字，不能还原上游原文。",
        },
    }


class StrmFailureRetryStale(ValueError):
    """所选失败项或运行配置在预检后发生变化。"""


def normalize_strm_failure_ids(ids: list[int]) -> list[int]:
    if not isinstance(ids, list) or any(type(item) is not int or item <= 0 for item in ids):
        raise ValueError("ids 必须是失败账本真实 ID 的正整数数组")
    return sorted(set(ids))


def _capture_strm_failure_retry(ids: list[int]) -> dict:
    from app.modules.web_secret import signed_context_fingerprint
    from app.repositories.strm import strm_failure_selection

    ids = normalize_strm_failure_ids(ids)
    rows = strm_failure_selection(ids)
    runtime, error = capture_strm_retry_runtime_config()
    configuration = {key: get(key, "") for key in (
        "GY_STRM_SOURCE_DIRS", "GY_STRM_BASE_URL", "STRM_ROOT", "STRM_VIDEO_EXTS",
        "STRM_METADATA_ENABLED", "STRM_METADATA_EXTS", "STRM_SKIP_THRESHOLD_MB",
        "STRM_NOTIFY_ENABLED", "GY_ORGANIZE_STRM_DETAIL_NOTIFY",
    )}
    return {"ids": ids, "rows": rows, "runtime": runtime, "error": error,
            "fingerprint": signed_context_fingerprint(
                {"ids": ids, "rows": rows, "runtime": runtime, "configuration": configuration, "error": error},
                domain="strm-failure-retry")}


def _strm_failure_retry_preview(state: dict) -> dict:
    ids, rows = state["ids"], state["rows"]
    if not ids:
        return {"ok": True, "status": "no_changes", "summary": "没有选中 STRM 失败项，无需重试", "data": {}}
    if len(rows) != len(ids) or any(row["status"] != "open" or row["action"] not in {"generate", "metadata"} for row in rows):
        return {"ok": False, "status": "conflict", "summary": "所选失败项不存在或已不可重试",
                "error": "请重新读取失败账本并选择 open 状态的真实 ID。", "data": {}}
    if state["error"]:
        return {"ok": False, "status": "not_configured", "summary": "STRM 重试配置当前不可用",
                "error": "请检查 STRM 配置后重新预检。", "data": {}}
    return {"ok": True, "status": "confirmation_required", "summary": f"确认后将重试 {len(ids)} 条 STRM 失败记录",
            "data": {"ids": ids, "selected_count": len(ids), "count": len(ids),
                     "by_action": {action: sum(row["action"] == action for row in rows) for action in ("generate", "metadata")},
                     "effects": ["重新定位选定失败项的云端对象", "按冻结配置生成 STRM 或伴随元数据", "更新失败账本和现有刷新交接"]}}


def prepare_strm_failure_retry(ids: list[int]) -> dict:
    """冻结所选真实行、版本与运行配置；只读预检，不领取记录、不访问云盘。"""
    from app import config

    with config.runtime_config_read_guard():
        state = _capture_strm_failure_retry(ids)
        return {**_strm_failure_retry_preview(state), "fingerprint": state["fingerprint"]}


def retry_selected_strm_failures(ids: list[int], *, expected_fingerprint: str,
                                should_stop: Callable[[], bool] | None = None) -> dict:
    """复验预检快照后进入唯一公共重试链；并发 claim 的实际计数保持原业务含义。"""
    import secrets
    from app import config

    with config.runtime_config_read_guard():
        state = _capture_strm_failure_retry(ids)
        if not isinstance(expected_fingerprint, str) or not secrets.compare_digest(state["fingerprint"], expected_fingerprint):
            raise StrmFailureRetryStale("STRM 失败项或运行配置已变化，请重新预检")
        preview = _strm_failure_retry_preview(state)
        if not preview["ok"] or preview["status"] == "no_changes":
            return preview
        if should_stop is not None and should_stop():
            return {"ok": False, "status": "cancelled", "summary": "STRM 重试已取消，未执行业务操作",
                    "data": _retry_result("agent", requested=len(state["ids"]))}
        raw = retry_strm_failures(state["ids"], "agent", runtime_config=state["runtime"], should_stop=should_stop)
    if not raw["ok"]:
        busy = "正在运行" in str(raw.get("error") or "")
        return {"ok": False, "status": "conflict" if busy else "not_configured", "summary": "STRM 重试未执行",
                "error": "STRM 同步或重试任务正在运行。" if busy else "请检查 STRM 配置后重新预检。",
                "data": {key: value for key, value in raw.items() if key != "error"}}
    changed = raw["requested"] - raw["matched"]
    conflict = raw["requested"] > 0 and raw["matched"] == 0
    partial = changed or raw["failed"] or raw["deferred"] or raw["stopped"] or raw["scan_incomplete"]
    return {"ok": not conflict, "status": "conflict" if conflict else "partial" if partial else "completed",
            "summary": f"STRM 重试完成：已解决 {raw['resolved']} 条，失败 {raw['failed']} 条，保留待重试 {raw['deferred']} 条，状态已变化 {changed} 条",
            "data": raw, "error": "失败项已被其他任务处理，本次未执行重试。" if conflict else ""}


@dataclass(frozen=True)
class _RetryLookupResult:
    located: dict[tuple[str, str], tuple[GuangYaFile, str, dict[str, str]]]
    directories: int
    entries: int
    scan_incomplete: bool
    scan_limit_reason: str
    stopped: bool


def _locate_retry_files(
    client,
    sources: list[dict[str, str]],
    wanted: set[tuple[str, str]],
    *,
    should_stop: Callable[[], bool] | None = None,
) -> _RetryLookupResult:
    """按原来源定位失败项；原来源完整查无对象后才允许跨来源迁移。"""
    located: dict[tuple[str, str], tuple[GuangYaFile, str, dict[str, str]]] = {}
    remaining = set(wanted)
    wanted_files = {file_id for _, file_id in wanted}
    wanted_sources = {source_id for source_id, _ in wanted}
    exhausted = wanted_sources - {source["id"] for source in sources}
    alternatives: dict[str, tuple[GuangYaFile, str, dict[str, str]]] = {}
    max_directories, max_entries, _max_candidates, deadline_seconds = _scan_limits()
    scan_deadline = time.monotonic() + deadline_seconds
    directories = entries = 0
    scan_incomplete = stopped = False
    scan_limit_reason = ""

    def mark_incomplete(reason: str) -> None:
        nonlocal scan_incomplete, scan_limit_reason
        scan_incomplete = True
        scan_limit_reason = scan_limit_reason or reason

    abort_scan = False

    def scan_stop_requested() -> bool:
        nonlocal stopped, abort_scan
        if should_stop is not None and should_stop():
            stopped = True
        elif time.monotonic() >= scan_deadline:
            mark_incomplete("deadline")
        elif entries >= max_entries:
            mark_incomplete("entries")
        else:
            return False
        abort_scan = True
        return True

    for source in sorted(sources, key=lambda item: item["id"] not in wanted_sources):
        if abort_scan or not remaining:
            break
        source_id = source["id"]
        try:
            prefix = (source.get("rel_prefix") or "")
            initial = (safe_path_component(prefix),) if prefix else ()
            stack: list[tuple[str, tuple[str, ...]]] = [(source_id, initial)]
            visited_dir_ids: set[str] = set()
            while stack and remaining:
                if scan_stop_requested():
                    break
                if directories >= max_directories:
                    mark_incomplete("directories")
                    abort_scan = True
                    break
                dir_id, rel_parts = stack.pop()
                if dir_id in visited_dir_ids:
                    continue
                visited_dir_ids.add(dir_id)
                directories += 1
                items = iter(client.iter_dir(
                    dir_id, should_stop=scan_stop_requested, max_items=max_entries - entries,
                ))
                child_dirs = []
                while remaining:
                    if scan_stop_requested():
                        break
                    try:
                        item = next(items)
                    except StopIteration:
                        break
                    entries += 1
                    if item.is_dir:
                        child_dirs.append((str(item.file_id), (*rel_parts, safe_path_component(item.name))))
                    elif str(item.file_id) in wanted_files:
                        key = (source_id, str(item.file_id))
                        resolved = (item, str(Path(*rel_parts)) if rel_parts else "", source)
                        alternatives.setdefault(key[1], resolved)
                        if key in remaining:
                            located[key] = resolved
                            remaining.remove(key)
                if abort_scan:
                    break
                stack.extend(reversed(child_dirs))
            if not abort_scan:
                exhausted.add(source_id)
        except Exception as exc:
            mark_incomplete("directory_error")
            logger.warning("重试重新解析来源失败 %s: %s", source_id, exc)
        # 不可用的原来源不是“已移走”；不得借其它来源的副本虚报恢复成功。
        for key in tuple(remaining):
            if key[0] in exhausted and key[1] in alternatives:
                located[key] = alternatives[key[1]]
                remaining.remove(key)
    if not remaining:
        scan_incomplete = False
        scan_limit_reason = ""
    return _RetryLookupResult(
        located=located, directories=directories, entries=entries,
        scan_incomplete=scan_incomplete, scan_limit_reason=scan_limit_reason,
        stopped=stopped,
    )


def _metadata_has_better_candidate(
    file: GuangYaFile, rel_dir: str, source: dict[str, str], target: Path, strm_root: str, *,
    client: GuangYaClient, video_exts: set[str], metadata_exts: set[str], threshold_bytes: int,
    videos_by_parent: dict[str, _VideoStems], parent_snapshots: dict[str, dict[str, GuangYaFile]],
    metadata_by_directory: dict[tuple[str, str], dict[str, tuple[GuangYaFile, str, int]]],
    other_ids: set[str],
    should_stop: Callable[[], bool] | None,
    preferred_ids: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """按全量同步的排序核对同一落盘路径，旧索引须与当前云端位置相符。"""
    rank = _candidate_sort_key((file, rel_dir))

    def preferred(candidate: GuangYaFile) -> bool:
        return (candidate.file_id != file.file_id and not candidate.is_dir
                and candidate.name.rpartition(".")[2].lower() in metadata_exts
                and (candidate.file_id in preferred_ids or _candidate_sort_key((candidate, "")) < rank))

    def competes(candidate: GuangYaFile, folder: str) -> bool:
        path, _ = _metadata_target_for_change(
            candidate, folder, strm_root, client=client, video_exts=video_exts,
            threshold_bytes=threshold_bytes, videos_by_parent=videos_by_parent,
            parent_snapshots=parent_snapshots, should_stop=should_stop,
        )
        return path == target

    parent = file.parent_id or "0"
    siblings = _incremental_parent_files(client, parent, parent_snapshots, should_stop)
    key = (parent, rel_dir)
    if key not in metadata_by_directory:
        if parent not in videos_by_parent:
            videos_by_parent[parent] = _videos_by_stem(siblings.values(), video_exts, threshold_bytes)
        metadata_by_directory[key] = _directory_metadata_winners(
            siblings.values(), rel_dir, strm_root, videos_by_parent[parent], metadata_exts,
        )
    winner = metadata_by_directory[key].get(str(target))
    if winner and preferred(winner[0]):
        return True
    if any(preferred(siblings[other]) and competes(siblings[other], rel_dir) for other in other_ids & siblings.keys()):
        return True

    # 不同云端目录可能映射到同一本地目录，旧队列和索引须与实际位置吻合。
    wanted = {
        (source["id"], other) for other in other_ids - siblings.keys()
        if other in preferred_ids or ((candidate := client.file_info(other)) is not None and preferred(candidate))
    }
    if not wanted:
        return False
    lookup = _locate_retry_files(client, [source], wanted, should_stop=should_stop)
    if lookup.stopped:
        raise _STRMStopped("STRM 伴随文件归属核对已停止")
    if lookup.scan_incomplete:
        raise RuntimeError("STRM 伴随文件归属核对不完整，请重试")
    return any(preferred(candidate) and competes(candidate, folder) for candidate, folder, _ in lookup.located.values())


def _retry_result(trigger_type: str, *, requested: int = 0) -> dict:
    return {
        "ok": True, "requested": requested, "matched": 0,
        "resolved": 0, "failed": 0, "missing": 0, "stale": 0,
        "deferred": 0, "attempted": 0, "batches": 0,
        "scan_incomplete": False, "scan_limit_reason": "",
        "scan_directories": 0, "scan_entries": 0,
        "stopped": False, "stop_stage": "",
        "trigger_type": trigger_type,
    }


def _process_claimed_strm_failures(
    rows: list,
    *,
    client: GuangYaClient | None,
    runtime: dict,
    lookup: _RetryLookupResult,
    result: dict,
    progress: _BoundedProgress,
    progress_offset: int,
    progress_total: int,
    should_stop: Callable[[], bool] | None = None,
) -> None:
    """处理已 claim 的失败项；扫描结果可由单选或“全部”重试共享。"""
    located = lookup.located
    base_url = runtime["base_url"]
    strm_root = runtime["strm_root"]
    refresh_policy = StrmRefreshPolicy(
        media_root=str((Path(strm_root).expanduser() / STRM_SUBDIR).resolve()),
        enabled=bool(runtime.get("media_server_refresh", True)),
        allow_emby=bool(runtime.get("allow_emby", True)),
    ).with_current_targets()
    video_exts = set(runtime["video_exts"])
    metadata_exts = set(runtime["metadata_exts"])
    threshold_bytes = runtime["skip_threshold_mb"] * 1024 * 1024
    videos_by_parent: dict[str, _VideoStems] = {}
    parent_snapshots: dict[str, dict[str, GuangYaFile]] = {}
    metadata_by_directory: dict[tuple[str, str], dict[str, tuple[GuangYaFile, str, int]]] = {}
    for completed, row in enumerate(rows, 1):
        failure_id = int(row["id"])
        try:
            # 扫描已找到的对象也受取消约束；停止后释放本批 claim，
            # 保留已提交项的 ACK/刷新，不开启后续文件安装。
            if result["stopped"] or (should_stop and should_stop()):
                result["stopped"] = True
                result["stop_stage"] = result["stop_stage"] or "retry"
                if not db.release_strm_failure_retry(
                    failure_id,
                    error=("STRM 重试扫描已停止，尚未确认云端对象状态"
                           if result["stop_stage"] == "scan" else "STRM 失败重试已停止"),
                    expected_status="retrying",
                ):
                    raise RuntimeError("STRM deferred 状态已变化，拒绝覆盖")
                result["deferred"] += 1
                continue
            resolved = located.get((str(row["source_id"]), str(row["file_id"])))
            action = str(row["action"] or "")
            defer_reason = ""
            if action == "metadata" and not runtime["metadata_enabled"]:
                defer_reason = "STRM 伴随同步已暂停，保留待重试"
            elif resolved is not None:
                file = resolved[0]
                extension = file.name.rsplit(".", 1)[-1].lower() if "." in file.name else ""
                if action == "generate" and extension not in video_exts:
                    defer_reason = "STRM 视频类型已被本轮配置排除，保留待重试"
                elif action == "generate" and 0 < file.size < threshold_bytes:
                    defer_reason = "STRM 视频大小低于本轮最小阈值，保留待重试"
                elif action == "metadata" and extension not in metadata_exts:
                    defer_reason = "STRM 伴随文件类型已被本轮配置排除，保留待重试"
            elif lookup.scan_incomplete or lookup.stopped:
                defer_reason = (
                    "STRM 重试扫描已停止，尚未确认云端对象状态"
                    if lookup.stopped else "STRM 重试扫描不完整，尚未确认云端对象状态"
                )
            if defer_reason:
                if not db.release_strm_failure_retry(failure_id, error=defer_reason, expected_status="retrying"):
                    raise RuntimeError("STRM deferred 状态已变化，拒绝覆盖")
                result["deferred"] += 1
                continue
            if resolved is None:
                stale_error = "stale: 云端对象已不存在或已移出已配置 STRM 来源"
                if not db.mark_strm_failure_stale(
                    failure_id, error=stale_error, expected_status="retrying"
                ):
                    raise RuntimeError("STRM missing 状态已变化，拒绝覆盖")
                result["missing"] += 1
                result["stale"] += 1
                result["failed"] += 1
                continue
            file, rel_dir, source = resolved
            assert client is not None
            target = (
                _strm_target(file, rel_dir, strm_root)
                if action == "generate"
                else _metadata_target(file, rel_dir, strm_root)
            )
            try:
                if action == "metadata":
                    target, video = _metadata_target_for_change(
                        file, rel_dir, strm_root, client=client, video_exts=video_exts,
                        threshold_bytes=threshold_bytes, videos_by_parent=videos_by_parent,
                        parent_snapshots=parent_snapshots, should_stop=should_stop,
                    )
                    _require_output_path(target, strm_root)
                    if video is not None:
                        pointer = build_play_url(base_url, video.file_id, video.etag, video.size, video.name)
                        if not _read_strm_state(_strm_target(video, rel_dir, strm_root), pointer)[0]:
                            raise RuntimeError("伴随文件对应的 STRM 尚未同步，请先同步视频再重试")
                metadata_job = None
                refresh_paths = [str(target)]
                takeover_source = ""
                if action == "generate":
                    source_key = source["source_key"]
                    takeover_source = source_key
                    file_ids = {file.file_id}
                    valid_ids: set[str] = set()
                    _recover_video_takeovers(
                        source_key, strm_root, only_file_ids=file_ids, should_stop=should_stop,
                        retry_failure_id=failure_id,
                    )
                    existing_by_id, existing_by_path = _build_index_maps(
                        strm_repo.list_strm_installation_rows(source_key, file.file_id, _index_path_aliases(target, strm_root)),
                        strm_root,
                    )
                    if _video_candidate_wins(
                        file, rel_dir, target, strm_root, existing_by_path,
                        lookup_file=client.file_info,
                        video_exts=video_exts, threshold_bytes=threshold_bytes,
                    ):
                        # 人工重试先结清旧路径，再由失败项 ACK 持久化新目标刷新。
                        _install_video_candidate(
                            file, rel_dir, target, base_url, strm_root, source_key,
                            existing_by_id, existing_by_path, refresh_policy=refresh_policy, failure_id=failure_id,
                        )
                        valid_ids = file_ids
                    else:
                        current = existing_by_id.get(file.file_id)
                        cleanup = _remove_indexed_rows(
                            source_key, [current] if current else [],
                            strm_root, refresh_policy=refresh_policy,
                        )
                        if cleanup["errors"]:
                            raise cleanup["errors"][0][1]
                        refresh_paths = cleanup["removed_paths"]
                    _recover_retry_video_paths(
                        source_key, strm_root, file_ids, valid_ids, should_stop=should_stop,
                        refresh_policy=refresh_policy,
                    )
                elif action == "metadata":
                    metadata_job = _metadata_queue_payload(
                        file, rel_dir, strm_root, target=target, source_id=source["id"],
                        source_name=source["name"], refresh_policy=refresh_policy,
                    )
                    owners = strm_repo.list_strm_installation_rows(
                        f"guangya-meta:{source['id']}", file.file_id, _index_path_aliases(target, strm_root),
                    )
                    queued_ids = strm_repo.unsettled_strm_metadata_file_ids(
                        source["id"], metadata_job["target_rel_path"], {file.file_id}, media_root=refresh_policy.media_root,
                    )
                    if _metadata_has_better_candidate(
                        file, rel_dir, source, target, strm_root, client=client,
                        video_exts=video_exts, metadata_exts=metadata_exts, threshold_bytes=threshold_bytes,
                        videos_by_parent=videos_by_parent, parent_snapshots=parent_snapshots, should_stop=should_stop,
                        metadata_by_directory=metadata_by_directory, preferred_ids=queued_ids,
                        other_ids=queued_ids | ({str(row["file_id"]) for row in owners} - {file.file_id}),
                    ):
                        if not db.release_strm_failure_retry(
                            failure_id, error="同一伴随元数据路径已有替换任务或更优文件，保留待重试",
                            expected_status="retrying",
                        ):
                            raise RuntimeError("STRM 伴随元数据失败项状态已变化")
                        result["deferred"] += 1
                        continue
                    for competitor_id in queued_ids:
                        strm_repo.cancel_strm_metadata_job(
                            source["id"], competitor_id, reason="已核验此任务不再占用重试目标路径",
                        )
                    # 人工恢复与后台任务共用准备/安装链；扫描已提供远端快照。
                    prepared_job = _prepare_strm_metadata_job_with_client(
                        metadata_job, strm_root, client=client, remote=file, existing_rows=owners, should_stop=should_stop,
                    )
                    try:
                        installed = commit_strm_metadata_job(
                            metadata_job, prepared_job, strm_root, should_stop=should_stop,
                        )
                        metadata_job["installed_path"] = installed["path"]
                    finally:
                        prepared = prepared_job.get("prepared")
                        if isinstance(prepared, PreparedMetadataDownload):
                            prepared.temp.unlink(missing_ok=True)
                else:
                    raise ValueError("未知 STRM 重试动作")
                if not resolve_strm_failure_with_refresh(
                    failure_id,
                    refresh_paths if refresh_policy.enabled else [],
                    allow_emby=refresh_policy.allow_emby,
                    refresh_targets=refresh_policy.refresh_targets,
                    expected_status="retrying", metadata_job=metadata_job, takeover_source=takeover_source,
                ):
                    raise RuntimeError("STRM 失败项状态已变化，拒绝覆盖")
                result["resolved"] += 1
            except _STRMStopped as exc:
                result["stopped"] = True
                result["stop_stage"] = "retry"
                if not db.release_strm_failure_retry(
                    failure_id, error=exc, expected_status="retrying",
                ):
                    raise RuntimeError("STRM deferred 状态已变化，拒绝覆盖")
                result["deferred"] += 1
            except Exception as exc:
                if not db.update_strm_failure_retry(
                    failure_id, source_id=source["id"],
                    source_name=source["name"], file=file, rel_dir=rel_dir,
                    target_rel_path=_failure_target_rel_path(target, strm_root),
                    error=exc, expected_status="retrying",
                ):
                    logger.warning(
                        "STRM 重试失败状态已变化 failure=%s", failure_id
                    )
                result["failed"] += 1
        finally:
            progress.emit(
                "retry", progress_offset + completed, progress_total, "重试失败项"
            )


def _retry_strm_failures_locked(
    ids: list[int] | None, trigger_type: str, *, client: Optional[GuangYaClient] = None,
    on_progress=None, runtime_config: Optional[dict] = None,
    should_stop: Callable[[], bool] | None = None,
    source_id: str = "", action: str = "",
) -> dict:
    """选中/全部重试共用准备与分批执行；客户端和扫描成功前不领取失败项。"""
    normalized = list(dict.fromkeys(ids)) if ids is not None else None
    snapshot: list[tuple[int, str, str, str]] = []
    from app.repositories.strm import strm_failure_selection

    before_id: int | None = None
    while True:
        # 明确选择与确认复验共用完整读取，超过一页也不能漏掉尾部 ID。
        if normalized is not None:
            candidates = strm_failure_selection(normalized, status="open")
        else:
            candidates = db.list_strm_failures(
                status="open", source_id=(source_id or "").strip(),
                action=action or "", before_id=before_id, limit=1000,
            )
        if not candidates:
            break
        snapshot.extend(
            (int(row["id"]), str(row["source_id"]), str(row["file_id"]), str(row["action"])) for row in candidates
        )
        if normalized is not None:
            break
        before_id = min(int(row["id"]) for row in candidates)
    requested = len(snapshot) if normalized is None else len(normalized)
    result = _retry_result(trigger_type, requested=requested)
    result["attempted"] = requested
    result["batches"] = int(bool(normalized))
    if not snapshot:
        return result
    if runtime_config is None:
        runtime, config_error = capture_strm_retry_runtime_config()
        if config_error:
            return {**result, "ok": False, "error": config_error}
    else:
        from app import config

        runtime = deepcopy(runtime_config)
        try:
            with config.runtime_config_read_guard():
                runtime.update(_retry_filter_config(runtime))
        except ValueError as exc:
            return {**result, "ok": False, "error": str(exc)}
    wanted = {(source, file_id) for _, source, file_id, item_action in snapshot
              if item_action != "metadata" or runtime["metadata_enabled"]}
    with (_guangya_client_scope(client) if wanted else nullcontext(None)) as runtime_client:
        lookup = _locate_retry_files(
            runtime_client,
            runtime["sources"],
            wanted,
            should_stop=should_stop,
        ) if runtime_client is not None else _RetryLookupResult({}, 0, 0, False, "", False)
        result.update({
            "scan_incomplete": lookup.scan_incomplete,
            "scan_limit_reason": lookup.scan_limit_reason,
            "scan_directories": lookup.directories,
            "scan_entries": lookup.entries,
            "stopped": lookup.stopped,
            "stop_stage": "scan" if lookup.stopped else "",
        })
        progress = _BoundedProgress(on_progress)
        total = len(snapshot)
        progress.emit("retry", 0, total, "重试失败项")
        for offset in range(0, total, 1000):
            batch = snapshot[offset:offset + 1000]
            rows = db.claim_strm_failures([failure_id for failure_id, _, _, _ in batch], limit=1000)
            if normalized is None:
                result["batches"] += 1
            result["matched"] += len(rows)
            _process_claimed_strm_failures(
                rows, client=runtime_client, runtime=runtime, lookup=lookup,
                result=result, progress=progress, progress_offset=offset,
                progress_total=total, should_stop=should_stop,
            )
            progress.emit("retry", min(offset + len(batch), total), total, "重试失败项")
        return result


def retry_strm_failures(
    ids: list[int], trigger_type: str, *, client: Optional[GuangYaClient] = None,
    on_progress=None, runtime_config: Optional[dict] = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    if not STRM_OPERATION_LOCK.acquire(blocking=False):
        return {
            **_retry_result(trigger_type, requested=len(set(ids))),
            "ok": False, "error": "STRM 同步或重试任务正在运行",
        }
    try:
        return _retry_strm_failures_locked(
            ids, trigger_type, client=client, on_progress=on_progress,
            runtime_config=runtime_config, should_stop=should_stop,
        )
    finally:
        STRM_OPERATION_LOCK.release()


def retry_all_strm_failures(
    source_id: str,
    action: str,
    trigger_type: str,
    *,
    client: Optional[GuangYaClient] = None,
    on_progress=None,
    runtime_config: Optional[dict] = None,
    should_stop: Callable[[], bool] | None = None,
) -> dict:
    """在一次锁和一次来源扫描内重试当前筛选范围的全部失败项。"""
    if not STRM_OPERATION_LOCK.acquire(blocking=False):
        return {
            **_retry_result(trigger_type),
            "ok": False, "error": "STRM 同步或重试任务正在运行",
        }
    try:
        return _retry_strm_failures_locked(
            None, trigger_type, source_id=source_id, action=action,
            client=client, on_progress=on_progress,
            runtime_config=runtime_config, should_stop=should_stop,
        )
    finally:
        STRM_OPERATION_LOCK.release()


def clean_retired_strm_sources(
    active_source_ids: set[str], *,
    should_stop: Callable[[], bool] | None = None,
    active_ids_complete: bool = True,
    clean_empty_dirs: bool = True,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict:
    """清理已从配置移除的来源；仅删除可证明由 MediaFlux 生成的文件。"""
    active_ids = {item for item in active_source_ids if item}
    if not active_ids_complete:
        # 活跃来源集不完整时无法证明某个来源确已退役，必须整体保留。
        blocked = len(db.list_strm_retired_sources())
        if blocked:
            logger.warning(
                "活跃 STRM 来源集不完整，已保留全部退役来源 count=%s", blocked
            )
        return {
            "sources": blocked, "cleaned": 0, "index_cleaned": 0,
            "empty_dirs_cleaned": 0, "blocked": blocked, "removed_paths": [],
            "removed_dir_paths": [],
            "empty_dir_roots": [],
            "errors": (
                ["活跃来源集不完整，已跳过退役来源清理"] if blocked else []
            ),
            "stopped": False,
        }
    result: dict[str, Any] = {
        "sources": 0, "cleaned": 0, "index_cleaned": 0,
        "empty_dirs_cleaned": 0, "blocked": 0, "removed_paths": [],
        "removed_dir_paths": [], "empty_dir_roots": [],
        "errors": [], "stopped": False,
    }
    for retired in db.list_strm_retired_sources():
        if should_stop and should_stop():
            result["stopped"] = True
            break
        source_id = str(retired["source_id"] or "")
        if source_id in active_ids:
            db.delete_strm_retired_source(source_id)
            continue
        result["sources"] += 1
        root_text = str(retired["strm_root"] or "").strip()
        if not root_text and not db.get_strm_source_output_roots(source_id):
            error = "退役来源缺少原 STRM_ROOT，已安全保留"
            db.update_strm_retired_source_error(source_id, error)
            result["blocked"] += 1
            result["errors"].append(f"{source_id}: {error}")
            continue
        owned_root = Path(os.path.abspath(os.path.expanduser(root_text))) / STRM_SUBDIR if root_text else None
        video_key = f"guangya:{source_id}"
        namespaces = (video_key, f"guangya-meta:{source_id}")
        try:
            pending_takeovers = _recover_retired_video_takeovers(
                video_key, result, should_stop=should_stop, refresh_policy=refresh_policy,
            )
        except _STRMStopped as exc:
            result["stopped"] = True
            db.update_strm_retired_source_error(source_id, str(exc))
            break
        blocked = len(pending_takeovers)
        result["blocked"] += blocked
        result["errors"].extend(f"{source_id}: {takeover.paths[0]}: {exc}" for takeover, exc in pending_takeovers)
        if result["stopped"]:
            db.update_strm_retired_source_error(source_id, "旧目录刷新交接未完成，退役清理待重试")
            break
        pending_ids = {takeover.file_id for takeover, _ in pending_takeovers}
        for takeover, _ in pending_takeovers:
            pending_ids.update(takeover.conflicting_file_ids)
            pending_ids.update(str(row["file_id"]) for row in takeover.owners)
        pending_paths = {path for takeover, _ in pending_takeovers for path in takeover.paths}
        for namespace in namespaces:
            rows = strm_repo.list_strm_index(namespace)
            if namespace == video_key and pending_takeovers:
                rows = [row for row in rows if row["file_id"] not in pending_ids and row["strm_path"] not in pending_paths]
            cleanup = _remove_indexed_rows(
                namespace, rows, "",
                should_stop=should_stop, refresh_policy=refresh_policy,
            )
            result["cleaned"] += cleanup["cleaned"]
            result["index_cleaned"] += len(cleanup["removed_ids"])
            result["removed_paths"].extend(cleanup["removed_paths"])
            blocked += len(cleanup["errors"])
            result["blocked"] += len(cleanup["errors"])
            result["errors"].extend(f"{source_id}: {path}: {exc}" for path, exc in cleanup["errors"])
            if cleanup["stopped"]:
                result["stopped"] = True
                break
        recovery: dict[str, Any] = {"cleaned": 0, "metadata_cleaned": 0}
        if not result["stopped"]:
            for namespace in namespaces:
                # 来源已退役，不再要求新副本存活；只消费原根内的可信旧路径，
                # 继续复用全局归属、删除前指纹复核及刷新持久化后 ACK。
                recover_pending_paths(
                    namespace, "", recovery, valid_ids=set(),
                    should_stop=should_stop, on_refresh_paths=refresh_policy,
                )
                if recovery.get("stopped"):
                    result["stopped"] = True
                    break
        result["cleaned"] += recovery["cleaned"] + recovery["metadata_cleaned"]
        result["removed_paths"].extend(recovery.get("changed_strm_paths") or [])
        pending = int(recovery.get("recovery_pending", 0))
        blocked += pending
        result["blocked"] += pending
        result["errors"].extend(
            f"{source_id}: {error}" for error in recovery.get("error_samples") or []
        )
        if result["stopped"]:
            error = (
                "旧目录刷新交接未完成，退役清理待重试"
                if recovery.get("stop_stage") == "refresh-persist"
                else "服务停止，退役清理已安全中止"
            )
            db.update_strm_retired_source_error(source_id, error)
            break
        if blocked:
            error = f"仍有 {blocked} 个文件无法安全清理"
            db.update_strm_retired_source_error(source_id, error)
            continue
        db.delete_strm_retired_source(source_id, cleanup_complete=True)
        if owned_root is None:
            continue
        if clean_empty_dirs:
            empty_cleanup = clean_empty_strm_dirs(
                root_text, should_stop=should_stop, owned_root=owned_root,
            )
            result["empty_dirs_cleaned"] += int(
                empty_cleanup.get("empty_dirs_cleaned", 0) or 0
            )
            result["removed_dir_paths"].extend(
                list(empty_cleanup.get("removed_dir_paths") or [])
            )
            result["stopped"] = bool(result["stopped"]) or bool(
                empty_cleanup.get("stopped")
            )
        else:
            result["empty_dir_roots"].append(str(owned_root))
    result["removed_paths"] = list(dict.fromkeys(result["removed_paths"]))
    return result


def clean_empty_strm_dirs(
    strm_root: str,
    *,
    should_stop: Callable[[], bool] | None = None,
    owned_root: Path | None = None,
) -> dict:
    """整轮任务结束后自底向上清理一次共享 STRM 空目录。"""
    from app.modules.strm_recovery import _protected_adoption_dirs

    media_root = Path(strm_root).expanduser().resolve(strict=False) / STRM_SUBDIR
    root = owned_root or media_root
    if not root.is_dir() or root.absolute() != root.resolve(strict=False):
        return {"empty_dirs_cleaned": 0, "removed_dir_paths": [], "stopped": False}
    protected_dirs = _protected_adoption_dirs(media_root)
    empty_dirs = 0
    removed_dir_paths: list[str] = []
    stopped = False
    # os.walk(topdown=False) 原生提供后序遍历，避免先物化并排序整个目录树；
    # 百万级目录下内存保持常量级，停止请求也能在每个目录边界生效。
    for current, _dirs, _files in os.walk(root, topdown=False):
        directory = Path(current)
        if directory == root:
            continue
        if should_stop and should_stop():
            stopped = True
            break
        if protected_dirs and any(directory.is_relative_to(item) for item in protected_dirs):
            continue
        try:
            if not any(directory.iterdir()):
                directory.rmdir()
                empty_dirs += 1
                removed_dir_paths.append(str(directory))
        except OSError:
            continue
    return {
        "empty_dirs_cleaned": empty_dirs,
        "removed_dir_paths": removed_dir_paths,
        "stopped": stopped,
    }


def clean_invalid_strm(
    strm_root: str,
    client: Optional[GuangYaClient] = None,
    *,
    source_key: str = "",
    valid_ids: Optional[set[str]] = None,
    strm_only: bool = False,
    clean_empty_dirs: bool = True,
    should_stop: Callable[[], bool] | None = None,
    refresh_policy: StrmRefreshPolicy | None = None,
) -> dict:
    """基于持久化索引批量清理，不逐文件请求播放直链。"""
    if not source_key or valid_ids is None:
        logger.warning("STRM 清理缺少完整扫描上下文，已安全跳过")
        return {
            "cleaned": 0, "checked": 0, "empty_dirs_cleaned": 0,
            "skipped": True, "removed_paths": [], "removed_dir_paths": [],
        }

    rows = strm_repo.list_strm_index(source_key)
    if strm_only:
        rows = [
            row for row in rows
            if str(row["strm_path"] or "").lower().endswith(".strm")
        ]
    stale = [row for row in rows if row["file_id"] not in valid_ids]

    cleanup = _remove_indexed_rows(
        source_key, stale, strm_root, should_stop=should_stop, refresh_policy=refresh_policy,
    )
    blocked_paths = [path for path, _exc in cleanup["errors"]]
    cleaned, stopped = cleanup["cleaned"], cleanup["stopped"]

    empty_dirs = 0
    removed_dir_paths: list[str] = []
    if clean_empty_dirs and strm_root and not stopped and not blocked_paths:
        empty_cleanup = clean_empty_strm_dirs(strm_root, should_stop=should_stop)
        empty_dirs = int(empty_cleanup.get("empty_dirs_cleaned", 0) or 0)
        removed_dir_paths = list(empty_cleanup.get("removed_dir_paths") or [])
        stopped = bool(empty_cleanup.get("stopped"))
    logger.info(
        f"STRM 索引清理完成 source={source_key}: 检查={len(rows)} 清理={cleaned} 空目录={empty_dirs}"
    )
    return {
        "cleaned": cleaned,
        "checked": len(rows),
        "empty_dirs_cleaned": empty_dirs,
        "skipped": bool(blocked_paths) or stopped,
        "stopped": stopped,
        "unsafe_paths_count": cleanup["unsafe_paths_count"],
        "ownership_blocked": len(blocked_paths),
        "blocked_paths": blocked_paths,
        "errors": cleanup["errors"],
        "removed_paths": cleanup["removed_paths"],
        "removed_dir_paths": removed_dir_paths,
    }
