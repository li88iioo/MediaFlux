"""Agent Kernel 的规范事件协议。"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any


class AgentEventType(StrEnum):
    TURN_STARTED = "turn.started"
    CAPABILITIES_SELECTED = "capabilities.selected"
    MODEL_STARTED = "model.started"
    MODEL_DELTA = "model.delta"
    MODEL_REASONING_SUMMARY_DELTA = "model.reasoning_summary.delta"
    MODEL_TOOL_CALL = "model.tool_call"
    TOOL_STARTED = "tool.started"
    TOOL_PROGRESS = "tool.progress"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"
    EFFECT_PREVIEW_STARTED = "effect.preview_started"
    EFFECT_APPROVAL_REQUIRED = "effect.approval_required"
    EFFECT_COMPLETED = "effect.completed"
    EFFECT_FAILED = "effect.failed"
    TURN_COMPLETED = "turn.completed"
    TURN_FAILED = "turn.failed"
    TURN_CANCELLED = "turn.cancelled"


class EventCapacityError(ValueError):
    """事件存储超限；诊断只携带类型和大小，不包含业务载荷。"""

    def __init__(self, *, event_type: AgentEventType, payload_bytes: int, limit_bytes: int) -> None:
        super().__init__("Agent Kernel 事件超过持久化上限")
        self.event_type = event_type
        self.payload_bytes = payload_bytes
        self.limit_bytes = limit_bytes


_TERMINAL_TURN_STATUSES: dict[str, str] = {
    AgentEventType.TURN_COMPLETED: "success",
    AgentEventType.TURN_FAILED: "failed",
    AgentEventType.TURN_CANCELLED: "cancelled",
}
TERMINAL_EVENT_TYPES = frozenset(_TERMINAL_TURN_STATUSES)


def terminal_turn_status(
    event_type: AgentEventType | str, payload: Mapping[str, Any]
) -> str | None:
    """公开响应回合的终态；waiting 仅表示已交接，不证明后台业务完成。"""
    if event_type == AgentEventType.TURN_COMPLETED:
        return str(payload.get("status") or "success")
    return _TERMINAL_TURN_STATUSES.get(event_type)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """入口层唯一允许消费的事件 DTO。"""

    type: AgentEventType
    session_id: str
    turn_id: str
    request_id: str
    sequence: int
    payload: Mapping[str, Any] = field(default_factory=dict)
    occurred_at: str = field(default_factory=utc_now_iso)
    event_id: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    lifecycle_id: str = field(default="", repr=False, compare=False, kw_only=True)
    # 仅供入口关联本轮开始时仍有效的确认卡，不进入日志、模型或公开事件。
    initial_plan_id: str = field(default="", repr=False, compare=False, kw_only=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "type": self.type.value,
            "occurred_at": self.occurred_at,
            "sequence": self.sequence,
            "session_id": self.session_id,
            "turn_id": self.turn_id,
            "request_id": self.request_id,
            "payload": deepcopy(dict(self.payload)),
        }


class EventFactory:
    """为单个回合生成单调递增的真实事件。"""

    __slots__ = ("_sequence", "_lifecycle_id", "request_id", "session_id", "turn_id")

    def __init__(self, *, session_id: str, turn_id: str, request_id: str, lifecycle_id: str = "") -> None:
        self.session_id = session_id
        self.turn_id = turn_id
        self.request_id = request_id
        self._lifecycle_id = lifecycle_id
        self._sequence = 0

    def create(
        self,
        event_type: AgentEventType,
        payload: Mapping[str, Any] | None = None,
        **extra: Any,
    ) -> AgentEvent:
        self._sequence += 1
        data = dict(payload or {})
        data.update(extra)
        return AgentEvent(
            type=event_type,
            session_id=self.session_id,
            turn_id=self.turn_id,
            request_id=self.request_id,
            sequence=self._sequence,
            payload=data,
            lifecycle_id=self._lifecycle_id,
        )
