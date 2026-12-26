"""光鸭目录级 TMDB 搜索、预览与短期状态存储。"""
from __future__ import annotations

import dataclasses
import json
import re
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import wraps
from itertools import product
from sqlite3 import Row
from time import monotonic
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping

from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaFile, close_guangya_client
from app.logger import get_logger
from app.modules.directory_media import DirectoryInspection, DirectoryMediaInspector
from app.modules.directory_scrape_errors import (
    DirectoryScrapeConflictError,
    DirectoryScrapeGoneError,
    DirectoryScrapeRequestError,
)
from app.modules.episode_mapping import (
    NUMBERING_MODES,
    EpisodeMappingPlan,
    build_directory_episode_evidence,
    infer_episode_mapping,
    infer_merged_season_cour_mapping,
    infer_overflow_tmdb_special_mapping,
    normalize_numbering_mode,
    season_episode_counts,
)
from app.modules.media_probe import media_profile_from_cache
from app.modules.organize import (
    OrganizePlan,
    Organizer,
    OrganizeRules,
    enforce_fixed_organize_rules,
    organize_rules_snapshot,
    organize_rules_snapshot_changes,
)
from app.modules.organize_groups import OrganizeGroupTask, enumerate_group_tasks
from app.modules.organize_models import FrozenProbePayloads
from app.modules.organize_postprocess import companion_target_name, media_role
from app.modules.recognition.resolver import _resolve_explicit_tmdb_marker
from app.modules.scraper import (
    Candidate, MatchResult, ReleaseParseResult, TMDBScraper, archived_release_positions, extract_recognition_context,
)
from app.modules.special_media import is_special_media_name, is_special_path
from app.modules.subtitle_identity import plan_subtitle_companions
from app.repositories.organize_operation_jobs import (
    FROZEN_DIRECTORY_SCRAPE_VERSION,
    OrganizeOperationCancelled,
)
from app.modules.web_secret import signed_context_fingerprint

if TYPE_CHECKING:
    from app.modules.nsfw import NsfwRecognizer


logger = get_logger(__name__)


def _tmdb_image_url(path: object, size: str) -> str:
    value = str(path or "").strip()
    if not value:
        return ""
    if value.startswith("https://"):
        return value
    if value.startswith("http://"):
        return ""
    return f"https://image.tmdb.org/t/p/{size}/{value.lstrip('/')}"


def _unique_names(items: object, key: str = "name") -> list[str]:
    if not isinstance(items, list):
        return []
    result: list[str] = []
    for item in items:
        value = item.get(key) if isinstance(item, dict) else item
        name = str(value or "").strip()
        if name and name not in result:
            result.append(name)
    return result


@dataclass
class InspectionRecord:
    owner: str
    inspection: DirectoryInspection
    rules: OrganizeRules
    scope_type: str
    scope_id: str
    created_at: float


@dataclass
class PreviewRecord:
    owner: str
    inspection_id: str
    inspection: DirectoryInspection
    rules: OrganizeRules
    scope_type: str
    scope_id: str
    match: MatchResult
    detail: dict
    plans: list[OrganizePlan]
    companion_plans: list[dict]
    signature: tuple
    target_snapshot: tuple
    stats: dict
    payload: dict
    season_override: int | None
    episode_override: int | None
    numbering_mode: str
    position_overrides: dict[str | tuple[str, str], tuple[int | None, int | None]]
    created_at: float
    # 创建时绑定；执行模式和展示 payload 不能改变人工学习资格。
    selection_source: Literal["manual", "automatic"]
    frozen_probe_payloads: FrozenProbePayloads
    claimed: bool = False


def scrape_execution_fingerprint(snapshot: dict, record: PreviewRecord) -> str:
    """同一冻结快照用于确认与冷恢复；保持已受理任务的签名协议。"""
    if record.claimed:
        raise DirectoryScrapeConflictError("刮削预览正在执行或已被领取")
    rules_for_signature = record.rules
    if "probe_snapshot" in snapshot:
        rules_for_signature = dataclasses.replace(
            rules_for_signature, notify_enabled=False, library_notify=False, strm_detail_notify=False,
        )
    rules = asdict(rules_for_signature)
    # 此开关引入前始终启用。默认值省略以保持已受理任务的签名，关闭仍参与校验。
    if rules.get("recycle_duplicates_enabled") is True:
        rules.pop("recycle_duplicates_enabled")
    return signed_context_fingerprint({
        "scope": [snapshot["scope_type"], snapshot["scope_id"]],
        "inspection_fingerprint": record.inspection.fingerprint_for_rules(rules_for_signature),
        "signature": repr(record.signature),
        "target_snapshot": repr(getattr(record, "target_snapshot", ())),
        "rules": rules,
        "candidate": snapshot["selected_candidate"],
        "preview_arguments": snapshot["preview_arguments"],
        "preview_safe": snapshot["preview_guard"],
        **({"selection_source": snapshot["selection_source"]} if "selection_source" in snapshot else {}),
        **({"probe_snapshot": snapshot["probe_snapshot"]} if "probe_snapshot" in snapshot else {}),
    }, domain="guangya-directory-scrape-run")


def summarize_scrape_preview(
    payload: dict[str, Any],
    candidate: dict[str, Any],
) -> dict[str, Any]:
    plans = payload.get("plans") if isinstance(payload.get("plans"), list) else []
    companions = (
        payload.get("companion_plans")
        if isinstance(payload.get("companion_plans"), list)
        else []
    )
    actions: dict[str, int] = {}
    conflicts = 0
    for plan in plans:
        if not isinstance(plan, dict):
            continue
        raw_action = str(plan.get("action") or "").strip().casefold()
        action = raw_action if raw_action in {"move", "skip", "conflict"} else "other"
        actions[action] = actions.get(action, 0) + 1
        if str(plan.get("conflict_decision") or "") not in {"", "none", "keep"}:
            conflicts += 1
    return {
        "candidate_number": candidate["candidate_number"],
        "candidate_title": candidate["title"],
        "candidate_year": candidate["year"],
        "plan_count": len(plans),
        "companion_count": len(companions),
        "conflict_count": conflicts,
        "actions": actions,
        "cloud_write": False,
    }



def _scrape_execution_context(payload: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    if not isinstance(payload, dict) or set(payload) != {
        "version", "execution_owner", "expected_context", "flow",
    }:
        raise ValueError("持久化刮削任务参数无效")
    version = payload.get("version")
    if type(version) is not int or version not in {1, 2, 3, FROZEN_DIRECTORY_SCRAPE_VERSION}:
        raise ValueError("持久化刮削任务版本无效")
    owner = str(payload.get("execution_owner") or "").strip().casefold()
    expected = str(payload.get("expected_context") or "").strip().casefold()
    if not re.fullmatch(r"[0-9a-f]{64}", owner) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("持久化刮削任务身份无效")
    snapshot = payload.get("flow")
    if not isinstance(snapshot, dict):
        raise ValueError("持久化刮削任务上下文无效")
    if version == 2 and snapshot.get("selection_source") != "automatic":
        raise ValueError("原生刮削任务选择来源无效")
    if version >= 3 and snapshot.get("selection_source") not in {"manual", "automatic"}:
        raise ValueError("网页刮削任务选择来源无效")
    if ("probe_snapshot" in snapshot) != (version == FROZEN_DIRECTORY_SCRAPE_VERSION):
        raise ValueError("持久化刮削任务缺少媒体探测快照")
    kind, identifier = snapshot.get("scope_type"), snapshot.get("scope_id")
    candidate, arguments, guard = (snapshot.get(key) for key in (
        "selected_candidate", "preview_arguments", "preview_guard",
    ))
    if (kind not in {"directory", "file"} or not isinstance(identifier, str)
            or not re.fullmatch(r"[A-Za-z0-9._:-]{1,180}", identifier)
            or (kind == "directory" and identifier == "0")
            or not isinstance(candidate, dict) or not isinstance(arguments, dict)
            or not isinstance(guard, dict)):
        raise ValueError("持久化刮削任务上下文无效")
    if (candidate.get("provider") not in {"tmdb", "metatube"}
            or candidate.get("media_type") not in {"movie", "tv"}
            or not re.fullmatch(r"[A-Za-z0-9._:-]{1,180}", str(candidate.get("external_id") or ""))
            or (candidate["provider"] == "tmdb" and not str(candidate.get("tmdb_id") or candidate["external_id"]).isdigit())
            or set(arguments) - {"candidate_number", "season", "episode", "numbering_mode"}
            or arguments.get("numbering_mode") not in NUMBERING_MODES):
        raise ValueError("持久化刮削任务上下文无效")
    for value, low, high in ((candidate.get("candidate_number"), 1, 10),
                            (arguments.get("candidate_number"), 1, 10),
                            (arguments.get("season", 0), 0, 99),
                            (arguments.get("episode", 1), 1, 999)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError("持久化刮削任务上下文无效")
    return owner, expected, snapshot


def _restore_probe_payloads(raw: object, inspection: DirectoryInspection) -> FrozenProbePayloads:
    if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), list):
        raise ValueError("持久化刮削媒体探测快照无效")
    if raw.get("source") != inspection.fingerprint:
        raise DirectoryScrapeConflictError("目录内容已变化，请重新检查并生成预览")
    source_versions = {(item.file_id, item.etag or "", item.size or 0) for item in inspection.videos}
    profiles: dict[tuple[str, str, int], str] = {}
    for row in raw["profiles"]:
        if (not isinstance(row, list) or len(row) != 4 or not isinstance(row[0], str)
                or not isinstance(row[1], str) or type(row[2]) is not int or not isinstance(row[3], str)):
            raise ValueError("持久化刮削媒体探测快照无效")
        version = (row[0], row[1], row[2])
        if version not in source_versions or version in profiles or media_profile_from_cache(row[3]) is None:
            raise ValueError("持久化刮削媒体探测快照无效")
        profiles[version] = row[3]
    return profiles


def _restore_directory_scrape_preview(
    service: DirectoryScrapeService | None, payload: dict[str, Any], *,
    cancel_check: Callable[[], None] | None = None,
) -> tuple[DirectoryScrapeService, str, str]:
    owner, expected, snapshot = _scrape_execution_context(payload)
    kind, identifier = snapshot["scope_type"], snapshot["scope_id"]
    candidate, arguments, guard = (snapshot[key] for key in (
        "selected_candidate", "preview_arguments", "preview_guard",
    ))
    if cancel_check is not None:
        cancel_check()
    service = service if service is not None else get_directory_scrape_service()
    inspection = (service.inspect(owner, identifier) if kind == "directory"
                  else service.inspect_file(owner, identifier))
    inspection_id = str(inspection.get("inspection_id") or "").strip()
    if not inspection_id:
        raise ValueError("持久化刮削检查无法恢复")
    options = {key: arguments.get(key) for key in ("season", "episode", "numbering_mode")}
    if payload["version"] >= 2:
        options["selection_source"] = snapshot["selection_source"]
    if "probe_snapshot" in snapshot:
        current = service.store.get_inspection(owner, inspection_id).inspection
        options["frozen_probe_payloads"] = _restore_probe_payloads(snapshot["probe_snapshot"], current)
    tmdb_id = candidate.get("tmdb_id") or candidate["external_id"]
    if candidate["provider"] == "metatube":
        options.update(provider="metatube", external_id=candidate["external_id"])
        tmdb_id = ""
    if cancel_check is not None:
        cancel_check()
    if payload["version"] >= 3 and snapshot["selection_source"] == "automatic" and kind == "directory" and tmdb_id:
        current = service.store.get_inspection(owner, inspection_id).inspection
        if conflict := _automatic_directory_tmdb_conflict(current, tmdb_id):
            raise DirectoryScrapeConflictError(conflict)
        if options["season"] is not None and options["season"] != current.season:
            raise DirectoryScrapeConflictError("自动刮削的季号依据已变化，请重新检查并确认")
    preview = service.preview(owner, inspection_id, tmdb_id, candidate["media_type"], **options)
    # 公开标题不参与执行身份；旧持久快照本来就不保存标题和年份。
    summary = summarize_scrape_preview(preview, {**candidate, "title": "", "year": ""})
    rebuilt = {key: summary[key] for key in (
        "candidate_number", "plan_count", "companion_count", "conflict_count", "actions",
    )}
    preview_id = str(preview.get("preview_id") or "").strip()
    record = service.store.get_preview(owner, preview_id)
    matches = False
    if rebuilt == guard:
        if "probe_snapshot" in snapshot:
            matches = scrape_execution_fingerprint(snapshot, record) == expected
        else:
            # 历史签名包含通知位。仅这三项可按现有偏好重新投影，保留原有业务身份校验。
            matches = any(
                scrape_execution_fingerprint(snapshot, dataclasses.replace(record, rules=dataclasses.replace(
                    record.rules, notify_enabled=notify_enabled, library_notify=library_notify,
                    strm_detail_notify=strm_detail_notify,
                ))) == expected
                for notify_enabled, library_notify, strm_detail_notify in product((False, True), repeat=3)
            )
    if not matches:
        service.store.consume_preview(owner, preview_id)
        raise DirectoryScrapeConflictError("刮削预览已变化，请重新预检")
    return service, owner, preview_id


def execute_durable_directory_scrape_job(
    payload: dict[str, Any], *, cancel_check: Callable[[], None] | None = None
) -> dict[str, Any]:
    """从原任务重建已确认预览，并按同一来源快照进入写入。"""
    service, owner, preview_id = _restore_directory_scrape_preview(None, payload, cancel_check=cancel_check)
    if cancel_check is not None:
        cancel_check()
        return service.execute_preview(owner, preview_id, cancel_check=cancel_check)
    return service.execute_preview(owner, preview_id)


def _automatic_directory_tmdb_conflict(inspection: DirectoryInspection, selected_id: str) -> str:
    for item in inspection.videos:
        explicit_id, conflict = _resolve_explicit_tmdb_marker(item.name)
        if not explicit_id and not conflict:
            parent = DirectoryMediaInspector._recognition_parent_path(
                inspection.directory_name, item.relative_dir,
            )
            explicit_id, conflict = _resolve_explicit_tmdb_marker(parent, nearest_first=True)
        if conflict:
            return "原始文件或所属目录包含互相矛盾的 TMDB 标记，请手动核对"
        if explicit_id and explicit_id != selected_id:
            return f"原始文件的 TMDB 标记 {explicit_id} 与匹配结果 {selected_id} 不一致，请手动核对"
    return ""


class DirectoryScrapeStore:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = monotonic,
        ttl_seconds: float = 600.0,
        max_records: int = 64,
    ) -> None:
        self._clock = clock
        self._ttl = max(1.0, float(ttl_seconds))
        self._max_records = max(1, max_records)
        self._lock = threading.RLock()
        self._inspections: dict[str, InspectionRecord] = {}
        self._previews: dict[str, PreviewRecord] = {}

    @staticmethod
    def _rules_copy(rules: OrganizeRules) -> OrganizeRules:
        return enforce_fixed_organize_rules(OrganizeRules(**asdict(rules)))

    def _prune(self) -> None:
        now = self._clock()
        self._inspections = {
            key: value
            for key, value in self._inspections.items()
            if now - value.created_at <= self._ttl
        }
        self._previews = {
            key: value
            for key, value in self._previews.items()
            if now - value.created_at <= self._ttl
        }
        for records in (self._inspections, self._previews):
            overflow = len(records) - self._max_records
            if overflow > 0:
                oldest = sorted(records, key=lambda key: records[key].created_at)[:overflow]
                for key in oldest:
                    records.pop(key, None)

    def put_inspection(
        self,
        owner: str,
        inspection: DirectoryInspection,
        rules: OrganizeRules,
        *,
        scope_type: str = "directory",
        scope_id: str = "",
    ) -> str:
        with self._lock:
            self._prune()
            record_id = uuid.uuid4().hex
            self._inspections[record_id] = InspectionRecord(
                owner=owner,
                inspection=inspection,
                rules=self._rules_copy(rules),
                scope_type=scope_type,
                scope_id=(scope_id or inspection.directory_id),
                created_at=self._clock(),
            )
            self._prune()
            return record_id

    def get_inspection(self, owner: str, inspection_id: str) -> InspectionRecord:
        with self._lock:
            self._prune()
            record = self._inspections.get(inspection_id)
            if record is None or record.owner != owner:
                raise DirectoryScrapeGoneError("检查记录不存在或已过期")
            return record

    def put_preview(
        self,
        owner: str,
        inspection_id: str,
        inspection: DirectoryInspection,
        rules: OrganizeRules,
        match: MatchResult,
        detail: dict,
        plans: list[OrganizePlan],
        companion_plans: list[dict],
        signature: tuple,
        target_snapshot: tuple,
        stats: dict,
        payload: dict,
        *,
        selection_source: Literal["manual", "automatic"],
        scope_type: str = "directory",
        scope_id: str = "",
        season_override: int | None = None,
        episode_override: int | None = None,
        numbering_mode: str = "auto",
        position_overrides: Mapping[str | tuple[str, str], tuple[int | None, int | None]] | None = None,
    ) -> str:
        with self._lock:
            self._prune()
            preview_id = uuid.uuid4().hex
            self._previews[preview_id] = PreviewRecord(
                owner=owner,
                inspection_id=inspection_id,
                inspection=inspection,
                rules=self._rules_copy(rules),
                scope_type=scope_type,
                scope_id=(scope_id or inspection.directory_id),
                match=dataclasses.replace(match),
                detail=dict(detail),
                plans=list(plans),
                companion_plans=[dict(item) for item in companion_plans],
                signature=signature,
                target_snapshot=target_snapshot,
                stats=dict(stats),
                payload=dict(payload),
                season_override=season_override,
                episode_override=episode_override,
                numbering_mode=normalize_numbering_mode(numbering_mode),
                position_overrides=dict(position_overrides or {}),
                created_at=self._clock(),
                selection_source=selection_source,
                frozen_probe_payloads={
                    (plan.file_id, plan.etag or "", plan.size or 0): json.dumps(
                        {key: value for key, value in asdict(plan.media_probe_profile).items() if value not in ("", None)},
                        ensure_ascii=False, separators=(",", ":"),
                    )
                    for plan in plans if plan.media_probe_profile is not None
                },
            )
            self._prune()
            return preview_id

    def get_preview(self, owner: str, preview_id: str) -> PreviewRecord:
        with self._lock:
            self._prune()
            record = self._previews.get(preview_id)
            if record is None or record.owner != owner:
                raise DirectoryScrapeGoneError("预览记录不存在或已过期")
            return record

    def claim_preview(self, owner: str, preview_id: str) -> PreviewRecord:
        with self._lock:
            record = self.get_preview(owner, preview_id)
            if record.claimed:
                raise DirectoryScrapeConflictError("该预览正在执行")
            record.claimed = True
            return record

    def release_preview(self, owner: str, preview_id: str) -> None:
        with self._lock:
            record = self._previews.get(preview_id)
            if record is not None and record.owner == owner:
                record.claimed = False

    def consume_preview(self, owner: str, preview_id: str) -> None:
        with self._lock:
            record = self._previews.get(preview_id)
            if record is not None and record.owner == owner:
                self._previews.pop(preview_id, None)


class FixedMatchScraper:
    supports_parent_path = True
    # 手动刮削已经由用户确认媒体身份与季号；允许仅提供季号生成预览。
    manual_position_confirmed = True

    def __init__(
        self,
        delegate: TMDBScraper,
        match: MatchResult,
        detail: dict | None = None,
        *,
        season_override: int | None = None,
        episode_override: int | None = None,
        preserve_specials: bool = False,
        position_overrides: Mapping[str | tuple[str, str], tuple[int | None, int | None]] | None = None,
        multipart_overrides: Mapping[object, int | str | float] | None = None,
        map_source_positions: bool = False,
    ) -> None:
        self.delegate = delegate
        self.fixed_match = dataclasses.replace(match)
        self.detail = dict(detail or {})
        self.season_override = season_override
        self.episode_override = episode_override
        self.preserve_specials = preserve_specials
        self.position_overrides = dict(position_overrides or {})
        self.multipart_overrides = dict(multipart_overrides or {})
        # 普通 Web / 本地预览传入的 position_overrides 已由统一映射器计算完成；
        # Telegram 候选确认保存的是原始源位置，需要 Organizer 在取得所选
        # TMDB 详情后重新执行同一套安全映射。是否“重新映射”和是否“最终
        # 校验”是两个独立能力：所有真实 TMDB 委托都必须复核最终季集位置。
        self.map_source_positions = map_source_positions
        from inspect import getattr_static

        def declared_callable(name: str) -> bool:
            try:
                getattr_static(delegate, name)
            except AttributeError:
                return False
            return callable(getattr(delegate, name, None))

        self.supports_tmdb_position_validation = (
            declared_callable("validate_position")
            and declared_callable("position_validation_error")
        )

    def match(self, _filename: str, _parent_path: str = "", *, media_type_hint: str = "") -> MatchResult:
        return dataclasses.replace(self.fixed_match)

    def _position_override(
        self, filename: str, parent_path: str = ""
    ) -> tuple[int | None, int | None] | None:
        normalized_parent = (parent_path or "").replace("\\", "/").strip("/")
        normalized_filename = filename
        position = self.position_overrides.get(((parent_path or ""), normalized_filename))
        if position is None and normalized_parent:
            suffix_matches: list[tuple[int | None, int | None]] = []
            for key, candidate in self.position_overrides.items():
                if not isinstance(key, tuple) or len(key) != 2:
                    continue
                relative_parent, override_filename = key
                if override_filename != normalized_filename:
                    continue
                normalized_relative = (relative_parent or "").replace("\\", "/").strip("/")
                if normalized_relative and (
                    normalized_parent == normalized_relative
                    or normalized_parent.endswith(f"/{normalized_relative}")
                ):
                    suffix_matches.append(candidate)
            if len(suffix_matches) == 1:
                position = suffix_matches[0]
        if position is None:
            position = self.position_overrides.get(normalized_filename)
        return position

    def multipart_override(
        self, filename: str, parent_path: str = ""
    ) -> int | None:
        """读取人工确认后的成人媒体分段序号。"""
        normalized_parent = (parent_path or "").replace("\\", "/").strip("/")
        normalized_filename = filename
        value = self.multipart_overrides.get(((parent_path or ""), normalized_filename))
        if value is None and normalized_parent:
            matches: list[int] = []
            for key, candidate in self.multipart_overrides.items():
                if not isinstance(key, tuple) or len(key) != 2:
                    continue
                relative_parent, override_filename = key
                if str(override_filename) != normalized_filename:
                    continue
                normalized_relative = str(relative_parent or "").replace("\\", "/").strip("/")
                if normalized_relative and (
                    normalized_parent == normalized_relative
                    or normalized_parent.endswith(f"/{normalized_relative}")
                ):
                    matches.append(int(candidate))
            if len(matches) == 1:
                value = matches[0]
        if value is None:
            value = self.multipart_overrides.get(normalized_filename)
        try:
            index = int(value) if value is not None else None
        except (TypeError, ValueError):
            return None
        return index if index is not None and 1 <= index <= 99 else None

    def _apply_manual_position(
        self, season: int | None, episode: int | None
    ) -> tuple[int | None, int | None]:
        if self.fixed_match.media_type != "tv":
            return season, episode
        if self.season_override is not None and not (
            self.preserve_specials and season == 0
        ):
            season = self.season_override
        if self.episode_override is not None:
            episode = self.episode_override
        return season, episode

    def parse_media(
        self, filename: str, parent_path: str = "", match: MatchResult | None = None,
    ) -> ReleaseParseResult:
        result = self.delegate.parse_media(
            filename, parent_path, match or dataclasses.replace(self.fixed_match)
        )
        position = self._position_override(filename, parent_path)
        effective_season, effective_episode = (
            position
            if position is not None
            else (result.effective_season, result.effective_episode)
        )
        effective_season, effective_episode = self._apply_manual_position(
            effective_season, effective_episode
        )
        return dataclasses.replace(
            result,
            effective_season=effective_season,
            effective_episode=effective_episode,
        )

    def parse_source_position(
        self, filename: str, parent_path: str = ""
    ) -> tuple[int | None, int | None]:
        parsed = self.parse_media(filename, parent_path)
        return parsed.source_season, parsed.source_episode

    def parse_existing_media(self, filename: str) -> ReleaseParseResult:
        """目标目录已有文件按真实文件名解析，不套用本次手工覆盖。"""
        return self.delegate.parse_media(filename)

    def get_detail(
        self, tmdb_id: str | int, media_type: str, *, force_refresh: bool = False,
    ) -> dict:
        requested_id = str(tmdb_id)
        fixed_id = self.fixed_match.tmdb_id
        if requested_id == fixed_id and not force_refresh:
            return dict(self.detail)

        getter = getattr(self.delegate, "get_detail", None)
        if not callable(getter):
            return {}
        refreshed = getter(tmdb_id, media_type, force_refresh=force_refresh)
        if not isinstance(refreshed, dict) or not refreshed:
            return {}
        result = dict(refreshed)
        returned_id = str(result.get("id") or "").strip()
        if returned_id and returned_id != requested_id:
            return {}
        if requested_id == fixed_id:
            self.detail = result
        return dict(result)

    def validate_position(
        self, detail: dict, media_type: str, season: int | None, episode: int | None,
    ) -> dict[str, object]:
        return self.delegate.validate_position(detail, media_type, season, episode)

    def position_validation_error(self, validation: dict[str, object]) -> str:
        return self.delegate.position_validation_error(validation)

    def get_tv_season_detail(self, tmdb_id: str, season: int) -> dict:
        getter = getattr(self.delegate, "get_tv_season_detail", None)
        if not callable(getter):
            return {}
        result = getter(tmdb_id, season)
        return dict(result) if isinstance(result, dict) else {}


class PreviewSnapshotGuangYaClient:
    """在一次预览内复用刚完成的目录检查快照。

    预览仍先重新检查并校验 fingerprint；校验通过后，Organizer 的第二次
    源目录扫描直接读取同一只读快照。归档目标等源目录以外的读取继续委托
    给真实客户端，因此冲突检查与执行前目标快照语义保持不变。
    """

    def __init__(self, client, inspection: DirectoryInspection) -> None:
        self._client = client
        self._listings: dict[str, list[GuangYaFile]] = {
            inspection.directory_id: []
        }
        self._infos: dict[str, GuangYaFile] = {}
        for item in inspection.directories:
            cloud = GuangYaFile(
                item.file_id, item.name, True, 0,
                (item.etag or ""), (item.parent_id or "0"),
            )
            self._infos[cloud.file_id] = cloud
            self._listings.setdefault(cloud.file_id, [])
        for item in inspection.directories:
            file_id = item.file_id
            if file_id == inspection.directory_id:
                continue
            parent_id = (item.parent_id or "0")
            if parent_id in self._listings:
                self._listings[parent_id].append(self._infos[file_id])
        for item in (*inspection.videos, *inspection.companions):
            cloud = GuangYaFile(
                item.file_id, item.name, False, (item.size or 0),
                (item.etag or ""), (item.parent_id or "0"),
            )
            self._infos[cloud.file_id] = cloud
            self._listings.setdefault(cloud.parent_id, []).append(cloud)

    def list_dir(self, parent_id: str):
        key = parent_id
        if key in self._listings:
            return list(self._listings[key])
        return self._client.list_dir(parent_id)

    def file_info(self, file_id: str):
        return self._infos.get(file_id) or self._client.file_info(file_id)

    def __getattr__(self, name):
        return getattr(self._client, name)



class _CallbackCancelEvent:
    """把 durable DB 取消检查适配为 Organizer 现有的 Event 契约。"""

    def __init__(self, callback: Callable[[], None]):
        self._callback = callback
        self._cancelled = False

    def is_set(self) -> bool:
        if self._cancelled:
            return True
        try:
            self._callback()
        except OrganizeOperationCancelled:
            self._cancelled = True
        return self._cancelled


def _directory_scrape_operation(method):
    """保护目录刮削公开入口，嵌套调用沿用当前线程的外层 lease。"""
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._lifecycle_operation():
            return method(self, *args, **kwargs)

    return guarded


class DirectoryScrapeService:
    def __init__(
        self,
        client: GuangYaClient | None = None,
        scraper: TMDBScraper | None = None,
        store: DirectoryScrapeStore | None = None,
        rules_loader: Callable[[], OrganizeRules] = OrganizeRules.from_config,
    ) -> None:
        self._owns_client = client is None
        self._owns_scraper = scraper is None
        self.client = client if client is not None else GuangYaClient()
        self.scraper = scraper if scraper is not None else TMDBScraper()
        self.store = store or get_directory_scrape_store()
        self._closed = False
        self._closing = False
        self._owned_scraper_closed = not self._owns_scraper
        self._owned_client_closed = not self._owns_client
        self.rules_loader = rules_loader
        self._cached_nsfw_key: tuple[str, str, str, int] | None = None
        self._cached_nsfw_recognizer = None
        self._close_call_lock = threading.Lock()
        self._lifecycle_condition = threading.Condition(threading.Lock())
        self._active_operations = 0
        self._operation_depth = threading.local()
        self._nsfw_lock = threading.RLock()
        self._nsfw_active_leases: dict[int, int] = {}
        self._retired_nsfw_recognizers: dict[int, NsfwRecognizer] = {}

    @contextmanager
    def _lifecycle_operation(self):
        depth = int(getattr(self._operation_depth, "value", 0) or 0)
        if depth:
            self._operation_depth.value = depth + 1
            try:
                yield
            finally:
                self._operation_depth.value = depth
            return

        with self._lifecycle_condition:
            if self._closed or self._closing:
                raise DirectoryScrapeRequestError("目录刮削服务正在关闭，请稍后重试")
            self._active_operations += 1
        self._operation_depth.value = 1
        try:
            yield
        finally:
            try:
                del self._operation_depth.value
            except AttributeError:
                pass
            with self._lifecycle_condition:
                self._active_operations -= 1
                finish_close = (
                    self._active_operations == 0
                    and self._closing
                    and not self._closed
                )
                self._lifecycle_condition.notify_all()
            if finish_close:
                self.close()

    def _lifecycle_state(self) -> tuple[bool, bool, int]:
        with self._lifecycle_condition:
            return self._closed, self._closing, self._active_operations

    def _runtime_credentials_current(self) -> bool:
        """检查长生命周期光鸭客户端是否仍绑定最新持久凭据。"""
        current = getattr(self.client, "credentials_current", None)
        if current is None:
            # 兼容测试替身和没有持久凭据概念的注入客户端。
            return True
        return bool(current() if callable(current) else current)

    def close(self) -> bool:
        """释放内部客户端；在途刮削结束前不抢先拆除共享资源。"""
        with self._close_call_lock:
            with self._lifecycle_condition:
                if self._closed:
                    return True
                self._closing = True
                if self._active_operations:
                    return False

            with self._nsfw_lock:
                recognizer = self._cached_nsfw_recognizer
                self._cached_nsfw_recognizer = None
                self._cached_nsfw_key = None
                recognizers_to_close = self._retire_nsfw_recognizer_locked(
                    recognizer
                )
                for identity, retired in list(
                    self._retired_nsfw_recognizers.items()
                ):
                    if self._nsfw_active_leases.get(identity, 0) <= 0:
                        self._retired_nsfw_recognizers.pop(identity, None)
                        recognizers_to_close.append(retired)
            failed_recognizers = self._close_nsfw_recognizers(
                recognizers_to_close
            )
            if failed_recognizers:
                with self._nsfw_lock:
                    for failed in failed_recognizers:
                        self._retired_nsfw_recognizers[id(failed)] = failed

            with self._nsfw_lock:
                recognizers_drained = (
                    not self._nsfw_active_leases
                    and not self._retired_nsfw_recognizers
                )
            if not recognizers_drained:
                return False

            if self._owns_scraper and not self._owned_scraper_closed:
                try:
                    self._owned_scraper_closed = self.scraper.close() is True
                except Exception as exc:
                    logger.warning(
                        "关闭目录刮削 TMDB Scraper 失败 type=%s",
                        type(exc).__name__,
                    )
            if self._owns_client and not self._owned_client_closed:
                self._owned_client_closed = close_guangya_client(self.client)

            resources_closed = (
                self._owned_scraper_closed and self._owned_client_closed
            )
            if resources_closed:
                with self._lifecycle_condition:
                    self._closed = True
                    self._closing = False
                    self._lifecycle_condition.notify_all()
            return resources_closed

    @staticmethod
    def _close_nsfw_recognizers(recognizers: list[NsfwRecognizer]) -> list[NsfwRecognizer]:
        seen: set[int] = set()
        failed: list[NsfwRecognizer] = []
        for recognizer in recognizers:
            identity = id(recognizer)
            if recognizer is None or identity in seen:
                continue
            seen.add(identity)
            close = getattr(recognizer, "close", None)
            if callable(close):
                try:
                    closed = close()
                except Exception as exc:
                    logger.warning(
                        "关闭目录刮削 MetaTube 识别器失败 type=%s",
                        type(exc).__name__,
                    )
                    failed.append(recognizer)
                    continue
                if closed is False:
                    logger.warning(
                        "关闭目录刮削 MetaTube 识别器未完成，已保留供后续重试"
                    )
                    failed.append(recognizer)
        return failed

    def _retire_nsfw_recognizer_locked(self, recognizer) -> list[NsfwRecognizer]:
        if recognizer is None:
            return []
        identity = id(recognizer)
        if self._nsfw_active_leases.get(identity, 0) > 0:
            self._retired_nsfw_recognizers[identity] = recognizer
            return []
        self._retired_nsfw_recognizers.pop(identity, None)
        return [recognizer]

    def _retry_inactive_retired_nsfw_locked(self) -> bool:
        """固定为 current + 至多一个 retired；active 旧代也会阻止扩代。"""
        blocked = False
        for identity, recognizer in list(self._retired_nsfw_recognizers.items()):
            if self._nsfw_active_leases.get(identity, 0) > 0:
                blocked = True
                continue
            if self._close_nsfw_recognizers([recognizer]):
                blocked = True
            else:
                self._retired_nsfw_recognizers.pop(identity, None)
        return not blocked

    def _resolve_nsfw_recognizer_locked(
        self,
        rules: OrganizeRules,
    ) -> tuple[NsfwRecognizer | None, list[NsfwRecognizer]]:
        operation_depth = int(getattr(self._operation_depth, "value", 0) or 0)
        if self._closed or (self._closing and operation_depth <= 0):
            return None, []
        if not rules.nsfw_enabled or not (rules.nsfw_metatube_endpoint or "").strip():
            return None, []
        key = (
            (rules.nsfw_metatube_endpoint or "").strip(),
            (rules.nsfw_metatube_token or ""),
            (rules.nsfw_strip_domains or ""),
            (rules.nsfw_timeout_seconds or 8),
        )
        if self._cached_nsfw_key == key and self._cached_nsfw_recognizer is not None:
            return self._cached_nsfw_recognizer, []
        if not self._retry_inactive_retired_nsfw_locked():
            return None, []

        previous = self._cached_nsfw_recognizer
        self._cached_nsfw_key = None
        self._cached_nsfw_recognizer = None
        if previous is not None:
            identity = id(previous)
            if self._nsfw_active_leases.get(identity, 0) > 0:
                self._retired_nsfw_recognizers[identity] = previous
            elif self._close_nsfw_recognizers([previous]):
                self._retired_nsfw_recognizers[identity] = previous
                return None, []

        from app.modules.nsfw import NsfwRecognizer
        try:
            recognizer = NsfwRecognizer(
                key[0], key[1], strip_domains=key[2], timeout=key[3],
            )
        except ValueError:
            return None, []
        self._cached_nsfw_key = key
        self._cached_nsfw_recognizer = recognizer
        return recognizer, []

    @contextmanager
    def _nsfw_recognizer_lease(self, rules: OrganizeRules):
        with self._nsfw_lock:
            recognizer, recognizers_to_close = self._resolve_nsfw_recognizer_locked(rules)
            if recognizer is not None:
                identity = id(recognizer)
                self._nsfw_active_leases[identity] = (
                    self._nsfw_active_leases.get(identity, 0) + 1
                )
        failed = self._close_nsfw_recognizers(recognizers_to_close)
        if failed:
            with self._nsfw_lock:
                for item in failed:
                    self._retired_nsfw_recognizers[id(item)] = item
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
                        if retired is not None and not self._close_nsfw_recognizers(
                            [retired]
                        ):
                            self._retired_nsfw_recognizers.pop(identity, None)

    def _recognize(self, filename: str, parent_path: str, rules: OrganizeRules) -> MatchResult:
        with self._nsfw_recognizer_lease(rules) as recognizer:
            if recognizer is not None:
                match = recognizer.match(filename, parent_path)
                if match is not None:
                    return match
        if rules.nsfw_exclusive:
            return Organizer._nsfw_unresolved_match()
        return self.scraper.match(filename, parent_path)

    @_directory_scrape_operation
    def inspect_target(self, owner: str, file_id: str) -> dict:
        """按真实云盘对象ID检查目录或单文件，不依赖会话中的最近选择。"""
        if not isinstance(owner, str) or not owner.strip():
            raise DirectoryScrapeRequestError("刮削检查必须提供owner")
        if not isinstance(file_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,180}", file_id):
            raise DirectoryScrapeRequestError("云盘对象ID无效")
        target = self.client.file_info(file_id)
        if target is None:
            raise DirectoryScrapeRequestError("所选对象不存在或已被移动")
        payload = self.inspect(owner, file_id) if target.is_dir else self.inspect_file(owner, file_id)
        return {**payload, "scope_type": "directory" if target.is_dir else "file", "scope_id": file_id}

    @_directory_scrape_operation
    def search_target(
        self, owner: str, file_id: str, query: str = "", media_type: str = "auto", year: str = "",
    ) -> dict:
        """返回完整检查事实及候选身份，不截成Agent候选编号。"""
        inspected = self.inspect_target(owner, file_id)
        candidates = self.search(owner, inspected["inspection_id"], query, media_type, year)
        return {**inspected, "candidates": candidates}

    @_directory_scrape_operation
    def build_execution(
        self, owner: str, file_id: str, media_type: str, *,
        provider: str = "tmdb", external_id: str = "", tmdb_id: str = "",
        season: int | None = None, episode: int | None = None, numbering_mode: str = "auto",
    ) -> dict:
        """只读冻结真实对象与明确媒体身份；沿用持久任务payload，无新计划仓储。"""
        if not isinstance(owner, str) or not owner.strip():
            raise DirectoryScrapeRequestError("刮削执行必须提供owner")
        if provider not in {"tmdb", "metatube"} or media_type not in {"movie", "tv"}:
            raise DirectoryScrapeRequestError("媒体来源或类型无效")
        if not isinstance(tmdb_id, str) or not isinstance(external_id, str):
            raise DirectoryScrapeRequestError("媒体身份必须是字符串")
        selected_id = tmdb_id or external_id
        if provider == "tmdb":
            if not selected_id.isdigit() or (external_id and external_id != selected_id):
                raise DirectoryScrapeRequestError("TMDB身份无效或不一致")
        elif tmdb_id or media_type != "movie" or not re.fullmatch(r"[A-Za-z0-9._:-]{1,180}", external_id):
            raise DirectoryScrapeRequestError("MetaTube身份无效")
        execution_owner = signed_context_fingerprint({"owner": owner}, domain="guangya-directory-scrape-job-owner")
        inspected = self.inspect_target(execution_owner, file_id)
        preview = self.preview(execution_owner, inspected["inspection_id"], selected_id if provider == "tmdb" else "",
            media_type, provider=provider, external_id=external_id, season=season, episode=episode,
            numbering_mode=numbering_mode, selection_source="automatic")
        preview_id = preview["preview_id"]
        try:
            record = self.store.get_preview(execution_owner, preview_id)
            candidate = {"candidate_number": 1, "provider": provider, "external_id": selected_id,
                         "tmdb_id": selected_id if provider == "tmdb" else "", "media_type": media_type}
            payload = self._execution_payload(
                record, candidate, execution_owner, version=2, season=season, episode=episode,
            )
            return {"preview": {key: value for key, value in preview.items() if key not in {"inspection_id", "preview_id"}},
                    "fingerprint": payload["expected_context"], "execution_payload": payload}
        finally:
            self.store.consume_preview(execution_owner, preview_id)

    @staticmethod
    def _execution_payload(
        record: PreviewRecord, candidate: dict, execution_owner: str, *,
        version: int, season: int | None, episode: int | None,
    ) -> dict:
        summary = summarize_scrape_preview(
            record.payload, {**candidate, "title": record.match.title, "year": record.match.year},
        )
        snapshot: dict[str, Any] = {
            "scope_type": record.scope_type, "scope_id": record.scope_id,
            "selected_candidate": candidate,
            "preview_arguments": {
                "candidate_number": candidate["candidate_number"], "numbering_mode": record.numbering_mode,
                **({"season": season} if season is not None else {}),
                **({"episode": episode} if episode is not None else {}),
            },
            "preview_guard": {key: summary[key] for key in (
                "candidate_number", "plan_count", "companion_count", "conflict_count", "actions",
            )},
            "selection_source": record.selection_source,
        }
        if version == FROZEN_DIRECTORY_SCRAPE_VERSION:
            snapshot["probe_snapshot"] = {
                "source": record.inspection.fingerprint,
                "profiles": [[*key, profile] for key, profile in sorted(record.frozen_probe_payloads.items())],
            }
        return {
            "version": version, "execution_owner": execution_owner,
            "expected_context": scrape_execution_fingerprint(snapshot, record), "flow": snapshot,
        }

    @_directory_scrape_operation
    def submit_preview(self, owner: str, preview_id: str, *, queue_if_busy: bool) -> dict:
        """以原预览 ID 幂等受理 Web 请求，重启后同一会话仍可查询。"""
        from app.modules.organize_tasks import get_organize_manager

        manager = get_organize_manager()

        def replay():
            task = manager.task_result(preview_id, web_owner=owner)
            if task and task.get("durable") and task.get("error_code") != "operation_busy":
                return {
                    "ok": True, "task_id": preview_id, "message": task["message"],
                    "queued": task["status"] == "queued", "queue_position": task.get("queue_position", 0),
                    "replayed": True,
                }
            return None

        existing = replay()
        if existing:
            return existing
        try:
            record = self.store.get_preview(owner, preview_id)
        except DirectoryScrapeGoneError:
            existing = replay()
            if existing:
                return existing
            raise
        match = record.match
        candidate = {
            "candidate_number": 1, "provider": Organizer._match_provider(match),
            "external_id": Organizer._match_external_id(match), "tmdb_id": match.tmdb_id,
            "media_type": match.media_type,
        }
        execution_owner = signed_context_fingerprint({"owner": owner}, domain="guangya-directory-scrape-job-owner")
        payload = self._execution_payload(
            record, candidate, execution_owner, version=FROZEN_DIRECTORY_SCRAPE_VERSION,
            season=record.season_override, episode=record.episode_override,
        )
        _scrape_execution_context(payload)
        task = manager.start_durable_operation(
            "目录刮削", record.inspection.directory_name,
            job_kind="directory_scrape", owner=owner, payload=payload,
            dedupe_key=f"directory-scrape:{preview_id}", job_id=preview_id, queue_if_busy=queue_if_busy,
        )
        if task["ok"]:
            self.store.consume_preview(owner, preview_id)
            return task
        return replay() or task

    @_directory_scrape_operation
    def submit_execution(
        self, owner: str, payload: dict[str, Any], *, on_admitted: Callable[..., None] | None = None,
    ) -> dict:
        """复验冻结payload后受理到原持久队列；相同冻结事实复用原任务回执。"""
        from app.modules.organize_tasks import get_organize_manager, get_organize_operation_status
        from app.repositories.organize_operation_jobs import (
            OrganizeOperationAdmissionError,
            organize_operation_dedupe_digest,
            organize_operation_owner_digest,
            organize_operation_public_ref,
        )

        execution_owner, expected, snapshot = _scrape_execution_context(payload)
        if not isinstance(owner, str) or not owner.strip() or execution_owner != signed_context_fingerprint(
            {"owner": owner}, domain="guangya-directory-scrape-job-owner",
        ):
            raise DirectoryScrapeConflictError("刮削任务归属不一致")
        dedupe_key = f"agent-directory-scrape:{owner}:{expected}"
        owner_digest = organize_operation_owner_digest(owner)
        digest = organize_operation_dedupe_digest(owner_digest, dedupe_key)
        def existing_receipt(*, admit=False):
            with db.get_conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM organize_operation_jobs WHERE owner_digest=? AND dedupe_digest=? "
                    "AND job_kind='agent_directory_scrape' ORDER BY created_at,job_id LIMIT 1",
                    (owner_digest, digest),
                ).fetchone()
                if row is None:
                    return None
                if admit and on_admitted is not None:
                    try:
                        on_admitted(conn, row, True)
                    except Exception as exc:
                        raise OrganizeOperationAdmissionError() from exc
            result = get_organize_operation_status(organize_operation_public_ref(row["job_id"]), owner=owner)
            result["data"].update(replayed=admit, operation_ref=organize_operation_public_ref(row["job_id"]))
            return result
        existing = existing_receipt(admit=True)
        if existing is not None:
            return existing
        _, restored_owner, preview_id = _restore_directory_scrape_preview(self, payload)
        self.store.consume_preview(restored_owner, preview_id)
        task = get_organize_manager().start_durable_operation(
            "目录刮削", "已确认目录", job_kind="agent_directory_scrape", owner=owner,
            payload=payload, dedupe_key=dedupe_key, on_admitted=on_admitted,
        )
        if not task.get("ok"):
            return existing_receipt() or {"ok": False, "status": str(task.get("error_code") or "unavailable"),
                    "summary": str(task.get("error") or "光鸭整理队列当前不可用"), "data": {}}
        reference = organize_operation_public_ref(task["task_id"])
        return {"ok": True, "status": "accepted", "summary": "目录刮削已排队" if task.get("queued") else "目录刮削任务已启动",
                "data": {"operation_ref": reference, "queued": bool(task.get("queued")),
                    "queue_position": max(0, int(task.get("queue_position") or 0)),
                    "replayed": bool(task.get("replayed")), "plan_count": snapshot["preview_guard"]["plan_count"],
                    "match": dict(snapshot["selected_candidate"])}}

    @_directory_scrape_operation
    def inspect(self, owner: str, directory_id: str) -> dict:
        rules = self.rules_loader().for_source(directory_id, client=self.client)
        inspection = DirectoryMediaInspector(
            client=self.client,
            scraper=self.scraper,
        ).inspect(directory_id, rules)
        inspection_id = self.store.put_inspection(
            owner,
            inspection,
            rules,
            scope_type="directory",
            scope_id=directory_id,
        )
        return self._inspection_payload(inspection_id, inspection, rules)

    @_directory_scrape_operation
    def inspect_file(self, owner: str, file_id: str) -> dict:
        rules = self.rules_loader().for_source(file_id, client=self.client)
        inspection = DirectoryMediaInspector(
            client=self.client,
            scraper=self.scraper,
        ).inspect_file(file_id, rules)
        inspection_id = self.store.put_inspection(
            owner,
            inspection,
            rules,
            scope_type="file",
            scope_id=file_id,
        )
        return self._inspection_payload(inspection_id, inspection, rules)

    @staticmethod
    def _normalize_episode_overrides(
        record: InspectionRecord,
        media_type: str,
        season: int | None,
        episode: int | None,
    ) -> tuple[int | None, int | None]:
        if media_type != "tv":
            return None, None
        for label, value, minimum, maximum in (
            ("季号", season, 0, 99),
            ("集号", episode, 1, 999),
        ):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise DirectoryScrapeRequestError(f"{label}必须是整数")
            if not minimum <= value <= maximum:
                raise DirectoryScrapeRequestError(f"{label}超出允许范围")
        if record.scope_type == "directory":
            if episode is not None:
                raise DirectoryScrapeRequestError("目录刮削只能统一指定季号，不能覆盖全部集号")
            resolved_season = season if season is not None else record.inspection.season
            return resolved_season, None
        if record.scope_type != "file":
            raise DirectoryScrapeRequestError("刮削作用域无效，请重新检查")
        has_explicit_override = season is not None or episode is not None
        if not has_explicit_override:
            # 文件检查结果只是解析线索，不是用户确认的位置。若在这里把
            # S01E00、07.5 等检查结果重新注入为 manual override，会覆盖
            # Organizer 的 Season 00 自动映射。普通文件仍会由统一解析器
            # 恢复原季集，因此这里只保留真正由用户填写的覆盖值。
            return None, None
        resolved_episode = episode if episode is not None else record.inspection.episode
        resolved_season = season if season is not None else record.inspection.season
        if has_explicit_override and resolved_season is not None and resolved_episode is None:
            raise DirectoryScrapeRequestError("请同时指定集号")
        if resolved_episode is not None and resolved_season is None:
            resolved_season = 1
        return resolved_season, resolved_episode

    def _inspection_payload(
        self,
        inspection_id: str,
        inspection: DirectoryInspection,
        rules: OrganizeRules,
    ) -> dict:
        target = self.client.file_info(rules.target_dir_id)
        return {
            "inspection_id": inspection_id,
            "directory": {
                "id": inspection.directory_id,
                "name": inspection.directory_name,
            },
            "media_type": inspection.media_type,
            "suggested_query": inspection.suggested_query,
            "season": inspection.season,
            "episode": inspection.episode,
            "season_inferred": inspection.season_inferred,
            "requires_manual_match": inspection.requires_manual_match,
            "nsfw_only": rules.nsfw_exclusive,
            "tmdb_enabled": not rules.nsfw_exclusive,
            "metatube_configured": bool(
                rules.nsfw_enabled and (rules.nsfw_metatube_endpoint or "").strip()
            ),
            "manual_match_reason": inspection.manual_match_reason,
            "counts": dict(inspection.counts),
            "videos": [asdict(item) for item in inspection.videos],
            "companions": [asdict(item) for item in inspection.companions],
            "directories": [asdict(item) for item in inspection.directories],
            "pending_videos": [
                {
                    "file_id": item.file.file_id,
                    "name": item.file.name,
                    "relative_dir": item.file.relative_dir,
                    "reason": item.reason,
                }
                for item in inspection.pending_videos
            ],
            "archive_target": {
                "id": rules.target_dir_id,
                "name": target.name if target is not None else rules.target_dir_id,
            },
            "rules_summary": {
                "rename_enabled": rules.rename_enabled,
                "conflict_strategy": rules.conflict_strategy,
                "keep_multi_versions": rules.keep_multi_versions,
                "link_strm": rules.link_strm,
                "emby_refresh": rules.emby_refresh,
            },
        }

    @_directory_scrape_operation
    def search(
        self,
        owner: str,
        inspection_id: str,
        query: str,
        media_type: str,
        year: str = "",
    ) -> list[dict]:
        record = self.store.get_inspection(owner, inspection_id)
        search_query = (query or record.inspection.suggested_query).strip()
        if not search_query:
            raise DirectoryScrapeRequestError(
                "请输入番号或文件名" if record.rules.nsfw_exclusive else "请输入 TMDB 搜索词"
            )
        normalized_type = (media_type or "auto").strip().lower()
        if normalized_type not in {"auto", "movie", "tv"}:
            raise DirectoryScrapeRequestError("媒体类型只能是自动、电影或剧集")
        types = (
            (record.inspection.media_type,)
            if normalized_type == "auto"
            else (normalized_type,)
        )
        candidates: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        if not record.rules.nsfw_exclusive:
            for current_type in types:
                for candidate in self.scraper.search_candidates(
                    search_query,
                    (year or "").strip(),
                    current_type,
                ):
                    key = ("tmdb", candidate.tmdb_id, current_type)
                    if not candidate.tmdb_id or key in seen:
                        continue
                    seen.add(key)
                    candidates.append(self._candidate_payload(candidate, current_type))
        if normalized_type in {"auto", "movie"}:
            with self._nsfw_recognizer_lease(record.rules) as recognizer:
                if recognizer is not None:
                    for candidate in recognizer.candidates(search_query):
                        key = (
                            (candidate.provider or "metatube"),
                            (candidate.external_id or ""),
                            "movie",
                        )
                        if not candidate.external_id or key in seen:
                            continue
                        seen.add(key)
                        candidates.append(self._candidate_payload(candidate, "movie"))
        candidates.sort(
            key=lambda item: (
                0 if item.get("provider") == "metatube" and float(item.get("score") or 0) >= 1 else 1,
                -float(item.get("score") or 0),
                str(item.get("title") or "").casefold(),
                str(item.get("external_id") or item.get("tmdb_id") or ""),
            )
        )
        return candidates

    @_directory_scrape_operation
    def external_hints(
        self,
        owner: str,
        inspection_id: str,
        query: str,
        media_type: str,
    ) -> dict:
        """按需查询豆瓣/Bangumi 线索；结果不参与自动评分，也不写入映射。"""
        record = self.store.get_inspection(owner, inspection_id)
        if record.rules.nsfw_exclusive:
            raise DirectoryScrapeRequestError(
                "成人番号专用来源不使用豆瓣、Bangumi 或普通 TMDB 线索"
            )
        search_query = (query or record.inspection.suggested_query).strip()
        if not search_query:
            raise DirectoryScrapeRequestError("请输入外部资料搜索词")
        normalized_type = (media_type or "auto").strip().lower()
        if normalized_type not in {"auto", "movie", "tv"}:
            raise DirectoryScrapeRequestError("媒体类型只能是自动、电影或剧集")
        resolved_type = (
            record.inspection.media_type
            if normalized_type == "auto"
            else normalized_type
        )
        return self.query_external_hints(search_query, resolved_type)

    @staticmethod
    def query_external_hints(search_query: str, resolved_type: str) -> dict:
        """查询共享外部识别线索；光鸭与本地只负责提供已校验的查询上下文。"""
        from app.modules.recognition_hints import enabled_hint_providers

        providers = list(enabled_hint_providers(resolved_type))
        if not providers:
            return {
                "query": search_query,
                "items": [],
                "errors": [{
                    "provider": "external_hints",
                    "code": "disabled",
                    "message": "整理规则中的豆瓣/Bangumi 辅助识别均未开启",
                    "retry_after": 0,
                }],
                "providers_attempted": [],
                "providers_succeeded": [],
                "advisory": "启用后会在普通 TMDB 失败时辅助自动整理；人工线索仍需 TMDB 复核",
            }

        from app.discovery.search import get_discovery_search_service

        try:
            result = get_discovery_search_service().search(
                search_query,
                1,
                providers,
                timeout_seconds=5.0,
            )
        except ValueError as exc:
            raise DirectoryScrapeRequestError(str(exc)) from exc

        items = []
        for card in result.items:
            if resolved_type in {"movie", "tv"} and card.media_type != resolved_type:
                continue
            items.append({
                "provider": card.provider,
                "external_id": card.external_id,
                "media_type": card.media_type,
                "title": card.title,
                "original_title": card.original_title,
                "year": card.year,
                "rating": card.rating,
                "rating_source": card.rating_source,
                "overview": card.overview,
            })
            if len(items) >= 12:
                break
        return {
            "query": result.query,
            "items": items,
            "errors": list(result.errors),
            "providers_attempted": list(result.providers_attempted),
            "providers_succeeded": list(result.providers_succeeded),
            "advisory": "外部线索主要用于自动整理失败后的第二轮 TMDB 查询；不会直接写入 TMDB ID 或锁定",
        }

    @_directory_scrape_operation
    def preview(
        self,
        owner: str,
        inspection_id: str,
        tmdb_id: str,
        media_type: str,
        *,
        provider: str = "tmdb",
        external_id: str = "",
        season: int | None = None,
        episode: int | None = None,
        numbering_mode: str = "auto",
        selection_source: Literal["manual", "automatic"] = "manual",
        frozen_probe_payloads: FrozenProbePayloads | None = None,
    ) -> dict:
        record = self.store.get_inspection(owner, inspection_id)
        if media_type not in {"movie", "tv"}:
            raise DirectoryScrapeRequestError("媒体类型只能是电影或剧集")
        normalized_type = media_type
        raw_numbering_mode = (numbering_mode or "auto").strip().lower()
        if raw_numbering_mode not in NUMBERING_MODES:
            raise DirectoryScrapeRequestError("剧集编号模式无效")
        normalized_numbering_mode = normalize_numbering_mode(raw_numbering_mode)
        season_override, episode_override = self._normalize_episode_overrides(
            record,
            normalized_type,
            season,
            episode,
        )
        try:
            current = self._inspect_scope(
                record.scope_type,
                record.scope_id,
                record.rules,
            )
        except ValueError as exc:
            raise DirectoryScrapeConflictError("目录内容已变化，请重新检查") from exc
        if current.fingerprint != record.inspection.fingerprint:
            raise DirectoryScrapeConflictError("目录内容已变化，请重新检查")
        resolved_provider = (provider or "tmdb").strip().lower()
        if record.rules.nsfw_exclusive and resolved_provider != "metatube":
            raise DirectoryScrapeRequestError(
                "成人番号专用来源只接受 MetaTube 精确番号候选"
            )
        requested_tmdb_id = (tmdb_id or "").strip()
        if resolved_provider == "metatube":
            with self._nsfw_recognizer_lease(record.rules) as recognizer:
                if recognizer is None:
                    raise DirectoryScrapeRequestError("MetaTube 成人内容识别未启用或配置无效")
                try:
                    match, detail = recognizer.resolve(external_id or "")
                except Exception as exc:
                    raise DirectoryScrapeRequestError(
                        str(exc) or "MetaTube 详情不存在或无法确认"
                    ) from exc
            # 人工选定的真实详情是媒体身份；原名只决定已检查的文件范围，不否决纠正。
            normalized_type = "movie"
        else:
            # 先取含演职员的完整详情；真实 TMDBScraper 随后的 match_from_tmdb
            # 会直接复用同一详情，避免一次候选点击连续发出两次详情请求。
            detail = self.scraper.get_detail_with_credits(requested_tmdb_id, normalized_type)
            if not detail:
                raise DirectoryScrapeRequestError("TMDB 详情不存在或无法确认")
            match = self.scraper.match_from_tmdb(requested_tmdb_id, normalized_type)
            if not match.tmdb_id or match.need_confirm:
                raise DirectoryScrapeRequestError("TMDB 详情不存在或无法确认")
        season_detail_loader = Organizer._declared_callable(self.scraper, "get_tv_season_detail")
        position_overrides, episode_mappings = self._mapped_position_overrides(
            current,
            detail,
            normalized_numbering_mode,
            season_override=season_override,
            episode_override=episode_override,
            season_detail_loader=(
                season_detail_loader if callable(season_detail_loader) else None
            ),
        )
        organizer = Organizer(
            client=PreviewSnapshotGuangYaClient(self.client, current),
            scraper=FixedMatchScraper(
                self.scraper,
                match,
                detail,
                season_override=season_override,
                episode_override=episode_override,
                preserve_specials=record.scope_type == "directory",
                position_overrides=position_overrides,
            ),
        )
        plans, stats = organizer.organize(
            record.inspection.directory_id,
            record.rules,
            dry_run=True,
            post_actions=False,
            # 只有首次预览生成探测证据，恢复严格重用已确认规格。
            media_probe_cache_only=frozen_probe_payloads is not None,
            frozen_probe_payloads=frozen_probe_payloads,
        )
        for plan in plans:
            mapping = episode_mappings.get(str(plan.file_id))
            if mapping is not None:
                plan.source_season = mapping.source_season
                plan.source_episode = mapping.source_episode
                plan.episode_mapping = mapping
        self._apply_pending_stats(stats, current)
        companion_plans = self._companion_plans(current, plans, organizer)
        signature = self._plan_signature(plans, companion_plans)
        target_snapshot = self._target_snapshot(plans, record.rules, organizer)
        target = self.client.file_info(record.rules.target_dir_id)
        payload = {
            "cloud_write": False,
            "inspection_id": inspection_id,
            "directory": {
                "id": record.inspection.directory_id,
                "name": record.inspection.directory_name,
            },
            "counts": dict(record.inspection.counts),
            "pending_videos": [
                {
                    "file_id": item.file.file_id,
                    "name": item.file.name,
                    "relative_dir": item.file.relative_dir,
                    "reason": item.reason,
                }
                for item in record.inspection.pending_videos
            ],
            "archive_target": {
                "id": record.rules.target_dir_id,
                "name": target.name if target is not None else record.rules.target_dir_id,
            },
            "match": self._match_payload(match, detail),
            "plans": [self._plan_payload(plan) for plan in plans],
            "companion_plans": companion_plans,
            "stats": dict(stats),
            "rules": organize_rules_snapshot(record.rules),
            "numbering": {
                "mode": normalized_numbering_mode,
                "changed": sum(1 for item in episode_mappings.values() if item.changed),
            },
        }
        preview_id = self.store.put_preview(
            owner,
            inspection_id,
            record.inspection,
            record.rules,
            match,
            detail,
            plans,
            companion_plans,
            signature,
            target_snapshot,
            stats,
            payload,
            selection_source=selection_source,
            scope_type=record.scope_type,
            scope_id=record.scope_id,
            season_override=season_override,
            episode_override=episode_override,
            numbering_mode=normalized_numbering_mode,
            position_overrides=position_overrides,
        )
        payload["preview_id"] = preview_id
        stored = self.store.get_preview(owner, preview_id)
        stored.payload["preview_id"] = preview_id
        return payload

    @_directory_scrape_operation
    def auto_match(self, owner: str, inspection_id: str) -> dict:
        record = self.store.get_inspection(owner, inspection_id)
        inspection = record.inspection

        def requires_manual(message: str, candidates: list[dict] | None = None) -> dict:
            return {
                "status": "requires_manual",
                "inspection_id": inspection_id,
                "suggested_query": inspection.suggested_query,
                "media_type": inspection.media_type,
                "message": message,
                "candidates": candidates or [],
            }

        if inspection.requires_manual_match:
            return requires_manual(inspection.manual_match_reason)
        representative = inspection.representative
        if record.scope_type == "directory" and not record.rules.nsfw_exclusive:
            # 有显式 ID 的文件优先；否则正片比无编号花絮更能证明作品身份。
            representative_id = representative.file_id
            representative = min(
                inspection.videos,
                key=lambda item: (
                    not bool(_resolve_explicit_tmdb_marker(item.name)[0]),
                    item.season == 0, item.file_id != representative_id,
                ),
            )
        recognition_name = representative.name
        parent_path = DirectoryMediaInspector._recognition_parent_path(
            inspection.directory_name, representative.relative_dir,
        )
        file_context = extract_recognition_context(representative.name)
        file_tmdb_id, file_marker_conflict = _resolve_explicit_tmdb_marker(representative.name)
        use_directory_title = (
            inspection.media_type == "tv" and inspection.suggested_query
            and not file_tmdb_id and not file_marker_conflict
            and (representative.season == 0 or DirectoryMediaInspector._weak_identity_title(file_context.filename_title))
        )
        if use_directory_title:
            ext = representative.name.rsplit(".", 1)[-1] if "." in representative.name else "mkv"
            recognition_name = f"{inspection.suggested_query}.S01E01.{ext}"
        match = self._recognize(recognition_name, parent_path, record.rules)
        has_identity = bool(
            match.tmdb_id or (getattr(match, "provider", "") and getattr(match, "external_id", ""))
        )
        if (
            not has_identity
            or match.need_confirm
            or match.media_type != inspection.media_type
        ):
            candidates = [
                self._candidate_payload(
                    candidate,
                    "tv" if candidate.media_type == "tv" else "movie",
                )
                for candidate in list(match.candidates or [])
                if candidate.tmdb_id or candidate.external_id
            ]
            return requires_manual(
                "自动匹配类型与目录检测类型不一致，需要人工确认"
                if has_identity and match.media_type != inspection.media_type
                else match.error or "自动匹配结果需要人工确认",
                candidates,
            )
        if record.scope_type == "directory" and match.tmdb_id:
            if conflict := _automatic_directory_tmdb_conflict(inspection, match.tmdb_id):
                return requires_manual(conflict)
        preview = self.preview(
            owner, inspection_id, match.tmdb_id, match.media_type,
            selection_source="automatic",
            provider=str(getattr(match, "provider", "") or "tmdb"),
            external_id=str(getattr(match, "external_id", "") or ""),
        )
        if match.media_type == "tv":
            prepared = self.store.get_preview(owner, preview["preview_id"])
            for plan in prepared.plans:
                if plan.confirmation_constraint == "unresolved_chapter_season":
                    self.store.consume_preview(owner, preview["preview_id"])
                    return requires_manual(plan.note)
        return {"status": "matched", **preview}

    @_directory_scrape_operation
    def execute_preview(
        self, owner: str, preview_id: str, *,
        cancel_check: Callable[[], None] | None = None,
    ) -> dict:
        record = self.store.claim_preview(owner, preview_id)
        cancel_event = _CallbackCancelEvent(cancel_check) if cancel_check else None

        def cancellation_requested() -> bool:
            return (cancel_event is not None and cancel_event.is_set())

        def check_cancel() -> None:
            if cancellation_requested():
                raise OrganizeOperationCancelled("光鸭操作已取消")

        try:
            check_cancel()
            # 预览保存的是“来源级”规则快照。成人专用来源会在全局规则上
            # 额外启用 nsfw_exclusive，因此执行阶段也必须按同一 scope 重新
            # 派生规则；直接拿全局规则比较会把合法成人预览误判成规则变化。
            current_rules = self.rules_loader().for_source(record.scope_id, client=self.client)
            if organize_rules_snapshot_changes(
                organize_rules_snapshot(record.rules), current_rules,
            ):
                raise DirectoryScrapeConflictError("光鸭整理规则已变化，请重新检查并生成预览")
            check_cancel()
            try:
                current = self._inspect_scope(
                    record.scope_type,
                    record.scope_id,
                    current_rules,
                )
            except ValueError as exc:
                raise DirectoryScrapeConflictError("目录内容已变化，请重新检查并生成预览") from exc
            if current.fingerprint != record.inspection.fingerprint:
                raise DirectoryScrapeConflictError("目录内容已变化，请重新检查并生成预览")
            check_cancel()
            operation_token = f"manual-{uuid.uuid4().hex}"
            from app.modules.organize_probe_notifications import (
                build_notification_context,
            )

            notification_context = build_notification_context(
                operation_token=operation_token,
                notify_enabled=current_rules.notify_enabled,
                topic_enabled=current_rules.notify_enabled and current_rules.library_notify,
            )
            # 最终重扫只验证原确认版本，不能以 current 或实时属性重新绑定授权。
            source_snapshots = {
                item.file_id: self._as_cloud_file(item)
                for item in (*record.inspection.videos, *record.inspection.companions)
            }
            source_snapshots.update({
                item.file_id: GuangYaFile(
                    item.file_id, item.name, True, 0, item.etag, item.parent_id,
                )
                for item in record.inspection.directories
            })
            source_member_ids = frozenset(source_snapshots)
            directory_scope = record.scope_type == "directory"
            release_promos = None
            if directory_scope:
                release_promos = () if record.inspection.pending_videos else record.inspection.release_promos
            organizer = Organizer(
                client=self.client,
                scraper=FixedMatchScraper(
                    self.scraper,
                    record.match,
                    record.detail,
                    season_override=record.season_override,
                    episode_override=record.episode_override,
                    preserve_specials=directory_scope,
                    position_overrides=record.position_overrides,
                ),
                release_promos=release_promos,
            )

            def validate_plan(plans: list[OrganizePlan]) -> list[OrganizeGroupTask]:
                if self._target_snapshot(record.plans, current_rules, organizer) != record.target_snapshot:
                    raise DirectoryScrapeConflictError("归档目标内容已变化，请重新检查并确认")
                companions = self._companion_plans(current, plans, organizer)
                if self._plan_signature(plans, companions) != record.signature:
                    raise DirectoryScrapeConflictError("归档计划已变化，请重新检查并确认")
                preview_order = {plan.file_id: index for index, plan in enumerate(record.plans)}
                plans.sort(key=lambda plan: preview_order[plan.file_id])
                check_cancel()
                if not directory_scope or current.pending_videos:
                    return []
                return enumerate_group_tasks(
                    PreviewSnapshotGuangYaClient(organizer.client, current),
                    source_dir_id=current.directory_id, source_name=current.directory_name,
                    video_exts=organizer.video_exts(current_rules),
                    protected_source_ids=staging_ids,
                    nsfw_enabled=current_rules.nsfw_enabled, source_member_ids=source_member_ids,
                ).tasks

            check_cancel()
            from app.modules.download_staging_cleanup import source_inside_protected_staging
            from app.modules.organize_execution import assert_staging_write_allowed
            from app.modules.organize_tasks import _cleanup_manual_source_root
            from app.repositories import download_requests as download_requests_repo
            from app.repositories.download_staging import list_staging_cleanup_requests

            staging_ids = download_requests_repo.list_protected_guangya_staging_ids()
            active_ids = {str(row["gy_target_dir"]) for row in list_staging_cleanup_requests(active_only=True)}
            if active_ids.intersection(source_member_ids) or source_inside_protected_staging(
                self.client, current.directory_id, active_ids,
            ):
                raise DirectoryScrapeConflictError("下载目录仍在写入或整理中，请等待当前任务完成后重新预览")
            assert_staging_write_allowed(self.client, target_id=current_rules.target_dir_id)
            _plans, stats = organizer.organize(
                record.inspection.directory_id,
                current_rules,
                dry_run=False,
                post_actions=False,
                source_member_ids=source_member_ids,
                source_snapshots=source_snapshots,
                validate_plan=validate_plan,
                source_name=record.inspection.directory_name,
                protected_source_ids=staging_ids,
                require_complete_scan=True,
                media_probe_cache_only=True,
                frozen_probe_payloads=record.frozen_probe_payloads,
                cancel_event=cancel_event,  # type: ignore[arg-type]
                operation_token=operation_token,
                notification_context=notification_context,
            )
        except Exception:
            self.store.release_preview(owner, preview_id)
            raise

        # Organizer 返回即代表写入执行已结算；后续回执失败不能重新开放预览。
        self.store.consume_preview(owner, preview_id)
        self._apply_pending_stats(stats, current)
        # 所有收尾步骤共用取消门，顺序仍为源目录清理、通知、联动。
        for finish in (
            lambda: _cleanup_manual_source_root(
                organizer, record.scope_id, current.directory_name, current_rules, stats,
                trigger_type="manual" if directory_scope else "file",
                cancel_check=cancellation_requested,
                release_source_id=record.scope_id if directory_scope else "",
            ),
            lambda: Organizer.notify_directory_results(
                stats, current_rules, source_name=record.inspection.directory_name),
            lambda: Organizer.trigger_post_actions(
                stats, current_rules, source_name=record.inspection.directory_name),
        ):
            if cancellation_requested():
                stats["stopped"] = 1
            if stats.get("stopped"):
                break
            finish()
        log_ids = []
        try:
            new_rows = db.list_organize_logs_by_operation_token(operation_token)
            log_ids = sorted(int(row["id"]) for row in new_rows)
        except Exception as exc:
            stats["audit_failures"] = int(stats.get("audit_failures") or 0) + 1
            logger.warning(
                "目录刮削已执行但回执读取失败 type=%s",
                type(exc).__name__,
            )
        else:
            self._record_successful_manual_confirmations(record, new_rows)
        return {
            "preview_id": preview_id,
            "directory": record.inspection.directory_name,
            "stats": stats,
            "log_ids": log_ids,
        }

    def _record_successful_manual_confirmations(
        self,
        record: PreviewRecord,
        rows: list[Row],
    ) -> None:
        """仅把真正写入成功的人工预览结果沉淀为后续稳定知识。"""
        selected_id = (record.match.tmdb_id or "").strip()
        if (
            record.selection_source != "manual"
            or not selected_id
            or record.match.media_type not in {"movie", "tv"}
            or (record.match.provider or "tmdb").strip().lower() not in {"", "tmdb"}
        ):
            return
        confirm = getattr(self.scraper, "confirm", None)
        if not callable(confirm):
            return
        successful_ids = {
            str(row["file_id"])
            for row in rows
            if str(row["status"] or "").strip().lower() == "success"
        }
        if not successful_ids:
            return
        for item in record.inspection.videos:
            if item.file_id not in successful_ids:
                continue
            parent_path = "/".join(
                value
                for value in (record.inspection.directory_name, item.relative_dir)
                if value
            )
            try:
                confirm(
                    item.name,
                    selected_id,
                    record.match.title,
                    record.match.year,
                    record.match.media_type,
                    parent_path=parent_path,
                )
            except Exception as exc:
                # 学习属于附加收益，绝不能把已经完成的网盘移动回报成失败。
                logger.warning(
                    "人工刮削知识记录失败 file=%s type=%s",
                    item.file_id,
                    type(exc).__name__,
                )

    def _inspect_scope(
        self,
        scope_type: str,
        scope_id: str,
        rules: OrganizeRules,
    ) -> DirectoryInspection:
        inspector = DirectoryMediaInspector(
            client=self.client,
            scraper=self.scraper,
        )
        if scope_type == "file":
            return inspector.inspect_file(scope_id, rules)
        if scope_type == "directory":
            return inspector.inspect(scope_id, rules)
        raise DirectoryScrapeConflictError("刮削作用域无效，请重新检查")

    @staticmethod
    def _apply_pending_stats(stats: dict, inspection: DirectoryInspection) -> None:
        pending = list(inspection.pending_videos)
        stats["pending_confirmation"] = len(pending)
        stats["pending_files"] = [
            {
                "file_id": item.file.file_id,
                "name": item.file.name,
                "relative_dir": item.file.relative_dir,
                "reason": item.reason,
            }
            for item in pending[:10]
        ]

    def _candidate_payload(self, candidate: Candidate, media_type: str) -> dict:
        provider = str(getattr(candidate, "provider", "") or "tmdb").lower()
        if provider == "metatube":
            detail = dict(getattr(candidate, "metadata", {}) or {})
            release_date = str(detail.get("release_date") or candidate.release_date or "")
            return {
                "provider": "metatube",
                "external_id": (candidate.external_id or ""),
                "tmdb_id": "",
                "title": str(candidate.title or detail.get("title") or ""),
                "original_title": str(candidate.original_title or detail.get("title") or ""),
                "year": release_date[:4] or (candidate.year or ""),
                "release_date": release_date,
                "media_type": "movie",
                "score": float(candidate.score or 0),
                "overview": str(detail.get("summary") or candidate.overview or ""),
                "poster_url": str(detail.get("big_cover_url") or detail.get("cover_url") or candidate.poster_path or ""),
                "backdrop_url": str(detail.get("big_thumb_url") or detail.get("thumb_url") or ""),
                "vote_average": detail.get("score"),
                "genres": [str(item) for item in detail.get("genres") or [] if str(item)],
                "director": [str(detail.get("director"))] if detail.get("director") else [],
                "creators": [],
                "cast": [str(item) for item in detail.get("actors") or [] if str(item)][:8],
                "homepage": str(detail.get("homepage") or ""),
                "number": str(detail.get("number") or ""),
            }
        # 搜索列表只使用 TMDB 搜索响应已有字段；完整详情在用户选中候选后
        # 由 preview() 获取，避免 Top 3 候选各自追加 credits 请求。
        release_date = (candidate.release_date or "")
        return {
            "provider": "tmdb",
            "external_id": candidate.tmdb_id,
            "tmdb_id": candidate.tmdb_id,
            "title": (candidate.title or ""),
            "original_title": (candidate.original_title or ""),
            "year": release_date[:4] or (candidate.year or ""),
            "release_date": release_date,
            "media_type": media_type,
            "score": float(candidate.score or 0),
            "overview": (candidate.overview or ""),
            "poster_url": _tmdb_image_url(candidate.poster_path, "w342"),
            "backdrop_url": _tmdb_image_url(candidate.backdrop_path, "w780"),
            "vote_average": None,
            "genres": [],
            "director": [],
            "creators": [],
            "cast": [],
            "homepage": "",
        }

    @classmethod
    def _mapped_position_overrides(
        cls,
        inspection: DirectoryInspection,
        detail: dict,
        numbering_mode: str,
        *,
        season_override: int | None = None,
        episode_override: int | None = None,
        season_detail_loader: Callable[[str, int], dict] | None = None,
    ) -> tuple[
        dict[str | tuple[str, str], tuple[int | None, int | None]],
        dict[str, EpisodeMappingPlan],
    ]:
        counts: dict[str, int] = {}
        for item in inspection.videos:
            counts[item.name] = counts.get(item.name, 0) + 1
        overrides: dict[str | tuple[str, str], tuple[int | None, int | None]] = {}
        mappings: dict[str, EpisodeMappingPlan] = {}
        mode = normalize_numbering_mode(numbering_mode)
        season_detail_cache: dict[tuple[str, int], dict] = {}
        evidence = build_directory_episode_evidence([
            (
                item.parent_id or item.relative_dir or "__root__",
                "/".join(
                    value for value in (inspection.directory_name, item.relative_dir) if value
                ),
                season_override if season_override is not None and item.season != 0 else item.season,
                item.episode,
            )
            for item in inspection.videos
        ])
        sequence_evidence = build_directory_episode_evidence([
            (item.parent_id or item.relative_dir or "__root__", inspection.directory_name, item.season, item.episode)
            for item in inspection.videos
        ], minimum_episodes=1)
        directory_members: dict[str, int] = {}
        for item in inspection.videos:
            key = item.parent_id or item.relative_dir or "__root__"
            directory_members[key] = directory_members.get(key, 0) + 1

        def load_season_detail(tmdb_id: str, season: int) -> dict:
            cache_key = (tmdb_id, season)
            if cache_key not in season_detail_cache:
                try:
                    loaded = season_detail_loader(tmdb_id, season) if season_detail_loader else {}
                except Exception:
                    loaded = {}
                season_detail_cache[cache_key] = dict(loaded) if isinstance(loaded, dict) else {}
            return season_detail_cache[cache_key]

        for item in inspection.videos:
            source_season, source_episode = item.season, item.episode
            special = (
                source_season == 0
                or is_special_media_name(item.name)
                or is_special_path(item.relative_dir)
            )
            # SxxE00、小数集以及 Extras/Specials 目录中的媒体由 Organizer
            # 统一分配 Season 00 槽位。这里若把检查器解析出的 (1, 0)、
            # (1, 7) 再写成固定 position override，会覆盖自动特殊集映射，
            # 导致手动预览与自动整理结果不一致。只有用户明确填写“集”时，
            # 才把它视为人工位置覆盖。
            defer_special_position = special and episode_override is None
            effective_season = (
                season_override
                if season_override is not None and not special
                else source_season
            )
            parent_path = "/".join(
                value for value in (inspection.directory_name, item.relative_dir) if value
            )
            directory_evidence = evidence.get(item.parent_id or item.relative_dir or "__root__")
            mapping = infer_episode_mapping(
                source_season=effective_season,
                source_episode=source_episode,
                parent_path=parent_path,
                detail=detail,
                mode=mode,
                directory_evidence=directory_evidence,
            )
            current_count = season_episode_counts(detail).get(source_season) if source_season is not None else None
            if (
                mode == "auto" and not special and episode_override is None
                and source_season is not None and source_episode is not None
                and season_override in (None, source_season)
                and current_count is not None and source_episode > current_count
                and season_detail_loader is not None
            ):
                tmdb_id = str(detail.get("id") or "").strip()
                overflow_mapping = infer_overflow_tmdb_special_mapping(
                    source_season=source_season, source_episode=source_episode,
                    detail=detail,
                    source_season_detail=load_season_detail(tmdb_id, source_season),
                    special_season_detail=load_season_detail(tmdb_id, 0),
                    directory_evidence=sequence_evidence.get(item.parent_id or item.relative_dir or "__root__"),
                    directory_member_count=directory_members[item.parent_id or item.relative_dir or "__root__"],
                )
                if overflow_mapping is not None:
                    mapping = overflow_mapping
            # 目录手选作品和自动整理共用同一停播分段与历史校验。对编号
            # 重叠的局部包也必须核实，不能仅凭首集大于 24 自动采用绝对编号。
            counts_by_season = season_episode_counts(detail)
            if (
                mode == "auto" and not special and episode_override is None and season_override is None
                and effective_season is not None and effective_season >= 2 and source_episode is not None
                and season_detail_loader is not None
                and len(counts_by_season) == 1 and effective_season not in counts_by_season
            ):
                target_number, count = next(iter(counts_by_season.items()))
                context = extract_recognition_context(item.name, parent_path)
                whole_range = directory_evidence is not None and (
                    directory_evidence.range_start == 1 or directory_evidence.range_end == count
                )
                if whole_range or mapping.changed or context.filename_year:
                    tmdb_id = str(detail.get("id") or "").strip()
                    merged_mapping = infer_merged_season_cour_mapping(
                        source_season=effective_season,
                        source_episode=source_episode,
                        detail=detail,
                        season_detail=load_season_detail(tmdb_id, target_number),
                        directory_evidence=directory_evidence,
                        source_year=context.filename_year,
                        prior_positions=archived_release_positions(context, detail),
                    )
                    if merged_mapping.reason in {"ambiguous_merged_numbering", "publisher_reset_verified_by_archive"} or (
                        whole_range and merged_mapping.confidence >= 1.0
                    ):
                        mapping = merged_mapping
            target_season = mapping.target_season
            target_episode = mapping.target_episode
            if season_override is not None and not special and mapping.mode != "tmdb_special":
                target_season = season_override
                if mapping.target_season != target_season:
                    mapping = dataclasses.replace(
                        mapping,
                        target_season=target_season,
                        reason="manual_season_override",
                        confidence=1.0,
                    )
            if episode_override is not None:
                target_episode = episode_override
                mapping = dataclasses.replace(
                    mapping,
                    target_episode=target_episode,
                    reason="manual_episode_override",
                    confidence=1.0,
                )
            if source_season is None and source_episode is None:
                continue
            if defer_special_position:
                continue
            position = (target_season, target_episode)
            relative_parent = (item.relative_dir or "").replace("\\", "/").strip("/")
            full_parent = "/".join(
                value for value in (inspection.directory_name, relative_parent) if value
            )
            overrides[(relative_parent, item.name)] = position
            overrides[(full_parent, item.name)] = position
            if counts.get(item.name) == 1:
                overrides[item.name] = position
            mappings[item.file_id] = dataclasses.replace(
                mapping,
                source_season=source_season,
                source_episode=source_episode,
            )
        return overrides, mappings

    @staticmethod
    def _match_payload(match: MatchResult, detail: dict) -> dict:
        release_date = str(
            detail.get("first_air_date") or detail.get("release_date") or ""
        )
        return {
            "provider": match.provider or "tmdb",
            "external_id": match.external_id or match.tmdb_id,
            "tmdb_id": match.tmdb_id,
            "title": str(detail.get("name") or detail.get("title") or match.title or ""),
            "original_title": str(
                detail.get("original_name") or detail.get("original_title") or ""
            ),
            "year": release_date[:4] or (match.year or ""),
            "release_date": release_date,
            "media_type": "tv" if match.media_type == "tv" else "movie",
            "overview": str(detail.get("overview") or ""),
            "vote_average": detail.get("vote_average"),
            "genres": _unique_names(detail.get("genres")),
            "poster_url": _tmdb_image_url(detail.get("poster_path"), "w342"),
            "backdrop_url": _tmdb_image_url(detail.get("backdrop_path"), "w780"),
        }

    @staticmethod
    def _plan_payload(plan: OrganizePlan) -> dict:
        return {
            "file_id": plan.file_id,
            "action": plan.action,
            "original_name": plan.original_name,
            "original_path": plan.original_path,
            "new_name": plan.new_name,
            "target_path": plan.target_path,
            "variant_label": plan.variant_label,
            "conflict_decision": plan.conflict_decision,
            "conflict_note": plan.conflict_note,
            "note": plan.note,
            "source_season": plan.source_season,
            "source_episode": plan.source_episode,
            "season": plan.season,
            "episode": plan.episode,
            "episode_mapping": (
                plan.episode_mapping.to_dict() if plan.episode_mapping is not None else None
            ),
        }

    @staticmethod
    def _as_cloud_file(item) -> GuangYaFile:
        return GuangYaFile(
            item.file_id, item.name, False, item.size, item.etag, item.parent_id
        )

    def _companion_plans(
        self,
        inspection: DirectoryInspection,
        plans: list[OrganizePlan],
        organizer: Organizer,
    ) -> list[dict]:
        videos_by_dir: dict[str, list[GuangYaFile]] = {}
        companions_by_dir: dict[str, list[GuangYaFile]] = {}
        snapshot_by_id = {}
        for item in inspection.videos:
            cloud = self._as_cloud_file(item)
            videos_by_dir.setdefault(item.parent_id, []).append(cloud)
            snapshot_by_id[item.file_id] = item
        for item in inspection.companions:
            cloud = self._as_cloud_file(item)
            companions_by_dir.setdefault(item.parent_id, []).append(cloud)
            snapshot_by_id[item.file_id] = item
        plan_by_id = {plan.file_id: plan for plan in plans}
        result: list[dict] = []
        assigned: set[str] = set()
        for parent_id, companions in companions_by_dir.items():
            subtitles = [
                item for item in companions
                if media_role(item.name) == "subtitle"
            ]
            subtitle_result = plan_subtitle_companions(
                videos_by_dir.get(parent_id, []), subtitles
            )
            for subtitle_plan in subtitle_result.plans:
                plan = plan_by_id.get(subtitle_plan.video_file_id)
                if not plan:
                    continue
                assigned.add(subtitle_plan.file.file_id)
                target_name = subtitle_plan.target_name(plan.new_name or plan.original_name)
                snap = snapshot_by_id[subtitle_plan.file.file_id]
                result.append({
                    "file_id": snap.file_id, "role": "subtitle",
                    "original_name": snap.name, "relative_dir": snap.relative_dir,
                    "video_file_id": plan.file_id, "action": plan.action,
                    "target_name": target_name, "note": plan.note,
                })
            for skipped in subtitle_result.skipped:
                assigned.add(skipped.file.file_id)
                snap = snapshot_by_id[skipped.file.file_id]
                result.append({
                    "file_id": snap.file_id, "role": "subtitle",
                    "original_name": snap.name, "relative_dir": snap.relative_dir,
                    "video_file_id": "", "action": "skip",
                    "target_name": "", "note": skipped.reason,
                })
            non_subtitles = [
                item for item in companions
                if media_role(item.name) != "subtitle"
            ]
            for plan in plans:
                if plan.original_parent_id != parent_id:
                    continue
                for companion in organizer._companions_for_plan(plan, non_subtitles):
                    if companion.file_id in assigned:
                        continue
                    assigned.add(companion.file_id)
                    snap = snapshot_by_id[companion.file_id]
                    result.append({
                        "file_id": snap.file_id,
                        "role": media_role(snap.name),
                        "original_name": snap.name,
                        "relative_dir": snap.relative_dir,
                        "video_file_id": plan.file_id,
                        "action": plan.action,
                        "target_name": companion_target_name(
                            plan.original_name, plan.new_name or plan.original_name, snap.name
                        ),
                        "note": plan.note,
                    })
        return sorted(result, key=lambda item: item["file_id"])

    def _plan_signature(
        self, plans: list[OrganizePlan], companion_plans: list[dict]
    ) -> tuple:
        video = tuple(sorted(
            (
                plan.file_id, plan.original_parent_id, plan.original_name,
                plan.action, plan.target_path, plan.new_name,
                plan.conflict_decision, plan.conflict_note,
            )
            for plan in plans
        ))
        companions = tuple(sorted(
            (
                item["file_id"], item["video_file_id"], item["action"],
                item["target_name"], item["note"],
            )
            for item in companion_plans
        ))
        return video, companions

    def _target_snapshot(
        self,
        plans: list[OrganizePlan],
        rules: OrganizeRules,
        organizer: Organizer,
    ) -> tuple:
        snapshot: list[tuple[str, str, tuple[tuple[str, str, str, bool, int, str], ...]]] = []
        for path in sorted({plan.target_path for plan in plans if plan.target_path}):
            target_id = organizer._find_existing_dir_chain(rules.target_dir_id, path)
            if not target_id:
                snapshot.append((path, "", ()))
                continue
            files = tuple(sorted(
                (
                    item.file_id, (item.parent_id or target_id), item.name,
                    item.is_dir, (item.size or 0), (item.etag or ""),
                )
                for item in self.client.list_dir(target_id)
            ))
            snapshot.append((path, target_id, files))
        return tuple(snapshot)


_store = DirectoryScrapeStore()


def get_directory_scrape_store() -> DirectoryScrapeStore:
    return _store


_service: DirectoryScrapeService | None = None
_service_lock = threading.Lock()


def get_directory_scrape_service() -> DirectoryScrapeService:
    """返回可用实例，并在必要时完成旧实例的延迟关闭。"""
    global _service
    while True:
        with _service_lock:
            service = _service
            if service is None:
                service = _service = DirectoryScrapeService(store=_store)
                return service

        closed, closing, active = service._lifecycle_state()
        if not closed and not closing:
            credentials_current = getattr(
                service, "_runtime_credentials_current", None
            )
            if not callable(credentials_current) or credentials_current():
                return service
        if closing and active:
            raise DirectoryScrapeRequestError("目录刮削运行时正在切换，请稍后重试")

        # 多个请求可能同时发现凭据已变化。切换必须在全局槽锁内复核并完成，
        # 否则同一旧实例会被重复 close，并产生重复重建日志。
        with _service_lock:
            if _service is not service:
                continue
            closed, closing, active = service._lifecycle_state()
            if not closed and not closing:
                credentials_current = getattr(
                    service, "_runtime_credentials_current", None
                )
                if not callable(credentials_current) or credentials_current():
                    return service
                logger.info("光鸭凭据已变化，重建目录刮削运行时")
            if closing and active:
                raise DirectoryScrapeRequestError(
                    "目录刮削运行时正在切换，请稍后重试"
                )
            if not closed and not service.close():
                raise DirectoryScrapeRequestError(
                    "目录刮削运行时尚未完成关闭，请稍后重试"
                )
            if _service is service:
                _service = None


def close_directory_scrape_service() -> bool:
    """关闭并释放全局目录刮削服务；下次访问会按最新配置重建。"""
    global _service
    with _service_lock:
        service = _service
    if service is None:
        return True
    closed = service.close()
    if closed:
        with _service_lock:
            if _service is service:
                _service = None
    return closed
