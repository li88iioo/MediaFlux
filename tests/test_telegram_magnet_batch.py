"""由已注册的 Telegram 入口驱动批次。网络和下载器均使用离线夹具。"""

from __future__ import annotations

import copy
import socket
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from app import database as db
from app.bot import agent_adapter, handlers
from app.bot import magnet_batch as telegram_magnets
from app.modules import magnet_batch
from app.repositories import download_requests
from tests.support import FakeTelegramBot, fake_telebot_types, isolated_test_database
from tests.test_magnet_batch import archive_batch as archive_batch
from tests.test_magnet_batch import cloud_backend as cloud_backend
from tests.test_magnet_batch import count, link


def _magnet(number):
    return f"magnet:?xt=urn:btih:{number:040x}&dn=Offline.Fixture.S01E{number:02}"


def _file(index, *, selected=True, locked=False, name=None):
    return {
        "index": index, "name": name or f"Fixture.{index}.mkv", "size": 2_048,
        "selected": selected, "locked": locked, "exclude_reason": "解析器标记为排除" if locked else "",
    }


def _item(number, **overrides):
    return {
        "id": number, "title": "禁止显示的广告原标题", "display_title": f"离线样本{number}",
        "episode_label": f"S01E{number:02}", "quality": "1080p", "group": "", "recommended": True,
        "in_library": False, "selected": True, "disabled": False, "reason": "", "request_id": None,
        "files": [_file(9)], "size": 2_048, "resolve_error": "", "directory": "默认离线目录",
    } | overrides


def _snapshot(*items, token="preview-1", target="guangya"):
    return {"token": token, "target": target, "items": list(items), "total": len(items), "invalid": 0, "duplicates": 0,
            "targets": [
                {"target": "guangya", "ready": True, "label": "光鸭·按规则分流"},
                {"target": "qb", "ready": True, "label": "qBittorrent"},
                {"target": "guangya", "ready": True, "label": "光鸭·NSFW · 私有来源", "nsfw_source_id": "private-fixture"},
                {"target": "both", "ready": True, "label": "光鸭 + qBittorrent"},
            ]}


def _outcome(item_id, status="submitted", *, message="", retryable=False):
    return {"id": item_id, "status": status, "request_id": 200 + item_id, "message": message, "retryable": retryable}


def _receipt(*items):
    submitted = sum(row["status"] == "submitted" for row in items)
    skipped = sum(row["status"] == "duplicate" for row in items)
    return {"total": len(items), "submitted": submitted, "failed": len(items) - submitted - skipped,
            "skipped": skipped, "items": list(items)}


class _Worker(agent_adapter.TelegramAgentExecutor):
    def __init__(self):
        super().__init__()
        self.pending = []

    def submit(self, *args, **kwargs):
        result = super().submit(*args, **kwargs)
        if result is not None:
            self.pending.append(result)
        return result

    def drain(self):
        for result in self.pending:
            result.result(timeout=8)
        self.pending.clear()


class _Bot(FakeTelegramBot):
    def __init__(self, workers):
        super().__init__()
        self.workers = workers
        self.telebot = fake_telebot_types()
        self.messages = {}
        self.edits = []
        self.answers = []
        self.documents = []
        self.attachment = b""
        self.edit_error = None

    def reply_to(self, message, text, **kwargs) -> Any:
        super().reply_to(message, text, **kwargs)
        card = self.message(text, number=1_000 + len(self.replies), user=999, chat=message.chat.id,
                            thread=kwargs.get("message_thread_id"))
        card.reply_markup = kwargs.get("reply_markup")
        self.messages[card.message_id] = card
        return card

    def edit_message_text(self, text, chat_id, message_id, **kwargs):
        if self.edit_error:
            raise self.edit_error
        card = self.messages[message_id]
        assert card.chat.id == chat_id
        self.edits.append((chat_id, message_id, text))
        card.text, card.reply_markup = text, kwargs.get("reply_markup")

    def answer_callback_query(self, callback_id, text=None, **kwargs):
        self.answers.append((callback_id, text, kwargs))

    def get_file(self, file_id):
        self.documents.append(file_id)
        return SimpleNamespace(file_path="fixture.txt", file_size=len(self.attachment))

    def download_file(self, file_path):
        assert file_path == "fixture.txt"
        return self.attachment

    @staticmethod
    def message(text="", *, number=21, user=9, chat=-100, thread=41, reply=None, document=None, caption=""):
        return SimpleNamespace(text=text, message_id=number, from_user=SimpleNamespace(id=user),
                               chat=SimpleNamespace(id=chat), message_thread_id=thread, reply_to_message=reply,
                               document=document, caption=caption)

    def drain(self):
        for worker in self.workers:
            worker.drain()

    def deliver(self, message, *, wait=True):
        content = "document" if message.document else "text"
        handler = next(handler for filters, handler in self.message_handlers if filters.get("content_types") == [content]
                       and ("func" not in filters or filters["func"](message)))
        handler(message)
        if wait:
            self.drain()
        return next(reversed(self.messages.values()), None)

    def click(self, card, label, *, actor=9, wait=True, data=None):
        if data is None:
            data = next(b.callback_data for b in card.reply_markup.buttons if b.text.startswith(label))
        call = SimpleNamespace(id=f"callback-{len(self.answers)}", data=data, message=card, from_user=SimpleNamespace(id=actor))
        handler = next(handler for filters, handler in self.callback_handlers if filters["func"](call))
        handler(call)
        if wait:
            self.drain()
        return data


@pytest.fixture
def bot(monkeypatch):
    attempts = []

    def no_network(*_args, **_kwargs):
        attempts.append(True)
        raise AssertionError("Telegram 磁力批次测试禁止出站")

    for name in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, name, no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(handlers, "get", lambda key, default="": {"TG_CHAT_ID": "-100"}.get(key, default))
    monkeypatch.setattr(agent_adapter, "telegram_user_is_allowed", lambda user: str(user) in {"9", "10"})
    monkeypatch.setattr(handlers.guangya_qr, "activate", lambda _bot: None)
    monkeypatch.setattr(handlers.guangya_qr, "is_login_reply", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(handlers, "_set_command_menu", lambda *_args: True)
    magnet_worker, agent_worker = _Worker(), _Worker()
    monkeypatch.setattr(telegram_magnets, "EXECUTOR", magnet_worker)
    monkeypatch.setattr(agent_adapter, "AGENT_EXECUTOR", agent_worker)
    fake = _Bot((magnet_worker, agent_worker))
    handlers._register_commands(fake, fake.telebot)
    try:
        yield fake
    finally:
        assert magnet_worker.stop(timeout=8)
        assert agent_worker.stop(timeout=8)
        assert not attempts


def test_real_batch_and_sqlite_group_twelve_links_before_any_agent_or_legacy_download(bot, monkeypatch):
    owner = "tg:v1:-100\x1f9|thread=41"
    text = "来源：https://fixture.invalid/tv\n" + "\n".join(f"离线剧集第 {i} 集\n{_magnet(i)}" for i in range(1, 13))
    agent = Mock(side_effect=AssertionError("批次不可进入模型"))
    legacy = Mock(side_effect=AssertionError("批次不可创建单条下载卡"))
    monkeypatch.setattr(agent_adapter, "handle_agent_message", agent)
    monkeypatch.setattr("app.modules.download_dispatcher.create_request", legacy)
    monkeypatch.setattr(magnet_batch, "_revision", lambda: "fixture-runtime")
    monkeypatch.setattr(magnet_batch, "guangya_download_credential_generation", lambda: 5)
    monkeypatch.setattr(magnet_batch, "resolve_download_target", lambda principal: ("guangya", "fixture"))
    monkeypatch.setattr(magnet_batch, "analyze_offline_url", lambda *_: SimpleNamespace(allowed=True, target_dir_name="离线目录"))
    monkeypatch.setattr(magnet_batch.downloads, "download_target_readiness", lambda _: {"guangya": True, "qb": True})
    monkeypatch.setattr(magnet_batch.downloads, "download_target_options", lambda *_: _snapshot()["targets"])

    def inspect(item, *, file_identities):
        filename = item.source_value.split("&dn=", 1)[1] + ".mkv"
        return {"files": [_file(17, name=filename), _file(84, selected=False, name="readme.txt")], "manifest_digest": "1" * 64}

    def dispatch(item, target, **kwargs):
        assert item.offline_selection.file_indexes == (17,)
        assert kwargs["chat_id"] == "-100" and kwargs["user_id"] == "9"
        assert kwargs["telegram_thread_id"] == 41
        request_id, created = download_requests.create_download_request(
            magnet_batch.request_key(item), "magnet", title=item.title, origin="telegram", initial_targets=target,
        )
        assert created
        return {"status": "submitted", "request_id": request_id, "succeeded": [target], "failed": [], "error": ""}

    monkeypatch.setattr(magnet_batch.downloads, "inspect_offline_download", inspect)
    monkeypatch.setattr(magnet_batch.downloads, "preview_direct_download", lambda item, *_args, **_kwargs: (
        item, {"guangya_credential_generation": 5},
    ))
    monkeypatch.setattr(magnet_batch.downloads, "submit_direct_download", dispatch)
    real_preview = magnet_batch.preview
    preview = Mock(wraps=real_preview)
    monkeypatch.setattr(magnet_batch, "preview", preview)

    with isolated_test_database("tg-magnet-batch.db"):
        msg = bot.message(text)
        card = bot.deliver(msg)
        assert card.message_thread_id == 41 and "已选 12/12" in card.text
        preview.assert_called_once_with(text, owner=owner, automatic=True, append_to="")
        assert len(bot.messages) == 1 and "magnet:" not in card.text
        with db.get_conn() as conn:
            assert conn.execute("SELECT count(*) FROM download_requests").fetchone()[0] == 0
        bot.deliver(msg)
        assert len(bot.messages) == 1
        bot.click(card, "下一页")
        assert "第 2/2" in card.text and "#12" in card.text
        submit_data = bot.click(card, "确认提交 12 项")
        bot.click(card, "", data=submit_data)
        with db.get_conn() as conn:
            assert conn.execute("SELECT count(*) FROM download_requests").fetchone()[0] == 12
        assert "全部受理 12" in card.text and "未全部受理 0" in card.text
        assert len(bot.replies) == 1 and {edit[1] for edit in bot.edits} == {card.message_id}
    agent.assert_not_called()
    legacy.assert_not_called()


def test_question_single_magnet_and_explicit_file_entry_route_separately(bot, monkeypatch):
    answer = Mock(return_value=True)
    create = Mock(return_value={"id": 5, "created": True, "status": "pending"})
    preview = Mock(side_effect=lambda _text, *, automatic, **_: {"chat": True} if automatic else _snapshot(_item(1)))
    monkeypatch.setattr(agent_adapter, "handle_agent_message", answer)
    monkeypatch.setattr("app.modules.download_dispatcher.create_request", create)
    monkeypatch.setattr(handlers, "_download_target_picker_view", lambda *_args, **_kwargs: ("原有单条下载卡", None))
    monkeypatch.setattr("app.modules.telegram_topic_routing.bind_download_request_thread", Mock())
    monkeypatch.setattr(magnet_batch, "preview", preview)

    ordinary = bot.message(_magnet(1))
    assert bot.deliver(ordinary).text == "原有单条下载卡"
    preview.assert_not_called()
    question = bot.message(f"先别下载，哪条更清晰？\n{_magnet(1)}\n{_magnet(2)}", number=22)
    bot.deliver(question)
    answer.assert_called_once_with(bot, bot.telebot, question)
    assert len(bot.messages) == 1
    explicit = bot.message(f"选文件 {_magnet(3)}", number=23)
    card = bot.deliver(explicit)
    assert "磁力批量下载" in card.text
    assert preview.call_args.args == (_magnet(3),)
    assert preview.call_args.kwargs["automatic"] is False
    create.assert_called_once()


def test_append_requires_explicit_reply_identity_and_rotates_old_buttons(bot, monkeypatch):
    preview = Mock(side_effect=[_snapshot(_item(1), token="first"), _snapshot(_item(1), token="independent"),
                                _snapshot(_item(1), _item(2), token="new")])
    submit = Mock()
    cancel = Mock(return_value={"cancelled": True})
    monkeypatch.setattr(magnet_batch, "preview", preview)
    monkeypatch.setattr(magnet_batch, "submit", submit)
    monkeypatch.setattr(magnet_batch, "cancel", cancel)
    card = bot.deliver(bot.message(f"选文件 {_magnet(1)}"))
    stale_submit = next(button.callback_data for button in card.reply_markup.buttons if button.text.startswith("确认提交"))
    standalone = bot.deliver(bot.message(f"{_magnet(2)}\n{_magnet(3)}", number=22, reply=card))
    assert standalone.message_id != card.message_id
    assert preview.call_args.kwargs["append_to"] == ""
    bot.deliver(bot.message(f"追加 {_magnet(2)}", number=23))
    bot.deliver(bot.message(f"追加 {_magnet(2)}", number=24, thread=42, reply=card))
    bot.deliver(bot.message(f"追加 {_magnet(2)}", number=25, user=10, reply=card))
    assert preview.call_count == 2
    bot.deliver(bot.message(f"追加 {_magnet(2)}", number=26, reply=card))
    assert "已选 2/2" in card.text and "#2" in card.text
    assert preview.call_args.kwargs["append_to"] == "first"
    bot.click(card, "", data=stale_submit)
    bot.click(standalone, "", data=stale_submit)
    bot.click(card, "确认提交", actor=10)
    bot.click(card, "确认提交", actor=11)
    submit.assert_not_called()
    assert not cancel.called
    wrong_topic = copy.copy(card)
    wrong_topic.message_thread_id = 42
    bot.click(wrong_topic, "取消")
    cancel.assert_not_called()
    bot.click(card, "取消")
    cancel.assert_called_once_with("new", owner="tg:v1:-100\x1f9|thread=41")
    assert "已取消" in card.text and card.reply_markup is None
    bot.click(card, "", data=stale_submit)
    submit.assert_not_called()


def test_txt_large_attachment_is_read_off_bot_thread_and_same_topic_can_append(bot, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    document = SimpleNamespace(file_id="fixture-file", file_size=6200, file_name="LIST.TXT", mime_type="text/plain")
    bot.attachment = ("\ufeff" + "来源清单\n" + "\n".join(_magnet(i) for i in range(1, 44))).encode()
    real_download = bot.download_file

    def delayed_download(path):
        entered.set()
        assert release.wait(4)
        return real_download(path)

    preview = Mock(side_effect=[_snapshot(_item(1)), _snapshot(_item(1), _item(2), token="second")])
    monkeypatch.setattr(bot, "download_file", delayed_download)
    monkeypatch.setattr(magnet_batch, "preview", preview)
    try:
        bot.deliver(bot.message(document=document), wait=False)
        assert entered.wait(3) and not bot.replies
    finally:
        release.set()
    bot.drain()
    card = next(iter(bot.messages.values()))
    assert card.message_thread_id == 41 and preview.call_args.args[0].startswith("来源清单")
    bot.attachment = _magnet(49).encode()
    bot.deliver(bot.message(document=document, caption="追加", reply=card, number=22))
    assert preview.call_args.args == (_magnet(49),)
    assert preview.call_args.kwargs["append_to"] == "preview-1"
    assert len(bot.messages) == 1 and "已选 2/2" in card.text

    oversized = SimpleNamespace(file_id="oversized", file_size=9_000_000, file_name="many.txt")
    denied = bot.deliver(bot.message(document=oversized, number=23, user=11))
    too_large = bot.deliver(bot.message(document=oversized, number=24))
    assert "无权" in denied.text and "文件过大" in too_large.text
    assert bot.documents == ["fixture-file", "fixture-file"]
    assert preview.call_count == 2


def test_versions_archived_file_pagination_targets_and_directory_labels(bot, monkeypatch):
    first = _item(1, group="s1e1", version_label="4K 高码 首选 · ColorWEB")
    files = [_file(index, selected=(index == 2), locked=(index == 22)) for index in (2, 4, 6, 8, 10, 12, 14, 16, 22, 91)]
    second = _item(2, files=files, directory="剧集资料", group="s1e1", version_label="1080p · Baha",
                   episode_label="S01E01", selected=False, recommended=False)
    third = _item(3, in_library=True, selected=False)
    monkeypatch.setattr(magnet_batch, "preview", Mock(return_value=_snapshot(first, second, third)))
    submit = Mock(return_value=_receipt(_outcome(1), _outcome(2)))
    monkeypatch.setattr(magnet_batch, "submit", submit)
    card = bot.deliver(bot.message(f"{_magnet(1)}\n{_magnet(2)}\n{_magnet(3)}"))
    assert all(label in card.text for label in ("#1 离线样本1", "ColorWEB", "Baha", "目录 剧集资料", "目录 默认离线目录"))
    assert "禁止显示的广告原标题" not in card.text
    bot.click(card, "#2 □")
    assert "已选 1/3" in card.text and any(button.text.startswith("#1 □") for button in card.reply_markup.buttons)
    bot.click(card, "允许多版本")
    bot.click(card, "#1 □")
    bot.click(card, "#3 □")
    assert "已选 3/3" in card.text
    bot.click(card, "排除已归档")
    assert "已选 2/3" in card.text and "#3 离线样本3" in card.text
    bot.click(card, "#2 选文件")
    bot.click(card, "下一页")
    assert "22 Fixture.22.mkv" in card.text and "解析器标记为排除" in card.text
    assert not any("22 Fixture" in button.text for button in card.reply_markup.buttons)
    bot.click(card, "□ 91")
    bot.click(card, "返回批次")
    bot.click(card, "切换下载目标")
    bot.click(card, "光鸭·NSFW")
    assert "私有来源" in card.text and "目录 剧集资料" not in card.text and "目录 默认离线目录" not in card.text
    submit.assert_not_called()
    bot.click(card, "确认提交 2 项")
    assert submit.call_args.kwargs == {"owner": "tg:v1:-100\x1f9|thread=41", "target": "guangya",
                                     "nsfw_source_id": "private-fixture", "items": [{"id": 1, "file_indexes": [9]},
                                                                                   {"id": 2, "file_indexes": [2, 91]}]}


def test_archive_exclusion_keeps_tg_manual_version_and_submits_only_remaining_files(archive_batch, cloud_backend, bot):
    card = bot.deliver(bot.message(archive_batch))
    assert "已选 4/6" in card.text
    bot.click(card, "#2 □")
    bot.click(card, "#2 选文件")
    bot.click(card, "□ 7")
    bot.click(card, "返回批次")
    bot.click(card, "#3 □")
    bot.click(card, "#4 ✓")
    bot.click(card, "#5 选文件")
    for index in (4, 7, 12):
        bot.click(card, f"□ {index} ")
    bot.click(card, "返回批次")
    bot.click(card, "#6 选文件")
    bot.click(card, "✓ 1 ")
    bot.click(card, "返回批次")

    bot.click(card, "排除已归档")
    assert "已选 2/6" in card.text and "部分视频已归档" in card.text
    assert any(button.text.startswith("#2 ✓") for button in card.reply_markup.buttons)
    bot.click(card, "#5 选文件")
    assert "已选 3/6 个" in card.text and "对应视频已归档" in card.text
    assert [button.text.split()[1] for button in card.reply_markup.buttons if button.text.startswith("✓ ")] == ["1", "7", "12"]
    assert not any(button.text.startswith(("□ 0 ", "□ 4 ")) for button in card.reply_markup.buttons)
    bot.click(card, "返回批次")
    bot.click(card, "✓ 排除已归档")
    assert "已选 2/6" in card.text
    assert count() == 0 and not cloud_backend.creates

    bot.click(card, "确认提交 2 项")
    assert "全部受理 2" in card.text
    assert [(call["url"], call["fileIndexes"]) for call in cloud_backend.creates] == [
        (link(2), [0, 7]), (link(5), [1, 7, 12]),
    ]
    assert count() == 2


def test_empty_manifest_requires_qb_and_explicit_whole_pack_even_when_default_selected(bot, monkeypatch):
    item = _item(1, files=[], resolve_error="无法读取文件清单")
    monkeypatch.setattr(magnet_batch, "preview", Mock(return_value=_snapshot(item)))
    submit = Mock(return_value=_receipt(_outcome(1)))
    monkeypatch.setattr(magnet_batch, "submit", submit)
    card = bot.deliver(bot.message(f"选文件 {_magnet(1)}"))
    assert "光鸭缺少文件清单" in card.text and "已选 0/1" in card.text
    bot.click(card, "切换下载目标")
    bot.click(card, "qBittorrent")
    assert "已选 0/1" in card.text
    assert not any(b.text.startswith("确认提交") for b in card.reply_markup.buttons)
    bot.click(card, "#1 选整包")
    submit.assert_not_called()
    bot.click(card, "确认提交 1 项")
    assert submit.call_args.kwargs["target"] == "qb"
    assert submit.call_args.kwargs["items"] == [{"id": 1, "whole": True}]


@pytest.mark.parametrize("manifest_changed", [False, True])
def test_failure_retry_repreviews_only_retryable_unaccepted_choices(bot, monkeypatch, manifest_changed):
    original = _snapshot(*[_item(i) for i in range(1, 5)])
    refreshed = copy.deepcopy(original)
    refreshed["token"] = "retry-token"
    if manifest_changed:
        refreshed["items"][1]["files"] = [_file(9, name="different-file.mkv")]
    preview = Mock(side_effect=[original, refreshed])
    submit = Mock(side_effect=[_receipt(_outcome(1), _outcome(2, "failed", retryable=True),
                                        _outcome(3, "partial", message="qBittorrent 已受理，光鸭需核对", retryable=True),
                                        _outcome(4, "manual_review", retryable=True)), _receipt(_outcome(2))])
    monkeypatch.setattr(magnet_batch, "preview", preview)
    monkeypatch.setattr(magnet_batch, "submit", submit)
    text = "\n".join(_magnet(i) for i in range(1, 5))
    card = bot.deliver(bot.message(text))
    bot.click(card, "确认提交 4 项")
    assert "未全部受理 3" in card.text and "qBittorrent 已受理" in card.text and "待核对" in card.text
    bot.click(card, "重新预览可重试项")
    assert preview.call_args.args == (text,) and not preview.call_args.kwargs["automatic"]
    assert submit.call_count == 1 and "#2" in card.text and not any(f"#{i}" in card.text for i in (1, 3, 4))
    if manifest_changed:
        assert "已选 0/1" in card.text
        bot.click(card, "#2 选文件")
        bot.click(card, "□ 9")
        bot.click(card, "返回批次")
    bot.click(card, "确认提交 1 项")
    assert submit.call_args.args == ("retry-token",)
    assert submit.call_args.kwargs["items"] == [{"id": 2, "file_indexes": [9]}]


def test_retry_requires_explicit_target_when_original_destination_disappears(bot, monkeypatch):
    original = _snapshot(_item(1), _item(2), target="qb")
    refreshed = _snapshot(_item(1), _item(2), token="retry-token")
    refreshed["targets"] = [option for option in refreshed["targets"] if option["target"] == "guangya"]
    preview = Mock(side_effect=[original, refreshed])
    submit = Mock(side_effect=[
        _receipt(_outcome(1, "failed", retryable=True), _outcome(2, "partial")),
        _receipt(_outcome(1)),
    ])
    monkeypatch.setattr(magnet_batch, "preview", preview)
    monkeypatch.setattr(magnet_batch, "submit", submit)
    card = bot.deliver(bot.message("\n".join(_magnet(i) for i in (1, 2))))
    bot.click(card, "确认提交 2 项")
    assert submit.call_args.kwargs["target"] == "qb"
    bot.click(card, "重新预览可重试项")
    assert "原下载目标已不可用" in card.text and "#2" not in card.text
    assert not any(button.text.startswith("确认提交") for button in card.reply_markup.buttons)
    assert submit.call_count == 1
    bot.click(card, "切换下载目标")
    bot.click(card, "光鸭")
    bot.click(card, "确认提交 1 项")
    assert submit.call_args.kwargs["target"] == "guangya"
    assert submit.call_args.kwargs["items"] == [{"id": 1, "file_indexes": [9]}]


def test_append_leaves_destination_unselected_when_original_target_disappears(bot, monkeypatch):
    original = _snapshot(_item(1), target="qb")
    merged = _snapshot(_item(1), _item(2), token="append-token")
    merged["targets"] = [option for option in merged["targets"] if option["target"] == "guangya"]
    preview = Mock(side_effect=[original, merged])
    submit = Mock(return_value=_receipt(_outcome(1), _outcome(2)))
    monkeypatch.setattr(magnet_batch, "preview", preview)
    monkeypatch.setattr(magnet_batch, "submit", submit)
    card = bot.deliver(bot.message(f"选文件 {_magnet(1)}"))
    bot.deliver(bot.message(f"追加 {_magnet(2)}", number=22, reply=card))
    assert preview.call_args.kwargs["append_to"] == original["token"]
    assert not any(button.text.startswith("确认提交") for button in card.reply_markup.buttons)
    submit.assert_not_called()
    bot.click(card, "切换下载目标")
    bot.click(card, "光鸭")
    bot.click(card, "确认提交 2 项")
    assert submit.call_args.args == ("append-token",)
    assert submit.call_args.kwargs["target"] == "guangya"
    assert [item["id"] for item in submit.call_args.kwargs["items"]] == [1, 2]


@pytest.mark.parametrize("lost_edit", [False, True], ids=["edited", "edit-response-lost"])
def test_in_flight_submit_acknowledges_duplicate_and_unknown_receipt_never_retries(bot, monkeypatch, lost_edit):
    preview = Mock(return_value=_snapshot(_item(1)))
    entered, release = threading.Event(), threading.Event()

    def unavailable(*_args, **_kwargs):
        entered.set()
        assert release.wait(4)
        raise TimeoutError("simulated lost reply")

    submit = Mock(side_effect=unavailable)
    monkeypatch.setattr(magnet_batch, "preview", preview)
    monkeypatch.setattr(magnet_batch, "submit", submit)
    card = bot.deliver(bot.message(f"选文件 {_magnet(1)}"))
    try:
        stale = bot.click(card, "确认提交", wait=False)
        assert entered.wait(3)
        bot.click(card, "", data=stale, wait=False)
        assert "正在处理" in bot.answers[-1][1]
        if lost_edit:
            bot.edit_error = TimeoutError("simulated loss of card edit")
    finally:
        release.set()
    bot.drain()
    bot.edit_error = None
    bot.click(card, "", data=stale)
    assert "提交结果未知" in card.text and card.reply_markup is None
    submit.assert_called_once()
    preview.assert_called_once()
