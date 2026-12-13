"""Reuse real result snapshots, and invalidate cursors/materials after change."""
import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.errors import ToolPipelineError
from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.references import InMemoryReferenceStore
from app.agent.kernel.session import AgentSession
from app.agent.kernel.session_service import SessionService
from app.agent.kernel.state import InMemorySessionStateStore
from app.agent.kernel.state_types import AgentInput, StalePublicationError
from app.agent.kernel.task_evidence import normalized_arguments
from app.agent.kernel.task_state import observation_patch, read_observations, task_projection, validate_proposal
from app.agent.kernel.task_workflow import attach_snapshot, validate_workflow
from app.agent.kernel.tool_calls import PreparedEffect
from app.agent.kernel.turn import AgentTurn
from tests.test_agent_kernel_core import ScriptedModel


GOAL = "核对指定目录并改名，保留其他文件"
FILES = [{"file_id": "ep1", "name": "Kiva - S01E01.mkv", "parent_id": "season"}]
ARGS = {"parent_id": "season"}


@pytest.mark.parametrize("changes", [
    {"stage_id": True},
    {"stage_id": " "},
    {"stage_id": "x" * 65},
    {"stage_id": "inventory\x00"},
    {"stage_id": "password=fixture-secret-value"},
    {"stages": ()},
    {"stages": []},
    {"stages": [{"id": "inventory", "description": "盘点", "obligation_ids": ["inventory", "inventory"]}]},
    {"stages": [{"id": "inventory", "description": "盘点", "obligation_ids": ["inventory"], "authorized": True}]},
    {"cursor": {"password": "fixture-secret-value"}},
])
def test_workflow_and_task_entry_share_strict_bounded_credential_safe_validation(changes):
    value = {"operation": "stage", "stage_id": "inventory", "stages": [
        {"id": "inventory", "description": "盘点", "obligation_ids": ["inventory"]},
    ], "cursor": {}}
    value.update(changes)
    with pytest.raises(ValueError):
        validate_proposal(value)
    with pytest.raises(ValueError):
        validate_workflow("stage", value)


def test_workflow_retains_valid_user_multiline_text_without_coercion():
    value = {"operation": "stage", "stage_id": "inventory", "stages": [
        {"id": "inventory", "description": "盘点目录\n保留\t原文", "obligation_ids": ["inventory"]},
    ], "cursor": {"next_index": 0}}
    assert validate_proposal(value) == value
    validate_workflow("stage", value)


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


async def observe(turn, service, *, args=None, partial=False, name=None, capture_snapshot=True):
    args = ARGS if args is None else args
    files = deepcopy(FILES)
    if name:
        files[0]["name"] = name
    result = {"ok": True, "status": "partial" if partial else "success", "items": files,
              "partial": partial, "has_more": partial, "scan_complete": not partial}
    task = turn.state.metadata["task"]
    raw = read_observations(task, "cloud.list", normalized_arguments("cloud.list", args), result)
    # 兼容历史 read-v2 已有 proofs、未保存快照的回执。
    captured = (await attach_snapshot(raw, executor=turn.session.pipeline, context=turn.tool_context, result=result)
                if capture_snapshot else raw)
    patch = observation_patch(task, owner=turn.agent_input.owner, session_id=turn.agent_input.session_id,
                              tool="cloud.list", call_id="actual-read", observations=captured)
    await turn.control_task(patch)
    service.context = turn.tool_context
    return turn.state.metadata["task"]["verified_facts"][-1]


async def close(turn):
    turn.scope.close()
    turn.execution_scope.close()
    await turn.session.coordinator.finish(turn.lease, turn.token)


def test_snapshot_storage_failure_preserves_read_and_next_observation(monkeypatch):
    async def run():
        turn, service, _ = await setup_turn()
        try:
            with monkeypatch.context() as patch:
                patch.setattr(turn.session.pipeline, "save_result", AsyncMock(side_effect=ValueError("capacity")))
                unavailable = await observe(turn, service)
            assert unavailable["proofs"] == [] and "snapshot" not in unavailable
            assert unavailable["status"] == "success"
            assert (await service.checkpoint_task(
                [], [], read_evidence={"followup": unavailable["evidence_id"]},
            ))["data"]["task"]["remaining_obligation_ids"] == ["inventory"]
            fresh = await observe(turn, service)
            saved = await service.remember_material("inventory", fresh["evidence_id"])
            assert saved["data"]["task"]["workflow"]["materials"][0]["reusable"]
        finally:
            await close(turn)
    asyncio.run(run())


def test_uncheckpointed_season_proofs_survive_exploratory_reads_within_capacity():
    from tests.test_agent_task_scoped_acceptance import apply, command, observed

    goal = "核对特别篇和四季的逐集身份"
    checks = [{
        "id": f"S{n:02d}", "description": "核验完整季表", "required": True,
        "acceptance": {"kind": "scoped_read", "method": "media.episodes",
                       "arguments": {"tmdb_id": "123", "season": n},
                       "expected": [{"path": "/identity_complete", "equals": True}]},
    } for n in range(5)]
    task = apply(None, command(None, "create", user_source=goal, source=goal, root_goal=goal,
                               constraints=[], obligations=checks))
    for season in range(5):
        task = observed(task, "media.episodes", {"tmdb_id": "123", "season": season}, {
            "ok": True, "status": "success", "provider": "tmdb", "media_type": "tv", "tmdb_id": "123",
            "source_complete": True, "identity_complete": True, "season_number": season, "total": 1,
            "episodes": [{"episode_number": 1, "season_number": season, "id": season + 1}],
        })
    ready = task_projection(task)["ready_read_evidence"]
    assert set(ready) == {check["id"] for check in checks}
    for index in range(32):
        task = observed(task, "cloud.info", {"file_id": str(123 + index)},
                        {"ok": True, "status": "success", "item": {"name": str(index)}})
        assert len(task["verified_facts"]) <= 32
        assert len(json.dumps(task, ensure_ascii=False, separators=(",", ":")).encode()) <= 16 * 1024
    assert task["status"] == "partial"
    assert task_projection(task)["ready_read_evidence"] == ready
    done = apply(task, command(task, "checkpoint", evidence_ids=[], blockers=[], read_evidence=ready))
    assert done["status"] == "complete"
    assert task_projection(done)["declared_checks_verified"] is True


@pytest.mark.parametrize("capture_snapshot", [True, False])
@pytest.mark.parametrize("extra_reads", [0, 32])
def test_older_manifest_cannot_be_linked_after_conflict_even_if_newer_receipt_evicted(capture_snapshot, extra_reads):
    async def run():
        turn, service, _ = await setup_turn()
        try:
            old = await observe(turn, service, capture_snapshot=capture_snapshot)
            old_id = old["evidence_id"]
            assert ("snapshot" in old) == capture_snapshot
            assert task_projection(turn.state.metadata["task"])["ready_read_evidence"] == {"inventory": old_id}
            # 通用回执保留旧事实，但不能用它覆盖新目录的冲突。
            await service.checkpoint_task([], [], read_evidence={"followup": old_id})
            newer = await observe(turn, service, name="changed.mkv")
            for index in range(extra_reads):
                await observe(turn, service, args={"parent_id": f"other-{index}"})
            task = (await service.task())["data"]["task"]
            retained = {fact["evidence_id"] for fact in task["verified_facts"]}
            assert old_id in retained
            assert (newer["evidence_id"] in retained) == (extra_reads == 0)
            assert task["ready_read_evidence"] == {}
            with pytest.raises(ToolPipelineError, match="actual READ evidence"):
                await service.checkpoint_task([], [], read_evidence={"inventory": old_id})
            assert (await service.task())["data"]["task"]["remaining_obligation_ids"] == ["inventory"]
            fresh = await observe(turn, service)
            done = await service.checkpoint_task([], [], read_evidence={"inventory": fresh["evidence_id"]})
            assert done["data"]["task"]["status"] == "complete"
        finally:
            await close(turn)
    asyncio.run(run())


def test_eviction_cannot_reactivate_material_pinned_by_a_read_receipt(monkeypatch):
    async def run():
        turn, service, _ = await setup_turn()
        try:
            old = await observe(turn, service)
            await service.remember_material("inventory", old["evidence_id"])
            await service.checkpoint_task([], [], read_evidence={"followup": old["evidence_id"]})
            with monkeypatch.context() as patch:
                patch.setattr(turn.session.pipeline, "save_result", AsyncMock(side_effect=ValueError("capacity")))
                latest = await observe(turn, service)
            for index in range(32):
                await observe(turn, service, args={"parent_id": f"other-directory-{index}"})
            task = (await service.task())["data"]["task"]
            evidence = {fact["evidence_id"] for fact in task["verified_facts"]}
            assert old["evidence_id"] in evidence and latest["evidence_id"] not in evidence
            [material] = task["workflow"]["materials"]
            assert (material["status"], material["reusable"]) == ("superseded", False)
            with pytest.raises(Exception, match="superseded"):
                await service.remember_material("revive", old["evidence_id"])
            fresh = await observe(turn, service)
            saved = await service.remember_material("inventory", fresh["evidence_id"])
            assert saved["data"]["task"]["workflow"]["materials"][0]["reusable"]
        finally:
            await close(turn)
    asyncio.run(run())


@pytest.mark.parametrize("revoked", [False, True])
def test_direct_read_degrades_only_optional_snapshot_errors(monkeypatch, revoked):
    async def run():
        turn, _, _ = await setup_turn()
        pipeline = turn.session.pipeline
        context = turn.tool_context
        scope = {"owner": context.owner, "session_id": context.session_id}
        calls = []
        result = {"ok": True, "status": "success", "summary": "已取得目录结果",
                  "data": {"items": FILES, "detail": "目录记录" * 15000}}

        def read(arguments, context):
            calls.append(arguments)
            return deepcopy(result)

        pipeline.catalog.register(KernelToolSpec(
            name="cloud.list", domain="cloud", description="只读列目录", effect=ToolEffect.READ,
            input_schema={"type": "object", "properties": {"parent_id": {"type": "string"}},
                          "required": ["parent_id"], "additionalProperties": False},
            read=read,
        ))
        save_result = pipeline.save_result
        attempts = []

        async def save(content, context):
            attempts.append(content)
            if len(attempts) == 1 or not revoked:
                raise ValueError("capacity")
            await turn.session.state_store.begin_turn(
                owner=context.owner, session_id=context.session_id, request_id="new-request",
            )
            return await save_result(content, context)

        monkeypatch.setattr(pipeline, "save_result", save)
        try:
            if revoked:
                with pytest.raises(StalePublicationError):
                    await pipeline.execute("cloud.list", ARGS, context=context)
            else:
                prior = await turn.session.state_store.load(**scope)
                response = await pipeline.execute("cloud.list", ARGS, context=context)
                for payload in (response.outcome.public_content, json.loads(response.outcome.model_content)):
                    assert payload["ok"] is True and payload["status"] == "success"
                    assert payload["truncated"]
                    assert not {"result_handle", "read_method", "read_tool"} & payload.keys()
                assert response.task_patch is not None
                observation, = response.task_patch.payload["observations"].values()
                assert observation["status"] == "success" and "snapshot" not in observation
                state = await turn.session.state_store.load(**scope)
                assert state.recent_refs == prior.recent_refs
            assert calls == [ARGS] and len(attempts) == 2
        finally:
            await close(turn)
    asyncio.run(run())


def test_saved_material_survives_new_service_without_query_and_stages_follow_real_evidence(monkeypatch):
    async def run():
        turn, service, _ = await setup_turn()
        try:
            # 宿主随机颁发的 24 字符 ID 也可能碰巧与敏感文本前缀相同。
            eid = "hf_" + "a" * 21
            with monkeypatch.context() as patch:
                patch.setattr("app.agent.kernel.task_state.secrets", SimpleNamespace(token_urlsafe=lambda _: eid))
                fact = await observe(turn, service)
            assert fact["evidence_id"] == eid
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
            assert not task["ready_read_evidence"]
            assert task["pending_read_groups"] == [{"state": "unread", "obligation_ids": ["inventory"]}]
            unchanged = await service.checkpoint_task([], [], use_ready=True)
            assert "inventory" in unchanged["data"]["task"]["remaining_obligation_ids"]
            with pytest.raises(Exception, match="complete unexpired"):
                await service.remember_material("revive", old["evidence_id"])
            new = await observe(turn, service, name="new.mkv")
            saved = await service.remember_material("inventory", new["evidence_id"])
            assert saved["data"]["task"]["pending_read_groups"] == [
                {"state": "unmet", "obligation_ids": ["inventory"]}]
            assert saved["data"]["task"]["workflow"]["materials"][0]["reusable"] is True
        finally:
            await close(turn)
    asyncio.run(run())


@pytest.mark.parametrize("status", ["completed", "partial", "unknown"])
def test_frozen_write_keeps_task_without_snapshots_or_materials_unchanged(status):
    async def run():
        turn, service, writes = await setup_turn(write_status=status)
        try:
            await service.task_stage("inventory", cursor={})
            before = deepcopy(turn.state.metadata["task"])
            prepared = await turn.session.pipeline.prepare("cloud.change", {
                "operations": [{"op": "rename", "file_id": "ep1", "new_name": "new.mkv"}],
                "trigger_strm": False}, context=turn.tool_context)
            assert prepared.effect_plan is not None
            await turn.session.pipeline.execute_confirmed(prepared.effect_plan.plan_id, context=turn.tool_context)
            assert writes == [prepared.effect_plan.plan_id]
            assert turn.state.metadata["task"] == before
        finally:
            await close(turn)
    asyncio.run(run())


@pytest.mark.parametrize("read_timing", ["stored", "pending", "inflight", "prepare", "snapshot"])
def test_sdk_write_then_read_preserves_new_snapshot_without_stale_task_cas(tmp_path, monkeypatch, read_timing):
    import os
    import threading
    from dataclasses import replace
    from app.agent.kernel import sandbox

    async def run():
        turn, service, writes = await setup_turn()
        rpc = None
        inflight = None
        started, release = threading.Event(), threading.Event()
        try:
            if read_timing in {"inflight", "prepare", "snapshot"}:
                await service.task_stage("inventory", cursor={})
            else:
                old = await observe(turn, service)
                await service.remember_material("inventory", old["evidence_id"])
            write_tool = turn.session.catalog.get("cloud.change")
            async def prepare(arguments, context):
                if read_timing == "prepare":
                    release.set()
                    assert inflight is not None
                    await inflight
                assert write_tool.prepare is not None
                return write_tool.prepare(arguments, context)
            catalog = ToolCatalog([replace(write_tool, prepare=prepare, metadata={"confirmation_required": False})])
            turn.session.catalog = turn.session.pipeline.catalog = catalog
            monkeypatch.setitem(sandbox.METHODS, "cloud.change", lambda operations, trigger_strm: None)
            def listing(parent_id):
                name = "new.mkv" if writes else FILES[0]["name"]
                if read_timing in {"inflight", "prepare"} and not writes:
                    started.set()
                    assert release.wait(3), "未释放写前已发起的只读请求"
                return {"ok": True, "status": "success", "summary": "离线宿主目录结果", "items": [
                    {**FILES[0], "parent_id": parent_id, "name": name}]}
            monkeypatch.setitem(sandbox.METHODS, "cloud.list", listing)
            save_result = turn.session.pipeline.save_result
            async def paused_snapshot(content, context):
                if read_timing == "snapshot" and "离线宿主目录结果" in content and not writes:
                    started.set()
                    assert await asyncio.to_thread(release.wait, 3), "未释放写前结果快照保存"
                return await save_result(content, context)
            monkeypatch.setattr(turn.session.pipeline, "save_result", paused_snapshot)
            (tmp_path / "run").mkdir()
            (tmp_path / "output").mkdir()
            rpc = sandbox._SDKRequests(turn.tool_context, tmp_path, turn.session.pipeline)
            rpc.uid = os.geteuid()

            async def dispatch(name, method, arguments):
                (tmp_path / "run/mf-requests" / name).write_text(json.dumps({"method": method, "arguments": arguments}))
                await rpc.dispatch(name)
                reply = json.loads((tmp_path / "run/mf-responses" / name).read_text())
                assert "error" not in reply, reply
                return reply

            if read_timing == "pending":
                await dispatch("before", "cloud.list", ARGS)
            elif read_timing in {"inflight", "prepare", "snapshot"}:
                inflight = asyncio.create_task(dispatch("before", "cloud.list", ARGS))
                assert await asyncio.to_thread(started.wait, 3)
            await dispatch("write", "cloud.change", {"operations": [
                {"op": "rename", "file_id": "ep1", "new_name": "new.mkv"}], "trigger_strm": False})
            assert len(writes) == 1
            if inflight is not None:
                release.set()
                await inflight
                prior = await rpc.session_call("task", {})
                if read_timing == "prepare":
                    old_fact = prior["data"]["task"]["verified_facts"][-1]
                    with pytest.raises(Exception, match="complete unexpired"):
                        await rpc.session_call("remember_material", {"key": "stale", "evidence_id": old_fact["evidence_id"]})
                else:
                    assert prior["data"]["task"]["verified_facts"] == [], "写前在途读取不能变成写后有效材料"
            await dispatch("after", "cloud.list", ARGS)
            view = await rpc.session_call("task", {})
            task = view["data"]["task"]
            fact = task["verified_facts"][-1]
            saved = await rpc.session_call("remember_material", {"key": "inventory", "evidence_id": fact["evidence_id"]})
            material = saved["data"]["task"]["workflow"]["materials"][0]
            assert material["reusable"] is True
            body = await rpc.session_call("result", {"handle": material["result_handle"]})
            assert body["data"]["items"][0]["name"] == "new.mkv"
        finally:
            release.set()
            if inflight is not None:
                await asyncio.gather(inflight, return_exceptions=True)
            if rpc is not None:
                assert await rpc.close() is None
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
    from app.agent.kernel.bootstrap import build_tool_catalog
    patch = proposal(args, SimpleNamespace(request_id="kiva", user_source=GOAL, current_task=None), catalog=build_tool_catalog())
    task = reduce_task(None, patch, owner="kiva", session_id="kiva")
    assert len(json.dumps(task, ensure_ascii=False, separators=(",", ":")).encode()) < 16 * 1024
    assert "arguments" not in task["obligations"][0]["acceptance"]
    assert task["obligations"][0]["acceptance"]["binding_source"] == "host_validated_tool_arguments"
    assert task_projection(task)["goal_verified"] is False
