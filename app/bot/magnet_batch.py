"""Telegram 磁力批次卡。解析、下载准入和确认票据由共享下载服务负责。"""

from __future__ import annotations

import codecs
import html
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from app.agent.public_safety import sanitize_public_text, sanitize_untrusted_filename
from app.bot.agent_adapter import TelegramAgentExecutor, telegram_agent_owner
from app.bot.progress import send_typing
from app.bot.telegram_compat import call_telegram_edit, telegram_error_summary
from app.logger import get_logger
from app.notifier import _format_size

logger = get_logger(__name__)

CALLBACK_PREFIX = "mgb:"
MAX_TEXT = 262_144
_MAX_TEXT_BYTES = MAX_TEXT * 4 + len(codecs.BOM_UTF8)
_MAX_CARDS = 64
_CARD_TTL = 15 * 60
_PAGE_SIZE = 6
_FILE_PAGE_SIZE = 8
_INTENT = re.compile(r"^\s*(追加(?:磁力)?|选文件)(?:[\s:：]+|(?=magnet:\?)|$)", re.IGNORECASE)
_STALE = "批次卡已过期或不属于当前用户和话题，请回复自己的原卡或重新发送磁力。"
_APPEND = "回复本卡，用「追加」开头发送下一段磁力，或发送 .txt 并配文「追加」。"
_RESULT_LABELS = {
    "submitted": "已受理",
    "duplicate": "已有任务",
    "failed": "失败",
    "partial": "部分受理",
    "manual_review": "待核对",
}
_CALLBACK_NOTICES = {"submit": "正在提交本批，请等待回执。", "retry": "正在重新预览可重试项。"}

# 解析及提交有各自的少量并发槽，同一物理卡片在两条队列间也只允许一个写者。
EXECUTOR = TelegramAgentExecutor(max_queries=3, max_controls=2, name="telegram-magnets")


def text_intent(text: str, first_url: str = "", *, document: bool = False) -> tuple[str, str]:
    match = _INTENT.match(text)
    if match:
        remainder = text[match.end():]
        has_magnet = "magnet:?" in remainder.casefold()
        if match.group(1).startswith("追加") and (document or has_magnet or not remainder.strip()):
            return "append", remainder
        if match.group(1) == "选文件" and (document or has_magnet):
            return "files", remainder
    if document:
        return "automatic", text
    magnets = text.casefold().count("magnet:?")
    if not magnets or (
        magnets == 1 and first_url.casefold().startswith("magnet:?")
        and text.strip().rstrip(".,，。;；)）]") == first_url
    ):
        return "", text
    return "automatic", text


def batch_owner(chat_id: str, user_id: str, thread_id: int | None) -> str:
    owner = telegram_agent_owner(chat_id, user_id)
    return f"{owner}|thread={thread_id}" if thread_id else owner


def _message_key(message: Any) -> tuple[str, int] | None:
    chat_id = str(getattr(getattr(message, "chat", None), "id", ""))
    message_id = getattr(message, "message_id", None)
    if chat_id and type(message_id) is int and message_id > 0:
        return chat_id, message_id
    return None


def _name(value: Any, limit: int, fallback: str = "未命名") -> str:
    return sanitize_untrusted_filename(value, limit=limit) or fallback


@dataclass(slots=True)
class _Card:
    owner: str
    message: Any = None
    token: str = ""
    input_text: str = ""
    expires_at: float = 0.0
    counts: tuple[int, int, int] = (0, 0, 0)
    items: dict[int, dict] = field(default_factory=dict)
    targets: list[dict] = field(default_factory=list)
    target_index: int | None = None
    selected: set[int] = field(default_factory=set)
    files: dict[int, set[int]] = field(default_factory=dict)
    exclude_archived: bool = False
    multiple_versions: bool = False
    page: int = 0
    file_item: int | None = None
    file_page: int = 0
    target_page: int | None = None
    notice: str = ""
    receipt: dict | None = None
    retrying: bool = False
    closed: str = ""
    source_ids: set[int] = field(default_factory=set)
    controls: tuple[str, tuple[tuple[str, int], ...]] = ("", ())
    edit_failed: bool = False

    @property
    def target(self) -> dict:
        if self.target_index is None:
            return {}
        return self.targets[self.target_index]

    def blocked(self, item: dict) -> str:
        if item["disabled"]:
            return sanitize_public_text(item.get("reason"), limit=80) or "已有任务"
        if self.exclude_archived and item["in_library"]:
            return "已归档"
        target = self.target.get("target")
        if target in {"both", "guangya"} and (not item["files"] or item["resolve_error"]):
            return "光鸭缺少文件清单"
        if not target and not item["files"]:
            return "请先选择可用目标"
        return ""

    def file_allowed(self, entry: dict) -> bool:
        return not entry["locked"] and (not self.exclude_archived or entry.get("archived_video_index") is None)

    def chosen_files(self, item_id: int) -> set[int]:
        chosen = self.files[item_id]
        if not self.exclude_archived:
            return chosen
        return chosen.intersection(entry["index"] for entry in self.items[item_id]["files"] if self.file_allowed(entry))

    def _retain_choice(self, item_id: int) -> bool:
        item = self.items[item_id]
        if self.blocked(item):
            return False
        self.files[item_id] = self.chosen_files(item_id)
        return bool(self.files[item_id]) or not item["files"]

    def choose(self, item_id: int) -> None:
        if not self._retain_choice(item_id):
            self.selected.discard(item_id)
            return
        group = self.items[item_id]["group"]
        if group and not self.multiple_versions:
            self.selected = {chosen for chosen in self.selected if self.items[chosen]["group"] != group}
        self.selected.add(item_id)

    def update_choices(self) -> None:
        """只处理现有选择，排除已归档文件并按同集限制收束版本。"""
        chosen = sorted(self.selected, key=lambda item_id: (not self.items[item_id]["recommended"], item_id))
        self.selected.clear()
        groups = set()
        for item_id in chosen:
            item = self.items[item_id]
            group = item["group"]
            if (not self.multiple_versions and group and group in groups) or not self._retain_choice(item_id):
                continue
            self.selected.add(item_id)
            groups.add(group)

    def install(self, snapshot: dict, *, retain: bool = False, retry: bool = False) -> None:
        old_items, old_files, old_selected, old_target = self.items, self.files, self.selected, self.target
        self.token = snapshot["token"]
        self.expires_at = time.monotonic() + _CARD_TTL
        self.counts = snapshot["total"], snapshot["invalid"], snapshot["duplicates"]
        self.items = {item["id"]: item for item in snapshot["items"]}
        self.targets = [option for option in snapshot["targets"] if option["ready"]]
        self.target_index = next((
            index for index, option in enumerate(self.targets)
            if retain and option["target"] == old_target.get("target")
            and option.get("nsfw_source_id") == old_target.get("nsfw_source_id")
        ), None)
        if not retain:
            self.target_index = next((
                index for index, option in enumerate(self.targets)
                if option["target"] == snapshot["target"] and "nsfw_source_id" not in option
            ), None)
        self.files = {item_id: _video_files(item) for item_id, item in self.items.items()}
        self.selected = set()
        if retain:
            for item_id, item in self.items.items():
                if item_id not in old_items:
                    continue
                old_manifest = {(entry["index"], entry["name"], entry["size"]) for entry in old_items[item_id]["files"]}
                matching = {
                    entry["index"] for entry in item["files"] if not entry["locked"]
                    and entry["index"] in old_files[item_id]
                    and (entry["index"], entry["name"], entry["size"]) in old_manifest
                }
                self.files[item_id] = set() if retry and matching != old_files[item_id] else matching
                whole_kept = not retry and not item["files"] and not old_manifest
                if item_id in old_selected and (self.files[item_id] or whole_kept):
                    self.selected.add(item_id)
        self.update_choices()
        selected_groups = {self.items[item_id]["group"] for item_id in self.selected}
        for item_id, item in self.items.items():
            if (retain and item_id in old_items) or not item["selected"] or not self.files[item_id]:
                continue
            group = item["group"]
            if (self.multiple_versions or not group or group not in selected_groups) and self._retain_choice(item_id):
                self.selected.add(item_id)
                selected_groups.add(group)
        self.page = self.file_page = 0
        self.file_item = None
        self.target_page = None
        self.receipt = None
        self.retrying = retry

    def entries(self) -> list[dict]:
        entries: list[dict] = []
        if not self.target:
            return entries
        for item_id, item in self.items.items():
            if item_id not in self.selected or self.blocked(item):
                continue
            if indexes := self.files[item_id]:
                entries.append({"id": item_id, "file_indexes": sorted(indexes)})
            elif not item["files"] and self.target.get("target") == "qb":
                entries.append({"id": item_id, "whole": True})
        return entries


def _video_files(item: dict) -> set[int]:
    return {entry["index"] for entry in item["files"] if entry["selected"] and not entry["locked"]}


def _retryable_ids(result: dict) -> set[int]:
    return {row["id"] for row in result["items"] if row["status"] == "failed" and row["retryable"] is True}


def _page(values: list, page: int, size: int) -> tuple[list, int, int]:
    count = max(1, (len(values) + size - 1) // size)
    index = min(max(0, page), count - 1)
    return values[index * size:(index + 1) * size], index, count


def _title(item: dict, limit: int = 94) -> str:
    return _name(item.get("display_title"), limit, "磁力任务")


class _View:
    def __init__(self, card: _Card, types: Any):
        self.card = card
        self.types = types
        self.markup = types.InlineKeyboardMarkup(row_width=2)
        self.revision = secrets.token_urlsafe(9)
        self.actions: list[tuple[str, int]] = []

    def row(self, *choices: tuple[str, str, int]) -> None:
        buttons = []
        for label, action, value in choices:
            data = f"{CALLBACK_PREFIX}{self.revision}:{len(self.actions)}"
            self.actions.append((action, value))
            buttons.append(self.types.InlineKeyboardButton(label, callback_data=data))
        if buttons:
            self.markup.add(*buttons)

    def nav(self, page: int, pages: int, action: str) -> None:
        buttons = []
        if page > 0:
            buttons.append(("上一页", action, page - 1))
        if page + 1 < pages:
            buttons.append(("下一页", action, page + 1))
        self.row(*buttons)

    def render(self) -> tuple[str, Any]:
        card = self.card
        if card.closed:
            lines = ["<b>磁力批次</b>", html.escape(card.closed)]
        elif card.receipt is not None:
            lines = self.receipt(card.receipt)
        elif card.target_page is not None:
            lines = self.targets()
        elif card.file_item is not None:
            lines = self.files(card.file_item)
        else:
            lines = self.items()
        if card.notice:
            lines.append(html.escape(card.notice))
        card.controls = self.revision, tuple(self.actions)
        return "\n".join(lines), self.markup if self.actions else None

    def items(self) -> list[str]:
        card = self.card
        entries = card.entries()
        items, card.page, pages = _page(list(card.items.values()), card.page, _PAGE_SIZE)
        total, invalid, duplicates = card.counts
        lines = [
            "<b>磁力批量下载</b>",
            f"已选 {len(card.selected)}/{total} 项 · 第 {card.page + 1}/{pages} 页",
            f"目标：{html.escape(_name(card.target.get('label'), 72, '请选择可用目标' if card.targets else '暂无可用目标'))}",
        ]
        if invalid or duplicates:
            lines.append(f"无效 {invalid} 条 · 重复 {duplicates} 条")
        lines.append("")
        show_directories = (
            card.target.get("target") in {"guangya", "both"} and "nsfw_source_id" not in card.target
            and len({item["directory"] for item in card.items.values() if item.get("directory")}) > 1
        )
        for item in items:
            item_id = item["id"]
            chosen = item_id in card.selected
            reason = card.blocked(item)
            fields = [f"#{item_id} {html.escape(_title(item))}"]
            version = _name(item.get("version_label"), 58, "") if item["group"] else ""
            for value in (item.get("episode_label"), version or item.get("quality")):
                label = _name(value, 58, "")
                if label:
                    fields.append(html.escape(label))
            if item["in_library"]:
                if reason != "已归档":
                    fields.append("已归档")
            elif any(entry.get("archived_video_index") is not None for entry in item["files"]):
                fields.append("部分视频已归档")
            if not version and item["group"] and item["recommended"]:
                fields.append("推荐版本")
            if item.get("size"):
                fields.append(_format_size(item["size"]))
            if show_directories and item.get("directory"):
                fields.append(f"目录 {html.escape(_name(item['directory'], 64))}")
            if reason:
                fields.append(html.escape(reason))
                if request_id := item.get("request_id"):
                    fields.append(f"请求 #{request_id}")
            elif item["files"]:
                fields.append(f"{len(card.chosen_files(item_id))} 个文件")
                mark = "✓" if chosen else "□"
                short = _name(version, 26, _title(item, 18))
                self.row((f"#{item_id} {mark} {short}", "select", item_id), (f"#{item_id} 选文件", "files", item_id))
            else:
                fields.append("未取得文件清单")
                label = "取消整包" if chosen else "选整包"
                self.row((f"#{item_id} {label}", "select", item_id))
            lines.append(" · ".join(fields))
        self.nav(card.page, pages, "page")
        self.row(
            ("✓ 排除已归档" if card.exclude_archived else "排除已归档", "archives", 0),
            ("✓ 允许多版本" if card.multiple_versions else "允许多版本", "versions", 0),
        )
        if card.targets:
            self.row(("切换下载目标", "targets", 0))
        if entries:
            self.row((f"确认提交 {len(entries)} 项", "submit", 0), ("取消", "cancel", 0))
        else:
            self.row(("取消", "cancel", 0))
        lines.extend(("", "当前只包含可重试的未受理项，请核对后重新确认。" if card.retrying else _APPEND))
        return lines

    def files(self, item_id: int) -> list[str]:
        card = self.card
        item = card.items[item_id]
        files, card.file_page, pages = _page(item["files"], card.file_page, _FILE_PAGE_SIZE)
        selected = card.chosen_files(item_id)
        lines = [
            "<b>选择下载文件</b>",
            f"#{item_id} {html.escape(_title(item))}",
            f"已选 {len(selected)}/{len(item['files'])} 个 · 第 {card.file_page + 1}/{pages} 页",
            "",
        ]
        for entry in files:
            index = entry["index"]
            name = _name(entry["name"], 115)
            label = f"{index} {name} · {_format_size(entry['size'])}"
            if (archived_video := entry.get("archived_video_index")) is not None:
                label += " · 已归档" if archived_video == index else " · 对应视频已归档"
            if entry["locked"]:
                reason = sanitize_public_text(entry.get("exclude_reason"), limit=60) or "不可选择"
                label += f" · {reason}"
            elif card.file_allowed(entry):
                mark = "✓" if index in selected else "□"
                short_name = _name(PurePosixPath(name.replace("\\", "/")).name, 32)
                self.row((f"{mark} {index} {short_name}", "file", index))
            lines.append(html.escape(label))
        self.nav(card.file_page, pages, "file_page")
        self.row(("仅视频默认", "video", 0), ("返回批次", "items", 0))
        return lines

    def targets(self) -> list[str]:
        card = self.card
        choices, card.target_page, pages = _page(list(enumerate(card.targets)), card.target_page or 0, _FILE_PAGE_SIZE)
        for index, option in choices:
            label = _name(option["label"], 72, "下载目标")
            if index == card.target_index:
                label = f"✓ {label}"
            self.row((label, "target", index))
        self.nav(card.target_page, pages, "target_page")
        self.row(("返回批次", "items", 0))
        return ["<b>选择下载目标</b>", "此批次使用同一个下载目标。"]

    def receipt(self, result: dict) -> list[str]:
        card = self.card
        rows, card.page, pages = _page(result["items"], card.page, _PAGE_SIZE)
        lines = [
            "<b>磁力批次提交回执</b>",
            f"全部受理 {result['submitted']} · 未全部受理 {result['failed']} · 跳过 {result['skipped']}",
            f"第 {card.page + 1}/{pages} 页",
            "",
        ]
        for row in rows:
            item_id = row["id"]
            item = card.items.get(item_id, {})
            parts = [f"#{item_id} {_title(item)}"]
            parts.extend(label for text in (item.get("episode_label"), item.get("version_label")) if (label := _name(text, 58, "")))
            parts.append(_RESULT_LABELS.get(row["status"], "待核对"))
            if request_id := row.get("request_id"):
                parts.append(f"请求 #{request_id}")
            if message := sanitize_public_text(row.get("message"), limit=100):
                parts.append(message)
            lines.append(html.escape(" · ".join(parts)))
        self.nav(card.page, pages, "page")
        if _retryable_ids(result):
            self.row(("重新预览可重试项", "retry", 0))
        return lines


class BatchCards:
    """一次注册持有的短期卡片。仅后台任务编辑卡片或调用下载业务。"""

    def __init__(self, bot: Any, types: Any, reply):
        self.bot = bot
        self.types = types
        self.reply = reply
        self._lock = threading.Lock()
        self._cards: dict[tuple[str, int], _Card] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        for key, card in list(self._cards.items()):
            if card.expires_at <= now:
                del self._cards[key]

    def _lookup(self, message: Any, owner: str) -> _Card | None:
        key = _message_key(message)
        if key is None:
            return None
        with self._lock:
            self._prune()
            card = self._cards.get(key)
            return card if card is not None and card.owner == owner else None

    def intake(self, msg: Any, owner: str, intent: str, text: str, *, on_chat, document=False) -> None:
        card = None
        message = msg
        if intent == "append":
            message = getattr(msg, "reply_to_message", None)
            card = self._lookup(message, owner)
            if card is None or card.closed or card.receipt is not None or card.retrying:
                self.reply(self.bot, msg, f"未找到可追加的原批次。{_APPEND}")
                return
        key = _message_key(message)
        if key is None:
            self.reply(self.bot, msg, _STALE)
            return
        if EXECUTOR.submit(self._preview, msg, owner, intent, text, on_chat, document, card, message_key=key) is None:
            self.reply(self.bot, msg, "磁力批次正在处理或服务正忙，请稍后重试。")

    def _read_document(self, document: Any) -> str:
        if (getattr(document, "file_size", None) or 0) > _MAX_TEXT_BYTES:
            raise ValueError(f".txt 文件过大，每次最多可导入 {MAX_TEXT} 字符")
        info = self.bot.get_file(document.file_id)
        if (getattr(info, "file_size", None) or 0) > _MAX_TEXT_BYTES:
            raise ValueError(f".txt 文件过大，每次最多可导入 {MAX_TEXT} 字符")
        data = self.bot.download_file(info.file_path)
        if len(data) > _MAX_TEXT_BYTES:
            raise ValueError(f".txt 文件过大，每次最多可导入 {MAX_TEXT} 字符")
        encoding = "utf-16" if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
        try:
            text = data.decode(encoding)
        except UnicodeError as exc:
            raise ValueError("请将 .txt 保存为 UTF-8 后重新发送") from exc
        if "\x00" in text:
            raise ValueError(".txt 含有非文本内容，请另存为 UTF-8 后重新发送")
        return text

    def _preview(self, msg: Any, owner: str, intent: str, text: str, on_chat, document: bool, card: _Card | None) -> None:
        from app.modules import magnet_batch

        with self._lock:
            self._prune()
            if any(current.owner == owner and msg.message_id in current.source_ids for current in self._cards.values()):
                return
        if card is not None and (
            self._lookup(card.message, owner) is not card or card.closed or card.receipt is not None or card.retrying
        ):
            self.reply(self.bot, msg, _STALE)
            return
        send_typing(self.bot, msg.chat.id, message_thread_id=getattr(msg, "message_thread_id", None))
        try:
            if document:
                text = "\n".join(filter(None, (text.strip(), self._read_document(msg.document))))
                if "magnet:?" not in text.casefold():
                    raise ValueError(".txt 中未找到磁力链接，请检查文件内容")
            text = text.strip()
            combined = f"{card.input_text}\n{text}" if card else text
            if not text or len(combined) > MAX_TEXT:
                raise ValueError(f"请发送含磁力且不超过 {MAX_TEXT} 字符的文本")
            snapshot = magnet_batch.preview(
                text, owner=owner, automatic=intent == "automatic", append_to=card.token if card else "",
            )
        except ValueError as exc:
            notice = sanitize_public_text(str(exc), limit=240) or "磁力预览未生成，请检查文本后重试。"
            self.reply(self.bot, msg, html.escape(notice))
            return
        except Exception as exc:
            logger.warning("Telegram 批量磁力预览失败 type=%s", type(exc).__name__)
            self.reply(self.bot, msg, "暂时无法预览磁力，请稍后重试。")
            return
        if snapshot.get("chat"):
            on_chat(msg, text if document else None)
            return
        if card is not None:
            card.install(snapshot, retain=True)
            card.input_text = combined
            card.source_ids.add(msg.message_id)
            card.notice = "已更新此批次，请核对选择后提交。"
            self._edit(card)
            return
        card = _Card(owner)
        card.install(snapshot)
        card.input_text = text
        card.source_ids.add(msg.message_id)
        body, markup = _View(card, self.types).render()
        card.message = self.reply(self.bot, msg, body, reply_markup=markup, parse_mode="HTML")
        key = _message_key(card.message)
        if key is not None and key[0] == str(msg.chat.id):
            with self._lock:
                self._prune()
                while len(self._cards) >= _MAX_CARDS:
                    del self._cards[next(iter(self._cards))]
                self._cards[key] = card

    def callback(self, call: Any, owner: str) -> None:
        message = getattr(call, "message", None)
        card = self._lookup(message, owner)
        key = _message_key(message)
        revision, _, command = str(call.data)[len(CALLBACK_PREFIX):].partition(":")
        if card is None or key is None or not re.fullmatch(r"[0-9]{1,3}", command):
            self.bot.answer_callback_query(call.id, _STALE, show_alert=True)
            return
        active_revision, actions = card.controls
        index = int(command)
        live = revision == active_revision and index < len(actions)
        if not live and not card.edit_failed:
            self.bot.answer_callback_query(call.id, "按钮已更新，请使用卡片当前显示的按钮。")
            return
        if EXECUTOR.submit(self._perform, card, revision, index, control=True, message_key=key) is None:
            self.bot.answer_callback_query(call.id, "批次正在处理，请稍后再试。")
            return
        self.bot.answer_callback_query(call.id, _CALLBACK_NOTICES.get(actions[index][0]) if live else None)

    def _edit(self, card: _Card) -> None:
        body, markup = _View(card, self.types).render()
        message = card.message
        result, _ = call_telegram_edit(
            lambda: self.bot.edit_message_text(
                body, message.chat.id, message.message_id, parse_mode="HTML", reply_markup=markup,
            ),
            message_id=message.message_id,
        )
        card.edit_failed = not result.ok
        if not result.ok:
            logger.info("Telegram 磁力批次卡更新失败 %s", telegram_error_summary(result))

    def _perform(self, card: _Card, revision: str, command: int) -> None:
        if self._lookup(card.message, card.owner) is not card:
            return
        active_revision, actions = card.controls
        if revision != active_revision or command >= len(actions):
            if card.edit_failed:
                self._edit(card)
            return
        action, value = actions[command]
        card.notice = ""
        try:
            self._update(card, action, value)
        except ValueError as exc:
            card.notice = sanitize_public_text(str(exc), limit=240) or "操作未完成，请核对后重试。"
        except Exception as exc:
            logger.warning("Telegram 磁力批次操作失败 action=%s type=%s", action, type(exc).__name__)
            if action == "submit":
                card.closed = "提交结果未知，请先在下载中心核对受理情况。"
                card.input_text = ""
            else:
                card.notice = "暂时无法处理，请稍后重试。"
        self._edit(card)

    def _update(self, card: _Card, action: str, value: int) -> None:
        from app.modules import magnet_batch

        if action == "submit":
            items = card.entries()
            if not items:
                raise ValueError("请先选择要提交的磁力和文件")
            card.receipt = magnet_batch.submit(
                card.token, owner=card.owner, target=card.target["target"], items=items,
                nsfw_source_id=card.target.get("nsfw_source_id"),
            )
            if not _retryable_ids(card.receipt):
                card.input_text = ""
            card.expires_at = time.monotonic() + _CARD_TTL
            card.page = 0
        elif action == "retry":
            assert card.receipt is not None
            retryable = _retryable_ids(card.receipt)
            snapshot = magnet_batch.preview(card.input_text, owner=card.owner, automatic=False)
            rows = [item for item in snapshot["items"] if item["id"] in retryable]
            if len(rows) != len(retryable):
                magnet_batch.cancel(snapshot["token"], owner=card.owner)
                raise ValueError("本次预览的资源与回执不一致，请在下载中心核对失败项。")
            card.install({**snapshot, "items": rows, "total": len(rows), "invalid": 0, "duplicates": 0}, retain=True, retry=True)
            card.notice = (
                "已重新解析。若文件清单有变化或需要整包，请重新选择。"
                if card.target else "原下载目标已不可用，请选择下载目标后重新确认。"
            )
        elif action == "cancel":
            magnet_batch.cancel(card.token, owner=card.owner)
            card.closed = "已取消此批次。"
            card.input_text = ""
        elif action == "page":
            card.page = value
        elif action == "items":
            card.file_item = card.target_page = None
        elif action == "targets" or action == "target_page":
            card.target_page = value
        elif action == "target":
            card.target_index, card.target_page = value, None
            card.update_choices()
        elif action == "archives":
            card.exclude_archived = not card.exclude_archived
            card.update_choices()
        elif action == "versions":
            card.multiple_versions = not card.multiple_versions
            card.update_choices()
        elif action == "files":
            card.file_item, card.file_page = value, 0
        elif action == "file_page":
            card.file_page = value
        elif action in {"file", "video"}:
            self._select_file(card, action, value)
        elif action == "select":
            item = card.items[value]
            if value in card.selected:
                card.selected.remove(value)
            elif not card.blocked(item):
                if item["files"] and not card.chosen_files(value):
                    card.file_item, card.file_page = value, 0
                else:
                    card.choose(value)

    @staticmethod
    def _select_file(card: _Card, action: str, value: int) -> None:
        item_id = card.file_item
        if item_id is None or card.blocked(card.items[item_id]):
            return
        item = card.items[item_id]
        if action == "video":
            card.files[item_id] = _video_files(item)
        elif any(entry["index"] == value and card.file_allowed(entry) for entry in item["files"]):
            card.files[item_id].symmetric_difference_update({value})
        else:
            return
        card.choose(item_id)
