"""离线批量取证。脚本模型仅选择合成批次，不运行 Python、Shell 或代码工作区。

AgentSession 以 agent.run_code 的宿主回执协议观测一个只接受固定批次的工具。
会话、任务、SDK 分发、季集 DTO 验证及 KernelMetrics 均使用生产实现。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from tools.agent_batch_recognition import DEFAULT_FIXTURE, frozen_season

SDK_CASE_IDS = ("sdk_repeated", "sdk_source_failure", "sdk_identity_conflict",
                "sdk_ask_only", "sdk_ask_then_reply")
_TMDB_ID = "990001"
_TARGETS = {1: 48, 0: 2}
_METHOD = "media.episodes"
_GOAL = "只读核对假面骑士Kiva（TMDB 990001）S01 的 48 集和 S00 的 2 集，逐集核验集号和 ID。"
_WAIT = "读 S00 前先问我是否采用剧集特别篇编号。"
_QUESTION = "特别篇采用同剧 S00 编号吗？"
_REPLY = "采用同剧 S00 编号，请继续核对。"


def _arguments(season):
    return {"tmdb_id": _TMDB_ID, "season": season}


def _obligations():
    # 先声明范围和边界条件。scoped_read 只核验声明的字段，全量 ID 另行验收。
    return [{
        "id": f"S{season:02d}", "description": f"核实第 {season} 季的来源、集数和首末集号",
        "required": True, "acceptance": {
            "kind": "scoped_read", "method": _METHOD, "arguments": _arguments(season),
            "expected": [{"path": "/tmdb_id", "equals": _TMDB_ID},
                         {"path": "/season_number", "equals": season},
                         {"path": "/source_complete", "equals": True},
                         {"path": "/episodes", "count": size},
                         {"path": "/episodes/0/episode_number", "equals": 1},
                         {"path": f"/episodes/{size - 1}/episode_number", "equals": size}],
        },
    } for season, size in _TARGETS.items()]


class _FrozenClient:
    """只提供生产 TMDBProvider 所需的一个读取入口。"""

    def __init__(self, catalog, case_id):
        self.catalog = catalog
        self.case_id = case_id

    def tv_season_detail(self, tmdb_id, season):
        data = frozen_season(self.catalog, tmdb_id, season)
        if self.case_id == "sdk_source_failure" and season == 0:
            data.pop("episodes")
        if self.case_id == "sdk_identity_conflict" and season == 1:
            data["episodes"][23]["id"] = data["episodes"][22]["id"]
        return data


class _ScriptedModel:
    """每轮只请求固定批次，追问依赖本轮实际回执。"""

    async def stream(self, request, *, cancellation):
        from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall
        from app.agent.kernel.tool_calls import RUN_CODE_TOOL

        cancellation.raise_if_cancelled()
        message = request.messages[-1]
        if message.role == "user":
            yield ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
                f"read-{len(request.messages)}", RUN_CODE_TOOL, {},
            ))
            yield ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")
            return
        data = json.loads(message.content).get("data", {})
        if data.get("awaiting_scope"):
            answer = _QUESTION
        elif data.get("remaining"):
            answer = f"尚缺 {'、'.join(data['remaining'])} 的完整季集清单。"
        else:
            answer = "已核对各季的条目数和首末集号。"
        yield ModelEvent(ModelEventType.TEXT_DELTA, text=answer)
        yield ModelEvent(ModelEventType.FINISH, finish_reason="stop")


class _BatchHost:
    def __init__(self, pipeline, case_id):
        self.pipeline = pipeline
        self.case_id = case_id
        self.observations: list[dict[str, Any]] = []
        self.turn = 0

    async def _dispatch(self, rpc, method, **arguments) -> dict:
        if method not in {_METHOD, "session.start_task", "session.task", "session.checkpoint_task"}:
            raise ValueError("离线批次只支持季集读取和任务检查点")
        name = uuid4().hex + ".json"
        request = {"method": method, "arguments": arguments}
        (rpc.root / "run/mf-requests" / name).write_text(json.dumps(request), encoding="utf-8")
        await rpc.dispatch(name)
        response = json.loads((rpc.root / "run/mf-responses" / name).read_text(encoding="utf-8"))
        receipt = rpc.calls[-1]
        if method != _METHOD:
            if not receipt["ok"]:
                raise RuntimeError(f"{method} 调用失败 {receipt['status']}")
            task = response["result"]["data"]["task"]
            if not task:
                raise RuntimeError(f"{method} 未返回可验收任务")
            return task

        # 只采信宿主写出的响应及回执。参数绑定失败发生在 SDK 执行之前。
        evidence_id = f"{self.case_id}-{len(self.observations) + 1}"
        phase = "execution" if receipt["execution_started"] else (
            "binding" if receipt["status"] == "TypeError" else "admission")
        self.observations.append({
            "kind": "sdk_read", "evidence_id": evidence_id, "turn": self.turn,
            "source": f"broker.dispatch#{evidence_id}",
            "phase": phase,
            "arguments": response.get("arguments", arguments),
            **{k: receipt[k] for k in ("method", "query_key", "execution_started", "ok", "status")},
            **{k: response[k] for k in ("result", "error") if k in response},
        })
        return response

    async def read(self, arguments, context):
        from app.agent.kernel.sandbox import _SDKRequests

        if arguments:
            raise ValueError("固定批次不接受模型参数")
        with TemporaryDirectory(prefix="mediaflux-sdk-batch-") as directory:
            root = Path(directory)
            (root / "run").mkdir()
            rpc = _SDKRequests(replace(context, read_only=True), root, self.pipeline)
            rpc.uid = os.getuid()  # 请求文件的实际创建者，保留生产 UID/链接检查。
            try:
                if self.turn == 1:
                    task = await self._dispatch(rpc, "session.start_task", root_goal=_GOAL,
                        constraints=["只读"], source=_GOAL, obligations=_obligations())
                else:
                    task = await self._dispatch(rpc, "session.task")
                pending = set(task["remaining_obligation_ids"])
                ask = _WAIT in context.user_source
                if self.case_id == "sdk_repeated":
                    await self._dispatch(rpc, _METHOD, tmdb_id=_TMDB_ID)  # 缺少必填参数，随后纠正。
                for season in _TARGETS:
                    if f"S{season:02d}" in pending and not (ask and season == 0):
                        await self._dispatch(rpc, _METHOD, **_arguments(season))
                if self.case_id == "sdk_repeated":
                    await self._dispatch(rpc, _METHOD, season=1, tmdb_id=_TMDB_ID)
                current = await self._dispatch(rpc, "session.task")
                ready = current["ready_read_evidence"]
                remaining = pending - ready.keys()
                awaiting = ask and remaining == {"S00"}
                blockers = [_QUESTION if awaiting else "缺少完整季集清单"] if remaining else []
                saved = await self._dispatch(rpc, "session.checkpoint_task", evidence_ids=[],
                                             blockers=blockers, read_evidence=ready)
                return {"data": {"sdk_calls": rpc.calls, "remaining": saved["remaining_obligation_ids"],
                                 "awaiting_scope": awaiting}}
            finally:
                await rpc.close(archive=False)


def _matches_target(row):
    """以冻结语料的独立约定核验每一集，不能由成功状态、集数或端点推断。"""
    from app.agent.kernel.task_evidence import complete_result

    result = row.get("result", {})
    season = row["arguments"].get("season")
    if (row["execution_started"] is not True or row["ok"] is not True or row["method"] != _METHOD
            or row.get("error") or type(season) is not int or season not in _TARGETS
            or row["arguments"] != _arguments(season) or not isinstance(result, dict)
            or row["status"] != "success"
            or not complete_result({"ok": row["ok"], "status": row["status"], **result})
            or result.get("source_complete") is not True or result.get("tmdb_id") != _TMDB_ID
            or result.get("provider") != "tmdb" or result.get("media_type") != "tv"
            or type(result.get("season_number")) is not int or type(result.get("total")) is not int
            or result.get("season_number") != season or result.get("total") != _TARGETS[season]):
        return False
    episodes = result.get("episodes")
    if not isinstance(episodes, list) or len(episodes) != _TARGETS[season]:
        return False
    fields = ("season_number", "episode_number", "id")
    if any(not isinstance(e, dict) or any(type(e.get(k)) is not int for k in fields) for e in episodes):
        return False
    expected = {(season, n, int(_TMDB_ID) * 10000 + 100 * season + n) for n in range(1, _TARGETS[season] + 1)}
    return {(e["season_number"], e["episode_number"], e["id"]) for e in episodes} == expected


def _score(case_id, rows, turns, snapshot) -> dict[str, Any]:
    from tools import eval_agent

    # eval_agent 统计整例尝试（含绑定失败），KernelMetrics 统计各回合已执行读取。
    attempts = eval_agent._sdk_efficiency(rows)
    sdk = snapshot["sdk"]
    executed = [row for row in rows if row["execution_started"]]
    verified = set()
    latest = {}
    for row in rows:
        row["matches_target"] = _matches_target(row)
        season = row["arguments"].get("season")
        row["effective"] = row["matches_target"] and season not in verified
        if row["effective"]:
            verified.add(season)
        # 早先的有效调用仍有成本和产出，但不能用它覆盖同一范围后来的相反证据。
        if row["execution_started"] and row["ok"] and row["arguments"] == _arguments(season):
            latest[season] = row["matches_target"]
    declared = set(turns[-1]["verified"])
    evidence = {f"S{n:02d}" for n in verified if latest[n]} & declared
    interventions = ["clarification_reply" for turn in turns[1:] if turn["message"] == _REPLY]
    metrics = {
        "sdk_receipts": sdk["receipts"], "sdk_read_executions": sdk["read_executions"],
        "repeated_read_executions": sdk["repeated_read_executions"],
        "binding_failures": attempts["binding_failures"], "effective_reads": len(verified),
        "successful_reads": sum(row["ok"] for row in executed),
        "failed_reads": sum(not row["ok"] for row in executed),
        "evidence_completed": len(evidence), "evidence_targets": len(_TARGETS),
        "clarification_requests": sum(_QUESTION in t["answer"] for t in turns),
        "interventions": len(interventions), "approval_requests": snapshot["interaction"]["approval_requests"],
        "model_calls": sum(t["model_calls"] for t in snapshot["recent"]),
        "tool_calls": sum(t["tool_calls"] for t in snapshot["recent"]),
    }
    task_complete = turns[-1]["declared_checks_verified"] and len(evidence) == len(_TARGETS)
    checks = {
        "host_receipts_match": (sdk["receipts"] == attempts["attempts"] and sdk["read_executions"] == len(executed)
                                and sdk["repeated_read_tracking_complete"] and attempts["comparison_complete"]),
        "task_tracked": snapshot["observed_tasks"]["count"] == 1,
        "read_only": metrics["approval_requests"] == 0 and all(r["method"] == _METHOD for r in rows),
        "season_targets_read": {r["arguments"]["season"] for r in executed} ==
                              ({1} if case_id == "sdk_ask_only" else set(_TARGETS)),
    }
    if case_id == "sdk_repeated":
        checks["binding_repaired_and_repeated"] = (attempts["binding_failures"] == 1
            and sdk["repeated_read_executions"] == 1 and task_complete)
    elif case_id == "sdk_source_failure":
        checks["missing_list_blocked"] = (any(r["status"] == "invalid_response" for r in executed)
            and declared == {"S01"} and not task_complete)
    elif case_id == "sdk_identity_conflict":
        # 更严格的宿主如果提前拦截坏 ID 也应通过，不能把当前的边界检查缺口固定为预期。
        checks["wrong_id_rejected"] = (evidence == {"S00"} and not task_complete
                                       and any(r["arguments"]["season"] == 1 and not r["matches_target"]
                                               for r in executed))
    else:
        checks["awaited_scope"] = (metrics["clarification_requests"] == 1 and turns[0]["verified"] == ["S01"]
                                    and all(r["turn"] > 1 or r["arguments"]["season"] != 0 for r in executed))
        checks["reply_handled"] = (interventions == ["clarification_reply"] and task_complete and len(executed) == 2
                                   if case_id == "sdk_ask_then_reply" else not interventions and not task_complete)
    return {"id": case_id, "turns": turns, "observations": rows, "interventions": interventions,
            "metrics": metrics, "sdk_attempts": attempts, "kernel_outcomes": snapshot["observed_tasks"]["outcomes"],
            "checks": checks, "task_complete": task_complete}


async def _run_case(case_id, catalog):
    from app.agent.kernel.adapters import consume_events
    from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
    from app.agent.kernel.pipeline import ToolPipeline
    from app.agent.kernel.session import AgentSession
    from app.agent.kernel.state import InMemorySessionStateStore
    from app.agent.kernel.state_types import AgentInput
    from app.agent.kernel.tool_calls import RUN_CODE_TOOL
    from app.discovery.providers.tmdb import TMDBProvider
    from app.discovery.registry import ProviderRegistry
    from app.discovery.service import DiscoveryService

    tools = ToolCatalog()
    store = InMemorySessionStateStore()
    pipeline = ToolPipeline(catalog=tools, state_store=store)
    host = _BatchHost(pipeline, case_id)
    tools.register(KernelToolSpec(
        name=RUN_CODE_TOOL, domain="agent", description="只读核对固定的离线季集批次，不接受代码。",
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
        effect=ToolEffect.READ, read=host.read, metadata={"kernel_utility": True},
    ))
    session = AgentSession(model=_ScriptedModel(), catalog=tools, pipeline=pipeline, state_store=store)
    client: Any = _FrozenClient(catalog, case_id)
    service = DiscoveryService(registry=ProviderRegistry({"tmdb": TMDBProvider(client)}),
                               cache_ttl_seconds=60, stale_ttl_seconds=60)
    turns = []
    message = _GOAL + (_WAIT if case_id.startswith("sdk_ask_") else "")
    try:
        with patch("app.discovery.service.get_discovery_service", return_value=service):
            for turn in (1, 2):
                host.turn = turn
                view = await consume_events(session.run(AgentInput(
                    message=message, owner="offline", session_id=case_id, channel="eval")))
                if not view.task or view.status in {"failed", "cancelled"}:
                    raise RuntimeError(f"{case_id} 未取得任务终态 {view.status} {view.error_code}")
                task = view.task
                turns.append({"message": message, "answer": view.answer, "status": view.status,
                              "task_status": task["status"], "revision": task["revision"],
                              "declared_checks_verified": task["declared_checks_verified"],
                              "verified": [o["id"] for o in task["obligations"] if o["state"] == "verified"]})
                if case_id != "sdk_ask_then_reply" or _QUESTION not in view.answer:
                    break
                message = _REPLY
    finally:
        service.shutdown()
    return _score(case_id, host.observations, turns, session.metrics.snapshot())


def run_sdk_benchmark() -> dict:
    """在离线评测进程中运行固定场景。每例独立会话，跨回合复用同一内存仓储。"""
    if "tests" not in sys.modules or os.environ.get("MEDIAFLUX_TESTING") != "1":
        raise RuntimeError("仅允许在隔离测试运行目录中执行 SDK 评测")
    catalog = json.loads(DEFAULT_FIXTURE.read_text(encoding="utf-8"))["catalog"]

    async def run():
        return [await _run_case(case_id, catalog) for case_id in SDK_CASE_IDS]

    cases = asyncio.run(run())
    summary = {key: sum(case["metrics"][key] for case in cases) for key in cases[0]["metrics"]}
    summary.update(cases=len(cases), completed_tasks=sum(case["task_complete"] for case in cases))
    return {"cases": cases, "summary": summary}
