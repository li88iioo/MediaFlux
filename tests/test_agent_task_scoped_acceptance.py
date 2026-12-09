"""Scoped acceptance must verify the host call, its epoch and actual DTO."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.agent.kernel.bootstrap import build_tool_catalog
from app.agent.kernel.task_evidence import effect_observation, fingerprint, normalized_arguments
from app.agent.kernel.task_state import (
    observation_patch, proposal, read_observations, reduce_task, task_projection,
)


def apply(task, patch):
    return reduce_task(task, patch, owner="test", session_id="scope")


def command(task, operation, *, user_source="核验指定文件", **value):
    return proposal({"operation": operation, **value}, SimpleNamespace(
        request_id="request", user_source=user_source, current_task=task), catalog=build_tool_catalog())


def create(acceptance):
    return apply(None, command(None, "create", source="核验指定文件", root_goal="核验指定文件",
        constraints=[], obligations=[{"id": "files", "description": "真实文件验收", "required": True,
                                     "acceptance": acceptance}]))


def test_scoped_read_reports_the_method_and_expected_parameter_on_mismatch():
    with pytest.raises(ValueError, match=r"cloud\.info\(file_id"):
        create({"kind": "scoped_read", "method": "cloud.info",
                "arguments": {"id": "123"}, "expected": []})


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
    sampled = observed(task, "cloud.info", {"file_id": "ep1"}, right)
    ready = task_projection(sampled)["ready_read_evidence"]
    assert ready == {"files": sampled["verified_facts"][-1]["evidence_id"]}
    newer = observed(sampled, "cloud.info", {"file_id": "ep1"}, wrong)
    assert task_projection(newer)["ready_read_evidence"] == {}
    public = task_projection(apply(sampled, command(sampled, "checkpoint", evidence_ids=[],
                                                    blockers=[], read_evidence=ready)))
    assert public["ready_read_evidence"] == {}
    assert public["status"] == "complete" and public["remaining_obligation_ids"] == []
    assert public["verification_scope"] == "scoped_contracts"
    assert public["declared_checks_verified"] is True and public["goal_verified"] is False


def test_download_titles_do_not_verify_the_requested_location_organize_or_visibility():
    goal = "逐单核对片名、当前目录、整理归档和媒体库可见性，证据不足就写未知。"
    orders = ((7301, "雾轨气象站"), (7302, "纸潮观测所"))
    obligations = [{
        "id": str(identifier), "description": f"核对下载单 #{identifier} 的目录、归档与在库证据", "required": True,
        "acceptance": {"kind": "scoped_read", "method": "activity.timeline",
                       "arguments": {"kind": "download", "identifier": identifier},
                       "expected": [{"path": "/data/title", "equals": title}]},
    } for identifier, title in orders]
    task = apply(None, command(None, "create", user_source=goal, source=goal, root_goal=goal,
                               constraints=[], obligations=obligations))
    evidence = {}
    for identifier, title in orders:
        task = observed(task, "activity.timeline", {"kind": "download", "identifier": identifier},
                        {"ok": True, "data": {"title": title, "freshness": "persisted_snapshot"}})
        evidence[str(identifier)] = task["verified_facts"][-1]["evidence_id"]
    task = apply(task, command(task, "checkpoint", evidence_ids=[], blockers=[], read_evidence=evidence))
    public = task_projection(task)
    assert public["status"] == "complete" and public["remaining_obligation_ids"] == []
    assert public["goal_verified"] is False
    assert public["declared_checks_verified"] is True
    assert all(item["state"] == "verified" and item["evidence_ids"] == [evidence[item["id"]]]
               and [c["path"] for c in item["acceptance"]["expected"]] == ["/data/title"]
               for item in public["obligations"])


def test_checkpoint_requires_the_evidence_for_all_declared_read_conditions():
    args = {"file_id": "ep1", "include_path": True}
    task = create({"kind": "scoped_read", "method": "cloud.info", "arguments": args, "expected": [
        {"path": "/item/name", "equals": "good.mkv"}, {"path": "/item/path", "equals": "/库/good.mkv"},
    ]})
    task = observed(task, "cloud.info", args, {"ok": True, "item": {"name": "good.mkv"}})
    with pytest.raises(ValueError, match="actual READ evidence"):
        complete(task)
    partial = task_projection(apply(task, command(task, "checkpoint", evidence_ids=[], blockers=[])))
    assert partial["status"] == "partial" and partial["remaining_obligation_ids"] == ["files"]
    assert partial["declared_checks_verified"] is False
    public = task_projection(complete(observed(task, "cloud.info", args,
        {"ok": True, "item": {"name": "good.mkv", "path": "/库/good.mkv"}})))
    assert public["declared_checks_verified"] is True


def test_historical_empty_scoped_read_keeps_its_receipt_without_verifying_conditions():
    args = {"file_id": "ep1"}
    value = {"ok": True, "item": {"name": "good.mkv"}}
    task = complete(observed(create({"kind": "scoped_read", "method": "cloud.info", "arguments": args,
                                    "expected": [{"path": "/item/name", "equals": "good.mkv"}]}),
                             "cloud.info", args, value))
    # Older hosts accepted empty expected and signed the proof for the matched query alone.
    obligation = task["obligations"][0]
    obligation["acceptance"]["expected"] = []
    task["verified_facts"][0]["proofs"] = [fingerprint(obligation["acceptance"])]
    public = task_projection(task)
    assert public["status"] == "complete" and public["obligations"][0]["evidence_ids"] == obligation["evidence_ids"]
    assert public["verification_scope"] == "receipt_only"
    assert public["declared_checks_verified"] is False and public["goal_verified"] is False
    task = complete(task)
    assert task["status"] == "complete"

    task["status"] = "partial"
    task["obligations"][0].update(state="pending", evidence_ids=[])
    with pytest.raises(ValueError, match="revise_task"):
        complete(task)
    fresh = observed(task, "cloud.info", args, value)
    assert fresh["verified_facts"][-1]["proofs"] == []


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
    from app.agent.kernel.task_evidence import legacy_effect_input_digest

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
    {"kind": "scoped_read", "method": "cloud.info", "arguments": {"file_id": "ep1"}, "expected": []},
    {"kind": "scoped_read", "method": "cloud.info", "arguments": {"file_id": "ep1"},
     "expected": [{"path": "/item", "equals": {"fake": "proof"}}]},
])
def test_contract_rejects_unknown_write_or_unbounded_expected(acceptance):
    with pytest.raises(ValueError):
        create(acceptance)
