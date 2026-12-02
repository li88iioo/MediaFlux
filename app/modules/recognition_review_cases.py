"""冻结长媒体组的有界只读复核：单卡、逐块进度与整组覆盖证明。"""
from __future__ import annotations

import hashlib
import json
import time
from dataclasses import replace
from typing import Any

from app import database as db
from app.agent import feature_gate
from app.repositories.organize_confirmations import MAX_REVIEW_CASE_FILES, MAX_REVIEW_FILES

_VERSION = 1
_SCOPE_KEYS = (
    "version", "kind", "source_dir_id", "source_parent_id", "directory", "identity",
    "rules", "files", "companions", "candidates", "multipart_strategy",
)
_MAPPING_KEYS = ("file_index", "source_season", "source_episode", "target_season", "target_episode")


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def case_fingerprint(payload: dict) -> str:
    # 写授权、通知投影和模型提示不属于文件/规则证据；执行时另行核验当前授权。
    return digest({key: payload.get(key) for key in _SCOPE_KEYS})


def mapping_rows(rows: list[dict], *, offset: int = 0) -> list[dict]:
    return [{**{key: row.get(key) for key in _MAPPING_KEYS}, "file_index": row["file_index"] + offset} for row in rows]


class CaseValidationError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def validate_coverage(payload: dict, rows: list[dict], *, through: int, media_type: str) -> None:
    """任何窗口都不能遗漏、重排或重复覆盖文件，跨块目标季集不得碰撞。"""
    files = payload["files"]
    if type(through) is not int or not 0 <= through <= len(files) or len(rows) != through:
        raise CaseValidationError("case_coverage_incomplete")
    targets: set[tuple[int, int]] = set()
    for index, row in enumerate(rows):
        if (not isinstance(row, dict) or type(row.get("file_index")) is not int
                or row["file_index"] != index or row.get("snapshot") != digest(files[index])):
            raise CaseValidationError("case_snapshot_changed")
        if media_type == "tv":
            season, episode = row.get("target_season"), row.get("target_episode")
            if type(season) is not int or not 0 <= season <= 99 or type(episode) is not int or episode < 1:
                raise CaseValidationError("case_coverage_incomplete")
            if (season, episode) in targets:
                raise CaseValidationError("case_position_conflict")
            targets.add((season, episode))


def _candidate_key(candidate: dict) -> tuple[str, str, str]:
    return (str(candidate.get("provider") or "tmdb"), str(candidate.get("tmdb_id") or ""), str(candidate.get("media_type") or ""))


def review_long_case(payload: dict, *, checkpoint: dict | None = None, discovery_scraper=None):
    """一次只领取一个窗口；中间结果不能选片、不能写入或生成独立确认票。"""
    from app.modules.agent_recognition_review import RecognitionReviewDecision, review_confirmation_payload
    from app.modules.episode_research import POLICY_VERSION
    from app.modules.scraper import TMDBScraper

    def reject(code: str):
        return RecognitionReviewDecision(
            status="abstained", reason_code=code,
            summary="整组覆盖或身份校验未通过，保留当前整组供人工核对",
            resolution={"identity": "unresolved", "position": "unresolved", "missing_evidence": [code]},
        )

    files = payload.get("files")
    if not isinstance(files, list) or not MAX_REVIEW_FILES < len(files) <= MAX_REVIEW_CASE_FILES:
        return reject("case_file_limit_exceeded")
    if any(not isinstance(item, dict) or not isinstance(item.get("file_id"), str) or not item["file_id"] for item in files):
        return reject("case_file_snapshot_missing")
    if len({item["file_id"] for item in files}) != len(files):
        return reject("case_duplicate_file")
    candidates = payload.get("candidates") or []
    if any(_candidate_key(item)[0] != "tmdb" for item in candidates if isinstance(item, dict)):
        return reject("case_chunking_unsupported_provider")
    fingerprint = case_fingerprint(payload)
    generation = feature_gate.current_agent_runtime_generation()
    state: dict[str, Any] = dict(checkpoint or {})
    if state:
        if state.get("version") != _VERSION or state.get("case_fingerprint") != fingerprint or state.get("file_count") != len(files):
            return reject("case_snapshot_changed")
        # 日期或模型配置变化不丢掉覆盖进度；完整建议及执行前都重验当前元数据。
    if not state:
        state = {"version": _VERSION, "case_fingerprint": fingerprint, "file_count": len(files),
                 "next_index": 0, "validated": [], "parts": [], "created_at": db.now(), "generation": generation}
    start = state.get("next_index")
    if type(start) is not int or start % MAX_REVIEW_FILES or not 0 <= start < len(files):
        return reject("case_checkpoint_invalid")
    prior_candidate = state.get("candidate")
    parts = state.get("parts")
    if (not isinstance(parts, list) or len(parts) != start // MAX_REVIEW_FILES
            or any(not isinstance(part, dict) or part.get("start") != index * MAX_REVIEW_FILES
                   or part.get("end") != (index + 1) * MAX_REVIEW_FILES for index, part in enumerate(parts))
            or start and not isinstance(prior_candidate, dict)
            or prior_candidate is not None and not isinstance(prior_candidate, dict)):
        return reject("case_checkpoint_invalid")
    try:
        validate_coverage(payload, state.get("validated", []), through=start,
                          media_type=str((prior_candidate or {}).get("media_type") or ""))
    except (CaseValidationError, TypeError) as exc:
        return reject(exc.code if isinstance(exc, CaseValidationError) else "case_checkpoint_invalid")
    end = min(len(files), start + MAX_REVIEW_FILES)
    window = {**payload, "files": files[start:end], "_recognition_case_key": fingerprint}
    scraper = discovery_scraper or TMDBScraper()
    try:
        decision = review_confirmation_payload(window, discovery_scraper=scraper,
                                               coverage_payload=payload, coverage_start=start)
    finally:
        if discovery_scraper is None:
            scraper.close()
    if not decision.approved:
        return replace(decision, continuation=state if decision.retryable else {})
    selected = decision.discovered_candidates or candidates
    if decision.candidate_index is None or not 0 <= decision.candidate_index < len(selected):
        return reject("case_candidate_changed")
    candidate = selected[decision.candidate_index]
    if prior_candidate is not None and _candidate_key(prior_candidate) != _candidate_key(candidate):
        return reject("case_candidate_changed")
    if not decision.discovered_candidates and prior_candidate is not None and state.get("candidate_index") != decision.candidate_index:
        return reject("case_candidate_changed")
    previous_digest = state.get("identity_digest")
    identity_digest = decision.identity_validation.get("metadata_digest")
    if previous_digest and identity_digest and previous_digest != identity_digest:
        return reject("case_metadata_changed")
    validation = [{**row, "file_index": row["file_index"] + start} for row in decision.file_validation]
    rows = [*state["validated"], *validation]
    try:
        validate_coverage(payload, rows, through=end, media_type=str(candidate.get("media_type") or ""))
    except CaseValidationError as exc:
        return reject(exc.code)
    part: dict[str, Any] = {"start": start, "end": end, "mapping_digest": digest(mapping_rows(decision.file_validation))}
    if decision.episode_research_receipt:
        part["receipt"] = decision.episode_research_receipt
    previous_state = dict(state)
    state.update(next_index=end, validated=rows, parts=[*state["parts"], part], candidate=dict(candidate),
                 candidate_index=decision.candidate_index, identity_digest=identity_digest or previous_digest,
                 confidence=min(float(state.get("confidence", 1.0)), decision.confidence))
    if end < len(files):
        return RecognitionReviewDecision(
            status="abstained", reason_code="case_coverage_incomplete", entry_mode="case_chunked",
            summary=f"已核验 {end}/{len(files)} 个文件，整组证据尚未完成，将自动继续",
            continuation=state, retryable=True, retry_after_seconds=1, wait_kind="continuation",
            resolution={"identity": "verified", "position": "pending", "missing_evidence": ["case_coverage_incomplete"]},
        )
    receipt = None
    if any("receipt" in part for part in state["parts"]):
        receipt = {"version": POLICY_VERSION, "kind": "chunked", "case_fingerprint": fingerprint,
                   "candidate_index": decision.candidate_index, "tmdb_id": str(candidate.get("tmdb_id") or ""),
                   "parts": state["parts"], "mapping_digest": digest(mapping_rows(rows))}
    discovered = [{**candidate, "support": len(files)}] if decision.discovered_candidates else []
    try:
        if receipt:
            from app.modules.episode_research_service import revalidate_episode_research_receipt
            revalidate_episode_research_receipt(payload, receipt, expected_candidate_index=decision.candidate_index)
        else:
            _revalidate_complete_standard_case(payload, rows, candidate_index=decision.candidate_index,
                                               discovered=discovered, scraper=discovery_scraper)
    except ValueError as exc:
        code = str(getattr(exc, "code", "") or str(exc))
        if code in {"tmdb_unavailable", "research_timeout"}:
            return RecognitionReviewDecision(status="abstained", reason_code=code,
                                             summary="整组证据刷新暂未完成，保留分块进度等待服务恢复",
                                             continuation=previous_state, retryable=True,
                                             retry_after_seconds=max(60, getattr(exc, "retry_after_seconds", 0)))
        return reject(code)
    return replace(
        decision, confidence=state["confidence"], entry_mode="episode_research" if receipt else "case_chunked",
        summary=f"已分块核验整组 {len(files)} 个文件，并通过完整覆盖及目标季集冲突检查",
        continuation={"version": _VERSION, "case_fingerprint": fingerprint, "file_count": len(files),
                      "next_index": len(files), "complete": True, "coverage_digest": digest(rows), "chunks": len(state["parts"])},
        file_validation=rows, episode_research_receipt=receipt, discovered_candidates=discovered,
    )


def _refresh_standard_chunk(scraper, payload: dict, candidate_index: int, *, refresh: bool,
                            fresh_seasons: set[int], budget) -> list[dict]:
    from app.modules.episode_research import EpisodeResearchError
    from app.modules.recognition_review_evidence import revalidate_standard_chunk

    checked_before = fresh_seasons.copy()
    try:
        rows = revalidate_standard_chunk(scraper, payload, candidate_index, refresh=refresh,
                                         fresh_seasons=fresh_seasons)
    except ValueError as exc:
        if budget.exhausted:
            raise EpisodeResearchError("research_timeout" if budget.exhausted == "deadline" else "tmdb_request_budget") from exc
        tmdb_id = payload["candidates"][candidate_index]["tmdb_id"]
        reason = str(exc)
        retry_after = 0
        if reason == "candidate_not_revalidated":
            retry_after = scraper.metadata_retry_after_seconds(tmdb_id, "tv")
        elif reason == "episode_boundary_unverified":
            retry_after = max((scraper.metadata_retry_after_seconds(tmdb_id, "tv", season)
                               for season in fresh_seasons - checked_before), default=0)
        if retry_after:
            raise EpisodeResearchError("tmdb_unavailable", retry_after_seconds=retry_after) from exc
        raise EpisodeResearchError(reason) from exc
    if budget.exhausted:
        raise EpisodeResearchError("research_timeout" if budget.exhausted == "deadline" else "tmdb_request_budget")
    return rows


def _revalidate_complete_standard_case(payload: dict, rows: list[dict], *, candidate_index: int,
                                       discovered: list[dict], scraper=None) -> None:
    from app.clients.tmdb import bounded_tmdb_reads
    from app.modules.episode_research import MAX_CATALOG_REQUESTS
    from app.modules.scraper import TMDBScraper

    current = {**payload, "candidates": discovered} if discovered else payload
    if current["candidates"][candidate_index].get("media_type") != "tv":
        raise CaseValidationError("case_chunking_unsupported_media")
    owned = scraper is None
    scraper = scraper or TMDBScraper()
    fresh_seasons: set[int] = set()
    actual = []
    try:
        with bounded_tmdb_reads(deadline_at=time.monotonic() + 90, max_requests=MAX_CATALOG_REQUESTS) as budget:
            for start in range(0, len(current["files"]), MAX_REVIEW_FILES):
                if not feature_gate.recognition_review_enabled():
                    raise CaseValidationError("disabled_before_confirmation")
                window = {**current, "files": current["files"][start:start + MAX_REVIEW_FILES]}
                actual.extend(mapping_rows(_refresh_standard_chunk(
                    scraper, window, candidate_index, refresh=start == 0, fresh_seasons=fresh_seasons, budget=budget,
                ), offset=start))
    finally:
        if owned:
            scraper.close()
    if actual != mapping_rows(rows):
        raise CaseValidationError("research_mapping_changed")


def _check_chunked_receipt(payload: dict, receipt: dict, expected_candidate_index=None) -> tuple[int, list, list]:
    from app.modules.episode_research import POLICY_VERSION, EpisodeResearchError
    from app.modules.episode_research_service import _validate_receipt_shape
    required = {"version", "kind", "case_fingerprint", "candidate_index", "tmdb_id", "parts", "mapping_digest"}
    files = payload.get("files") or []
    index = receipt.get("candidate_index")
    candidates = payload.get("candidates") or []
    if (set(receipt) != required or type(receipt.get("version")) is not int
            or receipt.get("version") != POLICY_VERSION or receipt.get("kind") != "chunked"
            or not isinstance(files, list) or not MAX_REVIEW_FILES < len(files) <= MAX_REVIEW_CASE_FILES
            or not isinstance(candidates, list)
            or type(index) is not int or not 0 <= index < len(candidates)
            or expected_candidate_index is not None and index != expected_candidate_index
            or not isinstance(candidates[index], dict)
            or candidates[index].get("media_type") != "tv"
            or (candidates[index].get("provider") or "tmdb") != "tmdb"
            or str(candidates[index].get("tmdb_id") or "") != receipt.get("tmdb_id")):
        raise EpisodeResearchError("invalid_research_receipt")
    if receipt["case_fingerprint"] != case_fingerprint(payload):
        raise EpisodeResearchError("research_case_changed")
    parts = receipt["parts"]
    expected_parts = (len(files) + MAX_REVIEW_FILES - 1) // MAX_REVIEW_FILES
    if not isinstance(parts, list) or len(parts) != expected_parts:
        raise EpisodeResearchError("case_coverage_incomplete")
    for ordinal, part in enumerate(parts):
        start, end = ordinal * MAX_REVIEW_FILES, min(len(files), (ordinal + 1) * MAX_REVIEW_FILES)
        if (not isinstance(part, dict) or set(part) not in ({"start", "end", "mapping_digest"}, {"start", "end", "mapping_digest", "receipt"})
                or type(part.get("start")) is not int or type(part.get("end")) is not int
                or part.get("start") != start or part.get("end") != end
                or "receipt" in part and not isinstance(part["receipt"], dict)):
            raise EpisodeResearchError("case_coverage_incomplete")
        if "receipt" in part:
            _validate_receipt_shape(part["receipt"])
    return index, files, parts


def cached_chunked_mappings(payload: dict, receipt: dict, audit: dict, index: int) -> list[dict]:
    """预览只读取已落盘的整组证明；真正执行仍必须 fresh 重验全部窗口。"""
    from app.modules.episode_research import POLICY_VERSION, EpisodeResearchError
    from app.modules.episode_research_service import proposal_receipt
    from app.repositories.episode_research import get_episode_research_cache

    _, files, parts = _check_chunked_receipt(payload, receipt, index)
    rows = audit.get("file_validation")
    if not isinstance(rows, list):
        raise EpisodeResearchError("case_coverage_incomplete")
    try:
        validate_coverage(payload, rows, through=len(files), media_type="tv")
    except CaseValidationError as exc:
        raise EpisodeResearchError(exc.code) from exc
    if digest(mapping_rows(rows)) != receipt["mapping_digest"]:
        raise EpisodeResearchError("research_mapping_changed")
    for part in parts:
        current = mapping_rows(rows[part["start"]:part["end"]], offset=-part["start"])
        if digest(current) != part["mapping_digest"]:
            raise EpisodeResearchError("research_mapping_changed")
        if "receipt" in part:
            nested = part["receipt"]
            stored = get_episode_research_cache(str(nested.get("cache_key") or ""), policy_version=POLICY_VERSION)
            proposal = (stored or {}).get("payload", {}).get("proposal")
            if (not stored or stored["status"] != "verified" or not isinstance(proposal, dict)
                    or proposal_receipt(proposal) != nested or nested.get("candidate_index") != index
                    or digest(mapping_rows(proposal["mappings"])) != part["mapping_digest"]):
                raise EpisodeResearchError("research_evidence_expired")
    return mapping_rows(rows)


def revalidate_chunked_receipt(payload: dict, receipt: dict, *, expected_candidate_index=None,
                               explicit_approval=False, reader_factory=None, deadline_at: float) -> dict:
    """组合回执不授写权；每个子证明重验成功且整组无冲突后才返回全组映射。"""
    from app.clients.tmdb import bounded_tmdb_reads
    from app.modules.episode_research import MAX_CATALOG_REQUESTS, POLICY_VERSION, EpisodeEvidenceReader, EpisodeResearchError
    from app.modules.episode_research_service import revalidate_episode_research_receipt
    from app.modules.scraper import TMDBScraper

    index, files, parts = _check_chunked_receipt(payload, receipt, expected_candidate_index)
    mappings = []
    scraper = None
    fresh_seasons: set[int] = set()
    response_snapshot: dict[str, dict] = {}

    def shared_reader(case):
        reader = (reader_factory or EpisodeEvidenceReader)(case)
        try:
            reader.use_response_snapshot(response_snapshot)
        except Exception:
            reader.close()
            raise
        return reader
    try:
        with bounded_tmdb_reads(deadline_at=deadline_at, max_requests=MAX_CATALOG_REQUESTS) as budget:
            for ordinal, part in enumerate(parts):
                start, end = ordinal * MAX_REVIEW_FILES, min(len(files), (ordinal + 1) * MAX_REVIEW_FILES)
                window = {**payload, "files": files[start:end]}
                if "receipt" in part:
                    proof = revalidate_episode_research_receipt(
                        window, part["receipt"], expected_candidate_index=index, explicit_approval=explicit_approval,
                        reader_factory=shared_reader, deadline_at=deadline_at,
                        coverage_payload=payload, coverage_start=start,
                    )
                    current = proof["mappings"]
                else:
                    first = scraper is None
                    scraper = scraper or TMDBScraper()
                    current = _refresh_standard_chunk(
                        scraper, window, index, refresh=first, fresh_seasons=fresh_seasons, budget=budget,
                    )
                if part["mapping_digest"] != digest(mapping_rows(current)):
                    raise EpisodeResearchError("research_mapping_changed")
                mappings.extend({**row, "file_index": row["file_index"] + start,
                                 "snapshot": digest(files[row["file_index"] + start])} for row in current)
            try:
                validate_coverage(payload, mappings, through=len(files), media_type="tv")
            except CaseValidationError as exc:
                raise EpisodeResearchError(exc.code) from exc
    finally:
        if scraper is not None:
            scraper.close()
    if receipt["mapping_digest"] != digest(mapping_rows(mappings)):
        raise EpisodeResearchError("research_mapping_changed")
    return {"version": POLICY_VERSION, "status": "verified", "case_key": receipt["case_fingerprint"],
            "candidate_index": index, "tmdb_id": receipt["tmdb_id"], "mappings": mappings}
