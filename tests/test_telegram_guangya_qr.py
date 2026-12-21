"""离线验证 Telegram 扫码、回执和授权边界。"""
from __future__ import annotations

import socket
import threading
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
import telebot

from app.bot import guangya_qr, handlers
from app.bot.agent_adapter import AGENT_EXECUTOR
from app.clients.guangya import (
    GuangYaDeviceCode,
    GuangYaDeviceGrant,
    GuangYaLoginRequired,
)
from app.modules import guangya_login, organize_tasks, telegram_write_confirmations
from app.modules.organize import OrganizeRules
from tests.support import FakeTelegramBot, isolated_test_database

_TOKEN = "600:fixture-bot-token"
_LOGIN_ID = "fixture-provider-login-id"
_QR = b"synthetic-private-qr-png"
_OWNER = "tg:100:100"


def _result(status: str, *, expires_in: int = 0, interval: int = 0) -> dict:
    return {"status": status, "expires_in": expires_in, "interval": interval}


def _buttons(markup) -> dict[str, str]:
    return {button["text"]: button["callback_data"] for row in markup.to_dict()["inline_keyboard"] for button in row}


class _Bot(FakeTelegramBot):
    def __init__(self):
        super().__init__()
        self.token = _TOKEN
        self.photos = []
        self.answers = []
        self.edits = []
        self.deletions = []
        self.replacements = []
        self.delete = Mock(return_value=True)
        self.photo_upload = Mock()

    def send_photo(self, chat_id, photo, **kwargs):
        data = photo.file.read()
        message_id = 90 + len(self.photos)
        self.photos.append((chat_id, message_id, data, kwargs))
        self.photo_upload()
        return SimpleNamespace(message_id=message_id)

    def answer_callback_query(self, callback_id, text, **kwargs):
        self.answers.append((callback_id, text, kwargs))

    def edit_message_text(self, text, chat_id, message_id, **kwargs):
        self.edits.append((chat_id, message_id, text, kwargs))

    def delete_message(self, chat_id, message_id, **_kwargs):
        self.deletions.append((chat_id, message_id))
        return self.delete()

    def edit_message_media(self, media, *, chat_id, message_id, reply_markup, **_kwargs):
        self.replacements.append((chat_id, message_id, media.media.file.read(), reply_markup))
        return True


@pytest.fixture
def telegram(monkeypatch):
    def outbound(*_args, **_kwargs):
        pytest.fail("扫码回归禁止出站连接")

    monkeypatch.setattr(socket.socket, "connect", outbound)
    monkeypatch.setattr(socket.socket, "connect_ex", outbound)
    monkeypatch.setattr(socket, "create_connection", outbound)

    values = {"TG_BOT_TOKEN": _TOKEN, "TG_CHAT_ID": "100", "GY_ORGANIZE_TARGET_DIR": "library"}
    def read_setting(key, default=""):
        return values.get(key, default)

    monkeypatch.setattr(handlers, "get", read_setting)
    monkeypatch.setattr("app.config.get", read_setting)
    monkeypatch.setattr(handlers, "_configured_organize_sources", lambda: [{"id": "staging", "name": "来源"}])
    monkeypatch.setattr(handlers, "_configured_local_organize_sources", list)
    monkeypatch.setattr(OrganizeRules, "from_config", lambda path: OrganizeRules(target_dir_id=path))
    monkeypatch.setattr(handlers, "_task_lock", threading.Lock())
    monkeypatch.setattr(AGENT_EXECUTOR, "start", Mock(return_value=True))
    submit = Mock()
    monkeypatch.setattr(AGENT_EXECUTOR, "submit", submit)

    manager = Mock()
    manager.task_status.return_value = {"status": "idle"}
    manager.start.return_value = {
        "ok": False, "error": GuangYaLoginRequired.public_message, "error_code": GuangYaLoginRequired.code,
    }
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)

    service = Mock()
    service.start.return_value = guangya_login.QRLogin(_LOGIN_ID, _QR, 20, 1)
    service.poll.return_value = _result("completed")
    service.cancel.return_value = _result("cancelled")
    real_service = {name: getattr(guangya_login, name) for name in ("start", "poll", "cancel")}
    for name in real_service:
        monkeypatch.setattr(guangya_login, name, getattr(service, name))

    workers: list[threading.Thread] = []
    real_thread = threading.Thread

    def qr_thread(**kwargs):
        worker = real_thread(**kwargs)
        workers.append(worker)
        return worker

    def handler_thread(*args, **kwargs):
        if kwargs.get("name") in {"tg-organize-gy", "tg-organize-login-check"}:
            return SimpleNamespace(start=lambda: kwargs["target"](*kwargs["args"]))
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(guangya_qr, "Thread", qr_thread)
    monkeypatch.setattr(handlers.threading, "Thread", handler_thread)

    bot = _Bot()

    def message(text, *, chat_id=100, user_id=100, chat_type="private", thread_id=700, message_id=40, **kwargs):
        return SimpleNamespace(
            text=text, chat=SimpleNamespace(id=chat_id, type=chat_type),
            from_user=SimpleNamespace(id=user_id, is_bot=False), message_id=message_id,
            message_thread_id=thread_id, **kwargs,
        )

    def command(text="/gylogin", **kwargs):
        msg = message(text, **kwargs)
        name = text.lstrip("/").split(maxsplit=1)[0]
        handler = next(fn for filters, fn in bot.message_handlers if name in filters.get("commands", []))
        handler(msg)

    def click(data, *, message_id=41, **kwargs):
        msg = message("", message_id=message_id, **kwargs)
        cb = SimpleNamespace(id="callback", data=data, message=msg, from_user=msg.from_user)
        next(fn for filters, fn in bot.callback_handlers if filters["func"](cb))(cb)

    def login_card():
        command("/organize")
        click(_buttons(bot.replies[-1][2]["reply_markup"])["光鸭云盘"])
        return _buttons(bot.edits[-1][3]["reply_markup"])

    def finish():
        workers[-1].join(timeout=6)
        assert not workers[-1].is_alive()

    with isolated_test_database():
        monkeypatch.setattr(telegram_write_confirmations, "_store", telegram_write_confirmations.SQLiteTelegramWriteConfirmationStore())
        handlers._register_commands(bot, telebot)
        yield SimpleNamespace(bot=bot, values=values, service=service, command=command, click=click,
                              login_card=login_card, finish=finish, manager=manager, submit=submit,
                              message=message, real_service=real_service)
        stopped = guangya_qr.invalidate()
        if stopped is not None:
            assert stopped.wait(6)


def test_private_organize_card_issues_qr_only_after_click_and_requires_new_confirmation(telegram):
    t = telegram
    t.command("/help")
    assert "/gylogin" in t.bot.replies[-1][1]
    assert "gylogin" in {command.command for command in t.bot.commands}
    actions = t.login_card()
    assert set(actions) == {"扫码登录", "重新检查", "取消"}
    assert "绑定或更换光鸭账号" in t.bot.edits[-1][2]
    assert "确认前核对账号" in t.bot.edits[-1][2]
    t.service.start.assert_not_called()

    t.click(actions["扫码登录"], user_id=101)
    t.click(actions["扫码登录"], thread_id=701)
    t.service.start.assert_not_called()
    t.click(actions["扫码登录"])
    t.finish()
    t.service.start.assert_called_once_with(_OWNER)
    t.service.poll.assert_called_once()
    assert t.service.poll.call_args.args == (_OWNER, _LOGIN_ID)
    assert not t.service.poll.call_args.kwargs["authorized"]()
    t.service.cancel.assert_not_called()
    [(chat_id, photo_id, data, options)] = t.bot.photos
    assert (chat_id, data, options["protect_content"], options["message_thread_id"]) == (100, _QR, True, 700)
    assert "当前 MediaFlux 实例" in options["caption"] and "确认前核对账号" in options["caption"]
    assert _LOGIN_ID not in str(options["reply_markup"].to_dict())
    assert t.bot.deletions == [(100, photo_id)]
    assert t.bot.edits[-1][:2] == (100, 41)
    assert "光鸭登录成功" in t.bot.edits[-1][2] and "重新发送 /organize 并确认" in t.bot.edits[-1][2]
    t.click(actions["扫码登录"])
    t.service.start.assert_called_once()
    t.manager.start.assert_called_once()
    t.command("/organize")
    t.manager.start.assert_called_once()
    t.click(_buttons(t.bot.replies[-1][2]["reply_markup"])["光鸭云盘"])
    assert t.manager.start.call_count == 2
    t.submit.assert_not_called()


def test_organize_recheck_and_cancel_stay_separate_from_scanning(telegram, monkeypatch):
    t = telegram
    client = Mock()
    client.probe_connection.return_value = True
    monkeypatch.setattr("app.clients.guangya.GuangYaClient", lambda: client)
    t.click(t.login_card()["重新检查"])
    client.probe_connection.assert_called_once_with()
    assert "连接已恢复" in t.bot.edits[-1][2]
    t.click(t.login_card()["取消"])
    assert "已取消光鸭登录检查" in t.bot.edits[-1][2]
    client.probe_connection.assert_called_once_with()
    t.service.start.assert_not_called()
    assert not t.bot.photos


@pytest.mark.parametrize("case", ["group", "spoofed-private", "other-user", "unconfigured", "old-token", "bot-user"])
def test_direct_command_requires_current_configured_private_identity(telegram, case):
    t = telegram
    if case == "group":
        t.values["TG_CHAT_ID"] = "-100"
        t.command(chat_id=-100, chat_type="supergroup")
    elif case == "spoofed-private":
        t.command(chat_type="group")
    elif case == "other-user":
        t.command(user_id=101)
    elif case == "bot-user":
        msg = t.message("/gylogin")
        msg.from_user.is_bot = True
        next(fn for filters, fn in t.bot.message_handlers if "gylogin" in filters.get("commands", []))(msg)
    else:
        t.values["TG_BOT_TOKEN"] = "" if case == "unconfigured" else "600:rotated-token"
        t.command()
    assert "管理员在 Bot 私聊" in t.bot.replies[-1][1]
    t.service.start.assert_not_called()
    t.submit.assert_not_called()


@pytest.mark.parametrize("wrong_message", [False, True])
def test_organize_qr_button_requires_its_runtime_and_original_message(telegram, wrong_message):
    t = telegram
    action = t.login_card()["扫码登录"]
    if wrong_message:
        t.click(action, message_id=42)
        assert "不属于当前确认卡" in t.bot.answers[-1][1]
    else:
        guangya_qr.activate(t.bot)
        t.click(action)
        assert "已失效" in t.bot.answers[-1][1]
    t.service.start.assert_not_called()


def test_cancel_matches_photo_and_owner_and_fences_in_flight_poll(telegram):
    t = telegram
    entered, resume = threading.Event(), threading.Event()
    authorized_at_write = []

    def poll(_owner, _login_id, *, authorized):
        assert authorized()
        entered.set()
        assert resume.wait(5)
        authorized_at_write.append(authorized())
        return _result("completed" if authorized_at_write[-1] else "stale")

    t.service.poll.side_effect = poll
    t.command()
    assert entered.wait(5)
    try:
        _, photo_id, _, options = t.bot.photos[0]
        cancel = _buttons(options["reply_markup"])["取消扫码"]
        t.command()
        t.service.start.assert_called_once_with(_OWNER)
        for wrong in ({"user_id": 101}, {"message_id": photo_id + 1}, {"thread_id": 701}, {"chat_type": "group"}):
            t.click(cancel, **{"message_id": photo_id, **wrong})
            assert t.bot.answers[-1][2]["show_alert"]
        t.click(cancel + "x", message_id=photo_id)
        assert t.bot.answers[-1][2]["show_alert"]
        assert not t.bot.deletions

        reply = t.message("synthetic-otp", reply_to_message=SimpleNamespace(message_id=photo_id))
        next(fn for filters, fn in t.bot.message_handlers if filters.get("func", lambda _msg: False)(reply))(reply)
        assert "无需在 Telegram 发送验证码" in t.bot.replies[-1][1]
        t.submit.assert_not_called()

        t.click(cancel, message_id=photo_id)
        assert t.bot.answers[-1][1] == "已请求取消扫码"
    finally:
        resume.set()
    t.finish()
    assert authorized_at_write == [False]
    t.service.cancel.assert_called_once_with(_OWNER, _LOGIN_ID)
    assert t.bot.deletions == [(100, photo_id)]
    assert "已取消" in t.bot.replies[-1][1] and t.bot.replies[-1][2]["message_thread_id"] == 700
    t.click(cancel, message_id=photo_id)
    assert "已失效" in t.bot.answers[-1][1]
    t.manager.start.assert_not_called()


@pytest.mark.parametrize("change", ["TG_CHAT_ID", "TG_BOT_TOKEN", "stop", "expiry"])
def test_late_grant_rechecks_current_authority_before_write(telegram, monkeypatch, change):
    t = telegram
    entered, resume = threading.Event(), threading.Event()
    clock_offset = 0.0
    monkeypatch.setattr(guangya_qr, "monotonic", lambda: monotonic() + clock_offset)
    monkeypatch.setattr(AGENT_EXECUTOR, "stop", Mock(return_value=True))
    monkeypatch.setattr("app.modules.telegram_resource_search.shutdown_telegram_indexer_worker", Mock(return_value=True))
    authority = []

    def poll(_owner, _login_id, *, authorized):
        authority.append(authorized())
        entered.set()
        assert resume.wait(5)
        authority.append(authorized())
        return _result("completed" if authority[-1] else "stale")

    t.service.poll.side_effect = poll
    t.command()
    assert entered.wait(5)
    try:
        if change == "stop":
            assert not handlers._stop_bot_locked(timeout=0, cancel_operations=False)
        elif change == "expiry":
            clock_offset = 60.0
        else:
            t.values[change] = "101" if change == "TG_CHAT_ID" else "600:rotated-token"
    finally:
        resume.set()
    t.finish()
    assert authority == [True, False]
    assert t.bot.deletions == [(100, 90)]
    t.service.cancel.assert_called_once_with(_OWNER, _LOGIN_ID)
    if change == "expiry":
        assert "已过期" in t.bot.replies[-1][1]
    else:
        assert not t.bot.replies


def test_waiting_honors_latest_provider_interval_and_deletes_on_expiry(telegram):
    t = telegram
    calls = []

    def poll(_owner, _login_id, *, authorized):
        assert authorized()
        calls.append(monotonic())
        return _result("waiting", expires_in=10, interval=2) if len(calls) == 1 else _result("expired")

    t.service.poll.side_effect = poll
    before = monotonic()
    t.command()
    t.finish()
    first, second = calls
    assert first - before >= 1 and second - first >= 2
    assert t.bot.deletions == [(100, 90)]
    assert "已过期" in t.bot.replies[-1][1]


def test_start_returning_after_config_change_never_sends_the_code(telegram):
    t = telegram
    entered, resume = threading.Event(), threading.Event()

    def start(_owner):
        entered.set()
        assert resume.wait(5)
        return guangya_login.QRLogin(_LOGIN_ID, _QR, 20, 1)

    t.service.start.side_effect = start
    t.command()
    assert entered.wait(5)
    t.values["TG_CHAT_ID"] = "101"
    resume.set()
    t.finish()
    assert not t.bot.photos and not t.bot.replies
    t.service.poll.assert_not_called()
    t.service.cancel.assert_called_once_with(_OWNER, _LOGIN_ID)


def test_real_coordinator_with_upstream_and_credential_write_simulated(telegram, monkeypatch):
    t = telegram
    for name, method in t.real_service.items():
        monkeypatch.setattr(guangya_login, name, method)
    device = GuangYaDeviceCode("device", "opaque", "https://example.invalid/pair", 20, 1)
    grant = GuangYaDeviceGrant("device", "sample-access", "sample-refresh", 100)
    client = Mock()
    client.request_device_code.return_value = device
    client.poll_device_code.return_value = grant
    client.return_value.install_device_login.side_effect = lambda _grant, _generation, authorized: authorized()
    monkeypatch.setattr(guangya_login, "read_guangya_credential_generation", lambda: 5)
    monkeypatch.setattr(guangya_login, "GuangYaClient", client)
    clear = Mock()
    monkeypatch.setattr(guangya_login, "clear_signed_url_caches", clear)

    t.command()
    t.finish()
    client.request_device_code.assert_called_once_with()
    client.poll_device_code.assert_called_once_with(device)
    assert client.return_value.install_device_login.call_args.args[:2] == (grant, 5)
    clear.assert_called_once_with()
    assert t.bot.photos[0][2].startswith(b"\x89PNG")
    assert t.bot.deletions == [(100, 90)]
    assert "光鸭登录成功" in t.bot.replies[-1][1]
    t.manager.start.assert_not_called()


@pytest.mark.parametrize("step", ["start", "poll", "upload", "denied"])
def test_terminal_failure_reports_fixed_text_and_retracts_known_photo(telegram, caplog, step):
    t = telegram
    if step == "denied":
        t.service.poll.return_value = _result("denied")
    else:
        operation = t.bot.photo_upload if step == "upload" else getattr(t.service, step)
        operation.side_effect = RuntimeError("synthetic-sensitive-login-detail")
    t.command("/gylogin synthetic-otp")
    t.service.start.assert_not_called()
    assert "synthetic-otp" not in t.bot.replies[-1][1]
    t.command()
    t.finish()
    expected = "授权未通过" if step == "denied" else "登录失败"
    assert expected in t.bot.replies[-1][1]
    assert "synthetic-sensitive-login-detail" not in caplog.text + t.bot.replies[-1][1]
    assert t.bot.deletions == ([(100, 90)] if step in {"poll", "denied"} else [])
    assert len(t.bot.photos) == int(step != "start")
    if step == "start":
        t.service.cancel.assert_not_called()
    else:
        t.service.cancel.assert_called_once_with(_OWNER, _LOGIN_ID)


def test_replaces_qr_with_blank_media_if_delete_outcome_is_unknown(telegram):
    t = telegram
    t.bot.delete.side_effect = requests.ReadTimeout()
    t.command()
    t.finish()
    assert t.bot.deletions == [(100, 90)]
    [(chat_id, message_id, image, markup)] = t.bot.replacements
    assert (chat_id, message_id, markup.to_dict()) == (100, 90, {"inline_keyboard": []})
    assert image.startswith(b"\x89PNG") and image != _QR
    assert "光鸭登录成功" in t.bot.replies[-1][1]
