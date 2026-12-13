"""逐阶段交还模型与一次授权两阶段的离线对照。固定批次替代代码沙箱，模型和 HTTP 均在内存模拟。"""
import asyncio
import json
import os
import socket
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.agent.kernel.adapters import consume_events
from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.sandbox import _SDKRequests
from app.agent.kernel.session import AgentSession
from app.agent.kernel.state import InMemorySessionStateStore
from app.agent.kernel.state_types import AgentInput
from app.agent.kernel.tool_calls import RUN_CODE_TOOL
from app.clients.tmdb import TMDBClient
from app.discovery.providers.tmdb import TMDBProvider
from app.discovery.registry import ProviderRegistry
from app.discovery.service import DiscoveryService
from tests.support import FakeHttpSession, FakeJsonResponse
from tests.test_agent_pending_reads import _obligations
from tools import agent_batch_sdk as bench

_STAGES = [
    {"id": "regular", "description": "正片", "obligation_ids": ["S01", "S01-id"]},
    {"id": "special", "description": "特别篇", "obligation_ids": ["S00", "S00-id"]},
]


class _Model:
    """两组用同一决策规则，仅根据上次工具返回的待办决定是否继续。"""

    async def stream(self, request, *, cancellation):
        cancellation.raise_if_cancelled()
        message = request.messages[-1]
        if message.role == "user" or json.loads(message.content)["data"]["remaining"]:
            yield ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
                f"read-{len(request.messages)}", RUN_CODE_TOOL, {},
            ))
            yield ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")
            return
        yield ModelEvent(ModelEventType.TEXT_DELTA, text="已核对正片和特别篇。")
        yield ModelEvent(ModelEventType.FINISH, finish_reason="stop")


async def _dispatch(rpc, method, **arguments):
    name = uuid4().hex + ".json"
    payload = {"method": method, "arguments": arguments}
    (rpc.root / "run/mf-requests" / name).write_text(json.dumps(payload), encoding="utf-8")
    await rpc.dispatch(name)
    body = json.loads((rpc.root / "run/mf-responses" / name).read_text(encoding="utf-8"))
    assert "error" not in body, body
    return body["result"]


async def _measure(root, advance):
    catalog = ToolCatalog()
    store = InMemorySessionStateStore()
    pipeline = ToolPipeline(catalog=catalog, state_store=store)
    remaining = []
    results = []

    async def read(arguments, context):
        assert not arguments and len(remaining) < 2
        path = root / str(len(remaining))
        (path / "run").mkdir(parents=True)
        rpc = _SDKRequests(replace(context, read_only=True), path, pipeline)
        rpc.uid = os.getuid()
        try:
            if not remaining:
                await _dispatch(rpc, "session.start_task", root_goal=bench._GOAL, constraints=["只读"],
                                obligations=_obligations(), source=bench._GOAL)
                task = (await _dispatch(rpc, "session.task_stage", stage_id="regular", stages=_STAGES))["data"]["task"]
            else:
                task = (await _dispatch(rpc, "session.task"))["data"]["task"]
            if advance:
                scope = [oid for stage in _STAGES for oid in stage["obligation_ids"]]
                data = (await _dispatch(rpc, "session.advance_reads", obligation_ids=scope))["data"]
                assert data["stop_reason"] == "complete"
                assert data["completed_stages"] == ["regular", "special"]
                assert data["read_count"] == 2 and sorted(data["linked_ids"]) == sorted(scope)
                task = data["task"]
            else:
                group, = task["pending_read_groups"]
                assert group["state"] == "unread"
                checks = {item["id"]: item["acceptance"] for item in task["obligations"]}
                await _dispatch(rpc, bench._METHOD, **checks[group["obligation_ids"][0]]["arguments"])
                saved = await _dispatch(rpc, "session.checkpoint_task", evidence_ids=[], blockers=[], use_ready=True)
                task = saved["data"]["task"]
            remaining.append(task["remaining_obligation_ids"])
            for name, call in rpc.completed_responses:
                if call["method"] == bench._METHOD:
                    body = json.loads((path / "run/mf-responses" / name).read_text(encoding="utf-8"))
                    assert bench._matches_target({**call, **body})
                    results.append(body["result"])
            return {"data": {"sdk_calls": rpc.calls, "remaining": remaining[-1]}}
        finally:
            await rpc.close(archive=False)

    catalog.register(KernelToolSpec(
        name=RUN_CODE_TOOL, domain="agent", description="核对固定的离线两季清单，不接受代码。",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effect=ToolEffect.READ, read=read, metadata={"kernel_utility": True},
    ))
    session = AgentSession(model=_Model(), catalog=catalog, pipeline=pipeline, state_store=store)
    fixture = json.loads(bench.DEFAULT_FIXTURE.read_text(encoding="utf-8"))["catalog"]
    http = FakeHttpSession([FakeJsonResponse(bench.frozen_season(fixture, bench._TMDB_ID, n)) for n in (1, 0)])
    url = "https://tmdb.invalid/3"
    client = TMDBClient(api_key="offline", base_url=url, proxy_url="", session=http)
    service = DiscoveryService(registry=ProviderRegistry({"tmdb": TMDBProvider(client)}),
                               cache_ttl_seconds=60, stale_ttl_seconds=60)
    try:
        with patch("app.discovery.service.get_discovery_service", return_value=service):
            view = await consume_events(session.run(AgentInput(
                message=bench._GOAL, owner="offline", session_id="stages", channel="eval")))
    finally:
        service.shutdown()
        client.close()
    assert view.status == "success" and view.answer == "已核对正片和特别篇。", view
    assert remaining == ([[]] if advance else [["S00", "S00-id"], []])
    assert [(method, path) for method, path, _ in http.calls] == [
        ("GET", f"{url}/tv/{bench._TMDB_ID}/season/{n}") for n in (1, 0)]
    assert [result["season_number"] for result in results] == [1, 0]
    task = view.task
    assert task and task["declared_checks_verified"] and not task["goal_verified"]
    assert [s["state"] for s in task["workflow"]["stages"]] == ["verified", "verified"]
    proofs = {item["id"]: item["evidence_ids"] for item in task["obligations"]}
    assert proofs["S01"] == proofs["S01-id"] and proofs["S00"] == proofs["S00-id"]
    assert len(proofs["S01"]) == len(proofs["S00"]) == 1 and proofs["S01"] != proofs["S00"]

    state = await store.load(owner="offline", session_id="stages")
    assert [m["content"] for m in state.conversation if m["role"] == "user"] == [bench._GOAL]
    metrics = session.metrics.snapshot()
    assert metrics["turns"] == 1 and metrics["observed_tasks"]["outcomes"] == {"verified_complete": 1}
    assert metrics["interaction"]["approval_requests"] == metrics["interaction"]["budget_stops"] == 0
    assert metrics["sdk"]["receipts"] == metrics["sdk"]["read_executions"] == 2
    assert metrics["sdk"]["repeated_read_tracking_complete"] and metrics["sdk"]["repeated_read_executions"] == 0
    turn, = metrics["recent"]
    return (turn["model_calls"], turn["tool_calls"]), results


def test_advance_reads_saves_one_stage_handoff_with_same_evidence(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("离线对照不能联网")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    baseline, before = asyncio.run(_measure(tmp_path / "staged", False))
    advanced, after = asyncio.run(_measure(tmp_path / "advanced", True))
    assert baseline == (3, 2)
    assert advanced == (2, 1)
    assert before == after
