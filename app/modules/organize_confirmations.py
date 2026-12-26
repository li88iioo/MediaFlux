"""Telegram 整理候选确认与安全重跑。

通知按钮只携带短 token；源文件快照、候选和整理规则均持久化在 SQLite。
用户确认后仍走 Organizer 的计划、冲突、日志、STRM 与媒体库刷新链路。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import secrets
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from sqlite3 import Row
from typing import Any, Callable, Iterable

from app import config, database as db
from app.agent import feature_gate
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.repositories.telegram_notifications import confirmation_notification_thread, obsolete_confirmation_retry
from app.clients.guangya import GuangYaClient, GuangYaFile, close_guangya_client
from app.config import get, get_bool
from app.logger import get_logger
from app.sensitive_data import redact_sensitive_text
from app.modules.directory_scrape import FixedMatchScraper
from app.modules.directory_scrape_errors import DirectoryScrapeConflictError, OrganizeWriteOutcomeUnknown
from app.modules.episode_research import EpisodeResearchError
from app.modules.nsfw import (
    MetaTubeDetailError,
    NsfwRecognizer,
    build_clean_title_candidate,
    extract_nsfw_identifier,
    normalize_code,
)
from app.modules.organize import (
    Organizer,
    OrganizeRules,
    enforce_fixed_organize_rules,
    organize_rules_snapshot,
    organize_rules_snapshot_changes,
    restore_organize_rules_snapshot,
)
from app.modules.organize_results import organize_handoff_downstream
from app.modules.recognition_review_evidence import evidence_requirements
from app.modules.scraper import MatchResult, TMDBScraper, extract_recognition_context
from app.modules.telegram_notification_center import (
    deserialize_notification_event,
    serialize_notification_event,
)
from app.modules.telegram_media_projection import read_organize_media_items
from app.notifier import (
    NOTIFICATION_SECTION_BREAK,
    NotificationAction,
    NotificationEvent,
    safe_int,
)

logger = get_logger(__name__)
WEB_CORRECTION_GUIDE = (
    "在 Web「整理日志 → 批量审阅光鸭待确认」勾选媒体组，"
    "点击「纠正识别」为整组文件一次选择作品。"
)
_WEB_SEASON_CORRECTION_GUIDE = (
    "请在 Web「整理日志 → 批量审阅光鸭待确认」勾选此组，"
    "点击「纠正识别」，按上面的 TMDB ID 选择作品、填写季号并预览。"
)
_CONFIRMATION_TTL_HOURS = 24
_MAX_CANDIDATES = 3
_DISPATCH_POLL_SECONDS = 1.0
_CONFIRMATION_MAINTENANCE_SECONDS = 5 * 60.0
_DELIVERY_LEASE_SECONDS = 120
_DELIVERY_RETRY_SECONDS = (2, 8, 30, 120, 600)
_REVIEW_RETRY_SECONDS = (60, 180)
_REVIEW_CONCURRENCY = 2
_review_slots = threading.BoundedSemaphore(_REVIEW_CONCURRENCY)
_review_claim_guard = threading.Lock()
_review_inflight: set[tuple[str, str]] = set()
_dispatch_guard = threading.Lock()
_dispatch_stop = threading.Event()
_dispatch_wakeup = threading.Event()
_dispatch_thread: threading.Thread | None = None
_dispatch_accepting = False
_review_guard = threading.Lock()
_review_stop = threading.Event()
_review_wakeup = threading.Event()
_review_thread: threading.Thread | None = None
_review_accepting = False
_rollup_guard = threading.Lock()
_rollup_after_id = 0
_TERMINAL_CONFIRMATION_STATUSES = frozenset({
    "completed", "failed", "expired", "cancelled",
})
_NOTIFICATION_SUPPRESSED_KEY = "_notification_suppressed"


class ConfirmationRetryableError(RuntimeError):
    """外部服务瞬时失败；可基于同一快照签发新的显式重试票据。"""


class _ChapterSeasonCorrectionRequired(DirectoryScrapeConflictError):
    """固定作品后，写入前的完整预演仍无法确定篇章所属季。"""


def _timestamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _confirmation_strm_debounce_seconds(payload: dict) -> int:
    """批量候选使用更长静默窗，合并连续人工确认的 STRM 后处理。"""
    rollup = payload.get("organize_rollup")
    actionable_groups = safe_int(
        rollup.get("actionable_groups") if isinstance(rollup, dict) else 0,
        0,
        minimum=0,
    )
    default_seconds = 30 if actionable_groups > 1 else 8
    configured = (
        get("GY_ORGANIZE_CONFIRM_STRM_DEBOUNCE_SECONDS", "") or ""
    ).strip()
    if not configured:
        return default_seconds
    try:
        return max(0, min(int(float(configured)), 30))
    except (TypeError, ValueError, OverflowError):
        return default_seconds


def _candidate_provider(candidate: dict) -> str:
    provider = str(candidate.get("provider") or "").strip().lower()
    if not provider and str(candidate.get("tmdb_id") or "").strip():
        provider = "tmdb"
    return provider


def _candidate_external_id(candidate: dict) -> str:
    return str(
        candidate.get("external_id") or candidate.get("tmdb_id") or ""
    ).strip()


def _valid_confirmation_candidate(candidate: object) -> bool:
    if not isinstance(candidate, dict):
        return False
    provider = _candidate_provider(candidate)
    external_id = _candidate_external_id(candidate)
    media_type = str(candidate.get("media_type") or "").strip().lower()
    if provider == "tmdb":
        return bool(str(candidate.get("tmdb_id") or "").strip() and media_type in {"movie", "tv"})
    if provider in {"metatube", "clean_title"}:
        return bool(external_id and media_type == "movie")
    return False


def _confirmation_candidates(group: dict) -> list[dict]:
    return [
        dict(candidate) for candidate in (group.get("candidates") or [])[:_MAX_CANDIDATES]
        if _valid_confirmation_candidate(candidate)
    ]


def semantic_candidate_category(candidate: dict) -> str:
    """把 provider、媒体大类与题材合并成用户可理解的候选身份。"""
    if _candidate_provider(candidate) in {"metatube", "clean_title"}:
        return "成人内容"
    media_type = str(candidate.get("media_type") or "").strip().lower()
    genre_ids = {
        int(value) for value in (candidate.get("genre_ids") or [])
        if str(value).isdigit()
    }
    if media_type == "movie":
        if 16 in genre_ids:
            return "电影 · 动画"
        if 99 in genre_ids:
            return "电影 · 纪录片"
        return "电影"
    if media_type == "tv":
        if 16 in genre_ids:
            return "剧集 · 动漫"
        if 99 in genre_ids:
            return "剧集 · 纪录片"
        if genre_ids.intersection({10763, 10764, 10767}):
            return "剧集 · 综艺"
        return "剧集"
    return "未知类型"


def _candidate_identity_label(candidate: dict) -> str:
    provider = _candidate_provider(candidate)
    external_id = _candidate_external_id(candidate)
    if provider == "metatube":
        return f"MetaTube {external_id}" if external_id else "MetaTube"
    if provider == "clean_title":
        return f"清洗标题 {external_id}" if external_id else "清洗标题"
    if provider == "tmdb":
        return f"TMDB {external_id}" if external_id else "TMDB"
    return external_id or "未知来源"


def _candidate_display_name(candidate: dict, fallback: str = "待确认媒体") -> str:
    return str(
        candidate.get("title") or _candidate_external_id(candidate) or fallback
    ).strip()


def _safe_label(candidate: dict, index: int) -> str:
    if _candidate_provider(candidate) == "clean_title":
        code = _candidate_external_id(candidate)
        return "清洗标题后入库" + (f" · {code}" if code else "")
    title = _candidate_display_name(candidate, f"候选 {index + 1}")
    if len(title) > 18:
        title = f"{title[:17].rstrip()}…"
    return f"{index + 1}  {title} · {_candidate_identity_label(candidate)}"


def _candidate_summary_lines(group: dict) -> tuple[str, ...]:
    lines: list[str] = []
    for index, candidate in enumerate(_confirmation_candidates(group)):
        title = _candidate_display_name(candidate, f"候选 {index + 1}")
        year = str(candidate.get("year") or "").strip()
        score = max(0.0, min(float(candidate.get("score") or 0.0), 1.0))
        support = max(0, int(candidate.get("support") or 0))
        heading = f"{index + 1}. {title}" + (f" ({year})" if year else "")
        identity = (
            f"{_candidate_identity_label(candidate)} · "
            f"{semantic_candidate_category(candidate)} · 匹配 {score:.0%}"
        )
        if support:
            identity += f" · 支持 {support} 个文件"
        lines.append(f"{heading}\n{identity}")
    return tuple(lines)

def _fingerprint(payload: dict) -> str:
    # 父任务/消息绑定只描述通知投影，不属于文件快照身份。重复发布同一
    # 候选时必须继续替代旧按钮，不能因新的汇总 task_id 产生新指纹。
    stable_payload = {
        key: value
        for key, value in payload.items()
        if key not in {
            "organize_task_id", "organize_rollup", "download_request_ids", "_telegram_message_id",
            organize_confirmations_repo.RETRY_SELECTED_INDEX_KEY, _NOTIFICATION_SUPPRESSED_KEY, "_organize_log_upper_bound",
            "_organize_step_upper_bound", "_organize_log_ids", "_confirmation_batch", "review_only", "discover_candidates", "_explicit_approval",
            "_batch_auto_confirm",
        }
    }
    if payload.get("discover_candidates"):
        # 手动补搜的同组重试仍应被新一轮整理生成的原始空候选卡替代。
        stable_payload["candidates"] = []
    encoded = json.dumps(
        stable_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def confirmation_kind(payload: dict) -> str:
    """旧记录没有 kind；缺省值必须永久保持为光鸭整理。"""
    kind = str(payload.get("kind") or "guangya").strip().lower()
    if kind not in {"guangya", "local_media"}:
        raise ValueError("确认任务类型无效，请重新执行整理")
    return kind


def confirmation_files(payload: dict) -> list[dict]:
    """旧卡可能缺少季集号；预览和执行都使用补搜核验时的文件名及父目录。"""
    files = [dict(item) for item in payload.get("files") or []]
    candidates = payload.get("candidates") or []
    if payload.get("discover_candidates") and candidates and candidates[0].get("media_type") == "tv":
        for item in files:
            if item.get("season") in (None, "") or item.get("episode") in (None, ""):
                context = extract_recognition_context(item["name"], payload.get("directory") or "")
                item.update(season=context.season, episode=context.episode)
    return files


def validate_confirmation_group(payload: dict, candidate: dict) -> None:
    """旧的混组也必须在选择和执行时重新验证原文件身份。"""
    from app.modules.organize_identity import _confirmation_tmdb_scope, mixed_confirmation_season_years

    files = payload.get("files") or []
    if (confirmation_kind(payload) != "guangya" or candidate.get("media_type") != "tv"
            or len(files) < 2):
        return
    directory = str(payload.get("directory") or "")
    names = [str(item.get("name") or "") for item in files]
    contexts = [extract_recognition_context(name, directory) for name in names]
    markers = [_confirmation_tmdb_scope(name, directory) for name in names]
    if (mixed_confirmation_season_years((context.season, context.filename_year or context.folder_year or "")
                                       for context in contexts)
            or any(conflict for _, conflict in markers) or len({marker for marker, _ in markers if marker}) > 1):
        raise ValueError("同组文件的原始季号、年份或作品标记冲突，请按原日志分别纠正识别")


def _clean_review_candidate(candidate: dict) -> bool:
    return str(candidate.get("provider") or "").strip().lower() == "clean_title"


def _ordinary_tmdb_batch(payload: dict) -> bool:
    candidates = payload.get("candidates") or []
    rules = payload.get("rules")
    return bool(
        payload.get("_confirmation_batch") and payload.get("source_dir_id")
        and confirmation_kind(payload) == "guangya"
        and isinstance(rules, dict) and not rules.get("nsfw_exclusive")
        and candidates and all(
            _valid_confirmation_candidate(item) and _candidate_provider(item) == "tmdb"
            for item in candidates
        )
    )


def _batch_auto_confirmation_enabled() -> bool:
    return feature_gate.recognition_review_enabled() and get_bool("AGENT_RECOGNITION_BATCH_AUTO_CONFIRM_ENABLED", False)


def _validate_agent_batch_authorization(payload: dict) -> None:
    if (payload.get("_batch_auto_confirm") is not True or payload.get("review_only") is True
            or not _ordinary_tmdb_batch(payload) or not _batch_auto_confirmation_enabled()):
        raise DirectoryScrapeConflictError("批量自动整理未授权或已关闭，保留人工确认")


def _validate_agent_clean_authorization(payload: dict, candidate: dict) -> None:
    from app.modules.nsfw_clean_review import (
        inspect_nsfw_clean_candidate,
        nsfw_clean_review_enabled,
    )

    if not feature_gate.recognition_review_enabled() or not nsfw_clean_review_enabled():
        raise DirectoryScrapeConflictError("未授权或已关闭光鸭 NSFW 自动清洗，保留人工确认")
    evidence = inspect_nsfw_clean_candidate(payload, candidate)
    if not evidence["ok"]:
        raise DirectoryScrapeConflictError(evidence["summary"])


class _ProactiveAuthorizationError(DirectoryScrapeConflictError):
    """自动归档已撤权，人工仍可选择候选。"""


class _CompetingCandidatesError(DirectoryScrapeConflictError):
    """待确认的作品归属未由宿主证据确定。"""


@contextmanager
def _proactive_confirmation_admission(payload: dict, candidate: dict | None = None, *, writing: bool = False):
    # 同配置发布使用同一跨进程边界，并读取现值，不继承调用方的旧快照。
    with config.runtime_config_read_guard(), (_dispatch_guard if writing else nullcontext()):
        try:
            snapshot = config.capture_runtime_config_snapshot()
        except feature_gate.RuntimeFenceError as exc:
            raise _ProactiveAuthorizationError("当前授权无法核验，保留人工确认") from exc
        with config.use_runtime_config_snapshot(snapshot):
            if (writing and _dispatch_stop.is_set()) or not feature_gate.recognition_review_enabled():
                raise _ProactiveAuthorizationError("Agent 主动复核已关闭或停止，保留人工确认")
            if payload.get("_batch_auto_confirm"):
                _validate_agent_batch_authorization(payload)
            if candidate is not None and _clean_review_candidate(candidate):
                _validate_agent_clean_authorization(payload, candidate)
            yield


def _require_tmdb_competition_proof(payload: dict, selected_index: int, audit: dict) -> None:
    from app.modules.agent_recognition_review import tmdb_competition_scope

    scope = tmdb_competition_scope(payload, selected_index)
    validation = audit.get("identity_validation")
    if scope and (payload.get("candidate_coverage_incomplete") or not isinstance(validation, dict)
                  or validation.get("competition_scope") != scope):
        raise _CompetingCandidatesError("仍有未排除的作品候选，保留人工确认")


def _clean_confirmation_retry_is_current(payload: dict, client) -> bool:
    """只给仍有效的冻结材料签发人工按钮，避免过期快照形成确认死循环。"""
    try:
        rules = OrganizeRules.from_config().for_source(str(payload.get("source_dir_id") or ""))
        if organize_rules_snapshot_changes(payload.get("rules"), rules, files=payload.get("files")):
            return False
        if client is not None:
            for item in (*payload.get("files", []), *payload.get("companions", [])):
                _validate_snapshot(client, item, role="待确认文件")
        return True
    except Exception:  # noqa: BLE001 - 无法证明快照有效时只允许重新扫描。
        return False


class _AgentProactiveWriteBoundary:
    def __init__(self, payload: dict, candidate: dict | None = None):
        self.payload, self.candidate = payload, candidate
        self.media_write_attempted = False
        self.authorization_error = ""

    @contextmanager
    def _admit_write(self):
        if self.payload.get("_explicit_approval") is True:
            yield
            return
        try:
            with _proactive_confirmation_admission(self.payload, self.candidate, writing=True):
                yield
        except DirectoryScrapeConflictError as exc:
            self.authorization_error = str(exc)
            raise

    def check_new_write(self) -> None:
        with self._admit_write():
            pass

    def should_stop_new_writes(self) -> bool:
        try:
            self.check_new_write()
        except DirectoryScrapeConflictError:
            return True
        return False

    def __call__(self, plan, stage: str, *, target_files=()) -> None:
        with self._admit_write():
            if stage == "commit":
                self.media_write_attempted = True

    def before_companion_write(self, plan, item, target_id: str, target_name: str) -> None:
        self.check_new_write()


class _AgentCleanWriteBoundary(_AgentProactiveWriteBoundary):
    """只缩小既有执行器的授权；当前文件已开写后交由原事务补偿完成。"""
    def __call__(self, plan, stage: str, *, target_files=()) -> None:
        source = str(self.payload.get("source_dir_id") or "")
        rules = OrganizeRules.from_config().for_source(source)
        if organize_rules_snapshot_changes(self.payload.get("rules"), rules, files=self.payload.get("files")):
            raise DirectoryScrapeConflictError("来源或整理规则已变化，保留人工确认")
        if plan.action != "move" or plan.conflict_decision not in {"new", "coexist"}:
            raise DirectoryScrapeConflictError("目标存在冲突或需要替换，自动清洗不授权覆盖或回收")
        # 目标中已有本组之外的文件（含孤立字幕/NFO）也交人工，避免移动伴随
        # 文件时触发 provider 隐式同名覆盖；同组已移动数字分段仍允许继续。
        allowed_ids = {
            str(item.get("file_id") or "")
            for item in (*self.payload.get("files", []), *self.payload.get("companions", []))
        }
        if any(str(item.file_id) not in allowed_ids for item in target_files):
            raise DirectoryScrapeConflictError("目标目录已有其他文件，自动清洗转人工核对")
        super().__call__(plan, stage, target_files=target_files)


def episode_research_receipt_from_row(row) -> dict | None:
    if row is None:
        return None
    try:
        audit = json.loads(str(row["review_result_json"] or "{}"))
    except (TypeError, ValueError, KeyError, IndexError) as exc:
        raise DirectoryScrapeConflictError("识别复核审计损坏，请重新执行整理") from exc
    return _episode_research_receipt(audit, review_status=row["review_status"])


def _episode_research_receipt(audit: object, *, review_status: str) -> dict | None:
    if not isinstance(audit, dict) or audit.get("entry_mode") != "episode_research":
        return None
    receipt = audit.get("episode_research_receipt")
    if receipt is None and audit.get("candidate_index") is None and review_status in {"pending", "waiting", "running", "abstained", "failed", "cancelled"}:
        return None  # 未形成研究建议仍可普通手动选片；不能隐式采用任何改号映射。
    if not isinstance(receipt, dict):
        raise DirectoryScrapeConflictError("季集研究缺少有效证据回执")
    return receipt


def _episode_research_for_execution(token: str, payload: dict, selected_index: int, actor: str) -> dict | None:
    if actor != "agent":
        return None  # 人工候选按钮不隐式授权使用研究映射。
    row = organize_confirmations_repo.get_organize_confirmation(token)
    receipt = episode_research_receipt_from_row(row)
    if receipt is None:
        return None
    if (row is None or str(row["confirmation_actor"] or "") != "agent"
            or str(row["status"] or "") != "running"
            or row["selected_index"] != selected_index or str(row["fingerprint"] or "") != _fingerprint(payload)):
        raise DirectoryScrapeConflictError("季集研究执行所有权或文件快照已变化")
    from app.modules.episode_research_service import revalidate_episode_research_receipt
    return revalidate_episode_research_receipt(
        payload, receipt, expected_candidate_index=selected_index,
        explicit_approval=payload.get("_explicit_approval") is True,
    )


class _AgentArchiveWriteBoundary(_AgentProactiveWriteBoundary):
    """受限自动归档共用的源快照、目标与伴随文件写前边界。"""
    def __init__(self, payload: dict, *, client):
        super().__init__(copy.deepcopy(payload))
        self.client = client
        self.contexts: dict[str, dict] = {}
        files = list(self.payload.get("files") or [])
        self.frozen = {str(item["file_id"]): item for item in (*files, *self.payload.get("companions", []))}

    def bind_target_context(self, plan, target_id: str, *, companions, target_names) -> None:
        if not (target_id or ""):
            raise DirectoryScrapeConflictError("自动归档计划缺少有效目标目录")
        final_names = [str(name).casefold() for name in target_names]
        if len(set(final_names)) != len(final_names):
            raise DirectoryScrapeConflictError("本次视频与伴随文件目标名相互冲突")
        names = {str(plan.original_name).casefold(), *final_names}
        companion_ids = []
        for item in companions:
            frozen = self.frozen.get(str(item.file_id))
            if frozen is None:
                raise DirectoryScrapeConflictError("伴随文件不属于冻结自动归档范围")
            _validate_snapshot(self.client, frozen, role="自动归档伴随文件")
            companion_ids.append(str(item.file_id))
            names.add(str(item.name).casefold())
        self.contexts[str(plan.file_id)] = {"target_id": target_id, "companions": companion_ids, "names": names}

    def _assert_authorized(self, plan) -> None:
        source = str(self.payload.get("source_dir_id") or "")
        rules = OrganizeRules.from_config().for_source(source)
        if organize_rules_snapshot_changes(self.payload.get("rules"), rules, files=self.payload.get("files")):
            raise DirectoryScrapeConflictError("来源或整理规则已变化，保留人工确认")
        if plan.action != "move" or plan.conflict_decision not in {"new", "coexist"}:
            raise DirectoryScrapeConflictError("自动归档不授权覆盖、替换或删除已有文件")

    def __call__(self, plan, stage: str, *, target_files=()) -> None:
        self._assert_authorized(plan)
        # 始终核对原冻结授权，而不是研究完成后重新扫描得到的新size/etag。
        frozen = self.frozen.get(str(plan.file_id))
        if frozen is None:
            raise DirectoryScrapeConflictError("源视频不属于冻结自动归档范围")
        _validate_snapshot(self.client, frozen, role="自动归档视频")
        context = self.contexts.get(str(plan.file_id))
        if stage == "commit":
            if context is None:
                raise DirectoryScrapeConflictError("自动归档计划缺少写前目标上下文")
            for file_id in context["companions"]:
                _validate_snapshot(self.client, self.frozen[file_id], role="自动归档伴随文件")
            # commit调用原本不传target_files；必须鲜读，不能沿用同包上一集的库存。
            target_files = self.client.list_dir(context["target_id"])
        allowed_ids = {str(plan.file_id), *(context["companions"] if context else ())}
        # 同剧其他集允许存在；已移动的本包前集也不是本次同名覆盖的豁免对象。
        names = set(context["names"]) if context else {str(plan.new_name or "").casefold()}
        for item in self.payload.get("companions", []):
            if isinstance(item, dict) and str(item.get("video_file_id") or "") == str(plan.file_id):
                names.add(str(item.get("name") or "").casefold())
        stem = str(plan.new_name or "").rsplit(".", 1)[0].casefold()
        if any(str(item.file_id) not in allowed_ids and (
            str(item.name).casefold() in names or (stem and str(item.name).casefold().startswith(stem+"."))
        ) for item in target_files):
            raise DirectoryScrapeConflictError("目标存在同名媒体或伴随文件，自动归档保留人工确认")
        super().__call__(plan, stage, target_files=target_files)

    def before_companion_write(self, plan, item, target_id: str, target_name: str) -> None:
        self._assert_authorized(plan)
        context = self.contexts.get(str(plan.file_id))
        if context is None or target_id != context["target_id"] or str(item.file_id) not in context["companions"]:
            raise DirectoryScrapeConflictError("伴随文件目标超出冻结自动归档范围")
        _validate_snapshot(self.client, self.frozen[str(item.file_id)], role="自动归档伴随文件")
        names = {str(item.name).casefold(), target_name.casefold()}
        if any(str(other.file_id) != str(item.file_id) and str(other.name).casefold() in names
               for other in self.client.list_dir(target_id)):
            raise DirectoryScrapeConflictError("伴随文件写前发现同名目标，未授权覆盖")
        super().before_companion_write(plan, item, target_id, target_name)


class _AgentBatchWriteBoundary(_AgentArchiveWriteBoundary):
    """仅新建并获授权的普通 TMDB 批次可以自动新归档。"""
    def _assert_authorized(self, plan) -> None:
        if self.payload.get("review_only") is True or not _ordinary_tmdb_batch(self.payload):
            raise DirectoryScrapeConflictError("批量自动整理范围已变化，保留人工确认")
        super()._assert_authorized(plan)


class _AgentEpisodeWriteBoundary(_AgentArchiveWriteBoundary):
    """研究只授权已验证的位置，不扩大批次授权或覆盖权限。"""
    def __init__(self, payload: dict, proposal: dict, *, client):
        super().__init__(payload, client=client)
        files = list(self.payload.get("files") or [])
        self.expected = {
            str(files[row["file_index"]]["file_id"]): row for row in proposal["mappings"]
        }

    def _assert_authorized(self, plan) -> None:
        from app.modules.episode_research_service import episode_research_enabled
        if not episode_research_enabled(explicit_approval=self.payload.get("_explicit_approval") is True):
            raise DirectoryScrapeConflictError("复杂季集研究已关闭，未授权后续文件变更")
        super()._assert_authorized(plan)
        row = self.expected.get(str(plan.file_id))
        if row is None or (plan.season, plan.episode) != (row["target_season"], row["target_episode"]):
            raise DirectoryScrapeConflictError("整理计划与已验证的季集研究映射不一致")
        if (plan.source_season, plan.source_episode) != (row["source_season"], row["source_episode"]):
            raise DirectoryScrapeConflictError("源发布编号已变化，研究映射失效")


def _confirmation_actions(token: str, candidates: list[dict], allow_skip: bool) -> tuple[NotificationAction, ...]:
    label, action = ("跳过此组", "skip") if allow_skip else ("暂不处理", "cancel")
    return (
        *(NotificationAction(_safe_label(candidate, index), f"orgc:{token}:{index}")
          for index, candidate in enumerate(candidates)),
        NotificationAction(label, f"orgc:{token}:{action}"),
    )


def _persist_confirmation_actions(
    payload: dict,
    *,
    chat_id: str = "",
    review_ready: bool = False,
    notification_suppressed: bool = False,
) -> tuple[NotificationAction, ...]:
    persisted_payload = dict(payload)
    if notification_suppressed:
        persisted_payload[_NOTIFICATION_SUPPRESSED_KEY] = True
    candidates = [
        dict(item) for item in (persisted_payload.get("candidates") or [])
    ]
    files = list(persisted_payload.get("files") or [])
    allow_skip_terminal = bool(persisted_payload.get("allow_skip_terminal"))
    if not files or (not candidates and not allow_skip_terminal):
        return ()
    review_enabled = feature_gate.recognition_review_enabled()
    discover = review_enabled and organize_confirmations_repo.can_discover_candidates(persisted_payload)
    if discover:
        # 主动复核开关只授予无候选案例的只读补搜，发现结果不能继承写授权。
        persisted_payload.update(review_only=True, discover_candidates=True)
        persisted_payload.pop("_batch_auto_confirm", None)
    resolved_chat = (chat_id or get("TG_CHAT_ID", "") or "").strip()
    token = secrets.token_urlsafe(12)
    organize_confirmations_repo.create_organize_confirmation(
        token=token,
        fingerprint=_fingerprint(persisted_payload),
        chat_id=resolved_chat,
        source_name=str(persisted_payload.get("source_name") or ""),
        directory_path=str(persisted_payload.get("directory") or "/"),
        payload=persisted_payload,
        expires_at=_timestamp(
            datetime.now(timezone.utc).astimezone()
            + timedelta(hours=_CONFIRMATION_TTL_HOURS)
        ),
        organize_task_id=str(persisted_payload.get("organize_task_id") or ""),
        review_requested=review_enabled and (bool(candidates) or discover),
        review_ready=review_ready,
    )
    if review_ready:
        wake_recognition_review_dispatcher()
    wake_confirmation_dispatcher()
    return _confirmation_actions(token, candidates, allow_skip_terminal)


def _prepare_confirmation_retry(
    payload: dict,
    *,
    token: str,
    selected_index: int,
    manual_handoff: bool,
    detail_failure: bool,
) -> tuple[tuple[str, dict, str], tuple[NotificationAction, ...]]:
    """保留原文件快照；只有明确交给人工重选时才解除候选绑定。"""
    candidates = list(payload.get("candidates") or [])
    retry_payload = dict(payload)
    retry_payload.setdefault("_telegram_confirmation_thread", token)
    had_batch_authorization = retry_payload.pop("_batch_auto_confirm", None)
    manual_handoff = manual_handoff or (detail_failure and len(candidates) > 1)
    if manual_handoff or had_batch_authorization:
        retry_payload["review_only"] = True
        retry_payload.pop("_explicit_approval", None)
    retry_token = secrets.token_urlsafe(12)
    if manual_handoff:
        retry_payload.pop(organize_confirmations_repo.RETRY_SELECTED_INDEX_KEY, None)
    else:
        retry_payload[organize_confirmations_repo.RETRY_SELECTED_INDEX_KEY] = selected_index
    actions = _confirmation_actions(retry_token, candidates, bool(retry_payload.get("allow_skip_terminal")))
    if detail_failure:
        labels = [
            " ".join(filter(None, (_candidate_external_id(c).partition(":")[0], str(c.get("year") or ""))))
            if _candidate_provider(c) == "metatube" else str(actions[i].label)
            for i, c in enumerate(candidates)
        ]
        choices = []
        for i in sorted(range(len(labels)), key=lambda i: i != selected_index):
            label = labels[i]
            if labels.count(label) > 1:
                label += f" · 候选 {i + 1}"
            verb = "重试" if i == selected_index else "改选"
            choices.append(replace(actions[i], label=f"{verb} {label}"))
        actions = (*choices, actions[-1])
    elif not manual_handoff:
        actions = (replace(actions[selected_index], label=f"重新尝试 · {actions[selected_index].label}"),)
    expires_at = _timestamp(datetime.now().astimezone() + timedelta(hours=_CONFIRMATION_TTL_HOURS))
    return (retry_token, retry_payload, expires_at), actions


def confirmation_token_from_event(event: NotificationEvent) -> str:
    """从任一人工确认按钮提取持久化 token。"""
    for action in event.actions:
        parts = (action.callback_data or "").split(":", 2)
        if len(parts) == 3 and parts[0] == "orgc" and parts[1]:
            return parts[1]
    return ""


def confirmation_thread_key(token: str) -> str:
    """候选拥有独立执行身份，换票或同批候选共享通知线程。"""
    row = organize_confirmations_repo.get_organize_confirmation(token)
    payload = decode_json_object(row["payload_json"]) if row else {}
    if batch_id := payload.get("_confirmation_batch"):
        return f"confirmation-batch:{batch_id}"
    return confirmation_notification_thread(token, payload)


def publish_confirmation_event(
    event: NotificationEvent,
    *,
    chat_id: str = "",
    token: str = "",
    message_id: int | None = None,
    terminal: bool = False,
    error: bool = False,
    deliver_now: bool = True,
    expected_confirmation_delivery: tuple[int, int] | None = None,
    expected_revision: int | None = None,
) -> bool:
    """把候选卡及其终态写入同一个可靠 Telegram 消息线程。"""
    from app.modules.telegram_notification_center import publish_notification_thread
    from app.modules.telegram_notification_policy import (
        NotificationImportance,
        NotificationTopic,
    )

    resolved_token = (token or confirmation_token_from_event(event)).strip()
    if not resolved_token:
        return False
    row = organize_confirmations_repo.get_organize_confirmation(resolved_token)
    payload = decode_json_object(row["payload_json"]) if row else {}
    batch_id = str(payload.get("_confirmation_batch") or "")
    if batch_id:
        from app.modules.telegram_confirmation_batch import publish_batch_summary
        return publish_batch_summary(
            batch_id, chat_id=chat_id, message_id=message_id, deliver_now=False,
            expected_confirmation_delivery=expected_confirmation_delivery,
            expected_revision=expected_revision,
        )
    importance = (
        NotificationImportance.ERROR if error else
        NotificationImportance.RESULT if terminal else
        NotificationImportance.ACTION
    )
    try:
        result = publish_notification_thread(
            confirmation_notification_thread(resolved_token, payload),
            event,
            topic=NotificationTopic.CONFIRMATION,
            importance=importance,
            chat_id=chat_id,
            preferred_message_id=(message_id or 0),
            deliver_now=deliver_now,
            expected_confirmation_delivery=expected_confirmation_delivery,
            expected_revision=expected_revision,
        )
    finally:
        if not terminal:
            try:
                if organize_confirmations_repo.activate_organize_confirmation_reviews([resolved_token]):
                    wake_recognition_review_dispatcher()
            except Exception as exc:  # noqa: BLE001 - 自动复核不得破坏人工通知
                logger.warning(
                    "候选卡发布后激活 Agent 复核失败 token=%s type=%s",
                    resolved_token[:6],
                    type(exc).__name__,
                )
    return bool(result)


def _terminal_status_label(value: object, *, media_library: bool = False) -> str:
    """为确认卡的后续状态补充稳定、不过度重复的终态提示。"""
    text = str(value or "").strip()
    if not text or any(marker in text for marker in ("✅", "❌", "⚠️", "⏳", "⏭️", "🎯")):
        return text
    if any(marker in text for marker in ("失败", "错误", "未完成")):
        return f"{text} ❌"
    if any(marker in text for marker in ("部分", "警告", "需处理")):
        return f"{text} ⚠️"
    if any(marker in text for marker in ("排队", "等待", "运行中", "同步中")):
        return f"{text} ⏳"
    if "跳过" in text:
        return f"{text} ⏭️"
    if any(marker in text for marker in ("完成", "成功", "已刷新", "请求已受理")):
        return f"{text} {'🎯' if media_library else '✅'}"
    return text


def update_confirmation_lifecycle_downstream(
    token: str,
    *,
    chat_id: str = "",
    strm_status: str,
    media_refresh: str,
    partial: bool = False,
    error: str = "",
    notify_enabled: bool = True,
    strm_run_id: int | None = None,
) -> bool:
    """先保存 STRM/媒体库业务终态，再按通知偏好更新人工确认消息。"""
    downstream = {"strm": strm_status, "media_refresh": media_refresh,
                  "partial": partial, "error": redact_sensitive_text(error)}
    if not organize_confirmations_repo.set_confirmation_downstream(token, downstream, strm_run_id=strm_run_id):
        return False
    return notify_enabled and _publish_confirmation_downstream(token, chat_id=chat_id, strm_run_id=strm_run_id)


def update_reorganized_confirmation_downstream(
    correction: dict, *, strm_status: str, media_refresh: str, partial: bool, error: str,
    strm_run_id: int = 0, refresh_projection: bool = False,
) -> None:
    """纠正回执按单次日志操作存储，确认收口后沿原消息的可靠队列更新。"""
    organize_confirmations_repo.update_reorganized_downstream(
        correction["confirmation_id"], correction["log_id"], correction["operation_token"],
        {"strm": strm_status, "media_refresh": media_refresh, "partial": partial,
         "error": redact_sensitive_text(error)[:500]},
        run_id=strm_run_id, refresh_projection=refresh_projection,
        strm_targets=correction.get("strm_targets"), expected_change_count=correction.get("expected_change_count"),
    )


def _publish_confirmation_downstream(token: str, *, chat_id: str, strm_run_id: int | None = None) -> bool:
    """投影已落盘的回执，在当前消息修订下发布。"""
    from app.modules.telegram_notification_center import get_notification_thread_snapshot
    from app.modules.telegram_notification_policy import NotificationTopic

    row = organize_confirmations_repo.get_organize_confirmation(token)
    if row is None:
        return False
    payload = decode_json_object(row["payload_json"])
    if not _confirmation_delivery_enabled(payload):
        return False
    batch_id = str(payload.get("_confirmation_batch") or "")
    if batch_id:
        from app.modules.telegram_confirmation_batch import publish_batch_summary
        return publish_batch_summary(batch_id, chat_id=chat_id)
    thread_key = confirmation_notification_thread(token, payload)
    for _ in range(3):
        snapshot = get_notification_thread_snapshot(
            thread_key, topic=NotificationTopic.CONFIRMATION, chat_id=chat_id,
        )
        if snapshot is None:
            return False
        row = organize_confirmations_repo.get_organize_confirmation(token)
        if row is None:
            return False
        result = decode_json_object(row["result_json"])
        current_run_id = safe_int(result.get("_downstream_run_id"), 0, minimum=0)
        if strm_run_id is not None and strm_run_id < current_run_id:
            return False
        # 业务落盘与通知发布之间可能有新回执；冲突后只重读，不重写旧请求。
        downstream = result.get("_downstream") or {}
        strm_status, media_refresh = str(downstream.get("strm") or ""), str(downstream.get("media_refresh") or "")
        partial, error = bool(downstream.get("partial")), str(downstream.get("error") or "")
        previous = snapshot.event
        fields = list(previous.fields)
        updates = (
            (("STRM 状态", "STRM"), "STRM 状态", _terminal_status_label(strm_status)),
            (("媒体库刷新", "媒体库"), "媒体库刷新", _terminal_status_label(
                media_refresh, media_library=True,
            )),
        )
        for aliases, label, value in updates:
            replaced = False
            for index, (current_label, _current_value) in enumerate(fields):
                if str(current_label) in aliases:
                    fields[index] = (label, value)
                    replaced = True
                    break
            if not replaced:
                fields.append((label, value))
        keep_actions = str(row["status"] or "") == "pending"
        parent = previous.lifecycle.get("confirmation_downstream") or {
            "title": str(previous.title), "footer": str(previous.footer),
        }
        title = "⚠️ 人工确认整理链路部分完成" if partial or error else parent["title"]
        footer = str(error or parent["footer"])[:300]
        event = NotificationEvent(
            title, fields=tuple(fields), lines=previous.lines, footer=footer,
            actions=previous.actions if keep_actions else (),
            layout=previous.layout, field_emojis=previous.field_emojis,
            lifecycle={**previous.lifecycle, "confirmation_downstream": {**parent, "run_id": current_run_id}},
        )
        published = publish_confirmation_event(
            event, chat_id=chat_id, token=token, terminal=True,
            error=bool(partial or error), expected_revision=snapshot.revision,
        )
        if published:
            return True
        latest = get_notification_thread_snapshot(
            thread_key, topic=NotificationTopic.CONFIRMATION, chat_id=chat_id,
        )
        if latest is None or latest.revision == snapshot.revision:
            return False
    return False


def create_confirmation_actions(
    group: dict,
    rules: OrganizeRules,
    *,
    source_name: str = "",
    chat_id: str = "",
    review_ready: bool = False,
    notification_suppressed: bool = False,
) -> tuple[NotificationAction, ...]:
    """持久化候选组；无元数据时仍返回可终结待确认状态的跳过按钮。"""
    candidates = _confirmation_candidates(group)
    files = [dict(item) for item in (group.get("files") or [])]
    if not files:
        return ()
    group_rules = group.get("rules")
    if isinstance(group_rules, dict):
        effective_rules = restore_organize_rules_snapshot(
            group_rules, trusted_rules=rules,
        )
    else:
        effective_rules = enforce_fixed_organize_rules(OrganizeRules(**asdict(rules)))
    payload: dict[str, Any] = {
        "version": 2,
        "allow_skip_terminal": True,
        "source_dir_id": str(group.get("source_dir_id") or ""),
        "source_name": str(source_name or group.get("source_name") or ""),
        "directory": str(group.get("directory") or "/"),
        "source_parent_id": str(group.get("source_parent_id") or "0"),
        "identity": str(group.get("identity") or ""),
        "reason": str(group.get("reason") or ""),
        "multipart_strategy": str(group.get("multipart_strategy") or ""),
        "files": files,
        "companions": [dict(item) for item in (group.get("companions") or [])],
        "candidates": candidates,
        "rules": organize_rules_snapshot(effective_rules),
    }
    if required := evidence_requirements(group.get("evidence_requirements")):
        payload["evidence_requirements"] = required
    if group.get("candidate_coverage_incomplete") or len(group.get("candidates") or []) > _MAX_CANDIDATES:
        payload["candidate_coverage_incomplete"] = True
    organize_task_id = str(group.get("organize_task_id") or "").strip()
    organize_rollup = group.get("organize_rollup")
    if organize_task_id:
        payload["organize_task_id"] = organize_task_id
    if group.get("_confirmation_batch"):
        payload["_confirmation_batch"] = str(group["_confirmation_batch"])
        payload["review_only"] = True
        if _ordinary_tmdb_batch(payload) and _batch_auto_confirmation_enabled():
            payload["_batch_auto_confirm"] = True
            payload["review_only"] = False
    if isinstance(organize_rollup, dict):
        payload["organize_rollup"] = dict(organize_rollup)
    if "download_request_ids" in group:
        request_ids = group["download_request_ids"]
        if (not isinstance(request_ids, list) or not request_ids or len(request_ids) > 100
                or any(type(item) is not int or item <= 0 for item in request_ids)):
            raise ValueError("下载请求关联无效")
        payload["download_request_ids"] = list(dict.fromkeys(request_ids))
    return _persist_confirmation_actions(
        payload,
        chat_id=chat_id,
        review_ready=review_ready,
        notification_suppressed=notification_suppressed,
    )


def create_local_media_confirmation_actions(
    task,
    source,
    preview: dict,
    *,
    owner: str = "admin",
    chat_id: str = "",
    review_ready: bool = False,
    notification_suppressed: bool = False,
) -> tuple[NotificationAction, ...]:
    """为本地待确认任务生成与光鸭相同协议的 TG 候选按钮。"""
    if task is None or source is None or str(getattr(task, "status", "")) != "requires_manual":
        return ()
    reason = str(preview.get("reason") or getattr(task, "error", "") or "").strip()
    raw_candidates = list(preview.get("candidates") or [])
    if not raw_candidates and isinstance(preview.get("candidate"), dict):
        raw_candidates = [preview["candidate"]]
    candidates: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw_candidates:
        if not isinstance(item, dict):
            continue
        candidate = dict(item)
        tmdb_id = str(candidate.get("tmdb_id") or "").strip()
        media_type = str(candidate.get("media_type") or "").strip().lower()
        provider = str(candidate.get("provider") or "tmdb").strip().lower()
        key = (tmdb_id, media_type)
        if (
            not tmdb_id
            or media_type not in {"movie", "tv"}
            or provider != "tmdb"
            or key in seen
        ):
            continue
        seen.add(key)
        candidate["tmdb_id"] = tmdb_id
        candidate["media_type"] = media_type
        try:
            candidate["score"] = float(
                candidate.get("score", candidate.get("confidence", 0.0)) or 0.0
            )
        except (TypeError, ValueError):
            candidate["score"] = 0.0
        candidates.append(candidate)
        if len(candidates) >= _MAX_CANDIDATES:
            break
    if not candidates:
        return ()
    if (
        candidates[0].get("media_type") == "tv"
        and "缺少集数" in reason
        and getattr(task, "episode_override", None) is None
    ):
        return ()

    def safe_name(value: object) -> str:
        text = str(value or "").strip().replace("\\", "/")
        return text.rsplit("/", 1)[-1] if text else ""

    files = []
    for item in list(preview.get("files") or []):
        if not isinstance(item, dict):
            continue
        name = safe_name(item.get("name"))
        if name:
            file_item = {"name": name}
            if getattr(task, "season_override", None) is not None:
                file_item["season"] = task.season_override
            if getattr(task, "episode_override", None) is not None:
                file_item["episode"] = task.episode_override
            files.append(file_item)
    if not files:
        name = safe_name(getattr(task, "content_path", ""))
        if name:
            file_item = {"name": name}
            if getattr(task, "season_override", None) is not None:
                file_item["season"] = task.season_override
            if getattr(task, "episode_override", None) is not None:
                file_item["episode"] = task.episode_override
            files.append(file_item)
    if not files:
        return ()
    expected_digest = str(
        preview.get("snapshot_digest") or getattr(task, "snapshot_digest", "") or ""
    ).strip()
    rules_snapshot = str(
        preview.get("rules_snapshot") or getattr(task, "rules_snapshot", "") or ""
    ).strip()
    if not expected_digest or not rules_snapshot:
        return ()
    payload = {
        "version": 1,
        "kind": "local_media",
        "owner": (owner or "admin"),
        "local_task_id": int(task.id),
        "local_task_version": int(task.version),
        "local_source_id": int(task.source_id),
        "source_name": str(getattr(source, "name", "") or "本地媒体"),
        "directory": safe_name(getattr(task, "content_path", "")) or "本地媒体",
        "reason": reason,
        "files": files,
        "candidates": candidates,
        "rules_snapshot": rules_snapshot,
        "snapshot_digest": expected_digest,
        "season_override": getattr(task, "season_override", None),
        "episode_override": getattr(task, "episode_override", None),
        "numbering_mode": str(getattr(task, "numbering_mode", "auto") or "auto"),
    }
    return _persist_confirmation_actions(
        payload,
        chat_id=chat_id,
        review_ready=review_ready,
        notification_suppressed=notification_suppressed,
    )


def schedule_guangya_recognition_reviews(
    stats: dict,
    rules: OrganizeRules,
    *,
    source_name: str = "",
    chat_id: str = "",
) -> int:
    """通知关闭仍保留同一候选队列，Web 人工审阅不依赖 Agent 开关。"""
    groups, _actionable_count = Organizer._validated_task_confirmation_groups(stats)
    batch_id = secrets.token_hex(8) if len(groups) > 1 else ""
    review_enabled = feature_gate.recognition_review_enabled()
    download_request_ids = list(stats.get("download_request_ids") or [])
    scheduled = 0
    for group in groups:
        group = {**group, "organize_task_id": str(stats.get("task_id") or "")}
        if download_request_ids:
            group["download_request_ids"] = download_request_ids
        if batch_id:
            group["_confirmation_batch"] = batch_id
        try:
            actions = create_confirmation_actions(
                group,
                rules,
                source_name=source_name,
                chat_id=chat_id,
                review_ready=review_enabled,
                notification_suppressed=True,
            )
        except Exception as exc:  # noqa: BLE001 - 单组失败不能阻断整理终态
            logger.warning(
                "光鸭 Agent 复核任务创建失败 type=%s", type(exc).__name__
            )
            continue
        if actions:
            scheduled += 1
    return scheduled


def schedule_local_media_recognition_review(
    task,
    source,
    preview: dict,
    *,
    owner: str = "admin",
    chat_id: str = "",
) -> bool:
    """为无通知或静默本地任务创建同一冻结确认记录。"""
    if not feature_gate.recognition_review_enabled():
        return False
    return bool(
        create_local_media_confirmation_actions(
            task,
            source,
            preview,
            owner=owner,
            chat_id=chat_id,
            review_ready=True,
            notification_suppressed=True,
        )
    )


def decode_row(row) -> dict:
    try:
        payload = json.loads(str(row["payload_json"] or "{}"))
    except (TypeError, ValueError) as exc:
        raise ValueError("确认任务数据损坏，请重新执行整理") from exc
    if not isinstance(payload, dict):
        raise ValueError("确认任务数据损坏，请重新执行整理")
    return payload


def decode_json_object(value: object) -> dict:
    try:
        decoded = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _latest_confirmation_rows(rows: list) -> list:
    """同一父任务重复投递时只统计每个文件快照的最新候选卡。"""
    latest: dict[str, Row] = {}
    for row in rows:
        fingerprint = str(row["fingerprint"] or "").strip()
        key = fingerprint or "token:" + str(row["token"] or "")
        current = latest.get(key)
        if current is None or int(row["id"]) > int(current["id"]):
            latest[key] = row
    return sorted(latest.values(), key=lambda item: int(item["id"]))


def _confirmation_rollup(rows: list) -> tuple[dict, dict] | None:
    """从最新一批终态候选重算汇总，迟到的刷新回执不会重复累计入库数。"""
    latest_rows = _latest_confirmation_rows(rows)
    if not latest_rows:
        return None

    baseline: dict = {}
    payloads: dict[int, dict] = {}
    for row in reversed(latest_rows):
        payload = decode_json_object(row["payload_json"])
        payloads[int(row["id"])] = payload
        candidate = payload.get("organize_rollup")
        if not baseline and isinstance(candidate, dict):
            baseline = dict(candidate)
    if safe_int(baseline.get("version"), 0, minimum=0) != 1:
        return None

    expected_groups = safe_int(
        baseline.get("actionable_groups"), 0, minimum=0,
    )
    if expected_groups <= 0 or len(latest_rows) < expected_groups:
        return None
    # 一个 task_id 正常只发布一批候选。若兼容调用重复投递了更多记录，
    # 以最新基线对应的最后一批为准，避免旧卡重复计数。
    if len(latest_rows) > expected_groups:
        latest_rows = latest_rows[-expected_groups:]
    if any(
        str(row["status"] or "") not in _TERMINAL_CONFIRMATION_STATUSES
        for row in latest_rows
    ):
        return None

    outcomes = {
        "groups": len(latest_rows),
        "resolved_files": 0,
        "moved": 0,
        "metadata": 0,
        "skipped": 0,
        "duplicate_recycled": 0,
        "failed": 0,
        "expired": 0,
    }
    media_items = []
    corrections = []
    corrected_files = 0
    missing_receipt = False
    for row in latest_rows:
        payload = payloads.get(int(row["id"])) or decode_json_object(
            row["payload_json"]
        )
        file_count = len([
            item for item in (payload.get("files") or [])
            if isinstance(item, dict)
        ])
        outcomes["resolved_files"] += file_count
        status = str(row["status"] or "")
        result = decode_json_object(row["result_json"])
        if status == "completed":
            moved = safe_int(result.get("moved"), 0, minimum=0)
            skipped = safe_int(result.get("skipped"), 0, minimum=0)
            failed = safe_int(result.get("failed"), 0, minimum=0)
            unresolved = safe_int(result.get("need_confirm"), 0, minimum=0)
            outcomes["moved"] += moved
            if moved and result.get("resolution") == "reorganized" and result.get("_correction_operations"):
                corrected_files += moved
                receipt = result.get("_downstream")
                if isinstance(receipt, dict) and receipt.get("strm"):
                    corrections.append(receipt)
                else:
                    missing_receipt = True
            media_items.extend(read_organize_media_items(result, moved=moved))
            outcomes["metadata"] += safe_int(
                result.get("metadata_moved"), 0, minimum=0,
            )
            outcomes["skipped"] += skipped
            outcomes["duplicate_recycled"] += safe_int(result.get("duplicate_recycled"), 0, minimum=0)
            outcomes["failed"] += failed
            # 防御旧版本/异常执行留下的“completed + need_confirm”记录：
            # 候选卡已经终结，剩余文件不能从父汇总中凭空消失，应按未解决
            # 失败显式计入。正常新链路会在写入前阻止这种状态产生。
            unresolved_capacity = max(0, file_count - moved - skipped - failed)
            outcomes["failed"] += min(unresolved, unresolved_capacity)
        elif status == "cancelled":
            outcomes["skipped"] += file_count
        elif status == "expired":
            outcomes["expired"] += file_count
        else:
            outcomes["failed"] += file_count
    summary: dict[str, Any] = {**outcomes, "media_items": media_items}
    if corrected_files:
        summary["corrected_files"] = corrected_files
        summary["correction"] = organize_confirmations_repo.summarize_reorganized_receipts(
            corrections, missing=missing_receipt,
        )
    return baseline, summary


def _maybe_update_parent_organize_rollup(
    organize_task_id: str, *, chat_id: str = "",
) -> bool:
    """幂等收口一条原始 /organize 汇总；未全部结束时保持不动。"""
    parent_id = (organize_task_id or "").strip()
    if not parent_id:
        return False
    with _rollup_guard:
        rows = organize_confirmations_repo.list_organize_confirmations_for_task(
            parent_id, chat_id=(chat_id or ""),
        )
        if not rows or not any(not bool(row["rollup_applied"]) for row in rows):
            return False
        rollup = _confirmation_rollup(rows)
        if rollup is None:
            return False
        baseline, outcomes = rollup
        from app.modules.telegram_organize_lifecycle import (
            update_organize_lifecycle_confirmations,
        )

        accepted = bool(update_organize_lifecycle_confirmations(
            parent_id,
            chat_id=(chat_id or ""),
            baseline=baseline,
            outcomes=outcomes,
        ))
        if accepted:
            organize_confirmations_repo.mark_organize_confirmation_rollup_applied(
                row for row in rows if row["status"] in _TERMINAL_CONFIRMATION_STATUSES
            )
        return accepted


def _reconcile_parent_rollup(row: Row) -> bool:
    task_id = str(row["organize_task_id"] or "")
    try:
        return _maybe_update_parent_organize_rollup(task_id, chat_id=str(row["chat_id"] or ""))
    except Exception as exc:  # noqa: BLE001 - 单卡投递已经结算，父汇总失败留给下一轮维护。
        logger.warning("人工确认父汇总恢复失败 task=%s type=%s", task_id[:32], type(exc).__name__)
        return False


def _reconcile_unapplied_parent_rollups(*, limit: int = 50) -> int:
    global _rollup_after_id
    # 按父任务轮转。尚待人工选择或原消息缺失的批次不能永久占住第一页。
    rows = organize_confirmations_repo.list_unapplied_organize_confirmation_tasks(limit=limit, after_id=_rollup_after_id)
    _rollup_after_id = rows[-1]["first_id"] if rows else 0
    return sum(_reconcile_parent_rollup(row) for row in rows)


def enqueue_expired_confirmation_delivery(conn, row: Row, *, timestamp: str) -> None:
    from app.repositories.telegram_notifications import _enqueue_confirmation_delivery

    payload = decode_json_object(row["payload_json"])
    if not _confirmation_delivery_enabled(payload):
        return
    directory = str(
        payload.get("directory") or row["directory_path"] or "/"
    )
    file_count = len([
        item for item in (payload.get("files") or []) if isinstance(item, dict)
    ])
    event = NotificationEvent(
        "⌛ 人工确认已过期",
        fields=(
            ("目标媒体", payload.get("identity") or "待确认媒体"),
            ("所在目录", directory),
            NOTIFICATION_SECTION_BREAK,
            ("涉及文件", f"{file_count} 个视频"),
            ("处理状态", "候选有效期已结束，文件保持原位"),
            ("附带说明", "重新执行整理时会再次尝试识别。"),
        ),
        layout="relaxed",
    )
    _enqueue_confirmation_delivery(
        conn,
        token=str(row["token"] or ""),
        event_json=serialize_notification_event(event),
        chat_id=str(row["chat_id"] or ""),
        message_id=_confirmation_message_id(payload),
        timestamp=timestamp,
    )


def _publish_expired_confirmation(row) -> bool:
    token = str(row["token"] or "")
    expired = organize_confirmations_repo.expire_organize_confirmation_with_delivery(token)
    if expired is None:
        return False
    if _confirmation_delivery_enabled(decode_json_object(expired["payload_json"])):
        _dispatch_ended_confirmation(token)
    _maybe_update_parent_organize_rollup(
        str(expired["organize_task_id"] or ""), chat_id=str(expired["chat_id"] or ""),
    )
    return True


def _expire_due_pending_confirmations(
    *, token: str = "", limit: int = 100,
) -> int:
    rows = organize_confirmations_repo.list_due_pending_organize_confirmations(token=token, limit=limit)
    expired = 0
    for row in rows:
        try:
            expired += int(_publish_expired_confirmation(row))
        except Exception as exc:  # noqa: BLE001 - 单卡投影失败不能阻塞其它过期项。
            logger.warning(
                "人工确认过期收口失败 token=%s type=%s",
                str(row["token"] or "")[:6],
                type(exc).__name__,
            )
    return expired


def _raise_if_confirmation_expired(row) -> None:
    if (
        str(row["status"] or "") == "pending"
        and str(row["expires_at"] or "") <= db.now()
    ):
        _expire_due_pending_confirmations(
            token=str(row["token"] or ""), limit=1,
        )
        raise ValueError("确认操作已过期，请重新执行整理")


def _run_confirmation_maintenance() -> bool:
    """低频处理未点击过期与进程中断后尚未回写的父汇总。"""
    expired = _expire_due_pending_confirmations(limit=100)
    _reconcile_unapplied_parent_rollups(limit=50)
    return expired >= 100


def _dispatch_ended_confirmation(token: str) -> None:
    try:
        _dispatch_due_confirmation_delivery(token)
    except Exception as exc:  # noqa: BLE001 - 终态与投递意图已落库，由现有队列补偿。
        logger.warning("整理确认终态投递暂不可用 token=%s type=%s", token[:6], type(exc).__name__)


def cancel_confirmation(
    token: str, *, chat_id: str, message_id: int | str | None = None,
    expected_skip_snapshot: str | None = None,
    expected_log_ids: Iterable[int] = (),
) -> dict:
    current = organize_confirmations_repo.get_organize_confirmation(token)
    if current is None:
        raise ValueError("确认操作不存在或已失效")
    expected_chat = str(current["chat_id"] or "")
    if expected_chat and expected_chat != (chat_id or ""):
        raise ValueError("确认操作不存在或已失效")
    if expected_skip_snapshot is None:
        _raise_if_confirmation_expired(current)
    else:
        organize_confirmations_repo.require_organize_confirmation_skip_snapshot(current, expected_skip_snapshot)
    payload = decode_row(current)
    directory = str(current["directory_path"] or "/")
    try:
        resolved_message_id = int(message_id or 0)
    except (TypeError, ValueError):
        resolved_message_id = 0
    terminal_event = NotificationEvent(
        "⏸️ 已暂不处理",
        fields=(
            ("所在目录", directory),
            NOTIFICATION_SECTION_BREAK,
            ("处理状态", "文件保持原位（本次待确认状态已结束）"),
            ("附带说明", "需要时可重新执行整理生成新候选。"),
        ),
        layout="relaxed",
    )
    delivery_enabled = _confirmation_delivery_enabled(payload)
    organize_confirmations_repo.cancel_organize_confirmation(
        token,
        chat_id=chat_id,
        event_json=serialize_notification_event(terminal_event),
        message_id=resolved_message_id or None,
        enqueue_delivery=delivery_enabled,
        resolution="deferred",
        expected_skip_snapshot=expected_skip_snapshot,
        expected_log_ids=expected_log_ids,
    )
    if delivery_enabled:
        _dispatch_ended_confirmation(token)
    try:
        _maybe_update_parent_organize_rollup(
            str(current["organize_task_id"] or ""), chat_id=(chat_id or ""),
        )
    except Exception as exc:  # noqa: BLE001 - 终态已落库，汇总投影只做补偿。
        logger.warning(
            "人工确认暂不处理后父汇总更新失败 token=%s type=%s",
            token[:6], type(exc).__name__,
        )
    return {"cancelled": True, "directory": directory}


def skip_confirmation(
    token: str, *, chat_id: str, message_id: int | str | None = None,
    expected_skip_snapshot: str | None = None,
    expected_log_ids: Iterable[int] = (),
) -> dict:
    """显式跳过无可用元数据的光鸭待确认组，并同步结束日志状态。"""
    current = organize_confirmations_repo.get_organize_confirmation(token)
    if current is None:
        raise ValueError("确认操作不存在或已失效")
    expected_chat = str(current["chat_id"] or "")
    if expected_chat and expected_chat != (chat_id or ""):
        raise ValueError("确认操作不存在或已失效")
    if expected_skip_snapshot is None:
        _raise_if_confirmation_expired(current)
    else:
        organize_confirmations_repo.require_organize_confirmation_skip_snapshot(current, expected_skip_snapshot)
    payload = decode_row(current)
    if confirmation_kind(payload) != "guangya" or not bool(
        payload.get("allow_skip_terminal")
    ):
        raise ValueError("该确认操作不支持跳过")
    directory = str(current["directory_path"] or "/")
    try:
        resolved_message_id = int(message_id or 0)
    except (TypeError, ValueError):
        resolved_message_id = 0
    terminal_event = NotificationEvent(
        "⏭️ 跳过待确认项",
        fields=(
            ("目标媒体", payload.get("identity") or "未识别媒体"),
            ("所在目录", directory),
            NOTIFICATION_SECTION_BREAK,
            ("涉及文件", f"{len(payload.get('files') or [])} 个视频"),
            ("处理状态", "文件保持原位（本次待确认状态已结束）"),
            ("附带说明", "以后重新执行整理时仍会再次尝试识别。"),
        ),
        layout="relaxed",
    )
    delivery_enabled = _confirmation_delivery_enabled(payload)
    organize_confirmations_repo.cancel_organize_confirmation(
        token,
        chat_id=chat_id,
        event_json=serialize_notification_event(terminal_event),
        message_id=resolved_message_id or None,
        enqueue_delivery=delivery_enabled,
        resolution="skipped",
        expected_skip_snapshot=expected_skip_snapshot,
        expected_log_ids=expected_log_ids,
    )
    if delivery_enabled:
        _dispatch_ended_confirmation(token)
    try:
        _maybe_update_parent_organize_rollup(
            str(current["organize_task_id"] or ""), chat_id=(chat_id or ""),
        )
    except Exception as exc:  # noqa: BLE001 - 终态已落库，汇总投影只做补偿。
        logger.warning(
            "人工确认跳过后父汇总更新失败 token=%s type=%s",
            token[:6], type(exc).__name__,
        )
    return {"skipped": True, "directory": directory}


def _confirmation_result(row, payload: dict, candidate: dict) -> dict:
    status = str(row["status"])
    queue_position = (
        organize_confirmations_repo.get_organize_confirmation_queue_position(int(row["id"]))
        if status == "queued" else 0
    )
    return {
        "task_id": str(row["task_id"] or f"queue-{int(row['id']):06d}"),
        "candidate": candidate,
        "directory": str(
            payload.get("directory") or payload.get("source_name") or "待确认媒体"
        ),
        "file_count": len(payload.get("files") or []),
        "scope_summary": Organizer._confirmation_scope_summary(payload),
        "source_name": str(payload.get("source_name") or ""),
        "media_type": str(candidate.get("media_type") or ""),
        "status": status,
        "queue_position": queue_position,
    }


def _confirmation_selected_event(row, payload: dict, candidate: dict) -> NotificationEvent:
    """随确认认领持久化接纳状态，所有排队项及时清除候选按钮。"""
    identity_label = {"metatube": "MetaTube", "clean_title": "清洗标题"}.get(
        str(candidate.get("provider") or "").strip().lower(), "TMDB",
    )
    return NotificationEvent(
        f"✅ 已选择：{_candidate_display_name(candidate, '')}",
        fields=(
            ("目标媒体", _candidate_display_name(candidate, "")),
            ("类型", semantic_candidate_category(candidate)),
            (identity_label, str(candidate.get("external_id") or candidate.get("tmdb_id") or "")),
            ("涉及文件", Organizer._confirmation_scope_summary(payload)),
            ("存储来源", str(payload.get("source_name") or payload.get("directory") or "/")),
            NOTIFICATION_SECTION_BREAK,
            ("队列", str(row["task_id"] or f"queue-{int(row['id']):06d}")),
            ("处理状态", "已接纳，尚未完成"),
        ),
        footer="可以继续选择其他待确认媒体，系统会按点击顺序串行整理。",
        layout="relaxed",
    )


def _selected_candidate(row) -> tuple[dict, dict, int]:
    payload = decode_row(row)
    candidates = list(payload.get("candidates") or [])
    selected_index = int(row["selected_index"] if row["selected_index"] is not None else -1)
    if selected_index < 0 or selected_index >= len(candidates):
        raise ValueError("候选参数无效")
    return payload, dict(candidates[selected_index]), selected_index


def _dispatch_confirmation_token(token: str) -> dict:
    """尝试领取并启动一个排队任务；统一写锁繁忙时原样放回队列。"""
    row = organize_confirmations_repo.claim_queued_organize_confirmation(token)
    if row is None:
        return {"ok": False, "claimed": False}
    try:
        payload, candidate, selected_index = _selected_candidate(row)
    except Exception as exc:
        message = "确认任务数据损坏，请重新执行整理"
        raw_payload = decode_json_object(row["payload_json"])
        delivery_enabled = _confirmation_delivery_enabled(raw_payload)
        failure_event = NotificationEvent(
            "❌ Telegram 确认整理失败",
            fields=(
                ("所在目录", str(row["directory_path"] or "/")),
                NOTIFICATION_SECTION_BREAK,
                ("错误原因", message),
            ),
            footer="请重新执行整理生成新候选。",
            layout="relaxed",
        )
        chat_id = str(row["chat_id"] or "")
        organize_confirmations_repo.fail_organize_confirmation_with_delivery(
            token,
            error=message,
            event_json=serialize_notification_event(failure_event),
            chat_id=chat_id,
            message_id=None,
            enqueue_delivery=delivery_enabled,
        )
        if delivery_enabled:
            _dispatch_due_confirmation_delivery(token)
        logger.warning(
            "Telegram 排队整理数据损坏 token=%s type=%s",
            token[:6],
            type(exc).__name__,
        )
        try:
            _maybe_update_parent_organize_rollup(
                str(row["organize_task_id"] or ""), chat_id=chat_id,
            )
        except Exception as rollup_exc:  # noqa: BLE001 - 不覆盖已持久化失败终态。
            logger.warning(
                "损坏确认任务父汇总更新失败 token=%s type=%s",
                token[:6], type(rollup_exc).__name__,
            )
        return {"ok": False, "claimed": True, "terminal": True, "error": message}

    from app.modules.organize_tasks import get_organize_manager

    reference = str(
        payload.get("directory") or payload.get("source_name") or "待确认媒体"
    )
    chat_id = str(row["chat_id"] or "")
    actor = str(row["confirmation_actor"] or "human").strip().lower()
    if actor not in {"human", "agent"}:
        actor = "human"
    try:
        task = get_organize_manager().start_operation(
            "Agent 确认整理" if actor == "agent" else "Telegram 确认整理",
            reference,
            lambda: _execute_confirmation(
                token, payload, candidate,
                selected_index=selected_index, chat_id=chat_id, actor=actor,
            ),
        )
    except Exception as exc:
        organize_confirmations_repo.requeue_organize_confirmation(token, str(exc or "整理任务提交失败"))
        logger.warning(
            "Telegram 排队整理提交异常 token=%s type=%s",
            token[:6],
            type(exc).__name__,
        )
        return {"ok": False, "claimed": True, "busy": True, "error": str(exc)}

    if not task.get("ok"):
        error = str(task.get("error") or "统一整理队列暂时繁忙")
        organize_confirmations_repo.requeue_organize_confirmation(token, error)
        return {"ok": False, "claimed": True, "busy": True, "error": error}

    task_id = str(row["task_id"] or task.get("task_id") or "")
    return {
        "ok": True,
        "claimed": True,
        "task_id": task_id,
        "worker_task_id": str(task.get("task_id") or ""),
    }


def _dispatch_next_queued_confirmation() -> dict:
    row = organize_confirmations_repo.get_next_queued_organize_confirmation()
    if row is None:
        return {"ok": False, "idle": True}
    return _dispatch_confirmation_token(str(row["token"] or ""))


def _delivery_timestamp(delay_seconds: int = 0) -> str:
    return _timestamp(datetime.now() + timedelta(seconds=delay_seconds))


def _dispatch_due_confirmation_delivery(token: str = "") -> bool:
    current = _delivery_timestamp()
    stale_before = _delivery_timestamp(-_DELIVERY_LEASE_SECONDS)
    item = organize_confirmations_repo.claim_due_organize_confirmation_delivery(
        current_time=current, stale_before=stale_before, token=token
    )
    if item is None:
        return False

    delivery_id = int(item["id"])
    generation = int(item["lease_generation"])
    expected_revision = decode_json_object(item['event_json']).get('_expected_notification_revision')
    try:
        event = deserialize_notification_event(item["event_json"])
    except ValueError:
        event = NotificationEvent(
            "❌ Telegram 整理结果回执异常",
            footer="回执内容读取失败，请在日志记录中核对本次整理结果。",
            layout="relaxed",
        )
    chat_id = str(item["chat_id"] or "")
    token = str(item["confirmation_token"] or "").strip()
    confirmation = organize_confirmations_repo.get_organize_confirmation(token)
    payload = decode_json_object(confirmation["payload_json"]) if confirmation else {}
    thread_key = confirmation_notification_thread(token, payload)
    terminal = confirmation is None or confirmation["status"] not in {"queued", "running"}
    if (confirmation is not None and confirmation["status"] == "expired"
            and decode_json_object(confirmation["result_json"]).get("resolution") == "superseded"):
        # 升级前留下的接纳回执也按已落盘终态投影，不把旧事件当成终态。
        event = _superseded_confirmation_event(payload)
    try:
        # 接纳与终态复用同一回执；移交事务校验租约代数，迟到的接纳不能
        # 覆盖更晚的终态。发送、编辑与 message_id 仍由统一 outbox 管理。
        accepted = publish_confirmation_event(
            event,
            chat_id=chat_id,
            token=token,
            message_id=item["message_id"],
            terminal=terminal,
            error=str(event.title).startswith(("❌", "⚠️")),
            deliver_now=terminal,
            expected_confirmation_delivery=(delivery_id, generation),
            expected_revision=expected_revision,
        )
        if not accepted and obsolete_confirmation_retry(thread_key, item["event_json"], chat_id=chat_id):
            accepted = True
        if not accepted and expected_revision is not None:
            from app.modules.telegram_notification_center import get_notification_thread_snapshot
            from app.modules.telegram_notification_policy import NotificationTopic

            snapshot = get_notification_thread_snapshot(
                thread_key, topic=NotificationTopic.CONFIRMATION, chat_id=chat_id,
            )
            # 历史补偿排队后线程已更新或清理，旧首版卡的更新即作废。
            accepted = snapshot is None or snapshot.revision != expected_revision
    except Exception as exc:
        accepted = False
        logger.warning(
            "Telegram 整理回执移交失败 token=%s type=%s",
            token[:6],
            type(exc).__name__,
        )
    if accepted:
        completed = organize_confirmations_repo.complete_organize_confirmation_delivery(
            delivery_id, expected_lease_generation=generation, sent_at=current
        )
        if not completed:
            logger.info(
                "Telegram 整理回执已移交，但投递租约已变化 token=%s",
                token[:6],
            )
        elif (expected_revision is None and confirmation is not None and confirmation["organize_task_id"]
              and not confirmation["rollup_applied"] and confirmation["status"] == "completed"
              and decode_json_object(confirmation["result_json"]).get("resolution") == "reorganized"):
            _reconcile_parent_rollup(confirmation)
        return True

    attempts = max(0, int(item["attempts"] or 0))
    delay = _DELIVERY_RETRY_SECONDS[min(attempts, len(_DELIVERY_RETRY_SECONDS) - 1)]
    organize_confirmations_repo.retry_organize_confirmation_delivery(
        delivery_id,
        expected_lease_generation=generation,
        next_attempt_at=_delivery_timestamp(delay),
        error="UnifiedNotificationHandoffFailed",
    )
    return True


def _confirmation_dispatch_loop(
    stop_event: threading.Event | None = None,
    wakeup_event: threading.Event | None = None,
) -> None:
    stop_event = stop_event or _dispatch_stop
    wakeup_event = wakeup_event or _dispatch_wakeup
    next_maintenance_at = 0.0
    while not stop_event.is_set():
        try:
            # stop() 可能在 while 条件检查后立刻触发；查询前再次确认，
            # 避免测试库/应用资源已经开始释放时仍访问 SQLite。
            if stop_event.is_set():
                break
            now_monotonic = time.monotonic()
            if now_monotonic >= next_maintenance_at:
                has_expiry_backlog = _run_confirmation_maintenance()
                next_maintenance_at = (
                    now_monotonic
                    if has_expiry_backlog
                    else now_monotonic + _CONFIRMATION_MAINTENANCE_SECONDS
                )
            if _dispatch_due_confirmation_delivery():
                continue
            row = organize_confirmations_repo.get_next_queued_organize_confirmation()
            if row is None:
                wakeup_event.wait(2.0)
                wakeup_event.clear()
                continue

            if stop_event.is_set():
                break
            token = str(row["token"] or "")
            result = _dispatch_confirmation_token(token)
            if result.get("ok"):
                while not stop_event.is_set():
                    current = organize_confirmations_repo.get_organize_confirmation(token)
                    if current is None or str(current["status"] or "") != "running":
                        break
                    _dispatch_due_confirmation_delivery()
                    wakeup_event.wait(_DISPATCH_POLL_SECONDS)
                    wakeup_event.clear()
                continue
        except Exception as exc:
            logger.error(
                "Telegram 整理确认队列调度异常 type=%s",
                type(exc).__name__,
                exc_info=True,
            )

        wakeup_event.wait(_DISPATCH_POLL_SECONDS)
        wakeup_event.clear()


def _publish_recognition_review(completed: Row) -> None:
    token = str(completed["token"])
    row = organize_confirmations_repo.get_organize_confirmation(token)
    if (row is None or row["status"] != "pending" or row["expires_at"] <= db.now()
            or any(row[key] != completed[key] for key in ("review_status", "review_started_at", "review_result_json"))):
        return
    payload = decode_row(row)
    if (not payload.get("review_only") and not payload.get("_batch_auto_confirm")) or not _confirmation_delivery_enabled(payload):
        return
    chat_id = str(row["chat_id"] or "")
    if batch_id := str(payload.get("_confirmation_batch") or ""):
        from app.modules.telegram_confirmation_batch import publish_batch_summary
        publish_batch_summary(batch_id, chat_id=chat_id, update_existing_only=True)
        return
    if not payload.get("discover_candidates"):
        return

    from app.modules.telegram_notification_center import get_notification_thread_snapshot
    from app.modules.telegram_notification_policy import NotificationTopic

    snapshot = get_notification_thread_snapshot(
        confirmation_notification_thread(token, payload), topic=NotificationTopic.CONFIRMATION, chat_id=chat_id,
    )
    if snapshot is None or confirmation_token_from_event(snapshot.event) != token:
        return
    actions = _confirmation_actions(token, payload.get("candidates") or [], bool(payload.get("allow_skip_terminal")))
    review = decode_json_object(row["review_result_json"])
    event = _render_confirmation_card(replace(snapshot.event, actions=actions), payload, summary=review.get("summary") or "")
    publish_confirmation_event(event, token=token, chat_id=chat_id, deliver_now=False, expected_revision=snapshot.revision)


def _notify_recognition_review(row: Row) -> None:
    try:
        _publish_recognition_review(row)
    except Exception as exc:
        logger.warning("Agent 复核回执更新失败 token=%s type=%s", str(row["token"])[:6], type(exc).__name__)


def _finish_recognition_review(claim: Row, status: str, result: dict, *, candidates: list[dict] | None = None, manual_only: bool = False) -> str:
    row = organize_confirmations_repo.save_organize_confirmation_review(
        claim, status=status, result=result, discovered_candidates=candidates, manual_only=manual_only,
    )
    if row is None:
        return "ownership_lost"
    _notify_recognition_review(row)
    return status


def _process_recognition_review_row(row, *, discovery_scraper: TMDBScraper | None = None) -> str:
    """处理一条已领取记录；只返回审计状态，不暴露模型上下文。"""
    token = str(row["token"] or "")
    if not feature_gate.recognition_review_enabled():
        return _finish_recognition_review(row, "cancelled", {
            "reason_code": "disabled", "summary": "Agent 主动复核已关闭，保留人工确认",
        })
    payload = decode_row(row)
    from app.modules.agent_recognition_review import review_confirmation_payload

    review_options: dict[str, Any] = {"discovery_scraper": discovery_scraper} if discovery_scraper is not None else {}
    checkpoint = decode_json_object(row["review_result_json"]).get("continuation")
    # 旧版本可能在入队前留下完整回执。没有可续跑的检查点时从冻结范围重新核验。
    if isinstance(checkpoint, dict) and checkpoint and checkpoint.get("complete") is not True:
        review_options["checkpoint"] = checkpoint
    decision = review_confirmation_payload(payload, **review_options)
    audit = decision.audit_payload()
    readonly_result = {**audit, "summary": redact_sensitive_text(decision.summary)[:500]}

    def defer_review(result: dict, *, wait_kind: str = "provider", delay_seconds: int = 0, retry_at: str = "") -> str:
        if not feature_gate.recognition_review_enabled():
            return _finish_recognition_review(row, "cancelled", {
                **result, "reason_code": "disabled_before_retry",
                "summary": "Agent 主动复核已关闭，未安排后续自动重试",
            })
        attempt = max(1, int(row["review_attempts"]))
        delay = _REVIEW_RETRY_SECONDS[min(attempt - 1, len(_REVIEW_RETRY_SECONDS) - 1)]
        if type(delay_seconds) is int and delay_seconds > 0:
            delay = min(delay_seconds, 86400) if wait_kind != "provider" else max(delay, min(delay_seconds, 86400))
        deferred = organize_confirmations_repo.defer_organize_confirmation_review(
            row, result=result, delay_seconds=delay, wait_kind=wait_kind, retry_at=retry_at,
        )
        if deferred is None:
            return "ownership_lost"
        _notify_recognition_review(deferred)
        return (f"{wait_kind}_wait" if wait_kind != "provider" else "retry_wait") if deferred["review_status"] == "pending" else "failed"

    if not decision.approved and getattr(decision, "retryable", False) is True:
        return defer_review(
            audit, wait_kind=getattr(decision, "wait_kind", "") or "provider",
            delay_seconds=getattr(decision, "retry_after_seconds", 0),
            retry_at=getattr(decision, "retry_at", ""),
        )
    current = organize_confirmations_repo.get_organize_confirmation(token)
    if decision.discovered_candidates or (current is not None and decode_row(current).get("review_only")):
        return _finish_recognition_review(row, decision.status, readonly_result, candidates=decision.discovered_candidates)
    if not decision.approved:
        return _finish_recognition_review(row, decision.status, audit)
    if payload.get("_batch_auto_confirm"):
        try:
            _validate_agent_batch_authorization(payload)
        except DirectoryScrapeConflictError:
            return _finish_recognition_review(row, decision.status, {
                **readonly_result, "summary": "复核已完成；批量自动整理已关闭，等待人工确认。",
                "automatic_block_reason": "batch_auto_confirmation_disabled",
            }, manual_only=True)

    # 用户可能在模型复核期间关闭开关。执行所有权竞争前再读取一次配置，
    # 保证关闭动作立即阻止新的自动确认，而不是等下一条任务才生效。
    if not feature_gate.recognition_review_enabled():
        return _finish_recognition_review(row, "cancelled", {
            **audit, "reason_code": "disabled_before_confirmation",
            "summary": "Agent 主动复核已关闭，保留人工确认",
        })

    # 入队与完整审计一并提交，提交前仍保留可续跑的检查点。
    assert decision.candidate_index is not None
    try:
        start_confirmation(
            token,
            decision.candidate_index,
            chat_id=str(row["chat_id"] or ""),
            actor="agent",
            expected_review_started_at=row["review_started_at"],
            review_audit=audit,
        )
    except EpisodeResearchError as exc:
        from app.modules.episode_research_service import _TRANSIENT_REASONS

        result = {**audit, "reason_code": exc.code, "summary": str(exc)}
        if exc.code in _TRANSIENT_REASONS:
            return defer_review(result, delay_seconds=exc.retry_after_seconds)
        return _finish_recognition_review(
            row, "cancelled" if exc.code == "episode_research_disabled" else "abstained",
            {**result, "candidate_index": None, "episode_research_receipt": None},
        )
    except _CompetingCandidatesError as exc:
        return _finish_recognition_review(row, "abstained", {
            **audit, "reason_code": "competing_candidates_unresolved",
            "candidate_index": None, "episode_research_receipt": None, "summary": str(exc),
        })
    except (ValueError, DirectoryScrapeConflictError) as exc:
        current = organize_confirmations_repo.get_organize_confirmation(token)
        if (current is not None and current["status"] == "pending"
                and decode_row(current).get("review_only")):
            return _finish_recognition_review(row, decision.status, readonly_result)
        if isinstance(exc, DirectoryScrapeConflictError) and payload.get("_batch_auto_confirm"):
            return _finish_recognition_review(row, decision.status, {
                **readonly_result, "summary": "复核已完成；自动整理授权或预检发生变化，等待人工确认。",
                "automatic_block_reason": "batch_auto_confirmation_changed",
            }, manual_only=True)
        if isinstance(exc, _ProactiveAuthorizationError):
            return _finish_recognition_review(row, "cancelled", {
                **audit, "reason_code": "disabled_before_confirmation", "summary": str(exc),
            })
        _finish_recognition_review(row, "cancelled", {
            **audit, "reason_code": "ownership_lost", "summary": "人工操作或快照变化已先完成，Agent 未执行",
        })
        logger.info(
            "Agent 识别复核未取得执行权 token=%s reason=%s",
            token[:6],
            str(exc)[:120],
        )
        return "ownership_lost"
    logger.info(
        "Agent 识别复核已提交 token=%s candidate=%s confidence=%.3f",
        token[:6],
        decision.candidate_index,
        decision.confidence,
    )
    return "approved"


def _recognition_review_loop(
    stop_event: threading.Event | None = None,
    wakeup_event: threading.Event | None = None,
) -> None:
    stop_event = stop_event or _review_stop
    wakeup_event = wakeup_event or _review_wakeup
    recovery_requested = threading.Event()
    readers: dict[str, dict[str, Any]] = {}
    active: dict[Future, str] = {}

    def recover_claims():
        try:
            with _review_claim_guard:
                recovery_requested.clear()
                recovered, failed = organize_confirmations_repo.recover_interrupted_organize_confirmation_reviews(
                    exclude_claims=tuple(_review_inflight),
                )
            if recovered:
                logger.info("恢复 Agent 主动识别复核 count=%s", recovered)
            for row in failed:
                _notify_recognition_review(row)
        except Exception as exc:  # noqa: BLE001 - 下轮继续恢复，保留仍在运行的原领取。
            recovery_requested.set()
            logger.warning("恢复 Agent 主动识别复核失败 type=%s", type(exc).__name__)

    def finish_failure(row, exc, summary):
        try:
            _finish_recognition_review(row, "failed", {
                "reason_code": "worker_error", "summary": summary, "failure_code": type(exc).__name__,
            })
            return True
        except Exception:
            logger.warning("Agent 复核失败回执保存异常 token=%s", str(row["token"])[:6], exc_info=True)
            return False

    def release_claim(claim_key, recover=False):
        with _review_claim_guard:
            if claim_key is not None:
                _review_inflight.discard(claim_key)
            if recover:
                recovery_requested.set()
        _review_slots.release()

    def run(row, scraper, claim_key):
        recover = False
        try:
            _process_recognition_review_row(row, discovery_scraper=scraper)
        except Exception as exc:  # 单组故障不阻断另一批只读复核。
            logger.warning("Agent 主动识别复核队列异常 type=%s", type(exc).__name__, exc_info=True)
            recover = not finish_failure(row, exc, "Agent 复核异常，已保留人工确认")
        finally:
            release_claim(claim_key, recover)

    def retire(key):
        readers.pop(key)["scraper"].close()

    recover_claims()
    try:
        with ThreadPoolExecutor(max_workers=_REVIEW_CONCURRENCY, thread_name_prefix="recognition-read") as executor:
            while not stop_event.is_set() or active:
                if recovery_requested.is_set() and not stop_event.is_set():
                    recover_claims()
                for future, key in list(active.items()):
                    if future.done():
                        future.result()
                        active.pop(future)
                        if key in readers:
                            readers[key]["in_use"] -= 1
                            readers[key]["used"] = time.monotonic()
                for key, entry in list(readers.items()):
                    if not entry["in_use"] and time.monotonic() - entry["used"] >= 300:
                        retire(key)
                while not stop_event.is_set() and len(active) < _REVIEW_CONCURRENCY:
                    # 全局信号量跨 dispatcher 热重启生效；旧线程尚在收尾时也
                    # 不会额外扩张 Provider 并发，领取状态仍由数据库原子保护。
                    if not _review_slots.acquire(blocking=False):
                        break
                    row = None
                    claim_key = None
                    try:
                        with _review_claim_guard:
                            row = organize_confirmations_repo.claim_next_organize_confirmation_review()
                            if row is not None:
                                claim_key = (str(row["token"]), str(row["review_started_at"] or ""))
                                _review_inflight.add(claim_key)
                        if row is None:
                            _review_slots.release()
                            break
                        payload = decode_row(row)
                        key = str(payload.get("_confirmation_batch") or "")
                        if not key and len(payload.get("files") or []) > organize_confirmations_repo.MAX_REVIEW_FILES:
                            key = "case:" + str(row["token"])
                        if key and key not in readers:
                            idle = [name for name, entry in readers.items() if not entry["in_use"]]
                            if len(readers) >= 8 and idle:
                                retire(min(idle, key=lambda name: readers[name]["used"]))
                            readers[key] = {"scraper": TMDBScraper(), "in_use": 0, "used": time.monotonic()}
                        scraper = readers[key]["scraper"] if key else None
                        future = executor.submit(run, row, scraper, claim_key)
                        active[future] = key
                        if key:
                            readers[key]["in_use"] += 1
                        future.add_done_callback(lambda _future: wakeup_event.set())
                    except Exception as exc:
                        logger.warning("Agent 复核领取异常 type=%s", type(exc).__name__, exc_info=True)
                        recover = row is not None and not finish_failure(row, exc, "只读复核资源不可用")
                        release_claim(claim_key, recover)
                        break
                if not stop_event.is_set() or active:
                    wakeup_event.wait(_DISPATCH_POLL_SECONDS)
                    wakeup_event.clear()
    finally:
        # executor 已等待运行中的只读任务退出；不会关闭仍被使用的 Client。
        for key in list(readers):
            retire(key)


def start_recognition_review_dispatcher() -> None:
    """启动独立只读复核消费者；不占用文件整理执行线程。"""
    global _review_thread, _review_accepting, _review_stop, _review_wakeup
    with _review_guard:
        _review_accepting = True
        active = (
            _review_thread is not None
            and _review_thread.is_alive()
            and not _review_stop.is_set()
        )
        if not active:
            _review_stop = threading.Event()
            _review_wakeup = threading.Event()
            _review_thread = threading.Thread(
                target=_recognition_review_loop,
                args=(_review_stop, _review_wakeup),
                name="agent-recognition-review",
                daemon=True,
            )
            _review_thread.start()
    _review_wakeup.set()


def wake_recognition_review_dispatcher() -> bool:
    """唤醒复核消费者；应用关闭期间不会擅自重建线程。"""
    with _review_guard:
        if not _review_accepting or _review_stop.is_set():
            return False
        thread = _review_thread
        if thread is None or not thread.is_alive():
            return False
        _review_wakeup.set()
        return True


def stop_recognition_review_dispatcher(timeout: float = 2.0) -> bool:
    """停止复核消费者；未处理记录在下次启动时恢复。"""
    global _review_thread, _review_accepting
    with _review_guard:
        _review_accepting = False
        stop_event = _review_stop
        wakeup_event = _review_wakeup
        stop_event.set()
        wakeup_event.set()
        thread = _review_thread
    if thread and thread.is_alive() and thread is not threading.current_thread():
        thread.join(max(0.0, float(timeout)))
    stopped = thread is None or not thread.is_alive()
    with _review_guard:
        if _review_thread is thread and stopped:
            _review_thread = None
    return stopped


def start_confirmation_dispatcher() -> None:
    """在应用启动阶段启用持久化确认队列消费者；重复调用安全。"""
    global _dispatch_thread, _dispatch_accepting, _dispatch_stop, _dispatch_wakeup
    with _dispatch_guard:
        _dispatch_accepting = True
        active = (
            _dispatch_thread is not None
            and _dispatch_thread.is_alive()
            and not _dispatch_stop.is_set()
        )
        if not active:
            _dispatch_stop = threading.Event()
            _dispatch_wakeup = threading.Event()
            _dispatch_thread = threading.Thread(
                target=_confirmation_dispatch_loop,
                args=(_dispatch_stop, _dispatch_wakeup),
                name="telegram-organize-confirmations",
                daemon=True,
            )
            _dispatch_thread.start()
    _dispatch_wakeup.set()
    start_recognition_review_dispatcher()


def wake_confirmation_dispatcher() -> bool:
    """唤醒已启用的消费者；关机期间不会清除停止信号或重建线程。"""
    with _dispatch_guard:
        if not _dispatch_accepting or _dispatch_stop.is_set():
            return False
        thread = _dispatch_thread
        if thread is None or not thread.is_alive():
            return False
        _dispatch_wakeup.set()
        return True


def stop_confirmation_dispatcher(timeout: float = 2.0) -> bool:
    """停止队列消费者；返回是否已退出，queued 项留待下次启动。"""
    global _dispatch_thread, _dispatch_accepting
    with _dispatch_guard:
        _dispatch_accepting = False
        stop_event = _dispatch_stop
        wakeup_event = _dispatch_wakeup
        stop_event.set()
        wakeup_event.set()
        thread = _dispatch_thread
    if thread and thread.is_alive() and thread is not threading.current_thread():
        thread.join(max(0.0, float(timeout)))
    stopped = thread is None or not thread.is_alive()
    with _dispatch_guard:
        if _dispatch_thread is thread and stopped:
            _dispatch_thread = None
    review_stopped = stop_recognition_review_dispatcher(timeout=timeout)
    return (stopped and review_stopped)


def start_confirmation(
    token: str,
    selected_index: int,
    *,
    chat_id: str,
    actor: str = "human",
    explicit_approval: bool = False,
    dispatch: bool = True,
    expected_snapshot: tuple[str, str] | None = None,
    expected_review_started_at: str | None = None,
    review_audit: dict | None = None,
) -> dict:
    """持久化确认选择；人工与 Agent 竞争同一个一次性 pending 所有权。"""
    normalized_actor = (actor or "human").strip().lower()
    if normalized_actor not in {"human", "agent"}:
        raise ValueError("确认执行者无效")
    preview = organize_confirmations_repo.get_organize_confirmation(token)
    if preview is None:
        raise ValueError("确认操作不存在或已失效")
    expected_chat = str(preview["chat_id"] or "")
    if expected_chat and expected_chat != (chat_id or ""):
        raise ValueError("确认操作不存在或已失效")
    if expected_snapshot is not None and (preview["payload_json"], preview["review_result_json"]) != expected_snapshot:
        raise ValueError("确认材料已变化，请重新预览")
    if expected_review_started_at is not None and (preview["review_status"] != "running"
            or preview["review_started_at"] != expected_review_started_at):
        raise ValueError("复核领取已变化")
    _raise_if_confirmation_expired(preview)

    payload = decode_row(preview)
    if preview["status"] == "pending" and organize_confirmations_repo.MANUAL_SEASON_CORRECTION_KEY in payload:
        raise ValueError(str(preview["error"] or _WEB_SEASON_CORRECTION_GUIDE))
    candidates = list(payload.get("candidates") or [])
    if selected_index < 0 or selected_index >= len(candidates):
        raise ValueError("候选参数无效")
    retry_index, _ = organize_confirmations_repo.confirmation_retry(preview, payload)
    if retry_index is not None and selected_index != retry_index:
        raise ValueError("该重试确认已绑定其他候选")
    candidate = dict(candidates[selected_index])
    status = str(preview["status"] or "pending")
    if (
        status in {"running", "completed", "failed"}
        and int(preview["selected_index"] if preview["selected_index"] is not None else -1) == selected_index
        and (normalized_actor == "human" or preview["confirmation_actor"] == "agent")
        and organize_confirmations_repo.next_cloud_archive_settlement(token=token) is not None
    ):
        from app.modules.organize_tasks import get_organize_manager

        writer = get_organize_manager()._lock
        if writer.acquire(blocking=False):
            try:
                recover_cloud_archive_settlement(token=token)
                preview = organize_confirmations_repo.get_organize_confirmation(token) or preview
                status = str(preview["status"] or "pending")
            finally:
                writer.release()
    proactive = normalized_actor == "agent" and not explicit_approval and status == "pending"
    if normalized_actor == "agent" and status == "pending":
        receipt = (_episode_research_receipt(review_audit, review_status="approved")
                   if review_audit is not None else episode_research_receipt_from_row(preview))
        if receipt is not None:
            from app.modules.episode_research_service import (
                revalidate_episode_research_receipt,
            )
            revalidate_episode_research_receipt(
                payload, receipt, expected_candidate_index=selected_index,
                explicit_approval=explicit_approval,
            )
    if proactive:
        with _proactive_confirmation_admission(payload, candidate):
            _require_tmdb_competition_proof(payload, selected_index, review_audit or {})
        expected_snapshot = (preview["payload_json"], preview["review_result_json"])

    if status in {"queued", "running", "completed"}:
        if (
            normalized_actor == "agent"
            and str(preview["confirmation_actor"] or "") != "agent"
        ):
            raise ValueError("人工操作已先取得确认所有权")
        if int(preview["selected_index"] if preview["selected_index"] is not None else -1) != selected_index:
            raise ValueError("该媒体已选择其他候选，不能重复修改")
        return _confirmation_result(
            preview, payload, candidate
        ) | {"replayed": True}
    if status != "pending":
        raise ValueError("该确认操作已处理")
    validate_confirmation_group(payload, candidate)

    try:
        row = organize_confirmations_repo.claim_organize_confirmation(
            token,
            chat_id=chat_id,
            selected_index=selected_index,
            actor=normalized_actor,
            explicit_approval=explicit_approval,
            expected_snapshot=expected_snapshot,
            expected_review_started_at=expected_review_started_at,
            review_audit=review_audit,
            admission=(lambda: _proactive_confirmation_admission(payload, candidate, writing=True)) if proactive else None,
            event_json=(
                serialize_notification_event(_confirmation_selected_event(preview, payload, candidate))
                if _confirmation_delivery_enabled(payload) else ""
            ),
            message_id=_confirmation_message_id(payload),
        )
    except ValueError:
        # 两个相同回调可同时读到 pending；数据库只允许一个认领成功。
        # 失败方重新读取真实状态，同候选按幂等重放处理，不误报“已处理”。
        current = organize_confirmations_repo.get_organize_confirmation(token)
        if expected_review_started_at is None and current is not None and current["status"] in {"queued", "running", "completed"}:
            if (
                normalized_actor == "agent"
                and str(current["confirmation_actor"] or "") != "agent"
            ):
                raise ValueError("人工操作已先取得确认所有权")
            current_index = int(
                current["selected_index"]
                if current["selected_index"] is not None else -1
            )
            if current_index == selected_index:
                current_payload = decode_row(current)
                current_candidate = dict(
                    list(current_payload.get("candidates") or [])[selected_index]
                )
                return _confirmation_result(
                    current,
                    current_payload,
                    current_candidate,
                ) | {"replayed": True}
            if str(current["status"] or "") in {"queued", "running"}:
                raise ValueError("该媒体已选择其他候选，不能重复修改")
        if current is not None and str(current["status"] or "") == "expired":
            raise ValueError("确认操作已过期，请重新执行整理")
        raise
    # 原子入队时已经绑定 queue_id；此后不得清空 error，worker 可能已经失败。
    if dispatch:
        _dispatch_due_confirmation_delivery(token)
        _dispatch_next_queued_confirmation()
        wake_confirmation_dispatcher()
    current = organize_confirmations_repo.get_organize_confirmation(token) or row
    return _confirmation_result(current, payload, candidate)


def _validate_snapshot(client: GuangYaClient, item: dict, *, role: str) -> None:
    file_id = str(item.get("file_id") or "").strip()
    current = client.file_info(file_id) if file_id else None
    if current is None or current.is_dir:
        raise DirectoryScrapeConflictError(f"{role}已不存在，请重新执行整理")
    mismatches = []
    if (current.name or "") != str(item.get("name") or ""):
        mismatches.append("文件名")
    expected_parent = str(item.get("parent_id") or "")
    if expected_parent and (current.parent_id or "") != expected_parent:
        mismatches.append("所在目录")
    if (current.size or 0) != int(item.get("size") or 0):
        mismatches.append("文件大小")
    expected_etag = str(item.get("etag") or "")
    if expected_etag and (current.etag or "") != expected_etag:
        mismatches.append("ETag")
    if mismatches:
        raise DirectoryScrapeConflictError(
            f"{role}在通知后发生变化（{'、'.join(mismatches)}），请重新执行整理"
        )


def _validate_metatube_confirmation_identity(
    payload: dict, detail: dict, rules: OrganizeRules,
) -> None:
    source_codes: set[str] = set()
    source_values = [str(payload.get("directory") or "")]
    source_values.extend(
        str(item.get("name") or "")
        for item in (payload.get("files") or [])
        if isinstance(item, dict)
    )
    for value in source_values:
        identifier = extract_nsfw_identifier(value, rules.nsfw_strip_domains)
        if identifier is not None:
            source_codes.add(normalize_code(identifier.code))
    resolved_code = normalize_code(str(detail.get("number") or ""))
    if not source_codes:
        raise ValueError("待确认文件未提取到可校验番号，不能套用 MetaTube 元数据")
    if not resolved_code or resolved_code not in source_codes:
        raise ValueError("MetaTube 候选番号与待确认文件不一致")


def _resolve_guangya_confirmation_candidate(
    payload: dict, candidate: dict, rules: OrganizeRules,
) -> tuple[TMDBScraper, MatchResult, dict, str]:
    provider = _candidate_provider(candidate)
    external_id = _candidate_external_id(candidate)
    media_type = str(candidate.get("media_type") or "").strip().lower()
    scraper = TMDBScraper()
    try:
        if provider == "tmdb":
            tmdb_id = str(candidate.get("tmdb_id") or "").strip()
            if not tmdb_id or media_type not in {"movie", "tv"}:
                raise ValueError("TMDB 候选媒体参数无效")
            try:
                detail = scraper.get_detail_with_credits(tmdb_id, media_type)
                match = scraper.match_from_tmdb(tmdb_id, media_type)
            except Exception as exc:
                raise ConfirmationRetryableError(
                    "TMDB 服务暂时不可用，请稍后重试"
                ) from exc
            if not detail or not match.tmdb_id or match.need_confirm:
                raise ConfirmationRetryableError(
                    "TMDB 候选暂时无法确认，请稍后重试"
                )
        elif provider == "metatube":
            if media_type != "movie" or not external_id:
                raise ValueError("MetaTube 候选媒体参数无效")
            if not rules.nsfw_exclusive:
                raise ValueError("当前来源不是成人专用来源，已拒绝 MetaTube 候选")
            if not (rules.nsfw_metatube_endpoint or "").strip():
                raise ValueError("MetaTube 服务地址未配置")
            recognizer = None
            try:
                recognizer = NsfwRecognizer(
                    rules.nsfw_metatube_endpoint,
                    rules.nsfw_metatube_token,
                    strip_domains=rules.nsfw_strip_domains,
                    timeout=rules.nsfw_timeout_seconds,
                )
                match, detail = recognizer.resolve(external_id)
            finally:
                close = getattr(recognizer, "close", None)
                if callable(close):
                    close()
            _validate_metatube_confirmation_identity(payload, detail, rules)
        elif provider == "clean_title":
            if media_type != "movie" or not external_id:
                raise ValueError("清洗标题候选参数无效")
            if not rules.nsfw_exclusive:
                raise ValueError("当前来源不是成人专用来源，已拒绝清洗标题入库")
            seed = next((
                str(item.get("name") or "")
                for item in (payload.get("files") or [])
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ), str(payload.get("directory") or ""))
            fallback = build_clean_title_candidate(seed, rules.nsfw_strip_domains)
            if fallback is None:
                raise ValueError("待确认文件未提取到有效番号，不能清洗标题入库")
            resolved_id = (fallback.get("external_id") or "").strip()
            if normalize_code(external_id) != normalize_code(resolved_id):
                raise ValueError("清洗标题候选番号与待确认文件不一致")
            # 标题由服务端根据原始文件重新生成，不能信任回传候选中的可修改文本。
            title = (fallback.get("title") or resolved_id).strip()
            detail = {
                **dict(fallback.get("metadata") or {}),
                "number": resolved_id,
                "title": title,
                "fallback": True,
            }
            match = MatchResult(
                title=title,
                media_type="movie",
                confidence=1.0,
                provider="clean_title",
                external_id=resolved_id,
                metadata=detail,
                status="matched",
            )
        else:
            raise ValueError("候选媒体来源无效")
        match.locked = True
        match.need_confirm = False
        match.matched_by = "telegram_confirmation"
        return scraper, match, detail, provider
    except Exception:
        scraper.close()
        raise


def _record_confirmation_learning(
    scraper: TMDBScraper,
    payload: dict,
    candidate: dict,
    match,
) -> list[str]:
    """Best-effort persist an explicit Telegram choice without affecting cloud writes."""
    warnings: list[str] = []
    selected_tmdb_id = str(candidate.get("tmdb_id") or match.tmdb_id or "").strip()
    seen_contexts: set[tuple[str, str]] = set()
    for item in payload.get("files") or []:
        raw_name = (item or {}).get("name")
        parent_path = (item or {}).get("recognition_parent_path")
        if not isinstance(raw_name, str) or not raw_name.strip() or not isinstance(parent_path, str) or not parent_path.strip():
            continue
        key = (raw_name, parent_path)
        if key in seen_contexts:
            continue
        seen_contexts.add(key)
        try:
            scraper.confirm(
                raw_name,
                selected_tmdb_id,
                str(match.title or candidate.get("title") or "").strip(),
                str(match.year or candidate.get("year") or "").strip(),
                str(match.media_type or candidate.get("media_type") or "").strip(),
                parent_path=parent_path,
            )
        except Exception as exc:
            warnings.append(f"人工确认识别知识保存失败: {raw_name}")
            logger.warning(
                "Telegram 人工确认识别知识保存失败 parent=%s type=%s",
                parent_path or "根目录",
                type(exc).__name__,
            )
    return warnings


def _confirmation_unresolved_error(stats: dict) -> str:
    """返回固定候选仍无法形成安全计划时的终态错误。"""
    unresolved = safe_int(stats.get("need_confirm"), 0, minimum=0)
    if unresolved <= 0:
        return ""
    reasons = [
        str(item or "").strip()
        for item in (stats.get("confirmations") or [])
        if str(item or "").strip()
    ]
    detail = reasons[0] if reasons else "所选候选仍未通过安全整理校验"
    return (
        f"所选媒体仍有 {unresolved} 个文件无法完成安全规划：{detail}。"
        "文件保持原位，请检查文件名中的季集编号后重新整理"
    )


def _confirmation_source_display(payload: dict) -> str:
    source = str(payload.get("source_name") or "").strip()
    directory = str(payload.get("directory") or "").strip()
    if directory and directory != "/" and directory.startswith("/"):
        return directory  # 兼容旧的非根绝对路径载荷。
    if directory not in ("", "/"):
        return f"{source.rstrip('/')}/{directory}" if source else directory
    return source or ("/" if directory == "/" else "路径未记录")


def _confirmation_result_event(
    payload: dict, candidate: dict, stats: dict, *, actor: str = "human"
) -> NotificationEvent:
    moved = safe_int(stats.get("moved"), 0, minimum=0)
    metadata = safe_int(stats.get("metadata_moved"), 0, minimum=0)
    skipped = safe_int(stats.get("skipped"), 0, minimum=0)
    duplicate_recycled = safe_int(stats.get("duplicate_recycled"), 0, minimum=0)
    failed = safe_int(stats.get("failed"), 0, minimum=0)
    unresolved = safe_int(stats.get("need_confirm"), 0, minimum=0)
    warnings = len(list(stats.get("warnings") or []))
    downstream = organize_handoff_downstream(stats) if stats.get("strm") else {}
    partial = bool(
        failed
        or unresolved
        or warnings
        or stats.get("empty_dir_cleanup_failed")
        or stats.get("source_dir_cleanup_failed")
        or stats.get("duplicate_cleanup_failed")
        or downstream.get("partial")
    )
    result_label = (
        f"已移动 {moved} · 元数据 {metadata} · 跳过 {max(0, skipped - duplicate_recycled)} · 失败 {failed}"
    )
    if duplicate_recycled:
        result_label += f" · 同版本已回收 {duplicate_recycled}"
    if unresolved:
        result_label += f" · 待确认 {unresolved}"
    actor_label = "Agent 确认" if actor == "agent" else "人工确认"
    # 下载目录收尾在确认终态落盘后执行，也可能延迟重试；不要把收尾前的
    # 数量冻结进确认 outbox，最终结果沿用下载事务自己的通知/记录。
    download_cleanup = bool(stats.get("download_staging_identity"))
    return NotificationEvent(
        f"⚠️ {actor_label}整理部分完成" if partial else f"✅ {actor_label}整理完成",
        fields=(
            ("目标媒体", _candidate_display_name(candidate)),
            *(( ("入库方式", "清洗入库 · 无完整元数据"), ) if _clean_review_candidate(candidate) else ()),
            ("源文件目录", _confirmation_source_display(payload)),
            NOTIFICATION_SECTION_BREAK,
            ("执行结果", result_label),
            *(( ("目录清理", "由下载流程核验收尾，结果见下载记录"), ) if download_cleanup else ()),
            *(( ("空目录清理", f"已清理 {safe_int(stats.get('empty_dirs_cleaned'), 0, minimum=0)} 个"), )
              if "empty_dirs_cleaned" in stats and not download_cleanup else ()),
            *(( ("目录保留说明", "；".join(stats["empty_dir_cleanup_reasons"])), )
              if stats.get("empty_dir_cleanup_reasons") and not download_cleanup else ()),
            ("STRM 状态", _terminal_status_label(downstream.get("strm", "等待回执"))),
            ("媒体库刷新", _terminal_status_label(
                downstream.get("media_refresh"), media_library=True,
            )),
        ),
        layout="relaxed",
    )


def _confirmation_message_id(payload: dict) -> int | None:
    try:
        message_id = int(payload.get("_telegram_message_id") or 0)
    except (TypeError, ValueError):
        return None
    return message_id if message_id > 0 else None


def _confirmation_delivery_enabled(payload: dict) -> bool:
    return not bool(payload.get(_NOTIFICATION_SUPPRESSED_KEY))


def _superseded_confirmation_event(payload: dict) -> NotificationEvent:
    return NotificationEvent(
        "♻️ 待确认项已被新候选替代",
        fields=(
            ("目标媒体", payload.get("identity") or "待确认媒体"),
            ("处理状态", "原确认已撤下"),
        ),
        footer="请查看本次重扫生成的新候选。",
        layout="relaxed",
    )


def enqueue_superseded_confirmation_delivery(conn, confirmation: Row, *, timestamp: str) -> None:
    """和重扫撤票同事务废弃旧接纳，保留原消息的终态编辑意图。"""
    from app.modules.telegram_notification_center import notification_thread_event_key
    from app.repositories.telegram_notifications import _enqueue_confirmation_delivery

    payload = decode_json_object(confirmation["payload_json"])
    if (payload.get("kind") or "guangya") != "guangya" or not _confirmation_delivery_enabled(payload):
        return
    token = str(confirmation["token"])
    bridge = conn.execute(
        "SELECT chat_id,message_id FROM organize_confirmation_delivery_outbox WHERE confirmation_token=?",
        (token,),
    ).fetchone()
    chat_id = str(confirmation["chat_id"] or (bridge["chat_id"] if bridge else "") or "")
    batch_id = str(payload.get("_confirmation_batch") or "")
    thread_key = f"confirmation-batch:{batch_id}" if batch_id else confirmation_notification_thread(token, payload)
    event_key = notification_thread_event_key(thread_key, topic="confirmation", chat_id=chat_id)
    previous = conn.execute(
        "SELECT id,message_id,status,revision FROM telegram_notification_outbox WHERE event_key=?", (event_key,),
    ).fetchone()
    message_id = ((previous["message_id"] if previous and (previous["message_id"] or 0) > 0 else None)
                  or (bridge["message_id"] if bridge else None) or _confirmation_message_id(payload))
    if previous is not None and not batch_id:
        # 尚未领取的旧内容不能抢在终态前发送。sending 保留原租约，让已在途的
        # 首次发送回执继续认领原 message_id，终态随后沿同一线程更新。
        conn.execute(
            "UPDATE telegram_notification_outbox SET status='suppressed',last_error='OrganizeConfirmationSuperseded',"
            "updated_at=? WHERE id=? AND status IN ('pending','retry_wait')",
            (timestamp, previous["id"]),
        )
    if message_id or (previous is not None and previous["status"] in ("sending", "outcome_unknown")):
        event_json = serialize_notification_event(_superseded_confirmation_event(payload))
        if previous is not None and not batch_id:
            encoded = decode_json_object(event_json)
            encoded["_expected_notification_revision"] = previous["revision"]
            event_json = json.dumps(encoded, ensure_ascii=False)
        _enqueue_confirmation_delivery(
            conn, token=token, event_json=event_json,
            chat_id=chat_id, message_id=message_id, timestamp=timestamp,
        )
    elif bridge is not None:
        # 旧卡从未送达，无需另发一条撤票消息。递增代数也使已领取的接纳无法移交。
        conn.execute(
            "UPDATE organize_confirmation_delivery_outbox SET status='sent',lease_generation=lease_generation+1,"
            "last_error='OrganizeConfirmationSuperseded',sent_at=?,updated_at=? WHERE confirmation_token=?",
            (timestamp, timestamp, token),
        )


def enqueue_reorganized_confirmation_delivery(
    conn, confirmation: Row, *, timestamp: str, repair_existing: bool = False,
) -> None:
    """在重整收口事务内登记终态；相同回执不重置租约、重试或后续卡片。"""
    from app.modules.telegram_media_projection import attach_bounded_media_details
    from app.modules.telegram_notification_center import notification_thread_event_key
    from app.modules.telegram_notification_policy import NotificationTopic
    from app.notifier import _format_season_episode_range
    from app.repositories.telegram_notifications import _enqueue_confirmation_delivery

    payload = decode_row(confirmation)
    if not _confirmation_delivery_enabled(payload):
        return
    message_id = _confirmation_message_id(payload)
    expected_revision = None
    if repair_existing:
        key = notification_thread_event_key(
            confirmation_notification_thread(confirmation["token"], payload), topic=NotificationTopic.CONFIRMATION,
            chat_id=str(confirmation['chat_id'] or ''),
        )
        previous = conn.execute(
            "SELECT * FROM telegram_notification_outbox WHERE event_key=? AND message_id>0 "
            "AND status='sent' AND revision=1 AND delivered_revision=1", (key,),
        ).fetchone()
        if previous is None or not any(
            isinstance(action, dict)
            and str(action.get('callback_data') or '').startswith(f"orgc:{confirmation['token']}:")
            for action in decode_json_object(previous['event_json']).get('actions', [])
        ):
            return
        message_id = int(previous['message_id'])
        expected_revision = int(previous['revision'])
    stats = json.loads(confirmation['result_json'])
    moved = safe_int(stats.get('moved'), 0, minimum=0)
    recycled = safe_int(stats.get('duplicate_recycled'), 0, minimum=0)
    result_label = f"{moved} 个文件已整理完成"
    if recycled:
        result_label = f"入库 {moved} 个 · 同版本已回收 {recycled} 个"
    downstream = stats.get('_downstream') or {}
    event = NotificationEvent(
        "⚠️ Web 重新整理完成，后续处理需核对" if downstream.get("partial") else "✅ Web 重新整理完成",
        fields=(
            ("源文件目录", _confirmation_source_display({
                "source_name": confirmation['source_name'],
                "directory": confirmation['directory_path'], **payload,
            })),
            NOTIFICATION_SECTION_BREAK,
            ("执行结果", result_label),
            *((("STRM 状态", _terminal_status_label(downstream.get("strm"))),
               ("媒体库刷新", _terminal_status_label(downstream.get("media_refresh"), media_library=True)))
              if downstream else ()),
        ),
        footer=downstream.get("error") or "本确认已通过 Web 重新整理完成，无需再次选择候选。",
        layout="relaxed",
    )
    log_ids = list(dict.fromkeys(
        value for value in stats.get('organize_log_ids', []) if type(value) is int and value > 0
    ))
    blocks = []
    if log_ids:
        marks = ','.join('?' for _ in log_ids)
        for media in conn.execute(
            "SELECT title,year,media_type,season,json_group_array(episode) AS episodes "
            f"FROM organize_log WHERE id IN ({marks}) AND source='guangya' "
            "AND status='success' AND legacy_incomplete=0 "
            "GROUP BY provider,tmdb_id,external_id,title,year,media_type,season ORDER BY MIN(id)", log_ids,
        ):
            title = str(media['title'] or '媒体标题未记录')
            year = f" ({media['year']})" if media['year'] else ''
            position = ''
            if media['media_type'] == 'tv':
                position = _format_season_episode_range(media['season'], json.loads(media['episodes']))
                if not position and media['season'] is not None:
                    position = f"S{media['season']:02d}"
            blocks.append(f"{title}{year}" + (f" · {position}" if position else ''))
    event = attach_bounded_media_details(event, blocks)
    encoded = json.loads(serialize_notification_event(event))
    existing = conn.execute(
        'SELECT event_json FROM organize_confirmation_delivery_outbox WHERE confirmation_token=?',
        (confirmation['token'],),
    ).fetchone()
    if existing is not None:
        previous_event = decode_json_object(existing['event_json'])
        previous_event.pop('_expected_notification_revision', None)
        if previous_event == encoded:
            return
    if expected_revision is not None:
        encoded['_expected_notification_revision'] = expected_revision
    _enqueue_confirmation_delivery(
        conn, token=str(confirmation['token']), event_json=json.dumps(encoded, ensure_ascii=False),
        chat_id=str(confirmation['chat_id'] or ''), message_id=message_id,
        timestamp=timestamp,
    )


def _local_confirmation_result_event(
    payload: dict, candidate: dict, result: dict, *, actor: str = "human"
) -> NotificationEvent:
    moved = len(list(result.get("moved") or []))
    deleted = len(list(result.get("deleted_junk") or []))
    warnings = len(list(result.get("warnings") or []))
    refresh_status = str(result.get("media_refresh_status") or "")
    partial = bool(warnings or refresh_status == "failed")
    if actor == "agent":
        event_title = (
            "⚠️ 本地媒体 Agent 确认整理部分完成"
            if partial
            else "✅ 本地媒体 Agent 确认整理完成"
        )
    else:
        event_title = (
            "⚠️ 本地媒体确认整理部分完成"
            if partial
            else "✅ 本地媒体确认整理完成"
        )
    return NotificationEvent(
        event_title,
        fields=(
            ("目标媒体", _candidate_display_name(candidate)),
            ("存储来源", payload.get("source_name") or "本地媒体"),
            NOTIFICATION_SECTION_BREAK,
            ("执行结果", f"已移动 {moved} · 清理 {deleted} · 警告 {warnings}"),
            ("媒体库刷新", _terminal_status_label({
                "completed": "已刷新", "queued": "已排队",
                "failed": "刷新失败", "skipped": "未启用",
            }.get(refresh_status, "已处理"), media_library=True)),
        ),
        layout="relaxed",
    )


def _execute_local_media_confirmation(
    token: str, payload: dict, candidate: dict, *,
    selected_index: int, chat_id: str, actor: str = "human"
) -> dict:
    claimed_task = False
    task_id = safe_int(payload.get("local_task_id"), 0, minimum=0)
    delivery_enabled = _confirmation_delivery_enabled(payload)
    qb_client = None
    try:
        if task_id <= 0:
            raise ValueError("本地媒体确认任务无效，请前往 Web 重新处理")
        owner = str(payload.get("owner") or "admin").strip() or "admin"
        expected_version = safe_int(payload.get("local_task_version"), 0, minimum=0)
        expected_source_id = safe_int(payload.get("local_source_id"), 0, minimum=0)
        expected_digest = str(payload.get("snapshot_digest") or "").strip()
        rules_snapshot = str(payload.get("rules_snapshot") or "").strip()
        tmdb_id = str(candidate.get("tmdb_id") or "").strip()
        media_type = str(candidate.get("media_type") or "").strip().lower()
        if not tmdb_id or media_type not in {"movie", "tv"}:
            raise ValueError("候选媒体参数无效")
        if expected_version <= 0 or expected_source_id <= 0 or not expected_digest or not rules_snapshot:
            raise ValueError("本地媒体确认快照无效，请前往 Web 重新处理")

        task = local_media_repo.get_local_media_task(task_id, owner=owner)
        if task is None or task.status != "requires_manual":
            raise ValueError("本地媒体任务已变化，请前往 Web 查看最新状态")
        if task.version != expected_version or task.source_id != expected_source_id:
            raise ValueError("本地媒体任务已更新，请前往 Web 重新确认")
        source = local_media_repo.get_local_media_source(task.source_id, owner=owner)
        if source is None:
            raise ValueError("本地媒体来源已删除，请前往 Web 重新配置")

        from app.modules.local_media_scheduler import get_local_media_scheduler

        scheduler = get_local_media_scheduler()
        inspection = scheduler.service.inspect_task(owner, task_id)
        if str(inspection.get("digest") or "") != expected_digest:
            raise ValueError("源文件在通知后发生变化，请前往 Web 重新检查")
        if not local_media_repo.claim_local_media_confirmation_task(
            task_id,
            owner=owner,
            expected_version=expected_version,
            expected_snapshot_digest=(task.snapshot_digest or ""),
            confirmed_snapshot_digest=expected_digest,
            tmdb_id=tmdb_id,
            media_type=media_type,
            rules_snapshot=rules_snapshot,
            season_override=payload.get("season_override"),
            episode_override=payload.get("episode_override"),
            numbering_mode=str(payload.get("numbering_mode") or "auto"),
            title=str(candidate.get("title") or ""),
            year=str(candidate.get("year") or ""),
            confirmation_actor=actor,
        ):
            raise ValueError("本地媒体任务已被其他操作认领，请前往 Web 查看最新状态")
        claimed_task = True
        current = local_media_repo.get_local_media_task(task_id, owner=owner)
        if current is None:
            raise ValueError("本地媒体任务不存在")
        qb_client = scheduler.qb_factory() if current.qb_hash else None
        result = scheduler.service.execute_task(owner, task_id, qb_client=qb_client)
        if str(result.get("status") or "") != "completed":
            reason = str(
                (result.get("preview") or {}).get("reason")
                or "本地媒体仍需补充季集等信息"
            )
            raise ValueError(f"{reason}；请前往 Web 继续处理")
        terminal_event = _local_confirmation_result_event(
            payload, candidate, result, actor=actor
        )
        organize_confirmations_repo.complete_organize_confirmation_with_delivery(
            token,
            result_json=json.dumps(result, ensure_ascii=False, default=str),
            event_json=serialize_notification_event(terminal_event),
            chat_id=chat_id,
            message_id=_confirmation_message_id(payload),
            enqueue_delivery=delivery_enabled,
        )
        if delivery_enabled:
            _dispatch_due_confirmation_delivery(token)
        return {"candidate": candidate, "stats": result, "local_task_id": task_id}
    except Exception as exc:
        message = str(exc or "本地媒体确认整理失败").strip() or "本地媒体确认整理失败"
        if claimed_task and task_id > 0:
            try:
                current = local_media_repo.get_local_media_task(
                    task_id, owner=str(payload.get("owner") or "admin")
                )
                if current is not None and current.status == "recognizing":
                    failure_status = (
                        "requires_manual"
                        if bool(getattr(exc, "requires_manual", False))
                        else "failed"
                    )
                    local_media_repo.update_local_media_task(
                        task_id,
                        owner=current.owner,
                        status=failure_status,
                        error=message,
                    )
                    current = local_media_repo.get_local_media_task(task_id, owner=current.owner)
            except Exception:
                logger.warning(
                    "本地媒体确认失败状态保存异常 task=%s", task_id, exc_info=True
                )
        logger.warning(
            "本地媒体确认整理失败 token=%s type=%s",
            token[:6],
            type(exc).__name__,
        )
        failure_event = NotificationEvent(
            "❌ 本地媒体 Agent 确认整理失败"
            if actor == "agent"
            else "❌ 本地媒体确认整理失败",
            fields=(
                ("目标文件", payload.get("directory") or "本地媒体"),
                ("候选媒体", _candidate_display_name(candidate, "")),
                NOTIFICATION_SECTION_BREAK,
                ("错误原因", message),
            ),
            footer="请前往 Web 的本地媒体待确认页继续处理。",
            layout="relaxed",
        )
        organize_confirmations_repo.fail_organize_confirmation_with_delivery(
            token,
            error=message,
            event_json=serialize_notification_event(failure_event),
            chat_id=chat_id,
            message_id=_confirmation_message_id(payload),
            enqueue_delivery=delivery_enabled,
        )
        if delivery_enabled:
            _dispatch_due_confirmation_delivery(token)
        raise
    finally:
        close = getattr(qb_client, "close", None)
        if callable(close):
            try:
                close()
            except Exception as close_exc:
                logger.warning(
                    "关闭本地媒体确认 qB 客户端失败 task=%s type=%s",
                    task_id,
                    type(close_exc).__name__,
                )


def _execute_confirmation(
    token: str, payload: dict, candidate: dict, *,
    selected_index: int, chat_id: str, actor: str = "human"
) -> dict:
    try:
        if confirmation_kind(payload) == "local_media":
            return _execute_local_media_confirmation(
                token,
                payload,
                candidate,
                selected_index=selected_index,
                chat_id=chat_id,
                actor=actor,
            )
        return _execute_guangya_confirmation(
            token,
            payload,
            candidate,
            selected_index=selected_index,
            chat_id=chat_id,
            actor=actor,
        )
    finally:
        # 成功、不可重试失败都在各自执行器内先落终态；由唯一出口尝试
        # 收口父汇总。写前可重试失败会以相同指纹签发新的 pending 行，
        # 最新行尚未终结，因此不会把旧 token 的失败提前计入父汇总。
        row = organize_confirmations_repo.get_organize_confirmation(token)
        if row is not None and str(row["status"] or "") in (
            _TERMINAL_CONFIRMATION_STATUSES
        ):
            try:
                _maybe_update_parent_organize_rollup(
                    str(row["organize_task_id"] or ""),
                    chat_id=str(row["chat_id"] or chat_id or ""),
                )
            except Exception as exc:  # noqa: BLE001 - 不让投影失败反转整理结果。
                logger.warning(
                    "人工确认执行后父汇总更新失败 token=%s type=%s",
                    token[:6], type(exc).__name__,
                )


def _natural_sort_key(value: str) -> tuple[object, ...]:
    return tuple(
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"(\d+)", (value or ""))
    )


def _confirmed_multipart_overrides(payload: dict, files: list[dict]) -> dict[object, int]:
    if str(payload.get("multipart_strategy") or "") != "sequence":
        return {}
    ordered = sorted(
        files, key=lambda item: _natural_sort_key(str(item.get("name") or ""))
    )
    directory = str(payload.get("directory") or "")
    overrides: dict[object, int] = {}
    for index, item in enumerate(ordered, 1):
        name = str(item.get("name") or "")
        overrides[name] = index
        overrides[(directory, name)] = index
    return overrides


def _confirmation_notification_threads(
    token: str, payload: dict, *, chat_id: str,
) -> list[dict[str, object]]:
    threads: list[dict[str, object]] = [{
        "topic": "confirmation",
        "thread_key": confirmation_notification_thread(token, payload),
        "token": token,
        "chat_id": (chat_id or ""),
        "topic_enabled": True,
    }]
    organize_task_id = str(payload.get("organize_task_id") or "").strip()
    if organize_task_id and isinstance(payload.get("organize_rollup"), dict):
        threads.append({
            "topic": "organize",
            "thread_key": f"organize:{organize_task_id}",
            "task_id": organize_task_id,
            "chat_id": (chat_id or ""),
            "topic_enabled": True,
        })
    return threads


def _finalize_confirmed_downloads(payload: dict, client, stats: dict, rules: OrganizeRules,
                                  *, confirmation_token: str = '',
                                  cancel_check: Callable[[], bool] | None = None) -> list[int]:
    """完成确认后收口原下载业务；通知rollup不是删除权限或业务身份。"""

    from app.modules.organize_tasks import OrganizeTaskManager
    from app.repositories.download_staging import (
        complete_staging_confirmation_phase,
        requests_for_download_confirmation,
    )

    request_ids: list[int] = []
    cleanup_ids: list[int] = []
    try:
        if cancel_check is not None and cancel_check():
            stats["stopped"] = 1
            return []
        rows = requests_for_download_confirmation(payload)
        for row in rows:
            if (row.get("gy_status") != "completed"
                    or row.get("status") not in ("completed", "submitted", "downloading", "manual_review")
                    or row.get("organize_status") in ("resubmitted", "cleared", "failed", "stopped")
                    or row.get("attention_cleared_at")):
                continue
            request_ids.append(int(row["id"]))
            if not confirmation_token:
                closed = row.get("organize_status") == "completed" or complete_staging_confirmation_phase(row)
                if closed and not any(stats.get(key) for key in (
                    "failed", "need_confirm", "stopped", "scan_errors", "audit_failures",
                    "duplicate_cleanup_failed",
                )):
                    cleanup_ids.append(int(row["id"]))
        if not request_ids:
            return []  # 普通手动确认无下载业务，不能误入下载维护或污染成功统计。
        if confirmation_token:
            # 新确认的意图已与终态原子持久化；这里只是当前写锁内的尽力快速路径。
            from app.modules.download_staging_reconcile import reconcile_with_client
            from app.modules.organize_tasks import get_organize_manager
            report = reconcile_with_client(
                client, rules=rules, confirmation_token=confirmation_token,
                writer_lock=get_organize_manager()._lock,
            )
        else:
            # 保留既有直接调用契约；历史自动补偿由持久队列单独选取，不重跑确认。
            if not cleanup_ids:
                if request_ids:
                    Organizer._append_reason(stats, "empty_dir_cleanup_reasons", "原下载整理阶段尚未成功收口，已保留隔离目录", limit=8)
                return request_ids
            # 绝不能传 organizer.client：候选 Scoped 视图看不到未选择的文件。
            report = OrganizeTaskManager._cleanup_download_staging(
                client, cleanup_ids,
                [{"id": str(row["gy_target_dir"]), "name": str(row["gy_staging_name"])}
                 for row in rows if int(row["id"]) in cleanup_ids],
                rules=rules,
                source_stats={str(row["gy_target_dir"]): stats for row in rows if int(row["id"]) in cleanup_ids},
                cancel_check=cancel_check,
            )
        if cancel_check is not None and cancel_check():
            stats["stopped"] = 1
        if str(payload.get("source_dir_id") or "") in report.get("_cleaned_roots", []):
            stats["source_dir_cleaned"] = int(stats.get("source_dir_cleaned") or 0) + 1
        stats["empty_dirs_cleaned"] = int(stats.get("empty_dirs_cleaned") or 0) + int(report.get("cleaned") or 0)
        for reason in report.get("reasons", []):
            Organizer._append_reason(stats, "empty_dir_cleanup_reasons", reason, limit=8)
        failures = sum(int(report.get(key) or 0) for key in ("scan_failures", "delete_failures", "unsupported", "unavailable"))
        if failures and not confirmation_token:
            stats["empty_dir_cleanup_failed"] = int(stats.get("empty_dir_cleanup_failed") or 0) + failures
        stats["download_staging_cleanup"] = {key: value for key, value in report.items() if not key.startswith("_")}
    except Exception as exc:  # noqa: BLE001 - 快速路径失败不取消已提交终态/持久意图。
        logger.warning("人工确认后下载目录收尾失败 type=%s", type(exc).__name__)
        # 清理的瞬时失败不能污染确认成功证据，否则恢复队列会被自己的失败字段冻结。
        stats["download_staging_cleanup"] = {"deferred": True, "reason": "收尾暂不可用，将由持久队列复核"}
        Organizer._append_reason(stats, "empty_dir_cleanup_reasons", "下载目录收尾暂不可用，将由后台退避复核", limit=8)
    return request_ids


def _cleanup_confirmed_source(
    payload: dict, organizer: Organizer, rules: OrganizeRules, stats: dict, *,
    departed_targets: dict[str, str | None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> None:
    """候选确认和日志纠偏只收尾成功移动或回收的原父链，不接管下载隔离目录。"""
    recycled = stats.get("duplicate_recycled", 0)
    duplicate_cleanup = type(recycled) is int and recycled > 0
    if (not rules.clean_empty and not duplicate_cleanup) or not (stats.get("moved") or duplicate_cleanup) or any(
        stats.get(key) for key in (
            "failed", "need_confirm", "stopped", "scan_errors",
            "replacement_cleanup_failed", "duplicate_cleanup_failed", "audit_failures",
            "empty_dir_cleanup_failed",
        )
    ):
        return
    from app.modules.download_staging_cleanup import source_inside_protected_staging
    from app.modules.organize_tasks import _cleanup_manual_source_root

    try:
        source_id = str(payload.get("source_dir_id") or "").strip()
        parent_id = str(payload.get("source_parent_id") or "").strip()
        if not source_id or not parent_id:
            raise RuntimeError("来源目录身份缺失，已保留空目录")
        if not rules.clean_empty and parent_id not in (stats.get("duplicate_cleanup_parent_ids") or []):
            return  # 关闭普通清理时，只消费本次明确回收视频的精确原父目录。
        staging_ids = set(download_requests_repo.list_protected_guangya_staging_ids())
        if source_inside_protected_staging(organizer.client, parent_id, staging_ids):
            Organizer._append_reason(
                stats, "empty_dir_cleanup_reasons", "下载隔离目录由下载收尾处理，未执行通用清理", limit=8,
            )
            return
        parents = [directory_id for directory_id, *_ in organizer._source_ancestor_dirs([parent_id], source_id)]
        if len(parents) >= 64:
            raise RuntimeError("来源父链异常，已保留空目录")
        if rules.clean_empty:
            parents.append(source_id)
        cleanup_rules = replace(rules, clean_empty=True)
        cleaned_child_id = ""
        for directory_id in parents:
            cleaned = int(stats.get("empty_dirs_cleaned", 0) or 0)
            _cleanup_manual_source_root(
                organizer, directory_id, "", cleanup_rules, stats, trigger_type="manual",
                cancel_check=cancel_check,
                source_scope_id=source_id,
                release_source_id=source_id if rules.clean_empty else "",
                cleaned_child_id=cleaned_child_id,
                departed_targets=departed_targets,
            )
            if int(stats.get("empty_dirs_cleaned", 0) or 0) == cleaned:
                break  # 非空、受保护或清理失败时，不再向上尝试。
            cleaned_child_id = directory_id
    except Exception as exc:  # noqa: BLE001 - 收尾不能把已提交的入库变成失败或重放移动。
        logger.warning("确认入库后源目录收尾失败 type=%s", type(exc).__name__)
        stats["source_dir_cleanup_failed"] = int(stats.get("source_dir_cleanup_failed", 0) or 0) + 1
        Organizer._append_reason(
            stats, "empty_dir_cleanup_reasons", f"源目录收尾失败，已保留: {redact_sensitive_text(exc)[:300]}", limit=8,
        )


def _complete_cloud_archive_receipt(
    token: str, payload: dict, candidate: dict, stats: dict, *, chat_id: str, actor: str,
    recover_failed: bool = False,
) -> None:
    event = _confirmation_result_event(payload, candidate, stats, actor=actor)
    organize_confirmations_repo.complete_organize_confirmation_with_delivery(
        token,
        result_json=json.dumps(
            {**stats, organize_confirmations_repo.ARCHIVE_SETTLEMENT_KEY: True}, ensure_ascii=False, default=str,
        ),
        event_json=serialize_notification_event(event),
        chat_id=chat_id,
        message_id=_confirmation_message_id(payload),
        enqueue_delivery=_confirmation_delivery_enabled(payload),
        recover_failed=recover_failed,
    )


def _handoff_cloud_archive(
    token: str, payload: dict, stats: dict, rules: OrganizeRules, *, chat_id: str,
    actor: str, download_request_ids: list[int],
) -> None:
    delivery_enabled = _confirmation_delivery_enabled(payload)
    # 确认终态先于 STRM 入队；后续只补相同确认的投递与刷新回执。
    terminal_published = delivery_enabled and _dispatch_due_confirmation_delivery(token)
    warning = ""
    try:
        Organizer.trigger_post_actions(
            stats,
            rules,
            source_name=str(
                payload.get("directory") or payload.get("source_name")
                or ("Agent 确认" if actor == "agent" else "TG 人工确认")
            ),
            chat_id=chat_id,
            notify_result=False,
            strm_debounce_seconds=_confirmation_strm_debounce_seconds(payload),
            **({"download_request_ids": download_request_ids} if download_request_ids else {}),
            notification_threads=(
                _confirmation_notification_threads(token, payload, chat_id=chat_id) if delivery_enabled else []
            ),
        )
    except Exception as exc:
        warning = f"STRM 后处理启动失败：{redact_sensitive_text(exc)}"
        stats.setdefault("warnings", []).append(warning)
        stats["strm"] = {"ok": False, "error": warning}
        logger.warning("人工确认整理后处理启动失败 token=%s type=%s", token[:6], type(exc).__name__)
    handoff = stats.get("strm")
    organize_confirmations_repo.set_confirmation_strm_handoff(
        token, handoff if isinstance(handoff, dict) else {},
        organize_handoff_downstream(stats), warnings=stats.get("warnings"),
    )
    if terminal_published and rules.notify_enabled:
        try:
            _publish_confirmation_downstream(token, chat_id=chat_id)
        except Exception as exc:  # 后处理回执投递故障不改变已完成的整理。
            logger.warning("人工确认联动回执发布失败 token=%s type=%s", token[:6], type(exc).__name__)
    if warning and (organize_task_id := str(payload.get("organize_task_id") or "").strip()):
        from app.modules.telegram_organize_lifecycle import update_organize_lifecycle_downstream

        update_organize_lifecycle_downstream(
            organize_task_id, chat_id=chat_id, strm_status="启动失败",
            media_refresh="未触发", partial=True, error=warning,
        )
    if download_request_ids:
        try:
            from app.modules.telegram_download_lifecycle import publish_download_lifecycle

            for request_id in download_request_ids:
                publish_download_lifecycle(request_id, stats=stats)
        except Exception as exc:
            logger.warning("人工确认后下载事务通知刷新失败 type=%s", type(exc).__name__)


def recover_cloud_archive_settlement(after_id: int = 0, *, token: str = "") -> int:
    """持有整理写锁时，仅提交已有归档结果及下游交接。"""
    row = organize_confirmations_repo.next_cloud_archive_settlement(after_id, token=token)
    if row is None:
        return after_id
    token = row["token"]
    try:
        stats = organize_confirmations_repo.cloud_archive_settlement_result(row)
        if stats is None:
            return int(row["id"])
        payload, candidate, _ = _selected_candidate(row)
        chat_id = str(row["chat_id"] or "")
        actor = str(row["confirmation_actor"] or "human")
        current_rules = OrganizeRules.from_config()
        rules = restore_organize_rules_snapshot(payload.get("rules"), trusted_rules=current_rules)
        rules = replace(rules, link_strm=rules.link_strm and current_rules.link_strm,
                        emby_refresh=rules.emby_refresh and current_rules.emby_refresh)
        if row["status"] != "completed":
            _complete_cloud_archive_receipt(
                token, payload, candidate, stats, chat_id=chat_id, actor=actor,
                recover_failed=row["status"] == "failed",
            )
        downstream = stats.get("_downstream")
        if stats.get("_downstream_run_id") and isinstance(downstream, dict):
            # 回执先落库，进程可能在更新原消息前中断。补投影后才结清待办。
            if rules.notify_enabled:
                _publish_confirmation_downstream(token, chat_id=chat_id)
            organize_confirmations_repo.set_confirmation_strm_handoff(
                token, {"ok": True, "run_id": stats["_downstream_run_id"]}, downstream,
            )
        else:
            from app.repositories.download_staging import requests_for_download_confirmation, same_staging_identity

            identity = stats.get("download_staging_identity")
            request_ids = [
                int(owner["id"]) for owner in requests_for_download_confirmation(payload)
                if same_staging_identity(owner, identity)
            ] if isinstance(identity, dict) and identity else []
            _handoff_cloud_archive(token, payload, stats, rules, chat_id=chat_id, actor=actor,
                                   download_request_ids=request_ids)
    except Exception as exc:
        logger.warning("归档确认回执待恢复 token=%s type=%s", token[:6], type(exc).__name__)
    return int(row["id"])


def _execute_guangya_confirmation(
    token: str, payload: dict, candidate: dict, *,
    selected_index: int, chat_id: str, actor: str = "human"
) -> dict:
    # running 状态由 claim_queued_organize_confirmation 原子授予；worker 不得
    # 无条件重新取得所有权，否则重启恢复后的 failed 终态会被迟到执行覆盖。
    client = None
    scraper = None
    organizer = None
    write_started = False
    archive_settling = False
    download_settlement = None
    operation_token = f"recognition-confirm:{token}"
    delivery_enabled = _confirmation_delivery_enabled(payload)
    proactive = actor == "agent" and not payload.get("_explicit_approval")
    clean_boundary = (
        _AgentCleanWriteBoundary(payload, candidate)
        if proactive and _clean_review_candidate(candidate) else None
    )
    batch_automatic = proactive and payload.get("_batch_auto_confirm") is True
    batch_boundary = None
    episode_boundary = None
    write_boundary = clean_boundary or (_AgentProactiveWriteBoundary(payload, candidate) if proactive else None)

    def needs_safe_handoff() -> bool:
        return not archive_settling and write_boundary is not None and not write_boundary.media_write_attempted and (
            clean_boundary is not None or batch_automatic
            or bool(write_boundary.authorization_error)
        )

    def before_execute() -> None:
        nonlocal write_started
        organize_confirmations_repo.require_cloud_confirmation_write(token, download_settlement=download_settlement)
        write_started = True

    try:
        organize_confirmations_repo.require_cloud_confirmation_write(token)
        validate_confirmation_group(payload, candidate)
        if proactive:
            assert write_boundary is not None
            write_boundary.check_new_write()
            row = organize_confirmations_repo.get_organize_confirmation(token)
            try:
                _require_tmdb_competition_proof(
                    payload, selected_index, decode_json_object(row["review_result_json"]) if row else {},
                )
            except DirectoryScrapeConflictError as exc:
                write_boundary.authorization_error = str(exc)
                raise
        source_dir_id = str(payload.get("source_dir_id") or "").strip()
        current_rules = OrganizeRules.from_config().for_source(source_dir_id)
        changes = organize_rules_snapshot_changes(
            payload.get("rules"), current_rules, files=payload.get("files"),
        )
        if changes:
            labels = {
                "small_file_mb": f"小文件过滤阈值 {current_rules.small_file_mb} MB（含不合格或大小未知的视频）",
                "target_dir_id": "归档目标目录",
                "conflict_strategy": "文件覆盖策略",
                "nsfw_source_ids": "成人来源范围",
                "nsfw_enabled": "成人识别开关",
            }
            fields = "、".join(labels.get(key, key) for key in changes)
            raise DirectoryScrapeConflictError(f"整理规则已变化（{fields}），请重新执行整理后再确认")

        from app.repositories.download_staging import requests_for_download_confirmation, staging_identity_snapshot
        download_owners = requests_for_download_confirmation(payload, strict=True)
        if "download_request_ids" in payload and not download_owners:
            raise DirectoryScrapeConflictError("原下载请求关联已变化，请重新核对整理任务")
        if any(
            row.get("gy_status") != "completed"
            or row.get("status") not in ("completed", "submitted", "downloading", "manual_review")
            or row.get("organize_status") in ("resubmitted", "cleared", "stopped", "failed")
            or row.get("attention_cleared_at")
            for row in download_owners
        ):
            raise DirectoryScrapeConflictError("原下载请求已取消、重新提交或尚未下载完成，未执行整理")

        files = confirmation_files(payload)
        companions = [dict(item) for item in (payload.get("companions") or [])]
        source_snapshots = {
            str(item.get("file_id") or ""): GuangYaFile(
                str(item.get("file_id") or ""), str(item.get("name") or ""), False,
                int(item.get("size") or 0), str(item.get("etag") or ""),
                str(item.get("parent_id") or "0"),
            )
            for item in (*files, *companions)
        }
        parent_id = str(payload.get("source_parent_id") or "0")
        if not files or any(str(item.get("parent_id") or "0") != parent_id for item in files):
            raise DirectoryScrapeConflictError("待确认文件作用域无效，请重新执行整理")

        client = GuangYaClient()
        for item in files:
            _validate_snapshot(client, item, role="待确认视频")
        for item in companions:
            _validate_snapshot(client, item, role="伴随文件")
        if batch_automatic:
            batch_boundary = _AgentBatchWriteBoundary(payload, client=client)
            write_boundary = batch_boundary

        scraper, match, detail, provider = _resolve_guangya_confirmation_candidate(
            payload, candidate, current_rules,
        )

        position_overrides: dict[str | tuple[str, str], tuple[int | None, int | None]] = {
            str(item.get("name") or ""): (item.get("season"), item.get("episode"))
            for item in files
        }
        episode_proposal = _episode_research_for_execution(token, payload, selected_index, actor)
        if episode_proposal is not None:
            if provider != "tmdb" or match.tmdb_id != episode_proposal["tmdb_id"]:
                raise DirectoryScrapeConflictError("当前候选身份与季集研究不一致")
            # 联网重验耗时期间可能发生同ID内容变化；再次验证整包后才创建计划。
            for item in files:
                _validate_snapshot(client, item, role="研究视频")
            for item in companions:
                _validate_snapshot(client, item, role="研究伴随文件")
            position_overrides: dict[str | tuple[str, str], tuple[int | None, int | None]] = {
                str(files[row["file_index"]]["name"]): (row["target_season"], row["target_episode"])
                for row in episode_proposal["mappings"]
            }
            episode_boundary = _AgentEpisodeWriteBoundary(payload, episode_proposal, client=client)
            write_boundary = episode_boundary
        multipart_overrides = _confirmed_multipart_overrides(payload, files)
        allowed_ids = {
            str(item.get("file_id") or "") for item in (*files, *companions)
            if str(item.get("file_id") or "")
        }
        # 季集研究仍不扩大删除授权；清洗入库遵循清空目录开关，旧版本替换
        # 继续由写边界禁止。源空目录只在成功后沿已确认父链复核，不扫描其他子树。
        execution_rules = replace(current_rules, clean_empty=False) if episode_boundary or batch_boundary else current_rules
        if download_owners:
            download_settlement = {
                "download_staging_identity": staging_identity_snapshot(download_owners[0]),
                "download_staging_policy": "cleanup_empty" if execution_rules.clean_empty else "retained",
            }
        organizer = Organizer(
            client=client,
            before_plan_write=write_boundary,
            before_execute=before_execute,
            scraper=FixedMatchScraper(
                scraper,
                match,
                detail,
                preserve_specials=True,
                position_overrides=position_overrides,
                multipart_overrides=multipart_overrides,
                map_source_positions=provider == "tmdb" and episode_proposal is None,
            ),
        )
        organizer._validate_target_outside_source(parent_id, current_rules.target_dir_id)
        plans, _preview_stats = organizer.organize(
            parent_id,
            execution_rules,
            dry_run=True,
            post_actions=False,
            source_name=str(payload.get("directory") or payload.get("source_name") or ""),
            require_complete_scan=True,
            source_member_ids=frozenset(allowed_ids),
            source_snapshots=source_snapshots,
            group_pipeline=False,
            # 预览在线探测并预热缓存，保证随后只读缓存的执行阶段命名一致。
            media_probe_cache_only=False,
        )
        planned_ids = {str(plan.file_id) for plan in plans}
        expected_ids = {str(item.get("file_id") or "") for item in files}
        if planned_ids != expected_ids:
            raise DirectoryScrapeConflictError("待确认文件集合已变化，请重新执行整理")
        unresolved_error = _confirmation_unresolved_error(_preview_stats)
        if unresolved_error:
            # 人工按钮只确认媒体身份，并不授权绕过 TMDB 季集边界。固定
            # 候选若仍无法为全部文件形成安全计划，必须在任何写入前失败
            # 关闭；否则会出现“已完成 / 已移动 0”且父汇总吞掉文件的假成功。
            chapter_blocked = sum(
                getattr(plan, "confirmation_constraint", "") == "unresolved_chapter_season" for plan in plans
            )
            if chapter_blocked == _preview_stats["need_confirm"] and not _preview_stats.get("failed"):
                identity = f"{_candidate_display_name(candidate)}（{_candidate_identity_label(candidate)}）"
                raise _ChapterSeasonCorrectionRequired(
                    f"已选作品 {identity}，仍无法安全确定 TMDB 季号。文件保持原位。{_WEB_SEASON_CORRECTION_GUIDE}"
                )
            raise DirectoryScrapeConflictError(unresolved_error)

        if write_boundary is not None:
            for plan in plans:
                write_boundary(plan, "prepare")
        from app.modules.organize_probe_notifications import build_notification_context
        notification_context = build_notification_context(
            confirmation_token=token,
            chat_id=chat_id,
            # 下载归属来自上方严格校验后的 DB owners，不能直接信任卡片 IDs。
            download_request_ids=[int(row["id"]) for row in download_owners],
            notification_threads=_confirmation_notification_threads(token, payload, chat_id=chat_id),
            notify_enabled=delivery_enabled and execution_rules.notify_enabled,
            topic_enabled=delivery_enabled and execution_rules.notify_enabled and execution_rules.library_notify,
            # 无 rollup 的业务 taskID 不授权创建额外父线程；现有 threads 已限定通知范围。
            task_id="",
        )
        # 从这里开始 Organizer 可以调用真实 provider 写接口。即使异常看似
        # 瞬时，也不能再自动签发重试票据，必须先核对实际落盘结果。
        _plans, stats = organizer.organize(
            parent_id,
            execution_rules,
            dry_run=False,
            post_actions=False,
            source_name=str(payload.get("directory") or payload.get("source_name") or ""),
            require_complete_scan=True,
            source_member_ids=frozenset(allowed_ids),
            source_snapshots=source_snapshots,
            group_pipeline=False,
            # 执行阶段只读缓存，保持与确认预览一致；缓存由预览阶段预热。
            media_probe_cache_only=True,
            operation_token=operation_token,
            notification_context=notification_context,
        )
        archive_settling = bool(stats.get("moved") or stats.get("duplicate_recycled"))
        db.mark_organize_logs_confirmation_actor(operation_token, actor)
        if needs_safe_handoff() or (episode_boundary is not None and not episode_boundary.media_write_attempted):
            detail = write_boundary.authorization_error if write_boundary is not None else ""
            raise DirectoryScrapeConflictError(detail or "执行前检查未通过，未移动媒体，保留人工确认")
        if provider == "tmdb" and actor == "human":
            learning_warnings = _record_confirmation_learning(
                scraper, payload, candidate, match
            )
            if learning_warnings:
                stats.setdefault("warnings", []).extend(learning_warnings)
        if download_settlement:
            stats.update(download_settlement)
        if download_owners or not execution_rules.clean_empty:
            stats["download_staging_policy"] = (
                "cleanup_empty" if execution_rules.clean_empty or stats.get("duplicate_recycled") else "retained"
            )
        # 归档已完成。主动执行器无法复核后续写入权限时保留源目录，仍结算本次回执。
        stop_cleanup = getattr(write_boundary, "should_stop_new_writes", None) if proactive else None
        if not download_owners and (not proactive or callable(stop_cleanup)):
            _cleanup_confirmed_source(payload, organizer, execution_rules, stats, cancel_check=stop_cleanup)
        archive_settling = True
        organize_confirmations_repo.stage_cloud_archive_settlement(token, stats)
        _complete_cloud_archive_receipt(token, payload, candidate, stats, chat_id=chat_id, actor=actor)
        download_request_ids = _finalize_confirmed_downloads(
            payload, client, stats, execution_rules, confirmation_token=token,
        )
        if download_request_ids:
            organize_confirmations_repo.update_organize_confirmation(
                token, result_json=json.dumps(
                    {**stats, organize_confirmations_repo.ARCHIVE_SETTLEMENT_KEY: True}, ensure_ascii=False, default=str,
                ),
            )
        _handoff_cloud_archive(token, payload, stats, current_rules, chat_id=chat_id, actor=actor,
                               download_request_ids=download_request_ids)
        return {"candidate": candidate, "stats": stats}
    except _ChapterSeasonCorrectionRequired as exc:
        event = NotificationEvent(
            "⚠️ 已选作品，待确认季号",
            fields=(
                ("目标媒体", f"{_candidate_display_name(candidate)} · {_candidate_identity_label(candidate)}"),
                ("所在目录", _confirmation_source_display(payload)),
                ("处理状态", "文件保持原位"),
            ),
            footer=_WEB_SEASON_CORRECTION_GUIDE,
            layout="relaxed",
        )
        organize_confirmations_repo.fail_organize_confirmation_with_delivery(
            token,
            error=str(exc),
            event_json=serialize_notification_event(event),
            chat_id=chat_id,
            message_id=_confirmation_message_id(payload),
            season_correction_expires_at=_timestamp(
                datetime.now().astimezone() + timedelta(hours=_CONFIRMATION_TTL_HOURS)
            ),
            enqueue_delivery=delivery_enabled,
        )
        if delivery_enabled:
            _dispatch_due_confirmation_delivery(token)
        raise
    except Exception as exc:
        if archive_settling:
            raise OrganizeWriteOutcomeUnknown("原确认的归档执行已结束，回执待核验与补齐，请勿重新整理") from exc
        current = organize_confirmations_repo.get_organize_confirmation(token)
        if current is not None and str(current["status"] or "") in (
            _TERMINAL_CONFIRMATION_STATUSES
        ):
            logger.warning(
                "人工确认整理在终态后抛出异常 token=%s status=%s type=%s",
                token[:6],
                str(current["status"] or ""),
                type(exc).__name__,
            )
            raise
        message = str(exc or "Telegram 确认整理失败").strip() or "Telegram 确认整理失败"
        # 清洗的单文件写前守卫一旦放行，即使批次回调缺失也不能再签发重试票。
        clean_write_attempted = clean_boundary is not None and clean_boundary.media_write_attempted
        write_started = write_started or clean_write_attempted
        retryable = (
            not write_started
            and not isinstance(exc, (DirectoryScrapeConflictError, ValueError))
        )
        if write_started:
            db.mark_organize_logs_confirmation_actor(operation_token, actor)
        logger.warning(
            "Telegram 确认整理失败 token=%s type=%s retryable=%s",
            token[:6],
            type(exc).__name__,
            retryable,
        )
        terminal_failure_event = NotificationEvent(
            "❌ Agent 确认整理失败"
            if actor == "agent"
            else "❌ Telegram 确认整理失败",
            fields=(
                ("所在目录", payload.get("directory") or "/"),
                ("候选媒体", _candidate_display_name(candidate, "")),
                NOTIFICATION_SECTION_BREAK,
                ("错误原因", message),
            ),
            footer=("写入结果待核验，请先核对来源和归档目录，勿重复执行。"
                    if clean_write_attempted else "请重新执行整理生成新候选。"),
            layout="relaxed",
        )
        clean_handoff = clean_boundary is not None and not clean_write_attempted
        batch_handoff = batch_automatic and not (write_boundary is not None and write_boundary.media_write_attempted)
        automatic_handoff = needs_safe_handoff()
        manual_retry = automatic_handoff and _clean_confirmation_retry_is_current(payload, client)
        retry_saved = False
        message_id = _confirmation_message_id(payload)
        # Web 也从 SQLite 读取新票；是否投递通知由 enqueue_delivery 控制。
        if manual_retry or (not automatic_handoff and retryable):
            try:
                detail_failure = isinstance(exc, MetaTubeDetailError) and not automatic_handoff
                retry, actions = _prepare_confirmation_retry(
                    payload, token=token, selected_index=selected_index, manual_handoff=manual_retry,
                    detail_failure=detail_failure,
                )
                title = ("⚠️ Agent 批量复核转人工" if batch_handoff else "⚠️ Agent 清洗复核转人工"
                         if clean_handoff else "⚠️ Agent 复核转人工" if automatic_handoff else terminal_failure_event.title)
                event = replace(terminal_failure_event, title=title, actions=actions,
                                action_columns=2 if detail_failure and len(payload["candidates"]) == 2 else 1,
                                footer=("文件未移动。请选择下方来源重新确认。"
                                        if detail_failure else "旧确认已失效；请点击下方新按钮重新确认。"))
                organize_confirmations_repo.fail_organize_confirmation_with_delivery(
                    token, error=message, event_json=serialize_notification_event(event), chat_id=chat_id,
                    message_id=message_id, enqueue_delivery=delivery_enabled, retry=retry,
                )
                retry_saved = True
            except Exception as retry_exc:  # noqa: BLE001 - 新票据失败必须 fail closed。
                logger.warning(
                    "Telegram 确认整理新重试票据创建失败 token=%s type=%s",
                    token[:6],
                    type(retry_exc).__name__,
                )

        if not retry_saved:
            organize_confirmations_repo.fail_organize_confirmation_with_delivery(
                token, error=message, event_json=serialize_notification_event(terminal_failure_event), chat_id=chat_id,
                message_id=message_id, enqueue_delivery=delivery_enabled,
            )
        if delivery_enabled:
            _dispatch_due_confirmation_delivery(token)
        raise
    finally:
        close = getattr(organizer, "close", None)
        if callable(close):
            close()
        close = getattr(scraper, "close", None)
        if callable(close):
            close()
        close_guangya_client(client)


def confirmation_event(
    title: str,
    fields: dict,
    group: dict,
    rules: OrganizeRules,
    *,
    source_name: str,
    chat_id: str,
) -> NotificationEvent:
    actions = create_confirmation_actions(
        group, rules, source_name=source_name, chat_id=chat_id
    )
    event = NotificationEvent(title, fields=tuple(fields.items()), actions=actions, layout="relaxed")
    token = confirmation_token_from_event(event)
    row = organize_confirmations_repo.get_organize_confirmation(token) if token else None
    return _render_confirmation_card(event, decode_row(row) if row is not None else group)


def _render_confirmation_card(event: NotificationEvent, payload: dict, *, summary: str = "") -> NotificationEvent:
    lines = _candidate_summary_lines(payload) if event.actions else ()
    reason = str(payload.get("reason") or "匹配结果需要人工确认").strip()
    validity = "候选" if lines else "待确认"
    expiry_hint = (
        f"{validity}有效期为 {_CONFIRMATION_TTL_HOURS} 小时，到期未处理将自动结束，"
        "源文件保持原位。"
    )
    instructions = "请选择候选继续整理，或跳过此组。"
    if not lines:
        agent_hint = ("\n也可在同一页面点击「Agent 只读复核」查找候选，仍需人工确认。"
                      if event.actions and feature_gate.recognition_review_enabled()
                      and organize_confirmations_repo.can_discover_candidates(payload) else "")
        instructions = f"暂无候选。{WEB_CORRECTION_GUIDE}{agent_hint}\n\n跳过此组会结束本次待确认，源文件保持原位。"
    if summary:
        lines = (*lines, f"Agent 复核：{summary}")
    return replace(event, lines=lines, footer=f"{reason}\n\n{instructions}\n\n{expiry_hint}")
