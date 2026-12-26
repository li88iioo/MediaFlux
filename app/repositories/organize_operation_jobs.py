"""可恢复的光鸭单次操作队列数据访问。"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.agent.public_safety import sanitize_public_text, sanitize_resource_title
from app.modules.web_secret import get_web_secret
from app.repositories.agent_jobs import agent_job_owner_digest
from app import database as db

if TYPE_CHECKING:
    pass

_ALLOWED_KINDS = {
    "agent_directory_scrape", "agent_guangya_cleanup",
    "agent_guangya_rename", "agent_guangya_fs_change", "directory_scrape",
}
_TERMINAL_STATUSES = {"completed", "partial", "failed", "cancelled", "manual_review"}
_MAX_JSON_BYTES = 131_072
FROZEN_DIRECTORY_SCRAPE_VERSION = 4
BROWSER_FS_CHANGE_VERSION = 2
_MAX_FROZEN_DIRECTORY_SCRAPE_BYTES = 8 * 1024 * 1024
_MAX_RESULT_JSON_BYTES = 1_048_576
_MAX_TEXT = 240
_MAX_TERMINAL_HISTORY_PER_OWNER = 64
_MAX_TERMINAL_HISTORY_GLOBAL = 4_096
_MAX_MANUAL_REVIEW_HISTORY_GLOBAL = 512
_TERMINAL_RETENTION_SECONDS = 30 * 24 * 60 * 60
_MANUAL_REVIEW_RETENTION_SECONDS = 30 * 24 * 60 * 60
_MAX_ACTIVE_PER_OWNER = 4
_MAX_ACTIVE_GLOBAL = 128
_DEFAULT_TTL_SECONDS = 3_600
CLOUD_COPY_PENDING_CODE = "ProviderCopyPending"
CLOUD_COPY_POLL_SECONDS = 10
_PROVIDER_COPY_EXPIRED_CODE = "ProviderCopyOutcomeUnknown"
_PROVIDER_COPY_EXPIRED_ERROR = (
    "复制请求可能已提交，队列已过期；云端处理结果未知，可能仍在执行。"
    "请先核对目标目录，勿直接重试或视为已取消。"
)
_MAX_OPERATION_ITEMS = 2_000
_MAX_OPERATION_LABEL_BYTES = 128
_ALLOWED_RESULT_STATS = {
    "total", "matched", "need_confirm", "moved", "relocated", "renamed", "rename_failed",
    "metadata_moved", "stopped", "skipped", "conflict", "failed",
    "subtitle_moved", "subtitle_skipped", "replacement_cleanup_failed",
    "duplicate_recycled", "duplicate_cleanup_failed",
    "empty_dir_cleanup_failed", "source_dir_cleanup_failed", "audit_failures",
    "empty_dirs_cleaned", "empty_dir_cleanup_not_empty", "source_dir_cleanup_not_empty",
    "strm_triggered", "strm_trigger_failed", "strm_scope_unknown", "strm_trigger_skipped",
    "quarantined", "empty_deleted", "verification_failed",
    "precondition_failed", "trashed", "created", "copied", "deleted", "unchanged", "unknown",
}
_ALLOWED_OPERATION_ITEM_OPS = {
    "rename", "move", "relocate", "copy", "trash", "create_directory",
}
_ALLOWED_OPERATION_ITEM_STATUSES = {
    "completed", "partial", "failed", "blocked", "not_started", "unknown",
}
FS_CHANGE_PREFLIGHT_REASON_LABELS = {
    "target_changed": "目标目录已变化",
    "source_changed": "源对象或所在路径已变化",
    "name_conflict": "目标名称已被占用",
    "directory_not_empty": "待清理目录仍包含内容",
}
_ALLOWED_OPERATION_ITEM_REASONS = {
    "precondition_failed", "dependency_failed", "write_rejected",
    "verification_pending", "write_outcome_unknown", "execution_error",
    "audit_unavailable", "cancelled", *FS_CHANGE_PREFLIGHT_REASON_LABELS,
}
logger = logging.getLogger(__name__)


class OrganizeOperationQueueFullError(RuntimeError):
    """持久队列达到安全容量上限。"""


class OrganizeOperationAdmissionError(RuntimeError):
    """会话跟踪未与队列原子提交；必须透传，不可回退为受理成功。"""

    def __init__(self):
        super().__init__("后台任务跟踪未能可靠登记，本次未受理新任务；已有任务请先查询状态，勿重复提交")


class OrganizeOperationCancelled(RuntimeError):
    """持久任务收到协作式取消；当前 provider 写入尚未开始。"""

    operation_result: dict[str, Any]
    provider_write_not_started = True


class OrganizeOperationExpired(RuntimeError):
    """原执行期限已到；不得继续写入，不声称云端已受理操作被撤销。"""


def get_conn():
    return db.get_conn()


def now() -> str:
    return db.now()


def organize_operation_owner_digest(owner: str) -> str:
    return agent_job_owner_digest(owner)


def _secret() -> bytes:
    secret = (get_web_secret() or "")
    if not secret:
        raise ValueError("光鸭操作队列密钥不可用")
    return secret.encode("utf-8")


def _safe_job_id(value: object) -> str:
    job_id = str(value or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise ValueError("光鸭操作任务 ID 无效")
    return job_id


def _safe_kind(value: object) -> str:
    kind = str(value or "").strip()
    if kind not in _ALLOWED_KINDS:
        raise ValueError("光鸭操作任务类型无效")
    return kind


def _safe_text(value: object, *, limit: int = _MAX_TEXT) -> str:
    return " ".join(str(value or "").split())[:limit]


def _safe_json(value: object, *, field: str, max_bytes: int = _MAX_JSON_BYTES) -> str:
    if isinstance(value, str):
        raw = value
    else:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if len(raw.encode("utf-8")) > max_bytes:
        raise ValueError(f"{field}过大")
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field}无效") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{field}无效")
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _truncate_operation_label(value: str, limit: int) -> str:
    # 计入 JSON 转义成本；128 个双引号不能按 128 字节算，避免 400 项写回超限。
    if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) - 2 <= limit:
        return value
    units = [(char, len(json.dumps(char, ensure_ascii=False).encode("utf-8")) - 2) for char in value]
    marker = "..."
    remaining = limit - len(marker.encode("utf-8"))
    head, tail = [], []
    head_budget = remaining // 2
    for char, size in units:
        if size > head_budget:
            break
        head.append(char)
        head_budget -= size
    tail_budget = remaining - (remaining // 2 - head_budget)
    for char, size in reversed(units):
        if size > tail_budget:
            break
        tail.append(char)
        tail_budget -= size
    return "".join(head) + marker + "".join(reversed(tail))


def _sanitize_operation_item_label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = sanitize_resource_title(value, limit=600)
    return _truncate_operation_label(text, _MAX_OPERATION_LABEL_BYTES)


def _sanitize_operation_items(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    items: list[dict[str, Any]] = []
    for row in value[:_MAX_OPERATION_ITEMS]:
        if not isinstance(row, dict):
            continue
        position = row.get("position")
        op = row.get("operation")
        status = row.get("status")
        if (
            isinstance(position, bool)
            or not isinstance(position, int)
            or not 1 <= position <= _MAX_OPERATION_ITEMS
            or not isinstance(op, str)
            or op not in _ALLOWED_OPERATION_ITEM_OPS
            or not isinstance(status, str)
            or status not in _ALLOWED_OPERATION_ITEM_STATUSES
        ):
            continue

        completed_actions = row.get("completed_actions")
        if completed_actions is not None and not isinstance(completed_actions, list):
            continue
        if isinstance(completed_actions, list) and len(completed_actions) > 2:
            continue
        if isinstance(completed_actions, list) and any(
            not isinstance(action, str) or action not in _ALLOWED_OPERATION_ITEM_OPS
            for action in completed_actions
        ):
            continue

        item: dict[str, Any] = {
            "position": position,
            "operation": op,
            "status": status,
        }
        label = _sanitize_operation_item_label(row.get("label"))
        if label:
            item["label"] = label
        if isinstance(completed_actions, list):
            item["completed_actions"] = completed_actions
        reason = row.get("reason")
        if isinstance(reason, str) and reason in _ALLOWED_OPERATION_ITEM_REASONS:
            item["reason"] = reason
        items.append(item)
    return items


def sanitize_organize_operation_result(
    value: object, *, web_scrape_id: str = "", browser_file_change: bool = False,
) -> dict[str, Any]:
    """仅保留安全统计与有界、脱敏的逐项执行回执。"""
    if not isinstance(value, dict):
        return {}
    stats: dict[str, Any] = {}
    raw_stats = value.get("stats")
    if isinstance(raw_stats, dict):
        for key, raw in raw_stats.items():
            if str(key) not in _ALLOWED_RESULT_STATS or isinstance(raw, bool):
                continue
            if isinstance(raw, int):
                stats[str(key)] = max(0, raw)
            elif isinstance(raw, float):
                stats[str(key)] = max(0.0, round(raw, 3))
        handoff = raw_stats.get("strm")
        if isinstance(handoff, dict) and isinstance(handoff.get("ok"), bool):
            stats["strm"] = {
                key: handoff[key] for key in ("ok", "queued", "running", "skipped")
                if isinstance(handoff.get(key), bool)
            }
            if not handoff["ok"]:
                stats["strm"]["error"] = sanitize_public_text(handoff.get("error"), limit=300) or "STRM 联动未受理"

    result: dict[str, Any] = {}
    if isinstance(raw_stats, dict):
        result["stats"] = stats
    if "operation_items" in value:
        result["operation_items"] = _sanitize_operation_items(value["operation_items"])
    if browser_file_change:
        # 已登录的原会话可以读取项目的实际名称，保留合法的首尾空格。
        for key in ("operation", "target_dir_id", "name", "file_id"):
            if isinstance(value.get(key), str):
                result[key] = value[key][:1024]
        for key in ("ok", "is_dir"):
            if type(value.get(key)) is bool:
                result[key] = value[key]
        if type(value.get("audit_id")) is int:
            result["audit_id"] = value["audit_id"]
    if web_scrape_id and isinstance(value.get("directory"), str):
        log_ids = value.get("log_ids")
        result.update(
            preview_id=web_scrape_id,
            directory=_safe_text(value["directory"], limit=240),
            log_ids=[log_id for log_id in log_ids[:_MAX_OPERATION_ITEMS] if type(log_id) is int]
            if isinstance(log_ids, list) else [],
        )
        if isinstance(raw_stats, dict):
            pending_count = raw_stats.get("pending_confirmation", 0)
            if type(pending_count) is int:
                stats["pending_confirmation"] = max(0, pending_count)
            pending_files = raw_stats.get("pending_files")
            if isinstance(pending_files, list):
                stats["pending_files"] = [
                    {key: _safe_text(item.get(key), limit=240) for key in ("file_id", "name", "relative_dir", "reason")}
                    for item in pending_files[:10] if isinstance(item, dict)
                ]
            scan_errors = raw_stats.get("scan_errors")
            if isinstance(scan_errors, list):
                stats["scan_errors"] = [_safe_text(item, limit=240) for item in scan_errors[:32]]
    return result


def organize_operation_public_ref(job_id: str) -> str:
    safe_id = _safe_job_id(job_id)
    return "GY-" + "-".join(
        safe_id[index:index + 4].upper() for index in range(0, 32, 4)
    )


def organize_operation_job_id_from_public_ref(value: object) -> str:
    reference = str(value or "").strip().upper()
    if not re.fullmatch(r"GY-(?:[0-9A-F]{4}-){7}[0-9A-F]{4}", reference):
        raise ValueError("光鸭操作编号无效")
    return _safe_job_id(reference[3:].replace("-", "").casefold())


def organize_operation_dedupe_digest(owner_digest: str, value: object) -> str:
    normalized = str(value or "").strip()
    if not normalized or len(normalized) > 512:
        raise ValueError("光鸭操作去重键无效")
    return hmac.new(
        _secret(),
        b"mediaflux-organize-operation:v2\0"
        + owner_digest.encode("ascii")
        + b"\0"
        + normalized.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _payload_auth(*, job_id: str, owner_digest: str, job_kind: str, payload_json: str) -> str:
    return hmac.new(
        _secret(),
        b"mediaflux-organize-operation-payload:v1\0"
        + job_id.encode("ascii")
        + b"\0"
        + owner_digest.encode("ascii")
        + b"\0"
        + job_kind.encode("ascii")
        + b"\0"
        + payload_json.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_organize_operation_payload(row: dict[str, Any] | sqlite3.Row) -> bool:
    try:
        expected = _payload_auth(
            job_id=_safe_job_id(row["job_id"]),
            owner_digest=str(row["owner_digest"] or ""),
            job_kind=_safe_kind(row["job_kind"]),
            payload_json=str(row["payload_json"] or "{}"),
        )
        actual = str(row["payload_auth"] or "")
    except (KeyError, TypeError, ValueError, IndexError):
        return False
    return bool(actual) and hmac.compare_digest(actual, expected)


def _cloud_plan_job_payload(
    row: dict[str, Any] | sqlite3.Row,
) -> dict[str, Any] | None:
    job_kind = _safe_kind(row["job_kind"])
    if job_kind != "agent_guangya_fs_change":
        return None
    if not verify_organize_operation_payload(row):
        raise ValueError("光鸭云盘任务参数完整性校验失败")
    try:
        payload = json.loads(str(row["payload_json"] or "{}"))
    except (TypeError, ValueError) as exc:
        raise ValueError("光鸭云盘任务参数损坏") from exc
    if (
        not isinstance(payload, dict)
        or not hmac.compare_digest(
            str(payload.get("owner_digest") or ""),
            str(row["owner_digest"] or ""),
        )
    ):
        raise ValueError("光鸭云盘任务身份参数损坏")
    if payload.get("version") == BROWSER_FS_CHANGE_VERSION:
        return payload
    if (
        payload.get("version") != 1
        or not re.fullmatch(r"[0-9a-f]{32}", str(payload.get("plan_id") or ""))
        or not re.fullmatch(r"[0-9a-f]{64}", str(payload.get("plan_fingerprint") or ""))
    ):
        raise ValueError("光鸭云盘任务身份参数损坏")
    return payload


def _bind_fs_change_plan_to_job(row: dict[str, Any] | sqlite3.Row) -> None:
    """在任务事务提交前，把通用 FS 计划绑定到数据库生成的 job_id。"""
    if str(row["job_kind"] or "") != "agent_guangya_fs_change":
        return
    payload = _cloud_plan_job_payload(row)
    assert payload is not None
    if payload.get("version") == BROWSER_FS_CHANGE_VERSION:
        return
    from app.modules.guangya_fs_change import bind_fs_change_plan_job

    bind_fs_change_plan_job(
        str(payload.get("plan_id") or ""),
        owner_digest=str(row["owner_digest"] or ""),
        expected_fingerprint=str(payload.get("plan_fingerprint") or ""),
        job_id=str(row["job_id"] or ""),
        queue_until_epoch=float(row["expires_at"] or 0),
    )


def checkpoint_browser_copy(
    job_id: str, *, lease_generation: int, task_id: str, item: dict[str, Any],
) -> None:
    """原 Provider 复制号及源快照与当前执行租约一起落盘。"""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=? AND status='running' "
            "AND lease_generation=? AND purged_at IS NULL",
            (_safe_job_id(job_id), lease_generation),
        ).fetchone()
        payload = _cloud_plan_job_payload(row) if row is not None else None
        if (not payload or payload.get("version") != BROWSER_FS_CHANGE_VERSION
                or payload.get("operation") != "copy" or "copy_checkpoint" in payload):
            raise OrganizeOperationAdmissionError()
        payload["copy_checkpoint"] = {"task_id": task_id, "item": item}
        raw = _safe_json(payload, field="光鸭复制核验参数")
        auth = _payload_auth(
            job_id=job_id, owner_digest=row["owner_digest"], job_kind=row["job_kind"], payload_json=raw,
        )
        conn.execute(
            "UPDATE organize_operation_jobs SET payload_json=?,payload_auth=? WHERE job_id=?",
            (raw, auth, job_id),
        )


def _sync_cloud_plan_terminal(
    row: dict[str, Any] | sqlite3.Row,
    *,
    status: str,
    result: dict[str, Any] | None = None,
    error_code: str = "",
) -> None:
    """复用唯一云盘计划终态路径；失败不得回滚真实队列终态。"""
    try:
        job_kind = _safe_kind(row["job_kind"])
        payload = _cloud_plan_job_payload(row)
        if payload is None:
            return
        if job_kind == "agent_guangya_fs_change" and payload.get("version") == 1:
            from app.modules.guangya_fs_change import finalize_fs_change_plan_job

            stats = result.get("stats") if isinstance(result, dict) else {}
            finalize_fs_change_plan_job(
                str(payload["plan_id"]),
                expected_fingerprint=str(payload["plan_fingerprint"]),
                job_id=str(row["job_id"] or ""),
                queue_status=status,
                audit_failures=(
                    max(0, int(stats.get("audit_failures") or 0))
                    if isinstance(stats, dict)
                    else 0
                ),
                error_code=error_code,
            )
    except Exception as exc:  # noqa: BLE001 - SQLite 终态仍是权威恢复边界
        logger.warning(
            "同步光鸭文件变更计划终态失败 job=%s status=%s type=%s",
            str(row["job_id"] or ""),
            status,
            type(exc).__name__,
        )


def _expire_pending(conn: sqlite3.Connection, current_epoch: float) -> int:
    timestamp = now()
    expired_rows = conn.execute(
        "SELECT * FROM organize_operation_jobs WHERE status='pending' AND expires_at<=?",
        (float(current_epoch),),
    ).fetchall()
    changed = 0
    for row in expired_rows:
        copy_pending = _has_unsettled_copy(row)
        status = "manual_review" if copy_pending else "cancelled"
        code = _PROVIDER_COPY_EXPIRED_CODE if copy_pending else "QueueExpired"
        error = _PROVIDER_COPY_EXPIRED_ERROR if copy_pending else "排队确认已过期，请重新预检"
        updated = conn.execute(
            "UPDATE organize_operation_jobs SET status=?,reference=CASE WHEN ? THEN '' ELSE reference END,payload_json='{}',"
            "payload_auth='',error_code=?,error=?,finished_at=COALESCE(finished_at,?),updated_at=? "
            "WHERE job_id=? AND status='pending' AND expires_at<=?",
            (status, copy_pending, code, error, timestamp, timestamp, str(row["job_id"]), float(current_epoch)),
        )
        if updated.rowcount == 1:
            changed += 1
            _sync_cloud_plan_terminal(row, status=status, error_code=code)
    conn.execute(
        "DELETE FROM organize_operation_jobs WHERE purged_at IS NOT NULL "
        "AND status<>'running'"
    )
    return changed


def _delete_job_rows(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> None:
    if rows:
        conn.executemany(
            "DELETE FROM organize_operation_jobs WHERE job_id=?",
            [(str(row["job_id"]),) for row in rows],
        )


def _trim_terminal_history(conn: sqlite3.Connection, owner_digest: str) -> None:
    """限制终态任务历史，避免长期运行后数据库无界增长。"""
    current = datetime.now()
    terminal_cutoff = (
        current - timedelta(seconds=_TERMINAL_RETENTION_SECONDS)
    ).strftime("%Y-%m-%d %H:%M:%S.%f")
    manual_cutoff = (
        current - timedelta(seconds=_MANUAL_REVIEW_RETENTION_SECONDS)
    ).strftime("%Y-%m-%d %H:%M:%S.%f")
    conn.execute(
        "DELETE FROM organize_operation_jobs WHERE status IN "
        "('completed','partial','failed','cancelled') AND updated_at<?",
        (terminal_cutoff,),
    )
    conn.execute(
        "DELETE FROM organize_operation_jobs WHERE status='manual_review' AND updated_at<?",
        (manual_cutoff,),
    )

    # 结果未知记录不会被普通成功历史挤掉，但自身也有独立全局上限与保留期。
    _delete_job_rows(conn, conn.execute(
        "SELECT job_id FROM organize_operation_jobs WHERE status='manual_review' "
        "ORDER BY updated_at DESC,job_id DESC LIMIT -1 OFFSET ?",
        (_MAX_MANUAL_REVIEW_HISTORY_GLOBAL,),
    ).fetchall())
    _delete_job_rows(conn, conn.execute(
        "SELECT job_id FROM organize_operation_jobs WHERE owner_digest=? "
        "AND status IN ('completed','partial','failed','cancelled') "
        "ORDER BY updated_at DESC,job_id DESC LIMIT -1 OFFSET ?",
        (owner_digest, _MAX_TERMINAL_HISTORY_PER_OWNER),
    ).fetchall())
    _delete_job_rows(conn, conn.execute(
        "SELECT job_id FROM organize_operation_jobs WHERE status IN "
        "('completed','partial','failed','cancelled') "
        "ORDER BY updated_at DESC,job_id DESC LIMIT -1 OFFSET ?",
        (_MAX_TERMINAL_HISTORY_GLOBAL,),
    ).fetchall())


def enqueue_organize_operation_job(
    *,
    job_kind: str,
    owner: str,
    operation: str,
    reference: str,
    payload: dict[str, Any],
    dedupe_key: str,
    job_id: str | None = None,
    ttl_seconds: int = _DEFAULT_TTL_SECONDS,
    on_admitted: Callable[[sqlite3.Connection, sqlite3.Row, bool], None] | None = None,
) -> tuple[sqlite3.Row, bool]:
    """幂等入队；同步准入回调与任务同事务，失败不启动 worker。"""
    safe_kind = _safe_kind(job_kind)
    owner_digest = organize_operation_owner_digest(owner)
    safe_id = _safe_job_id(job_id or uuid.uuid4().hex)
    safe_operation = _safe_text(operation or "操作", limit=80) or "操作"
    safe_reference = _safe_text(reference, limit=240)
    payload_to_store = dict(payload)
    if safe_kind == "agent_guangya_fs_change":
        # job_id 必须进入签名后的私有 payload，使执行器能够对计划状态做
        # queued(job_id) -> running(job_id) 的 CAS，而不是只靠易竞态的文件状态。
        payload_to_store["job_id"] = safe_id
    browser_file_change = (
        safe_kind == "agent_guangya_fs_change"
        and payload_to_store.get("version") == BROWSER_FS_CHANGE_VERSION
    )
    # 目录检查最多接受两万项。逐文件规格随原任务保留，沿用单行事务和原有签名。
    max_payload_bytes = _MAX_FROZEN_DIRECTORY_SCRAPE_BYTES if (
        safe_kind == "directory_scrape" and payload_to_store.get("version") == FROZEN_DIRECTORY_SCRAPE_VERSION
    ) else _MAX_JSON_BYTES
    safe_payload = _safe_json(payload_to_store, field="光鸭操作任务参数", max_bytes=max_payload_bytes)
    digest = organize_operation_dedupe_digest(owner_digest, dedupe_key)
    auth = _payload_auth(
        job_id=safe_id,
        owner_digest=owner_digest,
        job_kind=safe_kind,
        payload_json=safe_payload,
    )
    lifetime = max(60, min(ttl_seconds, 86_400))
    current_epoch = time.time()
    expires_at = current_epoch + lifetime
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_pending(conn, current_epoch)
        existing = _find_browser_file_job(
            conn, owner_digest, digest, safe_id,
        ) if browser_file_change else conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE owner_digest=? "
            "AND dedupe_digest=? AND status IN ('pending','running') "
            "ORDER BY created_at,job_id LIMIT 1",
            (owner_digest, digest),
        ).fetchone()
        replayed = existing is not None
        if existing is None:
            owner_active = conn.execute(
                "SELECT COUNT(*) AS total FROM organize_operation_jobs "
                "WHERE owner_digest=? AND status IN ('pending','running')",
                (owner_digest,),
            ).fetchone()
            if int(owner_active["total"] or 0) >= _MAX_ACTIVE_PER_OWNER:
                raise OrganizeOperationQueueFullError("当前会话的光鸭操作排队已满")
            global_active = conn.execute(
                "SELECT COUNT(*) AS total FROM organize_operation_jobs "
                "WHERE status IN ('pending','running')"
            ).fetchone()
            if int(global_active["total"] or 0) >= _MAX_ACTIVE_GLOBAL:
                raise OrganizeOperationQueueFullError("光鸭操作队列已满")
            try:
                conn.execute(
                    "INSERT INTO organize_operation_jobs("
                    "job_id,job_kind,owner_digest,operation,reference,payload_json,payload_auth,"
                    "dedupe_digest,status,lease_generation,result_json,error_code,error,"
                    "cancel_requested,expires_at,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,'pending',0,'{}','','',0,?,?,?)",
                    (
                        safe_id, safe_kind, owner_digest, safe_operation, safe_reference,
                        safe_payload, auth, digest, expires_at, timestamp, timestamp,
                    ),
                )
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    "SELECT * FROM organize_operation_jobs WHERE owner_digest=? "
                    "AND dedupe_digest=? AND status IN ('pending','running') "
                    "ORDER BY created_at,job_id LIMIT 1",
                    (owner_digest, digest),
                ).fetchone()
                if existing is None:
                    raise
                replayed = True
        if not replayed:
            _trim_terminal_history(conn, owner_digest)
        row = existing if existing is not None else conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=?", (safe_id,)
        ).fetchone()
        if row is None:
            raise sqlite3.DatabaseError("光鸭操作任务写入后不可见")
        if on_admitted is not None:
            try:
                on_admitted(conn, row, replayed)
            except Exception as exc:
                raise OrganizeOperationAdmissionError() from exc
        if not browser_file_change:
            _bind_fs_change_plan_to_job(row)
        return row, replayed


def _find_browser_file_job(conn, owner_digest: str, dedupe_digest: str, job_id: str | None):
    if job_id:
        row = conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=? AND owner_digest=? AND purged_at IS NULL",
            (job_id, owner_digest),
        ).fetchone()
        if row is not None:
            if row["job_kind"] != "agent_guangya_fs_change" or row["dedupe_digest"] != dedupe_digest:
                raise OrganizeOperationAdmissionError()
            return row
    # 同一对象的未决写入即使已冷启动也继续返回同一回执，避免重发复制/移动。
    return conn.execute(
        "SELECT * FROM organize_operation_jobs WHERE owner_digest=? AND dedupe_digest=? "
        "AND job_kind='agent_guangya_fs_change' AND purged_at IS NULL "
        "AND status IN ('pending','running','manual_review') ORDER BY created_at DESC LIMIT 1",
        (owner_digest, dedupe_digest),
    ).fetchone()


def find_browser_file_job(*, owner: str, dedupe_key: str, job_id: str | None):
    owner_digest = organize_operation_owner_digest(owner)
    with get_conn() as conn:
        return _find_browser_file_job(
            conn, owner_digest, organize_operation_dedupe_digest(owner_digest, dedupe_key), job_id,
        )


def get_organize_operation_job(job_id: str) -> sqlite3.Row | None:
    safe_id = _safe_job_id(job_id)
    try:
        with get_conn() as conn:
            return conn.execute(
                "SELECT * FROM organize_operation_jobs WHERE job_id=?", (safe_id,)
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).casefold():
            return None
        raise


def get_organize_operation_job_for_owner(job_id: str, owner: str) -> sqlite3.Row | None:
    safe_id = _safe_job_id(job_id)
    owner_digest = organize_operation_owner_digest(owner)
    try:
        with get_conn() as conn:
            return conn.execute(
                "SELECT * FROM organize_operation_jobs WHERE job_id=? AND owner_digest=?",
                (safe_id, owner_digest),
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).casefold():
            return None
        raise


def claim_organize_operation_job(job_id: str | None = None) -> sqlite3.Row | None:
    safe_id = _safe_job_id(job_id) if job_id else ""
    timestamp = now()
    current_epoch = time.time()
    ready_cutoff = datetime.fromtimestamp(
        current_epoch - CLOUD_COPY_POLL_SECONDS
    ).astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_pending(conn, current_epoch)
        row = conn.execute(
            "SELECT job_id FROM organize_operation_jobs WHERE status='pending' "
            "AND expires_at>? AND (COALESCE(error_code,'')<>? OR updated_at<=?) "
            "ORDER BY created_at,job_id LIMIT 1",
            (current_epoch, CLOUD_COPY_PENDING_CODE, ready_cutoff),
        ).fetchone()
        if row is None:
            return None
        selected = str(row["job_id"])
        if safe_id and selected != safe_id:
            return None
        cur = conn.execute(
            "UPDATE organize_operation_jobs SET status='running',"
            "lease_generation=lease_generation+1,started_at=COALESCE(started_at,?),"
            "updated_at=? WHERE job_id=? AND status='pending' AND expires_at>? "
            "AND (COALESCE(error_code,'')<>? OR updated_at<=?)",
            (
                timestamp, timestamp, selected, current_epoch,
                CLOUD_COPY_PENDING_CODE, ready_cutoff,
            ),
        )
        if cur.rowcount != 1:
            return None
        return conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=?", (selected,)
        ).fetchone()


def defer_organize_operation_job(
    job_id: str,
    *,
    expected_lease_generation: int,
    result: dict[str, Any] | None = None,
) -> bool:
    """安全地把已提交云端复制、仍需轮询的计划放回延后领取队列。"""
    safe_id = _safe_job_id(job_id)
    generation = max(0, expected_lease_generation)
    safe_result = sanitize_organize_operation_result(result or {})
    safe_result_json = _safe_json(safe_result, field="光鸭操作任务结果", max_bytes=_MAX_RESULT_JSON_BYTES)
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=? "
            "AND status='running' AND lease_generation=?",
            (safe_id, generation),
        ).fetchone()
        if (
            row is None
            or str(row["job_kind"] or "") != "agent_guangya_fs_change"
            or bool(row["cancel_requested"])
            or row["purged_at"] is not None
            or float(row["expires_at"] or 0) <= time.time()
        ):
            return False
        if not _fs_job_recovery(row)["resumable"]:
            return False

        current_epoch = time.time()
        if float(row["expires_at"] or 0) <= current_epoch:
            return False
        timestamp = datetime.fromtimestamp(current_epoch).astimezone().strftime(
            "%Y-%m-%d %H:%M:%S.%f"
        )
        cur = conn.execute(
            "UPDATE organize_operation_jobs SET status='pending',result_json=?,"
            "error_code=?,error='',finished_at=NULL,updated_at=? "
            "WHERE job_id=? AND status='running' AND lease_generation=? "
            "AND job_kind='agent_guangya_fs_change' AND cancel_requested=0 "
            "AND purged_at IS NULL AND expires_at>?",
            (
                safe_result_json, CLOUD_COPY_PENDING_CODE, timestamp, safe_id,
                generation, current_epoch,
            ),
        )
        return cur.rowcount == 1


def _fs_job_recovery(row: sqlite3.Row) -> dict[str, Any]:
    """数据库事务内仅读计划/阶段日志；不能从临时队列错误码推断复制是否结束。"""
    try:
        if not verify_organize_operation_payload(row):
            raise ValueError("invalid operation payload")
        payload = _cloud_plan_job_payload(row)
        if payload is None:
            raise ValueError("missing operation payload")
        if payload.get("version") == BROWSER_FS_CHANGE_VERSION:
            copy_in_flight = payload.get("operation") == "copy" and bool(row["started_at"])
            return {"resumable": bool(copy_in_flight and payload.get("copy_checkpoint")), "copy_in_flight": copy_in_flight}
        from app.modules.guangya_fs_change import inspect_fs_change_plan_recovery
        return inspect_fs_change_plan_recovery(
            payload, job_id=str(row["job_id"]),
            owner_digest=str(row["owner_digest"]),
            lease_generation=int(row["lease_generation"]),
        )
    except Exception:  # noqa: BLE001 - 失去检查点不能等同于复制尚未发起。
        return {"resumable": False, "copy_in_flight": None}


def _has_unsettled_copy(row: sqlite3.Row) -> bool:
    """取消与过期共用复制事实；队列 marker 不是唯一的已受理凭据。"""
    active = None
    if str(row["job_kind"] or "") == "agent_guangya_fs_change":
        active = _fs_job_recovery(row)["copy_in_flight"]
        if active is True or (active is None and row["started_at"]):
            return True
    return active is None and str(row["error_code"] or "") == CLOUD_COPY_PENDING_CODE


def request_cancel_organize_operation_job(
    job_id: str,
    *,
    owner: str,
    expected_lease_generation: int,
) -> tuple[sqlite3.Row | None, str]:
    """Owner 与 lease CAS 保护的协作取消；不终止已受理的云端复制。"""
    safe_id = _safe_job_id(job_id)
    owner_digest = organize_operation_owner_digest(owner)
    generation = max(0, expected_lease_generation)
    timestamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=? AND owner_digest=?",
            (safe_id, owner_digest),
        ).fetchone()
        if row is None or row["purged_at"] is not None:
            return None, "not_found"
        if int(row["lease_generation"] or 0) != generation:
            return row, "stale"

        status = str(row["status"] or "").strip().casefold()
        if status in _TERMINAL_STATUSES:
            return row, "terminal"
        if status not in {"pending", "running"}:
            return row, "stale"
        if _has_unsettled_copy(row):
            return row, "uncancellable"

        if status == "pending":
            cur = conn.execute(
                "UPDATE organize_operation_jobs SET status='cancelled',cancel_requested=1,"
                "reference='',payload_json='{}',payload_auth='',error_code='UserCancelled',"
                "error='任务已取消',finished_at=?,updated_at=? "
                "WHERE job_id=? AND owner_digest=? AND status='pending' "
                "AND lease_generation=? AND purged_at IS NULL",
                (timestamp, timestamp, safe_id, owner_digest, generation),
            )
            if cur.rowcount != 1:
                return None, "stale"
            _sync_cloud_plan_terminal(row, status="cancelled", error_code="UserCancelled")
            _trim_terminal_history(conn, owner_digest)
            outcome = "cancelled"
        elif bool(row["cancel_requested"]):
            outcome = "requested"
        else:
            cur = conn.execute(
                "UPDATE organize_operation_jobs SET cancel_requested=1,updated_at=? "
                "WHERE job_id=? AND owner_digest=? AND status='running' "
                "AND lease_generation=? AND cancel_requested=0 AND purged_at IS NULL",
                (timestamp, safe_id, owner_digest, generation),
            )
            if cur.rowcount != 1:
                return None, "stale"
            outcome = "requested"

        updated = conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=? AND owner_digest=?",
            (safe_id, owner_digest),
        ).fetchone()
        return updated, outcome


def is_organize_operation_cancel_requested(
    job_id: str, *, expected_lease_generation: int
) -> bool:
    safe_id = _safe_job_id(job_id)
    with get_conn() as conn:
        row = conn.execute(
            "SELECT cancel_requested,status,lease_generation FROM organize_operation_jobs "
            "WHERE job_id=?",
            (safe_id,),
        ).fetchone()
    if row is None:
        return True
    return (
        bool(row["cancel_requested"])
        or str(row["status"] or "") != "running"
        or int(row["lease_generation"] or 0) != max(0, expected_lease_generation)
    )


def finish_organize_operation_job(
    job_id: str,
    *,
    expected_lease_generation: int,
    status: str,
    result: dict[str, Any] | None = None,
    error_code: str = "",
    error: str = "",
) -> bool:
    safe_id = _safe_job_id(job_id)
    safe_status = (status or "").strip().lower()
    if safe_status not in _TERMINAL_STATUSES:
        raise ValueError("光鸭操作任务终态无效")
    safe_error_code = re.sub(r"[^A-Za-z0-9_.-]", "", (error_code or ""))[:80]
    safe_error = _safe_text(error, limit=500)
    timestamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=? "
            "AND status='running' AND lease_generation=?",
            (safe_id, max(0, expected_lease_generation)),
        ).fetchone()
        if row is None:
            return False
        try:
            payload = _cloud_plan_job_payload(row)
        except (TypeError, ValueError):
            payload = None  # 破损参数仍可结算为失败回执。
        safe_result_payload = sanitize_organize_operation_result(
            result or {}, web_scrape_id=safe_id if row["job_kind"] == "directory_scrape" else "",
            browser_file_change=(payload or {}).get("version") == BROWSER_FS_CHANGE_VERSION,
        )
        safe_result = _safe_json(
            safe_result_payload, field="光鸭操作任务结果", max_bytes=_MAX_RESULT_JSON_BYTES,
        )
        cur = conn.execute(
            "UPDATE organize_operation_jobs SET status=?,reference='',payload_json='{}',payload_auth='',"
            "result_json=?,error_code=?,error=?,finished_at=?,updated_at=? "
            "WHERE job_id=? AND status='running' AND lease_generation=?",
            (
                safe_status, safe_result, safe_error_code, safe_error, timestamp,
                timestamp, safe_id, max(0, expected_lease_generation),
            ),
        )
        if cur.rowcount != 1:
            return False
        _sync_cloud_plan_terminal(
            row,
            status=safe_status,
            result=safe_result_payload,
            error_code=safe_error_code,
        )
        if row["purged_at"] is not None:
            conn.execute("DELETE FROM organize_operation_jobs WHERE job_id=?", (safe_id,))
        else:
            _trim_terminal_history(conn, str(row["owner_digest"] or ""))
        return True


def fail_pending_organize_operation_job(
    job_id: str, *, error_code: str, error: str
) -> bool:
    """线程尚未启动时把 pending 任务原子收束为失败。"""
    safe_id = _safe_job_id(job_id)
    timestamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM organize_operation_jobs WHERE job_id=? AND status='pending'",
            (safe_id,),
        ).fetchone()
        if row is None:
            return False
        safe_error_code = re.sub(
            r"[^A-Za-z0-9_.-]", "", (error_code or "")
        )[:80]
        cur = conn.execute(
            "UPDATE organize_operation_jobs SET status='failed',reference='',payload_json='{}',"
            "payload_auth='',error_code=?,error=?,finished_at=?,updated_at=? "
            "WHERE job_id=? AND status='pending'",
            (
                safe_error_code,
                _safe_text(error, limit=500), timestamp, timestamp, safe_id,
            ),
        )
        if cur.rowcount == 1:
            _sync_cloud_plan_terminal(
                row,
                status="failed",
                error_code=safe_error_code,
            )
        return cur.rowcount == 1


def count_running_organize_operation_jobs() -> int:
    try:
        with get_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total FROM organize_operation_jobs WHERE status='running'"
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).casefold():
            return 0
        raise
    return int(row["total"] or 0) if row is not None else 0


def recover_orphaned_organize_operation_jobs() -> int:
    """调用方已持有跨进程整理锁时，收束失去执行者的 running 任务。"""
    timestamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cloud_rows = conn.execute(
            "SELECT * FROM organize_operation_jobs "
            "WHERE status='running' AND job_kind IN "
            "('agent_guangya_rename','agent_guangya_fs_change')"
        ).fetchall()
        cancelled = conn.execute(
            "UPDATE organize_operation_jobs SET status='cancelled',lease_generation=lease_generation+1,"
            "reference='',payload_json='{}',payload_auth='',error_code='PrivacyPurgeCancelled',"
            "error='',finished_at=COALESCE(finished_at,?),updated_at=? "
            "WHERE status='running' AND cancel_requested=1",
            (timestamp, timestamp),
        )

        resumed_job_ids: set[str] = set()
        for row in cloud_rows:
            if (
                str(row["job_kind"] or "") != "agent_guangya_fs_change"
                or bool(row["cancel_requested"])
                or row["purged_at"] is not None
                or not verify_organize_operation_payload(row)
            ):
                continue
            recovery = _fs_job_recovery(row)
            if not recovery["resumable"]:
                continue
            resume_checked_at = time.time()
            if recovery.get("terminal"):
                # 原计划已有签名终态，即使执行期限已过也能只读补回回执。
                result = _safe_json(
                    sanitize_organize_operation_result(recovery["result"]),
                    field="光鸭操作任务结果", max_bytes=_MAX_RESULT_JSON_BYTES,
                )
                conn.execute(
                    "UPDATE organize_operation_jobs SET status=?,lease_generation=lease_generation+1,"
                    "reference='',payload_json='{}',payload_auth='',result_json=?,error_code='',error='',"
                    "finished_at=?,updated_at=? WHERE job_id=?",
                    (recovery["terminal"], result, timestamp, timestamp, row["job_id"]),
                )
                resumed_job_ids.add(str(row["job_id"]))
                _trim_terminal_history(conn, str(row["owner_digest"]))
                continue
            cur = conn.execute(
                "UPDATE organize_operation_jobs SET status='pending',"
                "lease_generation=lease_generation+1,error_code=CASE WHEN error_code=? THEN error_code ELSE 'WorkerInterruptedResume' END,"
                "error='',updated_at=? WHERE job_id=? AND status='running' "
                "AND cancel_requested=0 AND purged_at IS NULL AND expires_at>?",
                (CLOUD_COPY_PENDING_CODE, timestamp, str(row["job_id"]), resume_checked_at),
            )
            if cur.rowcount == 1:
                resumed_job_ids.add(str(row["job_id"]))

        reviewed = conn.execute(
            "UPDATE organize_operation_jobs SET status='manual_review',"
            "lease_generation=lease_generation+1,reference='',payload_json='{}',payload_auth='',"
            "error_code='WorkerExitedUnknownOutcome',"
            "error=CASE WHEN COALESCE(error,'')='' THEN "
            "'执行进程已退出，远端结果未知；请核对目标目录，勿直接重试' "
            "ELSE error END,finished_at=COALESCE(finished_at,?),updated_at=? "
            "WHERE status='running'",
            (timestamp, timestamp),
        )
        for row in cloud_rows:
            job_id = str(row["job_id"])
            if job_id in resumed_job_ids:
                continue
            cancelled_by_request = bool(row["cancel_requested"])
            _sync_cloud_plan_terminal(
                row,
                status="cancelled" if cancelled_by_request else "manual_review",
                error_code=(
                    "PrivacyPurgeCancelled"
                    if cancelled_by_request
                    else "WorkerExitedUnknownOutcome"
                ),
            )
        conn.execute(
            "DELETE FROM organize_operation_jobs WHERE purged_at IS NOT NULL "
            "AND status<>'running'"
        )
        return (
            max(0, (cancelled.rowcount or 0))
            + len(resumed_job_ids)
            + max(0, (reviewed.rowcount or 0))
        )


def count_pending_organize_operation_jobs() -> int:
    try:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            _expire_pending(conn, time.time())
            row = conn.execute(
                "SELECT COUNT(*) AS total FROM organize_operation_jobs WHERE status='pending'"
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).casefold():
            return 0
        raise
    return int(row["total"] or 0) if row is not None else 0


def list_pending_organize_operation_jobs(
    *, limit: int = 64, ready_only: bool = False
) -> list[sqlite3.Row]:
    safe_limit = max(1, min(limit, 64))
    try:
        with get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current_epoch = time.time()
            _expire_pending(conn, current_epoch)
            ready_filter = ""
            params: tuple[object, ...] = (safe_limit,)
            if ready_only:
                ready_cutoff = datetime.fromtimestamp(
                    current_epoch - CLOUD_COPY_POLL_SECONDS
                ).astimezone().strftime("%Y-%m-%d %H:%M:%S.%f")
                ready_filter = (
                    "AND expires_at>? "
                    "AND (COALESCE(error_code,'')<>? OR updated_at<=?) "
                )
                params = (
                    current_epoch, CLOUD_COPY_PENDING_CODE, ready_cutoff, safe_limit
                )
            return conn.execute(
                "SELECT * FROM organize_operation_jobs WHERE status='pending' "
                + ready_filter
                + "ORDER BY created_at,job_id LIMIT ?",
                params,
            ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).casefold():
            return []
        raise


def organize_operation_queue_position(job_id: str) -> int:
    safe_id = _safe_job_id(job_id)
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_pending(conn, time.time())
        row = conn.execute(
            "SELECT created_at FROM organize_operation_jobs "
            "WHERE job_id=? AND status='pending'", (safe_id,)
        ).fetchone()
        if row is None:
            return 0
        count = conn.execute(
            "SELECT COUNT(*) AS total FROM organize_operation_jobs "
            "WHERE status='pending' AND (created_at<? OR (created_at=? AND job_id<=?))",
            (str(row["created_at"]), str(row["created_at"]), safe_id),
        ).fetchone()
    return int(count["total"] or 0) if count is not None else 0
