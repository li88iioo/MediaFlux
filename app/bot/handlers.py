"""TG Bot 命令处理。

命令：
- /start          开始/帮助
- /sync_gy        完整扫描并校准光鸭云盘 STRM
- /organize       选择整理光鸭云盘、本地下载或全部
- /gylogin        管理员私聊扫码登录光鸭
- /rss            列出 RSS 订阅项
- /rss_refresh <id>  刷新指定订阅并返回新条目数
- /rss_dl <entry_id>  下载指定条目

启动条件：配置 TG_BOT_TOKEN。未配置则不启动，仅日志提示。
"""

from __future__ import annotations

import hmac
import html
import logging
import threading
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.repositories.download_requests import download_display_title

if TYPE_CHECKING:
    from telebot import TeleBot

    from app.indexers.downloads import DownloadRoute, _DirectDispatchOptions, _DownloadDestination
    from app.modules.local_media_models import LocalMediaSource

from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.repositories import rss as rss_repo
from app.agent.owner_routes import normalize_delivery_route
from app.bot import guangya_qr
from app.bot.progress import TelegramProgress, organize_summary_delivery, send_typing
from app.bot.telegram_compat import call_telegram_edit, telegram_error_summary
from app.config import get, get_bool
from app.logger import get_logger, log_throttled
from app.modules.strm_notifications import sync_notice_lines
from app.notifier import (
    NotificationEvent,
    get_bot,
    render_event,
    send_event_result,
    telegram_edit_fallback_allowed,
)

logger = get_logger(__name__)


_bot: TeleBot | None = None
_bot_thread: threading.Thread | None = None
_bot_thread_stop: threading.Event | None = None
_registered_bot_id: int | None = None
_command_menu_bot_id: int | None = None
_command_menu_refresh_thread: threading.Thread | None = None
_command_menu_refresh_lock = threading.Lock()
_command_menu_refresh_requested = threading.Event()
_progress_recovery_thread: threading.Thread | None = None
_progress_recovery_stop: threading.Event | None = None
_lifecycle_lock = threading.RLock()
_lifecycle_control_lock = threading.RLock()
_bot_reload_pending = False
# 整理与同步共用锁，保证串行
_task_lock = threading.Lock()
_sync_running = False
_organize_running = False
_local_organize_running = False
_ORGANIZE_LABELS = {"guangya": "光鸭整理", "local": "本地下载整理", "all": "全部整理"}
_ORGANIZE_CALLBACK_PREFIX = "tgc:o:"
_ORGANIZE_LOGIN_CALLBACK_PREFIX = "tgc:l:"
_ORGANIZE_ADMISSION_UNKNOWN = "未能确认任务已接纳，请先用 /status 核对，再重新发送 /organize。"
_organize_login_check_lock = threading.Lock()


def _organize_group_progress(task_state: dict) -> tuple[int, int, str, str]:
    """读取组级进度投影，返回 (当前序号, 总数, 组名, 阶段)。"""
    progress = (
        task_state.get("group_progress") if isinstance(task_state, dict) else None
    )
    if not isinstance(progress, dict):
        return 0, 0, "", ""
    try:
        index = max(0, int(progress.get("current_index") or 0))
        total = max(0, int(progress.get("total") or 0))
    except (TypeError, ValueError):
        return 0, 0, "", ""
    return (
        index,
        total,
        str(progress.get("current_group") or ""),
        str(progress.get("current_stage_label") or ""),
    )


def _organize_group_progress_line(task_state: dict) -> str:
    """按媒体目录聚合展示进度，避免按文件刷屏。"""
    index, total, name, stage = _organize_group_progress(task_state)
    if not total:
        return ""
    parts = [f"媒体目录：{index}/{total}"]
    if name:
        parts.append(html.escape(name))
    if stage:
        parts.append(html.escape(stage))
    return " · ".join(parts)


def _organize_task_active() -> bool:
    try:
        from app.modules.organize_tasks import get_organize_manager

        return get_organize_manager().task_status().get("status") in {
            "running",
            "stopping",
        }
    except Exception as exc:
        logger.warning("读取整理任务互斥状态失败 type=%s", type(exc).__name__)
        return True


def _authorized(chat_id) -> bool:
    configured = get("TG_CHAT_ID", "").strip()
    return bool(configured) and hmac.compare_digest(str(chat_id), configured)


def _configuration_complete() -> bool:
    return bool(get("TG_BOT_TOKEN", "").strip() and get("TG_CHAT_ID", "").strip())


def _send_rejection(bot, msg_or_call, text: str) -> None:
    try:
        if getattr(msg_or_call, "id", None):
            bot.answer_callback_query(msg_or_call.id, text, show_alert=True)
        else:
            _reply_to_source(bot, msg_or_call, text)
    except Exception as exc:
        logger.info("Telegram 拒绝提示未送达 type=%s", type(exc).__name__)


def _reject_unauthorized(bot, msg_or_call) -> bool:
    chat = getattr(getattr(msg_or_call, "message", None), "chat", None) or getattr(
        msg_or_call, "chat", None
    )
    chat_id = getattr(chat, "id", "")
    if _authorized(chat_id):
        return False
    logger.warning(f"拒绝未授权 Telegram 会话: {chat_id}")
    _send_rejection(bot, msg_or_call, "未授权会话")
    return True


def _reject_group_user(bot, msg_or_call, *, action: str, text: str) -> bool:
    """群组中额外要求用户白名单，私聊保持会话级授权。"""
    if _reject_unauthorized(bot, msg_or_call):
        return True
    chat_id, user_id = _telegram_identity(msg_or_call)
    if not chat_id.startswith("-"):
        return False
    from app.bot.agent_adapter import telegram_user_is_allowed

    if telegram_user_is_allowed(user_id):
        return False
    logger.warning("拒绝未授权 Telegram 群组%s: chat=%s user=%s", action, chat_id, user_id)
    _send_rejection(bot, msg_or_call, text)
    return True


def _reject_unauthorized_group_write(bot, msg_or_call) -> bool:
    return _reject_group_user(bot, msg_or_call, action="写操作", text="你无权在此群组执行该操作")


def _reject_unauthorized_resource_search(bot, msg_or_call) -> bool:
    return _reject_group_user(bot, msg_or_call, action="资源搜索", text="你无权在此群组使用资源搜索")


def _configured_organize_sources() -> list[dict[str, str]]:
    """读取 Web 整理页的多源配置，，仅接受正式多源配置。"""
    from app.modules.organize_sources import normalize_organize_sources

    sources, error = normalize_organize_sources(
        get("GY_ORGANIZE_SOURCE_DIRS", ""),
    )
    if error:
        logger.warning("读取光鸭整理来源失败: %s", error)
    return sources


def _pending_download_input(row):
    from app.modules.download_dispatcher import DownloadInput

    data = dict(row)
    return DownloadInput(
        kind=str(data.get("kind") or ""),
        title=str(data.get("title") or ""),
        source_value=str(data.get("source_value") or ""),
        torrent_data=data.get("torrent_data"),
        content_type=str(data.get("content_type") or ""),
    )


def _download_target_picker_view(
    telebot,
    *,
    request_id: int,
    item,
    title: str,
    chat_id: str,
    user_id: str,
    message_thread_id: object = None,
    notice: str = "",
):
    from app.modules.telegram_write_confirmations import (
        get_telegram_write_confirmation_store,
    )
    from app.indexers.downloads import (
        download_target_options,
        download_target_readiness,
        download_target_readiness_error,
    )

    def choice(option: dict[str, Any]):
        value: dict[str, object] = {
            "request_id": request_id, "target": option["target"], "target_revision": option["target_revision"],
        }
        if "nsfw_source_id" in option:
            value["nsfw_source_id"] = option["nsfw_source_id"]
        if "gy_target_dir" in option:
            value["gy_target_dir"] = option["gy_target_dir"]
        return option["label"], "confirm", value

    backends = download_target_readiness("both")
    options = download_target_options(item, backends)
    ordinary = [choice(option) for option in options[:2] if option["ready"]]
    rows = [ordinary] if ordinary else []
    rows.extend([choice(option)] for option in options[2:] if option["ready"])
    rows.append([("取消", "cancel", {"request_id": request_id})])

    action_ids = get_telegram_write_confirmation_store().create_group(
        chat_id=chat_id,
        user_id=user_id,
        operation="download_request",
        actions=[(decision, value) for row in rows for _label, decision, value in row],
        message_thread_id=message_thread_id,
    )
    keyboard = telebot.types.InlineKeyboardMarkup(row_width=2)
    action_iter = iter(action_ids)
    for row in rows:
        keyboard.add(*[
            telebot.types.InlineKeyboardButton(label, callback_data=f"tgc:{next(action_iter)}")
            for label, _decision, _value in row
        ])
    lines = ["<b>选择下载目标</b>", f"任务: {html.escape(title or '未命名任务')}"]
    unavailable = download_target_readiness_error("both", backends)
    for message in dict.fromkeys((notice, unavailable)):
        if message:
            lines.append(html.escape(message))
    if backends.get("guangya") and any(option.get("nsfw_source_id") == "" for option in options):
        if "未配置 NSFW" not in notice:
            lines.append("未配置 NSFW 整理来源")
    return "\n".join(lines), keyboard


def _configured_local_organize_sources() -> list[LocalMediaSource]:
    """返回可执行移动入库的本地来源；显式整理不依赖 qB 自动接管开关。"""
    sources = []
    try:
        for source in local_media_repo.list_local_media_sources(owner="admin"):
            if str(getattr(source, "mode", "move")) == "preview_only":
                continue
            if not local_media_repo.list_local_library_targets(source.id, owner="admin"):
                continue
            sources.append(source)
    except Exception as exc:
        logger.warning("读取本地整理来源失败 type=%s", type(exc).__name__)
    return sources


def _organize_scope_markup(
    telebot, *, chat_id: str, user_id: str, cloud: bool, local: bool,
    message_thread_id: object = None,
):
    """生成会话绑定的一次性整理范围选择按钮。"""
    from app.modules.telegram_write_confirmations import (
        get_telegram_write_confirmation_store,
    )

    choices: list[tuple[str, str, dict[str, str]]] = []
    if cloud:
        choices.append(("光鸭云盘", "confirm", {"scope": "guangya"}))
    if local:
        choices.append(("本地下载", "confirm", {"scope": "local"}))
    if cloud and local:
        choices.append(("全部整理", "confirm", {"scope": "all"}))
    choices.append(("取消", "cancel", {}))
    action_ids = get_telegram_write_confirmation_store().create_group(
        chat_id=chat_id,
        user_id=user_id,
        operation="organize",
        actions=[(decision, value) for _label, decision, value in choices],
        message_thread_id=message_thread_id,
    )
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        *[
            telebot.types.InlineKeyboardButton(label, callback_data=f"{_ORGANIZE_CALLBACK_PREFIX}{action_id}")
            for (label, _decision, _value), action_id in zip(choices, action_ids)
        ]
    )
    return markup


_SHARE_PAGE_SIZE = 8
_SHARE_DIR_PAGE_SIZE = 8


def _telegram_identity(message_or_call) -> tuple[str, str]:
    message = getattr(message_or_call, "message", None) or message_or_call
    chat = getattr(message, "chat", None)
    user = getattr(message_or_call, "from_user", None) or getattr(
        message, "from_user", None
    )
    return str(getattr(chat, "id", "")), str(getattr(user, "id", ""))


def _telegram_thread_id(source) -> int | None:
    message = getattr(source, "message", None) or source
    try:
        thread_id = int(getattr(message, "message_thread_id", None) or 0)
    except (TypeError, ValueError):
        return None
    return thread_id if thread_id > 0 else None


def _reply_to_source(bot, source, text: str, **kwargs):
    """回复命令、链接及异步入口消息时显式保留原 Telegram topic。"""
    message = getattr(source, "message", None) or source
    thread_id = _telegram_thread_id(message)
    if thread_id is not None:
        kwargs.setdefault("message_thread_id", thread_id)
    return bot.reply_to(message, text, **kwargs)


_RESOURCE_PAGE_SIZE = 5
_RESOURCE_TITLE_LIMIT = 72
_RESOURCE_BUTTON_TITLE_LIMIT = 34
_RESOURCE_TARGET_TITLE_LIMIT = 180


def _resource_action_button(
    telebot,
    store,
    session_id: str,
    chat_id: str,
    user_id: str,
    text: str,
    kind: str,
    value=None,
):
    action_id = store.create_action(session_id, chat_id, user_id, kind, value)
    return telebot.types.InlineKeyboardButton(text, callback_data=f"mrs:{action_id}")


def _write_confirmation_markup(
    telebot, *, chat_id: str, user_id: str, operation: str, value: dict,
    message_thread_id: object = None,
):
    from app.modules.telegram_write_confirmations import (
        get_telegram_write_confirmation_store,
    )

    confirm_id, cancel_id = get_telegram_write_confirmation_store().create_pair(
        chat_id=chat_id,
        user_id=user_id,
        operation=operation,
        value=value,
        message_thread_id=message_thread_id,
    )
    markup = telebot.types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        telebot.types.InlineKeyboardButton(
            "确认执行", callback_data=f"tgc:{confirm_id}"
        ),
        telebot.types.InlineKeyboardButton("取消", callback_data=f"tgc:{cancel_id}"),
    )
    return markup


def _edit_write_confirmation_message(
    bot, message, title: str, detail: str = "", *, reply_markup=None,
    fallback_to_topic: bool = False,
) -> bool:
    """原位替换命令确认卡及其一次性按钮。"""
    edit = getattr(bot, "edit_message_text", None)
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    message_id = getattr(message, "message_id", None)
    text = f"<b>{html.escape(title)}</b>"
    if detail:
        text += f"\n{html.escape(detail)}"
    if callable(edit) and chat_id is not None and message_id is not None:
        result, _ = call_telegram_edit(
            lambda: edit(text, chat_id, message_id, parse_mode="HTML", reply_markup=reply_markup),
            message_id=message_id,
        )
        if result.ok:
            return True
        logger.info("Telegram 确认卡状态更新失败 %s", telegram_error_summary(result))
        clear_markup = getattr(bot, "edit_message_reply_markup", None)
        if reply_markup is None and callable(clear_markup) and not result.outcome_unknown:
            try:
                clear_markup(chat_id, message_id, reply_markup=None)
            except Exception as exc:
                logger.info("Telegram 确认卡按钮清除失败 type=%s", type(exc).__name__)
        if not telegram_edit_fallback_allowed(result):
            return False
    if not fallback_to_topic or chat_id is None:
        return False
    if reply_markup is not None:
        # 检查票据绑定原消息，降级提示只携带重新发起的指引。
        text += "\n连接恢复后，请重新发送 /organize。"
    try:
        send = getattr(bot, "send_message", None)
        if callable(send):
            thread_id = _telegram_thread_id(message)
            topic = {"message_thread_id": thread_id} if thread_id is not None else {}
            send(chat_id, text, parse_mode="HTML", **topic)
        else:
            _reply_to_source(bot, message, text, parse_mode="HTML")
        return True
    except Exception as exc:
        logger.info("Telegram 整理提示未送达 type=%s", type(exc).__name__)
        return False


def _answer_callback_notice(bot, call, text=None, *, show_alert: bool = False) -> None:
    """按钮应答独立于已受理操作和正式回执。"""
    try:
        if show_alert:
            bot.answer_callback_query(call.id, text, show_alert=True)
        elif text is None:
            bot.answer_callback_query(call.id)
        else:
            bot.answer_callback_query(call.id, text)
    except Exception as exc:
        logger.info("Telegram 按钮应答未送达 (%s)", type(exc).__name__)


def _show_organize_login_check(bot, telebot, source, user_id: str, detail: str) -> None:
    from app.modules.telegram_write_confirmations import get_telegram_write_confirmation_store

    markup = None
    generation = ""
    try:
        target = {"message_id": source.message_id}
        choices = [("重新检查", "confirm", target), ("取消", "cancel", target)]
        generation = guangya_qr.card_generation(bot, source.chat, user_id)
        if generation:
            choices.insert(0, ("扫码登录", "qr", {**target, "generation": generation}))
        action_ids = get_telegram_write_confirmation_store().create_group(
            chat_id=source.chat.id,
            user_id=user_id,
            operation="organize_login_check",
            actions=[(decision, value) for _label, decision, value in choices],
            message_thread_id=_telegram_thread_id(source),
            scope="organize_login_check",
        )
        markup = telebot.types.InlineKeyboardMarkup(row_width=2)
        markup.add(*[
            telebot.types.InlineKeyboardButton(label, callback_data=f"{_ORGANIZE_LOGIN_CALLBACK_PREFIX}{action_id}")
            for (label, _decision, _value), action_id in zip(choices, action_ids)
        ])
    except Exception as exc:
        logger.warning("生成 Telegram 光鸭登录检查按钮失败 type=%s", type(exc).__name__)
        detail += "\n登录恢复后，请重新发送 /organize。"
    if generation:
        detail += f"\n{guangya_qr.ACCOUNT_NOTICE} 也可发送 /gylogin。"
    else:
        detail += "\n请在 Web 的光鸭云盘页面登录。"
    _edit_write_confirmation_message(
        bot, source, "光鸭整理未启动", detail, reply_markup=markup, fallback_to_topic=True,
    )


def _request_guangya_qr(bot, telebot, source, *, generation: str | None = None) -> None:
    card = getattr(source, "message", None)

    def receipt(title: str, detail: str) -> None:
        if card is not None:
            _edit_write_confirmation_message(bot, card, title, detail, fallback_to_topic=True)
        else:
            _reply_to_source(bot, source, f"<b>{html.escape(title)}</b>\n{html.escape(detail)}")

    notice = guangya_qr.begin(
        bot, telebot, source, thread_id=_telegram_thread_id(source), receipt=receipt,
        expected_generation=generation,
    )
    if notice:
        _send_rejection(bot, source, notice)
    elif card is not None:
        bot.answer_callback_query(source.id, "正在申请光鸭二维码")


def _handle_organize_login_check(bot, telebot, call, user_id: str, decision: str) -> None:
    if decision == "cancel":
        _edit_write_confirmation_message(bot, call.message, "已取消光鸭登录检查", fallback_to_topic=True)
        bot.answer_callback_query(call.id, "已取消登录检查")
        return

    if not _organize_login_check_lock.acquire(blocking=False):
        notice = "已有连接检查正在进行，请稍后重新检查。"
        bot.answer_callback_query(call.id, notice)
        _show_organize_login_check(bot, telebot, call.message, user_id, notice)
        return
    try:
        bot.answer_callback_query(call.id, "正在检查光鸭连接")
        _edit_write_confirmation_message(bot, call.message, "正在检查光鸭连接…")
        threading.Thread(
            target=_probe_organize_login,
            args=(bot, telebot, call.message, user_id),
            name="tg-organize-login-check",
            daemon=True,
        ).start()
    except Exception as exc:
        _organize_login_check_lock.release()
        logger.warning("Telegram 光鸭连接检查启动失败 type=%s", type(exc).__name__)
        _show_organize_login_check(bot, telebot, call.message, user_id, "暂时无法启动连接检查，请稍后重试。")


def _probe_organize_login(bot, telebot, source, user_id: str) -> None:
    from app.clients.guangya import (
        GuangYaClient, GuangYaLoginRequired, close_guangya_client, guangya_login_required,
    )

    client = None
    connected = False
    detail = GuangYaLoginRequired.public_message
    try:
        client = GuangYaClient()
        connected = client.probe_connection()
    except Exception as exc:
        if not guangya_login_required(exc):
            logger.warning("Telegram 光鸭连接复查失败 type=%s", type(exc).__name__)
            detail = "暂时无法核实光鸭连接，请稍后重新检查。"
    finally:
        close_guangya_client(client)
        _organize_login_check_lock.release()
    if connected:
        _edit_write_confirmation_message(
            bot, source, "光鸭连接已恢复", "请重新发送 /organize 并选择「光鸭云盘」。",
            fallback_to_topic=True,
        )
    else:
        _show_organize_login_check(bot, telebot, source, user_id, detail)


def _resource_plain_text(value, *, fallback: str = "") -> str:
    """把站点文本还原为适合 Telegram 的单行纯文本。"""
    text = html.unescape(str(value or fallback))
    return " ".join(text.split())


def _truncate_resource_text(value, limit: int, *, fallback: str = "") -> str:
    text = _resource_plain_text(value, fallback=fallback)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _resource_item_meta(item: dict, *, include_site: bool = True) -> str:
    parts = []
    if include_site:
        parts.append(
            _resource_plain_text(
                item.get("site_name") or item.get("site_id"), fallback="未知站点"
            )
        )
    if item.get("size_text"):
        parts.append(_resource_plain_text(item["size_text"]))
    if item.get("seeders") is not None:
        parts.append(f"做种 {int(item['seeders'])}")
    published = _resource_plain_text(item.get("published_at"))
    if published:
        parts.append(published[:10])
    return " · ".join(parts)


def _resource_search_view(
    telebot,
    session_id: str,
    *,
    chat_id: str,
    user_id: str,
    site_id: str = "",
    page: int = 0,
    store=None,
):
    from app.modules.telegram_resource_search import get_telegram_resource_search_store

    store = store or get_telegram_resource_search_store()
    snapshot = store.snapshot(session_id, chat_id, user_id)
    all_items = list(snapshot["items"])
    selected_site = (site_id or "")
    items = [
        item
        for item in all_items
        if not selected_site or str(item.get("site_id") or "") == selected_site
    ]
    pages = max(1, (len(items) + _RESOURCE_PAGE_SIZE - 1) // _RESOURCE_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * _RESOURCE_PAGE_SIZE
    visible = items[start : start + _RESOURCE_PAGE_SIZE]

    site_names = {
        str(site.get("site_id") or ""): str(
            site.get("site_name") or site.get("site_id") or ""
        )
        for site in snapshot["sites"]
    }
    scope_name = (
        site_names.get(selected_site, "全部站点") if selected_site else "全部站点"
    )
    query = html.escape(_resource_plain_text(snapshot["query"], fallback="未命名媒体"))
    scope = html.escape(_resource_plain_text(scope_name, fallback="全部站点"))
    lines = [
        "<b>🔎 媒体资源搜索</b>",
        f"<b>{query}</b> · {scope} · {len(items)} 项",
    ]
    if any(site.get("truncated_count", 0) for site in snapshot["sites"]
           if not selected_site or site.get("site_id") == selected_site):
        lines.append("部分来源达到候选上限，可细化片名、年份或季集后重搜；不代表已穷尽资源。")
    if visible:
        lines.append("")
        for offset, item in enumerate(visible, start=start + 1):
            title = html.escape(
                _truncate_resource_text(
                    item.get("title"), _RESOURCE_TITLE_LIMIT, fallback="未命名资源"
                )
            )
            lines.append(f"<b>{offset}. {title}</b>")
            lines.append(html.escape(_resource_item_meta(item, include_site=False)))
    else:
        uncertain = any(
            site.get("status") in {"partial", "searching", "error"}
            for site in snapshot["sites"]
            if not selected_site or site.get("site_id") == selected_site
        )
        lines.extend(["", "本轮未找到匹配资源，部分来源未完成检索。" if uncertain else "当前站点没有匹配资源。"])

    failures = [
        site for site in snapshot["sites"] if str(site.get("status") or "") in {"error", "partial"}
    ]
    if visible and snapshot.get("partial") and not failures:
        lines.extend(["", "已保留可用结果，部分来源未完成检索。"])
    if failures:
        lines.append("")
        lines.append("<b>站点状态</b>")
        for site in failures:
            name = html.escape(
                str(site.get("site_name") or site.get("site_id") or "站点")
            )
            reason = html.escape(str(site.get("message") or "检索失败"))
            lines.append(f"{name}：{reason}")

    markup = telebot.types.InlineKeyboardMarkup(row_width=3)
    source_buttons = [
        _resource_action_button(
            telebot,
            store,
            session_id,
            chat_id,
            user_id,
            f"{'✓ ' if not selected_site else ''}全部 {len(all_items)}",
            "view",
            {"site_id": "", "page": 0},
        )
    ]
    for site in snapshot["sites"]:
        sid = str(site.get("site_id") or "")
        if not sid:
            continue
        suffix = (
            " !" if site.get("status") == "error" else f" {int(site.get('count') or 0)}"
        )
        label = f"{'✓ ' if sid == selected_site else ''}{site.get('site_name') or sid}{suffix}"
        source_buttons.append(
            _resource_action_button(
                telebot,
                store,
                session_id,
                chat_id,
                user_id,
                label[:32],
                "view",
                {"site_id": sid, "page": 0},
            )
        )
    markup.add(*source_buttons)

    for offset, item in enumerate(visible, start=start + 1):
        compact = _truncate_resource_text(
            item.get("title"), _RESOURCE_BUTTON_TITLE_LIMIT, fallback="未命名资源"
        )
        markup.add(
            _resource_action_button(
                telebot,
                store,
                session_id,
                chat_id,
                user_id,
                f"{offset}. {compact}",
                "item",
                {
                    "result_id": str(item.get("result_id") or ""),
                    "site_id": selected_site,
                    "page": page,
                },
            )
        )
    nav = []
    if page > 0:
        nav.append(
            _resource_action_button(
                telebot,
                store,
                session_id,
                chat_id,
                user_id,
                "上一页",
                "view",
                {"site_id": selected_site, "page": page - 1},
            )
        )
    if page + 1 < pages:
        nav.append(
            _resource_action_button(
                telebot,
                store,
                session_id,
                chat_id,
                user_id,
                "下一页",
                "view",
                {"site_id": selected_site, "page": page + 1},
            )
        )
    if nav:
        markup.add(*nav)
    if pages > 1:
        lines[1] += f" · 第 {page + 1}/{pages} 页"
    return "\n".join(lines), markup


def _resource_download_labels(item: dict, route: DownloadRoute) -> tuple[dict[str, str], str]:
    from app.indexers.downloads import download_target_labels, indexer_download_destination
    from app.indexers.errors import IndexerValidationError

    try:
        destination = indexer_download_destination(item, "guangya", route=route)
    except IndexerValidationError as exc:
        return {"qb": "qBittorrent"}, exc.public_message
    rules = route.cloud_rules
    name = destination.get("gy_target_name")
    if name:
        return download_target_labels(name), ""
    notice = ""
    if rules and rules.secondary_enabled and rules.secondary_dir_id and rules.secondary_keywords:
        notice = f"匹配分流关键词时将保存到光鸭·{rules.secondary_dir_name or '分流目录'}。"
    return download_target_labels(rules.target_dir_name if rules else None), notice


def _resource_target_view(
    telebot,
    session_id: str,
    result_id: str,
    *,
    chat_id: str,
    user_id: str,
    site_id: str = "",
    page: int = 0,
    store=None,
):
    from app.modules.telegram_resource_search import get_telegram_resource_search_store

    store = store or get_telegram_resource_search_store()
    snapshot = store.snapshot(session_id, chat_id, user_id)
    item = next(
        (item for item in snapshot["items"] if item.get("result_id") == result_id), None
    )
    if item is None:
        raise ValueError("资源结果已失效")
    title = html.escape(
        _truncate_resource_text(
            item.get("title"), _RESOURCE_TARGET_TITLE_LIMIT, fallback="未命名资源"
        )
    )
    text = f"<b>选择下载目标</b>\n{title}\n{html.escape(_resource_item_meta(item))}"
    markup = telebot.types.InlineKeyboardMarkup(row_width=3)
    from app.indexers.downloads import capture_download_route

    route = capture_download_route("both")
    labels, notice = _resource_download_labels(item, route)
    if notice:
        text += "\n" + html.escape(notice)
    for target, label in labels.items():
        markup.add(
            _resource_action_button(
                telebot,
                store,
                session_id,
                chat_id,
                user_id,
                label,
                "download",
                {"result_id": result_id, "target": target, "target_revision": route.revision(target)},
            )
        )
    markup.add(
        _resource_action_button(
            telebot,
            store,
            session_id,
            chat_id,
            user_id,
            "返回资源列表",
            "view",
            {"site_id": site_id, "page": page},
        )
    )
    return text, markup


def _share_action_button(
    telebot,
    store,
    preview_id: str,
    chat_id: str,
    user_id: str,
    text: str,
    action: str,
    value=None,
):
    action_id = store.create_action(preview_id, chat_id, user_id, action, value)
    return telebot.types.InlineKeyboardButton(text, callback_data=f"gys:{action_id}")


def _share_selection_view(
    telebot,
    preview_id: str,
    *,
    chat_id: str,
    user_id: str = "",
    page: int = 0,
    store=None,
):
    """构建分享文件分页视图；callback 只携带 opaque action ID。"""
    from app.modules.share_transfer import get_share_transfer_store

    store = store or get_share_transfer_store()
    snapshot = store.begin_actions(preview_id, chat_id, user_id)
    files = list(snapshot["files"])
    pages = max(1, (len(files) + _SHARE_PAGE_SIZE - 1) // _SHARE_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * _SHARE_PAGE_SIZE
    selected = set(snapshot["selected_ids"])
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    for item in files[start : start + _SHARE_PAGE_SIZE]:
        marker = "[x]" if item["id"] in selected else "[ ]"
        kind = "目录" if item.get("is_dir") else "文件"
        label = f"{marker} {kind}: {str(item['name'])[:42]}"
        markup.add(
            _share_action_button(
                telebot,
                store,
                preview_id,
                chat_id,
                user_id,
                label,
                "toggle",
                {"file_id": item["id"], "page": page},
            )
        )
    nav = []
    if page > 0:
        nav.append(
            _share_action_button(
                telebot,
                store,
                preview_id,
                chat_id,
                user_id,
                "上一页",
                "files",
                page - 1,
            )
        )
    if page + 1 < pages:
        nav.append(
            _share_action_button(
                telebot,
                store,
                preview_id,
                chat_id,
                user_id,
                "下一页",
                "files",
                page + 1,
            )
        )
    if nav:
        markup.add(*nav)
    markup.add(
        _share_action_button(
            telebot, store, preview_id, chat_id, user_id, "全选", "all", page
        ),
        _share_action_button(
            telebot, store, preview_id, chat_id, user_id, "全不选", "none", page
        ),
        row_width=2,
    )
    markup.add(
        _share_action_button(
            telebot,
            store,
            preview_id,
            chat_id,
            user_id,
            f"目标目录: {snapshot['target_name']}",
            "target",
            {"parent_id": "0", "parent_name": "根目录", "page": 0, "trail": []},
        )
    )
    markup.add(
        _share_action_button(
            telebot, store, preview_id, chat_id, user_id, "确认转存", "confirm",
            {key: snapshot[key] for key in ("selected_ids", "target_id", "target_name")},
        ),
        _share_action_button(
            telebot, store, preview_id, chat_id, user_id, "取消", "cancel"
        ),
        row_width=2,
    )
    text = (
        "<b>光鸭分享转存</b>\n"
        f"文件页: {page + 1}/{pages}\n"
        f"已选择: {len(selected)} / {len(files)}\n"
        f"目标目录: {html.escape(str(snapshot['target_name']))}\n"
        "选择需要转存的文件或目录后确认。"
    )
    return text, markup


def _share_target_view(
    telebot,
    preview_id: str,
    *,
    chat_id: str,
    user_id: str = "",
    parent_id: str = "0",
    parent_name: str = "根目录",
    page: int = 0,
    trail=None,
    client=None,
    store=None,
):
    """构建光鸭目标目录选择器，目录 ID 仅保存在服务端 action store。"""
    from app.clients.guangya import GuangYaClient, close_guangya_client
    from app.modules.share_transfer import get_share_transfer_store

    store = store or get_share_transfer_store()
    store.snapshot(preview_id, chat_id, user_id)
    owns_client = client is None
    client = client or GuangYaClient()
    try:
        if not client.logged_in:
            raise ValueError("光鸭未登录，请先重新登录")
        directories = [
            item for item in client.list_dir(parent_id or "0") if item.is_dir
        ]
    finally:
        if owns_client:
            close_guangya_client(client)
    store.begin_actions(preview_id, chat_id, user_id)
    pages = max(
        1, (len(directories) + _SHARE_DIR_PAGE_SIZE - 1) // _SHARE_DIR_PAGE_SIZE
    )
    page = max(0, min(page, pages - 1))
    trail = list(trail or [])
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        _share_action_button(
            telebot,
            store,
            preview_id,
            chat_id,
            user_id,
            "选择当前目录",
            "choose_target",
            {
                "target_id": (parent_id or "0"),
                "target_name": (parent_name or "根目录"),
            },
        )
    )
    start = page * _SHARE_DIR_PAGE_SIZE
    for item in directories[start : start + _SHARE_DIR_PAGE_SIZE]:
        markup.add(
            _share_action_button(
                telebot,
                store,
                preview_id,
                chat_id,
                user_id,
                str(item.name)[:48],
                "target",
                {
                    "parent_id": str(item.file_id),
                    "parent_name": str(item.name),
                    "page": 0,
                    "trail": trail
                    + [
                        {
                            "id": (parent_id or "0"),
                            "name": (parent_name or "根目录"),
                        }
                    ],
                },
            )
        )
    nav = []
    if page > 0:
        nav.append(
            _share_action_button(
                telebot,
                store,
                preview_id,
                chat_id,
                user_id,
                "上一页",
                "target",
                {
                    "parent_id": parent_id,
                    "parent_name": parent_name,
                    "page": page - 1,
                    "trail": trail,
                },
            )
        )
    if page + 1 < pages:
        nav.append(
            _share_action_button(
                telebot,
                store,
                preview_id,
                chat_id,
                user_id,
                "下一页",
                "target",
                {
                    "parent_id": parent_id,
                    "parent_name": parent_name,
                    "page": page + 1,
                    "trail": trail,
                },
            )
        )
    if nav:
        markup.add(*nav)
    if trail:
        previous = trail[-1]
        markup.add(
            _share_action_button(
                telebot,
                store,
                preview_id,
                chat_id,
                user_id,
                "上级目录",
                "target",
                {
                    "parent_id": previous["id"],
                    "parent_name": previous["name"],
                    "page": 0,
                    "trail": trail[:-1],
                },
            )
        )
    markup.add(
        _share_action_button(
            telebot,
            store,
            preview_id,
            chat_id,
            user_id,
            "返回文件选择",
            "files",
            0,
        )
    )
    text = (
        "<b>选择目标目录</b>\n"
        f"目标目录: {html.escape(parent_name or '根目录')}\n"
        f"目录页: {page + 1}/{pages}"
    )
    return text, markup


def _recover_stale_progress_until_delivered(
    bot,
    telebot_module,
    stop_event: threading.Event,
    *,
    operation_ids: tuple[str, ...],
    delays: tuple[float, ...] = (2.0, 8.0, 30.0, 120.0, 300.0),
    resource_search_view: Callable[[], tuple[str, Any] | None] | None = None,
) -> int:
    """持续重试调用方已指定的进度回执。"""
    from app.bot.progress import (
        pending_stale_operation_count,
        recover_stale_operations,
    )

    if not operation_ids:
        return 0
    total_recovered = 0
    attempt = 0
    while not stop_event.is_set():
        options: dict[str, Any] = {"operation_ids": operation_ids}
        if resource_search_view is not None:
            options["resource_search_view"] = resource_search_view
        total_recovered += recover_stale_operations(bot, telebot_module, **options)
        pending = pending_stale_operation_count(operation_ids)
        if pending == 0:
            break
        delay = delays[min(attempt, len(delays) - 1)] if delays else 30.0
        attempt += 1
        logger.info(
            "Telegram 中断任务仍有 %s 项未收尾，%.0f 秒后继续重试",
            pending if pending >= 0 else "未知",
            delay,
        )
        if stop_event.wait(max(0.1, float(delay))):
            break
    return total_recovered


def _start_progress_recovery_for(
    progress: TelegramProgress,
    *,
    resource_search_view: Callable[[], tuple[str, Any] | None] | None = None,
) -> None:
    """交接单条已经停止前台更新的进度，随本代 Bot 一起退出。"""
    threading.Thread(
        target=_recover_stale_progress_until_delivered,
        args=(progress.bot, progress.telebot, _progress_recovery_stop or threading.Event()),
        kwargs={"operation_ids": (progress.operation_id,), "resource_search_view": resource_search_view},
        name="tg-progress-terminal-recovery", daemon=True,
    ).start()


def init_bot(stop_event: threading.Event | None = None):
    """初始化并注册共享 Bot。Token/Chat ID 不完整时保持停用。"""
    global _bot, _registered_bot_id, _progress_recovery_thread, _progress_recovery_stop
    with _lifecycle_lock:
        if stop_event is not None and stop_event.is_set():
            return None
        if not _configuration_complete():
            logger.warning("Telegram 配置不完整，Bot polling 不启动")
            _bot = None
            return None
        bot = get_bot()
        if bot is None:
            logger.warning("未配置 TG_BOT_TOKEN，Bot polling 不启动")
            _bot = None
            return None
        if _registered_bot_id != id(bot):
            try:
                import telebot

                _register_commands(bot, telebot)
                from app.bot.progress import pending_stale_operation_ids

                # 必须在 init_bot 返回、polling 开始接收新任务前同步截取快照。
                # 每代恢复线程持有独立停止事件，避免旧线程在重启清理事件后复活。
                operation_ids = pending_stale_operation_ids()
                previous_recovery_stop = _progress_recovery_stop
                if previous_recovery_stop is not None:
                    previous_recovery_stop.set()
                recovery_stop = threading.Event()
                _progress_recovery_stop = recovery_stop

                if operation_ids:

                    def recover_progress() -> None:
                        recovered = _recover_stale_progress_until_delivered(
                            bot,
                            telebot,
                            recovery_stop,
                            operation_ids=operation_ids,
                        )
                        if recovered:
                            logger.info("已收尾 %s 个中断的 Telegram 长任务", recovered)

                    _progress_recovery_thread = threading.Thread(
                        target=recover_progress,
                        name="tg-progress-recovery",
                        daemon=True,
                    )
                    _progress_recovery_thread.start()
                else:
                    _progress_recovery_thread = None
                _registered_bot_id = id(bot)
            except Exception as exc:
                logger.error("TG Bot 命令注册失败 type=%s", type(exc).__name__)
                return None
        _bot = bot
        logger.info("TG Bot 已初始化")
        return bot


def _maintenance_task_busy() -> bool:
    """统一判断会与光鸭、本地整理或 STRM 同步互斥的后台任务。"""
    return (
        _sync_running
        or _organize_running
        or _local_organize_running
        or _organize_task_active()
    )


def _start_sync_gy(bot, telebot, source_message) -> bool:
    """在确认回调后启动 STRM 同步，并保证启动失败不会泄漏互斥锁。"""
    global _sync_running
    if _maintenance_task_busy():
        _reply_to_source(bot,source_message, "已有整理或同步任务在执行，请稍后再试")
        return False
    if not _task_lock.acquire(blocking=False):
        _reply_to_source(bot,source_message, "任务队列占用中，请稍后")
        return False
    _sync_running = True
    progress = None
    sync_label = "光鸭 STRM 完整同步"
    try:
        progress = TelegramProgress(
            bot,
            telebot,
            source_message.chat.id,
            sync_label,
            source_message=source_message,
            timeout_seconds=4 * 60 * 60,
        ).begin("<b>正在完整同步光鸭 STRM</b>\n正在并发扫描全部云端目录并比对本地索引…")
        threading.Thread(
            target=_do_sync,
            args=(source_message.chat.id, progress, "full"),
            name="tg-sync-gy",
            daemon=False,
        ).start()
        return True
    except Exception as exc:
        logger.warning("Telegram STRM 同步启动失败 type=%s", type(exc).__name__)
        if progress is not None:
            progress.finish(f"<b>{sync_label}启动失败</b>\n任务未启动，请稍后重试。")
        else:
            _reply_to_source(bot,source_message, f"{sync_label}未能启动，请稍后重试")
        _sync_running = False
        _task_lock.release()
        return False


def _start_organize(bot, telebot, source_message, scope: str, user_id: str) -> bool:
    """三种范围共用当前配置校验、互斥准入和确认卡收尾。"""
    global _organize_running, _local_organize_running
    label = _ORGANIZE_LABELS[scope]
    cloud = scope in {"guangya", "all"}
    local = scope in {"local", "all"}

    def reject(detail: str) -> bool:
        _edit_write_confirmation_message(
            bot, source_message, f"{label}未启动", detail, fallback_to_topic=True,
        )
        return False

    sources = _configured_organize_sources() if cloud else []
    dst = get("GY_ORGANIZE_TARGET_DIR", "").strip() if cloud else ""
    if (cloud and (not sources or dst in {"", "0"})) or (local and not _configured_local_organize_sources()):
        return reject({
            "guangya": "未配置整理源目录或目标目录\n请在控制台「网盘整理」页选择至少一个源目录和归档目标目录。",
            "local": "没有可整理的本地来源\n请先配置本地下载路径和至少一个媒体库归档目标。",
            "all": "全部整理配置不完整\n请同时配置光鸭整理来源/目标，以及本地下载来源/媒体库目标。",
        }[scope])
    if _maintenance_task_busy():
        return reject("已有整理或同步任务在执行，请稍后再试")
    if not _task_lock.acquire(blocking=False):
        return reject("任务队列占用中，请稍后")

    _organize_running, _local_organize_running = cloud, local
    try:
        chat_id = source_message.chat.id
        progress = TelegramProgress(
            bot, telebot, chat_id, label, source_message=source_message,
            timeout_seconds=(8 if scope == "all" else 4) * 60 * 60,
            message_thread_id=_telegram_thread_id(source_message),
        )
        if cloud:
            worker = threading.Thread(
                target=_do_organize_all if local else _do_organize,
                args=(chat_id, sources, dst, progress, user_id),
                name="tg-organize-all" if local else "tg-organize-gy", daemon=True,
            )
        else:
            worker = threading.Thread(
                target=_do_organize_local, args=(chat_id, progress), name="tg-organize-local", daemon=True,
            )
        worker.start()
        return True
    except Exception as exc:
        logger.warning("Telegram %s启动失败 type=%s", label, type(exc).__name__)
        _organize_running = _local_organize_running = False
        _task_lock.release()
        return reject("创建后台任务失败，请重新发送 /organize。")


def _telegram_agent_available() -> bool:
    from app.agent.feature_gate import is_agent_enabled

    return is_agent_enabled() and get_bool("TG_AGENT_ENABLED", False)


def _command_menu_specs() -> list[tuple[str, str]]:
    commands = [
        ("organize", "整理光鸭云盘或本地媒体"),
        ("sync_gy", "同步光鸭云盘STRM"),
        ("media_search", "搜索媒体资源"),
        ("rss", "查看RSS订阅"),
        ("rss_refresh", "刷新RSS订阅"),
        ("rss_dl", "下载RSS条目"),
    ]
    chat_id = get("TG_CHAT_ID", "").strip()
    if chat_id.isascii() and chat_id.isdecimal() and not chat_id.startswith("0"):
        commands.insert(1, ("gylogin", "管理员私聊扫码登录光鸭"))
    commands.append(("agent", "管理 Media Agent"))
    if _telegram_agent_available():
        commands.extend(
            [
                ("agent_plan", "查看或重发当前冻结计划"),
                ("agent_task", "查看任务并恢复已保存进度"),
                ("agent_reset", "重置 Agent 会话"),
                ("model", "选择当前会话模型"),
                ("stop", "停止当前会话任务"),
            ]
        )
    commands.extend(
        [
            ("topic", "设置私聊话题会话隔离"),
            ("status", "查看运行状态"),
            ("help", "查看使用帮助"),
            ("start", "开始"),
        ]
    )
    return commands


def _set_command_menu(bot, telebot) -> bool:
    global _command_menu_bot_id
    try:
        bot.set_my_commands(
            [
                telebot.types.BotCommand(command, description)
                for command, description in _command_menu_specs()
            ]
        )
    except Exception as exc:
        if _command_menu_bot_id == id(bot):
            _command_menu_bot_id = None
        logger.warning("设置命令菜单失败 type=%s", type(exc).__name__)
        return False
    _command_menu_bot_id = id(bot)
    return True


def _refresh_command_menu_worker() -> None:
    global _command_menu_refresh_thread
    rerun = False
    try:
        while True:
            _command_menu_refresh_requested.clear()
            bot = _bot
            if bot is not None:
                import telebot

                for attempt, delay in enumerate((0.0, 1.0, 3.0), start=1):
                    if delay and _command_menu_refresh_requested.wait(delay):
                        break
                    if _set_command_menu(bot, telebot):
                        break
                    if attempt < 3:
                        logger.info(
                            "Telegram 命令菜单将在后台重试 attempt=%s", attempt + 1
                        )
            with _command_menu_refresh_lock:
                if _command_menu_refresh_requested.is_set():
                    continue
                _command_menu_refresh_thread = None
                return
    except Exception as exc:
        logger.warning("刷新 Telegram 命令菜单失败 type=%s", type(exc).__name__)
    finally:
        with _command_menu_refresh_lock:
            if _command_menu_refresh_thread is threading.current_thread():
                _command_menu_refresh_thread = None
            rerun = _command_menu_refresh_requested.is_set()
        if rerun:
            request_command_menu_refresh()


def request_command_menu_refresh() -> bool:
    """后台刷新命令菜单，避免配置保存等待 Telegram 网络请求。"""
    global _command_menu_refresh_thread
    _command_menu_refresh_requested.set()
    with _command_menu_refresh_lock:
        if (
            _command_menu_refresh_thread is not None
            and _command_menu_refresh_thread.is_alive()
        ):
            return False
        thread = threading.Thread(
            target=_refresh_command_menu_worker,
            name="telegram-command-menu-refresh",
            daemon=True,
        )
        _command_menu_refresh_thread = thread
        thread.start()
        return True


def _ensure_command_menu(bot) -> bool:
    if _command_menu_bot_id == id(bot):
        return True
    import telebot

    return _set_command_menu(bot, telebot)


def _register_commands(bot, telebot):
    from app.bot import magnet_batch
    from app.bot.agent_adapter import AGENT_EXECUTOR, telegram_agent_access
    from app.bot.agent_attachments import receive_agent_torrent

    if not AGENT_EXECUTOR.start():
        raise RuntimeError("上一代 Telegram Agent 任务尚未结束")
    if not magnet_batch.EXECUTOR.start():
        raise RuntimeError("上一代 Telegram 磁力批次尚未结束")
    magnet_cards = magnet_batch.BatchCards(bot, telebot.types, _reply_to_source)

    def submit_agent(function, *args, source, control=False):
        message = getattr(source, "message", None)
        message_key = (str(message.chat.id), int(message.message_id)) if message is not None else None
        if AGENT_EXECUTOR.submit(function, *args, control=control, message_key=message_key) is not None:
            return
        notice = "Media Agent 正忙或正在停止，请稍后重试。"
        if getattr(source, "message", None) is not None:
            bot.answer_callback_query(source.id, notice, show_alert=True)
        else:
            _reply_to_source(bot,source, notice)

    def require_auth(handler):
        def wrapped(msg, *args, **kwargs):
            if _reject_unauthorized(bot, msg):
                return None
            return handler(msg, *args, **kwargs)

        return wrapped

    def require_write_auth(handler):
        def wrapped(msg, *args, **kwargs):
            if _reject_unauthorized_group_write(bot, msg):
                return None
            return handler(msg, *args, **kwargs)

        return wrapped

    def send_agent_text(msg, instruction=None):
        from app.bot.agent_adapter import handle_agent_message

        handler = handle_agent_message if instruction is None else partial(handle_agent_message, instruction=instruction)
        submit_agent(handler, bot, telebot, msg, source=msg)

    def magnet_owner(source):
        try:
            return magnet_batch.batch_owner(*_telegram_identity(source), _telegram_thread_id(source))
        except ValueError:
            _send_rejection(bot, source, "无法确认当前 Telegram 身份")
            return None

    def topic_platform_capabilities():
        try:
            me = bot.get_me()
        except Exception as exc:
            logger.info("读取 Telegram 私聊话题能力失败 type=%s", type(exc).__name__)
            return None, None
        if isinstance(me, dict):
            return me.get("has_topics_enabled"), me.get("allows_users_to_create_topics")
        return (
            getattr(me, "has_topics_enabled", None),
            getattr(me, "allows_users_to_create_topics", None),
        )

    def topic_menu_text(enabled: bool, has_topics: object, allows_users: object) -> str:
        app_state = "开启" if enabled else "关闭"
        if has_topics is True:
            platform_state = "已满足 BotFather 私聊话题前置条件"
        elif has_topics is False:
            platform_state = "未开启：需先在 BotFather 中启用私聊话题"
        else:
            platform_state = "无法确认：请检查 BotFather 私聊话题设置"
        user_state = (
            "允许用户创建/删除话题"
            if allows_users is True
            else "用户创建/删除话题权限未开启"
            if allows_users is False
            else "用户创建/删除话题权限未知"
        )
        return (
            "<b>私聊话题模式</b>\n"
            f"应用会话隔离：{app_state}\n"
            f"Telegram 平台：{platform_state}\n"
            f"平台话题权限：{user_state}\n\n"
            "此开关控制 MediaFlux 是否为每个私聊话题保留独立会话。回复始终发回原话题。"
            "平台话题能力由 BotFather 管理。"
        )

    def topic_menu_markup():
        markup = telebot.types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            telebot.types.InlineKeyboardButton("开启应用隔离", callback_data="tgt:on"),
            telebot.types.InlineKeyboardButton("关闭应用隔离", callback_data="tgt:off"),
        )
        return markup

    @bot.message_handler(commands=["topic"])
    @require_auth
    def cmd_topic(msg):
        chat = getattr(msg, "chat", None)
        if getattr(chat, "type", "") != "private":
            _reply_to_source(bot, msg, "/topic 仅支持 Bot 私聊，不支持群组。")
            return
        from app.bot.agent_adapter import telegram_agent_owner
        from app.modules.telegram_topic_routing import (
            set_topic_mode,
            topic_mode_enabled,
        )

        chat_id, user_id = _telegram_identity(msg)
        owner = telegram_agent_owner(chat_id, user_id)
        parts = str(getattr(msg, "text", "") or "").split()
        action = parts[1].casefold() if len(parts) > 1 else ""
        if action not in {"", "on", "off"} or len(parts) > 2:
            _reply_to_source(bot, msg, "用法：/topic、/topic on 或 /topic off")
            return
        has_topics, allows_users = topic_platform_capabilities()
        if action == "on":
            if has_topics is not True:
                _reply_to_source(
                    bot,
                    msg,
                    "尚未开启应用话题隔离。请先在 BotFather 为此 Bot 启用私聊话题；"
                    "MediaFlux 不能代替 BotFather 切换平台能力。",
                )
                return
            set_topic_mode(owner, True)
        elif action == "off":
            set_topic_mode(owner, False)
        _reply_to_source(
            bot,
            msg,
            topic_menu_text(topic_mode_enabled(owner), has_topics, allows_users),
            parse_mode="HTML",
            reply_markup=topic_menu_markup(),
        )

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("tgt:")
    )
    def choose_topic_mode(call):
        if _reject_unauthorized(bot, call):
            return
        message = getattr(call, "message", None)
        if message is None or getattr(getattr(message, "chat", None), "type", "") != "private":
            bot.answer_callback_query(call.id, "仅支持 Bot 私聊话题", show_alert=True)
            return
        from app.bot.agent_adapter import telegram_agent_owner
        from app.modules.telegram_topic_routing import set_topic_mode

        chat_id, user_id = _telegram_identity(call)
        owner = telegram_agent_owner(chat_id, user_id)
        action = str(getattr(call, "data", "")).partition(":")[2]
        has_topics, _ = topic_platform_capabilities()
        if action == "on" and has_topics is not True:
            bot.answer_callback_query(
                call.id,
                "请先在 BotFather 启用私聊话题；应用不能切换平台能力",
                show_alert=True,
            )
            return
        if action not in {"on", "off"}:
            bot.answer_callback_query(call.id, "按钮已失效", show_alert=True)
            return

        result = "私聊话题隔离已开启" if action == "on" else "私聊话题隔离已关闭"
        try:
            set_topic_mode(owner, action == "on")
        except Exception as exc:  # noqa: BLE001 - report persistence failures truthfully
            logger.warning(
                "切换 Telegram 私聊话题隔离失败 type=%s", type(exc).__name__
            )
            bot.answer_callback_query(
                call.id, "切换失败，请稍后重试", show_alert=True
            )
            return

        try:
            edited = bot.edit_message_text(
                result,
                message.chat.id,
                message.message_id,
                reply_markup=telebot.types.InlineKeyboardMarkup(),
            )
            if edited is False:
                raise RuntimeError("Telegram 未确认编辑私聊话题消息")
        except Exception as exc:  # noqa: BLE001 - SDK/network failures vary
            logger.warning(
                "更新 Telegram 私聊话题结果消息失败 type=%s", type(exc).__name__
            )
            bot.answer_callback_query(
                call.id,
                "设置已保存，但按钮消息更新失败；请发送 /topic 核对当前状态",
                show_alert=True,
            )
            return

        bot.answer_callback_query(call.id, result)

    @bot.message_handler(commands=["model"])
    @require_auth
    def cmd_model(msg):
        from app.bot.agent_adapter import handle_agent_model_command

        submit_agent(
            handle_agent_model_command,
            bot,
            msg,
            telebot,
            source=msg,
            control=True,
        )

    @bot.message_handler(commands=["stop"])
    @require_auth
    def cmd_stop(msg):
        from app.bot.agent_adapter import handle_agent_stop

        submit_agent(handle_agent_stop, bot, msg, source=msg, control=True)

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("tgm:")
    )
    def choose_model(call):
        if _reject_unauthorized(bot, call):
            return
        from app.bot.agent_adapter import handle_agent_model_callback

        submit_agent(
            handle_agent_model_callback,
            bot,
            call,
            telebot,
            source=call,
            control=True,
        )

    @bot.message_handler(commands=["help"])
    @bot.message_handler(commands=["start"])
    @require_auth
    def cmd_start(msg):
        sections = [
            "<b>MediaFlux Bot</b>\n\n"
            "发送磁力、ED2K、HTTP(S) 链接或 .torrent 文件，"
            "可单独下载到光鸭或 qBittorrent，也可同时下载到光鸭默认目录和 qBittorrent。\n"
            "多条磁力可一起粘贴或存为 .txt，批量选集后统一确认。单条磁力需要选集时，用「选文件」开头粘贴链接。",
            "<b>资源搜索</b>\n"
            "/media_search 片名 — 搜索媒体资源\n"
            "/媒体搜索 片名 — 搜索媒体资源",
            "<b>整理与同步</b>\n"
            "/sync_gy — 完整扫描并校准光鸭 STRM\n"
            "/organize — 选择整理光鸭云盘、本地下载或全部",
            "<b>RSS 订阅</b>\n"
            "/rss — 查看订阅\n"
            "/rss_refresh ID — 刷新订阅\n"
            "/rss_dl ID — 下载条目",
        ]
        _chat_id, user_id = _telegram_identity(msg)
        if guangya_qr.card_generation(bot, msg.chat, user_id):
            sections.append("<b>光鸭登录</b>\n/gylogin — 在管理员私聊扫码登录光鸭")
        agent_lines = [
            "<b>Media Agent</b>",
            "/agent — 查看状态并开启或关闭 Agent",
        ]
        if _telegram_agent_available():
            agent_lines.append("/agent_plan — 查看、重发原冻结计划和完整分页详情")
            agent_lines.append("/agent_task — 查看任务及预算，明确选择从已保存进度继续")
            agent_lines.append("/agent_reset — 重置 Agent 会话")
            agent_lines.append("/model — 查看并选择当前会话模型")
            agent_lines.append("/stop — 请求停止当前会话任务")
        sections.append("\n".join(agent_lines))
        sections.append(
            "<b>私聊话题</b>\n/topic — 查看或切换应用话题会话隔离；"
            "平台能力需先在 BotFather 启用。\n"
            "论坛群组按话题独立保存 Agent 对话和模型；/stop 只停止当前话题的会话。"
        )
        sections.append("<b>运行状态</b>\n/status — 查看整理、同步与待处理状态")
        _reply_to_source(bot,msg, "\n\n".join(sections))

    @bot.message_handler(commands=["status"])
    @require_auth
    def cmd_status(msg):
        try:
            from app.modules.organize_tasks import get_organize_manager
            from app.modules.scheduler import STRM_SCAN_PROGRESS_LABELS, get_scheduler

            organize = get_organize_manager().task_status()
            organize_status = str(organize.get("status") or "idle")
            organize_label = {
                "running": "整理中",
                "stopping": "正在停止",
                "completed": "最近任务已完成",
                "partial": "最近任务部分完成",
                "failed": "最近任务失败",
                "stopped": "最近任务已停止",
                "idle": "空闲",
            }.get(organize_status, organize_status)
            current = str(organize.get("current_source") or "").strip()
            pending = download_requests_repo.count_download_requests_requiring_attention()
            sync_progress = get_scheduler().active_progress()
            sync_label = "运行中" if sync_progress or _sync_running else "空闲"
            if sync_progress.get("stage") == "scan" and "scan_pages" in sync_progress:
                phase = sync_progress.get("detail")
                if phase not in STRM_SCAN_PROGRESS_LABELS:
                    phase = "扫描云端目录"
                sync_label += f" · {phase} · 已读 {sync_progress['scan_pages']:,} 页"
            lines = [
                "<b>MediaFlux 运行状态</b>",
                f"光鸭整理：{html.escape(organize_label)}",
                f"本地整理：{'运行中' if _local_organize_running else '空闲'}",
                f"STRM 同步：{sync_label}",
                f"下载待处理：{pending} 项",
            ]
            if current:
                lines.insert(2, f"当前目录：{html.escape(current)}")
            group_line = _organize_group_progress_line(organize)
            if group_line:
                lines.insert(3 if current else 2, group_line)
            _reply_to_source(bot,msg, "\n".join(lines))
        except Exception as exc:
            logger.warning("Telegram 状态查询失败 type=%s", type(exc).__name__)
            _reply_to_source(bot,msg, "状态读取失败，请稍后重试")

    @bot.message_handler(commands=["agent"])
    @require_auth
    def cmd_agent(msg):
        from app.bot.agent_adapter import handle_agent_guide

        handle_agent_guide(bot, msg, telebot)

    @bot.message_handler(commands=["agent_reset"])
    @require_auth
    def cmd_agent_reset(msg):
        from app.bot.agent_adapter import handle_agent_reset

        submit_agent(handle_agent_reset, bot, msg, source=msg, control=True)

    @bot.message_handler(commands=["agent_plan"])
    @require_auth
    def cmd_agent_plan(msg):
        from app.bot.agent_delivery import handle_agent_plan

        submit_agent(handle_agent_plan, bot, msg, telebot, source=msg, control=True)

    @bot.message_handler(commands=["agent_task"])
    @require_auth
    def cmd_agent_task(msg):
        from app.bot.agent_recovery import handle_agent_task

        submit_agent(handle_agent_task, bot, msg, telebot, source=msg, control=True)

    def matches_command(msg, command: str) -> bool:
        text = str(getattr(msg, "text", "") or "").strip()
        if not text:
            return False
        token = text.split(maxsplit=1)[0].split("@", 1)[0].casefold()
        return token == f"/{command.casefold()}"

    def start_resource_search(msg):
        text = str(getattr(msg, "text", "") or "").strip()
        query = (
            text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        )
        if not query:
            _reply_to_source(bot,
                msg,
                "<b>请输入要搜索的媒体名称</b>\n"
                "例如：/media_search 光阴之外\n"
                "也可以发送：/媒体搜索 光阴之外\n\n"
                "搜索完成后，可直接回复“下载第 2 个”。",
            )
            return
        progress = TelegramProgress(
            bot,
            telebot,
            msg.chat.id,
            f"资源搜索：{query}",
            source_message=msg,
            timeout_seconds=150,
        ).begin(
            f"<b>正在搜索资源</b>\n关键词：{html.escape(query)}\n正在连接已启用的资源站…"
        )
        threading.Thread(
            target=_run_telegram_resource_search,
            args=(bot, msg, telebot, query, progress),
            name="tg-media-search",
            daemon=True,
        ).start()

    @bot.message_handler(commands=["media_search"])
    @bot.message_handler(
        func=lambda msg: matches_command(msg, "media_search"),
        content_types=["text"],
    )
    def cmd_media_search(msg):
        if _reject_unauthorized_resource_search(bot, msg):
            return
        start_resource_search(msg)

    @bot.message_handler(
        func=lambda msg: matches_command(msg, "媒体搜索"),
        content_types=["text"],
    )
    def cmd_media_search_cn(msg):
        if _reject_unauthorized_resource_search(bot, msg):
            return
        start_resource_search(msg)

    @bot.message_handler(commands=["sync_gy"])
    @require_write_auth
    def cmd_sync(msg):
        if _maintenance_task_busy():
            _reply_to_source(bot,msg, "已有整理或同步任务在执行，请稍后再试")
            return
        chat_id, user_id = _telegram_identity(msg)
        markup = _write_confirmation_markup(
            telebot,
            chat_id=chat_id,
            user_id=user_id,
            operation="sync_gy",
            value={},
            message_thread_id=_telegram_thread_id(msg),
        )
        _reply_to_source(bot,
            msg,
            "<b>确认同步光鸭 STRM</b>\n"
            "将按当前并发设置（默认 15 个扫描线程）遍历全部已配置目录、校准 STRM、执行安全清理并按需刷新媒体库。",
            parse_mode="HTML",
            reply_markup=markup,
        )

    @bot.message_handler(commands=["gylogin"])
    def cmd_guangya_login(msg):
        if len(str(getattr(msg, "text", "") or "").split(maxsplit=1)) > 1:
            _reply_to_source(bot, msg, "请直接发送 /gylogin，扫码时无需在 Telegram 输入验证码。")
            return
        _request_guangya_qr(bot, telebot, msg)

    @bot.message_handler(commands=["organize"])
    @require_write_auth
    def cmd_organize_scope(msg):
        if _maintenance_task_busy():
            _reply_to_source(bot,msg, "已有整理或同步任务在执行，请稍后再试")
            return
        cloud_sources = _configured_organize_sources()
        cloud_target = get("GY_ORGANIZE_TARGET_DIR", "").strip()
        cloud_available = bool(cloud_sources and cloud_target and cloud_target != "0")
        local_sources = _configured_local_organize_sources()
        local_available = bool(local_sources)
        if not cloud_available and not local_available:
            _reply_to_source(bot,
                msg,
                "尚未配置可执行的整理来源\n"
                "请先配置光鸭整理目录，或本地下载来源和媒体库目标。",
            )
            return
        chat_id, user_id = _telegram_identity(msg)
        markup = _organize_scope_markup(
            telebot,
            chat_id=chat_id,
            user_id=user_id,
            cloud=cloud_available,
            local=local_available,
            message_thread_id=_telegram_thread_id(msg),
        )
        available = []
        if cloud_available:
            available.append(f"光鸭 {len(cloud_sources)} 个来源")
        if local_available:
            available.append(f"本地 {len(local_sources)} 个来源")
        _reply_to_source(bot,
            msg,
            "<b>选择整理范围</b>\n"
            f"当前可用：{html.escape(' · '.join(available))}\n"
            "本地整理会扫描下载目录中已经存在的媒体；全部整理将先执行光鸭，再执行本地。",
            parse_mode="HTML",
            reply_markup=markup,
        )

    @bot.message_handler(commands=["rss"])
    @require_auth
    def cmd_rss(msg):

        rows = rss_repo.list_rss_subscriptions()
        if not rows:
            _reply_to_source(bot,msg, "暂无 RSS 订阅项\n\n请在控制台「RSS 订阅」页添加订阅源")
            return
        lines = ["<b>RSS 订阅列表</b>\n"]
        for r in rows:
            enabled = "启用" if r["enabled"] else "停用"
            action = "自动下载" if r["action"] == "download" else "手动"
            lines.append(
                f"[{enabled}] <b>#{r['id']} {html.escape(str(r['name']))}</b> [{action}]"
            )
        lines.append("\n/rss_refresh ID - 刷新订阅\n/rss_dl ID - 下载条目")
        _reply_to_source(bot,msg, "\n".join(lines))

    @bot.message_handler(commands=["rss_refresh"])
    @bot.message_handler(
        func=lambda msg: matches_command(msg, "rss_refresh"),
        content_types=["text"],
    )
    @require_write_auth
    def cmd_rss_refresh(msg):
        logger.info("收到 Telegram RSS 刷新命令 chat=%s", getattr(msg.chat, "id", ""))
        parts = str(getattr(msg, "text", "") or "").split()
        if len(parts) < 2:
            rows = rss_repo.list_rss_subscriptions()
            if not rows:
                _reply_to_source(bot,msg, "暂无 RSS 订阅\n请先在控制台「RSS 订阅」页添加订阅源")
                return
            lines = ["<b>请选择要刷新的订阅</b>"]
            for row in rows[:8]:
                state = "启用" if row["enabled"] else "停用"
                lines.append(
                    f"/rss_refresh {int(row['id'])} — "
                    f"{html.escape(str(row['name']))}（{state}）"
                )
            if len(rows) > 8:
                lines.append(f"\n另有 {len(rows) - 8} 个订阅，可发送 /rss 查看完整列表")
            _reply_to_source(bot,msg, "\n".join(lines))
            return
        try:
            sid = int(parts[1])
        except ValueError:
            _reply_to_source(bot,msg, "订阅ID 必须是数字")
            return
        row = rss_repo.get_rss_subscription(sid)
        if row is None:
            _reply_to_source(bot,msg, "未找到该 RSS 订阅，请发送 /rss 查看有效 ID")
            return
        from app.modules.rss import rss_subscription_refresh_revision

        chat_id, user_id = _telegram_identity(msg)
        markup = _write_confirmation_markup(
            telebot,
            chat_id=chat_id,
            user_id=user_id,
            operation="rss_refresh",
            value={
                "subscription_id": sid,
                "expected_revision": rss_subscription_refresh_revision(row),
            },
            message_thread_id=_telegram_thread_id(msg),
        )
        _reply_to_source(bot,
            msg,
            "<b>确认刷新 RSS 订阅</b>\n"
            f"订阅：#{sid} {html.escape(str(row['name'] or '未命名订阅'))}\n"
            "将拉取订阅并写入新条目；此操作本身不会提交下载。",
            reply_markup=markup,
        )

    @bot.message_handler(commands=["rss_dl"])
    @bot.message_handler(
        func=lambda msg: matches_command(msg, "rss_dl"),
        content_types=["text"],
    )
    @require_write_auth
    def cmd_rss_dl(msg):
        logger.info("收到 Telegram RSS 下载命令 chat=%s", getattr(msg.chat, "id", ""))
        parts = str(getattr(msg, "text", "") or "").split()
        if len(parts) < 2:
            rows = rss_repo.list_rss_entries(status="pending", limit=6).items
            if not rows:
                _reply_to_source(bot,
                    msg,
                    "暂无待下载的 RSS 条目\n可先发送 /rss 查看订阅，再刷新对应订阅。",
                )
                return
            lines = ["<b>请选择要下载的条目</b>"]
            for row in rows:
                title = " ".join(str(row["title"] or "未命名条目").split())
                if len(title) > 42:
                    title = title[:41].rstrip() + "…"
                lines.append(f"/rss_dl {int(row['id'])} — {html.escape(title)}")
            lines.append("\n发送上面的命令即可提交下载。")
            _reply_to_source(bot,msg, "\n".join(lines))
            return
        try:
            eid = int(parts[1])
        except ValueError:
            _reply_to_source(bot,msg, "条目ID 必须是数字")
            return
        row = rss_repo.get_rss_entry(eid)
        if row is None:
            _reply_to_source(bot,msg, "未找到该 RSS 条目，请发送 /rss_dl 查看待下载 ID")
            return
        from app.modules import rss_delivery
        from app.modules.rss import rss_entry_delivery
        from app.modules.rss_subscriptions import RSSSubscriptionError

        delivery = rss_entry_delivery(row)
        if delivery["review_required"]:
            _reply_to_source(bot, msg, "RSS 下载结果待核对，请先查看下载中心，勿直接重复提交。")
            return
        if row["status"] == "skipped":
            _reply_to_source(bot, msg, "该条目已跳过，未提交下载。")
            return
        op = "retry" if row["status"] == "failed" or delivery["retryable"] else "download"
        try:
            preview, revision = rss_delivery.prepare(op, {"entry_ids": [eid]})
        except RSSSubscriptionError as exc:
            _reply_to_source(bot, msg, f"RSS 下载未提交：{html.escape(str(exc))}")
            return
        if preview["status"] != "confirmation_required":
            _reply_to_source(bot, msg, html.escape(preview["summary"]))
            return
        target = "qBittorrent" if preview["data"]["target"] == "qbittorrent" else "光鸭"
        title = " ".join(str(row["title"] or "未命名条目").split())
        if len(title) > 80:
            title = title[:79].rstrip() + "…"
        chat_id, user_id = _telegram_identity(msg)
        markup = _write_confirmation_markup(
            telebot,
            chat_id=chat_id,
            user_id=user_id,
            operation="rss_download",
            value={"entry_id": eid, "operation": op, "expected_revision": revision},
            message_thread_id=_telegram_thread_id(msg),
        )
        _reply_to_source(bot,
            msg,
            "<b>确认提交 RSS 下载</b>\n"
            f"条目：#{eid} {html.escape(title)}\n"
            f"目标：{target}\n确认后将{'重试' if op == 'retry' else '提交'}此条目。",
            reply_markup=markup,
        )

    def send_target_picker(
        msg,
        request_id: int,
        title: str,
        item,
        *,
        chat_id: str = "",
        user_id: str = "",
        reissued: bool = False,
    ):
        if not chat_id or not user_id:
            chat_id, user_id = _telegram_identity(msg)
        text, keyboard = _download_target_picker_view(
            telebot,
            request_id=request_id,
            item=item,
            title=title,
            chat_id=chat_id,
            user_id=user_id,
            message_thread_id=_telegram_thread_id(msg),
            notice="原确认已失效，已为你重新生成一次性按钮。" if reissued else "相同链接或种子只会创建一份请求。",
        )
        _reply_to_source(bot, msg, text, reply_markup=keyboard)

    def reissue_pending_picker(msg, request: dict) -> bool:
        if str(request.get("status") or "") != "pending":
            return False
        chat_id, user_id = _telegram_identity(msg)
        row = download_requests_repo.bind_pending_download_request_owner(
            int(request["id"]),
            chat_id=chat_id,
            user_id=user_id,
        )
        if row is None:
            return False
        send_target_picker(
            msg,
            int(row["id"]),
            download_display_title(row),
            _pending_download_input(row),
            chat_id=chat_id,
            user_id=user_id,
            reissued=True,
        )
        return True

    @bot.message_handler(content_types=["document"])
    @require_write_auth
    def receive_document(msg):
        document = msg.document
        filename = str(document.file_name or "")
        extension = Path(filename).suffix.lower()
        mime_type = str(getattr(document, "mime_type", "") or "").partition(";")[0].strip().casefold()
        if extension == ".txt" and mime_type != "application/x-bittorrent":
            owner = magnet_owner(msg)
            if owner:
                intent, text = magnet_batch.text_intent(str(getattr(msg, "caption", "") or ""), document=True)
                magnet_cards.intake(msg, owner, intent, text, on_chat=send_agent_text, document=True)
            return
        if extension != ".torrent":
            _reply_to_source(bot, msg, "请发送 .torrent 种子文件或包含磁力的 .txt 文件")
            return
        caption = str(getattr(msg, "caption", "") or "").strip().split(maxsplit=1)
        if (
            len(caption) == 2
            and caption[0].casefold() == "/agent"
            and telegram_agent_access(*_telegram_identity(msg)) == "allowed"
        ):
            submit_agent(receive_agent_torrent, bot, telebot, msg, caption[1], source=msg)
            return
        try:
            from app.modules.download_dispatcher import (
                create_request,
                torrent_download_input,
            )

            send_typing(
                bot,
                msg.chat.id,
                message_thread_id=getattr(msg, "message_thread_id", None),
            )
            file_info = bot.get_file(document.file_id)
            data = bot.download_file(file_info.file_path)
            item = torrent_download_input(filename, data)
            _chat_id, user_id = _telegram_identity(msg)
            request = create_request(
                item,
                str(msg.chat.id),
                str(msg.message_id),
                user_id=user_id,
            )
            from app.modules.telegram_topic_routing import bind_download_request_thread

            bind_download_request_thread(
                request["id"], _telegram_thread_id(msg), only_if_unbound=True
            )
            if not request["created"]:
                if reissue_pending_picker(msg, request):
                    return
                _reply_to_source(
                    bot,
                    msg,
                    f"该种子已存在，请勿重复提交（请求 #{request['id']}，状态 {request['status']}）",
                )
                return
            send_target_picker(msg, request["id"], item.title, item)
        except ValueError as exc:
            logger.info("Telegram 种子校验失败 type=%s", type(exc).__name__)
            _reply_to_source(bot, msg, f"种子文件无效：{html.escape(str(exc))}")
        except Exception as exc:
            logger.error("Telegram 种子解析失败 type=%s", type(exc).__name__)
            _reply_to_source(bot, msg, "种子文件处理失败，请确认文件完整后重试")

    @bot.message_handler(
        func=lambda msg: (
            bool(getattr(msg, "text", "")) and not msg.text.startswith("/")
        ),
        content_types=["text"],
    )
    @require_auth
    def receive_link(msg):
        if guangya_qr.is_login_reply(bot, msg, thread_id=_telegram_thread_id(msg)):
            _reply_to_source(bot, msg, "请使用光鸭 App 扫码，无需在 Telegram 发送验证码或登录凭据。")
            return
        from app.modules.download_dispatcher import (
            create_request,
            extract_download_url,
            normalize_download_url,
            route_download_url,
        )

        url = extract_download_url(msg.text)
        intent, magnet_text = magnet_batch.text_intent(msg.text, url)
        if intent:
            if not _reject_unauthorized_group_write(bot, msg) and (owner := magnet_owner(msg)):
                magnet_cards.intake(msg, owner, intent, magnet_text, on_chat=send_agent_text)
            return
        if not url:
            send_agent_text(msg)
            return
        try:
            route = route_download_url(url)
            if route == "web":
                send_agent_text(msg)
                return
            if _reject_unauthorized_group_write(bot, msg):
                return
            send_typing(
                bot,
                msg.chat.id,
                message_thread_id=getattr(msg, "message_thread_id", None),
            )
            if route == "guangya_share":
                _inspect_telegram_share(bot, msg, url, telebot)
                return
            item = normalize_download_url(url)
            _chat_id, user_id = _telegram_identity(msg)
            request = create_request(
                item,
                str(msg.chat.id),
                str(msg.message_id),
                user_id=user_id,
            )
            from app.modules.telegram_topic_routing import bind_download_request_thread

            bind_download_request_thread(
                request["id"], _telegram_thread_id(msg), only_if_unbound=True
            )
            if not request["created"]:
                if reissue_pending_picker(msg, request):
                    return
                _reply_to_source(
                    bot,
                    msg,
                    f"该任务已存在，请勿重复提交（请求 #{request['id']}，状态 {request['status']}）",
                )
                return
            send_target_picker(msg, request["id"], item.title, item)
        except ValueError as exc:
            logger.info("Telegram 下载链接校验失败 type=%s", type(exc).__name__)
            _reply_to_source(bot, msg, f"下载链接无效：{html.escape(str(exc))}")
        except Exception as exc:
            logger.warning("Telegram 链接处理失败 (%s)", type(exc).__name__)
            _reply_to_source(bot, msg, "链接处理失败，请检查链接后重试")

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith(magnet_batch.CALLBACK_PREFIX)
    )
    def choose_magnet_batch(call):
        if not _reject_unauthorized_group_write(bot, call) and (owner := magnet_owner(call)):
            magnet_cards.callback(call, owner)

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("tgc:")
    )
    def choose_write_confirmation(call):
        if _reject_unauthorized_group_write(bot, call):
            return
        _handle_write_confirmation_callback(bot, call, telebot)

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith(guangya_qr.CANCEL_PREFIX)
    )
    def cancel_guangya_qr(call):
        notice = guangya_qr.request_cancel(bot, call, thread_id=_telegram_thread_id(call))
        if notice:
            _send_rejection(bot, call, notice)
        else:
            bot.answer_callback_query(call.id, "已请求取消扫码")

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith(("agk:", "agp:"))
    )
    def choose_agent_action(call):
        if _reject_unauthorized(bot, call):
            return
        from app.bot.agent_adapter import (
            handle_agent_callback,
            handle_agent_patrol_callback,
        )

        data = str(call.data)
        patrol = data.startswith("agp:")
        handler = handle_agent_patrol_callback if patrol else handle_agent_callback
        submit_agent(handler, bot, call, telebot, source=call, control=not data.startswith(("agp:", "agk:t:")))

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("gys:")
    )
    def choose_share_transfer(call):
        if _reject_unauthorized_group_write(bot, call):
            return
        _handle_share_callback(bot, call, telebot)

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("orgc:")
    )
    def choose_organize_candidate(call):
        if _reject_unauthorized_group_write(bot, call):
            return
        _handle_organize_confirmation_callback(bot, call)

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("orgb:")
    )
    def choose_organize_batch(call):
        if _reject_unauthorized_group_write(bot, call):
            return
        _handle_organize_batch_callback(bot, call)

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("mrs:")
    )
    def choose_media_resource(call):
        if _reject_unauthorized_resource_search(bot, call):
            return
        _handle_resource_search_callback(bot, call, telebot)

    @bot.callback_query_handler(
        func=lambda call: str(getattr(call, "data", "")).startswith("dl:")
    )
    def choose_download_target(call):
        if _reject_unauthorized_group_write(bot, call):
            return
        parts = str(getattr(call, "data", "") or "").split(":")
        if len(parts) != 3 or not parts[1].isdigit():
            bot.answer_callback_query(
                call.id,
                "该按钮已失效，请重新发送链接或种子",
                show_alert=True,
            )
            return
        chat_id, user_id = _telegram_identity(call)
        row = download_requests_repo.bind_pending_download_request_owner(
            int(parts[1]),
            chat_id=chat_id,
            user_id=user_id,
        )
        if row is None:
            bot.answer_callback_query(
                call.id,
                "该请求已处理或不属于你",
                show_alert=True,
            )
            return
        bot.answer_callback_query(call.id, "已生成新的确认按钮")
        send_target_picker(
            call.message,
            int(row["id"]),
            download_display_title(row),
            _pending_download_input(row),
            chat_id=chat_id,
            user_id=user_id,
            reissued=True,
        )
        _edit_write_confirmation_message(
            bot,
            call.message,
            "旧下载确认已失效",
            "新的单次确认按钮已发送，请使用最新消息继续操作。",
        )

    guangya_qr.activate(bot)
    _set_command_menu(bot, telebot)


def _run_rss_refresh(
    bot, msg, sid: int, progress: TelegramProgress | None, expected_revision: str = ""
) -> None:
    try:
        from app.modules.rss import RSSEngine

        result = RSSEngine().refresh(sid, expected_revision=expected_revision)
        if result.get("busy"):
            text = html.escape(str(result.get("error") or "该订阅正在刷新"))
        elif result.get("error"):
            text = f"<b>RSS 刷新失败</b>\n{html.escape(str(result['error']))}"
        else:
            partial = bool(result.get("partial"))
            failed_sources = max(0, int(result.get("failed_sources", 0) or 0))
            text = (
                f"<b>RSS 刷新{'部分完成' if partial else '完成'}</b>\n"
                f"订阅：#{sid}\n"
                f"拉取：{int(result.get('total', 0) or 0)}\n"
                f"新增：{int(result.get('new', 0) or 0)}\n"
                f"排除：{int(result.get('skipped', 0) or 0)}"
            )
            if partial:
                text += (
                    f"\n暂不可用源：{failed_sources}"
                    "\n其余订阅源已处理，请稍后核对失败源。"
                )
    except Exception as exc:
        logger.error("Telegram RSS 刷新失败 sub#%s type=%s", sid, type(exc).__name__)
        text = "刷新失败，请稍后重试"
    if progress is not None:
        progress.finish(text)
    else:
        _reply_to_source(bot,msg, text)


def _run_rss_download(
    bot, msg, eid: int, progress: TelegramProgress | None, operation: str, revision: str,
) -> None:
    from app.modules import rss_delivery
    from app.modules.rss_subscriptions import RSSSubscriptionError

    try:
        result = rss_delivery.execute(operation, {"entry_ids": [eid]}, expected_context=revision)
    except RSSSubscriptionError as exc:
        text = f"<b>RSS 下载未提交</b>\n{html.escape(str(exc))}，请重新发送 /rss_dl {eid}。"
    except Exception as exc:
        logger.error("Telegram RSS 下载未取得回执 entry#%s type=%s", eid, type(exc).__name__)
        text = "<b>RSS 下载结果待核对</b>\n请先检查下载器状态，勿直接重复提交。"
    else:
        data = result.get("data") or {}
        if data.get("outcome_unknown"):
            text = "<b>RSS 下载结果待核对</b>\n请先检查下载器状态，勿直接重复提交。"
        elif data.get("submitted") == 1:
            method = "qBittorrent" if data["target"] == "qbittorrent" else "光鸭"
            text = f"<b>RSS 下载已提交</b>\n条目：#{eid}\n目标：{method}"
        else:
            text = html.escape(result["summary"])
    if progress is not None:
        progress.finish(text)
    else:
        _reply_to_source(bot,msg, text)


def _run_telegram_resource_search(
    bot, msg, telebot, query: str, progress: TelegramProgress | None
) -> None:
    from app.modules.telegram_resource_search import (
        TelegramResourceSearchError,
        get_telegram_indexer_worker,
        get_telegram_resource_search_store,
    )

    chat_id, user_id = _telegram_identity(msg)
    try:
        result = get_telegram_indexer_worker().search(query)
        store = get_telegram_resource_search_store()
        session_id = store.create_session(
            chat_id=chat_id,
            user_id=user_id,
            query=str(result.get("query") or query),
            items=list(result.get("items") or []),
            sites=list(result.get("sites") or []),
        )
        text, markup = _resource_search_view(
            telebot,
            session_id,
            chat_id=chat_id,
            user_id=user_id,
            store=store,
        )
        if progress is not None:
            progress.finish(text, reply_markup=markup, resource_search_result=True)
            if progress.terminal_edit_rate_limited:
                def still_valid_view() -> tuple[str, Any] | None:
                    try:
                        return _resource_search_view(
                            telebot, session_id, chat_id=chat_id, user_id=user_id, store=store,
                        )
                    except TelegramResourceSearchError:
                        return None

                _start_progress_recovery_for(progress, resource_search_view=still_valid_view)
        else:
            _reply_to_source(bot,msg, text, reply_markup=markup)
    except Exception as exc:
        logger.warning("Telegram 媒体资源搜索失败 type=%s", type(exc).__name__)
        text = "媒体资源搜索失败，请稍后重试"
        try:
            if progress is not None:
                progress.finish(text)
            else:
                _reply_to_source(bot,msg, text)
        except Exception as reply_exc:
            logger.info("Telegram 失败提示未送达 type=%s", type(reply_exc).__name__)


def _handle_resource_search_callback(bot, call, telebot) -> None:
    from app.modules.telegram_resource_search import (
        TelegramResourceSearchError,
        get_telegram_resource_search_store,
    )

    chat_id, user_id = _telegram_identity(call)
    try:
        _prefix, action_id = str(call.data or "").split(":", 1)
        store = get_telegram_resource_search_store()
        action = store.resolve_action(action_id, chat_id, user_id)
        session_id = str(action["session_id"])
        kind = str(action["kind"])
        value = action.get("value") if isinstance(action.get("value"), dict) else {}
        if kind == "view":
            text, markup = _resource_search_view(
                telebot,
                session_id,
                chat_id=chat_id,
                user_id=user_id,
                site_id=str(value.get("site_id") or ""),
                page=int(value.get("page") or 0),
                store=store,
            )
            _answer_callback_notice(bot, call, "已切换资源范围")
            bot.edit_message_text(
                text,
                call.message.chat.id,
                call.message.message_id,
                reply_markup=markup,
            )
            return
        if kind == "item":
            result_id = str(value.get("result_id") or "")
            if not result_id:
                raise TelegramResourceSearchError("资源结果已失效，请重新搜索")
            text, markup = _resource_target_view(
                telebot,
                session_id,
                result_id,
                chat_id=chat_id,
                user_id=user_id,
                site_id=str(value.get("site_id") or ""),
                page=int(value.get("page") or 0),
                store=store,
            )
            _answer_callback_notice(bot, call, "请选择下载目标")
            bot.edit_message_text(
                text,
                call.message.chat.id,
                call.message.message_id,
                reply_markup=markup,
            )
            return
        if kind == "download":
            result_id = str(value.get("result_id") or "")
            target = str(value.get("target") or "")
            if not result_id or target not in {"qb", "guangya", "both"}:
                raise TelegramResourceSearchError("下载参数无效")
            snapshot = store.snapshot(session_id, chat_id, user_id)
            item = next(
                (
                    candidate
                    for candidate in snapshot["items"]
                    if str(candidate.get("result_id") or "") == result_id
                ),
                None,
            )
            if item is None:
                raise TelegramResourceSearchError("资源结果已失效，请重新搜索")
            from app.indexers.downloads import capture_download_route

            route = capture_download_route("both")
            if value.get("target_revision") != route.revision(target):
                raise TelegramResourceSearchError("下载目标已变化，请返回资源列表重新选择")
            labels, notice = _resource_download_labels(item, route)
            if target not in labels:
                raise TelegramResourceSearchError(notice or "该目标已不可用，请重新选择")
            hint = html.escape(notice) + "\n" if target != "qb" and notice else ""
            markup = _write_confirmation_markup(
                telebot,
                chat_id=chat_id,
                user_id=user_id,
                operation="resource_download",
                value={"result_id": result_id, "target": target, "target_revision": route.revision(target)},
                message_thread_id=_telegram_thread_id(call),
            )
            _answer_callback_notice(bot, call, "请确认下载操作")
            bot.edit_message_text(
                "<b>确认提交资源下载</b>\n"
                f"资源：{html.escape(_truncate_resource_text(item.get('title'), 120, fallback='未命名资源'))}\n"
                f"目标：{html.escape(labels[target])}\n"
                f"{hint}确认后将创建下载请求并连接对应后端。",
                call.message.chat.id,
                call.message.message_id,
                reply_markup=markup,
            )
            return
        raise TelegramResourceSearchError("不支持的操作")
    except (TelegramResourceSearchError, ValueError, TypeError) as exc:
        _answer_callback_notice(bot, call, str(exc), show_alert=True)
    except Exception as exc:
        logger.warning("Telegram 媒体资源操作失败 type=%s", type(exc).__name__)
        _answer_callback_notice(bot, call, "操作失败，请重新搜索", show_alert=True)


def _handle_write_confirmation_callback(bot, call, telebot) -> None:
    from app.indexers.downloads import (
        DirectDownloadPreconditionError,
        capture_download_route,
        download_target_destination,
        require_download_target_ready,
    )
    from app.modules.telegram_write_confirmations import (
        TelegramWriteConfirmationError,
        get_telegram_write_confirmation_store,
    )

    data = str(getattr(call, "data", ""))
    login_check_button = data.startswith(_ORGANIZE_LOGIN_CALLBACK_PREFIX)
    organize_button = data.startswith((_ORGANIZE_CALLBACK_PREFIX, _ORGANIZE_LOGIN_CALLBACK_PREFIX))
    claimed = False
    confirmation_progress = None
    try:
        prefix = _ORGANIZE_LOGIN_CALLBACK_PREFIX if login_check_button else (
            _ORGANIZE_CALLBACK_PREFIX if organize_button else "tgc:"
        )
        action_id = data.removeprefix(prefix)
        chat_id, user_id = _telegram_identity(call)
        action = get_telegram_write_confirmation_store().claim(
            action_id,
            chat_id=chat_id,
            user_id=user_id,
            message_thread_id=_telegram_thread_id(call),
            scope="organize_login_check" if login_check_button else "",
        )
        claimed = True
        operation = str(action["operation"])
        value = action["value"] if isinstance(action.get("value"), dict) else {}
        if operation == "agent_control":
            from app.bot.agent_adapter import handle_agent_control_action

            handle_agent_control_action(bot, call, telebot, action)
            return
        if operation == "organize_login_check":
            if not login_check_button or value.get("message_id") != call.message.message_id:
                _answer_callback_notice(bot, call, "该按钮不属于当前确认卡", show_alert=True)
                return
            if action["decision"] == "qr":
                _request_guangya_qr(bot, telebot, call, generation=str(value.get("generation") or ""))
            else:
                _handle_organize_login_check(bot, telebot, call, user_id, action["decision"])
            return
        if operation == "download_request":
            raw_request_id: Any = value.get("request_id")
            request_id = int(raw_request_id)
            row = download_requests_repo.bind_pending_download_request_owner(
                request_id,
                chat_id=chat_id,
                user_id=user_id,
            )
            if row is None:
                _answer_callback_notice(bot, call,
                    "该请求已处理或不属于你",
                    show_alert=True,
                )
                return
            if action["decision"] == "cancel":
                if not download_requests_repo.cancel_pending_download_request(request_id):
                    _answer_callback_notice(bot, call, "该请求已处理", show_alert=True)
                    return
                _answer_callback_notice(bot, call, "下载请求已取消")
                if callable(getattr(bot, "edit_message_text", None)):
                    bot.edit_message_text(
                        "<b>下载请求已取消</b>",
                        call.message.chat.id,
                        call.message.message_id,
                        reply_markup=None,
                    )
                return
            if str(row["kind"] or "") == "http":
                from app.modules.download_dispatcher import route_download_url

                if route_download_url(str(row["source_value"] or "")) == "web":
                    download_requests_repo.cancel_pending_download_request(
                        request_id, error="普通网页链接未提交下载",
                    )
                    _edit_write_confirmation_message(
                        bot,
                        call.message,
                        "未提交下载",
                        "该地址是普通网页，不是可识别的下载直链。",
                    )
                    _answer_callback_notice(bot, call,
                        "普通网页不会创建下载任务",
                        show_alert=True,
                    )
                    return
            target = str(value.get("target") or "")
            if target not in {"qb", "guangya", "both"}:
                raise TelegramWriteConfirmationError("下载确认参数无效")
            nsfw_source_id = str(value["nsfw_source_id"] or "").strip() if "nsfw_source_id" in value else None
            item = _pending_download_input(row)
            revision = str(value.get("target_revision") or "")
            try:
                route = capture_download_route(target)
                destination = download_target_destination(
                    item, target, nsfw_source_id=nsfw_source_id,
                    expected_gy_target_dir=str(value.get("gy_target_dir") or ""), rules=route.cloud_rules,
                )
                require_download_target_ready(target)
                route.require_revision(target, revision)
            except DirectDownloadPreconditionError as exc:
                notice = str(exc)
                picker_text, keyboard = _download_target_picker_view(
                    telebot,
                    request_id=request_id,
                    item=item,
                    title=download_display_title(row),
                    chat_id=chat_id,
                    user_id=user_id,
                    message_thread_id=_telegram_thread_id(call),
                    notice=notice,
                )
                try:
                    bot.edit_message_text(
                        picker_text,
                        call.message.chat.id,
                        call.message.message_id,
                        parse_mode="HTML",
                        reply_markup=keyboard,
                    )
                except Exception as edit_exc:
                    logger.info("Telegram 下载目标卡更新失败 type=%s", type(edit_exc).__name__)
                    _reply_to_source(bot, call.message, picker_text, reply_markup=keyboard)
                _answer_callback_notice(bot, call, notice, show_alert=True)
                return
            _edit_write_confirmation_message(
                bot, call.message, "下载请求已确认", "正在提交到所选下载目标…"
            )
            _answer_callback_notice(bot, call, "正在提交下载任务")
            threading.Thread(
                target=_dispatch_download_callback,
                args=(
                    bot,
                    call.message.chat.id,
                    call.message.message_id,
                    request_id,
                    target,
                ),
                kwargs={
                    "destination": destination,
                    "nsfw_source_id": nsfw_source_id,
                    "expected_target_revision": revision,
                    "telegram_owner": (chat_id, user_id),
                    "telegram_thread_id": _telegram_thread_id(call) or 0,
                },
                name=f"tg-download-{request_id}",
                daemon=True,
            ).start()
            return
        if action["decision"] == "cancel":
            _answer_callback_notice(bot, call, "操作已取消")
            _edit_write_confirmation_message(bot, call.message, "操作已取消")
            return
        if operation == "sync_gy":
            _edit_write_confirmation_message(
                bot, call.message, "STRM 同步已确认", "正在执行完整同步…"
            )
            _answer_callback_notice(bot, call, "已确认，开始完整同步")
            if not _start_sync_gy(bot, telebot, call.message):
                _edit_write_confirmation_message(
                    bot,
                    call.message,
                    "STRM 同步未启动",
                    "请根据提示检查配置或稍后重试。",
                )
            return
        if operation == "organize":
            scope = str(value.get("scope") or "")
            if scope not in _ORGANIZE_LABELS:
                raise TelegramWriteConfirmationError("整理范围无效")
            label = _ORGANIZE_LABELS[scope]
            _edit_write_confirmation_message(bot, call.message, f"{label}已确认", "正在创建整理任务…")
            _answer_callback_notice(bot, call, f"已确认，开始{label}")
            _start_organize(bot, telebot, call.message, scope, user_id)
            return
        if operation == "resource_download":
            result_id = str(value.get("result_id") or "")
            target = str(value.get("target") or "")
            if not result_id or target not in {"qb", "guangya", "both"}:
                raise TelegramWriteConfirmationError("下载确认参数无效")
            revision = str(value.get("target_revision") or "")
            capture_download_route(target, expected_revision=revision)
            _edit_write_confirmation_message(
                bot, call.message, "资源下载已确认", "正在提交到所选下载目标…"
            )
            _answer_callback_notice(bot, call, "正在提交下载任务")
            threading.Thread(
                target=_dispatch_resource_download,
                args=(
                    bot,
                    call.message.chat.id,
                    call.message.message_id,
                    result_id,
                    target,
                    user_id,
                ),
                kwargs={
                    "expected_target_revision": revision,
                    "telegram_thread_id": _telegram_thread_id(call) or 0,
                },
                name="tg-media-download",
                daemon=True,
            ).start()
            return
        if operation == "rss_refresh":
            raw_subscription_id: Any = value.get("subscription_id")
            subscription_id = int(raw_subscription_id)
            expected_revision = str(value.get("expected_revision") or "")
            _edit_write_confirmation_message(
                bot, call.message, "RSS 刷新已确认", f"正在刷新订阅 #{subscription_id}…"
            )
            progress = TelegramProgress(
                bot,
                telebot,
                call.message.chat.id,
                f"RSS 订阅 #{subscription_id} 刷新",
                source_message=call.message,
                timeout_seconds=150,
            ).begin(
                f"<b>正在刷新 RSS 订阅</b>\n订阅：#{subscription_id}\n"
                "完成后会在本消息返回结果。"
            )
            confirmation_progress = progress
            _answer_callback_notice(bot, call, "已确认，开始刷新")
            if callable(getattr(bot, "send_message", None)):
                threading.Thread(
                    target=_run_rss_refresh,
                    args=(
                        bot,
                        call.message,
                        subscription_id,
                        progress,
                        expected_revision,
                    ),
                    name=f"tg-rss-refresh-{subscription_id}",
                    daemon=True,
                ).start()
            else:
                _run_rss_refresh(
                    bot,
                    call.message,
                    subscription_id,
                    progress,
                    expected_revision,
                )
            progress.dismiss_source_message()
            return
        if operation == "rss_download":
            raw_entry_id: Any = value.get("entry_id")
            entry_id = int(raw_entry_id)
            op = str(value.get("operation") or "")
            revision = str(value.get("expected_revision") or "")
            if op not in {"download", "retry"} or not revision:
                raise TelegramWriteConfirmationError(f"请重新发送 /rss_dl {entry_id} 确认下载目标")
            _edit_write_confirmation_message(
                bot, call.message, "RSS 下载已确认", f"正在提交条目 #{entry_id}…"
            )
            progress = TelegramProgress(
                bot,
                telebot,
                call.message.chat.id,
                f"RSS 条目 #{entry_id} 下载",
                source_message=call.message,
                timeout_seconds=150,
            ).begin(
                f"<b>正在提交 RSS 下载</b>\n条目：#{entry_id}\n"
                "正在解析资源并连接下载器…"
            )
            confirmation_progress = progress
            _answer_callback_notice(bot, call, "已确认，开始提交")
            if callable(getattr(bot, "send_message", None)):
                threading.Thread(
                    target=_run_rss_download,
                    args=(bot, call.message, entry_id, progress, op, revision),
                    name=f"tg-rss-download-{entry_id}",
                    daemon=True,
                ).start()
            else:
                _run_rss_download(bot, call.message, entry_id, progress, op, revision)
            progress.dismiss_source_message()
            return
        raise TelegramWriteConfirmationError("不支持的确认操作")
    except (TelegramWriteConfirmationError, TypeError, ValueError) as exc:
        message = str(exc)
        # 未领取的迟到点击只返回应答，原卡可能已有正式回执。
        if claimed:
            _edit_write_confirmation_message(
                bot, call.message, "确认已失效", message or "请重新发起操作。"
            )
        _answer_callback_notice(bot, call, message, show_alert=True)
    except Exception as exc:
        logger.warning("Telegram 写操作确认失败 type=%s", type(exc).__name__)
        if confirmation_progress is not None:
            confirmation_progress.finish(
                "<b>操作未启动</b>\n创建后台任务失败，请稍后重新发起。"
            )
        if claimed:
            _edit_write_confirmation_message(
                bot, call.message, "操作未启动", "处理确认时发生异常，请重新发起。"
            )
        _answer_callback_notice(bot, call, "操作失败，请重新发起", show_alert=True)


def _dispatch_resource_download(
    bot,
    chat_id,
    message_id,
    result_id: str,
    target: str,
    user_id: str = "",
    *,
    expected_target_revision: str | None = None,
    telegram_thread_id: int | None = None,
) -> None:
    from app.modules.download_tracker import get_download_tracker
    from app.modules.telegram_resource_search import get_telegram_indexer_worker

    try:
        result = get_telegram_indexer_worker().download(
            result_id,
            target,
            chat_id=str(chat_id),
            user_id=user_id,
            message_id=str(message_id),
            expected_target_revision=expected_target_revision,
            telegram_thread_id=telegram_thread_id,
        )
    except Exception as exc:
        logger.warning("Telegram 资源站下载回执异常 type=%s", type(exc).__name__)
        text = "未取得下载回执，请先在下载中心核对，避免重复提交。"
    else:
        labels = {"qb": "qBittorrent", "guangya": "光鸭云盘"}
        succeeded_items = list(result.get("succeeded") or [])
        failed_items = list(result.get("failed") or [])
        succeeded = "、".join(labels.get(item, item) for item in succeeded_items)
        failed = "、".join(labels.get(item, item) for item in failed_items)
        status = str(result.get("status") or "failed")
        if status == "duplicate":
            text = "<b>该资源已提交</b>\n请勿重复创建下载任务。"
        elif status == "manual_review":
            text = f"<b>下载提交结果待核对</b>\n请求：#{int(result.get('request_id') or 0)}，请在下载中心核实。"
        elif result.get("ok"):
            text = (
                "<b>下载任务已提交</b>\n"
                f"请求：#{int(result.get('request_id') or 0)}\n"
                f"成功：{html.escape(succeeded or '无')}"
            )
            if failed:
                text += f"\n失败：{html.escape(failed)}"
            text += "\n" + _download_follow_up_text(succeeded_items)
            try:
                get_download_tracker().reload()
            except Exception as exc:
                logger.warning("Telegram 资源下载跟踪唤醒失败 type=%s", type(exc).__name__)
        else:
            text = "下载提交失败\n" + html.escape(
                str(result.get("error") or "请检查下载器配置")
            )
    try:
        bot.edit_message_text(text, chat_id, message_id, reply_markup=None)
    except Exception as exc:
        logger.info("Telegram 资源下载回执未送达 type=%s", type(exc).__name__)


def _handle_organize_batch_callback(bot, call) -> None:
    from app.modules.telegram_confirmation_batch import BATCH_REFRESH_LABEL, handle_batch_callback

    chat_id, _user_id = _telegram_identity(call)
    message = getattr(call, "message", None)
    data = str(getattr(call, "data", "") or "")

    def verify_refresh_thread() -> int | None:
        # 回调 data 可独立于所点消息。恢复时以 Telegram 随回调附带的原键盘和发件人核验。
        markup = getattr(message, "reply_markup", None)
        if (getattr(message, "forward_origin", None) or getattr(message, "is_automatic_forward", False)
                or not any(getattr(button, "text", None) == BATCH_REFRESH_LABEL
                           and getattr(button, "callback_data", None) == data
                           for row in (getattr(markup, "keyboard", None) or ()) for button in row)):
            return None
        sender_id = getattr(getattr(message, "from_user", None), "id", None)
        if sender_id is None or sender_id != bot.get_me().id:
            return None
        return 1 if getattr(message, "message_thread_id", None) is None else _telegram_thread_id(message)

    try:
        text = handle_batch_callback(
            data, chat_id=chat_id, message_id=getattr(message, "message_id", 0),
            verify_refresh_thread=verify_refresh_thread,
        )
    except (TypeError, ValueError) as exc:
        bot.answer_callback_query(call.id, str(exc or "批次确认参数无效"), show_alert=True)
        return
    except Exception as exc:
        logger.warning("Telegram 整理批次处理失败 type=%s", type(exc).__name__)
        bot.answer_callback_query(call.id, "批次处理失败，请稍后刷新重试", show_alert=True)
        return
    bot.answer_callback_query(call.id, text)


def _handle_organize_confirmation_callback(bot, call) -> None:
    from app.modules.organize_confirmations import (
        cancel_confirmation,
        skip_confirmation,
        start_confirmation,
    )

    chat_id, _user_id = _telegram_identity(call)
    try:
        _prefix, token, selection = str(call.data or "").split(":", 2)
        if not token:
            raise ValueError("确认参数无效")
        if selection in {"cancel", "skip"}:
            if selection == "skip":
                skip_confirmation(
                    token,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                )
                callback_text = "已跳过，本次待确认结束"
            else:
                cancel_confirmation(
                    token,
                    chat_id=chat_id,
                    message_id=call.message.message_id,
                )
                callback_text = "已保留待确认文件"
            try:
                bot.answer_callback_query(call.id, callback_text)
            except Exception as exc:
                logger.info(
                    "Telegram 确认终止回调应答失败 type=%s",
                    type(exc).__name__,
                )
            return
        selected_index = int(selection)
        organize_confirmations_repo.bind_organize_confirmation_message(
            token, chat_id=chat_id, message_id=call.message.message_id
        )
        result = start_confirmation(token, selected_index, chat_id=chat_id)
        status = str(result.get("status") or "queued")
        replayed = bool(result.get("replayed"))
        callback_text = {
            "running": "该任务正在执行" if replayed else "已开始确认整理",
            "completed": "该任务已完成",
            "failed": "整理失败，请查看结果卡中的原因",
            "cancelled": "该任务已取消",
            "expired": "该确认已过期",
        }.get(status, "该任务已在队列中" if replayed else "已加入整理队列")
        # 卡片从候选、接纳到终态仅由确认消费者与统一通知中心更新。
        bot.answer_callback_query(call.id, callback_text)
    except (TypeError, ValueError) as exc:
        bot.answer_callback_query(call.id, str(exc or "确认参数无效"), show_alert=True)
    except Exception as exc:
        logger.warning("Telegram 整理候选处理失败 type=%s", type(exc).__name__)
        bot.answer_callback_query(
            call.id, "确认整理提交失败，请稍后重试", show_alert=True
        )


def _inspect_telegram_share(bot, msg, share_url: str, telebot) -> None:
    from app.modules.share_transfer import (
        get_share_transfer_store,
        inspect_share_for_transfer,
    )

    chat_id, user_id = _telegram_identity(msg)
    try:
        preview = inspect_share_for_transfer(
            share_url,
            chat_id,
            user_id,
            store=get_share_transfer_store(),
        )
        text, markup = _share_selection_view(
            telebot,
            preview["preview_id"],
            chat_id=chat_id,
            user_id=user_id,
            store=get_share_transfer_store(),
        )
        _reply_to_source(bot,msg, text, reply_markup=markup)
    except ValueError:
        _reply_to_source(bot,msg, "光鸭分享链接无效，请检查链接或提取码")
    except Exception as exc:
        logger.warning("Telegram 光鸭分享解析失败 (%s)", type(exc).__name__)
        _reply_to_source(bot,msg, "光鸭分享解析失败，请检查链接或提取码")


def _edit_share_message(bot, call, text: str, markup=None):
    return bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        reply_markup=markup,
    )


def _handle_share_callback(bot, call, telebot) -> None:
    from app.modules.share_transfer import accept_share_request, get_share_transfer_store

    store = get_share_transfer_store()
    chat_id, user_id = _telegram_identity(call)
    try:
        _prefix, action_id = str(call.data or "").split(":", 1)
        resolved = store.resolve_action(action_id, chat_id, user_id)
        preview_id = resolved["preview_id"]
        action = resolved["action"]
        value = resolved.get("value")
        with store.card_action(preview_id, chat_id, user_id, resolved["revision"]) as redraw:
            if redraw and action in {"cancel", "confirm"}:
                raise ValueError("这张确认已过期，请刷新卡片后核对选集和目录")
            if action == "cancel":
                store.discard(preview_id, chat_id, user_id)
                _answer_callback_notice(bot, call, "已取消")
                try:
                    _edit_share_message(bot, call, "光鸭分享转存已取消")
                except Exception as exc:
                    logger.info("Telegram 光鸭分享取消回执未送达 (%s)", type(exc).__name__)
                return
            if action == "confirm":
                accepted = accept_share_request(
                    preview_id, chat_id, user_id=user_id, tracker_chat_id=chat_id,
                    selected_ids=value["selected_ids"], target_id=value["target_id"],
                    target_name=value["target_name"], action_revision=resolved["revision"],
                    store=store,
                )
                if isinstance(accepted, dict):
                    _deliver_share_receipt(bot, call, accepted)
                    notice = "请查看转存回执"
                else:
                    worker = threading.Thread(
                        target=_dispatch_share_transfer_callback,
                        args=(bot, call, accepted),
                        name=f"tg-share-{preview_id[:8]}",
                        daemon=True,
                    )
                    try:
                        worker.start()
                    except RuntimeError:
                        _dispatch_share_transfer_callback(bot, call, accepted)
                    notice = "已受理，结果以转存回执为准"
                _answer_callback_notice(bot, call, notice)
                return

            scope = {"chat_id": chat_id, "user_id": user_id, "store": store}
            if action == "target":
                text, markup = _share_target_view(
                    telebot, preview_id, **scope,
                    parent_id=str(value.get("parent_id") or "0"),
                    parent_name=str(value.get("parent_name") or "根目录"),
                    page=int(value.get("page") or 0), trail=value.get("trail") or [],
                )
            elif action in {"toggle", "all", "none", "choose_target", "files"}:
                page = int((value.get("page") if action == "toggle" else
                            0 if action == "choose_target" else value) or 0)
                if not redraw:
                    if action == "toggle":
                        store.toggle(preview_id, str(value.get("file_id") or ""), chat_id, user_id)
                    elif action == "all":
                        store.select_all(preview_id, chat_id, user_id)
                    elif action == "none":
                        store.select_none(preview_id, chat_id, user_id)
                    elif action == "choose_target":
                        store.set_target(
                            preview_id, value["target_id"], value["target_name"], chat_id, user_id,
                        )
                text, markup = _share_selection_view(telebot, preview_id, **scope, page=page)
            else:
                raise ValueError("操作已过期或无效")
            try:
                edited = _edit_share_message(bot, call, text, markup)
                if edited is False:
                    raise RuntimeError("Telegram 未确认分享卡更新")
            except Exception as exc:
                logger.info("Telegram 光鸭分享卡更新未确认 (%s)", type(exc).__name__)
                _answer_callback_notice(bot, call, "选集已保留。若仍见旧卡，请点原按钮刷新。", show_alert=True)
                return
            store.actions_delivered(preview_id, chat_id, user_id)
        _answer_callback_notice(bot, call)
    except (TypeError, ValueError) as exc:
        message = str(exc) or "操作已过期或无效"
        if "过期" in message:
            message += "。若已确认，请在下载记录核对转存结果"
        _answer_callback_notice(bot, call, message, show_alert=True)
    except Exception as exc:
        logger.warning("Telegram 光鸭分享操作失败 (%s)", type(exc).__name__)
        _answer_callback_notice(bot, call, "无法核实操作结果，请先在下载记录核对", show_alert=True)


def _dispatch_share_transfer_callback(bot, call, submission) -> None:
    from app.modules.share_transfer import execute_share_request, get_share_request_result

    snapshot = submission.snapshot
    try:
        _edit_share_message(
            bot, call,
            f"正在转存 {len(snapshot.selected_ids)} 项到 {html.escape(snapshot.target_name)}"
            f"（请求 #{submission.request_id}）",
        )
    except Exception as exc:
        logger.info("Telegram 光鸭分享进度未送达 (%s)", type(exc).__name__)
    try:
        result = execute_share_request(submission)
    except Exception as exc:
        logger.warning("Telegram 光鸭分享执行异常 (%s)", type(exc).__name__)
        try:
            result = get_share_request_result(submission.request_id)
        except Exception:
            result = {"request_id": submission.request_id}
    _deliver_share_receipt(bot, call, result, target_id=snapshot.target_id)


def _deliver_share_receipt(bot, call, result: dict, *, target_id: str = "") -> None:
    request_id = result.get("request_id")
    reference = f"\n请求: #{request_id}" if request_id else ""
    status = result.get("status")
    if result.get("success"):
        text = f"<b>光鸭分享转存完成</b>{reference}"
        if result.get("duplicate"):
            text += "（幂等复用已有请求）"
        else:
            text += f"\n项目: {result['count']}"
        text += f"\n目标: {html.escape(result['target_dir_name'])}"
        if target_id:
            organize_target = (get("GY_ORGANIZE_TARGET_DIR", "") or "").strip()
            if organize_target not in {"", "0"} and target_id != "0":
                text += "\n已交由现有 tracker 按配置处理整理、STRM 与媒体库刷新。"
            else:
                text += "\n当前配置不触发后续整理链。"
    elif status in {"failed", "manual_review", "stopped"}:
        label = {"failed": "转存失败", "manual_review": "转存待核对", "stopped": "转存已停止"}[status]
        text = f"光鸭分享{label}{reference}\n"
        text += html.escape(result.get("error") or "请在下载记录查看任务状态")
    else:
        text = f"光鸭分享转存已受理{reference}\n请在下载记录核对结果"
    try:
        _edit_share_message(bot, call, text)
    except Exception as exc:
        logger.info("Telegram 光鸭分享回执编辑未送达 (%s)", type(exc).__name__)
        try:
            _reply_to_source(bot, call, text)
        except Exception as reply_exc:
            logger.info("Telegram 光鸭分享回执补发未送达 (%s)", type(reply_exc).__name__)


def _download_follow_up_text(succeeded: list[str]) -> str:
    follow_up = ["系统将持续跟踪下载进度。"]
    if "guangya" in succeeded:
        target = get("GY_ORGANIZE_TARGET_DIR", "").strip()
        if target and target != "0":
            follow_up.append("光鸭任务完成后将尝试启动整理、STRM 同步和媒体库刷新。")
        else:
            follow_up.append("光鸭任务完成后仅通知状态；当前未配置整理目标目录。")
    if "qb" in succeeded:
        enabled = bool(local_media_repo.list_local_media_sources(owner="admin", enabled_only=True))
        if enabled:
            follow_up.append(
                "qBittorrent 任务完成后将按本地媒体来源执行识别、移动和媒体库刷新。"
            )
        else:
            follow_up.append(
                "qBittorrent 任务完成后仅通知状态；当前没有启用的本地媒体来源。"
            )
    return "\n".join(follow_up)


def _dispatch_download_callback(
    bot,
    chat_id,
    message_id,
    request_id: int,
    target: str,
    *,
    nsfw_source_id: str | None = None,
    destination: _DownloadDestination | None = None,
    expected_target_revision: str | None = None,
    telegram_owner: tuple[str, str] | None = None,
    telegram_thread_id: int | None = None,
) -> None:
    from app.indexers.downloads import DirectDownloadPreconditionError, capture_download_route, nsfw_download_destination
    from app.modules.download_dispatcher import (
        dispatch_request,
        public_dispatch_summary,
    )
    from app.modules.download_tracker import get_download_tracker

    resolved_destination: _DownloadDestination = destination if destination is not None else {}
    try:
        if nsfw_source_id is not None:
            if target != "guangya":
                raise DirectDownloadPreconditionError("NSFW 下载目标无效")
            resolved_destination = nsfw_download_destination(nsfw_source_id)
        options: _DirectDispatchOptions = {}
        if expected_target_revision is not None:
            options = capture_download_route(target, expected_revision=expected_target_revision).dispatch_options()
        if telegram_owner is not None and telegram_thread_id is not None:
            options.update(telegram_owner=telegram_owner, telegram_thread_id=telegram_thread_id)
    except DirectDownloadPreconditionError as exc:
        try:
            bot.edit_message_text(
                f"<b>下载未提交</b>\n{html.escape(str(exc))}；请重新发送链接或种子选择目标。",
                chat_id,
                message_id,
                reply_markup=None,
            )
        except Exception as delivery_exc:  # noqa: BLE001 - Telegram may raise SDK-specific errors
            logger.warning(
                "Telegram 下载目标失效回执投递失败 request#%s type=%s",
                request_id,
                type(delivery_exc).__name__,
            )
        return

    try:
        result = dispatch_request(request_id, target, **resolved_destination, **options)
        summary = public_dispatch_summary(result)
    except Exception as exc:
        logger.error(
            "Telegram 下载分流失败 request#%s type=%s",
            request_id,
            type(exc).__name__,
        )
        # 外部写入可能已经发生；异常本身不能证明下载器没有受理。
        summary = public_dispatch_summary({"outcome_unknown": True})

    # 跟踪唤醒与回执均不参与业务结果判定，也不能互相阻断。
    try:
        get_download_tracker().reload()
    except Exception as exc:
        logger.warning(
            "Telegram 下载跟踪唤醒失败 request#%s type=%s",
            request_id, type(exc).__name__,
        )

    status = summary["status"]
    title = {
        "submitted": "下载任务已提交",
        "partial": "下载任务部分提交",
        "manual_review": "下载提交结果待核对",
        "duplicate": "下载请求已存在",
        "failed": "下载提交失败",
    }[status]
    text = f"<b>{title}</b>\n请求: #{request_id}"
    labels = {"qb": "qBittorrent", "guangya": "光鸭云盘"}
    succeeded = summary["succeeded"]
    if nsfw_source_id and status != "duplicate":
        source_name = resolved_destination["gy_target_name"] or resolved_destination["gy_target_dir"]
        text += f"\nNSFW 整理来源：{html.escape(source_name)}（按 NSFW 规则整理）"
    elif resolved_destination and "guangya" in succeeded:
        text += f"\n光鸭接收目录：{html.escape(resolved_destination['gy_target_name'])}"
    if succeeded:
        text += "\n成功: " + "、".join(labels[item] for item in succeeded)
    if summary["failed"]:
        label = "未确认成功" if status == "manual_review" else "失败"
        text += f"\n{label}: " + "、".join(labels[item] for item in summary["failed"])
    if summary["error"]:
        label = "原因: " if status in {"failed", "partial"} else ""
        text += "\n" + label + html.escape(summary["error"])
        if summary["error"] in {"光鸭提交失败", "下载提交失败", "部分下载目标提交失败"}:
            text += f"\n请到 Web 下载页查看请求 #{request_id} 的详细原因。"
    if succeeded:
        try:
            text += "\n" + _download_follow_up_text(succeeded)
        except Exception as exc:
            logger.warning(
                "Telegram 下载后续步骤提示生成失败 request#%s type=%s",
                request_id, type(exc).__name__,
            )

    # 仅有界重试同一条可信回执，不重发下载、不把通知失败改报提交失败。
    for _attempt in range(2):
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=None)
            break
        except Exception as exc:
            logger.warning(
                "Telegram 下载回执投递失败 request#%s type=%s",
                request_id, type(exc).__name__,
            )


_MAX_STRM_PROGRESS_EDITS = 6
_MAX_STRM_SCAN_PAGE_EDITS = 2
_STRM_SCAN_PAGE_EDIT_INTERVAL = 60.0


def _make_strm_progress_editor(bot, chat_id, progress_handle, *, active_progress: Callable[[], dict]):
    from app.modules.scheduler import STRM_SCAN_PROGRESS_LABELS

    edits = 0
    page_edits = 0
    next_page_edit_at = float("-inf")
    last_pages = 0
    current_stage = ""
    seen_stages: set[str] = set()
    labels = {
        "scan": "扫描云端目录",
        "generate": "生成 STRM",
        "metadata": "同步元数据",
        "cleanup": "清理索引",
        "retirement": "清理已移除的 STRM 来源",
        "refresh": "刷新媒体库",
        "complete": "完成",
        "failed": "失败",
        "stopped": "同步已停止",
        "retry": "重试失败项",
    }

    def update(stage, completed, total, detail):
        nonlocal edits, page_edits, next_page_edit_at, last_pages, current_stage
        if not progress_handle or edits >= _MAX_STRM_PROGRESS_EDITS:
            return
        if stage == "scan_pages":
            if current_stage != "scan" or detail not in STRM_SCAN_PROGRESS_LABELS or total != 0:
                return
            pages = active_progress().get("scan_pages")
            if type(pages) is not int or pages <= last_pages or page_edits >= _MAX_STRM_SCAN_PAGE_EDITS:
                return
            now = time.monotonic()
            if now < next_page_edit_at:
                return
            text = f"光鸭 STRM 同步中\n阶段: {detail}\n已读 {pages:,} 页"
            page_edits += 1
            next_page_edit_at = now + _STRM_SCAN_PAGE_EDIT_INTERVAL
            last_pages = pages
        else:
            label = labels.get(stage)
            if not label:
                return
            current_stage = stage
            if stage in seen_stages:
                return
            seen_stages.add(stage)
            text = f"光鸭 STRM 同步中\n阶段: {label}"
            bounded_total = max(1, int(total or 0))
            if stage != "scan" or bounded_total > 1:
                percent = max(0, min(100, int(int(completed or 0) * 100 / bounded_total)))
                text += f"\n进度: {percent}%"
        edits += 1
        try:
            updater = getattr(progress_handle, "update", None)
            if callable(updater):
                updater(html.escape(text))
            else:
                bot.edit_message_text(text, chat_id, progress_handle)
        except Exception as exc:
            logger.warning("Telegram STRM 进度编辑失败 type=%s", type(exc).__name__)

    return update


def _strm_count(stats: dict, key: str) -> int:
    try:
        return max(0, int(stats.get(key, 0) or 0))
    except (TypeError, ValueError):
        return 0


def _strm_seconds(stats: dict, key: str) -> float:
    try:
        return max(0.0, float(stats.get(key, 0) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _strm_cleanup_text(stats: dict) -> str:
    return (
        f"🗑 {_strm_count(stats, 'cleaned'):,} 无效 STRM ｜ "
        f"📁 {_strm_count(stats, 'empty_dirs_cleaned'):,} 空目录 ｜ "
        f"🗃 {_strm_count(stats, 'metadata_cleaned'):,} 失效元数据"
    )


def _strm_result_status(
    stats: dict, *, partial: bool = False, stopped: bool = False
) -> str:
    if stopped or stats.get("stopped"):
        return "⏹️ 同步已停止"
    if (
        partial
        or _strm_count(stats, "failed")
        or _strm_count(stats, "metadata_failed")
        or stats.get("scan_incomplete")
        or stats.get("clean_skipped")
        or stats.get("fallback_required")
    ):
        return "⚠️ 部分完成"
    return "✅ 同步完成"


def _strm_source_report_line(source: dict) -> str:
    stats = source.get("stats") if isinstance(source.get("stats"), dict) else {}
    name = str(source.get("name") or source.get("id") or "未命名来源").strip()
    if len(name) > 48:
        name = f"{name[:45]}..."

    details = [f"{_strm_count(stats, 'scanned_files'):,} 文件"]
    changes = (
        ("新建", _strm_count(stats, "created")),
        ("更新", _strm_count(stats, "updated")),
        ("跳过", _strm_count(stats, "skipped")),
        ("失败", _strm_count(stats, "failed")),
    )
    changed = [f"{value:,} {label}" for label, value in changes if value]
    details.extend(changed or ["无变化"])

    metadata_generated = _strm_count(stats, "metadata_generated")
    metadata_queued = _strm_count(stats, "metadata_queued")
    if metadata_generated:
        details.append(f"{metadata_generated:,} 元数据更新")
    if metadata_queued:
        details.append(f"{metadata_queued:,} 元数据排队")

    source_seconds = (
        _strm_seconds(stats, "scan_elapsed_seconds")
        + _strm_seconds(stats, "generate_elapsed_seconds")
        + _strm_seconds(stats, "metadata_elapsed_seconds")
        + _strm_seconds(stats, "cleanup_elapsed_seconds")
    )
    display_name = f"#{name}" if name.isdigit() and not name.startswith("#") else name
    return f"└ • {display_name}：{' · '.join(details)} ({source_seconds:.2f}s)"


def _strm_summary_event(
    result: dict,
    stats: dict,
    source_count: int,
    source_results: list[dict] | None = None,
) -> NotificationEvent:
    refresh = result.get("media_refresh")
    refresh_text = "未启用或本轮无变化"
    if isinstance(refresh, dict) and refresh:
        refresh_text = " / ".join(
            f"{name} {'刷新成功 🎯' if ok else '刷新失败 ❌'}"
            for name, ok in refresh.items()
        )
    try:
        elapsed = max(0.0, float(result.get("elapsed_seconds", 0) or 0.0))
    except (TypeError, ValueError):
        elapsed = 0.0
    partial = bool(result.get("partial"))
    stopped = bool(result.get("stopped"))

    lines = sync_notice_lines(stats)
    sources = [source for source in (source_results or []) if isinstance(source, dict)]
    source_overview = ""
    if sources:
        visible_sources = sources[:12]
        source_lines = [_strm_source_report_line(source) for source in visible_sources]
        omitted = len(sources) - len(visible_sources)
        if omitted:
            source_lines.append(
                f"另有 {omitted:,} 个来源已折叠，完整结果请查看 Web 运行记录。"
            )
        source_overview = "\n".join(source_lines)
    removed_changes = sum(
        1
        for item in (stats.get("changes") or [])
        if isinstance(item, dict)
        and str(item.get("action") or "") in {"removed", "removed_dir"}
    )
    footer = ""
    if removed_changes:
        footer = f"本轮 {removed_changes:,} 条清理明细已记录到 Web 运行记录。"

    fields: list[tuple[object, object]] = [
        (
            "状态",
            f"{_strm_result_status(stats, partial=partial, stopped=stopped)}"
            f"（耗时 {elapsed:.2f}s / {source_count:,} 来源）",
        ),
        (
            "扫描",
            f"{_strm_count(stats, 'directories'):,} 目录 · "
            f"{_strm_count(stats, 'scanned_files'):,} 文件",
        ),
        (
            "云端请求",
            f"{_strm_count(stats, 'directory_requests'):,} 次请求 · "
            f"{_strm_count(stats, 'scan_pages'):,} 页 · "
            f"总重试 {_strm_count(stats, 'read_retries'):,} 次"
            f"（限流重试 {_strm_count(stats, 'rate_limit_retries'):,} 次）",
        ),
        (
            "STRM",
            f"{_strm_count(stats, 'created'):,} 新建 · "
            f"{_strm_count(stats, 'updated'):,} 更新 · "
            f"{_strm_count(stats, 'skipped'):,} 跳过 · "
            f"{_strm_count(stats, 'failed'):,} 失败",
        ),
        (
            "元数据",
            f"{_strm_count(stats, 'metadata_generated'):,} 更新 · "
            f"{_strm_count(stats, 'metadata_queued'):,} 后台排队",
        ),
        ("清理", _strm_cleanup_text(stats)),
        ("媒体库", refresh_text),
    ]
    read_wait_seconds = _strm_seconds(stats, "read_wait_seconds")
    read_wait_max_seconds = _strm_seconds(stats, "read_wait_max_seconds")
    if (
        _strm_count(stats, "read_wait_count")
        or read_wait_seconds > 0
        or read_wait_max_seconds > 0
    ):
        fields.append((
            "准入等待",
            f"多线程累计等待 {read_wait_seconds:.3f}s · "
            f"最长单次 {read_wait_max_seconds:.3f}s",
        ))
    if source_overview:
        fields.append(("来源概览", source_overview))

    return NotificationEvent(
        "光鸭 STRM 同步全部完成" if not (partial or stopped) else "光鸭 STRM 同步结束",
        layout="compact_report",
        field_emojis=False,
        fields=tuple(fields),
        lines=lines,
        footer=footer,
    )


def _deliver_strm_terminal(
    chat_id: object,
    event: NotificationEvent,
    progress_handle: TelegramProgress | None = None,
) -> bool:
    """只交付一条 STRM 终态；进度句柄负责失败持久化与重启恢复。"""
    finisher = getattr(progress_handle, "finish", None)
    if callable(finisher):
        return bool(finisher(render_event(event)))
    return send_event_result(event, chat_id=str(chat_id)).ok


def _do_sync(chat_id, progress_handle=None, sync_mode: str = "full"):
    """后台执行 STRM 同步，统一走调度器锁、记录与媒体库刷新。"""
    global _sync_running
    try:
        from app.modules.scheduler import get_scheduler

        scheduler = get_scheduler()
        progress = _make_strm_progress_editor(
            _bot or get_bot(), str(chat_id), progress_handle, active_progress=scheduler.active_progress,
        )
        bind_run = getattr(progress_handle, "bind_task_run", None)
        result = scheduler.run_blocking(
            "telegram", on_progress=progress, sync_mode=sync_mode,
            on_run_started=partial(bind_run, "strm_sync") if callable(bind_run) else None,
        )
        if result.get("ok"):
            if progress_handle is not None:
                source_message = getattr(progress_handle, "source_message", None)
                removed = progress_handle.dismiss_source_message()
                if source_message is not None and not removed:
                    _edit_write_confirmation_message(
                        _bot or get_bot(),
                        source_message,
                        "STRM 同步已完成",
                        "确认按钮已失效，结果见下方汇总。",
                    )
            stats = result["stats"]
            source_results = [
                source
                for source in (result.get("sources") or [])
                if isinstance(source, dict)
            ]
            _deliver_strm_terminal(
                chat_id,
                _strm_summary_event(result, stats, len(source_results), source_results),
                progress_handle,
            )
        else:
            error = result.get("error", "未知错误")
            busy = error == "STRM 同步任务正在运行"
            detail = (
                "已有 STRM 同步正在运行，本次未启动，请等待结果。"
                if busy
                else str(result.get("error") or "请检查配置后重新发起。")
            )
            source_message = getattr(progress_handle, "source_message", None)
            if source_message is not None:
                _edit_write_confirmation_message(
                    _bot or get_bot(),
                    source_message,
                    "STRM 同步未启动",
                    detail,
                )
            _deliver_strm_terminal(
                chat_id,
                NotificationEvent(
                    "STRM 同步未启动" if busy else "STRM 同步失败",
                    layout="relaxed",
                    fields=() if busy else (("错误原因", error),),
                    lines=(detail,) if busy else (),
                ),
                progress_handle,
            )
    except Exception as e:
        logger.error("STRM 同步失败: %s", e)
        source_message = getattr(progress_handle, "source_message", None)
        if source_message is not None:
            _edit_write_confirmation_message(
                _bot or get_bot(),
                source_message,
                "STRM 同步失败",
                "执行过程中发生异常，请查看日志后重试。",
            )
        _deliver_strm_terminal(
            chat_id,
            NotificationEvent(
                "STRM 同步失败",
                layout="relaxed",
                fields=(("错误原因", e),),
            ),
            progress_handle,
        )
    finally:
        _sync_running = False
        if _task_lock.locked():
            _task_lock.release()


def _organize_terminal_progress(state: dict) -> str:
    status = str(state.get("status") or "failed")
    stats = state.get("stats") if isinstance(state.get("stats"), dict) else {}
    title = {
        "completed": "光鸭整理完成",
        "partial": "光鸭整理部分完成",
        "stopped": "光鸭整理已停止",
        "failed": "光鸭整理失败",
    }.get(status, "光鸭整理已结束")
    counts = (
        f"视频 {int(stats.get('total', 0) or 0)} · "
        f"已移动 {int(stats.get('moved', 0) or 0)} · "
        f"需确认 {int(stats.get('need_confirm', 0) or 0)} · "
        f"失败 {int(stats.get('failed', 0) or 0)}"
    )
    lines = [f"<b>{html.escape(title)}</b>", html.escape(counts)]
    error = str(state.get("error") or "").strip()
    if error:
        lines.append(f"说明：{html.escape(error[:500])}")
    return "\n".join(lines)


def _detach_organize_confirmation(
    progress: TelegramProgress | None,
    *,
    accepted_title: str,
) -> None:
    if progress is None:
        return
    source_message = getattr(progress, "source_message", None)
    dismiss_source = getattr(progress, "dismiss_source_message", None)
    if not callable(dismiss_source):
        return
    removed = dismiss_source()
    if source_message is not None and not removed:
        progress_bot = getattr(progress, "bot", None) or _bot or get_bot()
        _edit_write_confirmation_message(
            progress_bot,
            source_message,
            accepted_title,
            "确认按钮已失效，任务正在后台执行。",
        )


def _show_organize_admission_failure(
    progress: TelegramProgress, title: str, detail: str, *,
    error_code: str = "", user_id: str = "",
) -> bool:
    """结束仍在等待受理的原卡，调用方无需再发送一张失败卡。"""
    from app.clients.guangya import GuangYaLoginRequired

    source = progress.source_message
    if not isinstance(getattr(source, "message_id", None), int):
        return False
    if error_code == GuangYaLoginRequired.code and user_id:
        _show_organize_login_check(progress.bot, progress.telebot, source, user_id, detail)
    else:
        _edit_write_confirmation_message(progress.bot, source, title, detail, fallback_to_topic=True)
    return True


def _begin_organize_progress(
    progress: TelegramProgress, title: str, detail: str, *, repeat_typing: bool = True,
    task_run: tuple[str, int] | None = None,
) -> None:
    if not progress.mode:
        try:
            progress.begin(
                f"<b>{html.escape(title)}</b>\n{html.escape(detail)}",
                repeat_typing=repeat_typing,
                task_run=task_run,
            )
        except Exception as exc:
            logger.warning("Telegram 整理进度启动失败 type=%s", type(exc).__name__)


def _run_guangya_organize_stage(
    chat_id: object,
    sources: list[dict[str, str]],
    dst: str,
    progress: TelegramProgress | None,
    *,
    notify_results: bool,
    progress_title: str,
) -> dict:
    from dataclasses import replace

    from app.modules.organize import OrganizeRules
    from app.modules.organize_tasks import get_organize_manager

    manager = get_organize_manager()
    rules = OrganizeRules.from_config(dst)
    if not notify_results:
        rules = replace(
            rules,
            notify_enabled=False,
            library_notify=False,
            strm_detail_notify=False,
        )
    thread_id = getattr(progress, "message_thread_id", None)
    if thread_id is None:
        thread_id = _telegram_thread_id(getattr(progress, "source_message", None))
    delivery_route = normalize_delivery_route({
        "chat_id": chat_id, "message_thread_id": thread_id,
    }) if thread_id is not None else {}
    result = manager.start(
        sources,
        rules,
        trigger_type="telegram",
        chat_id=str(chat_id),
        delivery_route=delivery_route or None,
    )
    task_id = str(result.get("task_id") or "").strip()
    admitted = bool(result.get("ok"))
    if not admitted or not task_id:
        return {
            "status": "failed",
            "admitted": False,
            "error": _ORGANIZE_ADMISSION_UNKNOWN if admitted else str(result.get("error") or "光鸭整理未能启动"),
            "error_code": str(result.get("error_code") or ""),
            "notification_sent": False,
            "stats": {},
        }
    if progress is not None:
        run_id = result.get("run_id")
        _begin_organize_progress(
            progress, progress_title, f"范围：{len(sources)} 个来源目录", repeat_typing=False,
            task_run=("guangya_organize", run_id) if isinstance(run_id, int) and run_id > 0 else None,
        )
    _detach_organize_confirmation(progress, accepted_title="整理任务已接纳")

    last_state = ""
    while True:
        state = manager.task_result(task_id)
        if state is None:
            state = {
                "id": task_id,
                "status": "failed",
                "error": "整理任务状态不可恢复，请前往整理日志核对结果",
                "notification_sent": False,
                "stats": {},
            }
        status = str(state.get("status") or "")
        current = str(state.get("current_source") or "")
        group_index, group_total, group_name, _stage = _organize_group_progress(state)
        marker = (
            f"{status}:{current}:{group_index}/{group_total}:{group_name}"
            if group_total
            else f"{status}:{current}:{state.get('message', '')}"
        )
        if (
            progress is not None
            and marker != last_state
            and status in {"running", "stopping"}
        ):
            current_line = f"\n当前：{html.escape(current)}" if current else ""
            group_line = ""
            if group_total:
                group_line = f"\n媒体目录：{group_index}/{group_total}"
                if group_name:
                    group_line += f" · {html.escape(group_name)}"
            progress.update(
                f"<b>{html.escape(progress_title)}</b>\n"
                f"任务：{html.escape(task_id)}\n"
                f"范围：{len(sources)} 个来源目录{current_line}{group_line}"
            )
            last_state = marker
        if status not in {"running", "stopping"}:
            return state
        time.sleep(1.0)


def _run_local_organize_stage(
    progress: TelegramProgress | None,
    *,
    progress_title: str,
    keep_confirmation: bool = False,
) -> dict:
    from app.modules.local_media_scheduler import get_local_media_scheduler

    scheduler = get_local_media_scheduler()
    was_running = bool(scheduler.status().get("running"))
    scan_result = scheduler.enqueue_manual_scan_candidates(
        silent=True,
        capture_results=True,
    )
    if scan_result.get("task_ids") and not was_running:
        scheduler.start()
    if progress is not None:
        _begin_organize_progress(progress, progress_title, "按当前整理规则检查本地下载目录。")
    if not keep_confirmation:
        _detach_organize_confirmation(progress, accepted_title="本地整理任务已接纳")

    task_ids = [int(item) for item in (scan_result.get("task_ids") or [])]
    last_marker = ""
    while task_ids:
        tasks = [
            local_media_repo.get_local_media_task(task_id, owner="admin") for task_id in task_ids
        ]
        statuses = [
            str(task.status) if task is not None else "failed" for task in tasks
        ]
        active = sum(
            status not in {"completed", "failed", "requires_manual"}
            for status in statuses
        )
        marker = ":".join(statuses)
        if progress is not None and marker != last_marker:
            completed = statuses.count("completed")
            review = statuses.count("requires_manual")
            failed = statuses.count("failed")
            progress.update(
                f"<b>{html.escape(progress_title)}</b>\n"
                f"候选：{len(task_ids)} 个\n"
                f"进度：{completed + review + failed}/{len(task_ids)} 完成"
                f" · {review} 待确认 · {failed} 失败"
            )
            last_marker = marker
        if not active:
            break
        time.sleep(1.0)

    completed = 0
    requires_manual = 0
    failed = 0
    moved_items = 0
    skipped_items = 0
    already_in_place_items = 0
    task_results: dict[int, dict] = {}
    task_outcomes: list[dict] = []
    from app.modules.local_media_outcomes import local_media_task_outcome
    from app.modules.local_media_scan_runs import finish_local_media_scan_report

    take_result = getattr(scheduler, "take_captured_task_result", None)
    for task_id in task_ids:
        task = local_media_repo.get_local_media_task(task_id, owner="admin")
        status = str(getattr(task, "status", "failed"))
        completed += int(status == "completed")
        requires_manual += int(status == "requires_manual")
        failed += int(status == "failed")
        captured_result = take_result(task_id) if callable(take_result) else None
        if status == "requires_manual":
            task_results[task_id] = (
                captured_result
                if isinstance(captured_result, dict)
                else {"status": "requires_manual"}
            )
        outcome = local_media_task_outcome(
            task, local_media_repo.list_local_media_task_items(task_id, owner="admin")
        )
        task_outcomes.append({"task_id": task_id, "status": status, **outcome})
        moved_items += int(outcome["archived_video_count"])
        skipped_items += int(outcome["skipped_video_count"])
        already_in_place_items += int(outcome["already_in_place_video_count"])
    source_errors = [item["message"] for item in scan_result.get("scan_errors", [])]
    summary = {
        **scan_result,
        "completed": completed,
        "requires_manual": requires_manual,
        "failed": failed,
        "moved_items": moved_items,
        "skipped_items": skipped_items,
        "already_in_place_items": already_in_place_items,
        "source_errors": source_errors,
        "task_results": task_results,
        "task_outcomes": task_outcomes,
    }
    if summary.get("scan_recorded") is False:
        summary["report_saved"] = False
    elif summary.get("scan_ref"):
        try:
            finish_local_media_scan_report(str(summary["scan_ref"]), summary, owner="admin")
        except Exception as exc:  # noqa: BLE001 - report persistence is not the task outcome
            # 保存查询回执失败不能把真实已结束的整理任务改报“整理失败”。
            logger.warning("本地扫描通知结果保存失败 type=%s", type(exc).__name__)
            summary["report_saved"] = False
    return summary


def _local_organize_file_summary(summary: dict, *, skip_label: str) -> str:
    moved = int(summary.get("moved_items", 0) or 0)
    skipped = int(summary.get("skipped_items", 0) or 0)
    already_in_place = int(summary.get("already_in_place_items", 0) or 0)
    details = [f"{moved:,} 已归档"]
    if already_in_place:
        details.append(f"{already_in_place:,} 已归位（无需移动）")
    if skipped or not already_in_place:
        details.append(f"{skipped:,} {skip_label}")
    return " · ".join(details)


def _local_organize_event(summary: dict) -> NotificationEvent:
    from app.modules.local_media_outcomes import local_media_archive_stage

    attention = bool(
        int(summary.get("requires_manual", 0) or 0)
        or int(summary.get("failed", 0) or 0)
        or summary.get("source_errors")
    )
    lines = [f"• {message}" for message in list(summary.get("source_errors") or [])[:5]]
    if not int(summary.get("candidate_count", 0) or 0) and not summary.get("source_errors"):
        lines.append("下载目录中暂未发现可整理的媒体候选。")
    labels = {
        "archived": "已归档",
        "already_in_place": "已归位，无需移动",
        "conflict_skipped": "冲突跳过（本次未归档）",
        "partial": "部分归档/跳过，详见批次明细",
        "preview_only": "仅预览（本次未归档）",
        "unknown": "任务已结束，文件结果未记录",
        "failed": "执行失败",
    }
    outcomes = list(summary.get("task_outcomes") or [])
    for item in outcomes[:4]:
        name = str(item.get("original_filename") or "未命名文件")
        kind = str(item.get("file_outcome") or "")
        if item.get("status") == "requires_manual":
            label = "待确认（未归档）"
        elif kind == "partial" and item.get("already_in_place_video_count"):
            _, label = local_media_archive_stage(item)
        else:
            label = labels.get(kind, "仍在处理中")
        lines.append(f"• {name[:160]}：{label}")
    if len(outcomes) > 4:
        lines.append(f"…另有 {len(outcomes) - 4} 项，可按本地扫描编号查看完整明细。")
    if int(summary.get("skipped_items", 0) or 0):
        lines.append("任务已结束包含冲突跳过；‘已结束’与‘已归档’不是同一计数。")
    if summary.get("scan_recorded") is False:
        lines.append("本次批次回执未保存，请勿用上一次扫描替代；以下文件结果来自本次实际执行。")
    elif summary.get("report_saved") is False:
        lines.append("本条通知的结果快照未保存，后续查询仅能读取任务当前状态。")
    scan_fields = (("本地扫描", str(summary["scan_ref"])),) if summary.get("scan_ref") else ()
    return NotificationEvent(
        "本地下载扫描失败" if summary.get("scan_status") == "failed" else
        "本地下载整理部分完成" if attention else "本地下载整理完成",
        layout="relaxed",
        fields=(
            *scan_fields,
            ("状态", "需要处理" if attention else "处理结束"),
            (
                "来源",
                f"{int(summary.get('scanned_sources', 0) or 0):,} 已扫描 · "
                f"{int(summary.get('source_count', 0) or 0):,} 已配置",
            ),
            ("候选", f"{int(summary.get('candidate_count', 0) or 0):,} 个"),
            (
                "任务",
                f"{int(summary.get('completed', 0) or 0):,} 已结束 · "
                f"{int(summary.get('requires_manual', 0) or 0):,} 待确认 · "
                f"{int(summary.get('failed', 0) or 0):,} 失败",
            ),
            ("文件", _local_organize_file_summary(summary, skip_label="按冲突策略跳过")),
        ),
        lines=tuple(lines),
        footer=(
            "本地待确认项目将继续发送候选卡；若未收到，"
            "请前往 Web「本地媒体 → 待确认」处理。"
            if int(summary.get("requires_manual", 0) or 0)
            else ""
        ),
    )


def _all_organize_event(cloud_state: dict, local_summary: dict) -> NotificationEvent:
    cloud_status = str(cloud_state.get("status") or "failed")
    cloud_stats = (
        cloud_state.get("stats") if isinstance(cloud_state.get("stats"), dict) else {}
    )
    cloud_need_confirm = int(cloud_stats.get("need_confirm", 0) or 0)
    cloud_failed = int(cloud_stats.get("failed", 0) or 0)
    cloud_skipped = int(cloud_stats.get("skipped", 0) or 0)
    cloud_scan_incomplete = bool(
        cloud_stats.get("scan_errors")
        or cloud_stats.get("scan_limited")
        or cloud_stats.get("scan_complete") is False
    )
    local_attention = bool(
        int(local_summary.get("requires_manual", 0) or 0)
        or int(local_summary.get("failed", 0) or 0)
        or local_summary.get("source_errors")
    )
    lines: list[str] = []
    cloud_error = str(cloud_state.get("error") or "").strip()
    if cloud_error:
        lines.append(f"光鸭：{cloud_error[:300]}")
    lines.extend(
        f"本地：{message}"
        for message in list(local_summary.get("source_errors") or [])[:4]
    )
    if local_summary.get("scan_recorded") is False:
        lines.append("本地扫描回执未保存，请勿用上一次扫描替代；任务仍按实际结果统计。")
    strm = cloud_stats.get("strm") if isinstance(cloud_stats.get("strm"), dict) else {}
    strm_text = "未触发"
    if strm:
        strm_text = (
            "已触发" if strm.get("ok") else str(strm.get("error") or "未完成")[:120]
        )
    strm_attention = bool(strm and not strm.get("ok") and not strm.get("skipped"))
    attention = bool(
        cloud_status != "completed"
        or cloud_need_confirm
        or cloud_failed
        or cloud_skipped
        or cloud_scan_incomplete
        or strm_attention
        or local_attention
    )
    footer = "全部整理按“光鸭云盘 → 本地下载”顺序执行。"
    pending_sources: list[str] = []
    if cloud_need_confirm:
        pending_sources.append("光鸭")
    if int(local_summary.get("requires_manual", 0) or 0):
        pending_sources.append("本地")
    if pending_sources:
        footer += (
            f"\n\n{'、'.join(pending_sources)}待确认项目将继续发送候选卡；"
            "若未收到，请前往 Web 待确认队列继续处理。"
        )
    local_scan_fields = (
        (("本地扫描", str(local_summary["scan_ref"])),)
        if local_summary.get("scan_ref") else ()
    )
    return NotificationEvent(
        "全部整理部分完成" if attention else "全部整理完成",
        layout="relaxed",
        fields=(
            *local_scan_fields,
            ("状态", "需要处理" if attention else "全部完成"),
            (
                "光鸭云盘",
                f"{int(cloud_stats.get('moved', 0) or 0):,} 已移动 · "
                f"{int(cloud_stats.get('need_confirm', 0) or 0):,} 待确认 · "
                f"{int(cloud_stats.get('failed', 0) or 0):,} 失败",
            ),
            ("STRM", strm_text),
            (
                "本地下载",
                f"{int(local_summary.get('completed', 0) or 0):,} 已结束 · "
                f"{int(local_summary.get('requires_manual', 0) or 0):,} 待确认 · "
                f"{int(local_summary.get('failed', 0) or 0):,} 失败",
            ),
            ("本地文件", _local_organize_file_summary(local_summary, skip_label="冲突跳过")),
        ),
        lines=tuple(lines),
        footer=footer,
    )


def _notify_local_organize_confirmations(summary: dict, chat_id: object) -> int:
    """只发送本地 requires_manual 候选卡，保持批量完成通知静音。"""
    from app.modules.local_media_notifications import notify_local_media_task

    raw_results = summary.get("task_results")
    task_results: dict[int | str, Any] = raw_results if isinstance(raw_results, dict) else {}
    delivered = 0
    seen: set[int] = set()
    for raw_task_id in summary.get("task_ids") or []:
        try:
            task_id = int(raw_task_id)
        except (TypeError, ValueError):
            continue
        if task_id <= 0 or task_id in seen:
            continue
        seen.add(task_id)
        task = local_media_repo.get_local_media_task(task_id, owner="admin")
        if str(getattr(task, "status", "")) != "requires_manual":
            continue
        result = task_results.get(task_id, task_results.get(str(task_id)))
        if not isinstance(result, dict):
            result = {"status": "requires_manual"}
        try:
            delivered += int(
                notify_local_media_task(
                        task_id,
                        result,
                        owner="admin",
                        chat_id=str(chat_id),
                    )
            )
        except Exception as exc:
            logger.warning(
                "Telegram 本地整理待确认通知失败 task=%s type=%s",
                task_id,
                type(exc).__name__,
            )
    return delivered


def _do_organize(
    chat_id,
    sources: list[dict[str, str]],
    dst: str,
    progress: TelegramProgress | None = None,
    user_id: str = "",
):
    """后台执行光鸭多源整理，业务终态后先释放互斥再收尾临时进度。"""
    global _organize_running
    slot_released = False

    def release_maintenance_slot() -> None:
        nonlocal slot_released
        global _organize_running
        if slot_released:
            return
        _organize_running = False
        if _task_lock.locked():
            _task_lock.release()
        slot_released = True

    try:
        state = _run_guangya_organize_stage(
            chat_id,
            sources,
            dst,
            progress,
            notify_results=True,
            progress_title="光鸭整理进行中",
        )
        release_maintenance_slot()
        if progress is not None:
            if state.get("admitted") is False and _show_organize_admission_failure(
                progress, "光鸭整理未启动", state["error"],
                error_code=state["error_code"], user_id=user_id,
            ):
                return
            try:
                summary, summary_id = organize_summary_delivery(
                    str(state.get("id") or ""), chat_id, progress.message_thread_id,
                )
            except Exception as exc:
                logger.info("Telegram 整理汇总投递状态读取失败 type=%s", type(exc).__name__)
                summary, summary_id = "pending", 0
            if summary == "absent":
                progress.finish(_organize_terminal_progress(state))
            elif summary == "owned":
                if summary_id and summary_id == progress.message_id:
                    progress.handoff()
                else:
                    progress.dismiss(cleanup_only=True)
            elif progress.defer_to_organize_summary():
                _start_progress_recovery_for(progress)
        elif str(state.get("status") or "") == "failed":
            send_event_result(
                NotificationEvent(
                    "整理失败",
                    fields=(
                        (
                            "错误原因",
                            str(state.get("error") or "任务未能正常启动"),
                        ),
                    ),
                    layout="relaxed",
                ),
                chat_id=str(chat_id),
            )
    except Exception as exc:
        logger.error("Telegram 整理启动失败 type=%s", type(exc).__name__)
        release_maintenance_slot()
        if progress is not None:
            if not _show_organize_admission_failure(progress, "光鸭整理未启动", _ORGANIZE_ADMISSION_UNKNOWN):
                progress.finish("<b>光鸭整理失败</b>\n请使用 /status 或查看整理日志核对任务状态。")
        else:
            send_event_result(
                NotificationEvent(
                    "整理失败",
                    fields=(("错误原因", "任务未能正常启动"),),
                    layout="relaxed",
                ),
                chat_id=str(chat_id),
            )
    finally:
        release_maintenance_slot()


def _do_organize_local(chat_id, progress: TelegramProgress | None = None) -> None:
    global _local_organize_running
    try:
        summary = _run_local_organize_stage(
            progress,
            progress_title="本地下载整理进行中",
        )
        event = _local_organize_event(summary)
        if progress is not None:
            progress.finish(render_event(event))
        else:
            send_event_result(event, chat_id=str(chat_id))
        _notify_local_organize_confirmations(summary, str(chat_id))
    except Exception as exc:
        logger.error("Telegram 本地整理失败 type=%s", type(exc).__name__)
        if progress is not None:
            if not _show_organize_admission_failure(progress, "本地下载整理未启动", _ORGANIZE_ADMISSION_UNKNOWN):
                progress.finish("<b>本地下载整理失败</b>\n任务执行异常，请查看日志后重试。")
        else:
            send_event_result(
                NotificationEvent(
                    "本地下载整理失败",
                    fields=(("错误原因", "任务执行异常，请查看日志后重试"),),
                    layout="relaxed",
                ),
                chat_id=str(chat_id),
            )
    finally:
        _local_organize_running = False
        if _task_lock.locked():
            _task_lock.release()


def _do_organize_all(
    chat_id,
    sources: list[dict[str, str]],
    dst: str,
    progress: TelegramProgress | None = None,
    user_id: str = "",
) -> None:
    global _organize_running, _local_organize_running
    cloud_confirmation_closed = False
    local_title = "全部整理 · 阶段 2/2 · 本地下载"
    try:
        cloud_state = _run_guangya_organize_stage(
            chat_id,
            sources,
            dst,
            progress,
            notify_results=False,
            progress_title="全部整理 · 阶段 1/2 · 光鸭云盘",
        )
        if progress is not None:
            if cloud_state.get("admitted") is False:
                cloud_confirmation_closed = _show_organize_admission_failure(
                    progress, "光鸭整理未启动", f"{cloud_state['error']}\n本地下载阶段将继续。",
                    error_code=cloud_state["error_code"], user_id=user_id,
                )
            else:
                progress.update(f"<b>{local_title}</b>\n正在扫描已有媒体并创建本地归档任务…")
        local_summary = _run_local_organize_stage(
            progress,
            progress_title=local_title,
            keep_confirmation=cloud_confirmation_closed,
        )
        event = (
            _local_organize_event(local_summary) if cloud_confirmation_closed
            else _all_organize_event(cloud_state, local_summary)
        )
        if progress is not None:
            progress.finish(render_event(event))
        else:
            send_event_result(event, chat_id=str(chat_id))
        cloud_stats = (
            cloud_state.get("stats")
            if isinstance(cloud_state.get("stats"), dict)
            else {}
        )
        if cloud_stats.get("confirmation_groups"):
            try:
                from app.modules.organize import Organizer, OrganizeRules

                Organizer.notify_task_confirmations(
                    cloud_stats,
                    OrganizeRules.from_config(dst),
                    source_name=f"{len(sources)} 个源目录",
                    chat_id=str(chat_id),
                )
            except Exception as exc:
                logger.warning(
                    "Telegram 全部整理待确认通知失败 type=%s",
                    type(exc).__name__,
                )
        _notify_local_organize_confirmations(local_summary, str(chat_id))
    except Exception as exc:
        logger.error("Telegram 全部整理失败 type=%s", type(exc).__name__)
        if progress is not None:
            if cloud_confirmation_closed:
                progress.finish("<b>本地下载整理失败</b>\n任务执行异常，请查看日志后重试。")
            elif not _show_organize_admission_failure(progress, "全部整理未启动", _ORGANIZE_ADMISSION_UNKNOWN):
                progress.finish("<b>全部整理失败</b>\n任务执行异常，请查看日志后重试。")
        else:
            send_event_result(
                NotificationEvent(
                    "全部整理失败",
                    fields=(("错误原因", "任务执行异常，请查看日志后重试"),),
                    layout="relaxed",
                ),
                chat_id=str(chat_id),
            )
    finally:
        _organize_running = False
        _local_organize_running = False
        if _task_lock.locked():
            _task_lock.release()


def start_bot_blocking(stop_event: threading.Event | None = None):
    """阻塞式启动共享 Bot polling（在单独线程调用）。"""
    if stop_event is not None and stop_event.is_set():
        return
    bot = init_bot(stop_event=stop_event)
    if bot is None or (stop_event is not None and stop_event.is_set()):
        return
    delay = 1.0
    effective_stop = stop_event or threading.Event()
    while not effective_stop.is_set():
        _ensure_command_menu(bot)
        logger.debug("TG Bot 启动 polling")
        try:
            bot.infinity_polling(timeout=60, long_polling_timeout=30)
            if stop_event is None or not stop_event.is_set():
                logger.warning("TG Bot polling 意外结束，准备自动重连")
        except Exception as exc:
            log_throttled(
                logger,
                logging.ERROR,
                f"tg-bot-polling:{type(exc).__name__}",
                "TG Bot polling 异常退出 type=%s，将自动重连",
                type(exc).__name__,
            )
        if effective_stop.wait(delay):
            break
        delay = min(30.0, delay * 2)


def _start_bot_locked() -> bool:
    """在生命周期控制锁内启动 polling 线程。"""
    global _bot_thread, _bot_thread_stop
    with _lifecycle_lock:
        if _bot_thread and _bot_thread.is_alive():
            return False
        from app.bot.agent_adapter import AGENT_EXECUTOR

        if not AGENT_EXECUTOR.start():
            return False
        stop_event = threading.Event()
        thread = threading.Thread(
            target=start_bot_blocking,
            args=(stop_event,),
            name="telegram-bot",
            daemon=True,
        )
        _bot_thread_stop = stop_event
        _bot_thread = thread
        try:
            thread.start()
        except Exception:
            if _bot_thread is thread:
                _bot_thread = None
            if _bot_thread_stop is stop_event:
                _bot_thread_stop = None
            raise
        return True


def start_bot() -> bool:
    """幂等启动 polling 线程，供 lifespan 和配置热更新调用。"""
    with _lifecycle_control_lock:
        return _configuration_complete() and _start_bot_locked()


def _stop_bot_locked(timeout: float = 5.0, *, cancel_operations: bool = True) -> bool:
    """在生命周期控制锁内停止 polling 与恢复线程。"""
    global _bot, _bot_thread, _bot_thread_stop, _registered_bot_id
    global _progress_recovery_thread, _progress_recovery_stop
    with _lifecycle_lock:
        bot = _bot
        thread = _bot_thread
        thread_stop = _bot_thread_stop
        recovery_thread = _progress_recovery_thread
        recovery_stop = _progress_recovery_stop
        if thread_stop is not None:
            thread_stop.set()
        qr_done = guangya_qr.invalidate()
    if recovery_stop is not None:
        recovery_stop.set()
    from app.bot import magnet_batch
    from app.bot.agent_adapter import AGENT_EXECUTOR

    agent_finished = AGENT_EXECUTOR.stop(timeout=timeout, cancel_queries=cancel_operations)
    magnets_finished = magnet_batch.EXECUTOR.stop(timeout=timeout, cancel_queries=cancel_operations)
    if bot is not None:
        try:
            if cancel_operations:
                from app.bot.progress import cancel_active_operations

                cancel_active_operations(
                    "服务正在停止，本次操作已结束；启动完成后可重新发起。"
                )
        except Exception as exc:
            logger.warning("收尾 Telegram 长任务失败 type=%s", type(exc).__name__)
    if bot is not None:
        try:
            bot.stop_polling()
            logger.info("TG Bot polling 已停止")
        except Exception as exc:
            logger.warning("停止 TG Bot polling 失败 type=%s", type(exc).__name__)
    if thread and thread.is_alive() and thread is not threading.current_thread():
        thread.join(timeout=timeout)
    if (
        recovery_thread
        and recovery_thread.is_alive()
        and recovery_thread is not threading.current_thread()
    ):
        recovery_thread.join(timeout=timeout)
    with _lifecycle_lock:
        thread_finished = not thread or not thread.is_alive()
        recovery_finished = not recovery_thread or not recovery_thread.is_alive()
        if thread is None:
            if _bot is bot:
                _bot = None
        elif _bot_thread is thread and thread_finished:
            _bot_thread = None
            if _bot_thread_stop is thread_stop:
                _bot_thread_stop = None
            # 只有当前代 polling 已退出时，才清理它可能在 stop 快照后设置的 bot。
            _bot = None
        if _progress_recovery_thread is recovery_thread and recovery_finished:
            _progress_recovery_thread = None
        if _progress_recovery_stop is recovery_stop and recovery_finished:
            _progress_recovery_stop = None
        if thread_finished and recovery_finished:
            # notifier 可能复用同一个 TeleBot 对象；每次 polling 新代都必须
            # 重新创建终态重投/恢复 generation，不能只依赖对象 identity。
            _registered_bot_id = None
    try:
        from app.modules.telegram_resource_search import (
            shutdown_telegram_indexer_worker,
        )

        indexer_finished = shutdown_telegram_indexer_worker(timeout=timeout) is True
    except Exception as exc:
        indexer_finished = False
        logger.warning("停止 Telegram 资源站服务失败 type=%s", type(exc).__name__)
    qr_finished = qr_done is None or qr_done.wait(timeout)
    return thread_finished and recovery_finished and agent_finished and magnets_finished and indexer_finished and qr_finished


def stop_bot(timeout: float = 5.0) -> bool:
    """停止 Telegram 长轮询，并汇总 polling、恢复与资源站 worker 的关停结果。"""
    global _bot_reload_pending
    with _lifecycle_control_lock:
        _bot_reload_pending = False
        return _stop_bot_locked(timeout=timeout)


def restart_bot(*, only_if_pending: bool = False) -> bool:
    """切换到最新设置。禁用时停止即完成，未完成的切换可再次保存重试。"""
    global _registered_bot_id, _command_menu_bot_id, _bot_reload_pending
    from app.notifier import reset

    with _lifecycle_control_lock:
        if only_if_pending and not _bot_reload_pending:
            return True
        _bot_reload_pending = True
        if not _stop_bot_locked(cancel_operations=False):
            logger.error("Telegram Bot 旧运行时尚未完全退出，已取消热重启")
            return False
        reset()
        with _lifecycle_lock:
            _registered_bot_id = None
            _command_menu_bot_id = None
        if _configuration_complete() and not _start_bot_locked():
            return False
        _bot_reload_pending = False
        return True
