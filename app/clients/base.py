"""媒体服务器客户端基类。

统一抽象 Emby / Jellyfin 的看板数据获取，屏蔽两者 API 差异。
子类实现 _request 及鉴权细节。
"""
from __future__ import annotations

import heapq
import logging
import math
import os
import re
import threading
import time
import unicodedata
from itertools import islice
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Optional
from urllib.parse import urlsplit

import requests

from app.logger import get_logger, log_throttled
from app.modules.local_path_mapping import normalized_path_parts
from app.modules.media_server_path_mapping import (
    MediaServerPathMapping,
    apply_media_server_path_mapping,
    match_media_server_libraries,
    media_server_path_is_within,
    media_server_path_key,
    normalize_media_server_path,
)

logger = get_logger(__name__)

_RUNTIME_TICKS_PER_MINUTE = 600_000_000
_MAX_RUNTIME_MINUTES = 525_600
_MEDIA_ITEM_PAGE_SIZE = 5_000
_MAX_MEDIA_ITEMS_FOR_PRECISE_REFRESH = 100_000
_TV_TYPES = frozenset({"season", "series"})
_LEAF_TYPES = frozenset({"movie", "episode"})
_NON_LIBRARY_VIEWS = frozenset({"playlists", "boxsets", "folders", "livetv"})
_REFRESH_SUBMISSIONS: ContextVar[dict[str, str] | None] = ContextVar("refresh_submissions", default=None)


def _sum_known_counts(counts: Iterable[int | None]) -> int | None:
    total = 0
    for count in counts:
        if count is None:
            return None
        total += count
    return total


def _item_type(item: Mapping[str, Any]) -> str:
    return str(item.get("Type") or "").strip().casefold()


def media_item_missing(item: Mapping[str, Any]) -> bool:
    """只排除服务器明确标记的缺失项，保留远程媒体及未提供位置的记录。"""
    return item.get("IsMissing") is True or item.get("LocationType") == "Virtual"


# 只认字幕与 nfo 为附属文件；其他同名文件可能是新视频，必须交给父目录扫描发现。
_SIDECAR_SUFFIXES = frozenset({"srt", "ass", "ssa", "sub", "idx", "vtt", "sup", "smi", "nfo"})


def _is_sidecar_name(name: str, video_name: str) -> bool:
    """附属文件以视频主名加点开头，例如 E01.zh.srt 归属 E01.strm。"""
    stem = video_name.rpartition(".")[0]
    return bool(
        stem and name.startswith(f"{stem}.")
        and name.rpartition(".")[2].casefold() in _SIDECAR_SUFFIXES
    )


class MediaLibraryEnumerationTooLarge(RuntimeError):
    """媒体库过大，无法安全枚举单条 Item；调用方应优先收敛到物理根。"""


class MediaIdentityBatch:
    """一次业务批次的身份索引；不全局缓存，不持有客户端，不用于写前复查。"""

    def __init__(self, *, deadline_at: float | None = None, cancelled: Callable[[], bool] | None = None):
        self.deadline_at = deadline_at
        self.cancelled = cancelled
        self._lock = threading.Lock()
        self._indexes: dict[tuple, tuple[dict[str, list[dict[str, Any]]], bool]] = {}

    def _check_active(self) -> None:
        if self.cancelled and self.cancelled():
            raise InterruptedError("媒体身份核对已停止")
        if self.deadline_at is not None and time.monotonic() >= self.deadline_at:
            raise TimeoutError("媒体身份核对截止时间已到")

    def lookup(self, client: MediaServerClient, params: dict[str, str], tmdb_id: str) -> tuple[list[dict[str, Any]], bool]:
        # URL、凭据、类型和父目录共同限定可见范围，不能跨账号/媒体库复用。
        key = (type(client), client.url, client.token, tuple(sorted(params.items())))
        self._check_active()
        with self._lock:
            self._check_active()
            if key not in self._indexes:
                rows, _, truncated = client._inventory_items(
                    client._user_id(deadline_at=self.deadline_at), params=params,
                    cap=10_000, page_size=500, deadline_at=self.deadline_at, cancelled=self.cancelled,
                )
                self._check_active()
                index: dict[str, list[dict[str, Any]]] = {}
                for row in rows:
                    identity = client._provider_tmdb_id(row.get("ProviderIds"))
                    index.setdefault(identity, []).append(row)
                self._indexes[key] = index, truncated
            index, truncated = self._indexes[key]
            return list(index.get(tmdb_id, [])), truncated


def runtime_ticks_to_minutes(value: Any) -> int:
    """将 MediaBrowser 的 100ns RunTimeTicks 转为四舍五入分钟。"""
    if isinstance(value, bool):
        return 0
    try:
        ticks = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if ticks <= 0 or ticks > _MAX_RUNTIME_MINUTES * _RUNTIME_TICKS_PER_MINUTE:
        return 0
    return max(1, (ticks + _RUNTIME_TICKS_PER_MINUTE // 2) // _RUNTIME_TICKS_PER_MINUTE)


def normalize_explicit_media_user_id(value: Any) -> str:
    """校验可安全嵌入 MediaBrowser 路径段的显式用户标识。"""
    normalized = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", normalized):
        raise ValueError("媒体服务器用户标识无效")
    return normalized


def media_refresh_parameters(
    mode: str,
    replace_images: bool,
    regenerate_trickplay: bool,
    *,
    server: str = "jellyfin",
) -> dict[str, str]:
    """校验刷新选项并生成请求参数，供领域预检与客户端刷新复用。"""
    if mode not in ("scan", "missing", "replace"):
        raise ValueError("刷新 mode 必须为 scan、missing 或 replace")
    if not isinstance(replace_images, bool) or not isinstance(regenerate_trickplay, bool):
        raise ValueError("replace_images 和 regenerate_trickplay 必须为 bool")
    if server not in ("jellyfin", "emby"):
        raise ValueError("刷新 server 必须为 jellyfin 或 emby")
    if server == "emby" and regenerate_trickplay:
        raise ValueError("Emby 不支持 regenerate_trickplay=True")
    if mode == "scan" and (replace_images or regenerate_trickplay):
        raise ValueError("scan 模式不支持 replace_images 或 regenerate_trickplay")

    # scan 与 Jellyfin「扫描新增和更新的文件」一致：新条目补齐元数据和缺失图片，
    # 不覆盖已有图片；imageRefreshMode=None 会让新入库作品永远没有海报。
    params = {
        "metadataRefreshMode": "Default" if mode == "scan" else "FullRefresh",
        "imageRefreshMode": "Default" if mode == "scan" else "FullRefresh",
        "replaceAllMetadata": "true" if mode == "replace" else "false",
        "replaceAllImages": "true" if replace_images else "false",
        "regenerateTrickplay": "true" if regenerate_trickplay else "false",
    }
    if server == "emby":
        del params["regenerateTrickplay"]
        return {
            "Recursive": "true",
            **{key[0].upper() + key[1:]: value for key, value in params.items()},
        }
    return params


def normalize_playback_progress(value: Any) -> float:
    """将 MediaBrowser 播放百分比归一化为有限的 0..100 数值。"""
    if isinstance(value, bool):
        return 0.0
    try:
        progress = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(progress):
        return 0.0
    return round(max(0.0, min(progress, 100.0)), 2)


@dataclass
class Library:
    name: str
    item_type: str
    count: int | None = 0
    primary_image: str = ""
    id: str = ""
    web_url: str = ""


@dataclass
class MediaItem:
    id: str
    name: str
    type: str
    year: str = ""
    runtime: int = 0
    date_added: str = ""
    primary_image: str = ""
    overview: str = ""
    web_url: str = ""
    series_name: str = ""
    series_id: str = ""
    series_web_url: str = ""
    season_number: int | None = None
    episode_number: int | None = None
    last_played: str = ""
    progress: float = 0.0
    genres: tuple[str, ...] = ()
    tmdb_id: str = ""

    @property
    def display_name(self) -> str:
        return self.series_name or self.name

    @property
    def episode_label(self) -> str:
        if self.episode_number is None:
            return ""
        return f"第 {self.episode_number} 集"


@dataclass
class MediaSearchResult:
    """单个服务器的搜索页；未知总数不得用当前页长度补齐。"""

    items: list[MediaItem] = field(default_factory=list)
    total: int | None = None
    has_more: bool | None = None
    offset: int = 0
    limit: int = 12
    next_offset: int | None = None
    count_only: bool = False
    search_by: str = "title"
    media_type: str = "all"
    person_match: str = ""
    total_source: str = "unknown"

    @property
    def included_item_types(self) -> list[str]:
        if self.media_type != "all":
            return [self.media_type]
        return ["movie", "series"] + (["episode"] if self.search_by == "title" else [])

    def metadata(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "returned": len(self.items),
            "has_more": self.has_more,
            "offset": self.offset,
            "limit": self.limit,
            "next_offset": self.next_offset,
            "count_only": self.count_only,
            "search_by": self.search_by,
            "media_type": self.media_type,
            "included_item_types": self.included_item_types,
            "match_basis": {"actor": "actor_metadata", "tmdb": "provider_id"}.get(self.search_by, "title_search"),
            "person_match": self.person_match,
            "total_source": self.total_source,
            "count_scope": "server_records",
        }


@dataclass(frozen=True)
class SeriesCandidate:
    """媒体服务器中的剧集候选；内部 ID 只在服务端调用链中使用。"""

    id: str
    name: str
    year: str = ""
    tmdb_id: str = ""


@dataclass
class SeriesSearchResult:
    candidates: list[SeriesCandidate] = field(default_factory=list)
    total: int = 0
    truncated: bool = False


@dataclass
class SeriesEpisodeInventory:
    episodes: list[tuple[int, int]] = field(default_factory=list)
    total: int = 0
    truncated: bool = False
    ignored_specials: int = 0
    ignored_unknown: int = 0


@dataclass(frozen=True)
class MediaIdentityCandidate:
    """媒体服务器中的电影或剧集身份，用于有界批量存在性核对。"""

    name: str
    year: str = ""
    tmdb_id: str = ""
    media_type: str = "movie"


@dataclass
class MediaIdentityInventory:
    candidates: list[MediaIdentityCandidate] = field(default_factory=list)
    total: int = 0
    truncated: bool = False
    unmapped: int = 0


@dataclass(frozen=True)
class MediaRecommendationCandidate:
    """用于本地片单推荐的有界媒体元数据；内部 ID 不直接公开。"""

    id: str
    name: str
    media_type: str
    year: str = ""
    original_title: str = ""
    overview: str = ""
    genres: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    studios: tuple[str, ...] = ()
    production_locations: tuple[str, ...] = ()
    community_rating: float = 0.0
    critic_rating: float = 0.0
    watched: bool = False
    tmdb_id: str = ""


@dataclass
class MediaRecommendationInventory:
    candidates: list[MediaRecommendationCandidate] = field(default_factory=list)
    total: int = 0
    truncated: bool = False


@dataclass
class DashboardData:
    server_name: str
    server_type: str = ""
    web_url: str = ""
    libraries: list[Library] = field(default_factory=list)
    recent_added: list[MediaItem] = field(default_factory=list)
    recent_played: list[MediaItem] = field(default_factory=list)
    total_items: int = 0
    movie_count: int = 0
    series_count: int = 0
    episode_count: int = 0
    total_plays: int = 0
    online: bool = False
    error: str = ""
    server_product: str = ""
    server_version: str = ""
    partial_errors: list[str] = field(default_factory=list)
    stale: bool = False
    updated_at: str = ""
    refresh_error: str = ""


def _dedupe_texts(values: Iterable[object] | None) -> list[str]:
    return list(dict.fromkeys(
        str(item or "").strip()
        for item in (values or ())
        if str(item or "").strip()
    ))


def close_media_server_client(client: object | None) -> bool:
    """尽力释放短生命周期媒体服务器客户端，不让清理异常覆盖业务结果。"""
    if client is None:
        return True
    close = getattr(client, "close", None)
    if not callable(close):
        return True
    try:
        closed = close()
    except Exception as exc:
        log_throttled(
            logger,
            logging.WARNING,
            f"media-server-close:{type(client).__name__}:{type(exc).__name__}",
            "关闭媒体服务器 HTTP Client 失败 client=%s type=%s",
            type(client).__name__,
            type(exc).__name__,
        )
        return False
    if closed is False:
        log_throttled(
            logger,
            logging.WARNING,
            f"media-server-close-incomplete:{type(client).__name__}",
            "媒体服务器 HTTP Client 未能完成关闭 client=%s",
            type(client).__name__,
        )
        return False
    return True


class MediaServerClient:
    """媒体服务器客户端基类。"""

    display_name = "MediaServer"
    _LIBRARY_TYPES = {
        "tvshows": "Series",
        "movies": "Movie",
        "music": "Audio",
        "musicvideos": "MusicVideo",
        "books": "Book",
        "homevideos": "Video",
    }
    _REFRESH_SERVER = ""
    _RECENT_EXTRA_FIELDS = ""
    _PLAYABLE_ITEM_TYPES = "Movie,Episode,Audio,MusicVideo,Book,Video"

    def __init__(
        self,
        url: str,
        token: str,
        timeout: int = 10,
        *,
        path_mappings: tuple[MediaServerPathMapping, ...] = (),
    ):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.path_mappings = tuple(path_mappings or ())
        self._session = requests.Session()

    def close(self) -> None:
        """显式释放底层连接池；短生命周期探测不得依赖 GC 回收 socket。"""
        self._session.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        close_media_server_client(self)

    # ---- 子类实现 ----
    def _headers(self) -> dict[str, str]:
        raise NotImplementedError

    def _request(
        self,
        path: str,
        params: Optional[dict] = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.url}{path}"
        try:
            resp = self._session.get(
                url,
                headers=self._headers(),
                params=params,
                timeout=self.timeout if timeout is None else timeout,
            )
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as e:
            logger.error("媒体服务器请求失败 server=%s path=%s type=%s", self.display_name, path, type(e).__name__)
            raise

    def list_virtual_folders(self) -> list[dict[str, Any]]:
        """返回可用于整理目标绑定的媒体库目录。"""
        data = self._request("/Library/VirtualFolders")
        return self._normalize_virtual_folders(data)

    @staticmethod
    def _normalize_virtual_folders(data: Any) -> list[dict[str, Any]]:
        """兼容 Jellyfin 裸数组与 Emby QueryResult 两种响应形状。"""
        items, _total = MediaServerClient._items_payload(data)
        folders: list[dict[str, Any]] = []
        for item in items:
            library_id = str(item.get("ItemId") or "").strip()
            name = str(item.get("Name") or "").strip()
            if not library_id or not name:
                continue
            raw_locations = item.get("Locations")
            locations = [
                value.strip() for value in raw_locations
                if isinstance(value, str) and value.strip()
            ] if isinstance(raw_locations, list) else []
            folders.append({
                "id": library_id,
                "name": name,
                "locations": locations,
                "collection_type": str(item.get("CollectionType") or "").strip(),
            })
        return folders

    # ---- 看板数据（统一返回）----
    def get_media_counts(self) -> Mapping[str, int | None]:
        """读取最小媒体计数；未提供的分类计数保持未知。"""
        return {
            "total_items": self._total_items(),
            "movie_count": None,
            "series_count": None,
            "episode_count": None,
        }

    def get_library_media_counts(self, library_id: str) -> dict[str, int | None]:
        """按媒体库读取用户可见的电影、剧集、单集与可播放项数量。"""
        normalized_library_id = (library_id or "").strip()
        if (
            not normalized_library_id
            or len(normalized_library_id) > 256
            or any(ord(char) < 32 for char in normalized_library_id)
        ):
            raise ValueError("媒体库标识无效")

        user_id = self._user_id()
        playable = self._PLAYABLE_ITEM_TYPES.split(",")
        # 电影与单集计数同时计入可播放总数，不重复请求。
        counts = {
            item_type: self._count_items(user_id, item_type, parent_id=normalized_library_id)
            for item_type in dict.fromkeys((*playable, "Series"))
        }
        return {
            "total_items": _sum_known_counts(counts[item_type] for item_type in playable),
            "movie_count": counts["Movie"],
            "series_count": counts["Series"],
            "episode_count": counts["Episode"],
        }

    def get_dashboard(self, *, recent_added: list[MediaItem] | None = None) -> DashboardData:
        """聚合看板数据。任一步失败不影响其余。"""
        data = DashboardData(server_name=self.display_name)
        try:
            data.server_name, data.server_product, data.server_version = self._server_identity()
            data.online = True
        except Exception as e:
            data.error = str(e)
            return data

        parts = (
            ("libraries", self._libraries, []),
            ("recent_added", self._recent_added if recent_added is None else lambda: recent_added, []),
            ("recent_played", self._recent_played, []),
            ("total_items", self._total_items, 0),
            ("total_plays", self._total_plays, 0),
        )
        failure_types: list[str] = []
        for name, func, default in parts:
            try:
                result = func()
                if result is None:
                    raise ValueError("媒体服务器未报告该项统计")
                setattr(data, name, result)
            except Exception as exc:
                setattr(data, name, default)
                data.partial_errors.append(name)
                failure_types.append(f"{name}:{type(exc).__name__}")
        if failure_types:
            log_throttled(
                logger,
                logging.WARNING,
                f"dashboard:{self.display_name}:{','.join(failure_types)}",
                "媒体服务器看板部分读取失败 server=%s parts=%s",
                self.display_name,
                ",".join(failure_types),
            )
        return data

    def _safe(self, func, default):
        try:
            return func()
        except Exception as exc:
            log_throttled(
                logger,
                logging.WARNING,
                f"media-server-safe:{self.display_name}:{func.__name__}:{type(exc).__name__}",
                "媒体服务器数据读取失败 server=%s operation=%s type=%s",
                self.display_name,
                func.__name__,
                type(exc).__name__,
            )
            return default

    # ---- 子类实现的数据方法 ----
    def _server_name(self) -> str:
        raise NotImplementedError

    def _server_identity(self) -> tuple[str, str, str]:
        """返回显示名称、产品名和版本；旧客户端可只实现 _server_name。"""
        return self._server_name(), self.display_name, ""

    def media_web_url(self, item_id: str) -> str:
        """返回媒体服务器自身的条目页面，不附加任何访问凭据。"""
        return self._web_url((item_id or "").strip())

    def _web_url(self, item_id: str) -> str:
        raise NotImplementedError

    def _library_count(self, user_id: str, item: dict) -> int | None:
        """单个分区统计缺失时仍返回其余媒体库。"""
        if not item.get("Id"):
            return None
        params = {"ParentId": item["Id"], "Recursive": "true", "Limit": 0, "EnableImages": "false"}
        include_type = self._LIBRARY_TYPES.get(str(item.get("CollectionType") or "").lower())
        if include_type:
            params["IncludeItemTypes"] = include_type

        def read_count() -> int | None:
            return self._record_count(self._request(f"/Users/{user_id}/Items", params=params))

        return self._safe(read_count, None)

    def _library_views(self, user_id: str) -> list[dict[str, Any]]:
        """看板只展示媒体库分区，排除直播等系统导航入口。"""
        data = self._request(f"/Users/{user_id}/Views")
        items, _ = self._items_payload(data)
        return [
            item
            for item in items
            if str(item.get("CollectionType") or "").strip().lower() not in _NON_LIBRARY_VIEWS
        ]

    def _libraries(self) -> list[Library]:
        raise NotImplementedError

    def recent_media(self, limit: int = 60, *, parent_id: str = "", media_type: str = "all") -> list[MediaItem]:
        """按实际库查询最近入库；episode 按单集 ID 去重，其余类型按作品去重。"""
        return self._recent_added(
            limit=max(1, min((limit or 60), 200)), parent_id=parent_id, media_type=media_type,
        )

    def _media_item(self, item: dict) -> MediaItem:
        """由具体服务器适配其资源字段，不能强行合并不同响应投影。"""
        raise NotImplementedError

    def continue_watching(self, user_id: str, *, limit: int = 12) -> list[MediaItem]:
        """共用 Emby/Jellyfin Resume 合同，条目投影仍由各服务器适配器负责。"""
        selected = normalize_explicit_media_user_id(user_id)
        normalized_limit = max(1, min((limit or 12), 20))
        data = self._request(
            f"/Users/{selected}/Items/Resume",
            params={
                "Limit": normalized_limit,
                "MediaTypes": "Video",
                "Fields": (
                    "DateCreated,Overview,SeriesId,SeriesName,IndexNumber,"
                    "ParentIndexNumber,ImageTags,ProductionYear,RunTimeTicks,Genres,UserData"
                ),
            },
        )
        items, _total = self._items_payload(data)
        return [self._media_item(item) for item in items]

    def recently_played(self, user_id: str, *, limit: int = 12) -> list[MediaItem]:
        """按已经确定的上游用户读取真实播放历史；不得用 Resume 列表代替。"""
        raise NotImplementedError

    def enrich_media_genres(
        self, user_id: str, items: list[MediaItem]
    ) -> list[MediaItem]:
        """尽力补齐播放条目的作品题材；不支持时保留原结果。"""
        del user_id
        return items

    @staticmethod
    def _record_count(data: Any, field: str = "TotalRecordCount", *, minimum: int = 0) -> int | None:
        """只接受服务器明确给出的、与当前页不矛盾的记录总数。"""
        value = data.get(field) if isinstance(data, dict) else None
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            value = int(value)
        if type(value) is not int or value < minimum:
            return None
        return value

    def search_media(
        self,
        query: str,
        limit: int = 12,
        *,
        offset: int = 0,
        search_by: str = "title",
        media_type: str = "all",
        count_only: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> MediaSearchResult:
        """统一标题、演员与明确TMDB身份查询，分页和计数共用同一过滤范围。"""
        if search_by not in ("title", "actor", "tmdb"):
            raise ValueError("search_by 必须是 title、actor 或 tmdb")
        item_types = {"movie": "Movie", "series": "Series", "episode": "Episode"}
        if media_type not in ("all", *item_types):
            raise ValueError("media_type 无效")
        if type(offset) is not int or offset < 0:
            raise ValueError("offset 必须是非负整数")
        if type(count_only) is not bool:
            raise ValueError("count_only 必须是布尔值")
        normalized_limit = max(1, min((limit or 12), 50))
        result = MediaSearchResult(
            offset=offset, limit=normalized_limit, count_only=count_only,
            search_by=search_by, media_type=media_type,
        )
        if search_by == "tmdb":
            if media_type not in {"movie", "series"}:
                raise ValueError("TMDB 身份查询必须指定 movie 或 series")
            rows, truncated = self._tmdb_identity_items(
                query, "movie" if media_type == "movie" else "tv", "", MediaIdentityBatch(cancelled=cancelled),
            )
            if not truncated:
                result.total = len(rows)
                result.total_source = "identity_inventory"
            end = offset + normalized_limit
            result.has_more = True if end < len(rows) else None if truncated else False
            if not count_only:
                result.items = [self._media_item(item) for item in rows[offset:end]]
                if end < len(rows):
                    result.next_offset = end
            return result
        user_id = self._user_id()
        params: dict[str, Any] = {
            "Recursive": "true",
            "StartIndex": offset,
            "Limit": 0 if count_only else normalized_limit,
            "EnableTotalRecordCount": "true",
            "IncludeItemTypes": ",".join(kind.title() for kind in result.included_item_types),
            "Fields": (
                "DateCreated,Overview,SeriesId,SeriesName,IndexNumber,ParentIndexNumber,"
                f"ImageTags,{self._RECENT_EXTRA_FIELDS}ProductionYear,RunTimeTicks,Genres,UserData,ProviderIds"
            ),
            "SortBy": "SortName",
            "SortOrder": "Ascending",
        }
        if search_by == "actor":
            people_data = self._request(
                "/Persons",
                params={
                    "UserId": user_id, "SearchTerm": (query or "").strip(),
                    "PersonTypes": "Actor", "StartIndex": 0, "Limit": 50,
                    "EnableImages": "false", "EnableTotalRecordCount": "true",
                },
            )
            people, _ = self._items_payload(people_data)
            people_total = self._record_count(people_data, minimum=len(people))
            def normalize_name(name: Any) -> str:
                return unicodedata.normalize("NFKC", str(name or "")).strip().casefold()

            exact = [person for person in people if normalize_name(person.get("Name")) == normalize_name(query)]
            if len(exact) > 1:
                result.person_match = "ambiguous"
                return result
            if people_total is None or people_total > len(people):
                result.person_match = "incomplete"
                return result
            if not exact:
                result.person_match = "not_found"
                return result
            person = exact[0]
            if not str(person.get("Id") or "").strip():
                result.person_match = "incomplete"
                return result
            result.person_match = "exact"
            params.update({
                "PersonIds": str(person["Id"]),
                "PersonTypes": "Actor",
            })
        else:
            params["SearchTerm"] = (query or "").strip()
        data = self._request(f"/Users/{user_id}/Items", params=params)
        raw_items, _ = self._items_payload(data)
        page_size = len(data.get("Items", [])) if isinstance(data, dict) else len(data)
        result.total = self._record_count(data, minimum=offset + page_size if page_size else 0)
        if result.total is not None:
            result.total_source = "TotalRecordCount"
            result.has_more = offset + page_size < result.total
        if not count_only:
            result.items = [self._media_item(item) for item in raw_items]
            if page_size and result.has_more is not False:
                result.next_offset = offset + page_size
        return result

    def _user_id(self, *, deadline_at: float | None = None) -> str:
        """返回当前 API 用户 ID；由 Jellyfin / Emby 客户端实现。"""
        raise NotImplementedError

    def _remaining_timeout(self, deadline_at: float | None) -> float | None:
        """将单次请求限制在巡检任务的剩余时间内。"""
        if deadline_at is None:
            return None
        remaining = float(deadline_at) - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("媒体库巡检截止时间已到")
        return min(float(self.timeout), remaining)

    @staticmethod
    def _provider_tmdb_id(provider_ids: Any) -> str:
        """提取可信的数字 TMDB ID，不接受模糊或复合值。"""
        if not isinstance(provider_ids, dict):
            return ""
        raw = next(
            (value for key, value in provider_ids.items() if str(key).casefold() == "tmdb"),
            "",
        )
        value = str(raw or "").strip()
        if not value.isascii() or not value.isdigit() or not 1 <= len(value) <= 10:
            return ""
        normalized = str(int(value))
        return normalized if normalized != "0" else ""

    @staticmethod
    def _items_payload(data: Any) -> tuple[list[dict[str, Any]], int | None]:
        if isinstance(data, list):
            items = [item for item in data if isinstance(item, dict)]
            return items, None
        if not isinstance(data, dict):
            raise ValueError("媒体服务器响应结构无效")
        raw_items = data.get("Items", [])
        if not isinstance(raw_items, list):
            raise ValueError("媒体服务器响应结构无效")
        items = [item for item in raw_items if isinstance(item, dict)]
        return items, MediaServerClient._record_count(data, minimum=len(items))

    def _inventory_items(
        self, user_id: str, *, params: dict[str, Any], cap: int, page_size: int,
        deadline_at: float | None,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[list[dict[str, Any]], int, bool]:
        """统一有界枚举；未知总数靠末页证明完整，触及上限仍是截断。"""
        rows: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        reported_total = 0
        truncated = True
        while len(rows) < cap:
            if cancelled and cancelled():
                raise InterruptedError("媒体库存读取已停止")
            limit = min(page_size, cap - len(rows))
            data = self._request(
                f"/Users/{user_id}/Items",
                params={
                    "Recursive": "true", "SortBy": "SortName", "SortOrder": "Ascending",
                    **params, "StartIndex": len(rows), "Limit": limit,
                    # 盘点实际成员，不继承用户界面的合集折叠设置。
                    "CollapseBoxSetItems": "false",
                },
                timeout=self._remaining_timeout(deadline_at),
            )
            if isinstance(data, dict) and "Items" not in data:
                raise ValueError("媒体服务器分页响应缺少 Items")
            items, total = self._items_payload(data)
            reported_total = max(reported_total, total or 0)
            for item in items:
                item_id = str(item.get("Id") or "").strip()
                if item_id:
                    if item_id in seen_ids:
                        raise ValueError("媒体服务器分页包含重复条目，无法确认清单完整")
                    seen_ids.add(item_id)
            rows.extend(items[:limit])
            raw_items = data if isinstance(data, list) else data["Items"]
            if len(items) != len(raw_items) or len(items) > limit:
                break  # 丢弃了无效条目或超额页，不能据此证明库存缺失。
            if len(items) < limit or (total is not None and len(rows) >= reported_total):
                truncated = reported_total > len(rows)
                break
        # 占位记录也消耗服务端分页偏移和读取预算，读完再从实际库存中排除。
        return [row for row in rows if not media_item_missing(row)], max(reported_total, len(rows)), truncated

    def _tmdb_identity_items(
        self, tmdb_id: str, media_type: str, parent_id: str,
        batch: MediaIdentityBatch | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """从统一库存枚举精确匹配，不依赖服务器未必支持的 ID 等值过滤。"""
        normalized_id = self._provider_tmdb_id({"Tmdb": tmdb_id})
        if not normalized_id:
            raise ValueError("TMDB ID 无效")
        params = {
            "IncludeItemTypes": "Series" if media_type.strip().lower() == "tv" else "Movie",
            "Fields": "ProviderIds,ProductionYear",
            "HasTmdbId": "true",
        }
        if (parent_id or "").strip():
            params["ParentId"] = parent_id.strip()
        return (batch or MediaIdentityBatch()).lookup(self, params, normalized_id)

    def has_tmdb_media(
        self, tmdb_id: str, media_type: str, *, parent_id: str = "",
        identity_batch: MediaIdentityBatch | None = None,
    ) -> bool:
        """按精确身份核对；不完整库存只能证明存在，不能证明缺失。"""
        items, truncated = self._tmdb_identity_items(tmdb_id, media_type, parent_id, identity_batch)
        if not items and truncated:
            raise ValueError("媒体身份清单不完整，无法确认媒体不存在")
        return bool(items)

    def find_series_candidates_by_tmdb(
        self, tmdb_id: str, limit: int = 20, *, parent_id: str = "",
        identity_batch: MediaIdentityBatch | None = None,
    ) -> SeriesSearchResult:
        """按 ProviderIds.Tmdb 精确返回剧集候选，避免标题别名导致漏判。"""
        normalized_limit = max(1, min((limit or 20), 20))
        items, truncated = self._tmdb_identity_items(tmdb_id, "tv", parent_id, identity_batch)
        candidates: list[SeriesCandidate] = []
        for item in items[:normalized_limit]:
            item_id = str(item.get("Id") or "").strip()
            name = str(item.get("Name") or "").strip()
            if not item_id or not name:
                continue
            candidates.append(SeriesCandidate(
                id=item_id,
                name=name,
                year=str(item.get("ProductionYear") or "").strip(),
                tmdb_id=self._provider_tmdb_id(item.get("ProviderIds")),
            ))
        return SeriesSearchResult(
            candidates=candidates,
            total=len(items),
            truncated=truncated or len(candidates) < len(items),
        )

    def search_series_candidates(
        self, query: str, limit: int = 6, *, parent_id: str = ""
    ) -> SeriesSearchResult:
        """返回剧集候选及可靠的 ProviderIds.Tmdb 映射。"""
        normalized_limit = max(1, min((limit or 6), 10))
        params = {
            "SearchTerm": (query or "").strip(),
            "Recursive": "true",
            "Limit": normalized_limit,
            "IncludeItemTypes": "Series",
            "Fields": "ProviderIds,ProductionYear",
            "SortBy": "SortName",
            "SortOrder": "Ascending",
        }
        if (parent_id or "").strip():
            params["ParentId"] = parent_id.strip()
        data = self._request(
            f"/Users/{self._user_id()}/Items",
            params=params,
        )
        items, total = self._items_payload(data)
        candidates = [
            SeriesCandidate(
                id=str(item.get("Id") or ""),
                name=str(item.get("Name") or "").strip(),
                year=str(item.get("ProductionYear") or "").strip(),
                tmdb_id=self._provider_tmdb_id(item.get("ProviderIds")),
            )
            for item in items[:normalized_limit]
            if not media_item_missing(item) and str(item.get("Id") or "").strip() and str(item.get("Name") or "").strip()
        ]
        return SeriesSearchResult(
            candidates=candidates,
            total=total if total is not None else len(items),
            truncated=(total > len(candidates) if total is not None else
                       len(items) >= normalized_limit or len(candidates) < len(items)),
        )

    def list_library_series(
        self,
        *,
        max_series: int = 50,
        page_size: int = 100,
        deadline_at: float | None = None,
    ) -> SeriesSearchResult:
        """分页枚举媒体库剧集；内部 ID 仅供后续服务端读取清单。"""
        # 后台全库巡检需要先以轻量元数据分页建立稳定目录，再按批次读取
        # 每部剧的集号。常规调用仍由上层传入的小上限约束。
        cap = max(1, min((max_series or 50), 5000))
        page = max(1, min((page_size or 100), 100))
        candidates: list[SeriesCandidate] = []
        user_id = self._user_id(deadline_at=deadline_at)

        items, total, truncated = self._inventory_items(
            user_id, cap=cap, page_size=page, deadline_at=deadline_at,
            params={
                "IncludeItemTypes": "Series",
                "Fields": "ProviderIds,ProductionYear",
            },
        )
        for item in items:
            item_id = str(item.get("Id") or "").strip()
            name = str(item.get("Name") or "").strip()
            if not item_id or not name:
                truncated = True
                continue
            candidates.append(SeriesCandidate(
                id=item_id,
                name=name,
                year=str(item.get("ProductionYear") or "").strip(),
                tmdb_id=self._provider_tmdb_id(item.get("ProviderIds")),
            ))

        return SeriesSearchResult(
            candidates=candidates,
            total=total,
            truncated=truncated,
        )

    def list_media_identity_inventory(
        self,
        media_type: str,
        *,
        max_items: int = 5_000,
        page_size: int = 200,
        deadline_at: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> MediaIdentityInventory:
        """分页枚举电影或剧集的标题、年份与 TMDB 身份，不加载媒体内容。"""
        normalized_type = (media_type or "").strip().casefold()
        if normalized_type not in {"movie", "tv"}:
            raise ValueError("媒体类型仅支持 movie 或 tv")
        include_item_type = "Movie" if normalized_type == "movie" else "Series"
        cap = max(1, min((max_items or 5_000), 10_000))
        page = max(1, min((page_size or 200), 500))
        candidates: list[MediaIdentityCandidate] = []
        unmapped = 0
        user_id = self._user_id(deadline_at=deadline_at)

        items, total, truncated = self._inventory_items(
            user_id, cap=cap, page_size=page, deadline_at=deadline_at, cancelled=cancelled,
            params={
                "IncludeItemTypes": include_item_type,
                "Fields": "ProviderIds,ProductionYear",
            },
        )
        for item in items:
            name = str(item.get("Name") or "").strip()
            tmdb_id = self._provider_tmdb_id(item.get("ProviderIds"))
            if not name and not tmdb_id:
                truncated = True
                continue
            if not tmdb_id:
                unmapped += 1
            candidates.append(
                MediaIdentityCandidate(
                    name=name,
                    year=str(item.get("ProductionYear") or "").strip(),
                    tmdb_id=tmdb_id,
                    media_type=normalized_type,
                )
            )

        return MediaIdentityInventory(
            candidates=candidates,
            total=total,
            truncated=truncated,
            unmapped=unmapped,
        )

    def list_recommendation_candidates(
        self,
        user_id: str,
        *,
        media_type: str = "any",
        max_items: int = 5_000,
        page_size: int = 200,
        deadline_at: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> MediaRecommendationInventory:
        """分页读取可推荐的电影/剧集元数据与用户观看状态。"""
        selected_user = normalize_explicit_media_user_id(user_id)
        normalized_type = (media_type or "any").strip().casefold()
        if normalized_type not in {"any", "movie", "tv"}:
            raise ValueError("媒体类型仅支持 any、movie 或 tv")
        include_types = {
            "any": "Movie,Series",
            "movie": "Movie",
            "tv": "Series",
        }[normalized_type]
        cap = max(1, min((max_items or 5_000), 10_000))
        page = max(1, min((page_size or 200), 500))
        candidates: list[MediaRecommendationCandidate] = []

        def score(value: Any, *, maximum: float) -> float:
            if isinstance(value, bool):
                return 0.0
            try:
                result = float(value or 0)
            except (TypeError, ValueError, OverflowError):
                return 0.0
            if not math.isfinite(result):
                return 0.0
            return round(max(0.0, min(result, maximum)), 2)

        def studio_names(value: object) -> tuple[str, ...]:
            if not isinstance(value, list):
                return ()
            names = []
            for item in value:
                raw = item.get("Name") if isinstance(item, dict) else item
                name = str(raw or "").strip()
                if name:
                    names.append(name)
            return tuple(dict.fromkeys(names))[:12]

        items, total, truncated = self._inventory_items(
            selected_user, cap=cap, page_size=page, deadline_at=deadline_at, cancelled=cancelled,
            params={
                "IncludeItemTypes": include_types,
                "Fields": (
                    "Overview,ProductionYear,OriginalTitle,Genres,Tags,Studios,"
                    "ProductionLocations,CommunityRating,CriticRating,ProviderIds,"
                    "UserData"
                ),
                "EnableImages": "false",
                "EnableUserData": "true",
            },
        )
        if cancelled and cancelled():
            raise InterruptedError("媒体推荐查询已停止")
        for item in items:
            item_id = str(item.get("Id") or "").strip()
            name = str(item.get("Name") or "").strip()
            raw_type = str(item.get("Type") or "").strip().casefold()
            candidate_type = "movie" if raw_type == "movie" else (
                "tv" if raw_type == "series" else ""
            )
            if not item_id or not name or not candidate_type:
                continue
            raw_user_data = item.get("UserData")
            user_data = raw_user_data if isinstance(raw_user_data, dict) else {}
            try:
                play_count = max(0, int(user_data.get("PlayCount", 0) or 0))
            except (TypeError, ValueError, OverflowError):
                play_count = 0
            try:
                playback_position = max(
                    0, int(user_data.get("PlaybackPositionTicks", 0) or 0)
                )
            except (TypeError, ValueError, OverflowError):
                playback_position = 0
            watched = bool(
                user_data.get("Played")
                or play_count
                or playback_position
                or str(user_data.get("LastPlayedDate") or "").strip()
            )
            candidates.append(
                MediaRecommendationCandidate(
                    id=item_id,
                    name=name,
                    media_type=candidate_type,
                    year=str(item.get("ProductionYear") or "").strip(),
                    original_title=str(item.get("OriginalTitle") or "").strip(),
                    overview=str(item.get("Overview") or "").strip()[:1_000],
                    genres=tuple(_dedupe_texts(item.get("Genres")))[:12],
                    tags=tuple(_dedupe_texts(item.get("Tags")))[:24],
                    studios=studio_names(item.get("Studios")),
                    production_locations=tuple(
                        _dedupe_texts(item.get("ProductionLocations"))
                    )[:12],
                    community_rating=score(
                        item.get("CommunityRating"), maximum=10.0
                    ),
                    critic_rating=score(item.get("CriticRating"), maximum=100.0),
                    watched=watched,
                    tmdb_id=self._provider_tmdb_id(item.get("ProviderIds")),
                )
            )

        return MediaRecommendationInventory(
            candidates=candidates,
            total=total,
            truncated=truncated,
        )

    def list_series_episode_inventory(
        self,
        series_id: str,
        *,
        max_episodes: int = 2000,
        page_size: int = 200,
        deadline_at: float | None = None,
        include_specials: bool = False,
    ) -> SeriesEpisodeInventory:
        """按文件记录分页、按季集去重；合并集展开，逻辑集数仍受上限约束。"""
        cap = max(1, min((max_episodes or 2000), 2000))
        page = max(1, min((page_size or 200), 200))
        seen: set[tuple[int, int]] = set()
        ignored_specials = 0
        ignored_unknown = 0
        user_id = self._user_id(deadline_at=deadline_at)

        items, total, truncated = self._inventory_items(
            user_id, cap=cap, page_size=page, deadline_at=deadline_at,
            params={
                "ParentId": (series_id or "").strip(),
                "IncludeItemTypes": "Episode",
                "Fields": (
                    "SeriesId,SeriesName,SeasonId,ParentIndexNumber,"
                    "IndexNumber,ProviderIds"
                ),
                "SortBy": "ParentIndexNumber,IndexNumber",
            },
        )
        for item in items:
            start = item.get("IndexNumber")
            end = item.get("IndexNumberEnd")
            values = (item.get("ParentIndexNumber"), start)
            try:
                if any(type(value) not in (int, str) for value in values):
                    raise ValueError("季集编号不是整数")
                season, start = (int(str(value)) for value in values)
                if season < 0 or start <= 0:
                    raise ValueError("季集范围无效")
                if season == 0 and not include_specials:
                    ignored_specials += 1
                    continue
                if end is not None and type(end) not in (int, str):
                    raise ValueError("结束集号不是整数")
                end = start if end is None else int(str(end))
                if end < start:
                    raise ValueError("季集范围无效")
            except (TypeError, ValueError):
                ignored_unknown += 1
                continue
            # 最多观察 cap+1 个坐标即可证明截断，不能按异常结束集号无限展开。
            for episode in range(start, min(end, start + cap) + 1):
                seen.add((season, episode))
                if len(seen) > cap:
                    truncated = True
                    break
            if len(seen) > cap:
                break

        return SeriesEpisodeInventory(
            episodes=sorted(seen)[:cap],
            total=total,
            truncated=truncated,
            ignored_specials=ignored_specials,
            ignored_unknown=ignored_unknown,
        )

    def _recent_added(self, limit: int = 8, *, parent_id: str = "", media_type: str = "all") -> list[MediaItem]:
        uid = self._user_id()
        normalized_limit = max(1, min((limit or 8), 200))
        item_types = {"all": ("Movie", "Series", "Episode"), "movie": ("Movie",), "tv": ("Series", "Episode"), "episode": ("Episode",)}
        if media_type not in item_types:
            raise ValueError("媒体类型仅支持all、movie、tv或episode")
        params = {
            "Recursive": "true",
            "Fields": (
                "DateCreated,Overview,SeriesId,SeriesName,IndexNumber,"
                "ParentIndexNumber,ImageTags," + self._RECENT_EXTRA_FIELDS + "ProductionYear,Genres,UserData"
            ),
            "SortBy": "DateCreated",
            "SortOrder": "Descending",
            "EnableTotalRecordCount": "false",
        }
        if (parent_id or "").strip():
            params["ParentId"] = parent_id.strip()

        def created(row: dict[str, Any]) -> datetime:
            try:
                instant = datetime.fromisoformat(str(row.get("DateCreated") or ""))
            except ValueError:
                return datetime.min.replace(tzinfo=UTC)
            return instant if instant.tzinfo else instant.replace(tzinfo=UTC)

        def newest(item_type: str) -> Iterator[dict[str, Any]]:
            offset, page_size = 0, max(30, normalized_limit * 3)
            while offset < 2000:
                size = min(page_size, 2000 - offset)
                data = self._request(f"/Users/{uid}/Items", params={
                    **params, "IncludeItemTypes": item_type, "StartIndex": offset, "Limit": size,
                })
                raw_items, _total = self._items_payload(data)
                yield from sorted(raw_items, key=created, reverse=True)
                if len(raw_items) < size:
                    return
                offset += len(raw_items)
                page_size = max(page_size, 200)

        # Jellyfin 12 对多类型合并排序要数秒；逐类型按需翻页再按入库时间归并，结果与合并查询一致。
        # episode 保留同剧多集，其余按作品 ID 去重；最多扫描 2000 条，不为最近入库遍历整库。
        merged = heapq.merge(*(newest(item_type) for item_type in item_types[media_type]), key=created, reverse=True)
        recent: dict[str, dict[str, Any]] = {}
        for raw in islice(merged, 2000):
            if media_item_missing(raw):
                continue
            key = (str(raw['SeriesId'])
                   if media_type != "episode" and str(raw.get("Type") or "").casefold() == "episode" and raw.get("SeriesId")
                   else str(raw.get("Id") or ""))
            if key:
                recent.setdefault(key, raw)
            if len(recent) >= normalized_limit:
                break
        return [self._media_item(raw) for raw in recent.values()]

    def _recent_played(self, limit: int = 12) -> list[MediaItem]:
        return []

    def _count_items(self, user_id: str, item_type: str, *, parent_id: str = "") -> int | None:
        """单类型计数。Jellyfin 12 对多类型合并计数要数秒，单类型只需百毫秒级；类型互斥，逐类型相加即总数。"""
        params = {"Recursive": "true", "Limit": 0, "EnableImages": "false", "IncludeItemTypes": item_type}
        if parent_id:
            params["ParentId"] = parent_id
        data = self._request(f"/Users/{user_id}/Items", params=params)
        if not isinstance(data, dict):
            raise TypeError("媒体服务器统计响应无效")
        return self._record_count(data)

    def _total_items(self) -> int | None:
        user_id = self._user_id()
        return _sum_known_counts(self._count_items(user_id, item_type) for item_type in self._PLAYABLE_ITEM_TYPES.split(","))

    def _total_plays(self) -> int:
        raise NotImplementedError

    # ---- 局部刷新（STRM 入库后通知）----
    def refresh_library(
        self,
        library_id: str,
        *,
        mode: str = "scan",
        replace_images: bool = False,
        regenerate_trickplay: bool = False,
    ) -> bool:
        """刷新 Item/Folder/媒体库；默认轻量扫描，非法选项在发请求前拒绝。"""
        params = media_refresh_parameters(
            mode, replace_images, regenerate_trickplay, server=self._REFRESH_SERVER,
        )
        endpoint = f"/Items/{library_id}/Refresh"
        submission = "not_sent"
        try:
            headers = self._headers()
            submission = "unknown"
            resp = self._session.post(
                self.url + endpoint,
                headers=headers,
                params=params,
                timeout=15,
            )
            resp.raise_for_status()
            # 反代可把 POST 变成登录页 GET，也可能直接以 200 返回登录表单。
            if not 200 <= resp.status_code < 300:
                raise ValueError("未收到刷新受理状态")
            if resp.history and (resp.request.method != "POST" or not urlsplit(resp.url).path.rstrip("/").endswith(endpoint)):
                raise ValueError("刷新请求被重定向至其他操作")
            if resp.status_code != 204 and resp.headers.get("Content-Type", "").split(";")[0].strip().lower() in {
                "text/html", "application/xhtml+xml",
            } and resp.content:
                raise ValueError("刷新接口返回网页")
            submission = "accepted"
            return True
        except Exception as exc:
            if isinstance(exc, requests.HTTPError) and exc.response is not None:
                submission = "rejected"
            logger.error(
                "%s 刷新目标失败 target=%s type=%s",
                self.display_name, library_id, type(exc).__name__,
            )
            return False
        finally:
            if (submissions := _REFRESH_SUBMISSIONS.get()) is not None:
                submissions[library_id] = submission

    @staticmethod
    def _normalize_media_path(path: object) -> str:
        try:
            return normalize_media_server_path(path)
        except Exception:
            return ""

    @staticmethod
    def _media_path_key(path: object) -> str:
        try:
            return media_server_path_key(path)
        except Exception:
            return ""

    def _library_path_pages(self, library_id: str, *, folders_only: bool) -> Iterator[list[dict[str, Any]]]:
        """按媒体库分页。只有完整读完索引，才能据此判定目标不存在。"""
        cap = 20_000 if folders_only else _MAX_MEDIA_ITEMS_FOR_PRECISE_REFRESH
        item_types = "Folder" if folders_only else "Series,Season,Movie,Folder,BoxSet"
        seen: set[str] = set()
        expected_total: int | None = None
        while len(seen) < cap:
            limit = min(_MEDIA_ITEM_PAGE_SIZE, cap - len(seen))
            data = self._request(
                "/Items",
                params={
                    "ParentId": library_id,
                    "Recursive": "true",
                    "IncludeItemTypes": item_types,
                    "Fields": "Path",
                    "StartIndex": len(seen),
                    "Limit": limit,
                },
            )
            rows = data.get("Items") if isinstance(data, dict) else None
            if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
                raise RuntimeError("媒体库条目响应格式异常，已停止精准刷新")
            if len(rows) > limit:
                raise RuntimeError("媒体库条目分页超过请求上限，已停止精准刷新")
            total = self._record_count(data)
            # 已定位全部物理根时无需枚举余页；只有继续查找或报告缺失才需要核对完整性。
            yield rows
            if total is None:
                raise RuntimeError("媒体库条目总数无效，已停止精准刷新")
            if expected_total is not None and total != expected_total:
                raise RuntimeError("媒体库条目分页总数发生变化，已停止精准刷新")
            if not folders_only and total > cap:
                break  # 库过大，改查物理根。
            expected_total = total
            ids = {str(item.get("Id") or "").strip() for item in rows}
            if "" in ids:
                raise RuntimeError("媒体库条目缺少 ID，已停止精准刷新")
            if len(ids) != len(rows) or not seen.isdisjoint(ids):
                raise RuntimeError("媒体库条目分页未前进，存在重复或缺失，已停止精准刷新")
            seen.update(ids)
            if len(seen) == total:
                return
            if len(seen) > total:
                raise RuntimeError("媒体库条目分页总数不一致，已停止精准刷新")
            if not rows or (not folders_only and len(rows) < limit):
                raise RuntimeError("媒体库条目分页提前结束，已停止精准刷新")
        raise MediaLibraryEnumerationTooLarge(f"媒体库条目超过精准刷新安全上限 {cap}")

    def _library_root_items_with_paths(
        self, library_id: str, *, locations: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """多路径库的物理根需递归查找 Folder；找到全部指定根即可停止。"""
        wanted = {key for item in locations if (key := self._media_path_key(item))}
        found: dict[str, dict[str, Any]] = {}
        for page in self._library_path_pages(library_id, folders_only=True):
            for item in page:
                key = self._media_path_key(item.get("Path"))
                if str(item.get("Id") or "").strip() and key and (not wanted or key in wanted):
                    found[key] = item
            if wanted and wanted.issubset(found):
                break
        return list(found.values())

    def _library_items_with_paths(self, library_id: str) -> list[dict[str, Any]]:
        """完整分页列出库内可定位 Item；无法证明完整时失败关闭。"""
        return [item for page in self._library_path_pages(library_id, folders_only=False) for item in page]

    def _resolve_refresh_items(
        self, items: list[dict[str, Any]], targets: Iterable[str],
        presence: Mapping[str, tuple[str, int]],
    ) -> dict[str, dict[str, Any]]:
        """剧集变化刷新所在作品，让扫描同时更新整剧最新单集日期。

        只刷新单集/季不会向上更新 Series 的 DateLastMediaAdded。同剧所有变化
        统一落到该剧，不枚举单集；缺少整剧条目时才使用已知季或目录。删除事件从
        本机仍存在的父目录定位，避免刷新已删除条目；电影继续精确匹配自身。
        """
        by_path: dict[tuple[str, tuple[str, ...]], list[tuple[int, int, dict[str, Any]]]] = {}
        leaves_by_dir: dict[tuple[str, tuple[str, ...]], list[dict[str, Any]]] = {}
        for position, item in enumerate(items):
            item_path = self._normalize_media_path(item.get("Path"))
            if not item_path:
                continue
            anchor, parts = normalized_path_parts(self._media_path_key(item_path))
            by_path.setdefault((anchor, parts), []).append((len(item_path), position, item))
            if _item_type(item) in _LEAF_TYPES:
                leaves_by_dir.setdefault((anchor, parts[:-1]), []).append(item)

        def at(key: tuple[str, tuple[str, ...]]) -> list[dict[str, Any]]:
            # 沿用路径长度优先、同长按枚举顺序的规则，保留 Unicode 别名的选择行为。
            return [item for *_rank, item in sorted(
                by_path.get(key, ()), key=lambda entry: (-entry[0], entry[1]),
            )]

        resolved: dict[str, dict[str, Any]] = {}
        for target in targets:
            removed_depth = presence.get(target, ("unknown", 0))[1]
            anchor, parts = normalized_path_parts(self._media_path_key(target))
            parts = parts[:len(parts) - removed_depth]
            exact = at((anchor, parts))
            nearby = [*exact, *(
                item for depth in range(len(parts) - 1, -1, -1)
                for item in at((anchor, parts[:depth]))
            )]
            leaf = None if removed_depth else next(
                (item for item in exact if _item_type(item) in _LEAF_TYPES), None,
            )
            container = next((item for item in nearby if _item_type(item) in _TV_TYPES), None)
            series = next((item for item in nearby if _item_type(item) == "series"), None)
            if series is not None:
                resolved[target] = series
            elif leaf is not None:
                resolved[target] = leaf
            elif container is not None:
                resolved[target] = container
            else:
                sidecar = None if removed_depth else self._leaf_for_file(
                    target, leaves_by_dir.get((anchor, parts[:-1]), ()),
                )
                chosen = sidecar or next(iter(nearby), None)
                if chosen is not None:
                    resolved[target] = chosen

        return resolved

    def _leaf_for_file(
        self, target: str, leaves: Iterable[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """精确匹配视频文件；同目录附属文件归属主文件名最长的视频，同名歧义时不猜。"""
        anchor, parts = normalized_path_parts(self._media_path_key(target))
        if not parts:
            return None
        matches: list[tuple[int, dict[str, Any]]] = []
        for leaf in leaves:
            leaf_anchor, leaf_parts = normalized_path_parts(
                self._media_path_key(self._normalize_media_path(leaf.get("Path")))
            )
            if (leaf_anchor, leaf_parts) == (anchor, parts):
                return leaf
            if (
                leaf_parts and leaf_anchor == anchor and leaf_parts[:-1] == parts[:-1]
                and _is_sidecar_name(parts[-1], leaf_parts[-1])
            ):
                matches.append((len(leaf_parts[-1].rpartition(".")[0]), leaf))
        longest = max((size for size, _leaf in matches), default=0)
        best = [leaf for size, leaf in matches if size == longest]
        # E01.part2.zh.srt 属于 E01.part2.strm 而非 E01.strm；B.strm 与 B.mkv 同名时交给父目录。
        return best[0] if len(best) == 1 else None

    @staticmethod
    def _local_presence(path: str, local_root: str) -> tuple[str, int]:
        """执行时的本地状态 file / dir / missing / unknown，及已删除时需上溯的层数。

        只有该路径所属媒体库的本地根（映射的本地前缀，或同路径空间下的媒体库
        目录）在本机存在时才能判断删除；否则（仅服务端可见的路径）为 unknown，
        按调用方给出的精确目标处理。
        """
        try:
            root = local_root.rstrip("/")
            if not root or not os.path.isabs(path) or not os.path.isdir(root):
                return "unknown", 0
            if os.path.isfile(path):
                return "file", 0
            if os.path.isdir(path):
                return "dir", 0
            current, removed = path.rstrip("/"), 0
            while len(current) > len(root):
                current, removed = os.path.dirname(current), removed + 1
                if os.path.isdir(current):
                    break
            return "missing", removed
        except (OSError, ValueError):
            return "unknown", 0

    def _finish_unlocatable_refresh(
        self, result: dict[str, Any], reason: str, *, retryable: bool = False,
    ) -> dict[str, Any]:
        """定位失败时安全跳过；任何调用方都不会回退为全库扫描。"""
        result["fallback"] = reason
        result["retryable"] = retryable
        logger.warning(
            "[%s] %s，已安全跳过；未触发全局媒体库扫描", self.display_name, reason
        )
        result["scope"] = "skipped"
        result["skipped"] = True
        result["ok"] = False
        return result

    def refresh_for_paths(
        self,
        paths: list[str],
        *,
        allowed_library_ids: tuple[str, ...] = (),
        allow_library_fallback: bool = True,
        skip_item_ids: tuple[str, ...] = (),
        virtual_folders: list[dict] | None = None,
        paths_on_server: bool = False,
        path_overrides: Mapping[str, tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """按变化路径执行最小范围刷新。

        剧集变化按作品合并刷新，同时更新整剧汇总日期；电影按自身刷新。全新作品优先刷新
        对应物理根 Folder，只有无法获得物理根 Item 时才退到虚拟媒体库；无法定位时
        安全跳过，从不发起全局 ``/Library/Refresh``。succeeded_paths 仅记录已获服务端接受的
        原始输入路径；unmatched_paths 是不属于任何（或唯一）媒体库的输入路径。
        deferred_paths 仅记录因短暂去重而尚未提交的原始路径，供队列延后提交；
        deferred_targets 为这些路径保留目标 ID，供队列沿原目标 expiry 排期。
        这些回执不表示服务端异步扫描已经完成。
        """
        allowed_ids = {
            (item or "").strip() for item in allowed_library_ids or ()
            if (item or "").strip()
        }
        skipped_ids = {
            (item or "").strip() for item in skip_item_ids or ()
            if (item or "").strip()
        }
        mapping_rows: list[dict[str, Any]] = []
        mapped_targets: list[str] = []
        source_paths = _dedupe_texts(paths or [])
        sources_for_target: dict[str, list[str]] = {}
        local_root_for_source: dict[str, str] = {}
        for raw in source_paths:
            override = path_overrides.get(raw) if path_overrides is not None else None
            if override is not None:
                mapped, local_root_for_source[raw] = override
            elif paths_on_server:
                mapped = raw
            else:
                try:
                    mapped, mapping = apply_media_server_path_mapping(raw, self.path_mappings)
                except Exception:
                    mapped, mapping = self._normalize_media_path(raw), None
                if mapping is not None:
                    local_root_for_source[raw] = mapping.local_prefix
            normalized_source = self._normalize_media_path(raw)
            normalized_target = self._normalize_media_path(mapped)
            if not normalized_target:
                continue
            mapping_rows.append({
                "source": normalized_source,
                "target": normalized_target,
                "applied": raw in local_root_for_source,
                "mode": "server" if paths_on_server else "explicit" if raw in local_root_for_source else "none",
            })
            mapped_targets.append(normalized_target)
            sources_for_target.setdefault(normalized_target, []).append(raw)

        targets = list(dict.fromkeys(mapped_targets))
        result: dict[str, Any] = {
            "ok": False,
            "items": [],
            "folders": [],
            "libraries": [],
            "fallback": "",
            "requested": len(targets),
            "matched": 0,
            "unmatched": 0,
            "ambiguous": 0,
            "mapped": sum(1 for row in mapping_rows if row["applied"]),
            "path_mappings": mapping_rows,
            "scope": "none",
            "endpoints": [],
            "post_attempts": 0,
            "unknown_target_ids": [],
            "skipped": False,
            "retryable": False,
            "deduplicated": 0,
            "succeeded_target_ids": [],
            "succeeded_paths": [],
            "deferred_paths": [],
            "deferred_targets": {},
            "unmatched_paths": [],
            "allowed_libraries": sorted(allowed_ids),
        }
        if not targets:
            result["fallback"] = "本轮没有可定位的变化路径"
            result["scope"] = "skipped"
            result["skipped"] = True
            result["ok"] = True
            return result

        try:
            folders = self.list_virtual_folders() if virtual_folders is None else virtual_folders
        except Exception as exc:
            logger.warning("[%s] 读取媒体库目录失败: %s", self.display_name, exc)
            return self._finish_unlocatable_refresh(
                result, "媒体库目录读取失败", retryable=True,
            )
        if allowed_ids:
            folders = [
                folder for folder in folders
                if str(folder.get("id") or "").strip() in allowed_ids
            ]

        library_for_target: dict[str, tuple[str, str]] = {}
        unmatched_targets: list[str] = []
        ambiguous_targets = 0
        for target in targets:
            match = match_media_server_libraries(target, folders)
            if match.selected is not None:
                library_for_target[target] = match.selected
                continue
            ambiguous_targets += int(match.ambiguous)
            unmatched_targets.append(target)

        result["matched"] = len(library_for_target)
        result["unmatched"] = len(unmatched_targets)
        result["unmatched_paths"] = _dedupe_texts([
            source for target in unmatched_targets
            for source in sources_for_target.get(target, [target])
        ])
        result["ambiguous"] = ambiguous_targets
        if not library_for_target:
            if ambiguous_targets and ambiguous_targets == len(unmatched_targets):
                reason = "变化路径匹配多个媒体库，无法唯一定位"
            elif ambiguous_targets:
                reason = "部分变化路径匹配多个媒体库，其余路径未匹配任何媒体库"
            else:
                reason = "变化路径未匹配任何媒体库"
            if ambiguous_targets:
                result["fallback"] = reason
                result["scope"] = "skipped"
                result["skipped"] = True
                logger.warning(
                    "[%s] %s，已安全跳过；歧义目标禁止回退全局刷新",
                    self.display_name, reason,
                )
                return result
            return self._finish_unlocatable_refresh(result, reason)

        targets_by_library: dict[str, list[tuple[str, str]]] = {}
        for target, (library_id, library_location) in library_for_target.items():
            targets_by_library.setdefault(library_id, []).append(
                (target, library_location)
            )

        item_targets: dict[str, dict[str, Any]] = {}
        folder_targets: dict[str, dict[str, Any]] = {}
        library_targets: set[str] = set()
        failed_item_listings: set[str] = set()
        oversized_item_listings: set[str] = set()
        target_ids: dict[str, str] = {}

        for library_id, library_targets_for_id in targets_by_library.items():
            try:
                items = self._library_items_with_paths(library_id)
            except MediaLibraryEnumerationTooLarge:
                logger.info(
                    "[%s] 媒体库 %s 超过精准枚举上限，改为定位物理根目录",
                    self.display_name, library_id,
                )
                try:
                    root_rows = self._library_root_items_with_paths(
                        library_id,
                        locations=tuple(dict.fromkeys(
                            location for _target, location in library_targets_for_id
                        )),
                    )
                except MediaLibraryEnumerationTooLarge:
                    root_rows = []
                except Exception as exc:
                    logger.warning("[%s] 读取媒体库 %s 物理根失败: %s", self.display_name, library_id, exc)
                    failed_item_listings.add(library_id)
                    continue
                oversized_item_listings.add(library_id)
                preferred_items = {}
                root_items = {
                    self._media_path_key(item.get("Path")): item
                    for item in root_rows
                    if self._media_path_key(item.get("Path"))
                }
            except Exception as exc:
                logger.warning(
                    "[%s] 读取媒体库 %s 条目失败: %s",
                    self.display_name, library_id, exc,
                )
                failed_item_listings.add(library_id)
                continue
            else:
                root_items = {}
                for item in items:
                    if str(item.get("Type") or "").strip().casefold() != "folder":
                        continue
                    item_path = self._normalize_media_path(item.get("Path"))
                    item_id = str(item.get("Id") or "").strip()
                    if item_path and item_id:
                        root_items[self._media_path_key(item_path)] = item

                # 映射命中时以映射的本地前缀为根；未配置任何映射时本机与媒体服务器同路径
                # 空间，以媒体库目录为根；配置了映射却未命中的路径只在服务端可见，不判断删除。
                def local_presence(raw: str, location: str) -> tuple[str, int]:
                    present = self._local_presence(raw, local_root_for_source.get(raw) or (
                        "" if self.path_mappings or paths_on_server else location
                    ))
                    # 来自已归档任务的绑定路径描述已知的服务端目标。缺少本地
                    # 文件不足以把这次手动刷新改判为删除事件。
                    if path_overrides is not None and raw in path_overrides and present[0] == "missing":
                        return "unknown", 0
                    return present

                presence = {
                    target: next((
                        state for state in (
                            local_presence(raw, location)
                            for raw in sources_for_target.get(target, [target])
                        ) if state[0] != "unknown"
                    ), ("unknown", 0))
                    for target, location in library_targets_for_id
                }
                preferred_items = self._resolve_refresh_items(
                    items, (target for target, _location in library_targets_for_id), presence,
                )
            for target, library_location in library_targets_for_id:
                matched_item = preferred_items.get(target)
                item_id = str(
                    matched_item.get("Id") if isinstance(matched_item, dict) else ""
                ).strip()
                if not item_id:
                    root_item = root_items.get(self._media_path_key(library_location))
                    root_id = str(
                        root_item.get("Id") if isinstance(root_item, dict) else ""
                    ).strip()
                    if root_id:
                        folder_targets[root_id] = {
                            "library_id": library_id,
                            "path": library_location,
                        }
                    else:
                        library_targets.add(library_id)
                    target_ids[target] = root_id or library_id
                    continue
                assert matched_item is not None
                item_path = self._normalize_media_path(matched_item.get("Path"))
                item_type = str(matched_item.get("Type") or "").strip().casefold()
                if (
                    item_type == "folder"
                    and self._media_path_key(item_path)
                    == self._media_path_key(library_location)
                ):
                    folder_targets[item_id] = {
                        "library_id": library_id,
                        "path": library_location,
                    }
                else:
                    entry = item_targets.setdefault(item_id, {
                        "library_id": library_id,
                        "paths": [],
                        "type": item_type or "item",
                    })
                    entry["paths"] = _dedupe_texts([*entry["paths"], target])
                target_ids[target] = item_id

        # 虚拟库扫描覆盖该库内所有更窄目标；物理根 Folder 扫描覆盖同根下条目。
        if library_targets:
            for target, (library_id, _location) in library_for_target.items():
                if library_id in library_targets:
                    target_ids[target] = library_id
            item_targets = {
                item_id: entry for item_id, entry in item_targets.items()
                if str(entry.get("library_id") or "") not in library_targets
            }
            folder_targets = {
                item_id: entry for item_id, entry in folder_targets.items()
                if str(entry.get("library_id") or "") not in library_targets
            }
        for folder_id, folder_entry in list(folder_targets.items()):
            root_path = str(folder_entry.get("path") or "")
            library_id = str(folder_entry.get("library_id") or "")
            for item_id, item_entry in list(item_targets.items()):
                if str(item_entry.get("library_id") or "") != library_id:
                    continue
                changed = [str(path) for path in item_entry.get("paths") or []]
                if changed and all(
                    media_server_path_is_within(path, root_path) for path in changed
                ):
                    item_targets.pop(item_id, None)
                    for target in changed:
                        target_ids[target] = folder_id

        item_ids = list(item_targets)
        folder_ids = [item for item in folder_targets if item not in item_targets]
        library_ids = [
            item for item in sorted(library_targets)
            if item not in item_targets and item not in folder_targets
        ]
        broad_ids = [*folder_ids, *library_ids]
        if broad_ids and not allow_library_fallback:
            result["fallback"] = (
                f"{len(broad_ids)} 个目标只能定位到物理根或媒体库，严格模式已安全跳过"
            )
            result["scope"] = "skipped"
            result["skipped"] = True
            return result

        requested_ids = [*item_ids, *folder_ids, *library_ids]
        deduplicated_ids = [item for item in requested_ids if item in skipped_ids]
        result["deduplicated"] = len(deduplicated_ids)
        result["deferred_targets"] = {
            source: item_id for target, item_id in target_ids.items() if item_id in skipped_ids
            for source in sources_for_target[target]
        }
        result["deferred_paths"] = list(result["deferred_targets"])
        item_ids = [item for item in item_ids if item not in skipped_ids]
        folder_ids = [item for item in folder_ids if item not in skipped_ids]
        library_ids = [item for item in library_ids if item not in skipped_ids]

        if not item_ids and not folder_ids and not library_ids:
            if failed_item_listings:
                result["fallback"] = (
                    f"{len(failed_item_listings)} 个媒体库条目读取失败"
                )
                result["scope"] = "skipped"
                result["skipped"] = True
                result["retryable"] = True
                return result
            if deduplicated_ids:
                result["fallback"] = f"{len(deduplicated_ids)} 个刷新目标处于去重窗口"
                result["scope"] = "deduplicated"
                result["skipped"] = True
                result["ok"] = not unmatched_targets
                return result
            return self._finish_unlocatable_refresh(result, "无法定位任何刷新目标")

        ordered_ids = [*item_ids, *folder_ids, *library_ids]
        succeeded_ids: list[str] = []
        submissions: dict[str, str] = {}
        submission_scope = _REFRESH_SUBMISSIONS.set(submissions)
        try:
            for item_id in ordered_ids:
                ok = self.refresh_library(item_id)
                # 外部实现未提供提交证据时，失败仍视为已尝试且回执未知。
                submissions.setdefault(item_id, "accepted" if ok else "unknown")
                if ok:
                    succeeded_ids.append(item_id)
        finally:
            _REFRESH_SUBMISSIONS.reset(submission_scope)

        result["items"] = item_ids
        result["folders"] = folder_ids
        result["libraries"] = library_ids
        result["succeeded_target_ids"] = succeeded_ids
        succeeded_set = set(succeeded_ids)
        result["succeeded_paths"] = _dedupe_texts([
            source
            for target, item_id in target_ids.items()
            if item_id in succeeded_set
            for source in sources_for_target[target]
        ])
        attempted = [item for item, submission in submissions.items() if submission != "not_sent"]
        result["endpoints"] = [f"/Items/{item}/Refresh" for item in attempted]
        result["post_attempts"] = len(attempted)
        result["unknown_target_ids"] = [item for item, submission in submissions.items() if submission == "unknown"]
        active_scopes = sum(bool(group) for group in (item_ids, folder_ids, library_ids))
        if active_scopes > 1:
            result["scope"] = "mixed"
        elif item_ids:
            result["scope"] = "item"
        elif folder_ids:
            result["scope"] = "folder"
        else:
            result["scope"] = "library"

        reasons: list[str] = []
        if folder_ids:
            reasons.append("新作品已按对应物理根目录扫描")
        if library_ids:
            reasons.append("部分目标未找到物理根 Item，已按所属媒体库扫描")
        if oversized_item_listings:
            reasons.append(f"{len(oversized_item_listings)} 个大库已收敛为根目录或媒体库刷新")
        if failed_item_listings:
            reasons.append(f"{len(failed_item_listings)} 个媒体库条目读取失败")
        if deduplicated_ids:
            reasons.append(f"{len(deduplicated_ids)} 个目标已在去重窗口内跳过")
        if ambiguous_targets:
            reasons.append(f"{ambiguous_targets} 个变化路径匹配多个媒体库，已安全跳过")
        unmatched_without_ambiguity = len(unmatched_targets) - ambiguous_targets
        if unmatched_without_ambiguity:
            reasons.append(
                f"{unmatched_without_ambiguity} 个变化路径未匹配媒体库，已安全跳过"
            )
        failed_endpoints = len(ordered_ids) - len(succeeded_ids)
        unknown = len(result["unknown_target_ids"])
        if unknown:
            reasons.append(f"{unknown} 个刷新请求回执未知")
            failed_endpoints -= unknown
        if failed_endpoints:
            reasons.append(f"{failed_endpoints} 个刷新请求失败")
        result["fallback"] = "；".join(reasons)
        result["retryable"] = bool(failed_item_listings or failed_endpoints or unknown)
        result["ok"] = (
            bool(ordered_ids) and not failed_endpoints and not unknown
            and not unmatched_targets and not failed_item_listings
        )
        return result
