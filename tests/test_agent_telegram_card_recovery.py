"""真实 TG 入口与 SQLite outbox 的候选、确认卡恢复。"""
from __future__ import annotations

import itertools
import json
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
import telebot

from app import database as db
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.session import AgentSession
from app.agent.transports import TelegramKernelTransport, TransportInputError
from app.bot import agent_adapter, agent_delivery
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
