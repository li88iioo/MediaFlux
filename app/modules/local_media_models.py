"""本地媒体自动整理的持久化模型与状态约束。"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Mapping, NamedTuple

if TYPE_CHECKING:
    from app.clients.qbittorrent import TorrentTask


def qb_torrent_identity(torrent: TorrentTask, downloader_url: object) -> str:
    """绑定实际读到的下载器、种子和原始内容路径，不持久化连接地址。"""
    url = downloader_url.strip().rstrip("/") if isinstance(downloader_url, str) else ""
    content_path = (torrent.content_path or "").strip()
    torrent_hash = (torrent.hash or "").strip().lower()
    if not (url and content_path and torrent_hash) or type(torrent.added_on) is not int or torrent.added_on <= 0:
        return ""
    evidence = json.dumps((url, torrent_hash, content_path, torrent.added_on), ensure_ascii=False)
    return hashlib.sha256(evidence.encode("utf-8")).hexdigest()


def qb_endpoint_fingerprint(downloader_url: object) -> str:
    url = downloader_url.strip().rstrip("/") if isinstance(downloader_url, str) else ""
    return hashlib.sha256(url.encode()).hexdigest() if url else ""


class QBTrackingIdentities(NamedTuple):
    endpoint: str = ""
    instance: str = ""
    full: str = ""
    submission: str = ""

    @property
    def strongest(self) -> str:
        return self.full or self.instance or self.endpoint


def qb_submission_identity(tag: str, downloader_url: str) -> str:
    fingerprint = qb_endpoint_fingerprint(downloader_url) if tag else ""
    return f"submission:{fingerprint}:{tag}" if fingerprint else ""


def qb_tracking_identities(torrent: TorrentTask | None, downloader_url: str) -> QBTrackingIdentities:
    """按证据强度绑定投递端、种子实例和稳定内容路径。跟踪只能强化已有绑定。"""
    fingerprint = qb_endpoint_fingerprint(downloader_url)
    if not fingerprint:
        return QBTrackingIdentities()
    endpoint = "endpoint:" + fingerprint
    tag = getattr(torrent, "submission_tag", "")
    submission = f"submission:{fingerprint}:{tag}" if isinstance(tag, str) and tag else ""
    if torrent is None or type(getattr(torrent, "added_on", None)) is not int or torrent.added_on <= 0:
        return QBTrackingIdentities(endpoint, submission=submission)
    instance = json.dumps((fingerprint, torrent.hash.strip().lower(), torrent.added_on))
    instance_id = "instance:" + hashlib.sha256(instance.encode()).hexdigest()
    # 获取磁力元数据时 qB 可能暂以哈希作为文件名。
    if not getattr(torrent, "content_path", "") or str(getattr(torrent, "state", "")).casefold() in {"metadl", "forcedmetadl"}:
        return QBTrackingIdentities(endpoint, instance_id, submission=submission)
    return QBTrackingIdentities(endpoint, instance_id, qb_torrent_identity(torrent, downloader_url), submission)


LocalTaskStatus = Literal[
    "waiting_stable",
    "recognizing",
    "requires_manual",
    "planned",
    "moving",
    "verifying",
    "refreshing",
    "completed",
    "rolling_back",
    "failed",
]

LOCAL_TASK_STATUSES: frozenset[str] = frozenset(
    {
        "waiting_stable",
        "recognizing",
        "requires_manual",
        "planned",
        "moving",
        "verifying",
        "refreshing",
        "completed",
        "rolling_back",
        "failed",
    }
)
LOCAL_BUSY_TASK_STATUSES: frozenset[str] = frozenset(
    {
        "waiting_stable",
        "recognizing",
        "planned",
        "moving",
        "verifying",
        "refreshing",
        "rolling_back",
    }
)
LOCAL_MEDIA_CATEGORIES: frozenset[str] = frozenset(
    {"default", "movie", "tv", "anime", "documentary", "variety", "concert", "kids"}
)
LOCAL_MEDIA_TRIGGERS: frozenset[str] = frozenset({"qb_completed", "scan", "manual"})
LOCAL_ARCHIVED_QB_HASH_FIELD = "local_media_archived_qb_hash"
LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD = "local_media_archive_receipt"


def linked_local_media_task_id(target: object) -> int | None:
    """解析下载单保存的本地任务引用，范围与 SQLite 主键一致。"""
    if not isinstance(target, str) or not target.startswith("local-media-task:"):
        return None
    suffix = target.removeprefix("local-media-task:")
    if len(suffix) > 19 or not suffix.isascii() or not suffix.isdigit() or suffix.startswith("0"):
        return None
    task_id = int(suffix)
    return task_id if task_id < 2**63 else None


def archived_qb_hash(rules_snapshot: str) -> str:
    if LOCAL_ARCHIVED_QB_HASH_FIELD in rules_snapshot:
        return str(json.loads(rules_snapshot).get(LOCAL_ARCHIVED_QB_HASH_FIELD) or "")
    return ""


MANUAL_SCAN_TOKEN_PREFIX = "manual-scan:"
SILENT_MANUAL_SCAN_TOKEN_PREFIX = "silent-manual-scan:"


def renew_local_media_operation_token(previous: str = "") -> str:
    """更换 attempt 身份但保留显式手动扫描的准入和静默语义。"""
    token = (previous or "")
    prefix = next((
        value for value in (MANUAL_SCAN_TOKEN_PREFIX, SILENT_MANUAL_SCAN_TOKEN_PREFIX)
        if token.startswith(value)
    ), "")
    return prefix + uuid.uuid4().hex


def canonical_local_media_content_path(value: str | Path) -> str:
    """返回跨入口一致的本地媒体任务路径身份。

    任务准入和调度路径锁必须使用同一套规则；新任务只保存这个规范值，
    旧数据库中的非规范路径则在再次准入时按此规则比较。
    """
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("本地媒体任务路径不能为空")
    if "\x00" in raw:
        raise ValueError("本地媒体任务路径包含非法字符")
    try:
        resolved = Path(raw).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ValueError("本地媒体任务路径无法规范化") from exc
    return os.path.normcase(os.path.normpath(str(resolved)))


def local_media_paths_overlap(first: str | Path, second: str | Path) -> bool:
    """判断两个本地媒体任务路径是否覆盖同一文件树范围。"""
    left = Path(canonical_local_media_content_path(first))
    right = Path(canonical_local_media_content_path(second))
    return left == right or left in right.parents or right in left.parents


def _value(row: Mapping[str, Any], key: str, default: Any = "") -> Any:
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return default if value is None else value


@dataclass(frozen=True)
class LocalMediaSource:
    id: int
    owner: str
    name: str
    qb_profile: str
    qb_path_prefix: str
    local_root: str
    enabled: bool
    stable_seconds: int
    scan_enabled: bool
    scan_interval_minutes: int
    media_type: str
    mode: str
    created_at: str
    updated_at: str
    smb_user: str = ""
    smb_pass: str = ""

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "LocalMediaSource":
        return cls(
            id=int(row["id"]), owner=str(row["owner"]), name=str(row["name"]),
            qb_profile=str(_value(row, "qb_profile")),
            qb_path_prefix=str(_value(row, "qb_path_prefix")),
            local_root=str(row["local_root"]), enabled=bool(row["enabled"]),
            stable_seconds=int(_value(row, "stable_seconds", 0)),
            scan_enabled=bool(_value(row, "scan_enabled", 0)),
            scan_interval_minutes=int(_value(row, "scan_interval_minutes", 10)),
            media_type=str(_value(row, "media_type", "auto")),
            mode=str(_value(row, "mode", "move")),
            created_at=str(row["created_at"]), updated_at=str(_value(row, "updated_at")),
            smb_user=str(_value(row, "smb_user", "")),
            smb_pass=str(_value(row, "smb_pass", "")),
        )


@dataclass(frozen=True)
class LocalLibraryTarget:
    id: int
    source_id: int
    owner: str
    category: str
    path: str
    provider: str
    library_id: str
    library_name: str
    server_path: str
    created_at: str
    updated_at: str

    def in_place_root(self, source_root: Path) -> Path | None:
        """返回手动原地归档共用的根。旧的非容器路径交由来源校验处理。"""
        target = Path(self.path)
        if not source_root.is_absolute() or not target.is_absolute():
            return None
        try:
            root = source_root.resolve()
            return root if root == target.resolve() else None
        except (OSError, RuntimeError):
            return None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "LocalLibraryTarget":
        return cls(
            id=int(row["id"]), source_id=int(row["source_id"]), owner=str(row["owner"]),
            category=str(row["category"]), path=str(row["path"]),
            provider=str(_value(row, "provider")), library_id=str(_value(row, "library_id")),
            library_name=str(_value(row, "library_name")),
            server_path=str(_value(row, "server_path")),
            created_at=str(row["created_at"]), updated_at=str(_value(row, "updated_at")),
        )


@dataclass(frozen=True)
class LocalMediaTask:
    id: int
    owner: str
    source_id: int
    qb_hash: str
    content_path: str
    trigger: str
    status: LocalTaskStatus
    operation_token: str
    snapshot_digest: str
    rules_snapshot: str
    recognition_summary: str
    tmdb_id: str
    media_type: str
    season_override: int | None
    episode_override: int | None
    numbering_mode: str
    title: str
    year: str
    attempts: int
    version: int
    error: str
    warning: str
    confirmation_actor: str
    stable_since: str
    created_at: str
    updated_at: str
    completed_at: str
    qb_identity: str = ""
    qb_binding_released: bool = False

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "LocalMediaTask":
        rules_snapshot = str(_value(row, "rules_snapshot"))
        qb_hash = str(_value(row, "qb_hash"))
        historical_hash = archived_qb_hash(rules_snapshot) if not qb_hash else ""
        return cls(
            id=int(row["id"]), owner=str(row["owner"]), source_id=int(row["source_id"]),
            qb_hash=qb_hash or historical_hash, content_path=str(row["content_path"]),
            trigger=str(row["trigger"]), status=str(row["status"]),  # type: ignore[arg-type]
            operation_token=str(row["operation_token"]), snapshot_digest=str(_value(row, "snapshot_digest")),
            rules_snapshot=rules_snapshot,
            recognition_summary=str(_value(row, "recognition_summary")),
            tmdb_id=str(_value(row, "tmdb_id")), media_type=str(_value(row, "media_type")),
            season_override=(
                None if _value(row, "season_override", None) is None
                else int(_value(row, "season_override"))
            ),
            episode_override=(
                None if _value(row, "episode_override", None) is None
                else int(_value(row, "episode_override"))
            ),
            numbering_mode=str(_value(row, "numbering_mode", "auto") or "auto"),
            title=str(_value(row, "title")), year=str(_value(row, "year")),
            attempts=int(_value(row, "attempts", 0)),
            version=int(_value(row, "version", 1)), error=str(_value(row, "error")),
            warning=str(_value(row, "warning")),
            confirmation_actor=str(_value(row, "confirmation_actor")),
            stable_since=str(_value(row, "stable_since")),
            created_at=str(row["created_at"]), updated_at=str(_value(row, "updated_at")),
            completed_at=str(_value(row, "completed_at")), qb_identity=str(_value(row, "qb_identity")),
            qb_binding_released=bool(historical_hash),
        )
