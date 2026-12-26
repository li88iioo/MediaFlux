"""qB 完成与显式手动扫描驱动的本地媒体调度器。"""
from __future__ import annotations

import logging
import os
import re
import threading
import unicodedata
import uuid
from collections import deque
from collections.abc import Collection
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from app import database as db
from app.repositories import local_media as local_media_repo
from app.clients.qbittorrent import QBittorrentClient, TorrentTask, close_qbittorrent_client
from app.config import get
from app.logger import get_logger, log_throttled
from app.modules.local_media_candidates import discover_local_media_candidates
from app.modules.local_media_models import (
    MANUAL_SCAN_TOKEN_PREFIX,
    SILENT_MANUAL_SCAN_TOKEN_PREFIX,
    LocalLibraryTarget,
    LocalMediaSource,
    LocalMediaTask,
    canonical_local_media_content_path,
    local_media_paths_overlap,
    qb_torrent_identity,
)
from app.modules.local_media_notifications import notify_local_media_task
from app.modules.local_media_scan_runs import (
    SCAN_FAILURE_MESSAGES,
    UNRECORDED_LOCAL_SCAN,
    local_media_scan_summary,
    record_local_media_scan,
)
from app.modules.local_media_service import (
    LocalMediaPostMoveError,
    LocalMediaService,
)
from app.modules.local_path_mapping import (
    LOCAL_ARCHIVE_MANUAL_ONLY,
    PathMappingError,
    assert_within,
    configured_local_roots,
    in_place_source_roots,
    local_media_roots_guard,
    overlaps_local_root,
    qb_import_sources,
    require_container_absolute_path,
    strongest_qb_source_mappings,
)
from app.modules.local_storage import LocalContentChanged, LocalFilesystemAdapter, LocalStorageError

logger = get_logger(__name__)


_MAX_CAPTURED_TASK_RESULTS = 1000
_DEFAULT_LOCAL_MEDIA_ORGANIZE_WORKERS = 2
_MAX_LOCAL_MEDIA_ORGANIZE_WORKERS = 3
_IN_PLACE_MANUAL_ONLY = "原地整理仅支持逐项手动预览并确认，请在本地整理中选择媒体"


def resolve_local_media_organize_workers() -> int:
    """本地媒体只读规划 Worker 数；正式环境默认 2，测试默认串行。"""
    configured = (get("LOCAL_MEDIA_ORGANIZE_WORKERS", "") or "").strip()
    if configured:
        try:
            requested = int(configured)
        except (TypeError, ValueError):
            requested = _DEFAULT_LOCAL_MEDIA_ORGANIZE_WORKERS
    else:
        requested = (
            1
            if os.environ.get("MEDIAFLUX_TEST_MODE", "").strip() == "1"
            else _DEFAULT_LOCAL_MEDIA_ORGANIZE_WORKERS
        )
    from app.modules.media_probe import resolve_media_probe_workers

    return max(1, min(
        requested,
        _MAX_LOCAL_MEDIA_ORGANIZE_WORKERS,
        resolve_media_probe_workers(),
    ))


class LocalMediaProbeRetryable(RuntimeError):
    """qB 完成内容暂时无法可靠判断，调用方应保留任务并稍后重试。"""


class LocalMediaSourceMigrationRequired(RuntimeError):
    """qB 已命中遗留来源，但该来源必须迁移为 Docker 容器路径。"""


class LocalMediaSourceMappingRequired(ValueError):
    """存在可接管来源，但 qB 完成路径没有命中任何路径映射。"""


class LocalMediaSourceAmbiguous(ValueError):
    """同一 qB 路径实际命中多个同优先级来源，必须先修正配置。"""


def _candidate_search_key(value: object) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", normalized)


def _candidate_matches_query(candidate: Path, query: str) -> bool:
    query_key = _candidate_search_key(query)
    return not query_key or query_key in _candidate_search_key(candidate.name)


def _source_path_error(source) -> str:
    try:
        root = require_container_absolute_path(source.local_root, label="来源目录")
        assert_within(root, root)
    except PathMappingError as exc:
        return str(exc)
    return ""


class LocalMediaScheduler:
    def __init__(
        self, *, owner: str = "admin", interval: float = 10.0,
        service=None, qb_factory=None,
    ):
        self.owner = owner
        self.interval = max(0.2, float(interval))
        self._owns_service = service is None
        self.service = service or LocalMediaService()
        self.qb_factory = qb_factory or self._default_qb_client
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._path_locks: set[str] = set()
        self._capture_result_task_ids: set[int] = set()
        self._captured_task_results: dict[int, dict[str, Any]] = {}
        self._guard = threading.RLock()
        self._stopping = False
        self._shutdown_requested = False
        self._lifecycle_generation = 0

    @staticmethod
    def _default_qb_client():
        return QBittorrentClient(
            url=get("QB_URL"), username=get("QB_USERNAME"), password=get("QB_PASSWORD"),
            api_key=get("QB_API_KEY"),
        )

    def start(self) -> None:
        with self._guard:
            if (
                self._stopping
                or self._shutdown_requested
                or (self._thread and self._thread.is_alive())
            ):
                return
            self._stop_event.clear()
            generation = self._lifecycle_generation
            self._thread = threading.Thread(
                target=self._loop,
                args=(generation,),
                name="local-media-scheduler",
                daemon=True,
            )
            self._thread.start()
        logger.info("本地媒体调度器已启动")

    def stop(self, timeout: float = 30.0) -> bool:
        with self._guard:
            self._stopping = True
            self._lifecycle_generation += 1
            self._stop_event.set()
            self._wake_event.set()
            thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))
        stopped = not thread or not thread.is_alive()
        with self._guard:
            if self._thread is thread and stopped:
                self._thread = None
            if not self._shutdown_requested:
                self._stopping = False
        return stopped

    def shutdown(self, timeout: float = 30.0) -> bool:
        """终止调度线程，并仅释放调度器内部创建的本地媒体服务。"""
        with self._guard:
            self._shutdown_requested = True
        stopped = self.stop(timeout=timeout)
        if not stopped:
            return False
        closed = True
        if self._owns_service:
            try:
                closed = self.service.close() is True
            except Exception as exc:
                closed = False
                logger.warning(
                    "关闭本地媒体调度服务失败 type=%s",
                    type(exc).__name__,
                )
        if not closed:
            return False
        _release_global_scheduler(self)
        return True

    def reload(self) -> None:
        self._wake_event.set()

    def status(self) -> dict[str, bool | float]:
        """返回无副作用的进程内状态，不启动线程或执行扫描。"""
        with self._guard:
            thread = self._thread
            return {
                "running": bool(thread and thread.is_alive()),
                "interval_seconds": self.interval,
            }

    def enqueue_completed_torrent(
        self,
        task: TorrentTask,
        *,
        wake: bool = True,
        request_id: int | None = None,
        qb_url: str | None = None,
    ) -> int | None:
        raw_path = (task.content_path or "").strip()
        if not raw_path:
            return None
        sources = local_media_repo.list_local_media_sources(owner=self.owner)
        targets = local_media_repo.list_local_library_targets(owner=self.owner)
        in_place_roots = in_place_source_roots(sources, targets)
        archive_roots = configured_local_roots(target.path for target in targets)
        candidates = qb_import_sources(sources, in_place_roots)
        mappings = strongest_qb_source_mappings(raw_path, task.save_path, candidates, in_place_sources=in_place_roots)
        if not mappings:
            if any(candidate.id not in in_place_roots for candidate in candidates):
                raise LocalMediaSourceMappingRequired(
                    "qB 完成路径未匹配任何已启用的本地媒体来源；"
                    "请在“本地整理”把 qB 路径前缀设置为 qB 所见下载根目录，"
                    "并确认来源目录指向同一宿主机目录"
                )
            return None
        if all(source_id in in_place_roots for source_id in mappings):
            return None
        strongest_matches = [(candidate, _source_path_error(candidate)) for candidate in candidates
                             if candidate.id in mappings]
        valid_matches = [candidate for candidate, error in strongest_matches if not error]
        if not valid_matches:
            raise LocalMediaSourceMigrationRequired(strongest_matches[0][1])
        actual_matches: list[tuple[LocalMediaSource, Path]] = []
        probe_errors: list[str] = []
        missing_paths: list[str] = []
        for candidate_source in valid_matches:
            candidate_mapping = mappings[candidate_source.id]
            candidate_path = assert_within(
                candidate_mapping.local_root.joinpath(
                    *candidate_mapping.relative_parts(raw_path)
                ),
                candidate_mapping.local_root,
            )
            if overlaps_local_root(candidate_path, archive_roots):
                # 同前缀的多个挂载仍按实际路径判断，允许独立来源的真实文件。
                if candidate_path.exists():
                    return None
                continue
            try:
                contains_video = LocalFilesystemAdapter(
                    candidate_mapping.local_root
                ).contains_video(candidate_path)
            except LocalContentChanged as exc:
                missing_paths.append(f"{candidate_source.name or candidate_source.id}: {exc}")
                continue
            except (LocalStorageError, OSError) as exc:
                probe_errors.append(
                    f"{candidate_source.name or candidate_source.id}: {exc}"
                )
                continue
            if contains_video:
                actual_matches.append((candidate_source, candidate_path))
        if len(actual_matches) > 1:
            names = "、".join(
                str(getattr(candidate_source, "name", "") or candidate_source.id)
                for candidate_source, _path in actual_matches
            )
            raise LocalMediaSourceAmbiguous(
                f"qB 路径同时命中多个本地媒体来源：{names}；请调整来源路径映射"
            )
        # 一个可读来源并不能排除同优先级的读取故障；明确不存在的路径可排除。
        unresolved = probe_errors or (missing_paths if not actual_matches else [])
        if unresolved:
            detail = "；".join(unresolved[:3])
            logger.warning("qB 完成内容媒体检查暂时失败: %s", detail)
            raise LocalMediaProbeRetryable(detail)
        if not actual_matches:
            return None
        source, local_path = actual_matches[0]
        identity = qb_torrent_identity(task, get("QB_URL", "") if qb_url is None else qb_url)
        if request_id is not None and not identity:
            raise ValueError("无法核对原 qB 下载任务的身份；可在本地整理中逐项预览确认")
        with local_media_roots_guard():
            current_targets = local_media_repo.list_local_library_targets(owner=self.owner)
            if overlaps_local_root(local_path, configured_local_roots(target.path for target in current_targets)):
                return None
            with db.get_conn() as conn:
                conn.execute("BEGIN")
                expected_source = local_media_repo.local_media_source_snapshot(
                    conn, source.id, owner=self.owner,
                )
            source_row = expected_source["source"]
            if (
                source_row is None
                or LocalMediaSource.from_row(source_row) != source
                or [LocalLibraryTarget.from_row(row) for row in expected_source["targets"]]
                != [target for target in targets if target.source_id == source.id]
            ):
                raise local_media_repo.LocalMediaSourceChanged("qB 路径匹配期间来源或归档目标已变化")
            if request_id is None:
                task_id, _created = local_media_repo.admit_local_media_task(
                    source.id, task.hash, str(local_path), owner=self.owner,
                    trigger="qb_completed", qb_identity=identity, expected_source_snapshot=expected_source,
                )
            else:
                task_id, _created = local_media_repo.create_and_link_qb_local_media_task(
                    request_id, source.id, task.hash, str(local_path), owner=self.owner,
                    qb_identity=identity, expected_source_snapshot=expected_source,
                )
        if wake:
            self.reload()
        return task_id

    _source_candidates = staticmethod(discover_local_media_candidates)

    def enqueue_manual_scan_candidates(
        self,
        *,
        silent: bool = False,
        capture_results: bool = False,
        source_ids: set[int] | frozenset[int] | None = None,
        candidate_query: str = "",
        expected_sources: dict[int, dict] | None = None,
        cancelled=None,
    ) -> dict[str, Any]:
        """显式扫描全部本地来源，把已存在媒体作为手动任务加入队列。

        本入口用于 Web/TG 的一次性用户操作，不依赖已废弃的目录轮询配置；
        仅预览来源和未配置归档目标的来源不会被移动。
        """
        scan_started_at = db.now()
        admitted_tasks: dict[int, bool] = {}
        source_results: list[dict[str, Any]] = []
        error_codes: set[str] = set()
        selected_source_ids = frozenset(source_ids) if source_ids is not None else None
        prefix = SILENT_MANUAL_SCAN_TOKEN_PREFIX if silent else MANUAL_SCAN_TOKEN_PREFIX
        seen_source_ids: set[int] = set()
        sources = local_media_repo.list_local_media_sources(owner=self.owner)
        targets = local_media_repo.list_local_library_targets(owner=self.owner)
        configured_targets = {target.source_id for target in targets}
        in_place_roots = in_place_source_roots(sources, targets)
        for source in sources:
            if selected_source_ids is not None and source.id not in selected_source_ids:
                continue
            seen_source_ids.add(source.id)
            source_result = {
                "id": source.id, "name": source.name, "candidates": 0,
                "queued": 0, "reused": 0, "skipped": True, "reason": "", "error": "",
            }
            source_results.append(source_result)
            if expected_sources is not None:
                from app.repositories.local_media import local_media_source_snapshot
                with db.get_conn() as conn:
                    current = local_media_source_snapshot(conn, source.id, owner=self.owner)
                if current != expected_sources.get(source.id) or (cancelled is not None and cancelled()):
                    error_codes.add("source_changed")
                    source_result["error"] = "来源配置已变化或扫描已取消"
                    continue
            source_error = _source_path_error(source)
            if source_error:
                error_codes.add("source_unavailable")
                source_result["error"] = source_error
                continue
            if source.mode == "preview_only":
                source_result["reason"] = "来源处于仅预览模式"
                continue
            if source.id in in_place_roots:
                source_result["reason"] = _IN_PLACE_MANUAL_ONLY
                continue
            if source.id not in configured_targets:
                source_result["reason"] = "尚未配置归档目标"
                continue
            candidates, error = self._source_candidates(source)
            if candidate_query:
                candidates = [
                    candidate for candidate in candidates
                    if _candidate_matches_query(candidate, candidate_query)
                ]
            if candidates:
                current_targets = local_media_repo.list_local_library_targets(owner=self.owner)
                archive_roots = configured_local_roots(target.path for target in current_targets)
                safe_candidates = [candidate for candidate in candidates if not overlaps_local_root(candidate, archive_roots)]
                if len(safe_candidates) < len(candidates):
                    source_result["reason"] = LOCAL_ARCHIVE_MANUAL_ONLY
                    if not safe_candidates and not error:
                        continue
                    candidates = safe_candidates
            if error and not candidates:
                error_codes.add("source_unavailable")
                source_result["error"] = error
                continue
            source_tasks: dict[int, bool] = {}
            enqueue_failures = 0
            if error:
                error_codes.add("scan_incomplete")
            for candidate in candidates:
                try:
                    task_id, created = local_media_repo.admit_local_media_task(
                        source.id,
                        "",
                        str(candidate),
                        owner=self.owner,
                        trigger="scan",
                        operation_token=f"{prefix}{uuid.uuid4().hex}",
                        expected_source_snapshot=expected_sources[source.id] if expected_sources is not None else None,
                        cancelled=cancelled if expected_sources is not None else None,
                    )
                    source_tasks[task_id] = created or source_tasks.get(task_id, False)
                except Exception as exc:
                    logger.warning("本地媒体手动扫描入队失败 %s: %s", candidate.name, exc)
                    enqueue_failures += 1
            if enqueue_failures:
                error_codes.add("enqueue_failed")
                error = error or SCAN_FAILURE_MESSAGES["enqueue_failed"]
            admitted_tasks.update(source_tasks)
            source_queued = sum(source_tasks.values())
            source_result.update(
                candidates=len(candidates), queued=source_queued,
                reused=len(source_tasks) - source_queued, enqueue_failures=enqueue_failures,
                skipped=False, error=error,
            )
        if expected_sources is not None:
            for missing_id in expected_sources.keys() - seen_source_ids:
                error_codes.add("source_changed")
                source_results.append({"id": missing_id, "name": "", "candidates": 0, "queued": 0, "reused": 0,
                                       "skipped": True, "reason": "", "error": "来源已不存在，请重新预检"})
        task_ids = list(admitted_tasks)
        queued_count = sum(admitted_tasks.values())
        failed_sources = sum(bool(item["error"]) for item in source_results)
        useful_sources = sum(
            not item["skipped"] and (not item["error"] or bool(item["queued"] or item["reused"]))
            for item in source_results
        )
        scan_status = (
            "partial" if useful_sources else "failed"
        ) if failed_sources else "completed"
        if capture_results and task_ids:
            with self._guard:
                self._capture_result_task_ids.update(task_ids)
        summary = {
            "ok": scan_status == "completed",
            "scan_status": scan_status,
            "scan_started_at": scan_started_at,
            "source_count": len(source_results),
            "scanned_sources": sum(1 for item in source_results if not item["skipped"]),
            "candidate_count": sum(int(item["candidates"]) for item in source_results),
            "queued_count": queued_count,
            "reused_count": len(task_ids) - queued_count,
            "failed_sources": failed_sources,
            "skipped_sources": sum(
                bool(item["skipped"] and not item["error"]) for item in source_results
            ),
            "enqueue_failures": sum(int(item.get("enqueue_failures", 0)) for item in source_results),
            "scan_errors": [{"code": code} for code in error_codes],
            "task_ids": task_ids,
            "sources": source_results,
        }
        summary.update(local_media_scan_summary(summary))

        try:
            summary["scan_ref"] = record_local_media_scan(summary, owner=self.owner)
            summary["scan_recorded"] = True
        except Exception as exc:  # noqa: BLE001 - accepted tasks must still wake if receipt storage fails
            logger.warning("本地扫描回执保存失败 type=%s", type(exc).__name__)
            summary["scan_ref"] = UNRECORDED_LOCAL_SCAN
            summary["scan_recorded"] = False
        if task_ids:
            self.reload()
        return summary

    def _complete_captured_task_result(
        self,
        task_id: int,
        result: dict[str, Any] | None,
    ) -> None:
        normalized_id = task_id
        with self._guard:
            if normalized_id not in self._capture_result_task_ids:
                return
            self._capture_result_task_ids.discard(normalized_id)
            if not isinstance(result, dict):
                return
            self._captured_task_results.pop(normalized_id, None)
            self._captured_task_results[normalized_id] = result
            while len(self._captured_task_results) > _MAX_CAPTURED_TASK_RESULTS:
                oldest_id = next(iter(self._captured_task_results))
                self._captured_task_results.pop(oldest_id, None)

    def _rebuild_manual_review_result(self, task) -> dict[str, Any] | None:
        """为已存在的待确认任务重建只读预览，供 TG 再次生成候选卡。"""
        if db.is_interrupted_local_media_write_error(task.error, task.warning):
            return None
        try:
            source = local_media_repo.get_local_media_source(task.source_id, owner=self.owner)
            if source is None or in_place_source_roots(
                [source], local_media_repo.list_local_library_targets(task.source_id, owner=self.owner),
            ):
                return None
            inspection = self.service.inspect_task(self.owner, int(task.id))
            preview = self.service.preview(
                self.owner,
                str(inspection.get("inspection_id") or ""),
                str(getattr(task, "tmdb_id", "") or ""),
                str(getattr(task, "media_type", "") or ""),
                rules_snapshot=str(getattr(task, "rules_snapshot", "") or ""),
                automatic=True,
                season_override=getattr(task, "season_override", None),
                episode_override=getattr(task, "episode_override", None),
            )
        except Exception as exc:
            logger.warning(
                "本地媒体待确认预览恢复失败 task=%s type=%s",
                getattr(task, "id", ""),
                type(exc).__name__,
            )
            return None

        review_preview = dict(preview)
        if str(review_preview.get("status") or "") == "planned":
            matches = [
                dict(item) for item in (review_preview.get("matches") or [])
                if isinstance(item, dict)
            ]
            candidates: list[dict[str, Any]] = []
            seen: set[tuple[str, str]] = set()
            for match in matches:
                tmdb_id = str(match.get("tmdb_id") or "").strip()
                media_type = str(match.get("media_type") or "").strip().lower()
                key = (tmdb_id, media_type)
                if not tmdb_id or media_type not in {"movie", "tv"} or key in seen:
                    continue
                seen.add(key)
                candidate = dict(match)
                candidate["score"] = candidate.get("confidence", 0.0)
                candidates.append(candidate)
            review_preview.update({
                "status": "requires_manual",
                "reason": str(getattr(task, "error", "") or "媒体识别结果需要人工确认"),
                "candidate": candidates[0] if candidates else {},
                "candidates": candidates,
                "files": [
                    {"name": str(item.get("source_name") or "")}
                    for item in matches if str(item.get("source_name") or "")
                ],
                "snapshot_digest": str(
                    review_preview.get("digest") or inspection.get("digest") or ""
                ),
            })
        return {
            "status": "requires_manual",
            "task_id": int(task.id),
            "preview": review_preview,
        }

    def take_captured_task_result(self, task_id: int) -> dict[str, Any] | None:
        """消费 TG 手动批次结果；复用待确认任务时按需恢复候选预览。"""
        normalized_id = task_id
        with self._guard:
            was_captured = normalized_id in self._capture_result_task_ids
            self._capture_result_task_ids.discard(normalized_id)
            captured = self._captured_task_results.pop(normalized_id, None)
        if captured is not None or not was_captured:
            return captured
        task = local_media_repo.get_local_media_task(normalized_id, owner=self.owner)
        if task is None or str(task.status) != "requires_manual":
            return None
        return self._rebuild_manual_review_result(task)

    @staticmethod
    def _is_manual_scan_task(task) -> bool:
        token = str(getattr(task, "operation_token", "") or "")
        return token.startswith((MANUAL_SCAN_TOKEN_PREFIX, SILENT_MANUAL_SCAN_TOKEN_PREFIX))

    @staticmethod
    def _is_silent_task(task) -> bool:
        token = str(getattr(task, "operation_token", "") or "")
        return token.startswith(SILENT_MANUAL_SCAN_TOKEN_PREFIX)

    @staticmethod
    def _canonical_task_path(task) -> str:
        return canonical_local_media_content_path(task.content_path)

    def _acquire_task_path(self, task) -> str | None:
        key = self._canonical_task_path(task)
        with self._guard:
            if any(local_media_paths_overlap(key, locked) for locked in self._path_locks):
                return None
            self._path_locks.add(key)
        return key

    def _release_task_path(self, key: str) -> None:
        if not key:
            return
        with self._guard:
            self._path_locks.discard(key)

    def _mark_preclaim_failure(self, task, error: str) -> None:
        review_error = db.local_media_write_review_error(task.error, task.warning)
        local_media_repo.update_local_media_task(
            task.id, owner=self.owner, status="requires_manual" if review_error else "failed",
            error=review_error or error,
        )

    def _claim_waiting_task(
        self, task, in_place_roots: dict[int, Path], archive_roots: Collection[Path],
    ) -> str | None:
        source = local_media_repo.get_local_media_source(task.source_id, owner=self.owner)
        error = ""
        if source is None:
            error = "本地媒体来源不存在"
        else:
            error = _source_path_error(source)
            # Web/Agent 确认过的重试保留历史 trigger，由写入器复算整个预览。
            confirmed_preview = task.snapshot_digest.startswith("preview:") or db.is_interrupted_local_media_write_error(
                task.error, task.warning,
            )
            if not error and (
                (source.id in in_place_roots and source.enabled)
                or (not confirmed_preview and overlaps_local_root(task.content_path, in_place_roots.values()))
            ):
                error = _IN_PLACE_MANUAL_ONLY
            if not error and not confirmed_preview:
                if task.trigger in {"scan", "qb_completed"} and overlaps_local_root(task.content_path, archive_roots):
                    error = LOCAL_ARCHIVE_MANUAL_ONLY
                elif task.trigger == "qb_completed" and not source.enabled:
                    error = "该来源的 qB 完成自动接管已停用"
                elif task.trigger == "scan" and not self._is_manual_scan_task(task):
                    error = "目录定时扫描已移除，请使用手动整理重新入队"
        if error:
            self._mark_preclaim_failure(task, error)
            return None

        key = self._acquire_task_path(task)
        if key is None:
            return None
        try:
            claimed = local_media_repo.claim_local_media_task(
                task.id, expected="waiting_stable", owner=self.owner, expected_version=task.version,
            )
        except Exception:
            self._release_task_path(key)
            raise
        if not claimed:
            self._release_task_path(key)
            return None
        return key

    def _execute_claimed_task(
        self, task, key: str, *, prepare_error: Exception | None = None,
    ) -> bool:
        qb_client = None
        try:
            if prepare_error is not None:
                raise prepare_error
            # 控制 qB 与提交文件共用单 Writer；规划 Worker 只读文件清单。
            qb_client = self.qb_factory() if task.qb_hash else None
            result = self.service.execute_task(
                self.owner, task.id, qb_client=qb_client,
            )
        except Exception as exc:
            self._complete_captured_task_result(task.id, None)
            current = local_media_repo.get_local_media_task(task.id, owner=self.owner)
            if current is None:
                return False  # 已撤销的队列项无需再发整理失败通知。
            terminal_statuses = {"completed", "requires_manual", "failed"}
            if current.status not in terminal_statuses:
                review_error = db.local_media_write_review_error(current.error, current.warning)
                failure_status = (
                    "requires_manual"
                    if review_error or isinstance(exc, LocalMediaPostMoveError)
                    else "failed"
                )
                local_media_repo.update_local_media_task(
                    task.id, owner=self.owner, status=failure_status, error=review_error or str(exc),
                )
                current = local_media_repo.get_local_media_task(task.id, owner=self.owner)
            logger.error(
                "本地媒体任务执行失败 task=%s type=%s",
                task.id, type(exc).__name__,
            )
            if not self._is_silent_task(task):
                try:
                    notify_local_media_task(
                        task.id, owner=self.owner, error=str(exc),
                    )
                except Exception as notify_exc:
                    logger.warning(
                        "本地媒体失败通知发送异常 task=%s type=%s",
                        task.id, type(notify_exc).__name__,
                    )
            elif current is not None and current.status == "requires_manual":
                try:
                    from app.modules.local_media_notifications import (
                        schedule_local_media_task_review,
                    )

                    schedule_local_media_task_review(
                        task.id,
                        self._rebuild_manual_review_result(current),
                        owner=self.owner,
                    )
                except Exception as review_exc:
                    logger.warning(
                        "静默本地媒体 Agent 复核调度异常 task=%s type=%s",
                        task.id,
                        type(review_exc).__name__,
                    )
            return False
        else:
            captured_result = (
                result
                if str(result.get("status") or "") == "requires_manual"
                else None
            )
            self._complete_captured_task_result(task.id, captured_result)
            if not self._is_silent_task(task):
                try:
                    notify_local_media_task(task.id, result, owner=self.owner)
                except Exception as notify_exc:
                    logger.warning(
                        "本地媒体完成通知发送异常 task=%s type=%s",
                        task.id, type(notify_exc).__name__,
                    )
            elif captured_result is not None:
                try:
                    from app.modules.local_media_notifications import (
                        schedule_local_media_task_review,
                    )

                    schedule_local_media_task_review(
                        task.id, captured_result, owner=self.owner
                    )
                except Exception as review_exc:
                    logger.warning(
                        "静默本地媒体 Agent 复核调度异常 task=%s type=%s",
                        task.id,
                        type(review_exc).__name__,
                    )
            return True
        finally:
            close = getattr(qb_client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception as close_exc:
                    logger.warning(
                        "关闭本地媒体 qB 客户端失败 task=%s type=%s",
                        task.id, type(close_exc).__name__,
                    )
            self._release_task_path(key)

    def _process_waiting(self, task, in_place_roots: dict[int, Path], archive_roots: Collection[Path]) -> bool:
        try:
            key = self._claim_waiting_task(task, in_place_roots, archive_roots)
        except Exception as exc:
            # 保持旧语义：认领阶段异常同样进入统一失败落库与通知。
            return self._execute_claimed_task(task, "", prepare_error=exc)
        if key is None:
            return False
        return self._execute_claimed_task(task, key)

    def _parallel_planning_worker_count(self) -> int:
        safe_method = getattr(type(self.service), "parallel_planning_safe", None)
        create_method = getattr(type(self.service), "create_planning_worker", None)
        if not callable(safe_method) or not callable(create_method):
            return 1
        try:
            if not bool(self.service.parallel_planning_safe()):
                return 1
        except Exception:
            return 1
        return resolve_local_media_organize_workers()

    def _task_supports_parallel_planning(self, task) -> bool:
        if db.is_interrupted_local_media_write_error(task.error, task.warning):
            return False
        source = local_media_repo.get_local_media_source(task.source_id, owner=self.owner)
        return source is not None and (source.media_type or "") != "nsfw"

    def _run_parallel_planning_batch(
        self, tasks: list, workers: int, in_place_roots: dict[int, Path], archive_roots: Collection[Path],
    ) -> int:
        """支持并行的注入服务同样须提供 operation_lease 与 create_planning_worker。"""
        if not tasks:
            return 0
        # 规划 worker 共享父服务的 scraper，整个已接纳批次都持有其 lease。
        with self.service.operation_lease():
            planner_local = threading.local()
            planner_guard = threading.Lock()
            planners: list[LocalMediaService] = []

            def planner_for_thread():
                planner = getattr(planner_local, "service", None)
                if planner is None:
                    planner = self.service.create_planning_worker()
                    planner_local.service = planner
                    with planner_guard:
                        planners.append(planner)
                return planner

            def prepare(task):
                planner = planner_for_thread()
                if not task.qb_hash or Path(task.content_path).is_file():
                    return planner.prepare_task(self.owner, task.id)
                qb_client = self.qb_factory()
                try:
                    return planner.prepare_task(self.owner, task.id, qb_client=qb_client)
                finally:
                    close_qbittorrent_client(qb_client)

            pending: deque[tuple[LocalMediaTask, str, Future]] = deque()
            iterator = iter(tasks)
            window = min(len(tasks), max(workers, workers * 2))
            processed = 0
            pool = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="local-media-plan",
            )

            def fill_window() -> None:
                nonlocal processed
                while len(pending) < window and not self._stop_event.is_set():
                    try:
                        task = next(iterator)
                    except StopIteration:
                        return
                    try:
                        key = self._claim_waiting_task(task, in_place_roots, archive_roots)
                    except Exception as exc:
                        processed += int(self._execute_claimed_task(
                            task, "", prepare_error=exc,
                        ))
                        continue
                    if key is None:
                        continue
                    try:
                        future = pool.submit(prepare, task)
                    except Exception as exc:
                        # 规划仅用于预热共享识别/探测缓存；线程池拒绝任务时
                        # 自动回退权威单 Writer 路径，不能降低原有整理成功率。
                        logger.warning(
                            "本地媒体并行预热提交失败，回退串行执行 task=%s type=%s",
                            task.id, type(exc).__name__,
                        )
                        processed += int(self._execute_claimed_task(task, key))
                        continue
                    pending.append((task, key, future))

            try:
                fill_window()
                while pending:
                    task, key, future = pending.popleft()
                    try:
                        future.result()
                    except Exception as exc:
                        # 预热失败不代表正式整理失败。Writer 会重新扫描来源、
                        # 重读最新目标库存并执行完整识别，因此这里安全降级。
                        logger.warning(
                            "本地媒体并行预热失败，回退串行执行 task=%s type=%s",
                            task.id, type(exc).__name__,
                        )
                    processed += int(self._execute_claimed_task(task, key))
                    fill_window()
            finally:
                pool.shutdown(wait=True, cancel_futures=False)
                for planner in planners:
                    try:
                        if planner.close() is not True:
                            logger.warning("关闭本地媒体规划 Worker 未完成")
                    except Exception as exc:
                        logger.warning(
                            "关闭本地媒体规划 Worker 失败 type=%s",
                            type(exc).__name__,
                        )
            return processed

    def run_once(self) -> int:
        tasks = local_media_repo.list_waiting_local_media_tasks(owner=self.owner, limit=500)
        if not tasks:
            return 0
        targets = local_media_repo.list_local_library_targets(owner=self.owner)
        in_place_roots = in_place_source_roots(
            local_media_repo.list_local_media_sources(owner=self.owner), targets,
        )
        archive_roots = configured_local_roots(target.path for target in targets)
        workers = self._parallel_planning_worker_count()
        if workers <= 1:
            processed = 0
            for task in tasks:
                if self._stop_event.is_set():
                    break
                processed += int(self._process_waiting(task, in_place_roots, archive_roots))
            return processed

        processed = 0
        batch: list[object] = []
        for task in tasks:
            if self._stop_event.is_set():
                break
            if self._task_supports_parallel_planning(task):
                batch.append(task)
                continue
            processed += self._run_parallel_planning_batch(batch, workers, in_place_roots, archive_roots)
            batch.clear()
            processed += int(self._process_waiting(task, in_place_roots, archive_roots))
        processed += self._run_parallel_planning_batch(batch, workers, in_place_roots, archive_roots)
        return processed

    def _loop(self, generation: int) -> None:
        while not self._stop_event.is_set():
            with self._guard:
                if generation != self._lifecycle_generation:
                    return
            try:
                self.run_once()
            except Exception as exc:
                log_throttled(
                    logger, logging.ERROR, f"local-media-scheduler:{type(exc).__name__}",
                    "本地媒体调度周期失败 type=%s", type(exc).__name__,
                )
            self._wake_event.wait(self.interval)
            self._wake_event.clear()


_scheduler: LocalMediaScheduler | None = None
_scheduler_lock = threading.Lock()


def _release_global_scheduler(scheduler: LocalMediaScheduler) -> None:
    """仅在成功关闭的实例仍是全局实例时释放引用。"""
    global _scheduler
    with _scheduler_lock:
        if _scheduler is scheduler:
            _scheduler = None


def get_local_media_scheduler() -> LocalMediaScheduler:
    global _scheduler
    with _scheduler_lock:
        if _scheduler is None:
            _scheduler = LocalMediaScheduler()
        return _scheduler


def reload_local_media_scheduler_config() -> bool:
    """刷新常驻消费者，不重建线程或中断正在执行的任务。"""
    with _scheduler_lock:
        scheduler = _scheduler
    return scheduler is None or scheduler.service.reload_config()


def peek_local_media_scheduler_status() -> dict[str, bool | float]:
    """读取已存在调度器的状态；未初始化时不构造服务或读取配置。"""
    with _scheduler_lock:
        scheduler = _scheduler
    if scheduler is None:
        return {"running": False, "interval_seconds": 0.0}
    return scheduler.status()
