"""qB 路径到本机路径的跨平台安全映射。"""
from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Generator

if TYPE_CHECKING:
    from app.modules.local_media_models import LocalLibraryTarget, LocalMediaSource


class PathMappingError(ValueError):
    """路径无法安全映射。"""


LEGACY_SOURCE_PATH_ERROR = (
    "媒体来源仍使用已停用的 Windows/UNC 路径；请先在宿主机挂载目录，"
    "再把来源改为 /media/... 形式的 Docker 容器路径"
)


_DRIVE_RE = re.compile(r"^[A-Za-z]:/")
_WINDOWS_OR_UNC_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|[\\/]{2})")
CONFIGURED_LOCAL_QB_PROFILES = frozenset({"", "qb", "configured:qb", "default"})
LOCAL_ARCHIVE_MANUAL_ONLY = "该条目与已配置的归档目录重叠，请逐项手动预览并确认"


def is_windows_or_unc_path(raw_path: str) -> bool:
    """判断原始路径是否是 Windows 盘符或 UNC 形式。"""
    return bool(_WINDOWS_OR_UNC_RE.match((raw_path or "").strip()))


def require_container_absolute_path(raw_path: str | Path, *, label: str = "目录路径") -> Path:
    """返回 Docker 容器内绝对路径，并拒绝遗留 Windows/UNC 与相对路径。"""
    raw = str(raw_path or "").strip()
    if is_windows_or_unc_path(raw):
        raise PathMappingError(LEGACY_SOURCE_PATH_ERROR)
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise PathMappingError(f"{label}必须是 Docker 容器内绝对路径")
    return path


def normalize_qb_path(raw_path: str) -> str:
    """将 POSIX、Windows 和 UNC 路径归一为仅用于比较的斜杠形式。"""
    value = (raw_path or "").strip()
    if not value:
        raise PathMappingError("路径不能为空")
    if "\x00" in value:
        raise PathMappingError("路径包含 NUL 字符")
    value = value.replace("\\", "/")
    is_unc = value.startswith("//")
    if is_unc:
        value = "//" + re.sub(r"/+", "/", value[2:])
    else:
        value = re.sub(r"/+", "/", value)
    parts: list[str] = []
    prefix = ""
    remainder = value
    if is_unc:
        prefix, remainder = "//", value[2:]
    elif _DRIVE_RE.match(value):
        prefix, remainder = value[:3], value[3:]
    elif value.startswith("/"):
        prefix, remainder = "/", value[1:]
    for part in remainder.split("/"):
        if not part or part == ".":
            continue
        if part == "..":
            raise PathMappingError("路径不允许包含 ..")
        parts.append(part)
    if prefix == "//":
        if len(parts) < 2:
            raise PathMappingError("UNC 路径必须包含服务器和共享名")
        result = "//" + "/".join(parts)
    elif prefix:
        result = prefix + "/".join(parts)
    else:
        result = "/".join(parts)
    if result not in {"/", "//"}:
        result = result.rstrip("/")
    return result


def path_uses_casefold(value: str) -> bool:
    return value.startswith("//") or bool(_DRIVE_RE.match(value))


def normalized_path_parts(value: str) -> tuple[str, tuple[str, ...]]:
    """拆分规范化路径，避免 Unicode casefold 长度变化破坏后缀切片。"""
    if value.startswith("//"):
        anchor, remainder = "//", value[2:]
    elif _DRIVE_RE.match(value):
        anchor, remainder = value[:3], value[3:]
    elif value.startswith("/"):
        anchor, remainder = "/", value[1:]
    else:
        anchor, remainder = "", value
    return anchor, tuple(part for part in remainder.split("/") if part)


def qb_file_relative_to_content(save_path: str, content_path: str, filename: str) -> tuple[str, ...]:
    """qB 文件名相对 save_path，转换成已核验的 content_path 内部相对段。"""
    content = normalize_qb_path(content_path)
    content_anchor, content_parts = normalized_path_parts(content)
    save_anchor, save_parts = normalized_path_parts(normalize_qb_path(save_path))
    windows_style = path_uses_casefold(content)
    name_anchor, name_parts = normalized_path_parts(filename.replace("\\", "/") if windows_style else filename)
    if not save_anchor or name_anchor or not name_parts or "\x00" in filename or {".", ".."}.intersection(name_parts):
        raise PathMappingError("qB 文件清单路径无效")
    full_parts = save_parts + name_parts
    prefix = (save_anchor, *full_parts[:len(content_parts)])
    expected = (content_anchor, *content_parts)
    if windows_style:
        prefix = tuple(item.casefold() for item in prefix)
        expected = tuple(item.casefold() for item in expected)
    if prefix != expected:
        raise PathMappingError("qB 文件清单超出原种子的内容路径")
    return full_parts[len(content_parts):]


@dataclass(frozen=True)
class PathMapping:
    qb_prefix: str
    local_root: Path

    def __post_init__(self) -> None:
        normalized = normalize_qb_path(self.qb_prefix)
        if normalized in {"", "/", "//"}:
            raise PathMappingError("qB 路径前缀不能是文件系统根目录")
        object.__setattr__(self, "local_root", Path(self.local_root).expanduser())

    @cached_property
    def normalized_prefix(self) -> str:
        return normalize_qb_path(self.qb_prefix)

    @cached_property
    def comparison_prefix(self) -> str:
        value = self.normalized_prefix
        return value.casefold() if path_uses_casefold(value) else value

    def matches(self, value: str) -> bool:
        normalized = normalize_qb_path(value)
        candidate = normalized.casefold() if path_uses_casefold(self.normalized_prefix) else normalized
        prefix = self.comparison_prefix.rstrip("/")
        return candidate == prefix or candidate.startswith(prefix + "/")

    def relative_parts(self, value: str) -> tuple[str, ...]:
        normalized = normalize_qb_path(value)
        if not self.matches(normalized):
            raise PathMappingError("路径不匹配 qB 前缀")
        prefix_anchor, prefix_parts = normalized_path_parts(self.normalized_prefix)
        value_anchor, value_parts = normalized_path_parts(normalized)
        windows_style = path_uses_casefold(self.normalized_prefix)
        value_prefix = value_parts[:len(prefix_parts)]
        if windows_style:
            value_anchor = value_anchor.casefold()
            prefix_anchor = prefix_anchor.casefold()
            value_prefix = tuple(part.casefold() for part in value_prefix)
            prefix_parts = tuple(part.casefold() for part in prefix_parts)
        if value_anchor != prefix_anchor or value_prefix != prefix_parts:
            raise PathMappingError("路径不匹配 qB 前缀")
        parts = value_parts[len(prefix_parts):]
        if any(part in {".", ".."} for part in parts):
            raise PathMappingError("路径包含非法相对段")
        return parts


def in_place_source_roots(
    sources: Iterable[LocalMediaSource], targets: Iterable[LocalLibraryTarget],
) -> dict[int, Path]:
    roots = {source.id: Path(source.local_root) for source in sources}
    in_place = {}
    for target in targets:
        root = roots.get(target.source_id)
        if root is not None and (in_place_root := target.in_place_root(root)) is not None:
            in_place[target.source_id] = in_place_root
    return in_place


def configured_local_roots(paths: Iterable[str]) -> frozenset[Path]:
    """本地配置的声明路径与实际路径均属于保护范围。"""
    roots: set[Path] = set()
    for value in paths:
        try:
            root = require_container_absolute_path(value)
        except PathMappingError:
            continue  # 旧 Windows/UNC 来源不能指向容器内条目。
        roots.add(root)
        try:
            roots.add(root.resolve())
        except (OSError, RuntimeError):
            pass  # 仍保护声明位置，尤其是暂时离线的旧挂载。
    return frozenset(roots)


def overlaps_local_root(path: str | Path, roots: Collection[Path]) -> bool:
    if not roots:
        return False
    selected = Path(path).resolve()
    return any(selected.is_relative_to(root) or root.is_relative_to(selected) for root in roots)


@contextmanager
def local_media_roots_guard() -> Generator[None, None, None]:
    """与媒体库映射配置共用锁；文件写入可能已持 qB 锁，无需全局配置锁。"""
    from app.modules.process_lock import CrossProcessLock

    lock = CrossProcessLock("media-library-mappings")
    if not lock.acquire():
        raise PathMappingError("媒体库目录正在更新，请稍后重试")
    try:
        yield
    finally:
        lock.release()


def qb_import_sources(
    sources: Iterable[LocalMediaSource], in_place_sources: Collection[int],
) -> list[LocalMediaSource]:
    return [source for source in sources if (source.enabled or source.id in in_place_sources)
            and source.qb_profile in CONFIGURED_LOCAL_QB_PROFILES]


def qb_source_mappings(
    content_path: str, save_path: str, sources: Iterable[LocalMediaSource], *, in_place_sources: Collection[int],
) -> tuple[dict[int, PathMapping], bool]:
    """返回声明映射，只有全部来源均未声明该路径时才推断旧挂载。"""
    declared: dict[int, PathMapping] = {}
    inferred: dict[int, PathMapping] = {}
    for source in sources:
        explicit = source.qb_path_prefix.strip()
        inferred_prefix = save_path if not explicit and source.id not in in_place_sources else ""
        for mappings, prefix in ((declared, explicit or source.local_root.strip()), (inferred, inferred_prefix)):
            if not prefix:
                continue
            try:
                mapping = PathMapping(prefix, Path(source.local_root))
                if not mapping.matches(content_path):
                    continue
            except PathMappingError:
                continue
            mappings[source.id] = mapping
            break
    return (declared, False) if declared else (inferred, True)


def strongest_qb_source_mappings(
    content_path: str, save_path: str, sources: Iterable[LocalMediaSource], *, in_place_sources: Collection[int],
) -> dict[int, PathMapping]:
    """自动接管在同等级映射中取最长前缀，并保留并列来源。"""
    mappings, _ = qb_source_mappings(content_path, save_path, sources, in_place_sources=in_place_sources)
    longest = max((len(mapping.comparison_prefix) for mapping in mappings.values()), default=0)
    return {source_id: mapping for source_id, mapping in mappings.items() if len(mapping.comparison_prefix) == longest}


def _reject_unsafe_parts(path: PurePath) -> None:
    if any(part == ".." for part in path.parts):
        raise PathMappingError("路径不允许包含 ..")
    if "\x00" in str(path):
        raise PathMappingError("路径包含 NUL 字符")


def _is_symlink_or_junction(path: Path) -> bool:
    try:
        return path.is_symlink() or path.is_junction()
    except OSError:
        # Python 3.13 对 EACCES 等错误会抛出；无法 lstat 时与 3.14 一样不判定为链接。
        return False


def assert_within(path: Path, root: Path, *, reject_symlinks: bool = True) -> Path:
    """解析并确认 path 位于 root 内；默认拒绝路径链上的符号链接。"""
    raw_path = Path(path).expanduser().absolute()
    raw_root = Path(root).expanduser().absolute()
    _reject_unsafe_parts(raw_path)
    _reject_unsafe_parts(raw_root)
    if reject_symlinks and _is_symlink_or_junction(raw_root):
        raise PathMappingError("允许根目录不能是符号链接")
    resolved_root = raw_root.resolve(strict=False)
    if reject_symlinks:
        # 路径解析会抹去指向根内其他条目的链接，必须沿声明的路径逐段检查。
        current = raw_root if raw_path.is_relative_to(raw_root) else resolved_root
        try:
            relative = raw_path.relative_to(current)
        except ValueError as exc:
            raise PathMappingError("路径超出允许根目录") from exc
        for part in relative.parts:
            current = current / part
            if _is_symlink_or_junction(current):
                raise PathMappingError("路径链包含符号链接")
    resolved_path = raw_path.resolve(strict=False)
    if not resolved_path.is_relative_to(resolved_root):
        raise PathMappingError("路径超出允许根目录")
    return resolved_path


def validate_source_target_roots(
    source_root: Path, target_roots: Iterable[Path], *, allow_same_root: bool = False,
) -> None:
    """拒绝符号链接根和父子目录重叠，只能显式放行单目标同根。"""
    declared_source = Path(source_root).expanduser()
    source = assert_within(declared_source, declared_source)
    roots = tuple(target_roots)
    for target_root in roots:
        declared_target = Path(target_root).expanduser()
        target = assert_within(declared_target, declared_target)
        if source == target:
            if not allow_same_root:
                raise PathMappingError("来源目录与媒体库目标不能相同")
            if len(roots) != 1:
                raise PathMappingError("同根整理只能配置一个归档目标")
        if source in target.parents or target in source.parents:
            raise PathMappingError("来源目录与媒体库目标不能递归包含")
