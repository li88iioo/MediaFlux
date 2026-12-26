"""RSS 订阅、条目状态机与诊断的数据访问。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Collection, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo
from typing import Any, Iterable

from app.modules.media_identity import build_media_key, normalize_tmdb_id, parse_episode_label
from app import database as db
from app.repositories.download_requests import (
    RSS_UNCERTAIN_CODES, RSS_UNCERTAIN_SQL, download_target_unsettled_sql, list_media_download_owners,
)


_RSS_RETRY_PREFIX = "rss.scheduler.retry."
_RSS_AUTO_CLAIM_PREFIX = "rss.delivery.auto_claim."
_RSS_RETRY_JOIN = f" LEFT JOIN settings_kv retry ON retry.key='{_RSS_RETRY_PREFIX}' || i.id "
# last_refreshed_at 始终表示成功刷新。失败后的等待与正常周期分别计算，取较晚者。
_RSS_DUE = """i.enabled=1 AND i.refresh_interval_minutes>0 AND MAX(
    CASE WHEN datetime(i.last_refreshed_at) IS NULL THEN ''
         ELSE datetime(i.last_refreshed_at, '+' || i.refresh_interval_minutes || ' minutes') END,
    COALESCE(datetime(retry.updated_at, '+' || retry.value || ' minutes'), '')
) <= datetime(?)"""


_RSS_TIMEZONE = ZoneInfo("Asia/Shanghai")
_ISO_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}.*")


def rss_publication_time(value: str | None) -> str | None:
    """订阅刷新和日历按北京时间归日，无偏移量的旧记录保留原时间。"""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        if len(raw) == 10:
            day = date.fromisoformat(raw).isoformat()
            return day if day == raw else None
        timestamp = datetime.fromisoformat(raw) if _ISO_TIMESTAMP.fullmatch(raw) else parsedate_to_datetime(raw)
        if timestamp.tzinfo is not None:
            offset = timestamp.utcoffset()
            if offset is not None and abs(offset) > timedelta(hours=14):
                return None
            timestamp = timestamp.astimezone(_RSS_TIMEZONE).replace(tzinfo=None)
        return timestamp.isoformat(sep=" ", timespec="seconds")
    except (ValueError, OverflowError):
        return None


def rss_alert_key(sub_id: int, *, feed: bool = False) -> str:
    return f"rss.scheduler.alert_signature.{sub_id}" + (".feed" if feed else "")


def _pending_rss_alert_ids(conn: sqlite3.Connection, event_key: str) -> list[int]:
    return [row["id"] for row in conn.execute(
        "SELECT id FROM telegram_notification_outbox "
        "WHERE event_key GLOB ? AND topic='rss' AND status IN ('pending','retry_wait') "
        "AND COALESCE(message_id,0)=0 AND COALESCE(delivered_revision,0)=0",
        (f"tg:event:rss:{event_key}:*",),
    )]


def _rss_alert_entry_ids(alert: Any) -> list[int] | None:
    ids = alert.get("entry_ids") if isinstance(alert, dict) else None
    return ids if isinstance(ids, list) and all(type(item) is int for item in ids) else None


def clear_rss_alert(
    conn: sqlite3.Connection, sub_id: int, *, feed: bool, replacement_event_key: str = "",
    keep_pending_entries: bool = False,
) -> None:
    """同一写事务内结束告警和未发出的通知，保留已发送回执和同一事件的重试。"""
    # 升级前两类告警共用基础键，按原签名区分；损坏的历史仅在条目恢复时清除。
    alerts = conn.execute(
        "SELECT key,CASE WHEN json_valid(value) THEN json_extract(value,'$.event_key') END,value "
        "FROM settings_kv WHERE key IN (?,?) AND value!='' AND "
        "COALESCE(CASE WHEN json_valid(value) THEN COALESCE(json_extract(value,'$.signature[0]'),"
        "json_extract(value,'$[0]')) END IN ('all_sources_failed','partial_refresh'),0)=?",
        (rss_alert_key(sub_id), rss_alert_key(sub_id, feed=feed), feed),
    ).fetchall()
    for key, event_key, value in alerts:
        if replacement_event_key and event_key == replacement_event_key:
            continue
        if keep_pending_entries and event_key and _pending_rss_alert_ids(conn, event_key):
            tracked = _rss_alert_entry_ids(json.loads(value))
            if tracked and get_rss_failure_summary(sub_id, entry_ids=tracked, connection=conn)["failed_count"]:
                continue
        stamp = db.now()
        conn.execute("UPDATE settings_kv SET value='',updated_at=? WHERE key=?", (stamp, key))
        if event_key:
            from app.repositories.telegram_notifications import suppress_rss_alert
            suppress_rss_alert(conn, sub_id, str(event_key), stamp)


def _rebuild_rss_entry_alert(conn: sqlite3.Connection, sub_id: int, alert: dict, summary: dict) -> str | None:
    if not summary["failed_count"]:
        clear_rss_alert(conn, sub_id, feed=False)
        return None

    from app.modules.rss_scheduler import rss_alert_signature, rss_entry_alert_content, rss_issue_event
    from app.modules.telegram_notification_center import serialize_notification_event

    code, fields, lines, reasons = rss_entry_alert_content(
        summary, {}, summary["failed_count"], summary["outcome_unknown_count"],
    )
    subscription = conn.execute("SELECT name FROM rss_items WHERE id=?", (sub_id,)).fetchone()
    payload = serialize_notification_event(rss_issue_event(sub_id, subscription["name"] if subscription else "", fields, lines))
    signature = list(rss_alert_signature(code, fields, reasons, summary["identity"]))
    if alert["signature"] != signature:
        alert["signature"] = signature
        alert["entry_ids"] = summary["failed_ids"]
        db.kv_set_conn(conn, rss_alert_key(sub_id), json.dumps(alert, ensure_ascii=False, separators=(",", ":")))
    return payload


def refresh_rss_alert_publication(
    conn: sqlite3.Connection, sub_id: int, event_key: str, payload: str,
) -> str | None:
    """入队和领取时在写事务内核对原事件，重算仍未完成的条目。"""
    state = conn.execute(
        "SELECT value FROM settings_kv WHERE key IN (?,?) AND "
        "CASE WHEN json_valid(value) THEN json_extract(value,'$.event_key') END=?",
        (rss_alert_key(sub_id), rss_alert_key(sub_id, feed=True), event_key),
    ).fetchone()
    if state is None:
        return None
    alert = json.loads(state["value"])
    tracked = _rss_alert_entry_ids(alert)
    if not tracked:
        return payload
    summary = get_rss_failure_summary(sub_id, entry_ids=tracked, connection=conn)
    if summary["resolved_ids"] or summary["identity"] != alert["signature"][-1]:
        return _rebuild_rss_entry_alert(conn, sub_id, alert, summary)
    return payload


def _reconcile_resolved_entry_alerts(conn: sqlite3.Connection, settled: Sequence[sqlite3.Row]) -> None:
    """在回执事务内更新尚未领取的失败消息，保留已领取和已送达的内容。"""
    by_subscription: dict[int, set[int]] = {}
    for row in settled:
        by_subscription.setdefault(row["rss_item_id"], set()).add(row["id"])
    for sub_id, resolved in by_subscription.items():
        key = rss_alert_key(sub_id)
        state = conn.execute(
            "SELECT value FROM settings_kv WHERE key=? AND CASE WHEN json_valid(value) THEN "
            "COALESCE(json_extract(value,'$.signature[0]'), json_extract(value,'$[0]')) END "
            "IN ('outcome_unknown','partial_failure')", (key,),
        ).fetchone()
        if state is None:
            continue
        if not conn.execute(
            "SELECT 1 FROM rss_entries WHERE rss_item_id=? AND status='failed' AND COALESCE(processed,0)=0 LIMIT 1",
            (sub_id,),
        ).fetchone():
            clear_rss_alert(conn, sub_id, feed=False)
            continue
        alert = json.loads(state["value"])
        event_key = alert.get("event_key") if isinstance(alert, dict) else ""
        if not event_key or not (pending := _pending_rss_alert_ids(conn, event_key)):
            continue
        tracked = _rss_alert_entry_ids(alert)
        if tracked is None:
            # 无法从历史正文核实原成员，撤下这条待发消息。
            clear_rss_alert(conn, sub_id, feed=False)
            continue
        if resolved.isdisjoint(tracked):
            continue
        summary = get_rss_failure_summary(sub_id, entry_ids=tracked, connection=conn)
        if (payload := _rebuild_rss_entry_alert(conn, sub_id, alert, summary)) is not None:
            conn.executemany(
                "UPDATE telegram_notification_outbox SET event_json=?,revision=revision+1 WHERE id=?",
                [(payload, notification_id) for notification_id in pending],
            )


def defer_failed_rss_refresh(conn: sqlite3.Connection, sub_id: int) -> None:
    """调用方已持有写锁并核对订阅版本；仅为启用了周期刷新的订阅调用。"""
    key = f"{_RSS_RETRY_PREFIX}{sub_id}"
    previous = conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
    minutes = min(60, int(previous["value"]) * 2) if previous else 5
    db.kv_set_conn(conn, key, str(minutes))


def feed_failure_key(sub_id: int) -> str:
    return f"rss.scheduler.feed_failure.{sub_id}"


def _clear_rss_refresh_state(conn: sqlite3.Connection, sub_id: int) -> None:
    conn.execute("DELETE FROM settings_kv WHERE key IN (?,?)",
                 (f"{_RSS_RETRY_PREFIX}{sub_id}", feed_failure_key(sub_id)))


def add_rss_subscription(name: str, urls: str, exclude_keywords: str = "",
                         refresh_cron: str = "", parser: str = "mikan",
                         action: str = "subscribe", enabled: int = 1,
                         refresh_interval_minutes: int = 0,
                         download_method: str = "", qb_save_path: str = "",
                         gy_target_dir: str = "", gy_target_dir_name: str = "",
                         *, media_tmdb_id: str = "", media_default_season: int = 1,
                         skip_existing_episodes: int = 0, connection: sqlite3.Connection | None = None) -> int:
    timestamp = db.now()
    normalized_tmdb_id = normalize_tmdb_id(media_tmdb_id) if media_tmdb_id else ""
    normalized_season = media_default_season
    if not 0 <= normalized_season <= 100:
        raise ValueError("默认季号必须在 0 到 100 之间")
    if skip_existing_episodes and not normalized_tmdb_id:
        raise ValueError("启用媒体库去重前必须填写 TMDB ID")
    with nullcontext(connection) if connection is not None else db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO rss_items(name,enabled,refresh_cron,refresh_interval_minutes,urls,parser,"
            "exclude_keywords,action,download_method,qb_save_path,gy_target_dir,gy_target_dir_name,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (name, enabled, refresh_cron, max(0, (refresh_interval_minutes or 0)), urls, parser,
             exclude_keywords, action, download_method, qb_save_path, gy_target_dir,
             gy_target_dir_name, timestamp, timestamp),
        )
        assert cur.lastrowid is not None
        sub_id = cur.lastrowid
        if normalized_tmdb_id:
            conn.execute(
                "INSERT INTO rss_media_bindings(rss_item_id,tmdb_id,default_season,"
                "skip_existing_episodes,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (sub_id, normalized_tmdb_id, normalized_season,
                 1 if skip_existing_episodes else 0, timestamp, timestamp),
            )
        return sub_id


def _rss_subscription_select() -> str:
    return (
        "SELECT i.*,COALESCE(b.tmdb_id,'') AS media_tmdb_id,"
        "COALESCE(b.default_season,1) AS media_default_season,"
        "COALESCE(b.skip_existing_episodes,0) AS skip_existing_episodes "
        "FROM rss_items i LEFT JOIN rss_media_bindings b ON b.rss_item_id=i.id"
    )


def list_rss_subscriptions(*, limit: int | None = None, after_id: int | None = None) -> list[sqlite3.Row]:
    with db.get_conn() as conn:
        query = _rss_subscription_select() + (" WHERE i.id>?" if after_id is not None else "") + " ORDER BY i.id ASC"
        args = [after_id] if after_id is not None else []
        if limit is not None:
            query += " LIMIT ?"
            args.append(limit)
        return conn.execute(query, args).fetchall()


def list_enabled_rss_subscriptions() -> list[sqlite3.Row]:
    """返回全部启用订阅，供服务端受控批量刷新生成完整快照。"""
    with db.get_conn() as conn:
        return conn.execute(
            _rss_subscription_select() + " WHERE i.enabled=1 ORDER BY i.id ASC"
        ).fetchall()


def get_rss_stats() -> dict[str, int]:
    with db.get_conn() as conn:
        subscriptions = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN enabled=1 AND refresh_interval_minutes>0 THEN 1 ELSE 0 END) AS active "
            "FROM rss_items"
        ).fetchone()
        entries = conn.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN COALESCE(processed,0)=0 AND status='pending' THEN 1 ELSE 0 END) AS pending "
            "FROM rss_entries"
        ).fetchone()
    return {
        "subscription_total": int((subscriptions["total"] if subscriptions else 0) or 0),
        "active_subscriptions": int((subscriptions["active"] if subscriptions else 0) or 0),
        "entry_total": int((entries["total"] if entries else 0) or 0),
        "pending_total": int((entries["pending"] if entries else 0) or 0),
    }


def get_rss_subscription(
    sub_id: int, *, connection: sqlite3.Connection | None = None, due_only: bool = False,
) -> sqlite3.Row | None:
    """在单次读取中核对订阅配置与周期刷新资格。"""
    query = _rss_subscription_select()
    if due_only:
        query += _RSS_RETRY_JOIN + f" WHERE i.id=? AND {_RSS_DUE}"
    else:
        query += " WHERE i.id=?"
    with nullcontext(connection) if connection is not None else db.get_conn() as conn:
        return conn.execute(query, (sub_id, db.now()) if due_only else (sub_id,)).fetchone()


def feed_key(parser: str, url: str) -> str:
    """仅存来源指纹，订阅地址可能包含个人订阅参数。"""
    return hashlib.sha256(f"{parser}\n{url.strip()}".encode()).hexdigest()


def feed_keys(parser: str, urls: str) -> set[str]:
    return {feed_key(parser, line) for line in (urls or "").splitlines() if line.strip()}


_RETIRED_FEED = "订阅来源已移除"


def _retire_feeds(conn: sqlite3.Connection, sub_id: int, old: set[str], current: set[str]) -> None:
    # v51 的 GUID 在原订阅的所有地址间共享。人工决定只覆盖原来的地址。
    if len(old) > 1:
        _save_manual_skips(conn, "e.rss_item_id=? AND e.feed_key=''", (sub_id,))
    legacy = next(iter(old)) if len(old) == 1 else "retired"
    conn.execute("UPDATE rss_entries SET feed_key=? WHERE rss_item_id=? AND feed_key=''", (legacy, sub_id))
    removed = [row[0] for row in conn.execute(
        "SELECT id FROM rss_entries WHERE rss_item_id=? AND status='pending' "
        "AND feed_key NOT IN (SELECT value FROM json_each(?))", (sub_id, json.dumps(sorted(current))),
    )]
    skip_pending_rss_entries(conn, removed, reason=_RETIRED_FEED)


def _retire_released_rss_entries(conn: sqlite3.Connection, rows: Sequence[sqlite3.Row]) -> None:
    sources: dict[int, set[str]] = {}
    removed = []
    for row in rows:
        sub_id = row["rss_item_id"]
        if sub_id not in sources:
            subscription = conn.execute("SELECT parser,urls FROM rss_items WHERE id=?", (sub_id,)).fetchone()
            sources[sub_id] = feed_keys(subscription["parser"], subscription["urls"]) if subscription else set()
        if row["feed_key"] and row["feed_key"] not in sources[sub_id]:
            removed.append(row["id"])
    skip_pending_rss_entries(conn, removed, reason=_RETIRED_FEED)


def _update_rss_subscription_in_connection(
    conn: sqlite3.Connection,
    sub_id: int,
    fields: dict,
    *,
    timestamp: str,
) -> None:
    base_allowed = {
        "name", "enabled", "refresh_cron", "refresh_interval_minutes",
        "last_refreshed_at", "urls", "parser", "exclude_keywords", "action",
        "download_method", "qb_save_path", "gy_target_dir", "gy_target_dir_name",
    }
    binding_keys = {
        "media_tmdb_id", "media_default_season", "skip_existing_episodes",
    }
    if fields.keys() & (base_allowed | binding_keys):
        _clear_rss_refresh_state(conn, sub_id)
    if fields.keys() & {"urls", "parser"}:
        source = conn.execute("SELECT urls,parser FROM rss_items WHERE id=?", (sub_id,)).fetchone()
        if source:
            old = feed_keys(source["parser"], source["urls"])
            current = feed_keys(fields.get("parser", source["parser"]), fields.get("urls", source["urls"]))
            if old != current:
                _retire_feeds(conn, sub_id, old, current)
                clear_rss_alert(conn, sub_id, feed=True)
    sets: list[str] = []
    vals: list[object] = []
    for key, value in fields.items():
        if key in base_allowed:
            sets.append(f"{key}=?")
            vals.append(value)
    if sets:
        if set(fields) - {"last_refreshed_at"}:
            sets.append("updated_at=?")
            vals.append(timestamp)
        vals.append(sub_id)
        conn.execute(f"UPDATE rss_items SET {', '.join(sets)} WHERE id=?", vals)

    if binding_keys & fields.keys():
        current = conn.execute(
            "SELECT tmdb_id,default_season,skip_existing_episodes "
            "FROM rss_media_bindings WHERE rss_item_id=?", (sub_id,),
        ).fetchone()
        raw_tmdb_id = str(fields.get(
            "media_tmdb_id", current["tmdb_id"] if current else ""
        ) or "").strip()
        tmdb_id = normalize_tmdb_id(raw_tmdb_id) if raw_tmdb_id else ""
        default_season = int(fields.get(
            "media_default_season", current["default_season"] if current else 1
        ) or 0)
        if not 0 <= default_season <= 100:
            raise ValueError("默认季号必须在 0 到 100 之间")
        skip_existing = 1 if fields.get(
            "skip_existing_episodes",
            current["skip_existing_episodes"] if current else 0,
        ) else 0
        if not tmdb_id:
            conn.execute(
                "DELETE FROM rss_media_bindings WHERE rss_item_id=?", (sub_id,)
            )
        else:
            conn.execute(
                "INSERT INTO rss_media_bindings(rss_item_id,tmdb_id,default_season,"
                "skip_existing_episodes,created_at,updated_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(rss_item_id) DO UPDATE SET tmdb_id=excluded.tmdb_id,"
                "default_season=excluded.default_season,"
                "skip_existing_episodes=excluded.skip_existing_episodes,"
                "updated_at=excluded.updated_at",
                (sub_id, tmdb_id, default_season, skip_existing, timestamp, timestamp),
            )


def update_rss_subscription(
    sub_id: int,
    fields: dict,
    *,
    connection: sqlite3.Connection | None = None,
) -> None:
    """原子更新订阅；传入连接时复用调用方的事务与写锁。"""
    if not fields:
        return
    timestamp = db.now()
    if connection is not None:
        _update_rss_subscription_in_connection(
            connection, sub_id, fields, timestamp=timestamp
        )
        return
    with db.get_conn() as conn:
        _update_rss_subscription_in_connection(conn, sub_id, fields, timestamp=timestamp)


def delete_rss_subscription(sub_id: int, *, connection: sqlite3.Connection | None = None) -> None:
    with nullcontext(connection) if connection is not None else db.get_conn() as conn:
        _clear_rss_refresh_state(conn, sub_id)
        clear_rss_alert(conn, sub_id, feed=True)
        clear_rss_alert(conn, sub_id, feed=False)
        conn.execute("DELETE FROM rss_entries WHERE rss_item_id=?", (sub_id,))
        conn.execute("DELETE FROM rss_items WHERE id=?", (sub_id,))



_RSS_MEDIA_DUPLICATE_REASON = "相同 TMDB 剧集已在 RSS 队列或下载记录中"
RSS_LIBRARY_SKIP_REASON = "媒体库已存在该剧集"
_RSS_REQUEST_JOIN = (
    " LEFT JOIN download_requests r ON r.id=e.download_request_id "
)
_RSS_SELECTED_BACKEND = "CASE e.download_backend WHEN 'qb' THEN r.qb_status WHEN 'guangya' THEN r.gy_status END"
_RSS_NO_REQUEST = (
    "e.download_request_id IS NULL AND NOT EXISTS ("
    "SELECT 1 FROM download_request_keys k WHERE k.request_key=e.download_request_key)"
)
_RSS_TARGET_UNSTARTED = (
    "(r.status='pending' AND COALESCE(r.qb_status,'')='' AND COALESCE(r.gy_status,'')='') "
    "OR (r.status IN ('submitting','submitted','downloading','completed','manual_review') "
    "AND r.targets IN ('qb','guangya') AND e.download_backend IN ('qb','guangya') "
    f"AND r.targets<>e.download_backend AND COALESCE(({_RSS_SELECTED_BACKEND}),'')='')"
)


def rss_subscription_has_unsettled_deliveries(conn: sqlite3.Connection, sub_id: int) -> bool:
    """删除订阅前保留仍被下载或后处理使用的条目归属。"""
    return conn.execute(
        "SELECT 1 FROM rss_entries e" + _RSS_REQUEST_JOIN
        + "WHERE e.rss_item_id=? AND (e.status='submitting' "
        "OR r.status IN ('pending','submitting','submitted','downloading','outcome_unknown','manual_review') "
        "OR (r.status!='cancelled' AND (" + download_target_unsettled_sql("e.download_backend") + "))) LIMIT 1",
        (sub_id,),
    ).fetchone() is not None


class RSSEntryStateChangedError(ValueError):
    """领取后的条目已被另一操作改变；迟到提交不得覆盖当前状态。"""


class RSSMediaAlreadyClaimedError(ValueError):
    """同集的另一条目已开始消费；本条目已经事务性标记为自动跳过。"""


class RSSMediaDownloadInFlight(ValueError):
    """同一集的媒体订阅仍占用本后端，RSS 条目继续待处理。"""

    def __init__(self, request_id: int) -> None:
        super().__init__("该剧集已有同目标的订阅下载")
        self.request_id = request_id


def _rss_delivery_failed_sql(entry: str = "e") -> str:
    backend = _RSS_SELECTED_BACKEND.replace("e.", f"{entry}.")
    return (
        f"({entry}.status!='skipped' AND (r.status='failed' OR ({backend})='failed' "
        f"OR ({entry}.download_backend='guangya' AND r.gy_status='completed' AND r.organize_status='failed')))"
    )


def _rss_delivery_review_sql() -> str:
    # 旧请求若无法定位核验目标，仍保留整单的核验提示。
    return (
        "((r.id IS NULL AND e.download_request_key!='' AND e.status='downloaded') "
        f"OR ({_RSS_SELECTED_BACKEND}) IN ('outcome_unknown','manual_review') "
        "OR (r.status='manual_review' AND (COALESCE(e.download_backend,'') NOT IN ('qb','guangya') "
        "OR (COALESCE(r.qb_status,'') NOT IN ('outcome_unknown','manual_review') "
        "AND COALESCE(r.gy_status,'') NOT IN ('outcome_unknown','manual_review')))))"
    )


# 日报按条目统计一次。受理之后发生的失败、待核对沿用列表的真实交付归属。
RSS_SUMMARY_ROWS = (
    "(SELECT e.id,e.title,e.processed_at,e.submitted_at,e.created_at,e.failed_at,"
    f"CASE WHEN e.status IN ('failed','downloaded') AND {_rss_delivery_failed_sql()} THEN 'failed' "
    f"WHEN e.status IN ('failed','downloaded') AND ({_rss_delivery_review_sql()} "
    f"OR (r.id IS NULL AND e.failure_code IN {RSS_UNCERTAIN_SQL})) THEN 'attention' "
    "ELSE e.status END AS status FROM rss_entries e" + _RSS_REQUEST_JOIN + ") r"
)


def _rss_delivery_retry_sql(entry: str = "e") -> str:
    backend = _RSS_SELECTED_BACKEND.replace("e.", f"{entry}.")
    return (
        "(r.status IN ('failed','completed','resubmitted') "
        "AND COALESCE(r.qb_status,'') NOT IN ('submitting','submitted','downloading','outcome_unknown','manual_review') "
        "AND COALESCE(r.gy_status,'') NOT IN ('submitting','submitted','downloading','outcome_unknown','manual_review') "
        f"AND ({backend})='failed')"
    )



def rss_retry_source_is_safe(source, target: str) -> bool:
    """统一重提创建事务使用：RSS 只授权确定失败，不代替用户确认未知结果。"""
    active = {"submitting", "submitted", "downloading", "outcome_unknown", "manual_review"}
    return (
        target in {"qb", "guangya"}
        and source["status"] in {"failed", "completed", "resubmitted"}
        and source["qb_status"] not in active
        and source["gy_status"] not in active
        and source["qb_status" if target == "qb" else "gy_status"] == "failed"
    )

def _rss_delivery_columns() -> str:
    # 交付只读取稳定请求关联；内容 key 不再决定历史回执的所有者。
    return (
        "r.id AS delivery_request_id,r.status AS delivery_status,"
        f"({_RSS_SELECTED_BACKEND}) AS delivery_backend_status,"
        "COALESCE(CASE WHEN e.download_backend='guangya' AND r.gy_status='completed' "
        "AND r.organize_status='failed' THEN NULLIF(r.organize_error,'') END,r.error,'') AS delivery_error,"
        f"COALESCE({_rss_delivery_failed_sql()},0) AS delivery_failed,"
        "COALESCE((e.status='downloaded' OR (e.status='failed' AND e.failure_code IN "
        f"{RSS_UNCERTAIN_SQL})) "
        f"AND {_rss_delivery_retry_sql()},0) AS delivery_retryable,"
        f"COALESCE({_rss_delivery_review_sql()},0) AS delivery_review_required"
    )


def _rss_media_blocker(conn, media_key: str, *, exclude_id: int = 0, binding: bool = False):
    # pending 只是发现，不是消费凭据。绑定时忽略尚未绑定的批量 submitting：
    # 同批确认可一次 claim 多条，但第一个绑定身份的条目才获得外部提交权。
    # 取消仅释放所选后端的消费权；另一后端的根状态、无归属的历史回执不能代替此证据。
    return conn.execute(
        "SELECT e.id FROM rss_entry_media m JOIN rss_entries e ON e.id=m.rss_entry_id "
        + _RSS_REQUEST_JOIN +
        "WHERE m.media_key=? AND e.id!=? "
        f"AND COALESCE(({_RSS_SELECTED_BACKEND}),'')!='cancelled' AND ("
        "e.status='submitting' "
        + ("AND e.download_request_key!='' " if binding else "") +
        f"OR (e.status='downloaded' AND NOT COALESCE({_rss_delivery_failed_sql()},0)) "
        "OR (e.status='failed' AND COALESCE(e.processed,0)=0 AND e.failure_code IN "
        f"{RSS_UNCERTAIN_SQL} "
        f"AND NOT COALESCE({_rss_delivery_retry_sql()},0)) "
        f"OR (e.status!='skipped' AND (r.status='manual_review' OR ({_RSS_SELECTED_BACKEND}) "
        "IN ('submitting','submitted','downloading','outcome_unknown','manual_review')))) LIMIT 1",
        (media_key, exclude_id),
    ).fetchone()


def _complete_rss_download_payload(previous: str, incoming: str) -> str | None:
    from app.modules.download_dispatcher import normalize_download_url

    try:
        old = json.loads(previous or "{}")
        if not isinstance(old, dict) or str(old.get("torrent_url") or "").strip():
            return None
        if link := str(old.get("link") or "").strip():
            try:
                normalize_download_url(link)
            except ValueError:
                pass
            else:
                return None
        new = json.loads(incoming or "{}")
        if not isinstance(new, dict):
            return None
        field = "torrent_url" if str(new.get("torrent_url") or "").strip() else "link"
        value = str(new.get(field) or "").strip()
        normalize_download_url(value)
    except (TypeError, ValueError):
        return None
    return json.dumps({**old, field: value, "content_type": str(new.get("content_type") or "")}, ensure_ascii=False)


def add_rss_entry_with_media(
    sub_id: int,
    title: str,
    guid: str,
    *,
    feed_key: str = "",
    pub_date: str = "",
    payload: str = "",
    media_key: str = "",
    tmdb_id: str = "",
    season: int | None = None,
    episode: int | None = None,
    skip_reason: str = "",
    reassess_library_skip: bool = False,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """按 guid 与可信 media_key 去重；传入连接时加入调用方的写事务。"""
    if connection is None:
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            return add_rss_entry_with_media(
                sub_id, title, guid, feed_key=feed_key, pub_date=pub_date, payload=payload,
                media_key=media_key, tmdb_id=tmdb_id, season=season,
                episode=episode, skip_reason=skip_reason, reassess_library_skip=reassess_library_skip, connection=conn,
            )
    timestamp = db.now()
    if not feed_key:
        source = connection.execute("SELECT parser,urls FROM rss_items WHERE id=?", (sub_id,)).fetchone()
        if source:
            keys = feed_keys(source["parser"], source["urls"])
            if len(keys) == 1:
                feed_key = next(iter(keys))
    normalized_key = (media_key or "").strip()
    normalized_reason = (skip_reason or "").strip()[:160]
    # 同集候选在绑定时被跳过，只留下认领时间。没有投递身份或失败记录时仍可重评。
    duplicate_guid = connection.execute(
        "SELECT e.id,e.title,e.payload,e.status,e.processed_at,e.feed_key,e.pub_date,"
        "m.tmdb_id,m.media_key,m.season,m.episode,m.skip_reason,"
        "(COALESCE(e.processed,0)=(e.status='skipped') AND e.download_request_id IS NULL "
        "AND e.download_request_key='' AND e.download_backend='' "
        "AND (COALESCE(e.submitted_at,'')='' OR (e.status='skipped' AND m.skip_reason=?)) "
        "AND e.failure_code='' AND e.failure_retryable=0 AND e.retry_count=0 AND COALESCE(e.failed_at,'')='') AS unconsumed,"
        "(e.status='failed' AND COALESCE(e.processed,0)=0 AND e.failure_code='missing_torrent_url' "
        "AND e.download_request_id IS NULL AND e.download_request_key='' AND e.download_backend='' "
        "AND e.retry_count=0 AND e.failure_retryable=0) AS missing_download "
        "FROM rss_entries e "
        "LEFT JOIN rss_entry_media m ON m.rss_entry_id=e.id "
        "WHERE e.rss_item_id=? AND e.guid=? AND e.feed_key IN (?,'') ORDER BY e.feed_key=? DESC LIMIT 1",
        (_RSS_MEDIA_DUPLICATE_REASON, sub_id, guid, feed_key, feed_key),
    ).fetchone()
    duplicate_result = {"id": None, "status": "duplicate_guid", "skip_reason": ""}
    completed_payload = None
    if (duplicate_guid is not None and feed_key and duplicate_guid["feed_key"] == feed_key
            and duplicate_guid["title"] == title):
        # 同源原条目可纠正时区或补齐未消费的附件，保留人工状态及投递回执。
        if pub_date and duplicate_guid["pub_date"] != pub_date:
            connection.execute("UPDATE rss_entries SET pub_date=? WHERE id=?", (pub_date, duplicate_guid["id"]))
        if duplicate_guid["missing_download"] or (duplicate_guid["status"] == "pending" and duplicate_guid["unconsumed"]):
            completed_payload = _complete_rss_download_payload(duplicate_guid["payload"], payload)
    if duplicate_guid is not None and (
        (not duplicate_guid["unconsumed"] and completed_payload is None) or duplicate_guid["title"] != title
    ):
        return duplicate_result
    # 原来源重新返回条目后才重评，编辑订阅地址本身不会放回下载队列。
    restored_feed = duplicate_guid is not None and (
        bool(feed_key) and duplicate_guid["feed_key"] == feed_key and duplicate_guid["status"] == "skipped"
        and duplicate_guid["skip_reason"] == _RETIRED_FEED
    )
    clear_pending_binding = False
    if duplicate_guid is not None and not restored_feed and completed_payload is None:
        # 只重评未消费、来源未变的自动发现结果；不改写用户选择或下载回执。
        if not tmdb_id:
            # 识别失败同样会得到空 TMDB ID，因此在写事务中确认订阅确实已经解绑。
            clear_pending_binding = (
                duplicate_guid["status"] == "pending"
                and bool(feed_key and duplicate_guid["feed_key"] == feed_key)
                and bool(duplicate_guid["tmdb_id"]) and not duplicate_guid["skip_reason"]
                and connection.execute(
                    "SELECT 1 FROM rss_media_bindings WHERE rss_item_id=?", (sub_id,),
                ).fetchone() is None
            )
            if not clear_pending_binding:
                return duplicate_result
        elif duplicate_guid["status"] == "pending":
            # 多集条目只有剧目绑定。单集库存未知时，仍不放行旧绑定。
            same_identity = (duplicate_guid["tmdb_id"], duplicate_guid["media_key"]) == (tmdb_id, normalized_key)
            if duplicate_guid["skip_reason"] or (
                not normalized_reason and (not reassess_library_skip or same_identity)
            ):
                return duplicate_result
        elif not (duplicate_guid["status"] == "skipped" and duplicate_guid["tmdb_id"] and (
            duplicate_guid["skip_reason"] == _RSS_MEDIA_DUPLICATE_REASON or (
                duplicate_guid["skip_reason"] == RSS_LIBRARY_SKIP_REASON and reassess_library_skip
            )
        )):
            return duplicate_result
        try:
            sources = [
                (value.get("link", ""), value.get("torrent_url", "")) if isinstance(value, dict) else ("", "")
                for value in (json.loads(duplicate_guid["payload"] or "{}"), json.loads(payload or "{}"))
            ]
            # 无单集键的待处理发现可补充本轮核实的剧目；已有单集键须与原季集一致。
            valid_prior_identity = duplicate_guid["tmdb_id"] == tmdb_id or (
                not duplicate_guid["media_key"] and (not duplicate_guid["tmdb_id"] or duplicate_guid["status"] == "pending")
            ) or (
                duplicate_guid["media_key"] == build_media_key(
                    duplicate_guid["tmdb_id"], "tv", duplicate_guid["season"], duplicate_guid["episode"],
                )
            )
        except (TypeError, ValueError):
            return duplicate_result
        if not (valid_prior_identity and any(sources[0]) and sources[0] == sources[1]):
            return duplicate_result
    entry_id = duplicate_guid["id"] if duplicate_guid is not None else 0
    # 清理后重新发现时恢复「已处理」行，用户可照常撤销。决定和明细只存一份。
    manual = not entry_id and connection.execute(
        "DELETE FROM rss_manual_skips WHERE rss_item_id=? AND feed_key=? AND guid_hash=?",
        (sub_id, feed_key, hashlib.sha256(guid.encode()).digest()),
    ).rowcount > 0
    if manual:
        normalized_reason = ""
    elif normalized_key and not normalized_reason and _rss_media_blocker(connection, normalized_key, exclude_id=entry_id):
        normalized_reason = _RSS_MEDIA_DUPLICATE_REASON
    status, processed = ("skipped", 1) if manual or normalized_reason else ("pending", 0)
    processed_at = (duplicate_guid["processed_at"] or timestamp) if duplicate_guid is not None and processed else timestamp if processed else None
    if duplicate_guid is not None:
        connection.execute(
            "UPDATE rss_entries SET status=?,processed=?,processed_at=?,submitted_at=NULL,payload=?,"
            "failure_code='',failure_retryable=0,failed_at=NULL WHERE id=?",
            (status, processed, processed_at, completed_payload if completed_payload is not None else payload, entry_id),
        )
    else:
        entry_id = connection.execute(
            "INSERT INTO rss_entries(rss_item_id,title,status,processed,processed_at,pub_date,guid,"
            "payload,created_at,feed_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (sub_id, title, status, processed, processed_at, pub_date, guid, payload, timestamp, feed_key),
        ).lastrowid
        assert entry_id is not None
    if restored_feed or clear_pending_binding or normalized_key or tmdb_id or season is not None or episode is not None or normalized_reason:
        connection.execute(
            "INSERT INTO rss_entry_media(rss_entry_id,media_key,tmdb_id,season,episode,"
            "skip_reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(rss_entry_id) DO UPDATE SET media_key=excluded.media_key,tmdb_id=excluded.tmdb_id,"
            "season=excluded.season,episode=excluded.episode,skip_reason=excluded.skip_reason,updated_at=excluded.updated_at "
            "WHERE (media_key,tmdb_id,season,episode,skip_reason) IS NOT "
            "(excluded.media_key,excluded.tmdb_id,excluded.season,excluded.episode,excluded.skip_reason)",
            (entry_id, normalized_key, (tmdb_id or ""), season, episode,
             normalized_reason, timestamp, timestamp),
        )
    if manual:
        return duplicate_result
    if duplicate_guid is not None:
        if restored_feed or completed_payload is not None or duplicate_guid["status"] == "pending":
            return {**duplicate_result, "skip_reason": normalized_reason}
        return duplicate_result
    return {
        "id": entry_id, "status": status, "skip_reason": normalized_reason,
    }


def rss_entry_matches_auto_binding(
    entry: sqlite3.Row, tmdb_id: str, default_season: int, sources: set[str],
) -> bool:
    """分页筛选和最终认领都验证当前来源及剧集归属。"""
    if entry["feed_key"] and entry["feed_key"] not in sources:
        return False
    entry_tmdb_id, key = entry["media_tmdb_id"], entry["media_key"]
    if not entry_tmdb_id:
        return not key and not tmdb_id
    if entry_tmdb_id != tmdb_id or not key:
        return entry_tmdb_id == tmdb_id
    try:
        payload = json.loads(entry["payload"] or "{}")
        position = parse_episode_label(payload.get("episode"), default_season=default_season) if isinstance(payload, dict) else None
        return position is not None and key == build_media_key(tmdb_id, "tv", *position)
    except (TypeError, ValueError):
        return False


def _rss_entry_filters(sub_id: int | None = None, status: str | None = None,
                       keyword: str = "") -> tuple[str, list]:
    sql = " WHERE 1=1"
    params: list = []
    if sub_id:
        sql += " AND e.rss_item_id=?"
        params.append(sub_id)
    if status == "failed":
        sql += f" AND (e.status='failed' OR {_rss_delivery_failed_sql()})"
    elif status:
        sql += " AND e.status=?"
        params.append(status)
    if keyword:
        sql += " AND (e.title LIKE ? OR COALESCE(i.name,'') LIKE ? OR COALESCE(e.guid,'') LIKE ?)"
        value = f"%{keyword}%"
        params.extend([value, value, value])
    return sql, params


def subscription_hold(
    conn: sqlite3.Connection, owners: Sequence[sqlite3.Row], request_key: str,
) -> int | None:
    """同集不同资源等原订阅，内容相同则复用原请求。0 表示订阅仍在创建请求。"""
    for owner in owners:
        request_id = int(owner["request_id"] or 0)
        if not request_id or not conn.execute(
            "SELECT 1 FROM download_request_keys WHERE request_key=? AND request_id=?",
            (request_key, request_id),
        ).fetchone():
            return request_id
    return None


def bind_rss_entry_download(entry_id: int, request_key: str, backend: str, *, automatic: bool = False) -> None:
    """副作用前记录内容意图；已有交付归属只允许由 successor 事务迁移。"""
    if backend not in {"qb", "guangya"} or not request_key:
        raise ValueError("RSS 下载目标或资源身份无效")
    duplicate = False
    occupied_request_id = None
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT e.status,e.processed,COALESCE(m.media_key,'') AS media_key "
            "FROM rss_entries e LEFT JOIN rss_entry_media m ON m.rss_entry_id=e.id WHERE e.id=?",
            (entry_id,),
        ).fetchone()
        if current is None or current["status"] != "submitting" or current["processed"]:
            raise RSSEntryStateChangedError("RSS 条目状态已变化，请刷新后重试")
        duplicate = bool(current["media_key"] and _rss_media_blocker(
            conn, current["media_key"], exclude_id=entry_id, binding=True,
        ))
        if automatic and not duplicate:
            owners = list_media_download_owners((current["media_key"],), backend, source="subscription", connection=conn)
            occupied_request_id = subscription_hold(conn, owners, request_key)
            if occupied_request_id is not None:
                conn.execute("UPDATE rss_entries SET status='pending',submitted_at=NULL WHERE id=?", (entry_id,))
        if duplicate:
            stamp = db.now()
            conn.execute(
                "UPDATE rss_entries SET status='skipped',processed=1,processed_at=? WHERE id=?",
                (stamp, entry_id),
            )
            conn.execute(
                "UPDATE rss_entry_media SET skip_reason=?,updated_at=? WHERE rss_entry_id=?",
                (_RSS_MEDIA_DUPLICATE_REASON, stamp, entry_id),
            )
        elif occupied_request_id is None:
            conn.execute(
                "UPDATE rss_entries SET download_request_key=?,download_backend=?,"
                "download_request_id=COALESCE(download_request_id,"
                "(SELECT request_id FROM download_request_keys WHERE request_key=?)) WHERE id=?",
                (request_key, backend, request_key, entry_id),
            )
            # 绑定与受理回写处于同一事务，既有受理与并发受理都不漏投影。
            existing = conn.execute(
                "SELECT download_request_id FROM rss_entries WHERE id=? AND download_request_id IS NOT NULL",
                (entry_id,),
            ).fetchone()
            if existing:
                _sync_rss_download_entries_conn(conn, int(existing[0]), db.now())
    if duplicate:
        raise RSSMediaAlreadyClaimedError(_RSS_MEDIA_DUPLICATE_REASON)
    if occupied_request_id is not None:
        raise RSSMediaDownloadInFlight(occupied_request_id)


def reconcile_rss_submission(entry_id: int, request_id: int, backend: str, *, submitted_at: str) -> None:
    """接上下载中心返回的实际请求，保留原目标已经开始的归属。"""
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE rss_entries AS e SET download_request_id=? WHERE e.id=? AND e.status='submitting' "
            "AND e.submitted_at=? AND e.download_backend=? AND e.download_request_key!='' "
            "AND (e.download_request_id IS NULL OR EXISTS (SELECT 1 FROM download_requests r "
            f"WHERE r.id=e.download_request_id AND ({_RSS_TARGET_UNSTARTED})))",
            (request_id, entry_id, submitted_at, backend),
        )
        if cur.rowcount:
            _sync_rss_download_entries_conn(conn, request_id, db.now())


def _bind_rss_download_entries_conn(
    conn: sqlite3.Connection, request_id: int, *, source_request_id: int | None = None,
    targets: str = "",
) -> None:
    """身份注册时接纳新意图，目标认领/重提只接管被选 backend 的回执。"""
    if targets in {"qb", "guangya", "both"}:
        backends = ("qb", "guangya") if targets == "both" else (targets,)
        placeholders = ','.join('?' for _ in backends)
        if source_request_id is not None:
            conn.execute(
                "UPDATE rss_entries SET download_request_id=? WHERE download_request_id=? "
                f"AND download_backend IN ({placeholders})",
                (request_id, source_request_id, *backends),
            )
        else:
            # 新条目重试同内容时 create 尚不知道目标；在首次 claim 的同一事务中
            # 只接续该目标的已知失败回执，不移动已取消/成功/未知的另一尝试。
            conn.execute(
                "UPDATE rss_entries SET download_request_id=? WHERE download_request_id!=? "
                f"AND download_backend IN ({placeholders}) "
                "AND download_request_key IN (SELECT request_key FROM download_request_keys WHERE request_id=?) "
                "AND EXISTS (SELECT 1 FROM download_requests r WHERE r.id=rss_entries.download_request_id "
                "AND r.status IN ('failed','completed','resubmitted') AND ("
                + _RSS_SELECTED_BACKEND.replace('e.', 'rss_entries.') + ")='failed')",
                (request_id, request_id, *backends, request_id),
            )
    # 这里只解析本轮已验证、尚未建请求的 submitting 意图，不为历史空 ID 做运行时猜测。
    conn.execute(
        "UPDATE rss_entries SET download_request_id=? WHERE download_request_id IS NULL "
        "AND status='submitting' AND download_backend IN ('qb','guangya') "
        "AND download_request_key IN (SELECT request_key FROM download_request_keys WHERE request_id=?)",
        (request_id, request_id),
    )


def _sync_rss_download_entries_conn(conn: sqlite3.Connection, request_id: int, timestamp: str) -> int:
    """用原单所选后端的回执收束提交中的条目，保留手动标记。"""
    row = conn.execute(
        "SELECT status,targets,qb_status,gy_status,organize_status FROM download_requests WHERE id=?",
        (request_id,),
    ).fetchone()
    if row is None or row["status"] == "cancelled":
        return 0
    backends = (("qb", "qb_status"), ("guangya", "gy_status"))
    accepted = tuple(backend for backend, field in backends
                     if row[field] in {"submitted", "downloading", "completed"}
                     and not (backend == "guangya" and row[field] == "completed"
                              and row["organize_status"] == "failed"))
    settled = []
    if accepted:
        placeholders = ",".join("?" for _ in accepted)
        settled = conn.execute(
            "UPDATE rss_entries SET status='downloaded',processed=1,processed_at=?, "
            "failure_code='',failure_retryable=0,failed_at=NULL WHERE COALESCE(processed,0)=0 "
            "AND status IN ('failed','submitting') AND download_request_id=? "
            f"AND download_backend IN ({placeholders}) RETURNING id,rss_item_id",
            (timestamp, request_id, *accepted),
        ).fetchall()
    updated = len(settled)
    for backend, field in backends:
        if row[field] in {"outcome_unknown", "manual_review"} or (
            not row[field] and row["status"] == "manual_review" and row["targets"] in {backend, "both"}
        ):
            updated += conn.execute(
                "UPDATE rss_entries SET status='failed',processed=0,processed_at=NULL, "
                "failure_code=?,failure_retryable=0,failed_at=? WHERE status='submitting' "
                "AND COALESCE(processed,0)=0 AND download_request_id=? AND download_backend=?",
                (f"{backend}_outcome_unknown", timestamp, request_id, backend),
            ).rowcount
    _reconcile_resolved_entry_alerts(conn, settled)
    return updated


def _reconcile_rss_download_entries_conn(conn: sqlite3.Connection) -> None:
    """启动只投影已持久化的稳定归属；历史推断仅在正式升级中执行一次。"""
    requests = conn.execute(
        "SELECT DISTINCT download_request_id FROM rss_entries WHERE status IN ('failed','submitting') "
        "AND COALESCE(processed,0)=0 AND download_request_id IS NOT NULL"
    ).fetchall()
    for row in requests:
        _sync_rss_download_entries_conn(conn, int(row[0]), db.now())


@dataclass(frozen=True)
class RSSEntryPage:
    items: list[sqlite3.Row]
    total: int
    offset: int = 0
    limit: int = 300


def list_rss_entries(
    sub_id: int | None = None,
    status: str | None = None,
    keyword: str = "",
    limit: int = 300,
    *,
    order: str = "published_desc",
    offset: int = 0,
    entry_ids: Sequence[int] | None = None,
    before_id: int | None = None,
) -> RSSEntryPage:
    filters, params = _rss_entry_filters(sub_id, status, keyword)
    if before_id is not None:
        filters += " AND e.id<?"
        params.append(before_id)
    if entry_ids is not None:
        filters += " AND e.id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(list(entry_ids)))
    source_sql = (
        " FROM rss_entries e LEFT JOIN rss_items i ON e.rss_item_id=i.id "
        "LEFT JOIN rss_entry_media m ON m.rss_entry_id=e.id" + _RSS_REQUEST_JOIN + filters
    )
    sql = ("SELECT e.*, i.name AS sub_name,COALESCE(m.media_key,'') AS media_key,COALESCE(m.tmdb_id,'') AS media_tmdb_id,"
           "m.season AS media_season,m.episode AS media_episode,"
           "COALESCE(m.skip_reason,'') AS skip_reason," + _rss_delivery_columns() + source_sql)
    if order == "received_desc":
        sql += " ORDER BY e.id DESC"
    elif order == "received_asc":
        sql += " ORDER BY e.id ASC"
    elif order in {"published_desc", "unprocessed_first"}:
        # pub_date 由 parser 规范为 SQLite 可解析的 YYYY-MM-DD HH:MM:SS；
        # 不可信或缺失日期回退本地入库时间，并用 id 保证稳定顺序。
        sql += " ORDER BY "
        if order == "unprocessed_first":
            sql += f"CASE WHEN COALESCE(e.processed,0)=0 OR {_rss_delivery_failed_sql()} THEN 0 ELSE 1 END,"
        sql += (
            "CASE WHEN strftime('%s',e.pub_date) IS NULL THEN 1 ELSE 0 END,"
            " COALESCE(CAST(strftime('%s',e.pub_date) AS INTEGER),"
            " CAST(strftime('%s',e.created_at) AS INTEGER),0) DESC,e.id DESC"
        )
    else:
        raise ValueError("RSS 条目排序方式无效")
    limit, offset = max(1, limit), max(0, offset)
    sql += " LIMIT ? OFFSET ?"
    with db.get_conn() as conn:
        # 显式读事务保证计数与条目同一快照；越界空页也能返回真实总数。
        conn.execute("BEGIN")
        total = conn.execute("SELECT COUNT(*)" + source_sql, params).fetchone()[0]
        rows = conn.execute(sql, [*params, limit, offset]).fetchall()
    return RSSEntryPage(rows, total, offset, limit)


def _save_manual_skips(conn: sqlite3.Connection, condition: str, args: tuple) -> None:
    # 人工处理清空 skip_reason，自动过滤、库存去重和已移除来源均有独立原因。
    rows = conn.execute(
        "SELECT e.rss_item_id,e.feed_key,e.guid,i.parser,i.urls FROM rss_entries e "
        "JOIN rss_items i ON i.id=e.rss_item_id "
        "LEFT JOIN rss_entry_media m ON m.rss_entry_id=e.id "
        "WHERE e.status='skipped' AND e.processed=1 AND e.guid IS NOT NULL "
        "AND COALESCE(m.skip_reason,'')='' AND " + condition, args,
    )
    conn.executemany(
        "INSERT OR IGNORE INTO rss_manual_skips(rss_item_id,feed_key,guid_hash) VALUES(?,?,?)",
        # 旧库尚未区分同订阅的多个源。清理明细前将原决定落实到当时的每个源。
        ((sid, origin, hashlib.sha256(guid.encode()).digest())
         for sid, key, guid, parser, urls in rows
         for origin in ((key,) if key else feed_keys(parser, urls))),
    )


def purge_processed_rss_entries(retention_days: int = 7) -> int:
    """保留活跃交付的媒体归属及失败回执，清理已经收口的过期条目。"""
    days = max(1, (retention_days or 7))
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cutoff = (db.now(), f"-{days} days")
        _save_manual_skips(conn, "datetime(e.processed_at)<datetime(?,?)", cutoff)
        cur = conn.execute(
            "DELETE FROM rss_entries WHERE id IN (SELECT e.id FROM rss_entries e "
            + _RSS_REQUEST_JOIN +
            "WHERE COALESCE(e.processed,0)=1 AND datetime(e.processed_at) < datetime(?, ?) "
            "AND (e.status='skipped' OR NOT COALESCE("
            + _rss_delivery_failed_sql() + " OR " + _rss_delivery_review_sql()
            + " OR (r.status!='cancelled' AND (" + download_target_unsettled_sql("e.download_backend") + ")),0)))",
            cutoff,
        )
        return (cur.rowcount or 0)


def recover_stale_submitting_rss_entries(stale_minutes: int = 15) -> int:
    """将超时且提交结果未知的 RSS 条目转为不可自动重试的人工核对状态。"""
    minutes = max(1, (stale_minutes or 15))
    timestamp = db.now()
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE rss_entries SET status='failed', processed=0, processed_at=NULL, "
            "failure_code='submission_outcome_unknown', failure_retryable=0, "
            "failed_at=COALESCE(NULLIF(submitted_at,''),?) "
            "WHERE status='submitting' AND COALESCE(processed,0)=0 "
            "AND datetime(COALESCE(NULLIF(submitted_at,''),created_at)) "
            "< datetime('now','localtime', ?)",
            (timestamp, f"-{minutes} minutes"),
        )
        conn.execute(
            "DELETE FROM settings_kv WHERE key GLOB ? AND NOT EXISTS ("
            "SELECT 1 FROM rss_entries e WHERE e.id=CAST(substr(settings_kv.key,?) AS INTEGER) "
            "AND e.status='submitting' AND e.submitted_at=settings_kv.value)",
            (f"{_RSS_AUTO_CLAIM_PREFIX}*", len(_RSS_AUTO_CLAIM_PREFIX) + 1),
        )
        return (cur.rowcount or 0)


def get_rss_entries_by_ids(entry_ids: Iterable[int]) -> dict[int, sqlite3.Row]:
    """在同一读快照中批量取得条目及下载配置；不存在的 ID 不伪造记录。"""
    ids = list(dict.fromkeys(entry_ids))
    if not ids:
        return {}
    result: dict[int, sqlite3.Row] = {}
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                "SELECT e.*, i.name AS sub_name, i.download_method, i.qb_save_path, "
                "i.gy_target_dir, i.gy_target_dir_name, COALESCE(m.skip_reason,'') AS skip_reason,"
                + _rss_delivery_columns() +
                " FROM rss_entries e LEFT JOIN rss_items i ON e.rss_item_id=i.id "
                "LEFT JOIN rss_entry_media m ON m.rss_entry_id=e.id "
                + _RSS_REQUEST_JOIN + f"WHERE e.id IN ({placeholders})", batch,
            ).fetchall()
            result.update((int(row["id"]), row) for row in rows)
    return result


def get_rss_entry(entry_id: int) -> sqlite3.Row | None:
    return next(iter(get_rss_entries_by_ids((entry_id,)).values()), None)


def rss_pending_entry_snapshot(row) -> dict[str, Any]:
    data = dict(row)
    return {key: data.get(key) or "" for key in (
        "title", "payload", "created_at", "download_method", "qb_save_path", "gy_target_dir",
        "gy_target_dir_name", "download_request_key", "download_backend") } | {
        key: int(data.get(key) or 0) for key in ("id", "rss_item_id", "download_request_id")}


def get_pending_rss_snapshot(default_method: str = "qb", limit: int | None = 21,
    *, entry_ids: list[int] | None = None, subscription_id: int | None = None) -> list[sqlite3.Row]:
    """只读选择各订阅目标的 pending 条目；明确范围，不静默截断。"""
    conditions = ["rss_entries.status='pending'", "COALESCE(rss_entries.processed,0)=0",
        "(rss_entries.download_request_key='' OR " + _rss_delivery_retry_sql("rss_entries") + ")",
        "LOWER(COALESCE(NULLIF(TRIM(rss_entries.download_backend),''),NULLIF(TRIM(i.download_method),''),?)) IN ('qb','guangya')"]
    params: list[Any] = [(default_method or "qb").strip().lower()]
    if entry_ids is not None:
        conditions.append("rss_entries.id IN (" + ",".join("?" for _ in entry_ids) + ")")
        params.extend(entry_ids)
    if subscription_id is not None:
        conditions.append("rss_entries.rss_item_id=?")
        params.append(subscription_id)
    query = _RSS_RETRY_ENTRY_SELECT + "WHERE " + " AND ".join(conditions) + " ORDER BY rss_entries.id DESC"
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    with db.get_conn() as conn:
        return conn.execute(query, params).fetchall()


def claim_pending_rss_entries(expected_rows: list[dict], default_method: str = "qb", *,
                              submitted_at: str | None = None) -> list[sqlite3.Row]:
    """全有或全无复核集合、目标与持久投递身份，再认领 pending 条目。"""
    expected = [rss_pending_entry_snapshot(row) for row in expected_rows]
    ids = [row["id"] for row in expected]
    if not ids or len(set(ids)) != len(ids) or any(i <= 0 for i in ids):
        return []
    placeholders = ",".join("?" for _ in ids)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(_RSS_RETRY_ENTRY_SELECT + f"WHERE rss_entries.id IN ({placeholders}) "
            "AND rss_entries.status='pending' AND COALESCE(rss_entries.processed,0)=0 "
            "AND (rss_entries.download_request_key='' OR " + _rss_delivery_retry_sql("rss_entries") + ") "
            "AND LOWER(COALESCE(NULLIF(TRIM(rss_entries.download_backend),''),NULLIF(TRIM(i.download_method),''),?)) IN ('qb','guangya') "
            "ORDER BY rss_entries.id DESC", [*ids, default_method]).fetchall()
        if [rss_pending_entry_snapshot(row) for row in rows] != expected:
            return []
        cur = conn.execute(f"UPDATE rss_entries SET status='submitting',submitted_at=? WHERE id IN ({placeholders}) AND status='pending' AND COALESCE(processed,0)=0", [submitted_at or db.now(), *ids])
        if cur.rowcount != len(expected):
            conn.rollback()
            return []
        return rows


_RSS_MAX_RETRIES = 5
_RSS_RETRY_COOLDOWN_SECONDS = 60
_RSS_QB_RETRY_FAILURE_CODES = (
    "qb_unavailable",
    "qb_rate_limited",
    "qb_server_error",
)
_RSS_GUANGYA_RETRY_FAILURE_CODES = (
    "guangya_manifest_unavailable",
    "guangya_unavailable",
    "guangya_rate_limited",
    "torrent_fetch_timeout",
    "torrent_fetch_failed",
    "torrent_http_error",
)
_RSS_SAFE_RETRY_FAILURE_CODES = (
    *_RSS_QB_RETRY_FAILURE_CODES,
    *_RSS_GUANGYA_RETRY_FAILURE_CODES,
)
_RSS_COOLDOWN_FAILURE_CODES = (
    "qb_rate_limited", "guangya_rate_limited",
    "torrent_fetch_timeout", "torrent_fetch_failed", "torrent_http_error",
)
_RSS_FAILURE_CODES = {
    "invalid_payload",
    "torrent_invalid",
    "torrent_identity_mismatch",
    "missing_torrent_url",
    "qb_auth_failed",
    "qb_rejected",
    "qb_dedupe_busy",
    "guangya_auth_failed",
    "guangya_credentials_changed",
    "guangya_submit_failed",
    "unknown_failure",
    *RSS_UNCERTAIN_CODES,
    *_RSS_SAFE_RETRY_FAILURE_CODES,
}
_RSS_RETRY_ENTRY_SELECT = (
    "SELECT rss_entries.id,rss_entries.rss_item_id,rss_entries.title,"
    "rss_entries.status,rss_entries.processed,rss_entries.created_at,rss_entries.submitted_at,rss_entries.payload,"
    "rss_entries.failure_code,rss_entries.failure_retryable,rss_entries.retry_count,"
    "rss_entries.failed_at,rss_entries.download_request_id,rss_entries.download_request_key,rss_entries.download_backend,COALESCE(i.download_method,'') AS download_method,"
    "COALESCE(i.qb_save_path,'') AS qb_save_path,"
    "COALESCE(i.gy_target_dir,'') AS gy_target_dir,"
    "COALESCE(i.gy_target_dir_name,'') AS gy_target_dir_name,"
    + _rss_delivery_columns().replace("e.", "rss_entries.") +
    " FROM rss_entries JOIN rss_items i ON rss_entries.rss_item_id=i.id "
    + _RSS_REQUEST_JOIN.replace("e.", "rss_entries.")
)


def rss_retry_entry_snapshot(row) -> dict[str, Any]:
    """把 SQLite 行或确认字典归一为稳定的 RSS 重试快照。"""
    data = dict(row)
    return {
        "id": int(data.get("id") or 0),
        "rss_item_id": int(data.get("rss_item_id") or 0),
        "title": str(data.get("title") or ""),
        "payload": str(data.get("payload") or ""),
        "created_at": str(data.get("created_at") or ""),
        "failure_code": str(data.get("failure_code") or ""),
        "failure_retryable": int(data.get("failure_retryable") or 0),
        "retry_count": int(data.get("retry_count") or 0),
        "failed_at": str(data.get("failed_at") or ""),
        "download_method": str(data.get("download_method") or ""),
        "qb_save_path": str(data.get("qb_save_path") or ""),
        "gy_target_dir": str(data.get("gy_target_dir") or ""),
        "gy_target_dir_name": str(data.get("gy_target_dir_name") or ""),
        "download_request_id": int(data.get("download_request_id") or 0),
        "download_request_key": str(data.get("download_request_key") or ""),
        "download_backend": str(data.get("download_backend") or ""),
    }


def _rss_retry_admission_sql(default_method: str, timestamp: str) -> tuple[str, tuple[str, ...]]:
    """筛选、认领及拒绝原因共用一次 SQL 判定；调用者联接 rss_items 为 i。"""
    method = "LOWER(COALESCE(NULLIF(TRIM(rss_entries.download_backend),''),NULLIF(TRIM(i.download_method),''),?))"
    safe_codes = ",".join("?" for _ in _RSS_SAFE_RETRY_FAILURE_CODES)
    qb_codes = ",".join("?" for _ in _RSS_QB_RETRY_FAILURE_CODES)
    gy_codes = ",".join("?" for _ in _RSS_GUANGYA_RETRY_FAILURE_CODES)
    cooldown_codes = ",".join("?" for _ in _RSS_COOLDOWN_FAILURE_CODES)
    decision = (
        "CASE WHEN COALESCE(rss_entries.processed,0)<>0 THEN 'processed' "
        "WHEN rss_entries.status='pending' THEN 'ready' "
        "WHEN rss_entries.status='submitting' THEN 'submitting' "
        "WHEN COALESCE(rss_entries.status,'')<>'failed' THEN 'processed' "
        "WHEN i.id IS NULL THEN 'subscription_missing' "
        "WHEN COALESCE((rss_entries.download_request_key='' OR EXISTS ("
        "SELECT 1 FROM download_requests r WHERE r.id=rss_entries.download_request_id AND "
        + _rss_delivery_retry_sql("rss_entries") + ")),0)<>1 THEN 'review_required' "
        f"WHEN rss_entries.failure_code IN {RSS_UNCERTAIN_SQL} THEN 'review_required' "
        "WHEN COALESCE(rss_entries.failure_retryable,0)<>1 THEN 'not_retryable' "
        f"WHEN COALESCE(rss_entries.retry_count,0)>={_RSS_MAX_RETRIES} THEN 'retry_limit' "
        f"WHEN COALESCE(rss_entries.failure_code,'') NOT IN ({safe_codes}) THEN 'not_retryable' "
        f"WHEN COALESCE((({method}='qb' AND rss_entries.failure_code IN ({qb_codes})) "
        f"OR ({method}='guangya' AND rss_entries.failure_code IN ({gy_codes}))),0)<>1 THEN 'backend_mismatch' "
        f"WHEN rss_entries.failure_code IN ({cooldown_codes}) "
        "AND datetime(rss_entries.failed_at) IS NULL THEN 'invalid_failed_at' "
        f"WHEN rss_entries.failure_code IN ({cooldown_codes}) "
        f"AND datetime(rss_entries.failed_at)>datetime(?,'-{_RSS_RETRY_COOLDOWN_SECONDS} seconds') "
        "THEN 'cooldown' ELSE 'ready' END"
    )
    parameters = (
        *_RSS_SAFE_RETRY_FAILURE_CODES,
        default_method, *_RSS_QB_RETRY_FAILURE_CODES,
        default_method, *_RSS_GUANGYA_RETRY_FAILURE_CODES,
        *_RSS_COOLDOWN_FAILURE_CODES,
        *_RSS_COOLDOWN_FAILURE_CODES, timestamp,
    )
    return decision, parameters


def get_retryable_failed_rss_snapshot(
    default_method: str = "qb",
    limit: int | None = 21,
    *, entry_ids: list[int] | None = None, subscription_id: int | None = None,
) -> list[sqlite3.Row]:
    """返回按订阅当前下载方式筛选的安全 RSS 失败快照。"""
    normalized_default = (default_method or "").strip().lower()
    admission, admission_parameters = _rss_retry_admission_sql(normalized_default, db.now())
    eligibility = f"({admission})='ready'"
    parameters: list[Any] = list(admission_parameters)
    if entry_ids is not None:
        eligibility += " AND rss_entries.id IN (" + ",".join("?" for _ in entry_ids) + ")"
        parameters.extend(entry_ids)
    if subscription_id is not None:
        eligibility += " AND rss_entries.rss_item_id=?"
        parameters.append(subscription_id)
    with db.get_conn() as conn:
        query = (
            _RSS_RETRY_ENTRY_SELECT
            + "WHERE rss_entries.status='failed' AND COALESCE(rss_entries.processed,0)=0 "
            + f"AND {eligibility} "
            + "ORDER BY COALESCE(NULLIF(rss_entries.failed_at,''),"
            + "NULLIF(rss_entries.submitted_at,''),rss_entries.created_at) DESC, "
            + "rss_entries.id DESC"
        )
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        return conn.execute(query, parameters).fetchall()


def claim_retryable_failed_rss_entries(
    expected_rows: Sequence[dict | sqlite3.Row],
    default_method: str = "qb",
    *, submitted_at: str | None = None,
) -> list[sqlite3.Row]:
    """全有或全无地复核并认领 Agent 已确认的安全 RSS 失败集合。"""
    normalized_default = (default_method or "").strip().lower()
    expected = [rss_retry_entry_snapshot(raw) for raw in expected_rows]
    ids = [item["id"] for item in expected]
    if not ids or any(entry_id <= 0 for entry_id in ids):
        return []
    if len(set(ids)) != len(ids):
        return []

    placeholders = ",".join("?" for _ in ids)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        admission, parameters = _rss_retry_admission_sql(normalized_default, db.now())
        query = (
            _RSS_RETRY_ENTRY_SELECT
            + f"WHERE rss_entries.id IN ({placeholders}) "
            + "AND rss_entries.status='failed' AND COALESCE(rss_entries.processed,0)=0 "
            + f"AND ({admission})='ready' "
            + "ORDER BY COALESCE(NULLIF(rss_entries.failed_at,''),"
            + "NULLIF(rss_entries.submitted_at,''),rss_entries.created_at) DESC, "
            + "rss_entries.id DESC"
        )
        rows = conn.execute(query, (*ids, *parameters)).fetchall()
        if [rss_retry_entry_snapshot(row) for row in rows] != expected:
            conn.rollback()
            return []

        submitted_at = submitted_at or db.now()
        cur = conn.execute(
            f"UPDATE rss_entries SET status='submitting', submitted_at=?, "
            "failure_code='', failure_retryable=0, failed_at=NULL, "
            "retry_count=COALESCE(retry_count,0)+1 "
            f"WHERE id IN ({placeholders}) AND status='failed' AND COALESCE(processed,0)=0",
            [submitted_at, *ids],
        )
        if (cur.rowcount or 0) != len(expected):
            conn.rollback()
            return []
        return rows


def release_unsubmitted_rss_entries(
    rows: Sequence[sqlite3.Row], *, submitted_at: str, automatic: bool = False,
    connection: sqlite3.Connection | None = None,
) -> int:
    """按领取时间及投递身份释放本批未受理项，保留已落盘的取消回执。"""
    restored: list[sqlite3.Row] = []
    with nullcontext(connection) if connection is not None else db.get_conn() as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        for row in rows:
            # 取消可能发生在写入资源键后、创建请求前，或已有明确的未提交回执。
            # 已受理、结果未知和他批领取均保留原状。
            current = conn.execute(
                "SELECT e.download_request_id,e.download_request_key,e.download_backend,r.status AS request_status "
                "FROM rss_entries e LEFT JOIN download_requests r ON r.id=e.download_request_id "
                "WHERE e.id=? AND e.status='submitting' AND COALESCE(e.processed,0)=0 "
                f"AND e.submitted_at=? AND (({_RSS_NO_REQUEST}) "
                f"OR ({_RSS_TARGET_UNSTARTED}) "
                "OR (r.status='failed' "
                f"AND {_rss_delivery_retry_sql()} "
                "AND r.error=e.download_backend || ': 操作已取消，未提交下载后端') "
                "OR (r.status='cancelled' AND r.error='操作已取消，未提交下载后端'))",
                (row["id"], submitted_at),
            ).fetchone()
            if automatic and current is None:
                continue
            identity = current if current is not None else row
            # 自动轮次遇到配置变更，下一轮应按新目录投递；原有绑定仍从领取快照恢复。
            restored_identity = (
                current if not automatic and current is not None and current["request_status"] == "failed" else row
            )
            released = conn.execute(
                "UPDATE rss_entries SET status=?,submitted_at=?,failure_code=?,failure_retryable=?,"
                "failed_at=?,retry_count=?,download_request_id=?,download_request_key=?,download_backend=? "
                "WHERE id=? AND status='submitting' AND COALESCE(processed,0)=0 "
                "AND submitted_at=? AND COALESCE(download_request_id,0)=? "
                "AND download_request_key=? AND download_backend=? RETURNING id,rss_item_id,feed_key",
                (row["status"], row["submitted_at"], row["failure_code"], row["failure_retryable"],
                 row["failed_at"], row["retry_count"], restored_identity["download_request_id"],
                 restored_identity["download_request_key"], restored_identity["download_backend"], row["id"], submitted_at,
                 identity["download_request_id"] or 0, identity["download_request_key"], identity["download_backend"]),
            ).fetchone()
            if released is not None:
                restored.append(released)
        if automatic:
            _retire_released_rss_entries(conn, restored)
    return len(restored)


def claim_rss_entry(
    entry_id: int, *, admission: dict[str, Any] | None = None,
    auto_guard: Callable[[sqlite3.Connection, sqlite3.Row], bool] | None = None,
) -> bool:
    """原子认领；可选结果容器取得同一事务判定的拒绝原因和剩余冷却时间。"""
    from app.config import get as get_config

    default_method = (get_config("RSS_DOWNLOAD_METHOD", "qb") or "qb").strip().lower()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        decision, parameters = _rss_retry_admission_sql(default_method, timestamp)
        row = conn.execute(
            "SELECT *, CASE WHEN retry_reason='cooldown' "
            f"THEN datetime(failed_at,'+{_RSS_RETRY_COOLDOWN_SECONDS} seconds') END AS retry_at, "
            "CASE WHEN retry_reason='cooldown' THEN "
            f"CAST(strftime('%s',datetime(failed_at,'+{_RSS_RETRY_COOLDOWN_SECONDS} seconds')) AS INTEGER) "
            "-CAST(strftime('%s',retry_now) AS INTEGER) END AS retry_after FROM ("
            "SELECT rss_entries.status,rss_entries.failure_code,rss_entries.retry_count,rss_entries.failed_at,"
            "rss_entries.payload,rss_entries.feed_key,"
            "COALESCE(m.tmdb_id,'') AS media_tmdb_id,COALESCE(m.media_key,'') AS media_key,"
            f"? AS retry_now,({decision}) AS retry_reason FROM rss_entries "
            "LEFT JOIN rss_items i ON i.id=rss_entries.rss_item_id "
            "LEFT JOIN rss_entry_media m ON m.rss_entry_id=rss_entries.id WHERE rss_entries.id=?)",
            (timestamp, *parameters, entry_id),
        ).fetchone()
        if admission is not None:
            admission.update({key: row[key] if row is not None else None for key in (
                "failure_code", "retry_count", "retry_reason", "retry_after", "retry_at",
            )})
            if row is None:
                admission["retry_reason"] = "not_found"
            admission["retry_limit"] = _RSS_MAX_RETRIES
        if row is None or row["retry_reason"] != "ready":
            return False
        if auto_guard is not None and not auto_guard(conn, row):
            if admission is not None:
                admission["retry_reason"] = "auto_binding_changed"
            return False
        submitted_at = datetime.now().isoformat(sep=" ", timespec="microseconds")
        cur = conn.execute(
            "UPDATE rss_entries SET status='submitting', submitted_at=?, "
            "retry_count=COALESCE(retry_count,0)+CASE WHEN status='failed' THEN 1 ELSE 0 END, "
            "failure_code='', failure_retryable=0, failed_at=NULL WHERE id=? "
            "AND COALESCE(processed,0)=0 AND status IN ('pending','failed')",
            (submitted_at, entry_id),
        )
        # 准备种子时就可能中断。与自动领取一起记下本次身份，手动请求不能借用。
        if cur.rowcount and auto_guard is not None and row["status"] == "pending":
            db.kv_set_conn(conn, f"{_RSS_AUTO_CLAIM_PREFIX}{entry_id}", submitted_at)
        if cur.rowcount and admission is not None:
            admission["submitted_at"] = submitted_at
        return cur.rowcount == 1


def record_rss_entry_failure(
    entry_id: int, failure_code: str, retryable: bool, *, request_id: int = 0,
    expected_submitted_at: str | None = None,
    connection: sqlite3.Connection | None = None,
) -> bool:
    """记录稳定失败分类；不保存上游正文、URL 或异常原文。"""
    normalized = (failure_code or "").strip().lower()
    if normalized not in _RSS_FAILURE_CODES:
        normalized = "unknown_failure"
        retryable = False
    failed_at = db.now()
    with nullcontext(connection) if connection is not None else db.get_conn() as conn:
        if connection is None:
            conn.execute("BEGIN IMMEDIATE")
        scope = "id=?"
        params: list[int | str] = [entry_id]
        if expected_submitted_at is not None:
            scope += f" AND e.status='submitting' AND e.submitted_at=? AND ({_RSS_NO_REQUEST})"
            params.append(expected_submitted_at)
        elif request_id:
            # 仅当前资源身份的请求可以结束等待者；迟到旧回执不能覆盖后继提交。
            binding = conn.execute(
                "SELECT download_backend FROM rss_entries WHERE id=? AND download_request_id=?",
                (entry_id, request_id),
            ).fetchone()
            if binding is None:
                return False
            scope += (
                " OR (status='submitting' AND download_backend=? AND download_request_id=?)"
            )
            params.extend((binding["download_backend"], request_id))
        updated = conn.execute(
            "UPDATE rss_entries AS e SET status='failed', processed=0, processed_at=NULL, "
            "submitted_at=?, failure_code=?, failure_retryable=?, failed_at=? "
            f"WHERE COALESCE(processed,0)=0 AND ({scope})",
            (failed_at, normalized, int(retryable), failed_at, *params),
        )
        return updated.rowcount > 0


def skip_pending_rss_entries(
    conn: sqlite3.Connection, entry_ids: Collection[int], *, reason: str = "命中当前订阅排除关键词",
) -> int:
    """同一写事务内保存自动跳过原因，与人工标记分开。"""
    if not entry_ids:
        return 0
    stamp = db.now()
    rows = conn.execute(
        "UPDATE rss_entries SET status='skipped',processed=1,processed_at=?,"
        "failure_code='',failure_retryable=0,failed_at=NULL "
        "WHERE id IN (SELECT value FROM json_each(?)) AND status='pending' "
        "AND COALESCE(processed,0)=0 RETURNING id",
        (stamp, json.dumps(list(entry_ids))),
    ).fetchall()
    conn.executemany(
        "INSERT INTO rss_entry_media(rss_entry_id,skip_reason,created_at,updated_at) "
        "VALUES(?,?,?,?) ON CONFLICT(rss_entry_id) DO UPDATE SET "
        "skip_reason=excluded.skip_reason,updated_at=excluded.updated_at",
        [(row["id"], reason, stamp, stamp) for row in rows],
    )
    return len(rows)


def _rss_processed_update_condition(processed: bool) -> str:
    if processed:
        return "status IN ('pending','failed','skipped')"
    # 受理回执不清空身份；当前请求的确定失败才足以撤销历史 unknown 防重。
    safe_source = (
        "EXISTS (SELECT 1 FROM download_requests r "
        "WHERE r.id=rss_entries.download_request_id AND "
        + _rss_delivery_retry_sql("rss_entries") + ")"
    )
    return (
        f"(status IN ('failed','skipped') OR (status='downloaded' AND {safe_source})) "
        f"AND (failure_code NOT IN {RSS_UNCERTAIN_SQL} "
        f"OR {safe_source}) "
        "AND NOT EXISTS (SELECT 1 FROM download_requests r "
        "WHERE r.id=rss_entries.download_request_id AND (r.status='manual_review' OR ("
        + _RSS_SELECTED_BACKEND.replace("e.", "rss_entries.") +
        ") IN ('submitting','submitted','downloading','outcome_unknown','manual_review')))"
    )


def _update_rss_entries_processed_conn(conn: sqlite3.Connection, ids: list[int], processed: bool) -> int:
    """在调用方事务内同步条目状态与跳过原因；只触及当前可变更的条目。"""
    placeholders = ",".join("?" for _ in ids)
    status = "skipped" if processed else "pending"
    processed_at = db.now() if processed else None
    condition = _rss_processed_update_condition(processed)
    cur = conn.execute(
        f"UPDATE rss_entries SET processed=?, processed_at=?, status=?, "
        f"failure_code=CASE WHEN {int(processed)}=1 AND failure_code IN {RSS_UNCERTAIN_SQL}"
        " THEN failure_code ELSE '' END, failure_retryable=0, failed_at=NULL "
        f"WHERE id IN ({placeholders}) AND {condition} RETURNING id,rss_item_id",
        [1 if processed else 0, processed_at, status, *ids],
    )
    updated = cur.fetchall()
    if updated:
        updated_ids = [int(row[0]) for row in updated]
        _reconcile_resolved_entry_alerts(conn, updated)
        updated_placeholders = ",".join("?" for _ in updated_ids)
        conn.execute(
            f"UPDATE rss_entry_media SET skip_reason='',updated_at=? "
            f"WHERE rss_entry_id IN ({updated_placeholders})",
            [db.now(), *updated_ids],
        )
    return len(updated)


def update_rss_entries_processed(entry_ids: list[int], processed: bool) -> int:
    ids = list(dict.fromkeys(entry_ids))
    if not ids:
        return 0
    with db.get_conn() as conn:
        return _update_rss_entries_processed_conn(conn, ids, processed)


def update_rss_entries_processed_snapshot(
    expected_rows: list[dict], processed: bool
) -> int:
    """按确认时冻结的完整状态原子标记 RSS 条目；任一变化则全量拒绝。"""
    if not isinstance(processed, bool) or not isinstance(expected_rows, list):
        return 0
    normalized: list[dict] = []
    seen: set[int] = set()
    for raw in expected_rows:
        if not isinstance(raw, dict):
            return 0
        try:
            entry_id = int(raw.get("id") or 0)
        except (TypeError, ValueError, OverflowError):
            return 0
        if entry_id <= 0 or entry_id in seen:
            return 0
        seen.add(entry_id)
        normalized.append({
            "id": entry_id,
            "status": str(raw.get("status") or ""),
            "processed": bool(raw.get("processed")),
            "created_at": str(raw.get("created_at") or ""),
            "failure_code": str(raw.get("failure_code") or ""),
            "failure_retryable": bool(raw.get("failure_retryable")),
        })
    if not normalized:
        return 0
    allowed_statuses = (
        {"pending", "failed", "skipped"} if processed else {"failed", "skipped", "downloaded"}
    )
    if any(item["status"] not in allowed_statuses for item in normalized):
        return 0

    ids = [item["id"] for item in normalized]
    placeholders = ",".join("?" for _ in ids)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id,status,processed,created_at,failure_code,failure_retryable "
            f"FROM rss_entries WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        current = [{
            "id": item["id"],
            "status": str(by_id[item["id"]]["status"] or "") if item["id"] in by_id else "missing",
            "processed": bool(by_id[item["id"]]["processed"]) if item["id"] in by_id else False,
            "created_at": str(by_id[item["id"]]["created_at"] or "") if item["id"] in by_id else "",
            "failure_code": str(by_id[item["id"]]["failure_code"] or "") if item["id"] in by_id else "",
            "failure_retryable": bool(by_id[item["id"]]["failure_retryable"]) if item["id"] in by_id else False,
        } for item in normalized]
        if current != normalized:
            conn.rollback()
            return 0
        updated = _update_rss_entries_processed_conn(conn, ids, processed)
        if updated != len(normalized):
            conn.rollback()
            return 0
        return updated


def get_rss_failure_summary(
    sub_id: int, *, entry_ids: Sequence[int] | None = None, connection: sqlite3.Connection | None = None,
) -> dict:
    """汇总所选提交失败；不选条目时汇总尚未处理的终态失败。"""
    selection = (
        "e.status='failed' AND COALESCE(e.processed,0)=0 AND "
        f"(COALESCE(e.failure_retryable,0)=0 OR COALESCE(e.retry_count,0)>={_RSS_MAX_RETRIES})"
        if entry_ids is None else f"e.id IN ({','.join('?' for _ in entry_ids) or 'NULL'})"
    )
    scope = f"FROM rss_entries e WHERE e.rss_item_id=? AND {selection}"
    params = (sub_id, *(entry_ids or ()))
    # 告警按全部未决条目及原因区分，展示仍只取最近三项。一次查询保证两者一致。
    digest = hashlib.sha256()
    counts: Counter[str] = Counter()
    entries = []
    failed_ids = []
    resolved = []
    with nullcontext(connection) if connection is not None else db.get_conn() as conn:
        for row in conn.execute("SELECT e.id,e.title,e.failure_code,e.status,e.processed " + scope + " ORDER BY e.id DESC", params):
            if row["processed"]:
                resolved.append(row["id"])
                continue
            if row["status"] != "failed":
                continue
            code = row["failure_code"] or ""
            counts[code] += 1
            failed_ids.append(row["id"])
            digest.update(f"{row['id']}:{code}\n".encode())
            if len(entries) < 3:
                entries.append({key: row[key] for key in ("id", "title", "failure_code")})
    groups = [{"code": code, "count": counts[code]} for code in sorted(counts)]
    return {
        "identity": digest.hexdigest(),
        "resolved_ids": resolved,
        "failed_ids": failed_ids,
        "outcome_unknown_count": sum(counts[code] for code in RSS_UNCERTAIN_CODES),
        "failed_count": sum(group["count"] for group in groups),
        "reasons": groups,
        "entries": entries,
    }


# RSS 条目健康判定的唯一定义；Web 诊断与 Agent 订阅摘要共用，避免两边口径漂移。
_DEFAULT_STALE_SUBMITTING_MINUTES = 15
_DEFAULT_PENDING_BACKLOG_HOURS = 24
_PENDING_VALID = "e.status='pending' AND COALESCE(e.processed,0)=0"
_PENDING_BACKLOG = (
    f"{_PENDING_VALID} AND (COALESCE(NULLIF(e.created_at,''),'')='' "
    "OR datetime(e.created_at) IS NULL OR datetime(e.created_at)<=datetime(?,?))"
)
_SUBMITTING_VALID = "e.status='submitting' AND COALESCE(e.processed,0)=0"
_SUBMITTING_TIMESTAMP = "COALESCE(NULLIF(e.submitted_at,''),NULLIF(e.created_at,''),'')"
_STALE_SUBMITTING = (
    f"{_SUBMITTING_VALID} AND ({_SUBMITTING_TIMESTAMP}='' "
    f"OR datetime({_SUBMITTING_TIMESTAMP}) IS NULL "
    f"OR datetime({_SUBMITTING_TIMESTAMP})<=datetime(?,?))"
)
_VALID_ENTRY = (
    "((e.status IN ('pending','submitting','failed') AND COALESCE(e.processed,0)=0) "
    "OR (e.status IN ('downloaded','skipped') AND COALESCE(e.processed,0)=1))"
)
_INVALID_ENTRY = f"COALESCE(({_VALID_ENTRY}),0)=0"
_RSS_DIAGNOSTIC_SCHEDULE_STATE = f"""
    CASE
        WHEN COALESCE(i.enabled,0)<>1 THEN 'disabled'
        WHEN i.refresh_interval_minutes>0
            AND COALESCE(i.last_refreshed_at,'')<>''
            AND datetime(i.last_refreshed_at) IS NULL THEN 'scheduled_invalid'
        WHEN {_RSS_DUE} THEN 'scheduled_due'
        WHEN i.refresh_interval_minutes>0 THEN 'scheduled'
        ELSE 'manual_only'
    END
"""


def get_rss_diagnostic_summary(
    current_time: str | None = None,
    *,
    stale_submitting_minutes: int = _DEFAULT_STALE_SUBMITTING_MINUTES,
    pending_backlog_hours: int = _DEFAULT_PENDING_BACKLOG_HOURS,
    attention_limit: int = 20,
    attention_offset: int = 0,
) -> dict:
    """返回 RSS Agent 所需的安全聚合；不读取或返回源 URL、标题、GUID、payload 或路径。"""
    snapshot = current_time or db.now()
    stale_minutes = max(1, min(24 * 60, (stale_submitting_minutes or _DEFAULT_STALE_SUBMITTING_MINUTES)))
    backlog_hours = max(1, min(24 * 365, (pending_backlog_hours or _DEFAULT_PENDING_BACKLOG_HOURS)))
    limit = max(1, min(100, (attention_limit or 20)))
    stale_modifier = f"-{stale_minutes} minutes"
    backlog_modifier = f"-{backlog_hours} hours"

    with db.get_conn() as conn:
        subscription_row = conn.execute(
            "SELECT "
            "COUNT(*) AS total,"
            "SUM(CASE WHEN i.enabled=1 THEN 1 ELSE 0 END) AS enabled,"
            "SUM(CASE WHEN i.enabled=1 THEN 0 ELSE 1 END) AS disabled,"
            "SUM(CASE WHEN i.enabled=1 AND i.refresh_interval_minutes>0 THEN 1 ELSE 0 END) AS scheduled,"
            "SUM(CASE WHEN i.enabled=1 AND i.refresh_interval_minutes<=0 THEN 1 ELSE 0 END) AS manual_only,"
            "SUM(CASE WHEN i.enabled=1 AND COALESCE(i.last_refreshed_at,'')='' THEN 1 ELSE 0 END) AS never_refreshed,"
            "SUM(CASE WHEN i.enabled=1 AND COALESCE(i.last_refreshed_at,'')<>'' "
            "AND datetime(i.last_refreshed_at) IS NULL THEN 1 ELSE 0 END) AS invalid_last_refreshed_at,"
            f"SUM(CASE WHEN {_RSS_DUE} THEN 1 ELSE 0 END) AS due_now,"
            "SUM(CASE WHEN i.enabled=1 AND i.refresh_interval_minutes<=0 "
            "AND TRIM(COALESCE(i.refresh_cron,''))<>'' THEN 1 ELSE 0 END) AS cron_not_active "
            "FROM rss_items i" + _RSS_RETRY_JOIN,
            (snapshot,),
        ).fetchone()
        entry_row = conn.execute(
            "SELECT "
            "COUNT(*) AS total,"
            f"SUM(CASE WHEN {_PENDING_VALID} THEN 1 ELSE 0 END) AS pending,"
            f"SUM(CASE WHEN {_PENDING_BACKLOG} THEN 1 ELSE 0 END) AS pending_backlog,"
            f"SUM(CASE WHEN {_SUBMITTING_VALID} THEN 1 ELSE 0 END) AS submitting,"
            f"SUM(CASE WHEN {_STALE_SUBMITTING} THEN 1 ELSE 0 END) AS stale_submitting,"
            "SUM(CASE WHEN e.status='failed' AND COALESCE(e.processed,0)=0 THEN 1 ELSE 0 END) AS failed,"
            "SUM(CASE WHEN e.status='downloaded' AND COALESCE(e.processed,0)=1 THEN 1 ELSE 0 END) AS downloaded,"
            "SUM(CASE WHEN e.status='downloaded' AND COALESCE(e.processed,0)=1 "
            "AND COALESCE(NULLIF(e.processed_at,''),'')<>'' "
            "AND datetime(e.processed_at) IS NOT NULL "
            "AND datetime(e.processed_at)>=datetime(?,'-24 hours') THEN 1 ELSE 0 END) AS downloaded_last_24h,"
            "SUM(CASE WHEN e.status='skipped' AND COALESCE(e.processed,0)=1 THEN 1 ELSE 0 END) AS skipped,"
            f"SUM(CASE WHEN {_INVALID_ENTRY} THEN 1 ELSE 0 END) AS unknown_or_inconsistent "
            "FROM rss_entries e",
            (snapshot, backlog_modifier, snapshot, stale_modifier, snapshot),
        ).fetchone()

        attention_sql = f"""
            WITH per_subscription AS (
                SELECT
                    i.id AS subscription_id,
                    {_RSS_DIAGNOSTIC_SCHEDULE_STATE} AS schedule_state,
                    CASE WHEN i.enabled=1 AND i.refresh_interval_minutes<=0
                        AND TRIM(COALESCE(i.refresh_cron,''))<>'' THEN 1 ELSE 0 END AS cron_not_active,
                    CASE WHEN i.enabled=1 AND COALESCE(i.last_refreshed_at,'')<>''
                        AND datetime(i.last_refreshed_at) IS NULL THEN 1 ELSE 0 END AS invalid_last_refreshed_at,
                    SUM(CASE WHEN {_PENDING_BACKLOG} THEN 1 ELSE 0 END) AS pending_backlog,
                    SUM(CASE WHEN {_STALE_SUBMITTING} THEN 1 ELSE 0 END) AS stale_submitting,
                    SUM(CASE WHEN e.status='failed' AND COALESCE(e.processed,0)=0 THEN 1 ELSE 0 END) AS failed_entries,
                    SUM(CASE WHEN e.id IS NOT NULL AND {_INVALID_ENTRY} THEN 1 ELSE 0 END) AS unknown_or_inconsistent
                FROM rss_items i
                {_RSS_RETRY_JOIN}
                LEFT JOIN rss_entries e ON e.rss_item_id=i.id
                GROUP BY i.id
            )
            SELECT subscription_id,schedule_state,cron_not_active,invalid_last_refreshed_at,
                   pending_backlog,stale_submitting,failed_entries,unknown_or_inconsistent
            FROM per_subscription
            WHERE cron_not_active>0 OR invalid_last_refreshed_at>0 OR pending_backlog>0
                  OR stale_submitting>0 OR failed_entries>0 OR unknown_or_inconsistent>0
            ORDER BY (failed_entries+stale_submitting+unknown_or_inconsistent) DESC,
                     invalid_last_refreshed_at DESC,pending_backlog DESC,
                     cron_not_active DESC,subscription_id ASC
            LIMIT ? OFFSET ?
        """
        attention_rows = conn.execute(
            attention_sql,
            (
                snapshot,
                snapshot,
                backlog_modifier,
                snapshot,
                stale_modifier,
                limit + 1,
                attention_offset,
            ),
        ).fetchall()

    subscriptions = {
        "total": int((subscription_row["total"] if subscription_row else 0) or 0),
        "enabled": int((subscription_row["enabled"] if subscription_row else 0) or 0),
        "disabled": int((subscription_row["disabled"] if subscription_row else 0) or 0),
        "scheduled": int((subscription_row["scheduled"] if subscription_row else 0) or 0),
        "manual_only": int((subscription_row["manual_only"] if subscription_row else 0) or 0),
        "never_refreshed": int((subscription_row["never_refreshed"] if subscription_row else 0) or 0),
        "invalid_last_refreshed_at": int(
            (subscription_row["invalid_last_refreshed_at"] if subscription_row else 0) or 0
        ),
        "due_now": int((subscription_row["due_now"] if subscription_row else 0) or 0),
        "cron_configured_but_not_scheduled": int(
            (subscription_row["cron_not_active"] if subscription_row else 0) or 0
        ),
    }
    pending = int((entry_row["pending"] if entry_row else 0) or 0)
    pending_backlog_count = int((entry_row["pending_backlog"] if entry_row else 0) or 0)
    submitting = int((entry_row["submitting"] if entry_row else 0) or 0)
    stale_submitting_count = int((entry_row["stale_submitting"] if entry_row else 0) or 0)
    downloaded = int((entry_row["downloaded"] if entry_row else 0) or 0)
    downloaded_last_24h = int(
        (entry_row["downloaded_last_24h"] if entry_row else 0) or 0
    )
    skipped = int((entry_row["skipped"] if entry_row else 0) or 0)
    entries = {
        "total": int((entry_row["total"] if entry_row else 0) or 0),
        "pending": pending,
        "pending_recent": max(0, pending - pending_backlog_count),
        "pending_backlog": pending_backlog_count,
        "submitting": submitting,
        "submitting_in_flight": max(0, submitting - stale_submitting_count),
        "stale_submitting": stale_submitting_count,
        "failed": int((entry_row["failed"] if entry_row else 0) or 0),
        "downloaded": downloaded,
        "downloaded_last_24h": downloaded_last_24h,
        "skipped": skipped,
        "terminal": downloaded + skipped,
        "unknown_or_inconsistent": int(
            (entry_row["unknown_or_inconsistent"] if entry_row else 0) or 0
        ),
    }
    projected_attention = [
        {
            "subscription_id": int(row["subscription_id"]),
            "schedule_state": str(row["schedule_state"]),
            "cron_configured_but_not_scheduled": bool(row["cron_not_active"]),
            "invalid_last_refreshed_at": bool(row["invalid_last_refreshed_at"]),
            "entry_counts": {
                "pending_backlog": int(row["pending_backlog"] or 0),
                "stale_submitting": int(row["stale_submitting"] or 0),
                "failed": int(row["failed_entries"] or 0),
                "unknown_or_inconsistent": int(row["unknown_or_inconsistent"] or 0),
            },
        }
        for row in attention_rows[:limit]
    ]
    return {
        "thresholds": {
            "stale_submitting_minutes": stale_minutes,
            "pending_backlog_hours": backlog_hours,
        },
        "subscriptions": subscriptions,
        "entries": entries,
        "attention_subscriptions": projected_attention,
        "attention_truncated": len(attention_rows) > limit,
    }


def _query_rss_subscription_safe_summaries(
    current_time: str,
    *,
    subscription_id: int | None,
    limit: int,
    after_id: int | None = None,
) -> list[sqlite3.Row]:
    """聚合 Agent 公开订阅；名称可展示，但不读取 URL、过滤词、正文或路径。"""
    stale_modifier = f"-{_DEFAULT_STALE_SUBMITTING_MINUTES} minutes"
    backlog_modifier = f"-{_DEFAULT_PENDING_BACKLOG_HOURS} hours"
    bounded_limit = max(1, min(100, (limit or 100)))
    selected_where = "WHERE id=?" if subscription_id is not None else "WHERE id>?" if after_id is not None else ""
    selected_params: list[object] = (
        [subscription_id] if subscription_id is not None else [after_id] if after_id is not None else []
    )

    with db.get_conn() as conn:
        total = (
            1
            if subscription_id is not None
            else int(conn.execute("SELECT COUNT(*) FROM rss_items").fetchone()[0] or 0)
        )
        query = f"""
            WITH selected_items AS (
                SELECT id,name,enabled,refresh_interval_minutes,last_refreshed_at,refresh_cron
                FROM rss_items
                {selected_where}
                ORDER BY id ASC
                LIMIT ?
            )
            SELECT
                i.id AS subscription_id,
                i.name AS subscription_name,
                ? AS subscription_total,
                CASE WHEN COALESCE(i.enabled,0)=1 THEN 1 ELSE 0 END AS enabled,
                {_RSS_DIAGNOSTIC_SCHEDULE_STATE} AS schedule_state,
                MAX(0, COALESCE(i.refresh_interval_minutes,0)) AS refresh_interval_minutes,
                CASE WHEN i.enabled=1 AND COALESCE(i.refresh_interval_minutes,0)<=0
                    AND TRIM(COALESCE(i.refresh_cron,''))<>'' THEN 1 ELSE 0 END AS cron_not_active,
                CASE WHEN i.enabled=1 AND COALESCE(i.last_refreshed_at,'')<>''
                    AND datetime(i.last_refreshed_at) IS NULL THEN 1 ELSE 0 END AS invalid_last_refreshed_at,
                COUNT(e.id) AS entry_total,
                SUM(CASE WHEN {_PENDING_VALID} THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN {_PENDING_BACKLOG} THEN 1 ELSE 0 END) AS pending_backlog,
                SUM(CASE WHEN {_SUBMITTING_VALID} THEN 1 ELSE 0 END) AS submitting,
                SUM(CASE WHEN {_STALE_SUBMITTING} THEN 1 ELSE 0 END) AS stale_submitting,
                SUM(CASE WHEN e.status='failed' AND COALESCE(e.processed,0)=0 THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN e.status='downloaded' AND COALESCE(e.processed,0)=1 THEN 1 ELSE 0 END) AS downloaded,
                SUM(CASE WHEN e.status='downloaded' AND COALESCE(e.processed,0)=1
                    AND COALESCE(NULLIF(e.processed_at,''),'')<>''
                    AND datetime(e.processed_at) IS NOT NULL
                    AND datetime(e.processed_at)>=datetime(?,'-24 hours') THEN 1 ELSE 0 END) AS downloaded_last_24h,
                SUM(CASE WHEN e.status='skipped' AND COALESCE(e.processed,0)=1 THEN 1 ELSE 0 END) AS skipped,
                SUM(CASE WHEN e.id IS NOT NULL AND {_INVALID_ENTRY} THEN 1 ELSE 0 END) AS unknown_or_inconsistent
            FROM selected_items i
            {_RSS_RETRY_JOIN}
            LEFT JOIN rss_entries e ON e.rss_item_id=i.id
            GROUP BY i.id
            ORDER BY i.id ASC
        """
        params = [
            *selected_params,
            bounded_limit,
            total,
            current_time,
            current_time,
            backlog_modifier,
            current_time,
            stale_modifier,
            current_time,
        ]
        return conn.execute(query, params).fetchall()


def _project_rss_subscription_safe_summary(row: sqlite3.Row) -> dict:
    pending = int(row["pending"] or 0)
    pending_backlog = int(row["pending_backlog"] or 0)
    submitting = int(row["submitting"] or 0)
    stale_submitting = int(row["stale_submitting"] or 0)
    failed = int(row["failed"] or 0)
    downloaded = int(row["downloaded"] or 0)
    downloaded_last_24h = int(row["downloaded_last_24h"] or 0)
    skipped = int(row["skipped"] or 0)
    inconsistent = int(row["unknown_or_inconsistent"] or 0)
    cron_not_active = bool(row["cron_not_active"])
    invalid_refreshed = bool(row["invalid_last_refreshed_at"])
    attention_count = (
        pending_backlog
        + stale_submitting
        + failed
        + inconsistent
        + int(cron_not_active)
        + int(invalid_refreshed)
    )
    return {
        "subscription_number": int(row["subscription_id"]),
        "name": str(row["subscription_name"] or "").strip()[:120],
        "enabled": bool(row["enabled"]),
        "schedule_state": str(row["schedule_state"]),
        "refresh_interval_minutes": int(row["refresh_interval_minutes"] or 0),
        "cron_configured_but_not_scheduled": cron_not_active,
        "invalid_last_refreshed_at": invalid_refreshed,
        "attention_count": attention_count,
        "entry_counts": {
            "total": int(row["entry_total"] or 0),
            "pending": pending,
            "pending_recent": max(0, pending - pending_backlog),
            "pending_backlog": pending_backlog,
            "submitting": submitting,
            "submitting_in_flight": max(0, submitting - stale_submitting),
            "stale_submitting": stale_submitting,
            "failed": failed,
            "downloaded": downloaded,
            "downloaded_last_24h": downloaded_last_24h,
            "skipped": skipped,
            "terminal": downloaded + skipped,
            "unknown_or_inconsistent": inconsistent,
        },
    }


def count_rss_downloaded_entries_since(
    current_time: str | None = None,
    *,
    hours: int = 24,
) -> int:
    """统计时间窗内全部订阅的成功下载数，不受摘要展示上限影响。"""
    snapshot = current_time or db.now()
    bounded_hours = max(1, min(24 * 31, (hours or 24)))
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) FROM rss_entries "
            "WHERE status='downloaded' AND COALESCE(processed,0)=1 "
            "AND COALESCE(NULLIF(processed_at,''),'')<>'' "
            "AND datetime(processed_at) IS NOT NULL "
            "AND datetime(processed_at)>=datetime(?,?)",
            (snapshot, f"-{bounded_hours} hours"),
        ).fetchone()
    return int((row[0] if row else 0) or 0)


def list_rss_subscription_safe_summaries(
    current_time: str | None = None,
    *,
    limit: int = 100,
    after_id: int | None = None,
) -> dict:
    """返回有界 RSS 订阅摘要；包含名称，不返回地址、过滤词、条目正文或路径。"""
    snapshot = current_time or db.now()
    bounded_limit = max(1, min(100, (limit or 100)))
    rows = _query_rss_subscription_safe_summaries(
        snapshot,
        subscription_id=None,
        limit=bounded_limit,
        after_id=after_id,
    )
    with db.get_conn() as conn:
        total = int(conn.execute("SELECT COUNT(*) FROM rss_items").fetchone()[0])
    return {
        "total": total,
        "returned": len(rows),
        "truncated": total > len(rows),
        "items": [_project_rss_subscription_safe_summary(row) for row in rows],
    }


def get_rss_subscription_safe_summary(
    subscription_id: int,
    current_time: str | None = None,
) -> dict | None:
    """按精确 ID 返回单个安全摘要；找不到时返回 None。"""
    rows = _query_rss_subscription_safe_summaries(
        current_time or db.now(),
        subscription_id=subscription_id,
        limit=1,
    )
    return _project_rss_subscription_safe_summary(rows[0]) if rows else None


def list_due_rss_subscriptions(current_time: str | None = None) -> list[sqlite3.Row]:
    current_time = current_time or db.now()
    with db.get_conn() as conn:
        return conn.execute(
            _rss_subscription_select() + _RSS_RETRY_JOIN + f" WHERE {_RSS_DUE} ORDER BY i.id",
            (current_time,),
        ).fetchall()


def _recover_after_restart(conn, timestamp: str) -> None:
    """启动时收束原单回执，重排可证明未提交的条目。"""
    _reconcile_rss_download_entries_conn(conn)
    # 同一次自动认领且所选目标未开始，才按当前订阅恢复，允许复用原请求。
    released = conn.execute(
        "UPDATE rss_entries AS e SET status='pending',submitted_at=NULL,"
        "download_request_id=NULL,download_request_key='',download_backend='' "
        "WHERE e.status='submitting' AND COALESCE(e.processed,0)=0 "
        "AND EXISTS (SELECT 1 FROM settings_kv k WHERE k.key=? || e.id AND k.value=e.submitted_at) "
        f"AND (({_RSS_NO_REQUEST}) OR EXISTS ("
        f"SELECT 1 FROM download_requests r WHERE r.id=e.download_request_id AND ({_RSS_TARGET_UNSTARTED}))) "
        "RETURNING id,rss_item_id,feed_key",
        (_RSS_AUTO_CLAIM_PREFIX,),
    ).fetchall()
    _retire_released_rss_entries(conn, released)
    conn.execute("DELETE FROM settings_kv WHERE key GLOB ?", (f"{_RSS_AUTO_CLAIM_PREFIX}*",))
    conn.execute(
        "UPDATE rss_entries SET status='failed', processed=0, processed_at=NULL, "
        "failure_code='submission_outcome_unknown', failure_retryable=0, "
        "failed_at=COALESCE(NULLIF(submitted_at,''),?) "
        "WHERE status='submitting' "
        "AND datetime(COALESCE(NULLIF(submitted_at,''),created_at)) "
        "< datetime('now','localtime','-15 minutes')",
        (timestamp,),
    )
