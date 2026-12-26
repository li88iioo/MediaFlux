"""整理候选确认、只读复核与 Telegram 确认投递的持久化。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timedelta

from app import database as db
from app.repositories import telegram_notifications

# 重试确认绑定原候选的 payload 键；仓储与确认服务共用。
RETRY_SELECTED_INDEX_KEY = "_retry_selected_index"
MANUAL_SEASON_CORRECTION_KEY = "_manual_season_correction"
MAX_REVIEW_FILES = 80
MAX_REVIEW_CASE_FILES = 1500
MAX_REVIEW_ATTEMPTS = 3
_MAX_CORRECTION_LOGS = 50
CORRECTION_STRM_KEY = "_organize_correction_receipt"
ARCHIVE_SETTLEMENT_KEY = "_archive_settlement_pending"

_CLOUD_PAYLOAD_SQL = "CASE WHEN json_valid(c.payload_json) THEN c.payload_json ELSE '{}' END"
# c 是确认快照，f 是该快照的视频成员，l 是原扫描日志。
CONFIRMATION_LOG_MEMBER_SQL = f"""
    l.file_id=json_extract(CASE WHEN f.type='object' THEN f.value END,'$.file_id')
    AND l.source_dir_id<>'' AND l.source_dir_id=json_extract({_CLOUD_PAYLOAD_SQL},'$.source_dir_id')
    AND l.original_parent_id<>'' AND l.original_parent_id=json_extract(CASE WHEN f.type='object' THEN f.value END,'$.parent_id')
    AND l.original_name<>'' AND l.original_name=json_extract(CASE WHEN f.type='object' THEN f.value END,'$.name')
    AND COALESCE(NULLIF(l.current_parent_id,''),l.original_parent_id)=l.original_parent_id
    AND COALESCE(NULLIF(l.current_name,''),l.original_name)=l.original_name
    AND l.updated_at<=c.created_at AND (
        (json_type({_CLOUD_PAYLOAD_SQL},'$._organize_log_ids')='array'
         AND l.id IN (SELECT value FROM json_each({_CLOUD_PAYLOAD_SQL},'$._organize_log_ids')))
        OR (json_type({_CLOUD_PAYLOAD_SQL},'$._organize_log_ids') IS NULL AND (
            (json_type({_CLOUD_PAYLOAD_SQL},'$._organize_log_upper_bound')='integer'
             AND l.id<=json_extract({_CLOUD_PAYLOAD_SQL},'$._organize_log_upper_bound'))
            OR (json_type({_CLOUD_PAYLOAD_SQL},'$._organize_log_upper_bound') IS NULL AND l.updated_at<c.created_at)))
    )
"""
_WAITING_LOG_SQL = """(l.status='manual' OR (l.status='skipped' AND (
    instr(COALESCE(l.error,''),'人工确认')>0 OR instr(COALESCE(l.error,''),'待确认')>0)))"""

_SAME_SCAN_OWNER_SQL = f"""
    COALESCE(json_extract({_CLOUD_PAYLOAD_SQL},'$.kind'),'guangya')='guangya'
    AND json_extract({_CLOUD_PAYLOAD_SQL},'$.source_dir_id')=?
    AND EXISTS (SELECT 1 FROM json_each({_CLOUD_PAYLOAD_SQL},'$.files') f
                WHERE json_extract(CASE WHEN f.type='object' THEN f.value END,'$.file_id')
                    IN (SELECT value FROM json_each(?)))
"""


def confirmation_member_ids(payload: dict, *, companions: bool = True) -> set[str]:
    files = payload.get("files") or []
    items = (*files, *(payload.get("companions") or [])) if companions else files
    return {item["file_id"] for item in items if isinstance(item, dict)
            and isinstance(item.get("file_id"), str) and item["file_id"]}


def _scan_owner(payload: dict) -> tuple[str, str]:
    source = str(payload.get("source_dir_id") or "") if (payload.get("kind") or "guangya") == "guangya" else ""
    return source, json.dumps(sorted(confirmation_member_ids(payload, companions=False)) if source else [])


def _has_newer_scan_owner(conn: sqlite3.Connection, row: sqlite3.Row, payload: dict) -> bool:
    source, members = _scan_owner(payload)
    return (payload.get("kind") or "guangya") == "guangya" and conn.execute(
        f"SELECT 1 FROM organize_confirmations c WHERE c.id>? "
        f"AND (c.fingerprint=? OR ({_SAME_SCAN_OWNER_SQL})) LIMIT 1",
        (row["id"], row["fingerprint"], source, members),
    ).fetchone() is not None


def _require_current_scan_owner(conn: sqlite3.Connection, row: sqlite3.Row, payload: dict) -> None:
    if _has_newer_scan_owner(conn, row, payload):
        raise ValueError("新的候选卡已替代本次确认，请刷新后重新选择")


def require_cloud_confirmation_write(token: str, *, download_settlement: dict | None = None) -> None:
    """在执行预演结束后复核原票仍拥有源成员，原回执的恢复不经过此入口。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM organize_confirmations WHERE token=?", (token,)).fetchone()
        if row is None or row["status"] != "running":
            raise ValueError("确认操作已失效，请刷新后重新选择")
        payload = json.loads(row["payload_json"])
        _require_current_scan_owner(conn, row, payload)
        if download_settlement is not None:
            from app.repositories.download_staging import requests_for_download_confirmation, same_staging_identity

            owners = requests_for_download_confirmation(payload, strict=True, conn=conn)
            if len(owners) != 1 or not same_staging_identity(owners[0], download_settlement["download_staging_identity"]):
                raise ValueError("原下载请求关联已变化，请重新核对整理任务")
            conn.execute(
                "UPDATE organize_confirmations SET result_json=?,updated_at=? WHERE id=?",
                (json.dumps(download_settlement, ensure_ascii=False), db.now(), row["id"]),
            )


# review_status / review_result_json 是每组的“建议槽”，Agent 复核与人工审阅共用：
# - Agent：waiting → pending → running → approved / abstained / failed；
#   临时失败仍为 pending，review_result_json.retry.next_attempt_at 保存自动重试时间。
# - 人工保存选择直接写 approved，review_result_json.source='human'，不认领、不执行；
# - 模型结果只在对应领取仍为 running 时写回，迟到结果不能覆盖新领取或人工选择。
# 真正执行的候选只看 selected_index 与 status，建议槽不代表已确认。


def confirmation_retry(row: sqlite3.Row, payload: dict, *, conn: sqlite3.Connection | None = None) -> tuple[int | None, str]:
    """返回受限候选和历史自动交接原因；无法证明来源时保留旧票约束。"""
    value = payload.get(RETRY_SELECTED_INDEX_KEY)
    if value is None:
        return None, ""
    try:
        index = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("确认任务数据损坏，请重新执行整理") from exc
    batch_id = payload.get("_confirmation_batch")
    if not batch_id or payload.get("review_only") is not True:
        return index, ""
    with (nullcontext(conn) if conn is not None else db.get_conn()) as connection:
        previous = connection.execute("""
            SELECT status, selected_index, confirmation_actor, error, payload_json
            FROM organize_confirmations
            WHERE fingerprint=? AND id<? AND chat_id=? AND CASE WHEN json_valid(payload_json)
                THEN json_extract(payload_json,'$._confirmation_batch') END=?
            ORDER BY id DESC LIMIT 1
        """, (row["fingerprint"], row["id"], row["chat_id"], batch_id)).fetchone()
    if (previous is not None and previous["status"] == "failed"
            and previous["confirmation_actor"] == "agent" and previous["selected_index"] == index):
        original = json.loads(previous["payload_json"])
        if original.get("_batch_auto_confirm") is True and not original.get("_explicit_approval"):
            return None, str(previous["error"] or "")
    return index, ""


def create_organize_confirmation(
    *,
    token: str,
    fingerprint: str,
    chat_id: str,
    source_name: str,
    directory_path: str,
    payload: dict,
    expires_at: str,
    organize_task_id: str = "",
    review_requested: bool = False,
    review_ready: bool = False,
    error: str = "",
    conn: sqlite3.Connection | None = None,
) -> int:
    """冻结原日志并原子替代已被重扫覆盖的候选。"""
    with (nullcontext(conn) if conn is not None else db.get_conn()) as connection:
        if conn is None:
            connection.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        # 日志上界随重试继承。原地纠正沿用日志 ID，每张新卡单独记录操作步骤上界。
        payload = dict(payload)
        if "_organize_log_upper_bound" not in payload:
            payload["_organize_log_upper_bound"] = connection.execute(
                "SELECT COALESCE(MAX(id),0) FROM organize_log"
            ).fetchone()[0]
        payload["_organize_step_upper_bound"] = connection.execute(
            "SELECT COALESCE(MAX(id),0) FROM organize_operation_steps"
        ).fetchone()[0]
        source, members = _scan_owner(payload)
        if "_organize_log_ids" not in payload and source:
            payload["_organize_log_ids"] = [row["id"] for row in connection.execute(
                f"""WITH c(payload_json,created_at) AS (VALUES (?,?))
                SELECT DISTINCT l.id FROM c JOIN json_each(c.payload_json,'$.files') f
                JOIN organize_log l ON ({CONFIRMATION_LOG_MEMBER_SQL})
                WHERE l.source='guangya' AND {_WAITING_LOG_SQL} ORDER BY l.id""",
                (json.dumps(payload, ensure_ascii=False), timestamp),
            )]
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        _require_no_running_correction(connection, encoded)
        superseded = connection.execute(
            "UPDATE organize_confirmations AS c SET status='expired',"
            "result_json=?,error='新的候选卡已替代本次确认',"
            "review_status=CASE WHEN review_status IN ('waiting','pending','running') "
            "THEN 'cancelled' ELSE review_status END,"
            "review_completed_at=CASE WHEN review_status IN ('waiting','pending','running') "
            "THEN ? ELSE review_completed_at END,"
            "completed_at=COALESCE(completed_at,?),rollup_applied=0,updated_at=? "
            # 旧票可能只有指纹。没有相同源文件的证据，不能撤销已接纳的排队任务。
            f"WHERE status IN ('pending','queued') AND ((status='pending' AND fingerprint=?) OR ({_SAME_SCAN_OWNER_SQL})) "
            "RETURNING *",
            (
                json.dumps({"resolution": "superseded"}, ensure_ascii=False),
                timestamp,
                timestamp,
                timestamp,
                fingerprint,
                source,
                members,
            ),
        ).fetchall()
        cursor = connection.execute(
            "INSERT INTO organize_confirmations("
            "token,fingerprint,chat_id,source_name,directory_path,payload_json,status,"
            "organize_task_id,rollup_applied,review_status,error,expires_at,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,'pending',?,0,?,?,?,?,?)",
            (
                token,
                fingerprint,
                (chat_id or ""),
                (source_name or ""),
                (directory_path or ""),
                encoded,
                (organize_task_id or ""),
                ("pending" if review_ready else "waiting") if review_requested else "",
                error,
                expires_at,
                timestamp,
                timestamp,
            ),
        )
        if superseded:
            from app.modules.organize_confirmations import enqueue_superseded_confirmation_delivery

            for old in superseded:
                enqueue_superseded_confirmation_delivery(connection, old, timestamp=timestamp)
        assert cursor.lastrowid is not None
        return cursor.lastrowid


def _log_confirmation_owners(
    conn: sqlite3.Connection, log_ids: list[int], *, minimum_confirmation_id: int = 0,
) -> dict[int, sqlite3.Row]:
    if not log_ids:
        return {}
    rows = conn.execute(
        f"""
        WITH matches AS (
            SELECT l.id AS log_id,l.file_id,c.token,c.status,c.expires_at,
                   json_type({_CLOUD_PAYLOAD_SQL},?) IS NOT NULL AS manual_season_correction,
                   CASE WHEN json_valid(c.review_result_json) THEN CASE
                       WHEN json_extract(c.review_result_json,'$.source')='human'
                       THEN json_extract(c.review_result_json,'$.candidate_index') END
                   END AS manual_candidate_index,
                   ROW_NUMBER() OVER (PARTITION BY l.id ORDER BY c.id DESC) AS latest
            FROM organize_log l
            JOIN organize_confirmations c ON c.id>=?
            JOIN json_each({_CLOUD_PAYLOAD_SQL},'$.files') f ON ({CONFIRMATION_LOG_MEMBER_SQL})
            WHERE l.id IN (SELECT value FROM json_each(?)) AND l.source='guangya' AND l.status='manual'
              AND COALESCE(json_extract({_CLOUD_PAYLOAD_SQL},'$.kind'),'guangya')='guangya'
        )
        SELECT *,NOT EXISTS (
            SELECT 1 FROM organize_log newer
            WHERE newer.source='guangya' AND newer.file_id=matches.file_id AND newer.id>matches.log_id
        ) AS latest_log FROM matches WHERE latest=1
        """, (f"$.{MANUAL_SEASON_CORRECTION_KEY}", minimum_confirmation_id, json.dumps(log_ids)),
    )
    return {row["log_id"]: row for row in rows}


def _pending_log_owners(conn: sqlite3.Connection, log_ids: list[int], timestamp: str) -> dict[int, str]:
    return {log_id: row["token"] for log_id, row in _log_confirmation_owners(conn, log_ids).items()
            if row["status"] == "pending" and row["expires_at"] > timestamp}


def pending_confirmation_tokens_by_log(log_ids: Iterable[int]) -> dict[int, str]:
    """按冻结日志范围定位最新确认单，禁止从已入队项回退到旧待确认单。"""
    ids = list(dict.fromkeys(log_ids))
    if not ids:
        return {}
    with db.get_conn() as conn:
        return _pending_log_owners(conn, ids, db.now())


def correction_log_confirmation(
    log_id: int, *, expected_token: str = "", conn: sqlite3.Connection | None = None,
) -> sqlite3.Row | None:
    """返回原日志在冻结范围内的最新确认及其状态。"""
    with (nullcontext(conn) if conn is not None else db.get_conn()) as connection:
        minimum_id = 0
        if expected_token:
            expected = connection.execute(
                "SELECT id FROM organize_confirmations WHERE token=?", (expected_token,),
            ).fetchone()
            if expected is None:
                return None
            minimum_id = expected["id"]
        return _log_confirmation_owners(
            connection, [log_id], minimum_confirmation_id=minimum_id,
        ).get(log_id)


def previous_correction_confirmation(conn: sqlite3.Connection, log_id: int, operation_token: str) -> str:
    """只认领同一日志前次纠正实际冻结的待确认单，普通日志无需反查确认历史。"""
    if not operation_token:
        return ""
    row = conn.execute(
        "SELECT c.token FROM organize_operation_steps s JOIN organize_confirmations c "
        "ON c.token=CASE WHEN json_valid(s.state_before_json) "
        "THEN json_extract(s.state_before_json,'$.correction_confirmation_id') END "
        "WHERE s.log_id=? AND s.operation_token=? AND s.step_index=1 AND s.action='move_rename' "
        "AND c.status='pending' AND c.expires_at>? "
        "AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
        "WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id)",
        (log_id, operation_token, db.now()),
    ).fetchone()
    return str(row["token"]) if row else ""


def staging_correction_confirmation(conn: sqlite3.Connection, log_id: int, request: dict) -> str:
    """找回真实隔离任务中的旧票；只用整理任务索引及其精确来源。"""
    from app.repositories.download_staging import _RELOCATED_CONFIRMATION_SQL, requests_for_download_confirmation

    task_id = str(request["organize_task_id"] or "")
    if not task_id:
        return ""
    candidates = []
    for row in conn.execute(
        "SELECT c.token,c.payload_json FROM organize_confirmations c JOIN organize_log l ON l.id=? "
        "WHERE c.organize_task_id=? AND c.status IN ('pending','failed','expired','cancelled') "
        f"AND NOT {_RELOCATED_CONFIRMATION_SQL} "
        "AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
        "WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id) "
        "AND CASE WHEN json_valid(c.payload_json) THEN "
        "CAST(json_extract(c.payload_json,'$.source_dir_id') AS TEXT)=l.source_dir_id "
        "AND EXISTS (SELECT 1 FROM json_each(c.payload_json,'$.files') f "
        "WHERE json_extract(CASE WHEN f.type='object' THEN f.value END,'$.file_id')=l.file_id) ELSE 0 END",
        (log_id, task_id),
    ):
        payload = json.loads(row["payload_json"])
        try:
            owners = requests_for_download_confirmation(payload, strict=True, conn=conn)
        except ValueError:
            continue
        if owners and owners[0]["id"] == request["id"] and owners[0]["organize_task_id"] == task_id:
            candidates.append(str(row["token"]))
    return candidates[0] if len(candidates) == 1 else ""


def _matches_pending_member(item: sqlite3.Row, snapshot: dict) -> bool:
    parent_id, name = snapshot.get("parent_id"), snapshot.get("name")
    size, etag = snapshot.get("size"), snapshot.get("etag")
    return (
        isinstance(parent_id, str) and bool(parent_id.strip())
        and isinstance(name, str) and bool(name.strip())
        and item["original_parent_id"] == item["current_parent_id"] == parent_id
        and item["original_name"] == item["current_name"] == name
        and (size is None or (type(size) is int and size == item["size"]))
        and (not etag or (isinstance(etag, str) and etag.lower() == str(item["etag"] or "").lower()))
    )


def _pending_reorganize_log_ids(
    conn: sqlite3.Connection, rows: list[sqlite3.Row], timestamp: str,
) -> dict[str, list[int]]:
    """整组文件及伴随物都与最新的原日志快照一致时才交给纠正识别。"""
    groups: dict[str, tuple[str, list[str], dict[str, dict]]] = {}
    video_count = 0
    for row in rows:
        if row["status"] != "pending" or row["expires_at"] <= timestamp:
            continue
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            continue
        source_id = payload.get("source_dir_id")
        files, companions = payload.get("files"), payload.get("companions", [])
        if not isinstance(source_id, str) or not source_id or not isinstance(files, list) or not files:
            continue
        if not isinstance(companions, list):
            continue
        video_count += len(files)
        if video_count > _MAX_CORRECTION_LOGS:
            return {}
        snapshots = {
            item["file_id"]: item for item in (*files, *companions)
            if isinstance(item, dict) and isinstance(item.get("file_id"), str) and item["file_id"].strip()
        }
        if len(snapshots) != len(files) + len(companions):
            continue
        groups[row["token"]] = (source_id, [item["file_id"] for item in files], snapshots)
    if not groups:
        return {}
    primary_ids = list({file_id for _, files, _ in groups.values() for file_id in files})
    logs = {row["file_id"]: row for row in conn.execute(
        "SELECT l.id,l.file_id,l.source_dir_id FROM json_each(?) f JOIN organize_log l ON l.id=("
        "SELECT id FROM organize_log WHERE source='guangya' AND file_id=f.value ORDER BY id DESC LIMIT 1) "
        "WHERE l.status='manual' AND COALESCE(l.legacy_incomplete,0)=0",
        (json.dumps(primary_ids),),
    )}
    owners = _pending_log_owners(conn, [row["id"] for row in logs.values()], timestamp)
    if not owners:
        return {}
    members: dict[int, list[sqlite3.Row]] = {}
    for item in conn.execute(
        "SELECT * FROM organize_log_items WHERE log_id IN (SELECT value FROM json_each(?))",
        (json.dumps(list(owners)),),
    ):
        members.setdefault(item["log_id"], []).append(item)
    result = {}
    for token, (source_id, file_ids, snapshots) in groups.items():
        group_logs = [logs[file_id] for file_id in file_ids if file_id in logs]
        if len(group_logs) != len(file_ids) or any(
            owners.get(log["id"]) != token or log["source_dir_id"] != source_id for log in group_logs
        ):
            continue
        items = [item for log in group_logs for item in members.get(log["id"], ())]
        if len(items) != len(snapshots) or {item["file_id"] for item in items} != snapshots.keys():
            continue
        videos = {(item["log_id"], item["file_id"]) for item in items if item["role"] == "video"}
        if videos != {(log["id"], log["file_id"]) for log in group_logs}:
            continue
        if all(_matches_pending_member(item, snapshots[item["file_id"]]) for item in items):
            result[token] = sorted(log["id"] for log in group_logs)
    return result


def get_organize_confirmation(token: str) -> sqlite3.Row | None:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM organize_confirmations WHERE token=?",
            ((token or ""),),
        ).fetchone()


def query_organize_confirmations(
    *, batch_id: str = "", task_id: str = "", source: str = "", reason: str = "",
    keyword: str = "", status: str = "pending", tokens: list[str] | None = None,
    chat_id: str | None = None, page: int = 1, page_size: int = 20, selection_limit: int = 1000,
    include_correction_logs: bool = False,
) -> dict:
    """Web、TG 和 SDK 使用同一持久候选集合；筛选值始终为绑定参数。"""
    clauses = ["json_valid(payload_json)", "COALESCE(json_extract(payload_json,'$.kind'),'guangya')='guangya'"]
    values: list[object] = []
    timestamp = db.now()
    for column, value in (("organize_task_id", task_id), ("source_name", source),
                          ("json_extract(payload_json,'$._confirmation_batch')", batch_id)):
        if value:
            clauses.append(f"{column}=?")
            values.append(value)
    if chat_id is not None:
        clauses.append("chat_id=?")
        values.append(chat_id)
    if status == "expired":
        clauses.append("(status='expired' OR (status='pending' AND expires_at<=?))")
        values.append(timestamp)
    elif status != "all":
        clauses.append("status=?")
        values.append(status)
        if status == "pending":
            clauses.append("expires_at>?")
            values.append(timestamp)
    for expression, text in (("COALESCE(json_extract(payload_json,'$.reason'),'')", reason),
                             ("directory_path || ' ' || source_name || ' ' || "
                              "COALESCE(json_extract(payload_json,'$.identity'),'')", keyword)):
        if text:
            clauses.append(f"instr(lower({expression}),lower(?))>0")
            values.append(text)
    if tokens is not None:
        if not tokens:
            return {"rows": [], "tokens": [], "total": 0, "counts": {}, "log_ids": {}}
        clauses.append("token IN (" + ",".join("?" for _ in tokens) + ")")
        values.extend(tokens)
    else:
        # 批内只计最新票；新批次重新扫描时仍保留原批次已失效的进度。
        same_batch = (" AND newer.chat_id=organize_confirmations.chat_id"
                      " AND CASE WHEN json_valid(newer.payload_json)"
                      " THEN json_extract(newer.payload_json,'$._confirmation_batch') END=?" if batch_id else "")
        clauses.append(
            f"NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
            f"WHERE newer.fingerprint=organize_confirmations.fingerprint "
            f"AND newer.id>organize_confirmations.id{same_batch})"
        )
        if batch_id:
            values.append(batch_id)
    where = " FROM organize_confirmations WHERE " + " AND ".join(clauses)
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        counts = dict(conn.execute(
            "SELECT CASE WHEN status='pending' AND expires_at<=? THEN 'expired' ELSE status END AS state,"
            "COUNT(*)" + where + " GROUP BY state", [timestamp, *values],
        ).fetchall())
        total = sum(counts.values())
        rows = conn.execute(
            "SELECT *" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
            [*values, page_size, min((page - 1) * page_size, total)],
        ).fetchall()
        selected = conn.execute(
            "SELECT token" + where + " ORDER BY id DESC LIMIT ?", [*values, selection_limit],
        ).fetchall()
        log_ids: dict[str, list[int]] = {}
        if (
            include_correction_logs and tokens is not None
            and len(tokens) <= _MAX_CORRECTION_LOGS and counts.get("pending")
        ):
            # 按整次选择计数，跨页同样受纠正入口的条数限制。
            video_count = conn.execute(
                "SELECT COALESCE(SUM(json_array_length(payload_json,'$.files')),0)" + where
                + " AND status='pending' AND expires_at>?", [*values, timestamp],
            ).fetchone()[0]
            if 0 < video_count <= _MAX_CORRECTION_LOGS:
                log_ids = _pending_reorganize_log_ids(conn, rows, timestamp)
        finished = json.dumps([row["token"] for row in rows if row["status"] != "pending"])
        for token, log_id in conn.execute("""
            WITH cards AS (
                SELECT token, status, CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END AS receipt
                FROM organize_confirmations WHERE token IN (SELECT value FROM json_each(?))
            )
            SELECT c.token, l.id FROM cards c JOIN organize_log l ON l.operation_token='recognition-confirm:'||c.token
            WHERE l.operation_token!=''
            UNION
            SELECT c.token, l.id FROM cards c, json_each(c.receipt, '$.organize_log_ids') i
            JOIN organize_log l ON l.id=i.value AND l.source='guangya'
            WHERE c.status='completed' AND json_extract(c.receipt,'$.resolution')='reorganized'
              AND json_type(c.receipt,'$.organize_log_ids')='array' AND i.type='integer'
            ORDER BY 2
        """, (finished,)):
            log_ids.setdefault(token, []).append(log_id)
    return {"rows": rows, "tokens": [row["token"] for row in selected],
            "total": total, "counts": counts, "log_ids": log_ids}


def can_discover_candidates(payload: dict) -> bool:
    """普通光鸭无候选案例可在主动复核或手动请求下只读补搜。"""
    files = payload.get("files")
    rules = payload.get("rules", {})
    return (
        (payload.get("kind") or "guangya") == "guangya"
        and not payload.get("candidates") and RETRY_SELECTED_INDEX_KEY not in payload
        and MANUAL_SEASON_CORRECTION_KEY not in payload
        and isinstance(rules, dict) and not rules.get("nsfw_exclusive")
        and isinstance(files, list) and 0 < len(files) <= MAX_REVIEW_CASE_FILES
        and all(isinstance(item, dict) and isinstance(item.get("name"), str)
                and item["name"].strip() for item in files)
    )


def request_organize_confirmation_reviews(tokens: list[str], *, chat_id: str | None = None) -> dict:
    """只读复核显式请求；切换模式与自动写入竞争同一数据库事务。"""
    counts = {"requested": 0, "unchanged": 0, "unavailable": 0}
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        for token in tokens:
            row = conn.execute("SELECT * FROM organize_confirmations WHERE token=?", (token,)).fetchone()
            if (row is None or (chat_id is not None and row["chat_id"] != chat_id)
                    or row["status"] != "pending" or row["expires_at"] <= timestamp):
                counts["unavailable"] += 1
                continue
            payload = json.loads(row["payload_json"])
            discover = not payload.get("candidates")
            if discover and not can_discover_candidates(payload):
                counts["unavailable"] += 1
                continue
            active = row["review_status"] in {"pending", "running", "approved"}
            if active and payload.get("review_only") and (not discover or payload.get("discover_candidates")):
                counts["unchanged"] += 1
                continue
            payload["review_only"] = True
            if discover:
                payload["discover_candidates"] = True
            conn.execute(
                "UPDATE organize_confirmations SET payload_json=?,review_status=?,"
                "review_attempts=?,review_result_json=CASE WHEN ? THEN review_result_json ELSE '' END,"
                "review_completed_at=CASE WHEN ? THEN review_completed_at ELSE NULL END,updated_at=? WHERE token=?",
                (json.dumps(payload, ensure_ascii=False), row["review_status"] if active else "pending",
                 row["review_attempts"] if active else 0, active, active, timestamp, token),
            )
            counts["unchanged" if active else "requested"] += 1
    return counts


def save_organize_confirmation_selection(token: str, candidate_index: int, *, chat_id: str | None = None) -> None:
    """保存人工审阅草稿，不认领、不执行；迟到的模型结果不得覆盖人工选择。"""
    save_organize_confirmation_selections([(token, candidate_index, None)], chat_id=chat_id)


def organize_confirmation_selection_snapshot(row: sqlite3.Row) -> str:
    """除冻结批次、候选和成员外，也绑定并发修改的选择及复核回执。"""
    scope = [organize_confirmation_skip_snapshot(row), row["selected_index"],
             row["review_status"], row["review_result_json"]]
    return hashlib.sha256(json.dumps(scope, ensure_ascii=False).encode()).hexdigest()


def save_organize_confirmation_selections(
    entries: list[tuple[str, int, str | None]], *, chat_id: str | None = None,
) -> None:
    """同一次选择的全部草稿原子保存。任何过期、改选或候选变化均回滚整组。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for token, candidate_index, snapshot in entries:
            row = conn.execute("SELECT * FROM organize_confirmations WHERE token=?", (token,)).fetchone()
            if row is None or (chat_id is not None and row["chat_id"] != chat_id):
                raise ValueError("确认操作不存在或已失效")
            if row["status"] != "pending" or row["expires_at"] <= db.now():
                raise ValueError("该确认已处理或过期，请刷新列表")
            if snapshot is not None and organize_confirmation_selection_snapshot(row) != snapshot:
                raise ValueError("确认组或已有选择已变化，请重新预览")
            payload = json.loads(row["payload_json"])
            if type(candidate_index) is not int or not 0 <= candidate_index < len(payload.get("candidates") or []):
                raise ValueError("候选参数无效")
            retry_index, _ = confirmation_retry(row, payload, conn=conn)
            if retry_index is not None and retry_index != candidate_index:
                raise ValueError("该重试确认已绑定其他候选")
            _require_no_running_correction(conn, row["payload_json"])
            payload["review_only"] = True
            try:
                previous_review = json.loads(row["review_result_json"] or "{}")
            except ValueError:
                previous_review = {}
            evidence = previous_review.get("evidence", []) if isinstance(previous_review, dict) else []
            conn.execute(
                "UPDATE organize_confirmations SET payload_json=?,review_status='approved',"
                "review_result_json=?,review_completed_at=?,updated_at=? WHERE token=?",
                (json.dumps(payload, ensure_ascii=False), json.dumps({"candidate_index": candidate_index,
                 "source": "human", "summary": "人工选择，尚未执行", "reason_code": "human_selected", "evidence": evidence}, ensure_ascii=False),
                 db.now(), db.now(), token),
            )


def activate_organize_confirmation_reviews(tokens: list[str]) -> int:
    """通知完成后只激活建卡时已授权主动复核的组。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        cursor = conn.execute(
            "UPDATE organize_confirmations SET review_status='pending',updated_at=? "
            "WHERE token IN (SELECT value FROM json_each(?)) AND status='pending' AND review_status='waiting' "
            "AND expires_at>?",
            (timestamp, json.dumps(tokens), timestamp),
        )
        return cursor.rowcount


def recover_interrupted_organize_confirmation_reviews(*, exclude_claims: Iterable[tuple[str, str]] = ()) -> tuple[int, list[sqlite3.Row]]:
    """恢复未决复核，回读仍待人工的中断回执以补发原消息。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        recovered = conn.execute("""
            UPDATE organize_confirmations
            SET review_status=CASE WHEN review_attempts>=3 THEN 'failed' ELSE 'pending' END,
                review_result_json=CASE WHEN review_attempts>=3 THEN :result ELSE review_result_json END,
                review_completed_at=CASE WHEN review_attempts>=3 THEN :now END, updated_at=:now
            WHERE review_status='running' AND status='pending'
              AND NOT EXISTS (SELECT 1 FROM json_each(:live) claim
                  WHERE json_extract(claim.value,'$[0]')=organize_confirmations.token
                    AND json_extract(claim.value,'$[1]')=organize_confirmations.review_started_at)
        """, {"now": timestamp, "result": json.dumps({
            "reason_code": "repeated_interruption", "summary": "Agent 复核连续中断，已保留人工确认",
        }, ensure_ascii=False), "live": json.dumps(list(exclude_claims))}).rowcount
        failed = conn.execute("""
            SELECT * FROM organize_confirmations WHERE status='pending' AND expires_at>?
              AND review_status='failed' AND json_valid(review_result_json)
              AND json_extract(review_result_json,'$.reason_code')='repeated_interruption'
        """, (timestamp,)).fetchall()
        return recovered, failed


def claim_next_organize_confirmation_review() -> sqlite3.Row | None:
    """按批次最久未服务优先原子领取；同批只运行一个窗口以复用身份。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        row = conn.execute("""
            WITH scoped AS (
                SELECT *, COALESCE(NULLIF(CASE WHEN json_valid(payload_json)
                    THEN json_extract(payload_json,'$._confirmation_batch') END,''),'case:'||token) AS review_scope
                FROM organize_confirmations WHERE expires_at>:now
            )
            SELECT c.id,c.review_started_at FROM scoped c
            WHERE c.review_status='pending' AND c.status='pending' AND c.review_attempts<:attempts
              AND COALESCE(CASE WHEN json_valid(c.review_result_json)
                    THEN json_extract(c.review_result_json,'$.retry.next_attempt_at') END,'')<=:now
              AND NOT EXISTS (SELECT 1 FROM scoped running WHERE running.review_scope=c.review_scope
                    AND running.review_status='running' AND running.status='pending')
            ORDER BY COALESCE((SELECT MAX(previous.review_started_at) FROM scoped previous
                       WHERE previous.review_scope=c.review_scope),'') ASC,
                     COALESCE(c.review_started_at,''),c.id ASC LIMIT 1
        """, {"now": timestamp, "attempts": MAX_REVIEW_ATTEMPTS}).fetchone()
        if row is None:
            return None
        # 保留上次时间，重启或时钟回拨后仍能生成严格更新的领取标记。
        started = datetime.now()
        if previous := row["review_started_at"]:
            started = max(started, datetime.fromisoformat(previous) + timedelta(microseconds=1))
        return conn.execute(
            "UPDATE organize_confirmations SET review_status='running',"
            "review_attempts=review_attempts+1,review_started_at=?,"
            "review_completed_at=NULL,updated_at=? "
            "WHERE id=? RETURNING *",
            (started.isoformat(sep=" ", timespec="microseconds"), timestamp, row["id"]),
        ).fetchone()


def defer_organize_confirmation_review(
    claim: sqlite3.Row, *, result: dict, delay_seconds: int,
    wait_kind: str = "provider", retry_at: str = "",
) -> sqlite3.Row | None:
    """当前领取的临时失败按期重排；重试计划与审计同一事务持久化。

    不延长原确认有效期、不重置尝试计数。人工保存、关闭单据或新的领取
    均会使旧结果失去写入权，重启也不会跳过已经保存的等待时间。
    """
    if type(delay_seconds) is not int or not 1 <= delay_seconds <= 86400:
        raise ValueError("复核重试等待时间无效")
    if wait_kind not in {"provider", "daily_budget", "continuation"}:
        raise ValueError("复核等待类型无效")
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        current = conn.execute(
            "SELECT * FROM organize_confirmations WHERE token=? AND status='pending' "
            "AND expires_at>? AND review_status='running' AND review_started_at=?",
            (claim["token"], timestamp, claim["review_started_at"]),
        ).fetchone()
        if current is None:
            return None
        now = datetime.now()
        target = now + timedelta(seconds=delay_seconds)
        if retry_at:
            target = datetime.fromisoformat(retry_at)
            if wait_kind == "daily_budget" and target.tzinfo is None and target <= now:
                target = now + timedelta(seconds=1)
            if target.tzinfo is not None or not now < target <= now + timedelta(days=1):
                raise ValueError("复核恢复时间无效")
        # 队列和公开回执沿用秒级时间；向上取整，避免在临时失败缓存仍有效时提前领取。
        if target.microsecond:
            target = target.replace(microsecond=0) + timedelta(seconds=1)
        next_attempt = target.isoformat(sep=" ", timespec="seconds")
        attempts = int(current["review_attempts"])
        # 等额度或已完成一块不是服务故障，不能吃掉仅三次的故障重试额度。
        if wait_kind != "provider":
            attempts = max(0, attempts - 1)
        exhausted = wait_kind == "provider" and attempts >= MAX_REVIEW_ATTEMPTS
        expires_before_retry = next_attempt >= current["expires_at"]
        terminal = exhausted or expires_before_retry
        payload = dict(result)
        payload["retry"] = {
            "attempt": attempts, "max_attempts": MAX_REVIEW_ATTEMPTS,
            "next_attempt_at": "" if terminal else next_attempt,
            "exhausted": exhausted, "expires_before_retry": expires_before_retry,
            "kind": wait_kind,
        }
        payload["summary"] = (
            f"临时故障已连续出现 {attempts} 次，自动重试已停止；可稍后重新复核。" if exhausted
            else "确认有效期不足以等待继续，自动复核已停止；请重新扫描后复核。" if expires_before_retry
            else "今日季集研究额度已用完，已保存进度；额度重置后自动继续。" if wait_kind == "daily_budget"
            else "本组已完成部分文件核验，进度已保存，将继续核验其余文件。" if wait_kind == "continuation"
            else f"依赖服务暂时不可用，已安排自动重试（第 {attempts + 1}/{MAX_REVIEW_ATTEMPTS} 次）。"
        )
        return conn.execute(
            "UPDATE organize_confirmations SET review_status=?,review_result_json=?,review_attempts=?,"
            "review_completed_at=?,updated_at=? WHERE id=? RETURNING *",
            ("failed" if terminal else "pending", json.dumps(payload, ensure_ascii=False, separators=(",", ":")), attempts,
             timestamp if terminal else None, timestamp, current["id"]),
        ).fetchone()


def save_organize_confirmation_review(
    claim: sqlite3.Row,
    *,
    status: str,
    result: dict,
    discovered_candidates: list[dict] | None = None,
    manual_only: bool = False,
) -> sqlite3.Row | None:
    """仅当前领取可暂存审计或保存终态；补搜候选与建议同时写入。"""
    if status not in {"running", "approved", "abstained", "failed", "cancelled"}:
        raise ValueError("Agent 复核状态无效")
    payload_expression = "payload_json"
    discovery_guard = ""
    bindings = {
        "status": status, "result": json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str),
        "token": claim["token"], "started_at": claim["review_started_at"],
    }
    if discovered_candidates:
        # 补搜结果与建议同时可见，永远不能覆盖已有候选或复活已处理/过期的卡。
        index = result.get("candidate_index")
        if status != "approved" or type(index) is not int or not 0 <= index < len(discovered_candidates):
            raise ValueError("补搜作品与复核建议不一致")
        payload_expression = "json_set(payload_json,'$.candidates',json(:candidates))"
        bindings["candidates"] = json.dumps(discovered_candidates, ensure_ascii=False)
        discovery_guard = (
            " AND json_extract(payload_json,'$.review_only')=1"
            " AND json_extract(payload_json,'$.discover_candidates')=1"
            " AND COALESCE(json_array_length(payload_json,'$.candidates'),0)=0"
        )
    if manual_only:
        payload_expression = f"json_set({payload_expression},'$.review_only',json('true'))"
    candidate_update = f",payload_json={payload_expression}" if payload_expression != "payload_json" else ""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        bindings["now"] = db.now()
        return conn.execute(
            "UPDATE organize_confirmations SET review_status=:status,review_result_json=:result,"
            "review_completed_at=CASE WHEN :status!='running' THEN :now END,"
            f"updated_at=:now{candidate_update} WHERE token=:token AND status='pending' AND expires_at>:now "
            f"AND review_status='running' AND review_started_at=:started_at{discovery_guard} RETURNING *", bindings,
        ).fetchone()


def list_organize_confirmations_for_task(
    organize_task_id: str, *, chat_id: str = ""
) -> list[sqlite3.Row]:
    """返回同一整理汇总关联的全部确认记录。"""
    task_id = (organize_task_id or "").strip()
    if not task_id:
        return []
    params: list[object] = [task_id]
    chat_clause = ""
    if (chat_id or "").strip():
        chat_clause = " AND chat_id=?"
        params.append((chat_id or "").strip())
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM organize_confirmations WHERE organize_task_id=?"
            + chat_clause
            + " ORDER BY id ASC",
            params,
        ).fetchall()


def list_unapplied_organize_confirmation_tasks(limit: int = 50, *, after_id: int = 0) -> list[sqlite3.Row]:
    """列出有终态但尚未回写原汇总的父任务，供启动恢复与定时收口。"""
    resolved_limit = max(1, min((limit or 50), 500))
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT organize_task_id,chat_id,MIN(id) AS first_id "
            "FROM organize_confirmations WHERE organize_task_id<>'' "
            "AND rollup_applied=0 AND status IN ('completed','failed','expired','cancelled') "
            "AND CASE WHEN json_valid(payload_json) THEN json_type(payload_json,'$.organize_rollup')='object' ELSE 0 END "
            "GROUP BY organize_task_id,chat_id ORDER BY (first_id<=?),first_id LIMIT ?",
            (after_id, resolved_limit),
        ).fetchall()


def mark_organize_confirmation_rollup_applied(
    rows: Iterable[sqlite3.Row],
) -> int:
    """只标记已读到的终态，新回执留给下一次收口。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        cursor = conn.executemany(
            "UPDATE organize_confirmations SET rollup_applied=1,updated_at=? "
            "WHERE id=? AND status=? AND result_json IS ? AND rollup_applied=0",
            ((timestamp, row["id"], row["status"], row["result_json"]) for row in rows),
        )
        return cursor.rowcount


def bind_organize_confirmation_message(
    token: str, *, chat_id: str, message_id: int | str
) -> None:
    """把确认卡位置写入已有 payload，供后台任务可靠更新同一条消息。"""
    try:
        resolved_message_id = int(message_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("确认消息参数无效") from exc
    if resolved_message_id <= 0:
        raise ValueError("确认消息参数无效")
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT chat_id,payload_json FROM organize_confirmations WHERE token=?",
            ((token or ""),),
        ).fetchone()
        if row is None:
            raise ValueError("确认操作不存在或已失效")
        expected_chat = str(row["chat_id"] or "")
        if expected_chat and expected_chat != (chat_id or ""):
            raise ValueError("确认操作不存在或已失效")
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except (TypeError, ValueError) as exc:
            raise ValueError("确认任务数据损坏，请重新执行整理") from exc
        if not isinstance(payload, dict):
            raise ValueError("确认任务数据损坏，请重新执行整理")
        payload["_telegram_message_id"] = resolved_message_id
        conn.execute(
            "UPDATE organize_confirmations SET payload_json=?,updated_at=? WHERE token=?",
            (
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                db.now(),
                (token or ""),
            ),
        )


def _pending_confirmation_row(conn: sqlite3.Connection, token: str, chat_id: str) -> sqlite3.Row:
    """读取仍待处理且属于该会话的确认单；不存在、越权与已处理统一拒绝。"""
    row = conn.execute(
        "SELECT * FROM organize_confirmations WHERE token=?",
        ((token or ""),),
    ).fetchone()
    if row is None:
        raise ValueError("确认操作不存在或已失效")
    expected_chat = str(row["chat_id"] or "")
    if expected_chat and expected_chat != (chat_id or ""):
        raise ValueError("确认操作不存在或已失效")
    if str(row["status"] or "") != "pending":
        raise ValueError("该确认操作已处理")
    return row


def _require_no_running_correction(conn: sqlite3.Connection, payload_json: str) -> None:
    payload = "CASE WHEN json_valid(?) THEN ? ELSE '{}' END"
    row = conn.execute(
        f"SELECT 1 FROM json_each({payload},'$.files') f "
        "JOIN organize_log l ON l.file_id=json_extract(CASE WHEN f.type='object' THEN f.value ELSE '{}' END,'$.file_id') "
        "WHERE l.source='guangya' AND l.status='reorganizing' "
        f"AND COALESCE(json_extract({payload},'$.kind'),'guangya')='guangya' LIMIT 1",
        (payload_json, payload_json, payload_json, payload_json),
    ).fetchone()
    if row is not None:
        raise ValueError("本组日志正在纠正，请等待操作结束后刷新")


def claim_organize_confirmation(
    token: str, *, chat_id: str, selected_index: int, actor: str = "human",
    event_json: str = "", message_id: int | None = None, explicit_approval: bool = False,
    expected_snapshot: tuple[str, str] | None = None, expected_review_started_at: str | None = None,
    review_audit: dict | None = None,
    admission: Callable[[], AbstractContextManager] | None = None,
) -> sqlite3.Row:
    """原子保存确认选择、自动复核证据和接纳回执。"""
    normalized_actor = (actor or "human").strip().lower()
    if normalized_actor not in {"human", "agent"}:
        raise ValueError("确认执行者无效")
    if review_audit is not None and (normalized_actor != "agent" or explicit_approval or expected_review_started_at is None):
        raise ValueError("自动复核证据缺少对应的领取")
    with (admission() if admission is not None else nullcontext()), db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        # 入队顺序必须反映按钮实际点击顺序。全局 db.now() 只精确到秒，
        # 连续点击会退化成记录创建顺序，因此仅为队列时间保留微秒。
        queued_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
        row = _pending_confirmation_row(conn, token, chat_id)
        if expected_snapshot is not None and (row["payload_json"], row["review_result_json"]) != expected_snapshot:
            raise ValueError("确认材料已变化，请重新预览")
        expired = str(row["expires_at"] or "") <= timestamp
        if expired:
            _expire_pending_confirmation(conn, token, timestamp=timestamp)
            claimed = None
        else:
            payload = json.loads(row["payload_json"])
            _require_current_scan_owner(conn, row, payload)
            if (payload.get("kind") or "guangya") == "guangya" and conn.execute(
                f"""SELECT 1 FROM organize_confirmations c
                JOIN json_each({_CLOUD_PAYLOAD_SQL}) members ON members.key IN ('files','companions')
                JOIN json_each(CASE WHEN members.type='array' THEN members.value ELSE '[]' END) f
                WHERE c.id<>? AND c.status IN ('queued','running')
                  AND COALESCE(json_extract({_CLOUD_PAYLOAD_SQL},'$.kind'),'guangya')='guangya'
                  AND json_extract(CASE WHEN f.type='object' THEN f.value END,'$.file_id')
                      IN (SELECT value FROM json_each(?)) LIMIT 1""",
                (row["id"], json.dumps(sorted(confirmation_member_ids(payload)))),
            ).fetchone():
                raise ValueError("本组与已入队或执行中的确认共享文件，请等待原操作结束")
            retry_index, _ = confirmation_retry(row, payload, conn=conn)
            if retry_index is not None and retry_index != selected_index:
                raise ValueError("该重试确认已绑定其他候选")
            _require_no_running_correction(conn, row["payload_json"])
            cursor = conn.execute(
                "UPDATE organize_confirmations SET status='queued',selected_index=?,"
                "payload_json=CASE WHEN ? THEN json_set(payload_json,'$._explicit_approval',json('true')) ELSE payload_json END,"
                "queued_at=?,confirmation_actor=?,task_id=?,error='',"
                "review_result_json=COALESCE(?,review_result_json),"
                "review_status=CASE "
                "WHEN ?='agent' THEN 'approved' "
                "WHEN ?='human' AND review_status IN ('waiting','pending','running') THEN 'cancelled' "
                "ELSE review_status END,"
                "review_completed_at=CASE "
                "WHEN ?='agent' THEN ? "
                "WHEN ?='human' AND review_status IN ('waiting','pending','running') THEN ? "
                "ELSE review_completed_at END,updated_at=? "
                "WHERE id=? AND status='pending' "
                "AND CASE WHEN json_valid(payload_json) THEN json_type(payload_json,?) IS NULL ELSE 1 END "
                "AND (?<>'agent' OR ? OR (review_status='running' AND review_started_at=? "
                "AND COALESCE(json_extract(payload_json,'$.review_only'),0)=0))",
                (
                    selected_index, explicit_approval, queued_at, normalized_actor, f"queue-{int(row['id']):06d}",
                    json.dumps(review_audit, ensure_ascii=False, separators=(",", ":"), default=str) if review_audit is not None else None,
                    normalized_actor, normalized_actor,
                    normalized_actor, timestamp,
                    normalized_actor, timestamp,
                    timestamp, int(row["id"]), f"$.{MANUAL_SEASON_CORRECTION_KEY}",
                    normalized_actor, explicit_approval, expected_review_started_at,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("该确认操作已处理")
            if event_json:
                telegram_notifications._enqueue_confirmation_delivery(
                    conn,
                    token=token,
                    event_json=event_json,
                    chat_id=chat_id,
                    message_id=message_id,
                    timestamp=timestamp,
                )
            claimed = conn.execute(
                "SELECT * FROM organize_confirmations WHERE id=?", (int(row["id"]),)
            ).fetchone()
    if expired:
        raise ValueError("确认操作已过期，请重新执行整理")
    assert claimed is not None
    return claimed


def organize_confirmation_skip_snapshot(row: sqlite3.Row) -> str:
    """冻结跳过组的身份、所属批次及成员，不把原始候选载荷放进 Agent 票据。"""
    scope = [row[key] for key in (
        "id", "token", "fingerprint", "chat_id", "organize_task_id", "source_name",
        "directory_path", "expires_at", "payload_json",
    )]
    encoded = json.dumps(scope, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def require_organize_confirmation_skip_snapshot(row: sqlite3.Row, expected: str) -> None:
    if str(row["expires_at"] or "") <= db.now() or organize_confirmation_skip_snapshot(row) != expected:
        raise ValueError("该确认组已过期或范围已变化，请重新核对")


def cancel_organize_confirmation(
    token: str,
    *,
    chat_id: str,
    event_json: str = "",
    message_id: int | None = None,
    enqueue_delivery: bool = True,
    resolution: str = "cancelled",
    expected_skip_snapshot: str | None = None,
    expected_log_ids: Iterable[int] = (),
) -> sqlite3.Row:
    """原子取消待确认任务、结算原日志并写入可选终态回执。"""
    from app.repositories.organize_history import settle_terminal_confirmations

    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        timestamp = db.now()
        row = _pending_confirmation_row(conn, token, chat_id)
        if expected_skip_snapshot is not None:
            require_organize_confirmation_skip_snapshot(row, expected_skip_snapshot)
        if str(row["expires_at"] or "") <= timestamp:
            _expire_pending_confirmation(conn, token, timestamp=timestamp)
            cancelled = None
        else:
            log_ids = list(expected_log_ids)
            if log_ids and _pending_log_owners(conn, log_ids, timestamp) != dict.fromkeys(log_ids, token):
                raise ValueError("原日志的待确认归属已变化，请刷新后重新选择")
            _require_current_scan_owner(conn, row, json.loads(row["payload_json"]))
            _require_no_running_correction(conn, row["payload_json"])
            cursor = conn.execute(
                "UPDATE organize_confirmations SET status='cancelled',selected_index=NULL,"
                "queued_at=NULL,task_id='',result_json=?,error='',"
                "review_status=CASE WHEN review_status IN ('waiting','pending','running') "
                "THEN 'cancelled' ELSE review_status END,"
                "review_completed_at=CASE WHEN review_status IN ('waiting','pending','running') "
                "THEN ? ELSE review_completed_at END,"
                "completed_at=?,updated_at=? "
                "WHERE id=? AND status='pending'",
                (
                    json.dumps(
                        {
                            "cancelled": True,
                            "resolution": (resolution or "cancelled"),
                        },
                        ensure_ascii=False,
                    ),
                    timestamp,
                    timestamp,
                    timestamp,
                    int(row["id"]),
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("该确认操作已处理")
            if resolution in {"skipped", "deferred"}:
                settle_terminal_confirmations(conn, token=token)
            cancelled = conn.execute(
                "SELECT * FROM organize_confirmations WHERE id=?", (int(row["id"]),)
            ).fetchone()
            if enqueue_delivery and (event_json or ""):
                telegram_notifications._enqueue_confirmation_delivery(
                    conn,
                    token=token,
                    event_json=event_json,
                    chat_id=str(row["chat_id"] or "") or (chat_id or ""),
                    message_id=message_id,
                    timestamp=timestamp,
                )
    if cancelled is None:
        raise ValueError("确认操作已过期，请重新执行整理")
    return cancelled


def list_due_pending_organize_confirmations(
    *, token: str = "", limit: int = 100
) -> list[sqlite3.Row]:
    """列出到期但尚未选择的候选；终态与回执由单条原子接口提交。"""
    timestamp = db.now()
    resolved_limit = max(1, min((limit or 100), 500))
    with db.get_conn() as conn:
        params: list[object] = [timestamp]
        token_clause = ""
        if (token or "").strip():
            token_clause = " AND token=?"
            params.append((token or "").strip())
        params.append(resolved_limit)
        return conn.execute(
            "SELECT * FROM organize_confirmations WHERE status='pending' "
            "AND expires_at<=?"
            + token_clause
            + " ORDER BY expires_at ASC,id ASC LIMIT ?",
            params,
        ).fetchall()


def _expire_pending_confirmation(conn: sqlite3.Connection, token: str, *, timestamp: str) -> sqlite3.Row | None:
    """在持有写事务时一起结算到期状态、原日志和原消息回执。"""
    from app.modules.organize_confirmations import enqueue_expired_confirmation_delivery
    from app.repositories.organize_history import settle_terminal_confirmations

    expired = conn.execute(
        "UPDATE organize_confirmations SET status='expired',selected_index=NULL,"
        "queued_at=NULL,task_id='',result_json=?,error='确认操作已过期',"
        "review_status=CASE WHEN review_status IN ('waiting','pending','running') "
        "THEN 'cancelled' ELSE review_status END,"
        "review_completed_at=CASE WHEN review_status IN ('waiting','pending','running') "
        "THEN ? ELSE review_completed_at END,"
        "completed_at=?,rollup_applied=0,updated_at=? "
        "WHERE token=? AND status='pending' AND expires_at<=? RETURNING *",
        (json.dumps({"resolution": "expired"}, ensure_ascii=False), timestamp, timestamp, timestamp, token, timestamp),
    ).fetchone()
    if expired is not None:
        settle_terminal_confirmations(conn, token=token)
        enqueue_expired_confirmation_delivery(conn, expired, timestamp=timestamp)
    return expired


def expire_organize_confirmation_with_delivery(token: str) -> sqlite3.Row | None:
    """定时收尾与点击到期使用同一个事务写入。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _expire_pending_confirmation(conn, token, timestamp=db.now())


def get_next_queued_organize_confirmation() -> sqlite3.Row | None:
    """返回最早的已确认 Telegram 整理任务；入队后不再按候选 TTL 失效。"""
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM organize_confirmations WHERE status='queued' "
            "ORDER BY COALESCE(queued_at,created_at) ASC,id ASC LIMIT 1"
        ).fetchone()


def get_organize_confirmation_queue_position(row_id: int) -> int:
    """按用户点击入队时间返回前方任务数量，并计入当前运行项。"""
    with db.get_conn() as conn:
        target = conn.execute(
            "SELECT id,COALESCE(queued_at,created_at) AS queue_time "
            "FROM organize_confirmations WHERE id=?",
            (row_id,),
        ).fetchone()
        if target is None:
            return 0
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM organize_confirmations "
            "WHERE id<>? AND (status='running' OR (status='queued' AND ("
            "COALESCE(queued_at,created_at)<? OR "
            "(COALESCE(queued_at,created_at)=? AND id<?))))",
            (
                row_id,
                str(target["queue_time"] or ""),
                str(target["queue_time"] or ""),
                row_id,
            ),
        ).fetchone()
    return int(row["total"] or 0) if row is not None else 0


def claim_queued_organize_confirmation(token: str) -> sqlite3.Row | None:
    """原子领取一个已排队确认；已选择任务不再因等待跨过 TTL 而失效。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE organize_confirmations SET status='running',error='',updated_at=? "
            "WHERE token=? AND status='queued'",
            (timestamp, (token or "")),
        )
        if cursor.rowcount != 1:
            return None
        return conn.execute(
            "SELECT * FROM organize_confirmations WHERE token=?",
            ((token or ""),),
        ).fetchone()


def requeue_organize_confirmation(token: str, error: str = "") -> None:
    """统一整理锁繁忙时保留用户选择并放回 FIFO 队列。"""
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE organize_confirmations SET status='queued',error=?,updated_at=? "
            "WHERE token=? AND status='running'",
            ((error or ""), db.now(), (token or "")),
        )


def update_organize_confirmation(token: str, **fields) -> None:
    allowed = {
        "status", "task_id", "result_json", "error", "completed_at",
        "review_status", "review_result_json", "review_started_at",
        "review_completed_at", "confirmation_actor",
    }
    sets: list[str] = []
    values: list[object] = []
    for key, value in fields.items():
        if key in allowed:
            sets.append(f"{key}=?")
            values.append(value)
    if not sets:
        return
    sets.append("updated_at=?")
    values.extend([db.now(), (token or "")])
    with db.get_conn() as conn:
        conn.execute(
            f"UPDATE organize_confirmations SET {','.join(sets)} WHERE token=?",
            values,
        )


def stage_cloud_archive_settlement(token: str, stats: dict) -> None:
    """保存在同一确认下已结束的归档结果，供终态和下游入队失败后恢复。"""
    with db.get_conn() as conn:
        cursor = conn.execute(
            "UPDATE organize_confirmations SET result_json=?,updated_at=? WHERE token=? AND status='running'",
            (json.dumps({**stats, ARCHIVE_SETTLEMENT_KEY: True}, ensure_ascii=False, default=str), db.now(), token),
        )
        if cursor.rowcount != 1:
            raise ValueError("原确认已变化，归档回执待核验")


def next_cloud_archive_settlement(after_id: int = 0, *, token: str = "") -> sqlite3.Row | None:
    with db.get_conn() as conn:
        return conn.execute(
            """
            SELECT c.* FROM organize_confirmations c
             WHERE (?='' OR c.token=?) AND (
                (c.status IN ('running','completed') AND CASE WHEN json_valid(c.result_json) THEN
                 json_extract(c.result_json,'$._archive_settlement_pending') END=1)
                OR (c.status IN ('running','failed') AND
                    NULLIF(CASE WHEN json_valid(c.payload_json)
                           THEN json_array_length(c.payload_json,'$.files') END,0)=(
                    SELECT COUNT(*) FROM organize_log l
                    WHERE l.operation_token='recognition-confirm:' || c.token
                      AND l.source='guangya' AND l.status='success'
                ) AND (c.status='running' OR NOT EXISTS (
                    SELECT 1 FROM organize_confirmations newer
                    WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id
                )))
             )
             ORDER BY (c.id<=?),c.id LIMIT 1
            """,
            (token, token, after_id),
        ).fetchone()


def cloud_archive_settlement_result(row: sqlite3.Row, *, conn: sqlite3.Connection | None = None) -> dict | None:
    """终态写入前断电时，只从覆盖整张确认的原归档流水重建可提交回执。"""
    try:
        result = json.loads(row["result_json"] or "{}")
        payload = json.loads(row["payload_json"] or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("kind", "guangya") != "guangya":
        return None
    if isinstance(result, dict) and result.get(ARCHIVE_SETTLEMENT_KEY) is True:
        return result
    if row["status"] not in {"running", "failed"}:
        return None
    files, candidates, rules = (payload.get(key) for key in ("files", "candidates", "rules"))
    selected = row["selected_index"]
    if (
        not isinstance(files, list) or not files or not isinstance(candidates, list)
        or type(selected) is not int or not 0 <= selected < len(candidates)
        or not isinstance(candidates[selected], dict) or not isinstance(rules, dict)
        or not (target_id := rules.get("target_dir_id"))
    ):
        return None
    candidate = candidates[selected]
    provider = candidate.get("provider") or "tmdb"
    external_id = str(candidate.get("tmdb_id" if provider == "tmdb" else "external_id") or "")
    if not external_id:
        return None
    inputs = {str(item.get("file_id") or ""): item for item in files if isinstance(item, dict)}
    if "" in inputs or len(inputs) != len(files):
        return None
    companion_entries = payload.get("companions") or []
    if not isinstance(companion_entries, list):
        return None
    companions = {str(item.get("file_id") or ""): item for item in companion_entries if isinstance(item, dict)}
    operation_token = "recognition-confirm:" + row["token"]
    with (nullcontext(conn) if conn is not None else db.get_conn()) as connection:
        logs = connection.execute(
            """
            SELECT original.* FROM organize_log original
            WHERE original.operation_token=?
              AND NOT EXISTS (
                  SELECT 1 FROM organize_log newer
                  WHERE newer.file_id=original.file_id AND newer.source='guangya'
                    AND newer.id>original.id
                    AND newer.status IN ('success','deleted','returned','reverted','interrupted','partial_failed',
                                         'reorganizing','returning','reverting','deleting')
              )
            ORDER BY original.id
            """,
            (operation_token,),
        ).fetchall()
        if len(logs) != len(inputs) or {log["file_id"] for log in logs} != inputs.keys():
            return None
        members = connection.execute(
            "SELECT item.* FROM organize_log_items item JOIN organize_log log"
            " ON log.id=item.log_id WHERE log.operation_token=? ORDER BY item.id",
            (operation_token,),
        ).fetchall()
    by_log: dict[int, list[sqlite3.Row]] = {}
    for item in members:
        by_log.setdefault(item["log_id"], []).append(item)
    changes = []
    metadata_moved = subtitle_moved = 0
    for log in logs:
        items = by_log.get(log["id"], [])
        rel_dir, _, name = str(log["new_path"] or "").rpartition("/")
        video = [item for item in items if item["role"] == "video"]
        log_id = log["tmdb_id"] if provider == "tmdb" else log["external_id"]
        if (
            log["source"] != "guangya" or log["operation_type"] != "organize" or log["status"] != "success"
            or log["legacy_incomplete"] or str(log_id) != external_id
            or (log["provider"] or "tmdb") != provider or log["media_type"] != candidate.get("media_type")
            or len(video) != 1 or video[0]["file_id"] != log["file_id"] or not name
            or name != video[0]["current_name"] or log["current_parent_id"] != video[0]["current_parent_id"]
        ):
            return None
        for item in items:
            is_video = item["role"] == "video"
            original = (inputs if is_video else companions).get(item["file_id"])
            if (
                original is None or item["status"] != "success"
                or (item["original_parent_id"], item["original_name"], item["size"], item["etag"]) != (
                    str(original.get("parent_id") or ""), str(original.get("name") or ""),
                    original.get("size") or 0, str(original.get("etag") or ""),
                )
                or not item["current_name"] or item["current_parent_id"] != log["current_parent_id"]
            ):
                return None
            changes.append({
                "source_id": target_id, "rel_dir": rel_dir, "action": "upsert",
                "kind": "video" if is_video else "metadata", "file_id": item["file_id"],
                "name": item["current_name"], "parent_id": item["current_parent_id"],
                "etag": item["etag"], "size": item["size"],
            })
            metadata_moved += not is_video
            subtitle_moved += item["role"] == "subtitle"
    recorded_download = result if isinstance(result, dict) else {}
    return {
        ARCHIVE_SETTLEMENT_KEY: True, "total": len(inputs), "moved": len(inputs),
        "failed": 0, "skipped": 0, "need_confirm": 0, "metadata_moved": metadata_moved,
        "subtitle_moved": subtitle_moved, "strm_changes": changes,
        # 只有写前冻结的请求可以继承收尾授权，旧票据不会从当前绑定反推。
        "download_staging_identity": recorded_download.get("download_staging_identity", {}),
        "download_staging_policy": recorded_download.get("download_staging_policy", "retained"),
    }


def complete_organize_confirmation_with_delivery(
    token: str,
    *,
    result_json: str,
    event_json: str,
    chat_id: str,
    message_id: int | None,
    enqueue_delivery: bool = True,
    recover_failed: bool = False,
) -> None:
    """原子保存成功终态、下载收尾意图与可选回执。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute(
            "UPDATE organize_confirmations SET status='completed',result_json=?,error='',"
            "completed_at=?,rollup_applied=0,updated_at=? "
            "WHERE token=? AND status=?",
            ((result_json or "{}"), timestamp, timestamp, (token or ""), "failed" if recover_failed else "running"),
        )
        if cursor.rowcount != 1:
            raise ValueError("确认操作不存在或已失效")
        # 收尾意图与确认终态同事务落盘；即使回执静默或随后进程中断，
        # 下载隔离目录也能由后台安全恢复，而不是永久留下旧待处理状态。
        from app.repositories.download_staging_reconcile import (
            enqueue_confirmation_cleanup,
        )
        from app.repositories.organize_history import settle_terminal_confirmations

        settle_terminal_confirmations(conn, token=token)
        enqueue_confirmation_cleanup(conn, token=token, timestamp=timestamp)
        if enqueue_delivery:
            telegram_notifications._enqueue_confirmation_delivery(
                conn,
                token=token,
                event_json=event_json,
                chat_id=chat_id,
                message_id=message_id,
                timestamp=timestamp,
            )


def fail_organize_confirmation_with_delivery(
    token: str,
    *,
    error: str,
    event_json: str,
    chat_id: str,
    message_id: int | None,
    enqueue_delivery: bool = True,
    season_correction_expires_at: str = "",
    retry: tuple[str, dict, str] | None = None,
) -> None:
    """原子保存失败状态、后续确认票及回执，或将原票退回待人工选季。"""
    from app.repositories.organize_history import settle_terminal_confirmations

    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if retry is not None or season_correction_expires_at:
            original = conn.execute("SELECT * FROM organize_confirmations WHERE token=?", (token,)).fetchone()
            if (original is not None and original["status"] == "running"
                    and _has_newer_scan_owner(conn, original, json.loads(original["payload_json"]))):
                conn.execute(
                    "UPDATE organize_confirmations SET status='expired',result_json=?,error=?,"
                    "completed_at=?,rollup_applied=0,updated_at=? WHERE token=?",
                    (json.dumps({"resolution": "superseded"}), "新的候选卡已替代本次确认",
                     timestamp, timestamp, token),
                )
                from app.modules.organize_confirmations import enqueue_superseded_confirmation_delivery

                enqueue_superseded_confirmation_delivery(conn, original, timestamp=timestamp)
                return
        if season_correction_expires_at:
            # 写前预演停在未知季号时，保留作品身份和原日志边界，撤销所有候选执行与复核入口。
            cursor = conn.execute(
                "UPDATE organize_confirmations SET status='pending',selected_index=NULL,"
                "payload_json=json_remove(json_set(payload_json,?,"
                "json_extract(payload_json,'$.candidates[' || selected_index || ']'),"
                "'$.candidates',json('[]')),'$._explicit_approval'),"
                "review_status='',review_result_json='',review_started_at=NULL,review_completed_at=NULL,"
                "queued_at=NULL,task_id='',result_json='',error=?,completed_at=NULL,rollup_applied=0,"
                "expires_at=?,updated_at=? "
                "WHERE token=? AND status='running'",
                (
                    f"$.{MANUAL_SEASON_CORRECTION_KEY}",
                    (error or ""),
                    season_correction_expires_at,
                    timestamp,
                    (token or ""),
                ),
            )
        else:
            cursor = conn.execute(
                "UPDATE organize_confirmations SET status='failed',error=?,completed_at=?,"
                "rollup_applied=0,updated_at=? "
                "WHERE token=? AND status IN ('queued','running')",
                ((error or ""), timestamp, timestamp, (token or "")),
            )
        if cursor.rowcount != 1:
            raise ValueError("确认操作不存在或已失效")
        if retry is not None:
            retry_token, retry_payload, expires_at = retry
            original = conn.execute(
                "SELECT * FROM organize_confirmations WHERE token=?", (token,),
            ).fetchone()
            create_organize_confirmation(
                token=retry_token, fingerprint=original["fingerprint"],
                chat_id=chat_id or original["chat_id"], source_name=original["source_name"],
                directory_path=original["directory_path"], payload=retry_payload,
                expires_at=expires_at, organize_task_id=original["organize_task_id"],
                error="" if RETRY_SELECTED_INDEX_KEY in retry_payload else error, conn=conn,
            )
        elif not season_correction_expires_at:
            settle_terminal_confirmations(conn, token=token)
        if enqueue_delivery:
            telegram_notifications._enqueue_confirmation_delivery(
                conn,
                token=token,
                event_json=event_json,
                chat_id=chat_id,
                message_id=message_id,
                timestamp=timestamp,
            )


def claim_due_organize_confirmation_delivery(
    *,
    current_time: str,
    stale_before: str,
    token: str = "",
) -> sqlite3.Row | None:
    """原子领取一条到期回执；租约代数防止迟到 worker 覆盖新结果。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        params: list[object] = [current_time, stale_before]
        token_clause = ""
        if (token or ""):
            token_clause = " AND confirmation_token=?"
            params.append(token)
        row = conn.execute(
            "SELECT * FROM organize_confirmation_delivery_outbox WHERE (("
            "status IN ('pending','retry_wait') AND next_attempt_at<=?) OR "
            "(status='sending' AND updated_at<=?))"
            + token_clause
            + " ORDER BY next_attempt_at ASC,id ASC LIMIT 1",
            params,
        ).fetchone()
        if row is None:
            return None
        cursor = conn.execute(
            "UPDATE organize_confirmation_delivery_outbox SET status='sending',"
            "lease_generation=lease_generation+1,updated_at=? WHERE id=? AND "
            "lease_generation=? AND status=?",
            (
                current_time,
                int(row["id"]),
                int(row["lease_generation"]),
                str(row["status"]),
            ),
        )
        if cursor.rowcount != 1:
            return None
        return conn.execute(
            "SELECT * FROM organize_confirmation_delivery_outbox WHERE id=?",
            (int(row["id"]),),
        ).fetchone()


def complete_organize_confirmation_delivery(
    delivery_id: int, *, expected_lease_generation: int, sent_at: str
) -> bool:
    with db.get_conn() as conn:
        cursor = conn.execute(
            "UPDATE organize_confirmation_delivery_outbox SET status='sent',sent_at=?,"
            "last_error='',updated_at=? WHERE id=? AND status='sending' AND lease_generation=?",
            (
                sent_at,
                sent_at,
                delivery_id,
                expected_lease_generation,
            ),
        )
        return cursor.rowcount == 1


def retry_organize_confirmation_delivery(
    delivery_id: int,
    *,
    expected_lease_generation: int,
    next_attempt_at: str,
    error: str,
) -> bool:
    with db.get_conn() as conn:
        cursor = conn.execute(
            "UPDATE organize_confirmation_delivery_outbox SET status='retry_wait',"
            "attempts=attempts+1,next_attempt_at=?,last_error=?,updated_at=? "
            "WHERE id=? AND status='sending' AND lease_generation=?",
            (
                next_attempt_at,
                (error or "DeliveryFailed")[:500],
                db.now(),
                delivery_id,
                expected_lease_generation,
            ),
        )
        return cursor.rowcount == 1


def get_organize_confirmation_delivery(token: str) -> sqlite3.Row | None:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM organize_confirmation_delivery_outbox WHERE confirmation_token=?",
            ((token or ""),),
        ).fetchone()


# ===== 调用方事务内的确认结算（下载重整、手动整理、重启恢复）=====
def expire_relocated_confirmation_conn(conn: sqlite3.Connection, confirmation_id: int, *, timestamp: str) -> None:
    """源目录已被重新整理接管时，结束仍待确认的旧候选。"""
    conn.execute(
        "UPDATE organize_confirmations SET status='expired',selected_index=NULL,queued_at=NULL,task_id='',result_json=?,error=?,"
        "review_status='cancelled',review_completed_at=?,completed_at=?,rollup_applied=0,updated_at=? WHERE id=?",
        (json.dumps({'resolution': 'source_relocated'}), '目录已移动，原确认已由重新整理接管',
         timestamp, timestamp, timestamp, confirmation_id),
    )


def complete_reorganized_confirmation_conn(
    conn: sqlite3.Connection, confirmation_id: int, *, expected_status: str, stats: dict, timestamp: str,
) -> None:
    """人工整理已覆盖同一组文件时，按完整审计结果把确认收口为已完成。"""
    conn.execute(
        "UPDATE organize_confirmations SET status='completed',result_json=?,error='',"
        "review_status=CASE WHEN review_status IN ('waiting','pending','running') "
        "THEN 'cancelled' ELSE review_status END,"
        "review_completed_at=CASE WHEN review_status IN ('waiting','pending','running') "
        "THEN ? ELSE review_completed_at END,"
        "completed_at=?,updated_at=?,rollup_applied=0 WHERE id=? AND status=?",
        (json.dumps(stats, ensure_ascii=False), timestamp, timestamp, timestamp,
         confirmation_id, expected_status),
    )


def fail_interrupted_running_confirmations_conn(
    conn: sqlite3.Connection, *, timestamp: str, tokens: list[str],
) -> None:
    """只收束缺少归档证据的中断确认。"""
    conn.execute(
        "UPDATE organize_confirmations SET status='failed',"
        "error=CASE WHEN COALESCE(error,'')='' "
        "THEN '上次进程在 Telegram 确认整理执行期间中断，请重新执行整理' "
        "ELSE error END,completed_at=COALESCE(completed_at,?),"
        "rollup_applied=0,updated_at=? WHERE status='running' AND token IN (SELECT value FROM json_each(?))",
        (timestamp, timestamp, json.dumps(tokens)),
    )


def summarize_reorganized_receipts(receipts: list[dict], *, missing: bool = False) -> dict:
    """跨来源、文件和确认组按同一规则合并已校验的纠正回执。"""
    strm = list(dict.fromkeys(
        label for item in receipts for label in item["strm"].split("；") if label
    ))
    if missing:
        strm.append("回执缺失")
    elif "完成" in strm and set(strm) <= {"完成", "未启用", "已跳过", "无变更", "退役清理完成"}:
        strm = ["完成"]
    refresh = list(dict.fromkeys(
        label for item in receipts for label in item.get("media_refresh", "").split(" / ") if label
    ))
    if missing:
        refresh.append("部分成员状态未知" if receipts else "状态未知")
    return {
        "strm": "；".join(strm), "media_refresh": " / ".join(refresh),
        "partial": missing or any(item.get("partial") for item in receipts),
        "error": "；".join(dict.fromkeys(item["error"] for item in receipts if item.get("error")))[:500],
    }


def project_reorganized_downstream(result: dict, entries: dict) -> None:
    """只汇总本组实际采用的日志操作，未关联的归档成员保持缺证据。"""
    operations = result["_correction_operations"]
    matched = {
        key: entries[key] for key, operation in operations.items()
        if operation and key in entries and entries[key]["operation_token"] == operation
    }
    result["_correction_receipts"] = matched
    result["_downstream_run_id"] = max((entry["run_id"] or 0 for entry in matched.values()), default=0)
    result["_downstream"] = summarize_reorganized_receipts(
        [entry["downstream"] for entry in matched.values()], missing=len(matched) < len(operations),
    )


def correction_strm_change_key(change: dict) -> str:
    """STRM 队列在同一来源内合并的是同种类、同文件 ID 的变化。"""
    return json.dumps([str(change.get("kind") or "video").lower(), change["file_id"]], ensure_ascii=False)


def correction_strm_receipt_scopes(
    changes: Iterable[dict], *, source_ids: set[str] | None = None,
) -> list[dict]:
    """只交接传入范围的变化，纠正的其余来源和文件各自结算。"""
    scopes: dict[tuple[str, int, str], dict] = {}
    for change in changes:
        marker = change.get(CORRECTION_STRM_KEY)
        source_id = change.get("source_id")
        if not isinstance(marker, dict) or not isinstance(source_id, str) or not source_id or not change.get("file_id"):
            continue
        if source_ids is not None and source_id not in source_ids:
            continue
        confirmation_id, log_id, token = (marker.get(key) for key in ("confirmation_id", "log_id", "operation_token"))
        if not isinstance(confirmation_id, str) or type(log_id) is not int or not isinstance(token, str):
            continue
        scope = scopes.setdefault((confirmation_id, log_id, token), {
            "confirmation_id": confirmation_id, "log_id": log_id, "operation_token": token,
            "strm_targets": {}, "expected_change_count": marker.get("change_count"),
        })
        if scope["expected_change_count"] != marker.get("change_count"):
            scope["expected_change_count"] = None
        members = scope["strm_targets"].setdefault(source_id, [])
        member = correction_strm_change_key(change)
        if member not in members:
            members.append(member)
    return list(scopes.values())


def _project_reorganized_strm_work(entry: dict) -> None:
    receipts: list[dict] = []
    run_id = 0
    for source in entry["strm_work"].values():
        for work in source["changes"].values():
            run_id = max(run_id, work["run_id"] or 0)
        if retirement := source.get("retirement"):
            receipts.append({"strm": {
                "pending": "来源退役，等待完整校准",
                "cleaned": "退役清理完成",
                "calibrated": "完成",
                "skipped": "已跳过",
            }[retirement], "media_refresh": "", "partial": False, "error": ""})
        else:
            receipts.extend(work["downstream"] for work in source["changes"].values())
    entry["run_id"] = run_id or None
    entry["downstream"] = summarize_reorganized_receipts(receipts)


def _freeze_reorganized_strm_work(entry: dict, targets: dict[str, list[str]]) -> None:
    entry["strm_work"] = {
        source_id: {"changes": {member: {
            "run_id": entry["run_id"], "downstream": entry["downstream"],
            "refresh_projection": bool(entry.get("refresh_projection")),
        } for member in members}}
        for source_id, members in targets.items()
    }


def _recover_legacy_reorganized_strm_work(
    conn: sqlite3.Connection, entry: dict, scope: dict,
) -> bool:
    """历史总数仅在原队列仍有对应成员证据时可恢复为逐项工作。"""
    from app.repositories.strm import _load_changes

    expected = scope.get("expected_change_count")
    if type(expected) is not int or expected < 1:
        return False
    targets = {source: list(members) for source, members in scope["strm_targets"].items()}
    if sum(map(len, targets.values())) < expected:
        token = json.dumps(scope["operation_token"], ensure_ascii=False)
        rows = conn.execute(
            "SELECT pending_changes_json,inflight_changes_json FROM strm_change_queue "
            "WHERE provider='guangya' AND state IN ('queued','running','dirty','failed') "
            "AND (instr(pending_changes_json,?) OR instr(inflight_changes_json,?))",
            (token, token),
        )
        for candidate in correction_strm_receipt_scopes(change for row in rows for value in row for change in _load_changes(value)):
            if all(candidate[key] == scope[key] for key in ("confirmation_id", "log_id", "operation_token", "expected_change_count")):
                for source, members in candidate["strm_targets"].items():
                    targets[source] = list(dict.fromkeys([*targets.get(source, ()), *members]))
    if sum(map(len, targets.values())) != expected:
        return False
    _freeze_reorganized_strm_work(entry, targets)
    return True


def _save_reorganized_downstream(conn: sqlite3.Connection, row: sqlite3.Row, result: dict, *, notify: bool) -> None:
    completed = row["status"] == "completed"
    previous = result.get("_downstream")
    if completed:
        project_reorganized_downstream(result, result["_correction_receipts"])
    timestamp = db.now()
    # 编辑通知时可能刚好收到下一次刷新回执。仅可见结果变化才重新汇总，旧快照不能认领新结果。
    changed = completed and notify and bool(row["organize_task_id"]) and previous != result["_downstream"]
    conn.execute("UPDATE organize_confirmations SET result_json=?,updated_at=?,"
                 "rollup_applied=CASE WHEN ? THEN 0 ELSE rollup_applied END WHERE id=?",
                 (json.dumps(result, ensure_ascii=False), timestamp, changed, row["id"]))
    if completed and notify and row["chat_id"]:
        from app.modules.organize_confirmations import enqueue_reorganized_confirmation_delivery

        current = conn.execute("SELECT * FROM organize_confirmations WHERE id=?", (row["id"],)).fetchone()
        enqueue_reorganized_confirmation_delivery(conn, current, timestamp=timestamp)


def register_reorganized_downstream(
    confirmation_id: str, log_id: int, operation_token: str, downstream: dict, *, notify: bool,
    strm_changes: list[dict] | None = None,
) -> bool:
    """以本次纠正冻结的确认身份建立回执槽；最终文件归属仍由原收口事务验证。"""
    from app.repositories.download_staging_reconcile import _object

    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT c.* FROM organize_confirmations c JOIN organize_log l ON l.id=? "
            "JOIN organize_operation_steps s ON s.log_id=l.id AND s.operation_token=l.operation_token "
            "AND s.step_index=1 AND s.action='move_rename' AND s.status='success' "
            "WHERE c.token=? AND l.operation_token=? AND l.status='success' AND l.operation_type='reorganize' "
            "AND c.token=CASE WHEN json_valid(s.state_before_json) "
            "THEN json_extract(s.state_before_json,'$.correction_confirmation_id') END "
            "AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
            "WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id)",
            (log_id, confirmation_id, operation_token),
        ).fetchone()
        if row is None:
            return False
        result = _object(row["result_json"])
        key = str(log_id)
        if row["status"] in {"running", "queued"} or (
            row["status"] == "completed" and result.get("_correction_operations", {}).get(key) != operation_token
        ):
            return False
        entries = result.setdefault("_correction_receipts", {})
        if entries.get(key, {}).get("operation_token") != operation_token:
            entry = {"operation_token": operation_token, "run_id": None,
                     "notify": notify, "downstream": downstream}
            if strm_changes:
                targets: dict[str, list[str]] = {}
                for change in strm_changes:
                    targets.setdefault(change["source_id"], []).append(correction_strm_change_key(change))
                _freeze_reorganized_strm_work(entry, targets)
            entries[key] = entry
            _save_reorganized_downstream(conn, row, result, notify=notify)
        return True


def _advance_reorganized_receipt(entry: dict, downstream: dict, run_id: int | None, refresh_projection: bool) -> bool:
    previous_run = entry["run_id"]
    if (previous_run is not None and (run_id is None or run_id < previous_run)
            or (run_id == previous_run and entry.get("refresh_projection") and not refresh_projection)):
        return False
    if (previous_run, entry["downstream"], bool(entry.get("refresh_projection"))) == (run_id, downstream, refresh_projection):
        return False
    entry.update(run_id=run_id, downstream=downstream, refresh_projection=refresh_projection)
    return True


def _current_correction_receipt(conn: sqlite3.Connection, confirmation_id: str, log_id: int,
                                operation_token: str) -> tuple[sqlite3.Row, dict, dict] | None:
    from app.repositories.download_staging_reconcile import _object

    row = conn.execute(
        "SELECT c.* FROM organize_confirmations c JOIN organize_log l "
        "ON l.id=? AND l.operation_token=? AND l.status='success' AND l.operation_type='reorganize' "
        "WHERE c.token=? AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
        "WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id) "
        "AND NOT EXISTS (SELECT 1 FROM organize_log newer "
        "WHERE newer.source=l.source AND newer.file_id=l.file_id AND newer.id>l.id)",
        (log_id, operation_token, confirmation_id),
    ).fetchone()
    if row is not None:
        result = _object(row["result_json"])
        entry = result.get("_correction_receipts", {}).get(str(log_id))
        if entry and entry["operation_token"] == operation_token:
            return row, result, entry
    return None


def update_reorganized_downstream(
    confirmation_id: str, log_id: int, operation_token: str, downstream: dict,
    *, run_id: int | None = None, refresh_projection: bool = False,
    strm_targets: dict[str, list[str]] | None = None, expected_change_count: int | None = None,
) -> None:
    """同一纠正中逐次推进，旧纠正与旧运行的迟到回执均失效。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _current_correction_receipt(conn, confirmation_id, log_id, operation_token)
        if current is None:
            return
        row, result, entry = current
        restored = False
        if strm_targets is not None and not entry.get("strm_work"):
            restored = _recover_legacy_reorganized_strm_work(conn, entry, {
                "confirmation_id": confirmation_id, "log_id": log_id, "operation_token": operation_token,
                "strm_targets": strm_targets, "expected_change_count": expected_change_count,
            })
        if work := entry.get("strm_work"):
            changed = restored
            for source_id, source in work.items():
                if source.get("retirement"):
                    continue
                selected = strm_targets.get(source_id, ()) if strm_targets is not None else source["changes"]
                for change_id in selected:
                    if member := source["changes"].get(change_id):
                        changed |= _advance_reorganized_receipt(member, downstream, run_id, refresh_projection)
            if changed:
                _project_reorganized_strm_work(entry)
        else:
            # 旧载荷只有总数。完整作用域仍可结算，缺失成员按证据不足保存。
            if strm_targets is not None and expected_change_count != sum(map(len, strm_targets.values())):
                if entry["run_id"] is not None:
                    return
                downstream = {"strm": "回执缺失", "media_refresh": "状态未知", "partial": True,
                              "error": "旧纠正缺少完整的 STRM 变化归属，请查看运行记录"}
                run_id = None
            changed = _advance_reorganized_receipt(entry, downstream, run_id, refresh_projection)
        if changed:
            _save_reorganized_downstream(conn, row, result, notify=entry["notify"])


def mark_reorganized_strm_retirements(
    conn: sqlite3.Connection, scopes: Iterable[dict], pending_sources: set[str],
) -> None:
    """只撤销退役队列里带原操作凭据的变化，已结算的历史不参加。"""
    for scope in scopes:
        current = _current_correction_receipt(conn, scope["confirmation_id"], scope["log_id"], scope["operation_token"])
        if current is None:
            continue
        row, result, entry = current
        changed = not entry.get("strm_work") and _recover_legacy_reorganized_strm_work(conn, entry, scope)
        for source_id, members in scope["strm_targets"].items():
            source = entry.get("strm_work", {}).get(source_id)
            if not source or source.get("retirement") or not any(member in source["changes"] for member in members):
                continue
            source["retirement"] = "pending" if source_id in pending_sources else "skipped"
            changed = True
        if changed:
            _project_reorganized_strm_work(entry)
            _save_reorganized_downstream(conn, row, result, notify=entry["notify"])


def complete_reorganized_strm_retirements(
    conn: sqlite3.Connection, source_ids: Iterable[str], *, reactivated: bool = False,
) -> None:
    """沿当前纠正令牌推进退役来源，和来源队列或清理记录在同一事务提交。"""
    from app.repositories.download_staging_reconcile import _object

    rows = conn.execute(
        "SELECT c.*, receipt.key AS correction_log_id, work.key AS strm_source_id "
        "FROM organize_confirmations c "
        "JOIN json_each(CASE WHEN json_valid(c.result_json) THEN c.result_json ELSE '{}' END, "
        "'$._correction_receipts') AS receipt "
        "JOIN json_each(CASE WHEN receipt.type='object' THEN receipt.value ELSE '{}' END, '$.strm_work') AS work "
        "ON work.key IN (SELECT value FROM json_each(?)) "
        "JOIN organize_log l ON l.id=CAST(receipt.key AS INTEGER) "
        "AND l.operation_token=json_extract(CASE WHEN receipt.type='object' THEN receipt.value ELSE '{}' END, '$.operation_token') "
        "AND l.operation_type='reorganize' AND l.status='success' "
        "WHERE c.status NOT IN ('running','queued') "
        "AND instr(c.result_json, '\"retirement\"')>0 "
        "AND json_extract(CASE WHEN work.type='object' THEN work.value ELSE '{}' END, '$.retirement')='pending' "
        "AND NOT EXISTS (SELECT 1 FROM organize_confirmations newer "
        "WHERE newer.fingerprint=c.fingerprint AND newer.id>c.id) "
        "AND NOT EXISTS (SELECT 1 FROM organize_log newer "
        "WHERE newer.source=l.source AND newer.file_id=l.file_id AND newer.id>l.id)",
        (json.dumps(list(source_ids)),),
    ).fetchall()
    updates: dict[int, tuple[sqlite3.Row, dict]] = {}
    notified: set[int] = set()
    for row in rows:
        if row["id"] not in updates:
            updates[row["id"]] = (row, _object(row["result_json"]))
        entry = updates[row["id"]][1]["_correction_receipts"][row["correction_log_id"]]
        source = entry["strm_work"][row["strm_source_id"]]
        source["retirement"] = "calibrated" if reactivated else "cleaned"
        _project_reorganized_strm_work(entry)
        if entry["notify"]:
            notified.add(row["id"])
    for row, result in updates.values():
        _save_reorganized_downstream(conn, row, result, notify=row["id"] in notified)


def set_confirmation_downstream(
    token: str, downstream: dict, *, strm_run_id: int | None = None,
) -> bool:
    """原子保存回执并拒绝较旧STRM run；无run的旧调用保持原行为。"""
    stored = "CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END"
    result = f"json_set({stored},'$._downstream',json(?))"
    values: list = [json.dumps(downstream, ensure_ascii=False)]
    guard = ""
    if strm_run_id is not None:
        result = f"json_set({result},'$._downstream_run_id',?)"
        values.append(strm_run_id)
        guard = f" AND COALESCE(CAST(json_extract({stored},'$._downstream_run_id') AS INTEGER),0)<=?"
    values.extend((db.now(), token))
    if strm_run_id is not None:
        values.append(strm_run_id)
    with db.get_conn() as conn:
        cursor = conn.execute(
            f"UPDATE organize_confirmations SET result_json={result},updated_at=? WHERE token=?{guard}",
            values,
        )
        return cursor.rowcount > 0


def set_confirmation_strm_handoff(
    token: str, handoff: dict, downstream: dict, *, warnings: list | None = None,
) -> None:
    """只补交接字段，不覆盖已异步到达的 STRM/刷新终态或整理执行事实。"""
    result = (
        "json_remove(json_insert(json_set(CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END,"
        "'$.strm',json(?)),'$._downstream',json(?)),'$._archive_settlement_pending')"
    )
    values: list = [json.dumps(handoff, ensure_ascii=False), json.dumps(downstream, ensure_ascii=False)]
    if warnings is not None:
        result = f"json_set({result},'$.warnings',json(?))"
        values.append(json.dumps(warnings, ensure_ascii=False))
    with db.get_conn() as conn:
        conn.execute(
            f"UPDATE organize_confirmations SET result_json={result},updated_at=? WHERE token=? AND status='completed'",
            (*values, db.now(), token),
        )
