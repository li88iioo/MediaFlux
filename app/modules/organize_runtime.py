"""一次整理任务内共享的只读识别与目标库存运行态。

运行态严格限制在单次整理任务生命周期内：它减少同一任务中的重复网络读取，
不会跨任务复用可能过期的云端目录快照或识别结果。
"""
from __future__ import annotations

import copy
import re
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Hashable

if TYPE_CHECKING:
    from app.modules.organize_models import OrganizePlan


_GCID = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True, slots=True)
class ArchivedEpisode:
    file_id: str
    target_id: str
    target_path: str
    name: str
    tmdb_id: str
    title: str
    year: str
    log_id: int


@dataclass
class TargetInventorySnapshot:
    """单写入器维护的目标目录库存。"""

    files: list[Any] = field(default_factory=list)
    evidence_names: dict[str, str] = field(default_factory=dict)
    refreshed_at: float = field(default_factory=time.monotonic)
    writes_since_refresh: int = 0
    # 目标目录自身的轻量版本。光鸭返回 etag/updated_at 时可先校验目录
    # 是否变化，再决定是否重新分页读取完整库存；字段缺失时严格回退刷新。
    revision: tuple[str, int] | None = None
    valid: bool = True


class OrganizeTaskRuntime:
    """跨来源/媒体组共享、但不跨任务持久化的运行态。"""

    def __init__(self) -> None:
        # 云盘写入仍由外层单写门保护；此锁同时兼容预览/测试中的直接调用。
        self.inventory_lock = threading.RLock()
        self.target_inventories: dict[str, TargetInventorySnapshot] = {}
        self.target_path_ids: dict[tuple[str, str], str] = {}
        self.directory_chain_cache: dict[tuple[str, str], str] = {}
        self.target_episode_inventory_cache: dict[tuple[str, int], list[int]] = {}
        self.identity_history_cache: dict[str, set[tuple[str, str]]] = {}
        self.archived_episodes: dict[
            str, dict[tuple[str, int, int, int], ArchivedEpisode | None]
        ] = {}
        self.archived_episode_details: dict[tuple[str, str], dict] = {}
        # 顺序预演保留前序来源的虚拟提交；正式写入仍回读真实库存，不消费这些副本。
        self.preview_inventories: dict[tuple[str, str], tuple[str | None, list[Any], dict[str, str]]] = {}
        self.preview_identity_indexes: dict[tuple[str, str], Any] = {}

        self._recognition_condition = threading.Condition(threading.RLock())
        self._recognition_results: dict[Hashable, Any] = {}
        self._recognition_inflight: set[Hashable] = set()

    @staticmethod
    def target_path_key(root_id: str, target_path: str) -> tuple[str, str]:
        return (root_id or ""), (target_path or "").strip("/")

    def remember_root_identity(self, media_root_path: str, identity: tuple[str, str]) -> None:
        """身份守卫已载入历史；归档成功后补入当前任务的新身份。"""
        with self.inventory_lock:
            self.identity_history_cache.setdefault(media_root_path.strip("/"), set()).add(identity)

    @staticmethod
    def archived_episode_key(
        plan: OrganizePlan, season: int | None, episode: int | None,
    ) -> tuple[str, int, int, int] | None:
        gcid = (plan.etag or "").strip().lower()
        if (plan.size > 0 and _GCID.fullmatch(gcid)
                and season is not None and season > 0 and episode is not None and episode > 0):
            return gcid, plan.size, season, episode
        return None

    def remember_archived_episode(
        self, source_id: str, plan: OrganizePlan, log_id: int, target_id: str, name: str,
    ) -> None:
        match, detail = plan.match, plan.archive_episode_detail
        if not source_id or detail is None or match is None:
            return
        key = self.archived_episode_key(plan, plan.season, plan.episode)
        if key is None:
            return
        with self.inventory_lock:
            evidence = self.archived_episodes.setdefault(source_id, {})
            receipt = ArchivedEpisode(
                plan.file_id, target_id, plan.target_path, name, match.tmdb_id, match.title, match.year, log_id,
            )
            prior = evidence.setdefault(key, receipt)
            if prior is not None:
                # 确认的归档身份有冲突，余下的副本恢复普通识别。
                evidence[key] = receipt if prior.tmdb_id == match.tmdb_id else None
                self.archived_episode_details[(source_id, match.tmdb_id)] = detail

    def remember_target_path(
        self, root_id: str, target_path: str, target_id: str | None,
    ) -> None:
        key = self.target_path_key(root_id, target_path)
        with self.inventory_lock:
            # 空值不长期缓存：目录可能在稍后的执行阶段被本任务或外部操作创建。
            if target_id:
                self.target_path_ids[key] = target_id
            else:
                self.target_path_ids.pop(key, None)

    def target_id_for_path(self, root_id: str, target_path: str) -> str:
        key = self.target_path_key(root_id, target_path)
        with self.inventory_lock:
            return (self.target_path_ids.get(key) or "")

    def get_inventory(self, target_id: str) -> TargetInventorySnapshot | None:
        with self.inventory_lock:
            snapshot = self.target_inventories.get(target_id or "")
            if snapshot is None or not snapshot.valid:
                return None
            return snapshot

    @staticmethod
    def inventory_revision(item: Any) -> tuple[str, int] | None:
        if item is None:
            return None
        etag = str(getattr(item, "etag", "") or "").strip()
        try:
            updated_at = max(0, int(getattr(item, "updated_at", 0) or 0))
        except (TypeError, ValueError):
            updated_at = 0
        if not etag and not updated_at:
            return None
        return etag, updated_at

    def store_inventory(
        self,
        target_id: str,
        files: list[Any],
        evidence_names: dict[str, str] | None = None,
        *,
        revision: tuple[str, int] | None = None,
    ) -> TargetInventorySnapshot:
        snapshot = TargetInventorySnapshot(
            files=list(files or []),
            evidence_names=dict(evidence_names or {}),
            revision=revision,
        )
        with self.inventory_lock:
            self.target_inventories[(target_id or "")] = snapshot
        return snapshot

    def set_inventory_revision(
        self, target_id: str, revision: tuple[str, int] | None,
    ) -> None:
        with self.inventory_lock:
            snapshot = self.target_inventories.get(target_id or "")
            if snapshot is not None:
                snapshot.revision = revision

    def invalidate_inventory(self, target_id: str) -> None:
        with self.inventory_lock:
            snapshot = self.target_inventories.get(target_id or "")
            if snapshot is not None:
                snapshot.valid = False
            for key in [
                item for item in self.target_episode_inventory_cache
                if item[0] == (target_id or "")
            ]:
                self.target_episode_inventory_cache.pop(key, None)

    def note_inventory_write(self, target_id: str) -> None:
        with self.inventory_lock:
            snapshot = self.target_inventories.get(target_id or "")
            if snapshot is not None:
                snapshot.writes_since_refresh += 1

    def resolve_recognition(
        self,
        key: Hashable,
        loader: Callable[[], Any],
        *,
        cacheable: Callable[[Any], bool],
        neutralize: Callable[[Any], Any],
    ) -> tuple[Any, bool, float, bool]:
        """对严格作品身份执行 single-flight。

        返回 ``(result, cache_hit, wait_seconds, cache_bound)``。首个调用负责
        共享查询；若结果不满足严格缓存条件，所有等待者会各自恢复原识别链路，
        不会被串行排队，也不会扩散低置信、AI 或人工确认结果。
        """
        waited = 0.0
        owner = False
        with self._recognition_condition:
            cached = self._recognition_results.get(key)
            if cached is not None:
                return copy.deepcopy(cached), True, waited, False
            if key not in self._recognition_inflight:
                self._recognition_inflight.add(key)
                owner = True
            else:
                wait_started = time.monotonic()
                while key in self._recognition_inflight:
                    self._recognition_condition.wait()
                waited = max(0.0, time.monotonic() - wait_started)
                cached = self._recognition_results.get(key)
                if cached is not None:
                    return copy.deepcopy(cached), True, waited, False

        # 首个结果不可缓存时，等待者从这里并行恢复完整识别，不再形成
        # “一个失败结果让同组查询逐个串行”的隐性性能退化。
        try:
            result = loader()
            bound = (result is not None and cacheable(result))
            cached_result = neutralize(result) if bound else None
            with self._recognition_condition:
                if bound:
                    self._recognition_results.setdefault(
                        key, copy.deepcopy(cached_result),
                    )
                if owner:
                    self._recognition_inflight.discard(key)
                self._recognition_condition.notify_all()
            return result, False, waited, bound
        except BaseException:
            with self._recognition_condition:
                if owner:
                    self._recognition_inflight.discard(key)
                self._recognition_condition.notify_all()
            raise


    def load_target_inventory(
        self, target_id: str, *, list_files: Callable[[str], list[Any]],
        read_revision: Callable[[str], tuple[str, int] | None], stats: dict,
    ) -> TargetInventorySnapshot:
        """读取或复用单写入器维护的目标库存。

        有目录 etag/更新时间时先做轻量版本校验，仅在版本变化、每 32 次写入
        或 30 秒到期时重新分页读取；版本字段不可用时严格维持逐计划完整刷新。
        覆盖/删除仍另行执行文件级快照校验，任何写入异常都会立即失效缓存。
        """
        snapshot = self.get_inventory(target_id)
        current_revision = None
        revision_checked = False
        stale = (
            snapshot is not None
            and (
                snapshot.writes_since_refresh >= 32
                or time.monotonic() - snapshot.refreshed_at >= 30.0
            )
        )
        if snapshot is not None and not stale:
            current_revision = read_revision(target_id)
            revision_checked = True
            if (
                snapshot.revision is not None
                and current_revision == snapshot.revision
            ):
                stats["target_inventory_cache_hits"] = int(
                    stats.get("target_inventory_cache_hits", 0) or 0
                ) + 1
                return snapshot
            if current_revision is not None and snapshot.revision is not None:
                stats["target_revision_mismatches"] = int(
                    stats.get("target_revision_mismatches", 0) or 0
                ) + 1
            else:
                stats["target_revision_fallback_refreshes"] = int(
                    stats.get("target_revision_fallback_refreshes", 0) or 0
                ) + 1

        # 首次读取也必须先建立版本基线；否则“先 list_dir、后第一次
        # file_info”的窗口会把已经过期的列表误标为当前版本。目录在分页
        # 读取期间变化时重试一次，持续变化则失败关闭，避免基于混合快照替换。
        revision_before = current_revision
        if not revision_checked:
            revision_before = read_revision(target_id)
        files = []
        stable_revision = None
        for attempt in range(2):
            refresh_started = time.monotonic()
            files = list_files(target_id)
            stats["target_inventory_refresh_elapsed_seconds"] = round(
                float(stats.get(
                    "target_inventory_refresh_elapsed_seconds", 0.0
                ) or 0.0) + max(0.0, time.monotonic() - refresh_started),
                3,
            )
            if revision_before is None:
                break
            revision_after = read_revision(target_id)
            if revision_after is None:
                break
            if revision_after == revision_before:
                stable_revision = revision_after
                break
            stats["target_revision_mismatches"] = int(
                stats.get("target_revision_mismatches", 0) or 0
            ) + 1
            if attempt == 0:
                stats["target_inventory_unstable_retries"] = int(
                    stats.get("target_inventory_unstable_retries", 0) or 0
                ) + 1
                revision_before = revision_after
                continue
            self.invalidate_inventory(target_id)
            stats["target_inventory_unstable_failures"] = int(
                stats.get("target_inventory_unstable_failures", 0) or 0
            ) + 1
            raise RuntimeError("目标目录在库存读取期间持续变化，请稍后重试")
        snapshot = self.store_inventory(
            target_id, files,
            {item.file_id: item.name for item in files if not item.is_dir},
            revision=stable_revision,
        )
        stats["target_dir_refreshes"] = int(
            stats.get("target_dir_refreshes", 0) or 0
        ) + 1
        stats["target_inventory_refreshes"] = int(
            stats.get("target_inventory_refreshes", 0) or 0
        ) + 1
        return snapshot
