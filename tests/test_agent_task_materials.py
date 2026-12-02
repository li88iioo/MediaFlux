"""Reuse real result snapshots, and invalidate cursors/materials after change."""
import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.references import InMemoryReferenceStore
from app.agent.kernel.session import AgentSession
from app.agent.kernel.session_service import SessionService
from app.agent.kernel.state import InMemorySessionStateStore
from app.agent.kernel.state_types import AgentInput
from app.agent.kernel.task_evidence import normalized_arguments
from app.agent.kernel.task_state import observation_patch, read_observations, task_projection
from app.agent.kernel.task_workflow import attach_snapshot
from app.agent.kernel.tool_calls import PreparedEffect
from app.agent.kernel.turn import AgentTurn
from tests.test_agent_kernel_core import ScriptedModel


GOAL = "核对指定目录并改名，保留其他文件"
FILES = [{"file_id": "ep1", "name": "Kiva - S01E01.mkv", "parent_id": "season"}]
ARGS = {"parent_id": "season"}


def obligations():
    return [{"id": "inventory", "description": "核对指定正片文件", "required": True,
             "acceptance": {"kind": "file_manifest", "method": "cloud.list", "arguments": ARGS,
                            "files": deepcopy(FILES), "exact": True}},
            {"id": "followup", "description": "核对后续执行", "required": True,
             "acceptance": {"kind": "observed_read", "criterion": "取得后续回执"}}]


async def setup_turn(*, write_status="completed"):
    writes = []

    def execute(arguments, fingerprint, context):
        writes.append(context.active_effect_plan.plan_id)
        return {"ok": True, "status": write_status, "summary": "宿主执行回执"}

    tool = KernelToolSpec(name="cloud.change", domain="cloud", description="离线测试改名",
        effect=ToolEffect.WRITE, input_schema={"type": "object", "properties": {
            "operations": {"type": "array", "items": {"type": "object"}}, "trigger_strm": {"type": "boolean"}},
            "required": ["operations", "trigger_strm"], "additionalProperties": False},
        prepare=lambda args, context: PreparedEffect(preview={"summary": "冻结预览"}, snapshot_fingerprint="snapshot"),
        execute_confirmed=execute)
    store = InMemorySessionStateStore()
    catalog = ToolCatalog([tool])
    pipeline = ToolPipeline(catalog=catalog, state_store=store)
    session = AgentSession(model=ScriptedModel([]), catalog=catalog, pipeline=pipeline, state_store=store)
    turn = AgentTurn(session, AgentInput(message=GOAL, owner="materials-owner", session_id="materials"), asyncio.Queue())
    turn.measurement = turn.scope.enter_context(session.metrics.measure(channel="api", request_id=turn.agent_input.request_id))
    await turn.admit()
    turn.prepare_context()
    service = SessionService(pipeline, turn.tool_context)
    await service.start_task(GOAL, [], obligations(), source=GOAL)
    await service.task_stage("inventory", stages=[
        {"id": "inventory", "description": "盘点", "obligation_ids": ["inventory"]},
        {"id": "followup", "description": "执行后核对", "obligation_ids": ["followup"]},
    ], cursor={"next_index": 0})
    return turn, service, writes


async def observe(turn, service, *, args=None, partial=False, name=None):
    args = ARGS if args is None else args
    files = deepcopy(FILES)
    if name:
        files[0]["name"] = name
    result = {"ok": True, "status": "partial" if partial else "success", "items": files,
              "partial": partial, "has_more": partial, "scan_complete": not partial}
    task = turn.state.metadata["task"]
    raw = read_observations(task, "cloud.list", normalized_arguments("cloud.list", args), result)
    captured = await attach_snapshot(raw, executor=turn.session.pipeline, context=turn.tool_context, result=result)
    patch = observation_patch(task, owner=turn.agent_input.owner, session_id=turn.agent_input.session_id,
                              tool="cloud.list", call_id="actual-read", observations=captured)
    await turn.control_task(patch)
    service.context = turn.tool_context
    return turn.state.metadata["task"]["verified_facts"][-1]


async def close(turn):
    turn.scope.close()
    turn.execution_scope.close()
    await turn.session.coordinator.finish(turn.lease, turn.token)


def test_saved_material_survives_new_service_without_query_and_stages_follow_real_evidence():
    async def run():
        turn, service, _ = await setup_turn()
        try:
            fact = await observe(turn, service)
            saved = await service.remember_material("inventory", fact["evidence_id"])
            material = saved["data"]["task"]["workflow"]["materials"][0]
            assert material["reusable"] is True
            await service.task_stage("inventory", cursor={"next_index": 1})
            await service.checkpoint_task([], [], read_evidence={"inventory": fact["evidence_id"]})
            restored = SessionService(turn.session.pipeline, turn.tool_context)
            task = (await restored.task())["data"]["task"]
            assert task["workflow"]["current_stage"] == "followup"
            assert task["workflow"]["cursor"] == {}
            assert task["remaining_obligation_ids"] == ["followup"]
            body = await restored.result(material["result_handle"])
            assert body["data"]["items"] == FILES
            assert task["workflow"]["materials"][0]["reusable"] is True
            assert isinstance(turn.session.model, ScriptedModel)
            assert turn.session.model.requests == []
        finally:
            await close(turn)
    asyncio.run(run())


@pytest.mark.parametrize("partial", [False, True])
def test_new_snapshot_invalidates_old_material_and_cursor(partial):
    async def run():
        turn, service, _ = await setup_turn()
        try:
            old = await observe(turn, service)
            await service.remember_material("inventory", old["evidence_id"])
            await service.task_stage("inventory", cursor={"next_index": 48})
            await observe(turn, service, partial=partial, name="changed.mkv")
            task = (await service.task())["data"]["task"]
            assert task["workflow"]["materials"][0]["status"] == "superseded"
            assert task["workflow"]["materials"][0]["reusable"] is False
            assert task["workflow"]["cursor"] == {}
            with pytest.raises(Exception, match="superseded"):
                await service.remember_material("revive", old["evidence_id"])
        finally:
            await close(turn)
    asyncio.run(run())


@pytest.mark.parametrize("status", ["completed", "partial", "unknown"])
def test_real_frozen_write_receipt_invalidates_old_material_then_fresh_read_can_be_saved(status):
    async def run():
        turn, service, writes = await setup_turn(write_status=status)
        try:
            old = await observe(turn, service)
            await service.remember_material("inventory", old["evidence_id"])
            prepared = await turn.session.pipeline.prepare("cloud.change", {
                "operations": [{"op": "rename", "file_id": "ep1", "new_name": "new.mkv"}],
                "trigger_strm": False}, context=turn.tool_context)
            assert prepared.effect_plan is not None
            result = await turn.session.pipeline.execute_confirmed(prepared.effect_plan.plan_id, context=turn.tool_context)
            assert result.outcome.public_content["status"] == status
            assert writes == [prepared.effect_plan.plan_id]
            task = (await service.task())["data"]["task"]
            assert task["workflow"]["materials"][0]["status"] == "write_invalidated"
            assert task["workflow"]["materials"][0]["reusable"] is False
            with pytest.raises(Exception, match="complete unexpired"):
                await service.remember_material("revive", old["evidence_id"])
            new = await observe(turn, service, name="new.mkv")
            saved = await service.remember_material("inventory", new["evidence_id"])
            assert saved["data"]["task"]["workflow"]["materials"][0]["reusable"] is True
        finally:
            await close(turn)
    asyncio.run(run())


def test_scope_change_revision_and_missing_parts_do_not_reuse_material():
    async def run():
        turn, service, _ = await setup_turn()
        try:
            old = await observe(turn, service)
            await service.remember_material("inventory", old["evidence_id"])
            await service.task_stage("inventory", cursor={"next_index": 48})
            new = await observe(turn, service, args={"parent_id": "different"})
            saved = await service.remember_material("inventory", new["evidence_id"])
            assert saved["data"]["task"]["workflow"]["cursor"] == {}
            refs = turn.session.pipeline.reference_store
            assert isinstance(refs, InMemoryReferenceStore)
            manifest = await refs.resolve(new["snapshot"]["handle"], owner=turn.agent_input.owner,
                session_id=turn.agent_input.session_id, expected_kind="tool_result")
            refs._records.pop(manifest["parts"][0])
            task = (await service.task())["data"]["task"]
            assert task["workflow"]["materials"][0]["status"] == "unavailable"
            updated = await service.revise_task(GOAL, [], obligations(), source=GOAL)
            assert "workflow" not in updated["data"]["task"]
        finally:
            await close(turn)
    asyncio.run(run())


def test_kiva_49_operations_and_48_manifest_fit_existing_task_capacity():
    from app.agent.kernel.task_state import proposal, reduce_task
    path = "/动漫/" + "[Neo·BiO][假面骑士Kiva][01-48TV全集+特别篇+剧场版][1080P][BDRip][HEVC-10bit][中日双语][FLAC][MKV][Rev]" * 3
    operations = [{"op": "create_directory", "parent_path": path, "name": "Season 01"}]
    files = []
    for episode in range(1, 49):
        name = f"假面骑士Kiva - S01E{episode:02d}.mkv"
        operations.append({"op": "relocate", "file_id": f"source-{episode}", "target_path": path + "/Season 01", "new_name": name})
        files.append({"file_id": f"source-{episode}", "name": name, "parent_id": "season-target"})
    args = {"operation": "create", "root_goal": GOAL, "source": GOAL, "constraints": [], "obligations": [
        {"id": "write", "description": "冻结改名已完成", "required": True,
         "acceptance": {"kind": "effect_completed", "method": "cloud.change", "arguments": {"operations": operations}}},
        {"id": "files", "description": "48集逐ID回读", "required": True,
         "acceptance": {"kind": "file_manifest", "method": "cloud.list", "arguments": {"parent_id": "season-target"},
                        "files": files, "exact": True}},
    ]}
    assert len(json.dumps(operations, ensure_ascii=False).encode()) > 16 * 1024
    patch = proposal(args, SimpleNamespace(request_id="kiva", user_source=GOAL, current_task=None))
    task = reduce_task(None, patch, owner="kiva", session_id="kiva")
    assert len(json.dumps(task, ensure_ascii=False, separators=(",", ":")).encode()) < 16 * 1024
    assert "arguments" not in task["obligations"][0]["acceptance"]
    assert task["obligations"][0]["acceptance"]["binding_source"] == "host_normalized_sdk_arguments"
    assert task_projection(task)["goal_verified"] is False
