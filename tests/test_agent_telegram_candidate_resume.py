"""Telegram 候选续行与过期恢复，使用原生 SDK、签名 SQLite 与离线 Bot。"""

from __future__ import annotations

import asyncio
import json
import time

import pytest
import telebot

from app import config, database as db
from app.agent import rate_limit
from app.agent.feature_gate import initialize_runtime_fence
from app.agent.kernel.continuation import deliver_continuation_result
from app.bot import agent_adapter as adapter
from app.bot.agent_recovery import handle_agent_task
from app.modules import telegram_notification_center as notifications
from tests.support import _prepare_batch
from tests.telegram_delivery_test_harness import offline_telegram_delivery
from tests.test_agent_continuation_telegram import TelegramAPIErrorFixture
from tests.test_agent_kernel_telegram_adapter import Call, FakeBot, Message
from tests.test_agent_native_read_wait import NativeModel, runtime
from tests.test_agent_native_read_wait import local_config as local_config
from tests.test_resource_presentation_native import native as native


def _task(goal):
    return {"root_goal": goal, "source": goal, "constraints": ["只读"], "obligations": [
        {"id": "read", "description": "核对读取结果", "required": True,
         "acceptance": {"kind": "observed_component", "component": "tmdb"}},
    ]}


def _telegram_setup(monkeypatch):
    initialize_runtime_fence()
    config.set_and_save({"TG_CHAT_ID": "-100", "TG_AGENT_ALLOWED_USER_IDS": "7", "TG_AGENT_ENABLED": "1"})
    bot = FakeBot()
    monkeypatch.setattr(adapter.agent_rate_limiter, "allow", lambda *_args, **_kwargs: True)
    return bot


def _install(runtime, monkeypatch):
    monkeypatch.setattr(adapter, "get_agent_kernel_runtime", lambda: runtime)
    monkeypatch.setattr("app.agent.kernel.bootstrap.get_agent_kernel_runtime", lambda: runtime)


def _query(bot, message):
    return adapter._execute_query(bot, telebot, message, chat_id="-100", user_id="7", text=message.text)


def _click(bot, message, markup, action, request_id):
    button = next(button for row in markup.inline_keyboard for button in row if button.callback_data.endswith(":" + action))
    call = Call(button.callback_data, message)
    call.id = request_id
    adapter.handle_agent_callback(bot, call, telebot)


def _outbox():
    with db.get_conn() as conn:
        rows = conn.execute("SELECT * FROM telegram_notification_outbox ORDER BY id")
        return [dict(row) for row in rows]


@pytest.mark.parametrize("frozen_before_upgrade", [False, True])
def test_rate_limited_resource_card_handoff_is_actionable_after_cold_retry(
    local_config, native, monkeypatch, frozen_before_upgrade,
):
    bot = _telegram_setup(monkeypatch)
    goal = "搜索 Example 并给我可点选的候选，只查看。"
    source = Message(goal)
    source.message_thread_id = 9
    owner, session_id, _ = adapter._session_for_source(-100, 7, source)
    scope = {"owner": owner, "session_id": session_id}
    clock = [time.time()]
    monkeypatch.setattr(rate_limit.agent_rate_limiter, "_wall_clock", lambda: clock[0])
    _, limit, cost = rate_limit.tool_rate_limit_policy("resources.search")
    assert all(rate_limit.consume_agent_tool(owner, "resources.search").allowed for _ in range(limit // cost))
    ids = []
    native.service.test_count = 1
    search = native.service.search_media

    async def observed_search(*args, **kwargs):
        result = await search(*args, **kwargs)
        ids.extend(item.result_id for item in result.items)
        return result

    monkeypatch.setattr(native.service, "search_media", observed_search)
    current = runtime(NativeModel([f"print(mf.session.start_task(**{_task(goal)!r}))",
                                   "print(mf.resources.search(title='Example'))"]), clock)
    _install(current, monkeypatch)

    class PresentAfterSearch(NativeModel):
        async def stream(self, request, *, cancellation):
            if not self.requests:
                assert len(ids) == 1
                self.scripts.append(f"print(mf.resources.present({ids!r}))")
            async for event in super().stream(request, cancellation=cancellation):
                yield event

    with offline_telegram_delivery(bot, chat_id=-100, user_id=7):
        assert _query(bot, source).status == "waiting"
        parked = asyncio.run(current.store.load(**scope)).metadata["read_wait"]
        assert parked["sdk_read"]["method"] == "resources.search" and not ids
        clock[0] = parked["due_at"]
        resumed = runtime(PresentAfterSearch(), clock)
        _install(resumed, monkeypatch)
        assert asyncio.run(resumed.session.resume_wait(candidate=parked))
        saved = asyncio.run(resumed.store.load(**scope))
        record, = saved.metadata["continuation_deliveries"].values()
        assert [item["result_id"] for item in record["delivery_view"]["candidate_view"]["items"]] == ids

        def handoff():
            return asyncio.run(deliver_continuation_result(resumed.store, record,
                prepare_delivery=adapter.prepare_agent_continuation_delivery,
                publish_delivery=adapter.publish_agent_continuation_delivery))

        if frozen_before_upgrade:
            payload = adapter.prepare_agent_continuation_delivery(record["delivery_view"], **scope,
                delivery_route=record["delivery_route"], delivery_id=record["delivery_id"], lifecycle_id=saved.lifecycle_id)
            payload["parts"].pop()  # 已经按旧格式冻结正文；升级后补 ACK 时保持同一组。
            assert notifications.publish_agent_continuation_parts(payload).accepted
            before = _outbox()
            assert handoff() and _outbox() == before
            assert not handoff()
            return

        assert handoff() and not handoff()
        rows = [(row, json.loads(row["event_json"])["_agent_continuation_delivery"]) for row in _outbox()]
        (card_row, card_part), = [(row, part) for row, part in rows if part.get("candidate_ref")]
        assert card_part["delivery_id"] == record["delivery_id"]
        assert card_part["delivery_route"] == {"chat_id": "-100", "message_thread_id": 9}
        send = bot.send_message

        def rate_limited_card(chat_id, text, **kwargs):
            if "资源搜索与批选" in text:
                raise TelegramAPIErrorFixture(429)
            return send(chat_id, text, **kwargs)

        with monkeypatch.context() as failed_send:
            failed_send.setattr(bot, "send_message", rate_limited_card)
            assert notifications.deliver_agent_continuation_group(card_row["event_key"]).status == "retry_wait"
        draft = asyncio.run(resumed.store.load(**scope)).metadata["ux_candidate_draft"]
        cold_model = NativeModel()
        cold = runtime(cold_model, clock)
        _install(cold, monkeypatch)
        with db.get_conn() as conn:
            conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at='2000-01-01' WHERE id=?", (card_row["id"],))
        assert notifications.deliver_agent_continuation_group(card_row["event_key"]).delivered
        assert asyncio.run(cold.store.load(**scope)).metadata["ux_candidate_draft"] == draft
        (actual_card,) = [row for row in _outbox() if row["id"] == card_row["id"]]
        _, text, options = bot.sent[-1]
        assert "资源搜索与批选" in text and options["message_thread_id"] == 9
        markup = options["reply_markup"]
        sent = len(bot.sent)
        assert notifications.deliver_agent_continuation_group(card_row["event_key"]).delivered
        assert len(bot.sent) == sent
        card = Message(message_id=actual_card["message_id"], user_id=0)
        card.message_thread_id = 9
        _click(bot, card, markup, "e", "resource-expand")
        _click(bot, card, bot.edits[-1][3]["reply_markup"], "i1", "resource-select")
        monkeypatch.setattr("app.indexers.downloads.preview_indexer_download_batch", _prepare_batch)
        _click(bot, card, bot.edits[-1][3]["reply_markup"], "p", "resource-preview")
        plan = asyncio.run(cold.session.pipeline.get_pending_plan(**scope))
        assert plan is not None and plan.arguments["result_ids"] == ids and len(ids) == 1
        assert not cold_model.requests


def test_old_telegram_task_reply_reports_rejection_without_another_resume(local_config, native, monkeypatch):
    bot = _telegram_setup(monkeypatch)
    goal = "保留这次只读检查进度。"
    source = Message(goal)
    source.message_thread_id = 9
    owner, session_id, _ = adapter._session_for_source(-100, 7, source)
    scope = {"owner": owner, "session_id": session_id}
    model = NativeModel([f"print(mf.session.start_task(**{_task(goal)!r}))"])
    current = runtime(model, [time.time()])
    _install(current, monkeypatch)

    with offline_telegram_delivery(bot, chat_id=-100, user_id=7):
        _query(bot, source)
        handle_agent_task(bot, source, telebot)
        stale_markup = bot.sent[-1][2]["reply_markup"]
        handle_agent_task(bot, source, telebot)
        fresh_markup = bot.sent[-1][2]["reply_markup"]
        _click(bot, source, fresh_markup, "r", "first-resume")
        after_first = asyncio.run(current.store.load(**scope))
        receipt, = after_first.metadata["read_wait"]["resume_requests"]
        assert receipt["channel"] == "telegram" and receipt["grant"] is False
        assert any(json.loads(row["event_json"])["_agent_continuation_delivery"]["delivery_id"]
                   == "foreground:" + receipt["turn_id"] for row in _outbox())
        requests = len(model.requests)
        outbox_before = _outbox()
        _click(bot, source, stale_markup, "r", "old-resume")
        assert "本次未续行" in bot.edits[-1][0] and "/agent_task" in bot.edits[-1][0]
        assert asyncio.run(current.store.load(**scope)) == after_first
        assert len(model.requests) == requests and _outbox() == outbox_before
