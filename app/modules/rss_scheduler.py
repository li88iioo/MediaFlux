"""RSS 订阅周期调度器。"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from typing import Any

from app import database as db
from app.repositories import rss as rss_repo
from app.logger import get_logger, log_throttled
from app.modules.rss import RSS_FAILURE_LABELS, RSSEngine, rss_subscription_refresh_revision
from app.sensitive_data import redact_sensitive_text
from app.notifier import NOTIFICATION_SECTION_BREAK, NotificationEvent

logger = get_logger(__name__)
_MAX_CONCURRENT_REFRESHES = 4
_ADMISSION_CURSOR_KEY = "rss.scheduler.last_admitted_id"
_FEED_ISSUES = {"all_sources_failed", "partial_refresh"}


def rss_alert_signature(code, fields, reason_codes, identity):
    signature = (code, *(str(value) for _label, value in fields), *reason_codes)
    return signature + (identity,) if identity else signature


def rss_issue_event(sub_id: int, name: str, fields, lines) -> NotificationEvent:
    return NotificationEvent(
        "⚠️ RSS 周期任务需要处理",
        fields=(("订阅", redact_sensitive_text(name or f"订阅 #{sub_id}")), NOTIFICATION_SECTION_BREAK, *fields),
        lines=lines,
        footer="相同问题只提醒一次；原因变化或恢复后再次发生会重新提醒。",
        layout="relaxed",
    )


def rss_entry_alert_content(summary, failures, failed: int, unknown: int):
    fields: list[tuple[str, object]] = [
        ("状态", "提交结果待人工核对，请勿重复提交" if unknown else "周期下载部分失败"),
    ]
    if unknown:
        fields.append(("待核对", unknown))
    fields.append(("失败", str(max(0, failed - unknown))))
    fields.extend(("原因", f"{RSS_FAILURE_LABELS.get(group['code']) or '未分类失败'} · {group['count']} 条")
                  for group in summary["reasons"])
    if failed > summary["failed_count"]:
        fields.append(("原因", f"未取得条目详情，请查看下载中心 · {failed - summary['failed_count']} 条"))
    lines = []
    for entry in summary["entries"]:
        title = " ".join(redact_sensitive_text(entry["title"]).split())[:160]
        detail = failures.get(entry["id"], {}).get("error")
        reason = " ".join(redact_sensitive_text(detail).split())[:200] if detail else (
            RSS_FAILURE_LABELS.get(entry["failure_code"]) or "未分类失败"
        )
        lines.append(f"• #{entry['id']} {title}：{reason}")
    if failed > len(lines):
        lines.append(f"另有 {failed - len(lines)} 条未展开。")
    lines.append("请在下载中心查看详情并处理；待核对条目请先确认下载器任务，勿直接重投。" if unknown
                 else "请在下载中心查看失败详情，处理原因后再重试。")
    return ("outcome_unknown" if unknown else "partial_failure", fields, tuple(lines),
            tuple(group["code"] for group in summary["reasons"]))


class RSSScheduler:
    def __init__(self):
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running_ids: set[int] = set()
        self._workers: dict[int, threading.Thread] = {}
        self._lock = threading.Lock()
        self._accepting = True
        self._cleanup_interval_seconds = 3600
        self._last_cleanup_at = 0.0

    def _persisted_alert(
        self, sub_id: int, *, feed: bool = False, entry_signature: tuple[str, ...] = (),
    ) -> dict | None:
        key = rss_repo.rss_alert_key(sub_id, feed=feed)
        raw = db.kv_get(key, "")
        if feed and not raw:
            # 旧版未分槽，升级时仍识别原事件，避免重复提醒。
            old = self._persisted_alert(sub_id)
            return old if old and old["signature"] and old["signature"][0] in _FEED_ISSUES else None
        if not raw:
            return None
        value = json.loads(raw)
        # 历史列表只归一化为“已接纳”，不重放已发告警；恢复后进入同一新状态机。
        legacy = isinstance(value, list)
        if legacy:
            value = {"signature": value, "accepted": True}
        elif (
            not isinstance(value, dict)
            or value.get("version") != 1
            or not isinstance(value.get("signature"), list)
            or not isinstance(value.get("accepted"), bool)
            or not isinstance(value.get("event_key"), str)
            or not value["event_key"].startswith(f"rss-alert:{sub_id}:")
        ):
            raise ValueError("RSS 告警持久状态无效，已停止重放")
        if entry_signature and value["signature"] == list(entry_signature[:-1]):
            # 旧签名只有计数和原因。首次看到一致的未决集合时补记条目，不重发。
            value["signature"] = list(entry_signature)
            upgraded = value["signature"] if legacy else value
            with db.get_conn() as conn:
                conn.execute(
                    "UPDATE settings_kv SET value=? WHERE key=? AND value=?",
                    (json.dumps(upgraded, ensure_ascii=False, separators=(",", ":")), key, raw),
                )
        return value

    def _save_alert(
        self, sub_id: int, alert: dict, *, feed_failure_id: str = "",
        entry_check: tuple[tuple[int, ...] | None, str] | None = None,
    ) -> bool:
        feed = alert["signature"][0] in _FEED_ISSUES
        key = rss_repo.rss_alert_key(sub_id, feed=feed)
        with db.get_conn() as conn:
            if alert["accepted"]:
                # 投递期间手动刷新可能已结束该故障，迟到的 ACK 不能复活它。
                return bool(conn.execute(
                    "UPDATE settings_kv SET value=json_set(value,'$.accepted',json('true')),updated_at=? WHERE key=? AND "
                    "CASE WHEN json_valid(value) THEN json_extract(value,'$.event_key') END=?",
                    (db.now(), key, alert["event_key"]),
                ).rowcount)
            conn.execute("BEGIN IMMEDIATE")
            if entry_check is not None:
                # 汇总后、入队前可能已收到下载器的成功回执。只有仍一致的失败集合才能登记告警。
                ids, identity = entry_check
                current = rss_repo.get_rss_failure_summary(sub_id, entry_ids=ids, connection=conn)
                if current["identity"] != identity or current["resolved_ids"]:
                    return False
            if feed_failure_id and not conn.execute(
                "DELETE FROM settings_kv WHERE key=? AND value=?",
                (rss_repo.feed_failure_key(sub_id), feed_failure_id),
            ).rowcount:
                return False
            # 同一事务内撤下被替代的旧告警，避免后续恢复只能找到最后一条。
            rss_repo.clear_rss_alert(conn, sub_id, feed=feed, replacement_event_key=alert["event_key"])
            db.kv_set_conn(conn, key, json.dumps(alert, ensure_ascii=False, separators=(",", ":")))
            return True

    def _notify_issue(
        self, sub_id: int, code: str, fields: list[tuple[str, object]], *,
        lines: tuple[str, ...] = (), reason_codes: tuple[str, ...] = (), identity: str = "", feed_failure_id: str = "",
        entry_ids: tuple[int, ...] | None = (), tracked_ids: list[int] | None = None,
    ) -> bool:
        """返回条目告警快照是否在登记前失效。"""
        signature = rss_alert_signature(code, fields, reason_codes, identity)
        try:
            alert: dict[str, Any] | None = self._persisted_alert(
                sub_id, feed=code in _FEED_ISSUES, entry_signature=signature if identity else (),
            )
            same_issue = alert is not None and tuple(alert["signature"]) == signature
            if same_issue and alert["accepted"]:
                return False
            if not same_issue:
                # 先持久化本次故障身份再入 outbox；重启/ACK 失败均复用该 key。
                # 恢复或问题变化后生成新身份，避免旧一次性事件永久吞掉复发。
                alert = {
                    "version": 1, "signature": list(signature), "accepted": False,
                    "event_key": f"rss-alert:{sub_id}:{uuid.uuid4().hex}",
                }
            assert alert is not None
            if tracked_ids is not None:
                alert["entry_ids"] = tracked_ids
            # None 对应历史未决集合。无条目编号的提交异常没有可比对的持久快照。
            check = (entry_ids, identity) if identity and entry_ids != () else None
            if not self._save_alert(sub_id, alert, feed_failure_id=feed_failure_id, entry_check=check):
                return check is not None
            subscription = rss_repo.get_rss_subscription(sub_id)
            # 读取名称期间可能换源或已手动恢复，旧事件不能借新配置发送。
            if feed_failure_id and (self._persisted_alert(sub_id, feed=True) or {}).get("event_key") != alert["event_key"]:
                return False
        except Exception as exc:
            logger.warning(
                "RSS 周期告警状态读取异常 sub#%s type=%s",
                sub_id,
                type(exc).__name__,
            )
            return False
        try:
            from app.modules.telegram_notification_center import (
                publish_notification_event,
            )
            from app.modules.telegram_notification_policy import (
                NotificationImportance,
                NotificationTopic,
            )

            accepted = bool(publish_notification_event(
                alert["event_key"],
                rss_issue_event(sub_id, subscription["name"] if subscription else "", fields, lines),
                topic=NotificationTopic.RSS,
                importance=NotificationImportance.ERROR,
            ))
        except Exception as exc:
            logger.warning(
                "RSS 周期告警发送异常 sub#%s type=%s",
                sub_id,
                type(exc).__name__,
            )
            return False
        if accepted:
            try:
                self._save_alert(sub_id, {**alert, "accepted": True})
            except Exception as exc:
                # 已入 outbox 但 ACK 未落盘时不要假装完成；下轮复用同一事件收敛。
                logger.warning(
                    "RSS 周期告警状态保存异常 sub#%s type=%s",
                    sub_id,
                    type(exc).__name__,
                )
        return False

    def _clear_issue(self, sub_id: int, *, keep_pending_entries: bool = False) -> None:
        try:
            with db.get_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                rss_repo.clear_rss_alert(conn, sub_id, feed=False, keep_pending_entries=keep_pending_entries)
        except Exception as exc:
            logger.warning(
                "RSS 周期告警状态清理异常 sub#%s type=%s",
                sub_id,
                type(exc).__name__,
            )
            return

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._accepting = True
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(
                target=self._loop, name="rss-scheduler", daemon=True,
            )
            self._thread.start()
        logger.info("RSS 调度器已启动")

    def stop(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            self._accepting = False
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        if not thread or not thread.is_alive():
            self._thread = None
        with self._lock:
            workers = tuple(self._workers.values())
        for worker in workers:
            if worker is threading.current_thread() or not worker.is_alive():
                continue
            worker.join(timeout=max(0.0, deadline - time.monotonic()))
        with self._lock:
            alive = any(worker.is_alive() for worker in self._workers.values())
        return not alive and (self._thread is None or not self._thread.is_alive())

    def reload(self) -> None:
        if not self._stop_event.is_set():
            self._wake_event.set()

    def run_due(self) -> int:
        if self._stop_event.is_set():
            return 0
        self._run_cleanup_if_due()
        recovered = rss_repo.recover_stale_submitting_rss_entries(stale_minutes=15)
        if recovered:
            logger.warning(
                "已将 %s 条提交结果未知的 RSS 条目转为人工核对状态", recovered
            )
        try:
            cursor = max(0, int(db.kv_get(_ADMISSION_CURSOR_KEY, "0") or 0))
        except (TypeError, ValueError):
            cursor = 0
        due = rss_repo.list_due_rss_subscriptions()
        # 失败刷新不应伪造 last_refreshed_at；独立记录最后一次真实准入，
        # 让超过并发窗口的订阅也有执行机会，重启后继续而非总从最小 ID 开始。
        ordered = [row for row in due if int(row["id"]) > cursor]
        ordered.extend(row for row in due if int(row["id"]) <= cursor)
        count = 0
        for row in ordered:
            sub_id = int(row["id"])
            worker = threading.Thread(
                target=self._execute,
                args=(
                    sub_id,
                    str(row["action"] or "subscribe"),
                    rss_subscription_refresh_revision(row),
                ),
                name=f"rss-refresh-{sub_id}",
                daemon=True,
            )
            with self._lock:
                # stop() 与任务准入共用一把锁，禁止关机窗口再启动新 worker。
                if not self._accepting or self._stop_event.is_set():
                    break
                if len(self._running_ids) >= _MAX_CONCURRENT_REFRESHES:
                    break
                if sub_id in self._running_ids:
                    continue
                self._running_ids.add(sub_id)
                self._workers[sub_id] = worker
                try:
                    worker.start()
                except Exception:
                    self._running_ids.discard(sub_id)
                    self._workers.pop(sub_id, None)
                    raise
                db.kv_set(_ADMISSION_CURSOR_KEY, str(sub_id))
            count += 1
        return count

    def _run_cleanup_if_due(self) -> int:
        current = time.monotonic()
        if self._last_cleanup_at and current - self._last_cleanup_at < self._cleanup_interval_seconds:
            return 0
        deleted = rss_repo.purge_processed_rss_entries(retention_days=7)
        self._last_cleanup_at = current
        if deleted:
            logger.info(f"已清理 {deleted} 条超过 7 天的已处理 RSS 条目")
        return deleted

    def _execute(self, sub_id: int, action: str, expected_revision: str = "") -> None:
        try:
            engine = RSSEngine()
            result = (
                engine.auto_download(sub_id, expected_revision=expected_revision, scheduled=True)
                if action == "download"
                else engine.refresh(sub_id, expected_revision=expected_revision, scheduled=True)
            )
            if result.get("busy"):
                logger.debug("RSS 周期刷新跳过 sub#%s", sub_id)
            elif result.get("conflict"):
                logger.debug("RSS 周期刷新取消 sub#%s", sub_id)
            elif result.get("error"):
                logger.warning("RSS 周期任务失败 sub#%s", sub_id)
                self._notify_issue(
                    sub_id,
                    str(result.get("error_code") or "error"),
                    [("状态", "刷新失败，请检查订阅源")],
                    feed_failure_id=engine.feed_failure_id,
                )
            else:
                # 多源刷新和下载各自结算，避免下载结果待核对时掩盖部分源失效。
                if result.get("partial") or (result.get("refresh") or {}).get("partial"):
                    logger.warning("RSS 周期刷新部分完成 sub#%s", sub_id)
                    self._notify_issue(
                        sub_id, "partial_refresh", [("状态", "部分订阅源刷新失败")],
                        feed_failure_id=engine.feed_failure_id,
                    )
                self._report_entry_failures(sub_id, result)
        except Exception as exc:
            logger.warning("RSS 周期任务异常 sub#%s type=%s", sub_id, type(exc).__name__)
            self._notify_issue(
                sub_id,
                f"exception:{type(exc).__name__}",
                [("状态", "周期任务异常，请检查运行日志")],
            )
        finally:
            with self._lock:
                self._running_ids.discard(sub_id)
                current = self._workers.get(sub_id)
                if current is threading.current_thread():
                    self._workers.pop(sub_id, None)

    def _report_entry_failures(self, sub_id: int, result: dict, *, retry_on_change: bool = True) -> None:
        failures = {item["id"]: item for item in result.get("failure_details") or []}
        failed = int(result.get("failed") or 0)
        unknown = int(result.get("outcome_unknown_count") or 0)
        current_batch = bool(failed or unknown)
        summary = rss_repo.get_rss_failure_summary(sub_id, entry_ids=tuple(failures) if current_batch else None)
        for entry_id in summary["resolved_ids"]:
            failed = max(0, failed - 1)
            if failures.pop(entry_id).get("review_required"):
                unknown = max(0, unknown - 1)
        if current_batch and not (failed or unknown):
            return
        # 本轮有失败时只说明本轮，空轮次则继续提醒尚未处理的终态失败。
        # 并发冲突等没有持久失败记录时仍保留实际回执，不能宣布成功。
        if not current_batch:
            failed, unknown = summary["failed_count"], summary["outcome_unknown_count"]
        if not (failed or unknown):
            self._clear_issue(sub_id, keep_pending_entries=True)
            return
        logger.warning(
            "RSS 周期下载%s sub#%s outcome_unknown=%s failed=%s",
            "结果待核对" if unknown else "部分失败", sub_id, unknown, failed,
        )
        code, fields, lines, reason_codes = rss_entry_alert_content(summary, failures, failed, unknown)
        snapshot_changed = self._notify_issue(
            sub_id, code, fields, lines=lines, reason_codes=reason_codes, identity=summary["identity"],
            entry_ids=tuple(failures) if current_batch else None, tracked_ids=summary["failed_ids"],
        )
        if snapshot_changed and retry_on_change:
            # 空轮次只补报终态失败，本批仍可重试的失败要在当前轮重新汇总。
            self._report_entry_failures(sub_id, result, retry_on_change=False)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_due()
            except Exception as exc:
                log_throttled(
                    logger, logging.WARNING, f"rss-scheduler:{type(exc).__name__}",
                    "RSS 调度检查失败 type=%s", type(exc).__name__,
                )
            self._wake_event.wait(timeout=30)
            self._wake_event.clear()


_scheduler = RSSScheduler()


def get_rss_scheduler() -> RSSScheduler:
    return _scheduler
