"""Emby / Jellyfin 多实例媒体反代的数据访问。"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

from app.modules.media_proxy_safety import safe_media_name
from app import database as db


def add_media_proxy_instance(
    *,
    name: str,
    server_type: str,
    config_source: str = "custom",
    upstream_url: str,
    api_key: str,
    listen_host: str,
    listen_port: int,
    local_root: str = "",
    trust_forwarded_headers: int = 0,
    trusted_proxy_cidrs_json: str = "[]",
    enabled: int = 1,
) -> int:
    timestamp = db.now()
    with db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO media_proxy_instances("
            "name,server_type,config_source,upstream_url,api_key,listen_host,listen_port,local_root,"
            "trust_forwarded_headers,trusted_proxy_cidrs_json,"
            "enabled,status,last_error,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                name,
                server_type,
                config_source,
                upstream_url,
                api_key,
                listen_host,
                listen_port,
                local_root,
                1 if trust_forwarded_headers else 0,
                (trusted_proxy_cidrs_json or "[]"),
                1 if enabled else 0,
                "stopped",
                "",
                timestamp,
                timestamp,
            ),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid


def list_media_proxy_instances() -> list[sqlite3.Row]:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM media_proxy_instances ORDER BY id ASC"
        ).fetchall()


def get_media_proxy_instance(instance_id: int) -> sqlite3.Row | None:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM media_proxy_instances WHERE id=?",
            (instance_id,),
        ).fetchone()


def update_media_proxy_instance(instance_id: int, fields: dict) -> bool:
    allowed = {
        "name", "server_type", "config_source", "upstream_url", "api_key", "listen_host",
        "listen_port", "local_root", "trust_forwarded_headers",
        "trusted_proxy_cidrs_json", "enabled", "status", "last_error",
    }
    sets: list[str] = []
    values: list = []
    for key, value in fields.items():
        if key not in allowed:
            continue
        sets.append(f"{key}=?")
        values.append(value)
    if not sets:
        return False
    sets.append("updated_at=?")
    values.extend([db.now(), instance_id])
    with db.get_conn() as conn:
        cur = conn.execute(
            f"UPDATE media_proxy_instances SET {', '.join(sets)} WHERE id=?",
            values,
        )
        return cur.rowcount > 0


def delete_media_proxy_instance(instance_id: int) -> bool:
    normalized_id = instance_id
    with db.get_conn() as conn:
        conn.execute(
            "DELETE FROM media_proxy_playback_records WHERE instance_id=?",
            (normalized_id,),
        )
        conn.execute(
            "DELETE FROM media_proxy_playback_sessions WHERE instance_id=?",
            (normalized_id,),
        )
        cur = conn.execute(
            "DELETE FROM media_proxy_instances WHERE id=?",
            (normalized_id,),
        )
        return cur.rowcount > 0


class MediaProxyBindingUpstreamChanged(ValueError):
    pass


def create_media_proxy_binding(
    *,
    instance_id: int,
    media_item_id: str,
    media_source_id: str,
    source_type: str,
    guangya_file_id: str = "",
    local_relative_path: str = "",
    enabled: int = 1,
    expected_upstream_identity: str | None = None,
) -> sqlite3.Row:
    """在同一事务内创建并回读绑定，避免并发删除造成响应竞态。"""
    from app.modules.media_server_profiles import media_proxy_binding_identity

    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        instance = conn.execute("SELECT * FROM media_proxy_instances WHERE id=?", (instance_id,)).fetchone()
        if instance is None:
            raise LookupError("媒体反代实例不存在")
        upstream_identity = media_proxy_binding_identity(instance)
        if expected_upstream_identity is not None and (
            not upstream_identity or upstream_identity != expected_upstream_identity
        ):
            raise MediaProxyBindingUpstreamChanged("上游媒体服务器已变更，请刷新实例列表后重新打开映射窗口")
        cur = conn.execute(
            "INSERT INTO media_proxy_bindings("
            "instance_id,upstream_identity,media_item_id,media_source_id,source_type,guangya_file_id,"
            "local_relative_path,enabled,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                instance_id,
                upstream_identity,
                media_item_id,
                media_source_id,
                source_type,
                guangya_file_id,
                local_relative_path,
                1 if enabled else 0,
                timestamp,
                timestamp,
            ),
        )
        assert cur.lastrowid is not None
        row = conn.execute(
            "SELECT * FROM media_proxy_bindings WHERE id=?",
            (cur.lastrowid,),
        ).fetchone()
        if row is None:  # pragma: no cover - 同事务内 INSERT 后必须可见
            raise RuntimeError("媒体绑定创建后无法回读")
        return row


def list_media_proxy_bindings(instance_id: int) -> list[sqlite3.Row]:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM media_proxy_bindings WHERE instance_id=? ORDER BY id ASC",
            (instance_id,),
        ).fetchall()


def get_media_proxy_binding(
    instance_id: int,
    item_ids: tuple[str, ...],
    source_ids: tuple[str, ...] = (),
    *,
    upstream_identity: str,
) -> sqlite3.Row | None:
    """精确版本优先于仅适用于单源项目的显式空源记录。"""
    if not upstream_identity:
        return None
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT b.* FROM media_proxy_bindings b "
            "JOIN json_each(?) item ON item.value=b.media_item_id "
            "LEFT JOIN json_each(?) source ON source.value=b.media_source_id "
            "WHERE b.instance_id=? AND b.upstream_identity=? AND b.enabled=1 "
            "AND (source.key IS NOT NULL OR b.media_source_id='') "
            "ORDER BY b.media_source_id='', item.key, source.key, b.id LIMIT 1",
            (json.dumps(item_ids), json.dumps(source_ids), instance_id, upstream_identity),
        ).fetchone()


def delete_media_proxy_binding(binding_id: int, instance_id: int | None = None) -> bool:
    with db.get_conn() as conn:
        if instance_id is None:
            cur = conn.execute(
                "DELETE FROM media_proxy_bindings WHERE id=?",
                (binding_id,),
            )
        else:
            cur = conn.execute(
                "DELETE FROM media_proxy_bindings WHERE id=? AND instance_id=?",
                (binding_id, instance_id),
            )
        return cur.rowcount > 0


_MEDIA_PROXY_ERROR_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_MEDIA_PROXY_ERROR_SECRET_RE = re.compile(
    r"(?i)(authorization\s*:\s*(?:bearer\s+)?|bearer\s+|"
    r"(?:api[_-]?key|token|access[_-]?token|refresh[_-]?token)\s*[=:]\s*)"
    r"[^\s,;]+"
)
_MEDIA_PROXY_RECORD_SOURCES = {
    "guangya", "upstream", "playback_info", "hls", "websocket", "unknown",
}
_MEDIA_PROXY_RECORD_MAX_ROWS = 10_000
_MEDIA_PROXY_RECORD_MAINTENANCE_INTERVAL = 512
_last_media_proxy_record_prune_key = ""
_media_proxy_record_writes_since_prune = 0
_media_proxy_record_maintenance_lock = threading.RLock()


def _redact_media_proxy_record_error(value: str) -> str:
    text = (value or "").replace("\r", " ").replace("\n", " ")[:4000]
    text = _MEDIA_PROXY_ERROR_URL_RE.sub("[URL]", text)
    text = _MEDIA_PROXY_ERROR_SECRET_RE.sub(lambda match: f"{match.group(1)}[REDACTED]", text)
    return text[:1000]


def _normalized_record_identity(value: str, limit: int = 255) -> str:
    return (value or "").strip()[:limit]


def _normalized_record_media_name(value: str, limit: int = 256) -> str:
    return safe_media_name(value, limit=limit)


def _delete_orphan_media_proxy_playback_sessions(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM media_proxy_playback_sessions "
        "WHERE id NOT IN ("
        "SELECT DISTINCT session_id FROM media_proxy_playback_records "
        "WHERE session_id IS NOT NULL"
        ")"
    )


def _prune_media_proxy_playback_records(
    conn: sqlite3.Connection, *, record_write: bool = False
) -> None:
    global _last_media_proxy_record_prune_key
    global _media_proxy_record_writes_since_prune
    with _media_proxy_record_maintenance_lock:
        interval = max(1, int(_MEDIA_PROXY_RECORD_MAINTENANCE_INTERVAL))
        if record_write:
            _media_proxy_record_writes_since_prune += 1
        current_day = datetime.now().strftime("%Y-%m-%d")
        prune_key = f"{db.resolve_db_path()}:{current_day}"
        interval_due = _media_proxy_record_writes_since_prune >= interval
        if not interval_due and _last_media_proxy_record_prune_key == prune_key:
            return

        # 采用低水位批量裁剪：维护之间最多新增 interval 条，仍保持
        # _MEDIA_PROXY_RECORD_MAX_ROWS 的严格上限，避免每次 302 都扫描 1 万行。
        trim_target = max(
            1,
            int(_MEDIA_PROXY_RECORD_MAX_ROWS) - interval,
        )
        _prune_playback_history(conn, retained_rows=trim_target)
        _last_media_proxy_record_prune_key = prune_key
        _media_proxy_record_writes_since_prune = 0


def _upsert_media_proxy_playback_session(
    conn: sqlite3.Connection,
    *,
    instance_id: int,
    session_key: str,
    media_item_id: str,
    media_source_id: str,
    media_name: str,
    guangya_file_id: str,
    route_class: str,
    source: str,
    status_code: int,
    cache_hit: bool,
    upstream_latency_ms: int,
    total_latency_ms: int,
    failure_stage: str,
    error: str,
    timestamp: str,
) -> int:
    conn.execute(
        "INSERT OR IGNORE INTO media_proxy_playback_sessions("
        "instance_id,session_key,media_item_id,media_source_id,media_name,"
        "guangya_file_id,started_at,last_request_at"
        ") VALUES(?,?,?,?,?,?,?,?)",
        (
            instance_id, session_key, media_item_id, media_source_id,
            media_name, guangya_file_id, timestamp, timestamp,
        ),
    )
    success_increment = 1 if 200 <= status_code <= 399 else 0
    error_increment = 1 if status_code == 0 or status_code >= 400 else 0
    cache_hit_increment = 1 if source == "guangya" and cache_hit else 0
    cache_miss_increment = 1 if source == "guangya" and not cache_hit else 0
    conn.execute(
        "UPDATE media_proxy_playback_sessions SET "
        "media_item_id=CASE WHEN ?<>'' THEN ? ELSE media_item_id END,"
        "media_source_id=CASE WHEN ?<>'' THEN ? ELSE media_source_id END,"
        "media_name=CASE WHEN ?<>'' THEN ? ELSE media_name END,"
        "guangya_file_id=CASE WHEN ?<>'' THEN ? ELSE guangya_file_id END,"
        "request_count=request_count+1,success_count=success_count+?,"
        "error_count=error_count+?,cache_hit_count=cache_hit_count+?,"
        "cache_miss_count=cache_miss_count+?,"
        "upstream_latency_ms_total=upstream_latency_ms_total+?,"
        "total_latency_ms_total=total_latency_ms_total+?,"
        "max_total_latency_ms=MAX(max_total_latency_ms,?),"
        "last_route_class=?,last_source=?,last_status_code=?,"
        "last_failure_stage=CASE WHEN ?<>'' THEN ? ELSE last_failure_stage END,"
        "last_error=CASE WHEN ?<>'' THEN ? ELSE last_error END,last_request_at=? "
        "WHERE instance_id=? AND session_key=?",
        (
            media_item_id, media_item_id,
            media_source_id, media_source_id,
            media_name, media_name,
            guangya_file_id, guangya_file_id,
            success_increment, error_increment,
            cache_hit_increment, cache_miss_increment,
            upstream_latency_ms, total_latency_ms, total_latency_ms,
            route_class, source, status_code,
            failure_stage, failure_stage, error, error, timestamp,
            instance_id, session_key,
        ),
    )
    row = conn.execute(
        "SELECT id FROM media_proxy_playback_sessions "
        "WHERE instance_id=? AND session_key=?",
        (instance_id, session_key),
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("播放会话摘要写入失败")
    return int(row["id"])


def record_media_proxy_playback_attempt(*, instance_id: int, route_class: str,
                                        method: str, status_code: int,
                                        source: str, cache_hit: bool = False,
                                        upstream_latency_ms: int = 0,
                                        total_latency_ms: int = 0,
                                        failure_stage: str = "",
                                        error: str = "",
                                        playback_session_key: str = "",
                                        media_item_id: str = "",
                                        media_source_id: str = "",
                                        guangya_file_id: str = "",
                                        media_name: str = "") -> int:
    route = (route_class or "unknown").strip()[:64] or "unknown"
    normalized_method = (method or "GET").strip().upper()[:12] or "GET"
    normalized_source = (source or "unknown").strip().lower()
    if normalized_source not in _MEDIA_PROXY_RECORD_SOURCES:
        normalized_source = "unknown"
    status = max(0, min((status_code or 0), 999))
    upstream_ms = max(0, min((upstream_latency_ms or 0), 86_400_000))
    total_ms = max(0, min((total_latency_ms or 0), 86_400_000))
    stage = (failure_stage or "").strip()[:64]
    safe_error = _redact_media_proxy_record_error(error)
    session_key = _normalized_record_identity(playback_session_key, 96)
    item_id = _normalized_record_identity(media_item_id)
    source_id = _normalized_record_identity(media_source_id)
    safe_media_name = _normalized_record_media_name(media_name)
    file_id = _normalized_record_identity(guangya_file_id, 512)
    timestamp = db.now()
    with db.get_conn() as conn:
        _prune_media_proxy_playback_records(
            conn, record_write=True
        )
        session_id = None
        if session_key:
            session_id = _upsert_media_proxy_playback_session(
                conn,
                instance_id=instance_id,
                session_key=session_key,
                media_item_id=item_id,
                media_source_id=source_id,
                media_name=safe_media_name,
                guangya_file_id=file_id,
                route_class=route,
                source=normalized_source,
                status_code=status,
                cache_hit=cache_hit,
                upstream_latency_ms=upstream_ms,
                total_latency_ms=total_ms,
                failure_stage=stage,
                error=safe_error,
                timestamp=timestamp,
            )
        cursor = conn.execute(
            "INSERT INTO media_proxy_playback_records("
            "instance_id,session_id,route_class,method,status_code,source,cache_hit,"
            "upstream_latency_ms,total_latency_ms,failure_stage,error,created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                instance_id, session_id, route, normalized_method, status,
                normalized_source, 1 if cache_hit else 0, upstream_ms, total_ms,
                stage, safe_error, timestamp,
            ),
        )
        assert cursor.lastrowid is not None
        record_id = cursor.lastrowid
        return record_id


def fail_media_proxy_playback_attempt(
    record_id: int, *, failure_stage: str, error: str,
) -> bool:
    """把已记录的响应头修正为上游取流失败，不增加请求或重建已清理记录。"""
    stage = (failure_stage or "upstream_stream").strip()[:64] or "upstream_stream"
    safe_error = _redact_media_proxy_record_error(error)
    with db.get_conn() as conn:
        # 读旧状态、修正记录与会话计数属于同一写事务；并发重复失败只折算一次。
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT session_id,status_code FROM media_proxy_playback_records WHERE id=?",
            (record_id,),
        ).fetchone()
        if row is None:
            return False
        status = int(row["status_code"])
        if status == 0:
            return True
        conn.execute(
            "UPDATE media_proxy_playback_records SET status_code=0,failure_stage=?,error=? WHERE id=?",
            (stage, safe_error, record_id),
        )
        if row["session_id"] is not None:
            # 回执可能倒序到达。沿会话索引取最新请求和最近非空诊断，与裁剪后的口径一致。
            conn.execute(
                """
                UPDATE media_proxy_playback_sessions SET
                    success_count=success_count-(:status BETWEEN 200 AND 399),
                    error_count=error_count+(:status<400),
                    last_status_code=(SELECT status_code FROM media_proxy_playback_records
                                      WHERE session_id=:session ORDER BY id DESC LIMIT 1),
                    last_failure_stage=(SELECT failure_stage FROM media_proxy_playback_records
                                        WHERE session_id=:session AND failure_stage<>'' ORDER BY id DESC LIMIT 1),
                    last_error=COALESCE((SELECT error FROM media_proxy_playback_records
                                         WHERE session_id=:session AND error<>'' ORDER BY id DESC LIMIT 1), '')
                WHERE id=:session
                """,
                {"status": status, "session": row["session_id"]},
            )
        return True


def _playback_filter_clauses(*, instance_id: int | None, status: str,
                             source: str, status_column: str,
                             source_column: str) -> tuple[list[str], list]:
    clauses = ["1=1"]
    params: list = []
    if instance_id is not None:
        clauses.append("instance_id=?")
        params.append(instance_id)
    normalized_status = (status or "").strip().lower()
    if normalized_status:
        if normalized_status == "success":
            clauses.append(f"{status_column} BETWEEN 200 AND 399")
        elif normalized_status == "error":
            clauses.append(f"({status_column}=0 OR {status_column}>=400)")
        elif normalized_status.isdigit():
            clauses.append(f"{status_column}=?")
            params.append(int(normalized_status))
        else:
            raise ValueError("播放记录状态筛选无效")
    normalized_source = (source or "").strip().lower()
    if normalized_source:
        if normalized_source not in _MEDIA_PROXY_RECORD_SOURCES:
            raise ValueError("播放记录来源筛选无效")
        clauses.append(f"{source_column}=?")
        params.append(normalized_source)
    return clauses, params


@contextmanager
def _playback_read_snapshot():
    """清理与多查询投影共用事务，维护跳过时也不混入后续播放写入。"""
    with db.get_conn() as conn:
        _prune_media_proxy_playback_records(conn)
        if not conn.in_transaction:
            conn.execute("BEGIN")
        yield conn


def list_media_proxy_playback_records(*, instance_id: int | None = None,
                                      session_id: int | None = None,
                                      unlinked: bool = False,
                                      status: str = "", source: str = "",
                                      page: int = 1, page_size: int = 50) -> dict:
    clauses, params = _playback_filter_clauses(
        instance_id=instance_id,
        status=status,
        source=source,
        status_column="status_code",
        source_column="source",
    )
    if session_id is not None and unlinked:
        raise ValueError("播放记录会话筛选冲突")
    if session_id is not None:
        clauses.append("session_id=?")
        params.append(session_id)
    elif unlinked:
        clauses.append("session_id IS NULL")
    normalized_page = max(1, (page or 1))
    normalized_size = max(1, min((page_size or 50), 200))
    where = " AND ".join(clauses)
    with _playback_read_snapshot() as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) AS count FROM media_proxy_playback_records WHERE {where}",
            params,
        ).fetchone()["count"])
        rows = conn.execute(
            "SELECT id,instance_id,session_id,route_class,method,status_code,source,cache_hit,"
            "upstream_latency_ms,total_latency_ms,failure_stage,error,created_at "
            f"FROM media_proxy_playback_records WHERE {where} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, normalized_size, (normalized_page - 1) * normalized_size],
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        total_ms = max(0, int(item["total_latency_ms"] or 0))
        upstream_ms = max(0, int(item["upstream_latency_ms"] or 0))
        item["internal_latency_ms"] = max(0, total_ms - upstream_ms)
        items.append(item)
    return {
        "items": items,
        "total": total,
        "page": normalized_page,
        "page_size": normalized_size,
    }


def list_media_proxy_playback_sessions(*, instance_id: int | None = None,
                                       status: str = "", source: str = "",
                                       page: int = 1, page_size: int = 20) -> dict:
    clauses, params = _playback_filter_clauses(
        instance_id=instance_id,
        status=status,
        source=source,
        status_column="last_status_code",
        source_column="last_source",
    )
    normalized_page = max(1, (page or 1))
    normalized_size = max(1, min((page_size or 20), 100))
    where = " AND ".join(clauses)
    legacy_clauses, legacy_params = _playback_filter_clauses(
        instance_id=instance_id,
        status=status,
        source=source,
        status_column="status_code",
        source_column="source",
    )
    legacy_clauses.append("session_id IS NULL")
    legacy_where = " AND ".join(legacy_clauses)
    with _playback_read_snapshot() as conn:
        total = int(conn.execute(
            f"SELECT COUNT(*) AS count FROM media_proxy_playback_sessions WHERE {where}",
            params,
        ).fetchone()["count"])
        unlinked_total = int(conn.execute(
            f"SELECT COUNT(*) AS count FROM media_proxy_playback_records WHERE {legacy_where}",
            legacy_params,
        ).fetchone()["count"])
        rows = conn.execute(
            "SELECT id,instance_id,media_item_id,media_source_id,media_name,guangya_file_id,"
            "request_count,success_count,error_count,cache_hit_count,cache_miss_count,"
            "upstream_latency_ms_total,total_latency_ms_total,max_total_latency_ms,"
            "last_route_class,last_source,last_status_code,last_failure_stage,last_error,"
            "started_at,last_request_at "
            f"FROM media_proxy_playback_sessions WHERE {where} "
            "ORDER BY last_request_at DESC,id DESC LIMIT ? OFFSET ?",
            [*params, normalized_size, (normalized_page - 1) * normalized_size],
        ).fetchall()
        session_ids = [int(row["id"]) for row in rows]
        stage_metrics = {}
        if session_ids:
            placeholders = ",".join("?" for _ in session_ids)
            metric_rows = conn.execute(
                "SELECT session_id,"
                "SUM(CASE WHEN source='playback_info' THEN 1 ELSE 0 END) "
                "AS playback_info_request_count,"
                "SUM(CASE WHEN source='playback_info' THEN total_latency_ms ELSE 0 END) "
                "AS playback_info_latency_ms_total,"
                "SUM(CASE WHEN route_class='guangya_direct' AND method='GET' "
                "AND status_code=302 "
                "THEN 1 ELSE 0 END) AS redirect_request_count,"
                "SUM(CASE WHEN route_class='guangya_direct' AND method='GET' "
                "AND status_code=302 "
                "THEN total_latency_ms ELSE 0 END) AS redirect_latency_ms_total,"
                "SUM(CASE WHEN route_class='guangya_direct' AND method='GET' "
                "AND status_code IN (200,206) THEN 1 ELSE 0 END) "
                "AS relay_request_count,"
                "SUM(CASE WHEN route_class='guangya_direct' AND method='GET' "
                "AND status_code IN (200,206) THEN total_latency_ms ELSE 0 END) "
                "AS relay_latency_ms_total,"
                "SUM(CASE WHEN method='HEAD' THEN 1 ELSE 0 END) "
                "AS head_probe_request_count "
                "FROM media_proxy_playback_records "
                f"WHERE session_id IN ({placeholders}) GROUP BY session_id",
                session_ids,
            ).fetchall()
            stage_metrics = {int(row["session_id"]): dict(row) for row in metric_rows}
    items = []
    for row in rows:
        item = dict(row)
        count = max(1, int(item["request_count"] or 0))
        item["average_total_latency_ms"] = int(item["total_latency_ms_total"] or 0) // count
        item["average_upstream_latency_ms"] = int(item["upstream_latency_ms_total"] or 0) // count
        metrics = stage_metrics.get(int(item["id"]), {})
        playback_count = int(metrics.get("playback_info_request_count") or 0)
        redirect_count = int(metrics.get("redirect_request_count") or 0)
        relay_count = int(metrics.get("relay_request_count") or 0)
        item["playback_info_request_count"] = playback_count
        item["redirect_request_count"] = redirect_count
        item["relay_request_count"] = relay_count
        item["head_probe_request_count"] = int(
            metrics.get("head_probe_request_count") or 0
        )
        item["average_playback_info_latency_ms"] = (
            int(metrics.get("playback_info_latency_ms_total") or 0) // playback_count
            if playback_count else 0
        )
        item["average_redirect_latency_ms"] = (
            int(metrics.get("redirect_latency_ms_total") or 0) // redirect_count
            if redirect_count else 0
        )
        item["average_relay_latency_ms"] = (
            int(metrics.get("relay_latency_ms_total") or 0) // relay_count
            if relay_count else 0
        )
        items.append(item)
    return {
        "items": items,
        "total": total,
        "page": normalized_page,
        "page_size": normalized_size,
        "unlinked_total": unlinked_total,
    }


def clear_media_proxy_playback_records(instance_id: int | None = None) -> int:
    with db.get_conn() as conn:
        if instance_id is None:
            cursor = conn.execute("DELETE FROM media_proxy_playback_records")
            conn.execute("DELETE FROM media_proxy_playback_sessions")
        else:
            cursor = conn.execute(
                "DELETE FROM media_proxy_playback_records WHERE instance_id=?",
                (instance_id,),
            )
            conn.execute(
                "DELETE FROM media_proxy_playback_sessions WHERE instance_id=?",
                (instance_id,),
            )
        return cursor.rowcount


def _playback_failure_filter(hours: int, instance_id: int | None) -> tuple[str, list]:
    normalized_hours = hours
    if normalized_hours not in {1, 6, 24, 72}:
        raise ValueError("播放故障摘要仅支持 1、6、24 或 72 小时")
    cutoff = (datetime.now() - timedelta(hours=normalized_hours)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    clauses = ["created_at>=?"]
    params: list = [cutoff]
    if instance_id is not None:
        clauses.append("instance_id=?")
        params.append(instance_id)
    where = " AND ".join(clauses)
    return where, params


def _playback_failure_summary(conn: sqlite3.Connection, where: str, params: list, hours: int) -> dict:
    totals = conn.execute(
        "SELECT COUNT(*) AS total,"
        "SUM(CASE WHEN status_code=0 OR status_code>=400 THEN 1 ELSE 0 END) AS failed,"
        "SUM(CASE WHEN cache_hit=1 THEN 1 ELSE 0 END) AS cache_hits,"
        "AVG(CASE WHEN total_latency_ms>=0 THEN total_latency_ms END) AS avg_latency "
        f"FROM media_proxy_playback_records WHERE {where}",
        params,
    ).fetchone()
    stages = conn.execute(
        "SELECT CASE WHEN TRIM(failure_stage)='' THEN 'unknown' ELSE failure_stage END AS value,"
        "COUNT(*) AS total FROM media_proxy_playback_records "
        f"WHERE {where} AND (status_code=0 OR status_code>=400) "
        "GROUP BY value ORDER BY total DESC,value LIMIT 8",
        params,
    ).fetchall()
    routes = conn.execute(
        "SELECT route_class AS value,COUNT(*) AS total "
        f"FROM media_proxy_playback_records WHERE {where} "
        "GROUP BY route_class ORDER BY total DESC,value LIMIT 8",
        params,
    ).fetchall()
    last = conn.execute(
        "SELECT MAX(created_at) AS last_seen FROM media_proxy_playback_records "
        f"WHERE {where}", params,
    ).fetchone()
    total = int(totals["total"] or 0) if totals else 0
    failed = int(totals["failed"] or 0) if totals else 0
    return {
        "window_hours": hours,
        "total_recorded": total,
        "failed": failed,
        "success": max(0, total - failed),
        "cache_hits": int(totals["cache_hits"] or 0) if totals else 0,
        "average_latency_ms": (
            round(float(totals["avg_latency"]), 1)
            if totals is not None and totals["avg_latency"] is not None else None
        ),
        "failure_stages": [
            {"stage": str(row["value"]), "count": int(row["total"])} for row in stages
        ],
        "route_classes": [
            {"route": str(row["value"]), "count": int(row["total"])} for row in routes
        ],
        "last_seen_at": str(last["last_seen"] or "") if last else "",
        "coverage": "recorded_proxy_requests_only",
    }


def get_media_proxy_playback_failure_summary(
    *, hours: int = 24, instance_id: int | None = None
) -> dict:
    """聚合固定时间窗内已记录的反代请求，不返回媒体身份或错误正文。"""
    where, params = _playback_failure_filter(hours, instance_id)
    with _playback_read_snapshot() as conn:
        return _playback_failure_summary(conn, where, params, hours)


def media_proxy_failure_facts(*, hours: int = 24, instance_id: int | None = None,
                              limit: int = 50, offset: int = 0) -> dict:
    """同一 SQLite 快照返回原故障汇总与完整已保存失败记录，明细可继续分页。"""
    if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
        raise ValueError("limit 必须在1-200之间，offset必须为非负整数")
    where, params = _playback_failure_filter(hours, instance_id)
    with _playback_read_snapshot() as conn:
        summary = _playback_failure_summary(conn, where, params, hours)
        rows = conn.execute(
            "SELECT * FROM media_proxy_playback_records WHERE " + where
            + " AND (status_code=0 OR status_code>=400) ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    items = [dict(row) for row in rows]
    total = summary["failed"]
    return {**summary, "items": items, "total": total, "returned": len(items),
            "has_more": offset + len(items) < total,
            "next_offset": offset + len(items) if offset + len(items) < total else None,
            "summary_group_limit": 8, "error_representation": "stored_redacted_text",
            "error_note": "error 是当次请求已脱敏的错误，最多保留1000字，不能还原上游原文。HTTP 404 只说明当次请求未找到对象，云盘文件现状需另行核实。",
            "latency_note": "耗时按整数毫秒记录。0 可能是取整或未取得计时，不能据此判断请求是否到达上游。"}


def _prune_playback_history(conn: sqlite3.Connection, *, retained_rows: int) -> None:
    conn.execute(
        "DELETE FROM media_proxy_playback_records "
        "WHERE created_at < datetime('now','-30 days','localtime')"
    )
    conn.execute(
        "DELETE FROM media_proxy_playback_records WHERE id IN ("
        "SELECT id FROM media_proxy_playback_records "
        "ORDER BY id DESC LIMIT -1 OFFSET ?"
        ")",
        (retained_rows,),
    )
    _delete_orphan_media_proxy_playback_sessions(conn)
    # 摘要与明细共用保留范围，也修正从旧版本留下的部分裁剪会话。
    conn.execute("""
        WITH retained AS (
            SELECT session_id, COUNT(*) AS request_count,
                   SUM(status_code BETWEEN 200 AND 399) AS success_count,
                   SUM(status_code=0 OR status_code>=400) AS error_count,
                   SUM(source='guangya' AND cache_hit=1) AS cache_hit_count,
                   SUM(source='guangya' AND cache_hit=0) AS cache_miss_count,
                   SUM(upstream_latency_ms) AS upstream_latency_ms_total,
                   SUM(total_latency_ms) AS total_latency_ms_total,
                   MAX(total_latency_ms) AS max_total_latency_ms,
                   MAX(id) AS last_id,
                   MAX(CASE WHEN failure_stage<>'' THEN id END) AS last_stage_id,
                   MAX(CASE WHEN error<>'' THEN id END) AS last_error_id
            FROM media_proxy_playback_records
            WHERE session_id IN (
                SELECT s.id FROM media_proxy_playback_sessions s
                WHERE s.request_count <> (
                    SELECT COUNT(*) FROM media_proxy_playback_records WHERE session_id=s.id
                )
            )
            GROUP BY session_id
        )
        UPDATE media_proxy_playback_sessions AS s
        SET request_count=retained.request_count,
            success_count=retained.success_count,
            error_count=retained.error_count,
            cache_hit_count=retained.cache_hit_count,
            cache_miss_count=retained.cache_miss_count,
            upstream_latency_ms_total=retained.upstream_latency_ms_total,
            total_latency_ms_total=retained.total_latency_ms_total,
            max_total_latency_ms=retained.max_total_latency_ms,
            last_route_class=latest.route_class,
            last_source=latest.source,
            last_status_code=latest.status_code,
            last_request_at=latest.created_at,
            last_failure_stage=COALESCE(last_stage.failure_stage, ''),
            last_error=COALESCE(last_error.error, '')
        FROM retained
        JOIN media_proxy_playback_records latest ON latest.id=retained.last_id
        LEFT JOIN media_proxy_playback_records last_stage ON last_stage.id=retained.last_stage_id
        LEFT JOIN media_proxy_playback_records last_error ON last_error.id=retained.last_error_id
        WHERE s.id=retained.session_id
    """)
