"""本地持久任务的查询、预览、确认重试及完成事实；Web/脚本共用原业务服务。"""
from __future__ import annotations

import secrets
import json
from pathlib import Path

from app import database as db
from app.modules.local_media_models import LOCAL_BUSY_TASK_STATUSES, LOCAL_TASK_STATUSES
from app.modules.local_media_outcomes import local_media_task_outcome, local_media_video_summary
from app.modules import local_media_scan_runs
from app.modules.local_media_service import (
    LocalMediaServiceError,
    get_local_media_service,
    local_media_probe_evidence,
    public_local_media_preview,
    public_local_media_rules_snapshot,
)
from app.modules.web_secret import signed_context_fingerprint
from app.repositories import local_media as repository
from app.sensitive_data import is_sensitive_key, redact_sensitive_text

_POSITION_FIELDS = {"season": "season_override", "episode": "episode_override"}
RETRYABLE = frozenset({"failed", "requires_manual"})
SCOPES = frozenset({"all", "attention", "active", "history", "skipped", "latest_scan", *LOCAL_TASK_STATUSES})
_RETRY_PREVIEW_MARKER = "probe:"
_RETRY_PREVIEW_KEY = "local_media.retry_preview."
_RETRY_PREVIEW_TTL = "-1 hour"


def _redacted(value):
    if isinstance(value, dict):
        return {key: "[REDACTED]" if is_sensitive_key(key) and item else _redacted(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redacted(item) for item in value]
    return redact_sensitive_text(value) if isinstance(value, str) else value


def _task_id(task_id: int) -> int:
    if type(task_id) is not int or not 1 <= task_id <= 2**63 - 1:
        raise ValueError("task_id必须是持久任务的真实正整数ID")
    return task_id


def _snapshot(task_id: int) -> dict:
    _task_id(task_id)
    with db.get_conn() as conn:
        conn.execute("BEGIN")
        return repository.local_media_task_snapshot(conn, task_id)


def _outcome(task: dict, items: list) -> dict:
    outcome = local_media_task_outcome(task, items)
    names = list(dict.fromkeys(Path(str(item["source_path"]).replace("\\", "/")).name
                              for item in items if item["role"] == "video"))
    return {**outcome, "file_names": names, "file_names_truncated": False}


def _task_fact(task: dict, items: list) -> dict:
    return {**task, "rules_snapshot": public_local_media_rules_snapshot(task["rules_snapshot"]),
            **_outcome(task, items), "task_id": task["id"],
            "reason_code": _status_reason(task["status"]),
            "can_inspect": task["status"] == "requires_manual", "can_retry": task["status"] in RETRYABLE,
            "can_refresh_library": task["status"] == "completed", "can_verify_library": task["status"] == "completed"}


def _status_reason(status: str) -> str:
    return {"requires_manual": "manual_match_required", "failed": "processing_failed", "waiting_stable": "waiting_to_run",
            "recognizing": "recognizing", "planned": "plan_ready", "moving": "moving_files", "verifying": "verifying_files",
            "refreshing": "refreshing_library", "rolling_back": "rolling_back", "completed": "processing_completed"}.get(status, "unknown")


def _statuses(scope: str) -> set[str]:
    return {"attention": set(RETRYABLE), "active": set(LOCAL_BUSY_TASK_STATUSES),
            "history": {"completed", "failed"}, "skipped": {"completed"}}.get(
                scope, {scope} if scope in LOCAL_TASK_STATUSES else set())


def local_tasks(scope: str = "all", *, source_id: int | None = None, scan_ref: str = "", limit: int = 100, offset: int = 0) -> dict:
    if scope not in SCOPES or type(limit) is not int or not 1 <= limit <= 500 or type(offset) is not int or offset < 0:
        raise ValueError("scope无效，或分页参数无效（limit为1–500，offset为非负整数）")
    if source_id is not None:
        _task_id(source_id)
    if not isinstance(scan_ref, str):
        raise ValueError("scan_ref必须是原扫描回执LM编号")
    scan = None
    scan_data: dict = {}
    snapshots: dict[int, dict] = {}
    if scan_ref or scope == "latest_scan":
        try:
            scan = local_media_scan_runs.resolve_local_media_scan(scan_ref)
        except LookupError as exc:
            return {"items": [], "total": 0, "returned": 0, "offset": offset, "limit": limit,
                    "has_more": False, "next_offset": None, "scope": scope, "status": "not_recorded",
                    "scan_ref": scan_ref, "scan_recorded": False, "error": str(exc)}
        membership = list(dict.fromkeys(scan["task_ids"]))
        snapshots = {item["task_id"]: item for item in scan["summary"].get("task_outcomes", [])
                     if isinstance(item, dict) and type(item.get("task_id")) is int}
        with db.get_conn() as conn:
            rows = conn.execute("SELECT * FROM local_media_tasks WHERE owner='admin' AND id IN (SELECT value FROM json_each(?))",
                                (json.dumps(membership),)).fetchall()
        found = {row["id"]: dict(row) for row in rows}
        selected = []
        for identifier in membership:
            task = found.get(identifier)
            if task is None or (source_id is not None and task["source_id"] != source_id):
                continue
            old = snapshots.get(identifier, {})
            status = old.get("status", task["status"])
            if _statuses(scope) and status not in _statuses(scope):
                continue
            if scope == "skipped" and not (old or _outcome(task, repository.list_local_media_task_items(identifier))).get("skipped_video_count"):
                continue
            selected.append(task)
        total, tasks = len(selected), selected[offset:offset + limit]
        missing = len(membership) - len(found)
        scan_data = {**local_media_scan_runs.local_media_scan_summary(scan["summary"]),
                     "scan_ref": scan["scan_ref"], "scan_recorded": True, "scan_task_count": len(membership),
                     "missing_task_count": missing, "missing_tasks_excluded": bool(missing),
                     "scan_started_at": scan["started_at"], "scan_finished_at": scan["finished_at"],
                     "scan_reported_at": scan["summary"].get("reported_at", "")}
    else:
        tasks, total = repository.local_media_task_page(statuses=_statuses(scope), skipped=scope == "skipped",
                                                       source_id=source_id, limit=limit, offset=offset)
    items = []
    for task in tasks:
        item = _task_fact(task, repository.list_local_media_task_items(task["id"]))
        if scan:
            old = snapshots.get(task["id"])
            item["outcome_basis"] = "scan_snapshot" if old else "current_task_state"
            if old:
                item.update({"already_in_place_video_count": 0, **old, "task_id": task["id"],
                             "current_status": task["status"], "scan_outcome": old})
                item["reason_code"] = _status_reason(item["status"])
        items.append(item)
    return _redacted({"items": items, "total": total, "returned": len(items), "scope": scope,
                      "offset": offset, "limit": limit, "has_more": offset + len(items) < total,
                      "next_offset": offset + len(items) if offset + len(items) < total else None,
                      "status": "attention" if any(item["status"] in RETRYABLE for item in items)
                          or scan_data.get("missing_task_count") or scan_data.get("failed_sources") else "completed", **scan_data})


def local_task(task_id: int, *, inspect: bool = False) -> dict:
    snapshot = _snapshot(task_id)
    task = snapshot["task"]
    result = {"task": _task_fact(task, snapshot["items"]), "items": snapshot["items"], "steps": snapshot["steps"]}
    if inspect:
        service = get_local_media_service()
        inspection = service.inspect_task("admin", task_id)
        try:
            result["inspection"] = {key: value for key, value in inspection.items() if key != "inspection_id"}
        finally:
            service.inspections.discard("admin", inspection["inspection_id"])
    return _redacted(result)


def _preview(task: dict, changes: dict, *, require_source_digest: bool = False,
             replay_probe_evidence: dict | None = None) -> dict:
    service = get_local_media_service()
    inspection = (service.inspect_task("admin", task["id"], include_failed=True) if task["qb_hash"]
                  else service.inspect_source("admin", task["source_id"], task["content_path"]))
    try:
        digest = str(task["snapshot_digest"] or "")
        digest = digest.split(":")[1] if digest.startswith("preview:") else digest
        if require_source_digest and (not digest or inspection["digest"] != digest):
            raise LocalMediaServiceError("源文件范围已变化，请重新检查并确认整理预览")
        media_type = changes.get("media_type", task["media_type"])
        position = {} if str(media_type).strip().lower() == "movie" else task
        return service.preview("admin", inspection["inspection_id"],
            tmdb_id=changes.get("tmdb_id", task["tmdb_id"]), media_type=media_type,
            rules_snapshot=task["rules_snapshot"], automatic=False,
            season_override=changes.get("season", position.get("season_override")),
            episode_override=changes.get("episode", position.get("episode_override")),
            numbering_mode=changes.get("numbering_mode", task["numbering_mode"]),
            replay_probe_evidence=replay_probe_evidence)
    finally:
        service.inspections.discard("admin", inspection["inspection_id"])


def preview_local_task(task_id: int, **changes) -> dict:
    task = _snapshot(task_id)["task"]
    if task["status"] != "requires_manual":
        raise LocalMediaServiceError("仅待确认任务可以进入人工复核预览")
    result = _preview(task, changes)
    return _redacted({"task_id": task_id, **public_local_media_preview(result)})


def _retry_card_details(task: dict, changes: dict, preview: dict | None, *, closeout: bool, preview_only: bool,
                        interrupted: bool) -> dict:
    if closeout:
        return {"effects": ["重新排队原任务，按已保存的文件步骤核验并继续收尾"]}
    effects = [
        "重新排队原任务，来源处于仅预览模式。" if preview_only else "重新排队原任务，由本地整理调度器执行。"
    ]
    if interrupted:
        effects.append("请先核验文件及 qB 状态，本次确认不会回放旧文件步骤。")
    if preview is None:
        effects.append("沿用已保存的识别与编号设置，重新检查来源文件。")
        return {"effects": effects}

    matches = preview.get("matches") or []
    identities = {(match.get("tmdb_id"), match.get("media_type")) for match in matches}
    tmdb_id, media_type = next(iter(identities)) if len(identities) == 1 else (None, None)
    normalized = {
        "tmdb_id": tmdb_id or str(changes.get("tmdb_id", "")).strip(),
        "media_type": media_type or str(changes.get("media_type", "")).strip(),
        "numbering_mode": preview["numbering_mode"],
        **preview["position_overrides"],
    }
    differences = []
    for key, label in (("tmdb_id", "TMDB"), ("media_type", "媒体类型"), ("season", "季"),
                       ("episode", "集"), ("numbering_mode", "编号模式")):
        if key not in changes:
            continue
        old = task.get(_POSITION_FIELDS.get(key, key))
        new = normalized[key]
        old_display = "自动识别" if old in (None, "") else old
        new_display = "自动识别" if new in (None, "") else new
        differences.append(f"{label} {old_display} → {new_display}" if old != new else f"{label} {new_display}")
    if differences:
        effects.append("、".join(differences))
    effects.append("执行前重新核对这份文件预览。")

    plans = preview["plans"]
    action_labels = {"move": "归档", "replace": "替换", "skip": "保留"}
    resources = [
        {"title": f"{item['source_path']} → {item['target_path']}",
         "site_name": action_labels.get(item["action"], item["action"])}
        for item in plans[:5]
    ]
    if len(plans) > len(resources):
        effects.append(f"共 {len(plans)} 项文件计划，已列出前 {len(resources)} 项。")
    return {"effects": effects, "resources": resources}


def _prepare_local_task_retry(task_id: int, *, confirm_interrupted_write: bool,
                              replay_probe_evidence: dict | None = None, **changes) -> dict:
    if set(changes) - {"tmdb_id", "media_type", "numbering_mode", *_POSITION_FIELDS}:
        raise ValueError("本地任务重试参数无效")
    changes = {key: value for key, value in changes.items() if key not in _POSITION_FIELDS or value is not None}
    snapshot = _snapshot(task_id)
    task = snapshot["task"]
    if task["status"] not in RETRYABLE:
        raise LocalMediaServiceError("只有失败或待人工确认的任务可以重试")
    review_error = db.local_media_write_review_error(task["error"], task["warning"])
    interrupted = bool(review_error)
    if type(confirm_interrupted_write) is not bool or (interrupted and not confirm_interrupted_write):
        raise LocalMediaServiceError("任务的本地写入结果需要核验，请检查文件及qB状态，再显式confirm_interrupted_write=True")
    closeout = repository.local_media_retry_requires_closeout(
        review_error, task["rules_snapshot"],
        has_steps=any(step["operation_token"] == task["operation_token"] for step in snapshot["steps"]),
    )
    if closeout and changes:
        raise LocalMediaServiceError("核验写入后只能继续原整理任务的收尾，不能更改媒体识别或编号")
    for key, low, high in (("season", 0, 99), ("episode", 1, 999)):
        value = changes.get(key)
        if value is not None and (type(value) is not int or not low <= value <= high):
            raise ValueError(f"{key}必须为{low}–{high}的整数")
    for key in ("tmdb_id", "media_type", "numbering_mode"):
        if key in changes and not isinstance(changes[key], str):
            raise ValueError(f"{key}必须为字符串")
    fields = {_POSITION_FIELDS.get(key, key): value
              for key, value in changes.items()}
    raw = None
    if changes or (task["confirmation_actor"] and not interrupted):
        raw = _preview(task, changes, require_source_digest=bool(task["snapshot_digest"]),
                       replay_probe_evidence=replay_probe_evidence)
        if raw.get("status") != "planned" or raw.get("pending_confirmations"):
            raise LocalMediaServiceError("重试计划仍需人工选择，请重新检查任务")
        fields.update(preview_digest=raw["preview_digest"], rules_snapshot=raw["rules_snapshot"])
    fingerprint = signed_context_fingerprint({"snapshot": snapshot, "fields": fields,
        "confirm_interrupted_write": confirm_interrupted_write}, domain="local-task-retry")
    preview_only = (snapshot["source"]["source"] or {}).get("mode") == "preview_only"
    return {"fingerprint": fingerprint, "snapshot": snapshot, "fields": fields,
            "preview": {"ok": True, "status": "confirmation_required", "summary": f"确认后重新排队本地任务 {task_id}",
                "data": _redacted({"task_id": task_id, "version": task["version"], "current_status": task["status"],
                    "error": task["error"], "interrupted_write": interrupted, "changes": changes,
                    **_retry_card_details(task, changes, raw, closeout=closeout, preview_only=preview_only,
                                          interrupted=interrupted)})}}


def prepare_local_task_retry(task_id: int, *, confirm_interrupted_write: bool = False, **changes) -> dict:
    prepared = _prepare_local_task_retry(task_id, confirm_interrupted_write=confirm_interrupted_write, **changes)
    evidence = local_media_probe_evidence(prepared["fields"].get("rules_snapshot", ""))
    if evidence is not None:
        fingerprint = prepared["fingerprint"]
        # 确认票只携带已签名的指纹；媒体探测证据跨进程保存在 SQLite，保留时间覆盖确认票的有效期。
        with db.get_conn() as conn:
            conn.execute("DELETE FROM settings_kv WHERE key GLOB ? AND updated_at<datetime('now','localtime',?)",
                         (_RETRY_PREVIEW_KEY + "*", _RETRY_PREVIEW_TTL))
            db.kv_set_conn(conn, _RETRY_PREVIEW_KEY + fingerprint, json.dumps(evidence, ensure_ascii=False, separators=(",", ":")))
        prepared["fingerprint"] = _RETRY_PREVIEW_MARKER + fingerprint
    return prepared


def retry_local_task(task_id: int, *, expected_fingerprint: str, cancelled=None, confirm_interrupted_write: bool = False, **changes) -> dict:
    fingerprint = expected_fingerprint.removeprefix(_RETRY_PREVIEW_MARKER)
    replay_probe_evidence = None
    try:
        if fingerprint != expected_fingerprint:
            with db.get_conn() as conn:
                parameters = (_RETRY_PREVIEW_KEY + fingerprint, _RETRY_PREVIEW_TTL)
                row = conn.execute("SELECT value FROM settings_kv WHERE key=? AND updated_at>=datetime('now','localtime',?)",
                                   parameters).fetchone()
                if row is None:
                    conn.execute("DELETE FROM settings_kv WHERE key=? AND updated_at<datetime('now','localtime',?)", parameters)
            if row is None:
                raise LocalMediaServiceError("重试预览已过期，请重新预检")
            replay_probe_evidence = json.loads(row["value"])
            if not isinstance(replay_probe_evidence, dict):
                raise LocalMediaServiceError("重试预览的探测证据无效，请重新预检")
        prepared = _prepare_local_task_retry(task_id, confirm_interrupted_write=confirm_interrupted_write,
                                             replay_probe_evidence=replay_probe_evidence, **changes)
    except (ValueError, LookupError, LocalMediaServiceError) as exc:
        raise repository.LocalMediaTaskChanged(str(exc)) from exc
    if not secrets.compare_digest(prepared["fingerprint"], fingerprint):
        raise repository.LocalMediaTaskChanged("任务、来源或整理预览已变化，请重新预检")
    task = prepared["snapshot"]["task"]
    try:
        changed = repository.reset_local_media_task(task_id, expected_version=task["version"], expected_status=task["status"],
            expected_snapshot=prepared["snapshot"], cancelled=cancelled, confirm_interrupted_write=confirm_interrupted_write, **prepared["fields"])
    except repository.LocalMediaTaskCancelled:
        return {"ok": False, "status": "cancelled", "summary": "本地任务重试已取消", "data": {"task_id": task_id}}
    if not changed:
        raise repository.LocalMediaTaskChanged("任务状态已变化，请重新预检")
    from app.modules.local_media_scheduler import get_local_media_scheduler
    get_local_media_scheduler().reload()
    return {"ok": True, "status": "accepted", "summary": f"本地任务 {task_id} 已重新排队",
            "data": {"operation": "retry", "task_id": task_id, "affected": 1, "runtime_refreshed": True,
                     "version": task["version"] + 1, "remapped": bool(set(prepared["fields"]) - {"preview_digest", "rules_snapshot"})}}


def local_task_completion(task_id: int) -> dict:
    try:
        detail = local_task(task_id)
    except LookupError:
        return {"ok": False, "status": "unknown", "summary": "本地任务已不存在，无法确认结果", "data": {}}
    task = detail["task"]
    state = task["status"]
    status = "running" if state in LOCAL_BUSY_TASK_STATUSES else "manual_review" if state == "requires_manual" else state
    ok = status in {"running", "completed"}
    summary = f"本地任务 {task_id} 状态 {status}"
    if status == "completed":
        if task["file_outcome"] == "preview_only":
            summary = f"本地任务 {task_id} 预览已完成，未移动文件，归档 0 个视频"
        else:
            ok = (
                task["file_outcome"] in {"archived", "already_in_place", "conflict_skipped", "partial"}
                and task["unknown_video_count"] == 0
            )
            summary = f"本地任务 {task_id} 已结束，{local_media_video_summary(task)}"
    return {"ok": ok, "status": status, "summary": summary,
            "data": {"task": {**task, "items": detail["items"], "steps": detail["steps"], "source_status": state, "status": status}},
            "error": task["error"] if status in {"failed", "manual_review"} else "视频归档结果尚无法核验" if not ok else ""}


def diagnose_local_tasks() -> dict:
    from app.modules.local_media_scheduler import peek_local_media_scheduler_status
    aggregate = repository.get_local_media_diagnostic_summary(owner="admin")
    runtime = peek_local_media_scheduler_status()
    sources, tasks = aggregate["sources"], aggregate["tasks"]
    categories = {"requires_manual": tasks["requires_manual"], "failed": tasks["failed"],
                  "enabled_sources_without_targets": sources["enabled_without_targets"],
                  "scheduler_not_running": int(bool(sources["enabled"] and not runtime["running"]))}
    attention = sum(categories.values())
    status = ("not_configured" if not sources["total"] else "attention" if attention else "inactive" if not sources["enabled"]
              else "active" if tasks["waiting_stable"] or tasks["active"] else "idle")
    return {"ok": True, "status": status, "summary": "本地来源/任务与调度器状态已读取",
            "data": {"probe_mode": "local", "network_accessed": False, **aggregate, "scheduler": runtime,
                     "attention": {"total": attention, "categories": categories}}}
