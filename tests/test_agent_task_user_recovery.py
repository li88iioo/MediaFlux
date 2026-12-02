"""User recovery is bounded, audited and free of model calls when blocked."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.agent.kernel.capabilities import ToolCatalog
from app.agent.kernel.continuation import _ContinuationAction
from app.agent.kernel.model import ModelEvent, ModelEventType
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.session import AgentSession, SessionLimits
from app.agent.kernel.state import InMemorySessionStateStore
from app.agent.kernel.state_types import AgentInput, StateUpdate
from app.agent.kernel.task_state import identity, observation_patch, proposal, read_observations
from tests.test_agent_kernel_core import ScriptedModel, collect

OWNER, SID = "recovery-owner", "recovery-session"


def reply():
    return [ModelEvent(ModelEventType.TEXT_DELTA, text="已从原任务检查点继续，目标仍需核验。"),
            ModelEvent(ModelEventType.FINISH, finish_reason="stop")]


async def fixture(*, exhausted=True, lazy=False):
    store = InMemorySessionStateStore()
    catalog = ToolCatalog([])
    pipeline = ToolPipeline(catalog=catalog, state_store=store)
    model = ScriptedModel([reply(), reply(), reply()])
    factory_calls = []

    def factory():
        factory_calls.append(True)
        return model

    limits = SessionLimits(max_model_rounds=1)
    session = AgentSession(model=None if lazy else model, model_factory=factory if lazy else None,
        catalog=catalog, pipeline=pipeline, state_store=store, limits=limits,
        model_selector=(lambda _input, _model: "") if lazy else None)
    session.continuation_binding = SimpleNamespace()
    lease, _ = await store.begin_turn(owner=OWNER, session_id=SID, request_id="seed")
    arguments = {"operation": "create", "root_goal": "核对目录", "source": "核对目录", "constraints": [],
        "obligations": [{"id": "files", "description": "检查目录", "required": True,
                         "acceptance": {"kind": "observed_read", "criterion": "取得目录回执"}}]}
    budget = limits.budget()
    budget.update(model_spent=1 if exhausted else 0)
    state = await store.commit(lease, task_patch=proposal(arguments, SimpleNamespace(
        request_id="seed", user_source="核对目录", current_task=None)), updates=(
            _ContinuationAction("", {"operation": "seed", "budget": budget}, binding=session.continuation_binding),))
    task = state.metadata["task"]
    state = await store.commit(lease, task_patch=observation_patch(task, owner=OWNER, session_id=SID,
        tool="cloud.info", call_id="real-read", observations=read_observations(task, "cloud.info", {"file_id": "file"},
            {"ok": True, "status": "success", "summary": "真实只读回执"})), updates=(
                StateUpdate("metadata.task_focus", {"task_id": task["task_id"], "epoch": task["epoch"], "request_id": "seed"}),))
    return session, model, state, factory_calls


@pytest.mark.parametrize("message", ["继续", "继续任务", "继续原任务", "continue"])
def test_exhausted_bare_resume_stops_before_model_or_factory(message):
    async def run():
        session, model, before, factory_calls = await fixture(lazy=True)
        events = await collect(session.run(AgentInput(message=message, owner=OWNER, session_id=SID)))
        assert model.requests == [] and factory_calls == []
        terminal = events[-1].payload
        assert terminal["finish_reason"] == "task_budget_exceeded"
        assert terminal["model_calls"] == 0 and terminal["task_recovery"]["grant"]["available"] is True
        after = await session.state_store.load(owner=OWNER, session_id=SID)
        assert after.metadata["task"] == before.metadata["task"]
        assert after.metadata["read_wait"]["budget"] == before.metadata["read_wait"]["budget"]
    asyncio.run(run())


def test_new_topic_still_has_ordinary_turn_budget():
    async def run():
        session, model, before, _ = await fixture()
        events = await collect(session.run(AgentInput(message="解释一下季号和集号", owner=OWNER, session_id=SID)))
        assert len(model.requests) == 1
        assert events[-1].payload["finish_reason"] == "stop"
        after = await session.state_store.load(owner=OWNER, session_id=SID)
        assert after.metadata["read_wait"]["budget"] == before.metadata["read_wait"]["budget"]
    asyncio.run(run())


def test_unexhausted_text_continuation_selects_task_budget_only_when_work_starts():
    async def run():
        session, model, before, _ = await fixture(exhausted=False)
        events = await collect(session.run(AgentInput(message="继续", owner=OWNER, session_id=SID)))
        assert len(model.requests) == 1
        assert events[-1].payload["finish_reason"] == "stop"
        after = await session.state_store.load(owner=OWNER, session_id=SID)
        assert after.metadata["task"] == before.metadata["task"]
        assert after.metadata["read_wait"]["budget"] == before.metadata["read_wait"]["budget"]
        assert after.metadata["task_focus"]["task_id"] == before.metadata["task"]["task_id"]
    asyncio.run(run())


def test_two_explicit_grants_preserve_evidence_and_cost_and_duplicate_is_noop():
    async def run():
        session, model, before, _ = await fixture()
        original = deepcopy(before.metadata["task"])
        for index in range(2):
            view = await session.task_recovery(owner=OWNER, session_id=SID)
            assert view["grant"]["remaining_grants"] == 2 - index
            args = {key: view[key] for key in ("task_id", "epoch", "revision")}
            events = await collect(session.resume_task(owner=OWNER, session_id=SID, **args, grant=True,
                request_id=f"grant-{index}", channel="web"))
            assert events[-1].payload.get("finish_reason") == "stop"
            after = await session.state_store.load(owner=OWNER, session_id=SID)
            budget = after.metadata["read_wait"]["budget"]
            assert budget["model_limit"] == budget["model_spent"] == index + 2
            assert after.metadata["task"]["task_id"] == original["task_id"]
            assert after.metadata["task"]["verified_facts"] == original["verified_facts"]
            grants = deepcopy(after.metadata["read_wait"]["budget_grants"])
            duplicate = await collect(session.resume_task(owner=OWNER, session_id=SID, **args, grant=True,
                request_id=f"grant-{index}", channel="web"))
            assert duplicate[-1].payload["code"] == "task_resume_already_applied"
            assert len(model.requests) == index + 1
            assert (await session.state_store.load(owner=OWNER, session_id=SID)).metadata["read_wait"]["budget_grants"] == grants
        view = await session.task_recovery(owner=OWNER, session_id=SID)
        assert view["grant"]["available"] is False and view["grant"]["remaining_grants"] == 0
        events = await collect(session.resume_task(owner=OWNER, session_id=SID,
            **{key: view[key] for key in ("task_id", "epoch", "revision")}, grant=True, request_id="grant-third"))
        assert events[-1].payload["code"] == "task_grant_unavailable" and len(model.requests) == 2
    asyncio.run(run())


def test_stale_resume_and_model_json_cannot_grant():
    async def run():
        session, model, before, _ = await fixture()
        task = before.metadata["task"]
        args = identity(task)
        assert args is not None
        events = await collect(session.resume_task(owner=OWNER, session_id=SID, **{**args, "revision": args["revision"] + 1},
            grant=True, request_id="stale"))
        assert events[-1].payload["code"] == "task_resume_stale" and model.requests == []
        from app.sdk import METHODS
        assert "session.resume_task" not in METHODS and "session.extend_budget" not in METHODS
        await collect(session.run(AgentInput(message="继续", owner=OWNER, session_id=SID,
            metadata={"grant": True, "task_resume": {**args, "grant": True}})))
        after = await session.state_store.load(owner=OWNER, session_id=SID)
        assert after.metadata["read_wait"].get("budget_grants") is None
    asyncio.run(run())


@pytest.mark.parametrize("spent,expected_available", [(900_000, False), (150_000, True)])
def test_tighter_host_budget_never_offers_or_spends_unusable_grant(spent, expected_available):
    async def run():
        session, model, _, _ = await fixture(exhausted=False)
        lease, state = await session.state_store.begin_turn(owner=OWNER, session_id=SID, request_id="charge")
        before = await session.state_store.commit(lease, updates=(_ContinuationAction("", {
            "operation": "reserve", "token_spent": spent, "stop": True,
        }, binding=session.continuation_binding),))
        session.limits = SessionLimits(max_model_rounds=1, max_estimated_tokens=100_000)
        view = await session.task_recovery(owner=OWNER, session_id=SID)
        assert view["budget"]["limit"]["token"] == 100_000
        assert view["grant"]["increment"]["token"] == 100_000
        assert view["grant"]["max_total"]["token"] == 300_000
        assert view["grant"]["available"] is expected_available
        events = await collect(session.resume_task(owner=OWNER, session_id=SID,
            **{key: view[key] for key in ("task_id", "epoch", "revision")}, grant=True, request_id="grant-tight"))
        after = await session.state_store.load(owner=OWNER, session_id=SID)
        if expected_available:
            assert len(model.requests) == 1
            assert len(after.metadata["read_wait"]["budget_grants"]) == 1
            assert after.metadata["read_wait"]["budget"]["token_limit"] == 200_000
            assert after.metadata["read_wait"]["budget"]["token_spent"] > spent
        else:
            assert events[-1].payload["code"] == "task_grant_unavailable"
            assert model.requests == []
            assert after.metadata["read_wait"].get("budget_grants") is None
            assert after.metadata["read_wait"]["budget"] == before.metadata["read_wait"]["budget"]
    asyncio.run(run())


@pytest.mark.parametrize("status", ["complete", "cancelled"])
def test_old_terminal_task_budget_does_not_capture_bare_continue(status):
    async def run():
        session, model, before, _ = await fixture()
        lease, state = await session.state_store.begin_turn(owner=OWNER, session_id=SID, request_id="finish-old")
        task = state.metadata["task"]
        args = ({"operation": "cancel", "source": "核对目录"} if status == "cancelled" else {
            "operation": "checkpoint", "blockers": [], "evidence_ids": [],
            "read_evidence": {"files": task["verified_facts"][0]["evidence_id"]}})
        await session.state_store.commit(lease, task_patch=proposal(args, SimpleNamespace(
            request_id=lease.request_id, user_source="核对目录", current_task=task)))
        events = await collect(session.run(AgentInput(message="继续", owner=OWNER, session_id=SID)))
        assert len(model.requests) == 1 and events[-1].payload["finish_reason"] == "stop"
        assert (await session.state_store.load(owner=OWNER, session_id=SID)).metadata["read_wait"]["budget"] == before.metadata["read_wait"]["budget"]
    asyncio.run(run())


def test_new_untracked_topic_clears_old_task_focus_before_bare_continue():
    async def run():
        session, model, before, _ = await fixture()
        await collect(session.run(AgentInput(message="解释季号集号的含义", owner=OWNER, session_id=SID)))
        state = await session.state_store.load(owner=OWNER, session_id=SID)
        assert state.metadata["task"]["status"] == "partial" and state.metadata["task_focus"] is None
        events = await collect(session.run(AgentInput(message="继续", owner=OWNER, session_id=SID)))
        assert len(model.requests) == 2 and events[-1].payload["finish_reason"] == "stop"
        assert (await session.state_store.load(owner=OWNER, session_id=SID)).metadata["read_wait"]["budget"] == before.metadata["read_wait"]["budget"]
    asyncio.run(run())
