"""Bangumi Calendar/Subject 媒体探索 Provider。"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import requests

from app import config as app_config
from app.discovery.models import (
    DiscoveryPage,
    MediaCard,
    ProviderHealth,
    ProviderInvalidResponse,
    ProviderTimeout,
    ProviderUnavailable,
)
from app.discovery.providers.base import (
    DEFAULT_TIMEOUT,
    DiscoveryProvider,
    TimeoutValue,
    map_request_error,
    response_json,
)
from app.logger import get_logger

logger = get_logger(__name__)

_CALENDAR_READ_SECONDS = 35.0
_BANGUMI_IMAGE_HOSTS = {"lain.bgm.tv"}


def _image_key(value: Any) -> str:
    if isinstance(value, dict):
        # 保留原图标识；同源海报入口统一选择显示尺寸，避免使用上游 100/150px 的模糊小图。
        value = value.get("large") or value.get("common") or value.get("medium") or value.get("small")
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or host not in _BANGUMI_IMAGE_HOSTS:
        return ""
    path = parsed.path.lstrip("/")
    if not path or ".." in path.split("/"):
        return ""
    return f"{host}/{path}"


def _score(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("score")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class BangumiProvider(DiscoveryProvider):
    name = "bangumi"

    def __init__(
        self,
        *,
        base_url: str = "https://api.bgm.tv",
        user_agent: str | None = None,
        session: requests.Session | Any | None = None,
        clock: Callable[[], datetime] | None = None,
        timeout: TimeoutValue | None = None,
        page_size: int = 20,
        calendar_ttl_seconds: int | None = None,
        calendar_attempts: int = 2,
        calendar_clock: Callable[[], float] | None = None,
        config: Mapping[str, Any] | None = None,
    ):
        self.base_url = (base_url or "https://api.bgm.tv").rstrip("/")
        configured_agent = (
            str(config.get("BANGUMI_USER_AGENT", "")) if config is not None
            else app_config.get("BANGUMI_USER_AGENT", "")
        )
        self.user_agent = (user_agent or configured_agent or "MediaFlux/1.0").strip()
        self.session = session or requests.Session()
        self.clock = clock or datetime.now
        self.timeout = timeout if timeout is not None else DEFAULT_TIMEOUT
        self.calendar_timeout = timeout if timeout is not None else (DEFAULT_TIMEOUT[0], _CALENDAR_READ_SECONDS)
        self.page_size = max(1, min(page_size, 100))
        configured_ttl = (
            config.get("BANGUMI_CALENDAR_CACHE_TTL_SECONDS") if config is not None
            else app_config.get("BANGUMI_CALENDAR_CACHE_TTL_SECONDS", "")
        )
        try:
            default_ttl = int(str(configured_ttl or "21600"))
        except (TypeError, ValueError):
            default_ttl = 21600
        self.calendar_ttl_seconds = max(
            300, (calendar_ttl_seconds if calendar_ttl_seconds is not None else default_ttl)
        )
        self.calendar_attempts = max(1, min(calendar_attempts, 2))
        self._calendar_clock = calendar_clock or time.monotonic
        self._calendar_lock = threading.Lock()
        self._calendar_cards: tuple[MediaCard, ...] | None = None
        self._calendar_expires_at = 0.0
        self._calendar_is_stale = False
        self._close_call_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._closing = False
        self._closed = False

    def _ensure_open(self) -> None:
        with self._close_lock:
            if self._closed or self._closing:
                raise ProviderUnavailable("Bangumi 数据源已关闭")

    def close(self) -> bool:
        # 不可在持有 _close_lock 时等待 _calendar_lock：周历加载路径会先持有
        # _calendar_lock 再检查关闭状态，反向加锁会在关机与刷新并发时死锁。
        with self._close_call_lock:
            with self._close_lock:
                if self._closed:
                    return True
                self._closing = True
            close = getattr(self.session, "close", None)
            if callable(close):
                try:
                    closed = close()
                except Exception as exc:
                    logger.warning(
                        "关闭 Bangumi Session 失败 type=%s", type(exc).__name__
                    )
                    return False
                if closed is False:
                    return False
            with self._calendar_lock:
                self._calendar_cards = None
                self._calendar_expires_at = 0.0
                self._calendar_is_stale = False
            with self._close_lock:
                self._closed = True
                self._closing = False
            return True

    def _get(self, path: str, *, expected_type: type, timeout: TimeoutValue) -> Any:
        self._ensure_open()
        try:
            response = self.session.get(
                f"{self.base_url}{path}",
                headers={"User-Agent": self.user_agent, "Accept": "application/json"},
                timeout=timeout,
            )
            return response_json(response, expected_type=expected_type)
        except (requests.Timeout, requests.RequestException) as exc:
            raise map_request_error(exc) from exc

    def _parse_calendar(self, calendar: list[Any]) -> tuple[MediaCard, ...]:
        if len(calendar) != 7:
            raise ProviderInvalidResponse("Bangumi 周历响应未覆盖完整七天")
        weekdays: set[int] = set()
        flattened: list[MediaCard] = []
        for group in calendar:
            if not isinstance(group, dict):
                raise ProviderInvalidResponse("Bangumi Calendar 响应结构无效")
            weekday_data = group.get("weekday")
            items = group.get("items")
            if not isinstance(weekday_data, dict) or not isinstance(items, list):
                raise ProviderInvalidResponse("Bangumi Calendar 响应结构无效")
            try:
                upstream_weekday = int(weekday_data["id"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderInvalidResponse("Bangumi weekday 响应无效") from exc
            weekday = 7 if upstream_weekday == 0 else upstream_weekday
            if not 1 <= weekday <= 7 or weekday in weekdays:
                raise ProviderInvalidResponse("Bangumi weekday 响应无效")
            weekdays.add(weekday)
            for raw in items:
                if (not isinstance(raw, dict) or (card := self._card(raw, weekday)) is None
                        or not card.external_id.isascii() or not card.external_id.isdecimal() or not card.title):
                    raise ProviderInvalidResponse("Bangumi 周历节目条目无效")
                flattened.append(card)
        return tuple(flattened)

    def _fetch_calendar(self, started: float) -> tuple[MediaCard, ...]:
        timeout = self.calendar_timeout
        try:
            payload = self._get("/calendar", expected_type=list, timeout=timeout)
        except (ProviderTimeout, ProviderUnavailable) as exc:
            if self.calendar_attempts == 1 or exc.retry_after:
                raise
            # 快速失败可补试一次，慢请求已耗尽读取预算时直接回退。
            connect, read = timeout if isinstance(timeout, tuple) else (timeout, timeout)
            remaining = read - (self._calendar_clock() - started)
            if remaining <= 0:
                raise
            payload = self._get("/calendar", expected_type=list, timeout=(min(connect, remaining), remaining))
        return self._parse_calendar(payload)

    def _calendar(self) -> tuple[tuple[MediaCard, ...], bool]:
        """整周校验、解析成功后才替换快照，所有星期和分页共用。"""
        with self._calendar_lock:
            now = self._calendar_clock()
            if self._calendar_cards is not None and now < self._calendar_expires_at:
                return self._calendar_cards, self._calendar_is_stale

            try:
                cards = self._fetch_calendar(now)
            except (ProviderTimeout, ProviderUnavailable, ProviderInvalidResponse) as exc:
                if self._calendar_cards is None:
                    raise
                self._calendar_is_stale = True
                self._calendar_expires_at = self._calendar_clock() + max(300, exc.retry_after)
                return self._calendar_cards, True

            self._calendar_cards = cards
            self._calendar_is_stale = False
            self._calendar_expires_at = self._calendar_clock() + self.calendar_ttl_seconds
            return cards, False

    def list_items(
        self,
        category: str,
        media_type: str,
        page: int,
        filters: dict[str, Any] | None,
    ) -> DiscoveryPage:
        self._ensure_open()
        category = (category or "").strip().lower()
        if category not in {"weekly", "calendar", "today"}:
            raise ProviderInvalidResponse("不支持的 Bangumi 分类")
        if media_type not in {"tv", "all"}:
            raise ProviderInvalidResponse("Bangumi 仅支持动画条目")
        page = max(1, page)

        selected_weekday: int | None = None
        raw_weekday = (filters or {}).get("weekday")
        if raw_weekday not in (None, ""):
            try:
                selected_weekday = int(raw_weekday)
            except (TypeError, ValueError) as exc:
                raise ProviderInvalidResponse("Bangumi weekday 无效") from exc
            if selected_weekday < 1 or selected_weekday > 7:
                raise ProviderInvalidResponse("Bangumi weekday 无效")
        elif category == "today":
            selected_weekday = self.clock().isoweekday()

        cards, calendar_stale = self._calendar()
        if selected_weekday is not None:
            cards = tuple(card for card in cards if card.weekday == selected_weekday)

        start = (page - 1) * self.page_size
        end = start + self.page_size
        return DiscoveryPage(
            items=cards[start:end],
            cached=calendar_stale,
            stale=calendar_stale,
            page=page,
            has_more=end < len(cards),
            provider=ProviderHealth(
                name=self.name,
                status="degraded" if calendar_stale else "healthy",
                message="使用缓存周历" if calendar_stale else "",
            ),
        )

    def get_detail(self, external_id: str, media_type: str) -> MediaCard:
        if media_type not in {"tv", "all"}:
            raise ProviderInvalidResponse("Bangumi 仅支持动画条目")
        payload = self._get(f"/v0/subjects/{(external_id or '').strip()}", expected_type=dict, timeout=self.timeout)
        card = self._card(payload, None)
        if card is None:
            raise ProviderInvalidResponse("Bangumi 详情响应结构无效")
        return card

    @staticmethod
    def _card(raw: dict[str, Any], weekday: int | None) -> MediaCard | None:
        external_id = str(raw.get("id") or "").strip()
        if not external_id:
            return None
        # 周历使用 air_date，v0 详情使用 date；两者统一成卡片日期。
        release_date = str(raw.get("date") or raw.get("air_date") or "").strip()
        year = release_date[:4] if len(release_date) >= 4 and release_date[:4].isdigit() else ""
        return MediaCard(
            provider="bangumi",
            external_id=external_id,
            media_type="tv",
            title=str(raw.get("name_cn") or raw.get("name") or "").strip(),
            original_title=str(raw.get("name") or "").strip(),
            year=year,
            overview=str(raw.get("summary") or "").strip(),
            poster_key=_image_key(raw.get("images")),
            rating=_score(raw.get("rating")),
            rating_source="bangumi",
            release_date=release_date,
            weekday=weekday,
            bangumi_id=external_id,
        )
