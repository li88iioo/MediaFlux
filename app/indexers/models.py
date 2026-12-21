from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from inspect import signature
from threading import Event
from typing import Any, Iterable

from .errors import IndexerValidationError

RESOLUTION_CHOICES = ("", "2160p", "1080p", "720p", "480p")
MAX_SEARCH_TEXT_LENGTH = 120
_QUERY_WHITESPACE = re.compile(r"\s+")
_DOWNLOAD_STATES = frozenset({"ready", "resolvable", "unavailable"})
_DOWNLOAD_KINDS = frozenset({"magnet", "torrent"})
_SORT_MODES = frozenset({
    "source_order",
    "published_desc",
    "relevance_desc",
    "episode_desc",
    "seeders_desc",
    "size_desc",
    "size_asc",
})


@dataclass(frozen=True, slots=True)
class IndexerSearchRequest:
    query: str
    page: int = 1
    media_type: str = ""
    sort_mode: str = "relevance_desc"
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    resolution: str = ""
    retry: bool = False

    @classmethod
    def create(
        cls,
        query: str,
        page: int = 1,
        *,
        media_type: str | None = "",
        sort_mode: str = "relevance_desc",
        season: int | str | None = None,
        episode: int | str | None = None,
        year: int | str | None = None,
        resolution: str = "",
        retry: bool = False,
    ) -> "IndexerSearchRequest":
        normalized = _normalize_search_text(query, required=True)
        normalized_media_type = _normalize_media_type(media_type)
        normalized_sort_mode = _normalize_sort_mode(sort_mode)
        normalized_season = _normalize_season(season)
        normalized_episode = _normalize_episode(episode)
        if resolution not in RESOLUTION_CHOICES:
            raise IndexerValidationError("resolution 不在允许范围内")
        _validate_page(page)
        return cls(
            resolution=resolution,
            retry=retry,
            query=normalized,
            page=page,
            media_type=normalized_media_type,
            sort_mode=normalized_sort_mode,
            season=normalized_season,
            episode=normalized_episode,
            year=_normalize_media_year(year),
        )


@dataclass(frozen=True, slots=True)
class IndexerMediaSearchRequest:
    title: str
    original_title: str = ""
    english_title: str = ""
    aliases: tuple[str, ...] = ()
    year: int | None = None
    media_type: str = ""
    page: int = 1
    sort_mode: str = "relevance_desc"
    season: int | None = None
    episode: int | None = None
    auto_download: bool = False
    season_year: int | None = None
    resolution: str = ""
    absolute_episode_offset: int | None = None

    @classmethod
    def create(
        cls,
        *,
        title: str,
        original_title: str = "",
        english_title: str = "",
        aliases: Iterable[str] | None = None,
        year: int | str | None = None,
        media_type: str | None = "",
        page: int = 1,
        sort_mode: str = "relevance_desc",
        season: int | str | None = None,
        episode: int | str | None = None,
        resolution: str = "",
    ) -> "IndexerMediaSearchRequest":
        normalized_title = _normalize_search_text(title, required=True)
        normalized_original = _normalize_search_text(original_title)
        normalized_english = _normalize_search_text(english_title)
        if isinstance(aliases, (str, bytes)):
            raise IndexerValidationError("aliases must be a list")
        raw_aliases = list(aliases or ())
        if len(raw_aliases) > 8:
            raise IndexerValidationError("aliases cannot contain more than 8 values")
        normalized_aliases: list[str] = []
        seen = {
            value.casefold()
            for value in (normalized_title, normalized_original, normalized_english)
            if value
        }
        for raw_alias in raw_aliases:
            alias = _normalize_search_text(raw_alias)
            if not alias or alias.casefold() in seen:
                continue
            seen.add(alias.casefold())
            normalized_aliases.append(alias)
        normalized_year = _normalize_media_year(year)
        normalized_media_type = _normalize_media_type(media_type)
        normalized_sort_mode = _normalize_sort_mode(sort_mode)
        normalized_season = _normalize_season(season)
        normalized_episode = _normalize_episode(episode)
        if resolution not in RESOLUTION_CHOICES:
            raise IndexerValidationError("resolution 不在允许范围内")
        _validate_page(page)
        return cls(
            resolution=resolution,
            title=normalized_title,
            original_title=normalized_original,
            english_title=normalized_english,
            aliases=tuple(normalized_aliases),
            year=normalized_year,
            media_type=normalized_media_type,
            page=page,
            sort_mode=normalized_sort_mode,
            season=normalized_season,
            episode=normalized_episode,
        )

    def cache_identity(
        self,
    ) -> tuple[
        str,
        str,
        str,
        tuple[str, ...],
        int | None,
        str,
        str,
        int | None,
        int | None,
        bool,
        int | None,
        str,
        int | None,
    ]:
        return (
            self.title,
            self.original_title,
            self.english_title,
            self.aliases,
            self.year,
            self.media_type,
            self.sort_mode,
            self.season,
            self.episode,
            self.auto_download,
            self.season_year,
            self.resolution,
            self.absolute_episode_offset,
        )


_PUBLIC_MEDIA_SEARCH_ARGUMENTS = tuple(signature(IndexerMediaSearchRequest.create).parameters)


def public_media_search_arguments(request: IndexerMediaSearchRequest | Mapping[str, Any]) -> dict[str, Any]:
    """查询回执和旧快照只传递公开工厂接受的检索条件。"""
    if isinstance(request, Mapping):
        return {key: request[key] for key in _PUBLIC_MEDIA_SEARCH_ARGUMENTS if key in request}
    return {key: getattr(request, key) for key in _PUBLIC_MEDIA_SEARCH_ARGUMENTS}


def _normalize_search_text(value: object, *, required: bool = False) -> str:
    normalized = _QUERY_WHITESPACE.sub(" ", unicodedata.normalize("NFKC", str(value or ""))).strip()
    if required and not normalized:
        raise IndexerValidationError("title is required")
    if len(normalized) > MAX_SEARCH_TEXT_LENGTH:
        raise IndexerValidationError(f"title length cannot exceed {MAX_SEARCH_TEXT_LENGTH}")
    return normalized


def _normalize_media_type(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized not in {"", "movie", "tv", "anime"}:
        raise IndexerValidationError("invalid media type")
    return normalized


def _normalize_sort_mode(value: object) -> str:
    normalized = str(value or "relevance_desc").strip().lower()
    if normalized not in _SORT_MODES:
        raise IndexerValidationError("invalid indexer sort mode")
    return normalized


def _normalize_season(value: int | str | None) -> int | None:
    return _normalize_optional_integer(
        value,
        minimum=0,
        maximum=100,
        error_message="invalid season",
    )


def _normalize_episode(value: int | str | None) -> int | None:
    return _normalize_optional_integer(
        value,
        minimum=1,
        maximum=1000,
        error_message="invalid episode",
    )


def _normalize_media_year(value: int | str | None) -> int | None:
    return _normalize_optional_integer(
        value,
        minimum=1800,
        maximum=2200,
        error_message="invalid media year",
    )


def _normalize_optional_integer(
    value: object,
    *,
    minimum: int,
    maximum: int,
    error_message: str,
) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise IndexerValidationError(error_message)
    if isinstance(value, str):
        normalized = unicodedata.normalize("NFKC", value).strip()
        if not normalized.isdecimal():
            raise IndexerValidationError(error_message)
        parsed = int(normalized)
    else:
        parsed = value
    if not minimum <= parsed <= maximum:
        raise IndexerValidationError(error_message)
    return parsed


def _validate_page(page: int) -> None:
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 100:
        raise IndexerValidationError("page must be between 1 and 100")


@dataclass(frozen=True, slots=True)
class IndexerCapabilities:
    pagination_supported: bool
    download_kinds: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        invalid = set(self.download_kinds) - _DOWNLOAD_KINDS
        if invalid:
            raise ValueError(f"unsupported download kinds: {sorted(invalid)}")


@dataclass(slots=True)
class IndexerItem:
    site_id: str
    site_name: str
    title: str
    result_id: str | None = None
    detail_url: str | None = None
    category: str | None = None
    size_text: str | None = None
    size_bytes: int | None = None
    seeders: int | None = None
    leechers: int | None = None
    downloads: int | None = None
    published_at: datetime | None = None
    download_state: str = "unavailable"
    download_kinds: tuple[str, ...] = ()
    magnet: str | None = None
    torrent_url: str | None = None
    relevance_score: int | None = None
    match_reasons: tuple[str, ...] = ()
    cluster_id: str | None = None
    cluster_size: int = 1

    def __post_init__(self) -> None:
        self.site_id = self.site_id.strip().lower()
        self.site_name = self.site_name.strip()
        self.title = self.title.strip()
        if not self.site_id or not self.site_name or not self.title:
            raise ValueError("site_id, site_name and title are required")
        if self.download_state not in _DOWNLOAD_STATES:
            raise ValueError("invalid download_state")
        invalid = set(self.download_kinds) - _DOWNLOAD_KINDS
        if invalid:
            raise ValueError(f"unsupported download kinds: {sorted(invalid)}")
        if self.size_bytes is not None and self.size_bytes < 0:
            raise ValueError("size_bytes cannot be negative")
        if self.relevance_score is not None:
            self.relevance_score = max(0, min(self.relevance_score, 100))
        self.match_reasons = tuple(dict.fromkeys(reason.strip() for reason in self.match_reasons if reason.strip()))
        self.cluster_id = (self.cluster_id or "").strip() or None
        self.cluster_size = max(1, (self.cluster_size or 1))

    def with_result_id(self, result_id: str) -> "IndexerItem":
        return replace(self, result_id=result_id)

    def to_public_dict(self) -> dict[str, Any]:
        size_text = self.size_text
        if not size_text and self.size_bytes is not None:
            size = float(self.size_bytes)
            for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
                if size < 1024 or unit == "EiB":
                    break
                size /= 1024
            size_text = f"{self.size_bytes} B" if unit == "B" else f"{size:.2f} {unit}"
        return {
            "result_id": self.result_id,
            "site_id": self.site_id,
            "site_name": self.site_name,
            "title": self.title,
            "category": self.category,
            "size_text": size_text,
            "size_bytes": self.size_bytes,
            "seeders": self.seeders,
            "leechers": self.leechers,
            "downloads": self.downloads,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "download_state": self.download_state,
            "download_kinds": list(self.download_kinds),
            "relevance_score": self.relevance_score,
            "match_reasons": list(self.match_reasons),
            "cluster_id": self.cluster_id,
            "cluster_size": self.cluster_size,
        }


@dataclass(frozen=True, slots=True)
class IndexerSitePageState:
    pagination_supported: bool
    requested_page: int
    has_more: bool | None
    next_page: int | None
    coverage_complete: bool | None = None


@dataclass(frozen=True, slots=True)
class IndexerSourceStatus:
    site_id: str
    site_name: str
    status: str
    count: int = 0
    cached: bool = False
    code: str = ""


@dataclass(slots=True)
class IndexerPage:
    items: list[IndexerItem]
    page: int
    has_more: bool
    pagination_supported: bool
    errors: tuple[IndexerProviderError, ...] = ()
    source_statuses: tuple[IndexerSourceStatus, ...] = ()
    complete: bool = True
    total_items: int | None = None
    cache_invalidated: Event | None = None


@dataclass(frozen=True, slots=True)
class IndexerProviderError:
    site_id: str
    code: str
    message: str
    checked_candidates: int | None = None
    total_candidates: int | None = None

    def to_dict(self) -> dict[str, str]:
        return {"site_id": self.site_id, "code": self.code, "message": self.message}


@dataclass(slots=True)
class AggregatedIndexerResult:
    query: str
    page: int
    items: list[IndexerItem]
    sites_attempted: tuple[str, ...]
    sites_succeeded: tuple[str, ...]
    site_item_counts: dict[str, int] = field(default_factory=dict)
    site_visible_counts: dict[str, int] = field(default_factory=dict)
    site_queries: dict[str, str] = field(default_factory=dict)
    site_attempt_counts: dict[str, int] = field(default_factory=dict)
    site_page_states: dict[str, IndexerSitePageState] = field(default_factory=dict)
    has_more: bool = False
    errors: list[IndexerProviderError] = field(default_factory=list)
    partial: bool = False
    cached: bool = False
    complete: bool = True
    source_statuses: dict[str, tuple[IndexerSourceStatus, ...]] = field(default_factory=dict)
    site_collected_counts: dict[str, int] = field(default_factory=dict)
    site_truncated_counts: dict[str, int] = field(default_factory=dict)

    def clone(self, *, cached: bool | None = None) -> "AggregatedIndexerResult":
        return AggregatedIndexerResult(
            query=self.query,
            page=self.page,
            items=[replace(item) for item in self.items],
            sites_attempted=tuple(self.sites_attempted),
            sites_succeeded=tuple(self.sites_succeeded),
            site_item_counts=dict(self.site_item_counts),
            site_visible_counts=dict(self.site_visible_counts),
            site_queries=dict(self.site_queries),
            site_attempt_counts=dict(self.site_attempt_counts),
            site_page_states=dict(self.site_page_states),
            has_more=self.has_more,
            errors=list(self.errors),
            partial=self.partial,
            cached=self.cached if cached is None else cached,
            complete=self.complete,
            source_statuses=dict(self.source_statuses),
            site_collected_counts=dict(self.site_collected_counts),
            site_truncated_counts=dict(self.site_truncated_counts),
        )


def indexer_site_status(result, site_id: str, count: int) -> str | None:
    """Web/TG共用可用性判断：子源故障不是有结果的综合服务整体故障。"""
    sources = (getattr(result, "source_statuses", {}) or {}).get(site_id, ())
    count = max(count, (getattr(result, "site_item_counts", {}) or {}).get(site_id, 0))
    errors = [error for error in result.errors if error.site_id == site_id]
    failed = bool(errors)
    succeeded = site_id in result.sites_succeeded
    if site_id not in result.sites_attempted and not (sources or count or failed or succeeded):
        return None
    if sources and count:
        return "success"
    if not getattr(result, "complete", True) and (
        not succeeded and not failed or any(row.status in {"pending", "searching"} for row in sources)
    ):
        return "searching"
    if sources and failed and any(row.status in {"success", "empty", "partial"} for row in sources):
        return "partial"
    if failed:
        return "partial" if count or all(error.code == "coverage_limited" for error in errors) else "error"
    if succeeded:
        return "success" if count else "empty"
    if site_id in result.sites_attempted:
        return "error"
    return None


@dataclass(frozen=True, slots=True)
class ResolvedDownload:
    kind: str
    value: str | bytes
    filename: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _DOWNLOAD_KINDS:
            raise ValueError("invalid resolved download kind")


def download_kinds(*values: str | None) -> tuple[str, ...]:
    return tuple(value for value in values if value)
