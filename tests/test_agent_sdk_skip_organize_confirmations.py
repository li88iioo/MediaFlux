"""真实 SQLite 和宿主确认票据的批量跳过回归。"""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from app import database as db
from app import sdk
from app.agent.confirmation import SQLiteConfirmationStore
from app.agent.errors import ToolPipelineError
from app.agent.kernel.bootstrap import build_tool_catalog
from app.agent.kernel.effects import ConfirmationEffectPlanStore, EffectExecutor
from app.agent.kernel.persistence import SQLiteKernelStore
from app.agent.kernel.ports.mediaflux_policy import MediaFluxAuthorizationPolicy
from app.agent.kernel.session_service import SessionService
from app.agent.kernel.state_types import CancellationToken
from app.agent.kernel.tool_calls import ToolCallContext
from app.repositories import organize_confirmations as repository
from tests.support import initialized_web_runtime

METHOD = "activity.skip_organize_confirmations"
OWNER = "webk:v1:" + "7" * 64
BATCH = "a" * 16


@pytest.fixture
def database(monkeypatch):
    blocked = Mock(side_effect=AssertionError("批量跳过不能访问外部服务"))
    monkeypatch.setattr("socket.socket.connect", blocked)
    monkeypatch.setattr("socket.socket.connect_ex", blocked)
    monkeypatch.setattr("app.clients.guangya.GuangYaClient", blocked)
    with initialized_web_runtime():
        yield
    blocked.assert_not_called()


def add_group(token, *, batch=BATCH, chat="", terminal=True, title="", log=False):
    file_id = f"video-{token}"
    if log:
        log_id = db.add_organize_log(
            "guangya", f"/incoming/{file_id}.mkv", "", file_id, "manual",
            source_dir_id="incoming", original_parent_id="incoming", original_name=f"{file_id}.mkv",
        )
    else:
        log_id = None
    repository.create_organize_confirmation(
        token=token, fingerprint=token, chat_id=chat, source_name="离线",
        directory_path="/incoming", payload={
            "kind": "guangya", "identity": title or f"作品 {token}", "_confirmation_batch": batch,
            "allow_skip_terminal": terminal, "_notification_suppressed": True,
            "source_dir_id": "incoming", "files": [{"file_id": file_id, "parent_id": "incoming", "name": f"{file_id}.mkv"}],
        }, expires_at="2099-01-01 00:00:00",
    )
    return log_id


def effect_executor(store):
    return EffectExecutor(catalog=build_tool_catalog(), state_store=store, reference_store=store,
        authorization=MediaFluxAuthorizationPolicy(), effect_store=ConfirmationEffectPlanStore(SQLiteConfirmationStore()))


async def context_for(store):
    lease, _ = await store.begin_turn(owner=OWNER, session_id="skip-organize", request_id="prepare-skip")
    return ToolCallContext(owner=OWNER, session_id=lease.session_id, request_id=lease.request_id,
        turn_id=lease.turn_id, lease=lease, cancellation=CancellationToken(), report_progress=AsyncMock())


def row_for(token):
    row = repository.get_organize_confirmation(token)
    assert row is not None
    return row


def test_full_batch_freezes_across_pages_cold_confirm_keeps_new_groups_and_replays_once(database):
    async def scenario():
        tokens = [f"media-{i}" for i in range(23)]
        tracked_log = add_group(tokens[0], terminal=False, log=True)
        for token in tokens[1:]:
            add_group(token)
        add_group("unrelated", batch="b" * 16)
        assert len(sdk.activity.organize_confirmations(batch_id=BATCH)["items"]) == 20
        store = SQLiteKernelStore()
        context = await context_for(store)
        effects = effect_executor(store)
        preview = await effects.prepare(METHOD, {"batch_id": BATCH}, context=context)
        plan = preview.effect_plan
        assert plan is not None and plan.preview["data"]["count"] == 23
        assert {item["confirmation_id"] for item in plan.preview["data"]["resources"]} == set(tokens)
        assert all(row_for(token)["status"] == "pending" for token in tokens)
        add_group("late")
        repository.update_organize_confirmation(tokens[-1], status="queued")

        cold = effect_executor(SQLiteKernelStore())
        outcome = (await cold.execute_confirmed(plan.plan_id, context=context)).outcome.public_content
        assert outcome["status"] == "partial"
        result = outcome["data"]
        assert (result["skipped"], result["failed"]) == (22, 1)
        items = {item["confirmation_id"]: item for item in result["items"]}
        assert set(items) == set(tokens)
        assert items[tokens[0]]["resolution"] == "deferred"
        assert items[tokens[1]]["resolution"] == "skipped"
        assert not items[tokens[-1]]["skipped"]
        assert json.loads(row_for(tokens[0])["result_json"])["resolution"] == "deferred"
        assert json.loads(row_for(tokens[1])["result_json"])["resolution"] == "skipped"
        assert row_for("late")["status"] == row_for("unrelated")["status"] == "pending"
        assert row_for(tokens[-1])["status"] == "queued"
        assert tracked_log is not None
        log = db.get_organize_log(tracked_log)
        assert log is not None and log["status"] == "skipped"
        original_receipt = dict(row_for(tokens[0]))
        with pytest.raises(ToolPipelineError):
            await cold.execute_confirmed(plan.plan_id, context=context)
        assert dict(row_for(tokens[0])) == original_receipt

    asyncio.run(scenario())


def test_sqlite_cas_rejects_changed_group_inside_cancel_without_discarding_others(database, monkeypatch):
    async def scenario():
        add_group("moved", terminal=False)
        add_group("stable")
        store = SQLiteKernelStore()
        effects = effect_executor(store)
        context = await context_for(store)
        preview = await effects.prepare(METHOD, {"batch_id": BATCH, "confirmation_ids": ["moved", "stable"]},
                                        context=context)
        assert preview.effect_plan is not None
        cancel = repository.cancel_organize_confirmation

        def move_before_cas(token, **kwargs):
            if token == "moved":
                with db.get_conn() as conn:
                    conn.execute("UPDATE organize_confirmations SET payload_json=json_set("
                        "payload_json,'$._confirmation_batch',?) WHERE token=?", ("b" * 16, token))
            return cancel(token, **kwargs)

        monkeypatch.setattr(repository, "cancel_organize_confirmation", move_before_cas)
        result = (await effects.execute_confirmed(preview.effect_plan.plan_id, context=context)).outcome.public_content
        assert result["status"] == "partial"
        assert [(item["confirmation_id"], item["status"]) for item in result["data"]["items"]] == [
            ("moved", "rejected"), ("stable", "skipped"),
        ]
        assert row_for("moved")["status"] == "pending"
        assert row_for("stable")["status"] == "cancelled"

    asyncio.run(scenario())


def test_large_batch_preview_fits_and_receipt_keeps_every_result(database):
    async def scenario():
        tokens = [f"{i:032x}" for i in range(400)]
        for index, token in enumerate(tokens):
            add_group(token, title=f"第{index}部" + "测试长标题" * 30)
        store = SQLiteKernelStore()
        effects = effect_executor(store)
        context = await context_for(store)
        preview = await effects.prepare(METHOD, {"batch_id": BATCH}, context=context)
        plan = preview.effect_plan
        assert plan is not None
        data = plan.preview["data"]
        assert data["count"] == data["total"] == 400
        assert len(data["sample_changes"]) == 20
        assert len(json.dumps(plan.public_dict(), ensure_ascii=False).encode()) < 24 * 1024
        receipt = (await effects.execute_confirmed(plan.plan_id, context=context)).outcome.public_content
        assert receipt["status"] == "completed"
        result = await SessionService(effects, context).result(receipt["result_handle"], "/data/items")
        assert {item["confirmation_id"] for item in result["data"] if item["resolution"] == "skipped"} == set(tokens)
        assert len(result["data"]) == 400

    asyncio.run(scenario())


def test_transient_payload_read_cannot_change_terminal_notification_or_log_target(database, monkeypatch):
    from app.modules.organize_confirmation_batches import skip_confirmations

    add_group("one")
    original = row_for("one")
    snapshot = repository.organize_confirmation_skip_snapshot(original)
    get_confirmation = repository.get_organize_confirmation
    reads = 0

    def transient_read(token):
        nonlocal reads
        reads += 1
        if reads == 2:
            with db.get_conn() as conn:
                conn.execute("UPDATE organize_confirmations SET payload_json=json_set("
                    "payload_json,'$.files[0].file_id','wrong-file') WHERE token=?", (token,))
            transient = get_confirmation(token)
            with db.get_conn() as conn:
                conn.execute("UPDATE organize_confirmations SET payload_json=? WHERE token=?",
                             (original["payload_json"], token))
            return transient
        return get_confirmation(token)

    monkeypatch.setattr(repository, "get_organize_confirmation", transient_read)
    result = skip_confirmations(["one"], expected_skip_snapshots={"one": snapshot})
    assert (result["skipped"], result["failed"]) == (0, 1)
    assert reads == 2
    assert dict(row_for("one")) == dict(original)


def test_unbound_read_and_no_selection_leave_behavior_unchanged(database):
    add_group("one")
    with sdk.call_owner(OWNER, user_reply_context={"text": "普通引用"}):
        assert sdk.activity.organize_confirmations(batch_id=BATCH)["total"] == 1
    with pytest.raises(ValueError, match="EffectExecutor"):
        sdk.activity.skip_organize_confirmations(["one"])

    async def scenario():
        store = SQLiteKernelStore()
        effects = effect_executor(store)
        context = await context_for(store)
        with pytest.raises(ToolPipelineError, match="明确指定"):
            await effects.prepare(METHOD, {}, context=context)
        assert row_for("one")["status"] == "pending"

    asyncio.run(scenario())


def test_committed_groups_keep_their_actual_resolution_if_notification_fails(database, monkeypatch):
    from app.modules import organize_confirmations
    from app.modules.organize_confirmation_batches import skip_confirmations

    logs = {token: add_group(token, terminal=(token == "skip"), log=True) for token in ("skip", "defer")}
    with db.get_conn() as conn:
        conn.execute("UPDATE organize_confirmations SET payload_json=json_remove("
                     "payload_json,'$._notification_suppressed')")
    snapshots = {token: repository.organize_confirmation_skip_snapshot(row_for(token)) for token in logs}
    send = Mock(side_effect=OSError("notification outbox is temporarily unavailable"))
    monkeypatch.setattr(organize_confirmations, "_dispatch_due_confirmation_delivery", send)
    result = skip_confirmations(list(logs), expected_skip_snapshots=snapshots)
    assert (result["skipped"], result["failed"], send.call_count) == (2, 0, 2)
    for item in result["items"]:
        token = item["confirmation_id"]
        assert item["resolution"] == json.loads(row_for(token)["result_json"])["resolution"]
        log_id = logs[token]
        assert log_id is not None
        log = db.get_organize_log(log_id)
        assert log is not None and log["status"] == "skipped"


def test_verified_detail_scopes_write_and_live_view_changes_block_it(database, monkeypatch):
    from app.modules.activity_confirmation_skip import (
        bound_organize_batch,
        prepare_skip,
    )
    from app.repositories import telegram_notifications

    add_group("one", chat="-100")
    add_group("two", chat="-100")
    add_group("foreign", chat="-200")
    binding = {"chat_id": "-100", "message_id": 220, "thread_id": 42, "batch_id": BATCH,
               "page": 2, "detail_token": "one"}
    route = {"chat_id": "-100", "message_thread_id": 42}
    current_view = {"batch_id": BATCH, "page": 2, "detail_token": "one"}
    lookup = Mock(return_value=current_view)
    monkeypatch.setattr(telegram_notifications, "get_delivered_confirmation_batch_view", lookup)
    verified = bound_organize_batch({"organize_batch": binding}, route, for_write=True)
    scope, resources = prepare_skip(None, batch_id="", chat_id="-100", binding=verified)
    assert list(scope["snapshots"]) == ["one"] and resources[0]["confirmation_id"] == "one"
    with pytest.raises(ValueError, match="单个"):
        prepare_skip(["two"], batch_id=BATCH, chat_id="-100", binding=verified)
    with pytest.raises(ValueError, match="当前引用"):
        prepare_skip(None, batch_id="b" * 16, chat_id="-100", binding=verified)
    with sdk.call_owner(OWNER, delivery_route=route, user_reply_context={"organize_batch": binding}):
        result = sdk.activity.organize_confirmations()
        assert result["total"] == 1 and result["items"][0]["confirmation_id"] == "one"
        with pytest.raises(ValueError, match="单个"):
            sdk.activity.organize_confirmations(confirmation_ids=["two"])
    current_view["detail_token"] = ""
    with pytest.raises(ValueError, match="写入范围"):
        bound_organize_batch({"organize_batch": binding}, route, for_write=True)
    with pytest.raises(ValueError, match="写入范围"):
        bound_organize_batch({"organize_batch": {**binding, "detail_token": None}}, route, for_write=True)


def test_shared_choice_read_obeys_replied_batch_and_detail_scope(monkeypatch):
    route = {"chat_id": "-100", "message_thread_id": 42}
    binding = {"chat_id": "-100", "message_id": 220, "thread_id": 42, "batch_id": BATCH, "detail_token": ""}
    view = {"batch_id": BATCH, "detail_token": ""}
    monkeypatch.setattr("app.repositories.telegram_notifications.get_delivered_confirmation_batch_view",
                        Mock(return_value=view))
    grouped = Mock(return_value=[])
    monkeypatch.setattr("app.modules.organize_confirmation_batches.shared_choice_groups", grouped)
    assert sdk.METHOD_EFFECTS["activity.organize_choice_groups"] == "read"
    with sdk.call_owner(OWNER, delivery_route=route, user_reply_context={"organize_batch": binding}):
        result = sdk.activity.organize_choice_groups(["one", "two"])
        assert result == {"groups": [], "grouped_count": 0, "ungrouped_ids": ["one", "two"]}
        grouped.assert_called_once_with(["one", "two"], batch_id=BATCH, chat_id="-100")
        view["batch_id"] = "changed"
        with pytest.raises(ValueError, match="已变更"):
            sdk.activity.organize_choice_groups(["one", "two"])
    binding["detail_token"] = "one"
    view.update(batch_id=BATCH, detail_token="one")
    with sdk.call_owner(OWNER, delivery_route=route, user_reply_context={"organize_batch": binding}):
        with pytest.raises(ValueError, match="单个"):
            sdk.activity.organize_choice_groups(["one", "two"])
        with pytest.raises(ValueError):
            sdk.activity.organize_choice_groups([])
    assert grouped.call_count == 1
