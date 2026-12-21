"""确认准入使用真实 SQLite 票据、共享额度和离线副作用。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
from dataclasses import replace

import pytest

from app import database as db
from app.agent import rate_limit
from app.agent.action_history import read_actions
from app.agent.confirmation import SQLiteConfirmationStore
from app.agent.errors import ToolPipelineError
from app.agent.kernel import sandbox
from app.agent.kernel.adapters import TurnViewBuilder
from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.events import AgentEvent, AgentEventType as Event
from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.ports.mediaflux_effects import MediaFluxEffectLifecycle
from app.agent.kernel.ports.mediaflux_policy import MediaFluxToolRateLimiter
from app.agent.kernel.ports.sdk_effects import watchlist_tools
from app.agent.kernel.session import AgentSession
from app.agent.kernel.state_types import AgentInput
from app.agent.kernel.tool_calls import RUN_CODE_TOOL, PreparedEffect
from app.agent.kernel.turn_display import last_turn_view, pending_approval_view
from app.agent.models import ToolResult
from app.agent.transports import EffectEnvelope, QueryEnvelope, TelegramKernelTransport, WebKernelTransport
from app.discovery.models import MediaCard
from app.repositories.discovery import get_media_watchlist
from tests.support import isolated_test_database
from tests.test_agent_kernel_core import ScriptedModel, collect

OWNER, SESSION = "confirmation-quota-owner", "confirmation-quota-session"
SCOPE = {"owner": OWNER, "session_id": SESSION}
TOOL = "downloads.submit"


class ConfirmationQuotaRig:
    def __init__(self) -> None:
        self.now = 2_100_000_000.25
        self.model = ScriptedModel([
            [ModelEvent(ModelEventType.TOOL_CALL_COMPLETED,
                        tool_call=ModelToolCall("fixture-submit", TOOL, {})),
             ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")],
            [ModelEvent(ModelEventType.TEXT_DELTA, text="离线夹具已写入。"),
             ModelEvent(ModelEventType.FINISH, finish_reason="stop")],
        ])
        self.tool = KernelToolSpec(
            name=TOOL, domain="downloads", description="离线提交夹具", effect=ToolEffect.WRITE,
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            prepare=lambda *_: PreparedEffect(preview={"summary": "离线提交预览"}, snapshot_fingerprint="fixture"),
            execute_confirmed=self.execute,
        )

    def execute(self, _arguments, fingerprint, _context):
        assert fingerprint == "fixture"
        with db.get_conn() as conn:
            conn.execute("INSERT INTO fixture_confirmed_writes(value) VALUES ('submitted')")
        return ToolResult(True, "completed", "离线夹具已写入。")

    def session(self) -> AgentSession:
        store = SQLiteKernelStore()
        catalog = ToolCatalog([self.tool])
        return AgentSession(model=self.model, catalog=catalog, state_store=store, journal=store,
            pipeline=ToolPipeline(catalog=catalog, state_store=store, rate_limiter=MediaFluxToolRateLimiter(),
                effect_store=ConfirmationEffectPlanStore(
                    SQLiteConfirmationStore(clock=lambda: self.now), record_actions=True,
                ), effect_lifecycle=MediaFluxEffectLifecycle()))

    async def preview(self, *, owner=OWNER, session_id=SESSION) -> str:
        events = await collect(self.session().run(AgentInput(owner=owner, session_id=session_id, message="预览并提交隔离测试操作")))
        assert events[-1].payload["status"] == "approval_required"
        return events[-1].payload["plan_id"]

    def exhaust_confirmed_bucket(self, owner=OWNER) -> None:
        _, limit, _ = rate_limit.tool_rate_limit_policy(self.tool.name)
        for _ in range(limit):
            assert rate_limit.consume_agent_tool(owner, self.tool.name, scope_suffix="confirmed").allowed

    def watchlist(self, monkeypatch, *item_ids):
        self.tool = watchlist_tools()[0]
        monkeypatch.setattr("app.discovery.service.DiscoveryService.get_detail",
            lambda _self, provider, media_type, external_id: MediaCard(
                provider=provider, media_type=media_type, external_id=external_id, title=f"测试收藏 {external_id}"))
        self.model.rounds = [[ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
            f"item-{item_id}", self.tool.name, {"provider": "tmdb", "media_type": "tv", "external_id": item_id})),
            ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")] for item_id in item_ids]

    async def grant_watchlist(self, session, *, owner=OWNER, session_id=SESSION):
        first = await self.preview(owner=owner, session_id=session_id)
        grant = await session.set_scoped_trust(owner=owner, session_id=session_id, operation="grant", plan_id=first,
            tool_name=self.tool.name, scope={"provider": "tmdb", "media_type": "tv"}, max_actions=5, ttl_seconds=300)
        assert grant["active"]
        return first


@pytest.fixture
def rig(monkeypatch):
    def deny_network(*_args, **_kwargs):
        pytest.fail("确认准入回归禁止出站连接")

    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    monkeypatch.setattr("app.modules.web_secret.get_web_secret", lambda: "confirmation-quota-test-only")
    with isolated_test_database("confirmation-quota.db"):
        fixture = ConfirmationQuotaRig()
        monkeypatch.setattr(rate_limit, "agent_rate_limiter", rate_limit.AgentRateLimiter(
            shared=True, wall_clock=lambda: fixture.now,
        ))
        with db.get_conn() as conn:
            conn.execute("CREATE TABLE fixture_confirmed_writes (value TEXT NOT NULL)")
        yield fixture


def _write_count() -> int:
    with db.get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM fixture_confirmed_writes").fetchone()[0]


def _confirm_request(plan_id: str, request_id: str = "confirm-fixture") -> dict[str, str]:
    return {**SCOPE, "plan_id": plan_id, "request_id": request_id}


def test_rate_limited_confirmation_leaves_original_ticket_and_retries_once_after_cold_start(rig):
    async def scenario():
        plan_id = await rig.preview()
        rig.exhaust_confirmed_bucket()
        session = rig.session()
        state = await session.state_store.load(**SCOPE)
        ticket = await session.pipeline.get_pending_plan(**SCOPE)
        assert ticket is not None and ticket.plan_id == plan_id
        request = _confirm_request(plan_id)

        # Wrong owner or session may not learn the quota state or consume either allowance.
        for different in ({"owner": "different-owner"}, {"session_id": "different-session"}):
            denied = await collect(rig.session().confirm(**(request | different)))
            assert denied[-1].payload["code"] == "confirmation_invalid"

        envelope = EffectEnvelope(owner=OWNER, session_id=SESSION, plan_id=plan_id, request_id=request["request_id"])
        limited = [json.loads(line) async for line in WebKernelTransport(session).confirm(envelope)]
        assert _write_count() == 0
        assert await session.state_store.load(**SCOPE) == state
        assert await session.pipeline.get_pending_plan(**SCOPE) == ticket
        assert read_actions(owner=OWNER)["items"] == []
        assert len(rig.model.requests) == 1
        assert all(event["type"] not in {Event.TOOL_STARTED, Event.EFFECT_FAILED, Event.EFFECT_COMPLETED} for event in limited)
        assert limited[-1]["type"] == Event.TURN_FAILED
        payload = limited[-1]["payload"]
        assert payload["code"] == "rate_limited" and payload["plan_id"] == plan_id
        assert payload["execution_started"] is False
        assert payload["rate_limit"]["retry_after_seconds"] == pytest.approx(74.75)
        assert "75 秒" in payload["message"] and "原确认卡" in payload["message"]
        retry = payload["confirmation_retry"]
        assert retry["origin"] == "manual" and retry["plan_id"] == plan_id
        tg_view = await TelegramKernelTransport(rig.session()).confirm(envelope)
        assert tg_view.status == "failed" and tg_view.error_code == "rate_limited"
        assert tg_view.error_message == payload["message"]
        assert tg_view.approval is None and not tg_view.effect_result
        assert tg_view.to_dict()["error"] == {key: payload[key] for key in (
            "code", "message", "plan_id", "execution_started", "rate_limit",
        )}
        assert isinstance(session.state_store, SQLiteKernelStore)
        journal = await session.state_store.list_events(**SCOPE, request_id=request["request_id"])
        recovered = last_turn_view(journal, None)
        assert recovered is not None and recovered["status"] == "failed"
        assert recovered["confirmation_retry"] == retry
        assert (await pending_approval_view(session.state_store, ticket))["confirmation_retry"] == retry
        assert {key: recovered[key] for key in tg_view.to_dict()["error"]} == tg_view.to_dict()["error"]
        assert _write_count() == 0 and len(rig.model.requests) == 1

        rig.now += payload["rate_limit"]["retry_after_seconds"]
        cold = rig.session()
        retried = await collect(cold.confirm(**request))
        assert any(event.type is Event.EFFECT_COMPLETED for event in retried)
        assert retried[-1].payload["status"] == "success"
        replay = await collect(rig.session().confirm(**request))
        assert any(event.type is Event.EFFECT_COMPLETED for event in replay)
        duplicate = await collect(rig.session().confirm(**_confirm_request(plan_id, "new-click")))
        assert duplicate[-1].payload["code"] == "confirmation_invalid"
        assert _write_count() == 1 and len(rig.model.requests) == 2
        [action] = read_actions(owner=OWNER)["items"]
        assert (action["status"], action["error_code"]) == ("completed", "")

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


@pytest.mark.parametrize("stop", [False, True])
def test_parallel_click_or_stop_cannot_cross_confirmation_admission(rig, monkeypatch, stop):
    async def scenario():
        plan_id = await rig.preview()
        session, other = rig.session(), rig.session()
        request = _confirm_request(plan_id)
        snapshot = await other.state_store.load(**SCOPE)
        acquired, proceed = asyncio.Event(), asyncio.Event()
        acquire = session.pipeline.rate_limiter.acquire

        async def paused_acquire(**kwargs):
            await acquire(**kwargs)
            assert kwargs["tool_name"] == f"confirm:{TOOL}"
            acquired.set()
            await proceed.wait()

        monkeypatch.setattr(session.pipeline.rate_limiter, "acquire", paused_acquire)
        attempt = asyncio.create_task(collect(session.confirm(**request)))
        try:
            await asyncio.wait_for(acquired.wait(), timeout=5)
            assert (await other.state_store.load(**SCOPE)).pending_effect_plan_id == plan_id
            assert _write_count() == 0 and read_actions(owner=OWNER)["items"] == []
            concurrent = await collect(other.confirm(**_confirm_request(plan_id, "concurrent-click")))
            assert concurrent[-1].payload["code"] == "effect_in_progress"
            if stop:
                assert await other.state_store.request_stop_generation(**SCOPE, generation=snapshot.generation)
        finally:
            proceed.set()
            events = await attempt
        state = await other.state_store.load(**SCOPE)
        assert (state.generation, state.lifecycle_id) == (snapshot.generation, snapshot.lifecycle_id)
        if stop:
            assert events[-1].payload["code"] == "confirmation_invalid"
            assert _write_count() == 0 and len(rig.model.requests) == 1
            assert read_actions(owner=OWNER)["items"] == []
            assert await other.pipeline.get_pending_plan(**SCOPE) is None
        else:
            assert any(event.type is Event.EFFECT_COMPLETED for event in events)
            assert _write_count() == 1 and len(read_actions(owner=OWNER)["items"]) == 1

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_rate_limit_from_claimed_handler_keeps_audit_code_and_cannot_retry(rig):
    def handler(*arguments):
        rig.execute(*arguments)
        raise ToolPipelineError("离线夹具写入后遭遇频率限制", code="rate_limited")

    rig.tool = replace(rig.tool, execute_confirmed=handler)

    async def scenario():
        plan_id = await rig.preview()
        request = _confirm_request(plan_id)
        events = await collect(rig.session().confirm(**request))
        failed = next(event for event in events if event.type is Event.EFFECT_FAILED)
        assert failed.payload["code"] == "rate_limited"
        assert failed.payload["result"]["data"]["execution_started"] is True
        assert not (await rig.session().state_store.load(**SCOPE)).pending_effect_plan_id
        [action] = read_actions(owner=OWNER)["items"]
        assert (action["status"], action["error_code"]) == ("rate_limited", "rate_limited")
        again = await collect(rig.session().confirm(**request))
        assert any(event.type is Event.EFFECT_FAILED for event in again)
        assert _write_count() == 1

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_scoped_trust_rate_limit_publishes_original_card_without_spending_grant(rig, monkeypatch):
    rig.watchlist(monkeypatch, "101", "102")

    async def scenario():
        session = rig.session()
        first = await rig.grant_watchlist(session)
        rig.exhaust_confirmed_bucket()
        events = await collect(session.run(AgentInput(**SCOPE, message="把下一部示例剧集加入收藏")))
        [card] = [event.payload["plan"] for event in events if event.type is Event.EFFECT_APPROVAL_REQUIRED]
        plan = await session.pipeline.get_pending_plan(**SCOPE)
        assert plan is not None and plan.plan_id == card["plan_id"] != first
        assert events[-1].payload["status"] == "approval_required"
        assert events[-1].payload["rate_limit"]["retry_after_seconds"] == pytest.approx(74.75)
        builder = TurnViewBuilder()
        for event in events:
            builder.apply(event)
        view = builder.build().to_dict()
        assert view["error"] is None
        assert view["approval"]["confirmation_retry"] == {
            "origin": "automatic", "plan_id": plan.plan_id, "execution_started": False,
            "rate_limit": events[-1].payload["rate_limit"],
        }
        assert len(rig.model.requests) == 2 and _write_count() == 0
        assert get_media_watchlist("tmdb", "102", "tv") is None
        assert read_actions(owner=OWNER)["items"] == []
        assert (await session.state_store.load(**SCOPE)).metadata["scoped_trust"]["remaining"] == 5
        assert isinstance(session.state_store, SQLiteKernelStore)
        # 后来的只读流可以挤出普通会话尾部，不能挤掉仍在等待的原卡回执。
        for sequence in range(1, 65):
            await session.state_store.append(AgentEvent(
                Event.MODEL_DELTA, SESSION, "later-turn", "later-request", sequence), owner=OWNER)
        cold = rig.session()
        assert isinstance(cold.state_store, SQLiteKernelStore)
        assert (await cold.state_store.list_events(**SCOPE, limit=64))[0]["request_id"] == "later-request"
        pending = await cold.pipeline.get_pending_plan(**SCOPE)
        assert pending == plan
        assert (await pending_approval_view(cold.state_store, plan))["confirmation_retry"] == view["approval"]["confirmation_retry"]
        discarded = await cold.cancel_effect(**_confirm_request(plan.plan_id, "cold-cancel"))
        assert discarded is True and await cold.pipeline.get_pending_plan(**SCOPE) is None
        denied = await collect(cold.confirm(**_confirm_request(plan.plan_id)))
        assert denied[-1].payload["code"] == "confirmation_invalid"
        assert get_media_watchlist("tmdb", "102", "tv") is None

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))


def test_native_exempt_write_hands_back_the_same_frozen_plan_on_rate_limit(rig, tmp_path, monkeypatch):
    rig.tool = replace(rig.tool, name="media.refresh", model_name="", input_schema={"type": "object"},
                       metadata={"confirmation_required": False, "risk": "low_write"})
    rig.exhaust_confirmed_bucket()

    async def dispatch_fixture(_root, _arguments, context, effects, *, lock_fd):
        (tmp_path / "run").mkdir()
        rpc = sandbox._SDKRequests(context, tmp_path, effects)
        rpc.uid = os.geteuid()
        try:
            request = "a" * 32 + ".json"
            (tmp_path / "run/mf-requests" / request).write_text(json.dumps({
                "method": rig.tool.name, "arguments": {"item_id": "offline-fixture"},
            }))
            await rpc.dispatch(request)
            assert rpc.stop_ready.is_set() and rpc.proposal is not None
            assert rpc.settled_confirmations == []
            return {"exit_code": 0}, rpc
        finally:
            await rpc.close(archive=False)

    monkeypatch.setattr(sandbox, "workspace_unavailable_reason", lambda: "")
    monkeypatch.setattr(sandbox, "_execute", dispatch_fixture)

    async def scenario():
        session = rig.session()
        session.catalog.register(sandbox.run_code_tool(session.pipeline))
        rig.model.rounds = [[ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
            "native-refresh", RUN_CODE_TOOL, {"language": "python", "code": "mf.media.refresh(item_id='offline-fixture')"})),
            ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")]]
        view = await TelegramKernelTransport(session).query(QueryEnvelope(**SCOPE, message="刷新隔离媒体库项目"))
        assert view.status == "approval_required" and view.approval is not None
        plan = await session.pipeline.get_pending_plan(**SCOPE)
        assert plan is not None and view.approval.plan_id == plan.plan_id
        retry = view.approval.confirmation_retry
        assert retry["origin"] == "automatic" and retry["execution_started"] is False
        assert retry["rate_limit"]["retry_after_seconds"] == pytest.approx(79.75)
        assert _write_count() == 0 and read_actions(owner=OWNER)["items"] == []

    asyncio.run(asyncio.wait_for(scenario(), timeout=10))
