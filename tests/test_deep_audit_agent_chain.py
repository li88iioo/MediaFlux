"""Web/TG→Kernel→下载请求→回执的本轮业务验收，生产边界全部 fake。"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from app import database as db
from app.agent.confirmation import SQLiteConfirmationStore
from app import config as indexer_config
from app.agent.domains.resources.selection import current_candidate_view
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.public_view import public_conversation_messages
from app.agent.transports import (
    EffectEnvelope,
    QueryEnvelope,
    TelegramKernelTransport,
    WebKernelTransport,
)
from app.indexers.models import ResolvedDownload
from app.modules import download_dispatcher as dispatcher
from tests.support import isolated_test_database, isolated_indexer_results
from tests.test_agent_ux_backend import (
    OWNER,
    SECRET,
    SESSION,
    _runtime,
    _selection,
)


class SearchModel:
    """只给模型边界提供预设输出，实际路由、校验、落盘由 Kernel 完成。"""

    async def stream(self, request, *, cancellation):
        cancellation.raise_if_cancelled()
        if any("已确认操作的可信系统结果" in message.content for message in request.messages):
            yield ModelEvent(ModelEventType.TEXT_DELTA, text="两项下载请求已提交，回执已记录。")
            yield ModelEvent(ModelEventType.FINISH, finish_reason="stop")
            return
        if request.round_index == 0:
            yield ModelEvent(
                ModelEventType.TOOL_CALL_COMPLETED,
                tool_call=ModelToolCall(
                    "deep-search",
                    "fixture.resource_read",
                    {"title": "Example"},
                ),
            )
            yield ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")
        else:
            yield ModelEvent(
                ModelEventType.TEXT_DELTA, text="已找到两项候选，尚未下载。"
            )
            yield ModelEvent(ModelEventType.FINISH, finish_reason="stop")


@pytest.fixture
def offline_chain():
    with (
        isolated_test_database(),
        isolated_indexer_results() as service,
        patch("socket.socket.connect", side_effect=AssertionError("禁止实际网络连接")),
    ):
        async def resolve(result_id, *, scope="manual"):
            digest = "a" if result_id.endswith("001") else "b"
            return ResolvedDownload("magnet", "magnet:?xt=urn:btih:" + digest * 40)

        service.resolve = resolve
        service.enabled_site_ids = ("demo",)
        with (
            patch.object(indexer_config, "get_bool", return_value=True),
            patch("app.indexers.downloads.guangya_download_credential_generation", return_value=1),
            patch(
                "app.indexers.downloads.download_target_readiness",
                return_value={"qb": True, "guangya": True},
            ),
            patch.object(
                dispatcher,
                "_submit_guangya",
                return_value={"ok": True, "task_id": "fake-gy"},
            ) as cloud,
            patch.object(
                dispatcher,
                "_submit_qb",
                return_value={"ok": True, "task_id": "fake-qb"},
            ) as qb,
        ):
            yield cloud, qb


def runtime():
    store = SQLiteKernelStore(secret_provider=lambda: SECRET)
    session, pipeline, _ = _runtime(store, model=SearchModel(), present_result=True)
    pipeline.effect_store = ConfirmationEffectPlanStore(SQLiteConfirmationStore())
    session.journal = store
    return session, store


async def search(session, *, telegram=False):
    request = QueryEnvelope(
        owner=OWNER,
        session_id=SESSION,
        message="搜索 Example，挑选两项资源供预览，先不要下载",
        channel="web",
    )
    if telegram:
        view = await TelegramKernelTransport(session).query(request)
    else:
        view = await WebKernelTransport(session).query_view(request)
    assert view.status == "success" and not view.error_code, view.to_dict()
    assert view.approval is None
    assert view.candidate_view is not None, view.to_dict()
    assert view.candidate_view["explicit_selection"] is True
    assert len(view.candidate_view["items"]) == 2
    assert [item["position"] for item in view.candidate_view["items"]] == [1, 2]
    return view.candidate_view


async def prepare(session, candidates, *, positions=(2, 1), target="both"):
    view = await WebKernelTransport(session).query_view(
        QueryEnvelope(
            owner=OWNER,
            session_id=SESSION,
            message="为所选候选预览下载",
            channel="web",
            selection=_selection(candidates, list(positions), target),
        )
    )
    assert view.status == "approval_required" and view.approval
    return view.approval.plan_id


@pytest.mark.parametrize("telegram", [False, True])
def test_normal_web_and_telegram_share_search_facts_without_downloading(
    offline_chain, telegram
):
    async def exercise():
        session, store = runtime()
        candidates = await search(session, telegram=telegram)
        state = await store.load(owner=OWNER, session_id=SESSION)
        restored = await current_candidate_view(state=state, store=store)
        assert restored is not None
        assert restored["ref"] == candidates["ref"]
        assert len(restored["items"]) == 2
        events = await store.list_events(owner=OWNER, session_id=SESSION)
        assert events[-1]["type"] == "turn.completed"
        completed = [
            event["payload"] for event in events if event["type"] == "tool.completed"
        ]
        assert [payload["tool"] for payload in completed] == [
            "fixture.resource_read",
        ]
        assert completed[0]["result"]["candidate_view"] == candidates
        assert [item["result_id"] for item in candidates["items"]] == ["ux-resource-result-001", "ux-resource-result-002"]
        with db.get_conn() as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0]
                == 0
            )
        for transport in offline_chain:
            transport.assert_not_called()

    asyncio.run(exercise())


def test_batch_cross_module_web_selection_telegram_confirmation_has_per_target_receipts(
    offline_chain,
):
    async def exercise():
        session, _store = runtime()
        plan = await prepare(session, await search(session))
        # 浏览器刷新后新 runtime，从持久确认/引用恢复，再使用同一事件适配的 TG 回执。
        restarted, store = runtime()
        view = await TelegramKernelTransport(restarted).confirm(
            EffectEnvelope(
                owner=OWNER,
                session_id=SESSION,
                plan_id=plan,
            )
        )
        assert view.status == "success" and not view.error_code
        items = view.effect_result["data"]["items"]
        assert [item["position"] for item in items] == [1, 2]
        assert all(
            set(item["succeeded"]) == {"qb", "guangya"} and not item["failed"]
            for item in items
        )
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT id,status,qb_status,gy_status FROM download_requests ORDER BY id"
            ).fetchall()
        assert len(rows) == 2
        assert {row["id"] for row in rows} == {item["request_id"] for item in items}
        assert all(
            row["status"] == row["qb_status"] == row["gy_status"] == "submitted"
            for row in rows
        )
        state = await store.load(owner=OWNER, session_id=SESSION)
        restored = await current_candidate_view(state=state, store=store)
        assert restored is not None
        assert restored["last_result"]["handled_positions"] == [1, 2]
        assert restored["last_result"]["target"] == "both"
        assert all(
            f"下载请求 #{item['request_id']}" in restored["last_result"]["text"]
            for item in items
        )
        assert all(transport.call_count == 2 for transport in offline_chain)

    asyncio.run(exercise())


def test_restart_repeat_of_confirmation_preserves_completed_receipt(offline_chain):
    async def exercise():
        session, _store = runtime()
        plan = await prepare(session, await search(session))
        request = EffectEnvelope(owner=OWNER, session_id=SESSION, plan_id=plan)
        accepted = await WebKernelTransport(session).confirm_view(request)
        assert accepted.status == "success"
        restarted, store = runtime()
        original = await store.load(owner=OWNER, session_id=SESSION)
        for _ in range(2):
            replay = await TelegramKernelTransport(restarted).confirm(request)
            assert (
                replay.status == "failed"
                and replay.error_code == "confirmation_invalid"
            )
        restored = await store.load(owner=OWNER, session_id=SESSION)
        assert restored.conversation == original.conversation
        assert restored.pending_effect_plan_id == ""
        assert all(transport.call_count == 2 for transport in offline_chain)

    asyncio.run(exercise())


def test_candidate_handling_accumulates_across_cold_confirmations_by_target(offline_chain):
    async def exercise():
        session, _ = runtime()
        candidates = await search(session)
        cases = [
            (1, "qb", {"qb": [1], "guangya": [], "both": []}),
            (2, "guangya", {"qb": [1], "guangya": [2], "both": []}),
        ]
        for position, target, expected in cases:
            session, _ = runtime()
            plan = await prepare(session, candidates, positions=(position,), target=target)
            restarted, store = runtime()
            request = EffectEnvelope(owner=OWNER, session_id=SESSION, plan_id=plan)
            view = await TelegramKernelTransport(restarted).confirm(request)
            assert view.status == "success"
            (result,) = view.effect_result["data"]["items"]
            assert (result["position"], result["succeeded"]) == (position, [target])
            events = await store.list_events(owner=OWNER, session_id=SESSION)
            effects = [event["payload"] for event in events if event["type"] == "effect.completed"]
            assert effects[-1]["candidate_handling"] == {
                "ref": candidates["ref"], "target": target, "handled_by_target": expected,
            }
            _, cold_store = runtime()
            state = await cold_store.load(owner=OWNER, session_id=SESSION)
            restored = await current_candidate_view(state=state, store=cold_store)
            assert restored is not None and restored["selection_ref"] == candidates["selection_ref"]
            assert restored["last_result"]["handled_by_target"] == expected
            assert restored["last_result"]["handled_positions"] == expected[target]

        with db.get_conn() as conn:
            rows = conn.execute("SELECT qb_status,gy_status FROM download_requests ORDER BY id").fetchall()
        assert len(rows) == 2 and rows[0]["qb_status"] == rows[1]["gy_status"] == "submitted"
        assert all(transport.call_count == 1 for transport in offline_chain)

    asyncio.run(exercise())


@pytest.mark.parametrize(("unknown", "qb_rejected"), [
    (False, False), (True, False), (True, True),
], ids=["known-rejection", "unknown-receipt", "rejection-and-unknown"])
def test_candidate_partial_and_unknown_receipts_do_not_resubmit_on_recovery(offline_chain, unknown, qb_rejected):
    cloud, qb = offline_chain
    cloud.return_value = {"ok": False, "error": "isolated cloud submission failed", "outcome_unknown": unknown}
    if qb_rejected:
        qb.return_value = {"ok": False, "error": "isolated qB submission rejected"}

    async def exercise():
        session, _ = runtime()
        candidates = await search(session)
        plan = await prepare(session, candidates, positions=(1,))
        request = EffectEnvelope(owner=OWNER, session_id=SESSION, plan_id=plan)
        confirmed = await WebKernelTransport(session).confirm_view(request)
        (result,) = confirmed.effect_result["data"]["items"]
        assert result["status"] == ("manual_review" if unknown else "partial")
        assert result["position"] == 1 and result["succeeded"] == ([] if qb_rejected else ["qb"])
        if unknown:
            assert result["unknown_targets"] == ["guangya"]
        else:
            assert result["failed"] == ["guangya"]
        if qb_rejected:
            assert "qb" in result["failed"]

        restarted, store = runtime()
        state = await store.load(owner=OWNER, session_id=SESSION)
        restored = await current_candidate_view(state=state, store=store)
        assert restored is not None
        expected = {"qb": [] if qb_rejected else [1], "guangya": [1] if unknown else [],
                    "both": [1] if unknown and not qb_rejected else []}
        assert restored["last_result"]["handled_by_target"] == expected
        events = await store.list_events(owner=OWNER, session_id=SESSION)
        (handling,) = [event["payload"]["candidate_handling"] for event in events
                       if event["type"] in {"effect.completed", "effect.failed"}]
        assert handling == {"ref": candidates["ref"], "target": "both", "handled_by_target": expected}
        assert f"下载请求 #{result['request_id']}" in restored["last_result"]["text"]
        replay = await TelegramKernelTransport(restarted).confirm(request)
        assert replay.error_code == "confirmation_invalid"
        with db.get_conn() as conn:
            rows = conn.execute("SELECT id,qb_status,gy_status FROM download_requests").fetchall()
        assert [tuple(row) for row in rows] == [(
            result["request_id"], "failed" if qb_rejected else "submitted", "outcome_unknown" if unknown else "failed",
        )]
        cloud.assert_called_once()
        qb.assert_called_once()

    asyncio.run(exercise())


def test_history_restores_confirmed_result_after_candidate_expiry(offline_chain):
    async def exercise():
        session, store = runtime()
        plan = await prepare(session, await search(session))
        view = await WebKernelTransport(session).confirm_view(
            EffectEnvelope(owner=OWNER, session_id=SESSION, plan_id=plan)
        )
        items = view.effect_result["data"]["items"]
        # 只让短期引用过期；用户已完成的下载回执必须长期可读。
        with db.get_conn() as conn:
            conn.execute("UPDATE agent_kernel_refs SET expires_at=0")
        _, reloaded = runtime()
        state = await reloaded.load(owner=OWNER, session_id=SESSION)
        candidates = await current_candidate_view(state=state, store=reloaded)
        assert candidates is None
        messages = public_conversation_messages(
            state.conversation, candidate_view=candidates
        )
        assert not any(message.get("candidate_view") for message in messages)
        visible = "\n".join(message["content"] for message in messages)
        assert all(f"下载请求 #{item['request_id']}" in visible for item in items)
        assert all(transport.call_count == 2 for transport in offline_chain)

    asyncio.run(exercise())
