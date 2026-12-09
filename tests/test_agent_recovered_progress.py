"""对象恢复控制部分状态与中断兜底；正常答案由模型依据原始观察生成。"""
from __future__ import annotations

import asyncio
import json
import socket
from typing import Any

import pytest

from app import database as db
from app.agent.errors import ToolPipelineError
from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.tool_calls import PreparedEffect
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.session import AgentSession, SessionLimits
from app.agent.kernel.state_types import AgentInput
from app.agent.public_view import format_partial_progress, public_conversation_messages
from tests.test_agent_tool_argument_ingress import PROTOCOLS, Wire, encode
from tests.support import agent_llm_enabled as agent_llm_enabled  # noqa: PLC0414
from tests.test_agent_workspace_ipc_once import _bridge, _publish
from tests.test_media_sdk import _qb_response, qb_session as qb_session  # noqa: PLC0414

A, B, C = "library.search", "library.health", "library.inspect"
X = {"ref": "object-x", "scope": "owner-a"}
Z = {"ref": "object-z"}
FINAL = "对象核验有据完成，保留模型正常分析。"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("real sockets and DNS are forbidden")
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, deny)
    for name in ("getaddrinfo", "create_connection"):
        monkeypatch.setattr(socket, name, deny)


@pytest.fixture
def store(tmp_path):
    previous = db.DB_PATH, bool(getattr(db, "_configured_test_mode", False))
    db.configure_database(tmp_path / "recovered-progress.db", test_mode=True)
    db.init_db()
    try:
        yield SQLiteKernelStore(secret_provider=lambda: "offline-recovered-progress")
    finally:
        db.configure_database(previous[0], test_mode=previous[1])


def reply(protocol, *, name="", arguments=None, index=0, text=FINAL, private=False):
    cid = f"call-{index}"
    if protocol == "chat_completions":
        message: dict[str, Any] = {"content": "" if name else text}
        if private:
            message["reasoning_content"] = f"PRIVATETHINKING{index}"
        if name:
            message["tool_calls"] = [{"type": "function", "id": cid, "function": {
                "name": name, "arguments": encode(arguments),
            }}]
        payload = {"choices": [{"message": message, "finish_reason": "tool_calls" if name else "stop"}]}
    elif protocol == "responses":
        output = [{"type": "function_call", "id": f"item-{index}", "call_id": cid,
                   "name": name, "arguments": encode(arguments)}] if name else [
            {"type": "message", "content": [{"type": "output_text", "text": text}]},
        ]
        payload = {"status": "completed", "output": output}
        if private:
            output.insert(0, {"type": "reasoning", "id": f"rs_{index}",
                              "encrypted_content": f"PRIVATEOPAQUE{index}"})
    else:
        content = [{"type": "tool_use", "id": cid, "name": name, "input": arguments}] if name else [
            {"type": "text", "text": text},
        ]
        payload = {"content": content, "stop_reason": "tool_use" if name else "end_turn"}
        if private:
            content.insert(0, {"type": "thinking", "thinking": f"PRIVATETHINKING{index}",
                               "signature": f"PRIVATESIGNATURE{index}"})
    return encode(payload).encode(), "application/json"


async def run_scenario(store, steps, *, protocol="chat_completions", ending="answer", summaries=None, private=False):
    """Finite wire replies; only the read business boundary is synthesized."""
    calls = []
    pending = list(steps)

    def read(arguments, context):
        name, expected, outcome = pending.pop(0)
        assert dict(arguments) == expected
        assert context.owner == "owner-a"
        calls.append((name, dict(arguments), outcome))
        summary = (summaries or {}).get(len(calls) - 1, "未恢复对象:" + str(expected.get("ref", name)))
        if isinstance(outcome, str):
            raise ToolPipelineError(summary, code=outcome)
        if isinstance(outcome, dict):
            return outcome
        return {"ok": True, "status": "success", "summary": "已核验:" + str(expected.get("ref", name)),
                "data": {"items": [{"title": "可信已得内容", "year": "2026"}]}}

    catalog = ToolCatalog([KernelToolSpec(
        name=name, domain="library", description="核验对象状态", effect=ToolEffect.READ,
        input_schema={"type": "object", "properties": {}, "additionalProperties": True}, read=read,
    ) for name in sorted({step[0] for step in steps})])
    replies = [reply(protocol, name=catalog.get(name).model_name, arguments=args, index=index, private=private)
               for index, (name, args, _) in enumerate(steps)]
    limits = None
    if ending == "model-fault":
        replies.append((b"not-json", "application/json"))
    elif ending == "round-empty":
        limits = SessionLimits(max_model_rounds=len(steps))
    elif ending == "tool-empty":
        limits = SessionLimits(max_tool_calls=len(steps))
        replies.append(reply(protocol, name=catalog.get(A).model_name, arguments=X, index=len(steps)))
    elif ending == "round-blocked":
        limits = SessionLimits(max_tool_calls=len(steps))
        replies.append(reply(protocol, name=catalog.get(A).model_name, arguments=X, index=len(steps)))
    else:
        replies.append(reply(protocol))
    wire = Wire(protocol, replies)
    session = AgentSession(
        model=wire.adapter, catalog=catalog,

        pipeline=ToolPipeline(catalog=catalog, state_store=store), state_store=store, limits=limits,
    )
    events = [event async for event in session.run(AgentInput(
        message="分别核验所有对象，只报告有证据完成项。", owner="owner-a", session_id="recovery",
    ))]
    wire.verify(posts=len(steps) + (ending != "round-empty"))
    assert not wire.replies
    assert calls == steps
    fresh = SQLiteKernelStore(secret_provider=lambda: "offline-recovered-progress")
    saved = await fresh.load(owner="owner-a", session_id="recovery")
    final = dict(events[-1].payload)
    assert saved.conversation[-1]["content"] == final["answer"]
    # Recovery is not permission to delete original tool messages or events.
    tools = [row for row in saved.conversation if row["role"] == "tool"]
    expected_tool_count = len(steps) + (ending in {"round-blocked", "tool-empty"})
    assert len(tools) == expected_tool_count
    assert [row["tool_call_id"] for row in tools] == [f"call-{i}" for i in range(expected_tool_count)]
    failures = [e for e in events if e.type.value == "tool.failed"]
    assert len(failures) == sum(isinstance(step[2], str) for step in steps) + (ending in {"round-blocked", "tool-empty"})
    return final, saved, wire, events


def unfinished(answer):
    return next((line for line in answer.splitlines() if line.startswith("未完成的查询：")), "")


@pytest.fixture
def workspace_session(store, tmp_path, monkeypatch, agent_llm_enabled):
    """替换子进程 I/O，SDK 准入、调用回执、SQLite 检查点和终态均走生产链路。"""
    from dataclasses import replace
    from types import SimpleNamespace

    from app.agent.kernel import sandbox
    from tests.test_agent_kernel_core import ScriptedModel
    from app.agent.kernel.model import ModelEvent, ModelEventType, ModelToolCall

    monkeypatch.setattr(sandbox, "workspace_unavailable_reason", lambda: "")
    monkeypatch.setattr(sandbox, "get_runtime_paths", lambda: SimpleNamespace(
        data_dir=tmp_path, runtime_dir=tmp_path / "runtime"))

    async def run(waves, *, answer=None, parallel=False, model_error=False, attempted_write=False, blocked=False,
                  track_task=False, owner="owner-a"):
        commands = iter(waves)
        sequence = 0

        async def execute_workspace(root, arguments, context, effects, *, lock_fd: int):
            nonlocal sequence
            sequence += 1
            async with _bridge(root / str(sequence), effects, context=context) as (rpc, _):
                rpc.context = replace(rpc.context, report_progress=context.report_progress)
                rpc.session_service.context = rpc.context
                pending = [rpc.dispatch(_publish(rpc, index, method, values))
                           for index, (method, values) in enumerate(next(commands))]
                if parallel:
                    await asyncio.gather(*pending)
                else:
                    for request in pending:
                        await request
            return {"exit_code": 0, "timed_out": False, "working_directory": "/work",
                    "sdk_calls": rpc.calls, "stdout": "所有文件已改名成功（不可信脚本输出）",
                    "stderr": "", "stdout_truncated": False, "stderr_truncated": False,
                    "stdout_path": None, "stderr_path": None}, rpc

        monkeypatch.setattr(sandbox, "_execute", execute_workspace)
        catalog = ToolCatalog()
        if attempted_write:
            def forbidden(*_):
                pytest.fail("隐藏写入口不得预检或执行云盘变更")
            catalog.register(KernelToolSpec(name="cloud.change", domain="cloud", description="改名",
                effect=ToolEffect.WRITE, input_schema={"type": "object"},
                prepare=forbidden, execute_confirmed=forbidden))
        pipeline = ToolPipeline(catalog=catalog, state_store=store, reference_store=store)
        catalog.register(sandbox.run_code_tool(pipeline))
        rounds = [[ModelEvent(ModelEventType.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
            f"workspace-{index}", "agent.run_code", {"code": f"# 离线工作区批次 {index}"})),
                   ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")]
                  for index in range(len(waves))]
        if attempted_write:
            rounds.insert(0, [ModelEvent(ModelEventType.TOOL_CALL_COMPLETED,
                tool_call=ModelToolCall("wrong-entry", "cloud.change", {})),
                ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")])
        if blocked:
            rounds.append([ModelEvent(ModelEventType.TOOL_CALL_COMPLETED,
                tool_call=ModelToolCall("unrecovered-entry", "library.search", {})),
                ModelEvent(ModelEventType.FINISH, finish_reason="tool_calls")])
        if answer is not None:
            rounds.append([ModelEvent(ModelEventType.TEXT_DELTA, text=answer),
                           ModelEvent(ModelEventType.FINISH, finish_reason="stop")])
        class Model(ScriptedModel):
            async def stream(self, request, *, cancellation):
                if not self.rounds and model_error:
                    from app.agent.kernel.provider_model import ModelProviderError
                    raise ModelProviderError("离线合成答复中断")
                async for event in super().stream(request, cancellation=cancellation):
                    yield event

        session = AgentSession(model=Model(rounds), catalog=catalog, pipeline=pipeline,
            state_store=store, journal=store, model_tools={"agent.run_code"},
            limits=SessionLimits(max_model_rounds=len(rounds) + int(model_error)))
        if track_task:
            from app.agent.feature_gate import initialize_runtime_fence
            from app.agent.kernel.bootstrap import _capture_creation_binding
            initialize_runtime_fence()
            session.continuation_binding = _capture_creation_binding()
        events = [event async for event in session.run(AgentInput(
            message="核对目录与剧集资料，然后生成命名计划。", owner=owner, session_id="workspace-progress"))]
        saved = await SQLiteKernelStore(secret_provider=lambda: "offline-recovered-progress").load(
            owner=owner, session_id="workspace-progress")
        return dict(events[-1].payload), events, saved

    return run


@pytest.mark.parametrize("model_error", [False, True])
def test_workspace_budget_delivers_business_facts_and_caught_errors(workspace_session, monkeypatch, model_error):
    from app.agent.kernel import sandbox

    monkeypatch.setitem(sandbox.METHODS, "cloud.episodes", lambda file_id: {
        "items": [{}] * 56, "total": 56, "video_count": 53, "regular_count": 48})

    def preview(file_id, *, title, groups):
        raise ValueError("篇章映射缺少 source_path")

    monkeypatch.setitem(sandbox.METHODS, "cloud.preview_episodes", preview)
    final, events, saved = asyncio.run(workspace_session([
        [], [("cloud.episodes", {"file_id": "directory"})],
        [("cloud.preview_episodes", {"file_id": "directory", "title": "测试剧", "groups": []})],
    ], model_error=model_error))
    assert final["finish_reason"] == ("model_provider_error" if model_error else "model_round_budget_exceeded")
    assert final["successful_read_queries"] == 1
    assert all(event.type.value != "approval.required" for event in events)
    assert final["answer"] == saved.conversation[-1]["content"]
    for text in ("56", "53", "48", "篇章映射缺少"):
        assert text in final["answer"]
    for text in ("尚未形成", "所有文件已改名成功", "退出码", "可回复继续"):
        assert text not in final["answer"]


@pytest.mark.parametrize("same_scope", [False, True])
@pytest.mark.parametrize("ending", ["budget", "answer"])
def test_workspace_caught_read_recovers_only_its_parameters(workspace_session, monkeypatch, same_scope, ending):
    from app.agent.kernel import sandbox

    calls = []

    def search(query, *, year=""):
        calls.append((query, year))
        if len(calls) == 1:
            raise TimeoutError("2020 年范围读取未完成")
        return {"summary": "已取得指定年份的作品清单", "items": [{"title": "测试剧"}]}

    monkeypatch.setitem(sandbox.METHODS, "media.search", search)
    final, _, _ = asyncio.run(workspace_session([
        [("media.search", {"query": "测试剧", "year": "2020"})],
        [("media.search", {"year": "2020" if same_scope else "2021", "query": "测试剧"})],
    ], answer="已根据实际查询结果说明范围。" if ending == "answer" else None))
    assert final["successful_read_queries"] == 1
    if ending == "answer":
        assert final["status"] == "success"
        assert final["answer"] == "已根据实际查询结果说明范围。"
    else:
        assert final["finish_reason"] == "model_round_budget_exceeded"
        assert ("2020 年范围读取未完成" in unfinished(final["answer"])) is not same_scope
        assert "已取得指定年份的作品清单" in final["answer"]


def test_workspace_all_failed_or_local_commands_are_not_successful_reads(workspace_session, monkeypatch):
    from app.agent.kernel import sandbox

    def search(query):
        raise ValueError("需要修正查询条件")

    monkeypatch.setitem(sandbox.METHODS, "media.search", search)
    final, _, _ = asyncio.run(workspace_session([
        [], [("media.search", {"query": "a"}), ("media.search", {"query": "b"})],
    ]))
    assert final["successful_read_queries"] == 0
    assert final["finish_reason"] == "model_round_budget_exceeded"
    assert "需要修正查询条件" in unfinished(final["answer"])
    assert "已完成的查询" not in final["answer"]


@pytest.mark.parametrize("result", [
    {"items": [{"title": "测试剧"}], "has_more": True},
    {"status": "success", "partial": True},
    {"status": "success", "data": {"partial": True}},
    {"status": "degraded"},
])
def test_workspace_budget_names_remaining_declared_work(workspace_session, monkeypatch, result):
    from app.agent.kernel import sandbox

    goal = "核对目录与剧集资料，然后生成命名计划。"
    description = "核对特别篇文件与集号对应关系"
    monkeypatch.setitem(sandbox.METHODS, "media.search", lambda query: result)
    final, events, saved = asyncio.run(workspace_session([
        [("session.start_task", {"root_goal": goal, "source": goal, "constraints": [], "obligations": [{
            "id": "specials", "description": description, "required": True,
            "acceptance": {"kind": "observed_read", "criterion": "取得特别篇对应关系"},
        }]})], [("media.search", {"query": "测试剧"})],
    ], track_task=True))
    assert saved.metadata["task"]["obligations"][0]["state"] == "pending"
    assert final["status"] == "partial"
    assert "尚未完成：" + description in final["answer"]
    complete_read = "has_more" in result
    assert final["successful_read_queries"] == int(complete_read)
    facts = saved.metadata["task"]["verified_facts"]
    assert len(facts) == int(complete_read)
    assert all(fact["status"] == "success" for fact in facts)
    activities = [event.payload["activity"] for event in events if event.type.value == "tool.progress"
                  and event.payload.get("activity", {}).get("method") == "media.search"]
    assert activities[-1]["status"] == ("success" if complete_read else "partial")


@pytest.mark.parametrize("qb_state", ["ready", "incomplete", "invalid"])
def test_workspace_attention_keeps_component_receipts_and_pending_obligations(workspace_session, monkeypatch, qb_state):
    """替换子进程 I/O；实际诊断、SDK 文件回执与 SQLite 任务观察仍走宿主链路。"""
    from app.agent.owner_routes import web_kernel_owner
    from app.modules import diagnostics

    values = {"TMDB_API_KEY": "fixture-tmdb", "QB_URL": "http://qb.invalid", "JELLYFIN_ENABLED": "1"}
    if qb_state != "incomplete":
        values["QB_API_KEY"] = "fixture-qb"
    original = diagnostics.component_configuration

    def configuration(component, **kwargs):
        result = original(component, **kwargs)
        return {**result, "enabled": 1} if component == "qbittorrent" and qb_state == "invalid" else result

    monkeypatch.setattr(diagnostics, "_effective_value", lambda: lambda key: values.get(key, ""))
    monkeypatch.setattr(diagnostics, "component_configuration", configuration)
    monkeypatch.setattr(diagnostics.config, "has_external_override", lambda *_args, **_kwargs: False)
    actual = diagnostics.configuration()
    assert actual["status"] == "attention" and actual["ok"] is False

    goal = "核对目录与剧集资料，然后生成命名计划。"
    final, events, saved = asyncio.run(workspace_session([
        [("session.start_task", {"root_goal": goal, "source": goal, "constraints": [], "obligations": [
            {"id": component, "description": "观察配置 " + component, "required": True,
             "acceptance": {"kind": "observed_component", "component": component}}
            for component in ("tmdb", "qbittorrent")
        ]})], [("diagnostics.configuration", {})],
    ], track_task=True, owner=web_kernel_owner("admin")))
    calls = [call for event in events if event.type.value == "tool.completed"
             for call in event.payload["result"]["data"].get("sdk_calls", ())
             if call["method"] == "diagnostics.configuration"]
    [call] = calls
    assert call["status"] == "attention" and call["ok"] is False
    assert final["successful_read_queries"] == 0
    task = saved.metadata["task"]
    assert task["revision"] == 2
    expected = {"tmdb"} if qb_state == "invalid" else {"tmdb", "qbittorrent"}
    assert {fact["component"] for fact in task["verified_facts"]} == expected
    for fact in task["verified_facts"]:
        assert fact["tool"] == "diagnostics.configuration"
        assert fact["status"] == (qb_state if fact["component"] == "qbittorrent" else "ready")
        assert fact["network_accessed"] is False and fact["probe_mode"] == "configuration_only"
    assert all(obligation["state"] == "pending" and obligation["evidence_ids"] == []
               for obligation in task["obligations"])


def test_workspace_download_attention_keeps_native_receipt_status(workspace_session, qb_session):
    """真实下载诊断使用离线 HTTP；attention 回执不被部分结果展示覆盖。"""
    def get(url, **_kwargs):
        if url.endswith("/torrents/info"):
            return _qb_response([{"hash": "a" * 40, "name": "fixture", "state": "stalledDL",
                                  "progress": 0.4, "dlspeed": 0, "size": 100, "downloaded": 40}])
        assert url.endswith("/transfer/info")
        return _qb_response({"connection_status": "connected", "dl_info_speed": 321})

    qb_session.get.side_effect = get
    final, events, _ = asyncio.run(workspace_session([[("downloads.diagnose", {})]]))
    calls = [call for event in events if event.type.value == "tool.completed"
             for call in event.payload["result"]["data"].get("sdk_calls", ())
             if call["method"] == "downloads.diagnose"]
    [call] = calls
    assert call["status"] == "attention" and call["partial"] is False
    assert final["successful_read_queries"] == 0
    qb_session.post.assert_not_called()
    assert qb_session.close.call_count == 1


def test_workspace_failed_partial_read_keeps_facts_with_failed_activity(workspace_session, monkeypatch, tmp_path):
    from app.agent.kernel import sandbox

    observed = {"ok": False, "status": "partial", "partial": True,
                "summary": "已取得当前来源 1 项，另一来源读取失败",
                "data": {"items": [{"title": "已取得的作品"}]}}
    monkeypatch.setitem(sandbox.METHODS, "media.search", lambda query: observed)
    final, events, saved = asyncio.run(workspace_session([[("media.search", {"query": "fixture"})]]))
    [call] = [call for event in events if event.type.value == "tool.completed"
              for call in event.payload["result"]["data"].get("sdk_calls", ())
              if call["method"] == "media.search"]
    assert call["status"] == "partial" and call["ok"] is False and call["partial"] is True
    activities = [event.payload["activity"] for event in events if event.type.value == "tool.progress"
                  and event.payload.get("activity", {}).get("method") == "media.search"]
    assert [activity["status"] for activity in activities] == ["running", "failed"]
    assert final["successful_read_queries"] == 0 and final["status"] == "partial"
    assert "已取得当前来源 1 项" in final["answer"]
    assert "另一来源读取失败" in final["answer"]
    assert final["answer"] == saved.conversation[-1]["content"]
    [archive] = list(tmp_path.rglob(call["response_path"].rsplit("/", 1)[-1]))
    assert json.loads(archive.read_text())["result"] == observed


def test_workspace_repeated_success_is_one_read_and_partial_is_not_complete(workspace_session, monkeypatch):
    from app.agent.kernel import sandbox

    def search(query, *, year=""):
        partial = {
            "partial": {"status": "partial"},
            "degraded": {"status": "degraded"},
            "flag": {"partial": True},
            "nested": {"data": {"partial": True}},
            "truncated": {"truncated": True},
            "nested-truncated": {"data": {"truncated": True}},
        }
        if query in partial:
            return {"ok": True, "status": "success", "summary": "另一个来源尚未返回", **partial[query]}
        return {"ok": True, "status": "success", "summary": "已取得当前作品清单", "cached": True, "has_more": True}

    monkeypatch.setitem(sandbox.METHODS, "media.search", search)
    final, _, _ = asyncio.run(workspace_session([
        [("media.search", {"query": "same"})],
        [("media.search", {"year": "", "query": "same"}),
         *(("media.search", {"query": query}) for query in ("partial", "degraded", "flag", "nested", "truncated", "nested-truncated"))],
    ]))
    assert final["successful_read_queries"] == 1
    assert final["answer"].count("已取得当前作品清单") == 1
    assert "还有后续页" in final["answer"]
    assert "另一个来源尚未返回" in unfinished(final["answer"])
    assert "另一个来源尚未返回" not in final["answer"].partition("已完成的查询：")[2].partition("未完成的查询：")[0]


@pytest.mark.parametrize("recover", [False, True])
@pytest.mark.parametrize("arguments,error", [
    ({"query": "series", "unsupported": True}, "unexpected keyword argument"),
    ({}, "missing a required argument"),
])
def test_workspace_invalid_sdk_arguments_are_visible_until_valid_retry(workspace_session, monkeypatch, recover, arguments, error):
    from app.agent.kernel import sandbox

    called = []

    def search(query):
        called.append(query)
        return {"summary": "参数修正后已取得作品资料"}

    monkeypatch.setitem(sandbox.METHODS, "media.search", search)
    waves = [[("media.search", arguments)]]
    if recover:
        waves.append([("media.search", {"query": "series"})])
    final, _, _ = asyncio.run(workspace_session(waves))
    assert final["finish_reason"] == "model_round_budget_exceeded"
    assert final["successful_read_queries"] == int(recover)
    assert called == (["series"] if recover else [])
    assert (error in unfinished(final["answer"])) is not recover
    assert ("参数修正后已取得作品资料" in final["answer"]) is recover


@pytest.mark.parametrize("argument_error", [False, True])
def test_workspace_inflight_success_cannot_clear_later_failure(workspace_session, monkeypatch, argument_error):
    import threading

    from app.agent.kernel import sandbox

    entered, release = threading.Event(), threading.Event()
    invoked = []

    def search(query):
        invoked.append(query)
        if len(invoked) == 1:
            entered.set()
            assert release.wait(3), "失败回执应先于旧读取返回"
            return {"summary": "先发起的读取已返回"}
        assert entered.wait(3)
        raise TimeoutError("后发起的读取仍未完成")

    original = sandbox._SDKRequests.dispatch

    async def dispatch(rpc, name):
        if name.endswith("1.json"):
            assert await asyncio.to_thread(entered.wait, 3)
        await original(rpc, name)
        if any(call.get("ok") is False for call in rpc.calls):
            release.set()

    monkeypatch.setitem(sandbox.METHODS, "media.search", search)
    monkeypatch.setattr(sandbox._SDKRequests, "dispatch", dispatch)
    try:
        final, _, _ = asyncio.run(workspace_session([
            [("media.search", {"query": "same"}),
             ("media.search", {"query": "same", **({"unsupported": True} if argument_error else {})})],
        ], parallel=True))
    finally:
        release.set()
    assert final["successful_read_queries"] == 1
    assert "先发起的读取已返回" in final["answer"]
    assert ("unexpected keyword argument" if argument_error else "后发起的读取仍未完成") in unfinished(final["answer"])


@pytest.mark.parametrize("blocked", [False, True])
def test_workspace_caught_error_keeps_streaming_after_write_entry_recovery(workspace_session, monkeypatch, blocked):
    from app.agent.kernel import sandbox

    def search(query):
        raise ValueError("只读参数尚需调整")

    monkeypatch.setitem(sandbox.METHODS, "media.search", search)
    answer = "我已说明当前查询限制，未提交改名。"
    final, events, _ = asyncio.run(workspace_session([
        [("media.search", {"query": "series"})],
    ], answer=answer, attempted_write=True, blocked=blocked))
    deltas = [event.payload["delta"] for event in events if event.type.value == "model.delta"]
    assert deltas == ([] if blocked else [answer])
    assert final["status"] == ("partial" if blocked else "success")
    assert final["finish_reason"] == ("tool_not_available" if blocked else "stop")


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_recovered_request_not_unfinished_in_public_or_reopened_sqlite(agent_llm_enabled, store, protocol):
    steps = [(A, X, "rate_limited"), (C, Z, "provider_timeout"), (B, {}, None), (A, X, None)]
    final, saved, wire, _ = asyncio.run(run_scenario(store, steps, protocol=protocol))
    assert final["status"] == "partial"
    assert final["finish_reason"] == ("end_turn" if protocol == "anthropic_messages" else "stop")
    assert "已有工具返回真实频率限制" not in encode(wire.requests[-1])
    for answer in (final["answer"], saved.conversation[-1]["content"]):
        assert answer == FINAL
    assert "未恢复对象:object-z" in encode(wire.requests[-1])
    assert "可信已得内容" in encode(wire.requests[-1])


@pytest.mark.parametrize("case", [
    "single", "all", "repeated", "reordered", "empty-same", "unrelated", "other-ref", "other-scope", "empty-switched",
])
def test_existing_identity_recovery_controls(agent_llm_enabled, store, case):
    steps = [(A, X, "rate_limited"), (B, {}, None)]
    if case == "single":
        steps = [(A, X, "rate_limited"), (A, X, None)]
    elif case == "all":
        steps += [(C, Z, "provider_timeout"), (A, X, None), (C, Z, None)]
    elif case == "repeated":
        steps += [(A, X, "provider_timeout"), (A, X, None)]
    elif case == "reordered":
        steps += [(A, {"scope": "owner-a", "ref": "object-x"}, None)]
    elif case == "empty-same":
        steps = [(A, {}, "rate_limited"), (A, {}, None)]
    elif case == "other-ref":
        steps += [(A, {**X, "ref": "object-y"}, None)]
    elif case == "other-scope":
        steps += [(A, {**X, "scope": "owner-b"}, None)]
    elif case == "empty-switched":
        steps = [(A, {}, "rate_limited"), (B, {}, None), (A, {}, None)]
    final, _, wire, _ = asyncio.run(run_scenario(store, steps))
    recovered = case in {"single", "all", "repeated", "reordered", "empty-same"}
    assert final["status"] == ("success" if recovered else "partial")
    assert final["answer"] == FINAL
    assert final["finish_reason"] == "stop"
    assert "已有工具返回真实频率限制" not in encode(wire.requests[-1])


@pytest.mark.parametrize("ending,reason", [
    ("model-fault", "model_provider_error"), ("round-empty", "model_round_budget_exceeded"),
    ("tool-empty", "tool_budget_exceeded"), ("round-blocked", "tool_budget_exceeded"),
])
@pytest.mark.parametrize("unresolved", [False, True])
def test_fallback_entries_prioritize_current_errors_over_budget_status(agent_llm_enabled, store, ending, reason, unresolved):
    steps = [(A, X, "rate_limited")]
    if unresolved:
        steps.append((C, Z, "provider_timeout"))
    steps += [(B, {}, None), (A, X, None)]
    final, _, wire, _ = asyncio.run(run_scenario(store, steps, ending=ending))
    assert final["status"] == "partial"
    if unresolved and ending != "model-fault":
        reason = "provider_timeout"
    assert final["finish_reason"] == reason
    assert unfinished(final["answer"]) == ("未完成的查询：未恢复对象:object-z" if unresolved else "")
    assert "可信已得内容" in final["answer"]
    assert "已有工具返回真实频率限制" not in encode(wire.requests[-1])


@pytest.mark.parametrize("recover_between", [False, True])
def test_repeated_failure_uses_latest_message_and_ledger_order(agent_llm_enabled, store, recover_between):
    steps = [(A, X, "rate_limited"), (C, Z, "provider_timeout"), (B, {}, None)]
    if recover_between:
        steps.append((A, X, None))
    steps.append((A, X, "provider_timeout"))
    final, _, wire, _ = asyncio.run(run_scenario(
        store, steps, ending="round-empty",
        summaries={0: "第一版错误", 1: "仍缺少另一项", len(steps) - 1: "第二版错误"},
    ))
    assert final["status"] == "partial"
    assert final["finish_reason"] == "provider_timeout"
    assert "第一版错误" not in final["answer"]
    assert unfinished(final["answer"]) == "未完成的查询：" + (
        "仍缺少另一项；第二版错误" if recover_between else "第二版错误；仍缺少另一项"
    )
    assert "已有工具返回真实频率限制" not in encode(wire.requests[-1])


@pytest.mark.parametrize("other", [{**X, "ref": "object-y"}, {**X, "scope": "owner-b"}])
def test_identical_summaries_do_not_infer_recovery_for_another_identity(agent_llm_enabled, store, other):
    steps = [(A, X, "rate_limited"), (A, other, "provider_timeout"), (B, {}, None), (A, X, None)]
    final, _, wire, _ = asyncio.run(run_scenario(store, steps, ending="round-empty", summaries={0: "对象检查未完成", 1: "对象检查未完成"}))
    assert final["status"] == "partial"
    assert final["finish_reason"] == "provider_timeout"
    assert unfinished(final["answer"]) == "未完成的查询：对象检查未完成"
    assert "已有工具返回真实频率限制" not in encode(wire.requests[-1])


@pytest.mark.parametrize("ok", [False, True])
def test_returned_rate_limit_is_covered_by_existing_ledger(agent_llm_enabled, store, ok):
    steps = [(A, X, {"ok": ok, "status": "rate_limited", "summary": "旧限制"}),
             (C, Z, "provider_timeout"), (B, {}, None), (A, X, None)]
    final, _, _, _ = asyncio.run(run_scenario(store, steps, ending="round-empty"))
    assert final["status"] == "partial"
    assert final["finish_reason"] == "provider_timeout"
    assert unfinished(final["answer"]) == "未完成的查询：未恢复对象:object-z"
    assert "旧限制" not in final["answer"]


@pytest.mark.parametrize("status", ["failed", "error", "not_found"])
def test_failed_public_results_without_ledger_entry_remain_visible(agent_llm_enabled, store, status):
    # 真实中断仍展示尚未恢复的公开失败，不丢失原始 DTO。
    steps = [(A, X, "rate_limited"), (C, Z, {"ok": False, "status": status, "summary": "历史公开失败"}),
             (B, {}, None), (A, X, None)]
    final, _, _, _ = asyncio.run(run_scenario(store, steps, ending="model-fault"))
    assert final["status"] == "partial"
    assert final["finish_reason"] == "model_provider_error"
    assert unfinished(final["answer"]) == "未完成的查询：历史公开失败"


@pytest.mark.parametrize("error_text", [
    "检查不可用 library.search provider_state", "检查不可用 /srv/private/error",
    "检查不可用 access_token=SYNTHETICSECRETVALUE",
])
def test_current_error_redaction_and_parameter_identity_never_escape_to_answers(agent_llm_enabled, store, error_text):
    private_args = {"ref": "object-z", "scope": "PRIVATEIDENTITY", "absolute_path": "/srv/private/identity"}
    steps = [(A, X, "rate_limited"), (C, private_args, "provider_timeout"), (B, {}, None), (A, X, None)]
    final, saved, _, events = asyncio.run(run_scenario(
        store, steps, ending="round-empty", summaries={1: error_text},
    ))
    assert final["status"] == "partial"
    assert final["finish_reason"] == "provider_timeout"
    if error_text == "检查不可用 library.search provider_state":
        assert "检查不可用" in unfinished(final["answer"])
    public_messages = public_conversation_messages(saved.conversation)
    for text in (final["answer"], saved.conversation[-1]["content"], encode(public_messages)):
        for forbidden in ("PRIVATEIDENTITY", "/srv/private/", "provider_state", "_recovery_tracked", "SYNTHETICSECRETVALUE"):
            assert forbidden not in text
    # 展开执行过程需要结构化 method；用户可见正文、标签和摘要仍须去掉内部工具名。
    visible_texts = [final["answer"], saved.conversation[-1]["content"]]
    for message in public_messages:
        visible_texts.append(message["content"])
        for activity in message.get("activities", []):
            visible_texts.extend((activity.get("label", ""), activity.get("summary", "")))
    assert all("library.search" not in text for text in visible_texts)
    assert any(activity.get("method") == "library.search"
               for message in public_messages for activity in message.get("activities", []))
    assert "_recovery_tracked" not in encode([dict(event.payload) for event in events])


@pytest.mark.parametrize("protocol", PROTOCOLS)
def test_projection_leaves_native_tool_state_intact_and_private(agent_llm_enabled, store, protocol):
    steps = [(A, X, "rate_limited"), (C, Z, "provider_timeout"), (B, {}, None), (A, X, None)]
    final, saved, wire, events = asyncio.run(run_scenario(store, steps, protocol=protocol, private=True))
    assert final["status"] == "partial"
    assert final["answer"] == FINAL
    assert "未恢复对象:object-z" in encode(wire.requests[-1])
    states = [row["provider_state"] for row in saved.conversation if row.get("provider_state")]
    assert len(states) == len(steps)
    for index, state in enumerate(states):
        layout = json.loads(state["layout_json"])
        if protocol == "anthropic_messages":
            assert {"type": "thinking", "thinking": f"PRIVATETHINKING{index}",
                    "signature": f"PRIVATESIGNATURE{index}"} in layout
            assert f"PRIVATESIGNATURE{index}" in encode(wire.requests[-1])
        elif protocol == "responses":
            assert any(block.get("encrypted_content") == f"PRIVATEOPAQUE{index}" for block in layout)
            assert f"PRIVATEOPAQUE{index}" in encode(wire.requests[-1])
        else:
            assert f"PRIVATETHINKING{index}" in encode(layout)
            assert f"PRIVATETHINKING{index}" in encode(wire.requests[-1])
    public = encode([dict(event.payload) for event in events]) + encode(public_conversation_messages(saved.conversation))
    for secret in ("PRIVATETHINKING", "PRIVATESIGNATURE", "PRIVATEOPAQUE"):
        assert secret not in public


@pytest.mark.parametrize("options", [{}, {"write_attempted": True}, {
    "confirmed_result": {"ok": True, "status": "submitted", "summary": "请求已提交"},
}])
def test_formatter_without_current_errors_keeps_historical_contract(options):
    history = [("检查", {"ok": False, "summary": "历史错误"}), ("检查", {"ok": True, "summary": "后续成功"})]
    text = format_partial_progress("故障收尾", history, **options)
    assert "历史错误" in text
    assert "后续成功" in text
    if options:
        assert "本轮工具核对结果" in text
        assert "不会自动重放" in text
    else:
        assert unfinished(text) == "未完成的查询：历史错误"


@pytest.mark.parametrize("receipt_status,ending", [
    ("submitted", "answer"), ("success", "answer"), ("success", "model-fault"), ("submitted", "round-empty"),
])
def test_confirmed_history_is_not_filtered_or_replayed(agent_llm_enabled, store, receipt_status, ending):
    async def run():
        executed = []
        attempts = []

        def execute(*_):
            executed.append("write")
            return {"ok": True, "status": receipt_status, "summary": "可信执行回执"}

        def read(*_):
            attempts.append("read")
            if len(attempts) == 1:
                raise ToolPipelineError("历史检查失败", code="provider_timeout")
            return {"ok": True, "summary": "恢复检查成功"}

        write = KernelToolSpec(name="cloud.submit", domain="cloud", description="提交",
            input_schema={"type": "object", "properties": {}}, effect=ToolEffect.WRITE,
            prepare=lambda *_: PreparedEffect(preview={"summary": "待确认预览"}, snapshot_fingerprint="snapshot"),
            execute_confirmed=execute)
        lookup = KernelToolSpec(name=A, domain="library", description="核验",
            input_schema={"type": "object", "properties": {}}, effect=ToolEffect.READ, read=read)
        catalog = ToolCatalog([write, lookup])
        wire = Wire("chat_completions", [
            reply("chat_completions", name=write.model_name, arguments={}, index=0),
            reply("chat_completions", name=lookup.model_name, arguments=X, index=1),
            reply("chat_completions", name=lookup.model_name, arguments=X, index=2),
            (b"not-json", "application/json") if ending == "model-fault" else reply(
                "chat_completions", text="" if ending == "round-empty" else FINAL,
            ),
        ])
        session = AgentSession(model=wire.adapter, catalog=catalog,

            pipeline=ToolPipeline(catalog=catalog, state_store=store), state_store=store,
            limits=SessionLimits(max_model_rounds=3) if ending == "round-empty" else None)
        preview = [e async for e in session.run(AgentInput(message="提交后继续核验", owner="owner-a", session_id="confirmed"))]
        assert executed == []
        plan_id = preview[-1].payload["plan_id"]
        events = [e async for e in session.confirm(owner="owner-a", session_id="confirmed", plan_id=plan_id)]
        assert executed == ["write"]
        assert attempts == ["read", "read"]
        final = events[-1].payload
        if receipt_status == "submitted" or ending == "model-fault":
            assert "历史检查失败" in final["answer"]
            assert "恢复检查成功" in final["answer"]
            assert "可信执行回执" in final["answer"]
        else:
            assert final["answer"] == FINAL
        fresh = SQLiteKernelStore(secret_provider=lambda: "offline-recovered-progress")
        saved = await fresh.load(owner="owner-a", session_id="confirmed")
        assert saved.conversation[-1]["content"] == final["answer"]
        duplicate = [e async for e in session.confirm(owner="owner-a", session_id="confirmed", plan_id=plan_id)]
        assert duplicate[-1].payload["code"] == "confirmation_invalid"
        assert executed == ["write"]
        wire.verify(posts=3 if ending == "round-empty" else 4)
    asyncio.run(run())
