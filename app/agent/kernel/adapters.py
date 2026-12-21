"""Web、Telegram 与未来 API 共用的 AgentEvent 消费层。

适配器只负责协议转换和显示状态聚合，不得做领域路由、工具选择或确认执行。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from math import isfinite
from typing import Any

from .events import AgentEvent, AgentEventType, terminal_turn_status
from .projection import _model_safe

EventObserver = Callable[[AgentEvent], Awaitable[None]]


def _public_payload(event: AgentEvent) -> dict[str, Any]:
    """Project result copies only; journal and native identities stay intact."""
    payload = dict(event.payload)
    if "result" in payload:
        payload["result"] = _model_safe(payload["result"])
    if retry := confirmation_retry_view(event.type, payload, event.occurred_at):
        payload["confirmation_retry"] = retry
    return payload


def confirmation_retry_details(payload: Mapping[str, Any]) -> dict[str, Any]:
    if (payload.get("code") == "rate_limited" and payload.get("execution_started") is False
            and isinstance(payload.get("plan_id"), str) and payload["plan_id"]
            and isinstance(payload.get("rate_limit"), Mapping)):
        return {key: deepcopy(payload[key]) for key in ("plan_id", "execution_started", "rate_limit")}
    return {}


def confirmation_retry_view(
    event_type: AgentEventType | str, payload: Mapping[str, Any], occurred_at: Any,
) -> dict[str, Any]:
    """只投影领取前的额度拒绝。相对等待以原回执时间为基准。"""
    if event_type == AgentEventType.TURN_COMPLETED and payload.get("status") == "approval_required":
        origin = "automatic"
    elif event_type == AgentEventType.TURN_FAILED:
        origin = "manual"
    else:
        return {}
    retry = confirmation_retry_details(payload)
    if not retry:
        return {}
    limits = retry["rate_limit"]
    epoch, delay = limits.get("retry_at_epoch"), limits.get("retry_after_seconds")
    if type(epoch) not in (int, float) or not isfinite(epoch) or epoch <= 0:
        epoch = None
        if type(delay) in (int, float) and isfinite(delay) and delay > 0 and isinstance(occurred_at, str):
            try:
                stamp = datetime.fromisoformat(occurred_at)
                if stamp.tzinfo is not None:
                    epoch = stamp.timestamp() + delay
            except (ValueError, OverflowError, OSError):
                pass  # 无绝对时间的历史回执只提示稍后手动确认。
    limits["retry_at_epoch"] = epoch
    return {**retry, "origin": origin}


@dataclass(frozen=True, slots=True)
class ApprovalView:
    """供任意入口渲染的统一确认卡数据。"""

    plan_id: str
    tool_name: str
    effect: str
    preview: Mapping[str, Any]
    result: Mapping[str, Any]
    expires_at: str
    confirmation: Mapping[str, Any] = field(default_factory=dict)
    confirmation_retry: Mapping[str, Any] = field(default_factory=dict, kw_only=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "tool_name": self.tool_name,
            "effect": self.effect,
            "preview": deepcopy(dict(self.preview)),
            "result": deepcopy(dict(self.result)),
            "confirmation": deepcopy(dict(self.confirmation)),
            "expires_at": self.expires_at,
            **({"confirmation_retry": deepcopy(dict(self.confirmation_retry))} if self.confirmation_retry else {}),
        }


@dataclass(frozen=True, slots=True)
class TurnView:
    """公开回合视图与供可信交接使用的内部生命周期。"""

    session_id: str
    turn_id: str
    request_id: str
    status: str
    answer: str = ""
    approval: ApprovalView | None = None
    effect_result: Mapping[str, Any] = field(default_factory=dict)
    error_code: str = ""
    error_message: str = ""
    tool_calls: tuple[str, ...] = ()
    event_count: int = 0
    candidate_view: Mapping[str, Any] | None = None
    task: Mapping[str, Any] | None = None
    lifecycle_id: str = field(default="", repr=False, compare=False, kw_only=True)
    confirmation_retry: Mapping[str, Any] = field(default_factory=dict, kw_only=True)

    @property
    def terminal(self) -> bool:
        # The response stream can finish by durably handing off a still-running task.
        # This is not proof that the user's task or remote operation has completed.
        return self.status in {
            "success",
            "partial",
            "approval_required",
            "effect_completed",
            "waiting",
            "failed",
            "cancelled",
        }

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "request_id": self.request_id,
            "status": self.status,
            "turn_status": self.status,
            "task": deepcopy(self.task),
            "answer": self.answer,
            "effect_result": deepcopy(dict(self.effect_result)),
            "error": {
                "code": self.error_code,
                "message": self.error_message,
                **deepcopy(dict(self.confirmation_retry)),
            }
            if self.error_code or self.error_message
            else None,
            "tool_calls": list(self.tool_calls),
            "event_count": self.event_count,
            "candidate_view": deepcopy(self.candidate_view),
        }
        payload["approval"] = self.approval.to_dict() if self.approval else None
        return payload


class TurnViewBuilder:
    """按真实事件顺序聚合公开状态；Web/TG 必须共用此实现。"""

    def __init__(self) -> None:
        self._identity: tuple[str, str, str] | None = None
        self._lifecycle_id = ""
        self._last_sequence = 0
        self._count = 0
        self._status = "running"
        self._answer = ""
        self._approval: ApprovalView | None = None
        self._effect_result: dict[str, Any] = {}
        self._candidate_view: dict[str, Any] | None = None
        self._effect_failed = False
        self._error_code = ""
        self._error_message = ""
        self._confirmation_retry: dict[str, Any] = {}
        self._tool_calls: list[str] = []
        self._task: Mapping[str, Any] | None = None

    def apply(self, event: AgentEvent) -> None:
        identity = (event.session_id, event.turn_id, event.request_id)
        if self._identity is None:
            self._identity = identity
            self._lifecycle_id = event.lifecycle_id
        elif identity != self._identity:
            raise ValueError("一个 TurnView 不能混入不同回合的事件")
        elif event.lifecycle_id != self._lifecycle_id:
            raise ValueError("一个 TurnView 不能混入不同会话生命周期的事件")
        if event.sequence <= self._last_sequence:
            raise ValueError("AgentEvent sequence 必须严格递增")
        self._last_sequence = event.sequence
        self._count += 1
        payload = _public_payload(event)
        if "task" in payload:
            self._task = deepcopy(payload["task"])

        if event.type is AgentEventType.TOOL_PROGRESS and payload.get("candidate_view", False) is None:
            self._candidate_view = None
        if event.type is AgentEventType.TOOL_COMPLETED:
            result = payload.get("result")
            if isinstance(result, Mapping) and "candidate_view" in result:
                value = result.get("candidate_view")
                self._candidate_view = deepcopy(dict(value)) if isinstance(value, Mapping) else None
        if event.type is AgentEventType.MODEL_TOOL_CALL:
            tool_name = str(payload.get("tool") or "").strip()
            if tool_name:
                self._tool_calls.append(tool_name)
        elif event.type is AgentEventType.EFFECT_APPROVAL_REQUIRED:
            plan = payload.get("plan")
            result = payload.get("result")
            if isinstance(plan, Mapping):
                preview = plan.get("preview")
                confirmation = plan.get("confirmation")
                self._approval = ApprovalView(
                    plan_id=str(plan.get("plan_id") or ""),
                    tool_name=str(plan.get("tool_name") or payload.get("tool") or ""),
                    effect=str(plan.get("effect") or "WRITE"),
                    preview=deepcopy(dict(preview))
                    if isinstance(preview, Mapping)
                    else {},
                    result=deepcopy(dict(result))
                    if isinstance(result, Mapping)
                    else {},
                    confirmation=deepcopy(dict(confirmation))
                    if isinstance(confirmation, Mapping)
                    else {},
                    expires_at=str(plan.get("expires_at") or ""),
                )
                self._status = "approval_required"
        elif event.type is AgentEventType.EFFECT_COMPLETED:
            result = payload.get("result")
            self._effect_result = (
                deepcopy(dict(result)) if isinstance(result, Mapping) else {}
            )
            self._status = "running"  # 步骤回执不是授权后整轮任务的终态。
            self._effect_failed = False
            self._error_code = ""
            self._error_message = ""
        elif event.type is AgentEventType.EFFECT_FAILED:
            # 确认执行失败携带业务终态和人工核验提示，不是模型可自愈的工具错误。
            result = payload.get("result")
            self._effect_result = (
                deepcopy(dict(result)) if isinstance(result, Mapping) else {}
            )
            self._effect_failed = True
            self._error_code = str(payload.get("code") or "effect_failed")
            self._error_message = str(
                payload.get("message")
                or self._effect_result.get("error")
                or self._effect_result.get("summary")
                or "确认执行未能完成"
            )
        elif event.type is AgentEventType.TOOL_FAILED:
            # 工具失败可由同一模型循环自愈；只有 turn.failed 才是终态。
            self._error_code = str(payload.get("code") or self._error_code)
            self._error_message = str(payload.get("message") or self._error_message)
        elif (status := terminal_turn_status(event.type, payload)) is not None:
            self._status = status
            if event.type is AgentEventType.TURN_COMPLETED:
                self._answer = str(payload.get("answer") or self._answer)
                # tool.failed 是可自愈的中间事实；回合成功后不能把旧错误
                # 泄漏成 API/TG 的终态错误。
                self._error_code = ""
                self._error_message = ""
                retry = payload.get("confirmation_retry")
                if self._approval is not None and isinstance(retry, dict) and retry.get("plan_id") == self._approval.plan_id:
                    self._approval = replace(self._approval, confirmation_retry=retry)
                    self._confirmation_retry = confirmation_retry_details(payload)
            elif event.type is AgentEventType.TURN_FAILED:
                if not self._effect_failed:
                    self._error_code = str(payload.get("code") or "turn_failed")
                    self._error_message = str(payload.get("message") or "Agent 运行失败")
                    self._confirmation_retry = confirmation_retry_details(payload)
            else:
                self._error_code = "cancelled"
                self._error_message = str(payload.get("reason") or "请求已取消")

    def build(self) -> TurnView:
        if self._identity is None:
            raise ValueError("事件流为空")
        session_id, turn_id, request_id = self._identity
        return TurnView(
            session_id=session_id,
            turn_id=turn_id,
            request_id=request_id,
            status=self._status,
            answer=self._answer,
            approval=self._approval if self._status == "approval_required" else None,
            effect_result=deepcopy(self._effect_result),
            error_code=self._error_code,
            error_message=self._error_message,
            tool_calls=tuple(self._tool_calls),
            event_count=self._count,
            candidate_view=deepcopy(self._candidate_view),
            task=deepcopy(self._task),
            lifecycle_id=self._lifecycle_id,
            confirmation_retry=deepcopy(self._confirmation_retry),
        )


async def consume_events(
    events: AsyncIterable[AgentEvent],
    *,
    observe: EventObserver | None = None,
) -> TurnView:
    """消费一次真实事件流，并生成入口无关的最终视图。"""

    builder = TurnViewBuilder()
    async for event in events:
        builder.apply(event)
        if observe is not None:
            await observe(event)
    view = builder.build()
    if not view.terminal:
        return replace(
            view, status="partial" if view.effect_result.get("ok") is True else "failed",
            answer="已保留执行回执，但后续会话结果尚未确认；请核对任务状态，勿直接重复提交。" if view.effect_result.get("ok") is True else view.answer,
            error_code=view.error_code or "stream_incomplete",
            error_message=view.error_message or "事件流结束但缺少任务终态，请核对任务状态，勿直接重复提交。",
        )
    return view


async def iter_ndjson(events: AsyncIterable[AgentEvent]) -> AsyncIterator[bytes]:
    """将事件的公开副本编码为 Web NDJSON，不修改冷存储审计。"""

    async for event in events:
        public = event.to_dict()
        public["payload"] = _public_payload(event)
        line = json.dumps(public, ensure_ascii=False, separators=(",", ":"))
        yield f"{line}\n".encode()
