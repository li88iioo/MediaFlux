"""基于真实 AgentEvent 流的轻量运行指标。"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections import Counter, OrderedDict, deque
from collections.abc import AsyncGenerator, AsyncIterable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

from .events import TERMINAL_EVENT_TYPES, AgentEvent, AgentEventType
from .task_state import classify_public_task

_USAGE_KEYS = frozenset({"input_tokens", "output_tokens", "prompt_tokens", "completion_tokens", "total_tokens",
                         "cached_input_tokens", "cached_tokens", "reasoning_tokens"})
_BUDGET_REASONS = frozenset({"task_budget_exceeded", "token_budget_exceeded", "active_time_budget_exceeded",
                             "model_round_budget_exceeded", "tool_budget_exceeded"})
_READ_KEY_LIMIT = 20_000


@dataclass(frozen=True, slots=True)
class TurnMeasurement:
    request_id: str
    channel: str
    status: str
    ttfe_ms: int
    ttft_ms: int | None
    total_ms: int
    model_calls: int
    tool_calls: int
    task_status: str = "unknown"
    sdk_receipts: int = 0
    sdk_read_executions: int = 0
    repeated_read_executions: int = 0
    repeated_read_tracking_complete: bool = True
    approval_requests: int = 0
    budget_stopped: bool = False
    reported_usage: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "turn_status": self.status}


@dataclass(slots=True)
class _TurnObservation:
    started: float = field(default_factory=lambda: time.monotonic())
    first_event_at: float | None = None
    first_text_at: float | None = None
    model_calls: int = 0
    tool_calls: int = 0
    request_id: str = ""
    last_terminal: AgentEvent | None = None
    sdk_receipts: int = 0
    sdk_read_executions: int = 0
    repeated_read_executions: int = 0
    read_keys: set[str] = field(default_factory=set)
    repeated_read_tracking_complete: bool = True
    approval_requests: int = 0

    def observe(self, event: AgentEvent) -> None:
        now = time.monotonic()
        self.request_id = self.request_id or event.request_id
        if self.first_event_at is None:
            self.first_event_at = now
        if event.type is AgentEventType.MODEL_DELTA and self.first_text_at is None:
            self.first_text_at = now
        elif event.type is AgentEventType.MODEL_STARTED:
            self.model_calls += 1
        elif event.type is AgentEventType.TOOL_STARTED:
            self.tool_calls += 1
        if event.type is AgentEventType.EFFECT_APPROVAL_REQUIRED:
            self.approval_requests += 1
        if event.type in {AgentEventType.TOOL_COMPLETED, AgentEventType.TOOL_FAILED, AgentEventType.EFFECT_APPROVAL_REQUIRED}:
            self.observe_sdk_receipts(event.payload)
        if event.type in TERMINAL_EVENT_TYPES:
            self.last_terminal = event

    def observe_sdk_receipts(self, payload: Mapping[str, Any]) -> None:
        # 只读宿主 run_code 回执；模型正文、stdout 和活动摘要均不能伪造指标。
        if payload.get("tool") != "agent.run_code":
            return
        result = payload.get("result")
        data = result.get("data") if isinstance(result, Mapping) else None
        calls = data.get("sdk_calls") if isinstance(data, Mapping) else None
        if not isinstance(calls, list):
            return
        for call in calls:
            if not isinstance(call, Mapping) or not isinstance(call.get("method"), str):
                continue
            if call["method"].startswith(("session.", "skills.")):
                continue
            self.sdk_receipts += 1
            key = call.get("query_key")
            if (call.get("execution_started") is not True or not isinstance(key, str)
                    or len(key) != 64 or any(char not in "0123456789abcdef" for char in key)):
                continue
            self.sdk_read_executions += 1
            # query_key 已含规范化方法与参数；只保留不可逆摘要，不保留私有路径。
            if key in self.read_keys:
                self.repeated_read_executions += 1
            elif len(self.read_keys) < _READ_KEY_LIMIT:
                self.read_keys.add(key)
            else:
                self.repeated_read_tracking_complete = False


class KernelMetrics:
    """有界、线程安全且不记录用户正文或工具参数。"""

    def __init__(self, *, history_size: int = 500) -> None:
        self._lock = threading.Lock()
        self._history: deque[TurnMeasurement] = deque(maxlen=max(20, history_size))
        self._status_counts: Counter[str] = Counter()
        self._task_status_counts: Counter[str] = Counter()
        self._tasks: OrderedDict[str, tuple[int, str, bool]] = OrderedDict()
        self._detached_deliveries = 0

    def record_delivery_detached(self) -> None:
        """消费者离开后执行转入后台；不改变任务终态统计。"""
        with self._lock:
            self._detached_deliveries += 1

    async def track(
        self,
        events: AsyncIterable[AgentEvent],
        *,
        channel: str,
    ) -> AsyncGenerator[AgentEvent, None]:
        with self.measure(channel=channel) as measurement:
            async for event in events:
                measurement.observe(event)
                yield event

    @contextmanager
    def measure(self, *, channel: str, request_id: str = "") -> Generator[_TurnObservation, None, None]:
        """由执行器持有直到真正结束；页面断流不代表执行取消。"""
        observation = _TurnObservation(request_id=request_id)
        status = "interrupted"
        task_status = "unknown"
        exhausted = False
        try:
            yield observation
            # 只在执行正常结束后采信最后终态，异常收尾不能计为成功。
            if observation.last_terminal is not None:
                status = _terminal_status(observation.last_terminal)
                task_status = classify_public_task(observation.last_terminal.payload.get("task"))
            exhausted = True
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception:
            status = "failed"
            raise
        finally:
            ended = time.monotonic()
            measurement = TurnMeasurement(
                request_id=observation.request_id,
                channel=(channel or "api")[:20],
                status=status,
                ttfe_ms=max(0, int(((observation.first_event_at or ended) - observation.started) * 1000)),
                ttft_ms=(
                    max(0, int((observation.first_text_at - observation.started) * 1000))
                    if observation.first_text_at is not None
                    else None
                ),
                total_ms=max(0, int((ended - observation.started) * 1000)),
                model_calls=observation.model_calls,
                tool_calls=observation.tool_calls,
                task_status=task_status,
                sdk_receipts=observation.sdk_receipts,
                sdk_read_executions=observation.sdk_read_executions,
                repeated_read_executions=observation.repeated_read_executions,
                repeated_read_tracking_complete=observation.repeated_read_tracking_complete,
                approval_requests=observation.approval_requests,
                budget_stopped=(exhausted and observation.last_terminal is not None
                    and observation.last_terminal.payload.get(
                        "code" if observation.last_terminal.type is AgentEventType.TURN_FAILED else "finish_reason"
                    ) in _BUDGET_REASONS),
                reported_usage=_reported_usage(observation.last_terminal) if exhausted else {},
            )
            with self._lock:
                self._history.append(measurement)
                self._status_counts[status] += 1
                if exhausted and observation.last_terminal is not None:
                    self._task_status_counts[task_status] += 1
                    self._record_task(observation.last_terminal, task_status)

    def _record_task(self, terminal: AgentEvent, status: str) -> None:
        if status in {"unknown", "untracked"}:
            return
        task = terminal.payload["task"]
        # 会话/任务身份只用于有界去重，不公开用户目标、会话ID或证据。
        key = hashlib.sha256(f"{terminal.session_id}\0{task['task_id']}\0{task['epoch']}".encode()).hexdigest()
        previous = self._tasks.get(key)
        if previous is not None and previous[0] >= task["revision"]:
            return
        self._tasks[key] = (task["revision"], status, status == "complete" and task.get("declared_checks_verified", task.get("goal_verified")) is True)
        self._tasks.move_to_end(key)
        if len(self._tasks) > (self._history.maxlen or 500):
            self._tasks.popitem(last=False)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            history = list(self._history)
            statuses = dict(self._status_counts)
            task_statuses = dict(self._task_status_counts)
            detached_deliveries = self._detached_deliveries
            tasks = list(self._tasks.values())
        task_outcomes = Counter(
            "verified_complete" if verified else "declared_complete" if status == "complete" else status
            for _, status, verified in tasks
        )
        usage: Counter[str] = Counter()
        for item in history:
            usage.update(item.reported_usage)
        return {
            "turns": sum(statuses.values()),
            "statuses": statuses,
            "detached_deliveries": detached_deliveries,
            # Last terminal snapshot per normally exhausted, recorded turn;
            # not distinct tasks, and not a task success rate.
            "task_statuses_by_turn": task_statuses,
            "task_statuses_by_turn_unit": "正常耗尽并已记录的回合中最后终态携带的会话任务快照分类次数",
            "observed_tasks": {
                "count": len(tasks), "outcomes": dict(task_outcomes),
                "capacity": self._history.maxlen,
                "unit": "进程内有界任务窗口；按会话、任务与epoch去重并采信较新revision，不代表全部生产任务成功率",
                "verification": "verified_complete仅表示宿主已核验声明的类型化条件；declared_complete不证明用户业务目标完成",
            },
            "latency_ms": {
                "ttfe_p50": _percentile([item.ttfe_ms for item in history], 0.50),
                "ttfe_p95": _percentile([item.ttfe_ms for item in history], 0.95),
                "ttft_p50": _percentile(
                    [item.ttft_ms for item in history if item.ttft_ms is not None], 0.50
                ),
                "ttft_p95": _percentile(
                    [item.ttft_ms for item in history if item.ttft_ms is not None], 0.95
                ),
                "total_p50": _percentile([item.total_ms for item in history], 0.50),
                "total_p95": _percentile([item.total_ms for item in history], 0.95),
            },
            "average_model_calls": _average([item.model_calls for item in history]),
            "average_tool_calls": _average([item.tool_calls for item in history]),
            "sdk": {
                "receipts": sum(item.sdk_receipts for item in history),
                "read_executions": sum(item.sdk_read_executions for item in history),
                "repeated_read_executions": sum(item.repeated_read_executions for item in history),
                "repeated_read_tracking_complete": all(item.repeated_read_tracking_complete for item in history),
                "average_receipts": _average([item.sdk_receipts for item in history]),
                "unit": "回合历史窗口内run_code宿主业务SDK回执；未产生回执的中断不计入，重复读取仅按同回合规范化参数统计，可能是必要的回读",
            },
            "interaction": {
                "approval_requests": sum(item.approval_requests for item in history),
                "budget_stops": sum(item.budget_stopped for item in history),
                "unit": "回合历史窗口内实际审批事件及额度终止回合；审批次数不等同无效人工干预",
            },
            "reported_usage": dict(usage),
            "reported_usage_unit": "回合历史窗口内正常耗尽终态报告的Provider用量；缺失不补零，不以预算预留代替实际用量，部分Provider可能少报",
            "recent": [item.to_dict() for item in history[-20:]],
        }


def _reported_usage(terminal: AgentEvent | None) -> dict[str, int]:
    usage = terminal.payload.get("usage") if terminal is not None else None
    return {key: value for key, value in usage.items()
            if key in _USAGE_KEYS and type(value) is int and value >= 0} if isinstance(usage, Mapping) else {}


def _terminal_status(event: AgentEvent) -> str:
    if event.type is AgentEventType.TURN_COMPLETED:
        return str(event.payload.get("status") or "success")[:40]
    if event.type is AgentEventType.TURN_CANCELLED:
        return "cancelled"
    return "failed"


def _percentile(values: list[int], ratio: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * ratio)))
    return (ordered[index])


def _average(values: list[int]) -> float:
    return round(sum(values) / len(values), 2) if values else 0.0
