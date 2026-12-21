"""模型调用批次准入、顺序结算与有界并发。"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from app.agent.errors import ToolPipelineError, _ConfirmationPermitRejected, _ReadPermitRejected
from app.agent.kernel.conversation_state import retain_conversation
from app.agent.kernel.state_types import StalePublicationError, _CancelledReadInline
from app.agent.kernel.tool_calls import PipelineResult, ToolCallContext
from app.agent.model_context_budget import bounded_model_messages
from app.agent.public_view import (
    public_result_state,
)

from .capabilities import ToolEffect
from .continuation import _ContinuationAction
from .conversation_codec import pending_content
from .conversation_context import model_entry_messages, persisted_conversation, tool_error_message
from .events import AgentEventType
from .model import (
    ModelMessage,
    ModelToolCall,
)
from .projection import _arguments_safe
from .sandbox import workspace_output_available
from .session_guard import session_scope_guard
from .task_state import reduce_task, task_projection

if TYPE_CHECKING:
    from .turn import AgentTurn
from .turn_history import persist_conversation, record_result

if TYPE_CHECKING:
    from .model_rounds import _ModelRound
from .tool_calls import independent_read

_MAX_PARALLEL_READS = 4

logger = logging.getLogger(__name__)

def admit_calls(turn: AgentTurn, reply: _ModelRound) -> None:
    calls, assistant_text, provider_state = reply.calls, reply.text, reply.provider_state
    identities: set[str] = set()
    try:
        for call in calls:
            if not isinstance(call.call_id, str) or not call.call_id.strip() or call.call_id in identities:
                raise ValueError("empty or duplicate tool call identity")
            call.call_id.encode("utf-8")
            identities.add(call.call_id)
    except ValueError as exc:
        raise ToolPipelineError(
            "模型工具调用标识无效或重复，本批调用未执行。", code="invalid_model_tool_calls",
        ) from exc
    try:
        for call in calls:
            if call.argument_error is None:
                _arguments_safe(call.arguments)
    except ValueError as exc:
        raise ToolPipelineError(
            "当前工具参数无法完整安全保存，本批调用未执行；请缩小或修正查询。",
            code="invalid_arguments",
        ) from exc
    # Admission covers the request we already have, not future output.
    # Do not activate a batch whose exact safe arguments/native group
    # cannot survive the ordinary storage or current model budget.
    proposed = [*turn.messages, ModelMessage(
        role="assistant", content=assistant_text,
        tool_calls=tuple(calls), provider_state=provider_state,
    ), *(ModelMessage(
        role="tool", content=pending_content(False),
        tool_call_id=call.call_id, tool_name=call.name,
    ) for call in calls)]
    stored = persisted_conversation(
        proposed, current_user_index=turn.current_user_index,
        original_message=turn.agent_input.message,
        reply_context=turn.agent_input.reply_context,
        prior_conversation=turn.state.conversation,
        user_at=turn.agent_input.received_at,
    )[turn.history_end:]
    try:
        retained = retain_conversation(stored)
    except ValueError as exc:
        raise ToolPipelineError(
            "当前调用参数及已有执行事实超过历史容量，本批调用未执行；请缩小查询。",
            code="history_capacity_exceeded",
        ) from exc
    if [row for row in stored if row.get("tool_calls")] != [
        row for row in retained if row.get("tool_calls")
    ]:
        raise ToolPipelineError(
            "当前调用参数及已有执行事实超过历史容量，本批调用未执行；请缩小查询。",
            code="history_capacity_exceeded",
        )
    bounded_model_messages(
        proposed, history_end=turn.history_end,
        tool_definitions=reply.tools, system_prompt=reply.system_prompt,
        context_window_tokens=turn.context_window,
        output_tokens=turn.output_tokens,
        conservative=turn.conservative_budget,
        output_available=lambda path: workspace_output_available(
            turn.tool_context.owner, turn.tool_context.session_id, path),
        message_projection=lambda messages: model_entry_messages(messages, available_names=turn.available_names),
    )
    turn.active_calls = tuple(calls)
    turn.completed_call_ids.clear()
    turn.started_call_ids.clear()
    turn.returned_reads.clear()
    turn.parallel_call_ids.clear()
    turn.messages.append(
        ModelMessage(
            role="assistant",
            content=assistant_text,
            tool_calls=tuple(calls),
            provider_state=provider_state,
        )
    )


async def park_read(turn: AgentTurn, call: ModelToolCall, calls: tuple[ModelToolCall, ...], *,
                    result: PipelineResult | None = None, error: ToolPipelineError | None = None) -> bool:
    """真实准入拒绝沿同一事务保存原回执、任务观察与等待身份。"""
    retry = result.sdk_read_retry if result is not None else None
    permit = retry.permit if retry is not None else error
    lease = turn.tool_context.lease
    # 接力未携带持久化 scope；混合批次还有未结算调用时也不能转成恢复回合。
    if not (isinstance(permit, _ReadPermitRejected) and not turn.agent_input.initial_read_tool
            and turn.session.continuation_binding is not None
            and turn.task_budget is not None and not turn.confirming and not turn.explaining
            and (not turn.attempted_write or (
                lease.continuation_kind == "effect" and lease.continuation_id
                and turn.confirmed_result is not None and public_result_state(turn.confirmed_result) == "failed"
            )) and not turn.state.pending_effect_plan_id
            and all(c.call_id in turn.completed_call_ids for c in calls if c is not call)):
        return False
    message = (ModelMessage(role="tool", content=result.outcome.model_message(),
                           tool_call_id=call.call_id, tool_name=call.name)
               if result is not None else tool_error_message(call, permit))
    staged, done = [*turn.messages, message], turn.completed_call_ids | {call.call_id}
    try:
        await persist_conversation(turn, staged_messages=staged, staged_completed=done,
            task_patch=result.task_patch if result is not None else permit.task_patch,
            wait_action=_ContinuationAction("", {
                "operation": "park", "permit": permit, "call_id": call.call_id,
                "sdk_read_retry": retry, "channel": turn.agent_input.channel,
                "delivery_route": turn.agent_input.delivery_route, "model_policy": turn.selected_model,
                "candidate_ref": turn.tool_context.resource_candidate_ref or turn.tool_context.unbound_candidate_ref,
            }, binding=turn.session.continuation_binding))
    except ValueError:
        return False  # 无法完整保存的结果不能宣布已进入等待。
    turn.messages, turn.completed_call_ids, turn.active_calls = staged, done, ()
    payload: dict[str, Any] = {"code": permit.code, "message": str(permit)}
    if result is not None:
        payload["result"] = result.outcome.audit_result()
    await turn.publish_tool(AgentEventType.TOOL_FAILED, call, **payload)
    await turn.publish(AgentEventType.TURN_COMPLETED, {
        "status": "waiting", "answer": "查询受到本地额度限制，已保存等待；尚未完成。",
        "retry_at_epoch": (turn.state.metadata["effect_waits"][lease.continuation_id]["continuation"]
                           if lease.continuation_kind == "effect" else turn.state.metadata["read_wait"])["due_at"],
        "model_calls": turn.model_calls, "tool_calls": turn.total_tool_calls,
    })
    return True


async def execute_calls(turn: AgentTurn, reply: _ModelRound, round_task: Mapping[str, Any] | None,
                        business_batch_calls: int, write_batch_calls: int, *, server_read: bool = False) -> bool:
    calls, resuming_read = reply.calls, reply.resuming_read
    turn.total_tool_calls += len(calls)
    turn.business_tool_calls += business_batch_calls
    turn.write_tool_calls += write_batch_calls
    # 同一模型批次只对领域明确声明独立的READ做有界并发。
    # 发现、修参、任务变更、混合写以及恢复单个READ均沿同一执行链逐项运行。
    parallel_batch = (len(calls) > 1 and not turn.confirming
        and not turn.tool_context.diagnostic_only and not turn.tool_context.selection_arguments
        and all(call.argument_error is None
            and call.name in turn.available_names
            and independent_read(turn.session.catalog.get(call.name), turn.state.metadata.get("task")) for call in calls))
    if parallel_batch:
        # 并发批次必须在任何 handler 前一次领取；顺序批次先允许任务控制选择归属。
        await turn.reserve_budget(tools=len(calls), tool=turn.session.catalog.get(calls[0].name),
                                  arguments=calls[0].arguments)
    ready: dict[str, tuple[ToolCallContext, PipelineResult | BaseException]] = {}

    for call_index, call in enumerate(calls):
        lease = turn.tool_context.lease
        tool = turn.session.catalog.get(call.name) if turn.session.catalog.has(call.name) else None
        if tool is not None and tool.effect is not ToolEffect.READ:
            turn.attempted_write = True
        trusted_read = server_read and tool is not None and tool.effect is ToolEffect.READ
        if not parallel_batch:
            await turn.reserve_budget(tools=1,
                tool=tool if call.name in turn.available_names or trusted_read else None,
                arguments=call.arguments)
        if call.name not in turn.available_names and not trusted_read:
            error = ToolPipelineError(
                "该调用不在宿主提供的模型入口中；业务请通过工作区 mf --help、SDK 方法与 Skills 继续。",
                code="tool_not_available",
            )
            error.execution_started = False
            record_result(turn, call.name, call.arguments or {},
                          {"ok": False, "status": error.code, "summary": str(error)}, error=error,
                          rejected_call=call.call_id if call.argument_error else "")
            await turn.close_failed_call(call, error)
            continue
        assert tool is not None
        if turn.agent_input.initial_read_tool and tool.effect is not ToolEffect.READ:
            error = ToolPipelineError("工作区行动接力仅允许只读能力。", code="read_scope_required")
            record_result(turn, tool.name, call.arguments or {},
                          {"ok": False, "status": error.code, "summary": str(error)}, error=error,
                          rejected_call=call.call_id if call.argument_error else "")
            await turn.close_failed_call(call, error)
            continue
        if call.argument_error is not None:
            error = ToolPipelineError(
                "工具参数不是有效 JSON 对象；请按 Schema 重新提交完整参数。",
                code="invalid_arguments",
            )
            # No object identity can be inferred from undecodable JSON.
            # Track a parameterless syntax failure, never execute it as {}.
            record_result(turn, tool.name, {}, {"ok": False, "status": error.code, "summary": str(error)}, error=error, rejected_call=call.call_id)
            await turn.close_failed_call(call, error, tool_name=tool.name, input_schema=tool.input_schema)
            continue
        arguments = call.arguments
        assert arguments is not None
        canonical_call = ModelToolCall(
            call_id=call.call_id,
            name=tool.name,
            arguments=call.arguments,
        )
        previous = turn.tool_context.confirmed_effect
        workflow = tool.metadata.get("workflow")
        if (previous and workflow and workflow == previous.tool.metadata.get("workflow")
                and tool.name != previous.tool.name
                and tool.metadata.get("workflow_stage", 0) < previous.tool.metadata.get("workflow_stage", 0)):
            # An earlier workflow stage may replace a frozen implicit plan.
            # The old receipt remains evidence, not authorization/reuse for that new plan.
            turn.tool_context = replace(turn.tool_context, confirmed_effect=None)
        try:
            if call.call_id not in ready:
                ready.update(await execute_group(turn, calls, call_index, round_task, parallel_batch))
            call_context, outcome = ready.pop(call.call_id)
            if isinstance(outcome, BaseException):
                raise outcome
            result = outcome
        except ToolPipelineError as exc:
            if await park_read(turn, call, calls, error=exc):
                return True
            staged = [*turn.messages, tool_error_message(call, exc, input_schema=tool.input_schema)]
            done = turn.completed_call_ids | {call.call_id}
            await persist_conversation(turn, task_patch=exc.task_patch,
                                       staged_messages=staged, staged_completed=done)
            turn.messages, turn.completed_call_ids = staged, done
            record_result(turn, tool.name, arguments, {"ok": False, "summary": str(exc),
                **({"status": exc.code} if exc.task_patch is None else {})}, error=exc)
            await turn.publish_tool(AgentEventType.TOOL_FAILED, call,
                tool_name=tool.name if exc.task_patch is None else None, code=exc.code, message=str(exc))
            if exc.code in {"model_round_budget_exceeded", "tool_budget_exceeded", "task_budget_exceeded",
                            "token_budget_exceeded", "active_time_budget_exceeded"}:
                await turn.finish_answer("", "partial", exc.code, turn.model_calls, interrupted=True)
                return True
            if resuming_read:
                # Only trusted acquire rejection above may repark.
                # Preserve the closed error/TaskPatch, never retry a started READ.
                raise
            continue
        if (turn.tool_context.diagnostic_only and tool.effect is ToolEffect.READ
                and not tool.name.startswith("agent.")
                and public_result_state(result.outcome.public_content) == "success"):
            # An observed business result permits planning another proposal,
            # not replaying a write or upgrading the original failed receipt.
            turn.tool_context = replace(turn.tool_context, diagnostic_only=False)
        try:
            if result.task_patch is not None:
                preview = reduce_task(turn.state.metadata.get("task"), result.task_patch,
                                      owner=lease.owner, session_id=lease.session_id)
                task = task_projection(preview)
                content = {**json.loads(result.outcome.model_content), "task": task}
                result = replace(result, outcome=replace(result.outcome,
                    public_content={**dict(result.outcome.public_content), "task": task},
                    model_content=json.dumps(content, ensure_ascii=False, separators=(",", ":"))))
            staged = [*turn.messages, ModelMessage(role="tool", content=result.outcome.model_message(),
                      tool_call_id=call.call_id, tool_name=call.name,
                      effect_plan_id=result.effect_plan.plan_id if result.effect_plan else "")]
            done = turn.completed_call_ids | {call.call_id}
            if result.sdk_read_retry is not None and await park_read(turn, call, calls, result=result):
                return True
            # 回执与任务补丁共同提交成功后，才发布事实、清算错误和计入观察。
            await persist_conversation(turn, task_patch=result.task_patch,
                                       staged_messages=staged, staged_completed=done,
                                       preserve_capacity=result.effect_plan is not None)
        except ValueError:
            if result.effect_plan is not None:
                await turn.discard_unpublished_plan(result.effect_plan, context=call_context)
            if result.task_patch is None:
                raise
            error = ToolPipelineError("任务更新被拒绝；此前检查点保持不变。", code="task_conflict")
            staged = [*turn.messages, tool_error_message(call, error)]
            done = turn.completed_call_ids | {call.call_id}
            await persist_conversation(turn, staged_messages=staged, staged_completed=done)
            turn.messages, turn.completed_call_ids = staged, done
            record_result(turn, tool.name, arguments, {"ok": False, "summary": str(error)}, error=error)
            await turn.publish_tool(AgentEventType.TOOL_FAILED, call, code=error.code, message=str(error))
            if resuming_read:
                raise error
            continue
        except BaseException:
            if result.effect_plan is not None:
                await turn.discard_unpublished_plan(result.effect_plan, context=call_context)
            raise
        turn.messages, turn.completed_call_ids = staged, done
        if result.task_patch is not None:
            turn.model_context["has_task"] = True
        if result.effect_plan is not None:
            plan = result.effect_plan
            confirmation_retry = result.confirmation_retry
            try:
                trusted = confirmation_retry is None and await turn.session.pipeline.scoped_trust.allows(plan, context=turn.tool_context)
                if trusted:
                    turn.scope.enter_context(session_scope_guard(lease.owner, lease.session_id, kind="effect"))
                    trusted = await turn.session.pipeline.scoped_trust.allows(plan, context=turn.tool_context)
                    if trusted:
                        await turn.session.coordinator.protect(lease, turn.tool_context.cancellation)
                    else:
                        turn.scope.close()
            except BaseException:
                # 尚未进入确认执行；先释放 effect 锁再按原调用身份撤票。
                turn.scope.close()
                await turn.discard_unpublished_plan(plan, context=call_context)
                raise
            if trusted:
                previous_plan_id = turn.plan_id
                turn.plan_id, turn.confirming = plan.plan_id, True
                turn.last_user = turn.state.metadata.get("pending_effect_goal") or {"role": "user", "content": turn.agent_input.message}
                try:
                    if not await turn.confirm_effect(scoped_trust=True):
                        return True
                    continue
                except _ConfirmationPermitRejected as exc:
                    turn.plan_id, turn.confirming = previous_plan_id, False
                    await turn.session.coordinator.unprotect(lease, turn.tool_context.cancellation)
                    turn.scope.close()
                    confirmation_retry = exc
            await turn.publish_tool_result(canonical_call, result, context=call_context)
            # Provider 已被要求禁止并行工具，但兼容服务仍可能
            # 违规一次返回多个调用。写操作在此暂停等待人工确认，
            # 后续调用必须明确闭合为“未执行”，不能留下缺少
            # tool result 的无效协议历史。
            for deferred_call in calls[call_index + 1 :]:
                deferred_error = ToolPipelineError(
                    "前序写操作需要人工确认，本调用未执行",
                    code="not_executed_after_approval",
                )
                await turn.close_failed_call(deferred_call, deferred_error)
            turn.active_calls = ()
            if call_index + 1 < len(calls):
                await persist_conversation(turn, preserve_capacity=True)
            await turn.publish(
                AgentEventType.TURN_COMPLETED,
                {
                    "status": "approval_required",
                    "plan_id": plan.plan_id,
                    "usage": turn.total_usage,
                    "model_calls": turn.model_calls,
                    "tool_calls": turn.total_tool_calls,
                    **(confirmation_retry.retry_payload() if confirmation_retry is not None else {}),
                },
            )
            return True
        record_result(turn, tool.name, arguments, result.outcome.audit_result())
        await turn.publish_tool_result(canonical_call, result)
        if resuming_read and result.sdk_read_retry is not None:
            raise result.sdk_read_retry.permit  # 已保存完整失败回执，不能绕过原等待预算继续请求模型。
        if resuming_read and turn.tool_context.read_only and result.outcome.public_content.get("ok") is False:
            raise ToolPipelineError(str(result.outcome.public_content["summary"]),
                                    code=str(result.outcome.public_content["status"]))
        if (result.tool.effect is ToolEffect.READ
                and result.tool.name != "agent.run_code"
                and not result.tool.metadata.get("kernel_utility")
                and public_result_state(result.outcome.public_content) == "success"):
            turn.observed_reads.add((result.tool.name, json.dumps(dict(result.arguments), sort_keys=True, ensure_ascii=False)))
    if resuming_read:
        turn.resume_read_done = True
        turn.tool_context = replace(turn.tool_context, read_only=bool(turn.agent_input.initial_read_tool))
    turn.active_calls = ()
    await persist_conversation(turn)
    return False


async def execute_group(turn: AgentTurn, calls: tuple[ModelToolCall, ...], start: int,
                        round_task: Mapping[str, Any] | None,
                        parallel: bool) -> dict[str, tuple[ToolCallContext, PipelineResult | BaseException]]:
    """准入保持原生顺序；只对独立READ并发I/O，结果与其调用上下文一起结算。"""
    width = _MAX_PARALLEL_READS if parallel else 1
    group = calls[start:start + width]
    concurrent = len(group) > 1
    jobs: list[tuple[str, ToolCallContext, asyncio.Task[PipelineResult]]] = []
    try:
        for offset, item in enumerate(group):
            turn.tool_context.cancellation.raise_if_cancelled()
            spec = turn.session.catalog.get(item.name)
            canonical = ModelToolCall(item.call_id, spec.name, item.arguments)
            turn.started_call_ids[item.call_id] = None
            if concurrent:
                turn.parallel_call_ids.add(item.call_id)
            if spec.effect is not ToolEffect.READ:
                await turn.publish_tool(AgentEventType.EFFECT_PREVIEW_STARTED, canonical)
            await turn.publish_tool(AgentEventType.TOOL_STARTED, canonical, effect=spec.effect.value)
            await persist_conversation(turn)
            receipt = None
            if spec.effect is ToolEffect.READ:
                receipt = _CancelledReadInline.capture(turn.tool_context.lease, turn.state.conversation, start + offset, tool=spec)
                turn.returned_reads[item.call_id] = receipt
            context = replace(turn.tool_context,
                current_task=(dict(round_task) if round_task is not None else None)
                    if spec.metadata.get("kernel_utility") else (
                        turn.state.metadata.get("task") if turn.uses_session_task else None),
                call_id=item.call_id)
            admitted = asyncio.Event()
            invocation = turn.session.pipeline.execute(spec.name, item.arguments, context=context,
                _returned_read=receipt, _read_admitted=admitted if concurrent else None,
                _read_publication_lock=turn.publication_lock if concurrent else None)
            if not concurrent:
                # 顺序路径不创建子任务，保持既有调用上下文与持锁身份。
                try:
                    return {item.call_id: (context, await invocation)}
                except ToolPipelineError as exc:
                    return {item.call_id: (context, exc)}
            job = asyncio.create_task(invocation)
            jobs.append((item.call_id, context, job))
            # 先完成本项权限/引用/配额准入，才让后项handler进入。
            waiter = asyncio.create_task(admitted.wait())
            try:
                await asyncio.wait((job, waiter), return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if job.done() and not admitted.is_set():
                break  # 准入失败先按原顺序交付，不提前扩大修参范围。
        outcomes = await asyncio.gather(*(job for _, _, job in jobs), return_exceptions=True)
        for outcome in outcomes:
            if isinstance(outcome, (asyncio.CancelledError, StalePublicationError)):
                raise outcome
        return {call_id: (context, outcome)
                for (call_id, context, _), outcome in zip(jobs, outcomes, strict=True)}
    finally:
        for _, _, job in jobs:
            if not job.done():
                job.cancel()
        if jobs:
            await asyncio.gather(*(job for _, _, job in jobs), return_exceptions=True)
