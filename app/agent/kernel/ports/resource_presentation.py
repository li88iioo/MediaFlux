"""资源展示端口：连接原生SDK观察、会话发布与原Web/TG选择。"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from copy import deepcopy

from app.agent.domains.resources.selection import (
    CANDIDATE_VIEW_KEY, RESOURCE_KIND, issue_candidate_view, resource_download_arguments,
)
from app.agent.kernel.state_types import StalePublicationError, StateUpdate
from app.agent.kernel.references import ReferenceError, ResultSnapshotReader
from app.modules.resource_candidates import capture_candidates, merge_candidates, presentation_snapshot, reranked_candidates


def _active_view(view, *, bound_ref=""):
    """只读已签发会话视图；预览、发送和按钮仍核验真实引用。"""
    if (not isinstance(view, dict) or not view.get("items") or not view.get("ref")
            or view.get("expires_at", 0) <= time.time()
            or (bound_ref and bound_ref != view["ref"])):
        return None
    return view


class ResourcePresentation:
    """宿主绑定实际SDK搜索观察；模型只提交真实result_ids。"""

    search_methods = {"resources.search", "resources.search_missing", "resources.rank_episode"}
    methods = search_methods | {"resources.present"}

    def __init__(self, context, effects, snapshots: ResultSnapshotReader):
        self.context = context
        self.effects = effects
        self.snapshots = snapshots
        self.lock = asyncio.Lock()
        self.operation_id: str | None = None
        self.changed = False
        self.view = None
        self.view_loaded = False

    async def _state(self):
        self.context.cancellation.raise_if_cancelled()
        state = await self.effects.state_store.load(owner=self.context.owner, session_id=self.context.session_id)
        if state.generation != self.context.lease.generation:
            raise StalePublicationError("候选回合已被替代")
        return state

    async def _commit(self, *updates):
        self.context.cancellation.raise_if_cancelled()
        await self.effects.state_store.commit(self.context.lease, updates=updates)

    async def begin(self, method):
        if method == "resources.present":
            async with self.lock:
                self.operation_id = uuid.uuid4().hex
                return self.operation_id
        return None

    async def turn_view(self):
        if not self.view_loaded:
            self.view = (await self._state()).metadata.get(CANDIDATE_VIEW_KEY)
            self.view_loaded = True
        view = _active_view(self.view)
        return view if view and view.get("turn_id") == self.context.turn_id else None

    async def snapshot(self, *, state=None):
        if state is None:
            state = await self._state()
        scope = state.metadata.get("resource_candidate_scope") or {}
        if self.context.unbound_candidate_reply and scope.get("generation") != self.context.lease.generation:
            return None
        handle = scope.get("result_handle")
        if not handle:
            return None
        # 完整批次复用现有结果分块存储；50项卡片容量不截断搜索事实。
        store = self.effects.reference_store
        kwargs = {"owner": self.context.owner, "session_id": self.context.session_id}
        manifest = await store.resolve(handle, **kwargs, expected_kind="tool_result")
        snapshot, cached = await self.snapshots.read(handle, manifest, **kwargs)
        return deepcopy(snapshot) if cached else snapshot

    async def observed(self, method, arguments, result, *, operation_id: str | None = None, snapshot=None):
        if method in self.search_methods:
            from app.indexers.runtime import get_indexer_service
            async with self.lock:
                state = await self._state()
                try:
                    previous = await self.snapshot(state=state)
                except ReferenceError:
                    previous = None
                if method == "resources.rank_episode":
                    captured = reranked_candidates(previous, result, arguments.get("preferences"))
                else:
                    captured = await asyncio.to_thread(capture_candidates, result, arguments, get_indexer_service(), "rs_" + uuid.uuid4().hex)
                if captured is not None:
                    captured = merge_candidates(previous, captured)
                    handle = await self.effects.save_result(json.dumps(captured, ensure_ascii=False), self.context)
                    await self._commit(StateUpdate("metadata.resource_candidate_scope", {
                        "result_handle": handle, "generation": self.context.lease.generation,
                    }))
                self.view = state.metadata.get(CANDIDATE_VIEW_KEY)
                self.view_loaded = True
                view = _active_view(self.view)
                if self.context.unbound_candidate_reply and view and view["generation"] != self.context.lease.generation:
                    view = None
                result["presentation"] = {
                    "result_ids": [item["result_id"] for item in view["items"]] if view else [],
                }
        elif method == "resources.present":
            async with self.lock:
                # 并发展示按请求顺序；只读搜索完成时不取得换卡权限。
                if operation_id != self.operation_id:
                    result.update(presented=False, status="superseded", result_ids=[], verification_targets=[],
                                  summary="已有后续展示请求，本次候选未登记。")
                    return
                if result["result_ids"]:
                    assert snapshot is not None
                    selected = presentation_snapshot(snapshot, result)
                    reference = await self.effects._put_reference(self.context, kind=RESOURCE_KIND, value=selected, ttl_seconds=900)
                    view = await issue_candidate_view(store=self.effects.reference_store,
                        owner=self.context.owner, session_id=self.context.session_id, generation=self.context.lease.generation,
                        ref=reference.ref, items=selected["_display_items"], ttl_seconds=900, turn_id=self.context.turn_id,
                        selected_positions=[item["position"] for item in selected["candidates"] if item["result_id"] in result["result_ids"]])
                    if view and result["coverage_notice"]:
                        view["coverage_notice"] = result["coverage_notice"]
                else:
                    view = None
                await self._commit(StateUpdate(f"metadata.{CANDIDATE_VIEW_KEY}", view))
                self.view, self.view_loaded, self.changed = view, True, True
                displayed_ids = [item["result_id"] for item in view["items"]] if view else []
                result.update(presented=bool(view), result_ids=displayed_ids)
                if view:
                    result["summary"] = f"已登记 {len(displayed_ids)} 项可点选候选，等待当前通道交付。"
                elif arguments["result_ids"]:
                    result.update(status="empty", verification_targets=[], excluded_count=len(arguments["result_ids"]),
                                  summary="本轮未登记可点选的资源候选。")
                else:
                    result["summary"] = "已撤下资源候选卡。"
                await self.context.report_progress({"tool": method, "candidate_view":
                    {key: value for key, value in view.items() if key != "generation"} if view else None})


class ResourceSelection:
    """资源候选选择、冻结计划和执行回执的领域绑定。"""

    @staticmethod
    def model_context(state, *, bound_ref: str, unbound_reply: bool = False):
        """让普通聊天追问也能引用当前卡中的位置，保留已处理项的区别。"""
        view = _active_view(state.metadata.get(CANDIDATE_VIEW_KEY), bound_ref=bound_ref)
        if not view or (unbound_reply and view["generation"] != state.generation):
            return None
        receipt = state.metadata.get("ux_candidate_result") or {}
        if receipt.get("ref") != view["ref"]:
            receipt = {}
        return {
            "items": [{"position": item["position"], "result_id": item["result_id"]} for item in view["items"]],
            "handled_positions": receipt.get("handled_positions", []),
            "handled_by_target": receipt.get("handled_by_target", {}),
            "download_preview": "mf.resources.download(result_ids, target=...)",
            "usage": "用户要下载当前候选时，把所选集的真实 result_id 合成一次下载预览。光鸭云盘用 guangya。只说推送且对象不清时，围绕当前候选问清目标；持续追更需另有明确要求。",
        }

    async def admit(self, agent_input, *, state_store, reference_store, catalog):
        from app.agent.domains.resources.selection import validate_selection
        from app.agent.errors import ToolPipelineError
        from app.agent.kernel.capabilities import ToolEffect
        from app.agent.kernel.state_types import SelectionInvalidError

        selection = candidate = tool = None
        if "selection" in agent_input.metadata:
            state = await state_store.load(owner=agent_input.owner, session_id=agent_input.session_id)
            selection = await validate_selection(agent_input.metadata["selection"], state=state, store=reference_store,
                draft_handle=agent_input.metadata.get("candidate_draft_handle", ""))
            try:
                tool = catalog.get("resources.download")
                if tool.effect is ToolEffect.READ:
                    raise KeyError("selection must require confirmation")
            except KeyError as exc:
                raise ToolPipelineError("候选预览能力暂不可用", code="selection_unavailable") from exc
        if (reply_ref := agent_input.metadata.get("candidate_context")) and selection is None:
            state = await state_store.load(owner=agent_input.owner, session_id=agent_input.session_id)
            view = _active_view(state.metadata.get(CANDIDATE_VIEW_KEY), bound_ref=reply_ref)
            if not view:
                raise SelectionInvalidError("回复的搜索批次已过期或被新搜索替代，请基于当前候选选择。")
            candidate = await validate_selection({"ref": view["selection_ref"],
                "positions": [view["items"][0]["position"]], "target": "guangya"},
                state=state, store=reference_store)
        return selection, candidate, tool

    def validate_call(self, tool, arguments, context):
        from app.agent.errors import ToolPipelineError
        from app.agent.kernel.capabilities import ToolEffect

        if context.selection_arguments is None:
            return
        actual = {**arguments, "target": arguments.get("target", "preferred")}
        if (tool.name != "resources.download" or tool.effect is ToolEffect.READ
                or actual != dict(context.selection_arguments)):
            raise ToolPipelineError("只能预览本次已验证的候选选择", code="selection_mismatch")

    async def authorize(self, tool, arguments, resolved, context, reference_store, state_store):
        from app.modules.resource_candidates import restore_resource_candidate_reference
        from app.agent.errors import ToolPipelineError

        if tool.name != "resources.download" or context.active_effect_plan is not None:
            return
        if ((plan := context.editing_effect_plan) is not None
                and arguments["result_ids"] == plan.arguments["result_ids"]):
            # 改目标继续采用原确认卡上的资源编号与复核目标。
            goals = plan.arguments.get("verification_targets") or []
            if arguments.get("verification_targets") and arguments["verification_targets"] != goals:
                raise ToolPipelineError("确认卡的复核范围已变化，请从对应候选重新预检。", code="selection_mismatch")
            if binding := plan.metadata.get("resource_selection"):
                resolved["_resource_selection"] = binding
            if goals:
                resolved["verification_targets"] = goals
            return
        state = await state_store.load(owner=context.owner, session_id=context.session_id)
        view = state.metadata.get(CANDIDATE_VIEW_KEY) or {}
        bound_ref = context.resource_candidate_ref
        # 同回合细化仍按原引用的结果 ID 授权。候选撤下后停止预检。
        active = _active_view(view)
        unbound_reply = context.unbound_candidate_reply
        if ((bound_ref and not active)
                or (unbound_reply and (not active or active["generation"] != context.lease.generation))):
            raise ToolPipelineError("无法核对引用中的候选批次，请在候选卡里点选或重新搜索后预览。", code="candidate_scope_mismatch")
        required = bool(bound_ref or context.selection_arguments is not None or unbound_reply)
        reference = bound_ref or view.get("ref")
        if not reference:
            return
        from app.agent.kernel.references import ReferenceError
        try:
            bound = await reference_store.resolve(reference, owner=context.owner, session_id=context.session_id,
                                                  expected_kind=RESOURCE_KIND)
        except ReferenceError:
            if required:
                raise
            return
        candidates = bound.get("candidates", []) if isinstance(bound, dict) else []
        by_id = {item["result_id"]: item for item in candidates}
        identities = arguments["result_ids"]
        if not set(identities).issubset(by_id):
            if required:
                raise ToolPipelineError("请从回复消息所属的候选批次选择，不可替换为其他资源", code="candidate_scope_mismatch")
            return
        snapshot = await asyncio.to_thread(restore_resource_candidate_reference, bound)
        if snapshot is None:
            raise ToolPipelineError("候选快照已失效，请重新查询", code="reference_invalid")
        positions = [by_id[identity]["position"] for identity in identities]
        goals = resource_download_arguments(snapshot, positions).get("verification_targets")
        if goals and not resolved.get("verification_targets"):
            resolved["verification_targets"] = goals
        binding = {"ref": reference, "positions": dict(zip(identities, positions))}
        if workflow_goals := [goal for goal in snapshot.get("_verification_targets", [])
                              if goal["result_id"] in identities and goal.get("_workflow_id")]:
            binding["workflow_goals"] = workflow_goals
        resolved["_resource_selection"] = binding

    def plan_updates(self, tool, arguments, plan):
        binding = plan.metadata.get("resource_selection")
        if tool.name == "resources.download" and binding:
            return (StateUpdate("metadata.ux_candidate_plan", {
                "plan_id": plan.plan_id, "ref": binding["ref"],
            }),)
        return ()

    def confirmed_result(self, result, public_result, state):
        from app.agent.public_view import format_public_result

        if not result or result.tool.name != "resources.download" or result.effect_plan is None:
            return None
        binding = result.effect_plan.metadata.get("resource_selection")
        if not binding:
            return None
        data = public_result.get("data")
        items = data.get("items", []) if isinstance(data, dict) else []
        target = result.arguments.get("target")
        previous = state.metadata.get("ux_candidate_result") or {}
        history = previous.get("handled_by_target", {}) if previous.get("ref") == binding["ref"] else {}
        handled = {backend: set(history.get(backend, [])) for backend in ("qb", "guangya")}
        # 旧会话只有最后一次目标与位置，能证明的范围仍然可用。
        if previous.get("ref") == binding["ref"] and not history:
            for backend in handled:
                if previous.get("target") in (backend, "both"):
                    handled[backend].update(previous.get("handled_positions", []))
        for item in items:
            pos = binding["positions"].get(item.get("result_id"))
            if pos is None:
                continue
            outcome = item.get("batch_result") or item
            for backend, positions in handled.items():
                if target not in (backend, "both"):
                    continue
                status = outcome.get("status")
                if (status in {"submitted", "duplicate"} or backend in (outcome.get("succeeded") or [])
                        or (status == "manual_review" and backend in outcome.get("unknown_targets", handled))):
                    positions.add(pos)
        by_target = {key: sorted(values) for key, values in handled.items()}
        by_target["both"] = sorted(handled["qb"] & handled["guangya"])
        return {"ref": binding["ref"], "text": format_public_result(public_result), "target": target,
                "handled_by_target": by_target, "handled_positions": by_target.get(target, [])}
