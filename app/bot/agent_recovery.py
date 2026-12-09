"""Telegram 持久任务查看及用户明确授权的有界续行；不通过模型猜测授权。"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from contextlib import aclosing, suppress
from typing import Any

from app.agent.kernel.adapters import consume_events
from app.agent.kernel.events import AgentEvent, AgentEventType
from app.agent.kernel.references import ReferenceError
from app.agent.owner_routes import normalize_delivery_route
from app.bot.progress import TelegramProgress
from app.modules.telegram_topic_routing import (
    create_session_callback_route,
    resolve_session_callback_route,
)

_KIND = "ux_telegram_task_recovery"
logger = logging.getLogger(__name__)
_CALLBACK = re.compile(r"^agk:t:(?P<route>[A-Za-z0-9_-]{8,16}):(?P<handle>ref_[A-Za-z0-9_-]{24}):(?P<action>[rg])$")


def _budget_amount(value: int | float) -> str:
    return f"{value:,.1f}".rstrip("0").rstrip(".")


async def task_markup(runtime: Any, telebot: Any, *, owner: str, session_id: str, route: dict, task: dict):
    grant = task.get("grant") or {}
    if not task.get("task_id") or not (task.get("can_resume") or grant.get("available")):
        return None
    exhausted = task.get("budget_exhausted") is True
    if exhausted and not grant.get("available"):
        return None
    state = await runtime.store.load(owner=owner, session_id=session_id)
    action = "g" if exhausted else "r"
    handle = await runtime.store.put(
        owner=owner, session_id=session_id, kind=_KIND, ttl_seconds=600,
        value={"task_id": task["task_id"], "epoch": task["epoch"], "revision": task["revision"],
               "lifecycle_id": state.lifecycle_id, "delivery_route": route, "grant": action == "g"},
    )
    token = create_session_callback_route(owner, session_id, route.get("message_thread_id"))
    markup = telebot.types.InlineKeyboardMarkup(row_width=1)
    markup.add(telebot.types.InlineKeyboardButton(
        "追加一轮预算并继续" if exhausted else "从已保存进度继续",
        callback_data=f"agk:t:{token}:{handle.ref}:{action}",
    ))
    return markup


def task_text(task: dict) -> str:
    if not task.get("task_id"):
        return "当前会话没有可恢复的持久任务。可用 /agent_plan 查看现有冻结计划，或发送新的任务。"
    complete = ("已核验约定结果" if task.get("declared_checks_verified", task.get("goal_verified")) is True and task.get("verification_scope") == "scoped_contracts"
                else "检查记录已齐备，完整业务目标仍需核验")
    labels = {"complete": complete, "completed": complete, "partial": "部分完成", "blocked": "有阻塞项",
              "running": "正在执行", "waiting": "等待后台结果", "cancelled": "已取消", "pending": "待继续"}
    lines = ["<b>当前任务</b>", "状态：" + html.escape(labels.get(str(task.get("status") or ""), str(task.get("status") or "待核实")))]
    public_task = task.get("task") or {}
    if public_task.get("root_goal"):
        lines.append("目标：" + html.escape(str(public_task["root_goal"])))
    obligations = public_task.get("obligations") or []
    if obligations:
        verified = sum(item.get("state") == "verified" for item in obligations)
        lines.append(f"已核验检查项：{verified}/{len(obligations)}")
    for key, label in (("summary", "进度"), ("goal", "目标")):
        if task.get(key):
            lines.append(label + "：" + html.escape(str(task[key])))
    budget = task.get("budget") or {}
    units = (("model", "模型轮次"), ("tool", "工具调用"), ("token", "估算 Token 额度"), ("active", "活跃执行秒"))
    for key, label in units:
        used, limit = (budget.get("used") or {}).get(key), (budget.get("limit") or {}).get(key)
        if used is not None and limit is not None:
            lines.append(f"{label}：{_budget_amount(used)}/{_budget_amount(limit)}")
    grant = task.get("grant") or {}
    if task.get("reason") == "confirmation_pending":
        lines.append("已有冻结计划等待确认，请用 /agent_plan 查看或取消；本次不追加预算。")
    elif task.get("reason") == "confirmation_unavailable":
        lines.append("暂时无法核对确认计划，请稍后刷新任务状态。")
    elif task.get("reason") == "no_active_task":
        pass  # 已结算的任务只展示真实状态和历史用量。
    elif task.get("budget_exhausted"):
        if grant.get("available"):
            lines.append("当前任务预算已用完。点击“追加一轮预算并继续”才会增加本任务的受限额度；已保存的结果继续沿用。")
            increment = grant.get("increment") or {}
            additions = [f"{label} {_budget_amount(increment[key])}" for key, label in units if increment.get(key) is not None]
            if additions:
                lines.append("本次追加上限：" + "，".join(additions))
            if grant.get("remaining_grants") is not None:
                lines.append(f"剩余可追加次数：{grant['remaining_grants']}")
        elif grant.get("blocked_reason") == "configured_limit_below_spent":
            lines.append("宿主已收紧任务限额，追加一轮仍不足以继续；本次未消耗追加次数。请调整预算设置或缩小剩余任务范围。")
        else:
            lines.append("当前任务预算已用完，暂不能再追加。请查看已完成结果并缩小剩余任务范围。")
    elif not task.get("can_resume"):
        lines.append("当前没有可受理的续行动作。若正在执行或等待回执，请稍后再查看；存在冻结计划时请用 /agent_plan。")
    else:
        lines.append("点击按钮后从持久进度继续；新的写操作仍需单独确认。")
    if (budget.get("limit") or {}).get("token") is not None or (grant.get("increment") or {}).get("token") is not None:
        lines.append("Token 为任务预算的估算额度，不代表实际计费用量。")
    lines.append("\n/agent_plan — 查看或重发当前冻结计划\n/agent_task — 刷新任务状态")
    return "\n".join(lines)


def handle_agent_task(bot: Any, message: Any, telebot: Any) -> None:
    from app.bot.agent_adapter import (
        _delivery_route,
        _identity,
        _session_for_source,
        _thread_kwargs,
        get_agent_kernel_runtime,
        telegram_agent_access,
    )
    from app.bot.telegram_markdown import split_telegram_html

    chat_id, user_id = _identity(message)
    if telegram_agent_access(chat_id, user_id) != "allowed":
        bot.reply_to(message, "当前身份未获准使用 Media Agent。", **_thread_kwargs(message))
        return
    try:
        owner, session_id, _ = _session_for_source(chat_id, user_id, message)
        runtime = get_agent_kernel_runtime()
        task = asyncio.run(runtime.session.task_recovery(owner=owner, session_id=session_id))
        route = _delivery_route(message, owner=owner)
        markup = asyncio.run(task_markup(runtime, telebot, owner=owner, session_id=session_id, route=route, task=task))
        pages = split_telegram_html(task_text(task), limit=3700)
        for index, text in enumerate(pages):
            bot.send_message(text=text, parse_mode="HTML", reply_markup=markup if index == len(pages) - 1 else None, **route)
    except Exception as exc:  # noqa: BLE001 - 只读 Telegram 入口保留未知状态
        logger.warning("Telegram Agent 任务读取失败 type=%s", type(exc).__name__)
        bot.reply_to(message, "当前任务暂时无法核实；没有增加预算或启动续行，请稍后重试 /agent_task。", **_thread_kwargs(message))


def handle_task_callback(bot: Any, call: Any, telebot: Any, *, owner: str, message_thread_id: Any) -> None:
    from app.bot.agent_adapter import (
        AGENT_CANCELLATION,
        _delivery_route,
        _TelegramEventObserver,
        get_agent_kernel_runtime,
    )
    from app.bot.agent_delivery import publish_foreground_turn

    match = _CALLBACK.fullmatch(str(call.data or ""))
    if match is None:
        bot.answer_callback_query(call.id, "恢复按钮无效，请用 /agent_task 刷新。", show_alert=True)
        return
    try:
        session_id = resolve_session_callback_route(owner, match.group("route"), message_thread_id)
        if not session_id:
            raise ReferenceError("route expired")
        runtime = get_agent_kernel_runtime()
        snapshot = asyncio.run(runtime.store.resolve(match.group("handle"), owner=owner, session_id=session_id, expected_kind=_KIND))
        route = _delivery_route(call, owner=owner)
        state = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
        if (snapshot.get("lifecycle_id") != state.lifecycle_id
                or normalize_delivery_route(snapshot["delivery_route"], owner=owner) != route
                or snapshot.get("grant") != (match.group("action") == "g")):
            raise ReferenceError("task recovery context changed")
    except Exception as exc:  # noqa: BLE001 - 认证状态无法复核时禁止恢复
        logger.info("Telegram Agent 恢复授权未通过 type=%s", type(exc).__name__)
        bot.answer_callback_query(call.id, "恢复按钮已过期、任务已重置或不属于当前话题，请用 /agent_task 刷新。", show_alert=True)
        return
    bot.answer_callback_query(call.id, "正在核对任务及本次明确授权的额度" if snapshot["grant"] else "正在恢复已保存的任务")
    progress = TelegramProgress(
        bot, telebot, route["chat_id"], "Agent 任务续行", source_message=call.message,
        timeout_seconds=1800, prefer_persistent_message=True,
    ).begin("正在恢复任务…")
    observer = _TelegramEventObserver(progress)
    request_id = f"tgcb_{call.id}"[:128]
    cancellation = AGENT_CANCELLATION.get()
    try:
        async def resume():
            stop_task = None

            async def cancel_on_stop():
                assert cancellation is not None
                await cancellation.wait()
                try:
                    await runtime.session.cancel(owner=owner, session_id=session_id, request_id=request_id)
                except Exception as exc:
                    logger.warning("Telegram Agent 停机取消暂无法核实 type=%s", type(exc).__name__)

            async def observe(event: AgentEvent):
                nonlocal stop_task
                if cancellation is not None and event.type is AgentEventType.TURN_STARTED:
                    stop_task = asyncio.create_task(cancel_on_stop())
                await observer(event)

            events = runtime.session.resume_task(
                owner=owner, session_id=session_id, task_id=snapshot["task_id"], epoch=snapshot["epoch"],
                revision=snapshot["revision"], grant=snapshot["grant"], request_id=request_id,
                channel="telegram", delivery_route=route,
            )
            try:
                async with aclosing(events):
                    return await consume_events(events, observe=observe)
            finally:
                if stop_task is not None:
                    stop_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await stop_task

        view = asyncio.run(observer.consume(resume()))
        if (view.status == "failed" and not view.lifecycle_id and view.event_count == 1
                and view.error_code in {"task_resume_stale", "task_confirmation_pending",
                                        "task_confirmation_unavailable", "task_resume_already_applied"}):
            message = ("任务或检查点已变化，本次未续行。请用 /agent_task 刷新任务。"
                       if view.error_code == "task_resume_stale" else view.error_message)
            progress.finish(message, clear_reply_markup=True)
            return
        published = publish_foreground_turn(runtime, view, owner=owner, session_id=session_id, delivery_route=route, progress=progress)
        if not published.accepted:
            progress.finish("任务续行回执未能登记交付。请用 /agent_task 查看实际状态，勿重复追加额度。", clear_reply_markup=True)
    except Exception as exc:  # noqa: BLE001 - 不把续行未知结果声明为未执行
        logger.warning("Telegram Agent 续行状态未核实 type=%s", type(exc).__name__)
        progress.finish("本次续行状态暂无法核实，请用 /agent_task 查看；不要重复追加额度。", clear_reply_markup=True)
