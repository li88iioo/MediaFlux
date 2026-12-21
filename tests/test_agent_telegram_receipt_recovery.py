"""真实 Telegram 确认与续行回调在冷 SQLite 下恢复已知结果。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import copy as copy_message
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest
import telebot

from app import database as db
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.session import AgentSession
from app.bot import agent_adapter, agent_delivery, agent_recovery
from app.modules import telegram_notification_center as center
from app.repositories.telegram_notifications import _MAX_ATTEMPTS
from tests import test_agent_candidate_reply_recovery as cases
from tests.support import initialized_web_runtime
from tests.telegram_delivery_test_harness import offline_telegram_delivery
from tests.test_agent_confirmation_recovery import (
    _GOAL,
    ContinueModel,
    _message,
    _prepare_confirmation,
)
from tests.test_agent_continuation_telegram import TelegramAPIErrorFixture
from tests.test_agent_kernel_telegram_adapter import Call
from tests.test_pending_explanation_transports import NativeRuntime

native = cases.native
rig = cases.rig


def outbox_rows():
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM telegram_notification_outbox ORDER BY id")]


def confirm_receipts():
    return [row for row in outbox_rows()
            if "已改名" in json.loads(row["event_json"]).get("_agent_continuation_delivery", {}).get("html", "")]


def additional_plan_card(runtime, bot, card, *, owner, session_id):
    result = agent_delivery.publish_current_plan(
        runtime, owner=owner, session_id=session_id, delivery_route={"chat_id": "-100", "message_thread_id": 9},
        request_id="additional-plan-card",
    )
    assert result is not None and result.delivered
    copy, = [item for item in bot.visible.values() if item.reply_markup and item is not card]
    return copy


def test_discard_rolls_back_ticket_and_retries_on_each_original_card(monkeypatch):
    with initialized_web_runtime():
        runtime = NativeRuntime()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        bot = cases.VisibleBot()
        with offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret="discard-transaction-local"):
            message = _message("预览改名，等我点确认后再执行。", 52025)
            owner, session_id, _ = agent_adapter._session_for_source(-100, 7, message)
            scope = {"owner": owner, "session_id": session_id}
            assert agent_adapter.handle_agent_message(bot, telebot, message)
            card, = [item for item in bot.visible.values() if item.reply_markup]
            copy = additional_plan_card(runtime, bot, card, **scope)
            discard = Call(cases.button_data(card, prefix="agk:x:"), card)
            stale_confirm = Call(cases.button_data(copy, prefix="agk:c:"), copy)
            plan_id = discard.data.rsplit(":", 1)[-1]
            assert stale_confirm.data.endswith(plan_id)
            original_edits = bot.edits.copy()
            original_outbox = outbox_rows()
            with db.get_conn() as conn:
                conn.execute("""CREATE TRIGGER abort_discard_state BEFORE UPDATE ON agent_kernel_sessions
                    BEGIN SELECT RAISE(ABORT, 'session write unavailable'); END""")
            try:
                agent_adapter.handle_agent_callback(bot, discard, telebot)
                assert "暂时无法核实" in bot.answers[-1][1]
            finally:
                with db.get_conn() as conn:
                    conn.execute("DROP TRIGGER abort_discard_state")

            runtime.reopen()
            pending = asyncio.run(runtime.session.pipeline.get_pending_plan(**scope))
            assert pending and pending.plan_id == plan_id
            assert (bot.edits, outbox_rows()) == (original_edits, original_outbox)
            assert card.reply_markup and copy.reply_markup and not runtime.writes

            agent_adapter.handle_agent_callback(bot, discard, telebot)
            assert bot.answers[-1][1] == "已取消"
            assert asyncio.run(runtime.session.pipeline.get_pending_plan(**scope)) is None
            assert {entry[2] for entry in bot.edits[len(original_edits):]} == {card.message_id, copy.message_id}
            assert len(bot.edits) - len(original_edits) == 2
            assert all(item.text == agent_delivery.PLAN_CANCELLED_TEXT and not item.reply_markup for item in (card, copy))

            after = outbox_rows(), bot.edits.copy()
            runtime.reopen()
            agent_adapter.handle_agent_callback(bot, discard, telebot)
            assert bot.answers[-1][1] == "已取消"
            agent_adapter.handle_agent_callback(bot, stale_confirm, telebot)
            assert (outbox_rows(), bot.edits) == after and not runtime.writes


@pytest.mark.parametrize("recovery", ["cold-drain", "old-button", "new-card"])
def test_telegram_cancel_recovers_missing_settlement_without_writes(monkeypatch, recovery):
    with initialized_web_runtime():
        runtime = NativeRuntime()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        bot = cases.VisibleBot()
        with offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret="audit5-test-key"):
            message = _message("预览改名，等我点确认后再执行。", 52021)
            owner, sid, _ = agent_adapter._session_for_source(-100, 7, message)
            assert agent_adapter.handle_agent_message(bot, telebot, message)
            card, = [item for item in bot.visible.values() if item.reply_markup]
            copy = additional_plan_card(runtime, bot, card, owner=owner, session_id=sid)
            original_cancel = Call(cases.button_data(card, prefix="agk:x:"), card)
            obsolete_confirm = Call(cases.button_data(copy, prefix="agk:c:"), copy)
            original_cancel.id, obsolete_confirm.id = "cancel-before-enqueue", "confirm-after-cancel"
            delivered_cards = outbox_rows()
            with monkeypatch.context() as fault:
                def enqueue_unavailable(*_args, **_kwargs):
                    raise sqlite3.OperationalError("offline outbox write unavailable")

                fault.setattr(center, "enqueue_agent_delivery_parts", enqueue_unavailable)
                agent_adapter.handle_agent_callback(bot, original_cancel, telebot)
            assert bot.answers[-1][1] == "已取消"
            assert card.reply_markup and copy.reply_markup
            assert asyncio.run(runtime.session.pipeline.get_pending_plan(owner=owner, session_id=sid)) is None
            assert outbox_rows() == delivered_cards
            runtime.reopen()
            replacement_plan_id = ""
            if recovery == "old-button":
                agent_adapter.handle_agent_callback(bot, obsolete_confirm, telebot)
            else:
                if recovery == "new-card":
                    runtime.once_call = True
                    runtime.call_arguments = '{"step":2}'
                    replacement_plan_id = runtime.preview(owner, sid).plan_id
                    result = agent_delivery.publish_current_plan(
                        runtime, owner=owner, session_id=sid, delivery_route={"chat_id": "-100", "message_thread_id": 9},
                        request_id="cancelled-copy-replaced", expected_plan_id=replacement_plan_id,
                        page=0, edit_message_id=copy.message_id,
                    )
                    assert result is not None and result.delivered
                # 冷启动的 dispatcher 清零轮询时钟，且不依赖用户再点旧卡。
                monkeypatch.setattr(center, "_next_plan_recovery_at", 0.0)
                center.drain_telegram_notifications()
            assert card.text == agent_delivery.PLAN_CANCELLED_TEXT and card.reply_markup is None
            if replacement_plan_id:
                assert cases.button_data(copy, prefix="agk:c:").endswith(replacement_plan_id)
                assert any(row["status"] == "suppressed" and row["message_id"] == copy.message_id for row in outbox_rows())
            else:
                assert copy.text == agent_delivery.PLAN_CANCELLED_TEXT and copy.reply_markup is None
            before = outbox_rows(), bot.edits.copy()
            agent_adapter.handle_agent_callback(bot, original_cancel, telebot)
            agent_adapter.handle_agent_callback(bot, obsolete_confirm, telebot)
            center.drain_telegram_notifications()
            assert (outbox_rows(), bot.edits) == before
            assert not runtime.writes


def test_explicitly_refreshing_cancelled_card_recovers_its_terminal_edit_after_outage(monkeypatch):
    with initialized_web_runtime():
        runtime = NativeRuntime()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        bot = cases.VisibleBot()
        with offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret="cancelled-card-outage"):
            message = _message("预览改名，等我点确认后再执行。", 52023)
            owner, session_id, _ = agent_adapter._session_for_source(-100, 7, message)
            scope = {"owner": owner, "session_id": session_id}
            assert agent_adapter.handle_agent_message(bot, telebot, message)
            card, = [item for item in bot.visible.values() if item.reply_markup]
            copy = additional_plan_card(runtime, bot, card, **scope)
            discard = Call(cases.button_data(card, prefix="agk:x:"), card)
            refresh = Call(cases.button_data(card, prefix="agk:r:"), card)
            other_refresh = Call(cases.button_data(copy, prefix="agk:r:"), copy)
            discard.id, refresh.id, other_refresh.id = "discard-after-preview", "refresh-cancelled", "refresh-reassigned"
            edit = bot.edit_message_text

            def unavailable(text, chat_id, message_id, **kwargs):
                if text == agent_delivery.PLAN_CANCELLED_TEXT:
                    raise TimeoutError("offline Telegram edit timed out")
                return edit(text, chat_id, message_id, **kwargs)

            with monkeypatch.context() as outage:
                outage.setattr(bot, "edit_message_text", unavailable)
                agent_adapter.handle_agent_callback(bot, discard, telebot)
                assert bot.answers[-1][1] == "已取消"
                for _ in range(_MAX_ATTEMPTS - 1):
                    with db.get_conn() as conn:
                        conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at=? WHERE status='retry_wait'",
                                     ("2000-01-01 00:00:00",))
                    center.drain_telegram_notifications()

            failed = {row["message_id"]: row for row in outbox_rows() if row["status"] == "failed"}
            assert set(failed) == {card.message_id, copy.message_id}
            assert all(row["attempts"] == _MAX_ATTEMPTS for row in failed.values())
            assert card.reply_markup and copy.reply_markup
            assert asyncio.run(runtime.session.pipeline.get_pending_plan(**scope)) is None

            runtime.reopen()
            writes, wires, sent = len(runtime.writes), len(runtime.wires), bot.sent.copy()
            center.drain_telegram_notifications()
            assert card.reply_markup and copy.reply_markup
            agent_adapter.handle_agent_callback(bot, refresh, telebot)
            assert card.text == agent_delivery.PLAN_CANCELLED_TEXT and card.reply_markup is None
            assert bot.answers[-1][1] == "计划已取消，原卡状态已更新。"
            assert copy.reply_markup
            rows = {row["id"]: row for row in outbox_rows()}
            repaired = rows[failed[card.message_id]["id"]]
            assert repaired["status"] == "sent" and repaired["message_id"] == card.message_id
            assert repaired["event_json"] == failed[card.message_id]["event_json"]
            assert rows[failed[copy.message_id]["id"]] == failed[copy.message_id]
            edits = bot.edits.copy()
            agent_adapter.handle_agent_callback(bot, refresh, telebot)
            assert bot.edits == edits and bot.sent == sent
            assert len(runtime.writes) == writes == 0 and len(runtime.wires) == wires

            runtime.once_call = True
            runtime.call_arguments = '{"step":2}'
            replacement = runtime.preview(owner, session_id)
            result = agent_delivery.publish_current_plan(
                runtime, **scope, delivery_route={"chat_id": "-100", "message_thread_id": 9},
                request_id="replace-failed-copy", expected_plan_id=replacement.plan_id, page=0,
                edit_message_id=copy.message_id,
            )
            assert result is not None and result.delivered
            edits, rows = bot.edits.copy(), outbox_rows()
            agent_adapter.handle_agent_callback(bot, other_refresh, telebot)
            assert cases.button_data(copy, prefix="agk:c:").endswith(replacement.plan_id)
            assert (bot.edits, outbox_rows()) == (edits, rows)
            assert not runtime.writes


@pytest.mark.parametrize("order", [
    "already_delivered", "late_receipt", "reassigned", "cold-drain", "cold-reassigned", "cold-reset",
])
def test_confirm_retires_other_plan_cards_without_replacing_the_execution_receipt(monkeypatch, order):
    with initialized_web_runtime():
        runtime = NativeRuntime()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        bot = cases.VisibleBot()
        with offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret="audit5-test-key"):
            message = _message("预览改名，等我点确认后再执行。", 52011)
            owner, sid, _ = agent_adapter._session_for_source(-100, 7, message)
            assert agent_adapter.handle_agent_message(bot, telebot, message)
            original, = [m for m in bot.visible.values() if m.reply_markup]
            original_id = original.message_id
            plan = asyncio.run(runtime.session.pipeline.get_pending_plan(owner=owner, session_id=sid))
            assert plan and not runtime.writes
            confirm = Call(cases.button_data(original, prefix="agk:c:"), original)
            confirm.id = "confirm-with-redisplayed-cards"
            redisplayed = []
            send = bot.send_message

            def track_redisplay(chat_id, text, **kwargs):
                if "此前投递" not in text:
                    return send(chat_id, text, **kwargs)
                assert kwargs["reply_markup"] is not None
                if order == "late_receipt":
                    agent_adapter.handle_agent_callback(bot, confirm, telebot)
                    assert len(runtime.writes) == 1
                copy = send(chat_id, text, **kwargs)
                redisplayed.append(copy)
                return copy

            monkeypatch.setattr(bot, "send_message", track_redisplay)
            agent_delivery.handle_agent_plan(bot, _message("/agent_plan", 52012), telebot)
            copy, = redisplayed
            stale_click = Call(cases.button_data(copy, prefix="agk:c:") if copy.reply_markup else confirm.data, copy)
            stale_click.id = "stale-confirm-copy"
            if order == "reassigned":
                publish = agent_delivery.publish_payload

                def defer_retirement(payload, *, progress=None):
                    if payload["delivery_id"].startswith("plan-confirmed:"):
                        return center.publish_agent_continuation_parts(payload, wake=False)
                    return publish(payload, progress=progress)

                monkeypatch.setattr(agent_delivery, "publish_payload", defer_retirement)
            if order.startswith("cold-"):
                enqueue = center.enqueue_agent_delivery_parts

                def fail_copy(rows, **kwargs):
                    part = json.loads(rows[0]["event_json"])["_agent_continuation_delivery"]
                    if part["delivery_id"].startswith("plan-confirmed:"):
                        raise sqlite3.OperationalError("isolated copy registration failure")
                    return enqueue(rows, **kwargs)

                with monkeypatch.context() as fault:
                    fault.setattr(center, "enqueue_agent_delivery_parts", fail_copy)
                    agent_adapter.handle_agent_callback(bot, confirm, telebot)
                assert copy.reply_markup and len(confirm_receipts()) == 1
                runtime.reopen()
                if order == "cold-reset":
                    asyncio.run(runtime.store.reset_session(owner=owner, session_id=sid))
                monkeypatch.setattr(center, "_next_plan_recovery_at", 0.0)
            elif order != "late_receipt":
                assert copy.reply_markup is not None
                agent_adapter.handle_agent_callback(bot, confirm, telebot)
            replacement_id = ""
            if order in {"reassigned", "cold-reassigned"}:
                assert copy.reply_markup is not None
                runtime.once_call = True
                runtime.call_arguments = '{"step":2}'
                replacement_id = runtime.preview(owner, sid).plan_id
                result = agent_delivery.publish_current_plan(
                    runtime, owner=owner, session_id=sid, delivery_route={"chat_id": "-100", "message_thread_id": 9},
                    request_id="reassign-copy", expected_plan_id=replacement_id, page=0, edit_message_id=copy.message_id,
                )
                assert result is not None and result.delivered
            center.drain_telegram_notifications()

            primary = bot.visible[original_id]
            assert "已改名" in primary.text and primary.message_thread_id == copy.message_thread_id == 9
            assert primary.reply_markup is None
            assert len(runtime.writes) == 1
            assert any(row["status"] == "sent" and row["message_id"] == original_id for row in confirm_receipts())
            current = asyncio.run(runtime.session.pipeline.get_pending_plan(owner=owner, session_id=sid))
            if replacement_id:
                assert current and current.plan_id == replacement_id != plan.plan_id
                assert cases.button_data(copy, prefix="agk:c:").endswith(current.plan_id)
                assert any(row["status"] == "suppressed" and row["message_id"] == copy.message_id for row in outbox_rows())
            elif order == "cold-reset":
                assert current is None and copy.reply_markup
                assert not any(json.loads(row["event_json"])["_agent_continuation_delivery"]["delivery_id"]
                               .startswith("plan-confirmed:") for row in outbox_rows())
            else:
                assert current is None and copy.reply_markup is None
                assert copy.text == agent_delivery.PLAN_CONFIRMED_TEXT
            before = bot.edits.copy(), outbox_rows()
            wire_count = len(runtime.wires)
            monkeypatch.setattr(center, "_next_plan_recovery_at", 0.0)
            center.drain_telegram_notifications()
            agent_adapter.handle_agent_callback(bot, stale_click, telebot)
            assert (bot.edits, outbox_rows()) == before
            assert len(runtime.writes) == 1 and len(runtime.wires) == wire_count


@pytest.mark.parametrize("retry", [None, "same-event", "new-click", "republish", "queued", "reset", "replacement",
                                   "secondary-retries", "secondary-confirms"])
def test_telegram_confirmation_receipt_delivers_once_on_the_original_card(monkeypatch, tmp_path, retry):
    source, target = tmp_path / "original.mkv", tmp_path / "renamed.mkv"
    source.write_text("media")

    class FileWrites(list):
        def append(self, value):
            source.rename(target)
            super().append(value)

    with initialized_web_runtime():
        runtime = NativeRuntime()
        runtime.writes = FileWrites()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        bot = cases.VisibleBot()
        with offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret="audit5-test-key"):
            message = _message("预览改名，等我点确认后再执行。", 52001)
            owner, sid, _ = agent_adapter._session_for_source(-100, 7, message)
            assert agent_adapter.handle_agent_message(bot, telebot, message)
            card, = [item for item in bot.visible.values() if item.reply_markup]
            assert card.message_thread_id == 9
            approval = asyncio.run(runtime.session.pipeline.get_pending_plan(owner=owner, session_id=sid))
            assert approval is not None and source.exists() and not runtime.writes
            retry_card = card
            if retry in {"secondary-retries", "secondary-confirms"}:
                retry_card = additional_plan_card(runtime, bot, card, owner=owner, session_id=sid)
                if retry == "secondary-confirms":
                    card, retry_card = retry_card, card
            confirm = cases.button_data(card, prefix="agk:c:")
            republish = cases.button_data(card, prefix="agk:r:")
            callback = Call(confirm, card)
            callback.id = "audit5-confirm-receipt"

            queued = None
            if retry == "queued":
                edit = bot.edit_message_text
                with monkeypatch.context() as fault:
                    def rate_limit_receipt(text, chat_id, message_id, **kwargs):
                        if message_id == card.message_id:
                            raise TelegramAPIErrorFixture(429)
                        return edit(text, chat_id, message_id, **kwargs)

                    fault.setattr(bot, "edit_message_text", rate_limit_receipt)
                    agent_adapter.handle_agent_callback(bot, callback, telebot)
                queued, = confirm_receipts()
                assert queued["status"] == "retry_wait"
            elif retry:
                with monkeypatch.context() as fault:
                    def enqueue_unavailable(*_args, **_kwargs):
                        raise sqlite3.OperationalError("offline outbox write unavailable")

                    fault.setattr(center, "enqueue_agent_delivery_parts", enqueue_unavailable)
                    agent_adapter.handle_agent_callback(bot, callback, telebot)
                assert "Telegram 交付登记失败" in bot.replies[-1][0] and "重发确认卡" in bot.replies[-1][0]
                assert confirm_receipts() == [] and bot.visible[card.message_id].reply_markup is not None
            else:
                agent_adapter.handle_agent_callback(bot, callback, telebot)
            assert len(runtime.writes) == 1 and not source.exists() and target.read_text() == "media"
            assert asyncio.run(runtime.session.pipeline.get_pending_plan(owner=owner, session_id=sid)) is None
            wire_count = len(runtime.wires)

            runtime.reopen()
            if retry == "reset":
                asyncio.run(runtime.store.reset_session(owner=owner, session_id=sid))
                agent_adapter.handle_agent_callback(bot, callback, telebot)
                assert "已处理或被替代" in bot.answers[-1][1]
                assert len(runtime.writes) == 1 and len(runtime.wires) == wire_count and not confirm_receipts()
                return
            if retry == "replacement":
                state = asyncio.run(runtime.store.load(owner=owner, session_id=sid))
                published = agent_delivery.publish_payload({
                    "version": 1, "owner": owner, "session_id": sid, "lifecycle_id": state.lifecycle_id,
                    "delivery_id": "newer-result", "delivery_route": {"chat_id": "-100", "message_thread_id": 9},
                    "parts": [{"html": "后续任务的回执", "edit_message_id": card.message_id}],
                })
                assert published.delivered
                agent_adapter.handle_agent_callback(bot, callback, telebot)
                receipt, = confirm_receipts()
                assert receipt["status"] == "sent" and receipt["message_id"] != card.message_id
                assert bot.visible[card.message_id].text == "后续任务的回执"
                assert bot.visible[receipt["message_id"]].message_thread_id == 9
                assert f'#{receipt["message_id"]}' in bot.answers[-1][1]
                edits = bot.edits.copy()
                agent_adapter.handle_agent_callback(bot, callback, telebot)
                assert confirm_receipts() == [receipt] and bot.edits == edits
                assert len(runtime.writes) == 1 and len(runtime.wires) == wire_count
                return
            if retry:
                if retry_card is not card:
                    callback = Call(cases.button_data(retry_card, prefix="agk:c:"), retry_card)
                if retry == "republish":
                    callback.data = republish
                if retry != "same-event":
                    callback.id = "audit5-confirm-new-click"
                if retry == "new-click":
                    with monkeypatch.context() as fault:
                        async def history_unavailable(**_kwargs):
                            raise sqlite3.OperationalError("offline journal read unavailable")

                        fault.setattr(runtime.store, "list_events", history_unavailable)
                        agent_adapter.handle_agent_callback(bot, callback, telebot)
                    assert "暂无法核实" in bot.answers[-1][1]
                    assert not confirm_receipts() and len(runtime.writes) == 1
                if queued:
                    with db.get_conn() as conn:
                        conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at=? WHERE id=?",
                                     ("2000-01-01 00:00:00", queued["id"]))
                agent_adapter.handle_agent_callback(bot, callback, telebot)

            receipt, = confirm_receipts()
            assert receipt["status"] == "sent" and receipt["message_id"] == card.message_id
            if queued:
                assert receipt["id"] == queued["id"] and receipt["event_json"] == queued["event_json"]
            assert "已改名" in bot.visible[card.message_id].text and bot.visible[card.message_id].reply_markup is None
            assert bot.visible[card.message_id].message_thread_id == 9
            if retry_card is not card:
                assert retry_card.text == agent_delivery.PLAN_CONFIRMED_TEXT and retry_card.reply_markup is None
                assert f"#{card.message_id}" in bot.answers[-1][1]
            edits = list(bot.edits)
            agent_adapter.handle_agent_callback(bot, callback, telebot)
            assert confirm_receipts() == [receipt] and bot.edits == edits
            assert len(runtime.writes) == 1 and len(runtime.wires) == wire_count


@pytest.mark.parametrize("ending", ["restored", "legacy", "rejected", "replaced", "target-gone"])
def test_explicit_confirmation_edit_retry_after_exhaustion(monkeypatch, tmp_path, ending):
    source, target = tmp_path / "original.mkv", tmp_path / "renamed.mkv"
    source.write_text("media")

    class FileWrites(list):
        def append(self, value):
            source.rename(target)
            super().append(value)

    with initialized_web_runtime():
        runtime = NativeRuntime()
        runtime.writes = FileWrites()
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        bot = cases.VisibleBot()
        with offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret="confirm-outage-local"):
            message = _message("预览改名，等我点确认后再执行。", 52031)
            owner, session_id, _ = agent_adapter._session_for_source(-100, 7, message)
            assert agent_adapter.handle_agent_message(bot, telebot, message)
            card, = [item for item in bot.visible.values() if item.reply_markup]
            confirm = Call(cases.button_data(card, prefix="agk:c:"), card)
            republish = Call(cases.button_data(card, prefix="agk:r:"), card)
            confirm.id, republish.id = "confirm-before-outage", "republish-after-outage"
            attempts = []
            edit = bot.edit_message_text

            def offline_edit(text, chat_id, message_id, **kwargs):
                if "已改名" in text:
                    attempts.append(message_id)
                    if ending == "rejected" and len(attempts) == _MAX_ATTEMPTS:
                        raise TelegramAPIErrorFixture(403)
                    raise TimeoutError("connection interrupted")
                return edit(text, chat_id, message_id, **kwargs)

            with monkeypatch.context() as outage:
                outage.setattr(bot, "edit_message_text", offline_edit)
                agent_adapter.handle_agent_callback(bot, confirm, telebot)
                for _ in range(_MAX_ATTEMPTS - 1):
                    queued, = confirm_receipts()
                    assert queued["status"] == "retry_wait"
                    with db.get_conn() as conn:
                        conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at=? WHERE id=?",
                                     ("2000-01-01 00:00:00", queued["id"]))
                    center.drain_telegram_notifications(limit=1, event_key=queued["event_key"])
            failed, = confirm_receipts()
            assert failed["status"] == "failed" and failed["message_id"] == card.message_id
            assert attempts == [card.message_id] * _MAX_ATTEMPTS
            if ending == "legacy":
                # 旧版通知保留原 outbox 格式及裸异常类型。
                with db.get_conn() as conn:
                    conn.execute("UPDATE telegram_notification_outbox SET last_error='TimeoutError' WHERE id=?",
                                 (failed["id"],))
            runtime.reopen()
            wire_count = len(runtime.wires)
            skipped_edits = bot.edits.copy()
            agent_adapter.handle_agent_callback(bot, confirm, telebot)
            assert bot.edits == skipped_edits
            if ending == "replaced":
                state = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
                assert agent_delivery.publish_payload({
                    "version": 1, "owner": owner, "session_id": session_id, "lifecycle_id": state.lifecycle_id,
                    "delivery_id": "messages-taken-over", "delivery_route": {"chat_id": "-100", "message_thread_id": 9},
                    "parts": [{"html": "后续任务的回执", "edit_message_id": card.message_id}],
                }).delivered
            if ending == "target-gone":
                def missing_edit(*_args, **_kwargs):
                    error = TelegramAPIErrorFixture(400)
                    error.result_json["description"] = "message to edit not found"
                    raise error

                monkeypatch.setattr(bot, "edit_message_text", missing_edit)

            before = len(bot.edits), bot.sent.copy()
            agent_adapter.handle_agent_callback(bot, republish, telebot)
            recovered, = confirm_receipts()
            assert (recovered["id"], recovered["event_json"], recovered["message_id"]) == (
                failed["id"], failed["event_json"], card.message_id,
            )
            if ending in {"restored", "legacy"}:
                assert recovered["status"] == "sent" and not card.reply_markup and "已改名" in card.text
                assert len(bot.edits) == before[0] + 1
            else:
                assert recovered["status"] == ("suppressed" if ending == "target-gone" else "failed")
                assert len(bot.edits) == before[0]
                if ending == "replaced":
                    assert card.text == "后续任务的回执"

            edits = bot.edits.copy()
            agent_adapter.handle_agent_callback(bot, republish, telebot)
            assert bot.edits == edits and bot.sent == before[1]
            assert confirm_receipts() == [recovered]
            assert len(runtime.writes) == 1 and len(runtime.wires) == wire_count
            assert not source.exists() and target.read_text() == "media"


@pytest.mark.parametrize(("grant", "recovery"), [
    (False, "already_delivered"), (True, "already_delivered"), (True, "same-update"),
    (False, "new-click"), (True, "task"), (True, "reset"), (True, "without-terminal"), (True, "legacy-update"),
    (True, "concurrent-registration"), (False, "next-task"),
])
def test_telegram_redelivered_task_resume_reports_original_acceptance(rig, native, monkeypatch, grant, recovery):
    clock = _prepare_confirmation(rig, monkeypatch)
    assert rig.send(_GOAL).status == "approval_required"
    plan = rig.pending()
    assert plan is not None
    clock[0] = plan.expires_at + 1
    if grant:
        spent = rig.load().metadata["read_wait"]["budget"]["model_spent"]
        rig.session.limits = replace(rig.session.limits, max_model_rounds=spent)
    rig.session.model = model = ContinueModel()
    agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51001), telebot)
    card = list(rig.bot.visible.values())[-1]
    assert card.message_thread_id == 9 and card.reply_markup
    callback = Call(cases.button_data(card, prefix="agk:t:", action="g" if grant else "r"), card)
    callback.id = "audit5-resume-same-update"

    body = "已从持久检查点继续"
    enqueue = center.enqueue_agent_delivery_parts
    rejected = []
    interleaved = []

    def fail_terminal(rows, **kwargs):
        part = json.loads(rows[0]["event_json"])["_agent_continuation_delivery"]
        if body in part["html"]:
            if recovery == "concurrent-registration":
                if not interleaved:
                    interleaved.append(part["delivery_id"])
                    agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51005), telebot)
            elif recovery != "already_delivered":
                rejected.append(part["delivery_id"])
                raise sqlite3.OperationalError("isolated terminal registration failure")
        return enqueue(rows, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(center, "enqueue_agent_delivery_parts", fail_terminal)
        if recovery == "legacy-update":
            resume = rig.session.resume_task
            fault.setattr(rig.session, "resume_task",
                          lambda **params: resume(**{**params, "request_id": "tgcb_" + callback.id}))
        agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
    assert len(model.requests) == 1
    snapshot = rig.load()
    record = snapshot.metadata["read_wait"]
    receipt, = record["resume_requests"]
    assert receipt["channel"] == "telegram" and receipt["grant"] is grant
    assert len(record.get("budget_grants", [])) == int(grant)
    delivery_id = "foreground:" + receipt["turn_id"]
    assert interleaved == ([delivery_id] if recovery == "concurrent-registration" else [])
    assert rejected == ([] if recovery in {"already_delivered", "concurrent-registration"} else [delivery_id])
    if recovery == "next-task":
        new_goal = "停止原任务，另外建立一个下载器检查任务。"
        obligations = [{"id": "config", "description": "核对下载器", "required": True,
                        "acceptance": {"kind": "observed_component", "component": "qbittorrent"}}]
        rig.send(new_goal, model=cases.resource_tests.ScriptModel(
            "from mf import session\n"
            f"session.cancel_task(source={new_goal!r})\n"
            f"session.start_task({new_goal!r}, [], {obligations!r}, source={new_goal!r})\n"
        ))
        snapshot = rig.load()
        assert snapshot.metadata["task"]["task_id"] != receipt["task"]["task_id"]
        assert snapshot.metadata["read_wait"]["task_id"] == snapshot.metadata["task"]["task_id"]
    cold = SQLiteKernelStore(secret_provider=lambda: cases.resource_tests.SECRET)
    pipeline = native.pipeline(cold)
    session = AgentSession(model=model, catalog=pipeline.catalog, pipeline=pipeline, state_store=cold,
                           journal=cold, limits=rig.session.limits)
    session.continuation_binding = rig.session.continuation_binding

    def unexpected_resume(**_kwargs):
        pytest.fail("收据恢复不应调用任务续行入口")

    monkeypatch.setattr(session, "resume_task", unexpected_resume)
    monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime",
                        lambda: SimpleNamespace(store=cold, session=session))
    scope = {"owner": snapshot.owner, "session_id": snapshot.session_id}
    rows_before = outbox_rows()
    events = asyncio.run(cold.list_events(**scope, request_id=receipt["request_id"], turn_id=receipt["turn_id"]))
    assert events[-1]["type"] == "turn.completed" and body in events[-1]["payload"]["answer"]

    if rejected:
        assert not any(body in message.text for message in rig.bot.visible.values())
        wrong_topic = copy_message(card)
        wrong_topic.message_thread_id = 10
        wrong_command = _message("/agent_task", 51002)
        wrong_command.message_thread_id = 10
        assert agent_adapter._session_for_source(-100, 7, wrong_command)[1] == snapshot.session_id
        agent_adapter.handle_agent_callback(rig.bot, Call(callback.data, wrong_topic), telebot)
        assert "不属于当前话题" in rig.bot.answers[-1][1]
        agent_recovery.handle_agent_task(rig.bot, wrong_command, telebot)
        assert outbox_rows() == rows_before and not any(body in m.text for m in rig.bot.visible.values())

    if recovery == "reset":
        reset = asyncio.run(cold.reset_session(**scope))
        assert reset.lifecycle_id != snapshot.lifecycle_id
        agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
        assert "已过期" in rig.bot.answers[-1][1]
        agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51003), telebot)
        assert outbox_rows() == rows_before and not any(body in m.text for m in rig.bot.visible.values())
        assert asyncio.run(cold.load(**scope)) == reset and len(model.requests) == 1
        return
    if recovery == "without-terminal":
        with db.get_conn() as conn:
            conn.execute("DELETE FROM agent_kernel_events WHERE event_id=?", (events[-1]["event_id"],))
        agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
        assert "已受理" in rig.bot.answers[-1][1]
        agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51003), telebot)
        assert outbox_rows() == rows_before and not any(body in m.text for m in rig.bot.visible.values())
        assert asyncio.run(cold.load(**scope)) == snapshot and len(model.requests) == 1
        return

    if recovery in {"task", "next-task"}:
        agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51003), telebot)
    else:
        if recovery == "new-click":
            callback.id = "audit5-resume-new-update"
        agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
    rendered, = [message for message in rig.bot.visible.values() if body in message.text]
    assert rendered.message_thread_id == 9
    result, = [row for row in outbox_rows()
               if json.loads(row["event_json"])["_agent_continuation_delivery"]["delivery_id"] == delivery_id]
    assert result["status"] == "sent" and result["message_id"] == rendered.message_id
    before = outbox_rows(), rig.bot.edits.copy()
    agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
    assert "已受理" in rig.bot.answers[-1][1]
    agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51004), telebot)
    assert (outbox_rows(), rig.bot.edits) == before
    assert asyncio.run(cold.load(**scope)) == snapshot and len(model.requests) == 1


@pytest.mark.parametrize(("change", "expected"), [
    ("increase", "当前任务不可再追加额度"),
    ("decrease", "原任务累计额度已耗尽"),
    ("missing", "原任务缺少可恢复的预算记录"),
    ("unbound", "当前任务恢复运行时不可用"),
])
def test_telegram_resume_shows_known_budget_rejection_after_settings_change(rig, monkeypatch, change, expected):
    grant = change == "increase"
    clock = _prepare_confirmation(rig, monkeypatch)
    assert rig.send(_GOAL).status == "approval_required"
    plan = rig.pending()
    assert plan is not None
    clock[0] = plan.expires_at + 1
    normal = rig.session.limits
    spent = rig.load().metadata["read_wait"]["budget"]["model_spent"]
    tightened = replace(normal, max_model_rounds=spent)
    rig.session.limits = tightened if grant else normal
    rig.session.model = model = ContinueModel()
    agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51006), telebot)
    card = list(rig.bot.visible.values())[-1]
    callback = Call(cases.button_data(card, prefix="agk:t:", action="g" if grant else "r"), card)
    if change == "missing":
        state = rig.load()
        state.metadata.pop("read_wait")
        with db.get_conn() as conn:
            rig.session.state_store._write_state(conn, state)
    if change == "unbound":
        rig.session.continuation_binding = None
    before, rows_before = rig.load(), outbox_rows()

    rig.session.limits = normal if grant else tightened
    agent_adapter.handle_agent_callback(rig.bot, callback, telebot)

    result = list(rig.bot.visible.values())[-1]
    assert result.message_thread_id == 9 and expected in result.text
    assert "/agent_task" in result.text
    assert rig.load() == before and outbox_rows() == rows_before and model.requests == []
    if change in {"missing", "unbound"}:
        agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51009), telebot)
        updated = list(rig.bot.visible.values())[-1]
        assert expected in updated.text and not updated.reply_markup


def test_telegram_resume_refuses_a_still_valid_button_while_the_session_is_answering(rig, monkeypatch):
    clock = _prepare_confirmation(rig, monkeypatch)
    assert rig.send(_GOAL).status == "approval_required"
    plan = rig.pending()
    assert plan is not None
    clock[0] = plan.expires_at + 1
    agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51007), telebot)
    card = list(rig.bot.visible.values())[-1]
    callback = Call(cases.button_data(card, prefix="agk:t:", action="r"), card)
    entered, release = Event(), Event()

    class PausedModel(ContinueModel):
        async def stream(self, request, *, cancellation):
            if not entered.is_set():
                entered.set()
                assert await asyncio.to_thread(release.wait, 7)
                cancellation.raise_if_cancelled()
            async for event in super().stream(request, cancellation=cancellation):
                yield event

    model = PausedModel()
    with ThreadPoolExecutor(max_workers=1) as executor:
        foreground = executor.submit(rig.send, "核对一下当前状态", model=model)
        try:
            assert entered.wait(7)
            before, rows = rig.load(), outbox_rows()
            agent_recovery.handle_agent_task(rig.bot, _message("/agent_task", 51008), telebot)
            status = list(rig.bot.visible.values())[-1]
            agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
            notice = list(rig.bot.visible.values())[-1]
            after, final_rows = rig.load(), outbox_rows()
        finally:
            release.set()
        view = foreground.result(timeout=7)

    assert "当前会话仍在执行" in status.text and status.reply_markup is None
    assert notice.message_thread_id == 9 and "当前会话仍在执行" in notice.text and "/agent_task" in notice.text
    assert after == before and final_rows == rows
    assert len(model.requests) == 1 and view.status == "success"
    rig.answer_for(view, "已从持久检查点继续，只核对。")
