"""真实 TG 入口与 SQLite outbox 的候选、确认卡恢复。"""
from __future__ import annotations

import asyncio
import itertools
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import requests
import telebot

from app import database as db
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.session import AgentSession
from app.agent.kernel.state_types import PublicationLease, StateUpdate
from app.agent.transports import TelegramKernelTransport, TransportInputError
from app.bot import agent_adapter, agent_delivery
from app.indexers import downloads
from app.modules import telegram_notification_center as center
from app.repositories.telegram_notifications import get_notification
from tests import test_agent_candidate_reply_recovery as cases
from tests.test_agent_continuation_telegram import TelegramAPIErrorFixture
from tests.test_agent_kernel_telegram_adapter import Message
from tests.test_agent_native_read_wait import NativeModel

rig = cases.rig
native = cases.native
_message_ids = itertools.count(26000)


def source(text, *, thread=9):
    message = Message(text, chat_id=-100, user_id=7, message_id=next(_message_ids))
    message.message_thread_id = thread
    return message


def reopen(native, monkeypatch):
    original = source("核对恢复")
    owner, session_id, _ = agent_adapter._session_for_source("-100", "7", original)
    scope = {"owner": owner, "session_id": session_id}
    model = Mock()
    store = SQLiteKernelStore(secret_provider=lambda: cases.resource_tests.SECRET)
    pipeline = native.pipeline(store)
    session = AgentSession(model=model, catalog=pipeline.catalog, pipeline=pipeline, state_store=store, journal=store)
    runtime = SimpleNamespace(store=store, session=session, telegram=TelegramKernelTransport(session))
    monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
    monkeypatch.setattr("app.agent.kernel.bootstrap.get_agent_kernel_runtime", lambda: runtime)
    return scope, model


def outbox_part(delivery_id, field):
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM telegram_notification_outbox ORDER BY id").fetchall()
    (row,) = [dict(row) for row in rows
              if (part := json.loads(row["event_json"]).get("_agent_continuation_delivery"))
              and part["delivery_id"] == delivery_id and part.get(field)]
    return row


def set_due(row):
    with db.get_conn() as conn:
        conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at='2000-01-01' WHERE id=?", (row["id"],))


def candidate_messages(bot):
    return [message for message in bot.visible.values()
            if message.reply_markup and "批选" in message.text]


@pytest.mark.parametrize("plan_frozen", [False, True])
def test_interrupted_telegram_batch_preview_recovers_original_selection(rig, native, monkeypatch, plan_frozen):
    published = rig.send("展示本次搜索的候选", model=cases.presenter(cases.A))
    view = published.candidate_view
    original = rig.card_for(published, field="candidate_ref")
    assert rig.click(original, "e") == "选择已更新"
    assert rig.click(original, "i2") == "选择已更新"
    assert rig.click(original, "n") == "选择已更新"
    assert rig.click(original, "i9") == "选择已更新"
    assert rig.click(original, "tboth") == "选择已更新"
    selection = [cases.candidate_id(view, pos) for pos in (2, 9)]
    preview_button = cases.button_data(original, action="p")
    query = agent_adapter.get_agent_kernel_runtime().telegram.query
    delayed = []

    async def lose_preview_response(envelope, **kwargs):
        delayed.append(envelope)
        if plan_frozen:
            result = await query(envelope, **kwargs)
            assert result.approval
        raise OSError("isolated process interruption before draft settlement")

    with monkeypatch.context() as fault:
        fault.setattr(agent_adapter.get_agent_kernel_runtime().telegram, "query", lose_preview_response)
        assert rig.click(original, "p") == "正在预检，尚未下载"
    draft = rig.load().metadata["ux_candidate_draft"]
    assert (draft["phase"], draft["positions"], draft["target"]) == ("previewing", [2, 9], "both")
    assert rig.preview.call_count == int(plan_frozen)

    scope, model = reopen(native, monkeypatch)
    runtime = agent_adapter.get_agent_kernel_runtime()
    command = source("/agent_plan candidates")
    expired = None
    if plan_frozen:
        old = asyncio.run(runtime.session.pipeline.get_pending_plan(**scope))
        assert old and old.arguments["result_ids"] == selection and old.arguments["target"] == "both"
        agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
        assert candidate_messages(rig.bot) == [original]
        agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan"), telebot)
        recovered_plan = next(message for message in rig.bot.visible.values() if message.reply_markup and
                              any(button.callback_data.endswith(":" + old.plan_id)
                                  for row in message.reply_markup.inline_keyboard for button in row))
        old_confirm = cases.button_data(recovered_plan, prefix="agk:c:")
        expired = (old.plan_id, recovered_plan, old_confirm)
        plans = runtime.session.pipeline.effect_store
        assert isinstance(plans, ConfirmationEffectPlanStore)
        monkeypatch.setattr(plans.store, "_clock", lambda: old.expires_at + 1)
        agent_delivery.handle_agent_plan(rig.bot, command, telebot)
        before = rig.load()
        late = asyncio.run(runtime.telegram.query(delayed[0]))
    else:
        guard = runtime.session.pipeline.selection
        assert guard is not None
        admit = guard.admit
        recovered_state = []

        async def recover_after_selection_validation(*args, **kwargs):
            selection = await admit(*args, **kwargs)
            await asyncio.to_thread(agent_delivery.handle_agent_plan, rig.bot, command, telebot)
            recovered_state.append(await runtime.store.load(**scope))
            return selection

        with monkeypatch.context() as race:
            race.setattr(guard, "admit", recover_after_selection_validation)
            late = asyncio.run(runtime.telegram.query(delayed[0]))
        (before,) = recovered_state
    assert late.error_code == "selection_invalid" and late.approval is None
    assert rig.load() == before
    new_cards = [message for message in candidate_messages(rig.bot) if message.message_id != original.message_id]
    assert len(new_cards) == 1, rig.bot.replies[-1][0]
    recovered = new_cards[0]
    restored = rig.load().metadata["ux_candidate_draft"]
    assert (restored["phase"], restored["positions"], restored["target"]) == ("select", [2, 9], "both")
    assert "已选 2 项 · 目标：both" in recovered.text
    assert "正在预检" not in rig.click(original, data=preview_button)
    assert rig.load() == before
    assert rig.preview.call_count == int(plan_frozen)
    assert rig.click(recovered, "p") == "正在预检，尚未下载"
    replacement = asyncio.run(runtime.session.pipeline.get_pending_plan(**scope))
    assert replacement and replacement.arguments["result_ids"] == selection and replacement.arguments["target"] == "both"
    if expired is not None:
        old_plan_id, recovered_plan, old_confirm = expired
        assert replacement.plan_id != old_plan_id
        assert "已处理或被替代" in rig.click(recovered_plan, data=old_confirm)
        current_plan = asyncio.run(runtime.session.pipeline.get_pending_plan(**scope))
        assert current_plan and current_plan.plan_id == replacement.plan_id
    assert rig.preview.call_count == 1 + int(plan_frozen)
    model.stream.assert_not_called()

    submit = AsyncMock(return_value={"ok": True, "status": "success", "summary": "模拟提交完成", "error": "",
        "target": "both", "items": [{"result_id": item, "status": "submitted", "request_id": index}
                                      for index, item in enumerate(selection, 1)]})
    monkeypatch.setattr(downloads, "submit_indexer_download_batch", submit)
    runtime.session.model = NativeModel()
    confirm = cases.button_data(recovered, prefix="agk:c:")
    rig.click(recovered, data=confirm)
    submit.assert_awaited_once()
    assert submit.await_args_list[0].args[1:3] == (selection, "both")
    assert asyncio.run(runtime.session.pipeline.get_pending_plan(**scope)) is None
    rig.click(recovered, data=confirm)
    submit.assert_awaited_once()


def test_telegram_candidate_recovery_does_not_take_over_live_preview(rig, monkeypatch):
    published = rig.send("展示本次搜索的候选", model=cases.presenter(cases.A))
    card = rig.card_for(published, field="candidate_ref")
    assert rig.click(card, "e") == "选择已更新"
    assert rig.click(card, "i2") == "选择已更新"
    pipeline = rig.session.pipeline
    execute = pipeline.execute
    attempted = []

    async def recover_while_preparing(*args, **kwargs):
        context = kwargs["context"]
        scope = {"owner": context.owner, "session_id": context.session_id}
        before = await pipeline.state_store.load(**scope)
        await asyncio.to_thread(agent_delivery.handle_agent_plan, rig.bot, source("/agent_plan candidates"), telebot)
        attempted.append(before.metadata["ux_candidate_draft"]["handle"])
        assert await pipeline.state_store.load(**scope) == before
        assert candidate_messages(rig.bot) == [card]
        return await execute(*args, **kwargs)

    monkeypatch.setattr(pipeline, "execute", recover_while_preparing)
    assert rig.click(card, "p") == "正在预检，尚未下载"
    assert len(attempted) == 1 and rig.pending().arguments["result_ids"] == [cases.candidate_id(published.candidate_view, 2)]
    rig.preview.assert_called_once()


def test_stop_before_freezing_a_telegram_preview_keeps_the_original_selection(rig, native, monkeypatch):
    published = rig.send("展示本次搜索的候选", model=cases.presenter(cases.A))
    card = rig.card_for(published, field="candidate_ref")
    assert rig.click(card, "e") == "选择已更新"
    assert rig.click(card, "i2") == "选择已更新"
    assert rig.click(card, "n") == "选择已更新"
    assert rig.click(card, "i9") == "选择已更新"
    assert rig.click(card, "tboth") == "选择已更新"
    old_button = cases.button_data(card, action="p")
    entered, release = Event(), Event()
    execute = rig.session.pipeline.execute

    async def pause_before_preparing(*args, **kwargs):
        entered.set()
        assert await asyncio.to_thread(release.wait, 8)
        return await execute(*args, **kwargs)

    with monkeypatch.context() as timing, ThreadPoolExecutor(max_workers=1) as workers:
        timing.setattr(rig.session.pipeline, "execute", pause_before_preparing)
        clicking = workers.submit(rig.click, card, data=old_button)
        try:
            assert entered.wait(8)
            agent_adapter.handle_agent_stop(rig.bot, source("/stop"))
        finally:
            release.set()
        assert clicking.result(timeout=8) == "正在预检，尚未下载"
    assert rig.observed[-1].status == "cancelled" and rig.observed[-1].approval is None
    assert "已停止本轮处理" in card.text and card.reply_markup is None
    assert rig.pending() is None
    rig.preview.assert_not_called()

    _, model = reopen(native, monkeypatch)
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    assert len(candidate_messages(rig.bot)) == 1, rig.bot.replies[-1][0]
    (recovered,) = candidate_messages(rig.bot)
    assert "第 2/2" in recovered.text and "已选 2 项 · 目标：both" in recovered.text
    assert "正在预检" not in rig.click(card, data=old_button)
    assert rig.click(recovered, "p") == "正在预检，尚未下载"
    plan = rig.pending()
    assert plan.arguments["result_ids"] == [cases.candidate_id(published.candidate_view, pos) for pos in (2, 9)]
    assert plan.arguments["target"] == "both"
    rig.preview.assert_called_once()
    model.stream.assert_not_called()


def test_corrupt_telegram_draft_rejects_late_preview_and_leaves_new_card_unchanged(rig, monkeypatch):
    published = rig.send("展示原候选批次", model=cases.presenter(cases.A))
    old_card = rig.card_for(published, field="candidate_ref")
    assert rig.click(old_card, "e") == "选择已更新"
    assert rig.click(old_card, "i2") == "选择已更新"
    old_button = cases.button_data(old_card, action="p")
    runtime = agent_adapter.get_agent_kernel_runtime()
    delayed = []

    async def interrupted(envelope, **kwargs):
        delayed.append(envelope)
        raise OSError("isolated interrupted preview")

    with monkeypatch.context() as fault:
        fault.setattr(runtime.telegram, "query", interrupted)
        assert rig.click(old_card, "p") == "正在预检，尚未下载"
    state = rig.load()
    lease = PublicationLease(state.owner, state.session_id, state.generation, "test-draft", "test-draft")
    damaged = asyncio.run(runtime.store.commit(lease, updates=(StateUpdate("metadata.ux_candidate_draft", ["invalid"]),)))
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    assert "当前没有可重显的资源候选卡" in rig.bot.replies[-1][0]
    assert asyncio.run(runtime.telegram.query(delayed[0])).error_code == "selection_invalid"
    assert rig.load() == damaged

    replacement = rig.send("展示另一批候选", model=cases.presenter(cases.B))
    new_card = rig.card_for(replacement, field="candidate_ref")
    assert rig.click(new_card, "e") == "选择已更新"
    assert rig.click(new_card, "i3") == "选择已更新"
    current = rig.load()
    assert "正在预检" not in rig.click(old_card, data=old_button)
    assert asyncio.run(runtime.telegram.query(delayed[0])).error_code == "selection_invalid"
    assert rig.load() == current
    rig.preview.assert_not_called()
    assert rig.click(new_card, "p") == "正在预检，尚未下载"
    assert rig.pending().arguments["result_ids"] == [cases.candidate_id(replacement.candidate_view, 3)]


@pytest.mark.parametrize("followup", [False, True])
def test_telegram_expired_preview_reopens_still_valid_candidates_after_restart(rig, native, monkeypatch, followup):
    published = rig.send("展示本次搜索的候选", model=cases.presenter(cases.A))
    view = published.candidate_view
    assert view is not None
    original = rig.card_for(published, field="candidate_ref")
    assert rig.click(original, "e") == "选择已更新"
    assert rig.click(original, "i1") == "选择已更新"
    assert rig.click(original, "p") == "正在预检，尚未下载"
    old = rig.pending()
    assert time.time() < old.expires_at < view["expires_at"]
    old_confirm = cases.button_data(original, prefix="agk:c:")

    scope, model = reopen(native, monkeypatch)
    runtime = agent_adapter.get_agent_kernel_runtime()
    clock = [time.time()]
    plans = runtime.session.pipeline.effect_store
    assert isinstance(plans, ConfirmationEffectPlanStore)
    monkeypatch.setattr(plans.store, "_clock", lambda: clock[0])
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    assert not candidate_messages(rig.bot) and rig.load().pending_effect_plan_id == old.plan_id

    clock[0] = old.expires_at + 1
    assert asyncio.run(runtime.session.pipeline.get_pending_plan(**scope)) is None
    if followup:
        runtime.session.model = discussion = NativeModel()
        assert agent_adapter.handle_agent_message(rig.bot, telebot, source("继续聊这部作品，先不下载。"))
        assert len(discussion.requests) == 1
        assert not rig.load().pending_effect_plan_id
        runtime.session.model = model
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    (recovered,) = candidate_messages(rig.bot)
    assert recovered.message_thread_id == 9 and recovered.message_id != original.message_id
    assert rig.load().metadata["ux_candidate_view"]["expires_at"] == view["expires_at"]
    assert rig.load().metadata["ux_candidate_draft"]["positions"] == []
    assert rig.click(recovered, "i2") == "选择已更新"
    assert rig.click(recovered, "p") == "正在预检，尚未下载"
    replacement = asyncio.run(runtime.session.pipeline.get_pending_plan(**scope))
    assert replacement is not None
    assert replacement.plan_id != old.plan_id
    assert replacement.arguments["result_ids"] == [cases.candidate_id(view, 2)]
    assert "已处理或被替代" in rig.click(original, data=old_confirm)
    assert rig.load().pending_effect_plan_id == replacement.plan_id
    assert rig.preview.call_count == 2
    model.stream.assert_not_called()


def test_cancel_same_turn_preview_recovers_the_original_candidates(rig, native, monkeypatch):
    search = native.service.search_media
    calls = []
    result_ids = []

    async def counted(request, *args, **kwargs):
        result = await search(request, *args, **kwargs)
        calls.append((request.title, request.page))
        result_ids.extend(item.result_id for item in result.items)
        return result

    monkeypatch.setattr(native.service, "search_media", counted)

    class PresentAndPreview(NativeModel):
        async def stream(self, request, *, cancellation):
            if len(self.requests) == 1:
                self.scripts.append(f"print(mf.resources.download({result_ids[:1]!r}, target='guangya'))")
            async for event in super().stream(request, cancellation=cancellation):
                yield event

    planned = rig.send("展示版本并只预览第一个到光鸭，等我确认。", model=PresentAndPreview([
        f"items = mf.resources.search({cases.A!r})['items']\n"
        "print(mf.resources.present([item['result_id'] for item in items]))",
    ]))
    assert planned.status == "approval_required" and planned.approval and planned.candidate_view
    candidate = planned.candidate_view
    approval = rig.card_for(planned, field="approval")
    old_confirm = cases.button_data(approval, prefix="agk:c:")
    assert rig.pending().arguments["result_ids"] == result_ids[:1]
    assert not candidate_messages(rig.bot)
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    assert not candidate_messages(rig.bot) and rig.pending().plan_id == planned.approval.plan_id

    discussion = rig.send("只说明第一项，保留预览。", model=NativeModel())
    assert discussion.status == "success" and not discussion.tool_calls
    assert rig.pending().plan_id == planned.approval.plan_id
    assert rig.click(approval, prefix="agk:x:") == "已取消"
    assert "没有执行" in approval.text and approval.reply_markup is None

    scope, model = reopen(native, monkeypatch)
    runtime = agent_adapter.get_agent_kernel_runtime()
    assert "已处理或被替代" in rig.click(approval, data=old_confirm)
    assert rig.pending() is None and not candidate_messages(rig.bot)
    assert agent_delivery.publish_current_candidates(
        runtime, **scope, delivery_route={"chat_id": "-100", "message_thread_id": 10}, request_id="wrong-topic",
    ) is None
    with monkeypatch.context() as expired:
        expired.setattr(runtime.store, "_clock", lambda: candidate["expires_at"] + 1)
        agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
        assert not candidate_messages(rig.bot)

    request = source("/agent_plan candidates")
    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    (recovered,) = candidate_messages(rig.bot)
    assert recovered.message_thread_id == 9 and recovered.message_id != approval.message_id
    state = rig.load()
    assert state.metadata["ux_candidate_view"]["expires_at"] == candidate["expires_at"]
    assert state.metadata["ux_candidate_draft"]["candidate_ref"] == candidate["ref"]
    assert any(row.get("effect_plan_id") == planned.approval.plan_id and row.get("effect_cancelled") is True
               for row in state.conversation)

    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    assert candidate_messages(rig.bot) == [recovered]
    assert rig.click(recovered, "e") == "选择已更新"
    assert rig.click(recovered, "i2") == "选择已更新"
    assert rig.click(recovered, "p") == "正在预检，尚未下载"
    replacement = rig.pending()
    assert replacement is not None and replacement.plan_id != planned.approval.plan_id
    assert replacement.arguments["result_ids"] == result_ids[1:2]
    assert rig.preview.call_count == 2 and calls == [(cases.A, 1)]
    model.stream.assert_not_called()
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM download_requests").fetchone()[0] == 0


@pytest.mark.parametrize("settlement_interrupted", [False, True])
def test_cancel_candidate_button_preview_reopens_current_batch(rig, native, monkeypatch, settlement_interrupted):
    published = rig.send("展示本次搜索的候选", model=cases.presenter(cases.A))
    view = published.candidate_view
    assert view is not None
    card = rig.card_for(published, field="candidate_ref")
    assert rig.click(card, "e") == "选择已更新"
    assert rig.click(card, "i1") == "选择已更新"
    old_preview = cases.button_data(card, action="p")
    assert rig.click(card, "p") == "正在预检，尚未下载"
    first = rig.pending()
    assert first is not None and first.arguments["result_ids"] == [cases.candidate_id(view, 1)]
    old_confirm = cases.button_data(card, prefix="agk:c:")
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    assert not candidate_messages(rig.bot) and rig.pending().plan_id == first.plan_id
    with monkeypatch.context() as fault:
        if settlement_interrupted:
            fault.setattr(agent_adapter, "_settle_candidate_draft", Mock())
        assert rig.click(card, prefix="agk:x:") == "已取消"
    assert "没有执行" in card.text and card.reply_markup is None

    scope, model = reopen(native, monkeypatch)
    runtime = agent_adapter.get_agent_kernel_runtime()
    assert "已处理或被替代" in rig.click(card, data=old_confirm)
    assert rig.pending() is None and not candidate_messages(rig.bot)
    with suppress(TransportInputError):
        assert agent_delivery.publish_current_candidates(
            runtime, **scope, delivery_route={"chat_id": "-100", "message_thread_id": 10}, request_id="wrong-thread",
        ) is None
    request = source("/agent_plan candidates")
    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    (recovered,) = candidate_messages(rig.bot)
    state = rig.load()
    assert state.metadata["ux_candidate_view"]["expires_at"] == view["expires_at"]
    assert state.metadata["ux_candidate_draft"]["candidate_ref"] == view["ref"]
    assert recovered.message_id != card.message_id and recovered.message_thread_id == 9
    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    assert candidate_messages(rig.bot) == [recovered]
    assert "正在预检" not in rig.click(card, data=old_preview)
    assert rig.click(recovered, "i2") == "选择已更新"
    assert rig.click(recovered, "p") == "正在预检，尚未下载"
    replacement = rig.pending()
    assert replacement is not None and replacement.plan_id != first.plan_id
    assert replacement.arguments["result_ids"] == [cases.candidate_id(view, 2)]
    assert rig.preview.call_count == 2
    model.stream.assert_not_called()
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM download_requests").fetchone()[0] == 0


@pytest.mark.parametrize("action", ["preview", "cancel"])
def test_callback_answer_timeout_does_not_interrupt_preview_or_cancel(rig, native, monkeypatch, action):
    published = rig.send("展示本次搜索的候选", model=cases.presenter(cases.A))
    card = rig.card_for(published, field="candidate_ref")
    assert rig.click(card, "e") == "选择已更新"
    assert rig.click(card, "i1") == "选择已更新"
    if action == "cancel":
        rig.click(card, "p")
        assert rig.pending() is not None
        data = cases.button_data(card, prefix="agk:x:")
    else:
        data = cases.button_data(card, action="p")
    answer = rig.bot.answer_callback_query

    def timeout(*args, **kwargs):
        answer(*args, **kwargs)
        raise TimeoutError("Telegram callback answer timed out")

    with monkeypatch.context() as fault:
        fault.setattr(rig.bot, "answer_callback_query", timeout)
        rig.click(card, data=data)
    assert rig.preview.call_count == 1
    if action == "preview":
        pending = rig.pending()
        assert pending is not None
        assert pending.arguments["result_ids"] == [cases.candidate_id(published.candidate_view, 1)]
        assert "等待确认" in card.text
    else:
        assert rig.pending() is None
        assert "没有执行" in card.text and card.reply_markup is None
    settled_text = card.text
    reopen(native, monkeypatch)
    rig.click(card, data=data)
    assert card.text == settled_text and rig.preview.call_count == 1
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM download_requests").fetchone()[0] == 0


def test_cancel_replacement_preview_reopens_the_original_button_selected_batch(rig, native, monkeypatch):
    search = rig.send("展示搜索结果", model=cases.presenter(cases.A))
    candidate = search.candidate_view
    original = rig.card_for(search, field="candidate_ref")
    assert rig.click(original, "e") == "选择已更新"
    assert rig.click(original, "i2") == "选择已更新"
    assert rig.click(original, "p") == "正在预检，尚未下载"
    first = rig.pending()
    assert first.arguments["result_ids"] == [cases.candidate_id(candidate, 2)]
    first_confirm = cases.button_data(original, prefix="agk:c:")

    selected = cases.candidate_id(candidate, 3)
    replacement = rig.send("改成第 3 个版本，还是先预览光鸭，不要立即下载。", model=NativeModel([
        f"print(mf.resources.download([{selected!r}], target='guangya'))",
    ]))
    assert replacement.approval and replacement.approval.plan_id != first.plan_id
    assert rig.pending().arguments["result_ids"] == [selected]
    revised_card = rig.card_for(replacement, field="approval")
    revised_confirm = cases.button_data(revised_card, prefix="agk:c:")
    assert "没有执行" in original.text and original.reply_markup is None
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    assert not candidate_messages(rig.bot) and rig.pending().plan_id == replacement.approval.plan_id
    assert rig.click(revised_card, prefix="agk:x:") == "已取消"
    assert "没有执行" in revised_card.text and revised_card.reply_markup is None

    _, model = reopen(native, monkeypatch)
    assert "已处理或被替代" in rig.click(original, data=first_confirm)
    assert "已处理或被替代" in rig.click(revised_card, data=revised_confirm)
    assert rig.pending() is None
    request = source("/agent_plan candidates")
    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    assert len(candidate_messages(rig.bot)) == 1, rig.bot.replies[-1][0]
    (recovered,) = candidate_messages(rig.bot)
    state = rig.load()
    assert state.metadata["ux_candidate_view"]["expires_at"] == candidate["expires_at"]
    assert state.metadata["ux_candidate_draft"]["candidate_ref"] == candidate["ref"]
    assert recovered.message_id not in (original.message_id, revised_card.message_id)
    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    assert candidate_messages(rig.bot) == [recovered]
    assert rig.click(recovered, "i4") == "选择已更新"
    assert rig.click(recovered, "p") == "正在预检，尚未下载"
    assert rig.pending().arguments["result_ids"] == [cases.candidate_id(candidate, 4)]
    assert rig.preview.call_count == 3
    model.stream.assert_not_called()
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM download_requests").fetchone()[0] == 0


@pytest.mark.parametrize("remote_applied", [False, True])
def test_explicit_candidate_recovery_after_unknown_new_send(rig, native, monkeypatch, remote_applied):
    send = rig.bot.send_message

    def timeout_candidate(chat_id, text, **kwargs):
        if "批选" not in text:
            return send(chat_id, text, **kwargs)
        if remote_applied:
            send(chat_id, text, **kwargs)
        raise requests.ReadTimeout("fixture candidate receipt lost")

    with monkeypatch.context() as broken:
        broken.setattr(rig.bot, "send_message", timeout_candidate)
        original = rig.send("找资源并展示十个版本", model=cases.presenter(cases.A))
    row = outbox_part("foreground:" + original.turn_id, "candidate_ref")
    assert row["status"] == "outcome_unknown" and not row["message_id"]
    assert "/agent_plan candidates" in rig.bot.replies[-1][0]
    old_cards = candidate_messages(rig.bot)
    assert len(old_cards) == int(remote_applied)
    old_card = old_cards[0] if old_cards else None
    old_button = None
    if old_card is not None:
        assert rig.click(old_card, "e") == "选择已更新"
        assert rig.click(old_card, "n") == "选择已更新"
        assert rig.click(old_card, "i9") == "选择已更新"
        old_button = cases.button_data(old_card, action="p")
    before = rig.load().metadata["ux_candidate_draft"]
    scope, model = reopen(native, monkeypatch)
    set_due(row)
    sent = len(rig.bot.sent)
    center.drain_telegram_notifications(event_key=row["event_key"])
    assert len(rig.bot.sent) == sent
    saved = get_notification(row["event_key"])
    assert saved and saved["status"] == "outcome_unknown"

    request = source("/agent_plan candidates")
    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    recovered, = [card for card in candidate_messages(rig.bot) if card not in old_cards]
    assert recovered.message_thread_id == 9
    view = rig.load().metadata["ux_candidate_view"]
    current = rig.load().metadata["ux_candidate_draft"]
    assert view["ref"] == original.candidate_view["ref"]
    assert view["expires_at"] == original.candidate_view["expires_at"]
    assert (current["page"], current["positions"], current["target"]) == (before["page"], before["positions"], before["target"])
    assert current["handle"] != before["handle"]

    sent_after_recovery = len(rig.bot.sent)
    agent_delivery.handle_agent_plan(rig.bot, request, telebot)
    assert len(rig.bot.sent) == sent_after_recovery
    if old_card is not None and old_button is not None:
        assert "已更新" in rig.click(old_card, data=old_button)
        assert "第 2/2" in recovered.text
    else:
        assert rig.click(recovered, "e") == "选择已更新"
        assert rig.click(recovered, "n") == "选择已更新"
        assert rig.click(recovered, "i9") == "选择已更新"
    expected = rig.load().metadata["ux_candidate_draft"]["positions"]
    assert 9 in expected
    assert rig.click(recovered, "p") == "正在预检，尚未下载"
    plan = rig.pending(owner=scope["owner"], sid=scope["session_id"])
    assert plan.arguments["result_ids"] == [cases.candidate_id(original.candidate_view, pos) for pos in expected]
    assert rig.preview.call_count == 1
    model.stream.assert_not_called()


@pytest.mark.parametrize("stopped", [False, True])
def test_old_candidate_button_points_to_the_frozen_plan_after_delivery_fault(rig, native, monkeypatch, stopped):
    search = rig.send("找资源并展示十个版本", model=cases.presenter(cases.A))
    original = rig.card_for(search, field="candidate_ref")
    assert rig.click(original, "e") == "选择已更新"
    if not rig.load().metadata["ux_candidate_draft"]["positions"]:
        assert rig.click(original, "i1") == "选择已更新"
    old_button = cases.button_data(original, action="p")
    if stopped:
        reject = TelegramAPIErrorFixture(403)
        with monkeypatch.context() as broken:
            broken.setattr(rig.bot, "edit_message_text", Mock(side_effect=reject))
            assert rig.click(original, "p") == "正在预检，尚未下载"
    else:
        rig.bot.fail_edit = "before"
        assert rig.click(original, "p") == "正在预检，尚未下载"
    result = rig.observed[-1]
    row = outbox_part("foreground:" + result.turn_id, "approval")
    assert row["status"] == ("failed" if stopped else "retry_wait")
    assert cases.button_data(original, action="p") == old_button
    frozen = rig.pending()
    assert "已冻结" in rig.bot.replies[-1][0] and "/agent_plan" in rig.bot.replies[-1][0]
    assert "已冻结" in rig.click(original, data=old_button)
    assert "/agent_plan" in rig.bot.answers[-1][1]
    assert rig.pending().plan_id == frozen.plan_id
    rig.preview.assert_called_once()

    scope, model = reopen(native, monkeypatch)
    agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan"), telebot)
    recovered, = [message for message in rig.bot.visible.values() if message.message_id != original.message_id
                  and message.reply_markup and any(button.callback_data.startswith("agk:x:")
                      for buttons in message.reply_markup.inline_keyboard for button in buttons)]
    same = rig.pending(owner=scope["owner"], sid=scope["session_id"])
    assert (same.plan_id, same.arguments, same.expires_at) == (frozen.plan_id, frozen.arguments, frozen.expires_at)
    confirm = cases.button_data(recovered, prefix="agk:c:")
    assert rig.click(recovered, prefix="agk:x:") == "已取消"
    assert "已取消" in recovered.text
    assert rig.pending() is None
    assert "已冻结" not in rig.click(original, data=old_button)
    set_due(row)
    center.deliver_agent_continuation_group(row["event_key"])
    if stopped:
        saved = get_notification(row["event_key"])
        assert saved and saved["status"] == "failed"
    else:
        assert original.reply_markup is None and "已失效" in original.text
    assert "已取消" in recovered.text
    assert "已处理或被替代" in rig.click(recovered, data=confirm)
    rig.preview.assert_called_once()
    model.stream.assert_not_called()


@pytest.mark.parametrize("replacement", [False, True])
def test_queued_candidate_recovery_preserves_batch_identity(rig, monkeypatch, replacement):
    old = rig.send("展示本次搜索结果", model=cases.presenter(cases.A))
    old_card = rig.card_for(old, field="candidate_ref")
    original_send = rig.bot.send_message

    def rate_limit_card(chat_id, text, **kwargs):
        if "批选" in text:
            raise TelegramAPIErrorFixture(429)
        return original_send(chat_id, text, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(rig.bot, "send_message", rate_limit_card)
        agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
    old_draft = rig.load().metadata["ux_candidate_draft"]
    row = outbox_part(old_draft["delivery_id"], "candidate_recovery_from")
    assert row["status"] == "retry_wait"

    latest_card = None
    if replacement:
        latest = rig.send("展示另一批候选", model=cases.presenter(cases.B))
        latest_card = rig.card_for(latest, field="candidate_ref")
        reply = source("/agent_plan candidates")
        reply.reply_to_message = old_card
        agent_delivery.handle_agent_plan(rig.bot, reply, telebot)
        assert "被新搜索替代" in rig.bot.replies[-1][0]
    else:
        sent = len(rig.bot.sent)
        agent_delivery.handle_agent_plan(rig.bot, source("/agent_plan candidates"), telebot)
        assert "自动重试" in rig.bot.replies[-1][0] and len(rig.bot.sent) == sent
        assert rig.load().metadata["ux_candidate_draft"] == old_draft
        latest = old

    snapshot = rig.load().metadata["ux_candidate_draft"]
    sent = len(rig.bot.sent)
    set_due(row)
    outcome = center.deliver_agent_continuation_group(row["event_key"])
    assert rig.load().metadata["ux_candidate_draft"] == snapshot
    if replacement:
        assert outcome.status == "failed" and len(rig.bot.sent) == sent
    else:
        assert outcome.delivered and len(rig.bot.sent) == sent + 1
        saved = get_notification(row["event_key"])
        assert saved and saved["message_id"]
        latest_card = rig.bot.visible[saved["message_id"]]
    assert latest_card is not None
    assert rig.click(latest_card, "e") == "选择已更新"
    assert rig.click(latest_card, "n") == "选择已更新"
    assert rig.click(latest_card, "i9") == "选择已更新"
    positions = rig.load().metadata["ux_candidate_draft"]["positions"]
    assert 9 in positions
    assert rig.click(latest_card, "p") == "正在预检，尚未下载"
    assert rig.pending().arguments["result_ids"] == [cases.candidate_id(latest.candidate_view, i) for i in positions]
    rig.preview.assert_called_once()
