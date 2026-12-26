"""统一 Telegram 主动通知仓储；schema 仅由 db.init_db 初始化和迁移。"""
from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any
from app import database as db

DownloadNotificationState = tuple[int, dict[str, Any], dict[str, Any] | None]

_MAX_ATTEMPTS = 7
_LEASE_SECONDS = 120
_STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"
AGENT_CONTINUATION_EVENT_PREFIX = "tg:event:agent:agent-continuation:"
AGENT_DELIVERY_PREFIX_TERMINATED = "AgentDeliveryPrefixTerminated"
NOTIFICATION_RETENTION_DAYS = 30
_AGENT_EDIT_RETRYABLE = "AgentReceiptEditRetry:"
_AGENT_EDIT_MANUAL = "AgentReceiptEditRequested"
_BATCH_THREAD_PREFIX = "confirmation-batch:"
_LEGACY_AGENT_NETWORK_ERRORS = frozenset({"TimeoutError", "ConnectTimeout", "ReadTimeout", "ConnectionError"})
_CONTINUATION_EVENT_RANGE = (AGENT_CONTINUATION_EVENT_PREFIX, AGENT_CONTINUATION_EVENT_PREFIX[:-1] + ";")
# 发布端已有的 SHA256 identity + ':'；既有分段记录也使用同一顺序键，无需迁移。
_CONTINUATION_GROUP_LENGTH = len(AGENT_CONTINUATION_EVENT_PREFIX) + 65


def confirmation_notification_thread(token: str, payload: Mapping[str, Any]) -> str:
    """单张整理卡换票时仍沿用首次投递的消息线程。"""
    original = payload.get("_telegram_confirmation_thread")
    if isinstance(original, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", original):
        return f"confirmation:{original}"
    return f"confirmation:{token}"


def obsolete_confirmation_retry(
    thread_key: str, event_json: str, *, chat_id: str, conn: sqlite3.Connection | None = None,
) -> bool:
    """已领取的替换票不能再出现在旧消息上，也适用于升级前分开的通知行。"""
    if not thread_key.startswith("confirmation:"):
        return False
    try:
        actions = json.loads(event_json).get("actions") or []
        successor = next((
            match.group(1) for action in actions if isinstance(action, dict)
            if (match := re.fullmatch(r"orgc:([A-Za-z0-9_-]{1,64}):[^:]+", str(action.get("callback_data") or "")))
        ), "")
    except (AttributeError, TypeError, ValueError):
        return False
    if not successor or thread_key == f"confirmation:{successor}":
        return False
    if conn is None:
        with db.get_conn() as connection:
            return obsolete_confirmation_retry(thread_key, event_json, chat_id=chat_id, conn=connection)
    row = conn.execute(
        "SELECT status, expires_at FROM organize_confirmations WHERE token=? AND (chat_id=? OR chat_id='')",
        (successor, chat_id),
    ).fetchone()
    return row is not None and (row["status"] != "pending" or row["expires_at"] <= db.now())


def _future_stamp(delay_seconds: int, *, base_stamp: str = "") -> str:
    try:
        base = datetime.strptime((base_stamp or ""), _STAMP_FORMAT)
    except (TypeError, ValueError):
        base = datetime.now()
    return (base + timedelta(seconds=(delay_seconds or 0))).strftime(
        _STAMP_FORMAT
    )


_RSS_ALERT = re.compile(r"rss-alert:([0-9]+):[0-9a-f]{32}")


def _rss_payload(conn: sqlite3.Connection, key: str, payload: str) -> str | None:
    alert = _RSS_ALERT.fullmatch(key.removeprefix("tg:event:rss:").rpartition(":")[0])
    if not alert:
        return payload
    from app.repositories.rss import refresh_rss_alert_publication
    return refresh_rss_alert_publication(conn, int(alert[1]), alert[0], payload)


def suppress_rss_alert(conn: sqlite3.Connection, sub_id: int, event: str, stamp: str) -> None:
    match = _RSS_ALERT.fullmatch(event)
    if match and match[1] == str(sub_id):
        # 已经交给 Telegram 的请求仍要接收真实回执，不能续租，也不应在明确失败后重发。
        conn.execute(
            "UPDATE telegram_notification_outbox SET last_error='FeedRecovered',"
            "updated_at=CASE WHEN status='sending' THEN updated_at ELSE ? END,"
            "status=CASE WHEN status='sending' THEN status ELSE 'suppressed' END "
            "WHERE event_key GLOB ? AND topic='rss' AND status IN ('pending','retry_wait','sending')",
            (stamp, f"tg:event:rss:{event}:*"),
        )


def _recover_batch_message_id(
    conn: sqlite3.Connection, row: sqlite3.Row, payload: str, *, chat_id: str,
    thread_key: str, message_id: int, expected_revision: int | None,
) -> int | None:
    """只用经过回调核验的原卡补齐消息编号；0 保留未知投递，None 拒绝恢复。"""
    from app.agent.owner_routes import normalize_delivery_route

    try:
        event = json.loads(payload)
        if event.get("state") != "confirmation_batch":
            return 0
        batch = event["lifecycle"]["confirmation_batch"]
        recovery = batch.get("recovery")
        if recovery is None:
            return 0
        previous = json.loads(row["event_json"])
        route = normalize_delivery_route(previous.get("_delivery_route", {"chat_id": chat_id}))
        batch_id = thread_key.removeprefix(_BATCH_THREAD_PREFIX)
        if (expected_revision is None or row["message_id"] or row["sent_at"] is not None
                or row["topic"] != "confirmation" or row["thread_key"] != thread_key or row["chat_id"] != chat_id
                or previous.get("state") != "confirmation_batch"
                or previous["lifecycle"]["confirmation_batch"]["batch_id"] != batch_id
                or batch["batch_id"] != batch_id or route.get("chat_id") != chat_id
                or recovery["message_id"] != message_id or recovery["thread_id"] != (route.get("message_thread_id") or 1)):
            return None
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    claimed = conn.execute(
        "SELECT 1 FROM telegram_notification_outbox WHERE chat_id=? AND message_id=? LIMIT 1",
        (chat_id, message_id),
    ).fetchone()
    return None if claimed else message_id


def upsert_notification(
    event_key: str,
    *,
    thread_key: str = "",
    topic: str,
    importance: str,
    chat_id: str,
    event_json: str,
    preferred_message_id: int = 0,
    replace: bool = False,
    expected_confirmation_delivery: tuple[int, int] | None = None,
    expected_revision: int | None = None,
    expected_download_state: DownloadNotificationState | None = None,
    expected_local_media_task: tuple[int, int | None] | None = None,
    expected_edit_target: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """登记一次性事件或更新消息线程。

    ``replace=False`` 是一次性幂等事件；已有 key 不会重发。
    ``replace=True`` 会递增 revision，并在同一 Telegram 消息上更新。
    ``expected_revision=0`` 要求线程尚不存在，首次插入也遵守同一 CAS。
    """
    key = (event_key or "").strip()
    payload = (event_json or "").strip()
    if not key or not payload:
        return None
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if topic == "rss":
            payload = _rss_payload(conn, key, payload)
            if payload is None:
                return None
        # 源回执与目标线程必须在同一写事务内校验/更新；只在移交前读取
        # 租约会留下终态已发布、旧接纳随后覆写的窗口。
        if topic == "confirmation" and obsolete_confirmation_retry(thread_key, payload, chat_id=chat_id, conn=conn):
            return None
        if expected_confirmation_delivery is not None:
            delivery = conn.execute(
                "SELECT d.confirmation_token,d.chat_id,c.chat_id AS confirmation_chat_id,c.payload_json "
                "FROM organize_confirmation_delivery_outbox d "
                "LEFT JOIN organize_confirmations c ON c.token=d.confirmation_token "
                "WHERE d.id=? AND d.lease_generation=? AND d.status='sending'",
                expected_confirmation_delivery,
            ).fetchone()
            if delivery is None:
                return None
            if thread_key != f"confirmation:{delivery['confirmation_token']}":
                try:
                    confirmation_payload = json.loads(delivery["payload_json"] or "{}")
                except (TypeError, ValueError):
                    return None
                if not isinstance(confirmation_payload, dict):
                    return None
                batch_id = confirmation_payload.get("_confirmation_batch")
                if topic != "confirmation" or not chat_id:
                    return None
                if batch_id:
                    if (not isinstance(batch_id, str) or not re.fullmatch(r"[0-9a-f]{16,32}", batch_id)
                            or thread_key != f"confirmation-batch:{batch_id}"
                            or delivery["chat_id"] != chat_id or delivery["confirmation_chat_id"] != chat_id):
                        return None
                elif (thread_key != confirmation_notification_thread(delivery["confirmation_token"], confirmation_payload)
                      or delivery["chat_id"] not in ("", chat_id)
                      or delivery["confirmation_chat_id"] not in ("", chat_id)):
                    return None
        row = conn.execute(
            "SELECT id,status,revision,message_id,event_json,delivered_revision,sent_at,chat_id,thread_key,topic "
            "FROM telegram_notification_outbox WHERE event_key=?",
            (key,),
        ).fetchone()
        if expected_revision is not None and (row["revision"] if row is not None else 0) != expected_revision:
            return None
        if expected_edit_target is not None and (
            row is None or expected_edit_target[1] <= 0
            or (row["id"], row["message_id"]) != expected_edit_target
            or not row["sent_at"] or not row["delivered_revision"]
        ):
            return None
        if expected_download_state is not None:
            outbox_id, request, verification = expected_download_state
            # 旧卡被清理后，同线程的新卡会从相同的版本号开始。
            if (row["id"] if row else 0) != outbox_id:
                return None
            current = conn.execute(
                "SELECT * FROM download_requests WHERE id=?", (request["id"],),
            ).fetchone()
            if current is None or dict(current) != request:
                return None
            current_verification = conn.execute(
                "SELECT * FROM agent_download_verifications WHERE request_id=?", (request["id"],),
            ).fetchone()
            if current_verification is not None:
                current_verification = dict(current_verification)
                current_verification["targets"] = json.loads(current_verification.pop("targets_json"))
            if current_verification != verification:
                return None
        if expected_local_media_task is not None:
            task_id, expected_version = expected_local_media_task
            current_task = conn.execute(
                "SELECT version FROM local_media_tasks WHERE id=? AND owner='admin'", (task_id,),
            ).fetchone()
            if (current_task["version"] if current_task is not None else None) != expected_version:
                return None
        if row is None:
            conn.execute(
                "INSERT INTO telegram_notification_outbox("
                "event_key,thread_key,topic,importance,chat_id,event_json,message_id,"
                "revision,delivered_revision,status,attempts,lease_generation,"
                "next_attempt_at,last_error,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,1,0,'pending',0,0,?,'',?,?)",
                (
                    key,
                    (thread_key or ""),
                    (topic or "system"),
                    (importance or "result"),
                    (chat_id or ""),
                    payload,
                    (preferred_message_id or 0) or None,
                    stamp,
                    stamp,
                    stamp,
                ),
            )
        elif replace:
            message_id = int(row["message_id"] or 0)
            if message_id <= 0 < preferred_message_id and preferred_message_id != -message_id:
                if (topic == "confirmation" and thread_key.startswith(_BATCH_THREAD_PREFIX)
                        and row["status"] == "outcome_unknown" and not row["delivered_revision"]):
                    recovered_id = _recover_batch_message_id(
                        conn, row, payload, chat_id=chat_id, thread_key=thread_key,
                        message_id=preferred_message_id, expected_revision=expected_revision,
                    )
                    if recovered_id is None:
                        return None
                    message_id = recovered_id or message_id
                else:
                    message_id = preferred_message_id
            if str(row["event_json"] or "") == payload:
                status = str(row["status"] or "")
                revive = status in {"failed", "suppressed"} or (
                    status == "outcome_unknown" and message_id > 0
                )
                conn.execute(
                    "UPDATE telegram_notification_outbox SET thread_key=?,topic=?,"
                    "importance=?,chat_id=?,message_id=?,"
                    "status=CASE WHEN ? THEN 'pending' ELSE status END,"
                    "attempts=CASE WHEN ? THEN 0 ELSE attempts END,"
                    "next_attempt_at=CASE WHEN ? THEN ? ELSE next_attempt_at END,"
                    "last_error=CASE WHEN ? THEN '' ELSE last_error END,updated_at=? "
                    "WHERE event_key=?",
                    (
                        (thread_key or ""),
                        (topic or "system"),
                        (importance or "result"),
                        (chat_id or ""),
                        message_id or None,
                        int(revive),
                        int(revive),
                        int(revive),
                        stamp,
                        int(revive),
                        stamp,
                        key,
                    ),
                )
                return dict(conn.execute(
                    "SELECT * FROM telegram_notification_outbox WHERE event_key=?", (key,)
                ).fetchone())
            # SQLite 同一 UPDATE 的 CASE 读取旧列值。使用合并后的已知消息身份，
            # 让回调确认收到的候选卡安全转入编辑，而不是仍困在未知首次发送态。
            keep_unknown = str(row["status"] or "") == "outcome_unknown" and message_id <= 0
            conn.execute(
                "UPDATE telegram_notification_outbox SET thread_key=?,topic=?,importance=?,"
                "chat_id=?,event_json=?,message_id=?,revision=revision+1,"
                "status=CASE "
                "WHEN status='sending' THEN 'sending' "
                "WHEN ? "
                "THEN 'outcome_unknown' ELSE 'pending' END,"
                "attempts=CASE "
                "WHEN status='sending' OR "
                "? "
                "THEN attempts ELSE 0 END,"
                "next_attempt_at=?,"
                "last_error=CASE "
                "WHEN ? "
                "THEN last_error ELSE '' END,updated_at=? WHERE event_key=?",
                (
                    (thread_key or ""),
                    (topic or "system"),
                    (importance or "result"),
                    (chat_id or ""),
                    payload,
                    message_id or None,
                    int(keep_unknown),
                    int(keep_unknown),
                    stamp,
                    int(keep_unknown),
                    stamp,
                    key,
                ),
            )
        return dict(conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE event_key=?", (key,)
        ).fetchone())


def get_notification(event_key: str) -> dict[str, Any] | None:
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE event_key=?",
            ((event_key or ""),),
        ).fetchone()
    if row is None:
        return None
    notification = dict(row)
    if (notification["message_id"] or 0) < 0:
        notification["message_id"] = None
    return notification


def get_delivered_confirmation_batch_view(
    chat_id: str, message_id: int, *, thread_id: int | None, message_text: str | None = None,
) -> dict[str, Any] | None:
    """按物理消息定位批次；只有已证实送达的视图才提供页码和单组范围。"""
    from app.agent.owner_routes import normalize_delivery_route

    if not chat_id or type(message_id) is not int or message_id <= 0:
        return None
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT thread_key,event_json,status,revision,delivered_revision FROM telegram_notification_outbox "
            "WHERE chat_id=? AND message_id=? AND delivered_revision>0 AND sent_at IS NOT NULL "
            "AND topic='confirmation' AND thread_key>='confirmation-batch:' AND thread_key<'confirmation-batch;' LIMIT 2",
            (chat_id, message_id),
        ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    batch_id = row["thread_key"].removeprefix("confirmation-batch:")
    if not re.fullmatch(r"[0-9a-f]{16,32}", batch_id):
        return None
    try:
        event = json.loads(row["event_json"])
        if not isinstance(event, dict) or event.get("state") != "confirmation_batch":
            return None
        route = normalize_delivery_route(event.get("_delivery_route", {"chat_id": chat_id}))
        batch = event["lifecycle"]["confirmation_batch"]
    except (KeyError, TypeError, ValueError):
        return None
    # 无显式线程的投递在 General；Telegram 可用 1 表示同一个话题。
    if (route.get("chat_id") != chat_id or (route.get("message_thread_id") or 1) != (thread_id or 1)
            or not isinstance(batch, dict) or batch.get("batch_id") != batch_id):
        return None

    scope = {"batch_id": batch_id, "page": None, "detail_token": None}
    page, detail_token = batch.get("page"), batch.get("detail_token")
    if type(page) is not int or page < 1 or not isinstance(detail_token, str):
        return scope
    # 摘要仍指向同一批次；单组范围依赖已送达的详情版本。
    if detail_token and (row["status"] != "sent" or row["delivered_revision"] != row["revision"]):
        return scope
    if message_text is not None:
        lines = [line.strip() for line in message_text.splitlines() if line.strip()]
        if detail_token:
            from app.notifier import decorate_title

            if not lines or lines[0] != decorate_title(event.get("title")):
                return scope
        else:
            # 识别原回复的摘要结构，允许它来自同一物理消息送达过的旧页。
            if len(lines) < 3 or "整理" not in lines[0] or "批次" not in lines[0]:
                return scope
            labels = [line.partition("：")[0].rsplit(" ", 1)[-1] for line in lines[1:4]]
            if labels[:2] != ["媒体组", "进度"]:
                return scope
            page = 1
            if labels[2:] == ["分页"]:
                pagination = re.fullmatch(r"\s*([1-9][0-9]{0,3})\s*/\s*([1-9][0-9]{0,3})\s*", lines[3].partition("：")[2])
                if pagination is None or int(pagination[1]) > int(pagination[2]):
                    return scope
                page = int(pagination[1])
    return {"batch_id": batch_id, "page": page, "detail_token": detail_token}


def enqueue_agent_delivery_parts(
    parts: list[dict[str, Any]], *, allow_seed_recovery: bool = False,
) -> list[dict[str, Any]]:
    """完整回复一次提交；不能留下已入队的前半段而丢失正文/确认尾段。"""
    if not parts:
        raise ValueError("empty Agent delivery")
    group = _continuation_group(parts[0]["event_key"])
    if any(_continuation_group(part["event_key"]) != group for part in parts):
        raise ValueError("mixed Agent delivery groups")
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = [dict(row) for row in conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE event_key>=? AND event_key<? ORDER BY id",
            (group, group + ":"),
        )]
        if existing:
            expected = {part["event_key"]: json.loads(part["event_json"]) for part in parts}
            actual = {row["event_key"]: json.loads(row["event_json"]) for row in existing}
            if expected == actual:
                return existing
            # 只有组合层已从签名会话原 seed 重建并比对的后台投递可迁移旧半组。
            # 新组有 manifest 后即永久冻结；普通相同 ID 请求不能补段或换参数。
            legacy = all("reply_parts_total" not in row["_agent_continuation_delivery"]
                         and "reply_digest" not in row["_agent_continuation_delivery"] for row in actual.values())
            prefix = {int(key[len(group):].split(":", 1)[0]) for key in actual} == set(range(len(actual)))
            matches = set(actual) <= set(expected)
            if matches:
                for key, stored in actual.items():
                    proposed = json.loads(json.dumps(expected[key]))
                    proposed_delivery = proposed["_agent_continuation_delivery"]
                    proposed_delivery.pop("reply_parts_total", None)
                    proposed_delivery.pop("reply_digest", None)
                    # 新版派生的 plan_id 只用于逐段票据复核，不改变旧正文或按钮。
                    if "plan_id" not in stored["_agent_continuation_delivery"]:
                        proposed_delivery.pop("plan_id", None)
                    if proposed != stored:
                        matches = False
                        break
            if not (allow_seed_recovery and legacy and prefix and matches):
                raise ValueError("Agent delivery identity already binds a different immutable reply")
            for row in existing:
                conn.execute("UPDATE telegram_notification_outbox SET event_json=? WHERE id=?",
                             (json.dumps(expected[row["event_key"]], ensure_ascii=False, separators=(",", ":")), row["id"]))
        for part in parts:
            conn.execute(
                "INSERT OR IGNORE INTO telegram_notification_outbox("
                "event_key,thread_key,topic,importance,chat_id,event_json,message_id,"
                "revision,delivered_revision,status,attempts,lease_generation,"
                "next_attempt_at,last_error,created_at,updated_at) "
                "VALUES(?,'','agent','result',?,?,?,1,0,'pending',0,0,?,'',?,?)",
                (part["event_key"], part["chat_id"], part["event_json"],
                 part.get("message_id") or None, stamp, stamp, stamp),
            )
        for row in existing:
            if row["status"] in {"failed", "outcome_unknown", "suppressed"}:
                _suppress_blocked_parts(conn, row["event_key"], stamp)
        return [dict(row) for row in conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE event_key>=? AND event_key<? ORDER BY id",
            (group, group + ":"),
        )]


def latest_agent_delivery(
    *, owner: str, session_id: str, lifecycle_id: str, route: Mapping[str, Any], plan_id: str = "",
    delivered_message_id: int = 0, approval_turn_id: str = "",
) -> list[dict[str, Any]]:
    """只按宿主给出的完整身份读取实际投递；不把票据存在当作消息已送达。"""
    clauses = [
        "event_key>=?", "event_key<?", "topic='agent'", "chat_id=?", "json_valid(event_json)",
        "json_extract(event_json,'$._agent_continuation_delivery.owner')=?",
        "json_extract(event_json,'$._agent_continuation_delivery.session_id')=?",
        "json_extract(event_json,'$._agent_continuation_delivery.lifecycle_id')=?",
        "COALESCE(json_extract(event_json,'$._delivery_route.message_thread_id'),0)=?",
    ]
    values: list[Any] = [*_CONTINUATION_EVENT_RANGE, str(route.get("chat_id") or ""),
                         owner, session_id, lifecycle_id, int(route.get("message_thread_id") or 0)]
    if plan_id:
        clauses.append("json_extract(event_json,'$._agent_continuation_delivery.approval.plan_id')=?")
        values.append(plan_id)
    if approval_turn_id:
        suffix = f":{approval_turn_id}"
        clauses.extend((
            "json_type(event_json,'$._agent_continuation_delivery.approval')='object'",
            "substr(json_extract(event_json,'$._agent_continuation_delivery.delivery_id'),-length(?))=?",
        ))
        values.extend((suffix, suffix))
    if delivered_message_id:
        clauses.extend(("message_id=?", "delivered_revision>0", "sent_at IS NOT NULL"))
        values.append(delivered_message_id)
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT event_key FROM telegram_notification_outbox WHERE " + " AND ".join(clauses)
            + " ORDER BY id DESC LIMIT 1", values,
        ).fetchone()
    return get_agent_continuation_group(row["event_key"]) if row else []


def original_agent_plan_route(*, owner: str, session_id: str, lifecycle_id: str, plan_id: str) -> dict[str, Any]:
    """同一冻结计划的首次发布物理地址；会话共用时也不将卡片搬到另一话题。"""
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT event_json FROM telegram_notification_outbox "
            "WHERE event_key>=? AND event_key<? AND topic='agent' AND json_valid(event_json) "
            "AND json_extract(event_json,'$._agent_continuation_delivery.owner')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.session_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.lifecycle_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.approval.plan_id')=? ORDER BY id LIMIT 1",
            (*_CONTINUATION_EVENT_RANGE, owner, session_id, lifecycle_id, plan_id),
        ).fetchone()
    return dict(json.loads(row["event_json"])["_delivery_route"]) if row else {}


def delivered_agent_plan_messages(
    *, owner: str, session_id: str, lifecycle_id: str, plan_id: str, route: Mapping[str, Any], message_id: int = 0,
) -> list[dict[str, int]]:
    """每条已送达消息以最早的同计划卡登记为归属锚点，翻页不产生新消息。"""
    target = "AND message_id=? " if message_id else ""
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT MIN(id) AS id, message_id FROM telegram_notification_outbox "
            "WHERE event_key>=? AND event_key<? AND topic='agent' AND chat_id=? AND json_valid(event_json) "
            "AND json_extract(event_json,'$._agent_continuation_delivery.owner')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.session_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.lifecycle_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.approval.plan_id')=? "
            "AND COALESCE(json_extract(event_json,'$._delivery_route.message_thread_id'),0)=? "
            "AND message_id>0 AND delivered_revision>0 AND sent_at IS NOT NULL "
            + target + "GROUP BY message_id ORDER BY MIN(id)",
            (*_CONTINUATION_EVENT_RANGE, route["chat_id"], owner, session_id, lifecycle_id, plan_id,
             int(route.get("message_thread_id") or 0), *((message_id,) if message_id else ())),
        )]


def agent_confirmation_receipt_target(
    *, owner: str, session_id: str, lifecycle_id: str, plan_id: str, route: Mapping[str, Any],
) -> int | None:
    """找到已经登记的执行回执及其主消息；排队也意味着已形成业务回执。"""
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(CASE WHEN message_id>0 THEN message_id END, "
            "json_extract(event_json,'$._agent_continuation_delivery.edit_message_id'),0) AS target "
            "FROM telegram_notification_outbox "
            "WHERE event_key>=? AND event_key<? AND topic='agent' AND chat_id=? AND json_valid(event_json) "
            "AND json_extract(event_json,'$._agent_continuation_delivery.owner')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.session_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.lifecycle_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.confirmed_plan_id')=? "
            "AND COALESCE(json_extract(event_json,'$._delivery_route.message_thread_id'),0)=? "
            "ORDER BY id LIMIT 1",
            (*_CONTINUATION_EVENT_RANGE, route["chat_id"], owner, session_id, lifecycle_id, plan_id,
             int(route.get("message_thread_id") or 0)),
        ).fetchone()
    return int(row["target"]) if row else None


def unsettled_agent_plan_scopes(chat_id: str) -> list[dict[str, str]]:
    """找出票据已消失且至少一张已送达卡没有登记收尾的会话。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            """WITH deliveries AS MATERIALIZED (
                SELECT id,message_id,delivered_revision,sent_at,
                       json_extract(event_json,'$._agent_continuation_delivery') AS part
                FROM telegram_notification_outbox
                WHERE event_key>=? AND event_key<? AND topic='agent' AND chat_id=? AND json_valid(event_json)
            ), approvals AS (
                SELECT MIN(id) AS id,
                       json_extract(part,'$.owner') AS owner,
                       json_extract(part,'$.session_id') AS session_id,
                       json_extract(part,'$.lifecycle_id') AS lifecycle_id,
                       json_extract(part,'$.approval.plan_id') AS plan_id
                FROM deliveries
                WHERE message_id>0 AND delivered_revision>0 AND sent_at IS NOT NULL
                  AND json_type(part,'$.approval.plan_id')='text'
                GROUP BY owner,session_id,lifecycle_id,plan_id,message_id
            ), retired AS (
                SELECT json_extract(part,'$.cancelled_approval_id') AS id
                FROM deliveries WHERE json_type(part,'$.cancelled_approval_id')='integer'
                UNION
                SELECT json_extract(part,'$.confirmed_approval_id') AS id
                FROM deliveries WHERE json_type(part,'$.confirmed_approval_id')='integer'
            )
            SELECT DISTINCT owner,session_id,lifecycle_id,plan_id
            FROM approvals
            WHERE NOT EXISTS (SELECT 1 FROM retired WHERE retired.id=approvals.id)
              AND NOT EXISTS (SELECT 1 FROM agent_confirmations WHERE confirmation_id=approvals.plan_id)
            ORDER BY owner,session_id,lifecycle_id,plan_id""",
            (*_CONTINUATION_EVENT_RANGE, chat_id),
        )
        return [dict(row) for row in rows]


def newer_agent_edit_exists(
    item: Mapping[str, Any], delivery: Mapping[str, Any], *, conn: sqlite3.Connection | None = None,
) -> bool:
    """按冻结编辑目标比较发布顺序，改发后仍沿用原消息归属。"""
    target = delivery.get("edit_message_id") or abs(int(item.get("message_id") or 0))
    if not target:
        return False
    if conn is None:
        with db.get_conn() as connection:
            return newer_agent_edit_exists(item, delivery, conn=connection)
    if approval_id := delivery.get("cancelled_approval_id") or delivery.get("confirmed_approval_id"):
        plan_id = delivery.get("confirmed_plan_id") or delivery["plan_id"]
        return bool(conn.execute(
            "SELECT 1 FROM telegram_notification_outbox "
            "WHERE id>? AND id<>? AND chat_id=? AND event_key>=? AND event_key<? "
            "AND status<>'suppressed' AND json_valid(event_json) "
            "AND COALESCE(NULLIF(json_extract(event_json,'$._agent_continuation_delivery.edit_message_id'),0),ABS(message_id))=? "
            "AND (json_extract(event_json,'$._agent_continuation_delivery.plan_id') IS NOT ? "
            "OR json_extract(event_json,'$._agent_continuation_delivery.cancelled_approval_id') IS NOT NULL) LIMIT 1",
            (approval_id, item["id"], item["chat_id"], *_CONTINUATION_EVENT_RANGE, target, plan_id),
        ).fetchone())
    page_plan = str(delivery.get("plan_id") or "") if "detail_page" in delivery else ""
    return bool(conn.execute(
        "SELECT 1 FROM telegram_notification_outbox "
        "WHERE id>? AND chat_id=? AND event_key>=? AND event_key<? "
        "AND status<>'suppressed' AND json_valid(event_json) "
        "AND COALESCE(NULLIF(json_extract(event_json,'$._agent_continuation_delivery.edit_message_id'),0),ABS(message_id))=? "
        "AND json_extract(event_json,'$._agent_continuation_delivery.owner')=? "
        "AND json_extract(event_json,'$._agent_continuation_delivery.session_id')=? "
        "AND json_extract(event_json,'$._agent_continuation_delivery.lifecycle_id')=? "
        "AND (json_extract(event_json,'$._agent_continuation_delivery.delivery_id') NOT GLOB 'plan-view:*' "
        "OR (?<>'' AND json_type(event_json,'$._agent_continuation_delivery.detail_page')='integer' "
        "AND json_extract(event_json,'$._agent_continuation_delivery.plan_id')=?)) LIMIT 1",
        (item["id"], item["chat_id"], *_CONTINUATION_EVENT_RANGE, target,
         delivery["owner"], delivery["session_id"], delivery["lifecycle_id"], page_plan, page_plan),
    ).fetchone())


def requeue_agent_confirmation_edit(
    *, event_key: str, owner: str, session_id: str, lifecycle_id: str, plan_id: str,
    route: Mapping[str, Any], message_id: int,
) -> bool:
    """明确重发只重新领取已知原卡的冻结确认或取消回执。"""
    if message_id <= 0 or not event_key.startswith(AGENT_CONTINUATION_EVENT_PREFIX):
        return False
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE event_key=? AND topic='agent' "
            "AND chat_id=? AND message_id=? AND status='failed' AND attempts>=?",
            (event_key, route["chat_id"], message_id, _MAX_ATTEMPTS),
        ).fetchone()
        if row is None or not (row["last_error"].startswith(_AGENT_EDIT_RETRYABLE)
                               or row["last_error"] in _LEGACY_AGENT_NETWORK_ERRORS):
            return False
        stored = json.loads(row["event_json"])
        delivery = stored.get("_agent_continuation_delivery") or {}
        if delivery.get("delivery_id") == f"plan-cancel:{plan_id}:{message_id}":
            frozen_plan_id, approval_id = delivery.get("plan_id"), delivery.get("cancelled_approval_id")
        else:
            frozen_plan_id, approval_id = delivery.get("confirmed_plan_id"), delivery.get("confirmed_approval_id")
        if (stored.get("_delivery_route") != route or delivery.get("delivery_route") != route
                or (delivery.get("owner"), delivery.get("session_id"), delivery.get("lifecycle_id"),
                    frozen_plan_id, delivery.get("edit_message_id"))
                != (owner, session_id, lifecycle_id, plan_id, message_id)
                or not approval_id or newer_agent_edit_exists(dict(row), delivery, conn=conn)):
            return False
        stamp = db.now()
        conn.execute(
            "UPDATE telegram_notification_outbox SET status='pending',last_error=?,next_attempt_at=?,updated_at=? WHERE id=?",
            (_AGENT_EDIT_MANUAL, stamp, stamp, row["id"]),
        )
        return True


def list_recovered_organize_refresh_notifications(
    *, after_id: int = 0, limit: int = 100,
) -> list[dict[str, Any]]:
    """仅选本消息全部刷新路径已交接的父通知；待恢复依据仍在原 outbox。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM telegram_notification_outbox AS n WHERE id>? AND topic='organize' "
            "AND json_valid(event_json) "
            "AND json_array_length(event_json,'$.lifecycle.refresh.entries')>0 "
            "AND NOT EXISTS (SELECT 1 FROM strm_refresh_outbox AS r "
            "JOIN json_each(n.event_json,'$.lifecycle.refresh.entries') AS p "
            "ON r.path=json_extract(p.value,'$[0]') "
            "WHERE r.allow_emby=json_extract(p.value,'$[1]')) "
            "ORDER BY id LIMIT ?", (max(0, after_id), max(1, min(limit, 1000))),
        ).fetchall()
    return [dict(row) for row in rows]


def invalidate_pending_download_notifications_conn(
    conn: sqlite3.Connection, request_ids: list[int], *, timestamp: str,
) -> set[int]:
    """同业务撤销事务阻止未投递的旧快照；实际发送仍只归通知中心。

    按批查询和失效，不对每个请求重新全表查询；sending/unknown
    不能认定尚未发出，因此不重置其投递身份或自动重放。
    """
    threads = {f"download:{request_id}": request_id for request_id in request_ids}
    if not threads:
        return set()
    placeholders = ",".join("?" for _ in threads)
    rows = conn.execute(
        "SELECT thread_key FROM telegram_notification_outbox WHERE topic='download' "
        f"AND thread_key IN ({placeholders})", tuple(threads),
    ).fetchall()
    conn.execute(
        "UPDATE telegram_notification_outbox SET status='suppressed',"
        "last_error='DownloadStateChanged',updated_at=? "
        "WHERE topic='download' AND status IN ('pending','retry_wait') "
        f"AND thread_key IN ({placeholders})", (timestamp, *threads),
    )
    return {threads[str(row["thread_key"])] for row in rows}


def _prepare_delivery(conn: sqlite3.Connection, item: dict[str, Any], stamp: str) -> bool:
    """领取事务内使用最新事实，已在途的投递只按原租约结算。"""
    if item["topic"] == "rss":
        payload = _rss_payload(conn, item["event_key"], item["event_json"])
        reason = "FeedRecovered"
    elif item["topic"] == "media_subscription" and (notice := re.fullmatch(
        r"tg:event:media_subscription:media-subscription:([0-9]+):missing:[0-9a-f]+", item["event_key"]
    )):
        from app.repositories.media_experience import refresh_candidate_publication
        payload = refresh_candidate_publication(conn, int(notice[1]), item["event_json"])
        reason = "CandidatesExpired"
    else:
        return True
    if payload == item["event_json"]:
        return True
    if payload is not None:
        # 只更新尚未发出的内容，原地址、重试次数和等待时间不变。
        conn.execute(
            "UPDATE telegram_notification_outbox SET event_json=?,revision=revision+1 WHERE id=?",
            (payload, item["id"]),
        )
        item["event_json"] = payload
        item["revision"] += 1
        return True
    conn.execute(
        "UPDATE telegram_notification_outbox SET status='suppressed',last_error=?,updated_at=? WHERE id=?",
        (reason, stamp, item["id"]),
    )
    return False


def claim_due_notifications(
    *, limit: int = 20, event_key: str = "",
) -> list[dict[str, Any]]:
    stamp = db.now()
    claimed: list[dict[str, Any]] = []
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        stale_before = _future_stamp(-_LEASE_SECONDS, base_stamp=stamp)
        # 首次发送没有远端 message_id，租约过期只代表本地失去结果，不能
        # 据此认定 Telegram 未收到并盲目重发。先将这类记录隔离为结果未知；
        # 已知 message_id 的线程编辑仍可安全重领并原位收敛。
        expired = conn.execute(
            "UPDATE telegram_notification_outbox SET status='outcome_unknown',"
            "lease_generation=lease_generation+1,last_error='DeliveryOutcomeUnknown',"
            "updated_at=? WHERE status='sending' AND updated_at<=? "
            "AND COALESCE(message_id,0)<=0 RETURNING event_key",
            (stamp, stale_before),
        ).fetchall()
        for row in expired:
            _suppress_blocked_parts(conn, row[0], stamp)
        clauses = [
            "((status IN ('pending','retry_wait') AND next_attempt_at<=?) "
            "OR (status='sending' AND updated_at<=? "
            "AND COALESCE(message_id,0)>0))"
        ]
        # 每次领取只开放已确认送达的完整前缀；不能让部分事实缺失的确认卡先发出。
        # 关联查询按 event_key 唯一索引限定到同一回复，不阻塞其他回复/普通通知。
        group_length = _CONTINUATION_GROUP_LENGTH
        clauses.append(f"""(candidate.event_key NOT LIKE ? OR (
            SELECT COUNT(CASE WHEN prior.status='sent' THEN 1 END)
            FROM telegram_notification_outbox AS prior
            WHERE prior.event_key >= substr(candidate.event_key,1,{group_length})
              AND prior.event_key < substr(candidate.event_key,1,{group_length}) || ':'
              AND CAST(substr(prior.event_key,{group_length + 1}) AS INTEGER)
                  < CAST(substr(candidate.event_key,{group_length + 1}) AS INTEGER)
        ) = CAST(substr(candidate.event_key,{group_length + 1}) AS INTEGER))""")
        params: list[object] = [stamp, stale_before, AGENT_CONTINUATION_EVENT_PREFIX + "%"]
        if event_key:
            clauses.append("event_key=?")
            params.append(event_key)
        params.append(max(1, min((limit or 1), 100)))
        rows = conn.execute(
            "SELECT candidate.* FROM telegram_notification_outbox AS candidate WHERE "
            + " AND ".join(clauses)
            + " ORDER BY next_attempt_at,id LIMIT ?",
            tuple(params),
        ).fetchall()
        for row in rows:
            item = dict(row)
            if not _prepare_delivery(conn, item, stamp):
                continue
            generation = int(row["lease_generation"] or 0)
            updated = conn.execute(
                "UPDATE telegram_notification_outbox SET status='sending',"
                "lease_generation=lease_generation+1,updated_at=? "
                "WHERE id=? AND status=? AND lease_generation=?",
                (stamp, int(row["id"]), str(row["status"]), generation),
            )
            if updated.rowcount != 1:
                continue
            item["lease_generation"] = generation + 1
            claimed.append(item)
    return claimed


def complete_notification(
    notification_id: int,
    *,
    lease_generation: int,
    claimed_revision: int,
    message_id: int = 0,
) -> bool:
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT revision,event_key,last_error FROM telegram_notification_outbox WHERE id=? "
            "AND status='sending' AND lease_generation=?",
            (notification_id, lease_generation),
        ).fetchone()
        if row is None:
            return False
        latest_revision = int(row["revision"] or 0)
        status = "sent" if latest_revision == claimed_revision else "pending"
        cur = conn.execute(
            "UPDATE telegram_notification_outbox SET status=?,delivered_revision=?,"
            "message_id=COALESCE(NULLIF(?,0),message_id),attempts=0,last_error='',"
            "next_attempt_at=?,sent_at=?,updated_at=? WHERE id=? AND status='sending' "
            "AND lease_generation=?",
            (
                status,
                claimed_revision,
                (message_id or 0),
                stamp,
                stamp,
                stamp,
                notification_id,
                lease_generation,
            ),
        )
        if cur.rowcount and status == "sent" and row["last_error"] == _AGENT_EDIT_MANUAL:
            # 原卡确实恢复后，才释放此前仅因缺少前序回执而停止的未发送分段。
            group = _continuation_group(row["event_key"])
            conn.execute(
                "UPDATE telegram_notification_outbox SET status='pending',delivered_revision=0,"
                "last_error='',next_attempt_at=?,updated_at=? WHERE event_key>=? AND event_key<? "
                "AND status='suppressed' AND last_error=? AND sent_at IS NULL",
                (stamp, stamp, group, group + ":", AGENT_DELIVERY_PREFIX_TERMINATED),
            )
        return bool(cur.rowcount)


def reject_notification_message(notification_id: int, *, lease_generation: int, message_id: int) -> bool:
    """补发前持久作废编辑目标。负值记住被拒 ID，避免后续发布重新绑定它。"""
    with db.get_conn() as conn:
        # 手动恢复只核验并授权编辑原批次卡，Telegram 拒绝编辑时仍不得补发。
        stopped = conn.execute(
            "UPDATE telegram_notification_outbox SET status='failed',last_error='BatchRecoveryTargetUnavailable',"
            "updated_at=? WHERE id=? AND status='sending' AND lease_generation=? AND message_id=? "
            "AND topic='confirmation' AND thread_key LIKE 'confirmation-batch:%' "
            "AND (CASE WHEN json_valid(event_json) "
            "THEN json_extract(event_json,'$.lifecycle.confirmation_batch.recovery.message_id') END)=message_id",
            (db.now(), notification_id, lease_generation, message_id),
        )
        if stopped.rowcount:
            return False
        row = conn.execute(
            "UPDATE telegram_notification_outbox SET message_id=-message_id,updated_at=? "
            "WHERE id=? AND status='sending' AND lease_generation=? AND message_id=? AND message_id>0 "
            "AND NOT (topic='agent' AND last_error=?) RETURNING id",
            (db.now(), notification_id, lease_generation, message_id, _AGENT_EDIT_MANUAL),
        ).fetchone()
        if row is not None:
            return True
        # 手动重领只授权编辑原物理消息。原消息已被接管或明确拒绝编辑时，不能改为新发。
        conn.execute(
            "UPDATE telegram_notification_outbox SET status='suppressed',last_error='AgentReceiptTargetUnavailable',"
            "updated_at=? WHERE id=? AND status='sending' AND lease_generation=? AND message_id=? "
            "AND topic='agent' AND last_error=?",
            (db.now(), notification_id, lease_generation, message_id, _AGENT_EDIT_MANUAL),
        )
        return False


def retry_notification(
    notification_id: int,
    *,
    lease_generation: int,
    claimed_revision: int,
    error: str,
    retry_after_seconds: int = 0,
    outcome_unknown: bool = False,
    message_id: int = 0,
) -> str:
    """统一失败收敛：已知消息可幂等编辑，未知首次发送隔离，旧租约不写入。"""
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT attempts,revision,message_id,event_key,last_error FROM telegram_notification_outbox WHERE id=? "
            "AND status='sending' AND lease_generation=?",
            (notification_id, lease_generation),
        ).fetchone()
        if row is None:
            return "stale"
        known_message_id = int(row["message_id"] or message_id or 0)
        attempts = int(row["attempts"] or 0)
        next_attempt = stamp
        if outcome_unknown and known_message_id <= 0:
            # 包括编辑被明确拒绝后转为新发送的未知结果；不能拿旧 ID 盲目重放。
            status = "outcome_unknown"
        elif int(row["revision"] or 0) != claimed_revision:
            status = "pending"
            attempts = 0
            error = "PriorRevisionRetry:" + (error or "DeliveryFailed")
        elif row["last_error"] == "FeedRecovered" and row["event_key"].startswith("tg:event:rss:rss-alert:"):
            status, error = "suppressed", "FeedRecovered"
        else:
            attempts += 1
            status = "failed" if attempts >= _MAX_ATTEMPTS else "retry_wait"
            if status == "retry_wait":
                delay = max(
                    (retry_after_seconds or 0),
                    min(3600, 15 * (2 ** min(attempts - 1, 7))),
                )
                next_attempt = _future_stamp(delay, base_stamp=stamp)
            elif row["event_key"].startswith(AGENT_CONTINUATION_EVENT_PREFIX) and known_message_id > 0 and (
                known_message_id == message_id or row["last_error"] == _AGENT_EDIT_MANUAL
            ):
                error = _AGENT_EDIT_RETRYABLE + (error or "DeliveryFailed")
        conn.execute(
            "UPDATE telegram_notification_outbox SET status=?,attempts=?,"
            "message_id=?,last_error=?,next_attempt_at=?,updated_at=? "
            "WHERE id=? AND status='sending' AND lease_generation=?",
            (
                status,
                attempts,
                known_message_id or None,
                (error or "DeliveryFailed")[:300],
                next_attempt,
                stamp,
                notification_id,
                lease_generation,
            ),
        )
        if status in {"failed", "outcome_unknown"}:
            _suppress_blocked_parts(conn, row["event_key"], stamp)
        return status


def fail_notification(
    notification_id: int,
    *,
    lease_generation: int,
    claimed_revision: int,
    error: str,
) -> bool:
    """记录明确拒绝；迟到 worker 不得把更新后的 revision 一并判死。"""
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT revision,event_key FROM telegram_notification_outbox WHERE id=? "
            "AND status='sending' AND lease_generation=?",
            (notification_id, lease_generation),
        ).fetchone()
        if row is None:
            return False
        current_revision = row["revision"] == claimed_revision
        error = error or "TelegramRequestRejected"
        if not current_revision:
            error = "PriorRevisionRejected:" + error
        cur = conn.execute(
            "UPDATE telegram_notification_outbox SET status=?,"
            "attempts=CASE WHEN ? THEN attempts+1 ELSE 0 END,"
            "last_error=?,next_attempt_at=?,updated_at=? "
            "WHERE id=? AND status='sending' AND lease_generation=?",
            (
                "failed" if current_revision else "pending",
                current_revision,
                error[:300],
                stamp,
                stamp,
                notification_id,
                lease_generation,
            ),
        )
        if cur.rowcount and current_revision:
            _suppress_blocked_parts(conn, row["event_key"], stamp)
        return bool(cur.rowcount)


def suppress_notification(
    notification_id: int,
    *,
    lease_generation: int,
    claimed_revision: int,
    reason: str = "NotificationPolicyDisabled",
) -> bool:
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT revision FROM telegram_notification_outbox WHERE id=? "
            "AND status='sending' AND lease_generation=?",
            (notification_id, lease_generation),
        ).fetchone()
        if row is None:
            return False
        latest_revision = int(row["revision"] or 0)
        if latest_revision != claimed_revision:
            cur = conn.execute(
                "UPDATE telegram_notification_outbox SET status='pending',attempts=0,"
                "last_error=?,next_attempt_at=?,updated_at=? "
                "WHERE id=? AND status='sending' AND lease_generation=?",
                (
                    ("PriorRevisionSuppressed:" + (reason or "NotificationPolicyDisabled"))[:300],
                    stamp,
                    stamp,
                    notification_id,
                    lease_generation,
                ),
            )
            return bool(cur.rowcount)
        # 抑制只终结投递意图。已显示的卡片仍停留在最后一次收到回执的版本。
        cur = conn.execute(
            "UPDATE telegram_notification_outbox SET status='suppressed',"
            "last_error=?,updated_at=? "
            "WHERE id=? AND status='sending' AND lease_generation=?",
            (
                (reason or "NotificationPolicyDisabled")[:300],
                stamp,
                notification_id,
                lease_generation,
            ),
        )
        return bool(cur.rowcount)


def _continuation_group(event_key: str) -> str:
    group = event_key[:_CONTINUATION_GROUP_LENGTH]
    digest = group[len(AGENT_CONTINUATION_EVENT_PREFIX):-1]
    if (not event_key.startswith(AGENT_CONTINUATION_EVENT_PREFIX) or len(digest) != 64
            or group[-1:] != ":" or any(c not in "0123456789abcdef" for c in digest)):
        raise ValueError("invalid Agent continuation group")
    return group


def _suppress_blocked_parts(conn: sqlite3.Connection, event_key: str, stamp: str) -> None:
    """前序已到终态时，后续未发分段已无法通过前缀领取条件。"""
    if not event_key.startswith(AGENT_CONTINUATION_EVENT_PREFIX):
        return
    try:
        group = _continuation_group(event_key)
        part = int(event_key[len(group):].split(":", 1)[0])
    except ValueError:
        return
    conn.execute(
        "UPDATE telegram_notification_outbox SET status='suppressed',"
        "last_error=?,updated_at=? "
        "WHERE event_key>=? AND event_key<? AND status IN ('pending','retry_wait') "
        f"AND CAST(substr(event_key,{_CONTINUATION_GROUP_LENGTH + 1}) AS INTEGER)>?",
        (AGENT_DELIVERY_PREFIX_TERMINATED, stamp, group, group + ":", part),
    )


def get_agent_continuation_group(event_key: str) -> list[dict[str, Any]]:
    group = _continuation_group(event_key)
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE event_key>=? AND event_key<? ORDER BY id",
            (group, group + ":"),
        )]


def prefix_suppressed_candidate_delivery(
    *, owner: str, session_id: str, lifecycle_id: str, route: Mapping[str, Any],
    candidate_ref: str, group_key: str = "",
) -> str:
    """定位因前文失败而从未发送的同一候选段，已有投递组时只查该组。"""
    group = _continuation_group(group_key) if group_key else ""
    bounds = (group, group + ":") if group else _CONTINUATION_EVENT_RANGE
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT json_extract(event_json,'$._agent_continuation_delivery.delivery_id') AS delivery_id "
            "FROM telegram_notification_outbox WHERE event_key>=? AND event_key<? "
            "AND topic='agent' AND chat_id=? AND status='suppressed' AND last_error=? AND json_valid(event_json) "
            "AND json_extract(event_json,'$._agent_continuation_delivery.owner')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.session_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.lifecycle_id')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.candidate_ref')=? "
            "AND json_extract(event_json,'$._agent_continuation_delivery.delivery_route.chat_id')=? "
            "AND COALESCE(json_extract(event_json,'$._agent_continuation_delivery.delivery_route.message_thread_id'),0)=? "
            "ORDER BY id DESC LIMIT 1",
            (*bounds, route["chat_id"], AGENT_DELIVERY_PREFIX_TERMINATED, owner, session_id, lifecycle_id,
             candidate_ref, route["chat_id"], int(route.get("message_thread_id") or 0)),
        ).fetchone()
    return row["delivery_id"] if row and isinstance(row["delivery_id"], str) else ""


def get_delivered_agent_continuation_group(chat_id: str, message_id: int) -> list[dict[str, Any]]:
    """Resolve a delivered physical message to its original immutable reply parts."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT event_key FROM telegram_notification_outbox WHERE event_key>=? AND event_key<? "
            "AND chat_id=? AND message_id=? AND delivered_revision>0 AND sent_at IS NOT NULL LIMIT 2",
            (*_CONTINUATION_EVENT_RANGE, chat_id, message_id),
        ).fetchall()
    return get_agent_continuation_group(rows[0]["event_key"]) if len(rows) == 1 else []


def bind_agent_effect_delivery(
    notification_id: int, *, lease_generation: int, claimed_revision: int,
    expected_event_json: str, event_json: str,
) -> dict[str, Any] | None:
    """旧回执只补身份；精确领取者才能原位替换仍未变化的载荷。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        updated = conn.execute(
            "UPDATE telegram_notification_outbox SET event_json=? "
            "WHERE id=? AND status='sending' AND lease_generation=? AND revision=? AND event_json=?",
            (event_json, notification_id, lease_generation, claimed_revision, expected_event_json),
        )
        if updated.rowcount != 1:
            return None
        return dict(conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE id=?", (notification_id,),
        ).fetchone())


def bind_agent_continuation_group(
    notification_id: int, *, lease_generation: int, claimed_revision: int,
    parts: Mapping[int, tuple[int, str, str]],
) -> dict[str, Any] | None:
    """旧组只补持久身份；保持事件键、发送状态、远端回执和 revision 不变。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE id=? AND status='sending' "
            "AND lease_generation=? AND revision=?",
            (notification_id, lease_generation, claimed_revision),
        ).fetchone()
        if current is None:
            return None
        group = _continuation_group(current["event_key"])
        rows = conn.execute(
            "SELECT id,revision,event_json FROM telegram_notification_outbox WHERE event_key>=? AND event_key<?",
            (group, group + ":"),
        ).fetchall()
        if {row["id"] for row in rows} != set(parts) or any(
            (row["revision"], row["event_json"]) != parts[row["id"]][:2] for row in rows
        ):
            return None
        conn.executemany(
            "UPDATE telegram_notification_outbox SET event_json=? WHERE id=?",
            [(part[2], notification_id) for notification_id, part in parts.items()],
        )
        return dict(conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE id=?", (notification_id,),
        ).fetchone())


def suppress_agent_continuation_group(
    notification_id: int, *, lease_generation: int, claimed_revision: int, reason: str,
) -> bool:
    """精确领取者终结整组未发段；陈旧 lease/revision 不能误伤其它分段。"""
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT event_key FROM telegram_notification_outbox WHERE id=? AND status='sending' "
            "AND lease_generation=? AND revision=?",
            (notification_id, lease_generation, claimed_revision),
        ).fetchone()
        if current is None:
            return False
        group = _continuation_group(current["event_key"])
        conn.execute(
            "UPDATE telegram_notification_outbox SET status='suppressed',"
            "last_error=?,updated_at=? WHERE id=? OR (event_key>=? AND event_key<? "
            "AND status IN ('pending','retry_wait'))",
            ((reason or "InvalidAgentContinuationDelivery")[:300], stamp, notification_id, group, group + ":"),
        )
        return True


def _recover_deliveries(conn: sqlite3.Connection, stamp: str) -> int:
    """启动和数据库重开共用恢复规则；保留预算，不重放没有回执的新发送。"""
    cur = conn.execute(
        "UPDATE telegram_notification_outbox SET status=CASE "
        "WHEN COALESCE(message_id,0)<=0 THEN 'outcome_unknown' "
        "WHEN attempts>=? THEN 'failed' ELSE 'retry_wait' END,"
        "lease_generation=lease_generation+1,next_attempt_at=?,"
        "last_error=CASE WHEN COALESCE(message_id,0)>0 "
        "THEN 'ProcessInterrupted' ELSE 'DeliveryOutcomeUnknown' END,updated_at=? "
        "WHERE status='sending' OR (status='outcome_unknown' AND COALESCE(message_id,0)>0)",
        (_MAX_ATTEMPTS, stamp, stamp),
    )
    # 启动时同时收敛升级前已终止的多段回复。
    for (event_key,) in conn.execute(
        "SELECT event_key FROM telegram_notification_outbox WHERE event_key>=? AND event_key<? "
        "AND status IN ('failed','outcome_unknown','suppressed') "
        "AND last_error<>?",
        (*_CONTINUATION_EVENT_RANGE, AGENT_DELIVERY_PREFIX_TERMINATED),
    ).fetchall():
        _suppress_blocked_parts(conn, event_key, stamp)
    return (cur.rowcount or 0)


def recover_notifications() -> int:
    with db.get_conn() as conn:
        return _recover_deliveries(conn, db.now())


def purge_notifications(*, retention_days: int = NOTIFICATION_RETENTION_DAYS, limit: int = 1000) -> int:
    """清理旧终态；尚有待投递分段的回复保留前缀回执，避免清理破坏顺序证据。"""
    normal_cutoff = _future_stamp(-max(1, retention_days) * 86400)
    diagnostic_cutoff = _future_stamp(-max(90, retention_days) * 86400)
    group_length = _CONTINUATION_GROUP_LENGTH
    with db.get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM telegram_notification_outbox WHERE id IN ("
            "SELECT candidate.id FROM telegram_notification_outbox AS candidate WHERE "
            "((status IN ('sent','suppressed') AND updated_at<?) OR "
            "(status IN ('failed','outcome_unknown') AND updated_at<?)) "
            "AND (NOT json_valid(event_json) OR "
            "COALESCE(json_array_length(event_json,'$.lifecycle.refresh.entries'),0)=0) "
            f"""AND (candidate.event_key NOT LIKE ? OR (
                SELECT COUNT(CASE WHEN pending.status IN ('pending','retry_wait','sending') THEN 1 END)
                FROM telegram_notification_outbox AS pending
                WHERE pending.event_key >= substr(candidate.event_key,1,{group_length})
                  AND pending.event_key < substr(candidate.event_key,1,{group_length}) || ':'
            ) = 0) """
            "ORDER BY updated_at,id LIMIT ?)",
            (normal_cutoff, diagnostic_cutoff, AGENT_CONTINUATION_EVENT_PREFIX + "%",
             max(1, min(limit, 10000))),
        )
        return (cur.rowcount or 0)


def _recover_after_restart(conn, timestamp: str) -> None:
    """恢复可确定更新的消息；发送结果未知的新消息不得自动重放。"""
    conn.execute(
        "UPDATE organize_confirmation_delivery_outbox "
        "SET status='retry_wait',lease_generation=lease_generation+1,"
        "next_attempt_at=?,updated_at=? WHERE status='sending'",
        (timestamp, timestamp),
    )
    _recover_deliveries(conn, timestamp)
    for table in ("agent_download_verification_notification_outbox", "agent_library_patrol_notification_outbox"):
        conn.execute(
            f"UPDATE {table} SET status='discarded',lease_generation=lease_generation+1,"
            "payload_json='',last_error_type='DeliveryOutcomeUnknown',updated_at=? "
            "WHERE status='sending'", (timestamp,),
        )


def _enqueue_confirmation_delivery(
    conn: sqlite3.Connection,
    *,
    token: str,
    event_json: str,
    chat_id: str,
    message_id: int | None,
    timestamp: str,
) -> None:
    conn.execute(
        "INSERT INTO organize_confirmation_delivery_outbox("
        "confirmation_token,event_json,chat_id,message_id,status,attempts,"
        "lease_generation,next_attempt_at,last_error,sent_at,created_at,updated_at"
        ") VALUES(?,?,?,?,'pending',0,0,?,'',NULL,?,?) "
        "ON CONFLICT(confirmation_token) DO UPDATE SET "
        "event_json=excluded.event_json,chat_id=excluded.chat_id,"
        "message_id=excluded.message_id,status='pending',attempts=0,"
        "lease_generation=organize_confirmation_delivery_outbox.lease_generation+1,"
        "next_attempt_at=excluded.next_attempt_at,last_error='',sent_at=NULL,"
        "updated_at=excluded.updated_at",
        (
            (token or ""),
            (event_json or "{}"),
            (chat_id or ""),
            message_id if message_id else None,
            timestamp,
            timestamp,
            timestamp,
        ),
    )
