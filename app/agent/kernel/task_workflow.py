"""Small phase/cursor and material index inside the existing signed task.

Materials point to existing result snapshots.  They are neither another
workflow executor nor a cache that silently substitutes for a live query.
"""
from __future__ import annotations

import json
import sqlite3
import time
from copy import deepcopy
from typing import Any

from .references import ReferenceError, ResultSnapshotReader
from .task_evidence import canonical, complete_result, fingerprint
from .task_validation import _array, _evidence_id, _object, _text

SNAPSHOT_STORAGE_ERRORS = (ValueError, TypeError, OSError, sqlite3.Error)


def validate_workflow(operation: str, value: dict) -> None:
    if operation == "stage":
        _object(value, {"operation", "stage_id", "stages", "cursor"})
        _text(value["stage_id"], 64)
        if value["stages"] is not None:
            ids = []
            for stage in _array(value["stages"], 8, 1):
                _object(stage, {"id", "description", "obligation_ids"})
                ids.append(_text(stage["id"], 64))
                _text(stage["description"], 256)
                for oid in _array(stage["obligation_ids"], 16, 1):
                    _text(oid, 64)
            if len(ids) != len(set(ids)):
                raise ValueError("duplicate stage ID")
        cursor = value["cursor"]
        if cursor is not None:
            if type(cursor) is not dict or len(canonical(cursor).encode()) > 1024:
                raise ValueError("cursor must be a bounded JSON object")
            _text(canonical(cursor), 1024)
    elif operation == "material":
        _object(value, {"operation", "key", "evidence_id", "stage_id"})
        _text(value["key"], 64)
        _evidence_id(value["evidence_id"])
        if value["stage_id"]:
            _text(value["stage_id"], 64)
    else:
        raise ValueError("unknown task workflow operation")


def reduce_workflow(task: dict, operation: str, value: dict) -> None:
    validate_workflow(operation, value)
    if task["status"] not in {"partial", "blocked"}:
        raise ValueError("workflow requires an unfinished task")
    workflow = task.setdefault("workflow", {"stages": [], "current_stage": "", "cursor": {}, "materials": []})
    if operation == "stage":
        stages = value["stages"]
        if stages is not None:
            declared = {item["id"] for item in task["obligations"]}
            if any(set(stage["obligation_ids"]) - declared for stage in stages):
                raise ValueError("stage names an undeclared obligation")
            if workflow["stages"] and workflow["stages"] != stages:
                raise ValueError("revise_task is required to replace declared stages")
            workflow["stages"] = deepcopy(stages)
        if value["stage_id"] not in {stage["id"] for stage in workflow["stages"]}:
            raise ValueError("stage must be declared first")
        if workflow["current_stage"] != value["stage_id"]:
            workflow["cursor"] = {}
        workflow["current_stage"] = value["stage_id"]
        if value["cursor"] is not None:
            workflow["cursor"] = deepcopy(value["cursor"])
    else:
        stage = value["stage_id"] or workflow["current_stage"]
        if stage and stage not in {item["id"] for item in workflow["stages"]}:
            raise ValueError("material stage is not declared")
        fact = next((item for item in task["verified_facts"] if item["evidence_id"] == value["evidence_id"]), None)
        snapshot = fact.get("snapshot") if fact else None
        if (not fact or not snapshot or fact.get("verifier_version") != "read-v2"
                or snapshot["complete"] is not True or snapshot["expires_at"] <= time.time()
                or snapshot.get("generation", 0) != task.get("material_generation", 0)):
            raise ValueError("material requires a complete unexpired host result snapshot")
        latest = next(item for item in reversed(task["verified_facts"]) if item.get("query_key") == fact["query_key"])
        if snapshot.get("superseded") or latest.get("snapshot", {}).get("digest") != snapshot["digest"]:
            raise ValueError("material was superseded by a newer query snapshot")
        item = {"key": value["key"], "evidence_id": fact["evidence_id"], "query_key": fact["query_key"],
                "method": fact["tool"], "stage_id": stage, "result_handle": snapshot["handle"],
                "snapshot_digest": snapshot["digest"], "observed_at": fact["observed_at"],
                "expires_at": snapshot["expires_at"]}
        previous = next((old for old in workflow["materials"] if old["key"] == item["key"]), None)
        if previous and (previous["query_key"], previous["snapshot_digest"]) != (item["query_key"], item["snapshot_digest"]):
            workflow["cursor"] = {}
        materials = [old for old in workflow["materials"] if old["key"] != item["key"]]
        if len(materials) >= 12:
            raise ValueError("task supports at most 12 indexed materials")
        workflow["materials"] = [*materials, item]


def material_evidence(task: dict) -> set[str]:
    return {item["evidence_id"] for item in (project_workflow(task) or {}).get("materials", [])
            if item["status"] == "unchecked"}


def project_workflow(task: dict, *, availability: dict[str, bool] | None = None) -> dict | None:
    if "workflow" not in task:
        return None
    result = deepcopy(task["workflow"])
    obligations = {item["id"]: item for item in task["obligations"]}
    for stage in result["stages"]:
        stage["remaining_obligation_ids"] = [oid for oid in stage["obligation_ids"] if obligations[oid]["state"] != "verified"]
        stage["state"] = ("verified" if not stage["remaining_obligation_ids"] else
                          "active" if stage["id"] == result["current_stage"] else "pending")
    facts_by_id = {item["evidence_id"]: item for item in task["verified_facts"]}
    latest = {item.get("query_key"): item for item in task["verified_facts"] if item.get("query_key")}
    for material in result["materials"]:
        snapshot = latest.get(material["query_key"], {}).get("snapshot") or {}
        source = (facts_by_id.get(material["evidence_id"], {}).get("snapshot") or {})
        source_generation = source.get("generation", 0)
        status = ("write_invalidated" if source_generation != task.get("material_generation", 0)
                  else "superseded" if not source or source.get("superseded") or snapshot.get("digest") != material["snapshot_digest"]
                  else "expired" if material["expires_at"] <= time.time()
                  else "unavailable" if availability is not None and not availability.get(material["key"], False)
                  else "available" if availability is not None else "unchecked")
        material["status"] = status
        material["reusable"] = status == "available"
    result["cursor_trust"] = "model_checkpoint_not_evidence"
    return result


async def material_availability(task: dict, refs: Any, *, owner: str, session_id: str) -> dict[str, bool]:
    """Resolve the existing manifest and parts; never query a business service."""
    result = {}
    reader = ResultSnapshotReader(refs)
    for material in (project_workflow(task) or {}).get("materials", []):
        available = False
        if material["status"] == "unchecked":
            try:
                manifest = await refs.resolve(material["result_handle"], owner=owner, session_id=session_id, expected_kind="tool_result")
                body, _ = await reader.read(material["result_handle"], manifest, owner=owner, session_id=session_id)
                available = fingerprint(body) == material["snapshot_digest"]
            except (ReferenceError, ValueError, TypeError, KeyError):
                pass
        result[material["key"]] = available
    return result


async def attach_snapshot(observations: dict, *, executor: Any, context: Any, result: Any) -> dict:
    """Called only for a host SDK/pipeline return, before model output exists."""
    if not any(isinstance(fact, dict) and "proofs" in fact for fact in observations.values()):
        return observations
    from .projection import _model_safe

    try:
        safe = _model_safe(result)
        encoded = json.dumps(safe, ensure_ascii=False, allow_nan=False)
        handle = await executor.save_result(encoded, context)
        deadline = await executor.reference_store.deadline(handle, owner=context.owner, session_id=context.session_id,
                                                           expected_kind="tool_result")
    except SNAPSHOT_STORAGE_ERRORS as exc:
        from app.logger import get_logger
        get_logger(__name__).warning("Agent 读取已完成，证据快照保存失败 type=%s", type(exc).__name__)
        # 保留读取回执。缺少快照时不能提供范围证明，也不能复用同一查询的旧材料。
        return {key: {**fact, "proofs": [], "summary": "读取完成，证据快照未保存"}
                if isinstance(fact, dict) and "proofs" in fact else fact for key, fact in observations.items()}
    snapshot = {"handle": handle, "digest": fingerprint(safe), "complete": complete_result(result),
                "expires_at": time.time() + max(0, deadline - time.monotonic()),
                "generation": (context.current_task or {}).get("material_generation", 0)}
    return {key: {**fact, "snapshot": snapshot} if isinstance(fact, dict) and "proofs" in fact else fact
            for key, fact in observations.items()}
