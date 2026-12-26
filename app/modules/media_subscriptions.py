"""媒体订阅巡检、候选资源和安全下载准入。

订阅中心只在确认的 TMDB 身份上工作。媒体服务器审计不完整时仅展示状态，
不会搜索或自动提交；自动模式还要求明确季集匹配与原子下载准入。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Collection, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from time import monotonic
from typing import Any

from app import config
from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.repositories import discovery as discovery_repo
from app.clients.http import HttpError
from app.clients.tmdb import TMDBClient, close_tmdb_client
from app.discovery.models import MediaCard, ProviderError, ProviderInvalidResponse, ProviderNotConfigured
from app.discovery.service import get_discovery_service
from app.indexers.config import normalize_indexer_site_ids, tmdb_detail_is_animation
from app.indexers.downloads import DownloadRoute, capture_download_route, download_indexer_result_public, download_target_revision
from app.indexers.models import MAX_SEARCH_TEXT_LENGTH, AggregatedIndexerResult, IndexerMediaSearchRequest
from app.indexers.ranking import rank_subscription_item, release_title_matches_media, subscription_auto_match
from app.indexers.runtime import get_indexer_service, run_indexer_awaitable, run_indexer_awaitable_sync
from app.indexers.service import IndexerService
from app.logger import get_logger
from app.modules.episode_audit import parse_air_date, tmdb_latest_aired, tmdb_season_episodes, tmdb_season_manifest
from app.modules.episode_resource_ranking import rank_episode_search
from app.modules.media_identity import build_media_key, tmdb_alias_values
from app.modules.media_server_profiles import list_configured_profiles
from app.repositories.media_subscriptions import (
    MEDIA_SUBSCRIPTION_DEFAULTS,
    MediaSubscriptionError,
    media_subscription_config_snapshot,
    list_media_subscriptions_by_identity,
    normalize_subscription_interval,
    normalize_subscription_seasons,
    validate_subscription_scope,
)
from app.sensitive_data import redact_sensitive_text
from app.services import MediaIdentityBatch, inspect_media_identity_sources, inspect_series_episode_sources
from app.repositories.download_requests import DOWNLOAD_TARGETS, download_organize_was_skipped, download_target_backends
from app.discovery.models import DISCOVERY_PROVIDERS

logger = get_logger(__name__)

_MAX_TV_SEASONS = 100
_TV_SEASON_BUDGET_SECONDS = 60
_MAX_SEARCH_EPISODES = 12
_MAX_CANDIDATES_PER_MEDIA = 8
_EXPIRED_RESULT_MESSAGE = "候选资源已失效，请重新巡检获取有效候选"
_PREVIEW_MAX_SEARCH_EPISODES = 3
_PREVIEW_MAX_CANDIDATES_PER_MEDIA = 3
_ALLOWED_MEDIA_TYPES = frozenset({"movie", "tv"})
_ALLOWED_MONITOR_MODES = frozenset({"missing", "future", "selected"})
_ALLOWED_ACTIONS = frozenset({"notify", "confirm", "auto"})


def _tmdb_detail(tmdb_id: str, media_type: str, *, with_titles: bool = False) -> dict[str, Any]:
    """在线程内完整持有并释放一次性 TMDB Client。"""
    client = TMDBClient()
    try:
        if with_titles:
            return client.detail_with_alternative_titles(tmdb_id, media_type)
        return client.detail(tmdb_id, media_type)
    finally:
        close_tmdb_client(client)


async def _await_sync_request(call, /, *args):
    """等待不可取消的同步请求收尾，避免取消时并发关闭其连接池。"""
    task = asyncio.create_task(asyncio.to_thread(call, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            # 外层取消是主结果；同步请求的尾部异常不得替换取消语义。
            pass
        raise


@dataclass(frozen=True)
class _ExpectedMedia:
    media_key: str
    season: int | None = None
    episode: int | None = None
    air_date: str = ""

    def public_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"media_key": self.media_key}
        if self.season is not None:
            payload["season"] = self.season
        if self.episode is not None:
            payload["episode"] = self.episode
            payload["label"] = f"S{self.season:02d}E{self.episode:02d}"
        if self.air_date:
            payload["air_date"] = self.air_date
        return payload


def _inventory_profile_revisions() -> tuple[str, ...]:
    return tuple(profile.fingerprint() for profile in list_configured_profiles()
                 if profile.enabled and profile.configured)


@dataclass
class _AutomaticDownloadCheck:
    target: str
    route: DownloadRoute
    inventory_profiles: tuple[str, ...]
    local_keys: set[str] | None = None
    sources: list[dict[str, Any]] | None = None
    summarize: Callable[[list[dict[str, Any]], set[str]], dict[str, Any]] | None = None

    def require_current_profiles(self) -> None:
        if _inventory_profile_revisions() != self.inventory_profiles:
            raise MediaSubscriptionError(
                "媒体库来源在检查期间发生变化，已停止自动提交",
                status_code=503, code="inventory_unavailable",
            )

    def require_current_target(self) -> None:
        if download_target_revision(self.target) != self.route.revision(self.target):
            raise MediaSubscriptionError(
                "下载目标在检查期间发生变化，已停止自动提交",
                status_code=409, code="download_target_changed",
            )


@dataclass
class _ActiveCheck:
    run_id: int
    automatic: _AutomaticDownloadCheck | None = None


_ACTIVE_CHECK: ContextVar[_ActiveCheck | None] = ContextVar("media_subscription_active_check", default=None)


def _loads(value: Any, fallback: Any) -> Any:
    try:
        parsed = json.loads(str(value or ""))
    except (TypeError, ValueError):
        return fallback
    return parsed if isinstance(parsed, type(fallback)) else fallback


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _row_dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}


def _numeric_tmdb_id(value: Any) -> str:
    normalized = str(value or "").strip()
    if not normalized.isascii() or not normalized.isdigit() or not 1 <= len(normalized) <= 10:
        raise MediaSubscriptionError("TMDB ID 必须是 1 到 10 位数字")
    normalized = str(int(normalized))
    if normalized == "0":
        raise MediaSubscriptionError("TMDB ID 无效")
    return normalized


def _choice(value: Any, allowed: Collection[str], default: str) -> str:
    normalized = str(value or default).strip().lower()
    if normalized not in allowed:
        raise MediaSubscriptionError(f"不支持的选项：{normalized}")
    return normalized


def _strict_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise MediaSubscriptionError("布尔参数必须为 true 或 false")


def _provider_identity(provider: Any, external_id: Any, tmdb_id: str) -> tuple[str, str]:
    normalized_provider = _choice(provider, DISCOVERY_PROVIDERS, MEDIA_SUBSCRIPTION_DEFAULTS["provider"])
    normalized_external = str(external_id or tmdb_id).strip()
    if not normalized_external or len(normalized_external) > 128:
        raise MediaSubscriptionError("外部媒体 ID 无效")
    if any(char.isspace() for char in normalized_external):
        raise MediaSubscriptionError("外部媒体 ID 不得包含空白字符")
    if normalized_provider == "tmdb":
        normalized_external = _numeric_tmdb_id(normalized_external)
        if normalized_external != tmdb_id:
            raise MediaSubscriptionError("TMDB 外部 ID 与订阅 TMDB ID 不一致")
    return normalized_provider, normalized_external


def _normalize_sites(values: Any) -> list[str]:
    if values in (None, ""):
        return []
    if not isinstance(values, (list, tuple, set)):
        raise MediaSubscriptionError("资源站必须是数组")
    sites: list[str] = []
    for value in values:
        site = str(value or "").strip().lower()
        if not site or len(site) > 32 or not site.replace("-", "").replace("_", "").isalnum():
            raise MediaSubscriptionError("资源站包含无效值")
        if site not in sites:
            sites.append(site)
    return sites[:16]


def _search_rotation_from_row(row: Any, revision: int) -> dict[str, int] | None:
    """读取当前订阅版本的内部搜索游标。"""
    stored = _loads(row["result_json"], {})
    raw = stored.get("_search_rotation") if isinstance(stored, dict) else None
    if not isinstance(raw, dict):
        return None
    try:
        cursor_revision = int(raw.get("revision", ""))
        season = int(raw.get("season", ""))
        episode = int(raw.get("episode", ""))
    except (TypeError, ValueError, OverflowError):
        return None
    if cursor_revision != revision or season < 0 or episode <= 0:
        return None
    return {"revision": cursor_revision, "season": season, "episode": episode}


def _rotated_missing_targets(
    missing: Iterable[_ExpectedMedia],
    cursor: dict[str, int] | None,
    *,
    revision: int,
    limit: int = _MAX_SEARCH_EPISODES,
) -> list[_ExpectedMedia]:
    """公平选择本轮缺集，避免长季永久只搜索最前面的固定批次。"""
    ordered = sorted(
        (
            item for item in missing
            if item.season is not None and item.episode is not None
        ),
        key=lambda item: ((item.season or 0), int(item.episode or 0), item.media_key),
    )
    if not ordered or limit <= 0:
        return []

    start = 0
    if cursor and cursor.get("revision", 0) == revision:
        position = (cursor.get("season", 0), cursor.get("episode", 0))
        start = next(
            (
                index for index, item in enumerate(ordered)
                if ((item.season or 0), (item.episode or 0)) > position
            ),
            0,
        )

    count = min(len(ordered), max(0, limit))
    return [ordered[(start + offset) % len(ordered)] for offset in range(count)]


def _tv_check_outcome(
    missing_count: int, *, inventory_complete: bool, inventory_reason: str,
    review_summary: str, unverified_seasons: list[int], unresolved_dates: int,
) -> tuple[str, str]:
    if not inventory_complete:
        status, summary = "inconclusive", inventory_reason
    elif missing_count:
        status, summary = "missing", f"发现 {missing_count} 集已播但尚未收录"
    elif review_summary or unverified_seasons or unresolved_dates:
        status, summary = "inconclusive", review_summary or "已核验范围暂无已播缺集"
    else:
        return "satisfied", "已播剧集均已收录或正在下载"
    if unresolved_dates:
        summary += f"。{unresolved_dates} 集播出日期未知，尚待核验"
    if unverified_seasons:
        seasons = "、".join(f"S{season:02d}" for season in unverified_seasons)
        summary += f"。所选季度 {seasons} 尚待核验"
    return status, summary


def _movie_facts(
    release_date: Any, *, present: bool, covered: bool, inflight: bool, inventory_complete: bool,
    inventory_reason: str, unknown_summary: str,
) -> dict[str, Any]:
    """预览和巡检使用同一组观察事实；日期未知不是未来，库存不全不推断缺失。"""
    release = parse_air_date(release_date)
    released = release is not None and release <= date.today()
    missing = inventory_complete and released and not present and not covered
    if not inventory_complete:
        status, summary = "inconclusive", inventory_reason
    elif release is None and not present and not covered:
        status, summary = "inconclusive", unknown_summary
    elif missing:
        status, summary = "missing", "电影已上映但媒体库尚未收录"
    else:
        status, summary = "satisfied", "电影尚未上映" if not released else "媒体已收录或正在下载"
    return {
        "status": status, "summary": summary,
        "expected_count": int(released), "local_count": int(present),
        "missing_count": int(missing),
        "inflight_count": int(inflight and not present),
        "future_count": int(release is not None and not released),
        "unknown_air_date_count": int(release is None),
    }


def _metadata_from_detail(detail: dict[str, Any], media_type: str) -> dict[str, str]:
    title = str(detail.get("name" if media_type == "tv" else "title") or "").strip()
    original = str(detail.get("original_name" if media_type == "tv" else "original_title") or "").strip()
    release = str(detail.get("first_air_date" if media_type == "tv" else "release_date") or "").strip()
    year = release[:4] if len(release) >= 4 and release[:4].isdigit() else ""
    poster = str(detail.get("poster_path") or "").strip()
    if not title:
        raise MediaSubscriptionError("TMDB 详情缺少标题", status_code=502, code="invalid_response")
    return {"title": title, "original_title": original, "year": year, "poster_key": poster}


def _subscription_workflow(row: Any, aggregate: Mapping[str, Any] | None = None) -> dict[str, Any]:
    values = aggregate or {}
    workflow = {
        "available_candidate_count": int(values.get("available_candidate_count") or 0),
        "submitted_candidate_count": int(values.get("submitted_candidate_count") or 0),
        "max_relevance_score": values.get("max_relevance_score"),
        "submitted_count": int(values.get("submitted_count") or 0),
        "downloading_count": int(values.get("downloading_count") or 0),
        "processing_count": int(values.get("processing_count") or 0),
        "organize_skipped_count": int(values.get("organize_skipped_count") or 0),
        "manual_review_count": int(values.get("manual_review_count") or 0),
        "failed_count": int(values.get("failed_count") or 0),
        "attention_reasons": list(values.get("attention_reasons") or []),
        "review_request_ids": list(values.get("review_request_ids") or []),
    }
    active_count = sum(
        workflow[key]
        for key in (
            "submitted_count", "downloading_count", "processing_count", "manual_review_count"
        )
    )
    missing_count = int(row["missing_count"] or 0)
    status = str(row["status"] or "new")
    action = str(row["action"] or MEDIA_SUBSCRIPTION_DEFAULTS["action"])
    if workflow["manual_review_count"]:
        primary = "manual_review"
    elif workflow["processing_count"]:
        primary = "processing"
    elif workflow["downloading_count"]:
        primary = "downloading"
    elif workflow["submitted_count"]:
        primary = "submitted"
    elif missing_count and workflow["failed_count"]:
        primary = "delivery_failed"
    elif not bool(row["enabled"]):
        primary = "paused"
    elif status in {"new", "checking", "error", "inconclusive"}:
        primary = status
    elif missing_count and workflow["available_candidate_count"]:
        primary = {
            "auto": "candidate_waiting_auto",
            "confirm": "candidate_waiting_confirm",
        }.get(action, "candidate_available")
    elif missing_count:
        primary = "missing_no_candidate"
    elif workflow["organize_skipped_count"]:
        primary = "organize_skipped"
    else:
        primary = status or "satisfied"
    workflow["primary"] = primary
    workflow["active_count"] = active_count
    workflow["candidate_count"] = (
        workflow["available_candidate_count"] + workflow["submitted_candidate_count"]
    )
    return workflow


def _public_subscription(
    row: Any, *, workflow: Mapping[str, Any] | None = None, candidates: int | None = None
) -> dict[str, Any]:
    payload = _row_dict(row)
    if not payload:
        return {}
    payload["enabled"] = bool(payload.get("enabled"))
    payload["include_specials"] = bool(payload.get("include_specials"))
    payload["seasons"] = _loads(payload.pop("seasons_json", "[]"), [])
    payload["sites"] = _loads(payload.pop("sites_json", "[]"), [])
    payload["missing"] = _loads(payload.pop("missing_json", "[]"), [])
    payload["result"] = _loads(payload.pop("result_json", "{}"), {})
    if isinstance(payload["result"], dict):
        payload["result"].pop("_search_rotation", None)
    payload["workflow"] = _subscription_workflow(row, workflow)
    payload["candidate_count"] = int(payload["workflow"]["candidate_count"] or 0)
    if candidates is not None:
        payload["candidate_count"] = max(payload["candidate_count"], candidates)
    return payload


def _public_candidate(row: Any) -> dict[str, Any]:
    payload = _row_dict(row)
    payload["match_reasons"] = _loads(payload.pop("match_reasons_json", "[]"), [])
    return payload


def _submitted_candidate_duplicate(candidate: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "ok": False, "status": "duplicate", "duplicate": True,
        "request_id": candidate["request_id"],
        "error": "该候选已提交，请核对原下载记录",
    }


def _public_run(row: Any) -> dict[str, Any]:
    payload = _row_dict(row)
    payload["payload"] = _loads(payload.pop("payload_json", "{}"), {})
    return payload


_INCOMPLETE_SEARCH = {"unavailable", "partial"}


def _search_scope(result: AggregatedIndexerResult | None) -> str:
    if result is None or (not result.sites_succeeded and not result.items):
        return "unavailable"
    if result.partial or result.errors or not result.complete or result.has_more:
        return "partial"
    return "complete"


def _resolve_search_sites(
    configured: list | None, detail: dict[str, Any], service: Any,
) -> list | None:
    """显式选择只搜索仍启用的站点；空结果保留原选择的边界。"""
    if configured:
        allowed = set(service.site_ids_for_scope("manual"))
        saved = [str(site).strip().lower() for site in configured]
        return [site for site in saved if site in allowed]
    try:
        routed = service.media_site_route(
            is_animation=tmdb_detail_is_animation(detail),
            original_language=str(detail.get("original_language") or ""),
        )
    except Exception:
        logger.debug("站点自动路由失败，回退全部启用站点", exc_info=True)
        return None
    return list(routed) or None


def _subscription_search_request(
    row: Any, detail: dict[str, Any], *, season: int | None = None, episode: int | None = None,
) -> IndexerMediaSearchRequest:
    media_type = str(row["media_type"])
    primary_key, original_key, sort_mode = (
        ("name", "original_name", "published_desc") if media_type == "tv"
        else ("title", "original_title", "relevance_desc")
    )
    title = str(row["title"])
    original = str(detail.get(original_key) or row["original_title"] or "")
    aliases: dict[str, str] = {}
    for value in (detail.get(primary_key), row["original_title"], *tmdb_alias_values(detail)):
        if isinstance(value, str) and 0 < len(value.strip()) <= MAX_SEARCH_TEXT_LENGTH:
            aliases.setdefault(value.strip().casefold(), value.strip())
    aliases.pop(title.casefold(), None)
    aliases.pop(original.casefold(), None)
    request = IndexerMediaSearchRequest.create(
        title=title, original_title=original, aliases=list(aliases.values())[:8],
        year=row["year"], media_type=media_type, sort_mode=sort_mode, season=season, episode=episode,
    )
    season_date = next((
        parse_air_date(value.get("air_date")) for value in (detail.get("seasons") or ())
        if isinstance(value, dict) and value.get("season_number") == season
    ), None) if season is not None else None
    absolute_episode_offset = None
    if season is not None and season > 1 and episode is not None:
        manifest = tmdb_season_manifest(detail, str(row["tmdb_id"]))
        preceding = [manifest.get(number) or 0 for number in range(1, season)]
        if (manifest.get(season) or 0) >= episode and all(count > 0 for count in preceding):
            absolute_episode_offset = sum(preceding)
    return replace(request, auto_download=row["action"] == "auto", season_year=season_date.year if season_date else None,
                   absolute_episode_offset=absolute_episode_offset)


@dataclass(frozen=True)
class _SubscriptionDownloadCoverage:
    covered_keys: set[str]
    inflight_keys: set[str]
    review_request_ids: list[int]
    review_reasons: set[str]

    def review_summary(self) -> str:
        if self.review_reasons:
            reference = (f"下载请求 #{self.review_request_ids[0]}"
                         if len(self.review_request_ids) == 1 else "有下载请求需要处理")
            return f"{reference}，{'、'.join(sorted(self.review_reasons))}，请核对原下载单"
        if len(self.review_request_ids) == 1:
            return f"下载请求 #{self.review_request_ids[0]} 的提交结果待核验"
        return f"有 {len(self.review_request_ids)} 项下载提交结果待核验，请查看原下载单"


def _subscription_download_coverage(
    row: Any, scope_keys: set[str], local_keys: set[str],
) -> _SubscriptionDownloadCoverage:
    """分开记录可阻止重复提交的目标覆盖、在途交付和终态待处理。"""
    desired = set(download_target_backends(str(row["download_target"])))
    covered: dict[str, set[str]] = {}
    inflight: set[str] = set()
    review_ids: set[int] = set()
    review_reasons: set[str] = set()
    for admission in media_subscriptions_repo.list_active_media_download_admissions(int(row["id"])):
        admission = dict(admission)
        media_key = str(admission["media_key"])
        if media_key not in scope_keys:
            continue
        # 终态部分失败仍保留已选择目标的归属，失败端可通过原单单独重试。
        targets = desired.intersection(
            download_target_backends(str(admission.get("target_scope") or admission.get("targets") or "both")),
        )
        if not targets:
            continue
        target = "both" if len(targets) == 2 else next(iter(targets))
        owner = media_subscriptions_repo.media_admission_receipt(admission, target=target)
        covered.setdefault(media_key, set()).update(targets)
        if media_subscriptions_repo.completed_request_target_error(owner):
            review_reasons.add("部分下载目标失败")
        elif owner["status"] == "completed" and download_requests_repo.download_postprocess_issues(owner):
            review_reasons.add("下载后处理需要核对")
        elif owner["status"] == "completed" and download_organize_was_skipped(owner):
            if media_key in local_keys:
                continue
            review_reasons.add("整理已跳过，等待媒体库核对")
        else:
            inflight.add(media_key)
            if not download_requests_repo.download_request_review_stages(owner, target=target):
                continue
        if owner.get("request_id"):
            review_ids.add(int(owner["request_id"]))
    if row["action"] == "auto":
        for owner in download_requests_repo.list_media_download_owners(
            scope_keys - local_keys, str(row["download_target"]), source="rss",
        ):
            media_key = str(owner["media_key"])
            covered.setdefault(media_key, set()).add(str(owner["target"]))
            inflight.add(media_key)
            if owner["request_id"] and download_requests_repo.download_request_review_stages(
                owner, target=str(owner["target"]),
            ):
                review_ids.add(int(owner["request_id"]))
    return _SubscriptionDownloadCoverage(
        {key for key, targets in covered.items() if desired <= targets},
        inflight, sorted(review_ids), review_reasons,
    )


def _candidate_replacements(
    service: IndexerService, subscription_id: int, media_key: str,
    search: AggregatedIndexerResult, candidates: list[dict[str, Any]],
) -> tuple[set[str], list[str]]:
    attempted = set(search.sites_attempted)
    incomplete = attempted.difference(search.sites_succeeded)
    incomplete.update(error.site_id for error in search.errors)
    incomplete.update(site for site, count in search.site_truncated_counts.items() if count)
    incomplete.update(site for site, sources in search.source_statuses.items()
                      if any(row.status not in {"success", "empty"} for row in sources))
    incomplete.update(site for site, state in search.site_page_states.items() if state.coverage_complete is False)
    replace_sites = attempted - incomplete
    if incomplete - attempted or ((search.partial or not search.complete) and not incomplete):
        replace_sites.clear()
    elif not search.complete:
        # 整轮未完成时，仅接受已有独立完成证据的站点。
        replace_sites.intersection_update(site for site, state in search.site_page_states.items() if state.coverage_complete)
    current_ids = {item["result_id"] for item in candidates if item["site_id"] not in replace_sites}
    if not current_ids:
        return replace_sites, []

    # 部分结果只替换能用原索引引用核实为同一资源的旧条目。
    identities = {(item.site_id, service.result_identity(item)) for item in search.items if item.result_id in current_ids}
    superseded = []
    for row in media_subscriptions_repo.list_media_subscription_candidates(
        subscription_id, media_key=media_key, refresh_expiry=False,
    ):
        result_id = row["result_id"]
        if result_id in current_ids or row["site_id"] in replace_sites:
            continue
        try:
            prior = service.get_result(result_id)
        except HttpError:
            continue
        if (prior.site_id, service.result_identity(prior)) in identities:
            superseded.append(result_id)
    return replace_sites, superseded


def strict_subscription_id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 2_147_483_647:
        raise MediaSubscriptionError("subscription_id 必须是正整数")
    return value


def subscription_create_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    allowed = {"provider", "external_id", "media_type", "season", "check_interval_minutes", "action", "download_target", "sites", "enabled"}
    if not isinstance(arguments, dict) or set(arguments) - allowed or not {"provider", "external_id", "media_type"} <= arguments.keys():
        raise MediaSubscriptionError("创建订阅需要精确来源、媒体 ID 和媒体类型")
    values = {
        **{key: MEDIA_SUBSCRIPTION_DEFAULTS[key] for key in (
            "check_interval_minutes", "action", "download_target", "sites", "enabled",
        )},
        "season": None, **arguments,
    }
    for key, choices in (("provider", DISCOVERY_PROVIDERS), ("media_type", _ALLOWED_MEDIA_TYPES)):
        values[key] = _choice(values[key], choices, "")
    identity = values["external_id"]
    if not isinstance(identity, str) or not identity.strip() or len(identity) > 180 or any(c.isspace() for c in identity.strip()):
        raise MediaSubscriptionError("外部媒体 ID 无效")
    values["external_id"] = identity.strip()
    season = values["season"]
    if season is not None and (isinstance(season, bool) or not isinstance(season, int) or not 1 <= season <= 100 or values["media_type"] != "tv"):
        raise MediaSubscriptionError("season 只支持剧集的 1 到 100 整数季度")
    interval = values["check_interval_minutes"]
    if interval is None:
        interval = MEDIA_SUBSCRIPTION_DEFAULTS["check_interval_minutes"]
    if isinstance(interval, bool) or not isinstance(interval, int):
        raise MediaSubscriptionError("check_interval_minutes 必须是整数")
    values["check_interval_minutes"] = normalize_subscription_interval(interval)
    for key, choices in (("action", _ALLOWED_ACTIONS), ("download_target", DOWNLOAD_TARGETS)):
        values[key] = _choice(values[key], choices, "")
    if not isinstance(values["enabled"], bool):
        raise MediaSubscriptionError("enabled 必须是布尔值")
    values["sites"] = list(normalize_indexer_site_ids(values["sites"] if values["sites"] is not None else []))
    return values


def subscription_update_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    allowed = {"subscription_id", "enabled", "monitor_mode", "seasons", "include_specials", "action",
               "download_target", "sites", "check_interval_minutes"}
    if not isinstance(arguments, dict) or set(arguments) - allowed or "subscription_id" not in arguments or len(arguments) < 2:
        raise MediaSubscriptionError("必须指定订阅编号和至少一个修改字段")
    values = {**arguments, "subscription_id": strict_subscription_id(arguments["subscription_id"])}
    for key in ("enabled", "include_specials"):
        if key in values and not isinstance(values[key], bool):
            raise MediaSubscriptionError(f"{key} 必须是布尔值")
    for key, choices in (("monitor_mode", _ALLOWED_MONITOR_MODES), ("action", _ALLOWED_ACTIONS), ("download_target", DOWNLOAD_TARGETS)):
        if key in values:
            values[key] = _choice(values[key], choices, "")
    if "seasons" in values:
        seasons = values["seasons"]
        if not isinstance(seasons, list) or len(seasons) > 20 or any(isinstance(s, bool) or not isinstance(s, int) or not 1 <= s <= 100 for s in seasons):
            raise MediaSubscriptionError("seasons 必须是最多 20 项的 1 到 100 整数季度数组")
        values["seasons"] = normalize_subscription_seasons(seasons)
    if "sites" in values:
        values["sites"] = _normalize_sites(values["sites"])
    if "check_interval_minutes" in values:
        interval = values["check_interval_minutes"]
        if isinstance(interval, bool) or not isinstance(interval, int):
            raise MediaSubscriptionError("check_interval_minutes 必须是整数")
        values["check_interval_minutes"] = normalize_subscription_interval(interval)
    return values


def _resolved_subscription_identity(provider: str, external_id: str, media_type: str) -> str:
    if provider == "tmdb":
        return _numeric_tmdb_id(external_id)
    mapping = discovery_repo.get_media_external_id(provider, external_id, media_type)
    if mapping is None or not bool(mapping["confirmed"]):
        raise MediaSubscriptionError("该来源尚未确认 TMDB 映射，请先确认媒体身份", code="precondition_failed")
    return _numeric_tmdb_id(mapping["tmdb_id"])




def _reload_subscription_scheduler() -> bool:
    try:
        from app.modules.media_subscription_scheduler import get_media_subscription_scheduler
        get_media_subscription_scheduler().reload()
        return True
    except Exception as exc:  # noqa: BLE001 -- 配置已持久化，唤醒失败不能抹掉真实结果。
        logger.warning("媒体订阅配置已保存但调度刷新失败 type=%s", type(exc).__name__)
        return False


class MediaSubscriptionService:
    """按 TMDB 身份巡检媒体库，并在安全边界内生成/提交候选资源。"""

    def prepare_change(self, operation: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if operation == "download_candidate":
            return self.prepare_candidate_download(arguments)
        if operation == "create":
            args = subscription_create_arguments(arguments)
            identity = (args["provider"], args["external_id"], args["media_type"])
            tmdb_id = _resolved_subscription_identity(*identity)
            with db.get_conn() as conn:
                state = media_subscriptions_repo.media_subscription_identity_snapshot(conn, tmdb_id, args["media_type"])
            if state.get("exists") and not state.get("deleted_at"):
                raise MediaSubscriptionError("该媒体已经在追更订阅中", code="precondition_failed")
            try:
                card = get_discovery_service().get_detail(args["provider"], args["media_type"], args["external_id"])
            except ProviderError as exc:
                raise MediaSubscriptionError(exc.safe_message or "暂时无法核对该影视条目", code="precondition_failed") from exc
            except Exception as exc:  # noqa: BLE001 -- 数据源故障不作为参数错误或暴露内部详情。
                logger.warning("媒体订阅创建预检失败 type=%s", type(exc).__name__)
                raise MediaSubscriptionError("暂时无法核对该影视条目", code="confirmation_unavailable") from exc
            if not isinstance(card, MediaCard) or (card.provider, card.external_id, card.media_type) != identity:
                raise MediaSubscriptionError("影视数据源返回的条目标识不一致", code="precondition_failed")
            snapshot = {"operation": operation, "arguments": args, "tmdb_id": tmdb_id, "identity": state}
            data = {**args, "title": card.title, "year": card.year, "affected": 1,
                    "effects": ["创建或恢复本地追更订阅，不会立即搜索或下载。",
                        "自动模式会持续自动提交符合既有严格匹配规则的资源，后续每次下载不再弹 Agent 确认。" if args["action"] == "auto" else "候选按提醒或人工确认策略处理。",
                        "整理、STRM和媒体库刷新只沿用已有联动配置；不支持固定星期或独立4K/字幕硬过滤。"]}
            summary = f"确认后为《{card.title}》创建媒体追更订阅"
        else:
            args = subscription_update_arguments(arguments) if operation == "update" else {"subscription_id": strict_subscription_id(arguments["subscription_id"])}
            if operation not in {"update", "delete"} or (operation == "delete" and set(arguments) != {"subscription_id"}):
                raise MediaSubscriptionError("订阅操作或参数无效")
            with db.get_conn() as conn:
                conn.execute("BEGIN")
                state = media_subscription_config_snapshot(conn, args["subscription_id"])
            current = state["configuration"]
            changes = {key: value for key, value in args.items() if key != "subscription_id"}
            effective = {
                **{key: current[key] for key in ("monitor_mode", "include_specials", "action",
                                                 "download_target", "check_interval_minutes")},
                "enabled": state["work"]["enabled"],
                "seasons": _loads(current["seasons_json"], []),
                "sites": _loads(current["sites_json"], []),
                **changes,
            }
            if operation == "update":
                if changes.keys() - {"enabled", "sites"}:
                    validate_subscription_scope(current["media_type"], effective["monitor_mode"],
                                                effective["seasons"], bool(effective["include_specials"]))
                if changes.keys() == {"enabled"} and changes["enabled"] == state["work"]["enabled"]:
                    raise MediaSubscriptionError("该媒体追更订阅已处于请求的启停状态", code="precondition_failed")
            dispatching = sum(item["status"] == "dispatching" for item in state["work"]["active_admissions"])
            effects = (["软删除订阅并停止后续检查；已提交下载和媒体文件不会删除。"] if operation == "delete" else
                       ["保存后按新配置调度，不会立即检查或下载。", "暂停或修改策略会使未提交候选、准入和运行中检查失效；恢复启用保留在途工作。"])
            if operation == "update" and changes.get("action", current["action"]) == "auto":
                effects.append("后续匹配资源会无需再次人工确认，自动提交到确认卡所示下载目标。")
            effects.append(f"预检有 {dispatching} 项已进入提交阶段，不能由此撤回。")
            data = {"subscription_number": args["subscription_id"], "title": current["title"], "requested": changes,
                    "in_flight_dispatches_at_preflight": dispatching,
                    "pending_admissions_at_preflight": state["work"]["claimed_admissions"], "effects": effects,
                    "effective": effective}
            snapshot = {"operation": operation, "arguments": args, "state": state}
            summary = f"确认后{'删除' if operation == 'delete' else '更新'}《{current['title']}》的媒体追更订阅"
        return {"arguments": args, "snapshot": snapshot,
                "preview": {"ok": True, "status": "confirmation_required", "summary": summary, "data": data}}

    def apply_change(self, operation: str, arguments: dict[str, Any], *, expected_snapshot: dict[str, Any],
                     check_cancelled: Callable[[], None] = lambda: None) -> dict[str, Any]:
        if operation == "download_candidate":
            return self.apply_candidate_download(arguments, expected_snapshot=expected_snapshot,
                                                 check_cancelled=check_cancelled)
        args = (subscription_create_arguments(arguments) if operation == "create" else subscription_update_arguments(arguments)
                if operation == "update" else {"subscription_id": strict_subscription_id(arguments["subscription_id"])})
        if expected_snapshot.get("operation") != operation or expected_snapshot.get("arguments") != args:
            raise MediaSubscriptionError("订阅确认范围无效", code="confirmation_invalid")
        check_cancelled()
        if operation == "create":
            tmdb_id = _resolved_subscription_identity(args["provider"], args["external_id"], args["media_type"])
            if tmdb_id != expected_snapshot["tmdb_id"]:
                raise MediaSubscriptionError("媒体身份映射已变化，请重新预检", code="conflict")
            payload = {key: value for key, value in args.items() if key != "season"}
            payload.update(tmdb_id=tmdb_id, monitor_mode="selected" if args["season"] is not None else MEDIA_SUBSCRIPTION_DEFAULTS["monitor_mode"],
                           seasons=[args["season"]] if args["season"] is not None else [], include_specials=False)
            result = run_indexer_awaitable_sync(self.create_subscription(payload, identity_confirmed=args["provider"] != "tmdb",
                expected_snapshot=expected_snapshot["identity"], check_cancelled=check_cancelled), timeout_seconds=35.0)
            row = result["subscription"]
            data = {**row, "subscription_number": row["id"], "created": result["created"], "operation": "create" if result["created"] else "restore", "season": args["season"], "affected": 1}
        elif operation == "delete":
            with db.get_conn() as conn:
                if media_subscription_config_snapshot(conn, args["subscription_id"]) != expected_snapshot["state"]:
                    raise MediaSubscriptionError("订阅或关联工作已变化，请重新预检", code="conflict")
            check_cancelled()
            if not self.delete_subscription(args["subscription_id"], expected_snapshot=expected_snapshot["state"]["work"], check_cancelled=check_cancelled):
                raise MediaSubscriptionError("订阅或关联工作已变化，请重新预检", code="conflict")
            work = expected_snapshot["state"]["work"]
            data = {"subscription_number": args["subscription_id"], "operation": "delete", "affected": 1,
                    "expired_candidates": work["available_candidates"], "cancelled_admissions": work["claimed_admissions"], "cancelled_runs": work["running_checks"]}
        else:
            changes = {key: value for key, value in args.items() if key != "subscription_id"}
            data = self.update_subscription(args["subscription_id"], changes, expected_snapshot=expected_snapshot["state"], check_cancelled=check_cancelled)
        data["runtime_refreshed"] = _reload_subscription_scheduler()
        return {"ok": True, "status": "completed", "summary": "媒体追更订阅已保存" if operation != "delete" else "媒体追更订阅已删除", "data": data}



    async def create_subscription(
        self,
        data: dict[str, Any],
        *,
        identity_confirmed: bool = False,
        expected_snapshot: dict[str, Any] | None = None,
        expected_mapping_version: int | None = None,
        check_cancelled: Callable[[], None] = lambda: None,
    ) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise MediaSubscriptionError("订阅参数必须是 JSON 对象")
        media_type = _choice(data.get("media_type"), _ALLOWED_MEDIA_TYPES, MEDIA_SUBSCRIPTION_DEFAULTS["media_type"])
        tmdb_id = _numeric_tmdb_id(data.get("tmdb_id"))
        monitor_mode = _choice(data.get("monitor_mode"), _ALLOWED_MONITOR_MODES, MEDIA_SUBSCRIPTION_DEFAULTS["monitor_mode"])
        action = _choice(data.get("action"), _ALLOWED_ACTIONS, MEDIA_SUBSCRIPTION_DEFAULTS["action"])
        target = _choice(data.get("download_target"), DOWNLOAD_TARGETS, MEDIA_SUBSCRIPTION_DEFAULTS["download_target"])
        interval = normalize_subscription_interval(data.get("check_interval_minutes"))
        seasons = normalize_subscription_seasons(data.get("seasons"))
        sites = _normalize_sites(data.get("sites"))
        include_specials = _strict_bool(data.get("include_specials"), default=MEDIA_SUBSCRIPTION_DEFAULTS["include_specials"])
        enabled = _strict_bool(data.get("enabled"), default=MEDIA_SUBSCRIPTION_DEFAULTS["enabled"])
        provider, external_id = _provider_identity(
            data.get("provider"), data.get("external_id"), tmdb_id
        )
        if provider != "tmdb" and not identity_confirmed:
            raise MediaSubscriptionError(
                "非 TMDB 媒体需先确认映射后再创建订阅",
                status_code=409,
                code="mapping_required",
            )
        validate_subscription_scope(media_type, monitor_mode, seasons, include_specials)

        try:
            detail = await asyncio.to_thread(_tmdb_detail, tmdb_id, media_type)
        except ProviderNotConfigured as exc:
            raise MediaSubscriptionError("请先配置 TMDB API Key", status_code=503, code="not_configured") from exc
        except ProviderError as exc:
            raise MediaSubscriptionError(exc.safe_message, status_code=exc.status_code, code=exc.code) from exc
        metadata = _metadata_from_detail(detail, media_type)
        check_cancelled()
        subscription_id, created = media_subscriptions_repo.upsert_media_subscription(
            provider=provider,
            external_id=external_id,
            tmdb_id=tmdb_id,
            media_type=media_type,
            title=metadata["title"],
            original_title=metadata["original_title"],
            year=metadata["year"],
            poster_key=metadata["poster_key"],
            enabled=enabled,
            monitor_mode=monitor_mode,
            seasons=seasons,
            include_specials=include_specials,
            action=action,
            download_target=target,
            sites=sites,
            check_interval_minutes=interval,
            expected_snapshot=expected_snapshot,
            expected_mapping_version=expected_mapping_version,
            check_cancelled=check_cancelled,
        )
        if not subscription_id:
            if expected_mapping_version is not None:
                raise MediaSubscriptionError("收藏的 TMDB 映射已变化，请刷新后核对作品",
                                             status_code=409, code="mapping_conflict")
            raise MediaSubscriptionError(
                "媒体追更订阅状态已变化，请重新预检", status_code=409, code="conflict"
            )
        try:
            return {"created": created, "subscription": self.get_subscription(subscription_id)}
        except MediaSubscriptionError as exc:
            exc.execution_started = True
            raise

    def get_subscription(self, subscription_id: int) -> dict[str, Any]:
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        if row is None:
            raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")
        workflows = media_subscriptions_repo.list_media_subscription_workflows([subscription_id])
        return _public_subscription(row, workflow=workflows.get(subscription_id))

    @staticmethod
    def _subscription_rows(rows) -> list[dict[str, Any]]:
        workflows = media_subscriptions_repo.list_media_subscription_workflows(row["id"] for row in rows)
        return [
            _public_subscription(row, workflow=workflows.get(int(row["id"])))
            for row in rows
        ]

    def list_subscriptions(self, *, status: str = "", enabled: bool | None = None, limit: int = 200,
                           before_updated_at: str | None = None, before_id: int | None = None) -> dict[str, Any]:
        if (before_updated_at is None) != (before_id is None):
            raise MediaSubscriptionError("订阅续页必须同时提供时间和编号")
        before = (before_updated_at, before_id) if before_updated_at is not None and before_id is not None else None
        limit = max(1, min(limit, 200))
        rows = media_subscriptions_repo.list_media_subscriptions(status=status, enabled=enabled, limit=limit + 1, before=before)
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {"items": self._subscription_rows(rows), "total": media_subscriptions_repo.count_media_subscriptions(status=status, enabled=enabled),
                "has_more": has_more, "next": {
                    "before_updated_at": rows[-1]["updated_at"], "before_id": rows[-1]["id"], "limit": limit,
                    "status": status, "enabled": "" if enabled is None else str(int(enabled)),
                } if has_more else None}

    def subscriptions_by_identity(self, identities: Iterable[tuple[str, str]]) -> dict[tuple[str, str], dict[str, Any]]:
        rows = self._subscription_rows(list_media_subscriptions_by_identity(identities))
        return {(row["tmdb_id"], row["media_type"]): row for row in rows}

    def list_runs(self, *, subscription_id: int | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return [_public_run(row) for row in media_subscriptions_repo.list_media_subscription_runs(
            subscription_id=subscription_id, limit=limit
        )]

    def list_candidates(self, subscription_id: int) -> list[dict[str, Any]]:
        if media_subscriptions_repo.get_media_subscription(subscription_id) is None:
            raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")
        rows = media_subscriptions_repo.list_media_subscription_candidates(
            subscription_id, statuses=("available", "submitted"), limit=500,
        )
        return [_public_candidate(row) for row in rows]

    def list_candidate_page(self, subscription_id: int, *, limit: int, offset: int | dict[str, Any]) -> dict[str, Any]:
        """按媒体组和已读候选编号在当前持久候选中续读。"""
        subscription_id = strict_subscription_id(subscription_id)
        if type(limit) is not int or not 1 <= limit <= 200:
            raise MediaSubscriptionError("limit 必须是 1 到 200 的整数")
        cursor = None
        if isinstance(offset, dict):
            group, seen_ids = offset.get("media_key"), offset.get("seen_ids")
            if (type(offset.get("subscription_id")) is not int or type(offset.get("revision")) is not int
                    or not isinstance(group, str) or not group or not isinstance(seen_ids, list) or not seen_ids
                    or any(type(value) is not int or not 0 < value < 2**63 for value in seen_ids)):
                raise MediaSubscriptionError("候选页游标无效，请从第一页重新读取", code="candidate_cursor_invalid")
            cursor = (group, seen_ids)
        elif type(offset) is not int or not 0 <= offset < 2**63:
            raise MediaSubscriptionError("offset 必须是 0 或上一页的 next_offset", code="candidate_cursor_invalid")
        elif offset:
            raise MediaSubscriptionError("旧候选页码无法安全续读，请从第一页重新读取",
                                         status_code=409, code="candidate_cursor_stale")
        with db.get_conn() as conn:
            conn.execute("BEGIN")
            subscription = media_subscriptions_repo.get_media_subscription(subscription_id, connection=conn)
            if subscription is None:
                raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")
            revision = subscription["revision"]
            if isinstance(offset, dict) and (offset["subscription_id"], offset["revision"]) != (subscription_id, revision):
                raise MediaSubscriptionError("订阅或候选页范围已变化，请从第一页重新读取",
                                             status_code=409, code="candidate_cursor_stale")
            rows = media_subscriptions_repo.list_media_subscription_candidates(
                subscription_id, statuses=("available", "submitted"), limit=limit + 1,
                connection=conn, refresh_expiry=False, resume_group=cursor,
            )
        page = rows[:limit]
        items = []
        for row in page:
            delivery = row.get("delivery", {})
            items.append({
                **{key: row[key] for key in ("season", "episode", "site_id", "size_bytes", "seeders",
                                            "published_at", "relevance_score", "download_state", "status", "expires_at")},
                "candidate_id": row["id"],
                "title": download_requests_repo.safe_download_text(row["title"], fallback="待核对资源"),
                "site_name": download_requests_repo.safe_download_text(row["site_name"], fallback=""),
                "request_id": delivery.get("request_id") or row["request_id"],
                "delivery_status": delivery.get("status"),
                "delivery_phase": delivery.get("phase"),
                "request_status": delivery.get("request_status"),
            })
        has_more = len(rows) > limit
        next_offset = None
        if has_more:
            last_group = page[-1]["media_key"]
            seen_ids = [row["id"] for row in page if row["media_key"] == last_group]
            if cursor is not None and cursor[0] == last_group:
                seen_ids = cursor[1] + seen_ids
            next_offset = {"subscription_id": subscription_id, "revision": revision, "media_key": last_group,
                           "seen_ids": seen_ids}
        return {
            "subscription_id": subscription_id, "revision": revision,
            "enabled": bool(subscription["enabled"]), "download_target": subscription["download_target"],
            "items": items, "has_more": has_more, "next_offset": next_offset,
        }

    def prepare_candidate_download(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if set(arguments) - {"subscription_id", "candidate_id", "target"}:
            raise MediaSubscriptionError("候选提交参数无效")
        subscription_id = strict_subscription_id(arguments.get("subscription_id"))
        candidate_id = arguments.get("candidate_id")
        if type(candidate_id) is not int or not 0 < candidate_id < 2**63:
            raise MediaSubscriptionError("candidate_id 必须是正整数")
        with db.get_conn() as conn:
            conn.execute("BEGIN")
            subscription = media_subscriptions_repo.get_media_subscription(subscription_id, connection=conn)
            row = media_subscriptions_repo.get_media_subscription_candidate(
                candidate_id, connection=conn, refresh_expiry=False,
            )
        if subscription is None:
            raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")
        if row is None or row["subscription_id"] != subscription_id:
            raise MediaSubscriptionError("该订阅的候选不存在或已过期", status_code=404, code="not_found")
        candidate = dict(row)
        identity = {"subscription_id": subscription_id, "candidate_id": candidate_id}
        if candidate["status"] == "submitted":
            receipt = _submitted_candidate_duplicate(candidate)
            return {"preview": {"ok": True, "status": "no_changes", "summary": receipt["error"],
                                "data": {**identity, "duplicate": True, "request_id": receipt["request_id"]}}}
        if candidate["status"] != "available" or not subscription["enabled"]:
            raise MediaSubscriptionError("订阅已暂停或候选已失效", status_code=409, code="unavailable")
        target = _choice(arguments.get("target") or subscription["download_target"],
                         DOWNLOAD_TARGETS, MEDIA_SUBSCRIPTION_DEFAULTS["download_target"])
        args = {**identity, "target": target}
        snapshot = {"operation": "download_candidate", "arguments": args,
                    "subscription_revision": int(subscription["revision"] or 1), "candidate": candidate}
        title = download_requests_repo.safe_download_text(subscription["title"], fallback="媒体追更")
        episode = f" S{candidate['season']:02d}E{candidate['episode']:02d}" if (
            candidate["season"] is not None and candidate["episode"] is not None
        ) else ""
        return {"arguments": args, "snapshot": snapshot, "preview": {
            "ok": True, "status": "confirmation_required",
            "summary": f"确认后提交《{title}》{episode} 的追更候选 #{candidate_id}",
            "data": {**args, "title": title, "season": candidate["season"], "episode": candidate["episode"],
                     "count": 1, "resources": [{
                         "title": download_requests_repo.safe_download_text(candidate["title"], fallback="待核对资源"),
                         "site_name": download_requests_repo.safe_download_text(candidate["site_name"], fallback=""),
                     }], "effects": ["复核当前库存，沿用媒体追更的下载准入提交此候选。"]},
        }}

    def apply_candidate_download(self, arguments: dict[str, Any], *, expected_snapshot: dict[str, Any],
                                 check_cancelled: Callable[[], None]) -> dict[str, Any]:
        if expected_snapshot.get("operation") != "download_candidate" or expected_snapshot.get("arguments") != arguments:
            raise MediaSubscriptionError("候选确认范围无效", code="confirmation_invalid")
        result = run_indexer_awaitable_sync(self.download_candidate(
            arguments["candidate_id"], arguments["target"],
            expected_snapshot=expected_snapshot, check_cancelled=check_cancelled,
        ))
        status, summary = {
            "submitted": ("accepted", "追更候选已提交下载"),
            "partial": ("partial", "追更候选仅部分目标已提交"),
            "duplicate": ("conflict", "已有下载记录或在途任务，未重复提交"),
            "manual_review": ("outcome_unknown", "追更候选受理结果待核对"),
            "failed": ("download_failed", "追更候选下载提交失败"),
        }[result["status"]]
        if status == "download_failed":
            summary = f"{summary}（下载请求 #{result['request_id']}）"
        data = {**arguments, **{key: result[key] for key in
                ("status", "request_id", "created", "succeeded", "failed", "duplicate",
                 "existing_status", "execution_started")
                if key in result}}
        return {"ok": bool(result["ok"]), "status": status, "summary": summary, "data": data,
                "error": download_requests_repo.safe_download_text(result.get("error"), limit=500, fallback="")}

    def check_updates(self, *, subscription_id: int | None = None, limit: int = 8,
                      before_updated_at: str | None = None, before_id: int | None = None) -> dict[str, Any]:
        """分页只读核对已播/库存；暂停项不计入已核对覆盖，失败保留其它项，不创建后台检查或下载。"""
        if subscription_id is not None:
            rows = [self.get_subscription(strict_subscription_id(subscription_id))]
            page = {"total": 1, "has_more": False, "next": None}
        else:
            page = self.list_subscriptions(limit=limit, before_updated_at=before_updated_at, before_id=before_id)
            rows = page["items"]
            if page["next"] is not None:
                page["next"] = {key: page["next"][key] for key in ("before_updated_at", "before_id", "limit")}

        async def preview():
            semaphore = asyncio.Semaphore(3)

            async def one(row):
                async with semaphore:
                    try:
                        return await asyncio.wait_for(self.preview_subscription_updates(row["id"], max_search_episodes=1, limit_per_media=3), timeout=25.0)
                    except Exception as exc:  # noqa: BLE001 -- 单项失败保留同页已取得的其它事实。
                        return {"subscription_number": row["id"], "title": row["title"], "status": "timeout" if isinstance(exc, TimeoutError) else "unavailable",
                                "summary": str(exc) if isinstance(exc, MediaSubscriptionError) else "实时核对暂时不可用",
                                "inventory_complete": False, "resource_search": self._empty_preview_search("not_run")}
            return list(await asyncio.gather(*(one(row) for row in rows)))

        items = run_indexer_awaitable_sync(preview(), timeout_seconds=max(35.0, 25.0 * (len(rows) // 3 + 1) + 5))
        uncertain = sum(item["status"] not in {"missing", "satisfied", "paused"} for item in items)
        updates = sum(item["status"] == "missing" for item in items)
        current = sum(item["status"] == "satisfied" for item in items)
        paused = sum(item["status"] == "paused" for item in items)
        partial = sum(item["resource_search"]["status"] in _INCOMPLETE_SEARCH for item in items)
        incomplete_scope = any(item.get("unverified_seasons") or item.get("unverified_air_date_count") for item in items)
        ok = not uncertain or bool(updates or current or paused)
        if not items:
            status = "empty" if page["total"] else "not_configured"
            summary = "本页无媒体追更订阅" if page["total"] else "尚未创建媒体追更订阅"
        elif paused == len(items):
            status, summary = "inconclusive", "本页媒体追更订阅均已暂停，未核对媒体库或资源站，无法判断是否有更新"
        else:
            status = "unavailable" if not ok else "partial" if uncertain or partial or paused or incomplete_scope else "updates_available" if updates else "up_to_date"
            summary = (f"本页 {paused} 项媒体追更订阅已暂停，未核对其库存；其余订阅检查结果见明细"
                       if paused else "已只读核对本页媒体追更订阅")
        return {"ok": ok, "status": status, "summary": summary,
                "total": page["total"], "returned": len(items), "has_more": page["has_more"], "next": page["next"], "items": items,
                "updates_available_count": updates, "up_to_date_count": current, "paused_count": paused,
                "inconclusive_count": uncertain, "partial_search_count": partial, "read_only": True}

    async def preview_subscription_updates(
        self,
        subscription_id: int,
        *,
        max_search_episodes: int = 1,
        limit_per_media: int = _PREVIEW_MAX_CANDIDATES_PER_MEDIA,
    ) -> dict[str, Any]:
        """只读核对单条订阅；暂停项为历史快照，last_checked_at 为原巡检时间，checked_at 为回执时间。"""
        max_search_episodes = max(
            0,
            min(max_search_episodes, _PREVIEW_MAX_SEARCH_EPISODES),
        )
        limit_per_media = max(
            1,
            min(limit_per_media, _PREVIEW_MAX_CANDIDATES_PER_MEDIA),
        )
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        if row is None:
            raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")

        revision = int(row["revision"] or 1)
        if not bool(row["enabled"]):
            missing = _loads(row["missing_json"], [])
            return {
                "subscription_number": subscription_id,
                "title": str(row["title"] or ""),
                "media_type": str(row["media_type"] or ""),
                "enabled": False,
                "status": "paused",
                "summary": "订阅已暂停，本次未访问媒体库或资源站；计数与缺失仅为历史快照",
                "expected_count": max(0, int(row["expected_count"] or 0)),
                "local_count": max(0, int(row["local_count"] or 0)),
                "missing_count": max(0, int(row["missing_count"] or 0)),
                "missing": list(missing) if isinstance(missing, list) else [],
                "inventory_complete": False,
                "sources": [],
                "resource_search": self._empty_preview_search("not_run"),
                "delivery": self._preview_delivery(row, missing_count=0, resources=[]),
                "last_checked_at": str(row["last_checked_at"] or ""),
                "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            }

        if str(row["media_type"] or "") == "tv":
            result = await self._preview_tv(
                row,
                max_search_episodes=max_search_episodes,
                limit_per_media=limit_per_media,
            )
        else:
            result = await self._preview_movie(row, limit_per_media=limit_per_media)

        current = media_subscriptions_repo.get_media_subscription(subscription_id)
        if (
            current is None
            or int(current["revision"] or 1) != revision
            or not bool(current["enabled"])
        ):
            return {
                **result,
                "status": "inconclusive",
                "summary": "订阅配置在检查期间发生变化，本次结果未用于后续操作",
                "delivery": self._preview_delivery(row, missing_count=0, resources=[]),
            }
        return result

    def update_subscription(self, subscription_id: int, data: dict[str, Any], *, expected_snapshot: dict[str, Any] | None = None,
                            check_cancelled: Callable[[], None] = lambda: None) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise MediaSubscriptionError("订阅参数必须是 JSON 对象")
        allowed = {
            "enabled", "monitor_mode", "seasons", "include_specials", "action",
            "download_target", "sites", "check_interval_minutes",
        }
        unknown = set(data) - allowed
        if unknown:
            raise MediaSubscriptionError(f"包含不支持的订阅参数：{', '.join(sorted(unknown))}")
        fields: dict[str, Any] = {}
        if "enabled" in data:
            fields["enabled"] = int(_strict_bool(data["enabled"], default=MEDIA_SUBSCRIPTION_DEFAULTS["enabled"]))
        if "monitor_mode" in data:
            fields["monitor_mode"] = _choice(data["monitor_mode"], _ALLOWED_MONITOR_MODES, MEDIA_SUBSCRIPTION_DEFAULTS["monitor_mode"])
        if "seasons" in data:
            fields["seasons_json"] = _dumps(normalize_subscription_seasons(data["seasons"]))
        if "include_specials" in data:
            fields["include_specials"] = int(_strict_bool(data["include_specials"], default=MEDIA_SUBSCRIPTION_DEFAULTS["include_specials"]))
        if "action" in data:
            fields["action"] = _choice(data["action"], _ALLOWED_ACTIONS, MEDIA_SUBSCRIPTION_DEFAULTS["action"])
        if "download_target" in data:
            fields["download_target"] = _choice(data["download_target"], DOWNLOAD_TARGETS, MEDIA_SUBSCRIPTION_DEFAULTS["download_target"])
        if "sites" in data:
            fields["sites_json"] = _dumps(_normalize_sites(data["sites"]))
        if "check_interval_minutes" in data:
            fields["check_interval_minutes"] = normalize_subscription_interval(data["check_interval_minutes"])
        resume_only = expected_snapshot is not None and data.keys() == {"enabled"} and bool(data["enabled"])
        changed = media_subscriptions_repo.update_media_subscription_config(subscription_id, invalidate_related=not resume_only,
            expected_snapshot=expected_snapshot, check_cancelled=check_cancelled, **fields)
        if changed is None:
            raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")
        try:
            result = self.get_subscription(subscription_id)
        except MediaSubscriptionError as exc:
            exc.execution_started = True
            raise
        if expected_snapshot is not None:
            result = {**result, **changed, "subscription_number": subscription_id,
                      "operation": "enable" if resume_only else "disable" if data.keys() == {"enabled"} else "update",
                      "updated_fields": sorted(data), "effective_action": result["action"],
                      "in_flight_dispatches": sum(item["status"] == "dispatching" for item in expected_snapshot["work"]["active_admissions"])}
        return result

    def delete_subscription(
        self, subscription_id: int, *, expected_snapshot: dict[str, Any] | None = None,
        check_cancelled: Callable[[], None] = lambda: None,
    ) -> bool:
        return media_subscriptions_repo.delete_media_subscription(
            subscription_id, expected_snapshot=expected_snapshot, check_cancelled=check_cancelled
        )

    async def check_subscription(
        self,
        subscription_id: int,
        *,
        trigger: str = "manual",
        cancel_event: threading.Event | None = None,
        identity_batch: MediaIdentityBatch | None = None,
    ) -> dict[str, Any]:
        run_id = media_subscriptions_repo.claim_media_subscription_check_run(subscription_id, trigger)
        row = media_subscriptions_repo.get_media_subscription(subscription_id)
        if row is None:
            raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")
        if run_id is None:
            raise MediaSubscriptionError("该媒体订阅正在检查或已暂停", status_code=409, code="busy")
        interval = int(row["check_interval_minutes"] or MEDIA_SUBSCRIPTION_DEFAULTS["check_interval_minutes"])
        revision = int(row["revision"] or 1)
        active_check = _ActiveCheck(run_id)
        run_token = _ACTIVE_CHECK.set(active_check)
        last_search: dict[str, int] | None = None
        try:
            self._ensure_active_check(subscription_id, revision, cancel_event)
            automatic = None
            if row["action"] == "auto":
                target_name = _choice(
                    row["download_target"], DOWNLOAD_TARGETS, MEDIA_SUBSCRIPTION_DEFAULTS["download_target"],
                )
                automatic = _AutomaticDownloadCheck(
                    target_name, capture_download_route(target_name), _inventory_profile_revisions(),
                )
                active_check.automatic = automatic
            tv = str(row["media_type"]) == "tv"
            if tv:
                result, detail, targets = await self._check_tv(
                    row, cancel_event=cancel_event, identity_batch=identity_batch, automatic=automatic,
                )
            else:
                result, detail, targets = await self._check_movie(
                    row, cancel_event=cancel_event, identity_batch=identity_batch, automatic=automatic,
                )
            search_states: set[str] = set()
            published_ids: set[int] = set()
            present_candidate_ids: set[int] = set()
            if targets and str(row["action"]) != "notify":
                service = get_indexer_service()
                sites = _resolve_search_sites(_loads(row["sites_json"], []), detail, service)
                if tv:
                    targets = _rotated_missing_targets(
                        targets, result["_search_rotation"], revision=revision, limit=_MAX_SEARCH_EPISODES,
                    )
                for target in targets:
                    self._ensure_active_check(subscription_id, revision, cancel_event)
                    if automatic is not None and target.media_key in (automatic.local_keys or ()):
                        continue
                    request = _subscription_search_request(row, detail, season=target.season, episode=target.episode)
                    aggregated = await self._search_resources(
                        row, service, request, sites=sites, revision=revision, cancel_event=cancel_event,
                    )
                    if target.season is not None and target.episode is not None:
                        last_search = {"revision": revision, "season": target.season, "episode": target.episode}
                    search_states.add(_search_scope(aggregated))
                    if aggregated is None:
                        continue
                    candidates = self._select_candidates(aggregated, request)
                    replace_sites, superseded = _candidate_replacements(
                        service, subscription_id, target.media_key, aggregated, candidates,
                    )
                    published = media_subscriptions_repo.replace_media_subscription_candidates(
                        subscription_id, target.media_key, revision=revision, run_id=run_id,
                        season=target.season, episode=target.episode,
                        candidates=candidates, expires_at=self._candidate_expiry(),
                        replace_sites=replace_sites, superseded_result_ids=superseded,
                    )
                    # 重查会命中已忽略、已提交的历史行，它们不属于本次新候选。
                    published_ids.update(int(saved["id"]) for saved in published if saved["status"] == "available")
                    if automatic is None:
                        continue
                    for saved, candidate in zip(published, candidates):
                        if saved["status"] != "available" or not candidate["_auto_eligible"]:
                            continue
                        try:
                            downloaded = await self.download_candidate(
                                int(saved["id"]), str(row["download_target"]),
                                require_active_check=True, cancel_event=cancel_event,
                            )
                        except MediaSubscriptionError as exc:
                            if exc.code == "already_present":
                                present_candidate_ids.update(
                                    int(item["id"]) for item in published if item["status"] == "available"
                                )
                                break
                            if exc.code in {"unavailable", "candidate_expired"} or exc.can_try_next_candidate:
                                self._ensure_active_check(subscription_id, revision, cancel_event)
                                continue
                            raise
                        if downloaded.get("ok"):
                            counter = "auto_submitted"
                        elif downloaded.get("duplicate"):
                            if downloaded.get("existing_status") == "cancelled":
                                break
                            request_id = int(downloaded.get("request_id") or 0)
                            selected_targets = download_target_backends(str(downloaded.get("target") or row["download_target"]))
                            request = (
                                download_requests_repo.get_download_request(request_id) if request_id
                                else media_subscriptions_repo.get_active_media_download_request(
                                    target.media_key, str(row["download_target"]),
                                )
                            )
                            if request is None or request["status"] in {"cancelled", "resubmitted"}:
                                counter = "auto_pending"
                            elif downloaded.get("review_required") or any(
                                stage["key"] == "request" or stage["key"] in selected_targets
                                for stage in download_requests_repo.download_request_attention_stages(request)
                            ):
                                counter = "auto_review"
                            else:
                                counter = "auto_existing"
                        elif downloaded.get("status") == "manual_review":
                            counter = "auto_review"
                        else:
                            break
                        result[counter] = result.get(counter, 0) + 1
                        media_subscriptions_repo.record_check_download_progress(subscription_id, run_id, revision, result)
                        break
            confirmed_library_keys = set(result.pop("_confirmed_library_keys", ()))
            if (automatic is not None and automatic.local_keys is not None
                    and automatic.local_keys != confirmed_library_keys
                    and automatic.sources is not None and automatic.summarize is not None):
                await self._sync_admissions(row, automatic.local_keys)
                result.update(automatic.summarize(automatic.sources, automatic.local_keys))
                confirmed_library_keys = automatic.local_keys
            # 后续分集检索可能挤出前面的结果。保留本次已经提交的回执，排除失效操作。
            published_ids.difference_update(present_candidate_ids)
            if published_ids:
                current = media_subscriptions_repo.current_subscription_candidate_ids(
                    subscription_id, revision, published_ids, include_submitted=True,
                    exclude_available_media_keys=confirmed_library_keys,
                )
                if current != published_ids:
                    search_states.add("partial")
                published_ids = current
            result["candidate_count"] = len(published_ids)
            # 资源核对范围只用于本轮通知，不改变库存结论和后续的缺集轮转。
            search_status = next(iter(search_states), "not_run") if len(search_states) <= 1 else "partial"
            if search_states and len(targets) < result.get("missing_count", 0):
                search_status = "partial"
            if last_search is not None:
                result["_search_rotation"] = last_search
            stored_result = dict(result)
            public_result = dict(result)
            public_result.pop("_search_rotation", None)
            status = str(public_result["status"])
            committed = media_subscriptions_repo.finalize_media_subscription_check(
                subscription_id,
                run_id,
                status=status,
                run_status={
                    "satisfied": "satisfied", "missing": "missing",
                    "inconclusive": "inconclusive",
                }.get(status, "failed"),
                summary=str(public_result.get("summary") or ""),
                payload={**public_result, "search_status": search_status},
                interval_minutes=interval,
                expected_count=int(public_result.get("expected_count", 0)),
                local_count=int(public_result.get("local_count", 0)),
                missing_count=int(public_result.get("missing_count", 0)),
                missing_json=_dumps(public_result.get("missing", [])),
                result_json=_dumps(stored_result),
                subscription_revision=revision,
                confirmed_library_keys=confirmed_library_keys,
                notification_candidate_ids=published_ids,
            )
            if not committed:
                raise MediaSubscriptionError(
                    "订阅在检查期间被暂停或配置已变更",
                    status_code=409,
                    code="cancelled",
                )
            try:
                from app.modules.media_subscription_notifications import (
                    drain_media_subscription_notifications,
                )
                drain_media_subscription_notifications(limit=5)
            except Exception as exc:
                logger.warning(
                    "媒体订阅通知投递失败，已保留 outbox type=%s",
                    type(exc).__name__,
                )
            return {"subscription": self.get_subscription(subscription_id), "result": public_result}
        except asyncio.CancelledError:
            media_subscriptions_repo.cancel_media_subscription_run(
                run_id,
                subscription_id=subscription_id,
                subscription_revision=revision,
                reason="应用正在停止，订阅检查已取消",
            )
            raise
        except MediaSubscriptionError as exc:
            if exc.code == "cancelled":
                media_subscriptions_repo.cancel_media_subscription_run(
                    run_id,
                    subscription_id=subscription_id,
                    subscription_revision=revision,
                    reason=str(exc),
                )
            else:
                self._finish_failed_check(subscription_id, run_id, interval, revision, str(exc), last_search)
            raise
        except Exception as exc:
            logger.exception("媒体订阅巡检异常 subscription=%s type=%s", subscription_id, type(exc).__name__)
            self._finish_failed_check(
                subscription_id, run_id, interval, revision, "媒体订阅巡检失败", last_search,
            )
            raise MediaSubscriptionError("媒体订阅巡检失败", status_code=500, code="failed") from exc
        finally:
            _ACTIVE_CHECK.reset(run_token)

    def _finish_failed_check(
        self, subscription_id: int, run_id: int, interval: int, revision: int, error: str,
        last_search: dict[str, int] | None,
    ) -> None:
        committed = media_subscriptions_repo.fail_media_subscription_check(
            subscription_id,
            run_id,
            interval_minutes=interval,
            error=error,
            subscription_revision=revision,
            last_search=last_search,
        )
        if committed:
            try:
                from app.modules.media_subscription_notifications import (
                    drain_media_subscription_notifications,
                )
                drain_media_subscription_notifications(limit=5)
            except Exception as exc:
                logger.warning(
                    "媒体订阅异常通知投递失败，已保留 outbox type=%s",
                    type(exc).__name__,
                )

    @staticmethod
    def _ensure_active_check(
        subscription_id: int,
        subscription_revision: int,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise MediaSubscriptionError(
                "应用正在停止，订阅检查已取消", status_code=409, code="cancelled"
            )
        active_check = _ACTIVE_CHECK.get()
        if not media_subscriptions_repo.media_subscription_check_is_active(
            subscription_id,
            subscription_revision,
            run_id=active_check.run_id if active_check is not None else None,
        ):
            raise MediaSubscriptionError(
                "订阅已暂停或检查状态已变化", status_code=409, code="cancelled"
            )

    @staticmethod
    def _tv_local_keys(tmdb_id: str, sources: list[dict[str, Any]]) -> set[str]:
        return {
            build_media_key(tmdb_id, "tv", int(item[0]), int(item[1]))
            for source in sources if source.get("status") == "ready"
            for item in source.get("episodes", [])
            if isinstance(item, (list, tuple)) and len(item) == 2
        }

    def _tv_facts(
        self, row: Any, sources: list[dict[str, Any]], local_keys: set[str],
        expected: list[_ExpectedMedia], future_count: int, unknown_dates: set[str],
        unverified_seasons: list[int],
        *, coverage: _SubscriptionDownloadCoverage | None = None,
    ) -> tuple[dict[str, Any], list[_ExpectedMedia]]:
        # 日期未知只影响完整性，不进入缺集检索。预览和巡检使用同一份覆盖判定。
        complete, reason = self._inventory_complete(sources)
        expected_keys = {item.media_key for item in expected}
        if coverage is None:
            coverage = _subscription_download_coverage(row, expected_keys | unknown_dates, local_keys)
        covered = local_keys | coverage.covered_keys
        unresolved = len(unknown_dates - covered)
        missing = [item for item in expected if item.media_key not in covered]
        review_requests = coverage.review_request_ids
        status, summary = _tv_check_outcome(
            len(missing), inventory_complete=complete, inventory_reason=reason,
            review_summary=coverage.review_summary() if review_requests else "",
            unverified_seasons=unverified_seasons, unresolved_dates=unresolved,
        )
        if 0 in unverified_seasons and not row["include_specials"]:
            summary += "。已选第 0 季，当前未启用包含 Specials"
        return {
            "status": status,
            "summary": summary,
            "media_type": "tv",
            "title": str(row["title"]),
            "expected_count": len(expected),
            "local_count": len(local_keys & expected_keys),
            "missing_count": len(missing),
            "missing": [item.public_dict() for item in missing],
            "inflight_count": len(coverage.inflight_keys - local_keys),
            "future_count": future_count,
            "unknown_air_date_count": len(unknown_dates),
            "unverified_air_date_count": unresolved,
            "inventory_complete": complete,
            "inventory_reason": reason,
            "unverified_seasons": unverified_seasons,
            "sources": self._public_sources(sources),
            **({"review_request_ids": review_requests} if review_requests else {}),
        }, missing

    async def _check_tv(
        self, row: Any, *, cancel_event: threading.Event | None = None,
        identity_batch: MediaIdentityBatch | None = None,
        automatic: _AutomaticDownloadCheck | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], list[_ExpectedMedia]]:
        tmdb_id = str(row["tmdb_id"])
        title = str(row["title"])
        include_specials = bool(row["include_specials"])
        revision = int(row["revision"] or 1)
        search_rotation = _search_rotation_from_row(row, revision)
        try:
            detail = await asyncio.to_thread(_tmdb_detail, tmdb_id, "tv", with_titles=row["action"] != "notify")
            self._ensure_active_check(int(row["id"]), revision, cancel_event)
            expected, future_count, unknown_dates, unverified_seasons = await self._expected_tv(
                row, detail, cancel_event=cancel_event
            )
        except ProviderNotConfigured as exc:
            raise MediaSubscriptionError("请先配置 TMDB API Key", status_code=503, code="not_configured") from exc
        except ProviderError as exc:
            raise MediaSubscriptionError(exc.safe_message, status_code=exc.status_code, code=exc.code) from exc

        if automatic is not None:
            automatic.require_current_profiles()
        sources = await asyncio.to_thread(
            inspect_series_episode_sources,
            title,
            tmdb_id=tmdb_id,
            max_episodes=2000,
            include_specials=include_specials,
            identity_batch=identity_batch,
        )
        self._ensure_active_check(int(row["id"]), revision, cancel_event)
        if automatic is not None:
            automatic.require_current_profiles()
        local_keys = self._tv_local_keys(tmdb_id, sources)
        await self._sync_admissions(row, local_keys)
        coverage = None
        if automatic is not None:
            coverage = _subscription_download_coverage(
                row, {item.media_key for item in expected} | unknown_dates, local_keys,
            )

            def summarize(fresh_sources: list[dict[str, Any]], fresh_keys: set[str]) -> dict[str, Any]:
                # 本轮新增交付由 auto_submitted 等回执独立记录，保持缺集范围的原始任务语义。
                facts, _ = self._tv_facts(
                    row, fresh_sources, fresh_keys, expected, future_count, unknown_dates, unverified_seasons,
                    coverage=coverage,
                )
                return facts

            automatic.summarize = summarize
        facts, missing_items = self._tv_facts(
            row, sources, local_keys, expected, future_count, unknown_dates, unverified_seasons,
            coverage=coverage,
        )
        inventory_complete = facts["inventory_complete"]
        return {
            **facts,
            "tmdb_id": tmdb_id,
            "candidate_count": 0,
            "auto_submitted": 0,
            "_confirmed_library_keys": local_keys if inventory_complete else (),
            "_search_rotation": search_rotation if not inventory_complete or missing_items else None,
        }, detail, missing_items if inventory_complete else []

    async def _expected_tv(
        self,
        row: Any,
        detail: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
        require_active_check: bool = True,
    ) -> tuple[list[_ExpectedMedia], int, set[str], list[int]]:
        mode = str(row["monitor_mode"] or MEDIA_SUBSCRIPTION_DEFAULTS["monitor_mode"])
        manifest = tmdb_season_manifest(
            detail, str(row["tmdb_id"]), include_specials=bool(row["include_specials"]), allow_empty=mode == "selected",
        )
        today = date.today()
        latest = tmdb_latest_aired(detail, today)
        if mode == "selected":
            scope = {int(value) for value in _loads(row["seasons_json"], [])}
            if row["include_specials"] and 0 in manifest:
                scope.add(0)
        else:
            scope = set(manifest)
            if latest:
                scope.add(latest[0])
        available = sorted(scope.intersection(manifest))
        unverified_seasons = scope.difference(manifest)
        if len(available) > _MAX_TV_SEASONS:
            raise MediaSubscriptionError(
                f"监控范围包含 {len(available)} 季，超过单次 {_MAX_TV_SEASONS} 季上限；"
                "请改用指定季度，未完成的范围不会标记为已满足",
                status_code=422, code="season_limit_exceeded",
            )
        if any(season > 100 for season in available):
            raise MediaSubscriptionError(
                "TMDB 季号超出支持范围（0–100），请改用指定季度",
                status_code=422, code="unsupported_season",
            )
        created_day = parse_air_date(str(row["created_at"] or "")[:10]) or today
        expected: list[_ExpectedMedia] = []
        future_count = 0
        unknown_dates: set[str] = set()
        deadline = monotonic() + _TV_SEASON_BUDGET_SECONDS
        client = TMDBClient()
        try:
            # 完整读取所选季集合，串行且限制请求数/启动时间；不能用部分集合
            # 得出 satisfied。超预算明确失败，已发出的同步请求仍等待安全收尾。
            for season in available:
                if cancel_event is not None and cancel_event.is_set():
                    raise MediaSubscriptionError("季度读取已取消", status_code=409, code="cancelled")
                if monotonic() >= deadline:
                    raise MediaSubscriptionError(
                        "季度读取超过本轮时间预算，请稍后重试或缩小指定季度范围",
                        status_code=503, code="season_budget_exceeded",
                    )
                payload = await _await_sync_request(
                    client.tv_season_detail, str(row["tmdb_id"]), season
                )
                # 已开始的同步 HTTP 请求无法被 asyncio 取消；每季返回后立即复核，
                # 避免停机/配置变更后继续请求剩余季度。
                if require_active_check:
                    self._ensure_active_check(
                        int(row["id"]), int(row["revision"] or 1), cancel_event
                    )
                try:
                    episodes = tmdb_season_episodes(payload, season, manifest[season])
                except ProviderInvalidResponse:
                    unverified_seasons.add(season)
                    continue
                dates = {int(item["episode_number"]): parse_air_date(item.get("air_date")) for item in episodes}
                # 先核对已播证据，再限定订阅起始日。异常季度不参与检索，其他季度照常检查。
                if latest and latest[0] == season:
                    last_date = dates.get(latest[1])
                    if last_date is None or last_date > today:
                        unverified_seasons.add(season)
                        continue
                for episode, aired in dates.items():
                    if aired is None:
                        unknown_dates.add(build_media_key(str(row["tmdb_id"]), "tv", season, episode))
                        continue
                    if aired > today:
                        future_count += 1
                        continue
                    if mode == "future" and aired < created_day:
                        continue
                    expected.append(_ExpectedMedia(
                        media_key=build_media_key(
                            str(row["tmdb_id"]), "tv", season, episode
                        ),
                        season=season,
                        episode=episode,
                        air_date=aired.isoformat(),
                    ))
            return expected, future_count, unknown_dates, sorted(unverified_seasons)
        finally:
            close_tmdb_client(client)

    async def _preview_tv(
        self,
        row: Any,
        *,
        max_search_episodes: int,
        limit_per_media: int,
    ) -> dict[str, Any]:
        tmdb_id = str(row["tmdb_id"])
        title = str(row["title"])
        include_specials = bool(row["include_specials"])
        try:
            detail = await asyncio.to_thread(_tmdb_detail, tmdb_id, "tv", with_titles=max_search_episodes > 0)
            expected, future_count, unknown_dates, unverified_seasons = await self._expected_tv(
                row,
                detail,
                require_active_check=False,
            )
        except ProviderNotConfigured as exc:
            raise MediaSubscriptionError(
                "请先配置 TMDB API Key", status_code=503, code="not_configured"
            ) from exc
        except ProviderError as exc:
            raise MediaSubscriptionError(
                exc.safe_message, status_code=exc.status_code, code=exc.code
            ) from exc

        sources = await asyncio.to_thread(
            inspect_series_episode_sources,
            title,
            tmdb_id=tmdb_id,
            max_episodes=2000,
            include_specials=include_specials,
        )
        facts, missing_items = self._tv_facts(
            row, sources, self._tv_local_keys(tmdb_id, sources), expected, future_count, unknown_dates, unverified_seasons,
        )
        search = self._empty_preview_search("not_run")
        if facts["inventory_complete"] and missing_items and max_search_episodes > 0:
            search = await self._preview_search_missing_tv(
                row,
                detail,
                missing_items,
                max_search_episodes=max_search_episodes,
                limit_per_media=limit_per_media,
            )
        resources = self._preview_resource_items(search)
        return {
            **facts,
            "subscription_number": int(row["id"]),
            "enabled": True,
            "missing_truncated": len(facts["missing"]) < facts["missing_count"],
            "resource_search": search,
            "delivery": self._preview_delivery(
                row,
                missing_count=len(missing_items) if facts["inventory_complete"] else 0,
                resources=resources,
                search_status=str(search.get("status") or ""),
                scope_pending=not facts["inventory_complete"] or bool(unverified_seasons or facts["unverified_air_date_count"]),
            ),
            "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    async def _preview_movie(
        self,
        row: Any,
        *,
        limit_per_media: int,
    ) -> dict[str, Any]:
        tmdb_id = str(row["tmdb_id"])
        try:
            detail = await asyncio.to_thread(_tmdb_detail, tmdb_id, "movie")
        except ProviderNotConfigured as exc:
            raise MediaSubscriptionError(
                "请先配置 TMDB API Key", status_code=503, code="not_configured"
            ) from exc
        except ProviderError as exc:
            raise MediaSubscriptionError(
                exc.safe_message, status_code=exc.status_code, code=exc.code
            ) from exc

        sources = await asyncio.to_thread(inspect_media_identity_sources, tmdb_id, "movie")
        inventory_complete, inventory_reason = self._inventory_complete(sources, identity=True)
        present = any(
            bool(source.get("present"))
            for source in sources
            if source.get("status") == "ready"
        )
        media_key = build_media_key(tmdb_id, "movie")
        coverage = _subscription_download_coverage(row, {media_key}, {media_key} if present else set())
        facts = _movie_facts(
            detail.get("release_date"), present=present, covered=media_key in coverage.covered_keys,
            inflight=media_key in coverage.inflight_keys, inventory_complete=inventory_complete,
            inventory_reason=inventory_reason, unknown_summary="TMDB 未提供上映日期，本次未搜索资源站",
        )
        if coverage.review_request_ids:
            facts["review_request_ids"] = coverage.review_request_ids
            if facts["status"] == "satisfied":
                facts.update(status="inconclusive", summary=coverage.review_summary())
        missing_count = facts["missing_count"]
        search = self._empty_preview_search("not_run")
        if missing_count:
            search = await self._preview_search_movie(
                row,
                detail,
                limit_per_media=limit_per_media,
            )
        resources = self._preview_resource_items(search)
        return {
            "subscription_number": int(row["id"]),
            "title": str(row["title"]),
            "media_type": "movie",
            "enabled": True,
            **facts,
            "missing": ([{"label": "电影"}] if missing_count else []),
            "inventory_complete": inventory_complete,
            "inventory_reason": inventory_reason,
            "sources": self._public_sources(sources),
            "resource_search": search,
            "delivery": self._preview_delivery(
                row,
                missing_count=missing_count,
                resources=resources,
                search_status=str(search.get("status") or ""),
            ),
            "checked_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    async def _check_movie(
        self, row: Any, *, cancel_event: threading.Event | None = None,
        identity_batch: MediaIdentityBatch | None = None,
        automatic: _AutomaticDownloadCheck | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any], list[_ExpectedMedia]]:
        tmdb_id = str(row["tmdb_id"])
        revision = int(row["revision"] or 1)
        try:
            detail = await asyncio.to_thread(_tmdb_detail, tmdb_id, "movie")
            self._ensure_active_check(int(row["id"]), revision, cancel_event)
        except ProviderNotConfigured as exc:
            raise MediaSubscriptionError("请先配置 TMDB API Key", status_code=503, code="not_configured") from exc
        except ProviderError as exc:
            raise MediaSubscriptionError(exc.safe_message, status_code=exc.status_code, code=exc.code) from exc
        if automatic is not None:
            automatic.require_current_profiles()
        sources = await asyncio.to_thread(
            inspect_media_identity_sources, tmdb_id, "movie", identity_batch=identity_batch,
        )
        self._ensure_active_check(int(row["id"]), revision, cancel_event)
        if automatic is not None:
            automatic.require_current_profiles()
        key = build_media_key(tmdb_id, "movie")
        local_keys = self._movie_local_keys(tmdb_id, sources)
        await self._sync_admissions(row, local_keys)
        coverage = _subscription_download_coverage(row, {key}, local_keys)

        def summarize(fresh_sources: list[dict[str, Any]], fresh_keys: set[str]) -> dict[str, Any]:
            complete, reason = self._inventory_complete(fresh_sources, identity=True)
            facts = _movie_facts(
                detail.get("release_date"), present=key in fresh_keys, covered=key in coverage.covered_keys,
                inflight=key in coverage.inflight_keys, inventory_complete=complete,
                inventory_reason=reason, unknown_summary="TMDB 未提供上映日期，已停止自动搜索",
            )
            if coverage.review_request_ids:
                facts["review_request_ids"] = coverage.review_request_ids
                if facts["status"] == "satisfied":
                    facts.update(status="inconclusive", summary=coverage.review_summary())
            return {
                **facts, "missing": [_ExpectedMedia(key).public_dict()] if facts["missing_count"] else [],
                "inventory_complete": complete, "inventory_reason": reason,
                "sources": self._public_sources(fresh_sources),
            }

        if automatic is not None:
            automatic.summarize = summarize
        facts = summarize(sources, local_keys)
        base = {
            "media_type": "movie", "tmdb_id": tmdb_id, "title": str(row["title"]),
            **facts, "candidate_count": 0, "auto_submitted": 0,
            "_confirmed_library_keys": local_keys if facts["inventory_complete"] else (),
        }
        return base, detail, [_ExpectedMedia(key)] if facts["status"] == "missing" else []

    @staticmethod
    def _inventory_complete(sources: list[dict[str, Any]], *, identity: bool = False) -> tuple[bool, str]:
        if not sources:
            return False, "未配置 Jellyfin 或 Emby，无法可靠判断是否已收录"
        statuses = {str(source.get("status") or "unavailable") for source in sources}
        if "unavailable" in statuses:
            return False, "部分媒体服务器不可用，本次未执行资源搜索"
        if not identity and ({"ambiguous", "unmapped"} & statuses):
            return False, "媒体服务器映射不完整，本次未执行资源搜索"
        if any(bool(source.get("truncated")) for source in sources):
            return False, "媒体服务器集数清单被截断，本次未执行资源搜索"
        if not identity and any(source.get("ignored_unknown") for source in sources):
            return False, "媒体服务器存在无法确认季集编号的记录，本次未执行资源搜索"
        if not statuses <= {"ready", "not_found"}:
            return False, "媒体服务器返回了无法确认的状态"
        return True, "媒体服务器审计完整"

    @staticmethod
    def _public_sources(sources: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for source in sources:
            result.append({
                "server_type": str(source.get("server_type") or ""),
                "server_name": str(source.get("server_name") or "媒体服务器"),
                "status": str(source.get("status") or "unavailable"),
                "present": bool(source.get("present")),
                "local_count": len(source.get("episodes") or []),
                "truncated": bool(source.get("truncated")),
                "error": str(source.get("error") or ""),
            })
        return result

    @staticmethod
    def _empty_preview_search(status: str) -> dict[str, Any]:
        return {
            "status": (status or "not_run"),
            "attempted_count": 0,
            "candidate_count": 0,
            "truncated": False,
            "items": [],
        }

    @staticmethod
    def _preview_candidate(item: dict[str, Any]) -> dict[str, Any]:
        quality = item.get("quality") or {}
        return {
            "result_id": str(item.get("result_id") or ""),
            "site_id": str(item.get("site_id") or "")[:32],
            "site_name": str(item.get("site_name") or "")[:80],
            "title": " ".join(str(item.get("title") or "").split())[:300],
            "size_text": str(item.get("size_text") or "")[:32],
            "seeders": item.get("seeders"),
            "published_at": str(item.get("published_at") or "")[:40],
            "download_state": str(item.get("download_state") or "")[:24],
            "download_kinds": [
                kind
                for kind in item.get("download_kinds", [])
                if kind in {"magnet", "torrent"}
            ][:2],
            "relevance_score": item.get("relevance_score"),
            "rank": quality.get("rank"),
            "score": quality.get("score"),
            "confidence": str(quality.get("confidence") or ""),
            "match": str(quality.get("match") or ""),
            "eligible": bool(quality.get("eligible", True)),
            "auto_eligible": bool(item["_auto_eligible"]),
        }

    @staticmethod
    def _preview_resource_items(search: dict[str, Any]) -> list[dict[str, Any]]:
        resources: list[dict[str, Any]] = []
        for entry in search.get("items", []):
            if not isinstance(entry, dict):
                continue
            for candidate in entry.get("candidates", []):
                if isinstance(candidate, dict):
                    resources.append(candidate)
        return resources

    @staticmethod
    def _preview_delivery(
        row: Any,
        *,
        missing_count: int,
        resources: list[dict[str, Any]],
        search_status: str = "",
        scope_pending: bool = False,
    ) -> dict[str, Any]:
        mode = str(row["action"] or MEDIA_SUBSCRIPTION_DEFAULTS["action"])
        target = str(row["download_target"] or MEDIA_SUBSCRIPTION_DEFAULTS["download_target"])
        mode_label = {
            "notify": "仅通知",
            "confirm": "确认后提交",
            "auto": "自动提交",
        }.get(mode, "确认后提交")
        target_label = {
            "qb": "qBittorrent",
            "guangya": "光鸭",
            "both": "qBittorrent + 光鸭",
        }.get(target, "光鸭")

        search_partial = (search_status or "").strip().lower() in _INCOMPLETE_SEARCH
        if missing_count <= 0:
            state = "no_action"
            summary = "所选范围待核验，当前没有可提交的已确认缺集" if scope_pending else "当前不需要提交下载"
        elif not resources and search_partial:
            state = "partial_unavailable"
            summary = "已确认缺失，但资源站核对未完整完成，暂不能判定没有候选"
        elif not resources:
            state = "no_candidate"
            summary = "已确认缺失，但本次没有可提交候选"
        elif mode == "notify":
            state = "notify_only"
            summary = f"当前策略只通知，不会自动推送到{target_label}"
        elif mode == "confirm":
            state = "confirmation_required"
            summary = f"找到候选；提交到{target_label}前需要确认"
        elif any(candidate.get("auto_eligible") for candidate in resources):
            state = "auto_eligible"
            summary = f"存在满足自动准入条件的候选；实时查询本身不会推送到{target_label}"
        else:
            state = "review_required"
            summary = f"找到候选，需核对作品身份或发布规格后再提交到{target_label}"
        return {
            "mode": mode,
            "mode_label": mode_label,
            "target": target,
            "target_label": target_label,
            "state": state,
            "summary": summary,
            "partial": search_partial,
        }

    async def _search_resources(
        self, row: Any, service: IndexerService, request: IndexerMediaSearchRequest, *, sites: list[str] | None,
        revision: int | None = None, cancel_event=None,
    ) -> AggregatedIndexerResult | None:
        """统一检索与诊断；库存状态和候选投影仍由调用方决定。"""
        failure = None
        phase = "site_selection"
        try:
            if sites == []:
                raise MediaSubscriptionError(
                    "所选资源站均不可用，请编辑订阅并选择已启用的站点",
                    status_code=409, code="sites_unavailable",
                )
            phase = "search"
            aggregated = await run_indexer_awaitable(service.search_media(request, sites))
            if revision is not None:
                phase = "check_validity"
                self._ensure_active_check(int(row["id"]), revision, cancel_event)
        except (Exception, asyncio.CancelledError) as exc:
            failure, aggregated = exc, None
        propagate = isinstance(failure, asyncio.CancelledError) or (
            revision is not None and isinstance(failure, MediaSubscriptionError)
        )
        active_check = _ACTIVE_CHECK.get()
        event = {
            "event": "media_subscription.search", "subscription_id": row["id"],
            "run_id": active_check.run_id if active_check is not None else None,
            "mode": "check" if revision is not None else "preview",
            "media_type": request.media_type, "season": request.season, "episode": request.episode,
        }
        if failure is not None:
            if isinstance(failure, asyncio.CancelledError):
                outcome = "cancelled"
            elif revision is not None and isinstance(failure, MediaSubscriptionError):
                outcome = "cancelled" if failure.code == "cancelled" else "rejected"
            else:
                outcome = "unavailable"
            event.update(outcome=outcome, error_type=type(failure).__name__, failure_stage=phase)
        else:
            # 不记录查询正文、下载URL或服务端错误message；仅记录可关联的站点事实。
            assert aggregated is not None
            errors = [{"site_id": item.site_id, "code": item.code} for item in aggregated.errors]
            outcome = ("unavailable" if errors and not aggregated.sites_succeeded and not aggregated.items
                       else "partial" if aggregated.partial or errors
                       else "success" if aggregated.items
                       else "empty" if aggregated.sites_attempted else "not_run")
            event.update(outcome=outcome, result_count=len(aggregated.items), cached=aggregated.cached,
                         sites_attempted=list(aggregated.sites_attempted), sites_succeeded=list(aggregated.sites_succeeded),
                         source_errors=errors)
        logger.log(logging.WARNING if event["outcome"] in {"unavailable", "partial", "rejected"} else logging.INFO,
                   "media_subscription.search %s", _dumps(event), extra={"media_subscription_search": event})
        if propagate:
            raise failure
        return aggregated

    def _preview_search_item(
        self, aggregated: AggregatedIndexerResult | None, request: IndexerMediaSearchRequest, limit: int,
    ) -> dict[str, Any]:
        scope = _search_scope(aggregated)
        candidates = [] if aggregated is None else [
            self._preview_candidate(item) for item in self._select_candidates(aggregated, request)[:limit]
        ]
        return {
            "status": scope if scope in _INCOMPLETE_SEARCH else ("success" if candidates else "empty"),
            "candidate_count": len(candidates),
            "candidates": candidates,
        }

    async def _preview_search_missing_tv(
        self,
        row: Any,
        detail: dict[str, Any],
        missing: list[_ExpectedMedia],
        *,
        max_search_episodes: int,
        limit_per_media: int,
    ) -> dict[str, Any]:
        service = get_indexer_service()
        sites = _resolve_search_sites(_loads(row["sites_json"], []), detail, service)
        targets = sorted(
            (
                item
                for item in missing
                if item.season is not None and item.episode is not None
            ),
            key=lambda item: ((item.season or 0), int(item.episode or 0)),
        )[:max_search_episodes]
        items: list[dict[str, Any]] = []
        partial = False
        candidate_total = 0
        for target in targets:
            assert target.season is not None and target.episode is not None
            request = _subscription_search_request(row, detail, season=target.season, episode=target.episode)
            aggregated = await self._search_resources(row, service, request, sites=sites)
            item = self._preview_search_item(aggregated, request, limit_per_media)
            candidate_total += item["candidate_count"]
            partial = partial or item["status"] in _INCOMPLETE_SEARCH
            items.append({
                "season": target.season,
                "episode": target.episode,
                "label": f"S{target.season:02d}E{target.episode:02d}",
                **item,
            })
        status = "partial" if partial else ("success" if candidate_total else "empty")
        return {
            "status": status,
            "attempted_count": len(targets),
            "candidate_count": candidate_total,
            "truncated": len(missing) > len(targets),
            "items": items,
        }

    async def _preview_search_movie(
        self,
        row: Any,
        detail: dict[str, Any],
        *,
        limit_per_media: int,
    ) -> dict[str, Any]:
        service = get_indexer_service()
        sites = _resolve_search_sites(_loads(row["sites_json"], []), detail, service)
        request = _subscription_search_request(row, detail)
        aggregated = await self._search_resources(row, service, request, sites=sites)
        if aggregated is None:
            return self._empty_preview_search("unavailable")
        item = self._preview_search_item(aggregated, request, limit_per_media)
        return {
            "status": "partial" if item["status"] in _INCOMPLETE_SEARCH else item["status"],
            "attempted_count": 1,
            "candidate_count": item["candidate_count"],
            "truncated": len(aggregated.items) > item["candidate_count"],
            "items": [{"label": "电影", **item}],
        }

    async def _sync_admissions(self, row: Any, local_keys: set[str]) -> None:
        # 该同步段原先按 admission 逐条开连接查询/更新；仓储现在在一个连接中
        # 完成 LEFT JOIN 与状态归并，并整体卸载出 ASGI event loop。
        await asyncio.to_thread(
            media_subscriptions_repo.reconcile_media_download_admissions,
            int(row["id"]),
            set(local_keys),
            expected_revision=int(row["revision"] or 1),
        )

    @staticmethod
    def _select_candidates(
        aggregated: AggregatedIndexerResult, request: IndexerMediaSearchRequest,
    ) -> list[dict[str, Any]]:
        picked = (rank_subscription_item(item, request) for item in aggregated.items)
        items: list[dict[str, Any]] = [
            {**item.to_public_dict(), "_auto_eligible": subscription_auto_match(item, request)} for item in picked
        ]
        tv = request.episode is not None
        if request.season is not None and request.episode is not None:
            items = rank_episode_search(
                {"items": items}, season=request.season, episode=request.episode,
                mapping_context={"detail": {"name": request.title}},
                absolute_episode_offset=request.absolute_episode_offset,
            )["items"]
        candidates = []
        for item in items:
            quality = item.get("quality") or {}
            relevance = int(item.get("relevance_score") or 0)
            downloadable = item.get("download_state") in {"ready", "resolvable"}
            if not downloadable or (tv and not quality.get("eligible")) or (not tv and relevance < 60):
                continue
            reasons = item.get("match_reasons") or []
            if tv:
                reasons = [*(quality.get("reasons") or []), f"季集匹配：{quality.get('match', 'unknown')}"]
            if not item["_auto_eligible"] and not release_title_matches_media(str(item["title"]), request):
                reasons = [*reasons, "发布名需人工核对作品身份"]
            item["match_reasons"] = reasons
            candidates.append(item)
        candidates.sort(key=lambda item: not item["_auto_eligible"])
        return candidates[:_MAX_CANDIDATES_PER_MEDIA]

    @staticmethod
    def _candidate_expiry() -> str:
        ttl = config.get_int_setting("INDEXER_RESULT_TTL_SECONDS")
        safe_ttl = max(45, ttl - 15)
        return (datetime.now() + timedelta(seconds=safe_ttl)).strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def _movie_local_keys(tmdb_id: str, sources: list[dict[str, Any]]) -> set[str]:
        if any(source.get("present") for source in sources if source.get("status") == "ready"):
            return {build_media_key(tmdb_id, "movie")}
        return set()

    def _read_candidate_inventory(
        self, subscription: Any, automatic: _AutomaticDownloadCheck | None = None,
    ) -> set[str] | None:
        """读取提交流程需要的完整库存。手动提交仍可在无库时继续。"""
        if automatic is not None:
            automatic.require_current_profiles()
            automatic.require_current_target()
        media_type = str(subscription["media_type"] or "").strip().lower()
        tmdb_id = str(subscription["tmdb_id"] or "").strip()
        if media_type == "movie":
            sources = inspect_media_identity_sources(tmdb_id, "movie")
        elif media_type == "tv":
            sources = inspect_series_episode_sources(
                str(subscription["title"] or ""), tmdb_id=tmdb_id, max_episodes=2000,
                include_specials=bool(subscription["include_specials"]),
            )
        else:
            raise MediaSubscriptionError(
                "媒体订阅类型无效", status_code=409, code="unavailable"
            )
        if automatic is not None:
            automatic.require_current_profiles()
            automatic.require_current_target()
        elif not sources:
            return None
        complete, reason = self._inventory_complete(sources, identity=media_type == "movie")
        if not complete:
            raise MediaSubscriptionError(
                reason.replace("，本次未执行资源搜索", "") or "媒体库库存暂时无法确认",
                status_code=503,
                code="inventory_unavailable",
            )
        local_keys = (self._movie_local_keys(tmdb_id, sources) if media_type == "movie"
                      else self._tv_local_keys(tmdb_id, sources))
        if automatic is not None:
            automatic.local_keys = local_keys
            automatic.sources = sources
        return local_keys

    async def _candidate_still_missing(self, subscription: Any, candidate: Any) -> bool:
        """手动选择保留既有的库存复查与无库行为。"""
        media_type = str(subscription["media_type"] or "").strip().lower()
        tmdb_id = str(subscription["tmdb_id"] or "").strip()
        if media_type == "tv":
            try:
                media_key = build_media_key(tmdb_id, "tv", int(candidate["season"]), int(candidate["episode"]))
            except (TypeError, ValueError) as exc:
                raise MediaSubscriptionError(
                    "候选集号无效", status_code=409, code="unavailable"
                ) from exc
        else:
            media_key = build_media_key(tmdb_id, "movie")
        local_keys = await asyncio.to_thread(self._read_candidate_inventory, subscription)
        return local_keys is None or media_key not in local_keys

    async def download_candidate(
        self,
        candidate_id: int,
        target: str = "",
        *,
        require_active_check: bool = False,
        cancel_event: threading.Event | None = None,
        expected_snapshot: dict[str, Any] | None = None,
        check_cancelled: Callable[[], None] = lambda: None,
    ) -> dict[str, Any]:
        check_cancelled()
        row = media_subscriptions_repo.get_media_subscription_candidate(
            candidate_id, refresh_expiry=expected_snapshot is None,
        )
        if row is None:
            if expected_snapshot is not None:
                raise MediaSubscriptionError("候选已变化或过期，请重新预检", status_code=409, code="confirmation_stale")
            raise MediaSubscriptionError("候选资源不存在", status_code=404, code="not_found")
        candidate = dict(row)
        if expected_snapshot is None and candidate["status"] != "available":
            if candidate["status"] == "expired" and candidate["download_state"] == "result_expired":
                raise MediaSubscriptionError(_EXPIRED_RESULT_MESSAGE, status_code=410, code="candidate_expired")
            raise MediaSubscriptionError("候选资源已失效或已提交", status_code=409, code="unavailable")
        subscription_id = int(candidate["subscription_id"])
        subscription = media_subscriptions_repo.get_media_subscription(subscription_id)
        if expected_snapshot is not None:
            frozen = expected_snapshot["candidate"]
            # 已提交时允许回读同一候选的回执，变更版本或候选身份仍须重新预检。
            compared = candidate
            if candidate["status"] == "submitted":
                compared = {**candidate, **{key: frozen[key] for key in ("status", "request_id", "updated_at")}}
            if (subscription is None or int(subscription["revision"] or 1) != expected_snapshot["subscription_revision"]
                    or not subscription["enabled"] or compared != frozen):
                raise MediaSubscriptionError("订阅或候选已变化，请重新预检", status_code=409, code="confirmation_stale")
            if candidate["status"] == "submitted":
                return _submitted_candidate_duplicate(candidate)
        if subscription is None:
            raise MediaSubscriptionError("媒体订阅不存在", status_code=404, code="not_found")
        if not subscription["enabled"]:
            raise MediaSubscriptionError("媒体订阅已暂停", status_code=409, code="paused")
        revision = int(subscription["revision"] or 1)
        active_check = _ACTIVE_CHECK.get() if require_active_check else None
        automatic = active_check.automatic if active_check is not None else None
        normalized_target = _choice(target or subscription["download_target"], DOWNLOAD_TARGETS, MEDIA_SUBSCRIPTION_DEFAULTS["download_target"])
        stop_requested = cancel_event.is_set if cancel_event is not None else lambda: False
        if require_active_check:
            self._ensure_active_check(subscription_id, revision, cancel_event)
        elif stop_requested():
            raise MediaSubscriptionError(
                "应用正在停止，下载提交已取消", status_code=409, code="cancelled"
            )
        if automatic is not None:
            local_keys = await asyncio.to_thread(self._read_candidate_inventory, subscription, automatic)
            self._ensure_active_check(subscription_id, revision, cancel_event)
            still_missing = candidate["media_key"] not in (local_keys or ())
        else:
            still_missing = await self._candidate_still_missing(subscription, candidate)
        check_cancelled()
        if not still_missing:
            media_subscriptions_repo.update_media_subscription_candidate(
                candidate_id, status="expired", expected_candidate=candidate,
            )
            raise MediaSubscriptionError(
                "该媒体已入库，候选已失效",
                status_code=409,
                code="already_present",
            )
        check_run_id = active_check.run_id if active_check is not None else None
        claim: dict[str, str] = {}
        admission_id = media_subscriptions_repo.claim_media_download_admission(
            media_key=str(candidate["media_key"]), tmdb_id=str(subscription["tmdb_id"]),
            media_type=str(subscription["media_type"]), subscription_id=subscription_id,
            candidate_id=candidate_id, season=candidate["season"], episode=candidate["episode"],
            subscription_revision=revision,
            require_active_check=require_active_check,
            automatic_target=normalized_target,
            claim=claim,
            check_run_id=check_run_id,
            expected_candidate=candidate,
        )
        if admission_id == 0:
            raise MediaSubscriptionError(
                "订阅或候选已变化，未提交下载", status_code=409,
                code="confirmation_stale" if expected_snapshot is not None else "cancelled",
            )
        if admission_id is None:
            existing = media_subscriptions_repo.get_active_media_download_request(
                str(candidate["media_key"]), normalized_target,
            )
            if existing is None and require_active_check:
                owners = download_requests_repo.list_media_download_owners(
                    (str(candidate["media_key"]),), normalized_target, source="rss",
                )
                request_id = next((owner["request_id"] for owner in owners if owner["request_id"]), None)
                if request_id:
                    existing = download_requests_repo.get_download_request(request_id)
            return {
                "ok": False, "duplicate": True, "status": "duplicate",
                "error": "该媒体已在下载或入库处理中",
                **({"request_id": existing["id"], "existing_status": existing["status"]} if existing is not None else {}),
            }

        inventory_rejection: MediaSubscriptionError | None = None

        async def begin_submission() -> str:
            nonlocal inventory_rejection
            check_cancelled()
            if automatic is not None and not stop_requested():
                try:
                    local_keys = await asyncio.to_thread(self._read_candidate_inventory, subscription, automatic)
                    if candidate["media_key"] in (local_keys or ()):
                        raise MediaSubscriptionError("该媒体已入库，候选已失效", status_code=409, code="already_present")
                except MediaSubscriptionError as exc:
                    inventory_rejection = exc
                    return str(exc)
                check_cancelled()
            if stop_requested():
                reason = "应用正在停止，下载提交已取消"
                media_subscriptions_repo.update_media_download_admission(
                    admission_id,
                    expected_statuses=("claimed",),
                    status="cancelled",
                    error=reason,
                    completed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                )
                return reason
            if not media_subscriptions_repo.begin_media_download_dispatch(
                admission_id,
                subscription_id=subscription_id,
                subscription_revision=revision,
                require_active_check=require_active_check,
                check_run_id=check_run_id,
                expected_candidate=candidate,
            ):
                return "订阅或候选已变化，未提交下载"
            return ""

        route_options: dict[str, Any] = {}
        if automatic is not None:
            route_options["expected_target_revision"] = automatic.route.revision(claim["target"])
        try:
            result = await run_indexer_awaitable(
                download_indexer_result_public(
                    get_indexer_service(),
                    str(candidate["result_id"]),
                    claim["target"],
                    admission_id=admission_id,
                    before_submit=begin_submission,
                    **route_options,
                )
            )
        except asyncio.CancelledError:
            # resolver 热关闭或调用方取消不属于普通 Exception。仓储 CAS 与请求
            # 原子绑定串行：未绑定则释放并拒绝迟到绑定；已绑定/未知结果仍防重。
            media_subscriptions_repo.fail_unbound_media_download_admission(admission_id, "下载提交已取消")
            raise
        except Exception as exc:
            released = media_subscriptions_repo.fail_unbound_media_download_admission(admission_id, "下载提交异常")
            error = MediaSubscriptionError(
                "下载提交失败", status_code=502, code="download_failed"
            )
            error.execution_started = not released
            raise error from exc
        request_id = int(result.get("request_id") or 0)
        request_row = download_requests_repo.get_download_request(request_id) if request_id else None
        request_status = request_row["status"] if request_row else result.get("status")
        if inventory_rejection is not None and not request_id:
            media_subscriptions_repo.fail_unbound_media_download_admission(
                admission_id, str(inventory_rejection),
                expired_candidate=candidate if inventory_rejection.code == "already_present" else None,
            )
            raise inventory_rejection
        if request_status == "cancelled":
            message = "下载请求已取消，可重新选择候选资源"
            if request_row is None:
                message = str(result.get("error") or message)
            else:
                media_subscriptions_repo.sync_media_download_admission_for_request(request_id)
                if require_active_check and result.get("duplicate"):
                    # 保留当前集的取消意图，巡检可继续处理其他缺集。
                    self._ensure_active_check(subscription_id, revision, cancel_event)
                    return {**result, "existing_status": "cancelled"}
            raise MediaSubscriptionError(
                message, status_code=409,
                code="confirmation_stale" if expected_snapshot is not None and request_row is None else "cancelled",
            )
        manual_review = str(result.get("status") or "") == "manual_review"
        accepted = bool(result.get("ok") or result.get("duplicate") or manual_review)
        if accepted:
            media_subscriptions_repo.update_media_subscription_candidate(
                candidate_id, status="submitted", request_id=request_id or None
            )
        if request_id:
            # 请求在写入前已与准入绑定；只从事务内的当前请求投影，不能回写旧快照。
            media_subscriptions_repo.sync_media_download_admission_for_request(request_id)
        elif accepted:
            media_subscriptions_repo.update_media_download_admission(
                admission_id, expected_statuses=("claimed", "dispatching"),
                status="processing" if manual_review else "submitted",
                error=str(result.get("error") or "")[:500] if manual_review else "",
            )
        if not accepted:
            message = str(result.get("error") or "下载提交失败")[:500]
            if (not request_id and result.get("pre_submission_failure") is True
                    and result.get("code") in {"result_expired", "result_not_found"}):
                media_subscriptions_repo.fail_unbound_media_download_admission(
                    admission_id, message, expired_candidate=candidate,
                )
                raise MediaSubscriptionError(
                    _EXPIRED_RESULT_MESSAGE,
                    status_code=409 if expected_snapshot is not None else 410,
                    code="confirmation_stale" if expected_snapshot is not None else "candidate_expired",
                )
            if request_id and message in {"下载提交失败", "下载处理失败"}:
                dispatch_error = str(request_row["error"] or "").strip() if request_row else ""
                if dispatch_error:
                    message = redact_sensitive_text(dispatch_error)[:500]
            if (expected_snapshot is not None and request_row is not None
                    and result.get("status") == "failed" and result.get("failed")):
                # 原确认需要展示已结算的失败请求，供用户在下载中心处理原单。
                return {**result, "error": message, "execution_started": True}
            released = False
            if not request_id:
                released = media_subscriptions_repo.fail_unbound_media_download_admission(admission_id, message)
                if require_active_check:
                    self._ensure_active_check(subscription_id, revision, cancel_event)
                    if automatic is not None:
                        automatic.require_current_profiles()
                        automatic.require_current_target()
                elif stop_requested():
                    raise MediaSubscriptionError(
                        "应用正在停止，下载提交已取消", status_code=409, code="cancelled"
                    )
            # 返回值没有 request_id 不等于未提交：必须同时有提交前失败证明，
            # 且仓储 CAS 确认未绑定请求并已释放准入，才允许自动选源继续。
            raise MediaSubscriptionError(
                message, status_code=502, code="download_failed",
                can_try_next_candidate=(
                    result.get("pre_submission_failure") is True and not request_id and released
                ),
            )
        return {**result, "candidate_id": candidate_id, "admission_id": admission_id}

    def stats(self) -> dict[str, int]:
        return media_subscriptions_repo.get_media_subscription_stats()


_service = MediaSubscriptionService()


def get_media_subscription_service() -> MediaSubscriptionService:
    return _service
