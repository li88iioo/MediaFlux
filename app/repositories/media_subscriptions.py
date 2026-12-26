"""媒体订阅、候选资源与下载准入仓储。"""
from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections.abc import Callable, Collection, Mapping
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Iterable, Literal, TypedDict

from app.logger import redact_sensitive_text
from app.repositories.download_requests import (
    ACTIVE_MEDIA_ADMISSIONS_SQL as _ACTIVE_DOWNLOAD_ADMISSION_STATES,
    POSTPROCESS_REVIEW_STATES,
    download_organize_was_skipped,
    download_target_backends,
    download_target_unsettled_sql,
    download_postprocess_failure,
    download_postprocess_issues,
    download_request_review_stages,
    list_media_download_owners,
)
from app import database as db

if TYPE_CHECKING:
    pass


MEDIA_SUBSCRIPTION_DEFAULTS: Mapping[str, Any] = MappingProxyType({
    "provider": "tmdb",
    "media_type": "tv",
    "enabled": True,
    "monitor_mode": "missing",
    "seasons": (),
    "include_specials": False,
    "action": "confirm",
    "download_target": "guangya",
    "sites": (),
    "check_interval_minutes": 4320,
})


def get_conn():
    return db.get_conn()


def now() -> str:
    return db.now()


def _json(value: Any, fallback: Any) -> str:
    payload = fallback if value is None else value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _next_check(interval_minutes: int, *, base: str | None = None) -> str:
    if base:
        try:
            start = datetime.strptime(base, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            start = datetime.now()
    else:
        start = datetime.now()
    return (start + timedelta(minutes=max(5, min((interval_minutes or 60), 10080)))).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


class MediaSubscriptionError(ValueError):
    """可安全返回给 Web 的订阅业务错误。"""

    execution_started = False

    def __init__(
        self, message: str, *, status_code: int = 400, code: str = "invalid",
        can_try_next_candidate: bool = False,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.can_try_next_candidate = can_try_next_candidate


def normalize_subscription_interval(value: Any) -> int:
    if value in (None, ""):
        value = MEDIA_SUBSCRIPTION_DEFAULTS["check_interval_minutes"]
    if isinstance(value, bool):
        raise MediaSubscriptionError("检查间隔必须是整数")
    try:
        interval = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise MediaSubscriptionError("检查间隔必须是整数") from exc
    if not isinstance(value, str) and value != interval:
        raise MediaSubscriptionError("检查间隔必须是整数")
    if not 5 <= interval <= 10080:
        raise MediaSubscriptionError("检查间隔必须在 5 到 10080 分钟之间")
    return interval


def normalize_subscription_seasons(values: Any) -> list[int]:
    if values in (None, ""):
        return []
    if not isinstance(values, (list, tuple, set)):
        raise MediaSubscriptionError("季度必须是数组")
    seasons: set[int] = set()
    for raw in values:
        if isinstance(raw, bool):
            raise MediaSubscriptionError("季度包含无效值")
        try:
            season = int(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise MediaSubscriptionError("季度包含无效值") from exc
        if not isinstance(raw, str) and raw != season:
            raise MediaSubscriptionError("季度必须是整数")
        if not 0 <= season <= 100:
            raise MediaSubscriptionError("季度必须在 0 到 100 之间")
        seasons.add(season)
    return sorted(seasons)


def validate_subscription_scope(
    media_type: str, monitor_mode: str, seasons: list[int], include_specials: bool,
) -> None:
    if media_type == "movie" and (seasons or include_specials or monitor_mode == "selected"):
        raise MediaSubscriptionError("电影订阅不支持季度或特典筛选")
    if monitor_mode == "selected" and not seasons:
        raise MediaSubscriptionError("按季度订阅时至少选择一个季度")


def add_media_subscription(
    *,
    provider: str,
    external_id: str,
    tmdb_id: str,
    media_type: str,
    title: str,
    original_title: str = "",
    year: str = "",
    poster_key: str = "",
    enabled: bool = MEDIA_SUBSCRIPTION_DEFAULTS["enabled"],
    monitor_mode: str = MEDIA_SUBSCRIPTION_DEFAULTS["monitor_mode"],
    seasons: Iterable[int] | None = None,
    include_specials: bool = MEDIA_SUBSCRIPTION_DEFAULTS["include_specials"],
    action: str = MEDIA_SUBSCRIPTION_DEFAULTS["action"],
    download_target: str = MEDIA_SUBSCRIPTION_DEFAULTS["download_target"],
    sites: Iterable[str] | None = None,
    check_interval_minutes: int = MEDIA_SUBSCRIPTION_DEFAULTS["check_interval_minutes"],
) -> int:
    stamp = now()
    interval = max(5, min((check_interval_minutes or MEDIA_SUBSCRIPTION_DEFAULTS["check_interval_minutes"]), 10080))
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO media_subscriptions("
            "provider,external_id,tmdb_id,media_type,title,original_title,year,poster_key,"
            "enabled,monitor_mode,seasons_json,include_specials,action,download_target,sites_json,"
            "check_interval_minutes,next_check_at,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                provider, external_id, tmdb_id, media_type, title, original_title, year, poster_key,
                int(enabled), monitor_mode, _json(list(seasons or []), []),
                int(include_specials), action, download_target, _json(list(sites or []), []),
                interval, stamp, stamp, stamp,
            ),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid


def media_subscription_identity_snapshot(conn: Any, tmdb_id: str, media_type: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id,enabled,status,revision,deleted_at,updated_at "
        "FROM media_subscriptions WHERE tmdb_id=? AND media_type=?",
        (tmdb_id, media_type),
    ).fetchone()
    if row is None:
        return {"exists": False, "tmdb_id": tmdb_id, "media_type": media_type}
    return {
        "exists": True,
        "subscription_id": int(row["id"]),
        "tmdb_id": tmdb_id,
        "media_type": media_type,
        "enabled": bool(row["enabled"]),
        "status": str(row["status"] or ""),
        "revision": int(row["revision"] or 0),
        "deleted_at": str(row["deleted_at"] or ""),
        "updated_at": str(row["updated_at"] or ""),
    }


def upsert_media_subscription(
    *,
    provider: str,
    external_id: str,
    tmdb_id: str,
    media_type: str,
    title: str,
    original_title: str = "",
    year: str = "",
    poster_key: str = "",
    enabled: bool = MEDIA_SUBSCRIPTION_DEFAULTS["enabled"],
    monitor_mode: str = MEDIA_SUBSCRIPTION_DEFAULTS["monitor_mode"],
    seasons: Iterable[int] | None = None,
    include_specials: bool = MEDIA_SUBSCRIPTION_DEFAULTS["include_specials"],
    action: str = MEDIA_SUBSCRIPTION_DEFAULTS["action"],
    download_target: str = MEDIA_SUBSCRIPTION_DEFAULTS["download_target"],
    sites: Iterable[str] | None = None,
    check_interval_minutes: int = MEDIA_SUBSCRIPTION_DEFAULTS["check_interval_minutes"],
    expected_snapshot: dict[str, Any] | None = None,
    expected_mapping_version: int | None = None,
    check_cancelled: Callable[[], None] = lambda: None,
) -> tuple[int, bool]:
    """原子创建或恢复；冻结快照冲突返回 (0, False)，不改变关联工作。"""
    stamp = now()
    interval = max(5, min((check_interval_minutes or MEDIA_SUBSCRIPTION_DEFAULTS["check_interval_minutes"]), 10080))
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        snapshot = media_subscription_identity_snapshot(conn, tmdb_id, media_type)
        if expected_snapshot is not None and snapshot != expected_snapshot:
            return 0, False
        if provider != "tmdb" and (expected_snapshot is not None or expected_mapping_version is not None):
            mapping = conn.execute(
                "SELECT version FROM media_external_ids WHERE provider=? AND external_id=? "
                "AND media_type=? AND tmdb_id=? AND confirmed=1",
                (provider, external_id, media_type, tmdb_id),
            ).fetchone()
            if mapping is None or (expected_mapping_version is not None and mapping["version"] != expected_mapping_version):
                return 0, False
        check_cancelled()
        if not snapshot["exists"]:
            cur = conn.execute(
                "INSERT INTO media_subscriptions("
                "provider,external_id,tmdb_id,media_type,title,original_title,year,poster_key,"
                "enabled,monitor_mode,seasons_json,include_specials,action,download_target,sites_json,"
                "check_interval_minutes,next_check_at,status,revision,created_at,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    provider, external_id, tmdb_id, media_type, title, original_title, year, poster_key,
                    int(enabled), monitor_mode, _json(list(seasons or []), []),
                    int(include_specials), action, download_target, _json(list(sites or []), []),
                    interval, stamp, "new" if enabled else "paused", 1, stamp, stamp,
                ),
            )
            assert cur.lastrowid is not None
            return cur.lastrowid, True

        subscription_id = snapshot["subscription_id"]
        revision = int(snapshot["revision"] or 1) + 1
        conn.execute(
            "UPDATE media_subscriptions SET provider=?,external_id=?,title=?,original_title=?,year=?,"
            "poster_key=?,enabled=?,monitor_mode=?,seasons_json=?,include_specials=?,action=?,"
            "download_target=?,sites_json=?,check_interval_minutes=?,next_check_at=?,status=?,"
            "last_error='',revision=?,deleted_at=NULL,updated_at=? WHERE id=?",
            (
                provider, external_id, title, original_title, year, poster_key, int(enabled),
                monitor_mode, _json(list(seasons or []), []), int(include_specials), action,
                download_target, _json(list(sites or []), []), interval, stamp,
                "new" if enabled else "paused", revision, stamp, subscription_id,
            ),
        )
        _invalidate_subscription_work(
            conn, subscription_id, stamp, "订阅配置已变更", "订阅配置已变更，旧检查已取消",
        )
        return subscription_id, False


def get_media_subscription(subscription_id: int, *, include_deleted: bool = False,
                           connection: sqlite3.Connection | None = None) -> sqlite3.Row | None:
    deleted_clause = "" if include_deleted else " AND deleted_at IS NULL"
    with nullcontext(connection) if connection is not None else get_conn() as conn:
        return conn.execute(
            "SELECT * FROM media_subscriptions WHERE id=?" + deleted_clause,
            (subscription_id,),
        ).fetchone()


def _subscription_title_key(title: str | None) -> str:
    return unicodedata.normalize("NFKC", title or "").casefold()


def list_media_subscriptions(
    *, status: str = "", enabled: bool | None = None, limit: int = 200, offset: int = 0,
    before: tuple[str, int] | None = None,
    title_query: str = "",
) -> list[sqlite3.Row]:
    clauses: list[str] = ["deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("status=?")
        params.append(status)
    if enabled is not None:
        clauses.append("enabled=?")
        params.append(int(enabled))
    title_key = _subscription_title_key(title_query).strip()
    if title_key:
        clauses.append(
            "(instr(mediaflux_title_key(title),?)>0 OR instr(mediaflux_title_key(original_title),?)>0)"
        )
        params.extend((title_key, title_key))
    if before is not None:
        clauses.append("(updated_at<? OR (updated_at=? AND id<?))")
        params.extend((before[0], before[0], before[1]))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.extend((max(1, min((limit or 200), 500)), max(0, (offset or 0))))
    with get_conn() as conn:
        if title_key:
            conn.create_function("mediaflux_title_key", 1, _subscription_title_key, deterministic=True)
        return conn.execute(
            f"SELECT * FROM media_subscriptions{where} ORDER BY updated_at DESC,id DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()


def list_media_subscriptions_by_identity(identities: Iterable[tuple[str, str]]) -> list[sqlite3.Row]:
    keys = sorted({key for key in identities if key[0] and key[1] in {"movie", "tv"}})
    if not keys:
        return []
    placeholders = ",".join("(?,?)" for _ in keys)
    with get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM media_subscriptions WHERE deleted_at IS NULL AND (tmdb_id,media_type) IN ({placeholders})",
            [value for key in keys for value in key],
        ).fetchall()


class _SubscriptionWorkflow(TypedDict):
    available_candidate_count: int
    submitted_candidate_count: int
    max_relevance_score: int | None
    submitted_count: int
    downloading_count: int
    processing_count: int
    organize_skipped_count: int
    manual_review_count: int
    failed_count: int
    attention_reasons: list[str]
    review_request_ids: list[int]


_DeliveryPhase = Literal[
    "", "cancelled", "completed", "submitted", "downloading", "processing", "organize_skipped",
    "failed", "postprocess_failed", "manual_review", "postprocess_review", "postprocess_confirmation",
]
_DELIVERY_PHASE_ORDER: dict[_DeliveryPhase, int] = {
    "": 0, "cancelled": 0, "completed": 0, "organize_skipped": 1,
    "submitted": 2, "downloading": 3, "processing": 4, "failed": 5, "postprocess_failed": 5,
    "manual_review": 6, "postprocess_review": 6, "postprocess_confirmation": 6,
}
_WorkflowCount = Literal[
    "submitted_count", "downloading_count", "processing_count", "organize_skipped_count", "failed_count", "manual_review_count",
]
_WORKFLOW_COUNTS: dict[_DeliveryPhase, _WorkflowCount] = {
    "submitted": "submitted_count", "downloading": "downloading_count",
    "processing": "processing_count", "organize_skipped": "organize_skipped_count",
    "failed": "failed_count", "postprocess_failed": "failed_count",
    "manual_review": "manual_review_count", "postprocess_review": "manual_review_count",
    "postprocess_confirmation": "manual_review_count",
}


def _postprocess_delivery_phase(
    row: dict[str, Any], skip_reason: str,
) -> tuple[_DeliveryPhase, list[str]] | None:
    issues = download_postprocess_issues(row)
    if not issues:
        return None
    reasons = [f"{item['label']}：{item['error'] or '需要处理，请查看原任务'}" for item in issues]
    if skip_reason:
        reasons.append(skip_reason)
    if any(item["status"] == "requires_manual" for item in issues):
        return "postprocess_confirmation", reasons
    if any(item["status"] in POSTPROCESS_REVIEW_STATES for item in issues):
        return "postprocess_review", reasons
    return "postprocess_failed", reasons


def _receipt_review_phase(row: dict[str, Any], target: str) -> tuple[_DeliveryPhase, list[str]] | None:
    single_target_review = (
        row.get("request_status") == "manual_review"
        and row.get("request_targets") == target
        and target in {"qb", "guangya"}
        and row.get("target_scope") in {"", target}
    )
    # 准入完成来自实际库存观察；移出待处理只消化单目标旧告警。
    if (row.get("admission_status") == "completed" and single_target_review and row.get("attention_cleared_at")
            and (row["qb_status"] or row["gy_status"]) in {None, "", "manual_review", "outcome_unknown", "completed"}):
        return "completed", []
    review = download_request_review_stages(row, target=target)
    if review:
        return "manual_review", [f"{stage['label']}：{stage['error'] or '提交结果待核验'}" for stage in review]
    if single_target_review:
        return "manual_review", [row.get("request_error") or "下载请求的提交结果待核验"]
    return None


def _delivery_phase(row: dict[str, Any], target: str) -> tuple[_DeliveryPhase, list[str]]:
    admission_status = row.get("admission_status")
    request_status = row["status"]
    if target_error := completed_request_target_error(row):
        return "manual_review", [target_error]
    skip_reason = ""
    if download_organize_was_skipped(row):
        skip_reason = row.get("organize_error") or "本次自动整理已跳过，等待媒体库核对"
    if postprocess := _postprocess_delivery_phase(row, skip_reason):
        return postprocess
    if "failed" in {request_status, row["qb_status"], row["gy_status"]}:
        return "failed", [row["error"] or "下载请求失败"]
    if review := _receipt_review_phase(row, target):
        return review
    if admission_status in {"released", "cancelled"} or request_status in {"cancelled", "resubmitted"}:
        return "cancelled", []
    if admission_status == "completed":
        return "completed", []
    if skip_reason and (request_status == "completed" or row["gy_status"] == "completed"):
        # 已核对的跳过回执替代旧的准入失败展示，保留原准入状态供去重使用。
        reviewed_skip = (row.get("request_status") == row["gy_status"] == "completed"
                         and bool(row.get("attention_cleared_at")))
        if admission_status != "failed" or reviewed_skip:
            return "organize_skipped", [skip_reason]
    if admission_status == "failed":
        return "failed", [row.get("admission_error") or row["error"] or "下载请求失败"]
    if admission_status == "processing" or request_status == "completed":
        return "processing", []
    if "downloading" in {admission_status, request_status} or {row["qb_status"], row["gy_status"]} & {
        "downloading", "completed",
    }:
        return "downloading", []
    if admission_status in {"claimed", "dispatching", "submitted"} or request_status in {
        "pending", "submitting", "submitted",
    }:
        return "submitted", []
    return "", []


def list_media_subscription_workflows(
    subscription_ids: Iterable[int],
) -> dict[int, _SubscriptionWorkflow]:
    """批量汇总候选与最新下载准入，供订阅列表展示真实工作流阶段。"""
    ids = sorted({value for value in subscription_ids if value > 0})
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    result: dict[int, _SubscriptionWorkflow] = {
        subscription_id: {
            "available_candidate_count": 0,
            "submitted_candidate_count": 0,
            "max_relevance_score": None,
            "submitted_count": 0,
            "downloading_count": 0,
            "processing_count": 0,
            "organize_skipped_count": 0,
            "manual_review_count": 0,
            "failed_count": 0,
            "attention_reasons": [],
            "review_request_ids": [],
        }
        for subscription_id in ids
    }
    with get_conn() as conn:
        _register_candidate_lookup(conn)
        candidate_rows = conn.execute(
            "SELECT subscription_id,"
            "SUM(status='available') AS available_candidate_count,"
            "SUM(CASE WHEN status='submitted' THEN 1 ELSE 0 END) AS submitted_candidate_count,"
            "MAX(CASE WHEN status='available' THEN relevance_score END) AS max_relevance_score "
            "FROM media_subscription_candidates "
            "WHERE (status='submitted' OR (status='available' "
            "AND datetime(expires_at)>datetime('now','localtime') AND result_available(result_id))) "
            f"AND subscription_id IN ({placeholders}) GROUP BY subscription_id",
            ids,
        ).fetchall()
        admissions = _latest_admission_receipts(conn, "subscription_id", ids)
    for row in candidate_rows:
        workflow = result[int(row["subscription_id"])]
        workflow["available_candidate_count"] = int(row["available_candidate_count"] or 0)
        workflow["submitted_candidate_count"] = int(row["submitted_candidate_count"] or 0)
        score = row["max_relevance_score"]
        workflow["max_relevance_score"] = int(score) if score is not None else None
    for (subscription_id, _), receipts in admissions.items():
        workflow = result[subscription_id]
        phase: _DeliveryPhase = ""
        for target, receipt in receipts.items():
            current, reasons = _delivery_phase(receipt, target)
            if _DELIVERY_PHASE_ORDER[current] > _DELIVERY_PHASE_ORDER[phase]:
                phase = current
            count = _WORKFLOW_COUNTS.get(current)
            if count not in {"manual_review_count", "failed_count"}:
                continue
            for reason in reasons:
                reason = redact_sensitive_text(reason)[:500]
                if reason not in workflow["attention_reasons"] and len(workflow["attention_reasons"]) < 3:
                    workflow["attention_reasons"].append(reason)
            request_id = int(receipt["request_id"] or 0)
            if count == "manual_review_count" and request_id and request_id not in workflow["review_request_ids"]:
                workflow["review_request_ids"].append(request_id)
        if count := _WORKFLOW_COUNTS.get(phase):
            workflow[count] += 1
    return result


def count_media_subscriptions(*, status: str = "", enabled: bool | None = None) -> int:
    clauses: list[str] = ["deleted_at IS NULL"]
    params: list[Any] = []
    if status:
        clauses.append("status=?")
        params.append(status)
    if enabled is not None:
        clauses.append("enabled=?")
        params.append(int(enabled))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_conn() as conn:
        row = conn.execute(f"SELECT COUNT(*) AS total FROM media_subscriptions{where}", params).fetchone()
        return int(row["total"] or 0)


def get_media_subscription_stats() -> dict[str, int]:
    """一次聚合订阅与当前可用候选统计，避免看板 N+1 明细查询。"""
    expire_media_subscription_candidates()
    with get_conn() as conn:
        subscriptions = conn.execute(
            "SELECT COUNT(*) AS media_total,"
            "SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END) AS media_active,"
            "SUM(CASE WHEN status='missing' THEN 1 ELSE 0 END) AS media_missing,"
            "SUM(CASE WHEN status IN ('inconclusive','error') THEN 1 ELSE 0 END) "
            "AS media_inconclusive FROM media_subscriptions WHERE deleted_at IS NULL"
        ).fetchone()
        candidates = conn.execute(
            "SELECT COUNT(*) AS candidate_total FROM media_subscription_candidates c "
            "JOIN media_subscriptions s ON s.id=c.subscription_id "
            "WHERE c.status='available' AND s.deleted_at IS NULL"
        ).fetchone()
    return {
        "media_total": int(subscriptions["media_total"] or 0),
        "media_active": int(subscriptions["media_active"] or 0),
        "media_missing": int(subscriptions["media_missing"] or 0),
        "media_inconclusive": int(subscriptions["media_inconclusive"] or 0),
        "candidate_total": int(candidates["candidate_total"] or 0),
    }



def media_subscription_config_snapshot(conn, identifier: int) -> dict[str, Any]:
    row = conn.execute("SELECT id,title,media_type,monitor_mode,seasons_json,include_specials,action,download_target,sites_json,check_interval_minutes "
                       "FROM media_subscriptions WHERE id=? AND deleted_at IS NULL", (identifier,)).fetchone()
    if row is None:
        raise MediaSubscriptionError("未找到指定的媒体追更订阅", code="precondition_failed")
    return {"configuration": dict(row), "work": media_subscription_mutation_snapshot(conn, identifier)}


def update_media_subscription_config(
    subscription_id: int, *, connection: sqlite3.Connection | None = None,
    expected_snapshot: dict[str, Any] | None = None, check_cancelled: Callable[[], None] = lambda: None,
    invalidate_related: bool = True, reason: str = "订阅配置已变更",
    run_summary: str = "订阅配置已变更，旧检查已取消", **fields: Any,
) -> dict[str, int] | None:
    """同事务合并、校验和发布配置；确认入口可复用已持锁的事务。

    返回关联记录的失效数量；不存在返回None。恢复操作可保留在途工作，
    已经dispatching/submitted的下载始终不受配置修改影响。
    """
    allowed = {
        "enabled", "monitor_mode", "seasons_json", "include_specials", "action",
        "download_target", "sites_json", "check_interval_minutes", "next_check_at",
        "status", "last_error",
    }
    fields = {key: value for key, value in fields.items() if key in allowed}
    with nullcontext(connection) if connection is not None else get_conn() as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if expected_snapshot is not None and media_subscription_config_snapshot(conn, subscription_id) != expected_snapshot:
            raise MediaSubscriptionError("追更配置或关联工作已变化，请重新预检", code="conflict")
        check_cancelled()
        row = conn.execute(
            "SELECT * FROM media_subscriptions WHERE id=? AND deleted_at IS NULL",
            (subscription_id,),
        ).fetchone()
        if row is None:
            return None
        if "seasons_json" in fields:
            fields["seasons_json"] = _json(
                normalize_subscription_seasons(json.loads(fields["seasons_json"])), [],
            )
        if "check_interval_minutes" in fields:
            fields["check_interval_minutes"] = normalize_subscription_interval(fields["check_interval_minutes"])
        effective = {**dict(row), **fields}
        if fields.keys() & {"monitor_mode", "seasons_json", "include_specials"}:
            validate_subscription_scope(
                effective["media_type"], effective["monitor_mode"],
                json.loads(effective["seasons_json"] or "[]"), bool(effective["include_specials"]),
            )
        stamp = now()
        fields.setdefault("status", "new" if effective["enabled"] else "paused")
        fields.setdefault("next_check_at", stamp)
        fields.setdefault("last_error", "")
        assignments = ",".join(f"{key}=?" for key in fields)
        conn.execute(
            f"UPDATE media_subscriptions SET {assignments},revision=revision+1,updated_at=? WHERE id=?",
            (*fields.values(), stamp, subscription_id),
        )
        return _invalidate_subscription_work(conn, subscription_id, stamp, reason, run_summary) if invalidate_related else {
            "expired_candidates": 0, "cancelled_admissions": 0, "cancelled_runs": 0,
        }


def _invalidate_subscription_work(
    conn: sqlite3.Connection, subscription_id: int, stamp: str, reason: str, run_summary: str,
) -> dict[str, int]:
    expired = conn.execute(
        "UPDATE media_subscription_candidates SET status='expired',updated_at=? "
        "WHERE subscription_id=? AND status='available'", (stamp, subscription_id),
    ).rowcount
    admissions = conn.execute(
        "UPDATE media_download_admissions SET status='cancelled',error=?,completed_at=?,updated_at=? "
        "WHERE subscription_id=? AND status='claimed'", (reason, stamp, stamp, subscription_id),
    ).rowcount
    runs = conn.execute(
        "UPDATE media_subscription_runs SET status='cancelled',summary=?,error=?,finished_at=? "
        "WHERE subscription_id=? AND status='running'", (run_summary, reason, stamp, subscription_id),
    ).rowcount
    return {"expired_candidates": expired, "cancelled_admissions": admissions, "cancelled_runs": runs}


def media_subscription_mutation_snapshot(conn: Any, subscription_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id,enabled,status,revision,updated_at,"
        "(SELECT COUNT(*) FROM media_subscription_candidates WHERE subscription_id=s.id "
        "AND status='available') AS available_candidates,"
        "(SELECT COUNT(*) FROM media_download_admissions WHERE subscription_id=s.id "
        "AND status='claimed') AS claimed_admissions,"
        "(SELECT COUNT(*) FROM media_subscription_runs WHERE subscription_id=s.id "
        "AND status='running') AS running_checks "
        "FROM media_subscriptions s WHERE id=? AND deleted_at IS NULL",
        (subscription_id,),
    ).fetchone()
    if row is None:
        return {"exists": False, "subscription_id": subscription_id}
    return {
        "exists": True,
        "subscription_id": subscription_id,
        "enabled": bool(row["enabled"]),
        "status": str(row["status"] or ""),
        "revision": int(row["revision"] or 0),
        "updated_at": str(row["updated_at"] or ""),
        "available_candidates": int(row["available_candidates"]),
        "claimed_admissions": int(row["claimed_admissions"]),
        "running_checks": int(row["running_checks"]),
        "active_admissions": [dict(item) for item in conn.execute(
            "SELECT id,subscription_revision,status,updated_at FROM media_download_admissions "
            "WHERE subscription_id=? AND status IN ('claimed','dispatching') ORDER BY id", (subscription_id,)
        ).fetchall()],
    }


def delete_media_subscription(
    subscription_id: int, *, expected_snapshot: dict[str, Any] | None = None,
    check_cancelled: Callable[[], None] = lambda: None,
) -> bool:
    """软删除订阅，保留已经发生的下载审计和运行记录。"""
    stamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if expected_snapshot is not None and (
            media_subscription_mutation_snapshot(conn, subscription_id) != expected_snapshot
        ):
            return False
        check_cancelled()
        cur = conn.execute(
            "UPDATE media_subscriptions SET enabled=0,status='paused',deleted_at=?,revision=revision+1,"
            "updated_at=? WHERE id=? AND deleted_at IS NULL",
            (stamp, stamp, subscription_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        conn.execute(
            "UPDATE media_subscription_candidates SET status='expired',updated_at=? "
            "WHERE subscription_id=? AND status='available'",
            (stamp, subscription_id),
        )
        conn.execute(
            "UPDATE media_download_admissions SET status='cancelled',error=?,completed_at=?,updated_at=? "
            "WHERE subscription_id=? AND status='claimed'",
            ("订阅已删除", stamp, stamp, subscription_id),
        )
        conn.execute(
            "UPDATE media_subscription_runs SET status='cancelled',summary=?,error=?,finished_at=? "
            "WHERE subscription_id=? AND status='running'",
            ("订阅已删除，检查已取消", "订阅已删除", stamp, subscription_id),
        )
        return bool(cur.rowcount)


_CHECKABLE = "deleted_at IS NULL AND enabled=1 AND status!='checking'"
_CHECK_DUE = (
    f"{_CHECKABLE} AND (next_check_at IS NULL OR next_check_at='' "
    "OR datetime(next_check_at)<=datetime('now','localtime'))"
)


def list_due_media_subscriptions(limit: int = 20) -> list[sqlite3.Row]:
    with get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM media_subscriptions WHERE {_CHECK_DUE} "
            "ORDER BY COALESCE(next_check_at,created_at),id LIMIT ?",
            (max(1, min((limit or 20), 100)),),
        ).fetchall()


def claim_media_subscription_check_run(
    subscription_id: int, trigger_type: str = "manual"
) -> int | None:
    """原子认领一次检查并创建运行记录，避免 checking 无运行记录。"""
    trigger = (trigger_type or "manual").strip().lower()
    if trigger not in {"manual", "scheduler", "watchlist", "retry"}:
        trigger = "manual"
    stamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # 列表与实际开工之间可能已有手动检查完成。只有周期任务需要重新核对到期时间。
        eligible = _CHECK_DUE if trigger == "scheduler" else _CHECKABLE
        subscription = conn.execute(
            "UPDATE media_subscriptions SET status='checking',updated_at=? "
            f"WHERE id=? AND {eligible} RETURNING revision",
            (stamp, subscription_id),
        ).fetchone()
        if subscription is None:
            conn.rollback()
            return None
        revision = int(subscription["revision"] or 1)
        run = conn.execute(
            "INSERT INTO media_subscription_runs("
            "subscription_id,trigger_type,subscription_revision,status,started_at"
            ") VALUES(?,?,?,'running',?)",
            (subscription_id, trigger, revision, stamp),
        )
        assert run.lastrowid is not None
        return run.lastrowid


def media_subscription_check_is_active(
    subscription_id: int,
    subscription_revision: int | None = None,
    *,
    run_id: int | None = None,
) -> bool:
    """确认检查租约仍归当前 run，并顺带刷新 stale recovery 心跳。"""
    clauses = "id=? AND deleted_at IS NULL AND enabled=1 AND status='checking'"
    params: list[Any] = [now(), subscription_id]
    if subscription_revision is not None:
        clauses += " AND revision=?"
        params.append(subscription_revision)
    if run_id is not None:
        clauses += (
            " AND EXISTS (SELECT 1 FROM media_subscription_runs r "
            "WHERE r.id=? AND r.subscription_id=media_subscriptions.id "
            "AND r.subscription_revision=media_subscriptions.revision "
            "AND r.status='running')"
        )
        params.append(run_id)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE media_subscriptions SET updated_at=? WHERE {clauses}",
            params,
        )
        return cur.rowcount == 1


_DOWNLOAD_COUNTS = ("auto_submitted", "auto_existing", "auto_pending", "auto_review")


def record_check_download_progress(
    subscription_id: int, run_id: int, revision: int, result: Mapping[str, Any],
) -> None:
    """后续分集失败或重启时保留已知回执，不提前发布尚未结算的库存。"""
    progress = {key: result[key] for key in _DOWNLOAD_COUNTS if result.get(key)}
    with get_conn() as conn:
        conn.execute(
            "UPDATE media_subscription_runs SET payload_json=? "
            "WHERE id=? AND subscription_id=? AND subscription_revision=? AND status='running'",
            (_json(progress, {}), run_id, subscription_id, revision),
        )


def recover_stale_media_subscription_checks(*, stale_minutes: int = 30) -> int:
    """恢复因进程退出而遗留的 checking 状态，避免订阅永久停摆。"""
    minutes = max(5, min((stale_minutes or 30), 1440))
    stamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        stale_rows = conn.execute(
            "SELECT id FROM media_subscriptions WHERE deleted_at IS NULL AND status='checking' "
            "AND datetime(updated_at)<=datetime('now','localtime',?)",
            (f"-{minutes} minutes",),
        ).fetchall()
        stale_ids = [int(row["id"]) for row in stale_rows]
        if not stale_ids:
            conn.rollback()
            return 0
        placeholders = ",".join("?" for _ in stale_ids)
        cur = conn.execute(
            "UPDATE media_subscriptions SET status='error',last_error=?,next_check_at=?,updated_at=? "
            f"WHERE id IN ({placeholders}) AND status='checking'",
            (
                "上次检查在进程退出前中断，已自动恢复",
                stamp,
                stamp,
                *stale_ids,
            ),
        )
        interrupted_runs = conn.execute(
            "UPDATE media_subscription_runs SET status='failed',summary=?,error=?,finished_at=? "
            f"WHERE subscription_id IN ({placeholders}) AND status='running' "
            "RETURNING id,subscription_id,subscription_revision",
            (
                "上次检查在进程退出前中断，已自动恢复",
                "检查因进程退出而中断",
                stamp,
                *stale_ids,
            ),
        ).fetchall()
        for run in interrupted_runs:
            _enqueue_run_notification(
                conn,
                subscription_id=run["subscription_id"],
                run_id=run["id"],
                subscription_revision=run["subscription_revision"],
                event_type="error",
                stamp=stamp,
            )
        return (cur.rowcount or 0)


def _enqueue_run_notification(
    conn: Any,
    *,
    subscription_id: int,
    run_id: int,
    subscription_revision: int,
    event_type: str,
    stamp: str,
    payload: dict[str, Any] | None = None,
) -> bool:
    flag = {
        "missing": "notify_on_missing",
        "satisfied": "notify_on_satisfied",
        "error": "notify_on_error",
        "inconclusive": "notify_on_error",
    }.get(event_type)
    if flag is None:
        return False
    rule = conn.execute(
        f"SELECT r.enabled,r.{flag} AS event_enabled,s.title,s.action, "
        "CASE WHEN c.status='failed' AND json_valid(c.payload_json) THEN c.payload_json END AS progress "
        "FROM media_subscription_notification_rules r JOIN media_subscriptions s ON s.id=r.subscription_id "
        "JOIN media_subscription_runs c ON c.id=? AND c.subscription_id=s.id AND c.subscription_revision=s.revision "
        "WHERE s.id=? AND s.revision=? AND s.enabled=1 AND s.deleted_at IS NULL",
        (run_id, subscription_id, subscription_revision),
    ).fetchone()
    if rule is None or not int(rule["enabled"] or 0) or not int(rule["event_enabled"] or 0):
        return False
    event_key = f"media-subscription-run:{run_id}:{event_type}"
    notice = {
        "subscription_number": subscription_id,
        "title": str(rule["title"] or ""),
        "status": event_type,
        **(payload or {}),
    }
    if rule["progress"]:
        progress = json.loads(rule["progress"])
        if isinstance(progress, dict):
            notice.update({key: progress[key] for key in _DOWNLOAD_COUNTS
                           if type(progress.get(key)) is int and progress[key] > 0})
    elif event_type != "error":
        notice["action"] = str(notice.get("action") or rule["action"] or "notify")
    cur = conn.execute(
        "INSERT INTO media_subscription_notification_outbox("
        "event_key,subscription_id,subscription_revision,run_id,event_type,payload_json,"
        "status,attempts,lease_generation,next_attempt_at,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,'pending',0,0,?,?,?) "
        "ON CONFLICT(event_key) DO NOTHING",
        (
            event_key, subscription_id, subscription_revision, run_id,
            event_type, _json(notice, {}), stamp, stamp, stamp,
        ),
    )
    return cur.rowcount == 1


def finalize_media_subscription_check(
    subscription_id: int,
    run_id: int,
    *,
    status: str,
    run_status: str,
    summary: str,
    payload: Any,
    interval_minutes: int,
    expected_count: int,
    local_count: int,
    missing_count: int,
    missing_json: str,
    result_json: str,
    subscription_revision: int,
    confirmed_library_keys: Iterable[str] = (),
    notification_candidate_ids: Iterable[int] = (),
) -> bool:
    """提交当前巡检结果，同时撤下完整库存已证实入库的可用候选。"""
    stamp = now()
    next_check = _next_check(interval_minutes, base=stamp)
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE media_subscriptions SET status=?,expected_count=?,local_count=?,missing_count=?,"
            "missing_json=?,result_json=?,last_checked_at=?,next_check_at=?,last_error='',updated_at=? "
            "WHERE id=? AND deleted_at IS NULL AND enabled=1 AND status='checking' "
            "AND revision=? AND EXISTS ("
            "SELECT 1 FROM media_subscription_runs r WHERE r.id=? "
            "AND r.subscription_id=media_subscriptions.id "
            "AND r.subscription_revision=media_subscriptions.revision AND r.status='running')",
            (
                status, expected_count, local_count, missing_count,
                missing_json, result_json, stamp, next_check, stamp,
                subscription_id, subscription_revision, run_id,
            ),
        )
        committed = cur.rowcount == 1
        if committed and (present := sorted(set(confirmed_library_keys))):
            conn.execute(
                "UPDATE media_subscription_candidates SET status='expired',updated_at=? "
                "WHERE subscription_id=? AND status='available' "
                "AND media_key IN (SELECT value FROM json_each(?))",
                (stamp, subscription_id, json.dumps(present)),
            )
        final_status = run_status if committed else "cancelled"
        final_summary = summary if committed else "订阅在检查期间被暂停或配置已变更"
        final_error = "" if committed else final_summary
        conn.execute(
            "UPDATE media_subscription_runs SET status=?,summary=?,payload_json=?,error=?,finished_at=? "
            "WHERE id=? AND status='running'",
            (final_status, final_summary, _json(payload, {}), final_error, stamp, run_id),
        )
        if committed and final_status in {"missing", "satisfied", "inconclusive"}:
            result_payload = payload if isinstance(payload, dict) else {}
            _enqueue_run_notification(
                conn,
                subscription_id=subscription_id,
                run_id=run_id,
                subscription_revision=subscription_revision,
                event_type=final_status,
                payload={
                    "expected_count": expected_count,
                    "local_count": local_count,
                    "inflight_count": max(0, int(result_payload.get("inflight_count") or 0)),
                    "missing_count": missing_count,
                    "summary": (summary or "")[:300],
                    "action": result_payload.get("action"),
                    "search_status": result_payload.get("search_status", ""),
                    "candidate_ids": sorted(set(notification_candidate_ids)),
                    "unverified_season_count": len(result_payload.get("unverified_seasons") or []),
                    **{
                        key: max(0, int(result_payload.get(key) or 0))
                        for key in (*_DOWNLOAD_COUNTS, "candidate_count", "unverified_air_date_count")
                    },
                },
                stamp=stamp,
            )
        return committed


def fail_media_subscription_check(
    subscription_id: int, run_id: int, *, interval_minutes: int, error: str,
    subscription_revision: int, last_search: dict[str, int] | None = None,
) -> bool:
    """结束仍归当前运行持有的检查，保留上一轮库存事实与本轮已搜索的位置。"""
    stamp = now()
    next_check = _next_check(interval_minutes, base=stamp)
    message = (error or "媒体订阅巡检失败")[:500]
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE media_subscriptions SET status='error',last_error=?,last_checked_at=?,"
            "next_check_at=?,updated_at=?,result_json=COALESCE(json_patch("
            "CASE WHEN json_valid(result_json) THEN result_json ELSE '{}' END, ?),result_json) "
            "WHERE id=? AND deleted_at IS NULL AND enabled=1 "
            "AND status='checking' AND revision=? AND EXISTS ("
            "SELECT 1 FROM media_subscription_runs r WHERE r.id=? "
            "AND r.subscription_id=media_subscriptions.id "
            "AND r.subscription_revision=media_subscriptions.revision AND r.status='running')",
            (
                message, stamp, next_check, stamp,
                _json({"_search_rotation": last_search}, {}) if last_search is not None else None,
                subscription_id,
                subscription_revision, run_id,
            ),
        )
        committed = cur.rowcount == 1
        run_status = "failed" if committed else "cancelled"
        run_message = message if committed else "订阅在检查期间被暂停或配置已变更"
        conn.execute(
            "UPDATE media_subscription_runs SET status=?,summary=?,error=?,finished_at=? "
            "WHERE id=? AND status='running'",
            (run_status, run_message, run_message, stamp, run_id),
        )
        if committed:
            _enqueue_run_notification(
                conn,
                subscription_id=subscription_id,
                run_id=run_id,
                subscription_revision=subscription_revision,
                event_type="error",
                stamp=stamp,
            )
        return committed


def cancel_media_subscription_run(
    run_id: int,
    *,
    subscription_id: int,
    subscription_revision: int,
    reason: str,
) -> bool:
    """原子取消当前检查，并释放仍归该 run 持有的 checking 租约。"""
    message = (reason or "订阅检查已取消")[:500]
    stamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE media_subscriptions SET status='new',last_error='',next_check_at=?,updated_at=? "
            "WHERE id=? AND deleted_at IS NULL AND enabled=1 AND status='checking' "
            "AND revision=? AND EXISTS ("
            "SELECT 1 FROM media_subscription_runs r WHERE r.id=? "
            "AND r.subscription_id=media_subscriptions.id "
            "AND r.subscription_revision=media_subscriptions.revision AND r.status='running')",
            (
                stamp,
                stamp,
                subscription_id,
                subscription_revision,
                run_id,
            ),
        )
        cur = conn.execute(
            "UPDATE media_subscription_runs SET status='cancelled',summary=?,error=?,finished_at=? "
            "WHERE id=? AND subscription_id=? AND subscription_revision=? AND status='running'",
            (
                message,
                message,
                stamp,
                run_id,
                subscription_id,
                subscription_revision,
            ),
        )
        return cur.rowcount == 1


def list_media_subscription_runs(
    *, subscription_id: int | None = None, limit: int = 100, offset: int = 0
) -> list[sqlite3.Row]:
    where = " WHERE r.subscription_id=?" if subscription_id else ""
    params: list[Any] = [subscription_id] if subscription_id else []
    params.extend((max(1, min((limit or 100), 300)), max(0, (offset or 0))))
    with get_conn() as conn:
        return conn.execute(
            "SELECT r.*,s.title,s.media_type,s.tmdb_id FROM media_subscription_runs r "
            "JOIN media_subscriptions s ON s.id=r.subscription_id"
            f"{where} ORDER BY r.id DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()


def clear_media_subscription_runs() -> dict[str, int]:
    """原子清除已结束的巡检审计，保留运行租约和独立通知 outbox。"""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        deleted = conn.execute(
            "DELETE FROM media_subscription_runs WHERE status!='running'"
        ).rowcount
        retained = conn.execute(
            "SELECT COUNT(*) FROM media_subscription_runs WHERE status='running'"
        ).fetchone()[0]
        return {"deleted": deleted, "retained": retained}


# 仅持有索引器的应用生命周期可判定结果丢失，离线数据库维护只按有效期处理。
_candidate_lookup: Callable[[str], bool] | None = None


@contextmanager
def bind_candidate_results(lookup: Callable[[str], bool]):
    global _candidate_lookup
    previous, _candidate_lookup = _candidate_lookup, lookup
    try:
        yield expire_media_subscription_candidates()
    finally:
        _candidate_lookup = previous


def _register_candidate_lookup(conn: sqlite3.Connection) -> None:
    """在排序、分页、统计和投递之前筛选，不为只读操作写库。"""
    conn.create_function("result_available", 1, _candidate_lookup or (lambda _: True))


def current_subscription_candidate_ids(
    subscription_id: int, revision: int, ids: Iterable[int] | None, *,
    connection: sqlite3.Connection | None = None, include_submitted: bool = False,
    exclude_available_media_keys: Collection[str] = (),
) -> set[int]:
    """在原巡检范围内核对候选。旧提醒没有成员编号时仅判断是否仍有可用项。"""
    params: list[Any] = [subscription_id, revision, include_submitted]
    available_scope = ""
    if exclude_available_media_keys:
        available_scope = " AND c.media_key NOT IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(sorted(exclude_available_media_keys)))
    scope = " LIMIT 1"
    if ids is not None:
        scope = " AND c.id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(list(ids)))
    with nullcontext(connection) if connection is not None else get_conn() as conn:
        _register_candidate_lookup(conn)
        return {row[0] for row in conn.execute(
            "SELECT c.id FROM media_subscriptions s JOIN media_subscription_candidates c ON c.subscription_id=s.id "
            "WHERE s.id=? AND s.revision=? AND s.deleted_at IS NULL AND s.enabled=1 "
            "AND ((? AND c.status='submitted') OR (c.status='available' "
            "AND datetime(c.expires_at)>datetime('now','localtime') AND result_available(c.result_id)"
            + available_scope + "))" + scope,
            params,
        )}


def _expire_media_subscription_candidates_conn(
    conn: sqlite3.Connection,
    *,
    subscription_id: int | None = None,
    candidate_id: int | None = None,
) -> int:
    """统一到期SQL；查询和清理共用事务，不为每个候选再打开全局维护连接。"""
    params: list[Any] = [now()]
    clause = ""
    if subscription_id is not None:
        clause += " AND subscription_id=?"
        params.append(subscription_id)
    if candidate_id is not None:
        clause += " AND id=?"
        params.append(candidate_id)
    _register_candidate_lookup(conn)
    cur = conn.execute(
        "UPDATE media_subscription_candidates SET status='expired',updated_at=?,"
        "download_state=CASE WHEN datetime(expires_at)>datetime('now','localtime') "
        "THEN 'result_expired' ELSE download_state END "
        "WHERE status='available' AND (datetime(expires_at)<=datetime('now','localtime') "
        "OR NOT result_available(result_id))" + clause,
        params,
    )
    return (cur.rowcount or 0)


def expire_media_subscription_candidates(subscription_id: int | None = None) -> int:
    """显式全量或按订阅执行到期维护，保持既有调用合同。"""
    with get_conn() as conn:
        return _expire_media_subscription_candidates_conn(conn, subscription_id=subscription_id)


def replace_media_subscription_candidates(
    subscription_id: int,
    media_key: str,
    *,
    revision: int,
    run_id: int,
    season: int | None,
    episode: int | None,
    candidates: Iterable[dict[str, Any]],
    expires_at: str,
    replace_sites: Iterable[str] = (),
    superseded_result_ids: Iterable[str] = (),
) -> list[sqlite3.Row]:
    stamp = now()
    published: list[sqlite3.Row] = []
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT 1 FROM media_subscriptions s JOIN media_subscription_runs r "
            "ON r.subscription_id=s.id AND r.subscription_revision=s.revision "
            "WHERE s.id=? AND s.deleted_at IS NULL AND s.enabled=1 "
            "AND s.status='checking' AND s.revision=? AND r.id=? AND r.status='running'",
            (subscription_id, revision, run_id),
        ).fetchone()
        if active is None:
            raise MediaSubscriptionError(
                "订阅已暂停或检查状态已变化", status_code=409, code="cancelled"
            )
        conn.execute(
            "UPDATE media_subscription_candidates SET status='expired',updated_at=? "
            "WHERE subscription_id=? AND media_key=? AND status='available' "
            "AND (site_id IN (SELECT value FROM json_each(?)) OR result_id IN (SELECT value FROM json_each(?)))",
            (stamp, subscription_id, media_key, json.dumps(sorted(replace_sites)), json.dumps(sorted(superseded_result_ids))),
        )
        for item in candidates:
            row = conn.execute(
                "INSERT INTO media_subscription_candidates("
                "subscription_id,media_key,season,episode,result_id,site_id,site_name,title,"
                "size_text,size_bytes,seeders,published_at,relevance_score,download_state,"
                "match_reasons_json,status,expires_at,created_at,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'available',?,?,?) "
                "ON CONFLICT(subscription_id,media_key,result_id) DO UPDATE SET "
                "season=excluded.season,episode=excluded.episode,site_id=excluded.site_id,"
                "site_name=excluded.site_name,title=excluded.title,size_text=excluded.size_text,"
                "size_bytes=excluded.size_bytes,seeders=excluded.seeders,"
                "published_at=excluded.published_at,relevance_score=excluded.relevance_score,"
                "download_state=excluded.download_state,match_reasons_json=excluded.match_reasons_json,"
                "status=CASE WHEN media_subscription_candidates.status IN ('submitted','dismissed') "
                "THEN media_subscription_candidates.status ELSE 'available' END,"
                "expires_at=excluded.expires_at,updated_at=excluded.updated_at "
                "RETURNING id,result_id,status",
                (
                    subscription_id, media_key, season, episode,
                    str(item.get("result_id") or ""), str(item.get("site_id") or ""),
                    str(item.get("site_name") or ""), str(item.get("title") or ""),
                    str(item.get("size_text") or ""), item.get("size_bytes"), item.get("seeders"),
                    str(item.get("published_at") or "") or None, item.get("relevance_score"),
                    str(item.get("download_state") or "unavailable"),
                    _json(item.get("match_reasons") or [], []), expires_at, stamp, stamp,
                ),
            ).fetchone()
            published.append(row)
    return published


def get_media_subscription_candidate(
    candidate_id: int, *, connection: sqlite3.Connection | None = None, refresh_expiry: bool = True,
) -> sqlite3.Row | None:
    with nullcontext(connection) if connection is not None else get_conn() as conn:
        if refresh_expiry:
            _expire_media_subscription_candidates_conn(conn, candidate_id=candidate_id)
        else:
            _register_candidate_lookup(conn)
        return conn.execute(
            "SELECT * FROM media_subscription_candidates WHERE id=? AND "
            "(? OR status!='available' OR (datetime(expires_at)>datetime('now','localtime') AND result_available(result_id)))",
            (candidate_id, refresh_expiry),
        ).fetchone()


def list_media_subscription_candidates(
    subscription_id: int, *, statuses: tuple[str, ...] = ("available",), limit: int = 200,
    connection: sqlite3.Connection | None = None, refresh_expiry: bool = True, media_key: str = "",
    resume_group: tuple[str, list[int]] | None = None,
) -> list[dict[str, Any]]:
    """先按状态筛选再排序限量；空状态集合仅用于显式历史查询。"""
    clause = f" AND c.status IN ({','.join('?' for _ in statuses)})" if statuses else ""
    params: list[Any] = [subscription_id, *statuses]
    if media_key:
        clause += " AND c.media_key=?"
        params.append(media_key)
    if resume_group is not None:
        group, seen_ids = resume_group
        # 已读编号只影响游标所在的媒体组；同组重排或前项过期都不移动边界。
        clause += " AND c.media_key>=? AND (c.media_key>? OR c.id NOT IN (SELECT value FROM json_each(?)))"
        params.extend((group, group, json.dumps(seen_ids)))
    params.extend((refresh_expiry, max(1, min((limit or 200), 500))))
    with nullcontext(connection) if connection is not None else get_conn() as conn:
        if refresh_expiry:
            _expire_media_subscription_candidates_conn(conn, subscription_id=subscription_id)
        else:
            _register_candidate_lookup(conn)
        candidates = conn.execute(
            "SELECT c.* FROM media_subscription_candidates c "
            "WHERE c.subscription_id=?" + clause +
            " AND (? OR c.status!='available' OR (datetime(c.expires_at)>datetime('now','localtime') AND result_available(c.result_id)))"
            " ORDER BY c.media_key,c.relevance_score DESC,c.seeders DESC,c.id DESC LIMIT ?",
            params,
        ).fetchall()
        receipts_by_candidate = _latest_admission_receipts(conn, "candidate_id", [row["id"] for row in candidates])
        unbound_request_ids = {
            row["request_id"] for row in candidates
            if row["request_id"] and (row["id"], row["media_key"]) not in receipts_by_candidate
        }
        legacy_requests = {}
        if unbound_request_ids:
            legacy_requests = {row["request_id"]: row for row in conn.execute(
                "SELECT r.id AS request_id,r.attention_cleared_at," + _ADMISSION_REQUEST_COLUMNS + " "
                "FROM download_requests r WHERE r.id IN (SELECT value FROM json_each(?))",
                (json.dumps(sorted(unbound_request_ids)),),
            )}
    result = []
    for row in candidates:
        candidate = dict(row)
        receipts = receipts_by_candidate.get((row["id"], row["media_key"]), {})
        legacy = legacy_requests.get(row["request_id"])
        if receipts or legacy is not None:
            candidate["delivery"] = _candidate_delivery(receipts, legacy)
        result.append(candidate)
    return result


def _candidate_delivery(receipts: dict[str, dict[str, Any]], legacy: sqlite3.Row | None) -> dict[str, Any]:
    if receipts:
        ranked = [(_delivery_phase(receipt, target), receipt) for target, receipt in receipts.items()]
        (phase, reasons), primary = max(ranked, key=lambda item: (_DELIVERY_PHASE_ORDER[item[0][0]], item[1]["id"]))
        qb = receipts.get("qb", {})
        guangya = receipts.get("guangya", {})
    else:
        primary = qb = guangya = media_admission_receipt(legacy)
        phase, reasons = _delivery_phase(primary, "")
    return {
        "phase": phase,
        "admission_id": primary.get("id"), "status": primary.get("admission_status"),
        "error": redact_sensitive_text("；".join(reasons))[:500],
        "request_id": primary["request_id"], "request_status": primary["status"],
        "attention_cleared": bool(primary.get("attention_cleared_at")),
        "qb_status": qb.get("qb_status"), "gy_status": guangya.get("gy_status"),
        "local_import_status": qb.get("local_import_status"),
        "organize_status": guangya.get("organize_status"), "strm_status": guangya.get("strm_status"),
        "target_requests": {
            target: {"request_id": receipt["request_id"], "status": receipt["status"]}
            for target, receipt in receipts.items() if receipt["request_id"]
        } if receipts else None,
    }


def _available_candidate_matches(
    conn: sqlite3.Connection, candidate_id: int, expected: Mapping[str, Any],
) -> bool:
    row = get_media_subscription_candidate(candidate_id, connection=conn, refresh_expiry=False)
    return row is not None and row["status"] == "available" and dict(row) == expected


def update_media_subscription_candidate(
    candidate_id: int, *, expected_candidate: Mapping[str, Any] | None = None, **fields: Any,
) -> bool:
    allowed = {"status", "request_id", "expires_at"}
    assignments: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key in allowed:
            assignments.append(f"{key}=?")
            params.append(value)
    if not assignments:
        return False
    assignments.append("updated_at=?")
    params.extend((now(), candidate_id))
    with get_conn() as conn:
        if expected_candidate is not None:
            conn.execute("BEGIN IMMEDIATE")
            if not _available_candidate_matches(conn, candidate_id, expected_candidate):
                return False
        cur = conn.execute(
            f"UPDATE media_subscription_candidates SET {','.join(assignments)} WHERE id=?", params
        )
        return bool(cur.rowcount)


def _transfer_media_download_admissions_conn(
    conn: sqlite3.Connection,
    *,
    source_request_ids: Iterable[int],
    successor_request_id: int,
    targets: str,
    timestamp: str,
) -> int:
    """在认领新单的事务中移交重试目标，保留原单负责的其余目标。"""
    from app.repositories.download_requests import DownloadRequestRetryFenceError

    if not conn.in_transaction:
        raise DownloadRequestRetryFenceError("媒体下载准入接管事务已失效")
    source_ids = tuple(dict.fromkeys(value for value in source_request_ids))
    selected = set(download_target_backends(targets))
    if not source_ids or not selected:
        return 0
    placeholders = ",".join("?" for _ in source_ids)
    rows = conn.execute(
        "SELECT a.*,s.enabled,s.deleted_at,s.revision,r.targets,r.status AS request_status,"
        "r.qb_status,r.gy_status "
        "FROM media_download_admissions a "
        "JOIN media_subscriptions s ON s.id=a.subscription_id "
        "JOIN download_requests r ON r.id=a.request_id "
        f"WHERE a.request_id IN ({placeholders}) AND (a.status='failed' "
        "OR (a.status='processing' AND (a.retry_parent_id IS NOT NULL "
        "OR (r.status='completed' AND (r.qb_status='failed' OR r.gy_status='failed'))))) ORDER BY a.id",
        source_ids,
    ).fetchall()
    count = 0
    try:
        for row in rows:
            owned = set(download_target_backends(row["target_scope"] or row["targets"])) or selected
            request_targets = set(download_target_backends(row["targets"]))
            if row["status"] == row["request_status"] == "failed" and len(owned | request_targets) == 1:
                # 仅单目标整单失败可改选接收端。双目标重试保留另一端的归属。
                owned = selected
            transferring = owned & selected
            if not transferring:
                continue
            if not row["enabled"] or row["deleted_at"] is not None or row["revision"] != row["subscription_revision"]:
                raise DownloadRequestRetryFenceError(
                    "订阅已暂停、删除或配置已变更，未重新提交"
                )
            scope = "both" if len(transferring) == 2 else next(iter(transferring))
            retained = owned - transferring
            if retained:
                conn.execute(
                    "UPDATE media_download_admissions SET target_scope=?,updated_at=? WHERE id=?",
                    (next(iter(retained)), timestamp, row["id"]),
                )
                _sync_media_download_admissions_conn(conn, row["request_id"], timestamp)
                conn.execute(
                    "INSERT INTO media_download_admissions("
                    "media_key,tmdb_id,media_type,season,episode,subscription_id,subscription_revision,"
                    "candidate_id,request_id,target_scope,retry_parent_id,status,created_at,updated_at) "
                    "SELECT media_key,tmdb_id,media_type,season,episode,subscription_id,subscription_revision,"
                    "candidate_id,?,?,id,'dispatching',?,? FROM media_download_admissions WHERE id=?",
                    (successor_request_id, scope, timestamp, timestamp, row["id"]),
                )
            else:
                if row["candidate_id"] is not None and row["retry_parent_id"] is None:
                    candidate = conn.execute(
                        "UPDATE media_subscription_candidates SET request_id=?,updated_at=? "
                        "WHERE id=? AND subscription_id=? AND media_key=? "
                        "AND (request_id IS NULL OR request_id=?)",
                        (successor_request_id, timestamp, row["candidate_id"], row["subscription_id"],
                         row["media_key"], row["request_id"]),
                    )
                    if candidate.rowcount != 1:
                        raise DownloadRequestRetryFenceError("媒体候选关联已变化，未重新提交")
                conn.execute(
                    "UPDATE media_download_admissions SET request_id=?,target_scope=?,status='dispatching',"
                    "error='',completed_at=NULL,updated_at=? WHERE id=?",
                    (successor_request_id, scope, timestamp, row["id"]),
                )
            count += 1
    except sqlite3.IntegrityError as exc:
        raise DownloadRequestRetryFenceError("同一媒体已有活动下载准入，未重复提交") from exc
    return count


def list_active_media_download_admissions(subscription_id: int | None = None) -> list[sqlite3.Row]:
    params: list[Any] = []
    clause = ""
    if subscription_id is not None:
        clause = " AND a.subscription_id=?"
        params.append(subscription_id)
    with get_conn() as conn:
        return conn.execute(
            "SELECT a.*," + _ADMISSION_REQUEST_COLUMNS + " "
            "FROM media_download_admissions a LEFT JOIN download_requests r ON r.id=a.request_id "
            f"WHERE a.status IN {_ACTIVE_DOWNLOAD_ADMISSION_STATES}{clause} ORDER BY a.id",
            params,
        ).fetchall()


def get_active_media_download_request(media_key: str, target: str = "both") -> sqlite3.Row | None:
    """读取去重准入实际绑定的请求，供追更投影下载状态。"""
    with get_conn() as conn:
        return conn.execute(
            "SELECT r.id,r.status,r.qb_status,r.gy_status,r.attention_cleared_at "
            "FROM media_download_admissions a JOIN download_requests r ON r.id=a.request_id "
            f"WHERE a.media_key=? AND a.status IN {_ACTIVE_DOWNLOAD_ADMISSION_STATES} "
            "AND (?='both' OR a.target_scope IN ('','both',?)) ORDER BY a.id DESC LIMIT 1",
            (media_key, target, target),
        ).fetchone()


_ADMISSION_REQUEST_COLUMNS = (
    "r.status AS request_status,r.targets,r.error AS request_error,r.qb_status,r.gy_status,"
    "r.organize_started,r.organize_status,r.organize_error,r.strm_status,r.strm_error,"
    "r.local_import_status,r.local_import_error"
)


def _latest_admission_receipts(
    conn: sqlite3.Connection, column: Literal["subscription_id", "candidate_id"], ids: list[int],
) -> dict[tuple[int, str], dict[str, dict[str, Any]]]:
    if not ids:
        return {}
    rows = conn.execute(
        f"WITH latest AS (SELECT MAX(id) AS id FROM media_download_admissions "
        f"WHERE {column} IN (SELECT value FROM json_each(?)) GROUP BY {column},media_key,target_scope) "
        "SELECT a.id,a.subscription_id,a.candidate_id,a.media_key,a.request_id,a.target_scope,a.retry_parent_id,"
        "a.status AS admission_status,a.error AS admission_error,r.attention_cleared_at," + _ADMISSION_REQUEST_COLUMNS + " "
        "FROM latest JOIN media_download_admissions a ON a.id=latest.id "
        "LEFT JOIN download_requests r ON r.id=a.request_id ORDER BY a.id",
        (json.dumps(ids),),
    ).fetchall()
    receipts = {}
    for row in rows:
        selected = receipts.setdefault((row[column], row["media_key"]), {})
        targets = download_target_backends(row["target_scope"] or row["targets"]) or ("qb", "guangya")
        for target in targets:
            selected[target] = {**media_admission_receipt(row, target=target), "request_targets": row["targets"]}
    return receipts


def media_admission_receipt(row, *, target: str = "") -> dict[str, Any]:
    """从持久准入的目标范围投影实际受理与后处理状态。"""
    receipt = dict(row)
    receipt["status"] = receipt.get("request_status")
    receipt["error"] = receipt.get("request_error")
    scope = target or receipt.get("target_scope")
    if scope not in {"qb", "guangya"}:
        return receipt
    receipt["targets"] = scope
    selected_field, peer_fields = (
        ("qb_status", ("gy_status", "organize_status", "organize_started", "organize_error", "strm_status", "strm_error"))
        if scope == "qb" else
        ("gy_status", ("qb_status", "local_import_status", "local_import_error"))
    )
    selected_status = str(receipt.get(selected_field) or "")
    peer_status = receipt.get(peer_fields[0])
    receipt.update(dict.fromkeys(peer_fields, ""))
    if selected_status and peer_status:
        receipt["status"] = "submitted" if selected_status == "outcome_unknown" else selected_status
        if selected_status not in {"failed", "manual_review", "outcome_unknown"}:
            receipt["error"] = ""
    return receipt


def completed_request_target_error(request) -> str:
    """请求根 completed 仅代表传输已终止，不能掩盖用户所选目标的部分失败。"""
    request = dict(request)
    if ("completed" not in {request["status"], request.get("request_status")}
            and not (request.get("retry_parent_id") and request["status"] == "failed")):
        return ""
    targets = str(request["targets"] or "")
    failed = [label for target, label, key in (
        ("qb", "qB", "qb_status"), ("guangya", "光鸭", "gy_status"),
    ) if targets in {target, "both"} and str(request[key] or "") == "failed"]
    if not failed:
        return ""
    detail = str(request["error"] or "请在下载记录中仅重试失败目标")
    return redact_sensitive_text(f"下载目标未全部完成（{'、'.join(failed)}）：{detail}")[:500]


def _download_request_admission_projection(
    request, stamp: str,
) -> tuple[str, str, str | None] | None:
    """即时收尾、启动恢复和批量巡检共享的唯一请求状态投影。"""
    request_status = str(request["status"] or "")
    status = ""
    completed_at = None
    error = ""
    if target_error := completed_request_target_error(request):
        # 成功目标仍受本次准入保护；不能释放 media_key 后重新下载两个目标。
        status, error = "processing", target_error
    elif request_status == "cancelled":
        status = "cancelled"
        completed_at = stamp
        error = str(request["error"] or "下载请求已取消")[:500]
    elif request_status == "failed":
        status = "failed"
        completed_at = stamp
        error = str(request["error"] or "下载请求失败")[:500]
    elif request_status == "manual_review":
        status = "processing"
        error = str(request["error"] or "下载任务需要人工核验")[:500]
    elif request_status == "completed":
        issues = download_postprocess_issues(request)
        # 准入覆盖整组目标。单侧失败不能放行仍在执行、待人工核对或已成功的另一侧。
        failed = [item for item in issues if item["status"] == "failed"]
        failed_targets = {"qb" if item["key"] == "local_import" else "guangya" for item in failed}
        both = request["targets"] == "both" and request["qb_status"] == request["gy_status"] == "completed"
        # 用户已跳过整理时，STRM 失败仍由原下载承接到库存核对，避免自动再下发。
        if (failed and len(failed) == len(issues) and (not both or len(failed_targets) == 2)
                and not download_organize_was_skipped(request)):
            status = "failed"
            completed_at = stamp
            error = download_postprocess_failure(failed[0]["key"], failed[0]["error"])
        else:
            status = "processing"
            error = "；".join(f"{item['label']}：{item['error'] or '需要处理，请查看原任务；无需重复下载'}" for item in issues)
    elif request_status in {"submitted", "downloading"}:
        status = request_status
    else:
        return None
    return status, redact_sensitive_text(error)[:500], completed_at


def _sync_media_download_admissions_conn(
    conn: sqlite3.Connection,
    request_id: int | None,
    stamp: str,
) -> int:
    """在同一写事务中读取并发布准入；None 表示启动时的全部活跃绑定。"""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    scope = " AND a.request_id=?" if request_id is not None else ""
    params = (request_id,) if request_id is not None else ()
    try:
        rows = conn.execute(
            "SELECT a.id,a.target_scope,a.retry_parent_id," + _ADMISSION_REQUEST_COLUMNS + " "
            "FROM media_download_admissions a JOIN download_requests r ON r.id=a.request_id "
            "WHERE a.status IN ('claimed','dispatching','submitted','downloading','processing')"
            + scope,
            params,
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise
    updates = []
    for row in rows:
        projection = _download_request_admission_projection(media_admission_receipt(row), stamp)
        if projection is not None:
            status, error, completed_at = projection
            updates.append((status, error, completed_at, stamp, int(row["id"])))
    if not updates:
        return 0
    cur = conn.executemany(
        "UPDATE media_download_admissions SET status=?,error=?,completed_at=?,updated_at=? "
        "WHERE id=? AND status IN ('claimed','dispatching','submitted','downloading','processing')",
        updates,
    )
    return (cur.rowcount or 0)


def sync_media_download_admission_for_request(request_id: int) -> int:
    """将下载请求的当前根状态即时投影到仍活跃的媒体订阅准入。"""
    stamp = db.now()
    with db.get_conn() as conn:
        return _sync_media_download_admissions_conn(
            conn, request_id, stamp
        )


def reconcile_startup_media_download_admissions() -> tuple[int, int]:
    """启动时恢复崩溃窗口中的准入锁，并投影已绑定请求的真实状态。

    ``pending`` 请求尚未领取任何下载后端，可安全释放对应准入；下一次提交会
    复用该请求。进入 ``submitting`` 后的请求由数据库启动迁移改为
    ``manual_review``，这里会继续保持媒体锁，避免重复后端任务。
    """
    stamp = db.now()
    projected = 0
    released = 0
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        projected = _sync_media_download_admissions_conn(conn, None, stamp)

        try:
            stale = conn.execute(
                "UPDATE media_download_admissions SET status='released',error=?,"
                "completed_at=?,updated_at=? WHERE status IN ('claimed','dispatching') "
                "AND (request_id IS NULL OR EXISTS ("
                "SELECT 1 FROM download_requests r WHERE r.id=media_download_admissions.request_id "
                "AND r.status='pending'))",
                (
                    "启动恢复：下载尚未提交到后端，可安全重试",
                    stamp,
                    stamp,
                ),
            )
            released = (stale.rowcount or 0)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return 0, 0
            raise

    return projected, released


def reconcile_media_download_admissions(
    subscription_id: int,
    local_keys: Iterable[str],
    *,
    expected_revision: int | None = None,
) -> int:
    """单连接批量读取并以状态/revision 守卫同步下载准入状态。"""
    keys = {value for value in local_keys if value}
    stamp = db.now()
    updated = 0
    with db.get_conn() as conn:
        # status/revision CAS 不保护同状态下的新错误和后处理字段；
        # 读取请求快照到准入发布必须共享同一个 SQLite writer 顺序。
        conn.execute("BEGIN IMMEDIATE")
        revision_clause = ""
        query_params: list[Any] = [subscription_id]
        if expected_revision is not None:
            revision_clause = " AND s.revision=?"
            query_params.append(expected_revision)
        rows = conn.execute(
            "SELECT a.id,a.media_key,a.request_id,a.status AS admission_status,a.target_scope,a.retry_parent_id,"
            "r.id AS request_exists," + _ADMISSION_REQUEST_COLUMNS + ","
            "CASE WHEN a.retry_parent_id IS NOT NULL OR a.target_scope='both' "
            "OR s.download_target='both' OR r.targets='both' THEN "
            "(a.target_scope!='guangya' AND (" + download_target_unsettled_sql("'qb'") + ")) "
            "OR (a.target_scope!='qb' AND (" + download_target_unsettled_sql("'guangya'") + ")) "
            "ELSE 0 END AS target_unsettled "
            "FROM media_download_admissions a "
            "JOIN media_subscriptions s ON s.id=a.subscription_id "
            "LEFT JOIN download_requests r ON r.id=a.request_id "
            "WHERE a.subscription_id=? AND s.deleted_at IS NULL" + revision_clause + " "
            "AND a.status IN "
            "('claimed','dispatching','submitted','downloading','processing') "
            "ORDER BY a.id",
            query_params,
        ).fetchall()
        updates: list[tuple[Any, ...]] = []
        for row in rows:
            admission_id = int(row["id"])
            media_key = str(row["media_key"] or "")
            status = ""
            error = ""
            completed_at = None
            receipt = media_admission_receipt(row)
            pending_postprocess = any(item["status"] in POSTPROCESS_REVIEW_STATES
                                      for item in download_postprocess_issues(receipt))
            # 任一目标先入库只能证明媒体已可见，另一个目标继续独立跟踪交付。
            if (media_key in keys and not row["target_unsettled"] and not completed_request_target_error(receipt)
                    and not pending_postprocess and not download_request_review_stages(receipt)):
                status = "completed"
                completed_at = stamp
            else:
                request_id = int(row["request_id"] or 0)
                if not request_id:
                    continue
                if row["request_exists"] is None:
                    status = "failed"
                    error = "下载请求不存在"
                    completed_at = stamp
                else:
                    projection = _download_request_admission_projection(receipt, stamp)
                    if projection is None:
                        continue
                    status, error, completed_at = projection
            updates.append((
                status,
                error,
                completed_at,
                stamp,
                admission_id,
                str(row["admission_status"] or ""),
                subscription_id,
                expected_revision if expected_revision is not None else None,
                expected_revision if expected_revision is not None else None,
            ))
        if updates:
            before = conn.total_changes
            conn.executemany(
                "UPDATE media_download_admissions "
                "SET status=?,error=?,completed_at=?,updated_at=? "
                "WHERE id=? AND status=? AND EXISTS ("
                "SELECT 1 FROM media_subscriptions s "
                "WHERE s.id=? AND s.deleted_at IS NULL "
                "AND (? IS NULL OR s.revision=?)"
                ")",
                updates,
            )
            updated = conn.total_changes - before
    return updated


def claim_media_download_admission(
    *,
    media_key: str,
    tmdb_id: str,
    media_type: str,
    subscription_id: int,
    candidate_id: int,
    season: int | None,
    episode: int | None,
    subscription_revision: int,
    require_active_check: bool = False,
    automatic_target: str = "",
    claim: dict[str, str] | None = None,
    check_run_id: int | None = None,
    expected_candidate: Mapping[str, Any] | None = None,
) -> int | None:
    stamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        status_clause = ""
        active_params: list[Any] = [
            subscription_id, subscription_revision, candidate_id
        ]
        if require_active_check:
            status_clause = " AND s.status='checking'"
            if check_run_id is not None:
                status_clause += (
                    " AND EXISTS (SELECT 1 FROM media_subscription_runs r WHERE r.id=? "
                    "AND r.subscription_id=s.id AND r.subscription_revision=s.revision "
                    "AND r.status='running')"
                )
                active_params.append(check_run_id)
        active = conn.execute(
            "SELECT s.download_target FROM media_subscriptions s JOIN media_subscription_candidates c "
            "ON c.subscription_id=s.id WHERE s.id=? AND s.deleted_at IS NULL AND s.enabled=1 "
            "AND s.revision=? AND c.id=? AND c.status='available'" + status_clause,
            active_params,
        ).fetchone()
        if active is None or (
            expected_candidate is not None and not _available_candidate_matches(conn, candidate_id, expected_candidate)
        ):
            conn.rollback()
            return 0
        owners = conn.execute(
            "SELECT target_scope FROM media_download_admissions "
            f"WHERE media_key=? AND status IN {_ACTIVE_DOWNLOAD_ADMISSION_STATES}",
            (media_key,),
        ).fetchall()
        desired = automatic_target or str(active["download_target"])
        targets = download_target_backends(desired)
        covered = {target for owner in owners for target in download_target_backends(owner["target_scope"] or "both")}
        if require_active_check:
            covered.update(owner["target"] for owner in list_media_download_owners(
                (media_key,), desired, source="rss", connection=conn,
            ))
        remaining = [target for target in targets if target not in covered]
        if not remaining or (not require_active_check and len(remaining) != len(targets)):
            conn.rollback()
            return None
        dispatch_target = "both" if len(remaining) == 2 else remaining[0]
        cur = conn.execute(
            "INSERT INTO media_download_admissions("
            "media_key,tmdb_id,media_type,season,episode,subscription_id,subscription_revision,"
            "candidate_id,target_scope,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,'claimed',?,?)",
            (
                media_key, tmdb_id, media_type, season, episode,
                subscription_id, subscription_revision, candidate_id, dispatch_target, stamp, stamp,
            ),
        )
        assert cur.lastrowid is not None
        if claim is not None:
            claim["target"] = dispatch_target
        return cur.lastrowid


def begin_media_download_dispatch(
    admission_id: int,
    *,
    subscription_id: int,
    subscription_revision: int,
    require_active_check: bool = False,
    check_run_id: int | None = None,
    expected_candidate: Mapping[str, Any] | None = None,
) -> bool:
    """在外部副作用前原子领取下载；领取后该次提交不可再撤销。"""
    status_clause = ""
    stamp = now()
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        active_params: list[Any] = [subscription_id, subscription_revision]
        if require_active_check:
            status_clause = " AND status='checking'"
            if check_run_id is not None:
                status_clause += (
                    " AND EXISTS (SELECT 1 FROM media_subscription_runs r WHERE r.id=? "
                    "AND r.subscription_id=media_subscriptions.id "
                    "AND r.subscription_revision=media_subscriptions.revision "
                    "AND r.status='running')"
                )
                active_params.append(check_run_id)
        active = conn.execute(
            "SELECT 1 FROM media_subscriptions WHERE id=? AND deleted_at IS NULL AND enabled=1 "
            "AND revision=?" + status_clause,
            active_params,
        ).fetchone()
        if active is None or (
            expected_candidate is not None
            and not _available_candidate_matches(conn, int(expected_candidate["id"]), expected_candidate)
        ):
            conn.execute(
                "UPDATE media_download_admissions SET status='cancelled',error=?,completed_at=?,updated_at=? "
                "WHERE id=? AND status='claimed'",
                ("订阅或候选已变化，未提交下载", stamp, stamp, admission_id),
            )
            return False
        cur = conn.execute(
            "UPDATE media_download_admissions SET status='dispatching',updated_at=? "
            "WHERE id=? AND subscription_id=? AND subscription_revision=? AND status='claimed'",
            (stamp, admission_id, subscription_id, subscription_revision),
        )
        return cur.rowcount == 1


def update_media_download_admission(
    admission_id: int,
    *,
    expected_statuses: Iterable[str] | None = None,
    **fields: Any,
) -> bool:
    """更新准入；调用方可用 expected_statuses 防止迟到结果覆盖终态。"""
    allowed = {"status", "candidate_id", "request_id", "error", "completed_at"}
    assignments: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        if key in allowed:
            assignments.append(f"{key}=?")
            params.append(value)
    if not assignments:
        return False
    assignments.append("updated_at=?")
    params.append(now())
    where = "id=?"
    params.append(admission_id)
    normalized_statuses = tuple(dict.fromkeys(
        (value or "").strip() for value in (expected_statuses or ())
        if (value or "").strip()
    ))
    if normalized_statuses:
        placeholders = ",".join("?" for _ in normalized_statuses)
        where += f" AND status IN ({placeholders})"
        params.extend(normalized_statuses)
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE media_download_admissions SET {','.join(assignments)} WHERE {where}",
            params,
        )
        return bool(cur.rowcount)


def fail_unbound_media_download_admission(
    admission_id: int, error: str, *, expired_candidate: Mapping[str, Any] | None = None,
) -> bool:
    """仅释放尚未绑定请求的准入；一旦有关联请求便保守保持防重锁。"""
    stamp = now()
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE media_download_admissions SET status=?,error=?,"
            "completed_at=?,updated_at=? WHERE id=? AND request_id IS NULL "
            "AND status IN ('claimed','dispatching')",
            ("released" if expired_candidate is not None else "failed", (error or "")[:500], stamp, stamp, admission_id),
        )
        if cur.rowcount and expired_candidate is not None:
            candidate_id = int(expired_candidate["id"])
            if _available_candidate_matches(conn, candidate_id, expired_candidate):
                conn.execute(
                    "UPDATE media_subscription_candidates SET status='expired',updated_at=? WHERE id=?",
                    (stamp, candidate_id),
                )
        return bool(cur.rowcount)


def complete_media_download_admissions(media_keys: Iterable[str]) -> int:
    keys = [value for value in dict.fromkeys(media_keys) if value]
    if not keys:
        return 0
    placeholders = ",".join("?" for _ in keys)
    stamp = now()
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE media_download_admissions SET status='completed',completed_at=?,updated_at=? "
            f"WHERE media_key IN ({placeholders}) AND status IN "
            "('claimed','dispatching','submitted','downloading','processing')",
            [stamp, stamp, *keys],
        )
        return (cur.rowcount or 0)
