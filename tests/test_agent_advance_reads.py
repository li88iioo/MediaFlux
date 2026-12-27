"""只推进明确选中的检查，跨阶段复用真实证据，遇到人机交互或范围变化时停止。"""
import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from tests.test_agent_advance_reads_broker import ADVANCE, IDS, METHOD, _arguments, _dispatch, _response, _task
from tests.test_agent_task_materials import FILES, GOAL, close, obligations, setup_turn
from tests.test_agent_workspace_ipc_once import _bridge, _publish


async def _call(rpc, number, ids, *, limit=8, error=None):
    name = _publish(rpc, number, ADVANCE, {"obligation_ids": ids, "max_reads": limit})
    await _dispatch(rpc, name)
    payload = json.loads(_response(rpc, name).read_text())
    if error:
        assert payload["error"]["code"] == error
        return payload["error"]
    return payload["result"]["data"]


def test_selected_stages_require_prior_checks_and_never_auto_expand(tmp_path, monkeypatch):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                await rpc.session_call("task_stage", {"stage_id": "first", "stages": [
                    {"id": "first", "description": "先核对两季", "obligation_ids": IDS[:2]},
                    {"id": "last", "description": "续查末季", "obligation_ids": IDS[2:]},
                ]})
                initial = await _call(rpc, 1, ["S03", "S01"])
                assert initial["stop_reason"] == "scope_end" and reads == [1]
                assert initial["completed_stages"] == []
                assert initial["task"]["remaining_obligation_ids"] == ["S02", "S03"]
                middle = await _call(rpc, 2, ["S02"])
                assert middle["stop_reason"] == "scope_end" and reads == [1, 2]
                assert middle["completed_stages"] == ["first"]
                assert middle["task"]["workflow"]["current_stage"] == "last"
                last = await _call(rpc, 3, IDS)
                assert last["stop_reason"] == "complete" and last["completed_stages"] == ["last"]
                assert last["read_count"] == 1 and reads == [1, 2, 3]
                done = await _call(rpc, 4, IDS)
                assert done["stop_reason"] == "complete" and not done["read_count"]
    asyncio.run(run())


def test_ready_receipt_costs_no_read_and_limit_preserves_checked_items(tmp_path, monkeypatch):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                await _dispatch(rpc, _publish(rpc, 1, METHOD, _arguments(1)))
                first = await _call(rpc, 2, IDS, limit=1)
                assert first["stop_reason"] == "read_limit" and first["read_count"] == 1
                assert first["linked_ids"] == ["S01", "S02"]
                assert first["task"]["remaining_obligation_ids"] == ["S03"] and reads == [1, 2]
                second = await _call(rpc, 3, IDS, limit=1)
                assert second["stop_reason"] == "complete" and second["linked_ids"] == ["S03"]
                assert reads == [1, 2, 3]
    asyncio.run(run())


@pytest.mark.parametrize("large", [False, True])
def test_full_selection_never_repeats_a_read_that_did_not_fit(tmp_path, monkeypatch, large):
    async def run():
        ids = [f"S{n:02}" for n in range(1, 17)]
        async with _task(monkeypatch, ids=ids, description="核对" * (100 if large else 4),
                         summary="完整季表" * (58 if large else 1)) as (turn, reads):
            async with _bridge(tmp_path / "first", turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                first = await _call(rpc, 1, ids, limit=16)
                assert first["stop_reason"] == ("capacity" if large else "complete")
                assert first["read_count"] == len(reads)
                if large:
                    assert 0 < len(reads) < 16
                else:
                    assert len(reads) == 16
                assert reads == list(range(1, len(reads) + 1))
                assert first["linked_ids"] == ids[:len(reads)]
                assert set(first["result_handles"]) == set(first["linked_ids"])
                task = turn.state.metadata["task"]
                assert len(json.dumps(task, ensure_ascii=False, separators=(",", ":")).encode()) <= 32 * 1024
                assert first["task"]["remaining_obligation_ids"] == ids[len(reads):]
            # 重新进入工作区，不能依靠上一个脚本的 seen 集合来防重。
            before = list(reads)
            async with _bridge(tmp_path / "again", turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                again = await _call(rpc, 1, ids)
                assert again["stop_reason"] == first["stop_reason"]
                assert again["read_count"] == 0 and reads == before
    asyncio.run(run())


def test_selection_is_validated_as_one_unit_before_any_lookup(tmp_path, monkeypatch):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                for n, ids in enumerate([[], None, "S01", IDS + [1], IDS + ["S01"], IDS + ["missing"]]):
                    await _call(rpc, n, ids, error="invalid_arguments")
                for n, limit in enumerate([0, -1, 17, 2.5, True], 10):
                    await _call(rpc, n, IDS, limit=limit, error="invalid_arguments")
                assert not reads
    asyncio.run(run())


@pytest.mark.parametrize("pending", [True, False])
def test_never_suppresses_a_question_or_confirmation(tmp_path, monkeypatch, pending):
    async def run():
        async with _task(monkeypatch) as (turn, reads):
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                if pending:
                    prepared = await turn.session.pipeline.prepare("cloud.change", {
                        "operations": [{"op": "rename", "file_id": "ep1", "new_name": "new.mkv"}],
                        "trigger_strm": False}, context=turn.tool_context)
                    assert prepared.effect_plan is not None
                else:
                    await rpc.session_call("checkpoint_task", {"blockers": ["用户尚未选定作品"], "evidence_ids": []})
                data = await _call(rpc, 1, IDS)
                assert data["stop_reason"] == ("confirmation_pending" if pending else "blocked")
                assert not reads and not data["linked_ids"]
                if not pending:
                    assert data["task"]["blockers"][0]["text"] == "用户尚未选定作品"
    asyncio.run(run())


@pytest.mark.parametrize("options", [{"recursive": True}, {"query": "Kiva"}, {"kinds": ["video"]},
                                      {"offset": 1}, {"limit": 1}, {"max_items": True}, {"max_dirs": 0},
                                      {"max_dirs": 10_001}, {"allow_account_snapshot": "false"}])
def test_cloud_manifest_rejects_unbounded_or_filtered_selection(tmp_path, monkeypatch, options):
    async def run():
        turn, service, writes = await setup_turn()
        try:
            checks: list[dict] = obligations()
            checks[0]["acceptance"]["arguments"] = {"parent_id": "season", **options}
            await service.revise_task(GOAL, [], checks, source=GOAL)
            monkeypatch.setattr("app.sdk._cloud_client", lambda: pytest.fail("unexpected cloud read"))
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                await _call(rpc, 1, ["inventory"], error="invalid_arguments")
                assert not writes
        finally:
            await close(turn)
    asyncio.run(run())


@pytest.mark.parametrize("match", [True, False])
def test_cloud_manifest_stops_at_unmet_or_manual_step_without_retry(tmp_path, monkeypatch, match):
    calls = []

    def files(_client, parent_id, **kwargs):
        calls.append(parent_id)
        return {"items": FILES if match else [], "scan_complete": True, "has_more": False}

    monkeypatch.setattr("app.sdk._cloud_client", lambda: nullcontext(None))
    monkeypatch.setattr("app.modules.guangya_workspace.list_files", files)

    async def run():
        turn, _, writes = await setup_turn()
        try:
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                await _call(rpc, 1, ["inventory", "followup"], error="invalid_arguments")
                assert not calls
                for number in [2, 3]:
                    data = await _call(rpc, number, ["inventory"])
                    assert data["stop_reason"] == ("scope_end" if match else "unmet")
                    assert data["task"]["remaining_obligation_ids"] == (["followup"] if match else ["inventory", "followup"])
                assert calls == ["season"] and not writes
        finally:
            await close(turn)
    asyncio.run(run())


def test_reused_check_id_after_revision_requires_fresh_selection(tmp_path, monkeypatch):
    async def run():
        turn, service, writes = await setup_turn()
        try:
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                checks: list[dict] = obligations()
                checks[0]["acceptance"]["arguments"] = {"parent_id": "changed"}
                await service.revise_task(GOAL, [], checks, source=GOAL)
                monkeypatch.setattr("app.sdk._cloud_client", lambda: pytest.fail("stale selection was used"))
                await _call(rpc, 1, ["inventory"], error="task_conflict")
                assert not writes
        finally:
            await close(turn)
    asyncio.run(run())


@pytest.mark.parametrize("failed", [True, False])
def test_detail_result_or_error_is_preserved_in_sdk_archive(tmp_path, monkeypatch, failed):
    def describe(provider, media_type, external_id):
        assert (provider, media_type, external_id) == ("tmdb", "movie", "456")
        if failed:
            raise ValueError("fixture unavailable")
        return {"title": "测试电影"}

    monkeypatch.setattr("app.discovery.service.get_discovery_service", lambda: SimpleNamespace(describe_media=describe))

    async def run():
        turn, service, writes = await setup_turn()
        try:
            checks = [{"id": "movie", "description": "核对电影标题", "required": True, "acceptance": {
                "kind": "scoped_read", "method": "media.detail",
                "arguments": {"provider": "tmdb", "media_type": "movie", "external_id": "456"},
                "expected": [{"path": "/item/title", "equals": "测试电影"}]}}]
            await service.revise_task(GOAL, [], checks, source=GOAL)
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                data = await _call(rpc, 1, ["movie"])
                assert data["stop_reason"] == ("read_failed" if failed else "complete")
                assert bool(data["read_error"]) == failed
                (name, receipt), = rpc.completed_responses
                assert receipt["method"] == "media.detail" and receipt["ok"] != failed
                assert _response(rpc, name).is_file() and not writes
        finally:
            await close(turn)
    asyncio.run(run())


def test_cloud_info_shares_one_snapshot_across_stages_without_further_sdk_read(tmp_path, monkeypatch):
    item = {**FILES[0], "path": "/season/" + FILES[0]["name"]}
    calls = []

    def location(_client, file_id, **kwargs):
        calls.append(file_id)
        return item

    monkeypatch.setattr("app.sdk._cloud_client", lambda: nullcontext(None))
    monkeypatch.setattr("app.modules.guangya_workspace.file_location", location)

    async def run():
        turn, service, writes = await setup_turn()
        try:
            checks = [{"id": oid, "description": oid, "required": True, "acceptance": {
                "kind": "file_manifest", "method": "cloud.info", "arguments": {"file_id": "ep1", "include_path": True},
                "files": files, "exact": True}} for oid, files in [("name", FILES), ("path", [item])]]
            await service.revise_task(GOAL, [], checks, source=GOAL)
            await service.task_stage("first", stages=[
                {"id": "first", "description": "文件名", "obligation_ids": ["name"]},
                {"id": "second", "description": "路径", "obligation_ids": ["path"]},
            ])
            async with _bridge(tmp_path, turn.session.pipeline, context=turn.tool_context) as (rpc, _):
                data = await _call(rpc, 1, ["name", "path"], limit=1)
                assert data["completed_stages"] == ["first", "second"] and data["stop_reason"] == "complete"
                assert data["result_handles"]["name"] == data["result_handles"]["path"]
                snapshot = await rpc.session_call("result", {"handle": data["result_handles"]["name"], "path": "/item"})
                assert snapshot["data"]["file_id"] == "ep1" and snapshot["data"]["name"] == item["name"]
                assert item["path"] not in snapshot["data"]["path"]  # 会话快照仍沿用原有路径脱敏。
                assert calls == ["ep1"] and not writes
        finally:
            await close(turn)
    asyncio.run(run())
