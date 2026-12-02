"""Agent 终态可靠交付、原冻结计划查看及通道事实；不调用模型或创建写入计划。"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.agent.kernel.adapters import ApprovalView, TurnView
from app.agent.owner_routes import normalize_delivery_route, telegram_owner_route_access
from app.bot.telegram_markdown import split_telegram_html

logger = logging.getLogger(__name__)


def expiry_label(value: str) -> str:
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            return value
        return stamp.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, AttributeError):
        return value or "未提供；确认时仍会重新核验"


def compact_path(value: Any, limit: int = 190) -> str:
    """摘要保留路径末端和目标文件名；完整路径由分页详情提供。"""
    text = str(value or "").replace("\x00", "").strip()
    if len(text) <= limit:
        return text
    return text[:25] + "…" + text[-(limit - 26):]


def operation_lines(operation: Mapping[str, Any], *, compact: bool = False) -> list[str]:
    labels = {"rename": "改名", "move": "移动", "copy": "复制", "relocate": "移动并改名",
              "trash": "移入回收站", "create_directory": "新建目录"}
    source = str(operation.get("source_path") or operation.get("created_path") or "")
    target = str(operation.get("target_path") or "")
    name = str(operation.get("new_name") or "")
    if name:
        target = target.rstrip("/") + "/" + name if target else name
    label = labels.get(str(operation.get("op") or ""), "操作")
    lines = [html.escape(label)]
    if source:
        lines.append("来源：" + html.escape(compact_path(source) if compact else source))
    if target:
        lines.append("目标：" + html.escape(compact_path(target) if compact else target))
    return lines


def plan_detail_pages(approval: ApprovalView) -> list[str]:
    """冻结公开预检的所有对象完整分页；不截断尾部对象或目的文件名。"""
    data = dict(approval.preview.get("data") or {})
    lines = ["<b>冻结计划完整详情</b>", "有效期至：" + html.escape(expiry_label(approval.expires_at))]
    operations = data.get("operations")
    resources = data.get("resources")
    if isinstance(operations, list) and operations:
        lines.append(f"操作总数：{len(operations)} 项")
        for index, item in enumerate(operations, 1):
            if isinstance(item, Mapping):
                lines.append(f"\n<b>{index}.</b> " + "\n".join(operation_lines(item)))
    elif isinstance(resources, list) and resources:
        lines.append(f"对象总数：{len(resources)} 项")
        for index, item in enumerate(resources, 1):
            if isinstance(item, Mapping):
                lines.append(f"\n<b>{index}.</b> " + html.escape(str(item.get("title") or "未命名资源")))
                for key, label in (("site_name", "来源"), ("count", "数量")):
                    if item.get(key) is not None:
                        lines.append(label + "：" + html.escape(str(item[key])))
    else:
        lines.append(html.escape(json.dumps(data or dict(approval.preview), ensure_ascii=False, indent=2)))
    for effect in data.get("effects") or []:
        lines.append("\n执行内容：" + html.escape(str(effect)))
    for key, label in (("impact", "影响"), ("reversibility", "撤销")):
        if approval.confirmation.get(key):
            lines.append("\n" + label + "：" + html.escape(str(approval.confirmation[key])))
    lines.append("\n查看、翻页和重发均沿用这张冻结计划，不延长有效期。确认时重新核对云盘状态。")
    return list(split_telegram_html("\n".join(lines), limit=3350)) or ["该计划未提供可展示的详情。"]


def interaction_status(
    *, owner: str, session_id: str, channel: str,
    delivery_route: Mapping[str, Any] | None = None, plan_id: str = "",
) -> dict[str, Any]:
    """宿主注入的公开事实投影；owner/地址/内部标识均不进入返回值。"""
    if channel != "telegram":
        return {"channel": channel, "capabilities": {"explicit_confirmation": True,
                "plan_inspect": True, "plan_details": True, "web_mirror_read_only": False}}
    result: dict[str, Any] = {
        "channel": "telegram",
        "capabilities": {"plan_inspect": True, "plan_republish": True, "plan_details": True,
                         "explicit_confirmation": True, "web_mirror_read_only": True},
        "recovery": {"plan_command": "/agent_plan", "task_command": "/agent_task"},
        "delivery": {"state": "unknown", "parts_total": 0, "parts_delivered": 0},
    }
    try:
        route = normalize_delivery_route(delivery_route or {}, owner=owner)
        if not route or telegram_owner_route_access(owner, chat_id=route["chat_id"]) != "allowed":
            return result
        from app.agent.kernel.persistence import SQLiteKernelStore
        from app.repositories.telegram_notifications import latest_agent_delivery

        state = SQLiteKernelStore().load_existing_session(owner=owner, session_id=session_id)
        if state is None:
            return result
        rows = latest_agent_delivery(owner=owner, session_id=session_id, lifecycle_id=state.lifecycle_id,
                                     route=route, plan_id=plan_id)
        statuses = {row["status"] for row in rows}
        totals = {json.loads(row["event_json"])["_agent_continuation_delivery"].get("reply_parts_total") for row in rows}
        total = next(iter(totals)) if len(totals) == 1 else None
        complete_group = type(total) is int and total == len(rows) and total > 0
        status = next((value for value in ("outcome_unknown", "failed", "suppressed", "retry_wait", "sending", "pending")
                       if value in statuses), "delivered" if statuses == {"sent"} and complete_group else "unknown" if rows else "unpublished")
        result["delivery"] = {"state": "queued" if status == "pending" else status,
                              "parts_total": total if complete_group else 0, "parts_delivered": sum(row["status"] == "sent" for row in rows)}
    except Exception as exc:  # noqa: BLE001 - 只读宿主边界，失败不得猜测送达状态
        logger.info("Telegram Agent 送达事实读取失败 type=%s", type(exc).__name__)
    return result


def publish_payload(payload: dict[str, Any], *, progress: Any = None):
    from app.modules.telegram_notification_center import (
        _continuation_digest,
        _event_key,
        deliver_agent_continuation_group,
        publish_agent_continuation_parts,
    )

    if progress is None:
        return publish_agent_continuation_parts(payload, deliver_now=True)
    digest = _continuation_digest(payload["owner"], payload["session_id"], payload["delivery_id"])
    key = _event_key("event", "agent", f"agent-continuation:{digest}:0", payload["delivery_route"]["chat_id"])
    with progress.bind_delivery(key):
        if progress.message_id:
            payload["parts"][0]["edit_message_id"] = int(progress.message_id)
        published = publish_agent_continuation_parts(payload, wake=False)
        if not published.accepted:
            return published
        progress.handoff()
    return deliver_agent_continuation_group(published.event_key)


def publish_saved_continuation(payload: Mapping[str, Any]):
    """仅签名会话里仍保留的原完整 seed 可补齐升级前的半组；模型无此授权位。"""
    from app.agent.kernel.persistence import SQLiteKernelStore
    from app.agent.kernel.session_guard import session_scope_guard
    from app.bot.agent_adapter import prepare_agent_continuation_delivery
    from app.modules.telegram_notification_center import publish_agent_continuation_parts

    owner, session_id = payload.get("owner"), payload.get("session_id")
    if not isinstance(owner, str) or not owner or not isinstance(session_id, str) or not session_id:
        return publish_agent_continuation_parts(payload)
    with session_scope_guard(owner, session_id, kind="delivery"):
        state = SQLiteKernelStore().load_existing_session(owner=owner, session_id=session_id)
        trusted_seed = False
        if state is not None and state.lifecycle_id == payload.get("lifecycle_id"):
            record = (state.metadata.get("continuation_deliveries") or {}).get(payload.get("delivery_id"))
            if (isinstance(record, Mapping) and record.get("delivery_id") == payload.get("delivery_id")
                    and isinstance(record.get("expires_at"), (int, float)) and record["expires_at"] > time.time()):
                original = prepare_agent_continuation_delivery(
                    record["delivery_view"], owner=owner, session_id=session_id,
                    delivery_route=record["delivery_route"], delivery_id=record["delivery_id"], lifecycle_id=state.lifecycle_id,
                )
                trusted_seed = original == payload
        return publish_agent_continuation_parts(payload, allow_seed_recovery=trusted_seed)


def publish_foreground_turn(
    runtime: Any, view: TurnView, *, owner: str, session_id: str,
    delivery_route: Mapping[str, Any], progress: Any, candidate: Mapping[str, Any] | None = None,
    extra_text: str = "",
):
    from app.agent.transports import TransportInputError
    from app.bot.agent_adapter import _render_turn, prepare_agent_continuation_delivery
    from app.modules.telegram_notification_center import NotificationPublishResult

    state = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
    # 准入拒绝发生在 begin_turn 之前，刻意没有持久会话或发布租约。
    # 只收尾这次请求的无副作用错误，不为它伪造生命周期或可靠投递回执。
    if (not view.lifecycle_id and not state.lifecycle_id and view.status == "failed" and view.event_count == 1
            and not view.approval and not view.effect_result and view.task is None
            and not view.candidate_view and not view.tool_calls and not view.answer
            and not candidate and not extra_text and progress is not None
            and view.error_code in {"workspace_unavailable", "model_not_configured", "selection_invalid"}
            and (state.owner, state.session_id) == (owner, session_id)
            and view.session_id == session_id):
        route = normalize_delivery_route(delivery_route, owner=owner)
        progress_route = normalize_delivery_route({"chat_id": str(progress.chat_id),
            "message_thread_id": progress.message_thread_id}, owner=owner)
        if not route or route != progress_route or telegram_owner_route_access(owner, chat_id=route["chat_id"]) != "allowed":
            return NotificationPublishResult(False, status="invalid_delivery")
        delivered = progress.finish(_render_turn(view), clear_reply_markup=True)
        return NotificationPublishResult(True, delivered=bool(delivered), status="admission_rejected")
    if not view.lifecycle_id:
        raise TransportInputError("前台结果缺少已核验的回合生命周期")
    if view.lifecycle_id != state.lifecycle_id:
        return NotificationPublishResult(False, status="lifecycle_invalidated")
    payload = prepare_agent_continuation_delivery(
        view.to_dict(), owner=owner, session_id=session_id, delivery_route=delivery_route,
        delivery_id="foreground:" + view.turn_id, lifecycle_id=view.lifecycle_id,
    )
    if candidate:
        payload["parts"].append({"html": str(candidate["html"]), "candidate_handle": str(candidate["handle"])})
    elif extra_text:
        payload["parts"].extend({"html": text} for text in split_telegram_html(extra_text, limit=3700))
    return publish_payload(payload, progress=progress)


def _current_plan(runtime: Any, *, owner: str, session_id: str) -> ApprovalView | None:
    from app.bot.agent_adapter import _approval_from_delivery

    plan = asyncio.run(runtime.session.pipeline.get_pending_plan(owner=owner, session_id=session_id))
    return _approval_from_delivery(plan.public_approval_dict()) if plan is not None else None


def publish_current_plan(
    runtime: Any, *, owner: str, session_id: str, delivery_route: Mapping[str, Any],
    request_id: str, expected_plan_id: str = "", page: int | None = None,
    edit_message_id: int = 0,
):
    from app.bot.agent_adapter import _preview_lines

    state = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
    approval = _current_plan(runtime, owner=owner, session_id=session_id)
    if approval is None or (expected_plan_id and approval.plan_id != expected_plan_id):
        return None
    from app.agent.transports import TransportInputError
    from app.repositories.telegram_notifications import original_agent_plan_route

    route = normalize_delivery_route(delivery_route, owner=owner)
    original_route = original_agent_plan_route(owner=owner, session_id=session_id,
                                               lifecycle_id=state.lifecycle_id, plan_id=approval.plan_id)
    if original_route and route != original_route:
        raise TransportInputError("该冻结计划属于另一话题，请回到原话题使用 /agent_plan；原计划未被修改。")
    if page is None:
        body = "\n".join(_preview_lines(approval))
        facts = interaction_status(owner=owner, session_id=session_id, channel="telegram",
                                   delivery_route=delivery_route, plan_id=approval.plan_id)
        labels = {"unpublished": "尚无该计划的投递记录", "queued": "已登记，等待发送", "sending": "正在发送",
                  "delivered": "已取得 Telegram 送达回执", "retry_wait": "发送暂受限，已安排重试",
                  "outcome_unknown": "发送结果未知；本次按你的明确请求重发原卡", "failed": "上次发送失败",
                  "suppressed": "上次投递已停止", "unknown": "暂无法核实送达状态"}
        body += "\n\n<b>此前投递</b>：" + labels.get(facts["delivery"]["state"], "暂无法核实送达状态")
        chunks = split_telegram_html(body, limit=3700)
    else:
        pages = plan_detail_pages(approval)
        if page < 0 or page >= len(pages):
            raise ValueError("计划页码无效，请重新查看当前计划。")
        chunks = [f"<b>第 {page + 1}/{len(pages)} 页</b>\n有效期至：{html.escape(expiry_label(approval.expires_at))}\n" + pages[page]]
    parts: list[dict[str, Any]] = [{"html": chunk, "plan_id": approval.plan_id} for chunk in chunks]
    parts[-1]["approval"] = approval.to_dict()
    if page is not None:
        parts[-1]["detail_page"] = page
        if edit_message_id > 0:
            parts[0]["edit_message_id"] = edit_message_id
    payload = {"version": 1, "owner": owner, "session_id": session_id, "lifecycle_id": state.lifecycle_id,
               "delivery_id": "plan-view:" + hashlib.sha256(request_id.encode()).hexdigest(),
               "delivery_route": route, "parts": parts}
    return publish_payload(payload)


def handle_agent_plan(bot: Any, message: Any, telebot_module: Any = None) -> None:
    from app.agent.transports import TransportInputError
    from app.bot.agent_adapter import (
        _delivery_route,
        _identity,
        _request_id,
        _session_for_source,
        _thread_kwargs,
        get_agent_kernel_runtime,
        telegram_agent_access,
    )

    chat_id, user_id = _identity(message)
    if telegram_agent_access(chat_id, user_id) != "allowed":
        bot.reply_to(message, "当前身份未获准使用 Media Agent。", **_thread_kwargs(message))
        return
    try:
        owner, session_id, _ = _session_for_source(chat_id, user_id, message)
        published = publish_current_plan(
            get_agent_kernel_runtime(), owner=owner, session_id=session_id,
            delivery_route=_delivery_route(message, owner=owner), request_id=_request_id(message, "/agent_plan"),
        )
        if published is None:
            notice = "当前没有可确认的冻结计划。原卡可能已过期、已处理或被替代；请先用 /agent_task 查看任务，再请求重新预检。"
        elif not published.accepted:
            notice = "这次投递未能登记，请稍后重试 /agent_plan 核实当前计划；没有创建或执行新的写入。"
        elif published.status == "outcome_unknown":
            notice = "本次发送结果未知。没有重新规划或执行写入；先检查聊天记录，需要时可明确再发 /agent_plan。"
        elif published.status in {"failed", "suppressed"}:
            notice = "本次投递未完成，已停止自动重试。没有重新规划或执行写入；请核对 Telegram 通道后再用 /agent_plan。"
        elif published.status == "retry_wait":
            notice = "原计划已登记发送；目前尚未取得完整送达回执，稍后会自动重试。有效期保持不变。"
        else:
            return
    except TransportInputError as exc:
        notice = str(exc)
    except Exception as exc:  # noqa: BLE001 - Telegram 命令边界不披露内部异常
        logger.warning("Telegram Agent 当前计划读取失败 type=%s", type(exc).__name__)
        notice = "当前计划或投递状态暂时无法核实，请稍后重试 /agent_plan；没有提交新的写入。"
    bot.reply_to(message, notice, **_thread_kwargs(message))
