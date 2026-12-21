"""统一订阅中心 API：媒体追更与现有 RSS 订阅聚合。"""
from __future__ import annotations

import asyncio
from typing import Any

import httpx
from fastapi import APIRouter, Body, HTTPException, Query, Request

from app.clients.http import HttpError
from app.discovery.calendar.models import SourceUnavailable
from app.discovery.calendar.poster_http import mikan_poster_key
from app.repositories.subscription_calendar import calendar_poster_episode
from app.repositories import rss as rss_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.repositories import discovery as discovery_repo
from app.discovery.models import ProviderError
from app.discovery.service import get_discovery_service
from app.logger import get_logger
from app.modules.media_subscription_scheduler import get_media_subscription_scheduler
from app.modules.media_subscriptions import (
    MediaSubscriptionError,
    get_media_subscription_service,
)
from app.routes.discovery_image import encode_poster_token, platform_poster_response, poster
from app.web import api_error, api_response, require_api_login
from app.discovery.models import DISCOVERY_PROVIDERS

logger = get_logger(__name__)
router = APIRouter(prefix="/api/subscriptions")
# 收藏属于订阅中心；复用签名海报处理，不受探索页面开关影响。
router.add_api_route("/poster/{provider}/{token}", poster, methods=["GET"])
_ALLOWED_LIST_STATUS = {"", "new", "checking", "satisfied", "missing", "inconclusive", "error", "paused"}
_ALLOWED_MEDIA_TYPES = {"movie", "tv"}
_WATCHLIST_SUBSCRIPTION_FIELDS = {
    "provider", "external_id", "media_type", "title", "year", "tmdb_id",
    "monitor_mode", "seasons", "include_specials", "action", "download_target",
    "sites", "check_interval_minutes", "enabled",
}


def _service_error(exc: MediaSubscriptionError):
    return api_response({"error": str(exc), "code": exc.code}, exc.status_code)


def _wake_scheduler() -> None:
    try:
        get_media_subscription_scheduler().reload()
    except Exception as exc:
        logger.warning("媒体订阅调度器唤醒失败 type=%s", type(exc).__name__)


def _body(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MediaSubscriptionError("请求参数必须是 JSON 对象")
    return value


def _optional_bool(value: str) -> bool | None:
    normalized = (value or "").strip().lower()
    if not normalized:
        return None
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise MediaSubscriptionError("enabled 查询参数无效")


def _watchlist_tmdb_id(row: dict[str, Any], external_id_map: dict[tuple[str, str, str], Any]) -> str:
    provider, external_id, media_type = (str(row.get(key) or "") for key in ("provider", "external_id", "media_type"))
    if provider == "tmdb":
        return external_id
    mapping = external_id_map.get((provider, external_id, media_type))
    return str(mapping["tmdb_id"] or "") if mapping is not None and bool(mapping["confirmed"]) else ""


def _watchlist_row(
    row: dict[str, Any],
    subscription_map: dict[tuple[str, str], dict[str, Any]],
    external_id_map: dict[tuple[str, str, str], Any],
) -> dict[str, Any]:
    provider = str(row.get("provider") or "")
    external_id = str(row.get("external_id") or "")
    media_type = str(row.get("media_type") or "")
    tmdb_id = _watchlist_tmdb_id(row, external_id_map)
    subscription = subscription_map.get((tmdb_id, media_type)) if tmdb_id else None
    poster_key = str(row.get("poster_key") or "")
    poster_url = (
        f"/api/subscriptions/poster/{provider}/{encode_poster_token(provider, poster_key)}"
        if poster_key else ""
    )
    return {
        "provider": provider,
        "external_id": external_id,
        "media_type": media_type,
        "title": str(row.get("title") or ""),
        "year": str(row.get("year") or ""),
        "poster_url": poster_url,
        "created_at": str(row.get("created_at") or ""),
        "subscription": subscription,
    }


@router.get("/stats")
def subscription_stats(request: Request):
    require_api_login(request)
    media = get_media_subscription_service().stats()
    rss = rss_repo.get_rss_stats()
    return api_response({
        **media,
        "watchlist_total": discovery_repo.list_media_watchlist_with_total(1)[1],
        "form_defaults": dict(media_subscriptions_repo.MEDIA_SUBSCRIPTION_DEFAULTS),
        "rss_total": rss.get("subscription_total", 0),
        "rss_active": rss.get("active_subscriptions", 0),
        "rss_pending": rss.get("pending_total", 0),
        "rss_entry_total": rss.get("entry_total", 0),
        "total": media.get("media_total", 0) + rss.get("subscription_total", 0),
    })


@router.get("/calendar")
def subscription_calendar(request: Request, view: str = "week", day: str = "", refresh: bool = False):
    require_api_login(request)
    try:
        payload = request.app.state.subscription_calendar.snapshot(view, day, refresh=refresh)
    except ValueError as exc:
        return api_error(str(exc))
    for series in payload["series"].values():
        provider, key = series.pop("poster_provider"), series.pop("poster_key")
        if not key:
            continue
        try:
            token = encode_poster_token(provider, key)
        except HTTPException:
            continue
        series["poster_url"] = f"/api/subscriptions/poster/{provider}/{token}"
    for event in payload["events"]:
        if entry_id := event.pop("poster_entry_id", None):
            event["poster_url"] = f"/api/subscriptions/calendar/rss/{entry_id}/poster"
    return api_response(payload)


@router.get("/calendar/rss/{entry_id}/poster")
async def calendar_rss_poster(request: Request, entry_id: int):
    require_api_login(request)
    if not 0 < entry_id < 2**63 or request.query_params:
        raise HTTPException(status_code=400, detail="无效的海报请求")
    episode_id = await asyncio.to_thread(calendar_poster_episode, entry_id)
    if not episode_id:
        raise HTTPException(status_code=404, detail="此条目没有可用的海报")
    # 浏览器只加载可见发布的图片。与剧集排期读取分开限并发，避免整月逐条访问。
    async with request.app.state.subscription_calendar.poster_slots:
        try:
            key = await mikan_poster_key(episode_id)
        except (SourceUnavailable, HttpError, httpx.HTTPError, TimeoutError) as exc:
            raise HTTPException(status_code=502, detail="暂时无法读取作品海报") from exc
        if not key:
            raise HTTPException(status_code=404, detail="未找到作品海报")
        return await platform_poster_response("mikan", key)


@router.get("/media")
def list_media_subscriptions(
    request: Request,
    status: str = Query(default=""),
    enabled: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=200),
    before_id: int | None = Query(default=None, ge=1),
    before_updated_at: str | None = Query(default=None, max_length=40),
):
    require_api_login(request)
    try:
        normalized_status = (status or "").strip().lower()
        if normalized_status not in _ALLOWED_LIST_STATUS:
            raise MediaSubscriptionError("status 查询参数无效")
        return api_response(get_media_subscription_service().list_subscriptions(
            status=normalized_status,
            enabled=_optional_bool(enabled),
            limit=limit, before_updated_at=before_updated_at, before_id=before_id,
        ))
    except MediaSubscriptionError as exc:
        return _service_error(exc)


@router.post("/media")
async def create_media_subscription(request: Request, data: Any = Body(default=None)):
    require_api_login(request)
    try:
        result = await get_media_subscription_service().create_subscription(_body(data))
        _wake_scheduler()
        return api_response(result, 201 if result.get("created") else 200)
    except MediaSubscriptionError as exc:
        return _service_error(exc)


@router.get("/media/{subscription_id}")
def get_media_subscription(subscription_id: int, request: Request):
    require_api_login(request)
    try:
        return api_response(get_media_subscription_service().get_subscription(subscription_id))
    except MediaSubscriptionError as exc:
        return _service_error(exc)


@router.put("/media/{subscription_id}")
def update_media_subscription(subscription_id: int, request: Request, data: Any = Body(default=None)):
    require_api_login(request)
    try:
        result = get_media_subscription_service().update_subscription(subscription_id, _body(data))
        _wake_scheduler()
        return api_response(result)
    except MediaSubscriptionError as exc:
        return _service_error(exc)


@router.delete("/media/{subscription_id}")
def delete_media_subscription(subscription_id: int, request: Request):
    require_api_login(request)
    removed = get_media_subscription_service().delete_subscription(subscription_id)
    if not removed:
        return api_error("媒体订阅不存在", 404)
    _wake_scheduler()
    return api_response({"success": True, "removed": True})


@router.post("/media/{subscription_id}/check")
async def check_media_subscription(subscription_id: int, request: Request):
    require_api_login(request)
    try:
        return api_response(await get_media_subscription_service().check_subscription(
            subscription_id,
            trigger="manual",
        ))
    except MediaSubscriptionError as exc:
        return _service_error(exc)


@router.get("/media/{subscription_id}/candidates")
def list_media_candidates(subscription_id: int, request: Request):
    require_api_login(request)
    try:
        return api_response(get_media_subscription_service().list_candidates(subscription_id))
    except MediaSubscriptionError as exc:
        return _service_error(exc)


@router.post("/media/{subscription_id}/download")
async def download_media_candidate(
    subscription_id: int,
    request: Request,
    data: Any = Body(default=None),
):
    require_api_login(request)
    try:
        payload = _body(data)
        unknown = set(payload) - {"candidate_id", "target"}
        if unknown:
            raise MediaSubscriptionError(f"包含不支持的下载参数：{', '.join(sorted(unknown))}")
        candidate_id = int(payload.get("candidate_id") or 0)
        if candidate_id <= 0:
            raise MediaSubscriptionError("candidate_id 无效")
        candidate = media_subscriptions_repo.get_media_subscription_candidate(candidate_id)
        if candidate is None or int(candidate["subscription_id"]) != subscription_id:
            raise MediaSubscriptionError("候选资源不存在", status_code=404, code="not_found")
        result = await get_media_subscription_service().download_candidate(
            candidate_id,
            str(payload.get("target") or ""),
        )
        return api_response(result, 409 if result.get("duplicate") else 200)
    except MediaSubscriptionError as exc:
        return _service_error(exc)
    except (TypeError, ValueError):
        return api_error("candidate_id 无效", 400)


@router.get("/runs")
def list_media_subscription_runs(
    request: Request,
    subscription_id: int | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=300),
):
    require_api_login(request)
    return api_response(get_media_subscription_service().list_runs(
        subscription_id=subscription_id,
        limit=limit,
    ))


@router.delete("/runs")
def clear_media_subscription_runs(request: Request):
    require_api_login(request)
    return api_response({"success": True, **media_subscriptions_repo.clear_media_subscription_runs()})


@router.get("/watchlist")
def list_watchlist(request: Request, limit: int = Query(default=200, ge=1, le=200),
                   before_number: int | None = Query(default=None, ge=1)):
    require_api_login(request)
    page = get_discovery_service().list_watchlist(limit=limit, before_number=before_number)
    rows = page["items"]
    external_id_map = discovery_repo.list_media_external_ids([
        (
            str(row.get("provider") or ""),
            str(row.get("external_id") or ""),
            str(row.get("media_type") or ""),
        )
        for row in rows
        if str(row.get("provider") or "") != "tmdb"
    ])
    subscription_map = get_media_subscription_service().subscriptions_by_identity(
        (_watchlist_tmdb_id(row, external_id_map), str(row.get("media_type") or "")) for row in rows
    )
    return api_response({**page, "items": [
        _watchlist_row(row, subscription_map, external_id_map)
        for row in rows
    ]})


@router.delete("/watchlist/{provider}/{media_type}/{external_id}")
def remove_watchlist(request: Request, provider: str, media_type: str, external_id: str):
    require_api_login(request)
    try:
        removed = get_discovery_service().remove_watchlist(provider, media_type, external_id)
        return api_response({"success": True, "removed": removed})
    except (TypeError, ValueError) as exc:
        return api_error(str(exc), 400)


@router.post("/media/from-watchlist")
async def create_from_watchlist(request: Request, data: Any = Body(default=None)):
    require_api_login(request)
    try:
        payload = _body(data)
        unknown = set(payload) - _WATCHLIST_SUBSCRIPTION_FIELDS
        if unknown:
            raise MediaSubscriptionError(
                f"包含不支持的订阅参数：{', '.join(sorted(unknown))}"
            )
        provider = str(payload.get("provider") or "").strip().lower()
        external_id = str(payload.get("external_id") or "").strip()
        media_type = str(payload.get("media_type") or "").strip().lower()
        if provider not in DISCOVERY_PROVIDERS or media_type not in _ALLOWED_MEDIA_TYPES:
            raise MediaSubscriptionError("收藏媒体身份无效")
        if not external_id or len(external_id) > 128 or any(char.isspace() for char in external_id):
            raise MediaSubscriptionError("收藏媒体 ID 无效")

        watchlist_row = discovery_repo.get_media_watchlist(provider, external_id, media_type)
        watchlist_item = dict(watchlist_row) if watchlist_row is not None else None
        if watchlist_item is None:
            raise MediaSubscriptionError(
                "收藏清单中不存在该媒体", status_code=404, code="not_found"
            )
        title = str(watchlist_item.get("title") or "").strip()[:300]
        year = str(watchlist_item.get("year") or "").strip()[:16]
        if not title:
            raise MediaSubscriptionError("收藏媒体信息不完整")

        confirmed_tmdb_id = str(payload.get("tmdb_id") or "").strip()
        if confirmed_tmdb_id and (
            not confirmed_tmdb_id.isascii()
            or not confirmed_tmdb_id.isdigit()
            or not 1 <= len(confirmed_tmdb_id) <= 10
            or int(confirmed_tmdb_id) <= 0
        ):
            raise MediaSubscriptionError("确认的 TMDB ID 无效")
        try:
            mapping = await get_discovery_service().map_to_tmdb_async(
                provider,
                external_id,
                media_type,
                title,
                year,
                confirmed_tmdb_id=confirmed_tmdb_id,
            )
        except ProviderError as exc:
            return api_response({"error": exc.safe_message, "code": exc.code}, exc.status_code)
        except (TypeError, ValueError) as exc:
            raise MediaSubscriptionError("收藏媒体映射参数无效") from exc
        if not mapping.get("confirmed"):
            return api_response({
                "error": "需要确认 TMDB 媒体后才能创建订阅",
                "code": "mapping_required",
                "candidates": list(mapping.get("candidates") or []),
            }, 409)
        tmdb_id = str(mapping["tmdb_id"])
        expected_mapping_version = None
        if provider != "tmdb":
            current = discovery_repo.get_media_external_id(provider, external_id, media_type)
            if current is not None and current["confirmed"] and current["tmdb_id"] == tmdb_id:
                expected_mapping_version = int(current["version"])
        if ((confirmed_tmdb_id and str(int(confirmed_tmdb_id)) != tmdb_id)
                or (provider != "tmdb" and expected_mapping_version is None)):
            raise MediaSubscriptionError("收藏的 TMDB 映射已变化，请刷新后核对作品",
                                         status_code=409, code="mapping_conflict")
        subscription_fields = {
            key: payload[key]
            for key in (
                "monitor_mode", "seasons", "include_specials", "action",
                "download_target", "sites", "check_interval_minutes", "enabled",
            )
            if key in payload
        }
        result = await get_media_subscription_service().create_subscription({
            **subscription_fields,
            "provider": provider,
            "external_id": external_id,
            "media_type": media_type,
            "tmdb_id": tmdb_id,
        }, identity_confirmed=True, expected_mapping_version=expected_mapping_version)
        _wake_scheduler()
        return api_response(result, 201 if result.get("created") else 200)
    except MediaSubscriptionError as exc:
        return _service_error(exc)
