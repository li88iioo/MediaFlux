"""真实 Telegram 确认与续行回调在冷 SQLite 下恢复已知结果。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace

import pytest
import telebot

from app import database as db
from app.bot import agent_adapter, agent_delivery, agent_recovery
from app.modules import telegram_notification_center as center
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


@pytest.mark.parametrize("retry", [None, "same-event", "new-click", "republish", "queued", "reset", "replacement"])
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
                assert bot.visible[card.message_id].text == "后续任务的回执" and not confirm_receipts()
                assert len(runtime.writes) == 1 and len(runtime.wires) == wire_count
                return
            if retry:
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
            edits = list(bot.edits)
            agent_adapter.handle_agent_callback(bot, callback, telebot)
            assert confirm_receipts() == [receipt] and bot.edits == edits
            assert len(runtime.writes) == 1 and len(runtime.wires) == wire_count


@pytest.mark.parametrize("grant", [False, True], ids=["plain", "grant"])
def test_telegram_redelivered_task_resume_reports_original_acceptance(rig, monkeypatch, grant):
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

    agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
    assert len(model.requests) == 1
    assert any("已从持久检查点继续" in message.text and message.message_thread_id == 9
               for message in rig.bot.visible.values())
    snapshot = rig.load()
    record = snapshot.metadata["read_wait"]
    assert [row["request_id"] for row in record["resume_requests"]] == ["tgcb_" + callback.id]
    assert len(record.get("budget_grants", [])) == int(grant)
    before_rows = outbox_rows()
    bot_ids = set(rig.bot.visible)
    agent_adapter.handle_agent_callback(rig.bot, callback, telebot)
    notices = [message for mid, message in rig.bot.visible.items() if mid not in bot_ids]
    assert len(notices) == 1 and notices[0].message_thread_id == 9
    assert "继续操作已受理" in notices[0].text and "未重复追加或调用模型" in notices[0].text
    assert rig.load() == snapshot and len(model.requests) == 1 and outbox_rows() == before_rows
