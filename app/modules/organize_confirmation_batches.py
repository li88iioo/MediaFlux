"""Web、Telegram 和 SDK 共用的逐项审阅；执行仍由原确认队列负责。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator, Mapping

from app import database as db
from app.agent import feature_gate
from app.logger import get_logger
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.modules import organize_confirmations as confirmations
from app.modules.organize import Organizer, OrganizeRules, organize_rules_snapshot_changes
from app.modules.organize_identity import (
    _confirmation_tmdb_scope, _normalize_media_identity, _usable_filename_identity_hint,
)
from app.modules.scraper import MatchResult, extract_recognition_context, parse_release_position
from app.modules.special_media import is_special_media_name, is_special_path
from app.sensitive_data import redact_sensitive_text

MAX_SELECTION = 1000
logger = get_logger(__name__)


def _tokens(values: object) -> list[str]:
    if (not isinstance(values, list) or not 1 <= len(values) <= MAX_SELECTION
            or any(not isinstance(value, str) or not value or len(value) > 100 for value in values)):
        raise ValueError(f"请选择 1–{MAX_SELECTION} 组待确认媒体")
    return list(dict.fromkeys(values))


def _row(token: str, chat_id: str | None = None):
    row = organize_confirmations_repo.get_organize_confirmation(token)
    if row is None or (chat_id is not None and row["chat_id"] != chat_id):
        raise ValueError("确认操作不存在或已失效")
    return row


def _candidate_view(candidate: dict, index: int) -> dict:
    result = {key: candidate.get(key, "") for key in (
        "title", "year", "provider", "external_id", "tmdb_id", "media_type",
    )}
    metadata = candidate.get("metadata") or {}
    result["evidence"] = {key: metadata[key] for key in (
        "number", "release_date", "actors", "maker", "label", "series",
    ) if key in metadata}
    result["index"] = index
    return result


def _execution_view(result: dict) -> dict | None:
    """投影已保存的执行回执；缺失字段保持未知，不把队列结束解释为全部成功。"""
    execution = {key: result[key] for key in (
        "total", "moved", "renamed", "rename_failed", "metadata_moved", "skipped",
        "failed", "need_confirm", "conflict", "stopped", "scan_complete",
        "audit_failures", "resolution",
        "duplicate_recycled", "duplicate_cleanup_failed",
        "source_dir_cleanup_failed", "empty_dir_cleanup_failed",
    ) if key in result}
    if "media_items" in result:
        execution["media_items"] = [{key: item[key] for key in (
            "title", "year", "media_type", "tmdb_id", "provider", "external_id",
            "season", "episode", "category", "filename", "size",
        ) if key in item} for item in result["media_items"]]
    for key in ("scan_errors", "warnings", "skip_reasons", "confirmations", "empty_dir_cleanup_reasons"):
        if key in result:
            execution[key] = [redact_sensitive_text(reason) for reason in result[key]]
    return execution or None


def _review_resolution_view(review: dict) -> dict:
    resolution = review.get("resolution")
    if not isinstance(resolution, dict):
        return {}
    states = {"verified", "unresolved", "conflict", "unavailable", "pending", "not_applicable"}
    result = {key: resolution[key] for key in ("identity", "position")
              if isinstance(resolution.get(key), str) and resolution[key] in states}
    missing = resolution.get("missing_evidence")
    if isinstance(missing, list):
        result["missing_evidence"] = list(dict.fromkeys(
            code for code in missing if isinstance(code, str) and re.fullmatch(r"[a-z0-9_]{1,80}", code)
        ))[:8]
    return result


def _view(row) -> dict:
    payload = confirmations.decode_row(row)
    review = confirmations.decode_json_object(row["review_result_json"])
    result = confirmations.decode_json_object(row["result_json"])
    candidates = [_candidate_view(candidate, index) for index, candidate in enumerate(payload.get("candidates") or [])]
    for evidence in review.get("evidence") or []:
        index = evidence.get("candidate_index")
        if type(index) is int and 0 <= index < len(candidates):
            candidates[index]["evidence"] = {key: evidence[key] for key in (
                "number", "release_date", "year", "actors", "actors_truncated", "maker", "label", "director", "series", "source_provider",
                "external_id", "source_number_matches", "frozen_identity_matches",
            ) if key in evidence}
    index = review.get("candidate_index")
    try:
        bound_index, handoff_error = organize_confirmations_repo.confirmation_retry(row, payload)
    except ValueError:
        bound_index = -1  # 损坏的历史票据仍可查看，且不展示无法提交的候选。
        handoff_error = ""
    if bound_index is not None:
        candidates = [candidate for candidate in candidates if candidate["index"] == bound_index]
    suggestion = None
    if row["review_status"] == "approved" and type(index) is int and any(candidate["index"] == index for candidate in candidates):
        suggestion = {key: review.get(key, "") for key in (
            "candidate_index", "summary", "reason_code", "confidence",
        )}
        suggestion["source"] = review.get("source") or "agent"
        suggestion["summary"] = redact_sensitive_text(suggestion["summary"])
    status = "expired" if row["status"] == "pending" and row["expires_at"] <= db.now() else row["status"]
    retry = review.get("retry") if isinstance(review.get("retry"), dict) else {}
    retry_at = retry.get("next_attempt_at") if status == "pending" and row["review_status"] == "pending" else ""
    retry_at = retry_at if isinstance(retry_at, str) else ""
    waiting_phase = {"daily_budget": "daily_budget_wait", "continuation": "continuation_wait"}.get(str(retry.get("kind") or ""), "retry_wait")
    review_phase = waiting_phase if retry_at and retry_at > db.now() else row["review_status"]
    return {
        "confirmation_id": row["token"], "task_id": row["organize_task_id"],
        "batch_id": str(payload.get("_confirmation_batch") or ""),
        "source": row["source_name"], "directory": row["directory_path"],
        "identity": payload.get("identity") or row["directory_path"],
        "reason": payload.get("reason") or "", "status": status,
        "expires_at": row["expires_at"], "candidates": candidates,
        "can_discover_candidates": status == "pending" and organize_confirmations_repo.can_discover_candidates(payload),
        "files": [{key: file.get(key) for key in ("file_id", "name", "size", "season", "episode")}
                  for file in confirmations.confirmation_files(payload)],
        "review_status": row["review_status"], "suggestion": suggestion,
        "review_only": payload.get("review_only") is True,
        "review_phase": review_phase, "review_retry_at": retry_at,
        "review_attempts": row["review_attempts"],
        "review_resolution": _review_resolution_view(review),
        "review_summary": redact_sensitive_text(review.get("summary") or review.get("reason_code") or ""),
        "selected_index": row["selected_index"],
        "error": redact_sensitive_text(row["error"] or (handoff_error if status == "pending" else "")),
        "execution": _execution_view(result), "completed_at": row["completed_at"],
        "downstream": result.get("_downstream") or {},
        "downstream_run_id": result.get("_downstream_run_id") or 0,
    }


def list_confirmations(
    *, batch_id: str = "", task_id: str = "", source: str = "", reason: str = "",
    q: str = "", status: str = "pending", confirmation_ids: list[str] | None = None,
    page: int = 1, page_size: int = 20, chat_id: str | None = None,
    include_correction_logs: bool = False,
) -> dict:
    if not isinstance(status, str) or status not in {"all", "pending", "queued", "running", "completed", "failed", "expired", "cancelled"}:
        raise ValueError("确认状态无效")
    if any(not isinstance(value, str) or len(value) > 500 for value in (batch_id, task_id, source, reason, q)):
        raise ValueError("筛选参数无效")
    if type(page) is not int or page < 1 or type(page_size) is not int or not 1 <= page_size <= MAX_SELECTION:
        raise ValueError("分页参数无效")
    if type(include_correction_logs) is not bool:
        raise ValueError("include_correction_logs 必须是布尔值")
    result = organize_confirmations_repo.query_organize_confirmations(
        batch_id=batch_id, task_id=task_id, source=source, reason=reason,
        keyword=q, status=status, tokens=_tokens(confirmation_ids) if confirmation_ids is not None else None,
        chat_id=chat_id, page=page, page_size=page_size, selection_limit=MAX_SELECTION,
        include_correction_logs=include_correction_logs,
    )
    return {
        "items": [{**_view(row), "log_ids": result["log_ids"].get(row["token"], [])}
                  for row in result["rows"]],
        "confirmation_ids": result["tokens"], "total": result["total"],
        "page": page, "pages": (result["total"] + page_size - 1) // page_size,
        "counts": result["counts"],
        "selection_truncated": result["total"] > len(result["tokens"]),
        "review_enabled": feature_gate.recognition_review_enabled(),
    }


def request_reviews(confirmation_ids: list[str], *, chat_id: str | None = None) -> dict:
    values = _tokens(confirmation_ids)
    if not feature_gate.recognition_review_enabled():
        raise ValueError("请先在 Agent 设置中启用识别复核并配置模型；也可直接逐项选择候选")
    result = organize_confirmations_repo.request_organize_confirmation_reviews(values, chat_id=chat_id)
    confirmations.wake_recognition_review_dispatcher()
    return result


def skip_confirmations(
    confirmation_ids: list[str], *, chat_id: str | None = None,
    expected_skip_snapshots: Mapping[str, str] | None = None,
    expected_logs: Mapping[str, list[int]] | None = None,
) -> dict:
    """逐组结束待确认，文件保持原位，与 Telegram 每组的终止按钮一致。

    按确认组记录沿用原“跳过此组”或“暂不处理”动作；失效的组单独报告，不影响其余各组。
    """
    results = []
    for token in _tokens(confirmation_ids):
        try:
            row = _row(token, chat_id)
            if row["status"] != "pending":
                raise ValueError("该组已不在待确认状态")
            snapshot = None
            if expected_skip_snapshots is not None:
                snapshot = expected_skip_snapshots.get(token)
                if snapshot is None:
                    raise ValueError("该确认组不在原确认范围")
                organize_confirmations_repo.require_organize_confirmation_skip_snapshot(row, snapshot)
            payload = confirmations.decode_row(row)
            if confirmations.confirmation_kind(payload) != "guangya":
                raise ValueError("当前批量审阅仅支持光鸭整理，本地任务请使用原确认入口")
            owner = str(row["chat_id"] or "")
            terminal_skip = bool(payload.get("allow_skip_terminal"))
            skip = confirmations.skip_confirmation if terminal_skip else confirmations.cancel_confirmation
            if expected_logs is not None:
                skip(token, chat_id=owner, expected_log_ids=expected_logs[token])
            elif snapshot is None:
                skip(token, chat_id=owner)
            else:
                skip(token, chat_id=owner, expected_skip_snapshot=snapshot)
            result = {"confirmation_id": token, "skipped": True}
            if expected_skip_snapshots is not None:
                result["resolution"] = "skipped" if terminal_skip else "deferred"
            results.append(result)
        except ValueError as exc:
            results.append({"confirmation_id": token, "skipped": False, "error": redact_sensitive_text(str(exc))})
        except Exception as exc:
            logger.warning("跳过待确认组失败 token=%s type=%s", token[:6], type(exc).__name__)
            results.append({"confirmation_id": token, "skipped": False, "error": "跳过失败，请刷新状态后重试"})
    skipped = sum(1 for item in results if item["skipped"])
    return {"items": results, "skipped": skipped, "failed": len(results) - skipped}


def skip_logs(log_ids: list[int]) -> dict:
    """按整理日志跳过所属待确认组；同组的多条日志一并结束，没有可跳过组的日志单独报告。"""
    if (not isinstance(log_ids, list) or not 1 <= len(log_ids) <= 50
            or any(type(value) is not int or value <= 0 for value in log_ids)):
        raise ValueError("请选择 1–50 条整理日志")
    tokens = organize_confirmations_repo.pending_confirmation_tokens_by_log(log_ids)
    owned_logs: dict[str, list[int]] = {}
    for log_id, token in tokens.items():
        owned_logs.setdefault(token, []).append(log_id)
    outcome = {item["confirmation_id"]: item for item in (
        skip_confirmations(list(owned_logs), expected_logs=owned_logs)["items"] if owned_logs else [])}
    results = []
    for log_id in dict.fromkeys(log_ids):
        token = tokens.get(log_id)
        item = outcome.get(token or "")
        if item is None:
            results.append({"log_id": log_id, "skipped": False, "error": "该日志没有可跳过的待确认组"})
        else:
            results.append({"log_id": log_id, "skipped": item["skipped"], **({"error": item["error"]} if "error" in item else {})})
    skipped = sum(1 for item in results if item["skipped"])
    return {"items": results, "skipped": skipped, "failed": len(results) - skipped}


def save_selection(token: str, candidate_index: int, *, chat_id: str | None = None) -> dict:
    _tokens([token])
    organize_confirmations_repo.save_organize_confirmation_selection(token, candidate_index, chat_id=chat_id)
    return {"success": True}


def _shared_identity(row, payload: dict) -> tuple | None:
    """只有同批次、同来源、同一作品身份问题可共选。不能从人工或 Agent 已选项推断授权。"""
    review = confirmations.decode_json_object(row["review_result_json"])
    resolution = review.get("resolution") or {}
    required = payload.get("evidence_requirements") or []
    if (row["review_status"] not in ("", "failed", "abstained") or row["selected_index"] is not None
            or review.get("source") == "human" or review.get("entry_mode") or review.get("episode_research_receipt")
            or not isinstance(resolution, dict) or resolution.get("identity") == "conflict" or resolution.get("missing_evidence")
            or resolution.get("position") not in (None, "verified")
            or not isinstance(required, list) or any(code not in ("work_identity", "release_year") for code in required)
            or payload.get("multipart_strategy") or organize_confirmations_repo.RETRY_SELECTED_INDEX_KEY in payload
            or organize_confirmations_repo.MANUAL_SEASON_CORRECTION_KEY in payload
            or not confirmations._ordinary_tmdb_batch(payload)):
        return None
    directory = row["directory_path"]
    if (not directory or directory != payload.get("directory") or not payload.get("source_parent_id")
            or not row["organize_task_id"] or payload.get("organize_task_id", row["organize_task_id"]) != row["organize_task_id"]
            or not row["source_name"] or row["source_name"] != payload.get("source_name")
            or not payload.get("identity") or not payload.get("reason")):
        return None
    candidates = payload["candidates"]
    choices = {}
    for candidate in candidates:
        tmdb_id = str(candidate.get("tmdb_id") or "")
        if (candidate.get("media_type") != "tv" or not re.fullmatch(r"[1-9][0-9]{0,9}", tmdb_id)
                or confirmations._candidate_external_id(candidate) != tmdb_id or tmdb_id in choices
                or not candidate.get("title")):
            return None
        choices[tmdb_id] = (candidate["title"], str(candidate.get("year") or ""))
    # 相同的 TMDB ID 也必须有一致的候选标题、年份；各组排序和分数可以不同。
    return (
        row["chat_id"], row["organize_task_id"], row["source_name"], payload["source_dir_id"],
        payload["_confirmation_batch"], directory.rstrip("/").rpartition("/")[0],
        _normalize_media_identity(payload["identity"]), payload["reason"], review.get("reason_code"),
        tuple(sorted(choices.items())), json.dumps([payload["rules"], required, resolution], sort_keys=True),
    )


def _shared_positions(payload: dict) -> tuple | None:
    """跨同级目录共享作品选择前，用各自原文件核对身份、年份和普通单集位置。"""
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        return None
    members = organize_confirmations_repo.confirmation_member_ids(payload)
    if len(members) != len(files) + len(payload.get("companions") or []):
        return None
    directory = payload["directory"]
    identity = _normalize_media_identity(payload["identity"])
    folder = extract_recognition_context("", directory)
    if (not identity or is_special_path(directory)
            or folder.folder_title and _normalize_media_identity(folder.folder_title) != identity):
        return None
    years, positions = set(), set()
    for item in files:
        name = item["name"]
        season, episode = item.get("season"), item.get("episode")
        if (not isinstance(name, str) or item.get("parent_id") != payload["source_parent_id"]
                or type(season) is not int or season < 1 or type(episode) is not int or episode < 1
                or folder.season not in (None, season)
                or (season, episode) in positions or is_special_media_name(name)
                or any(_confirmation_tmdb_scope(name, directory))
                or parse_release_position(name, file_context=True).get("episode_end") is not None
                or _normalize_media_identity(_usable_filename_identity_hint(name)) != identity):
            return None
        context = extract_recognition_context(name, directory)
        if (context.season, context.episode) != (season, episode):
            return None
        years.update(year for year in (context.filename_year, context.folder_year) if year)
        positions.add((season, episode))
    if len(years) > 1:
        return None
    return next(iter(years), ""), members, positions


def _shared_groups(tokens: list[str], *, chat_id: str | None, batch_id: str = "") -> Iterator[tuple[dict, list]]:
    rows = organize_confirmations_repo.query_organize_confirmations(
        status="pending", tokens=tokens, chat_id=chat_id, batch_id=batch_id, page_size=MAX_SELECTION,
    )["rows"]
    buckets: dict[tuple, list] = {}
    for row in rows:
        try:
            payload = confirmations.decode_row(row)
            key = _shared_identity(row, payload)
            if key is not None:
                buckets.setdefault(key, []).append((row, payload))
        except (KeyError, TypeError, ValueError):
            continue  # 不完整的历史卡保留单组审阅。
    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        by_year: dict[str, list] = {}
        for row, payload in bucket:
            try:
                evidence = _shared_positions(payload)
            except (KeyError, TypeError, ValueError):
                continue
            if evidence is not None:
                year, members, positions = evidence
                by_year.setdefault(year, []).append((row, payload, members, positions))
        for year, items in by_year.items():
            if len(items) < 2:
                continue
            first, payload, _, _ = items[0]
            candidates = sorted(({
                "tmdb_id": str(c["tmdb_id"]), "title": c["title"], "year": str(c.get("year") or ""), "media_type": "tv",
            } for c in payload["candidates"] if not year or str(c.get("year")) == year), key=lambda c: c["tmdb_id"])
            if not candidates:
                continue
            members = []
            seen_files, seen_positions = set(), set()
            for row, data, files, positions in items:
                if files & seen_files or positions & seen_positions:
                    break  # 同一文件或季集重复时，整个问题退回逐组审阅。
                seen_files.update(files)
                seen_positions.update(positions)
                indices = {str(c["tmdb_id"]): i for i, c in enumerate(data["candidates"])}
                members.append({
                    "confirmation_id": row["token"], "directory": row["directory_path"], "file_count": len(positions),
                    "candidate_indices": [indices[c["tmdb_id"]] for c in candidates],
                    "selection_snapshot": organize_confirmations_repo.organize_confirmation_selection_snapshot(row),
                })
            else:
                yield {
                    "identity": payload["identity"], "reason": payload["reason"], "source": first["source_name"],
                    "task_id": first["organize_task_id"], "batch_id": payload["_confirmation_batch"],
                    "candidates": candidates, "members": members, "file_count": len(seen_positions),
                }, items


def shared_choice_groups(
    confirmation_ids: list[str], *, chat_id: str | None = None, batch_id: str = "",
) -> list[dict]:
    """只读列出可共同选择作品的待确认组，未列出的组仍需逐项处理。"""
    return [group for group, _ in _shared_groups(_tokens(confirmation_ids), chat_id=chat_id, batch_id=batch_id)]


def shared_selection(
    confirmation_ids: list[str], confirmation_id: str, tmdb_id: str, *, digest: str | None = None, chat_id: str | None = None,
) -> dict:
    """不传摘要只预览；保存时重算成员和索引，并在写事务内逐组校验快照。"""
    tokens = _tokens(confirmation_ids)
    if confirmation_id not in tokens:
        raise ValueError("请先勾选当前媒体组")
    for group, items in _shared_groups(tokens, chat_id=chat_id):
        if not any(row["token"] == confirmation_id for row, *_ in items):
            continue
        for index, candidate in enumerate(group["candidates"]):
            if candidate["tmdb_id"] != tmdb_id:
                continue
            entries: list[tuple[str, int, str | None]] = []
            for member, (row, data, _, _) in zip(group["members"], items, strict=True):
                choice = member["candidate_indices"][index]
                confirmations.validate_confirmation_group(data, data["candidates"][choice])
                entries.append((row["token"], choice, member["selection_snapshot"]))
            scope = json.dumps([sorted(tokens), confirmation_id, tmdb_id, entries], ensure_ascii=False)
            actual = hashlib.sha256(scope.encode()).hexdigest()
            if digest is not None:
                if not digest or digest != actual:
                    raise ValueError("共同选择范围或候选已变化，请重新预览")
                organize_confirmations_repo.save_organize_confirmation_selections(entries, chat_id=chat_id)
            return {**group, "candidate": candidate, "digest": actual, "saved": digest is not None}
    raise ValueError("当前勾选范围内没有可共同选择此候选的同批次剧集，请逐组审阅")


def _choices(entries: list[dict], chat_id: str | None) -> list[tuple]:
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("批量候选参数无效")
    tokens = _tokens([entry.get("confirmation_id") for entry in entries])
    if len(tokens) != len(entries):
        raise ValueError("同一媒体组只能选择一个候选")
    result = []
    selected_members: set[str] = set()
    for entry in entries:
        row = _row(entry["confirmation_id"], chat_id)
        # 跨轮追问时按原分组快照核对；预览成功后由现有的冻结摘要接管。
        if "selection_snapshot" in entry and (
            row["status"] != "pending"
            or entry["selection_snapshot"] != organize_confirmations_repo.organize_confirmation_selection_snapshot(row)
        ):
            raise ValueError("共同选择时的候选或记录已变化，请重新核对")
        payload = confirmations.decode_row(row)
        if confirmations.confirmation_kind(payload) != "guangya":
            raise ValueError("当前批量审阅仅支持光鸭整理，本地任务请使用原确认入口")
        index = entry.get("candidate_index")
        candidates = payload.get("candidates") or []
        if type(index) is not int or not 0 <= index < len(candidates):
            raise ValueError("候选参数无效")
        retry_index, _ = organize_confirmations_repo.confirmation_retry(row, payload)
        if retry_index is not None and retry_index != index:
            raise ValueError("该重试确认已绑定其他候选")
        if row["status"] == "pending" and row["expires_at"] <= db.now():
            raise ValueError("候选已过期，请重新整理生成候选")
        if row["status"] not in {"pending", "queued", "running", "completed"}:
            raise ValueError("候选已失效或执行失败，请刷新并核对原记录")
        if row["status"] != "pending" and row["selected_index"] != index:
            raise ValueError("该媒体已选择其他候选，请刷新")
        if row["status"] != "completed":
            members = organize_confirmations_repo.confirmation_member_ids(payload)
            if selected_members & members:
                raise ValueError("所选确认组包含相同文件，请刷新后重新选择")
            selected_members.update(members)
            confirmations.validate_confirmation_group(payload, candidates[index])
        result.append((row, payload, index))
    return result


def _digest(choices: list[tuple]) -> str:
    # 建议槽（Agent 建议或人工选择）是本次确认的依据，必须冻结到认领前；
    # 认领不改写建议槽，通知位置与运行状态仍不入摘要，已入队项重复提交保持幂等。
    frozen = [{"token": row["token"], "index": index,
               "suggestion": row["review_result_json"] or "",
               "episode_research_receipt": confirmations.episode_research_receipt_from_row(row),
               "payload": {key: payload.get(key) for key in (
                   "kind", "source_dir_id", "source_parent_id", "files", "companions", "candidates", "rules",
                   "rules_snapshot", "snapshot_digest", "local_task_id", "local_task_version", "download_request_ids",
               )}} for row, payload, index in choices]
    return hashlib.sha256(json.dumps(frozen, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _episode_mappings(row, index: int) -> list[dict]:
    receipt = confirmations.episode_research_receipt_from_row(row)
    if receipt is None:
        return []
    if receipt.get("kind") == "chunked":
        from app.modules.recognition_review_cases import cached_chunked_mappings
        return cached_chunked_mappings(confirmations.decode_row(row), receipt,
                                       confirmations.decode_json_object(row["review_result_json"]), index)
    from app.modules.episode_research_service import POLICY_VERSION, proposal_receipt
    from app.repositories.episode_research import get_episode_research_cache
    stored = get_episode_research_cache(str(receipt.get("cache_key") or ""), policy_version=POLICY_VERSION)
    proposal = (stored or {}).get("payload", {}).get("proposal")
    if (receipt.get("candidate_index") != index or not stored or stored["status"] != "verified"
            or not isinstance(proposal, dict) or proposal_receipt(proposal) != receipt):
        raise ValueError("季集研究证据已变化，请重新复核或保存人工选择")
    return list(proposal["mappings"])


def preview_choices(entries: list[dict], *, chat_id: str | None = None) -> dict:
    choices = _choices(entries, chat_id)
    items = []
    # 仅使用命名器的纯函数，不为100个待确认项重新扫描云盘或拉取整部剧详情。
    organizer = Organizer(local_only=True, recognition_enabled=False)
    rules = OrganizeRules.from_config()
    try:
        for row, payload, index in choices:
            candidate = payload["candidates"][index]
            current = rules.for_source(str(payload.get("source_dir_id") or ""))
            if confirmations.confirmation_kind(payload) == "guangya" and row["status"] == "pending":
                changes = organize_rules_snapshot_changes(payload.get("rules"), current, files=payload.get("files"))
                if changes:
                    raise ValueError("整理规则已变化，请重新整理生成候选")
            match = MatchResult(
                title=str(candidate.get("title") or ""), year=str(candidate.get("year") or ""),
                provider=str(candidate.get("provider") or "tmdb"), external_id=str(candidate.get("external_id") or ""),
                tmdb_id=str(candidate.get("tmdb_id") or ""), media_type=str(candidate.get("media_type") or ""),
            )
            mappings = _episode_mappings(row, index)
            positions = {mapping["file_index"]: mapping for mapping in mappings}
            view = _view(row)
            files = [{**file, **({"season": positions[i]["target_season"], "episode": positions[i]["target_episode"]}
                                if i in positions else {})} for i, file in enumerate(view["files"])]
            targets = list(dict.fromkeys("/".join(organizer.build_media_path_parts(match, file, current)) for file in files))
            items.append({**view, "candidate": _candidate_view(candidate, index),
                          "target": "；".join(targets), "target_root_id": current.target_dir_id,
                          "episode_mappings": mappings})
    finally:
        organizer.close()
    return {"entries": [{"confirmation_id": row["token"], "candidate_index": index} for row, _payload, index in choices],
            "digest": _digest(choices), "items": items,
            "note": "预览媒体目录；分类层级及文件名由现有整理规则生成，执行前仍会核验源文件、元数据及目标冲突。"}


def submit_choices(entries: list[dict], digest: str, *, chat_id: str | None = None, actor: str = "human") -> dict:
    choices = _choices(entries, chat_id)
    if not isinstance(digest, str) or not digest or digest != _digest(choices):
        raise ValueError("预览已变化，请重新预览后确认")
    items = []
    for row, _payload, index in choices:
        try:
            execution_actor = "agent" if confirmations.episode_research_receipt_from_row(row) else actor
            result = confirmations.start_confirmation(
                row["token"], index, chat_id=str(row["chat_id"] or ""), actor=execution_actor,
                explicit_approval=True, dispatch=False,
                expected_snapshot=(row["payload_json"], row["review_result_json"]),
            )
            items.append({**result, "confirmation_id": row["token"], "accepted": True})
        except ValueError as exc:
            items.append({"confirmation_id": row["token"], "accepted": False, "status": "rejected",
                          "error": redact_sensitive_text(str(exc))})
        except sqlite3.Error as exc:
            logger.warning("整理批量确认入队状态待核对 token=%s type=%s", row["token"][:6], type(exc).__name__)
            items.append({"confirmation_id": row["token"], "accepted": False, "status": "unknown",
                          "error": "暂时无法确认入队状态，请刷新批次核对"})
    confirmations.wake_confirmation_dispatcher()
    accepted = sum(item["accepted"] for item in items)
    failed = len(items) - accepted
    result = {"items": items, "accepted": accepted, "failed": failed}
    # 保留 failed 的未取得受理回执口径。中断可能发生在落库后，不能提示用户直接重投。
    unknown = sum(item.get("status") == "unknown" for item in items)
    if unknown:
        rejected = f"，未提交 {failed - unknown} 组" if failed > unknown else ""
        result["uncertain_summary"] = f"已接纳 {accepted} 组{rejected}，{unknown} 组待核对。请查看批次状态，勿重复提交。"
    return result
