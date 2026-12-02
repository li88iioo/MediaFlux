"""Scoped acceptance must verify the host call, its epoch and actual DTO."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.agent.kernel.bootstrap import build_tool_catalog
from app.agent.kernel.task_evidence import effect_observation, normalized_arguments
from app.agent.kernel.task_state import (
    observation_patch, proposal, read_observations, reduce_task, task_projection,
)


def apply(task, patch):
    return reduce_task(task, patch, owner="test", session_id="scope")


def command(task, operation, **value):
    return proposal({"operation": operation, **value}, SimpleNamespace(
        request_id="request", user_source="核验指定文件", current_task=task), catalog=build_tool_catalog())


def create(acceptance):
    return apply(None, command(None, "create", source="核验指定文件", root_goal="核验指定文件",
        constraints=[], obligations=[{"id": "files", "description": "真实文件验收", "required": True,
                                     "acceptance": acceptance}]))


def observed(task, method, args, result):
    patch = observation_patch(task, owner="test", session_id="scope", tool=method, call_id="call",
        observations=read_observations(task, method, normalized_arguments(method, args), result))
    return apply(task, patch) if patch else task


def complete(task):
    return apply(task, command(task, "checkpoint", evidence_ids=[], blockers=[],
                              read_evidence={"files": task["verified_facts"][-1]["evidence_id"]}))


def manifest():
    return {"kind": "file_manifest", "method": "cloud.list", "arguments": {"parent_id": "season"},
            "files": [{"file_id": "ep1", "name": "Kiva - S01E01.mkv", "parent_id": "season"}], "exact": True}


def result():
    return {"ok": True, "status": "success", "items": deepcopy(manifest()["files"]),
            "has_more": False, "offset": 0, "scan_complete": True}


def test_manifest_real_unrelated_read_cannot_complete_and_correct_read_can():
    task = create(manifest())
    task = observed(task, "cloud.list", {"parent_id": "other"}, result())
    with pytest.raises(ValueError, match="actual READ evidence"):
        complete(task)
    task = observed(task, "cloud.info", {"file_id": "ep1"},
                    {"ok": True, "status": "success", "item": result()["items"][0]})
    with pytest.raises(ValueError, match="actual READ evidence"):
        complete(task)
    task = complete(observed(task, "cloud.list", {"parent_id": "season"}, result()))
    assert task["status"] == "complete"
    assert task_projection(task)["goal_verified"] is True


@pytest.mark.parametrize("change", [
    {"partial": True}, {"truncated": True}, {"has_more": True}, {"next_offset": 1},
    {"offset": 1}, {"scan_complete": False}, {"items": []},
    {"items": [{"file_id": "ep1", "name": "Wrong.mkv", "parent_id": "season"}]},
    {"items": [{"file_id": "ep1", "name": "Kiva - S01E01.mkv", "parent_id": "other"}]},
    {"items": result()["items"] * 2},
])
def test_manifest_incomplete_or_wrong_files_are_not_goal_evidence(change):
    task = observed(create(manifest()), "cloud.list", {"parent_id": "season"}, {**result(), **change})
    if task["verified_facts"]:
        with pytest.raises(ValueError):
            complete(task)
    assert task_projection(task)["goal_verified"] is False


def test_scoped_read_checks_json_pointer_and_normalizes_defaults():
    acceptance = {"kind": "scoped_read", "method": "cloud.info", "arguments": {"file_id": "ep1"},
                  "expected": [{"path": "/item/name", "equals": "good.mkv"}]}
    task = create(acceptance)
    assert task["obligations"][0]["acceptance"]["arguments"]["include_path"] is False
    wrong = {"ok": True, "status": "success", "item": {"name": "bad.mkv"}}
    with pytest.raises(ValueError):
        complete(observed(task, "cloud.info", {"file_id": "ep1"}, wrong))
    right = {"ok": True, "status": "success", "item": {"name": "good.mkv"}}
    assert complete(observed(task, "cloud.info", {"file_id": "ep1"}, right))["status"] == "complete"


def test_legacy_read_remains_readable_but_is_receipt_only():
    task = create({"kind": "observed_read", "criterion": "全部改名已完成"})
    task = complete(observed(task, "cloud.list", {"parent_id": "other"}, result()))
    public = task_projection(task)
    assert public["status"] == "complete"
    assert public["verification_scope"] == "receipt_only" and public["goal_verified"] is False


def test_effect_requires_frozen_task_epoch_and_successful_receipt():
    args = {"operations": [{"op": "rename", "file_id": "ep1", "new_name": "Good.mkv"}]}
    task = create({"kind": "effect_completed", "method": "cloud.change", "arguments": args})
    plan = SimpleNamespace(plan_id="plan", tool_name="cloud.change", metadata={
        "task_identity": {"task_id": task["task_id"], "epoch": task["epoch"]},
        "confirmation_input": normalized_arguments("cloud.change", args, effect="write")})
    for status in ("accepted", "pending", "submitted", "partial", "unknown"):
        assert not effect_observation(task, plan, {"ok": True, "status": status})
    success = {"ok": True, "status": "completed"}
    original = deepcopy(plan.metadata)
    plan.metadata["task_identity"]["epoch"] += 1
    assert not effect_observation(task, plan, success)
    plan.metadata = original
    observations = effect_observation(task, plan, success)
    assert observations
    task = apply(task, observation_patch(task, owner="test", session_id="scope", tool="cloud.change",
                                        call_id="real-effect", observations=observations))
    assert task_projection(complete(task))["goal_verified"] is True


@pytest.mark.parametrize(("method", "declared", "submitted", "other"), [
    ("strm.retry_failures", {"ids": [1, 2]}, {"ids": [2, 1, 2]}, {"ids": [1]}),
    ("resources.configure_sites", {"site_ids": ["nyaa"]}, {"site_ids": ["nyaa"], "enable_search": None},
     {"site_ids": ["nyaa"], "enable_search": True}),
    ("watchlist.add", {"provider": " TMDB ", "media_type": " TV ", "external_id": "42"},
     {"provider": "tmdb", "media_type": "tv", "external_id": "42"},
     {"provider": "tmdb", "media_type": "tv", "external_id": "43"}),
])
def test_effect_contract_and_real_tool_share_domain_input(method, declared, submitted, other):
    task = create({"kind": "effect_completed", "method": method, "arguments": declared})
    tool = build_tool_catalog().get(method)
    receipt = {"ok": True, "status": "completed"}
    plan = SimpleNamespace(tool_name=method, plan_id="plan", metadata={
        "task_identity": {"task_id": task["task_id"], "epoch": task["epoch"]},
        "confirmation_input": tool.validated_arguments(submitted),
    })
    assert effect_observation(task, plan, receipt)
    plan.metadata["confirmation_input"] = tool.validated_arguments(other)
    assert not effect_observation(task, plan, receipt)


def test_existing_sdk_digest_contract_can_complete_after_upgrade():
    from app.agent.kernel.task_evidence import fingerprint, legacy_effect_input_digest

    method = "strm.retry_failures"
    original = {"ids": [2, 1, 2]}
    canonical = {"ids": [1, 2]}
    task = create({"kind": "effect_completed", "method": method, "arguments": original})
    contract = task["obligations"][0]["acceptance"]
    contract.update(binding_source="host_normalized_sdk_arguments", arguments_digest=fingerprint(original))
    plan = SimpleNamespace(tool_name=method, plan_id="plan", metadata={
        "task_identity": {"task_id": task["task_id"], "epoch": task["epoch"]},
        "task_input_digest": legacy_effect_input_digest(task, method, original),
        "confirmation_input": canonical,
    })
    assert effect_observation(task, plan, {"ok": True, "status": "completed"})
    contract["arguments_digest"] = fingerprint(canonical)
    assert effect_observation(task, plan, {"ok": True, "status": "completed"})


@pytest.mark.parametrize("acceptance", [
    {"kind": "scoped_read", "method": "cloud.change", "arguments": {}, "expected": []},
    {"kind": "scoped_read", "method": "invented.read", "arguments": {}, "expected": []},
    {"kind": "scoped_read", "method": "cloud.info", "arguments": {"id": "wrong"}, "expected": []},
    {"kind": "scoped_read", "method": "cloud.info", "arguments": {"file_id": "ep1"},
     "expected": [{"path": "/item", "equals": {"fake": "proof"}}]},
])
def test_contract_rejects_unknown_write_or_unbounded_expected(acceptance):
    with pytest.raises(ValueError):
        create(acceptance)
