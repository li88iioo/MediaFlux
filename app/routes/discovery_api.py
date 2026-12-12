"""统一媒体探索 API。"""
from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from itsdangerous import BadSignature, URLSafeSerializer

from app.discovery.calendar.models import SourceUnavailable
from app.discovery.calendar.service import get_calendar_service
from app.discovery.models import MediaCard, ProviderError
from app.discovery.registry import FILTER_QUERY_KEYS
from app.discovery.search import discovery_provider_names, get_discovery_search_service
from app.discovery.service import get_discovery_service
from app.modules.web_secret import WebSecretUnavailable, get_web_secret
from app.repositories import discovery as discovery_repo
from app.repositories.discovery import CalendarWatchlistChanged, WatchlistIdentityChanged
from app.routes.discovery_image import decode_poster_token, encode_poster_token, require_discovery_page_enabled
from app.web import api_error, api_response, require_api_login
from app.discovery.models import DISCOVERY_PROVIDERS


router = APIRouter(prefix="/api/discovery", dependencies=[Depends(require_discovery_page_enabled)])
_BASE_QUERY_KEYS = {"provider", "category", "media_type", "page"}
_MEDIA_TYPES = {"movie", "tv"}
_PROVIDER_MEDIA_TYPES = {
    "tmdb": {"movie", "tv"},
    "douban": {"movie", "tv"},
    "bangumi": {"tv"},
}
_EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_YEAR_RE = re.compile(r"^(?:18|19|20|21)\d{2}$")
_TMDB_ID_RE = re.compile(r"^\d{1,20}$")
_CALENDAR_ID_RE = re.compile(r"[1-9][0-9]{0,19}")
_CALENDAR_PROVIDERS = ("tmdb", "douban")


def _calendar_media_id(raw: dict, provider: str) -> str:
    value = str(raw.get(provider + "_id") or "")
    return value if _CALENDAR_ID_RE.fullmatch(value) else ""


def _calendar_cards(snapshot: dict) -> list[dict]:
    return [card for cards in [*(day["items"] for day in snapshot["days"]), snapshot.get("unscheduled", [])]
            for card in cards if card.get("category") == "animation"]


def _calendar_aliases(cards: list[dict]) -> dict[tuple[str, str], tuple[str, str]]:
    counterparts = defaultdict(set)
    for card in cards:
        tmdb, douban = (_calendar_media_id(card, provider) for provider in _CALENDAR_PROVIDERS)
        if tmdb and douban:
            left, right = ("tmdb", tmdb), ("douban", douban)
            counterparts[left].add(right)
            counterparts[right].add(left)
    return {identity: alias for identity, candidates in counterparts.items() if len(candidates) == 1
            for alias in candidates if len(counterparts[alias]) == 1}


def _calendar_watchlist_alias(card_id: str, provider: str, external_id: str, media_type: str) -> tuple[str, str] | None:
    if media_type != "tv" or provider not in _CALENDAR_PROVIDERS or not _CALENDAR_ID_RE.fullmatch(external_id):
        raise ValueError("日历收藏身份无效")
    try:
        snapshot = get_calendar_service().get_week(cache_only=True)
    except SourceUnavailable as exc:
        raise HTTPException(status_code=503, detail="日历暂不可用，请重新加载") from exc
    cards = _calendar_cards(snapshot)
    if not any(raw.get("stable_id") == card_id and _calendar_media_id(raw, provider) == external_id for raw in cards):
        raise HTTPException(status_code=409, detail="日历资料已更新，请重新加载")
    return _calendar_aliases(cards).get((provider, external_id))


def _calendar_watchlist_serializer() -> URLSafeSerializer:
    try:
        return URLSafeSerializer(get_web_secret(), salt="mediaflux-calendar-watchlist-v1")
    except WebSecretUnavailable as exc:
        raise HTTPException(status_code=503, detail="日历收藏暂不可用") from exc


def _provider_error(exc: ProviderError):
    response = api_response({"error": exc.safe_message, "code": exc.code, "retry_after": exc.retry_after}, exc.status_code)
    if exc.retry_after:
        response.headers["Retry-After"] = str(exc.retry_after)
    return response


def _watchlist_identity_changed(exc: WatchlistIdentityChanged):
    return api_response({"error": str(exc), "code": "watchlist_identity_changed", "current": exc.current}, 409)


def _scalar(data: dict[str, Any], key: str, *, required: bool = False, max_length: int = 300) -> str:
    value = data.get(key)
    if value is None:
        value = ""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError(f"{key} 必须是标量")
    value = str(value).strip()
    if required and not value:
        raise ValueError(f"{key} 不能为空")
    if len(value) > max_length:
        raise ValueError(f"{key} 过长")
    return value


def _identity(provider: str, media_type: str, external_id: str) -> tuple[str, str, str]:
    provider = (provider or "").strip().lower()
    media_type = (media_type or "").strip().lower()
    external_id = (external_id or "").strip()
    if provider not in DISCOVERY_PROVIDERS:
        raise ValueError("不支持的数据源")
    if media_type not in _MEDIA_TYPES:
        raise ValueError("媒体类型无效")
    if media_type not in _PROVIDER_MEDIA_TYPES[provider]:
        raise ValueError("数据源与媒体类型组合无效")
    if not _EXTERNAL_ID_RE.fullmatch(external_id):
        raise ValueError("来源 ID 无效")
    if provider in {"tmdb", "bangumi"} and not _TMDB_ID_RE.fullmatch(external_id):
        raise ValueError("来源 ID 无效")
    return provider, media_type, external_id


def _year(value: str) -> str:
    if value and not _YEAR_RE.fullmatch(value):
        raise ValueError("年份无效")
    return value


def _card_payload(card: MediaCard) -> dict[str, Any]:
    payload = card.to_dict()
    poster_key = str(payload.pop("poster_key", "") or "")
    payload.pop("backdrop_key", None)
    payload["poster_url"] = (
        f"/discovery-poster/{card.provider}/{encode_poster_token(card.provider, poster_key)}"
        if poster_key else ""
    )
    return payload


def _page_payload(page) -> dict[str, Any]:
    payload = page.to_dict()
    payload["items"] = [_card_payload(item) for item in page.items]
    return payload


def _watchlist_payload(row: dict[str, Any]) -> dict[str, Any]:
    card = MediaCard(
        provider=str(row.get("provider") or ""), external_id=str(row.get("external_id") or ""),
        media_type=str(row.get("media_type") or ""), title=str(row.get("title") or ""),
        year=str(row.get("year") or ""), poster_key=str(row.get("poster_key") or ""),
        state="watchlisted",
    )
    return _card_payload(card)


@router.get("/sections")
def sections(request: Request):
    require_api_login(request)
    return api_response(get_discovery_service().list_sections())


@router.get("/search")
def search(
    request: Request,
    q: str = Query(default=""),
    page: str = Query(default="1"),
    providers: str = Query(default=""),
):
    require_api_login(request)
    unknown = set(request.query_params.keys()) - {"q", "page", "providers"}
    if unknown:
        return api_error(f"未知查询参数: {', '.join(sorted(unknown))}", 400)
    if len(providers) > 64:
        return api_error("providers 参数过长", 400)
    try:
        page_number = int(page)
        selected = [value.strip().lower() for value in providers.split(",") if value.strip()] or None
        result = get_discovery_search_service().search(q, page_number, discovery_provider_names(selected))
    except ValueError as exc:
        return api_error(str(exc), 400)
    payload = {
        "query": result.query,
        "page": result.page,
        "items": [_card_payload(card) for card in result.projected_items()],
        "has_more": result.has_more,
        "providers_attempted": list(result.providers_attempted),
        "providers_succeeded": list(result.providers_succeeded),
        "errors": list(result.errors),
    }
    return api_response(payload)


@router.get("/items")
def items(
    request: Request,
    provider: str = Query(default=""), category: str = Query(default=""),
    media_type: str = Query(default=""), page: str = Query(default="1"),
):
    require_api_login(request)
    unknown = set(request.query_params.keys()) - _BASE_QUERY_KEYS - FILTER_QUERY_KEYS
    if unknown:
        return api_error(f"包含不支持的查询参数: {', '.join(sorted(unknown))}", 400)
    if any(len(value) > limit for value, limit in ((provider, 32), (category, 64), (media_type, 16))):
        return api_error("查询参数过长", 400)
    try:
        page_number = int(page)
    except (TypeError, ValueError):
        return api_error("页码无效", 400)
    filters = {key: value for key in FILTER_QUERY_KEYS if (value := request.query_params.get(key)) not in (None, "")}
    try:
        discovery_provider_names([provider])
        result = get_discovery_service().list_items(provider, category, media_type, page_number, filters)
        return api_response(_page_payload(result))
    except ProviderError as exc:
        return _provider_error(exc)
    except (TypeError, ValueError) as exc:
        return api_error(str(exc), 400)


@router.get("/filters/{provider}/{media_type}")
def filters(request: Request, provider: str, media_type: str):
    require_api_login(request)
    try:
        return api_response(get_discovery_service().list_filters(provider, media_type))
    except ValueError as exc:
        return api_error(str(exc), 400)


@router.get("/detail/{provider}/{media_type}/{external_id}")
def detail(request: Request, provider: str, media_type: str, external_id: str):
    require_api_login(request)
    try:
        provider, media_type, external_id = _identity(provider, media_type, external_id)
        discovery_provider_names([provider])
        card = get_discovery_service().get_detail(provider, media_type, external_id)
        if card is None:
            return api_error("未找到媒体详情", 404)
        return api_response(_card_payload(card))
    except ProviderError as exc:
        return _provider_error(exc)
    except (TypeError, ValueError) as exc:
        return api_error(str(exc), 400)


@router.post("/map")
async def map_media(request: Request, data: Any = Body(default=None)):
    require_api_login(request)
    if not isinstance(data, dict):
        return api_error("映射参数必须是 JSON 对象", 400)
    allowed = {"provider", "external_id", "media_type", "title", "year", "tmdb_id", "tmdb_title", "tmdb_year"}
    unknown = set(data) - allowed
    if unknown:
        return api_error(f"包含不支持的映射参数: {', '.join(sorted(unknown))}", 400)
    try:
        provider, media_type, external_id = _identity(
            _scalar(data, "provider", required=True, max_length=32),
            _scalar(data, "media_type", required=True, max_length=16),
            _scalar(data, "external_id", required=True, max_length=128),
        )
        title = _scalar(data, "title", required=True, max_length=300)
        year = _year(_scalar(data, "year", max_length=4))
        tmdb_id = _scalar(data, "tmdb_id", max_length=20)
        if tmdb_id and not _TMDB_ID_RE.fullmatch(tmdb_id):
            raise ValueError("TMDB ID 无效")
        _scalar(data, "tmdb_title", max_length=300)
        _year(_scalar(data, "tmdb_year", max_length=4))
        result = await get_discovery_service().map_to_tmdb_async(
            provider,
            external_id,
            media_type,
            title,
            year,
            confirmed_tmdb_id=tmdb_id,
        )
        return api_response(result)
    except ProviderError as exc:
        return _provider_error(exc)
    except (TypeError, ValueError) as exc:
        return api_error(str(exc), 400)


@router.get("/watchlist")
def watchlist(request: Request, limit: int = Query(default=200, ge=1, le=200),
              before_number: int | None = Query(default=None, ge=1)):
    require_api_login(request)
    try:
        page = get_discovery_service().list_watchlist(limit=limit, before_number=before_number)
        return api_response({**page, "items": [_watchlist_payload(row) for row in page["items"]]})
    except (TypeError, ValueError) as exc:
        return api_error(str(exc), 500)


@router.post("/watchlist")
def add_watchlist(request: Request, data: Any = Body(default=None)):
    require_api_login(request)
    if not isinstance(data, dict):
        return api_error("收藏参数必须是 JSON 对象", 400)
    allowed = {"provider", "external_id", "media_type", "title", "year", "poster_token", "calendar_id"}
    unknown = set(data) - allowed
    if unknown:
        return api_error(f"包含不支持的收藏参数: {', '.join(sorted(unknown))}", 400)
    try:
        provider, media_type, external_id = _identity(
            _scalar(data, "provider", required=True, max_length=32),
            _scalar(data, "media_type", required=True, max_length=16),
            _scalar(data, "external_id", required=True, max_length=128),
        )
        poster_token = _scalar(data, "poster_token", max_length=2048)
        poster_key = decode_poster_token(provider, poster_token) if poster_token else ""
        card = MediaCard(
            provider=provider, external_id=external_id, media_type=media_type,
            title=_scalar(data, "title", required=True, max_length=300),
            year=_year(_scalar(data, "year", max_length=4)), poster_key=poster_key,
        )
        calendar_id = _scalar(data, "calendar_id", max_length=150)
        response: dict[str, Any] = {"success": True, "stable_id": card.stable_id}
        if calendar_id:
            serializer = _calendar_watchlist_serializer()
            number = discovery_repo.add_media_watchlist(
                provider, external_id, media_type, card.title, card.year, card.poster_key,
                calendar_alias=lambda: _calendar_watchlist_alias(calendar_id, provider, external_id, media_type),
            )
            response["delete_token"] = serializer.dumps([card.stable_id, number])
        else:
            get_discovery_service().add_watchlist(card)
        return api_response(response)
    except WatchlistIdentityChanged as exc:
        return _watchlist_identity_changed(exc)
    except CalendarWatchlistChanged as exc:
        return api_error(str(exc), 409)
    except (TypeError, ValueError) as exc:
        return api_error(str(exc), 400)
    except HTTPException as exc:
        return api_error((exc.detail or "poster token invalid"), exc.status_code)


@router.delete("/watchlist/{provider}/{media_type}/{external_id}")
def remove_watchlist(request: Request, provider: str, media_type: str, external_id: str,
                     calendar_token: str = Query(default="", max_length=512)):
    require_api_login(request)
    try:
        provider, media_type, external_id = _identity(provider, media_type, external_id)
        if calendar_token:
            key, number = _calendar_watchlist_serializer().loads(calendar_token)
            if media_type != "tv" or key != f"{provider}:tv:{external_id}" or type(number) is not int:
                raise ValueError("日历收藏凭据与目标不一致")
            removed = discovery_repo.delete_calendar_watchlist(number)
        else:
            removed = get_discovery_service().remove_watchlist(provider, media_type, external_id)
        return api_response({"success": True, "removed": removed})
    except WatchlistIdentityChanged as exc:
        return _watchlist_identity_changed(exc)
    except (TypeError, ValueError) as exc:
        return api_error(str(exc), 400)
    except BadSignature:
        return api_error("日历收藏凭据无效", 400)


def _calendar_payload(snapshot: dict[str, Any]) -> dict[str, Any]:
    profile_providers = discovery_provider_names() or DISCOVERY_PROVIDERS
    all_cards = _calendar_cards(snapshot)
    aliases = _calendar_aliases(all_cards)
    identities = {(provider, external_id, "tv") for raw in all_cards for provider in _CALENDAR_PROVIDERS
                  if (external_id := _calendar_media_id(raw, provider))}
    watched = discovery_repo.list_media_watchlist_ids(list(identities))
    serializer = _calendar_watchlist_serializer() if watched else None

    def card_payload(raw):
        card = dict(raw)
        platform_key = card.pop("platform_poster_key", "")
        primary = card.pop("poster_provider", "") or "tmdb"
        primary_key = str(card.pop("poster_key", "") or "")
        keys = {provider: str(card.pop(provider + "_poster_key", "") or "") for provider in ("tmdb", "douban")}
        if primary in keys and not keys[primary]:
            keys[primary] = primary_key
        tokens = {}
        for provider, key in keys.items():
            if not key:
                continue
            if provider == "tmdb" and not re.fullmatch(r"[A-Za-z0-9_-]+\.(?:jpg|png|webp)", key):
                continue
            try:
                tokens[provider] = encode_poster_token(provider, key)
            except HTTPException as exc:
                if exc.status_code != 400:
                    raise
        order = [primary] if primary in tokens else []
        order += [provider for provider in ("tmdb", "douban") if provider in tokens and provider not in order]
        card["poster_urls"] = [f"/discovery-poster/{provider}/{tokens[provider]}" for provider in order]
        card["poster_url"] = card["poster_urls"][0] if card["poster_urls"] else ""
        card["poster_provider"] = order[0] if order else ""
        # 平台原图独立签名、最后兜底；不进入元资料 tokens，也不生成收藏身份。
        source = card.get("source")
        if isinstance(source, str) and source in {"tencent", "iqiyi", "youku"} and platform_key:
            try:
                token = encode_poster_token("calendar-" + source, platform_key)
            except HTTPException as exc:
                if exc.status_code != 400:
                    raise
            else:
                url = f"/discovery-calendar-poster/{source}/{token}"
                card["poster_urls"].append(url)
                if not card["poster_url"]:
                    card["poster_url"] = url
                    card["poster_provider"] = "calendar-" + source
        for provider in _CALENDAR_PROVIDERS:
            card[provider + "_id"] = _calendar_media_id(card, provider)
        provider, external_id = next(((provider, card[provider + "_id"]) for provider in _CALENDAR_PROVIDERS
                                      if card[provider + "_id"]), ("", ""))
        card["detail_url"] = (
            f"/discovery?detail_provider={provider}&detail_type=tv&detail_id={external_id}"
            if provider in profile_providers else ""
        )
        # 收藏身份不随海报 CDN 回退变化；跨 provider 的图片 token 绝不冒充身份源。
        watchlist = None
        if provider:
            alias_provider, alias_id = aliases.get((provider, external_id), ("", ""))
            key = f"{provider}:tv:{external_id}"
            alias_key = f"{alias_provider}:tv:{alias_id}"
            exact = watched.get(key)
            alternate = watched.get(alias_key)
            number = exact or alternate
            # 同一作品没有独立收藏记录时，共享 TMDB 键。两条并存则仍各自操作。
            sync_key = alias_key if alias_provider == "tmdb" and not (exact and alternate) else key
            watchlist = {"provider": provider, "external_id": external_id, "media_type": "tv",
                         "poster_token": tokens.get(provider, ""), "in_watchlist": number is not None,
                         "sync_key": sync_key}
            if serializer is not None and number is not None:
                watchlist["delete_token"] = serializer.dumps([key, number])
        card["watchlist"] = watchlist
        return card
    return {
        **snapshot,
        # Web 继续轮询可选补全，手动刷新按钮只跟踪平台采集的状态。
        "platform_refreshing": snapshot["refreshing"],
        "refreshing": snapshot["refreshing"] or snapshot.get("metadata_pending", False),
        "days": [{**day, "items": [card_payload(card) for card in day["items"]
                                  if card.get("category") == "animation"]} for day in snapshot["days"]],
        "unscheduled": [card_payload(card) for card in snapshot.get("unscheduled", [])
                        if card.get("category") == "animation"],
        "items_count": len({card["stable_id"] for day in snapshot["days"] for card in day["items"]
                            if card.get("category") == "animation"}),
    }


@router.get("/calendar")
def free_calendar(request: Request):
    require_api_login(request)
    if request.query_params:
        return api_error("追漫日历仅返回本周动漫排期，不接受额外查询参数", 400)
    try:
        return api_response(_calendar_payload(get_calendar_service().get_week()))
    except SourceUnavailable:
        return api_error("日历服务暂不可用，请稍后重试", 503)


@router.post("/calendar/refresh")
def refresh_free_calendar(request: Request, data: Any = Body(default=None)):
    require_api_login(request)
    if request.query_params or (data is not None and data != {}):
        return api_error("刷新日历不接受自定义来源或地址", 400)
    try:
        return api_response(_calendar_payload(get_calendar_service().get_week(force=True)))
    except SourceUnavailable:
        return api_error("日历服务暂不可用，请稍后重试", 503)
