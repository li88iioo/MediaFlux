"""统一下载任务状态跟踪与光鸭自动入库联动。"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.clients.guangya import (
    GuangYaClient,
    GuangYaFile,
    close_guangya_client,
    file_info_or_none,
    guangya_offline_task_state,
    is_guangya_read_retryable,
)
from app.clients.qbittorrent import (
    QBittorrentClient,
    TorrentTask,
    close_qbittorrent_client,
    is_qb_torrent_complete,
)
from app.config import get
from app.defaults import (
    DEFAULT_DOWNLOAD_TORRENT_RETENTION_DAYS,
    MAX_DOWNLOAD_TORRENT_RETENTION_DAYS,
)
from app.logger import get_logger, log_throttled
from app.modules.local_media_models import (
    linked_local_media_task_id,
    qb_submission_identity,
    qb_torrent_identity,
    qb_tracking_identities,
)
from app.modules.local_path_mapping import PathMappingError, normalize_qb_path, path_uses_casefold
from app.modules.download_staging_cleanup import require_disposable_staging
from app.modules.download_staging_snapshot import (
    STAGING_SETTLE_MAX_ATTEMPTS,
    SettledDownloadSource,
    read_staging_snapshot,
    staging_settle_delay,
)
from app.modules.offline import DEFAULT_TARGET_DIR_NAME
from app.modules.naming import sanitize_name
from app.modules.organize import OrganizeRules
from app.modules.organize_tasks import get_organize_manager
from app.repositories.download_requests import (
    apply_download_tracker_update,
    download_display_title,
    usable_download_title,
)
from app.database import row_value

logger = get_logger(__name__)

_QB_FAILURE_REASONS = {
    "error": "原 qB 下载任务处于错误状态",
    "missingfiles": "原 qB 下载任务的文件缺失",
}
_ORGANIZE_RETRY_DELAYS = (30, 60, 120, 300)
_RENAME_PENDING = "rename:v1:"
_MOVE_PENDING = "move:v1:"
_MOVE_RECYCLE_TRIGGER = "download_staging_finalize"
_TRACKER_CURSOR_KEY = "download_tracker.active_cursor_id"
_DEFAULT_MISSING_GRACE_SECONDS = 900
_MAX_LOCAL_IMPORT_PROBE_ATTEMPTS = 8
_NOTIFICATION_LEASE_SECONDS = 300
_TORRENT_DATA_CLEANUP_INTERVAL_SECONDS = 3600
_TORRENT_DATA_CLEANUP_BATCH_SIZE = 500
_STALE_SUBMISSION_MINUTES = 15


def resume_relocated_staging(client, stats: dict, *, source_ids: set[str], nsfw_source_ids: set[str] | frozenset[str]) -> list[int]:
    """手动整源扫描的续接点；只入既有下载跟踪队列，不绕过落稳或执行整理。"""
    from app.repositories.download_staging import (
        list_staging_cleanup_requests,
        requeue_relocated_staging,
    )

    resumed = []
    parent_entries: dict[str, list] = {}
    for blocked in stats.get('protected_staging_dirs') or []:
        source_id, staging_id = str(blocked['source_dir_id']), str(blocked['file_id'])
        if source_id not in source_ids:
            continue
        try:
            owners = list_staging_cleanup_requests(source_id=staging_id)
            if len(owners) != 1:
                continue
            row = owners[0]
            if (row['gy_status'] != 'completed' or row['organize_status'] != 'requires_manual'
                    or row['gy_staging_parent_dir'] == source_id):
                continue
            info = client.file_info(staging_id)
            if (info is None or not info.is_dir or str(info.file_id) != staging_id
                    or str(info.parent_id) != source_id or str(info.name) != row['gy_staging_name']):
                continue
            if source_id not in parent_entries:
                parent_entries[source_id] = client.list_dir(source_id)
            members = [entry for entry in parent_entries[source_id] if str(entry.file_id) == staging_id]
            if (len(members) != 1 or not members[0].is_dir or str(members[0].name) != row['gy_staging_name']
                    or str(members[0].parent_id) != source_id):
                continue
            if not requeue_relocated_staging(row, parent_id=source_id, nsfw=source_id in nsfw_source_ids):
                continue
            resumed.append(int(row['id']))
            old_reason = blocked['reason']
            blocked['reason'] = f"目录「{blocked['path']}」已恢复下载请求 #{row['id']} 的整理，后台重新核验落稳后继续；尚未入库"
            blocked['request_id'] = int(row['id'])
            stats['skip_reasons'] = [blocked['reason'] if reason == old_reason else reason for reason in stats.get('skip_reasons', [])]
        except Exception as exc:
            logger.warning('移动下载目录续接未完成 source=%s staging=%s type=%s', source_id, staging_id, type(exc).__name__)
    stats['resumed_download_ids'] = resumed
    return resumed


class _QBTaskIndex:
    """一轮快照只建一次内容身份索引，名称不作为任务归属证据。"""

    def __init__(self, tasks: list, downloader_url: str = ""):
        self.downloader_url = downloader_url
        self.by_hash: dict[str, TorrentTask] = {}
        self.by_submission: dict[str, TorrentTask | None] = {}
        for task in tasks:
            self.by_hash.setdefault(str(getattr(task, "hash", "") or "").lower(), task)
            tag = getattr(task, "submission_tag", "")
            if isinstance(tag, str) and (binding := qb_submission_identity(tag, downloader_url)):
                self.by_submission[binding] = None if binding in self.by_submission else task


def _qb_content_matches_save_path(row, task: TorrentTask) -> bool:
    requested = str(row_value(row, "qb_save_path", "") or "").strip()
    if not requested:
        return True
    try:
        path = normalize_qb_path(requested)
        if not path:
            return False
        windows = path_uses_casefold(path)
        if windows:
            path = path.casefold()
        for value in (task.save_path, task.content_path):
            if not value:
                continue
            candidate = normalize_qb_path(value)
            if windows:
                candidate = candidate.casefold()
            if candidate != path and not candidate.startswith(path.rstrip("/") + "/"):
                return False
    except PathMappingError:
        return False
    return True


class _GYTaskIndex:
    def __init__(self, tasks: list[dict]):
        self.by_id: dict[str, dict] = {}
        self.unique_source: dict[str, dict | None] = {}
        self.unique_target: dict[str, dict | None] = {}
        for task in tasks:
            task_id = str(task.get("id") or "")
            self.by_id.setdefault(task_id, task)
            raw = task.get("raw") if isinstance(task.get("raw"), dict) else {}
            source = str(raw.get("url") or raw.get("sourceUrl") or "")
            target = str(task.get("target_dir") or "")
            for key, matches in ((source, self.unique_source), (target, self.unique_target)):
                if key:
                    matches[key] = None if key in matches else task

    def match(self, row) -> tuple[list[str], int, list[dict]]:
        """返回批次 ID、计划批次数（旧单任务为零）和已匹配的云端记录。"""
        task_ids = DownloadTracker._parse_gy_task_ids(row)
        expected_batches = max(len(task_ids), int(row_value(row, "gy_batch_count", 0) or 0))
        if task_ids or expected_batches > 1:
            return task_ids, expected_batches, [
                self.by_id[task_id] for task_id in task_ids if task_id in self.by_id
            ]
        task = DownloadTracker._match_gy(row, self)
        return [], 0, [task] if task else []


class DownloadTracker:
    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._stopping = False
        self._lifecycle_generation = 0
        self._last_torrent_data_cleanup_at = 0.0
        self._last_staging_reconcile_at = 0.0

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._stopping or (self._thread and self._thread.is_alive()):
                return
            generation = self._lifecycle_generation
        try:
            projected, released = media_subscriptions_repo.reconcile_startup_media_download_admissions()
            if projected or released:
                logger.info(
                    "启动恢复下载准入：投影 %s 条，释放 %s 条可重试记录",
                    projected,
                    released,
                )
        except Exception:
            # 恢复失败不阻断主服务；后续订阅巡检仍会继续按请求状态对账。
            logger.exception("启动恢复下载准入失败")
        with self._lifecycle_lock:
            if (
                self._stopping
                or generation != self._lifecycle_generation
                or (self._thread and self._thread.is_alive())
            ):
                return
            self._stop_event.clear()
            thread = threading.Thread(
                target=self._loop, name="download-tracker", daemon=True
            )
            self._thread = thread
            thread.start()
        logger.info("下载任务跟踪器已启动")

    def stop(self, timeout: float = 5.0) -> bool:
        with self._lifecycle_lock:
            self._stopping = True
            self._lifecycle_generation += 1
            self._stop_event.set()
            self._wake_event.set()
            thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, float(timeout)))
        stopped = not thread or not thread.is_alive()
        with self._lifecycle_lock:
            if self._thread is thread and stopped:
                self._thread = None
            self._stopping = False
        if not stopped:
            logger.warning("下载任务跟踪器未能在关闭超时内结束")
        return stopped

    def reload(self, *, reset_torrent_cleanup: bool = False) -> None:
        if reset_torrent_cleanup:
            with self._lifecycle_lock:
                self._last_torrent_data_cleanup_at = 0.0
        self._wake_event.set()

    def run_once(self) -> int:
        with self._run_lock:
            return self._run_once_locked()

    def _run_once_locked(self) -> int:
        self._run_staging_reconciliation_if_due()
        self._run_torrent_data_cleanup_if_due()
        try:
            recovered = download_requests_repo.recover_stale_submitting_download_requests(
                stale_minutes=_STALE_SUBMISSION_MINUTES,
            )
        except Exception as exc:
            log_throttled(
                logger,
                logging.WARNING,
                f"download-tracker-stale-submitting:{type(exc).__name__}",
                "恢复超时下载提交状态失败 type=%s",
                type(exc).__name__,
                interval_seconds=300.0,
            )
        else:
            if recovered:
                logger.warning("已将 %s 条超时下载提交转为人工核验", recovered)
        local_media_enabled = bool(local_media_repo.list_local_media_sources(owner="admin", enabled_only=True))
        try:
            cursor = max(0, int(db.kv_get(_TRACKER_CURSOR_KEY, "0") or 0))
        except (TypeError, ValueError):
            cursor = 0
        rows = download_requests_repo.list_active_download_requests(
            include_local_import=local_media_enabled, after_id=cursor, wrap=True,
        )
        if not rows:
            return 0
        qb_needed = any(
            str(row["qb_status"] or "") in {"submitted", "downloading", "completed", "outcome_unknown"}
            for row in rows
        )
        gy_needed = any(
            str(row["gy_status"] or "") in {"submitted", "downloading", "outcome_unknown"}
            for row in rows
        )
        qb_url = get("QB_URL", "").strip() if qb_needed else ""
        qb_available, qb_tasks = self._qb_tasks(qb_url) if qb_needed else (False, [])
        gy_available, gy_tasks = self._gy_tasks() if gy_needed else (False, [])
        qb_index = _QBTaskIndex(qb_tasks, qb_url)
        gy_index = _GYTaskIndex(gy_tasks)
        for row in rows:
            try:
                self._update_request(
                    row, qb_index, gy_index,
                    qb_available=qb_available, gy_available=gy_available,
                    local_import_enabled=local_media_enabled,
                )
            except Exception as exc:  # noqa: BLE001 - 单条故障不能饿死整批下载。
                # 不猜测失败/成功终态；保留原状态，由持久游标下一轮绕回重试。
                # KeyboardInterrupt 等进程中断仍向上传播，不提交整批游标。
                log_throttled(
                    logger, logging.ERROR,
                    f"download-tracker-request:{int(row['id'])}:{type(exc).__name__}",
                    "下载跟踪单条处理失败 request#%s type=%s",
                    int(row["id"]), type(exc).__name__,
                )
        db.kv_set(_TRACKER_CURSOR_KEY, str(int(rows[-1]["id"])))
        return len(rows)

    def _run_staging_reconciliation_if_due(self) -> int:
        current = time.monotonic()
        if self._last_staging_reconcile_at and current - self._last_staging_reconcile_at < 30:
            return 0
        self._last_staging_reconcile_at = current
        try:
            from app.modules.download_staging_reconcile import (
                schedule_staging_reconciliation,
            )
            return schedule_staging_reconciliation()
        except Exception as exc:  # noqa: BLE001 - 隔离维护故障，不阻断下载跟踪。
            log_throttled(
                logger, logging.WARNING, f'download-staging-reconcile:{type(exc).__name__}',
                '下载确认收尾维护暂不可用 type=%s', type(exc).__name__, interval_seconds=300.0,
            )
            return 0

    @staticmethod
    def _torrent_data_retention_days() -> int:
        raw = get(
            "DOWNLOAD_TORRENT_RETENTION_DAYS",
            str(DEFAULT_DOWNLOAD_TORRENT_RETENTION_DAYS),
        )
        try:
            days = int((raw or "").strip() or DEFAULT_DOWNLOAD_TORRENT_RETENTION_DAYS)
        except (TypeError, ValueError):
            return DEFAULT_DOWNLOAD_TORRENT_RETENTION_DAYS
        if days < 0 or days > MAX_DOWNLOAD_TORRENT_RETENTION_DAYS:
            return DEFAULT_DOWNLOAD_TORRENT_RETENTION_DAYS
        return days

    def _run_torrent_data_cleanup_if_due(self) -> int:
        current = time.monotonic()
        if (
            self._last_torrent_data_cleanup_at
            and current - self._last_torrent_data_cleanup_at
            < _TORRENT_DATA_CLEANUP_INTERVAL_SECONDS
        ):
            return 0
        retention_days = self._torrent_data_retention_days()
        if retention_days <= 0:
            self._last_torrent_data_cleanup_at = current
            return 0
        try:
            cleared = download_requests_repo.purge_expired_download_request_torrent_data(
                retention_days,
                limit=_TORRENT_DATA_CLEANUP_BATCH_SIZE,
            )
        except Exception as exc:
            self._last_torrent_data_cleanup_at = current
            log_throttled(
                logger,
                logging.WARNING,
                f"torrent-data-retention:{type(exc).__name__}",
                "原始种子保留期清理失败 type=%s",
                type(exc).__name__,
            )
            return 0
        # 满批时让下一轮继续处理积压；不足一批则按小时节流。
        self._last_torrent_data_cleanup_at = (
            0.0 if cleared >= _TORRENT_DATA_CLEANUP_BATCH_SIZE else current
        )
        if cleared:
            logger.info(
                "已清理 %s 条超过 %s 天的原始种子数据，下载请求与日志仍保留",
                cleared,
                retention_days,
            )
        return cleared

    @staticmethod
    def _missing_grace_seconds() -> int:
        try:
            return max(60, int(get("DOWNLOAD_TRACKER_MISSING_GRACE_SECONDS", str(_DEFAULT_MISSING_GRACE_SECONDS))))
        except (TypeError, ValueError):
            return _DEFAULT_MISSING_GRACE_SECONDS

    @classmethod
    def _record_missing_and_check_expiry(cls, row, field: str, updates: dict[str, Any]) -> bool:
        raw = str(row_value(row, field, "") or "").strip()
        if not raw:
            updates[field] = db.now()
            return False
        try:
            started = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return True
        return datetime.now() - started >= timedelta(seconds=cls._missing_grace_seconds())

    def _update_request(
        self, row, qb_tasks: list | _QBTaskIndex, gy_tasks: list[dict] | _GYTaskIndex, *,
        qb_available: bool = True, gy_available: bool = True, local_import_enabled: bool = True,
    ) -> None:
        qb_tasks = qb_tasks if isinstance(qb_tasks, _QBTaskIndex) else _QBTaskIndex(qb_tasks)
        gy_tasks = gy_tasks if isinstance(gy_tasks, _GYTaskIndex) else _GYTaskIndex(gy_tasks)
        updates: dict[str, Any] = {}
        qb_status = str(row["qb_status"] or "")
        gy_status = str(row["gy_status"] or "")

        matched_qb_task = None
        matched_gy_tasks = []
        qb_progress = gy_progress = None
        gy_log_task_id = None
        qb_error = None
        gy_error = ""
        local_import_pending = str(
            row_value(row, "local_import_status", "") or ""
        ) in {"", "pending"}
        tracking_completed_qb = qb_status == "completed" and local_import_pending
        if qb_available and (qb_status in {"submitted", "downloading", "outcome_unknown"} or tracking_completed_qb):
            matched_qb_task = self._match_qb(row, qb_tasks)
            bindings = qb_tracking_identities(matched_qb_task, qb_tasks.downloader_url)
            frozen = str(row_value(row, "qb_completion_identity", "") or "")
            awaiting_submission = frozen.startswith("submission:")
            if awaiting_submission and matched_qb_task is not None and not tracking_completed_qb:
                tagged_without_instance = frozen in bindings and not bindings.instance
                tags_unavailable = (not getattr(matched_qb_task, "tags_reported", False)
                                    and frozen.split(":", 2)[1] == bindings.endpoint.removeprefix("endpoint:")
                                    and (not is_qb_torrent_complete(matched_qb_task.state, matched_qb_task.progress)
                                         or _qb_content_matches_save_path(row, matched_qb_task)))
                if tagged_without_instance or tags_unavailable:
                    # 旧快照或元数据暂缺时等待下一轮；不凭哈希认领实例。
                    matched_qb_task = None
            if not tracking_completed_qb and matched_qb_task and frozen and frozen not in bindings:
                matched_qb_task = None
                qb_error = (
                    "当前 qB 种子缺少本次提交的归属标记或下载器已变化，已停止跟踪，请核对原任务"
                    if awaiting_submission else "qB 下载器、种子添加时间或内容路径已变化或缺失，已停止跟踪，请核对原任务"
                )
                updates.update(qb_status="manual_review", error=qb_error)
            elif task := matched_qb_task:
                qb_progress = max(0.0, min(float(task.progress or 0), 1.0))
                state = (task.state or "").strip().lower()
                complete = is_qb_torrent_complete(state, qb_progress)
                if not tracking_completed_qb and complete and not _qb_content_matches_save_path(row, task):
                    qb_error = "qB 种子的完成路径偏离本次投递目录，已停止跟踪，请核对原任务"
                    updates.update(qb_status="manual_review", error=qb_error)
                    matched_qb_task = None
                else:
                    updates.update(qb_task_id=task.hash, qb_task_missing_since=None)
                    if not tracking_completed_qb:
                        if bindings.strongest and bindings.strongest != frozen:
                            updates["qb_completion_identity"] = bindings.strongest
                        if state in _QB_FAILURE_REASONS:
                            updates["qb_status"] = "failed"
                        else:
                            updates["qb_status"] = (
                                "completed" if complete and (bindings.full or not awaiting_submission) else "downloading"
                            )
            elif not tracking_completed_qb:
                from app.modules.download_dispatcher import torrent_identity

                identity = str(row_value(row, "qb_task_id", "") or torrent_identity(row)).lower()
                if identity and not row_value(row, "qb_task_id", ""):
                    updates["qb_task_id"] = identity
                if not identity and not awaiting_submission:
                    qb_error = (
                        "qB 未返回可跟踪任务标识，且无法从原始资源恢复身份；"
                        "请在下载器中核对，勿直接重复提交"
                    )
                elif self._record_missing_and_check_expiry(row, "qb_task_missing_since", updates):
                    qb_error = "qB 后端任务长时间未找到，请核对下载器后人工处理"
                if qb_error:
                    updates["qb_status"] = "manual_review"
                    updates["error"] = qb_error

        if gy_available and gy_status in {"submitted", "downloading", "outcome_unknown"}:
            task_ids, expected_batches, matched = gy_tasks.match(row)
            expected_matches = max(1, expected_batches)
            if matched:
                gy_progress = sum(
                    max(0.0, min(float(task.get("progress") or 0), 1.0)) for task in matched
                ) / expected_matches
            gy_log_task_id = task_ids[0] if task_ids else None
            if expected_batches > len(task_ids):
                updates["gy_status"] = "manual_review"
                gy_error = (
                    "光鸭仅返回部分任务 ID，部分提交可能已经生效；"
                    "请核对云端任务，勿直接重复提交"
                )
            elif len(matched) == expected_matches:
                matched_gy_tasks = matched
                updates["gy_task_missing_since"] = None
                # 批次齐全才归并；混合终态保留准入，不能把部分成功当成可重投失败。
                states = {self._gy_task_state(task) for task in matched}
                if "downloading" in states:
                    state = "downloading"
                elif len(states) == 1:
                    state = states.pop()
                else:
                    state = "manual_review"
                updates["gy_status"] = state
                if expected_batches:
                    if state in {"failed", "manual_review"}:
                        gy_error = "光鸭下载存在失败或部分完成任务，已停止自动整理，请人工核验"
                else:
                    gy_error = {
                        "failed": "光鸭下载失败，请人工核验",
                        "manual_review": "光鸭下载仅部分完成，已停止自动整理，请人工核验",
                    }.get(state, "")
                    if matched_task_id := str(matched[0].get("id") or ""):
                        updates["gy_task_id"] = matched_task_id
                        if int(row_value(row, "gy_isolated", 0) or 0):
                            updates["gy_task_ids"] = json.dumps([matched_task_id], ensure_ascii=False)
                            updates["gy_batch_count"] = 1
            elif not expected_batches and gy_status == "outcome_unknown":
                updates["gy_status"] = "manual_review"
                gy_error = "光鸭提交结果未知且无法匹配云端任务；请人工核对后再决定是否重试"
            elif self._record_missing_and_check_expiry(row, "gy_task_missing_since", updates):
                updates["gy_status"] = "manual_review"
                gy_error = (
                    "光鸭后端任务长时间未找到，请核对云端任务后人工处理" if expected_batches
                    else "光鸭云端任务长时间无法匹配，可能已完成或提交失败；请核对云端文件后人工处理"
                )
            elif expected_batches and row_value(row, "gy_task_missing_since", ""):
                updates["gy_status"] = "downloading"
            errors = dict.fromkeys(
                str(task.get("error") or "").strip()
                for task in matched_gy_tasks
                if self._gy_task_state(task) in {"failed", "manual_review"}
            )
            gy_error = "；".join(error for error in errors if error) or gy_error
            if gy_error:
                updates["error"] = gy_error

        if not usable_download_title(download_display_title(row)):
            names = {str(task.get("name") or "").strip() for task in matched_gy_tasks}
            candidate = str(getattr(matched_qb_task, "name", "") or "").strip()
            if not usable_download_title(candidate) and len(names) == 1:
                candidate = names.pop()
            if usable_download_title(candidate):
                updates["display_title"] = candidate

        effective_qb = updates.get("qb_status", qb_status)
        effective_gy = updates.get("gy_status", gy_status)
        local_import_ready = False
        if effective_qb == "completed":
            local_import_ready = self._prepare_completed_qb_import(
                row, updates, matched_qb_task, qb_tasks.downloader_url,
                qb_available=qb_available, local_import_enabled=local_import_enabled,
                local_import_pending=local_import_pending,
            )
        statuses = {effective_qb, effective_gy} - {""}
        # successor 只接管用户明确重提的后端；旧请求仍需跟踪另一个活动后端，
        # 但不得再把审计根状态从 resubmitted 改回 downloading/completed。
        root_status = str(row_value(row, "status", "") or "")
        if root_status != "resubmitted":
            if updates.get("gy_status") == "completed" and statuses == {"completed"}:
                updates["error"] = ""
            if "manual_review" in statuses:
                updates["status"] = "manual_review"
            elif "submitting" in statuses:
                updates["status"] = "submitting"
            elif statuses and statuses <= {"completed", "failed", "cancelled", "resubmitted"}:
                updates["status"] = (
                    "completed" if "completed" in statuses else "failed" if "failed" in statuses else "cancelled"
                )
            elif statuses & {"downloading", "completed", "outcome_unknown"}:
                updates["status"] = "downloading"
        next_root_status = str(updates.get("status") or "")
        if next_root_status in {"completed", "failed", "cancelled", "manual_review"}:
            previous_end = None
            if next_root_status == root_status:
                # 与种子保留期共用旧记录的完成时间回退顺序。
                previous_end = (
                    row_value(row, "completed_at")
                    or row_value(row, "updated_at")
                    or row_value(row, "created_at")
                )
            updates["completed_at"] = previous_end or db.now()
        notification_states = {"completed", "failed", "manual_review"}
        # 一端先待核对时，整单状态不会随另一端完成而变化，原回执仍需更新。
        if next_root_status in notification_states and (
            root_status not in notification_states
            or (effective_qb != qb_status and effective_qb in notification_states)
            or (effective_gy != gy_status and effective_gy in notification_states)
        ):
            notification_payload = {
                "title": updates.get("display_title") or download_display_title(row),
                "event_status": next_root_status,
                "qb_status": str(effective_qb or ""),
                "gy_status": str(effective_gy or ""),
                "chat_id": str(row_value(row, "chat_id", "") or ""),
                "error": str(updates.get("error", row_value(row, "error", "")) or ""),
            }
            updates.update(download_requests_repo._download_notification_refresh_fields(next_root_status, db.now()))
            updates["notification_payload_json"] = json.dumps(
                notification_payload, ensure_ascii=False, separators=(",", ":"),
            )
        logs: dict[str, tuple[float | None, str | None, str | None]] = {}
        if "qb_status" in updates:
            logs["qb"] = (qb_progress, None, qb_error)
        if "gy_status" in updates or gy_progress is not None:
            logs["guangya"] = (gy_progress, gy_log_task_id, gy_error)
        persisted = self._persist_request_update(row, backend_logs=logs, **updates)
        if persisted is None:
            return
        # 日志和请求已经一起提交，整理与通知只消费本轮成功持久化的状态。
        row = persisted
        effective_qb = str(row["qb_status"] or "")
        effective_gy = str(row["gy_status"] or "")
        if effective_qb == "completed" and local_import_ready:
            self._start_local_import(row, matched_qb_task, qb_url=qb_tasks.downloader_url)
        if (
            effective_gy == "completed"
            and not int(row["organize_started"] or 0)
            and self._organize_retry_due(row)
        ):
            if self._finalize_receipt(row):
                self._finalize_staging_without_organize(row)
            elif self._staging_ready_for_organize(row):
                self._start_organize(row)
        self._notify_completion(row, effective_qb, effective_gy, {})

    def _persist_request_update(self, row, **updates):
        import_failed = (
            updates.get("local_import_status") == "failed"
            and row_value(row, "local_import_status") != "failed"
        )
        refresh = (
            (import_failed or updates.get("organize_status") == "skipped")
            and "notification_delivery_status" not in updates
            and row_value(row, "notification_delivery_status") in {"pending", "retry_wait", "sending", "sent"}
        )
        if refresh:
            # 与后处理结果一起撤销旧通知租约，沿用原卡的事件归属。
            event = "failed" if import_failed else row_value(row, "notification_event_status") or "completed"
            updates.update(download_requests_repo._download_notification_refresh_fields(event, db.now()))
        persisted = apply_download_tracker_update(row, **updates)
        if persisted is not None and refresh:
            self.reload()
        return persisted

    @staticmethod
    def _prepare_completed_qb_import(
        row, updates: dict[str, Any], task: TorrentTask | None, qb_url: str, *,
        qb_available: bool, local_import_enabled: bool, local_import_pending: bool,
    ) -> bool:
        observed_identity = qb_torrent_identity(task, qb_url) if task is not None and qb_url else ""
        frozen_identity = updates.get("qb_completion_identity") or row_value(row, "qb_completion_identity", "")
        if updates.get("qb_status") == "completed" and task is not None:
            # 身份由跟踪阶段校验并固定。完成和重试时不从当前同哈希任务重新认领。
            updates["qb_content_path"] = (task.content_path or "").strip()
        if not local_import_pending:
            return False
        if linked_local_media_task_id(row_value(row, "local_import_target")) is not None:
            return True
        if not qb_available:
            return False
        if task is not None and observed_identity and observed_identity == frozen_identity:
            reason = _QB_FAILURE_REASONS.get((task.state or "").strip().casefold())
            if reason is None:
                return is_qb_torrent_complete(task.state, task.progress)
        elif not frozen_identity:
            reason = "完成记录缺少原 qB 下载任务的身份"
        elif task is None:
            reason = "下载器中已查不到原 qB 下载任务"
        else:
            reason = "无法确认当前种子仍是原 qB 下载任务（下载器、添加时间或路径已变化或缺失）"
        if local_import_enabled:
            timestamp = db.now()
            updates.update(
                local_import_status="failed",
                local_import_error=f"{reason}；可在本地整理中逐项预览确认",
                local_import_started_at=row_value(row, "local_import_started_at") or timestamp,
                local_import_completed_at=timestamp,
            )
        return False

    def _start_local_import(self, row, task: TorrentTask | None, *, qb_url: str = "") -> None:
        # 新来源配置优先走持久化调度器；此处只上报完成事件，不执行文件写入。
        from app.modules.local_media_scheduler import (
            LocalMediaProbeRetryable,
            LocalMediaSourceMappingRequired,
            LocalMediaSourceMigrationRequired,
            get_local_media_scheduler,
        )

        scheduler = get_local_media_scheduler()
        linked_task_id = linked_local_media_task_id(row_value(row, "local_import_target"))
        if linked_task_id is not None:
            linked_task = local_media_repo.get_local_media_task(linked_task_id, owner="admin")
            if linked_task is None:
                self._record_local_import_configuration_failure(
                    row, task, RuntimeError("已关联的本地整理任务不存在")
                )
                return
            frozen_identity = str(row_value(row, "qb_completion_identity", "") or "")
            if frozen_identity and linked_task.qb_identity != frozen_identity:
                self._record_local_import_configuration_failure(
                    row, task, RuntimeError("已关联的本地整理任务与原 qB 种子实例不一致")
                )
                return
            with db.get_conn() as conn:
                local_media_repo.reconcile_local_media_downloads(conn, task_id=linked_task_id)
            if str(linked_task.status) not in {"completed", "failed", "requires_manual"}:
                scheduler.reload()
            return

        if task is None:
            return
        try:
            local_task_id = scheduler.enqueue_completed_torrent(
                task, wake=False, request_id=int(row["id"]), qb_url=qb_url,
            )
        except (
            LocalMediaSourceMappingRequired,
            LocalMediaSourceMigrationRequired,
        ) as exc:
            self._record_local_import_configuration_failure(row, task, exc)
            return
        except LocalMediaProbeRetryable as exc:
            self._record_local_import_probe_retry(row, task, exc)
            return
        except local_media_repo.LocalMediaQBPathBusy:
            message = "路径范围已有本地整理任务，等待其结束后自动继续"
            if row["local_import_status"] != "pending" or row["local_import_error"] != message:
                apply_download_tracker_update(row, local_import_status="pending", local_import_error=message)
            return
        except (LookupError, ValueError) as exc:
            # 原子绑定可能因请求已进入终态、来源被删除或历史路径冲突而拒绝。
            # 条件更新会保护并发终态；仍处于 pending 时则给出可见失败。
            self._record_local_import_configuration_failure(row, task, exc)
            return
        if local_task_id is not None:
            scheduler.reload()
            linked_task = local_media_repo.get_local_media_task(local_task_id, owner="admin")
            if linked_task is None:
                self._record_local_import_configuration_failure(
                    row, task, RuntimeError("新建的本地整理任务不存在")
                )
                return
            return
        content_path = str(getattr(task, "content_path", "") or "")
        if apply_download_tracker_update(
            row, qb_content_path=content_path, local_import_status="skipped",
            local_import_error="未命中可整理的本地媒体内容", local_import_completed_at=db.now(),
        ) is not None:
            logger.info(
                "qB 完成任务未命中可整理的本地媒体内容 request=%s path=%s",
                int(row["id"]), content_path,
            )

    def _record_local_import_configuration_failure(self, row, task, error: Exception) -> None:
        request_id = int(row["id"])
        message = str(error or "本地媒体来源配置无效")[:1000]
        content_path = str(getattr(task, "content_path", "") or row_value(row, "qb_content_path") or "")
        timestamp = db.now()
        updated = self._persist_request_update(
            row, qb_content_path=content_path, local_import_status="failed", local_import_error=message,
            local_import_started_at=row_value(row, "local_import_started_at") or timestamp,
            local_import_completed_at=timestamp,
        )
        if updated is not None:
            logger.warning(
                "qB 本地媒体来源配置异常 request=%s path=%s error=%s",
                request_id, content_path, message,
            )

    def _record_local_import_probe_retry(self, row, task: TorrentTask, error: Exception) -> None:
        request_id = int(row["id"])
        attempts = int(row_value(row, "local_import_attempts", 0) or 0) + 1
        exhausted = attempts >= _MAX_LOCAL_IMPORT_PROBE_ATTEMPTS
        timestamp = db.now()
        message = str(error or "本地媒体路径暂时不可读")[:1000]
        updated = self._persist_request_update(
            row,
            qb_content_path=task.content_path or "",
            local_import_status="failed" if exhausted else "pending",
            local_import_attempts=attempts,
            local_import_error=message,
            local_import_started_at=row_value(row, "local_import_started_at", "") or timestamp,
            local_import_completed_at=timestamp if exhausted else None,
        )
        if updated is None:
            return
        if exhausted:
            logger.error(
                "qB 本地媒体路径连续 %s 次不可读，停止自动重试 request=%s error=%s",
                attempts, request_id, message,
            )
        else:
            logger.warning(
                "qB 本地媒体路径暂时不可读，保留 pending 等待重试 request=%s attempt=%s/%s error=%s",
                request_id, attempts, _MAX_LOCAL_IMPORT_PROBE_ATTEMPTS, message,
            )

    def _staging_ready_for_organize(self, row) -> bool:
        """等待隔离目录中的异步云端写入落稳，避免只整理首批可见文件。"""
        if not int(row_value(row, "gy_isolated", 0) or 0):
            return True
        request_id = int(row["id"])
        staging_id = str(row_value(row, "gy_target_dir", "") or "")
        if not staging_id:
            self._fail_settle(row, "下载隔离目录缺失，无法确认文件是否落稳")
            return False
        client = None
        try:
            client = GuangYaClient()
            if not client.logged_in:
                raise RuntimeError("光鸭未登录")
            info = client.file_info(staging_id)
            expected_parent = str(row_value(row, "gy_staging_parent_dir", "") or "")
            expected_name = str(row_value(row, "gy_staging_name", "") or "")
            if (
                info is None or not info.is_dir or info.file_id != staging_id
                or (expected_parent and (info.parent_id or "") != expected_parent)
                or (expected_name and (info.name or "") != expected_name)
            ):
                self._fail_settle(row, "下载隔离目录身份已变化，已停止自动整理")
                return False
            count, snapshot, _members = read_staging_snapshot(client, staging_id)
        except Exception as exc:
            self._schedule_settle(row, observed=0, snapshot="", error=f"读取隔离目录失败: {type(exc).__name__}")
            return False
        finally:
            close_guangya_client(client)

        expected = max(0, int(row_value(row, "gy_expected_file_count", 0) or 0))
        previous = str(row_value(row, "gy_settle_snapshot", "") or "")
        stable_count = int(row_value(row, "gy_settle_stable_count", 0) or 0)
        stable_count = stable_count + 1 if snapshot and snapshot == previous else (1 if snapshot else 0)
        # 仅“数量达到预期”仍不足以证明云端写入完成：光鸭可能先暴露目录项，
        # 随后继续更新大小/etag。统一要求两次快照一致，避免整理到半写入文件。
        ready = bool(count and stable_count >= 2 and (expected <= 0 or count >= expected))
        if ready:
            if apply_download_tracker_update(
                row, gy_settle_observed_file_count=count, gy_settle_snapshot=snapshot,
                gy_settle_stable_count=stable_count, organize_status="queued",
                organize_next_retry_at=None, organize_error="", error="",
            ) is None:
                return False
            logger.info(
                "光鸭下载目录已落稳 request=%s observed=%s expected=%s stable=%s",
                request_id, count, expected or "unknown", stable_count,
            )
            return True

        detail = (
            f"等待云端文件落稳：已发现 {count}/{expected} 个文件"
            if expected > 0 else f"等待云端目录稳定：当前 {count} 个文件，连续稳定 {stable_count}/2 次"
        )
        self._schedule_settle(row, observed=count, snapshot=snapshot, error=detail, stable_count=stable_count)
        return False

    def _schedule_settle(
        self, row, *, observed: int, snapshot: str, error: str, stable_count: int = 0,
    ) -> None:
        request_id = int(row["id"])
        attempts = int(row_value(row, "gy_settle_attempts", 0) or 0) + 1
        if attempts > STAGING_SETTLE_MAX_ATTEMPTS:
            self._fail_settle(row, f"云端文件长时间未落稳；{error}")
            return
        delay = staging_settle_delay(attempts)
        next_retry = (datetime.now() + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%S")
        first_notice = str(row_value(row, "organize_status", "") or "") != "settling"
        if apply_download_tracker_update(
            row, organize_started=0, organize_status="settling", organize_error=error,
            organize_next_retry_at=next_retry, gy_settle_attempts=attempts,
            gy_settle_observed_file_count=max(0, observed),
            gy_settle_snapshot=(snapshot or ""), gy_settle_stable_count=max(0, stable_count),
            # STRM 尚未入队，不能标为 pending；否则服务重启恢复会把它误判为
            # “上次 STRM 排队期间中断”，产生虚假的待处理记录。
            strm_status="", strm_error="", strm_finished_at=None, error="",
        ) is None:
            return
        logger.info(
            "光鸭下载完成但文件尚未落稳 request=%s attempt=%s next=%s observed=%s detail=%s",
            request_id, attempts, next_retry, observed, error,
        )
        if first_notice:
            self._publish_lifecycle(request_id)

    @staticmethod
    def _fail_settle(row, message: str) -> None:
        request_id = int(row["id"])
        if apply_download_tracker_update(
            row, organize_started=-1, organize_status="failed",
            organize_error=message, organize_finished_at=db.now(), organize_next_retry_at=None,
            strm_status="skipped", strm_error=message, strm_finished_at=db.now(), error=message,
        ) is None:
            return
        logger.warning("光鸭下载落稳检查失败 request=%s detail=%s", request_id, message)
        DownloadTracker._publish_lifecycle(request_id)

    def _finish_without_organize(self, row, *, reason: str = "", **fields) -> bool:
        """仅下载的收尾与原通知更新一起提交，避免目录处理晚于首条消息。"""
        stamp = db.now()
        if row_value(row, "qb_status") not in {"failed", "manual_review", "outcome_unknown"}:
            fields["error"] = reason
        return self._persist_request_update(
            row, organize_started=-1, organize_status="skipped", organize_error=reason,
            organize_finished_at=stamp, organize_next_retry_at=None,
            strm_status="skipped", strm_error=reason, strm_finished_at=stamp, **fields,
        ) is not None

    def _retain_staging_without_organize(self, row, reason: str) -> None:
        """保留无法安全收口的隔离目录，并记录需要人工核对的原因。"""
        message = (reason or "下载目录需要人工核验")[:500]
        if self._finish_without_organize(
            row,
            gy_staging_cleanup_status="retained", gy_staging_cleanup_error=message,
        ):
            logger.warning("光鸭下载暂存目录已保留 request=%s reason=%s", int(row["id"]), message)

    def _finalize_staging_without_organize(self, row) -> bool:
        """通过统一光鸭 Writer 收口未配置自动入库的隔离目录。"""
        if not int(row_value(row, "gy_isolated", 0) or 0):
            return False
        request_id = int(row["id"])
        staging_id = str(row_value(row, "gy_target_dir", "") or "")
        parent_id = str(row_value(row, "gy_staging_parent_dir", "") or "0")
        expected_name = str(row_value(row, "gy_staging_name", "") or "")
        if not staging_id or not expected_name:
            self._retain_staging_without_organize(
                row,
                "暂存目录身份信息不完整，未自动移动",
            )
            return True

        claimed = download_requests_repo.claim_download_request_staging_finalize(
            request_id,
            staging_id=staging_id,
            parent_id=parent_id,
            staging_name=expected_name,
            settle_snapshot=str(row_value(row, "gy_settle_snapshot", "") or ""),
        )
        if claimed is None:
            logger.info(
                "跳过已失效、未到重试时间或已被认领的暂存目录收口 request=%s",
                request_id,
            )
            return True

        # 领取后通知可以独立投递。收尾只接受原下载及本次租约，后续写入再按最新完整行提交。
        lease = {
            key: claimed[key] for key in claimed.keys()
            if key.startswith(("gy_", "organize_")) or key in ("status", "targets", "title", "attention_cleared_at")
        }

        def finalize() -> dict:
            current = download_requests_repo.get_download_request(request_id)
            if current is None or any(current[key] != value for key, value in lease.items()):
                logger.info(
                    "光鸭下载收尾领取快照已变化，跳过本轮 request=%s",
                    request_id,
                )
                return {"ok": True, "stats": {"skipped": 1}}
            client = GuangYaClient()
            try:
                handled = self._finalize_staging_without_organize_with_client(
                    current,
                    client,
                    request_id=request_id,
                    staging_id=staging_id,
                    parent_id=parent_id,
                    expected_name=expected_name,
                )
                return {
                    "ok": handled,
                    "request_id": request_id,
                    "stats": {"finalized": 1 if handled else 0},
                }
            finally:
                close_guangya_client(client)

        result = get_organize_manager().start_operation(
            "收口光鸭下载目录",
            expected_name,
            finalize,
            dedupe_key=f"download-staging-finalize:{request_id}:{staging_id}",
        )
        if not result.get("ok"):
            retry_at = (datetime.now() + timedelta(seconds=5)).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            apply_download_tracker_update(
                claimed,
                organize_started=0,
                organize_status="queued",
                organize_error=str(result.get("error") or "等待网盘 Writer")[:500],
                organize_next_retry_at=retry_at,
            )
        return True

    @staticmethod
    def _finalize_receipt(row) -> str:
        value = str(row_value(row, "gy_settle_snapshot", "") or "")
        return value if value.startswith((_RENAME_PENDING, _MOVE_PENDING)) else ""

    @staticmethod
    def _move_snapshot(row, child: GuangYaFile) -> str:
        # 移动后父目录和修改时间会变化，只保留核验原成员所需的稳定信息。
        identity = [row["id"], row["gy_target_dir"], row["gy_staging_parent_dir"], row["gy_staging_name"],
                    child.file_id, child.name, child.is_dir, child.size, child.etag]
        return _MOVE_PENDING + child.file_id + ":" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    @staticmethod
    def _rename_snapshot(row, final_name: str, children: list[GuangYaFile]) -> str:
        # 落稳后改用改名凭据。绑定原目录与全部直属成员，恢复时只验收，绝不重发改名。
        members = sorted((item.file_id, item.name, item.is_dir, item.size, item.etag, item.updated_at)
                         for item in children)
        identity = [row["id"], row["gy_target_dir"], row["gy_staging_parent_dir"],
                    row["gy_staging_name"], final_name, members]
        return _RENAME_PENDING + hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def _staging_read_failed(self, row, exc: Exception) -> bool:
        receipt = self._finalize_receipt(row)
        action = "核对暂存目录移动结果" if receipt.startswith(_MOVE_PENDING) else (
            "核对暂存目录改名结果" if receipt else "读取暂存目录"
        )
        message = f"{action}失败: {type(exc).__name__}"
        attempts = int(row_value(row, "organize_attempts", 0) or 0) + 1
        if is_guangya_read_retryable(exc):
            if attempts <= len(_ORGANIZE_RETRY_DELAYS):
                delay = _ORGANIZE_RETRY_DELAYS[attempts - 1]
                apply_download_tracker_update(
                    row, organize_attempts=attempts, organize_error=message,
                    organize_next_retry_at=(datetime.now() + timedelta(seconds=delay)).strftime("%Y-%m-%d %H:%M:%S"),
                )
                return True
            message = f"{action}重试已达上限；{message}"
        self._retain_staging_without_organize(row, message)
        return True

    def _read_staging_directory(
        self, row, client: GuangYaClient, staging_id: str, parent_id: str, check_name: str,
    ) -> tuple[list[GuangYaFile], set[str]] | None:
        try:
            if not client.logged_in:
                raise RuntimeError("光鸭未登录")
            info = client.file_info(staging_id)
            if (
                info is None or not info.is_dir
                or info.file_id != staging_id
                or (info.parent_id or "0") != parent_id
                or (info.name or "") != check_name
            ):
                self._retain_staging_without_organize(row, "暂存目录身份已变化，未自动移动")
                return None
            children = client.list_dir(staging_id)
            members = None
            if not self._finalize_receipt(row):
                count, digest, members = read_staging_snapshot(client, staging_id, children)
                if not count or digest != row_value(row, "gy_settle_snapshot", ""):
                    self._schedule_settle(row, observed=count, snapshot=digest, stable_count=int(bool(count)),
                                          error="收口前暂存目录内容变化，等待重新落稳")
                    return None
            parent_entries = client.list_dir(parent_id)
        except Exception as exc:
            self._staging_read_failed(row, exc)
            return None

        if members is not None:
            try:
                require_disposable_staging(staging_id, members)
            except RuntimeError as exc:
                self._retain_staging_without_organize(row, str(exc))
                return None
        matches = [item for item in parent_entries if item.file_id == staging_id]
        if len(matches) != 1 or not matches[0].is_dir or matches[0].name != check_name:
            self._retain_staging_without_organize(row, "无法确认暂存目录仍在原父目录，未自动移动")
            return None

        return children, {
            (item.name or "").strip().casefold() for item in parent_entries if item.file_id != staging_id
        }

    def _finalize_staging_without_organize_with_client(
        self,
        row,
        client: GuangYaClient,
        *,
        request_id: int,
        staging_id: str,
        parent_id: str,
        expected_name: str,
    ) -> bool:
        """使用调用期客户端完成暂存目录收口。"""
        try:
            final_name = sanitize_name(str(row_value(row, "title", "") or "离线下载"))[:180]
        except ValueError:
            final_name = f"离线下载-{request_id}"
        receipt = self._finalize_receipt(row)
        if receipt.startswith(_MOVE_PENDING):
            return self._finish_staging_move(row, client, staging_id, parent_id, expected_name)
        if not receipt:
            directory = self._read_staging_directory(row, client, staging_id, parent_id, expected_name)
            if directory is None:
                return True
            children, occupied = directory
            if len(children) == 1:
                child = children[0]
                if not child.file_id or (child.name or "").strip().casefold() in occupied:
                    self._retain_staging_without_organize(row, f"目标目录已存在同名内容：{child.name or '未命名对象'}")
                    return True
                pending = apply_download_tracker_update(row, gy_settle_snapshot=self._move_snapshot(row, child))
                if pending is None:
                    return True
                try:
                    client.move([child.file_id], parent_id)
                except Exception as exc:
                    return self._staging_read_failed(pending, exc)
                return self._finish_staging_move(pending, client, staging_id, parent_id, expected_name)
            if final_name.strip().casefold() in occupied:
                self._retain_staging_without_organize(
                    row, f"目标目录已存在同名资源目录：{final_name}"
                )
                return True
            if len({item.file_id for item in children if item.file_id}) != len(children):
                self._retain_staging_without_organize(row, "暂存目录成员身份不完整，未自动改名")
                return True
            pending = apply_download_tracker_update(
                row, gy_settle_snapshot=self._rename_snapshot(row, final_name, children),
            )
            if pending is None:
                return True
            if final_name != expected_name:
                try:
                    client.rename(staging_id, final_name)
                except Exception as exc:
                    return self._staging_read_failed(pending, exc)
            row = pending

        directory = self._read_staging_directory(row, client, staging_id, parent_id, final_name)
        if directory is None:
            return True
        children, occupied = directory
        if (final_name.strip().casefold() in occupied
                or self._rename_snapshot(row, final_name, children) != row["gy_settle_snapshot"]):
            self._retain_staging_without_organize(row, "改名后目录同名冲突或内容已变化，请人工核对")
            return True
        if not self._finish_without_organize(
            row, gy_settle_snapshot="",
            gy_target_dir=staging_id, gy_target_name=final_name,
            gy_isolated=0, gy_staging_name=final_name,
            gy_staging_cleanup_status="completed", gy_staging_cleanup_error="",
        ):
            return True
        logger.info(
            "光鸭多项下载目录已完成可读化收口 request=%s name=%s",
            request_id, final_name,
        )
        return True

    def _finish_staging_move(
        self, row, client: GuangYaClient, staging_id: str, parent_id: str, expected_name: str,
    ) -> bool:
        """首次移动和重启后的收尾都只核对原 ID，不重发移动。"""
        receipt = self._finalize_receipt(row)
        move_receipt, audit_suffix, audit_value = receipt.rpartition(":audit:")
        if not audit_suffix:
            move_receipt = receipt
        child_id = move_receipt[len(_MOVE_PENDING):].rpartition(":")[0]
        try:
            moved = client.file_info(child_id) if child_id and client.logged_in else None
            if (moved is None or (moved.parent_id or "0") != parent_id
                    or self._move_snapshot(row, moved) != move_receipt):
                self._retain_staging_without_organize(row, "无法核实原文件的移动结果，请检查目标与暂存目录，未再次移动")
                return True
            latest = file_info_or_none(client.file_info, staging_id)
        except Exception as exc:
            return self._staging_read_failed(row, exc)
        if audit_suffix:
            audit_id = int(audit_value) if audit_value.isascii() and audit_value.isdecimal() and len(audit_value) < 19 else 0
            try:
                audit = db.get_organize_delete_audit(audit_id) if audit_id else None
            except Exception as exc:
                return self._staging_read_failed(row, exc)
            if (latest is not None or audit is None
                    or (audit["provider"], audit["trigger"], audit["status"], audit["file_id"],
                        audit["parent_id"], audit["file_name"])
                    != ("guangya", _MOVE_RECYCLE_TRIGGER, "success", staging_id, parent_id, expected_name)):
                self._retain_staging_without_organize(row, "下载已移动，原暂存目录回收结果待核验")
                return True
        else:
            if (latest is None or not latest.is_dir or latest.file_id != staging_id
                    or (latest.parent_id or "0") != parent_id or latest.name != expected_name):
                self._retain_staging_without_organize(row, "下载内容已移入目标目录，原暂存目录身份无法核实")
                return True
            pending = self._recycle_empty_staging_after_move(row, client, latest, parent_id, move_receipt)
            if pending is None:
                return True
            row = pending
        if self._finish_without_organize(
            row, gy_settle_snapshot="",
            gy_target_dir=parent_id, gy_target_name=str(
                row_value(row, "gy_staging_parent_name", "")
                or get("OFFLINE_TARGET_DIR_NAME", DEFAULT_TARGET_DIR_NAME)
            ),
            gy_isolated=0, gy_staging_cleanup_status="completed",
            gy_staging_cleanup_error="",
        ):
            logger.info("光鸭单项下载已移入目标目录 request=%s item=%s", row["id"], child_id)
        return True

    def _recycle_empty_staging_after_move(
        self, row, client: GuangYaClient, latest: GuangYaFile, parent_id: str, receipt: str,
    ):
        """先绑定本次下载的审计 ID，冷恢复只核对已提交的原审计。"""
        def bind_audit(audit_id: int, _generation: int | None) -> None:
            nonlocal row
            pending = apply_download_tracker_update(row, gy_settle_snapshot=f"{receipt}:audit:{audit_id}")
            if pending is None:
                raise ValueError("下载收口身份已变化")
            row = pending

        def recycle():
            require_disposable_staging(latest.file_id)
            return client.delete_empty_directory(
                latest.file_id, expected_etag=latest.etag or "", expected_updated_at=latest.updated_at or 0,
            )

        try:
            if not client.supports_guarded_empty_directory_delete:
                self._retain_staging_without_organize(
                    row, "下载内容已移入目标目录，但 Provider 不支持安全删除空暂存目录"
                )
                return None
            from app.modules.organize_delete_audit import (
                DeleteCandidate,
                execute_recycle_bin_delete,
            )
            execute_recycle_bin_delete(
                client,
                trigger=_MOVE_RECYCLE_TRIGGER,
                reason="下载内容已安全提升，清理已复核为空的隔离暂存目录",
                candidate=DeleteCandidate(
                    file_id=latest.file_id,
                    name=latest.name,
                    parent_id=(latest.parent_id or parent_id),
                    size=max(0, (latest.size or 0)),
                    gcid=(latest.etag or ""),
                ),
                safe_failure_message="隔离暂存目录清理失败，目录已保留",
                delete_operation=recycle,
                on_intent=bind_audit,
            )
        except Exception as exc:
            self._retain_staging_without_organize(row, f"下载内容已移入目标目录，暂存目录清理待核验: {type(exc).__name__}")
            return None
        return row

    def _start_organize(self, row) -> None:
        source_id = str(row["gy_target_dir"] or get("OFFLINE_TARGET_DIR", "0") or "0")
        target_id = get("GY_ORGANIZE_TARGET_DIR", "").strip()
        if not target_id and self._finalize_staging_without_organize(row):
            return
        if source_id in {"", "0"} or not target_id:
            self._finish_without_organize(row, reason="下载完成，但未配置有效的光鸭整理源/目标目录")
            return
        settled = SettledDownloadSource.from_request(row) if row_value(row, "gy_isolated", 0) else None
        staging = settled.binding if settled is not None else None
        request_id = int(row["id"])
        if not download_requests_repo.claim_download_request_organize(request_id, staging=staging):
            logger.info("跳过已失效或已被认领的下载整理请求 request=%s", request_id)
            return
        try:
            result = get_organize_manager().start(
                [{"id": source_id, "name": str(row["gy_target_name"] or "Telegram 下载目录")}],
                OrganizeRules.from_config(target_id),
                trigger_type="download",
                download_request_ids=[request_id],
                settled_download_source=settled,
            )
        except Exception as exc:
            # 只退回尚在 starting 的认领，不能把已经开写的任务重新排队。
            logger.warning("整理入口异常 request=%s type=%s", request_id, type(exc).__name__)
            result = {"ok": False, "error": "整理任务启动失败"}
        if result.get("ok"):
            self._publish_lifecycle(request_id)
            return

        error = str(result.get("error") or "整理任务启动失败")
        busy = "正在运行" in error
        fields: dict[str, Any] = dict(
            organize_started=0, organize_status="queued", organize_error="", strm_status="pending", strm_error="",
        )
        if not busy:
            attempts = int(row_value(row, "organize_attempts", 0) or 0) + 1
            permanent = any(marker in error for marker in (
                "目标目录不能", "无法校验光鸭整理目录", "至少选择一个源目录", "未配置", "无效的光鸭整理",
            ))
            fields.update(organize_attempts=attempts, organize_error=error, error=error)
            if permanent or attempts > len(_ORGANIZE_RETRY_DELAYS):
                stamp = db.now()
                fields.update(
                    organize_started=-1, organize_status="failed", organize_next_retry_at=None,
                    organize_finished_at=stamp, strm_status="skipped", strm_error=error, strm_finished_at=stamp,
                )
            else:
                delay = timedelta(seconds=_ORGANIZE_RETRY_DELAYS[attempts - 1])
                fields["organize_next_retry_at"] = (datetime.now() + delay).strftime("%Y-%m-%d %H:%M:%S")
        saved = download_requests_repo.update_claimed_download_organize(
            request_id, staging=staging, failed_task_id=str(result.get("failed_task_id") or ""), **fields,
        )
        if saved and (not busy or row["organize_status"] != "queued"):
            self._publish_lifecycle(request_id)

    @staticmethod
    def _organize_retry_due(row) -> bool:
        retry_at = str(
            row_value(row, "organize_next_retry_at", "") or ""
        ).strip()
        if not retry_at:
            return True
        try:
            return datetime.strptime(retry_at, "%Y-%m-%d %H:%M:%S") <= datetime.now()
        except ValueError:
            # 旧记录或人工修改产生的非法时间不应永久卡死任务；启动成功后
            # OrganizeTaskManager 会清空该字段。
            return True

    @staticmethod
    def _publish_lifecycle(request_id: int) -> bool:
        try:
            from app.modules.telegram_download_lifecycle import (
                publish_download_lifecycle,
            )

            return bool(publish_download_lifecycle(request_id))
        except Exception as exc:
            logger.warning(
                "下载入库事务通知更新异常 request#%s type=%s",
                request_id,
                type(exc).__name__,
            )
            return False

    @staticmethod
    def _notify_completion(row, qb_status: str, gy_status: str, updates: dict) -> None:
        """领取下载终态投递租约，并更新唯一的下载事务消息。"""
        delivery_status = str(
            updates.get("notification_delivery_status")
            or row_value(row, "notification_delivery_status", "")
            or ""
        )
        event_status = str(
            updates.get("notification_event_status")
            or row_value(row, "notification_event_status", "")
            or updates.get("status")
            or ""
        )
        request_id = int(row_value(row, "id", 0) or 0)
        if (
            delivery_status not in {"pending", "retry_wait", "sending"}
            or event_status not in {
                "completed", "failed", "manual_review", "submitting", "submitted", "downloading",
                download_requests_repo.LOCAL_IMPORT_NOTIFICATION_EDIT_ONLY,
                download_requests_repo.STAGING_NOTIFICATION_EDIT_ONLY,
            }
            or request_id <= 0
        ):
            return
        claim = download_requests_repo.claim_download_request_notification(
            request_id, lease_seconds=_NOTIFICATION_LEASE_SECONDS,
        )
        if claim is None:
            return
        token = str(claim.get("token") or "")
        accepted = DownloadTracker._publish_lifecycle(request_id)
        attempts = int(claim.get("attempts") or 0) + 1
        delay = min(3600, 30 * (2 ** min(attempts - 1, 6)))
        retry_at = (datetime.now() + timedelta(seconds=delay)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        try:
            download_requests_repo.finalize_download_request_notification(
                request_id,
                token,
                delivered=accepted,
                retry_at=None if accepted else retry_at,
            )
        except Exception as exc:
            logger.warning(
                "下载任务旧通知状态提交异常 request#%s type=%s",
                request_id,
                type(exc).__name__,
            )

    @staticmethod
    def _label(status: str) -> str:
        return {
            "submitted": "已提交", "downloading": "下载中",
            "completed": "已完成", "failed": "失败",
            "manual_review": "待人工核对", "outcome_unknown": "结果未知",
        }.get(status, status)

    @staticmethod
    def _qb_tasks(qb_url: str) -> tuple[bool, list]:
        client = None
        try:
            if not qb_url:
                return False, []
            client = QBittorrentClient(
                url=qb_url, username=get("QB_USERNAME"),
                password=get("QB_PASSWORD"), api_key=get("QB_API_KEY"),
            )
            return True, client.list_torrents()
        except Exception as exc:
            log_throttled(
                logger, logging.WARNING, f"download-tracker-qb:{type(exc).__name__}",
                "下载跟踪读取 qB 失败 type=%s", type(exc).__name__,
            )
            return False, []
        finally:
            close_qbittorrent_client(client)

    @staticmethod
    def _gy_tasks() -> tuple[bool, list[dict]]:
        client = None
        try:
            client = GuangYaClient()
            if not client.logged_in:
                return False, []
            return True, client.list_offline_tasks()
        except Exception as exc:
            log_throttled(
                logger, logging.WARNING, f"download-tracker-guangya:{type(exc).__name__}",
                "下载跟踪读取光鸭失败 type=%s", type(exc).__name__,
            )
            return False, []
        finally:
            close_guangya_client(client)

    @classmethod
    def _parse_gy_task_ids(cls, row) -> list[str]:
        raw = row_value(row, "gy_task_ids", "[]")
        try:
            values = json.loads(str(raw or "[]"))
        except (TypeError, ValueError):
            values = []
        if not isinstance(values, list):
            return []
        return list(dict.fromkeys(str(item) for item in values if str(item)))

    @staticmethod
    def _gy_task_state(task: dict) -> str:
        return guangya_offline_task_state(task.get("status"))

    @classmethod
    def _match_qb(cls, row, tasks: list | _QBTaskIndex):
        index = tasks if isinstance(tasks, _QBTaskIndex) else _QBTaskIndex(tasks)
        from app.modules.download_dispatcher import torrent_identity

        identity = str(row_value(row, "qb_task_id", "") or torrent_identity(row)).lower()
        if identity:
            return index.by_hash.get(identity)
        return index.by_submission.get(str(row_value(row, "qb_completion_identity", "") or ""))

    @staticmethod
    def _match_gy(row, tasks: list[dict] | _GYTaskIndex):
        index = tasks if isinstance(tasks, _GYTaskIndex) else _GYTaskIndex(tasks)
        if task_id := row_value(row, "gy_task_id"):
            return index.by_id.get(str(task_id))
        # 只有请求独占的暂存目录能证明任务归属，历史共享目录必须按来源唯一匹配。
        if int(row_value(row, "gy_isolated", 0) or 0):
            candidates, field = index.unique_target, "gy_target_dir"
        else:
            candidates, field = index.unique_source, "source_value"
        return candidates.get(str(row_value(row, field) or ""))

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_once()
            except Exception as exc:
                log_throttled(
                    logger, logging.ERROR, f"download-tracker-loop:{type(exc).__name__}",
                    "下载跟踪检查失败 type=%s", type(exc).__name__,
                )
            self._wake_event.wait(timeout=30)
            self._wake_event.clear()


def has_tracked_guangya_task(tasks: list[dict], selected: set[str]) -> bool:
    """保护仍被跟踪的离线记录，包括靠目录或来源关联的单批任务。"""
    index = _GYTaskIndex(tasks)
    bindings = download_requests_repo.list_tracked_guangya_task_bindings()
    return any(task["id"] in selected for _, _, matched in map(index.match, bindings) for task in matched)


_tracker = DownloadTracker()


def get_download_tracker() -> DownloadTracker:
    return _tracker
