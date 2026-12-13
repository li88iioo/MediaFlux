"""复用批量基准的离线季表和宿主分发器，对照逐项续查与按证据分组续查。"""
import asyncio
import json
import os
import socket
from copy import deepcopy
from dataclasses import replace
from typing import Any

import pytest

from app.agent.errors import ToolPipelineError
from app.agent.kernel.sandbox import _SDKRequests
from app.agent.kernel.task_state import task_projection
from app.discovery.providers.tmdb import TMDBProvider
from app.discovery.registry import ProviderRegistry
from app.discovery.service import DiscoveryService
from tests.test_agent_task_materials import GOAL, close, observe, setup_turn
from tests.test_agent_task_scoped_acceptance import apply, command, observed
from tools import agent_batch_sdk as bench


def _obligations():
    checks = bench._obligations()
    identities = deepcopy(checks)
    for item in identities:
        item["id"] += "-id"
        item["description"] = "核对单集身份"
        item["acceptance"]["expected"] = [{"path": "/identity_complete", "equals": True}]
    return checks + identities


async def _resume(root, grouped):
    turn, service, writes = await setup_turn()
    host = bench._BatchHost(turn.session.pipeline, "resume")
    calls = []
    try:
        await service.revise_task(GOAL, ["只读"], _obligations(), source=GOAL)
        for step in (1, 2):
            host.turn = step
            path = root / str(step)
            (path / "run").mkdir(parents=True)
            rpc = _SDKRequests(replace(turn.tool_context, read_only=True), path, turn.session.pipeline)
            rpc.uid = os.getuid()
            try:
                if step == 1:
                    # 第一个脚本在读取正片后中断，宿主已保存回执，但没有提交检查点。
                    await host._dispatch(rpc, "media.episodes", **bench._arguments(1))
                    await rpc.flush_task_observations()
                    continue
                task = await host._dispatch(rpc, "session.task")
                assert task["status"] == "partial" and len(task["remaining_obligation_ids"]) == 4
                assert set(task["ready_read_evidence"]) == {"S01", "S01-id"}
                if grouped:
                    groups = task["pending_read_groups"]
                    assert groups == [{"state": "unread", "obligation_ids": ["S00", "S00-id"]}]
                    pending = [g["obligation_ids"][0] for g in groups if g["state"] == "unread"]
                else:
                    pending = task["remaining_obligation_ids"]
                items = {o["id"]: o["acceptance"] for o in task["obligations"]}
                for oid in pending:
                    await host._dispatch(rpc, "media.episodes", **items[oid]["arguments"])
                if grouped:
                    options = {"use_ready": True}
                else:
                    refreshed = await host._dispatch(rpc, "session.task")
                    options = {"read_evidence": refreshed["ready_read_evidence"]}
                saved = await host._dispatch(rpc, "session.checkpoint_task", evidence_ids=[], blockers=[], **options)
                assert saved["declared_checks_verified"] and not saved["goal_verified"]
                assert not saved["remaining_obligation_ids"]
                assert len({o["evidence_ids"][0] for o in saved["obligations"]}) == 2
            finally:
                calls.extend(rpc.calls)
                await rpc.close(archive=False)
        assert not writes and all(bench._matches_target(row) for row in host.observations)
        return ([row["arguments"]["season"] for row in host.observations if row["turn"] == 2],
                [c["method"] for c in calls if c["method"].startswith("session.")])
    finally:
        await close(turn)


def test_resume_real_sdk_uses_only_missing_season_and_one_checkpoint(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("离线复核不能联网")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    catalog = json.loads(bench.DEFAULT_FIXTURE.read_text(encoding="utf-8"))["catalog"]
    for grouped in (False, True):
        client: Any = bench._FrozenClient(catalog, "resume")
        service = DiscoveryService(registry=ProviderRegistry({"tmdb": TMDBProvider(client)}),
                                   cache_ttl_seconds=60, stale_ttl_seconds=60)
        monkeypatch.setattr("app.discovery.service.get_discovery_service", lambda: service)
        try:
            reads, controls = asyncio.run(_resume(tmp_path / str(grouped), grouped))
        finally:
            service.shutdown()
        assert reads == ([0] if grouped else [1, 0, 1, 0])
        assert controls == ["session.task"] * (1 if grouped else 2) + ["session.checkpoint_task"]


def test_only_current_stage_missing_reads_are_grouped_and_unequal_conditions_keep_separate_proofs():
    items = _obligations()
    items[2]["acceptance"]["expected"] = [{"path": "/total", "equals": 2}]
    goal = "核对季集清单"
    task = apply(None, command(None, "create", user_source=goal, source=goal, root_goal=goal,
                               constraints=[], obligations=items))
    task = apply(task, command(task, "stage", stage_id="regular", cursor=None, stages=[
        {"id": "regular", "description": "正片", "obligation_ids": ["S01", "S01-id"]},
        {"id": "extra", "description": "特别篇", "obligation_ids": ["S00", "S00-id"]},
    ]))
    assert task_projection(task)["pending_read_groups"] == [
        {"state": "unread", "obligation_ids": ["S01", "S01-id"]}]
    partial = {"ok": True, "status": "partial", "source_complete": False}
    task = observed(task, "media.episodes", bench._arguments(1), partial)
    assert task_projection(task)["pending_read_groups"] == [
        {"state": "unmet", "obligation_ids": ["S01", "S01-id"]}]
    task = observed(task, "media.episodes", bench._arguments(1), {
        "ok": True, "provider": "tmdb", "media_type": "tv", "source_complete": True, "season_number": 1,
        "tmdb_id": bench._TMDB_ID, "total": 2,
        "episodes": [{"season_number": 1, "episode_number": n, "id": n} for n in (1, 2)],
    })
    view = task_projection(task)
    assert set(view["ready_read_evidence"]) == {"S01-id"}
    assert view["pending_read_groups"] == [{"state": "unmet", "obligation_ids": ["S01"]}]
    cancelled = apply(task, command(task, "cancel", source=goal, user_source=goal))
    assert not task_projection(cancelled)["pending_read_groups"]
    assert not task_projection(cancelled)["ready_read_evidence"]


def test_use_ready_requires_opt_in_does_not_certify_generic_receipts_or_clear_unresolved_blockers():
    async def run():
        turn, service, writes = await setup_turn()
        try:
            await observe(turn, service)
            before = (await service.checkpoint_task([], []))["data"]["task"]
            assert before["remaining_obligation_ids"] == ["inventory", "followup"]
            invalid: list[dict[str, Any]] = [{"use_ready": "true"}, {"use_ready": 1},
                                             {"use_ready": True, "read_evidence": {}}]
            for args in invalid:
                with pytest.raises(ToolPipelineError, match="use_ready"):
                    await service.checkpoint_task([], [], **args)
            assert (await service.task())["data"]["task"]["revision"] == before["revision"]
            saved = (await service.checkpoint_task([], ["仍需用户选择"], use_ready=True))["data"]["task"]
            assert saved["status"] == "blocked" and saved["remaining_obligation_ids"] == ["followup"]
            assert saved["blockers"][0]["text"] == "仍需用户选择"
            assert not saved["pending_read_groups"] and not saved["ready_read_evidence"] and not writes
        finally:
            await close(turn)
    asyncio.run(run())
