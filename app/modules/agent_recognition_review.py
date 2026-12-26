"""待确认媒体识别的短生命周期 Agent 只读复核。

该模块复用生产 Agent Kernel 的唯一 MODEL -> TOOL 循环，但使用独立的内存
SessionState、受限只读工具目录和单次会话。模型只能提出候选选择；真正的文件
操作仍由 ``organize_confirmations`` 的冻结快照执行器完成。
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import secrets
import time
import threading
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from pathlib import PurePath
from typing import Any

from app import config
from app.clients.tmdb import bounded_tmdb_reads, current_tmdb_read_budget
from app.agent import feature_gate
from app.agent.errors import ToolPipelineError
from app.agent.kernel import (
    AgentEventType,
    AgentInput,
    AgentSession,
    InMemorySessionStateStore,
    KernelToolSpec,
    ToolCatalog,
    ToolEffect,
    ToolPipeline,
)
from app.agent.kernel.model import ModelRequest
from app.agent.kernel.projection import DefaultProjector, ToolOutcome
from app.agent.kernel.provider_model import (
    ModelProviderError,
    OpenAICompatibleModelAdapter,
    ProviderSettings,
    network_idle_timeout_seconds,
)
from app.agent.kernel.session import SessionLimits
from app.agent.model_context_budget import decode_tool_content
from app.discovery.models import (
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.logger import get_logger
from app.modules.ai_recognition_governance import provider_fingerprint
from app.modules.media_identity import normalize_tmdb_id
from app.modules.nsfw import (
    MetaTubeClient,
    MetaTubeError,
    MetaTubeIdentityMismatch,
    clean_nsfw_release_text,
    extract_nsfw_identifier,
    normalize_code,
)
from app.modules.nsfw_clean_review import (
    inspect_nsfw_clean_candidate,
    nsfw_clean_review_enabled,
)
from app.modules.organize_identity import _GENERIC_FILENAME_IDENTITY_HINTS
from app.modules.recognition.resolver import _resolve_explicit_tmdb_marker
from app.modules.recognition_review_evidence import (
    evidence_requirements,
    project_tmdb_detail,
    project_tmdb_season,
    source_candidate_evidence,
)
from app.modules.scraper import (
    Candidate,
    TMDBScraper,
    _candidate_aliases,
    _low_information_query,
    extract_recognition_context,
    parse_release_position,
)
from app.modules.special_media import title_hint_from_path
from app.repositories.organize_confirmations import MAX_REVIEW_FILES as _MAX_FILES
from app.repositories.organize_confirmations import MAX_REVIEW_CASE_FILES
from app.repositories.organize_confirmations import can_discover_candidates
from app.sensitive_data import contains_sensitive_credential

logger = get_logger(__name__)

_MIN_APPROVAL_CONFIDENCE = 0.92
_MAX_CANDIDATES = 3
_DISCOVERY_MISS_REASONS = (
    "episode_boundary_unverified", "discovery_tmdb_marker_conflict", "candidate_year_mismatch",
    "candidate_title_mismatch", "no_candidate",
)
_DISCOVERY_FALLBACK_REASONS = {"no_candidate", "candidate_title_mismatch", "candidate_year_mismatch"}
_DISCOVERY_SUMMARIES = {
    "unsafe_input": "识别材料疑似包含凭据，请移除后重试。",
    "discovery_media_type_conflict": "这组文件同时出现电影和剧集线索，请分别核对作品。",
    "discovery_year_conflict": "文件名或目录记载的年份不一致，请核对作品版本。",
    "discovery_source_title_missing": "文件名和目录缺少可用片名，请手动核对作品。",
    "discovery_source_title_conflict": "文件名指向多个作品，请分别核对后再选择。",
    "discovery_episode_position_conflict": "文件名和待确认记录中的季集不一致，请核对文件后重新整理。",
    "discovery_multi_episode_file": "这组包含多集合并文件，请手动核对并处理整段集号。",
    "discovery_tmdb_marker_conflict": "文件或目录中的 TMDB 标记与候选不一致，请核对标记和作品。",
    "episode_position_incomplete": "文件名和目录缺少明确的季集，请核对季号和集号。",
    "no_candidate": "TMDB 未查到匹配作品，请核对片名或手动选择。",
    "discovery_search_not_configured": "请检查 TMDB 搜索配置后重试。",
    "discovery_search_unavailable": "TMDB 搜索暂不可用，请稍后重试。",
    "candidate_not_revalidated": "暂时无法核验 TMDB 候选详情，请稍后重试或手动核对。",
    "candidate_title_mismatch": "TMDB 详情的片名和别名无法对应来源作品，请手动核对片名。",
    "candidate_year_mismatch": "TMDB 候选年份与来源证据不一致，请核对作品版本。",
    "discovery_ambiguous": "有多个同名 TMDB 候选符合来源证据，请手动选定作品。",
}

_SYSTEM_PROMPT = """
你是 MediaFlux 内部媒体识别复核器。你只处理当前冻结的待确认案例，不与用户聊天。

必须遵守：
1. 先调用 recognition.inspect_case，建议传 prepare_tv=true 合并单一剧集候选的取证。file_episodes 按 file_index 对应原文件，季集号为宿主核验的有效位置，仅列本批命中的集。结果截断或 inspect_candidate_required=true 时必须再调用 recognition.inspect_candidate；不得凭文件名印象直接决定。
2. 对可能选择的候选调用 recognition.inspect_candidate；若 inspect_case 已提供 prepared_candidates 中该候选的完整宿主核验结果，可直接使用，缺证时再读取详情。TMDB候选核对真实详情；MetaTube必须读取所有冻结冲突候选的真实详情，比较provider:external_id、精确番号、年份/日期、演员、厂牌等；clean_title仅核对服务器清洗证据，不代表外部元数据匹配。
3. inspect_candidate 会准备来源身份、宿主重算的有效季集，并为通过身份与位置初核的候选补取逐季证据。详情较大时以 file_episodes 列出本批逐集证据。已有身份或位置冲突的候选无需补查季清单。其余候选缺少某季时再调用 recognition.inspect_season。逐集ID、标题、日期用于核对内容，不得把“集号存在”等同于未知发行顺序已证实。
4. 只能从冻结候选中选择；仅可采用宿主提供的有效位置证明，不得自行修改季集、猜测缺失集号或绕过规则。source_position 是原编号，effective_position 是现有解析/人工经验/官方篇章证明的目标，manual_position=false 不代表人工已确认。
5. TMDB必须有标题/别名、年份、类型及季集的一致证据。多个候选时必须读取其余候选，凭明确来源标记、年份或完整逐集证据排除竞争项。MetaTube必须核对源文件和详情的同一精确番号、冻结身份及年份，且有源文件年份/日期/演员等证据唯一排除冲突候选。同番号不同年份不能直接视为等价，不能默认选择候选0；证据不足、详情缺失或冲突未消解必须abstain。clean_title必须有已授权的光鸭成人来源、同一明确番号、无歧义分段以及保留身份的清洗变换才approve。不得把score=1当成外部查证，不能补造演员/剧情/年份；否则abstain。
6. 收到所需取证结果后，必须且只能调用一次 recognition.propose_review_decision。不要将批准与依赖的取证一起提交。该工具只记录建议，不执行写操作。
7. 不输出思维过程；工具接受决定后只用一句短句结束。
""".strip()


@dataclass(frozen=True, slots=True)
class RecognitionReviewDecision:
    status: str
    candidate_index: int | None = None
    confidence: float = 0.0
    reason_code: str = ""
    summary: str = ""
    model: str = ""
    tool_calls: int = 0
    duration_ms: int = 0
    failure_code: str = ""
    entry_mode: str = ""
    episode_research_receipt: dict[str, Any] | None = None
    # 仅保留 MetaTube 的结构化详情，不收模型解释或上游原始载荷。
    evidence: list[dict[str, Any]] = field(default_factory=list)
    discovered_candidates: list[dict[str, Any]] = field(default_factory=list)
    resolution: dict[str, Any] = field(default_factory=dict)
    retryable: bool = False
    retry_after_seconds: int = 0
    wait_kind: str = ""
    retry_at: str = ""
    budget_date: str = ""
    continuation: dict[str, Any] = field(default_factory=dict)
    file_validation: list[dict[str, Any]] = field(default_factory=list)
    identity_validation: dict[str, Any] = field(default_factory=dict)

    @property
    def approved(self) -> bool:
        return self.status == "approved" and self.candidate_index is not None

    def audit_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        payload.pop("status", None)
        payload.pop("discovered_candidates", None)
        # 默认审计不收模型自由文本；公共摘要由调用方单独脱敏、截断后保存。
        payload.pop("summary", None)
        if not self.entry_mode:
            payload.pop("entry_mode", None)
        if self.episode_research_receipt is None:
            payload.pop("episode_research_receipt", None)
        if not self.evidence:
            payload.pop("evidence", None)
        if not self.resolution:
            payload.pop("resolution", None)
        for key in ("wait_kind", "retry_at", "budget_date", "continuation", "file_validation", "identity_validation"):
            if not payload[key]:
                payload.pop(key)
        if not self.retryable:
            payload.pop("retryable", None)
            payload.pop("retry_after_seconds", None)
        return payload


class RecognitionReviewUnavailable(RuntimeError):
    """当前模型配置不具备主动复核条件。"""


def _safe_leaf(value: object, fallback: str = "") -> str:
    text = str(value or "").strip().replace("\\", "/")
    return PurePath(text).name[:500] if text else fallback


def _candidate_provider(candidate: dict[str, Any]) -> str:
    provider = str(candidate.get("provider") or "").strip().lower()
    if not provider and str(candidate.get("tmdb_id") or "").strip():
        return "tmdb"
    return provider


def _candidate_summary(candidate: dict[str, Any], index: int) -> dict[str, Any]:
    try:
        score = max(0.0, min(float(candidate.get("score", 0.0) or 0.0), 1.0))
    except (TypeError, ValueError, OverflowError):
        score = 0.0
    result: dict[str, Any] = {
        "index": index,
        "title": str(candidate.get("title") or "").strip()[:300],
        "year": str(candidate.get("year") or "").strip()[:8],
        "media_type": str(candidate.get("media_type") or "").strip().lower(),
        "provider": _candidate_provider(candidate),
        "external_id": str(candidate.get("external_id") or "").strip()[:300],
        "tmdb_id": str(candidate.get("tmdb_id") or "").strip()[:32],
        "score": round(score, 4),
        "support": max(0, int(candidate.get("support") or 0)),
        "genre_ids": [
            int(item) for item in list(candidate.get("genre_ids") or [])[:20]
            if str(item).isdigit()
        ],
    }
    if _candidate_provider(candidate) == "metatube":
        result["evidence"] = _metatube_projection(candidate.get("metadata"))
    return result


def _metatube_projection(metadata: object) -> dict[str, Any]:
    """只投影可比对字段；不外发原始响应、图片 URL 或服务配置。"""
    raw = metadata if isinstance(metadata, dict) else {}

    def text(key: str, limit: int = 300) -> str:
        value = raw.get(key)
        return value.strip()[:limit] if isinstance(value, str) else ""

    release_date = ""
    try:
        release_date = date.fromisoformat(text("release_date")[:10]).isoformat()
    except ValueError:
        pass
    provider, item_id = text("provider"), text("id")
    result: dict[str, Any] = {
        "source_provider": provider,
        "external_id": f"{provider}:{item_id}" if provider and item_id else "",
        # number 必须由上游明确返回，不能采用客户端以 id 补号的回退。
        "number": normalize_code(text("number")),
        "title": text("title"),
        "release_date": release_date,
        "year": release_date[:4],
    }
    for key in ("actors", "genres"):
        values = raw.get(key) or []
        values = values if isinstance(values, (list, tuple)) else [values]
        result[key] = [value.strip()[:100] for value in values[:20]
                       if isinstance(value, str) and value.strip()]
        if key == "actors":
            result["actors_truncated"] = len(values) > 20
    for key in ("maker", "label", "director", "series"):
        result[key] = text(key)
    return result


def _metatube_source_evidence(payload: dict[str, Any]) -> dict[str, Any]:
    rules = payload.get("rules")
    strip_domains = str(rules.get("nsfw_strip_domains") or "") if isinstance(rules, dict) else ""
    names = [_safe_leaf(payload.get("directory"))]
    names.extend(_safe_leaf(item.get("name")) for item in payload.get("files") or []
                 if isinstance(item, dict))
    codes: list[set[str]] = []
    texts: list[str] = []
    for name in names:
        remaining = clean_nsfw_release_text(name, strip_domains)
        found: set[str] = set()
        for _ in range(12):
            identifier = extract_nsfw_identifier(remaining)
            if identifier is None:
                break
            found.add(normalize_code(identifier.code))
            if not identifier.matched_text or identifier.matched_text not in remaining:
                found.add("ambiguous")
                break
            remaining = remaining.replace(identifier.matched_text, " ", 1)
        else:
            found.add("ambiguous")
        codes.append(found)
        # 移除番号后再提取年份，避免把 T38-1999 等番号的一部分当作年份。
        texts.append(remaining)
    numbers = set().union(*codes)
    consistent = len(numbers) == 1 and len(codes) > 1 and all(
        item == numbers or (not item and codes[0] == numbers) for item in codes[1:]
    )
    text = "\n".join(texts)
    dates: set[str] = set()
    for value in re.findall(r"(?<!\d)(?:19|20)\d{2}-\d{2}-\d{2}(?!\d)", text):
        try:
            dates.add(date.fromisoformat(value).isoformat())
        except ValueError:
            pass
    return {
        "number": next(iter(numbers)) if consistent else "",
        "years": sorted(set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", text))),
        "dates": sorted(dates),
        "text": text,
    }


def _metatube_approval_failure(
    candidates: list[dict[str, Any]], index: int,
    details: dict[int, dict[str, Any]], source: dict[str, Any],
) -> str:
    """模型只能建议；冻结身份、精确番号和冲突消歧由服务器再次校验。"""
    if not source["number"]:
        return "metatube_source_number_ambiguous"
    if len(source["years"]) > 1 or len(source["dates"]) > 1:
        return "metatube_source_date_ambiguous"
    for position, candidate in enumerate(candidates):
        if _candidate_provider(candidate) != "metatube":
            return "metatube_candidate_scope_conflict"
        provider, separator, item_id = str(candidate.get("external_id") or "").strip().partition(":")
        if (not separator or not provider or not item_id
                or str(candidate.get("media_type") or "").strip().lower() != "movie"):
            return "provider_not_revalidated"
        detail = details.get(position) or {}
        if detail.get("identity_mismatch"):
            return "metatube_identity_mismatch"
        if not detail.get("found"):
            return "metatube_details_unavailable"
        if detail["external_id"] != f"{provider}:{item_id}":
            return "metatube_identity_mismatch"
        if not detail["number"]:
            return "metatube_number_unverified"
        frozen = _metatube_projection(candidate.get("metadata"))
        identifier = extract_nsfw_identifier(str(candidate.get("title") or ""))
        frozen_number = frozen["number"] or (identifier.code if identifier else "")
        frozen_year = str(candidate.get("year") or "").strip()
        if ((frozen_number and normalize_code(frozen_number) != detail["number"])
                or (frozen_year and frozen_year != detail["year"])
                or (frozen["release_date"] and frozen["release_date"] != detail["release_date"])
                or (frozen["external_id"] and frozen["external_id"] != detail["external_id"])):
            return "metatube_snapshot_mismatch"

    source_actors = {
        actor.casefold() for detail in details.values() for actor in detail.get("actors", [])
        if len(actor) >= 2 and re.search(
            r"(?<!\w)" + re.escape(actor) + r"(?!\w)", source["text"], re.IGNORECASE
        )
    }
    eligible = []
    for position, detail in details.items():
        if (detail["number"] == source["number"]
                and (not source["years"] or not detail["year"] or source["years"] == [detail["year"]])
                and (not source["dates"] or not detail["release_date"] or source["dates"] == [detail["release_date"]])
                and (not detail["actors"] or detail["actors_truncated"]
                     or source_actors.issubset({actor.casefold() for actor in detail["actors"]}))):
            eligible.append(position)
    if eligible != [index]:
        return "metatube_conflict_unresolved"
    selected = details[index]
    if (not selected["title"] or not (selected["year"] or source_actors)
            or (source["years"] and source["years"] != [selected["year"]])
            or (source["dates"] and source["dates"] != [selected["release_date"]])
            or not source_actors.issubset({actor.casefold() for actor in selected["actors"]})):
        return "metatube_evidence_insufficient"
    return ""


def _detail_projection(detail: dict[str, Any], *, media_type: str) -> dict[str, Any]:
    return project_tmdb_detail(detail, media_type=media_type)


def _season_projection(detail: dict[str, Any], *, season: int, tmdb_id: str = "") -> dict[str, Any]:
    return project_tmdb_season(detail, season=season, tmdb_id=tmdb_id)


def _file_episodes(files: list[dict], evidence: dict, seasons: list[dict]) -> list[dict]:
    """只呈现宿主已核验的逐文件目标，不把整季中与本批无关的条目再发给模型。"""
    sources = evidence.get("files") or []
    if not sources or len(sources) != len(files):
        return []
    episodes = {(row["season_number"], row["episode_number"]): row
                for season in seasons if season["identity_complete"] for row in season["episodes"]}
    matched = []
    for index, source in enumerate(sources):
        target = source["effective_position"]
        row = episodes.pop((target["season"], target["episode"]), None)
        if row is None:  # 缺少证明或多个文件指向同一集，保留逐项核对。
            return []
        item = {"file_index": index, **row, "position_evidence": source["position_evidence"]}
        if source["source_position"] != target:
            item["source_position"] = source["source_position"]
        matched.append(item)
    return matched


def _normalized_title(value: object) -> str:
    return "".join(
        character.casefold()
        for character in str(value or "").strip()
        if character.isalnum()
    )


def _normalized_reason_code(value: object) -> str:
    normalized = re.sub(
        r"[^a-z0-9_.:-]+", "_", str(value or "").strip().casefold()
    ).strip("_.:-")
    return normalized[:80] or "unspecified"


def _validate_index(value: Any, candidates: list[dict[str, Any]]) -> int:
    if isinstance(value, bool):
        raise TypeError("候选序号无效")
    index = int(value)
    if index < 0 or index >= len(candidates):
        raise ValueError("候选序号不在冻结范围内")
    return index


def _model_visible_payload_is_safe(
    payload: dict[str, Any], candidates: list[dict[str, Any]]
) -> bool:
    """仅扫描将发给外部模型的文字，内部 ID 和绝对路径不会外发。"""
    values: list[object] = [
        payload.get("identity"),
        payload.get("reason"),
        _safe_leaf(payload.get("directory")),
    ]
    values.extend(
        _safe_leaf(item.get("name"))
        for item in list(payload.get("files") or [])[:_MAX_FILES]
        if isinstance(item, dict)
    )
    for candidate in candidates:
        values.extend(
            (
                candidate.get("title"),
                candidate.get("year"),
                candidate.get("provider"),
                candidate.get("external_id"),
            )
        )
        if _candidate_provider(candidate) == "metatube":
            values.append(_metatube_projection(candidate.get("metadata")))
    return not any(
        contains_sensitive_credential(value)
        for value in values
        if str(value or "").strip()
    )


def _evidence_digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def tmdb_competition_scope(payload: dict, selected_index: int) -> str:
    """非空时自动执行必须持有对应候选范围的宿主证明。"""
    candidates = payload.get("candidates") or []
    if (_candidate_provider(candidates[selected_index]) == "tmdb"
            and (len(candidates) > 1 or payload.get("candidate_coverage_incomplete"))):
        return _evidence_digest([
            selected_index, *[payload.get(field) for field in (
                "source_dir_id", "directory", "files", "candidates", "candidate_coverage_incomplete",
            )],
        ])
    return ""


def _file_validation(payload: dict, evidence: list[dict]) -> list[dict]:
    files = payload.get("files") or []
    if len(files) != len(evidence):
        return []
    return [{
        "file_index": index, "snapshot": _evidence_digest(file),
        "source_season": row["source_position"].get("season"),
        "source_episode": row["source_position"].get("episode"),
        "target_season": row["effective_position"].get("season"),
        "target_episode": row["effective_position"].get("episode"),
    } for index, (file, row) in enumerate(zip(files, evidence, strict=True))]


def _identity_reuse_key(payload: dict[str, Any], settings: ProviderSettings) -> tuple[str, dict[str, str]]:
    """同批同作品只复用身份；发行目录/文件编号独立重算，不继承位置证明。"""
    batch = payload.get("_confirmation_batch") or payload.get("_recognition_case_key")
    if not batch or not payload.get("directory"):
        return "", {}
    candidates = payload.get("candidates") or []
    if not candidates or any(_candidate_provider(item) != "tmdb" or item.get("media_type") != "tv" for item in candidates):
        return "", {}
    identities: set[tuple[str, str, str, str, str]] = set()
    snapshots: dict[str, str] = {}
    directory = str(payload["directory"])
    folder_marker, folder_conflict = _resolve_explicit_tmdb_marker(directory, nearest_first=True)
    if folder_conflict:
        return "", {}
    for item in payload.get("files") or []:
        name = str(item.get("name") or "")
        context = extract_recognition_context(name, directory)
        identity = _normalized_title(context.normalized_title)
        marker, conflict = _resolve_explicit_tmdb_marker(name, nearest_first=True)
        if conflict or not identity or _low_information_query(context.normalized_title) or not item.get("file_id"):
            return "", {}
        identities.add((identity, context.filename_year, context.folder_year, marker, folder_marker))
        snapshots[_evidence_digest(item["file_id"])] = _evidence_digest({"file": item, "directory": payload["directory"]})
    if len(identities) != 1:
        return "", {}
    identity_candidates = [{key: item.get(key) for key in ("tmdb_id", "media_type", "title", "year")}
                           for item in candidates]
    key = {
        "version": 3, "batch": batch, "kind": payload.get("kind"),
        "source_dir_id": payload.get("source_dir_id"), "source_identity": sorted(identities), "rules": payload.get("rules"),
        "candidates": sorted(identity_candidates, key=lambda item: str(item["tmdb_id"])),
        "generation": feature_gate.current_agent_runtime_generation(),
        "provider": provider_fingerprint(
            base_url=getattr(settings, "api_url", ""), model=settings.model,
            api_key=getattr(settings, "api_key", ""), protocol=getattr(settings, "protocol", "auto"),
        ),
        "profile": getattr(settings, "generation_profiles_json", ""),
        "reasoning": getattr(settings, "reasoning_effort", ""),
    }
    return _evidence_digest(key), snapshots


class _ReviewModel:
    """保留实际模型请求与 Provider 的类型化故障。"""

    def __init__(self, delegate: Any):
        self.delegate = delegate
        self.request: ModelRequest | None = None
        self.retryable = False

    async def stream(self, request: ModelRequest, *, cancellation):
        self.request = request
        try:
            async for event in self.delegate.stream(request, cancellation=cancellation):
                yield event
        except ModelProviderError as exc:
            failure = exc.failure
            if failure is not None:
                self.retryable = (
                    failure.kind in {"connect_timeout", "read_timeout", "write_timeout", "pool_timeout",
                                     "connection_error", "transport_error", "deadline"}
                    or failure.kind == "http_error" and (
                        failure.http_status == 429 or failure.http_status is not None and 500 <= failure.http_status < 600
                    )
                )
            raise


def _visible_review_reads(request: ModelRequest | None) -> dict[str, list[dict[str, Any]]]:
    reads: dict[str, list[dict[str, Any]]] = {
        "recognition.inspect_case": [],
        "recognition.inspect_candidate": [],
        "recognition.inspect_season": [],
    }
    for message in request.messages if request is not None else ():
        if message.role != "tool" or message.tool_name not in reads:
            continue
        result = decode_tool_content(message.content)
        data = result.get("data")
        if result.get("ok") is True and not result.get("truncated") and isinstance(data, dict):
            reads[message.tool_name].append(data)
    return reads


def _read_budget_decision(exhausted: str) -> RecognitionReviewDecision:
    if exhausted == "deadline":
        return RecognitionReviewDecision(
            status="abstained", reason_code="review_read_timeout",
            summary="本轮只读证据查询达到时间限制", retryable=True, retry_after_seconds=60,
        )
    return RecognitionReviewDecision(
        status="abstained", reason_code="review_read_budget",
        summary="本轮只读证据查询额度已用完，尚未形成完整证明",
    )


async def _review_async(
    payload: dict[str, Any], *, discovery_scraper: TMDBScraper | None = None,
) -> RecognitionReviewDecision:
    with bounded_tmdb_reads(deadline_at=time.monotonic() + 90, max_requests=16) as budget:
        result = await _review_window_async(payload, discovery_scraper=discovery_scraper)
        return _read_budget_decision(budget.exhausted) if budget.exhausted else result


async def _review_window_async(
    payload: dict[str, Any], *, discovery_scraper: TMDBScraper | None = None,
) -> RecognitionReviewDecision:
    started = time.monotonic()
    files = list(payload.get("files") or [])
    if len(files) > _MAX_FILES:
        return RecognitionReviewDecision(
            status="abstained",
            reason_code="case_file_limit_exceeded",
            summary=f"冻结案例包含 {len(files)} 个文件，超过自动复核上限 {_MAX_FILES}",
        )
    frozen_candidates = list(payload.get("candidates") or [])
    if len(frozen_candidates) > _MAX_CANDIDATES or any(
        not isinstance(item, dict) for item in frozen_candidates
    ):
        return RecognitionReviewDecision(
            status="abstained", reason_code="invalid_frozen_candidates",
            summary="冻结候选范围无效，已保留人工确认",
        )
    candidates = [dict(item) for item in frozen_candidates]
    if not candidates:
        return RecognitionReviewDecision(
            status="abstained",
            reason_code="no_candidate",
            summary="冻结案例没有可选择候选",
        )
    if not _model_visible_payload_is_safe(payload, candidates):
        return RecognitionReviewDecision(
            status="abstained",
            reason_code="unsafe_input",
            summary="识别材料疑似包含凭据，已保留人工确认",
        )

    if all(_candidate_provider(item) == "clean_title" for item in candidates):
        if not nsfw_clean_review_enabled():
            return RecognitionReviewDecision(
                status="abstained", reason_code="nsfw_clean_not_authorized",
                summary="未授权光鸭 NSFW 清洗入库，已保留人工确认",
            )
        if not any(inspect_nsfw_clean_candidate(payload, item)["ok"] for item in candidates):
            return RecognitionReviewDecision(
                status="abstained", reason_code="clean_evidence_invalid",
                summary="清洗候选证据不足，已保留人工确认",
            )
    settings = ProviderSettings.from_config()
    scraper = (discovery_scraper or TMDBScraper()) if any(
        _candidate_provider(item) == "tmdb" for item in candidates
    ) else None
    proposed: dict[str, Any] = {}
    decision_request: ModelRequest | None = None
    inspected_candidates: dict[int, bool] = {}
    inspected_details: dict[int, dict[str, Any]] = {}
    inspected_seasons: dict[tuple[int, int], set[int]] = {}
    season_details: dict[tuple[int, int], dict[str, Any]] = {}
    source_evidence: dict[int, dict[str, Any]] = {}
    detail_digests: dict[int, str] = {}
    alias_verified: set[int] = set()
    declared_seasons: dict[int, dict[int, dict]] = {}
    candidate_retry_delays: dict[int, int] = {}
    season_retry_delays: dict[tuple[int, int], int] = {}
    metatube_client: MetaTubeClient | None = None
    metatube_source = _metatube_source_evidence(payload) if any(
        _candidate_provider(item) == "metatube" for item in candidates
    ) else {}

    def case_files() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        parent = str(payload.get("directory") or "")
        for item in list(payload.get("files") or [])[:_MAX_FILES]:
            if not isinstance(item, dict):
                continue
            name = _safe_leaf(item.get("name"), "未命名文件")
            season = item.get("season")
            episode = item.get("episode")
            try:
                season = None if season in (None, "") else int(season)
            except (TypeError, ValueError, OverflowError):
                season = None
            try:
                episode = None if episode in (None, "") else int(episode)
            except (TypeError, ValueError, OverflowError):
                episode = None
            if scraper is not None and (season is None or episode is None):
                try:
                    parsed = scraper.parse_media(name, parent)
                    parsed_season, parsed_episode = parsed.source_season, parsed.source_episode
                except (AttributeError, TypeError, ValueError):
                    parsed_season = parsed_episode = None
                season = season if season is not None else parsed_season
                episode = episode if episode is not None else parsed_episode
            rows.append({
                "name": name,
                "season": season,
                "episode": episode,
                "size": max(0, int(item.get("size") or 0)),
            })
        return rows

    frozen_files = case_files()

    projector = DefaultProjector(max_model_chars=12_000)

    def inspect_case(arguments: dict[str, Any], _context) -> dict[str, Any]:
        if proposed:
            raise ToolPipelineError(
                "复核决定提交后不能继续读取证据", code="decision_already_proposed"
            )
        if _context is not None and (budget := current_tmdb_read_budget()) is not None:
            budget.cancellation = _context.cancellation
        required = evidence_requirements(payload.get("evidence_requirements"))
        prepared: list[dict[str, Any]] = []
        result = {
            "ok": True,
            "status": "success",
            "summary": "已读取冻结识别案例",
            "data": {
                "kind": str(payload.get("kind") or "guangya"),
                "identity": str(payload.get("identity") or "").strip()[:300],
                "reason": str(payload.get("reason") or "").strip()[:800],
                "directory": _safe_leaf(payload.get("directory"), "根目录"),
                "file_count": len(frozen_files),
                "files": frozen_files,
                "candidates": [
                    _candidate_summary(item, index)
                    for index, item in enumerate(candidates)
                ],
                "evidence_requirements": required,
                "prepared_candidates": prepared,
                "metatube_source": {
                    key: value for key, value in metatube_source.items() if key != "text"
                },
                "constraints": {
                    "candidate_is_frozen": True,
                    "may_change_position": False,
                    "write_allowed": False,
                },
            },
        }
        # 结构化缺证沿用原范围。普通案例仅在模型明确请求且只有一个冻结剧集时合并，
        # 不解析 reason、文件名或自由文本中的指令，也不发起搜索。
        if not required and not (
            arguments.get("prepare_tv") is True and len(candidates) == 1
            and _candidate_provider(candidates[0]) == "tmdb" and candidates[0].get("media_type") == "tv"
            and re.fullmatch(r"[1-9][0-9]{0,9}", str(candidates[0].get("tmdb_id") or ""))
            and files and len(files) == len(frozen_files) and all(row["episode"] is not None for row in frozen_files)
            and not projector.project(result).full_model_content
        ):
            return result
        for index, candidate in enumerate(candidates):
            if _candidate_provider(candidate) != "tmdb":
                continue
            inspected = inspect_candidate({"candidate_index": index}, _context)
            failure, resolution = validate_tmdb_selection(index)
            detail = inspected_details.get(index, {})
            prepared.append({
                "candidate_index": index,
                "title": detail.get("title", ""), "original_title": detail.get("original_title", ""),
                "date": detail.get("date", ""), "aliases": detail.get("aliases", []),
                "verified": not failure, "reason_code": failure, "resolution": resolution,
            })
            if not required and not failure:
                rows = _file_episodes(frozen_files, source_evidence[index], inspected["data"]["seasons"])
                prepared[-1].update(tmdb_id=detail["id"], media_type="tv", file_episodes=rows)
                if (not rows or detail["aliases_truncated"] or not re.fullmatch(r"[0-9]{4}", detail["date"][:4])
                        or projector.project(result).full_model_content):
                    # 预取结果仍可在本轮复用，但不能以模型没看到的缓存代替核验。
                    prepared.clear()
                    result["data"]["inspect_candidate_required"] = True
        return result

    def read_candidate(arguments: dict[str, Any], context) -> ToolOutcome:
        result = inspect_candidate(arguments, context)
        outcome = projector.project(result)
        if not outcome.full_model_content or not result["ok"] or result["data"].get("media_type") != "tv":
            return outcome
        data = result["data"]
        rows = _file_episodes(frozen_files, data["source_evidence"], data["seasons"])
        if not rows:
            return outcome
        # 显式读取超限时优先保留本批每个文件的目标和逐集身份。
        for row in rows:
            if len(row["name"]) > 80:
                row["name"] = row["name"][:79] + "…"
        compact = {key: data[key] for key in (
            "candidate_index", "id", "media_type", "title", "original_title", "date", "aliases", "aliases_truncated",
        )}
        return projector.project({**result, "data": {**compact, "file_episodes": rows}})

    def inspect_candidate(arguments: dict[str, Any], _context) -> dict[str, Any]:
        nonlocal metatube_client
        if _context is not None:
            _context.cancellation.raise_if_cancelled()
        if proposed:
            raise ToolPipelineError(
                "复核决定提交后不能继续读取证据", code="decision_already_proposed"
            )
        index = _validate_index(arguments.get("candidate_index"), candidates)
        candidate = candidates[index]
        provider = _candidate_provider(candidate)
        media_type = str(candidate.get("media_type") or "").strip().lower()
        tmdb_id = str(candidate.get("tmdb_id") or "").strip()
        if provider == "clean_title":
            if not nsfw_clean_review_enabled():
                inspected_candidates[index] = False
                return {"ok": False, "status": "not_authorized",
                        "summary": "未授权光鸭 NSFW 清洗入库，保留人工确认"}
            evidence = inspect_nsfw_clean_candidate(payload, candidate)
            inspected_candidates[index] = bool(evidence["ok"])
            evidence["data"]["candidate_index"] = index
            return evidence
        if provider == "metatube":
            source_provider, separator, item_id = str(
                candidate.get("external_id") or ""
            ).strip().partition(":")
            if media_type != "movie" or not separator or not source_provider or not item_id:
                return {"ok": False, "status": "unsupported_candidate",
                        "summary": "MetaTube 冻结身份不完整，保留人工确认"}
            if index not in inspected_details:
                projected: dict[str, Any] = {"found": False}
                try:
                    if metatube_client is None:
                        endpoint = (
                            config.get("GY_ORGANIZE_NSFW_METATUBE_ENDPOINT", "") or ""
                        ).strip()
                        rules = payload.get("rules")
                        frozen_endpoint = (
                            str(rules.get("nsfw_metatube_endpoint") or "").strip()
                            if isinstance(rules, dict) else ""
                        )
                        if frozen_endpoint and frozen_endpoint.rstrip("/") != endpoint.rstrip("/"):
                            raise MetaTubeError("MetaTube 配置已变化")
                        metatube_client = MetaTubeClient(
                            endpoint,
                            config.get("GY_ORGANIZE_NSFW_METATUBE_TOKEN", "") or "",
                            timeout=config.get_int("GY_ORGANIZE_NSFW_TIMEOUT_SECONDS", 8),
                        )
                    detail = metatube_client.get_movie(source_provider, item_id)
                    evidence = _metatube_projection(detail.raw)
                    if not contains_sensitive_credential(evidence):
                        projected = {"found": True, **evidence}
                except MetaTubeIdentityMismatch:
                    # 失败证据只绑定冻结候选，不投影其他条目的内容。
                    projected["identity_mismatch"] = True
                except (MetaTubeError, ValueError):
                    # 不把上游异常文本、服务地址或认证字段送给模型。
                    pass
                inspected_details[index] = projected
            projected = inspected_details[index]
            inspected_candidates[index] = bool(
                projected["found"]
                and projected.get("external_id") == f"{source_provider}:{item_id}"
                and projected.get("number")
            )
            return {
                "ok": inspected_candidates[index],
                "status": "success" if inspected_candidates[index] else "not_found",
                "summary": (
                    "已读取 MetaTube 冻结候选详情；仍需核对源文件并排除冲突"
                    if inspected_candidates[index] else "MetaTube 详情不足或身份不符，保留人工确认"
                ),
                "data": {"candidate_index": index, **projected},
            }
        if provider != "tmdb" or media_type not in {"movie", "tv"} or not tmdb_id:
            inspected_candidates[index] = False
            return {
                "ok": False,
                "status": "unsupported_candidate",
                "summary": "该候选不属于已支持的 TMDB、MetaTube 核验或光鸭清洗范围",
                "data": {"candidate_index": index, "provider": provider},
            }
        assert scraper is not None
        if index in inspected_details:
            projected = inspected_details[index]
            return {"ok": inspected_candidates[index], "status": "success" if inspected_candidates[index] else "not_found",
                    "summary": "已复用当前案例的候选证据",
                    "data": {"candidate_index": index, **projected, "source_evidence": source_evidence.get(index, {}),
                             "seasons": [value for (candidate_index, _season), value in season_details.items() if candidate_index == index]}}
        try:
            detail = scraper.get_detail(tmdb_id, media_type)
        except (ProviderUnavailable, ProviderTimeout, ProviderRateLimited) as exc:
            candidate_retry_delays[index] = max(60, exc.retry_after)
            detail = {}
        if not detail:
            delay = scraper.metadata_retry_after_seconds(tmdb_id, media_type)
            if delay:
                candidate_retry_delays[index] = max(60, delay, candidate_retry_delays.get(index, 0))
        if str(detail.get("id") or "") == tmdb_id:
            enriched, valid = scraper._enrich_candidate_for_scoring({"id": tmdb_id}, media_type)
            if valid:
                alias_verified.add(index)
                detail = {**detail, **enriched}
            if media_type == "movie":
                credited = scraper.get_detail_with_credits(tmdb_id, media_type)
                if str(credited.get("id") or "") == tmdb_id:
                    detail = {**detail, "credits": credited.get("credits"),
                              "runtime": credited.get("runtime", detail.get("runtime"))}
        projected = _detail_projection(detail, media_type=media_type)
        if contains_sensitive_credential(projected):
            projected = _detail_projection({}, media_type=media_type)
        inspected_candidates[index] = bool(
            projected["found"] and str(projected["id"]) == tmdb_id
        )
        inspected_details[index] = projected
        if inspected_candidates[index]:
            evidence = source_candidate_evidence(scraper, payload, candidate, detail)
            if contains_sensitive_credential(evidence):
                inspected_candidates[index] = False
                return {"ok": False, "status": "unsafe_evidence", "summary": "来源证据包含敏感信息，保留人工确认"}
            source_evidence[index] = evidence
            detail_digests[index] = _evidence_digest(detail)
            declared_seasons[index] = {
                item["season_number"]: item for item in detail.get("seasons") or []
                if isinstance(item, dict) and type(item.get("season_number")) is int
            }
            # 季清单只能补足逐集边界，无法修复片名、年份、来源身份或冻结位置冲突。
            # 复用最终审核规则，保留显式 inspect_season 和执行前独立重验。
            if media_type == "tv" and validate_tmdb_selection(index)[0] == "episode_boundary_unverified":
                seasons = {item["effective_position"]["season"] for item in evidence["files"]}
                for season in sorted(value for value in seasons if type(value) is int):
                    inspect_season({"candidate_index": index, "season": season}, _context)
        return {
            "ok": inspected_candidates[index],
            "status": "success" if inspected_candidates[index] else "not_found",
            "summary": "候选详情已核对" if inspected_candidates[index] else "候选详情不可用",
            "data": {"candidate_index": index, **projected, "source_evidence": source_evidence.get(index, {}),
                     "seasons": [value for (candidate_index, _season), value in season_details.items() if candidate_index == index]},
        }

    def inspect_season(arguments: dict[str, Any], _context) -> dict[str, Any]:
        if _context is not None:
            _context.cancellation.raise_if_cancelled()
        if proposed:
            raise ToolPipelineError(
                "复核决定提交后不能继续读取证据", code="decision_already_proposed"
            )
        index = _validate_index(arguments.get("candidate_index"), candidates)
        season_value: Any = arguments.get("season")
        season = int(season_value)
        if not 0 <= season <= 99:
            raise ValueError("季号超出允许范围")
        candidate = candidates[index]
        if (
            _candidate_provider(candidate) != "tmdb"
            or str(candidate.get("media_type") or "").strip().lower() != "tv"
        ):
            return {
                "ok": False,
                "status": "invalid_media_type",
                "summary": "该候选不是可核对季集的 TMDB 剧集",
                "data": {"candidate_index": index, "season": season},
            }
        assert scraper is not None
        key = (index, season)
        if key in season_details:
            projected = season_details[key]
        else:
            tmdb_id = str(candidate.get("tmdb_id") or "").strip()
            try:
                detail = scraper.get_tv_season_detail(tmdb_id, season)
            except (ProviderUnavailable, ProviderTimeout, ProviderRateLimited) as exc:
                season_retry_delays[key] = max(60, exc.retry_after)
                detail = {}
            if not detail:
                delay = scraper.metadata_retry_after_seconds(tmdb_id, "tv", season)
                if delay:
                    season_retry_delays[key] = max(60, delay, season_retry_delays.get(key, 0))
            projected = _season_projection(detail, season=season, tmdb_id=tmdb_id)
            if contains_sensitive_credential(projected):
                projected = _season_projection({}, season=season)
            season_details[key] = projected
        inspected_seasons[key] = set(projected["episode_numbers"]) if projected["identity_complete"] else set()
        return {
            "ok": bool(projected["identity_complete"]),
            "status": "success" if projected["identity_complete"] else "incomplete",
            "summary": f"第 {season} 季逐集证据已核对" if projected["identity_complete"] else f"第 {season} 季详情缺失或不完整",
            "data": {"candidate_index": index, **projected},
        }

    def propose_decision(arguments: dict[str, Any], _context) -> dict[str, Any]:
        nonlocal decision_request
        if proposed:
            raise ToolPipelineError("复核决定已提交", code="decision_already_proposed")
        decision = str(arguments.get("decision") or "").strip().lower()
        candidate_index = int(arguments.get("candidate_index", -1))
        confidence = max(0.0, min(float(arguments.get("confidence") or 0.0), 1.0))
        reason_code = _normalized_reason_code(arguments.get("reason_code"))
        summary = str(arguments.get("summary") or "").strip()[:500]
        if decision not in {"approve", "abstain"}:
            raise ValueError("复核决定无效")
        if decision == "approve":
            _validate_index(candidate_index, candidates)
            # 同批取证即使已经执行，也没有出现在生成这条建议的模型请求中。
            decision_request = model_adapter.request
        else:
            candidate_index = -1
        proposed.update({
            "decision": decision,
            "candidate_index": candidate_index,
            "confidence": confidence,
            "reason_code": reason_code,
            "summary": summary or ("证据一致" if decision == "approve" else "证据不足"),
        })
        return {
            "ok": True,
            "status": "accepted",
            "summary": "复核建议已记录；尚未执行任何写操作",
            "data": {"decision": decision},
        }

    def validate_tmdb_selection(index: int) -> tuple[str, dict[str, Any]]:
        candidate = candidates[index]
        projected = inspected_details.get(index) or {}
        evidence = source_evidence.get(index) or {}
        resolution: dict[str, Any] = {
            "identity": evidence.get("identity", "unavailable"),
            "position": evidence.get("position", "unresolved"),
            "missing_evidence": [],
        }
        if not inspected_candidates.get(index, False):
            reason = "candidate_not_revalidated"
        else:
            verified_titles = {
                _normalized_title(value)
                for value in (projected.get("title"), projected.get("original_title"), *projected.get("aliases", []))
                if value
            }
            title = _normalized_title(candidate.get("title"))
            year = str(candidate.get("year") or "").strip()[:4]
            detail_year = str(projected.get("date") or "")[:4]
            if not title or title not in verified_titles:
                reason = "candidate_title_mismatch"
                resolution["identity"] = "conflict"
            elif year and detail_year and year != detail_year:
                reason = "candidate_year_mismatch"
                resolution["identity"] = "conflict"
            elif evidence.get("identity") != "verified":
                reason = next(iter(evidence.get("identity_reasons") or []), "source_identity_unverified")
            elif evidence.get("position_reasons"):
                reason = evidence["position_reasons"][0]
            elif candidate.get("media_type") == "tv":
                positions = [item["effective_position"] for item in evidence.get("files") or []]
                if not positions or any(item["season"] is None or item["episode"] is None for item in positions):
                    reason = "episode_position_incomplete"
                elif any(item["episode"] not in inspected_seasons.get((index, item["season"]), set()) for item in positions):
                    reason = "episode_boundary_unverified"
                else:
                    reason = ""
                    resolution["position"] = "verified"
            else:
                reason = ""
        if reason:
            resolution["missing_evidence"] = [reason]
            if reason == "episode_boundary_unverified":
                missing_seasons = {item["effective_position"]["season"] for item in evidence.get("files") or []
                                   if item["effective_position"]["episode"] not in inspected_seasons.get(
                                       (index, item["effective_position"]["season"]), set())}
                resolution["position"] = "unavailable" if any(season_retry_delays.get((index, season), 0)
                                                             for season in missing_seasons) else "unresolved"
        if resolution["position"] == "pending":
            resolution["position"] = "unresolved"
        return reason, resolution

    def competitor_excluded(index: int) -> bool:
        if not inspected_candidates.get(index) or _candidate_provider(candidates[index]) != "tmdb":
            return False
        evidence = source_evidence[index]
        detail = inspected_details[index]
        reasons = evidence["identity_reasons"]
        if "source_tmdb_marker_conflict" in reasons:
            return True  # 所选候选已另行通过相同来源标记检查。
        if "source_title_mismatch" in reasons and index in alias_verified and not detail["aliases_truncated"]:
            return True
        is_tv = candidates[index].get("media_type") == "tv"
        if "source_year_mismatch" in reasons and re.fullmatch(r"[0-9]{4}", detail["date"][:4]):
            if not is_tv:
                return True
            if not evidence["position_reasons"] and all(
                re.fullmatch(r"[0-9]{4}", str(declared_seasons[index].get(
                    row["effective_position"]["season"], {},
                ).get("air_date") or "")[:4]) for row in evidence["files"]
            ):
                return True
        if not is_tv or reasons or evidence["position_reasons"]:
            return False
        for row in evidence["files"]:
            season, episode = (row["effective_position"][key] for key in ("season", "episode"))
            season_detail = season_details.get((index, season), {})
            count = declared_seasons[index].get(season, {}).get("episode_count")
            if (type(count) is int and season_detail.get("identity_complete")
                    and count == len(season_detail["episode_numbers"])
                    and episode not in season_detail["episode_numbers"]):
                return True
        return False

    def unambiguous_identity(index: int, inspected: set[int] | None = None) -> bool:
        if payload.get("candidate_coverage_incomplete"):
            return False
        selected = candidates[index]
        return all(
            other == index or (
                _candidate_provider(item), item.get("media_type"), item.get("tmdb_id")
            ) == (
                _candidate_provider(selected), selected.get("media_type"), selected.get("tmdb_id")
            ) or ((inspected is None or other in inspected) and competitor_excluded(other))
            for other, item in enumerate(candidates)
        )

    def identity_validation(index: int) -> dict:
        if index not in detail_digests:
            return {}
        scope = tmdb_competition_scope(payload, index)
        return {"metadata_digest": detail_digests[index], **({"competition_scope": scope} if scope else {})}

    reuse_key, file_snapshots = _identity_reuse_key(payload, settings) if discovery_scraper is not None else ("", {})
    identity_cache = discovery_scraper.recognition_review_identity_cache if discovery_scraper is not None else {}
    identity_lock = discovery_scraper.recognition_review_identity_lock if discovery_scraper is not None else threading.RLock()
    now = time.monotonic()
    with identity_lock:
        for key in list(identity_cache):
            if now - float(identity_cache[key].get("created_at", 0)) >= 300:
                identity_cache.pop(key, None)
        cached = copy.deepcopy(identity_cache.get(reuse_key)) if reuse_key else None
    if cached is not None:
        previous_files = cached.get("file_snapshots") or {}
        unchanged = all(key not in previous_files or previous_files[key] == value for key, value in file_snapshots.items())
        index = next((index for index, candidate in enumerate(candidates)
                      if str(candidate.get("tmdb_id") or "") == cached.get("tmdb_id")), None)
        if unchanged and index is not None:
            inspect_case({}, None)
            inspect_candidate({"candidate_index": index}, None)
            guard_failure, resolution = validate_tmdb_selection(index)
            same_identity = not guard_failure and detail_digests.get(index) == cached.get("metadata_digest")
            if same_identity:
                for other in range(len(candidates)):
                    if other != index:
                        inspect_candidate({"candidate_index": other}, None)
            if same_identity and unambiguous_identity(index):
                with identity_lock:
                    current = identity_cache.get(reuse_key)
                    if current is not None and current.get("metadata_digest") == cached.get("metadata_digest"):
                        snapshots = {**current.get("file_snapshots", {}), **file_snapshots}
                        if len(snapshots) > MAX_REVIEW_CASE_FILES:
                            identity_cache.pop(reuse_key, None)
                        else:
                            current["file_snapshots"] = snapshots
                return RecognitionReviewDecision(
                    status="approved", candidate_index=index, confidence=float(cached["confidence"]),
                    reason_code="verified_identity_reused", entry_mode="verified_identity_reuse",
                    summary="已复用同批作品身份，并重新核验当前文件与有效季集",
                    model=str(cached.get("model") or ""), resolution=resolution,
                    file_validation=_file_validation(payload, source_evidence[index]["files"]),
                    identity_validation=identity_validation(index),
                    duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                )
        with identity_lock:
            identity_cache.pop(reuse_key, None)

    case_schema = {"type": "object", "properties": {"prepare_tv": {"type": "boolean"}},
                   "additionalProperties": False}
    index_schema = {
        "type": "object",
        "properties": {"candidate_index": {"type": "integer", "minimum": 0, "maximum": 2}},
        "required": ["candidate_index"],
        "additionalProperties": False,
    }
    season_schema = {
        "type": "object",
        "properties": {
            "candidate_index": {"type": "integer", "minimum": 0, "maximum": 2},
            "season": {"type": "integer", "minimum": 0, "maximum": 99},
        },
        "required": ["candidate_index", "season"],
        "additionalProperties": False,
    }
    decision_schema = {
        "type": "object",
        "properties": {
            "decision": {"type": "string", "enum": ["approve", "abstain"]},
            "candidate_index": {"type": "integer", "minimum": -1, "maximum": 2},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "reason_code": {"type": "string", "minLength": 2, "maxLength": 80},
            "summary": {"type": "string", "minLength": 2, "maxLength": 500},
        },
        "required": ["decision", "candidate_index", "confidence", "reason_code", "summary"],
        "additionalProperties": False,
    }
    specs = (
        KernelToolSpec(
            name="recognition.inspect_case",
            domain="recognition",
            description="先读取冻结文件、季集和候选。prepare_tv=true 可一并核对唯一 TMDB 剧集及本批命中集，其他候选仍按原流程检查。",
            input_schema=case_schema,
            effect=ToolEffect.READ,
            examples=("查看待确认案例", "核对文件和冻结候选"),
            read=inspect_case,
        ),
        KernelToolSpec(
            name="recognition.inspect_candidate",
            domain="recognition",
            description="核验冻结候选：TMDB一次读取详情、别名、来源身份证据和宿主推断位置，为通过初核的剧集准备相关季的逐集资料；电影含片长/演职员。MetaTube须逐个读取所有冻结冲突候选；clean_title仅核对服务器清洗证据。",
            input_schema=index_schema,
            effect=ToolEffect.READ,
            examples=("核对候选 0", "读取候选详情"),
            read=read_candidate,
        ),
        KernelToolSpec(
            name="recognition.inspect_season",
            domain="recognition",
            description="读取冻结 TMDB 剧集候选某季的真实逐集ID、标题和播出日期，标出数据缺失/截断；inspect_candidate已给出所需季证据时无需重复读取。",
            input_schema=season_schema,
            effect=ToolEffect.READ,
            examples=("核对候选 0 的第 1 季", "检查剧集边界"),
            read=inspect_season,
        ),
        KernelToolSpec(
            name="recognition.propose_review_decision",
            domain="recognition",
            description="提交一次结构化复核建议。approve 仅选择冻结候选；abstain 保留人工确认。不会写文件。",
            input_schema=decision_schema,
            effect=ToolEffect.READ,
            examples=("提交复核决定", "证据不足时放弃自动确认"),
            read=propose_decision,
        ),
    )
    state_store = InMemorySessionStateStore()
    catalog = ToolCatalog(specs)
    pipeline = ToolPipeline(
        catalog=catalog,
        state_store=state_store,
        projector=projector,
    )
    model_adapter = _ReviewModel(OpenAICompatibleModelAdapter(settings))
    session = AgentSession(
        model=model_adapter,
        catalog=catalog,
        model_tools=tuple(tool.name for tool in specs),
        pipeline=pipeline,
        state_store=state_store,
        journal=None,
        limits=SessionLimits(
            max_model_rounds=6,
            max_tool_calls=8,
            max_output_tokens=512,
            context_window_tokens=16_384,
        ),
        system_prompt=_SYSTEM_PROMPT,
    )
    tool_calls = 0
    failure_code = ""
    try:
        agent_input = AgentInput(
            message=(
                "复核当前待确认媒体。请按协议调用工具核对全部证据，"
                "最后提交 approve 或 abstain。"
            ),
            owner="internal-recognition-review",
            session_id=f"review-{secrets.token_urlsafe(10)}",
            channel="internal",
        )
        # 至少容纳两次实际网络空闲等待（含 30 秒下限），整次复核最长 90 秒。
        timeout = min(90, network_idle_timeout_seconds(settings.timeout_seconds) * 2 + 10)

        async def consume() -> None:
            nonlocal tool_calls, failure_code
            async for event in session.run(agent_input):
                if event.type is AgentEventType.TOOL_STARTED:
                    tool_calls += 1
                elif event.type is AgentEventType.TURN_FAILED:
                    failure_code = str(event.payload.get("code") or "turn_failed")[:80]
                elif event.type is AgentEventType.TURN_CANCELLED:
                    failure_code = "cancelled"

        await asyncio.wait_for(consume(), timeout=timeout)
    finally:
        if scraper is not None and scraper is not discovery_scraper:
            scraper.close()
        if metatube_client is not None:
            metatube_client.close()

    elapsed_ms = max(0, int((time.monotonic() - started) * 1000))
    model_name = (settings.model or "")[:200]
    review_evidence = []
    for position, detail in sorted(inspected_details.items()):
        if _candidate_provider(candidates[position]) != "metatube":
            continue
        if detail.get("identity_mismatch"):
            review_evidence.append({"candidate_index": position, "frozen_identity_matches": False})
            continue
        if not detail.get("found"):
            continue
        review_evidence.append({
            "candidate_index": position,
            "frozen_identity_matches": detail["external_id"] == str(
                candidates[position].get("external_id") or ""
            ).strip(),
            "source_number_matches": bool(
                metatube_source.get("number") == detail["number"] and detail["number"]
            ),
            **{key: detail[key] for key in (
                "source_provider", "external_id", "number", "year", "release_date",
                "actors", "actors_truncated", "maker", "label", "director", "series",
            )},
        })
    observed_resolution = {}
    if len(source_evidence) == 1:
        _, observed_resolution = validate_tmdb_selection(next(iter(source_evidence)))
    metadata_retry_after = max((*candidate_retry_delays.values(), *season_retry_delays.values()), default=0)
    if not proposed:
        return RecognitionReviewDecision(
            status="failed",
            reason_code="model_no_decision",
            summary="模型未提交结构化复核决定",
            model=model_name,
            tool_calls=tool_calls,
            duration_ms=elapsed_ms,
            failure_code=failure_code or "missing_decision",
            evidence=review_evidence,
            resolution=observed_resolution,
            retryable=model_adapter.retryable or metadata_retry_after > 0,
            retry_after_seconds=max(60 if model_adapter.retryable else 0, metadata_retry_after),
        )
    if proposed["decision"] != "approve":
        return RecognitionReviewDecision(
            status="abstained",
            candidate_index=None,
            confidence=float(proposed["confidence"]),
            reason_code=str(proposed["reason_code"]),
            summary=str(proposed["summary"]),
            model=model_name,
            tool_calls=tool_calls,
            duration_ms=elapsed_ms,
            evidence=review_evidence,
            resolution=observed_resolution,
            retryable=metadata_retry_after > 0,
            retry_after_seconds=metadata_retry_after,
        )

    index = int(proposed["candidate_index"])
    candidate = candidates[index]
    provider = _candidate_provider(candidate)
    confidence = float(proposed["confidence"])
    visible = _visible_review_reads(decision_request)
    case_reads = visible["recognition.inspect_case"]
    candidate_reads = {item["candidate_index"]: item for item in visible["recognition.inspect_candidate"]}
    guard_failure = ""
    resolution = observed_resolution
    if not case_reads:
        guard_failure = "case_not_inspected"
    elif confidence < _MIN_APPROVAL_CONFIDENCE:
        guard_failure = "confidence_below_gate"
    elif provider == "clean_title":
        if not nsfw_clean_review_enabled():
            guard_failure = "nsfw_clean_not_authorized"
        elif index not in candidate_reads or not inspected_candidates.get(index, False):
            guard_failure = "candidate_not_revalidated"
        else:
            evidence = inspect_nsfw_clean_candidate(payload, candidate)
            if not evidence["ok"]:
                guard_failure = evidence["reason_code"]
    elif provider == "metatube":
        guard_failure = _metatube_approval_failure(
            candidates, index, inspected_details, metatube_source
        )
        if not guard_failure and len(candidate_reads) != len(candidates):
            guard_failure = "metatube_details_unavailable"
    elif provider != "tmdb":
        guard_failure = "provider_not_revalidated"
    else:
        guard_failure, resolution = validate_tmdb_selection(index)
        prepared = any(
            item["candidate_index"] == index and item["verified"] is True
            for case in case_reads if not case.get("inspect_candidate_required")
            for item in case["prepared_candidates"]
        )
        if not guard_failure and not prepared:
            read = candidate_reads.get(index)
            if read is None:
                guard_failure = "candidate_not_revalidated"
            elif candidate.get("media_type") == "tv" and len(read.get("file_episodes", ())) != len(frozen_files):
                visible_seasons = {item["season"] for item in read["seasons"] if item["identity_complete"]}
                visible_seasons.update(item["season"] for item in visible["recognition.inspect_season"]
                                       if item["candidate_index"] == index and item["identity_complete"])
                if any(item["effective_position"]["season"] not in visible_seasons
                       for item in source_evidence[index]["files"]):
                    guard_failure = "candidate_not_revalidated"
        reviewed = set(candidate_reads)
        reviewed.update(item["candidate_index"] for case in case_reads for item in case["prepared_candidates"])
        if not guard_failure and not unambiguous_identity(index, reviewed):
            guard_failure = "competing_candidates_unresolved"
    if guard_failure:
        retry_after = 0
        if guard_failure == "candidate_not_revalidated":
            retry_after = candidate_retry_delays.get(index, 0)
        elif guard_failure == "episode_boundary_unverified":
            retry_after = max((delay for (candidate_index, _season), delay in season_retry_delays.items()
                               if candidate_index == index), default=0)
        elif guard_failure == "competing_candidates_unresolved":
            retry_after = metadata_retry_after
        return RecognitionReviewDecision(
            status="abstained",
            candidate_index=None,
            confidence=confidence,
            reason_code=guard_failure,
            summary="Agent 建议未通过确定性复核门，已保留人工确认",
            model=model_name,
            tool_calls=tool_calls,
            duration_ms=elapsed_ms,
            evidence=review_evidence,
            resolution=resolution,
            retryable=retry_after > 0,
            retry_after_seconds=retry_after,
        )
    if reuse_key and unambiguous_identity(index) and resolution.get("identity") == "verified" and resolution.get("position") == "verified":
        with identity_lock:
            if len(identity_cache) >= 64:
                identity_cache.pop(next(iter(identity_cache)))
            identity_cache[reuse_key] = {
                "created_at": time.monotonic(), "tmdb_id": str(candidate.get("tmdb_id") or ""),
                "metadata_digest": detail_digests[index], "file_snapshots": file_snapshots,
                "model": model_name, "confidence": confidence,
            }
    return RecognitionReviewDecision(
        status="approved",
        entry_mode="clean_title" if provider == "clean_title" else "",
        candidate_index=index,
        confidence=confidence,
        reason_code=str(proposed["reason_code"]),
        summary=str(proposed["summary"]),
        model=model_name,
        tool_calls=tool_calls,
        duration_ms=elapsed_ms,
        evidence=review_evidence,
        resolution=resolution,
        file_validation=_file_validation(payload, source_evidence.get(index, {}).get("files", [])),
        identity_validation=identity_validation(index),
    )


def _discovery_abstention(reason_code: str, summary: str = "", *, retry_after_seconds: int = 0) -> RecognitionReviewDecision:
    return RecognitionReviewDecision(
        status="abstained", reason_code=reason_code, summary=summary or _DISCOVERY_SUMMARIES[reason_code],
        retryable=retry_after_seconds > 0,
        retry_after_seconds=max(60, retry_after_seconds) if retry_after_seconds > 0 else 0,
    )


def _discovery_title_key(title: str) -> str:
    key = _normalized_title(title)
    if (key.isdigit() or key in _GENERIC_FILENAME_IDENTITY_HINTS
            or _low_information_query(title) or not title_hint_from_path(title)):
        return ""
    return key


def _verify_discovered_candidates(
    scraper: TMDBScraper, candidates: list[Candidate], *, media_type: str, year: str,
    required_titles: set[str], episodes_by_season: dict[int, set[int]], file_count: int, explicit_tmdb_id: str,
) -> RecognitionReviewDecision:
    title_field, original_field, date_field = (
        ("name", "original_name", "first_air_date") if media_type == "tv"
        else ("title", "original_title", "release_date")
    )
    selected: dict[str, Any] | None = None
    seen_ids: set[str] = set()
    misses = {"no_candidate": ""}
    for candidate in candidates[:_MAX_CANDIDATES]:
        if candidate.provider != "tmdb" or candidate.media_type != media_type:
            continue
        if year and candidate.year and candidate.year != year:
            misses["candidate_year_mismatch"] = ""
            continue
        try:
            tmdb_id = normalize_tmdb_id(candidate.tmdb_id)
        except ValueError:
            continue
        if explicit_tmdb_id and tmdb_id != explicit_tmdb_id:
            misses["discovery_tmdb_marker_conflict"] = ""
            continue
        if tmdb_id in seen_ids:
            continue
        seen_ids.add(tmdb_id)

        # 只传请求身份，让缓存中的真实详情独立证明标题、别名和年份。
        detail, verified = scraper._enrich_candidate_for_scoring({"id": tmdb_id}, media_type)
        title = str(detail.get(title_field) or "").strip()
        if not verified or not title:
            return _discovery_abstention(
                "candidate_not_revalidated", retry_after_seconds=scraper.metadata_retry_after_seconds(tmdb_id, media_type),
            )
        aliases = {
            _normalized_title(value)
            for value in (title, detail.get(original_field), *_candidate_aliases(detail))
        }
        if not required_titles <= aliases:
            misses["candidate_title_mismatch"] = ""
            continue
        try:
            detail_year = date.fromisoformat(str(detail.get(date_field) or "")).isoformat()[:4]
        except ValueError:
            return _discovery_abstention("candidate_not_revalidated")
        if any(expected and detail_year != expected for expected in (year, candidate.year)):
            misses["candidate_year_mismatch"] = ""
            continue

        # 逐季读取真实集号，全组检查成员资格，即使季集映射关闭也必须通过。
        for season, episodes in episodes_by_season.items():
            season_detail = scraper.get_tv_season_detail(tmdb_id, season)
            rows = season_detail.get("episodes")
            if (season_detail.get("season_number") != season or not isinstance(rows, list)
                    or any(not isinstance(row, dict) or type(row.get("episode_number")) is not int
                           or row.get("season_number", season) != season for row in rows)):
                return _discovery_abstention(
                    "discovery_season_unavailable", f"无法核验 TMDB 的 S{season:02d} 逐集详情，请稍后重试。",
                    retry_after_seconds=scraper.metadata_retry_after_seconds(tmdb_id, "tv", season) if not season_detail else 0,
                )
            projected = _season_projection(season_detail, season=season, tmdb_id=tmdb_id)
            if not projected["complete"]:
                return _discovery_abstention(
                    "discovery_season_unavailable", f"TMDB 的 S{season:02d} 逐集详情不完整，保留人工确认。",
                )
            missing = episodes.difference(projected["episode_numbers"])
            if missing:
                label = f"S{season:02d}E{min(missing):02d}"
                misses["episode_boundary_unverified"] = f"TMDB 季详情未记录 {label}，请手动核对该集。"
                break
        else:
            if selected is not None:
                return _discovery_abstention("discovery_ambiguous")
            selected = {
                "provider": "tmdb", "external_id": tmdb_id, "tmdb_id": tmdb_id,
                "media_type": media_type, "title": title, "year": detail_year,
                "score": candidate.score, "support": file_count,
                "genre_ids": list(candidate.metadata.get("genre_ids") or []),
            }

    if selected is None:
        reason = next(reason for reason in _DISCOVERY_MISS_REASONS if reason in misses)
        return _discovery_abstention(reason, misses[reason])
    return RecognitionReviewDecision(
        status="approved", candidate_index=0, confidence=1.0,
        reason_code="tmdb_discovery_verified", summary="已补搜并核验全组 TMDB 候选，等待人工确认",
        discovered_candidates=[selected],
    )


def _discover_tmdb_candidate(
    payload: dict[str, Any], discovery_scraper: TMDBScraper | None,
) -> RecognitionReviewDecision:
    files = payload["files"]
    directory = str(payload.get("directory") or "")
    names = [item["name"].strip() for item in files]
    if (not _model_visible_payload_is_safe(payload, [])
            or any(contains_sensitive_credential(value) for value in (directory, *names))):
        return _discovery_abstention("unsafe_input")

    explicit_ids: set[str] = set()
    for value in (directory, *names):
        marker_id, conflict = _resolve_explicit_tmdb_marker(value, nearest_first=True)
        if conflict:
            return _discovery_abstention("discovery_tmdb_marker_conflict")
        if marker_id:
            try:
                explicit_ids.add(normalize_tmdb_id(marker_id))
            except ValueError:
                return _discovery_abstention("discovery_tmdb_marker_conflict")
    if len(explicit_ids) > 1:
        return _discovery_abstention("discovery_tmdb_marker_conflict")
    explicit_tmdb_id = next(iter(explicit_ids), "")

    contexts = [extract_recognition_context(name, directory) for name in names]
    media_type = contexts[0].media_type
    if any(context.media_type != media_type for context in contexts):
        return _discovery_abstention("discovery_media_type_conflict")
    if any(parse_release_position(name, file_context=media_type == "tv").get("episode_end") is not None for name in names):
        return _discovery_abstention("discovery_multi_episode_file")
    years = {year for context in contexts for year in (context.filename_year, context.folder_year) if year}
    if len(years) > 1:
        return _discovery_abstention("discovery_year_conflict")
    year = next(iter(years), "")

    filename_titles: dict[str, str] = {}
    folder_titles: dict[str, str] = {}
    required_titles: set[str] = set()
    episodes_by_season: dict[int, set[int]] = {}
    for item, context in zip(files, contexts, strict=True):
        title = context.filename_title
        key = _discovery_title_key(title)
        folder_key = _discovery_title_key(context.folder_title)
        if folder_key:
            folder_titles.setdefault(folder_key, context.folder_title)
        if key:
            filename_titles.setdefault(key, title)
        if not (key or folder_key):
            return _discovery_abstention("discovery_source_title_missing")
        required_titles.add(key or folder_key)

        season, episode = context.season, context.episode
        for field_name, parsed in (("season", season), ("episode", episode)):
            frozen = item.get(field_name)
            if frozen not in (None, "") and (not str(frozen).isdecimal() or int(frozen) != parsed):
                return _discovery_abstention("discovery_episode_position_conflict")
        if media_type == "tv":
            if season is None or not 0 <= season <= 99 or episode is None or episode < 1:
                return _discovery_abstention("episode_position_incomplete")
            episodes_by_season.setdefault(season, set()).add(episode)

    # 同目录的标题可以给无标题文件补证据，但不能掩盖两个不同的文件名标题。
    if len(filename_titles) > 1 or len(folder_titles) > 1:
        return _discovery_abstention("discovery_source_title_conflict")
    scraper = discovery_scraper if discovery_scraper is not None else TMDBScraper()
    try:
        best_miss = _discovery_abstention("no_candidate")
        searched: set[str] = set()
        for source_key, title in (*filename_titles.items(), *folder_titles.items()):
            query = scraper.clean_title(title)
            query_key = _discovery_title_key(query)
            if not query_key or query_key in searched:
                continue
            if contains_sensitive_credential(query):
                return _discovery_abstention("unsafe_input")
            searched.add(query_key)
            # 与手动选片共用搜索缓存和真实候选格式，并保留网络失败状态。
            outcome = scraper._search_with_outcome(query, year, media_type)
            if outcome.status == "no_result":
                continue
            if outcome.status != "matched":
                return _discovery_abstention(
                    "discovery_search_not_configured" if outcome.status == "config_error"
                    else "discovery_search_unavailable",
                    retry_after_seconds=scraper.search_retry_after_seconds(query, year, media_type),
                )
            candidates = scraper._pick_best(query, year, media_type, list(outcome.results)).candidates
            decision = _verify_discovered_candidates(
                scraper, candidates, media_type=media_type, year=year,
                required_titles=required_titles | {source_key}, episodes_by_season=episodes_by_season,
                file_count=len(files), explicit_tmdb_id=explicit_tmdb_id,
            )
            if decision.approved:
                if not _model_visible_payload_is_safe(payload, decision.discovered_candidates):
                    return _discovery_abstention("unsafe_input")
                return replace(decision, file_validation=_file_validation(payload, [{
                    "source_position": {"season": context.season, "episode": context.episode},
                    "effective_position": {"season": context.season, "episode": context.episode},
                } for context in contexts]))
            if decision.reason_code not in _DISCOVERY_FALLBACK_REASONS:
                return decision
            if _DISCOVERY_MISS_REASONS.index(decision.reason_code) < _DISCOVERY_MISS_REASONS.index(best_miss.reason_code):
                best_miss = decision
        return best_miss
    finally:
        if discovery_scraper is None:
            scraper.close()


def _should_research_episodes(payload: dict, decision: RecognitionReviewDecision | None = None) -> bool:
    if not payload.get("candidates"):
        return False
    from app.modules.episode_research_service import episode_research_enabled
    if not episode_research_enabled() or str(payload.get("kind") or "guangya") != "guangya":
        return False
    if decision is not None and (decision.approved or decision.status != "abstained" or decision.retryable):
        return False
    if decision is not None and decision.reason_code in {"episode_boundary_unverified", "episode_position_incomplete"}:
        return True
    if (decision is not None and set(evidence_requirements(payload.get("evidence_requirements")))
            & {"episode_position", "release_order"}
            and decision.resolution.get("identity") == "verified"
            and decision.resolution.get("position") in {"unresolved", "pending"}):
        return True
    # 多个同名候选中可能有一个能直接满足标准季集：先保留原复核选择它的机会。
    # 只有单一候选的明确位置硬冲突才跳过不能改号的旧模型回合。
    tv_candidates = [item for item in payload.get("candidates", [])
                     if isinstance(item, dict) and item.get("media_type") == "tv"
                     and _candidate_provider(item) == "tmdb"]
    reason = str(payload.get("reason") or "")
    return len(tv_candidates) == 1 and any(marker in reason for marker in (
        "文件季号在 TMDB 中不存在", "文件集号超出 TMDB 记录范围",
    ))


def _research_episode_decision(payload: dict, *, coverage_payload: dict | None = None,
                               coverage_start: int = 0) -> RecognitionReviewDecision:
    from app.modules.episode_research_service import research_confirmation_episodes
    result = (research_confirmation_episodes(payload, coverage_payload=coverage_payload, coverage_start=coverage_start)
              if coverage_payload is not None else research_confirmation_episodes(payload))
    verified = result.get("status") == "verified"
    receipt = result.get("receipt") if verified else None
    mappings = result.get("proposal", {}).get("mappings", []) if verified else []
    return RecognitionReviewDecision(
        status="approved" if verified else "abstained",
        entry_mode="episode_research",
        candidate_index=receipt["candidate_index"] if isinstance(receipt, dict) else None,
        confidence=1.0 if verified else 0.0,
        reason_code=str(result.get("reason_code") or "episode_research_abstained"),
        summary=("已验证逐文件季集对应关系" if verified else
                 "今日季集研究额度已用完，已安排在额度重置后继续" if result.get("wait_kind") == "daily_budget" else
                 "研究依赖暂不可用，将按已保存的等待时间继续" if result.get("retryable") else
                 "研究证据不足或不可用，保留人工确认"),
        model=str(result.get("model") or ""),
        tool_calls=int(result.get("tool_calls") or 0), duration_ms=int(result.get("duration_ms") or 0),
        episode_research_receipt=receipt,
        resolution={
            "identity": "verified" if verified else "unresolved",
            "position": "verified" if verified else "unresolved",
            "missing_evidence": [] if verified else [str(result.get("reason_code") or "episode_research_abstained")],
        },
        retryable=result.get("retryable") is True,
        retry_after_seconds=int(result.get("retry_after_seconds") or 0),
        wait_kind=str(result.get("wait_kind") or ""),
        retry_at=str(result.get("retry_at") or ""),
        budget_date=str(result.get("budget_date") or ""),
        file_validation=[{**mapping, "snapshot": _evidence_digest(payload["files"][mapping["file_index"]])}
                         for mapping in mappings],
    )


def review_confirmation_payload(
    payload: dict[str, Any], *, discovery_scraper: TMDBScraper | None = None,
    checkpoint: dict[str, Any] | None = None,
    coverage_payload: dict | None = None, coverage_start: int = 0,
) -> RecognitionReviewDecision:
    """同步入口，供持久化后台 Worker 调用。异常一律收敛为人工回退。"""
    if not feature_gate.recognition_review_enabled():
        raise RecognitionReviewUnavailable("Agent 主动复核未启用或模型未配置")
    try:
        if len(payload.get("files") or []) > _MAX_FILES:
            from app.modules.recognition_review_cases import review_long_case
            check_competition = len(payload.get("candidates") or []) > 1
            if check_competition and checkpoint and checkpoint.get("competition_policy") != 1:
                checkpoint = None  # 旧分块结果未核验其它候选，从冻结文件重新验证。
            decision = review_long_case(payload, checkpoint=checkpoint, discovery_scraper=discovery_scraper)
            if check_competition and decision.continuation:
                decision = replace(decision, continuation={**decision.continuation, "competition_policy": 1})
            if decision.candidate_index is not None and decision.identity_validation.get("competition_scope"):
                decision = replace(decision, identity_validation={
                    **decision.identity_validation,
                    "competition_scope": tmdb_competition_scope(payload, decision.candidate_index),
                })
            return decision
        if (payload.get("review_only") is True and payload.get("discover_candidates") is True
                and can_discover_candidates(payload)):
            with bounded_tmdb_reads(deadline_at=time.monotonic() + 90, max_requests=16) as budget:
                decision = _discover_tmdb_candidate(payload, discovery_scraper)
                return _read_budget_decision(budget.exhausted) if budget.exhausted else decision
        if _should_research_episodes(payload):
            return _research_episode_decision(payload, coverage_payload=coverage_payload, coverage_start=coverage_start)
        decision = asyncio.run(
            _review_async(dict(payload), discovery_scraper=discovery_scraper)
            if discovery_scraper is not None else _review_async(dict(payload))
        )
        if _should_research_episodes(payload, decision):
            return _research_episode_decision(payload, coverage_payload=coverage_payload, coverage_start=coverage_start)
        return decision
    except asyncio.TimeoutError:
        return RecognitionReviewDecision(
            status="failed",
            reason_code="timeout",
            summary="Agent 复核超时，已保留人工确认",
            failure_code="timeout",
            retryable=True,
            retry_after_seconds=60,
        )
    except Exception as exc:  # 背景复核必须失败关闭
        logger.warning(
            "Agent 主动识别复核失败 type=%s", type(exc).__name__, exc_info=True
        )
        return RecognitionReviewDecision(
            status="failed",
            reason_code="runtime_error",
            summary="Agent 复核不可用，已保留人工确认",
            failure_code=type(exc).__name__,
        )
