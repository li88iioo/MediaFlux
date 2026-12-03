"""Agent 跳过整理待确认组的读取与冻结范围。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from app import database as db
from app.agent.public_safety import sanitize_resource_title
from app.modules.organize_confirmation_batches import MAX_SELECTION
from app.modules.organize_confirmations import decode_row
from app.repositories import organize_confirmations


def bound_organize_batch(
    reply_context: Mapping[str, Any], delivery_route: Mapping[str, Any], *, for_write: bool = False,
) -> dict[str, Any] | None:
    if "organize_batch" not in reply_context:
        return None
    binding = reply_context.get("organize_batch")
    if not isinstance(binding, Mapping):
        raise TypeError("当前回复未关联可核验的整理确认批次")
    batch_id = binding.get("batch_id")
    chat_id = binding.get("chat_id")
    message_id = binding.get("message_id")
    thread_id = binding.get("thread_id")
    if (
        not isinstance(batch_id, str) or not batch_id
        or not isinstance(chat_id, str) or not chat_id or chat_id != str(delivery_route.get("chat_id") or "")
        or type(message_id) is not int or message_id < 1
        or (thread_id is not None and type(thread_id) is not int)
        or (thread_id or 1) != (delivery_route.get("message_thread_id") or 1)
    ):
        raise ValueError("整理确认批次与当前 Telegram 会话或话题不一致")
    from app.repositories.telegram_notifications import (
        get_delivered_confirmation_batch_view,
    )

    view = get_delivered_confirmation_batch_view(chat_id, message_id, thread_id=thread_id)
    if view is None or view["batch_id"] != batch_id:
        raise ValueError("原整理确认卡已变更或失效，请回复当前批次摘要")
    detail_token = binding.get("detail_token")
    if for_write and (not isinstance(detail_token, str) or view["detail_token"] != detail_token):
        raise ValueError("无法核验所引用确认卡的写入范围，请回复当前确认卡")
    return {"batch_id": batch_id, "chat_id": chat_id, "message_id": message_id, "thread_id": thread_id,
            "detail_token": detail_token}


def scoped_batch_id(batch_id: str, binding: Mapping[str, Any] | None) -> str:
    if not isinstance(batch_id, str) or len(batch_id) > 500 or batch_id != batch_id.strip():
        raise ValueError("整理确认批次编号无效")
    if binding is None:
        return batch_id
    if batch_id and batch_id != binding["batch_id"]:
        raise ValueError("只能处理当前引用的整理确认批次")
    return str(binding["batch_id"])


def scoped_confirmation_ids(
    confirmation_ids: list[str] | None, binding: Mapping[str, Any] | None,
) -> list[str] | None:
    detail_token = binding.get("detail_token") if binding is not None else None
    if not isinstance(detail_token, str) or not detail_token:
        return confirmation_ids
    if confirmation_ids is not None and (
        not isinstance(confirmation_ids, list) or not confirmation_ids
        or any(token != detail_token for token in confirmation_ids)
    ):
        raise ValueError("只能处理当前引用的单个待确认组")
    return [detail_token]


def prepare_skip(
    confirmation_ids: list[str] | None, *, batch_id: str, chat_id: str | None,
    binding: Mapping[str, Any] | None,
) -> tuple[dict, list[dict]]:
    batch_id = scoped_batch_id(batch_id, binding)
    confirmation_ids = scoped_confirmation_ids(confirmation_ids, binding)
    tokens = None
    if confirmation_ids is not None:
        if (
            not isinstance(confirmation_ids, list) or not 1 <= len(confirmation_ids) <= MAX_SELECTION
            or any(not isinstance(token, str) or not token.strip() or len(token) > 100 for token in confirmation_ids)
        ):
            raise ValueError(f"请选择 1–{MAX_SELECTION} 组待确认媒体")
        tokens = list(dict.fromkeys(confirmation_ids))
    elif not batch_id:
        raise ValueError("请明确指定整理确认批次或待确认组编号")
    # 同一个 SQLite 读事务冻结全批集合，覆盖默认页面之后的组，也避免跨页偏移漂移。
    result = organize_confirmations.query_organize_confirmations(
        batch_id=batch_id, chat_id=chat_id,
        tokens=tokens, status="all" if tokens is not None else "pending",
        page_size=MAX_SELECTION, selection_limit=0,
    )
    if result["total"] > len(result["rows"]):
        raise ValueError(f"批次待确认组超过 {MAX_SELECTION} 组，请先分页查看，再指定要跳过的组编号")
    rows = {row["token"]: row for row in result["rows"]}
    selection = tokens if tokens is not None else list(rows)
    if binding is not None and any(token not in rows for token in selection):
        raise ValueError("所选组不在当前引用的整理确认批次或会话内")

    resources: list[dict] = []
    snapshots = {}
    rejected = []
    timestamp = db.now()
    for token in selection:
        row = rows.get(token)
        if row is None or row["status"] != "pending" or row["expires_at"] <= timestamp:
            rejected.append({"confirmation_id": token, "skipped": False, "status": "rejected",
                             "error": "该组不存在、不在指定批次或已离开待确认状态"})
            continue
        payload = decode_row(row)
        identity = sanitize_resource_title(payload.get("identity"), limit=120) or "未识别媒体"
        source = sanitize_resource_title(row["source_name"], limit=70)
        resources.append({"confirmation_id": token, "title": f"{identity} · {source}" if source else identity})
        snapshots[token] = organize_confirmations.organize_confirmation_skip_snapshot(row)
    return {
        "batch_id": batch_id, "chat_id": chat_id, "binding": dict(binding) if binding is not None else None,
        "selection": selection, "snapshots": snapshots, "rejected": rejected,
    }, resources
