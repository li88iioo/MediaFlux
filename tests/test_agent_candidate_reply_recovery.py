"""使用真实会话、TG 投递和 Web 路由验证候选回复与恢复。"""
from __future__ import annotations

import asyncio
import itertools
import json
from copy import copy
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
import requests
import telebot
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.session import AgentSession
from app.agent.transports import TelegramKernelTransport, WebKernelTransport
from app.bot import agent_adapter
from app.indexers import downloads
from app.routes import agent_api
from tests import test_resource_presentation_native as resource_tests
from tests.support import authenticated_session, initialized_web_runtime
from tests.telegram_delivery_test_harness import (
    delivered_foreground_parts,
    offline_telegram_delivery,
)
from tests.test_agent_kernel_telegram_adapter import Call, FakeBot, Message

native = resource_tests.native

A = "Orbit Harbour"
B = "Signal Garden"


class VisibleBot(FakeBot):
    def __init__(self):
        super().__init__()
        self.visible = {}
        self.fail_edit = ""
        self.attempts = []

    def _track(self, message, options):
        message.message_thread_id = options.get("message_thread_id")
        message.reply_markup = options.get("reply_markup")
        self.visible[message.message_id] = message
        return message

    def send_message(self, chat_id, text, **kwargs):
        return self._track(super().send_message(chat_id, text, **kwargs), kwargs)

    def reply_to(self, source, text, **kwargs):
        return self._track(super().reply_to(source, text, **kwargs), kwargs)

    def edit_message_text(self, text, chat_id, message_id, **kwargs):
        self.attempts.append(message_id)
        outcome, self.fail_edit = self.fail_edit, ""
        if outcome == "before":
            raise requests.ReadTimeout("isolated lost response, old message unchanged")
        super().edit_message_text(text, chat_id, message_id, **kwargs)
        if message := self.visible.get(message_id):
            message.text = text
            if "reply_markup" in kwargs:
                message.reply_markup = kwargs["reply_markup"]
        if outcome == "after":
            raise requests.ReadTimeout("isolated lost response, edit applied")

    def delete_message(self, chat_id, message_id):
        self.visible.pop(message_id, None)
        return super().delete_message(chat_id, message_id)


class PreviewModel:
    def __init__(self, candidate):
        self.requests = []
        self.facts = {}
        self.result_id = candidate_id(candidate)

    async def stream(self, request, *, cancellation):
        self.requests.append(request)
        fact_line = next(
            line for line in request.system_prompt.splitlines() if line.startswith("宿主通道事实")
        )
        self.facts = json.loads(fact_line[fact_line.index("{"):])
        if len(self.requests) > 1:
            yield ModelEvent(ModelEventType.TEXT_DELTA, text="请在候选卡中选择明确的版本。")
            yield ModelEvent(ModelEventType.FINISH, finish_reason="stop")
            return
        code = f"from mf import resources\nprint(resources.download([{self.result_id!r}], target='guangya'))"
        yield ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
            "audit-choose-resource", "agent.run_code", {"code": code},
        ))
        yield ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")


def presenter(title):
    code = ("from mf import resources\n"
            "r = resources.search(title=" + repr(title) + ", page=1)\n"
            "print(resources.present([i['result_id'] for i in r['items']]))")
    return resource_tests.ScriptModel(code, answer=f"#1 {title}.S01E01.1080p.WEB-DL，可按编号选择。")


def candidate_id(candidate, position=1):
    return next(item["result_id"] for item in candidate["items"] if item["position"] == position)


def button_data(message, *, action=None, prefix="agk:s:"):
    return next(button.callback_data
                for row in message.reply_markup.inline_keyboard
                for button in row
                if button.callback_data.startswith(prefix)
                and (action is None or button.callback_data.endswith(":" + action)))


@pytest.fixture
def rig(native, monkeypatch):
    with initialized_web_runtime():
        native.service.test_count = 10
        original_search = native.service.search_media

        async def search(request, site_ids=None, **kwargs):
            result = await original_search(request, site_ids, **kwargs)
            offset = 100 if request.title == A else 200
            items = []
            for number, item in enumerate(result.items, 1):
                item = replace(item, magnet=f"magnet:?xt=urn:btih:{(number + offset):040x}")
                items.append(replace(item, result_id=native.service.result_store.put(item)))
            return replace(result, items=items)

        monkeypatch.setattr(native.service, "search_media", search)
        monkeypatch.setattr(downloads, "download_target_readiness", lambda target: {target: True})
        monkeypatch.setattr(downloads, "guangya_download_credential_generation", lambda: "isolated")
        monkeypatch.setattr(downloads, "indexer_download_destination", lambda *_, route=None: {
            "gy_target_dir": "isolated-folder", "gy_target_name": "隔离接收目录",
        })
        submit = AsyncMock(side_effect=AssertionError("no download may be submitted"))
        monkeypatch.setattr(downloads, "submit_indexer_download_batch", submit)
        preview = Mock(wraps=downloads.preview_indexer_download_batch)
        monkeypatch.setattr(downloads, "preview_indexer_download_batch", preview)
        pipeline = native.pipeline()
        session = AgentSession(model=presenter(A), catalog=pipeline.catalog, pipeline=pipeline,
                               state_store=native.store, journal=native.store)
        runtime = NS(store=native.store, session=session,
                     web=WebKernelTransport(session), telegram=TelegramKernelTransport(session))
        observed = []
        original_query = runtime.telegram.query

        async def observe_query(*args, **kwargs):
            view = await original_query(*args, **kwargs)
            observed.append(view)
            return view

        monkeypatch.setattr(runtime.telegram, "query", observe_query)
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        monkeypatch.setattr("app.agent.kernel.bootstrap.get_agent_kernel_runtime", lambda: runtime)
        monkeypatch.setattr(agent_api, "get_agent_kernel_runtime", lambda: runtime)
        monkeypatch.setattr(agent_api, "get_web_secret", lambda: resource_tests.SECRET)
        monkeypatch.setattr(agent_api.config, "web_credentials", lambda: ("isolated-review", "unused"))
        monkeypatch.setattr(agent_adapter.agent_rate_limiter, "allow", lambda *args, **kwargs: True)
        bot = VisibleBot()
        ids = itertools.count(10000)

        def message(text, *, reply=None):
            source = Message(text, chat_id=-100, message_id=next(ids))
            source.message_thread_id = 9
            source.reply_to_message = copy(reply)
            return source

        owner, sid, _ = agent_adapter._session_for_source(-100, 7, message("审查范围"))

        def send(text, *, reply=None, model=None):
            if model is not None:
                session.model = model
            assert agent_adapter.handle_agent_message(bot, telebot, message(text, reply=reply))
            return observed[-1] if observed else None

        def click(message, action=None, *, prefix="agk:s:", data=None):
            callback = Call(data or button_data(message, action=action, prefix=prefix), message)
            callback.id = f"audit-{next(ids)}"
            agent_adapter.handle_agent_callback(bot, callback, telebot)
            return next(text for callback_id, text, _ in reversed(bot.answers) if callback_id == callback.id)

        def load():
            return asyncio.run(native.store.load(owner=owner, session_id=sid))

        def pending(*, owner=owner, sid=sid):
            return asyncio.run(pipeline.get_pending_plan(owner=owner, session_id=sid))

        def card_for(view, *, field):
            field_value = view.candidate_view["ref"] if field == "candidate_ref" else view.approval.plan_id
            for row, payload in delivered_foreground_parts(owner=owner, session_id=sid, turn_id=view.turn_id):
                actual = payload.get(field) if field == "candidate_ref" else (payload.get(field) or {}).get("plan_id")
                if actual == field_value:
                    return bot.visible[row["message_id"]]
            raise AssertionError((view, field))

        def answer_for(view, title):
            parts = delivered_foreground_parts(owner=owner, session_id=sid, turn_id=view.turn_id)
            ids = [row["message_id"] for row, payload in parts if title in bot.visible[row["message_id"]].text
                   and not payload.get("candidate_ref") and not payload.get("approval")]
            assert len(ids) == 1
            reply = bot.visible[ids[0]]
            assert reply.reply_markup is None and reply.message_thread_id == 9
            return reply

        app = FastAPI()
        app.include_router(agent_api.router)
        app.add_middleware(SessionMiddleware, secret_key=resource_tests.SECRET)

        @app.get("/_test_login")
        def login(request: Request):
            request.session.update(authenticated_session(csrf_token="audit"))
            return {"ok": True}

        with offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret=resource_tests.SECRET), TestClient(
            app, headers={"X-CSRF-Token": "audit"},
        ) as client:
            assert client.get("/_test_login").status_code == 200
            yield NS(bot=bot, preview=preview, send=send, click=click, load=load, pending=pending,
                     card_for=card_for, answer_for=answer_for, observed=observed, session=session, client=client)
        submit.assert_not_awaited()


def test_telegram_quoted_answer_binds_the_original_batch(rig):
    old = rig.send(f"找{A}候选，逐项列出", model=presenter(A))
    old_answer = rig.answer_for(old, A)
    old_card = rig.card_for(old, field="candidate_ref")
    assert old_card.message_id != old_answer.message_id
    assert rig.click(old_card, "e") == "选择已更新"
    assert rig.click(old_card, "n") == "选择已更新"
    assert "第 2/2" in old_card.text

    new = rig.send(f"另找{B}候选", model=presenter(B))
    new_answer = rig.answer_for(new, B)
    assert candidate_id(old.candidate_view) != candidate_id(new.candidate_view)
    model = PreviewModel(new.candidate_view)
    before = rig.load().generation
    assert "已更新" in rig.click(old_card, "i9")
    rig.send("这批的第一个，预览下载到光鸭", reply=old_card, model=model)
    assert "被新搜索替代" in rig.bot.replies[-1][0]
    rig.send("这条的 #1，预览下载到光鸭", reply=old_answer, model=model)
    assert "被新搜索替代" in rig.bot.replies[-1][0]
    assert not model.requests and rig.load().generation == before and rig.pending() is None
    rig.preview.assert_not_called()

    result = rig.send("这条的 #1，预览下载到光鸭", reply=new_answer, model=model)
    assert result.status == "approval_required"
    assert model.facts["resource_candidates"]["items"][0]["result_id"] == candidate_id(new.candidate_view)
    assert rig.pending().arguments["result_ids"] == [candidate_id(new.candidate_view)]
    assert B in rig.card_for(result, field="approval").text
    rig.preview.assert_called_once()


@pytest.mark.parametrize("remote_applied", [False, True])
def test_telegram_page_timeout_can_refresh_without_replaying_a_button(rig, remote_applied):
    result = rig.send(f"找{A}候选", model=presenter(A))
    card = rig.card_for(result, field="candidate_ref")
    assert rig.click(card, "e") == "选择已更新"

    def get_draft():
        return rig.load().metadata["ux_candidate_draft"]

    if 1 not in get_draft()["positions"]:
        assert rig.click(card, "i1") == "选择已更新"
    before = get_draft()
    assert "第 1/2" in card.text
    rig.bot.fail_edit = "after" if remote_applied else "before"
    assert "暂无法核实" in rig.click(card, "n")
    persisted = get_draft()
    assert persisted["page"] == 1 and persisted["handle"] != before["handle"]
    if not remote_applied:
        assert "第 1/2" in card.text
        # A tap on the old keyboard only refreshes; it must not select #2 or turn another page.
        old_preview = button_data(card, action="p")
        before_refresh = len(rig.bot.attempts)
        assert "已刷新" in rig.click(card, "i2")
        assert "已更新" in rig.click(card, data=old_preview)
        assert rig.bot.attempts[before_refresh:] == [card.message_id]
        assert get_draft()["positions"] == before["positions"]
    assert "第 2/2" in card.text
    assert rig.click(card, "b") == "选择已更新"
    assert "第 1/2" in card.text and get_draft()["positions"] == before["positions"]
    rig.preview.assert_not_called()


def test_telegram_duplicate_preview_preserves_draft_and_reports_refusal(rig):
    result = rig.send(f"找{A}候选", model=presenter(A))
    card = rig.card_for(result, field="candidate_ref")
    assert rig.click(card, "e") == "选择已更新"
    if 1 not in rig.load().metadata["ux_candidate_draft"]["positions"]:
        assert rig.click(card, "i1") == "选择已更新"
    original = button_data(card, action="p")
    plan_view = rig.send("当前候选 #1 先预览到光鸭", model=PreviewModel(result.candidate_view))
    approval_card = rig.card_for(plan_view, field="approval")
    assert approval_card.message_id != card.message_id
    before = rig.load()
    assert rig.click(card, data=original) == "正在预检，尚未下载"
    denied = rig.observed[-1]
    assert denied.error_code == "selection_invalid" and not denied.lifecycle_id
    assert rig.load().generation == before.generation
    assert rig.pending().plan_id == plan_view.approval.plan_id
    assert "已有这批资源的待确认计划" in rig.bot.replies[-1][0]
    assert rig.load().metadata["ux_candidate_draft"] == before.metadata["ux_candidate_draft"]
    assert button_data(card, action="p") == original
    rig.preview.assert_called_once()

    assert rig.click(approval_card, prefix="agk:x:") == "已取消"
    assert rig.pending() is None
    assert rig.click(card, data=original) == "正在预检，尚未下载"
    assert rig.pending().arguments["result_ids"] == [candidate_id(result.candidate_view)]
    assert rig.pending().plan_id != plan_view.approval.plan_id
    assert rig.preview.call_count == 2


@pytest.mark.parametrize("cancel_with_button", [False, True])
@pytest.mark.parametrize("copies", [0, 2])
def test_telegram_cancel_retires_all_delivered_copies_of_the_plan(rig, cancel_with_button, copies):
    from app import database as db
    from app.agent.kernel.persistence import SQLiteKernelStore
    from app.bot import agent_delivery
    from tests.test_agent_native_read_wait import NativeModel

    result = rig.send(f"找{A}候选", model=presenter(A))
    original = rig.send("只预览第一项光鸭下载", model=PreviewModel(result.candidate_view))
    card = rig.card_for(original, field="approval")
    cards = [card]
    assert original.approval
    expiry = rig.pending().expires_at
    for offset in range(copies):
        command = Message('/agent_plan', chat_id=-100, message_id=80_000 + offset)
        command.message_thread_id = 9
        before = set(rig.bot.visible)
        agent_delivery.handle_agent_plan(rig.bot, command, telebot)
        new_cards = [shown for key, shown in rig.bot.visible.items() if key not in before and shown.reply_markup]
        assert len(new_cards) == 1
        assert button_data(new_cards[0], prefix="agk:c:").endswith(original.approval.plan_id)
        cards.extend(new_cards)
    assert rig.pending().expires_at == expiry
    confirm = button_data(card, prefix="agk:c:")
    cancel = button_data(card, prefix="agk:x:")
    before_cancel = len(rig.bot.attempts)
    if cancel_with_button:
        assert rig.click(cards[-1], prefix="agk:x:") == "已取消"
    else:
        view = rig.send("取消刚才的下载预览", model=NativeModel([
            "from mf import session\nprint(session.pending_plan(operation='cancel'))",
        ]))
        assert view.status == "success"
    for shown in cards:
        assert shown.text == "已取消，本次没有执行任何写操作。"
        assert shown.reply_markup is None
    state = rig.load()
    cold = SQLiteKernelStore(secret_provider=lambda: resource_tests.SECRET)
    persisted = asyncio.run(cold.load(owner=state.owner, session_id=state.session_id))
    assert not persisted.pending_effect_plan_id
    assert original.approval and any(
        row.get("effect_plan_id") == original.approval.plan_id and row.get("effect_cancelled") is True
        for row in persisted.conversation
    )
    # 恢复扫描可以多次检查同一取消事实，每个已送达副本只能实际编辑一次。
    target_ids = {shown.message_id for shown in cards}
    edits = [mid for mid in rig.bot.attempts[before_cancel:] if mid in target_ids]
    assert sorted(edits) == sorted(target_ids)
    after_cancel = len(rig.bot.attempts)
    assert "已处理或被替代" in rig.click(card, data=confirm)
    assert "已处理或被替代" in rig.click(card, data=cancel)

    replacement = rig.send("现在另建一份预览", model=PreviewModel(result.candidate_view))
    assert replacement.approval and replacement.approval.plan_id != original.approval.plan_id
    next_card = rig.card_for(replacement, field="approval")
    assert "已处理或被替代" in rig.click(card, data=cancel)
    assert button_data(next_card, prefix="agk:c:").endswith(replacement.approval.plan_id)
    assert rig.pending().plan_id == replacement.approval.plan_id
    assert target_ids.isdisjoint(rig.bot.attempts[after_cancel:])
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM download_requests").fetchone()[0] == 0
        outcomes = conn.execute(
            "SELECT status, message_id, json_extract(event_json,'$._agent_continuation_delivery.plan_id') "
            "FROM telegram_notification_outbox "
            "WHERE json_extract(event_json,'$._agent_continuation_delivery.cancelled_approval_id') IS NOT NULL"
        ).fetchall()
    assert {tuple(row) for row in outcomes} == {("sent", mid, original.approval.plan_id) for mid in target_ids}
    assert len(outcomes) == len(cards)


@pytest.mark.parametrize("rate_limited", [False, True])
def test_telegram_duplicate_plan_command_uses_original_delivery(rig, monkeypatch, rate_limited):
    from app import database as db
    from app.bot import agent_delivery
    from app.modules import telegram_notification_center as center
    from tests.test_agent_continuation_telegram import TelegramAPIErrorFixture

    found = rig.send(f"找{A}候选", model=presenter(A))
    plan = rig.send("只预览第一项光鸭下载", model=PreviewModel(found.candidate_view))
    assert plan.approval
    expiry = rig.pending().expires_at
    send = rig.bot.send_message
    attempted = []

    def send_card(chat_id, text, **kwargs):
        if "此前投递" in text:
            attempted.append(text)
            if rate_limited and len(attempted) == 1:
                raise TelegramAPIErrorFixture(429)
        return send(chat_id, text, **kwargs)

    def command(message_id):
        source = Message('/agent_plan', chat_id=-100, message_id=message_id)
        source.message_thread_id = 9
        agent_delivery.handle_agent_plan(rig.bot, source, telebot)

    def rows():
        with db.get_conn() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT id, event_key, event_json, message_id, status, attempts FROM telegram_notification_outbox "
                "WHERE json_extract(event_json,'$._agent_continuation_delivery.delivery_id') GLOB 'plan-view:*' ORDER BY id",
            )]

    monkeypatch.setattr(rig.bot, "send_message", send_card)
    command(80_000)
    original = rows()
    assert len(original) == 1 and original[0]["status"] == ("retry_wait" if rate_limited else "sent")
    notices = len(rig.bot.replies)
    command(80_000)
    assert rows() == original and len(attempted) == 1
    if rate_limited:
        assert "已登记发送" in rig.bot.replies[-1][0]
        with db.get_conn() as conn:
            conn.execute("UPDATE telegram_notification_outbox SET next_attempt_at='2000-01-01' WHERE id=?", (original[0]["id"],))
        assert center.drain_telegram_notifications(event_key=original[0]["event_key"])
        assert attempted[0] == attempted[1]
    else:
        assert len(rig.bot.replies) == notices

    command(80_001)
    old, new = rows()
    assert old["event_json"] == original[0]["event_json"]
    assert old["status"] == new["status"] == "sent" and old["message_id"] != new["message_id"]
    for row in (old, new):
        assert button_data(rig.bot.visible[row["message_id"]], prefix="agk:c:").endswith(plan.approval.plan_id)
    assert rig.pending().expires_at == expiry


def test_telegram_queued_cancellation_cannot_edit_a_reassigned_message(rig, monkeypatch):
    from app.bot import agent_delivery
    from app.modules import telegram_notification_center as center
    from app.repositories.telegram_notifications import get_notification
    from tests.test_agent_native_read_wait import NativeModel

    result = rig.send(f"找{A}候选", model=presenter(A))
    original = rig.send("只预览第一项光鸭下载", model=PreviewModel(result.candidate_view))
    card = rig.card_for(original, field="approval")
    state = rig.load()
    publish = agent_delivery.publish_payload
    cancellation_keys = []

    def queue_cancellation(payload, *, progress=None):
        if payload["delivery_id"].startswith("plan-cancel:"):
            queued = center.publish_agent_continuation_parts(payload, wake=False)
            assert queued.accepted and queued.queued
            cancellation_keys.append(queued.event_key)
            return queued
        return publish(payload, progress=progress)

    monkeypatch.setattr(agent_delivery, "publish_payload", queue_cancellation)
    rig.send("取消刚才的下载预览", model=NativeModel([
        "from mf import session\nprint(session.pending_plan(operation='cancel'))",
    ]))
    assert len(cancellation_keys) == 1

    replacement = rig.send("现在另建一份预览", model=PreviewModel(result.candidate_view))
    assert replacement.approval and original.approval
    route = {"chat_id": str(card.chat.id), "message_thread_id": card.message_thread_id}
    edit = agent_adapter.prepare_agent_continuation_delivery(
        replacement.to_dict(), owner=state.owner, session_id=state.session_id, delivery_route=route,
        delivery_id="plan-view:replacement", lifecycle_id=state.lifecycle_id,
    )
    edit["parts"][-1]["edit_message_id"] = card.message_id
    assert publish(edit).delivered
    assert button_data(card, prefix="agk:c:").endswith(replacement.approval.plan_id)
    before = (card.text, card.reply_markup, rig.bot.attempts.count(card.message_id))

    center.recover_notifications()
    center.drain_telegram_notifications(event_key=cancellation_keys[0])
    assert (card.text, card.reply_markup, rig.bot.attempts.count(card.message_id)) == before
    delivery = get_notification(cancellation_keys[0])
    assert delivery and delivery["status"] == "suppressed"
    assert rig.pending().plan_id == replacement.approval.plan_id


def test_telegram_cancellation_retires_card_whose_delivery_receipt_arrives_late(rig, monkeypatch):
    from app.bot import agent_delivery
    from app.modules import telegram_notification_center as center

    found = rig.send(f"找{A}候选", model=presenter(A))
    plan = rig.send("只预览第一项光鸭下载", model=PreviewModel(found.candidate_view))
    original = rig.card_for(plan, field="approval")
    send = rig.bot.send_message
    late_cards = []

    def deliver_after_cancel(chat_id, text, **kwargs):
        if "此前投递" not in text:
            return send(chat_id, text, **kwargs)
        assert kwargs["reply_markup"] is not None
        assert rig.click(original, prefix="agk:x:") == "已取消"
        assert rig.pending() is None
        card = send(chat_id, text, **kwargs)
        late_cards.append(card)
        return card

    monkeypatch.setattr(rig.bot, "send_message", deliver_after_cancel)
    command = Message('/agent_plan', chat_id=-100, message_id=80_000)
    command.message_thread_id = 9
    agent_delivery.handle_agent_plan(rig.bot, command, telebot)
    assert len(late_cards) == 1
    center.drain_telegram_notifications()
    for card in [original, *late_cards]:
        assert card.text == agent_delivery.PLAN_CANCELLED_TEXT
        assert card.reply_markup is None


@pytest.mark.parametrize("send_ref", [True, False])
def test_web_quoted_answer_cannot_fall_back_to_new_candidate_numbers(rig, send_ref):
    owner = agent_api.web_kernel_owner("isolated-review")
    sid = "offline_candidate_audit_web"
    request_ids = itertools.count(1)

    def query(message, *, model, **kwargs):
        rig.session.model = model
        response = rig.client.post("/api/agent/query", json={
            "session_id": sid, "message": message, "stream": False,
            "request_id": f"offline-q-{next(request_ids)}", **kwargs,
        })
        assert response.status_code == 200, response.text
        return response.json()

    a = query(f"找{A}", model=presenter(A))
    b = query(f"找{B}", model=presenter(B))
    old, current = a["candidate_view"], b["candidate_view"]
    model = PreviewModel(current)
    reply_to = {"text": a["answer"], **({"candidate_ref": old["ref"]} if send_ref else {})}
    response = query("引用中 #1 预览下载到光鸭", model=model, reply_to=reply_to)
    assert response["approval"] is None
    assert rig.pending(owner=owner, sid=sid) is None
    rig.preview.assert_not_called()
    if send_ref:
        assert response["error"]["code"] == "selection_invalid" and not model.requests
    else:
        assert model.requests and "resource_candidates" not in model.facts
        cached_id = candidate_id(current)
        cached = query("只使用旧会话结果预览引用中的 #1", reply_to=reply_to, model=resource_tests.ScriptModel(
            "from mf import resources\n"
            f"print(resources.present([{cached_id!r}]))\n"
            f"print(resources.download([{cached_id!r}], target='guangya'))",
        ))
        assert cached["approval"] is None
        assert rig.pending(owner=owner, sid=sid) is None
        rig.preview.assert_not_called()

    history = rig.client.get("/api/agent/sessions/" + sid).json()["messages"]
    assert next(row for row in history if A in row["content"] and row["role"] == "assistant")["candidate_ref"] == old["ref"]
    assert next(row for row in history if B in row["content"] and row["role"] == "assistant")["candidate_ref"] == current["ref"]
    accepted = query("引用中 #1 预览下载到光鸭", model=PreviewModel(current),
                     reply_to={"text": b["answer"], "candidate_ref": current["ref"]})
    assert accepted["status"] == "approval_required" and accepted["approval"]
    assert rig.pending(owner=owner, sid=sid).arguments["result_ids"] == [candidate_id(current)]
    rig.preview.assert_called_once()
    if not send_ref:
        discarded = rig.client.post("/api/agent/actions/confirm/discard", json={
            "session_id": sid, "plan_id": accepted["approval"]["plan_id"], "request_id": "offline-discard",
        })
        assert discarded.status_code == 200 and discarded.json()["discarded"]
        refreshed = query(f"重新搜索 {A} 并预览第一个结果", reply_to=reply_to, model=resource_tests.ScriptModel(
            "from mf import resources\n"
            f"result = resources.search(title={A!r})\n"
            "identity = result['items'][0]['result_id']\n"
            "print(resources.present([identity]))\n"
            "print(resources.download([identity], target='guangya'))",
        ))
        assert refreshed["status"] == "approval_required"
        assert A in refreshed["approval"]["preview"]["data"]["resources"][0]["title"]
        assert refreshed["approval"]["preview"]["data"]["resources"][0]["result_id"] != cached_id
        assert rig.preview.call_count == 2
