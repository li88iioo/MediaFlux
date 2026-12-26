"""网盘整理后台任务管理。

Web 与 Telegram 共用进程级单任务锁，支持多源目录、状态查询和协作式停止。
停止只阻止后续扫描/移动，已经完成的云盘操作不会回滚。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta
from typing import Any, Callable

from app import config
from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.agent.owner_routes import normalize_delivery_route
from app.clients.guangya import GuangYaClient, GuangYaLoginRequired, close_guangya_client
from app.logger import get_logger
from app.modules.directory_scrape import PreviewSnapshotGuangYaClient
from app.modules.directory_scrape_errors import (
    DirectoryScrapePublicError,
    OrganizeWriteOutcomeUnknown,
    public_error_message,
)
from app.modules.download_staging_cleanup import (
    cleanup_download_staging,
    cleanup_report,
    merge_cleanup_report,
    source_inside_protected_staging,
    staging_roots_in_source,
)
from app.modules.download_staging_snapshot import (
    STAGING_SETTLE_MAX_ATTEMPTS,
    SettledDownloadSource,
    read_staging_snapshot,
    staging_member,
    staging_settle_delay,
)
from app.modules.media_probe import resolve_media_probe_workers
from app.modules.organize import Organizer, OrganizeRules, archived_file_targets, resolve_organize_workers
from app.modules.organize_groups import GROUP_STATUS_PARTIAL, resolve_group_status
from app.modules.organize_results import build_organize_result, organize_strm_error, read_organize_result
from app.modules.organize_runtime import OrganizeTaskRuntime
from app.modules.organize_models import OrganizeScanUnsafeError
from app.modules.organize_scan import OrganizeScanResult
from app.modules.organize_sources import normalize_organize_sources
from app.modules.process_lock import CrossProcessLock
from app.repositories.download_staging import (
    complete_staging_confirmation_phase,
    list_staging_cleanup_requests,
)
from app.repositories.organize_history import next_unsettled_organize_task_run, recover_return_receipts, settle_organize_task_run
from app.repositories.organize_operation_jobs import (
    BROWSER_FS_CHANGE_VERSION,
    CLOUD_COPY_PENDING_CODE,
    FROZEN_DIRECTORY_SCRAPE_VERSION,
    OrganizeOperationAdmissionError,
    OrganizeOperationCancelled,
    OrganizeOperationExpired,
    OrganizeOperationQueueFullError,
    checkpoint_browser_copy,
    claim_organize_operation_job,
    count_pending_organize_operation_jobs,
    count_running_organize_operation_jobs,
    defer_organize_operation_job,
    enqueue_organize_operation_job,
    fail_pending_organize_operation_job,
    find_browser_file_job,
    finish_organize_operation_job,
    get_organize_operation_job,
    get_organize_operation_job_for_owner,
    is_organize_operation_cancel_requested,
    organize_operation_job_id_from_public_ref,
    organize_operation_owner_digest,
    organize_operation_queue_position,
    recover_orphaned_organize_operation_jobs,
    sanitize_organize_operation_result,
    verify_organize_operation_payload,
)

logger = get_logger(__name__)
DEFAULT_DURABLE_OPERATION_TTL_SECONDS = 3_600


class _DownloadSourceNotSettled(OrganizeScanUnsafeError):
    pass


class _SettledDownloadWriteGuard:
    """核对整源落稳范围，后续各组仍按实时扫描和原对象写前核验执行。"""

    def __init__(self, source: SettledDownloadSource, client: GuangYaClient,
                 task_id: str, run_id: int):
        self.source = source
        self.client = client
        self.task_id = task_id
        self.run_id = run_id
        self.entered_execution = False
        self.members: dict[str, tuple] = {}
        self._verify_request()

    def _verify_directory(self, directory_id: str, parent_id: str, name: str) -> None:
        error = OrganizeScanUnsafeError if self.entered_execution else _DownloadSourceNotSettled
        try:
            directory = self.client.file_info(directory_id)
        except Exception as exc:
            raise error("无法核实下载目录身份") from exc
        if (directory is None or not directory.is_dir or directory.file_id != directory_id
                or (parent_id and directory.parent_id != parent_id)
                or (name and directory.name != name)):
            raise error("下载目录身份已变化")

    def _observe(self) -> tuple[int, str, dict[str, tuple]]:
        source = self.source
        self._verify_directory(source.directory_id, source.parent_id, source.name)
        try:
            snapshot = read_staging_snapshot(self.client, source.directory_id)
        except Exception as exc:
            raise _DownloadSourceNotSettled("整理前无法核实下载目录，等待重新落稳") from exc
        self._verify_request()
        return snapshot

    def _verify_request(self) -> None:
        row = download_requests_repo.get_download_request(self.source.request_id)
        if (row is None or row["status"] == "cancelled" or row["gy_status"] != "completed"
                or not row["gy_isolated"] or row["attention_cleared_at"]
                or row["organize_status"] != "running"
                or row["organize_task_id"] != self.task_id or row["organize_run_id"] != self.run_id
                or SettledDownloadSource.from_request(row) != self.source):
            error = OrganizeScanUnsafeError if self.entered_execution else _DownloadSourceNotSettled
            raise error("下载整理的来源归属已变化")

    def verify(self, scan: OrganizeScanResult | None = None) -> None:
        # 首次写入前核对整棵树，后续组只允许执行原落稳范围内的成员。
        if not self.entered_execution:
            count, digest, self.members = self._observe()
            if not count or digest != self.source.digest:
                raise _DownloadSourceNotSettled("整理前下载目录或成员已变化，等待重新落稳")
        else:
            self._verify_request()
            source = self.source
            self._verify_directory(source.directory_id, source.parent_id, source.name)
        if scan is not None:
            items = [video.file for video in scan.scanned_videos]
            items.extend(item for group in scan.companion_files.values() for item in group)
            directories = {directory_id for directory_id, *_ in scan.scanned_dirs} - {self.source.directory_id}
            if (any(self.members.get(item.file_id) != staging_member(item.parent_id, item) for item in items)
                    or any(directory_id not in self.members for directory_id in directories)):
                error = OrganizeScanUnsafeError if self.entered_execution else _DownloadSourceNotSettled
                raise error("下载整理扫描超出原落稳成员范围")
            if self.entered_execution:
                for directory_id in directories:
                    parent_id, _, name, *_ = self.members[directory_id]
                    self._verify_directory(directory_id, parent_id, name)
        self.entered_execution = True

    def has_unsettled_files(self) -> bool:
        _, _, members = self._observe()
        # 已移出的文件和随之变化的目录版本都不构成新增成员。
        return any(not member[3] and self.members.get(file_id) != member for file_id, member in members.items())


class _OrderedSourceWriteCoordinator:
    """允许来源并行规划，但按配置顺序提交云盘写入。"""

    def __init__(self, source_count: int):
        self._condition = threading.Condition()
        self._writer = threading.Lock()
        self._next_index = 0
        self._completed: set[int] = set()
        self._source_count = max(0, source_count)

    def gate(self, source_index: int) -> "_OrderedSourceWriteGate":
        return _OrderedSourceWriteGate(self, source_index)

    def acquire(self, source_index: int) -> None:
        with self._condition:
            while source_index != self._next_index:
                self._condition.wait()
        self._writer.acquire()

    def release(self) -> None:
        self._writer.release()

    def complete(self, source_index: int) -> None:
        with self._condition:
            self._completed.add(source_index)
            while (
                self._next_index < self._source_count
                and self._next_index in self._completed
            ):
                self._next_index += 1
            self._condition.notify_all()


class _OrderedSourceWriteGate:
    def __init__(self, coordinator: _OrderedSourceWriteCoordinator, source_index: int):
        self._coordinator = coordinator
        self._source_index = source_index

    def acquire(self) -> bool:
        self._coordinator.acquire(self._source_index)
        return True

    def release(self) -> None:
        self._coordinator.release()

    def __enter__(self) -> "_OrderedSourceWriteGate":
        self.acquire()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.release()


def _unresolved_skip_count(plans: Any) -> int:
    """只统计已结束且没有媒体身份的识别失败，保留合法去重/待确认/探测。"""
    return sum(
        1 for plan in (plans or ())
        if getattr(plan, "action", "") == "skip"
        and (match := getattr(plan, "match", None)) is not None
        and bool(getattr(match, "error", ""))
        and not getattr(match, "need_confirm", False)
        and not getattr(plan, "media_probe_pending", False)
        and not (getattr(match, "tmdb_id", "") or getattr(match, "external_id", ""))
    )


def _merge_source_stats(aggregate: dict[str, Any], stats: dict[str, Any]) -> None:
    """稳定合并单来源统计，供串行与并行调度复用。"""
    aggregate["scan_complete"] = bool(
        aggregate.get("scan_complete", True) and stats.get("scan_complete", True)
    )
    for key, value in stats.items():
        if (
            isinstance(value, int)
            and not isinstance(value, bool)
            and key != "stopped"
        ):
            aggregate[key] = int(aggregate.get(key, 0) or 0) + value
    aggregate.setdefault("strm_changes", []).extend(
        list(stats.get("strm_changes") or [])
    )
    aggregate["strm_force_full"] = bool(
        aggregate.get("strm_force_full") or stats.get("strm_force_full")
    )
    for key in ("media_items", "confirmation_groups", "group_results", "protected_staging_dirs"):
        values = stats.get(key) or []
        if isinstance(values, list):
            aggregate.setdefault(key, []).extend(
                item for item in values if isinstance(item, dict)
            )
    parents = aggregate.setdefault("duplicate_cleanup_parent_ids", [])
    parents.extend(
        parent for parent in stats.get("duplicate_cleanup_parent_ids") or []
        if parent not in parents
    )
    for key in (
        "confirmations",
        "skip_reasons",
        "empty_dir_cleanup_reasons",
        "scan_errors",
    ):
        for value in stats.get(key) or []:
            Organizer._append_reason(aggregate, key, value, limit=10)


def _operation_result_status(result: object) -> str:
    """按执行回执判定终态，单次/持久化操作共用，不能把返回字典当成功。"""
    if not isinstance(result, dict):
        return "completed"
    if result.get("requires_manual") is True:
        return "manual_review"
    if result.get("success") is False or result.get("ok") is False or result.get("failed"):
        return "partial" if result.get("completed") or result.get("partial") else "failed"
    if result.get("partial") is True:
        return "partial"
    stats = result.get("stats")
    if not isinstance(stats, dict):
        return "completed"
    if organize_strm_error(stats):
        return "partial"
    for key in (
        "failed", "replacement_cleanup_failed", "duplicate_cleanup_failed", "empty_dir_cleanup_failed",
        "source_dir_cleanup_failed", "audit_failures",
        "verification_failed", "stopped", "scan_errors",
    ):
        value = stats.get(key)
        try:
            failed = int(value or 0) > 0
        except (TypeError, ValueError):
            failed = bool(value)
        if failed:
            return "partial"
    return "completed"


def _credential_snapshot_is_current(client: Any, expected_generation: int | None) -> bool:
    """确认后台线程仍使用提交时的同一凭据世代。"""
    if client is None or expected_generation is None:
        return True
    try:
        generation = int(getattr(client, "credential_generation", -1))
    except (TypeError, ValueError):
        return False
    try:
        logged_in = bool(getattr(client, "logged_in", False))
    except Exception:
        return False
    return logged_in and generation == expected_generation


def _publish_download_lifecycles(
    request_ids: list[int] | tuple[int, ...],
    *,
    stats: dict | None = None,
) -> bool:
    accepted = True
    if not request_ids:
        return False
    try:
        from app.modules.telegram_download_lifecycle import publish_download_lifecycle

        for request_id in request_ids:
            accepted = bool(
                publish_download_lifecycle(request_id, stats=stats)
            ) and accepted
    except Exception as exc:
        logger.warning(
            "整理链路更新下载事务通知失败 type=%s", type(exc).__name__
        )
        return False
    return accepted


_SOURCE_ROOT_CLEANUP_UNSAFE_STATS = (
    "failed",
    "scan_errors",
    "protected_staging_dirs",
    "stopped",
    "replacement_cleanup_failed",
    "duplicate_cleanup_failed",
    "audit_failures",
)


def _protected_organize_root_ids(rules: OrganizeRules) -> tuple[set[str], str]:
    """读取永久整理根保护集；配置异常时返回错误并要求调用方 fail-closed。"""
    sources, error = normalize_organize_sources(
        config.get("GY_ORGANIZE_SOURCE_DIRS", "")
    )
    protected = {"0", (rules.target_dir_id or "").strip()}
    protected.update((item.get("id") or "").strip() for item in sources)
    try:
        protected.update(download_requests_repo.list_protected_guangya_staging_ids())
    except Exception as exc:
        logger.warning(
            "读取活动下载隔离目录保护集失败 type=%s", type(exc).__name__
        )
        error = error or "无法读取活动下载隔离目录，已停止删除型清理"
    protected.discard("")
    return protected, error


def _protected_source_ids(
    sources: list[dict[str, str]], *, staging_ids: set[str] | None = None,
) -> set[str]:
    """合并本轮来源与所有活动下载隔离目录，阻止跨任务误删。"""
    protected = {
        (source.get("id") or "").strip()
        for source in sources
        if (source.get("id") or "").strip()
    }
    protected.update(download_requests_repo.list_protected_guangya_staging_ids() if staging_ids is None else staging_ids)
    return protected


def _cleanup_manual_source_root(
    organizer: Organizer,
    source_id: str,
    source_name: str,
    rules: OrganizeRules,
    stats: dict[str, Any],
    *,
    trigger_type: str,
    cancel_check: Callable[[], bool] | None = None,
    source_scope_id: str = "",
    release_source_id: str = "",
    cleaned_child_id: str = "",
    departed_targets: dict[str, str | None] | None = None,
) -> None:
    """安全清理手动选择的临时空源根，永久配置根和归档根永不删除。"""
    stats.setdefault("source_dir_cleaned", 0)
    if trigger_type != "manual" or not rules.clean_empty:
        return
    if any(stats.get(key) for key in _SOURCE_ROOT_CLEANUP_UNSAFE_STATS):
        stats["source_dir_cleanup_skipped"] = int(
            stats.get("source_dir_cleanup_skipped", 0) or 0
        ) + 1
        Organizer._append_reason(
            stats,
            "empty_dir_cleanup_reasons",
            "本次整理存在待确认、失败或扫描异常，已保留手动来源目录",
            limit=6,
        )
        return

    source_id = (source_id or "").strip()
    protected, error = _protected_organize_root_ids(rules)
    if error:
        stats["source_dir_cleanup_skipped"] = int(
            stats.get("source_dir_cleanup_skipped", 0) or 0
        ) + 1
        Organizer._append_reason(
            stats,
            "empty_dir_cleanup_reasons",
            "整理来源配置无法安全解析，已保留手动来源目录",
            limit=6,
        )
        logger.warning("永久整理源配置无效，已保留手动整理源目录: %s", error)
        return
    if not source_id:
        stats["source_dir_cleanup_skipped"] = int(
            stats.get("source_dir_cleanup_skipped", 0) or 0
        ) + 1
        Organizer._append_reason(
            stats,
            "empty_dir_cleanup_reasons",
            "来源目录标识缺失，已跳过空目录清理",
            limit=6,
        )
        return
    try:
        staging_ids = download_requests_repo.list_protected_guangya_staging_ids()
        parents: dict[str, Any] = {}
        if source_inside_protected_staging(organizer.client, source_id, staging_ids, info_cache=parents):
            from app.modules.organize_confirmations import _finalize_confirmed_downloads

            root_id = source_id if source_id in staging_ids else next(
                str(item.parent_id) for item in parents.values() if str(item.parent_id) in staging_ids
            )
            _finalize_confirmed_downloads(
                {"source_dir_id": root_id}, organizer.client, stats, rules,
                cancel_check=cancel_check,
            )
            return
    except Exception as exc:
        stats["source_dir_cleanup_failed"] = int(stats.get("source_dir_cleanup_failed", 0) or 0) + 1
        Organizer._append_reason(
            stats, "empty_dir_cleanup_reasons", "下载目录归属无法核实，已保留来源目录", limit=6,
        )
        logger.warning("手动来源目录归属核验失败 type=%s", type(exc).__name__)
        return
    if source_id in protected:
        stats["source_dir_cleanup_protected"] = int(
            stats.get("source_dir_cleanup_protected", 0) or 0
        ) + 1
        Organizer._append_reason(
            stats,
            "empty_dir_cleanup_reasons",
            "配置的来源根目录按安全策略保留，仅清理其中的空子目录",
            limit=6,
        )
        return

    cleanup = getattr(organizer, "_clean_empty_dirs_report", None)
    if not callable(cleanup):
        return
    departed = archived_file_targets(stats) if departed_targets is None else dict(departed_targets)
    if cleaned_child_id:
        departed[cleaned_child_id] = None
    report = cleanup(
        [(source_id, 0, "", 0)],
        protected_source_ids=protected,
        cancel_check=cancel_check,
        source_dir_id=source_scope_id or source_id,
        release_source_id=release_source_id,
        departed_targets=departed,
    )
    if not isinstance(report, dict):
        return
    cleaned = int(report.get("cleaned", 0) or 0)
    if report.get("stopped"):
        stats["stopped"] = 1
        stats["source_dir_cleanup_skipped"] = int(stats.get("source_dir_cleanup_skipped", 0) or 0) + 1
    failures = int(report.get("delete_failures", 0) or 0)
    unsupported = int(report.get("unsupported", 0) or 0)
    for report_key, stats_key in (
        ("promo_files_recycled", "promo_files_recycled"),
        ("protected", "source_dir_cleanup_protected"),
        ("not_empty", "source_dir_cleanup_not_empty"),
        ("unavailable", "source_dir_cleanup_unavailable"),
    ):
        value = int(report.get(report_key, 0) or 0)
        if value:
            stats[stats_key] = int(stats.get(stats_key, 0) or 0) + value
    for reason in report.get("reasons", []) or []:
        Organizer._append_reason(
            stats, "empty_dir_cleanup_reasons", reason, limit=6
        )
    if cleaned:
        stats["source_dir_cleaned"] = int(stats.get("source_dir_cleaned", 0) or 0) + cleaned
        stats["empty_dirs_cleaned"] = int(stats.get("empty_dirs_cleaned", 0) or 0) + cleaned
        logger.info("手动整理已清理空源目录: %s", source_name or source_id)
    if failures:
        stats["source_dir_cleanup_failed"] = int(
            stats.get("source_dir_cleanup_failed", 0) or 0
        ) + failures
    if unsupported:
        stats["source_dir_cleanup_unsupported"] = int(
            stats.get("source_dir_cleanup_unsupported", 0) or 0
        ) + unsupported


class OrganizeTaskManager:
    def __init__(self) -> None:
        self._lock = CrossProcessLock("guangya-organize")
        self._state_lock = threading.Lock()
        self._admission_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._task: dict[str, Any] = {}
        self._worker: threading.Thread | None = None
        self._operation_history: deque[dict[str, Any]] = deque(maxlen=16)
        self._task_history: deque[dict[str, Any]] = deque(maxlen=32)
        self._operation_queue_wakeup = threading.Event()
        self._operation_dispatcher: threading.Thread | None = None
        self._settlement_retry_at = 0.0
        self._settlement_cursor = 0
        self._recycle_recovery_cursor: int | None = None
        self._archive_settlement_cursor = 0
        self._shutting_down = False

    def _has_unpersisted_settlement_locked(self) -> bool:
        """调用方须持有 _state_lock；仅内存回执阻止当前任务被替换。"""
        return self._task.get("status") == "running" and bool(
            (self._task.get("result") or {}).get("request_settlement")
        )

    def start(
        self,
        sources: list[dict[str, str]],
        rules: OrganizeRules,
        *,
        trigger_type: str = "manual",
        chat_id: str = "",
        delivery_route: Mapping[str, Any] | None = None,
        download_request_ids: Sequence[int | str | float] | None = None,
        client: Any | None = None,
        expected_credential_generation: int | None = None,
        take_client_ownership: bool = False,
        settled_download_source: SettledDownloadSource | None = None,
    ) -> dict:
        if not sources:
            return {"ok": False, "error": "至少选择一个源目录"}
        try:
            route = normalize_delivery_route(delivery_route or {})
            if route:
                if chat_id.strip() and chat_id.strip() != route["chat_id"]:
                    raise ValueError("Telegram delivery route mismatch")
                chat_id = route["chat_id"]
        except ValueError:
            return {"ok": False, "error": "Telegram 通知地址无效"}
        try:
            request_ids = list(dict.fromkeys(
                int(item) for item in (download_request_ids or [])
            ))
        except (TypeError, ValueError):
            return {"ok": False, "error": "下载请求标识无效"}
        if settled_download_source is not None and (
            trigger_type != "download" or request_ids != [settled_download_source.request_id]
            or [source.get("id") for source in sources] != [settled_download_source.directory_id]
        ):
            return {"ok": False, "error": "光鸭下载整理范围无效"}
        task_id = uuid.uuid4().hex
        owns_client = client is None or take_client_ownership

        self._admission_lock.acquire()
        with self._state_lock:
            if self._shutting_down:
                self._admission_lock.release()
                return {"ok": False, "error": "服务正在停止，暂不接受新的整理任务"}
            if self._has_unpersisted_settlement_locked():
                self._admission_lock.release()
                return {"ok": False, "error": "网盘整理任务正在运行：前次回执尚待结算，数据库恢复后将自动结算；勿重复整理"}
            try:
                pending_operation = count_pending_organize_operation_jobs() > 0
            except Exception as exc:
                self._admission_lock.release()
                logger.warning(
                    "检查光鸭持久化操作队列失败 type=%s",
                    type(exc).__name__,
                )
                return {
                    "ok": False,
                    "error": "无法检查网盘整理任务状态",
                    "retryable": True,
                }
            if pending_operation:
                self._admission_lock.release()
                return {"ok": False, "error": "网盘整理任务正在运行"}
        try:
            acquired = self._lock.acquire(blocking=False)
        except Exception as exc:
            self._admission_lock.release()
            logger.warning(
                "获取光鸭整理互斥锁失败 type=%s",
                type(exc).__name__,
            )
            return {
                "ok": False,
                "error": "无法检查网盘整理任务状态",
                "retryable": True,
            }
        if not acquired:
            self._admission_lock.release()
            return {"ok": False, "error": "网盘整理任务正在运行"}
        validator = None
        validation_succeeded = False
        try:
            validator = Organizer(client=client) if client is not None else Organizer()
            if client is None:
                client = getattr(validator, "client", None)
            if client is not None and expected_credential_generation is None:
                try:
                    expected_credential_generation = int(
                        getattr(client, "credential_generation")
                    )
                except (AttributeError, TypeError, ValueError):
                    # 测试替身或兼容客户端可以不实现世代；真实 GuangYaClient
                    # 始终提供持久化 credential_generation。
                    expected_credential_generation = None
            for source in sources:
                validator._validate_target_outside_source(
                    source["id"], rules.target_dir_id
                )
            validation_succeeded = True
        except Exception as exc:
            self._lock.release()
            self._admission_lock.release()
            if isinstance(exc, GuangYaLoginRequired):
                return {"ok": False, "error": exc.public_message, "error_code": exc.code}
            if isinstance(exc, DirectoryScrapePublicError):
                return {"ok": False, "error": public_error_message(exc)}
            logger.error("整理目录边界校验失败", exc_info=True)
            return {"ok": False, "error": "无法校验光鸭整理目录"}
        finally:
            if validator is not None:
                if validation_succeeded and owns_client:
                    # 校验器把内部创建的光鸭 Client 移交给后台任务；
                    # 自身的 TMDB/MetaTube 资源仍在当前调用中释放。
                    validator._owns_client = False
                close = getattr(validator, "close", None)
                if callable(close):
                    close()
        run_id: int = 0
        task_initialized = False
        try:
            resolved_chat_id = (chat_id or "").strip()
            if not resolved_chat_id and request_ids:
                try:
                    request_row = download_requests_repo.get_download_request(request_ids[0])
                except Exception as exc:
                    # 通知上下文是可选信息；数据库短暂不可读不应在已取得跨进程
                    # 锁后中断任务并泄漏锁。后续状态写入仍按各自错误边界处理。
                    logger.warning(
                        "读取整理任务通知上下文失败 request=%s type=%s",
                        request_ids[0],
                        type(exc).__name__,
                    )
                    request_row = None
                if request_row is not None:
                    resolved_chat_id = str(request_row["chat_id"] or "").strip()
            chat_id = resolved_chat_id
            initial_result = build_organize_result(
                {},
                status="running",
                source_results=sources,
                task_id=task_id,
            )
            initial_result["source_count"] = len(sources)
            if route:
                initial_result["delivery_route"] = route
            run_payload = json.dumps(initial_result, ensure_ascii=False, default=str)
            run_id = db.add_task_run(
                "guangya_organize", trigger_type, result=run_payload
            )
            self._cancel_event.clear()
            with self._state_lock:
                self._task = {
                    "id": task_id,
                    "run_id": run_id,
                    "status": "running",
                    "message": "整理任务已启动",
                    "stoppable": True,
                    "sources": sources,
                    "rules": rules,
                    "chat_id": (chat_id or "").strip(),
                    "current_source": "",
                    "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "finished_at": "",
                    "stats": {},
                    "error": "",
                    "trigger_type": trigger_type,
                    "notification_sent": False,
                }
            task_initialized = True
            for request_id in request_ids:
                fields = dict(
                    organize_started=1, organize_task_id=task_id,
                    organize_run_id=run_id or None, organize_status="running",
                    organize_attempts=0, organize_next_retry_at=None,
                    organize_error="", organize_finished_at=None,
                    strm_status="pending", strm_error="", strm_finished_at=None,
                )
                if trigger_type != "download":
                    download_requests_repo.update_download_request(request_id, **fields)
                elif not download_requests_repo.update_claimed_download_organize(
                    request_id, staging=settled_download_source.binding if settled_download_source else None, **fields,
                ):
                    raise RuntimeError("下载整理认领已经变化，停止启动")
            _publish_download_lifecycles(request_ids)
            worker = threading.Thread(
                target=self._run,
                args=(
                    task_id,
                    run_id,
                    sources,
                    rules,
                    (chat_id or "").strip(),
                    request_ids,
                    (trigger_type or "manual").strip().lower(),
                    client,
                    expected_credential_generation,
                    owns_client,
                    route,
                ),
                kwargs={"settled_download_source": settled_download_source} if settled_download_source else {},
                name=f"organize-{task_id[:8]}",
                daemon=False,
            )
            with self._state_lock:
                self._worker = worker
            worker.start()
        except Exception:
            logger.exception("启动光鸭整理任务失败 task_id=%s", task_id)
            if owns_client:
                close_guangya_client(client)
            finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with self._state_lock:
                self._worker = None
                if task_initialized:
                    self._task.update({
                        "status": "failed",
                        "message": "整理任务启动失败",
                        "error": "整理任务启动失败",
                        "stoppable": False,
                        "finished_at": finished_at,
                    })
            try:
                # 下载跟踪器根据本次启动回执统一决定退避或终止，避免双方重复退回队列。
                rollback_ids = request_ids if trigger_type != "download" else []
                for request_id in rollback_ids:
                    try:
                        download_requests_repo.update_download_request(
                            request_id, organize_started=0, organize_status="queued",
                            organize_attempts=1, organize_next_retry_at=None,
                            organize_error="整理任务启动失败，可稍后重试",
                            strm_status="pending", strm_error="",
                        )
                    except Exception:
                        logger.exception("记录整理任务启动失败请求状态异常 request=%s", request_id)
                _publish_download_lifecycles(rollback_ids)
                if run_id:
                    try:
                        failed_result = build_organize_result(
                            {},
                            status="failed",
                            source_results=sources,
                            task_id=task_id,
                            error="整理任务启动失败",
                        )
                        if route:
                            failed_result["delivery_route"] = route
                        db.finish_task_run(
                            run_id,
                            "failed",
                            result=json.dumps(failed_result, ensure_ascii=False),
                            error="整理任务启动失败",
                        )
                    except Exception:
                        logger.exception("记录整理任务启动失败状态异常 task_id=%s", task_id)
            finally:
                try:
                    self._lock.release()
                finally:
                    self._admission_lock.release()
            failure = {"ok": False, "error": "整理任务启动失败", "retryable": True, "error_code": "thread_start_failed"}
            if trigger_type == "download":
                failure["failed_task_id"] = task_id
            return failure
        self._admission_lock.release()
        return {
            "ok": True, "task_id": task_id, "run_id": run_id,
            "message": "整理任务已启动",
        }

    def resume(self) -> None:
        """应用启动时重新接受任务并恢复尚未执行的持久化操作。"""
        with self._admission_lock:
            with self._state_lock:
                self._shutting_down = False
                self._recycle_recovery_cursor = 0
                self._archive_settlement_cursor = 0
        try:
            # 每个 Worker 都保留一个轻量 dispatcher。这样其它 Worker 在
            # 持锁进程异常退出后，也能根据跨进程锁收束孤儿 running 任务。
            self._ensure_operation_dispatcher()
            self._operation_queue_wakeup.set()
        except Exception as exc:
            logger.warning(
                "恢复光鸭持久化操作队列失败 type=%s", type(exc).__name__
            )

    def begin_shutdown(self) -> None:
        """立即关闭新整理任务准入，等待动作由 shutdown() 统一完成。"""
        with self._admission_lock:
            with self._state_lock:
                self._shutting_down = True
        self._operation_queue_wakeup.set()

    def shutdown(self, timeout: float = 30.0) -> bool:
        """停止接收新任务，并在安全边界等待当前任务结束。"""
        with self._admission_lock:
            with self._state_lock:
                self._shutting_down = True
                worker = self._worker
                stoppable = self._task.get("stoppable") is not False
                running = self._task.get("status") in {"running", "stopping"}
                if running and stoppable:
                    self._task["status"] = "stopping"
                    self._task["message"] = "服务关闭中，正在安全停止整理任务"
                    self._cancel_event.set()
        self._operation_queue_wakeup.set()
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=max(0.0, float(timeout)))
        drained = not worker or not worker.is_alive()
        if not drained:
            logger.warning("整理任务未能在关闭超时内结束 task=%s", self._task.get("id", ""))
        return drained

    def stop(
        self,
        *,
        expected_task_id: str = "",
        require_running: bool = False,
    ) -> dict:
        """协作式停止任务；可选原子校验任务身份与运行态。"""
        expected_id = (expected_task_id or "").strip()
        with self._state_lock:
            current_id = str(self._task.get("id") or "").strip()
            if expected_id and current_id != expected_id:
                return {"ok": False, "error": "整理任务状态已变化"}
            allowed_statuses = {"running"} if require_running else {"running", "stopping"}
            if self._task.get("status") not in allowed_statuses:
                return {"ok": False, "error": "当前没有运行中的整理任务"}
            if self._task.get("stoppable") is False:
                return {"ok": False, "error": "当前纠偏操作处于不可中断的原子写入阶段"}
            self._task["status"] = "stopping"
            self._task["message"] = "正在停止，将在当前文件操作完成后退出"
            self._cancel_event.set()
        return {"ok": True, "message": "已发送停止请求"}

    def task_status(self) -> dict:
        """返回纯任务状态，供调度器观察结果，避免状态接口递归。"""
        with self._state_lock:
            queue_payload = self._operation_queue_payload_locked()
            history_payload = list(self._operation_history)
            if not self._task:
                return {
                    "id": "", "status": "idle", "message": "暂无整理任务",
                    "stoppable": False, "sources": [], "current_source": "", "started_at": "",
                    "finished_at": "", "stats": {}, "error": "", "trigger_type": "",
                    "operation_queue": queue_payload,
                    "operation_history": history_payload,
                }
            result = dict(self._task)
            rules = result.pop("rules", None)
            result.pop("chat_id", None)
            result.pop("dedupe_key", None)
            result.pop("owner_digest", None)
            if result.get("durable"):
                result["id"] = ""
                result["reference"] = ""
            if rules is not None:
                result["target_dir_id"] = rules.target_dir_id
            # 轮询接口每秒被 Web 拉取；大型任务的 STRM 变化清单与组级
            # 结果可达数千条，属于内部联动数据，没有任何状态消费方读取。
            # 只保留计数，避免把数百 KB 的内部载荷反复序列化给前端。
            stats = result.get("stats")
            if isinstance(stats, dict) and (
                "strm_changes" in stats or "group_results" in stats
            ):
                slim = {
                    key: value for key, value in stats.items()
                    if key not in {"strm_changes", "group_results"}
                }
                slim["strm_changes_count"] = len(stats.get("strm_changes") or [])
                result["stats"] = slim
            result["operation_queue"] = queue_payload
            result["operation_history"] = history_payload
            return result

    def task_result(
        self, task_id: str, *, owner: str | None = None, web_owner: str | None = None,
    ) -> dict | None:
        """按任务 ID 查询当前或近期终态；公开编号必须绑定调用主体。"""
        expected = (task_id or "").strip()
        if not expected:
            return None
        public_reference = expected.upper().startswith("GY-")
        if public_reference:
            if not (owner or "").strip():
                return None
            try:
                expected = organize_operation_job_id_from_public_ref(expected)
            except ValueError:
                return None
        owner_digest = (
            organize_operation_owner_digest(str(owner))
            if (owner or "").strip() else ""
        )
        with self._state_lock:
            for task in (self._task, *self._task_history):
                if str(task.get("id") or "") != expected:
                    continue
                if owner_digest and str(task.get("owner_digest") or "") != owner_digest:
                    continue
                if task.get("durable"):
                    continue  # 持久任务以数据库为唯一事实，不能让旧worker缓存复活已清理的回执。
                result = dict(task)
                # 只有普通扫描使用 counters；单次操作与持久作业保留各自的执行回执。
                if not result.get("durable") and not result.get("operation") and isinstance(result.get("result"), dict):
                    result["result"] = read_organize_result(result["result"])
                return result
        if web_owner is not None and not web_owner:
            return None
        job_owner = web_owner if web_owner is not None else owner
        try:
            row = (
                get_organize_operation_job_for_owner(expected, job_owner)
                if job_owner else get_organize_operation_job(expected)
            )
        except ValueError:
            row = None
        if row is None or row["purged_at"] is not None or (
            web_owner is not None and row["job_kind"] not in {"directory_scrape", "agent_guangya_fs_change"}
        ):
            return None
        try:
            persisted_result = json.loads(str(row["result_json"] or "{}"))
        except (TypeError, ValueError):
            persisted_result = {}
        status = str(row["status"] or "")
        public_status = "queued" if status == "pending" else status
        receipt: dict[str, str | bool | int | dict[str, object]] = {
            "id": str(row["job_id"] or ""),
            "status": public_status,
            "message": (
                "光鸭复制仍在处理中，完成后将继续原计划"
                if status == "pending" and row["error_code"] == CLOUD_COPY_PENDING_CODE else
                f"{str(row['operation'] or '操作')}已排队"
                if status == "pending" else
                f"{str(row['operation'] or '操作')}需要人工核验"
                if status == "manual_review" else
                f"{str(row['operation'] or '操作')}{'已完成' if status == 'completed' else '部分完成' if status == 'partial' else '执行失败' if status == 'failed' else '已取消' if status == 'cancelled' else '正在执行'}"
            ),
            "operation": str(row["operation"] or ""),
            "reference": str(row["reference"] or ""),
            "started_at": str(row["started_at"] or ""),
            "finished_at": str(row["finished_at"] or ""),
            "error": str(row["error"] or ""),
            "error_code": str(row["error_code"] or ""),
            "result": persisted_result if isinstance(persisted_result, dict) else {},
            "durable": True,
        }
        if web_owner is not None:
            receipt["queue_position"] = organize_operation_queue_position(expected) if status == "pending" else 0
        return receipt

    def status(self) -> dict:
        result = self.task_status()
        try:
            from app.modules.organize_scheduler import get_organize_scheduler

            result["schedule"] = get_organize_scheduler().status()
        except Exception as exc:
            logger.warning(
                "读取网盘整理调度状态失败 type=%s",
                type(exc).__name__,
            )
            result["schedule"] = {
                "enabled": False, "cron": "", "cron_valid": False,
                "config_error": "调度状态不可用", "next_run": "", "last_result": {},
            }
        return result

    def clean_empty(self, sources: list[dict[str, str]], *, client=None) -> dict:
        if not sources:
            return {"ok": False, "error": "至少选择一个源目录"}
        with self._admission_lock:
            with self._state_lock:
                if self._shutting_down:
                    return {"ok": False, "error": "服务正在停止，暂不接受新的整理操作"}
            if count_pending_organize_operation_jobs() or not self._lock.acquire(blocking=False):
                return {"ok": False, "error": "网盘整理任务正在运行"}
            organizer = None
            try:
                combined = cleanup_report()
                details = []
                organizer = Organizer(client=client) if client is not None else Organizer()
                try:
                    rules = OrganizeRules.from_config()
                    permanent_ids, config_error = _protected_organize_root_ids(rules)
                    if config_error:
                        return {"ok": False, "error": config_error}
                    staging_ids = set(download_requests_repo.list_protected_guangya_staging_ids())
                    # permanent辅助方法也含活动隔离根；专用收尾单独按请求解保护。
                    permanent_ids -= staging_ids
                    configured_sources, _ = normalize_organize_sources(config.get("GY_ORGANIZE_SOURCE_DIRS", ""))
                    permanent_ids.update(item["id"] for item in configured_sources)
                    permanent_ids.update({"0", (rules.target_dir_id or "0")})
                    protected_source_ids = _protected_source_ids(sources) | permanent_ids
                    direct_root = sources[0]["id"] if len(sources) == 1 and sources[0]["id"] in staging_ids else ""
                    rows = list_staging_cleanup_requests(source_id=direct_root)
                except Exception as exc:
                    logger.warning("读取下载目录清理保护集失败 type=%s", type(exc).__name__)
                    return {"ok": False, "error": "无法安全读取下载目录与来源配置，已停止空目录清理"}
                handled: set[str] = set()
                for source in sources:
                    report = cleanup_report()
                    try:
                        selected = staging_roots_in_source(organizer.client, rows, source["id"])
                        selected = [row for row in selected if str(row["gy_target_dir"]) not in handled]
                        selected_ids = {str(row["gy_target_dir"]) for row in selected}
                        for row in selected:
                            if row.get("organize_status") == "requires_manual":
                                complete_staging_confirmation_phase(row)
                        specialized = cleanup_download_staging(
                            organizer.client, [int(row["id"]) for row in selected],
                            source_ids=selected_ids, protected_ids=permanent_ids,
                            scope_ids={source["id"]},
                        )
                        merge_cleanup_report(report, specialized)
                        handled.update(selected_ids)
                        if source_inside_protected_staging(organizer.client, source["id"], staging_ids):
                            # 同请求收尾已单独处理；不可再经通用扫描触碰已回收/受保护的根。
                            if source["id"] not in handled:
                                report["protected"] += 1
                                report["reasons"].append("所选目录位于受保护下载范围内，已保留")
                        else:
                            ordinary: dict[str, Any] | int = organizer.clean_empty_dirs(
                                source["id"], with_report=True, with_diagnostics=True,
                                protected_source_ids=protected_source_ids,
                            )
                            if not isinstance(ordinary, dict):
                                ordinary = {"cleaned": (ordinary or 0)}
                            already_reported = set(ordinary.pop("_protected_directory_ids", [])) & handled
                            old_scope_reason = ordinary.pop("_protected_scope_reason", "")
                            if already_reported:
                                ordinary["protected"] = max(0, int(ordinary.get("protected") or 0) - len(already_reported))
                                ordinary["reasons"] = [reason for reason in ordinary.get("reasons", []) if reason != old_scope_reason]
                                if ordinary["protected"]:
                                    ordinary["reasons"].append(f'{ordinary["protected"]} 个来源或下载范围按保护规则保留')
                            merge_cleanup_report(report, ordinary)
                    except Exception as exc:
                        logger.warning("清理来源空目录失败 type=%s", type(exc).__name__)
                        report["scan_failures"] += 1
                        report["reasons"].append("来源扫描或保护校验失败，未继续执行清理")
                    public = {key: value for key, value in report.items() if not key.startswith("_")}
                    details.append({**source, **public})
                    merge_cleanup_report(combined, report)
                result = {key: value for key, value in combined.items() if not key.startswith("_")}
                return {
                    "ok": True,
                    "partial": bool(result["scan_failures"] or result["delete_failures"]
                                    or result["unsupported"] or result["unavailable"]),
                    **result,
                    "sources": details,
                }
            finally:
                close = getattr(organizer, "close", None)
                if callable(close):
                    close()
                self._lock.release()

    def start_operation(
        self,
        operation: str,
        reference: str,
        callback: Callable[[], object],
        *,
        dedupe_key: str = "",
    ) -> dict:
        """提交与全量整理共用互斥锁的单次即时云盘写操作。"""
        operation = (operation or "操作").strip() or "操作"
        reference = (reference or "").strip()
        dedupe_key = (dedupe_key or "").strip()
        task_id = uuid.uuid4().hex
        with self._admission_lock:
            with self._state_lock:
                if self._shutting_down:
                    return {"ok": False, "error": "服务正在停止，暂不接受新的整理操作"}
                duplicate = self._find_operation_locked(dedupe_key)
                if self._has_unpersisted_settlement_locked():
                    return {"ok": False, "error": "整理回执尚未保存，数据库恢复后将自动结算", "retryable": True}
                if duplicate is not None:
                    return {
                        "ok": True,
                        "task_id": duplicate["id"],
                        "message": duplicate["message"],
                        "queued": False,
                        "queue_position": 0,
                        "replayed": True,
                    }
            try:
                durable_has_items = (
                    count_pending_organize_operation_jobs() > 0
                    or count_running_organize_operation_jobs() > 0
                )
            except Exception as exc:
                logger.warning(
                    "检查光鸭持久化队列准入失败 type=%s", type(exc).__name__
                )
                durable_has_items = True

            if (
                not durable_has_items
                and self._lock.acquire(blocking=False)
            ):
                return self._launch_operation_with_lock(
                    task_id,
                    operation,
                    reference,
                    callback,
                    dedupe_key=dedupe_key,
                )

            return {"ok": False, "error": "网盘整理任务正在运行"}

    def start_durable_operation(
        self,
        operation: str,
        reference: str,
        *,
        job_kind: str,
        owner: str,
        payload: dict[str, Any],
        dedupe_key: str,
        job_id: str | None = None,
        queue_if_busy: bool = True,
        ttl_seconds: int = DEFAULT_DURABLE_OPERATION_TTL_SECONDS,
        on_admitted: Callable[[Any, Any, bool], None] | None = None,
    ) -> dict:
        """提交可在进程重启后恢复的单次云盘操作。

        仅 ``pending`` 状态会在重启后继续执行；已经进入 ``running`` 的
        云端写操作只有在同一把跨进程锁确认空闲后才收束为 ``manual_review``，
        避免误判仍存活的执行者，也避免对未知远端副作用盲目重放。
        """
        operation = (operation or "操作").strip() or "操作"
        reference = (reference or "").strip()
        busy = {"ok": False, "error": "网盘整理任务正在运行"}
        with self._admission_lock, ExitStack() as writer:
            with self._state_lock:
                if self._shutting_down:
                    return {"ok": False, "error": "服务正在停止，暂不接受新的整理操作"}
                available = self._worker is None and not self._has_unpersisted_settlement_locked()
            if job_kind == "agent_guangya_fs_change" and payload.get("version") == BROWSER_FS_CHANGE_VERSION:
                existing = find_browser_file_job(owner=owner, dedupe_key=dedupe_key, job_id=job_id)
                if existing is not None:
                    return self._durable_replay_receipt(existing)
            if not queue_if_busy:
                if not available or not self._lock.acquire(blocking=False):
                    return busy
                writer.callback(self._lock.release)
            try:
                if not queue_if_busy and (
                    count_pending_organize_operation_jobs() or count_running_organize_operation_jobs()
                ):
                    return busy
                row, replayed = enqueue_organize_operation_job(
                    job_kind=job_kind,
                    owner=owner,
                    operation=operation,
                    reference=reference,
                    payload=payload,
                    dedupe_key=dedupe_key,
                    job_id=job_id,
                    ttl_seconds=ttl_seconds,
                    on_admitted=on_admitted,
                )
            except OrganizeOperationAdmissionError:
                raise
            except OrganizeOperationQueueFullError:
                return {
                    "ok": False, "error": "光鸭操作队列已满，请等待现有任务完成",
                    "retryable": True, "error_code": "durable_queue_full",
                }
            except Exception as exc:
                logger.warning(
                    "创建光鸭持久化操作失败 operation=%s type=%s",
                    operation, type(exc).__name__,
                )
                return {
                    "ok": False, "error": f"{operation}排队失败",
                    "retryable": True, "error_code": "durable_queue_write_failed",
                }
            task_id = str(row["job_id"] or "")
            if replayed:
                return self._durable_replay_receipt(row)

            with self._state_lock:
                can_launch_now = (
                    self._worker is None
                    and not self._has_unpersisted_settlement_locked()
                )
            if can_launch_now and (not queue_if_busy or self._lock.acquire(blocking=False)):
                if queue_if_busy:
                    writer.callback(self._lock.release)
                try:
                    claimed = claim_organize_operation_job(task_id)
                except Exception as exc:
                    logger.warning(
                        "领取新建光鸭持久化操作失败 operation=%s type=%s",
                        operation, type(exc).__name__,
                    )
                    return {
                        "ok": False, "error": f"{operation}排队失败",
                        "retryable": True, "error_code": "durable_queue_claim_failed",
                    }
                if claimed is not None:
                    writer.pop_all()  # worker 接管互斥锁。
                    return self._launch_durable_operation_with_lock(claimed)
                if not queue_if_busy:
                    fail_pending_organize_operation_job(
                        task_id, error_code="operation_busy", error=busy["error"],
                    )
                    return busy
                writer.close()

            try:
                self._ensure_operation_dispatcher()
            except Exception:
                logger.exception(
                    "启动光鸭持久化操作调度线程失败 operation=%s", operation
                )
                fail_pending_organize_operation_job(
                    task_id,
                    error_code="queue_dispatcher_start_failed",
                    error=f"{operation}排队失败",
                )
                return {
                    "ok": False, "error": f"{operation}排队失败",
                    "retryable": True, "error_code": "queue_dispatcher_start_failed",
                }
            self._operation_queue_wakeup.set()
            current = get_organize_operation_job(task_id)
            current_status = str(current["status"] or "") if current is not None else "pending"
            position = (
                organize_operation_queue_position(task_id)
                if current_status == "pending" else 0
            )
            queued = current_status == "pending"
            return {
                "ok": True, "task_id": task_id,
                "message": (
                    f"{operation}已排队，前方 {max(0, position - 1)} 项"
                    if queued else f"{operation}已被调度执行"
                ),
                "queued": queued, "queue_position": position,
            }

    @staticmethod
    def _durable_replay_receipt(row) -> dict:
        task_id = str(row["job_id"])
        status = str(row["status"])
        queued = status == "pending"
        suffix = "已排队" if queued else "正在执行" if status == "running" else "已有受理记录"
        return {
            "ok": True, "task_id": task_id,
            "message": f"{row['operation']}{suffix}",
            "queued": queued,
            "queue_position": organize_operation_queue_position(task_id) if queued else 0,
            "replayed": True,
        }

    def _launch_durable_operation_with_lock(self, row: Any) -> dict:
        task_id = str(row["job_id"] or "")
        operation = str(row["operation"] or "操作")
        reference = str(row["reference"] or "")
        generation = int(row["lease_generation"] or 0)
        self._cancel_event.clear()
        with self._state_lock:
            self._task = {
                "id": task_id, "status": "running",
                "message": f"{operation}已启动", "operation": operation,
                "stoppable": False, "reference": reference, "sources": [],
                "current_source": reference,
                "started_at": str(row["started_at"] or datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                "finished_at": "", "stats": {}, "error": "",
                "durable": True, "owner_digest": str(row["owner_digest"] or ""),
            }
        try:
            worker = threading.Thread(
                target=self._run_durable_operation,
                args=(dict(row),),
                name=f"organize-durable-{task_id[:8]}",
                daemon=False,
            )
            with self._state_lock:
                self._worker = worker
            worker.start()
        except Exception:
            logger.exception("启动光鸭持久化操作线程失败 operation=%s", operation)
            persisted = False
            try:
                persisted = finish_organize_operation_job(
                    task_id, expected_lease_generation=generation, status="failed",
                    error_code="WorkerStartFailed", error=f"{operation}启动失败",
                )
            except Exception as persist_exc:
                logger.warning(
                    "持久化光鸭操作启动失败终态异常 type=%s",
                    type(persist_exc).__name__,
                )
            finally:
                with self._state_lock:
                    self._worker = None
                    self._task.update({
                        "status": "failed" if persisted else "manual_review",
                        "message": (
                            f"{operation}启动失败" if persisted
                            else f"{operation}需要人工核验"
                        ),
                        "error": (
                            f"{operation}启动失败" if persisted
                            else "任务启动失败且状态未能可靠持久化，请核对后重试"
                        ),
                        "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    self._remember_task_locked(self._task)
                    self._remember_operation_locked(self._task)
                self._lock.release()
                self._operation_queue_wakeup.set()
            return {"ok": False, "error": f"{operation}启动失败"}
        return {"ok": True, "task_id": task_id, "message": f"{operation}已启动"}

    @staticmethod
    def _execute_durable_operation(row: dict[str, Any]) -> object:
        if not verify_organize_operation_payload(row):
            raise ValueError("持久化操作参数完整性校验失败")
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except (TypeError, ValueError) as exc:
            raise ValueError("持久化操作参数损坏") from exc
        if not isinstance(payload, dict):
            raise ValueError("持久化操作参数损坏")
        task_id = str(row.get("job_id") or "")
        generation = int(row.get("lease_generation") or 0)

        def cancel_check() -> None:
            if is_organize_operation_cancel_requested(
                task_id, expected_lease_generation=generation
            ):
                raise OrganizeOperationCancelled("光鸭操作已取消")
            # 领取时冻结的期限不得因等待/重领而延长；每次领域读写前沿用同一守卫。
            if time.time() >= float(row["expires_at"]):
                raise OrganizeOperationExpired("原执行期限已到，已停止后续操作；已受理的云端操作未被撤销，请核验其结果")

        cancel_check()
        kind = str(row.get("job_kind") or "")
        if kind in {"agent_directory_scrape", "directory_scrape"}:
            from app.modules.directory_scrape import (
                execute_durable_directory_scrape_job,
            )

            if kind == "directory_scrape" and payload.get("version") not in (3, FROZEN_DIRECTORY_SCRAPE_VERSION):
                raise ValueError("旧目录刮削任务缺少可恢复的预览")
            return execute_durable_directory_scrape_job(
                payload, cancel_check=cancel_check
            )
        if kind in {"agent_guangya_cleanup", "agent_guangya_rename"}:
            # 只识别历史任务供核验；旧执行器已退役，禁止重放旧计划。
            return {"status": "manual_review", "summary": "旧名称/清理任务已退役，请核验原对象后重新预览",
                    "stats": {"unknown": 1}, "cloud_write": False}
        if kind == "agent_guangya_fs_change":
            from app.modules.guangya_fs_change import execute_browser_file_operation, execute_fs_change_plan

            if payload.get("version") == BROWSER_FS_CHANGE_VERSION:
                client = GuangYaClient()
                try:
                    return execute_browser_file_operation(
                        client, payload, cancel_check=cancel_check,
                        record_copy=lambda provider_task, item: checkpoint_browser_copy(
                            task_id, lease_generation=generation, task_id=provider_task, item=item,
                        ),
                    )
                finally:
                    close_guangya_client(client)
            return execute_fs_change_plan(
                payload, cancel_check=cancel_check, lease_generation=generation
            )
        raise ValueError("不支持的持久化操作类型")

    def _run_durable_operation(self, row: dict[str, Any]) -> None:
        from app.modules.guangya_fs_change import (
            GuangYaFSCheckpointError,
            GuangYaFSCopyPending,
        )

        task_id = str(row.get("job_id") or "")
        operation = str(row.get("operation") or "操作")
        generation = int(row.get("lease_generation") or 0)
        error = error_code = ""
        try:
            try:
                result = self._execute_durable_operation(row)
                status = ("manual_review" if row.get("job_kind") in {"agent_guangya_cleanup", "agent_guangya_rename"}
                          else _operation_result_status(result))
            except GuangYaFSCopyPending as exc:
                result = exc.operation_result
                status, error_code = "queued", CLOUD_COPY_PENDING_CODE
            except Exception as exc:
                logger.error("持久化整理操作失败 operation=%s type=%s", operation, type(exc).__name__)
                result = getattr(exc, "operation_result", {})
                cancelled = isinstance(exc, OrganizeOperationCancelled)
                expired = isinstance(exc, OrganizeOperationExpired)
                requires_review = (
                    expired
                    or isinstance(exc, (GuangYaFSCheckpointError, OrganizeWriteOutcomeUnknown))
                    or (isinstance(result, dict) and result.get("requires_manual") is True)
                )
                status = "manual_review" if requires_review else "cancelled" if cancelled else "failed"
                error_code = "" if cancelled else type(exc).__name__
                error = "" if status == "cancelled" else (
                    public_error_message(exc) if isinstance(exc, DirectoryScrapePublicError)
                    else str(exc) if expired
                    else "操作检查点未能保存，请核对云端结果，勿重复提交" if status == "manual_review"
                    else f"{operation}失败，请重新检查后重试"
                )
            result_payload = result if isinstance(result, dict) else {}
            safe_result = sanitize_organize_operation_result(result_payload)
            try:
                persisted = False
                if status == "queued":
                    persisted = defer_organize_operation_job(task_id,
                        expected_lease_generation=generation, result=result_payload)
                    if not persisted:
                        cancelled = is_organize_operation_cancel_requested(task_id, expected_lease_generation=generation)
                        status = "cancelled" if cancelled else "manual_review"
                        error_code = "" if cancelled else "CopyFollowupUnavailable"
                        error = "" if cancelled else "复制已提交但无法继续跟踪，请核对云端结果，勿重复提交"
                if status != "queued":
                    persisted = finish_organize_operation_job(task_id,
                        expected_lease_generation=generation, status=status,
                        error_code=error_code, error=error, result=result_payload)
            except Exception as persist_exc:
                logger.warning("持久化光鸭操作状态写入异常 type=%s", type(persist_exc).__name__)
                persisted = False
            memory_status = status if persisted else "manual_review"
            message = (
                "光鸭复制仍在处理中，完成后将继续原计划" if memory_status == "queued"
                else f"{operation}" + {
                    "completed": "已完成", "partial": "部分完成", "failed": "失败",
                    "cancelled": "已取消", "manual_review": "需要人工核验",
                }[memory_status]
            )
            with self._state_lock:
                if self._task.get("id") == task_id:
                    self._task.update({
                        "status": memory_status, "message": message,
                        "error": error if persisted else "操作结果未能可靠持久化，请核对目标目录，勿重复提交",
                        "error_code": error_code, "current_source": "", "group_progress": {},
                        "finished_at": "" if memory_status == "queued" else datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "result": safe_result,
                    })
                    self._remember_task_locked(self._task)
                    self._remember_operation_locked(self._task)
        finally:
            with self._state_lock:
                if self._task.get("id") == task_id:
                    self._worker = None
            self._lock.release()
            self._operation_queue_wakeup.set()
            self._wake_download_tracker()


    def _launch_operation_with_lock(
        self,
        task_id: str,
        operation: str,
        reference: str,
        callback: Callable[[], object],
        *,
        dedupe_key: str = "",
    ) -> dict:
        """在已持有跨进程锁时启动单次操作。"""
        self._cancel_event.clear()
        with self._state_lock:
            self._task = {
                "id": task_id,
                "status": "running",
                "message": f"{operation}已启动",
                "operation": operation,
                "stoppable": False,
                "reference": reference,
                "sources": [],
                "current_source": reference,
                "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": "",
                "stats": {},
                "error": "",
                "dedupe_key": dedupe_key,
            }
        try:
            worker = threading.Thread(
                target=self._run_operation,
                args=(task_id, operation, reference, callback),
                name=f"organize-op-{task_id[:8]}",
                daemon=False,
            )
            with self._state_lock:
                self._worker = worker
            worker.start()
        except Exception:
            logger.exception("启动光鸭整理操作线程失败 operation=%s", operation)
            with self._state_lock:
                self._worker = None
                self._task.update({
                    "status": "failed", "message": f"{operation}启动失败",
                    "error": f"{operation}启动失败", "stoppable": False,
                    "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                })
                self._remember_task_locked(self._task)
                self._remember_operation_locked(self._task)
            self._lock.release()
            self._operation_queue_wakeup.set()
            return {"ok": False, "error": f"{operation}启动失败"}
        return {"ok": True, "task_id": task_id, "message": f"{operation}已启动"}

    def _find_operation_locked(self, dedupe_key: str) -> dict[str, Any] | None:
        if not dedupe_key:
            return None
        if (
            self._task.get("dedupe_key") == dedupe_key
            and self._task.get("status") in {"running", "stopping"}
        ):
            return {
                "id": str(self._task.get("id") or ""),
                "message": str(self._task.get("message") or "任务正在运行"),
            }
        return None

    def _operation_queue_payload_locked(self) -> dict[str, Any]:
        # 通用状态仅显示聚合数量，详细回执按调用主体查询。
        try:
            durable_count = count_pending_organize_operation_jobs()
        except Exception as exc:
            logger.warning(
                "读取光鸭持久化操作队列失败 type=%s", type(exc).__name__
            )
            durable_count = 0
        return {
            "total": durable_count,
            "items": [],
            "durable_pending_count": durable_count,
        }

    def _remember_task_locked(self, task: dict[str, Any]) -> None:
        task_id = str(task.get("id") or "")
        if not task_id:
            return
        self._task_history = deque(
            (item for item in self._task_history if str(item.get("id") or "") != task_id),
            maxlen=self._task_history.maxlen,
        )
        self._task_history.appendleft({
            "id": task_id,
            "status": str(task.get("status") or ""),
            "message": str(task.get("message") or ""),
            "operation": str(task.get("operation") or ""),
            "reference": str(task.get("reference") or ""),
            "trigger_type": str(task.get("trigger_type") or ""),
            "finished_at": str(task.get("finished_at") or ""),
            "error": str(task.get("error") or ""),
            "error_code": str(task.get("error_code") or ""),
            "stats": dict(task.get("stats") or {}),
            "notification_sent": bool(task.get("notification_sent")),
            "result": task.get("result") if isinstance(task.get("result"), dict) else {},
            "owner_digest": str(task.get("owner_digest") or ""),
            "durable": bool(task.get("durable")),
        })

    def _remember_operation_locked(self, task: dict[str, Any]) -> None:
        if bool(task.get("durable")):
            return
        result = task.get("result")
        compact_result: dict[str, Any] = {}
        if isinstance(result, dict):
            stats = result.get("stats")
            if isinstance(stats, dict):
                compact_result["stats"] = dict(stats)
        self._operation_history.appendleft({
            "id": str(task.get("id") or ""),
            "status": str(task.get("status") or ""),
            "message": str(task.get("message") or ""),
            "operation": str(task.get("operation") or ""),
            "reference": str(task.get("reference") or ""),
            "finished_at": str(task.get("finished_at") or ""),
            "error": str(task.get("error") or ""),
            "result": compact_result,
        })

    def _ensure_operation_dispatcher(self) -> None:
        with self._state_lock:
            current = self._operation_dispatcher
            if current is not None and current.is_alive():
                return
            dispatcher = threading.Thread(
                target=self._operation_dispatch_loop,
                name="organize-operation-queue",
                daemon=True,
            )
            self._operation_dispatcher = dispatcher
        try:
            dispatcher.start()
        except Exception:
            with self._state_lock:
                if self._operation_dispatcher is dispatcher:
                    self._operation_dispatcher = None
            raise

    def _operation_dispatch_loop(self) -> None:
        while True:
            self._operation_queue_wakeup.wait(timeout=2.0)
            self._operation_queue_wakeup.clear()
            while True:
                with self._admission_lock:
                    with self._state_lock:
                        if self._shutting_down:
                            return
                        if self._worker is not None:
                            break
                    if time.monotonic() >= self._settlement_retry_at:
                        self._settlement_retry_at = time.monotonic() + 5.0
                        self._retry_task_settlement()
                    with self._state_lock:
                        if self._has_unpersisted_settlement_locked():
                            break  # 不能让排队操作覆盖唯一的未持久化回执。
                    try:
                        durable_pending = count_pending_organize_operation_jobs() > 0
                        durable_running = count_running_organize_operation_jobs() > 0
                    except Exception as exc:
                        logger.warning(
                            "检查光鸭持久化队列失败 type=%s", type(exc).__name__
                        )
                        durable_pending = False
                        durable_running = False
                    if not durable_pending and not durable_running:
                        break
                    if self._lock.acquire(blocking=False):
                        if durable_running:
                            try:
                                recovered = recover_orphaned_organize_operation_jobs()
                                if recovered:
                                    logger.warning(
                                        "已处理 %s 个中断光鸭操作：可核对计划重排，其余保留人工核验",
                                        recovered,
                                    )
                            except Exception as exc:
                                logger.warning(
                                    "收束光鸭孤儿操作失败 type=%s", type(exc).__name__
                                )
                                self._lock.release()
                                break
                        try:
                            row = claim_organize_operation_job()
                        except Exception as exc:
                            logger.warning(
                                "领取光鸭持久化操作失败 type=%s", type(exc).__name__
                            )
                            row = None
                        if row is None:
                            self._lock.release()
                            break
                        self._launch_durable_operation_with_lock(row)
                        break
                if self._operation_queue_wakeup.wait(timeout=0.25):
                    self._operation_queue_wakeup.clear()
                    continue

    def _run_operation(self, task_id: str, operation: str, reference: str,
                       callback: Callable[[], object]) -> None:
        try:
            result = callback()
            terminal_status = _operation_result_status(result)
            with self._state_lock:
                if self._task.get("id") == task_id:
                    self._task.update({
                        "status": terminal_status,
                        "message": f"{operation}" + {"partial": "部分完成", "failed": "失败", "completed": "已完成"}[terminal_status],
                        "current_source": "",
                        "group_progress": {},
                        "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        "result": result,
                    })
                    self._remember_task_locked(self._task)
                    self._remember_operation_locked(self._task)
        except Exception as exc:
            manual_review = isinstance(exc, OrganizeWriteOutcomeUnknown)
            error = (
                public_error_message(exc)
                if isinstance(exc, DirectoryScrapePublicError)
                else f"{operation}失败，请稍后重试"
            )
            logger.error(
                "整理操作失败 operation=%s task_id=%s type=%s reason=%s",
                operation, task_id, type(exc).__name__, error,
            )
            with self._state_lock:
                if self._task.get("id") == task_id:
                    self._task.update({
                        "status": "manual_review" if manual_review else "failed",
                        "message": f"{operation}{'需要人工核验' if manual_review else '失败'}",
                        "error": error,
                        "current_source": "",
                        "group_progress": {},
                        "finished_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    self._remember_task_locked(self._task)
                    self._remember_operation_locked(self._task)
        finally:
            with self._state_lock:
                if self._task.get("id") == task_id:
                    self._worker = None
            self._lock.release()
            self._operation_queue_wakeup.set()
            self._wake_download_tracker()

    def _retry_task_settlement(self) -> None:
        """复用 dispatcher：每周期至多补本进程回执和一条持久回执。"""
        with self._state_lock:
            pending = dict(self._task)
        local_run_id = 0
        if (pending.get("result") or {}).get("request_settlement"):
            local_run_id = int(pending["run_id"])
            self._settle_task_result(local_run_id, pending["result"])
        try:
            row = next_unsettled_organize_task_run(self._settlement_cursor)
            if row is not None:
                self._settlement_cursor = int(row["id"])
                if self._settlement_cursor != local_run_id:
                    self._settle_task_result(self._settlement_cursor, json.loads(row["result"]))
            # 另一进程仍在整理时不能把它的 returning 日志当成中断回执。
            if self._lock.acquire(blocking=False):
                try:
                    recover_return_receipts()
                    from app.modules.organize_confirmations import recover_cloud_archive_settlement

                    self._archive_settlement_cursor = recover_cloud_archive_settlement(self._archive_settlement_cursor)
                    if self._recycle_recovery_cursor is not None:
                        from app.modules.organize_correction import recover_organize_recycle_verification

                        self._recycle_recovery_cursor = recover_organize_recycle_verification(self._recycle_recovery_cursor)
                finally:
                    self._lock.release()
        except Exception as exc:
            logger.warning("读取整理待结算回执失败 type=%s", type(exc).__name__)

    def _settle_task_result(self, run_id: int, result: dict) -> None:
        """持久事实先于 UI 终态；不可写时由既有 dispatcher 自动补结算。"""
        with self._state_lock:
            if (self._task.get("id") == result.get("task_id")
                    and not (self._task.get("result") or {}).get("request_settlement")):
                self._task.update({
                    "status": "running", "stoppable": False,
                    "message": "整理执行已结束，等待保存结算结果",
                    "error": "数据库恢复后将自动补结算；未持久化回执在进程退出后会丢失，勿重复整理",
                    "current_source": result.get("current_source", ""), "group_progress": {}, "finished_at": "",
                    "stats": result["stats"], "source_results": result["sources"],
                    "notification_sent": result["notification"]["sent"],
                    "result": {**result, "status": "running"},
                })
        try:
            settlement = result["request_settlement"]
            settled = settle_organize_task_run(run_id, result)
        except Exception as exc:
            logger.error("保存整理结算失败，保留待结算回执 task_id=%s type=%s",
                         result.get("task_id"), type(exc).__name__)
            return
        with self._state_lock:
            for task in (self._task, *self._task_history):
                if task.get("id") == settled.get("task_id"):
                    task.update(status=settled["status"], message=settled["message"],
                                error=settled["error"], result=settled,
                                finished_at=db.now(), stoppable=False)
                    self._remember_task_locked(task)
                    break
        _publish_download_lifecycles([int(item) for item in settlement["requests"]], stats=settled["stats"])
        self._wake_download_tracker()

    def _run(
        self,
        task_id: str,
        run_id: int,
        sources: list[dict[str, str]],
        rules: OrganizeRules,
        chat_id: str = "",
        download_request_ids: list[int] | None = None,
        trigger_type: str = "manual",
        client: Any | None = None,
        expected_credential_generation: int | None = None,
        owns_client: bool = False,
        delivery_route: Mapping[str, Any] | None = None,
        *,
        settled_download_source: SettledDownloadSource | None = None,
    ) -> None:
        aggregate: dict[str, Any] = (
            {"delivery_route": dict(delivery_route)} if delivery_route else {}
        )
        source_results = []
        current_source = ""
        organizer = None
        request_generations: dict[int, int] = {}
        try:
            if not _credential_snapshot_is_current(client, expected_credential_generation):
                raise RuntimeError("光鸭登录凭据已变化，已拒绝执行整理")
            source_guard = None
            if settled_download_source is not None:
                if client is None:
                    raise _DownloadSourceNotSettled("整理前无法建立光鸭下载来源核验")
                source_guard = _SettledDownloadWriteGuard(settled_download_source, client, task_id, run_id)
                organizer = Organizer(
                    client=client, verify_scanned_source=source_guard.verify,
                    settled_staging=(settled_download_source.request_id, settled_download_source.directory_id),
                )
            else:
                organizer = Organizer(client=client) if client is not None else Organizer()
            protected_staging_ids = download_requests_repo.list_protected_guangya_staging_ids()
            protected_source_ids = _protected_source_ids(sources, staging_ids=protected_staging_ids)
            worker_budget = resolve_organize_workers()
            source_worker_count = min(worker_budget, max(1, len(sources)))
            source_rules = [
                rules.for_source(source.get("id") or "")
                for source in sources
            ]
            from app.modules.organize_probe_notifications import (
                build_notification_context,
            )

            chat_id = (chat_id or config.get("TG_CHAT_ID", "") or "").strip()
            request_sources: dict[int, str] = {}
            for request_id in download_request_ids or []:
                try:
                    row = download_requests_repo.get_download_request(request_id)
                    if row is not None:
                        request_sources[request_id] = str(row["gy_target_dir"] or "")
                        request_generations[request_id] = int(row["strm_generation"] or 0)
                except Exception as exc:
                    # 通知身份读取失败不能改写整理业务结果，更不能猜测私聊归属。
                    logger.warning("冻结补全通知归属失败 type=%s", type(exc).__name__)
            source_notification_contexts = [
                build_notification_context(
                    task_id=task_id if not download_request_ids else "",
                    chat_id=chat_id,
                    download_request_ids=[
                        request_id for request_id, source_id in request_sources.items()
                        if source_id == (source.get("id") or "")
                    ],
                    notify_enabled=source_rule.notify_enabled and (
                        not download_request_ids or (source.get("id") or "") in request_sources.values()
                    ),
                    topic_enabled=source_rule.notify_enabled and source_rule.library_notify,
                )
                for source, source_rule in zip(sources, source_rules)
            ]
            probe_worker_budget = resolve_media_probe_workers()
            # 成人来源使用独立 MetaTube 链。当前服务没有与 TMDB/AI 等价的
            # 全局并发治理，因此只要本轮包含成人来源，就保持来源级串行；
            # 普通来源仍可在其内部使用媒体组规划并行。
            if any(source_rule.nsfw_enabled for source_rule in source_rules):
                source_worker_count = 1
            elif any(
                source_rule.media_info_enabled and source_rule.media_probe_enabled
                for source_rule in source_rules
            ):
                # 来源并发和来源内部的 ffprobe 池共享同一个全局预算，禁止
                # 两层线程池相乘压垮家庭网络或云盘接口。
                source_worker_count = min(source_worker_count, probe_worker_budget)
            # 多来源共享同一个媒体组规划池，Worker 不再按来源静态切片；
            # 小来源结束后空闲 Worker 会自然继续领取剩余大来源的媒体单元。
            shared_planning_executor = (
                ThreadPoolExecutor(
                    max_workers=worker_budget,
                    thread_name_prefix="organize-plan-global",
                )
                if source_worker_count > 1
                else None
            )
            group_worker_budget = worker_budget
            # ffprobe 自身另有进程级槽位门，因此每个规划任务可看到完整预算，
            # 总并发仍不会超过 MEDIAFLUX_MEDIA_PROBE_WORKERS。
            source_probe_worker_budget = probe_worker_budget
            execution_order = (
                _OrderedSourceWriteCoordinator(len(sources))
                if source_worker_count > 1 else None
            )
            task_runtime = OrganizeTaskRuntime()
            source_runtime_lock = threading.Lock()
            source_runtime: list[dict[str, Any]] = [
                {
                    "index": index,
                    "name": (source.get("name") or source.get("id") or ""),
                    "status": "pending",
                    "progress": {},
                    "groups": [],
                }
                for index, source in enumerate(sources)
            ]

            def _publish_source_runtime(
                index: int,
                *,
                status: str | None = None,
                payload: dict | None = None,
            ) -> None:
                """稳定展示最早尚未完成的来源，避免并行回调导致状态来回跳。"""
                with source_runtime_lock:
                    row = source_runtime[index]
                    if status:
                        row["status"] = status
                    if payload is not None:
                        row["progress"] = dict(payload.get("progress") or {})
                        row["groups"] = [
                            dict(item) for item in (payload.get("groups") or [])
                            if isinstance(item, dict)
                        ]
                    active = next(
                        (
                            item for item in source_runtime
                            if item["status"] not in {
                                "completed", "partial", "failed", "stopped"
                            }
                        ),
                        None,
                    )
                    with self._state_lock:
                        if self._task.get("id") != task_id:
                            return
                        if active is None:
                            self._task["current_source"] = ""
                            self._task["group_progress"] = {}
                            self._task["source_groups"] = []
                            return
                        active_name = str(active.get("name") or "")
                        progress = dict(active.get("progress") or {})
                        groups = list(active.get("groups") or [])
                        self._task["current_source"] = active_name
                        self._task["group_progress"] = progress
                        self._task["source_groups"] = groups
                        detail = ""
                        current_index = int(progress.get("current_index") or 0)
                        total = int(progress.get("total") or 0)
                        if total and current_index:
                            detail = f"{current_index}/{total}"
                            label = str(progress.get("current_group") or "")
                            stage = str(progress.get("current_stage_label") or "")
                            if label:
                                detail = f"{detail} · {label}"
                            if stage:
                                detail = f"{detail} · {stage}"
                        self._task["message"] = (
                            f"正在整理：{active_name} · {detail}"
                            if detail else f"正在整理：{active_name}"
                        )

            def _run_source(
                index: int,
                source: dict[str, str],
                source_organizer: Organizer | None,
            ) -> tuple[int, dict[str, str], dict[str, Any] | None, Exception | None]:
                local_organizer = source_organizer
                owns_local_organizer = False
                source_name = (source.get("name") or source.get("id") or "")
                source_execution_gate = (
                    execution_order.gate(index) if execution_order is not None else None
                )
                try:
                    if self._cancel_event.is_set():
                        _publish_source_runtime(index, status="stopped")
                        return index, source, None, None
                    _publish_source_runtime(index, status="running")
                    if local_organizer is None:
                        # 共享线程安全的光鸭连接池，各来源持有独立 scraper/cache，
                        # 杜绝识别上下文在 worker 间串扰。
                        local_organizer = Organizer(client=organizer.client)
                        owns_local_organizer = True
                    if not _credential_snapshot_is_current(
                        client, expected_credential_generation
                    ):
                        raise RuntimeError("光鸭登录凭据已变化，已拒绝继续整理")
                    source_rule = source_rules[index]

                    def _publish_group_progress(payload: dict) -> None:
                        _publish_source_runtime(index, payload=payload)

                    local_organizer._validate_target_outside_source(
                        source["id"], source_rule.target_dir_id
                    )
                    _plans, stats = local_organizer.organize(
                        source["id"], source_rule, dry_run=False,
                        cancel_event=self._cancel_event, post_actions=False,
                        source_name=source_name,
                        require_complete_scan=True,
                        protected_source_ids=protected_source_ids,
                        protected_staging_ids=protected_staging_ids,
                        automatic=trigger_type in {"cron", "download", "telegram"},
                        group_progress=_publish_group_progress,
                        planning_workers=group_worker_budget,
                        media_probe_workers=source_probe_worker_budget,
                        planning_executor=shared_planning_executor,
                        execution_lock=source_execution_gate,
                        task_runtime=task_runtime,
                        notification_context=source_notification_contexts[index],
                    )
                    if source_guard is not None and not source_guard.entered_execution and not self._cancel_event.is_set():
                        source_guard.verify()
                    # 身份失败的 skip 与合法重复文件不同：记录在对应来源，
                    # 不能把同批其它已完成下载一起标记失败。
                    stats = dict(stats)
                    stats["unresolved_skipped"] = _unresolved_skip_count(_plans)
                    cleanup_context = (
                        source_execution_gate
                        if source_execution_gate is not None else nullcontext()
                    )
                    with cleanup_context:
                        _cleanup_manual_source_root(
                            local_organizer,
                            source["id"],
                            source_name,
                            source_rule,
                            stats,
                            trigger_type=trigger_type,
                            cancel_check=self._cancel_event.is_set,
                            release_source_id=source["id"],
                        )
                    terminal = "stopped" if self._cancel_event.is_set() else resolve_group_status(stats)
                    _publish_source_runtime(index, status=terminal)
                    return index, source, stats, None
                except Exception as exc:  # noqa: BLE001 - 来源级边界需保留同轮其他来源结果
                    _publish_source_runtime(index, status="failed")
                    return index, source, None, exc
                finally:
                    if execution_order is not None:
                        execution_order.complete(index)
                    if owns_local_organizer and local_organizer is not None:
                        try:
                            local_organizer.close()
                        except Exception:
                            logger.warning(
                                "关闭来源整理器失败 source=%s",
                                source_name,
                                exc_info=True,
                            )

            def _accept_source_result(
                result: tuple[
                    int, dict[str, str], dict[str, Any] | None, Exception | None
                ],
                completed: dict[int, dict[str, Any]],
                failures: list[tuple[int, dict[str, str], Exception]],
            ) -> None:
                index, source, stats, error = result
                if error is not None:
                    failures.append((index, source, error))
                    return
                if stats is None:
                    return
                completed[index] = {**source, "stats": stats}
                if resolve_group_status(stats) == GROUP_STATUS_PARTIAL:
                    completed[index]["status"] = "partial"
                _merge_source_stats(aggregate, stats)
                with self._state_lock:
                    if self._task.get("id") == task_id:
                        self._task["stats"] = dict(aggregate)

            completed_sources: dict[int, dict[str, Any]] = {}
            source_failures: list[tuple[int, dict[str, str], Exception]] = []
            if source_worker_count <= 1:
                for index, source in enumerate(sources):
                    if self._cancel_event.is_set():
                        break
                    _accept_source_result(
                        _run_source(index, source, organizer),
                        completed_sources,
                        source_failures,
                    )
                    if source_failures:
                        break
            else:
                executor = ThreadPoolExecutor(
                    max_workers=source_worker_count,
                    thread_name_prefix="organize-source",
                )
                future_map: dict[Future, int] = {}
                try:
                    for index, source in enumerate(sources):
                        future = executor.submit(
                            _run_source,
                            index,
                            source,
                            organizer if index == 0 else None,
                        )
                        future_map[future] = index
                    for future in as_completed(future_map):
                        _accept_source_result(
                            future.result(), completed_sources, source_failures
                        )
                finally:
                    executor.shutdown(wait=True, cancel_futures=True)
                    if shared_planning_executor is not None:
                        shared_planning_executor.shutdown(
                            wait=True, cancel_futures=True,
                        )

            failed_sources: dict[int, dict[str, Any]] = {}
            if source_failures:
                source_failures.sort(key=lambda item: item[0])
                for index, failed_source, failure in source_failures:
                    source_name = (
                        failed_source.get("name") or failed_source.get("id") or "未知来源"
                    )
                    failed_sources[index] = {
                        **failed_source,
                        "status": "failed",
                    }
                    Organizer._append_reason(
                        aggregate,
                        "scan_errors",
                        f"来源「{source_name}」整理失败，请查看运行日志后重试",
                        limit=10,
                    )
                    logger.error(
                        "来源整理失败 task_id=%s source=%s type=%s",
                        task_id,
                        source_name,
                        type(failure).__name__,
                        exc_info=(type(failure), failure, failure.__traceback__),
                    )
                aggregate["source_failures"] = len(source_failures)

            source_results.extend(
                completed_sources.get(index) or failed_sources[index]
                for index in sorted(completed_sources.keys() | failed_sources.keys())
            )
            aggregate["organize_worker_budget"] = worker_budget
            aggregate["source_workers"] = source_worker_count
            aggregate["media_probe_worker_budget"] = probe_worker_budget
            aggregate["media_probe_workers_per_source"] = (
                source_probe_worker_budget
            )
            if source_failures and not completed_sources:
                _index, failed_source, failure = source_failures[0]
                current_source = (
                    failed_source.get("name") or failed_source.get("id") or ""
                )
                raise failure
            stopped = self._cancel_event.is_set()
            if not stopped and not download_request_ids and trigger_type in {'manual', 'telegram', 'agent'}:
                from app.modules.download_tracker import resume_relocated_staging

                resumed = resume_relocated_staging(
                    organizer.client, aggregate,
                    source_ids={source['id'] for source in sources},
                    nsfw_source_ids=rules.selected_nsfw_source_ids() if rules.nsfw_enabled else set(),
                )
                if resumed:
                    _publish_download_lifecycles(resumed)
                    updated_blocks = {item['file_id']: item for item in aggregate['protected_staging_dirs']}
                    for source in source_results:
                        for blocked in (source.get('stats') or {}).get('protected_staging_dirs', []):
                            blocked.update(updated_blocks[blocked['file_id']])
            aggregate["stopped"] = 1 if stopped else int(aggregate.get("stopped", 0) or 0)
            partial = resolve_group_status(aggregate) == GROUP_STATUS_PARTIAL
            pending_downloads: dict[int, int] = {}
            unresolved_downloads: dict[int, tuple[int, int, int]] = {}
            if not stopped:
                stats_by_root: dict[str, dict[str, int]] = {}
                for item in source_results:
                    source_stats = item.get("stats") or {}
                    root_stats = stats_by_root.setdefault(str(item.get("id") or ""), {})
                    for key in ("need_confirm", "unresolved_skipped", "moved"):
                        root_stats[key] = root_stats.get(key, 0) + max(0, int(source_stats.get(key) or 0))
                for request_id in download_request_ids or []:
                    source_stats = stats_by_root.get(request_sources.get(request_id, ""), {})
                    unresolved = max(0, (source_stats.get("unresolved_skipped") or 0))
                    pending_count = max(0, (source_stats.get("need_confirm") or 0))
                    if unresolved:
                        unresolved_downloads[request_id] = (
                            unresolved, max(0, (source_stats.get("moved") or 0)), pending_count,
                        )
                    elif not partial and pending_count:
                        pending_downloads[request_id] = pending_count
            notification_sent = False
            if source_results or stopped:
                # 通知 outbox 用任务 ID 作为幂等键，重试不会重复发送汇总。
                aggregate["task_id"] = task_id
                if download_request_ids:
                    aggregate["download_request_ids"] = list(download_request_ids)
                Organizer.trigger_post_actions(
                    aggregate,
                    rules,
                    source_name=f"{len(source_results)} 个源目录",
                    chat_id=chat_id,
                    download_request_ids=download_request_ids,
                    notify_result=False,
                )
                if download_request_ids:
                    # 下载来源复用同一条下载入库事务消息；这里只额外发送
                    # 必须由用户操作的候选卡。
                    lifecycle_sent = _publish_download_lifecycles(
                        list(download_request_ids), stats=aggregate,
                    )
                    confirmations_sent = Organizer.notify_task_confirmations(
                        aggregate,
                        rules,
                        source_name=f"{len(source_results)} 个源目录",
                        chat_id=chat_id,
                    )
                    notification_sent = (lifecycle_sent and confirmations_sent)
                else:
                    notification_sent = Organizer.notify_task_results(
                        {**aggregate, "organize_run_id": run_id},
                        rules,
                        source_name=f"{len(source_results)} 个源目录",
                        chat_id=chat_id,
                    )
            status = "stopped" if stopped else ("partial" if partial else "completed")
            message = (
                "整理任务已停止" if stopped
                else ("整理任务部分完成" if partial else "整理任务已完成")
            )
            blocked_reason = ""
            if not stopped and aggregate.get("protected_staging_dirs"):
                blocked = aggregate["protected_staging_dirs"]
                blocked_reason = "；".join(item["reason"] for item in blocked[:3])
                message = f"整理任务部分完成，{len(blocked)} 个受保护下载目录未扫描：{blocked[0]['path']}"
                if aggregate.get('resumed_download_ids'):
                    message += f"；已恢复 {len(aggregate['resumed_download_ids'])} 个下载整理任务，等待后台落稳核验"
            cleanup: dict = {}
            if status == "completed":
                cleanup = self._cleanup_download_staging(
                    organizer.client, download_request_ids or [], sources, rules=rules,
                    source_stats={item["id"]: item["stats"] for item in source_results},
                )
                if isinstance(cleanup, dict):
                    aggregate["empty_dirs_cleaned"] = int(aggregate.get("empty_dirs_cleaned") or 0) + int(cleanup.get("cleaned") or 0)
                    for reason in cleanup.get("reasons", []):
                        Organizer._append_reason(aggregate, "empty_dir_cleanup_reasons", reason, limit=8)
                    aggregate["download_staging_cleanup"] = {key: value for key, value in cleanup.items() if not key.startswith("_")}
                    cleanup_failures = sum(int(cleanup.get(key) or 0) for key in ("scan_failures", "delete_failures", "unsupported", "unavailable"))
                    if cleanup_failures:
                        aggregate["empty_dir_cleanup_failed"] = int(aggregate.get("empty_dir_cleanup_failed") or 0) + cleanup_failures
                        status, message = "partial", "整理已结束，下载目录清理仍需核验"
            staging_error = ""
            resettle = False
            if (status == "completed" and source_guard is not None
                    and source_guard.source.directory_id not in cleanup.get("_cleaned_roots", ())):
                # 同一 Writer 内复核实际余量。整源枚举之后出现的新组不在本次计划里。
                try:
                    if source_guard.has_unsettled_files():
                        resettle = not (pending_downloads or unresolved_downloads or cleanup.get("_blocked"))
                        staging_error = (
                            "下载目录出现新增或变化的文件，后台重新核验落稳后继续" if resettle
                            else "下载目录出现新增或变化的文件，请核对剩余文件和整理日志"
                        )
                except OrganizeScanUnsafeError:
                    staging_error = "无法核实下载目录剩余文件，请核对整理日志和云盘目录"
                if self._cancel_event.is_set():
                    stopped = True
                    aggregate["stopped"] = 1
                    status, message = "stopped", "整理任务已停止"
                elif staging_error:
                    source_results[0]["status"] = "partial"
                    status, message, blocked_reason = "partial", f"整理任务部分完成，{staging_error}", staging_error
            # 任务汇总可以是 partial，但单个下载仍按自己的来源结果收尾。
            request_base_status = status
            # 变更已结算：联动拒绝只能补同步，不能反向标记移动失败或重跑下载整理。
            if not stopped and (handoff_error := organize_strm_error(aggregate)):
                status = "partial"
                if not staging_error:
                    message = "云端整理已结束，STRM 联动未受理；无需重复整理"
                blocked_reason = "；".join(filter(None, (blocked_reason, handoff_error)))
            if not stopped and not staging_error and int(aggregate.get("unresolved_skipped") or 0):
                status, message = "partial", "部分媒体未匹配到元数据，请核对整理日志"
            structured_result = build_organize_result(
                aggregate,
                status=status,
                source_results=source_results,
                notification_sent=notification_sent,
                task_id=task_id,
                error=blocked_reason,
            )
            if delivery_route:
                structured_result["delivery_route"] = dict(delivery_route)
            strm_result = aggregate.get("strm")
            if not isinstance(strm_result, dict):
                strm_result = {}
            request_updates = {}
            for request_id in download_request_ids or []:
                fields: dict[str, Any] = {
                    "_strm_generation": request_generations.get(request_id, 0),
                    "organize_status": "requires_manual" if request_id in pending_downloads else request_base_status,
                    "organize_error": (f"仍有 {pending_downloads[request_id]} 项媒体等待人工确认"
                                       if request_id in pending_downloads else ""),
                    "organize_finished_at": None if request_id in pending_downloads else db.now(),
                }
                if stopped:
                    # 停止不代表回滚；可能已有部分文件移动，禁止跟踪器自动重跑。
                    fields.update({
                        "organize_started": -1,
                        "organize_error": (
                            "整理任务已停止，可能已有部分文件完成移动；"
                            "请先核对整理日志，勿直接重复执行"
                        ),
                    })
                elif resettle:
                    fields.update(
                        organize_status="settling", organize_started=0, organize_error=staging_error,
                        organize_finished_at=None, organize_next_retry_at=None,
                        gy_expected_file_count=0, gy_settle_snapshot="", gy_settle_stable_count=0,
                        gy_settle_observed_file_count=0, gy_settle_attempts=0,
                    )
                elif staging_error:
                    fields.update(organize_status="partial", organize_started=-1,
                                  organize_error=staging_error, organize_finished_at=db.now())
                elif request_id in unresolved_downloads:
                    unresolved, moved, pending_count = unresolved_downloads[request_id]
                    fields.update({
                        "organize_status": "partial" if moved or pending_count or request_base_status == "partial" else "failed",
                        "organize_started": -1,
                        "organize_error": (
                            f"仍有 {unresolved} 项媒体未匹配到元数据，未完成入库；"
                            "请核对整理日志后修正匹配，勿直接重复下载"
                        ),
                    })
                elif partial:
                    # partial 可能已经移动了部分文件，既不能静默完成，也不能
                    # 由 tracker 自动重跑；转入待处理供用户核验具体失败项。
                    fields.update({
                        "organize_started": -1,
                        "organize_error": (
                            "整理任务部分完成，可能仍有文件未入库；"
                            "请核对整理日志后人工处理"
                        ),
                    })
                elif request_base_status == "partial" and request_id not in pending_downloads:
                    fields.update(organize_started=-1, organize_error="媒体整理已结束，请核验本次任务的下载目录清理记录")
                # 显式跳过由整理结算，已接管的请求由 STRM 调度器回写。
                if not strm_result.get("ok") or strm_result.get("skipped"):
                    if stopped:
                        strm_status = "skipped"
                        strm_error = "整理任务已停止，未执行后续 STRM 同步"
                    elif strm_result.get("skipped"):
                        strm_status = "skipped"
                        strm_error = str(strm_result.get("error") or strm_result.get("reason") or "")
                    elif strm_result:
                        strm_status = "failed"
                        strm_error = str(strm_result.get("error") or "STRM 联动失败")
                    else:
                        strm_status = "skipped"
                        strm_error = (
                            "整理未产生需要同步的媒体变更"
                            if not int(aggregate.get("moved", 0) or 0)
                            else "未启用或未配置整理联动 STRM"
                        )
                    fields.update({
                        "strm_status": strm_status, "strm_error": strm_error[:500],
                        "strm_finished_at": db.now(),
                    })
                request_updates[str(request_id)] = fields
            structured_result["message"] = message
            structured_result["stats"] = aggregate
            structured_result["request_settlement"] = {
                "status": status, "error": blocked_reason, "message": message,
                "requests": request_updates,
            }
            self._settle_task_result(run_id, structured_result)
        except _DownloadSourceNotSettled as exc:
            assert settled_download_source is not None
            request_id = settled_download_source.request_id
            row = download_requests_repo.get_download_request(request_id)
            attempts = int(row["gy_settle_attempts"] or 0) + 1 if row else 1
            exhausted = attempts > STAGING_SETTLE_MAX_ATTEMPTS
            message = str(exc)
            if exhausted:
                message = "云端文件长时间未落稳，请核对下载目录"
            fields = {
                "_strm_generation": int(row["strm_generation"] or 0) if row else 0,
                "organize_started": -1 if exhausted else 0,
                "organize_status": "failed" if exhausted else "settling",
                "organize_error": message,
                "organize_finished_at": db.now() if exhausted else None,
                "organize_next_retry_at": None if exhausted else (
                    datetime.now() + timedelta(seconds=staging_settle_delay(attempts))
                ).strftime("%Y-%m-%d %H:%M:%S"),
                "gy_settle_attempts": attempts,
                "gy_settle_snapshot": "",
                "gy_settle_stable_count": 0,
                "gy_settle_observed_file_count": 0,
                "strm_status": "skipped" if exhausted else "",
                "strm_error": message if exhausted else "",
                "strm_finished_at": db.now() if exhausted else None,
                "error": message if exhausted else "",
            }
            status = "failed" if exhausted else "stopped"
            result = build_organize_result(aggregate, status=status, source_results=source_results,
                                           task_id=task_id, error=message)
            result.update(stats=aggregate, message=message)
            result["request_settlement"] = {
                "status": status, "error": message, "message": message,
                "requests": {str(request_id): fields},
            }
            self._settle_task_result(run_id, result)
        except Exception as exc:
            logger.exception(
                "整理后台任务失败 task_id=%s source=%s type=%s",
                task_id,
                current_source or "-",
                type(exc).__name__,
            )
            public_error = "整理任务失败，且可能已有部分文件完成移动；请先查看整理日志，勿直接重复执行"
            request_updates = {}
            for request_id in download_request_ids or []:
                request_updates[str(request_id)] = {
                    "_strm_generation": request_generations.get(request_id, 0),
                    "organize_started": -1, "organize_status": "failed",
                    "organize_error": public_error, "organize_finished_at": db.now(),
                    "strm_status": "skipped", "strm_error": "整理失败，未执行 STRM 同步",
                    "strm_finished_at": db.now(),
                }
            notification_sent = False
            if download_request_ids:
                notification_sent = _publish_download_lifecycles(
                    list(download_request_ids), stats=aggregate,
                )
            else:
                try:
                    from app.modules.telegram_organize_lifecycle import (
                        publish_organize_lifecycle,
                    )

                    failed_stats = dict(aggregate)
                    failed_stats["failed"] = max(
                        1, int(failed_stats.get("failed", 0) or 0)
                    )
                    failed_stats["task_id"] = task_id
                    notification_sent = bool(publish_organize_lifecycle(
                        task_id,
                        failed_stats,
                        source_name=current_source or f"{len(source_results)} 个源目录",
                        chat_id=chat_id,
                        topic_enabled=rules.notify_enabled,
                        strm_status="未执行",
                        media_refresh="未触发",
                    ))
                except Exception as notify_exc:
                    logger.error(
                        "发送整理失败通知失败 task_id=%s type=%s",
                        task_id,
                        type(notify_exc).__name__,
                    )
            persistence_error = f"{type(exc).__name__}: {str(exc)[:500]}"
            structured_result = build_organize_result(
                aggregate,
                status="failed",
                source_results=source_results,
                notification_sent=notification_sent,
                task_id=task_id,
                current_source=current_source,
                error=public_error,
            )
            if delivery_route:
                structured_result["delivery_route"] = dict(delivery_route)
            structured_result.update(message="整理任务失败", stats=aggregate, persistence_error=persistence_error)
            structured_result["request_settlement"] = {
                "status": "failed", "error": public_error, "message": "整理任务失败",
                "requests": request_updates,
            }
            self._settle_task_result(run_id, structured_result)
        finally:
            close = getattr(organizer, "close", None)
            if callable(close):
                close()
            if owns_client:
                close_guangya_client(client)
            with self._state_lock:
                if (
                    str(self._task.get("id") or "") == task_id
                    and self._task.get("status") in {"completed", "partial", "failed", "stopped"}
                ):
                    self._remember_task_locked(self._task)
                if self._worker is threading.current_thread():
                    self._worker = None
            self._lock.release()
            self._operation_queue_wakeup.set()
            self._wake_download_tracker()

    @staticmethod
    def _wake_download_tracker() -> None:
        try:
            from app.modules.download_tracker import get_download_tracker
            get_download_tracker().reload()
        except Exception:
            logger.debug("整理锁释放后唤醒下载跟踪器失败", exc_info=True)

    @staticmethod
    def _cleanup_download_staging(
        client: GuangYaClient | PreviewSnapshotGuangYaClient | None, request_ids: list[int], sources: list[dict[str, str]],
        *, rules: OrganizeRules | None = None,
        expected_identities: dict[int, dict] | None = None,
        allow_running: bool = True,
        source_stats: dict[str, dict] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict:
        current_rules = rules or OrganizeRules.from_config()
        protected, error = _protected_organize_root_ids(current_rules)
        if error:
            result = cleanup_report()
            result["scan_failures"] = 1
            result["reasons"] = [error]
            return result
        # 永久来源/目标不可解保护；只有明确传入请求的隔离根交给共享服务核验。
        staging_ids = set(download_requests_repo.list_protected_guangya_staging_ids())
        protected -= staging_ids
        configured, config_error = normalize_organize_sources(config.get("GY_ORGANIZE_SOURCE_DIRS", ""))
        if config_error:
            raise ValueError(config_error)
        protected.update(item["id"] for item in configured)
        protected.update({"0", (current_rules.target_dir_id or "0")})
        combined = cleanup_report()
        for source_id in dict.fromkeys(item["id"] for item in sources):
            stats = (source_stats or {}).get(source_id, {})
            if any(stats.get(key) for key in _SOURCE_ROOT_CLEANUP_UNSAFE_STATS):
                combined["protected"] += 1
                combined["reasons"].append("来源整理存在失败或扫描异常，已保留下载隔离目录")
                continue
            recycled = stats.get("duplicate_recycled")
            report = cleanup_download_staging(
                client, request_ids, source_ids={source_id}, protected_ids=protected,
                enabled=current_rules.clean_empty or (type(recycled) is int and recycled > 0),
                allow_running=allow_running, expected_identities=expected_identities,
                cancel_check=cancel_check,
            )
            merge_cleanup_report(combined, report)
        return combined


_manager = OrganizeTaskManager()


def get_organize_manager() -> OrganizeTaskManager:
    return _manager


def get_organize_operation_status(operation_ref: str, *, owner: str) -> dict[str, Any]:
    """按公开 GY 编号读取当前 owner 的安全回执；未找到时不回退到整体概览。"""
    from app.modules.organize_results import project_organize_status

    if not isinstance(owner, str) or not owner.strip():
        raise ValueError("查询光鸭操作状态必须提供 owner")
    if not isinstance(operation_ref, str):
        raise ValueError("operation_ref 不是有效的光鸭操作编号")
    reference = operation_ref.strip().upper()
    organize_operation_job_id_from_public_ref(reference)
    manager = get_organize_manager()
    raw = manager.task_result(reference, owner=owner.strip())
    if raw is None:
        return {
            "ok": False,
            "status": "empty",
            "summary": "没有找到这个光鸭操作编号",
            "data": {"operation_ref": reference, "found": False},
            "suggestions": ["请核对操作编号，或直接查看当前光鸭整理状态。"],
        }
    result = project_organize_status(raw, overview=manager.status(), operation_ref=reference)
    result["data"]["found"] = True
    return result
