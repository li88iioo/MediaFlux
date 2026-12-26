"""网盘整理协调器。

数据模型位于 organize_models，配置/确认规则位于 organize_rules，纯标题
证据提取位于 organize_identity，结果及诊断格式位于 organize_results。
本模块继续持有客户端、共享运行态与规划/执行协调，所有入口复用同一实现。

流程：扫描源目录 → 刮削识别 → 分类归档 → 命名标准化 → 冲突覆盖 → 移动 → 日志。
默认 dry_run=True 只输出整理计划不实际移动（安全验证）。

分类策略（按需求文档）：
- 主类：电影 / 剧集 / 动漫 / 纪录片 / 综艺（可选儿童节目/演唱会）
- 地区二次分类：国产 / 欧美 / 日韩 / 其他
- 年份三次分类
覆盖策略：Remux/蓝光优先、大分辨率优先、杜比优先、冲突三档（1不覆盖/2大优先/3小优先）
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import (
    CancelledError,
    Executor,
    Future,
    ThreadPoolExecutor,
    wait,
)
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from difflib import SequenceMatcher
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, overload

from app import database as db
from app.repositories import media_probe as media_probe_repo
from app.repositories.organize_history import has_settled_release_video
from app.clients.guangya import (
    DirectorySnapshotChangedError, EmptyDirectoryTimestampChanged, GuangYaClient,
    GuangYaFile, GuangYaLoginRequired, close_guangya_client, file_info_or_none, guangya_login_required,
)
from app.config import get, get_int
from app.database import add_organize_log, add_organize_log_items
from app.repositories.media_probe import get_media_probe_cache
from app.logger import get_logger, log_throttled, redact_sensitive_text
from app.repositories.organize_probe import normalize_notification_context
from app.repositories.organize_operation_jobs import OrganizeOperationCancelled
from app.modules.directory_scrape_errors import (
    DirectoryScrapeConflictError,
    DirectoryScrapeStateError,
    safe_organize_failure,
)
from app.modules.episode_mapping import (
    DirectoryEpisodeEvidence,
    EpisodeMappingPlan,
    build_directory_episode_evidence,
    infer_episode_mapping,
    infer_merged_season_cour_mapping,
    infer_overflow_tmdb_special_mapping,
    match_fractional_tmdb_special,
    season_episode_counts,
)
from app.modules.media_identity import tmdb_alias_values
from app.modules.media_variant import (
    MediaVariant,
    classify_variant,
    variants_can_coexist,
)
from app.modules.naming import (
    NSFW_DIR_DEFAULT,
    append_variant_tags,
    build_context,
    fit_media_filename,
    render_media_template,
    render_template,
    template_has_media_identity,
)
from app.modules.organize_delete_audit import (
    DeleteCandidate,
    execute_recycle_bin_delete,
)
from app.modules.organize_execution import (
    assert_staging_write_allowed,
    confirmed_download_staging,
    execute_organize_plans,
)
from app.modules.organize_groups import (
    GROUP_ROOT_PATH,
    GROUP_STAGE_CLEANUP,
    GROUP_STAGE_DONE,
    GROUP_STAGE_EXECUTE,
    GROUP_STAGE_PENDING,
    GROUP_STAGE_PLAN,
    GROUP_STAGE_SCAN,
    GROUP_STATUS_RUNNING,
    GROUP_STATUS_STOPPED,
    GroupProgress,
    OrganizeGroupResult,
    OrganizeGroupTask,
    build_group_result,
    enumerate_group_tasks,
    group_key,
    is_terminal_group_status,
    merge_group_stats,
)
from app.modules.organize_identity import (  # noqa: F401
    _DIRECTORY_TITLE_SEGMENT_RE,
    _GENERIC_FILENAME_IDENTITY_HINTS,
    _MEDIA_IDENTITY_SEPARATORS_RE,
    _MEDIA_IDENTITY_TOKEN_RE,
    _SPECIAL_FILENAME_IDENTITY_MARKER_RE,
    _confirmation_tmdb_scope,
    _directory_episode_identity_hint,
    _normalize_media_identity,
    _recognition_identity_year,
    _special_filename_identity_hint,
    _usable_filename_identity_hint,
    mixed_confirmation_season_years,
)

# 各阶段只保留一份实现；此处直接导出，维持现行 Python 调用入口。
from app.modules.organize_models import (  # noqa: F401
    FrozenProbePayloads,
    OrganizeContext,
    OrganizePlan,
    OrganizePlanningResult,
    OrganizeScanUnsafeError,
    _OrganizeAuditWriteError,
    _PreparedOrganizeGroup,
)
from app.modules.organize_postprocess import (
    MEDIA_ARTWORK_SUFFIXES,
    media_role,
    normalize_media_number,
    normalized_stem,
)
from app.modules.organize_results import (  # noqa: F401
    _format_phase_timing,
    _format_scan_summary,
    organize_handoff_downstream,
)
from app.modules.organize_rules import (  # noqa: F401
    _ORGANIZE_RULE_SERVER_ONLY_FIELDS,
    DEFAULT_ORGANIZE_METADATA_EXTS,
    DEFAULT_ORGANIZE_VIDEO_EXTS,
    OrganizeRules,
    automatic_match_requires_confirmation,
    enforce_fixed_organize_rules,
    organize_rules_snapshot,
    organize_rules_snapshot_changes,
    restore_organize_rules_snapshot,
)
from app.modules.organize_runtime import OrganizeTaskRuntime
from app.modules.organize_scan import (
    DEFAULT_TRAVERSAL_MAX_DEPTH,
    DEFAULT_TRAVERSAL_MAX_DIRS,
    DEFAULT_TRAVERSAL_MAX_ENTRIES,
    OrganizerScanner,
    OrganizeScanResult,
    ScannedVideo,
    ScanRestriction,
    source_files_by_parent,
    TraversalBudget,
    TraversalLimitExceeded,
    is_release_promo_file,
    release_promo_snapshot,
    validate_source_snapshot,
)
from app.modules.recognition.resolver import (
    _has_explicit_tmdb_marker,
    _resolve_explicit_tmdb_marker,
    _source_year_matches_tmdb,
)
from app.modules.recognition_policy import (
    automatic_match_confirmation_message,
    automatic_match_policy,
    normalize_automatic_match_preset,
)
from app.modules.scraper import (
    archived_release_positions,
    Candidate,
    MatchResult,
    RecognitionContext,
    ReleaseParseResult,
    TMDBScraper,
    _STRUCTURED_EPISODE_POSITION,
    _explicit_animation_source_marker,
    _low_information_query,
    extract_recognition_context,
    implicit_season_conflicts_with_candidate_title,
    parse_release_position,
    resolve_chapter_position,
    target_season_year_evidence_matches_detail,
    verified_automatic_identity_proof,
)
from app.modules.special_media import (
    fixed_special_media_position,
    fractional_episode_position,
    has_fractional_episode_position,
    is_special_directory_name,
    is_special_media_name,
    is_special_path,
    special_media_position,
    title_hint_from_path,
)
from app.modules.subtitle_identity import plan_subtitle_companions

if TYPE_CHECKING:
    from app.modules.directory_scrape import (
        FixedMatchScraper,
        PreviewSnapshotGuangYaClient,
    )
    from app.modules.nsfw import NsfwRecognizer


logger = get_logger(__name__)

# TMDB genre id
GENRE_ANIME = 16
GENRE_DOC = 99
GENRE_VARIETY_REALITY = 10764
GENRE_VARIETY_TALK = 10763
GENRE_KIDS = 10762
GENRE_FAMILY = 10751
GENRE_MUSIC = 10402

CONCERT_RE = re.compile(r"(?i)(演唱会|音乐会|巡回演出|concert|live\s+(?:at|in|from)|world\s+tour)")
KIDS_RE = re.compile(r"(?i)(儿童|少儿|幼儿|kids?|children)")

VIDEO_EXTS = set(DEFAULT_ORGANIZE_VIDEO_EXTS)
METADATA_EXTS = set(DEFAULT_ORGANIZE_METADATA_EXTS)

REGION_MAP = {
    "CN": "国产", "HK": "国产", "TW": "国产", "MO": "国产",
    "US": "欧美", "GB": "欧美", "IE": "欧美", "FR": "欧美", "DE": "欧美",
    "CA": "欧美", "AU": "欧美", "NZ": "欧美", "IT": "欧美", "ES": "欧美",
    "PT": "欧美", "NL": "欧美", "BE": "欧美", "AT": "欧美", "CH": "欧美",
    "SE": "欧美", "NO": "欧美", "DK": "欧美", "FI": "欧美", "IS": "欧美",
    "JP": "日韩", "KR": "日韩",
}

_DIRECTORY_PACKAGE_IDENTITY_PROOF_KEY = "verified_directory_package_identity_proof"
_DIRECTORY_PACKAGE_IDENTITY_ACCEPTED_KEY = (
    "verified_directory_package_identity_proof_accepted"
)
_DIRECTORY_IDENTITY_ATTESTATION_ACCEPTED_KEY = (
    "verified_directory_identity_attestation_accepted"
)
_DIRECTORY_IDENTITY_ATTESTATION_VERSION = 1
_DIRECTORY_PACKAGE_IDENTITY_PROOF_VERSION = 2
_DIRECTORY_PACKAGE_IDENTITY_MIN_CONFIDENCE = 0.82
_DIRECTORY_PACKAGE_IDENTITY_MIN_EPISODES = 12
_DIRECTORY_PACKAGE_IDENTITY_MIN_BREAKDOWN_SCORE = 0.80
_DIRECTORY_PACKAGE_IDENTITY_MIN_FILE_ANCHOR_SCORE = 0.82
_DIRECTORY_PACKAGE_IDENTITY_MIN_FOLDER_ANCHOR_SCORE = 0.64
_ARCHIVE_MARKER_BOUNDARIES = str.maketrans({"{": " {", "}": "} ", "(": " (", ")": ") "})


# 媒体组流水线的来源级探测墙钟上限：每组各有独立预算，防止病态来源
# 按组数把在线探测放大成小时级任务；到达上限后剩余组只读探测缓存。
_GROUP_PIPELINE_PROBE_CAP_SECONDS = 300.0
_DEFAULT_ORGANIZE_WORKERS = 3
_MAX_ORGANIZE_WORKERS = 3


def resolve_organize_workers() -> int:
    """返回整理只读规划的全局 worker 预算。

    生产默认开启三个 Worker；测试默认保持串行，只有显式配置时才进入
    并行路径，避免历史测试桩因线程调度产生无意义的不确定性。
    """
    configured = (get("GY_ORGANIZE_WORKERS", "") or "").strip()
    if configured:
        try:
            value = int(configured)
        except (TypeError, ValueError):
            value = _DEFAULT_ORGANIZE_WORKERS
    else:
        value = (
            1
            if os.environ.get("MEDIAFLUX_TEST_MODE", "").strip() == "1"
            else _DEFAULT_ORGANIZE_WORKERS
        )
    return max(1, min(value, _MAX_ORGANIZE_WORKERS))


@contextmanager
def _optional_execution_lock(lock: object | None):
    """兼容 threading.Lock/RLock 的可选单写上下文。"""
    if lock is None:
        yield
        return
    acquire = getattr(lock, "acquire", None)
    release = getattr(lock, "release", None)
    if not callable(acquire) or not callable(release):
        raise TypeError("execution_lock 必须实现 acquire/release")
    acquire()
    try:
        yield
    finally:
        release()


class _ConflictIdentityIndex:
    """一次只读库存生命周期内的身份事实；批内新增项直接使用已验证 plan。"""

    def __init__(self, files: list[GuangYaFile], parser: Callable, video_exts: set[str]):
        self.files = files
        self.parser = parser
        self.video_exts = video_exts
        self.parsed_names: dict[str, dict] = {}
        self.fields: dict[str, dict] = {}
        self.episodes: dict[tuple[object, object], dict[str, GuangYaFile]] = {}
        for file in files:
            self.add(file)

    def add(self, file: GuangYaFile, plan: OrganizePlan | None = None) -> None:
        if file.is_dir or file.name.rsplit(".", 1)[-1].lower() not in self.video_exts:
            return
        if plan is not None and plan.match is not None:
            fields = {
                "season": plan.season, "episode": plan.episode,
                "title": plan.match.title, "year": plan.match.year,
                "tmdb_id": plan.match.tmdb_id, "type": plan.match.media_type,
            }
        else:
            fields = self.parsed_names.get(file.name)
            if fields is None:
                fields = dict(self.parser(file.name))
                self.parsed_names[file.name] = fields
        self.fields[file.file_id] = fields
        position = (fields.get("season"), fields.get("episode"))
        if None not in position:
            self.episodes.setdefault(position, {})[file.file_id] = file

    def remove(self, file_id: str) -> None:
        fields = self.fields.pop(file_id, {})
        bucket = self.episodes.get((fields.get("season"), fields.get("episode")))
        if bucket is not None:
            bucket.pop(file_id, None)

    def candidates(self, plan: OrganizePlan):
        if plan.match and plan.match.media_type == "tv":
            return self.episodes.get((plan.season, plan.episode), {}).values()
        # 电影/NSFW 仍保留原有标题/年份、辅助视频、CD 及版本安全判定。
        return self.files


@dataclass(frozen=True, slots=True)
class _PlanIdentityEvidence:
    """身份阶段产物；后续阶段只能验证，不能改变所选作品。"""

    explicit_tmdb_id: str
    threshold: float
    automatic_proof: dict[str, Any] | None
    package_proof: dict[str, Any] | None
    attestation: dict[str, Any] | None
    position_recovery: str


@dataclass(frozen=True, slots=True)
class _PlanPosition:
    """最终位置阶段产物：命名输入、权威详情和对应的校验结果。"""

    parsed: dict[str, Any]
    detail: dict[str, Any]
    validation: dict[str, Any] | None


@dataclass(slots=True)
class _DirectoryCandidate:
    """批尾复查沿用原父目录、已知离开成员和待清空的子目录。"""

    parent_id: str
    name: str
    removed: frozenset[str]
    protected: set[str]
    source_id: str
    release: bool
    trigger: str
    reason: str
    unread_targets: Mapping[str, str | None] | None = None
    awaiting_children: frozenset[str] = frozenset()
    frozen_promos: frozenset[tuple[str, str, str, int, str, int]] | None = None


def archived_file_targets(stats: Mapping[str, Any]) -> dict[str, str | None]:
    """批量整理和确认后的清理都只使用本次归档写入返回的目标位置。"""
    return {
        change["file_id"]: change["parent_id"]
        for change in stats.get("strm_changes") or ()
        if change.get("action") == "upsert" and change.get("file_id") and change.get("parent_id")
    }


class Organizer:
    def __init__(
        self, client: GuangYaClient | PreviewSnapshotGuangYaClient | None = None, scraper: TMDBScraper | FixedMatchScraper | None = None, *,
        local_only: bool = False,
        recognition_enabled: bool = True,
        traversal_limits: tuple[int, int, int] | None = None,
        before_plan_write: Callable[..., None] | None = None,
        before_execute: Callable[[], None] | None = None,
        verify_scanned_source: Callable[[OrganizeScanResult], None] | None = None,
        release_promos: tuple[GuangYaFile, ...] | None = None,
        settled_staging: tuple[int, str] | None = None,
    ):
        # 普通整理按实时目录判定，手动刮削最多回收预览时已核实的版本。
        self._preview_promos = (
            frozenset(map(release_promo_snapshot, release_promos)) if release_promos is not None else None
        )
        self._before_plan_write = before_plan_write
        self._before_execute = before_execute
        self._verify_scanned_source = verify_scanned_source
        self._settled_staging = settled_staging
        self._owns_client = client is None and not local_only
        self._client = client if client is not None else (None if local_only else GuangYaClient())
        self._owned_scraper = TMDBScraper() if scraper is None and recognition_enabled else None
        self._scraper = scraper if scraper is not None else self._owned_scraper
        self._closed = False
        self._closing = False
        self._owned_scraper_closed = self._owned_scraper is None
        self._owned_client_closed = not self._owns_client
        self._traversal_limits = traversal_limits or (
            max(8, min(get_int("GY_ORGANIZE_MAX_SCAN_DEPTH", DEFAULT_TRAVERSAL_MAX_DEPTH), 512)),
            max(100, min(get_int("GY_ORGANIZE_MAX_SCAN_DIRS", DEFAULT_TRAVERSAL_MAX_DIRS), 500_000)),
            max(1_000, min(get_int("GY_ORGANIZE_MAX_SCAN_ENTRIES", DEFAULT_TRAVERSAL_MAX_ENTRIES), 2_000_000)),
        )
        self._detail_cache: dict = {}
        self._forced_detail_refreshes: set[tuple[str, str]] = set()
        self._forced_detail_refresh_lock = threading.RLock()
        self._existing_variant_cache: dict[tuple[str, str, int, str], MediaVariant] = {}
        self._media_probe_payload_cache: dict[tuple[str, str, int], str] = {}
        self._media_probe_cache_checked: set[tuple[str, str, int]] = set()
        self._probe_budget = None
        self._nsfw_recognizers: dict[tuple[str, str, str, int], NsfwRecognizer | None] = {}
        self._close_call_lock = threading.Lock()
        self._nsfw_lock = threading.RLock()
        self._nsfw_active_leases: dict[int, int] = {}
        self._retired_nsfw_recognizers: dict[int, object] = {}

    @property
    def client(self) -> GuangYaClient | PreviewSnapshotGuangYaClient:
        if self._client is None:
            raise RuntimeError("本地整理规划没有云盘客户端")
        return self._client

    @client.setter
    def client(self, value: GuangYaClient | PreviewSnapshotGuangYaClient) -> None:
        self._client = value

    @property
    def scraper(self) -> TMDBScraper | FixedMatchScraper:
        if self._scraper is None:
            raise RuntimeError("该整理操作未启用媒体识别")
        return self._scraper

    @scraper.setter
    def scraper(self, value: TMDBScraper | FixedMatchScraper) -> None:
        self._scraper = value

    @staticmethod
    def _close_nsfw_recognizer(recognizer: object) -> bool:
        close = getattr(recognizer, "close", None)
        if not callable(close):
            return True
        try:
            closed = close()
        except Exception as exc:
            logger.warning(
                "关闭 MetaTube 识别器失败 type=%s", type(exc).__name__
            )
            return False
        if closed is False:
            logger.warning("关闭 MetaTube 识别器未完成，已保留供后续重试")
            return False
        return True

    def _retire_nsfw_recognizer_locked(self, recognizer: object | None) -> list[object]:
        if recognizer is None:
            return []
        identity = id(recognizer)
        if self._nsfw_active_leases.get(identity, 0) > 0:
            self._retired_nsfw_recognizers[identity] = recognizer
            return []
        self._retired_nsfw_recognizers.pop(identity, None)
        return [recognizer]

    def _requeue_failed_nsfw_closes(self, recognizers: list[object]) -> None:
        if not recognizers:
            return
        with self._nsfw_lock:
            for recognizer in recognizers:
                self._retired_nsfw_recognizers[id(recognizer)] = recognizer

    def close(self) -> bool:
        """释放 Organizer 内部创建的长连接，注入依赖仍由调用方管理。"""
        with self._close_call_lock:
            with self._nsfw_lock:
                if self._closed:
                    return True
                self._closing = True
                recognizers_to_close: list[object] = []
                for recognizer in self._nsfw_recognizers.values():
                    recognizers_to_close.extend(
                        self._retire_nsfw_recognizer_locked(recognizer)
                    )
                self._nsfw_recognizers.clear()
                for identity, recognizer in list(
                    self._retired_nsfw_recognizers.items()
                ):
                    if self._nsfw_active_leases.get(identity, 0) <= 0:
                        self._retired_nsfw_recognizers.pop(identity, None)
                        recognizers_to_close.append(recognizer)

            seen: set[int] = set()
            failed_recognizers = []
            for recognizer in recognizers_to_close:
                identity = id(recognizer)
                if identity in seen:
                    continue
                seen.add(identity)
                if not self._close_nsfw_recognizer(recognizer):
                    failed_recognizers.append(recognizer)
            self._requeue_failed_nsfw_closes(failed_recognizers)

            with self._nsfw_lock:
                recognizers_drained = (
                    not self._nsfw_active_leases
                    and not self._retired_nsfw_recognizers
                )
            if not recognizers_drained:
                return False

            if self._owned_scraper is not None and not self._owned_scraper_closed:
                try:
                    self._owned_scraper_closed = self._owned_scraper.close() is True
                except Exception as exc:
                    logger.warning(
                        "关闭 TMDB Scraper 失败 type=%s",
                        type(exc).__name__,
                    )
            if self._owns_client and not self._owned_client_closed:
                self._owned_client_closed = close_guangya_client(self.client)

            resources_closed = (
                self._owned_scraper_closed and self._owned_client_closed
            )
            if resources_closed:
                with self._nsfw_lock:
                    self._closed = True
                    self._closing = False
            return resources_closed

    @staticmethod
    def _parse_exts(raw: str, defaults: set[str]) -> set[str]:
        if not (raw or "").strip():
            return set(defaults)
        tokens = re.split(r"[,，\s]+", raw)
        parsed = {
            item.strip().lower().lstrip(".")
            for item in tokens
            if re.fullmatch(r"[A-Za-z0-9]{1,10}", item.strip().lstrip("."))
        }
        return parsed or set(defaults)

    @classmethod
    def video_exts(cls, rules: OrganizeRules) -> set[str]:
        return cls._parse_exts(rules.video_exts, VIDEO_EXTS)

    def metadata_exts(self, rules: OrganizeRules) -> set[str]:
        return self._parse_exts(rules.metadata_exts, METADATA_EXTS)

    # ===== 分类与媒体身份 =====
    @staticmethod
    def _match_provider(match: MatchResult | Candidate | None) -> str:
        if match is None:
            return ""
        provider = str(getattr(match, "provider", "") or "").strip().lower()
        if provider:
            return provider
        return "tmdb" if str(getattr(match, "tmdb_id", "") or "").strip() else ""

    @staticmethod
    def _declared_callable(target: object, name: str) -> Callable[..., Any] | None:
        """只接受对象真实声明的方法，避免 Mock 动态属性误判能力。"""
        from inspect import getattr_static

        try:
            getattr_static(target, name)
        except AttributeError:
            return None
        value = getattr(target, name, None)
        return value if callable(value) else None

    def _supports_tmdb_position_validation(
        self, match: MatchResult | None,
    ) -> bool:
        if self._match_provider(match) != "tmdb":
            return False
        if isinstance(self._scraper, TMDBScraper):
            return True

        # 包装器必须显式声明能力。仅凭同名方法不足以判定：
        # FixedMatchScraper 也服务于普通预览、NSFW 和测试桩，这些委托
        # 未必实现 TMDB 季集接口，错误启用会破坏既有手工整理链路。
        from inspect import getattr_static

        try:
            supported = getattr_static(
                self._scraper, "supports_tmdb_position_validation"
            )
        except AttributeError:
            return False
        return bool(
            supported is True
            and self._declared_callable(self._scraper, "validate_position")
            and self._declared_callable(self._scraper, "position_validation_error")
        )

    def _maps_tmdb_source_positions(self, match: MatchResult | None) -> bool:
        if not self._supports_tmdb_position_validation(match) or (match and match.has_position_override):
            return False
        if isinstance(self.scraper, TMDBScraper):
            return True
        from inspect import getattr_static

        try:
            enabled = getattr_static(self.scraper, "map_source_positions")
        except AttributeError:
            return False
        return enabled is True

    def _uses_fixed_match_identity(self) -> bool:
        """当前 scraper 是否由用户已选择的固定媒体身份驱动。"""
        from inspect import getattr_static

        try:
            fixed_match = getattr_static(self._scraper, "fixed_match")
        except AttributeError:
            return False
        return isinstance(fixed_match, MatchResult)

    @staticmethod
    def _trusted_position_only_tmdb_identity(
        match: MatchResult | None,
        *,
        automatic_threshold: float,
    ) -> str:
        """返回仅被 TMDB 季集位置约束拦截的高置信原生搜索身份。"""
        if (
            match is None
            or not bool(getattr(match, "need_confirm", False))
            or str(getattr(match, "status", "") or "").strip().lower()
            != "low_confidence"
            or str(getattr(match, "provider", "") or "").strip().lower()
            != "tmdb"
            or str(getattr(match, "media_type", "") or "").strip().lower()
            != "tv"
            or str(getattr(match, "matched_by", "") or "").strip().lower()
            != "search"
        ):
            return ""
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        if not tmdb_id or (external_id and external_id != tmdb_id):
            return ""
        try:
            confidence = float(getattr(match, "confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            return ""
        if not 0.0 <= confidence <= 1.0 or confidence < automatic_threshold:
            return ""
        decision = dict(getattr(match, "threshold_decision", None) or {})
        if not decision.get("passed") or str(decision.get("reason") or "") != "score_met":
            return ""
        constraints = {
            str(item or "").strip()
            for item in (getattr(match, "rejected_constraints", None) or [])
            if str(item or "").strip()
        }
        recoverable_constraints = {
            "tmdb_position_season_not_found",
            "tmdb_position_episode_out_of_range",
        }
        if len(constraints) != 1 or not constraints.issubset(recoverable_constraints):
            return ""
        return tmdb_id

    @classmethod
    def _trusted_tmdb_mapping_identity(
        cls,
        match: MatchResult | None,
        *,
        automatic_threshold: float,
    ) -> str:
        """返回可进入保守季集映射、但不能直接跨文件缓存的作品身份。"""
        position_only = cls._trusted_position_only_tmdb_identity(
            match, automatic_threshold=automatic_threshold
        )
        if position_only:
            return position_only
        if (
            match is None
            or bool(getattr(match, "need_confirm", False))
            or str(getattr(match, "status", "") or "").strip().lower()
            != "matched"
            or str(getattr(match, "provider", "") or "").strip().lower()
            != "tmdb"
            or str(getattr(match, "media_type", "") or "").strip().lower()
            != "tv"
            or str(getattr(match, "matched_by", "") or "").strip().lower()
            != "search"
            or list(getattr(match, "rejected_constraints", None) or [])
        ):
            return ""
        try:
            confidence = float(getattr(match, "confidence", 0.0) or 0.0)
        except (TypeError, ValueError):
            return ""
        if not 0.0 <= confidence <= 1.0 or confidence < automatic_threshold:
            return ""
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        return tmdb_id if tmdb_id and (not external_id or external_id == tmdb_id) else ""

    def _recoverable_directory_identity_probe_position_failure(
        self,
        match: MatchResult | None,
        directory_evidence: DirectoryEpisodeEvidence | None,
        source_position: tuple[int | None, int | None] | None,
        *,
        recognition_identity_only: bool,
        automatic_threshold: float,
    ) -> bool:
        """允许高置信目录身份探针把可映射的位置错误延后复核。

        合成探针只负责作品身份；发布方连续编号可能让初始候选报告
        ``season_not_found`` 或 ``episode_out_of_range``。这里只延后这两种
        单一位置约束，且要求完整连续目录证据、普通 TMDB 搜索和唯一 ID。
        最终仍必须得到高置信映射并通过 TMDB 集级校验，才恢复 matched；
        若刷新后的权威详情证明原位置有效，identity 映射同样可安全恢复。
        """
        if (
            not recognition_identity_only
            or directory_evidence is None
            or not directory_evidence.contiguous
            or directory_evidence.episode_count < 3
            or not self._trusted_position_only_tmdb_identity(
                match, automatic_threshold=automatic_threshold
            )
        ):
            return False
        if source_position is None or len(source_position) != 2 or source_position[1] is None:
            return False
        try:
            source_season = (
                directory_evidence.source_season
                if source_position[0] is None else source_position[0]
            )
            source_episode = source_position[1]
        except (TypeError, ValueError):
            return False
        return (
            source_season == directory_evidence.source_season
            and directory_evidence.range_start
            <= source_episode
            <= directory_evidence.range_end
        )

    @classmethod
    def _match_external_id(cls, match: MatchResult | Candidate | None) -> str:
        if match is None:
            return ""
        external = str(getattr(match, "external_id", "") or "").strip()
        if external:
            return external
        return str(getattr(match, "tmdb_id", "") or "").strip()

    @classmethod
    def _match_identity_key(cls, match: MatchResult | None) -> str:
        provider = cls._match_provider(match)
        external = cls._match_external_id(match)
        return f"{provider}:{external}" if provider and external else ""

    @classmethod
    def _match_identity_tag(cls, match: MatchResult | None) -> str:
        provider = cls._match_provider(match)
        external = cls._match_external_id(match)
        if not provider or not external:
            return ""
        if provider == "tmdb":
            return f"{{tmdb-{external}}}"
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", external).strip("-._")
        provider_safe = re.sub(r"[^a-z0-9_-]+", "-", provider).strip("-_")
        return f"{{{provider_safe}-{safe}}}" if safe and provider_safe else ""

    def _detail(
        self, tmdb_id: str, media_type: str, *, force_refresh: bool = False
    ) -> dict:
        if self._scraper is None:
            return {}
        key = (tmdb_id, media_type)
        if force_refresh:
            self._detail_cache.pop(key, None)
        if key not in self._detail_cache:
            self._detail_cache[key] = self._scraper.get_detail(
                tmdb_id, media_type, force_refresh=force_refresh
            )
        return self._detail_cache[key]

    def _detail_for_match(
        self, match: MatchResult, *, force_refresh: bool = False
    ) -> dict:
        metadata = getattr(match, "metadata", None)
        if self._match_provider(match) != "tmdb" and isinstance(metadata, dict):
            return dict(metadata)
        return (
            self._detail(match.tmdb_id, match.media_type, force_refresh=force_refresh)
            if match.tmdb_id else {}
        )

    def _tv_season_detail_for_match(
        self, match: MatchResult, season_number: int,
    ) -> dict:
        """读取已确认 TMDB 身份的季详情；接口异常按证据不足失败关闭。"""
        if (
            not self._supports_tmdb_position_validation(match)
            or match.media_type != "tv"
            or not (match.tmdb_id or "").strip()
        ):
            return {}
        loader = self._declared_callable(self.scraper, "get_tv_season_detail")
        if loader is None:
            return {}
        try:
            loaded = loader(match.tmdb_id, season_number)
        except Exception:
            return {}
        if not isinstance(loaded, dict) or not loaded:
            return {}
        returned_season = loaded.get("season_number")
        if returned_season not in (None, ""):
            try:
                if int(returned_season) != season_number:
                    return {}
            except (TypeError, ValueError):
                return {}
        return dict(loaded)

    def _refresh_tmdb_detail_once(
        self, match: MatchResult
    ) -> tuple[dict, bool]:
        """同一任务内每个 TMDB 身份最多绕过缓存复核一次。"""
        if self._match_provider(match) != "tmdb":
            return self._detail_for_match(match), False
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        media_type = str(getattr(match, "media_type", "") or "").strip().lower()
        if not tmdb_id or media_type not in {"tv", "movie"}:
            return self._detail_for_match(match), False
        key = (tmdb_id, media_type)
        # 并行媒体组共享该锁与刷新集合。首次调用持锁完成受控刷新；后续
        # planner 等待刷新落入共享 TMDB 缓存后，再丢弃自身旧快照读取新值。
        with self._forced_detail_refresh_lock:
            if key in self._forced_detail_refreshes:
                self._detail_cache.pop(key, None)
                return self._detail_for_match(match), False
            self._forced_detail_refreshes.add(key)
            return self._detail_for_match(match, force_refresh=True), True

    def _infer_tmdb_episode_mapping(
        self,
        *,
        match: MatchResult,
        detail: dict,
        source_season: int,
        source_episode: int,
        raw_source_season: int | None,
        source_context: RecognitionContext,
        parent_path: str,
        directory_episode_evidence: DirectoryEpisodeEvidence | None,
        directory_sequence_evidence: DirectoryEpisodeEvidence | None,
        directory_member_count: int,
        automatic: bool,
        explicit_tmdb_id: str,
        source_year: str = "",
        automatic_threshold: float = 0.9,
    ) -> EpisodeMappingPlan:
        """以当前 TMDB 详情统一解析发布方季集位置。

        自动整理和 Telegram 人工确认统一经过本入口；Web/本地预览复用
        ``episode_mapping`` 的同一组纯函数。调用方仍需对返回目标执行最终
        TMDB 季集校验；本方法只选择能够
        由目录连续性、显式 TMDB 身份或逐集播出间隔证明的映射。
        """
        mapping = infer_episode_mapping(
            source_season=source_season,
            source_episode=source_episode,
            parent_path=parent_path,
            detail=detail,
            mode="auto",
            directory_evidence=directory_episode_evidence,
        )
        current_count = season_episode_counts(detail).get(source_season)
        if (
            (automatic or self._uses_fixed_match_identity())
            and current_count is not None
            and source_episode > current_count
            and directory_sequence_evidence is not None
        ):
            overflow_mapping = infer_overflow_tmdb_special_mapping(
                source_season=source_season,
                source_episode=source_episode,
                detail=detail,
                source_season_detail=self._tv_season_detail_for_match(
                    match, source_season
                ),
                special_season_detail=self._tv_season_detail_for_match(match, 0),
                directory_evidence=directory_sequence_evidence,
                directory_member_count=directory_member_count,
            )
            if overflow_mapping is not None:
                return overflow_mapping
        if mapping.reason == "verified_special_mapping_required":
            # 固定 TMDB 身份不等于尾项顺序已证实；不能用绝对编号降级绕过保护。
            return mapping
        if (
            automatic and not mapping.changed and not match.has_position_override
            and isinstance(self.scraper, TMDBScraper)
            and (source_context.season, source_context.episode) == (source_season, source_episode)
        ):
            confirmed = self.scraper.confirmed_numbering_mapping(source_context, match.tmdb_id, detail)
            if confirmed is not None:
                return confirmed
        if (
            automatic
            and explicit_tmdb_id
            and not mapping.changed
            and raw_source_season in (None, 1)
            and source_season == 1
        ):
            # 显式 TMDB 标记已同时绑定媒体身份、详情响应 ID 与 TV 类型。
            # 当 S01/裸绝对集号在第一季越界时，可尝试唯一绝对映射；
            # ID 错误、季不存在或总集数不足仍由最终位置校验失败关闭。
            absolute_mapping = infer_episode_mapping(
                source_season=1,
                source_episode=source_episode,
                parent_path=parent_path,
                detail=detail,
                mode="absolute",
            )
            absolute_validation = self.scraper.validate_position(
                detail,
                match.media_type,
                absolute_mapping.target_season,
                absolute_mapping.target_episode,
            )
            if (
                absolute_mapping.changed
                and absolute_mapping.confidence >= 0.9
                and absolute_validation.get("required")
                and absolute_validation.get("passed")
                and str(absolute_validation.get("reason") or "")
                == "episode_verified"
            ):
                mapping = EpisodeMappingPlan(
                    raw_source_season,
                    source_episode,
                    absolute_mapping.target_season,
                    absolute_mapping.target_episode,
                    mode=absolute_mapping.mode,
                    reason=absolute_mapping.reason,
                    confidence=absolute_mapping.confidence,
                    range_start=absolute_mapping.range_start,
                    range_end=absolute_mapping.range_end,
                )

        merged_counts = season_episode_counts(detail)
        merged_target_count = (
            next(iter(merged_counts.values())) if len(merged_counts) == 1 else None
        )
        merged_cour_directory_evidence = (
            directory_episode_evidence is not None
            and directory_episode_evidence.contiguous
            and directory_episode_evidence.source_season == source_season
            and directory_episode_evidence.episode_count >= 3
            and directory_episode_evidence.range_start <= source_episode
            <= directory_episode_evidence.range_end
            and (
                directory_episode_evidence.range_start == 1
                or directory_episode_evidence.range_end == merged_target_count
            )
        )
        merged_source_year = (source_year or "").strip()
        merged_year_evidence = bool(
            re.fullmatch(r"(?:19|20)\d{2}", merged_source_year)
        )
        merged_identity_evidence = bool(
            automatic
            and self._trusted_tmdb_mapping_identity(
                match, automatic_threshold=automatic_threshold
            )
        )
        if (
            (automatic or self._uses_fixed_match_identity())
            and (
                explicit_tmdb_id
                or merged_cour_directory_evidence
                or merged_year_evidence
                or merged_identity_evidence
            )
            and source_season >= 2
        ):
            # 发布组可能把分割放送写成 S02/S03...，而 TMDB 仍合并在
            # 单一 Season。目录从 E01 连续起步可证明发布方重置了集号；
            # 显式 TMDB 单文件则只在源集号仍位于目标分段起点之前时覆盖
            # 普通绝对映射。自动整理与人工确认共享该规则。
            counts = merged_counts
            season_detail_loader = self._declared_callable(
                self.scraper, "get_tv_season_detail"
            )
            if (
                len(counts) == 1
                and source_season not in counts
                and season_detail_loader is not None
            ):
                merged_season = next(iter(counts))
                season_detail = season_detail_loader(
                    (explicit_tmdb_id or match.tmdb_id), merged_season
                )
                cour_mapping = infer_merged_season_cour_mapping(
                    source_season=source_season,
                    source_episode=source_episode,
                    detail=detail,
                    season_detail=season_detail,
                    directory_evidence=directory_episode_evidence,
                    source_year=merged_source_year,
                    prior_positions=archived_release_positions(source_context, detail),
                )
                if cour_mapping.reason == "ambiguous_merged_numbering":
                    return cour_mapping
                cour_validation = self.scraper.validate_position(
                    detail,
                    match.media_type,
                    cour_mapping.target_season,
                    cour_mapping.target_episode,
                )
                position_semantics_proven = (
                    merged_cour_directory_evidence
                    or cour_mapping.reason in {
                        "publisher_absolute_season_mapped_to_merged_tmdb_season",
                        "publisher_reset_verified_by_archive",
                    }
                    or (
                        cour_mapping.range_start is not None
                        and source_episode < cour_mapping.range_start
                    )
                )
                if (
                    position_semantics_proven
                    and cour_mapping.changed
                    and cour_mapping.confidence >= 0.9
                    and cour_validation.get("required")
                    and cour_validation.get("passed")
                    and str(cour_validation.get("reason") or "")
                    == "episode_verified"
                ):
                    mapping = cour_mapping
        return mapping

    def _retry_inactive_retired_nsfw_locked(self) -> bool:
        """固定为 current + 至多一个 retired；active 旧代也会阻止扩代。"""
        blocked = False
        for identity, recognizer in list(self._retired_nsfw_recognizers.items()):
            if self._nsfw_active_leases.get(identity, 0) > 0:
                blocked = True
                continue
            if self._close_nsfw_recognizer(recognizer):
                self._retired_nsfw_recognizers.pop(identity, None)
            else:
                blocked = True
        return not blocked

    def _resolve_nsfw_recognizer_locked(
        self, rules: OrganizeRules,
    ) -> tuple[NsfwRecognizer | None, list[object]]:
        if self._closed or self._closing:
            return None, []
        if not rules.nsfw_enabled or not (rules.nsfw_metatube_endpoint or "").strip():
            return None, []
        key = (
            rules.nsfw_metatube_endpoint.strip(),
            (rules.nsfw_metatube_token or ""),
            (rules.nsfw_strip_domains or ""),
            rules.nsfw_timeout_seconds,
        )
        if key in self._nsfw_recognizers:
            return self._nsfw_recognizers[key], []
        if not self._retry_inactive_retired_nsfw_locked():
            return None, []

        previous_close_failed = False
        for previous in self._nsfw_recognizers.values():
            identity = id(previous)
            if self._nsfw_active_leases.get(identity, 0) > 0:
                self._retired_nsfw_recognizers[identity] = previous
            elif not self._close_nsfw_recognizer(previous):
                self._retired_nsfw_recognizers[identity] = previous
                previous_close_failed = True
        self._nsfw_recognizers.clear()
        if previous_close_failed:
            return None, []

        from app.modules.nsfw import NsfwRecognizer
        try:
            recognizer = NsfwRecognizer(
                key[0], key[1], strip_domains=key[2], timeout=key[3]
            )
        except ValueError as exc:
            log_throttled(
                logger, logging.WARNING, f"metatube-config:{exc}",
                "MetaTube 配置无效，已跳过成人内容识别: %s", exc,
            )
            recognizer = None

        self._nsfw_recognizers[key] = recognizer
        return recognizer, []

    @contextmanager
    def _nsfw_recognizer_lease(self, rules: OrganizeRules):
        with self._nsfw_lock:
            recognizer, recognizers_to_close = self._resolve_nsfw_recognizer_locked(
                rules
            )
            if recognizer is not None:
                identity = id(recognizer)
                self._nsfw_active_leases[identity] = (
                    self._nsfw_active_leases.get(identity, 0) + 1
                )

        failed = [
            item
            for item in recognizers_to_close
            if not self._close_nsfw_recognizer(item)
        ]
        self._requeue_failed_nsfw_closes(failed)
        try:
            yield recognizer
        finally:
            if recognizer is not None:
                identity = id(recognizer)
                with self._nsfw_lock:
                    remaining = self._nsfw_active_leases.get(identity, 0) - 1
                    if remaining > 0:
                        self._nsfw_active_leases[identity] = remaining
                    else:
                        self._nsfw_active_leases.pop(identity, None)
                        retired = self._retired_nsfw_recognizers.get(identity)
                        if retired is not None and self._close_nsfw_recognizer(retired):
                            self._retired_nsfw_recognizers.pop(identity, None)

    @staticmethod
    def _nsfw_unresolved_match() -> MatchResult:
        """成人专用来源无法精确命中时保持待确认，绝不回退普通影视链。"""
        return MatchResult(
            media_type="movie",
            need_confirm=True,
            error="成人专用来源未提取到有效番号，或 MetaTube 没有返回完全一致的结果",
            status="no_match",
            matched_by="metatube_only",
            threshold=1.0,
            provider="metatube",
        )

    def classify(self, match: MatchResult,
                 rules: OrganizeRules | None = None) -> tuple[str, str, str]:
        """返回 (主类, 地区, 年份)，可选细分类严格受规则开关控制。"""
        rules = rules or OrganizeRules()
        detail = self._detail_for_match(match)
        if self._match_provider(match) in {"metatube", "clean_title"}:
            from app.modules.nsfw import validate_category_name
            return validate_category_name(rules.nsfw_category_name), "其他", (
                match.year or str(detail.get("release_date") or "")[:4]
            )
        genres = {g.get("id") for g in detail.get("genres", []) if isinstance(g, dict)}
        origin = detail.get("origin_country") or []
        country = str(origin[0]).upper() if origin else ""

        title_blob = " ".join(filter(None, [
            match.title,
            str(detail.get("name") or detail.get("title") or ""),
            str(detail.get("original_name") or detail.get("original_title") or ""),
        ]))
        concert_match = GENRE_MUSIC in genres and bool(CONCERT_RE.search(title_blob))
        kids_match = GENRE_KIDS in genres or (
            GENRE_FAMILY in genres and bool(KIDS_RE.search(title_blob))
        )
        if rules.add_concert and concert_match:
            main = "演唱会"
        elif rules.add_kids and kids_match:
            main = "儿童节目"
        elif match.media_type == "movie":
            # 动画电影仍属于电影；“动漫”专用于具有季集结构的动画剧集。
            # 这样输出目录的分类语义与再次识别时的 movie/tv 语义保持一致。
            main = "电影"
            if GENRE_DOC in genres:
                main = "纪录片"
        else:
            main = "剧集"
            if GENRE_ANIME in genres:
                main = "动漫"
            elif GENRE_DOC in genres:
                main = "纪录片"
            elif GENRE_VARIETY_REALITY in genres or GENRE_VARIETY_TALK in genres:
                main = "综艺"

        region = REGION_MAP.get(country, "其他")
        year = match.year or (
            (detail.get("first_air_date", "") or detail.get("release_date", ""))[:4]
        )
        return main, region, year

    # ===== 命名 =====
    def build_new_name(self, match: MatchResult, file: GuangYaFile,
                       parsed: dict, rules: OrganizeRules | None = None,
                       media_info_override: str = "", *,
                       media_variant_override: object | None = None,
                       include_media_info: bool = True,
                       include_variant_tags: bool = True) -> str:
        rules = enforce_fixed_organize_rules(rules or OrganizeRules())
        year = match.year or ""
        tmdb = match.tmdb_id or ""
        identity_id = self._match_identity_key(match)
        identity_tag = self._match_identity_tag(match)
        ext = file.name.rsplit(".", 1)[-1] if "." in file.name else "mkv"
        is_tv = match.media_type == "tv" and parsed.get("season") is not None
        media_info = ""
        if include_media_info:
            media_info = media_info_override or (
                self._extract_media_info(file.name) if rules.media_info_enabled else ""
            )
        context = build_context(
            title=match.title,
            year=year,
            tmdb_id=tmdb,
            identity_id=identity_id,
            identity_tag=identity_tag,
            season=parsed.get("season"),
            episode=parsed.get("episode"),
            media_info=media_info,
            ext=ext,
            original_name=file.name,
        )
        title = context.title
        scope = {part.strip() for part in (rules.naming_scope or "guangya").split(",") if part.strip()}
        templates_enabled = "both" in scope or "guangya" in scope
        configured_template = rules.tv_template if is_tv else rules.movie_template

        def with_part_marker(rendered: str) -> str:
            if match.media_type != "movie":
                return rendered
            part = parsed.get("part")
            try:
                part_index = int(part) if part is not None else None
            except (TypeError, ValueError):
                part_index = None
            if part_index is None or not (1 <= part_index <= 99):
                return rendered
            from app.modules.naming import movie_part_position
            if movie_part_position(rendered, title=title)[0] == part_index:
                return rendered
            stem, separator, suffix = rendered.rpartition(".")
            # 年份为空的自定义模板可能在扩展名前留下连续点号；插入 CD 标记时
            # 顺手收敛尾部分隔符，避免生成 ``番号..CD1.mp4``。
            stem = stem.rstrip(" ._-")
            return (
                f"{stem}.CD{part_index}.{suffix}"
                if separator and stem and suffix
                else f"{rendered}.CD{part_index}"
            )

        def with_variant_tags(rendered: str) -> str:
            rendered = with_part_marker(rendered)
            if not include_variant_tags:
                return fit_media_filename(rendered)
            variant = classify_variant(
                file.name,
                media_variant_override if media_variant_override is not None else media_info_override,
            )
            return append_variant_tags(rendered, variant.filename_tags(rules))

        if not templates_enabled or not configured_template:
            if is_tv:
                season = f"S{int(parsed['season']):02d}"
                ep = f"E{int(parsed['episode']):02d}" if parsed.get("episode") else ""
                suffix = f"-{media_info}" if media_info else ""
                rendered = f"{title}.{year}.{season}{ep}{suffix}.{ext}"
            else:
                marker = identity_tag or "{unidentified}"
                rendered = f"{title} ({year}){marker}.{ext}" if year else f"{title}{marker}.{ext}"
            return with_variant_tags(rendered)
        template = configured_template
        try:
            return with_variant_tags(render_media_template(template, context))
        except ValueError as exc:
            log_throttled(
                logger, logging.WARNING, f"file-template:{exc}",
                "命名模板无效，回退旧规则: %s", exc,
            )
            if is_tv:
                season = f"S{int(parsed['season']):02d}"
                ep = f"E{int(parsed['episode']):02d}" if parsed.get("episode") else ""
                suffix = f"-{media_info}" if media_info else ""
                rendered = f"{title}.{year}.{season}{ep}{suffix}.{ext}"
            else:
                marker = identity_tag or "{unidentified}"
                rendered = f"{title} ({year}){marker}.{ext}" if year else f"{title}{marker}.{ext}"
            return with_variant_tags(rendered)

    @classmethod
    def _media_directory_template(cls, match: MatchResult, rules: OrganizeRules) -> str:
        if cls._match_provider(match) in {"metatube", "clean_title"}:
            return NSFW_DIR_DEFAULT
        return rules.show_dir_template if match.media_type == "tv" else rules.movie_dir_template

    def build_media_dir(self, match: MatchResult, rules: OrganizeRules | None = None) -> str:
        """电影和剧集共用的独立媒体目录入口。"""
        rules = enforce_fixed_organize_rules(rules or OrganizeRules())
        template = self._media_directory_template(match, rules)
        year = match.year or ""
        tmdb = match.tmdb_id or ""
        identity_id = self._match_identity_key(match)
        identity_tag = "" if template == NSFW_DIR_DEFAULT else self._match_identity_tag(match)
        context = build_context(
            title=match.title, year=year, tmdb_id=tmdb,
            identity_id=identity_id, identity_tag=identity_tag,
        )
        title = context.title
        scope = {part.strip() for part in (rules.naming_scope or "guangya").split(",") if part.strip()}
        fallback = f"{title} ({year}) {identity_tag}" if year else f"{title} {identity_tag}"
        if not ({"both", "guangya"} & scope) or not template:
            return fallback.strip()
        try:
            return render_template(template, context)
        except ValueError as exc:
            log_throttled(
                logger, logging.WARNING, f"media-dir-template:{exc}",
                "媒体目录模板无效，回退默认规则: %s", exc,
            )
            return fallback.strip()

    @staticmethod
    def build_season_dir(match: MatchResult, parsed: dict | None = None) -> str:
        """返回剧集季目录；电影或无法确定季号时不额外分层。"""
        if match.media_type != "tv":
            return ""
        position = parsed or {}
        season = position.get("season")
        if season in (None, "") and position.get("episode") not in (None, ""):
            season = 1
        if isinstance(season, bool) or season in (None, ""):
            return ""
        try:
            season_number = int(season)
        except (TypeError, ValueError):
            return ""
        if season_number < 0:
            return ""
        if season_number == 0:
            return "Specials"
        return f"Season {season_number}"

    def build_media_path_parts(
        self, match: MatchResult, parsed: dict | None = None,
        rules: OrganizeRules | None = None,
    ) -> list[str]:
        """统一生成媒体自身目录层级：电影目录，或剧集目录/Season N。"""
        parts = [self.build_media_dir(match, rules)]
        season_dir = self.build_season_dir(match, parsed)
        if season_dir:
            parts.append(season_dir)
        return parts

    @staticmethod
    def _extract_media_info(filename: str) -> str:
        # 与在线探测使用同一套结构化回退，确保 ffprobe 失败时仍保留
        # WEB-DL/BluRay、分辨率、编码、音轨等文件名强证据。
        from app.modules.media_probe import infer_media_profile

        return infer_media_profile(filename).render()

    # ===== 覆盖策略 =====
    def should_replace(self, existing: GuangYaFile, new_file: GuangYaFile,
                       new_name: str, rules: OrganizeRules, *,
                       existing_evidence: str = "",
                       incoming_evidence: str = "") -> bool:
        """同集/同片冲突时，是否用新文件替换已有。"""
        if rules.conflict_strategy == 1:
            return False  # 不覆盖
        ex_score = self._priority_score(existing_evidence or existing.name, rules)
        new_score = self._priority_score(
            incoming_evidence or f"{new_file.name} {new_name}", rules
        )
        if rules.conflict_strategy == 2:  # 大文件优先
            if new_score > ex_score:
                return True
            if new_score == ex_score:
                if new_file.size != existing.size:
                    return new_file.size > existing.size
                return new_file.file_id < existing.file_id
            return False
        if rules.conflict_strategy == 3:  # 小文件优先
            if new_score > ex_score:
                return True
            if new_score == ex_score:
                if new_file.size != existing.size:
                    return new_file.size < existing.size
                return new_file.file_id < existing.file_id
            return False
        return False

    def _priority_score(self, name: str, rules: OrganizeRules) -> int:
        raw = (name or "").lower()
        media_info = self._extract_media_info(name).lower()
        variant = classify_variant(name)
        score = 0
        if rules.remux_first and "remux" in raw:
            score += 100
        elif rules.remux_first and re.search(r"blu[ ._-]?ray", raw):
            score += 80
        if rules.resolution_first:
            if "2160p" in media_info or "2160p" in raw or "4k" in raw or "uhd" in raw:
                score += 40
            elif "1080p" in media_info or "1080p" in raw:
                score += 20
        if rules.dolby_first and (variant.dolby_vision is True or variant.atmos is True):
            score += 30
        return score

    def _validate_target_outside_source(self, source_id: str, target_id: str) -> None:
        """拒绝把归档目标放在来源目录自身或其子目录内。

        Web、TG、定时任务和下载联动在提交及执行前复用该校验，
        避免只依赖前端表单。
        """
        source_id = (source_id or "0")
        current_id = (target_id or "0")
        visited: set[str] = set()
        for _ in range(64):
            if current_id == source_id:
                raise DirectoryScrapeStateError("归档目标位于来源目录内，不能执行整理")
            if not current_id or current_id == "0" or current_id in visited:
                return
            visited.add(current_id)
            try:
                current = self.client.file_info(current_id)
            except Exception as exc:
                if guangya_login_required(exc):
                    raise GuangYaLoginRequired() from exc
                raise DirectoryScrapeStateError("无法校验光鸭整理归档目标") from exc
            if current is None:
                raise DirectoryScrapeStateError("光鸭整理归档目标不存在")
            if not current.is_dir:
                raise DirectoryScrapeStateError("光鸭整理归档目标不是目录")
            current_id = str(current.parent_id or "0")
        raise DirectoryScrapeStateError("归档目标目录层级异常")

    def _read_performance_snapshot(self) -> dict[str, int]:
        snapshot_reader = getattr(self._scraper, "performance_snapshot", None)
        if not callable(snapshot_reader):
            return {}
        snapshot = snapshot_reader()
        if not isinstance(snapshot, dict):
            return {}
        normalized: dict[str, int] = {}
        for key, value in snapshot.items():
            try:
                normalized[str(key)] = int(value)
            except (TypeError, ValueError, OverflowError):
                continue
        return normalized

    @staticmethod
    def _episode_evidence_group_key(
        item: ScannedVideo,
        parent_context: str,
    ) -> str:
        """按目录与标题身份隔离连续集证据，避免同目录多作品互相污染。"""
        context = extract_recognition_context(item.file.name, parent_context)
        title = context.normalized_title or context.folder_title or context.filename_title
        identity = _normalize_media_identity(title)
        directory = item.relative_dir or "__root__"
        kind = "\x1fanimation" if _explicit_animation_source_marker(context) else ""
        return f"{directory}\x1f{identity or '__unknown__'}{kind}"

    @staticmethod
    def _initial_stats() -> dict:
        return {
            "total": 0, "matched": 0, "need_confirm": 0,
            "confirmations": [], "skip_reasons": [],
            "directory_identity_cache_hits": 0,
            "directory_identity_cache_groups": 0,
            "recognition_work_cache_hits": 0,
            "recognition_work_cache_groups": 0,
            "task_recognition_cache_hits": 0,
            "task_recognition_cache_bindings": 0,
            "task_recognition_singleflight_waits": 0,
            "task_recognition_singleflight_wait_seconds": 0.0,
            "directory_package_identity_bindings": 0,
            "directory_identity_attestation_bindings": 0,
            "directory_identity_attestation_hits": 0,
            "directory_special_identity_bindings": 0,
            "moved": 0, "renamed": 0, "rename_failed": 0,
            "metadata_moved": 0, "stopped": 0, "skipped": 0,
            "conflict": 0, "failed": 0,
            "duplicate_recycled": 0, "duplicate_cleanup_failed": 0,
            "duplicate_cleanup_parent_ids": [],
            "subtitle_moved": 0, "subtitle_skipped": 0,
            "subtitle_reasons": [], "scan_errors": [], "protected_staging_dirs": [],
            "scan_complete": True, "scan_limited": 0,
            "scan_limit_kind": "", "scan_dirs": 0,
            "scan_entries": 0, "scan_duplicate_dirs": 0,
            "scan_list_dir_calls": 0, "scan_file_info_calls": 0,
            "source_groups_total": 0, "source_groups_completed": 0,
            "current_source_group": "", "source_groups": [],
            "strm_changes": [], "strm_force_full": False,
            "specials_auto_mapped": 0,
            "fractional_specials_mapped": 0,
            "empty_dir_cleanup_reasons": [],
        }

    def _scan_source(
        self, context: OrganizeContext, rules: OrganizeRules, stats: dict,
        *, restriction: ScanRestriction | None = None,
    ) -> OrganizeScanResult:
        """只读扫描来源目录，并返回后续阶段所需的完整快照。"""
        scanner = OrganizerScanner(
            self.client,
            traversal_limits=self._traversal_limits,
            append_reason=self._append_reason,
        )
        return scanner.scan(
            context,
            rules,
            stats,
            video_exts=self.video_exts(rules),
            metadata_exts=self.metadata_exts(rules),
            restriction=restriction,
        )

    def _build_plans(
        self, scan_result: OrganizeScanResult, context: OrganizeContext,
        rules: OrganizeRules, stats: dict, performance_before: dict[str, int],
        *,
        media_profile_loader: Callable[[GuangYaFile, OrganizePlan], object | None] | None = None,
        target_inventory_loader: Callable[
            [OrganizePlan], tuple[str | None, list[GuangYaFile], dict[str, str]]
        ] | None = None,
        identity_history_loader: Callable[
            [OrganizePlan], set[tuple[str, str]]
        ] | None = None,
        source_positions_by_file_id: dict[
            str, tuple[int | None, int | None]
        ] | None = None,
        finalize: bool = True,
        media_probe_workers: int | None = None,
        collect_performance: bool = True,
    ) -> OrganizePlanningResult:
        """识别媒体、生成命名计划、规划伴随文件并完成只读冲突预演。"""
        if media_probe_workers is None:
            media_probe_workers = context.media_probe_workers
        scanned_videos = scan_result.scanned_videos
        companion_files = scan_result.companion_files
        video_files_by_path = scan_result.video_files_by_path
        source_root_name = scan_result.source_root_name
        source_dir_id = context.source_dir_id
        probe_cache_only = context.probe_cache_only
        automatic = context.automatic
        plans: list[OrganizePlan] = []
        source_positions = source_positions_by_file_id or {}
        source_files_by_id = {
            item.file.file_id: item.file for item in scanned_videos
        }
        source_probe_cache = dict(context.frozen_probe_payloads or {})
        source_probe_cache_loaded = context.frozen_probe_payloads is not None
        stats["media_probe_cache_batches"] = 0
        stats["media_probe_cache_hits"] = 0
        if (
            not source_probe_cache_loaded
            and rules.media_info_enabled
            and rules.media_probe_enabled
            and scanned_videos
        ):
            probe_versions = [
                (
                    item.file.file_id,
                    (item.file.etag or ""),
                    (item.file.size or 0),
                )
                for item in scanned_videos
            ]
            try:
                source_probe_cache = media_probe_repo.get_media_probe_cache_many(
                    probe_versions, allow_fingerprint_fallback=True
                )
                source_probe_cache_loaded = True
                self._media_probe_cache_checked.update(probe_versions)
                self._media_probe_payload_cache.update(source_probe_cache)
                stats["media_probe_cache_batches"] = 1
                stats["media_probe_cache_hits"] = len(source_probe_cache)
            except Exception as exc:
                logger.warning(
                    "批量读取媒体探测缓存失败，回退逐文件读取 type=%s",
                    type(exc).__name__,
                )
        recognition_started = time.monotonic()
        special_positions = self._special_position_overrides(scanned_videos, source_root_name=source_root_name)
        stats["specials_auto_mapped"] = len(special_positions)
        stats["fractional_specials_mapped"] = sum(
            1
            for item in scanned_videos
            if item.file.file_id in special_positions
            and has_fractional_episode_position(item.file.name)
        )
        recognition_parent_paths: dict[str, str] = {}
        episode_evidence_keys: dict[str, str] = {}
        evidence_entries: list[tuple[str, str, int | None, int | None]] = []
        directory_video_member_counts: dict[str, int] = {}
        parse_source_position_impl = getattr(type(self.scraper), "parse_source_position", None)
        for item in scanned_videos:
            parent_context = "/".join(
                value for value in (source_root_name, item.recognition_parent_path) if value
            )
            recognition_parent_paths[item.file.file_id] = parent_context
            evidence_key = self._episode_evidence_group_key(item, parent_context)
            episode_evidence_keys[item.file.file_id] = evidence_key
            if not item.special:
                # 目录级低置信身份凭证必须覆盖同一物理目录中的全部普通
                # 视频。若混入重复版本、无法解析集号或另一部作品，物理
                # 成员数会大于连续剧集证据数，整包失败关闭，避免只放行
                # “看起来连续”的子集。
                physical_directory = item.relative_dir or "__root__"
                directory_video_member_counts[physical_directory] = (
                    directory_video_member_counts.get(physical_directory, 0) + 1
                )
            file_id = item.file.file_id
            position = source_positions.get(file_id)
            if position is None and callable(parse_source_position_impl):
                try:
                    position = self.scraper.parse_source_position(
                        item.file.name, parent_context,
                    )
                except Exception:
                    position = (None, None)
            if isinstance(position, (tuple, list)) and len(position) == 2:
                normalized_position = (position[0], position[1])
                # 只有明确集号才构成可执行的位置覆盖。``(None, None)``
                # 或 ``(S, None)`` 继续向下传都会绕过“剧集缺少集号”的
                # 安全门，导致异常文件按电影式命名。
                if normalized_position[1] is not None:
                    position = normalized_position
                    source_positions[file_id] = normalized_position
                    if not item.special:
                        evidence_entries.append((
                            evidence_key,
                            parent_context,
                            normalized_position[0],
                            normalized_position[1],
                        ))
                else:
                    source_positions.pop(file_id, None)
                    position = None
            else:
                source_positions.pop(file_id, None)
                position = None
        directory_episode_evidence = build_directory_episode_evidence(evidence_entries)
        # 后续季只剩 2 个连续文件时也需要一个不携带越界位置的作品身份探针，
        # 否则 S02E25/E26 会在取得正确 TMDB 身份前就被逐文件位置校验拦截。
        # 这份短证据只参与身份识别；普通跨季/绝对编号映射仍由
        # ``infer_episode_mapping`` 坚持至少 3 集的门槛。
        directory_episode_sequence_evidence = build_directory_episode_evidence(
            evidence_entries, minimum_episodes=1,
        )
        directory_identity_episode_evidence = dict(directory_episode_evidence)
        for evidence_key, evidence in directory_episode_sequence_evidence.items():
            if evidence.source_season > 1 and evidence.episode_count >= 2:
                directory_identity_episode_evidence.setdefault(evidence_key, evidence)
        # 单文件/短序列只提供给“正片季尾完整溢出项 ↔ TMDB 特别篇”这一条
        # 更窄、另有季详情与日期约束的规则。
        directory_identity_cache: dict[tuple[str, str, str, int | None, bool], MatchResult] = {}
        directory_identity_hit_groups: set[tuple[str, str, str, int | None, bool]] = set()
        recognition_work_cache: dict[tuple[str, str, str, bool, str], MatchResult] = {}
        recognition_work_hit_groups: set[tuple[str, str, str, bool, str]] = set()
        directory_identity_attestations: dict[
            tuple[str, str, str, int | None, bool], dict[str, Any]
        ] = {}
        recognition_names: dict[str, str] = {}
        identity_only_recognition_file_ids: set[str] = set()

        # 目录身份识别只负责确定作品，真实季集位置在取得 TMDB 详情后再按
        # 每个源文件映射和终检。规划阶段根据编号形态先处理安全代表：常规包
        # 保留包尾强消歧，疑似后续季累计编号则先处理范围起点，避免包尾异常
        # 阻止整包建立身份。最终结果仍恢复扫描顺序，不改变执行或日志顺序。
        episode_groups: dict[str, list[ScannedVideo]] = {}
        for item in scanned_videos:
            evidence_key = episode_evidence_keys.get(item.file.file_id, "")
            if item.special or evidence_key not in directory_identity_episode_evidence:
                continue
            episode_groups.setdefault(evidence_key, []).append(item)

        planning_videos: list[ScannedVideo] = []
        emitted_episode_groups: set[str] = set()
        for item in scanned_videos:
            evidence_key = episode_evidence_keys.get(item.file.file_id, "")
            evidence = directory_identity_episode_evidence.get(evidence_key)
            if item.special or evidence is None:
                planning_videos.append(item)
                continue
            if evidence_key in emitted_episode_groups:
                continue
            emitted_episode_groups.add(evidence_key)
            group = episode_groups.get(evidence_key, [item])
            # 第一季长篇仍使用包尾做“总集数足够”的强消歧；所有明确
            # 后续季都先处理范围起点并使用 E01 身份探针。真实源集号会在
            # 取得详情后恢复并逐文件映射、逐文件终检，因此不会弱化位置门禁。
            uses_safe_identity_probe = (
                evidence.source_season not in (None, 0, 1)
            )
            representative_episode = (
                evidence.range_start if uses_safe_identity_probe else evidence.range_end
            )
            representative: list[ScannedVideo] = []
            remainder: list[ScannedVideo] = []
            for candidate in group:
                candidate_position = source_positions.get(candidate.file.file_id)
                try:
                    is_representative = (
                        candidate_position is not None
                        and candidate_position[1] is not None
                        and candidate_position[1] == representative_episode
                    )
                except (TypeError, ValueError):
                    is_representative = False
                (representative if is_representative else remainder).append(candidate)
            planning_videos.extend(representative + remainder)

        planned_file_ids: list[str] = []
        for item in planning_videos:
            position = special_positions.get(item.file.file_id)
            recognition_name = ""
            explicit_file_marker = _has_explicit_tmdb_marker(item.file.name)
            parent_context = recognition_parent_paths.get(
                item.file.file_id, item.recognition_parent_path
            )
            evidence_key = episode_evidence_keys.get(item.file.file_id, "")
            identity_episode_evidence = directory_identity_episode_evidence.get(evidence_key)
            can_use_probe_name = (
                (position is not None or identity_episode_evidence is not None)
                and not explicit_file_marker
                and (
                    not isinstance(self.scraper, TMDBScraper)
                    or (
                        not evidence_key.endswith("\x1fanimation")
                        and not self._has_user_tv_identity_rule(item.file.name, parent_context)
                    )
                )
            )
            configured_media_type_hint = (
                context.media_type_hint or ""
            ).strip().lower()
            if configured_media_type_hint not in {"movie", "tv"}:
                configured_media_type_hint = ""
            recognition_media_type_hint = (
                "tv"
                if position is not None and not can_use_probe_name
                else configured_media_type_hint
            )
            if position is not None and can_use_probe_name:
                # S00/OVA/NCOP 文件若自身带有完整作品名，优先使用清洗后的
                # 文件标题，避免父目录中的发布组/打包标签压低匹配分数。
                # 裸 NCOP/OVA 等会失败关闭并回退所属作品目录。
                title_hint = _special_filename_identity_hint(item.file.name)
                if not title_hint:
                    title_hint = title_hint_from_path(
                        item.recognition_parent_path, source_root_name
                    )
                if title_hint:
                    ext = item.file.name.rsplit(".", 1)[-1] if "." in item.file.name else "mkv"
                    # 特别篇的 S00E## 是本地稳定排序号，不应参与 TMDB Season 0
                    # 硬校验；识别阶段使用所属作品的普通季号只确认 TV 身份，
                    # 归档阶段再通过 parsed_override 注入稳定的 S00E##。
                    identity_context = extract_recognition_context(
                        title_hint, item.recognition_parent_path
                    )
                    identity_season = (
                        identity_context.season
                        if identity_context.season not in (None, 0)
                        else 1
                    )
                    recognition_name = f"{title_hint}.S{identity_season:02d}.{ext}"
            if (
                recognition_name == ""
                and identity_episode_evidence is not None
                and can_use_probe_name
            ):
                # 连续剧集包已有“同标题 + 连续集号”的目录级证据时，优先
                # 使用单文件解析出的干净作品名，避免根目录中的发布组、打包
                # 标签成为严格标题锚点。文件名不足时仍回退原有路径标题。
                title_hint = _directory_episode_identity_hint(
                    item.file.name, parent_context
                )
                if not title_hint:
                    title_hint = title_hint_from_path(parent_context, source_root_name)
                if title_hint:
                    ext = item.file.name.rsplit(".", 1)[-1] if "." in item.file.name else "mkv"
                    # 目录级连续集包先识别作品身份，但不能把父目录已经明确的
                    # 季号强行降成 S01。第一季长篇沿用包尾探针，保留“总集数
                    # 足够”的强消歧；所有后续季统一使用 E01 身份探针，避免
                    # S02E13-E24 这类常见连续编号在统一映射前被包尾越界拦截。
                    # 原始集号绝不由探针替代，随后始终从 source_position_override
                    # 恢复，并结合完整 TMDB 季数逐文件映射、逐文件终检。
                    source_position = source_positions.get(item.file.file_id)
                    if source_position is not None and source_position[0] not in (None, 0):
                        identity_season = source_position[0]
                    else:
                        identity_season = 1
                    identity_year = _recognition_identity_year(
                        item.file.name, parent_context
                    )
                    year_token = f".{identity_year}" if identity_year else ""
                    uses_safe_identity_probe = identity_season > 1
                    identity_episode = (
                        1
                        if uses_safe_identity_probe
                        else identity_episode_evidence.range_end
                    )
                    recognition_name = (
                        f"{title_hint}{year_token}.S{identity_season:02d}"
                        f"E{identity_episode:02d}.{ext}"
                    )
                    if uses_safe_identity_probe:
                        identity_only_recognition_file_ids.add(
                            item.file.file_id
                        )
            recognition_names[item.file.file_id] = recognition_name
            cache_key = self._directory_identity_cache_key(
                item, rules, parent_path_override=parent_context
            )
            cached_match = directory_identity_cache.get(cache_key) if cache_key else None
            directory_identity_attestation = (
                directory_identity_attestations.get(cache_key) if cache_key else None
            )
            if directory_identity_attestation is not None:
                stats["directory_identity_attestation_hits"] += 1
            if cached_match is not None:
                stats["directory_identity_cache_hits"] += 1
                assert cache_key is not None
                directory_identity_hit_groups.add(cache_key)
            work_cache_key = self._recognition_work_cache_key(
                recognition_name=recognition_name,
                parent_path=parent_context,
                media_type_hint=recognition_media_type_hint,
                rules=rules,
                automatic=automatic,
                trusted_match_override=cached_match,
            )
            if work_cache_key is not None and work_cache_key in recognition_work_cache:
                stats["recognition_work_cache_hits"] += 1
                recognition_work_hit_groups.add(work_cache_key)
            plan = self._plan_one(
                item.file,
                item.relative_dir,
                rules,
                recognition_parent_path=parent_context,
                # 首次识别必须保留识别器已经通过 TMDB 详情验证的最终位置
                # （例如 One Piece E1173 -> S23E18），因此普通源位置不能无条件
                # 覆盖 parsed。目录身份缓存命中时，match 的识别名是为复用身份
                # 构造的目录身份识别名；此时必须从当前文件恢复原始季集，再由
                # 下方 episode mapping 针对当前文件重新换算。身份可以缓存，位置
                # 绝不能跨文件缓存。
                parsed_override=(
                    position
                    if position is not None
                    else (
                        source_positions.get(item.file.file_id)
                        if cached_match is not None
                        else None
                    )
                ),
                source_position_override=source_positions.get(item.file.file_id),
                directory_episode_evidence=directory_episode_evidence.get(
                    episode_evidence_keys.get(item.file.file_id, "")
                ),
                directory_identity_evidence=identity_episode_evidence,
                directory_sequence_evidence=directory_episode_sequence_evidence.get(
                    episode_evidence_keys.get(item.file.file_id, "")
                ),
                directory_episode_member_count=directory_video_member_counts.get(
                    item.relative_dir or "__root__", 0
                ),
                recognition_name=recognition_name,
                recognition_identity_only=(
                    item.file.file_id in identity_only_recognition_file_ids
                ),
                recognition_media_type_hint=recognition_media_type_hint,
                match_override=cached_match,
                directory_identity_attestation=directory_identity_attestation,
                recognition_work_cache=recognition_work_cache,
                recognition_work_cache_key=work_cache_key,
                task_runtime=context.task_runtime,
                stats=stats,
                # 识别阶段只读取预取缓存；在线 ffprobe 在全部身份安全门通过后
                # 统一有界并发执行，避免数十集逐文件串行阻塞。
                media_probe_cache_only=True,
                media_probe_cached_payload=source_probe_cache.get((
                    item.file.file_id,
                    (item.file.etag or ""),
                    (item.file.size or 0),
                ), ""),
                media_probe_cache_prefetched=source_probe_cache_loaded,
                automatic=automatic,
            )
            plans.append(plan)
            position_resolved_identity = bool(
                plan.match and (plan.match.metadata or {}).get("alias_position_resolution")
            )
            if cache_key and not position_resolved_identity and directory_identity_attestation is None:
                accepted_attestation = self._accepted_directory_identity_attestation(
                    plan.match
                )
                if accepted_attestation is not None:
                    assert plan.match is not None
                    directory_identity_attestations[cache_key] = accepted_attestation
                    # 首个文件已经完成“作品身份 + 当前真实位置”的双重验真，
                    # 后续同目录同标题文件可以直接复用去位置化身份，避免再次
                    # 搜索 TMDB。每个文件仍会恢复自己的源季集、重新映射并做
                    # 最终位置校验；attestation 不会把首集位置传播给兄弟文件。
                    if cached_match is None:
                        directory_identity_cache[cache_key] = (
                            self._identity_only_directory_match(plan.match)
                        )
                    stats["directory_identity_attestation_bindings"] += 1
            if (
                cache_key
                and cached_match is None
                and cache_key not in directory_identity_cache
                and not position_resolved_identity
            ):
                directory_package_proof = (
                    self._accepted_directory_package_identity_proof(plan.match)
                )
                if directory_package_proof is not None:
                    assert plan.match is not None
                    directory_identity_cache[cache_key] = (
                        self._identity_only_directory_match(plan.match)
                    )
                    stats["directory_package_identity_bindings"] += 1
                elif self._cacheable_directory_match(
                    plan.match,
                    automatic_threshold=automatic_match_policy(
                        rules.automatic_match_preset
                    ).threshold,
                    automatic_preset=rules.automatic_match_preset,
                ):
                    assert plan.match is not None
                    directory_identity_cache[cache_key] = copy.deepcopy(plan.match)
            planned_file_ids.append(item.file.file_id)

        if planning_videos != scanned_videos:
            plans_by_file_id = {
                file_id: plan for file_id, plan in zip(planned_file_ids, plans)
            }
            plans = [
                plans_by_file_id[item.file.file_id] for item in scanned_videos
            ]

        # 本次源扫描内的普通剧集已经通过严格自动校验时，可为“自身也独立
        # 命中同一 TMDB、仅因特殊内容标题残片而被拦截”的 OVA/NCOP/Extra
        # 复用作品身份。这里只复用身份，不复用季集位置；特殊内容仍由稳定
        # 的 S00E## 分配器独立编号。专用特典子目录仅在同包恰有一个可信
        # 正片身份且自身完全无搜索结果时允许唯一回退，其余情况失败关闭。
        if automatic and isinstance(self.scraper, TMDBScraper) and not rules.nsfw_enabled:
            trusted_by_scope_and_tmdb: dict[tuple[str, str], MatchResult] = {}
            trusted_ids_by_scope: dict[str, set[str]] = {}
            for donor_item, donor_plan in zip(scanned_videos, plans):
                if donor_item.special or donor_plan.action != "move":
                    continue
                donor_id = self._trusted_same_scan_special_donor(
                    donor_plan.match,
                    threshold=automatic_match_policy(
                        rules.automatic_match_preset
                    ).threshold,
                    automatic_preset=rules.automatic_match_preset,
                )
                if not donor_id:
                    continue
                assert donor_plan.match is not None
                donor_scope = self._physical_source_root(donor_item)
                trusted_by_scope_and_tmdb.setdefault(
                    (donor_scope, donor_id), copy.deepcopy(donor_plan.match)
                )
                trusted_ids_by_scope.setdefault(donor_scope, set()).add(donor_id)

            for index, (item, original_plan) in enumerate(zip(scanned_videos, plans)):
                if not item.special or original_plan.action != "skip":
                    continue
                special_by_path = is_special_path(item.relative_dir)
                if not (is_special_media_name(item.file.name) or special_by_path):
                    continue
                binding_parent_context = recognition_parent_paths.get(
                    item.file.file_id, item.recognition_parent_path
                )
                if _has_explicit_tmdb_marker(
                    f"{item.file.name} {binding_parent_context}"
                ):
                    continue
                donor_scope = self._physical_source_root(item)
                special_tmdb_id = str(
                    getattr(original_plan.match, "tmdb_id", "") or ""
                ).strip()
                donor_match = trusted_by_scope_and_tmdb.get((
                    donor_scope, special_tmdb_id,
                ))
                binding_tmdb_id = special_tmdb_id
                if donor_match is None and special_by_path and donor_scope != "__root__":
                    # 专用特典子目录中的弱文件名可能完全搜不到作品。只有该
                    # 首层发布包在本次扫描内恰好存在一个已验证正片身份时，
                    # 才允许把唯一身份作为供体；根目录混放与多作品包不推断。
                    scope_ids = trusted_ids_by_scope.get(donor_scope, set())
                    if len(scope_ids) == 1:
                        binding_tmdb_id = next(iter(scope_ids))
                        donor_match = trusted_by_scope_and_tmdb.get((
                            donor_scope, binding_tmdb_id,
                        ))
                if donor_match is None:
                    continue
                allow_explicit_special_path = (
                    special_by_path and donor_scope != "__root__"
                )
                if not self._special_match_can_bind_identity(
                    original_plan.match,
                    binding_tmdb_id,
                    allow_path_no_result=allow_explicit_special_path,
                    allow_path_title_fragment=allow_explicit_special_path,
                ):
                    continue
                special_tmdb_id = binding_tmdb_id
                identity_match = self._identity_only_directory_match(donor_match)
                parent_context = recognition_parent_paths.get(
                    item.file.file_id, item.recognition_parent_path
                )
                retried = self._plan_one(
                    item.file,
                    item.relative_dir,
                    rules,
                    recognition_parent_path=parent_context,
                    parsed_override=special_positions.get(item.file.file_id),
                    source_position_override=source_positions.get(item.file.file_id),
                    directory_episode_evidence=directory_episode_evidence.get(
                        episode_evidence_keys.get(item.file.file_id, "")
                    ),
                    recognition_name=recognition_names.get(item.file.file_id, ""),
                    match_override=identity_match,
                    media_probe_cache_only=True,
                    media_probe_cached_payload=source_probe_cache.get((
                        item.file.file_id,
                        (item.file.etag or ""),
                        (item.file.size or 0),
                    ), ""),
                    media_probe_cache_prefetched=source_probe_cache_loaded,
                    automatic=True,
                )
                if retried.action != "move" or retried.match is None:
                    continue
                metadata = dict(getattr(retried.match, "metadata", None) or {})
                metadata["directory_special_identity_binding"] = {
                    "tmdb_id": special_tmdb_id,
                    "source": "verified_regular_same_scan",
                }
                retried.match.metadata = metadata
                plans[index] = retried
                stats["directory_special_identity_bindings"] += 1

        # 目录分组仅用于进度与审计；所有组仍必须先完成全量扫描、识别和
        # 跨组冲突预演，之后才允许首个云盘写入。这样既能逐目录观察进度，
        # 又不会退化成“边扫边移动”而漏掉后续目录中的同版本冲突。
        source_group_rows: dict[str, dict[str, Any]] = {}
        for item, plan in zip(scanned_videos, plans):
            plan.source_group_id = (item.source_group_id or source_dir_id)
            plan.source_group_path = (item.source_group_path or "__root__")
            group_key = f"{plan.source_group_id}\x1f{plan.source_group_path}"
            row = source_group_rows.setdefault(group_key, {
                "id": plan.source_group_id,
                "path": plan.source_group_path,
                "name": (
                    source_root_name
                    if plan.source_group_path == "__root__"
                    else plan.source_group_path
                ),
                "status": "planned",
                "total": 0,
                "moved": 0,
                "metadata_moved": 0,
                "skipped": 0,
                "need_confirm": 0,
                "failed": 0,
            })
            row["total"] = int(row["total"]) + 1
        stats["source_groups"] = list(source_group_rows.values())
        stats["source_groups_total"] = len(source_group_rows)

        stats["directory_identity_cache_groups"] = len(directory_identity_hit_groups)
        stats["recognition_work_cache_groups"] = len(recognition_work_hit_groups)
        stats["recognition_elapsed_seconds"] = round(
            time.monotonic() - recognition_started, 3
        )
        if collect_performance:
            performance_after = self._read_performance_snapshot()
            for key, value in performance_after.items():
                stats[key] = max(0, value - performance_before.get(key, 0))
        if media_profile_loader is None:
            # 从真正进入在线探测时才启动墙钟预算，避免 TMDB/AI 识别耗时
            # 提前消耗探测窗口。每个扫描视频仍保留首次和一次瞬态重试额度。
            from app.modules.media_probe import ProbeBudget
            probe_budget_seconds = float(
                max(10, min(60, (rules.media_probe_timeout or 30) * 2))
            )
            self._probe_budget = ProbeBudget(
                max(24, len(scanned_videos) * 2),
                max_seconds=probe_budget_seconds,
            )
            stats["media_probe_budget_seconds"] = probe_budget_seconds
            self._probe_move_plan_profiles(
                plans,
                source_files_by_id,
                source_probe_cache,
                cache_prefetched=source_probe_cache_loaded,
                rules=rules,
                automatic=automatic,
                cache_only=probe_cache_only,
                stats=stats,
                cancel_event=context.cancel_event,
                max_workers=media_probe_workers,
            )
        else:
            # 规划策略不关心媒体来自云端还是本地。来源适配器只返回统一
            # MediaProfile，命名与版本身份仍由 Organizer 的同一函数重算。
            profile_started = time.monotonic()
            loaded_profiles = 0
            failed_profiles = 0
            for plan in plans:
                if plan.action != "move" or plan.match is None:
                    continue
                source_file = source_files_by_id.get(plan.file_id or "")
                if source_file is None:
                    continue
                try:
                    profile = media_profile_loader(source_file, plan)
                except Exception as exc:
                    failed_profiles += 1
                    logger.warning(
                        "来源媒体探测失败 file_id=%s type=%s",
                        plan.file_id,
                        type(exc).__name__,
                    )
                    profile = None
                if profile is None:
                    plan.media_probe_pending = False
                    continue
                self._apply_media_profile_to_move_plan(
                    plan,
                    source_file,
                    rules,
                    plan.match,
                    {
                        "season": plan.season,
                        "episode": plan.episode,
                        "part": plan.multipart_index,
                    },
                    profile,
                )
                plan.media_probe_complete = True
                plan.media_probe_pending = False
                loaded_profiles += 1
            stats["media_probe_online_candidates"] = sum(
                1 for plan in plans if plan.action == "move" and plan.match is not None
            )
            stats["media_probe_online_profiles"] = loaded_profiles
            stats["media_probe_failures"] = failed_profiles
            stats["media_probe_elapsed_seconds"] = round(
                time.monotonic() - profile_started, 3
            )
        self._apply_media_source_consensus(
            plans, source_files_by_id, rules=rules, stats=stats,
        )
        subtitle_plans_by_video: dict[str, list] = {}
        videos_by_parent = source_files_by_parent(video_files_by_path)
        for parent_id, candidates in source_files_by_parent(companion_files).items():
            subtitles = [item for item in candidates if media_role(item.name) == "subtitle"]
            result = plan_subtitle_companions(videos_by_parent.get(parent_id, []), subtitles)
            for subtitle_plan in result.plans:
                subtitle_plans_by_video.setdefault(subtitle_plan.video_file_id, []).append(subtitle_plan)
            stats["subtitle_skipped"] += len(result.skipped)
            for skipped in result.skipped:
                if skipped.reason not in stats["subtitle_reasons"]:
                    stats["subtitle_reasons"].append(skipped.reason)
        planning_result = OrganizePlanningResult(
            plans=plans,
            subtitle_plans_by_video=subtitle_plans_by_video,
        )
        if not finalize:
            return planning_result
        if target_inventory_loader is None and context.task_runtime is not None:
            target_inventory_loader, identity_history_loader = (
                self._task_conflict_loaders(context, rules, stats)
            )
        return self._finalize_planning_result(
            scan_result,
            planning_result,
            context,
            rules,
            stats,
            target_inventory_loader=target_inventory_loader,
            identity_history_loader=identity_history_loader,
        )

    def _task_conflict_loaders(
        self,
        context: OrganizeContext,
        rules: OrganizeRules,
        stats: dict,
    ) -> tuple[
        Callable[[OrganizePlan], tuple[str | None, list[GuangYaFile], dict[str, str]]],
        Callable[[OrganizePlan], set[tuple[str, str]]],
    ]:
        """构造任务级目标库存/历史身份加载器。

        只读预演会复制返回列表再做批内虚拟仲裁；正式写入由同一个单写器
        原地维护运行态库存，因此跨媒体组无需重复读取同一目标目录。
        """
        runtime = context.task_runtime or OrganizeTaskRuntime()

        def read_target_revision(target_id: str):
            """读取轻量目录版本；不可用时让调用方严格刷新完整列表。"""
            started = time.monotonic()
            try:
                detail = self.client.file_info(target_id)
            except Exception as exc:
                logger.debug(
                    "规划阶段目标目录版本读取失败 target=%s type=%s",
                    target_id, type(exc).__name__,
                )
                detail = None
            stats["target_revision_checks"] = int(
                stats.get("target_revision_checks", 0) or 0
            ) + 1
            stats["target_revision_check_elapsed_seconds"] = round(
                float(stats.get(
                    "target_revision_check_elapsed_seconds", 0.0
                ) or 0.0) + max(0.0, time.monotonic() - started),
                3,
            )
            return runtime.inventory_revision(detail)

        def refresh_inventory(
            target_id: str,
            *,
            revision_before: tuple[str, int] | None,
            revision_checked: bool,
        ):
            """读取一个稳定目标快照；读取中持续变化时失败关闭。"""
            if not revision_checked:
                revision_before = read_target_revision(target_id)
            files: list[GuangYaFile] = []
            stable_revision = None
            for attempt in range(2):
                refresh_started = time.monotonic()
                files = self.client.list_dir(target_id)
                stats["target_inventory_refresh_elapsed_seconds"] = round(
                    float(stats.get(
                        "target_inventory_refresh_elapsed_seconds", 0.0
                    ) or 0.0) + max(0.0, time.monotonic() - refresh_started),
                    3,
                )
                if revision_before is None:
                    break
                revision_after = read_target_revision(target_id)
                if revision_after is None:
                    break
                if revision_after == revision_before:
                    stable_revision = revision_after
                    break
                stats["target_revision_mismatches"] = int(
                    stats.get("target_revision_mismatches", 0) or 0
                ) + 1
                if attempt == 0:
                    stats["target_inventory_unstable_retries"] = int(
                        stats.get("target_inventory_unstable_retries", 0) or 0
                    ) + 1
                    revision_before = revision_after
                    continue
                runtime.invalidate_inventory(target_id)
                stats["target_inventory_unstable_failures"] = int(
                    stats.get("target_inventory_unstable_failures", 0) or 0
                ) + 1
                raise RuntimeError("目标目录在库存读取期间持续变化，请稍后重试")
            snapshot = runtime.store_inventory(
                target_id, files,
                {
                    item.file_id: item.name
                    for item in files
                    if not item.is_dir
                },
                revision=stable_revision,
            )
            stats["target_inventory_refreshes"] = int(
                stats.get("target_inventory_refreshes", 0) or 0
            ) + 1
            return snapshot

        def load_inventory(
            plan: OrganizePlan,
        ) -> tuple[str | None, list[GuangYaFile], dict[str, str]]:
            root_id = (rules.target_dir_id or "")
            target_path = (plan.target_path or "").strip("/")
            target_id = runtime.target_id_for_path(root_id, target_path)
            if not target_id:
                with runtime.inventory_lock:
                    listing_cache = {
                        file_id: snapshot.files
                        for file_id, snapshot in runtime.target_inventories.items()
                        if snapshot.valid
                    }
                    known_ids = set(listing_cache)
                    target_id = self._find_existing_dir_chain(
                        root_id, target_path, listing_cache,
                    ) or ""
                    for file_id, files in listing_cache.items():
                        if file_id in known_ids:
                            continue
                        runtime.store_inventory(
                            file_id, files,
                            {
                                item.file_id: item.name
                                for item in files
                                if not item.is_dir
                            },
                        )
                    runtime.remember_target_path(root_id, target_path, target_id)
            if not target_id:
                return None, [], {}

            snapshot = runtime.get_inventory(target_id)
            current_revision = None
            revision_checked = False
            if snapshot is not None:
                current_revision = read_target_revision(target_id)
                revision_checked = True
            if (
                snapshot is not None
                and snapshot.revision is not None
                and current_revision == snapshot.revision
            ):
                stats["target_inventory_cache_hits"] = int(
                    stats.get("target_inventory_cache_hits", 0) or 0
                ) + 1
            else:
                if snapshot is not None:
                    if (
                        current_revision is not None
                        and snapshot.revision is not None
                    ):
                        stats["target_revision_mismatches"] = int(
                            stats.get("target_revision_mismatches", 0) or 0
                        ) + 1
                    else:
                        stats["target_revision_fallback_refreshes"] = int(
                            stats.get("target_revision_fallback_refreshes", 0) or 0
                        ) + 1
                snapshot = refresh_inventory(
                    target_id,
                    revision_before=current_revision,
                    revision_checked=revision_checked,
                )
            return target_id, snapshot.files, snapshot.evidence_names

        def load_identity_history(plan: OrganizePlan) -> set[tuple[str, str]]:
            key = (plan.media_root_path or "").strip("/")
            if not key:
                return set()
            with runtime.inventory_lock:
                cached = runtime.identity_history_cache.get(key)
                if cached is not None:
                    stats["identity_history_cache_hits"] = int(
                        stats.get("identity_history_cache_hits", 0) or 0
                    ) + 1
                    return set(cached)
                known = self._historical_root_identities(key)
                runtime.identity_history_cache[key] = set(known)
                return set(known)

        return load_inventory, load_identity_history

    def _finalize_planning_result(
        self,
        scan_result: OrganizeScanResult,
        planning_result: OrganizePlanningResult,
        context: OrganizeContext,
        rules: OrganizeRules,
        stats: dict,
        *,
        target_inventory_loader: Callable[
            [OrganizePlan], tuple[str | None, list[GuangYaFile], dict[str, str]]
        ] | None = None,
        identity_history_loader: Callable[
            [OrganizePlan], set[tuple[str, str]]
        ] | None = None,
    ) -> OrganizePlanningResult:
        """在单写边界内完成确认分组、冲突仲裁与最终识别统计。"""
        plans = planning_result.plans
        if not context.dry_run and target_inventory_loader is not None:
            self._reuse_archived_episodes(scan_result, plans, context, rules, stats, target_inventory_loader)
        self._apply_nsfw_multipart_policy(plans, rules)
        # 在首次云盘写入前完成身份保护与同批版本仲裁。并行 planner 只生成
        # 无副作用计划；这里基于前序组已经产生的最新目标库存做最终裁决。
        conflict_started = time.monotonic()
        if target_inventory_loader is None:
            self._preview_conflicts(plans, rules)
        else:
            self._preview_conflicts_with_inventory(
                plans, rules, target_inventory_loader,
                identity_history_loader=identity_history_loader,
                preview_runtime=context.task_runtime if context.dry_run else None,
            )
        stats["conflict_check_elapsed_seconds"] = round(
            time.monotonic() - conflict_started, 3
        )
        stats["confirmation_groups"] = self._build_confirmation_groups(
            plans,
            scan_result.companion_files,
            source_dir_id=context.source_dir_id,
            source_name=scan_result.source_root_name,
            rules=rules,
        )
        for plan in plans:
            if context.dry_run:
                plan.archive_episode_detail = None
            if plan.action == "move" and plan.match and plan.match.tmdb_id:
                stats["matched"] += 1
            elif plan.action == "conflict":
                stats["failed"] += 1
            elif plan.action == "skip":
                if plan.match and plan.match.need_confirm:
                    stats["need_confirm"] += 1
                    summary = self._confirmation_summary(plan.match)
                    if (
                        summary
                        and summary not in stats["confirmations"]
                        and len(stats["confirmations"]) < 3
                    ):
                        stats["confirmations"].append(summary)
                else:
                    stats["skipped"] += 1
                    self._append_reason(
                        stats,
                        "skip_reasons",
                        plan.note
                        or plan.conflict_note
                        or (plan.match.error if plan.match else "")
                        or "未进入整理执行",
                    )
        logger.info("整理扫描完成 %s", _format_scan_summary(stats))
        return planning_result

    def _reuse_archived_episodes(
        self, scan: OrganizeScanResult, plans: list[OrganizePlan], context: OrganizeContext,
        rules: OrganizeRules, stats: dict,
        load_inventory: Callable[[OrganizePlan], tuple[str | None, list[GuangYaFile], dict[str, str]]],
    ) -> None:
        """用同来源本轮已归档的同内容正片，重建副本计划后交给原冲突预检。"""
        runtime = context.task_runtime
        scraper = self._scraper
        if (runtime is None or context.dry_run or rules.nsfw_enabled or rules.nsfw_exclusive
                or context.media_type_hint not in ("", "tv")
                or context.source_snapshots is not None or not isinstance(scraper, TMDBScraper)):
            return
        with runtime.inventory_lock:
            archived = runtime.archived_episodes.get(context.source_dir_id, {})
        if not archived:
            return
        videos = {item.file.file_id: item for item in scan.scanned_videos}
        retained_by_path: dict[str, tuple[str | None, dict[str, GuangYaFile]]] = {}
        for index, plan in enumerate(plans):
            old_match = plan.match
            if (plan.action != "skip" or old_match is None or not old_match.need_confirm
                    or plan.confirmation_constraint == "unresolved_chapter_season"
                    or self._match_provider(old_match) not in ("", "tmdb")
                    or old_match.locked or old_match.regex_rule_id or old_match.preprocess_rules
                    or old_match.matched_by in {"sensitive_source", "release_format_conflict"}
                    or old_match.has_position_override):
                continue
            item = videos.get(plan.file_id)
            if item is None or item.special or has_fractional_episode_position(item.file.name):
                continue
            parent = "/".join(filter(None, (scan.source_root_name, item.recognition_parent_path)))
            if _has_explicit_tmdb_marker(f"{item.file.name} {parent}"):
                continue
            source = extract_recognition_context(item.file.name, parent)
            if source.cleaned_components.get("release_format_conflicts"):
                continue
            season, episode = source.season, source.episode
            # 裸 EPxx 沿普通首季约定；没有集号、第 0 集和特别篇均不能命中。
            season = 1 if season is None else season
            key = runtime.archived_episode_key(plan, season, episode)
            with runtime.inventory_lock:
                donor = archived.get(key) if key is not None else None
                donor_detail = runtime.archived_episode_details.get(
                    (context.source_dir_id, donor.tmdb_id)
                ) if donor is not None else None
            if donor is None or donor_detail is None:
                continue
            if (donor.file_id == plan.file_id
                    or parse_release_position(item.file.name, file_context=True).get("episode_end") is not None
                    or self._has_user_tv_identity_rule(item.file.name, parent)):
                continue
            if donor.target_path not in retained_by_path:
                try:
                    directory_id, files, _ = load_inventory(replace(plan, target_path=donor.target_path))
                except Exception as exc:
                    logger.debug("归档副本锚点读取失败 type=%s", type(exc).__name__)
                    directory_id, files = None, []
                retained_by_path[donor.target_path] = (directory_id, {file.file_id: file for file in files})
            directory_id, retained = retained_by_path[donor.target_path]
            actual = retained.get(donor.file_id)
            if (directory_id != donor.target_id or actual is None or actual.is_dir
                    or actual.parent_id != donor.target_id or actual.name != donor.name
                    or actual.size != plan.size
                    or (actual.etag or "").strip().lower() != (plan.etag or "").strip().lower()):
                continue
            match = MatchResult(
                tmdb_id=donor.tmdb_id, title=donor.title, year=donor.year,
                media_type="tv", provider="tmdb", external_id=donor.tmdb_id,
                confidence=1.0, matched_by="archived_content",
                effective_season=season, effective_episode=episode,
            )
            detail = self._detail_cache.setdefault((match.tmdb_id, "tv"), donor_detail)
            if (str(detail.get("id") or "") != match.tmdb_id
                    or scraper.validate_position(detail, "tv", season, episode).get("reason") != "episode_verified"):
                continue
            replanned = self._plan_one(
                item.file, item.relative_dir, rules, recognition_parent_path=parent,
                recognition_media_type_hint=context.media_type_hint, match_override=match,
                parsed_override=(season, episode), source_position_override=(season, episode),
                media_probe_cache_only=True, automatic=context.automatic,
            )
            rebound = replanned.match
            if (replanned.action != "move" or rebound is None or rebound.preprocess_rules
                    or rebound.matched_by != "archived_content" or rebound.tmdb_id != match.tmdb_id
                    or (replanned.season, replanned.episode) != (season, episode)):
                continue
            rebound.metadata["release_parse"]["archived_content_log_id"] = donor.log_id
            replanned.source_group_id = plan.source_group_id
            replanned.source_group_path = plan.source_group_path
            plans[index] = replanned
            stats["archived_content_reuse_hits"] = stats.get("archived_content_reuse_hits", 0) + 1

    def plan_scan_result(
        self,
        scan_result: OrganizeScanResult,
        rules: OrganizeRules,
        *,
        automatic: bool = False,
        source_dir_id: str = "",
        source_name: str = "",
        media_type_hint: str = "",
        media_profile_loader: Callable[[GuangYaFile, OrganizePlan], object | None] | None = None,
        target_inventory_loader: Callable[
            [OrganizePlan], tuple[str | None, list[GuangYaFile], dict[str, str]]
        ] | None = None,
        identity_history_loader: Callable[
            [OrganizePlan], set[tuple[str, str]]
        ] | None = None,
        source_positions_by_file_id: dict[
            str, tuple[int | None, int | None]
        ] | None = None,
    ) -> tuple[OrganizePlanningResult, dict]:
        """对已由来源适配器生成的稳定快照运行统一只读规划。

        光鸭和本地只需要分别提供扫描快照、媒体探测与目标库存读取；身份
        识别、目录证据、季集映射、特殊篇、命名和冲突策略均经过同一入口。
        本方法不会执行移动、重命名、删除、清理或整理后联动。
        """
        effective_rules = enforce_fixed_organize_rules(rules)
        self._reset_task_caches()
        stats = self._initial_stats()
        stats["total"] = len(scan_result.scanned_videos)
        context = OrganizeContext(
            source_dir_id=(source_dir_id or "planning"),
            dry_run=True,
            post_actions=False,
            source_name=(source_name or scan_result.source_root_name or ""),
            media_probe_cache_only=True,
            automatic=automatic,
            group_pipeline=False,
            media_type_hint=(media_type_hint or ""),
        )
        performance_before = self._read_performance_snapshot()
        result = self._build_plans(
            scan_result,
            context,
            effective_rules,
            stats,
            performance_before,
            media_profile_loader=media_profile_loader,
            target_inventory_loader=target_inventory_loader,
            identity_history_loader=identity_history_loader,
            source_positions_by_file_id=source_positions_by_file_id,
        )
        return result, stats

    @staticmethod
    def _validate_scan_for_execution(context: OrganizeContext, stats: dict) -> None:
        """写入任务必须基于完整目录快照；预览允许返回明确标记的部分结果。"""
        if context.dry_run:
            return
        if stats.get("scan_limited"):
            if stats.get("scan_limit_kind") == "max_files":
                raise OrganizeScanUnsafeError(
                    "目录扫描达到文件数量上限，未执行整理；请取消数量限制后重试"
                )
            raise OrganizeScanUnsafeError(
                "目录扫描超过安全上限，未执行整理；请缩小来源范围后重试"
            )
        if (context.require_complete_scan or context.source_snapshots is not None) and stats.get("scan_errors"):
            raise OrganizeScanUnsafeError(
                "目录扫描不完整，已在首次云盘写入前终止，请稍后重试"
            )

    @staticmethod
    def _known_nonempty_cleanup_report(
        scanned_dirs: list[tuple],
        protected_sources: set[str],
        plans: list[OrganizePlan],
    ) -> dict | None:
        """单目录组存在明确未移动视频时，省去一次必然无效的云端复核。

        只处理“恰好一个非保护扫描目录 + 计划阶段已确定至少一个文件留在
        该目录”的严格场景。多层目录、运行时冲突和全部移动场景仍走原有
        带版本校验的安全清理链路。
        """
        protected = {item for item in protected_sources if item}
        unique_dirs = {
            str(item[0] or "").strip()
            for item in scanned_dirs
            if len(item) >= 2 and str(item[0] or "").strip()
        }
        candidates = unique_dirs - protected
        if len(candidates) != 1:
            return None
        candidate_id = next(iter(candidates))
        if not any(
            plan.action not in {"move", "recycled"}
            and (plan.original_parent_id or "").strip() == candidate_id
            for plan in plans
        ):
            return None
        return {
            "cleaned": 0,
            "delete_failures": 0,
            "unsupported": 0,
            "candidates": len(unique_dirs),
            "protected": len(unique_dirs & protected),
            "not_empty": 1,
            "unavailable": 0,
            "reasons": ["目录仍含未移动媒体，已跳过空目录复核"],
        }

    def _source_ancestor_dirs(
        self, parent_ids: list[str], source_dir_id: str,
    ) -> list[tuple[str, int, str, int]]:
        """核实原父链，仅返回来源根以内的精确祖先。"""
        directories: dict[str, tuple[str, int, str, int]] = {}
        for parent_id in dict.fromkeys(parent_ids):
            current = parent_id
            chain: list[GuangYaFile] = []
            seen: set[str] = set()
            while current != source_dir_id:
                if not current or current == "0" or current in seen or len(seen) >= 64:
                    raise RuntimeError("原父链不在扫描来源内，已保留目录")
                seen.add(current)
                info = self.client.file_info(current)
                if info is None or info.is_dir is not True or info.file_id != current:
                    raise RuntimeError("原父目录无法核验，已保留目录")
                chain.append(info)
                current = str(info.parent_id or "").strip()
            for index, info in enumerate(chain):
                directories[info.file_id] = (
                    info.file_id, len(chain) - index,
                    info.etag or "", max(0, info.updated_at or 0),
                )
        return list(directories.values())

    @staticmethod
    def _record_cleanup(stats: dict, report: dict) -> None:
        for key, target in (
            ("cleaned", "empty_dirs_cleaned"),
            ("promo_files_recycled", "promo_files_recycled"),
            ("candidates", "empty_dir_cleanup_candidates"),
            ("protected", "empty_dir_cleanup_protected"),
            ("not_empty", "empty_dir_cleanup_not_empty"),
            ("unavailable", "empty_dir_cleanup_unavailable"),
            ("delete_failures", "empty_dir_cleanup_failed"),
            ("unsupported", "empty_dir_cleanup_unsupported"),
        ):
            value = int(report.get(key) or 0)
            if value or key == "cleaned":
                stats[target] = int(stats.get(target) or 0) + value
        if report.get("stopped"):
            stats["stopped"] = 1
        for reason in report.get("reasons") or []:
            Organizer._append_reason(stats, "empty_dir_cleanup_reasons", reason, limit=6)

    def _run_execution_stage(
        self, scan_result: OrganizeScanResult, planning_result: OrganizePlanningResult,
        context: OrganizeContext, rules: OrganizeRules, stats: dict,
        *, on_progress: Callable[[int, int], None] | None = None,
        on_stage: Callable[[str], None] | None = None,
        rechecks: dict[str, _DirectoryCandidate] | None = None,
    ) -> None:
        """串行执行已经完成冲突预演的计划；该边界禁止并发写入。"""
        if context.dry_run:
            return
        self._validate_scan_for_execution(context, stats)
        plans = planning_result.plans
        confirmed_groups: list[OrganizeGroupTask] = []
        if context.validate_plan is not None and not context.cancelled():
            confirmed_groups = context.validate_plan(plans)
            if confirmed_groups:
                root_members = {file_id: task for task in confirmed_groups if task.is_root for file_id in task.file_ids}
                for plan in plans:
                    if task := root_members.get(plan.file_id):
                        plan.source_group_id, plan.source_group_path = task.group_id, task.group_path
                group_totals = Counter(group_key(plan.source_group_id, plan.source_group_path) for plan in plans)
                stats["source_groups"] = [{
                    "id": task.group_id, "path": task.group_path, "name": task.group_name,
                    "index": task.index, "total": group_totals[task.key],
                    "status": "planned",
                } for task in confirmed_groups]
                stats["source_groups_total"] = len(confirmed_groups)
        subtitle_plans_by_video = planning_result.subtitle_plans_by_video
        companion_files = scan_result.companion_files
        scanned_dirs = scan_result.scanned_dirs
        protected_sources = scan_result.protected_sources
        source_dir_id = context.source_dir_id
        cancel_event = context.cancel_event
        post_actions = context.post_actions
        source_name = context.source_name
        if on_stage is not None:
            on_stage(GROUP_STAGE_EXECUTE)
        execute_started = time.monotonic()
        try:
            if self._verify_scanned_source is not None and not context.cancelled():
                self._verify_scanned_source(scan_result)
            if self._before_execute is not None:
                self._before_execute()
            execute_organize_plans(
                self,
                plans, rules, stats, companion_files, subtitle_plans_by_video,
                cancel_event, source_dir_id=source_dir_id,
                on_progress=on_progress,
                operation_token=context.operation_token,
                notification_context=context.notification_context,
                task_runtime=context.task_runtime,
                source_snapshots=context.source_snapshots,
                confirmed_plan=context.validate_plan is not None,
                settled_staging=self._settled_staging,
            )
        finally:
            for plan in plans:
                plan.archive_episode_detail = None
        stats["execute_elapsed_seconds"] = round(
            time.monotonic() - execute_started, 3
        )
        if confirmed_groups:
            results = [
                build_group_result(task, row, status=row["status"] if row["status"] in {"pending", "stopped"} else "")
                for task, row in zip(confirmed_groups, stats["source_groups"], strict=True)
            ]
            stats["group_results"] = [result.to_dict() for result in results]
            stats["source_groups"] = [result.progress_row() for result in results]
            self._publish_group_progress(context, stats, GroupProgress(
                total=len(results), completed=stats["source_groups_completed"], current_stage=GROUP_STAGE_DONE,
            ))
        cleanup_safe = not (
            context.cancelled()
            or stats.get("stopped")
            or stats.get("failed")
            or stats.get("scan_errors")
            or stats.get("protected_staging_dirs")
            or stats.get("replacement_cleanup_failed")
            or stats.get("duplicate_cleanup_failed")
            or stats.get("audit_failures")
        )
        cleanup_started = time.monotonic()
        duplicate_cleanup = bool(
            stats.get("duplicate_recycled") and stats.get("duplicate_cleanup_parent_ids")
        )
        cleanup_requested = rules.clean_empty or duplicate_cleanup
        if cleanup_requested and cleanup_safe:
            if on_stage is not None:
                on_stage(GROUP_STAGE_CLEANUP)
            # 明确回收独立于普通清空开关；关闭时只清理这些原父链，来源根仍保护。
            cleanup_dirs = list(scanned_dirs) if rules.clean_empty else []
            cleanup_protected = protected_sources | {source_dir_id, rules.target_dir_id or "0"}
            cleanup_report: dict[str, Any]
            try:
                if duplicate_cleanup:
                    cleanup_dirs.extend(self._source_ancestor_dirs(
                        stats["duplicate_cleanup_parent_ids"], source_dir_id,
                    ))
                cleanup_report = self._known_nonempty_cleanup_report(
                    cleanup_dirs, cleanup_protected, plans,
                ) or self._clean_empty_dirs_report(
                    cleanup_dirs,
                    protected_source_ids=cleanup_protected,
                    rechecks=rechecks,
                    departed_targets=archived_file_targets(stats) | {
                        p.file_id: None for p in plans if p.action == "recycled" and p.file_id
                    },
                    cancel_check=context.cancelled,
                    source_dir_id=source_dir_id,
                    release_source_id=(
                        source_dir_id if rules.clean_empty and (
                            self._preview_promos is not None
                            or (context.source_member_ids is None and context.source_snapshots is None)
                        ) else ""
                    ),
                )
            except Exception as exc:
                # 文件回收已确认；目录只读失败不能丢掉成功事实或重跑文件删除。
                cleanup_report = {
                    "cleaned": 0, "delete_failures": 1,
                    "reasons": [f"回收后源目录收尾失败，已保留：{redact_sensitive_text(safe_organize_failure(exc))[:300]}"],
                }
            self._record_cleanup(stats, cleanup_report)
        elif cleanup_requested and not cleanup_safe:
            stats["empty_dir_cleanup_skipped"] = 1
            if context.cancelled():
                stats["stopped"] = 1
            self._append_reason(
                stats,
                "empty_dir_cleanup_reasons",
                "整理存在失败或扫描异常，已保留目录以便恢复",
                limit=6,
            )
            logger.warning("整理存在失败或扫描异常，已跳过空目录清理以保留恢复现场")
        stats["cleanup_elapsed_seconds"] = round(
            time.monotonic() - cleanup_started, 3
        )
        if post_actions and not context.cancelled():
            self.trigger_post_actions(stats, rules, source_name=source_name, strm_debounce_seconds=0)

    # ===== 整理主流程 =====
    def organize(self, source_dir_id: str, rules: OrganizeRules,
                 dry_run: bool = True, max_files: int = 0,
                 cancel_event: threading.Event | None = None, *,
                 post_actions: bool = True,
                 source_name: str = "",
                 require_complete_scan: bool = False,
                 media_probe_cache_only: bool | None = None,
                 protected_source_ids: set[str] | None = None,
                 protected_staging_ids: set[str] | frozenset[str] = frozenset(),
                 automatic: bool = False,
                 group_progress: Callable[[dict], None] | None = None,
                 group_pipeline: bool = True,
                 operation_token: str = "",
                 notification_context: dict | None = None,
                 planning_workers: int | None = None,
                 media_probe_workers: int | None = None,
                 planning_executor: Executor | None = None,
                 execution_lock: object | None = None,
                 task_runtime: OrganizeTaskRuntime | None = None,
                 source_member_ids: frozenset[str] | None = None,
                 source_snapshots: Mapping[str, GuangYaFile] | None = None,
                 frozen_probe_payloads: FrozenProbePayloads | None = None,
                 validate_plan: Callable[[list[OrganizePlan]], list[OrganizeGroupTask]] | None = None) -> tuple[list, dict]:
        """兼容入口；内部阶段统一通过 :class:`OrganizeContext` 传参。"""
        from app.modules.organize_probe_notifications import (
            apply_notification_context,
            build_notification_context,
        )

        # 父身份在执行之前生成；不能等 notify_directory_results() 事后补 ID。
        frozen_notification = {}
        if notification_context is not None:
            frozen_notification = normalize_notification_context(notification_context)
        elif not dry_run:
            frozen_notification = build_notification_context(
                task_id=(operation_token or "").strip() or f"directory-{time.time_ns()}",
                notify_enabled=rules.notify_enabled,
                topic_enabled=rules.notify_enabled and rules.library_notify,
            )
        frozen_sources = (
            None if source_snapshots is None else MappingProxyType({
                item.file_id: replace(item) for item in source_snapshots.values()
            })
        )
        context = OrganizeContext(
            source_dir_id=source_dir_id,
            dry_run=dry_run,
            # 保留历史兼容语义：负数会在扫描入口立即停止，而不是被解释为“不限”。
            max_files=(max_files or 0),
            cancel_event=cancel_event,
            post_actions=post_actions,
            source_name=(source_name or ""),
            require_complete_scan=require_complete_scan,
            media_probe_cache_only=media_probe_cache_only,
            protected_source_ids=frozenset(
                item.strip()
                for item in (protected_source_ids or set())
                if item.strip()
            ),
            protected_staging_ids=frozenset(protected_staging_ids),
            automatic=automatic,
            group_progress=group_progress,
            group_pipeline=group_pipeline,
            validate_plan=validate_plan,
            operation_token=(operation_token or "").strip(),
            notification_context=frozen_notification,
            planning_workers=planning_workers,
            media_probe_workers=media_probe_workers,
            planning_executor=planning_executor,
            execution_lock=execution_lock,
            task_runtime=task_runtime,
            source_member_ids=(
                None if source_member_ids is None else frozenset(source_member_ids)
            ),
            source_snapshots=frozen_sources,
            frozen_probe_payloads=frozen_probe_payloads,
        )
        plans, stats = self._organize(context, rules)
        apply_notification_context(stats, frozen_notification)
        return plans, stats

    def _group_pipeline_enabled(self, context: OrganizeContext) -> bool:
        """人工预览和执行共享整源冲突仲裁。

        ``max_files`` 是整源级预览截断语义（负数立即停止、正数拒绝写入），
        与逐组枚举不兼容；冻结成员由枚举和扫描共同约束，不关闭组级流水线。
        """
        return not (context.dry_run or context.validate_plan is not None or not context.group_pipeline or context.max_files)

    def _reset_task_caches(self) -> None:
        """任务级缓存必须逐任务重置，禁止跨任务继承过期快照。"""
        # 受控强制刷新是“每次整理任务、每个 TMDB 身份最多一次”，不能跨任务继承。
        with self._forced_detail_refresh_lock:
            self._forced_detail_refreshes.clear()
        # 一次整理会在预仲裁和执行前复核两次同一目标，媒体探测缓存只需读取一次。
        self._existing_variant_cache.clear()
        self._media_probe_payload_cache.clear()
        self._media_probe_cache_checked.clear()
        from app.modules.media_probe import ProbeBudget
        self._probe_budget = ProbeBudget(24)

    def _organize(
        self, context: OrganizeContext, rules: OrganizeRules,
    ) -> tuple[list, dict]:
        """按扫描、规划、冲突预演和串行执行阶段完成一次整理。"""
        rules = enforce_fixed_organize_rules(rules)
        if not context.dry_run:
            assert_staging_write_allowed(
                self.client, source_parent_id=context.source_dir_id, target_id=rules.target_dir_id,
                settled_staging=self._settled_staging or confirmed_download_staging(context.operation_token),
            )
        if context.task_runtime is None:
            context = replace(context, task_runtime=OrganizeTaskRuntime())
        if self._group_pipeline_enabled(context):
            return self._organize_groups(context, rules)
        source_dir_id = context.source_dir_id
        total_started = time.monotonic()
        performance_before = self._read_performance_snapshot()
        self._reset_task_caches()
        stats = self._initial_stats()
        from app.modules.organize_probe_notifications import apply_notification_context

        apply_notification_context(stats, context.notification_context)
        scan_result = self._scan_source(context, rules, stats)
        # 写入任务在识别/TMDB/AI 阶段前即拒绝不完整扫描，既避免基于部分
        # 快照规划云盘变更，也避免为注定不能执行的任务继续消耗外部请求。
        self._validate_scan_for_execution(context, stats)

        if context.execution_lock is None:
            planning_result = self._build_plans(
                scan_result, context, rules, stats, performance_before,
            )
            plans = planning_result.plans
            self._run_execution_stage(
                scan_result, planning_result, context, rules, stats,
            )
        else:
            # 不支持媒体组流水线的作用域客户端仍可能参与多来源并发。耗时的
            # 扫描/识别/探测先在锁外完成；最终库存复核、冲突仲裁、移动、
            # 审计和清理必须与其他来源共享同一个单写门。
            planning_result = self._build_plans(
                scan_result,
                context,
                rules,
                stats,
                performance_before,
                finalize=False,
            )
            execution_context = replace(context, post_actions=False)
            writer_wait_started = time.monotonic()
            with _optional_execution_lock(context.execution_lock):
                stats["writer_wait_elapsed_seconds"] = round(
                    float(stats.get("writer_wait_elapsed_seconds", 0.0) or 0.0)
                    + max(0.0, time.monotonic() - writer_wait_started),
                    3,
                )
                self._existing_variant_cache.clear()
                target_loader, history_loader = self._task_conflict_loaders(
                    execution_context, rules, stats,
                )
                planning_result = self._finalize_planning_result(
                    scan_result,
                    planning_result,
                    execution_context,
                    rules,
                    stats,
                    target_inventory_loader=target_loader,
                    identity_history_loader=history_loader,
                )
                self._run_execution_stage(
                    scan_result,
                    planning_result,
                    execution_context,
                    rules,
                    stats,
                )
            plans = planning_result.plans
            if context.post_actions and not context.cancelled():
                self.trigger_post_actions(
                    stats, rules, source_name=context.source_name, strm_debounce_seconds=0,
                )
        stats["total_elapsed_seconds"] = round(time.monotonic() - total_started, 3)
        if self._probe_budget is not None:
            stats["media_probe_attempts"] = self._probe_budget.attempted
            stats["media_probe_failure_cache_hits"] = self._probe_budget.failure_cache_hits
            stats["media_probe_budget_skipped"] = self._probe_budget.skipped_by_budget
            stats["media_probe_timeouts"] = self._probe_budget.timeouts
        logger.info(
            "整理阶段耗时 source=%s %s", source_dir_id, _format_phase_timing(stats)
        )
        return plans, stats

    # ===== 媒体组流水线 =====
    @staticmethod
    def _group_restriction(task: OrganizeGroupTask) -> ScanRestriction:
        """把扫描限制在单个媒体组内，深层目录继续继承本组身份。"""
        if task.is_root:
            return ScanRestriction(
                dir_id=task.source_dir_id,
                rel="",
                files_only=True,
                group_id=task.group_id or task.source_dir_id,
                group_path=task.group_path or GROUP_ROOT_PATH,
                file_ids=frozenset(task.file_ids),
                root_videos=task.root_videos,
            )
        return ScanRestriction(
            dir_id=task.group_id,
            rel=task.group_path,
            group_id=task.group_id,
            group_path=task.group_path,
            etag=task.etag,
            updated_at=task.updated_at,
        )

    def _publish_group_progress(
        self, context: OrganizeContext, stats: dict, progress: GroupProgress,
    ) -> None:
        """实时投影当前媒体组与阶段；观测失败不得影响整理结果。"""
        snapshot = progress.to_dict()
        stats["group_progress"] = snapshot
        callback = context.group_progress
        if callback is None:
            return
        try:
            callback({
                "progress": snapshot,
                "groups": [dict(row) for row in (stats.get("source_groups") or [])],
            })
        except Exception:
            logger.debug("媒体组进度回调失败", exc_info=True)

    def _group_planning_worker_count(
        self,
        context: OrganizeContext,
        rules: OrganizeRules,
        task_count: int,
    ) -> int:
        """计算当前来源可使用的媒体组规划并发数。"""
        if task_count < 2 or rules.nsfw_enabled:
            # MetaTube 目前没有与 TMDB/AI 等价的全局并发治理；第一版保持
            # NSFW 串行，避免多个实例同时打满同一元数据服务。
            return 1
        if type(self.scraper) is not TMDBScraper:
            # 注入 scraper 可能携带手动状态或不具备并发契约。
            return 1
        requested = (
            resolve_organize_workers()
            if context.planning_workers is None
            else context.planning_workers
        )
        if (
            rules.media_info_enabled
            and rules.media_probe_enabled
            and not context.probe_cache_only
        ):
            from app.modules.media_probe import resolve_media_probe_workers

            probe_worker_budget = resolve_media_probe_workers()
            if context.media_probe_workers is not None:
                probe_worker_budget = min(
                    probe_worker_budget,
                    max(1, context.media_probe_workers),
                )
            requested = min(requested, probe_worker_budget)
        return max(1, min(requested, _MAX_ORGANIZE_WORKERS, task_count))

    @staticmethod
    def _copy_probe_budget_stats(organizer: Organizer, stats: dict) -> None:
        budget = organizer._probe_budget
        if budget is None:
            return
        stats["media_probe_attempts"] = budget.attempted
        stats["media_probe_failure_cache_hits"] = budget.failure_cache_hits
        stats["media_probe_budget_skipped"] = budget.skipped_by_budget
        stats["media_probe_timeouts"] = budget.timeouts

    def _share_parallel_planning_state(self, planner: Organizer) -> None:
        """让只读 planner 共享任务级 TMDB 强制刷新去重状态。"""
        planner._forced_detail_refreshes = self._forced_detail_refreshes
        planner._forced_detail_refresh_lock = self._forced_detail_refresh_lock

    def _prepare_group_plan(
        self,
        planner: Organizer,
        task: OrganizeGroupTask,
        context: OrganizeContext,
        rules: OrganizeRules,
        *,
        media_probe_workers: int,
    ) -> _PreparedOrganizeGroup:
        """只读扫描并识别一个完整媒体组，不执行冲突写入或云盘变更。"""
        started = time.monotonic()
        group_stats = planner._initial_stats()
        try:
            scan_result = planner._scan_source(
                context,
                rules,
                group_stats,
                restriction=planner._group_restriction(task),
            )
            planner._validate_scan_for_execution(context, group_stats)
            planning_result = planner._build_plans(
                scan_result,
                context,
                rules,
                group_stats,
                {},
                finalize=False,
                media_probe_workers=media_probe_workers,
                collect_performance=False,
            )
            self._copy_probe_budget_stats(planner, group_stats)
            return _PreparedOrganizeGroup(
                task=task,
                stats=group_stats,
                scan_result=scan_result,
                planning_result=planning_result,
                planning_elapsed_seconds=round(time.monotonic() - started, 3),
            )
        except Exception as exc:  # noqa: BLE001 - 组级失败必须结构化返回给 coordinator
            self._copy_probe_budget_stats(planner, group_stats)
            return _PreparedOrganizeGroup(
                task=task,
                stats=group_stats,
                planning_elapsed_seconds=round(time.monotonic() - started, 3),
                error=exc,
            )

    def _record_group_scan_interruption(
        self, error: OrganizeScanUnsafeError, stats: dict, group_stats: dict,
        rows: dict[str, dict[str, Any]],
    ) -> str:
        if not any(stats.get(key) for key in ("moved", "metadata_moved", "duplicate_recycled")):
            raise error
        # 后续组的扫描或身份失效要阻断余下写入，前序已提交的变更仍需结算。
        message = "来源成员变化或目录读取失败，已停止后续分组，请核对剩余文件"
        # 来源复核未通过，预先生成的候选不能继续签发确认票据。
        stats.pop("confirmation_groups", None)
        group_stats.update(scan_complete=False, need_confirm=0, confirmations=[], confirmation_groups=[])
        self._append_reason(group_stats, "scan_errors", message)
        for row in rows.values():
            if not is_terminal_group_status(row["status"]):
                row.update(status=GROUP_STATUS_STOPPED, stage=GROUP_STAGE_DONE)
        return message

    def _finish_groups(
        self, context: OrganizeContext, rules: OrganizeRules, stats: dict,
        results: list[OrganizeGroupResult], rows: dict[str, dict], progress: GroupProgress,
        rechecks: dict[str, dict[str, _DirectoryCandidate]], total_started: float,
    ) -> None:
        """串并行共用来源收尾。只在最终定论后合并复查计数，再发布组结果。"""
        if any(rechecks.values()):
            progress.current_stage = GROUP_STAGE_CLEANUP
            progress.current_group = ""
            self._publish_group_progress(context, stats, progress)
            started = time.monotonic()
            pending = {r.task.key: rechecks[r.task.key] for r in results if rechecks.get(r.task.key)}
            if stats.get("scan_errors") or stats.get("stopped") or not stats.get("scan_complete", True):
                reports = {k: {"delete_failures": len(v), "reasons": ["本次扫描中断，保留待复核目录"]}
                           for k, v in pending.items()}
            else:
                reports = self._recheck_empty_directories(pending, context.cancelled, context.execution_lock)
            for index, result in enumerate(results):
                key = result.task.key
                if key not in reports:
                    continue
                self._record_cleanup(result.stats, reports[key])
                self._record_cleanup(stats, reports[key])
                updated = build_group_result(result.task, result.stats, error=result.error,
                                             elapsed_seconds=result.elapsed_seconds)
                results[index] = updated
                rows[key].update(updated.progress_row())
            stats["cleanup_elapsed_seconds"] = round(
                float(stats.get("cleanup_elapsed_seconds") or 0) + time.monotonic() - started, 3
            )

        stats["group_results"] = [item.to_dict() for item in results]
        stats["source_groups"] = list(rows.values())
        stats["source_groups_completed"] = sum(
            is_terminal_group_status(str(row.get("status") or "")) for row in rows.values()
        )
        stats["current_source_group"] = ""
        progress.completed = stats["source_groups_completed"]
        progress.current_group = ""
        progress.current_stage = GROUP_STAGE_DONE
        self._publish_group_progress(context, stats, progress)
        if context.post_actions and not context.cancelled():
            self.trigger_post_actions(stats, rules, source_name=context.source_name, strm_debounce_seconds=0)
        stats["total_elapsed_seconds"] = round(time.monotonic() - total_started, 3)
        logger.info(
            "媒体组流水线完成 source=%s groups=%s/%s moved=%s failed=%s total=%.3fs",
            context.source_dir_id, progress.completed, len(rows), stats.get("moved", 0),
            stats.get("failed", 0), stats["total_elapsed_seconds"],
        )

    def _organize_groups_parallel(
        self,
        context: OrganizeContext,
        rules: OrganizeRules,
        *,
        tasks: list[OrganizeGroupTask],
        rows: dict[str, dict[str, Any]],
        stats: dict,
        progress: GroupProgress,
        total_started: float,
        workers: int,
    ) -> tuple[list, dict]:
        """并发完成只读规划，按原始媒体组顺序进入单 Writer。"""
        from app.modules.media_probe import resolve_media_probe_workers

        group_context = replace(context, post_actions=False)
        group_contexts = {
            task.key: (
                group_context.for_group(self._group_restriction(task), self.video_exts(rules))
                if context.source_entries is not None else group_context
            )
            for task in tasks
        }
        plans: list[OrganizePlan] = []
        rechecks: dict[str, dict[str, _DirectoryCandidate]] = {}
        results: list[OrganizeGroupResult] = []
        planner_local = threading.local()
        planner_guard = threading.Lock()
        planners: list[Organizer] = []
        probe_guard = threading.Lock()
        probe_elapsed_total = 0.0
        probe_cap_event = threading.Event()
        planning_timing_guard = threading.Lock()
        parallel_started = time.monotonic()
        planning_finished_at = parallel_started
        performance_before = self._read_performance_snapshot()
        global_probe_worker_budget = resolve_media_probe_workers()
        probe_worker_budget = global_probe_worker_budget
        if context.media_probe_workers is not None:
            probe_worker_budget = min(
                global_probe_worker_budget,
                max(1, context.media_probe_workers),
            )
        # 所有 planner 都可见完整探测预算；media_probe 的进程级槽位门负责
        # 全局限流。这样短组结束后，其空闲槽位能立即被大组复用，不再按
        # planner 静态切成 1/2 个 ffprobe worker。
        probe_workers_per_planner = probe_worker_budget

        def planner_for_thread() -> Organizer:
            planner = getattr(planner_local, "organizer", None)
            if planner is None:
                planner = Organizer(
                    client=self.client,
                    scraper=self.scraper,
                    traversal_limits=self._traversal_limits,
                )
                planner._reset_task_caches()
                self._share_parallel_planning_state(planner)
                planner_local.organizer = planner
                with planner_guard:
                    planners.append(planner)
            return planner

        def prepare(task: OrganizeGroupTask) -> _PreparedOrganizeGroup:
            nonlocal probe_elapsed_total, planning_finished_at
            try:
                planner = planner_for_thread()
                run_context = group_contexts[task.key]
                if probe_cap_event.is_set():
                    run_context = replace(run_context, media_probe_cache_only=True)
                prepared = self._prepare_group_plan(
                    planner,
                    task,
                    run_context,
                    rules,
                    media_probe_workers=probe_workers_per_planner,
                )
                elapsed = float(
                    prepared.stats.get("media_probe_elapsed_seconds") or 0.0
                )
                if elapsed:
                    with probe_guard:
                        probe_elapsed_total += elapsed
                        if probe_elapsed_total >= _GROUP_PIPELINE_PROBE_CAP_SECONDS:
                            probe_cap_event.set()
                return prepared
            finally:
                with planning_timing_guard:
                    planning_finished_at = max(
                        planning_finished_at, time.monotonic()
                    )

        executor = context.planning_executor
        owns_executor = executor is None
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix="organize-plan",
            )
        futures: dict[str, Future[_PreparedOrganizeGroup]] = {}
        submitted_futures: set[Future[_PreparedOrganizeGroup]] = set()
        next_submit = 0
        # 只保留每个 planner 一个在途完整组，避免大目录在等待稳定顺序提交时
        # 同时滞留过多扫描快照与计划对象。
        window = min(len(tasks), max(1, workers))

        def submit_next() -> bool:
            nonlocal next_submit
            if next_submit >= len(tasks) or context.cancelled():
                return False
            task = tasks[next_submit]
            next_submit += 1
            row = rows[task.key]
            row["status"] = GROUP_STATUS_RUNNING
            row["stage"] = GROUP_STAGE_SCAN
            future = executor.submit(prepare, task)
            futures[task.key] = future
            submitted_futures.add(future)
            return True

        for _ in range(window):
            if not submit_next():
                break

        stats["planning_workers"] = workers
        stats["media_probe_worker_budget"] = probe_worker_budget
        stats["media_probe_workers_per_planner"] = probe_workers_per_planner
        try:
            for task in tasks:
                row = rows[task.key]
                if context.cancelled():
                    stats["stopped"] = 1
                    row["status"] = GROUP_STATUS_STOPPED
                    row["stage"] = GROUP_STAGE_DONE
                    future = futures.pop(task.key, None)
                    if future is not None:
                        future.cancel()
                    continue

                progress.current_index = task.index
                progress.current_group = task.group_name
                progress.current_file_index = 0
                progress.current_file_total = 0
                stats["current_source_group"] = task.group_name
                row["status"] = GROUP_STATUS_RUNNING
                row["stage"] = GROUP_STAGE_SCAN
                self._publish_group_progress(context, stats, progress)

                future = futures.pop(task.key, None)
                if future is None:
                    future = executor.submit(prepare, task)
                    submitted_futures.add(future)
                try:
                    prepared = future.result()
                except CancelledError:
                    stats["stopped"] = 1
                    row["status"] = GROUP_STATUS_STOPPED
                    row["stage"] = GROUP_STAGE_DONE
                    continue
                except Exception as exc:  # noqa: BLE001 - executor 边界需隔离未知 worker 失败
                    prepared = _PreparedOrganizeGroup(
                        task=task,
                        stats=self._initial_stats(),
                        error=exc,
                    )

                # 当前结果离开规划窗口后立即补位，让下一组识别与当前组写入重叠。
                submit_next()
                group_stats = prepared.stats
                error = ""
                scan_interrupted = False
                started = time.monotonic()

                def _stage(name: str, _row: dict = row) -> None:
                    progress.current_stage = name
                    _row["stage"] = name
                    self._publish_group_progress(context, stats, progress)

                def _file_progress(index: int, total: int) -> None:
                    progress.current_file_index = index
                    progress.current_file_total = total
                    self._publish_group_progress(context, stats, progress)

                if isinstance(prepared.error, OrganizeScanUnsafeError):
                    error = self._record_group_scan_interruption(prepared.error, stats, group_stats, rows)
                    scan_interrupted = True
                elif prepared.error is not None:
                    error = safe_organize_failure(prepared.error)
                    group_stats["failed"] = (
                        int(group_stats.get("failed", 0) or 0) or 1
                    )
                    logger.exception(
                        "媒体组并行规划失败 source=%s group=%s",
                        context.source_dir_id,
                        task.group_path,
                        exc_info=(
                            type(prepared.error),
                            prepared.error,
                            prepared.error.__traceback__,
                        ),
                    )
                elif context.cancelled():
                    stats["stopped"] = 1
                    row["status"] = GROUP_STATUS_STOPPED
                    row["stage"] = GROUP_STAGE_DONE
                    continue
                elif prepared.scan_result is None or prepared.planning_result is None:
                    error = "媒体组规划结果不完整，请稍后重试"
                    group_stats["failed"] = (
                        int(group_stats.get("failed", 0) or 0) or 1
                    )
                else:
                    try:
                        write_context = group_contexts[task.key]
                        _stage(GROUP_STAGE_PLAN)
                        writer_wait_started = time.monotonic()
                        with _optional_execution_lock(context.execution_lock):
                            group_stats["writer_wait_elapsed_seconds"] = round(
                                max(0.0, time.monotonic() - writer_wait_started), 3
                            )
                            # 前序媒体组或其他来源可能已经改变目标库存；最终
                            # 仲裁必须在同一单写门内基于最新状态重新执行。
                            self._existing_variant_cache.clear()
                            target_loader, history_loader = self._task_conflict_loaders(
                                write_context, rules, group_stats,
                            )
                            finalized = self._finalize_planning_result(
                                prepared.scan_result,
                                prepared.planning_result,
                                write_context,
                                rules,
                                group_stats,
                                target_inventory_loader=target_loader,
                                identity_history_loader=history_loader,
                            )
                            self._run_execution_stage(
                                prepared.scan_result,
                                finalized,
                                write_context,
                                rules,
                                group_stats,
                                rechecks=rechecks.setdefault(task.key, {}),
                                on_progress=_file_progress,
                                on_stage=_stage,
                            )
                            plans.extend(finalized.plans)
                    except OrganizeScanUnsafeError as exc:
                        error = self._record_group_scan_interruption(exc, stats, group_stats, rows)
                        scan_interrupted = True
                    except Exception as exc:
                        error = safe_organize_failure(exc)
                        group_stats["failed"] = (
                            int(group_stats.get("failed", 0) or 0) or 1
                        )
                        logger.exception(
                            "媒体组整理失败 source=%s group=%s",
                            context.source_dir_id,
                            task.group_path,
                        )

                result = build_group_result(
                    task,
                    group_stats,
                    error=error,
                    elapsed_seconds=round(
                        prepared.planning_elapsed_seconds
                        + (time.monotonic() - started),
                        3,
                    ),
                )
                results.append(result)
                merge_group_stats(stats, group_stats)
                row.update(result.progress_row())
                stats["source_groups"] = list(rows.values())
                stats["source_groups_completed"] = sum(
                    1
                    for item in rows.values()
                    if is_terminal_group_status(str(item.get("status") or ""))
                )
                progress.completed = stats["source_groups_completed"]
                _stage(GROUP_STAGE_DONE)
                logger.info(
                    "媒体组完成 source=%s group=%s(%s/%s) status=%s moved=%s failed=%s %.3fs",
                    context.source_dir_id,
                    task.group_path,
                    task.index,
                    task.total,
                    result.status,
                    result.moved,
                    result.failed,
                    result.elapsed_seconds,
                )
                if scan_interrupted:
                    break
        finally:
            for future in submitted_futures:
                future.cancel()
            if owns_executor:
                executor.shutdown(wait=True, cancel_futures=True)
            elif submitted_futures:
                # 共享线程池由任务管理器统一关闭，但本来源创建的 Planner
                # 必须等其所有 Future 真正退出后才能释放。Future.cancel()
                # 无法终止已经运行的线程，若直接 close 会形成取消/关闭竞态。
                wait(submitted_futures)
            for planner in planners:
                try:
                    planner.close()
                except Exception:
                    logger.warning("关闭并行整理规划器失败", exc_info=True)

        performance_after = self._read_performance_snapshot()
        for key, value in performance_after.items():
            stats[key] = max(0, value - performance_before.get(key, 0))
        stats["parallel_planning_elapsed_seconds"] = round(
            max(0.0, planning_finished_at - parallel_started), 3
        )
        if probe_cap_event.is_set():
            stats["media_probe_wall_clock_capped"] = 1
        self._finish_groups(context, rules, stats, results, rows, progress, rechecks, total_started)
        return plans, stats

    def _organize_groups(
        self, context: OrganizeContext, rules: OrganizeRules,
    ) -> tuple[list, dict]:
        """逐媒体组完成扫描、识别、冲突预检与执行。

        单组内保留完整目录上下文与批内仲裁，不退化为逐文件盲目移动；
        组间串行且失败隔离，第一个媒体目录无需等待后续组的识别耗时。
        """
        total_started = time.monotonic()
        self._reset_task_caches()
        stats = self._initial_stats()
        from app.modules.organize_probe_notifications import apply_notification_context

        apply_notification_context(stats, context.notification_context)
        enumeration = enumerate_group_tasks(
            self.client,
            source_dir_id=context.source_dir_id,
            source_name=context.source_name,
            video_exts=self.video_exts(rules),
            protected_source_ids=set(context.protected_source_ids),
            protected_staging_ids=context.protected_staging_ids,
            trigger="automatic" if context.automatic else "manual",
            nsfw_enabled=rules.nsfw_enabled,
            cancelled=context.cancelled,
            source_member_ids=context.source_member_ids,
        )
        if enumeration.protected_staging_dirs:
            stats["scan_complete"] = False
            stats["protected_staging_dirs"] = enumeration.protected_staging_dirs
            for blocked in enumeration.protected_staging_dirs:
                self._append_reason(stats, "skip_reasons", blocked["reason"])
        if not enumeration.complete:
            # 部分列表不得冒充完整枚举：漏掉的媒体组会让后续清理误判来源已空。
            stats["scan_complete"] = False
            for message in enumeration.errors:
                if message not in stats["scan_errors"]:
                    stats["scan_errors"].append(message)
            if context.cancelled():
                stats["stopped"] = 1
                return [], stats
            raise OrganizeScanUnsafeError(
                "目录扫描不完整，已在首次云盘写入前终止，请稍后重试"
            )

        if context.source_snapshots is not None:
            # 先验证整份确认选集，防止枚举遗漏消失的文件/目录；后续组扫描
            # 复用此次已读取的条目，并同步切片成员与版本约束，不再读取来源。
            snapshot_stats = self._initial_stats()
            source_scan = self._scan_source(context, rules, snapshot_stats)
            self._validate_scan_for_execution(context, snapshot_stats)
            if context.cancelled():
                stats.update(snapshot_stats)
                stats["stopped"] = 1
                return [], stats
            for key in ("scan_file_info_calls", "scan_list_dir_calls", "scan_elapsed_seconds"):
                stats[key] = snapshot_stats[key]
            context = replace(
                context, source_entries=source_scan.source_entries,
                source_name=source_scan.source_root_name,
            )

        tasks = enumeration.tasks
        rows: dict[str, dict[str, Any]] = {
            task.key: {
                "id": task.group_id,
                "path": task.group_path,
                "name": task.group_name,
                "status": "planned",
                "stage": GROUP_STAGE_PENDING,
                "index": task.index,
                "total": 0,
                "moved": 0,
                "metadata_moved": 0,
                "skipped": 0,
                "need_confirm": 0,
                "failed": 0,
            }
            for task in tasks
        }
        stats["source_groups"] = list(rows.values())
        stats["source_groups_total"] = len(tasks)
        progress = GroupProgress(total=len(tasks), started_at=time.monotonic())
        self._publish_group_progress(context, stats, progress)

        workers = self._group_planning_worker_count(context, rules, len(tasks))
        if workers > 1 or context.execution_lock is not None:
            return self._organize_groups_parallel(
                context,
                rules,
                tasks=tasks,
                rows=rows,
                stats=stats,
                progress=progress,
                total_started=total_started,
                workers=workers,
            )

        group_context = replace(context, post_actions=False)
        probe_elapsed_total = 0.0
        probe_cap_reported = False
        plans: list[OrganizePlan] = []
        rechecks: dict[str, dict[str, _DirectoryCandidate]] = {}
        results: list[OrganizeGroupResult] = []
        for task in tasks:
            row = rows[task.key]
            if context.cancelled():
                stats["stopped"] = 1
                row["status"] = GROUP_STATUS_STOPPED
                row["stage"] = GROUP_STAGE_DONE
                continue

            def _stage(name: str, _row: dict = row) -> None:
                progress.current_stage = name
                _row["stage"] = name
                self._publish_group_progress(context, stats, progress)

            def _file_progress(index: int, total: int) -> None:
                progress.current_file_index = index
                progress.current_file_total = total
                self._publish_group_progress(context, stats, progress)

            progress.current_index = task.index
            progress.current_group = task.group_name
            progress.current_file_index = 0
            progress.current_file_total = 0
            row["status"] = GROUP_STATUS_RUNNING
            stats["current_source_group"] = task.group_name
            _stage(GROUP_STAGE_SCAN)

            group_stats = self._initial_stats()
            error = ""
            scan_interrupted = False
            started = time.monotonic()
            # 上一组的移动会改变目标目录内容，目标列表缓存必须逐组失效。
            self._existing_variant_cache.clear()
            performance_before = self._read_performance_snapshot()
            # 每组各有独立探测预算（整源旧路径是全源共享 60s）。为防止
            # 病态来源按组数放大探测墙钟，累计耗时到达来源级上限后，
            # 剩余组只读探测缓存，命名信息按已有缓存与文件名降级。
            run_context = group_context
            if probe_elapsed_total >= _GROUP_PIPELINE_PROBE_CAP_SECONDS:
                if not probe_cap_reported:
                    probe_cap_reported = True
                    logger.warning(
                        "媒体探测累计耗时达到来源级上限 %.0fs，剩余媒体组改用缓存探测",
                        _GROUP_PIPELINE_PROBE_CAP_SECONDS,
                    )
                run_context = replace(group_context, media_probe_cache_only=True)
            try:
                restriction = self._group_restriction(task)
                if run_context.source_entries is not None:
                    run_context = run_context.for_group(restriction, self.video_exts(rules))
                scan_result = self._scan_source(
                    run_context, rules, group_stats,
                    restriction=restriction,
                )
                # 组内写入前即拒绝不完整快照，避免基于部分目录规划云盘变更。
                self._validate_scan_for_execution(run_context, group_stats)
                _stage(GROUP_STAGE_PLAN)
                planning_result = self._build_plans(
                    scan_result, run_context, rules, group_stats, performance_before,
                )
                self._run_execution_stage(
                    scan_result, planning_result, run_context, rules, group_stats,
                    rechecks=rechecks.setdefault(task.key, {}),
                    on_progress=_file_progress, on_stage=_stage,
                )
                plans.extend(planning_result.plans)
            except OrganizeScanUnsafeError as exc:
                error = self._record_group_scan_interruption(exc, stats, group_stats, rows)
                scan_interrupted = True
            except Exception as exc:
                # 组间失败隔离：当前组停止剩余危险写入，后续组继续执行。
                error = safe_organize_failure(exc)
                group_stats["failed"] = int(group_stats.get("failed", 0) or 0) or 1
                logger.exception(
                    "媒体组整理失败 source=%s group=%s",
                    context.source_dir_id, task.group_path,
                )
            if self._probe_budget is not None:
                group_stats["media_probe_attempts"] = self._probe_budget.attempted
                group_stats["media_probe_failure_cache_hits"] = (
                    self._probe_budget.failure_cache_hits
                )
                group_stats["media_probe_budget_skipped"] = (
                    self._probe_budget.skipped_by_budget
                )
                group_stats["media_probe_timeouts"] = self._probe_budget.timeouts

            result = build_group_result(
                task, group_stats, error=error,
                elapsed_seconds=round(time.monotonic() - started, 3),
            )
            results.append(result)
            probe_elapsed_total += float(
                group_stats.get("media_probe_elapsed_seconds") or 0.0
            )
            if probe_cap_reported:
                group_stats["media_probe_wall_clock_capped"] = 1
            merge_group_stats(stats, group_stats)
            row.update(result.progress_row())
            stats["source_groups"] = list(rows.values())
            stats["source_groups_completed"] = sum(
                1 for item in rows.values()
                if is_terminal_group_status(str(item.get("status") or ""))
            )
            progress.completed = stats["source_groups_completed"]
            _stage(GROUP_STAGE_DONE)
            logger.info(
                "媒体组完成 source=%s group=%s(%s/%s) status=%s moved=%s failed=%s %.3fs",
                context.source_dir_id, task.group_path, task.index, task.total,
                result.status, result.moved, result.failed, result.elapsed_seconds,
            )
            if scan_interrupted:
                break

        self._finish_groups(context, rules, stats, results, rows, progress, rechecks, total_started)
        return plans, stats

    @staticmethod
    def trigger_post_actions(
        stats: dict, rules: OrganizeRules, source_name: str = "", chat_id: str = "",
        download_request_ids: list[int] | None = None,
        *, notify_result: bool = True,
        strm_debounce_seconds: float | None = None,
        notification_threads: list[dict[str, Any]] | None = None,
    ) -> None:
        """多源任务聚合完成后只执行一次 STRM 联动和总结通知。"""
        unsafe_partial = bool(
            stats.get("failed")
            or stats.get("scan_errors")
            or stats.get("protected_staging_dirs")
            or stats.get("replacement_cleanup_failed")
            or stats.get("empty_dir_cleanup_failed")
            or stats.get("source_dir_cleanup_failed")
            or stats.get("audit_failures")
        )
        if (
            rules.link_strm and not stats.get("stopped") and stats.get("moved", 0)
            and (not unsafe_partial or stats.get("strm_changes"))
        ):
            resolved_debounce = strm_debounce_seconds
            try:
                has_pending_confirmation = int(
                    stats.get("need_confirm", 0) or 0
                ) > 0
            except (TypeError, ValueError, OverflowError):
                has_pending_confirmation = False
            if resolved_debounce is None and has_pending_confirmation:
                resolved_debounce = get(
                    "GY_ORGANIZE_PENDING_STRM_DEBOUNCE_SECONDS", "30"
                ) or 30
            try:
                normalized_debounce = max(
                    0.0, min(float(resolved_debounce or 0.0), 120.0)
                )
            except (TypeError, ValueError, OverflowError):
                normalized_debounce = 30.0 if has_pending_confirmation else 0.0
            Organizer._post_organize_link(
                stats, rules, download_request_ids=download_request_ids,
                chat_id=chat_id, force_incremental=unsafe_partial,
                debounce_seconds=normalized_debounce,
                notification_threads=notification_threads,
            )
        elif rules.link_strm and unsafe_partial:
            stats["strm"] = {
                "ok": False,
                "skipped": True,
                "error": "整理存在失败项且没有已确认的变更清单，已停止 STRM 同步",
            }
        else:
            stats["strm"] = {
                "ok": True, "skipped": True,
                "reason": "未启用" if not rules.link_strm else "已跳过" if stats.get("stopped") else "无变更",
            }
        handoff = stats.get("strm") or {}
        if handoff.get("skipped") or handoff.get("ok") is False:
            # 调度器未接管的分支也必须收尾，复用自动/人工整理的同一通知路径。
            # 已接管的任务由调度器回写，避免这里的排队状态覆盖异步完成回执。
            from app.modules.scheduler import _publish_linked_notification_threads

            context = normalize_notification_context(stats.get("notification_context"))
            downstream = organize_handoff_downstream(stats)
            _publish_linked_notification_threads(
                {
                    "notify_override": rules.notify_enabled and context.get("notify_enabled", True),
                    "notification_threads": notification_threads or context.get("notification_threads", []),
                    "download_request_ids": download_request_ids or context.get("download_request_ids", []),
                },
                strm_status=downstream["strm"], media_refresh=downstream["media_refresh"],
                partial=downstream["partial"], error=downstream["error"],
            )
        if not rules.notify_enabled or not rules.library_notify:
            Organizer._schedule_agent_recognition_reviews(
                stats, rules, source_name=source_name, chat_id=chat_id
            )
        if notify_result:
            Organizer._publish_or_update_task_summary(
                stats, rules, source_name=source_name, chat_id=chat_id
            )

    @staticmethod
    def _post_organize_link(
        stats: dict, rules: OrganizeRules, *,
        download_request_ids: list[int] | None = None,
        chat_id: str = "",
        force_incremental: bool = False,
        sync_mode: str = "auto",
        debounce_seconds: float = 0.0,
        notification_threads: list[dict[str, Any]] | None = None,
    ) -> None:
        """整理后联动：触发 STRM；媒体库刷新由 STRM 完成后统一处理。"""
        base_url = get("GY_STRM_BASE_URL", "")
        strm_root = get("STRM_ROOT", "")
        if not base_url or not strm_root:
            stats["strm"] = {"ok": False, "error": "STRM 播放地址或本地根目录未配置，无法启动同步"}
            return
        try:
            from app.modules.scheduler import get_scheduler

            context = normalize_notification_context(stats.get("notification_context"))
            probe_completion = bool(stats.get("probe_completion"))
            if context and not probe_completion:
                download_request_ids = download_request_ids or context["download_request_ids"]
                notification_threads = notification_threads or context["notification_threads"]
                chat_id = context["chat_id"]
            linked_threads = [] if probe_completion else (
                list(notification_threads or [])
                or ([{
                    "topic": "organize",
                    "thread_key": f"organize:{str(stats.get('task_id') or '')}",
                    "task_id": str(stats.get("task_id") or ""),
                    "chat_id": (chat_id or ""),
                    "topic_enabled": (rules.notify_enabled and rules.library_notify),
                }] if str(stats.get("task_id") or "").strip() and not download_request_ids else [])
            )
            trigger_options = {
                "notify_override": rules.notify_enabled and context.get("notify_enabled", True),
                "detail_notify_override": (
                    not probe_completion and rules.notify_enabled and rules.strm_detail_notify
                ),
                "media_server_refresh_override": rules.emby_refresh,
                "download_request_ids": download_request_ids,
                "organize_changes": list(stats.get("strm_changes") or []),
                "force_full": False if force_incremental else (
                    bool(stats.get("strm_force_full")) or not bool(stats.get("strm_changes"))
                ),
            }
            if sync_mode == "fast":
                trigger_options["sync_mode"] = "fast"
                trigger_options["selected_source_ids"] = sorted({
                    change["source_id"] for change in trigger_options["organize_changes"]
                })
            if linked_threads:
                trigger_options["notification_threads"] = linked_threads
            if chat_id:
                trigger_options["chat_id"] = chat_id
            if debounce_seconds > 0:
                trigger_options["debounce_seconds"] = debounce_seconds
            result = get_scheduler().trigger("organize", **trigger_options)
            logger.info(f"整理联动 STRM: {result}")
            stats["strm"] = result
        except Exception as e:
            logger.error("联动 STRM 失败 type=%s", type(e).__name__)
            stats["strm"] = {
                "ok": False, "error_code": "strm_trigger_failed",
                "error": f"STRM 联动启动失败: {redact_sensitive_text(e)[:300]}",
            }


    def _record_nsfw_multipart(self, plan: OrganizePlan, rules: OrganizeRules) -> None:
        from app.modules.nsfw import extract_nsfw_multipart

        if plan.multipart_index is not None or plan.multipart_ambiguous:
            return
        match = plan.match
        metadata = (match.metadata or {}) if match else {}
        title = str(metadata.get("original_title") or metadata.get("title") or (match.title if match else ""))
        multipart = extract_nsfw_multipart(
            plan.original_name, rules.nsfw_strip_domains,
            parent_path=plan.recognition_parent_path or plan.original_path, title=title,
        )
        if multipart is not None:
            plan.multipart_index = multipart.part_index
            plan.multipart_token = multipart.token
            plan.multipart_ambiguous = multipart.ambiguous
            if multipart.conflicting:
                if plan.match is None:
                    plan.match = self._nsfw_unresolved_match()
                plan.require_confirmation(multipart.reason, constraint="nsfw_multipart_conflict")

    def _apply_nsfw_multipart_policy(
        self, plans: list[OrganizePlan], rules: OrganizeRules,
    ) -> None:
        """只对成人专用来源处理明确分段；无法排序时回退人工确认。"""
        if not rules.nsfw_exclusive:
            return
        from app.modules.nsfw import extract_nsfw_identifier

        grouped: dict[tuple[str, str], list[OrganizePlan]] = {}
        for plan in plans:
            self._record_nsfw_multipart(plan, rules)
            identifier = extract_nsfw_identifier(
                plan.original_name, rules.nsfw_strip_domains,
            )
            if identifier is None or plan.confirmation_constraint == "nsfw_multipart_conflict":
                continue
            parent = plan.original_parent_id or plan.original_path
            grouped.setdefault((parent, identifier.code), []).append(plan)

        for members in grouped.values():
            if len(members) < 2:
                continue
            if not any(plan.multipart_index is not None or plan.multipart_ambiguous for plan in members):
                # 多版本文件并不等于多分段，继续交给既有版本冲突策略。
                continue
            if all(plan.multipart_index is not None and not plan.multipart_ambiguous for plan in members):
                continue
            message = "同一番号包含多个视频，但无法安全确定分段顺序，请人工确认"
            for plan in members:
                if plan.match is None:
                    plan.match = self._nsfw_unresolved_match()
                plan.require_confirmation(message)
                plan.match.metadata = {
                    **dict(getattr(plan.match, "metadata", None) or {}),
                    "nsfw_multipart_confirmation": True,
                }
                plan.multipart_ambiguous = True

    def _build_confirmation_groups(
        self,
        plans: list[OrganizePlan],
        companion_files: dict[str, list[GuangYaFile]],
        *,
        source_dir_id: str,
        source_name: str,
        rules: OrganizeRules | None = None,
    ) -> list[dict]:
        """把逐文件低置信度结果聚合为可由 Telegram 一次确认的媒体组。"""
        from app.modules.recognition_review_evidence import evidence_requirements

        groups: dict[tuple[str, ...], dict] = {}
        companions_by_parent = source_files_by_parent(companion_files)
        scoped_plans = []
        series_positions: dict[tuple[str, ...], list[tuple[int | None, str]]] = {}
        for plan in plans:
            match = plan.match
            if plan.action != "skip" or match is None or not match.need_confirm:
                continue
            context = getattr(match, "context", None)
            identity = str(getattr(context, "normalized_title", "") or "").strip()
            if rules is not None and rules.nsfw_exclusive:
                from app.modules.nsfw import extract_nsfw_identifier
                identifier = extract_nsfw_identifier(
                    plan.original_name, rules.nsfw_strip_domains,
                )
                if identifier is not None:
                    identity = identifier.code
            if not identity:
                identity = (match.title or plan.original_path or plan.original_name).strip()
            identity_key = _normalize_media_identity(identity) or plan.file_id
            is_nsfw = bool(rules and rules.nsfw_exclusive) or match.provider in {"metatube", "clean_title"}
            recognition_parent = plan.recognition_parent_path
            if recognition_parent is None:
                recognition_parent = plan.original_path
            source = extract_recognition_context(plan.original_name, recognition_parent)
            media_type = str(match.media_type or getattr(context, "media_type", "") or source.media_type)
            year = source.filename_year or source.folder_year or ""
            explicit_id, id_conflict = _confirmation_tmdb_scope(plan.original_name, recognition_parent)
            marker_scope = f"conflict:{plan.file_id}" if id_conflict else explicit_id
            key = (plan.original_parent_id or "0", plan.original_path or "/", identity_key, media_type,
                   year if media_type == "movie" and not is_nsfw else "", marker_scope if not is_nsfw else "")
            if plan.confirmation_constraint == "nsfw_multipart_conflict":
                key = (*key, plan.confirmation_constraint)
            scoped_plans.append((key, plan, match, context, identity, is_nsfw, source.season, year))
            if media_type == "tv" and not is_nsfw:
                series_positions.setdefault(key, []).append((source.season, year))

        mixed_series = {key for key, positions in series_positions.items() if mixed_confirmation_season_years(positions)}
        for key, plan, match, context, identity, is_nsfw, source_season, year in scoped_plans:
            # 跨年不同季可同组；同季异年时按明确季年拆组，证据缺失者单列。
            if key in mixed_series:
                key = (*key, str(source_season), year) if source_season is not None and year else (*key, plan.file_id)
            group = groups.setdefault(key, {
                "source_dir_id": source_dir_id,
                "source_name": (source_name or ""),
                "directory": (plan.original_path or "/"),
                "source_parent_id": (plan.original_parent_id or "0"),
                "identity": identity,
                "reason": (match.error or "识别结果需人工确认"),
                "rules": organize_rules_snapshot(rules) if rules is not None else None,
                "files": [],
                "companions": [],
                "_candidate_map": {},
                "multipart_strategy": "",
            })
            diagnostic = getattr(match, "ai_diagnostic", None)
            if isinstance(diagnostic, dict) and diagnostic.get("reason") == "needs_evidence":
                required = evidence_requirements(diagnostic.get("missing_evidence"))
                if required:
                    group["evidence_requirements"] = evidence_requirements([
                        *group.get("evidence_requirements", []), *required,
                    ])
            if bool(
                dict(getattr(match, "metadata", None) or {}).get(
                    "nsfw_multipart_confirmation"
                )
            ):
                group["multipart_strategy"] = "sequence"
            season = episode = None
            recognition_parent = plan.recognition_parent_path
            if recognition_parent is None:
                recognition_parent = plan.original_path
            parse_source_position = getattr(self.scraper, "parse_source_position", None)
            if not is_nsfw and callable(parse_source_position):
                try:
                    season, episode = self.scraper.parse_source_position(
                        plan.original_name, recognition_parent,
                    )
                except Exception as exc:
                    logger.debug("来源季集解析失败，沿用识别结果 type=%s", type(exc).__name__)
            if not is_nsfw and season is None:
                season = getattr(context, "season", None)
            if not is_nsfw and episode is None:
                episode = getattr(context, "episode", None)
            group["files"].append({
                "file_id": plan.file_id,
                "name": plan.original_name,
                "recognition_parent_path": plan.recognition_parent_path,
                "parent_id": (plan.original_parent_id or "0"),
                "size": (plan.size or 0),
                "etag": (plan.etag or ""),
                "season": season,
                "episode": episode,
                "multipart_index": plan.multipart_index,
                "multipart_token": plan.multipart_token,
            })
            existing_companions = {str(item["file_id"]) for item in group["companions"]}
            for companion in self._companions_for_plan(
                plan, companions_by_parent.get(plan.original_parent_id, [])
            ):
                if companion.file_id in existing_companions:
                    continue
                group["companions"].append({
                    "file_id": companion.file_id,
                    "name": companion.name,
                    "parent_id": (companion.parent_id or plan.original_parent_id or "0"),
                    "size": (companion.size or 0),
                    "etag": (companion.etag or ""),
                })
                existing_companions.add(companion.file_id)

            match_candidates: list[MatchResult | Candidate] = list(match.candidates or [])
            match_provider = self._match_provider(match)
            match_external_id = self._match_external_id(match)
            if match_external_id and not any(
                self._match_provider(item) == match_provider
                and self._match_external_id(item) == match_external_id
                and str(getattr(item, "media_type", "") or match.media_type or "")
                == (match.media_type or "")
                for item in match_candidates
            ):
                match_candidates.insert(0, match)
            candidate_map = group["_candidate_map"]
            if len(match_candidates) > 5:
                group["candidate_coverage_incomplete"] = True
            for candidate in match_candidates[:5]:
                tmdb_id = str(getattr(candidate, "tmdb_id", "") or "").strip()
                provider = str(getattr(candidate, "provider", "") or "").strip().lower()
                external_id = str(
                    getattr(candidate, "external_id", "") or tmdb_id
                ).strip()
                if not provider and tmdb_id:
                    provider = "tmdb"
                if provider == "tmdb":
                    external_id = tmdb_id
                media_type = str(
                    getattr(candidate, "media_type", "") or match.media_type or ""
                ).strip()
                valid_identity = (
                    (provider == "tmdb" and bool(tmdb_id))
                    or (
                        provider in {"metatube", "clean_title"}
                        and bool(external_id)
                    )
                )
                if not valid_identity or media_type not in {"movie", "tv"}:
                    continue
                if provider in {"metatube", "clean_title"} and media_type != "movie":
                    continue
                candidate_key = (provider, external_id, media_type)
                score = float(
                    getattr(candidate, "score", getattr(candidate, "confidence", 0.0)) or 0.0
                )
                metadata = getattr(candidate, "metadata", None) or {}
                genre_ids = [
                    int(value) for value in (metadata.get("genre_ids") or [])
                    if str(value).isdigit()
                ] if isinstance(metadata, dict) else []
                current = candidate_map.setdefault(candidate_key, {
                    "provider": provider,
                    "external_id": external_id,
                    "tmdb_id": tmdb_id if provider == "tmdb" else "",
                    "media_type": media_type,
                    "title": str(getattr(candidate, "title", "") or match.title or ""),
                    "year": str(getattr(candidate, "year", "") or match.year or ""),
                    "genre_ids": genre_ids,
                    "scores": [],
                    "support": 0,
                })
                if not current.get("genre_ids") and genre_ids:
                    current["genre_ids"] = genre_ids
                current["scores"].append(max(0.0, min(score, 1.0)))
                current["support"] += 1

        result: list[dict] = []
        for group in groups.values():
            candidates = []
            for candidate in group.pop("_candidate_map").values():
                scores = list(candidate.pop("scores") or [0.0])
                candidate["score"] = sum(scores) / len(scores)
                candidates.append(candidate)
            candidates.sort(
                key=lambda item: (
                    -int(item.get("support") or 0),
                    -float(item.get("score") or 0.0),
                    str(item.get("title") or "").casefold(),
                )
            )
            if rules is not None and rules.nsfw_exclusive and not candidates:
                from app.modules.nsfw import build_clean_title_candidate
                seed = next((
                    str(item.get("name") or "")
                    for item in (group.get("files") or [])
                    if str(item.get("name") or "").strip()
                ), str(group.get("identity") or ""))
                fallback = build_clean_title_candidate(
                    seed, rules.nsfw_strip_domains,
                )
                if fallback is not None:
                    fallback["support"] = len(group.get("files") or [])
                    candidates.append(fallback)
            # 无有效番号时仍保留确认组并提供“跳过此组”终态；明确番号但
            # MetaTube 无结果时，优先提供“清洗标题后入库”。
            if len(candidates) > 3:
                group["candidate_coverage_incomplete"] = True
            group["candidates"] = candidates[:3]
            result.append(group)
        return result

    @staticmethod
    def _schedule_agent_recognition_reviews(
        stats: dict,
        rules: OrganizeRules,
        *,
        source_name: str = "",
        chat_id: str = "",
    ) -> int:
        """通知关闭时仍将冻结候选交给独立 Agent 复核队列。"""
        try:
            from app.modules.organize_confirmations import (
                schedule_guangya_recognition_reviews,
            )

            return schedule_guangya_recognition_reviews(
                stats, rules, source_name=source_name, chat_id=chat_id
            )
        except Exception as exc:  # noqa: BLE001 - 不能影响整理主结果
            logger.warning(
                "光鸭 Agent 复核调度失败 type=%s", type(exc).__name__
            )
            return 0

    @staticmethod
    def notify_directory_results(stats: dict, rules: OrganizeRules,
                                 source_name: str = "", chat_id: str = "") -> None:
        """目录刮削只发一条汇总；人工候选继续使用独立可更新按钮卡。"""
        context = normalize_notification_context(stats.get("notification_context"))
        if context:
            chat_id = context["chat_id"]
            if not context["notify_enabled"] or not context["topic_enabled"]:
                return
        if not rules.notify_enabled or not rules.library_notify:
            return
        try:
            from app.modules.telegram_organize_lifecycle import (
                build_organize_confirmation_rollup,
                publish_organize_lifecycle,
            )
            from app.notifier import safe_int

            task_id = str(
                stats.get("task_id") or stats.get("operation_token") or ""
            ).strip() or f"directory-{time.time_ns()}"
            # 目录刮削的首次汇总与随后 STRM 状态必须复用同一个线程。
            # 写回 stats 后，trigger_post_actions() 会继续更新同一事务线程。
            stats["task_id"] = task_id
            if context and not chat_id:
                Organizer._schedule_agent_recognition_reviews(stats, rules, source_name=source_name)
                return
            groups, notification_stats = Organizer._notification_projection(stats)
            unsafe_partial = bool(
                stats.get("failed")
                or stats.get("scan_errors")
                or stats.get("protected_staging_dirs")
                or stats.get("replacement_cleanup_failed")
                or stats.get("empty_dir_cleanup_failed")
                or stats.get("source_dir_cleanup_failed")
                or stats.get("audit_failures")
            )
            waiting_for_strm = bool(
                rules.link_strm
                and not stats.get("stopped")
                and safe_int(stats.get("moved"), 0, minimum=0)
                and (not unsafe_partial or stats.get("strm_changes"))
            )
            Organizer._deliver_task_confirmation_groups(
                groups, rules, source_name=source_name, chat_id=chat_id,
                organize_task_id=task_id,
                organize_rollup=build_organize_confirmation_rollup(notification_stats),
                publish_parent=lambda: bool(publish_organize_lifecycle(
                    task_id, notification_stats, source_name=source_name or "目录刮削",
                    chat_id=chat_id, topic_enabled=True,
                    strm_status=(
                        "等待后处理" if waiting_for_strm
                        else "未启用或无变更" if rules.link_strm
                        else "未启用"
                    ),
                    media_refresh="等待 STRM 完成" if waiting_for_strm else "未触发",
                )),
            )
        except Exception as exc:
            logger.warning("整理目录通知失败 type=%s", type(exc).__name__)

    @staticmethod
    def notify_task_results(stats: dict, rules: OrganizeRules,
                            source_name: str = "", chat_id: str = "") -> bool:
        """发送一条可被 STRM 终态继续更新的整理事务消息，并独立保留候选卡。"""
        if not rules.notify_enabled or not rules.library_notify:
            return False
        try:
            from app.modules.telegram_organize_lifecycle import (
                build_organize_confirmation_rollup,
                publish_organize_lifecycle,
            )
            from app.notifier import notification_target_chat_id

            task_id = str(stats.get("task_id") or "").strip()
            if not task_id:
                logger.error("整理任务汇总缺少 task_id，已拒绝创建不可追踪通知线程")
                return False
            context = normalize_notification_context(stats.get("notification_context"))
            chat_id = context["chat_id"] if context else notification_target_chat_id(chat_id)
            if not chat_id:
                Organizer._schedule_agent_recognition_reviews(stats, rules, source_name=source_name)
                return False
            downstream = organize_handoff_downstream(stats, required=False)
            groups, notification_stats = Organizer._notification_projection(stats)
            return Organizer._deliver_task_confirmation_groups(
                groups,
                rules,
                source_name=source_name,
                chat_id=chat_id,
                organize_task_id=task_id,
                organize_rollup=build_organize_confirmation_rollup(notification_stats),
                publish_parent=lambda: bool(publish_organize_lifecycle(
                    task_id, notification_stats, source_name=source_name,
                    chat_id=chat_id, topic_enabled=True,
                    strm_status=downstream["strm"], media_refresh=downstream["media_refresh"],
                )),
            )
        except Exception as exc:
            logger.warning("整理任务汇总通知失败 type=%s", type(exc).__name__)
            return False

    @staticmethod
    def _notification_projection(stats: dict) -> tuple[list[dict], dict]:
        """统一生成汇总与候选卡使用的可操作确认统计。"""
        groups, actionable_count = Organizer._validated_task_confirmation_groups(
            stats
        )
        candidate_group_count = sum(
            1 for group in groups if list(group.get("candidates") or [])
        )
        return groups, {
            **stats,
            "notification_actionable_confirmation_files": actionable_count,
            "notification_actionable_confirmation_groups": len(groups),
            "notification_candidate_confirmation_groups": candidate_group_count,
            "notification_skip_confirmation_groups": (
                len(groups) - candidate_group_count
            ),
        }

    @staticmethod
    def _validated_task_confirmation_groups(
        stats: dict,
    ) -> tuple[list[dict], int]:
        """校验确认快照，避免生成无法安全重跑的 Telegram 操作按钮。"""
        raw_groups = [
            item for item in (stats.get("confirmation_groups") or [])
            if isinstance(item, dict)
        ]
        groups: list[dict] = []
        actionable_file_keys: set[str] = set()
        for group_index, group in enumerate(raw_groups):
            def valid_candidate(item: object) -> bool:
                if not isinstance(item, dict):
                    return False
                provider = str(item.get("provider") or "").strip().lower()
                tmdb_id = str(item.get("tmdb_id") or "").strip()
                external_id = str(item.get("external_id") or tmdb_id).strip()
                if not provider and tmdb_id:
                    provider = "tmdb"
                media_type = str(item.get("media_type") or "").strip().lower()
                if provider == "tmdb":
                    return bool(tmdb_id and media_type in {"movie", "tv"})
                if provider in {"metatube", "clean_title"}:
                    return bool(external_id and media_type == "movie")
                return False

            valid_candidates = [
                dict(item) for item in (group.get("candidates") or [])
                if valid_candidate(item)
            ]
            raw_files = list(group.get("files") or [])
            raw_companions = list(group.get("companions") or [])
            source_parent_id = str(group.get("source_parent_id") or "0")

            def valid_snapshot(item: object, *, require_scope: bool) -> bool:
                if not isinstance(item, dict):
                    return False
                if not str(item.get("file_id") or "").strip():
                    return False
                if not str(item.get("name") or "").strip():
                    return False
                parent_id = str(item.get("parent_id") or "0")
                if require_scope and parent_id != source_parent_id:
                    return False
                try:
                    return int(item.get("size") or 0) >= 0
                except (TypeError, ValueError):
                    return False

            valid_files = [
                dict(item) for item in raw_files
                if valid_snapshot(item, require_scope=True)
            ]
            valid_companions = [
                dict(item) for item in raw_companions
                if valid_snapshot(item, require_scope=False)
            ]
            if (
                not valid_files
                or len(valid_files) != len(raw_files)
                or len(valid_companions) != len(raw_companions)
            ):
                continue
            groups.append({
                **group,
                "files": valid_files,
                "companions": valid_companions,
                "candidates": valid_candidates,
            })
            for file_index, file in enumerate(valid_files):
                file_id = str(file.get("file_id") or "").strip()
                actionable_file_keys.add(
                    f"id:{file_id}"
                    if file_id else f"row:{group_index}:{file_index}"
                )
        return groups, len(actionable_file_keys)

    @staticmethod
    def _deliver_task_confirmation_groups(
        groups: list[dict],
        rules: OrganizeRules,
        *,
        source_name: str = "",
        chat_id: str = "",
        organize_task_id: str = "",
        organize_rollup: dict | None = None,
        download_request_ids: list[int] | None = None,
        publish_parent: Callable[[], bool] | None = None,
    ) -> bool:
        """先保存待确认组及任务身份，再发布父汇总和独立确认消息。"""
        from app.modules.organize_confirmations import (
            confirmation_event,
            create_confirmation_actions,
            publish_confirmation_event,
        )

        batch_id = ""
        batch_tokens: list[str] = []
        confirmation_events = []
        if len(groups) >= 2:
            from uuid import uuid4

            batch_id = uuid4().hex
        confirmation_failures = 0
        for index, group in enumerate(groups, start=1):
            group_source = str(group.get("source_name") or source_name)
            scope = str(group.get("directory") or "/")
            if group_source and scope != "/":
                scope = f"{group_source}/{scope}"
            elif group_source:
                scope = group_source
            try:
                confirmation_group = dict(group)
                if organize_task_id:
                    confirmation_group["organize_task_id"] = organize_task_id
                if isinstance(organize_rollup, dict):
                    confirmation_group["organize_rollup"] = dict(organize_rollup)
                if download_request_ids:
                    confirmation_group["download_request_ids"] = list(download_request_ids)
                if batch_id:
                    confirmation_group["_confirmation_batch"] = batch_id
                    actions = create_confirmation_actions(
                        confirmation_group, rules, source_name=group_source,
                        chat_id=chat_id, review_ready=False,
                    )
                    if not actions:
                        raise ValueError("确认组没有可用操作")
                    batch_tokens.append(actions[0].callback_data.split(":", 2)[1])
                    continue
                confirmation_events.append(confirmation_event(
                    f"⚠️ 待确认媒体 {index}/{len(groups)}",
                    {
                        "媒体": str(confirmation_group.get("identity") or "待确认媒体"),
                        "剧集": Organizer._confirmation_scope_summary(confirmation_group),
                        "来源": scope,
                    },
                    confirmation_group,
                    rules,
                    source_name=group_source,
                    chat_id=chat_id,
                ))
            except Exception as exc:
                confirmation_failures += 1
                logger.warning(
                    "保存整理待确认组失败 index=%s type=%s",
                    index,
                    type(exc).__name__,
                )

        parent_sent = publish_parent is None
        if publish_parent is not None and not confirmation_failures:
            try:
                parent_sent = publish_parent()
            except Exception as exc:
                logger.warning("整理任务汇总通知失败 type=%s", type(exc).__name__)
        for event in confirmation_events:
            try:
                delivered = publish_confirmation_event(event, chat_id=chat_id)
            except Exception as exc:
                delivered = False
                logger.warning("整理待确认卡发送失败 type=%s", type(exc).__name__)
            if not delivered:
                confirmation_failures += 1
        if batch_tokens:
            from app.modules.telegram_confirmation_batch import publish_batch_summary

            try:
                delivered = publish_batch_summary(
                    batch_id, chat_id=chat_id, deliver_now=True,
                )
                if delivered:
                    from app.agent import feature_gate

                    if feature_gate.recognition_review_enabled():
                        from app.modules.organize_confirmation_batches import MAX_SELECTION
                        from app.modules.organize_confirmations import wake_recognition_review_dispatcher
                        from app.repositories.organize_confirmations import activate_organize_confirmation_reviews

                        if len(batch_tokens) <= MAX_SELECTION and activate_organize_confirmation_reviews(batch_tokens):
                            wake_recognition_review_dispatcher()
                else:
                    confirmation_failures += 1
            except Exception as exc:
                confirmation_failures += 1
                logger.warning(
                    "整理确认批次摘要发布失败 type=%s", type(exc).__name__,
                )
        if confirmation_failures:
            logger.warning(
                "整理待确认卡未被通知中心接纳 count=%s；候选仍保留在 Web 待确认队列",
                confirmation_failures,
            )
        return parent_sent and confirmation_failures == 0

    @staticmethod
    def notify_task_confirmations(
        stats: dict,
        rules: OrganizeRules,
        source_name: str = "",
        chat_id: str = "",
    ) -> bool:
        """只发送待确认候选卡，不重复发送任务汇总或媒体入库卡。"""
        if not rules.notify_enabled or not rules.library_notify:
            return False
        try:
            groups, _actionable_count = (
                Organizer._validated_task_confirmation_groups(stats)
            )
            return Organizer._deliver_task_confirmation_groups(
                groups,
                rules,
                source_name=source_name,
                chat_id=chat_id,
                organize_task_id=str(stats.get("task_id") or ""),
                download_request_ids=list(stats.get("download_request_ids") or []),
            )
        except Exception as exc:
            logger.warning("整理待确认通知失败 type=%s", type(exc).__name__)
            return False

    @staticmethod
    def _publish_or_update_task_summary(stats: dict, rules: OrganizeRules,
                       source_name: str = "", chat_id: str = "") -> None:
        """发布或原位更新整理汇总；候选卡由独立通知步骤负责。"""
        context = normalize_notification_context(stats.get("notification_context"))
        if context:
            chat_id = context["chat_id"]
            if not chat_id or not context["notify_enabled"] or not context["topic_enabled"]:
                return
        if not rules.notify_enabled or not rules.library_notify:
            return
        try:
            from app.modules.telegram_organize_lifecycle import (
                publish_organize_lifecycle,
                update_organize_lifecycle_downstream,
            )

            task_id = str(stats.get("task_id") or "").strip()
            if not task_id:
                task_id = f"adhoc-{time.time_ns()}"
                stats["task_id"] = task_id
            downstream = organize_handoff_downstream(stats, required=False)
            updated = update_organize_lifecycle_downstream(
                task_id,
                chat_id=chat_id,
                strm_status=downstream["strm"],
                media_refresh=downstream["media_refresh"],
                error=downstream["error"],
                topic_enabled=rules.notify_enabled and rules.library_notify,
            )
            if updated.status != "missing_thread":
                return
            _groups, notification_stats = Organizer._notification_projection(stats)
            publish_organize_lifecycle(
                task_id, notification_stats, source_name=source_name, chat_id=chat_id,
                topic_enabled=rules.notify_enabled and rules.library_notify,
                strm_status=downstream["strm"], media_refresh=downstream["media_refresh"],
            )
        except Exception as exc:
            logger.warning("整理通知失败 type=%s", type(exc).__name__)

    @staticmethod
    def _confirmation_scope_summary(group: dict) -> str:
        from app.notifier import _format_episode_range, safe_int

        files = [
            item for item in (group.get("files") or []) if isinstance(item, dict)
        ]
        video_count = f"共 {len(files)} 个视频"
        if (group.get("rules") or {}).get("nsfw_exclusive") or any(
            str(candidate.get("provider") or "").strip().lower() in {"metatube", "clean_title"}
            for candidate in (group.get("candidates") or []) if isinstance(candidate, dict)
        ):
            return video_count
        episodes_by_season: dict[int, set[int]] = {}
        for item in files:
            season = safe_int(item.get("season"), -1)
            episode = safe_int(item.get("episode"), -1)
            if season >= 0 or episode >= 0:
                episodes = episodes_by_season.setdefault(max(-1, season), set())
                if episode >= 0:
                    episodes.add(episode)
        seasons = sorted(episodes_by_season, key=lambda season: (season < 0, season))
        parts: list[str] = []
        for season in seasons[:3]:
            if season >= 0:
                parts.append("特别篇" if season == 0 else f"第 {season} 季")
            elif len(seasons) > 1:
                parts.append("未标季")
            episodes = episodes_by_season[season]
            ranges = ["E00"] if 0 in episodes else []
            compact = _format_episode_range(tuple(episodes)).replace("-", "–")
            if compact:
                ranges.extend(compact.split("、"))
            if ranges:
                parts.append("、".join(ranges[:3]) + (" 等" if len(ranges) > 3 else ""))
        if len(seasons) > 3:
            parts.append("其余季集省略")
        parts.append(video_count)
        return " · ".join(parts)

    @staticmethod
    def _append_reason(container: dict, key: str, reason: object, *, limit: int = 20) -> None:
        text = str(reason or "").strip()
        if not text:
            return
        reasons = container.setdefault(key, [])
        if not isinstance(reasons, list):
            return
        if text not in reasons and len(reasons) < limit:
            reasons.append(text)

    @staticmethod
    def _confirmation_summary(match: MatchResult) -> str:
        reason = (match.error or "TMDB 匹配结果需人工确认").strip()
        if match.tmdb_id and match.title:
            year = f" ({match.year})" if match.year else ""
            return (
                f"{reason}；最佳候选：{match.title}{year} · "
                f"TMDB {match.tmdb_id} · {match.confidence:.0%}"
            )
        return reason

    @staticmethod
    def _cacheable_directory_match(
        match: MatchResult | None,
        *,
        automatic_threshold: float = 0.9,
        automatic_preset: str = "balanced",
    ) -> bool:
        if match is None or bool(getattr(match, "need_confirm", False)):
            return False
        if not bool(getattr(match, "directory_identity_cache_eligible", False)):
            return False
        if bool(getattr(match, "locked", False)):
            return False
        if getattr(match, "regex_rule_id", None) is not None:
            return False
        matched_by = str(getattr(match, "matched_by", "") or "")
        if matched_by in {"lock", "regex_rule", "tmdb_id"}:
            return False
        if matched_by.endswith("_hint") or matched_by.startswith("ai_"):
            return False
        if str(getattr(match, "provider", "") or "").strip().lower() == "metatube":
            return False
        # 低于全局阈值的强证据绑定到单个源文件及其季集位置，不能跨文件复用。
        # 即使运行时配置已经变化或 proof 已过期，只要存在该类元数据就按
        # 不可缓存处理，防止旧证明从“单文件例外”升级成目录级身份。
        metadata = dict(getattr(match, "metadata", None) or {})
        if metadata.get("alias_position_resolution") or isinstance(metadata.get("verified_automatic_identity_proof"), dict):
            return False
        if verified_automatic_identity_proof(
            match,
            global_threshold=automatic_threshold,
            preset=automatic_preset,
        ) is not None:
            return False
        return bool(
            str(getattr(match, "tmdb_id", "") or "").strip()
            or list(getattr(match, "candidates", None) or [])
        )

    @classmethod
    def _trusted_directory_tv_identity(
        cls,
        match: MatchResult | None,
        *,
        threshold: float = 0.9,
        automatic_preset: str = "balanced",
    ) -> str:
        """返回可在同一物理目录内复用的严格 TV/TMDB 身份。"""
        if match is None or not cls._cacheable_directory_match(
            match,
            automatic_threshold=threshold,
            automatic_preset=automatic_preset,
        ):
            return ""
        if str(getattr(match, "provider", "") or "").strip().lower() != "tmdb":
            return ""
        if str(getattr(match, "media_type", "") or "").strip().lower() != "tv":
            return ""
        if str(getattr(match, "status", "") or "").strip().lower() != "matched":
            return ""
        if float(getattr(match, "confidence", 0.0) or 0.0) < float(threshold):
            return ""
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        if not tmdb_id or (external_id and external_id != tmdb_id):
            return ""
        return tmdb_id

    @classmethod
    def _trusted_same_scan_special_donor(
        cls,
        match: MatchResult | None,
        *,
        threshold: float = 0.9,
        automatic_preset: str = "balanced",
    ) -> str:
        """返回仅供同包特典复用的、已完成集级终检的 TV 身份。"""
        trusted = cls._trusted_directory_tv_identity(
            match, threshold=threshold, automatic_preset=automatic_preset
        )
        if trusted:
            return trusted
        if (
            match is None
            or bool(getattr(match, "need_confirm", False))
            or bool(getattr(match, "locked", False))
            or getattr(match, "regex_rule_id", None) is not None
            or str(getattr(match, "matched_by", "") or "").strip().lower()
            != "search"
            or str(getattr(match, "provider", "") or "").strip().lower()
            != "tmdb"
            or str(getattr(match, "media_type", "") or "").strip().lower()
            != "tv"
            or str(getattr(match, "status", "") or "").strip().lower()
            != "matched"
            or float(getattr(match, "confidence", 0.0) or 0.0) < float(threshold)
        ):
            return ""
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        if not tmdb_id or (external_id and external_id != tmdb_id):
            return ""
        final_validation = dict(
            (getattr(match, "metadata", None) or {}).get(
                "final_position_validation"
            ) or {}
        )
        if not (
            final_validation.get("required")
            and final_validation.get("passed")
            and str(final_validation.get("reason") or "") == "episode_verified"
        ):
            return ""
        return tmdb_id

    @staticmethod
    def _special_match_can_bind_identity(
        match: MatchResult | None,
        donor_tmdb_id: str,
        *,
        allow_path_no_result: bool = False,
        allow_path_title_fragment: bool = False,
    ) -> bool:
        """校验特殊内容可否复用同包、同 TMDB 的可信作品身份。

        特典文件常使用 ``01.mkv``、``menu.mkv`` 等弱标题，或带有不属于
        TMDB 正片季的本地编号。只允许可解释的拦截继续绑定：标题仅部分
        命中、季集位置不存在/越界；明确特典子目录还可接受“同 ID 但缺少
        作品标题特征词”，或在同包只有唯一可信身份时接受完全无搜索结果。
        其它歧义仍失败关闭。
        """
        if match is None or not bool(getattr(match, "need_confirm", False)):
            return False
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        if not tmdb_id:
            return (
                allow_path_no_result
                and not external_id
                and not list(getattr(match, "candidates", None) or [])
                and str(getattr(match, "status", "") or "").strip().lower()
                == "no_result"
                and str(getattr(match, "error", "") or "").strip()
                == "TMDB 无搜索结果"
            )
        if str(getattr(match, "provider", "") or "").strip().lower() != "tmdb":
            return False
        if str(getattr(match, "media_type", "") or "").strip().lower() != "tv":
            return False
        if str(getattr(match, "status", "") or "").strip().lower() != "low_confidence":
            return False
        if float(getattr(match, "confidence", 0.0) or 0.0) < 0.82:
            return False
        if tmdb_id != donor_tmdb_id or (external_id and external_id != donor_tmdb_id):
            return False
        error = str(getattr(match, "error", "") or "")
        rejected = {
            str(reason or "").strip()
            for reason in (getattr(match, "rejected_constraints", None) or [])
            if str(reason or "").strip()
        }
        allowed_constraints = {
            "tmdb_position_season_not_found",
            "tmdb_position_episode_out_of_range",
        }
        if allow_path_title_fragment:
            allowed_constraints.add("distinctive_title_tokens_missing")
        if rejected:
            return rejected <= allowed_constraints
        return "候选仅命中部分标题" in error

    @staticmethod
    def _physical_source_root(item: ScannedVideo) -> str:
        """返回 source 下用于隔离作品身份的第一层物理目录。"""
        relative_parts = [
            part.strip()
            for part in re.split(r"[\\/]+", (item.relative_dir or ""))
            if part.strip()
        ]
        if relative_parts and not is_special_directory_name(relative_parts[0]):
            return relative_parts[0].casefold()
        return "__root__"

    @staticmethod
    def _identity_only_directory_match(match: MatchResult) -> MatchResult:
        """复制目录身份并清除只属于原始文件的季集/证明状态。"""
        cloned = copy.deepcopy(match)
        cloned.need_confirm = False
        cloned.status = "matched"
        cloned.error = ""
        cloned.season_override = None
        cloned.effective_season = None
        cloned.effective_episode = None
        cloned.recognition_filename = ""
        cloned.recognition_parent_path = ""
        cloned.preprocess_rules = []
        cloned.preprocess_evaluated = False
        metadata = dict(getattr(cloned, "metadata", None) or {})
        for key in (
            "episode_mapping",
            "final_position_validation",
            "position_validation",
            "source_position",
            "target_position",
            "target_season_year_evidence",
            "verified_automatic_identity_proof",
            "verified_automatic_identity_proof_accepted",
            _DIRECTORY_PACKAGE_IDENTITY_ACCEPTED_KEY,
            _DIRECTORY_IDENTITY_ATTESTATION_ACCEPTED_KEY,
        ):
            metadata.pop(key, None)
        cloned.metadata = metadata
        return cloned

    @staticmethod
    def _identity_neutral_work_match(match: MatchResult) -> MatchResult:
        """复制精确搜索结果，但移除只能绑定首个识别位置的证明。

        工作缓存只减少相同查询的 TMDB 搜索次数，不能把 E01 的位置证明传播
        到 E02/E03。目录内身份复用由独立 attestation 完成，并且每个文件仍需
        重新解析位置、执行映射并通过最终 TMDB 季集门禁。
        """
        cloned = copy.deepcopy(match)
        cloned.season_override = None
        cloned.effective_season = None
        cloned.effective_episode = None
        metadata = dict(getattr(cloned, "metadata", None) or {})
        for key in (
            "episode_mapping",
            "final_position_validation",
            "position_validation",
            "source_position",
            "target_position",
            "target_season_year_evidence",
            "verified_automatic_identity_proof",
            "verified_automatic_identity_proof_accepted",
            _DIRECTORY_PACKAGE_IDENTITY_ACCEPTED_KEY,
            _DIRECTORY_IDENTITY_ATTESTATION_ACCEPTED_KEY,
        ):
            metadata.pop(key, None)
        cloned.metadata = metadata
        return cloned

    @classmethod
    def _task_identity_neutral_match(cls, match: MatchResult) -> MatchResult:
        """生成可跨媒体组共享的作品身份结果。

        组内 ``recognition_work_cache`` 仍保留原始识别上下文，以维持目录包
        证明与逐集范围校验的既有语义；任务级缓存跨越不同目录，只能共享作品
        身份，因此额外清除首个文件携带的 ``RecognitionResult.context``。命中
        时会使用当前文件的预处理输入重新构造上下文。
        """
        cloned = cls._identity_neutral_work_match(match)
        if hasattr(cloned, "context"):
            setattr(cloned, "context", None)
        return cloned

    @staticmethod
    def _accepted_directory_identity_attestation(
        match: MatchResult | None,
    ) -> dict[str, Any] | None:
        """从已逐文件验真的自动证明中提取仅限本次目录的作品身份。"""
        if match is None:
            return None
        metadata = getattr(match, "metadata", None)
        accepted = metadata.get("verified_automatic_identity_proof_accepted") \
            if isinstance(metadata, dict) else None
        if not isinstance(accepted, dict):
            return None
        validation = accepted.get("position_validation")
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        if (
            not tmdb_id
            or Organizer._match_provider(match) != "tmdb"
            or str(getattr(match, "media_type", "") or "").strip().lower() != "tv"
            or str(accepted.get("tmdb_id") or "").strip() != tmdb_id
            or (external_id and external_id != tmdb_id)
            or not isinstance(validation, dict)
            or not validation.get("required")
            or not validation.get("passed")
            or str(validation.get("reason") or "") != "episode_verified"
        ):
            return None
        return {
            "version": _DIRECTORY_IDENTITY_ATTESTATION_VERSION,
            "kind": "same_scan_tmdb_tv_identity",
            "provider": "tmdb",
            "tmdb_id": tmdb_id,
            "media_type": "tv",
        }

    @staticmethod
    def _directory_title_anchor_score(anchor: str, candidates: list[str]) -> float:
        """返回目录/文件标题对候选标题的保守相似度。

        短英文标题（如 ``Boruto``）常只是完整原名的前缀；这种至少 6 个
        字符的边界内包含关系可作为强锚点。中文译名则使用字符序列相似度，
        但只作为第二锚点，不能单独触发自动整理。
        """
        normalized_anchor = _normalize_media_identity(anchor)
        if not normalized_anchor:
            return 0.0
        best = 0.0
        for candidate in candidates:
            normalized_candidate = _normalize_media_identity(candidate)
            if not normalized_candidate:
                continue
            if normalized_anchor == normalized_candidate:
                return 1.0
            shorter, longer = sorted(
                (normalized_anchor, normalized_candidate), key=len
            )
            if len(shorter) >= 6 and shorter in longer:
                best = max(best, 0.82)
            best = max(
                best,
                SequenceMatcher(
                    None, normalized_anchor, normalized_candidate
                ).ratio(),
            )
        return float(round(best, 3))

    @classmethod
    def _build_directory_package_identity_proof(
        cls,
        match: MatchResult | None,
        evidence: DirectoryEpisodeEvidence | None,
        member_count: int,
        *,
        automatic_threshold: float = 0.9,
        automatic_preset: str = "balanced",
    ) -> dict[str, Any] | None:
        """为完整连续剧集包构建低于全局阈值的目录身份凭证。

        该凭证只证明“整包属于哪个 TMDB 剧集”，绝不证明任一文件的季集
        位置。每个文件仍必须经过 episode mapping 与最终 TMDB 位置校验。
        """
        if match is None or evidence is None:
            return None
        if (
            not evidence.contiguous
            or evidence.range_start != 1
            or evidence.episode_count < _DIRECTORY_PACKAGE_IDENTITY_MIN_EPISODES
            or (member_count or 0) != evidence.episode_count
            or evidence.range_end - evidence.range_start + 1
            != evidence.episode_count
        ):
            return None
        if (
            bool(getattr(match, "need_confirm", False))
            or bool(getattr(match, "locked", False))
            or getattr(match, "regex_rule_id", None) is not None
            or str(getattr(match, "status", "") or "").strip().lower()
            != "matched"
            or str(getattr(match, "matched_by", "") or "").strip().lower()
            != "search"
            or str(getattr(match, "provider", "") or "").strip().lower()
            != "tmdb"
            or str(getattr(match, "media_type", "") or "").strip().lower()
            != "tv"
        ):
            return None
        confidence = float(getattr(match, "confidence", 0.0) or 0.0)
        if not (
            _DIRECTORY_PACKAGE_IDENTITY_MIN_CONFIDENCE
            <= confidence
            < min(float(automatic_threshold), 0.9)
        ):
            return None
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        if not tmdb_id or external_id != tmdb_id:
            return None
        if list(getattr(match, "rejected_constraints", None) or []):
            return None
        if dict(getattr(match, "ai_diagnostic", None) or {}):
            return None
        threshold_decision = getattr(match, "threshold_decision", None)
        if not isinstance(threshold_decision, dict) or not bool(
            threshold_decision.get("passed")
        ):
            return None

        candidates = list(getattr(match, "candidates", None) or [])
        if len(candidates) != 1:
            return None
        candidate = candidates[0]
        candidate_tmdb_id = str(
            getattr(candidate, "tmdb_id", "")
            or getattr(candidate, "external_id", "")
            or ""
        ).strip()
        if (
            candidate_tmdb_id != tmdb_id
            or str(getattr(candidate, "provider", "tmdb") or "tmdb")
            .strip().lower() != "tmdb"
            or str(getattr(candidate, "media_type", "") or "").strip().lower()
            != "tv"
        ):
            return None
        breakdown = getattr(candidate, "score_breakdown", None)
        if breakdown is None or list(
            getattr(breakdown, "rejected_constraints", None) or []
        ):
            return None
        breakdown_score = max(
            float(getattr(breakdown, "title_score", 0.0) or 0.0),
            float(getattr(breakdown, "original_title_score", 0.0) or 0.0),
            float(getattr(breakdown, "alias_score", 0.0) or 0.0),
        )
        if breakdown_score < _DIRECTORY_PACKAGE_IDENTITY_MIN_BREAKDOWN_SCORE:
            return None

        context = getattr(match, "context", None)
        if context is None or str(
            getattr(context, "media_type", "") or ""
        ).strip().lower() != "tv":
            return None
        filename_anchor = str(
            getattr(context, "filename_title", "")
            or getattr(context, "normalized_title", "")
            or ""
        ).strip()
        folder_anchor = str(getattr(context, "folder_title", "") or "").strip()
        if (
            not filename_anchor
            or not folder_anchor
            or _normalize_media_identity(filename_anchor)
            == _normalize_media_identity(folder_anchor)
        ):
            return None
        candidate_titles = list(dict.fromkeys(
            str(value).strip()
            for value in (
                getattr(candidate, "title", ""),
                getattr(candidate, "original_title", ""),
                *(getattr(candidate, "aliases", None) or []),
                getattr(breakdown, "matched_title", ""),
                getattr(match, "title", ""),
            )
            if str(value).strip()
        ))
        filename_score = cls._directory_title_anchor_score(
            filename_anchor, candidate_titles
        )
        folder_score = cls._directory_title_anchor_score(
            folder_anchor, candidate_titles
        )
        if (
            filename_score < _DIRECTORY_PACKAGE_IDENTITY_MIN_FILE_ANCHOR_SCORE
            or folder_score < _DIRECTORY_PACKAGE_IDENTITY_MIN_FOLDER_ANCHOR_SCORE
        ):
            return None
        return {
            "version": _DIRECTORY_PACKAGE_IDENTITY_PROOF_VERSION,
            "tmdb_id": tmdb_id,
            "external_id": external_id,
            "confidence": round(confidence, 3),
            "automatic_match_preset": normalize_automatic_match_preset(
                automatic_preset
            ),
            "global_threshold": round(float(automatic_threshold), 3),
            "candidate_count": 1,
            "breakdown_score": round(breakdown_score, 3),
            "filename_anchor": filename_anchor,
            "filename_anchor_score": filename_score,
            "folder_anchor": folder_anchor,
            "folder_anchor_score": folder_score,
            "directory_key": evidence.directory_key,
            "source_season": evidence.source_season,
            "range_start": evidence.range_start,
            "range_end": evidence.range_end,
            "episode_count": evidence.episode_count,
            "member_count": member_count,
        }

    @classmethod
    def _directory_package_identity_proof(
        cls,
        match: MatchResult | None,
        evidence: DirectoryEpisodeEvidence | None,
        member_count: int,
        *,
        automatic_threshold: float = 0.9,
        automatic_preset: str = "balanced",
    ) -> dict[str, Any] | None:
        """复核 match 内已有的目录身份凭证是否仍匹配当前连续包。

        不只比对范围与 ID，而是重新执行构建时的全部强度条件。这样即使
        metadata 来自陈旧缓存或外部输入，也不能绕过单候选、双标题锚点、
        置信度区间、TMDB provider 与无 AI/约束拒绝等门禁。
        """
        if match is None or evidence is None:
            return None
        metadata = getattr(match, "metadata", None)
        proof = metadata.get(_DIRECTORY_PACKAGE_IDENTITY_PROOF_KEY) \
            if isinstance(metadata, dict) else None
        if not isinstance(proof, dict):
            return None
        rebuilt = cls._build_directory_package_identity_proof(
            match,
            evidence,
            member_count,
            automatic_threshold=automatic_threshold,
            automatic_preset=automatic_preset,
        )
        if rebuilt is None or proof != rebuilt:
            return None
        return proof

    @staticmethod
    def _accepted_directory_package_identity_proof(
        match: MatchResult | None,
    ) -> dict[str, Any] | None:
        if match is None:
            return None
        metadata = getattr(match, "metadata", None)
        if not isinstance(metadata, dict):
            return None
        proof = metadata.get(_DIRECTORY_PACKAGE_IDENTITY_PROOF_KEY)
        accepted = metadata.get(_DIRECTORY_PACKAGE_IDENTITY_ACCEPTED_KEY)
        if not isinstance(proof, dict) or not isinstance(accepted, dict):
            return None
        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        if (
            not tmdb_id
            or str(proof.get("tmdb_id") or "").strip() != tmdb_id
            or str(accepted.get("tmdb_id") or "").strip() != tmdb_id
        ):
            return None
        validation = accepted.get("position_validation")
        if not isinstance(validation, dict) or not (
            validation.get("required")
            and validation.get("passed")
            and str(validation.get("reason") or "") == "episode_verified"
        ):
            return None
        return proof

    def _directory_identity_cache_key(
        self,
        item: ScannedVideo,
        rules: OrganizeRules,
        *,
        parent_path_override: str | None = None,
    ) -> tuple[str, str, str, int | None, bool] | None:
        """为同一物理目录中的连续剧文件生成保守的身份复用键。"""
        if not isinstance(self.scraper, TMDBScraper) or item.special or rules.nsfw_enabled:
            return None
        filename = (item.file.name or "")
        parent_path = (
            item.relative_dir if parent_path_override is None else parent_path_override
        )
        if _has_explicit_tmdb_marker(f"{filename} {parent_path}"):
            return None
        try:
            processed = self.scraper.prepare_recognition(filename, parent_path)
            context = extract_recognition_context(processed.filename, processed.parent_path)
        except Exception:
            return None
        title = _normalize_media_identity(context.normalized_title)
        if (
            context.media_type != "tv"
            or context.episode is None
            or not title
            or title.isdigit()
            or len(title) < 3
        ):
            return None
        if self._has_user_tv_identity_rule(filename, parent_path):
            return None
        # 动画标记和源季号可以排除同名作品，不能从先处理的另一集继承。
        original_context = extract_recognition_context(filename, parent_path)
        return (
            parent_path.casefold(),
            title,
            (context.filename_year or context.folder_year or ""),
            context.season,
            bool(_explicit_animation_source_marker(original_context)
                 or _explicit_animation_source_marker(context)),
        )

    def _has_user_tv_identity_rule(self, filename: str, parent_path: str) -> bool:
        """显式人工锁和强制规则可能按单个文件生效，复用身份前按原名检查。"""
        lock_getter = getattr(self.scraper, "_get_lock", None)
        try:
            from app.modules.tmdb_regex_rules import find_tmdb_regex_match

            return bool(
                (callable(lock_getter) and lock_getter(filename, parent_path, media_type_hint="tv"))
                or find_tmdb_regex_match(filename, parent_path, "tv")
            )
        except Exception:
            return True

    def _recognition_work_cache_key(
        self,
        *,
        recognition_name: str,
        parent_path: str,
        media_type_hint: str,
        rules: OrganizeRules,
        automatic: bool,
        trusted_match_override: MatchResult | None,
    ) -> tuple[str, str, str, bool, str] | None:
        """返回一次整理任务内可安全复用的精确识别工作键。

        该缓存只复用完全相同的识别输入及其原始 MatchResult，不赋予目录级
        信任，也不绕过后续逐文件季集映射、TMDB 位置验证或人工确认门禁。
        """
        if (
            type(self.scraper) is not TMDBScraper
            or rules.nsfw_enabled
            or trusted_match_override is not None
        ):
            return None
        exact_name = (recognition_name or "").strip()
        exact_parent = (parent_path or "").strip()
        if not exact_name or _has_explicit_tmdb_marker(f"{exact_name} {exact_parent}"):
            return None
        return (
            exact_parent.casefold(),
            exact_name,
            (media_type_hint or "").strip().lower(),
            automatic,
            (rules.automatic_match_preset or "balanced").strip().lower(),
        )

    def _task_recognition_cache_key(
        self,
        *,
        recognition_name: str,
        parent_path: str,
        media_type_hint: str,
        rules: OrganizeRules,
        automatic: bool,
        trusted_match_override: MatchResult | None,
    ) -> tuple[str, str, int | None, bool, bool, str] | None:
        """生成跨媒体组可共享的严格 TV 作品身份键。

        仅对普通 TMDB、明确年份、明确剧集位置的输入开放。键不包含具体集号，
        但缓存值会移除位置证明；每个文件随后仍重新解析并执行 TMDB 季集校验。
        """
        if (
            type(self.scraper) is not TMDBScraper
            or rules.nsfw_enabled
            or trusted_match_override is not None
        ):
            return None
        exact_name = (recognition_name or "").strip()
        exact_parent = (parent_path or "").strip()
        if not exact_name or _has_explicit_tmdb_marker(f"{exact_name} {exact_parent}"):
            return None
        try:
            processed = self.scraper.prepare_recognition(exact_name, exact_parent)
            recognition_context = extract_recognition_context(
                processed.filename, processed.parent_path,
            )
        except Exception:
            return None
        media_type = (media_type_hint or recognition_context.media_type or "").strip().lower()
        title = _normalize_media_identity(recognition_context.normalized_title)
        year = (
            recognition_context.filename_year
            or recognition_context.folder_year
            or ""
        ).strip()
        if (
            media_type != "tv"
            or recognition_context.episode is None
            or not title
            or title.isdigit()
            or len(title) < 3
            or not re.fullmatch(r"(?:19|20)\d{2}", year)
        ):
            return None
        if self._has_user_tv_identity_rule(exact_name, exact_parent):
            return None
        original_context = extract_recognition_context(exact_name, exact_parent)
        return (
            title,
            year,
            recognition_context.season,
            bool(_explicit_animation_source_marker(recognition_context)
                 or _explicit_animation_source_marker(original_context)),
            automatic,
            (rules.automatic_match_preset or "balanced").strip().lower(),
        )

    @classmethod
    def _cacheable_task_recognition_match(
        cls, match: MatchResult | None, rules: OrganizeRules,
    ) -> bool:
        """只允许高置信普通 TMDB 搜索结果进入跨组短生命周期缓存。"""
        if (
            match is None
            or str(getattr(match, "matched_by", "") or "").strip().lower() != "search"
        ):
            return False
        threshold = automatic_match_policy(
            rules.automatic_match_preset
        ).threshold
        return bool(cls._trusted_directory_tv_identity(
            match,
            threshold=threshold,
            automatic_preset=rules.automatic_match_preset,
        ))

    def _special_position_overrides(
        self, candidates: list[ScannedVideo], *, source_root_name: str = "",
    ) -> dict[str, tuple[int, int]]:
        groups: dict[tuple[str, str], list[ScannedVideo]] = {}
        fixed_match = getattr(self._scraper, "fixed_match", None)
        selected_id = (
            fixed_match.tmdb_id if isinstance(fixed_match, MatchResult) and fixed_match.media_type == "tv" else ""
        )
        for item in candidates:
            if not item.special:
                continue
            physical_root = self._physical_source_root(item)
            if selected_id:
                # 单一已选作品的花絮可以使用独立名称，仍须与显式特典共享槽位。
                groups.setdefault((physical_root, f"tmdb:{selected_id}"), []).append(item)
                continue
            marker_id, marker_conflict = _resolve_explicit_tmdb_marker(item.file.name)
            if not marker_id and not marker_conflict:
                marker_id, marker_conflict = _resolve_explicit_tmdb_marker(
                    f"{source_root_name}/{item.recognition_parent_path}", nearest_first=True,
                )
            if marker_id:
                groups.setdefault((physical_root, f"tmdb:{marker_id}"), []).append(item)
                continue
            owner_hint = title_hint_from_path(
                item.recognition_parent_path, source_root_name
            )
            # source 根目录可能混放多个作品。小数集/OVA 文件若自身携带
            # 作品标题，必须优先以文件名标题隔离 S00 编号空间；否则两个
            # 独立作品的 ``1.5`` 会被错误连续编号为 E01/E02。
            filename_owner_hint = _special_filename_identity_hint(item.file.name)
            if physical_root == "__root__" and filename_owner_hint:
                owner_hint = filename_owner_hint
            # 同一作品的不同发布目录常只在 ``[01-10]`` / ``[01-12]``、
            # GB/BIG5 等批次标签上不同；先移除集数范围并复用标题清洗，
            # 让分散在这些兄弟目录中的 NCOP/NCED 共用一个 S00 编号空间。
            owner_identity = re.sub(
                r"[\[【(（]\s*(?:e?p?\s*)?\d{1,3}\s*[-~–—]\s*"
                r"\d{1,3}\s*[\]】)）]",
                " ",
                (owner_hint or ""),
                flags=re.IGNORECASE,
            )
            clean_title = getattr(self.scraper, "clean_title", None)
            if callable(clean_title):
                try:
                    owner_identity = str(clean_title(owner_identity) or owner_identity)
                except Exception as exc:
                    logger.debug("归属标题清洗失败，沿用原标题 type=%s", type(exc).__name__)
            # 用 source 下第一层物理树隔离互不相关的作品；若第一层本身就是
            # Extra/SPs 等特殊目录，则它仍归属于当前 source 根作品。这样既
            # 避免相同清洗标题跨树串号，又保留同作品 Extra/SPs 的连续编号。
            key = (
                physical_root,
                _normalize_media_identity(
                    owner_identity or item.recognition_parent_path or "/"
                ),
            )
            groups.setdefault(key, []).append(item)

        result: dict[str, tuple[int, int]] = {}
        for items in groups.values():
            ordered = sorted(
                items,
                key=lambda current: (
                    current.relative_dir.casefold(),
                    current.file.name.casefold(),
                    current.file.file_id,
                ),
            )
            # 小数集只在它们原有的排序槽位内按数值重排，既保证
            # 1.5/4.5/7.5 的稳定顺序，也不改变 NCOP/NCED 等既有行为。
            fractional_slots = [
                index
                for index, item in enumerate(ordered)
                if fractional_episode_position(item.file.name) is not None
            ]
            fractional_items = sorted(
                (ordered[index] for index in fractional_slots),
                key=lambda item: (
                    fractional_episode_position(item.file.name)
                    or (-1, Decimal(0)),
                    item.file.name.casefold(),
                    item.file.file_id,
                ),
            )
            for index, item in zip(fractional_slots, fractional_items):
                ordered[index] = item

            used: set[int] = set()
            reserved_ids: set[str] = set()
            # S00E## 与 SxxE00 是用户/发布名给出的绝对位置，必须先占位；
            # NCOP2/NCED1 仍按旧有顺序分配，避免把裸 NCOP 挤到 E02。
            for item in ordered:
                desired = fixed_special_media_position(item.file.name)
                if desired is None or desired <= 0:
                    continue
                used.add(desired)
                reserved_ids.add(item.file.file_id)
                result[item.file.file_id] = (0, desired)

            next_episode = 1
            for item in ordered:
                if item.file.file_id in reserved_ids:
                    continue
                desired: int | None = None
                if fractional_episode_position(item.file.name) is None:
                    desired = special_media_position(item.file.name)
                    if desired is None:
                        release_parse = self.scraper.parse_media(item.file.name)
                        desired = release_parse.source_episode
                        try:
                            desired = desired if desired is not None else None
                        except (TypeError, ValueError):
                            desired = None
                if desired is None or desired <= 0 or desired in used:
                    while next_episode in used:
                        next_episode += 1
                    desired = next_episode
                used.add(desired)
                next_episode = max(next_episode, desired + 1)
                result[item.file.file_id] = (0, desired)
        return result

    def _resolve_plan_match(
        self,
        file: GuangYaFile,
        rules: OrganizeRules,
        *,
        match_name: str,
        parent_path: str,
        recognition_media_type_hint: str,
        match_override: MatchResult | None,
        recognition_work_cache: dict[
            tuple[str, str, str, bool, str], MatchResult
        ] | None,
        recognition_work_cache_key: tuple[str, str, str, bool, str] | None,
        parsed_override: tuple[int | None, int | None] | None = None,
        task_runtime: OrganizeTaskRuntime | None = None,
        task_recognition_key: tuple[str, str, int | None, bool, bool, str] | None = None,
        stats: dict | None = None,
    ) -> MatchResult | None:
        """解析单文件身份，并只缓存与具体季集位置无关的确定性结果。"""
        match = copy.deepcopy(match_override) if match_override is not None else None
        if (
            match is None
            and recognition_work_cache is not None
            and recognition_work_cache_key is not None
        ):
            cached_work = recognition_work_cache.get(recognition_work_cache_key)
            if cached_work is not None:
                match = copy.deepcopy(cached_work)
        if match is not None and isinstance(self.scraper, TMDBScraper):
            try:
                processed = self.scraper.prepare_recognition(match_name, parent_path)
                match = self.scraper._attach_preprocess(match, processed)
            except Exception:
                match = None
        if (
            match is not None
            and rules.nsfw_exclusive
            and self._match_provider(match) not in {"metatube", "clean_title"}
        ):
            # 专用来源不能复用历史 TMDB 缓存、强制映射或其它普通影视结果。
            match = None
        # 小数集号只有在扫描阶段已生成确定性的 Season 00 位置，或用户
        # 明确指定了目标集号时才允许继续；无法建立稳定映射时仍失败关闭。
        fractional_position = has_fractional_episode_position(file.name)
        manual_fractional_override = bool(
            getattr(self.scraper, "manual_position_confirmed", False)
            and getattr(self.scraper, "episode_override", None) is not None
        )
        if fractional_position and parsed_override is None and not manual_fractional_override:
            match = MatchResult(
                media_type="tv",
                need_confirm=True,
                status="low_confidence",
                matched_by="fractional_episode",
                threshold=1.0,
                error="检测到小数集号但无法建立稳定的特别篇顺序，请手动指定目标集数",
            )
        if match is None and type(self.scraper) is TMDBScraper:
            with self._nsfw_recognizer_lease(rules) as recognizer:
                if recognizer is not None:
                    match = recognizer.match(match_name, parent_path)
        if (
            match is None
            and rules.nsfw_exclusive
            and type(self.scraper) is TMDBScraper
        ):
            return self._nsfw_unresolved_match()
        if match is None:
            def run_scraper_match() -> MatchResult | None:
                if isinstance(self.scraper, TMDBScraper):
                    return self.scraper.match(
                        match_name,
                        parent_path,
                        media_type_hint=recognition_media_type_hint,
                    )
                if bool(getattr(self.scraper, "supports_parent_path", False)):
                    return self.scraper.match(
                        match_name, parent_path, media_type_hint=recognition_media_type_hint,
                    )
                return self.scraper.match(match_name)

            if task_runtime is not None and task_recognition_key is not None:
                match, task_cache_hit, wait_seconds, cache_bound = (
                    task_runtime.resolve_recognition(
                        task_recognition_key,
                        run_scraper_match,
                        cacheable=lambda value: (
                            self._cacheable_task_recognition_match(value, rules)
                        ),
                        neutralize=self._task_identity_neutral_match,
                    )
                )
                if stats is not None:
                    if task_cache_hit:
                        stats["task_recognition_cache_hits"] = int(
                            stats.get("task_recognition_cache_hits", 0) or 0
                        ) + 1
                    if cache_bound:
                        stats["task_recognition_cache_bindings"] = int(
                            stats.get("task_recognition_cache_bindings", 0) or 0
                        ) + 1
                    if wait_seconds > 0:
                        stats["task_recognition_singleflight_waits"] = int(
                            stats.get("task_recognition_singleflight_waits", 0) or 0
                        ) + 1
                        stats["task_recognition_singleflight_wait_seconds"] = round(
                            float(stats.get(
                                "task_recognition_singleflight_wait_seconds", 0.0
                            ) or 0.0) + wait_seconds,
                            3,
                        )
                if task_cache_hit and match is not None and isinstance(
                    self.scraper, TMDBScraper
                ):
                    try:
                        processed = self.scraper.prepare_recognition(
                            match_name, parent_path,
                        )
                        match = self.scraper._attach_preprocess(match, processed)
                        if hasattr(match, "context"):
                            setattr(match, "context", extract_recognition_context(
                                processed.filename, processed.parent_path,
                            ))
                    except Exception:
                        match = None
            else:
                match = run_scraper_match()
            uses_original_position = bool(
                match is not None and match_name != file.name
                and (match.metadata or {}).get("alias_position_resolution")
                and isinstance(self.scraper, TMDBScraper)
            )
            if uses_original_position and isinstance(self.scraper, TMDBScraper):
                # 探针自身的季集只能消歧这个季集。恢复原文件再确认同名候选。
                match = self.scraper.match(
                    file.name, parent_path, media_type_hint=recognition_media_type_hint,
                )
            if (
                match is not None
                and rules.nsfw_exclusive
                and self._match_provider(match) not in {"metatube", "clean_title"}
            ):
                return self._nsfw_unresolved_match()
            if (
                recognition_work_cache is not None
                and recognition_work_cache_key is not None
                and match is not None
                and str(getattr(match, "matched_by", "") or "").strip().lower()
                == "search"
                and str(getattr(match, "status", "") or "").strip().lower()
                == "matched"
                and not bool(getattr(match, "need_confirm", False))
                and not uses_original_position
                and not (match.metadata or {}).get("alias_position_resolution")
            ):
                # 只缓存普通 TMDB 搜索的原始结果。Bangumi/Tavily/AI 等外部
                # 提示属于慢路径证据，必须逐文件重新验证，不能因为识别输入
                # 相同就扩散到整组。保存动作仍发生在逐文件位置校验和确认
                # 状态调整前，避免把首集的 SxxExx 或冲突结论传播给后续文件。
                recognition_work_cache[recognition_work_cache_key] = (
                    self._identity_neutral_work_match(match)
                )
        return match

    @staticmethod
    def _metadata_episode_mapping(
        match: MatchResult,
        *,
        source_season: int | None,
        source_episode: int | None,
        parsed_season: int | None,
        parsed_episode: int | None,
    ) -> EpisodeMappingPlan | None:
        """仅恢复与当前源位置和目标位置完全一致的高置信映射。"""
        from app.notifier import safe_int

        mapping_payload = dict(
            (getattr(match, "metadata", None) or {}).get("episode_mapping") or {}
        )
        if not mapping_payload.get("changed"):
            return None
        mapping_source_season = safe_int(
            mapping_payload.get("source_season"), None, minimum=0
        )
        mapping_source_episode = safe_int(
            mapping_payload.get("source_episode"), None, minimum=0
        )
        mapping_target_season = safe_int(
            mapping_payload.get("target_season"), None, minimum=0
        )
        mapping_target_episode = safe_int(
            mapping_payload.get("target_episode"), None, minimum=0
        )
        mapping_mode = str(mapping_payload.get("mode") or "").strip().lower()
        raw_source_season = mapping_payload.get("source_season")
        source_season_valid = (
            raw_source_season in (None, "")
            or mapping_source_season is not None
        )
        try:
            mapping_confidence = float(
                mapping_payload.get("confidence")
                if mapping_payload.get("confidence") is not None
                else 1.0
            )
        except (TypeError, ValueError):
            mapping_confidence = 0.0
        if not (
            source_season_valid
            and mapping_mode in {"absolute", "season_continuous", "tmdb_special"}
            and mapping_source_season == source_season
            and mapping_source_episode == source_episode
            and mapping_target_season == parsed_season
            and mapping_target_episode == parsed_episode
            and mapping_source_episode is not None
            and mapping_target_season is not None
            and (mapping_target_season > 0 or mapping_mode == "tmdb_special")
            and mapping_target_episode is not None
            and mapping_confidence >= 0.9
        ):
            return None
        return EpisodeMappingPlan(
            mapping_source_season,
            mapping_source_episode,
            mapping_target_season,
            mapping_target_episode,
            mode=mapping_mode,
            reason=str(mapping_payload.get("reason") or "identity"),
            confidence=mapping_confidence,
            range_start=safe_int(
                mapping_payload.get("range_start"), None, minimum=1
            ),
            range_end=safe_int(
                mapping_payload.get("range_end"), None, minimum=1
            ),
        )

    def _populate_move_plan(
        self,
        plan: OrganizePlan,
        file: GuangYaFile,
        rules: OrganizeRules,
        match: MatchResult,
        detail: dict,
        parsed: dict,
        *,
        parsed_season: int | None,
        automatic: bool,
        media_probe_cache_only: bool,
        media_probe_cached_payload: str,
        media_probe_cache_prefetched: bool,
    ) -> None:
        """在所有身份和季集安全门通过后组装最终移动计划。"""
        from app.notifier import safe_int

        main, region, year = self.classify(match, rules)
        plan.main_category, plan.region, plan.year = main, region, year
        plan.backdrop_path = str(
            detail.get("backdrop_path") or detail.get("backdrop_url") or ""
        )
        plan.poster_path = str(
            detail.get("poster_path") or detail.get("poster_url") or ""
        )
        if match.media_type == "tv" and parsed_season is not None:
            for season in detail.get("seasons") or []:
                if not isinstance(season, dict):
                    continue
                season_number = safe_int(
                    season.get("season_number"), None, minimum=0
                )
                if season_number == parsed_season:
                    plan.season_total = safe_int(
                        season.get("episode_count"), 0, minimum=0
                    )
                    break
        media_profile = None
        if rules.media_info_enabled and rules.media_probe_enabled:
            from app.modules.media_probe import probe_media_profile
            media_profile = probe_media_profile(
                file,
                self._client,
                enabled=True,
                timeout=(
                    min(rules.media_probe_timeout, 30)
                    if automatic
                    else rules.media_probe_timeout
                ),
                # 在线探测由 _build_plans 在身份/季集复核完成后批量执行；
                # 这里仅消费预取缓存，确保冲突预演前名称仍可稳定重算。
                cache_only=True,
                prefetched_payload=media_probe_cached_payload,
                cache_prefetched=media_probe_cache_prefetched,
                budget=self._probe_budget,
            )
        plan.media_probe_profile = media_profile
        plan.media_probe_complete = media_profile is not None
        self._apply_media_profile_to_move_plan(
            plan, file, rules, match, parsed, media_profile,
        )

        # 目标路径：主类[/地区][/年份]/媒体目录[/Season N]
        parts = [main]
        if rules.region_split and self._match_provider(match) not in {"metatube", "clean_title"}:
            parts.append(region)
        if rules.year_split and year:
            parts.append(year)
        media_dir = self.build_media_dir(match, rules)
        plan.media_root_path = "/".join([*parts, media_dir])
        season_dir = self.build_season_dir(match, parsed)
        plan.target_path = "/".join(
            [*parts, media_dir, *([season_dir] if season_dir else [])]
        )
        scope = {
            item.strip()
            for item in (rules.naming_scope or "guangya").split(",")
            if item.strip()
        }
        if {"both", "guangya"} & scope:
            directory_template = self._media_directory_template(match, rules)
            plan.identity_guard_required = not template_has_media_identity(
                directory_template,
                tmdb_id=match.tmdb_id,
                identity_id=self._match_identity_key(match),
            )

    def _apply_media_profile_to_move_plan(
        self,
        plan: OrganizePlan,
        file: GuangYaFile,
        rules: OrganizeRules,
        match: MatchResult,
        parsed: dict,
        media_profile,
    ) -> None:
        """按字段合并探测与发布名证据，再重算名称和版本身份。"""
        from app.modules.media_probe import infer_media_profile, merge_media_profiles

        source_hint = "/".join(
            part for part in (
                (plan.original_path or ""), (plan.original_name or ""),
                (file.name or ""),
            ) if part
        )
        effective_profile = merge_media_profiles(
            media_profile, infer_media_profile(source_hint),
        )
        media_info_override = effective_profile.render()
        plan.media_profile = effective_profile
        plan.season = parsed.get("season")
        plan.episode = parsed.get("episode")
        try:
            plan.multipart_index = (
                int(parsed.get("part", "")) if parsed.get("part") is not None else None
            )
        except (TypeError, ValueError):
            plan.multipart_index = None
        plan.variant = classify_variant(file.name, effective_profile)
        variant_tags = plan.variant.filename_tags(rules)
        plan.variant_label = " / ".join(variant_tags) if variant_tags else "未识别版本"
        plan.variant_suffix = ".".join(variant_tags)
        plan.base_name = self.build_new_name(
            match, file, parsed, rules,
            include_media_info=False,
            include_variant_tags=False,
        )
        plan.new_name = self.build_new_name(
            match,
            file,
            parsed,
            rules,
            media_info_override=media_info_override,
            media_variant_override=effective_profile,
        )

    def _apply_media_source_consensus(
        self,
        plans: list[OrganizePlan],
        source_files_by_id: dict[str, GuangYaFile],
        *,
        rules: OrganizeRules,
        stats: dict,
    ) -> None:
        """同父目录、同媒体、同季的来源强证据一致时补齐未知集。"""
        from app.modules.media_probe import MediaProfile, infer_media_source

        groups: dict[tuple[str, str, int], list[OrganizePlan]] = {}
        for plan in plans:
            if (
                plan.action != "move"
                or plan.match is None
                or plan.match.media_type != "tv"
                or plan.season is None
            ):
                continue
            identity = self._match_identity_key(plan.match)
            if not identity:
                continue
            key = ((plan.original_parent_id or ""), identity, plan.season)
            groups.setdefault(key, []).append(plan)

        applied_groups = 0
        applied_items = 0
        for group_plans in groups.values():
            explicit_sources = [
                infer_media_source(
                    "/".join(part for part in (plan.original_path, plan.original_name) if part)
                )
                for plan in group_plans
            ]
            explicit_sources = [source for source in explicit_sources if source]
            if len(explicit_sources) < 2 or len(set(explicit_sources)) != 1:
                continue
            consensus = explicit_sources[0]
            changed = 0
            for plan in group_plans:
                file = source_files_by_id.get(plan.file_id or "")
                profile = plan.media_profile
                if file is None or (profile is not None and getattr(profile, "source", "")):
                    continue
                effective = replace(
                    profile if profile is not None else MediaProfile(),
                    source=consensus,
                )
                assert plan.match is not None
                self._apply_media_profile_to_move_plan(
                    plan, file, rules, plan.match,
                    {"season": plan.season, "episode": plan.episode, "part": plan.multipart_index}, effective,
                )
                changed += 1
            if changed:
                applied_groups += 1
                applied_items += changed
        stats["media_source_consensus_groups"] = applied_groups
        stats["media_source_consensus_items"] = applied_items

    def _probe_move_plan_profiles(
        self,
        plans: list[OrganizePlan],
        source_files_by_id: dict[str, GuangYaFile],
        source_probe_cache: dict[tuple[str, str, int], str],
        *,
        cache_prefetched: bool,
        rules: OrganizeRules,
        automatic: bool,
        cache_only: bool,
        stats: dict,
        cancel_event: threading.Event | None = None,
        max_workers: int | None = None,
    ) -> None:
        """对已经通过身份安全门的移动计划执行有界并发在线探测。"""
        stats["media_probe_online_candidates"] = 0
        stats["media_probe_online_profiles"] = 0
        stats["media_probe_elapsed_seconds"] = 0.0

        def mark_pending() -> None:
            for plan in plans:
                if plan.action == "move" and plan.match is not None:
                    plan.media_probe_pending = not plan.media_probe_complete

        if not rules.media_info_enabled or not rules.media_probe_enabled:
            # 用户显式关闭媒体详情或在线探测时必须保持关闭语义，不能在
            # 整理完成后又由后台 worker 悄悄发起 ffprobe。
            for plan in plans:
                plan.media_probe_pending = False
            return
        if cache_only:
            mark_pending()
            return

        candidates: list[GuangYaFile] = []
        seen: set[str] = set()
        for plan in plans:
            file_id = (plan.file_id or "")
            if plan.action != "move" or not file_id or file_id in seen:
                continue
            file = source_files_by_id.get(file_id)
            if file is None:
                continue
            seen.add(file_id)
            candidates.append(file)
        if not candidates:
            mark_pending()
            return

        from app.modules.media_probe import (
            probe_media_profiles_batch,
            resolve_media_probe_workers,
        )

        stats["media_probe_online_candidates"] = len(candidates)
        stats["media_probe_workers"] = min(
            max(1, (max_workers or resolve_media_probe_workers())),
            resolve_media_probe_workers(),
            len(candidates),
        )
        started = time.monotonic()
        profiles = probe_media_profiles_batch(
            candidates,
            self.client,
            enabled=True,
            timeout=(
                min(rules.media_probe_timeout, 30)
                if automatic
                else rules.media_probe_timeout
            ),
            prefetched_payloads=source_probe_cache,
            cache_prefetched=cache_prefetched,
            budget=self._probe_budget,
            max_workers=stats["media_probe_workers"],
            cancel_event=cancel_event,
        )
        stats["media_probe_elapsed_seconds"] = round(
            time.monotonic() - started, 3
        )
        stats["media_probe_online_profiles"] = len(profiles)

        plans_by_file_id = {
            plan.file_id: plan
            for plan in plans
            if plan.action == "move" and plan.match is not None
        }
        for file_id, profile in profiles.items():
            plan = plans_by_file_id.get(file_id)
            file = source_files_by_id.get(file_id)
            if plan is None or file is None or plan.match is None:
                continue
            parsed = {"season": plan.season, "episode": plan.episode, "part": plan.multipart_index}
            plan.media_probe_profile = profile
            plan.media_probe_complete = True
            self._apply_media_profile_to_move_plan(
                plan, file, rules, plan.match, parsed, profile,
            )
        mark_pending()

    def _assess_plan_identity(
        self, plan: OrganizePlan, rules: OrganizeRules, *,
        match_name: str, parent_path: str, recognition_media_type_hint: str,
        parsed_override: tuple[int | None, int | None] | None,
        source_position_override: tuple[int | None, int | None] | None,
        directory_episode_evidence: DirectoryEpisodeEvidence | None,
        directory_episode_member_count: int, recognition_identity_only: bool,
        directory_identity_attestation: dict[str, Any] | None, automatic: bool,
    ) -> _PlanIdentityEvidence | None:
        """先确认作品身份；可恢复的位置约束留待最终季集证据复核。"""
        match = plan.match
        assert match is not None
        # 显式 TMDB 标记是用户给出的强身份约束，而不是“提高搜索命中率”的
        # 普通提示。自动整理必须重新绑定返回结果：客户端/缓存即使返回了别的
        # ID，或把 SxxExx/特典错误识别为电影，也只能转人工确认，不能写入网盘。
        explicit_tmdb_id, explicit_tmdb_conflict = _resolve_explicit_tmdb_marker(plan.original_name)
        if not explicit_tmdb_conflict and not explicit_tmdb_id:
            explicit_tmdb_id, explicit_tmdb_conflict = _resolve_explicit_tmdb_marker(
                parent_path, nearest_first=True,
            )
        if automatic and explicit_tmdb_conflict:
            marker_error = "同一路径层级包含多个不同 TMDB 标记，已阻止自动整理"
            plan.require_confirmation(marker_error, constraint="explicit_tmdb_marker_conflict")
            return None
        if automatic and explicit_tmdb_id:
            recognized_tmdb_id = str(
                getattr(match, "tmdb_id", "") or ""
            ).strip()
            recognized_external_id = str(
                getattr(match, "external_id", "") or ""
            ).strip()
            recognized_ids = list(dict.fromkeys(
                value for value in (recognized_tmdb_id, recognized_external_id) if value
            ))
            recognition_context = extract_recognition_context(match_name, parent_path)
            expects_tv = (
                (recognition_media_type_hint or "").strip().lower() == "tv"
                or recognition_context.media_type == "tv"
                or recognition_context.season is not None
                or recognition_context.episode is not None
                or parsed_override is not None
                or source_position_override is not None
            )
            marker_error = ""
            if (
                recognized_tmdb_id != explicit_tmdb_id
                or any(value != explicit_tmdb_id for value in recognized_ids)
            ):
                marker_error = (
                    f"显式 TMDB 标记 {explicit_tmdb_id} 与识别结果 "
                    f"{'/'.join(recognized_ids) or '为空'} 不一致，需人工确认"
                )
            elif expects_tv and str(getattr(match, "media_type", "") or "").lower() != "tv":
                marker_error = "显式 TMDB 标记所在文件包含剧集/特典位置，但识别结果不是剧集，需人工确认"
            if marker_error:
                plan.require_confirmation(marker_error, constraint="explicit_tmdb_marker_mismatch")
                return None
        automatic_policy = automatic_match_policy(rules.automatic_match_preset)
        automatic_proof = (
            verified_automatic_identity_proof(
                match,
                global_threshold=automatic_policy.threshold,
                preset=automatic_policy.name,
            )
            if automatic
            else None
        )
        directory_package_proof = (
            self._directory_package_identity_proof(
                match,
                directory_episode_evidence,
                directory_episode_member_count,
                automatic_threshold=automatic_policy.threshold,
                automatic_preset=automatic_policy.name,
            )
            if automatic
            else None
        )
        if (
            automatic
            and directory_package_proof is None
            and automatic_proof is None
        ):
            directory_package_proof = self._build_directory_package_identity_proof(
                match,
                directory_episode_evidence,
                directory_episode_member_count,
                automatic_threshold=automatic_policy.threshold,
                automatic_preset=automatic_policy.name,
            )
            if directory_package_proof is not None:
                match.metadata = {
                    **dict(getattr(match, "metadata", None) or {}),
                    _DIRECTORY_PACKAGE_IDENTITY_PROOF_KEY: directory_package_proof,
                }
        position_only_mapping_recovery_candidate = False
        if (
            automatic
            and self._trusted_position_only_tmdb_identity(
                match, automatic_threshold=automatic_policy.threshold
            )
            and isinstance(source_position_override, (tuple, list))
            and len(source_position_override) == 2
            and source_position_override[0] is not None
            and source_position_override[1] is not None
            and not any(isinstance(value, bool) for value in source_position_override)
        ):
            try:
                recovery_source_season = source_position_override[0]
                recovery_source_episode = source_position_override[1]
            except (TypeError, ValueError):
                pass
            else:
                position_only_mapping_recovery_candidate = (
                    recovery_source_season >= 2 and recovery_source_episode >= 1
                )
        identity_probe_position_recovery_candidate = (
            automatic
            and self._recoverable_directory_identity_probe_position_failure(
                match,
                directory_episode_evidence,
                source_position_override,
                recognition_identity_only=recognition_identity_only,
                automatic_threshold=automatic_policy.threshold,
            )
        )
        has_identity_evidence = (
            automatic_proof is not None or directory_package_proof is not None
            or directory_identity_attestation is not None
            or identity_probe_position_recovery_candidate
            or position_only_mapping_recovery_candidate
        )
        if (
            match.need_confirm
            and not has_identity_evidence
        ):
            plan.action = "skip"
            plan.note = match.error or "媒体匹配结果需人工确认"
            return None
        if (
            automatic
            and automatic_match_requires_confirmation(
                match, threshold=automatic_policy.threshold
            )
            and not has_identity_evidence
        ):
            plan.action = "skip"
            plan.note = automatic_match_confirmation_message(
                automatic_policy.name
            )
            match.need_confirm = True
            match.error = plan.note
            return None
        if not self._match_identity_key(match):
            plan.action = "skip"
            plan.note = "未识别"
            return None

        recovery = (
            "directory_identity_probe_position_recovery"
            if identity_probe_position_recovery_candidate else
            "position_only_tmdb_mapping_recovery"
            if position_only_mapping_recovery_candidate else ""
        )
        return _PlanIdentityEvidence(
            explicit_tmdb_id, automatic_policy.threshold, automatic_proof,
            directory_package_proof, directory_identity_attestation, recovery,
        )

    def _parse_plan_release(
        self, plan: OrganizePlan, file: GuangYaFile, rules: OrganizeRules, *,
        parent_path: str,
        effective_parsed_override: tuple[int | None, int | None] | None,
        source_position_override: tuple[int | None, int | None] | None,
    ) -> tuple[ReleaseParseResult, dict[str, Any], tuple[int | None, int | None]]:
        """只解析当前文件的发布位置/分片，不复用目录探针的集号。"""
        match = plan.match
        assert match is not None
        # 仅在 scraper 对象上真实声明统一解析接口时启用。
        # unittest.mock.Mock 会为任意属性动态生成可调用对象，普通 getattr/hasattr
        # 会误判为支持 parse_media；getattr_static 同时兼容类方法和显式实例方法。
        from inspect import getattr_static

        parse_media_declared = getattr_static(self.scraper, "parse_media", None)
        parse_media_impl = (
            getattr(self.scraper, "parse_media", None)
            if parse_media_declared is not None
            else None
        )
        if not callable(parse_media_impl):
            raise TypeError("scraper 必须实现 parse_media 统一识别接口")
        release_parse: ReleaseParseResult = self.scraper.parse_media(file.name, parent_path, match)
        parsed: dict[str, Any] = {
            "title": release_parse.title,
            "year": release_parse.year,
            "type": release_parse.media_type,
            "season": release_parse.effective_season,
            "episode": release_parse.effective_episode,
        }
        if release_parse.tmdb_id:
            parsed["tmdb_id"] = release_parse.tmdb_id
        if rules.nsfw_exclusive:
            if plan.multipart_index is not None:
                parsed["part"] = plan.multipart_index
        elif match.media_type == "movie":
            from app.modules.naming import movie_part_position

            parsed["part"], plan.multipart_ambiguous = movie_part_position(
                file.name, title=match.title, metadata=match.metadata,
            )
        source_season = release_parse.source_season
        source_episode = release_parse.source_episode
        if source_position_override is not None:
            source_season, source_episode = source_position_override
        if effective_parsed_override is not None and not match.has_position_override:
            parsed["season"], parsed["episode"] = effective_parsed_override
        return release_parse, parsed, (source_season, source_episode)

    def _resolve_plan_position(
        self, plan: OrganizePlan, file: GuangYaFile, rules: OrganizeRules, *,
        parent_path: str, identity: _PlanIdentityEvidence,
        parsed_override: tuple[int | None, int | None] | None,
        effective_parsed_override: tuple[int | None, int | None] | None,
        source_position_override: tuple[int | None, int | None] | None,
        directory_episode_evidence: DirectoryEpisodeEvidence | None,
        directory_sequence_evidence: DirectoryEpisodeEvidence | None,
        directory_episode_member_count: int, manual_position_confirmed: bool,
        automatic: bool,
    ) -> _PlanPosition | None:
        """推导季集、必要时刷新详情并重算；失败保留对应位置诊断。"""
        from app.notifier import safe_int

        match = plan.match
        assert match is not None
        explicit_tmdb_id = identity.explicit_tmdb_id
        release_parse, parsed, (source_season, source_episode) = self._parse_plan_release(
            plan, file, rules, parent_path=parent_path,
            effective_parsed_override=effective_parsed_override,
            source_position_override=source_position_override,
        )
        if match.media_type == "movie" and not rules.nsfw_exclusive and plan.multipart_ambiguous:
            plan.require_confirmation(
                "文件含 Part/PT 分片标记，但无法确认原名边界；请核对并明确标为 CD1/CD2 后重新整理",
                constraint="movie_multipart_ambiguous",
            )
            return None
        parsed_season = safe_int(parsed.get("season"), None, minimum=0)
        parsed_episode = safe_int(parsed.get("episode"), None, minimum=0)
        source_season_value = safe_int(source_season, None, minimum=0)
        source_episode_value = safe_int(source_episode, None, minimum=0)
        detail = self._detail_for_match(match)
        fractional_position = fractional_episode_position(file.name)
        if (
            fractional_position is not None
            and effective_parsed_override is not None
            and parsed_season == 0
            and not manual_position_confirmed
            and self._supports_tmdb_position_validation(match)
        ):
            tmdb_special_episode = match_fractional_tmdb_special(
                fractional_position[1],
                self._tv_season_detail_for_match(match, 0),
            )
            if tmdb_special_episode is not None:
                parsed_episode = tmdb_special_episode
                parsed["episode"] = tmdb_special_episode
                match.effective_season = 0
                match.effective_episode = tmdb_special_episode
                match.metadata = {
                    **dict(getattr(match, "metadata", None) or {}),
                    "tmdb_special_mapping": {
                        "source_marker": str(fractional_position[1]),
                        "target_season": 0,
                        "target_episode": tmdb_special_episode,
                        "reason": "fractional_marker_matched_tmdb_special_title",
                    },
                }
        season_title_mapping: EpisodeMappingPlan | None = None

        if (
            automatic
            and match.media_type == "tv"
            and parsed_season not in (None, 0)
            and parsed_episode is not None
            and implicit_season_conflicts_with_candidate_title(
                file.name, parent_path, match, detail
            )
        ):
            message = "标题尾部数字同时属于媒体正式名称，无法安全确定季号，需人工确认"
            plan.require_confirmation(message)
            plan.episode = parsed_episode
            return None

        if match.media_type == "tv" and parsed_episode is not None and parsed_season is None:
            tmdb_identity = self._supports_tmdb_position_validation(match)
            if automatic or tmdb_identity:
                season_title_mapping, unresolved = resolve_chapter_position(
                    release_parse.context, match, detail, episode=parsed_episode,
                    source_episode=source_episode_value, source_season=source_season_value,
                    tmdb_identity=tmdb_identity,
                    # 整包手动整理已有连续编号证据，目录中的发布说明不应额外阻断跨季映射。
                    include_directory_remainders=(
                        automatic or self._uses_fixed_match_identity() or directory_sequence_evidence is None
                    ),
                )
                if unresolved:
                    plan.require_confirmation(unresolved, constraint="unresolved_chapter_season")
                    plan.episode = parsed_episode
                    return None
            if season_title_mapping is not None:
                parsed_season = season_title_mapping.target_season
            if (
                parsed_season is None
                and automatic
                and not explicit_tmdb_id
                and directory_episode_evidence is None
                and source_season_value is None
                and parsed_episode > 24
            ):
                message = "孤立高集号缺少季号或连续目录证据，已阻止自动整理"
                plan.require_confirmation(message)
                plan.episode = parsed_episode
                return None
            if parsed_season is None:
                parsed_season = 1
        parsed["season"] = parsed_season
        parsed["episode"] = parsed_episode
        resolved_mapping = self._metadata_episode_mapping(
            match,
            source_season=source_season_value,
            source_episode=source_episode_value,
            parsed_season=parsed_season,
            parsed_episode=parsed_episode,
        )
        merged_release = False
        if resolved_mapping is not None and self._maps_tmdb_source_positions(match):
            current_mapping = infer_episode_mapping(
                source_season=source_season_value, source_episode=source_episode_value,
                detail=detail, mode="auto",
            )
            merged_release = (
                source_season_value is not None and source_season_value >= 2
                and resolved_mapping.mode == "absolute" and resolved_mapping.target_season == 1
                and len(season_episode_counts(detail)) == 1
            )
            if current_mapping.reason == "verified_special_mapping_required":
                # 缓存位置不能替代当前尾项顺序，由下游按最新目录和季表重算。
                resolved_mapping = None
        if resolved_mapping is not None:
            plan.source_season = resolved_mapping.source_season
            plan.source_episode = resolved_mapping.source_episode
            plan.episode_mapping = resolved_mapping
        elif season_title_mapping is not None:
            plan.source_season = season_title_mapping.source_season
            plan.source_episode = season_title_mapping.source_episode
            plan.episode_mapping = season_title_mapping
        else:
            plan.source_season = safe_int(source_season, parsed_season, minimum=0)
            plan.source_episode = safe_int(source_episode, parsed_episode, minimum=0)
        # 到达这里的 FixedMatchScraper 已绑定用户选择的媒体身份；普通 Web
        # 预览还可能只有明确季提示而没有集号，需保留既有的季级归档能力。
        # 是否重新映射源集号由 ``_maps_tmdb_source_positions`` 独立控制，
        # 不能再借这个标记隐式决定。
        manual_position_confirmed = bool(
            getattr(self.scraper, "manual_position_confirmed", False)
        )
        release_position = parse_release_position(file.name, file_context=match.media_type == "tv")
        range_start = safe_int(release_position.get("episode"), None, minimum=1)
        episode_end = safe_int(release_position.get("episode_end"), None, minimum=1)
        if (
            not manual_position_confirmed
            and episode_end is not None
            and range_start is not None
            and episode_end > range_start
        ):
            message = (
                f"检测到多集文件 E{range_start:02d}-E{episode_end:02d}，"
                "当前单文件命名不能安全表达范围，需人工确认"
            )
            plan.require_confirmation(message)
            plan.season = parsed_season
            plan.episode = range_start
            return None
        if (
            parsed_override is None
            and not manual_position_confirmed
            and match.media_type == "tv"
            and parsed_episode is None
        ):
            message = (
                f"剧集文件缺少集数，不能自动归档: {file.name}（无法确定集号）"
            )
            plan.require_confirmation(message)
            plan.season = parsed_season
            return None
        maps_tmdb_source_positions = self._maps_tmdb_source_positions(match)
        source_position_mapping_eligible = (
            (
                parsed_override is None
                or directory_episode_evidence is not None
                or directory_sequence_evidence is not None
            )
            and maps_tmdb_source_positions
            and match.media_type == "tv"
            and plan.source_season not in (None, 0)
            and plan.source_episode is not None
        )
        # 即使识别缓存已经携带旧映射，也要先冻结原始发布方位置。若最终
        # 校验触发 TMDB 强制刷新，必须用新季结构从源位置重新推导，不能让
        # 旧的 target 位置继续参与归档。
        source_position_mapping_input = (
            (plan.source_season, plan.source_episode)
            if source_position_mapping_eligible
            and plan.source_season is not None
            and plan.source_episode is not None
            else None
        )
        cached_bare_absolute_episode = (
            plan.source_episode
            if (
                maps_tmdb_source_positions
                and match.media_type == "tv"
                and plan.episode_mapping is not None
                and plan.episode_mapping.changed
                and plan.episode_mapping.mode == "absolute"
                and plan.episode_mapping.confidence >= 0.9
                and plan.source_season is None
                and plan.source_episode is not None
            )
            else None
        )
        if source_position_mapping_input is not None and (plan.episode_mapping is None or merged_release):
            mapping_source_season, mapping_source_episode = (
                source_position_mapping_input
            )
            mapping = self._infer_tmdb_episode_mapping(
                match=match,
                detail=detail,
                source_season=mapping_source_season,
                source_episode=mapping_source_episode,
                raw_source_season=source_season_value,
                source_context=release_parse.context,
                parent_path=parent_path,
                directory_episode_evidence=directory_episode_evidence,
                directory_sequence_evidence=directory_sequence_evidence,
                directory_member_count=directory_episode_member_count,
                automatic=automatic,
                explicit_tmdb_id=explicit_tmdb_id,
                source_year=_recognition_identity_year(file.name, parent_path),
                automatic_threshold=identity.threshold,
            )
            # 合并季有新证据或编号冲突时一律重判。未发现分段且没有相反证据时，
            # 保留与原始季集精确绑定的已验证绝对位置，仍须通过下方的目标校验。
            if (merged_release and resolved_mapping is not None and not mapping.changed
                    and mapping.reason not in {"ambiguous_merged_numbering", "verified_special_mapping_required"}):
                mapping = resolved_mapping
            # 即使是 identity 映射，也必须用当前文件位置覆盖目录身份探针。
            parsed_season, parsed_episode = self._apply_plan_mapping(plan, parsed, mapping)
        validation = None
        if (
            self._supports_tmdb_position_validation(match)
            and match.media_type == "tv"
            and parsed_season not in (None, 0)
        ):
            validation = self.scraper.validate_position(
                detail, match.media_type, parsed_season, parsed_episode
            )
            match.metadata = {
                **dict(getattr(match, "metadata", None) or {}),
                "final_position_validation": dict(validation),
            }
            if (
                automatic
                and validation.get("required")
                and not validation.get("passed")
                and str(validation.get("reason") or "")
                in {"season_not_found", "episode_out_of_range"}
            ):
                refreshed_detail, refresh_performed = (
                    self._refresh_tmdb_detail_once(match)
                )
                if refreshed_detail:
                    # 并行 planner 中可能由同任务的另一 worker 完成实际刷新；
                    # 无论本 worker 是否发起网络请求，都必须消费返回的新快照。
                    detail = refreshed_detail
                    refreshed_mapping: EpisodeMappingPlan | None = None
                    if source_position_mapping_input is not None:
                        mapping_source_season, mapping_source_episode = (
                            source_position_mapping_input
                        )
                        refreshed_mapping = self._infer_tmdb_episode_mapping(
                            match=match,
                            detail=detail,
                            source_season=mapping_source_season,
                            source_episode=mapping_source_episode,
                            raw_source_season=source_season_value,
                            source_context=release_parse.context,
                            parent_path=parent_path,
                            directory_episode_evidence=directory_episode_evidence,
                            directory_sequence_evidence=directory_sequence_evidence,
                            directory_member_count=directory_episode_member_count,
                            automatic=automatic,
                            explicit_tmdb_id=explicit_tmdb_id,
                            source_year=_recognition_identity_year(
                                file.name, parent_path
                            ),
                            automatic_threshold=identity.threshold,
                        )
                    elif cached_bare_absolute_episode is not None:
                        # 裸绝对集号没有发布季号；旧映射失效后仍可沿用已经
                        # 确认的 absolute 语义，在新季容量上重新定位。临时以
                        # Season 1 计算，但写回时保留 source_season=None。
                        absolute_mapping = infer_episode_mapping(
                            source_season=1,
                            source_episode=cached_bare_absolute_episode,
                            parent_path=parent_path,
                            detail=detail,
                            mode="absolute",
                        )
                        refreshed_mapping = EpisodeMappingPlan(
                            None,
                            cached_bare_absolute_episode,
                            absolute_mapping.target_season,
                            absolute_mapping.target_episode,
                            mode=absolute_mapping.mode,
                            reason=absolute_mapping.reason,
                            confidence=absolute_mapping.confidence,
                            range_start=absolute_mapping.range_start,
                            range_end=absolute_mapping.range_end,
                        )
                    if refreshed_mapping is not None:
                        parsed_season, parsed_episode = self._apply_plan_mapping(
                            plan, parsed, refreshed_mapping,
                        )
                    validation = self.scraper.validate_position(
                        detail, match.media_type, parsed_season, parsed_episode
                    )
                    match.metadata = {
                        **dict(getattr(match, "metadata", None) or {}),
                        "final_position_validation": dict(validation),
                        "tmdb_detail_force_refreshed": True,
                        "tmdb_detail_refresh_performed": refresh_performed,
                    }
            if validation.get("required") and not validation.get("passed"):
                message = self.scraper.position_validation_error(validation)
                constraint = f"tmdb_position_{validation.get('reason') or 'unverified'}"
                plan.require_confirmation(message, constraint=constraint)
                threshold_decision = dict(
                    getattr(match, "threshold_decision", None) or {}
                )
                threshold_decision.update({
                    "passed": False,
                    "reason": constraint,
                })
                setattr(match, "threshold_decision", threshold_decision)
                plan.season = parsed_season
                plan.episode = parsed_episode
                return None
        return _PlanPosition(parsed, detail, validation)

    @staticmethod
    def _apply_plan_mapping(
        plan: OrganizePlan, parsed: dict[str, Any], mapping: EpisodeMappingPlan,
    ) -> tuple[int | None, int | None]:
        """唯一映射写回点：计划、命名输入和识别证据使用同一目标位置。"""
        match = plan.match
        assert match is not None
        plan.episode_mapping = mapping
        plan.source_season, plan.source_episode = mapping.source_season, mapping.source_episode
        parsed["season"], parsed["episode"] = mapping.target_season, mapping.target_episode
        match.effective_season, match.effective_episode = mapping.target_season, mapping.target_episode
        match.metadata = {**dict(match.metadata or {}), "episode_mapping": mapping.to_dict()}
        return mapping.target_season, mapping.target_episode

    def _verify_plan_identity_evidence(
        self, plan: OrganizePlan, position: _PlanPosition, identity: _PlanIdentityEvidence, *,
        recognition_identity_only: bool,
        directory_identity_evidence: DirectoryEpisodeEvidence | None,
        directory_episode_evidence: DirectoryEpisodeEvidence | None,
    ) -> str:
        """以最终详情/季集复核身份凭证；返回拒绝原因，绝不再次选择媒体身份。"""
        match = plan.match
        assert match is not None
        parsed_season, parsed_episode = position.parsed["season"], position.parsed["episode"]
        detail, validation = position.detail, position.validation
        automatic_proof, package_proof = identity.automatic_proof, identity.package_proof
        attestation = identity.attestation
        if validation is None:
            if automatic_proof is not None and attestation is None:
                return "自动识别强证据未完成最终季集复核，需人工确认"
            if package_proof is not None:
                return "连续剧集包身份凭证未完成最终季集复核，需人工确认"
            return ""

        tmdb_id = str(getattr(match, "tmdb_id", "") or "").strip()
        external_id = str(getattr(match, "external_id", "") or "").strip()
        detail_id = str(detail.get("id") or "").strip() if isinstance(detail, dict) else ""
        verified_identity = bool(
            tmdb_id and detail_id == tmdb_id and (not external_id or external_id == tmdb_id)
            and validation.get("required") and validation.get("passed")
            and str(validation.get("reason") or "") == "episode_verified"
        )
        if identity.position_recovery:
            mapping = plan.episode_mapping
            directory_recovery = identity.position_recovery == "directory_identity_probe_position_recovery"
            if not (mapping is not None and mapping.confidence >= 0.9 and verified_identity):
                return (
                    "目录身份探针的位置错误无法由安全映射消解，需人工确认"
                    if directory_recovery else "文件季集位置无法由安全映射消解，需人工确认"
                )
            plan.mark_matched()
            recoverable = {"tmdb_position_season_not_found", "tmdb_position_episode_out_of_range"}
            setattr(match, "rejected_constraints", [
                item for item in (getattr(match, "rejected_constraints", None) or [])
                if str(item or "").strip() not in recoverable
            ])
            match.directory_identity_cache_eligible = (
                directory_recovery and str(getattr(match, "matched_by", "") or "").strip().lower() == "search"
            )
            match.metadata = {
                **dict(match.metadata or {}), identity.position_recovery: {
                    "tmdb_id": tmdb_id, "mapping": mapping.to_dict(),
                    "position_validation": dict(validation),
                },
            }
        if attestation is not None:
            attested_id = str(attestation.get("tmdb_id") or "").strip()
            if not (
                int(attestation.get("version") or 0) == _DIRECTORY_IDENTITY_ATTESTATION_VERSION
                and attestation.get("kind") == "same_scan_tmdb_tv_identity"
                and attestation.get("provider") == "tmdb" and attestation.get("media_type") == "tv"
                and attested_id and attested_id == tmdb_id and verified_identity
                and parsed_season not in (None, 0) and parsed_episode is not None
            ):
                return "目录身份凭证未通过当前文件的最终季集复核，需人工确认"
            plan.mark_matched()
            match.metadata = {
                **dict(match.metadata or {}), _DIRECTORY_IDENTITY_ATTESTATION_ACCEPTED_KEY: {
                    "tmdb_id": attested_id, "season": parsed_season, "episode": parsed_episode,
                    "position_validation": dict(validation),
                },
            }
        if automatic_proof is not None and attestation is None:
            target = automatic_proof.get("target_position")
            proof_id = str(automatic_proof.get("external_id") or "").strip()
            try:
                proof_season = int(target.get("season", "") if isinstance(target, dict) else "")
                proof_episode = int(target.get("episode", "") if isinstance(target, dict) else "")
            except (TypeError, ValueError):
                proof_season = proof_episode = -1
            year_evidence = automatic_proof.get("target_season_year_evidence")
            season_year_valid = True
            if year_evidence is not None:
                season_detail = None
                if (isinstance(year_evidence, dict)
                        and str(year_evidence.get("date_scope") or "season").strip().lower() == "segment"):
                    season_detail = self._tv_season_detail_for_match(match, proof_season)
                season_year_valid = target_season_year_evidence_matches_detail(
                    year_evidence, detail, season_detail=season_detail,
                )
            # 合成目录 E01 只证明身份；当前文件的位置必须属于本目录连续证据。
            evidence = directory_identity_evidence or directory_episode_evidence
            source_in_directory = (
                recognition_identity_only and evidence is not None
                and plan.source_season == evidence.source_season
                and plan.source_episode is not None
                and evidence.range_start <= plan.source_episode <= evidence.range_end
            )
            proof_position_matches = parsed_season == proof_season and parsed_episode == proof_episode
            if not (
                proof_id and proof_id == tmdb_id and verified_identity
                and (proof_position_matches or source_in_directory) and season_year_valid
            ):
                return "自动识别证据与最终季集位置不一致，需人工确认"
            plan.mark_matched()
            match.metadata = {
                **dict(match.metadata or {}), "verified_automatic_identity_proof_accepted": {
                    "tmdb_id": proof_id, "season": parsed_season, "episode": parsed_episode,
                    "position_validation": dict(validation),
                    "identity_only_probe": source_in_directory and not proof_position_matches,
                },
            }
        if package_proof is not None:
            proof_id = str(package_proof.get("tmdb_id") or "").strip()
            if not (
                proof_id and proof_id == tmdb_id and external_id == tmdb_id and verified_identity
                and parsed_season not in (None, 0) and parsed_episode is not None
            ):
                return "连续剧集包身份凭证未通过最终季集复核，需人工确认"
            plan.mark_matched()
            match.metadata = {
                **dict(match.metadata or {}), _DIRECTORY_PACKAGE_IDENTITY_ACCEPTED_KEY: {
                    "tmdb_id": proof_id, "season": parsed_season, "episode": parsed_episode,
                    "position_validation": dict(validation),
                },
            }
        return ""

    def _plan_one(
        self,
        file: GuangYaFile,
        rel: str,
        rules: OrganizeRules,
        *,
        recognition_parent_path: str | None = None,
        parsed_override: tuple[int | None, int | None] | None = None,
        source_position_override: tuple[int | None, int | None] | None = None,
        directory_episode_evidence: DirectoryEpisodeEvidence | None = None,
        directory_identity_evidence: DirectoryEpisodeEvidence | None = None,
        directory_sequence_evidence: DirectoryEpisodeEvidence | None = None,
        directory_episode_member_count: int = 0,
        recognition_name: str = "",
        recognition_identity_only: bool = False,
        recognition_media_type_hint: str = "",
        match_override: MatchResult | None = None,
        directory_identity_attestation: dict[str, Any] | None = None,
        recognition_work_cache: dict[tuple[str, str, str, bool, str], MatchResult] | None = None,
        recognition_work_cache_key: tuple[str, str, str, bool, str] | None = None,
        task_runtime: OrganizeTaskRuntime | None = None,
        stats: dict | None = None,
        media_probe_cache_only: bool = False,
        media_probe_cached_payload: str = "",
        media_probe_cache_prefetched: bool = False,
        automatic: bool = False,
    ) -> OrganizePlan:
        match_name = (recognition_name or file.name)
        parent_path = rel if recognition_parent_path is None else recognition_parent_path
        manual_position_confirmed = bool(
            getattr(self.scraper, "manual_position_confirmed", False)
            and getattr(self.scraper, "episode_override", None) is not None
        )
        effective_parsed_override = None if manual_position_confirmed else parsed_override
        task_recognition_key = self._task_recognition_cache_key(
            recognition_name=match_name,
            parent_path=parent_path,
            media_type_hint=recognition_media_type_hint,
            rules=rules,
            automatic=automatic,
            trusted_match_override=match_override,
        ) if task_runtime is not None else None
        match = self._resolve_plan_match(
            file,
            rules,
            match_name=match_name,
            parent_path=parent_path,
            recognition_media_type_hint=recognition_media_type_hint,
            match_override=match_override,
            recognition_work_cache=recognition_work_cache,
            recognition_work_cache_key=recognition_work_cache_key,
            parsed_override=effective_parsed_override,
            task_runtime=task_runtime,
            task_recognition_key=task_recognition_key,
            stats=stats,
        )
        assert match is not None
        plan = OrganizePlan(
            file_id=file.file_id, original_name=file.name,
            original_path=rel, original_parent_id=file.parent_id,
            recognition_parent_path=parent_path,
            size=file.size, etag=file.etag, match=match,
        )
        if rules.nsfw_exclusive:
            self._record_nsfw_multipart(plan, rules)
            if plan.confirmation_constraint == "nsfw_multipart_conflict":
                return plan
            override_reader = self._declared_callable(self.scraper, "multipart_override")
            override = override_reader(file.name, parent_path) if callable(override_reader) else None
            if override is not None:
                index = int(override)
                if plan.multipart_index not in (None, index):
                    plan.require_confirmation(
                        f"顺序编号 CD{index} 与明确分段 CD{plan.multipart_index} 冲突，请人工核对",
                        constraint="nsfw_multipart_conflict",
                    )
                    return plan
                plan.multipart_index = index
                plan.multipart_token = f"CD{index}"
                plan.multipart_ambiguous = False
        identity = self._assess_plan_identity(
            plan, rules, match_name=match_name, parent_path=parent_path,
            recognition_media_type_hint=recognition_media_type_hint,
            parsed_override=parsed_override, source_position_override=source_position_override,
            directory_episode_evidence=directory_episode_evidence,
            directory_episode_member_count=directory_episode_member_count,
            recognition_identity_only=recognition_identity_only,
            directory_identity_attestation=directory_identity_attestation, automatic=automatic,
        )
        if identity is None:
            return plan
        position = self._resolve_plan_position(
            plan, file, rules, parent_path=parent_path, identity=identity,
            parsed_override=parsed_override, effective_parsed_override=effective_parsed_override,
            source_position_override=source_position_override,
            directory_episode_evidence=directory_episode_evidence,
            directory_sequence_evidence=directory_sequence_evidence,
            directory_episode_member_count=directory_episode_member_count,
            manual_position_confirmed=manual_position_confirmed, automatic=automatic,
        )
        if position is None:
            return plan
        identity_error = self._verify_plan_identity_evidence(
            plan, position, identity, recognition_identity_only=recognition_identity_only,
            directory_identity_evidence=directory_identity_evidence,
            directory_episode_evidence=directory_episode_evidence,
        )
        if identity_error:
            plan.require_confirmation(identity_error)
            plan.season, plan.episode = position.parsed["season"], position.parsed["episode"]
            return plan
        self._populate_move_plan(
            plan, file, rules, match, position.detail, position.parsed,
            parsed_season=position.parsed["season"], automatic=automatic,
            media_probe_cache_only=media_probe_cache_only,
            media_probe_cached_payload=media_probe_cached_payload,
            media_probe_cache_prefetched=media_probe_cache_prefetched,
        )
        if (
            self._match_provider(match) == "tmdb" and match.tmdb_id
            and str(position.detail.get("id") or "") == match.tmdb_id
            and position.validation and position.validation.get("passed")
            and position.validation.get("reason") == "episode_verified"
            and (plan.source_season, plan.source_episode) == (plan.season, plan.episode)
        ):
            plan.archive_episode_detail = position.detail
        plan.action = "move"
        return plan

    def _companions_for_plan(self, plan: OrganizePlan,
                             candidates: list[GuangYaFile]) -> list[GuangYaFile]:
        """仅选择与当前视频 basename 明确相关的字幕和元数据。"""
        video_stem = normalized_stem(plan.original_name)
        matched = []
        for item in candidates:
            metadata_stem = normalized_stem(item.name)
            exact_match = metadata_stem == video_stem
            suffix = (
                metadata_stem[len(video_stem):]
                if video_stem and metadata_stem.startswith(video_stem)
                else ""
            )
            semantic_image_match = (
                media_role(item.name) == "image"
                and suffix in MEDIA_ARTWORK_SUFFIXES
            )
            if exact_match or semantic_image_match:
                matched.append(item)
        return matched

    def _replacement_verification_snapshot(
        self, target_id: str, old_file_id: str, new_file_id: str,
        *, attempts: int = 3,
    ) -> tuple[list[GuangYaFile], GuangYaFile | None, GuangYaFile | None]:
        """短暂重读云端目录，吸收移动后的最终一致性延迟。"""
        refreshed: list[GuangYaFile] = []
        old_detail = None
        new_detail = None
        file_info = getattr(self.client, "file_info", None)
        for attempt in range(max(1, attempts)):
            refreshed = self.client.list_dir(target_id)
            old_detail = self.client.file_info(old_file_id) if callable(file_info) else None
            new_detail = self.client.file_info(new_file_id) if callable(file_info) else None
            visible_ids = {item.file_id for item in refreshed}
            if old_file_id in visible_ids and new_file_id in visible_ids:
                break
            if attempt + 1 < attempts:
                time.sleep(0.15 * (attempt + 1))
        return refreshed, old_detail, new_detail

    @staticmethod
    def _release_fields(release_parse: object) -> dict[str, Any]:
        return {
            "title": str(getattr(release_parse, "title", "") or ""),
            "year": str(getattr(release_parse, "year", "") or ""),
            "type": str(getattr(release_parse, "media_type", "") or ""),
            "tmdb_id": str(getattr(release_parse, "tmdb_id", "") or ""),
            "season": normalize_media_number(
                getattr(release_parse, "effective_season", None)
            ),
            "episode": normalize_media_number(
                getattr(release_parse, "effective_episode", None)
            ),
        }

    def _parse_media_fields(self, name: str) -> dict[str, Any]:
        if self._scraper is None:
            return {}
        try:
            return self._release_fields(self._scraper.parse_media(name))
        except (AttributeError, TypeError, ValueError):
            return {}

    def _parse_existing_media_fields(self, name: str) -> dict[str, Any]:
        scraper = self._scraper
        if scraper is None:
            return {}
        parser = getattr(scraper, "parse_existing_media", None)
        try:
            parsed = parser(name) if callable(parser) else scraper.parse_media(name)
            fields = self._release_fields(parsed)
        except (AttributeError, TypeError, ValueError):
            return self._parse_media_fields(name) if callable(parser) else {}
        if fields["type"] == "tv":
            # 独立文件名标题已去除发布组，保留原解析的位置与版本字段。
            context = getattr(parsed, "context", None)
            fields["title"] = getattr(context, "filename_title", "") or fields["title"]
        return fields

    def _season_episode_inventory(
        self,
        files: list[GuangYaFile],
        rules: OrganizeRules,
        *,
        season: int | None,
    ) -> list[int] | None:
        """从已缓存的归档季目录得到真实集号；不增加云盘请求。"""
        if season is None:
            return None
        episodes: set[int] = set()
        for item in files:
            if item.is_dir:
                continue
            extension = item.name.rsplit(".", 1)[-1].lower() if "." in item.name else ""
            if extension not in self.video_exts(rules):
                continue
            parsed = self._parse_existing_media_fields(item.name)
            parsed_season = normalize_media_number(parsed.get("season"))
            parsed_episode = normalize_media_number(parsed.get("episode"))
            if parsed_episode is None or parsed_episode <= 0:
                continue
            if parsed_season is not None and parsed_season != season:
                continue
            episodes.add(parsed_episode)
        return sorted(episodes)

    def _compare_media_identity(
        self, plan: OrganizePlan, candidate: GuangYaFile, rules: OrganizeRules,
        *, parsed_fields: dict | None = None,
    ) -> Literal["same", "unrelated", "conflict"]:
        """同一剧集位置的明确作品矛盾阻止仲裁，其它位置不参与。"""
        match = plan.match
        ext = candidate.name.rsplit(".", 1)[-1].lower() if "." in candidate.name else ""
        if match is None or candidate.is_dir or ext not in self.video_exts(rules):
            return "unrelated"
        is_tv = match.media_type == "tv"
        if is_tv:
            if plan.season is None or plan.episode is None:
                return "unrelated"
        else:
            # 片名本身可包含 Interview / Extras；仅在已知片名之外判断花絮标记。
            title = build_context(title=match.title, year=match.year).title
            title_pattern = r"[ ._-]+".join(
                re.escape(part) for part in re.split(r"[ ._-]+", title)
            )
            auxiliary_name = re.sub(
                rf"^{title_pattern}(?=$|[\W_])", "", candidate.name,
                count=1, flags=re.IGNORECASE,
            )
            auxiliary = re.search(
                r"(?i)(?:^|[._ \-])(?:trailer|teaser|sample|preview|"
                r"behind[._ \-]*the[._ \-]*scenes|deleted[._ \-]*scenes?|"
                r"featurettes?|extras?|interviews?|花絮|预告|彩蛋)"
                r"(?:[._ \-]|$)",
                auxiliary_name,
            )
            if auxiliary:
                return "unrelated"
            from app.modules.naming import movie_part_position

            candidate_part, ambiguous = movie_part_position(candidate.name, title=title, metadata=match.metadata)
            if ambiguous or plan.multipart_ambiguous:
                return "unrelated"
            incoming_part = plan.multipart_index
            if incoming_part is None:
                incoming_part, ambiguous = movie_part_position(
                    plan.new_name or plan.original_name, title=title, metadata=match.metadata,
                )
                if ambiguous:
                    return "unrelated"
            if incoming_part != candidate_part:
                return "unrelated"
            if self._match_provider(match) in {"metatube", "clean_title"}:
                # 成人媒体目录已由 provider + 番号身份隔离；目录内未分段视频
                # 视为同一作品的版本候选，继续沿用现有冲突策略。
                return "same"

        fields = (
            parsed_fields if parsed_fields is not None
            else self._parse_existing_media_fields(candidate.name)
        )
        if is_tv and (fields.get("season"), fields.get("episode")) != (plan.season, plan.episode):
            return "unrelated"

        # 归档命名模板允许作品标记紧贴年份或集号，例如 S03E09{tmdb-123}。
        marker_id, marker_conflict = _resolve_explicit_tmdb_marker(
            candidate.name.translate(_ARCHIVE_MARKER_BOUNDARIES)
        )
        parsed_id = str(fields.get("tmdb_id") or "").strip()
        if marker_conflict or marker_id or parsed_id:
            ids = {marker_id, parsed_id} - {""}
            candidate_type = str(fields.get("type") or fields.get("media_type") or "").lower()
            expected_type = (match.media_type or "movie").lower()
            type_matches = candidate_type not in {"movie", "tv"} or candidate_type == expected_type
            if not marker_conflict and ids == {match.tmdb_id} and type_matches:
                return "same"
            return "conflict" if is_tv else "unrelated"

        if is_tv:
            return "conflict" if self._tv_archive_identity_conflicts(plan, match, candidate.name, fields) else "same"

        planned = self._parse_media_fields(plan.new_name or plan.original_name)
        title = normalized_stem(str(planned.get("title") or match.title or ""))
        candidate_title = str(fields.get("title") or "")
        title_matches = (
            normalized_stem(candidate_title) == title if candidate_title
            else bool(title and normalized_stem(candidate.name).startswith(title))
        )
        year = str(fields.get("year") or "")
        if not year:
            year_match = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", candidate.name)
            year = year_match.group(1) if year_match else ""
        planned_year = str(planned.get("year") or match.year or plan.year or "")
        return "same" if match.tmdb_id and title_matches and year and year == planned_year else "unrelated"

    def _tv_archive_identity_conflicts(
        self, plan: OrganizePlan, match: MatchResult, name: str, fields: dict,
    ) -> bool:
        """仅使用已解析的标题、年份和当前作品已有的详情，不发起额外识别。"""
        detail = plan.archive_episode_detail or self._detail_cache.get((match.tmdb_id, "tv"), {})
        if not match.tmdb_id or str(detail.get("id") or "") != match.tmdb_id:
            detail = {}
        year = str(fields.get("year") or "").strip()
        planned_year = (match.year or plan.year or "").strip()
        if (
            year != planned_year
            and re.fullmatch(r"(?:19|20)\d{2}", year)
            and re.fullmatch(r"(?:19|20)\d{2}", planned_year)
            and not _source_year_matches_tmdb(detail, "tv", year, target_season=plan.season)[0]
        ):
            return True

        title = _normalize_media_identity(fields.get("title"))
        if (
            title == _normalize_media_identity(match.title) or title.isdigit()
            or title in _GENERIC_FILENAME_IDENTITY_HINTS or _low_information_query(title)
        ):
            return False
        # 某些旧文件以 SxxExx 开头，后面的分集名不能当成作品名。
        position = _STRUCTURED_EPISODE_POSITION.search(name)
        if position and title not in _normalize_media_identity(name[:position.start()]):
            return False
        titles = {
            _normalize_media_identity(value)
            for value in (
                match.title, match.metadata.get("original_title"), match.metadata.get("original_name"),
                detail.get("name"), detail.get("original_name"),
                *tmdb_alias_values(match.metadata), *tmdb_alias_values(detail),
            )
            if value
        }
        for candidate in match.candidates:
            if match.tmdb_id and candidate.tmdb_id == match.tmdb_id and candidate.media_type in {"", "tv"}:
                titles.update(_normalize_media_identity(value) for value in (
                    candidate.title, candidate.original_title, *candidate.aliases,
                ) if value)
        titles.discard("")
        return bool(titles and title not in titles)

    def _best_same_variant(
        self,
        candidates: list[GuangYaFile],
        rules: OrganizeRules,
        evidence_names: dict[str, str] | None = None,
    ) -> GuangYaFile:
        """从同版本候选中按既有评分、大小和稳定 file-id 选择当前赢家。"""
        ordered = sorted(candidates, key=lambda item: item.file_id)
        winner = ordered[0]
        evidence_names = evidence_names or {}
        for candidate in ordered[1:]:
            if self.should_replace(
                winner,
                candidate,
                candidate.name,
                rules,
                existing_evidence=evidence_names.get(winner.file_id, winner.name),
                incoming_evidence=evidence_names.get(candidate.file_id, candidate.name),
            ):
                winner = candidate
        return winner

    def _prime_existing_variant_cache(
        self,
        files: list[GuangYaFile],
        rules: OrganizeRules,
        evidence_names: dict[str, str] | None = None,
    ) -> tuple[int, int]:
        """批量预热目标文件版本缓存；失败时保留逐文件读取兜底。"""
        if not rules.media_probe_enabled:
            return 0, 0
        evidence_names = evidence_names or {}
        candidates: list[tuple[GuangYaFile, str, tuple[str, str, int, str]]] = []
        pending_versions: list[tuple[str, str, int]] = []
        for file in files:
            if file.is_dir or not file.etag or not file.size:
                continue
            evidence = (evidence_names.get(file.file_id) or file.name)
            cache_key = (
                file.file_id, (file.etag or ""), (file.size or 0), evidence
            )
            if cache_key in self._existing_variant_cache:
                continue
            candidates.append((file, evidence, cache_key))
            version_key = cache_key[:3]
            if version_key not in self._media_probe_cache_checked:
                pending_versions.append(version_key)
        batches = 0
        hits = 0
        if pending_versions:
            try:
                cached_payloads = media_probe_repo.get_media_probe_cache_many(
                    pending_versions, allow_fingerprint_fallback=True
                )
                batches = 1
                self._media_probe_cache_checked.update(pending_versions)
                self._media_probe_payload_cache.update(cached_payloads)
                hits = len(cached_payloads)
            except Exception as exc:
                logger.warning(
                    "批量预热目标媒体规格失败，回退逐文件读取 type=%s",
                    type(exc).__name__,
                )
                return 0, 0
        for _file, evidence, cache_key in candidates:
            payload = self._media_probe_payload_cache.get(cache_key[:3], "")
            try:
                profile = json.loads(payload) if payload else None
            except (TypeError, ValueError):
                profile = None
            self._existing_variant_cache[cache_key] = classify_variant(
                evidence, profile if isinstance(profile, dict) else None
            )
        return batches, hits

    def _existing_variant(
        self,
        file: GuangYaFile,
        rules: OrganizeRules,
        evidence_name: str = "",
    ) -> MediaVariant:
        evidence = (evidence_name or file.name)
        version_key = (
            file.file_id, (file.etag or ""), (file.size or 0)
        )
        cache_key = (*version_key, evidence)
        cached_variant = self._existing_variant_cache.get(cache_key)
        if cached_variant is not None:
            return cached_variant
        profile = None
        if rules.media_probe_enabled and file.etag and file.size:
            if version_key not in self._media_probe_cache_checked:
                cached = get_media_probe_cache(
                    *version_key, allow_fingerprint_fallback=True
                )
                self._media_probe_cache_checked.add(version_key)
                if cached:
                    self._media_probe_payload_cache[version_key] = cached
            cached = self._media_probe_payload_cache.get(version_key, "")
            if cached:
                try:
                    payload = json.loads(cached)
                    profile = payload if isinstance(payload, dict) else None
                except (TypeError, ValueError):
                    profile = None
        variant = classify_variant(evidence, profile)
        self._existing_variant_cache[cache_key] = variant
        return variant

    def _resolve_variant_conflict(
        self,
        plan: OrganizePlan,
        target_files: list[GuangYaFile],
        rules: OrganizeRules,
        evidence_names: dict[str, str] | None = None,
        *, identity_index: _ConflictIdentityIndex | None = None,
    ) -> tuple[GuangYaFile | None, str, str]:
        """用同一判定仲裁版本，身份不一致时仅返回阻止继续写入的文件。"""
        incoming = GuangYaFile(
            file_id=plan.file_id,
            name=plan.original_name,
            is_dir=False,
            size=plan.size,
            etag=plan.etag,
        )
        evidence_names = evidence_names or {}
        same_variant: list[GuangYaFile] = []
        coexist_count = 0
        candidates = identity_index.candidates(plan) if identity_index is not None else target_files
        for candidate in candidates:
            # 归档目录被再次作为待整理来源时，目标列表可能包含计划文件自身。
            # 自身绝不能参与版本替换，否则会把同一 file_id 当旧版本回收。
            if (
                plan.file_id
                and (candidate.file_id or "") == plan.file_id
            ):
                continue
            identity = self._compare_media_identity(
                plan, candidate, rules,
                parsed_fields=identity_index.fields.get(candidate.file_id, {}) if identity_index is not None else None,
            )
            if identity == "conflict":
                return candidate, "identity_blocked", (
                    f"目标目录同季同集文件的作品身份与当前剧集冲突：{candidate.name}，请人工核对"
                )
            if identity == "unrelated":
                continue
            existing_variant = self._existing_variant(
                candidate,
                rules,
                evidence_names.get(candidate.file_id, candidate.name),
            )
            if variants_can_coexist(existing_variant, plan.variant, rules):
                coexist_count += 1
            else:
                same_variant.append(candidate)

        if same_variant:
            existing = self._best_same_variant(same_variant, rules, evidence_names)
            if self.should_replace(
                existing,
                incoming,
                plan.new_name,
                rules,
                existing_evidence=evidence_names.get(existing.file_id, existing.name),
                incoming_evidence=f"{plan.original_name} {plan.new_name}",
            ):
                return existing, "replace", "同版本仍按冲突策略处理：新文件胜出并替换现有版本"
            return existing, "skip", "同版本仍按冲突策略处理：保留现有版本"
        if coexist_count:
            return None, "coexist", "不同版本允许共存；同版本仍按冲突策略处理"
        return None, "new", "未发现同媒体版本，可直接归档；同版本仍按冲突策略处理"

    def _find_existing_dir_chain(
        self, root_id: str, path: str,
        listing_cache: dict[str, list[GuangYaFile]] | None = None,
    ) -> str | None:
        """只按目标路径逐层读取；预览可复用公共祖先列表，执行仍会重新读取。"""
        current = root_id
        for part in (item for item in path.split("/") if item):
            entries = None if listing_cache is None else listing_cache.get(current)
            if entries is None:
                entries = self.client.list_dir(current)
                if listing_cache is not None:
                    listing_cache[current] = entries
            matches = [
                item for item in entries
                if item.is_dir and item.name == part
            ]
            if not matches:
                return None
            if len(matches) > 1:
                raise DirectoryScrapeConflictError(
                    f"归档目标存在重复同名目录：{part}，请先在网盘中合并或更名"
                )
            current = matches[0].file_id
        return current

    @staticmethod
    def _directory_identity_key(provider: str, external_id: str, *number_sources: str) -> str:
        """仅目录守卫按明确单番号合并跨源身份；缺失或歧义时保留精确来源。"""
        if not provider or not external_id:
            return ""
        if provider in {"metatube", "clean_title"}:
            from app.modules.nsfw import clean_nsfw_release_text, extract_nsfw_identifier
            for source in number_sources:
                # 只接受前导归档 token，不能把剧情中引用的其他番号当身份。
                head = re.split(r"[^A-Za-z0-9._-]", source.strip(), maxsplit=1)[0]
                identifier = extract_nsfw_identifier(head)
                if identifier is not None and head.upper().startswith(identifier.matched_text.upper()):
                    # 展示标题/文件名可能并列多个番号，不能把前导番号误当唯一身份。
                    # metadata.number按调用方顺序先核验；明确单值仍优先于后续展示文字。
                    remaining = clean_nsfw_release_text(source)
                    while (other := extract_nsfw_identifier(remaining)) is not None:
                        if other.code != identifier.code:
                            return f"{provider}:{external_id}"
                        remaining = clean_nsfw_release_text(remaining.replace(other.matched_text, " ", 1))
                    return f"nsfw:{identifier.code}"
        return f"{provider}:{external_id}"

    @classmethod
    def _plan_identity(cls, plan: OrganizePlan) -> tuple[str, str]:
        match = plan.match or MatchResult()
        return (match.media_type or ""), cls._directory_identity_key(
            cls._match_provider(match), cls._match_external_id(match),
            str(match.metadata.get("number") or ""), match.title,
        )

    @staticmethod
    def _identity_marker(path: str) -> str:
        match = re.search(
            r"[\{\(]((?:tmdb-\d+)|(?:(?:metatube|clean_title)-[A-Za-z0-9._-]+))[\}\)]",
            (path or ""), re.IGNORECASE,
        )
        return "{" + match.group(1).lower() + "}" if match else ""

    def _historical_root_identities(self, media_root_path: str) -> set[tuple[str, str]]:
        prefix = (media_root_path or "").strip("/")
        if not prefix:
            return set()
        result: set[tuple[str, str]] = set()
        for row in db.list_organize_root_identities(prefix):
            media_type = str(row["media_type"] or "")
            provider = str(row["provider"] or "").strip().lower() if "provider" in row.keys() else ""
            external_id = str(row["external_id"] or "").strip() if "external_id" in row.keys() else ""
            tmdb_id = str(row["tmdb_id"] or "").strip()
            if not provider and tmdb_id:
                provider, external_id = "tmdb", tmdb_id
            if media_type and provider and external_id:
                result.add((media_type, self._directory_identity_key(
                    provider, external_id, str(row["title"] or ""), str(row["current_name"] or ""),
                )))
        return result

    def _identity_guard_reason(
        self,
        plan: OrganizePlan,
        batch_bindings: dict[str, tuple[str, str]],
        history_cache: dict[str, set[tuple[str, str]]],
        identity_history_loader: Callable[
            [OrganizePlan], set[tuple[str, str]]
        ] | None = None,
    ) -> str:
        if not plan.identity_guard_required or not plan.media_root_path:
            return ""
        identity = self._plan_identity(plan)
        if not all(identity):
            return "目录模板未包含媒体身份标识，且当前媒体身份不完整，已阻止归档"
        # 历史缺少归档番号时，仍只能接受原有精确来源身份。
        identities = {identity, (identity[0], self._match_identity_key(plan.match))}
        bound = batch_bindings.get(plan.media_root_path)
        if bound and bound not in identities:
            return "目录模板未包含媒体身份标识，同名目录对应不同媒体，已阻止混入"
        marker = self._identity_marker(plan.media_root_path)
        expected_marker = self._match_identity_tag(plan.match).lower()
        if marker and expected_marker and marker != expected_marker:
            return "目标目录媒体身份标识与当前媒体不一致，已阻止混入"
        if plan.media_root_path not in history_cache:
            if identity_history_loader is None:
                known_identities = self._historical_root_identities(
                    plan.media_root_path
                )
            else:
                known_identities = identity_history_loader(plan)
            history_cache[plan.media_root_path] = set(known_identities or set())
        known = history_cache[plan.media_root_path]
        if any(existing not in identities for existing in known):
            return "历史整理记录显示该目录属于其他媒体，已阻止混入"
        batch_bindings[plan.media_root_path] = identity
        return ""

    def _apply_identity_guards(
        self,
        plans: list[OrganizePlan],
        *,
        identity_history_loader: Callable[
            [OrganizePlan], set[tuple[str, str]]
        ] | None = None,
    ) -> None:
        batch_bindings: dict[str, tuple[str, str]] = {}
        history_cache: dict[str, set[tuple[str, str]]] = {}
        for plan in plans:
            if plan.action != "move":
                continue
            reason = self._identity_guard_reason(
                plan, batch_bindings, history_cache, identity_history_loader,
            )
            if not reason:
                continue
            plan.action = "conflict"
            plan.conflict_decision = "identity_blocked"
            plan.conflict_note = reason
            plan.note = reason

    def _preview_conflicts_with_inventory(
        self,
        plans: list[OrganizePlan],
        rules: OrganizeRules,
        inventory_loader: Callable[
            [OrganizePlan], tuple[str | None, list[GuangYaFile], dict[str, str]]
        ],
        *,
        identity_history_loader: Callable[
            [OrganizePlan], set[tuple[str, str]]
        ] | None = None,
        preview_runtime: OrganizeTaskRuntime | None = None,
    ) -> None:
        """使用来源适配器提供的只读目标库存执行统一冲突仲裁。"""
        self._apply_identity_guards(
            plans, identity_history_loader=identity_history_loader,
        )
        inventory_cache: dict[
            tuple[str, str], tuple[str | None, list[GuangYaFile], dict[str, str]]
        ] = preview_runtime.preview_inventories if preview_runtime is not None else {}
        # 只撤销同一来源尚未提交的虚拟计划。跨来源前序赢家已提交，后来者只能替换。
        batch_plans_by_file_id: dict[str, OrganizePlan] = {}
        identity_indexes: dict[tuple[str, str], _ConflictIdentityIndex] = (
            preview_runtime.preview_identity_indexes if preview_runtime is not None else {}
        )
        for plan in plans:
            if plan.action != "move":
                continue
            try:
                inventory_key = OrganizeTaskRuntime.target_path_key(rules.target_dir_id, plan.target_path)
                cached_inventory = inventory_cache.get(inventory_key)
                if cached_inventory is None:
                    target_id, loaded_files, loaded_evidence = inventory_loader(plan)
                    target_files = list(loaded_files or [])
                    evidence_names = dict(loaded_evidence or {})
                    self._prime_existing_variant_cache(
                        target_files, rules, evidence_names
                    )
                    cached_inventory = (
                        target_id, target_files, evidence_names
                    )
                    identity_indexes[inventory_key] = _ConflictIdentityIndex(
                        target_files, self._parse_existing_media_fields, self.video_exts(rules),
                    )
                    inventory_cache[inventory_key] = cached_inventory
                target_id, target_files, evidence_names = cached_inventory
                if (
                    plan.original_parent_id
                    and target_id
                    and plan.original_parent_id == target_id
                ):
                    note = "文件已位于目标目录，未执行重复移动、覆盖或回收"
                    plan.action = "skip"
                    plan.conflict_decision = "already_organized"
                    plan.conflict_note = note
                    plan.note = note
                    continue
                existing, decision, note = self._resolve_variant_conflict(
                    plan, target_files, rules, evidence_names,
                    identity_index=identity_indexes[inventory_key],
                )
                plan.conflict_decision = decision
                plan.conflict_note = note
                if decision == "identity_blocked":
                    # 目标冲突只属于当前集，不能修改共享的作品识别结果。
                    plan.match = copy.deepcopy(plan.match)
                    plan.require_confirmation(note, constraint="target_episode_identity_conflict")
                    continue
                previous_plan = (
                    batch_plans_by_file_id.get(existing.file_id or "")
                    if existing is not None else None
                )
                if previous_plan is None:
                    plan.conflict_existing_id = (
                        existing.file_id if existing is not None else ""
                    )
                    plan.conflict_existing_name = (
                        existing.name if existing is not None else ""
                    )
                else:
                    # 批内候选只是只读仲裁时加入的虚拟库存，绝不能作为本地
                    # 事务的 retire_target。当前胜出者继承上一胜出者面对的真实
                    # 目标库存语义；目标库原本为空时继续保持 new/coexist。
                    plan.conflict_existing_id = previous_plan.conflict_existing_id
                    plan.conflict_existing_name = previous_plan.conflict_existing_name
                    if decision == "replace":
                        inherited = previous_plan.conflict_decision
                        plan.conflict_decision = (
                            inherited
                            if inherited in {"new", "coexist", "replace"}
                            else "new"
                        )
                        plan.conflict_note = (
                            f"{previous_plan.conflict_note}；批内同版本由当前更优版本胜出"
                            if previous_plan.conflict_note
                            else "批内同版本由当前更优版本胜出"
                        )
                if decision == "skip":
                    plan.action = "skip"
                    plan.note = note
                    if previous_plan is not None:
                        plan.conflict_existing_id = ""
                        plan.conflict_existing_name = ""
                elif decision in {"new", "coexist", "replace"}:
                    if existing is not None:
                        if previous_plan is not None:
                            batch_plans_by_file_id.pop(existing.file_id, None)
                            previous_plan.action = "skip"
                            previous_plan.conflict_decision = "batch_superseded"
                            previous_plan.conflict_note = (
                                "批内同版本冲突：由更优版本胜出，"
                                "未执行云盘写入或本地文件事务"
                            )
                            previous_plan.note = previous_plan.conflict_note
                        identity_indexes[inventory_key].remove(existing.file_id)
                        target_files[:] = [
                            item for item in target_files
                            if item.file_id != existing.file_id
                        ]
                        evidence_names.pop(existing.file_id, None)
                    target_files.append(GuangYaFile(
                        file_id=plan.file_id,
                        name=plan.new_name or plan.original_name,
                        is_dir=False,
                        size=plan.size,
                        etag=plan.etag,
                        parent_id=target_id or "0",
                    ))
                    identity_indexes[inventory_key].add(target_files[-1], plan)
                    evidence_names[plan.file_id] = (
                        f"{plan.original_name} {plan.new_name}"
                    )
                    batch_plans_by_file_id[plan.file_id] = plan
            except Exception as exc:
                logger.error(
                    "目标版本扫描失败 target_path=%s type=%s",
                    plan.target_path,
                    type(exc).__name__,
                )
                plan.action = "conflict"
                plan.conflict_decision = "blocked"
                plan.conflict_note = "目标版本扫描失败，禁止替换"
                plan.note = plan.conflict_note

        if preview_runtime is not None:
            # 只把最终可归档计划视作前序来源的成功提交；落选或阻止的身份不占目录。
            for plan in plans:
                if plan.action == "move" and plan.identity_guard_required and plan.media_root_path:
                    preview_runtime.remember_root_identity(plan.media_root_path, self._plan_identity(plan))

    def _preview_conflicts(self, plans: list[OrganizePlan], rules: OrganizeRules) -> None:
        """按计划涉及的光鸭目标目录做有界只读检查。"""
        directory_cache: dict[
            str, tuple[str | None, list[GuangYaFile], dict[str, str]]
        ] = {}
        listing_cache: dict[str, list[GuangYaFile]] = {}

        def load_inventory(
            plan: OrganizePlan,
        ) -> tuple[str | None, list[GuangYaFile], dict[str, str]]:
            cached = directory_cache.get(plan.target_path)
            if cached is not None:
                return cached
            target_id = self._find_existing_dir_chain(
                rules.target_dir_id, plan.target_path, listing_cache
            )
            if target_id:
                target_files = listing_cache.get(target_id)
                if target_files is None:
                    target_files = self.client.list_dir(target_id)
                    listing_cache[target_id] = target_files
            else:
                target_files = []
            evidence_names = {
                item.file_id: item.name for item in target_files if not item.is_dir
            }
            result = (target_id, target_files, evidence_names)
            directory_cache[plan.target_path] = result
            return result

        self._preview_conflicts_with_inventory(plans, rules, load_inventory)
        from app.modules.organize_postprocess import duplicate_cleanup_preview_notes

        for plan in plans:
            for key, value in duplicate_cleanup_preview_notes(plan, rules).items():
                setattr(plan, key, value)

    def _verify_remote_snapshot(self, expected: GuangYaFile, *, role: str) -> GuangYaFile:
        """在第一次写操作前复核远端对象，拒绝使用过期扫描快照。"""
        file_info = getattr(self.client, "file_info", None)
        if not callable(file_info):
            # 兼容只实现最小移动接口的自定义适配器；官方光鸭客户端始终
            # 提供 file_info，因此生产链路仍执行严格复核。
            log_throttled(
                logger, logging.WARNING, "organize-client-file-info-missing",
                "远端客户端不支持 file_info，无法执行写前快照复核",
            )
            return expected
        try:
            current = file_info(expected.file_id)
        except Exception as exc:
            raise DirectoryScrapeConflictError(
                f"{role}状态复核失败，请刷新目录后重试"
            ) from exc
        if current is not None and not isinstance(current, GuangYaFile):
            log_throttled(
                logger, logging.WARNING, "organize-client-file-info-invalid",
                "远端客户端 file_info 返回未知类型，无法执行写前快照复核",
            )
            return expected
        return validate_source_snapshot(expected, current, role=role)

    @staticmethod
    def _write_organize_audit(
        log_args: tuple,
        log_kwargs: dict,
        items: list[dict],
    ) -> int:
        """用一个 SQLite 事务写入主日志和明细；明细异常时保留不完整审计。"""
        item_error: Exception | None = None
        with db.get_conn() as conn:
            log_id = add_organize_log(*log_args, **log_kwargs, _conn=conn)
            try:
                add_organize_log_items(log_id, items, _conn=conn)
                if (len(log_args) >= 5 and str(log_args[4] or "") == "success"
                        and not str(log_kwargs.get("operation_token") or "").startswith("recognition-confirm:")):
                    conn.execute("SAVEPOINT organize_confirmation_settlement")
                    try:
                        db.resolve_pending_organize_logs(
                            str(log_args[0] or ""),
                            str(log_args[3] or ""),
                            before_log_id=log_id,
                            _conn=conn,
                        )
                        from app.repositories.organize_history import reconcile_reorganized_confirmations

                        reconcile_reorganized_confirmations(file_ids=[str(log_args[3])], conn=conn)
                    except Exception as resolve_exc:
                        conn.execute("ROLLBACK TO organize_confirmation_settlement")
                        # 前置待确认记录的展示结算不能反向污染已经成功的
                        # 云端移动；时间线仍可通过兼容查询折叠旧记录。
                        logger.warning(
                            "结算人工确认前置日志失败 log_id=%s type=%s",
                            log_id,
                            type(resolve_exc).__name__,
                        )
                    finally:
                        conn.execute("RELEASE organize_confirmation_settlement")
            except Exception as exc:
                item_error = exc
                try:
                    conn.execute(
                        "UPDATE organize_log SET legacy_incomplete=1,error=?,updated_at=? WHERE id=?",
                        ("操作明细写入失败，请人工核对", db.now(), log_id),
                    )
                except Exception as mark_exc:
                    # 主日志可能由兼容适配器或测试替身写入；保留原始
                    # 明细异常与 log_id，让外层使用公共更新接口兜底标记。
                    logger.warning(
                        "事务内标记整理审计不完整失败 type=%s",
                        type(mark_exc).__name__,
                    )
        if item_error is not None:
            raise _OrganizeAuditWriteError(log_id, item_error)
        return log_id

    @overload
    def clean_empty_dirs(
        self, source_dir_id: str, *, with_report: Literal[True],
        with_diagnostics: bool = False, protected_source_ids: set[str] | None = None,
    ) -> dict[str, Any]: ...

    @overload
    def clean_empty_dirs(
        self, source_dir_id: str, *, with_report: Literal[False] = False,
        with_diagnostics: bool = False, protected_source_ids: set[str] | None = None,
    ) -> int: ...

    @overload
    def clean_empty_dirs(
        self, source_dir_id: str, *, with_report: bool,
        with_diagnostics: bool = False, protected_source_ids: set[str] | None = None,
    ) -> int | dict[str, Any]: ...

    def clean_empty_dirs(
        self,
        source_dir_id: str,
        *,
        with_report: bool = False,
        with_diagnostics: bool = False,
        protected_source_ids: set[str] | None = None,
    ) -> int | dict:
        """安全扫描并清理空子目录；扫描不完整时不执行任何删除。"""
        scanned_dirs: list[tuple[str, int, str, int]] = []
        scan_failures = 0
        protected_seen: set[str] = set()
        protected = {item for item in (protected_source_ids or set()) if item}
        protected.add(source_dir_id)
        traversal = TraversalBudget(*self._traversal_limits)

        def scan(dir_id: str, depth: int) -> bool:
            nonlocal scan_failures
            if not traversal.enter(dir_id, depth):
                return True
            try:
                files = self.client.list_dir(dir_id)
                traversal.consume_entries(len(files))
            except TraversalLimitExceeded:
                raise
            except Exception as exc:
                scan_failures += 1
                logger.warning(
                    "扫描空目录失败 dir_id=%s type=%s",
                    dir_id, type(exc).__name__,
                )
                return False
            for item in files:
                if item.is_dir:
                    child_id = str(item.file_id or "").strip()
                    if not child_id:
                        continue
                    if child_id in protected:
                        protected_seen.add(child_id)
                        continue
                    if not scan(child_id, depth + 1):
                        return False
                    try:
                        updated_at = max(0, int(getattr(item, "updated_at", 0) or 0))
                    except (TypeError, ValueError):
                        updated_at = 0
                    scanned_dirs.append((
                        child_id,
                        depth + 1,
                        str(getattr(item, "etag", "") or ""),
                        updated_at,
                    ))
            return True

        scan_complete = False
        try:
            scan_complete = scan(source_dir_id, 0)
        except TraversalLimitExceeded as exc:
            logger.warning(
                "空目录扫描触发安全预算 kind=%s limit=%s dirs=%s entries=%s",
                exc.kind, exc.limit, traversal.directories, traversal.entries,
            )
            raise RuntimeError(
                "空目录扫描超过安全上限，未执行清理；请缩小来源范围后重试"
            ) from exc
        if not scan_complete:
            report: dict[str, Any] = {
                "cleaned": 0,
                "delete_failures": 0,
                "scan_failures": max(1, scan_failures),
            }
            if with_report:
                if with_diagnostics:
                    report.update(scanned=traversal.directories, reasons=["目录扫描不完整，未执行清理"])
                return report
            raise RuntimeError("空目录扫描不完整，未执行清理")
        report = self._clean_empty_dirs_report(
            scanned_dirs,
            protected_source_ids=protected,
            source_dir_id=source_dir_id,
        )
        if with_report and with_diagnostics:
            report["scanned"] = traversal.directories
            report["scan_failures"] = scan_failures
            report["protected"] = int(report.get("protected", 0) or 0) + len(protected_seen)
            report["_protected_directory_ids"] = sorted(protected_seen)
            if protected_seen:
                scope_reason = f"{len(protected_seen)} 个下载隔离或来源根目录按保护规则跳过"
                report["_protected_scope_reason"] = scope_reason
                report.setdefault("reasons", []).append(scope_reason)
            if not report.get("cleaned") and not report.get("reasons"):
                report["reasons"] = ["未发现可清理的空子目录；所选来源根目录按规则保留"]
            return report
        if with_report:
            # 保持公共 clean_empty_dirs() 的历史返回合同稳定；整理主链路需要的
            # 细分保留原因由内部 _clean_empty_dirs_report() 消费，避免 Agent/API
            # 调用方因新增诊断字段发生严格字典比较回归。
            return {
                "cleaned": int(report.get("cleaned", 0) or 0),
                "delete_failures": int(report.get("delete_failures", 0) or 0),
                "scan_failures": scan_failures,
            }
        return report["cleaned"]

    def _verify_cleanup_scope(
        self, directory_id: str, source_id: str, protected: set[str], *,
        release_cleanup: bool = False, promo: GuangYaFile | None = None,
    ) -> None:
        """在回收请求发出前复核云盘位置、配置边界和待回收文件的版本。"""
        from app.modules.download_staging_cleanup import source_inside_protected_staging
        from app.modules.organize_sources import normalize_organize_sources
        from app.repositories import download_requests as download_requests_repo

        try:
            configured, error = normalize_organize_sources(get("GY_ORGANIZE_SOURCE_DIRS", ""))
            active = set(download_requests_repo.list_protected_guangya_staging_ids())
            archive = get("GY_ORGANIZE_TARGET_DIR", "0").strip()
            if release_cleanup and archive and archive != "0":
                active.add(archive)
            forbidden = protected | {entry["id"] for entry in configured} | active | {archive}
            chain = self._source_ancestor_dirs([directory_id], source_id)
            if (error or directory_id in forbidden or any(row[0] in forbidden for row in chain)
                    or source_inside_protected_staging(self.client, source_id, active)):
                raise RuntimeError("来源目录归属变化或配置异常，已停止回收")
            if promo is not None:
                live = validate_source_snapshot(promo, self.client.file_info(promo.file_id), role="推广文件")
                if not promo.etag and promo.updated_at != live.updated_at:
                    raise DirectoryScrapeConflictError("推广文件版本已变化，已保留")
        except Exception as exc:
            # 审计应记为 blocked，实际回收请求尚未发出。
            setattr(exc, "provider_write_not_started", True)
            raise

    def _release_promos(
        self, dir_id: str, files: list[GuangYaFile], source_id: str,
        departed: Mapping[str, str | None],
    ) -> list[GuangYaFile] | Literal["not_empty", "missing_receipt"]:
        """返回可回收推广文件或保留原因。空列表表示无残留或仅列出已移出成员。"""
        promos, stale = [], []
        for item in files:
            if item.parent_id == dir_id and item.file_id in departed:
                stale.append(item)
                continue
            if (not source_id or source_id == "0" or self._before_plan_write is not None
                    or not item.file_id or item.parent_id != dir_id or not (item.etag or item.updated_at)
                    or not is_release_promo_file(item)):
                return "not_empty"
            if self._preview_promos is not None and release_promo_snapshot(item) not in self._preview_promos:
                return "not_empty"
            promos.append(item)
        if promos:
            if not has_settled_release_video(dir_id, source_id):
                return "missing_receipt"
            # 列表仍含已移动文件时，必须用文件详情逐个核对本次写入目标。
            if any(not self._confirm_cleanup_departure(f, departed[f.file_id]) for f in stale):
                return "not_empty"
        return promos

    @staticmethod
    def _record_retained_directories(report: dict) -> None:
        if count := report.get("not_empty"):
            Organizer._append_reason(report, "reasons", f"{count} 个目录仍含待确认、跳过、伴随或其他文件")
        if missing := report.pop("missing_receipt", 0):
            report["not_empty"] += missing
            Organizer._append_reason(report, "reasons", f"{missing} 个目录仅含推广文件，缺少正片入库或同版本回收记录，已保留")

    def _recycle_promos(
        self, dir_id: str, candidate: _DirectoryCandidate, promos: list[GuangYaFile],
        cancel_check: Callable[[], bool] | None, report: dict,
    ) -> None:
        def recycle_promo(promo: GuangYaFile):
            self._verify_cleanup_scope(
                dir_id, candidate.source_id, candidate.protected, release_cleanup=True, promo=promo,
            )
            if cancel_check is not None and cancel_check():
                raise OrganizeOperationCancelled("任务已停止，已保留剩余推广文件")
            return self.client.delete([promo.file_id])

        for promo in promos:
            if cancel_check is not None and cancel_check():
                raise OrganizeOperationCancelled("任务已停止，已保留剩余推广文件")
            execute_recycle_bin_delete(
                self.client, trigger="organize_release_promo_cleanup",
                reason="原目录正片已入库或已按同版本策略回收，仅剩发布推广文件",
                candidate=DeleteCandidate(promo.file_id, promo.name, dir_id, promo.size, promo.etag),
                delete_operation=lambda promo=promo: recycle_promo(promo),
            )
            report["promo_files_recycled"] += 1

    def _settle_empty_directory(
        self, dir_id: str, candidate: _DirectoryCandidate, cancel_check: Callable[[], bool] | None,
        report: dict, *, current: GuangYaFile | None = None,
        recheck_after_removal: Callable[[GuangYaFile], None] | None = None,
    ) -> Literal["retry", "cleaned", "not_empty", "unavailable", "missing_receipt"]:
        """回收推广文件后和批末都从首页重新判空；只对未发起写入的旧读返回 retry。"""
        while current is None:
            try:
                files = self.client.list_dir(dir_id)
            except DirectorySnapshotChangedError:
                return "retry"
            if files and candidate.unread_targets is None:
                if all(f.file_id in candidate.removed and f.parent_id == dir_id for f in files):
                    return "retry"
                return "not_empty"
            current = self.client.file_info(dir_id)
            if (not current or not current.is_dir or current.file_id != dir_id
                    or (current.parent_id, current.name) != (candidate.parent_id, candidate.name)):
                return "unavailable"
            targets, candidate.unread_targets = candidate.unread_targets, None
            if files and targets is not None:
                promos = self._release_promos(dir_id, files, candidate.source_id, targets)
                if isinstance(promos, str):
                    return promos
                if candidate.frozen_promos is not None and any(
                    release_promo_snapshot(item) not in candidate.frozen_promos for item in promos
                ):
                    return "not_empty"
                candidate.removed = frozenset(f.file_id for f in files)
                if not promos:
                    return "retry"
                candidate.release = True
                self._recycle_promos(dir_id, candidate, promos, cancel_check, report)
                current = None  # 文件回收后必须用新的目录版本判空。

        expected_etag = str(getattr(current, "etag", "") or "")
        try:
            expected_updated_at = max(
                0, int(getattr(current, "updated_at", 0) or 0)
            )
        except (TypeError, ValueError):
            expected_updated_at = 0
        if not expected_etag and expected_updated_at <= 0:
            raise RuntimeError("目录版本信息缺失，已保留")

        def recycle(stamp: int):
            # 落盘审计或复核范围期间也可能收到停止。
            if cancel_check is not None and cancel_check():
                raise OrganizeOperationCancelled("任务已停止，已保留剩余空目录")
            location = {"expected_location": (candidate.parent_id, candidate.name)} if recheck_after_removal else {}
            return self.client.delete_empty_directory(
                dir_id, expected_etag=expected_etag, expected_updated_at=stamp, **location,
            )

        def delete_operation():
            if cancel_check is not None and cancel_check():
                raise OrganizeOperationCancelled("任务已停止，已保留剩余空目录")
            if candidate.source_id:
                self._verify_cleanup_scope(
                    dir_id, candidate.source_id, candidate.protected, release_cleanup=candidate.release,
                )
            try:
                return recycle(expected_updated_at)
            except EmptyDirectoryTimestampChanged as exc:
                if recheck_after_removal is None or not getattr(exc, "provider_write_not_started", False):
                    raise
                # 刚移走的子项可能使父目录时间稍后才更新。仍在同一条审计意图内，
                # 复核原范围后仅接受这一次观测到的新时间，再由客户端从头核验版本和内容。
                try:
                    recheck_after_removal(exc.current)
                except Exception as rejected:
                    failure = DirectoryScrapeConflictError(safe_organize_failure(rejected))
                    setattr(failure, "provider_write_not_started", True)
                    raise failure from rejected
                stamp = exc.current.updated_at
            return recycle(stamp)

        try:
            execute_recycle_bin_delete(
                self.client, trigger=candidate.trigger, reason=candidate.reason,
                candidate=DeleteCandidate(file_id=dir_id, name=candidate.name, parent_id=candidate.parent_id),
                delete_operation=delete_operation,
            )
        except DirectorySnapshotChangedError as exc:
            if not getattr(exc, "provider_write_not_started", False) or not candidate.source_id:
                raise
            return "retry"
        return "cleaned"

    def _recheck_empty_directories(
        self, batches: dict[str, dict[str, _DirectoryCandidate]],
        cancel_check: Callable[[], bool] | None, execution_lock: object | None,
    ) -> dict[str, dict]:
        """只重读不稳定的快照。整批共用退避，等待时不占用来源之间的写锁。"""
        reports: dict[str, dict] = {key: Counter() for key in batches}
        remaining = [(key, fid, item) for key, group in batches.items() for fid, item in group.items()]
        retained: set[str] = set()
        cleaned: set[str] = set()
        for delay in (0.35, 1.0):
            if not remaining or (cancel_check and cancel_check()):
                break
            time.sleep(delay)
            retry = []
            for key, fid, item in remaining:
                report = reports[key]
                if (item.removed | item.awaiting_children) & retained:
                    # 已确定子目录仍有内容或无法回收，父目录随之保留。
                    report["not_empty"] += 1
                    retained.add(fid)
                    continue
                if item.awaiting_children - cleaned:
                    retry.append((key, fid, item))
                    continue
                if cancel_check and cancel_check():
                    retry.append((key, fid, item))
                    continue
                try:
                    with _optional_execution_lock(execution_lock):
                        if cancel_check and cancel_check():
                            raise OrganizeOperationCancelled("任务已停止")
                        outcome = self._settle_empty_directory(fid, item, cancel_check, report)
                    if outcome == "retry":
                        retry.append((key, fid, item))
                    else:
                        report[outcome] += 1
                        if outcome == "cleaned":
                            cleaned.add(fid)
                        else:
                            retained.add(fid)
                except OrganizeOperationCancelled:
                    report["stopped"] = 1
                except Exception as exc:
                    retained.add(fid)
                    report["delete_failures"] += 1
                    logger.warning("复核空目录失败 type=%s", type(exc).__name__)
                    self._append_reason(report, "reasons", "空目录复核或回收失败，请核对云盘和回收站")
            remaining = retry
        if remaining and not (cancel_check and cancel_check()):
            logger.warning("光鸭目录复核后仍有 %s 个目录未确认清空，已保留", len(remaining))
        for key, fid, item in remaining:
            report = reports[key]
            if cancel_check and cancel_check():
                report["stopped"] = 1
            elif (item.removed | item.awaiting_children) & retained:
                report["not_empty"] += 1
            else:
                report["delete_failures"] += 1
                self._append_reason(report, "reasons", "光鸭目录分页或回收结果仍未同步，已保留目录")
            retained.add(fid)
        for report in reports.values():
            self._record_retained_directories(report)
            if report.get("unavailable"):
                self._append_reason(report, "reasons", "复核时目录位置或状态已变化，已保留")
            if report.get("stopped"):
                self._append_reason(report, "reasons", "任务已停止，已保留剩余空目录")
        return reports

    def _confirm_cleanup_departure(self, item: GuangYaFile, target_id: str | None) -> bool:
        live = file_info_or_none(self.client.file_info, item.file_id)
        if target_id is None:
            return live is None
        return bool(
            live and live.file_id == item.file_id and live.is_dir == item.is_dir
            and live.parent_id == target_id and target_id != item.parent_id
            and (not item.etag or live.etag == item.etag)
            and (not item.size or live.size == item.size)
        )

    def _clean_empty_dirs_report(
        self,
        scanned_dirs: list[tuple],
        *,
        protected_source_ids: set[str] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        expected_locations: dict[str, tuple[str, str]] | None = None,
        trigger: str = "empty_dir_cleanup",
        audit_reason: str = "整理完成后清理本次扫描确认的空目录",
        source_dir_id: str = "",
        release_source_id: str = "",
        rechecks: dict[str, _DirectoryCandidate] | None = None,
        departed_targets: dict[str, str | None] | None = None,
        recheck_after_removal: Callable[[GuangYaFile], None] | None = None,
    ) -> dict:
        """安全清理空目录，并返回不泄露目录标识的结构化保留原因。"""
        counts = Counter(cleaned=0, delete_failures=0, protected=0, not_empty=0, unavailable=0, unsupported=0)
        protected = {item for item in (protected_source_ids or set()) if item}
        cleanup_source_id = source_dir_id or release_source_id
        delete_empty = getattr(self.client, "delete_empty_directory", None)
        explicit_capability = getattr(
            self.client, "supports_guarded_empty_directory_delete", None
        )
        if explicit_capability is None:
            explicit_capability = getattr(
                self.client, "supports_atomic_empty_directory_delete", None
            )
        capability_available = callable(delete_empty) and explicit_capability is True
        unique_dirs: dict[str, int] = {}
        for item in scanned_dirs:
            if len(item) < 2:
                continue
            dir_id = str(item[0] or "").strip()
            if not dir_id:
                continue
            try:
                depth = max(0, int(item[1] or 0))
            except (TypeError, ValueError):
                depth = 0
            unique_dirs[dir_id] = max(depth, unique_dirs.get(dir_id, 0))
        counts["candidates"] = len(unique_dirs)
        if not capability_available:
            counts["unsupported"] = len(unique_dirs)
            if unique_dirs:
                logger.warning("光鸭接口不支持安全空目录清理，已保留 %s 个目录", len(unique_dirs))
            return {**counts, "reasons": ["云盘接口不支持安全空目录清理"] if unique_dirs else []}

        # 通用目录清理不接管下载暂存树；完整请求身份与结算由专用收尾内核负责。
        from app.modules.download_staging_cleanup import source_inside_protected_staging
        from app.repositories import download_requests as download_requests_repo

        staging_ids = download_requests_repo.list_protected_guangya_staging_ids() if unique_dirs else set()
        parent_infos: dict[str, GuangYaFile] = {}
        failures: Counter[str] = Counter()
        pending: dict[str, _DirectoryCandidate] = {} if rechecks is None else rechecks
        departed = dict(departed_targets or {})

        for dir_id in sorted(unique_dirs, key=unique_dirs.__getitem__, reverse=True):
            if dir_id in protected:
                counts["protected"] += 1
                continue
            if cancel_check is not None and cancel_check():
                counts["stopped"] = 1
                break
            try:
                try:
                    files = self.client.list_dir(dir_id)
                except DirectorySnapshotChangedError:
                    if not cleanup_source_id or expected_locations is not None:
                        raise
                    files = None
                awaiting = frozenset(
                    item.file_id for item in (files or ())
                    if item.is_dir and item.parent_id == dir_id and item.file_id in pending
                )
                promos = self._release_promos(
                    dir_id, [item for item in (files or ()) if item.file_id not in awaiting],
                    release_source_id, departed,
                )
                if isinstance(promos, str):
                    counts[promos] += 1
                    continue
                # 移动/改名会更新目录版本；删除前必须刷新快照，不能继续使用
                # 扫描阶段的旧 etag/updated_at，否则空目录会被安全校验保留。
                current = self.client.file_info(dir_id)
                if current is None or not current.is_dir or current.file_id != dir_id:
                    counts["unavailable"] += 1
                    continue
                if expected_locations is not None and expected_locations[dir_id] != (current.parent_id, current.name):
                    counts["unavailable"] += 1
                    continue
                parent_infos[dir_id] = current
                if source_inside_protected_staging(self.client, dir_id, staging_ids, info_cache=parent_infos):
                    counts["protected"] += 1
                    continue
                candidate = _DirectoryCandidate(
                    current.parent_id, current.name, frozenset(f.file_id for f in (files or ())),
                    protected, cleanup_source_id, bool(promos), trigger, audit_reason,
                    unread_targets=departed if files is None and release_source_id else None,
                    awaiting_children=awaiting,
                )
                if awaiting and promos:
                    # 子目录的旧页尚未收口。已识别的父目录推广先留待完整复核，
                    # 复核前到达的新推广文件也不属于本次已核清的范围。
                    candidate.unread_targets = {**departed, **dict.fromkeys(awaiting)}
                    candidate.frozen_promos = frozenset(map(release_promo_snapshot, promos))
                if awaiting or files is None or (files and not promos):
                    pending[dir_id] = candidate
                    continue
                if promos:
                    self._recycle_promos(dir_id, candidate, promos, cancel_check, counts)
                outcome = self._settle_empty_directory(
                    dir_id, candidate, cancel_check, counts, current=None if files else current,
                    recheck_after_removal=recheck_after_removal,
                )
                if outcome == "retry":
                    pending[dir_id] = candidate
                    continue
                counts[outcome] += 1
                if outcome == "cleaned":
                    departed[dir_id] = None
            except OrganizeOperationCancelled:
                counts["stopped"] = 1
                break
            except Exception as exc:
                counts["delete_failures"] += 1
                if getattr(exc, "provider_write_not_started", False):
                    counts["blocked_before_delete"] += 1
                reason = " ".join(redact_sensitive_text(str(exc) or type(exc).__name__).split())[:160]
                failures[reason] += 1

        reasons = []
        if counts["protected"]:
            reasons.append(f"{counts['protected']} 个来源、归档或下载目录按安全策略保留")
        if counts["unavailable"]:
            reasons.append(f"{counts['unavailable']} 个目录状态已变化，已安全保留")
        if counts["stopped"]:
            reasons.append("任务已停止，已保留剩余空目录")
        if failures:
            messages = [f"{reason}（{count} 个）" for reason, count in failures.items()]
            logger.warning("空目录清理部分失败：共 %s 个；%s", counts["delete_failures"], "；".join(messages))
            reasons.extend(messages)
        report = {**counts, "reasons": reasons}
        self._record_retained_directories(report)
        if pending and rechecks is None and not counts["stopped"]:
            merge_group_stats(report, self._recheck_empty_directories({"": pending}, cancel_check, None)[""])
        return report

    def _cleanup_created_dirs(
        self, created: list[GuangYaFile], *, target_root_id: str, source_root_id: str,
        trigger: str = "organize_rollback_empty_dir_cleanup",
        cancel_check: Callable[[], bool] | None = None,
    ) -> None:
        if not created:
            return
        from app.modules.organize_tasks import _protected_organize_root_ids

        try:
            protected, error = _protected_organize_root_ids(OrganizeRules.from_config())
            if error:
                raise RuntimeError(error)
            self._clean_empty_dirs_report(
                [(item.file_id, depth) for depth, item in enumerate(created)],
                protected_source_ids=protected | {target_root_id, source_root_id},
                cancel_check=cancel_check,
                expected_locations={item.file_id: (item.parent_id, item.name) for item in created},
                trigger=trigger, audit_reason="整理失败补偿：清理本次创建且仍为空的目标目录",
            )
        except Exception as exc:
            logger.warning("整理失败后回收本次新建的空目标目录失败 type=%s", type(exc).__name__)

    def _ensure_dir_chain(
        self,
        root_id: str,
        path: str,
        cache: dict[tuple[str, str], str] | None = None,
        *,
        created: list[GuangYaFile] | None = None,
        before_create: Callable[[str], None] | None = None,
    ) -> str:
        cur = root_id
        for part in path.split("/"):
            if not part:
                continue
            cache_key = (cur, part)
            sub = cache.get(cache_key) if cache is not None else None
            if not sub:
                sub = self._find_subdir(cur, part)
            if sub:
                if cache is not None:
                    cache[cache_key] = sub
                cur = sub
            else:
                if before_create is not None:
                    before_create(cur)
                try:
                    new_id = self.client.create_dir(part, cur)
                except Exception as exc:
                    # 目录可能在“查询不存在”与“创建”之间被并发任务或用户建立。
                    # 仅在创建失败后重新读取一次父目录；只复用唯一同名目录，
                    # 重复目录仍由 _find_subdir fail-closed，其他异常重抛原创建错误。
                    try:
                        raced_sub = self._find_subdir(cur, part)
                    except DirectoryScrapeConflictError:
                        raise
                    except Exception:
                        raced_sub = None
                    if raced_sub:
                        if cache is not None:
                            cache[cache_key] = raced_sub
                        cur = raced_sub
                        continue
                    logger.warning(
                        "创建目标目录失败 parent=%s type=%s",
                        cur, type(exc).__name__,
                    )
                    raise
                if not new_id:
                    raise RuntimeError(f"创建目标目录失败: {part}")
                if created is not None:
                    created.append(GuangYaFile(new_id, part, True, parent_id=cur))
                if cache is not None:
                    cache[cache_key] = new_id
                cur = new_id
        return cur

    def _find_subdir(self, parent_id: str, name: str) -> str | None:
        try:
            entries = self.client.list_dir(parent_id)
        except Exception as exc:
            logger.warning(
                "读取目标子目录失败 parent=%s name=%s type=%s",
                parent_id, name, type(exc).__name__,
            )
            raise
        matches = [
            item for item in entries
            if item.is_dir and item.name == name
        ]
        if len(matches) > 1:
            raise DirectoryScrapeConflictError(
                f"归档目标存在重复同名目录：{name}，请先在网盘中合并或更名"
            )
        return matches[0].file_id if matches else None
