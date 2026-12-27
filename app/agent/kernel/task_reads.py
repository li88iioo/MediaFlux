"""按原任务声明推进有界只读检查。每次调用只处理显式选中的项目，不保存后续授权。"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from app.agent.errors import ToolPipelineError
from app.defaults import MAX_CLOUD_LIST_DIRECTORIES
from app.modules.media_identity import normalize_tmdb_id
from app.sdk import METHOD_EFFECTS

from .task_evidence import query_key
from .task_state import can_store_task_read, identity, pending_reads, proposal, task_projection
from .task_workflow import material_availability

if TYPE_CHECKING:
    from .sandbox import _SDKRequests


def _eligible(acceptance: dict) -> bool:
    method = acceptance.get("method")
    if not isinstance(method, str) or METHOD_EFFECTS.get(method) != "read":
        return False
    args = acceptance["arguments"]
    if acceptance["kind"] == "file_manifest":
        if method == "cloud.info":
            return (isinstance(args["file_id"], str) and bool(args["file_id"].strip())
                    and args["file_id"] == acceptance["files"][0]["file_id"]
                    and type(args["include_path"]) is bool)
        return (method == "cloud.list" and isinstance(args["parent_id"], str) and bool(args["parent_id"].strip())
                and args["recursive"] is False and type(args["offset"]) is int and args["offset"] == 0
                and args["limit"] is None and args["query"] == "" and args["kinds"] in (None, [])
                and type(args["max_items"]) is int and 1 <= args["max_items"] <= 100_000
                and type(args["max_dirs"]) is int and 1 <= args["max_dirs"] <= MAX_CLOUD_LIST_DIRECTORIES
                and type(args.get("allow_account_snapshot", False)) is bool
                and type(args["max_depth"]) is int and 0 <= args["max_depth"] <= 64)
    if acceptance["kind"] != "scoped_read" or not acceptance["expected"]:
        return False
    if method == "media.episodes":
        return (type(args["season"]) is int and 0 <= args["season"] <= 100
                and _tmdb_id(args["tmdb_id"]))
    return (method == "media.detail" and args["provider"] == "tmdb"
            and args["media_type"] in ("tv", "movie") and _tmdb_id(args["external_id"]))


def _tmdb_id(value: object) -> bool:
    try:
        return isinstance(value, str) and normalize_tmdb_id(value) == value
    except ValueError:
        return False


def _selection(task: dict, obligation_ids: list[str], max_reads: int) -> dict[str, dict]:
    if (type(max_reads) is not int or not 1 <= max_reads <= 16
            or type(obligation_ids) is not list or not 1 <= len(obligation_ids) <= 16
            or any(type(oid) is not str for oid in obligation_ids) or len(set(obligation_ids)) != len(obligation_ids)):
        raise ToolPipelineError("请传 1–16 个不重复的检查项 ID，max_reads 为 1–16 的整数", code="invalid_arguments")
    selected = {o["id"]: o["acceptance"] for o in task["obligations"] if o["id"] in obligation_ids}
    if len(selected) != len(obligation_ids) or not all(map(_eligible, selected.values())):
        raise ToolPipelineError("只支持本任务已声明的 TMDB 详情、季表和单文件或非递归目录清单",
                                code="invalid_arguments")
    return selected


def _current_ids(task: dict, selected: dict[str, dict]) -> list[str]:
    workflow = task.get("workflow") or {}
    stage = next((s for s in workflow.get("stages", []) if s["id"] == workflow["current_stage"]), None)
    return [o["id"] for o in task["obligations"]
            if o["state"] == "pending" and o["id"] in selected
            and (not stage or o["id"] in stage["obligation_ids"])]


async def advance_reads(rpc: _SDKRequests, obligation_ids: list[str], *, max_reads: int = 8) -> dict | None:
    """仅在独占的 SDK 控制请求内调用。最多 16 项，每一步必须关联新证据或发起新查询。"""
    await rpc.flush_task_observations()
    expected = identity(rpc.context.current_task)
    await rpc.refresh_task_context()
    task = rpc.context.current_task
    if identity(task) != expected:
        raise ToolPipelineError("当前任务已变化，请重新核对检查项", code="task_conflict")
    if not task or task["status"] == "cancelled" or rpc.context.task_control is None:
        raise ToolPipelineError("当前没有可推进的任务", code="task_unavailable")
    selected = _selection(task, obligation_ids, max_reads)
    seen: set[str] = set()
    linked: dict[str, str] = {}
    stages: list[str] = []
    read_error = ""

    async def finish(task: dict, reason: str) -> dict:
        availability = None
        if (task.get("workflow") or {}).get("materials"):
            availability = await material_availability(task, rpc.effects.reference_store,
                owner=rpc.context.owner, session_id=rpc.context.session_id)
        snapshots = {f["evidence_id"]: f["snapshot"] for f in task["verified_facts"] if f.get("snapshot")}
        now = time.time()
        handles = {oid: snapshots[eid]["handle"] for oid, eid in linked.items()
                   if eid in snapshots and snapshots[eid]["expires_at"] > now}
        summary = f"已执行 {len(seen)} 次只读查询，关联 {len(linked)} 项证据。"
        if reason == "capacity":
            summary += "任务证据空间不足。请保留已核验结果，将剩余项拆分处理。"
        return {"ok": True, "status": "success" if reason == "complete" else "partial",
                "summary": summary,
                "data": {"task": task_projection(task, material_availability=availability),
                         "stop_reason": reason, "read_count": len(seen), "linked_ids": list(linked),
                         "result_handles": handles, "completed_stages": stages, "read_error": read_error}}

    while True:
        ctx = rpc.context
        ctx.cancellation.raise_if_cancelled()
        state = await rpc.effects.state_store.load(owner=ctx.owner, session_id=ctx.session_id)
        if identity(state.metadata.get("task")) != identity(task) or not await rpc.effects.state_store.is_current(ctx.lease):
            raise ToolPipelineError("任务已变化，请重新读取当前任务", code="task_conflict")
        if state.pending_effect_plan_id:
            return await finish(task, "confirmation_pending")
        if task["status"] == "complete":
            return await finish(task, "complete")
        if task["status"] != "partial" or task["blockers"]:
            return await finish(task, "blocked")
        active = _current_ids(task, selected)
        if not active:
            return await finish(task, "scope_end")
        ready, groups = pending_reads(task)
        links = {oid: ready[oid] for oid in active if oid in ready}
        if links:
            # 使用产生 links 的同一版本，不能跨阶段关联、清空阻塞或接受旧证据。
            patch = proposal({"operation": "checkpoint", "evidence_ids": [], "blockers": [],
                              "read_evidence": links}, ctx)
            previous = (task.get("workflow") or {}).get("current_stage")
            await rpc.apply_task_patch(patch)
            rpc.sync_deadline()
            task = rpc.context.current_task
            if not task or identity(task) == patch.expected:
                raise ToolPipelineError("任务检查点未推进", code="task_conflict")
            linked.update(links)
            if previous and (task["status"] == "complete" or task["workflow"]["current_stage"] != previous):
                stages.append(previous)
            continue
        targets = [(group["state"], oid) for group in groups for oid in group["obligation_ids"] if oid in active]
        if not targets or any(status != "unread" for status, _ in targets):
            return await finish(task, "unmet")
        if len(seen) >= max_reads:
            return await finish(task, "read_limit")
        if not can_store_task_read(task):
            return await finish(task, "capacity")
        acceptance = selected[targets[0][1]]
        method, arguments = acceptance["method"], acceptance["arguments"]
        key = query_key(method, arguments)
        if key in seen:
            return await finish(task, "unmet")
        seen.add(key)
        receipt = await rpc.dispatch_task_read(method, arguments)
        if rpc.stopping:
            return None  # 配额等待只签名被拒的那一次读取，父控制请求不参与重放。
        await rpc.flush_task_observations()
        current = rpc.context.current_task
        if not current or any(task.get(k) != current.get(k) for k in ("task_id", "epoch", "material_generation")):
            raise ToolPipelineError("读取期间任务已变化", code="task_conflict")
        task = current
        if not receipt or not receipt["ok"]:
            read_error = str((receipt or {}).get("status", "read_failed"))
            return await finish(task, "read_failed")
