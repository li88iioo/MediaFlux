"""Workspace confirmations cross the real session, SQLite journal and view boundary.

Domain preflight returns an offline preview and sandbox subprocess I/O is
replaced. Ticket freezing, workspace result construction, event publication and
consumer projection use production code. File names and provider metadata are
synthetic fixtures.
"""
from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from app.agent.confirmation import SQLiteConfirmationStore
from app.agent.confirmation_contract import build_confirmation_contract
from app.agent.kernel import sandbox
from app.agent.kernel.adapters import TurnViewBuilder
from app.agent.kernel.capabilities import KernelToolSpec, ToolCatalog, ToolEffect
from app.agent.kernel.effects import ConfirmationEffectPlanStore
from app.agent.kernel.events import AgentEventType as E
from app.agent.kernel.model import ModelEvent, ModelEventType as M, ModelToolCall
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.pipeline import ToolPipeline
from app.agent.kernel.ports.resource_presentation import ResourcePresentation
from app.agent.kernel.references import ResultSnapshotReader
from app.agent.kernel.session import AgentSession
from app.agent.kernel.state_types import AgentInput
from app.agent.kernel.tool_calls import PreparedEffect, RUN_CODE_TOOL
from app.agent.models import RiskLevel, ToolResult
from tests.support import agent_llm_enabled as enabled_fixture, isolated_test_database
from tests.test_agent_kernel_core import ScriptedModel


agent_llm_enabled = enabled_fixture
OWNER, SESSION = "approval-publication-owner", "approval-publication-session"
_SECRET = "approval-publication-test-only"
_ROOT = (
    "/动漫/[Studio][测试特摄剧集][01-48TV全集+特别篇+剧场版]"
    "[1080P][BDRip][HEVC-10bit][中日双语][FLAC][MKV][Rev]"
)


def _cloud_preview(total: int) -> tuple[PreparedEffect, dict]:
    target = _ROOT + "/Season 01"
    operations: list[dict[str, Any]] = [{
        "op": "create_directory", "parent_path": _ROOT, "parent_id": "1" * 20,
        "parent_snapshot": {
            "file_id": "1" * 20, "parent_id": "2" * 20, "name": _ROOT.split("/")[-1],
            "is_dir": True, "size": 0, "etag": "a" * 32, "updated_at": 0,
        },
        "name": "Season 01", "created_path": target,
    }]
    arguments = [{"op": "create_directory", "parent_path": _ROOT, "name": "Season 01"}]
    resources = [{"title": "新建目录：" + target, "count": 1}]
    for episode in range(1, total):
        name = f"[Studio][测试特摄剧集][{episode:02}][1080P][BDRip][HEVC-10bit][FLAC].mkv"
        parent = _ROOT + f"/BOX {(episode - 1) // 16 + 1:02}"
        file_id = f"{episode:020}"
        new_name = f"测试特摄剧集 - S01E{episode:02}.mkv"
        source_path = parent + "/" + name
        operations.append({
            "op": "relocate",
            "source": {
                "file_id": file_id, "parent_id": "3" * 20, "name": name, "is_dir": False,
                "size": 2_000_000_000, "etag": "f" * 32, "updated_at": 0,
            },
            "source_parent_path": parent, "source_path": source_path,
            "new_name": new_name, "target_path": target, "target_id": "",
            "target_snapshot": None, "target_create_path": target,
        })
        arguments.append({"op": "relocate", "file_id": file_id,
                          "target_path": target, "new_name": new_name})
        resources.append({"title": "移动并改名：" + source_path + " → " + target + " / " + new_name,
                          "count": 1})
    stats = {"total": total, "unchanged": 0, "rename": 0, "move": 0,
             "relocate": total - 1, "copy": 0, "trash": 0, "create_directory": 1}
    preview = ToolResult(True, "confirmation_required", f"确认后执行光鸭文件变更，共 {total} 项", data={
        "operations": operations, "stats": stats, "resources": resources,
        "count": total, "trigger_strm": True, "cloud_write": False,
    })
    prepared = PreparedEffect(
        preview=preview.to_dict(), snapshot_fingerprint="offline-frozen-snapshot",
        metadata={"source_kind": "native_cloud_change", "risk": "write",
                  "fs_change_plan_id": "0" * 32,
                  "confirmation": build_confirmation_contract(
                      tool_name="cloud.change", risk=RiskLevel.WRITE, preview=preview)},
    )
    return prepared, {"operations": arguments, "trigger_strm": True}


def _event_bytes(value: dict) -> int:
    return len(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


@pytest.fixture
def publication_runtime(tmp_path, monkeypatch, agent_llm_enabled):
    monkeypatch.setattr("app.modules.web_secret.get_web_secret", lambda: _SECRET)
    monkeypatch.setattr(sandbox, "workspace_unavailable_reason", lambda: "")
    monkeypatch.setattr(sandbox, "get_runtime_paths", lambda: SimpleNamespace(
        data_dir=tmp_path, runtime_dir=tmp_path / "runtime"))
    with isolated_test_database("approval-publication.db"):
        def build(total):
            prepared, arguments = _cloud_preview(total)
            write = Mock(side_effect=AssertionError("preview must not execute cloud writes"))
            tool = KernelToolSpec(
                name="cloud.change", domain="cloud", description="离线云盘文件变更预检",
                effect=ToolEffect.WRITE, input_schema={"type": "object"},
                prepare=lambda _arguments, _context: prepared, execute_confirmed=write,
            )
            store = SQLiteKernelStore(secret_provider=lambda: _SECRET)
            catalog = ToolCatalog([tool])
            pipeline = ToolPipeline(catalog=catalog, state_store=store, reference_store=store,
                effect_store=ConfirmationEffectPlanStore(SQLiteConfirmationStore()))
            catalog.register(sandbox.run_code_tool(pipeline))
            frozen = []

            async def execute_workspace(_root, _arguments, context, effects, *, lock_fd: int):
                proposal = await effects.prepare(tool.name, arguments, context=context)
                assert proposal.effect_plan is not None
                frozen.append(proposal.effect_plan)
                calls = [{"method": tool.name, "ok": True, "status": "approval_required"}]
                data = {
                    "exit_code": -15, "timed_out": False, "working_directory": "/work", "sdk_calls": calls,
                    "stdout": "", "stderr": "", "stdout_truncated": False, "stderr_truncated": False,
                    "stdout_path": "/output/" + "0" * 32 + ".stdout",
                    "stderr_path": "/output/" + "0" * 32 + ".stderr",
                }
                presentation = ResourcePresentation(context, effects, ResultSnapshotReader(effects.reference_store))
                return data, SimpleNamespace(
                    proposal=proposal, calls=calls, read_retry=None, refused_reads={}, quota_stop_request=None,
                    presentation=presentation, task_observations=lambda: None,
                )

            monkeypatch.setattr(sandbox, "_execute", execute_workspace)
            model = ScriptedModel([[
                ModelEvent(M.TOOL_CALL_COMPLETED, tool_call=ModelToolCall(
                    "workspace-preview", RUN_CODE_TOOL, {"code": "mf.cloud.change(operations)"})),
                ModelEvent(M.FINISH, finish_reason="tool_calls"),
            ]])
            session = AgentSession(model=model, catalog=catalog, pipeline=pipeline,
                state_store=store, journal=store, model_tools={RUN_CODE_TOOL})
            return SimpleNamespace(session=session, store=store, pipeline=pipeline, model=model,
                                   frozen=frozen, prepared=prepared, arguments=arguments, write=write)
        yield build


async def _run(rig, channel):
    events = [event async for event in rig.session.run(AgentInput(
        owner=OWNER, session_id=SESSION, message="预览这批文件的移动和改名", channel=channel))]
    builder = TurnViewBuilder()
    for event in events:
        builder.apply(event)
    return events, builder.build()


@pytest.mark.parametrize("channel", ["web", "telegram"])
@pytest.mark.parametrize("total", [2, 49])
def test_workspace_approval_reaches_journal_and_view_without_duplicate_plan(publication_runtime, total, channel):
    rig = publication_runtime(total)

    async def check():
        events, view = await _run(rig, channel)
        approvals = [event for event in events if event.type is E.EFFECT_APPROVAL_REQUIRED]
        assert len(approvals) == 1, [(event.type.value, dict(event.payload)) for event in events]
        assert view.status == "approval_required" and view.approval is not None
        assert len(rig.frozen) == 1 and len(rig.model.requests) == 1
        original = rig.frozen[0]
        published = approvals[0]
        assert published.payload["plan"] == original.public_dict()
        assert "approval" not in published.payload["result"]
        assert _event_bytes(published.to_dict()) <= rig.store.max_event_bytes
        if total == 49:
            duplicated = deepcopy(published.to_dict())
            duplicated["payload"]["result"]["approval"] = original.public_dict()
            assert _event_bytes(duplicated) > rig.store.max_event_bytes
        assert view.approval.plan_id == original.plan_id
        assert view.approval.preview["data"]["operations"] == rig.prepared.preview["data"]["operations"]
        persisted = await rig.store.list_events(owner=OWNER, session_id=SESSION)
        persisted_approval = next(event for event in persisted if event["type"] == E.EFFECT_APPROVAL_REQUIRED.value)
        assert persisted_approval == published.to_dict()

        # A separate store/executor restores the same full signed ticket; event
        # compaction must not reduce the execution scope or the model's receipt.
        cold_store = SQLiteKernelStore(secret_provider=lambda: _SECRET)
        cold_pipeline = ToolPipeline(catalog=rig.pipeline.catalog, state_store=cold_store,
            effect_store=ConfirmationEffectPlanStore(SQLiteConfirmationStore()))
        pending = await cold_pipeline.get_pending_plan(owner=OWNER, session_id=SESSION)
        assert pending is not None and pending.plan_id == original.plan_id
        assert pending.arguments == rig.arguments
        assert pending.preview == original.preview
        assert len(pending.preview["data"]["operations"]) == total
        state = await cold_store.load(owner=OWNER, session_id=SESSION)
        receipt = next(json.loads(row["content"]) for row in state.conversation
                       if row.get("role") == "tool" and row.get("effect_plan_id") == original.plan_id)
        assert receipt["approval"] == original.public_dict()
        rig.write.assert_not_called()

    asyncio.run(check())


def test_oversized_single_approval_fails_clearly_and_revokes_unpublished_ticket(publication_runtime, caplog):
    rig = publication_runtime(100)

    async def check():
        events, view = await _run(rig, "telegram")
        assert len(rig.frozen) == 1
        original = rig.frozen[0]
        assert _event_bytes(original.public_dict()) > rig.store.max_event_bytes
        assert not any(event.type is E.EFFECT_APPROVAL_REQUIRED for event in events)
        assert view.approval is None and view.status in {"failed", "partial"}
        terminal = events[-1].payload
        reason = terminal.get("code") or terminal.get("finish_reason")
        assert reason == "confirmation_payload_too_large", terminal
        message = str(terminal.get("message") or terminal.get("answer") or "")
        assert "确认" in message and ("过大" in message or "上限" in message), message
        assert "Agent 运行失败" not in message
        diagnostics = [record.getMessage() for record in caplog.records
                       if record.name == "app.agent.kernel.turn"
                       and "Agent event capacity exceeded" in record.getMessage()]
        assert len(diagnostics) == 1, diagnostics
        fields = dict(part.split("=", 1) for part in diagnostics[0].split() if "=" in part)
        assert fields["event"] == E.EFFECT_APPROVAL_REQUIRED.value
        assert int(fields["bytes"]) > int(fields["limit"]) == rig.store.max_event_bytes
        assert _ROOT not in caplog.text
        assert original.preview["data"]["operations"][1]["source_path"] not in caplog.text
        assert await rig.pipeline.get_pending_plan(owner=OWNER, session_id=SESSION) is None
        assert rig.pipeline.effect_store.get_active_plan(
            owner=OWNER, session_id=SESSION, generation=original.generation, plan_id=original.plan_id) is None
        state = await rig.store.load(owner=OWNER, session_id=SESSION)
        assert not state.pending_effect_plan_id
        persisted = await rig.store.list_events(owner=OWNER, session_id=SESSION)
        assert not any(event["type"] == E.EFFECT_APPROVAL_REQUIRED.value for event in persisted)
        rig.write.assert_not_called()

    asyncio.run(check())
