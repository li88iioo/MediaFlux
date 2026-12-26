"""Telegram 对新 Agent Kernel 的薄适配器。

只负责身份、传输、事件呈现和显式按钮协议。光鸭分享、磁力/种子、离线下载
等传统 Telegram 流程仍由 ``app.bot.handlers`` 在进入本模块前处理。
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import suppress
from contextvars import ContextVar, copy_context
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app import config
from app.agent.feature_gate import (
    agent_runtime_transition,
    invalidate_agent_runtime_generation,
    is_agent_enabled,
)
from app.agent.kernel.adapters import ApprovalView, TurnView
from app.agent.kernel.bootstrap import get_agent_kernel_runtime
from app.agent.kernel.events import AgentEvent, AgentEventType
from app.agent.kernel.references import ReferenceError
from app.agent.kernel.state_types import (
    CancellationToken,
    SelectionInvalidError,
    SessionBusyError,
)
from app.agent.kernel.task_state import classify_public_task
from app.agent.owner_routes import configured_telegram_user_ids, telegram_owner_route_access
from app.agent.public_safety import public_tool_label, sanitize_public_text
from app.agent.public_view import format_public_result
from app.agent.rate_limit import agent_rate_limiter
from app.agent.transports import (
    EffectEnvelope,
    ExplainEnvelope,
    QueryEnvelope,
    TransportInputError,
    normalize_delivery_route,
)
from app.bot.progress import TelegramProgress
from app.bot.telegram_markdown import (
    render_telegram_markdown,
    split_telegram_html,
)
from app.modules.telegram_write_confirmations import (
    TelegramWriteConfirmationError,
    get_telegram_write_confirmation_store,
)
from app.modules.telegram_topic_routing import telegram_session_scope

if TYPE_CHECKING:
    from app.modules.telegram_notification_center import NotificationPublishResult
    from app.notifier import TelegramSendResult

logger = logging.getLogger(__name__)

_ALLOWED_ID_RE = re.compile(r"^-?[1-9][0-9]*$")
_ALLOWED_USER_RE = re.compile(r"^[1-9][0-9]*$")
_TELEGRAM_MESSAGE_LIMIT = 4096
_MAX_MESSAGE = 3900
_QUERY_LIMIT_PER_MINUTE = 12
_CALLBACK_LIMIT_PER_MINUTE = 40
_CALLBACK_RE = re.compile(
    r"^agk:(?P<action>[cxerd]):(?:(?P<route>[A-Za-z0-9_-]{8,16}):)?"
    r"(?P<plan>[A-Za-z0-9_-]{16,96})(?::(?P<page>[0-9]{1,5}))?$"
)
_PATROL_PROMPTS = {
    "agp:summary": "查看最近一次全库缺集巡检的完整结果。",
    "agp:resources": "根据最近一次全库缺集巡检结果，为发现的缺集搜索可用资源。",
}
_TOOL_PROGRESS_LABELS = {
    "cloud": "正在读取光鸭云盘",
    "guangya": "正在读取光鸭云盘",
    "library": "正在查询媒体库",
    "provider": "正在查询实时服务",
    "downloads": "正在查询下载任务",
    "download": "正在处理下载任务",
    "indexer": "正在搜索资源",
    "resource": "正在搜索资源",
    "rss": "正在检查 RSS",
    "media": "正在检查媒体订阅",
    "discovery": "正在检索媒体信息",
    "web": "正在查询公开信息",
    "strm": "正在检查 STRM",
    "local_media": "正在检查本地媒体",
    "automation": "正在检查自动化任务",
}
_DOWNLOAD_TARGET_LABELS = {"guangya": "光鸭云盘", "qb": "qBittorrent", "qbittorrent": "qBittorrent"}


def telegram_user_is_allowed(user_id: object) -> bool:
    user = str(user_id or "").strip()
    return bool(_ALLOWED_USER_RE.fullmatch(user) and user in configured_telegram_user_ids())


def telegram_agent_control_access(chat_id: object, user_id: object) -> str:
    chat = str(chat_id or "").strip()
    user = str(user_id or "").strip()
    return telegram_owner_route_access(f"tg:v1:{chat}\x1f{user}", require_enabled=False)


def telegram_agent_access(chat_id: object, user_id: object) -> str:
    if not is_agent_enabled() or not config.get_bool("TG_AGENT_ENABLED", False):
        return "disabled"
    return telegram_agent_control_access(chat_id, user_id)


def telegram_agent_owner(chat_id: object, user_id: object) -> str:
    chat = str(chat_id or "").strip()
    user = str(user_id or "").strip()
    if not _ALLOWED_ID_RE.fullmatch(chat) or not _ALLOWED_USER_RE.fullmatch(user):
        raise ValueError("Telegram Agent 身份无效")
    return f"tg:v1:{chat}\x1f{user}"


def telegram_agent_session_id(
    chat_id: object, user_id: object, message_thread_id: Any = None, *,
    is_forum: bool = False, conn: sqlite3.Connection | None = None,
) -> str:
    owner = telegram_agent_owner(chat_id, user_id)
    owner = telegram_session_scope(owner, message_thread_id, is_forum=is_forum, conn=conn)
    digest = hashlib.sha256(
        b"mediaflux-agent-tg-session:v1\0" + owner.encode()
    ).hexdigest()
    return f"tg_{digest[:32]}"


def _identity(source: Any) -> tuple[str, str]:
    chat = getattr(source, "chat", None)
    if chat is None:
        message = getattr(source, "message", None)
        chat = getattr(message, "chat", None)
    sender = getattr(source, "from_user", None)
    return str(getattr(chat, "id", "") or ""), str(getattr(sender, "id", "") or "")


def _request_id(source: Any, text: str) -> str:
    message_id = getattr(source, "message_id", None)
    if message_id is None:
        message_id = getattr(getattr(source, "message", None), "message_id", "0")
    digest = hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:12]
    return f"tg_{message_id}_{digest}"[:150]


class TelegramAgentExecutor:
    """有界执行同步 Telegram 业务；普通查询可取消，确认写入只等待结束。"""

    def __init__(self, *, max_queries: int = 8, max_controls: int = 2, name: str = "telegram-agent"):
        self._limits = (max_queries, max_controls)
        self._name = name
        self._lock = threading.RLock()
        self._pool: ThreadPoolExecutor | None = None
        self._jobs: dict[Future, tuple[bool, tuple[str, int] | None]] = {}
        self._closing = True
        self._cancellation = CancellationToken()

    def start(self) -> bool:
        with self._lock:
            if self._pool is not None:
                return not self._closing
            self._pool = ThreadPoolExecutor(
                max_workers=sum(self._limits), thread_name_prefix=self._name,
            )
            self._cancellation = CancellationToken()
            self._closing = False
            return True

    def submit(
        self, function, *args, control: bool = False,
        message_key: tuple[str, int] | None = None,
    ) -> Future | None:
        with self._lock:
            if self._closing or sum(kind == control for kind, _ in self._jobs.values()) >= self._limits[control]:
                return None
            # 同一张卡从预检到最终编辑只有一个写者，旧回调不能覆盖后续确认卡。
            if message_key is not None and any(key == message_key for _, key in self._jobs.values()):
                return None
            context = copy_context()
            context.run(AGENT_CANCELLATION.set, self._cancellation)
            assert self._pool is not None
            future = self._pool.submit(context.run, function, *args)
            self._jobs[future] = (control, message_key)
            future.add_done_callback(self._finished)
            return future

    def _finished(self, future: Future) -> None:
        with self._lock:
            self._jobs.pop(future, None)
        if not future.cancelled() and (exc := future.exception()) is not None:
            logger.warning("%s 后台处理失败 type=%s", self._name, type(exc).__name__)

    def stop(self, *, timeout: float = 5.0, cancel_queries: bool = True) -> bool:
        with self._lock:
            self._closing = True
            pool = self._pool
            jobs = tuple(self._jobs)
            if cancel_queries:
                self._cancellation.cancel("service_stopping")
        if wait(jobs, timeout=max(0.0, timeout)).not_done:
            return False
        if pool is not None:
            pool.shutdown(wait=True)
        with self._lock:
            self._pool = None
        return True


AGENT_CANCELLATION: ContextVar[CancellationToken | None] = ContextVar("telegram_agent_cancellation", default=None)
AGENT_EXECUTOR = TelegramAgentExecutor()


def _thread_kwargs(source: Any) -> dict[str, Any]:
    thread_id = getattr(source, "message_thread_id", None)
    return {"message_thread_id": thread_id} if thread_id is not None else {}


def _delivery_route(source: Any, *, owner: str) -> dict[str, Any]:
    message = getattr(source, "message", source)
    assert message is not None
    return normalize_delivery_route({
        "chat_id": message.chat.id,
        "message_thread_id": getattr(message, "message_thread_id", None),
    }, owner=owner)


def _session_for_source(
    chat_id: object, user_id: object, source: Any, *, conn: sqlite3.Connection | None = None,
) -> tuple[str, str, object]:
    owner = telegram_agent_owner(chat_id, user_id)
    thread_id = getattr(source, "message_thread_id", None)
    session_id = telegram_agent_session_id(
        chat_id, user_id, thread_id,
        is_forum=getattr(getattr(source, "chat", None), "is_forum", None) is True,
        conn=conn,
    )
    return owner, session_id, thread_id


def _safe_text(value: object, *, limit: int = _MAX_MESSAGE) -> str:
    text = str(value or "").replace("\x00", "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _tool_progress(tool_name: object) -> str:
    if tool_name == "agent.run_code":
        return "处理中"
    prefix = str(tool_name or "").partition(".")[0].casefold()
    return _TOOL_PROGRESS_LABELS.get(prefix, "正在调用项目能力")


def _public_summary(value: dict[str, Any]) -> str:
    for key in ("summary", "message", "title", "status"):
        candidate = value.get(key)
        if isinstance(candidate, str) and candidate.strip():
            return _safe_text(candidate, limit=1200)
    return ""


def _tool_chain_line(tool_calls: tuple[str, ...] | list[str]) -> str:
    labels: list[str] = []
    for tool_name in tool_calls:
        label = public_tool_label(tool_name)
        if label not in labels:
            labels.append(label)
        if len(labels) >= 6:
            break
    return " → ".join(labels)


def _render_stream_preview(value: object, *, status: str = "正在输出…") -> str:
    """正文从开头增长；超出单条限额保留首段，终态再完整分段发送。"""
    source = str(value or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    chunks = split_telegram_html(render_telegram_markdown(source), limit=_MAX_MESSAGE)
    if not chunks:
        return ""
    note = status + (" · 其余内容完成后分段发送" if len(chunks) > 1 else "")
    # 与最终正文采用同一分段预算，状态文案使用4096上限内的剩余空间。
    return chunks[0] + "\n\n<i>" + html.escape(note[:80]) + "</i>"


def _subscription_preview_lines(data: Mapping[str, Any], tool_name: str) -> list[str]:
    lines: list[str] = []
    title = sanitize_public_text(data.get("title"), limit=180)
    year = str(data.get("year") or "").strip()
    media_type = str(data.get("media_type") or "")
    type_label = {"tv": "剧集", "movie": "电影"}.get(media_type)
    work = " · ".join(value for value in (title, year if re.fullmatch(r"[0-9]{4}", year) else None, type_label) if value)
    if work:
        lines.append(f"<b>作品</b>：{html.escape(work)}")

    provider = {"tmdb": "TMDB", "douban": "豆瓣", "bangumi": "Bangumi"}.get(str(data.get("provider")))
    external_id = str(data.get("external_id") or "")
    tmdb_id = str(data.get("tmdb_id") or "")
    identities = [f"{provider} #{external_id}"] if provider and re.fullmatch(r"[1-9][0-9]{0,19}", external_id) else []
    if re.fullmatch(r"[1-9][0-9]{0,19}", tmdb_id) and (provider != "TMDB" or not identities):
        identities.append(f"TMDB #{tmdb_id}")
    if identities:
        lines.append("<b>媒体编号</b>：" + " · ".join(identities))
    number = data.get("subscription_number")
    if type(number) is int and number > 0:
        lines.append(f"<b>订阅编号</b>：#{number}")

    creating = tool_name == "subscriptions.create"
    effective = data if creating else data.get("effective")
    settings = effective if isinstance(effective, Mapping) else {}
    seasons = [settings.get("season")] if creating else (
        settings.get("seasons") if settings.get("monitor_mode") == "selected" else None
    )
    if media_type != "movie" and isinstance(seasons, list):
        selected = sorted({season for season in seasons if type(season) is int and 0 <= season <= 100})
        if selected:
            lines.append("<b>季度</b>：第 " + "、".join(map(str, selected)) + " 季")

    if tool_name != "subscriptions.delete":
        action = str(settings.get("action") or "")
        policy_label = {"notify": "仅提醒", "confirm": "人工确认", "auto": "自动下载"}.get(action)
        if policy_label:
            lines.append(f"<b>追更策略</b>：{policy_label}")
        if action in {"confirm", "auto"}:
            target = str(settings.get("download_target") or "")
            target_label = "光鸭云盘 + qBittorrent" if target == "both" else _DOWNLOAD_TARGET_LABELS.get(target)
            if target_label:
                lines.append(f"<b>下载目标</b>：{target_label}")
    return lines


def _preview_lines(
    approval: ApprovalView,
    *,
    tool_calls: tuple[str, ...] | list[str] = (),
) -> list[str]:
    from app.bot.agent_delivery import compact_path, expiry_label, operation_lines

    preview = dict(approval.preview)
    result = dict(approval.result)
    confirmation = dict(approval.confirmation)
    action = _safe_text(confirmation.get("action"), limit=120) or "执行受控操作"
    summary = (
        _safe_text(confirmation.get("preflight_summary"), limit=360)
        or _public_summary(preview)
        or _public_summary(result)
        or "系统已完成写入前检查。"
    )
    lines = ["⚠️ <b>等待确认</b>", f"<b>{html.escape(action)}</b>", html.escape(summary)]
    lines.append("<b>有效期至</b>：" + html.escape(expiry_label(approval.expires_at)))
    data = preview.get("data")
    if isinstance(data, dict):
        if approval.tool_name in {"subscriptions.create", "subscriptions.update", "subscriptions.delete"}:
            lines.extend(_subscription_preview_lines(data, approval.tool_name))
        target = str(data.get("target") or "").strip().lower()
        target_label = _DOWNLOAD_TARGET_LABELS.get(target, _safe_text(target, limit=40))
        if target_label:
            lines.append(f"<b>目标</b>：{html.escape(target_label)}")
        for folder in data.get("receiving_folders", [])[:3]:
            lines.append(f"<b>接收目录</b>：{html.escape(compact_path(folder, limit=240))}")
        count = data.get("count")
        if type(count) is int:
            lines.append(f"<b>对象</b>：{count} 项")
        resources = data.get("resources")
        operations = data.get("operations")
        if isinstance(operations, list) and operations:
            if type(count) is not int:
                lines.append(f"<b>对象</b>：{len(operations)} 项")
            lines.append("\n<b>将处理</b>")
            for item in operations[:5]:
                if isinstance(item, Mapping):
                    lines.append("• " + "\n".join(operation_lines(item, compact=True)))
            if len(operations) > 5:
                lines.append(f"• 另有 {len(operations) - 5} 项，可点“查看完整计划”逐页查看")
        elif isinstance(resources, list) and resources:
            lines.append("\n<b>将处理</b>")
            for item in resources[:5]:
                if not isinstance(item, dict):
                    continue
                title = compact_path(item.get("title"), limit=240) or "未命名资源"
                site = _safe_text(item.get("site_name"), limit=60)
                size = _safe_text(item.get("size_text"), limit=40)
                suffix = "".join(f" · {value}" for value in (site, size) if value)
                lines.append(f"• {html.escape(title + suffix)}")
            if len(resources) > 5:
                lines.append(f"• 另有 {len(resources) - 5} 项，可点“查看完整计划”逐页查看")
        effects = data.get("effects")
        if isinstance(effects, list) and effects:
            lines.append("\n<b>执行内容</b>")
            for item in effects[:4]:
                value = _safe_text(item, limit=180)
                if value:
                    lines.append(f"• {html.escape(value)}")
    impact = _safe_text(confirmation.get("impact"), limit=300)
    reversibility = _safe_text(confirmation.get("reversibility"), limit=300)
    if impact:
        lines.append(f"\n<b>影响</b>：{html.escape(impact)}")
    if reversibility:
        lines.append(f"<b>撤销</b>：{html.escape(reversibility)}")
    chain = _tool_chain_line(tool_calls)
    if chain:
        lines.append(f"\n<b>执行链</b>：{html.escape(chain)}")
    lines.append("\n确认后才会执行；取消不会写入任何变更。")
    return lines


def _task_summary(task: Any) -> str:
    status = classify_public_task(task)
    if status == "untracked":
        return ""
    labels = {
        "complete": (
            "已核验约定结果"
            if isinstance(task, Mapping) and task.get("declared_checks_verified", task.get("goal_verified")) is True
            and task.get("verification_scope") == "scoped_contracts"
            else "检查记录已齐备，完整业务目标仍需核验"
        ),
        "partial": "已声明检查项尚未全部核验",
        "blocked": "存在阻塞",
        "cancelled": "会话声明任务已取消",
        "unknown": "任务验收状态未知",
    }
    lines = ["会话声明任务快照：" + labels[status]]
    if status == "unknown":
        return lines[0]

    def safe(value: str) -> str:
        return _safe_text(sanitize_public_text(value, limit=240), limit=240) or "（内容已隐藏）"

    lines.append("目标：" + safe(task["root_goal"]))
    remaining = set(task["remaining_obligation_ids"])
    descriptions = [item["description"] for item in task["obligations"] if item["id"] in remaining]
    lines.extend("待核验：" + safe(value) for value in descriptions[:4])
    lines.extend("阻塞：" + safe(item["text"]) for item in task["blockers"][:3])
    if len(descriptions) > 4 or len(task["blockers"]) > 3:
        lines.append("仅显示部分检查项与阻塞。")
    return "\n".join(lines)


def _render_turn(view: TurnView) -> str:
    if view.status in {"success", "partial"}:
        chain = _tool_chain_line(view.tool_calls)
        answer = (view.answer or "Agent 未返回可显示的回答，请重试。").replace("\x00", "").strip()
        receipt = format_public_result(view.effect_result) if view.effect_result else ""
        if receipt and receipt not in answer:
            answer = receipt + "\n\n" + answer
        body = f"{answer}\n\n🔎 执行：{chain}" if chain else answer
    elif view.status == "effect_completed":
        body = (format_public_result(view.effect_result, fallback="操作已结束。")
                if view.effect_result else "执行结果尚未确认，请先查询实际业务状态，勿直接重复提交。")
    elif view.status == "cancelled":
        body = (format_public_result(view.effect_result) + "\n\n已停止后续处理；已完成操作不会撤销。"
                if view.effect_result else "已停止本轮处理。")
    elif view.status == "failed":
        body = (format_public_result(
            {**view.effect_result, "ok": False,
             "error": view.effect_result.get("error") or view.error_message},
            fallback=view.error_message or "确认执行未能完成。",
        ) if view.effect_result else _safe_text(view.error_message or "Agent 暂时无法完成该请求。"))
    elif view.status == "approval_required":
        body = "等待确认。"
    else:
        body = _safe_text(view.answer or "本轮处理已结束。")
    summary = _task_summary(view.task)
    if summary:
        body += "\n\n" + summary
    return render_telegram_markdown(body)


def _render_approval_turn(view: TurnView) -> str:
    assert view.approval is not None
    receipt = render_telegram_markdown(format_public_result(view.effect_result)) if view.effect_result else ""
    refresh_notice = (
        "⚠️ 原确认因状态变化失效；本次没有自动执行。以下为重新预检后的新计划，请再次明确确认。\n\n"
        if view.error_code == "confirmation_stale" else ""
    )
    return (
        refresh_notice + (receipt + "\n\n" if receipt else "")
        + "\n".join(_preview_lines(view.approval, tool_calls=view.tool_calls))
        + "\n\n" + render_telegram_markdown(_task_summary(view.task))
    )


class _ExistingMessageProgress(TelegramProgress):
    """确认回调复用进度去重/限流，只更新原确认消息，不创建占位或执行器。"""

    def __init__(self, bot: Any, target: Any) -> None:
        super().__init__(
            bot, None, target.chat.id, "Agent 确认执行",
            mode="edit", message_id=target.message_id, source_message=target,
            message_thread_id=_thread_kwargs(target).get("message_thread_id"),
            timeout_seconds=1800, prefer_persistent_message=True,
            preserve_on_stop=True,
        )
        self._started = False

    def update(self, rendered: str, *, clear_reply_markup: bool = True) -> bool:
        if not self._started:
            self._started = True
            self.begin(rendered)
            self._last_rendered = None  # 原消息仍是确认卡，首次进度必须真实编辑。
        return super().update(rendered, clear_reply_markup=clear_reply_markup)


_STREAM_EDIT_INTERVAL_SECONDS = 0.85
_STREAM_DRAFT_INTERVAL_SECONDS = 0.2


class _TelegramEventObserver:
    """事件投影不等待 Telegram；单个发送者始终取最新合并状态。"""

    def __init__(self, progress: Any) -> None:
        self.progress = progress
        self.model_text = ""
        self.model_round: int | None = None
        self.active_tool = ""
        self.initial_plan_id = ""
        self.stream_display_enabled = True
        self._display_text = ""
        self._status = "思考中…"
        self._changed = asyncio.Event()
        self._closing = asyncio.Event()
        self._sender: asyncio.Task[None] | None = None

    async def consume(self, operation: Awaitable[Any]) -> Any:
        try:
            return await operation
        finally:
            # 不补播积压草稿；等待真实在途编辑结束后才允许发送终态，
            # 不能cancel to_thread后让晚到编辑覆盖最终回执。
            self._closing.set()
            self._changed.set()
            if self._sender is not None:
                try:
                    await self._sender
                except Exception as exc:
                    logger.warning("Telegram Agent 展示发送者退出 type=%s", type(exc).__name__)

    async def __call__(self, event: AgentEvent) -> None:
        if event.type in {AgentEventType.TURN_COMPLETED, AgentEventType.TURN_FAILED, AgentEventType.TURN_CANCELLED}:
            self._closing.set()
            self._changed.set()
            return
        if self._closing.is_set():
            return
        if event.type is AgentEventType.TURN_STARTED:
            self.initial_plan_id = event.initial_plan_id
            self.stream_display_enabled = event.payload.get("stream_display_enabled") is not False
            return
        if event.type is AgentEventType.MODEL_STARTED:
            self.model_round = _positive_int(event.payload.get("round"))
            self.model_text = ""
            self._status = "正在整理结果…" if event.payload.get("phase") == "confirmed_synthesis" else "思考中…"
        elif event.type is AgentEventType.MODEL_DELTA:
            if not self.stream_display_enabled:
                return
            event_round = _positive_int(event.payload.get("round"))
            if event_round is not None and event_round != self.model_round:
                self.model_round = event_round
                self.model_text = ""
            delta = str(event.payload.get("delta") or "")
            if not delta:
                return
            self.model_text += delta
            self._display_text = self.model_text
            self._status = "正在输出…"
        else:
            text = {
                AgentEventType.CAPABILITIES_SELECTED: "思考中…",
                AgentEventType.TOOL_COMPLETED: "正在整理查询结果…",
                AgentEventType.TOOL_FAILED: "当前方法不可用，正在调整方案…",
                AgentEventType.EFFECT_PREVIEW_STARTED: "正在准备操作预览…",
                AgentEventType.EFFECT_COMPLETED: "正在校验执行结果…",
                AgentEventType.EFFECT_FAILED: "执行未完成，正在整理结果…",
            }.get(event.type, "")
            if event.type is AgentEventType.TOOL_COMPLETED and event.payload.get("tool") == "agent.run_code":
                return  # 代码退出不应覆盖 SDK 的真实业务进度。
            if event.type is AgentEventType.MODEL_TOOL_CALL:
                self.model_text = ""
                self.active_tool = str(event.payload.get("tool") or "")
                text = _tool_progress(self.active_tool) + "…"
            elif event.type is AgentEventType.TOOL_STARTED:
                self.active_tool = str(event.payload.get("tool") or self.active_tool)
                text = "正在执行已确认操作…" if event.payload.get("kind") == "confirmed_effect" else _tool_progress(self.active_tool) + "…"
            elif event.type is AgentEventType.TOOL_PROGRESS:
                activity = event.payload.get("activity")
                if isinstance(activity, Mapping) and activity.get("kind") == "tool":
                    state = {"running": "进行中", "completed": "已完成", "failed": "未完成", "approval_required": "等待确认"}.get(str(activity.get("status") or ""))
                    label = sanitize_public_text(activity.get("label"), limit=80)
                    if not state or not label:
                        return
                    summary = sanitize_public_text(activity.get("summary"), limit=200)
                    text = f"{label} · {state}" + (f"\n{summary}" if summary else "")
                elif event.payload.get("phase") == "background_job":
                    text = _safe_text(event.payload.get("summary"), limit=240)
                else:
                    return  # 心跳、代码内部状态不覆盖已经展示的业务动作。
            if not text:
                return
            self._status = text
        self._changed.set()
        if self._sender is None:
            self._sender = asyncio.create_task(self._send_latest(), name="telegram-agent-stream")

    async def _send_latest(self) -> None:
        next_send_at = 0.0
        last_rendered = ""
        while not self._closing.is_set():
            await self._changed.wait()
            delay = next_send_at - time.monotonic()
            if delay > 0:
                try:
                    await asyncio.wait_for(self._closing.wait(), timeout=delay)
                except TimeoutError:
                    pass
            if self._closing.is_set():
                return
            self._changed.clear()
            mode = str(getattr(self.progress, "mode", "") or "")
            interval = _STREAM_DRAFT_INTERVAL_SECONDS if mode in {"draft", "rich_draft"} else _STREAM_EDIT_INTERVAL_SECONDS
            next_send_at = time.monotonic() + interval
            rendered = (_render_stream_preview(self._display_text, status=self._status)
                        if self._display_text else html.escape(self._status))
            if rendered == last_rendered:
                continue
            try:
                if await asyncio.to_thread(self.progress.update, rendered):
                    last_rendered = rendered
            except Exception as exc:  # 展示故障不终止真实任务或吞掉最终回执。
                logger.info("Telegram Agent 增量展示失败 type=%s", type(exc).__name__)


def _positive_int(value: Any) -> int | None:
    try:
        normalized = int(value or 0)
    except (TypeError, ValueError):
        return None
    return normalized if normalized > 0 else None


def _edit_final(
    bot: Any,
    target: Any,
    text: str,
    *,
    reply_markup: Any = None,
    rendered_html: bool = False,
) -> bool:
    body = text if rendered_html else html.escape(_safe_text(text))
    chunks = split_telegram_html(body, limit=_MAX_MESSAGE) or ("任务已结束。",)
    return TelegramProgress(
        bot, None, target.chat.id, "Agent 回执", mode="edit",
        message_id=target.message_id,
        message_thread_id=_thread_kwargs(target).get("message_thread_id"),
    ).finish_many(chunks, reply_markup=reply_markup, clear_reply_markup=True)


def _approval_markup(
    telebot_module: Any,
    approval: ApprovalView,
    *,
    owner: str,
    session_id: str,
    message_thread_id: object = None,
    bind_session: bool = False,
) -> Any:
    if message_thread_id is None and not bind_session:
        callback_prefix = "agk:{action}:"
    else:
        from app.modules.telegram_topic_routing import create_session_callback_route

        route = create_session_callback_route(owner, session_id, message_thread_id)
        callback_prefix = f"agk:{{action}}:{route}:"
    markup = telebot_module.types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        telebot_module.types.InlineKeyboardButton(
            "确认执行", callback_data=callback_prefix.format(action="c") + approval.plan_id
        ),
        telebot_module.types.InlineKeyboardButton(
            "取消", callback_data=callback_prefix.format(action="x") + approval.plan_id
        ),
        telebot_module.types.InlineKeyboardButton(
            "只解释影响", callback_data=callback_prefix.format(action="e") + approval.plan_id
        ),
        telebot_module.types.InlineKeyboardButton(
            "查看完整计划", callback_data=callback_prefix.format(action="d") + approval.plan_id + ":0"
        ),
        telebot_module.types.InlineKeyboardButton(
            "重发确认卡", callback_data=callback_prefix.format(action="r") + approval.plan_id
        ),
    )
    return markup


def _approval_from_delivery(value: Mapping[str, Any]) -> ApprovalView:
    return ApprovalView(
        plan_id=str(value["plan_id"]), tool_name=str(value["tool_name"]),
        effect=str(value["effect"]), preview=dict(value.get("preview") or {}),
        result=dict(value.get("result") or {}), expires_at=str(value.get("expires_at") or ""),
        confirmation=dict(value.get("confirmation") or {}),
        confirmation_retry=dict(value.get("confirmation_retry") or {}),
    )


def _approval_wait_notice(approval: ApprovalView, *, expires_at: float) -> str:
    retry = approval.confirmation_retry
    if retry.get("plan_id") != approval.plan_id or retry.get("execution_started") is not False:
        return ""
    headline = ("自动执行频率已达上限，尚未执行业务操作。" if retry.get("origin") == "automatic"
                else "确认频率已达上限，本次未执行业务操作。")
    deadline = (retry.get("rate_limit") or {}).get("retry_at_epoch")
    if deadline is None:
        return headline + "请稍后在有效期内手动确认，也可取消。"
    if deadline >= expires_at:
        return headline + "此卡将在额度恢复前过期，可先取消。"
    # Outbox 可能晚于原回合送达或重发。显示绝对时间，避免把旧等待当成新倒计时。
    label = datetime.fromtimestamp(deadline, tz=UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return headline + f"预计 {label} 后可在有效期内手动确认，也可取消。"


def prepare_agent_continuation_delivery(
    view: Mapping[str, Any], *, owner: str, session_id: str,
    delivery_route: Mapping[str, Any], delivery_id: str, lifecycle_id: str,
) -> dict[str, Any]:
    """把核心持久化的原生 TurnView.to_dict 转为可幂等重放的 outbox 投影。"""
    route = normalize_delivery_route(delivery_route, owner=owner)
    if not route or view.get("session_id") != session_id:
        raise TransportInputError("后台 Telegram 结果缺少可信地址或不属于当前会话")
    error = view.get("error") or {}
    raw_approval = view.get("approval")
    turn = TurnView(
        session_id=session_id, turn_id=str(view["turn_id"]),
        request_id=str(view.get("request_id") or ""), status=str(view["status"]),
        answer=str(view.get("answer") or ""),
        approval=_approval_from_delivery(raw_approval) if raw_approval else None,
        effect_result=dict(view.get("effect_result") or {}),
        error_code=str(error.get("code") or ""), error_message=str(error.get("message") or ""),
        tool_calls=tuple(view.get("tool_calls") or ()), task=view.get("task"),
    )
    if (not turn.terminal or not delivery_id.strip() or not lifecycle_id.strip()
            or (turn.approval is not None) != (turn.status == "approval_required")):
        raise TransportInputError("后台 Telegram 结果不是可交付终态")
    body = _render_approval_turn(turn) if turn.approval else _render_turn(turn)
    # 预留失效计划的事实提示空间；确认按钮只放在最后一段。
    task_controls = bool(turn.task and turn.status in {"partial", "waiting", "failed"})
    chunks = split_telegram_html(body, limit=_MAX_MESSAGE - 300 if turn.approval or task_controls else _MAX_MESSAGE)
    parts: list[dict[str, Any]] = [{"html": chunk} for chunk in (chunks or ["本轮处理已结束。"])]
    if turn.approval:
        for part in parts:
            part["plan_id"] = turn.approval.plan_id
        parts[-1]["approval"] = turn.approval.to_dict()
    elif task_controls:
        parts[-1]["task_controls"] = True
        parts[-1]["task_identity"] = {key: turn.task.get(key) for key in ("task_id", "epoch", "revision")} if turn.task else {}
    candidate = view.get("candidate_view")
    if (not turn.approval and turn.status in {"success", "partial"}
            and isinstance(candidate, Mapping) and candidate.get("items")
            and (candidate.get("recommended_positions") or candidate.get("explicit_selection") is True)
            and isinstance(ref := candidate.get("ref"), str) and ref):
        parts.append({"html": "资源候选", "candidate_ref": ref})
    return json.loads(json.dumps({
        "version": 1, "owner": owner, "session_id": session_id,
        "delivery_id": delivery_id, "lifecycle_id": lifecycle_id, "delivery_route": route, "parts": parts,
    }, ensure_ascii=False, allow_nan=False))


async def publish_agent_continuation_delivery(
    payload: Mapping[str, Any],
) -> NotificationPublishResult:
    """所有分段已持久入既有 outbox 才 accepted；不把入队当成实际送达。"""
    from app.modules.telegram_notification_center import (
        NotificationPublishResult,
    )
    from app.bot.agent_delivery import publish_saved_continuation

    try:
        return await asyncio.to_thread(publish_saved_continuation, payload)
    except Exception as exc:  # noqa: BLE001 - 核心保留 pending，以同一 identity 重试
        logger.warning("Telegram Agent 结果入队失败 type=%s", type(exc).__name__)
        return NotificationPublishResult(False, status="persist_failed")


def _send_agent_continuation_part(
    payload: Mapping[str, Any], *, message_id: int = 0,
    reject_message: Callable[[], bool] | None = None,
) -> TelegramSendResult:
    """outbox 使用原生 Bot 回执与按钮协议；不运行模型、不改变 Agent 状态。"""
    from app.notifier import TelegramSendResult, call_telegram_delivery, get_bot, telegram_edit_fallback_allowed

    if payload.get("version") != 1 or any(
        not isinstance(payload.get(key), str) or not payload[key].strip()
        for key in ("owner", "session_id", "delivery_id", "lifecycle_id")
    ):
        return TelegramSendResult(False, error="InvalidAgentContinuationIdentity", status_code=400)
    owner = str(payload["owner"])
    session_id = str(payload["session_id"])
    route = normalize_delivery_route(payload["delivery_route"], owner=owner)
    access = telegram_owner_route_access(owner, chat_id=route["chat_id"])
    if access != "allowed":
        return TelegramSendResult(
            False, error="AgentDeliveryUnauthorized" if access == "unauthorized" else "AgentDeliveryDisabled",
            status_code=403 if access == "unauthorized" else 503,
        )
    bot = get_bot()
    if bot is None:
        return TelegramSendResult(False, error="TelegramUnavailable", status_code=503)
    body = str(payload["html"])
    markup = None
    if not payload.get("cancelled_approval_id") and (payload.get("approval") or payload.get("plan_id")):
        approval = _approval_from_delivery(payload["approval"]) if payload.get("approval") else None
        plan_id = approval.plan_id if approval else payload["plan_id"]
        try:
            runtime = get_agent_kernel_runtime()
            plan = asyncio.run(runtime.session.pipeline.get_pending_plan(owner=owner, session_id=session_id))
            if plan is not None and plan.plan_id == plan_id:
                import telebot
                from app.repositories.telegram_notifications import original_agent_plan_route

                original_route = original_agent_plan_route(
                    owner=owner, session_id=session_id, lifecycle_id=payload["lifecycle_id"], plan_id=plan_id,
                )
                if original_route and original_route != route:
                    return TelegramSendResult(False, error="AgentPlanThreadChanged", status_code=403)

                if approval is not None:
                    if notice := _approval_wait_notice(approval, expires_at=plan.expires_at):
                        body += "\n\n" + html.escape(notice)
                    markup = _approval_markup(
                        telebot, approval, owner=owner, session_id=session_id,
                        message_thread_id=route.get("message_thread_id"), bind_session=True,
                    )
                    if "detail_page" in payload:
                        from app.bot.agent_delivery import plan_detail_pages
                        from app.modules.telegram_topic_routing import create_session_callback_route

                        page = int(payload["detail_page"])
                        pages = plan_detail_pages(approval)
                        token = create_session_callback_route(owner, session_id, route.get("message_thread_id"))
                        for label, position in (("上一页", page - 1), ("下一页", page + 1)):
                            if 0 <= position < len(pages):
                                markup.add(telebot.types.InlineKeyboardButton(
                                    label, callback_data=f"agk:d:{token}:{plan_id}:{position}",
                                ))
            else:
                if "detail_page" in payload and payload.get("edit_message_id"):
                    return TelegramSendResult(False, error="AgentPlanPageObsolete", status_code=410)
                body = body.replace("⚠️ <b>等待确认</b>", "<b>原计划事实（已失效）</b>", 1)
                body = body.replace("确认后才会执行；取消不会写入任何变更。", "原计划仅供回看，不能继续确认。")
                body += "\n\n<i>原计划已过期、被替代或已处理；以上仅为事实记录，不代表执行结果。没有执行新操作，请用 /agent_plan 查看当前计划。</i>"
        except Exception as exc:  # 计划读取与按钮路由写入都在请求 Telegram 之前。
            return TelegramSendResult(False, error=f"AgentPlanUnavailable:{type(exc).__name__}", status_code=503)
    elif payload.get("candidate_ref") or payload.get("candidate_handle"):
        try:
            import telebot
            from app.bot.agent_candidates import delivery_draft, render

            runtime = get_agent_kernel_runtime()
            candidate_view, draft = asyncio.run(delivery_draft(runtime, payload, message_id=message_id))
            body, markup = render(telebot, candidate_view, draft, owner=owner, session_id=session_id,
                                  message_thread_id=route.get("message_thread_id"))
        except (SelectionInvalidError, ReferenceError):
            if payload.get("candidate_recovery_from"):
                return TelegramSendResult(False, error="AgentCandidateRecoveryObsolete", status_code=410)
            body = "候选已过期或已更新，请重新搜索后选择。"
        except Exception as exc:
            return TelegramSendResult(False, error=f"AgentCandidateUnavailable:{type(exc).__name__}", status_code=503)
    elif payload.get("task_controls"):
        try:
            import telebot
            from app.bot.agent_recovery import task_markup

            runtime = get_agent_kernel_runtime()
            task = asyncio.run(runtime.session.task_recovery(owner=owner, session_id=session_id))
            if payload.get("task_identity") == {key: task.get(key) for key in ("task_id", "epoch", "revision")}:
                markup = asyncio.run(task_markup(runtime, telebot, owner=owner, session_id=session_id, route=route, task=task))
            else:
                body += "\n\n任务或检查点已经变化，这份旧回执不提供续行授权。"
            body += "\n\n/agent_task 查看已保存进度与预算；/agent_plan 查看当前冻结计划。"
        except Exception as exc:
            logger.info("Telegram Agent 恢复入口暂不可用 type=%s", type(exc).__name__)
            body += "\n\n请用 /agent_task 查看最新任务状态。"
    if message_id > 0:
        result, _ = call_telegram_delivery(
            lambda: bot.edit_message_text(body, route["chat_id"], message_id, parse_mode="HTML", reply_markup=markup),
            message_id=message_id, edit=True,
        )
        if result.ok or payload.get("cancelled_approval_id") or not telegram_edit_fallback_allowed(result):
            return result
        if reject_message is None or not reject_message():
            return TelegramSendResult(False, error="NotificationLeaseLost", status_code=503)
    if payload.get("cancelled_approval_id"):
        return TelegramSendResult(False, error="AgentRetiredCardMissing", status_code=410)
    result, _ = call_telegram_delivery(
        lambda: bot.send_message(text=body, parse_mode="HTML", reply_markup=markup, **route)
    )
    if result.ok and result.message_id <= 0:
        return TelegramSendResult(False, error="MissingTelegramReceipt")
    return result


def _reply_context(message: Any, *, delivery_route: Mapping[str, Any] | None = None) -> dict[str, Any]:
    # Telegram 选择性引用可能来自消息末尾或外部消息；优先使用用户选中的片段。
    quote = getattr(message, "quote", None)
    replied = getattr(message, "reply_to_message", None)
    external = getattr(message, "external_reply", None)
    text = str(
        getattr(quote, "text", "")
        or getattr(replied, "text", "")
        or getattr(replied, "caption", "")
        or ""
    )
    kind = "quote" if getattr(quote, "text", "") else "text" if getattr(replied, "text", "") else "caption"
    context: dict[str, Any] = {"text": text, "source": {
        "kind": kind,
        "chat_id": str(getattr(getattr(replied, "chat", None) or getattr(message, "chat", None), "id", "")),
        "message_id": getattr(replied, "message_id", None),
        "thread_id": getattr(replied, "message_thread_id", None),
        "incoming_message_id": getattr(message, "message_id", None),
        "incoming_thread_id": getattr(message, "message_thread_id", None),
    }}
    if delivery_route and replied is not None and external is None:
        chat_id = str(getattr(getattr(replied, "chat", None), "id", "") or "")
        message_id = getattr(replied, "message_id", None)
        thread_id = delivery_route.get("message_thread_id")
        if (chat_id == delivery_route["chat_id"] and type(message_id) is int and message_id > 0
                and (getattr(replied, "message_thread_id", None) or 1) == (thread_id or 1)):
            from app.repositories.telegram_notifications import get_delivered_confirmation_batch_view

            view = get_delivered_confirmation_batch_view(
                chat_id, message_id, thread_id=thread_id,
                message_text=str(getattr(replied, "text", "") or ""),
            )
            if view is not None:
                if detail_token := view["detail_token"]:
                    # 同一消息的两张详情可能同文，使用已回复消息上的单组按钮确认组身份。
                    markup = getattr(replied, "reply_markup", None)
                    if not any(getattr(button, "callback_data", None) == f"orgc:{detail_token}:skip"
                               for row in (getattr(markup, "keyboard", None) or ()) for button in row):
                        view.update(page=None, detail_token=None)
                context["organize_batch"] = {**view, "chat_id": chat_id,
                                             "message_id": message_id, "thread_id": thread_id}
    if not text.strip():
        if "organize_batch" not in context:
            return {}
        context["text"] = "引用消息没有可读取的正文。"
    return context


class _QueryAdmissionError(RuntimeError):
    """可直接向发起人展示的 Telegram 查询受理失败原因。"""


def _execute_query(
    bot: Any,
    telebot_module: Any,
    source: Any,
    *,
    chat_id: str,
    user_id: str,
    text: str,
    torrent: tuple[str, dict[str, Any]] | None = None,
) -> TurnView:
    try:
        owner, session_id, _ = _session_for_source(chat_id, user_id, source)
        if torrent is not None:
            stored_session, file = torrent
            if stored_session != session_id:
                raise SelectionInvalidError("会话路由已变更，请重新发送种子。")
            reference = {"artifact_id": file["id"], "name": file["name"], "size": file["size"]}
            text += (
                "\n\n可用 mf.cloud.resolve_offline(artifact_id=...) 读取当前会话的种子文件清单。\n"
                + json.dumps(reference, ensure_ascii=False)
            )
        if not agent_rate_limiter.allow(
            f"{owner}:telegram-kernel-query",
            limit=_QUERY_LIMIT_PER_MINUTE,
            window_seconds=60,
        ):
            raise _QueryAdmissionError("请求过于频繁，请稍后重试。")
        event_key = hashlib.sha256(
            f"{owner}\0{getattr(source, 'message_id', '')}\0{text}".encode()
        ).hexdigest()
        if not agent_rate_limiter.allow(
            f"telegram-kernel-message:{event_key}",
            limit=1,
            window_seconds=300,
        ):
            raise _QueryAdmissionError("该消息已经处理，请勿重复发送。")

        from app.bot.agent_candidates import reply_candidate_ref

        runtime = get_agent_kernel_runtime()
        delivery_route = _delivery_route(source, owner=owner)
        candidate_context = asyncio.run(reply_candidate_ref(
            runtime, owner=owner, session_id=session_id, message=source, delivery_route=delivery_route,
        ))
        reply_context = _reply_context(source, delivery_route=delivery_route)
    except (_QueryAdmissionError, SelectionInvalidError):
        raise
    except Exception as exc:
        logger.warning("Telegram Agent 查询受理失败 type=%s", type(exc).__name__)
        raise _QueryAdmissionError("Agent 暂时无法接收该请求，请稍后重试。") from exc

    progress = TelegramProgress(
        bot,
        telebot_module,
        chat_id,
        "Media Agent",
        source_message=source,
        timeout_seconds=300,
        prefer_persistent_message=True,
    ).begin("思考中…")
    observer = _TelegramEventObserver(progress)
    try:
        view = asyncio.run(observer.consume(
            runtime.telegram.query(
                QueryEnvelope(
                    owner=owner,
                    session_id=session_id,
                    message=text,
                    request_id=_request_id(source, text),
                    channel="telegram",
                    delivery_route=delivery_route,
                    reply_context=reply_context,
                    metadata={"candidate_context": candidate_context} if candidate_context else {},
                ),
                observe=observer,
                cancellation=AGENT_CANCELLATION.get(),
            )
        ))
        from app.bot.agent_delivery import publish_foreground_turn

        published = publish_foreground_turn(
            runtime, view, owner=owner, session_id=session_id,
            delivery_route=delivery_route, progress=progress, initial_plan_id=observer.initial_plan_id,
        )
        if not published.accepted:
            progress.finish("本轮结果已形成，但 Telegram 交付登记失败。请用 /agent_plan 查看现有计划，或 /agent_task 查看任务；没有因此重新执行操作。")
        elif view.candidate_view and published.status in {"outcome_unknown", "failed", "suppressed"}:
            from app.repositories.telegram_notifications import AGENT_DELIVERY_PREFIX_TERMINATED, get_notification

            with suppress(Exception):  # 恢复提示失败不改变已经持久化的候选与送达状态。
                row = get_notification(published.event_key)
                statuses = {"failed": "发送失败", "outcome_unknown": "送达结果未知"}
                if row and row["last_error"] == AGENT_DELIVERY_PREFIX_TERMINATED:
                    statuses["suppressed"] = "未发送"
                if row and (status := statuses.get(row["status"])):
                    part = json.loads(row["event_json"]).get("_agent_continuation_delivery") or {}
                    if part.get("candidate_ref") == view.candidate_view["ref"]:
                        bot.reply_to(source, f"资源候选卡{status}。若未看到卡片，请发送 /agent_plan candidates 重显当前有效候选。",
                                     **_thread_kwargs(source))
        return view
    except Exception:
        with suppress(Exception):
            progress.finish("Agent 暂时无法完成该请求，请稍后重试。")
        raise


def handle_agent_message(
    bot: Any, telebot_module: Any, message: Any,
    *, torrent: tuple[str, dict[str, Any]] | None = None,
    instruction: str | None = None,
) -> bool:
    chat_id, user_id = _identity(message)
    access = telegram_agent_access(chat_id, user_id)
    if access == "disabled":
        return False
    if access != "allowed":
        bot.reply_to(message, "当前身份未获准使用 Media Agent。", **_thread_kwargs(message))
        return True
    text = instruction if instruction is not None else str(getattr(message, "text", "") or "").strip()
    if not text:
        return False
    try:
        view = _execute_query(
            bot,
            telebot_module,
            message,
            chat_id=chat_id,
            user_id=user_id,
            text=text,
            torrent=torrent,
        )
        if view.status in {"success", "partial", "approval_required"} and str(getattr(message.chat, "type", "")) == "private":
            # 正文/确认卡已经送达，标题失败不能改写本轮真实结果。
            from app.modules.telegram_topic_routing import auto_name_private_topic

            owner, session_id, thread_id = _session_for_source(chat_id, user_id, message)
            with suppress(Exception):
                asyncio.run(auto_name_private_topic(
                    bot, owner=owner, session_id=session_id, chat_id=chat_id,
                    chat_type="private", thread_id=thread_id, topic_open=True,
                    first_user_message=text,
                ))

    except (_QueryAdmissionError, SelectionInvalidError) as exc:
        bot.reply_to(message, str(exc), **_thread_kwargs(message))
    except Exception as exc:  # 已开始的查询由进度消息收尾。
        logger.warning("Telegram Agent 请求失败 type=%s", type(exc).__name__)
    return True



def _settle_candidate_draft(owner: str, session_id: str, plan_id: str, body: str, *, next_plan_id: str = "") -> None:
    from app.bot.agent_candidates import settle_draft

    try:
        asyncio.run(settle_draft(
            get_agent_kernel_runtime(), owner=owner, session_id=session_id,
            plan_id=plan_id, result_html=body, next_plan_id=next_plan_id,
        ))
    except Exception:  # noqa: BLE001 - UI 恢复不可覆盖已确认的真实业务结果
        return None

def handle_agent_callback(bot: Any, call: Any, telebot_module: Any = None) -> None:
    chat_id, user_id = _identity(call)
    if telegram_agent_access(chat_id, user_id) != "allowed":
        bot.answer_callback_query(
            call.id, "当前身份无权使用 Media Agent", show_alert=True
        )
        return
    owner = telegram_agent_owner(chat_id, user_id)
    message_thread_id = getattr(getattr(call, "message", None), "message_thread_id", None)
    if not agent_rate_limiter.allow(
        f"{owner}:telegram-kernel-callback",
        limit=_CALLBACK_LIMIT_PER_MINUTE,
        window_seconds=60,
    ):
        bot.answer_callback_query(call.id, "操作过于频繁，请稍后重试", show_alert=True)
        return
    from app.bot.agent_candidates import CALLBACK_RE as candidate_pattern, handle_callback
    from app.modules.telegram_topic_routing import resolve_session_callback_route

    data = str(getattr(call, "data", "") or "")
    if data.startswith("agk:t:"):
        from app.bot.agent_recovery import handle_task_callback

        handle_task_callback(bot, call, telebot_module, owner=owner, message_thread_id=message_thread_id)
        return
    candidate = data.startswith("agk:s:")
    match = (candidate_pattern if candidate else _CALLBACK_RE).fullmatch(data)
    if match is not None and not candidate:
        if (match.group("action") == "d") != (match.group("page") is not None):
            match = None
    if match is None:
        if candidate:
            bot.answer_callback_query(call.id, "候选按钮已失效，请重新搜索。", show_alert=True)
        else:
            bot.answer_callback_query(call.id, "旧操作已失效，请重新发起", show_alert=True)
        return
    route_token = match.group("route")
    try:
        session_id = (
            resolve_session_callback_route(owner, route_token, message_thread_id)
            if route_token else telegram_agent_session_id(chat_id, user_id)
        )
    except Exception as exc:
        logger.warning("Telegram Agent 按钮路由读取失败 type=%s", type(exc).__name__)
        bot.answer_callback_query(call.id, "当前按钮暂时无法核对，请稍后重试。", show_alert=True)
        return
    if not session_id:
        notice = (
            "该候选不属于当前话题或已过期，请重新搜索。"
            if candidate else "该确认按钮已过期或不属于当前话题。"
        )
        bot.answer_callback_query(call.id, notice, show_alert=True)
        return
    if candidate:
        handle_callback(
            bot, call, telebot_module, owner=owner, session_id=session_id,
            message_thread_id=message_thread_id,
        )
        return
    delivery_route = _delivery_route(call, owner=owner)
    request_id = f"tgcb_{getattr(call, 'id', '')}"[:150]
    action = match.group("action")
    if action == "c":
        from app.bot.agent_delivery import confirmation_request_id

        request_id = confirmation_request_id(str(call.id), call.message.message_id, delivery_route)

    envelope = EffectEnvelope(
        owner=owner,
        session_id=session_id,
        plan_id=match.group("plan"),
        request_id=request_id,
        channel="telegram",
        delivery_route=delivery_route,
    )
    try:
        runtime = get_agent_kernel_runtime()
        store = getattr(runtime, "store", None)
        state = asyncio.run(store.load(owner=owner, session_id=session_id)) if store is not None else None
        plan_matches = state is None or state.pending_effect_plan_id == envelope.plan_id
    except Exception as exc:
        logger.warning("Telegram Agent 计划读取失败 type=%s", type(exc).__name__)
        bot.answer_callback_query(call.id, "当前计划暂时无法核对，请稍后重试。", show_alert=True)
        return
    if not plan_matches:
        notice = "该计划已处理或被替代，请用 /agent_plan 查看当前计划。"
        if state is not None and getattr(state, "lifecycle_id", ""):
            from app.bot.agent_delivery import (
                confirmation_receipt_notice,
                publish_plan_cancellation,
                recover_confirmation_delivery,
            )

            try:
                cancellation = publish_plan_cancellation(
                    state, envelope.plan_id, delivery_route=envelope.delivery_route,
                    retry_message_id=call.message.message_id if action == "r" else 0,
                )
                if cancellation is not None:
                    if action == "r":
                        if cancellation.delivered:
                            notice = "计划已取消，原卡状态已更新。"
                        elif cancellation.queued:
                            notice = "计划已取消，原卡状态更新已排队。"
                        else:
                            notice = "计划已取消，原卡状态暂未更新。"
                        bot.answer_callback_query(call.id, notice, show_alert=not cancellation.delivered)
                        return
                    replayed = action == "x" and state.has_effect_cancellation(envelope.plan_id, envelope.request_id)
                    bot.answer_callback_query(call.id, "已取消" if replayed else notice, show_alert=not replayed)
                    return
                recovery = (recover_confirmation_delivery(
                    runtime, envelope, state, message_id=call.message.message_id,
                    retry_failed_edit=action == "r",
                ) if action in {"c", "r"} else None)
                if recovery and recovery.delivered:
                    bot.answer_callback_query(call.id, confirmation_receipt_notice(recovery, call.message.message_id))
                    return
            except Exception as exc:  # 已消费的计划只允许读回执，读失败保持未知。
                logger.warning("Telegram Agent 原确认回执读取失败 type=%s", type(exc).__name__)
                recovery = None
            if recovery and recovery.queued:
                bot.answer_callback_query(call.id, "原确认回执已登记，等待投递。")
                return
            if action in {"c", "r"}:
                notice = "该计划已处理或被替代，原回执暂无法核实。请用 /agent_plan 查看当前计划。"
        bot.answer_callback_query(call.id, notice, show_alert=True)
        return
    if match.group("action") in {"d", "r"}:
        from app.bot.agent_delivery import publish_current_plan

        page_text = match.group("page")
        if match.group("action") == "d" and page_text is None:
            bot.answer_callback_query(call.id, "页码无效，请用 /agent_plan 重新查看。", show_alert=True)
            return
        with suppress(Exception):
            bot.answer_callback_query(call.id, "读取原冻结计划，不重新规划，也不延长有效期")
        try:
            result = publish_current_plan(
                runtime, owner=owner, session_id=session_id, delivery_route=envelope.delivery_route,
                request_id=envelope.request_id, expected_plan_id=envelope.plan_id,
                page=int(page_text) if match.group("action") == "d" else None,
                edit_message_id=call.message.message_id if match.group("action") == "d" else 0,
            )
            if result is None:
                bot.send_message(chat_id, "原计划已过期、已处理或被替代，请用 /agent_plan 查看当前状态；没有执行任何新操作。",
                                 **_thread_kwargs(call.message))
            elif not result.accepted:
                bot.send_message(chat_id, "本次投递未能登记，请稍后重试 /agent_plan 核实当前计划；没有创建或执行新的写入。",
                                 **_thread_kwargs(call.message))
        except Exception as exc:
            logger.warning("Telegram Agent 原计划查看失败 type=%s", type(exc).__name__)
            bot.send_message(chat_id, "原计划暂时无法读取，请稍后重试 /agent_plan。", **_thread_kwargs(call.message))
        return
    if match.group("action") == "e":
        with suppress(Exception):
            bot.answer_callback_query(call.id, "只解释，不执行或修改计划，有效期不延长")
        try:
            view = asyncio.run(runtime.telegram.explain(ExplainEnvelope(
                owner=envelope.owner, session_id=envelope.session_id, plan_id=envelope.plan_id,
                request_id=envelope.request_id, channel="telegram",
                message="请只解释这张冻结计划的影响、范围和可撤销性，不执行或修改计划。",
            )))
            if not view.lifecycle_id and view.status == "failed" and view.error_code == "confirmation_invalid":
                # 准入拒绝只反馈票据失效，不登记前台结果或编辑原卡。
                bot.send_message(text="确认计划无效、已过期或已被使用，请用 /agent_plan 查看当前计划。",
                                 **envelope.delivery_route)
                return
            from app.bot.agent_delivery import publish_foreground_turn

            result = publish_foreground_turn(runtime, view, owner=owner, session_id=session_id,
                delivery_route=envelope.delivery_route, progress=None)
            if not result.accepted:
                bot.send_message(chat_id, "解释结果投递未能登记，请稍后重试；原计划未执行或修改。", **_thread_kwargs(call.message))
        except Exception as exc:  # noqa: BLE001 - Telegram transport boundary
            logger.warning("Telegram Agent 解释失败 type=%s", type(exc).__name__)
            bot.send_message(call.message.chat.id, "解释未完成，未执行或修改计划。", message_thread_id=message_thread_id)
        return
    if match.group("action") == "x":
        try:
            discarded = asyncio.run(runtime.telegram.cancel_effect(envelope))
        except Exception as exc:  # noqa: BLE001 - 取消状态未知，不能清除仍可能有效的卡片
            logger.warning("Telegram Agent 取消计划失败 type=%s", type(exc).__name__)
            bot.answer_callback_query(call.id, "取消结果暂时无法核实，请稍后重试；原确认按钮保留。", show_alert=True)
            return
        if not discarded:
            bot.answer_callback_query(call.id, "确认已失效")
            return
        from app.bot.agent_delivery import PLAN_CANCELLED_TEXT, publish_plan_cancellation

        _settle_candidate_draft(owner, session_id, envelope.plan_id, html.escape(PLAN_CANCELLED_TEXT))
        with suppress(Exception):
            bot.answer_callback_query(call.id, "已取消")
        if state is not None:
            try:
                current = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
                if current.lifecycle_id == state.lifecycle_id:
                    publish_plan_cancellation(current, envelope.plan_id, delivery_route=envelope.delivery_route)
            except Exception as exc:
                logger.warning("Telegram Agent 取消后读取原卡状态失败 type=%s", type(exc).__name__)
        return

    with suppress(Exception):
        bot.answer_callback_query(call.id, "正在核对确认计划")
    from app.bot.agent_delivery import publish_foreground_turn

    progress = TelegramProgress(
        bot, telebot_module, chat_id, "Agent 确认执行", source_message=call.message,
        timeout_seconds=1800, prefer_persistent_message=True, preserve_on_stop=True,
    ).begin("正在核对确认计划…")
    observer = _TelegramEventObserver(progress)
    try:
        try:
            view = asyncio.run(observer.consume(runtime.telegram.confirm(envelope, observe=observer)))
        finally:
            progress.dismiss()
        # 原卡属于唯一受理的终态。并行重复点击和原请求重放都不能写进度或拒绝提示。
        if not view.effect_result and view.approval is None:
            if view.error_code == "rate_limited" and view.confirmation_retry:
                notice = html.escape(
                    sanitize_public_text(view.error_message, limit=240)
                    or "确认频率已达上限，本次未执行。请稍后在有效期内再次点击原确认卡。"
                ) + "也可在原卡取消。"
            elif view.error_code in {"effect_in_progress", "confirmation_invalid", "confirmation_stale", "stale_generation"}:
                notice = "⚠️ 这次确认未被接受\n" + _render_turn(view)
                notice += "\n\n请先查询任务状态；若尚未执行，请重新生成预览后确认。"
            else:
                notice = "本次尚未取得执行回执，请先查询任务状态，勿重复提交。"
            bot.reply_to(call.message, notice, parse_mode="HTML", **_thread_kwargs(call.message))
            return

        body = _render_approval_turn(view) if view.approval else _render_turn(view)
        _settle_candidate_draft(owner, session_id, envelope.plan_id, body,
            next_plan_id=view.approval.plan_id if view.approval else "")
        published = publish_foreground_turn(
            runtime, view, owner=owner, session_id=session_id,
            delivery_route=envelope.delivery_route, progress=_ExistingMessageProgress(bot, call.message), reuse_registered=True,
            confirmed_plan_id=envelope.plan_id,
        )
        if not published.accepted:
            bot.reply_to(call.message, "确认回执已形成，但 Telegram 交付登记失败。请在原卡点「重发确认卡」取回原回执。",
                         **_thread_kwargs(call.message))
    except Exception as exc:  # noqa: BLE001 - Telegram transport boundary
        logger.warning("Telegram Agent 确认执行失败 type=%s", type(exc).__name__)
        bot.reply_to(call.message, "确认执行状态尚未核实，请先查询任务状态，勿重复提交。", **_thread_kwargs(call.message))


def handle_agent_patrol_callback(
    bot: Any,
    call: Any,
    telebot_module: Any = None,
) -> None:
    prompt = _PATROL_PROMPTS.get(str(getattr(call, "data", "") or ""))
    if not prompt:
        bot.answer_callback_query(call.id, "操作已失效", show_alert=True)
        return
    chat_id, user_id = _identity(call)
    if telegram_agent_access(chat_id, user_id) != "allowed":
        bot.answer_callback_query(
            call.id, "当前身份无权使用 Media Agent", show_alert=True
        )
        return
    bot.answer_callback_query(call.id, "正在读取最近一次巡检结果")
    try:
        _execute_query(
            bot,
            telebot_module,
            call.message,
            chat_id=chat_id,
            user_id=user_id,
            text=prompt,
        )
    except Exception as exc:  # noqa: BLE001 - Telegram transport boundary
        logger.warning("Telegram Agent 巡检续接失败 type=%s", type(exc).__name__)
        bot.send_message(
            chat_id, "未能取得最近一次巡检结果，请稍后重试；旧通知不代表当前缺集状态。",
            **_thread_kwargs(call.message),
        )


def _control_markup(
    bot_module: Any, *, chat_id: str, user_id: str,
    message_thread_id: object = None,
) -> Any:
    globally_enabled = is_agent_enabled()
    telegram_enabled = config.get_bool("TG_AGENT_ENABLED", False)
    actions: list[tuple[str, str, dict[str, Any]]] = []
    if not globally_enabled:
        actions.append(("开启全部", "preview", {"action": "enable_all"}))
    else:
        actions.append(
            (
                "关闭 Telegram" if telegram_enabled else "开启 Telegram",
                "apply",
                {
                    "action": "disable_telegram"
                    if telegram_enabled
                    else "enable_telegram"
                },
            )
        )
        actions.append(("关闭全部", "preview", {"action": "disable_all"}))
    ids = get_telegram_write_confirmation_store().create_group(
        chat_id=chat_id,
        user_id=user_id,
        operation="agent_control",
        actions=[(decision, value) for _label, decision, value in actions],
        message_thread_id=message_thread_id,
    )
    markup = bot_module.types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        *[
            bot_module.types.InlineKeyboardButton(
                label, callback_data=f"tgc:{action_id}"
            )
            for (label, _decision, _value), action_id in zip(actions, ids)
        ]
    )
    return markup


def handle_agent_guide(
    bot: Any,
    message: Any,
    telebot_module: Any | None = None,
) -> None:
    chat_id, user_id = _identity(message)
    if telegram_agent_control_access(chat_id, user_id) != "allowed":
        bot.reply_to(message, "当前身份未获准管理 Media Agent。", **_thread_kwargs(message))
        return
    enabled = is_agent_enabled()
    telegram_enabled = config.get_bool("TG_AGENT_ENABLED", False)
    global_status = "已开启" if enabled else "已关闭"
    telegram_status = "已开启" if telegram_enabled else "已关闭"
    text = (
        "<b>Media Agent</b>\n"
        f"全局：{global_status}\nTelegram：{telegram_status}\n\n"
        "直接发送自然语言即可查询和规划；真实写操作会先显示预览并等待按钮确认。"
    )
    if enabled and telegram_enabled:
        text += (
            "\n\n/agent_plan — 查看或重发原冻结计划，查看完整分页详情"
            "\n/agent_plan candidates — 重显当前有效的资源候选卡"
            "\n/agent_task — 查看已保存进度和预算，明确选择继续"
            "\n\n要让 Agent 选集，请在 .torrent 文件的附言中写 /agent 加处理说明。"
        )
    markup = (
        _control_markup(
            telebot_module,
            chat_id=chat_id,
            user_id=user_id,
            message_thread_id=getattr(message, "message_thread_id", None),
        )
        if telebot_module is not None
        else None
    )
    bot.reply_to(
        message, text, parse_mode="HTML", reply_markup=markup,
        **_thread_kwargs(message),
    )


def handle_agent_reset(bot: Any, message: Any) -> None:
    chat_id, user_id = _identity(message)
    access = telegram_agent_access(chat_id, user_id)
    if access == "disabled":
        bot.reply_to(message, "Media Agent 当前未启用，无法重置会话。", **_thread_kwargs(message))
        return
    if access != "allowed":
        bot.reply_to(message, "当前身份未获准使用 Media Agent。", **_thread_kwargs(message))
        return
    owner, session_id, _thread_id = _session_for_source(chat_id, user_id, message)
    try:
        runtime = get_agent_kernel_runtime()
        asyncio.run(runtime.lifecycle.reset(owner=owner, session_id=session_id))
        bot.reply_to(message, "Media Agent 会话已重置。", **_thread_kwargs(message))
    except SessionBusyError:
        bot.reply_to(message, "已确认写操作正在执行，当前会话暂不能重置。", **_thread_kwargs(message))
    except Exception as exc:  # noqa: BLE001 - Telegram transport boundary
        logger.warning("Telegram Agent 会话重置失败 type=%s", type(exc).__name__)
        bot.reply_to(message, "Agent 会话暂时无法重置，请稍后重试。", **_thread_kwargs(message))


_TELEGRAM_MODEL_PAGE_SIZE = 8
_TELEGRAM_MODEL_LIST_TIMEOUT_SECONDS = 12


def _telegram_model_page(
    bot: Any,
    telebot_module: Any,
    source: Any,
    *,
    owner: str,
    session_id: str,
    message_thread_id: object,
    page: int = 0,
    edit: bool = False,
) -> None:
    from app.agent.kernel.provider_model import ProviderSettings
    from app.agent.model_catalog import fetch_ai_models
    from app.modules.telegram_model_preferences import (
        create_model_callback,
        get_telegram_model_preference,
    )

    settings = ProviderSettings.from_config()
    models = asyncio.run(
        fetch_ai_models(
            base_url=settings.api_url,
            api_key=settings.api_key,
            protocol=settings.protocol,
            timeout_seconds=_TELEGRAM_MODEL_LIST_TIMEOUT_SECONDS,
        )
    )
    current_model = get_telegram_model_preference(owner, session_id, settings=settings) or settings.model
    page_count = max(1, (len(models) + _TELEGRAM_MODEL_PAGE_SIZE - 1) // _TELEGRAM_MODEL_PAGE_SIZE)
    page = max(0, min(page, page_count - 1))
    start = page * _TELEGRAM_MODEL_PAGE_SIZE
    visible = models[start : start + _TELEGRAM_MODEL_PAGE_SIZE]
    lines = [
        "<b>⚙️ 模型配置</b>",
        f"当前模型：<code>{html.escape(current_model)}</code>",
        f"当前渠道 · 第 {start + 1 if visible else 0}–{start + len(visible)} 项，共 {len(models)} 项",
        f"可选模型（{page + 1}/{page_count}）：",
        "仅切换当前会话，下一轮生效。",
    ]
    markup = telebot_module.types.InlineKeyboardMarkup(row_width=2)

    menu_id = secrets.token_urlsafe(6)

    def button(label: str, action: str, *, model_id: str = "", target_page: int = page):
        token = create_model_callback(
            owner, session_id, message_thread_id,
            action=action, model_id=model_id, page=target_page, menu_id=menu_id,
        )
        return telebot_module.types.InlineKeyboardButton(label, callback_data=f"tgm:{token}")

    buttons = []
    for model_id in visible:
        label = f"{'✓ ' if model_id == current_model else ''}{model_id}"
        buttons.append(button(label if len(label) <= 60 else label[:59] + "…", "select", model_id=model_id))
    for index in range(0, len(buttons), 2):
        markup.add(*buttons[index:index + 2])
    if page_count > 1:
        navigation = []
        if page > 0:
            navigation.append(button("◀ 上一页", "page", target_page=page - 1))
        else:
            navigation.append(button(f"{page + 1}/{page_count}", "page"))
        if page + 1 < page_count:
            navigation.append(button("下一页 ▶", "page", target_page=page + 1))
        else:
            navigation.append(button(f"{page + 1}/{page_count}", "page"))
        markup.add(*navigation)
    footer = [button("✕ 取消", "cancel")]
    if page > 0:
        footer.insert(0, button("◀ 返回首页", "page", target_page=0))
    markup.add(*footer)
    body = "\n".join(lines)
    if not visible:
        body += "\n当前渠道没有返回可选模型。"
    if edit:
        bot.edit_message_text(
            body,
            source.chat.id,
            source.message_id,
            parse_mode="HTML",
            reply_markup=markup,
        )
    else:
        bot.reply_to(
            source,
            body,
            parse_mode="HTML",
            reply_markup=markup,
            **_thread_kwargs(source),
        )


def handle_agent_model_command(
    bot: Any, message: Any, telebot_module: Any = None
) -> None:
    chat_id, user_id = _identity(message)
    if telegram_agent_access(chat_id, user_id) != "allowed":
        bot.reply_to(
            message, "当前身份未获准使用 Media Agent。", **_thread_kwargs(message)
        )
        return
    if telebot_module is None:
        bot.reply_to(message, "模型选择界面暂不可用。", **_thread_kwargs(message))
        return
    owner, session_id, thread_id = _session_for_source(chat_id, user_id, message)
    try:
        _telegram_model_page(
            bot,
            telebot_module,
            message,
            owner=owner,
            session_id=session_id,
            message_thread_id=thread_id,
        )
    except Exception as exc:  # noqa: BLE001 - channel config/catalog is external
        logger.warning("Telegram 模型列表读取失败 type=%s", type(exc).__name__)
        bot.reply_to(
            message,
            "无法读取当前 Provider 的模型列表；请检查渠道配置后重新发送 /model。",
            **_thread_kwargs(message),
        )


def handle_agent_model_callback(
    bot: Any, call: Any, telebot_module: Any = None
) -> None:
    chat_id, user_id = _identity(call)
    if telegram_agent_access(chat_id, user_id) != "allowed":
        bot.answer_callback_query(call.id, "当前身份无权使用 Media Agent", show_alert=True)
        return
    if telebot_module is None:
        bot.answer_callback_query(call.id, "模型选择界面暂不可用", show_alert=True)
        return
    source = call.message
    owner = telegram_agent_owner(chat_id, user_id)
    thread_id = getattr(source, "message_thread_id", None)
    token = str(getattr(call, "data", "")).partition(":")[2]
    from app.modules.telegram_model_preferences import claim_model_callback

    try:
        route = claim_model_callback(
            owner, token, thread_id,
            current_session=lambda conn: _session_for_source(chat_id, user_id, source, conn=conn)[1],
        )
    except Exception as exc:
        logger.warning("Telegram 模型菜单操作未保存 type=%s", type(exc).__name__)
        bot.answer_callback_query(call.id, "模型切换失败，请重试", show_alert=True)
        return
    if route is None:
        bot.answer_callback_query(
            call.id,
            "该模型菜单已过期、渠道已变化或不属于当前话题，请重新发送 /model。",
            show_alert=True,
        )
        return
    session_id = route["session_id"]
    action = route["action"]
    if action == "page":
        with suppress(Exception):
            bot.answer_callback_query(call.id, "正在刷新当前渠道模型列表")
        try:
            _telegram_model_page(
                bot,
                telebot_module,
                source,
                owner=owner,
                session_id=session_id,
                message_thread_id=thread_id,
                page=int(route.get("page") or 0),
                edit=True,
            )
        except Exception as exc:  # noqa: BLE001 - channel config/catalog is external
            logger.warning("Telegram 模型列表分页失败 type=%s", type(exc).__name__)
            bot.edit_message_text(
                "无法刷新当前渠道模型列表，请重新发送 /model。",
                source.chat.id,
                source.message_id,
                reply_markup=telebot_module.types.InlineKeyboardMarkup(),
            )
        return
    if action == "select":
        model_id = str(route.get("model_id") or "")
        body = (
            "<b>当前会话模型已更新</b>\n"
            f"模型：<code>{html.escape(model_id)}</code>\n"
            "从下一轮开始生效；正在执行的任务不会被中断。"
        )
        notice = "已保存，下一轮生效"
    else:
        body = "已取消模型选择，当前会话模型未改变。"
        notice = "已取消，模型未改变"
    try:
        edited = bot.edit_message_text(
            body, source.chat.id, source.message_id, parse_mode="HTML",
            reply_markup=telebot_module.types.InlineKeyboardMarkup(),
        )
        if edited is False:
            raise RuntimeError("Telegram 未确认模型菜单更新")
    except Exception as exc:
        logger.warning("Telegram 模型菜单关闭失败 type=%s", type(exc).__name__)
        bot.answer_callback_query(
            call.id, ("模型已保存" if action == "select" else "模型未改变")
            + "，但按钮消息更新失败；请重新发送 /model 查看。", show_alert=True,
        )
        return
    bot.answer_callback_query(call.id, notice)


def _stop_agent_summary(result: dict[str, Any]) -> str:
    status = str(result.get("status") or "")
    messages = {
        "stopping": "已发出停止请求；尚未确认任务终止。",
        "critical_pending": "当前原子写不可中断；完成安全步骤后会停止续行。",
        "partially_stopping": "部分任务已请求停止，另有不可取消任务仍在运行。",
        "partial": "停止流程已处理；仍有不可取消任务。",
        "stopped": "当前会话活动已终结。",
        "already_stopped": "当前会话没有活动工作。",
        "superseded": "停止请求已被后续会话状态取代；无法确认当前任务已停止。请先查询任务状态。",
        "stop_unconfirmed": "已发送停止请求，但未收到终止确认；不能确认任务已经停止。请先查询任务状态，勿重复提交写操作。",
    }
    background = result.get("background_tasks")
    background = background if isinstance(background, list) else []
    uncancellable = result.get("uncancellable")
    uncancellable = uncancellable if isinstance(uncancellable, list) else []
    suffix = f"后台任务：{len(background)} 项"
    if uncancellable:
        suffix += f"；不可取消：{len(uncancellable)} 项"
    message = messages.get(
        status,
        f"收到未识别的停止状态（{status or '空'}）；无法确认任务已停止，请先查询任务状态。",
    )
    return f"<b>Media Agent /stop</b>\n{html.escape(message)}\n{suffix}"


def handle_agent_stop(bot: Any, message: Any) -> None:
    chat_id, user_id = _identity(message)
    if telegram_agent_control_access(chat_id, user_id) != "allowed":
        bot.reply_to(message, "当前身份未获准停止 Media Agent 会话。", **_thread_kwargs(message))
        return
    owner, session_id, _thread_id = _session_for_source(chat_id, user_id, message)
    try:
        from app.agent.task_stop import stop_agent_session

        result = asyncio.run(
            stop_agent_session(get_agent_kernel_runtime(), owner, session_id)
        )
        bot.reply_to(message, _stop_agent_summary(result), parse_mode="HTML", **_thread_kwargs(message))
    except Exception as exc:  # noqa: BLE001 - session-specific stop boundary
        logger.warning("Telegram Agent 会话停止失败 type=%s", type(exc).__name__)
        bot.reply_to(
            message,
            "无法核实当前会话的停止状态，请先查询任务状态，勿重复提交写操作。",
            **_thread_kwargs(message),
        )


def _apply_agent_control_action(action_name: str) -> str:
    if action_name == "enable_telegram" and not is_agent_enabled():
        raise ValueError("请先开启 Media Agent 全局开关")
    actions = {
        "enable_all": ({"AGENT_LLM_ENABLED": "1", "TG_AGENT_ENABLED": "1"}, "Media Agent 已开启"),
        "disable_all": ({"AGENT_LLM_ENABLED": "0", "TG_AGENT_ENABLED": "0"}, "Media Agent 已关闭"),
        "enable_telegram": ({"TG_AGENT_ENABLED": "1"}, "Telegram Agent 已开启"),
        "disable_telegram": ({"TG_AGENT_ENABLED": "0"}, "Telegram Agent 已关闭"),
    }
    try:
        updates, notice = actions[action_name]
    except KeyError as exc:
        raise ValueError("不支持的 Agent 控制操作") from exc
    with agent_runtime_transition():
        config.set_and_save(updates)
        invalidate_agent_runtime_generation(changed_keys=updates)
    with suppress(Exception):
        from app.modules.agent_runtime import request_agent_runtime_reconcile

        request_agent_runtime_reconcile()
    with suppress(Exception):
        from app.bot.handlers import request_command_menu_refresh

        request_command_menu_refresh()
    return notice


def handle_agent_control_action(
    bot: Any,
    call: Any,
    telebot_module: Any,
    action: dict[str, Any],
) -> None:
    chat_id, user_id = _identity(call)
    if telegram_agent_control_access(chat_id, user_id) != "allowed":
        bot.answer_callback_query(
            call.id, "当前身份无权管理 Media Agent", show_alert=True
        )
        return
    decision = str(action.get("decision") or "")
    value = action.get("value") if isinstance(action.get("value"), dict) else {}
    action_name = str(value.get("action") or "")
    if decision == "cancel":
        _edit_final(bot, call.message, "操作已取消。")
        bot.answer_callback_query(call.id, "操作已取消")
        return
    if decision == "preview" and action_name in {"enable_all", "disable_all"}:
        confirm_id, cancel_id = get_telegram_write_confirmation_store().create_pair(
            chat_id=chat_id,
            user_id=user_id,
            operation="agent_control",
            value={"action": action_name, "confirmed": True},
            message_thread_id=getattr(call.message, "message_thread_id", None),
        )
        markup = telebot_module.types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            telebot_module.types.InlineKeyboardButton(
                "确认开启全部" if action_name == "enable_all" else "确认关闭全部",
                callback_data=f"tgc:{confirm_id}",
            ),
            telebot_module.types.InlineKeyboardButton(
                "取消", callback_data=f"tgc:{cancel_id}"
            ),
        )
        _edit_final(
            bot,
            call.message,
            "<b>确认开启 Media Agent</b>\n将启用 Web、Telegram 和后台任务。"
            if action_name == "enable_all"
            else "<b>确认关闭 Media Agent</b>\n将停止 Agent 入口与后台任务；传统 Telegram 功能不受影响。",
            reply_markup=markup,
            rendered_html=True,
        )
        bot.answer_callback_query(call.id, "请再次确认")
        return
    if decision not in {"apply", "confirm"}:
        raise TelegramWriteConfirmationError("Agent 控制操作无效")
    if action_name in {"enable_all", "disable_all"} and not value.get("confirmed"):
        raise TelegramWriteConfirmationError("全局开关需要再次确认")
    try:
        notice = _apply_agent_control_action(action_name)
    except Exception as exc:  # noqa: BLE001 - Telegram transport boundary
        logger.warning("Telegram Agent 开关更新失败 type=%s", type(exc).__name__)
        notice = "操作未完成，请稍后重试。"
        _edit_final(bot, call.message, notice)
        bot.answer_callback_query(call.id, notice, show_alert=True)
        return
    _edit_final(bot, call.message, notice)
    bot.answer_callback_query(call.id, notice)
