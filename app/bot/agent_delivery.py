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
            and progress is not None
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
    if not reuse_registered:
        return publish_payload(payload, progress=progress)
    from app.modules.telegram_notification_center import deliver_agent_continuation_group
    from app.repositories.telegram_notifications import get_agent_continuation_group

    key = _delivery_group_key(owner, session_id, payload["delivery_id"], payload["delivery_route"]["chat_id"])
    if not get_agent_continuation_group(key):
        result = publish_payload(payload, progress=progress)
        if result.accepted or not get_agent_continuation_group(key):
            return result
    # 正常交付与原回执恢复可能先后到达，同一回合始终沿用已经登记的正文与编辑目标。
    return deliver_agent_continuation_group(key)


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
    runtime: Any, envelope: EffectEnvelope, state: SessionState, *, progress: Any,
) -> NotificationPublishResult | None:
    """只读取已确认的原回执，沿用原回合的投递标识和已送达卡片。"""
    from app.modules.telegram_notification_center import deliver_agent_continuation_group
    from app.repositories.telegram_notifications import (
        get_agent_continuation_group,
        latest_agent_delivery,
        newer_agent_edit_exists,
    )

    owner, session_id = envelope.owner, envelope.session_id
    route = normalize_delivery_route(envelope.delivery_route, owner=owner)
    if (not route or (state.owner, state.session_id) != (owner, session_id) or not state.lifecycle_id
            or not progress.message_id
            or telegram_owner_route_access(owner, chat_id=route["chat_id"]) != "allowed"):
        return None
    rows = latest_agent_delivery(owner=owner, session_id=session_id, lifecycle_id=state.lifecycle_id,
                                 route=route, delivered_message_id=progress.message_id)
    card = next((row for row in rows if row["message_id"] == progress.message_id and row["delivered_revision"] > 0), None)
    if card is None:
        return None
    part = json.loads(card["event_json"])["_agent_continuation_delivery"]
    view = asyncio.run(_confirmation_receipt_view(runtime.store, state, envelope.plan_id))
    if view is None:
        return None
    delivery_id = "foreground:" + view.turn_id
    key = _delivery_group_key(owner, session_id, delivery_id, route["chat_id"])
    if part["delivery_id"] == delivery_id:
        return deliver_agent_continuation_group(key)
    if (part.get("approval") or {}).get("plan_id") != envelope.plan_id:
        return None
    if get_agent_continuation_group(key):
        return deliver_agent_continuation_group(key)
    # 冻结的原卡若已被排队中的新回执接管，避免为旧结果新增一条更晚的编辑。
    if newer_agent_edit_exists(card, {**part, "edit_message_id": progress.message_id}):
        return None
    return publish_foreground_turn(
        runtime, view, owner=owner, session_id=session_id, delivery_route=route, progress=progress, reuse_registered=True,
    )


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


def _cancelled_effect_plan_ids(state: SessionState) -> set[str]:
    return {row["effect_plan_id"] for row in state.conversation
            if row.get("role") == "tool" and row.get("effect_cancelled") is True
            and isinstance(row.get("effect_plan_id"), str)}


def can_redisplay_candidate_draft(state: SessionState, draft: Mapping[str, Any]) -> bool:
    phase = draft.get("phase")
    if phase == "select":
        return True
    if phase not in {"approval", "result"} or state.pending_effect_plan_id:
        return False
    binding = state.metadata.get("ux_candidate_plan")
    if not isinstance(binding, dict) or binding.get("ref") != draft.get("candidate_ref"):
        return False
    plan_id = binding.get("plan_id")
    # 兼容已结算的原卡，以及取消已入库但卡片结算被中断的草稿。
    return (isinstance(plan_id, str) and bool(plan_id)
            and (phase == "result" or draft.get("plan_id") == plan_id)
            and plan_id in _cancelled_effect_plan_ids(state))


def candidate_recovery_source(
    state: SessionState, view: Mapping[str, Any], route: Mapping[str, Any], *, delivery_id: str = "",
) -> str:
    """核验从未发送的候选段，或同一回合已取消的确认卡。"""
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
    if state.pending_effect_plan_id or not isinstance(turn_id, str) or not turn_id:
        return ""
    cancelled_plans = _cancelled_effect_plan_ids(state)
    if not cancelled_plans:
        return ""
    # 同轮生成确认时只登记确认卡。用签名取消回执与原投递组绑定候选来源。
    rows = (get_agent_continuation_group(group_key) if group_key else
            latest_agent_delivery(**scope, route=route, approval_turn_id=turn_id))
    for row in rows:
        part = json.loads(row["event_json"])["_agent_continuation_delivery"]
        approval, source = part.get("approval"), part.get("delivery_id")
        if (isinstance(approval, dict) and approval.get("plan_id") in cancelled_plans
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
    draft = state.metadata.get("ux_candidate_draft") or {}
    has_draft = draft.get("candidate_ref") == view["ref"]
    predecessor = draft.get("delivery_id") if has_draft else ""
    if has_draft and (not predecessor or not can_redisplay_candidate_draft(state, draft)):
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
        predecessor = candidate_recovery_source(state, view, route)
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
