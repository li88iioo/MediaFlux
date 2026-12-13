"""Bounded task acceptance contracts over host-observed SDK calls.

Free text describes a goal; it is never interpreted as a verifier.  These
contracts compare an actual call and its complete DTO, not a model summary.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import math
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from app.sdk import METHODS, METHOD_EFFECTS
from app.sensitive_data import contains_sensitive_credential

SCOPED_KINDS = frozenset({"scoped_read", "file_manifest", "effect_completed"})
READ_KINDS = frozenset({"observed_read", "scoped_read", "file_manifest"})


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def query_key(method: str, arguments: dict) -> str:
    return "read:" + fingerprint([method, arguments])


def normalized_arguments(method: str, arguments: Any, *, effect: str = "read") -> dict:
    if (not isinstance(method, str) or method not in METHODS or METHOD_EFFECTS.get(method) != effect
            or method.startswith(("session.", "skills.")) or type(arguments) is not dict):
        raise ValueError("task contract requires a declared SDK method and arguments")
    signature = inspect.signature(METHODS[method])
    try:
        bound = signature.bind(**arguments)
    except TypeError as exc:
        raise ValueError(f"invalid task query arguments: expected {method}{signature}") from exc
    try:
        bound.apply_defaults()
        result = {key: value for key, value in bound.arguments.items() if value is not Ellipsis}
        encoded = canonical(result)
    except (ValueError, TypeError) as exc:
        raise ValueError("invalid task query arguments") from exc
    if len(encoded.encode()) > (256 * 1024 if effect == "write" else 12 * 1024) or contains_sensitive_credential(encoded):
        raise ValueError("task query scope is too large or contains credentials")
    return result


def legacy_effect_input_digest(task: dict | None, method: str, arguments: dict) -> str | None:
    """Older persisted obligations only have the pre-validation SDK digest."""
    if not task or not any(o["acceptance"].get("method") == method and
                           o["acceptance"].get("binding_source") == "host_normalized_sdk_arguments" for o in task["obligations"]):
        return None
    try:
        return fingerprint(normalized_arguments(method, arguments, effect="write"))
    except ValueError:
        # Host-only inputs can be valid for execution without representing an SDK obligation.
        return None


def compact_contract(acceptance: dict, validated_digest: str | None) -> dict:
    """Only called after proposal validation; input digests are never accepted."""
    if acceptance["kind"] != "effect_completed":
        return deepcopy(acceptance)
    if not validated_digest:
        raise ValueError("missing validated write contract")
    return {"kind": "effect_completed", "method": acceptance["method"],
            "arguments_digest": validated_digest,
            "binding_source": "host_validated_tool_arguments"}


def _text(value: Any, maximum: int) -> bool:
    return (type(value) is str and 0 < len(value) <= maximum
            and not contains_sensitive_credential(value)
            and not any(ord(c) < 32 or ord(c) == 127 for c in value))


def validate_contract(value: dict) -> dict:
    kind = value.get("kind")
    if kind not in SCOPED_KINDS:
        raise ValueError("unknown scoped acceptance")
    keys = {"kind", "method", "arguments"}
    keys |= {"files", "exact"} if kind == "file_manifest" else {"expected"} if kind == "scoped_read" else set()
    if set(value) != keys:
        raise ValueError("invalid scoped acceptance fields")
    result = deepcopy(value)
    result["arguments"] = normalized_arguments(value["method"], value["arguments"],
                                               effect="write" if kind == "effect_completed" else "read")
    if kind == "scoped_read":
        conditions = value["expected"]
        if type(conditions) is not list or not 1 <= len(conditions) <= 16:
            raise ValueError("scoped_read expected must contain 1 to 16 JSON Pointer result checks")
        for check in conditions:
            if (type(check) is not dict or set(check) not in ({"path", "equals"}, {"path", "count"})
                    or not isinstance(check.get("path"), str) or len(check["path"]) > 256
                    or check["path"] and not check["path"].startswith("/")
                    or re.search(r"~(?![01])", check["path"])):
                raise ValueError("expected uses JSON Pointer and either equals or count")
            if "count" in check:
                if type(check["count"]) is not int or not 0 <= check["count"] <= 100_000:
                    raise ValueError("invalid expected count")
            elif not (check["equals"] is None or type(check["equals"]) in (bool, int)
                      or type(check["equals"]) is float and math.isfinite(check["equals"])
                      or _text(check["equals"], 512) or check["equals"] == ""):
                raise ValueError("expected equals must be a bounded JSON scalar")
    if kind == "file_manifest":
        if value["method"] not in {"cloud.list", "cloud.info"} or type(value["exact"]) is not bool:
            raise ValueError("file_manifest requires cloud.list/info and explicit exact flag")
        files = value["files"]
        if type(files) is not list or not 1 <= len(files) <= 100:
            raise ValueError("file_manifest requires 1 to 100 expected files")
        ids = set()
        for item in files:
            if (type(item) is not dict or not {"file_id", "name"} <= item.keys()
                    or set(item) - {"file_id", "name", "parent_id", "path"}
                    or not ({"parent_id", "path"} & item.keys())
                    or any(not _text(v, 1024 if k == "path" else 256) for k, v in item.items())
                    or item["file_id"] in ids):
                raise ValueError("expected files require unique IDs, names and parent_id or path")
            ids.add(item["file_id"])
        if value["method"] == "cloud.info" and (len(files) != 1 or
                any("path" in item for item in files) and result["arguments"].get("include_path") is not True):
            raise ValueError("cloud.info manifest requires one file and include_path for paths")
    return result


def complete_result(result: Mapping[str, Any]) -> bool:
    from app.agent.public_view import public_result_state

    if result.get("ok") is not True or public_result_state(result) != "success":
        return False
    for source in (result, result.get("data")):
        if not isinstance(source, Mapping):
            continue
        if (any(source.get(flag) is True for flag in ("partial", "truncated", "has_more"))
                or source.get("next_page") is not None or source.get("next_offset") is not None
                or source.get("scan_complete") is False or source.get("offset", 0) != 0):
            return False
    return True


def _pointer(value: Any, path: str) -> Any:
    for part in path.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, list):
            if re.fullmatch(r"0|[1-9][0-9]*", key) is None:
                raise KeyError(key)
            value = value[int(key)]
        else:
            value = value[key]
    return value


def matches_read(acceptance: dict, method: str, arguments: dict, result: Mapping[str, Any]) -> bool:
    if (acceptance.get("kind") not in {"scoped_read", "file_manifest"}
            or method != acceptance["method"] or arguments != acceptance["arguments"]
            or not complete_result(result)):
        return False
    if acceptance["kind"] == "scoped_read":
        checks = acceptance["expected"]
        if not checks:
            return False
        if method == "media.episodes":
            # 首末集号和总数无法排除中间条目冲突。先校验同一查询的完整季表，再核验声明字段。
            from app.modules.media_identity import valid_season_evidence

            if not valid_season_evidence(arguments, result):
                return False
        try:
            for check in checks:
                actual = _pointer(result, check["path"])
                if "count" in check:
                    if not isinstance(actual, (list, dict)) or len(actual) != check["count"]:
                        return False
                elif type(actual) is not type(check["equals"]) or actual != check["equals"]:
                    return False
        except (KeyError, IndexError, TypeError, ValueError):
            return False
        return True
    body = result.get("data", result)
    if not isinstance(body, Mapping):
        return False
    rows = body.get("items") if method == "cloud.list" else [body.get("item")]
    if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
        return False
    actual = {item.get("file_id"): item for item in rows}
    if len(actual) != len(rows) or None in actual:
        return False
    expected = acceptance["files"]
    return ((not acceptance["exact"] or set(actual) == {item["file_id"] for item in expected})
            and all(all(actual.get(item["file_id"], {}).get(key) == value for key, value in item.items())
                    for item in expected))


def read_proofs(task: dict, method: str, arguments: dict, result: Mapping[str, Any]) -> list[str]:
    return [fingerprint(item["acceptance"]) for item in task["obligations"]
            if matches_read(item["acceptance"], method, arguments, result)]


def effect_observation(task: dict | None, plan: Any, result: Mapping[str, Any]) -> dict:
    """Only receives the executor's frozen plan and actual terminal receipt."""
    if not task or not plan or task["status"] in {"complete", "cancelled"} or not complete_result(result):
        return {}
    origin = plan.metadata.get("task_identity") or {}
    if (origin.get("task_id"), origin.get("epoch")) != (task["task_id"], task["epoch"]):
        return {}
    arguments = plan.metadata.get("confirmation_input")
    if not isinstance(arguments, dict):
        return {}
    digest = fingerprint(arguments)
    allowed = {"host_validated_tool_arguments": {digest},
               "host_normalized_sdk_arguments": {digest, plan.metadata.get("task_input_digest")}}
    proofs = [fingerprint(item["acceptance"]) for item in task["obligations"]
              if item["acceptance"]["kind"] == "effect_completed"
              and item["acceptance"]["method"] == plan.tool_name
              and item["acceptance"]["arguments_digest"] in allowed.get(item["acceptance"].get("binding_source"), set())]
    if not proofs:
        return {}
    key = "effect:" + fingerprint([plan.plan_id, plan.tool_name, arguments])
    return {key: {"query_key": key, "status": "success", "summary": "冻结计划已取得成功终态",
                  "proofs": proofs, "plan_id": plan.plan_id}}
