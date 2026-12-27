"""下载日志与统一下载请求的数据访问。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
import uuid
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, TypedDict

from app.logger import get_logger, redact_sensitive_text
from app.modules.local_media_models import LOCAL_TASK_STATUSES, QBTrackingIdentities
from app import database as db
from app.repositories import local_media as local_media_repo

logger = get_logger(__name__)

_PLACEHOLDER_TITLES = ("", "磁力任务", "链接任务", "ED2K 任务", "未命名任务", "未命名下载请求", "离线下载", "torrent", "resource")

DOWNLOAD_TARGETS = frozenset({"qb", "guangya", "both"})
_DOWNLOAD_BACKEND_STATUS_FIELDS = {"qb": "qb_status", "guangya": "gy_status"}
_ACCEPTED_DOWNLOAD_BACKEND_STATES = {"submitted", "downloading", "completed"}
_RETRY_CHAIN_BLOCKING_STATES = _ACCEPTED_DOWNLOAD_BACKEND_STATES | {
    "submitting", "outcome_unknown", "manual_review",
}
DOWNLOAD_RETRY_CHAIN_BLOCKED_REASON = "同一重试链已有该目标的下载或待核对记录，请查看后续请求"
ACTIVE_MEDIA_ADMISSIONS_SQL = "('claimed','dispatching','submitted','downloading','processing')"
_UNSETTLED_DOWNLOAD_BACKEND_SQL = "('submitting','submitted','downloading','outcome_unknown','manual_review')"
RSS_UNCERTAIN_CODES = ("qb_outcome_unknown", "guangya_outcome_unknown", "submission_outcome_unknown")
RSS_UNCERTAIN_SQL = "(" + ",".join(f"'{code}'" for code in RSS_UNCERTAIN_CODES) + ")"
RSS_QB_SAVE_PATH_UNKNOWN = "无法确认原 RSS 下载的 qBittorrent 保存目录，请核对原目录后手动提交"


def download_target_backends(target: str) -> tuple[str, ...]:
    if target == "both":
        return ("qb", "guangya")
    return (target,) if target in DOWNLOAD_TARGETS else ()


def download_selection_payload(raw: str) -> dict[str, dict]:
    """选集使用同一持久字段，旧记录直接保存光鸭参数。"""
    if not raw:
        return {}
    payload = json.loads(raw)
    if isinstance(payload, dict):
        if payload.keys() == {"file_indexes", "manifest_digest"}:
            return {"guangya": payload}
        if payload.keys() in ({"qb"}, {"qb", "guangya"}) and all(
            isinstance(selection, dict) for selection in payload.values()
        ):
            return payload
    raise ValueError("下载选集无法读取")


def download_selection_targets(row) -> frozenset[str]:
    raw = db.row_value(row, "gy_offline_selection", "") or ""
    if not raw:
        return frozenset(_DOWNLOAD_BACKEND_STATUS_FIELDS)
    try:
        targets = frozenset(download_selection_payload(raw))
    except (TypeError, ValueError):
        return frozenset()
    # 单目标重试的后继记录只认领本次选择的目标，另一端仍由原请求负责。
    existing = download_target_backends(db.row_value(row, "targets", "") or "")
    return targets.intersection(existing) if existing else targets


def local_task_qb_selection(task_id: int) -> dict | None:
    """只读已关联下载单的原选集，不加载种子正文。多个请求的授权范围必须一致。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT gy_offline_selection FROM download_requests WHERE local_import_target=?",
            (f"local-media-task:{task_id}",),
        ).fetchall()
    selections = [download_selection_payload(row[0])["qb"] if row[0] else None for row in rows]
    if any(item != selections[0] for item in selections):
        raise ValueError("同一 qB 任务关联的下载选集不一致")
    return selections[0] if selections else None


def guangya_batch_retry_block_reason(row) -> str:
    if db.row_value(row, "gy_status") == "manual_review" and int(db.row_value(row, "gy_batch_count", 0) or 0) > 1:
        return "光鸭批次有部分结果待核对，重新提交整批可能重复下载，请先核对云端任务和文件"
    return ""


def _download_retry_chain_conn(
    conn: sqlite3.Connection, request_id: int, target: str,
) -> list[sqlite3.Row]:
    """从同目标祖先到链根，再读取该目标在链中的所有尝试。"""
    field = _DOWNLOAD_BACKEND_STATUS_FIELDS[target]
    edge = "child.id>parent.id AND child.retry_targets IN (:target,'both')"
    return conn.execute(
        f"""
        WITH RECURSIVE ancestors(id) AS (
            VALUES(:request_id)
            UNION ALL
            SELECT parent.id FROM ancestors
            JOIN download_requests child ON child.id=ancestors.id
            JOIN download_requests parent ON parent.id=CAST(substr(child.message_id,10) AS INTEGER)
                AND child.message_id='resubmit:' || parent.id AND {edge}
        ), chain(id) AS (
            SELECT MIN(id) FROM ancestors
            UNION ALL
            SELECT child.id FROM chain
            JOIN download_requests parent ON parent.id=chain.id
            JOIN download_requests child ON child.message_id='resubmit:' || parent.id AND {edge}
        )
        SELECT r.id,r.{field} AS target_status FROM chain JOIN download_requests r ON r.id=chain.id
        """,
        {"request_id": request_id, "target": target},
    ).fetchall()


def _retry_blockers_conn(
    conn: sqlite3.Connection, request_id: int, targets: Iterable[str],
) -> dict[str, int | None]:
    """仅返回受阻目标。只有唯一、明确在途的后续请求可以作为重复提交回执。"""
    blockers: dict[str, int | None] = {}
    for target in targets:
        rows = [row for row in _download_retry_chain_conn(conn, request_id, target)
                if row["id"] != request_id and row["target_status"] in _RETRY_CHAIN_BLOCKING_STATES]
        if rows:
            active = (len(rows) == 1 and rows[0]["id"] > request_id
                      and rows[0]["target_status"] in {"submitting", "submitted", "downloading"})
            blockers[target] = rows[0]["id"] if active else None
    return blockers


def download_retry_chain_blockers(request_id: int, targets: Iterable[str]) -> dict[str, int | None]:
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        return _retry_blockers_conn(conn, request_id, targets)


def active_retry_id(blockers: Mapping[str, int | None], target: str) -> int | None:
    """双端重试必须由同一个在途请求完整覆盖。"""
    if target == "both":
        return blockers.get("qb") if blockers.get("qb") == blockers.get("guangya") else None
    return blockers.get(target)


def usable_download_title(value: object) -> bool:
    text = str(value or "").strip()
    return bool(text and text not in _PLACEHOLDER_TITLES
                and not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", text)
                and not text.lower().startswith(("magnet:", "http://", "https://")))


def download_display_title(row) -> str:
    """请求的展示投影；业务代码仍读取原始title，不受后端补名影响。"""
    return str((row["display_title"] if "display_title" in row.keys() else "")
               or (row["title"] if "title" in row.keys() else "") or "未命名任务")


def _enrich_display_title_conn(conn, request_id: int, title: str) -> None:
    if not usable_download_title(title):
        return
    current = conn.execute("SELECT title,display_title,status FROM download_requests WHERE id=?", (request_id,)).fetchone()
    if (current is None or current["status"] in {"cancelled", "resubmitted"}
            or usable_download_title(download_display_title(current))):
        return
    conn.execute("UPDATE download_requests SET display_title=? WHERE id=?", (title.strip(), request_id))
    missing_titles = (*_PLACEHOLDER_TITLES, download_display_title(current))
    placeholders = ",".join("?" for _ in missing_titles)
    conn.execute(f"UPDATE download_log SET title=? WHERE request_id=? AND TRIM(COALESCE(title,'')) IN ({placeholders})",
                 (title.strip(), request_id, *missing_titles))


def enrich_download_display_title(request_id: int, title: str) -> None:
    """已按资源身份命中旧请求时只补展示信息，不认领、重试或重新提交。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _enrich_display_title_conn(conn, request_id, title)


class DownloadAdmissionBindingError(RuntimeError):
    """媒体订阅下载准入无法在外部提交前绑定到持久化请求。"""


class DownloadRequestRetryFenceError(RuntimeError):
    """重试源或媒体准入已变化，禁止创建 successor 并提交后端。"""


class DownloadSubmissionLog(TypedDict):
    source: str
    title: str
    path: str
    rss_item_id: int | None
    status: str
    backend_task_id: str
    error: str


@contextmanager
def _submission_log_savepoint(conn: sqlite3.Connection, request_id: int, source: str) -> Generator[None, None, None]:
    """日志和回执一起可见。日志行单独失败时仍保留已知提交结果。"""
    conn.execute("SAVEPOINT submission_log")
    try:
        yield
    except sqlite3.Error as exc:
        if not conn.in_transaction:
            raise
        conn.execute("ROLLBACK TO submission_log")
        logger.warning("下载日志写入失败，保留提交结果 request=%s backend=%s type=%s",
                       request_id, source, type(exc).__name__)
    conn.execute("RELEASE submission_log")


def _insert_download_log(conn: sqlite3.Connection, source: str, title: str = "", path: str = "",
                         rss_item_id: int | None = None, status: str = "submitted",
                         request_id: int | None = None, backend_task_id: str = "",
                         progress: float = 0, error: str = "") -> int:
    if request_id and not usable_download_title(title):
        row = conn.execute("SELECT title,display_title FROM download_requests WHERE id=?", (request_id,)).fetchone()
        if row is not None and row["display_title"]:
            title = download_display_title(row)
    timestamp = db.now()
    cur = conn.execute(
        "INSERT INTO download_log(source,title,path,status,rss_item_id,request_id,"
        "backend_task_id,progress,error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (source, title, path, status, rss_item_id, request_id, backend_task_id,
         max(0.0, min(float(progress or 0), 1.0)), error, timestamp, timestamp),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def add_download_log(source: str, title: str = "", path: str = "",
                     rss_item_id: int | None = None, status: str = "submitted",
                     request_id: int | None = None, backend_task_id: str = "",
                     progress: float = 0, error: str = "") -> int:
    with db.get_conn() as conn:
        return _insert_download_log(conn, source, title, path, rss_item_id, status,
                                    request_id, backend_task_id, progress, error)


def _download_log_filters(source: str | None = None, status: str | None = None,
                          keyword: str = "") -> tuple[str, list]:
    sql = " WHERE 1=1"
    params: list = []
    if source:
        sql += " AND source=?"
        params.append(source)
    if status:
        sql += " AND status=?"
        params.append(status)
    if keyword:
        sql += " AND (title LIKE ? OR path LIKE ? OR backend_task_id LIKE ? OR error LIKE ?)"
        value = f"%{keyword}%"
        params.extend([value, value, value, value])
    return sql, params


def list_download_logs(source: str | None = None, status: str | None = None,
                       keyword: str = "", limit: int = 20,
                       offset: int = 0) -> list[sqlite3.Row]:
    filters, params = _download_log_filters(source, status, keyword)
    sql = "SELECT * FROM download_log" + filters + " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([max(1, limit), max(0, offset)])
    with db.get_conn() as conn:
        return conn.execute(sql, params).fetchall()


def count_download_logs(source: str | None = None, status: str | None = None,
                        keyword: str = "") -> int:
    filters, params = _download_log_filters(source, status, keyword)
    with db.get_conn() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM download_log" + filters, params
        ).fetchone()[0])


def download_organize_was_skipped(row: Mapping[str, Any] | sqlite3.Row) -> bool:
    """仅标记实际进入整理后跳过的请求，区别于仅下载模式。"""
    return row["organize_status"] == "skipped" and row["organize_started"] == 1


def download_log_page(source: str | None = None, status: str | None = None,
                      keyword: str = "", page: int = 1, page_size: int = 20) -> dict:
    """同一读事务内取得筛选结果、分页与清理上限。"""
    filters, params = _download_log_filters(source, status, keyword)
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        total, through_id = conn.execute(
            "SELECT COUNT(*),COALESCE(MAX(id),0) FROM download_log" + filters, params,
        ).fetchone()
        pages = (total + page_size - 1) // page_size
        effective_page = min(page, pages) if pages else 1
        rows = conn.execute(
            "SELECT * FROM download_log" + filters + " ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, page_size, (effective_page - 1) * page_size],
        ).fetchall()
        request_ids = list({row["request_id"] for row in rows if row["request_id"]})
        requests = {row["id"]: row for row in conn.execute(
            "SELECT id,status,qb_status,organize_started,organize_status,organize_error,"
            "strm_status,strm_error,local_import_status,local_import_error,local_import_target,"
            "gy_staging_cleanup_status,gy_staging_cleanup_error FROM download_requests "
            "WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(request_ids),),
        )} if request_ids else {}
        items = []
        for row in rows:
            request = requests.get(row["request_id"])
            notice = (request["organize_error"] if request is not None and row["source"] == "guangya"
                      and download_organize_was_skipped(request) else "")
            items.append({**dict(row),
                          **({"organize_notice": safe_download_text(notice, limit=200)} if notice else {}),
                          "local_import_status": str(request["local_import_status"] or "")
                          if request is not None and row["source"] == "qb" else "",
                          "postprocess_issues": _public_postprocess_issues(request)
                          if request is not None else [],
                          "retry_local_import": request is not None and can_retry_download_local_import(request)})
    return {"items": items, "page": effective_page, "page_size": page_size,
            "total": total, "pages": pages, "through_id": through_id}


def delete_filtered_download_logs(*, source: str, status: str, keyword: str,
                                  through_id: int) -> int:
    """只清理确认快照范围内匹配的日志，不操作请求、后端任务或文件。"""
    filters, params = _download_log_filters(source, status, keyword)
    with db.get_conn() as conn:
        return conn.execute(
            "DELETE FROM download_log" + filters + " AND id<=?", [*params, through_id],
        ).rowcount


def delete_download_logs(log_ids: list[int]) -> list[int]:
    """删除指定下载日志并返回实际删除的 ID；不操作下载请求、后端任务或文件。"""
    normalized = list(dict.fromkeys(
        value for value in log_ids if value > 0
    ))
    if not normalized:
        return []
    placeholders = ",".join("?" for _ in normalized)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = {
            int(row["id"]) for row in conn.execute(
                f"SELECT id FROM download_log WHERE id IN ({placeholders})",
                normalized,
            ).fetchall()
        }
        if existing:
            delete_ids = [value for value in normalized if value in existing]
            delete_placeholders = ",".join("?" for _ in delete_ids)
            conn.execute(
                f"DELETE FROM download_log WHERE id IN ({delete_placeholders})",
                delete_ids,
            )
    return [value for value in normalized if value in existing]


# 后处理异常保留在请求详情与历史，不作为重新下载的待处理依据。
POSTPROCESS_REVIEW_STATES = frozenset({"requires_manual", "partial", "stopped"})
_POSTPROCESS_ISSUE_STAGES = (
    ("local_import", "本地入库", ("failed", "requires_manual")),
    ("organize", "自动整理", POSTPROCESS_REVIEW_STATES | {"failed"}),
    ("strm", "STRM 同步", ("failed", "partial", "stopped")),
)


def download_postprocess_issues(row) -> list[dict[str, str]]:
    values = dict(row)
    issues = []
    for key, label, states in _POSTPROCESS_ISSUE_STAGES:
        status = str(values.get(f"{key}_status") or "")
        # -1 阻止 tracker 再次启动。仅下载模式的暂存收尾也会写入它。
        if key == "organize" and status != "skipped" and status not in states and int(values.get("organize_started") or 0) < 0:
            status = "failed"
        if status in states:
            issues.append({"key": key, "label": label, "status": status,
                           "error": str(values.get(f"{key}_error") or "")[:500]})
    return issues


def download_postprocess_failure(key: str, detail: str) -> str:
    """持久失败回执的稳定格式，生成与冷恢复匹配共用，不随 UI 标签变化。"""
    label = {"organize": "自动整理", "local_import": "本地入库", "strm": "STRM 联动"}[key]
    return f"下载后处理失败（{label}）：{detail or '请在下载记录中重试'}"[:500]


STAGING_AWAITING_CONFIRMATION = "下载目录仍有待确认或失败的整理事项，已保留"
STAGING_RETAINED_ON_SKIP = "本次已跳过整理，原目录已保留"


def download_staging_issue(row) -> dict[str, str] | None:
    keys = row.keys()
    cleanup_status = str(row["gy_staging_cleanup_status"] or "") if "gy_staging_cleanup_status" in keys else ""
    if cleanup_status not in {"retained", "failed"}:
        return None
    error = row["gy_staging_cleanup_error"] if "gy_staging_cleanup_error" in keys else ""
    if cleanup_status == "retained" and error == STAGING_RETAINED_ON_SKIP:
        return None
    return {"key": "staging_cleanup", "label": "暂存清理", "status": cleanup_status, "error": str(error or "")}


def _public_postprocess_issues(row) -> list[dict[str, str]]:
    """请求详情与下载日志共用的后处理摘要，不载入下载地址或种子内容。"""
    issues = download_postprocess_issues(row)
    if staging := download_staging_issue(row):
        issues.append(staging)
    return [{**item, "error": safe_download_text(item["error"], limit=500, fallback="需要处理，请查看原任务；无需重复下载")}
            for item in issues]


_DOWNLOAD_ATTENTION_STATUSES = ("failed", "manual_review", "outcome_unknown")
_DOWNLOAD_ATTENTION_FIELDS = (
    ("status", "request", "下载请求"),
    ("qb_status", "qb", "qB"),
    ("gy_status", "guangya", "光鸭"),
)
_DOWNLOAD_ATTENTION_STATUS_SQL = "(" + ",".join(map(repr, _DOWNLOAD_ATTENTION_STATUSES)) + ")"
_ATTENTION_NOTE_SQL = "CASE WHEN json_valid(attention_clear_note) THEN attention_clear_note ELSE '{}' END"
_DOWNLOAD_ATTENTION_WHERE = (
    "COALESCE(attention_cleared_at,'')='' AND (" + " OR ".join(
        f"(COALESCE({field},'') IN {_DOWNLOAD_ATTENTION_STATUS_SQL} AND NOT ("
        f"COALESCE(json_extract({_ATTENTION_NOTE_SQL}, '$.stages.{key}.acknowledged'),0)=1 AND "
        f"COALESCE(json_extract({_ATTENTION_NOTE_SQL}, '$.stages.{key}.status'),'')={field}))"
        + (f" AND COALESCE(qb_status,'') NOT IN {_DOWNLOAD_ATTENTION_STATUS_SQL}"
           f" AND COALESCE(gy_status,'') NOT IN {_DOWNLOAD_ATTENTION_STATUS_SQL}" if key == "request" else "")
        for field, key, _label in _DOWNLOAD_ATTENTION_FIELDS
    ) + ")"
)


def _attention_note(row: Mapping[str, Any]) -> dict:
    """既有审计列保存分目标告警；普通文案和历史整单确认仍可读取。"""
    try:
        note = json.loads(row.get("attention_clear_note") or "{}")
    except (TypeError, ValueError):
        return {"stages": {}}
    if isinstance(note, dict) and isinstance(note.get("stages"), dict):
        return note
    return {"stages": {}}


def _uses_target_attention(row: Mapping[str, Any]) -> bool:
    return row.get("targets") == "both" or bool(row.get("qb_status") and row.get("gy_status"))


def _raw_attention_stages(values: Mapping[str, Any]) -> list[dict[str, str]]:
    request_error = str(values.get("error") or "")
    stages = []
    for field, key, label in _DOWNLOAD_ATTENTION_FIELDS:
        status = str(values.get(field) or "")
        if status not in _DOWNLOAD_ATTENTION_STATUSES:
            continue
        error = request_error
        if key != "request":
            prefix = f"{key}:"
            for part in request_error.split(";"):
                value = part.strip()
                if value.lower().startswith(prefix):
                    error = value[len(prefix):].strip()
                    break
        stages.append({"key": key, "label": label, "status": status, "error": error[:500]})
    # 总状态通常汇总具体后端的异常，不重复展示同一错误。
    return [stage for stage in stages if stage["key"] != "request"] if len(stages) > 1 else stages


def _acknowledged_attention_keys(values: Mapping[str, Any], stages: list[dict[str, str]]) -> set[str]:
    if values.get("attention_cleared_at"):
        return {stage["key"] for stage in stages}
    notes = _attention_note(values)["stages"]
    return {stage["key"] for stage in stages
            if (entry := notes.get(stage["key"], {})).get("acknowledged")
            and entry.get("status") == stage["status"]}


def download_request_attention_stages(row) -> list[dict[str, str]]:
    """待处理列表、计数和重新提交只看尚未确认的下载故障。"""
    values = dict(row)
    stages = _raw_attention_stages(values)
    cleared = _acknowledged_attention_keys(values, stages)
    return [stage for stage in stages if stage["key"] not in cleared]


def download_acknowledged_targets(row) -> set[str]:
    values = dict(row)
    return _acknowledged_attention_keys(values, _raw_attention_stages(values)) & _DOWNLOAD_BACKEND_STATUS_FIELDS.keys()


def _attention_revision(values: Mapping[str, Any], stage: Mapping[str, str], notes: dict) -> str:
    key = stage["key"]
    identity_fields = {"qb": ("qb_submitting_at", "qb_task_id"),
                       "guangya": ("gy_submitting_at", "gy_task_id", "gy_task_ids")}
    identity = [values["id"], key, stage["status"], notes.get(key, {}).get("revision"),
                *(values.get(field) for field in identity_fields.get(key, ()))]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def download_attention_revisions(row) -> list[str]:
    values = dict(row)
    notes = _attention_note(values)["stages"]
    return [_attention_revision(values, stage, notes) for stage in download_request_attention_stages(values)]


def _attention_update_note(previous: sqlite3.Row, fields: dict) -> str | None:
    values = dict(previous)
    if values["attention_cleared_at"] or not _uses_target_attention({**values, **fields}):
        return None
    stages = {key: fields[field] for field, key, _label in _DOWNLOAD_ATTENTION_FIELDS
              if field in fields and fields[field] != values[field] and fields[field] in _DOWNLOAD_ATTENTION_STATUSES}
    if not stages:
        return None
    note = _attention_note(values)
    for key, status in stages.items():
        note["stages"][key] = {"status": status, "revision": uuid.uuid4().hex}
    return json.dumps(note, ensure_ascii=False)


def download_request_review_stages(row, *, target: str = "") -> list[dict[str, str]]:
    """目标受理未核实是交付事实，移出告警不会改变它。"""
    values = dict(row)
    review = [stage for stage in _raw_attention_stages(values)
              if stage["status"] in {"manual_review", "outcome_unknown"}]
    if target in {"qb", "guangya"}:
        selected = [stage for stage in review if stage["key"] == target]
        field = "qb_status" if target == "qb" else "gy_status"
        if selected or values.get(field) or any(stage["key"] != "request" for stage in review):
            return selected
    if not review and values.get("status") == "manual_review":
        return _raw_attention_stages({"status": "manual_review", "error": values.get("error")})
    return review


def download_target_unsettled_sql(target: str) -> str:
    """下载及后处理未结束的选定目标。调用方使用 r 库行。"""
    return (
        f"CASE {target} WHEN 'qb' THEN "
        f"r.qb_status IN {_UNSETTLED_DOWNLOAD_BACKEND_SQL} OR "
        "(r.qb_status='completed' AND r.local_import_status IN ('pending','queued','running')) "
        "WHEN 'guangya' THEN "
        f"r.gy_status IN {_UNSETTLED_DOWNLOAD_BACKEND_SQL} OR "
        "(r.gy_status='completed' AND (r.organize_status IN ('settling','queued','starting','running') "
        "OR (r.organize_status='' AND r.organize_started=0) "
        "OR r.strm_status IN ('pending','queued','running'))) ELSE 0 END"
    )


def list_media_download_owners(
    media_keys: Iterable[str], target: str, *, source: str, connection: sqlite3.Connection | None = None,
) -> list[sqlite3.Row]:
    """共享读取同季集、同后端的实际请求与已落盘的提交意图。

    领取方传入现有 SQLite 写事务，确保核对和记录归属按同一 writer 顺序完成。
    """
    keys = tuple(dict.fromkeys(key for key in media_keys if key))
    if not keys or target not in DOWNLOAD_TARGETS:
        return []
    if connection is None:
        with db.get_conn() as conn:
            return list_media_download_owners(keys, target, source=source, connection=conn)
    key_scope = " IN (SELECT value FROM json_each(:keys))"
    request_columns = "r.id AS request_id,r.status,r.qb_status,r.gy_status,r.error,r.attention_cleared_at"
    backend_status = "(CASE b.target WHEN 'qb' THEN r.qb_status ELSE r.gy_status END)"
    backend_active = (
        f"({backend_status} IN {_UNSETTLED_DOWNLOAD_BACKEND_SQL} OR {backend_status}='completed' "
        "OR (r.status='manual_review' AND COALESCE(" + backend_status + ",'')=''))"
    )
    if source == "rss":
        query = (
            f"SELECT m.media_key,b.target,{request_columns} "
            "FROM rss_entry_media m JOIN rss_entries e ON e.id=m.rss_entry_id "
            "JOIN backends b ON b.target=e.download_backend "
            "LEFT JOIN download_requests r ON r.id=e.download_request_id "
            "WHERE m.media_key" + key_scope + " AND e.download_request_key!='' "
            "AND e.status IN ('submitting','downloaded','failed') AND COALESCE(r.status,'') NOT IN ('cancelled','failed') "
            "AND NOT (b.target='guangya' AND COALESCE(r.gy_status,'')='completed' "
            "AND COALESCE(r.organize_status,'')='failed') "
            "AND (" + backend_active + " OR ((r.id IS NULL OR r.status='pending') AND (e.status='submitting' "
            f"OR e.failure_code IN {RSS_UNCERTAIN_SQL})))"
        )
    elif source == "subscription":
        query = (
            f"SELECT a.media_key,b.target,{request_columns} "
            "FROM media_download_admissions a "
            "CROSS JOIN backends b LEFT JOIN download_requests r ON r.id=a.request_id "
            "WHERE a.media_key" + key_scope + f" AND a.status IN {ACTIVE_MEDIA_ADMISSIONS_SQL} "
            "AND a.target_scope IN ('','both',b.target) "
            "AND COALESCE(r.status,'') NOT IN ('cancelled','failed') "
            "AND ((" + backend_active + " AND (r.targets IN (b.target,'both') OR " + backend_status + "!='')) "
            "OR (r.id IS NULL OR r.status='pending'))"
        )
    else:
        raise ValueError("未知媒体下载来源")
    return connection.execute(
        "WITH backends(target) AS (SELECT 'qb' WHERE :target IN ('qb','both') "
        "UNION ALL SELECT 'guangya' WHERE :target IN ('guangya','both')) " + query,
        {"keys": json.dumps(keys), "target": target},
    ).fetchall()


_DOWNLOAD_REQUEST_SCOPE_NOTE = (
    "仅查询当前 MediaFlux 实例本地 SQLite 的 download_requests 记录（按所选范围及条数限制）；"
    "不查询光鸭，也不代表光鸭实时全账户离线任务队列。"
)
_SENSITIVE_TITLE_PATTERN = re.compile(
    r"(?:magnet:\?|ed2k://|https?://|ftp://|(?:pass(?:word|key)?|secret|token|api[_-]?key|auth(?:orization|key)?|cookie|session|uid)\s*[=:]|authorization\s*:\s*bearer\b)",
    re.IGNORECASE,
)


def safe_download_text(value: Any, *, limit: int = 180, fallback: str = "下载任务") -> str:
    redacted = redact_sensitive_text(value).strip()
    title = unicodedata.normalize("NFKC", redacted)
    if (
        not title
        or _SENSITIVE_TITLE_PATTERN.search(title)
        or title.startswith(("/", "\\"))
        or re.search(r"(?:^|\s)[A-Za-z]:[\\/]", title)
        or re.search(r"(?:^|\s)/(?:[^/\s]+/)+", title)
    ):
        return fallback
    title = "".join(
        " " if unicodedata.category(char).startswith("C") else char for char in redacted
    )
    title = " ".join(title.split())
    if len(title) > limit:
        title = title[: limit - 1].rstrip() + "…"
    return title or fallback


def _safe_request_status(value: Any) -> str:
    status = str(value or "").strip().lower()
    return (
        status
        if status
        in {
            "pending",
            "submitting",
            "submitted",
            "accepted",
            "queued",
            "settling",
            "starting",
            "running",
            "downloading",
            "completed",
            "success",
            "failed",
            "manual_review",
            "skipped",
            "cancelled",
            "resubmitted",
            "outcome_unknown",
            "not_started",
        } | LOCAL_TASK_STATUSES | POSTPROCESS_REVIEW_STATES
        else "unknown"
    )


def _safe_targets(value: Any) -> list[str]:
    raw = str(value or "").strip().lower()
    if raw == "both":
        return ["qb", "guangya"]
    normalized = re.sub(r"[+|/、，\s]+", ",", raw)
    return list(
        dict.fromkeys(
            item
            for item in (part.strip() for part in normalized.split(","))
            if item in {"qb", "guangya"}
        )
    )


_PUBLIC_TARGET_REVIEW_STATES = frozenset({
    "manual_review",
    "requires_manual",
    "outcome_unknown",
})


def download_request_public_summary(row: Any) -> dict[str, Any]:
    """投影单条下载请求；统一供列表与资源接入状态查询复用。"""
    from app.modules.download_dispatcher import public_download_error

    targets = _safe_targets(row["targets"])
    stage_statuses = {
        "qb": _safe_request_status(row["qb_status"]),
        "guangya": _safe_request_status(row["gy_status"]),
    }
    if not targets:
        targets = [target for target, status in stage_statuses.items() if status != "unknown"]
    root_status = _safe_request_status(row["status"])
    failed = [target for target in targets if stage_statuses[target] == "failed"]
    review_required = (
        root_status in _PUBLIC_TARGET_REVIEW_STATES
        or any(stage_statuses[target] in _PUBLIC_TARGET_REVIEW_STATES for target in targets)
    )
    has_failure_evidence = bool(
        failed or review_required or root_status in {"failed", "partial"}
    )
    error = ""
    if has_failure_evidence:
        succeeded = [
            target for target in targets
            if stage_statuses[target] in {"submitted", "downloading", "completed"}
        ]
        raw_error = row["error"] if "error" in row.keys() else ""
        error = public_download_error(
            succeeded=succeeded,
            failed=failed,
            review_required=review_required,
            error=raw_error,
        )
    postprocess = _public_postprocess_issues(row)
    error = "；".join(filter(None, (error, *(f"{item['label']}：{item['error']}" for item in postprocess))))
    return {
        "request_number": int(row["id"]),
        "title": safe_download_text(download_display_title(row)),
        "kind": str(row["kind"] or "unknown")[:24],
        "targets": targets,
        "status": root_status,
        "qb_status": stage_statuses["qb"],
        "guangya_status": stage_statuses["guangya"],
        "organize_status": _safe_request_status(row["organize_status"]),
        "local_import_status": _safe_request_status(row["local_import_status"] if "local_import_status" in row.keys() else ""),
        "strm_status": _safe_request_status(row["strm_status"]),
        "postprocess_issues": postprocess,
        "created_at": str(row["created_at"] or "")[:32] if "created_at" in row.keys() else "",
        "updated_at": str(row["updated_at"] or "")[:32],
        "error": error,
    }


def list_download_request_summaries(
    scope: str = "active", limit: int = 12, offset: int = 0,
) -> dict[str, Any]:
    """分页读取 MF 本地请求；active/attention 与 tracker/待处理列表共用筛选条件。"""
    if not isinstance(scope, str) or scope.strip().lower() not in {"active", "attention", "recent"}:
        raise ValueError("scope 仅支持 active、attention 或 recent")
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError("limit 必须是 1 到 30 的整数")
    if type(offset) is not int or offset < 0:
        raise ValueError("offset 必须是非负整数")
    scope = scope.strip().lower()
    predicate, order = {
        "active": (_active_download_request_predicate(), "id ASC"),
        "attention": (_DOWNLOAD_ATTENTION_WHERE, "COALESCE(updated_at,created_at) DESC,id DESC"),
        "recent": ("1", "id DESC"),
    }[scope]
    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM download_requests WHERE {predicate} ORDER BY {order} LIMIT ? OFFSET ?",
            (limit + 1, offset),
        ).fetchall()
    items = [download_request_public_summary(row) for row in rows[:limit]]
    has_more = len(rows) > limit
    return {"scope": scope, "count": len(items), "items": items, "has_more": has_more,
            "next_offset": offset + len(items) if has_more else None,
            "scope_note": _DOWNLOAD_REQUEST_SCOPE_NOTE}


def _normalized_request_keys(
    request_key: str, alternate_request_keys: Iterable[str] | None,
) -> tuple[str, ...]:
    values = [(request_key or "").strip()]
    values.extend((value or "").strip() for value in (alternate_request_keys or ()))
    normalized = tuple(dict.fromkeys(value for value in values if value))
    if not normalized:
        raise ValueError("下载请求 key 不能为空")
    # 当前调用方只提供同一内容的协议身份；上限避免未来误把不受控集合传入 SQL。
    return normalized[:16]


def _preferred_request_row(rows, primary_key: str):
    return min(
        rows,
        key=lambda row: (
            0 if str(row["request_key"] or "") == primary_key else 1,
            -int(row["id"]),
        ),
    )


def _request_rows_for_keys(
    conn: sqlite3.Connection,
    keys: tuple[str, ...],
    *,
    columns: str = "*",
):
    """读取规范化请求 key 当前所有者。"""
    placeholders = ",".join("?" for _ in keys)
    return conn.execute(
        f"SELECT {columns} FROM download_requests WHERE id IN ("
        f"SELECT request_id FROM download_request_keys "
        f"WHERE request_key IN ({placeholders}))",
        keys,
    ).fetchall()


def _content_request_keys(conn, request_id: int, source_alias_key: str) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT request_key FROM download_request_keys WHERE request_id=?",
            (request_id,),
        ) if str(row[0]) != source_alias_key
    }


def _compatible_request_keys(conn, keys: tuple[str, ...], source_alias_key: str) -> tuple[str, ...]:
    """URL仅是兼容别名，不能跨已知BT内容合并请求或转移对方的内容key。"""
    content_keys = set(keys) - {source_alias_key}
    if source_alias_key not in keys or not content_keys:
        return keys
    for owner in _request_rows_for_keys(conn, (source_alias_key,), columns="id"):
        previous = _content_request_keys(conn, int(owner["id"]), source_alias_key)
        if previous and not previous.intersection(content_keys):
            return tuple(key for key in keys if key != source_alias_key)
    return keys


def _check_torrent_identity_conn(conn, request_id: int, keys, source_alias_key: str) -> None:
    previous = _content_request_keys(conn, request_id, source_alias_key)
    if previous and not previous.intersection(set(keys) - {source_alias_key}):
        raise ValueError("下载来源的BT内容身份已变化，未继续提交")


def check_download_request_torrent_identity(
    request_id: int, keys: tuple[str, ...], *, source_alias_key: str,
) -> None:
    """显式重试必须在归档旧身份前核实重新读取的种子，不能把重试A变成下载B。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        if not conn.execute(
            "SELECT 1 FROM download_request_keys WHERE request_id=? LIMIT 1", (request_id,),
        ).fetchone():
            # 归档只转移内容去重 key；未被重提的 RSS 后端仍属于原请求。
            # 此时只能用原请求保存的种子校验内容，不能借当前 canonical 所有者猜身份。
            source = conn.execute(
                "SELECT kind,title,source_value,torrent_data FROM download_requests WHERE id=?",
                (request_id,),
            ).fetchone()
            if source is None or not source["torrent_data"]:
                raise ValueError("原下载内容身份已不可验证，未重新提交")
            from app.modules.download_dispatcher import DownloadInput, request_keys

            previous = set(request_keys(DownloadInput(
                source["kind"], source["title"] or "", source["source_value"] or "",
                torrent_data=source["torrent_data"],
            ))) - {source_alias_key}
            if not previous.intersection(set(keys) - {source_alias_key}):
                raise ValueError("下载来源的BT内容身份已变化，未继续提交")
            return
        _check_torrent_identity_conn(conn, request_id, keys, source_alias_key)


def _register_request_keys(
    conn: sqlite3.Connection,
    request_id: int,
    keys: tuple[str, ...],
    timestamp: str,
    *,
    replace: bool = False,
) -> None:
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    conn.executemany(
        f"{verb} INTO download_request_keys(request_key,request_id,created_at) "
        "VALUES(?,?,?)",
        ((key, request_id, timestamp) for key in keys),
    )
    # 首次创建和 HTTP 内容身份升级共用此事务，在成功/失败回执前绑定新 RSS 意图。
    from app.repositories.rss import _bind_rss_download_entries_conn

    _bind_rss_download_entries_conn(conn, request_id)


def _bind_media_download_admission_conn(
    conn: sqlite3.Connection,
    admission_id: int | None,
    request_id: int,
    timestamp: str,
) -> None:
    """在调用方事务内建立 admission -> request 的不可缺失关联。"""
    if admission_id is None:
        return
    cur = conn.execute(
        "UPDATE media_download_admissions SET request_id=?,updated_at=? "
        "WHERE id=? AND status='dispatching' AND request_id IS NULL",
        (request_id, timestamp, admission_id),
    )
    if cur.rowcount == 1:
        return
    current = conn.execute(
        "SELECT request_id,status FROM media_download_admissions WHERE id=?",
        (admission_id,),
    ).fetchone()
    if (
        current is not None
        and int(current["request_id"] or 0) == request_id
        and str(current["status"] or "") in {
            "dispatching", "submitted", "downloading", "processing"
        }
    ):
        return
    raise DownloadAdmissionBindingError("下载准入与请求绑定失败")


def bind_verified_torrent_identity(
    request_id: int, source_value: str, torrent_data: bytes, keys: tuple[str, ...],
    *, pending_only: bool = False, source_alias_key: str = "",
) -> int:
    """HTTP请求在云盘写入前原子绑定经校验的BT身份，返回唯一归属请求。"""
    timestamp = db.now()
    keys = _normalized_request_keys(keys[0], keys[1:])
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT kind,source_value,status,gy_status,torrent_data FROM download_requests WHERE id=?",
            (request_id,),
        ).fetchone()
        if row is None or row["kind"] != "http" or row["source_value"] != source_value:
            raise ValueError("下载请求状态已变化，未提交种子")
        if pending_only:
            # 准备结果只能补入尚未被认领的历史请求；竞争者已认领时由调用方重读状态。
            if row["status"] != "pending":
                return request_id
        elif (row["status"] not in {"submitting", "submitted", "downloading", "partial", "completed"}
                or row["gy_status"] != "submitting"):
            raise ValueError("下载请求状态已变化，未提交种子")
        if row["torrent_data"] is not None and bytes(row["torrent_data"]) != torrent_data:
            raise ValueError("下载请求种子已变化，未继续提交")
        _check_torrent_identity_conn(conn, request_id, keys, source_alias_key)
        keys = _compatible_request_keys(conn, keys, source_alias_key)
        owners = _request_rows_for_keys(conn, keys, columns="id,status,request_key")
        blockers = [r for r in owners if int(r["id"]) != request_id
                    and r["status"] not in {"failed", "cancelled", "resubmitted"}]
        if blockers:
            return int(_preferred_request_row(blockers, keys[0])["id"])
        _register_request_keys(conn, request_id, keys, timestamp, replace=True)
        conn.execute("UPDATE download_requests SET torrent_data=?,content_type='application/x-bittorrent',updated_at=? WHERE id=?",
                     (torrent_data, timestamp, request_id))
        return request_id


def bind_media_download_admission_request(admission_id: int, request_id: int) -> bool:
    """在复用既有请求时，于任何后端副作用前持久化准入关联。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _bind_media_download_admission_conn(conn, admission_id, request_id, timestamp)
    return True


def create_download_request(request_key: str, kind: str, title: str = "",
                            source_value: str = "", torrent_data: bytes | None = None,
                            chat_id: str = "", user_id: str = "", message_id: str = "",
                            origin: str = "telegram", *,
                            expected_previous_id: int | None = None,
                            supersede_request_id: int | None = None,
                            alternate_request_keys: Iterable[str] | None = None,
                            source_alias_key: str = "",
                            admission_id: int | None = None,
                            content_type: str = "",
                            display_title: str = "",
                            initial_targets: str = "",
                            gy_offline_selection: str = "",
                            qb_save_path: str = "",
                            retry_source_request_id: int | None = None,
                            retry_source_status: str = "",
                            retry_allow_completed: bool = False,
                            verification_targets: list[dict] | None = None,
                            verification_owner: str = "") -> tuple[int, bool]:
    """原子创建下载请求，并把等价历史 key 纳入同一防重边界。

    运行中的同源请求继续幂等返回；用户再次显式提交已经完成、失败或取消的普通下载时，
    保留旧请求作为历史尝试，并创建新的 canonical 请求。``manual_review`` 仅允许
    待处理页显式传入 ``supersede_request_id`` 时创建 successor。
    """
    display_title = display_title.strip() if usable_download_title(display_title) else ""
    if initial_targets not in {"", "qb", "guangya", "both"}:
        raise ValueError("未知下载认领目标")
    retryable_kinds = {"magnet", "torrent", "ed2k", "http"}
    terminal_statuses = {"completed", "failed", "cancelled"}
    keys = _normalized_request_keys(request_key, alternate_request_keys)
    primary_key = keys[0]
    timestamp = db.now()
    retry_targets = ""
    with db.get_conn() as conn:
        def insert_request() -> int:
            cursor = conn.execute(
                "INSERT INTO download_requests(request_key,origin,chat_id,user_id,message_id,kind,title,display_title,"
                "source_value,torrent_data,content_type,gy_offline_selection,status,created_at,updated_at,retry_targets) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (primary_key, origin, chat_id, user_id, message_id, kind, title, display_title, source_value,
                 torrent_data, (content_type or ""), gy_offline_selection, "pending", timestamp, timestamp, retry_targets),
            )
            assert cursor.lastrowid is not None
            _register_request_keys(conn, cursor.lastrowid, keys, timestamp)
            return cursor.lastrowid

        def finish(
            request_id: int, created: bool,
            admission_source_ids: tuple[int, ...] = (),
        ) -> tuple[int, bool]:
            if created and retry_source_request_id is not None:
                # 重试继承用户路由，不继承旧隔离子目录。早期记录仅能从已知父目录恢复。
                conn.execute(
                    "UPDATE download_requests SET (gy_requested_target_dir,gy_requested_nsfw,gy_offline_selection) = "
                    "(SELECT COALESCE(NULLIF(gy_requested_target_dir,''),gy_staging_parent_dir,''), "
                    "gy_requested_nsfw,gy_offline_selection FROM download_requests WHERE id=?) WHERE id=?",
                    (retry_source_request_id, request_id),
                )
            if created and initial_targets and not _claim_download_request_conn(
                conn, request_id, initial_targets, timestamp, qb_save_path=qb_save_path,
            ):
                raise RuntimeError("新下载请求未能认领")
            if created and retry_source_request_id is not None:
                from app.repositories.media_subscriptions import (
                    _transfer_media_download_admissions_conn,
                )

                _transfer_media_download_admissions_conn(
                    conn,
                    source_request_ids=(retry_source_request_id, *admission_source_ids),
                    successor_request_id=request_id,
                    targets=initial_targets,
                    timestamp=timestamp,
                )
            _bind_media_download_admission_conn(
                conn, admission_id, request_id, timestamp
            )
            if not created and display_title:
                _enrich_display_title_conn(conn, request_id, display_title)
            if created and retry_source_request_id is not None:
                from app.repositories.rss import _bind_rss_download_entries_conn

                _bind_rss_download_entries_conn(
                    conn, request_id, source_request_id=retry_source_request_id,
                    targets=initial_targets,
                )
            if verification_targets:
                from app.repositories.agent_download_verification import enqueue_agent_download_verification

                registration = enqueue_agent_download_verification(
                    request_id, targets=verification_targets, owner=verification_owner,
                    chat_id=chat_id, conn=conn,
                )
                if created and registration not in {"queued", "existing"}:
                    raise ValueError("下载复核目标未能与新请求一同保存")
            return request_id, created

        # 串行化“检查所有等价 key → 归档历史 → 新建 canonical 请求”。
        conn.execute("BEGIN IMMEDIATE")
        if retry_source_request_id is not None:
            source = conn.execute(
                "SELECT id,origin,status,qb_status,gy_status,gy_batch_count,organize_status,qb_save_path,"
                "attention_cleared_at,attention_clear_note "
                "FROM download_requests WHERE id=?",
                (retry_source_request_id,),
            ).fetchone()
            if source is None or str(source["status"] or "") != retry_source_status:
                raise DownloadRequestRetryFenceError(
                    "原下载请求状态已变化，未重新提交"
                )
            if (origin or "").startswith("rss:"):
                from app.repositories.rss import rss_retry_source_is_safe

                if not rss_retry_source_is_safe(source, initial_targets):
                    raise DownloadRequestRetryFenceError(
                        "RSS 原下载状态已变化，请在下载中心核验"
                    )
            selected = {target: source[_DOWNLOAD_BACKEND_STATUS_FIELDS[target]]
                        for target in download_target_backends(initial_targets)}
            if not retry_allow_completed and (
                source["attention_cleared_at"] or download_acknowledged_targets(source).intersection(selected)
            ):
                raise DownloadRequestRetryFenceError("该下载告警已移出待处理，未重新提交")
            if "guangya" in selected and (reason := guangya_batch_retry_block_reason(source)):
                raise DownloadRequestRetryFenceError(reason)
            guarded_statuses = (source["qb_status"], source["gy_status"]) if source["status"] in terminal_statuses else selected.values()
            if (any(status in {"submitting", "submitted", "downloading", "outcome_unknown"} for status in guarded_statuses)
                    or "resubmitted" in selected.values()
                    or (not retry_allow_completed and "completed" in selected.values())):
                raise DownloadRequestRetryFenceError(
                    "原下载后端仍在处理或结果待核验，未重新提交"
                )
            retry_backends = [target for target, status in selected.items()
                              if not (retry_allow_completed and status in {"completed", "cancelled"})]
            blockers = _retry_blockers_conn(conn, retry_source_request_id, retry_backends)
            if blockers:
                active_id = active_retry_id(blockers, initial_targets)
                if active_id is not None:
                    return active_id, False
                raise DownloadRequestRetryFenceError(DOWNLOAD_RETRY_CHAIN_BLOCKED_REASON)
            retry_targets = "both" if len(retry_backends) == 2 else next(iter(retry_backends), "")
            message_id = f"resubmit:{retry_source_request_id}"
            if initial_targets in {"qb", "both"}:
                if rss_qb_save_path_is_missing(source, connection=conn):
                    raise DownloadRequestRetryFenceError(RSS_QB_SAVE_PATH_UNKNOWN)
                if source["qb_save_path"] is not None:
                    qb_save_path = source["qb_save_path"]
        keys = _compatible_request_keys(conn, keys, source_alias_key)
        rows = _request_rows_for_keys(
            conn,
            keys,
            columns="id,status,kind,request_key,qb_status,gy_status",
        )
        if expected_previous_id is not None:
            # 批选只能取代预览时已明确失败/取消的那次请求。并发完成也要去重。
            for row in rows:
                if row["id"] != expected_previous_id or not can_replace_magnet_request(row):
                    return int(row["id"]), False
            if expected_previous_id and not rows:
                raise DownloadRequestRetryFenceError("原请求已变化，请重新预览")
        if not rows:
            return finish(insert_request(), True)

        explicit_row = None
        if supersede_request_id is not None:
            explicit_id = supersede_request_id
            explicit_row = next((row for row in rows if int(row["id"]) == explicit_id), None)

        active_rows = [
            row for row in rows if str(row["status"] or "") not in terminal_statuses
        ]
        explicit_manual_successor = (explicit_row is not None
            and str(explicit_row["status"] or "") == "manual_review")
        active_blockers = [
            row for row in active_rows
            if not (explicit_manual_successor and explicit_row is not None
                    and int(row["id"]) == int(explicit_row["id"]))
        ]
        if active_blockers:
            existing = _preferred_request_row(active_blockers, primary_key)
            _register_request_keys(
                conn, int(existing["id"]), keys, timestamp, replace=True
            )
            return finish(int(existing["id"]), False)
        if supersede_request_id is not None and not explicit_manual_successor:
            existing = _preferred_request_row(rows, primary_key)
            _register_request_keys(
                conn, int(existing["id"]), keys, timestamp, replace=True
            )
            return finish(int(existing["id"]), False)

        rows_to_archive = [
            row for row in rows
            if str(row["status"] or "") in terminal_statuses
            or (explicit_manual_successor and explicit_row is not None
                and int(row["id"]) == int(explicit_row["id"]))
        ]
        if not rows_to_archive or any(
            str(row["kind"] or kind) not in retryable_kinds for row in rows_to_archive
        ):
            existing = _preferred_request_row(rows, primary_key)
            _register_request_keys(
                conn, int(existing["id"]), keys, timestamp, replace=True
            )
            return finish(int(existing["id"]), False)

        for index, row in enumerate(rows_to_archive):
            existing_id = int(row["id"])
            existing_key = str(row["request_key"] or "")
            archived_key = (
                f"{existing_key}:history:{existing_id}:"
                f"{datetime.now().timestamp():.6f}:{index}"
            )
            conn.execute(
                "DELETE FROM download_request_keys WHERE request_id=?",
                (existing_id,),
            )
            archived = conn.execute(
                "UPDATE download_requests SET request_key=?,updated_at=? "
                "WHERE id=? AND request_key=?",
                (archived_key, timestamp, existing_id, existing_key),
            )
            if archived.rowcount != 1:
                current = _request_rows_for_keys(
                    conn,
                    keys,
                    columns="id,status,kind,request_key",
                )
                if current:
                    existing = _preferred_request_row(current, primary_key)
                    return finish(int(existing["id"]), False)
                raise RuntimeError("下载请求重试认领失败")

        request_id = insert_request()
        admission_source_ids = ()
        if retry_source_request_id is not None:
            admission_source_ids = tuple(
                int(row["id"]) for row in rows_to_archive if row["status"] in {"failed", "manual_review"}
            )
        return finish(request_id, True, admission_source_ids)


def bind_pending_download_request_owner(
    request_id: int,
    *,
    chat_id: str,
    user_id: str,
) -> sqlite3.Row | None:
    """验证 Telegram pending 请求的规范会话所有者。"""
    safe_chat = (chat_id or "").strip()
    safe_user = (user_id or "").strip()
    if not safe_chat or not safe_user:
        return None
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM download_requests "
            "WHERE id=? AND status='pending' AND chat_id=? AND user_id=?",
            (request_id, safe_chat, safe_user),
        ).fetchone()


def create_share_transfer_request(
    request_key: str,
    *,
    title: str,
    chat_id: str = "",
    origin: str = "telegram",
    receipt_owner: str = "",
) -> tuple[int, bool]:
    """创建分享转存请求；敏感分享 URL、token 与文件 ID 不进入数据库。"""
    return create_download_request(
        request_key,
        "guangya_share",
        title=title,
        source_value="",
        torrent_data=None,
        chat_id=chat_id,
        user_id=receipt_owner,
        message_id="",
        origin=origin,
        initial_targets="guangya",
    )


def claim_failed_share_transfer_request(request_id: int, *, receipt_owner: str = "") -> bool:
    """显式重试一次明确失败的分享转存；不确定结果禁止重新云写。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE download_requests SET status='submitting',gy_status='submitting',error='',"
            "share_retry_count=share_retry_count+1,gy_submitting_at=?,completed_at=NULL,updated_at=? "
            "WHERE id=? AND kind='guangya_share' AND status='failed' AND gy_status='failed' "
            "AND share_retry_count=0 AND user_id=?",
            (timestamp, timestamp, request_id, receipt_owner),
        )
        return cur.rowcount == 1


_ACTIVE_SHARE_ATTEMPT = (
    "WHERE id=? AND kind='guangya_share' AND status='submitting' "
    "AND gy_status='submitting' AND share_retry_count=?"
)


def reserve_share_staging(request_id: int, *, attempt: int, parent_id: str, name: str) -> bool:
    """仅当前提交能预留目录名。重试复用已预留的名称，不得替换。"""
    with db.get_conn() as conn:
        return conn.execute(
            "UPDATE download_requests SET gy_staging_parent_dir=?,gy_staging_name=?,"
            "gy_staging_cleanup_status='pending',gy_staging_cleanup_error='',updated_at=? "
            f"{_ACTIVE_SHARE_ATTEMPT} AND COALESCE(gy_staging_name,'')=''",
            (parent_id, name, db.now(), request_id, attempt),
        ).rowcount == 1


def finish_share_transfer_request(
    request_id: int,
    *,
    success: bool,
    target_dir_id: str,
    target_dir_name: str,
    title: str,
    count: int = 0,
    error: str = "",
    failure_status: str = "failed",
    isolated: bool = False,
    staging_parent_dir: str = "",
    staging_name: str = "",
    staging_cleanup_status: str = "",
    staging_cleanup_error: str = "",
    attempt: int,
) -> bool:
    """原子落盘分享转存结果，并接入既有 tracker 所读取的请求状态。"""
    timestamp = db.now()
    gy_status = "manual_review" if failure_status == "manual_review" else "failed"
    if success:
        gy_status = "completed"
    log_status = {"completed": "success", "manual_review": "outcome_unknown"}.get(gy_status, "failed")
    safe_error = (error or "")
    with db.get_conn() as conn:
        def finalize_receipt() -> bool:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                f"SELECT 1 FROM download_requests {_ACTIVE_SHARE_ATTEMPT}",
                (request_id, attempt),
            ).fetchone():
                return False
            return _finalize_download_request_submission_conn(
                conn, request_id, ("guangya",),
                targets="guangya", gy_status=gy_status,
                gy_target_dir=(target_dir_id or "0"),
                gy_target_name=(target_dir_name or "根目录"),
                gy_isolated=1 if isolated else 0,
                gy_staging_parent_dir=(staging_parent_dir or ""),
                gy_staging_name=(staging_name or ""),
                gy_staging_cleanup_status=(staging_cleanup_status or ""),
                gy_staging_cleanup_error=(staging_cleanup_error or ""),
                error=safe_error,
            ) is not None

        if not finalize_receipt():
            return False
        try:
            with _submission_log_savepoint(conn, request_id, "guangya_share"):
                conn.execute(
                    "INSERT INTO download_log(source,title,path,status,request_id,progress,error,"
                    "created_at,updated_at,completed_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        "guangya_share", (title or f"分享转存 {max(0, count)} 项"),
                        (target_dir_name or "根目录"), log_status, request_id,
                        1.0 if success else 0.0, safe_error, timestamp, timestamp, timestamp,
                    ),
                )
        except sqlite3.Error as exc:
            if conn.in_transaction:
                raise
            # 日志故障撤销了外层事务。重新核验同次认领，只补写原转存回执。
            logger.warning(
                "分享转存日志回滚，重新保存回执 request=%s type=%s", request_id, type(exc).__name__,
            )
            return finalize_receipt()
        return True


def get_download_request(request_id: int) -> sqlite3.Row | None:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM download_requests WHERE id=?", (request_id,)
        ).fetchone()


def get_download_request_qb_save_path(request_id: int) -> str | None:
    with db.get_conn() as conn:
        row = conn.execute("SELECT qb_save_path FROM download_requests WHERE id=?", (request_id,)).fetchone()
        return row["qb_save_path"] if row else None


def rss_qb_save_path_is_missing(row, *, connection: sqlite3.Connection | None = None) -> bool:
    """只凭此请求的 qB 历史和 RSS 归属判定，内容 hash 相同不能证明归属。"""
    if row["qb_save_path"] is not None or not row["qb_status"]:
        return False
    if str(row["origin"] or "").startswith("rss:"):
        return True
    if connection is not None:
        return connection.execute(
            "SELECT 1 FROM rss_entries WHERE download_request_id=? AND download_backend='qb' "
            "UNION ALL SELECT 1 FROM download_log WHERE request_id=? AND source='qb' AND rss_item_id>0 LIMIT 1",
            (row["id"], row["id"]),
        ).fetchone() is not None
    with db.get_conn() as conn:
        return rss_qb_save_path_is_missing(row, connection=conn)


def count_download_requests_requiring_attention(request_id: int | None = None) -> int:
    """看板与重提回执共用待处理口径，可精确核对单条请求。"""
    scope = " AND id=?" if request_id is not None else ""
    params = (request_id,) if request_id is not None else ()
    with db.get_conn() as conn:
        return int(conn.execute(
            f"SELECT COUNT(*) FROM download_requests WHERE {_DOWNLOAD_ATTENTION_WHERE}{scope}", params,
        ).fetchone()[0])


def list_download_requests_requiring_attention(
    *, limit: int = 50, offset: int = 0,
) -> list[sqlite3.Row]:
    """列出与看板计数口径完全一致的待处理请求。"""
    safe_limit = max(1, min((limit or 50), 100))
    safe_offset = max(0, (offset or 0))
    with db.get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM download_requests WHERE {_DOWNLOAD_ATTENTION_WHERE} "
            "ORDER BY COALESCE(updated_at,created_at) DESC,id DESC LIMIT ? OFFSET ?",
            (safe_limit, safe_offset),
        ).fetchall()


def clear_download_request_attentions(
    request_ids: list[int], *, batch: bool = True, expected_revisions: Mapping[int, list[str]] | None = None,
) -> dict[str, list[int]]:
    """在同一写事务确认所见告警；直接调用可省略快照并确认事务内看到的告警。"""
    normalized = list(dict.fromkeys(
        value for value in request_ids if value > 0
    ))
    result = {"cleared": [], "already_cleared": [], "not_attention": [], "not_found": []}
    if not normalized:
        return result
    timestamp = db.now()
    note = f"用户已{'批量' if batch else ''}将本记录移出待处理；原状态、错误与下载日志均保留"
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = {
            int(row["id"]): dict(row) for row in conn.execute(
                "SELECT id,targets,status,qb_status,gy_status,qb_submitting_at,gy_submitting_at,"
                "qb_task_id,gy_task_id,gy_task_ids,error,attention_cleared_at,attention_clear_note "
                "FROM download_requests WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(normalized),),
            )
        }
        updates = []
        for request_id in normalized:
            row = rows.get(request_id)
            if row is None:
                state = "not_found"
            elif row["attention_cleared_at"]:
                state = "already_cleared"
            else:
                stages = _raw_attention_stages(row)
                cleared = _acknowledged_attention_keys(row, stages)
                receipt = _attention_note(row)
                notes = receipt["stages"]
                expected = expected_revisions.get(request_id, []) if expected_revisions is not None else None
                selected = [stage for stage in stages if expected is None
                            or _attention_revision(row, stage, notes) in expected]
                unseen = [stage for stage in selected if stage["key"] not in cleared]
                if unseen:
                    state = "cleared"
                    if _uses_target_attention(row):
                        for stage in unseen:
                            entry = notes.setdefault(stage["key"], {})
                            entry.update(status=stage["status"], acknowledged=True, cleared_at=timestamp)
                        receipt["note"] = note
                        updates.append([request_id, None, json.dumps(receipt, ensure_ascii=False)])
                    else:
                        updates.append([request_id, timestamp, note])
                else:
                    state = "already_cleared" if selected else "not_attention"
            result[state].append(request_id)
        if updates:
            # 同一写事务内按当前快照分类，整批一次写入；不逐条重复试写/查询。
            conn.execute(
                "UPDATE download_requests SET attention_cleared_at=json_extract(item.value,'$[1]'),"
                "attention_clear_note=json_extract(item.value,'$[2]'),updated_at=? "
                "FROM json_each(?) AS item WHERE download_requests.id=json_extract(item.value,'$[0]')",
                (timestamp, json.dumps(updates)),
            )
    return result


def _settle_download_retry_chain_conn(
    conn: sqlite3.Connection, request_id: int, target: str, timestamp: str, *, reviewed_parent: str = "",
) -> None:
    """用已受理的目标接管同链的明确失败，保留原始回执及其它目标。"""
    settled = [row["id"] for row in _download_retry_chain_conn(conn, request_id, target)
               if row["id"] != request_id and (
                   row["target_status"] == "failed"
                   or (row["target_status"] == "manual_review" and reviewed_parent == f"resubmit:{row['id']}")
               )]
    if not settled:
        return
    selected, postprocess = (
        ("qb_status", ("local_import_status",)) if target == "qb"
        else ("gy_status", ("organize_status", "strm_status"))
    )
    note = f"已重新提交为请求 #{request_id}（目标：{target}）"
    # 目标字段保留另一端的失败或未知。根状态收口后，不会继续冒充另一端的核验提示。
    # qB 已下载的原单仍能恢复本地入库。
    root_state = "CASE WHEN qb_status='completed' THEN 'completed' ELSE 'resubmitted' END" if target == "guangya" else "'resubmitted'"
    assignments = [
        f"{selected}='resubmitted'",
        "status=CASE WHEN status='failed' OR (status='manual_review' AND ?='resubmit:' || id) "
        f"THEN {root_state} ELSE status END",
        *(f"{field}=CASE WHEN {field}='failed' THEN 'resubmitted' ELSE {field} END" for field in postprocess),
    ]
    if target == "guangya":
        assignments.append(
            "organize_started=CASE WHEN organize_started<0 THEN 0 ELSE organize_started END"
        )
    assignments.extend((
        "error=CASE WHEN COALESCE(error,'')='' THEN ? ELSE substr(error || char(10) || ?,1,1000) END",
        "updated_at=?",
    ))
    conn.execute(
        f"UPDATE download_requests SET {','.join(assignments)} WHERE status<>'cancelled' "
        "AND id IN (SELECT value FROM json_each(?))",
        (reviewed_parent, note, note, timestamp, json.dumps(settled)),
    )


def backfill_download_retry_targets_conn(conn: sqlite3.Connection, timestamp: str) -> None:
    """补齐旧重提标记中可核实的目标，并结算历史成功的重试链。"""
    rows = conn.execute(
        """
        SELECT child.id,child.targets,child.created_at,child.qb_submitting_at,child.gy_submitting_at,
               child.qb_status,child.gy_status,parent.qb_status AS parent_qb_status,parent.gy_status AS parent_gy_status
        FROM download_requests child JOIN download_requests parent
          ON parent.id=CAST(substr(child.message_id,10) AS INTEGER) AND parent.id<child.id
          AND child.message_id='resubmit:' || parent.id AND COALESCE(child.source_value,'')=COALESCE(parent.source_value,'')
        WHERE child.retry_targets IS NULL AND child.message_id GLOB 'resubmit:*'
        """,
    ).fetchall()
    frozen = []
    for row in rows:
        targets = tuple(
            target for target in download_target_backends(str(row["targets"] or ""))
            if row[f"parent_{_DOWNLOAD_BACKEND_STATUS_FIELDS[target]}"] not in {"completed", "cancelled"}
        )
        if row["targets"] == "both":
            # 旧单的 both 可能是后续补投合并的。只回填在创建时已被认领的目标。
            timestamps = {"qb": row["qb_submitting_at"], "guangya": row["gy_submitting_at"]}
            targets = tuple(target for target in targets if timestamps[target] == row["created_at"])
        scope = "both" if len(targets) == 2 else next(iter(targets), "")
        frozen.append((scope, row["id"]))
    conn.executemany("UPDATE download_requests SET retry_targets=? WHERE id=?", frozen)

    for row, (scope, request_id) in zip(rows, frozen, strict=True):
        for target in download_target_backends(scope):
            if row[_DOWNLOAD_BACKEND_STATUS_FIELDS[target]] in _ACCEPTED_DOWNLOAD_BACKEND_STATES:
                _settle_download_retry_chain_conn(conn, request_id, target, timestamp)


def purge_expired_download_request_torrent_data(
    retention_days: int,
    *,
    limit: int = 500,
) -> int:
    """清空超过保留期的原始种子 BLOB，保留请求、日志和可审计字段。

    仅处理明确终态的请求。``manual_review`` 以及仍有活动后端的
    ``resubmitted`` 请求会继续保留原始种子，避免自动清理妨碍人工恢复。
    """
    days = (retention_days or 0)
    if days <= 0:
        return 0
    batch_limit = max(1, min((limit or 500), 5000))
    terminal_timestamp = (
        "COALESCE(NULLIF(completed_at,''),NULLIF(updated_at,''),created_at)"
    )
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE download_requests SET torrent_data=NULL WHERE id IN ("
            "SELECT id FROM download_requests "
            "WHERE kind IN ('torrent','http') AND torrent_data IS NOT NULL AND ("
            "status IN ('completed','failed','cancelled') OR ("
            "status='resubmitted' "
            "AND COALESCE(qb_status,'') IN ('','completed','failed','cancelled','resubmitted') "
            "AND COALESCE(gy_status,'') IN ('','completed','failed','cancelled','resubmitted')"
            ")) AND datetime(" + terminal_timestamp + ") "
            "< datetime('now','localtime',?) "
            "ORDER BY datetime(" + terminal_timestamp + ") ASC,id ASC LIMIT ?"
            ")",
            (f"-{days} days", batch_limit),
        )
        return (cur.rowcount or 0)


def get_download_request_status_snapshot(
    request_id: int,
) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
    """在同一只读事务中读取 Agent 状态投影需要的固定白名单列。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT targets,status,qb_status,gy_status,organize_started,organize_status,strm_status,"
            "local_import_status,created_at,updated_at,completed_at "
            "FROM download_requests WHERE id=?",
            (request_id,),
        ).fetchone()
        logs = conn.execute(
            "SELECT source,status,progress,created_at,updated_at,completed_at "
            "FROM download_log WHERE request_id=? AND source IN ('qb','guangya') "
            "ORDER BY id DESC LIMIT 8",
            (request_id,),
        ).fetchall()
        return row, logs


def can_replace_magnet_request(row) -> bool:
    """批量导入不能重投已受理或结果未知的目标，即使整单状态为失败。"""
    return row["status"] in {"failed", "cancelled"} and all(
        (row[field] or "") in {"", "failed", "cancelled"} for field in ("qb_status", "gy_status")
    )


def magnet_request_history(keys: Iterable[str]) -> dict[str, dict[str, Any]]:
    """一次按协议身份（含种子别名）读取本批当前请求，不返回磁力或种子内容。"""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT k.request_key,r.id,r.status,r.title,r.display_title,r.qb_status,r.gy_status "
            "FROM download_request_keys k "
            "JOIN download_requests r ON r.id=k.request_id "
            "WHERE k.request_key IN (SELECT value FROM json_each(?))",
            (json.dumps(list(keys)),),
        )
        return {row["request_key"]: dict(row) for row in rows}


def get_download_request_by_request_key(request_key: str):
    """按 canonical key 读取当前活动/最新下载请求。"""
    key = (request_key or "").strip()
    if not key:
        return None
    with db.get_conn() as conn:
        rows = _request_rows_for_keys(conn, (key,))
    return rows[0] if rows else None


def get_download_request_by_request_keys(
    request_keys: Iterable[str], *, source_alias_key: str = "",
):
    """按同一内容的规范协议身份查找活动请求。"""
    keys = _normalized_request_keys("", request_keys)
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        keys = _compatible_request_keys(conn, keys, source_alias_key)
        rows = _request_rows_for_keys(conn, keys)
    if not rows:
        return None
    terminal_statuses = {"completed", "failed", "cancelled"}
    active = [row for row in rows if str(row["status"] or "") not in terminal_statuses]
    return _preferred_request_row(active or rows, keys[0])


def unsubmitted_download_targets(row, target: str, *, retry_failed: bool = True) -> tuple[str, ...]:
    """给提交预判和写事务使用同一目标边界。"""
    values = dict(row)
    desired = download_target_backends(target)
    if not set(desired).issubset(download_selection_targets(values)):
        return ()
    statuses = {"qb": values.get("qb_status") or "", "guangya": values.get("gy_status") or ""}
    if values.get("status") == "manual_review":
        # 只有原请求明确限于待核验的一端时，空白的另一端才表示从未提交。
        original = values.get("targets")
        if original not in statuses or statuses[original] not in {"manual_review", "outcome_unknown"}:
            return ()
        return tuple(name for name in desired if name != original and not statuses[name])
    allowed = {"", "failed"} if retry_failed else {""}
    cleared = download_acknowledged_targets(values)
    return tuple(name for name in desired if statuses[name] in allowed and name not in cleared)


def claim_download_request_targets(request_id: int, targets: str, *, qb_save_path: str = "") -> tuple[str, ...]:
    """原子认领已有请求中尚未提交（或可安全重试）的后端目标。"""
    if targets not in DOWNLOAD_TARGETS:
        return ()
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id,origin,status,targets,qb_status,gy_status,qb_save_path,gy_offline_selection,"
            "attention_cleared_at,attention_clear_note "
            "FROM download_requests WHERE id=?",
            (request_id,),
        ).fetchone()
        # 在同一事务内阻止已取消/已交接的请求被迟到认领重新激活。
        if not row or str(row["status"] or "") in {
            "pending", "completed", "failed", "cancelled", "resubmitted",
        }:
            return ()
        active_existing = any(
            (row[field] or "") not in {"", "failed"} for field in ("qb_status", "gy_status")
        )
        if not active_existing:
            return ()
        candidates = unsubmitted_download_targets(row, targets)
        blockers = _retry_blockers_conn(conn, request_id, candidates)
        missing = tuple(name for name in candidates if name not in blockers
                        and (name != "qb" or not rss_qb_save_path_is_missing(row, connection=conn)))
        if not missing:
            return ()

        existing_targets = {
            value for value in str(row["targets"] or "").split(",") if value in {"qb", "guangya"}
        }
        if str(row["targets"] or "") == "both":
            existing_targets = {"qb", "guangya"}
        existing_targets.update(missing)
        merged_targets = "both" if existing_targets == {"qb", "guangya"} else next(iter(existing_targets))
        sets = [
            "targets=?", "status='submitting'", "completed_at=NULL",
            "attention_cleared_at=NULL", "attention_clear_note=?", "updated_at=?",
        ]
        if not any(stage["key"] in {"qb", "guangya"} and stage["key"] not in missing
                   for stage in download_request_review_stages(row)):
            sets.append("error=''")
        note = _attention_note(dict(row))
        for target in ("request", *missing):
            note["stages"].pop(target, None)
        values: list[object] = [merged_targets, json.dumps(note, ensure_ascii=False) if note["stages"] else "", timestamp]
        if "qb" in missing:
            sets.extend([
                "qb_status='submitting'", "qb_submitting_at=?", "qb_task_id=''", "qb_task_missing_since=NULL",
                "qb_save_path=COALESCE(qb_save_path,?)",
                "qb_content_path=''", "qb_completion_identity=''",
                "local_import_status=''", "local_import_attempts=0", "local_import_error=''",
                "local_import_target=''", "local_import_started_at=NULL", "local_import_completed_at=NULL",
            ])
            values.extend((timestamp, qb_save_path))
        if "guangya" in missing:
            sets.extend([
                "gy_status='submitting'", "gy_submitting_at=?", "gy_task_id=''", "gy_task_ids='[]'", "gy_batch_count=0",
                "gy_task_missing_since=NULL", "gy_isolated=0", "gy_staging_parent_dir=''", "gy_staging_name=''",
                "gy_staging_cleanup_status=''", "gy_staging_cleanup_error=''",
                "gy_expected_file_count=0", "gy_settle_observed_file_count=0",
                "gy_settle_attempts=0", "gy_settle_snapshot=''", "gy_settle_stable_count=0",
                "gy_selection_mode=''", "gy_unverified_manifest=0",
                "organize_started=0", "organize_attempts=0", "organize_next_retry_at=NULL",
                "organize_task_id=''", "organize_run_id=NULL", "organize_status=''",
                "organize_error=''", "organize_finished_at=NULL", "strm_run_id=NULL",
                "strm_status=''", "strm_error=''", "strm_finished_at=NULL",
            ])
            values.append(timestamp)
        conn.execute(
            f"UPDATE download_requests SET {','.join(sets)} WHERE id=?",
            (*values, request_id),
        )
        return missing


def bind_download_request_guangya_staging(
    request_id: int,
    *,
    staging_id: str,
    parent_id: str,
    staging_name: str,
    target_name: str,
    share_attempt: int | None = None,
) -> bool:
    """在离线 Provider 接收任务前原子绑定隔离目录身份。"""
    safe_staging_id = (staging_id or "").strip()
    safe_parent_id = (parent_id or "0").strip() or "0"
    safe_staging_name = (staging_name or "").strip()
    if not safe_staging_id or not safe_staging_name:
        return False
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE download_requests SET gy_target_dir=?,gy_target_name=?,gy_isolated=1,"
            "gy_staging_parent_dir=?,gy_staging_name=?,"
            "gy_staging_cleanup_status='pending',gy_staging_cleanup_error='',updated_at=? "
            "WHERE id=? AND gy_status='submitting' "
            "AND (kind<>'guangya_share' OR (status='submitting' AND share_retry_count=?)) "
            "AND status NOT IN ('completed','failed','cancelled','resubmitted')",
            (
                safe_staging_id,
                (target_name or safe_staging_name),
                safe_parent_id,
                safe_staging_name,
                db.now(),
                request_id,
                share_attempt,
            ),
        )
        return cur.rowcount == 1


def cancel_pending_download_request(request_id: int, *, error: str = "") -> bool:
    """原子取消未提交请求并释放其准入；已被后端认领的请求保持防重。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE download_requests SET status='cancelled',targets='cancelled',"
            "error=?,completed_at=?,updated_at=? WHERE id=? AND status='pending'",
            ((error or ""), timestamp, timestamp, request_id),
        )
        if cur.rowcount != 1:
            return False
        from app.repositories.media_subscriptions import (  # 局部导入避免仓储循环加载
            _sync_media_download_admissions_conn,
        )

        _sync_media_download_admissions_conn(conn, request_id, timestamp)
        return True


def _claim_download_request_conn(
    conn: sqlite3.Connection, request_id: int, targets: str, timestamp: str,
    *, qb_save_path: str = "",
) -> bool:
    if targets not in {"qb", "guangya", "both"}:
        return False
    qb_status = "submitting" if targets in {"qb", "both"} else ""
    gy_status = "submitting" if targets in {"guangya", "both"} else ""
    cur = conn.execute(
        "UPDATE download_requests SET targets=?,status='submitting',"
        "qb_status=?,gy_status=?,qb_task_id='',gy_task_id='',gy_task_ids='[]',gy_batch_count=0,"
        "qb_submitting_at=?,gy_submitting_at=?,qb_save_path=COALESCE(qb_save_path,?),"
        "gy_expected_file_count=0,gy_settle_observed_file_count=0,gy_settle_attempts=0,"
        "gy_settle_snapshot='',gy_settle_stable_count=0,gy_selection_mode='',gy_unverified_manifest=0,"
        "organize_started=0,organize_attempts=0,organize_next_retry_at=NULL,"
        "organize_task_id='',organize_run_id=NULL,organize_status='',organize_error='',organize_finished_at=NULL,"
        "strm_run_id=NULL,strm_status='',strm_error='',strm_finished_at=NULL,"
        "completed_at=NULL,error='',attention_cleared_at=NULL,attention_clear_note='',updated_at=? "
        "WHERE id=? AND status='pending'",
        (targets, qb_status, gy_status, timestamp if qb_status else None,
         timestamp if gy_status else None, qb_save_path if qb_status else None, timestamp, request_id),
    )
    if cur.rowcount:
        from app.repositories.rss import _bind_rss_download_entries_conn

        _bind_rss_download_entries_conn(conn, request_id, targets=targets)
    return cur.rowcount > 0


def claim_download_request(request_id: int, targets: str, *, qb_save_path: str = "") -> bool:
    """原子认领待提交请求并保留 qB 路由，防 callback 重放和并发重复提交。"""
    with db.get_conn() as conn:
        return _claim_download_request_conn(conn, request_id, targets, db.now(), qb_save_path=qb_save_path)


# 启动恢复、轮询补偿及整理/目录收口认领共用同一份后端准入事实。
_GUANGYA_FOLLOWUP_ALLOWED_SQL = (
    "targets IN ('guangya','both') AND gy_status='completed' "
    "AND (status IN ('submitted','downloading','completed','manual_review') "
    "OR (status='resubmitted' AND qb_status='resubmitted')) "
    "AND COALESCE(organize_status,'') NOT IN ('resubmitted','cleared') "
    "AND COALESCE(attention_cleared_at,'')=''"
)
_GUANGYA_FOLLOWUP_READY_SQL = _GUANGYA_FOLLOWUP_ALLOWED_SQL + " AND organize_started=0"
_SETTLED_STAGING_MATCH_SQL = (
    " AND gy_isolated=1 AND gy_target_dir=? AND COALESCE(gy_staging_parent_dir,'')=? "
    "AND COALESCE(gy_staging_name,'')=? AND gy_settle_snapshot=? AND gy_settle_stable_count>=2"
)
# STRM 的在途归属不因 qB 单端重提而撤销；重提后的光鸭资格沿用整理准入。
_STRM_REQUEST_ACTIVE_SQL = (
    "(status NOT IN ('cancelled','resubmitted','failed') OR (" + _GUANGYA_FOLLOWUP_ALLOWED_SQL + "))"
)


def claim_download_request_organize(
    request_id: int, *, staging: tuple[str, str, str, str] | None = None,
) -> bool:
    """原子认领光鸭下载后的整理阶段，阻止旧记录或并发跟踪重复启动。"""
    condition = _SETTLED_STAGING_MATCH_SQL + " AND organize_status='queued'" if staging is not None else ""
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE download_requests SET organize_started=1,organize_status='starting',"
            "organize_error='',updated_at=? WHERE id=? "
            f"AND {_GUANGYA_FOLLOWUP_READY_SQL}" + condition,
            (db.now(), request_id, *(staging or ())),
        )
        return cur.rowcount == 1


def update_claimed_download_organize(
    request_id: int, *, staging: tuple[str, str, str, str] | None, failed_task_id: str = "", **fields,
) -> bool:
    """启动和退回共用原认领。线程启动失败时只能撤回刚挂接的那次运行。"""
    binding = _SETTLED_STAGING_MATCH_SQL if staging else " AND COALESCE(gy_isolated,0)=0"
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            "SELECT 1 FROM download_requests WHERE id=? AND organize_started=1 "
            "AND (organize_status='starting' OR (?<>'' AND organize_status='running' AND organize_task_id=?)) "
            f"AND {_GUANGYA_FOLLOWUP_ALLOWED_SQL}" + binding,
            (request_id, failed_task_id, failed_task_id, *(staging or ())),
        ).fetchone()
        return claimed is not None and _update_download_request_conn(conn, request_id, fields, db.now())


def claim_download_request_staging_finalize(
    request_id: int,
    *,
    staging_id: str,
    parent_id: str,
    staging_name: str,
    settle_snapshot: str,
    lease_seconds: int = 30,
) -> sqlite3.Row | None:
    """原子领取未配置自动整理时的隔离目录收口。

    该阶段仍由下载跟踪器负责重试，因此不把 ``organize_started`` 置为 1；
    使用 ``organize_next_retry_at`` 作为短租约，既阻止并发 Worker 重复提交，
    又允许进程在启动 Writer 后异常退出时自动恢复。返回本次领取后的快照，
    只有该快照仍然有效才能执行写入或退回队列。
    """
    safe_staging_id = (staging_id or "").strip()
    safe_parent_id = (parent_id or "0").strip() or "0"
    safe_staging_name = (staging_name or "").strip()
    if not safe_staging_id or not safe_staging_name:
        return None
    ttl = max(5, min((lease_seconds or 30), 300))
    timestamp = db.now()
    retry_at = (
        datetime.now() + timedelta(seconds=ttl)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return conn.execute(
            "UPDATE download_requests SET organize_status='queued',organize_error='',"
            "organize_next_retry_at=?,updated_at=? WHERE id=? "
            f"AND {_GUANGYA_FOLLOWUP_READY_SQL} AND gy_isolated=1 "
            "AND gy_target_dir=? AND COALESCE(NULLIF(gy_staging_parent_dir,''),'0')=? "
            "AND gy_staging_name=? AND gy_settle_snapshot=? "
            "AND (organize_next_retry_at IS NULL OR organize_next_retry_at='' "
            "OR organize_next_retry_at<=datetime('now','localtime')) RETURNING *",
            (
                retry_at,
                timestamp,
                request_id,
                safe_staging_id,
                safe_parent_id,
                safe_staging_name,
                settle_snapshot,
            ),
        ).fetchone()


def get_guangya_staging_parent(source_id: str) -> str:
    """按持久下载身份恢复隔离目录的来源；不把普通目录或名称当作证明。"""
    with db.get_conn() as conn:
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='download_requests'"
        ).fetchone() is None:
            return ""
        rows = conn.execute(
            "SELECT DISTINCT gy_staging_parent_dir FROM download_requests "
            "WHERE gy_isolated=1 AND gy_target_dir=? "
            "AND TRIM(COALESCE(gy_staging_parent_dir,'')) NOT IN ('','0') LIMIT 2",
            (source_id,),
        ).fetchall()
    if len(rows) > 1:
        raise ValueError("下载隔离目录的整理来源不唯一，已停止整理")
    return str(rows[0]["gy_staging_parent_dir"] or "").strip() if rows else ""


def list_protected_guangya_staging_ids() -> set[str]:
    """返回仍可能被下载后端写入或等待人工收口的隔离目录。"""
    with db.get_conn() as conn:
        table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='download_requests'"
        ).fetchone()
        if table_exists is None:
            # 仅初始化前或无数据库的纯单元测试会进入；此时不存在可保护记录。
            return set()
        rows = conn.execute(
            "SELECT DISTINCT gy_target_dir FROM download_requests "
            "WHERE gy_isolated=1 AND TRIM(COALESCE(gy_target_dir,'')) NOT IN ('','0') "
            "AND COALESCE(gy_staging_cleanup_status,'')!='completed'"
        ).fetchall()
    return {
        str(row["gy_target_dir"] or "").strip()
        for row in rows
        if str(row["gy_target_dir"] or "").strip()
    }


_DOWNLOAD_REQUEST_UPDATE_FIELDS = {
    "targets", "status", "qb_task_id", "gy_task_id", "gy_task_ids", "gy_batch_count",
    "gy_requested_target_dir", "gy_requested_nsfw",
    "gy_isolated", "gy_staging_parent_dir", "gy_staging_name",
    "gy_staging_cleanup_status", "gy_staging_cleanup_error",
    "gy_expected_file_count", "gy_settle_observed_file_count", "gy_settle_attempts",
    "gy_settle_snapshot", "gy_settle_stable_count", "gy_selection_mode",
    "gy_unverified_manifest", "qb_status", "gy_status",
    "qb_task_missing_since", "gy_task_missing_since",
    "gy_target_dir", "gy_target_name", "organize_started", "organize_attempts",
    "organize_next_retry_at", "organize_task_id",
    "organize_run_id", "organize_status", "organize_error", "organize_finished_at",
    "strm_run_id", "strm_status", "strm_error", "strm_finished_at",
    "qb_content_path", "qb_completion_identity", "local_import_status", "local_import_attempts",
    "local_import_error", "local_import_target", "local_import_started_at",
    "local_import_completed_at", "error", "completed_at",
    "notification_event_status", "notification_delivery_status",
    "notification_attempts", "notification_next_retry_at", "notification_sent_at",
    "notification_payload_json",
    "notification_lease_token", "notification_lease_expires_at",
    "title", "source_value", "torrent_data",
}


def _update_download_request_conn(
    conn: sqlite3.Connection,
    request_id: int,
    fields: dict,
    timestamp: str,
) -> bool:
    sets, values = [], []
    for key, value in fields.items():
        if key in _DOWNLOAD_REQUEST_UPDATE_FIELDS:
            sets.append(f"{key}=?")
            values.append(value)
    if not sets:
        return False
    accepting = [target for target, field in _DOWNLOAD_BACKEND_STATUS_FIELDS.items()
                 if fields.get(field) in _ACCEPTED_DOWNLOAD_BACKEND_STATES]
    track_attention = any(fields.get(field) in _DOWNLOAD_ATTENTION_STATUSES
                          for field, _key, _label in _DOWNLOAD_ATTENTION_FIELDS)
    if (accepting or track_attention) and not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    previous = conn.execute(
        "SELECT targets,status,qb_status,gy_status,attention_cleared_at,attention_clear_note,message_id,retry_targets "
        "FROM download_requests WHERE id=?", (request_id,),
    ).fetchone() if accepting or track_attention else None
    if track_attention and previous is not None and (note := _attention_update_note(previous, fields)):
        sets.append("attention_clear_note=?")
        values.append(note)
    sets.append("updated_at=?")
    values.extend([timestamp, request_id])
    conn.execute(f"UPDATE download_requests SET {', '.join(sets)} WHERE id=?", values)
    if accepting and previous is not None:
        accepted = [target for target in accepting
                    if previous[_DOWNLOAD_BACKEND_STATUS_FIELDS[target]] not in _ACCEPTED_DOWNLOAD_BACKEND_STATES]
        if accepted:
            from app.repositories.rss import _sync_rss_download_entries_conn

            _sync_rss_download_entries_conn(conn, request_id, timestamp)
        retry_targets = download_target_backends(str(previous["retry_targets"] or ""))
        for target in accepted:
            if target in retry_targets:
                _settle_download_retry_chain_conn(
                    conn, request_id, target, timestamp,
                    reviewed_parent=previous["message_id"] if previous[_DOWNLOAD_BACKEND_STATUS_FIELDS[target]] == "submitting" else "",
                )
    if {"strm_status", "strm_error", "strm_finished_at", "strm_run_id"}.intersection(fields):
        # 非当前队列工作写入的新状态会撤销旧失败的重试授权，即使错误文本相同。
        conn.execute(
            "UPDATE strm_request_work SET failed_lease_generation=-1 "
            "WHERE request_id=? AND failed_lease_generation>=0", (request_id,),
        )
    return True


def claim_download_request_notification(
    request_id: int,
    *,
    lease_seconds: int = 300,
) -> dict[str, Any] | None:
    """原子领取一条到期通知，避免并发 tracker 重复发送。"""
    timestamp = db.now()
    lease_until = (
        datetime.now() + timedelta(seconds=max(30, (lease_seconds or 300)))
    ).strftime("%Y-%m-%d %H:%M:%S")
    token = uuid.uuid4().hex
    with db.get_conn() as conn:
        row = conn.execute(
            "UPDATE download_requests SET notification_delivery_status='sending',"
            "notification_lease_token=?,notification_lease_expires_at=?,updated_at=? "
            "WHERE id=? AND ("
            "(notification_delivery_status IN ('pending','retry_wait') AND "
            "(notification_next_retry_at IS NULL OR notification_next_retry_at='' "
            "OR notification_next_retry_at<=datetime('now','localtime'))) OR "
            "(notification_delivery_status='sending' AND "
            "(notification_lease_expires_at IS NULL OR notification_lease_expires_at='' "
            "OR notification_lease_expires_at<=datetime('now','localtime')))) RETURNING notification_attempts",
            (token, lease_until, timestamp, request_id),
        ).fetchone()
        if row is None:
            return None
        return {
            "token": token,
            "attempts": int(row["notification_attempts"] or 0),
        }


def finalize_download_request_notification(
    request_id: int,
    token: str,
    *,
    delivered: bool,
    retry_at: str | None = None,
) -> bool:
    """仅由当前 lease 持有者提交通知结果。"""
    normalized_token = (token or "").strip()
    if not normalized_token:
        return False
    timestamp = db.now()
    with db.get_conn() as conn:
        if delivered:
            cur = conn.execute(
                "UPDATE download_requests SET notification_delivery_status='sent',"
                "notification_next_retry_at=NULL,notification_sent_at=?,"
                "notification_lease_token='',notification_lease_expires_at=NULL,updated_at=? "
                "WHERE id=? AND notification_delivery_status='sending' "
                "AND notification_lease_token=?",
                (timestamp, timestamp, request_id, normalized_token),
            )
        else:
            cur = conn.execute(
                "UPDATE download_requests SET notification_delivery_status='retry_wait',"
                "notification_attempts=notification_attempts+1,notification_next_retry_at=?,"
                "notification_lease_token='',notification_lease_expires_at=NULL,updated_at=? "
                "WHERE id=? AND notification_delivery_status='sending' "
                "AND notification_lease_token=?",
                (retry_at or timestamp, timestamp, request_id, normalized_token),
            )
        return cur.rowcount == 1


def update_download_request(request_id: int, **fields) -> None:
    with db.get_conn() as conn:
        _update_download_request_conn(conn, request_id, fields, db.now())


def update_download_request_and_sync_media_admission(request_id: int, **fields) -> int:
    """同事务更新下载请求，并将根状态投影到已绑定的媒体订阅准入。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _update_download_request_conn(conn, request_id, fields, timestamp):
            return 0
        from app.repositories.media_subscriptions import (  # 局部导入避免仓储循环加载
            _sync_media_download_admissions_conn,
        )

        return _sync_media_download_admissions_conn(
            conn, request_id, timestamp
        )


def _download_notification_refresh_fields(status: str, timestamp: str) -> dict:
    """下载侧只持久化待交接意图；真正投递和重试由唯一通知 outbox 执行。"""
    return {
        "notification_event_status": status, "notification_delivery_status": "pending",
        "notification_attempts": 0, "notification_next_retry_at": timestamp,
        "notification_sent_at": None, "notification_lease_token": "",
        "notification_lease_expires_at": None,
    }


def refresh_staging_notification_conn(conn: sqlite3.Connection, request_id: int, timestamp: str) -> None:
    """只更新已受理的原卡，包括尚未取得首次投递回执的版本。"""
    cards = conn.execute(
        """
        SELECT d.gy_staging_cleanup_status,d.gy_staging_cleanup_error,d.organize_status,
               json_extract(CASE WHEN json_valid(n.event_json) THEN n.event_json END, '$.state') AS state,
               json_set(CASE WHEN json_valid(d.notification_payload_json) THEN d.notification_payload_json ELSE '{}' END,
                        '$.staging_outbox_id', n.id, '$.staging_revision', n.revision) AS payload
        FROM download_requests d JOIN telegram_notification_outbox n
          ON n.topic='download' AND n.thread_key='download:'||d.id
          AND n.chat_id=COALESCE(NULLIF(json_extract(CASE WHEN json_valid(d.notification_payload_json)
              THEN d.notification_payload_json END, '$.chat_id'), ''), NULLIF(d.chat_id, ''), n.chat_id)
        WHERE d.id=? AND d.organize_status IN ('completed','skipped','partial') AND d.status='completed'
          AND d.notification_delivery_status IN ('sending','sent')
          AND ((n.message_id>0 AND n.delivered_revision>0) OR
               (COALESCE(n.message_id,0)=0 AND n.delivered_revision=0 AND n.status IN ('pending','retry_wait','sending')))
        LIMIT 2
        """,
        (request_id,),
    ).fetchall()
    if len(cards) == 1 and (cards[0]["organize_status"] != "completed" or download_staging_issue(cards[0])
                            or cards[0]["state"] in {"attention", "error"}):
        # 同事务撤销尚未结算的旧领取，迟到回执不能把新结果标成已投递。
        fields = _download_notification_refresh_fields(STAGING_NOTIFICATION_EDIT_ONLY, timestamp)
        fields["notification_payload_json"] = cards[0]["payload"]
        _update_download_request_conn(conn, request_id, fields, timestamp)


def request_download_notification_refresh(request_id: int) -> bool:
    """旧通知快照需要重投影时唤醒原生命周期生产者，不另造渲染/发送轨道。"""
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM download_requests WHERE id=?", (request_id,)).fetchone()
        if row is None or row["status"] in {"cancelled", "resubmitted"}:
            return False
        if row["notification_delivery_status"] in {"pending", "retry_wait", "sending"}:
            return False
        return _update_download_request_conn(
            conn, request_id, _download_notification_refresh_fields(str(row["status"]), timestamp), timestamp,
        )


class QBRemovalIdentityUnavailable(RuntimeError):
    """数据库中有待入库请求，但无法核对要移除的种子实例。"""


def cancel_qb_download_tracking(
    hashes: Iterable[str], *, observed_identities: Mapping[str, QBTrackingIdentities] | None = None,
) -> list[int]:
    """持久化用户移除意图，停止精确绑定的下载或尚可重试的入库分支。

    必须在用户控制入口的 qB writer lease 内、远端删除之前调用。这里的
    cancelled 表示用户已停止跟踪，不是远端删除成功的凭据；即使随后超时
    或进程退出也不能重新启动入库/缺失告警。已完成入库及另一下载后端保留。
    """
    normalized = list(dict.fromkeys((value or "").strip().lower() for value in hashes))
    if not normalized:
        return []
    if any(not 40 <= len(value) <= 64 or set(value) - set("0123456789abcdef") for value in normalized):
        raise ValueError("无效的 qB 任务标识")
    if len(normalized) > 200:
        raise ValueError("一次最多移除 200 个 qB 任务")
    placeholders = ",".join("?" for _ in normalized)
    timestamp = db.now()
    note = "用户已停止此 qB 任务的下载跟踪；远端移除结果以 qB 实时任务为准"
    changed: list[int] = []
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # 先按当前 hash 筛选，再核对已取得的实例证据。历史日志可能属于上一次尝试。
        # 失败和待确认的入库仍可由用户启动，需要一并停止匹配原种子身份的任务。
        candidates = conn.execute(
            "SELECT * FROM download_requests WHERE status!='cancelled' "
            f"AND (qb_status IN {_UNSETTLED_DOWNLOAD_BACKEND_SQL} OR "
            "(qb_status='completed' AND (COALESCE(local_import_status,'') IN ('','pending','planned') OR "
            "(local_import_status IN ('failed','requires_manual') "
            "AND qb_completion_identity<>'' AND status<>'resubmitted')))) "
            f"AND lower(trim(qb_task_id)) IN ({placeholders})",
            tuple(normalized),
        ).fetchall()
        rows = []
        for row in candidates:
            qb_hash = str(row["qb_task_id"]).strip().lower()
            bindings = observed_identities.get(qb_hash) if observed_identities is not None else None
            frozen = row["qb_completion_identity"]
            if row["qb_status"] == "completed":
                if observed_identities is None or (bindings is not None and not bindings.full):
                    raise QBRemovalIdentityUnavailable("无法核对待入库的原 qB 种子，尚未执行移除")
                if bindings is None or (frozen and frozen != bindings.full):
                    continue
                target = str(row["local_import_target"] or "")
                if target.strip() and not local_media_repo.retire_prewrite_qb_import_conn(
                    conn, target, qb_hash, bindings.full,
                    allow_missing=row["local_import_status"] not in {"failed", "requires_manual"},
                ):
                    continue
            elif bindings and frozen and frozen not in bindings:
                continue
            rows.append(row)
        from app.repositories.telegram_notifications import (
            invalidate_pending_download_notifications_conn,
        )

        notification_requests = invalidate_pending_download_notifications_conn(
            conn, [int(row["id"]) for row in rows], timestamp=timestamp,
        )
        for row in rows:
            request_id = int(row["id"])
            if row["qb_status"] == "completed":
                updates = {
                    "local_import_status": "cancelled", "local_import_target": "",
                    "local_import_error": "用户移除 qB 任务，已停止自动入库",
                    "local_import_completed_at": timestamp,
                }
                if request_id in notification_requests and row["status"] != "resubmitted":
                    updates.update(_download_notification_refresh_fields(str(row["status"]), timestamp))
                _update_download_request_conn(conn, request_id, updates, timestamp)
                changed.append(request_id)
                continue
            gy_status = str(row["gy_status"] or "")
            if row["status"] == "resubmitted":
                root_status = "resubmitted"
            elif gy_status in {"submitting", "submitted", "downloading", "manual_review", "completed", "failed"}:
                root_status = gy_status
            elif gy_status == "outcome_unknown":
                root_status = "downloading"
            else:
                root_status = "cancelled"
            updates = {
                "qb_status": "cancelled", "qb_task_missing_since": None,
                "status": root_status,
                "completed_at": timestamp if root_status in {"cancelled", "completed", "failed", "manual_review", "resubmitted"} else None,
            }
            # 仅 qB 的取消无需发布新的异常；另一后端的失败/后处理及其投递不被抹掉。
            if root_status == "cancelled":
                updates.update({
                    "notification_delivery_status": "", "notification_event_status": "",
                    "notification_next_retry_at": None, "notification_lease_token": "",
                    "notification_lease_expires_at": None,
                })
            elif request_id in notification_requests and root_status != "resubmitted":
                updates.update(_download_notification_refresh_fields(root_status, timestamp))
            _update_download_request_conn(conn, request_id, updates, timestamp)
            conn.execute(
                "UPDATE download_log SET status='cancelled',completed_at=?,updated_at=?,"
                "error=CASE WHEN COALESCE(error,'')='' THEN ? ELSE substr(error || char(10) || ?,1,1000) END "
                "WHERE request_id=? AND source='qb' "
                "AND status NOT IN ('success','completed','failed','cancelled','resubmitted')",
                (timestamp, timestamp, note, note, request_id),
            )
            from app.repositories.media_subscriptions import (
                _sync_media_download_admissions_conn,
            )

            _sync_media_download_admissions_conn(conn, request_id, timestamp)
            changed.append(request_id)
    return changed


def _update_backend_logs_conn(
    conn: sqlite3.Connection, request: sqlite3.Row, timestamp: str,
    logs: Mapping[str, tuple[float | None, str | None, str | None]],
) -> None:
    for source, (progress, task_id, error) in logs.items():
        status = request[_DOWNLOAD_BACKEND_STATUS_FIELDS[source]]
        task_id = task_id or request["qb_task_id" if source == "qb" else "gy_task_id"] or None
        conn.execute(
            "UPDATE download_log SET status=?,progress=COALESCE(?,progress),"
            "backend_task_id=COALESCE(?,backend_task_id),error=COALESCE(?,error),"
            "completed_at=?,updated_at=? WHERE id=("
            "SELECT id FROM download_log WHERE request_id=? AND source=? ORDER BY id DESC LIMIT 1) "
            "AND COALESCE(status,'') NOT IN ('failed','cancelled','success','completed','manual_review','resubmitted')",
            ("success" if status == "completed" else status, progress, task_id, error,
             timestamp if status in {"completed", "failed"} else None, timestamp, request["id"], source),
        )


def apply_download_tracker_update(
    snapshot: sqlite3.Row | Mapping[str, Any],
    **fields,
) -> sqlite3.Row | None:
    """在写事务内校验完整快照，返回已落盘状态；冲突/取消时拒绝本轮观察。

    Tracker 在读取快照后会访问下载器，期间用户可能重提、取消或后处理完成。
    不能只比较秒级 updated_at，也不能把事务外的重新读取当作并发保护。
    完整行比较无需 schema 版本列，并同时保护后端身份、通知及整理状态。
    两端下载日志的进度、任务 ID 和错误与请求同事务提交。冲突时由下一轮重新读取。
    """
    request_id = int(snapshot["id"])
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT * FROM download_requests WHERE id=?", (request_id,)
        ).fetchone()
        if current is None or str(current["status"] or "") == "cancelled":
            return None
        if dict(current) != dict(snapshot):
            return None
        backend_logs = fields.pop("backend_logs", None)
        display_title = fields.pop("display_title", "")
        if display_title:
            _enrich_display_title_conn(conn, request_id, display_title)
        if str(current["status"] or "") == "resubmitted":
            # 未被接管的后端仍可推进，但历史根状态不可复活。
            fields["status"] = "resubmitted"
        if backend_logs is not None:
            # 轮询只写变化的请求字段。即使仅有进度或待发通知，也要完成快照校验和日志交接。
            fields = {key: value for key, value in fields.items() if db.row_value(current, key) != value}
        if _update_download_request_conn(conn, request_id, fields, timestamp):
            from app.repositories.media_subscriptions import (
                _sync_media_download_admissions_conn,
            )

            _sync_media_download_admissions_conn(conn, request_id, timestamp)
        persisted = conn.execute(
            "SELECT * FROM download_requests WHERE id=?", (request_id,)
        ).fetchone()
        if persisted is not None and backend_logs:
            _update_backend_logs_conn(conn, persisted, timestamp, backend_logs)
        return persisted


def _finalize_download_request_submission_conn(
    conn: sqlite3.Connection,
    request_id: int,
    claimed_targets: Iterable[str],
    **fields,
) -> str | None:
    """仅由仍持有 ``submitting`` 认领的提交者落盘后端结果。

    外部下载器调用可能长时间阻塞；期间请求可能已经被超时恢复、人工接管或
    标记为重新提交。最终写入必须再次核对被认领后端仍处于 ``submitting``，
    否则迟到结果只能进入审计日志，不能复活旧请求。目标级收尾只允许
    改写本目标字段，另一目标的取消、恢复或跟踪进度不受影响。
    """
    normalized = tuple(dict.fromkeys(
        (target or "").strip() for target in claimed_targets
        if (target or "").strip() in {"qb", "guangya"}
    ))
    if not normalized:
        return None

    timestamp = db.now()
    conditions = ["id=?", "status NOT IN ('resubmitted','cancelled')"]
    values: list[object] = [request_id]
    if "qb" in normalized:
        conditions.append("qb_status='submitting'")
    if "guangya" in normalized:
        conditions.append("gy_status='submitting'")

    row = conn.execute(
        "SELECT status,qb_status,gy_status,error FROM download_requests WHERE "
        + " AND ".join(conditions),
        values,
    ).fetchone()
    if not row:
        return None

    updates = {
        key: value for key, value in fields.items()
        if key in _DOWNLOAD_REQUEST_UPDATE_FIELDS and key != "status"
        and not (key.startswith("qb_") and "qb" not in normalized)
        and not (key.startswith("gy_") and "guangya" not in normalized)
    }
    if "error" in updates:
        # 分目标即时提交不能用后到的成功回执抹掉另一目标的失败原因。
        replaced = tuple(f"{target}: " for target in normalized)
        errors = [part for part in re.split(r"; (?=(?:qb|guangya): )", str(row["error"] or ""))
                  if part and not part.startswith(replaced)]
        if updates["error"]:
            errors.append(str(updates["error"]))
        updates["error"] = "; ".join(errors)
    effective_qb = str(updates.get("qb_status", row["qb_status"]) or "")
    effective_gy = str(updates.get("gy_status", row["gy_status"]) or "")
    statuses = [status for status in (effective_qb, effective_gy) if status]
    if any(status == "manual_review" for status in statuses):
        root_status = "manual_review"
    elif "submitting" in statuses:
        # 后端身份可提前确认，但整单尚在提交；重复项仍沿原批次收敛契约等待。
        root_status = "submitting"
    elif any(
        status in {"submitted", "downloading", "outcome_unknown"}
        for status in statuses
    ):
        root_status = "submitted"
    elif any(status == "completed" for status in statuses):
        root_status = "completed"
    else:
        root_status = "failed"

    updates["status"] = root_status
    updates["completed_at"] = (
        timestamp if root_status in {"completed", "failed", "manual_review"} else None
    )
    if not _update_download_request_conn(conn, request_id, updates, timestamp):
        return None

    from app.repositories.media_subscriptions import (  # 局部导入避免仓储循环加载
        _sync_media_download_admissions_conn,
    )

    _sync_media_download_admissions_conn(
        conn, request_id, timestamp
    )
    return root_status


def finalize_download_request_submission(
    request_id: int,
    claimed_targets: Iterable[str],
    submission_log: DownloadSubmissionLog | None = None,
    /,
    *,
    telegram_thread_id: int | None = None,
    telegram_only_if_unbound: bool = False,
    **fields,
) -> str | None:
    """跟踪器看到已受理状态时，同一轮提交的日志也已可见。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        status = _finalize_download_request_submission_conn(
            conn, request_id, claimed_targets, **fields
        )
        if status is not None and submission_log is not None:
            with _submission_log_savepoint(conn, request_id, submission_log["source"]):
                _insert_download_log(conn, request_id=request_id, **submission_log)
            if telegram_thread_id is not None and submission_log["status"] == "submitted":
                from app.modules.telegram_topic_routing import bind_download_request_thread

                bind_download_request_thread(
                    request_id, telegram_thread_id, only_if_unbound=telegram_only_if_unbound, conn=conn,
                )
        return status


def link_local_media_task_conn(
    conn: sqlite3.Connection, request_id: int, task_id: int, content_path: str, *, timestamp: str,
) -> bool:
    """事务内绑定，冻结过的下载完成身份必须与本地任务一致。"""
    cur = conn.execute(
        "UPDATE download_requests SET local_import_status='pending',local_import_target=?,"
        "qb_content_path=?,local_import_error='',local_import_started_at="
        "COALESCE(NULLIF(local_import_started_at,''),?),"
        "local_import_completed_at=NULL,updated_at=? "
        "WHERE id=? AND status<>'cancelled' AND COALESCE(local_import_status,'') IN ('','pending') "
        "AND EXISTS (SELECT 1 FROM local_media_tasks AS task WHERE task.id=? AND ("
        "(qb_completion_identity='' AND (task.qb_identity='' OR local_import_target='local-media-task:' || task.id)) OR "
        "(qb_status='completed' AND LOWER(COALESCE(qb_task_id,''))=task.qb_hash "
        "AND qb_completion_identity=task.qb_identity)))",
        (f"local-media-task:{task_id}", (content_path or ""), timestamp, timestamp, request_id, task_id),
    )
    return cur.rowcount == 1


def link_download_request_to_local_media_task(
    request_id: int, task_id: int, content_path: str
) -> bool:
    """仅把尚未进入终态的下载请求关联到本地媒体任务。"""
    with db.get_conn() as conn:
        linked = link_local_media_task_conn(conn, request_id, task_id, content_path, timestamp=db.now())
        if linked:
            local_media_repo.reconcile_local_media_downloads(conn, task_id=task_id)
        return linked


def can_retry_download_local_import(row) -> bool:
    """仅重开尚未建本地任务的确定失败；已绑定任务沿原 task 重试。"""
    return (row is not None
        and str(row["status"] or "") not in {"cancelled", "resubmitted"}
        and str(row["qb_status"] or "") == "completed"
        and str(row["local_import_status"] or "") == "failed"
        and not str(row["local_import_target"] or "").strip())


def retry_download_local_import(request_id: int) -> bool:
    """在同一写事务校验并恢复原请求；不重投下载、不修改另一后端。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM download_requests WHERE id=?", (request_id,)).fetchone()
        if not can_retry_download_local_import(row):
            return False
        conn.execute(
            "UPDATE download_requests SET local_import_status='pending',"
            "local_import_attempts=0,local_import_error='',local_import_started_at=NULL,"
            "local_import_completed_at=NULL,updated_at=? "
            "WHERE id=?",
            (db.now(), request_id),
        )
        timestamp = db.now()
        _update_download_request_conn(
            conn, request_id,
            _download_notification_refresh_fields(str(row["status"]), timestamp), timestamp,
        )
        return True


def _recover_legacy_pending_cancellations_conn(
    conn: sqlite3.Connection, timestamp: str,
) -> int:
    """统一旧取消意图，包括已被旧恢复器误标 manual_review 的记录。

    旧取消认领会清空全部后端状态与 ID；任一后端证据存在都不能据此取消。
    """
    cur = conn.execute(
        "UPDATE download_requests SET status='cancelled',"
        "completed_at=COALESCE(completed_at,?),updated_at=? "
        "WHERE status IN ('submitting','manual_review') AND targets='cancelled' "
        "AND COALESCE(qb_status,'')='' AND COALESCE(gy_status,'')='' "
        "AND COALESCE(qb_task_id,'')='' AND COALESCE(gy_task_id,'')='' "
        "AND COALESCE(gy_task_ids,'[]') IN ('','[]')",
        (timestamp, timestamp),
    )
    return (cur.rowcount or 0)


def _recover_interrupted_download_submissions_conn(
    conn: sqlite3.Connection,
    timestamp: str,
    *,
    stale_minutes: int | None = None,
) -> int:
    """唯一恢复策略：只隔离未确认的提交，不丢弃已持久化的后端事实。"""
    # 已知未写后端的旧取消先归位，不计入“需要核验”的数量。
    _recover_legacy_pending_cancellations_conn(conn, timestamp)
    def overdue(clock: str) -> str:
        if stale_minutes is None:
            return ""
        # 旧记录缺少时钟时只用不可变创建时间兜底；绝不能回退到进度/通知更新时间。
        return (
            f" AND datetime(COALESCE(NULLIF({clock},''),created_at)) "
            "< datetime(:timestamp,:age)"
        )

    qb_due = f"(qb_status='submitting'{overdue('qb_submitting_at')})"
    gy_due = f"(gy_status='submitting'{overdue('gy_submitting_at')})"
    # 历史根状态可能未收尾，但已确认的后端事实仍必须保留。
    root_due = (
        "(status='submitting' AND COALESCE(qb_status,'')<>'submitting' "
        f"AND COALESCE(gy_status,'')<>'submitting'{overdue('created_at')})"
    )
    share_due = (
        "(kind='guangya_share' AND status IN ('pending','submitting')"
        f"{overdue('gy_submitting_at')})"
    )
    recovered = 0
    for predicate, message in (
        (
            "COALESCE(kind,'')<>'guangya_share' AND "
            f"({qb_due} OR {gy_due} OR {root_due})",
            "下载后端提交未完成，远端接收结果未知；请先核对对应下载器，勿直接重复提交",
        ),
        (
            share_due,
            "光鸭分享转存收尾未确认；若云端写入结果未知，请先核对目标目录，勿直接重试",
        ),
    ):
        cur = conn.execute(
            "UPDATE download_requests SET status='manual_review',"
            f"qb_status=CASE WHEN {qb_due} THEN 'manual_review' ELSE qb_status END,"
            f"gy_status=CASE WHEN {gy_due} OR "
            f"({share_due} AND COALESCE(gy_status,'')='') "
            "THEN 'manual_review' ELSE gy_status END,"
            "error=CASE "
            "WHEN instr(COALESCE(error,''),:message)>0 THEN error "
            "WHEN COALESCE(error,'')='' THEN :message "
            "ELSE substr(error || char(10) || :message,1,1000) END,"
            "completed_at=COALESCE(completed_at,:timestamp),updated_at=:timestamp WHERE "
            + predicate,
            {"message": message, "timestamp": timestamp,
             "age": f"-{max(1, (stale_minutes or 15))} minutes"},
        )
        recovered += (cur.rowcount or 0)
    return recovered


def recover_stale_submitting_download_requests(stale_minutes: int = 15) -> int:
    """运行期按超时门槛调用统一恢复器；启动时同一实现不等待超时。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _recover_interrupted_download_submissions_conn(
            conn, db.now(), stale_minutes=max(1, (stale_minutes or 15)),
        )


def _active_download_request_predicate(*, include_local_import: bool = False) -> str:
    clauses = [
        "status IN ('submitting','submitted','downloading')",
        "(qb_status IN ('submitted','downloading','outcome_unknown') OR "
        "gy_status IN ('submitted','downloading','outcome_unknown'))",
        f"({_GUANGYA_FOLLOWUP_READY_SQL} "
        "AND (organize_next_retry_at IS NULL OR organize_next_retry_at='' OR organize_next_retry_at<=datetime('now','localtime')))",
        "((notification_delivery_status IN ('pending','retry_wait') "
        "AND (notification_next_retry_at IS NULL OR notification_next_retry_at='' "
        "OR notification_next_retry_at<=datetime('now','localtime'))) OR "
        "(notification_delivery_status='sending' AND "
        "(notification_lease_expires_at IS NULL OR notification_lease_expires_at='' "
        "OR notification_lease_expires_at<=datetime('now','localtime'))))",
    ]
    if include_local_import:
        clauses.append(
            "(qb_status='completed' AND COALESCE(local_import_status,'') IN ('','pending'))"
        )
    return f"(status!='cancelled' AND ({' OR '.join(clauses)}))"


def list_tracked_guangya_task_bindings() -> list[sqlite3.Row]:
    """读取离线任务跟踪所需的活动请求字段。"""
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT gy_task_id,gy_task_ids,gy_batch_count,"
            "gy_isolated,gy_target_dir,source_value FROM download_requests "
            "WHERE kind<>'guangya_share' "
            "AND gy_status IN ('submitting','submitted','downloading','outcome_unknown')",
        ).fetchall()


def list_active_download_requests(
    limit: int = 100,
    *,
    include_local_import: bool = False,
    after_id: int = 0,
    wrap: bool = False,
) -> list[sqlite3.Row]:
    normalized_limit = max(1, limit)
    normalized_after = max(0, (after_id or 0))
    predicate = _active_download_request_predicate(include_local_import=include_local_import)
    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM download_requests WHERE {predicate} AND id>? "
            "ORDER BY id ASC LIMIT ?",
            (normalized_after, normalized_limit),
        ).fetchall()
        if wrap and normalized_after and len(rows) < normalized_limit:
            rows.extend(conn.execute(
                f"SELECT * FROM download_requests WHERE {predicate} AND id<=? "
                "ORDER BY id ASC LIMIT ?",
                (normalized_after, normalized_limit - len(rows)),
            ).fetchall())
        return rows


LOCAL_IMPORT_NOTIFICATION_EDIT_ONLY = "local_import_edit_only"
STAGING_NOTIFICATION_EDIT_ONLY = "staging_cleanup_edit_only"


def _recover_after_restart(conn, timestamp: str, default_notification_chat_id: str) -> None:
    """同事务恢复请求、STRM 归属凭据、提交意图与通知租约。"""
    # manager 必须先持久化 running 才启动执行线程；starting 尚未执行云端整理，
    # 只重排仍有准入的交接，保留后端身份与重试次数。running 仍需人工核验。
    conn.execute(
        "UPDATE download_requests SET organize_started=0,organize_status='queued',"
        "organize_next_retry_at=NULL,organize_error='',organize_finished_at=NULL,updated_at=? "
        "WHERE organize_status='starting' AND organize_started=1 "
        f"AND {_GUANGYA_FOLLOWUP_ALLOWED_SQL}",
        (timestamp,),
    )
    conn.execute(
        "UPDATE download_requests SET organize_started=-1,organize_status='failed',"
        "organize_error=CASE WHEN COALESCE(organize_error,'')='' "
        "THEN '上次进程在整理任务运行期间中断，需人工核验' ELSE organize_error END,"
        "organize_finished_at=COALESCE(organize_finished_at,?),updated_at=? "
        "WHERE organize_status='running'",
        (timestamp, timestamp),
    )
    from app.repositories.strm_request_ownership import (
        _INTERRUPTION_PROOF,
        INTERRUPTED_ERROR,
    )

    # 旧版把 ok + skipped 当作已交接。仅修复由原运行直接收尾的请求。
    # 后续人工确认可能已经移动文件，或已为 STRM 建立新代次，首次扫描回执不能代替这些结果。
    skipped = conn.execute(
        """
        SELECT d.id, t.finished_at, json_extract(t.result, '$.stats.strm.reason') AS reason,
               EXISTS (
                   SELECT 1 FROM telegram_notification_outbox n
                   WHERE n.thread_key='download:' || d.id AND n.topic='download'
                     AND n.status IN ('pending','sending','retry_wait','sent') AND n.chat_id=COALESCE(
                         NULLIF(json_extract(CASE WHEN json_valid(d.notification_payload_json)
                             THEN d.notification_payload_json END, '$.chat_id'), ''), NULLIF(d.chat_id, ''), ?
                     )
               ) AS has_notification
        FROM download_requests d JOIN task_runs t ON t.id=d.organize_run_id
        WHERE d.gy_status='completed' AND d.status='completed' AND d.organize_status='completed'
          AND d.organize_started=1 AND d.strm_generation=0 AND d.strm_run_id IS NULL
          AND (d.strm_status='pending' OR (d.strm_status='failed' AND d.strm_error=?))
          AND t.task_name='guangya_organize' AND t.status='success' AND d.organize_finished_at<=t.finished_at
          AND d.organize_task_id<>'' AND json_valid(t.result) AND json_extract(t.result, '$.task_id')=d.organize_task_id
          AND json_extract(t.result, '$.stats.strm.ok')=1 AND json_extract(t.result, '$.stats.strm.skipped')=1
          AND COALESCE(json_extract(t.result, '$.stats.need_confirm'), 0)=0
          AND NOT EXISTS (SELECT 1 FROM strm_request_work w WHERE w.request_id=d.id)
        """,
        (default_notification_chat_id, INTERRUPTED_ERROR),
    ).fetchall()
    for row in skipped:
        fields = {
            "strm_status": "skipped", "strm_error": str(row["reason"] or "")[:500],
            "strm_finished_at": row["finished_at"],
        }
        if row["has_notification"]:
            fields.update(_download_notification_refresh_fields("completed", timestamp))
        _update_download_request_conn(conn, row["id"], fields, timestamp)

    # 为仍在队列中的工作记录中断和重试凭据。
    conn.execute(
        "UPDATE strm_request_work SET failed_lease_generation=? "
        "WHERE EXISTS(SELECT 1 FROM download_requests r "
        "WHERE r.id=strm_request_work.request_id "
        "AND r.strm_generation=strm_request_work.generation "
        "AND COALESCE(r.organize_task_id,'')=strm_request_work.organize_task_id "
        "AND r.strm_status IN ('pending','queued','running') "
        f"AND {_STRM_REQUEST_ACTIVE_SQL})",
        (_INTERRUPTION_PROOF,),
    )
    # 整理锁忙或等待启动重试时，pending 只是上游占位。已有实际工作凭据的仍按中断恢复。
    conn.execute(
        "UPDATE download_requests SET strm_status='failed',"
        "strm_error=CASE WHEN COALESCE(strm_error,'')='' "
        "THEN ? ELSE strm_error END,"
        "strm_finished_at=COALESCE(strm_finished_at,?),updated_at=? "
        "WHERE strm_status IN ('pending','queued','running') AND ("
        "strm_status='pending' AND organize_status='queued' AND strm_generation=0 AND strm_run_id IS NULL "
        f"AND {_GUANGYA_FOLLOWUP_READY_SQL} "
        "AND NOT EXISTS (SELECT 1 FROM strm_request_work w WHERE w.request_id=download_requests.id)) IS NOT TRUE",
        (INTERRUPTED_ERROR, timestamp, timestamp),
    )
    _recover_interrupted_download_submissions_conn(conn, timestamp)
    backfill_download_retry_targets_conn(conn, timestamp)
    conn.execute(
        "UPDATE download_requests SET notification_delivery_status='retry_wait',"
        "notification_lease_token='',notification_lease_expires_at=NULL,"
        "notification_next_retry_at=?,updated_at=? "
        "WHERE notification_delivery_status='sending'",
        (timestamp, timestamp),
    )

    # 旧版漏登记的本地入库失败，只恢复已送达的原卡。冻结原收件人与消息 ID，
    # 即使之后配置变化、消息被清理或已不可编辑，也不能转为首发。
    stale_import_cards = conn.execute(
        """
        SELECT d.id, json_patch(
            CASE WHEN json_valid(d.notification_payload_json) THEN d.notification_payload_json ELSE '{}' END,
            json_object('chat_id', n.chat_id, 'local_import_message_id', n.message_id)
        ) AS payload
        FROM download_requests d JOIN telegram_notification_outbox n
          ON n.thread_key='download:' || d.id AND n.topic='download'
          AND n.chat_id=COALESCE(NULLIF(TRIM(COALESCE(
              NULLIF(json_extract(CASE WHEN json_valid(d.notification_payload_json)
                  THEN d.notification_payload_json END, '$.chat_id'), ''), d.chat_id, '')), ''), NULLIF(?, ''))
        WHERE d.qb_status='completed' AND d.local_import_status='failed'
          AND d.status NOT IN ('cancelled','resubmitted')
          AND COALESCE(d.notification_delivery_status,'') NOT IN ('pending','retry_wait','sending')
          AND n.status='sent' AND n.message_id>0 AND n.revision>0 AND n.delivered_revision=n.revision
          AND json_extract(CASE WHEN json_valid(n.event_json) THEN n.event_json END, '$.state')='processing'
        """,
        (default_notification_chat_id,),
    ).fetchall()
    for card in stale_import_cards:
        fields = _download_notification_refresh_fields(LOCAL_IMPORT_NOTIFICATION_EDIT_ONLY, timestamp)
        fields["notification_payload_json"] = card["payload"]
        _update_download_request_conn(conn, card["id"], fields, timestamp)
