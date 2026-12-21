"""由 Telegram 私聊发起的光鸭短时扫码会话。"""
from __future__ import annotations

from base64 import b64decode
from collections.abc import Callable
from dataclasses import dataclass, field
from io import BytesIO
from secrets import token_urlsafe
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any

from app.bot.telegram_compat import call_telegram_edit
from app.config import get_many
from app.logger import get_logger
from app.modules import guangya_login
from app.notifier import call_telegram_delivery

logger = get_logger(__name__)

CANCEL_PREFIX = "gyq:c:"
PRIVATE_ONLY = "光鸭扫码登录仅供已配置的管理员在 Bot 私聊使用。"
EXPIRED_BUTTON = "扫码按钮已失效，请重新发送 /gylogin。"
ACCOUNT_NOTICE = "扫码将在当前 MediaFlux 实例绑定或更换光鸭账号，请在光鸭 App 确认前核对账号。"
_RETRY = "如需继续，请重新发送 /gylogin。"
_RECEIPTS = {
    "completed": ("光鸭登录成功", "如需整理，请重新发送 /organize 并确认整理范围。"),
    "cancelled": ("光鸭扫码登录已取消", _RETRY),
    "expired": ("光鸭登录二维码已过期", _RETRY),
    "denied": ("光鸭扫码授权未通过", _RETRY),
    "stale": ("本次光鸭扫码已失效", _RETRY),
    "failed": ("光鸭扫码登录失败", _RETRY),
}
# 删除失败时用无内容的 64×64 PNG 覆盖原二维码。
_BLANK_PHOTO = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAAAAACPAi4CAAAAKklEQVR4nO3MQREAAAwCIKPYP6Uh9ttB"
    "ANKjCAQCgUAgEAgEAoFAIPgeDAQPAB9CZRSnAAAAAElFTkSuQmCC"
)


@dataclass(frozen=True, repr=False, slots=True)
class _Runtime:
    bot: Any
    token: str
    generation: str = field(default_factory=lambda: token_urlsafe(16))


@dataclass(repr=False, slots=True)
class _Login:
    runtime: _Runtime
    chat_id: int
    thread_id: int | None
    source_id: int
    cancel_data: str = field(default_factory=lambda: CANCEL_PREFIX + token_urlsafe(16))
    stop: Event = field(default_factory=Event)
    done: Event = field(default_factory=Event)
    photo_id: int = 0
    deadline: float = 0

    @property
    def owner(self) -> str:
        return f"tg:{self.chat_id}:{self.chat_id}"


_lock = Lock()
_runtime: _Runtime | None = None
_active: _Login | None = None


def activate(bot) -> None:
    global _runtime
    with _lock:
        if _active is not None:
            _active.stop.set()
        _runtime = _Runtime(bot, getattr(bot, "token", ""))


def invalidate() -> Event | None:
    global _runtime
    with _lock:
        _runtime = None
        if _active is not None:
            _active.stop.set()
            return _active.done
    return None


def _configuration_matches(runtime: _Runtime, chat_id: int) -> bool:
    settings = get_many(("TG_BOT_TOKEN", "TG_CHAT_ID"))
    return bool(
        runtime.token and runtime.token == runtime.bot.token == settings["TG_BOT_TOKEN"].strip()
        and str(chat_id) == settings["TG_CHAT_ID"].strip()
    )


def _private_runtime(bot, chat, user_id) -> _Runtime | None:
    chat_id = getattr(chat, "id", None)
    if (getattr(chat, "type", None) != "private" or type(chat_id) is not int
            or chat_id <= 0 or str(chat_id) != str(user_id)):
        return None
    with _lock:
        runtime = _runtime
    if runtime is not None and runtime.bot is bot and _configuration_matches(runtime, chat_id):
        return runtime
    return None


def card_generation(bot, chat, user_id: str) -> str:
    runtime = _private_runtime(bot, chat, user_id)
    return runtime.generation if runtime is not None else ""


def _source_runtime(bot, source, message) -> _Runtime | None:
    actor = getattr(source, "from_user", None)
    if getattr(actor, "is_bot", False):
        return None
    return _private_runtime(bot, getattr(message, "chat", None), getattr(actor, "id", None))


def begin(
    bot, telebot, source, *, thread_id: int | None,
    receipt: Callable[[str, str], None], expected_generation: str | None = None,
) -> str:
    """领取一个本地扫码会话。空字符串表示已接纳后台申请。"""
    global _active
    card = getattr(source, "message", None)
    message = card or source
    runtime = _source_runtime(bot, source, message)
    if runtime is None:
        return PRIVATE_ONLY
    if expected_generation is not None and runtime.generation != expected_generation:
        return EXPIRED_BUTTON
    login = _Login(runtime, message.chat.id, thread_id, message.message_id)
    with _lock:
        if _runtime is not runtime:
            return EXPIRED_BUTTON
        if _active is not None:
            return "已有扫码请求正在处理，请使用当前二维码或稍后重试。"
        _active = login
    try:
        Thread(
            target=_run_login, args=(login, telebot, receipt, card is not None),
            name="tg-guangya-qr", daemon=True,
        ).start()
    except Exception as exc:  # noqa: BLE001 -- 线程启动异常必须归还扫码名额
        logger.warning("Telegram 光鸭扫码任务启动失败 type=%s", type(exc).__name__)
        _release(login)
        return "暂时无法启动光鸭扫码，请稍后重新发送 /gylogin。"
    return ""


def request_cancel(bot, call, *, thread_id: int | None) -> str:
    message = getattr(call, "message", None)
    if message is None:
        return EXPIRED_BUTTON
    runtime = _source_runtime(bot, call, message)
    if runtime is None:
        return PRIVATE_ONLY
    with _lock:
        login = _active
        if (login is None or login.runtime is not runtime or _runtime is not runtime
                or login.chat_id != message.chat.id or login.thread_id != thread_id
                or not login.photo_id or login.photo_id != message.message_id
                or login.cancel_data != call.data or login.stop.is_set()
                or monotonic() >= login.deadline):
            return EXPIRED_BUTTON
        login.stop.set()
    return ""


def is_login_reply(bot, message, *, thread_id: int | None) -> bool:
    reply_id = getattr(getattr(message, "reply_to_message", None), "message_id", 0)
    if not reply_id:
        return False
    with _lock:
        login = _active
        return bool(login is not None and login.runtime.bot is bot
                    and login.chat_id == message.chat.id and login.thread_id == thread_id
                    and reply_id in (login.photo_id, login.source_id))


def _is_current(login: _Login) -> bool:
    if not _configuration_matches(login.runtime, login.chat_id):
        login.stop.set()
        return False
    with _lock:
        return _runtime is login.runtime and _active is login


def _release(login: _Login) -> None:
    global _active
    with _lock:
        if _active is login:
            _active = None
        login.done.set()


def _poll_login(login: _Login, login_id: str, interval: int) -> str:
    def authorized() -> bool:
        return _is_current(login) and not login.stop.is_set() and monotonic() < login.deadline

    while not login.stop.wait(max(0.0, min(interval, login.deadline - monotonic()))):
        if monotonic() >= login.deadline:
            return "expired"
        if not authorized():
            return "denied"
        result = guangya_login.poll(login.owner, login_id, authorized=authorized)
        status = result["status"]
        if status != "waiting":
            if status in {"denied", "stale"}:
                if login.stop.is_set():
                    return "cancelled"
                if monotonic() >= login.deadline:
                    return "expired"
            return status
        login.deadline = min(login.deadline, monotonic() + result["expires_in"])
        interval = max(1, result["interval"])
    return "cancelled"


def _retract_photo(login: _Login, telebot) -> bool:
    if not login.photo_id:
        return True
    bot = login.runtime.bot
    if bot.token != login.runtime.token:
        return False
    chat_id, message_id = login.chat_id, login.photo_id
    deleted, value = call_telegram_delivery(lambda: bot.delete_message(chat_id, message_id, timeout=5))
    if deleted.ok and value is not False:
        return True
    if deleted.status_code == 400 and deleted.error.casefold() == "bad request: message to delete not found":
        return True
    with BytesIO(_BLANK_PHOTO) as photo:
        media = telebot.types.InputMediaPhoto(
            telebot.types.InputFile(photo, file_name="closed.png"), caption="光鸭登录二维码已撤销。",
        )
        replaced, value = call_telegram_edit(
            lambda: bot.edit_message_media(media, chat_id=chat_id, message_id=message_id,
                                           reply_markup=telebot.types.InlineKeyboardMarkup(), timeout=5),
            message_id=message_id,
        )
    return replaced.ok and value is not False


def _run_login(login: _Login, telebot, receipt: Callable[[str, str], None], in_card: bool) -> None:
    login_id = ""
    status = "failed"
    try:
        if not _is_current(login) or login.stop.is_set():
            return
        if in_card:
            receipt("正在生成光鸭登录二维码…", "请在同一私聊话题扫码确认。")
        if not _is_current(login) or login.stop.is_set():
            return
        issued = guangya_login.start(login.owner)
        login_id = issued.login_id
        interval = max(1, issued.interval)
        login.deadline = monotonic() + issued.expires_in
        if not _is_current(login) or login.stop.is_set():
            return
        if issued.expires_in <= 0:
            status = "expired"
            return
        markup = telebot.types.InlineKeyboardMarkup()
        markup.add(telebot.types.InlineKeyboardButton("取消扫码", callback_data=login.cancel_data))
        with BytesIO(issued.png) as photo:
            if not _is_current(login) or login.stop.is_set():
                return
            if monotonic() >= login.deadline:
                status = "expired"
                return
            sent = login.runtime.bot.send_photo(
                login.chat_id, telebot.types.InputFile(photo, file_name="guangya-login.png"),
                caption=(f"{ACCOUNT_NOTICE}\n二维码约 {issued.expires_in} 秒内有效。"
                         "请勿在 Telegram 发送短信验证码。"),
                protect_content=True, disable_notification=True, reply_markup=markup,
                message_thread_id=login.thread_id, timeout=8,
            )
        del issued
        login.photo_id = sent.message_id
        status = _poll_login(login, login_id, interval)
    except Exception as exc:  # noqa: BLE001 -- 登录或上传异常统一投影为失败并撤码
        logger.warning("Telegram 光鸭扫码登录失败 type=%s", type(exc).__name__)
    finally:
        login.stop.set()
        try:
            if login_id and status != "completed":
                try:
                    if guangya_login.cancel(login.owner, login_id)["status"] == "completed":
                        status = "completed"
                except Exception as exc:  # noqa: BLE001 -- 上游取消异常后仍要撤掉 Telegram 照片
                    logger.warning("Telegram 光鸭扫码会话收尾失败 type=%s", type(exc).__name__)
            withdrawn = _retract_photo(login, telebot)
            if not withdrawn:
                logger.warning("Telegram 光鸭二维码撤销未确认")
            if _is_current(login):
                title, detail = _RECEIPTS.get(status, _RECEIPTS["failed"])
                if not withdrawn:
                    detail += " 二维码可能仍显示，请删除该照片消息。"
                receipt(title, detail)
        except Exception as exc:  # noqa: BLE001 -- Telegram 终态投递也可能失败
            logger.warning("Telegram 光鸭扫码回执更新失败 type=%s", type(exc).__name__)
        finally:
            _release(login)
