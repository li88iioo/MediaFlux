"""跨 SDK 准入、等待和中断边界核对主动补查，所有季表来自内存。"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.agent.errors import ToolPipelineError, ToolRateLimitError
from app.agent.kernel.task_state import task_projection
from app.agent.kernel.tool_calls import resumed_sdk_read_arguments
from app.agent.rate_limit import RateLimitDecision
from tests.test_agent_task_materials import GOAL, close, setup_turn
from tests.test_agent_workspace_ipc_once import _bridge, _controlled_poll, _publish

METHOD = "media.episodes"
ADVANCE = "session.advance_reads"
IDS = ["S01", "S02", "S03"]


def _arguments(season):
    return {"tmdb_id": "123", "season": season}


@asynccontextmanager
async def _task(monkeypatch, *, backend_quota=False, ids=IDS, description="核对整季单集身份", summary=""):
    reads = []

    def episodes(tmdb_id, season, *, cancelled):
        assert not cancelled()
        reads.append(season)
        if backend_quota and season == 2:
            raise ToolRateLimitError(RateLimitDecision(False, 1, 1, 0, 10, 110, "quota"))
        return {"provider": "tmdb", "media_type": "tv", "tmdb_id": tmdb_id,
                **({"summary": summary} if summary else {}),
                "season_number": season, "source_complete": True, "identity_complete": True,
                "total": 1, "episodes": [{"season_number": season, "episode_number": 1, "id": 100 + season}]}

    discovery = SimpleNamespace(describe_episodes=episodes)
    monkeypatch.setattr("app.discovery.service.get_discovery_service", lambda: discovery)
    turn, service, writes = await setup_turn()
    try:
        checks = [{"id": oid, "description": description, "required": True,
                   "acceptance": {"kind": "scoped_read", "method": METHOD, "arguments": _arguments(season),
                                  "expected": [{"path": "/identity_complete", "equals": True}]}}
                  for season, oid in enumerate(ids, 1)]
        await service.revise_task(GOAL, ["只读"], checks, source=GOAL)
        yield turn, reads
        assert not writes
    finally:
        await close(turn)


def _request(rpc, number=1, ids=IDS):
    return _publish(rpc, number, ADVANCE, {"obligation_ids": ids})


def _response(rpc, name):
    return rpc.root / "run/mf-responses" / name


async def _dispatch(rpc, name):
    # 模拟 poll 所登记的外层请求。子读取本身不能因为父控制调用在途而变成并发。
    task = asyncio.create_task(rpc.dispatch(name))
    rpc.pending[name] = task
    try:
        await asyncio.wait_for(task, 5)
    finally:
        rpc.pending.pop(name)


def _assert_first_preserved(turn):
    task = task_projection(turn.state.metadata["task"])
    linked = {o["id"] for o in task["obligations"] if o["state"] == "verified"}
    assert linked | task["ready_read_evidence"].keys() == {"S01"}
    assert not task["declared_checks_verified"]


@pytest.mark.parametrize("read_only", [False, True])
def test_quota_parks_only_rejected_inner_read_and_never_replays_completed_seasons(tmp_path, monkeypatch, read_only):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            pipeline = turn.session.pipeline
            attempts = []

            async def admit(*, tool_name, arguments, **kwargs):
                assert tool_name == METHOD
                attempts.append(arguments["season"])
                if len(attempts) == 2:
                    raise ToolRateLimitError(RateLimitDecision(False, 1, 1, 0, 10, 110, "quota"))

            monkeypatch.setattr(pipeline.rate_limiter, "acquire", admit)
            context = replace(turn.tool_context, continuation_binding=object(), read_only=read_only)
            async with _bridge(tmp_path / "first", pipeline, context=context) as (rpc, _):
                parent = _request(rpc)
                await _dispatch(rpc, parent)
                assert attempts == [1, 2] and reads == [1]
                assert rpc.stop_ready.is_set() and not _response(rpc, parent).exists()
                first, refused = rpc.calls
                assert first["method"] == METHOD and first["execution_started"] and first["ok"]
                assert refused["method"] == METHOD and not refused["execution_started"]
                assert refused["status"] == "rate_limited"
                _assert_first_preserved(turn)
                if read_only:  # 无持久续行身份的只读交接不能自动领取后续读取。
                    assert rpc.read_retry is None
                    return
                assert rpc.read_retry is not None
                retry = rpc.read_retry.invocation
                assert retry["method"] == METHOD and retry["arguments"] == _arguments(2)
                assert retry["rpc_id"] == rpc.quota_stop_request and retry["rpc_id"] != parent
                assert "advance_reads" not in resumed_sdk_read_arguments(retry)["code"]
            archived = list((tmp_path / "first/output").glob("*.sdk.json"))
            assert len(archived) == 1 and json.loads(archived[0].read_text())["arguments"] == _arguments(1)
            # 只送回签名等待中的单条 SDK 请求，再由新一轮控制调用处理尚缺项。
            async with _bridge(tmp_path / "next", pipeline, context=turn.tool_context) as (rpc, _):
                await _dispatch(rpc, _publish(rpc, 2, retry["method"], retry["arguments"]))
                await rpc.flush_task_observations()
                pending = task_projection(turn.state.metadata["task"])["remaining_obligation_ids"]
                parent = _request(rpc, 3, pending)
                await _dispatch(rpc, parent)
                final = json.loads(_response(rpc, parent).read_text())["result"]["data"]["task"]
                assert final["declared_checks_verified"] and not final["remaining_obligation_ids"]
                assert attempts == [1, 2, 2, 3] and reads == [1, 2, 3]

    asyncio.run(run())


def test_backend_quota_after_execution_cannot_create_a_host_retry(tmp_path, monkeypatch):
    async def run():
        async with _task(monkeypatch, backend_quota=True) as (turn, reads):
            context = replace(turn.tool_context, continuation_binding=object())
            async with _bridge(tmp_path, turn.session.pipeline, context=context) as (rpc, _):
                parent = _request(rpc)
                await _dispatch(rpc, parent)
                result = json.loads(_response(rpc, parent).read_text())["result"]
                assert result["data"]["stop_reason"] == "read_failed"
                assert result["data"]["read_error"] == "rate_limited"
                assert reads == [1, 2] and rpc.read_retry is None and not rpc.stopping
                first, failed, control = rpc.calls
                assert first["ok"] and control["method"] == ADVANCE
                assert failed["method"] == METHOD and failed["execution_started"] and not failed["ok"]
                _assert_first_preserved(turn)

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["task_budget_exceeded", "active_time_budget_exceeded"])
def test_budget_rechecked_before_each_read_and_cannot_be_swallowed_by_parent(tmp_path, monkeypatch, reason):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            checked = []
            original = turn.tool_context.task_budget

            async def budget():
                checked.append(list(reads))
                if len(checked) == 2:
                    raise ToolPipelineError("本次额度用完", code=reason)
                assert original is not None
                await original()

            context = replace(turn.tool_context, task_budget=budget)
            async with _bridge(tmp_path, turn.session.pipeline, context=context) as (rpc, _):
                parent = _request(rpc)
                with pytest.raises(ToolPipelineError) as exc:
                    await _dispatch(rpc, parent)
                assert exc.value.code == reason
                assert checked == [[], [1]] and reads == [1]
                assert rpc.read_retry is None and not _response(rpc, parent).exists()
                assert [c["method"] for c in rpc.calls] == [METHOD]
                _assert_first_preserved(turn)

    asyncio.run(run())


def test_cancel_during_second_admission_stops_remaining_reads(tmp_path, monkeypatch):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            pipeline = turn.session.pipeline

            async def cancel_second(*, arguments, **kwargs):
                if arguments["season"] == 2:
                    turn.tool_context.cancellation.cancel()

            monkeypatch.setattr(pipeline.rate_limiter, "acquire", cancel_second)
            async with _bridge(tmp_path, pipeline, context=turn.tool_context) as (rpc, _):
                parent = _request(rpc)
                with pytest.raises(asyncio.CancelledError):
                    await _dispatch(rpc, parent)
                assert reads == [1] and rpc.read_retry is None
                assert not _response(rpc, parent).exists()
                _assert_first_preserved(turn)

    asyncio.run(run())


def test_concurrent_advance_cannot_duplicate_reads_or_change_first_checkpoint(tmp_path, monkeypatch):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            pipeline = turn.session.pipeline
            entered, release = asyncio.Event(), asyncio.Event()

            async def delayed(**kwargs):
                entered.set()
                await release.wait()

            monkeypatch.setattr(pipeline.rate_limiter, "acquire", delayed)
            async with _bridge(tmp_path, pipeline, context=turn.tool_context) as (rpc, _):
                first = _request(rpc)
                current = asyncio.create_task(_dispatch(rpc, first))
                try:
                    await asyncio.wait_for(entered.wait(), 2)
                    second = _request(rpc, 2)
                    await _dispatch(rpc, second)
                    assert json.loads(_response(rpc, second).read_text())["error"]["code"] == "task_busy"
                    assert not reads
                finally:
                    release.set()
                    await current
                result = json.loads(_response(rpc, first).read_text())["result"]
                assert result["data"]["task"]["declared_checks_verified"]
                assert reads == [1, 2, 3]

    asyncio.run(run())


def test_poll_defers_new_requests_until_the_advance_publishes_its_checkpoint(tmp_path, monkeypatch):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            pipeline = turn.session.pipeline
            entered, release = asyncio.Event(), asyncio.Event()

            async def delayed(**kwargs):
                entered.set()
                await release.wait()

            monkeypatch.setattr(pipeline.rate_limiter, "acquire", delayed)
            async with _bridge(tmp_path, pipeline, context=turn.tool_context) as (rpc, _):
                parent = _request(rpc)
                async with _controlled_poll(rpc) as next_scan:
                    try:
                        await asyncio.wait_for(entered.wait(), 2)
                        later = _publish(rpc, 2, "session.task", {})
                        await next_scan()
                        assert set(rpc.pending) == {parent} and later not in rpc.accepted
                    finally:
                        release.set()
                    await asyncio.gather(*rpc.pending.values())
                    await next_scan()
                    await asyncio.gather(*rpc.pending.values())
                assert reads == [1, 2, 3]
                final = json.loads(_response(rpc, later).read_text())["result"]["data"]["task"]
                assert final["declared_checks_verified"] and not final["remaining_obligation_ids"]

    asyncio.run(run())
