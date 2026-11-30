"""Frozen approvals must not outlive a failed workspace result publication.

Use the real session, tool pipeline, task reducer and SQLite ticket/event stores.
The workspace adapter stands in for the child process, and the cloud provider
records writes locally; no confirmation cleanup or publication code is mocked.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.agent.confirmation import SQLiteConfirmationStore
from app.agent.kernel import task_state
from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.events import AgentEventType as E
from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.session import AgentSession
from app.agent.kernel.state_types import AgentInput
from app.agent.kernel.tool_calls import PreparedEffect, RUN_CODE_TOOL
from tests.support import isolated_test_database
from tests.test_agent_kernel_core import ScriptedModel


OWNER, SESSION = "approval-owner", "workspace-approval"
GOAL = "核对文件并准备改名，等待我确认。"
CHANGE = {"file_id": "source-file", "new_name": "Series - S01E01.mkv"}


def open_store():
    return SQLiteKernelStore(secret_provider=lambda: "unpublished-approval-test")


def answer_round():
    return [
        ModelEvent(ModelEventType.TEXT_DELTA, text="本轮结果以实际回执为准。"),
        ModelEvent(ModelEventType.FINISH, finish_reason="stop"),
    ]


def runtime(store, *, task_race="", writes=None):
    writes = [] if writes is None else writes
    plans, revised_tasks = [], []

    def write(arguments, _snapshot, _context):
        writes.append(dict(arguments))
        return {"ok": True, "status": "completed", "summary": "测试文件已改名"}

    cloud = KernelToolSpec(
        name="cloud.change", domain="cloud", description="准备文件改名",
        input_schema={"type": "object", "required": ["file_id", "new_name"],
                      "properties": {"file_id": {"type": "string"},
                                     "new_name": {"type": "string"}},
                      "additionalProperties": False},
        effect=ToolEffect.WRITE,
        prepare=lambda arguments, _context: PreparedEffect(
            preview={"summary": "将一集正片改为标准名称", "data": dict(arguments)},
            snapshot_fingerprint="source-file-before-rename",
        ),
        execute_confirmed=write,
    )

    async def workspace(arguments, context):
        prepared = await pipeline.prepare(cloud.name, CHANGE, context=context)
        assert prepared.effect_plan is not None
        plans.append(prepared.effect_plan)
        observation = None
        if task_race:
            task = context.current_task
            assert task is not None
            observation = task_state.observation_patch(
                task, owner=OWNER, session_id=SESSION, tool="cloud.info", call_id="source-read",
                observations=task_state.read_observations(task, "cloud.info", {"file_id": "source-file"},
                    {"ok": True, "status": "success", "summary": "已核对原文件"}),
            )
            assert observation is not None
            checkpoint = task_state.proposal(
                {"operation": "checkpoint", "evidence_ids": [], "blockers": []}, context,
            )
            if task_race == "before_checkpoint":
                # Advance the actual task before the outer result is reduced.
                assert context.task_control is not None
                revised_tasks.append(await context.task_control(checkpoint))
            else:
                # Another valid checkpoint wins in SQLite after the read snapshot.
                saved = await store.commit(context.lease, task_patch=checkpoint)
                revised_tasks.append(saved.metadata["task"])
        return replace(prepared, tool=workspace_tool, arguments=arguments,
                       outcome=replace(prepared.outcome, state_updates=()), task_patch=observation)

    workspace_tool = KernelToolSpec(
        name=RUN_CODE_TOOL, domain="agent", description="组合读取和改名预检",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effect=ToolEffect.READ, read=workspace, metadata={"parallel_read": False},
    )
    catalog = ToolCatalog([cloud, workspace_tool])
    pipeline = ToolPipeline(
        catalog=catalog, state_store=store, reference_store=store,
        effect_store=ConfirmationEffectPlanStore(SQLiteConfirmationStore()),
    )
    model = ScriptedModel([[
        ModelEvent(ModelEventType.TOOL_CALL_COMPLETED,
                   tool_call=ModelToolCall("workspace-call", RUN_CODE_TOOL, {})),
        ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls"),
    ], answer_round()])
    session = AgentSession(model=model, catalog=catalog, pipeline=pipeline,
                           state_store=store, journal=store, model_tools=[RUN_CODE_TOOL])
    return SimpleNamespace(store=store, session=session, plans=plans, writes=writes,
                           revised_tasks=revised_tasks)


@pytest.fixture
def store():
    with isolated_test_database("unpublished-approval.db"):
        yield open_store()


async def run(rig):
    return [event async for event in rig.session.run(AgentInput(
        owner=OWNER, session_id=SESSION, message=GOAL,
    ))]


async def assert_revoked(rig, events):
    assert len(rig.plans) == 1, "the test must reach a real frozen approval"
    plan = rig.plans[0]
    assert not any(event.type is E.EFFECT_APPROVAL_REQUIRED for event in events)
    assert rig.writes == []
    cold = runtime(open_store(), writes=rig.writes)
    saved = await cold.store.load(owner=OWNER, session_id=SESSION)
    assert saved.pending_effect_plan_id == ""
    assert await cold.session.pipeline.get_pending_plan(owner=OWNER, session_id=SESSION) is None
    assert cold.session.pipeline.effect_store.get_active_plan(
        owner=OWNER, session_id=SESSION, generation=plan.generation, plan_id=plan.plan_id,
    ) is None, "clearing the session pointer must also revoke the durable ticket"
    journal = await cold.store.list_events(owner=OWNER, session_id=SESSION)
    assert not any(row["type"] == E.EFFECT_APPROVAL_REQUIRED.value for row in journal)
    refused = [event async for event in cold.session.confirm(
        owner=OWNER, session_id=SESSION, plan_id=plan.plan_id,
    )]
    assert refused[-1].type is E.TURN_FAILED
    assert refused[-1].payload["code"] == "confirmation_invalid"
    assert rig.writes == []


@pytest.mark.parametrize("failure", ["result_checkpoint", "approval_journal"])
def test_workspace_storage_failure_revokes_undelivered_approval(store, monkeypatch, failure):
    async def exercise():
        rig = runtime(store)
        failed = []
        commit, append = store.commit, store.append_for_turn

        async def fail_checkpoint(lease, **kwargs):
            if not failed and any(row.get("effect_plan_id") for row in kwargs.get("conversation") or []):
                failed.append("result_checkpoint")
                raise sqlite3.OperationalError("fixture checkpoint storage unavailable")
            return await commit(lease, **kwargs)

        async def fail_journal(event, lease):
            if not failed and event.type is E.EFFECT_APPROVAL_REQUIRED:
                failed.append("approval_journal")
                raise sqlite3.OperationalError("fixture approval journal unavailable")
            return await append(event, lease)

        if failure == "result_checkpoint":
            monkeypatch.setattr(store, "commit", fail_checkpoint)
        else:
            monkeypatch.setattr(store, "append_for_turn", fail_journal)
        events = await run(rig)
        assert failed == [failure]
        assert any(event.type is E.TURN_FAILED for event in events)
        await assert_revoked(rig, events)

    asyncio.run(exercise())


@pytest.mark.parametrize("task_race", ["before_checkpoint", "at_checkpoint"])
def test_workspace_task_revision_conflict_revokes_undelivered_approval(store, task_race):
    async def exercise():
        lease, _ = await store.begin_turn(owner=OWNER, session_id=SESSION, request_id="seed-task")
        declaration = task_state.proposal({
            "operation": "create", "source": GOAL, "root_goal": GOAL,
            "constraints": ["写操作等待确认"],
            "obligations": [{"id": "source", "description": "核对源文件", "required": True,
                             "acceptance": {"kind": "observed_read", "criterion": "读取源文件属性"}}],
        }, SimpleNamespace(request_id="seed-task", user_source=GOAL, current_task=None))
        await store.commit(lease, task_patch=declaration)
        rig = runtime(store, task_race=task_race)
        events = await run(rig)
        assert len(rig.revised_tasks) == 1
        assert any(event.type is E.TOOL_FAILED and event.payload.get("code") == "task_conflict"
                   for event in events)
        saved = await open_store().load(owner=OWNER, session_id=SESSION)
        assert saved.metadata["task"] == rig.revised_tasks[0]
        assert saved.metadata["task"]["verified_facts"] == []
        await assert_revoked(rig, events)

    asyncio.run(exercise())


def test_approval_gate_failure_revokes_plan_before_execution_or_publication(store, monkeypatch):
    async def exercise():
        rig = runtime(store)
        checked = []

        async def unavailable(plan, *, context):
            assert (context.owner, context.session_id) == (OWNER, SESSION)
            checked.append(plan.plan_id)
            raise sqlite3.OperationalError("fixture trust lookup unavailable")

        # A failed authorization lookup grants no execution and publishes no card.
        monkeypatch.setattr(rig.session.pipeline.scoped_trust, "allows", unavailable)
        events = await run(rig)
        assert checked == [rig.plans[0].plan_id]
        await assert_revoked(rig, events)

    asyncio.run(exercise())


def test_published_approval_survives_later_terminal_journal_failure(store, monkeypatch):
    async def exercise():
        rig = runtime(store)
        append = store.append_for_turn
        failed = []

        async def fail_terminal(event, lease):
            if not failed and event.type is E.TURN_COMPLETED:
                failed.append(event.type)
                raise sqlite3.OperationalError("fixture terminal journal unavailable")
            return await append(event, lease)

        monkeypatch.setattr(store, "append_for_turn", fail_terminal)
        events = await run(rig)
        assert failed == [E.TURN_COMPLETED]
        approvals = [event for event in events if event.type is E.EFFECT_APPROVAL_REQUIRED]
        assert len(approvals) == 1
        assert any(event.type is E.TURN_FAILED for event in events)
        assert rig.writes == []

        cold = runtime(open_store(), writes=rig.writes)
        pending = await cold.session.pipeline.get_pending_plan(owner=OWNER, session_id=SESSION)
        assert pending is not None and pending.plan_id == approvals[0].payload["plan"]["plan_id"]
        assert dict(pending.arguments) == CHANGE
        cold.session.model = ScriptedModel([answer_round()])
        confirmed = [event async for event in cold.session.confirm(
            owner=OWNER, session_id=SESSION, plan_id=pending.plan_id,
        )]
        assert sum(event.type is E.EFFECT_COMPLETED for event in confirmed) == 1
        assert rig.writes == [CHANGE]
        assert await cold.session.pipeline.get_pending_plan(owner=OWNER, session_id=SESSION) is None

    asyncio.run(exercise())
