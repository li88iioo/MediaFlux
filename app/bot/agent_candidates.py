"""Telegram 资源批选的薄 UI：短句柄、原位键盘、持久化 CAS；不执行下载。"""
from __future__ import annotations

import asyncio
import html
import json
import re
import time
from collections.abc import Mapping
from contextlib import nullcontext, suppress
from copy import deepcopy
from typing import Any

from app.agent.domains.resources.selection import current_candidate_view
from app.agent.kernel.references import ReferenceError
from app.agent.kernel.session_guard import delivery_lifecycle_guard, session_scope_guard
from app.agent.kernel.state_types import (
    PublicationLease,
    SelectionInvalidError,
    SessionBusyError,
    StalePublicationError,
    StateUpdate,
)
from app.bot.telegram_compat import call_telegram_edit

CALLBACK_RE = re.compile(
    r"^agk:s:(?:(?P<route>[A-Za-z0-9_-]{8,16}):)?"
    r"(?P<handle>ref_[A-Za-z0-9_-]{24}):"
    r"(?P<action>i(?:[1-9]|[1-4][0-9]|50)|t(?:qb|guangya|both)|[benprx])$"
)
_DRAFT_KIND = "ux_telegram_candidate"
_PAGE_SIZE = 8


def _short(item: dict[str, Any]) -> str:
    coverage = item.get("coverage")
    media_title = str(item.get("media_title") or "")[:64]
    title = str(item.get("title") or media_title or "资源")[:80]
    if media_title and media_title.casefold() not in title.casefold():
        title = f"{media_title} · {title}"[:80]
    details = []
    if isinstance(coverage, list) and len(coverage) == 3:
        season, start, end = coverage
        details.append(f"{'S' + str(season) + ' · ' if season else ''}{start:02}–{end:02} 集")
    tags = item.get("tags") or {}
    details.extend(str(tags[key])[:20] for key in ("resolution", "effect", "media")
                   if tags.get(key) and str(tags[key]).casefold() not in title.casefold())
    return " · ".join([f"#{item['position']} {title}", *details])


def _page(items: list[dict], page: int) -> list[dict]:
    start = page * _PAGE_SIZE
    return items[start:start + _PAGE_SIZE]


async def _commit_draft(store: Any, state: Any, draft: dict, *, expected: str | None) -> None:
    lease = PublicationLease(state.owner, state.session_id, state.generation, "candidate-ui", "candidate-ui")
    await store.commit(lease, updates=(StateUpdate(
        "metadata.ux_candidate_draft", {"expected": expected, "next": draft}, mode="compare_candidate",
    ),))


async def save_draft(runtime: Any, *, owner: str, session_id: str, view: dict, draft: dict, expected: str | None) -> dict:
    state = await runtime.store.load(owner=owner, session_id=session_id)
    current = await current_candidate_view(state=state, store=runtime.store)
    if not current or current["ref"] != view["ref"]:
        raise SelectionInvalidError()
    handle = await runtime.store.put(
        owner=owner, session_id=session_id, kind=_DRAFT_KIND,
        value={"candidate_ref": view["ref"], "selection_ref": view["selection_ref"]},
        ttl_seconds=max(1, int(view["expires_at"] - time.time())),
    )
    updated = {**deepcopy(draft), "handle": handle.ref, "candidate_ref": view["ref"], "selection_ref": view["selection_ref"]}
    await _commit_draft(runtime.store, state, updated, expected=expected)
    return updated


def _handled_positions(view: dict, target: str) -> set:
    receipt = view.get("last_result") or {}
    history = receipt.get("handled_by_target") or {}
    return set(history.get(target, receipt.get("handled_positions", []) if receipt.get("target") == target else []))


async def start_draft(runtime: Any, *, owner: str, session_id: str, view: dict, delivery_id: str = "") -> dict:
    target = (view.get("last_result") or {}).get("target") or view.get("target", "guangya")
    return await save_draft(runtime, owner=owner, session_id=session_id, view=view, expected=None, draft={
        "positions": sorted(set(view.get("recommended_positions") or []) - _handled_positions(view, target)), "target": target,
        "expanded": False, "page": 0, "phase": "select", "plan_id": "", "message_id": None, "delivery_id": delivery_id,
    })


async def load_draft(
    runtime: Any, *, owner: str, session_id: str, handle: str, message_id: int, allow_refresh: bool = False,
) -> tuple[dict, dict]:
    bound = await runtime.store.resolve(handle, owner=owner, session_id=session_id, expected_kind=_DRAFT_KIND)
    state = await runtime.store.load(owner=owner, session_id=session_id)
    view = await current_candidate_view(state=state, store=runtime.store)
    draft = state.metadata.get("ux_candidate_draft")
    if (
        not view or not isinstance(draft, dict)
        or bound.get("candidate_ref") != view["ref"] or bound.get("selection_ref") != view["selection_ref"]
        or draft.get("message_id") not in (None, message_id)
        or (draft.get("handle") != handle and not (
            allow_refresh and draft.get("message_id") == message_id and (
                draft.get("refresh_handle") == handle
                or (draft.get("phase") in {"previewing", "approval"} and draft.get("preview_handle") == handle)
            )
        ))
    ):
        raise SelectionInvalidError("候选或按钮状态已更新，请使用当前消息中的按钮。")
    return view, deepcopy(draft)


async def delivery_draft(runtime: Any, payload: Mapping[str, Any], *, message_id: int) -> tuple[dict, dict]:
    owner, session_id = payload["owner"], payload["session_id"]
    if not payload.get("candidate_ref"):
        # 已登记的旧 outbox 仍按冻结句柄通过同一原位卡渲染。
        return await load_draft(runtime, owner=owner, session_id=session_id,
                                handle=payload["candidate_handle"], message_id=message_id)
    predecessor = payload.get("candidate_recovery_from")
    # 重显时与预检准入互斥，核对活性和轮换草稿必须在同一窗口完成。
    with session_scope_guard(owner, session_id) if predecessor else nullcontext():
        state = await runtime.store.load(owner=owner, session_id=session_id)
        view = await current_candidate_view(state=state, store=runtime.store)
        if not view or view["ref"] != payload["candidate_ref"] or state.lifecycle_id != payload["lifecycle_id"]:
            raise SelectionInvalidError()
        draft = state.metadata.get("ux_candidate_draft")
        if not isinstance(draft, dict):
            draft = {}
        has_draft = draft.get("candidate_ref") == view["ref"]
        if predecessor:
            from app.bot.agent_delivery import can_redisplay_candidate_draft, candidate_recovery_source, recoverable_candidate_plans

            recoverable = await recoverable_candidate_plans(runtime, state, view["ref"])
            if has_draft:
                if not can_redisplay_candidate_draft(state, draft, recoverable):
                    raise SelectionInvalidError()
                if draft.get("delivery_id") == predecessor:
                    phase = draft.get("phase")
                    if phase != "select":
                        selected = set(draft["positions"]) if phase in {"previewing", "preview_cancelled"} else set()
                        positions = sorted(selected - _handled_positions(view, draft["target"]))
                        draft.update(phase="select", plan_id="", result_html="", positions=positions)
                        draft.pop("preview_handle", None)
                        draft.pop("preview_request_id", None)
                    draft.pop("refresh_handle", None)
                    draft.update(delivery_id=payload["delivery_id"], message_id=None)
                    return view, await save_draft(runtime, owner=owner, session_id=session_id, view=view,
                                                  draft=draft, expected=draft["handle"])
            else:
                original = await asyncio.to_thread(
                    candidate_recovery_source, state, view, payload["delivery_route"], recoverable, delivery_id=predecessor,
                )
                if original != predecessor:
                    raise SelectionInvalidError()
        if has_draft:
            if draft.get("delivery_id") != payload["delivery_id"] or draft.get("message_id") not in (None, message_id):
                raise SelectionInvalidError()
            return view, draft
        return view, await start_draft(runtime, owner=owner, session_id=session_id, view=view,
                                      delivery_id=payload["delivery_id"])


def render(
    telebot: Any,
    view: dict,
    draft: dict,
    *,
    owner: str = "",
    session_id: str = "",
    message_thread_id: object = None,
) -> tuple[str, Any]:
    if draft.get("phase") in {"result", "preview_cancelled"}:
        return str(draft.get("result_html") or "本次处理已结束，请核对实际下载状态。"), None
    markup = telebot.types.InlineKeyboardMarkup(row_width=3)
    handle = draft["handle"]
    if owner and session_id and message_thread_id is not None:
        from app.modules.telegram_topic_routing import create_session_callback_route

        route = create_session_callback_route(owner, session_id, message_thread_id)
        callback_prefix = f"agk:s:{route}:{handle}"
    else:
        callback_prefix = f"agk:s:{handle}"

    def button(label: str, action: str):
        return telebot.types.InlineKeyboardButton(label, callback_data=f"{callback_prefix}:{action}")

    selected = set(draft["positions"])
    recommended = view.get("recommended_positions") or []
    lines = ["<b>资源推荐与批选</b>" if recommended else "<b>资源搜索与批选</b>"]
    if not recommended:
        lines.append("请选择需要的版本，再预览下载。")
    if draft.get("preview_target_unavailable"):
        lines.append("上次预检时目标尚未就绪，未提交下载。目标恢复后可在原卡重试。")
    coverage_notice = str(view.get("coverage_notice") or "").strip()
    if coverage_notice:
        lines.append(html.escape(coverage_notice))
    items = view["items"]
    page = draft.get("page", 0)
    if draft["expanded"]:
        pages = (len(items) + _PAGE_SIZE - 1) // _PAGE_SIZE
        if pages > 1:
            lines.append(f"第 {page + 1}/{pages} 页 · 共 {len(items)} 项")
        items = _page(items, page)
    else:
        items = [item for item in items if item["position"] in selected][:_PAGE_SIZE]
    for item in items:
        description = _short(item)
        extra = " · ".join(str(item[key])[:28] for key in ("size_text", "site_name") if item.get(key))
        lines.append(html.escape(description + (" · " + extra if extra else "")))
    if not items:
        lines.append("尚未选择资源；请展开版本列表。")
    if draft["expanded"]:
        for item in items:
            markup.add(button(f"{'✓' if item['position'] in selected else '□'} {_short(item)[:45]}", f"i{item['position']}"))
        navigation = []
        if page > 0:
            navigation.append(button("上一页", "b"))
        if (page + 1) * _PAGE_SIZE < len(view["items"]):
            navigation.append(button("下一页", "n"))
        if navigation:
            markup.add(*navigation)
    elif len(selected) > len(items):
        lines.append("展开版本列表可翻页核对其余已选项。")
    controls = [button("收起版本" if draft["expanded"] else "挑选版本", "e")]
    if recommended:
        controls.append(button("使用推荐组合", "r"))
    markup.add(*controls)
    targets = []
    for target in view.get("targets", []):
        label = f"{'✓ ' if target['value'] == draft['target'] else ''}{target['label']}{'' if target['available'] else '（未就绪）'}"
        targets.append(button(label, f"t{target['value']}"))
    if targets:
        markup.add(*targets)
    markup.add(button("取消", "x"), button(f"预览下载 {len(selected)} 项", "p"))
    labels = {target["value"]: target["label"] for target in view.get("targets", [])}
    lines += [f"\n已选 {len(selected)} 项 · 目标：{html.escape(str(labels.get(draft['target'], draft['target'])))}",
              "选择不会下载，预检后仍需确认一次。也可回复：把 1 和 3 下载到光鸭。"]
    return "\n".join(lines), markup


async def reply_candidate_ref(
    runtime: Any, *, owner: str, session_id: str, message: Any, delivery_route: Mapping[str, Any] | None = None,
) -> str:
    """同一回复组的正文和键盘绑定同一候选，空引用由内核按未绑定处理。"""
    replied = getattr(message, "reply_to_message", None)
    if replied is None or getattr(message, "external_reply", None) is not None:
        return ""
    chat_id = str(getattr(getattr(replied, "chat", None), "id", ""))
    message_id = getattr(replied, "message_id", None)
    if delivery_route and (chat_id != delivery_route["chat_id"]
            or (getattr(replied, "message_thread_id", None) or 1) != (delivery_route.get("message_thread_id") or 1)):
        return ""
    markup = getattr(replied, "reply_markup", None)
    ref = ""
    for row in getattr(markup, "inline_keyboard", None) or getattr(markup, "keyboard", None) or []:
        for button in row:
            value = button.get("callback_data") if isinstance(button, dict) else getattr(button, "callback_data", "")
            match = CALLBACK_RE.fullmatch(str(value or ""))
            if not match:
                continue
            try:
                bound = await runtime.store.resolve(match.group("handle"), owner=owner, session_id=session_id, expected_kind=_DRAFT_KIND)
            except ReferenceError as exc:
                raise SelectionInvalidError("回复的候选已过期，请重新搜索后选择。") from exc
            ref = bound["candidate_ref"]
            break
        if ref:
            break
    if not ref and delivery_route and type(message_id) is int and message_id > 0:
        from app.repositories.telegram_notifications import (
            get_delivered_agent_continuation_group,
        )

        rows = await asyncio.to_thread(get_delivered_agent_continuation_group, chat_id, message_id)
        for row in rows:
            payload = json.loads(row["event_json"]).get("_agent_continuation_delivery") or {}
            if ((payload.get("owner"), payload.get("session_id"), payload.get("delivery_route"))
                    == (owner, session_id, delivery_route) and payload.get("candidate_ref")):
                ref = payload["candidate_ref"]
                break
    if ref:
        state = await runtime.store.load(owner=owner, session_id=session_id)
        view = await current_candidate_view(state=state, store=runtime.store)
        if not view or view["ref"] != ref:
            raise SelectionInvalidError("回复的搜索批次已过期或被新搜索替代，请基于当前候选选择。")
    return ref


def _apply_selection_action(view: dict, draft: dict, action: str) -> None:
    selected = set(draft["positions"])
    page = draft.get("page", 0)
    if action.startswith("i"):
        position = int(action[1:])
        if not draft["expanded"] or position not in {item["position"] for item in _page(view["items"], page)}:
            raise SelectionInvalidError()
        selected.symmetric_difference_update({position})
    elif action.startswith("t"):
        target = action[1:]
        if not any(item["value"] == target and item["available"] for item in view["targets"]):
            raise SelectionInvalidError("该下载目标尚未配置或登录。")
        draft["target"] = target
        selected.difference_update(_handled_positions(view, target))
        draft.pop("preview_target_unavailable", None)
    elif action == "e":
        draft["expanded"] = not draft["expanded"]
    elif action in {"b", "n"}:
        page += 1 if action == "n" else -1
        if not draft["expanded"] or not 0 <= page * _PAGE_SIZE < len(view["items"]):
            raise SelectionInvalidError("该页已更新，请使用当前消息中的按钮。")
        draft["page"] = page
    elif action == "x":
        selected.clear()
        draft.update(phase="result", result_html="已取消本次资源选择，未提交下载。")
    elif action == "r":
        if not view["recommended_positions"]:
            raise SelectionInvalidError("当前没有推荐组合，请展开版本手动选择。")
        selected = set(view["recommended_positions"]) - _handled_positions(view, draft["target"])
    elif action == "p":
        if not selected:
            raise SelectionInvalidError("请至少选择一个资源。")
        if not any(item["value"] == draft["target"] and item["available"] for item in view["targets"]):
            raise SelectionInvalidError("当前目标尚未就绪，请先切换目标。")
        draft["phase"] = "previewing"
    draft["positions"] = sorted(selected)


async def _settle_edit(runtime: Any, *, owner: str, session_id: str, draft: dict, expected: str) -> None:
    state = await runtime.store.load(owner=owner, session_id=session_id)
    try:
        await _commit_draft(runtime.store, state, draft, expected=expected)
    except (SelectionInvalidError, StalePublicationError):
        pass  # 新回合/新卡已接管，保留最新状态。


def _edit_card(
    bot: Any, call: Any, telebot: Any, runtime: Any, *, owner: str, session_id: str, message_thread_id: object,
    view: dict, draft: dict, previous: dict | None,
) -> tuple[str, bool]:
    body, markup = render(telebot, view, draft, owner=owner, session_id=session_id, message_thread_id=message_thread_id)
    edit, _ = call_telegram_edit(
        lambda: bot.edit_message_text(body, call.message.chat.id, call.message.message_id,
                                      parse_mode="HTML", reply_markup=markup),
        message_id=call.message.message_id,
    )
    if edit.ok:
        settled = draft.copy()
        settled.pop("refresh_handle", None)
        asyncio.run(_settle_edit(runtime, owner=owner, session_id=session_id, draft=settled, expected=draft["handle"]))
        notice = "卡片已刷新" if previous is None else "已取消选择" if draft["phase"] == "result" else "选择已更新"
        return notice, False
    if edit.outcome_unknown:
        return "卡片更新暂无法核实。若仍是旧页，点击原按钮可刷新。", True
    if previous is not None:
        asyncio.run(_settle_edit(runtime, owner=owner, session_id=session_id, draft=previous, expected=draft["handle"]))
    return "卡片未更新，请稍后使用原消息重试。", True


def handle_callback(
    bot: Any,
    call: Any,
    telebot: Any,
    *,
    owner: str,
    session_id: str,
    message_thread_id: object = None,
) -> None:
    from app.agent.kernel.bootstrap import get_agent_kernel_runtime
    from app.agent.transports import QueryEnvelope
    from app.bot.agent_adapter import (
        AGENT_CANCELLATION,
        _ExistingMessageProgress,
        _delivery_route,
        _render_turn,
        _thread_kwargs,
    )
    from app.bot.agent_delivery import publish_foreground_turn

    match = CALLBACK_RE.fullmatch(str(call.data or ""))
    if not match:
        bot.answer_callback_query(call.id, "按钮无效，请重新搜索。", show_alert=True)
        return
    try:
        runtime = get_agent_kernel_runtime()
        handle = match.group("handle")
        action = match.group("action")
        request_id = f"tgsel_{call.id}"[:150]
        scope = {"owner": owner, "session_id": session_id}
        with delivery_lifecycle_guard(owner, session_id):
            view, draft = asyncio.run(load_draft(runtime, **scope, handle=handle,
                                                message_id=call.message.message_id, allow_refresh=True))
            if handle == draft.get("preview_handle") and draft["phase"] in {"previewing", "approval"}:
                if draft["phase"] == "previewing":
                    raise SelectionInvalidError("预检尚未返回。用 /agent_plan 查看冻结计划，或用 /agent_plan candidates 重显原选择。")
                plan = asyncio.run(runtime.session.pipeline.get_pending_plan(**scope))
                if plan is not None and plan.plan_id == draft["plan_id"]:
                    raise SelectionInvalidError("这批资源的确认计划已冻结。请用 /agent_plan 查看或重发原确认卡。")
                raise SelectionInvalidError("这张确认计划已处理或过期，请用 /agent_plan 核对当前计划。")
            edit_scope = {**scope, "message_thread_id": message_thread_id, "view": view}
            if draft["handle"] != handle:
                notice, alert = _edit_card(bot, call, telebot, runtime, **edit_scope, draft=draft, previous=None)
                bot.answer_callback_query(call.id, notice, show_alert=alert)
                return
            if draft["phase"] != "select":
                raise SelectionInvalidError("正在处理预检或确认，请使用当前按钮。")
            previous = draft.copy()
            draft["message_id"] = call.message.message_id
            _apply_selection_action(view, draft, action)
            if action != "p":
                # 入库后、收到送达结果前，旧键盘只能请求重绘。
                draft["refresh_handle"] = handle
            else:
                draft.pop("refresh_handle", None)
                draft["preview_handle"] = handle
                draft["preview_request_id"] = request_id
            draft = asyncio.run(save_draft(runtime, **scope, view=view, draft=draft, expected=handle))
            if action != "p":
                notice, alert = _edit_card(bot, call, telebot, runtime, **edit_scope, draft=draft, previous=previous)
                bot.answer_callback_query(call.id, notice, show_alert=alert)
                return
    except (SelectionInvalidError, StalePublicationError, ReferenceError) as exc:
        text = str(exc) if isinstance(exc, SelectionInvalidError) else "候选已失效，请重新搜索后选择。"
        bot.answer_callback_query(call.id, text, show_alert=True)
        return
    except SessionBusyError:
        bot.answer_callback_query(call.id, "卡片正在更新，请稍后重试。", show_alert=True)
        return
    except Exception:
        bot.answer_callback_query(call.id, "当前候选暂时无法核对，请稍后重试。", show_alert=True)
        return
    bot.answer_callback_query(call.id, "正在预检，尚未下载")
    try:
        result = asyncio.run(runtime.telegram.query(QueryEnvelope(
            owner=owner, session_id=session_id,
            message=f"预览候选 {','.join(str(pos) for pos in draft['positions'])}，目标 {draft['target']}。",
            selection={"ref": view["selection_ref"], "positions": draft["positions"], "target": draft["target"]},
            metadata={"candidate_draft_handle": draft["handle"]}, request_id=request_id, channel="telegram",
            delivery_route=_delivery_route(call, owner=owner),
        ), cancellation=AGENT_CANCELLATION.get()))
        if result.status == "failed" and not result.lifecycle_id and result.event_count == 1 and result.error_message:
            asyncio.run(_settle_edit(runtime, **scope, draft=previous, expected=draft["handle"]))
            bot.reply_to(call.message, result.error_message, **_thread_kwargs(call.message))
            return
        if result.status == "failed" and result.error_code == "not_configured":
            with delivery_lifecycle_guard(owner, session_id):
                # 保留选择，换发按钮。迟到的旧预览点击最多刷新键盘，不会再次预检。
                retry = asyncio.run(save_draft(runtime, **scope, view=view, expected=draft["handle"], draft={
                    **previous, "refresh_handle": handle, "preview_target_unavailable": True,
                }))
                _, edit_unconfirmed = _edit_card(bot, call, telebot, runtime, **edit_scope, draft=retry, previous=None)
            if edit_unconfirmed:
                bot.reply_to(call.message, "下载目标尚未就绪，选项已保留。若仍是旧按钮，请点击原按钮刷新。",
                             **_thread_kwargs(call.message))
            return
        draft.pop("preview_request_id", None)
        if result.approval:
            draft.update(phase="approval", plan_id=result.approval.plan_id)
        else:
            draft.update(phase="preview_cancelled" if result.status == "cancelled" else "result",
                         result_html=_render_turn(result))
        asyncio.run(save_draft(runtime, **scope, view=view, draft=draft, expected=draft["handle"]))
        progress = _ExistingMessageProgress(bot, call.message)
        published = publish_foreground_turn(runtime, result, owner=owner, session_id=session_id,
            delivery_route=_delivery_route(call, owner=owner), progress=progress)
        if not published.accepted:
            bot.reply_to(call.message, "预检已结束，但交付登记失败。请用 /agent_plan 查看原计划；尚未确认下载。",
                         **_thread_kwargs(call.message))
        elif result.approval and not published.delivered:
            status = "卡片将自动重试" if published.queued else "卡片尚未送达" if published.status == "failed" else "卡片送达结果未知"
            with suppress(Exception):  # 计划已落库，提示失败不改变预检结果。
                bot.reply_to(call.message, f"确认计划已冻结，{status}。请用 /agent_plan 查看或重发原确认卡。",
                             **_thread_kwargs(call.message))
    except Exception:  # noqa: BLE001 - 预检或投递中断，不把未知状态伪造成执行成功
        bot.reply_to(call.message, "预检响应中断，尚未确认下载。用 /agent_plan 查看冻结计划，或用 /agent_plan candidates 重显原选择。",
                     **_thread_kwargs(call.message))


async def settle_draft(runtime: Any, *, owner: str, session_id: str, plan_id: str, result_html: str, next_plan_id: str = "") -> None:
    state = await runtime.store.load(owner=owner, session_id=session_id)
    draft = state.metadata.get("ux_candidate_draft")
    view = await current_candidate_view(state=state, store=runtime.store)
    if not view or not isinstance(draft, dict) or draft.get("plan_id") != plan_id or draft.get("candidate_ref") != view["ref"]:
        return None
    await save_draft(runtime, owner=owner, session_id=session_id, view=view, expected=draft["handle"], draft={
        **draft, "phase": "approval" if next_plan_id else "result", "plan_id": next_plan_id,
        "result_html": "" if next_plan_id else result_html,
        "positions": draft["positions"] if next_plan_id else [],
    })
