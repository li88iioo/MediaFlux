"""STRM 索引与变化目标队列的数据访问。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, overload
from app import database as db

if TYPE_CHECKING:
    from app.clients.guangya import GuangYaFile
    from app.modules.media_server_profiles import MediaRefreshIntent


_WEB_RUN_VISIBILITY_KEY = "strm_web_run_visibility:v1"
_WEB_RUNS = "FROM task_runs WHERE task_name='strm_sync'"
_WEB_RUN_VISIBLE = (
    "(id > COALESCE(json_extract(:visibility,'$.cutoff_id'),0) "
    "OR id IN (SELECT value FROM json_each(:visibility,'$.keep'))) "
    "AND id NOT IN (SELECT value FROM json_each(:visibility,'$.hidden'))"
)
_WEB_RUN_ELIGIBLE = "strm_web_run_is_finished(status,finished_at)"


def _web_run_is_finished(status: object, finished_at: object) -> bool:
    if not isinstance(status, str) or not isinstance(finished_at, str):
        return False
    state = status.strip().casefold()
    if state not in {"success", "completed"} and state not in db.STRM_RUN_ATTENTION:
        return False
    stamp = finished_at.strip()
    if not stamp or len(stamp) > 40:
        return False
    try:
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _web_run_history_params(conn: sqlite3.Connection) -> dict[str, Any]:
    conn.create_function("strm_web_run_is_finished", 2, _web_run_is_finished, deterministic=True)
    row = conn.execute("SELECT value FROM settings_kv WHERE key=?", (_WEB_RUN_VISIBILITY_KEY,)).fetchone()
    return {"visibility": row["value"] if row else "{}"}


def _web_run_clear_state(conn: sqlite3.Connection, params: dict[str, Any]) -> tuple[int, int, str]:
    digest = hashlib.sha256()
    count, newest_id = 0, 0
    for run_id, snapshot in conn.execute(
        f"SELECT id,json_array(id,status,finished_at) {_WEB_RUNS} "
        f"AND {_WEB_RUN_VISIBLE} AND {_WEB_RUN_ELIGIBLE} ORDER BY id DESC",
        params,
    ):
        if count == 0:
            newest_id = run_id
        count += 1
        digest.update(snapshot.encode("utf-8"))
    return count, newest_id, digest.hexdigest()[:32]


def query_strm_web_run_history(*, limit: int, offset: int) -> dict[str, Any]:
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        params = _web_run_history_params(conn)
        visible = f"{_WEB_RUNS} AND {_WEB_RUN_VISIBLE}"
        total = conn.execute(f"SELECT COUNT(*) {visible}", params).fetchone()[0]
        rows = conn.execute(
            f"SELECT * {visible} ORDER BY id DESC LIMIT :limit OFFSET :offset", {**params, "limit": limit, "offset": offset},
        ).fetchall()
        clearable_count, _, clear_digest = _web_run_clear_state(conn, params)
    returned = len(rows)
    has_more = offset + returned < total
    return {"items": rows, "total": total, "returned": returned, "has_more": has_more,
            "next_offset": offset + returned if has_more and returned else None,
            "clearable_count": clearable_count, "clear_digest": clear_digest}


def _web_run_history_row(
    conn: sqlite3.Connection, params: dict[str, Any], run_id: int | None,
) -> sqlite3.Row | None:
    query = f"SELECT *, ({_WEB_RUN_VISIBLE}) AS history_visible, {_WEB_RUN_ELIGIBLE} AS clearable {_WEB_RUNS}"
    if run_id is not None:
        return conn.execute(query + " AND id=:run_id", {**params, "run_id": run_id}).fetchone()
    return conn.execute(query + " ORDER BY id DESC LIMIT 1", params).fetchone()


def get_strm_web_run_detail(run_id: int | None) -> sqlite3.Row | None:
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        return _web_run_history_row(conn, _web_run_history_params(conn), run_id)


def clear_strm_web_run_history(*, run_id: int | None = None, expected_digest: str = "") -> int | None:
    """只更新 Web 历史可见范围。0 表示当前无法清除，None 表示指定记录不存在。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        params = _web_run_history_params(conn)
        visibility = json.loads(params["visibility"])
        cutoff_id = visibility.get("cutoff_id", 0)
        if run_id is not None:
            row = _web_run_history_row(conn, params, run_id)
            if row is None:
                return None
            if not row["history_visible"] or not row["clearable"]:
                return 0
            if run_id <= cutoff_id:
                visibility["keep"].remove(run_id)
            else:
                visibility.setdefault("hidden", []).append(run_id)
            count = 1
        else:
            count, newest_id, digest = _web_run_clear_state(conn, params)
            if not count or digest != expected_digest:
                return 0
            cutoff_id = max(cutoff_id, newest_id)
            # 截止线以内只保留当次仍可见、但尚不具备清除资格的记录。
            keep = [row["id"] for row in conn.execute(
                f"SELECT id {_WEB_RUNS} AND id<=:cutoff_id AND {_WEB_RUN_VISIBLE} AND NOT {_WEB_RUN_ELIGIBLE} ORDER BY id",
                {**params, "cutoff_id": cutoff_id},
            )]
            visibility = {"cutoff_id": cutoff_id, "keep": keep,
                          "hidden": [item for item in visibility.get("hidden", []) if item > cutoff_id]}
        db.kv_set_conn(conn, _WEB_RUN_VISIBILITY_KEY, json.dumps(visibility, separators=(",", ":")))
        return count


def strm_failure_selection(ids: list[int], *, status: str = "all") -> list[dict]:
    """在同一个读事务中分批读取明确 ID；不受列表默认页长或 SQLite 参数数限制。"""
    selected: list[dict] = []
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            placeholders = ",".join("?" for _ in batch)
            selected.extend(dict(row) for row in conn.execute(
                f"SELECT * FROM strm_failures WHERE id IN ({placeholders})"
                + (" AND status=?" if status != "all" else ""),
                [*batch, status] if status != "all" else batch,
            ).fetchall())
    return sorted(selected, key=lambda row: row["id"], reverse=True)


@dataclass(frozen=True)
class StrmRefreshPolicy:
    """本轮固定的刷新策略；索引提交与既有 outbox 共用一个事务。"""

    media_root: str = ""
    allow_emby: bool = True
    request_owners: Iterable[dict[str, Any]] | None = None
    enabled: bool = True
    refresh_targets: dict[str, MediaRefreshIntent] | None = None
    run_id: int | None = None

    def with_current_targets(self) -> StrmRefreshPolicy:
        from app.modules.media_server_profiles import capture_media_refresh_intents

        return replace(self, refresh_targets=capture_media_refresh_intents(allow_emby=self.allow_emby) if self.enabled else {})

    def __call__(self, targets: list[str]) -> None:
        """溢出统计和旧路径凭据共用本策略，只持久化，不唤醒消费者。"""
        if not self.enabled:
            return
        from app.modules.media_refresh import plan_refresh_targets

        planned = plan_refresh_targets(changed_dirs=targets, media_roots=[self.media_root], coalesce=False)
        enqueue_strm_refresh_paths(planned.targets, policy=self)

    def record(self, conn: sqlite3.Connection, paths: Iterable[object] | None) -> None:
        if not self.enabled:
            return
        from app.modules.media_refresh import plan_refresh_targets

        paths = _normalize_refresh_paths(paths)
        # 历史任务未保存媒体根，保留其明确目标；新任务按冻结的根规划目录。
        planned = (
            plan_refresh_targets(changed_paths=paths, media_roots=[self.media_root], coalesce=False)
            if self.media_root else plan_refresh_targets(changed_dirs=paths, coalesce=False)
        )
        targets = planned.targets
        if paths and not targets:
            raise ValueError("STRM 刷新目标超出冻结媒体根，拒绝丢弃刷新交接")
        if targets:
            _enqueue_strm_refresh_paths(
                conn, targets, stamp=db.now(), allow_emby=self.allow_emby, refresh_targets=self.refresh_targets,
                request_owners=self.request_owners,
                run_id=self.run_id,
            )


# 单条、批量与冲突替换使用相同 SQL，所有丢失旧索引的分支都保留凭据。
_RECORD_PATHS = (
    "INSERT OR IGNORE INTO strm_path_cleanup("
    "source,file_id,strm_path,content_fingerprint,created_at) "
    "SELECT source,file_id,strm_path,content_fingerprint,? FROM strm_index "
    "WHERE source=? AND COALESCE(strm_path,'')<>'' AND content_fingerprint<>'' "
)
_RECORD_DISPLACED_PATH = _RECORD_PATHS + "AND file_id=? AND strm_path<>?"
_UPSERT_STRM_INDEX = (
    "INSERT INTO strm_index(source,file_id,etag,size,filename,strm_path,"
    "content_fingerprint,created_at) VALUES(?,?,?,?,?,?,?,?) "
    "ON CONFLICT(source,file_id) DO UPDATE SET "
    "etag=excluded.etag,size=excluded.size,filename=excluded.filename,"
    "strm_path=excluded.strm_path,content_fingerprint=excluded.content_fingerprint,"
    "created_at=excluded.created_at"
)
_INSTALLATION_ROWS = (
    "SELECT * FROM strm_index WHERE source=? AND file_id=? "
    "UNION SELECT * FROM strm_index WHERE strm_path=? AND source=? "
    "UNION SELECT * FROM strm_index WHERE strm_path=? AND source=?"
)


def _takeover_prefix(source: str) -> str:
    return f"strm.video_takeover:{hashlib.sha256(source.encode()).hexdigest()}:"


@dataclass(frozen=True)
class StrmVideoTakeover:
    """跨进程保留已批准的旧目标替换，避免用新字节猜测旧索引的所有权。"""

    source: str
    paths: tuple[str, str]
    file_id: str
    etag: str
    size: int
    filename: str
    before: str
    after: str
    conflicting_file_ids: tuple[str, ...]
    refresh_policy: StrmRefreshPolicy | None
    owners: list[dict[str, Any]] = field(default_factory=list)
    failure_id: int | None = None
    committed: bool = False

    @property
    def key(self) -> str:
        return _takeover_prefix(self.source) + hashlib.sha256(self.paths[0].encode()).hexdigest()

    def _installation_rows(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        return [dict(row) for row in conn.execute(_INSTALLATION_ROWS, (
            self.source, self.file_id, self.paths[0], self.source, self.paths[1], self.source,
        ))]

    def _serialized(self) -> str:
        value = asdict(self)
        if self.failure_id is None:
            del value["failure_id"], value["committed"]
        return json.dumps(value, sort_keys=True)

    def persist(self) -> StrmVideoTakeover:
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            takeover = replace(self, owners=self._installation_rows(conn))
            key = takeover.key
            if conn.execute("SELECT 1 FROM settings_kv WHERE key=?", (key,)).fetchone():
                raise RuntimeError("STRM 接管凭据尚未结算，请重新同步")
            db.kv_set_conn(conn, key, takeover._serialized())
        return takeover

    def _settle(self, conn: sqlite3.Connection) -> None:
        if self.owners != self._installation_rows(conn):
            raise RuntimeError("STRM 接管凭据的原索引已变化，请核对本地文件")
        if not self._delete(conn):
            raise RuntimeError("STRM 接管凭据已变化，请重新同步")
        if self.failure_id is not None:
            # 人工重试已安装，刷新仍由原失败项的 ACK 持有。
            db.kv_set_conn(conn, self.key, replace(self, committed=True)._serialized())

    def _delete(self, conn: sqlite3.Connection) -> int:
        return conn.execute("DELETE FROM settings_kv WHERE key=? AND value=?", (
            self.key, self._serialized(),
        )).rowcount

    def discard(self) -> None:
        with db.get_conn() as conn:
            self._delete(conn)

    def commit(self) -> str:
        return upsert_strm_index(
            self.source, self.file_id, self.etag, self.size, self.filename, self.paths[0], self.after,
            conflicting_file_ids=self.conflicting_file_ids,
            refresh_policy=self.refresh_policy if self.failure_id is None else None, takeover=self,
        )


def list_strm_video_takeovers(source: str) -> list[StrmVideoTakeover]:
    prefix = _takeover_prefix(source)
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT value FROM settings_kv WHERE key>=? AND key<? ORDER BY key", (prefix, prefix + "g"),
        ).fetchall()
    takeovers = []
    for row in rows:
        value = json.loads(row["value"])
        policy = value["refresh_policy"]
        value["paths"] = tuple(value["paths"])
        value["conflicting_file_ids"] = tuple(value["conflicting_file_ids"])
        value["refresh_policy"] = StrmRefreshPolicy(**policy) if policy is not None else None
        takeovers.append(StrmVideoTakeover(**value))
    return takeovers


def _delete_conflicting_indexes(
    conn: sqlite3.Connection, source: str, conflicts: list[str], timestamp: str,
) -> None:
    values = list(dict.fromkeys(conflicts))
    for start in range(0, len(values), 500):
        chunk = values[start:start + 500]
        placeholders = ",".join("?" for _ in chunk)
        conn.execute(
            _RECORD_PATHS + f"AND file_id IN ({placeholders})", [timestamp, source, *chunk],
        )
        conn.execute(
            f"DELETE FROM strm_index WHERE source=? AND file_id IN ({placeholders})",
            [source, *chunk],
        )


def upsert_strm_index(
    source: str,
    file_id: str,
    etag: str,
    size: int,
    filename: str,
    strm_path: str,
    content_fingerprint: str = "",
    *,
    conflicting_file_ids: list[str] | tuple[str, ...] = (),
    refresh_policy: StrmRefreshPolicy | None = None,
    metadata_claim: dict[str, Any] | None = None,
    takeover: StrmVideoTakeover | None = None,
) -> str:
    """提交索引、冲突清理及本轮刷新意图；纯索引维护不传刷新策略。"""
    conflicts = [
        item
        for item in dict.fromkeys(
            value for value in conflicting_file_ids if value
        )
        if item != file_id
    ]
    with db.get_conn() as conn:
        if takeover is not None:
            conn.execute("BEGIN IMMEDIATE")
            takeover._settle(conn)
        if metadata_claim is not None:
            set_strm_metadata_refresh_handoff(
                metadata_claim, (strm_path, content_fingerprint), connection=conn,
            )
        previous = conn.execute(
            "SELECT strm_path FROM strm_index WHERE source=? AND file_id=?",
            (source, file_id),
        ).fetchone()
        conn.execute(
            _RECORD_DISPLACED_PATH, (db.now(), source, file_id, strm_path)
        )
        conn.execute(
            _UPSERT_STRM_INDEX,
            (
                source,
                file_id,
                etag,
                size,
                filename,
                strm_path,
                (content_fingerprint or ""),
                db.now(),
            ),
        )
        _delete_conflicting_indexes(conn, source, conflicts, db.now())
        if refresh_policy is not None:
            refresh_policy.record(conn, [strm_path])
        return str(previous["strm_path"] or "") if previous else ""


def upsert_strm_index_batch(
    source: str,
    items: list[dict[str, Any]],
    *, connection: sqlite3.Connection | None = None,
) -> None:
    """批量写入 STRM 索引并在同一事务内清理冲突文件索引。

    每个 item 包含:
    - file_id: str
    - etag: str
    - size: int
    - filename: str
    - strm_path: str
    - content_fingerprint: str (可选)
    - conflicting_file_ids: list[str] | tuple[str, ...] (可选)
    """
    if not items:
        return
    now_str = db.now()
    records = []
    all_conflicts: list[str] = []
    for item in items:
        file_id = str(item["file_id"])
        records.append((
            source,
            file_id,
            str(item.get("etag") or ""),
            int(item.get("size") or 0),
            str(item.get("filename") or ""),
            str(item.get("strm_path") or ""),
            str(item.get("content_fingerprint") or ""),
            now_str,
        ))
        conflicts = [
            str(value) for value in (item.get("conflicting_file_ids") or ())
            if str(value) and str(value) != file_id
        ]
        if conflicts:
            all_conflicts.extend(conflicts)

    with (nullcontext(connection) if connection is not None else db.get_conn()) as conn:
        if len({record[1] for record in records}) == len(records):
            # 常见的唯一 ID 批次保持 executemany；不同 ID 之间没有读写依赖。
            conn.executemany(
                _RECORD_DISPLACED_PATH,
                [(now_str, record[0], record[1], record[5]) for record in records],
            )
            conn.executemany(_UPSERT_STRM_INDEX, records)
        else:
            # 同 ID 连续改路径必须按顺序记旧值，不能丢失批次中的中间副本。
            for record in records:
                conn.execute(_RECORD_DISPLACED_PATH, (now_str, record[0], record[1], record[5]))
                conn.execute(_UPSERT_STRM_INDEX, record)
        _delete_conflicting_indexes(conn, source, all_conflicts, now_str)


def list_strm_index(
    source: str = "guangya", *, only_file_ids: set[str] | None = None,
) -> list[sqlite3.Row]:
    where = "source=?"
    params: list[Any] = [source]
    if only_file_ids is not None:
        where += " AND file_id IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(sorted(only_file_ids)))
    with db.get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM strm_index WHERE {where} ORDER BY id", params,
        ).fetchall()


def missing_strm_cleanup_ids(
    source_id: str, scanned_ids: set[str], *, metadata: bool, limit: int,
) -> set[str]:
    """仅提取此次清理会触及、但云端清单中未见的 ID，超限时多返回一项。"""
    sources = [f"guangya:{source_id}"]
    if metadata:
        sources.append(f"guangya-meta:{source_id}")
    missing: set[str] = set()
    with db.get_conn() as conn:
        rows = conn.execute(
            "WITH sources AS (SELECT value FROM json_each(?)) "
            "SELECT file_id FROM strm_index WHERE source IN sources "
            "UNION ALL SELECT file_id FROM strm_path_cleanup WHERE source IN sources "
            "UNION ALL SELECT file_id FROM strm_metadata_queue WHERE ? AND provider='guangya' "
            "AND source_id=? AND status<>'cancelled' "
            "UNION ALL SELECT file_id FROM strm_failures WHERE ? AND source_id=? "
            "AND action='metadata' AND status='open'",
            (json.dumps(sources), metadata, source_id, metadata, source_id),
        )
        for row in rows:
            file_id = row["file_id"]
            if file_id not in scanned_ids:
                missing.add(file_id)
                if len(missing) > limit:
                    break
    return missing


def list_strm_installation_rows(
    source: str, file_id: str, strm_paths: tuple[str, str],
) -> list[sqlite3.Row]:
    """读取当前项及同来源目标 owner；复用现有 ID/路径索引，不扫描整源。

    两种路径逐一等值查询，避免 IN 子查询使 SQLite 选择整源扫描。
    UNION 去重同 ID 同路径的行，但不截断冲突集合，保留所有权与回滚依据。
    调用方仍须在 STRM 写锁内查询后提交，不能跨任务缓存文件所有权快照。
    """
    with db.get_conn() as conn:
        return conn.execute(
            _INSTALLATION_ROWS,
            (source, file_id, strm_paths[0], source, strm_paths[1], source),
        ).fetchall()


def list_strm_file_owners(file_id: str) -> list[sqlite3.Row]:
    """枚举同一云端文件的 STRM 引用，避免单项删除破坏其他来源。"""
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM strm_index WHERE file_id=? AND source LIKE 'guangya:%'",
            (file_id,),
        ).fetchall()


def list_strm_path_owners(strm_path: str | Iterable[str]) -> list[sqlite3.Row]:
    """按路径索引分批查询全部来源；保留单路径调用，不扫描无关索引。"""
    paths = list(dict.fromkeys([strm_path] if isinstance(strm_path, str) else strm_path))
    if not paths:
        return []
    rows: list[sqlite3.Row] = []
    with db.get_conn() as conn:
        for start in range(0, len(paths), 500):
            batch = paths[start:start + 500]
            rows.extend(conn.execute(
                f"SELECT * FROM strm_index WHERE strm_path IN ({','.join('?' for _ in batch)})", batch,
            ).fetchall())
    return rows


def enqueue_strm_path_cleanup(items: list[dict[str, str]]) -> int:
    """历史副本使用与索引迁移相同的持久清理凭据；调用方提交后才能删文件。"""
    if not items:
        return 0
    stamp = db.now()
    records = []
    for item in items:
        values = tuple((item.get(key) or "") for key in (
            "source", "file_id", "strm_path", "content_fingerprint",
        ))
        if not all(values):
            raise ValueError("STRM 清理凭据缺少来源、文件、路径或指纹")
        records.append((*values, stamp))
    with db.get_conn() as conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO strm_path_cleanup("
            "source,file_id,strm_path,content_fingerprint,created_at) VALUES(?,?,?,?,?)",
            records,
        )
        return conn.total_changes - before


def list_strm_path_cleanup(
    source: str, *, after_id: int = 0, limit: int = 500,
    only_file_ids: set[str] | None = None,
) -> list[sqlite3.Row]:
    """按不可变 ID 分页；保留被所有权校验阻止的凭据而不阻塞后面的任务。"""
    where = "source=?"
    params: list[Any] = [source]
    if only_file_ids is not None:
        # 先由 (source,file_id) 覆盖索引定位，再按主键分页，避免 SQLite
        # 为满足 ORDER BY id 而选择 (source,id) 后遍历所有无关凭据。
        where = (
            "id IN (SELECT id FROM strm_path_cleanup WHERE source=? "
            "AND file_id IN (SELECT value FROM json_each(?)))"
        )
        params.append(json.dumps(sorted(only_file_ids)))
    params.extend((after_id, max(1, min(limit, 1000))))
    with db.get_conn() as conn:
        return conn.execute(
            f"SELECT * FROM strm_path_cleanup WHERE {where} AND id>? ORDER BY id LIMIT ?",
            params,
        ).fetchall()


def delete_strm_path_cleanup(ids: list[int]) -> None:
    if ids:
        with db.get_conn() as conn:
            conn.execute(
                "DELETE FROM strm_path_cleanup WHERE id IN (SELECT value FROM json_each(?))",
                (json.dumps(ids),),
            )


def list_strm_path_cleanup_sources(file_ids: set[str]) -> list[str]:
    """定位已确认删除对象的旧路径来源，不读取无关文件的清理凭据。"""
    with db.get_conn() as conn:
        return [row[0] for row in conn.execute(
            "SELECT DISTINCT source FROM strm_path_cleanup "
            "WHERE file_id IN (SELECT value FROM json_each(?)) "
            "AND (source LIKE 'guangya:%' OR source LIKE 'guangya-meta:%')",
            (json.dumps(sorted(file_ids)),),
        )]


def list_strm_index_by_prefix(prefix: str) -> list[sqlite3.Row]:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM strm_index WHERE source LIKE ? ORDER BY id",
            (f"{prefix}%",),
        ).fetchall()


def delete_strm_index_ids(
    source: str, file_ids: list[str], *,
    refresh_policy: StrmRefreshPolicy | None = None,
    refresh_paths: Iterable[object] | None = (),
) -> int:
    ids = list(dict.fromkeys(item for item in file_ids if item))
    if not ids:
        return 0
    placeholders = ",".join("?" for _ in ids)
    with db.get_conn() as conn:
        cur = conn.execute(
            f"DELETE FROM strm_index WHERE source=? AND file_id IN ({placeholders})",
            [source, *ids],
        )
        if refresh_policy is not None:
            refresh_policy.record(conn, refresh_paths)
        return cur.rowcount


def retire_deleted_strm_files(files: Iterable[dict[str, Any]]) -> dict[str, int]:
    """退役已确认回收的对象，不碰本地文件、不触发扫描或媒体库刷新。

    调用方持有 STRM_OPERATION_LOCK，防止扫描及元数据安装重建索引。
    提供 source_id 时核对调用方冻结的索引快照；仅提供 file_id 时退役该
    已确认回收对象的全部光鸭引用。旧路径凭据交由统一恢复器处理。
    """
    counts = {"strm_indexes_retired": 0, "metadata_jobs_cancelled": 0}
    stamp = db.now()
    files = list(files)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        scopes: dict[str, list[str]] = {}
        unscoped = [item["file_id"] for item in files if "source_id" not in item]
        if unscoped:
            rows = conn.execute(
                "WITH selected AS (SELECT value AS file_id FROM json_each(?)), "
                "paths AS (SELECT source,file_id FROM strm_index "
                "UNION ALL SELECT source,file_id FROM strm_path_cleanup) "
                "SELECT file_id,substr(source,instr(source,':')+1) AS source_id "
                "FROM paths WHERE file_id IN selected "
                "AND (source LIKE 'guangya:%' OR source LIKE 'guangya-meta:%') "
                "UNION SELECT file_id,source_id FROM strm_metadata_queue "
                "WHERE provider='guangya' AND file_id IN selected "
                "UNION SELECT file_id,source_id FROM strm_failures WHERE file_id IN selected",
                (json.dumps(unscoped),),
            ).fetchall()
            for row in rows:
                scopes.setdefault(row["file_id"], []).append(row["source_id"])
        for item in files:
            file_id = item["file_id"]
            sources = [item["source_id"]] if "source_id" in item else scopes.get(file_id, [])
            for source_id in sources:
                for prefix in ("guangya:", "guangya-meta:"):
                    source = prefix + source_id
                    row = conn.execute(
                        "SELECT * FROM strm_index WHERE source=? AND file_id=?",
                        (source, file_id),
                    ).fetchone()
                    if row is None:
                        continue
                    if "source_id" in item and (tuple(row[key] for key in ("etag", "size", "filename"))
                        != (item["etag"], item["size"], item["name"]) or (
                            prefix == "guangya:" and item.get("path") and
                            (row["strm_path"], row["content_fingerprint"])
                            != (item["path"], item["fingerprint"])
                        )):
                        raise ValueError("已回收对象的 STRM 索引身份发生变化，已保留索引等待核对")
                    if row["strm_path"]:
                        # 缺少指纹也保留凭据；清理器会拒绝删除，不能丢失归属。
                        conn.execute(
                            "INSERT OR IGNORE INTO strm_path_cleanup("
                            "source,file_id,strm_path,content_fingerprint,created_at) VALUES(?,?,?,?,?)",
                            (source, file_id, row["strm_path"], row["content_fingerprint"], stamp),
                        )
                    conn.execute("DELETE FROM strm_index WHERE id=?", (row["id"],))
                    counts["strm_indexes_retired"] += 1
                counts["metadata_jobs_cancelled"] += conn.execute(
                    _CANCEL_METADATA_JOB,
                    ("已确认云端对象移入回收站", stamp, "guangya", source_id, file_id),
                ).rowcount
                for action in ("generate", "metadata"):
                    db._resolve_strm_failure_for_item_conn(
                        conn, source_id, file_id, action, timestamp=stamp,
                    )
    return counts


# ===== STRM 伴随元数据下载队列 =====

DEFAULT_STRM_METADATA_LEASE_SECONDS = 900
DEFAULT_STRM_METADATA_MAX_ATTEMPTS = 6
# 跨租约恢复时，只有已换版本的任务丢弃前一版的重试计数。
_METADATA_RECLAIM_ATTEMPTS = (
    "attempts=CASE WHEN dirty THEN 0 ELSE attempts END,"
    "refresh_handoff_json=CASE WHEN dirty THEN '' ELSE refresh_handoff_json END,dirty=0,"
)

# 只有显式凭据参与取消判断。核对它仍指向当前索引，以排除安装后回滚。
_CANCELLABLE_METADATA_JOB = """
    job.status IN ('queued','retry_wait') AND CASE
      WHEN job.refresh_handoff_json<>'' THEN NOT EXISTS (
        SELECT 1 FROM strm_index AS installed
        WHERE installed.source='guangya-meta:' || job.source_id
          AND installed.file_id=job.file_id
          AND installed.strm_path=json_extract(job.refresh_handoff_json,'$.path')
          AND installed.content_fingerprint=json_extract(job.refresh_handoff_json,'$.fingerprint')
      )
      ELSE 1
    END
"""


def set_strm_metadata_refresh_handoff(
    claim: dict[str, Any],
    installed: tuple[str, str] | None = None,
    *,
    connection: sqlite3.Connection | None = None,
) -> None:
    """按当前租约记录安装证据，或在重新下载前清除已失效的证据。"""
    handoff = json.dumps({"path": installed[0], "fingerprint": installed[1]}) if installed is not None else ""
    with (nullcontext(connection) if connection is not None else db.get_conn()) as conn:
        updated = conn.execute(
            "UPDATE strm_metadata_queue SET refresh_handoff_json=? "
            "WHERE id=? AND status='running' AND dirty=0 AND revision=? AND lease_owner=? AND lease_generation=?",
            (handoff, claim["id"], claim["revision"], claim["lease_owner"], claim["lease_generation"]),
        ).rowcount
        if updated != 1:
            raise RuntimeError("STRM 元数据任务的快照或租约已变化")


def _metadata_snapshot(item: dict[str, Any], *, enqueue: bool = False) -> tuple[str, ...]:
    policy = StrmRefreshPolicy(**(
        item.get("refresh_policy") or json.loads(item.get("refresh_policy_json") or "{}")
    ))
    if enqueue and policy.refresh_targets is None:
        policy = policy.with_current_targets()
    return (
        str(item.get("source_name") or ""),
        str(item.get("parent_id") or ""),
        str(item.get("filename") or ""),
        str(item.get("etag") or ""),
        str(max(0, int(item.get("size") or 0))),
        _normalize_rel_dir(item.get("rel_dir")),
        str(item.get("target_rel_path") or ""),
        json.dumps(asdict(policy), ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    )


def _sanitize_metadata_error(value: object) -> str:
    from app.logger import redact_sensitive_text

    return redact_sensitive_text(str(value or ""))[:500]


def enqueue_strm_metadata_jobs(
    items: Iterable[object] | None,
    *,
    provider: str = "guangya",
    max_attempts: int = DEFAULT_STRM_METADATA_MAX_ATTEMPTS,
    replace_competitors: bool = False,
) -> dict[str, int]:
    """按远端 file_id 幂等登记最新元数据快照，不持久化短效下载直链。"""
    normalized = [dict(item) for item in (items or []) if isinstance(item, dict)]
    result = {"created": 0, "updated": 0, "dirty": 0, "deduped": 0}
    if not normalized:
        return result
    stamp = db.now()
    safe_max_attempts = max(1, (max_attempts or DEFAULT_STRM_METADATA_MAX_ATTEMPTS))
    winners: dict[tuple[str, str], dict[str, str]] = {}
    with db.get_conn() as conn:
        if replace_competitors:
            conn.execute("BEGIN IMMEDIATE")
        for item in normalized:
            source_id = str(item.get("source_id") or "").strip()
            file_id = str(item.get("file_id") or "").strip()
            filename = str(item.get("filename") or "").strip()
            if not source_id or not file_id or not filename:
                continue
            snapshot = _metadata_snapshot(item, enqueue=True)
            if replace_competitors and snapshot[6]:
                media_root = json.loads(snapshot[7])["media_root"]
                winners.setdefault((source_id, media_root), {})[snapshot[6]] = file_id
            row = conn.execute(
                "SELECT * FROM strm_metadata_queue WHERE provider=? AND source_id=? AND file_id=?",
                ((provider or "guangya"), source_id, file_id),
            ).fetchone()
            values = (*snapshot[:4], int(snapshot[4]), *snapshot[5:], safe_max_attempts)
            if row is None:
                conn.execute(
                    "INSERT INTO strm_metadata_queue("
                    "provider,source_id,source_name,file_id,parent_id,filename,etag,size,"
                    "rel_dir,target_rel_path,refresh_policy_json,status,max_attempts,next_attempt_at,created_at,updated_at"
                    ") VALUES(?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?)",
                    (
                        (provider or "guangya"), source_id, snapshot[0], file_id,
                        snapshot[1], snapshot[2], snapshot[3], int(snapshot[4]),
                        snapshot[5], snapshot[6], snapshot[7], safe_max_attempts, stamp, stamp, stamp,
                    ),
                )
                result["created"] += 1
                continue

            previous = _metadata_snapshot(dict(row))
            previous_policy = json.loads(previous[7])
            new_policy = json.loads(snapshot[7])
            previous_policy.pop("refresh_targets", None)
            new_policy.pop("refresh_targets", None)
            status = str(row["status"] or "queued")
            force = bool(item.get("force"))
            # 已核验需要重新安装的扫描废弃上一版交接凭据。
            changed = previous[:7] != snapshot[:7] or previous_policy != new_policy or (force and bool(row["refresh_handoff_json"]))
            if not changed and not (force and status == "completed"):
                # 路径映射变化不触发重新下载，也不改写已登记的原刷新目标。
                values = (*values[:7], row["refresh_policy_json"], safe_max_attempts)
            if status == "running":
                conn.execute(
                    "UPDATE strm_metadata_queue SET source_name=?,parent_id=?,filename=?,etag=?,"
                    "size=?,rel_dir=?,target_rel_path=?,refresh_policy_json=?,max_attempts=?,dirty=?,"
                    "refresh_handoff_json=CASE WHEN ? THEN '' ELSE refresh_handoff_json END,"
                    "revision=revision+?,updated_at=? WHERE id=?",
                    (*values, 1 if changed else int(row["dirty"] or 0), int(changed), int(changed),
                     stamp, int(row["id"])),
                )
                result["dirty" if changed else "deduped"] += 1
                continue
            if not changed and status == "failed" and not force:
                result.setdefault("failed", 0)
                result["failed"] += 1
                continue
            if not changed and status in {"completed", "retry_wait", "queued"} and not (
                force and status == "completed"
            ):
                conn.execute(
                    "UPDATE strm_metadata_queue SET source_name=?,parent_id=?,filename=?,etag=?,"
                    "size=?,rel_dir=?,target_rel_path=?,refresh_policy_json=?,max_attempts=?,updated_at=? WHERE id=?",
                    (*values, stamp, int(row["id"])),
                )
                result["deduped"] += 1
                continue
            conn.execute(
                "UPDATE strm_metadata_queue SET source_name=?,parent_id=?,filename=?,etag=?,"
                "size=?,rel_dir=?,target_rel_path=?,refresh_policy_json=?,status='queued',dirty=0,revision=revision+1,"
                "refresh_handoff_json='',attempts=0,max_attempts=?,next_attempt_at=?,last_attempt_at=NULL,completed_at=NULL,"
                "lease_owner='',lease_until=0,last_error_type='',last_error='',updated_at=? WHERE id=?",
                (*values, stamp, stamp, int(row["id"])),
            )
            result["updated"] += 1
        for (source_id, media_root), paths in winners.items():
            result["cancelled"] = result.get("cancelled", 0) + _cancel_competing_strm_metadata_jobs(
                conn, source_id, paths, provider or "guangya", stamp, media_root,
            )
    return result


def claim_due_strm_metadata_jobs(
    *,
    owner: str,
    provider: str = "guangya",
    lease_seconds: int = DEFAULT_STRM_METADATA_LEASE_SECONDS,
    limit: int = 1,
) -> list[dict[str, Any]]:
    """原子领取到期元数据任务；lease_generation 隔离迟到 worker。"""
    stamp = db.now()
    now_epoch = time.time()
    deadline = now_epoch + max(1, (lease_seconds or 1))
    claimed: list[dict[str, Any]] = []
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id FROM strm_metadata_queue WHERE provider=? AND ("
            "(status IN ('queued','retry_wait') AND next_attempt_at<=?) OR "
            "(status='running' AND lease_until<=?)) "
            "ORDER BY next_attempt_at,id LIMIT ?",
            ((provider or "guangya"), stamp, now_epoch, max(1, (limit or 1))),
        ).fetchall()
        for row in rows:
            claimed_row = conn.execute(
                f"UPDATE strm_metadata_queue SET status='running',{_METADATA_RECLAIM_ATTEMPTS}"
                "lease_owner=?,"
                "lease_until=?,lease_generation=lease_generation+1,last_attempt_at=?,updated_at=? "
                "WHERE id=? RETURNING *",
                (owner or "", deadline, stamp, stamp, row["id"]),
            ).fetchone()
            claimed.append(dict(claimed_row))
    return claimed


def renew_strm_metadata_job_lease(
    job_id: int,
    *,
    expected_owner: str,
    expected_lease_generation: int,
    lease_seconds: int = DEFAULT_STRM_METADATA_LEASE_SECONDS,
) -> bool:
    """续租当前元数据任务；owner 或代次变化时拒绝迟到 worker。"""
    owner = (expected_owner or "").strip()
    if not owner:
        return False
    deadline = time.time() + max(1, (lease_seconds or 1))
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE strm_metadata_queue SET lease_until=?,updated_at=? "
            "WHERE id=? AND status='running' AND lease_owner=? AND lease_generation=?",
            (
                deadline, db.now(), job_id, owner,
                expected_lease_generation,
            ),
        )
        return cur.rowcount == 1


def settle_strm_metadata_job(
    job_id: int,
    *,
    expected_lease_generation: int,
    expected_revision: int,
    expected_owner: str = "",
    refresh_paths: Iterable[object] | None = (),
    cancel_reason: str = "",
) -> str:
    """按租约交接成功或取消；快照已变化时只重新排队最新版本。"""
    stamp = db.now()
    with db.get_conn() as conn:
        # 把快照判定和终态更新放在同一写事务内，避免扫描线程在两条 SQL
        # 之间写入 dirty/revision 后又被迟到的 completed 覆盖。
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status,dirty,revision,lease_owner,lease_generation,source_id,file_id,refresh_policy_json,refresh_handoff_json "
            "FROM strm_metadata_queue WHERE id=?",
            (job_id,),
        ).fetchone()
        if (
            row is None or str(row["status"]) != "running"
            or int(row["lease_generation"] or 0) != expected_lease_generation
            or (expected_owner and str(row["lease_owner"] or "") != expected_owner)
        ):
            return "stale"
        requeue = bool(row["dirty"]) or int(row["revision"] or 0) != expected_revision
        status = "queued" if requeue else "cancelled" if cancel_reason else "completed"
        cancelled = status == "cancelled"
        cur = conn.execute(
            "UPDATE strm_metadata_queue SET status=?,dirty=0,attempts=0,next_attempt_at=?,"
            "completed_at=?,lease_owner='',lease_until=0,last_error_type=?,last_error=?,"
            "refresh_handoff_json='',updated_at=? WHERE id=? AND status='running' AND lease_generation=?",
            (
                status, stamp, stamp if status == "completed" else None,
                "Cancelled" if cancelled else "", _sanitize_metadata_error(cancel_reason) if cancelled else "",
                stamp, job_id,
                expected_lease_generation,
            ),
        )
        if cur.rowcount != 1:
            return "stale"
        if status == "completed":
            handoff = row["refresh_handoff_json"]
            paths = [json.loads(handoff)["path"]] if handoff else refresh_paths
            StrmRefreshPolicy(**json.loads(row["refresh_policy_json"] or "{}")).record(conn, paths)
            db._resolve_strm_failure_for_item_conn(
                conn, str(row["source_id"]), str(row["file_id"]), "metadata", timestamp=stamp,
            )
        return status


def _normalize_refresh_paths(paths: Iterable[object] | None) -> tuple[str, ...]:
    return tuple(dict.fromkeys(
        str(path or "").strip()
        for path in (paths or ())
        if str(path or "").strip()
    ))


def _enqueue_strm_refresh_paths(
    conn: sqlite3.Connection,
    paths: Iterable[object] | None,
    *,
    stamp: str,
    allow_emby: bool,
    refresh_targets: dict[str, MediaRefreshIntent] | None,
    request_owners: Iterable[dict[str, Any]] | None = None,
    run_id: int | None = None,
) -> list[dict[str, Any]]:
    from app.repositories.strm_request_ownership import (
        _attach_request_work,
        refresh_work_key,
    )
    if refresh_targets is not None and not allow_emby:
        refresh_targets = {key: value for key, value in refresh_targets.items() if key != "emby"}
    intent = refresh_targets
    if run_id is not None:
        intent = {**(refresh_targets or {}), "_strm_run_id": run_id}
    intent_json = json.dumps(intent, separators=(",", ":")) if intent is not None else None
    entries: list[dict[str, Any]] = []
    for path in _normalize_refresh_paths(paths):
        token = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO strm_refresh_outbox("
            "path,allow_emby,event_token,created_at,updated_at,refresh_intent_json) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(path,allow_emby) DO UPDATE SET "
            "event_token=excluded.event_token,updated_at=excluded.updated_at,refresh_intent_json=excluded.refresh_intent_json",
            (path, int(allow_emby), token, stamp, stamp, intent_json),
        )
        _attach_request_work(conn, request_owners, "refresh", refresh_work_key(path, allow_emby))
        entries.append({"path": path, "allow_emby": allow_emby, "event_token": token,
                        "refresh_targets": refresh_targets, "run_id": run_id})
    return entries


def enqueue_strm_refresh_paths(
    paths: Iterable[object] | None, *, allow_emby: bool = True, request_owners: Iterable[dict[str, Any]] | None = None,
    policy: StrmRefreshPolicy | None = None,
) -> list[dict[str, Any]]:
    """持久登记变化，返回本次写入的事件快照；交接只允许确认该快照。"""
    policy = policy if policy is not None else StrmRefreshPolicy(
        allow_emby=allow_emby, request_owners=request_owners,
    ).with_current_targets()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _enqueue_strm_refresh_paths(
            conn, paths, stamp=db.now(), allow_emby=policy.allow_emby,
            refresh_targets=policy.refresh_targets, request_owners=policy.request_owners,
            run_id=policy.run_id,
        )


def resolve_strm_failure_with_refresh(
    failure_id: int, paths: Iterable[object] | None, *, allow_emby: bool = True,
    expected_status: str = "retrying", metadata_job: dict[str, Any] | None = None,
    refresh_targets: dict[str, MediaRefreshIntent] | None = None,
    takeover_source: str = "",
) -> bool:
    """失败恢复、同快照后台队列 ACK 与刷新意图同事务；不重新排队已安装文件。"""
    if refresh_targets is None:
        refresh_targets = StrmRefreshPolicy(allow_emby=allow_emby).with_current_targets().refresh_targets
    stamp = db.now()
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE strm_failures SET status='resolved',updated_at=?,resolved_at=? "
            "WHERE id=? AND status=?",
            (stamp, stamp, failure_id, expected_status),
        )
        if cur.rowcount != 1:
            # 冷接管可能遇到用户已明确清除的旧台账；仍需结清已安装路径的刷新。
            if not takeover_source or expected_status != "open":
                return False
            retained = conn.execute("SELECT status FROM strm_failures WHERE id=?", (failure_id,)).fetchone()
            if retained is not None and retained["status"] != "resolved":
                return False
        if metadata_job is not None:
            job = conn.execute(
                "SELECT * FROM strm_metadata_queue WHERE provider='guangya' "
                "AND source_id=? AND file_id=? AND status='failed'",
                (metadata_job["source_id"], metadata_job["file_id"]),
            ).fetchone()
            if job is not None:
                policy = StrmRefreshPolicy(**json.loads(job["refresh_policy_json"] or "{}"))
                installed_policy = StrmRefreshPolicy(**metadata_job["refresh_policy"])
                # 显示名不是文件身份；已取消/活跃/新快照及冻结旧根的任务不能被覆盖。
                same_file = _metadata_snapshot(dict(job))[1:7] == _metadata_snapshot(metadata_job)[1:7]
                same_root = not policy.media_root or policy.media_root == installed_policy.media_root
                if same_file and same_root:
                    conn.execute(
                        "UPDATE strm_metadata_queue SET status='completed',dirty=0,attempts=0,"
                        "next_attempt_at=?,completed_at=?,lease_owner='',lease_until=0,"
                        "last_error_type='',last_error='',refresh_handoff_json='',"
                        "updated_at=? WHERE id=? AND status='failed'",
                        (stamp, stamp, stamp, job["id"]),
                    )
                    # 原后台任务的刷新范围及下载归属继续履约，不借人工重试扩大其权限。
                    policy.record(conn, [metadata_job["installed_path"]])
        _enqueue_strm_refresh_paths(conn, paths, stamp=stamp, allow_emby=allow_emby, refresh_targets=refresh_targets)
        if takeover_source:
            prefix = _takeover_prefix(takeover_source)
            conn.execute(
                "DELETE FROM settings_kv WHERE key>=? AND key<? "
                "AND json_extract(value,'$.failure_id')=? AND json_extract(value,'$.committed')=1",
                (prefix, prefix + "g", failure_id),
            )
        return True


def list_strm_refresh_entries(*, limit: int | None = 5000, run_id: int | None = None) -> list[dict[str, Any]]:
    """读取未被统一队列接管的事件快照，保留 provider 边界和条件 ACK 令牌。"""
    safe_limit = -1 if limit is None else max(1, min((limit or 5000), 20000))
    where = "WHERE json_extract(refresh_intent_json,'$._strm_run_id')=? " if run_id is not None else ""
    params = (run_id, safe_limit) if run_id is not None else (safe_limit,)
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT path,allow_emby,event_token,refresh_intent_json FROM strm_refresh_outbox "
            + where + "ORDER BY updated_at,path,allow_emby LIMIT ?",
            params,
        ).fetchall()
    entries = []
    for row in rows:
        intent = json.loads(row["refresh_intent_json"]) if row["refresh_intent_json"] is not None else None
        origin = intent.pop("_strm_run_id", None) if intent is not None else None
        entries.append({"path": row["path"], "allow_emby": bool(row["allow_emby"]), "event_token": row["event_token"],
                        "refresh_targets": intent, "run_id": origin})
    return entries


def count_strm_refresh_paths() -> int:
    with db.get_conn() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) FROM strm_refresh_outbox"
        ).fetchone()[0] or 0)


def acknowledge_strm_refresh_paths(entries: list[dict[str, Any]]) -> int:
    """只确认已交接的事件版本；迟到 ACK 不得删除同路径的新变化。"""
    params = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("STRM 刷新确认必须携带事件快照")
        path = str(entry.get("path") or "").strip()
        token = str(entry.get("event_token") or "").strip()
        if not path or not token or "allow_emby" not in entry:
            raise ValueError("STRM 刷新确认缺少路径、provider 边界或事件令牌")
        params.append((path, int(bool(entry["allow_emby"])), token))
    if not params:
        return 0
    from app.repositories.strm_request_ownership import (
        _complete_request_work,
        refresh_work_key,
    )
    removed = 0
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        stamp = db.now()
        for path, allow_emby, token in params:
            cur = conn.execute(
                "DELETE FROM strm_refresh_outbox WHERE path=? AND allow_emby=? AND event_token=?",
                (path, allow_emby, token),
            )
            if cur.rowcount == 1:
                _complete_request_work(conn, "refresh", refresh_work_key(path, bool(allow_emby)), stamp)
                removed += 1
    return removed


def strm_metadata_job_is_current(
    job_id: int, *, expected_lease_generation: int, expected_revision: int,
    expected_owner: str = "",
) -> bool:
    """提交文件前复核任务仍由当前 worker 持有且快照未被更新/取消。"""
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT status,dirty,revision,lease_owner,lease_generation "
            "FROM strm_metadata_queue WHERE id=?",
            (job_id,),
        ).fetchone()
    return (row is not None
        and str(row["status"] or "") == "running"
        and not bool(row["dirty"])
        and int(row["revision"] or 0) == expected_revision
        and int(row["lease_generation"] or 0) == expected_lease_generation
        and (not expected_owner or str(row["lease_owner"] or "") == expected_owner))


def fail_or_retry_strm_metadata_job(
    job_id: int,
    *,
    expected_lease_generation: int,
    expected_revision: int,
    expected_owner: str = "",
    error_type: str,
    error: object,
    base_backoff_seconds: int = 30,
    max_backoff_seconds: int = 3600,
    handoff_only: bool = False,
    consume_attempt: bool = True,
) -> str:
    """失败后退避；已确认安装后的交接重试不消耗下载次数，也不因上限终止。

    handoff_only 仅由安装器明确返回已落盘结果后使用；两类重试共用同一
    lease/revision 判定，旧快照不能污染新任务。凭据等全局条件变化可用
    consume_attempt=False 交回租约，不消耗文件下载次数。
    """
    stamp = db.now()
    with db.get_conn() as conn:
        # 与 complete 使用相同的原子判定，失败回写也不能吞掉更新后的快照。
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT status,dirty,revision,attempts,max_attempts,lease_owner,lease_generation "
            "FROM strm_metadata_queue WHERE id=?",
            (job_id,),
        ).fetchone()
        if (
            row is None or str(row["status"]) != "running"
            or int(row["lease_generation"] or 0) != expected_lease_generation
            or (expected_owner and str(row["lease_owner"] or "") != expected_owner)
        ):
            return "stale"
        if bool(row["dirty"]) or int(row["revision"] or 0) != expected_revision:
            conn.execute(
                "UPDATE strm_metadata_queue SET status='queued',dirty=0,attempts=0,"
                "next_attempt_at=?,lease_owner='',lease_until=0,last_error_type='',last_error='',refresh_handoff_json='',"
                "updated_at=? WHERE id=? AND status='running' AND lease_generation=?",
                (stamp, stamp, job_id, expected_lease_generation),
            )
            return "queued"
        count_attempt = consume_attempt and not handoff_only
        attempts = int(row["attempts"] or 0) + int(count_attempt)
        exhausted = count_attempt and attempts >= max(1, int(row["max_attempts"] or 1))
        status = "failed" if exhausted else "retry_wait"
        delay = 0 if exhausted else min(
            max(1, (max_backoff_seconds or 1)),
            max(1, (base_backoff_seconds or 1)) * (2 ** max(0, attempts - 1)),
        )
        next_attempt = stamp if exhausted else _future_stamp(delay)
        cur = conn.execute(
            "UPDATE strm_metadata_queue SET status=?,attempts=?,next_attempt_at=?,"
            "lease_owner='',lease_until=0,last_error_type=?,last_error=?,updated_at=? "
            "WHERE id=? AND status='running' AND lease_generation=?",
            (
                status, attempts, next_attempt, (error_type or "Error")[:100],
                _sanitize_metadata_error(error), stamp, job_id,
                expected_lease_generation,
            ),
        )
        return status if cur.rowcount == 1 else "stale"


def recover_stale_strm_metadata_jobs(
    *, provider: str = "guangya", force: bool = False, owner: str = "",
) -> int:
    """恢复上次进程或过期租约遗留的 running 元数据任务。"""
    stamp = db.now()
    where = "provider=? AND status='running'"
    params: list[object] = [(provider or "guangya")]
    if force and owner:
        where += " AND lease_owner=?"
        params.append(owner)
    elif not force:
        where += " AND lease_until<=?"
        params.append(time.time())
    with db.get_conn() as conn:
        cur = conn.execute(
            f"UPDATE strm_metadata_queue SET status='retry_wait',{_METADATA_RECLAIM_ATTEMPTS}"
            "next_attempt_at=?,"
            "lease_owner='',lease_until=0,lease_generation=lease_generation+1,"
            "last_error_type='ProcessInterrupted',last_error='上次进程在元数据下载期间中断',"
            f"updated_at=? WHERE {where}",
            (stamp, stamp, *params),
        )
        return (cur.rowcount or 0)


_CANCEL_SOURCE_METADATA_JOBS = (
    "UPDATE strm_metadata_queue SET status='cancelled',dirty=0,revision=revision+1,"
    "lease_owner='',lease_until=0,last_error_type='Cancelled',last_error=?,updated_at=? "
    "WHERE provider=? AND source_id=? AND status<>'cancelled'"
)
_CANCEL_METADATA_JOB = _CANCEL_SOURCE_METADATA_JOBS + " AND file_id=?"
_PENDING_METADATA_TARGET = (
    "WHERE provider=? AND source_id=? AND status IN ('queued','running','retry_wait','failed') "
    "AND COALESCE(json_extract(NULLIF(refresh_policy_json,''),'$.media_root'),'') IN ('',?) "
)


def cancel_strm_source_metadata_jobs(conn: sqlite3.Connection, source_id: str) -> None:
    conn.execute(_CANCEL_SOURCE_METADATA_JOBS, ("STRM 来源已迁回原目录", db.now(), "guangya", source_id))


def cancel_strm_metadata_job(
    source_id: str, file_id: str, *, provider: str = "guangya", reason: str = "",
) -> bool:
    stamp = db.now()
    with db.get_conn() as conn:
        cur = conn.execute(
            _CANCEL_METADATA_JOB,
            (
                _sanitize_metadata_error(reason or "远端元数据已删除"), stamp,
                (provider or "guangya"), source_id, file_id,
            ),
        )
        return cur.rowcount == 1


def cancel_obsolete_strm_metadata_jobs(
    source_id: str, installed: Iterable[tuple[dict[str, Any], str]],
) -> int:
    """核验选中的文件已就位时，撤销过时快照及被替代文件的下载和租约。"""
    stamp = db.now()
    winners: dict[str, dict[str, str]] = {}
    obsolete = []
    for item, path in installed:
        snapshot = _metadata_snapshot(item)
        media_root = json.loads(snapshot[7])["media_root"]
        if snapshot[6]:
            winners.setdefault(media_root, {})[snapshot[6]] = item["file_id"]
        obsolete.append((
            "元数据已核验，新快照取代旧任务", stamp, "guangya", source_id, item["file_id"],
            *snapshot[1:4], int(snapshot[4]), snapshot[5], snapshot[6], path, media_root,
        ))
    with db.get_conn() as conn:
        cancelled = conn.executemany(
            _CANCEL_METADATA_JOB + " AND status IN ('queued','running','retry_wait','failed') AND ("
            "(parent_id,filename,etag,size,rel_dir)<>(?,?,?,?,?) "
            "OR target_rel_path NOT IN ('', ?, ?) "
            "OR COALESCE(json_extract(NULLIF(refresh_policy_json,''),'$.media_root'),'') NOT IN ('', ?))",
            obsolete,
        ).rowcount
        for media_root, paths in winners.items():
            cancelled += _cancel_competing_strm_metadata_jobs(conn, source_id, paths, "guangya", stamp, media_root)
        return cancelled


def _cancel_competing_strm_metadata_jobs(
    conn: sqlite3.Connection, source_id: str, winners: dict[str, str], provider: str, stamp: str, media_root: str,
) -> int:
    """使同路径的旧队列和在途租约失效，保留已完成记录。"""
    rows = conn.execute(
        "SELECT file_id,target_rel_path FROM strm_metadata_queue " + _PENDING_METADATA_TARGET
        + "AND target_rel_path IN (SELECT value FROM json_each(?))",
        (provider, source_id, media_root, json.dumps(list(winners))),
    ).fetchall()
    return conn.executemany(
        _CANCEL_METADATA_JOB,
        (
            ("同一元数据路径已选定其它文件", stamp, provider, source_id, row["file_id"])
            for row in rows if row["file_id"] != winners[row["target_rel_path"]]
        ),
    ).rowcount


def unsettled_strm_metadata_file_ids(
    source_id: str, target_rel_path: str, excluded_ids: set[str], *, media_root: str,
) -> set[str]:
    """下载或重试中的替换必须继承旧文件所有权，失败时保留最后一次可用内容。"""
    with db.get_conn() as conn:
        return {str(row["file_id"]) for row in conn.execute(
            "SELECT file_id FROM strm_metadata_queue " + _PENDING_METADATA_TARGET
            + "AND target_rel_path=? AND file_id NOT IN (SELECT value FROM json_each(?))",
            ("guangya", source_id, media_root, target_rel_path, json.dumps(sorted(excluded_ids))),
        )}


def strm_metadata_handoff_owners(
    source: str, paths: tuple[str, str], file: GuangYaFile, target_rel_path: str, *, media_root: str,
) -> list[sqlite3.Row]:
    """旧路径凭据只给该来源、该根和当前快照已排队的候补使用。"""
    with db.get_conn() as conn:
        queued = conn.execute(
            "SELECT 1 FROM strm_metadata_queue " + _PENDING_METADATA_TARGET
            + "AND file_id=? AND target_rel_path=? AND parent_id=? AND filename=? AND etag=? AND size=?",
            ("guangya", source.removeprefix("guangya-meta:"), media_root, file.file_id,
             target_rel_path, file.parent_id or "", file.name, file.etag or "", max(0, file.size or 0)),
        ).fetchone()
        if queued is None:
            return []
        return conn.execute(
            "SELECT * FROM strm_path_cleanup WHERE source=? AND strm_path IN (?,?) AND file_id<>? ORDER BY id DESC",
            (source, *paths, file.file_id),
        ).fetchall()


def cancel_stale_strm_metadata_jobs(
    source_id: str, valid_file_ids: Iterable[object] | None, *, provider: str = "guangya",
    reason: str = "完整扫描确认远端元数据已失效",
) -> int:
    valid = {str(item) for item in (valid_file_ids or []) if str(item)}
    stamp = db.now()
    cancelled = 0
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id,file_id FROM strm_metadata_queue WHERE provider=? AND source_id=? "
            "AND status<>'cancelled'",
            ((provider or "guangya"), source_id),
        ).fetchall()
        for row in rows:
            if str(row["file_id"]) in valid:
                continue
            cur = conn.execute(
                "UPDATE strm_metadata_queue SET status='cancelled',dirty=0,revision=revision+1,"
                "lease_owner='',lease_until=0,last_error_type='Cancelled',last_error=?,"
                "updated_at=? WHERE id=? AND status<>'cancelled'",
                (_sanitize_metadata_error(reason), stamp, int(row["id"])),
            )
            cancelled += (cur.rowcount or 0)
    return cancelled


def cancel_retired_strm_metadata_jobs(
    conn: sqlite3.Connection, active_source_ids: Iterable[object] | None, *,
    provider: str = "guangya",
) -> int:
    """在来源发布事务中撤销非活跃来源的待办和租约，不依赖扫描或文件清理。"""
    active = tuple(dict.fromkeys(str(item) for item in (active_source_ids or []) if str(item)))
    where = "provider=? AND status<>'cancelled'"
    params: list[object] = [db.now(), (provider or "guangya")]
    if active:
        where += f" AND source_id NOT IN ({','.join('?' for _ in active)})"
        params.extend(active)
    cur = conn.execute(
        "UPDATE strm_metadata_queue SET status='cancelled',dirty=0,revision=revision+1,"
        "lease_owner='',lease_until=0,last_error_type='Cancelled',"
        "last_error='STRM 来源已从配置中移除',updated_at=? WHERE " + where,
        params,
    )
    return cur.rowcount or 0


def count_strm_metadata_jobs(*, provider: str = "guangya") -> dict[str, int]:
    summary = {
        "queued": 0, "running": 0, "retry_wait": 0,
        "completed": 0, "failed": 0, "cancelled": 0, "cancellable": 0,
    }
    provider = provider or "guangya"
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT status,COUNT(*) AS total FROM strm_metadata_queue "
            "WHERE provider=? GROUP BY status "
            "UNION ALL SELECT 'cancellable',COUNT(*) FROM strm_metadata_queue AS job "
            "WHERE job.provider=? AND " + _CANCELLABLE_METADATA_JOB,
            (provider, provider),
        ).fetchall()
    for row in rows:
        status = str(row["status"] or "")
        if status in summary:
            summary[status] = int(row["total"] or 0)
    summary["pending"] = summary["queued"] + summary["running"] + summary["retry_wait"]
    summary["total"] = sum(summary[key] for key in (
        "queued", "running", "retry_wait", "completed", "failed", "cancelled"
    ))
    return summary


def list_strm_metadata_queue(
    *, provider: str = "guangya", status: str = "all", limit: int = 200,
) -> list[sqlite3.Row]:
    safe_limit = max(1, min((limit or 200), 1000))
    with db.get_conn() as conn:
        if status == "all":
            return conn.execute(
                "SELECT * FROM strm_metadata_queue WHERE provider=? "
                "ORDER BY updated_at DESC,id DESC LIMIT ?",
                ((provider or "guangya"), safe_limit),
            ).fetchall()
        return conn.execute(
            "SELECT * FROM strm_metadata_queue WHERE provider=? AND status=? "
            "ORDER BY updated_at DESC,id DESC LIMIT ?",
            ((provider or "guangya"), status, safe_limit),
        ).fetchall()


# ===== STRM 变化目标队列 =====

DEFAULT_STRM_PROVIDER = "guangya"
# 租约用于跨进程恢复：worker 崩溃后租约到期即可被安全重新领取。
DEFAULT_STRM_LEASE_SECONDS = 900
_ACTIVE_STATES = ("queued", "running", "dirty")
_MAX_QUEUED_CHANGES = 5000
_FORCE_FULL_KIND = "force_full"
_FORCE_FULL_FILE_ID = "__mediaflux_full_sync__"


def retire_inactive_strm_change_targets(
    conn: sqlite3.Connection, active_source_ids: Iterable[str], stamp: str,
) -> None:
    from app.repositories.organize_confirmations import (
        CORRECTION_STRM_KEY, correction_strm_receipt_scopes, mark_reorganized_strm_retirements,
    )
    from app.repositories.strm_request_ownership import SOURCE_RETIRED_ERROR, retire_strm_change_request_work

    inactive = (
        "WHERE provider=? AND state IN ('queued','running','dirty','failed') "
        "AND source_id NOT IN (SELECT value FROM json_each(?))"
    )
    params = (DEFAULT_STRM_PROVIDER, json.dumps(list(active_source_ids)))
    snapshots = conn.execute(
        "SELECT pending_changes_json,inflight_changes_json FROM strm_change_queue " + inactive
        + " AND (instr(pending_changes_json,?) OR instr(inflight_changes_json,?))",
        (*params, CORRECTION_STRM_KEY, CORRECTION_STRM_KEY),
    ).fetchall()
    if snapshots:
        scopes = correction_strm_receipt_scopes(
            change for row in snapshots for value in row for change in _load_changes(value)
        )
        pending = {row["source_id"] for row in conn.execute("SELECT source_id FROM strm_retired_sources")}
        mark_reorganized_strm_retirements(conn, scopes, pending)
    targets = conn.execute(
        "UPDATE strm_change_queue SET state='stopped',dirty=0,version=version+1,"
        "lease_generation=lease_generation+1,lease_owner='',lease_until=0,"
        "pending_changes_json='[]',inflight_changes_json='[]',last_error=?,updated_at=? " + inactive + " RETURNING id",
        (SOURCE_RETIRED_ERROR, stamp, *params),
    ).fetchall()
    if targets:
        retire_strm_change_request_work(conn, (row["id"] for row in targets), stamp)


def _future_stamp(delay_seconds: float) -> str:
    try:
        delay = max(0.0, float(delay_seconds or 0.0))
    except (TypeError, ValueError, OverflowError):
        delay = 0.0
    return (
        datetime.now() + timedelta(seconds=delay)
    ).strftime("%Y-%m-%d %H:%M:%S")


def _normalize_rel_dir(value: object) -> str:
    return str(value or "").strip().strip("/")


def _change_key(change: dict[str, Any]) -> str:
    """同一目标文件的重复变化幂等合并，避免队列无界增长。"""
    return "\x1f".join((
        str(change.get("source_id") or ""),
        str(change.get("kind") or "video"),
        str(change.get("action") or "upsert"),
        str(change.get("file_id") or ""),
        _normalize_rel_dir(change.get("rel_dir")),
        str(change.get("name") or ""),
    ))


def _load_changes(raw: object) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(str(raw or "[]"))
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)]


def _object_key(change: dict[str, Any]) -> tuple[str, str]:
    return str(change.get("kind") or "video"), str(change.get("file_id") or "")


def merge_strm_changes(*groups: Iterable[object] | None) -> list[dict[str, Any]]:
    """按变化键去重合并；同一快照以后到值为准，溢出时强制全量。"""
    merged: dict[str, dict[str, Any]] = {}
    for group in groups:
        for item in group or []:
            if not isinstance(item, dict):
                continue
            merged[_change_key(item)] = dict(item)
    changes = list(merged.values())
    if len(changes) <= _MAX_QUEUED_CHANGES:
        return changes

    # 不能静默裁掉变化。保留一个明确的无效增量标记，让消费端按既有
    # fallback_required 契约执行全量同步；其余条目仅用于通知与诊断。
    scope = next(
        (
            item for item in reversed(changes)
            if str(item.get("source_id") or "").strip()
        ),
        {},
    )
    marker = {
        "source_id": str(scope.get("source_id") or ""),
        "rel_dir": _normalize_rel_dir(scope.get("rel_dir")),
        "kind": _FORCE_FULL_KIND,
        "action": "upsert",
        "file_id": _FORCE_FULL_FILE_ID,
        "name": "STRM 变化队列超过上限，转为全量同步",
    }
    return [*changes[-(_MAX_QUEUED_CHANGES - 1):], marker]


def _replay_strm_changes(row: sqlite3.Row) -> list[dict[str, Any]]:
    """领取、失败退回和恢复共用时间顺序：新 pending 覆盖旧 inflight。"""
    return merge_strm_changes(
        _load_changes(row["inflight_changes_json"]),
        _load_changes(row["pending_changes_json"]),
    )


def group_changes_by_target(changes: Iterable[object] | None) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """把 STRM 变化清单按 (source_id, 目标相对目录) 分组。"""
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in changes or []:
        if not isinstance(item, dict):
            continue
        source_id = str(item.get("source_id") or "")
        if not source_id:
            continue
        key = (source_id, _normalize_rel_dir(item.get("rel_dir")))
        grouped.setdefault(key, []).append(dict(item))
    return grouped


@overload
def enqueue_strm_change_targets(
    changes: Iterable[object] | None, *, provider: str = DEFAULT_STRM_PROVIDER,
    not_before_seconds: float | None = 0.0,
    download_request_ids: Iterable[int | str] | None = None,
    with_owners: Literal[False] = False,
) -> int: ...


@overload
def enqueue_strm_change_targets(
    changes: Iterable[object] | None, *, provider: str = DEFAULT_STRM_PROVIDER,
    not_before_seconds: float | None = 0.0,
    download_request_ids: Iterable[int | str] | None = None,
    with_owners: Literal[True],
) -> tuple[int, list[dict[str, Any]]]: ...


def enqueue_strm_change_targets(
    changes: Iterable[object] | None, *, provider: str = DEFAULT_STRM_PROVIDER,
    not_before_seconds: float | None = 0.0,
    download_request_ids: Iterable[int | str] | None = None,
    with_owners: bool = False,
) -> int | tuple[int, list[dict[str, Any]]]:
    """登记变化目标目录；同步进行中的目标转入 dirty，不丢事件。

    ``not_before_seconds`` 用于把整理静默窗口持久化到队列：
    - 数值：从现在起重新设置最早领取时间；
    - ``None``：合并变化但保留已有最早领取时间。
    """
    grouped = group_changes_by_target(changes)
    if not grouped and not download_request_ids:
        return (0, []) if with_owners else 0
    stamp = db.now()
    if not_before_seconds is None:
        next_attempt_at = None
    else:
        try:
            delay = max(0.0, float(not_before_seconds or 0.0))
        except (TypeError, ValueError, OverflowError):
            delay = 0.0
        next_attempt_at = _future_stamp(delay)
    written = 0
    with db.get_conn() as conn:
        # SQLite 的默认延迟事务不会在上面的 SELECT 前取得写锁；并发入队若
        # 同时读到旧快照，后提交者会覆盖另一批变化。把读取、合并和写入
        # 放进同一立即写事务，保持“不丢事件”的队列契约。
        conn.execute("BEGIN IMMEDIATE")
        # ACK 重验只是旧观察的收尾，不是一次新的文件变更。生产者与恢复者
        # 在同一事务按对象归并（不按目录），真实变化在任意到达顺序下都优先。
        for source_id in dict.fromkeys(source for source, _ in grouped):
            rows = conn.execute(
                "SELECT id,pending_changes_json,inflight_changes_json FROM strm_change_queue "
                "WHERE provider=? AND source_id=? AND state!='completed'",
                (provider, source_id),
            ).fetchall()
            pending = {row["id"]: _load_changes(row["pending_changes_json"]) for row in rows}
            business = {_object_key(item) for items in pending.values() for item in items
                        if not item.get("_revalidation")}
            incoming = {_object_key(item) for (source, _), items in grouped.items()
                        if source == source_id for item in items if not item.get("_revalidation")}
            for row in rows:
                for column in ("pending_changes_json", "inflight_changes_json"):
                    before = _load_changes(row[column])
                    # 新业务快照也替代旧普通 inflight；否则旧租约失败退回时
                    # 仍会把过时快照排到新目录/删除之后，再次覆盖新事实。
                    after = [item for item in before if _object_key(item) not in incoming]
                    if len(after) != len(before):
                        conn.execute(
                            f"UPDATE strm_change_queue SET {column}=? WHERE id=?",
                            (json.dumps(after, ensure_ascii=False), row["id"]),
                        )
            for key, items in grouped.items():
                if key[0] == source_id:
                    grouped[key] = [item for item in items if not (
                        item.get("_revalidation") and _object_key(item) in business | incoming
                    )]
        from app.repositories.strm_request_ownership import (
            _attach_request_work,
            _begin_request_owners,
        )
        owners = _begin_request_owners(conn, download_request_ids, stamp)
        for (source_id, rel_dir), items in grouped.items():
            if not items:
                continue
            row = conn.execute(
                "SELECT id,state,pending_changes_json,next_attempt_at "
                "FROM strm_change_queue "
                "WHERE provider=? AND source_id=? AND rel_dir=?",
                (provider, source_id, rel_dir),
            ).fetchone()
            payload = json.dumps(
                merge_strm_changes(
                    _load_changes(row["pending_changes_json"]) if row else [], items,
                ),
                ensure_ascii=False,
            )
            if row is None:
                created = conn.execute(
                    "INSERT INTO strm_change_queue(provider,source_id,rel_dir,state,"
                    "pending_changes_json,created_at,updated_at,next_attempt_at) "
                    "VALUES(?,?,?,'queued',?,?,?,?)",
                    (
                        provider, source_id, rel_dir, payload, stamp, stamp,
                        next_attempt_at or stamp,
                    ),
                )
                assert created.lastrowid is not None
                target_id = created.lastrowid
            else:
                target_id = int(row["id"])
                if str(row["state"]) in {"running", "dirty"}:
                    conn.execute(
                        "UPDATE strm_change_queue SET state='dirty',dirty=1,pending_changes_json=?,"
                        "updated_at=?,next_attempt_at=COALESCE(?,next_attempt_at) WHERE id=?",
                        (payload, stamp, next_attempt_at, target_id),
                    )
                else:
                    resolved_next_attempt = (
                        str(row["next_attempt_at"] or stamp)
                        if next_attempt_at is None else next_attempt_at
                    )
                    conn.execute(
                        "UPDATE strm_change_queue SET state='queued',dirty=0,attempts=0,"
                        "last_error='',pending_changes_json=?,updated_at=?,next_attempt_at=? "
                        "WHERE id=?",
                        (payload, stamp, resolved_next_attempt, int(row["id"])),
                    )
            _attach_request_work(conn, owners, "change", str(target_id))
            written += 1
        if grouped and provider == DEFAULT_STRM_PROVIDER:
            # 归档可能使用发布前的来源快照。迟到的入队与来源发布共用写事务边界。
            snapshot = db._read_strm_source_snapshot(conn)
            if snapshot is not None and any(source not in snapshot.sources for source, _ in grouped):
                retire_inactive_strm_change_targets(conn, snapshot.sources, stamp)
    return (written, owners) if with_owners else written


def reschedule_strm_change_targets(
    changes: Iterable[object] | None, *, not_before_seconds: float,
    provider: str = DEFAULT_STRM_PROVIDER,
) -> int:
    """把同一内存合并批次的全部目标统一到新的最早领取时间。"""
    grouped = group_changes_by_target(changes)
    if not grouped:
        return 0
    stamp = db.now()
    next_attempt_at = _future_stamp(not_before_seconds)
    updated = 0
    with db.get_conn() as conn:
        for source_id, rel_dir in grouped:
            cur = conn.execute(
                "UPDATE strm_change_queue SET next_attempt_at=?,updated_at=? "
                "WHERE provider=? AND source_id=? AND rel_dir=? "
                "AND state IN ('queued','dirty')",
                (next_attempt_at, stamp, provider, source_id, rel_dir),
            )
            updated += (cur.rowcount or 0)
    return updated


def claim_strm_change_targets(
    *,
    owner: str,
    lease_seconds: int = DEFAULT_STRM_LEASE_SECONDS,
    limit: int = 200,
    provider: str = DEFAULT_STRM_PROVIDER,
    source_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """原子领取到期目标；租约代次隔离过期 worker 的迟到结算。"""
    stamp = db.now()
    now_epoch = time.time()
    deadline = now_epoch + max(1, (lease_seconds or 1))
    safe_owner = (owner or "").strip()
    if not safe_owner:
        raise ValueError("STRM 变化目标领取必须提供 owner")
    selected = tuple(dict.fromkeys(value.strip() for value in source_ids or () if value.strip()))
    if source_ids is not None and not selected:
        return []
    source_filter = " AND source_id IN (" + ",".join("?" for _ in selected) + ")" if selected else ""
    claimed: list[dict[str, Any]] = []
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT * FROM strm_change_queue WHERE provider=? AND ("
            "  (state='queued' AND next_attempt_at<=?)"
            "  OR (state IN ('running','dirty') AND lease_until<=?)"
            ")" + source_filter + " ORDER BY next_attempt_at, id LIMIT ?",
            (provider, stamp, now_epoch, *selected, max(1, (limit or 1))),
        ).fetchall()
        for row in rows:
            previous_generation = int(row["lease_generation"] or 0)
            inflight = _replay_strm_changes(row)
            cur = conn.execute(
                "UPDATE strm_change_queue SET state='running',dirty=0,"
                "pending_changes_json='[]',inflight_changes_json=?,lease_owner=?,"
                "lease_until=?,lease_generation=lease_generation+1,updated_at=? "
                "WHERE id=? AND lease_generation=? AND ("
                "(state='queued' AND next_attempt_at<=?) OR "
                "(state IN ('running','dirty') AND lease_until<=?))",
                (
                    json.dumps(inflight, ensure_ascii=False), safe_owner, deadline, stamp,
                    int(row["id"]), previous_generation, stamp, now_epoch,
                ),
            )
            if cur.rowcount != 1:
                continue
            claimed.append({
                "id": int(row["id"]),
                "provider": str(row["provider"]),
                "source_id": str(row["source_id"]),
                "rel_dir": str(row["rel_dir"]),
                "version": int(row["version"] or 0),
                "attempts": int(row["attempts"] or 0),
                "changes": inflight,
                "lease_owner": safe_owner,
                "lease_until": deadline,
                "lease_generation": previous_generation + 1,
            })
    return claimed


def renew_strm_change_target_leases(
    claimed: Iterable[object] | None,
    *,
    owner: str,
    lease_seconds: int = DEFAULT_STRM_LEASE_SECONDS,
) -> int:
    """续租仍由当前 owner/代次持有的目标，迟到 worker 无权延长新租约。"""
    safe_owner = (owner or "").strip()
    rows = [dict(item) for item in (claimed or []) if isinstance(item, dict)]
    if not safe_owner or not rows:
        return 0
    deadline = time.time() + max(1, (lease_seconds or 1))
    stamp = db.now()
    renewed = 0
    with db.get_conn() as conn:
        for item in rows:
            cur = conn.execute(
                "UPDATE strm_change_queue SET lease_until=?,updated_at=? "
                "WHERE id=? AND state IN ('running','dirty') AND lease_owner=? "
                "AND lease_generation=?",
                (
                    deadline, stamp, int(item.get("id") or 0), safe_owner,
                    int(item.get("lease_generation") or 0),
                ),
            )
            renewed += (cur.rowcount or 0)
    return renewed


def complete_strm_change_target(
    target_id: int, *, expected_owner: str, expected_lease_generation: int,
) -> str:
    """完成一轮同步；只允许当前租约持有者结算，dirty 目标自动重排。"""
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT state,pending_changes_json,next_attempt_at FROM strm_change_queue "
            "WHERE id=? AND state IN ('running','dirty') AND lease_owner=? "
            "AND lease_generation=?",
            (target_id, (expected_owner or ""), expected_lease_generation),
        ).fetchone()
        if row is None:
            return "stale"
        requeue = str(row["state"]) == "dirty" or bool(
            _load_changes(row["pending_changes_json"])
        )
        state = "queued" if requeue else "completed"
        next_attempt_at = (
            max(stamp, str(row["next_attempt_at"] or stamp)) if requeue else stamp
        )
        cur = conn.execute(
            "UPDATE strm_change_queue SET state=?,dirty=0,attempts=0,last_error='',"
            "version=version+1,inflight_changes_json='[]',lease_owner='',lease_until=0,"
            "updated_at=?,next_attempt_at=? WHERE id=? AND state IN ('running','dirty') "
            "AND lease_owner=? AND lease_generation=?",
            (
                state, stamp, next_attempt_at, target_id, (expected_owner or ""),
                expected_lease_generation,
            ),
        )
        if cur.rowcount == 1 and state == "completed":
            from app.repositories.strm_request_ownership import _complete_request_work
            _complete_request_work(conn, "change", str(target_id), stamp)
        return state if cur.rowcount == 1 else "stale"


def fail_strm_change_target(
    target_id: int,
    *,
    expected_owner: str,
    expected_lease_generation: int,
    error: str = "",
    backoff_seconds: int = 60,
    max_attempts: int = 5,
) -> str:
    """当前租约失败后有界退避；迟到 worker 不得覆盖后来者状态。"""
    stamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT attempts,pending_changes_json,inflight_changes_json,next_attempt_at "
            "FROM strm_change_queue WHERE id=? AND state IN ('running','dirty') "
            "AND lease_owner=? AND lease_generation=?",
            (target_id, (expected_owner or ""), expected_lease_generation),
        ).fetchone()
        if row is None:
            return "stale"
        # 租约只能消耗已领取变化的尝试次数。领取后到达的新批次沿用自己的静默窗口。
        new_batch = any(not item.get("_revalidation") for item in _load_changes(row["pending_changes_json"]))
        attempts = 0 if new_batch else int(row["attempts"] or 0) + 1
        exhausted = attempts >= max(1, (max_attempts or 1))
        state = "failed" if exhausted else "queued"
        delay = 0 if exhausted else max(1, (backoff_seconds or 1)) * min(attempts, 6)
        next_attempt = row["next_attempt_at"] if new_batch else _future_stamp(delay)
        conn.execute(
            "UPDATE strm_change_queue SET state=?,dirty=0,attempts=?,last_error=?,"
            "pending_changes_json=?,inflight_changes_json='[]',lease_owner='',lease_until=0,"
            "updated_at=?,next_attempt_at=? WHERE id=?",
            (
                state, attempts, "" if new_batch else (error or "")[:300],
                json.dumps(_replay_strm_changes(row), ensure_ascii=False), stamp, next_attempt, target_id,
            ),
        )
        return state


def release_strm_change_targets(claimed: Iterable[object] | None, *, reason: str = "") -> int:
    """协作式停止：仅释放调用方仍持有的租约，不干扰重新领取者。"""
    rows = [dict(item) for item in (claimed or []) if isinstance(item, dict)]
    if not rows:
        return 0
    stamp = db.now()
    released = 0
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for item in rows:
            target_id = int(item.get("id") or 0)
            owner = str(item.get("lease_owner") or "")
            generation = int(item.get("lease_generation") or 0)
            row = conn.execute(
                "SELECT pending_changes_json,inflight_changes_json "
                "FROM strm_change_queue WHERE id=? AND state IN ('running','dirty') "
                "AND lease_owner=? AND lease_generation=?",
                (target_id, owner, generation),
            ).fetchone()
            if row is None:
                continue
            pending = _replay_strm_changes(row)
            cur = conn.execute(
                "UPDATE strm_change_queue SET state='queued',dirty=0,last_error=?,"
                "pending_changes_json=?,inflight_changes_json='[]',lease_owner='',"
                "lease_until=0,updated_at=?,next_attempt_at=? WHERE id=? "
                "AND state IN ('running','dirty') AND lease_owner=? AND lease_generation=?",
                (
                    (reason or "")[:300], json.dumps(pending, ensure_ascii=False),
                    stamp, stamp, target_id, owner, generation,
                ),
            )
            released += (cur.rowcount or 0)
    return released


def recover_stale_strm_change_targets(*, provider: str = DEFAULT_STRM_PROVIDER) -> int:
    """恢复租约过期目标，并推进代次使迟到 worker 的结算永久失效。"""
    stamp = db.now()
    now_epoch = time.time()
    recovered = 0
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            "SELECT id,lease_generation,pending_changes_json,inflight_changes_json "
            "FROM strm_change_queue WHERE provider=? AND state IN ('running','dirty') "
            "AND lease_until<=?",
            (provider, now_epoch),
        ).fetchall()
        for row in rows:
            pending = _replay_strm_changes(row)
            cur = conn.execute(
                "UPDATE strm_change_queue SET state='queued',dirty=0,"
                "pending_changes_json=?,inflight_changes_json='[]',lease_owner='',"
                "lease_until=0,lease_generation=lease_generation+1,updated_at=?,"
                "next_attempt_at=? WHERE id=? AND state IN ('running','dirty') "
                "AND lease_generation=? AND lease_until<=?",
                (
                    json.dumps(pending, ensure_ascii=False), stamp, stamp,
                    int(row["id"]), int(row["lease_generation"] or 0), now_epoch,
                ),
            )
            recovered += (cur.rowcount or 0)
    return recovered

def count_pending_strm_change_targets(*, provider: str = DEFAULT_STRM_PROVIDER) -> int:
    placeholders = ",".join("?" for _ in _ACTIVE_STATES)
    with db.get_conn() as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS total FROM strm_change_queue "
            f"WHERE provider=? AND state IN ({placeholders})",
            (provider, *_ACTIVE_STATES),
        ).fetchone()
        return int(row["total"] or 0) if row else 0


def count_due_strm_change_targets(*, provider: str = DEFAULT_STRM_PROVIDER) -> int:
    """返回此刻可领取的 queued 目标数，不把租约中或退避中的行算入续跑。"""
    stamp = db.now()
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM strm_change_queue "
            "WHERE provider=? AND state='queued' AND next_attempt_at<=?",
            (provider, stamp),
        ).fetchone()
        return int(row["total"] or 0) if row else 0


def seconds_until_next_strm_change_target(
    *, provider: str = DEFAULT_STRM_PROVIDER,
) -> float | None:
    """返回下一条变化目标距可领取/可恢复的秒数；无活动目标返回 ``None``。"""
    with db.get_conn() as conn:
        queued_row = conn.execute(
            "SELECT MIN(next_attempt_at) AS next_attempt_at FROM strm_change_queue "
            "WHERE provider=? AND state='queued'",
            (provider,),
        ).fetchone()
        leased_row = conn.execute(
            "SELECT MIN(lease_until) AS lease_until FROM strm_change_queue "
            "WHERE provider=? AND state IN ('running','dirty')",
            (provider,),
        ).fetchone()
    delays: list[float] = []
    raw = (
        str(queued_row["next_attempt_at"] or "").strip()
        if queued_row else ""
    )
    if raw:
        try:
            due_at = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
            delays.append(max(0.0, (due_at - datetime.now()).total_seconds()))
        except ValueError:
            delays.append(0.0)
    lease_until = float(leased_row["lease_until"] or 0.0) if leased_row else 0.0
    if lease_until > 0:
        delays.append(max(0.0, lease_until - time.time()))
    return min(delays) if delays else None


def list_strm_change_queue(
    *, provider: str = DEFAULT_STRM_PROVIDER, limit: int = 100,
) -> list[sqlite3.Row]:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM strm_change_queue WHERE provider=? "
            "ORDER BY updated_at DESC, id DESC LIMIT ?",
            (provider, max(1, (limit or 1))),
        ).fetchall()


def _metadata_backlog_snapshot(conn: sqlite3.Connection, cutoff_id: int) -> dict[str, Any]:
    """冻结有界队列集合；逐行散列，不把数万任务 ID 放进确认票据。"""
    import hashlib

    digest = hashlib.sha256()
    counts = {"queued": 0, "retry_wait": 0}
    cursor = conn.execute(
        "SELECT id,revision,status,lease_generation,attempts,next_attempt_at "
        "FROM strm_metadata_queue AS job WHERE job.provider='guangya' AND job.id<=? AND "
        + _CANCELLABLE_METADATA_JOB + " ORDER BY job.id",
        (cutoff_id,),
    )
    for row in cursor:
        values = tuple(row)
        counts[str(row["status"])] += 1
        digest.update(json.dumps(values, ensure_ascii=True, separators=(",", ":")).encode())
        digest.update(b"\n")
    return {
        "version": 1,
        "cutoff_id": cutoff_id,
        "count": sum(counts.values()),
        "counts": counts,
        "digest": digest.hexdigest(),
    }


def capture_strm_metadata_backlog() -> dict[str, Any]:
    """冻结尚未安装的下载待办，保留已安装任务的刷新交接。"""
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        cutoff = int(conn.execute(
            "SELECT COALESCE(MAX(id),0) FROM strm_metadata_queue WHERE provider='guangya'"
        ).fetchone()[0])
        return _metadata_backlog_snapshot(conn, cutoff)


def cancel_strm_metadata_backlog(expected: dict[str, Any]) -> int:
    """事务内验证冻结集合并取消；后来新增任务与正在运行任务永不被扩大纳入。"""
    if (
        not isinstance(expected, dict)
        or expected.get("version") != 1
        or type(expected.get("cutoff_id")) is not int
        or expected["cutoff_id"] < 0
        or type(expected.get("count")) is not int
        or expected["count"] <= 0
    ):
        raise ValueError("元数据队列预览无效，请重新预览")
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _metadata_backlog_snapshot(conn, expected["cutoff_id"])
        if current != expected:
            raise ValueError("元数据队列已变化，请重新预览；未取消任何任务")
        stamp = db.now()
        changed = conn.execute(
            "UPDATE strm_metadata_queue AS job SET status='cancelled',dirty=0,revision=revision+1,"
            "lease_owner='',lease_until=0,completed_at=?,updated_at=?,refresh_handoff_json='',"
            "last_error_type='user_cancelled',last_error='用户确认取消历史伴随元数据待办' "
            "WHERE job.provider='guangya' AND job.id<=? AND " + _CANCELLABLE_METADATA_JOB,
            (stamp, stamp, current["cutoff_id"]),
        ).rowcount
        if changed != current["count"]:
            raise ValueError("元数据队列已变化，请重新预览；未取消任何任务")
        return changed


def _recover_after_restart(conn, timestamp: str) -> None:
    """释放中断的运行与重试状态，保留历史错误；不提交调用方事务。"""
    conn.execute(
        "UPDATE task_runs SET status='failed',finished_at=COALESCE(finished_at,?),"
        "error=CASE WHEN COALESCE(error,'')='' "
        "THEN '上次进程在 STRM 同步期间中断' ELSE error END "
        "WHERE task_name='strm_sync' AND status='running'",
        (timestamp,),
    )
    conn.execute(
        "UPDATE strm_failures SET status='open',"
        "error=CASE WHEN COALESCE(error,'')='' "
        "THEN '上次 STRM 重试进程中断，已释放为可重试' "
        "ELSE '上次 STRM 重试进程中断，已释放为可重试；原错误：' "
        "|| substr(error,1,350) END,"
        "updated_at=?,resolved_at=NULL WHERE status='retrying'",
        (timestamp,),
    )
