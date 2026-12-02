"""指标验收：真实回执口径、任务去重和隐私，不伪造生产完成率。"""

from app.agent.kernel.events import AgentEventType, EventFactory
from app.agent.kernel.metrics import KernelMetrics
from tests.test_agent_kernel_metrics import COMPLETE_TASK


def record(metrics, *, task=None, receipts=(), **payload):
    factory = EventFactory(session_id="private-session", turn_id="turn", request_id="request")
    with metrics.measure(channel="telegram") as observation:
        observation.observe(factory.create(AgentEventType.TOOL_STARTED, {"tool": "agent.run_code"}))
        observation.observe(factory.create(AgentEventType.TOOL_COMPLETED, {
            "tool": "agent.run_code", "result": {"data": {"sdk_calls": list(receipts),
            "stdout": "private-query-key-and-user-text"}},
        }))
        observation.observe(factory.create(AgentEventType.TURN_COMPLETED, {"task": task, **payload}))


def read(key="a", **values):
    return {"method": "cloud.list", "query_key": key * 64, "ok": True, "execution_started": True,
            "response_path": "/private/receipt.json", "summary": "private-filename", **values}


def test_sdk_receipts_measure_business_work_separately_from_outer_tools():
    metrics = KernelMetrics()
    record(metrics, receipts=[read(), read(), read("b"), read(execution_started=False),
                              read("c", ok=False), {"method": "cloud.apply", "status": "approval_required"},
                              {"method": "session.task"}])
    snapshot = metrics.snapshot()
    assert snapshot["average_tool_calls"] == 1
    assert snapshot["sdk"]["receipts"] == 6
    assert snapshot["sdk"]["read_executions"] == 4
    assert snapshot["sdk"]["repeated_read_executions"] == 1
    # 同参数回读可能有必要；不称为“浪费”。跨回合和无回执调用不猜测。
    record(metrics, receipts=[read()])
    assert metrics.snapshot()["sdk"]["repeated_read_executions"] == 1
    assert "private-" not in str(snapshot)
    assert "/private" not in str(snapshot)


def test_model_text_or_arbitrary_tool_result_cannot_supply_sdk_metrics():
    metrics = KernelMetrics()
    factory = EventFactory(session_id="s", turn_id="t", request_id="r")
    with metrics.measure(channel="web") as observation:
        for kind, payload in (
            (AgentEventType.MODEL_DELTA, {"sdk_calls": [read()]}),
            (AgentEventType.TOOL_COMPLETED, {"tool": "library.search", "result": {"data": {"sdk_calls": [read()]}}}),
            (AgentEventType.TURN_COMPLETED, {"status": "success"}),
        ):
            observation.observe(factory.create(kind, payload))
    assert metrics.snapshot()["sdk"]["receipts"] == 0


def test_task_window_deduplicates_revisions_without_upgrading_legacy_acceptance():
    metrics = KernelMetrics()
    record(metrics, task=COMPLETE_TASK)
    record(metrics, task=COMPLETE_TASK)
    snapshot = metrics.snapshot()
    assert snapshot["task_statuses_by_turn"] == {"complete": 2}
    assert snapshot["observed_tasks"]["count"] == 1
    assert snapshot["observed_tasks"]["outcomes"] == {"declared_complete": 1}
    record(metrics, task={**COMPLETE_TASK, "revision": 2, "goal_verified": True})
    record(metrics, task=COMPLETE_TASK)  # 较旧终态不能覆盖后来的核验。
    assert metrics.snapshot()["observed_tasks"]["outcomes"] == {"verified_complete": 1}
    record(metrics, task={**COMPLETE_TASK, "epoch": 2})
    assert metrics.snapshot()["observed_tasks"]["count"] == 2
    assert "检查状态" not in str(metrics.snapshot())
    assert "task-1" not in str(metrics.snapshot())


def test_task_window_is_bounded_and_never_counts_interrupted_terminal():
    metrics = KernelMetrics(history_size=20)
    for number in range(24):
        record(metrics, task={**COMPLETE_TASK, "task_id": f"task-{number}"})
    assert metrics.snapshot()["observed_tasks"]["count"] == 20
    factory = EventFactory(session_id="s", turn_id="t", request_id="r")
    try:
        with metrics.measure(channel="web") as observation:
            observation.observe(factory.create(AgentEventType.TURN_COMPLETED, {
                "task": {**COMPLETE_TASK, "task_id": "interrupted", "goal_verified": True},
                "usage": {"total_tokens": 200},
            }))
            raise RuntimeError("stream failed")
    except RuntimeError:
        pass
    snapshot = metrics.snapshot()
    assert snapshot["observed_tasks"]["outcomes"] == {"declared_complete": 20}
    assert snapshot["reported_usage"] == {}


def test_usage_approval_and_budget_metrics_do_not_invent_intervention_or_cost():
    metrics = KernelMetrics()
    record(metrics, finish_reason="task_budget_exceeded", status="partial",
           usage={"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100,
                  "bad-private-key": 8, "input_tokens": True, "output_tokens": -1},
           budget={"estimated_tokens": 90000})
    snapshot = metrics.snapshot()
    assert snapshot["reported_usage"] == {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100}
    assert snapshot["interaction"]["budget_stops"] == 1
    assert snapshot["interaction"]["approval_requests"] == 0
    assert "90000" not in str(snapshot)
    assert "bad-private-key" not in str(snapshot)


def test_repeated_read_tracking_reports_capacity_limit(monkeypatch):
    monkeypatch.setattr("app.agent.kernel.metrics._READ_KEY_LIMIT", 1)
    metrics = KernelMetrics()
    record(metrics, receipts=[read(), read("b"), read()])
    assert metrics.snapshot()["sdk"]["repeated_read_executions"] == 1
    assert metrics.snapshot()["sdk"]["repeated_read_tracking_complete"] is False


def test_failed_run_code_keeps_sdk_receipts_and_terminal_budget_reason():
    metrics = KernelMetrics()
    factory = EventFactory(session_id="s", turn_id="t", request_id="r")
    with metrics.measure(channel="web") as obs:
        obs.observe(factory.create(AgentEventType.TOOL_FAILED, {
            "tool": "agent.run_code", "result": {"data": {"sdk_calls": [read()]}}}))
        obs.observe(factory.create(AgentEventType.TURN_FAILED, {"code": "task_budget_exceeded"}))
    snapshot = metrics.snapshot()
    assert snapshot["sdk"]["read_executions"] == 1
    assert snapshot["interaction"]["budget_stops"] == 1
