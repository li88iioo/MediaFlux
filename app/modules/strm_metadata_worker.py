"""STRM 伴随元数据后台下载器。

完整/增量 STRM 只负责把远端快照写入持久队列；本模块在独立线程中下载，
并仅在最终原子提交时短暂获取 STRM_OPERATION_LOCK，避免网络抖动阻塞 STRM。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from app import database as db
from app.repositories import strm as strm_repo
from app.clients.guangya import GuangYaClient, close_guangya_client
from app.config import get, get_bool, get_int
from app.logger import get_logger, redact_sensitive_text
from app.modules.process_lock import CrossProcessLock
from app.modules.strm import (
    DEFAULT_METADATA_EXTS,
    STRM_OPERATION_LOCK,
    _STRMStopped,
    commit_strm_metadata_job,
    parse_strm_extensions,
    prepare_strm_metadata_job,
    validate_strm_extensions,
)

logger = get_logger(__name__)


class STRMMetadataWorker:
    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._worker_lock = CrossProcessLock("strm-metadata-worker")
        self._consumer_active = False
        self._client: GuangYaClient | None = None
        self._owner = f"metadata-{uuid.uuid4().hex[:12]}"
        self._consecutive_failures = 0
        self._breaker_until = 0.0
        self._current_job_id = 0
        self._last_error_type = ""
        self._completed_session = 0
        self._failed_session = 0
        self._last_refresh_at: float | None = None
        self._refresh_retry_pending = False

    def start(self) -> None:
        with self._state_lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop, name="strm-metadata-worker", daemon=True
            )
            self._thread.start()
        self._wake_event.set()
        logger.info("STRM 元数据后台下载器已启动")

    def stop(self, timeout: float = 30.0) -> bool:
        with self._state_lock:
            self._stop_event.set()
            self._wake_event.set()
            thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.1, float(timeout or 0.1)))
        if thread and thread.is_alive():
            logger.warning("STRM 元数据后台下载器未能在关闭超时内结束")
            return False

        with self._state_lock:
            # join 期间允许显式 restart；只清理本轮捕获的旧线程，不能抹掉
            # 新线程句柄或关闭它正在复用的 HTTP Client。
            if self._thread is not thread:
                logger.warning("STRM 元数据后台下载器在关闭期间已重新启动")
                return False
            self._thread = None
            client = self._client
            self._client = None
        close_guangya_client(client)
        return True

    def wake(self) -> None:
        self._wake_event.set()

    def status(self) -> dict[str, Any]:
        counts = strm_repo.count_strm_metadata_jobs()
        with self._state_lock:
            breaker_remaining = max(0, int(self._breaker_until - time.monotonic()))
            return {
                **counts,
                "enabled": get_bool("STRM_METADATA_ENABLED", False),
                "worker_running": bool(self._thread and self._thread.is_alive()),
                "consumer_active": self._consumer_active,
                "current_job_id": self._current_job_id,
                "breaker_seconds": breaker_remaining,
                "last_error_type": self._last_error_type,
                "completed_session": self._completed_session,
                "failed_session": self._failed_session,
            }

    def _runtime_client(self) -> GuangYaClient:
        # 保留连接复用，但不能跨凭据快照复用；其他模块刷新/重新登录后，
        # 在新任务开始前释放旧连接，重新加载磁盘上的当前凭据。
        if self._client is not None and not self._client.credentials_current:
            if not close_guangya_client(self._client):
                raise RuntimeError("光鸭旧连接尚未释放，元数据任务稍后重试")
            self._client = None
            with self._state_lock:
                self._breaker_until = 0.0
                self._consecutive_failures = 0
                self._last_error_type = ""
            logger.info("光鸭凭据已更新，元数据后台重新加载当前登录信息")
        if self._client is None:
            self._client = GuangYaClient()
        return self._client

    def _loop(self) -> None:
        owns_lock = False
        recovery_pending = True
        try:
            while not self._stop_event.is_set():
                try:
                    if not owns_lock:
                        owns_lock = self._worker_lock.acquire(blocking=False)
                        if not owns_lock:
                            self._stop_event.wait(1.0)
                            continue
                    # 只有持锁者可以恢复前驱租约；恢复成功前不开始消费。
                    if recovery_pending:
                        recovered = strm_repo.recover_stale_strm_metadata_jobs(force=True)
                        recovery_pending = False
                        with self._state_lock:
                            self._consumer_active = True
                        if recovered:
                            logger.warning("已恢复中断的 STRM 元数据任务 count=%s", recovered)
                    try:
                        worked = self._process_one()
                    finally:
                        # 已落盘路径可以独立交接，即使后台下载的前置条件暂不可用。
                        self._flush_media_refresh(force=False)
                    if worked:
                        self._stop_event.wait(max(0, min(
                            get_int("STRM_METADATA_REQUEST_INTERVAL_MS", 0), 10000,
                        )) / 1000.0)
                        continue
                except Exception:
                    logger.exception("STRM 元数据后台轮询异常")
                self._wake_event.wait(timeout=5.0)
                self._wake_event.clear()
        finally:
            if owns_lock:
                try:
                    self._flush_media_refresh(force=True)
                except Exception:
                    logger.exception("STRM 元数据退出刷新交接失败，保留 outbox 待恢复")
                finally:
                    try:
                        strm_repo.recover_stale_strm_metadata_jobs(force=True, owner=self._owner)
                    except Exception:
                        logger.exception("恢复当前 STRM 元数据租约失败")
                    finally:
                        with self._state_lock:
                            self._consumer_active = False
                        self._worker_lock.release()

    def _process_one(self) -> bool:
        if not get_bool("STRM_METADATA_ENABLED", False):
            return False
        root_text = get("STRM_ROOT", "").strip()
        if not root_text:
            return False
        _, metadata_exts = validate_strm_extensions(
            get("STRM_VIDEO_EXTS", ""),
            parse_strm_extensions(get("STRM_METADATA_EXTS", ""), defaults=DEFAULT_METADATA_EXTS),
        )
        # 登录不可用是整个消费者的条件，不是每个文件各自下载失败。
        # 先检查再领租约；重新登录后，即使旧熔断尚未结束也可以自动恢复。
        client = self._runtime_client()
        if not client.logged_in:
            with self._state_lock:
                announce = self._last_error_type != "GuangYaLoginRequired"
                self._last_error_type = "GuangYaLoginRequired"
            if announce:
                logger.warning("STRM 伴随元数据暂停等待光鸭登录；未领取任务，不消耗文件重试次数")
            return False
        now_mono = time.monotonic()
        with self._state_lock:
            breaker_until = self._breaker_until
        if breaker_until > now_mono:
            return False
        lease_seconds = max(30, get_int("STRM_METADATA_LEASE_SECONDS", 900))
        jobs = strm_repo.claim_due_strm_metadata_jobs(
            owner=self._owner, lease_seconds=lease_seconds, limit=1
        )
        if not jobs:
            return False
        job = jobs[0]
        job_id = int(job["id"])
        lease_generation = int(job["lease_generation"] or 0)
        revision = int(job["revision"] or 0)
        with self._state_lock:
            self._current_job_id = job_id
        heartbeat_stop = threading.Event()

        def renew_lease() -> None:
            interval = max(5.0, float(lease_seconds) / 3.0)
            while not heartbeat_stop.wait(interval):
                try:
                    if not strm_repo.renew_strm_metadata_job_lease(
                        job_id,
                        expected_owner=self._owner,
                        expected_lease_generation=lease_generation,
                        lease_seconds=lease_seconds,
                    ):
                        logger.warning(
                            "STRM 元数据任务租约已失效 job=%s generation=%s",
                            job_id, lease_generation,
                        )
                        return
                except Exception:
                    logger.exception("续租 STRM 元数据任务失败 job=%s", job_id)

        heartbeat = threading.Thread(
            target=renew_lease, name=f"strm-metadata-lease-{job_id}", daemon=True
        )
        heartbeat.start()
        prepared_job = None
        metadata_committed = False
        try:
            # 输出根与完成交接共用队列冻结的媒体根，不受领取后配置切换影响。
            # enabled 仅控制刷新；历史任务未保存媒体根时才沿用当前输出根。
            media_root = json.loads(job.get("refresh_policy_json") or "{}").get("media_root")
            if media_root:
                root_text = str(Path(media_root).expanduser().parent)
            extension = str(job.get("filename") or "").rsplit(".", 1)[-1].lower()
            if extension not in metadata_exts:
                strm_repo.settle_strm_metadata_job(
                    job_id,
                    expected_lease_generation=lease_generation,
                    expected_revision=revision,
                    expected_owner=self._owner,
                    cancel_reason="元数据扩展名已从同步配置移除",
                )
                return True
            prepared_job = prepare_strm_metadata_job(
                job, root_text, client=client,
                should_stop=self._stop_event.is_set,
            )
            # 下载阶段不持有 STRM 写锁；仅最终原子替换和索引提交需要串行。
            while not self._stop_event.is_set():
                if STRM_OPERATION_LOCK.acquire(blocking=False):
                    break
                self._stop_event.wait(0.25)
            else:
                raise _STRMStopped("元数据后台任务已停止")
            try:
                if not strm_repo.strm_metadata_job_is_current(
                    job_id,
                    expected_lease_generation=lease_generation,
                    expected_revision=revision,
                    expected_owner=self._owner,
                ):
                    strm_repo.settle_strm_metadata_job(
                        job_id,
                        expected_lease_generation=lease_generation,
                        expected_revision=revision,
                        expected_owner=self._owner,
                    )
                    return True
                result = commit_strm_metadata_job(
                    job, prepared_job, root_text,
                    should_stop=self._stop_event.is_set,
                )
                metadata_committed = True
                settled = strm_repo.settle_strm_metadata_job(
                    job_id,
                    expected_lease_generation=lease_generation,
                    expected_revision=revision,
                    expected_owner=self._owner,
                    refresh_paths=result.get("refresh_paths") or (),
                )
            finally:
                STRM_OPERATION_LOCK.release()
            if settled == "completed":
                with self._state_lock:
                    self._consecutive_failures = 0
                    self._last_error_type = ""
                    self._completed_session += 1
            return True
        except _STRMStopped:
            strm_repo.recover_stale_strm_metadata_jobs(force=True, owner=self._owner)
            return False
        except Exception as exc:
            credentials_unavailable = False
            if not metadata_committed:
                try:
                    credentials_unavailable = not client.credentials_current
                except (OSError, RuntimeError):
                    # 凭据文件暂不可读也不能导致租约悬空或扣掉文件重试次数。
                    credentials_unavailable = True
            error_type = "GuangYaCredentialsUnavailable" if credentials_unavailable else type(exc).__name__
            error = "光鸭登录信息已变化或暂不可用，元数据任务等待恢复后重试" if credentials_unavailable else exc
            state = strm_repo.fail_or_retry_strm_metadata_job(
                job_id,
                expected_lease_generation=lease_generation,
                expected_revision=revision,
                expected_owner=self._owner,
                error_type=error_type,
                error=error,
                handoff_only=metadata_committed,
                consume_attempt=not credentials_unavailable,
                base_backoff_seconds=1 if credentials_unavailable else 30,
                max_backoff_seconds=1 if credentials_unavailable else 3600,
            )
            if state not in {"retry_wait", "failed"}:
                # 准备下载时不持有 STRM 写锁，期间可能更新快照、取消来源或
                # 接管租约。队列已判定旧结果失效时，不能再发布旧文件的重试
                # 入口，也不能把正常的版本交接累计进下载失败熔断。
                logger.debug(
                    "忽略已失效的 STRM 元数据下载结果 job=%s state=%s",
                    job_id, state,
                )
                return True
            if credentials_unavailable:
                # 不把全局凭据轮换记成文件损坏，也不触发下载熔断。
                # 已领取的任务按原租约安全交回；下次轮询会重建客户端。
                logger.info("光鸭登录信息已变化或暂不可用，元数据任务已交回等待重试 job=%s", job_id)
                return False
            if metadata_committed:
                # 文件/索引已确认；只重试完成记录和刷新交接。不能把 SQL 故障
                # 记为下载失败、耗尽重试或触发下载熔断；重试会复核并复用文件。
                logger.warning(
                    "STRM 元数据已安装，完成交接待重试 job=%s state=%s type=%s",
                    job_id, state, error_type,
                )
                return True
            db.record_strm_failure(
                source_id=str(job.get("source_id") or ""),
                source_name=str(job.get("source_name") or ""),
                file_id=str(job.get("file_id") or ""),
                parent_id=str(job.get("parent_id") or ""),
                filename=str(job.get("filename") or ""),
                action="metadata",
                rel_dir=str(job.get("rel_dir") or ""),
                target_rel_path=str(job.get("target_rel_path") or ""),
                error=exc,
            )
            with self._state_lock:
                self._consecutive_failures += 1
                self._last_error_type = error_type
                self._failed_session += 1
                if self._consecutive_failures >= 5:
                    pause_seconds = max(
                        30, min(get_int("STRM_METADATA_BREAKER_SECONDS", 120), 1800)
                    )
                    self._breaker_until = time.monotonic() + pause_seconds
                    self._consecutive_failures = 0
                    logger.warning(
                        "STRM 元数据下载连续失败，已暂停后台消费 seconds=%s",
                        pause_seconds,
                    )
            logger.warning(
                "STRM 元数据后台下载失败 job=%s state=%s type=%s error=%s",
                job_id, state, error_type,
                redact_sensitive_text(str(exc))[:300],
            )
            return True
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=1.0)
            with self._state_lock:
                self._current_job_id = 0
            prepared = prepared_job.get("prepared") if isinstance(prepared_job, dict) else None
            temp = getattr(prepared, "temp", None)
            if isinstance(temp, Path):
                temp.unlink(missing_ok=True)

    def _flush_media_refresh(self, *, force: bool) -> None:
        from app.modules.scheduler import _run_notification_side_effect, reconcile_strm_media_refresh_results
        from app.modules.telegram_organize_lifecycle import reconcile_organize_refresh_notifications

        try:
            entries = strm_repo.list_strm_refresh_entries(limit=20000)
            if any(entry.get("run_id") for entry in entries):
                if STRM_OPERATION_LOCK.acquire(blocking=False):
                    STRM_OPERATION_LOCK.release()
                else:
                    entries = [entry for entry in entries if not entry.get("run_id")]
            if not entries:
                return
            now = time.monotonic()
            interval = max(30, min(get_int("STRM_METADATA_REFRESH_INTERVAL_SECONDS", 300), 3600))
            batch_size = max(50, min(get_int("STRM_METADATA_REFRESH_BATCH_SIZE", 500), 5000))
            if not force and self._last_refresh_at is not None and now - self._last_refresh_at < interval:
                if self._refresh_retry_pending or len(entries) < batch_size:
                    return
            self._last_refresh_at = now
            self._handoff_refresh_entries(entries, force=force)
        finally:
            # 无待办或写入中断时也要补齐上轮回执。回执故障不阻断已落盘路径的交接。
            reconcile_organize_refresh_notifications()
            _run_notification_side_effect("media-refresh-projection", reconcile_strm_media_refresh_results)

    def _handoff_refresh_entries(self, entries: list[dict[str, Any]], *, force: bool) -> None:
        from app.modules.media_refresh_coordinator import enqueue_media_refresh_paths
        from app.repositories.media_refresh_queue import register_media_refresh_handoff

        retry_pending = False
        origins: dict[int, list[dict[str, Any]]] = {}
        for entry in entries:
            if run_id := entry.get("run_id"):
                origins.setdefault(run_id, []).append(entry)
        for run_id, group in origins.items():
            register_media_refresh_handoff(group, run_id=run_id)
        for allow_emby in (False, True):
            batch = [entry for entry in entries if bool(entry["allow_emby"]) == allow_emby]
            paths = [str(entry["path"]) for entry in batch]
            if not paths:
                continue
            try:
                results = enqueue_media_refresh_paths(
                    paths,
                    immediate=force,
                    allow_emby=allow_emby,
                    source_entries=batch,
                )
            except Exception:
                retry_pending = True
                logger.exception(
                    "STRM 落盘后的媒体库刷新入队失败，将保留变更稍后重试"
                )
                continue
            if results != {"媒体库": "skipped"} and (
                not results or any(value != "queued" for value in results.values())
            ):
                retry_pending = True
                logger.warning(
                    "STRM 已落盘，但媒体库刷新未全部入队，将稍后重试"
                )
                continue
            # 队列已持久接管，或当前无需刷新；均按原事件令牌收尾。
            # 后续媒体服务器失败由刷新消费者处理，不重复提交同一文件变化。
            try:
                strm_repo.acknowledge_strm_refresh_paths(batch)
            except Exception:
                retry_pending = True
                logger.exception(
                    "STRM 媒体库刷新 outbox 确认失败，将保留记录幂等重试"
                )
        self._refresh_retry_pending = retry_pending


_worker = STRMMetadataWorker()


def get_strm_metadata_worker() -> STRMMetadataWorker:
    return _worker
