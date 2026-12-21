"""新 Agent Kernel 的薄 Web API；不包含领域意图或业务状态机。"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import logging
import re
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Annotated, Any
from urllib.parse import unquote

from anyio import from_thread
from fastapi import APIRouter, Body, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app import config, sdk
from app.agent.domains.resources.selection import (
    current_candidate_view,
    normalize_selection,
)
from app.agent.errors import AgentToolError, ToolPipelineError
from app.agent.feature_gate import is_agent_enabled
from app.agent.kernel.bootstrap import get_agent_kernel_runtime
from app.agent.kernel.capabilities import KernelToolSpec, ToolEffect
from app.agent.kernel.continuation import ACTIVE as READ_WAIT_ACTIVE
from app.agent.kernel.state_types import SelectionInvalidError, SessionBusyError
from app.agent.kernel.task_recovery import REQUEST_ID_MAX_LENGTH, TASK_ID_MAX_LENGTH
from app.agent.kernel.task_state import task_projection
from app.agent.kernel.turn_display import active_turn_view, last_turn_view, pending_approval_view
from app.agent.kernel.ux_display import next_actions_view, session_display_patch
from app.agent.owner_routes import (
    SESSION_ID_RE, current_web_main_session_id, telegram_channel_owners, web_kernel_owner, web_main_session_id,
)
from app.agent.public_view import public_active_turn_events, public_activities, public_conversation_messages
from app.agent.rate_limit import agent_rate_limiter
from app.agent.transports import (
    EffectEnvelope,
    ExplainEnvelope,
    QueryEnvelope,
    TransportInputError,
)
from app.modules.web_secret import get_web_secret
from app.modules.workspace import next_actions as read_next_actions
from app.modules.workspace import resolve_action_handoff
from app.web import api_error, api_response, require_api_login

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agent", tags=["agent"])
_REQUEST_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,160}$")


class AgentRateLimitError(TransportInputError):
    pass


def _require_enabled() -> None:
    if not is_agent_enabled():
        raise TransportInputError("Media Agent 当前未启用")


def _session_id(value: Any) -> str:
    normalized = str(value or "").strip()
    if not SESSION_ID_RE.fullmatch(normalized):
        raise TransportInputError("session_id 无效")
    return normalized


_MAX_REPLY_TEXT = 2000


def _reply_context(value: Any) -> dict[str, str]:
    """保留不可信正文和独立的候选批次引用，批次由内核核验。"""
    if value is None:
        return {}
    if not isinstance(value, dict) or not set(value).issubset({"text", "candidate_ref"}):
        raise TransportInputError("reply_to 无效")
    text = value.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > _MAX_REPLY_TEXT:
        raise TransportInputError("reply_to 无效")
    context = {"text": text.strip(), "origin": "web"}
    if "candidate_ref" in value:
        ref = value["candidate_ref"]
        if not isinstance(ref, str) or not re.fullmatch(r"ref_[A-Za-z0-9_-]{24}", ref):
            raise TransportInputError("reply_to.candidate_ref 无效")
        context["candidate_ref"] = ref
    return context


def _request_id(value: Any) -> str:
    normalized = str(value or "").strip()
    if normalized and not _REQUEST_RE.fullmatch(normalized):
        raise TransportInputError("request_id 无效")
    return normalized


def _draft_scope(owner: str) -> str:
    # 使用本请求已捕获的登录主体，异步读取期间切换账号不改变草稿归属。
    secret = (get_web_secret() or "")
    if not secret:
        raise RuntimeError("draft scope secret unavailable")
    return hmac.new(
        secret.encode(), b"mediaflux-agent-draft:v1\0" + owner.encode(), hashlib.sha256,
    ).hexdigest()


def _owner() -> str:
    """Web 会话只属于登录主体；鉴权由入口 require_api_login 完成。"""
    username, _password = config.web_credentials()
    return web_kernel_owner(username)


def _check_rate_limit(
    scope: str,
    *,
    limit: int,
    cost: int = 1,
) -> None:
    owner_digest = hashlib.sha256(
        b"mediaflux-agent-kernel-http-rate:v1\0" + _owner().encode()
    ).hexdigest()[:32]
    if not agent_rate_limiter.allow(
        f"webk:{owner_digest}:{scope}",
        limit=limit,
        window_seconds=60,
        cost=cost,
    ):
        raise AgentRateLimitError("Agent 请求过于频繁，请稍后重试")


def _error(exc: Exception):
    if isinstance(exc, AgentRateLimitError):
        return api_error(str(exc), 429)
    if isinstance(exc, AgentToolError):
        return api_error(exc.safe_message, 409 if exc.code == "precondition_failed" else 400)
    if isinstance(exc, ToolPipelineError):
        return api_response({"error": str(exc), "code": exc.code,
                             "old_plan_invalidated": exc.plan_invalidated}, 409)
    if isinstance(exc, (TransportInputError, SelectionInvalidError)):
        return api_error(str(exc), 400)
    if isinstance(exc, SessionBusyError):
        return api_response(
            {
                "error": "已确认写操作正在执行，当前会话暂不能重置或删除",
                "code": "effect_in_progress",
            },
            409,
        )
    logger.warning("Agent Kernel API 失败 type=%s", type(exc).__name__)
    return api_error("Media Agent 暂时不可用", 500)


def _tool_capability(tool: KernelToolSpec) -> dict[str, str]:
    return {
        "name": tool.name, "domain": tool.domain,
        "description": tool.description, "effect": tool.effect.value,
    }


def _capability_snapshot(owner: str) -> dict[str, Any]:
    session = get_agent_kernel_runtime().session
    tools = [_tool_capability(tool) for tool in session.catalog.visible({})]
    model_tools = [
        {**_tool_capability(tool), "model_name": tool.model_name}
        for tool in session.visible_model_tools({"owner": owner, "channel": "web"})
    ]
    sdk_methods = [
        {key: method[key] for key in ("name", "signature", "effect")}
        for method in sdk.describe_methods()
    ]
    return {
        "tools": tools,
        "count": len(tools),
        "host_catalog": {"registered_count": len(session.catalog), "visible_count": len(tools)},
        "model_tools": model_tools,
        "model_tool_count": len(model_tools),
        "sdk_methods": sdk_methods,
        "sdk_method_count": len(sdk_methods),
    }


@router.get("/capabilities")
async def capabilities(request: Request):
    require_api_login(request)
    try:
        _require_enabled()
        return api_response(await run_in_threadpool(_capability_snapshot, _owner()))
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.get("/next-actions")
async def next_actions(request: Request):
    require_api_login(request)
    try:
        _require_enabled()
        _check_rate_limit("next-actions", limit=30)
        try:
            result = await asyncio.to_thread(read_next_actions)
            payload = next_actions_view(result)
        except Exception as exc:  # noqa: BLE001 - 本地快照不可用时不影响首页
            logger.warning("Agent 下一步快照不可用 type=%s", type(exc).__name__)
            payload = {"actions": [], "snapshot_status": "unavailable"}
        response = api_response(payload)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.get("/metrics")
async def metrics(request: Request):
    require_api_login(request)
    try:
        return api_response((await run_in_threadpool(get_agent_kernel_runtime)).metrics.snapshot())
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/query")
async def query(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if not isinstance(data, dict) or not set(data).issubset(
        {
            "message",
            "session_id",
            "stream",
            "request_id",
            "selection",
            "action_key",
            "reply_to",
            "download_request_ids",
        }
    ):
        return api_error("请求字段无效", 400)
    try:
        _require_enabled()
        _check_rate_limit("query", limit=20)
        owner = _owner()
        session_id = _session_id(data.get("session_id"))
        request_id = _request_id(data.get("request_id"))
        message = data.get("message")
        initial_read_tool = ""
        initial_read_arguments = {}
        if "action_key" in data:
            if {"message", "selection"}.intersection(data):
                raise TransportInputError("工作区行动不能与 message 或 selection 混用")
            handoff = await asyncio.to_thread(resolve_action_handoff, {"action_key": data["action_key"]})
            message, initial_read_tool = handoff["label"], handoff["target_tool"]
            initial_read_arguments = handoff["arguments"]
        elif not isinstance(message, str):
            raise TransportInputError("message 必须是字符串")
        reply_context = _reply_context(data.get("reply_to"))
        if reply_context and "action_key" in data:
            raise TransportInputError("工作区行动不能引用回复")
        receipt_ids = data.get("download_request_ids", [])
        if (not isinstance(receipt_ids, list) or len(receipt_ids) > 8
                or any(type(number) is not int or not 0 < number < 2**53 for number in receipt_ids)):
            raise TransportInputError("下载回执编号无效")
        use_receipts = receipt_ids and not reply_context and not {"action_key", "selection"}.intersection(data)
        metadata: dict[str, str | list[int]] = {}
        if use_receipts:
            metadata["download_request_ids"] = list(dict.fromkeys(receipt_ids))
        if "candidate_ref" in reply_context:
            metadata["candidate_context"] = reply_context["candidate_ref"]
        envelope = QueryEnvelope(
            owner=owner,
            session_id=session_id,
            message=message,
            request_id=request_id,
            channel="web",
            reply_context=reply_context,
            metadata=metadata,
            selection=normalize_selection(data["selection"]) if "selection" in data else None,
            initial_read_tool=initial_read_tool,
            initial_read_arguments=initial_read_arguments,
        )
        envelope.to_agent_input()
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        if initial_read_tool and (not runtime.session.catalog.has(initial_read_tool)
                or runtime.session.catalog.get(initial_read_tool).effect is not ToolEffect.READ):
            raise AgentToolError("该工作区只读行动当前不可用", code="precondition_failed")
        transport = runtime.web
        if data.get("stream", True) is not False:
            return StreamingResponse(
                transport.query(envelope),
                media_type="application/x-ndjson",
                headers={
                    "Cache-Control": "no-store",
                    "X-Accel-Buffering": "no",
                },
            )
        return api_response((await transport.query_view(envelope)).to_dict())
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.get("/sessions/{session_id}/task-recovery")
async def task_recovery(request: Request, session_id: str):
    """当前登录主体的持久任务恢复事实；不加载模型，也不映射 Telegram owner。"""
    require_api_login(request)
    try:
        _require_enabled()
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        normalized = _session_id(session_id)
        view = await runtime.session.task_recovery(owner=_owner(), session_id=normalized)
        response = api_response({"session_id": normalized, "task_recovery": view})
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/tasks/resume")
async def resume_task(request: Request, data: Annotated[Any, Body()] = None):
    """只有认证用户的明确动作可追加有界预算；模型 SDK 没有本授权入口。"""
    require_api_login(request)
    fields = {"session_id", "task_id", "epoch", "revision", "request_id", "grant", "stream"}
    if not isinstance(data, dict) or set(data) - fields or fields - {"stream"} - set(data):
        return api_error("请求字段无效", 400)
    try:
        _require_enabled()
        _check_rate_limit("task-resume", limit=8)
        task_id = data["task_id"]
        request_id = _request_id(data["request_id"])
        if (not isinstance(task_id, str) or len(task_id) > TASK_ID_MAX_LENGTH or not _REQUEST_RE.fullmatch(task_id)
                or not 1 <= len(request_id) <= REQUEST_ID_MAX_LENGTH
                or any(type(data[key]) is not int or data[key] <= 0 for key in ("epoch", "revision"))
                or type(data["grant"]) is not bool or ("stream" in data and type(data["stream"]) is not bool)):
            raise TransportInputError("任务身份、版本、授权或请求编号无效")
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        events = runtime.session.resume_task(
            owner=_owner(), session_id=_session_id(data["session_id"]), task_id=task_id,
            epoch=data["epoch"], revision=data["revision"], grant=data["grant"], request_id=request_id,
            channel="web", delivery_route={},
        )
        from app.agent.kernel.adapters import consume_events, iter_ndjson

        if data.get("stream", True):
            return StreamingResponse(iter_ndjson(events), media_type="application/x-ndjson",
                                     headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        view = await consume_events(events)
        return api_response(view.to_dict(), 409 if view.status == "failed" else 200)
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/query/cancel")
async def cancel_query(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if not isinstance(data, dict) or not set(data).issubset(
        {"session_id", "request_id"}
    ):
        return api_error("请求字段无效", 400)
    try:
        request_id = _request_id(data.get("request_id"))
        if not request_id:
            raise TransportInputError("停止任务必须提供 request_id，不能通配取消当前会话")
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        cancelled = await runtime.web.cancel(
            owner=_owner(),
            session_id=_session_id(data.get("session_id")),
            request_id=request_id,
        )
        return api_response(
            {
                "cancelled": cancelled,
                "request_id": request_id,
            }
        )
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/session/stop")
async def stop_session(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if not isinstance(data, dict) or set(data) != {"session_id"}:
        return api_error("请求字段无效", 400)
    try:
        from app.agent.task_stop import stop_agent_session

        owner = _owner()
        session_id = _session_id(data.get("session_id"))
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        return api_response(await stop_agent_session(runtime, owner, session_id))
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/actions/explain")
async def explain_action(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if not isinstance(data, dict) or not set(data).issubset({"session_id", "plan_id", "message", "request_id", "stream"}):
        return api_error("请求字段无效", 400)
    try:
        _require_enabled()
        _check_rate_limit("explain", limit=12)
        if not isinstance(data.get("message"), str) or ("stream" in data and type(data["stream"]) is not bool):
            raise TransportInputError("message 无效")
        envelope = ExplainEnvelope(owner=_owner(), session_id=_session_id(data.get("session_id")),
            plan_id=str(data.get("plan_id") or ""), message=data["message"],
            request_id=_request_id(data.get("request_id")), channel="web").normalized()
        transport = (await run_in_threadpool(get_agent_kernel_runtime)).web
        if data.get("stream") is True:
            return StreamingResponse(transport.explain(envelope), media_type="application/x-ndjson",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        view = await transport.explain_view(envelope)
        return api_response(view.to_dict(), 200 if view.status == "success" else 409)
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/actions/confirm")
async def confirm_action(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if not isinstance(data, dict) or not set(data).issubset(
        {
            "plan_id",
            "session_id",
            "request_id",
            "stream",
        }
    ):
        return api_error("请求字段无效", 400)
    try:
        _require_enabled()
        _check_rate_limit("confirm", limit=12)
        envelope = EffectEnvelope(
            owner=_owner(),
            session_id=_session_id(data.get("session_id")),
            plan_id=str(data.get("plan_id") or ""),
            request_id=_request_id(data.get("request_id")),
            channel="web",
        )
        transport = (await run_in_threadpool(get_agent_kernel_runtime)).web
        if data.get("stream") is True:
            return StreamingResponse(
                transport.confirm(envelope),
                media_type="application/x-ndjson",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )
        view = await transport.confirm_view(envelope)
        status_code = 200 if view.terminal and view.status not in {"failed", "cancelled"} else 409
        return api_response(view.to_dict(), status_code)
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/actions/confirm/edit")
async def edit_confirmation_action(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if (not isinstance(data, dict) or not set(data).issubset({"session_id", "plan_id", "arguments", "request_id"})
            or not isinstance(data.get("arguments"), dict)):
        return api_error("请求字段无效", 400)
    try:
        _require_enabled()
        _check_rate_limit("confirmation_edit", limit=12)
        envelope = EffectEnvelope(owner=_owner(), session_id=_session_id(data.get("session_id")),
                                  plan_id=str(data.get("plan_id") or ""), request_id=_request_id(data.get("request_id")), channel="web").normalized()
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        result = await runtime.session.edit_confirmation(
            owner=envelope.owner, session_id=envelope.session_id, plan_id=envelope.plan_id,
            arguments=data["arguments"], request_id=envelope.request_id, channel="web")
        return api_response({"plan": result.effect_plan.public_approval_dict() if result.effect_plan else None,
                             "result": dict(result.outcome.public_content), "old_plan_invalidated": True})
    except Exception as exc:
        return _error(exc)


@router.post("/actions/confirm/discard")
async def discard_action(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if not isinstance(data, dict) or not set(data).issubset(
        {
            "plan_id",
            "session_id",
            "request_id",
        }
    ):
        return api_error("请求字段无效", 400)
    try:
        _check_rate_limit("discard", limit=20)
        envelope = EffectEnvelope(
            owner=_owner(),
            session_id=_session_id(data.get("session_id")),
            plan_id=str(data.get("plan_id") or ""),
            request_id=_request_id(data.get("request_id")),
            channel="web",
        )
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        discarded = await runtime.web.cancel_effect(envelope)
        return api_response({"discarded": discarded})
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/actions/trust")
async def scoped_trust_action(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if (not isinstance(data, dict) or not set(data).issubset(
            {"session_id", "request_id", "operation", "plan_id", "tool_name", "scope", "ttl_seconds", "max_actions"})
            or data.get("operation") not in {"grant", "revoke"}):
        return api_error("请求字段无效", 400)
    try:
        _require_enabled()
        _check_rate_limit("scoped_trust", limit=12)
        selected = {key: data[key] for key in ("plan_id", "tool_name", "scope", "ttl_seconds", "max_actions") if key in data}
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        result = await runtime.session.set_scoped_trust(
            owner=_owner(), session_id=_session_id(data.get("session_id")),
            request_id=_request_id(data.get("request_id")), operation=data["operation"], **selected)
        return api_response(result)
    except Exception as exc:
        return _error(exc)


@router.post("/session/reset")
async def reset_session(request: Request, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    if not isinstance(data, dict) or set(data) != {"session_id"}:
        return api_error("请求字段无效", 400)
    try:
        owner = _owner()
        session_id = _session_id(data.get("session_id"))
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        state = await runtime.lifecycle.reset(owner=owner, session_id=session_id)
        return api_response({"session_id": session_id, "generation": state.generation})
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.get("/sessions")
async def list_sessions(request: Request):
    require_api_login(request)
    try:
        owner = _owner()
        draft_scope = _draft_scope(owner)
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        sessions = await runtime.store.list_sessions(owner=owner)
        main_session_id = await _main_session_id(runtime, owner)
        response = api_response({
            "sessions": sessions, "draft_scope": draft_scope,
            "scope": "recent_sessions", "main_session_id": main_session_id,
        })
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.patch("/sessions/{session_id}")
async def patch_session(request: Request, session_id: str, data: Annotated[Any, Body()] = None):
    require_api_login(request)
    # 写入口沿用主应用 SecurityMiddleware 的登录与 X-CSRF-Token 校验。
    try:
        _require_enabled()
        _check_rate_limit("session-display", limit=30)
        normalized = _session_id(session_id)
        try:
            patch = session_display_patch(data)
        except ValueError as exc:
            raise TransportInputError(str(exc)) from exc
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        summary = await runtime.store.patch_session_display(
            owner=_owner(), session_id=normalized, patch=patch,
        )
        if summary is None:
            return api_error("会话不存在", 404)
        return api_response({"session": summary})
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


async def _main_session_id(runtime, owner: str) -> str:
    current = await run_in_threadpool(current_web_main_session_id, owner)
    if current:
        return current
    newest = await runtime.store.list_sessions(owner=owner, limit=1, pinned_first=False)
    return await run_in_threadpool(web_main_session_id, owner, newest)


def _channel_key(owner: str, session_id: str) -> str:
    """渠道会话的不透明键：不向页面暴露 Telegram chat/user 标识。"""
    return hmac.new(get_web_secret().encode(), f"channel:v1\0{owner}\0{session_id}".encode(), hashlib.sha256).hexdigest()[:32]


async def _session_summaries(runtime, owner: str) -> AsyncIterator[dict[str, Any]]:
    after = None
    while True:
        page = await runtime.store.list_sessions(owner=owner, limit=50, after=after, pinned_first=False)
        for summary in page:
            yield summary
        if len(page) < 50:
            return
        after = page[-1]


async def _telegram_channels(runtime) -> AsyncIterator[tuple[str, str, dict[str, Any]]]:
    for owner in await run_in_threadpool(telegram_channel_owners):
        async for summary in _session_summaries(runtime, owner):
            yield owner, str(summary["session_id"]), summary


@router.get("/channels")
async def list_channels(request: Request):
    """只读渠道：列出 Telegram 白名单身份下的会话，供 Web 查看。"""
    require_api_login(request)
    try:
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        channels = [{
            "key": _channel_key(owner, session_id), "channel": "telegram",
            "title": str(summary.get("title") or "Telegram"),
            "updated_at": summary.get("updated_at"), "message_count": summary.get("message_count", 0),
        } async for owner, session_id, summary in _telegram_channels(runtime)]
        channels.sort(key=lambda item: float(item["updated_at"] or 0), reverse=True)
        response = api_response({"channels": channels})
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.get("/channels/{key}")
async def get_channel(request: Request, key: str):
    require_api_login(request)
    try:
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        async for owner, session_id, summary in _telegram_channels(runtime):
            if hmac.compare_digest(_channel_key(owner, session_id), key):
                state = await runtime.store.load(owner=owner, session_id=session_id)
                response = api_response({
                    "key": key, "channel": "telegram", "read_only": True,
                    "title": str(summary.get("title") or "Telegram"),
                    "messages": public_conversation_messages(state.conversation),
                })
                response.headers["Cache-Control"] = "private, no-store"
                return response
        return api_error("渠道会话不存在", 404)
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.delete("/channels/{key}")
async def delete_channel(request: Request, key: str):
    """删除一条 Telegram 渠道会话的历史；Telegram 下次发消息时会从新会话开始。"""
    require_api_login(request)
    try:
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        async for owner, session_id, _summary in _telegram_channels(runtime):
            if hmac.compare_digest(_channel_key(owner, session_id), key):
                deleted = await runtime.lifecycle.delete(owner=owner, session_id=session_id)
                return api_response({"deleted": deleted, "key": key})
        return api_error("渠道会话不存在", 404)
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


_SEARCH_LIMIT = 50


def _collapse_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _search_snippet(content: str, start: int, length: int) -> dict[str, str]:
    # casefold 可把 ß 展开成 ss，命中偏移必须映射回原文。
    offsets = [index for index, char in enumerate(content) for _ in char.casefold()]
    start, end = offsets[start], offsets[start + length - 1] + 1
    left, right = max(0, start - 24), min(len(content), end + 48)
    clean = _collapse_spaces
    return {
        "before": ("…" if left else "") + clean(content[left:start]),
        "match": content[start:end],
        "after": clean(content[end:right]) + ("…" if right < len(content) else ""),
    }


@router.get("/search")
async def search_messages(request: Request, q: str = ""):
    """在主要聊天、旁聊和 Telegram 渠道的公开消息里全文搜索；只读，不加载模型。"""
    require_api_login(request)
    query = q.strip()
    if not 1 <= len(query) <= 80:
        return api_error("搜索词需为 1–80 个字符", 400)
    try:
        owner = _owner()
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        main_session_id = await run_in_threadpool(current_web_main_session_id, owner)
        needle = query.casefold()
        results: list[dict[str, Any]] = []
        owners = [owner, *(await run_in_threadpool(telegram_channel_owners))]
        for scope_owner in owners:
            async for summary in _session_summaries(runtime, scope_owner):
                if len(results) > _SEARCH_LIMIT and float(summary["updated_at"]) < float(results[-1]["updated_at"]):
                    break
                session_id = str(summary["session_id"])
                if scope_owner == owner:
                    # 搜索只读；未分配主会话时按与首次分配相同的最近会话展示。
                    main_session_id = main_session_id or session_id
                    target = {"kind": "main" if session_id == main_session_id else "side", "session_id": session_id}
                else:
                    target = {"kind": "channel", "key": _channel_key(scope_owner, session_id)}
                state = await runtime.store.load(owner=scope_owner, session_id=session_id)
                hits = 0
                for message in reversed(public_conversation_messages(state.conversation)):
                    content = str(message.get("content") or "")
                    start = content.casefold().find(needle)
                    if start < 0:
                        continue
                    results.append({**target, "title": str(summary.get("title") or "新对话"),
                                    "role": message.get("role"), "updated_at": summary.get("updated_at"),
                                    **_search_snippet(content, start, len(needle))})
                    hits += 1
                    if hits > _SEARCH_LIMIT:
                        break
                # 只保留结果上限加一条，用于准确标记截断；会话状态逐条读取。
                results.sort(key=lambda item: float(item["updated_at"] or 0), reverse=True)
                del results[_SEARCH_LIMIT + 1:]
        response = api_response({"query": query, "results": results[:_SEARCH_LIMIT], "truncated": len(results) > _SEARCH_LIMIT})
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.post("/sessions/{session_id}/torrent")
async def upload_session_torrent(request: Request, session_id: str):
    require_api_login(request)
    try:
        from app.modules.agent_files import store_chunks

        _require_enabled()
        owner, normalized = _owner(), _session_id(session_id)
        if request.headers.get("content-type", "").partition(";")[0] != "application/octet-stream":
            return api_error("种子上传格式无效", 415)
        try:
            filename = unquote(request.headers.get("X-File-Name", ""), errors="strict")
        except UnicodeDecodeError:
            return api_error("种子文件名无效")
        if not filename:
            return api_error("请选择 .torrent 种子")
        source = request.stream()

        async def next_chunk() -> bytes | None:
            return await anext(source, None)

        def chunks() -> Iterator[bytes]:
            while (chunk := from_thread.run(next_chunk)) is not None:
                if chunk:
                    yield chunk

        try:
            stored = await run_in_threadpool(store_chunks, owner, normalized, filename, chunks())
        except ValueError as exc:
            return api_error(str(exc))
        response = api_response({"file": stored}, 201)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ClientDisconnect:
        return api_error("附件上传中断，请重新选择文件")
    except FileNotFoundError:
        return api_error("上传期间会话文件已清除，请重新选择文件", 409)
    except OSError as exc:
        if exc.errno in {errno.ENOSPC, errno.EDQUOT}:
            return api_error("服务器磁盘空间不足，清理空间后可重新上传", 507)
        return _error(exc)
    except Exception as exc:
        return _error(exc)


@router.get("/sessions/{session_id}")
async def get_session(request: Request, session_id: str):
    require_api_login(request)
    try:
        normalized = _session_id(session_id)
        observed_request = _request_id(request.headers.get("X-Agent-Request-Id"))
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        owner = _owner()
        draft_scope = _draft_scope(owner)
        # 终态事件在会话结果提交之后发布：先读事件再读状态，避免
        # 空→活动→空的快速轮次返回“新完成事件 + 旧对话”。
        scope = {"owner": owner, "session_id": normalized}

        async def read_snapshot(activity):
            events = await runtime.store.list_events(
                **scope, limit=64, request_id=observed_request,
            )
            journal = await runtime.store.list_events(
                **scope, request_id=activity["request_id"], turn_id=activity["turn_id"],
            ) if activity else []
            return events, journal, await runtime.store.load(**scope)

        activity = await runtime.web.activity(**scope)
        events, journal, state = await read_snapshot(activity)
        current = await runtime.web.activity(**scope)
        if activity != current:
            events, journal, state = await read_snapshot(current)
        active_turn = active_turn_view(current, journal)
        if active_turn:
            active_turn["events"] = public_active_turn_events(journal, active_turn)
        candidate_view = await current_candidate_view(
            state=state, store=runtime.store,
        )
        messages = public_conversation_messages(state.conversation, candidate_view=candidate_view)
        effect_waits = getattr(state, "metadata", {}).get("effect_waits", {})
        wait_records = effect_waits.values() if isinstance(effect_waits, Mapping) else ()
        from app.agent.kernel.completion_receipts import EFFECT_PENDING
        pending_effect_count = sum(
            (not wait.get("delivered") and not wait.get("receipt_message"))
            or (wait.get("continuation") or {}).get("state") in EFFECT_PENDING
            for wait in wait_records
        )
        # 沿用公开计数字段；READ 等待与已确认后台操作共用结果观察器。
        pending_effect_count += (getattr(state, "metadata", {}).get("read_wait") or {}).get("state") in READ_WAIT_ACTIVE
        pending_approval = None
        if not (active_turn and active_turn["protected"]) and (
            plan := await runtime.session.pipeline.get_pending_plan_from_state(state)
        ) is not None:
            pending_approval = await pending_approval_view(runtime.store, plan)
            preview = next((row for row in reversed(state.conversation)
                            if row.get("role") == "tool" and row.get("effect_plan_id") == plan.plan_id), {})
            activities = public_activities(preview.get("activities"))
            for activity in activities:
                if activity.get("method") == plan.tool_name and activity.get("status") == "running":
                    activity["status"] = "approval_required"
            if activities:
                pending_approval["activities"] = activities
        last_turn = last_turn_view(events, active_turn)
        terminal_payload = events[-1].get("payload", {}) if last_turn else {}
        if not active_turn and last_turn and last_turn["status"] == "waiting":
            # 等待提示属于公开响应，不写入原任务的模型历史；恢复沿用同一文本投影。
            answer = public_conversation_messages([{"role": "assistant", "content": terminal_payload.get("answer", "")}])
            if answer and (not messages or messages[-1] != answer[-1]):
                messages.extend(answer)
        response = api_response(
            {
                "session_id": normalized,
                "draft_scope": draft_scope,
                "generation": state.generation,
                "task": task_projection(getattr(state, "metadata", {}).get("task")),
                "turn_status": active_turn["status"] if active_turn else terminal_payload.get("turn_status", terminal_payload.get("status", (last_turn or {}).get("status"))),
                "messages": messages,
                "pending_approval": pending_approval,
                "scoped_trust": runtime.session.pipeline.scoped_trust.view(state),
                "candidate_view": candidate_view,
                "active_turn": active_turn,
                "pending_effect_count": pending_effect_count,
                "last_turn": last_turn,
            }
        )
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)


@router.delete("/sessions/{session_id}")
async def delete_session(request: Request, session_id: str):
    require_api_login(request)
    try:
        owner = _owner()
        normalized = _session_id(session_id)
        runtime = await run_in_threadpool(get_agent_kernel_runtime)
        if normalized == await _main_session_id(runtime, owner):
            return api_error("主要聊天不能删除", 409)
        deleted = await runtime.lifecycle.delete(owner=owner, session_id=normalized)
        return api_response({"deleted": deleted, "session_id": normalized})
    except Exception as exc:  # noqa: BLE001 - HTTP fault boundary
        return _error(exc)
