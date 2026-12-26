"""本地媒体检查、识别预览和移动编排服务。"""
from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections import Counter, OrderedDict
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import asdict, dataclass, field, replace
from functools import wraps
from pathlib import Path
from typing import Any

from app import config
from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.clients.guangya import GuangYaFile
from app.clients.qbittorrent import QBFileSelection, TorrentTask, close_qbittorrent_client, is_qb_torrent_complete
from app.logger import get_logger
from app.modules.directory_media import (
    DirectoryInspection,
    DirectoryMediaInspector,
    MediaSnapshot,
    _VideoIdentity,
)
from app.modules.directory_scrape import DirectoryScrapeService, FixedMatchScraper
from app.modules.directory_scrape_errors import DirectoryScrapeRequestError
from app.modules.episode_mapping import NUMBERING_MODES, normalize_numbering_mode
from app.modules.local_media_candidates import (
    TRASH_CONFIGURED_ROOT_ERROR,
    contains_configured_root,
    move_candidate_to_trash,
    preview_candidate_trash,
)
from app.modules.local_media_cleanup import (
    CleanupCandidate,
    classify_cleanup_items,
    delete_cleanup_items,
    split_media_videos,
)
from app.modules.local_media_models import (
    LOCAL_ARCHIVED_QB_HASH_FIELD,
    LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD,
    LOCAL_MEDIA_CATEGORIES,
    LocalLibraryTarget,
    LocalMediaSource,
    LocalMediaTask,
    canonical_local_media_content_path,
    local_media_paths_overlap,
    qb_endpoint_fingerprint,
    qb_torrent_identity,
)
from app.modules.local_media_outcomes import (
    LOCAL_CONFLICT_SKIP_PREFIX,
    LOCAL_PREVIEW_WARNING,
    LOCAL_REFRESH_NO_TARGET,
    QB_CLEANUP_WARNING,
    QB_REMOVAL_UNCONFIRMED,
    can_retry_qb_retirement,
    local_media_qb_cleanup_warning,
)
from app.modules.local_media_recognition_summary import (
    build_recognition_summary,
    serialize_recognition_summary,
)
from app.modules.local_media_recognition_summary import (
    infer_recognition_summary as infer_local_recognition_summary,
)
from app.modules.local_media_sidecars import InPlaceVideoPlacement, plan_in_place_sidecars
from app.modules.local_move_transaction import (
    LocalMoveTransaction,
    MovedItem,
    MoveTransactionResult,
)
from app.modules.local_path_mapping import (
    CONFIGURED_LOCAL_QB_PROFILES,
    LOCAL_ARCHIVE_MANUAL_ONLY,
    PathMappingError,
    assert_within,
    configured_local_roots,
    in_place_source_roots,
    local_media_roots_guard,
    require_container_absolute_path,
    is_windows_or_unc_path,
    normalize_qb_path,
    overlaps_local_root,
    qb_file_relative_to_content,
    qb_import_sources,
    qb_source_mappings,
    strongest_qb_source_mappings,
    validate_source_target_roots,
)
from app.modules.local_storage import (
    LocalContentChanged,
    LocalFileSnapshot,
    LocalFilesystemAdapter,
    LocalSiblingScanBatch,
    LocalStorageError,
    snapshot_digest,
)
from app.modules.media_probe import MediaProfile, ProbeBudget, probe_local_media_profile
from app.modules.media_server_path_mapping import (
    MediaServerPathMapping,
)
from app.modules.organize import (
    OrganizePlan,
    Organizer,
    OrganizeRules,
    enforce_fixed_organize_rules,
)
from app.modules.organize_postprocess import media_role
from app.modules.organize_scan import OrganizeScanResult, ScannedVideo
from app.modules.process_lock import CrossProcessLock
from app.modules.qb_control import qb_control_write_lease
from app.modules.scraper import MatchResult, TMDBScraper, strip_staging_directory_prefix
from app.modules.special_media import (
    is_special_media_name,
    is_special_path,
    special_parent_context,
)

logger = get_logger(__name__)

# 目标库存读取、冲突仲裁和文件提交必须是一个跨入口原子区间。Web、TG、
# 调度器以及多 ASGI 进程共同使用同一把锁；底层移动事务仍保留自己的
# fail-fast 锁，二者名称不同，不会发生递归锁死。
_LOCAL_MEDIA_PIPELINE_WRITE_LOCK = CrossProcessLock("local-media-pipeline-write")


@contextmanager
def _local_media_write_lease():
    if not _LOCAL_MEDIA_PIPELINE_WRITE_LOCK.acquire(blocking=True):  # pragma: no cover
        raise LocalMediaServiceError("本地媒体写入队列暂不可用，请稍后重试")
    try:
        yield
    finally:
        _LOCAL_MEDIA_PIPELINE_WRITE_LOCK.release()


_SERVER_ONLY_RULE_FIELDS = {
    "nsfw_enabled",
    "nsfw_source_ids",
    "nsfw_exclusive",
    "nsfw_metatube_endpoint",
    "nsfw_metatube_token",
    "nsfw_category_name",
    "nsfw_strip_domains",
    "nsfw_timeout_seconds",
}
_LOCAL_PROBE_SNAPSHOT_FIELD = "local_media_probe"
_LOCAL_PREVIEW_CANDIDATE_FIELD = "local_media_preview_candidate"
_QB_STOPPED_COMPLETE_STATES = {"pausedup", "stoppedup"}
_QB_STOP_WAIT_SECONDS = 5.0
_QB_STOP_POLL_SECONDS = 0.25


def public_local_media_rules_snapshot(snapshot: str) -> str:
    private_fields = (_LOCAL_PROBE_SNAPSHOT_FIELD, _LOCAL_PREVIEW_CANDIDATE_FIELD,
                      LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD, LOCAL_ARCHIVED_QB_HASH_FIELD)
    if not any(key in snapshot for key in private_fields):
        return snapshot
    try:
        rules = json.loads(snapshot)
    except ValueError:
        return snapshot
    if isinstance(rules, dict):
        for key in private_fields:
            rules.pop(key, None)
        return json.dumps(rules, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return snapshot


def local_media_probe_evidence(rules_snapshot: str) -> dict[str, Any] | None:
    return json.loads(rules_snapshot).get(_LOCAL_PROBE_SNAPSHOT_FIELD) if rules_snapshot else None


def public_local_media_preview(preview: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in preview.items() if not key.startswith("_")}
    if "rules_snapshot" in result:
        result["rules_snapshot"] = public_local_media_rules_snapshot(result["rules_snapshot"])
    return result


class LocalMediaServiceError(RuntimeError):
    """可安全显示的本地媒体业务错误。"""


class LocalMediaPostMoveError(LocalMediaServiceError):
    """不可逆整理步骤已提交或回滚不完整；上层必须保持人工核验语义。"""

    requires_manual = True


class _LocalQBWriteBlocked(LocalMediaServiceError):
    """源文件和下载任务保持原位，等 qB 状态可核对后重试整理。"""


class _QBRemovalUnconfirmed(LocalMediaServiceError):
    """移除请求已受理，原任务尚未核实消失。"""


@dataclass(frozen=True)
class LocalMovePlan:
    source: LocalFileSnapshot
    target: Path
    role: str
    media_group: str
    action: str = "move"
    note: str = ""
    provider: str = ""
    library_id: str = ""
    library_name: str = ""
    local_target_root: str = ""
    server_path: str = ""
    expected_target_identity: tuple[int, int, int, int] | None = None
    retire_target: Path | None = None
    expected_retire_identity: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class _SourceProbeSnapshot:
    source_digest: str
    profiles: dict[str, MediaProfile]


@dataclass(frozen=True)
class _LocalArchiveReceipt:
    operation_token: str
    published: dict[str, tuple[int, int, int, int]]
    cleanup_candidates: list[CleanupCandidate]
    warnings: list[str]
    directory: bool
    qb_endpoint: str
    file_status: str


@dataclass(frozen=True)
class _QBOwnedFiles:
    task_id: int
    identity: str
    paths: frozenset[Path]


@dataclass
class _QBProtectedPaths:
    downloading: set[Path] = field(default_factory=set)
    completed: set[Path] = field(default_factory=set)

    def update(self, other: _QBProtectedPaths) -> None:
        self.downloading.update(other.downloading)
        self.completed.update(other.completed)


@dataclass
class _Inspection:
    owner: str
    source_id: int
    root: Path
    selected_path: Path
    snapshots: list[LocalFileSnapshot]
    digest: str
    created_at: float
    media_type: str = "movie"
    manual_task: dict[str, Any] | None = None
    qb_files: _QBOwnedFiles | None = None


class _InspectionStore:
    def __init__(
        self,
        ttl_seconds: int = 1800,
        *,
        max_records: int = 64,
        max_snapshot_entries: int = 40_000,
    ) -> None:
        self.ttl_seconds = max(1, ttl_seconds)
        self.max_records = max(1, max_records)
        self.max_snapshot_entries = max(1, max_snapshot_entries)
        self._records: OrderedDict[str, _Inspection] = OrderedDict()
        self._scope_ids: dict[tuple[str, int, str, int | None], str] = {}
        self._snapshot_entries = 0
        self._lock = threading.RLock()

    @staticmethod
    def _scope_key(record: _Inspection) -> tuple[str, int, str, int | None]:
        return (
            record.owner,
            record.source_id,
            str(record.selected_path),
            record.qb_files.task_id if record.qb_files else None,
        )

    def _remove_locked(self, inspection_id: str) -> _Inspection | None:
        record = self._records.pop(inspection_id, None)
        if record is None:
            return None
        self._snapshot_entries = max(
            0, self._snapshot_entries - len(record.snapshots)
        )
        scope_key = self._scope_key(record)
        if self._scope_ids.get(scope_key) == inspection_id:
            self._scope_ids.pop(scope_key, None)
        return record

    def put(self, record: _Inspection) -> str:
        snapshot_count = len(record.snapshots)
        if snapshot_count > self.max_snapshot_entries:
            raise LocalMediaServiceError("检查结果过大，请缩小目录范围后重试")
        inspection_id = uuid.uuid4().hex
        with self._lock:
            self._prune_locked()
            previous_id = self._scope_ids.get(self._scope_key(record))
            if previous_id:
                self._remove_locked(previous_id)
            self._records[inspection_id] = record
            self._scope_ids[self._scope_key(record)] = inspection_id
            self._snapshot_entries += snapshot_count
            while (
                len(self._records) > self.max_records
                or self._snapshot_entries > self.max_snapshot_entries
            ):
                oldest_id = next(iter(self._records))
                self._remove_locked(oldest_id)
        return inspection_id

    def get(self, owner: str, inspection_id: str) -> _Inspection:
        with self._lock:
            self._prune_locked()
            normalized_id = inspection_id
            record = self._records.get(normalized_id)
            if record is None or record.owner != owner:
                raise LocalMediaServiceError("检查记录不存在或已过期")
            self._records.move_to_end(normalized_id)
            return record

    def discard(self, owner: str, inspection_id: str) -> bool:
        with self._lock:
            self._prune_locked()
            normalized_id = inspection_id
            record = self._records.get(normalized_id)
            if record is None or record.owner != owner:
                return False
            self._remove_locked(normalized_id)
            return True

    def consume(self, owner: str, inspection_id: str) -> _Inspection:
        with self._lock:
            self._prune_locked()
            normalized_id = inspection_id
            record = self._records.get(normalized_id)
            if record is None or record.owner != owner:
                raise LocalMediaServiceError("检查记录不存在或已过期")
            consumed = self._remove_locked(normalized_id)
            assert consumed is not None
            return consumed

    def _prune_locked(self) -> None:
        deadline = time.time() - self.ttl_seconds
        expired = [
            key for key, value in self._records.items()
            if value.created_at < deadline
        ]
        for key in expired:
            self._remove_locked(key)


_CATEGORY_KEYS = {
    "电影": "movie",
    "剧集": "tv",
    "动漫": "anime",
    "纪录片": "documentary",
    "综艺": "variety",
    "演唱会": "concert",
    "儿童节目": "kids",
}
_CATEGORY_LABELS = {key: label for label, key in _CATEGORY_KEYS.items()}
_IN_PLACE_PREVIEW_REQUIRED = "原地整理需要重新检查并确认当前条目的文件计划"
_ALREADY_IN_PLACE = "文件已归位，无需移动"


def _local_media_operation(method):
    """把公开业务入口纳入服务生命周期，嵌套调用复用外层 lease。"""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self.operation_lease():
            return method(self, *args, **kwargs)

    return guarded


LOCAL_MEDIA_RUNTIME_KEYS = (
    "TMDB_API_KEY", "TMDB_API_URL", "TMDB_MATCH_MODE", "PROXY_URL",
)


class LocalMediaService:
    def __init__(
        self,
        scraper: TMDBScraper | None = None,
        *,
        inspection_store: _InspectionStore | None = None,
    ) -> None:
        self._owns_scraper = scraper is None
        self._closed = False
        self._closing = False
        self._scraper_closed = not self._owns_scraper
        self._close_call_lock = threading.Lock()
        self._lifecycle_condition = threading.Condition(threading.Lock())
        self._active_operations = 0
        self._operation_depth = threading.local()
        self._operation_lock = threading.RLock()
        # 与配置发布共用锁，保证 Key、端点、代理和模式来自同一次读取。
        with config._lock:
            self._runtime_config: dict[str, str] | None = config.get_many(LOCAL_MEDIA_RUNTIME_KEYS)
            self.scraper = scraper or TMDBScraper()
            self.organizer = Organizer(local_only=True, scraper=self.scraper)
        self.inspections = inspection_store or _InspectionStore()
        self._sibling_scan_batch = LocalSiblingScanBatch()

    def reload_config(self) -> bool:
        """只在空闲边界替换自有识别器；在途操作继续使用原实例。"""
        # 与 close 同序；不能持配置锁等待服务关闭锁。
        with self._close_call_lock, self._lifecycle_condition:
            if self._closed or self._closing:
                return False
            values = config.get_many(LOCAL_MEDIA_RUNTIME_KEYS)
            if not self._owns_scraper or values == self._runtime_config:
                return True
            if self._active_operations:
                return False
            # 关闭或构造失败后仍须重试，不能把半关闭的旧实例当作可用配置。
            self._runtime_config = None
            if self.organizer.close() is not True:
                return False
            if not self._scraper_closed:
                self._scraper_closed = self.scraper.close() is True
            if not self._scraper_closed:
                return False
            with config._lock:
                # 关闭期间配置可能再次发布，构造时重读最新完整配置。
                values = config.get_many(LOCAL_MEDIA_RUNTIME_KEYS)
                scraper = TMDBScraper()
                try:
                    organizer = Organizer(local_only=True, scraper=scraper)
                except BaseException:
                    scraper.close()
                    raise
                self.scraper, self.organizer = scraper, organizer
                self._scraper_closed = False
                self._runtime_config = values
            return True

    def parallel_planning_safe(self) -> bool:
        """仅默认 TMDB Scraper 声明可共享缓存并发规划。"""
        closed, closing, _active = self._lifecycle_state()
        return not closed and not closing and type(self.scraper) is TMDBScraper

    def create_planning_worker(self) -> "LocalMediaService":
        """创建拥有独立 Organizer/检查仓的只读规划服务。"""
        if not self.parallel_planning_safe():
            raise LocalMediaServiceError("当前本地媒体识别器不支持并行规划")
        worker = LocalMediaService(scraper=self.scraper)
        # 只共享受锁保护的短批次目录名称，检查仓与文件身份仍由 Worker 独享。
        worker._sibling_scan_batch = self._sibling_scan_batch
        # Organizer 与光鸭组级并行保持同一契约：只共享强制详情刷新去重状态，
        # 其余 Organizer 任务缓存、ProbeBudget 和目标库存均由 Worker 独享。
        worker.organizer._forced_detail_refreshes = (
            self.organizer._forced_detail_refreshes
        )
        worker.organizer._forced_detail_refresh_lock = (
            self.organizer._forced_detail_refresh_lock
        )
        return worker

    @contextmanager
    def operation_lease(self):
        """公开操作和共享识别器的规划批次使用同一 lease，嵌套调用不换代。"""
        depth = int(getattr(self._operation_depth, "value", 0) or 0)
        if depth:
            self._operation_depth.value = depth + 1
            try:
                yield
            finally:
                self._operation_depth.value = depth
            return

        if not self.reload_config():
            raise LocalMediaServiceError("本地媒体服务正在关闭或切换配置，请稍后重试")
        with self._lifecycle_condition:
            if self._closed or self._closing:
                raise LocalMediaServiceError("本地媒体服务正在关闭，请稍后重试")
            self._active_operations += 1
        self._operation_depth.value = 1
        try:
            yield
        finally:
            try:
                del self._operation_depth.value
            except AttributeError:
                pass
            with self._lifecycle_condition:
                self._active_operations -= 1
                finish_close = (
                    self._active_operations == 0
                    and self._closing
                    and not self._closed
                )
                self._lifecycle_condition.notify_all()
            if finish_close:
                self.close()

    def _lifecycle_state(self) -> tuple[bool, bool, int]:
        with self._lifecycle_condition:
            return self._closed, self._closing, self._active_operations

    def close(self) -> bool:
        """幂等释放服务资源；在途业务完成前不抢先关闭底层客户端。"""
        with self._close_call_lock:
            with self._lifecycle_condition:
                if self._closed:
                    return True
                self._closing = True
                if self._active_operations:
                    return False

            with self._operation_lock:
                try:
                    organizer_closed = self.organizer.close()
                except Exception as exc:
                    logger.warning(
                        "关闭本地媒体 Organizer 失败 type=%s", type(exc).__name__
                    )
                    organizer_closed = False
                if self._owns_scraper and not self._scraper_closed:
                    try:
                        self._scraper_closed = self.scraper.close() is True
                    except Exception as exc:
                        logger.warning(
                            "关闭本地媒体 TMDB Scraper 失败 type=%s",
                            type(exc).__name__,
                        )
                        self._scraper_closed = False
                resources_closed = organizer_closed is True and self._scraper_closed

            if resources_closed:
                self._sibling_scan_batch.clear()
                with self._lifecycle_condition:
                    self._closed = True
                    self._closing = False
                    self._lifecycle_condition.notify_all()
            return resources_closed

    @_local_media_operation
    def inspect_source(
        self, owner: str, source_id: int, path: Path | str, *, qb_files: _QBOwnedFiles | None = None,
    ) -> dict[str, Any]:
        source = local_media_repo.get_local_media_source(source_id, owner=owner)
        if source is None:
            raise LocalMediaServiceError("本地媒体来源不存在")
        root = require_container_absolute_path(source.local_root, label="来源目录")
        assert_within(root, root)
        requested = require_container_absolute_path(path, label="目录路径")
        selected = assert_within(requested, root)
        if selected != requested:
            raise PathMappingError("路径链包含符号链接")
        adapter = LocalFilesystemAdapter(root)
        include_sidecars = selected.is_file() and not source.enabled and self._uses_in_place_target(
            root, local_media_repo.list_local_library_targets(source_id, owner=owner),
        )
        try:
            snapshots = adapter.scan(
                selected, include_non_media=True, sibling_batch=self._sibling_scan_batch,
                new_inspection=True, include_sidecars=include_sidecars,
                only_files=qb_files.paths if qb_files is not None else None,
            )
        except (LocalStorageError, PathMappingError, OSError) as exc:
            if qb_files is not None:
                raise _LocalQBWriteBlocked("原 qB 文件清单与本地文件无法核对，已保留文件") from exc
            raise
        visible_snapshots = [
            item for item in snapshots
            if item.size > 0
            and item.role != "other"
            and not adapter.is_temporary(item.path)
        ]
        videos, sample_paths = split_media_videos(visible_snapshots)
        video_count = len(videos) + len(sample_paths)
        if not videos:
            if qb_files is not None:
                raise _LocalQBWriteBlocked("原 qB 文件清单中没有可整理的视频，已保留文件")
            raise LocalMediaServiceError("选择路径中没有可整理的视频")
        primary_video = videos[0] if len(videos) == 1 else None
        suggested_query = ""
        parsed_season: int | None = None
        parsed_episode: int | None = None
        detected_media_type = (
            source.media_type if source.media_type in {"movie", "tv"} else ""
        )
        if primary_video is not None:
            try:
                parsed = self.scraper.parse_media(
                    primary_video.path.name, self._relative_parent(primary_video),
                )
            except Exception:
                parsed = None
            suggested_query = str(getattr(parsed, "title", "") or "").strip()
            parsed_season = getattr(parsed, "effective_season", None)
            parsed_episode = getattr(parsed, "effective_episode", None)
            if not detected_media_type:
                parsed_type = str(
                    getattr(parsed, "media_type", "") or ""
                ).strip().lower()
                detected_media_type = (
                    "tv"
                    if parsed_season is not None or parsed_episode is not None
                    else parsed_type if parsed_type in {"movie", "tv"} else ""
                )
            if not suggested_query:
                clean_title = getattr(self.scraper, "clean_title", None)
                if callable(clean_title):
                    suggested_query = str(clean_title(primary_video.path.name) or "").strip()
            if not suggested_query:
                suggested_query = primary_video.path.stem
        else:
            # 多视频目录以目录名为作品名称；去掉下载隔离包装再识别。
            identity_name = strip_staging_directory_prefix(selected.name) or selected.name
            try:
                parsed = self.scraper.parse_media(selected.name, is_directory=True)
            except Exception:
                parsed = None
            if parsed is not None:
                suggested_query = str(getattr(parsed, "title", "") or "").strip()
                if not detected_media_type:
                    parsed_type = str(
                        getattr(parsed, "media_type", "") or ""
                    ).strip().lower()
                    parsed_season = getattr(parsed, "effective_season", None)
                    parsed_episode = getattr(parsed, "effective_episode", None)
                    # 多视频目录名只有出现明确剧集证据时才可锁定类型；
                    # 普通 staging/downloads 目录不能仅因解析器回退就判成电影。
                    if (
                        parsed_type == "tv"
                        or parsed_season is not None
                        or parsed_episode is not None
                    ):
                        detected_media_type = "tv"
            clean_title = getattr(self.scraper, "clean_title", None)
            if not suggested_query and callable(clean_title):
                suggested_query = str(clean_title(identity_name) or "").strip()
            if not suggested_query:
                suggested_query = identity_name
        if detected_media_type not in {"movie", "tv"}:
            detected_media_type = "movie"
            for item in videos[:8]:
                source_season = source_episode = None
                try:
                    source_season, source_episode = self.scraper.parse_source_position(
                        item.path.name, self._relative_parent(item),
                    )
                except Exception:
                    try:
                        parsed_item = self.scraper.parse_media(
                            item.path.name, self._relative_parent(item),
                        )
                    except Exception:
                        parsed_item = None
                    source_season = getattr(parsed_item, "effective_season", None)
                    source_episode = getattr(parsed_item, "effective_episode", None)
                    if str(
                        getattr(parsed_item, "media_type", "") or ""
                    ).strip().lower() == "tv":
                        detected_media_type = "tv"
                        break
                if source_season is not None or source_episode is not None:
                    detected_media_type = "tv"
                    break
        digest = snapshot_digest(snapshots)
        inspection_id = self.inspections.put(_Inspection(
            owner=owner, source_id=source_id, root=root, selected_path=selected,
            snapshots=snapshots, digest=digest, created_at=time.time(),
            media_type=detected_media_type, qb_files=qb_files,
        ))
        return {
            "inspection_id": inspection_id,
            "source_id": source_id,
            "selected_name": selected.name,
            "selected_kind": "file" if selected.is_file() else "directory",
            "file_count": len(visible_snapshots),
            "video_count": video_count,
            "single_video": video_count == 1,
            "primary_video_name": primary_video.path.name if primary_video else "",
            "suggested_query": suggested_query,
            "media_type": detected_media_type,
            "parsed_season": parsed_season,
            "parsed_episode": parsed_episode,
            "digest": digest,
            "cloud_write": False,
            "files": [
                {"name": item.path.name, "relative_path": item.relative_path, "role": item.role, "size": item.size}
                for item in visible_snapshots
            ],
        }

    @_local_media_operation
    def inspect_task(self, owner: str, task_id: int, *, include_failed: bool = False) -> dict[str, Any]:
        task = local_media_repo.get_local_media_task(task_id, owner=owner)
        if task is None:
            raise LocalMediaServiceError("本地媒体任务不存在")
        if task.status != "requires_manual" and not (include_failed and task.status == "failed"):
            raise LocalMediaServiceError("仅待确认任务可以进入人工复核")
        result = self._inspect_task_source(task)
        if str(getattr(task, "title", "") or "").strip():
            result["suggested_query"] = task.title.strip()
        result.update({
            "task_error": str(getattr(task, "error", "") or ""),
            "task_title": str(getattr(task, "title", "") or ""),
            "task_year": str(getattr(task, "year", "") or ""),
            "task_tmdb_id": str(getattr(task, "tmdb_id", "") or ""),
            "task_media_type": str(getattr(task, "media_type", "") or ""),
            "task_numbering_mode": str(
                getattr(task, "numbering_mode", "auto") or "auto"
            ),
        })
        return result

    def _inspect_task_source(self, task: LocalMediaTask, *, qb_client=None) -> dict[str, Any]:
        if not task.qb_hash:
            return self.inspect_source(task.owner, task.source_id, task.content_path)
        source = local_media_repo.get_local_media_source(task.source_id, owner=task.owner)
        if source is None:
            raise LocalMediaServiceError("本地媒体来源不存在")
        targets = local_media_repo.list_local_library_targets(task.source_id, owner=task.owner)
        in_place = self._uses_in_place_target(Path(source.local_root), targets)
        owned = self._qb_files_for_inspection(task, source, in_place=in_place, qb_client=qb_client)
        return self.inspect_source(task.owner, task.source_id, task.content_path, qb_files=owned)

    def _qb_files_for_inspection(
        self, task: LocalMediaTask, source: LocalMediaSource, *, in_place: bool, qb_client=None,
    ) -> _QBOwnedFiles:
        content = Path(task.content_path)
        if content.is_file():
            # 单文件的规划范围已确定；若需写入，仍在 qB 锁内复核实际清单。
            return _QBOwnedFiles(task.id, task.qb_identity, frozenset({content}))
        from app.modules.local_media_scheduler import get_local_media_scheduler

        client = qb_client
        try:
            if client is None:
                client = get_local_media_scheduler().qb_factory()
            with qb_control_write_lease(shared=True):
                torrent, _ = self._completed_qb_snapshot(client, task, source, in_place=in_place)
                return self._qb_owned_files(client, task, torrent)
        finally:
            if qb_client is None:
                close_qbittorrent_client(client)

    @_local_media_operation
    def search(
        self,
        query: str,
        year: str = "",
        media_type: str = "movie",
        *,
        owner: str = "admin",
        inspection_id: str = "",
    ) -> list[dict[str, Any]]:
        if inspection_id:
            inspection = self.inspections.get(owner, inspection_id)
            source = local_media_repo.get_local_media_source(inspection.source_id, owner=owner)
            if source is not None and source.media_type == "nsfw":
                raise LocalMediaServiceError(
                    "成人番号专用来源不使用 TMDB 搜索，请直接运行 MetaTube 自动识别"
                )
        effective_type = (media_type or "").strip().lower()
        if effective_type == "auto":
            if inspection_id:
                effective_type = self.inspections.get(owner, inspection_id).media_type
            if effective_type not in {"movie", "tv"}:
                effective_type = "movie"
        if effective_type not in {"movie", "tv"}:
            raise LocalMediaServiceError("媒体类型必须是 auto、movie 或 tv")
        return [
            {
                "tmdb_id": item.tmdb_id, "title": item.title, "year": item.year,
                "media_type": item.media_type or effective_type, "score": item.score,
                "overview": item.overview, "poster_path": item.poster_path,
            }
            for item in self.scraper.search_candidates(query, year, effective_type)
        ]

    @_local_media_operation
    def infer_recognition_summary(self, item_rows) -> dict[str, Any]:
        """在服务 lease 内执行历史摘要推断，避免关闭时裸用 Scraper。"""
        return infer_local_recognition_summary(item_rows, scraper=self.scraper)

    @_local_media_operation
    def external_hints(
        self,
        owner: str,
        inspection_id: str,
        query: str,
        media_type: str = "auto",
    ) -> dict[str, Any]:
        inspection = self.inspections.get(owner, inspection_id)
        source = local_media_repo.get_local_media_source(inspection.source_id, owner=owner)
        if source is not None and source.media_type == "nsfw":
            raise LocalMediaServiceError(
                "成人番号专用来源不使用豆瓣/BGM 或普通 TMDB 线索"
            )
        search_query = (query or "").strip()
        if not search_query:
            raise LocalMediaServiceError("请输入外部资料搜索词")
        normalized_type = (media_type or "auto").strip().lower()
        if normalized_type not in {"auto", "movie", "tv"}:
            raise LocalMediaServiceError("媒体类型只能是自动、电影或剧集")
        resolved_type = (
            inspection.media_type if normalized_type == "auto" else normalized_type
        )
        try:
            return DirectoryScrapeService.query_external_hints(
                search_query, resolved_type,
            )
        except Exception as exc:
            raise LocalMediaServiceError(str(exc)) from exc

    @staticmethod
    def _relative_parent(snapshot: LocalFileSnapshot) -> str:
        parent = Path(snapshot.relative_path).parent.as_posix()
        return "" if parent == "." else parent

    @staticmethod
    def _scope_relative_parent(
        inspection: _Inspection,
        snapshot: LocalFileSnapshot,
    ) -> str:
        if inspection.selected_path.is_file():
            return LocalMediaService._relative_parent(snapshot)
        try:
            parent = snapshot.path.parent.relative_to(inspection.selected_path).as_posix()
        except ValueError:
            return LocalMediaService._relative_parent(snapshot)
        return "" if parent == "." else parent

    @staticmethod
    def _local_etag(snapshot: LocalFileSnapshot) -> str:
        return ":".join(str(value) for value in (
            snapshot.mtime_ns, snapshot.device, snapshot.inode,
        ))

    def _build_local_scan_result(
        self,
        inspection: _Inspection,
        videos: list[LocalFileSnapshot],
        companions: list[LocalFileSnapshot],
    ) -> tuple[OrganizeScanResult, dict[str, LocalFileSnapshot]]:
        snapshots_by_id: dict[str, LocalFileSnapshot] = {}
        scanned_videos: list[ScannedVideo] = []
        companion_files: dict[str, list[GuangYaFile]] = {}
        video_files_by_path: dict[str, list[GuangYaFile]] = {}

        source_root_name = (
            "" if inspection.selected_path.is_file() else inspection.selected_path.name
        )
        for snapshot in videos:
            file_id = snapshot.relative_path
            snapshots_by_id[file_id] = snapshot
            relative_dir = self._scope_relative_parent(inspection, snapshot)
            proxy = GuangYaFile(
                file_id=file_id,
                name=snapshot.path.name,
                is_dir=False,
                size=snapshot.size,
                etag=self._local_etag(snapshot),
                parent_id=str(snapshot.path.parent.resolve(strict=False)),
            )
            special = (
                is_special_path(relative_dir)
                or is_special_media_name(snapshot.path.name)
            )
            scanned_videos.append(ScannedVideo(
                file=proxy,
                relative_dir=relative_dir,
                special=special,
                recognition_parent_path=(
                    special_parent_context(relative_dir, source_root_name)
                    if special else relative_dir
                ),
                source_group_id=str(inspection.selected_path),
                source_group_path=relative_dir or "__root__",
            ))
            video_files_by_path.setdefault(relative_dir, []).append(proxy)

        for snapshot in companions:
            file_id = snapshot.relative_path
            snapshots_by_id[file_id] = snapshot
            relative_dir = self._scope_relative_parent(inspection, snapshot)
            companion_files.setdefault(relative_dir, []).append(GuangYaFile(
                file_id=file_id,
                name=snapshot.path.name,
                is_dir=False,
                size=snapshot.size,
                etag=self._local_etag(snapshot),
                parent_id=str(snapshot.path.parent.resolve(strict=False)),
            ))

        return OrganizeScanResult(
            scanned_videos=scanned_videos,
            scanned_dirs=[],
            companion_files=companion_files,
            video_files_by_path=video_files_by_path,
            protected_sources=set(),
            # 目录整理与光鸭一致：选择目录名作为来源根标题证据，文件内部
            # 只保留相对路径；单文件整理则沿用来源根下的父目录上下文。
            source_root_name=source_root_name,
        ), snapshots_by_id

    def _build_local_directory_inspection(
        self,
        inspection: _Inspection,
        scan_result: OrganizeScanResult,
        *,
        media_type: str,
    ) -> tuple[
        DirectoryInspection,
        dict[str, tuple[int | None, int | None]],
    ]:
        videos: list[MediaSnapshot] = []
        identities: list[_VideoIdentity] = []
        source_positions_by_file_id: dict[str, tuple[int | None, int | None]] = {}
        for item in scan_result.scanned_videos:
            parent_context = "/".join(
                value for value in (
                    scan_result.source_root_name, item.recognition_parent_path,
                ) if value
            )
            try:
                parsed = self.scraper.parse_media(item.file.name, parent_context)
                source_position = (
                    getattr(parsed, "source_season", None),
                    getattr(parsed, "source_episode", None),
                )
            except Exception:
                parsed = None
                try:
                    fallback = self.scraper.parse_source_position(
                        item.file.name, parent_context,
                    )
                    source_position = (fallback[0], fallback[1])
                except Exception:
                    source_position = None
            if source_position is not None:
                source_positions_by_file_id[item.file.file_id] = source_position
            source_season, source_episode = source_position or (None, None)
            season = (
                source_season
                if source_season is not None
                else getattr(parsed, "effective_season", None)
            )
            episode = (
                source_episode
                if source_episode is not None
                else getattr(parsed, "effective_episode", None)
            )

            special_container = is_special_path(item.relative_dir)
            special = (item.special or special_container)
            if special:
                season = 0
            snapshot = MediaSnapshot(
                file_id=item.file.file_id,
                parent_id=item.file.parent_id,
                name=item.file.name,
                size=item.file.size,
                etag=item.file.etag,
                role="video",
                relative_dir=item.relative_dir,
                season=season,
                episode=episode,
            )
            videos.append(snapshot)
            parsed_type = str(
                getattr(parsed, "media_type", "") or ""
            ).strip().lower()
            identity_type = (
                "tv"
                if media_type == "tv"
                or parsed_type == "tv"
                or season is not None
                or episode is not None
                else "movie"
            )
            identities.append(_VideoIdentity(
                file=snapshot,
                special=special,
                special_container=special_container,
                media_type=identity_type,
                title=str(getattr(parsed, "title", "") or "").strip(),
                year=str(getattr(parsed, "year", "") or "").strip(),
                tmdb_id=str(getattr(parsed, "tmdb_id", "") or "").strip(),
            ))

        videos = DirectoryMediaInspector._assign_special_episodes(videos)
        snapshots_by_id = {item.file_id: item for item in videos}
        identities = [
            replace(item, file=snapshots_by_id[item.file.file_id])
            for item in identities
        ]
        try:
            selected_videos, pending_videos = (
                DirectoryMediaInspector._select_primary_media_group(
                    identities, allow_attached_sequence=media_type == "tv",
                )
            )
        except DirectoryScrapeRequestError as exc:
            raise LocalMediaServiceError(str(exc)) from exc
        for item in selected_videos:
            if item.episode is not None and snapshots_by_id[item.file_id].episode is None:
                # 批次推断的位置是源编号，不能在绝对集号映射后回退成目标编号。
                source_positions_by_file_id[item.file_id] = (item.season, item.episode)

        companions: list[MediaSnapshot] = []
        for relative_dir, items in scan_result.companion_files.items():
            companions.extend(MediaSnapshot(
                file_id=item.file_id,
                parent_id=item.parent_id,
                name=item.name,
                size=item.size,
                etag=item.etag,
                role=media_role(item.name),
                relative_dir=relative_dir,
            ) for item in items)
        if pending_videos:
            companions = DirectoryMediaInspector._safe_companions_for_videos(
                selected_videos, companions,
            )

        return (
            DirectoryInspection(
                directory_id=str(inspection.selected_path),
                directory_name=scan_result.source_root_name,
                media_type=media_type,
                suggested_query="",
                videos=tuple(selected_videos),
                companions=tuple(companions),
                counts={
                    "video": len(selected_videos),
                    "subtitle": sum(item.role == "subtitle" for item in companions),
                    "metadata": sum(item.role != "subtitle" for item in companions),
                },
                mixed=bool(pending_videos),
                fingerprint=inspection.digest,
                pending_videos=tuple(pending_videos),
            ),
            source_positions_by_file_id,
        )

    @staticmethod
    def _normalize_numbering_mode(value: str) -> str:
        mode = (value or "auto").strip().lower()
        if mode not in NUMBERING_MODES:
            raise LocalMediaServiceError("剧集编号模式无效")
        return normalize_numbering_mode(mode)

    @staticmethod
    def _target_directory_for_plan(
        plan: OrganizePlan, targets: list[LocalLibraryTarget],
    ) -> tuple[LocalLibraryTarget, Path]:
        provider = str(getattr(plan.match, "provider", "") or "").strip().lower()
        # MetaTube 结果采用电影目录结构，但仍复用“媒体库”页面为当前来源
        # 选择的真实电影/默认归档映射。这里不能把成人分类名当成一套新的
        # 本地媒体库类型，否则会绕开用户已经配置好的媒体库下拉选择。
        nsfw = provider in {"metatube", "clean_title"}
        category = "movie" if nsfw else _CATEGORY_KEYS.get(plan.main_category, "default")
        if len(targets) == 1 and not nsfw:
            dedicated = targets[0].category
            if dedicated not in {"default", category}:
                raise LocalMediaServiceError(
                    f"识别分类为{plan.main_category}，当前归档目标只接收{_CATEGORY_LABELS[dedicated]}"
                )
        by_category = {item.category: item for item in targets}
        media_fallback = (
            "tv"
            if str(getattr(plan.match, "media_type", "") or "") == "tv"
            else "movie"
        )
        target_config = (
            by_category.get(category)
            or by_category.get(media_fallback)
            or by_category.get("default")
        )
        if target_config is None:
            raise LocalMediaServiceError(
                f"未配置 {plan.main_category or '当前媒体'} 或默认归档目标"
            )
        parts = [part for part in (plan.target_path or "").split("/") if part]
        if (
            target_config.category != "default"
            and parts
            and parts[0] == plan.main_category
        ):
            parts = parts[1:]
        destination = Path(target_config.path).expanduser().resolve(
            strict=False
        ).joinpath(*parts)
        return target_config, destination

    @staticmethod
    def _uses_in_place_target(source_root: Path, targets: list[LocalLibraryTarget]) -> bool:
        return any(item.in_place_root(source_root) is not None for item in targets)

    @staticmethod
    def _local_historical_root_identities(
        owner: str, media_root: Path,
    ) -> set[tuple[str, str]]:
        # 文件移动已完成即可取证；后续元数据/通知失败不抹掉入库事实。
        # task_items 在执行前就会写入，必须以未回滚的完成步骤排除 dry-run。
        prefix = canonical_local_media_content_path(media_root).rstrip("/") + "/"
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT step.source_path,step.target_path,i.media_group "
                "FROM local_media_operation_steps step "
                "JOIN local_media_tasks t ON t.id=step.task_id "
                "LEFT JOIN local_media_task_items i ON i.task_id=t.id AND i.owner=t.owner "
                "AND step.operation_token=t.operation_token "
                "AND step.source_path=i.source_path AND step.target_path=i.target_path "
                "AND i.action IN ('move','replace') "
                "WHERE t.owner=? AND substr(step.target_path,1,?)=? "
                "AND step.status='completed' AND (i.role='video' OR i.id IS NULL) "
                "AND step.action IN ('rename','copy_verify_delete','replace')",
                ((owner or "").strip(), len(prefix), prefix),
            ).fetchall()
        identities: set[tuple[str, str]] = set()
        for row in rows:
            # 重试会清空 items 并换 token，但不会撤销已完成的移动凭据。
            # 旧 attempt 没有完整身份快照时只能阻断，不能套用新 attempt 身份。
            if row["media_group"] is None:
                raise LocalMediaServiceError(
                    "目标目录存在已完成的本地移动记录，但身份快照已缺失，请人工核验"
                )
            # 来源组必为写入时源父目录相对某个祖先的路径；只匹配已持久化
            # 路径与完整组后缀，不再从可变来源根反推，也不按冒号拆外部 ID。
            source_parent = Path(row["source_path"]).parent
            scopes = {"__root__"} | {
                source_parent.relative_to(ancestor).as_posix()
                for ancestor in source_parent.parents
            }
            group = str(row["media_group"] or "")
            candidates: set[tuple[str, str]] = set()
            for scope in scopes:
                suffix = ":" + scope
                if not group.endswith(suffix):
                    continue
                media_type, _, identity_key = group[:-len(suffix)].partition(":")
                provider, _, external_id = identity_key.partition(":")
                if media_type in {"movie", "tv"} and provider in {
                    "tmdb", "metatube", "clean_title",
                } and external_id:
                    candidates.add((media_type, Organizer._directory_identity_key(
                        provider, external_id, Path(row["target_path"]).name,
                    )))
            if len(candidates) != 1:
                raise LocalMediaServiceError(
                    "本地历史执行记录缺少可验证的媒体身份，请人工核验目标目录"
                )
            identities.update(candidates)
        return identities

    @staticmethod
    def _local_target_inventory(
        destination: Path, *, in_place_root: Path | None = None,
    ) -> tuple[str | None, list[GuangYaFile], dict[str, str]]:
        # 光鸭以目标目录 ID 判断是否已归位。本地原地整理还允许同目录
        # 改名，由文件完整路径判定；库存文件 ID 沿用来源扫描的相对路径。
        target_id = str(destination) if in_place_root is None else None
        if not destination.exists():
            return target_id, [], {}
        if not destination.is_dir() or destination.is_symlink():
            raise LocalMediaServiceError(
                f"本地归档目标不是安全目录: {destination.name}"
            )
        files: list[GuangYaFile] = []
        evidence: dict[str, str] = {}
        for path in destination.iterdir():
            try:
                size, mtime_ns, device, inode = (
                    LocalFilesystemAdapter.regular_file_identity(path)
                )
            except (LocalContentChanged, LocalStorageError, OSError):
                continue
            file_id = (str(path) if in_place_root is None else path.relative_to(in_place_root).as_posix())
            item = GuangYaFile(
                file_id=file_id,
                name=path.name,
                is_dir=False,
                size=size,
                etag=f"{mtime_ns}:{device}:{inode}",
                parent_id=str(destination),
            )
            files.append(item)
            evidence[file_id] = path.name
        return target_id, files, evidence

    @staticmethod
    def _normalize_position_overrides(
        inspection: _Inspection,
        season_override: int | None,
        episode_override: int | None,
    ) -> tuple[int | None, int | None]:
        for value, minimum, maximum, label in (
            (season_override, 0, 99, "季数"),
            (episode_override, 1, 999, "集数"),
        ):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise LocalMediaServiceError(f"{label}必须是整数")
            if not minimum <= value <= maximum:
                raise LocalMediaServiceError(f"{label}必须是 {minimum}-{maximum} 的整数")
        if (
            episode_override is not None
            and not inspection.selected_path.is_file()
        ):
            raise LocalMediaServiceError("目录刮削只能统一指定归档季，不能覆盖全部集号")
        if episode_override is not None and season_override is None:
            season_override = 1
        return season_override, episode_override

    @staticmethod
    def _confirmation_candidates(match: MatchResult) -> list[dict[str, Any]]:
        """把识别结果压缩成可持久化的安全候选，供 Web/TG 共用。"""
        raw_candidates = list(match.candidates or [])
        candidates: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()

        def append_candidate(item, *, primary: bool = False) -> None:
            tmdb_id = str(getattr(item, "tmdb_id", "") or "").strip()
            media_type = str(
                getattr(item, "media_type", "") or match.media_type or ""
            ).strip().lower()
            provider = str(
                getattr(item, "provider", "") or match.provider or "tmdb"
            ).strip().lower()
            if not tmdb_id or media_type not in {"movie", "tv"} or provider != "tmdb":
                return
            key = (tmdb_id, media_type)
            if key in seen:
                return
            seen.add(key)
            metadata = getattr(item, "metadata", None)
            metadata = metadata if isinstance(metadata, dict) else {}
            raw_genres = metadata.get("genre_ids") or []
            candidates.append({
                "tmdb_id": tmdb_id,
                "title": str(getattr(item, "title", "") or match.title or "").strip(),
                "year": str(getattr(item, "year", "") or match.year or "").strip(),
                "media_type": media_type,
                "score": float(
                    match.confidence if primary else (getattr(item, "score", 0.0) or 0.0)
                ),
                "confidence": float(
                    match.confidence if primary else (getattr(item, "score", 0.0) or 0.0)
                ),
                "provider": provider,
                "external_id": str(
                    getattr(item, "external_id", "") or tmdb_id
                ).strip(),
                "genre_ids": [
                    int(value) for value in raw_genres if str(value).isdigit()
                ],
            })

        append_candidate(match, primary=True)
        for candidate in raw_candidates:
            append_candidate(candidate)
        return candidates[:3]

    @staticmethod
    def _serialize_rules_snapshot(
        rules: OrganizeRules, probe_snapshot: _SourceProbeSnapshot | None = None,
        *, preview_candidate: tuple[str, str] | None = None,
    ) -> str:
        payload = asdict(rules)
        for key in _SERVER_ONLY_RULE_FIELDS:
            payload.pop(key, None)
        payload["target_dir_id"] = "0"
        if probe_snapshot is not None:
            payload[_LOCAL_PROBE_SNAPSHOT_FIELD] = asdict(probe_snapshot)
        if preview_candidate is not None:
            payload[_LOCAL_PREVIEW_CANDIDATE_FIELD] = preview_candidate
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @staticmethod
    def _restore_probe_snapshot(probe_payload: Any) -> _SourceProbeSnapshot | None:
        if probe_payload is None:
            return None
        try:
            source_digest = probe_payload["source_digest"]
            profiles = probe_payload["profiles"]
            if not isinstance(source_digest, str) or not isinstance(profiles, dict):
                raise TypeError("invalid probe snapshot")
            return _SourceProbeSnapshot(source_digest, {
                file_id: MediaProfile(**profile) for file_id, profile in profiles.items()
            })
        except (KeyError, TypeError) as exc:
            raise LocalMediaServiceError("媒体探测快照无效，请重新生成预览") from exc

    @staticmethod
    def _restore_rules_snapshot(raw: str) -> tuple[OrganizeRules, _SourceProbeSnapshot | None]:
        try:
            payload = json.loads(raw or "")
        except (TypeError, ValueError) as exc:
            raise LocalMediaServiceError("整理规则快照无效，请重新生成预览") from exc
        if not isinstance(payload, dict):
            raise LocalMediaServiceError("整理规则快照无效，请重新生成预览")
        payload.pop(LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD, None)
        payload.pop(_LOCAL_PREVIEW_CANDIDATE_FIELD, None)
        probe_snapshot = LocalMediaService._restore_probe_snapshot(payload.pop(_LOCAL_PROBE_SNAPSHOT_FIELD, None))
        fields = OrganizeRules.__dataclass_fields__
        if set(payload) - set(fields):
            raise LocalMediaServiceError("整理规则快照包含未知字段，请重新生成预览")
        baseline = OrganizeRules()
        values: dict[str, Any] = {}
        for key, value in payload.items():
            if key in _SERVER_ONLY_RULE_FIELDS:
                # 兼容修复前生成的快照，但绝不采信浏览器回传的运行时服务配置。
                continue
            current = getattr(baseline, key)
            if isinstance(current, bool):
                if not isinstance(value, bool):
                    raise LocalMediaServiceError("整理规则快照类型无效，请重新生成预览")
            elif isinstance(current, int):
                if not isinstance(value, int) or isinstance(value, bool):
                    raise LocalMediaServiceError("整理规则快照类型无效，请重新生成预览")
            elif not isinstance(value, str):
                raise LocalMediaServiceError("整理规则快照类型无效，请重新生成预览")
            values[key] = value
        trusted = OrganizeRules.from_config()
        for key in _SERVER_ONLY_RULE_FIELDS:
            values[key] = getattr(trusted, key)
        values["target_dir_id"] = "0"
        return enforce_fixed_organize_rules(OrganizeRules(**values)), probe_snapshot

    @_local_media_operation
    def preview(
        self,
        owner: str,
        inspection_id: str,
        tmdb_id: str = "",
        media_type: str = "",
        overrides: dict | None = None,
        rules_snapshot: str = "",
        automatic: bool = False,
        season_override: int | None = None,
        episode_override: int | None = None,
        numbering_mode: str = "auto",
        *,
        replay_probe_evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """串行生成预览，隔离共享 Organizer 的任务级缓存与探测预算。"""
        with self._operation_lock:
            return self._preview_locked(
                owner,
                inspection_id,
                tmdb_id,
                media_type,
                overrides,
                rules_snapshot,
                automatic,
                season_override,
                episode_override,
                numbering_mode,
                replay_probe_evidence=replay_probe_evidence,
            )

    def _preview_locked(
        self,
        owner: str,
        inspection_id: str,
        tmdb_id: str = "",
        media_type: str = "",
        overrides: dict | None = None,
        rules_snapshot: str = "",
        automatic: bool = False,
        season_override: int | None = None,
        episode_override: int | None = None,
        numbering_mode: str = "auto",
        *,
        replay_probe_evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        inspection = self.inspections.get(owner, inspection_id)
        inspection.manual_task = None
        normalized_numbering_mode = self._normalize_numbering_mode(numbering_mode)
        season_override, episode_override = self._normalize_position_overrides(
            inspection, season_override, episode_override,
        )
        source = local_media_repo.get_local_media_source(inspection.source_id, owner=owner)
        if source is None:
            raise LocalMediaServiceError("本地媒体来源已被删除")
        root = require_container_absolute_path(source.local_root, label="来源目录")
        if assert_within(root, root) != inspection.root:
            raise LocalMediaServiceError("来源目录已变化，请重新检查")
        targets = local_media_repo.list_local_library_targets(inspection.source_id, owner=owner)
        if not targets:
            raise LocalMediaServiceError("当前来源尚未配置归档目标")
        in_place = self._uses_in_place_target(Path(source.local_root), targets)
        validate_source_target_roots(
            inspection.root, [Path(item.path) for item in targets], allow_same_root=in_place and not source.enabled,
        )
        current = LocalFilesystemAdapter(inspection.root).scan(
            inspection.selected_path, include_non_media=True,
            sibling_batch=self._sibling_scan_batch, include_sidecars=in_place,
            only_files=inspection.qb_files.paths if inspection.qb_files is not None else None,
        )
        if snapshot_digest(current) != inspection.digest:
            raise LocalMediaServiceError("源文件在检查后发生变化，请重新检查")

        probe_snapshot = None
        if rules_snapshot:
            rules, probe_snapshot = self._restore_rules_snapshot(rules_snapshot)
        else:
            rules = OrganizeRules.from_config()
        if replay_probe_evidence is not None:
            probe_snapshot = self._restore_probe_snapshot(replay_probe_evidence)
            if probe_snapshot is None or probe_snapshot.source_digest != inspection.digest:
                raise LocalMediaServiceError("重试预览的源文件范围或探测证据已变化，请重新预检")
        if overrides:
            rules = replace(
                rules,
                region_split=bool(overrides["region_split"]) if "region_split" in overrides else rules.region_split,
                year_split=bool(overrides["year_split"]) if "year_split" in overrides else rules.year_split,
            )
        rules = enforce_fixed_organize_rules(rules).for_local_source(source.media_type)
        nsfw_only = source.media_type == "nsfw"
        if nsfw_only and (
            not rules.nsfw_enabled
            or not (rules.nsfw_metatube_endpoint or "").strip()
        ):
            raise LocalMediaServiceError(
                "该来源已设为成人番号专用，但 MetaTube 成人识别尚未启用或配置完整"
            )
        effective_rules_snapshot = self._serialize_rules_snapshot(rules)

        cleanup_candidates, retained = classify_cleanup_items(current)
        if in_place:
            cleanup_candidates = []
        videos, retained_sample_paths = split_media_videos(retained)
        companions = [
            item for item in retained
            if item.role in {"subtitle", "metadata", "image"}
        ]
        if not videos:
            raise LocalMediaServiceError("选择路径中没有可整理的视频")

        requested_tmdb_id = (tmdb_id or "").strip()
        requested_media_type = (media_type or "").strip().lower()
        if nsfw_only:
            if requested_tmdb_id:
                raise LocalMediaServiceError(
                    "成人番号专用来源不能套用 TMDB 候选，只接受 MetaTube 精确番号结果"
                )
            if requested_media_type not in {"", "auto", "movie", "nsfw"}:
                raise LocalMediaServiceError("成人番号专用来源只能按电影结构归档")
            effective_media_type = "movie"
        else:
            if requested_media_type not in {"", "auto", "movie", "tv"}:
                raise LocalMediaServiceError("媒体类型必须是 auto、movie 或 tv")
            effective_media_type = requested_media_type
            if effective_media_type in {"", "auto"}:
                effective_media_type = (
                    inspection.media_type
                    if inspection.media_type in {"movie", "tv"}
                    else source.media_type
                )
            if effective_media_type not in {"movie", "tv"}:
                effective_media_type = "movie"
        if (
            season_override is not None or episode_override is not None
        ) and effective_media_type != "tv":
            raise LocalMediaServiceError("只有剧集整理可以指定季数或集数")
        if (
            not requested_tmdb_id
            and (
                normalized_numbering_mode != "auto"
                or season_override is not None
                or episode_override is not None
            )
        ):
            raise LocalMediaServiceError("请先选择剧集候选，再指定编号方式或归档位置")
        if effective_media_type == "movie":
            normalized_numbering_mode = "auto"

        scan_result, snapshots_by_id = self._build_local_scan_result(
            inspection, videos, companions,
        )
        planner_scraper = self.scraper
        position_overrides: dict[str | tuple[str, str], tuple[int | None, int | None]] = {}
        episode_mappings = {}
        source_positions_by_file_id: dict[str, tuple[int | None, int | None]] = {}
        fixed_match: MatchResult | None = None
        detail: dict[str, Any] = {}
        manual_pending_confirmations: list[dict[str, Any]] = []
        if requested_tmdb_id:
            fixed_match = self.scraper.match_from_tmdb(
                requested_tmdb_id, effective_media_type,
            )
            if not self.organizer._match_external_id(fixed_match) or fixed_match.need_confirm:
                raise LocalMediaServiceError("TMDB 详情不存在或无法确认")
            detail_loader = Organizer._declared_callable(self.scraper, "get_detail_with_credits")
            if not callable(detail_loader):
                detail_loader = Organizer._declared_callable(self.scraper, "get_detail")
            detail = (
                detail_loader(requested_tmdb_id, effective_media_type)
                if callable(detail_loader) else {}
            )
            if not detail:
                raise LocalMediaServiceError("TMDB 详情不存在或无法确认")
            (
                directory_inspection,
                source_positions_by_file_id,
            ) = self._build_local_directory_inspection(
                inspection, scan_result, media_type=effective_media_type,
            )
            if directory_inspection.pending_videos:
                allowed_video_ids = {
                    item.file_id for item in directory_inspection.videos
                }
                allowed_companion_ids = {
                    item.file_id for item in directory_inspection.companions
                }
                scan_result = OrganizeScanResult(
                    scanned_videos=[
                        item for item in scan_result.scanned_videos
                        if item.file.file_id in allowed_video_ids
                    ],
                    scanned_dirs=list(scan_result.scanned_dirs),
                    companion_files={
                        relative_dir: [
                            item for item in items
                            if item.file_id in allowed_companion_ids
                        ]
                        for relative_dir, items in scan_result.companion_files.items()
                        if any(
                            item.file_id in allowed_companion_ids for item in items
                        )
                    },
                    video_files_by_path={
                        relative_dir: [
                            item for item in items
                            if item.file_id in allowed_video_ids
                        ]
                        for relative_dir, items in scan_result.video_files_by_path.items()
                        if any(item.file_id in allowed_video_ids for item in items)
                    },
                    protected_sources=set(scan_result.protected_sources),
                    source_root_name=scan_result.source_root_name,
                )
                manual_pending_confirmations = [
                    {
                        "source_name": item.file.name,
                        "reason": item.reason,
                        "candidate": None,
                        "candidates": [],
                    }
                    for item in directory_inspection.pending_videos
                ]
            season_detail_loader = Organizer._declared_callable(
                self.scraper, "get_tv_season_detail",
            )
            position_overrides, episode_mappings = (
                DirectoryScrapeService._mapped_position_overrides(
                    directory_inspection,
                    detail,
                    normalized_numbering_mode,
                    season_override=season_override,
                    episode_override=episode_override,
                    season_detail_loader=(
                        season_detail_loader
                        if callable(season_detail_loader) else None
                    ),
                )
            )
            planner_scraper = FixedMatchScraper(
                self.scraper,
                fixed_match,
                detail,
                season_override=season_override,
                episode_override=episode_override,
                preserve_specials=not inspection.selected_path.is_file(),
                position_overrides=position_overrides,
            )

        planner = (
            self.organizer
            if planner_scraper is self.scraper
            else Organizer(local_only=True, scraper=planner_scraper)
        )
        probe_budget = ProbeBudget(attempts=24, max_seconds=20)
        frozen_profiles = (
            probe_snapshot.profiles
            if probe_snapshot is not None and probe_snapshot.source_digest == inspection.digest
            else None
        )
        used_profiles: dict[str, MediaProfile] = {} if frozen_profiles is None else frozen_profiles

        def load_media_profile(file: GuangYaFile, _plan: OrganizePlan):
            if not rules.media_info_enabled or not rules.media_probe_enabled:
                return None
            snapshot = snapshots_by_id.get(file.file_id)
            if snapshot is None or snapshot.role != "video":
                return None
            # 没有记录的文件沿用预览时的文件名推断，缓存变热也不能改名。
            if frozen_profiles is not None:
                return frozen_profiles.get(file.file_id)
            profile = probe_local_media_profile(
                snapshot.path,
                size=snapshot.size,
                mtime_ns=snapshot.mtime_ns,
                device=snapshot.device,
                inode=snapshot.inode,
                timeout=rules.media_probe_timeout,
                budget=probe_budget,
            )
            if profile is not None:
                used_profiles[file.file_id] = profile
            return profile

        target_directory_cache: dict[str, tuple[LocalLibraryTarget, Path]] = {}
        inventory_cache: dict[
            str, tuple[str | None, list[GuangYaFile], dict[str, str]]
        ] = {}

        def target_for_plan(plan: OrganizePlan):
            cached = target_directory_cache.get(plan.file_id)
            if cached is None:
                cached = self._target_directory_for_plan(plan, targets)
                destination = cached[1]
                if in_place:
                    try:
                        safe = assert_within(destination, inspection.root)
                    except PathMappingError as exc:
                        raise LocalMediaServiceError("原地整理的目标目录不安全") from exc
                    if safe != destination:
                        raise LocalMediaServiceError("原地整理的目标目录包含符号链接")
                target_directory_cache[plan.file_id] = cached
            return cached

        def load_target_inventory(plan: OrganizePlan):
            _target_config, destination = target_for_plan(plan)
            key = str(destination)
            if key not in inventory_cache:
                root = inspection.root if in_place else None
                inventory_cache[key] = self._local_target_inventory(destination, in_place_root=root)
            return inventory_cache[key]

        def work_root_for_plan(plan: OrganizePlan, destination: Path) -> Path:
            tail = Path(plan.target_path).relative_to(Path(plan.media_root_path))
            media_root = destination
            for _part in tail.parts:
                media_root = media_root.parent
            return media_root

        def load_identity_history(plan: OrganizePlan):
            _target_config, destination = target_for_plan(plan)
            return self._local_historical_root_identities(owner, work_root_for_plan(plan, destination))

        planning_result, planning_stats = planner.plan_scan_result(
            scan_result,
            rules,
            automatic=(automatic and not requested_tmdb_id),
            source_dir_id=str(inspection.selected_path),
            source_name="",
            media_type_hint=effective_media_type,
            media_profile_loader=load_media_profile,
            target_inventory_loader=load_target_inventory,
            source_positions_by_file_id=source_positions_by_file_id,
            identity_history_loader=load_identity_history,
        )

        local_plans: list[LocalMovePlan] = []
        matches: list[dict[str, Any]] = []
        pending_confirmations: list[dict[str, Any]] = list(
            manual_pending_confirmations
        )
        seen_targets: set[Path] = set()
        source_paths = {item.path for item in current} if in_place else set()
        task_identity: dict[str, str] = {}
        video_placements: dict[Path, InPlaceVideoPlacement] = {}

        def in_place_conflict_reason(snapshot: LocalFileSnapshot, target: Path, *, same_version: bool = False) -> str:
            if target == snapshot.path:
                return ""
            if target in source_paths:
                reason = "原地整理目标是同一计划中的其他源文件"
            elif target in seen_targets:
                reason = "原地整理计划包含重复目标"
            else:
                try:
                    target.lstat()
                except FileNotFoundError:
                    reason = "原地整理发现同版本冲突，已保留现有文件" if same_version else ""
                except OSError:
                    reason = "无法核验原地整理的目标位置"
                else:
                    reason = "原地整理目标已被占用，已保留现有文件"
            # 目标即使因版本冲突被保留，也不能成为此批另一条计划的目标。
            seen_targets.add(target)
            return reason

        def has_in_place_conflict(snapshot: LocalFileSnapshot, target: Path, *, same_version: bool = False) -> bool:
            reason = in_place_conflict_reason(snapshot, target, same_version=same_version)
            if reason:
                pending_confirmations.append({
                    "source_name": snapshot.path.name,
                    "reason": f"{reason}：{target.name}",
                    "candidate": None,
                    "candidates": [],
                })
            return bool(reason)

        for plan in planning_result.plans:
            match = plan.match or MatchResult()
            snapshot = snapshots_by_id.get(plan.file_id)
            placement = None
            target_error = ""
            if snapshot is not None and plan.new_name and plan.target_path and not match.need_confirm:
                try:
                    placement = target_for_plan(plan)
                except LocalMediaServiceError as exc:
                    target_error = str(exc)
            if match.need_confirm or plan.action == "conflict" or target_error:
                # 单文件明确绑定的作品身份与季集位置是两回事。位置越界仍需
                # 人工确认，但不能丢失已锁定身份，让后续季集纠偏无从继续。
                validation = (match.metadata or {}).get("final_position_validation", {})
                if (
                    inspection.selected_path.is_file() and match.locked
                    and match.provider == "tmdb" and match.tmdb_id and match.media_type == "tv"
                    and validation.get("reason") in {"season_not_found", "episode_out_of_range"}
                ):
                    task_identity = {key: str(getattr(match, key) or "")
                                     for key in ("tmdb_id", "title", "year", "media_type")}
                candidates = self._confirmation_candidates(match)
                pending_confirmations.append({
                    "source_name": plan.original_name,
                    "reason": target_error or plan.note or match.error or "媒体识别结果需要人工确认",
                    "candidate": candidates[0] if candidates else None,
                    "candidates": candidates,
                })
                continue
            if snapshot is None or placement is None:
                continue
            target_config, destination_dir = placement
            target = destination_dir / plan.new_name
            action = "skip" if plan.action == "skip" else "move"
            note = plan.note or plan.conflict_note
            if in_place:
                if has_in_place_conflict(
                    snapshot, target,
                    same_version=plan.conflict_decision in {"skip", "replace", "batch_superseded"},
                ):
                    continue
                if target == snapshot.path:
                    action, note = "skip", _ALREADY_IN_PLACE
            elif action != "skip":
                if target in seen_targets:
                    raise LocalMediaServiceError(
                        f"本地整理计划包含重复目标: {target.name}"
                    )
                seen_targets.add(target)

            expected_target_identity = None
            retire_target = None
            expected_retire_identity = None
            if not in_place and plan.action == "move" and plan.conflict_decision == "replace":
                action = "replace"
                existing_path = Path(plan.conflict_existing_id)
                try:
                    existing_identity = (
                        LocalFilesystemAdapter.regular_file_identity(existing_path)
                    )
                except (LocalContentChanged, LocalStorageError, OSError) as exc:
                    raise LocalMediaServiceError(
                        f"待替换目标已变化，请重新生成预览: {existing_path.name}"
                    ) from exc
                if existing_path == target:
                    expected_target_identity = existing_identity
                else:
                    retire_target = existing_path
                    expected_retire_identity = existing_identity

            group_id = (
                f"{match.media_type}:{planner._match_identity_key(match)}:"
                f"{plan.source_group_path or plan.original_path or '__root__'}"
            )
            local_plans.append(LocalMovePlan(
                snapshot,
                target,
                "video",
                group_id,
                action=action,
                note=note,
                provider=target_config.provider,
                library_id=target_config.library_id,
                library_name=target_config.library_name,
                local_target_root=target_config.path,
                server_path=target_config.server_path,
                expected_target_identity=expected_target_identity,
                retire_target=retire_target,
                expected_retire_identity=expected_retire_identity,
            ))
            if in_place and (action == "move" or target == snapshot.path):
                video_placements[snapshot.path] = InPlaceVideoPlacement(
                    target, work_root_for_plan(plan, destination_dir), planner._plan_identity(plan), plan.season, group_id,
                )

            for subtitle_plan in planning_result.subtitle_plans_by_video.get(
                plan.file_id, []
            ):
                subtitle_snapshot = snapshots_by_id.get(
                    str(subtitle_plan.file.file_id)
                )
                if subtitle_snapshot is None:
                    continue
                subtitle_target = destination_dir / subtitle_plan.target_name(
                    plan.new_name
                )
                subtitle_action = "skip" if action == "skip" else "move"
                subtitle_note = "对应视频保留现有版本，字幕不移动" if action == "skip" else ""
                subtitle_target_identity = None
                if in_place:
                    if has_in_place_conflict(subtitle_snapshot, subtitle_target):
                        continue
                    if subtitle_target == subtitle_snapshot.path:
                        subtitle_action, subtitle_note = "skip", _ALREADY_IN_PLACE
                    elif target == snapshot.path:
                        subtitle_action, subtitle_note = "move", ""
                elif subtitle_action != "skip":
                    if subtitle_target in seen_targets:
                        raise LocalMediaServiceError(
                            f"本地整理计划包含重复字幕目标: {subtitle_target.name}"
                        )
                    seen_targets.add(subtitle_target)
                    try:
                        subtitle_target_identity = LocalFilesystemAdapter.regular_file_identity(subtitle_target)
                    except (LocalStorageError, OSError):
                        pass
                    if subtitle_target_identity is not None:
                        subtitle_action, subtitle_note = "replace", "随视频替换现有字幕"
                local_plans.append(LocalMovePlan(
                    subtitle_snapshot,
                    subtitle_target,
                    "subtitle",
                    group_id,
                    action=subtitle_action,
                    note=subtitle_note,
                    provider=target_config.provider,
                    library_id=target_config.library_id,
                    library_name=target_config.library_name,
                    local_target_root=target_config.path,
                    server_path=target_config.server_path,
                    expected_target_identity=(
                        subtitle_target_identity
                        if subtitle_action == "replace" else None
                    ),
                ))

            mapping = episode_mappings.get(plan.file_id)
            matches.append({
                "tmdb_id": match.tmdb_id,
                "title": match.title,
                "year": match.year,
                "media_type": match.media_type,
                "confidence": match.confidence,
                "provider": planner._match_provider(match),
                "external_id": planner._match_external_id(match),
                "source_name": snapshot.path.name,
                "target_name": plan.new_name,
                "season": plan.season,
                "episode": plan.episode,
                "source_season": plan.source_season,
                "source_episode": plan.source_episode,
                "episode_mapping": (
                    mapping.to_dict()
                    if mapping is not None
                    else (
                        plan.episode_mapping.to_dict()
                        if plan.episode_mapping is not None else {}
                    )
                ),
                "category": plan.main_category,
                "target_root": target_config.path,
            })

        retained_sidecars: list[LocalMovePlan] = []
        if in_place and video_placements:
            sidecars = plan_in_place_sidecars(
                current, video_placements, source_root=inspection.root,
                include_work_sidecars=inspection.selected_path.is_dir(),
            )
            target_counts = Counter(
                (item.target.parent, item.target.name.casefold())
                for item in sidecars if item.target != item.source.path
            )
            in_place_target = targets[0]
            for item in sidecars:
                target = item.target
                reason = item.retained_reason
                if target_counts[(target.parent, target.name.casefold())] > 1:
                    reason = "多个附属文件指向同一目标，已保留在来源"
                if not reason:
                    reason = in_place_conflict_reason(item.source, target)
                if reason:
                    target = item.source.path
                action = "skip" if target == item.source.path else "move"
                sidecar_plan = LocalMovePlan(
                    item.source, target, item.source.role, item.media_group,
                    action=action, note=reason or (_ALREADY_IN_PLACE if action == "skip" else ""),
                    provider=in_place_target.provider, library_id=in_place_target.library_id,
                    library_name=in_place_target.library_name, local_target_root=in_place_target.path,
                    server_path=in_place_target.server_path,
                )
                local_plans.append(sidecar_plan)
                if reason:
                    retained_sidecars.append(sidecar_plan)

        if not local_plans and pending_confirmations:
            first = pending_confirmations[0]
            candidates = first.get("candidates") or []
            return {
                "inspection_id": inspection_id,
                "status": "requires_manual",
                "reason": first.get("reason") or "媒体识别结果需要人工确认",
                "candidate": first.get("candidate") or {},
                "candidates": candidates,
                "pending_confirmations": pending_confirmations,
                "files": [{"name": item.path.name} for item in videos],
                "snapshot_digest": inspection.digest,
                "plans": [],
                "cloud_write": False,
                "rules_snapshot": effective_rules_snapshot,
                "numbering_mode": normalized_numbering_mode,
                "_task_identity": task_identity,
            }

        # Web 写票据覆盖整个计划，扫描/通知的源 digest 保持原契约。
        preview_candidate = (requested_tmdb_id, effective_media_type)
        preview_digest = f"preview:{inspection.digest}:" + hashlib.sha256(json.dumps({
            "source": inspection.digest,
            "root": str(inspection.root),
            "selected_path": str(inspection.selected_path),
            "mode": source.mode,
            "rules": effective_rules_snapshot,
            "candidate": preview_candidate,
            "position": [season_override, episode_override, normalized_numbering_mode],
            "plans": [asdict(item) for item in local_plans],
            "cleanup": [asdict(item) for item in cleanup_candidates],
        }, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()
        # 票据继续绑定规则与最终文件动作。探测快照只是用于复算的持久输入。
        saved_rules_snapshot = (
            effective_rules_snapshot if automatic else self._serialize_rules_snapshot(
                rules, _SourceProbeSnapshot(inspection.digest, used_profiles),
                preview_candidate=preview_candidate,
            )
        )
        inspection.manual_task = {
            "snapshot_digest": preview_digest,
            "tmdb_id": requested_tmdb_id, "media_type": effective_media_type,
            "rules_snapshot": saved_rules_snapshot,
            "season_override": season_override, "episode_override": episode_override,
            "numbering_mode": normalized_numbering_mode,
        }
        return {
            "inspection_id": inspection_id,
            "status": "planned",
            "digest": inspection.digest,
            "preview_digest": preview_digest,
            "cloud_write": False,
            "rules_snapshot": saved_rules_snapshot,
            "numbering_mode": normalized_numbering_mode,
            "position_overrides": {
                "season": season_override,
                "episode": episode_override,
            },
            "numbering": {
                "mode": normalized_numbering_mode,
                "changed": sum(
                    1 for item in episode_mappings.values() if item.changed
                ),
            },
            "matches": matches,
            "pending_confirmations": pending_confirmations,
            "planning_stats": planning_stats,
            "plans": [
                {
                    "source_path": item.source.relative_path,
                    "target_path": str(item.target),
                    "target_name": item.target.name,
                    "role": item.role,
                    "media_group": item.media_group,
                    "action": item.action,
                    "note": item.note,
                }
                for item in local_plans
            ],
            "subtitle_skipped": [
                {"reason": str(reason)}
                for reason in planning_stats.get("subtitle_reasons", [])
            ],
            "cleanup": [
                {
                    "name": item.snapshot.path.name,
                    "reason": item.reason,
                    "reason_code": item.reason_code,
                }
                for item in cleanup_candidates
            ],
            "retained": [
                {
                    "name": path.name,
                    "reason": "疑似 sample/proof 视频，已保留且不自动归档",
                    "reason_code": "sample-review",
                }
                for path in sorted(retained_sample_paths)
            ] + [
                {"name": item.source.path.name, "reason": item.note, "reason_code": "sidecar-retained"}
                for item in retained_sidecars
            ],
            "_move_plans": local_plans,
            "_in_place": in_place,
            "_cleanup_candidates": cleanup_candidates,
            "_retained_paths": [
                str(path) for path in sorted(retained_sample_paths)
            ] + [str(item.source.path) for item in retained_sidecars],
        }

    @staticmethod
    def _refresh_plans(plans: list[LocalMovePlan]) -> tuple[str, list[str]]:
        """持久提交映射后的变化路径，绑定由刷新消费者延迟校验。"""
        from app.modules.media_refresh_coordinator import enqueue_media_refresh_paths

        warnings: list[str] = []
        bound_paths: dict[tuple[str, str, str, str], set[str]] = {}
        unbound_paths: set[str] = set()
        for item in plans:
            provider = item.provider.strip().lower()
            library_id = item.library_id.strip()
            library_name = item.library_name.strip()
            target_parent = str(item.target.parent)
            if not provider:
                unbound_paths.add(target_parent)
                continue
            if not library_id and not library_name:
                warnings.append(f"{provider} 目标缺少媒体库绑定，已跳过刷新")
                continue
            server_path = str(getattr(item, "server_path", "") or "").strip()
            if server_path:
                local_root = str(getattr(item, "local_target_root", "") or "").strip()
                try:
                    target_parent = MediaServerPathMapping(
                        local_root, server_path,
                    ).apply(target_parent)
                except ValueError as exc:
                    warnings.append(
                        f"{provider} 服务端路径映射无效，已跳过刷新: {exc}"
                    )
                    continue
            bound_paths.setdefault(
                (provider, library_id, library_name, "server" if server_path else "local"), set(),
            ).add(target_parent)

        queued = False
        if unbound_paths:
            try:
                receipts = enqueue_media_refresh_paths(sorted(unbound_paths))
            except Exception as exc:
                warnings.append(f"媒体库刷新入队失败: {exc}")
            else:
                queued = "queued" in receipts.values()
                warnings.extend(f"{label} 刷新入队失败" for label, status in receipts.items() if status == "failed")

        # 文件已落盘：先保存绑定和映射后的路径，再由统一消费者查询/校验媒体库。
        # 此处不做网络 I/O，媒体服务器临时不可用也不会丢掉刷新意图。
        for (provider, library_id, library_name, path_space), paths in sorted(bound_paths.items()):
            receipt = enqueue_media_refresh_paths(
                sorted(paths), providers=(provider,),
                library_binding={"id": library_id, "name": library_name, "path_space": path_space},
            )
            label = {"jellyfin": "Jellyfin", "emby": "Emby"}.get(provider, provider)
            if receipt.get(label) == "queued":
                queued = True
            else:
                warnings.append(f"{label} 刷新入队失败 {library_name or library_id}")
        return ("failed" if warnings else "queued" if queued else "skipped"), warnings

    @staticmethod
    def _committed_move_failure_message(
        exc: Exception,
        moved_targets: list[str],
        *,
        rollback_incomplete: bool = False,
        qb_task_retired: bool = False,
    ) -> str:
        if rollback_incomplete:
            prefix = db.LOCAL_MEDIA_INCOMPLETE_ROLLBACK_ERROR_PREFIX
        elif qb_task_retired and not moved_targets:
            prefix = db.LOCAL_MEDIA_RETIRED_QB_ERROR_PREFIX
        else:
            prefix = db.LOCAL_MEDIA_POST_MOVE_ERROR_PREFIX
        error_text = str(exc or type(exc).__name__).strip() or type(exc).__name__
        message = f"{prefix}：{error_text}"
        if moved_targets:
            visible = moved_targets[:10]
            suffix = "、".join(visible)
            if len(moved_targets) > len(visible):
                suffix += f" 等 {len(moved_targets)} 项"
            message += f"；已移动目标：{suffix}"
        return message[:4000]

    @staticmethod
    def _persist_committed_move_failure(
        owner: str, task_id: int, diagnostic: str, archive_snapshot: str = "",
    ) -> None:
        try:
            local_media_repo.update_local_media_task(
                task_id,
                owner=owner,
                status="requires_manual",
                warning=diagnostic,
                error=diagnostic,
                completed_at=None,
                **({"rules_snapshot": archive_snapshot} if archive_snapshot else {}),
            )
        except Exception as persist_exc:
            # 原始失败可能正是数据库瞬时异常；仍尽最大努力记录，且绝不能
            # 因二次落库失败转而恢复已提交移动任务的 qB。
            logger.error(
                "持久化本地媒体提交后异常失败 task=%s type=%s",
                task_id,
                type(persist_exc).__name__,
            )

    @_local_media_operation
    def prepare_task(self, owner: str, task_id: int, *, qb_client=None) -> dict[str, Any]:
        """只读预热一个任务的识别与探测缓存，不改变任务状态或文件。"""
        task = local_media_repo.get_local_media_task(task_id, owner=owner)
        if task is None:
            raise LocalMediaServiceError("本地媒体任务不存在")
        source = local_media_repo.get_local_media_source(task.source_id, owner=owner)
        if source is None:
            raise LocalMediaServiceError("本地媒体来源不存在")
        if source.media_type == "nsfw":
            raise LocalMediaServiceError("成人番号来源保持串行识别")
        explicit_preview = task.snapshot_digest.startswith("preview:")
        if not explicit_preview and self._uses_in_place_target(
            Path(source.local_root), local_media_repo.list_local_library_targets(task.source_id, owner=owner),
        ):
            return {"task_id": task_id, "status": "requires_manual", "pending_confirmations": 0}
        inspection_id = ""
        try:
            inspection = self._inspect_task_source(task, qb_client=qb_client)
            inspection_id = str(inspection.get("inspection_id") or "")
            if explicit_preview and task.snapshot_digest.split(":", 2)[1] != inspection["digest"]:
                return {"task_id": task_id, "status": "requires_manual", "pending_confirmations": 0}
            tmdb_id, media_type = self._task_preview_candidate(task)
            preview = self.preview(
                owner, inspection_id, tmdb_id, media_type,
                rules_snapshot=task.rules_snapshot,
                automatic=not explicit_preview and task.trigger in {"scan", "qb_completed"},
                season_override=task.season_override,
                episode_override=task.episode_override,
                numbering_mode=task.numbering_mode,
            )
            return {
                "task_id": task_id,
                "status": str(preview.get("status") or ""),
                "pending_confirmations": len(
                    preview.get("pending_confirmations") or []
                ),
            }
        finally:
            if inspection_id:
                self.inspections.discard(owner, inspection_id)

    @staticmethod
    def _assert_no_active_task_path_overlap(owner: str, selected_path: Path) -> None:
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT id,content_path FROM local_media_tasks "
                "WHERE owner=? AND status NOT IN ('completed','failed') ORDER BY id",
                ((owner or "").strip(),),
            ).fetchall()
        for row in rows:
            try:
                task_path = Path(canonical_local_media_content_path(row["content_path"]))
            except ValueError:
                continue
            if local_media_paths_overlap(selected_path, task_path):
                raise LocalMediaServiceError(
                    "该条目与未完成的本地媒体任务路径重叠，请先完成或清理相关任务"
                )

    @staticmethod
    def _qb_path_guard_settings(source: LocalMediaSource) -> dict[str, str] | None:
        if source.qb_profile not in CONFIGURED_LOCAL_QB_PROFILES:
            return None
        settings = config.get_many(("QB_URL", "QB_USERNAME", "QB_PASSWORD", "QB_API_KEY"))
        return settings if settings["QB_URL"].strip() else None

    @staticmethod
    @contextmanager
    def _configured_qb_guard(settings: dict[str, str]):
        from app.modules.qb_control import configured_qb_client

        client = None
        try:
            try:
                client = configured_qb_client(settings)
                torrents = client.list_torrents()
            except Exception as exc:
                logger.warning("本地文件写入前核验 qB 下载失败 type=%s", type(exc).__name__)
                raise _LocalQBWriteBlocked("无法核验当前 qB 下载状态，已保留本地条目，请稍后重试") from exc
            yield client, torrents
        finally:
            close_qbittorrent_client(client)

    @staticmethod
    def _qb_manifest(
        qb_client, torrent: TorrentTask, *, owner_task: LocalMediaTask | None = None,
    ) -> set[tuple[str, ...]]:
        files = qb_client.get_torrent_files(torrent.hash)
        if not isinstance(files, list) or not files:
            raise PathMappingError("qB 文件清单为空或无效")
        # 保护其他种子时保留其全部引用。只有当前种子能按已确认范围筛选。
        paths = {
            qb_file_relative_to_content(torrent.save_path, torrent.content_path, entry.name): entry
            for entry in files
        }
        if owner_task is None:
            return set(paths)
        if len(paths) != len(files):
            raise PathMappingError("qB 文件路径重复")
        for entry in files:
            if entry.priority is not None and (type(entry.priority) is not int or entry.priority not in {0, 1, 6, 7}):
                raise PathMappingError("qB 文件优先级无效")
        selection = download_requests_repo.local_task_qb_selection(owner_task.id)
        if selection is None:
            return {path for path, entry in paths.items() if entry.priority != 0 and entry.progress == 1.0}
        identities = {file.index: (file.name, file.size) for file in files}
        if len(identities) != len(files):
            raise PathMappingError("qB 文件索引重复")
        selected = QBFileSelection(**selection).indexes(identities)
        if any(file.priority is None or (file.index in selected) != (file.priority > 0) for file in files):
            raise PathMappingError("qB 选集与当前下载优先级不一致")
        relatives = {path for path, entry in paths.items() if entry.index in selected}
        for relative in relatives:
            entry = paths[relative]
            path = Path(owner_task.content_path).joinpath(*relative)
            if entry.progress != 1.0 or LocalFilesystemAdapter.regular_file_identity(path)[0] != entry.size:
                raise PathMappingError("qB 选集文件未完成或大小已变化")
        return relatives

    @classmethod
    def _qb_owned_files(cls, qb_client, task: LocalMediaTask, torrent: TorrentTask) -> _QBOwnedFiles:
        try:
            relatives = cls._qb_manifest(qb_client, torrent, owner_task=task)
            if not relatives:
                raise PathMappingError("qB 文件清单中没有已下载完成的文件")
        except Exception as exc:
            logger.warning("读取原 qB 种子文件清单失败 type=%s", type(exc).__name__)
            raise _LocalQBWriteBlocked("无法核验原 qB 种子的文件清单，已保留源文件，请核对下载器后重试") from exc
        return _QBOwnedFiles(
            task.id, task.qb_identity, frozenset(Path(task.content_path).joinpath(*parts) for parts in relatives),
        )

    @classmethod
    def _qb_protected_paths(
        cls, source: LocalMediaSource, qb_client, torrents: list[TorrentTask], *,
        in_place: bool, touched_paths: set[Path], exclude_hash: str = "",
    ) -> _QBProtectedPaths:
        """未完成任务保护写入目录，已完成种子按文件清单保护实际引用。"""
        protected = _QBProtectedPaths()
        excluded = exclude_hash.strip().casefold()
        tasks = torrents if not excluded else [
            torrent for torrent in torrents if torrent.hash.strip().casefold() != excluded
        ]
        if not tasks:
            return protected
        touched = {cls._qb_local_path(path) for path in touched_paths}
        touched_parents = {parent for path in touched for parent in (path, *path.parents)}

        def overlaps_touch(path: Path) -> bool:
            canonical = cls._qb_local_path(path)
            return canonical in touched_parents or any(parent in touched for parent in canonical.parents)

        try:
            sources = [source]
            for peer in local_media_repo.list_local_media_sources(owner=source.owner):
                if peer.id == source.id or peer.qb_profile not in CONFIGURED_LOCAL_QB_PROFILES:
                    continue
                try:
                    peer_root = require_container_absolute_path(peer.local_root, label="来源目录")
                    if peer_root.is_dir():
                        sources.append(peer)
                except PathMappingError:
                    continue
            targets = local_media_repo.list_local_library_targets(owner=source.owner)
            in_place_sources = set(in_place_source_roots(sources[1:], targets))
            if in_place:
                in_place_sources.add(source.id)
            for task in tasks:
                content_path = (task.content_path or "").strip()
                save_path = (task.save_path or "").strip()
                raw_path = normalize_qb_path(content_path or save_path)
                if not raw_path:
                    raise _LocalQBWriteBlocked("无法核验未完成的 qB 下载路径，已保留本地条目")
                mappings, inferred = qb_source_mappings(
                    raw_path, save_path, sources, in_place_sources=in_place_sources,
                )
                if inferred and content_path and save_path and not mappings and any(
                    not item.qb_path_prefix.strip() and item.id not in in_place_sources for item in sources
                ) and normalize_qb_path(save_path) in {"", "/", "//"}:
                    raise PathMappingError("qB 路径前缀不能是文件系统根目录")
                mapped_paths = set()
                for mapping in mappings.values():
                    parts = mapping.relative_parts(raw_path)
                    if inferred:
                        if not content_path or not parts:
                            continue
                        first_entry = mapping.local_root / parts[0]
                        if not (first_entry.exists() or first_entry.with_name(first_entry.name + ".!qB").exists()):
                            continue
                    mapped_paths.add(mapping.local_root.joinpath(*parts))
                # qB 也可能直接在本机归档根下载或做种。显式来源映射仍优先。
                if inferred and raw_path.startswith("/") and not raw_path.startswith("//"):
                    direct_path = Path(raw_path)
                    if any(direct_path.is_relative_to(target.path) for target in targets):
                        mapped_paths.add(direct_path)
                if not is_qb_torrent_complete(task.state, task.progress):
                    protected.downloading.update(mapped_paths)
                    continue
                roots = {path for path in mapped_paths if overlaps_touch(path)}
                if not roots:
                    continue
                try:
                    relatives = cls._qb_manifest(qb_client, task)
                except Exception as exc:
                    logger.warning("无法核对其他已完成 qB 种子的文件清单，保护其内容路径 type=%s", type(exc).__name__)
                    protected.completed.update(roots)
                else:
                    protected.completed.update(path for root in roots for parts in relatives
                                               if overlaps_touch(path := root.joinpath(*parts)))
            return protected
        except _LocalQBWriteBlocked:
            raise
        except Exception as exc:
            logger.warning("本地文件写入前映射 qB 下载路径失败 type=%s", type(exc).__name__)
            raise _LocalQBWriteBlocked("无法核验其他 qB 任务的路径，已保留本地条目") from exc

    @staticmethod
    def _qb_local_path(path: Path) -> Path:
        # qB 可给未完成的文件加 .!qB，API 内容路径仍可能是完成后的文件名。
        if len(path.name) > 4 and path.name.casefold().endswith(".!qb"):
            path = path.with_name(path.name[:-4])
        return Path(canonical_local_media_content_path(path))

    @classmethod
    def _qb_overlapping_paths(cls, paths: set[Path], protected_paths: set[Path]) -> set[Path]:
        if not protected_paths or not paths:
            return set()
        protected = {cls._qb_local_path(path) for path in protected_paths}
        protected_ancestors = {parent for path in protected for parent in (path, *path.parents)}
        return {path for path in paths if (resolved := cls._qb_local_path(path)) in protected_ancestors
                or any(parent in protected for parent in resolved.parents)}

    def _assert_qb_move_paths_available(self, paths: set[Path], protected: _QBProtectedPaths) -> None:
        if self._qb_overlapping_paths(paths, protected.downloading):
            raise _LocalQBWriteBlocked("整理路径关联的 qB 下载尚未完成，已保留源文件，请在下载完成后重试")
        if self._qb_overlapping_paths(paths, protected.completed):
            raise _LocalQBWriteBlocked("其他已完成的 qB 种子仍引用整理路径或文件清单无法核验，已保留源文件")

    @_local_media_operation
    def preview_media_item_trash(
        self, owner: str, source_id: int, path: Path | str, expected_identity: dict[str, Any],
    ) -> dict[str, Any]:
        source = local_media_repo.get_local_media_source(source_id, owner=owner)
        if source is None:
            raise LocalMediaServiceError("本地媒体来源不存在")
        root = require_container_absolute_path(source.local_root, label="来源目录")
        selected = assert_within(Path(path), root)
        if contains_configured_root(selected, _local_media_recycle_roots(owner)):
            raise LocalMediaServiceError(TRASH_CONFIGURED_ROOT_ERROR)
        return preview_candidate_trash(source, selected, expected_identity)

    @_local_media_operation
    def move_media_item_to_trash(
        self,
        owner: str,
        source_id: int,
        path: Path | str,
        expected_identity: dict[str, Any],
    ) -> Path:
        """在统一本地媒体 Writer 内把一级媒体条目移入可恢复回收区。"""
        with _local_media_write_lease():
            source = local_media_repo.get_local_media_source(source_id, owner=owner)
            if source is None:
                raise LocalMediaServiceError("本地媒体来源不存在")
            root = require_container_absolute_path(source.local_root, label="来源目录")
            selected = assert_within(Path(path), root)
            if selected == root or selected.parent != root:
                raise LocalMediaServiceError("仅允许删除来源根目录下的一级媒体条目")
            if contains_configured_root(selected, _local_media_recycle_roots(owner)):
                raise LocalMediaServiceError(TRASH_CONFIGURED_ROOT_ERROR)
            self._assert_no_active_task_path_overlap(owner, selected)
            with qb_control_write_lease():
                settings = self._qb_path_guard_settings(source)
                if settings is not None:
                    targets = local_media_repo.list_local_library_targets(source_id, owner=owner)
                    with self._configured_qb_guard(settings) as (client, torrents):
                        downloading = [
                            torrent for torrent in torrents
                            if not is_qb_torrent_complete(torrent.state, torrent.progress)
                        ]
                        protected = self._qb_protected_paths(
                            source, client, downloading, in_place=self._uses_in_place_target(root, targets),
                            touched_paths={selected},
                        )
                    self._assert_qb_move_paths_available({selected}, protected)
                with local_media_roots_guard():
                    if local_media_repo.get_local_media_source(source_id, owner=owner) != source:
                        raise LocalMediaServiceError("媒体来源已变化，请刷新后重试")
                    if contains_configured_root(selected, _local_media_recycle_roots(owner)):
                        raise LocalMediaServiceError(TRASH_CONFIGURED_ROOT_ERROR)
                    self._assert_no_active_task_path_overlap(owner, selected)
                    return move_candidate_to_trash(source, selected, expected_identity)

    @_local_media_operation
    def execute_task(self, owner: str, task_id: int, *, qb_client=None) -> dict[str, Any]:
        with _local_media_write_lease():
            return self._execute_task_under_writer(
                owner, task_id, qb_client=qb_client,
            )

    @staticmethod
    def _assert_automatic_source_available(owner: str, path: str) -> None:
        targets = local_media_repo.list_local_library_targets(owner=owner)
        if overlaps_local_root(path, configured_local_roots(target.path for target in targets)):
            raise LocalMediaServiceError(LOCAL_ARCHIVE_MANUAL_ONLY)

    @staticmethod
    def _completed_qb_snapshot(
        qb_client, task: LocalMediaTask, source: LocalMediaSource, *, in_place: bool,
        torrents: list[TorrentTask] | None = None,
    ) -> tuple[TorrentTask, list[TorrentTask]]:
        """核对已绑定的原种子并保留同一次读取的任务清单。"""
        try:
            if torrents is None:
                torrents = qb_client.list_torrents()
            matches = [torrent for torrent in torrents if torrent.hash.strip().casefold() == task.qb_hash.casefold()]
        except Exception as exc:
            raise _LocalQBWriteBlocked("无法读取 qB 下载状态，已保留源文件，请检查下载器后重试") from exc
        if len(matches) != 1:
            raise _LocalQBWriteBlocked("无法核对原 qB 下载任务，已保留源文件，请检查对应种子后重试")
        if not task.qb_identity:
            raise _LocalQBWriteBlocked("原任务缺少入队时的 qB 种子身份，已保留源文件和种子，请人工核对")
        torrent = matches[0]
        if not is_qb_torrent_complete(torrent.state, torrent.progress):
            raise _LocalQBWriteBlocked("qB 下载尚未完成或正在校验，已保留源文件，请在下载完成后重试")
        if type(torrent.added_on) is not int or torrent.added_on <= 0:
            raise _LocalQBWriteBlocked("qB 未提供可核对的原任务添加时间，已保留源文件")
        root = Path(source.local_root)
        peers = [item for item in local_media_repo.list_local_media_sources(owner=source.owner) if item.id != source.id]
        targets = local_media_repo.list_local_library_targets(owner=source.owner)
        in_place_sources = set(in_place_source_roots(peers, targets))
        if in_place:
            in_place_sources.add(source.id)
        # 即使原任务允许手动整理，也要按当前配置与其他可接管来源一同核验。
        mappings = strongest_qb_source_mappings(
            torrent.content_path, torrent.save_path, [source, *qb_import_sources(peers, in_place_sources)],
            in_place_sources=in_place_sources,
        )
        mapping = mappings.get(source.id)
        try:
            if mapping is not None:
                mapped = assert_within(root.joinpath(*mapping.relative_parts(torrent.content_path)), root)
                if mapped == Path(task.content_path):
                    if qb_torrent_identity(torrent, getattr(qb_client, "url", "")) != task.qb_identity:
                        raise _LocalQBWriteBlocked("qB 下载器或种子实例已变化，已保留源文件和种子")
                    return torrent, torrents
        except (PathMappingError, OSError):
            pass
        raise _LocalQBWriteBlocked("qB 下载路径与整理任务已不一致，已保留源文件，请核对来源目录和路径映射")

    def _wait_for_qb_stop(
        self, qb_client, task: LocalMediaTask, source: LocalMediaSource, *, in_place: bool,
    ) -> tuple[TorrentTask, list[TorrentTask]]:
        # qB 先确认受理停止请求，稍后才在任务清单中发布停止状态。
        deadline = time.monotonic() + _QB_STOP_WAIT_SECONDS
        while time.monotonic() < deadline:
            current, torrents = self._completed_qb_snapshot(qb_client, task, source, in_place=in_place)
            if current.state.strip().casefold() in _QB_STOPPED_COMPLETE_STATES:
                return current, torrents
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(_QB_STOP_POLL_SECONDS, remaining))
        raise _LocalQBWriteBlocked("qB 暂停未生效，已保留源文件，请检查下载器后重试")

    def _verify_same_stopped_qb_torrent(
        self, qb_client, task: LocalMediaTask, source: LocalMediaSource, *, in_place: bool,
        torrents: list[TorrentTask] | None = None,
    ) -> list[TorrentTask]:
        current, torrents = self._completed_qb_snapshot(qb_client, task, source, in_place=in_place, torrents=torrents)
        if current.state.strip().casefold() not in _QB_STOPPED_COMPLETE_STATES:
            raise _LocalQBWriteBlocked("qB 种子暂停状态已变化")
        return torrents


    @staticmethod
    def _qb_endpoint_fingerprint(qb_client) -> str:
        return qb_endpoint_fingerprint(getattr(qb_client, "url", ""))

    def _archived_qb_snapshot(
        self, qb_client, task: LocalMediaTask, source: LocalMediaSource, *,
        in_place: bool, original_qb_endpoint: str,
    ) -> tuple[list[TorrentTask], bool]:
        torrents = qb_client.list_torrents()
        absent = not any(torrent.hash.strip().casefold() == task.qb_hash.casefold() for torrent in torrents)
        if absent:
            if not original_qb_endpoint or self._qb_endpoint_fingerprint(qb_client) != original_qb_endpoint:
                raise _LocalQBWriteBlocked("原种子已不在清单，无法核对原下载器，已保留来源文件")
        else:
            if task.qb_binding_released:
                raise _LocalQBWriteBlocked("同哈希已有其他下载实例，请在原下载器确认旧种子已不在清单")
            self._verify_same_stopped_qb_torrent(qb_client, task, source, in_place=in_place, torrents=torrents)
        return torrents, absent

    @staticmethod
    def _retire_archived_qb(qb_client, qb_hash: str, *, absent: bool) -> None:
        """只提交一次移除。未核实消失时保留归档凭据和来源文件。"""
        if absent:
            return
        if qb_client.delete_torrents(qb_hash, delete_files=False) is False:
            raise LocalMediaServiceError("qB 未受理种子移除")
        try:
            present = any(item.hash.strip().casefold() == qb_hash.casefold() for item in qb_client.list_torrents())
        except Exception as exc:
            raise _QBRemovalUnconfirmed(QB_REMOVAL_UNCONFIRMED) from exc
        if present:
            raise _QBRemovalUnconfirmed(QB_REMOVAL_UNCONFIRMED)

    @staticmethod
    def _save_archive_receipt(rules_snapshot: str, receipt: _LocalArchiveReceipt) -> str:
        payload = json.loads(rules_snapshot)
        payload[LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD] = asdict(receipt)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)

    @staticmethod
    def _read_archive_receipt(task: LocalMediaTask) -> _LocalArchiveReceipt | None:
        payload = json.loads(task.rules_snapshot or "{}").get(LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD)
        if payload is None:
            return None
        if payload["operation_token"] != task.operation_token:
            raise LocalMediaServiceError("归档凭据与本次整理操作不一致")
        cleanup_candidates = []
        for item in payload["cleanup_candidates"]:
            snapshot = item["snapshot"]
            cleanup_candidates.append(CleanupCandidate(
                LocalFileSnapshot(
                    Path(snapshot["path"]), snapshot["relative_path"], snapshot["size"], snapshot["mtime_ns"],
                    snapshot["device"], snapshot["inode"], snapshot["role"],
                ),
                item["reason_code"], item["reason"],
            ))
        return _LocalArchiveReceipt(
            operation_token=payload["operation_token"],
            published={path: tuple(identity) for path, identity in payload["published"].items()},
            cleanup_candidates=cleanup_candidates,
            warnings=payload["warnings"], directory=payload["directory"],
            qb_endpoint=payload["qb_endpoint"], file_status=payload["file_status"],
        )

    @staticmethod
    def _verify_archive_target(target: Path, expected: tuple[int, int, int, int]) -> None:
        if LocalFilesystemAdapter.regular_file_identity(target) != expected:
            raise LocalMediaServiceError(f"归档目标文件与已写入的记录不一致: {target.name}")

    def _verify_published_archive(
        self, task: LocalMediaTask, source: LocalMediaSource, targets: list[LocalLibraryTarget],
        receipt: _LocalArchiveReceipt | None, *, require_vacated_source: bool = True,
    ) -> tuple[list[LocalMovePlan], list[MovedItem]]:
        items = [
            row for row in local_media_repo.list_local_media_task_items(task.id, owner=task.owner)
            if row["action"] in {"move", "replace"}
        ]
        steps = [
            row for row in local_media_repo.list_local_media_operation_steps(task.id, owner=task.owner)
            if row["operation_token"] == task.operation_token
        ]
        paths = {(row["source_path"], row["target_path"]) for row in items}
        if (not items and receipt is None
                or len(steps) != len(items)
                or {(step["source_path"], step["target_path"]) for step in steps} != paths
                or any(step["status"] != "completed" or step["action"] not in {"rename", "replace", "copy_verify_delete"}
                       for step in steps)
                or receipt is not None and set(receipt.published) != {target_path for _, target_path in paths}):
            raise LocalMediaServiceError("归档步骤尚未全部完成或缺少可核验的记录，需人工检查源文件和目标文件")
        if receipt is None and any(step["action"] == "replace" for step in steps):
            raise LocalMediaServiceError("旧归档缺少替换提交的记录，需先人工核验替换备份")

        steps_by_path = {(step["source_path"], step["target_path"]): step for step in steps}
        source_root = require_container_absolute_path(source.local_root, label="来源目录")
        target_roots = sorted(targets, key=lambda item: len(Path(item.path).parts), reverse=True)
        plans: list[LocalMovePlan] = []
        moved: list[MovedItem] = []
        for item in items:
            original = assert_within(Path(item["source_path"]), source_root)
            target = Path(item["target_path"])
            target_config = next((item for item in target_roots if target.is_relative_to(Path(item.path))), None)
            if require_vacated_source:
                try:
                    original.lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise LocalMediaServiceError(f"归档源文件位置已被占用: {original.name}")
            if target_config is None or assert_within(target, Path(target_config.path)) != target:
                raise LocalMediaServiceError(f"归档来源或目标范围已变化: {target.name}")
            snapshot = LocalFileSnapshot(
                original, original.relative_to(source_root).as_posix(),
                item["size"], item["mtime_ns"], item["device"], item["inode"], item["role"],
            )
            step = steps_by_path[(item["source_path"], item["target_path"])]
            if receipt is not None:
                expected = receipt.published[str(target)]
            elif step["published_identity"]:
                saved_identity = json.loads(step["published_identity"])
                if not isinstance(saved_identity, list) or len(saved_identity) != 4 or any(
                    type(value) is not int for value in saved_identity
                ):
                    raise LocalMediaServiceError(f"归档目标文件身份无效: {target.name}")
                expected = tuple(saved_identity)
            elif step["action"] == "rename":
                expected = snapshot.identity
            else:
                raise LocalMediaServiceError(f"归档缺少已核验的目标文件身份: {target.name}")
            self._verify_archive_target(target, expected)
            plans.append(LocalMovePlan(
                snapshot, target, item["role"], item["media_group"], action=item["action"],
                provider=target_config.provider, library_id=target_config.library_id,
                library_name=target_config.library_name, local_target_root=target_config.path,
                server_path=target_config.server_path,
            ))
            copied = step["action"] == "copy_verify_delete" or expected[2] != snapshot.device
            moved.append(MovedItem(original, target, item["role"], copied, expected))
        return plans, moved

    def _verify_restored_move_plan(
        self, task: LocalMediaTask, source: LocalMediaSource, diagnostic: str,
    ) -> set[tuple[str, str, str, str]] | None:
        if ((not task.qb_hash and not task.snapshot_digest.startswith("preview:")) or task.qb_binding_released
                or not diagnostic.startswith(db.LOCAL_MEDIA_INTERRUPTED_WRITE_ERROR_PREFIX)
                or self._read_archive_receipt(task) is not None):
            return None
        items = local_media_repo.list_local_media_task_items(task.id, owner=task.owner)
        moves = {(row["source_path"], row["target_path"]) for row in items if row["action"] == "move"}
        # 历史替换没有冻结被替换路径和旧版本身份，不能按普通移动重试。
        if not moves or any(row["action"] not in {"move", "skip"} for row in items):
            return None
        steps = [step for step in local_media_repo.list_local_media_operation_steps(task.id, owner=task.owner)
                 if step["operation_token"] == task.operation_token]
        if not steps or any(
            step["action"] not in {"rename", "copy_verify_delete"}
            or (step["source_path"], step["target_path"]) not in moves for step in steps
        ):
            return None
        root = require_container_absolute_path(source.local_root, label="来源目录")
        selected = Path(task.content_path)
        single_video = any(row["role"] == "video" and Path(row["source_path"]) == selected for row in items)
        for item in items:
            original = Path(item["source_path"])
            within_selection = original.is_relative_to(selected) or (
                single_video and item["role"] != "video" and original.parent == selected.parent
            )
            if not within_selection or assert_within(original, root) != original:
                raise LocalMediaServiceError(f"原整理来源范围已变化: {original.name}")
            try:
                identity = LocalFilesystemAdapter.regular_file_identity(original)
            except LocalContentChanged:
                return None  # 尚未全部还原，只能核验归档。
            if identity != (item["size"], item["mtime_ns"], item["device"], item["inode"]):
                raise LocalMediaServiceError(f"原文件身份已变化: {original.name}")
        targets = local_media_repo.list_local_library_targets(task.source_id, owner=task.owner)
        transaction = LocalMoveTransaction([root], [Path(item.path) for item in targets],
                                           operation_token=task.operation_token)
        for original, target in sorted(moves):
            transaction.verify_restored_move(Path(original), Path(target))
        return {(row["source_path"], row["target_path"], row["action"], row["media_group"]) for row in items}

    @staticmethod
    def _task_preview_candidate(task: LocalMediaTask, *, restored: bool = False) -> tuple[str, str]:
        if not task.snapshot_digest.startswith("preview:"):
            # qB 自动归档写回的识别结果不是原规划输入。
            if (restored and task.trigger == "qb_completed" and not task.confirmation_actor
                    and task.season_override is None and task.episode_override is None and task.numbering_mode == "auto"):
                return "", ""
            return task.tmdb_id, task.media_type
        payload = json.loads(task.rules_snapshot or "{}")
        if not isinstance(payload, dict):
            raise LocalMediaServiceError("原整理规则快照无效，已保留原整理记录")
        if _LOCAL_PREVIEW_CANDIDATE_FIELD in payload:
            candidate = payload[_LOCAL_PREVIEW_CANDIDATE_FIELD]
            if (isinstance(candidate, list) and len(candidate) == 2
                    and isinstance(candidate[0], str) and candidate[1] in ("movie", "tv")):
                return candidate[0], candidate[1]
            raise LocalMediaServiceError("原预览的识别输入记录无效，已保留原整理记录")
        # 旧票的 TMDB ID 也可能只是识别结果。手动季集或编号覆盖必须先选候选。
        if not restored or not task.tmdb_id or (
            task.season_override is not None or task.episode_override is not None or task.numbering_mode != "auto"
        ):
            return task.tmdb_id, task.media_type
        raise LocalMediaServiceError("缺少原预览的识别输入，无法区分手选和自动匹配，已保留原整理记录")

    @_local_media_operation
    def retry_qb_retirement(self, owner: str, task_id: int, *, qb_client) -> dict[str, Any]:
        """核验原归档，只补办 qB 移除并保留文件。"""
        with _local_media_write_lease(), qb_control_write_lease():
            task = local_media_repo.get_local_media_task(task_id, owner=owner)
            if task is None or not can_retry_qb_retirement(task):
                raise LocalMediaServiceError("任务当前无需重试移除 qB 种子")
            source = local_media_repo.get_local_media_source(task.source_id, owner=owner)
            if source is None:
                raise LocalMediaServiceError("原本地媒体来源不存在，需人工核验")
            targets = local_media_repo.list_local_library_targets(task.source_id, owner=owner)
            receipt = self._read_archive_receipt(task)
            if receipt is not None and receipt.file_status != "completed":
                raise LocalMediaServiceError("原文件归档尚待核验")
            try:
                _, absent = self._archived_qb_snapshot(
                    qb_client, task, source, in_place=self._uses_in_place_target(Path(source.local_root), targets),
                    original_qb_endpoint=receipt.qb_endpoint if receipt is not None else "",
                )
                # 原下载器已确认种子消失时，只校验归档回执并更新记录。
                _, moved = self._verify_published_archive(
                    task, source, targets, receipt, require_vacated_source=not absent,
                )
                if receipt is None:
                    # 旧记录只有步骤。原种子仍可核验时先补存同一份归档凭据。
                    archive_snapshot = self._save_archive_receipt(task.rules_snapshot or "{}", _LocalArchiveReceipt(
                        operation_token=task.operation_token,
                        published={str(item.target): item.published_identity for item in moved},
                        cleanup_candidates=[], warnings=[], directory=Path(task.content_path).is_dir(),
                        qb_endpoint=self._qb_endpoint_fingerprint(qb_client), file_status="completed",
                    ))
                    if not local_media_repo.update_local_media_task(task.id, owner=owner, rules_snapshot=archive_snapshot):
                        raise LocalMediaServiceError("原整理记录已变化")
                self._retire_archived_qb(qb_client, task.qb_hash, absent=absent)
                removed = True
            except _QBRemovalUnconfirmed:
                removed = False
            except (LocalMediaServiceError, PathMappingError):
                raise
            except Exception as exc:
                raise LocalMediaServiceError("暂时无法核实或移除原 qB 种子，请稍后重试") from exc
            warnings = [part for part in task.warning.split("；") if not local_media_qb_cleanup_warning({"warning": part})]
            if "来源垃圾文件已保留" in task.warning and "来源垃圾文件已保留" not in warnings:
                warnings.append("来源垃圾文件已保留")
            if not removed:
                warnings.append(QB_REMOVAL_UNCONFIRMED)
            if not local_media_repo.update_local_media_task(task.id, owner=owner, warning="；".join(warnings)):
                raise LocalMediaServiceError("已核验 qB 移除，但原整理记录已变化")
        from app.modules.telegram_download_lifecycle import refresh_local_archive_download_notifications

        refresh_local_archive_download_notifications(task_id)
        return {"task_id": task.id, "status": "completed", "qb_removed": removed}

    def _resume_archive_closeout(
        self, task: LocalMediaTask, source: LocalMediaSource, diagnostic: str, *, qb_client,
    ) -> dict[str, Any]:
        try:
            receipt = self._read_archive_receipt(task)
            if (diagnostic.startswith(db.LOCAL_MEDIA_INCOMPLETE_ROLLBACK_ERROR_PREFIX)
                    or receipt is not None and receipt.file_status != "completed"
                    or db.LOCAL_MEDIA_REPLACEMENT_BACKUP_WARNING_PREFIX in task.warning):
                raise LocalMediaServiceError("文件回滚或替换备份尚需人工处理，已保留原整理记录")
            targets = local_media_repo.list_local_library_targets(task.source_id, owner=task.owner)
            plans, moved = self._verify_published_archive(task, source, targets, receipt)
            rules = self._restore_rules_snapshot(task.rules_snapshot)[0] if task.rules_snapshot else OrganizeRules.from_config()
            in_place = self._uses_in_place_target(Path(source.local_root), targets)
            manage_qb = bool(task.qb_hash and (not in_place or moved))
            if manage_qb and qb_client is None:
                raise LocalMediaServiceError("qB 客户端不可用，已保留归档和整理记录")
            candidates = []
            for candidate in receipt.cleanup_candidates if receipt is not None else []:
                try:
                    candidate.snapshot.path.lstat()
                except FileNotFoundError:
                    continue
                candidates.append(candidate)
            warnings = list(receipt.warnings) if receipt is not None else []
            if receipt is None:
                warnings.append("旧整理记录未保存垃圾文件快照，来源垃圾文件已保留")
            with ExitStack() as qb_scope:
                active_paths = _QBProtectedPaths()
                if not manage_qb and (candidates or rules.clean_empty):
                    settings = self._qb_path_guard_settings(source)
                    if settings is not None:
                        qb_scope.enter_context(qb_control_write_lease())
                        client, torrents = qb_scope.enter_context(self._configured_qb_guard(settings))
                        active_paths = self._qb_protected_paths(
                            source, client, torrents, in_place=in_place,
                            touched_paths=self._qb_cleanup_paths(task, rules, candidates, {item.source.parent for item in moved}),
                        )
                return self._finish_archive(
                    task, source, rules, MoveTransactionResult(status="completed", moved=moved), plans,
                    warnings=warnings, cleanup_candidates=candidates, retained_paths=[],
                    selected_directory=receipt.directory if receipt is not None else Path(task.content_path).is_dir(),
                    qb_client=qb_client if manage_qb else None, qb_scope=qb_scope, active_qb_paths=active_paths,
                    in_place=in_place, archive_snapshot=task.rules_snapshot if receipt is not None else "",
                    resumed=True, original_qb_endpoint=receipt.qb_endpoint if receipt is not None else "",
                )
        except Exception as exc:
            return self._defer_archive_recovery(task, diagnostic, exc)

    def _defer_archive_recovery(self, task: LocalMediaTask, diagnostic: str, exc: Exception) -> dict[str, Any]:
        reason = f"{diagnostic.partition('；收尾待核验：')[0]}；收尾待核验：{exc}"[:4000]
        self._persist_committed_move_failure(task.owner, task.id, reason)
        return {"status": "requires_manual", "task_id": task.id, "reason": reason}

    @staticmethod
    def _qb_cleanup_paths(
        task: LocalMediaTask, rules: OrganizeRules, candidates: list[CleanupCandidate], source_parents: set[Path],
    ) -> set[Path]:
        paths = {item.snapshot.path for item in candidates}
        if rules.clean_empty:
            paths.update(source_parents)
            paths.add(Path(task.content_path))
        return paths

    def _finish_archive(
        self, task: LocalMediaTask, source: LocalMediaSource, rules: OrganizeRules,
        result: MoveTransactionResult, executable_plans: list[LocalMovePlan], *,
        warnings: list[str], cleanup_candidates: list[CleanupCandidate], retained_paths: list[str],
        selected_directory: bool, qb_client, qb_scope: ExitStack, active_qb_paths: _QBProtectedPaths,
        in_place: bool, archive_snapshot: str, resumed: bool = False, original_qb_endpoint: str = "",
    ) -> dict[str, Any]:
        """同一条 qB 退役、来源清理与媒体库刷新路径用于首次提交和核验后的收尾。"""
        qb_task_retired = False
        try:
            local_media_repo.update_local_media_task(
                task.id, owner=task.owner, status="verifying",
                **({"rules_snapshot": archive_snapshot} if archive_snapshot else {}),
            )
            for item in result.moved:
                self._verify_archive_target(item.target, item.published_identity)
            cleanup_allowed = not in_place and not task.qb_hash
            qb_cleanup_pending = False
            moved_parent_dirs = {
                item.source.parent for item in result.moved
                if not in_place or item.source.parent != item.target.parent
            }
            if qb_client is not None:
                try:
                    qb_scope.enter_context(qb_control_write_lease())
                    torrents, absent = self._archived_qb_snapshot(
                        qb_client, task, source, in_place=in_place, original_qb_endpoint=original_qb_endpoint,
                    )
                    if resumed and not archive_snapshot:
                        # 此时原种子仍存在且已按归档步骤核验，可保存下一次重启所需的退役凭据。
                        archive_snapshot = self._save_archive_receipt(task.rules_snapshot or "{}", _LocalArchiveReceipt(
                            operation_token=task.operation_token,
                            published={str(item.target): item.published_identity for item in result.moved},
                            cleanup_candidates=cleanup_candidates, warnings=warnings,
                            directory=selected_directory, qb_endpoint=self._qb_endpoint_fingerprint(qb_client),
                            file_status="completed",
                        ))
                        if not local_media_repo.update_local_media_task(
                            task.id, owner=task.owner, rules_snapshot=archive_snapshot,
                        ):
                            raise LocalMediaServiceError("原整理记录已变化")
                    active_qb_paths.update(self._qb_protected_paths(
                        source, qb_client, torrents, in_place=in_place, exclude_hash=task.qb_hash,
                        touched_paths=self._qb_cleanup_paths(task, rules, cleanup_candidates, moved_parent_dirs),
                    ))
                    self._retire_archived_qb(qb_client, task.qb_hash, absent=absent)
                    qb_task_retired = True
                    cleanup_allowed = not in_place
                except Exception as exc:
                    if resumed:
                        raise
                    logger.warning("qB 任务收尾失败，保留待清理 type=%s", type(exc).__name__)
                    qb_cleanup_pending = True
                    reason = QB_REMOVAL_UNCONFIRMED if isinstance(exc, _QBRemovalUnconfirmed) else QB_CLEANUP_WARNING
                    warnings.append(f"{reason}。来源垃圾文件已保留")
            cleanup_result = None
            cleanup_candidates = cleanup_candidates if cleanup_allowed else []
            protected_paths = active_qb_paths.downloading | active_qb_paths.completed
            retained = self._qb_overlapping_paths({item.snapshot.path for item in cleanup_candidates}, protected_paths)
            retained_qb_cleanup = [str(item.snapshot.path) for item in cleanup_candidates if item.snapshot.path in retained]
            if retained:
                cleanup_candidates = [item for item in cleanup_candidates if item.snapshot.path not in retained]
                warnings.append(f"已保留 {len(retained)} 项被其他 qB 任务使用或无法核对的清理候选")
            in_place_cleanup = (
                in_place and rules.clean_empty and selected_directory
                and (not task.qb_hash or qb_task_retired) and bool(moved_parent_dirs)
            )
            if in_place_cleanup or (cleanup_allowed and (cleanup_candidates or rules.clean_empty)):
                protected_dirs = {str(parent) for path in protected_paths for parent in (path, *path.parents)}
                remove_empty_dirs = rules.clean_empty
                if remove_empty_dirs:
                    try:
                        protected_dirs.update(
                            item.local_root for item in local_media_repo.list_local_media_sources(owner=task.owner)
                        )
                        protected_dirs.update(
                            item.path for item in local_media_repo.list_local_library_targets(owner=task.owner)
                        )
                    except Exception as exc:
                        logger.warning("读取本地空目录保护范围失败 type=%s", type(exc).__name__)
                        warnings.append("无法核验已配置来源与归档根，已跳过空目录清理")
                        remove_empty_dirs = False
                if cleanup_candidates or remove_empty_dirs:
                    cleanup_result = delete_cleanup_items(
                        cleanup_candidates,
                        allowed_root=Path(source.local_root),
                        selected_path=None if in_place else Path(task.content_path),
                        source_parent_dirs=moved_parent_dirs,
                        remove_empty_dirs=remove_empty_dirs,
                        empty_dir_scope=Path(task.content_path) if in_place else None,
                        protected_empty_dirs=protected_dirs,
                    )
            if cleanup_result:
                warnings.extend(cleanup_result.warnings)
            qb_scope.close()
            local_media_repo.update_local_media_task(task.id, owner=task.owner, status="refreshing")
            media_refresh_status = "skipped"
            if rules.emby_refresh and result.moved:
                media_refresh_status, refresh_warnings = self._refresh_plans(executable_plans)
                warnings.extend(refresh_warnings)
                if media_refresh_status == "skipped":
                    warnings.append(LOCAL_REFRESH_NO_TARGET)
            final_status = "requires_manual" if result.status == "requires_manual" else "completed"
            error = ""
            finished_rules = task.rules_snapshot
            if final_status == "requires_manual":
                error = f"{db.LOCAL_MEDIA_POST_MOVE_ERROR_PREFIX}：{'；'.join(result.warnings)}"[:4000]
                finished_rules = archive_snapshot or finished_rules
            elif qb_cleanup_pending:
                finished_rules = archive_snapshot or finished_rules
            elif resumed and archive_snapshot:
                payload = json.loads(archive_snapshot)
                payload.pop(LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD)
                finished_rules = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            local_media_repo.update_local_media_task(
                task.id, owner=task.owner, status=final_status, warning="；".join(warnings),
                completed_at=None if error else db.now(), error=error, rules_snapshot=finished_rules,
            )
            return {
                "status": final_status, "task_id": task.id,
                "moved": [str(item.target) for item in result.moved],
                "deleted_junk": list(cleanup_result.deleted) if cleanup_result else [],
                "retained_junk": [
                    *retained_paths, *retained_qb_cleanup,
                    *(list(cleanup_result.retained) if cleanup_result else []),
                ],
                "qb_cleanup_pending": qb_cleanup_pending,
                "warnings": warnings,
                "media_refresh_status": media_refresh_status,
            }
        except Exception as exc:
            qb_scope.close()
            if resumed or not (result.moved or qb_task_retired):
                raise
            diagnostic = self._committed_move_failure_message(
                exc, [str(item.target) for item in result.moved], qb_task_retired=qb_task_retired,
            )
            self._persist_committed_move_failure(task.owner, task.id, diagnostic, archive_snapshot)
            raise LocalMediaPostMoveError(diagnostic) from exc

    def _execute_task_under_writer(
        self, owner: str, task_id: int, *, qb_client=None,
    ) -> dict[str, Any]:
        task = local_media_repo.get_local_media_task(task_id, owner=owner)
        if task is None:
            raise LocalMediaServiceError("本地媒体任务不存在")
        # 位于 writer 内且在异常持久化范围外：重复投递不得覆盖完成态，
        # 更不能把原路径后来出现的新媒体当作旧任务再次执行。
        if task.status == "completed":
            raise LocalMediaServiceError("本地媒体任务已完成，请创建新任务")
        if task.qb_binding_released:
            raise LocalMediaServiceError("原 qB 种子绑定已退役，请创建新任务")
        source = local_media_repo.get_local_media_source(task.source_id, owner=owner)
        if source is None:
            raise LocalMediaServiceError("本地媒体来源不存在")
        explicit_preview = task.snapshot_digest.startswith("preview:")
        automatic = not explicit_preview and task.trigger in {"scan", "qb_completed"}
        review_error = db.local_media_write_review_error(task.error, task.warning)
        restored_plan = None
        if review_error:
            if task.status not in {"waiting_stable", "recognizing"}:
                return {"status": "requires_manual", "task_id": task_id, "reason": review_error}
            try:
                restored_plan = self._verify_restored_move_plan(task, source, review_error)
            except Exception as exc:
                return self._defer_archive_recovery(task, review_error, exc)
            if restored_plan is None:
                return self._resume_archive_closeout(task, source, review_error, qb_client=qb_client)
        rules = self._restore_rules_snapshot(task.rules_snapshot)[0] if task.rules_snapshot else OrganizeRules.from_config()
        stop_requested = False
        stop_acknowledged = False
        executable_plans: list[LocalMovePlan] = []
        move_committed = False
        committed_targets: list[str] = []
        archive_snapshot = ""
        inspection: dict[str, Any] = {}
        owned: _QBOwnedFiles | None = None
        resumed_qb: tuple[TorrentTask, list[TorrentTask]] | None = None
        in_place = False
        qb_scope = ExitStack()
        try:
            targets = local_media_repo.list_local_library_targets(task.source_id, owner=owner)
            in_place = self._uses_in_place_target(Path(source.local_root), targets)
            if automatic and not in_place:
                self._assert_automatic_source_available(owner, task.content_path)
            preview: dict[str, Any] = {}
            if not in_place or explicit_preview:
                if task.qb_hash and qb_client is None:
                    raise LocalMediaServiceError("qB 任务缺少可用客户端，已拒绝移动源文件")
                preview_tmdb_id, preview_media_type = self._task_preview_candidate(
                    task, restored=restored_plan is not None,
                )
                try:
                    if task.qb_hash:
                        owned = self._qb_files_for_inspection(task, source, in_place=in_place, qb_client=qb_client)
                    inspection = self.inspect_source(owner, task.source_id, task.content_path, qb_files=owned)
                    if explicit_preview and task.snapshot_digest.split(":", 2)[1] != inspection["digest"]:
                        raise LocalContentChanged("源文件范围或文件身份在确认后已变化")
                    preview = self.preview(
                        owner, inspection["inspection_id"], preview_tmdb_id, preview_media_type,
                        rules_snapshot=task.rules_snapshot,
                        automatic=automatic,
                        season_override=task.season_override, episode_override=task.episode_override,
                        numbering_mode=task.numbering_mode,
                    )
                except (LocalMediaServiceError, LocalStorageError, PathMappingError) as exc:
                    if not explicit_preview:
                        raise
                    preview = {"status": "requires_manual", "repreview_required": True,
                               "reason": f"预览前检查失败：{exc}；请重新检查并生成预览"}
            expected_digest = task.snapshot_digest if (
                restored_plan is not None or explicit_preview or task.confirmation_actor or task.tmdb_id
            ) else ""
            current_digest = preview.get("preview_digest") if explicit_preview else inspection.get("digest")
            if not explicit_preview and (in_place or preview.get("_in_place")):
                preview = {"status": "requires_manual", "repreview_required": True, "reason": _IN_PLACE_PREVIEW_REQUIRED}
            elif not preview.get("repreview_required") and (
                ((expected_digest or task.confirmation_actor) and current_digest != expected_digest)
                or (task.trigger == "manual" and not (explicit_preview or task.confirmation_actor))
                or (preview.get("status") == "planned" and (
                    bool(preview.get("_in_place")) != in_place
                    or targets != local_media_repo.list_local_library_targets(task.source_id, owner=owner)
                ))
            ):
                pending = preview.get("pending_confirmations") or []
                diagnostic = preview.get("reason") or (pending[0].get("reason") if pending else "")
                preview = {"status": "requires_manual", "repreview_required": True,
                           "reason": diagnostic or "缺少有效预览或整理计划已变化，请重新检查并生成预览；本次未移动或清理文件"}
            execution_digest = expected_digest or str(preview.get("digest") or inspection.get("digest") or "")
            pending_confirmations = list(preview.get("pending_confirmations") or [])
            unplanned = preview.get("status") != "planned"
            if restored_plan is not None:
                replanned = {(str(item.source.path), str(item.target), item.action, item.media_group)
                             for item in preview.get("_move_plans", [])}
                if not expected_digest or unplanned or pending_confirmations or replanned != restored_plan:
                    raise LocalMediaServiceError("原文件范围或整理计划已变化，已保留原文件、种子和中断记录")
                if task.qb_hash:
                    qb_scope.enter_context(qb_control_write_lease())
                    torrent, torrents = self._completed_qb_snapshot(qb_client, task, source, in_place=in_place)
                    if (torrent.state.strip().casefold() not in _QB_STOPPED_COMPLETE_STATES
                            or self._qb_owned_files(qb_client, task, torrent) != owned):
                        raise LocalMediaServiceError("原 qB 种子暂停状态或文件清单已变化")
                    resumed_qb = torrent, torrents
                renewed = local_media_repo.restart_restored_local_media_attempt(task)
                if renewed is None:
                    raise LocalMediaServiceError("原整理记录已变化")
                task, review_error = renewed, ""
            if unplanned or pending_confirmations:
                reason = (
                    str(preview.get("reason") or "TMDB 结果需要人工确认") if unplanned else
                    f"仍有 {len(pending_confirmations)} 组媒体需要人工确认；"
                    "为保证本地文件事务完整，本次尚未移动任何文件"
                )
                if not local_media_repo.update_local_media_task(
                    task_id, owner=owner, status="requires_manual",
                    snapshot_digest=execution_digest, error=reason,
                    **(preview.get("_task_identity") or {}),
                    **({} if unplanned else {"completed_at": None}),
                ):
                    raise LocalMediaServiceError("本地媒体任务已撤销")
                return {
                    "status": "requires_manual", "task_id": task_id, "preview": preview,
                    **({"repreview_required": bool(preview.get("repreview_required"))}
                       if unplanned else {"reason": reason}),
                }
            for plan in preview["_move_plans"]:
                local_media_repo.add_local_media_task_item(
                    task_id, str(plan.source.path), str(plan.target), role=plan.role,
                    media_group=plan.media_group, action=plan.action, size=plan.source.size,
                    mtime_ns=plan.source.mtime_ns, device=plan.source.device, inode=plan.source.inode,
                    owner=owner,
                )
            recognition = build_recognition_summary(preview.get("matches", []))
            recognition_fields: dict[str, object] = {
                "status": "planned",
                "error": "",
                "snapshot_digest": execution_digest,
                "recognition_summary": serialize_recognition_summary(recognition),
            }
            resolved_media = recognition.get("media") if recognition.get("status") == "resolved" else None
            if isinstance(resolved_media, list) and len(resolved_media) == 1:
                primary = resolved_media[0]
                if isinstance(primary, dict):
                    recognition_fields.update({
                        "tmdb_id": str(primary.get("tmdb_id") or ""),
                        "title": str(primary.get("title") or ""),
                        "year": str(primary.get("year") or ""),
                        "media_type": str(primary.get("media_type") or ""),
                    })
            if not local_media_repo.update_local_media_task(task_id, owner=owner, **recognition_fields):
                raise LocalMediaServiceError("本地媒体任务已撤销")
            if source.mode == "preview_only":
                if not local_media_repo.update_local_media_task(
                    task_id, owner=owner, status="completed", warning=LOCAL_PREVIEW_WARNING,
                    completed_at=db.now(), error="",
                ):
                    raise LocalMediaServiceError("本地媒体任务已撤销")
                return {
                    "status": "completed", "task_id": task_id, "preview": preview,
                    "moved": [], "deleted_junk": [], "retained_junk": [],
                    "qb_cleanup_pending": False, "warnings": [LOCAL_PREVIEW_WARNING],
                    "media_refresh_status": "skipped", "media": preview.get("matches", []),
                }
            executable_plans = [item for item in preview["_move_plans"] if item.action != "skip"]
            conflict_skips = retained_sidecar_count = 0
            for item in preview["_move_plans"]:
                if item.action == "skip" and item.note != _ALREADY_IN_PLACE:
                    if in_place and item.role in {"nfo", "image"}:
                        retained_sidecar_count += 1
                    else:
                        conflict_skips += 1
            manage_qb = bool(task.qb_hash and (not in_place or executable_plans))
            if automatic and manage_qb:
                # 识别或探测期间可能有其他来源发布归档目标，先核对再控制 qB。
                self._assert_automatic_source_available(owner, task.content_path)
            cleanup_candidates = list(preview.get("_cleanup_candidates") or [])
            writes_without_qb_hash = not task.qb_hash and bool(
                executable_plans or (not in_place and (cleanup_candidates or rules.clean_empty))
            )
            qb_settings = self._qb_path_guard_settings(source) if writes_without_qb_hash else None
            active_qb_paths = _QBProtectedPaths()
            if manage_qb or in_place or qb_settings is not None:
                # 锁序：本地媒体 writer -> qB writer。路径核验和文件移动共享 qB 锁。
                if resumed_qb is None:
                    qb_scope.enter_context(qb_control_write_lease())
                latest = local_media_repo.get_local_media_task(task_id, owner=owner)
                if (latest is None or latest.qb_binding_released
                        or latest.qb_hash != task.qb_hash or latest.qb_identity != task.qb_identity
                        or latest.operation_token != task.operation_token):
                    raise LocalMediaServiceError("本地任务或关联的 qB 任务已变化，请重新确认")
                torrent = None
                torrents: list[TorrentTask] = []
                guard_client = qb_client
                if resumed_qb is not None:
                    torrent, torrents = resumed_qb
                elif manage_qb:
                    torrent, torrents = self._completed_qb_snapshot(qb_client, task, source, in_place=in_place)
                    if self._qb_owned_files(qb_client, task, torrent) != owned:
                        raise _LocalQBWriteBlocked("原 qB 文件清单在预览后已变化，已保留源文件，请重新确认")
                elif qb_settings is not None:
                    guard_client, torrents = qb_scope.enter_context(self._configured_qb_guard(qb_settings))
                write_paths = {path for item in executable_plans
                               for path in (item.source.path, item.target, item.retire_target) if path is not None}
                touched_paths = write_paths
                if not manage_qb:
                    touched_paths = write_paths | self._qb_cleanup_paths(
                        task, rules, cleanup_candidates, {item.source.path.parent for item in executable_plans},
                    )
                active_qb_paths = self._qb_protected_paths(
                    source, guard_client, torrents, in_place=in_place, touched_paths=touched_paths, exclude_hash=task.qb_hash,
                )
                self._assert_qb_move_paths_available(write_paths, active_qb_paths)
                if manage_qb or executable_plans:
                    local_media_repo.update_local_media_task(task_id, owner=owner, status="moving")
                if (qb_client is not None and torrent is not None
                        and torrent.state.strip().casefold() not in _QB_STOPPED_COMPLETE_STATES):
                    stop_requested = True
                    try:
                        if qb_client.pause_torrents(task.qb_hash) is False:
                            stop_requested = False
                            raise RuntimeError("qB 未受理暂停请求")
                    except Exception as exc:
                        raise _LocalQBWriteBlocked("无法确认 qB 已暂停，已保留源文件，请检查下载器后重试") from exc
                    stop_acknowledged = True
                    stopped, torrents = self._wait_for_qb_stop(qb_client, task, source, in_place=in_place)
                    if self._qb_owned_files(qb_client, task, stopped) != owned:
                        raise _LocalQBWriteBlocked("原 qB 文件清单在暂停过程中已变化，已保留源文件，请重新确认")
                    active_qb_paths.update(self._qb_protected_paths(
                        source, qb_client, torrents, in_place=in_place, touched_paths=write_paths, exclude_hash=task.qb_hash,
                    ))
                    self._assert_qb_move_paths_available(write_paths, active_qb_paths)
                if not manage_qb and qb_settings is None:
                    qb_scope.close()
            else:
                local_media_repo.update_local_media_task(task_id, owner=owner, status="moving")
            with local_media_roots_guard() if automatic else nullcontext():
                if automatic:
                    self._assert_automatic_source_available(owner, task.content_path)
                if executable_plans:
                    result = LocalMoveTransaction(
                        [Path(source.local_root)],
                        [Path(item.path) for item in targets],
                        task_id=task_id, owner=owner, operation_token=task.operation_token,
                    ).execute(executable_plans)
                    # 文件已提交，后续异常只能进入收尾核验，不能恢复种子。
                    move_committed = True
                    committed_targets = [str(item.target) for item in result.moved]
                else:
                    result = MoveTransactionResult(status="completed")
            warnings = list(result.warnings)
            if conflict_skips:
                warnings.append(f"{LOCAL_CONFLICT_SKIP_PREFIX}{conflict_skips} 项")
            if retained_sidecar_count:
                warnings.append(f"已保留 {retained_sidecar_count} 项归属或目标需核对的附属文件")
            selected_directory = inspection.get("selected_kind") == "directory"
            if result.moved or manage_qb:
                archive_snapshot = self._save_archive_receipt(
                    str(preview.get("rules_snapshot") or task.rules_snapshot or self._serialize_rules_snapshot(rules)),
                    _LocalArchiveReceipt(
                        operation_token=task.operation_token,
                        published={str(item.target): item.published_identity for item in result.moved},
                        cleanup_candidates=cleanup_candidates, warnings=warnings,
                        directory=selected_directory, qb_endpoint=self._qb_endpoint_fingerprint(qb_client),
                        file_status=result.status,
                    ),
                )
            if manage_qb:
                qb_scope.close()
                stop_requested = False  # 归档收尾可能已提交移除。
            outcome = self._finish_archive(
                task, source, rules, result, executable_plans, warnings=warnings,
                cleanup_candidates=cleanup_candidates, retained_paths=list(preview.get("_retained_paths") or []),
                selected_directory=selected_directory, qb_client=qb_client if manage_qb else None,
                qb_scope=qb_scope, active_qb_paths=active_qb_paths, in_place=in_place, archive_snapshot=archive_snapshot,
            )
            outcome["media"] = [
                {key: item.get(key, "") for key in (
                    "tmdb_id", "title", "year", "media_type", "category", "source_name", "target_name",
                )}
                for item in preview.get("matches", [])
            ]
            return outcome
        except LocalMediaPostMoveError:
            raise
        except Exception as exc:
            if review_error:
                return self._defer_archive_recovery(task, review_error, exc)
            rollback_incomplete = bool(getattr(exc, "rollback_errors", None))
            if move_committed or rollback_incomplete:
                qb_scope.close()
                diagnostic = self._committed_move_failure_message(
                    exc,
                    committed_targets,
                    rollback_incomplete=rollback_incomplete,
                )
                self._persist_committed_move_failure(owner, task_id, diagnostic, archive_snapshot)
                raise LocalMediaPostMoveError(diagnostic) from exc
            diagnostic = str(exc)
            write_blocked = isinstance(exc, _LocalQBWriteBlocked)
            status = "requires_manual" if write_blocked else "failed"
            try:
                if stop_requested and qb_client is not None:
                    # 持有原 qB 写锁，仅在原种子仍暂停、整理文件身份未变时补偿。
                    current, _ = self._completed_qb_snapshot(qb_client, task, source, in_place=in_place)
                    if current.state.strip().casefold() in _QB_STOPPED_COMPLETE_STATES:
                        # 响应丢失时，再用原下载清单辅助核实这个暂停。
                        if not stop_acknowledged and self._qb_owned_files(qb_client, task, current) != owned:
                            raise _LocalQBWriteBlocked("原 qB 文件清单已变化，已保留暂停状态")
                        storage = LocalFilesystemAdapter(Path(source.local_root))
                        for plan in executable_plans:
                            storage.verify_snapshot(plan.source)
                        if qb_client.resume_torrents(task.qb_hash) is False:
                            raise RuntimeError("qB 未受理恢复请求")
                        diagnostic = f"{exc}；qB 已受理恢复原运行种子的请求"
            except (_LocalQBWriteBlocked, LocalStorageError, PathMappingError) as resume_exc:
                diagnostic = f"{exc}；qB 恢复状态需人工核对: {resume_exc}"
            except Exception as resume_exc:
                diagnostic = f"{exc}；qB 恢复失败: {resume_exc}"
                status = "failed"
                raise LocalMediaServiceError(
                    "本地整理失败，qB 恢复状态未确认。请核对 qB 任务并查看整理详情。"
                ) from resume_exc
            finally:
                qb_scope.close()
                try:
                    local_media_repo.update_local_media_task(
                        task_id, owner=owner, status=status, error=diagnostic,
                        **({"completed_at": None} if write_blocked else {}),
                    )
                except Exception as persist_exc:
                    if status == "requires_manual":
                        raise
                    logger.error(
                        "持久化本地媒体提交前异常失败 task=%s type=%s",
                        task_id, type(persist_exc).__name__,
                    )
            if write_blocked:
                return {"status": status, "task_id": task_id, "reason": diagnostic, "repreview_required": explicit_preview}
            raise
        finally:
            qb_scope.close()

    @_local_media_operation
    def create_manual_task(self, owner: str, inspection_id: str, *, preview_digest: str) -> int:
        # 与预览共享锁，确认只消费服务端归一化上下文，不再接受第二套写入参数。
        with self._operation_lock:
            inspection = self.inspections.get(owner, inspection_id)
            context = inspection.manual_task
            if not context or preview_digest != context["snapshot_digest"]:
                raise LocalMediaServiceError("预览已失效，请重新检查并生成预览后确认")
            task_id = local_media_repo.prepare_manual_local_media_task(
                inspection.source_id, str(inspection.selected_path), owner=owner,
                expected_qb_task=(inspection.qb_files.task_id, inspection.qb_files.identity) if inspection.qb_files else None,
                **context,
            )
            self.inspections.discard(owner, inspection_id)
            return task_id


_service: LocalMediaService | None = None
_service_lock = threading.Lock()


def get_local_media_service() -> LocalMediaService:
    """返回可用实例，并收敛上一次未完成关闭留下的旧实例。"""
    global _service
    while True:
        with _service_lock:
            service = _service
            if service is None:
                service = _service = LocalMediaService()
                return service

        closed, closing, active = service._lifecycle_state()
        if not closed and not closing:
            return service
        if closing and active:
            raise LocalMediaServiceError("本地媒体运行时正在切换，请稍后重试")
        if not closed and not service.close():
            raise LocalMediaServiceError("本地媒体运行时尚未完成关闭，请稍后重试")
        with _service_lock:
            if _service is service:
                _service = None


def reload_local_media_service() -> bool:
    """刷新已创建的 Web 服务，不为保存设置额外创建服务。"""
    with _service_lock:
        service = _service
    return service is None or service.reload_config()


def close_local_media_service() -> bool:
    """关闭并移除 Web/Agent 共用的本地媒体服务。"""
    global _service
    with _service_lock:
        service = _service
    if service is None:
        return True
    closed = service.close()
    if closed:
        with _service_lock:
            if _service is service:
                _service = None
    return closed


# 来源配置由Web和原生SDK共用；任务检查/识别/重试链不经过这里。
def local_source_payload(source, targets) -> dict:
    return {
        "id": source.id, "name": source.name, "qb_profile": source.qb_profile,
        "qb_path_prefix": source.qb_path_prefix, "local_root": source.local_root,
        "enabled": source.enabled,
        "media_type": source.media_type, "mode": source.mode,
        "targets": [
            {"id": item.id, "category": item.category, "path": item.path,
             "provider": item.provider, "library_id": item.library_id,
             "library_name": item.library_name, "server_path": item.server_path}
            for item in targets
        ],
    }


def payload_text(payload: dict, key: str, *, required: bool = False, max_length: int = 2048) -> str:
    value = payload.get(key, "")
    if value is None:
        value = ""
    if isinstance(value, (dict, list, tuple, bool)):
        raise ValueError(f"{key} 必须是字符串")
    text = str(value).strip()
    if "\x00" in text:
        raise ValueError(f"{key} 包含非法字符")
    if required and not text:
        raise ValueError(f"{key} 不能为空")
    if len(text) > max_length:
        raise ValueError(f"{key} 过长")
    return text


def payload_boolean(payload: dict, key: str, default: bool) -> bool:
    value = payload.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} 必须是布尔值")
    return value


def _source_targets(payload: dict, current_targets: list[dict]) -> list[dict[str, str]] | None:
    targets = payload.get("targets")
    if targets is None:
        return None
    if not isinstance(targets, list) or len(targets) > len(LOCAL_MEDIA_CATEGORIES):
        raise ValueError("targets 必须是分类目标数组")
    current = {item["category"]: item for item in current_targets}
    normalized: dict[str, dict[str, str]] = {}
    for item in targets:
        if not isinstance(item, dict):
            raise ValueError("目标配置格式错误")
        category = payload_text(item, "category", required=True, max_length=32).lower()
        if category not in LOCAL_MEDIA_CATEGORIES or category in normalized:
            raise ValueError("目标分类无效或重复")
        path = payload_text(item, "path", required=True)
        provider = payload_text(item, "provider", max_length=32).lower()
        previous = current.get(category)
        if previous is not None and Path(previous["path"]).expanduser() == Path(path).expanduser():
            previous_provider = payload_text(previous, "provider", max_length=32).lower()
            if "provider" not in item:
                provider = previous_provider
            if provider == previous_provider:
                item = {**previous, **item}
        library_id = payload_text(item, "library_id", max_length=256)
        library_name = payload_text(item, "library_name", max_length=128)
        server_path = payload_text(item, "server_path")
        if provider not in {"", "jellyfin", "emby"}:
            raise ValueError("目标媒体服务器类型无效")
        if provider and not library_name:
            raise ValueError("媒体服务器和媒体库名称必须同时选择")
        if not provider and (library_id or library_name or server_path):
            raise ValueError("未选择媒体服务器时不能绑定媒体库或服务端路径")
        if server_path:
            server_path = MediaServerPathMapping(path, server_path).server_prefix
        normalized[category] = {
            "category": category,
            "path": path,
            "provider": provider,
            "library_id": library_id,
            "library_name": library_name,
            "server_path": server_path,
        }
    return list(normalized.values())


def _source_directory(value: str, label: str) -> Path:
    raw = (value or "").strip()
    if is_windows_or_unc_path(raw):
        raise ValueError(
            f"{label}必须填写 Docker 容器内路径；请先把宿主机或 NAS 目录挂载到容器，"
            "再填写例如 /media/downloads 的路径"
        )
    directory = Path(raw).expanduser()
    try:
        if not directory.is_absolute() or not directory.exists() or not directory.is_dir():
            raise ValueError(f"{label}必须是容器内已存在的绝对目录: {raw}")
        return assert_within(directory, directory)
    except OSError as exc:
        raise ValueError(f"{label}无法访问，请检查 Docker 卷挂载与容器目录权限") from exc


def _source_paths(
    local_root: str,
    targets: list[dict[str, str]],
    *,
    allow_same_root: bool,
) -> tuple[str, list[dict[str, str]]]:
    source = _source_directory(local_root, "来源目录")
    target_paths: list[Path] = []
    normalized_targets: list[dict[str, str]] = []
    for item in targets:
        target = _source_directory(item["path"], "媒体库目标")
        target_paths.append(target)
        normalized_targets.append({**item, "path": str(target)})
    validate_source_target_roots(source, target_paths, allow_same_root=allow_same_root)
    return str(source), normalized_targets


def _local_media_recycle_roots(owner: str) -> frozenset[Path]:
    return configured_local_roots([
        *(item.local_root for item in local_media_repo.list_local_media_sources(owner=owner)),
        *(item.path for item in local_media_repo.list_local_library_targets(owner=owner)),
    ])


def local_sources() -> list[dict]:
    targets_by_source: dict[int, list] = {}
    for target in local_media_repo.list_local_library_targets(owner="admin"):
        targets_by_source.setdefault(target.source_id, []).append(target)
    return [local_source_payload(source, targets_by_source.get(source.id, []))
            for source in local_media_repo.list_local_media_sources(owner="admin")]


def local_source(source_id: int) -> dict:
    _local_source_id(source_id)
    source = local_media_repo.get_local_media_source(source_id, owner="admin")
    if source is None:
        raise LookupError("本地媒体来源不存在")
    return local_source_payload(source, local_media_repo.list_local_library_targets(source_id, owner="admin"))


def _local_source_id(source_id: int) -> int:
    if type(source_id) is not int or source_id <= 0:
        raise ValueError("source_id必须是已保存来源的真实正整数ID")
    return source_id


def _local_source_snapshot(source_id: int | None) -> dict:
    from app.repositories.local_media import local_media_source_snapshot
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        return local_media_source_snapshot(conn, source_id)


def _local_source_plan(operation: str, source_id: int | None, changes: dict) -> dict:
    if operation not in {"create", "update", "delete"}:
        raise ValueError("来源操作无效")
    if operation != "create":
        if source_id is None:
            raise ValueError("必须提供source_id")
        _local_source_id(source_id)
    snapshot = _local_source_snapshot(source_id)
    current = snapshot.get("source") or {}
    if operation != "create" and not current:
        raise LookupError("本地媒体来源不存在")
    if operation == "delete":
        return {"snapshot": snapshot, "payload": {}}
    current_targets = snapshot.get("targets", [])
    targets = _source_targets(changes, current_targets)
    effective_targets = targets if targets is not None else current_targets
    enabled = payload_boolean(changes, "enabled", bool(current.get("enabled", True)))
    local_root = payload_text(changes, "local_root", required=True) if "local_root" in changes else str(current.get("local_root") or "")
    local_root, normalized_targets = _source_paths(local_root, effective_targets, allow_same_root=not enabled)
    payload = {"name": payload_text(changes, "name", required=True, max_length=128) if "name" in changes else current.get("name", ""),
               "local_root": local_root,
               "qb_profile": payload_text(changes, "qb_profile", max_length=64) if "qb_profile" in changes else current.get("qb_profile", "configured:qb"),
               "qb_path_prefix": payload_text(changes, "qb_path_prefix") if "qb_path_prefix" in changes else current.get("qb_path_prefix", ""),
               "enabled": enabled,
               "media_type": payload_text(changes, "media_type", max_length=16) if "media_type" in changes else current.get("media_type", "auto"),
               "mode": payload_text(changes, "mode", max_length=16) if "mode" in changes else current.get("mode", "move"),
               "targets": normalized_targets if targets is not None or operation == "create" else None}
    if operation == "create":
        payload["qb_profile"] = payload["qb_profile"] or "configured:qb"
        payload["media_type"] = payload["media_type"] or "auto"
        payload["mode"] = payload["mode"] or "move"
    return {"snapshot": snapshot, "payload": payload}


def _local_source_reload() -> bool:
    from app.modules.local_media_scheduler import get_local_media_scheduler
    get_local_media_scheduler().reload()
    return True


def _write_local_source(operation: str, source_id: int | None, plan: dict, cancelled=None) -> dict:
    from app.repositories import local_media as repository
    if operation == "delete":
        if source_id is None:
            raise ValueError("必须提供source_id")
        with local_media_roots_guard():
            deleted = repository.delete_local_media_source(source_id, expected_snapshot=plan["snapshot"], cancelled=cancelled)
        return {"source_id": source_id, "deleted": deleted, "runtime_refreshed": _local_source_reload() if deleted else False}
    with local_media_roots_guard():
        saved_id = repository.save_local_media_source_bundle(source_id=source_id, owner="admin", **plan["payload"],
                                                            expected_snapshot=plan["snapshot"], cancelled=cancelled)
    refreshed = _local_source_reload()
    try:
        saved_source = local_source(saved_id)
    except Exception as exc:
        raise RuntimeError("来源事务已提交，但读取保存结果失败，请核实配置后再操作") from exc
    return {"source_id": saved_id, "source": saved_source, "runtime_refreshed": refreshed}


def save_local_source_config(changes: dict, source_id: int | None = None) -> dict:
    """Web和SDK共享来源/targets事务以及同一调度器reload。"""
    operation = "create" if source_id is None else "update"
    return _write_local_source(operation, source_id, _local_source_plan(operation, source_id, changes))


def delete_local_source_config(source_id: int) -> dict:
    return _write_local_source("delete", source_id, _local_source_plan("delete", source_id, {}))


def prepare_local_source_change(operation: str, source_id: int | None = None, changes: dict | None = None) -> dict:
    from app.modules.web_secret import signed_context_fingerprint
    changes = dict(changes or {})
    allowed = {"name", "local_root", "qb_profile", "qb_path_prefix", "enabled", "media_type", "mode", "targets"}
    if set(changes) - allowed or (operation == "update" and not changes):
        raise ValueError("来源参数包含禁止字段或未指定修改内容")
    plan = _local_source_plan(operation, source_id, changes)
    if operation != "delete":
        payload = plan["payload"]
        if payload["local_root"] == Path(payload["local_root"]).anchor:
            raise ValueError("来源必须是非根目录")
        if payload["mode"] not in {"move", "preview_only"} or payload["media_type"] not in {"auto", "movie", "tv", "nsfw"}:
            raise ValueError("来源模式或媒体类型无效")
        if operation == "create" and any(row["name"] == payload["name"] or row["local_root"] == payload["local_root"] for row in plan["snapshot"]["existing"]):
            raise ValueError("相同名称或目录的媒体来源已存在")
    fingerprint = signed_context_fingerprint({"operation": operation, "source_id": source_id, "changes": changes, **plan}, domain="local-source-change")
    return {"ok": True, "status": "confirmation_required", "summary": "确认后保存本地来源配置" if operation != "delete" else "确认后删除本地来源配置",
            "data": {"operation": operation, "source_id": source_id, "changed_fields": sorted(changes), "count": 1,
                     "configuration": plan["payload"],
                     "effects": ["只修改来源配置；不会改文件权限、移动或删除媒体文件", "targets未提供时保留原归档映射；enabled控制qB完成接管"]},
            "fingerprint": fingerprint, "plan": plan}


def apply_local_source_change(operation: str, source_id: int | None = None, changes: dict | None = None, *, expected_fingerprint: str, cancelled=None) -> dict:
    import secrets
    from app.repositories.local_media import LocalMediaSourceChanged, LocalMediaSourceCancelled
    try:
        prepared = prepare_local_source_change(operation, source_id, changes)
    except LookupError as exc:
        raise LocalMediaSourceChanged("来源已变化，请重新预检") from exc
    if not secrets.compare_digest(prepared["fingerprint"], expected_fingerprint):
        raise LocalMediaSourceChanged("来源配置已变化，请重新预检")
    try:
        result = _write_local_source(operation, source_id, prepared["plan"], cancelled)
    except LocalMediaSourceCancelled:
        return {"ok": False, "status": "cancelled", "summary": "来源操作已取消", "data": {}}
    return {"ok": True, "status": "completed" if result["runtime_refreshed"] else "partial",
            "summary": "本地来源配置已保存" if operation != "delete" else "本地来源配置已删除", "data": {"operation": operation, **result}}


def prepare_local_source_scan(source_ids: list[int] | None = None, query: str = "") -> dict:
    from app.modules.web_secret import signed_context_fingerprint
    from app.sensitive_data import contains_sensitive_credential
    if source_ids is not None and (not isinstance(source_ids, list) or any(type(item) is not int or item <= 0 for item in source_ids)):
        raise ValueError("source_ids必须是真实来源ID的正整数数组")
    if not isinstance(query, str) or len(query) > 120 or contains_sensitive_credential(query) or "://" in query or query.strip().startswith(("/", "\\")):
        raise ValueError("query必须是媒体标题过滤词，不是路径、URL或凭据")
    ids = sorted(set(source_ids)) if source_ids is not None else [source.id for source in local_media_repo.list_local_media_sources(owner="admin")]
    if not ids:
        raise ValueError("尚未选择本地媒体来源")
    snapshots = {source_id: _local_source_snapshot(source_id) for source_id in ids}
    if any(not snapshot["source"] for snapshot in snapshots.values()):
        from app.repositories.local_media import LocalMediaSourceChanged
        raise LocalMediaSourceChanged("所选来源已不存在")
    eligible = {source_id: snapshot for source_id, snapshot in snapshots.items() if snapshot["source"]["mode"] != "preview_only" and snapshot["targets"]}
    if not eligible:
        raise ValueError("所选来源均为仅预览或尚未配置归档目标")
    args = {"source_ids": ids, "query": query.strip()}
    fingerprint = signed_context_fingerprint({"arguments": args, "sources": snapshots}, domain="local-source-scan")
    return {"ok": True, "status": "confirmation_required", "summary": f"确认后扫描 {len(eligible)} 个本地来源",
            "data": {"source_ids": ids, "eligible": len(eligible), "skipped": len(ids) - len(eligible), "count": len(ids),
                     "effects": ["只扫描选定配置目录并将候选入队；不改文件权限", "扫描入队与后续归档分别核验，扫描失败不表示没有候选"]},
            "arguments": args, "fingerprint": fingerprint, "eligible_sources": eligible}


def scan_local_sources(source_ids: list[int] | None = None, query: str = "", *, expected_fingerprint: str, cancelled=None) -> dict:
    import secrets
    from app.modules.local_media_scheduler import get_local_media_scheduler
    from app.repositories.local_media import LocalMediaSourceChanged
    try:
        prepared = prepare_local_source_scan(source_ids, query)
    except (ValueError, LookupError) as exc:
        raise LocalMediaSourceChanged("来源或归档目标已变化，请重新预检") from exc
    if not secrets.compare_digest(prepared["fingerprint"], expected_fingerprint):
        raise LocalMediaSourceChanged("来源或归档目标已变化，请重新预检")
    if cancelled is not None and cancelled():
        return {"ok": False, "status": "cancelled", "summary": "扫描已取消", "data": {}}
    scheduler = get_local_media_scheduler()
    was_running = bool(scheduler.status().get("running"))
    result = scheduler.enqueue_manual_scan_candidates(silent=True, source_ids=set(prepared["eligible_sources"]),
        candidate_query=prepared["arguments"]["query"], expected_sources=prepared["eligible_sources"], cancelled=cancelled)
    has_tasks = bool(result["task_ids"])
    started = has_tasks and not was_running
    if started:
        scheduler.start()
    response = {
        "ok": has_tasks or result["scan_status"] == "completed",
        "status": "accepted" if has_tasks else result["scan_status"],
        "summary": (
            f"本地扫描状态 {result['scan_status']}，新入队 {result['queued_count']} 个任务，"
            f"复用 {result['reused_count']} 个任务，{result['failed_sources']} 个来源失败"
        ),
        "data": {**result, "source_ids": prepared["arguments"]["source_ids"], "operation": "scan_sources",
                 "runtime_started": started, "queued_tasks": result["queued_count"], "candidates": result["candidate_count"]},
        "error": "扫描失败，不能判断所选来源没有候选" if result["failed_sources"] and not has_tasks else "",
    }
    if has_tasks:
        response["effect_metadata"] = {"completion": {"kind": "local_media_scan", "scan_ref": result["scan_ref"]}}
    return response
