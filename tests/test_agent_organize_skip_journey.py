"""离线验收从 Telegram 整理批次第 2 页回复到确认及复读的完整链路。"""
from __future__ import annotations

import asyncio
import json
import re
import socket
from collections import Counter
from html import unescape
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import config
from app import database as db
from app.agent import feature_gate
from app.agent.kernel.bootstrap import build_agent_kernel_runtime
from app.agent.kernel.events import AgentEventType
from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.transports import EffectEnvelope
from app.bot import agent_adapter, handlers
from app.bot.agent_delivery import confirmation_request_id
from app.modules import organize_confirmations
from app.modules import telegram_confirmation_batch as batch
from app.modules import telegram_notification_center as notifications
from app.modules.organize import OrganizeRules
from app.modules.telegram_notification_policy import NotificationTopic
from app.repositories import organize_confirmations as repository
from tests.support import agent_llm_enabled as agent_llm_enabled  # noqa: PLC0414
from tests.support import initialized_web_runtime
from tests.telegram_delivery_test_harness import (
    delivered_foreground_parts,
    offline_telegram_delivery,
)
from tests.test_agent_kernel_core import ScriptedModel
from tests.test_agent_kernel_telegram_adapter import TELEBOT, Call, FakeBot, Message
from tests.test_agent_session_result import native_workspace as native_workspace  # noqa: PLC0414

CHAT = -876543
USER = 7
BATCH = "1234567890abcdef" * 2
OTHER_BATCH = "fedcba0987654321" * 2
SECRET = "offline-organize-skip-journey"


@pytest.fixture
def offline_db(monkeypatch):
    network = Mock(side_effect=AssertionError("离线测试禁止 DNS 和 IP 连接"))
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, network)
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "create_connection"):
        monkeypatch.setattr(socket, name, network)
    for key in ("TG_NOTIFICATION_ENABLED", "TG_AGENT_ENABLED"):
        monkeypatch.setitem(config._SYSTEM_ENV_SNAPSHOT, key, "1")
        monkeypatch.setenv(key, "1")
    monkeypatch.setattr(feature_gate, "recognition_review_enabled", lambda: False)
    for wake in ("wake_confirmation_dispatcher", "wake_recognition_review_dispatcher"):
        monkeypatch.setattr(organize_confirmations, wake, lambda: False)
    with initialized_web_runtime():
        yield
    network.assert_not_called()


def _make_batch(
    batch_id: str, *, offset: int, count: int, completed: int = 0, deferred_indices: tuple[int, ...] = (),
) -> list[str]:
    rules = OrganizeRules.from_config().for_source("fixture-source")
    tokens = []
    for index in range(offset, offset + count):
        actions = organize_confirmations.create_confirmation_actions({
            "_confirmation_batch": batch_id,
            "identity": f"离线媒体组 {index:02}",
            "directory": f"/fixture/{index:02}",
            "source_dir_id": "fixture-source",
            "source_parent_id": f"parent-{index}",
            "reason": "暂无可用元数据",
            "files": [{
                "file_id": f"file-{index}", "parent_id": f"parent-{index}",
                "name": f"Episode.{index:02}.mkv", "size": 1024, "season": 1, "episode": index + 1,
            }],
            "candidates": [{
                "provider": "tmdb", "tmdb_id": str(1000 + index), "title": f"候选 {index:02}",
                "year": "2025", "media_type": "tv",
            }] if index in deferred_indices else [],
        }, rules, chat_id=str(CHAT))
        token = actions[0].callback_data.split(":")[1]
        tokens.append(token)
        if index in deferred_indices:
            # 历史有候选记录只支持暂不处理，批量回执应保留这一区别。
            row = repository.get_organize_confirmation(token)
            assert row is not None
            payload = json.loads(row["payload_json"])
            payload["allow_skip_terminal"] = False
            with db.get_conn() as conn:
                conn.execute("UPDATE organize_confirmations SET payload_json=? WHERE token=?",
                             (json.dumps(payload), token))
    for token in tokens[:completed]:
        repository.update_organize_confirmation(token, status="completed", result_json=json.dumps({
            "moved": 1, "_downstream": {"strm": "完成", "media_refresh": "Jellyfin 请求已受理"},
        }))
    return tokens


def _snapshot(batch_id: str):
    value = notifications.get_notification_thread_snapshot(
        f"confirmation-batch:{batch_id}", topic=NotificationTopic.CONFIRMATION, chat_id=str(CHAT),
    )
    assert value is not None
    return value


def _rows(tokens: list[str]) -> dict[str, dict]:
    rows = {}
    for token in tokens:
        row = repository.get_organize_confirmation(token)
        assert row is not None
        rows[token] = dict(row)
    return rows


def _round(code: str, call_id: str) -> list[ModelEvent]:
    return [
        ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
            call_id, "agent.run_code", {"code": code},
        )),
        ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls"),
    ]


def _answer(text: str) -> list[ModelEvent]:
    return [
        ModelEvent(ModelEventType.TEXT_DELTA, text=text),
        ModelEvent(ModelEventType.FINISH, finish_reason="stop"),
    ]


def _runtime(model: ScriptedModel):
    return build_agent_kernel_runtime(model=model, store=SQLiteKernelStore(secret_provider=lambda: SECRET))


def _reply(text: str, *, message_id: int, card_id: int, card_text: str, reply_markup=None) -> Message:
    message = Message(text, chat_id=CHAT, user_id=USER, message_id=message_id)
    message.reply_to_message = SimpleNamespace(
        text=card_text, message_id=card_id, message_thread_id=None,
        chat=message.chat, from_user=SimpleNamespace(id=911, is_bot=True), reply_markup=reply_markup,
    )
    return message


def _query(bot: FakeBot, runtime, monkeypatch, message: Message):
    views = []
    execute = agent_adapter._execute_query

    def observe(*args, **kwargs):
        view = execute(*args, **kwargs)
        views.append(view)
        return view

    with monkeypatch.context() as patch:
        patch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: runtime)
        patch.setattr(agent_adapter, "_execute_query", observe)
        assert agent_adapter.handle_agent_message(bot, TELEBOT, message)
    assert len(views) == 1, bot.replies
    return views[0]


def _read_code(*, page: int, size: int) -> str:
    return (
        "import json\nfrom mf import activity\n"
        f"result = activity.organize_confirmations(status='all', page={page}, page_size={size})\n"
        "print(json.dumps({'total': result['total'], 'page': result['page'], "
        "'items': [[i['confirmation_id'], i['status']] for i in result['items']]}))"
    )


def _stdout(model: ScriptedModel, index: int) -> dict:
    messages = model.requests[index].messages
    tool_content = next(message.content for message in reversed(messages) if message.role == "tool")
    return json.loads(json.loads(tool_content)["data"]["stdout"])


def _sent_plan_button(bot: FakeBot, view) -> tuple[Message, str]:
    assert view.approval is not None
    parts = delivered_foreground_parts(turn_id=view.turn_id)
    message_id = int(parts[-1][0]["message_id"])
    deliveries = [(chat_id, text, options) for text, chat_id, edited_id, options in reversed(bot.edits)
                  if edited_id == message_id]
    for chat_id, text, options in (*deliveries, *reversed(bot.sent)):
        markup = options.get("reply_markup")
        buttons = getattr(markup, "buttons", ()) or [
            button for row in getattr(markup, "keyboard", ()) for button in row
        ]
        for button in buttons:
            data = getattr(button, "callback_data", "")
            if data and data.startswith("agk:c:") and view.approval.plan_id in data:
                return Message(text, chat_id=int(chat_id), user_id=0, message_id=message_id), data
    pytest.fail("真实 TG 前台 outbox 未发出带确认按钮的预览")


def _plain_edit(bot: FakeBot, card_id: int) -> str:
    html = next(text for text, _, message_id, _ in reversed(bot.edits) if message_id == card_id)
    return unescape(re.sub(r"<[^>]+>", "", html))


def test_reply_to_page_two_then_skip_whole_batch_and_reread(
    offline_db, native_workspace, agent_llm_enabled, monkeypatch,
):
    bot = FakeBot()
    with offline_telegram_delivery(bot, chat_id=CHAT, user_id=USER, secret=SECRET):
        deferred_indices = (5, 10, 16)
        target = _make_batch(BATCH, offset=0, count=18, completed=5, deferred_indices=deferred_indices)
        other = _make_batch(OTHER_BATCH, offset=20, count=3)
        target_before, other_before = _rows(target), _rows(other)
        assert batch.publish_batch_summary(BATCH, chat_id=str(CHAT), deliver_now=True)
        assert batch.publish_batch_summary(OTHER_BATCH, chat_id=str(CHAT), deliver_now=True)
        original = _snapshot(BATCH)
        untouched_card = _snapshot(OTHER_BATCH)
        assert original.status == untouched_card.status == "sent"
        assert original.message_id != untouched_card.message_id

        next_page = next(action for action in original.event.actions if action.label == "下一页")
        handlers._handle_organize_batch_callback(bot, Call(
            next_page.callback_data, Message("", chat_id=CHAT, user_id=0, message_id=original.message_id),
        ))
        page = _snapshot(BATCH)
        assert page.status == "sent" and page.delivered_revision == page.revision
        assert page.message_id == original.message_id
        assert dict(page.event.fields)["分页"] == "2/3"
        assert page.event.lifecycle["confirmation_batch"]["progress"] == {"pending": 13, "completed": 5}
        card_text = _plain_edit(bot, page.message_id)
        # 用户回复的是旧第 2 页并只引用它的一小段；同消息已原位翻到第 3 页。
        following_page = next(action for action in page.event.actions if action.label == "下一页")
        handlers._handle_organize_batch_callback(bot, Call(
            following_page.callback_data, Message("", chat_id=CHAT, user_id=0, message_id=page.message_id),
        ))
        assert dict(_snapshot(BATCH).event.fields)["分页"] == "3/3"

        model = ScriptedModel([
            _round(_read_code(page=2, size=5), "read-page"),
            _round(
                "import json\nfrom mf import Error, activity\ntry:\n"
                f"    activity.skip_organize_confirmations(batch_id={OTHER_BATCH!r})\n"
                "except Error as error:\n    print(json.dumps({'error': str(error)}))",
                "reject-other-batch",
            ),
            _round("from mf import activity\nactivity.skip_organize_confirmations()", "preview-skip"),
        ])
        incoming = _reply("把这批剩下的全部跳过", message_id=201, card_id=page.message_id, card_text=card_text)
        incoming.quote = SimpleNamespace(text=card_text.splitlines()[0])
        owner, session_id, _ = agent_adapter._session_for_source(CHAT, USER, incoming)
        view = _query(bot, _runtime(model), monkeypatch, incoming)
        tool_receipts = [message.content for message in model.requests[-1].messages if message.role == "tool"]
        assert view.status == "approval_required", (view, tool_receipts[-2:])
        assert view.approval is not None and view.approval.tool_name == "activity.skip_organize_confirmations"
        messages = model.requests[0].messages
        assert any("organize_batch" in message.content and BATCH in message.content for message in messages)
        page_read = _stdout(model, 1)
        assert (page_read["total"], page_read["page"], len(page_read["items"])) == (18, 2, 5)
        assert {item[0] for item in page_read["items"]} <= set(target)
        assert "当前引用" in _stdout(model, 2)["error"]
        pending = set(target[5:])
        preview = view.approval.preview["data"]
        assert preview["batch_id"] == BATCH and preview["count"] == 13
        assert {item["confirmation_id"] for item in preview["resources"]} == pending
        assert _rows(target) == target_before and _rows(other) == other_before
        assert _snapshot(OTHER_BATCH) == untouched_card
        preview_message, confirm_button = _sent_plan_button(bot, view)
        assert "13" in preview_message.text and "跳过" in preview_message.text
        approval_edits = len(bot.edits)

        # 点击真实送达按钮，确认执行由冷启动 runtime 从 SQLite 恢复。
        confirmation_model = ScriptedModel([_answer("执行回执已保存，随后复读本批。")])
        cold = _runtime(confirmation_model)
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: cold)
        click = Call(confirm_button, preview_message)
        agent_adapter.handle_agent_callback(bot, click, TELEBOT)
        after = _rows(target)
        assert Counter(row["status"] for row in after.values()) == {"completed": 5, "cancelled": 13}
        assert all(after[token] == target_before[token] for token in target[:5])
        deferred = {target[index] for index in deferred_indices}
        resolutions = {token: "deferred" if token in deferred else "skipped" for token in pending}
        assert {token: json.loads(after[token]["result_json"])["resolution"] for token in pending} == resolutions
        assert all(after[token]["selected_index"] is None and not after[token]["task_id"] for token in pending)
        assert _rows(other) == other_before and _snapshot(OTHER_BATCH) == untouched_card
        route = {"chat_id": str(CHAT)}
        request_id = confirmation_request_id(click.id, preview_message.message_id, route)
        events = asyncio.run(cold.store.list_events(
            owner=owner, session_id=session_id, request_id=request_id,
        ))
        outcomes = [event["payload"]["result"] for event in events
                    if event["type"] == AgentEventType.EFFECT_COMPLETED]
        assert len(outcomes) == 1 and outcomes[0]["status"] == "completed"
        data = outcomes[0]["data"]
        assert (data["batch_id"], data["skipped"], data["failed"]) == (BATCH, 13, 0)
        assert {item["confirmation_id"]: item["resolution"] for item in data["items"]} == resolutions
        receipts = [text for text, _, message_id, _ in bot.edits[approval_edits:] if message_id == preview_message.message_id]
        assert len(receipts) == 1 and "13" in receipts[0] and "跳过" in receipts[0]
        assert not asyncio.run(cold.store.load(owner=owner, session_id=session_id)).pending_effect_plan_id
        replay_model = ScriptedModel([])
        replay = asyncio.run(_runtime(replay_model).telegram.confirm(EffectEnvelope(
            owner=owner, session_id=session_id, plan_id=view.approval.plan_id,
            request_id=request_id, delivery_route=route,
        )))
        assert replay.effect_result == outcomes[0] and not replay_model.requests
        agent_adapter.handle_agent_callback(bot, click, TELEBOT)
        assert _rows(target) == after and _rows(other) == other_before
        assert [text for text, _, message_id, _ in bot.edits[approval_edits:] if message_id == preview_message.message_id] == receipts

        notifications.drain_telegram_notifications()
        settled = _snapshot(BATCH)
        assert settled.status == "sent" and settled.revision == settled.delivered_revision
        assert settled.message_id == page.message_id and settled.revision > page.revision
        assert settled.event.lifecycle["confirmation_batch"]["progress"] == {"completed": 5, "cancelled": 13}
        reread = ScriptedModel([_round(_read_code(page=1, size=20), "read-back"), _answer("已复读本批。")])
        followup = _reply("再查这个批次的实际结果", message_id=202, card_id=settled.message_id,
                          card_text=_plain_edit(bot, settled.message_id))
        result = _query(bot, _runtime(reread), monkeypatch, followup)
        assert result.status == "success" and result.approval is None
        saved = _stdout(reread, 1)
        assert saved["total"] == 18
        assert dict(saved["items"]) == {token: row["status"] for token, row in after.items()}
        assert _rows(target) == after and _rows(other) == other_before
        assert _snapshot(OTHER_BATCH) == untouched_card


def test_reply_to_detail_on_same_message_skips_only_visible_group(
    offline_db, native_workspace, agent_llm_enabled, monkeypatch,
):
    bot = FakeBot()
    with offline_telegram_delivery(bot, chat_id=CHAT, user_id=USER, secret=SECRET):
        tokens = _make_batch(BATCH, offset=0, count=2)
        before = _rows(tokens)
        assert batch.publish_batch_summary(BATCH, chat_id=str(CHAT), deliver_now=True)
        summary = _snapshot(BATCH)
        assert summary.status == "sent"
        see_detail = next(action for action in summary.event.actions
                          if isinstance(action.label, str) and action.label.startswith("查看"))
        handlers._handle_organize_batch_callback(bot, Call(
            see_detail.callback_data, Message("", chat_id=CHAT, user_id=0, message_id=summary.message_id),
        ))
        detail = _snapshot(BATCH)
        assert detail.status == "sent" and detail.delivered_revision == detail.revision
        assert detail.message_id == summary.message_id
        selected = detail.event.lifecycle["confirmation_batch"]["detail_token"]
        assert selected in tokens
        untouched, = set(tokens) - {selected}
        _, _, edited_id, options = bot.edits[-1]
        assert edited_id == detail.message_id and options["reply_markup"] is not None

        model = ScriptedModel([
            _round("from mf import activity\nactivity.skip_organize_confirmations()", "preview-detail"),
        ])
        incoming = _reply(
            "跳过这个", message_id=201, card_id=edited_id,
            card_text=_plain_edit(bot, edited_id), reply_markup=options["reply_markup"],
        )
        view = _query(bot, _runtime(model), monkeypatch, incoming)
        assert view.status == "approval_required", view
        assert view.approval is not None
        assert view.approval.tool_name == "activity.skip_organize_confirmations"
        preview = view.approval.preview["data"]
        assert (preview["batch_id"], preview["count"]) == (BATCH, 1)
        assert [item["confirmation_id"] for item in preview["resources"]] == [selected]
        assert _rows(tokens) == before

        approval, confirm_button = _sent_plan_button(bot, view)
        cold = _runtime(ScriptedModel([_answer("已结束这组待确认。")]))
        monkeypatch.setattr(agent_adapter, "get_agent_kernel_runtime", lambda: cold)
        agent_adapter.handle_agent_callback(bot, Call(confirm_button, approval), TELEBOT)
        after = _rows(tokens)
        assert after[selected]["status"] == "cancelled"
        assert json.loads(after[selected]["result_json"])["resolution"] == "skipped"
        assert after[untouched] == before[untouched]
