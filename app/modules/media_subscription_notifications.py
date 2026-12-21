"""媒体订阅事务 outbox 到统一 Telegram 通知中心的可靠移交。"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from app.modules.media_subscriptions import MediaSubscriptionError, strict_subscription_id
from app.repositories import media_experience as repository


from app.agent.public_safety import sanitize_public_text
from app.logger import get_logger
from app.modules.telegram_notification_policy import NotificationImportance
from app.notifier import NOTIFICATION_SECTION_BREAK, NotificationEvent, safe_int
from app.repositories.media_experience import (
    claim_due_notifications,
    mark_notification_sent,
    recover_notifications,
    retry_notification,
)

logger = get_logger(__name__)


def subscription_event(item: dict) -> tuple[NotificationEvent, NotificationImportance]:
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    title = sanitize_public_text(payload.get("title"), limit=120) or "媒体订阅"
    event_type = str(item.get("event_type") or "")
    submitted, existing, pending, review = (
        safe_int(payload.get(key), 0, minimum=0)
        for key in ("auto_submitted", "auto_existing", "auto_pending", "auto_review")
    )
    receipts = [
        (label, f"{count} 项")
        for label, count in (
            ("已提交", submitted), ("已有下载请求", existing),
            ("提交处理中", pending), ("需处理", review),
        )
        if count
    ]
    if event_type == "missing":
        missing = max(0, int(payload.get("missing_count") or 0))
        candidates = max(0, int(payload.get("candidate_count") or 0))
        action = str(payload.get("action") or "notify").strip().lower()
        fields = [
            ("目标媒体", title),
            NOTIFICATION_SECTION_BREAK,
            ("待补内容", f"{missing} 项"),
        ]
        scope = str(payload.get("search_status") or "")
        if dates := int(payload.get("unverified_air_date_count") or 0):
            fields.append(("待核实", f"{dates} 集播出日期未知"))
        if seasons := int(payload.get("unverified_season_count") or 0):
            fields.append(("待核实", f"{seasons} 季集数未知"))
        if candidates:
            fields.append(("候选", f"{candidates} 个"))
            if scope == "partial":
                fields.append(("检索范围", "仅部分结果已核实"))
        fields.extend(receipts)
        if review:
            heading = "⚠️ 追更下载需要处理"
            footer = "请在下载中心查看待处理事项。"
        elif submitted:
            heading = "✅ 追更已自动提交下载"
            footer = "下载与后续入库状态会继续由对应任务通知更新。"
        elif existing:
            heading = "📥 追更已有下载请求"
            footer = "请在下载中心查看已有任务的下载与入库状态。"
        elif pending:
            heading = "📥 追更下载提交处理中"
            footer = ""
        elif action == "confirm" and candidates:
            footer = "已找到候选，请在媒体追更中确认后再提交下载。"
            heading = "⚠️ 追更候选待确认"
        elif candidates:
            footer = "已找到可用候选，请在媒体追更中查看。"
            heading = "📺 追更发现待补内容"
        elif action == "notify":
            heading = "📺 追更发现待补内容"
            footer = "当前设置为仅通知，本轮未搜索资源。"
        elif scope != "complete":
            heading = "📺 追更发现待补内容"
            footer = {
                "partial": "本轮只核实了部分资源，请稍后再查。",
                "unavailable": "本轮未能核实资源站结果，请稍后重试。",
                "not_run": "本轮未搜索资源。",
            }.get(scope, "请在媒体追更中查看检查记录。")
        else:
            footer = "本轮未找到可用候选，可稍后重试或调整资源检索条件。"
            heading = "⚠️ 追更暂无可用资源"
        importance = (
            NotificationImportance.ACTION if review or not (submitted or existing or pending)
            else NotificationImportance.RESULT
        )
        return NotificationEvent(
            heading,
            fields=tuple(fields),
            footer=footer,
            layout="relaxed",
        ), importance
    if event_type == "satisfied":
        expected = max(0, int(payload.get("expected_count") or 0))
        local = max(0, int(payload.get("local_count") or 0))
        inflight = max(0, int(payload.get("inflight_count") or 0))
        heading = "✅ 追更已满足"
        fields = [("目标媒体", title), NOTIFICATION_SECTION_BREAK]
        if expected or local:
            fields.append(("已入库", f"{local}/{expected} 项" if expected else f"{local} 项"))
        if inflight:
            heading = "📥 追更等待入库"
            fields.append(("下载中或等待入库", f"{inflight} 项"))
        elif local < expected:
            heading = "📥 追更已覆盖"
            fields.append(("状态", "本轮无待补任务，入库状态待核对"))
        elif local:
            fields.append(("状态", "媒体库已收录"))
        else:
            fields.append(("状态", "当前没有检测到缺失内容"))
        return NotificationEvent(
            heading,
            fields=tuple(fields),
            layout="relaxed",
        ), NotificationImportance.RESULT
    if event_type == "inconclusive":
        reason = sanitize_public_text(payload.get("summary"), limit=220)
        return NotificationEvent(
            "⚠️ 追更检查无法得出结论",
            fields=(("目标媒体", title),),
            footer=reason or "请检查媒体服务器连接、媒体库映射与 TMDB 数据后重试。",
            layout="relaxed",
        ), NotificationImportance.ERROR
    return NotificationEvent(
        "⚠️ 追更检查异常",
        fields=(("目标媒体", title), *receipts),
        footer="本轮检查未能完成。请先核对下载记录，避免重复提交。" if receipts else "本轮检查未能完成，可稍后重试。",
        layout="relaxed",
    ), NotificationImportance.ERROR


def drain_media_subscription_notifications(*, limit: int = 20) -> bool:
    """移交订阅事务事件；领域记录只在统一通知中心接纳后确认。"""
    # 主动摘要复用同一周期唤醒与统一通知 outbox，不建立 Agent 专用线程。
    from app.modules.media_automation_rules import drain_automation_rules

    try:
        drain_automation_rules(limit=limit)
    except Exception as exc:
        logger.exception("主动媒体摘要调度失败 type=%s", type(exc).__name__)
    recover_notifications()
    claimed = claim_due_notifications(limit=limit)
    if not claimed:
        return True
    delivered = True
    from app.modules.telegram_notification_center import publish_notification_event
    from app.modules.telegram_notification_policy import (
        NotificationTopic,
        notifications_enabled,
    )

    for item in claimed:
        generation = int(item["lease_generation"])
        try:
            event_type = str(item.get("event_type") or "")
            event, importance = subscription_event(item)
            outcome = publish_notification_event(
                f"media-subscription:{item['id']}:{event_type}",
                event,
                topic=NotificationTopic.MEDIA_SUBSCRIPTION,
                importance=importance,
            )
            # 全局开关或通知等级主动抑制都属于已执行的消费策略；事务 outbox
            # 不应把同一条被策略拒绝的结果反复移交和重试。
            accepted = (
                bool(outcome)
                or (outcome.status or "") in {"disabled", "suppressed"}
                or not notifications_enabled()
            )
            if accepted:
                if not mark_notification_sent(item["id"], lease_generation=generation):
                    delivered = False
                continue
            delivered = False
            retry_notification(
                item["id"],
                lease_generation=generation,
                error=(outcome.status or "telegram_unavailable"),
            )
        except Exception as exc:
            # 单条内容、移交或 ACK 失败不能扣住同批次的其他领取项。
            delivered = False
            logger.warning(
                "媒体追更通知移交失败 notification=%s type=%s",
                item["id"], type(exc).__name__,
            )
            try:
                retry_notification(
                    item["id"], lease_generation=generation,
                    error="telegram_exception",
                )
            except Exception as retry_exc:
                # 重试状态也无法落盘时保留 sending，由既有租约恢复接管。
                logger.warning(
                    "媒体追更通知重试状态保存失败 notification=%s type=%s",
                    item["id"], type(retry_exc).__name__,
                )
    return delivered


def recover_media_subscription_notifications() -> int:
    recovered = recover_notifications()
    try:
        drain_media_subscription_notifications()
    except Exception as exc:
        logger.exception("媒体订阅通知恢复投递失败 type=%s", type(exc).__name__)
    return recovered


_RULE_FIELDS = {"enabled", "notify_on_missing", "notify_on_satisfied", "notify_on_error"}


def notification_arguments(arguments: dict[str, Any], *, reset: bool = False) -> dict[str, Any]:
    if (not isinstance(arguments, dict) or "subscription_id" not in arguments
            or set(arguments) - {"subscription_id", *_RULE_FIELDS}
            or (reset and set(arguments) != {"subscription_id"}) or (not reset and len(arguments) < 2)):
        raise MediaSubscriptionError("必须指定订阅编号和至少一个通知字段；重置仅接受订阅编号")
    for key in _RULE_FIELDS & arguments.keys():
        if not isinstance(arguments[key], bool):
            raise MediaSubscriptionError(f"{key} 必须是布尔值")
    return {**arguments, "subscription_id": strict_subscription_id(arguments["subscription_id"])}


def notification_rule(subscription_id: int) -> dict[str, Any]:
    rule = repository.get_notification_rule(strict_subscription_id(subscription_id))
    if rule is None:
        raise MediaSubscriptionError("媒体订阅不存在", code="precondition_failed")
    return rule


def prepare_rule_change(operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if operation not in {"set_notification", "reset_notification"}:
        raise MediaSubscriptionError("通知规则操作无效")
    args = notification_arguments(arguments, reset=operation == "reset_notification")
    current = notification_rule(args["subscription_id"])
    if operation == "reset_notification" and not current["explicit"]:
        raise MediaSubscriptionError("该订阅当前使用默认通知规则", code="precondition_failed")
    proposed = {key: args.get(key, current[key]) for key in _RULE_FIELDS} if operation == "set_notification" else None
    return {"arguments": args, "snapshot": {"operation": operation, "arguments": args, "current": current},
            "preview": {"ok": True, "status": "confirmation_required", "summary": "确认后修改全局媒体订阅通知规则",
                        "data": {"subscription_number": args["subscription_id"], "title": current["title"], "current": current, "proposed": proposed,
                                 "effects": ["只改变此订阅通知开关或恢复默认，不改巡检策略；通知仍沿既有通知中心及投递授权。"]}}}


def apply_rule_change(operation: str, arguments: dict[str, Any], *, expected_snapshot: dict[str, Any],
                      check_cancelled: Callable[[], None] = lambda: None) -> dict[str, Any]:
    prepared = prepare_rule_change(operation, arguments)
    if prepared["snapshot"] != expected_snapshot:
        raise MediaSubscriptionError("通知规则或订阅已变化，请重新预检", code="confirmation_stale")
    current = expected_snapshot["current"]
    args = prepared["arguments"]
    scope = {"expected_rule_revision": current["revision"], "expected_subscription_revision": current["subscription_revision"], "expected_rule": current,
             "check_cancelled": check_cancelled}
    check_cancelled()
    if operation == "set_notification":
        updated = repository.set_notification_rule(args["subscription_id"], **scope, updates={key: args[key] for key in args.keys() & _RULE_FIELDS})
    else:
        updated = repository.reset_notification_rule(args["subscription_id"], **scope)
    if not updated:
        raise MediaSubscriptionError("通知规则或订阅已变化，请重新预检", code="confirmation_stale")
    if operation == "reset_notification":
        # 返回本次事务的默认规则事实；不把后来另一写者的规则冒充重置回执。
        updated = {**current, **repository._DEFAULT_RULE, "revision": 0, "explicit": False}
    return {"ok": True, "status": "completed", "summary": "媒体订阅通知规则已更新" if operation == "set_notification" else "媒体订阅已恢复默认通知规则", "data": updated}


def today_summary() -> dict[str, Any]:
    from app.agent.public_safety import sanitize_public_text

    summary = repository.today_content_summary()
    summary["content_titles"] = [title for item in summary["content_titles"] if (title := sanitize_public_text(item, limit=120))][:8]
    return summary
