"""A conversation can change a frozen download target after a cold restart."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.session import AgentSession
from app.agent.kernel.state_types import AgentInput
from app.indexers import downloads
from app.indexers.result_store import IndexerResultStore
from tests.support import _prepare_batch
from tests.test_agent_kernel_core import collect
from tests.test_resource_presentation_native import SECRET, ScriptModel, context_for, display, read
from tests.test_resource_presentation_native import native as native


@pytest.mark.parametrize("use_original", [True, False], ids=["original-frozen-item", "different-current-candidate"])
def test_cold_conversation_preserves_the_exact_download_selection(native, monkeypatch, use_original):
    monkeypatch.setattr(downloads, "preview_indexer_download_batch", _prepare_batch)
    submitted = AsyncMock(return_value={"ok": True, "status": "accepted", "summary": "已受理", "error": "", "items": []})
    monkeypatch.setattr(downloads, "submit_indexer_download_batch", submitted)

    async def run():
        pipeline = native.pipeline()
        context = await context_for(native.store)
        first = (await read(pipeline, context, "Example"))["items"][0]["result_id"]
        _, original_view = await display(pipeline, context, [first])
        assert original_view
        pending = await pipeline.prepare("resources.download", {"result_ids": [first], "target": "guangya"}, context=context)
        original = pending.effect_plan
        assert original and original.arguments["result_ids"] == [first]

        later = (await read(pipeline, context, "Example"))["items"][1]["result_id"]
        _, later_view = await display(pipeline, context, [later])
        assert later_view and later_view["ref"] != original_view["ref"]
        native.service.result_store = IndexerResultStore()
        cold = SQLiteKernelStore(secret_provider=lambda: SECRET)
        executor = native.pipeline(cold)
        source = ("draft = mf.session.pending_plan('inspect')['data']['preview']['data']\n"
                  "chosen = draft['resources'][0]['result_id']\n" if use_original else f"chosen = {json.dumps(later)}\n")
        model = ScriptModel(source + "print(mf.resources.download([chosen], target='qb'))")
        session = AgentSession(model=model, catalog=executor.catalog, pipeline=executor, state_store=cold)
        scope = {"owner": context.owner, "session_id": context.session_id}
        await collect(session.run(AgentInput(**scope, message="请预览下载到 qB", request_id="change-target", channel="web")))
        revised = await executor.get_pending_plan(**scope)
        expected = [first if use_original else later]
        assert revised and revised.plan_id != original.plan_id
        assert revised.arguments["result_ids"] == expected and revised.arguments["target"] == "qb"
        assert revised.metadata["resource_selection"]["ref"] == (original_view if use_original else later_view)["ref"]
        if use_original:
            assert revised.expires_at <= original.expires_at + .01
        submitted.assert_not_awaited()

        refused = await collect(session.confirm(**scope, request_id="stale", plan_id=original.plan_id, channel="web"))
        assert refused[-1].payload["code"] == "confirmation_invalid"
        submitted.assert_not_awaited()
        await collect(session.confirm(**scope, request_id="only-confirmation", plan_id=revised.plan_id, channel="web"))
        submitted.assert_awaited_once()
        assert submitted.call_args.args[1:3] == (expected, "qb")

    asyncio.run(run())
