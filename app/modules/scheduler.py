"""后台任务调度器：STRM 定时扫描。

设计约束：
- 使用标准 5 段 cron 表达式（分 时 日 月 周）
- 进程级单例 + 非阻塞锁，防止 cron/Web/TG 三路重复执行
- 任务运行记录写入 SQLite，服务重启后可查看历史结果
- 配置未完整或未显式启用时不自动执行
"""
from __future__ import annotations

import json
import secrets
import logging
import math
import os
import threading
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Iterable, Optional, TypedDict

from app import config, database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories.organize_confirmations import (
    complete_reorganized_strm_retirements, correction_strm_receipt_scopes,
)
from app.repositories import strm as strm_repo
from app.repositories import organize_probe as organize_probe_repo
from app.repositories import strm_request_ownership as strm_request_ownership_repo
from app.config import get, get_bool, get_int
from app.defaults import DEFAULT_SCHEDULE_CRON, DEFAULT_STRM_SKIP_THRESHOLD_MB
from app.logger import get_logger, log_throttled
from app.modules.schedule_cron import INVALID_CRON, next_cron_run
from app.modules.media_refresh import plan_refresh_targets
from app.modules.organize_probe_notifications import (
    merge_notification_scopes,
    notification_scopes,
    probe_downstream_state,
    probe_scopes_from_changes,
    publish_probe_scope,
)
from app.modules.strm import (
    DEFAULT_METADATA_EXTS,
    DEFAULT_VIDEO_EXTS,
    STRM_OPERATION_LOCK,
    STRM_SUBDIR,
    clean_empty_strm_dirs,
    clean_retired_strm_sources,
    configured_strm_source_plans,
    finalize_changed_paths,
    parse_strm_extensions,
    sync_strm,
    sync_strm_incremental,
    validate_strm_extensions,
)
from app.modules.strm_notifications import (
    ROUND_CLEANUP_BLOCKED_REASON,
    append_change,
    build_strm_detail_messages,
    sync_notice_lines,
    relative_change,
)
from app.modules.strm_recovery import _source_dir_path, reconcile_historical_strm
from app.notifier import NotificationEvent
from app.sensitive_data import contains_sensitive_credential

logger = get_logger(__name__)

TASK_NAME = "strm_sync"
STRM_SCAN_PROGRESS_LABELS = frozenset({
    "扫描云端目录", "读取全账号清单", "复核全账号清单", "核对根目录",
    "按来源扫描云端目录", "复核云端来源目录",
})
_IDLE_PROGRESS = {"stage": "idle", "completed": 0, "total": 1, "percent": 0, "detail": ""}
_REFRESH_PENDING_LABEL = "待重试（等待配置恢复）"


class _ChangeOwnerOptions(TypedDict, total=False):
    download_request_ids: list[int]
    request_owners: list[dict[str, Any]]


def _source_local_dir(strm_root: str, source: dict[str, str]) -> str:
    """返回与 STRM 目标生成规则一致的来源本地根目录。"""
    media_root = Path(strm_root).expanduser() / STRM_SUBDIR
    return str(_source_dir_path(media_root, source.get("rel_prefix") or ""))


def _normalize_selected_source_ids(value: Any) -> list[str]:
    """把来源选择收敛为稳定列表，兼容旧排队状态中的布尔值。"""
    if value is None or isinstance(value, bool):
        return []
    if isinstance(value, str):
        candidates = [value]
    else:
        try:
            candidates = list(value)
        except TypeError:
            candidates = [value]
    return list(dict.fromkeys(
        str(item or "").strip()
        for item in candidates
        if str(item or "").strip()
    ))


def _merge_notification_threads(*groups) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for group in groups:
        for raw in group or []:
            if not isinstance(raw, dict):
                continue
            topic = str(raw.get("topic") or "").strip().lower()
            thread_key = str(raw.get("thread_key") or "").strip()
            chat_id = str(raw.get("chat_id") or "").strip()
            if not topic or not thread_key:
                continue
            merged[(topic, thread_key, chat_id)] = {
                "topic": topic,
                "thread_key": thread_key,
                "task_id": str(raw.get("task_id") or "").strip(),
                "token": str(raw.get("token") or "").strip(),
                "chat_id": chat_id,
                "topic_enabled": bool(raw.get("topic_enabled", True)),
            }
    return list(merged.values())


def _request_ids(options: dict[str, Any]) -> list[int]:
    return [
        int(item) for item in (options.get("download_request_ids") or [])
        if str(item).isdigit()
    ]


def _update_strm_requests(options: dict[str, Any], **fields) -> None:
    owners = {int(owner["request_id"]): owner for owner in (options.get("download_request_owners") or [])}
    for request_id in _request_ids(options):
        owner = owners.get(request_id)
        if owner is None:
            # 历史内存入口仍可使用，但不能接管已进入新围栏的请求。
            legacy = strm_request_ownership_repo.current_strm_request_owners([request_id])
            if not legacy or int(legacy[0]["generation"]) != 0:
                continue
            owner = legacy[0]
        strm_request_ownership_repo.update_strm_request_state(
            owner, claimed_targets=options.get("strm_claimed_targets"), **fields
        )


def _strm_generation_partial(stats: dict) -> bool:
    return bool(stats.get("clean_skipped")) or any(
        int(stats.get(key, 0) or 0) > 0 for key in ("failed", "metadata_failed", "failure_ledger_failed")
    )


def _recovered_download_notification_scope(owners: list[dict[str, Any]]) -> dict[str, Any]:
    """冻结已领工作对应的下载代次和已送达的物理消息。"""
    if not owners or not get_bool("TG_NOTIFICATION_ENABLED") or not get_bool("GY_ORGANIZE_NOTIFY_ENABLED"):
        return {}
    from app.modules.telegram_download_lifecycle import _chat_id
    from app.modules.telegram_notification_center import get_notification_thread_snapshot

    receipts = {}
    for owner in owners:
        request_id = int(owner["request_id"])
        if not owner["generation"] or not owner["organize_task_id"]:
            continue
        try:
            row = download_requests_repo.get_download_request(request_id)
            chat_id = _chat_id(row) if row is not None else ""
            if not chat_id:
                continue
            snapshot = get_notification_thread_snapshot(
                f"download:{request_id}", topic="download", chat_id=chat_id,
            )
        except Exception as exc:
            logger.warning("STRM 恢复读取原下载消息失败 request=%s type=%s", request_id, type(exc).__name__)
            continue
        if snapshot is not None and (target := snapshot.original_edit_target) is not None:
            receipts[str(request_id)] = {
                "chat_id": chat_id, "outbox_id": target[0], "message_id": target[1],
                "generation": owner["generation"], "organize_task_id": owner["organize_task_id"],
            }
    if not receipts:
        return {}
    return {
        "download_request_ids": [int(request_id) for request_id in receipts],
        "original_download_edits": receipts,
        "uses_default_notification_scope": False,
        "has_silent_notification_scope": True,
    }


def _refresh_notification_label(refresh: dict) -> str:
    if not refresh:
        return "未启用或无目标"
    labels = []
    for name, status in refresh.items():
        value = {
            True: "请求已受理",
            False: "失败",
            "failed": "失败",
            "success": "请求已受理",
            "partial": "部分失败（请手动刷新）",
            "queued": "已排队",
            "pending": _REFRESH_PENDING_LABEL,
            "skipped": "已跳过",
        }.get(status, str(status or "未知"))
        labels.append(f"{name} {value}")
    return " / ".join(labels)


def _run_notification_side_effect(label: str, action: Callable[[], None]) -> None:
    """通知是业务终态后的附属效果，失败不得反向改写 STRM 结果。"""
    try:
        action()
    except Exception as exc:
        logger.error(
            "STRM 通知副作用失败 stage=%s type=%s",
            label,
            type(exc).__name__,
            exc_info=True,
        )


def _publish_foreground_linked_notification_threads(
    options: dict[str, Any],
    *,
    strm_status: str,
    media_refresh: str,
    partial: bool = False,
    error: str = "",
    refresh_handoff: dict[str, Any] | None = None,
    raise_errors: bool = False,
    strm_run_id: int | None = None,
) -> bool:
    accepted = False
    # 人工确认是业务回执；关闭 TG 投递不能跳过其持久状态。
    from app.modules.organize_confirmations import update_confirmation_lifecycle_downstream

    for ref in _merge_notification_threads(options.get("notification_threads")):
        if str(ref.get("topic") or "") != "confirmation" or not ref.get("token"):
            continue
        scoped_status, scoped_partial, scoped_error = probe_downstream_state(
            ref, strm_status=strm_status, partial=partial, error=error,
        )
        accepted = update_confirmation_lifecycle_downstream(
            ref["token"], chat_id=str(ref.get("chat_id") or ""), strm_status=scoped_status,
            media_refresh=media_refresh, partial=scoped_partial, error=scoped_error,
            notify_enabled=options.get("notify_override") is not False and bool(ref.get("topic_enabled", True)),
            strm_run_id=strm_run_id,
        ) or accepted
    if options.get("notify_override") is False:
        return False
    try:
        from app.modules.telegram_download_lifecycle import publish_download_lifecycle

        original_edits = options.get("original_download_edits")
        for request_id in _request_ids(options):
            if original_edits is None:
                receipt = publish_download_lifecycle(request_id, media_refresh=media_refresh)
            else:
                original = original_edits.get(str(request_id))
                if (not original or not strm_run_id or not get_bool("TG_NOTIFICATION_ENABLED")
                        or not get_bool("GY_ORGANIZE_NOTIFY_ENABLED")):
                    continue
                receipt = publish_download_lifecycle(
                    request_id, media_refresh=media_refresh, expected_chat_id=original["chat_id"],
                    expected_edit_target=(original["outbox_id"], original["message_id"]),
                    expected_strm_receipt=(strm_run_id, original["generation"], original["organize_task_id"]),
                )
            accepted = bool(receipt) or accepted
    except Exception as exc:
        if raise_errors:
            raise
        logger.warning(
            "STRM 更新下载事务通知失败 type=%s", type(exc).__name__
        )
    try:
        from app.modules.telegram_organize_lifecycle import (
            update_organize_lifecycle_downstream,
        )

        for ref in _merge_notification_threads(options.get("notification_threads")):
            if not ref.get("topic_enabled", True) or str(ref.get("topic") or "") != "organize":
                continue
            task_id = str(ref.get("task_id") or "").strip()
            if not task_id:
                continue
            scoped_status, scoped_partial, scoped_error = probe_downstream_state(
                ref, strm_status=strm_status, partial=partial, error=error,
            )
            accepted = bool(
                update_organize_lifecycle_downstream(
                    task_id,
                    chat_id=str(ref.get("chat_id") or ""),
                    strm_status=scoped_status,
                    media_refresh=media_refresh,
                    partial=scoped_partial,
                    error=scoped_error,
                    topic_enabled=bool(ref.get("topic_enabled", True)),
                    strm_run_id=strm_run_id,
                    **({"refresh_handoff": refresh_handoff} if refresh_handoff else {}),
                )
            ) or accepted
    except Exception as exc:
        if raise_errors:
            raise
        logger.warning(
            "STRM 更新整理事务通知失败 type=%s", type(exc).__name__
        )
    return accepted


def _publish_linked_notification_threads(
    options: dict[str, Any], *, strm_status: str, media_refresh: str,
    partial: bool = False, error: str = "",
    refresh_handoff: dict[str, Any] | None = None,
    raise_errors: bool = False,
    strm_run_id: int | None = None,
    refresh_projection: bool = False,
) -> bool:
    from app.modules.organize_confirmations import update_reorganized_confirmation_downstream

    corrections = options.get("correction_receipts")
    if corrections is None:
        # 创建 worker 失败或排队时关停，尚未领取工作，但本次接纳范围仍在。
        corrections = correction_strm_receipt_scopes(options.get("organize_changes") or [])
    for correction in corrections:
        try:
            update_reorganized_confirmation_downstream(
                correction, strm_status=strm_status, media_refresh=media_refresh, partial=partial,
                error="STRM 或媒体库刷新存在异常，请查看相应运行记录。" if error else "",
                strm_run_id=strm_run_id or 0, refresh_projection=refresh_projection,
            )
        except Exception:
            if raise_errors:
                raise
            logger.exception("STRM 更新纠正回执失败")
    accepted = False
    scopes = notification_scopes(options)
    for scope in scopes:
        # 合并后的错误文本不能泄漏其他父任务/私聊的路径或文件名。
        scoped_error = (
            "合并同步存在异常，请在 Web 运行记录中查看。"
            if error and (len(scopes) > 1 or options.get("has_silent_notification_scope")) else error
        )
        try:
            if scope.get("probe"):
                context = scope.get("context") or {}
                refs = context.get("notification_threads") or []
                confirmations = [ref for ref in refs if ref.get("topic") == "confirmation"]
                if confirmations:
                    # probe 静默分支也必须先进入同一确认领域入口；其它父线程仍用原发布器。
                    accepted = _publish_foreground_linked_notification_threads(
                        {"notification_threads": confirmations, "notify_override": scope.get("notify_override") is not False
                         and context.get("notify_enabled", True) and context.get("topic_enabled", True)},
                        strm_status=strm_status, media_refresh=media_refresh,
                        partial=partial, error=scoped_error, raise_errors=raise_errors,
                        strm_run_id=strm_run_id,
                    ) or accepted
                    refs = [ref for ref in refs if ref.get("topic") != "confirmation"]
                if refs or not confirmations:
                    accepted = publish_probe_scope({**scope, "context": {**context, "notification_threads": refs}},
                        strm_status=strm_status, media_refresh=media_refresh, partial=partial, error=scoped_error,
                        strm_run_id=strm_run_id) or accepted
            else:
                accepted = _publish_foreground_linked_notification_threads(
                    scope, strm_status=strm_status, media_refresh=media_refresh,
                    partial=partial, error=scoped_error, refresh_handoff=refresh_handoff, raise_errors=raise_errors,
                    strm_run_id=strm_run_id,
                ) or accepted
        except Exception as exc:
            if raise_errors:
                raise
            logger.warning("STRM 更新通知范围失败 type=%s", type(exc).__name__)
    return accepted


def _media_refresh_summary(events: dict[str, Any], baseline: dict[str, str] | None = None) -> dict[str, Any]:
    providers: dict[str, list[str]] = {}
    for provider, value in (baseline or {}).items():
        name = {"Jellyfin": "jellyfin", "Emby": "emby"}.get(provider, provider)
        providers[name] = [value]
    for event in events.values():
        for provider, outcome in event["providers"].items():
            providers.setdefault(provider, []).append(outcome["status"])
    statuses = [value for values in providers.values() for value in values]
    pending = bool(events) and (not statuses or any(value in {"pending", "queued"} for value in statuses))

    def status(values):
        if "partial" in values:
            return "partial"
        if "failed" in values:
            return "partial" if any(value != "failed" for value in values) else "failed"
        if "pending" in values:
            return "pending"
        if "queued" in values:
            return "queued"
        return "success" if "success" in values else "skipped"

    return {"status": status(statuses), "pending": pending,
            "providers": {{"jellyfin": "Jellyfin", "emby": "Emby"}.get(name, name): status(values)
                          for name, values in providers.items() if name != "媒体库" or "failed" in values}, "events": events}


def _update_strm_summary_refresh(
    run_id: int, trigger_type: str, chats: list[str], refresh: dict, *, strm_partial: bool,
) -> None:
    if not chats or not get_bool("STRM_NOTIFY_ENABLED"):
        return
    from app.modules.telegram_notification_center import (
        get_notification_thread_event,
        publish_notification_thread,
    )
    from app.modules.telegram_notification_policy import NotificationImportance, NotificationTopic

    failed = any(status in {"partial", "failed"} for status in refresh.values())
    label = _refresh_notification_label(refresh)
    key = f"strm-run:{run_id}:{trigger_type}"
    for chat in chats:
        event = get_notification_thread_event(key, topic=NotificationTopic.STRM, chat_id=chat)
        if event is None:
            if not failed:
                continue
            event = NotificationEvent(
                "", fields=(("触发方式", STRMScheduler._trigger_label(trigger_type)),), layout="relaxed",
            )
        fields = dict(event.fields)
        fields["媒体库刷新"] = label
        title = "⚠️ STRM 同步部分完成" if strm_partial else "✅ STRM 同步完成"
        if failed and not strm_partial:
            title = "⚠️ STRM 同步完成，媒体库刷新未完成"
        publish_notification_thread(
            key, replace(event, title=title, fields=tuple(fields.items()),
                         footer="请在刷新失败的媒体服务器中手动刷新媒体库。" if failed else ""),
            topic=NotificationTopic.STRM, chat_id=chat, deliver_now=False,
            importance=NotificationImportance.ERROR if failed or strm_partial else NotificationImportance.RESULT,
        )


def reconcile_strm_media_refresh_results() -> None:
    """沿现有消费者恢复原运行与回执；投影失败保留修订号，下轮只重做投影。"""
    from app.repositories.media_refresh_queue import (
        acknowledge_media_refresh_projections, pending_media_refresh_projections, media_refresh_projection_lock,
    )

    if not media_refresh_projection_lock.acquire(blocking=False):
        return
    try:
        projected = []
        for origin in pending_media_refresh_projections():
            try:
                if not origin["results"]:
                    projected.append((origin["run_id"], origin["revision"]))
                    continue
                if not any(event["providers"] for event in origin["results"].values()):
                    continue
                summary = _media_refresh_summary(origin["results"], origin.get("baseline"))
                with db.get_conn() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT * FROM task_runs WHERE id=? AND task_name=?", (origin["run_id"], TASK_NAME)).fetchone()
                    if row is None or row["status"] == "running":
                        continue
                    result = json.loads(row["result"] or "{}")
                    summary["events"] = {**result.get("media_refresh_results", {}).get("events", {}), **summary["events"]}
                    result["media_refresh_results"] = summary
                    result["media_refresh"] = summary["providers"]
                    result["refresh_pending"] = summary["pending"]
                    generation_status = "success" if row["status"] == "partial" and result.get("strm_partial") is False else row["status"]
                    conn.execute("UPDATE task_runs SET status=?,result=? WHERE id=?",
                                 (generation_status, json.dumps(result, ensure_ascii=False), origin["run_id"]))
                options = deepcopy(origin["options"])
                owners = {int(owner["request_id"]): owner for owner in options.get("download_request_owners") or []}
                for scope in options.get("notification_scopes") or []:
                    ids = scope.get("download_request_ids") or []
                    current = {int(owner["request_id"]): owner for owner in strm_request_ownership_repo.current_strm_request_owners(ids)}
                    scope["download_request_ids"] = [request_id for request_id in ids if current.get(int(request_id)) == owners.get(int(request_id))]
                completion = origin["completion"]
                failed = summary["status"] in {"failed", "partial"}
                error = completion.get("error") or ("媒体库刷新未完成，请在媒体服务器中手动刷新；已完成的 STRM 不受影响。" if failed else "")
                _publish_linked_notification_threads(
                    options, strm_status=completion["strm_status"], media_refresh=_refresh_notification_label(summary["providers"]),
                    partial=bool(completion.get("partial") or failed), error=error, raise_errors=True,
                    strm_run_id=origin["run_id"],
                    refresh_projection=True,
                )
                if not origin["outbox_pending"]:
                    if not summary["pending"]:
                        _update_strm_summary_refresh(
                            origin["run_id"], row["trigger_type"], result.get("strm_summary_chats", []),
                            summary["providers"], strm_partial=bool(completion.get("partial")),
                        )
                    projected.append((origin["run_id"], origin["revision"]))
            except Exception:
                logger.exception("媒体库刷新结果投影失败 run_id=%s，下轮仅重试投影", origin["run_id"])
        acknowledge_media_refresh_projections(projected)
    finally:
        media_refresh_projection_lock.release()


def _has_linked_notification_thread(options: dict[str, Any]) -> bool:
    return bool(
        _request_ids(options)
        or _merge_notification_threads(options.get("notification_threads"))
    )


def _merge_organize_changes(*groups) -> list[dict[str, Any]]:
    """排队合并时同 source/kind/file 以后到的最终快照为准。"""
    merged: dict[tuple[str, str, str], dict[str, Any]] = {}
    for group in groups:
        for raw in group or []:
            if not isinstance(raw, dict):
                continue
            source_id = str(raw.get("source_id") or "").strip()
            kind = str(raw.get("kind") or "video").strip().lower()
            file_id = str(raw.get("file_id") or "").strip()
            if not source_id or not file_id:
                continue
            merged[(source_id, kind, file_id)] = dict(raw)
    return list(merged.values())


def _organize_change_scope_key(
    change: object,
) -> tuple[str, str, str, str, str, str] | None:
    """返回用于判断通知归属的稳定变化键。"""
    if not isinstance(change, dict):
        return None
    source_id = str(change.get("source_id") or "").strip()
    kind = str(change.get("kind") or "video").strip().lower()
    file_id = str(change.get("file_id") or "").strip()
    if not source_id or not file_id:
        return None
    action = str(change.get("action") or "upsert").strip().lower()
    rel_dir = str(change.get("rel_dir") or "").strip().strip("/")
    name = str(change.get("name") or "").strip()
    return source_id, kind, file_id, action, rel_dir, name


def _claimed_changes_extend_notification_scope(
    requested_changes: Iterable[object] | None, claimed_changes: Iterable[object] | None,
) -> bool:
    """判断持久队列是否补入了不属于本次实时请求的变化。"""
    requested_keys = {
        key
        for item in (requested_changes or [])
        if (key := _organize_change_scope_key(item)) is not None
    }
    return any(
        (key := _organize_change_scope_key(item)) is not None
        and key not in requested_keys
        for item in (claimed_changes or [])
    )


class _ChangeTargetLeaseHeartbeat:
    """后台续租本轮领取的 STRM 变化目标，避免长任务租约过期后被重复消费。"""

    def __init__(self, claimed: list[dict], lease_seconds: int):
        self._claimed = [dict(item) for item in claimed]
        self._lease_seconds = max(30, (lease_seconds or 30))
        self._owner = str(self._claimed[0].get("lease_owner") or "") if self._claimed else ""
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not self._claimed or not self._owner:
            return
        self._thread = threading.Thread(
            target=self._run, name="strm-change-lease-heartbeat", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)
        self._thread = None

    def _run(self) -> None:
        interval = max(5.0, float(self._lease_seconds) / 3.0)
        while not self._stop.wait(interval):
            try:
                renewed = strm_repo.renew_strm_change_target_leases(
                    self._claimed, owner=self._owner, lease_seconds=self._lease_seconds
                )
                if renewed != len(self._claimed):
                    logger.warning(
                        "STRM 变化目标租约部分失效 renewed=%s claimed=%s",
                        renewed, len(self._claimed),
                    )
                    return
            except Exception:
                logger.exception("续租 STRM 变化目标失败")


class STRMScheduler:
    """STRM 定时扫描调度器。"""

    def __init__(self):
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._run_released_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._worker: Optional[threading.Thread] = None
        self._run_lock = STRM_OPERATION_LOCK
        self._state_lock = threading.Lock()
        self._admission_lock = threading.Lock()
        self._running = False
        self._current_trigger = ""
        self._next_run: Optional[datetime] = None
        self._loaded_cron = ""
        self._run_options: dict[str, Any] = {}
        self._pending_organize_options: dict[str, Any] | None = None
        self._pending_organize_deadline: float | None = None
        self._pending_thread: Optional[threading.Thread] = None
        self._progress = dict(_IDLE_PROGRESS)
        self._source_runtime: list[dict] = []

    def start(self) -> None:
        """启动调度检查线程。重复调用安全。"""
        with self._admission_lock:
            if self._thread and self._thread.is_alive():
                return
            pending_thread = self._pending_thread
            if pending_thread and pending_thread.is_alive():
                logger.warning("STRM 排队线程仍在停止中，暂缓重新启动调度器")
                return
            worker = self._worker
            if worker and worker.is_alive():
                logger.warning("STRM 工作线程仍在停止中，暂缓重新启动调度器")
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop, name="strm-scheduler", daemon=True
            )
            self._thread.start()
        self._recover_change_queue()
        self._recover_notification_outbox()
        from app.modules.organize_probe_worker import get_organize_probe_worker
        from app.modules.strm_metadata_worker import get_strm_metadata_worker

        get_strm_metadata_worker().start()
        get_organize_probe_worker().start()
        logger.info("STRM 调度器已启动")

    @staticmethod
    def _recover_notification_outbox() -> None:
        """恢复订阅事务 outbox；Telegram 投递队列由统一通知中心恢复。"""
        try:
            from app.modules.media_subscription_notifications import (
                recover_media_subscription_notifications,
            )

            recover_media_subscription_notifications()
        except Exception:
            logger.exception("恢复媒体订阅通知投递队列失败")

    def _recover_change_queue(self) -> None:
        """启动时恢复上次进程中断遗留的变化目标，避免变化永久卡在队列里。"""
        try:
            recovered = strm_repo.recover_stale_strm_change_targets()
            pending = strm_repo.count_pending_strm_change_targets()
        except Exception:
            logger.exception("恢复 STRM 变化目标队列失败")
            return
        if recovered:
            logger.warning("已恢复中断的 STRM 变化目标 count=%s", recovered)
        if not pending:
            return
        logger.info("检测到待同步 STRM 变化目标 count=%s，已排队恢复执行", pending)
        try:
            delay = strm_repo.seconds_until_next_strm_change_target()
            self._schedule_persisted_change_queue(delay)
        except Exception:
            logger.exception("恢复 STRM 变化目标触发失败")

    def _schedule_persisted_change_queue(
        self, delay_seconds: float | None = None,
    ) -> dict:
        """静默排队持久变化目标；内部等待不受实时 debounce 的 120 秒上限约束。"""
        if delay_seconds is None:
            delay_seconds = strm_repo.seconds_until_next_strm_change_target()
        if delay_seconds is None:
            return {"ok": True, "queued": False, "message": "没有待同步 STRM 变化目标"}
        try:
            delay = max(0.0, float(delay_seconds or 0.0))
        except (TypeError, ValueError, OverflowError):
            delay = 0.0
        with self._admission_lock:
            if self._stop_event.is_set():
                return {"ok": False, "error": "STRM 调度器正在停止"}
            with self._state_lock:
                if self._pending_organize_options:
                    return {
                        "ok": True, "queued": True,
                        "message": "已有整理联动批次将排空持久变化目标",
                    }
            return self._queue_organize_trigger(
                {
                    "notify_override": False,
                    "detail_notify_override": False,
                    "media_server_refresh_override": None,
                    "download_request_ids": [],
                    "organize_changes": [],
                    "force_full": False,
                    # 即使因时钟粒度提前醒来且尚无可领取目标，也只能 no-op，
                    # 绝不能把队列恢复降级成一次无关的全量扫描。
                    "sync_mode": "fast",
                    "chat_ids": [],
                    "uses_default_notification_scope": False,
                    "has_silent_notification_scope": True,
                    "persisted_queue_only": True,
                },
                debounce_seconds=delay,
            )

    def _drain_persisted_change_queue(self) -> None:
        """调度循环兜底接管持久队列，覆盖瞬时线程创建失败等内存调度中断。"""
        if self._stop_event.is_set():
            return
        with self._state_lock:
            if self._running or self._pending_organize_options:
                return
            worker = self._worker
            if worker and worker.is_alive():
                return
        delay = strm_repo.seconds_until_next_strm_change_target()
        if delay is None:
            return
        result = self._schedule_persisted_change_queue(delay)
        if not result.get("ok"):
            logger.warning(
                "STRM 持久变化队列兜底排队失败 error=%s",
                result.get("error") or "unknown",
            )

    def stop(self, timeout: float = 30.0) -> bool:
        """请求调度线程退出并等待收尾；返回全部依赖 worker 是否已退出。"""
        deadline = monotonic() + max(0.0, float(timeout or 0.0))

        def remaining() -> float:
            return max(0.0, deadline - monotonic())

        def join_thread(thread: threading.Thread | None) -> bool:
            if thread and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=remaining())
            return thread is None or not thread.is_alive()

        with self._admission_lock:
            self._stop_event.set()
            self._wake_event.set()
            self._run_released_event.set()
        thread = self._thread
        scheduler_stopped = join_thread(thread)
        if scheduler_stopped:
            self._thread = None
        pending_thread = self._pending_thread
        pending_stopped = join_thread(pending_thread)
        if pending_stopped:
            self._pending_thread = None
        worker = self._worker
        worker_stopped = join_thread(worker)
        if worker_stopped:
            self._worker = None
        else:
            logger.warning(
                "STRM 工作线程未能在关闭超时内结束 trigger=%s",
                self._current_trigger,
            )
        from app.modules.organize_probe_worker import get_organize_probe_worker
        from app.modules.strm_metadata_worker import get_strm_metadata_worker

        probe_stopped = get_organize_probe_worker().stop(timeout=remaining())
        metadata_stopped = get_strm_metadata_worker().stop(timeout=remaining())
        return all((
            scheduler_stopped, pending_stopped, worker_stopped,
            probe_stopped, metadata_stopped,
        ))

    def reload(self) -> None:
        """唤醒调度器；保留同一计划已算定的触发时间。"""
        enabled = get_bool("STRM_SCHEDULE_ENABLED", False)
        cron_expr = get("STRM_SCHEDULE_CRON", DEFAULT_SCHEDULE_CRON).strip()
        with self._state_lock:
            if not enabled or self._loaded_cron != cron_expr:
                self._next_run = None
                self._loaded_cron = ""
        self._wake_event.set()

    def _start_locked_worker(
        self, trigger_type: str, options: dict[str, Any]
    ) -> dict:
        run_id: int = 0
        try:
            run_id = db.add_task_run(TASK_NAME, trigger_type)
            with self._state_lock:
                self._running = True
                self._current_trigger = trigger_type
                self._run_options = {**options, "run_id": run_id}
                self._progress = dict(_IDLE_PROGRESS)
                self._source_runtime.clear()
            _update_strm_requests(
                options, strm_run_id=run_id, strm_status="running", strm_error="", strm_finished_at=None
            )
            worker = threading.Thread(
                target=self._execute_locked,
                args=(trigger_type, run_id),
                name=f"strm-sync-{trigger_type}",
                daemon=False,
            )
            with self._state_lock:
                self._worker = worker
            worker.start()
        except Exception:
            logger.exception("启动 STRM 同步线程失败 trigger=%s", trigger_type)
            with self._state_lock:
                self._worker = None
                self._running = False
                self._current_trigger = ""
                self._run_options = {}
            self._run_lock.release()
            self._run_released_event.set()
            if run_id:
                try:
                    db.finish_task_run(run_id, "failed", error="STRM 同步任务启动失败")
                except Exception:
                    logger.exception("保存 STRM 启动失败状态异常 run_id=%s", run_id)
            try:
                _update_strm_requests(
                    options, strm_status="failed", strm_error="STRM 同步任务启动失败",
                    strm_finished_at=db.now(),
                )
                _publish_linked_notification_threads(
                    options,
                    strm_status="启动失败",
                    media_refresh="未触发",
                    partial=True,
                    error="STRM 同步任务启动失败",
                    strm_run_id=run_id or None,
                )
            except Exception:
                logger.exception("更新 STRM 启动失败关联状态异常 run_id=%s", run_id)
            return {"ok": False, "error": "STRM 同步任务启动失败"}
        return {"ok": True, "message": "STRM 同步任务已启动", "run_id": run_id}

    def _wait_and_run_pending_organize(self) -> None:
        while not self._stop_event.is_set():
            with self._state_lock:
                deadline = self._pending_organize_deadline
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining > 0:
                    # 短轮询允许后续整理触发重置 quiet window，同时保持 stop 响应。
                    self._stop_event.wait(timeout=min(remaining, 0.25))
                    continue
            if not self._run_lock.acquire(blocking=False):
                # 通常由本调度器释放锁时直接唤醒；保留低频兜底，兼容测试、
                # 运维工具或其他进程内调用方直接操作共享锁的场景。
                self._run_released_event.wait(timeout=0.5)
                self._run_released_event.clear()
                continue
            with self._admission_lock:
                if self._stop_event.is_set():
                    self._run_lock.release()
                    break
                with self._state_lock:
                    # 获取执行锁期间可能又来了人工确认；重新检查延后截止时间。
                    deadline = self._pending_organize_deadline
                    if deadline is not None and deadline > monotonic():
                        self._run_lock.release()
                        continue
                    options = self._pending_organize_options
                    self._pending_organize_options = None
                    self._pending_organize_deadline = None
                    self._pending_thread = None
                if options is None:
                    self._run_lock.release()
                    return
                result = self._start_locked_worker("organize", options)
            logger.info("执行排队的整理联动 STRM: %s", result)
            return
        with self._state_lock:
            cancelled_options = dict(self._pending_organize_options or {})
            cancelled = bool(cancelled_options)
            self._pending_organize_options = None
            self._pending_organize_deadline = None
            self._pending_thread = None
        if cancelled:
            _update_strm_requests(
                cancelled_options, strm_status="stopped",
                strm_error="服务停止，排队中的 STRM 联动已取消",
                strm_finished_at=db.now(),
            )
            _publish_linked_notification_threads(
                cancelled_options,
                strm_status="已停止",
                media_refresh="未触发",
                partial=True,
                error="服务停止，排队中的 STRM 联动已取消",
            )
            logger.warning("应用停止，已取消尚未执行的整理联动 STRM")

    def _queue_organize_trigger(
        self, options: dict[str, Any], *, debounce_seconds: float = 0.0,
        reset_deadline: bool = False,
    ) -> dict:
        options = dict(options)
        options["notification_scopes"] = notification_scopes(options)
        with self._state_lock:
            existing = dict(self._pending_organize_options or {})
            # 内部持久队列 waiter 只是一个无通知、无变化清单的定时占位符。
            # 新的实时整理到达时应替换它，而不是把 silent 范围并入用户通知。
            pending = (
                {}
                if existing.get("persisted_queue_only")
                and not options.get("persisted_queue_only")
                else existing
            )
            for key, value in options.items():
                if key in {"notify_override", "detail_notify_override"}:
                    if key not in pending:
                        pending[key] = value
                    else:
                        current = pending.get(key)
                        pending[key] = (
                            True if True in {current, value}
                            else None if current is None or value is None
                            else False
                        )
                    continue
                if value is None:
                    continue
                if key in {"download_request_ids", "chat_ids"}:
                    pending[key] = list(dict.fromkeys([
                        *list(pending.get(key) or []), *list(value or []),
                    ]))
                elif key == "download_request_owners":
                    merged = {int(owner["request_id"]): owner for owner in (pending.get(key) or [])}
                    merged.update({int(owner["request_id"]): owner for owner in value or []})
                    pending[key] = list(merged.values())
                elif key in {
                    "uses_default_notification_scope", "has_silent_notification_scope",
                }:
                    pending[key] = bool(pending.get(key)) or bool(value)
                elif key == "organize_changes":
                    pending[key] = _merge_organize_changes(
                        pending.get(key), value
                    )
                elif key == "notification_threads":
                    pending[key] = _merge_notification_threads(
                        pending.get(key), value
                    )
                elif key == "notification_scopes":
                    pending[key] = merge_notification_scopes(pending.get(key), value)
                elif key == "media_server_refresh_override":
                    # 合并后的路径无法再分辨各请求归属，任一关闭都不得扩大刷新范围。
                    pending[key] = pending.get(key) is not False and bool(value)
                elif key == "force_full":
                    pending[key] = bool(pending.get(key)) or bool(value)
                elif key == "sync_mode":
                    current_mode = str(pending.get(key) or "auto")
                    incoming_mode = str(value or "auto")
                    pending[key] = (
                        "full" if "full" in {current_mode, incoming_mode}
                        else incoming_mode
                    )
                elif key == "selected_source_ids":
                    incoming_ids = _normalize_selected_source_ids(value)
                    if key not in pending:
                        pending[key] = incoming_ids
                    else:
                        current_ids = _normalize_selected_source_ids(pending.get(key))
                        # 空列表表示“不限定来源”；任一批次不限定时，合并任务也必须
                        # 覆盖全部来源，不能错误缩窄到另一批次的局部范围。
                        pending[key] = (
                            list(dict.fromkeys([*current_ids, *incoming_ids]))
                            if current_ids and incoming_ids else []
                        )
                else:
                    pending[key] = bool(value)
            try:
                quiet_seconds = max(0.0, float(debounce_seconds or 0.0))
            except (TypeError, ValueError, OverflowError):
                quiet_seconds = 0.0
            if quiet_seconds > 0:
                changes = list(pending.get("organize_changes") or [])
                if changes:
                    expected = len(strm_repo.group_changes_by_target(changes))
                    try:
                        updated = strm_repo.reschedule_strm_change_targets(
                            changes, not_before_seconds=quiet_seconds,
                        )
                    except Exception:
                        logger.exception("重置 STRM 合并批次持久截止时间失败")
                        return {
                            "ok": False,
                            "error": "STRM 合并批次截止时间持久化失败",
                        }
                    if updated < expected:
                        logger.error(
                            "重置 STRM 合并批次截止时间不完整 updated=%s expected=%s",
                            updated, expected,
                        )
                        return {
                            "ok": False,
                            "error": "STRM 合并批次截止时间持久化不完整",
                        }
                self._pending_organize_deadline = monotonic() + quiet_seconds
            elif reset_deadline:
                self._pending_organize_deadline = monotonic()
            self._pending_organize_options = pending
            _update_strm_requests(
                pending, strm_status="queued", strm_error="", strm_finished_at=None
            )
            waiter = self._pending_thread
            if waiter is None or not waiter.is_alive():
                waiter = threading.Thread(
                    target=self._wait_and_run_pending_organize,
                    name="strm-sync-organize-waiter",
                    daemon=True,
                )
                self._pending_thread = waiter
                try:
                    waiter.start()
                except Exception:
                    self._pending_thread = None
                    self._pending_organize_options = None
                    self._pending_organize_deadline = None
                    _update_strm_requests(
                        pending, strm_status="failed", strm_error="STRM 整理联动排队失败",
                        strm_finished_at=db.now(),
                    )
                    _publish_linked_notification_threads(
                        pending,
                        strm_status="排队失败",
                        media_refresh="未触发",
                        partial=True,
                        error="STRM 整理联动排队失败",
                    )
                    logger.exception("启动整理联动 STRM 等待线程失败")
                    return {"ok": False, "error": "STRM 整理联动排队失败"}
        message = "STRM 整理联动已排队，将在当前操作结束后执行"
        if quiet_seconds > 0:
            message = (
                f"STRM 整理联动已合并排队，将在 {quiet_seconds:g} 秒无新增整理后执行"
            )
        return {"ok": True, "queued": True, "message": message}

    def trigger(self, trigger_type: str = "manual", *,
                notify_override: bool | None = None,
                detail_notify_override: bool | None = None,
                media_server_refresh_override: bool | None = None,
                on_progress=None,
                download_request_ids: list[int] | None = None,
                notification_threads: list[dict[str, Any]] | None = None,
                organize_changes: list[dict[str, Any]] | None = None,
                force_full: bool = False,
                sync_mode: str = "auto",
                selected_source_ids: list[str] | None = None,
                chat_id: str = "",
                debounce_seconds: float = 0.0) -> dict:
        """异步触发一次任务；整理联动在忙时合并排队，其余触发保持拒绝。"""
        with self._admission_lock:
            if self._stop_event.is_set():
                return {"ok": False, "error": "STRM 调度器正在停止"}
            normalized_mode = (sync_mode or "auto").strip().lower()
            if normalized_mode not in {"auto", "fast", "full"}:
                return {"ok": False, "error": "STRM 同步模式无效"}
            if force_full:
                normalized_mode = "full"
            try:
                quiet_seconds = max(0.0, min(float(debounce_seconds or 0.0), 120.0))
            except (TypeError, ValueError, OverflowError):
                quiet_seconds = 0.0
            with self._state_lock:
                pending_snapshot = dict(self._pending_organize_options or {})
                has_pending_organize = bool(pending_snapshot)
                pending_is_persisted_queue = bool(
                    pending_snapshot.get("persisted_queue_only")
                )
            selected_ids = _normalize_selected_source_ids(selected_source_ids)
            resolved_chat_id = (chat_id or "").strip()
            notification_scope_enabled = (
                notify_override is not False
                or (
                    trigger_type == "organize"
                    and detail_notify_override is not False
                )
            )
            options = {
                "notify_override": notify_override,
                "detail_notify_override": detail_notify_override,
                "media_server_refresh_override": media_server_refresh_override,
                "on_progress": on_progress,
                "download_request_ids": list(download_request_ids or []),
                "notification_threads": _merge_notification_threads(notification_threads),
                "organize_changes": _merge_organize_changes(organize_changes),
                "force_full": force_full,
                "sync_mode": normalized_mode,
                "selected_source_ids": selected_ids,
                "chat_ids": (
                    [resolved_chat_id]
                    if resolved_chat_id and notification_scope_enabled else []
                ),
                "uses_default_notification_scope": (
                    notification_scope_enabled and not resolved_chat_id
                ),
                "has_silent_notification_scope": not notification_scope_enabled,
                "persisted_queue_only": False,
            }
            options["notification_scopes"] = notification_scopes(options)
            # 先持久化再触发：进程在排队或执行中崩溃时，变化目标仍可恢复。
            persist_not_before: float | None = 0.0
            if trigger_type == "organize":
                if quiet_seconds > 0:
                    persist_not_before = quiet_seconds
                elif has_pending_organize and not pending_is_persisted_queue:
                    # 无 debounce 的后续触发加入现有静默批次时，不得把持久截止时间提前。
                    persist_not_before = None
            request_owners: list[dict[str, Any]] = []
            owner_kwargs: _ChangeOwnerOptions = (
                {"download_request_ids": download_request_ids, "request_owners": request_owners}
                if download_request_ids else {}
            )
            if not self._persist_change_targets(
                options.get("organize_changes"), not_before_seconds=persist_not_before, **owner_kwargs,
            ):
                return {"ok": False, "error": "STRM 变化目标持久化失败，已取消同步"}
            options["download_request_owners"] = request_owners
            if trigger_type == "organize" and (
                quiet_seconds > 0 or has_pending_organize
            ):
                options.pop("on_progress", None)
                return self._queue_organize_trigger(
                    options,
                    debounce_seconds=quiet_seconds,
                    reset_deadline=(
                        has_pending_organize
                        and pending_is_persisted_queue
                        and quiet_seconds <= 0
                    ),
                )
            if not self._run_lock.acquire(blocking=False):
                if trigger_type == "organize":
                    options.pop("on_progress", None)
                    return self._queue_organize_trigger(options)
                return {"ok": False, "error": "STRM 同步任务正在运行"}
            return self._start_locked_worker(trigger_type, options)

    def run_blocking(
        self,
        trigger_type: str = "manual",
        *,
        on_progress=None,
        on_run_started: Callable[[int], object] | None = None,
        organize_changes: list[dict[str, Any]] | None = None,
        force_full: bool = False,
        sync_mode: str = "auto",
    ) -> dict:
        """同步执行一次，主要用于测试/CLI。"""
        with self._admission_lock:
            if self._stop_event.is_set():
                return {"ok": False, "error": "STRM 调度器正在停止"}
            normalized_changes = _merge_organize_changes(organize_changes)
            if not self._persist_change_targets(normalized_changes):
                return {"ok": False, "error": "STRM 变化目标持久化失败，已取消同步"}
            if not self._run_lock.acquire(blocking=False):
                return {"ok": False, "error": "STRM 同步任务正在运行"}
            normalized_mode = (sync_mode or "auto").strip().lower()
            if normalized_mode not in {"auto", "fast", "full"}:
                self._run_lock.release()
                return {"ok": False, "error": "STRM 同步模式无效"}
            if force_full:
                normalized_mode = "full"
            try:
                run_id = db.add_task_run(TASK_NAME, trigger_type)
            except Exception as exc:
                self._run_lock.release()
                self._run_released_event.set()
                logger.exception("创建 STRM 同步运行记录失败 trigger=%s", trigger_type)
                return {"ok": False, "error": str(exc)}
            with self._state_lock:
                self._running = True
                self._current_trigger = trigger_type
                self._progress = dict(_IDLE_PROGRESS)
                self._source_runtime.clear()
                self._run_options = {
                    "run_id": run_id,
                    "on_progress": on_progress,
                    "organize_changes": normalized_changes,
                    "force_full": force_full,
                    "sync_mode": normalized_mode,
                }
                # CLI/TG 同步执行也纳入 stop() 的工作线程追踪，避免应用
                # 关闭时只等待 scheduler 自建线程而漏掉调用方线程。
                self._worker = threading.current_thread()
        if on_run_started is not None:
            try:
                on_run_started(run_id)
            except Exception as exc:
                logger.warning("STRM 运行回执关联失败 run_id=%s type=%s", run_id, type(exc).__name__)
        return self._execute_locked(trigger_type, run_id)

    def _persist_change_targets(
        self, organize_changes: Iterable[object] | None, *, not_before_seconds: float | None = 0.0,
        download_request_ids: Iterable[int | str] | None = None,
        request_owners: list[dict[str, Any]] | None = None,
    ) -> bool:
        """把整理变化写入唯一权威队列；失败时必须阻断同步，避免事件只存在内存。"""
        if not organize_changes and not download_request_ids:
            return True
        try:
            if download_request_ids:
                _count, owners = strm_repo.enqueue_strm_change_targets(
                    organize_changes, not_before_seconds=not_before_seconds,
                    download_request_ids=download_request_ids, with_owners=True,
                )
                if request_owners is not None:
                    request_owners.extend(owners)
            else:
                strm_repo.enqueue_strm_change_targets(
                    organize_changes, not_before_seconds=not_before_seconds,
                )
            return True
        except Exception:
            logger.exception("登记 STRM 变化目标队列失败")
            return False

    def _claim_change_targets(self, trigger_type: str, sync_mode: str = "auto", *, source_ids: set[str] | None = None) -> list[dict]:
        """整理联动运行前领取到期目标；领取失败不得降级为空队列继续执行。"""
        if trigger_type != "organize" and sync_mode != "fast":
            return []
        lease_seconds = max(30, get_int("STRM_CHANGE_LEASE_SECONDS", 900))
        return strm_repo.claim_strm_change_targets(
            owner=f"strm-sync-{threading.get_ident()}",
            lease_seconds=lease_seconds,
            source_ids=source_ids,
        )

    def _settle_change_targets(
        self, claimed: list[dict], outcome: str, *, error: str = "",
        empty_retry_delay: float = 0.0,
    ) -> None:
        """按运行结果收敛变化目标；owner/代次栅栏阻止迟到 worker 覆盖新状态。"""
        rows = [dict(item) for item in claimed if item.get("id")]
        requeued = 0
        try:
            if outcome == "stopped":
                if rows:
                    strm_repo.release_strm_change_targets(
                        rows, reason="服务停止，STRM 变化目标已退回队列"
                    )
                return
            if outcome == "failed" and rows:
                for item in rows:
                    state = strm_repo.fail_strm_change_target(
                        int(item["id"]),
                        expected_owner=str(item.get("lease_owner") or ""),
                        expected_lease_generation=int(item.get("lease_generation") or 0),
                        error=error,
                    )
                    if state == "stale":
                        logger.warning("忽略迟到的 STRM 失败结算 target=%s", item["id"])
            elif rows:
                for item in rows:
                    state = strm_repo.complete_strm_change_target(
                        int(item["id"]),
                        expected_owner=str(item.get("lease_owner") or ""),
                        expected_lease_generation=int(item.get("lease_generation") or 0),
                    )
                    if state == "queued":
                        requeued += 1
                    elif state == "stale":
                        logger.warning("忽略迟到的 STRM 完成结算 target=%s", item["id"])
        except Exception:
            logger.exception("更新 STRM 变化目标状态失败")
            return
        if not self._stop_event.is_set():
            try:
                delay = strm_repo.seconds_until_next_strm_change_target()
                if delay is not None:
                    if not rows and delay <= 0:
                        try:
                            delay = max(0.0, float(empty_retry_delay or 0.0))
                        except (TypeError, ValueError, OverflowError):
                            delay = 0.0
                    logger.info(
                        "仍有 STRM 变化目标，已安排下一轮 delay=%.1fs dirty_requeued=%s",
                        delay, requeued,
                    )
                    self._schedule_persisted_change_queue(delay)
            except Exception:
                logger.exception("重新排队 STRM 变化目标触发失败")

    def status(self) -> dict:
        """返回调度器状态和最近运行记录。"""
        enabled = get_bool("STRM_SCHEDULE_ENABLED", False)
        cron_expr = get("STRM_SCHEDULE_CRON", DEFAULT_SCHEDULE_CRON).strip()
        error = self.validate_config()
        next_run = next_cron_run(cron_expr)
        if enabled and next_run is None and not error:
            error = INVALID_CRON
        last = db.get_last_task_run(TASK_NAME)
        with self._state_lock:
            running = self._running
            current_run_id = int(self._run_options.get("run_id") or 0)
            current_trigger = self._current_trigger
            progress = dict(self._progress)
            source_runtime = [dict(row) for row in self._source_runtime]
            pending_options = dict(self._pending_organize_options or {})
            pending_organize = bool(pending_options)
            pending_change_count = len(
                _merge_organize_changes(pending_options.get("organize_changes"))
            )
            pending_request_count = len(
                list(pending_options.get("download_request_ids") or [])
            )
            pending_chat_count = len(list(pending_options.get("chat_ids") or []))
        try:
            from app.modules.strm_metadata_worker import get_strm_metadata_worker

            metadata_queue = get_strm_metadata_worker().status()
        except Exception as exc:
            log_throttled(
                logger, logging.WARNING, "strm-metadata-queue-status",
                "读取 STRM 元数据队列状态失败 type=%s", type(exc).__name__,
            )
            metadata_queue = strm_repo.count_strm_metadata_jobs()
        try:
            from app.modules.organize_probe_worker import get_organize_probe_worker

            organize_probe_queue = get_organize_probe_worker().status()
        except Exception as exc:
            log_throttled(
                logger, logging.WARNING, "organize-probe-queue-status",
                "读取整理媒体规格补全队列状态失败 type=%s", type(exc).__name__,
            )
            organize_probe_queue = organize_probe_repo.count_organize_probe_jobs()
        return {
            "enabled": enabled,
            "cron": cron_expr,
            "sources": self._source_dirs(),
            "metadata_enabled": get_bool("STRM_METADATA_ENABLED", False),
            "cron_valid": next_run is not None,
            "config_error": error,
            "running": running,
            "current_run_id": current_run_id,
            "current_trigger": current_trigger,
            "pending_organize": pending_organize,
            "pending_organize_changes": pending_change_count,
            "pending_organize_requests": pending_request_count,
            "pending_organize_chats": pending_chat_count,
            "progress": progress,
            "source_runtime": source_runtime,
            "metadata_queue": metadata_queue,
            "organize_probe_queue": organize_probe_queue,
            "next_run": next_run.strftime("%Y-%m-%d %H:%M:%S") if enabled and not error and next_run else "",
            "last_run": self.run_record(last),
        }

    def active_progress(self) -> dict:
        """读取当前进程的实时进度，供 Telegram 状态查询复用。"""
        with self._state_lock:
            return dict(self._progress) if self._running else {}

    def _set_progress(
        self, stage: str, completed: int, total: int, detail: str, *, prior_scan_pages: int = 0,
    ) -> None:
        with self._state_lock:
            last_pages = int(self._progress.get("scan_pages", 0))
            if stage == "scan_pages":
                if (
                    not self._running or self._progress["stage"] != "scan"
                    or type(completed) is not int or completed < 0 or total != 0
                    or detail not in STRM_SCAN_PROGRESS_LABELS
                ):
                    return
                # 对外回调仍按来源计数，运行快照累计已结束来源的页数。
                pages = prior_scan_pages + completed
                if pages < last_pages or (
                    self._progress.get("scan_pages") == pages and self._progress["detail"] == detail
                ):
                    return
                self._progress.update(scan_pages=pages, detail=detail)
            else:
                total = max(1, (total or 0))
                completed = max(0, min((completed or 0), total))
                self._progress = {
                    "stage": stage, "completed": completed, "total": total,
                    "percent": int(completed * 100 / total), "detail": (detail or ""),
                }
                if stage == "scan" and (pages := max(prior_scan_pages, last_pages)):
                    self._progress["scan_pages"] = pages
            callback = self._run_options.get("on_progress")
        if callable(callback):
            try:
                callback(stage, completed, total, detail)
            except Exception as exc:
                log_throttled(
                    logger, logging.WARNING, f"strm-progress-callback:{stage}:{type(exc).__name__}",
                    "STRM 外部进度回调失败 stage=%s type=%s",
                    stage, type(exc).__name__,
                )

    @staticmethod
    def validate_config() -> str:
        """验证运行所需配置，返回错误文字或空字符串。"""
        sources = STRMScheduler._source_dirs()
        root = get("STRM_ROOT", "").strip()
        base_url = get("GY_STRM_BASE_URL", "").strip()
        retirements = db.list_strm_retired_sources()
        if not sources and not retirements:
            return "未配置光鸭 STRM 源目录"
        if sources and not root:
            return "未配置 STRM 本地根目录"
        if sources and not base_url:
            return "未配置 STRM 播放服务地址"
        try:
            validate_strm_extensions(STRMScheduler._video_exts(), STRMScheduler._metadata_exts())
        except ValueError as exc:
            return str(exc)
        return ""

    @staticmethod
    def _empty_stats() -> dict:
        return {
            "total": 0, "generated": 0, "created": 0, "updated": 0,
            "skipped": 0, "failed": 0,
            "metadata_total": 0, "metadata_generated": 0,
            "metadata_queued": 0, "metadata_queue_failed": 0,
            "metadata_queue_cancelled": 0,
            "metadata_skipped": 0, "metadata_failed": 0,
            "metadata_cleaned": 0,
            "cleaned": 0, "clean_skipped": False,
            "empty_dirs_cleaned": 0, "directories": 0, "scan_entries": 0,
            "scanned_files": 0,
            "directory_requests": 0, "scan_pages": 0, "read_retries": 0,
            "rate_limit_retries": 0, "read_failures": 0,
            "read_wait_seconds": 0.0, "read_wait_max_seconds": 0.0,
            "read_wait_count": 0,
            "request_p50_ms": 0.0, "request_p95_ms": 0.0,
            "request_p99_ms": 0.0,
            "scan_workers_configured": 0, "scan_workers_peak": 0,
            "scan_queue_peak": 0, "verify_workers_configured": 0,
            "verified_candidates": 0, "verify_prefiltered": 0,
            "scan_elapsed_seconds": 0.0, "generate_elapsed_seconds": 0.0,
            "metadata_elapsed_seconds": 0.0, "cleanup_elapsed_seconds": 0.0,
            "refresh_elapsed_seconds": 0.0,
            "failure_resolve_batches": 0,
            "failure_resolve_elapsed_seconds": 0.0,
            "failure_ledger_failed": 0,
            "incremental_parent_batches": 0,
            "incremental_parent_batch_files": 0,
            "incremental_parent_batch_fallbacks": 0,
            "incremental_parent_batch_rechecks": 0,
            "incremental_parent_batch_elapsed_seconds": 0.0,
            "incremental_file_info_requests": 0,
            "error_samples": [], "changes": [], "omitted_count": 0,
            "changed_strm_paths": [], "changed_dirs": [], "changed_overflow_dirs": [],
            "changed_paths_omitted": 0,
            "retired_sources": 0, "retired_blocked": 0, "recovery_pending": 0,
        }

    @staticmethod
    def _merge_source_stats(aggregate: dict, current: dict, source_name: str) -> None:
        # 先收敛本来源的真实变化路径，供后续精准媒体库刷新使用。
        finalize_changed_paths(current)
        for key in list(aggregate):
            if key in {
                "error_samples", "changes", "omitted_count",
                "changed_strm_paths", "changed_dirs", "changed_overflow_dirs",
                "retired_sources", "retired_blocked",
            }:
                continue
            value = current.get(key, 0) or 0
            if key == "clean_skipped":
                aggregate[key] = bool(aggregate[key]) or bool(
                    value and not current.get("stopped")
                )
                continue
            if key in {
                "request_p50_ms", "request_p95_ms", "request_p99_ms",
                "scan_workers_configured", "scan_workers_peak", "scan_queue_peak",
                "verify_workers_configured", "read_wait_max_seconds",
            }:
                aggregate[key] = max(float(aggregate[key]), float(value))
                if key.startswith("scan_") or key.endswith("_configured"):
                    aggregate[key] = int(aggregate[key])
                continue
            aggregate[key] += (
                float(value) if key.endswith("_seconds") else int(value)
            )
        remaining = max(0, 5000 - len(aggregate["changes"]))
        current_changes = current.get("changes") or []
        aggregate["changes"].extend(current_changes[:remaining])
        aggregate["omitted_count"] += int(current.get("omitted_count", 0) or 0)
        aggregate["omitted_count"] += max(0, len(current_changes) - remaining)
        aggregate["changed_strm_paths"] = list(dict.fromkeys([
            *aggregate.get("changed_strm_paths", []),
            *current.get("changed_strm_paths", []),
        ]))
        aggregate["changed_dirs"] = list(dict.fromkeys([
            *aggregate.get("changed_dirs", []),
            *current.get("changed_dirs", []),
        ]))
        aggregate["changed_overflow_dirs"] = list(dict.fromkeys([
            *aggregate.get("changed_overflow_dirs", []),
            *current.get("changed_overflow_dirs", []),
        ]))
        for sample in current.get("error_samples") or []:
            if sample == ROUND_CLEANUP_BLOCKED_REASON and sample in aggregate["error_samples"]:
                continue  # 整轮保护说明已记录一次，来源前缀不能把它变成重复错误。
            text = f"{source_name}/{sample}"
            if text not in aggregate["error_samples"] and len(aggregate["error_samples"]) < 3:
                aggregate["error_samples"].append(text)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self._tick()
            except Exception as exc:
                log_throttled(
                    logger, logging.ERROR, f"strm-scheduler:{type(exc).__name__}",
                    "STRM 调度检查异常 type=%s", type(exc).__name__,
                )
            try:
                self._drain_notification_outbox()
            except Exception as exc:
                log_throttled(
                    logger, logging.WARNING, f"organize-outbox:{type(exc).__name__}",
                    "整理通知补发检查失败 type=%s", type(exc).__name__,
                )
            try:
                self._drain_persisted_change_queue()
            except Exception as exc:
                log_throttled(
                    logger, logging.WARNING,
                    f"strm-change-queue-drain:{type(exc).__name__}",
                    "STRM 持久变化队列兜底检查失败 type=%s", type(exc).__name__,
                )
            self._wake_event.wait(timeout=10)
            self._wake_event.clear()

    @staticmethod
    def _drain_notification_outbox() -> None:
        """把到期订阅事务事件可靠移交给统一 Telegram 通知中心。"""
        try:
            from app.modules.media_subscription_notifications import (
                drain_media_subscription_notifications,
            )

            drain_media_subscription_notifications(limit=20)
        except Exception as exc:
            log_throttled(
                logger, logging.WARNING,
                f"media-subscription-outbox:{type(exc).__name__}",
                "媒体订阅通知补发检查失败 type=%s", type(exc).__name__,
            )

    def _tick(self) -> None:
        if not get_bool("STRM_SCHEDULE_ENABLED", False):
            with self._state_lock:
                self._next_run = None
                self._loaded_cron = ""
            return
        cron_expr = get("STRM_SCHEDULE_CRON", DEFAULT_SCHEDULE_CRON).strip()
        now = datetime.now()
        next_run = next_cron_run(cron_expr, now)
        error = self.validate_config() if next_run else INVALID_CRON
        if error:
            log_throttled(
                logger, logging.WARNING, f"strm-schedule-config:{error}",
                "STRM 定时任务配置无效: %s", error,
            )
            return
        with self._state_lock:
            if self._next_run is None or self._loaded_cron != cron_expr:
                self._next_run = next_run
                self._loaded_cron = cron_expr
                logger.info("STRM 下次定时扫描: %s", next_run)
            due = self._next_run is not None and now >= self._next_run
            if due:
                self._next_run = next_run
        if due:
            result = self.trigger("cron")
            if not result.get("ok"):
                logger.warning(result.get("error", "STRM 定时任务触发失败"))

    def _refresh_overflow_sink(self, strm_root: str | None = None):
        """同一冻结策略用于索引提交、溢出批次与旧路径恢复，不读取后续轮次。"""
        with self._state_lock:
            options = dict(self._run_options)
            request_owners = deepcopy(options.get("download_request_owners"))
        enabled = options.get("media_server_refresh_override")
        root = get("STRM_ROOT", "") if strm_root is None else strm_root
        return strm_repo.StrmRefreshPolicy(
            media_root=str((Path(root).expanduser() / STRM_SUBDIR).resolve()),
            enabled=True if enabled is None else bool(enabled),
            request_owners=request_owners,
        ).with_current_targets()

    def _run_incremental_sources(
        self,
        sources: list[dict[str, str]],
        changes: list[dict[str, Any]],
        *,
        base_url: str,
        strm_root: str,
        exts: set[str],
        metadata_exts: set[str],
        threshold: int,
        refresh_policy: strm_repo.StrmRefreshPolicy,
        calibrate_retirements: bool,
    ) -> tuple[dict, list[dict], bool, str]:
        """运行可信整理清单；返回 aggregate/source_results/stopped/fallback_reason。"""
        source_ids = {source["id"] for source in sources}
        grouped: dict[str, list[dict]] = {}
        for item in changes:
            if not isinstance(item, dict):
                continue
            source_id = str(item.get("source_id") or "")
            if source_id not in source_ids:
                continue
            if str(item.get("kind") or "video").lower() == "metadata":
                if not metadata_exts:
                    continue
                if str(item.get("action") or "upsert").lower() == "upsert":
                    name = str(item.get("name") or "")
                    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                    if ext not in metadata_exts:
                        continue
            grouped.setdefault(source_id, []).append(item)
        if not grouped:
            stats = self._empty_stats()
            stats["fatal_incremental_error"] = True
            with self._state_lock:
                for row in self._source_runtime:
                    row["status"] = "failed"
            return stats, [], False, "整理目标未唯一匹配已配置 STRM 来源"
        if calibrate_retirements and db.list_strm_retired_sources():
            return self._empty_stats(), [], False, "存在待清理的已移除 STRM 来源"
        aggregate = self._empty_stats()
        source_results: list[dict] = []
        stopped = False
        for source_index, source in enumerate(sources):
            source_changes = grouped.get(source["id"], [])
            if not source_changes:
                with self._state_lock:
                    self._source_runtime[source_index]["status"] = "skipped"
                continue
            if self._stop_event.is_set():
                stopped = True
                break
            with self._state_lock:
                self._source_runtime[source_index]["status"] = "running"

            def source_progress(stage, completed, total, detail):
                if stage != "complete":
                    self._set_progress(stage, completed, total, detail)

            current = sync_strm_incremental(
                source_dir_id=source["id"],
                changes=source_changes,
                base_url=base_url,
                strm_root=strm_root,
                video_exts=exts,
                skip_threshold_mb=threshold,
                rel_prefix=(source.get("rel_prefix") or ""),
                metadata_exts=metadata_exts,
                source_name=source["name"],
                on_progress=source_progress,
                should_stop=self._stop_event.is_set,
                on_refresh_paths=refresh_policy,
                refresh_policy=refresh_policy,
            )
            completed_count = sum(int(current.get(key, 0) or 0) for key in (
                "generated", "skipped", "failed", "metadata_generated",
                "metadata_queued", "metadata_skipped", "metadata_failed",
            ))
            total_count = int(current.get("total", 0) or 0) + int(
                current.get("metadata_total", 0) or 0
            )
            stopped = bool(current.get("stopped"))
            fallback_reason = str(current.get("fallback_reason") or "")
            fallback_required = bool(
                current.get("fallback_required")
                or int(current.get("failed", 0) or 0)
                or int(current.get("metadata_failed", 0) or 0)
            )
            source_partial = fallback_required or bool(current.get("failure_ledger_failed"))
            with self._state_lock:
                self._source_runtime[source_index].update({
                    "status": "stopped" if stopped else (
                        "partial" if source_partial else "completed"
                    ),
                    "completed": completed_count,
                    "total": total_count,
                })
            source_results.append({
                "id": source["id"], "name": source["name"],
                "local_dir": _source_local_dir(strm_root, source),
                "stats": current,
            })
            self._merge_source_stats(aggregate, current, source["name"])
            if stopped:
                break
            if fallback_required:
                return aggregate, source_results, False, (
                    fallback_reason or "精准增量未能安全完成"
                )
        return aggregate, source_results, stopped, ""

    def _run_full_sources(
        self,
        sources: list[dict[str, str]],
        *,
        base_url: str,
        strm_root: str,
        exts: set[str],
        metadata_exts: set[str],
        threshold: int,
        active_ids_complete: bool = True,
        refresh_policy: strm_repo.StrmRefreshPolicy | None = None,
    ) -> tuple[dict, list[dict], bool]:
        """执行全量来源扫描；局部来源模式禁止把未选来源判为退役。"""
        sources = sources.copy()
        refresh_policy = refresh_policy or self._refresh_overflow_sink(strm_root)
        aggregate = self._empty_stats()
        source_results: list[dict] = []
        _configured, source_error = configured_strm_source_plans()
        if not sources and active_ids_complete:
            from app.modules.strm import parse_strm_sources

            # 移除最后一个来源仍须消费退役记录。只有合法空配置可作为
            # 完整的空活跃集合；坏 JSON 或局部来源集不能解锁删除。
            configured, empty_error = parse_strm_sources(
                get("GY_STRM_SOURCE_DIRS", ""), require_nonempty=False,
            )
            if not configured and not empty_error:
                source_error = ""
        round_cleanup_safe = not source_error and (
            bool(sources) or (active_ids_complete and not _configured)
        )
        stopped = self._stop_event.is_set()
        prior_scan_pages = 0

        for source_index, source in enumerate(sources):
            if self._stop_event.is_set():
                stopped = True
                round_cleanup_safe = False
                break
            with self._state_lock:
                self._source_runtime[source_index]["status"] = "running"

            def source_progress(stage, completed, total, detail):
                if stage != "complete":
                    self._set_progress(stage, completed, total, detail, prior_scan_pages=prior_scan_pages)

            source_cleanup_actions: list = []
            current = sync_strm(
                source_dir_id=source["id"],
                base_url=base_url,
                strm_root=strm_root,
                video_exts=exts,
                skip_threshold_mb=threshold,
                rel_prefix=(source.get("rel_prefix") or ""),
                metadata_exts=metadata_exts,
                clean_invalid=False,
                clean_empty_dirs=False,
                deferred_cleanup_actions=source_cleanup_actions,
                source_name=source["name"],
                on_progress=source_progress,
                should_stop=self._stop_event.is_set,
                on_refresh_paths=refresh_policy,
                refresh_policy=refresh_policy,
            )
            prior_scan_pages += int(current.get("scan_pages") or 0)
            if adopted_prefix := current.get("adopted_prefix"):
                source = {**source, "rel_prefix": adopted_prefix}
                sources[source_index] = source
            completed_count = sum(int(current.get(key, 0) or 0) for key in (
                "generated", "skipped", "failed", "metadata_generated",
                "metadata_queued", "metadata_skipped", "metadata_failed",
            ))
            total_count = int(current.get("total", 0) or 0) + int(
                current.get("metadata_total", 0) or 0
            )
            source_stopped = bool(current.get("stopped"))
            source_partial = bool(
                int(current.get("failed", 0) or 0)
                or int(current.get("metadata_failed", 0) or 0)
                or int(current.get("failure_ledger_failed", 0) or 0)
                or current.get("scan_errors")
                or current.get("scan_incomplete")
                or (current.get("clean_skipped") and not source_stopped)
            )
            if source_stopped or source_partial:
                round_cleanup_safe = False
            with self._state_lock:
                self._source_runtime[source_index].update({
                    "status": "stopped" if source_stopped else (
                        "partial" if source_partial else "completed"
                    ),
                    "completed": completed_count,
                    "total": total_count,
                })
            source_results.append({
                "id": source["id"], "name": source["name"],
                "local_dir": _source_local_dir(strm_root, source),
                "stats": current,
                "_cleanup_actions": source_cleanup_actions,
                "_source_index": source_index,
            })
            stopped = source_stopped
            if stopped:
                break

        if len(source_results) != len(sources):
            round_cleanup_safe = False
        if self._stop_event.is_set():
            stopped = True
            round_cleanup_safe = False

        scans_safe = round_cleanup_safe
        retirement: dict[str, Any] = {
            "sources": 0, "blocked": 0, "cleaned": 0,
            "empty_dirs_cleaned": 0, "removed_paths": [],
            "removed_dir_paths": [], "errors": [], "stopped": False,
            "empty_dir_roots": [],
        }
        if round_cleanup_safe:
            self._set_progress("cleanup", 0, max(1, len(source_results)), "提交整轮安全清理")
            for cleanup_index, result in enumerate(source_results, start=1):
                current = result["stats"]
                try:
                    for action in result.pop("_cleanup_actions", []):
                        action()
                except Exception as exc:
                    current["clean_skipped"] = True
                    sample = f"整轮清理提交失败（{type(exc).__name__}）"
                    samples = current.setdefault("error_samples", [])
                    if sample not in samples and len(samples) < 3:
                        samples.append(sample)
                    logger.exception(
                        "STRM 整轮清理提交失败 source=%s", result["id"]
                    )
                if current.get("stopped"):
                    stopped = True
                if current.get("clean_skipped"):
                    round_cleanup_safe = False
                    with self._state_lock:
                        self._source_runtime[result["_source_index"]]["status"] = (
                            "stopped" if current.get("stopped") else "partial"
                        )
                self._set_progress(
                    "cleanup", cleanup_index, len(source_results),
                    f"已清理 {cleanup_index}/{len(source_results)} 个来源",
                )
                if stopped:
                    # 延后清理也可能遇到 outbox 持久化失败；必须进入停止
                    # 收尾的 persist-only 重试，不能走正常即时消费路径。
                    round_cleanup_safe = False
                    break

        if round_cleanup_safe and active_ids_complete:
            self._set_progress("retirement", 0, 1, "清理已移除的 STRM 来源")
            retirement = clean_retired_strm_sources(
                {source["id"] for source in sources},
                should_stop=self._stop_event.is_set,
                active_ids_complete=True,
                clean_empty_dirs=False,
                refresh_policy=refresh_policy,
            )
            if retirement.get("stopped"):
                stopped = True
                round_cleanup_safe = False
            if retirement.get("blocked"):
                round_cleanup_safe = False
            self._set_progress("retirement", 1, 1, "清理已移除的 STRM 来源")

        if not round_cleanup_safe:
            aggregate["clean_skipped"] = True
        if not scans_safe:
            cleanup_reason = ROUND_CLEANUP_BLOCKED_REASON
            if cleanup_reason not in aggregate["error_samples"]:
                aggregate["error_samples"].append(cleanup_reason)
            for result in source_results:
                result.pop("_cleanup_actions", None)
                result.pop("_source_index", None)
                current = result["stats"]
                current["clean_skipped"] = True
                samples = current.setdefault("error_samples", [])
                if cleanup_reason not in samples and len(samples) < 3:
                    samples.append(cleanup_reason)

        for result in source_results:
            self._merge_source_stats(aggregate, result["stats"], result["name"])
            result.pop("_cleanup_actions", None)
            result.pop("_source_index", None)

        aggregate["retired_sources"] = int(retirement.get("sources", 0) or 0)
        aggregate["retired_blocked"] = int(retirement.get("blocked", 0) or 0)
        aggregate["cleaned"] += int(retirement.get("cleaned", 0) or 0)
        aggregate["empty_dirs_cleaned"] += int(
            retirement.get("empty_dirs_cleaned", 0) or 0
        )
        if retirement.get("blocked"):
            aggregate["clean_skipped"] = True
            aggregate["error_samples"].extend(list(retirement.get("errors") or [])[:3])
        for path in retirement.get("removed_paths", []):
            append_change(aggregate, relative_change("removed", path, strm_root or "/"))
            aggregate["changed_strm_paths"].append(str(path))
        for path in retirement.get("removed_dir_paths", []):
            append_change(aggregate, relative_change("removed_dir", path, strm_root or "/"))

        if round_cleanup_safe:
            reconcile_historical_strm(
                strm_root, base_url, sources, aggregate, all_sources=active_ids_complete,
                should_stop=self._stop_event.is_set, on_refresh_paths=refresh_policy,
            )
            if aggregate.get("clean_skipped"):
                round_cleanup_safe = False
            if aggregate.get("stopped"):
                stopped = True

        cleanup_roots: list[Path] = []
        if round_cleanup_safe and strm_root:
            current_root = Path(strm_root).expanduser().resolve(strict=False)
            if active_ids_complete:
                cleanup_roots.append(current_root / STRM_SUBDIR)
            else:
                cleanup_roots.extend(
                    Path(_source_local_dir(str(current_root), source)) for source in sources
                )
        if round_cleanup_safe and active_ids_complete:
            cleanup_roots.extend(
                Path(item) for item in retirement.get("empty_dir_roots", []) if str(item)
            )
        unique_cleanup_roots: list[Path] = []
        seen_cleanup_roots: set[str] = set()
        for root in cleanup_roots:
            normalized = os.path.abspath(root.expanduser())
            if normalized in seen_cleanup_roots:
                continue
            seen_cleanup_roots.add(normalized)
            unique_cleanup_roots.append(Path(normalized))
        if round_cleanup_safe and unique_cleanup_roots and not self._stop_event.is_set():
            cleanup_started = monotonic()
            for cleanup_root in unique_cleanup_roots:
                empty_cleanup = clean_empty_strm_dirs(
                    strm_root,
                    should_stop=self._stop_event.is_set,
                    owned_root=cleanup_root,
                )
                aggregate["empty_dirs_cleaned"] += int(
                    empty_cleanup.get("empty_dirs_cleaned", 0) or 0
                )
                for path in empty_cleanup.get("removed_dir_paths", []):
                    append_change(
                        aggregate, relative_change("removed_dir", path, strm_root or "/")
                    )
                if empty_cleanup.get("stopped"):
                    stopped = True
                    aggregate["clean_skipped"] = True
                    break
            aggregate["cleanup_elapsed_seconds"] += max(
                0.0, monotonic() - cleanup_started
            )
        return aggregate, source_results, stopped

    def _execute_locked(self, trigger_type: str, run_id: int) -> dict:
        options = dict(self._run_options)
        initial_corrections = correction_strm_receipt_scopes(options.get("organize_changes") or [])
        options["correction_receipts"] = initial_corrections
        request_ids = _request_ids(options)
        claimed_targets: list[dict] = []
        lease_heartbeat: _ChangeTargetLeaseHeartbeat | None = None
        started = datetime.now()
        try:
            if options.get("media_server_refresh_override") is None:
                # 重启恢复没有内存 override；仅整理队列继承整理开关，人工/定时同步独立。
                options["media_server_refresh_override"] = (
                    trigger_type != "organize" or get_bool("GY_ORGANIZE_EMBY_REFRESH")
                )
                with self._state_lock:
                    self._run_options["media_server_refresh_override"] = options["media_server_refresh_override"]
            _update_strm_requests(
                options, strm_run_id=run_id, strm_status="running",
                strm_error="", strm_finished_at=None,
            )
            # 保留早期失败的运行登记。实际领取后再用权威变化替换纠正关联。
            from app.repositories.media_refresh_queue import register_media_refresh_handoff

            register_media_refresh_handoff([], run_id=run_id, options={
                "notification_scopes": notification_scopes(options),
                "download_request_owners": options.get("download_request_owners") or [],
                "correction_receipts": initial_corrections,
            })
            error = self.validate_config()
            if error:
                raise ValueError(error)
            configured_sources = self._source_dirs()
            selected_source_ids = set(_normalize_selected_source_ids(
                options.get("selected_source_ids")
            ))
            scoped_sources = bool(selected_source_ids)
            organize_changes = _merge_organize_changes(options.get("organize_changes"))
            retired_ids = (
                db.get_retired_strm_source_ids() - {source["id"] for source in configured_sources}
                if organize_changes else set()
            )
            if trigger_type == "organize":
                selected_source_ids -= retired_ids
            sources = (
                [
                    source for source in configured_sources
                    if (source.get("id") or "") in selected_source_ids
                ]
                if scoped_sources else configured_sources
            )
            if selected_source_ids and len(sources) != len(selected_source_ids):
                raise ValueError("选定的 STRM 来源已变化，请重新预检")
            base_url = get("GY_STRM_BASE_URL").strip()
            strm_root = get("STRM_ROOT").strip()
            exts = self._video_exts()
            metadata_exts = self._metadata_exts()
            threshold = get_int("STRM_SKIP_THRESHOLD_MB", DEFAULT_STRM_SKIP_THRESHOLD_MB)
            logger.info(
                "STRM 任务开始 trigger=%s sources=%s scoped=%s root=%s retirements=%s",
                trigger_type, len(sources), scoped_sources, strm_root,
                len(db.list_strm_retired_sources()),
            )
            aggregate = self._empty_stats()
            source_results = []
            with self._state_lock:
                self._source_runtime = [
                    {
                        "id": source["id"], "name": source["name"],
                        "status": "pending", "completed": 0, "total": 0,
                    }
                    for source in sources
                ]

            mode = "full"
            fallback_used = False
            fallback_reason = ""
            incremental_stats: dict | None = None
            requested_mode = str(options.get("sync_mode") or "auto").strip().lower()
            if trigger_type == "cron":
                requested_mode = "full"
            if bool(options.get("force_full")):
                requested_mode = "full"
            source_ids = {source["id"] for source in sources}
            remaining_changes = [item for item in organize_changes if item.get("source_id") not in retired_ids]
            retired_only = bool(organize_changes) and not remaining_changes
            organize_changes = remaining_changes
            # 持久队列是唯一权威来源：内存清单只是本轮的快捷路径，
            # 领取结果会补齐上一次进程中断或失败重试遗留的变化目标。
            claimed_targets = self._claim_change_targets(trigger_type, requested_mode, source_ids=source_ids)
            options["strm_claimed_targets"] = claimed_targets
            recovered_owners = strm_request_ownership_repo.request_owners_for_work(
                "change", [item["id"] for item in claimed_targets if item.get("id")],
                claimed_targets=claimed_targets,
            )
            if recovered_owners:
                owners = {int(owner["request_id"]): owner for owner in (options.get("download_request_owners") or [])}
                owners.update({int(owner["request_id"]): owner for owner in recovered_owners})
                options["download_request_owners"] = list(owners.values())
                options["download_request_ids"] = list(dict.fromkeys([*request_ids, *owners]))
                request_ids = _request_ids(options)
                with self._state_lock:
                    self._run_options["download_request_owners"] = list(owners.values())
                _update_strm_requests(options, strm_run_id=run_id, strm_status="running", strm_error="", strm_finished_at=None)
            if claimed_targets:
                lease_heartbeat = _ChangeTargetLeaseHeartbeat(
                    claimed_targets, max(30, get_int("STRM_CHANGE_LEASE_SECONDS", 900))
                )
                lease_heartbeat.start()
                claimed_changes = [
                    change
                    for target in claimed_targets
                    for change in (target.get("changes") or [])
                ]
                options["notification_scopes"] = merge_notification_scopes(
                    notification_scopes(options), probe_scopes_from_changes(claimed_changes),
                )
                if options.get("persisted_queue_only"):
                    recovered_scope = _recovered_download_notification_scope(recovered_owners)
                    if recovered_scope:
                        options["notification_scopes"].append(recovered_scope)
                if _claimed_changes_extend_notification_scope(
                    organize_changes, claimed_changes,
                ):
                    # 持久队列中额外领取的目标可能来自重启恢复或旧失败重试，
                    # 已无法证明属于本次通知会话；合并后只能发送脱敏汇总。
                    options["has_silent_notification_scope"] = True
                organize_changes = _merge_organize_changes(
                    organize_changes, claimed_changes,
                )
            # 持久变化替换内存中的旧快照。延迟刷新继续使用实际运行的相同关联。
            options["correction_receipts"] = correction_strm_receipt_scopes(
                organize_changes, source_ids=source_ids,
            )
            if options["correction_receipts"] != initial_corrections:
                register_media_refresh_handoff([], run_id=run_id, options={
                    "notification_scopes": notification_scopes(options),
                    "download_request_owners": options.get("download_request_owners") or [],
                    "correction_receipts": options["correction_receipts"],
                })
            refresh_policy = replace(self._refresh_overflow_sink(strm_root), run_id=run_id)
            use_incremental = bool(
                (trigger_type == "organize" or requested_mode == "fast")
                and organize_changes
                and requested_mode != "full"
            )
            skip_empty = requested_mode == "fast" or (
                retired_only and trigger_type == "organize" and requested_mode == "auto"
            )
            if not organize_changes and skip_empty:
                mode = "fast_noop"
                stopped = False
                with self._state_lock:
                    for row in self._source_runtime:
                        row["status"] = "skipped"
                self._set_progress("complete", 1, 1, "没有待处理的增量变化")
            elif use_incremental:
                aggregate, source_results, stopped, fallback_reason = (
                    self._run_incremental_sources(
                        sources,
                        organize_changes,
                        base_url=base_url,
                        strm_root=strm_root,
                        exts=exts,
                        metadata_exts=metadata_exts,
                        threshold=threshold,
                        refresh_policy=refresh_policy,
                        calibrate_retirements=requested_mode != "fast" and not scoped_sources,
                    )
                )
                mode = "fast" if requested_mode == "fast" else "incremental"
                if (
                    fallback_reason
                    and not stopped
                    and aggregate.get("fatal_incremental_error")
                ):
                    raise RuntimeError(
                        f"STRM 整理联动配置错误：{fallback_reason}"
                    )
                if fallback_reason and not stopped:
                    if requested_mode == "fast":
                        # 快速同步必须保持“只处理可信变化”的边界；遇到远端
                        # 快照不一致时退回队列并提示用户执行完整校准，不能在
                        # 未二次确认的情况下自动扩大为全量扫描和失效清理。
                        mode = "fast_partial"
                        aggregate["clean_skipped"] = True
                        logger.warning(
                            "STRM 快速同步需要完整校准 trigger=%s reason=%s",
                            trigger_type,
                            fallback_reason,
                        )
                    else:
                        incremental_stats = aggregate
                        fallback_used = True
                        mode = "full_fallback"
                        logger.warning(
                            "STRM 精准增量回退全量 trigger=%s reason=%s",
                            trigger_type,
                            fallback_reason,
                        )
                        with self._state_lock:
                            for row in self._source_runtime:
                                row.update({
                                    "status": "pending", "completed": 0, "total": 0,
                                })
                        aggregate, source_results, stopped = self._run_full_sources(
                            sources,
                            base_url=base_url,
                            strm_root=strm_root,
                            exts=exts,
                            metadata_exts=metadata_exts,
                            threshold=threshold,
                            active_ids_complete=not scoped_sources,
                            refresh_policy=refresh_policy,
                        )
                        # 两阶段实际发出的云端读取都纳入观测；文件扫描结果仍以全量阶段为准。
                        for key in (
                            "directory_requests", "scan_pages", "read_retries",
                            "rate_limit_retries", "read_failures", "read_wait_count",
                        ):
                            aggregate[key] += int(incremental_stats.get(key, 0) or 0)
                        aggregate["read_wait_seconds"] += float(
                            incremental_stats.get("read_wait_seconds", 0) or 0
                        )
                        aggregate["read_wait_max_seconds"] = max(
                            aggregate["read_wait_max_seconds"],
                            float(incremental_stats.get("read_wait_max_seconds", 0) or 0),
                        )
                        # 增量阶段已经真实落盘的变化仍计入最终通知与刷新判断；
                        # 全量阶段负责重新核验和补齐，不重复累加扫描总量。
                        for key in (
                            "generated", "created", "updated",
                            "metadata_generated", "cleaned",
                            "metadata_cleaned", "empty_dirs_cleaned",
                        ):
                            aggregate[key] += int(incremental_stats.get(key, 0) or 0)
                        prior_changes = list(incremental_stats.get("changes") or [])
                        full_changes = list(aggregate.get("changes") or [])
                        remaining = max(0, 5000 - len(prior_changes))
                        aggregate["changes"] = prior_changes + full_changes[:remaining]
                        aggregate["omitted_count"] += int(
                            incremental_stats.get("omitted_count", 0) or 0
                        ) + max(0, len(full_changes) - remaining)
                        # 增量阶段真实落盘的路径必须保留：全量复核会把它们标记
                        # 为跳过而不再记录，否则精准媒体库刷新会漏掉这些目录。
                        aggregate["changed_strm_paths"] = list(dict.fromkeys([
                            *incremental_stats.get("changed_strm_paths", []),
                            *aggregate.get("changed_strm_paths", []),
                        ]))
                        aggregate["changed_dirs"] = list(dict.fromkeys([
                            *incremental_stats.get("changed_dirs", []),
                            *aggregate.get("changed_dirs", []),
                        ]))
            else:
                aggregate, source_results, stopped = self._run_full_sources(
                    sources,
                    base_url=base_url,
                    strm_root=strm_root,
                    exts=exts,
                    metadata_exts=metadata_exts,
                    threshold=threshold,
                    active_ids_complete=not scoped_sources,
                    refresh_policy=refresh_policy,
                )

            settled_corrections = correction_strm_receipt_scopes(
                organize_changes, source_ids={source["id"] for source in source_results},
            ) if options["correction_receipts"] else []
            if settled_corrections != options["correction_receipts"]:
                # 快速同步可在某一来源遇到错误提前退出。未执行来源不接收本轮回执。
                options["correction_receipts"] = settled_corrections
                register_media_refresh_handoff([], run_id=run_id, options={
                    "notification_scopes": notification_scopes(options),
                    "download_request_owners": options.get("download_request_owners") or [],
                    "correction_receipts": settled_corrections,
                })
            if (mode in {"full", "full_fallback"} and source_results and not stopped
                    and not self._stop_event.is_set() and not _strm_generation_partial(aggregate)):
                # 来源在退役校准前重新启用时，由成功的活跃全量校准核验旧指针。
                with db.get_conn() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    complete_reorganized_strm_retirements(conn, (source["id"] for source in source_results), reactivated=True)
            has_changes = bool(
                aggregate.get("changed_strm_paths") or aggregate.get("changed_dirs")
            )
            if stopped or self._stop_event.is_set():
                media_refresh = {}
                if has_changes:
                    media_refresh = self._refresh_media_servers(
                        refresh_policy=refresh_policy,
                        changed_paths=list(aggregate.get("changed_strm_paths") or []),
                        changed_dirs=list(aggregate.get("changed_dirs") or []),
                        persist_only=True,
                        run_id=run_id, notification_options=options,
                    )
                with self._state_lock:
                    for row in self._source_runtime:
                        if row.get("status") == "pending":
                            row["status"] = "skipped"
                for key in (
                    "scan_elapsed_seconds", "generate_elapsed_seconds",
                    "metadata_elapsed_seconds", "cleanup_elapsed_seconds",
                    "read_wait_seconds", "read_wait_max_seconds",
                    "failure_resolve_elapsed_seconds", "refresh_elapsed_seconds",
                ):
                    aggregate[key] = round(float(aggregate.get(key, 0.0) or 0.0), 3)
                elapsed = round((datetime.now() - started).total_seconds(), 1)
                result = {
                    "stats": aggregate, "sources": source_results,
                    "media_refresh": media_refresh, "elapsed_seconds": elapsed,
                    "source_runtime": [dict(row) for row in self._source_runtime],
                    "mode": mode,
                    "fallback_used": fallback_used,
                    "fallback_reason": fallback_reason,
                }
                db.finish_task_run(
                    run_id, "skipped", result=json.dumps(result, ensure_ascii=False)
                )
                _update_strm_requests(
                    options, strm_status="stopped",
                    strm_error="服务停止，STRM 同步已安全中止",
                    strm_finished_at=db.now(),
                )
                _publish_linked_notification_threads(
                    options,
                    strm_status="已停止",
                    media_refresh="已保留，重启后重试" if media_refresh else "未触发",
                    partial=True,
                    error="服务停止，STRM 同步已安全中止；变化目标已保留，重启后可继续处理",
                    strm_run_id=run_id,
                )
                self._complete_refresh_handoff(run_id, strm_status="已停止", partial=True,
                    error="服务停止，STRM 同步已安全中止")
                self._set_progress("stopped", 1, 1, "同步已停止")
                if lease_heartbeat:
                    lease_heartbeat.stop()
                    lease_heartbeat = None
                self._settle_change_targets(claimed_targets, "stopped")
                return {"ok": True, "stopped": True, **result}

            for key in (
                "scan_elapsed_seconds", "generate_elapsed_seconds",
                "metadata_elapsed_seconds", "cleanup_elapsed_seconds",
                "read_wait_seconds", "read_wait_max_seconds",
                "failure_resolve_elapsed_seconds", "refresh_elapsed_seconds",
            ):
                aggregate[key] = round(float(aggregate.get(key, 0.0) or 0.0), 3)
            stats = aggregate
            self._set_progress("refresh", 0, 1, "提交媒体库刷新")
            refresh_started = monotonic()
            refresh_entries: list[dict[str, Any]] = []
            media_refresh = self._refresh_media_servers(
                refresh_policy=refresh_policy,
                has_changes=has_changes,
                changed_paths=list(stats.get("changed_strm_paths") or []),
                changed_dirs=list(stats.get("changed_dirs") or []),
                immediate=trigger_type in {"manual", "telegram"},
                handoff_entries=refresh_entries,
                run_id=run_id, notification_options=options,
            )
            stats["refresh_elapsed_seconds"] = round(
                max(0.0, monotonic() - refresh_started), 3
            )
            self._set_progress("refresh", 1, 1, "媒体库刷新已提交")
            self._set_progress("complete", 1, 1, "同步完成")
            with self._state_lock:
                stats["organize_followup_queued"] = bool(
                    self._pending_organize_options and not self._stop_event.is_set()
                )
            elapsed = round((datetime.now() - started).total_seconds(), 1)
            result = {
                "stats": stats,
                "sources": source_results,
                "media_refresh": media_refresh,
                "elapsed_seconds": elapsed,
                "source_runtime": [dict(row) for row in self._source_runtime],
                "mode": mode,
                "base_url": base_url.rstrip("/"),
                "fallback_used": fallback_used,
                "fallback_reason": fallback_reason,
            }
            strm_partial = _strm_generation_partial(stats)
            refresh_pending = any(
                value in {False, "failed", "pending"} for value in media_refresh.values()
            ) or strm_request_ownership_repo.has_pending_strm_request_refresh(options.get("download_request_owners"))
            partial = (strm_partial or refresh_pending)
            result["strm_partial"] = strm_partial
            result["refresh_pending"] = refresh_pending
            partial_error = (
                "STRM 同步部分完成，请查看运行记录"
                if strm_partial
                else "STRM 已完成，媒体库刷新等待后台重试"
                if refresh_pending
                else ""
            )
            terminal_status = "partial" if partial else "completed"
            foreground_scopes = self._foreground_notification_scopes(options)
            # 冻结原卡收件人。精简模式可以略过成功首报，终态失败仍应送达原会话。
            saved_result = result
            if trigger_type != "telegram" and get_bool("STRM_NOTIFY_ENABLED") and get_bool("TG_NOTIFICATION_ENABLED"):
                chats = [scope["summary_chat"] for scope in foreground_scopes if scope["summary_chat"]]
                if chats:
                    saved_result = {**result, "strm_summary_chats": list(dict.fromkeys(chats))}
            db.finish_task_run(
                run_id, "partial" if partial else "success",
                result=json.dumps(saved_result, ensure_ascii=False),
            )
            _update_strm_requests(options, strm_status=terminal_status,
                                  strm_error=partial_error, strm_finished_at=db.now())
            # 先结算业务状态和变化目标，再发布通知。通知 outbox 短暂故障
            # 不能把已经成功落盘的 STRM 反向改写成失败并触发重复执行。
            if lease_heartbeat:
                lease_heartbeat.stop()
                lease_heartbeat = None
            self._settle_change_targets(
                claimed_targets,
                "failed" if strm_partial else "completed",
                error="STRM 同步部分完成，等待重试" if strm_partial else "",
                empty_retry_delay=1.0,
            )
            refresh_label = _refresh_notification_label(media_refresh)
            # 恢复只表示统一刷新队列已接管，契约与首次入队成功一致。
            # 原通知持有精确路径；worker ACK 后即使重启也能恢复同一消息。
            refresh_handoff = None
            if refresh_pending and not strm_partial and refresh_entries:
                refresh_handoff = {
                    "paths": [entry["path"] for entry in refresh_entries],
                    "allow_emby": refresh_entries[0]["allow_emby"],
                }
            _publish_linked_notification_threads(
                options,
                strm_status="部分完成" if strm_partial else "完成",
                media_refresh=refresh_label,
                partial=partial,
                error=partial_error,
                refresh_handoff=refresh_handoff,
                strm_run_id=run_id,
            )
            self._notify_scoped_results(
                foreground_scopes, stats, media_refresh, elapsed, trigger_type, source_results, strm_root,
                run_id=run_id,
            )
            self._complete_refresh_handoff(run_id, strm_status="部分完成" if strm_partial else "完成",
                partial=strm_partial, error="STRM 同步部分完成，请查看运行记录" if strm_partial else "")
            return {"ok": True, "partial": partial, **result}
        except Exception as exc:
            with self._state_lock:
                for row in self._source_runtime:
                    if row.get("status") == "running":
                        row["status"] = "failed"
            error_text = str(exc)
            self._set_progress("failed", 1, 1, "同步失败")
            if run_id:
                db.finish_task_run(run_id, "failed", error=error_text)
            _update_strm_requests(options, strm_status="failed", strm_error=error_text[:500],
                                  strm_finished_at=db.now())
            logger.exception("STRM 任务失败 trigger=%s: %s", trigger_type, error_text)
            _publish_linked_notification_threads(
                options,
                strm_status="失败",
                media_refresh="未完成",
                partial=True,
                error=error_text[:260],
                strm_run_id=run_id,
            )
            if lease_heartbeat:
                lease_heartbeat.stop()
                lease_heartbeat = None
            self._settle_change_targets(
                claimed_targets, "failed", error=error_text,
                empty_retry_delay=60.0,
            )
            self._notify_scoped_failure(options, error_text, trigger_type, run_id=run_id)
            self._complete_refresh_handoff(run_id, strm_status="失败", partial=True, error=error_text[:260])
            return {"ok": False, "error": error_text}
        finally:
            if lease_heartbeat:
                lease_heartbeat.stop()
            with self._state_lock:
                if self._worker is threading.current_thread():
                    self._worker = None
                self._running = False
                self._current_trigger = ""
                self._run_options = {}
            self._run_lock.release()
            self._run_released_event.set()
            try:
                from app.modules.strm_metadata_worker import get_strm_metadata_worker

                get_strm_metadata_worker().wake()
            except Exception:
                logger.exception("唤醒 STRM 元数据后台下载器失败")

    @staticmethod
    def _source_dirs() -> list[dict[str, str]]:
        """读取并规划 STRM 来源；同步与失败重试共享同一 prefix/namespace。"""
        sources, error = configured_strm_source_plans()
        if error:
            logger.warning(error)
            return []
        return sources

    @staticmethod
    def _video_exts() -> set[str]:
        return set(parse_strm_extensions(get("STRM_VIDEO_EXTS", ""), defaults=DEFAULT_VIDEO_EXTS))

    @staticmethod
    def _complete_refresh_handoff(run_id: int, **completion: Any) -> None:
        from app.repositories.media_refresh_queue import register_media_refresh_handoff

        def complete():
            register_media_refresh_handoff([], run_id=run_id, completion=completion)
            reconcile_strm_media_refresh_results()

        _run_notification_side_effect("media-refresh-projection", complete)

    @staticmethod
    def _metadata_exts() -> set[str]:
        if not get_bool("STRM_METADATA_ENABLED", False):
            return set()
        return set(parse_strm_extensions(get("STRM_METADATA_EXTS", ""), defaults=DEFAULT_METADATA_EXTS))

    @staticmethod
    def _refresh_media_servers(
        has_changes: bool = True,
        changed_paths: list[str] | None = None,
        changed_dirs: list[str] | None = None,
        refresh_policy: strm_repo.StrmRefreshPolicy | None = None,
        immediate: bool = False,
        persist_only: bool = False,
        handoff_entries: list[dict[str, Any]] | None = None,
        run_id: int | None = None,
        notification_options: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        """统一规划并保存刷新意图；关停时仅落盘，不唤醒消费者。"""
        entries = strm_repo.list_strm_refresh_entries(run_id=run_id, limit=None) if run_id is not None else []
        if not has_changes and not entries:
            logger.debug("STRM 本轮无增量变化，跳过媒体库刷新")
            return {}
        if refresh_policy is None:
            strm_root = get("STRM_ROOT", "")
            refresh_policy = strm_repo.StrmRefreshPolicy(
                media_root=str(Path(strm_root) / STRM_SUBDIR) if strm_root else "",
            ).with_current_targets()
        if not refresh_policy.enabled:
            logger.info("整理联动已关闭媒体服务器刷新，跳过 Jellyfin/Emby")
            return {}
        plan = plan_refresh_targets(
            changed_paths or [],
            changed_dirs or [],
            media_roots=[refresh_policy.media_root] if refresh_policy.media_root else [],
            coalesce=False,
        )
        if plan.reason:
            logger.info("媒体库精准刷新规划 reason=%s", plan.reason)
        if not plan.has_targets and not entries:
            logger.info(
                "本轮变化没有安全的媒体库刷新目标，跳过媒体库刷新 reason=%s",
                plan.reason or "无变化目标",
            )
            return {}

        from app.modules.media_refresh_coordinator import enqueue_media_refresh_paths

        # 直接交接索引提交时写下的逐项令牌，补上只有统计阶段才得知的变化。
        covered = {entry["path"] for entry in entries}
        missing = [target for target in plan.targets if target not in covered]
        targets = [str(entry["path"]) for entry in entries] + missing
        if missing:
            new_entries = strm_repo.enqueue_strm_refresh_paths(
                missing, policy=replace(refresh_policy, run_id=run_id),
            )
            entries = [*entries, *new_entries] if entries else new_entries
        from app.repositories.media_refresh_queue import register_media_refresh_handoff

        options = notification_options or {}
        register_media_refresh_handoff(entries, run_id=run_id, options={
            "notification_scopes": notification_scopes(options),
            "download_request_owners": options.get("download_request_owners") or [],
            "correction_receipts": options.get("correction_receipts") or [],
        })
        if handoff_entries is not None:
            handoff_entries.extend(entries)
        if persist_only:
            return {"媒体库": "pending"}
        try:
            results = enqueue_media_refresh_paths(
                targets,
                immediate=immediate,
                allow_emby=refresh_policy.allow_emby,
                source_entries=entries,
            )
        except Exception as exc:
            logger.warning(
                "媒体库刷新入队异常，STRM 变化已保留等待后台重试 type=%s",
                type(exc).__name__,
            )
            return {"媒体库": "failed"}

        refresh_not_required = results == {"媒体库": "skipped"}
        refresh_handed_off = refresh_not_required or (
            bool(results) and all(value == "queued" for value in results.values())
        )
        if refresh_handed_off:
            try:
                strm_repo.acknowledge_strm_refresh_paths(entries)
            except Exception:
                # 已排队或明确无需刷新；保留原事件供 worker 幂等收尾，
                # 不能反向把已完成的 STRM 生成标记为失败。
                logger.exception(
                    "媒体库刷新交接已结束，但 STRM outbox 确认失败，将幂等重试"
                )
        else:
            logger.warning(
                "媒体库刷新未全部入队，STRM 变化已保留等待后台重试"
            )
        logger.info(
            "媒体库刷新交接结果 immediate=%s targets=%s providers=%s",
            immediate,
            len(targets),
            ",".join(f"{name}:{status}" for name, status in results.items()) or "none",
        )
        if refresh_not_required:
            return {}
        return results or {"媒体库": "pending"}

    @staticmethod
    def _trigger_label(trigger_type: str) -> str:
        return {
            "manual": "手动执行",
            "organize": "整理联动",
            "cron": "定时任务",
            "telegram": "Telegram 命令",
        }.get((trigger_type or ""), (trigger_type or "未知"))

    @staticmethod
    def _build_success_event(stats: dict, refresh: dict, elapsed: float,
                             trigger_type: str, sources: list[dict],
                             strm_root: str) -> NotificationEvent:
        partial = _strm_generation_partial(stats) or any(
            value in {False, "failed", "partial", "pending"} for value in refresh.values()
        )
        names = [str(item.get("name") or item.get("id") or "未命名") for item in sources]
        source_text = f"{len(sources)} 个"
        if names:
            source_text += " · " + "、".join(names[:3])
            if len(names) > 3:
                source_text += f" 等 {len(names)} 个"
        refresh_text = _refresh_notification_label(refresh) if refresh else "未启用或本轮无变化"
        fields = (
            ("触发方式", STRMScheduler._trigger_label(trigger_type)),
            ("同步来源", source_text),
            ("本地目录", strm_root),
            ("扫描范围", f"{int(stats.get('directories', 0) or 0)} 个目录"),
            ("扫描并发", (
                f"峰值 {int(stats.get('scan_workers_peak', 0) or 0)} / "
                f"配置 {int(stats.get('scan_workers_configured', 0) or 0)}"
            )),
            ("云端请求", (
                f"{int(stats.get('directory_requests', 0) or 0)} 次 · "
                f"{int(stats.get('scan_pages', 0) or 0)} 页 · "
                f"总重试 {int(stats.get('read_retries', 0) or 0)} 次"
                f"（限流重试 "
                f"{int(stats.get('rate_limit_retries', 0) or 0)} 次）"
            )),
            ("请求延迟", (
                f"P50 {float(stats.get('request_p50_ms', 0) or 0):.0f}ms · "
                f"P95 {float(stats.get('request_p95_ms', 0) or 0):.0f}ms · "
                f"P99 {float(stats.get('request_p99_ms', 0) or 0):.0f}ms"
            )),
            ("视频", f"{int(stats.get('total', 0) or 0)} 个"),
            ("STRM 变化", (
                f"{int(stats.get('generated', 0) or 0)} 生成/更新 · "
                f"{int(stats.get('skipped', 0) or 0)} 未变化/跳过 · "
                f"{int(stats.get('failed', 0) or 0)} 失败"
            )),
            ("元数据", (
                f"{int(stats.get('metadata_generated', 0) or 0)} 新增/更新 · "
                f"{int(stats.get('metadata_queued', 0) or 0)} 后台排队 · "
                f"{int(stats.get('metadata_skipped', 0) or 0)} 未变化 · "
                f"{int(stats.get('metadata_failed', 0) or 0)} 失败 · "
                f"{int(stats.get('metadata_cleaned', 0) or 0)} 清理"
            )),
            ("清理", (
                f"{int(stats.get('cleaned', 0) or 0)} 个无效 STRM · "
                f"{int(stats.get('empty_dirs_cleaned', 0) or 0)} 个空目录"
            )),
            ("媒体库刷新", refresh_text),
            ("阶段耗时", (
                f"扫描 {float(stats.get('scan_elapsed_seconds', 0) or 0):.1f}s · "
                f"生成 {float(stats.get('generate_elapsed_seconds', 0) or 0):.1f}s · "
                f"元数据 {float(stats.get('metadata_elapsed_seconds', 0) or 0):.1f}s · "
                f"清理 {float(stats.get('cleanup_elapsed_seconds', 0) or 0):.1f}s · "
                f"刷新提交 {float(stats.get('refresh_elapsed_seconds', 0) or 0):.1f}s"
            )),
            ("总耗时", f"{elapsed} 秒"),
        )
        read_wait_seconds = max(
            0.0, float(stats.get("read_wait_seconds", 0) or 0)
        )
        read_wait_max_seconds = max(
            0.0, float(stats.get("read_wait_max_seconds", 0) or 0)
        )
        if (
            int(stats.get("read_wait_count", 0) or 0) > 0
            or read_wait_seconds > 0
            or read_wait_max_seconds > 0
        ):
            fields += ((
                "准入等待",
                f"多线程累计等待 {read_wait_seconds:.3f}s · "
                f"最长单次 {read_wait_max_seconds:.3f}s",
            ),)
        return NotificationEvent(
            "⚠️ STRM 同步部分完成" if partial else "✅ STRM 同步完成",
            fields=fields, lines=sync_notice_lines(stats), layout="relaxed",
        )

    def _foreground_notification_scopes(self, options: dict) -> list[dict]:
        scopes = notification_scopes(options)
        result = []
        default_chat = (get("TG_CHAT_ID", "") or "").strip()
        for scope in scopes:
            if scope.get("probe"):
                continue
            recipients = list(dict.fromkeys(scope.get("chat_ids") or []))
            uses_default = scope.get("uses_default_notification_scope")
            if uses_default is None:
                uses_default = not recipients
            targets = [(str(chat), False) for chat in recipients]
            if uses_default and default_chat not in recipients:
                targets.append((default_chat, True))
            if not targets:
                continue
            request_chats = {}
            for request_id in _request_ids(scope):
                try:
                    from app.modules.telegram_download_lifecycle import _chat_id

                    row = download_requests_repo.get_download_request(request_id)
                    if row is not None:
                        request_chats[request_id] = _chat_id(row) or default_chat
                except Exception as exc:
                    logger.warning("STRM 读取通知接收范围失败 type=%s", type(exc).__name__)
            for recipient, is_default in targets:
                scoped = dict(scope)
                scoped["chat_ids"] = [] if is_default else [recipient]
                scoped["uses_default_notification_scope"] = is_default
                scoped["notification_threads"] = [
                    ref for ref in _merge_notification_threads(scope.get("notification_threads"))
                    if str(ref.get("chat_id") or default_chat) == recipient
                ]
                scoped["download_request_ids"] = [
                    request_id for request_id, chat in request_chats.items() if chat == recipient
                ]
                scoped["has_silent_notification_scope"] = bool(
                    len(scopes) > 1 or len(targets) > 1
                    or options.get("has_silent_notification_scope")
                    or scope.get("has_silent_notification_scope")
                )
                scoped["summary_chat"] = (
                    recipient
                    if scope.get("notify_override") is not False and not _has_linked_notification_thread(scoped)
                    else ""
                )
                result.append(scoped)
        return result

    def _notify_scoped_results(
        self, scopes: list[dict], stats: dict, refresh: dict, elapsed: float,
        trigger_type: str, sources: list[dict], strm_root: str, *, run_id: int = 0,
    ) -> None:
        for scope in scopes:
            kwargs = {
                "chat_ids": list(scope.get("chat_ids") or []),
                "uses_default_notification_scope": scope.get("uses_default_notification_scope"),
                "has_silent_notification_scope": bool(scope.get("has_silent_notification_scope")),
            }
            # 只抑制当前接收范围的独立汇总，不以其他 chat/父任务的线程为依据。
            if scope["summary_chat"]:
                _run_notification_side_effect(
                    "summary", lambda: self._notify_success(
                        stats, refresh, elapsed, trigger_type, sources, strm_root,
                        run_id=run_id, chat_ids=[scope["summary_chat"]], uses_default_notification_scope=False,
                        has_silent_notification_scope=scope["has_silent_notification_scope"],
                    ),
                )
            _run_notification_side_effect(
                "details", lambda: self._notify_details(
                    stats, trigger_type, run_id=run_id,
                    enabled_override=scope.get("detail_notify_override"), **kwargs,
                ),
            )

    def _notify_scoped_failure(self, options: dict, error: str, trigger_type: str, *, run_id: int = 0) -> None:
        for scope in self._foreground_notification_scopes(options):
            if _has_linked_notification_thread(scope):
                continue
            _run_notification_side_effect(
                "failure", lambda: self._notify_failure(
                    error, trigger_type, run_id=run_id,
                    notify_override=scope.get("notify_override"),
                    chat_ids=list(scope.get("chat_ids") or []),
                    uses_default_notification_scope=scope.get("uses_default_notification_scope"),
                    has_silent_notification_scope=bool(scope.get("has_silent_notification_scope")),
                ),
            )

    @staticmethod
    def _resolve_notification_scopes(
        chat_ids: list[str] | None,
        uses_default_notification_scope: bool | None,
        has_silent_notification_scope: bool,
    ) -> tuple[list[str], bool, bool]:
        """解析合并任务的通知范围，并判断是否必须隐藏跨来源详情。"""
        recipients = list(dict.fromkeys(
            item for item in (chat_ids or []) if item
        ))
        uses_default = (
            not recipients
            if uses_default_notification_scope is None
            else uses_default_notification_scope
        )
        configured_default = (get("TG_CHAT_ID", "") or "").strip()
        send_default = (
            uses_default
            and (not configured_default or configured_default not in recipients)
        )
        scope_count = (
            len(recipients)
            + int(send_default)
            + int(has_silent_notification_scope)
        )
        return recipients, send_default, scope_count > 1

    @staticmethod
    def _notify_success(stats: dict, refresh: dict, elapsed: float,
                        trigger_type: str, sources: list[dict], strm_root: str,
                        run_id: int = 0,
                        notify_override: bool | None = None,
                        chat_ids: list[str] | None = None,
                        uses_default_notification_scope: bool | None = None,
                        has_silent_notification_scope: bool = False) -> None:
        enabled = get_bool("STRM_NOTIFY_ENABLED") and notify_override is not False
        if trigger_type == "telegram" or not enabled:
            return
        recipients, send_default, restricted = STRMScheduler._resolve_notification_scopes(
            chat_ids,
            uses_default_notification_scope,
            has_silent_notification_scope,
        )
        event = STRMScheduler._build_success_event(
            stats, refresh, elapsed, trigger_type, sources, strm_root,
        )
        if restricted:
            event = NotificationEvent(
                event.title,
                fields=((
                    "说明",
                    "本轮合并了多个整理请求；为避免跨来源暴露目录或文件信息，"
                    "详细结果请在 Web 运行记录中查看。",
                ),),
                layout="relaxed",
            )
            logger.warning(
                "STRM 合并任务包含多个通知范围，已隐藏跨来源汇总详情 chats=%s default=%s silent=%s",
                len(recipients), send_default, has_silent_notification_scope,
            )
        from app.modules.telegram_notification_center import publish_notification_thread
        from app.modules.telegram_notification_policy import (
            NotificationImportance,
            NotificationTopic,
        )
        logical_key = f"strm-run:{(run_id or 0)}:{trigger_type}"
        importance = (
            NotificationImportance.ERROR
            if str(event.title).startswith("⚠️") else NotificationImportance.RESULT
        )
        if recipients:
            for recipient in recipients:
                publish_notification_thread(
                    logical_key, event, topic=NotificationTopic.STRM,
                    importance=importance, chat_id=recipient, topic_enabled=enabled, expected_revision=0,
                )
        if send_default:
            publish_notification_thread(
                logical_key, event, topic=NotificationTopic.STRM,
                importance=importance, topic_enabled=enabled, expected_revision=0,
            )

    @staticmethod
    def _notify_details(stats: dict, trigger_type: str,
                        run_id: int = 0,
                        enabled_override: bool | None = None,
                        chat_ids: list[str] | None = None,
                        uses_default_notification_scope: bool | None = None,
                        has_silent_notification_scope: bool = False) -> None:
        """仅为整理联动发送有界文件明细，同时遵守 STRM 通知总开关。"""
        if trigger_type != "organize" or not get_bool("STRM_NOTIFY_ENABLED"):
            return
        enabled = (
            get_bool("GY_ORGANIZE_STRM_DETAIL_NOTIFY")
            if enabled_override is None else enabled_override
        )
        if not enabled:
            return
        from app.modules.telegram_notification_policy import (
            NotificationImportance,
            allows_notification,
        )
        if not allows_notification(
            NotificationImportance.DETAIL, topic_enabled=enabled,
        ):
            return
        recipients, send_default, restricted = STRMScheduler._resolve_notification_scopes(
            chat_ids,
            uses_default_notification_scope,
            has_silent_notification_scope,
        )
        if restricted:
            logger.warning(
                "STRM 合并任务包含多个通知范围，已跳过文件明细 chats=%s default=%s silent=%s",
                len(recipients), send_default, has_silent_notification_scope,
            )
            return
        from app.modules.telegram_notification_center import publish_notification_event
        from app.modules.telegram_notification_policy import NotificationTopic
        for index, message in enumerate(build_strm_detail_messages(
            stats.get("changes") or [],
            omitted_count=int(stats.get("omitted_count", 0) or 0),
            max_messages=max(0, get_int("STRM_DETAIL_MAX_MESSAGES", 200)),
        ), start=1):
            event = NotificationEvent(
                f"📄 STRM 文件明细 {index}", lines=(message,),
                layout="relaxed", field_emojis=False,
            )
            logical_key = f"strm-detail:{(run_id or 0)}:{index}"
            if recipients:
                for recipient in recipients:
                    publish_notification_event(
                        logical_key, event, topic=NotificationTopic.STRM,
                        importance=NotificationImportance.DETAIL,
                        chat_id=recipient, topic_enabled=enabled,
                    )
            if send_default:
                publish_notification_event(
                    logical_key, event, topic=NotificationTopic.STRM,
                    importance=NotificationImportance.DETAIL, topic_enabled=enabled,
                )

    @staticmethod
    def _notify_failure(error: str, trigger_type: str,
                        run_id: int = 0,
                        notify_override: bool | None = None,
                        chat_ids: list[str] | None = None,
                        uses_default_notification_scope: bool | None = None,
                        has_silent_notification_scope: bool = False) -> None:
        enabled = get_bool("STRM_NOTIFY_ENABLED") and notify_override is not False
        if trigger_type != "telegram" and enabled:
            event = NotificationEvent(
                "❌ STRM 同步失败",
                fields=(("触发方式", STRMScheduler._trigger_label(trigger_type)), ("错误原因", error[:500])),
                layout="relaxed",
            )
            recipients, send_default, restricted = STRMScheduler._resolve_notification_scopes(
                chat_ids,
                uses_default_notification_scope,
                has_silent_notification_scope,
            )
            if restricted:
                event = NotificationEvent(
                    "❌ STRM 同步失败",
                    fields=((
                        "说明",
                        "本轮合并了多个整理请求；为避免跨来源暴露错误详情，"
                        "请在 Web 运行记录中查看。",
                    ),),
                    layout="relaxed",
                )
            from app.modules.telegram_notification_center import (
                publish_notification_event,
            )
            from app.modules.telegram_notification_policy import (
                NotificationImportance,
                NotificationTopic,
            )
            logical_key = f"strm-run:{(run_id or 0)}:{trigger_type}:failed"
            if recipients:
                for recipient in recipients:
                    publish_notification_event(
                        logical_key, event, topic=NotificationTopic.STRM,
                        importance=NotificationImportance.ERROR, chat_id=recipient,
                        topic_enabled=enabled,
                    )
            if send_default:
                publish_notification_event(
                    logical_key, event, topic=NotificationTopic.STRM,
                    importance=NotificationImportance.ERROR, topic_enabled=enabled,
                )

    @staticmethod
    def run_record(row) -> dict:
        if not row:
            return {}
        result = {}
        if row["result"]:
            try:
                result = json.loads(row["result"])
                if isinstance(result, dict):
                    result.pop("strm_summary_chats", None)
            except (ValueError, TypeError):
                result = {"raw": row["result"]}
        return {
            "id": row["id"],
            "trigger_type": row["trigger_type"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "result": result,
            "error": row["error"] or "",
        }


_scheduler = STRMScheduler()


def get_scheduler() -> STRMScheduler:
    return _scheduler


_STRM_CONFIRMATION_KEYS = (
    "GY_STRM_SOURCE_DIRS", "GY_STRM_BASE_URL", "STRM_ROOT", "STRM_VIDEO_EXTS",
    "STRM_METADATA_ENABLED", "STRM_METADATA_EXTS", "STRM_SKIP_THRESHOLD_MB",
    "STRM_NOTIFY_ENABLED", "GY_ORGANIZE_STRM_DETAIL_NOTIFY",
)
_STRM_STAT_FIELDS = frozenset({
    "total", "directories", "scanned_files", "generated", "created", "updated", "skipped", "failed",
    "metadata_generated", "metadata_queued", "metadata_skipped", "metadata_failed", "metadata_cleaned", "cleaned",
    "empty_dirs_cleaned", "read_retries", "read_failures", "scan_workers_peak", "scan_workers_configured",
})
_STRM_HISTORY_STAT_FIELDS = _STRM_STAT_FIELDS | {"scan_pages", "directory_requests"}


def _strm_count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _public_strm_sources(sources: list[dict]) -> list[dict[str, str]]:
    return [{"id": str(item.get("id") or ""), "name": str(item.get("name") or "")}
            for item in sources]


def _capture_strm_run(source_ids: list[str] | None) -> dict:
    from app.modules.web_secret import signed_context_fingerprint

    if source_ids is not None and (not isinstance(source_ids, list)
            or any(not isinstance(item, str) or not item.strip() or item != item.strip() for item in source_ids)):
        raise ValueError("source_ids必须是已配置STRM来源ID的字符串数组")
    selected = list(dict.fromkeys(source_ids or []))
    sources, source_error = configured_strm_source_plans()
    by_id = {source["id"]: source for source in sources}
    selection_error = bool(selected and (source_error or any(identity not in by_id for identity in selected)))
    chosen = [by_id[identity] for identity in selected if identity in by_id] if selected else sources
    scheduler = get_scheduler()
    validation_error = scheduler.validate_config() or ""
    running = scheduler.status().get("running") is True
    payload: dict[str, Any] = {key: config.get(key, "") for key in _STRM_CONFIRMATION_KEYS}
    payload.update(selected_source_ids=selected, selection_error=selection_error,
                   validation_error=validation_error, running=running)
    return {"scheduler": scheduler, "selected": selected, "sources": chosen,
            "selection_error": selection_error, "validation_error": validation_error, "running": running,
            "fingerprint": signed_context_fingerprint(payload, domain="strm-run")}


def _strm_run_preview(state: dict) -> dict:
    if state["selection_error"] or state["validation_error"]:
        return {"ok": False, "status": "not_configured", "summary": "STRM当前无法启动",
                "error": "STRM来源选择或运行配置无效，请重新检查后再预检。", "data": {}}
    if state["running"]:
        return {"ok": False, "status": "conflict", "summary": "STRM同步任务已在运行",
                "error": "当前任务未重复提交。", "data": {}}
    sources = _public_strm_sources(state["sources"])
    return {"ok": True, "status": "confirmation_required", "summary": "确认后将启动一次STRM同步",
            "data": {"trigger": "manual", "scoped": bool(state["selected"]), "source_count": len(sources),
                     "sources": sources, "effects": ["扫描本次选定的已配置STRM来源",
                         "按现有规则创建、更新或清理STRM与伴随元数据", "根据现有配置执行通知和媒体库刷新"]}}


def prepare_strm_run(source_ids: list[str] | None = None) -> dict:
    """只读取配置与调度器，冻结真实来源ID和运行条件；不创建任务或访问云盘。"""
    with config.runtime_config_read_guard():
        state = _capture_strm_run(source_ids)
        return {**_strm_run_preview(state), "fingerprint": state["fingerprint"]}


def submit_strm_run(source_ids: list[str] | None = None, *, expected_fingerprint: str) -> dict:
    """复验同一冻结范围后复用原scheduler准入和持久task_run；受理不代表同步完成。"""
    with config.runtime_config_read_guard():
        state = _capture_strm_run(source_ids)
        if not isinstance(expected_fingerprint, str) or not secrets.compare_digest(state["fingerprint"], expected_fingerprint):
            raise ValueError("STRM配置、来源或运行状态已变化，请重新预检")
        preview = _strm_run_preview(state)
        if not preview["ok"]:
            return preview
        result = (state["scheduler"].trigger("manual", selected_source_ids=state["selected"])
                  if state["selected"] else state["scheduler"].trigger("manual"))
        if not result["ok"]:
            reason = str(result.get("error") or "")
            if reason not in {"STRM 同步任务正在运行", "STRM 调度器正在停止", "STRM 同步任务启动失败",
                              "STRM 变化目标持久化失败，已取消同步", "STRM 同步模式无效"}:
                reason = "STRM同步任务未能启动，请稍后重新预检。"
            busy = reason == "STRM 同步任务正在运行"
            return {"ok": False, "status": "conflict" if busy else "failed",
                    "summary": "STRM同步任务已在运行" if busy else "STRM同步任务启动失败", "error": reason, "data": {}}
        return {"ok": True, "status": "accepted", "summary": "STRM同步任务已提交",
                "data": {"accepted": True, "trigger": "manual", "run_id": int(result["run_id"]),
                         "scoped": bool(state["selected"]), "source_count": len(state["sources"])}}


def _strm_run_header(row: dict) -> dict:
    trigger = str(row.get("trigger_type") or "").strip().casefold()
    timestamps = {}
    for key in ("started_at", "finished_at"):
        value = str(row.get(key) or "").strip()
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            timestamps[key] = value if len(value) <= 40 else ""
        except ValueError:
            timestamps[key] = ""
    return {"run_id": int(row["id"]), **timestamps,
            "trigger_type": trigger if trigger in {"manual", "cron", "organize", "telegram", "config-retirement"} else "unknown"}


def _strm_run_result(payload: Any) -> dict:
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, RecursionError):
            return {}
    return payload if isinstance(payload, dict) else {}


def _strm_run_mode_and_elapsed(payload: dict) -> dict:
    mode = str(payload.get("mode") or "").strip().casefold()
    elapsed = None
    try:
        value = payload.get("elapsed_seconds")
        parsed = float(value) if value is not None and not isinstance(value, bool) else math.nan
        if math.isfinite(parsed) and parsed >= 0:
            elapsed = parsed
    except (TypeError, ValueError, OverflowError):
        pass
    return {"mode": mode if mode in {"full", "fast", "incremental", "fast_noop", "fast_partial", "full_fallback"} else "unknown",
            "elapsed_seconds": elapsed}


def _scan_reason(stats: dict) -> str:
    reason = str(stats.get("scan_limit_reason") or "")
    if reason == "total_changed":
        return "scan_total_changed"
    # 旧记录只在错误样本中保留了分页异常。只取类别，不转发原文或目录 ID。
    samples = stats.get("error_samples")
    for text in samples if isinstance(samples, list) else ():
        if not isinstance(text, str):
            continue
        if text.endswith("：光鸭目录分页总数发生变化，读取不完整"):
            return "scan_total_changed"
        if text.endswith(("：光鸭来源目录快照缺少有效total", "：光鸭全账号目录快照缺少有效total")):
            return "scan_total_missing"
    if not stats.get("scan_incomplete"):
        return ""
    if reason == "deadline":
        return "scan_timeout"
    if reason in {"directories", "entries", "candidates"}:
        return "scan_entry_limit"
    return "scan_incomplete"


def _public_strm_history_run(row: dict, *, include_diagnostics: bool = False) -> dict:
    status = str(row.get("status") or "").strip().casefold()
    if status not in db.STRM_RUN_ATTENTION | db.STRM_RUN_ACTIVE | {"success", "completed"}:
        status = "unknown"
    result = _strm_run_result(row.get("result"))
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    run = {**_strm_run_header(row), "status": status, **_strm_run_mode_and_elapsed(result),
           "stats": {key: value for key, value in stats.items()
                     if key in _STRM_HISTORY_STAT_FIELDS and type(value) is int and value >= 0}}
    if not include_diagnostics:
        return run

    reasons = []
    sources = []
    rows = result.get("sources")
    for source in rows if isinstance(rows, list) else ():
        if not isinstance(source, dict) or not isinstance(source.get("stats"), dict):
            continue
        reason = _scan_reason(source["stats"])
        if not reason:
            continue
        name = source.get("name")
        if (not isinstance(name, str) or name == str(source.get("id")) or "/" in name
                or "\\" in name or contains_sensitive_credential(name)):
            name = ""
        sources.append({"name": name.strip()[:80], "reason": reason})
    if not sources and (reason := _scan_reason(stats)):
        reasons.append(reason)
    samples = stats.get("error_samples")
    if isinstance(samples, list) and ROUND_CLEANUP_BLOCKED_REASON in samples:
        reasons.append("round_cleanup_skipped")
    if result.get("refresh_pending") is True:
        reasons.append("media_refresh_pending")
    return {**run, "sources": sources, "reasons": reasons}


def strm_run_history_page(*, limit: int, offset: int) -> dict:
    """从 SQLite 读取 Web 运行历史分页。"""
    page = strm_repo.query_strm_web_run_history(limit=limit, offset=offset)
    page["items"] = [_public_strm_history_run(dict(row)) for row in page["items"]]
    return page


def strm_run_detail(run_id: int | None = None) -> dict | None:
    """只读看板定位的那次同步，不用最新一轮或当前失败文件数覆盖历史结果。"""
    row = strm_repo.get_strm_web_run_detail(run_id)
    if row is None:
        return None
    visible = bool(row["history_visible"])
    return {**_public_strm_history_run(dict(row), include_diagnostics=True),
            "clearable": visible and bool(row["clearable"]), "hidden": not visible}


def _public_strm_run(row: dict, runtime: dict) -> dict:
    states = {"success": "completed", "completed": "completed", "partial": "partial", "failed": "failed",
              "skipped": "stopped", "running": "running"}
    raw_status = str(row.get("status") or "").strip().casefold()
    status = states.get(raw_status, "unknown")
    payload = _strm_run_result(row.get("result"))
    stats = payload.get("stats")
    refresh = payload.get("media_refresh_results") or {}
    refresh = refresh if isinstance(refresh, dict) else {}
    progress = runtime.get("progress") if status == "running" and runtime.get("current_run_id") == row["id"] else {}
    return {**_strm_run_header(row), "status": status, "raw_status": raw_status if raw_status in states else "unknown",
            **_strm_run_mode_and_elapsed(payload),
            "media_refresh": {"status": refresh.get("status"), "pending": bool(refresh.get("pending")),
                              "providers": {key: value for key, value in (refresh.get("providers") or {}).items()
                                            if key in {"Jellyfin", "Emby"} and value in {"pending", "queued", "skipped", "success", "partial", "failed"}}}
                             if refresh.get("status") in {"pending", "queued", "skipped", "success", "partial", "failed"} else {},
            "progress": {key: value for key, value in (progress or {}).items()
                         if key in {"stage", "completed", "total", "percent"}},
            "stats": {key: _strm_count(value) for key, value in (stats or {}).items() if key in _STRM_STAT_FIELDS}
                     if isinstance(stats, dict) else {}}


def strm_status(run_id: int | None = None) -> dict:
    """查询指定持久run_id或本进程调度状态；只公开业务字段，不返回路径/地址/原始错误。"""
    if run_id is not None:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("run_id必须是正整数")
        row = db.get_task_run(run_id)
        if row is None or str(row["task_name"]) != TASK_NAME:
            return {"ok": False, "status": "unknown", "summary": "STRM同步状态暂时无法确认", "data": {}}
        runtime = get_scheduler().status() if str(row["status"]) == "running" else {}
        task = _public_strm_run(dict(row), runtime)
        status = task["status"]
        summary = {"running": "STRM同步任务正在运行", "completed": "STRM同步已完成", "partial": "STRM同步部分完成",
                   "stopped": "本次 STRM 同步已停止", "failed": "STRM同步执行失败",
                   "unknown": "STRM同步状态暂时无法确认"}[status]
        return {"ok": status in {"running", "completed"}, "status": status, "summary": summary,
                "data": {"task": task, "runtime_scope": "current_process"},
                "error": "STRM同步未成功完成。" if status in {"partial", "failed"} else ""}
    from app.modules.strm_metadata_management import metadata_status

    raw = get_scheduler().status()
    sources, source_error = configured_strm_source_plans()
    running, configured = bool(raw.get("running")), not bool(raw.get("config_error"))
    last = raw.get("last_run") or {}
    last_run = _public_strm_run(last, raw) if last.get("id") else {}
    status = "not_configured" if not configured else "running" if running else "attention" if last_run.get("status") in {"partial", "failed"} else "ready"
    return {"ok": status not in {"not_configured", "attention"}, "status": status,
            "summary": {"not_configured": "STRM配置尚不完整", "running": "STRM同步正在运行",
                        "attention": "最近一次STRM同步未成功", "ready": "STRM当前空闲"}[status],
            "data": {"enabled": bool(raw.get("enabled")), "configured": configured, "cron_valid": bool(raw.get("cron_valid")),
                     "running": running, "current_run_id": _strm_count(raw.get("current_run_id")),
                     "current_trigger": str(raw.get("current_trigger") or ""), "next_run": str(raw.get("next_run") or ""),
                     "progress": {key: value for key, value in (raw.get("progress") or {}).items()
                                  if key in {"stage", "completed", "total", "percent"}},
                     "sources": _public_strm_sources(sources) if not source_error else [],
                     "source_error": bool(source_error), "last_run": last_run,
                     "source_runtime": [{key: value for key, value in item.items() if key in {"id", "name", "status", "completed", "total"}}
                                        for item in raw.get("source_runtime") or []],
                     "metadata_queue": metadata_status(), "runtime_scope": "current_process"}}


def diagnose_strm() -> dict:
    """只读索引/文件存在性与失败账本，不修复、不扫描云盘；历史项保留真实run_id。"""
    diagnostics = db.list_strm_index_diagnostics(config.get("STRM_ROOT", ""))
    failures = db.summarize_strm_failures()
    sources = list(failures.get("sources") or [])
    recent = [_public_strm_run(dict(row), {}) for row in db.list_task_runs(TASK_NAME, limit=5)]
    issues = _strm_count(diagnostics.get("missing")) + _strm_count(failures.get("open"))
    return {"ok": issues == 0, "status": "healthy" if not issues else "attention",
            "summary": "STRM索引与失败记录正常" if not issues else f"STRM发现{issues}项需要关注",
            "data": {"index": {key: _strm_count(diagnostics.get(key)) for key in
                               ("total", "existing", "missing", "real_source", "confirmed_test_artifact")},
                     "failures": {"open": _strm_count(failures.get("open")), "resolved": _strm_count(failures.get("resolved")),
                                  "source_count": len(sources), "by_source": [
                                      {"id": str(item.get("id") or ""), "open": _strm_count(item.get("open"))} for item in sources]},
                     "recent_runs": recent, "recent_limit": 5}}


def strm_history(status: str = "all", limit: int = 50, offset: int = 0) -> dict:
    """完整SQL历史分页；计数与页同快照，复用公共运行投影，异常不会返回伪空。"""
    allowed = {"all", "running", "success", "partial", "failed", "skipped"}
    if not isinstance(status, str) or status.strip().casefold() not in allowed:
        raise ValueError("status必须为all/running/success/partial/failed/skipped")
    if type(limit) is not int or limit <= 0 or type(offset) is not int or offset < 0:
        raise ValueError("limit必须为正整数，offset必须为非负整数")
    selected = status.strip().casefold()
    page = db.query_task_runs_page(TASK_NAME, status="" if selected == "all" else selected, limit=limit, offset=offset)
    page["items"] = [_public_strm_run(dict(row), {}) for row in page["items"]]
    with db.get_conn() as conn:
        rows = conn.execute("SELECT state,COUNT(*) AS count FROM strm_change_queue GROUP BY state").fetchall()
    change_counts = dict.fromkeys(("queued", "running", "dirty", "completed", "failed"), 0)
    for row in rows:
        if row["state"] in change_counts:
            change_counts[row["state"]] = int(row["count"])
    from app.modules.strm_metadata_management import metadata_status

    return {**page, "failure_context": db.get_strm_failure_triage_summary(),
            "queue_context": {"change_queue": change_counts, "metadata_queue": metadata_status()}}
