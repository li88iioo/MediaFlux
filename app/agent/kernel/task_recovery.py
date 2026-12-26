"""Authenticated, bounded recovery of the original persisted task budget.

This is a host port, deliberately absent from the model SDK.  A grant extends
limits; it never clears spent counters, evidence, confirmations or execution.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Literal

from app.agent.errors import ToolPipelineError

from .continuation_budget import active_remaining, exhausted, reserve_budget_values
from .session_guard import publication_execution_active
from .task_state import identity, task_projection

MAX_GRANTS = 2
TASK_ID_MAX_LENGTH = 64
REQUEST_ID_MAX_LENGTH = 128
KINDS = ("model", "tool", "token", "active")
_RECOVERY_MESSAGES = {
    "checkpoint_write_unavailable": "已显示最后保存的任务进度和预算。暂时无法更新检查点，请稍后刷新再继续。",
    "task_resume_in_progress": "当前会话仍在执行，请等待这一轮结束后再继续任务。",
    "budget_unavailable": "原任务缺少可恢复的预算记录，请核对任务历史。",
    "runtime_unavailable": "当前任务恢复运行时不可用。",
}
TaskConfirmationStatus = Literal["none", "pending", "unavailable"]


@dataclass(frozen=True, slots=True)
class TaskResumeRequest:
    task_id: str
    epoch: int
    revision: int
    grant: bool
    request_id: str
    channel: str

    def __post_init__(self):
        if (not isinstance(self.task_id, str) or not 1 <= len(self.task_id) <= TASK_ID_MAX_LENGTH
                or any(type(n) is not int or n < 1 for n in (self.epoch, self.revision))
                or type(self.grant) is not bool or not isinstance(self.request_id, str)
                or not 1 <= len(self.request_id) <= REQUEST_ID_MAX_LENGTH or self.channel not in {"web", "telegram", "api"}):
            raise ValueError("invalid authenticated task recovery request")

    @property
    def expected(self):
        return {"task_id": self.task_id, "epoch": self.epoch, "revision": self.revision}


def _base(record: dict) -> dict:
    return dict(record.get("original_limits") or {
        kind + "_limit": record["budget"].get(kind + "_limit") for kind in KINDS})


def _effective_base(record: dict, defaults: dict) -> dict:
    base = _base(record)
    return {key: min(values) if values else None for kind in KINDS
            for key in (kind + "_limit",)
            for values in ([v for v in (base.get(key), defaults.get(key)) if v is not None],)}


def budget_limits(record: dict, defaults: dict) -> dict:
    """Host changes cannot silently increase an already tightened limit."""
    factor = 1 + len(record.get("budget_grants", []))
    result = {}
    for key, base in _effective_base(record, defaults).items():
        values = [v for v in (record["budget"].get(key), None if base is None else base * factor) if v is not None]
        result[key] = min(values) if values else None
    return result


def recovery_view(state: Any, now: float, defaults: dict | None = None, *,
                  confirmation: TaskConfirmationStatus | None = None, own_turn_id: str = "",
                  runtime_available: bool = True) -> dict:
    task = state.metadata.get("task")
    record = state.metadata.get("read_wait") or {}
    active = bool(task and task["status"] in {"partial", "blocked"})
    bound = bool(task and record.get("task_id") == task["task_id"] and isinstance(record.get("budget"), dict))
    checkpoint_pending = active and bound and state.budget_recovery_pending
    publication = state.metadata.get("active_publication") or {}
    running = (active and bound and publication.get("status") == "running"
               and publication.get("turn_id") != own_turn_id
               and publication_execution_active(state, include_continuation=True))
    budget = deepcopy(record.get("budget") or {}) if bound else {}
    if bound and defaults is not None:
        budget.update(budget_limits(record, defaults))
    spent = {kind: budget.get(kind + "_spent", 0) for kind in KINDS}
    if budget.get("active_since") is not None:
        spent["active"] += max(0, now - budget["active_since"])
    spent["tool"] -= budget.get("discovery_spent", 0)
    limits = {kind: budget.get(kind + "_limit") for kind in KINDS}
    remaining = {kind: None if limits[kind] is None else max(0, limits[kind] - spent[kind]) for kind in KINDS}
    if bound:
        remaining["active"] = active_remaining(budget, now)
    used_grants = len(record.get("budget_grants", []))
    block = budget.get("model_reservation_block") or {}
    next_model_tokens = block["tokens"] if active and block.get("checkpoint") == identity(task) else 0
    reservation_blocked = remaining["token"] is not None and next_model_tokens > remaining["token"]
    out = bound and (exhausted(budget, now) or reservation_blocked)
    if confirmation is None:
        # 事务内以会话指针为最后一道门槛；只有宿主可在持锁准入中撤下无效票据。
        confirmation = "pending" if state.pending_effect_plan_id else "none"
    increment = {kind: _effective_base(record, defaults or {}).get(kind + "_limit") for kind in KINDS} if bound else {}
    remaining_grants = max(0, MAX_GRANTS - used_grants) if bound else 0
    can_advance = bound and all(limit is None or
        limit + (increment[kind] or 0) > spent[kind] for kind, limit in limits.items())
    token_limit = limits["token"]
    if reservation_blocked and token_limit is not None:
        can_advance = can_advance and token_limit + (increment["token"] or 0) >= spent["token"] + next_model_tokens
    public_task = task_projection(task)
    reason = ("confirmation_" + confirmation if confirmation != "none" else "no_active_task" if not active
              else "runtime_unavailable" if not runtime_available else "budget_unavailable" if not bound
              else "checkpoint_write_unavailable" if checkpoint_pending else "task_resume_in_progress" if running
              else "budget_exhausted" if out else "ready")
    return {
        **(identity(task) or {"task_id": "", "epoch": 0, "revision": 0}),
        "status": task["status"] if task else "empty", "task": public_task,
        "declared_checks_verified": bool(public_task and public_task["declared_checks_verified"]),
        "goal_verified": bool(public_task and public_task["goal_verified"]),
        "verification_scope": public_task["verification_scope"] if public_task else "untracked",
        "can_resume": reason == "ready",
        "budget_exhausted": out,
        "reason": reason,
        **({"recovery_message": _RECOVERY_MESSAGES[reason]} if reason in _RECOVERY_MESSAGES else {}),
        "budget": {"used": spent, "limit": limits, "remaining": remaining,
                   **({"next_model_tokens": next_model_tokens} if reservation_blocked else {})},
        "grant": {"available": bool(reason == "budget_exhausted" and remaining_grants and can_advance),
                  "remaining_grants": remaining_grants,
                  "blocked_reason": (("next_model_reservation_unaffordable" if reservation_blocked
                                      else "configured_limit_below_spent") if out and not can_advance else ""),
                  "increment": increment,
                  "max_total": {kind: None if limit is None else
                                limit + (increment[kind] or 0) * remaining_grants
                                for kind, limit in limits.items() if kind in increment}},
    }


def validate_resume(state: Any, request: TaskResumeRequest, now: float, defaults: dict, *,
                    confirmation: TaskConfirmationStatus | None = None) -> dict:
    task = state.metadata.get("task")
    record = state.metadata.get("read_wait") or {}
    if any(row.get("request_id") == request.request_id and row["task"]["task_id"] == request.task_id for row in
           [*record.get("resume_requests", []), *record.get("budget_grants", [])]):
        raise ToolPipelineError("该继续操作已受理，未重复追加或调用模型。", code="task_resume_already_applied")
    if identity(task) != request.expected or not task or task["status"] not in {"partial", "blocked"}:
        raise ToolPipelineError("任务或检查点已变化，请重新查看任务恢复入口。", code="task_resume_stale")
    view = recovery_view(state, now, defaults, confirmation=confirmation)
    if view["reason"] == "confirmation_pending":
        raise ToolPipelineError("原任务已有待确认计划，请查看原卡；继续不代表确认执行。", code="task_confirmation_pending")
    if view["reason"] == "confirmation_unavailable":
        raise ToolPipelineError("暂时无法核对确认计划，请稍后刷新任务状态。", code="task_confirmation_unavailable")
    if view.get("recovery_message"):
        raise ToolPipelineError(view["recovery_message"], code="task_" + view["reason"].removeprefix("task_"))
    if request.grant and not view["grant"]["available"]:
        raise ToolPipelineError("当前任务不可再追加额度。", code="task_grant_unavailable")
    if not request.grant and view["budget_exhausted"]:
        raise ToolPipelineError("原任务累计额度已耗尽，需要显式追加额度。", code="task_budget_exceeded")
    return view


def apply_resume(state: Any, lease: Any, request: TaskResumeRequest, now: float, defaults: dict) -> None:
    if type(request) is not TaskResumeRequest or request.request_id != lease.request_id:
        raise ValueError("untrusted task resume")
    view = validate_resume(state, request, now, defaults)
    task = state.metadata["task"]
    record = state.metadata["read_wait"]
    budget = record["budget"]
    record.setdefault("original_limits", _base(record))
    reserve_budget_values(budget, {**budget_limits(record, defaults), "stop": True}, now)
    if request.grant:
        grants = record.setdefault("budget_grants", [])
        before = {kind: budget.get(kind + "_limit") for kind in KINDS}
        for kind in KINDS:
            increment = view["grant"]["increment"][kind]
            if increment is not None:
                budget[kind + "_limit"] += increment
        grants.append({"request_id": request.request_id, "at": now, "channel": request.channel,
                       "task": request.expected, "before": before,
                       "after": {kind: budget.get(kind + "_limit") for kind in KINDS}})
    history = record.setdefault("resume_requests", [])
    history.append({"request_id": request.request_id, "at": now, "channel": request.channel,
                    "task": request.expected, "grant": request.grant, "turn_id": lease.turn_id})
    del history[:-16]
    record.update(state="idle", terminal_reason="user_resume")
    task["revision"] += 1
    record["expected_task"] = identity(task)
