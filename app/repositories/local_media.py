"""本地媒体来源、归档目标、任务与写操作审计的数据访问。

跨来源/目标配置以及下载请求/整理任务的写入保持同一连接、同一事务；
连接、测试数据库隔离和启动恢复事务仍由 app.database 门面唯一持有。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Generator, Iterable
from contextlib import closing
from pathlib import Path
from typing import Any
from app import database as db
from app.modules.local_media_models import (
    LOCAL_ARCHIVED_QB_HASH_FIELD,
    LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD,
    LocalMediaTask,
    archived_qb_hash,
    linked_local_media_task_id,
)
from app.modules.local_media_outcomes import has_pending_qb_retirement
from app.repositories import organize_history as organize_history_repo
from app.repositories import download_requests as download_requests_repo

_LOCAL_MEDIA_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed"})


class LocalMediaQBPathBusy(ValueError):
    """同一来源的活动任务暂时占用本次 qB 入库范围。"""


def _local_media_owner(owner: str) -> str:
    value = (owner or "").strip()
    if not value:
        raise ValueError("owner 不能为空")
    return value


def _canonical_local_media_content_path(value: object) -> str:
    from app.modules.local_media_models import canonical_local_media_content_path

    return canonical_local_media_content_path(str(value or ""))


def _active_local_media_task_for_path(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    owner: str,
    content_path: str,
    defer_same_source_overlap: bool = False,
) -> sqlite3.Row | None:
    """按规范路径查找唯一活动任务，并拒绝祖先/后代范围重叠。"""
    target = Path(content_path)
    ancestors = set(target.parents)
    match: sqlite3.Row | None = None
    exact_count = 0
    overlapping_sources: set[int] = set()
    for row in conn.execute(
        "SELECT id,source_id,qb_hash,qb_identity,content_path,trigger,status,operation_token,error,warning "
        "FROM local_media_tasks WHERE owner=? AND status NOT IN ('completed','failed')",
        (owner,),
    ):
        try:
            candidate = Path(_canonical_local_media_content_path(row["content_path"]))
        except ValueError:
            continue
        if candidate == target:
            exact_count += 1
            match = row
        elif candidate in ancestors or target in candidate.parents:
            overlapping_sources.add(int(row["source_id"] or 0))
    if exact_count > 1:
        raise RuntimeError("同一路径存在多个活动本地媒体任务，请先完成或清理旧任务")
    if overlapping_sources:
        if (defer_same_source_overlap and overlapping_sources == {source_id}
                and (match is None or int(match["source_id"] or 0) == source_id)):
            raise LocalMediaQBPathBusy("同一来源的活动任务暂时占用该路径范围")
        if match is None:
            raise ValueError("该路径与未完成的本地媒体任务范围重叠")
        raise RuntimeError("同一路径范围存在多个活动本地媒体任务，请先完成或清理旧任务")
    if match is not None and int(match["source_id"] or 0) != source_id:
        raise ValueError("该路径已有其他本地媒体来源的活动任务")
    return match


def _local_media_source_has_active_task(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    owner: str,
    executing_only: bool = False,
) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM local_media_tasks WHERE source_id=? AND owner=? "
            "AND status NOT IN ('completed','failed') "
            "AND (NOT ? OR status NOT IN ('waiting_stable','requires_manual')) LIMIT 1",
            (source_id, owner, executing_only),
        ).fetchone()
        is not None
    )


def _pending_qb_retirements(conn: sqlite3.Connection, source_id: int, owner: str) -> Generator[sqlite3.Row, None, None]:
    with closing(conn.execute(
        "SELECT id,status,warning,content_path FROM local_media_tasks "
        "WHERE source_id=? AND owner=? AND status='completed' AND warning<>'' ORDER BY id",
        (source_id, owner),
    )) as rows:
        yield from (row for row in rows if has_pending_qb_retirement(row["status"], row["warning"]))


def _qb_mapping_preserves_task(path: str, current: tuple[str, str], proposed: tuple[str, str]) -> bool:
    from app.modules.local_path_mapping import PathMapping, PathMappingError, normalize_qb_path

    content = Path(path)
    old_root, new_root = Path(current[0]), Path(proposed[0])
    if not content.is_relative_to(new_root):
        return False
    if not content.is_relative_to(old_root):
        return True  # 允许恢复曾被改走的来源根。
    if not current[1] or not proposed[1]:
        return (old_root, current[1]) == (new_root, proposed[1])
    try:
        return normalize_qb_path(f"{PathMapping(current[1], old_root).comparison_prefix}/{content.relative_to(old_root)}") == (
            normalize_qb_path(f"{PathMapping(proposed[1], new_root).comparison_prefix}/{content.relative_to(new_root)}")
        )
    except PathMappingError:
        return current == proposed


def _check_qb_retirement_scope(
    conn: sqlite3.Connection, source_id: int, owner: str, *,
    source_mapping: tuple[tuple[str, str], tuple[str, str]] | None = None,
    target_paths: set[Path] | None = None,
) -> None:
    if source_mapping is None and target_paths is None:
        return
    for task in _pending_qb_retirements(conn, source_id, owner):
        source_changed = source_mapping is not None and not _qb_mapping_preserves_task(
            task["content_path"], *source_mapping,
        )
        uncovered_archive = target_paths is not None and any(
            not any(Path(item["target_path"]).is_relative_to(root) for root in target_paths)
            for item in conn.execute(
                "SELECT target_path FROM local_media_task_items WHERE task_id=? AND action IN ('move','replace')",
                (task["id"],),
            )
        )
        if source_changed or uncovered_archive:
            raise ValueError(f"整理任务 #{task['id']} 仍需核对 qB 种子移除，请处理后再修改相关路径")


def _latest_terminal_local_media_task_for_path(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    owner: str,
    content_path: str,
) -> sqlite3.Row | None:
    """返回同来源同规范路径最近的终态任务，供显式重试复用。"""
    with closing(conn.execute(
        "SELECT id,source_id,qb_hash,qb_identity,content_path,trigger,status,operation_token,error,warning,rules_snapshot "
        "FROM local_media_tasks WHERE source_id=? AND owner=? "
        "AND status IN ('completed','failed') ORDER BY id DESC",
        (source_id, owner),
    )) as rows:
        for row in rows:
            try:
                candidate_path = _canonical_local_media_content_path(row["content_path"])
            except ValueError:
                continue
            if candidate_path == content_path:
                return row
    return None


def _normalize_local_media_task_path(
    conn: sqlite3.Connection, row: sqlite3.Row, content_path: str
) -> None:
    if str(row["content_path"] or "") == content_path:
        return
    conn.execute(
        "UPDATE local_media_tasks SET content_path=?,updated_at=? WHERE id=?",
        (content_path, db.now(), int(row["id"])),
    )


def _bind_qb_hash_to_active_local_media_task(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    qb_hash: str,
    content_path: str,
    *,
    qb_identity: str,
) -> int:
    """仅在未领取或待人工确认时接管，不更改已经运行的任务归属。"""
    if row["qb_hash"] or row["status"] not in {"waiting_stable", "requires_manual"}:
        raise LocalMediaQBPathBusy("同一路径的活动任务正在执行或已绑定其他 qB 任务")
    task_id = int(row["id"] or 0)
    # 让已读到队列的调度器重新读取 qB 绑定，待人工确认项保留原版本。
    conn.execute(
        "UPDATE local_media_tasks SET qb_hash=?,qb_identity=?,content_path=?,"
        "version=version+(status='waiting_stable'),updated_at=? WHERE id=?",
        (qb_hash, qb_identity, content_path, db.now(), task_id),
    )
    return task_id


def _insert_source(
    conn: sqlite3.Connection, *, owner: str, name: str, qb_profile: str, qb_path_prefix: str,
    local_root: str, enabled: bool | int, media_type: str, mode: str, timestamp: str,
) -> int:
    """写入一条已校验的本地媒体来源；单建与整包保存共用。"""
    cur = conn.execute(
        "INSERT INTO local_media_sources(owner,name,qb_profile,qb_path_prefix,local_root,"
        "smb_user,smb_pass,"
        "enabled,stable_seconds,scan_enabled,scan_interval_minutes,media_type,mode,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (owner, name, qb_profile, qb_path_prefix, local_root, "", "",
         1 if enabled else 0, 0, 0, 10, media_type, mode, timestamp, timestamp),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def _insert_waiting_task(
    conn: sqlite3.Connection, *, owner: str, source_id: int, qb_hash: str | None, content_path: str,
    trigger: str, token: str, timestamp: str, qb_identity: str = "",
) -> int:
    """登记一条等待稳定的本地媒体任务；自动入队与 qB 完成关联共用。"""
    cur = conn.execute(
        "INSERT INTO local_media_tasks(owner,source_id,qb_hash,qb_identity,content_path,trigger,status,"
        "operation_token,created_at,updated_at) VALUES(?,?,?,?,?,?,'waiting_stable',?,?,?)",
        (owner, source_id, qb_hash, qb_identity, content_path, trigger, token, timestamp, timestamp),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def _release_local_media_qb_binding(conn: sqlite3.Connection, task_id: int, qb_hash: str) -> None:
    """释放当前哈希绑定，保留原种子身份和历史任务。"""
    conn.execute(
        "UPDATE local_media_tasks SET qb_hash=NULL, "
        "rules_snapshot=json_set(COALESCE(NULLIF(rules_snapshot,''),'{}'), ?, ?) "
        "WHERE id=? AND qb_hash IS NOT NULL",
        (f"$.{LOCAL_ARCHIVED_QB_HASH_FIELD}", qb_hash, task_id),
    )


def _admit_qb_local_media_task(
    conn: sqlite3.Connection, *, owner: str, source_id: int, qb_hash: str, qb_identity: str,
    content_path: str, trigger: str, token: str, timestamp: str, active: sqlite3.Row | None,
) -> tuple[int, bool]:
    previous = conn.execute(
        "SELECT id,qb_identity,content_path,status,error,warning,rules_snapshot "
        "FROM local_media_tasks WHERE source_id=? AND qb_hash=? AND owner=?",
        (source_id, qb_hash, owner),
    ).fetchone()
    if previous is not None:
        terminal = previous["status"] in _LOCAL_MEDIA_TERMINAL_TASK_STATUSES
        if not qb_identity or previous["qb_identity"] == qb_identity:
            if _canonical_local_media_content_path(previous["content_path"]) != content_path:
                raise ValueError("相同 qB 任务对应的内容路径不一致")
            if not terminal:
                if active is not None and active["id"] != previous["id"]:
                    raise RuntimeError("同一路径存在多个活动本地媒体任务，请先完成或清理旧任务")
                _normalize_local_media_task_path(conn, previous, content_path)
            return int(previous["id"]), False
        if not terminal or db.is_interrupted_local_media_write_error(previous["error"], previous["warning"]):
            raise ValueError("该路径已关联不同的 qB 种子实例，请先核对原本地整理任务")

    if qb_identity and conn.execute(
        "SELECT 1 FROM local_media_tasks WHERE source_id=? AND owner=? AND qb_hash IS NULL "
        "AND qb_identity=? LIMIT 1",
        (source_id, owner, qb_identity),
    ).fetchone():
        raise ValueError("该 qB 种子实例已有历史整理任务，请核对原下载请求")

    if previous is not None:
        _release_local_media_qb_binding(conn, previous["id"], qb_hash)
    if active is not None:
        return _bind_qb_hash_to_active_local_media_task(
            conn, active, qb_hash, content_path, qb_identity=qb_identity,
        ), False
    return _insert_waiting_task(
        conn, owner=owner, source_id=source_id, qb_hash=qb_hash, qb_identity=qb_identity,
        content_path=content_path, trigger=trigger, token=token, timestamp=timestamp,
    ), True


def _insert_target(conn: sqlite3.Connection, *, source_id: int, owner: str, item: dict, timestamp: str) -> None:
    """写入一条已校验的媒体库目标；整包保存与批量替换共用。"""
    conn.execute(
        "INSERT INTO local_library_targets(source_id,owner,category,path,provider,"
        "library_id,library_name,server_path,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (source_id, owner, item["category"], item["path"], item["provider"],
         item["library_id"], item["library_name"], item["server_path"], timestamp, timestamp),
    )


def create_local_media_source(
    name: str,
    qb_profile: str,
    qb_path_prefix: str,
    local_root: str,
    enabled: int = 1,
    stable_seconds: int = 0,
    scan_enabled: int = 0,
    scan_interval_minutes: int = 10,
    *,
    owner: str = "admin",
    media_type: str = "auto",
    mode: str = "move",
    smb_user: str = "",
    smb_pass: str = "",
) -> int:
    safe_owner = _local_media_owner(owner)
    safe_name = (name or "").strip()
    safe_root = (local_root or "").strip()
    safe_mode = (mode or "move").strip().lower()
    safe_media_type = (media_type or "auto").strip().lower()
    if not safe_name or not safe_root:
        raise ValueError("本地媒体来源名称和路径不能为空")
    if safe_mode not in {"move", "preview_only"}:
        raise ValueError("本地媒体来源仅支持 move 或 preview_only")
    if safe_media_type not in {"auto", "movie", "tv", "nsfw"}:
        raise ValueError("本地媒体来源类型必须是 auto、movie、tv 或 nsfw")
    timestamp = db.now()
    with db.get_conn() as conn:
        return _insert_source(
            conn, owner=safe_owner, name=safe_name, qb_profile=(qb_profile or ""),
            qb_path_prefix=(qb_path_prefix or ""), local_root=safe_root, enabled=enabled,
            media_type=safe_media_type, mode=safe_mode, timestamp=timestamp,
        )


class LocalMediaSourceChanged(ValueError):
    """确认后来源配置或归档映射发生变化。"""


class LocalMediaSourceCancelled(RuntimeError):
    """来源操作在事务写入前取消。"""


def local_media_source_snapshot(conn, source_id: int | None, *, owner: str = "admin") -> dict:
    if source_id is None:
        return {"existing": [dict(row) for row in conn.execute(
            "SELECT id,name,local_root FROM local_media_sources WHERE owner=? ORDER BY id", (owner,),
        ).fetchall()]}
    row = conn.execute("SELECT * FROM local_media_sources WHERE id=? AND owner=?", (source_id, owner)).fetchone()
    targets = conn.execute("SELECT * FROM local_library_targets WHERE source_id=? AND owner=? ORDER BY category,id",
                           (source_id, owner)).fetchall()
    return {"source": dict(row) if row is not None else None, "targets": [dict(target) for target in targets]}


def _check_source_snapshot(conn, source_id, owner, expected, cancelled=None) -> None:
    if expected is not None and local_media_source_snapshot(conn, source_id, owner=owner) != expected:
        raise LocalMediaSourceChanged("来源配置或归档目标已变化，请重新预检")
    if cancelled is not None and cancelled():
        raise LocalMediaSourceCancelled("来源操作已取消")


def save_local_media_source_bundle(
    *,
    source_id: int | None = None,
    name: str,
    qb_profile: str,
    qb_path_prefix: str,
    local_root: str,
    enabled: bool,
    media_type: str,
    mode: str,
    targets: list[dict[str, str]] | None,
    owner: str = "admin",
    smb_user: str = "",
    smb_pass: str = "",
    stable_seconds: int | None = None,
    scan_enabled: bool | None = None,
    scan_interval_minutes: int | None = None,
    expected_snapshot: dict | None = None,
    cancelled=None,
) -> int:
    """在单个事务内保存来源及变更的分类目标。"""
    from app.modules.local_media_models import LOCAL_MEDIA_CATEGORIES

    safe_owner = _local_media_owner(owner)
    safe_name = (name or "").strip()
    safe_root = (local_root or "").strip()
    safe_mode = (mode or "move").strip().lower()
    safe_media_type = (media_type or "auto").strip().lower()
    if not safe_name or not safe_root:
        raise ValueError("本地媒体来源名称和路径不能为空")
    if safe_mode not in {"move", "preview_only"}:
        raise ValueError("本地媒体来源仅支持 move 或 preview_only")
    if safe_media_type not in {"auto", "movie", "tv", "nsfw"}:
        raise ValueError("本地媒体来源类型必须是 auto、movie、tv 或 nsfw")
    if any("\x00" in value for value in (safe_root, (qb_path_prefix or ""))):
        raise ValueError("本地媒体来源路径包含非法字符")
    normalized_targets: list[dict[str, str]] | None = None
    if targets is not None:
        normalized_targets = []
        seen: set[str] = set()
        for item in targets:
            category = (item.get("category") or "").strip().lower()
            target_path = (item.get("path") or "").strip()
            if category not in LOCAL_MEDIA_CATEGORIES or category in seen:
                raise ValueError("目标分类无效或重复")
            if not target_path or "\x00" in target_path:
                raise ValueError("媒体库目标路径无效")
            provider = (item.get("provider") or "").strip().lower()
            library_id = (item.get("library_id") or "").strip()
            library_name = (item.get("library_name") or "").strip()
            server_path = (item.get("server_path") or "").strip()
            if provider not in {"", "jellyfin", "emby"}:
                raise ValueError("目标媒体服务器类型无效")
            if provider and not library_name:
                raise ValueError("媒体服务器和媒体库名称必须同时选择")
            if not provider and (library_id or library_name or server_path):
                raise ValueError("未选择媒体服务器时不能绑定媒体库或服务端路径")
            if server_path:
                from app.modules.media_server_path_mapping import MediaServerPathMapping

                server_path = MediaServerPathMapping(
                    target_path, server_path
                ).server_prefix
            seen.add(category)
            normalized_targets.append(
                {
                    "category": category,
                    "path": target_path,
                    "provider": provider,
                    "library_id": library_id,
                    "library_name": library_name,
                    "server_path": server_path,
                }
            )
    timestamp = db.now()
    targets_to_insert = normalized_targets or []
    targets_to_remove: list[str] = []
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_source_snapshot(conn, source_id, safe_owner, expected_snapshot, cancelled)
        if source_id is None:
            saved_id = _insert_source(
                conn, owner=safe_owner, name=safe_name, qb_profile=(qb_profile or "").strip(),
                qb_path_prefix=(qb_path_prefix or "").strip(), local_root=safe_root, enabled=enabled,
                media_type=safe_media_type, mode=safe_mode, timestamp=timestamp,
            )
        else:
            saved_id = source_id
            current = conn.execute(
                "SELECT name,qb_profile,qb_path_prefix,local_root,enabled,media_type,mode "
                "FROM local_media_sources WHERE id=? AND owner=?",
                (saved_id, safe_owner),
            ).fetchone()
            if current is None:
                raise LookupError("本地媒体来源不存在")
            requested_operational = (
                (qb_profile or "").strip(),
                (qb_path_prefix or "").strip(),
                safe_root,
                1 if enabled else 0,
                safe_media_type,
                safe_mode,
            )
            current_operational = (
                str(current["qb_profile"] or ""),
                str(current["qb_path_prefix"] or ""),
                str(current["local_root"] or ""),
                int(current["enabled"] or 0),
                str(current["media_type"] or "auto"),
                str(current["mode"] or "move"),
            )
            changed_target_paths = None
            if normalized_targets is not None:
                rows = conn.execute(
                    "SELECT category,path,provider,library_id,library_name,server_path "
                    "FROM local_library_targets WHERE source_id=? AND owner=?",
                    (saved_id, safe_owner),
                ).fetchall()
                current_targets = {
                    row["category"]: {key: str(row[key] or "") for key in row.keys()}
                    for row in rows
                }
                requested_targets = {item["category"]: item for item in normalized_targets}
                targets_to_remove = [
                    category for category, item in current_targets.items()
                    if requested_targets.get(category) != item
                ]
                targets_to_insert = [
                    item for category, item in requested_targets.items()
                    if current_targets.get(category) != item
                ]
                desired_paths = {Path(item["path"]) for item in normalized_targets}
                if desired_paths != {Path(item["path"]) for item in current_targets.values()}:
                    changed_target_paths = desired_paths
            if (
                requested_operational != current_operational or targets_to_remove or targets_to_insert
            ) and _local_media_source_has_active_task(
                conn,
                source_id=saved_id,
                owner=safe_owner,
            ):
                raise ValueError("来源仍有未完成任务，不能修改运行配置")
            current_mapping = (current_operational[2], current_operational[1])
            proposed_mapping = (safe_root, requested_operational[1])
            _check_qb_retirement_scope(
                conn, saved_id, safe_owner, target_paths=changed_target_paths,
                source_mapping=(current_mapping, proposed_mapping) if current_mapping != proposed_mapping else None,
            )
            cur = conn.execute(
                "UPDATE local_media_sources SET name=?,qb_profile=?,qb_path_prefix=?,local_root=?,"
                "smb_user=?,smb_pass=?,"
                "enabled=?,stable_seconds=?,scan_enabled=?,scan_interval_minutes=?,media_type=?,mode=?,updated_at=? "
                "WHERE id=? AND owner=?",
                (
                    safe_name,
                    (qb_profile or "").strip(),
                    (qb_path_prefix or "").strip(),
                    safe_root,
                    "",
                    "",
                    1 if enabled else 0,
                    0,
                    0,
                    10,
                    safe_media_type,
                    safe_mode,
                    timestamp,
                    saved_id,
                    safe_owner,
                ),
            )
            if cur.rowcount != 1:
                raise LookupError("本地媒体来源不存在")
        if targets_to_remove:
            conn.executemany(
                "DELETE FROM local_library_targets WHERE source_id=? AND owner=? AND category=?",
                [(saved_id, safe_owner, category) for category in targets_to_remove],
            )
        for item in targets_to_insert:
            _insert_target(conn, source_id=saved_id, owner=safe_owner, item=item, timestamp=timestamp)
        return saved_id


def get_local_media_source(source_id: int, *, owner: str = "admin"):
    from app.modules.local_media_models import LocalMediaSource

    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM local_media_sources WHERE id=? AND owner=?",
            (source_id, _local_media_owner(owner)),
        ).fetchone()
    return LocalMediaSource.from_row(row) if row else None


def list_local_media_sources(*, owner: str = "admin", enabled_only: bool = False):
    from app.modules.local_media_models import LocalMediaSource

    sql = "SELECT * FROM local_media_sources WHERE owner=?"
    params: list[object] = [_local_media_owner(owner)]
    if enabled_only:
        sql += " AND enabled=1"
    sql += " ORDER BY id ASC"
    with db.get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [LocalMediaSource.from_row(row) for row in rows]


def upsert_local_library_target(
    source_id: int,
    category: str,
    path: str,
    provider: str = "",
    library_name: str = "",
    library_id: str = "",
    server_path: str = "",
    *,
    owner: str = "admin",
) -> int:
    from app.modules.local_media_models import LOCAL_MEDIA_CATEGORIES

    safe_owner = _local_media_owner(owner)
    safe_category = (category or "").strip().lower()
    safe_path = (path or "").strip()
    safe_provider = (provider or "").strip().lower()
    safe_library_id = (library_id or "").strip()
    safe_library_name = (library_name or "").strip()
    safe_server_path = (server_path or "").strip()
    if safe_category not in LOCAL_MEDIA_CATEGORIES:
        raise ValueError("不支持的本地媒体分类")
    if not safe_path:
        raise ValueError("媒体库目标路径不能为空")
    if safe_provider not in {"", "jellyfin", "emby"}:
        raise ValueError("目标媒体服务器类型无效")
    if safe_provider and not safe_library_name:
        raise ValueError("媒体服务器和媒体库名称必须同时选择")
    if not safe_provider and (safe_library_id or safe_library_name or safe_server_path):
        raise ValueError("未选择媒体服务器时不能绑定媒体库或服务端路径")
    if safe_server_path:
        from app.modules.media_server_path_mapping import MediaServerPathMapping

        safe_server_path = MediaServerPathMapping(
            safe_path, safe_server_path
        ).server_prefix
    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        source = conn.execute(
            "SELECT id FROM local_media_sources WHERE id=? AND owner=?",
            (source_id, safe_owner),
        ).fetchone()
        if not source:
            raise LookupError("本地媒体来源不存在")
        current = {
            row["category"]: Path(row["path"]) for row in conn.execute(
                "SELECT category,path FROM local_library_targets WHERE source_id=? AND owner=?",
                (source_id, safe_owner),
            )
        }
        if safe_category in current and current[safe_category] != Path(safe_path):
            _check_qb_retirement_scope(conn, source_id, safe_owner, target_paths=set({
                **current, safe_category: Path(safe_path),
            }.values()))
        conn.execute(
            "INSERT INTO local_library_targets(source_id,owner,category,path,provider,library_id,library_name,server_path,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(source_id,category) DO UPDATE SET "
            "owner=excluded.owner,path=excluded.path,provider=excluded.provider,"
            "library_id=excluded.library_id,library_name=excluded.library_name,"
            "server_path=excluded.server_path,updated_at=excluded.updated_at",
            (
                source_id,
                safe_owner,
                safe_category,
                safe_path,
                safe_provider,
                safe_library_id,
                safe_library_name,
                safe_server_path,
                timestamp,
                timestamp,
            ),
        )
        row = conn.execute(
            "SELECT id FROM local_library_targets WHERE source_id=? AND category=? AND owner=?",
            (source_id, safe_category, safe_owner),
        ).fetchone()
        return int(row["id"])


def list_local_library_targets(source_id: int | None = None, *, owner: str = "admin"):
    from app.modules.local_media_models import LocalLibraryTarget

    where = "owner=?"
    params: list[object] = [_local_media_owner(owner)]
    if source_id is not None:
        where += " AND source_id=?"
        params.append(source_id)
    with db.get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM local_library_targets WHERE {where} ORDER BY source_id,category,id",
            params,
        ).fetchall()
    return [LocalLibraryTarget.from_row(row) for row in rows]


def _list_local_library_bindings(conn: sqlite3.Connection, owner: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT t.source_id,s.name AS source_name,t.category,t.path AS local_path,"
        "t.provider,t.library_id,t.library_name,t.server_path "
        "FROM local_library_targets t JOIN local_media_sources s "
        "ON s.id=t.source_id AND s.owner=t.owner WHERE t.owner=? "
        "ORDER BY s.id,t.category,t.id", (owner,),
    ).fetchall()


def list_local_library_bindings(*, owner: str = "admin") -> list[sqlite3.Row]:
    """在同一读快照中投影全部来源与归档绑定，避免逐来源 N+1 查询。"""
    with db.get_conn() as conn:
        return _list_local_library_bindings(conn, _local_media_owner(owner))


def local_library_bindings_revision(bindings: Iterable[sqlite3.Row | dict[str, Any]]) -> str:
    fields = ("source_id", "source_name", "category", "local_path", "provider", "library_id", "library_name", "server_path")
    rows = [tuple(str(row[field] or "") for field in fields) for row in bindings]
    return hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()


class LocalLibraryBindingsChanged(ValueError):
    """本地归档绑定的加载快照已失效。"""


def replace_local_library_targets(
    bindings: list[dict[str, Any]],
    *,
    owner: str = "admin",
    expected_revision: str,
) -> str:
    """原子替换当前用户的全部本地归档目标，供统一媒体库页面保存。"""
    from app.modules.local_media_models import LOCAL_MEDIA_CATEGORIES
    from app.modules.local_path_mapping import validate_source_target_roots

    safe_owner = _local_media_owner(owner)
    normalized: list[dict[str, Any]] = []
    paths_by_source: dict[int, list[Path]] = {}
    seen: set[tuple[int, str]] = set()
    for item in bindings:
        source_id = int(item.get("source_id") or 0)
        category = str(item.get("category") or "").strip().lower()
        path = str(item.get("path") or "").strip()
        provider = str(item.get("provider") or "").strip().lower()
        library_id = str(item.get("library_id") or "").strip()
        library_name = str(item.get("library_name") or "").strip()
        server_path = str(item.get("server_path") or "").strip()
        key = (source_id, category)
        if source_id <= 0 or category not in LOCAL_MEDIA_CATEGORIES or key in seen:
            raise ValueError("本地归档目标的来源或分类无效、重复")
        if not path or "\x00" in path:
            raise ValueError("本地归档目标路径无效")
        if provider not in {"", "jellyfin", "emby"}:
            raise ValueError("本地归档目标媒体服务器类型无效")
        if provider and not library_name:
            raise ValueError("媒体服务器和媒体库名称必须同时选择")
        if not provider and (library_id or library_name or server_path):
            raise ValueError("未选择媒体服务器时不能绑定媒体库或服务端路径")
        paths_by_source.setdefault(source_id, []).append(Path(path))
        seen.add(key)
        normalized.append(
            {
                "source_id": source_id,
                "category": category,
                "path": path,
                "provider": provider,
                "library_id": library_id,
                "library_name": library_name,
                "server_path": server_path,
            }
        )

    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _list_local_library_bindings(conn, safe_owner)
        if local_library_bindings_revision(current) != expected_revision:
            raise LocalLibraryBindingsChanged("本地归档映射已由其他操作更新，请核对最新映射")
        sources = {
            int(row["id"]): row
            for row in conn.execute(
                "SELECT id,local_root,enabled FROM local_media_sources WHERE owner=?",
                (safe_owner,),
            ).fetchall()
        }
        for source_id, paths in paths_by_source.items():
            source = sources.get(source_id)
            if source is None:
                raise LookupError("本地媒体来源不存在")
            validate_source_target_roots(Path(source["local_root"]), paths, allow_same_root=not source["enabled"])
        previous_paths: dict[int, set[Path]] = {}
        for row in current:
            previous_paths.setdefault(row["source_id"], set()).add(Path(row["local_path"]))
        for source_id, paths in previous_paths.items():
            desired_paths = set(paths_by_source.get(source_id, ()))
            if desired_paths != paths:
                _check_qb_retirement_scope(conn, source_id, safe_owner, target_paths=desired_paths)
        # 全量表单可能附带未修改的来源，只检查有实际变更的绑定。
        previous = {(row["source_id"], row["category"]): row for row in current}
        changed = []
        for item in normalized:
            old = previous.get((item["source_id"], item["category"]))
            if old and old["local_path"] == item["path"] and all(
                old[field] == item[field] for field in ("provider", "library_id", "library_name", "server_path")
            ):
                del previous[item["source_id"], item["category"]]
            else:
                changed.append(item)
        changed_sources = {source_id for source_id, _category in previous} | {item["source_id"] for item in changed}
        # 与任务领取在同一 SQLite 写入边界内校验，防止执行复验后仍切换目标。
        if any(_local_media_source_has_active_task(conn, source_id=source_id, owner=safe_owner, executing_only=True)
               for source_id in changed_sources):
            raise LocalLibraryBindingsChanged("来源正在执行本地整理，请在任务结束后修改归档绑定")
        conn.executemany("DELETE FROM local_library_targets WHERE owner=? AND source_id=? AND category=?",
                         [(safe_owner, *key) for key in previous])
        for item in changed:
            _insert_target(conn, source_id=item["source_id"], owner=safe_owner, item=item, timestamp=timestamp)
        return local_library_bindings_revision(_list_local_library_bindings(conn, safe_owner))


def admit_local_media_task(
    source_id: int,
    qb_hash: str,
    content_path: str,
    *,
    owner: str = "admin",
    qb_identity: str = "",
    trigger: str = "qb_completed",
    operation_token: str = "",
    expected_source_snapshot: dict | None = None,
    cancelled=None,
) -> tuple[int, bool]:
    """在准入事务内返回任务 ID 及本次是否新增等待任务。"""
    import uuid

    from app.modules.local_media_models import LOCAL_MEDIA_TRIGGERS

    safe_owner = _local_media_owner(owner)
    safe_trigger = (trigger or "").strip().lower()
    safe_path = _canonical_local_media_content_path(content_path)
    normalized_hash = (qb_hash or "").strip().lower() or None
    if safe_trigger not in LOCAL_MEDIA_TRIGGERS:
        raise ValueError("不支持的本地媒体任务触发方式")
    timestamp = db.now()
    token = (operation_token or uuid.uuid4().hex)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_source_snapshot(conn, source_id, safe_owner, expected_source_snapshot, cancelled)
        source = conn.execute(
            "SELECT enabled FROM local_media_sources WHERE id=? AND owner=?",
            (source_id, safe_owner),
        ).fetchone()
        if not source:
            raise LookupError("本地媒体来源不存在")
        if safe_trigger == "qb_completed" and normalized_hash and not source["enabled"]:
            raise LocalMediaSourceChanged("该来源的 qB 完成自动接管已停用")

        active = _active_local_media_task_for_path(
            conn,
            source_id=source_id,
            owner=safe_owner,
            content_path=safe_path,
        )
        if normalized_hash:
            return _admit_qb_local_media_task(
                conn, owner=safe_owner, source_id=source_id, qb_hash=normalized_hash,
                qb_identity=qb_identity, content_path=safe_path, trigger=safe_trigger,
                token=token, timestamp=timestamp, active=active,
            )
        if active is not None:
            _normalize_local_media_task_path(conn, active, safe_path)
            return int(active["id"]), False

        return _insert_waiting_task(
            conn, owner=safe_owner, source_id=source_id, qb_hash=None,
            content_path=safe_path, trigger=safe_trigger, token=token, timestamp=timestamp, qb_identity=qb_identity,
        ), True


def create_and_link_qb_local_media_task(
    request_id: int,
    source_id: int,
    qb_hash: str,
    content_path: str,
    *,
    owner: str = "admin",
    qb_identity: str = "",
    expected_source_snapshot: dict | None = None,
) -> tuple[int, bool]:
    """按种子实例原子关联下载请求，返回任务 ID 及本次是否新建任务。"""
    import uuid

    from app.modules.local_media_models import LocalMediaTask

    safe_owner = _local_media_owner(owner)
    safe_path = _canonical_local_media_content_path(content_path)
    normalized_hash = (qb_hash or "").strip().lower()
    if not normalized_hash:
        raise ValueError("qB 任务标识不能为空")

    timestamp = db.now()
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_source_snapshot(conn, source_id, safe_owner, expected_source_snapshot)
        request_row = conn.execute(
            "SELECT local_import_status,local_import_target FROM download_requests WHERE id=?",
            (request_id,),
        ).fetchone()
        if request_row is None:
            raise LookupError("下载请求不存在")
        source = conn.execute(
            "SELECT enabled FROM local_media_sources WHERE id=? AND owner=?",
            (source_id, safe_owner),
        ).fetchone()
        if not source:
            raise LookupError("本地媒体来源不存在")
        if not source["enabled"]:
            raise LocalMediaSourceChanged("该来源的 qB 完成自动接管已停用")

        current_target = str(request_row["local_import_target"] or "")
        if current_target:
            linked = conn.execute(
                "SELECT * FROM local_media_tasks WHERE id=? AND source_id=? AND owner=?",
                (linked_local_media_task_id(current_target), source_id, safe_owner),
            ).fetchone()
            if linked is not None:
                task = LocalMediaTask.from_row(linked)
                if (task.qb_hash == normalized_hash and (not qb_identity or task.qb_identity == qb_identity)
                        and _canonical_local_media_content_path(task.content_path) == safe_path):
                    reconcile_local_media_downloads(conn, task_id=task.id)
                    return task.id, False
            raise ValueError("下载请求已绑定其他本地整理任务或种子实例")
        if str(request_row["local_import_status"] or "") not in {"", "pending"}:
            raise ValueError("下载请求的本地入库状态已结束")

        active = _active_local_media_task_for_path(
            conn,
            source_id=source_id,
            owner=safe_owner,
            content_path=safe_path,
            defer_same_source_overlap=True,
        )
        task_id, created = _admit_qb_local_media_task(
            conn, owner=safe_owner, source_id=source_id, qb_hash=normalized_hash,
            qb_identity=qb_identity, content_path=safe_path, trigger="qb_completed",
            token=uuid.uuid4().hex, timestamp=timestamp, active=active,
        )
        if not download_requests_repo.link_local_media_task_conn(
            conn, request_id, task_id, safe_path, timestamp=timestamp,
        ):
            raise ValueError("下载请求的本地入库状态已变化")
        reconcile_local_media_downloads(conn, task_id=task_id)
        return task_id, created


def list_download_requests_for_local_media_task(task_id: int) -> list[sqlite3.Row]:
    """返回绑定到同一本地整理任务的下载事务。"""
    target = f"local-media-task:{task_id}"
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM download_requests WHERE local_import_target=? ORDER BY id",
            (target,),
        ).fetchall()


def retire_prewrite_qb_import_conn(
    conn: sqlite3.Connection, target: str, qb_hash: str, qb_identity: str, *, allow_missing: bool,
) -> bool:
    """在下载取消事务内停止尚无文件步骤的原任务，保留失败和待确认记录。"""
    task_id = linked_local_media_task_id(target)
    if task_id is None:
        return False
    task = conn.execute(
        "SELECT id,qb_hash,qb_identity,status,error,warning,rules_snapshot,"
        "EXISTS(SELECT 1 FROM local_media_operation_steps WHERE task_id=t.id) AS has_steps "
        "FROM local_media_tasks t WHERE id=?",
        (task_id,),
    ).fetchone()
    if task is None:
        return allow_missing
    status = task["status"]
    keep_history = status in {"failed", "requires_manual"}
    task_hash = task["qb_hash"] or archived_qb_hash(str(task["rules_snapshot"] or ""))
    if (
        str(task_hash).strip().lower() != qb_hash
        or ((keep_history or task["qb_identity"]) and task["qb_identity"] != qb_identity)
        or status not in {"waiting_stable", "recognizing", "planned", "failed", "requires_manual"}
        or task["has_steps"]
        or db.is_interrupted_local_media_write_error(task["error"], task["warning"])
    ):
        return False
    if keep_history:
        _release_local_media_qb_binding(conn, task["id"], qb_hash)
        if status == "requires_manual":
            timestamp = db.now()
            conn.execute(
                "UPDATE local_media_tasks SET status='failed',version=version+1,"
                "completed_at=COALESCE(completed_at,?),updated_at=? WHERE id=?",
                (timestamp, timestamp, task["id"]),
            )
    else:
        conn.execute("DELETE FROM local_media_tasks WHERE id=?", (task["id"],))
    return True


def get_local_media_task(task_id: int, *, owner: str = "admin"):
    from app.modules.local_media_models import LocalMediaTask

    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM local_media_tasks WHERE id=? AND owner=?",
            (task_id, _local_media_owner(owner)),
        ).fetchone()
    return LocalMediaTask.from_row(row) if row else None


def list_local_media_tasks(*, owner: str = "admin", status: str = "", limit: int = 200, before_id: int = 0):
    from app.modules.local_media_models import LOCAL_TASK_STATUSES, LocalMediaTask

    sql = "SELECT * FROM local_media_tasks WHERE owner=?"
    params: list[object] = [_local_media_owner(owner)]
    if status:
        if status not in LOCAL_TASK_STATUSES:
            raise ValueError("不支持的本地媒体任务状态")
        sql += " AND status=?"
        params.append(status)
    if before_id:
        sql += " AND id<?"
        params.append(before_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(limit, 1000)))
    with db.get_conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [LocalMediaTask.from_row(row) for row in rows]


def list_local_media_qb_write_conflicts(qb_hashes: list[str]) -> list[sqlite3.Row]:
    """返回正在修改文件/刷新媒体库的 qB 关联任务，供所有控制入口共用。

    schema 或 SQLite 状态不可用时异常必须上抛，由控制层对 resume/delete
    失败关闭；这里不能把“无法判断”伪装成“没有冲突”。
    """
    normalized = sorted(
        {
            (value or "").strip().casefold()
            for value in qb_hashes
            if (value or "").strip()
        }
    )
    if not normalized:
        return []
    if len(normalized) > 200:
        raise ValueError("单次最多检查 200 个 qBittorrent 任务")
    placeholders = ",".join("?" for _ in normalized)
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT id,qb_hash,status FROM local_media_tasks "
            f"WHERE lower(COALESCE(qb_hash,'')) IN ({placeholders}) "
            "AND status IN ('moving','verifying','refreshing','rolling_back') "
            "ORDER BY id",
            normalized,
        ).fetchall()


def list_waiting_local_media_tasks(*, owner: str = "admin", limit: int = 500):
    """按进入顺序领取待处理任务，避免最新任务窗口长期饿死旧任务。"""
    from app.modules.local_media_models import LocalMediaTask

    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM local_media_tasks WHERE owner=? AND status='waiting_stable' "
            "ORDER BY id ASC LIMIT ?",
            (_local_media_owner(owner), max(1, min(limit, 1000))),
        ).fetchall()
    return [LocalMediaTask.from_row(row) for row in rows]


def can_clear_local_media_task(
    task_id: int, status: str, active_confirmations: set[str], *, error: object, warning: object = "",
) -> bool:
    # 已发生或状态未明的文件写入需留任务及步骤供核验。
    return (
        (status in _LOCAL_MEDIA_TERMINAL_TASK_STATUSES or status == "requires_manual")
        and str(task_id) not in active_confirmations
        and not db.is_interrupted_local_media_write_error(error, warning)
        and not has_pending_qb_retirement(status, warning)
    )


def clear_selected_local_logs_conn(conn: sqlite3.Connection, owner: str, selected: list[int]) -> int:
    """两个日志入口共用已通过保护检查的集合，清除日志本身不会排队。"""
    if not selected:
        return 0
    scope = "owner=? AND id IN (SELECT value FROM json_each(?))"
    params = (_local_media_owner(owner), json.dumps(selected))
    # 只释放原种子身份一致且未动过文件的失败绑定。保留失败事实和种子身份，
    # 用户从下载记录主动重试时仍由 tracker 重新核对下载器、种子和路径。
    conn.execute(
        "UPDATE download_requests AS r SET local_import_target='',updated_at=? "
        f"FROM (SELECT id,qb_hash,qb_identity FROM local_media_tasks WHERE {scope} "
        "AND status='failed' AND qb_identity<>'' AND NOT EXISTS ("
        "SELECT 1 FROM local_media_operation_steps WHERE task_id=local_media_tasks.id)) AS t "
        "WHERE r.local_import_target='local-media-task:' || t.id AND r.local_import_status='failed' "
        "AND r.qb_status='completed' AND r.status NOT IN ('cancelled','resubmitted') "
        "AND r.qb_completion_identity=t.qb_identity AND lower(r.qb_task_id)=lower(t.qb_hash)",
        (db.now(), *params),
    )
    return conn.execute(f"DELETE FROM local_media_tasks WHERE {scope}", params).rowcount


def delete_local_media_tasks(
    task_ids: list[int], *, owner: str = "admin"
) -> dict[str, int]:
    """清理已选日志，保留执行、确认或写入核验所需的任务和步骤。"""

    safe_owner = _local_media_owner(owner)
    normalized_ids: list[int] = []
    for raw_task_id in task_ids:
        if isinstance(raw_task_id, bool) or not isinstance(raw_task_id, int) or raw_task_id <= 0:
            raise ValueError("日志 ID 必须是正整数")
        if raw_task_id not in normalized_ids:
            normalized_ids.append(raw_task_id)
    if not normalized_ids:
        return {"requested": 0, "deleted": 0, "skipped_busy": 0, "missing": 0}
    if len(normalized_ids) > 500:
        raise ValueError("单次最多清除 500 条本地整理日志")

    placeholders = ",".join("?" for _ in normalized_ids)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            f"SELECT id,status,error,warning FROM local_media_tasks WHERE owner=? AND id IN ({placeholders})",
            [safe_owner, *normalized_ids],
        ).fetchall()
        _, active_tasks, _ = organize_history_repo.active_organize_confirmation_refs(conn)
        selected = [row["id"] for row in rows if can_clear_local_media_task(
            row["id"], row["status"], active_tasks, error=row["error"], warning=row["warning"],
        )]
        deleted = clear_selected_local_logs_conn(conn, safe_owner, selected)
    result = {
        "requested": len(normalized_ids),
        "deleted": deleted,
        "skipped_busy": len(rows) - deleted,
        "missing": len(normalized_ids) - len(rows),
    }
    skipped_interrupted = sum(db.is_interrupted_local_media_write_error(row["error"], row["warning"]) for row in rows)
    if skipped_interrupted:
        result["skipped_interrupted"] = skipped_interrupted
    skipped_qb_retirement = sum(has_pending_qb_retirement(row["status"], row["warning"]) for row in rows)
    if skipped_qb_retirement:
        result["skipped_qb_retirement"] = skipped_qb_retirement
    return result


def get_local_media_diagnostic_summary(
    *, owner: str = "admin"
) -> dict[str, dict[str, int]]:
    """只读聚合本地媒体运行状态，不读取路径、标题、哈希或错误正文。"""
    safe_owner = _local_media_owner(owner)
    with db.get_conn() as conn:
        source_row = conn.execute(
            "SELECT COUNT(*) AS total,"
            "SUM(CASE WHEN enabled=1 THEN 1 ELSE 0 END) AS enabled,"
            "SUM(CASE WHEN enabled=1 THEN 0 ELSE 1 END) AS disabled,"
            "SUM(CASE WHEN mode='move' THEN 1 ELSE 0 END) AS move_mode,"
            "SUM(CASE WHEN mode='preview_only' THEN 1 ELSE 0 END) AS preview_only_mode,"
            "SUM(CASE WHEN enabled=1 AND NOT EXISTS ("
            "SELECT 1 FROM local_library_targets t WHERE t.source_id=s.id AND t.owner=s.owner"
            ") THEN 1 ELSE 0 END) AS enabled_without_targets "
            "FROM local_media_sources s WHERE owner=?",
            (safe_owner,),
        ).fetchone()
        task_row = conn.execute(
            "SELECT COUNT(*) AS total,"
            "SUM(CASE WHEN status='waiting_stable' THEN 1 ELSE 0 END) AS waiting_stable,"
            "SUM(CASE WHEN status IN ('recognizing','moving','verifying','refreshing','rolling_back') "
            "THEN 1 ELSE 0 END) AS active,"
            "SUM(CASE WHEN status='requires_manual' THEN 1 ELSE 0 END) AS requires_manual,"
            "SUM(CASE WHEN status='planned' THEN 1 ELSE 0 END) AS planned,"
            "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,"
            "SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed,"
            "SUM(CASE WHEN trigger='qb_completed' THEN 1 ELSE 0 END) AS qb_completed,"
            "SUM(CASE WHEN trigger='scan' THEN 1 ELSE 0 END) AS scan,"
            "SUM(CASE WHEN trigger='manual' THEN 1 ELSE 0 END) AS manual "
            "FROM local_media_tasks WHERE owner=?",
            (safe_owner,),
        ).fetchone()

    def counts(row, keys: tuple[str, ...]) -> dict[str, int]:
        return {key: max(0, int(row[key] or 0)) for key in keys}

    return {
        "sources": counts(
            source_row,
            (
                "total",
                "enabled",
                "disabled",
                "move_mode",
                "preview_only_mode",
                "enabled_without_targets",
            ),
        ),
        "tasks": counts(
            task_row,
            (
                "total",
                "waiting_stable",
                "active",
                "requires_manual",
                "planned",
                "failed",
                "completed",
                "qb_completed",
                "scan",
                "manual",
            ),
        ),
    }


def prepare_manual_local_media_task(
    source_id: int,
    content_path: str,
    *,
    snapshot_digest: str,
    owner: str = "admin",
    tmdb_id: str = "",
    media_type: str = "",
    rules_snapshot: str = "",
    season_override: int | None = None,
    episode_override: int | None = None,
    numbering_mode: str = "auto",
    expected_qb_task: tuple[int, str] | None = None,
) -> int:
    """在一次事务内保存已确认的手动预览并认领任务。"""
    from app.modules.local_media_models import renew_local_media_operation_token

    if not snapshot_digest.startswith("preview:"):
        raise ValueError("缺少已确认的整理计划，请重新生成预览")
    safe_owner = _local_media_owner(owner)
    safe_path = _canonical_local_media_content_path(content_path)
    normalized_type = (media_type or "").strip().lower()
    from app.modules.episode_mapping import NUMBERING_MODES, normalize_numbering_mode

    raw_numbering_mode = (numbering_mode or "auto").strip().lower()
    if raw_numbering_mode not in NUMBERING_MODES:
        raise ValueError("剧集编号模式无效")
    normalized_numbering_mode = normalize_numbering_mode(raw_numbering_mode)
    if normalized_type and normalized_type not in {"movie", "tv"}:
        raise ValueError("媒体类型必须是 movie 或 tv")
    if season_override is not None:
        if isinstance(season_override, bool) or not isinstance(season_override, int):
            raise ValueError("季数必须是整数")
        if not 0 <= season_override <= 99:
            raise ValueError("季数超出允许范围")
    if episode_override is not None:
        if isinstance(episode_override, bool) or not isinstance(episode_override, int):
            raise ValueError("集数必须是整数")
        if not 1 <= episode_override <= 999:
            raise ValueError("集数超出允许范围")
    if normalized_type == "movie" and (
        season_override is not None or episode_override is not None
    ):
        raise ValueError("电影任务不能指定季数或集数")
    if normalized_type == "movie":
        normalized_numbering_mode = "auto"
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        source = conn.execute(
            "SELECT id FROM local_media_sources WHERE id=? AND owner=?",
            (source_id, safe_owner),
        ).fetchone()
        if not source:
            raise LookupError("本地媒体来源不存在")
        active = _active_local_media_task_for_path(
            conn,
            source_id=source_id,
            owner=safe_owner,
            content_path=safe_path,
        )
        if active is not None and active["status"] != "requires_manual":
            raise ValueError("该目录已有任务正在处理中")
        existing = active or _latest_terminal_local_media_task_for_path(
            conn,
            source_id=source_id,
            owner=safe_owner,
            content_path=safe_path,
        )
        if existing is not None and existing["status"] == "failed" and archived_qb_hash(existing["rules_snapshot"]):
            existing = None
        if expected_qb_task is not None and (
            existing is None or (existing["id"], existing["qb_identity"]) != expected_qb_task
            or existing["status"] not in {"failed", "requires_manual"}
        ):
            raise ValueError("原 qB 整理任务已变化，请重新检查并生成预览")
        timestamp = db.now()
        if existing and existing["status"] in {"failed", "requires_manual"}:
            if db.is_interrupted_local_media_write_error(existing["error"], existing["warning"]):
                raise ValueError("上次本地整理的写入结果尚待核验，请核验文件并通过任务重试确认")
            task_id = int(existing["id"])
            cur = conn.execute(
                "UPDATE local_media_tasks SET content_path=?,status='recognizing',"
                "stable_since='',snapshot_digest=?,"
                "recognition_summary='',rules_snapshot=?,tmdb_id=?,media_type=?,"
                "season_override=?,episode_override=?,numbering_mode=?,title='',year='',"
                "operation_token=?,confirmation_actor='',error='',warning='',completed_at=NULL,"
                "attempts=attempts+1,version=version+2,updated_at=? "
                "WHERE id=? AND owner=? AND status IN ('failed','requires_manual')",
                (
                    safe_path,
                    snapshot_digest,
                    (rules_snapshot or ""),
                    (tmdb_id or "").strip(),
                    normalized_type,
                    season_override,
                    episode_override,
                    normalized_numbering_mode,
                    renew_local_media_operation_token(existing["operation_token"]),
                    timestamp,
                    task_id,
                    safe_owner,
                ),
            )
            if cur.rowcount != 1:
                raise ValueError("任务状态已变化，请刷新后重试")
            conn.execute(
                "DELETE FROM local_media_task_items WHERE task_id=?",
                (task_id,),
            )
            return task_id
        cur = conn.execute(
            "INSERT INTO local_media_tasks(owner,source_id,qb_hash,content_path,trigger,status,"
            "operation_token,snapshot_digest,rules_snapshot,tmdb_id,media_type,season_override,episode_override,"
            "numbering_mode,attempts,version,created_at,updated_at) "
            "VALUES(?,?,NULL,?,'manual','recognizing',?,?,?,?,?,?,?,?,1,2,?,?)",
            (
                safe_owner,
                source_id,
                safe_path,
                renew_local_media_operation_token(),
                snapshot_digest,
                (rules_snapshot or ""),
                (tmdb_id or "").strip(),
                normalized_type,
                season_override,
                episode_override,
                normalized_numbering_mode,
                timestamp,
                timestamp,
            ),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid


def claim_local_media_task(
    task_id: int,
    *,
    expected: str = "waiting_stable",
    next_status: str = "recognizing",
    owner: str = "admin",
    expected_version: int | None = None,
) -> bool:
    from app.modules.local_media_models import LOCAL_TASK_STATUSES

    if expected not in LOCAL_TASK_STATUSES or next_status not in LOCAL_TASK_STATUSES:
        raise ValueError("不支持的本地媒体任务状态")
    timestamp = db.now()
    safe_owner = _local_media_owner(owner)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        task = conn.execute(
            "SELECT version,error,warning FROM local_media_tasks WHERE id=? AND owner=? AND status=?",
            (task_id, safe_owner, expected),
        ).fetchone()
        if task is None or (expected_version is not None and task["version"] != expected_version):
            return False
        review_error = db.local_media_write_review_error(task["error"], task["warning"])
        cur = conn.execute(
            "UPDATE local_media_tasks SET status=?,attempts=attempts+1,version=version+1,"
            "confirmation_actor=CASE WHEN ?='' THEN '' ELSE confirmation_actor END,"
            "error=?,updated_at=? WHERE id=? AND owner=? AND status=?",
            (next_status, review_error, review_error, timestamp, task_id, safe_owner, expected),
        )
        return cur.rowcount == 1


def claim_local_media_confirmation_task(
    task_id: int,
    *,
    owner: str = "admin",
    expected_version: int,
    expected_snapshot_digest: str = "",
    confirmed_snapshot_digest: str,
    tmdb_id: str,
    media_type: str,
    rules_snapshot: str,
    season_override: int | None = None,
    episode_override: int | None = None,
    numbering_mode: str = "auto",
    title: str = "",
    year: str = "",
    confirmation_actor: str = "human",
) -> bool:
    """把仍然有效的本地待确认任务原子转换为执行态。"""
    if not confirmed_snapshot_digest or confirmed_snapshot_digest.startswith("preview:"):
        raise ValueError("本地媒体确认源快照无效，请重新检查")
    normalized_type = (media_type or "").strip().lower()
    normalized_tmdb_id = (tmdb_id or "").strip()
    from app.modules.episode_mapping import NUMBERING_MODES, normalize_numbering_mode

    raw_numbering_mode = (numbering_mode or "auto").strip().lower()
    if raw_numbering_mode not in NUMBERING_MODES:
        raise ValueError("剧集编号模式无效")
    normalized_numbering_mode = normalize_numbering_mode(raw_numbering_mode)
    if not normalized_tmdb_id or normalized_type not in {"movie", "tv"}:
        raise ValueError("候选媒体参数无效")
    normalized_actor = (confirmation_actor or "human").strip().lower()
    if normalized_actor not in {"human", "agent"}:
        raise ValueError("确认执行者无效")
    if isinstance(expected_version, bool) or expected_version <= 0:
        raise ValueError("本地媒体任务版本无效")
    for value, minimum, maximum, label in (
        (season_override, 0, 99, "季数"),
        (episode_override, 1, 999, "集数"),
    ):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label}必须是整数")
        if not minimum <= value <= maximum:
            raise ValueError(f"{label}超出允许范围")
    if normalized_type == "movie":
        season_override = None
        episode_override = None
        normalized_numbering_mode = "auto"

    where = "id=? AND owner=? AND status='requires_manual' AND version=?"
    where_params: list[object] = [task_id, _local_media_owner(owner), expected_version]
    params: list[object] = [
        confirmed_snapshot_digest,
        (rules_snapshot or ""),
        normalized_tmdb_id,
        normalized_type,
        season_override,
        episode_override,
        normalized_numbering_mode,
        (title or ""),
        (year or ""),
        normalized_actor,
        db.now(),
    ]
    expected_digest = (expected_snapshot_digest or "").strip()
    if expected_digest:
        where += " AND snapshot_digest=?"
        where_params.append(expected_digest)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            f"SELECT error,warning FROM local_media_tasks WHERE {where}", where_params,
        ).fetchone()
        if not current or db.is_interrupted_local_media_write_error(current["error"], current["warning"]):
            return False
        cur = conn.execute(
            "UPDATE local_media_tasks SET status='recognizing',attempts=attempts+1,"
            "snapshot_digest=?,recognition_summary='',rules_snapshot=?,tmdb_id=?,media_type=?,"
            "season_override=?,episode_override=?,numbering_mode=?,"
            "title=?,year=?,confirmation_actor=?,error='',warning='',completed_at=NULL,"
            "version=version+1,updated_at=? "
            f"WHERE {where}",
            [*params, *where_params],
        )
        return cur.rowcount == 1


def reconcile_local_media_downloads(
    conn: sqlite3.Connection, *, task_id: int | None = None,
) -> int:
    """在任务事务内投影重试排队和结果；启动时也修复历史未收束请求。"""
    status = "CASE WHEN t.status='waiting_stable' THEN 'pending' ELSE t.status END"
    completed_at = "CASE WHEN t.status IN ('waiting_stable','planned') THEN NULL ELSE COALESCE(t.completed_at,t.updated_at) END"
    return conn.execute(
        "UPDATE download_requests AS r SET local_import_status=" + status + ","
        "local_import_error=COALESCE(t.error,''),local_import_completed_at=" + completed_at + ","
        "updated_at=t.updated_at FROM local_media_tasks AS t "
        "WHERE t.id=CAST(substr(r.local_import_target,18) AS INTEGER) "
        "AND r.local_import_target='local-media-task:' || t.id "
        "AND COALESCE(r.status,'')!='cancelled' "
        "AND COALESCE(r.local_import_status,'') IN ('','pending','requires_manual','failed','planned') "
        "AND t.status IN ('waiting_stable','completed','failed','requires_manual','planned') "
        "AND (r.local_import_status IS NOT (" + status + ") "
        "OR r.local_import_error IS NOT COALESCE(t.error,'') "
        "OR r.local_import_completed_at IS NOT (" + completed_at + "))"
        + (" AND t.id=?" if task_id is not None else ""),
        (task_id,) if task_id is not None else (),
    ).rowcount


def update_local_media_task(task_id: int, *, owner: str = "admin", **fields) -> bool:
    from app.modules.local_media_models import LOCAL_TASK_STATUSES

    if "content_path" in fields:
        raise ValueError("本地媒体任务路径只能通过原子准入接口设置")
    allowed = {
        "status",
        "stable_since",
        "snapshot_digest",
        "rules_snapshot",
        "recognition_summary",
        "tmdb_id",
        "media_type",
        "season_override",
        "episode_override",
        "numbering_mode",
        "title",
        "year",
        "error",
        "warning",
        "confirmation_actor",
        "completed_at",
    }
    sets: list[str] = []
    params: list[object] = []
    for key, value in fields.items():
        if key not in allowed:
            continue
        if key == "status" and value not in LOCAL_TASK_STATUSES:
            raise ValueError("不支持的本地媒体任务状态")
        sets.append(f"{key}=?")
        params.append(value)
    if not sets:
        return False
    sets.extend(["version=version+1", "updated_at=?"])
    params.extend([db.now(), task_id, _local_media_owner(owner)])
    with db.get_conn() as conn:
        cur = conn.execute(
            f"UPDATE local_media_tasks SET {', '.join(sets)} WHERE id=? AND owner=?",
            params,
        )
        if cur.rowcount == 1:
            reconcile_local_media_downloads(conn, task_id=task_id)
        return cur.rowcount == 1


def add_local_media_task_item(
    task_id: int,
    source_path: str,
    target_path: str = "",
    *,
    role: str = "metadata",
    media_group: str = "",
    action: str = "move",
    size: int = 0,
    mtime_ns: int = 0,
    device: int = 0,
    inode: int = 0,
    owner: str = "admin",
) -> int:
    safe_owner = _local_media_owner(owner)
    timestamp = db.now()
    with db.get_conn() as conn:
        task = conn.execute(
            "SELECT id FROM local_media_tasks WHERE id=? AND owner=?",
            (task_id, safe_owner),
        ).fetchone()
        if not task:
            raise LookupError("本地媒体任务不存在")
        conn.execute(
            "INSERT INTO local_media_task_items(task_id,owner,source_path,target_path,role,media_group,"
            "action,size,mtime_ns,device,inode,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(task_id,source_path) DO UPDATE SET target_path=excluded.target_path,"
            "role=excluded.role,media_group=excluded.media_group,action=excluded.action,size=excluded.size,"
            "mtime_ns=excluded.mtime_ns,device=excluded.device,inode=excluded.inode,updated_at=excluded.updated_at",
            (
                task_id,
                safe_owner,
                source_path,
                target_path,
                role,
                media_group,
                action,
                max(0, size),
                mtime_ns,
                device,
                inode,
                timestamp,
                timestamp,
            ),
        )
        row = conn.execute(
            "SELECT id FROM local_media_task_items WHERE task_id=? AND source_path=? AND owner=?",
            (task_id, source_path, safe_owner),
        ).fetchone()
        return int(row["id"])


def list_local_media_task_items(
    task_id: int, *, owner: str = "admin"
) -> list[sqlite3.Row]:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT * FROM local_media_task_items WHERE task_id=? AND owner=? ORDER BY id",
            (task_id, _local_media_owner(owner)),
        ).fetchall()


def add_local_media_operation_step(
    task_id: int,
    operation_token: str,
    step_index: int,
    action: str,
    source_path: str = "",
    target_path: str = "",
    *,
    owner: str = "admin",
) -> int:
    safe_owner = _local_media_owner(owner)
    with db.get_conn() as conn:
        task = conn.execute(
            "SELECT id FROM local_media_tasks WHERE id=? AND owner=?",
            (task_id, safe_owner),
        ).fetchone()
        if not task:
            raise LookupError("本地媒体任务不存在")
        conn.execute(
            "INSERT INTO local_media_operation_steps(task_id,operation_token,step_index,action,"
            "source_path,target_path,status) VALUES(?,?,?,?,?,?,'pending') "
            "ON CONFLICT(task_id,operation_token,step_index) DO UPDATE SET "
            "action=excluded.action,source_path=excluded.source_path,target_path=excluded.target_path,"
            "status='pending',error='',started_at=NULL,finished_at=NULL,published_identity=''",
            (
                task_id,
                operation_token,
                step_index,
                action,
                source_path,
                target_path,
            ),
        )
        row = conn.execute(
            "SELECT id FROM local_media_operation_steps WHERE task_id=? AND operation_token=? AND step_index=?",
            (task_id, operation_token, step_index),
        ).fetchone()
        return int(row["id"])


def update_local_media_operation_step(
    step_id: int,
    status: str,
    *,
    error: str = "",
    published_identity: tuple[int, int, int, int] | None = None,
) -> bool:
    safe_status = (status or "").strip().lower()
    if safe_status not in {"pending", "running", "completed", "failed", "rolled_back"}:
        raise ValueError("不支持的本地媒体操作步骤状态")
    timestamp = db.now()
    assignments = ["status=?", "error=?"]
    params: list[object] = [safe_status, (error or "")[:1000]]
    if safe_status == "running":
        assignments.append("started_at=COALESCE(started_at,?)")
        params.append(timestamp)
    if safe_status in {"completed", "failed", "rolled_back"}:
        assignments.extend(["finished_at=?", "published_identity=?"])
        params.extend([timestamp, json.dumps(published_identity)
                       if safe_status == "completed" and published_identity is not None else ""])
    params.append(step_id)
    with db.get_conn() as conn:
        cur = conn.execute(
            f"UPDATE local_media_operation_steps SET {', '.join(assignments)} WHERE id=?",
            params,
        )
        return cur.rowcount == 1


def list_local_media_operation_steps(
    task_id: int, *, owner: str = "admin"
) -> list[sqlite3.Row]:
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT steps.* FROM local_media_operation_steps AS steps "
            "JOIN local_media_tasks AS tasks ON tasks.id=steps.task_id "
            "WHERE steps.task_id=? AND tasks.owner=? ORDER BY steps.id",
            (task_id, _local_media_owner(owner)),
        ).fetchall()


def update_local_media_source(
    source_id: int, *, owner: str = "admin", **fields
) -> bool:
    allowed = {
        "name",
        "qb_profile",
        "qb_path_prefix",
        "local_root",
        "enabled",
        "media_type",
        "mode",
    }
    normalized_fields: list[tuple[str, object]] = []
    for key, value in fields.items():
        if key not in allowed:
            continue
        if key == "mode" and value not in {"move", "preview_only"}:
            raise ValueError("本地媒体来源仅支持 move 或 preview_only")
        if key == "media_type" and value not in {"auto", "movie", "tv", "nsfw"}:
            raise ValueError("本地媒体来源类型必须是 auto、movie、tv 或 nsfw")
        if key == "enabled":
            value = 1 if value else 0
        else:
            value = str(value or "").strip()
        if key in {"name", "local_root"} and not value:
            raise ValueError("本地媒体来源名称和路径不能为空")
        normalized_fields.append((key, value))
    if not normalized_fields:
        return False
    sets = [f"{key}=?" for key, _value in normalized_fields]
    params = [value for _key, value in normalized_fields]
    sets.append("updated_at=?")
    safe_owner = _local_media_owner(owner)
    params.extend([db.now(), source_id, safe_owner])
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT name,qb_profile,qb_path_prefix,local_root,enabled,media_type,mode "
            "FROM local_media_sources WHERE id=? AND owner=?",
            (source_id, safe_owner),
        ).fetchone()
        if current is None:
            return False
        operational_changed = any(
            key != "name" and current[key] != value for key, value in normalized_fields
        )
        if operational_changed and _local_media_source_has_active_task(
            conn,
            source_id=source_id,
            owner=safe_owner,
        ):
            raise ValueError("来源仍有未完成任务，不能修改运行配置")
        current_mapping = (str(current["local_root"]), str(current["qb_path_prefix"] or ""))
        proposed = dict(normalized_fields)
        proposed_mapping = (str(proposed.get("local_root", current_mapping[0])),
                            str(proposed.get("qb_path_prefix", current_mapping[1])))
        if current_mapping != proposed_mapping:
            _check_qb_retirement_scope(
                conn, source_id, safe_owner, source_mapping=(current_mapping, proposed_mapping),
            )
        cur = conn.execute(
            f"UPDATE local_media_sources SET {', '.join(sets)} WHERE id=? AND owner=?",
            params,
        )
        return cur.rowcount == 1


def delete_local_media_source(source_id: int, *, owner: str = "admin", expected_snapshot: dict | None = None,
                              cancelled=None) -> bool:
    safe_owner = _local_media_owner(owner)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_source_snapshot(conn, source_id, safe_owner, expected_snapshot, cancelled)
        if _local_media_source_has_active_task(
            conn,
            source_id=source_id,
            owner=safe_owner,
        ):
            raise ValueError("来源仍有未完成任务，不能删除")
        with closing(_pending_qb_retirements(conn, source_id, safe_owner)) as retirements:
            pending = next(retirements, None)
        if pending is not None:
            raise ValueError(f"整理任务 #{pending['id']} 仍需核对 qB 种子移除，请处理后再删除来源")
        cur = conn.execute(
            "DELETE FROM local_media_sources WHERE id=? AND owner=?",
            (source_id, safe_owner),
        )
        return cur.rowcount == 1


def local_media_retry_requires_closeout(diagnostic: str, rules_snapshot: str, *, has_steps: bool) -> bool:
    """只有无步骤、无归档凭据的进程中断，才可在人工核对后重新规划。"""
    if not diagnostic:
        return False
    if has_steps or not diagnostic.startswith(db.LOCAL_MEDIA_INTERRUPTED_WRITE_ERROR_PREFIX):
        return True
    # 全部文件跳过时也可能已经退役 qB 种子，凭据仍绑定原操作。
    return (LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD in rules_snapshot
            and json.loads(rules_snapshot).get(LOCAL_MEDIA_ARCHIVE_RECEIPT_FIELD) is not None)


def reset_local_media_task(
    task_id: int,
    *,
    owner: str = "admin",
    tmdb_id: str | None = None,
    media_type: str | None = None,
    season_override: int | None = None,
    episode_override: int | None = None,
    preview_digest: str = "",
    rules_snapshot: str = "",
    numbering_mode: str | None = None,
    confirm_interrupted_write: bool = False,
    expected_version: int | None = None,
    expected_status: str | None = None,
    expected_snapshot: dict | None = None,
    cancelled=None,
) -> bool:
    """统一重试事务；Web 显式核验与 Agent 版本条件共用同一状态重置。"""
    from app.modules.local_media_models import renew_local_media_operation_token

    safe_status = None if expected_status is None else expected_status.strip().lower()
    if safe_status is not None and safe_status not in {"failed", "requires_manual"}:
        return False
    if expected_version is not None and (
        isinstance(expected_version, bool) or expected_version < 1
    ):
        return False
    normalized_type = (
        None if media_type is None else (media_type or "").strip().lower()
    )
    normalized_numbering_mode = None
    if numbering_mode is not None:
        from app.modules.episode_mapping import (
            NUMBERING_MODES,
            normalize_numbering_mode,
        )

        raw_numbering_mode = (numbering_mode or "auto").strip().lower()
        if raw_numbering_mode not in NUMBERING_MODES:
            raise ValueError("剧集编号模式无效")
        normalized_numbering_mode = normalize_numbering_mode(raw_numbering_mode)
    if normalized_type and normalized_type not in {"movie", "tv"}:
        raise ValueError("媒体类型必须是 movie 或 tv")
    for value, minimum, maximum, label in (
        (season_override, 0, 99, "季数"),
        (episode_override, 1, 999, "集数"),
    ):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{label}必须是整数")
        if not minimum <= value <= maximum:
            raise ValueError(f"{label}超出允许范围")
    if normalized_type == "movie" and (
        season_override is not None or episode_override is not None
    ):
        raise ValueError("电影任务不能指定季数或集数")
    if normalized_type == "movie":
        normalized_numbering_mode = "auto"
    if preview_digest and (not preview_digest.startswith("preview:") or not rules_snapshot):
        raise ValueError("季集纠偏缺少有效预览，请重新确认")
    assignments = [
        "status='waiting_stable'",
        "stable_since=''",
        "recognition_summary=''",
        "title=''",
        "year=''",
        "operation_token=?",
        "confirmation_actor=''",
        "error=''",
        "warning=''",
        "completed_at=NULL",
        "version=version+1",
        "updated_at=?",
    ]
    params: list[object] = ["", db.now()]
    # 无新计划时保留源快照，由执行器区分已选作品和允许重新扫描的任务。
    if preview_digest:
        assignments.extend(["snapshot_digest=?", "rules_snapshot=?"])
        params.extend([preview_digest, rules_snapshot])
    if tmdb_id is not None:
        assignments.append("tmdb_id=?")
        params.append((tmdb_id or "").strip())
    if normalized_type is not None:
        assignments.append("media_type=?")
        params.append(normalized_type)
        if normalized_type == "movie":
            assignments.extend(["season_override=NULL", "episode_override=NULL"])
    if season_override is not None:
        assignments.append("season_override=?")
        params.append(season_override)
    if episode_override is not None:
        assignments.append("episode_override=?")
        params.append(episode_override)
    if normalized_numbering_mode is not None:
        assignments.append("numbering_mode=?")
        params.append(normalized_numbering_mode)
    safe_owner = _local_media_owner(owner)
    params.extend([task_id, safe_owner])
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if expected_snapshot is not None and local_media_task_snapshot(conn, task_id, owner=safe_owner) != expected_snapshot:
            raise LocalMediaTaskChanged("任务、来源或归档配置已变化，请重新预检")
        if cancelled is not None and cancelled():
            raise LocalMediaTaskCancelled("本地任务重试已取消")
        current = conn.execute(
            "SELECT source_id,content_path,status,error,warning,version,operation_token,rules_snapshot,snapshot_digest "
            "FROM local_media_tasks WHERE id=? AND owner=?",
            (task_id, safe_owner),
        ).fetchone()
        if current is None or str(current["status"] or "") not in {
            "failed",
            "requires_manual",
        }:
            return False
        if (
            expected_version is not None and int(current["version"]) != expected_version
        ) or (safe_status is not None and current["status"] != safe_status):
            return False
        if archived_qb_hash(current["rules_snapshot"]):
            raise ValueError("原 qB 种子绑定已退役，请从新的本地整理任务继续")
        review_error = db.local_media_write_review_error(current["error"], current["warning"])
        if review_error and not confirm_interrupted_write:
            return False
        # 失败任务已退出活动范围，重新入队需要与手动扫描使用同一事务内的路径准入。
        try:
            active = _active_local_media_task_for_path(
                conn, source_id=current["source_id"], owner=safe_owner,
                content_path=_canonical_local_media_content_path(current["content_path"]),
            )
        except ValueError as exc:
            raise LocalMediaTaskChanged(str(exc)) from exc
        if active is not None and active["id"] != task_id:
            raise LocalMediaTaskChanged(f"该路径已有本地整理任务 #{active['id']}，请先处理该任务")
        if review_error:
            closeout = local_media_retry_requires_closeout(review_error, current["rules_snapshot"], has_steps=(
                conn.execute(
                    "SELECT 1 FROM local_media_operation_steps "
                    "WHERE task_id=? AND operation_token=? LIMIT 1",
                    (task_id, current["operation_token"]),
                ).fetchone() is not None
            ))
            if closeout:
                if (tmdb_id is not None or normalized_type is not None or season_override is not None
                        or episode_override is not None or normalized_numbering_mode is not None or preview_digest):
                    raise ValueError("核验写入后只能继续原整理任务的收尾，不能更改媒体识别或编号")
                queued = conn.execute(
                    "UPDATE local_media_tasks SET status='waiting_stable',error=?,"
                    "completed_at=NULL,version=version+1,updated_at=? WHERE id=? AND owner=?",
                    (review_error, db.now(), task_id, safe_owner),
                ).rowcount == 1
                if queued:
                    reconcile_local_media_downloads(conn, task_id=task_id)
                return queued
        if not preview_digest and (current["snapshot_digest"] or "").startswith("preview:") and (
            tmdb_id is not None or normalized_type is not None
        ):
            raise ValueError("更改原预览的媒体识别需要重新生成预览并确认")
        params[0] = renew_local_media_operation_token(current["operation_token"])
        cur = conn.execute(
            f"UPDATE local_media_tasks SET {', '.join(assignments)} "
            "WHERE id=? AND owner=? AND status IN ('failed','requires_manual')",
            params,
        )
        if cur.rowcount != 1:
            return False
        # 新 attempt 不得继承旧计划，否则刷新范围和可见性核验会读到过期路径。
        conn.execute(
            "DELETE FROM local_media_task_items WHERE task_id=?",
            (task_id,),
        )
        reconcile_local_media_downloads(conn, task_id=task_id)
        return True


def restart_restored_local_media_attempt(task: LocalMediaTask) -> LocalMediaTask | None:
    """由 writer 核验全部原文件及目标后开启新 attempt，保留旧步骤审计。"""
    from app.modules.local_media_models import renew_local_media_operation_token

    with db.get_conn() as conn:
        row = conn.execute(
            "UPDATE local_media_tasks SET status='recognizing',operation_token=?,error='',warning='',"
            "version=version+1,updated_at=? "
            "WHERE id=? AND owner=? AND version=? AND operation_token=? "
            "AND status IN ('waiting_stable','recognizing') RETURNING *",
            (
                renew_local_media_operation_token(task.operation_token), db.now(),
                task.id, task.owner, task.version, task.operation_token,
            ),
        ).fetchone()
        if row is None:
            return None
        conn.execute("DELETE FROM local_media_task_items WHERE task_id=?", (task.id,))
        return LocalMediaTask.from_row(row)


class LocalMediaTaskChanged(ValueError):
    """任务确认后持久业务事实发生变化。"""


class LocalMediaTaskCancelled(RuntimeError):
    """任务重试在原事务写入前取消。"""


def local_media_task_snapshot(conn, task_id: int, *, owner: str = "admin") -> dict:
    row = conn.execute("SELECT * FROM local_media_tasks WHERE id=? AND owner=?", (task_id, owner)).fetchone()
    if row is None:
        raise LookupError("本地媒体任务不存在")
    return {"task": dict(row), "source": local_media_source_snapshot(conn, row["source_id"], owner=owner),
            "items": [dict(item) for item in conn.execute(
                "SELECT * FROM local_media_task_items WHERE task_id=? AND owner=? ORDER BY id", (task_id, owner))],
            "steps": [dict(item) for item in conn.execute(
                "SELECT s.id,s.task_id,s.operation_token,s.step_index,s.action,s.source_path,s.target_path,"
                "s.status,s.error,s.started_at,s.finished_at "
                "FROM local_media_operation_steps s JOIN local_media_tasks t ON t.id=s.task_id "
                "WHERE s.task_id=? AND t.owner=? ORDER BY s.id", (task_id, owner))]}


def local_media_task_page(*, statuses: set[str], skipped: bool = False, source_id: int | None = None,
                          limit: int = 100, offset: int = 0, owner: str = "admin") -> tuple[list[dict], int]:
    """先按状态/文件事实过滤，再在同一读取快照计数和分页。"""
    sql = " FROM local_media_tasks t WHERE t.owner=?"
    params: list[object] = [_local_media_owner(owner)]
    if statuses:
        sql += " AND t.status IN (" + ",".join("?" for _ in statuses) + ")"
        params.extend(sorted(statuses))
    if source_id is not None:
        sql += " AND t.source_id=?"
        params.append(source_id)
    if skipped:
        sql += (" AND EXISTS (SELECT 1 FROM local_media_task_items i WHERE i.task_id=t.id"
                " AND i.owner=t.owner AND i.role='video' AND i.action='skip'"
                " AND (i.source_path='' OR i.source_path IS NOT i.target_path))"
                " AND t.warning NOT LIKE '%仅预览模式：未移动文件%'")
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        total = conn.execute("SELECT COUNT(*)" + sql, params).fetchone()[0]
        rows = conn.execute("SELECT t.*" + sql + " ORDER BY COALESCE(NULLIF(t.updated_at,''),t.created_at) DESC,t.id DESC LIMIT ? OFFSET ?",
                            [*params, limit, offset]).fetchall()
    return [dict(row) for row in rows], total


def reset_local_media_task_if_current(
    task_id: int,
    *,
    owner: str = "admin",
    expected_version: int,
    expected_status: str,
    confirm_interrupted_write: bool = False,
    season_override: int | None = None,
    episode_override: int | None = None,
    preview_digest: str = "",
    rules_snapshot: str = "",
) -> bool:
    """以强制版本条件委托统一重试事务，可选写入明确季集映射。"""
    return reset_local_media_task(
        task_id,
        owner=owner,
        expected_version=0 if expected_version is None else expected_version,
        expected_status=(expected_status or ""),
        confirm_interrupted_write=confirm_interrupted_write,
        season_override=season_override,
        episode_override=episode_override,
        preview_digest=preview_digest,
        rules_snapshot=rules_snapshot,
    )


def _recover_after_restart(conn, timestamp: str, *, writer_available: bool) -> None:
    """只在调用方持有 writer 锁时恢复任务；关联请求始终投影权威状态。"""
    if writer_available:
        in_progress = conn.execute(
            "SELECT id,error,warning FROM local_media_tasks "
            "WHERE status IN ('recognizing','planned','moving','verifying','refreshing','rolling_back')"
        ).fetchall()
        for task in in_progress:
            review_error = db.local_media_write_review_error(task["error"], task["warning"])
            if review_error:
                conn.execute(
                    "UPDATE local_media_tasks SET status='requires_manual',error=?,"
                    "completed_at=NULL,updated_at=? WHERE id=?",
                    (review_error, timestamp, task["id"]),
                )
        conn.execute(
            "UPDATE local_media_tasks SET status='failed',"
            "error=CASE WHEN COALESCE(error,'')='' THEN ? ELSE error END,"
            "completed_at=COALESCE(completed_at,?),updated_at=? "
            "WHERE status IN ('recognizing','planned')",
            (db._LOCAL_MEDIA_INTERRUPTED_PREWRITE_ERROR, timestamp, timestamp),
        )
        conn.execute(
            "UPDATE local_media_tasks SET status='requires_manual',"
            "error=CASE WHEN COALESCE(error,'')='' THEN ? "
            "ELSE ? || '；原错误：' || substr(error,1,350) END,"
            "completed_at=NULL,updated_at=? "
            "WHERE status IN ('moving','verifying','refreshing','rolling_back')",
            (
                f"{db.LOCAL_MEDIA_INTERRUPTED_WRITE_ERROR_PREFIX}，文件及 qB 状态需人工核验",
                db.LOCAL_MEDIA_INTERRUPTED_WRITE_ERROR_PREFIX,
                timestamp,
            ),
        )
        conn.execute(
            "UPDATE local_media_operation_steps SET status='failed',"
            "error=CASE WHEN COALESCE(error,'')='' THEN "
            "'进程中断，步骤结果需要人工核验' ELSE error END,"
            "finished_at=COALESCE(finished_at,?) WHERE status='running'",
            (timestamp,),
        )
    reconcile_local_media_downloads(conn)
