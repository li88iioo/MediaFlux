from __future__ import annotations
from typing import Callable, cast
from app.agent.kernel.model import ModelAdapter

import asyncio
import types
import unittest
from contextlib import contextmanager
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, patch

from app.agent.kernel.adapters import ApprovalView, TurnView
from app.agent.kernel.events import AgentEventType, EventFactory
from app.agent.kernel.state_types import SessionBusyError
from app.bot import agent_adapter as adapter
from app.bot import agent_candidates
from app.bot.agent_delivery import publish_foreground_turn
from app.bot.telegram_markdown import telegram_html_text_length
from tests.support import FakeTelegramBot, fake_telebot_types, isolated_test_database


class Button:
    def __init__(self, text, callback_data):
        self.text = text
        self.callback_data = callback_data


class Markup:
    def __init__(self, row_width=1):
        self.row_width = row_width
        self.buttons = []

    def add(self, *buttons):
        self.buttons.extend(buttons)


TELEBOT = types.SimpleNamespace(
    types=types.SimpleNamespace(
        InlineKeyboardMarkup=Markup,
        InlineKeyboardButton=Button,
    )
)


@dataclass
class User:
    id: int


@dataclass
class Chat:
    id: int
    type: str = field(init=False)


class Message:
    reply_markup: Markup
    quote: types.SimpleNamespace | None
    def __init__(self, text="检查媒体库", *, chat_id=-100, user_id=7, message_id=11):
        self.text = text
        self.chat = Chat(chat_id)
        self.from_user = User(user_id)
        self.message_id = message_id
        self.message_thread_id = None
        self.reply_to_message = None


class Call:
    def __init__(self, data, message):
        self.data = data
        self.message = message
        self.from_user = User(7)
        self.id = "callback-1"


class FakeBot:
    def __init__(self):
        self.replies = []
        self.edits = []
        self.answers = []
        self.sent = []
        self.actions = []
        self.deleted = []
        self._next = 100

    def reply_to(self, source, text, **kwargs):
        self.replies.append((text, kwargs))
        target = Message(text, chat_id=source.chat.id, user_id=0, message_id=self._next)
        self._next += 1
        return target

    def edit_message_text(self, text, chat_id, message_id, **kwargs):
        self.edits.append((text, chat_id, message_id, kwargs))

    def answer_callback_query(self, callback_id, text, **kwargs):
        self.answers.append((callback_id, text, kwargs))

    def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        target = Message(text, chat_id=chat_id, user_id=0, message_id=self._next)
        self._next += 1
        return target

    def send_chat_action(self, chat_id, action, **kwargs):
        self.actions.append((chat_id, action, kwargs))

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    def edit_message_reply_markup(self, chat_id, message_id, **kwargs):
        self.edits.append(("", chat_id, message_id, kwargs))

    def stop_polling(self):
        pass


class RegisteredFakeBot(FakeBot):
    """同时复用消息记录和正式注册装饰器，不绕过 handler → executor。"""

    message_handlers: list[tuple[dict, Callable[..., object]]]
    callback_handlers: list[tuple[dict, Callable[..., object]]]
    message_handler = FakeTelegramBot.message_handler
    callback_query_handler = FakeTelegramBot.callback_query_handler
    set_my_commands = FakeTelegramBot.set_my_commands

    def __init__(self):
        FakeBot.__init__(self)
        FakeTelegramBot.__init__(cast(FakeTelegramBot, self))


class FakeDraftBot(FakeBot):
    def __init__(self):
        super().__init__()
        self.drafts = []

    def send_message_draft(self, chat_id, draft_id, text, **kwargs):
        self.drafts.append((chat_id, draft_id, text, kwargs))
        return True


class FakeTelegramTransport:
    def __init__(self, view, *, events=(), confirm_events=(), confirm_view=None):
        self.view = view
        self.confirm_view = confirm_view
        self.events = tuple(events)
        self.confirm_events = tuple(confirm_events)
        self.queries = []
        self.confirmations = []
        self.cancelled = []

    async def query(self, envelope, *, observe=None, cancellation=None):
        self.queries.append(envelope)
        if observe is not None:
            for event in self.events:
                await observe(event)
                await asyncio.sleep(0.01)  # 给独立显示发送者真实的调度机会。
        return self.view

    async def confirm(self, envelope, *, observe=None):
        self.confirmations.append(envelope)
        if observe is not None:
            for event in self.confirm_events:
                await observe(event)
                await asyncio.sleep(0.01)  # 给独立显示发送者真实的调度机会。
        if self.confirm_view is not None:
            return self.confirm_view
        return TurnView(
            session_id=envelope.session_id,
            turn_id="turn-confirm",
            request_id=envelope.request_id,
            status="effect_completed",
            effect_result={"summary": "订阅已创建"},
        )

    async def cancel_effect(self, envelope):
        self.cancelled.append(envelope)
        return True

    async def cancel(self, *, owner, session_id):
        return True


class FakeStore:
    async def load(self, *, owner, session_id):
        return types.SimpleNamespace(pending_effect_plan_id="plan_1234567890abcdef")

    async def reset_session(self, *, owner, session_id):
        return None


class FakeLifecycle:
    def __init__(self, *, error=None):
        self.error = error
        self.calls = []

    async def reset(self, *, owner, session_id):
        self.calls.append((owner, session_id))
        if self.error is not None:
            raise self.error


def terminal(_runtime, view, *, owner, session_id, delivery_route, progress,
             reuse_registered=False, initial_plan_id="", confirmed_plan_id=""):
    if confirmed_plan_id:
        assert reuse_registered and (view.effect_result or view.approval)
    body = adapter._render_approval_turn(view) if view.approval else adapter._render_turn(view)
    chunks = list(filter(None, adapter.split_telegram_html(body, limit=adapter._MAX_MESSAGE))) or ["Agent 未返回可显示的回答，请重试。"]
    markup = adapter._approval_markup(TELEBOT, view.approval, owner=owner, session_id=session_id,
                                     message_thread_id=delivery_route.get("message_thread_id")) if view.approval else None
    delivered = progress.finish_many(chunks, reply_markup=markup, clear_reply_markup=True)
    return types.SimpleNamespace(accepted=True, delivered=delivered, status="sent" if delivered else "retry_wait")


class AgentKernelTelegramAdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # 进度消息会读写待收尾记录，不能在其它 Web 用例的首次安装目录创建空库。
        cls.enterClassContext(isolated_test_database())

    def setUp(self):
        # 本组隔离终态持久交付边界，聚焦事件呈现/入口与进度；真实分段 outbox、
        # 重启恢复和票据复验由 test_agent_foreground_delivery 覆盖。

        self.enterContext(patch("app.bot.agent_delivery.publish_foreground_turn", side_effect=terminal))
        cadence = patch.object(adapter, "_STREAM_EDIT_INTERVAL_SECONDS", 0.001)
        cadence.start()
        self.addCleanup(cadence.stop)
        model_preference = patch(
            "app.modules.telegram_model_preferences.get_telegram_model_preference",
            return_value="",
        )
        model_preference.start()
        self.addCleanup(model_preference.stop)
        self.config_values = {
            "TG_AGENT_ALLOWED_USER_IDS": "7",
            "TG_CHAT_ID": "-100",
            "TG_AGENT_ENABLED": "1",
        }

    def _get(self, key, default=""):
        return self.config_values.get(key, default)

    def _patch_access(self):
        return (
            patch.object(adapter.config, "get", side_effect=self._get),
            patch.object(adapter, "is_agent_enabled", return_value=True),
            patch.object(adapter.agent_rate_limiter, "allow", return_value=True),
        )

    def test_owner_and_session_are_stable_and_user_scoped(self):
        with self._patch_access()[0]:
            self.assertTrue(adapter.telegram_user_is_allowed(7))
        self.assertEqual(adapter.telegram_agent_owner(-100, 7), "tg:v1:-100\x1f7")
        self.assertEqual(
            adapter.telegram_agent_session_id(-100, 7),
            adapter.telegram_agent_session_id(-100, 7),
        )
        self.assertNotEqual(
            adapter.telegram_agent_session_id(-100, 7),
            adapter.telegram_agent_session_id(-100, 8),
        )

    def test_reset_uses_unified_lifecycle_and_reports_protected_effect(self):
        bot = FakeBot()
        lifecycle = FakeLifecycle(
            error=SessionBusyError("confirmed effect is executing")
        )
        runtime = types.SimpleNamespace(lifecycle=lifecycle)
        access_patches = self._patch_access()

        with (
            access_patches[0],
            access_patches[1],
            access_patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
        ):
            adapter.handle_agent_reset(bot, Message(text="/agent_reset"))

        self.assertEqual(len(lifecycle.calls), 1)
        self.assertIn("已确认写操作正在执行", bot.replies[-1][0])

    def test_global_control_confirmation_buttons_keep_source_topic(self):
        from app.bot.handlers import _handle_write_confirmation_callback
        from app.modules.telegram_write_confirmations import TelegramWriteConfirmationStore
        from tests.support import isolated_test_database

        for decision in ("confirm", "cancel"):
            with self.subTest(decision=decision), isolated_test_database():
                bot, store = FakeBot(), TelegramWriteConfirmationStore()
                source = Message("/agent")
                source.message_thread_id = 41
                access = self._patch_access()
                with (
                    access[0], access[1], access[2],
                    patch.object(adapter, "get_telegram_write_confirmation_store", return_value=store),
                    patch("app.modules.telegram_write_confirmations.get_telegram_write_confirmation_store", return_value=store),
                    patch.object(adapter, "_apply_agent_control_action", return_value="Media Agent 已关闭") as apply,
                ):
                    adapter.handle_agent_guide(bot, source, TELEBOT)
                    buttons = bot.replies[-1][1]["reply_markup"].buttons
                    preview = next(button for button in buttons if button.text == "关闭全部")
                    _handle_write_confirmation_callback(bot, Call(preview.callback_data, source), TELEBOT)
                    self.assertEqual(bot.answers[-1][1], "请再次确认")
                    buttons = bot.edits[-1][3]["reply_markup"].buttons
                    selected = next(button for button in buttons if button.text == (
                        "确认关闭全部" if decision == "confirm" else "取消"
                    ))
                    other_topic = Message("other topic")
                    other_topic.message_thread_id = 42
                    _handle_write_confirmation_callback(bot, Call(selected.callback_data, other_topic), TELEBOT)
                    self.assertIn("不属于", bot.answers[-1][1])
                    apply.assert_not_called()
                    _handle_write_confirmation_callback(bot, Call(selected.callback_data, source), TELEBOT)
                    self.assertEqual(bot.answers[-1][1], (
                        "Media Agent 已关闭" if decision == "confirm" else "操作已取消"
                    ))
                    if decision == "confirm":
                        apply.assert_called_once_with("disable_all")
                    else:
                        apply.assert_not_called()

    def test_candidate_render_coverage_notice_is_plain_text_and_persists(self):
        view = {
            "items": [{"position": 1, "title": "示例资源.2160p"}],
            "recommended_positions": [1],
            "coverage_notice": '来源 <b>A</b> & "B"；结果仅覆盖已返回范围。',
        }
        escaped_notice = '来源 &lt;b&gt;A&lt;/b&gt; &amp; &quot;B&quot;；结果仅覆盖已返回范围。'
        for expanded, positions, target in ((False, [1], "guangya"), (True, [], "qb")):
            with self.subTest(expanded=expanded, positions=positions, target=target):
                draft = {"handle": "ref_" + "x" * 24, "positions": positions,
                         "target": target, "expanded": expanded, "phase": "select"}
                text, markup = agent_candidates.render(TELEBOT, view, draft)
                self.assertIn(escaped_notice, text.splitlines())
                self.assertEqual(text.count(escaped_notice), 1)
                self.assertNotIn(view["coverage_notice"], text)
                self.assertIn("预检后仍需确认一次", text)
                self.assertTrue(any(button.text == f"预览下载 {len(positions)} 项" for button in markup.buttons))

    def test_candidate_render_omits_empty_coverage_notice(self):
        view = {"items": [{"position": 1, "title": "示例资源.2160p"}], "recommended_positions": [1]}
        draft = {"handle": "ref_" + "x" * 24, "positions": [1],
                 "target": "guangya", "expanded": False, "phase": "select"}
        baseline, _ = agent_candidates.render(TELEBOT, view, draft)
        for coverage_notice in ("", " \n "):
            with self.subTest(coverage_notice=coverage_notice):
                text, _ = agent_candidates.render(TELEBOT, {**view, "coverage_notice": coverage_notice}, draft)
                self.assertEqual(text, baseline)

    def _query_candidate_response(self, answer, candidates, *, status="success", draft_error=None, approval=None):
        from app import database as db
        from app.agent.kernel.persistence import SQLiteKernelStore
        from tests.telegram_delivery_test_harness import offline_telegram_delivery

        bot = FakeBot()
        access = self._patch_access()
        draft = {"handle": "ref_" + "x" * 24, "positions": candidates.get("recommended_positions", []),
                 "target": "guangya", "expanded": False, "phase": "select"}
        publish = publish_foreground_turn if candidates else terminal
        with (isolated_test_database(), access[0], access[1], access[2],
              offline_telegram_delivery(bot, chat_id=-100, user_id=7, secret="offline-telegram-candidate-adapter"),
              patch("app.bot.agent_delivery.publish_foreground_turn", new=publish),
              patch("app.bot.agent_candidates.start_draft", new=AsyncMock(return_value=draft, side_effect=draft_error)) as start):
            source = Message("仙逆完美世界有更新吗？4k的排除1080")
            owner, session_id, _ = adapter._session_for_source(-100, 7, source)
            store = SQLiteKernelStore()
            _, state = asyncio.run(store.begin_turn(owner=owner, session_id=session_id, request_id="candidate-answer"))
            candidate_view = {**candidates, "ref": "ref_" + "a" * 24}
            transport = FakeTelegramTransport(TurnView(
                session_id=session_id, turn_id="turn-candidate-answer", request_id="candidate-answer",
                status=status, answer=answer, error_message="索引站查询失败", candidate_view=candidate_view,
                approval=approval, lifecycle_id=state.lifecycle_id,
            ))
            pipeline = types.SimpleNamespace(get_pending_plan=AsyncMock(return_value=approval))
            runtime = types.SimpleNamespace(telegram=transport, store=store, session=types.SimpleNamespace(pipeline=pipeline))
            with (patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
                  patch("app.bot.agent_candidates.current_candidate_view", new=AsyncMock(return_value=candidate_view))):
                self.assertTrue(adapter.handle_agent_message(bot, TELEBOT, source))
            with db.get_conn() as conn:
                delivery_states = [row["status"] for row in conn.execute("SELECT status FROM telegram_notification_outbox ORDER BY id")]
        messages = [(text, kwargs) for text, _, _, kwargs in bot.edits]
        messages += [(text, kwargs) for _, text, kwargs in bot.sent]
        messages += bot.replies
        return messages, start, delivery_states

    def test_no_recommendation_keeps_query_answer_without_download_keyboard(self):
        candidates = {"items": [{"position": 1, "title": "完美世界.S01E01.1080p"}],
                      "recommended_positions": []}
        for answer in (
            "仙逆、完美世界均没有已播缺集。",
            "暂未找到符合4K且排除1080p条件的资源。",
            "索引站超时，暂时无法判断是否有符合条件的资源。",
            "找到两项可查看的2160p资源，可按序号指定预检。",
        ):
            with self.subTest(answer=answer):
                messages, start, _ = self._query_candidate_response(answer, candidates)
                self.assertTrue(any(answer in text for text, _ in messages))
                self.assertFalse(any(kwargs.get("reply_markup") for _, kwargs in messages))
                self.assertFalse(any("资源搜索与批选" in text for text, _ in messages))
                start.assert_not_called()

    def test_explicitly_selected_general_resources_keep_the_manual_picker(self):
        candidates = {"items": [{"position": 2, "title": "示例资源.2160p"}],
                      "recommended_positions": [], "explicit_selection": True}
        messages, start, states = self._query_candidate_response("找到一个符合要求的版本。", candidates)
        self.assertTrue(any("找到一个符合要求的版本" in text for text, _ in messages))
        self.assertEqual(sum(bool(kwargs.get("reply_markup")) for _, kwargs in messages), 1)
        start.assert_awaited_once()
        self.assertEqual(states, ["sent", "sent"])

    def test_empty_candidate_items_never_generate_preview_controls(self):
        messages, start, _ = self._query_candidate_response(
            "未找到匹配资源。", {"items": [], "recommended_positions": [1]})
        self.assertTrue(any("未找到匹配资源" in text for text, _ in messages))
        self.assertFalse(any(kwargs.get("reply_markup") for _, kwargs in messages))
        start.assert_not_called()

    def test_candidate_draft_failure_preserves_completed_answer(self):
        answer = "已核对媒体库，尚缺两集。"
        candidates = {"items": [{"position": 1}], "recommended_positions": [1]}
        for error in (adapter.SelectionInvalidError(), OSError("private storage detail")):
            with self.subTest(error=type(error).__name__):
                messages, start, states = self._query_candidate_response(answer, candidates, draft_error=error)
                start.assert_awaited_once()
                output = "\n".join(text for text, _ in messages)
                self.assertEqual(output.count(answer), 1)
                if isinstance(error, OSError):
                    self.assertEqual(states, ["sent", "retry_wait"])
                else:
                    self.assertEqual(states, ["sent", "sent"])
                    self.assertEqual(output.count("重新搜索"), 1)
                self.assertNotIn("Agent 暂时无法完成", output)
                self.assertNotIn("private storage detail", output)
                self.assertFalse(any(kwargs.get("reply_markup") for _, kwargs in messages))

    def test_empty_rendered_answer_or_no_chunks_gets_readable_receipt(self):
        fallback = "Agent 未返回可显示的回答，请重试。"
        for answer in ("", " \x00 "):
            messages, _, _ = self._query_candidate_response(answer, {})
            self.assertEqual([text for text, _ in messages].count(fallback), 1)
        with patch.object(adapter, "split_telegram_html", return_value=()):
            messages, _, _ = self._query_candidate_response("正文", {})
        self.assertEqual([text for text, _ in messages].count(fallback), 1)

    def test_multipart_approval_only_last_message_has_plan_buttons(self):
        approval = ApprovalView(
            plan_id="plan_1234567890abcdef", tool_name="resources.download", effect="WRITE",
            preview={"data": {"receiving_folders": ["📂" * 240] * 3,
                             "resources": [{"title": "🎞" * 180}] * 5, "effects": ["📦" * 180] * 4}},
            result={}, expires_at="", confirmation={"action": "预览资源"},
        )
        messages, _, _ = self._query_candidate_response("", {}, status="approval_required", approval=approval)
        parts = [(text, kwargs.get("reply_markup")) for text, kwargs in messages if text != "思考中…"]
        self.assertGreater(len(parts), 1)
        self.assertIn("等待确认", parts[0][0])
        self.assertTrue(all(markup is None for _, markup in parts[:-1]))
        self.assertIn("确认后才会执行", parts[-1][0])
        self.assertIn("agk:c:" + approval.plan_id, [b.callback_data for b in parts[-1][1].buttons])

    def test_recommendation_is_appended_after_the_complete_answer(self):
        answer = "结论：完美世界有4K资源。\n" + "查询依据与版本说明。" * 700 + "\n完整回答结束。"
        messages, start, states = self._query_candidate_response(answer, {
            "items": [{"position": 1, "title": "完美世界.S01E01.2160p"}],
            "recommended_positions": [1],
        })
        bodies = "\n".join(text for text, _ in messages)
        self.assertIn("结论：完美世界有4K资源", bodies)
        self.assertIn("完整回答结束", bodies)
        controls = [(text, kwargs) for text, kwargs in messages if kwargs.get("reply_markup")]
        self.assertEqual(len(controls), 1)
        self.assertIn("资源推荐与批选", controls[0][0])
        self.assertNotIn("结论：", controls[0][0])
        self.assertTrue(any("预览下载 1 项" == button.text
                            for row in controls[0][1]["reply_markup"].inline_keyboard for button in row))
        start.assert_awaited_once()
        self.assertGreater(len(states), 2)
        self.assertTrue(all(state == "sent" for state in states))

    def test_failed_or_cancelled_turn_cannot_be_replaced_by_a_candidate_card(self):
        for status, expected in (("failed", "索引站查询失败"), ("cancelled", "已停止")):
            with self.subTest(status=status):
                messages, start, _ = self._query_candidate_response("", {
                    "items": [{"position": 1, "title": "仙逆.2160p"}], "recommended_positions": [1],
                }, status=status)
                self.assertTrue(any(expected in text for text, _ in messages))
                self.assertFalse(any(kwargs.get("reply_markup") for _, kwargs in messages))
                start.assert_not_called()

    def test_telegram_agent_switch_uses_shared_truth_values(self):
        # 准入与 /agent 状态文案都按 config.get_bool 解析；曾经的私有解析不认 y。
        for raw, expected in (("y", True), (" On ", True), ("YES", True), ("0", False), ("", False), ("no", False)):
            with self.subTest(raw=raw):
                self.config_values["TG_AGENT_ENABLED"] = raw
                access = self._patch_access()
                with access[0], access[1]:
                    allowed = adapter.telegram_agent_access(-100, 7)
                self.assertEqual(allowed != "disabled", expected)

    def test_disabled_agent_does_not_capture_normal_telegram_text(self):
        bot = FakeBot()
        with patch.object(adapter, "is_agent_enabled", return_value=False):
            self.assertFalse(adapter.handle_agent_message(bot, TELEBOT, Message()))
        self.assertEqual(bot.replies, [])

    def test_query_admission_failure_replies_once_in_original_topic(self):
        message = Message()
        message.message_thread_id = 41
        for dependency in ("app.modules.telegram_topic_routing.topic_mode_enabled",
                           "app.bot.agent_adapter.get_agent_kernel_runtime"):
            with self.subTest(dependency=dependency):
                bot = FakeBot()
                access, enabled, rate = self._patch_access()
                with (isolated_test_database(), access, enabled, rate,
                      patch(dependency, side_effect=RuntimeError("private storage detail")) as refused):
                    self.assertTrue(adapter.handle_agent_message(bot, TELEBOT, message))
                refused.assert_called_once()
                self.assertEqual(len(bot.replies), 1)
                text, kwargs = bot.replies[0]
                self.assertEqual(kwargs["message_thread_id"], 41)
                self.assertIn("重试", text)
                self.assertNotIn("private", text)
                self.assertEqual((bot.edits, bot.sent), ([], []))

    def test_stream_display_toggle_keeps_progress_and_final_reply(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                factory = EventFactory(session_id="s", turn_id="t", request_id="r")
                transport = FakeTelegramTransport(
                    TurnView(session_id="s", turn_id="t", request_id="r", status="success", answer="完整结果"),
                    events=(factory.create(AgentEventType.TURN_STARTED, {"stream_display_enabled": enabled}),
                            factory.create(AgentEventType.MODEL_STARTED, {"round": 1}),
                            factory.create(AgentEventType.MODEL_DELTA, {"round": 1, "delta": "仅属于草稿的文字"}),
                            factory.create(AgentEventType.MODEL_TOOL_CALL, {"tool": "library.search"})),
                )
                bot = FakeBot()
                access = self._patch_access()
                with access[0], access[1], access[2], patch.object(adapter, "get_agent_kernel_runtime", return_value=types.SimpleNamespace(telegram=transport, store=FakeStore())):
                    adapter.handle_agent_message(bot, TELEBOT, Message())
                text = "\n".join(edit[0] for edit in bot.edits)
                self.assertEqual("仅属于草稿的文字" in text, enabled)
                self.assertIn("正在查询媒体库", text)
                self.assertIn("完整结果", bot.edits[-1][0])

    def test_query_streams_typing_and_renders_markdown_as_telegram_html(self):
        factory = EventFactory(
            session_id="tg_session",
            turn_id="turn-stream",
            request_id="request-stream",
        )
        answer = (
            "### 2026 新番推荐\n"
            "1. **《葬送的芙莉莲》第二季**\n"
            "   - **题材**：奇幻 / 冒险\n\n"
            "---\n"
            "> 定档信息可能变化。"
        )
        transport = FakeTelegramTransport(
            TurnView(
                session_id="tg_session",
                turn_id="turn-stream",
                request_id="request-stream",
                status="success",
                answer=answer,
            ),
            events=(
                factory.create(AgentEventType.MODEL_STARTED, {"round": 1}),
                factory.create(
                    AgentEventType.MODEL_DELTA,
                    {"round": 1, "delta": answer[:35]},
                ),
                factory.create(
                    AgentEventType.MODEL_DELTA,
                    {"round": 1, "delta": answer[35:]},
                ),
            ),
        )
        runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
        bot = FakeDraftBot()
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
        ):
            handled = adapter.handle_agent_message(
                bot, TELEBOT, Message("2026 新番推荐")
            )

        self.assertTrue(handled)
        self.assertTrue(any(action == "typing" for _, action, _ in bot.actions))
        self.assertEqual(bot.drafts, [])
        self.assertEqual(bot.sent[0][2]["reply_to_message_id"], 11)
        streamed = [
            text
            for text, _chat, _message, _kwargs in bot.edits
            if "正在输出" in text
        ]
        self.assertTrue(streamed)
        self.assertIn("<b>2026 新番推荐</b>", streamed[0])
        final_text, _chat_id, _message_id, final_kwargs = bot.edits[-1]
        self.assertEqual(final_kwargs["parse_mode"], "HTML")
        self.assertIn("<b>2026 新番推荐</b>", final_text)
        self.assertIn("<b>《葬送的芙莉莲》第二季</b>", final_text)
        self.assertIn("────────", final_text)
        self.assertIn("<blockquote>定档信息可能变化。</blockquote>", final_text)
        self.assertNotIn("###", final_text)
        self.assertNotIn("**", final_text)
        self.assertNotIn("正在输出", final_text)

    def test_partial_answer_preserves_full_markdown_and_execution_trace(self):
        answer = "## 部分完成\n" + "已核对的说明。" * 900 + "\n**最后一部仍待确认，可以继续。**"
        rendered = adapter._render_turn(TurnView(
            session_id="partial", turn_id="turn", request_id="request", status="partial",
            answer=answer, tool_calls=("library.check_updates",),
        ))
        self.assertIn("<b>部分完成</b>", rendered)
        self.assertIn("最后一部仍待确认，可以继续。", rendered)
        self.assertIn("🔎 执行：", rendered)
        self.assertNotIn("Agent 暂时无法完成", rendered)

    def test_long_stream_keeps_the_first_page_until_final_continuations(self):
        factory = EventFactory(
            session_id="tg_session",
            turn_id="turn-long-stream",
            request_id="request-long-stream",
        )
        answer = "\n".join(
            f"{index}. **推荐 {index}**：" + ("详细说明" * 20)
            for index in range(1, 81)
        )
        transport = FakeTelegramTransport(
            TurnView(
                session_id="tg_session",
                turn_id="turn-long-stream",
                request_id="request-long-stream",
                status="success",
                answer=answer,
            ),
            events=(
                factory.create(AgentEventType.MODEL_STARTED, {"round": 1}),
                factory.create(
                    AgentEventType.MODEL_DELTA,
                    {"round": 1, "delta": answer},
                ),
            ),
        )
        runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
        bot = FakeDraftBot()
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
        ):
            handled = adapter.handle_agent_message(
                bot, TELEBOT, Message("最近有什么推荐的美剧")
            )

        self.assertTrue(handled)
        streamed = [
            text
            for text, _chat, _message, _kwargs in bot.edits
            if "正在输出" in text
        ]
        self.assertTrue(streamed)
        preview = streamed[-1]
        self.assertIn("完成后分段发送", preview)
        self.assertIn("<b>推荐 1</b>", preview)
        self.assertNotIn("<b>推荐 80</b>", preview)
        self.assertLessEqual(telegram_html_text_length(preview), adapter._TELEGRAM_MESSAGE_LIMIT)

        final_chunks = [bot.edits[-1][0], *(text for _chat, text, _kwargs in bot.sent[1:])]
        self.assertGreater(len(final_chunks), 1)
        self.assertTrue(
            all(
                telegram_html_text_length(chunk) <= adapter._MAX_MESSAGE
                for chunk in final_chunks
            )
        )
        complete = "\n".join(final_chunks)
        self.assertIn("<b>推荐 1</b>", complete)
        self.assertIn("<b>推荐 80</b>", complete)
        self.assertNotIn("正在输出", complete)

    def test_stream_keeps_opening_beyond_the_old_720_character_window(self):
        from unittest.mock import Mock
        progress = Mock(mode="edit")
        progress.update.return_value = True
        observer = adapter._TelegramEventObserver(progress)
        factory = EventFactory(session_id="s", turn_id="t", request_id="r")
        first = "正文起点。" + "第一段内容。" * 50
        second = "第二段内容。" * 100
        async def play():
            for typ, payload in (
                (AgentEventType.MODEL_STARTED, {"round": 1}),
                (AgentEventType.MODEL_DELTA, {"round": 1, "delta": first}),
                (AgentEventType.MODEL_DELTA, {"round": 1, "delta": second}),
                (AgentEventType.MODEL_TOOL_CALL, {"tool": "library.search"}),
                (AgentEventType.TOOL_COMPLETED, {}),
                (AgentEventType.MODEL_STARTED, {"round": 2}),
            ):
                await observer(factory.create(typ, payload))
                await asyncio.sleep(0.02)
        asyncio.run(observer.consume(play()))
        rendered = [c.args[0] for c in progress.update.call_args_list]
        self.assertGreater(len(rendered), 1)
        self.assertTrue(all("正文起点。" in text for text in rendered[1:]))
        self.assertIn(first + second, rendered[-1])
        self.assertNotIn("下面显示最新", rendered[-1])

    def test_full_preview_is_not_rerendered_for_every_hidden_tail_token(self):
        from unittest.mock import Mock
        progress = Mock(mode="edit")
        progress.update.return_value = True
        observer = adapter._TelegramEventObserver(progress)
        factory = EventFactory(session_id="s", turn_id="t", request_id="r")
        async def play():
            await observer(factory.create(AgentEventType.MODEL_DELTA, {"round": 1, "delta": "正文" * 3000}))
            await asyncio.sleep(0.02)
            with patch.object(adapter, "_render_stream_preview", wraps=adapter._render_stream_preview) as render:
                for _ in range(100):
                    await observer(factory.create(AgentEventType.MODEL_DELTA, {"round": 1, "delta": "继续"}))
                await asyncio.sleep(0.02)
                self.assertEqual(render.call_count, 1)
        asyncio.run(observer.consume(play()))
        self.assertEqual(progress.update.call_count, 1)

    def test_stream_overflow_preview_never_exceeds_telegram_hard_limit(self):
        preview = adapter._render_stream_preview(
            "**超长回答**\n" + ("😀" * 3_000)
        )

        self.assertLessEqual(
            telegram_html_text_length(preview),
            adapter._TELEGRAM_MESSAGE_LIMIT,
        )
        self.assertIn("完成后分段发送", preview)
        self.assertIn("<b>超长回答</b>", preview)
        self.assertIn("正在输出", preview)

    def test_query_renders_kernel_approval_with_direct_effect_buttons(self):
        approval = ApprovalView(
            plan_id="plan_1234567890abcdef",
            tool_name="rss.create_subscription",
            effect="WRITE",
            preview={
                "summary": "将创建 RSS 订阅",
                "data": {
                    "target": "qb",
                    "count": 1,
                    "effects": ["创建一条每 6 小时刷新的 RSS 规则"],
                },
            },
            result={},
            expires_at="2026-09-03T12:00:00Z",
            confirmation={
                "action": "创建 RSS 订阅",
                "impact": "确认后会保存订阅规则。",
                "reversibility": "可在 RSS 页面删除。",
            },
        )
        transport = FakeTelegramTransport(
            TurnView(
                session_id="tg_session",
                turn_id="turn",
                request_id="request",
                status="approval_required",
                approval=approval,
            )
        )
        runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
        bot = FakeBot()
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
        ):
            handled = adapter.handle_agent_message(
                bot, TELEBOT, Message("创建 RSS 订阅")
            )
        self.assertTrue(handled)
        self.assertEqual(len(transport.queries), 1)
        markup = bot.edits[-1][3]["reply_markup"]
        self.assertEqual(
            [button.callback_data for button in markup.buttons],
            ["agk:c:plan_1234567890abcdef", "agk:x:plan_1234567890abcdef", "agk:e:plan_1234567890abcdef",
             "agk:d:plan_1234567890abcdef:0", "agk:r:plan_1234567890abcdef"],
        )
        self.assertIn("等待确认", bot.edits[-1][0])
        self.assertIn("创建 RSS 订阅", bot.edits[-1][0])
        self.assertIn("qBittorrent", bot.edits[-1][0])
        self.assertIn("确认后会保存订阅规则", bot.edits[-1][0])

    def test_subscription_create_approval_distinguishes_same_title_before_confirmation(self):
        from app.discovery.models import MediaCard
        from app.modules.media_subscriptions import MediaSubscriptionService

        title = "同名 & <作品>"
        cases = (("101", "2019", 1), ("202", "2024", 2))
        cards = {identifier: MediaCard("tmdb", identifier, "tv", title, year=year)
                 for identifier, year, _ in cases}
        discovery = types.SimpleNamespace(get_detail=lambda provider, media_type, identifier: cards[identifier])
        with isolated_test_database(), patch("app.modules.media_subscriptions.get_discovery_service", return_value=discovery):
            service = MediaSubscriptionService()
            for identifier, year, season in cases:
                with self.subTest(identifier=identifier):
                    prepared = service.prepare_change("create", {
                        "provider": "tmdb", "external_id": identifier, "media_type": "tv", "season": season,
                        "action": "auto", "download_target": "both",
                    })
                    approval = ApprovalView(
                        plan_id=f"subscription_plan_{identifier}", tool_name="subscriptions.create", effect="WRITE",
                        preview=prepared["preview"], result={}, expires_at="2026-09-03T12:00:00Z",
                        confirmation={"action": "创建媒体追更订阅"},
                    )
                    transport = FakeTelegramTransport(TurnView("tg_session", "turn", "request", "approval_required", approval=approval))
                    runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
                    bot = FakeBot()
                    config_patch, enabled_patch, limiter_patch = self._patch_access()
                    with (config_patch, enabled_patch, limiter_patch,
                          patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime)):
                        self.assertTrue(adapter.handle_agent_message(bot, TELEBOT, Message("创建媒体追更订阅")))
                    body, _, _, options = bot.edits[-1]
                    self.assertIn(f"<b>作品</b>：同名 &amp; &lt;作品&gt; · {year} · 剧集", body)
                    self.assertIn(f"第 {season} 季", body)
                    self.assertIn(f"TMDB #{identifier}", body)
                    self.assertIn("<b>追更策略</b>：自动下载", body)
                    self.assertIn("<b>下载目标</b>：光鸭云盘 + qBittorrent", body)
                    self.assertEqual(options["reply_markup"].buttons[0].callback_data, f"agk:c:{approval.plan_id}")
                    self.assertFalse(transport.confirmations)

    def test_subscription_change_approval_shows_saved_subscription_identity(self):
        from app.modules.media_subscriptions import MediaSubscriptionService
        from app.repositories.media_subscriptions import add_media_subscription

        with isolated_test_database():
            subscription_id = add_media_subscription(provider="tmdb", external_id="202", tmdb_id="202",
                media_type="tv", title="同名剧", year="2024", monitor_mode="selected", seasons=[2])
            service = MediaSubscriptionService()
            for operation, change in (("update", {"enabled": False}), ("delete", {})):
                with self.subTest(operation=operation):
                    prepared = service.prepare_change(operation, {"subscription_id": subscription_id, **change})
                    approval = ApprovalView("subscription_plan_202", f"subscriptions.{operation}", "WRITE",
                                            prepared["preview"], {}, "2026-09-03T12:00:00Z")
                    body = adapter._render_approval_turn(TurnView("tg_session", "turn", "request", "approval_required", approval=approval))
                    self.assertIn(f"<b>订阅编号</b>：#{subscription_id}", body)
                    self.assertIn("<b>作品</b>：同名剧", body)
                    self.assertIn("第 2 季", body)

    def test_callback_preflight_outage_preserves_topic_card_for_retry(self):
        import sqlite3
        from contextlib import ExitStack

        from app.agent.feature_gate import RuntimeFenceError
        from app.modules import telegram_topic_routing as routing

        owner = adapter.telegram_agent_owner(-100, 7)
        session = "topic_session_41"
        plan = "plan_1234567890abcdef"
        with isolated_test_database(), ExitStack() as scope:
            route = routing.create_session_callback_route(owner, session, 41)
            for access_patch in self._patch_access():
                scope.enter_context(access_patch)
            for candidate in (False, True):
                data = (f"agk:s:{route}:ref_{'a' * 24}:e" if candidate else f"agk:x:{route}:{plan}")
                for failure in ("route", "runtime"):
                    with self.subTest(candidate=candidate, failure=failure), ExitStack() as outage:
                        bot = FakeBot()
                        source = Message("原卡", user_id=0, message_id=33)
                        source.message_thread_id = 41
                        call = Call(data, source)
                        if failure == "route":
                            outage.enter_context(patch.object(routing.db, "kv_get",
                                side_effect=sqlite3.OperationalError("fixture unavailable")))
                        else:
                            fault = RuntimeFenceError("runtime_changed_during_creation")
                            outage.enter_context(patch("app.agent.kernel.bootstrap._capture_creation_binding", side_effect=fault))
                        adapter.handle_agent_callback(bot, call, TELEBOT)
                        self.assertEqual(len(bot.answers), 1)
                        self.assertEqual(bot.answers[0][0], call.id)
                        self.assertTrue(bot.answers[0][2]["show_alert"])
                        self.assertIn("稍后重试", bot.answers[0][1])
                        self.assertEqual((bot.edits, bot.sent), ([], []))
            self.assertEqual(routing.resolve_session_callback_route(owner, route, 41), session)

    def test_confirm_callback_preserves_keyboard_for_replaced_plan(self):
        transport = FakeTelegramTransport(None)
        store = types.SimpleNamespace(load=AsyncMock(return_value=types.SimpleNamespace(
            pending_effect_plan_id="plan_replaced_123456",
        )))
        runtime = types.SimpleNamespace(telegram=transport, store=store)
        bot = FakeBot()
        message = Message("preview", user_id=0, message_id=33)
        message.reply_markup = Markup()
        call = Call("agk:c:plan_1234567890abcdef", message)
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
        ):
            adapter.handle_agent_callback(bot, call, TELEBOT)

        self.assertEqual(transport.confirmations, [])
        self.assertEqual(bot.edits, [])
        assert (message.reply_markup) is not None
        self.assertIn("已处理或被替代", bot.answers[-1][1])
        self.assertTrue(bot.answers[-1][2]["show_alert"])

    def test_cancel_callback_keeps_pending_card_on_error_and_allows_retry(self):
        plan_id = "plan_1234567890abcdef"
        state = types.SimpleNamespace(pending_effect_plan_id=plan_id, lifecycle_id="lifecycle-fixture")
        store = types.SimpleNamespace(load=AsyncMock(return_value=state))

        async def cancel(envelope):
            if cancel_effect.await_count == 1:
                raise RuntimeError("fixture cancellation unavailable before state change")
            state.pending_effect_plan_id = ""
            return True

        cancel_effect = AsyncMock(side_effect=cancel)
        runtime = types.SimpleNamespace(
            telegram=types.SimpleNamespace(cancel_effect=cancel_effect), store=store,
        )
        bot = FakeBot()
        message = Message("有效确认卡", user_id=0, message_id=33)
        markup = Markup()
        markup.add(
            Button("确认执行", f"agk:c:{plan_id}"),
            Button("取消", f"agk:x:{plan_id}"),
        )
        message.reply_markup = markup
        call = Call(f"agk:x:{plan_id}", message)
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
            patch.object(adapter, "_settle_candidate_draft") as settle,
            patch("app.bot.agent_delivery.publish_plan_cancellation") as publish,
        ):
            adapter.handle_agent_callback(bot, call, TELEBOT)

            cancel_effect.assert_awaited_once()
            self.assertEqual(state.pending_effect_plan_id, plan_id)
            self.assertEqual(bot.edits, [])
            self.assertEqual(bot.sent, [])
            self.assertIs(message.reply_markup, markup)
            self.assertEqual(len(markup.buttons), 2)
            settle.assert_not_called()
            publish.assert_not_called()
            feedback = bot.answers[-1][1]
            self.assertRegex(feedback, r"取消.*(?:未核实|无法核实)")
            self.assertIs(bot.answers[-1][2].get("show_alert"), True)
            for misleading in ("已失效", "已过期", "已处理", "已取消"):
                self.assertNotIn(misleading, feedback)

            call.id = "callback-cancel-retry"
            adapter.handle_agent_callback(bot, call, TELEBOT)

            self.assertEqual(cancel_effect.await_count, 2)
            self.assertEqual(state.pending_effect_plan_id, "")
            publish.assert_called_once()
            self.assertEqual(publish.call_args.args, (state, plan_id))
            cancel_args = cancel_effect.await_args
            assert cancel_args is not None
            self.assertEqual(publish.call_args.kwargs["delivery_route"], cancel_args.args[0].delivery_route)
            self.assertEqual(bot.sent, [])
            settle.assert_called_once()
            self.assertEqual(settle.call_args.args[2], plan_id)
            self.assertIn("已取消", settle.call_args.args[3])
            self.assertIn("已取消", bot.answers[-1][1])

    def test_confirm_callback_executes_plan_without_model_protocol(self):
        factory = EventFactory(
            session_id="tg_session",
            turn_id="turn-confirm",
            request_id="tgcb_callback-1",
        )
        transport = FakeTelegramTransport(
            None,
            confirm_events=(factory.create(
                AgentEventType.MODEL_STARTED,
                {"round": 2, "phase": "confirmed_synthesis"},
            ),),
        )
        runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
        bot = FakeBot()
        message = Message("preview", user_id=0, message_id=33)
        call = Call("agk:c:plan_1234567890abcdef", message)
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
            patch("app.bot.agent_delivery.publish_foreground_turn", side_effect=terminal) as publish,
        ):
            adapter.handle_agent_callback(bot, call, TELEBOT)
        self.assertEqual(len(transport.confirmations), 1)
        self.assertEqual(publish.call_args.kwargs["confirmed_plan_id"], transport.confirmations[0].plan_id)
        self.assertEqual(publish.call_args.kwargs["progress"].message_id, message.message_id)
        self.assertIn("正在核对确认计划", bot.sent[0][1])
        self.assertTrue(any(
            "正在整理结果" in edit[0] and edit[2] != message.message_id for edit in bot.edits
        ))
        self.assertIn("订阅已创建", bot.edits[-1][0])
        self.assertEqual([edit[2] for edit in bot.edits].count(message.message_id), 1)

    def test_confirm_callback_finishes_a_claimed_effect_failure_after_observer_progress(self):
        effect_result = {
            "ok": False,
            "status": "confirmation_stale",
            "summary": "资源快照已失效，请重新预检",
        }
        factory = EventFactory(
            session_id="tg_session",
            turn_id="turn-confirm-failure",
            request_id="tgcb_callback-1",
        )
        transport = FakeTelegramTransport(
            TurnView(
                session_id="tg_session",
                turn_id="turn-query-unused",
                request_id="query-unused",
                status="success",
            ),
            confirm_events=(
                factory.create(
                    AgentEventType.EFFECT_FAILED,
                    {
                        "code": "confirmation_stale",
                        "message": "资源快照已失效，请重新预检",
                        "result": effect_result,
                    },
                ),
                factory.create(
                    AgentEventType.TURN_FAILED,
                    {
                        "code": "confirmation_stale",
                        "message": "资源快照已失效，请重新预检",
                    },
                ),
            ),
            confirm_view=TurnView(
                session_id="tg_session",
                turn_id="turn-confirm-failure",
                request_id="tgcb_callback-1",
                status="failed",
                effect_result=effect_result,
                error_code="confirmation_stale",
                error_message="资源快照已失效，请重新预检",
            ),
        )
        runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
        bot = FakeBot()
        call = Call("agk:c:plan_1234567890abcdef", Message("preview", user_id=0, message_id=33))
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
            patch.object(adapter, "_settle_candidate_draft", return_value=None),
        ):
            adapter.handle_agent_callback(bot, call, TELEBOT)

        self.assertEqual(len(transport.confirmations), 1)
        self.assertIn("正在核对确认计划", bot.sent[0][1])
        self.assertTrue(any(
            "执行未完成，正在整理结果…" in edit[0] and edit[2] != call.message.message_id for edit in bot.edits
        ))
        self.assertIn("资源快照已失效", bot.edits[-1][0])
        self.assertIn("请重新预检", bot.edits[-1][0])
        self.assertNotIn("执行未完成，正在整理结果…", bot.edits[-1][0])
        self.assertIsNone(bot.edits[-1][3]["reply_markup"])

    def test_confirm_callback_reports_unclaimed_failure_without_editing_original_card(self):
        transport = FakeTelegramTransport(
            TurnView(
                session_id="tg_session",
                turn_id="turn-query-unused",
                request_id="query-unused",
                status="success",
            ),
            confirm_view=TurnView(
                session_id="tg_session",
                turn_id="turn-confirm-invalid",
                request_id="tgcb_callback-1",
                status="failed",
                error_code="confirmation_invalid",
                error_message="确认计划无效、已过期或已被使用",
            ),
        )
        runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
        bot = FakeBot()
        call = Call("agk:c:plan_1234567890abcdef", Message("preview", user_id=0, message_id=33))
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
        ):
            adapter.handle_agent_callback(bot, call, TELEBOT)

        self.assertEqual(len(transport.confirmations), 1)
        self.assertEqual(bot.edits, [])
        self.assertIn("正在核对确认计划", bot.sent[0][1])
        self.assertIn("这次确认未被接受", bot.replies[-1][0])
        self.assertIn("已过期或已被使用", bot.replies[-1][0])
        self.assertIn("重新生成预览", bot.replies[-1][0])
        self.assertIn("正在核对确认计划", bot.answers[-1][1])
        self.assertEqual(len(bot.sent), 1)
        self.assertEqual(len(bot.deleted), 1)

    def test_real_kernel_duplicate_and_expired_confirm_do_not_edit_or_execute_again(self):
        import asyncio
        import tempfile
        from pathlib import Path

        from app.agent.confirmation import ConfirmationStore
        from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
        from app.agent.kernel.effects import ConfirmationEffectPlanStore
        from app.agent.kernel.tool_calls import PreparedEffect
        from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
        from app.agent.kernel.pipeline import ToolPipeline
        from app.agent.kernel.session import AgentSession
        from app.agent.kernel.state import InMemorySessionStateStore
        from app.agent.transports import QueryEnvelope, TelegramKernelTransport
        from tests.test_agent_kernel_core import ScriptedModel

        clock = [1000.0]
        executions = []

        def execute(_arguments, _snapshot, _context):
            executions.append("write")
            return {"summary": "测试写操作已完成"}

        tool = KernelToolSpec(
            name="download.pause",
            domain="download",
            description="暂停下载任务",
            examples=("暂停下载",),
            input_schema={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            effect=ToolEffect.WRITE,
            prepare=lambda _arguments, _context: PreparedEffect(
                preview={"summary": "将执行测试写操作"},
                snapshot_fingerprint="test-snapshot",
            ),
            execute_confirmed=execute,
        )
        catalog = ToolCatalog([tool])
        state = InMemorySessionStateStore()
        model = ScriptedModel(
            [[
                ModelEvent(
                    ModelEventType.TOOL_CALL_COMPLETED,
                    tool_call=ModelToolCall("write", tool.name, {}),
                ),
                ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls"),
            ]]
        )
        session = AgentSession(
            model=model,
            catalog=catalog,

            pipeline=ToolPipeline(catalog=catalog, state_store=state, effect_store=ConfirmationEffectPlanStore(
                ConfirmationStore(clock=lambda: clock[0]),
            )),
            state_store=state,
        )
        model.rounds.append(list(model.rounds[0]))
        model.rounds.insert(1, [ModelEvent(ModelEventType.TEXT_DELTA, text="测试写操作已完成"),
                                ModelEvent(ModelEventType.FINISH, finish_reason="stop")])
        transport = TelegramKernelTransport(session)
        owner = adapter.telegram_agent_owner(-100, 7)
        session_id = adapter.telegram_agent_session_id(-100, 7)
        bot = FakeBot()
        call = Call(
            "agk:c:placeholder",
            Message("preview", chat_id=-100, user_id=0, message_id=33),
        )
        call.message.message_thread_id = 73
        runtime = types.SimpleNamespace(telegram=transport, store=None)
        patches = self._patch_access()

        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "app.database.resolve_db_path",
            return_value=Path(temp_dir) / "kernel-test.db",
        ), patch.object(
            adapter, "get_agent_kernel_runtime", return_value=runtime
        ), patch.object(
            adapter, "_settle_candidate_draft", return_value=None
        ):
            preview = asyncio.run(
                transport.query(
                    QueryEnvelope(
                        owner=owner,
                        session_id=session_id,
                        message="手动清洗云盘目录",
                    )
                )
            )
            assert (preview.approval) is not None
            call.data = f"agk:c:{preview.approval.plan_id}"

            with patches[0], patches[1], patches[2]:
                adapter.handle_agent_callback(bot, call, TELEBOT)
            first_edits = list(bot.edits)
            self.assertTrue(first_edits)
            self.assertIn("测试写操作已完成", first_edits[-1][0])

            # 同一一次性计划再次确认：真实 Kernel 只发 TURN_FAILED，
            # 不应让 TG observer 把原来的终态重新改成工具进度。
            call.id = "callback-duplicate"
            with patches[0], patches[1], patches[2]:
                adapter.handle_agent_callback(bot, call, TELEBOT)
            self.assertEqual(bot.edits, first_edits)
            self.assertIn("这次确认未被接受", bot.replies[-1][0])
            self.assertEqual(executions, ["write"])

            # 新预览超过默认十分钟后点击：不执行、不改原消息，但必须给明确反馈。
            preview = asyncio.run(transport.query(QueryEnvelope(
                owner=owner, session_id=session_id, message="重新预览云盘文件变更",
            )))
            assert preview.approval is not None
            call.data = f"agk:c:{preview.approval.plan_id}"
            call.id = "callback-expired"
            clock[0] += 601
            with patches[0], patches[1], patches[2]:
                adapter.handle_agent_callback(bot, call, TELEBOT)

        self.assertEqual(bot.edits, first_edits)
        self.assertEqual(executions, ["write"])
        self.assertIn("这次确认未被接受", bot.replies[-1][0])
        self.assertIn("已过期或已被使用", bot.replies[-1][0])
        self.assertIn("重新生成预览", bot.replies[-1][0])
        self.assertEqual(len(model.requests), 3)

    def test_stop_command_calls_session_scoped_stop_and_replies_in_topic(self):
        message = Message("/stop", user_id=7, message_id=51)
        message.message_thread_id = 41
        runtime = types.SimpleNamespace()
        owner, session_id = "tg-owner", "tg-topic-session"
        result = {
            "status": "critical_pending",
            "model_turn": "stopping",
            "confirmation": "uncancellable",
            "background_tasks": [],
            "uncancellable": ["atomic-write"],
            "stopped": False,
        }
        bot = FakeBot()
        access = self._patch_access()
        with (
            access[0],
            access[1],
            access[2],
            patch.object(adapter, "_session_for_source", return_value=(owner, session_id, 41)),
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
            patch(
                "app.agent.task_stop.stop_agent_session",
                new=AsyncMock(return_value=result),
            ) as stop,
        ):
            adapter.handle_agent_stop(bot, message)

        stop.assert_awaited_once_with(runtime, owner, session_id)
        self.assertIn("原子写不可中断", bot.replies[-1][0])
        self.assertIn("后台任务：0 项", bot.replies[-1][0])
        self.assertEqual(bot.replies[-1][1]["message_thread_id"], 41)

    def test_model_page_callback_edits_the_source_message_for_next_page(self):
        source = Message("/model", user_id=7, message_id=44)
        source.message_thread_id = 41
        call = Call("tgm:page-token", source)
        bot = FakeBot()
        settings = types.SimpleNamespace(
            api_url="https://provider.example/v1",
            api_key="provider-key",
            protocol="auto",
            model="default-model",
            timeout_seconds=2,
        )
        models = [f"model-{index}" for index in range(10)]
        access = self._patch_access()
        with (
            access[0],
            access[1],
            access[2],
            patch(
                "app.modules.telegram_model_preferences.claim_model_callback",
                return_value={
                    "session_id": "tg-topic-session",
                    "action": "page",
                    "page": 1,
                },
            ),
            patch(
                "app.agent.kernel.provider_model.ProviderSettings.from_config",
                return_value=settings,
            ),
            patch(
                "app.agent.model_catalog.fetch_ai_models",
                new_callable=AsyncMock,
                return_value=models,
            ),
            patch(
                "app.modules.telegram_model_preferences.get_telegram_model_preference",
                return_value="",
            ),
            patch(
                "app.modules.telegram_model_preferences.create_model_callback",
                return_value="abcdefgh",
            ),
        ):
            adapter.handle_agent_model_callback(bot, call, TELEBOT)

        self.assertEqual(len(bot.edits), 1)
        text, chat_id, message_id, kwargs = bot.edits[0]
        self.assertEqual((chat_id, message_id), (source.chat.id, source.message_id))
        self.assertIn("可选模型（2/2）", text)
        self.assertEqual(
            [button.text for button in kwargs["reply_markup"].buttons[:2]],
            ["model-8", "model-9"],
        )
        self.assertEqual(bot.answers[-1][0], call.id)

    def test_stop_summary_explicitly_reports_unconfirmed_stop_states(self):
        for status in ("superseded", "stop_unconfirmed"):
            with self.subTest(status=status):
                summary = adapter._stop_agent_summary({"status": status})
                self.assertRegex(summary, r"(?:无法|不能)确认")
                self.assertIn("停止", summary)
                self.assertNotIn("停止状态已返回", summary)

        unknown_summary = adapter._stop_agent_summary({"status": "future_status"})
        self.assertIn("无法确认任务已停止", unknown_summary)
        self.assertNotIn("停止状态已返回", unknown_summary)

    def test_private_topic_naming_cannot_replace_a_delivered_answer(self):
        message = Message("检查媒体库", chat_id=7)
        message.chat.type = "private"
        message.message_thread_id = 41
        self.config_values["TG_CHAT_ID"] = "7"
        order = []
        def query(*args, **kwargs):
            order.append("answer-delivered")
            return types.SimpleNamespace(status="success")
        async def name(*args, **kwargs):
            order.append("topic-title")
            raise RuntimeError("title provider unavailable")
        access = self._patch_access()
        bot = FakeBot()
        with (
            access[0], access[1], access[2],
            patch.object(adapter, "_execute_query", side_effect=query),
            patch.object(adapter, "_session_for_source", return_value=("owner", "session", 41)),
            patch("app.modules.telegram_topic_routing.auto_name_private_topic", side_effect=name),
        ):
            self.assertTrue(adapter.handle_agent_message(bot, TELEBOT, message))
        self.assertEqual(order, ["answer-delivered", "topic-title"])
        self.assertEqual(bot.replies, [])

    def test_model_menu_has_two_columns_eight_models_and_cancellation(self):
        import telebot
        settings = types.SimpleNamespace(api_url="https://provider.example/v1", api_key="key", protocol="auto", model="model-2")
        bot = FakeBot()
        with (
            patch("app.agent.kernel.provider_model.ProviderSettings.from_config", return_value=settings),
            patch("app.agent.model_catalog.fetch_ai_models", new=AsyncMock(return_value=[f"model-{i}" for i in range(26)])),
            patch("app.modules.telegram_model_preferences.get_telegram_model_preference", return_value=""),
            patch("app.modules.telegram_model_preferences.create_model_callback", return_value="abcdefgh"),
        ):
            adapter._telegram_model_page(bot, telebot, Message("/model"), owner="o", session_id="s", message_thread_id=41)
        text, kwargs = bot.replies[-1]
        rows = kwargs["reply_markup"].to_dict()["inline_keyboard"]
        self.assertEqual([len(row) for row in rows[:4]], [2, 2, 2, 2])
        self.assertEqual(rows[1][0]["text"], "✓ model-2")
        self.assertEqual([button["text"] for button in rows[4]], ["1/4", "下一页 ▶"])
        self.assertEqual(rows[-1][0]["text"], "✕ 取消")
        self.assertIn("共 26 项", text)

    def test_model_menu_empty_and_final_page_remain_navigable(self):
        import telebot
        for models, page in (([], 0), ([f"model-{i}" for i in range(26)], 3)):
            with self.subTest(count=len(models)):
                bot = FakeBot()
                settings = types.SimpleNamespace(api_url="https://provider.example/v1", api_key="key", protocol="auto", model="default")
                with (
                    patch("app.agent.kernel.provider_model.ProviderSettings.from_config", return_value=settings),
                    patch("app.agent.model_catalog.fetch_ai_models", new=AsyncMock(return_value=models)),
                    patch("app.modules.telegram_model_preferences.get_telegram_model_preference", return_value=""),
                    patch("app.modules.telegram_model_preferences.create_model_callback", return_value="abcdefgh"),
                ):
                    adapter._telegram_model_page(bot, telebot, Message("/model"), owner="o", session_id="s", message_thread_id=41, page=page, edit=True)
                rows = bot.edits[-1][3]["reply_markup"].to_dict()["inline_keyboard"]
                if not models:
                    self.assertIn("没有返回可选模型", bot.edits[-1][0])
                    self.assertEqual(rows[0][0]["text"], "✕ 取消")
                else:
                    self.assertEqual([b["text"] for b in rows[0]], ["model-24", "model-25"])
                    self.assertEqual([b["text"] for b in rows[-1]], ["◀ 返回首页", "✕ 取消"])
                    self.assertEqual([b["text"] for b in rows[-2]], ["◀ 上一页", "4/4"])

    def test_empty_keyboard_is_explicitly_serialized_by_telegram_sdk(self):
        import json

        import telebot
        with patch("telebot.apihelper._make_request", return_value=True) as send:
            telebot.TeleBot("12345:test").edit_message_text("已取消", chat_id=42, message_id=1, reply_markup=telebot.types.InlineKeyboardMarkup())
        self.assertEqual(json.loads(send.call_args.kwargs["params"]["reply_markup"]), {"inline_keyboard": []})

    def test_model_selection_and_cancel_explicitly_remove_the_keyboard(self):
        from app.modules.telegram_model_preferences import create_model_callback

        import telebot
        for action in ("select", "cancel"):
            with self.subTest(action=action):
                bot = FakeBot()
                source = Message("/model")
                owner, session, thread = adapter._session_for_source(source.chat.id, source.from_user.id, source)
                access = self._patch_access()
                with (
                    access[0], access[1], access[2],
                    patch("app.modules.telegram_model_preferences.set_telegram_model_preference") as save,
                ):
                    token = create_model_callback(
                        owner, session, thread, action=action, model_id="model-2", menu_id=f"menu-{action}",
                    )
                    call = Call(f"tgm:{token}", source)
                    adapter.handle_agent_model_callback(bot, call, telebot)
                self.assertEqual(bot.edits[-1][3]["reply_markup"].to_dict(), {"inline_keyboard": []})
                if action == "select":
                    save.assert_called_once()
                    self.assertEqual(save.call_args.args, (owner, session, "model-2"))
                    self.assertIsNotNone(save.call_args.kwargs["conn"])
                    self.assertIn("已更新", bot.edits[-1][0])
                else:
                    save.assert_not_called()
                    self.assertIn("未改变", bot.edits[-1][0])

    def test_model_menu_failure_does_not_claim_success(self):
        from app.modules.telegram_model_preferences import create_model_callback

        import telebot
        for failed_stage in ("save", "edit"):
            with self.subTest(stage=failed_stage):
                bot = FakeBot()
                source = Message("/model")
                owner, session, thread = adapter._session_for_source(source.chat.id, source.from_user.id, source)
                access = self._patch_access()
                with (
                    access[0], access[1], access[2],
                    patch("app.modules.telegram_model_preferences.set_telegram_model_preference", side_effect=RuntimeError("write failed") if failed_stage == "save" else None),
                    patch.object(bot, "edit_message_text", side_effect=RuntimeError("transport failed")) as edit,
                ):
                    token = create_model_callback(
                        owner, session, thread, action="select", model_id="model-2", menu_id=f"failure-{failed_stage}",
                    )
                    call = Call(f"tgm:{token}", source)
                    adapter.handle_agent_model_callback(bot, call, telebot)
                self.assertTrue(bot.answers[-1][2]["show_alert"])
                if failed_stage == "save":
                    edit.assert_not_called()
                    self.assertIn("切换失败", bot.answers[-1][1])
                else:
                    self.assertIn("模型已保存", bot.answers[-1][1])
                    self.assertIn("按钮消息更新失败", bot.answers[-1][1])

    def test_model_menu_stops_accepting_actions_after_scope_change_or_cancellation(self):
        import telebot
        from app.modules.telegram_model_preferences import create_model_callback
        from app.modules.telegram_topic_routing import set_topic_mode

        source = Message("/model", user_id=7)
        source.message_thread_id = 41
        bot = FakeBot()
        owner = adapter.telegram_agent_owner(source.chat.id, source.from_user.id)
        set_topic_mode(owner, False)
        self.addCleanup(set_topic_mode, owner, False)
        access = self._patch_access()
        with access[0], access[1], access[2], patch(
            "app.modules.telegram_model_preferences.set_telegram_model_preference",
        ) as save:
            _, shared, thread = adapter._session_for_source(source.chat.id, source.from_user.id, source)
            old = create_model_callback(owner, shared, thread, action="select", model_id="model-1", menu_id="old-menu")
            set_topic_mode(owner, True)
            adapter.handle_agent_model_callback(bot, Call(f"tgm:{old}", source), telebot)
            self.assertIn("过期", bot.answers[-1][1])
            self.assertFalse(bot.edits)

            _, scoped, _ = adapter._session_for_source(source.chat.id, source.from_user.id, source)
            cancel = create_model_callback(owner, scoped, thread, action="cancel", menu_id="new-menu")
            page = create_model_callback(owner, scoped, thread, action="page", page=1, menu_id="new-menu")
            adapter.handle_agent_model_callback(bot, Call(f"tgm:{cancel}", source), telebot)
            self.assertIn("未改变", bot.edits[-1][0])
            original = list(bot.edits)
            adapter.handle_agent_model_callback(bot, Call(f"tgm:{page}", source), telebot)
            self.assertEqual(bot.edits, original)
            self.assertIn("过期", bot.answers[-1][1])
            save.assert_not_called()

    def test_model_page_uses_fixed_12_second_list_timeout(self):
        message = Message("/model", user_id=7, message_id=44)
        message.message_thread_id = 41
        settings = types.SimpleNamespace(
            api_url="https://provider.example/v1",
            api_key="provider-key",
            protocol="auto",
            model="default-model",
            timeout_seconds=2,
        )
        with (
            patch(
                "app.agent.kernel.provider_model.ProviderSettings.from_config",
                return_value=settings,
            ),
            patch(
                "app.agent.model_catalog.fetch_ai_models",
                new_callable=AsyncMock,
                return_value=["selected-model"],
            ) as fetch_models,
            patch(
                "app.modules.telegram_model_preferences.get_telegram_model_preference",
                return_value="",
            ),
            patch(
                "app.modules.telegram_model_preferences.create_model_callback",
                return_value="abcdefgh",
            ),
        ):
            adapter._telegram_model_page(
                FakeBot(),
                TELEBOT,
                message,
                owner="tg-owner",
                session_id="tg-session",
                message_thread_id=41,
            )

        fetch_models.assert_awaited_once_with(
            base_url=settings.api_url,
            api_key=settings.api_key,
            protocol="auto",
            timeout_seconds=12,
        )

    def test_stale_confirmation_failure_can_finish_with_new_approval(self):
        failed_result = {
            "ok": False,
            "status": "confirmation_stale",
            "summary": "原确认快照已失效",
        }
        next_plan = ApprovalView(
            plan_id="fresh_plan_1234567890abcdef",
            tool_name="cloud.move",
            effect="WRITE",
            preview={"summary": "重新预检后的移动计划"},
            result={},
            expires_at="",
        )
        factory = EventFactory(
            session_id="tg_session",
            turn_id="stale-refresh",
            request_id="tgcb_callback-1",
        )
        events = (
            factory.create(
                AgentEventType.EFFECT_FAILED,
                {
                    "code": "confirmation_stale",
                    "message": "原确认快照已失效",
                    "result": failed_result,
                },
            ),
            factory.create(
                AgentEventType.EFFECT_APPROVAL_REQUIRED,
                {"plan": {"plan_id": next_plan.plan_id}},
            ),
            factory.create(
                AgentEventType.TURN_COMPLETED,
                {"status": "approval_required"},
            ),
        )
        transport = FakeTelegramTransport(
            None,
            confirm_events=events,
            confirm_view=TurnView(
                session_id="tg_session",
                turn_id="stale-refresh",
                request_id="tgcb_callback-1",
                status="approval_required",
                approval=next_plan,
                effect_result=failed_result,
                error_code="confirmation_stale",
                error_message="原确认快照已失效",
            ),
        )
        runtime = types.SimpleNamespace(telegram=transport, store=FakeStore())
        bot = FakeBot()
        call = Call(
            "agk:c:plan_1234567890abcdef",
            Message("preview", user_id=0, message_id=33),
        )
        patches = self._patch_access()
        with (
            patches[0],
            patches[1],
            patches[2],
            patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime),
            patch.object(adapter, "_settle_candidate_draft") as settle,
        ):
            adapter.handle_agent_callback(bot, call, TELEBOT)

        self.assertEqual(len(transport.confirmations), 1)
        self.assertEqual(
            [event.type for event in events],
            [
                AgentEventType.EFFECT_FAILED,
                AgentEventType.EFFECT_APPROVAL_REQUIRED,
                AgentEventType.TURN_COMPLETED,
            ],
        )
        final_text, _chat_id, _message_id, final_kwargs = bot.edits[-1]
        self.assertIn("没有自动执行", final_text)
        self.assertIn("重新预检后的移动计划", final_text)
        self.assertTrue(
            any(
                button.callback_data == f"agk:c:{next_plan.plan_id}"
                for button in final_kwargs["reply_markup"].buttons
            )
        )
        settle.assert_called_once()
        self.assertEqual(settle.call_args.kwargs["next_plan_id"], next_plan.plan_id)

    def test_confirm_continues_progress_and_returns_next_approval(self):
        next_plan = ApprovalView(plan_id="next_plan_1234567890abcdef", tool_name="cloud.move", effect="WRITE",
            preview={"summary": "下一步移动目录"}, result={}, expires_at="")
        factory = EventFactory(session_id="tg_session", turn_id="confirm-flow", request_id="request")
        transport = FakeTelegramTransport(None, confirm_view=TurnView(
            session_id="tg_session", turn_id="confirm-flow", request_id="request", status="approval_required",
            approval=next_plan, effect_result={"ok": True, "summary": "改名已完成"}), confirm_events=(
                factory.create(AgentEventType.TOOL_STARTED, {"kind": "confirmed_effect", "tool": "cloud.change"}),
                factory.create(AgentEventType.TOOL_PROGRESS, {"phase": "background_job", "tool": "cloud.change", "summary": "正在改名 3/10"}),
                factory.create(AgentEventType.MODEL_STARTED, {"round": 1}),
                factory.create(AgentEventType.MODEL_DELTA, {"round": 1, "delta": "改名完成，继续准备移动。"}),
            ))
        bot, observed = FakeBot(), []
        progress_class = adapter._ExistingMessageProgress
        def progress(*args):
            instance = progress_class(*args)
            observed.append(instance)
            return instance
        access = self._patch_access()
        with access[0], access[1], access[2], patch.object(adapter, "get_agent_kernel_runtime", return_value=types.SimpleNamespace(telegram=transport, store=FakeStore())),              patch.object(adapter, "_ExistingMessageProgress", side_effect=progress), patch.object(adapter, "_settle_candidate_draft") as settle:
            adapter.handle_agent_callback(bot, Call("agk:c:plan_1234567890abcdef", Message("preview", user_id=0, message_id=33)), TELEBOT)
        settle.assert_called_once()
        self.assertEqual(settle.call_args.kwargs["next_plan_id"], next_plan.plan_id)
        self.assertIn("改名已完成", bot.edits[-1][0])
        self.assertIn("下一步移动目录", bot.edits[-1][0])
        self.assertTrue(any(b.callback_data == "agk:c:" + next_plan.plan_id for b in bot.edits[-1][3]["reply_markup"].buttons))
        self.assertTrue(observed[0].finished_event.is_set(), "终态必须关闭原typing/progress心跳")
        self.assertTrue(bot.actions, "确认后应沿用typing反馈")

    def test_old_callback_is_explicitly_retired(self):
        bot = FakeBot()
        call = Call("invalid:callback", Message(user_id=0))
        patches = self._patch_access()
        with patches[0], patches[1], patches[2]:
            adapter.handle_agent_callback(bot, call, TELEBOT)
        self.assertIn("旧操作已失效", bot.answers[-1][1])



class TelegramAgentExecutorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("app.bot.agent_delivery.publish_foreground_turn", side_effect=terminal))
        model_preference = patch(
            "app.modules.telegram_model_preferences.get_telegram_model_preference",
            return_value="",
        )
        model_preference.start()
        self.addCleanup(model_preference.stop)

    def test_cancelled_job_does_not_kill_the_only_worker(self):
        import asyncio
        import threading

        for failure in (RuntimeError("ordinary failure"), asyncio.CancelledError("cancelled query")):
            with self.subTest(failure=type(failure).__name__):
                executor = adapter.TelegramAgentExecutor(max_queries=1, max_controls=0)
                release, completed = threading.Event(), threading.Event()
                next_job = None
                executor.start()
                finish = executor._finished
                def observe_finish(future):
                    try:
                        finish(future)
                    finally:
                        completed.set()
                def fail():
                    release.wait(2)
                    raise failure
                try:
                    with patch.object(executor, "_finished", side_effect=observe_finish):
                        failed = executor.submit(fail)
                        release.set()
                        with self.assertRaises(type(failure)) as caught:
                            assert failed is not None
                            failed.result(1)
                        self.assertIs(caught.exception, failure)
                        self.assertTrue(completed.wait(1))
                        next_job = executor.submit(lambda: "worker still available")
                        assert next_job is not None
                        self.assertEqual(next_job.result(1), "worker still available")
                finally:
                    release.set()
                    if next_job is not None:
                        next_job.cancel()
                    self.assertTrue(executor.stop(timeout=2))

    def test_already_terminal_future_never_leaks_through_submit(self):
        import asyncio
        from concurrent.futures import Future

        executor = adapter.TelegramAgentExecutor(max_queries=1, max_controls=0)
        executor.start()
        try:
            for outcome in ("success", "failure", "cancelled"):
                with self.subTest(outcome=outcome):
                    future = Future()
                    if outcome == "success":
                        future.set_result("done")
                    elif outcome == "failure":
                        future.set_exception(asyncio.CancelledError("cancelled query"))
                    else:
                        future.cancel()
                    with patch.object(executor._pool, "submit", return_value=future):
                        self.assertIs(executor.submit(lambda: None), future)
                    submit_result = executor.submit(lambda: "lease released")
                    assert submit_result is not None
                    self.assertEqual(submit_result.result(1), "lease released")
        finally:
            self.assertTrue(executor.stop(timeout=2))

    def test_queries_are_bounded_and_do_not_occupy_control_capacity(self):
        import threading
        from concurrent.futures import wait

        executor = adapter.TelegramAgentExecutor(max_queries=2, max_controls=1)
        release = threading.Event()
        started = [threading.Event(), threading.Event()]
        executor.start()
        try:
            def query(index):
                started[index].set()
                release.wait(3)
                return index
            jobs = [executor.submit(query, index) for index in range(2)]
            self.assertTrue(all(event.wait(1) for event in started))
            self.assertIsNone(executor.submit(lambda: None))
            control = executor.submit(lambda: "control responded", control=True)
            assert control is not None
            self.assertEqual(control.result(1), "control responded")
            self.assertFalse(executor.stop(timeout=0.01))
            self.assertFalse(executor.start())
            self.assertIsNone(executor.submit(lambda: None, control=True))
            release.set()
            for job in jobs:
                assert job is not None
            wait([job for job in jobs if job is not None], timeout=2)
            self.assertTrue(executor.stop(timeout=1))
            self.assertTrue(executor.start())
            submit_result_2 = executor.submit(lambda: "new generation")
            assert submit_result_2 is not None
            self.assertEqual(submit_result_2.result(1), "new generation")
        finally:
            release.set()
            self.assertTrue(executor.stop(timeout=3))

    def test_stop_cancels_real_kernel_queries_but_drains_protected_work(self):
        import asyncio
        import threading

        from app.agent.transports import QueryEnvelope, TelegramKernelTransport
        from tests.test_agent_kernel_transports import make_session

        executor = adapter.TelegramAgentExecutor(max_queries=2, max_controls=1)
        executor.start()
        entered = threading.Event()
        exited = threading.Event()
        release_effect = threading.Event()

        class SlowModel:
            async def stream(self, request, *, cancellation):
                entered.set()
                try:
                    await cancellation.wait()
                    cancellation.raise_if_cancelled()
                    yield  # never reached; this is an async generator
                finally:
                    exited.set()

        session = make_session()
        session.model = cast(ModelAdapter, SlowModel())
        transport = TelegramKernelTransport(session)
        try:
            def query():
                return asyncio.run(transport.query(
                    QueryEnvelope(owner="owner", session_id="session", message="slow"),
                    cancellation=adapter.AGENT_CANCELLATION.get(),
                ))
            job = executor.submit(query)
            self.assertTrue(entered.wait(1))
            effect = executor.submit(lambda: release_effect.wait(3), control=True)
            self.assertFalse(executor.stop(timeout=0.1))
            assert job is not None
            self.assertEqual(job.result(1).status, "cancelled")
            self.assertTrue(exited.is_set())
            assert effect is not None
            self.assertFalse(effect.done())
            self.assertFalse(executor.start())
            release_effect.set()
            self.assertTrue(executor.stop(timeout=1))
        finally:
            release_effect.set()
            executor.stop(timeout=3)

    @contextmanager
    def _registered_executor(self, *, max_queries=2, max_controls=2):
        import threading

        from app.bot import handlers

        bot = RegisteredFakeBot()
        executor = adapter.TelegramAgentExecutor(
            max_queries=max_queries, max_controls=max_controls,
        )
        submissions, finished = [], {}
        submit, finish = executor.submit, executor._finished

        def record_submit(function, *args, **kwargs):
            future = submit(function, *args, **kwargs)
            submissions.append((future, kwargs))
            return future

        def record_finished(future):
            try:
                finish(future)
            finally:
                finished.setdefault(future, threading.Event()).set()

        values = {"TG_CHAT_ID": "-100", "TG_AGENT_ALLOWED_USER_IDS": "7"}
        with patch.object(adapter, "AGENT_EXECUTOR", executor), patch.object(
            handlers, "get", side_effect=lambda key, default="": values.get(key, default)
        ), patch.object(executor, "submit", side_effect=record_submit), patch.object(
            executor, "_finished", side_effect=record_finished
        ):
            handlers._register_commands(bot, fake_telebot_types())
            try:
                yield bot, executor, submissions, finished
            finally:
                self.assertTrue(executor.stop(timeout=3), "测试必须释放全部受控任务")

    @staticmethod
    def _registered_callback(bot, call):
        return next(
            handler for filters, handler in bot.callback_handlers
            if filters.get("func") and filters["func"](call)
        )

    def _wait_for_job_release(self, future, finished):
        import threading

        self.assertTrue(
            finished.setdefault(future, threading.Event()).wait(3),
            "Future.result() 可能先于 _finished；必须等真实 job/key 清理完毕",
        )

    def test_registered_callback_message_key_covers_all_agent_callback_routes(self):
        import threading

        for data, handler_name, control in (
            ("agk:c:plan_1234567890abcdef", "handle_agent_callback", True),
            ("agp:status", "handle_agent_patrol_callback", False),
            ("tgm:abcdefgh", "handle_agent_model_callback", True),
        ):
            with self.subTest(data=data):
                entered, release = threading.Event(), threading.Event()

                def callback(*args):
                    entered.set()
                    self.assertTrue(release.wait(3))

                with patch.object(adapter, handler_name, side_effect=callback) as execution, \
                        self._registered_executor() as (bot, executor, submissions, finished):
                    try:
                        call = Call(data, Message(user_id=0, message_id=33))
                        self._registered_callback(bot, call)(call)
                        self.assertTrue(entered.wait(2))
                        job, kwargs = submissions[0]
                        self.assertEqual(kwargs.get("message_key"), ("-100", 33))
                        self.assertEqual(kwargs["control"], control)
                        self.assertEqual(execution.call_count, 1)
                        release.set()
                        job.result(2)
                        self._wait_for_job_release(job, finished)
                    finally:
                        release.set()

    def test_registered_callback_duplicate_keeps_real_kernel_next_approval(self):
        import threading

        from app.agent.confirmation import ConfirmationStore
        from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
        from app.agent.kernel.effects import ConfirmationEffectPlanStore
        from app.agent.kernel.tool_calls import PreparedEffect
        from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
        from app.agent.kernel.persistence import SQLiteKernelStore
        from app.agent.kernel.pipeline import ToolPipeline
        from app.agent.kernel.session import AgentSession
        from app.agent.transports import QueryEnvelope, TelegramKernelTransport
        from tests.support import isolated_test_database
        from tests.test_agent_kernel_core import ScriptedModel

        entered, release = threading.Event(), threading.Event()
        executions = []

        def execute(*args):
            executions.append("old-plan")
            return {"ok": True, "summary": "旧计划已完成"}

        def tool(name, summary):
            return KernelToolSpec(
                name=name, domain="download", description=summary, examples=(summary,),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                effect=ToolEffect.WRITE,
                prepare=lambda *_: PreparedEffect(
                    preview={"summary": summary}, snapshot_fingerprint=name,
                ),
                execute_confirmed=execute,
            )

        def model_round(name, call_id):
            return [
                ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(call_id, name, {})),
                ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls"),
            ]

        class BlockingTransport(FakeTelegramTransport):
            async def confirm(self, envelope, *, observe=None):
                self.confirmations.append(envelope)
                entered.set()
                # 不等 B 的预检：新协议必须在注册入口拒绝 B。
                if not await asyncio.to_thread(release.wait, 3):
                    raise AssertionError("测试未放行 A")
                return await transport.confirm(envelope, observe=observe)

        with isolated_test_database("registered-callback.db"):
            store = SQLiteKernelStore(secret_provider=lambda: "registered-callback-test-secret")
            catalog = ToolCatalog([
                tool("download.pause", "旧计划：暂停下载"),
                tool("download.resume", "新计划：恢复下载"),
            ])
            model = ScriptedModel([
                model_round("download.pause", "old-write"),
                model_round("download.resume", "next-write"),
            ])
            session = AgentSession(
                model=model, catalog=catalog,
                pipeline=ToolPipeline(
                    catalog=catalog, state_store=store,
                    effect_store=ConfirmationEffectPlanStore(ConfirmationStore()),
                ),
                state_store=store,
            )
            transport = TelegramKernelTransport(session)
            gated_transport = BlockingTransport(None)
            owner = adapter.telegram_agent_owner(-100, 7)
            session_id = adapter.telegram_agent_session_id(-100, 7)
            preview = asyncio.run(transport.query(QueryEnvelope(
                owner=owner, session_id=session_id, message="先暂停下载，再预览恢复下载",
            )))
            assert (preview.approval) is not None
            source = Message("旧确认卡", user_id=0, message_id=33)
            call_a = Call(f"agk:c:{preview.approval.plan_id}", source)
            call_b = Call(call_a.data, source)
            call_a.id, call_b.id = "callback-A", "callback-B"
            runtime = types.SimpleNamespace(telegram=gated_transport, store=store)

            with patch.object(adapter, "telegram_agent_access", return_value="allowed"), \
                    patch.object(adapter.agent_rate_limiter, "allow", return_value=True), \
                    patch.object(adapter, "get_agent_kernel_runtime", return_value=runtime), \
                    patch.object(adapter, "_settle_candidate_draft"), \
                    patch.object(adapter, "handle_agent_callback", wraps=adapter.handle_agent_callback) as execution, \
                    self._registered_executor(max_queries=0, max_controls=2) as (bot, executor, submissions, finished):
                try:
                    callback = self._registered_callback(bot, call_a)
                    with patch.object(adapter, "get_agent_kernel_runtime", side_effect=RuntimeError("fixture reload")):
                        callback(Call(call_a.data, source))
                        first_job, _ = submissions.pop()
                        first_job.result(2)
                        self._wait_for_job_release(first_job, finished)
                    self.assertIn("稍后重试", bot.answers[-1][1])
                    self.assertEqual(bot.edits, [])
                    self.assertEqual(executions, [])
                    cold = SQLiteKernelStore(secret_provider=lambda: "registered-callback-test-secret")
                    saved = asyncio.run(cold.load(owner=owner, session_id=session_id))
                    self.assertEqual(saved.pending_effect_plan_id, preview.approval.plan_id)
                    callback(call_a)
                    job_a = submissions[0][0]
                    self.assertTrue(entered.wait(2))
                    initial_edits = list(bot.edits)
                    self.assertTrue(any("正在核对确认计划" in text for _, text, _ in bot.sent))
                    self.assertEqual(initial_edits, [])
                    callback(call_b)
                    self.assertIsNone(submissions[1][0], "同物理卡片必须在 executor 入口拒绝")
                    self.assertEqual(execution.call_count, 2, "B 不得进入 handle_agent_callback")
                    self.assertEqual(len(gated_transport.confirmations), 1)
                    self.assertEqual(bot.edits, initial_edits, "被拒 B 只能 ACK，不能修改原卡")
                    self.assertEqual(bot.answers[-1][0], call_b.id)
                    self.assertTrue(bot.answers[-1][2]["show_alert"])
                    self.assertIn("正忙", bot.answers[-1][1])

                    release.set()
                    job_a.result(3)
                    self._wait_for_job_release(job_a, finished)
                    state = asyncio.run(store.load(owner=owner, session_id=session_id))
                    new_plan = state.pending_effect_plan_id
                    self.assertTrue(new_plan)
                    self.assertNotEqual(new_plan, preview.approval.plan_id)
                    self.assertEqual(executions, ["old-plan"])
                    self.assertEqual(len(model.requests), 2)
                    final_card = bot.edits[-1]
                    self.assertEqual(final_card[1:3], (-100, 33))
                    self.assertIn("旧计划已完成", final_card[0])
                    self.assertIn("新计划：恢复下载", final_card[0])
                    self.assertEqual(
                        [(button.text, button.callback_data) for button in final_card[3]["reply_markup"].buttons],
                        [("确认执行", f"agk:c:{new_plan}"), ("取消", f"agk:x:{new_plan}"),
                         ("只解释影响", f"agk:e:{new_plan}"), ("查看完整计划", f"agk:d:{new_plan}:0"),
                         ("重发确认卡", f"agk:r:{new_plan}")],
                    )
                    self.assertEqual(len(bot.sent), 1)
                    self.assertEqual(len(bot.deleted), 1)
                    self.assertEqual(bot.replies, [])

                    # 完成后同物理卡片可再入；陈旧 plan 由既有 adapter 预检拒绝。
                    call_b.id = "callback-after-completion"
                    edits_before_retry = list(bot.edits)
                    callback(call_b)
                    retry_job = submissions[2][0]
                    assert (retry_job) is not None
                    retry_job.result(2)
                    self._wait_for_job_release(retry_job, finished)
                    self.assertEqual(execution.call_count, 3)
                    self.assertEqual(len(gated_transport.confirmations), 1)
                    self.assertEqual(bot.edits, edits_before_retry)
                    self.assertIn("已处理或被替代", bot.answers[-1][1])
                finally:
                    release.set()

    def test_registered_callback_distinct_messages_run_in_parallel(self):
        import threading

        entered = [threading.Event(), threading.Event()]
        release = threading.Event()

        def callback(bot, call, telebot):
            entered[call.message.message_id - 33].set()
            self.assertTrue(release.wait(3))

        with patch.object(adapter, "handle_agent_callback", side_effect=callback) as execution, \
                self._registered_executor(max_queries=0, max_controls=2) as (bot, executor, submissions, finished):
            try:
                for index in range(2):
                    call = Call("agk:c:plan_1234567890abcdef", Message(user_id=0, message_id=33 + index))
                    call.id = f"callback-{index}"
                    self._registered_callback(bot, call)(call)
                self.assertTrue(all(event.wait(2) for event in entered), "不同卡片不能被串行化")
                self.assertTrue(all(job is not None for job, _ in submissions))
                self.assertEqual(execution.call_count, 2)
                self.assertEqual(bot.answers, [])
                self.assertEqual(bot.edits, [])
                release.set()
                for job, _ in submissions:
                    job.result(2)
                    self._wait_for_job_release(job, finished)
            finally:
                release.set()

    def test_registered_callback_releases_message_key_on_completion_and_exception(self):
        import threading

        for failure in (None, RuntimeError("callback failed"), asyncio.CancelledError("callback cancelled")):
            with self.subTest(outcome=type(failure).__name__):
                entered, release = threading.Event(), threading.Event()

                def callback(bot, call, telebot):
                    if call.id == "first":
                        entered.set()
                        self.assertTrue(release.wait(3))
                        if failure is not None:
                            raise failure
                    return call.id

                with patch.object(adapter, "handle_agent_callback", side_effect=callback) as execution, \
                        self._registered_executor(max_queries=0, max_controls=2) as (bot, executor, submissions, finished):
                    try:
                        call = Call("agk:c:plan_1234567890abcdef", Message(user_id=0, message_id=33))
                        call.id = "first"
                        registered = self._registered_callback(bot, call)
                        registered(call)
                        first_job = submissions[0][0]
                        self.assertTrue(entered.wait(2))
                        duplicate = Call(call.data, call.message)
                        duplicate.id = "duplicate"
                        registered(duplicate)
                        self.assertIsNone(submissions[1][0])
                        self.assertEqual(execution.call_count, 1)
                        self.assertEqual(bot.answers[-1][0], duplicate.id)
                        release.set()
                        if failure is None:
                            self.assertEqual(first_job.result(2), "first")
                        else:
                            with self.assertRaises(type(failure)):
                                first_job.result(2)
                        self._wait_for_job_release(first_job, finished)
                        retry = Call(call.data, call.message)
                        retry.id = "retry"
                        registered(retry)
                        retry_job = submissions[2][0]
                        assert (retry_job) is not None, "完成或异常后必须释放同一 message key"
                        self.assertEqual(retry_job.result(2), "retry")
                        self._wait_for_job_release(retry_job, finished)
                        self.assertEqual(execution.call_count, 2)
                    finally:
                        release.set()

    def test_registered_stop_retains_control_capacity_and_messages_have_no_key(self):
        import threading

        callback_entered, query_entered, stopped = (threading.Event() for _ in range(3))
        release = threading.Event()

        def callback(*args):
            callback_entered.set()
            self.assertTrue(release.wait(3))

        def query(*args):
            query_entered.set()
            self.assertTrue(release.wait(3))

        with patch.object(adapter, "handle_agent_callback", side_effect=callback) as execution, \
                patch.object(adapter, "handle_agent_message", side_effect=query), \
                patch.object(adapter, "handle_agent_stop", side_effect=lambda *args: stopped.set()), \
                self._registered_executor(max_queries=1, max_controls=2) as (bot, executor, submissions, finished):
            try:
                source = Message("检查媒体库", user_id=0, message_id=33)
                call = Call("agk:c:plan_1234567890abcdef", source)
                call.id = "callback-A"
                registered = self._registered_callback(bot, call)
                registered(call)
                self.assertTrue(callback_entered.wait(2))
                duplicate = Call(call.data, source)
                duplicate.id = "callback-B"
                registered(duplicate)
                self.assertIsNone(submissions[1][0])
                self.assertEqual(execution.call_count, 1)
                self.assertEqual(bot.answers[-1][0], duplicate.id)

                # 即使物理坐标相同，普通 message /stop 也没有 callback key。
                message = Message("检查媒体库", message_id=33)
                receive = next(
                    handler for filters, handler in bot.message_handlers
                    if filters.get("func") and filters.get("content_types") == ["text"]
                    and filters["func"](message)
                )
                receive(message)
                self.assertTrue(query_entered.wait(2))
                query_job, query_kwargs = submissions[2]
                self.assertIsNone(query_kwargs.get("message_key"))
                self.assertFalse(query_kwargs["control"])
                assert (query_job) is not None

                stop = next(
                    handler for filters, handler in bot.message_handlers
                    if "stop" in filters.get("commands", ())
                )
                stop(Message("/stop", message_id=33))
                stop_job, stop_kwargs = submissions[3]
                self.assertIsNone(stop_kwargs.get("message_key"))
                self.assertTrue(stop_kwargs["control"])
                assert (stop_job) is not None, "拒绝重复 callback 不得耗尽 control 容量"
                self.assertTrue(stopped.wait(2), "/stop 必须在 A 与普通查询阻塞时仍可执行")
                stop_job.result(2)
                self._wait_for_job_release(stop_job, finished)
                release.set()
                for job, _ in submissions:
                    if job is not None:
                        job.result(2)
                        self._wait_for_job_release(job, finished)
            finally:
                release.set()

    def test_registered_handlers_return_while_queries_run_and_controls_still_dispatch(self):
        import threading

        from app.bot import handlers

        executor = adapter.TelegramAgentExecutor(max_queries=2, max_controls=1)
        bot = FakeTelegramBot()
        telebot = fake_telebot_types()
        release = threading.Event()
        entered = [threading.Event(), threading.Event()]
        returned = [threading.Event(), threading.Event()]
        controlled = threading.Event()
        messages = [Message(text=f"slow{index}", message_id=11 + index) for index in range(2)]
        callers = []
        def query(bot, telebot, message):
            entered[message.message_id - 11].set()
            release.wait(3)
        values = {"TG_CHAT_ID": "-100", "TG_AGENT_ALLOWED_USER_IDS": "7"}
        try:
            with patch.object(adapter, "AGENT_EXECUTOR", executor), patch.object(
                handlers, "get", side_effect=lambda key, default="": values.get(key, default)
            ), patch.object(adapter, "handle_agent_message", side_effect=query), patch.object(
                adapter, "handle_agent_callback", side_effect=lambda *args: controlled.set()
            ):
                handlers._register_commands(bot, telebot)
                handler = next(fn for filters, fn in bot.message_handlers if fn.__name__ == "wrapped" and filters.get("func") and filters["func"](messages[0]))
                def receive(index):
                    handler(messages[index])
                    returned[index].set()
                callers = [threading.Thread(target=receive, args=(index,)) for index in range(2)]
                for caller in callers:
                    caller.start()
                self.assertTrue(all(event.wait(1) for event in entered))
                self.assertTrue(all(event.wait(0.2) for event in returned), "TeleBot worker仍等待整个Agent回合")
                call = Call("agk:c:plan_1234567890abcdef", Message(user_id=777))
                callback = next(fn for filters, fn in bot.callback_handlers if filters["func"](call))
                callback(call)
                self.assertTrue(controlled.wait(1))
                release.set()
                self.assertTrue(executor.stop(timeout=2))
        finally:
            release.set()
            for caller in callers:
                caller.join(2)
            executor.stop(timeout=3)

    def test_confirmed_effect_survives_stop_timeout_settles_progress_and_blocks_restart(self):
        import asyncio
        import threading
        from types import SimpleNamespace

        from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
        from app.agent.kernel.tool_calls import PreparedEffect
        from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
        from app.agent.kernel.pipeline import ToolPipeline
        from app.agent.kernel.session import AgentSession
        from app.agent.kernel.state import InMemorySessionStateStore
        from app.agent.transports import QueryEnvelope, TelegramKernelTransport
        from app.bot import handlers
        from tests.test_agent_kernel_core import ScriptedModel

        entered, release, executed = threading.Event(), threading.Event(), threading.Event()

        def execute(arguments, snapshot, context):
            self.assertEqual(snapshot, "fixture")
            entered.set()
            self.assertTrue(release.wait(3))
            executed.set()
            return {"summary": "completed"}

        tool = KernelToolSpec(
            name="download.pause", domain="download", description="暂停下载", examples=("暂停下载",),
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            effect=ToolEffect.WRITE,
            prepare=lambda *_: PreparedEffect(preview={"summary": "preview"}, snapshot_fingerprint="fixture"),
            execute_confirmed=execute,
        )
        catalog = ToolCatalog([tool])
        state = InMemorySessionStateStore()
        model = ScriptedModel([[
            ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall("write", "download.pause", {})),
            ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls"),
        ]])
        model.rounds.append([ModelEvent(ModelEventType.TEXT_DELTA, text="completed"), ModelEvent(ModelEventType.FINISH, finish_reason="stop")])
        session = AgentSession(model=model, catalog=catalog,
            pipeline=ToolPipeline(catalog=catalog, state_store=state), state_store=state)
        transport = TelegramKernelTransport(session)
        owner = adapter.telegram_agent_owner(-100, 7)
        session_id = adapter.telegram_agent_session_id(-100, 7)
        preview = asyncio.run(transport.query(QueryEnvelope(
            owner=owner, session_id=session_id, message="暂停下载",
        )))
        bot = FakeBot()
        assert preview.approval is not None
        call = Call(
            f"agk:c:{preview.approval.plan_id}",
            Message("确认暂停下载", chat_id=-100, user_id=0, message_id=33),
        )
        runtime = SimpleNamespace(telegram=transport, store=state)
        progress_instances = []
        progress_class = adapter.TelegramProgress

        def make_progress(*args, **kwargs):
            progress = progress_class(*args, **kwargs)
            progress_instances.append(progress)
            return progress

        executor = adapter.TelegramAgentExecutor()
        executor.start()
        saved_bot_state = (
            handlers._bot, handlers._bot_thread, handlers._bot_thread_stop,
            handlers._progress_recovery_thread, handlers._progress_recovery_stop,
            handlers._registered_bot_id,
        )
        self.enterContext(patch.object(handlers, "_bot", bot))
        handlers._bot_thread = handlers._bot_thread_stop = None
        handlers._progress_recovery_thread = handlers._progress_recovery_stop = None
        try:
            with patch.object(adapter, "telegram_agent_access", return_value="allowed"), patch.object(
                adapter.agent_rate_limiter, "allow", return_value=True
            ), patch.object(adapter, "AGENT_EXECUTOR", executor
            ), patch.object(
                adapter, "get_agent_kernel_runtime", return_value=runtime
            ), patch.object(
                adapter, "TelegramProgress", side_effect=make_progress
            ), patch.object(
                adapter, "_settle_candidate_draft"
            ), patch.object(
                handlers, "_configuration_complete", return_value=True
            ), patch(
                "app.bot.progress._register_pending"
            ), patch(
                "app.bot.progress._update_pending", return_value=True
            ), patch(
                "app.bot.progress._remove_pending"
            ), patch(
                "app.modules.telegram_resource_search.shutdown_telegram_indexer_worker"
            ):
                job = executor.submit(
                    lambda: adapter.handle_agent_callback(bot, call, TELEBOT),
                    control=True,
                )
                self.assertTrue(entered.wait(1))
                self.assertFalse(handlers.stop_bot(timeout=0.02))
                self.assertFalse(executed.is_set())
                self.assertTrue(progress_instances)
                self.assertIn("勿重复提交", bot.edits[-1][0])
                self.assertNotIn("已中断", bot.edits[-1][0])
                self.assertFalse(progress_instances[0].finished_event.is_set())
                self.assertFalse(handlers.start_bot())
                release.set()
                assert job is not None
                job.result(2)
                self.assertTrue(executed.is_set())
                self.assertIn("completed", bot.edits[-1][0])
                self.assertTrue(progress_instances[0].finished_event.is_set())
                self.assertTrue(executor.stop(timeout=1))
        finally:
            release.set()
            executor.stop(timeout=3)
            (
                handlers._bot, handlers._bot_thread, handlers._bot_thread_stop,
                handlers._progress_recovery_thread, handlers._progress_recovery_stop,
                handlers._registered_bot_id,
            ) = saved_bot_state


class PatrolCallbackFeedbackTests(unittest.TestCase):
    def test_callback_explicitly_uses_latest_result_not_notification_snapshot(self):
        bot = FakeBot()
        with patch.object(adapter, 'telegram_agent_access', return_value='allowed'), \
                patch.object(adapter, '_execute_query') as execute:
            adapter.handle_agent_patrol_callback(bot, Call('agp:summary', Message()), TELEBOT)
        self.assertIn('最近', bot.answers[-1][1])
        self.assertIn('最近一次', execute.call_args.kwargs['text'])

    def test_failed_callback_reports_failure_to_same_topic_without_raw_exception(self):
        bot = FakeBot()
        message = Message()
        message.message_thread_id = 42
        with patch.object(adapter, 'telegram_agent_access', return_value='allowed'), \
                patch.object(adapter, '_execute_query', side_effect=RuntimeError('secret=PRIVATE')):
            adapter.handle_agent_patrol_callback(bot, Call('agp:resources', message), TELEBOT)
        self.assertEqual(len(bot.sent), 1)
        chat_id, text, kwargs = bot.sent[0]
        self.assertEqual(chat_id, '-100')
        self.assertEqual(kwargs['message_thread_id'], 42)
        self.assertIn('未能取得', text)
        self.assertNotIn('PRIVATE', text)
        self.assertNotIn('没有缺集', text)
