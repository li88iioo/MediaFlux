"""Single signed-session task: strict proposals, exact CAS and evidence reduction.

Task declarations are data, never write authorization or a second execution loop.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, overload

from app.sdk import METHOD_EFFECTS

from .capabilities import ToolCatalog
from .task_evidence import READ_KINDS, SCOPED_KINDS, compact_contract, fingerprint, query_key, read_proofs, validate_contract
from .task_validation import _array, _evidence_id, _object, _text

COMPONENTS = frozenset({"tmdb", "qbittorrent"})
IDENTITY = ("task_id", "epoch", "revision")
_TASK_BYTES = 16 * 1024
_TASK_WITH_READS_BYTES = 32 * 1024
# 历史TaskPatch的字段合同继续由同一领域校验维护。
_OPERATION_FIELDS = {
    "create": ("source", "root_goal", "constraints", "obligations"),
    "checkpoint": ("evidence_ids", "blockers"),
    "revise": ("source", "root_goal", "constraints", "obligations"),
    "cancel": ("source",),
    "stage": ("stage_id", "stages", "cursor"),
    "material": ("key", "evidence_id", "stage_id"),
}


def classify_public_task(task: Any = None) -> str:
    """Classify only the public consumer shape, not evidence or authorization."""
    if task is None:
        return "untracked"
    if not isinstance(task, dict):
        return "unknown"

    def text(value: Any) -> bool:
        return isinstance(value, str) and bool(value)

    if (
        type(task.get("v")) is not int or task["v"] != 1
        or not text(task.get("task_id"))
        or any(type(task.get(k)) is not int or task[k] <= 0 for k in ("epoch", "revision"))
        or task.get("acceptance_scope") != "declared_obligations"
        or task.get("status") not in ("partial", "blocked", "complete", "cancelled")
        or not text(task.get("root_goal"))
    ):
        return "unknown"
    obligations = task.get("obligations")
    remaining = task.get("remaining_obligation_ids")
    blockers = task.get("blockers")
    if not isinstance(obligations, list) or not obligations:
        return "unknown"
    ids: set[str] = set()
    pending: set[str] = set()
    for item in obligations:
        if (not isinstance(item, dict) or not text(item.get("id"))
            or not text(item.get("description")) or item.get("required") is not True
            or item.get("state") not in ("pending", "blocked", "verified")):
            return "unknown"
        if item["id"] in ids:
            return "unknown"
        ids.add(item["id"])
        if item["state"] != "verified":
            pending.add(item["id"])
    if (not isinstance(remaining, list) or not all(isinstance(v, str) for v in remaining)
        or len(set(remaining)) != len(remaining) or set(remaining) != pending
        or not isinstance(blockers, list)
        or any(not isinstance(b, dict) or not text(b.get("text")) for b in blockers)):
        return "unknown"
    if task["status"] == "complete" and (remaining or blockers):
        return "unknown"
    return task["status"]


class TaskConflict(ValueError):
    pass


def identity(task: dict | None) -> dict | None:
    return {key: task[key] for key in IDENTITY} if task else None


def validate_proposal(value: dict) -> dict:
    value = deepcopy(value)
    operation = value.get("operation")
    if operation not in _OPERATION_FIELDS:
        raise ValueError("invalid task operation")
    optional = {"read_evidence"} if operation == "checkpoint" else set()
    _object(value, {"operation", *_OPERATION_FIELDS[operation], *(optional & value.keys())})
    if "source" in value:
        _text(value["source"], 2048, field="source")
    if operation in {"create", "revise"}:
        _text(value["root_goal"], 2048, field="root_goal")
        for constraint in _array(value["constraints"], 8):
            _text(constraint, field="constraints[]")
        obligations = _array(value["obligations"], 16, 1)
        ids = []
        for obligation in obligations:
            _object(obligation, {"id", "description", "required", "acceptance"})
            ids.append(_text(obligation["id"], 64, field="obligations[].id"))
            _text(obligation["description"], field="obligations[].description")
            if obligation["required"] is not True:
                raise ValueError("all M1 obligations must be required")
            acceptance = obligation["acceptance"]
            if type(acceptance) is not dict:
                raise ValueError("invalid acceptance")
            kind = _text(acceptance.get("kind"), 64, field="obligations[].acceptance.kind")
            if kind == "observed_component":
                _object(acceptance, {"kind", "component"})
                if acceptance["component"] not in COMPONENTS:
                    raise ValueError("unsupported component verifier")
            elif kind in SCOPED_KINDS:
                obligation["acceptance"] = validate_contract(acceptance)
            else:
                _object(acceptance, {"kind", "criterion"})
                _text(acceptance["criterion"], field="obligations[].acceptance.criterion")
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate obligation id")
    if operation == "checkpoint":
        links = value.get("read_evidence", {})
        if type(links) is not dict or len(links) > 16:
            raise ValueError("invalid read evidence links")
        for obligation_id, evidence_id in links.items():
            _text(obligation_id, 64)
            _evidence_id(evidence_id)
        for evidence in _array(value["evidence_ids"], 32):
            _evidence_id(evidence)
        for blocker in _array(value["blockers"], 16):
            _text(blocker)
    if operation in {"stage", "material"}:
        from .task_workflow import validate_workflow
        validate_workflow(operation, value)
    return deepcopy(value)


@dataclass(frozen=True, slots=True)
class TaskPatch:
    expected: dict | None
    operation: str
    payload: dict
    source_request_id: str
    source: str
    new_id: str = ""
    source_kind: str = "current_user"
    effect_digests: dict[str, str] = field(default_factory=dict)


def proposal(arguments: dict, context: Any, *, catalog: ToolCatalog | None = None) -> TaskPatch:
    args = validate_proposal(arguments)
    _text(context.request_id, 64)
    source = args.get("source", "")
    if source and source not in context.user_source:
        history = getattr(context, "user_history", ()) if args["operation"] == "create" else ()
        if not any(source in text for text in history):
            raise ValueError("task source must be a verbatim substring of the admitted user message (or verified history for create); copy a phrase without a prefix")
    digests = {}
    for item in args.get("obligations", []):
        acceptance = item["acceptance"]
        if acceptance["kind"] == "effect_completed":
            if catalog is None or not catalog.has(acceptance["method"]):
                raise ValueError("task requires an available write tool")
            tool = catalog.get(acceptance["method"])
            digests[item["id"]] = fingerprint(tool.validated_arguments(deepcopy(acceptance["arguments"])))
    return TaskPatch(
        identity(context.current_task),
        args["operation"],
        args,
        context.request_id,
        source,
        secrets.token_urlsafe(18),
        "current_user" if source in context.user_source else "historical_user_quote",
        effect_digests=digests,
    )


def _read_source(tool: str) -> bool:
    return not tool.startswith(("agent.", "session.")) and METHOD_EFFECTS.get(tool, "read") == "read"


def tracks_read(task: dict | None, tool: str) -> bool:
    return bool(task and task["status"] not in {"complete", "cancelled"}
                and _read_source(tool) and (task.get("workflow") or any(
                    o["acceptance"]["kind"] in READ_KINDS and o["state"] != "verified"
                    for o in task["obligations"])))


def configuration_observations(value: Mapping[str, Any] | None, arguments: dict) -> dict:
    """SDK读回执沿用原配置凭证合同；配置不完整也是有效观察。"""
    selected = ({arguments["component"]} if "component" in arguments else COMPONENTS) & COMPONENTS
    observations: dict[str, dict | None] = {component: None for component in sorted(selected)}
    if not value or not isinstance(value.get("data"), dict):
        return observations
    data = value["data"]
    if data.get("probe_mode") != "configuration_only" or data.get("network_accessed") is not False:
        return observations
    if "component" in arguments:
        if value.get("ok") is not True or value.get("status") != data.get("status") or data.get("component") not in selected:
            return observations
        candidates = [data]
    else:
        if value.get("status") not in {"healthy", "degraded", "attention"} or not isinstance(data.get("components"), list):
            return observations
        candidates = [{**item, "component": item.get("name")} for item in data["components"] if isinstance(item, dict)]
    for item in candidates:
        component = item.get("component")
        if (isinstance(component, str) and component in selected and item.get("status") in {"ready", "incomplete", "not_configured"}
                and type(item.get("enabled")) is bool):
            observations[component] = {"component": component, "status": item["status"], "enabled": item["enabled"],
                "probe_mode": "configuration_only", "network_accessed": False}
    return observations


def read_observations(task: dict | None, tool: str, arguments: dict, result: Mapping[str, Any] | None) -> dict:
    """记录实际成功READ回执，不要求模型提前编写调用，也不将探索失败变成整项任务的永久阻塞。"""
    configuration = configuration_observations(result, arguments) if tool in {"diagnostics.configuration", "diagnostics.component"} else {}
    if not tracks_read(task, tool) or not result or result.get("ok") is not True:
        return configuration
    from app.agent.public_safety import sanitize_public_text
    from app.agent.public_view import public_result_state
    assert task is not None
    scoped = bool(task.get("workflow")) or any(item["acceptance"]["kind"] in {"scoped_read", "file_manifest"} for item in task["obligations"])
    successful = (str(result.get("status", "success")).strip().casefold() in {
            "ok", "success", "completed", "healthy", "ready", "found", "not_found", "empty"}
            and public_result_state(result) == "success")
    if not successful and not scoped:
        return configuration
    key = query_key(tool, arguments)
    return {**configuration, key: {"query_key": key, "status": "success" if successful else "partial",
                  "summary": sanitize_public_text(result.get("summary") or tool, limit=240) or tool,
                  **({"proofs": read_proofs(task, tool, arguments, result)} if scoped else {})}}


def _read_key(key: str) -> bool:
    return (isinstance(key, str) and len(key) == 69 and key.startswith("read:")
            and all(c in "0123456789abcdef" for c in key[5:]))


def _effect_key(key: str) -> bool:
    return (isinstance(key, str) and len(key) == 71 and key.startswith("effect:")
            and all(c in "0123456789abcdef" for c in key[7:]))


def _fact_key(fact: dict) -> str:
    return fact["component"] if fact["verifier_version"] == "configuration-v1" else fact["query_key"]


def _matches(fact: dict, acceptance: dict, task: dict | None = None) -> bool:
    if acceptance["kind"] == "observed_component":
        return fact["verifier_version"] == "configuration-v1" and fact["component"] == acceptance["component"]
    if acceptance["kind"] == "observed_read":
        return fact["verifier_version"] in {"read-v1", "read-v2"} and fact["status"] == "success"
    if acceptance["kind"] in SCOPED_KINDS:
        if acceptance["kind"] != "effect_completed":
            snapshot = fact.get("snapshot") or {}
            if (not task or snapshot.get("superseded")
                    or snapshot.get("generation", 0) != task.get("material_generation", 0)):
                return False
            # 旧回执可能仍由 observed_read 引用，不能据此绕过同一查询的新结果。
            latest = next((item for item in reversed(task["verified_facts"])
                           if item.get("query_key") == fact.get("query_key")), None)
            if latest is None or latest["evidence_id"] != fact["evidence_id"]:
                return False
        version = "effect-v1" if acceptance["kind"] == "effect_completed" else "read-v2"
        return fact["verifier_version"] == version and fingerprint(acceptance) in fact["proofs"]
    return False


def pending_reads(task: dict) -> tuple[dict[str, str], list[dict]]:
    """分开可关联证据与未满足条件。只投影 ID，同一查询的参数沿用原声明。"""
    if task["status"] not in {"partial", "blocked"}:
        return {}, []
    latest = {f["query_key"]: f for f in task["verified_facts"] if f["verifier_version"] == "read-v2"}
    workflow = task.get("workflow") or {}
    stage = next((s for s in workflow.get("stages", []) if s["id"] == workflow["current_stage"]), None)
    ready: dict[str, str] = {}
    groups: dict[str, dict] = {}
    for obligation in task["obligations"]:
        acceptance = obligation["acceptance"]
        if (obligation["state"] == "verified" or acceptance["kind"] not in {"scoped_read", "file_manifest"}
                or acceptance.get("expected") == []):
            continue
        key = query_key(acceptance["method"], acceptance["arguments"])
        fact = latest.get(key)
        if fact and _matches(fact, acceptance, task):
            ready[obligation["id"]] = fact["evidence_id"]
            continue
        if stage and obligation["id"] not in stage["obligation_ids"]:
            continue
        snapshot = (fact or {}).get("snapshot") or {}
        observed = (fact is not None and not snapshot.get("superseded")
                    and snapshot.get("generation", 0) == task.get("material_generation", 0))
        group = groups.setdefault(key, {"state": "unmet" if observed else "unread", "obligation_ids": []})
        group["obligation_ids"].append(obligation["id"])
    return ready, list(groups.values())


def observation_patch(
    task: dict | None,
    *,
    owner: str,
    session_id: str,
    tool: str,
    call_id: str,
    observations: dict[str, dict | None] | None,
) -> TaskPatch | None:
    if not task or task["status"] in {"complete", "cancelled"} or not observations:
        return None
    facts = {}
    for component, fact in observations.items():
        configuration = component in COMPONENTS
        effect = _effect_key(component)
        if not configuration and not effect and (not _read_key(component) or not tracks_read(task, tool)):
            continue
        selector = "component" if configuration else "query_key"
        facts[component] = None if fact is None else {
            **fact,
            "evidence_id": secrets.token_urlsafe(18),
            "task_id": task["task_id"], "epoch": task["epoch"],
            "tool": tool, "call_id": call_id,
            "verifier_version": ("configuration-v1" if configuration else "effect-v1" if effect
                                 else "read-v2" if "proofs" in fact else "read-v1"), "observed_at": time.time(),
            "scope": {"owner": owner, "session_id": session_id, "task_id": task["task_id"],
                      "epoch": task["epoch"], selector: component},
        }
    return TaskPatch(identity(task), "observe", {"observations": facts}, "", "") if facts else None


def valid_fact(fact: dict, task: dict, *, owner: str, session_id: str) -> bool:
    if type(fact) is not dict or fact.get("verifier_version") not in {"configuration-v1", "read-v1", "read-v2", "effect-v1"}:
        return False
    configuration = fact["verifier_version"] == "configuration-v1"
    selector = "component" if configuration else "query_key"
    keys = {selector, "status", "evidence_id", "task_id", "epoch", "tool", "call_id",
            "verifier_version", "observed_at", "scope"}
    keys |= {"enabled", "probe_mode", "network_accessed"} if configuration else {"summary"}
    if fact["verifier_version"] in {"read-v2", "effect-v1"}:
        keys.add("proofs")
    if fact["verifier_version"] == "effect-v1":
        keys.add("plan_id")
    if fact["verifier_version"] == "read-v2" and "snapshot" in fact:
        keys.add("snapshot")
    if set(fact) != keys:
        return False
    for key in ("evidence_id", "task_id", "tool", "call_id", "verifier_version"):
        if type(fact[key]) is not str or not 1 <= len(fact[key]) <= 64:
            return False
    if configuration:
        valid_payload = (fact["component"] in COMPONENTS
                         and fact["status"] in {"ready", "incomplete", "not_configured"}
                         and type(fact["enabled"]) is bool and fact["network_accessed"] is False
                         and fact["probe_mode"] == "configuration_only")
    else:
        effect = fact["verifier_version"] == "effect-v1"
        valid_payload = ((_effect_key(fact["query_key"]) if effect else _read_key(fact["query_key"]))
                         and fact["status"] in ({"success", "partial"} if fact["verifier_version"] == "read-v2" else {"success"})
                         and (METHOD_EFFECTS.get(fact["tool"]) == "write" if effect else _read_source(fact["tool"]))
                         and type(fact["summary"]) is str and 0 < len(fact["summary"]) <= 240)
        if effect:
            valid_payload = valid_payload and type(fact["plan_id"]) is str and 0 < len(fact["plan_id"]) <= 128
        if "proofs" in keys:
            valid_payload = (valid_payload and type(fact["proofs"]) is list and len(fact["proofs"]) <= 16
                             and all(type(value) is str and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
                                     for value in fact["proofs"]))
        if "snapshot" in keys:
            snapshot = fact["snapshot"]
            valid_payload = (valid_payload and type(snapshot) is dict
                and set(snapshot) - {"superseded"} == {"handle", "digest", "complete", "expires_at", "generation"}
                and ("superseded" not in snapshot or snapshot["superseded"] is True)
                and type(snapshot["handle"]) is str and snapshot["handle"].startswith("ref_") and len(snapshot["handle"]) <= 200
                and type(snapshot["digest"]) is str and len(snapshot["digest"]) == 64
                and all(c in "0123456789abcdef" for c in snapshot["digest"])
                and type(snapshot["complete"]) is bool and type(snapshot["expires_at"]) in (int, float)
                and 0 < snapshot["expires_at"] < float("inf")
                and type(snapshot["generation"]) is int and snapshot["generation"] >= 0)
    return (valid_payload and type(fact["observed_at"]) in (float, int)
            and type(fact["epoch"]) is int and fact["epoch"] == task["epoch"]
            and fact["task_id"] == task["task_id"]
            and fact["scope"] == {"owner": owner, "session_id": session_id,
                                  "task_id": task["task_id"], "epoch": task["epoch"],
                                  selector: fact[selector]})


def _task_size(task: dict) -> int:
    return len(json.dumps(task, ensure_ascii=False, separators=(",", ":")).encode())


def can_store_task_read(task: dict) -> bool:
    # 业务请求前为一条完整回执、最多 16 项证明及检查点关联预留空间。
    return _task_size(task) <= _TASK_WITH_READS_BYTES - 4096


def _trim_task(task: dict) -> None:
    """先回收探索回执。额外空间只留给声明过的读取，未满足条件的观测同样不能反复查询。"""
    from .task_workflow import material_evidence

    facts = task["verified_facts"]
    size = _task_size(task)
    if size <= _TASK_BYTES and len(facts) <= 32:
        return

    linked = {eid for o in task["obligations"] for eid in o["evidence_ids"]} | material_evidence(task)
    declared = {o["id"]: query_key(o["acceptance"]["method"], o["acceptance"]["arguments"])
                for o in task["obligations"] if o["acceptance"]["kind"] in {"scoped_read", "file_manifest"}}
    reads = {f["evidence_id"] for f in facts if f["verifier_version"] == "read-v2"
             and f["query_key"] in declared.values() and not (f.get("snapshot") or {}).get("superseded")
             and (f.get("snapshot") or {}).get("generation", 0) == task.get("material_generation", 0)}
    ready, _ = pending_reads(task)
    useful = set(ready.values()) | {f["evidence_id"] for f in facts if f["verifier_version"] == "effect-v1" and f["proofs"]}
    protected = linked | useful | reads
    while len(facts) > 32 or size > _TASK_BYTES:
        if (len(facts) <= 32 and size <= _TASK_WITH_READS_BYTES and reads
                and all(f["evidence_id"] in protected for f in facts)):
            base = {
                **task,
                "verified_facts": [f for f in facts if f["evidence_id"] not in reads],
                "obligations": [{**o, "evidence_ids": []} if o["id"] in declared else o for o in task["obligations"]],
            }
            if _task_size(base) <= _TASK_BYTES:
                break
        oldest = min((f for f in facts if f["evidence_id"] not in linked),
                     key=lambda f: f["evidence_id"] in useful, default=None)
        if oldest is None:
            raise ValueError("task capacity exceeded")
        query = oldest.get("query_key")
        if query:
            observations = [fact for fact in facts if fact.get("query_key") == query]
            if observations[-1] is oldest:
                # 新观测即使被淘汰，也不能恢复其之前已经失效的结果快照。
                digest = (oldest.get("snapshot") or {}).get("digest")
                for prior in observations[:-1]:
                    # 即使没有快照，历史回执也不得在最新观测离开队列后重新提供范围证明。
                    if prior["verifier_version"] == "read-v2":
                        prior["proofs"] = []
                    if (snapshot := prior.get("snapshot")) and snapshot["digest"] != digest:
                        snapshot["superseded"] = True
        facts.remove(oldest)
        size = _task_size(task)


def reduce_task(
    current: dict | None, patch: TaskPatch, *, owner: str, session_id: str
) -> dict:
    if identity(current) != patch.expected:
        raise TaskConflict("task revision changed")
    operation, args = patch.operation, patch.payload
    checkpoint_evidence: dict[str, str] = {}
    read_links: dict[str, str] = {}
    if operation == "create":
        if current is not None and current["status"] not in {"complete", "cancelled"}:
            raise TaskConflict("finish or cancel existing task before create")
        task: dict = {"v": 1, "task_id": patch.new_id, "epoch": 1, "revision": 0}
    else:
        if current is None or current["status"] == "cancelled":
            raise TaskConflict("task is not active")
        task = deepcopy(current)
    if operation in {"create", "revise"}:
        args = validate_proposal(args)
        if operation == "revise":
            task["epoch"] += 1
        task.pop("workflow", None)
        task.pop("material_generation", None)
        task.pop("material_invalidations", None)
        task.update(
            source_request_id=patch.source_request_id,
            source_quote=patch.source,
            source_kind=patch.source_kind,
            root_goal=args["root_goal"],
            constraints=deepcopy(args["constraints"]),
            verified_facts=[],
            blockers=[],
            status="partial",
            obligations=[
                {**deepcopy(o), "acceptance": compact_contract(o["acceptance"], patch.effect_digests.get(o["id"])), "state": "pending", "evidence_ids": []}
                for o in args["obligations"]
            ],
        )
    elif operation == "cancel":
        task["status"] = "cancelled"
    elif operation == "observe":
        for component, fact in args["observations"].items():
            if component not in COMPONENTS and not _read_key(component) and not _effect_key(component):
                raise ValueError("unsupported observation component")
            marker = {"origin": "query", "component": component, "epoch": task["epoch"],
                      "text": "query:" + component}
            if fact is None:
                if _read_key(component):
                    raise ValueError("failed READ is not observation evidence")
                if marker not in task["blockers"]:
                    task["blockers"].append(marker)
            else:
                if not valid_fact(fact, task, owner=owner, session_id=session_id) or _fact_key(fact) != component:
                    raise ValueError("invalid observation evidence")
                # A newer scoped observation can invalidate earlier success for
                # that exact query.  Generic legacy receipts keep their meaning.
                prior = {f["evidence_id"]: f for f in task["verified_facts"]}
                workflow = task.get("workflow")
                if workflow and any(material["query_key"] == component and material["snapshot_digest"] !=
                                    (fact.get("snapshot") or {}).get("digest") for material in workflow["materials"]):
                    workflow["cursor"] = {}
                for obligation in task["obligations"]:
                    if obligation["acceptance"]["kind"] in {"scoped_read", "file_manifest"} and any(
                        prior.get(eid, {}).get("query_key") == component for eid in obligation["evidence_ids"]
                    ):
                        obligation["evidence_ids"] = []
                        if workflow:
                            stage = next((s for s in workflow["stages"] if obligation["id"] in s["obligation_ids"]), None)
                            if stage:
                                workflow["current_stage"] = stage["id"]
                            workflow["cursor"] = {}
                task["verified_facts"].append(deepcopy(fact))
                task["blockers"] = [b for b in task["blockers"] if not (
                    b["origin"] == "query" and b["component"] == component and b["epoch"] == task["epoch"])]
    elif operation == "checkpoint":
        validate_proposal(args)
        facts = {f["evidence_id"]: f for f in task["verified_facts"]}
        read_links = args.get("read_evidence", {})
        obligations = {o["id"]: o for o in task["obligations"]}
        for oid, evidence_id in read_links.items():
            obligation = obligations.get(oid)
            if obligation is None or obligation["acceptance"]["kind"] not in READ_KINDS | SCOPED_KINDS:
                raise ValueError("read evidence must name a declared observation obligation")
            acceptance = obligation["acceptance"]
            if (acceptance["kind"] == "scoped_read" and not acceptance["expected"]
                    and evidence_id not in obligation["evidence_ids"]):
                raise ValueError("scoped_read has no expected result checks. Use session.revise_task to declare them.")
        for evidence_id in {*args["evidence_ids"], *read_links.values()}:
            fact = facts.get(evidence_id)
            if not fact or not valid_fact(
                fact, task, owner=owner, session_id=session_id
            ):
                raise ValueError("invalid evidence scope")
        checkpoint_evidence = {
            fact["component"]: fact["evidence_id"]
            for fact in task["verified_facts"]
            if fact["verifier_version"] == "configuration-v1" and fact["evidence_id"] in args["evidence_ids"]
        }
        task["blockers"] = [
            b for b in task["blockers"] if b["origin"] == "query"
        ] + [{"origin": "reported", "text": text} for text in args["blockers"]]
    elif operation in {"stage", "material"}:
        from .task_workflow import reduce_workflow
        reduce_workflow(task, operation, args)
    elif operation == "invalidate_materials":
        marker = _text(args.get("receipt_key"), 128)
        prior = task.setdefault("material_invalidations", [])
        if marker not in prior:
            prior.append(marker)
            del prior[:-16]
            task["material_generation"] = task.get("material_generation", 0) + 1
            if task.get("workflow"):
                task["workflow"]["cursor"] = {}
            for obligation in task["obligations"]:
                if obligation["acceptance"]["kind"] in {"scoped_read", "file_manifest"}:
                    obligation["evidence_ids"] = []
    else:
        raise ValueError("invalid patch")
    if task["status"] != "cancelled":
        facts = {f["evidence_id"]: f for f in task["verified_facts"]}
        for obligation in task["obligations"]:
            for evidence_id in obligation["evidence_ids"]:
                fact = facts.get(evidence_id)
                if (
                    not fact
                    or not valid_fact(fact, task, owner=owner, session_id=session_id)
                    or not _matches(fact, obligation["acceptance"], task)
                ):
                    raise ValueError("invalid linked evidence")
            if evidence_id := read_links.get(obligation["id"]):
                if not _matches(facts[evidence_id], obligation["acceptance"], task):
                    raise ValueError(f"{obligation['id']}: read obligation requires actual READ evidence "
                                     "matching the declared method, arguments and result checks")
                obligation["evidence_ids"] = [evidence_id]
            # 先完整校验旧关联，再按登记顺序规范化；不能自动关联新观察。
            existing = set(obligation["evidence_ids"])
            obligation["evidence_ids"] = [eid for eid in facts if eid in existing][-1:]
            if obligation["acceptance"]["kind"] == "observed_component":
                evidence_id = checkpoint_evidence.get(obligation["acceptance"]["component"])
                if evidence_id:
                    obligation["evidence_ids"] = [evidence_id]
            obligation["state"] = (
                "blocked"
                if obligation["acceptance"]["kind"] not in {"observed_component", "observed_read"} | SCOPED_KINDS
                else "verified"
                if obligation["evidence_ids"]
                else "pending"
            )
        task["status"] = (
            "blocked"
            if task["blockers"]
            or any(o["state"] == "blocked" for o in task["obligations"])
            else "complete"
            if all(o["state"] == "verified" for o in task["obligations"])
            else "partial"
        )
        if workflow := task.get("workflow"):
            pending = {o["id"] for o in task["obligations"] if o["state"] != "verified"}
            current_stage = next((s for s in workflow["stages"] if s["id"] == workflow["current_stage"]), None)
            if current_stage and not pending.intersection(current_stage["obligation_ids"]):
                following = next((s for s in workflow["stages"] if pending.intersection(s["obligation_ids"])), None)
                if following:
                    workflow["current_stage"] = following["id"]
                workflow["cursor"] = {}
        # 状态快照不是审计日志：保留所有义务引用和每个组件最新登记的观察。
        from .task_workflow import material_evidence
        linked = {eid for o in task["obligations"] for eid in o["evidence_ids"]} | material_evidence(task)
        latest = {_fact_key(f): f["evidence_id"] for f in task["verified_facts"]}
        task["verified_facts"] = [
            f for f in task["verified_facts"]
            if f["evidence_id"] in linked or f["evidence_id"] == latest[_fact_key(f)]
        ]
    task["revision"] += 1
    _array(task["blockers"], 16)
    _trim_task(task)
    return task


@overload
def task_projection(task: None, *, material_availability: dict[str, bool] | None = None) -> None: ...


@overload
def task_projection(task: Mapping, *, material_availability: dict[str, bool] | None = None) -> dict: ...


def task_projection(task: Mapping | None, *, material_availability: dict[str, bool] | None = None) -> dict | None:
    if task is None:
        return None
    result = deepcopy(dict(task))
    for fact in result["verified_facts"]:
        fact.pop("scope", None)
        fact.pop("call_id", None)
    result["acceptance_scope"] = "declared_obligations"
    acceptances = [o["acceptance"] for o in result["obligations"]]
    scoped = all(a["kind"] in SCOPED_KINDS | {"observed_component"}
                 and (a["kind"] != "scoped_read" or a["expected"]) for a in acceptances)
    result["verification_scope"] = "scoped_contracts" if scoped else "receipt_only"
    result["declared_checks_verified"] = result["status"] == "complete" and scoped
    # Arbitrary JSON pointers certify only the declared fields, independent of the goal text.
    result["goal_verified"] = result["declared_checks_verified"] and not any(
        a["kind"] == "scoped_read" for a in acceptances)
    if "workflow" in result:
        from .task_workflow import project_workflow
        result["workflow"] = project_workflow(dict(task), availability=material_availability)
    result["remaining_obligation_ids"] = [
        o["id"] for o in result["obligations"] if o["state"] != "verified"
    ]
    result["ready_read_evidence"], result["pending_read_groups"] = pending_reads(result)
    linked = {eid for o in result["obligations"] for eid in o["evidence_ids"]}
    result["unassociated_evidence_ids"] = [
        f["evidence_id"]
        for f in result["verified_facts"]
        if f["evidence_id"] not in linked
    ]
    return result
