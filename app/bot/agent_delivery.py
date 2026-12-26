"""Agent 终态可靠交付、原冻结计划查看及通道事实；不调用模型或创建写入计划。"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.agent.kernel.adapters import ApprovalView, TurnView
from app.agent.owner_routes import normalize_delivery_route, telegram_owner_route_access
from app.bot.telegram_markdown import split_telegram_html

if TYPE_CHECKING:
    from app.agent.kernel.persistence import SQLiteKernelStore
    from app.agent.kernel.session_state import SessionState
    from app.agent.transports import EffectEnvelope
    from app.modules.telegram_notification_center import NotificationPublishResult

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
                for key, label in (("site_name", "来源"), ("size_text", "大小"), ("count", "数量")):
                    if item.get(key) not in (None, ""):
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
        "recovery": {"plan_command": "/agent_plan", "candidate_command": "/agent_plan candidates", "task_command": "/agent_task"},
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


def _delivery_group_key(owner: str, session_id: str, delivery_id: str, chat_id: str) -> str:
    from app.modules.telegram_notification_center import _continuation_digest, _event_key

    digest = _continuation_digest(owner, session_id, delivery_id)
    return _event_key("event", "agent", f"agent-continuation:{digest}:0", chat_id)


def confirmation_request_id(callback_id: str, message_id: int, route: Mapping[str, Any]) -> str:
    """让签名受理记录同时绑定本次点击的物理卡片。"""
    click = hashlib.sha256(callback_id.encode()).hexdigest()
    return f"tg-confirm:{message_id}:{route.get('message_thread_id', 0)}:{click}"


def _confirmation_message_id(request_id: str, route: Mapping[str, Any]) -> int:
    match = re.fullmatch(r"tg-confirm:([1-9][0-9]{0,18}):([0-9]{1,19}):[0-9a-f]{64}", request_id)
    if match is None or int(match[2]) != route.get("message_thread_id", 0):
        return 0
    return int(match[1])


def publish_payload(payload: dict[str, Any], *, progress: Any = None):
    from app.modules.telegram_notification_center import (
        deliver_agent_continuation_group,
        publish_agent_continuation_parts,
    )

    if progress is None:
        return publish_agent_continuation_parts(payload, deliver_now=True)
    key = _delivery_group_key(payload["owner"], payload["session_id"], payload["delivery_id"], payload["delivery_route"]["chat_id"])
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
    from app.repositories.telegram_notifications import get_agent_continuation_group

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
        if trusted_seed and payload["parts"][-1].get("candidate_ref"):
            # 升级前已登记的正文组保留冻结分段，供旧续行记录补 ACK。
            key = _delivery_group_key(owner, session_id, payload["delivery_id"], payload["delivery_route"]["chat_id"])
            rows = get_agent_continuation_group(key)
            if rows:
                frozen = json.loads(rows[0]["event_json"])["_agent_continuation_delivery"]
                if frozen.get("reply_parts_total") == len(payload["parts"]) - 1:
                    payload = {**payload, "parts": payload["parts"][:-1]}
        return publish_agent_continuation_parts(payload, allow_seed_recovery=trusted_seed)


def publish_foreground_turn(
    runtime: Any, view: TurnView, *, owner: str, session_id: str,
    delivery_route: Mapping[str, Any], progress: Any, reuse_registered: bool = False,
    initial_plan_id: str = "", confirmed_plan_id: str = "",
):
    from app.agent.transports import TransportInputError
    from app.bot.agent_adapter import _render_turn, prepare_agent_continuation_delivery
    from app.modules.telegram_notification_center import NotificationPublishResult

    state = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
    # 正在执行的确认有自己的生命周期，新请求被拒绝时只结束它自己的进度。
    rejected_before_admission = view.error_code == "effect_in_progress" or (
        not state.lifecycle_id and view.error_code in {"workspace_unavailable", "model_not_configured", "selection_invalid"}
    )
    if (rejected_before_admission and not view.lifecycle_id and view.status == "failed" and view.event_count == 1
            and not view.approval and not view.effect_result and view.task is None
            and not view.candidate_view and not view.tool_calls and not view.answer
            and progress is not None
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
    if initial_plan_id and initial_plan_id != state.pending_effect_plan_id:
        publish_plan_cancellation(state, initial_plan_id)
    if not reuse_registered:
        return publish_payload(payload, progress=progress)
    from app.modules.telegram_notification_center import deliver_agent_continuation_group
    from app.repositories.telegram_notifications import delivered_agent_plan_messages, get_agent_continuation_group

    route = payload["delivery_route"]
    key = _delivery_group_key(owner, session_id, payload["delivery_id"], route["chat_id"])
    # 正常交付与原回执恢复可能先后到达，同一回合始终沿用已经登记的正文与编辑目标。
    if get_agent_continuation_group(key):
        result = deliver_agent_continuation_group(key)
    else:
        if confirmed_plan_id and view.effect_result:
            part = payload["parts"][0]
            part["confirmed_plan_id"] = confirmed_plan_id
            message_id = _confirmation_message_id(view.request_id, route)
            if message_id:
                cards = delivered_agent_plan_messages(owner=owner, session_id=session_id, lifecycle_id=state.lifecycle_id,
                                                     plan_id=confirmed_plan_id, route=route, message_id=message_id)
                if cards:
                    part.update(edit_message_id=message_id, confirmed_approval_id=cards[0]["id"])
                # 只能编辑签名受理的原卡；原始登记已清理时照原话题发回执。
                progress = None
        result = publish_payload(payload, progress=progress)
    if not result.accepted and get_agent_continuation_group(key):
        result = deliver_agent_continuation_group(key)
    if confirmed_plan_id and result.accepted:
        publish_plan_settlement(state, confirmed_plan_id, delivery_route=payload["delivery_route"])
    return result


async def _confirmation_receipt_view(store: SQLiteKernelStore, state: SessionState, plan_id: str) -> TurnView | None:
    from app.agent.kernel.adapters import TurnViewBuilder
    from app.agent.kernel.completion_receipts import replay_confirmation_receipt
    from app.agent.kernel.events import AgentEventType
    from app.agent.kernel.session_guard import publication_execution_active

    claims = await store.list_events(owner=state.owner, session_id=state.session_id, confirmed_plan_id=plan_id, limit=2)
    if len(claims) != 1:
        return None
    claim = claims[0]
    request_id, turn_id = claim["request_id"], claim["turn_id"]
    active = state.metadata.get("active_publication") or {}
    if turn_id in (active.get("turn_id"), active.get("execution_turn_id")) and publication_execution_active(state):
        return None
    history = await store.list_events(
        owner=state.owner, session_id=state.session_id, request_id=request_id, turn_id=turn_id,
    )
    if not any(event["type"] == AgentEventType.TURN_STARTED
               and event["payload"].get("kind") == "confirmation"
               and event["payload"].get("channel") == "telegram" for event in history):
        return None

    async def original_events(**_scope):
        return history

    events = await replay_confirmation_receipt(state, plan_id=plan_id, request_id=request_id, read_events=original_events)
    if not events or events[0].turn_id != turn_id:
        return None
    builder = TurnViewBuilder()
    for event in events:
        builder.apply(event)
    return builder.build()


def recover_confirmation_delivery(
    runtime: Any, envelope: EffectEnvelope, state: SessionState, *, message_id: int,
    retry_failed_edit: bool = False,
) -> NotificationPublishResult | None:
    """只读取已确认的原回执，点击副卡仍沿用原受理记录。"""
    from app.modules.telegram_notification_center import deliver_agent_continuation_group
    from app.repositories.telegram_notifications import (
        delivered_agent_plan_messages,
        get_agent_continuation_group,
        requeue_agent_confirmation_edit,
    )

    owner, session_id = envelope.owner, envelope.session_id
    route = normalize_delivery_route(envelope.delivery_route, owner=owner)
    if (not route or (state.owner, state.session_id) != (owner, session_id) or not state.lifecycle_id
            or message_id <= 0
            or telegram_owner_route_access(owner, chat_id=route["chat_id"]) != "allowed"):
        return None
    view = asyncio.run(_confirmation_receipt_view(runtime.store, state, envelope.plan_id))
    if view is None:
        return None
    # 有原始物理身份的新请求只能在该话题恢复；旧请求仅沿用已有投递。
    original_message_id = _confirmation_message_id(view.request_id, route)
    if view.request_id.startswith("tg-confirm:") and not original_message_id:
        return None
    delivery_id = "foreground:" + view.turn_id
    key = _delivery_group_key(owner, session_id, delivery_id, route["chat_id"])
    group = get_agent_continuation_group(key)
    if group and json.loads(group[0]["event_json"])["_delivery_route"] != route:
        return None
    if not any(row["message_id"] == message_id and row["delivered_revision"] > 0 for row in group) and not (
        delivered_agent_plan_messages(owner=owner, session_id=session_id, lifecycle_id=state.lifecycle_id,
                                      plan_id=envelope.plan_id, route=route, message_id=message_id)
    ):
        return None
    if group:
        if retry_failed_edit and original_message_id:
            for row in group:
                if row["status"] == "failed" and row["message_id"] == original_message_id:
                    requeue_agent_confirmation_edit(
                        event_key=row["event_key"], owner=owner, session_id=session_id, lifecycle_id=state.lifecycle_id,
                        plan_id=envelope.plan_id, route=route, message_id=original_message_id,
                    )
        result = deliver_agent_continuation_group(key)
        if result.accepted:
            publish_plan_settlement(state, envelope.plan_id, delivery_route=route)
        return result
    # 历史回执没有物理身份时，只在同一话题独立投递，避免猜测主卡。
    return publish_foreground_turn(
        runtime, view, owner=owner, session_id=session_id, delivery_route=route, progress=None, reuse_registered=True,
        confirmed_plan_id=envelope.plan_id,
    )


def confirmation_receipt_notice(result: NotificationPublishResult, clicked_message_id: int) -> str:
    from app.repositories.telegram_notifications import get_agent_continuation_group

    rows = get_agent_continuation_group(result.event_key)
    if rows and (target := rows[0]["message_id"]) > 0 and target != clicked_message_id:
        return f"已取回原确认回执，请查看本话题消息 #{target}。"
    return "已取回原确认回执。"


async def _current_plan(runtime: Any, *, owner: str, session_id: str) -> ApprovalView | None:
    from app.agent.kernel.turn_display import pending_approval_view
    from app.bot.agent_adapter import _approval_from_delivery

    plan = await runtime.session.pipeline.get_pending_plan(owner=owner, session_id=session_id)
    return _approval_from_delivery(await pending_approval_view(runtime.store, plan)) if plan is not None else None


def publish_current_plan(
    runtime: Any, *, owner: str, session_id: str, delivery_route: Mapping[str, Any],
    request_id: str, expected_plan_id: str = "", page: int | None = None,
    edit_message_id: int = 0,
):
    from app.bot.agent_adapter import _preview_lines
    from app.agent.transports import TransportInputError
    from app.modules.telegram_notification_center import NotificationPublishResult, deliver_agent_continuation_group
    from app.repositories.telegram_notifications import get_agent_continuation_group, original_agent_plan_route

    route = normalize_delivery_route(delivery_route, owner=owner)
    if not route:
        return None
    state = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
    delivery_id = "plan-view:" + hashlib.sha256(request_id.encode()).hexdigest()
    key = _delivery_group_key(owner, session_id, delivery_id, route["chat_id"])

    def registered_view():
        rows = get_agent_continuation_group(key)
        if not rows:
            return None
        part = json.loads(rows[-1]["event_json"])["_agent_continuation_delivery"]
        if part["delivery_route"] != route:
            raise TransportInputError("该冻结计划属于另一话题，请回到原话题使用 /agent_plan；原计划未被修改。")
        if part["lifecycle_id"] != state.lifecycle_id:
            return NotificationPublishResult(True, status="suppressed")
        return deliver_agent_continuation_group(key)

    if page is None and (registered := registered_view()) is not None:
        return registered
    approval = asyncio.run(_current_plan(runtime, owner=owner, session_id=session_id))
    if approval is None or (expected_plan_id and approval.plan_id != expected_plan_id):
        return registered_view() if page is None else None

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
               "delivery_id": delivery_id,
               "delivery_route": route, "parts": parts}
    published = publish_payload(payload)
    # 重复更新若同时到达，优先复用已赢得登记的原文与状态。
    if page is None and published.status == "persist_failed":
        return registered_view() or published
    return published


def _cancelled_effect_plan_ids(state: SessionState) -> set[str]:
    return {receipt[0] for receipt in state.metadata.get("effect_cancellations", [])} | {
            row["effect_plan_id"] for row in state.conversation
            if row.get("role") == "tool" and row.get("effect_cancelled") is True
            and isinstance(row.get("effect_plan_id"), str)}


PLAN_CANCELLED_TEXT = "已取消，本次没有执行任何写操作。"
PLAN_CONFIRMED_TEXT = "本计划的确认已处理，请查看原确认回执或核对任务状态。"


def publish_plan_cancellation(
    state: SessionState, plan_id: str, *, delivery_route: Mapping[str, Any] | None = None,
    retry_message_id: int = 0,
) -> NotificationPublishResult | None:
    """用会话撤销回执撤下原话题已送达的所有同计划确认按钮。"""
    if plan_id not in _cancelled_effect_plan_ids(state):
        return None
    from app.modules.telegram_notification_center import NotificationPublishResult

    result = publish_plan_settlement(state, plan_id, delivery_route=delivery_route, message_id=retry_message_id,
                                     retry_failed_edit=retry_message_id > 0)
    return result if result is not None else NotificationPublishResult(False, status="missing_delivery")


def recover_plan_settlements(chat_id: str) -> None:
    """从原会话撤销凭据或已登记主回执补齐卡片收尾。"""
    from app.agent.kernel.persistence import SQLiteKernelStore
    from app.repositories.telegram_notifications import unsettled_agent_plan_scopes

    store = SQLiteKernelStore()
    current_scope = ("", "")
    state = None
    for row in unsettled_agent_plan_scopes(chat_id):
        scope = row["owner"], row["session_id"]
        if scope != current_scope:
            current_scope = scope
            try:
                state = store.load_existing_session(owner=scope[0], session_id=scope[1])
            except (TypeError, ValueError):
                state = None
        if state is not None and state.lifecycle_id == row["lifecycle_id"]:
            publish_plan_settlement(state, row["plan_id"], deliver_now=False)


def publish_plan_settlement(
    state: SessionState, plan_id: str, *, delivery_route: Mapping[str, Any] | None = None,
    message_id: int = 0, deliver_now: bool = True, retry_failed_edit: bool = False,
) -> NotificationPublishResult | None:
    """仅收尾已送达的冻结卡，保留承载执行回执的主消息。"""
    if not state.lifecycle_id or state.pending_effect_plan_id == plan_id:
        return None
    from app.modules.telegram_notification_center import deliver_agent_continuation_group
    from app.repositories.telegram_notifications import (
        agent_confirmation_receipt_target,
        delivered_agent_plan_messages,
        original_agent_plan_route,
        requeue_agent_confirmation_edit,
    )

    try:
        scope = {"owner": state.owner, "session_id": state.session_id,
                 "lifecycle_id": state.lifecycle_id, "plan_id": plan_id}
        route = normalize_delivery_route(original_agent_plan_route(**scope), owner=state.owner)
        if not route or telegram_owner_route_access(state.owner, chat_id=route["chat_id"]) != "allowed":
            return None
        if delivery_route is not None and normalize_delivery_route(delivery_route, owner=state.owner) != route:
            return None
        cancelled = plan_id in _cancelled_effect_plan_ids(state)
        if not cancelled:
            primary = agent_confirmation_receipt_target(**scope, route=route)
            if primary is None:
                return None
        else:
            primary = None
        text = PLAN_CANCELLED_TEXT if cancelled else PLAN_CONFIRMED_TEXT
        kind = "plan-cancel" if cancelled else "plan-confirmed"
        for card in delivered_agent_plan_messages(**scope, route=route, message_id=message_id):
            target = card["message_id"]
            if target == primary:
                continue
            # 复用已持久化的字段标识只编辑原卡，兼容已排队的取消回执。
            edit = {"html": text, "edit_message_id": target,
                    "plan_id": plan_id, "cancelled_approval_id": card["id"]}
            payload = {
                "version": 1, "owner": state.owner, "session_id": state.session_id,
                "lifecycle_id": state.lifecycle_id, "delivery_id": f"{kind}:{plan_id}:{target}",
                "delivery_route": route, "parts": [edit],
            }
            if deliver_now:
                if cancelled and retry_failed_edit and target == message_id:
                    key = _delivery_group_key(state.owner, state.session_id, payload["delivery_id"], route["chat_id"])
                    if requeue_agent_confirmation_edit(event_key=key, **scope, route=route, message_id=target):
                        return deliver_agent_continuation_group(key)
                published = publish_payload(payload)
                if message_id:
                    return published
            else:
                from app.modules.telegram_notification_center import publish_agent_continuation_parts

                publish_agent_continuation_parts(payload, wake=False)
    except Exception as exc:  # 交付故障不能覆盖真实确认或撤销结果。
        logger.warning("Telegram Agent 原卡终态登记失败 type=%s", type(exc).__name__)
    return None


async def recoverable_candidate_plans(runtime: Any, state: SessionState, candidate_ref: str) -> set[str]:
    plans = _cancelled_effect_plan_ids(state)
    binding = state.metadata.get("ux_candidate_plan")
    if isinstance(binding, dict) and binding.get("ref") == candidate_ref:
        plan_id = binding.get("plan_id")
        if not isinstance(plan_id, str) or not plan_id:
            return plans
        if binding.get("withdrawn") is True or (
            state.pending_effect_plan_id == plan_id
            and await runtime.session.pipeline.get_pending_plan_from_state(state) is None
        ):
            plans.add(plan_id)
    return plans


def can_redisplay_candidate_draft(state: SessionState, draft: Mapping[str, Any], recoverable: set[str]) -> bool:
    phase = draft.get("phase")
    if phase == "select":
        return True
    if state.pending_effect_plan_id and state.pending_effect_plan_id not in recoverable:
        return False
    if phase == "preview_cancelled":
        return True
    if phase == "previewing":
        from app.agent.kernel.session_guard import publication_execution_active

        active = state.metadata.get("active_publication") or {}
        request_id = draft.get("preview_request_id")
        return bool(request_id and active.get("request_id") != request_id) or not publication_execution_active(state)
    if phase not in {"approval", "result"}:
        return False
    binding = state.metadata.get("ux_candidate_plan")
    if not isinstance(binding, dict) or binding.get("ref") != draft.get("candidate_ref"):
        return False
    plan_id = binding.get("plan_id")
    draft_plan_id = draft.get("plan_id")
    # 用户可在对话里替换预检。重显时同时核对原草稿和同批最新计划均已撤下。
    return (isinstance(plan_id, str) and bool(plan_id)
            and plan_id in recoverable
            and (phase == "result" or (isinstance(draft_plan_id, str) and draft_plan_id in recoverable)))


def candidate_recovery_source(
    state: SessionState, view: Mapping[str, Any], route: Mapping[str, Any], recoverable: set[str], *, delivery_id: str = "",
) -> str:
    """核验从未发送的候选段，或同一回合已撤回或失效的确认卡。"""
    from app.repositories.telegram_notifications import (
        get_agent_continuation_group,
        latest_agent_delivery,
        prefix_suppressed_candidate_delivery,
    )

    group_key = _delivery_group_key(state.owner, state.session_id, delivery_id, route["chat_id"]) if delivery_id else ""
    scope = dict(owner=state.owner, session_id=state.session_id, lifecycle_id=state.lifecycle_id)
    if source := prefix_suppressed_candidate_delivery(**scope, route=route, candidate_ref=view["ref"], group_key=group_key):
        return source

    turn_id = view.get("turn_id")
    if (state.pending_effect_plan_id and state.pending_effect_plan_id not in recoverable) or not isinstance(turn_id, str) or not turn_id:
        return ""
    if not recoverable:
        return ""
    # 同轮生成确认时只登记确认卡。用签名取消回执与原投递组绑定候选来源。
    rows = (get_agent_continuation_group(group_key) if group_key else
            latest_agent_delivery(**scope, route=route, approval_turn_id=turn_id))
    for row in rows:
        part = json.loads(row["event_json"])["_agent_continuation_delivery"]
        approval, source = part.get("approval"), part.get("delivery_id")
        if (isinstance(approval, dict) and approval.get("plan_id") in recoverable
                and isinstance(source, str) and source.endswith(f":{turn_id}")
                and (not delivery_id or source == delivery_id) and part.get("delivery_route") == route
                and all(part.get(key) == value for key, value in scope.items())):
            return source
    return ""


def publish_current_candidates(
    runtime: Any, *, owner: str, session_id: str, delivery_route: Mapping[str, Any], request_id: str,
    bound_ref: str = "",
):
    from app.agent.domains.resources.selection import current_candidate_view
    from app.agent.transports import TransportInputError
    from app.modules.telegram_notification_center import deliver_agent_continuation_group
    from app.repositories.telegram_notifications import get_agent_continuation_group

    route = normalize_delivery_route(delivery_route, owner=owner)
    if not route:
        return None
    state = asyncio.run(runtime.store.load(owner=owner, session_id=session_id))
    view = asyncio.run(current_candidate_view(state=state, store=runtime.store))
    if not view or (bound_ref and bound_ref != view["ref"]):
        return None
    draft = state.metadata.get("ux_candidate_draft")
    if not isinstance(draft, dict):
        draft = {}
    has_draft = draft.get("candidate_ref") == view["ref"]
    predecessor = draft.get("delivery_id") if has_draft else ""
    recoverable = asyncio.run(recoverable_candidate_plans(runtime, state, view["ref"]))
    if has_draft and (not predecessor or not can_redisplay_candidate_draft(state, draft, recoverable)):
        return None

    def candidate_part(delivery_id: str):
        key = _delivery_group_key(owner, session_id, delivery_id, route["chat_id"])
        for row in get_agent_continuation_group(key):
            part = json.loads(row["event_json"])["_agent_continuation_delivery"]
            if part.get("candidate_ref") == view["ref"] and part.get("lifecycle_id") == state.lifecycle_id:
                if part.get("delivery_route") != route:
                    raise TransportInputError("该资源候选卡属于另一话题，请回到原话题重显。")
                return row
        return None

    delivery_id = "candidate-view:" + hashlib.sha256(request_id.encode()).hexdigest()
    if row := candidate_part(delivery_id):
        return deliver_agent_continuation_group(row["event_key"])
    if predecessor:
        original = candidate_part(predecessor)
        if original is None:
            return None
        if original["status"] in {"pending", "retry_wait", "sending"}:
            return deliver_agent_continuation_group(original["event_key"])
    else:
        predecessor = candidate_recovery_source(state, view, route, recoverable)
    if not predecessor:
        return None
    return publish_payload({
        "version": 1, "owner": owner, "session_id": session_id, "lifecycle_id": state.lifecycle_id,
        "delivery_id": delivery_id, "delivery_route": route,
        "parts": [{"html": "资源候选", "candidate_ref": view["ref"], "candidate_recovery_from": predecessor}],
    })


def handle_agent_plan(bot: Any, message: Any, telebot_module: Any = None) -> None:
    from app.agent.kernel.state_types import SelectionInvalidError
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
    candidate_request = str(getattr(message, "text", "") or "").split()[1:] == ["candidates"]
    command = "/agent_plan candidates" if candidate_request else "/agent_plan"
    label = "资源候选卡" if candidate_request else "原计划"
    try:
        owner, session_id, _ = _session_for_source(chat_id, user_id, message)
        runtime = get_agent_kernel_runtime()
        route = _delivery_route(message, owner=owner)
        scope = {"owner": owner, "session_id": session_id}
        request_id = _request_id(message, command)
        if candidate_request:
            from app.bot.agent_candidates import reply_candidate_ref

            bound_ref = asyncio.run(reply_candidate_ref(runtime, **scope, message=message, delivery_route=route))
            published = publish_current_candidates(runtime, **scope, delivery_route=route, request_id=request_id,
                                                   bound_ref=bound_ref)
        else:
            published = publish_current_plan(runtime, **scope, delivery_route=route, request_id=request_id)
        if published is None:
            notice = ("当前没有可重显的资源候选卡。请重新搜索，或使用 /agent_plan 查看冻结计划。" if candidate_request else
                      "当前没有可确认的冻结计划。用 /agent_plan candidates 重显当前候选，或用 /agent_task 查看任务。")
        elif not published.accepted:
            notice = f"{label}投递未能登记，请稍后重试 {command}。"
        elif published.status == "outcome_unknown":
            notice = f"{label}发送结果未知。请先核对聊天记录，需要时可再次发送 {command}。"
        elif published.status in {"failed", "suppressed"}:
            notice = f"{label}投递未完成，已停止自动重试。请核对 Telegram 通道后再用 {command}。"
        elif published.queued:
            notice = f"{label}已登记发送，将自动重试。有效期保持不变。"
        else:
            return
    except (TransportInputError, SelectionInvalidError) as exc:
        notice = str(exc)
    except Exception as exc:  # noqa: BLE001 - Telegram 命令边界不披露内部异常
        logger.warning("Telegram Agent 当前计划读取失败 type=%s", type(exc).__name__)
        notice = f"暂时无法核实{label}的投递，请稍后重试 {command}。"
    bot.reply_to(message, notice, **_thread_kwargs(message))
