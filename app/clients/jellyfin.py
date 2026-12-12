"""Jellyfin 客户端（适配 Jellyfin 12）。

使用 API Key 鉴权。看板查询优先采用用户视图、Items/Counts 与活动日志中的
真实播放事件；活动日志不可用时降级到 DatePlayed 用户数据查询。
"""
from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import islice
from typing import Any
from urllib.parse import quote

from requests import HTTPError

from app.clients.base import (
    DashboardData,
    Library,
    MediaItem,
    MediaServerClient,
    close_media_server_client,
    normalize_explicit_media_user_id,
    normalize_playback_progress,
    runtime_ticks_to_minutes,
)
from app.logger import get_logger, log_throttled
from app.modules.media_server_path_mapping import MediaServerPathMapping

logger = get_logger(__name__)


class _PlaybackWindowIncomplete(Exception):
    pass


class JellyfinClient(MediaServerClient):
    display_name = "Jellyfin"
    _REFRESH_SERVER = "jellyfin"
    _RECENT_EXTRA_FIELDS = "SeriesPrimaryImageTag,"
    _LIBRARY_WEB_ROUTES = {
        "tvshows": "tv",
        "movies": "movies",
        "music": "music",
        "books": "books",
        "musicvideos": "musicvideos",
        "homevideos": "homevideos",
        "mixed": "mixed",
    }

    def __init__(
        self,
        url: str,
        token: str,
        timeout: int = 10,
        *,
        path_mappings: tuple[MediaServerPathMapping, ...] = (),
    ):
        super().__init__(url, token, timeout, path_mappings=path_mappings)
        self._cached_user_id = ""

    def _isolated_part(self, method_name: str, user_id: str):
        """在线程中使用独立 Session 读取一个看板分区。"""
        client = JellyfinClient(
            self.url,
            self.token,
            self.timeout,
            path_mappings=self.path_mappings,
        )
        try:
            client._cached_user_id = user_id
            return getattr(client, method_name)()
        finally:
            close_media_server_client(client)

    def get_dashboard(self, *, recent_added: list[MediaItem] | None = None) -> DashboardData:
        """并行读取互不依赖的 Jellyfin 看板分区。"""
        data = DashboardData(server_name=self.display_name)
        try:
            data.server_name, data.server_product, data.server_version = self._server_identity()
            user_id = self._user_id()
            data.online = True
        except Exception as exc:
            data.error = str(exc)
            return data

        parts = {
            "libraries": ("_libraries", []),
            "recent_added": ("_recent_added", []),
            "recent_played": ("_recent_played", []),
            "total_items": ("_total_items", 0),
            "media_counts": ("_media_counts", {}),
            "total_plays": ("_total_plays", 0),
        }
        if recent_added is not None:
            data.recent_added = recent_added
            del parts["recent_added"]
        with ThreadPoolExecutor(max_workers=len(parts), thread_name_prefix="jellyfin-dashboard") as pool:
            futures = {
                name: pool.submit(self._isolated_part, method_name, user_id)
                for name, (method_name, _default) in parts.items()
            }
            failure_types: list[str] = []
            for name, (method_name, default) in parts.items():
                try:
                    result = futures[name].result()
                    if result is None:
                        raise ValueError("媒体服务器未报告该项统计")
                    if name == "media_counts":
                        for key in ("movie_count", "series_count", "episode_count"):
                            count = result.get(key)
                            if count is None:
                                data.partial_errors.append(key)
                            else:
                                setattr(data, key, count)
                    else:
                        setattr(data, name, result)
                except Exception as exc:
                    if name == "media_counts":
                        data.movie_count = 0
                        data.series_count = 0
                        data.episode_count = 0
                    else:
                        setattr(data, name, default)
                    data.partial_errors.append(name)
                    failure_types.append(f"{name}:{type(exc).__name__}")
        if failure_types:
            log_throttled(
                logger,
                logging.WARNING,
                f"dashboard:jellyfin:{','.join(failure_types)}",
                "Jellyfin 看板部分读取失败 parts=%s",
                ",".join(failure_types),
            )
        return data

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f'MediaBrowser Token="{self.token}"',
            "Accept": "application/json",
        }

    def _request(
        self,
        path: str,
        params: dict | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        return super()._request(path, params, timeout=timeout)

    def _server_name(self) -> str:
        return self._server_identity()[0]

    def _server_identity(self) -> tuple[str, str, str]:
        info = self._request("/System/Info/Public")
        return (
            str(info.get("ServerName") or self.display_name),
            str(info.get("ProductName") or "Jellyfin"),
            str(info.get("Version") or info.get("ServerVersion") or ""),
        )

    def _user_id(self, *, deadline_at: float | None = None) -> str:
        if self._cached_user_id:
            return self._cached_user_id
        if deadline_at is None:
            users = self._request("/Users")
        else:
            users = self._request("/Users", timeout=self._remaining_timeout(deadline_at))
        if not users:
            raise RuntimeError("无可用 Jellyfin 用户")
        for user in users:
            if user.get("Policy", {}).get("IsAdministrator"):
                self._cached_user_id = user["Id"]
                return self._cached_user_id
        self._cached_user_id = users[0]["Id"]
        return self._cached_user_id

    def _image_url(self, item_id: str, image_tags: dict | None = None) -> str:
        """仅为 Jellyfin 已声明存在的主图生成代理地址。"""
        if not item_id or not isinstance(image_tags, dict):
            return ""
        image_tag = str(image_tags.get("Primary") or "").strip()
        if not image_tag:
            return ""
        return f"/media-image/jellyfin/{item_id}?tag={quote(image_tag, safe='')}"

    def _web_url(self, item_id: str) -> str:
        return f"{self.url}/web/index.html#!/details?id={item_id}" if item_id else self.url

    def _library_web_url(self, item_id: str, collection_type: str) -> str:
        if not item_id:
            return self.url
        normalized_type = (collection_type or "mixed").strip().lower()
        route = self._LIBRARY_WEB_ROUTES.get(normalized_type)
        if not route:
            return self._web_url(item_id)
        url = f"{self.url}/web/index.html#/{route}?topParentId={item_id}"
        if normalized_type != "homevideos":
            url += f"&collectionType={normalized_type}"
        return url

    def _libraries(self) -> list[Library]:
        user_id = self._user_id()
        libraries: list[Library] = []
        for item in self._library_views(user_id):
            collection_type = item.get("CollectionType", "")
            item_id = item.get("Id", "")
            libraries.append(
                Library(
                    id=item_id,
                    name=item.get("Name", ""),
                    item_type=collection_type or "mixed",
                    count=self._library_count(user_id, item),
                    primary_image=self._image_url(item_id, item.get("ImageTags")),
                    web_url=self._library_web_url(item_id, collection_type),
                )
            )
        return libraries

    @staticmethod
    def _local_datetime(value: object) -> str:
        """把 Jellyfin 的 UTC 时间转换为服务所在时区，供页面直接取日期显示。"""
        text = str(value or "").strip()
        if not text:
            return ""
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return text
            return parsed.astimezone().isoformat(timespec="seconds")
        except (TypeError, ValueError):
            return text

    def _media_item(self, item: dict, *, played: bool = False) -> MediaItem:
        item_id = str(item.get("Id") or "")
        item_type = str(item.get("Type") or "")
        raw_series_id = str(item.get("SeriesId") or "")
        is_episode = item_type.casefold() == "episode"
        series_id = item_id if item_type.casefold() == "series" else raw_series_id
        series_image_tag = str(item.get("SeriesPrimaryImageTag") or "").strip()
        if is_episode and series_id and series_image_tag:
            image_id = series_id
            image_tags = {"Primary": series_image_tag}
        else:
            image_id = item_id
            image_tags = item.get("ImageTags")
        raw_user_data = item.get("UserData")
        user_data = raw_user_data if isinstance(raw_user_data, dict) else {}
        raw_genres = item.get("Genres")
        genres = tuple(
            dict.fromkeys(
                str(value or "").strip()
                for value in (raw_genres if isinstance(raw_genres, list) else [])
                if str(value or "").strip()
            )
        )[:12]
        return MediaItem(
            id=item_id,
            tmdb_id=self._provider_tmdb_id(item.get("ProviderIds")),
            name=item.get("Name", ""),
            type=item.get("Type", ""),
            year=str(item.get("ProductionYear", "") or ""),
            runtime=runtime_ticks_to_minutes(item.get("RunTimeTicks")),
            date_added=item.get("DateCreated", ""),
            primary_image=self._image_url(image_id, image_tags),
            overview=(item.get("Overview") or "")[:160],
            web_url=self._web_url(item_id),
            series_name=item.get("SeriesName", ""),
            series_id=series_id,
            series_web_url=self._web_url(series_id) if series_id else "",
            season_number=item.get("ParentIndexNumber"),
            episode_number=item.get("IndexNumber"),
            last_played=(
                self._local_datetime(user_data.get("LastPlayedDate")) if played else ""
            ),
            progress=(
                100.0
                if bool(user_data.get("Played"))
                else normalize_playback_progress(user_data.get("PlayedPercentage"))
            ),
            genres=genres,
        )

    def _playback_events(self, user_id: str, page_size: int) -> Iterator[tuple[str, str]]:
        """活动日志为全站共享。按需续读至多三页，跨页保留每部作品最新的一次播放。"""
        activity_user = user_id
        if re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", user_id, re.I):
            activity_user = user_id.replace("-", "").lower()
        seen: set[str] = set()
        offset = 0
        for _ in range(3):
            params = {"Limit": page_size}
            if offset:
                params["StartIndex"] = offset
            try:
                data = self._request("/System/ActivityLog/Entries", params=params)
                if not isinstance(data, dict) or not isinstance(data.get("Items"), list):
                    raise ValueError("Jellyfin 活动日志响应格式无效")
            except InterruptedError:
                raise
            except Exception as exc:
                if not offset:
                    raise
                raise _PlaybackWindowIncomplete from exc
            events = (item for item in data["Items"] if isinstance(item, dict)
                      and item.get("UserId") in (user_id, activity_user)
                      and item.get("Type") in ("VideoPlayback", "VideoPlaybackStopped"))
            for event in sorted(events, key=lambda row: str(row.get("Date") or ""), reverse=True):
                item_id = str(event.get("ItemId") or "")
                if item_id and item_id not in seen:
                    seen.add(item_id)
                    yield item_id, str(event.get("Date") or "")
            offset += len(data["Items"])
            if not data["Items"] or offset >= (self._record_count(data) or 0):
                return
        # 全站仍有后续页，但三页内未满足当前用户所需的条数。
        raise _PlaybackWindowIncomplete

    def _recent_played_from_activity(
        self, user_id: str, normalized_limit: int,
    ) -> tuple[list[MediaItem], bool]:
        items: list[MediaItem] = []
        partial = False
        # 活动记录可能属于已移除的条目；按可见详情填满结果，每批最多查询 50 个 ID。
        remaining = self._playback_events(user_id, max(200, normalized_limit * 20))
        batch_size = normalized_limit
        while not partial:
            batch: dict[str, str] = {}
            try:
                for item_id, date in islice(remaining, batch_size):
                    batch[item_id] = date
            except _PlaybackWindowIncomplete:
                partial = True
                logger.debug("[Jellyfin] 活动日志未读完，保留已读取的播放记录")
            if not batch:
                break
            try:
                details = self._request(
                    "/Items",
                    params={
                        "UserId": user_id,
                        "Ids": ",".join(batch),
                        "Fields": (
                            "DateCreated,Overview,SeriesId,SeriesName,IndexNumber,"
                            "ParentIndexNumber,ImageTags,SeriesPrimaryImageTag,"
                            "ProductionYear,Genres,UserData"
                        ),
                        "EnableUserData": "true",
                        "EnableTotalRecordCount": "false",
                    },
                )
                raw_items, _total = self._items_payload(details)
            except InterruptedError:
                raise
            except Exception as exc:
                logger.debug("[Jellyfin] 播放条目详情批次读取失败 type=%s", type(exc).__name__)
                return items, True
            by_id = {str(item.get("Id") or ""): item for item in raw_items}
            for item_id in batch:
                if item_id in by_id:
                    media = self._media_item(by_id[item_id], played=True)
                    media.last_played = self._local_datetime(batch[item_id]) or media.last_played
                    items.append(media)
                    if len(items) == normalized_limit:
                        return items, partial
            batch_size = 50
        return items, partial

    def _recent_played_from_user_data(
        self, user_id: str, normalized_limit: int,
    ) -> list[MediaItem]:
        """旧版 Jellyfin 降级路径：按用户数据中的 DatePlayed 排序。"""
        data = self._request(
            "/Items",
            params={
                "UserId": user_id,
                "Recursive": "true",
                "Limit": max(36, normalized_limit * 3),
                "IncludeItemTypes": "Movie,Episode",
                "MediaTypes": "Video",
                "Fields": (
                    "DateCreated,Overview,SeriesId,SeriesName,IndexNumber,"
                    "ParentIndexNumber,ImageTags,SeriesPrimaryImageTag,"
                    "ProductionYear,Genres,UserData"
                ),
                "SortBy": "DatePlayed",
                "SortOrder": "Descending",
                "EnableUserData": "true",
                "EnableTotalRecordCount": "false",
            },
        )
        raw_items, _total = self._items_payload(data)
        raw_items = sorted(
            (
                item
                for item in raw_items
                if isinstance(item.get("UserData"), dict)
                and str(item["UserData"].get("LastPlayedDate") or "").strip()
            ),
            key=lambda item: str((item.get("UserData") or {}).get("LastPlayedDate") or ""),
            reverse=True,
        )
        items: list[MediaItem] = []
        seen: set[str] = set()
        for raw in raw_items:
            item_id = str(raw.get("Id") or "")
            if not item_id or item_id in seen:
                continue
            seen.add(item_id)
            items.append(self._media_item(raw, played=True))
            if len(items) >= normalized_limit:
                break
        return items

    def recently_played(self, user_id: str, *, limit: int = 12) -> list[MediaItem]:
        return self.recent_playback_window(user_id, limit=limit)[0]

    def recent_playback_window(self, user_id: str, *, limit: int = 12) -> tuple[list[MediaItem], bool]:
        """读取显式用户的真实播放历史；不可用时兼容 DatePlayed 查询。"""
        selected = normalize_explicit_media_user_id(user_id)
        normalized_limit = max(1, min((limit or 12), 50))
        try:
            items, partial = self._recent_played_from_activity(selected, normalized_limit)
        except InterruptedError:
            raise
        except Exception as exc:
            unsupported = (
                isinstance(exc, HTTPError) and exc.response is not None
                and exc.response.status_code in {404, 405, 501}
            )
            logger.debug(
                "[Jellyfin] 活动日志首页不可用，降级 DatePlayed 查询 partial=%s type=%s",
                not unsupported, type(exc).__name__,
            )
            return self._recent_played_from_user_data(selected, normalized_limit), not unsupported
        if partial and not items:
            items = self._recent_played_from_user_data(selected, normalized_limit)
        return items, partial

    def enrich_media_genres(
        self, user_id: str, items: list[MediaItem]
    ) -> list[MediaItem]:
        selected = normalize_explicit_media_user_id(user_id)
        series_ids = tuple(
            dict.fromkeys(
                item.series_id
                for item in items
                if not item.genres and item.series_id
            )
        )
        if not series_ids:
            return items
        try:
            data = self._request(
                "/Items",
                params={
                    "UserId": selected,
                    "Ids": ",".join(series_ids),
                    "Fields": "Genres",
                    "EnableImages": "false",
                    "EnableUserData": "false",
                    "EnableTotalRecordCount": "false",
                },
            )
            raw_items, _total = self._items_payload(data)
            genres_by_id = {
                str(raw.get("Id") or ""): tuple(
                    dict.fromkeys(
                        str(value or "").strip()
                        for value in (
                            raw.get("Genres")
                            if isinstance(raw.get("Genres"), list)
                            else []
                        )
                        if str(value or "").strip()
                    )
                )[:12]
                for raw in raw_items
                if isinstance(raw, dict) and str(raw.get("Id") or "")
            }
            for item in items:
                if not item.genres and item.series_id in genres_by_id:
                    item.genres = genres_by_id[item.series_id]
        except Exception as exc:
            logger.debug(
                "[Jellyfin] 补齐播放历史题材失败 type=%s", type(exc).__name__
            )
        return items

    def _recent_played(self, limit: int = 12) -> list[MediaItem]:
        return self.recently_played(self._user_id(), limit=limit)

    def get_media_counts(self) -> dict[str, int | None]:
        """只读取 Jellyfin 统计接口，避免为一个总数加载整张看板。"""
        return {**self._media_counts(), "total_items": self._total_items()}

    def _media_counts(self) -> dict[str, int | None]:
        data = self._request("/Items/Counts", params={"userId": self._user_id()})
        return {key: self._record_count(data, field) for key, field in (
            ("movie_count", "MovieCount"), ("series_count", "SeriesCount"), ("episode_count", "EpisodeCount"),
        )}

    def _total_plays(self) -> int:
        user_id = self._user_id()
        data = self._request(
            f"/Users/{user_id}/Items/Resume",
            params={"Limit": 0, "MediaTypes": "Video", "EnableImages": "false"},
        )
        return int(data.get("TotalRecordCount", 0) or 0)

    @staticmethod
    def _normalize_path(path: str) -> str:
        return (path or "").replace("\\", "/").rstrip("/").lower()
