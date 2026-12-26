"""读取单部 TMDB 剧集的日期排期和按 Provider ID 核对的媒体库库存。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from time import monotonic
from typing import Any

from app.clients.base import MediaIdentityBatch
from app.clients.tmdb import (
    TMDBClient,
    TMDBReadBudgetExceeded,
    bounded_tmdb_reads,
    close_tmdb_client,
)
from app.discovery.models import (
    ProviderAuthenticationError,
    ProviderError,
    ProviderInvalidResponse,
    ProviderNotConfigured,
    ProviderRateLimited,
)
from app.modules.episode_audit import parse_air_date, tmdb_season_episodes
from app.modules.media_identity import normalize_tmdb_id
from app.services import inspect_series_episode_sources

_MAX_SEASON_READS = 8
_MAX_SEASON_NUMBER = 100  # TMDBClient 季详情支持 0–100。
_MAX_EPISODES = 2000
_TMDB_SECONDS = 8.0
_IDENTITY_SECONDS = 6.0
_POSTER_FILE = re.compile(r"[A-Za-z0-9_-]{1,200}\.(?:jpe?g|png|webp)", re.IGNORECASE)


@dataclass(frozen=True)
class _Season:
    count: int | None = None
    first_air: date | None = None
    id: str = ""


@dataclass(frozen=True)
class _Episode:
    name: str
    air_date: date | None
    id: str


def _id(value: object) -> str:
    try:
        return normalize_tmdb_id(value)
    except ValueError:
        return ""


def _air_date(value: object) -> date | None:
    # TMDB 给出的是日期。紧凑 ISO、周序号及不完整日期不作为播出凭据。
    if not isinstance(value, str) or len(value) != 10:
        return None
    parsed = parse_air_date(value)
    return parsed if parsed is not None and parsed.isoformat() == value else None


def _text(value: object, limit: int = 200) -> str:
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


def _episode(row: dict[str, Any], tmdb_id: str) -> _Episode:
    if row.get("show_id") is not None and _id(row["show_id"]) != tmdb_id:
        raise ProviderInvalidResponse("TMDB 分集所属剧集不符")
    identifier = _id(row.get("id"))
    if row.get("id") is not None and not identifier:
        raise ProviderInvalidResponse("TMDB 分集 ID 无效")
    return _Episode(_text(row.get("name")), _air_date(row.get("air_date")), identifier)


def _season_manifest(details: dict, include_specials: bool, issues: list[str]) -> dict[int, _Season]:
    raw = details.get("seasons")
    if not isinstance(raw, list):
        issues.append("TMDB 季度清单未知")
        return {}
    season_index: dict[int, _Season] = {}
    complete = len(raw) <= _MAX_SEASON_NUMBER + 1
    for row in raw[:_MAX_SEASON_NUMBER + 1]:
        season = row.get("season_number") if isinstance(row, dict) else None
        if type(season) is not int or not 0 <= season <= _MAX_SEASON_NUMBER:
            complete = False
            continue
        if season == 0 and not include_specials:
            continue
        if season in season_index:
            complete = False
            season_index[season] = _Season()
            continue
        count = row.get("episode_count")
        season_index[season] = _Season(
            count if type(count) is int and count >= 0 else None,
            _air_date(row.get("air_date")),
            _id(row.get("id")),
        )
    count = details.get("number_of_seasons")
    if not complete or (type(count) is int and count > sum(season > 0 for season in season_index)):
        issues.append("TMDB 季度概览不完整")
    return season_index


def _compatible(first: _Episode, second: _Episode) -> bool:
    return (
        (not first.id or not second.id or first.id == second.id)
        and (first.air_date is None or second.air_date is None or first.air_date == second.air_date)
    )


def _markers(
    details: dict, tmdb_id: str, include_specials: bool, issues: list[str],
) -> dict[tuple[int, int], tuple[_Episode, bool | None]]:
    result: dict[tuple[int, int], tuple[_Episode, bool | None]] = {}
    for field, aired in (("last_episode_to_air", True), ("next_episode_to_air", False)):
        row = details.get(field)
        if row is None:
            continue
        season, episode = (row.get("season_number"), row.get("episode_number")) if isinstance(row, dict) else (None, None)
        if type(season) is int and season == 0 and not include_specials:
            continue
        try:
            if type(season) is not int or not 0 <= season <= _MAX_SEASON_NUMBER or type(episode) is not int or episode <= 0:
                raise ProviderInvalidResponse("TMDB 已播或下集标记的季集号无效")
            fact = _episode(row, tmdb_id)
        except ProviderInvalidResponse:
            issues.append("TMDB 已播或下集标记未通过身份核对")
            continue
        key = (season, episode)
        if key in result:
            previous, _ = result.pop(key)
            if _compatible(previous, fact):
                result[key] = (previous if previous.air_date else fact, None)
            else:
                issues.append("TMDB 已播与下集标记不一致")
        else:
            result[key] = (fact, aired)
    return result


def _season_scope(
    seasons: dict[int, _Season], markers: dict[tuple[int, int], tuple[_Episode, bool | None]],
    start: date, end: date, selected_seasons: tuple[int, ...], issues: list[str],
) -> tuple[list[int], bool]:
    for season, _ in markers:
        if season not in seasons:
            seasons[season] = _Season()
            issues.append("TMDB 已播或下集标记指向未列出的季")
    dated = {season: info.first_air for season, info in seasons.items() if season and info.first_air is not None}
    selected = {season for season in selected_seasons if season in seasons and
                (season not in dated or dated[season] <= end)}
    previous = max((day for day in dated.values() if day < start), default=None)
    boundary = {season for season, day in dated.items() if day == previous}
    relevant = {season for season, day in dated.items() if start <= day <= end}
    relevant.update(
        season for (season, _), (fact, _aired) in markers.items()
        if fact.air_date is None or start <= fact.air_date <= end
    )
    if 0 in seasons:
        relevant.add(0)  # 特辑季可能跨年，不能用概览中的首播日期限定覆盖范围。
    relevant.update(selected)
    unknown = set(seasons) - dated.keys() - {0}
    anchors = (relevant | boundary) - {0}
    if anchors:
        lower, upper = min(anchors) - 1, max(anchors) + 1
        unknown = {season for season in unknown if lower <= season <= upper}
    omitted = seasons.keys() - (relevant | boundary | unknown)
    if omitted - dated.keys():
        issues.append("TMDB 其它季度是否与窗口重叠未核实")
    # 首播日只能排除晚于窗口开播的季。未查旧季仍限制窗口完整性。
    scope_complete = all(season in dated and dated[season] > end for season in omitted)
    ordered = sorted(selected) + sorted(relevant - selected) + sorted(boundary - relevant) + sorted(unknown - relevant - boundary)
    return ordered, scope_complete


def _read_season(client: TMDBClient, tmdb_id: str, season: int, overview: _Season,
                 deadline: float, issues: list[str]) -> dict[tuple[int, int], _Episode]:
    payload = client.tv_season_detail(tmdb_id, season, deadline_at=deadline)
    if not isinstance(payload, dict) or (
        payload.get("show_id") is not None and _id(payload["show_id"]) != tmdb_id
    ) or (overview.id and payload.get("id") is not None and _id(payload["id"]) != overview.id):
        raise ProviderInvalidResponse("TMDB 季度身份不符")
    raw = payload.get("episodes")
    if isinstance(raw, list) and len(raw) > _MAX_EPISODES:
        payload = {**payload, "episodes": raw[:_MAX_EPISODES]}
        issues.append(f"TMDB 第 {season} 季分集读取达到上限")
    # 集数缺口另行核对，便于保留季表实到的行及剧集详情可补充的集。
    rows = tmdb_season_episodes(payload, season, 0)
    episodes = {}
    bad_identity = False
    for row in rows:
        try:
            episodes[season, int(row["episode_number"])] = _episode(row, tmdb_id)
        except ProviderInvalidResponse:
            bad_identity = True
    if bad_identity:
        issues.append(f"TMDB 第 {season} 季部分分集身份未核实")
    return episodes


def _provider_issue(exc: Exception, *, season: int | None = None) -> str:
    if isinstance(exc, TMDBReadBudgetExceeded):
        return "TMDB 排期读取达到预算上限"
    if isinstance(exc, ProviderRateLimited):
        return "TMDB 请求受限"
    if isinstance(exc, ProviderNotConfigured):
        return "TMDB 未配置"
    if isinstance(exc, ProviderAuthenticationError):
        return "TMDB 认证失败"
    label = "TMDB 剧集详情" if season is None else f"TMDB 第 {season} 季"
    return f"{label}身份或响应结构未核实" if isinstance(exc, ProviderInvalidResponse) else f"{label}读取失败"


def _read_airing(
    tmdb_id: str, start: date, end: date, include_specials: bool, selected_seasons: tuple[int, ...], result: dict,
) -> None:
    issues: list[str] = result["issues"]
    deadline = monotonic() + _TMDB_SECONDS
    client = None
    try:
        client = TMDBClient(timeout=3.0, retries=0)
        with bounded_tmdb_reads(deadline_at=deadline, max_requests=_MAX_SEASON_READS + 1):
            details = client.detail(tmdb_id, "tv", deadline_at=deadline)
            if not isinstance(details, dict) or _id(details.get("id")) != tmdb_id:
                raise ProviderInvalidResponse("TMDB 剧集 ID 与请求不符")
            poster = _text(details.get("poster_path")).removeprefix("/")
            result.update(
                title=_text(details.get("name")) or _text(details.get("original_name")),
                poster_key=poster if _POSTER_FILE.fullmatch(poster) else "",
                status=_text(details.get("status"), 60),
            )
            seasons = _season_manifest(details, include_specials, issues)
            markers = _markers(details, tmdb_id, include_specials, issues)
            ordered, scope_complete = _season_scope(seasons, markers, start, end, selected_seasons, issues)
            if len(ordered) > _MAX_SEASON_READS:
                issues.append("TMDB 季度读取达到数量上限")
            found: dict[tuple[int, int], _Episode] = {}
            read_seasons: list[int] = []
            for season in ordered[:_MAX_SEASON_READS]:
                try:
                    found.update(_read_season(client, tmdb_id, season, seasons[season], deadline, issues))
                except (ProviderError, OSError, ValueError) as exc:
                    issues.append(_provider_issue(exc, season=season))
                    if isinstance(exc, (
                        TMDBReadBudgetExceeded, ProviderRateLimited, ProviderNotConfigured, ProviderAuthenticationError,
                    )):
                        break
                else:
                    read_seasons.append(season)
    except (ProviderError, OSError, ValueError) as exc:
        issues.append(_provider_issue(exc))
        return
    finally:
        close_tmdb_client(client)

    airing_markers: dict[tuple[int, int], bool] = {}
    for key, (marker, aired) in markers.items():
        recorded = found.get(key)
        if recorded is not None and not _compatible(recorded, marker):
            issues.append("TMDB 分集排期与已播或下集标记不一致")
            continue
        if recorded is None:
            found[key] = marker
        elif recorded.air_date is None and marker.air_date is not None:
            found[key] = _Episode(recorded.name or marker.name, marker.air_date, recorded.id or marker.id)
        if aired is not None and marker.air_date is not None:
            airing_markers[key] = aired
    counts: dict[int, int] = {}
    episodes: list[dict[str, Any]] = []
    for key, fact in found.items():
        season, episode = key
        counts[season] = counts.get(season, 0) + 1
        if fact.air_date is not None and start <= fact.air_date <= end:
            row = {"season": season, "episode": episode, "name": fact.name, "air_date": fact.air_date.isoformat()}
            if key in airing_markers:
                row["aired"] = airing_markers[key]
            episodes.append(row)
    for season in read_seasons:
        count = seasons[season].count
        if count is not None and counts.get(season, 0) < count:
            issues.append(f"TMDB 第 {season} 季分集清单不完整")
    if any(fact.air_date is None for fact in found.values()):
        issues.append("TMDB 部分分集缺少确切播出日期")
    result.update(
        episodes=sorted(episodes, key=lambda row: (row["air_date"], row["season"], row["episode"])),
        schedule_complete=scope_complete and not issues,
    )


def _read_inventory(tmdb_id: str, include_specials: bool, result: dict) -> None:
    issues: list[str] = result["issues"]
    try:
        # 该截止时间约束 Provider ID 枚举。分集分页由现有服务按条数及单请求超时限制。
        sources = inspect_series_episode_sources(
            "", tmdb_id=tmdb_id, max_episodes=_MAX_EPISODES, include_specials=include_specials,
            identity_batch=MediaIdentityBatch(deadline_at=monotonic() + _IDENTITY_SECONDS),
        )
    except (OSError, RuntimeError, ValueError):
        issues.append("媒体库库存读取失败")
        return
    if not sources:
        issues.append("未配置可核实库存的媒体服务器")
        return
    complete = True
    episodes: set[tuple[int, int]] = result["inventory"]
    for source in sources:
        status = source.get("status")
        selected = source.get("selected")
        trusted = status == "ready" and isinstance(selected, dict) and _id(selected.get("tmdb_id")) == tmdb_id
        if trusted:
            episodes.update(
                (season, episode) for season, episode in source["episodes"]
                if (season > 0 or season == 0 and include_specials) and episode > 0
            )
        if (not trusted and status != "not_found") or source.get("truncated") or source.get("ignored_unknown"):
            complete = False
    if not complete:
        issues.append("部分媒体服务器的分集库存未完整核实")
    result["inventory_complete"] = complete


def read_series_schedule(
    tmdb_id: str, start: date, end: date, *, include_specials: bool = False, selected_seasons: tuple[int, ...] = (),
) -> dict:
    """读取最长 31 天的闭区间，两个完整性标志分别限定排期和精确身份库存。

    未读取且可能与窗口重叠的季度会使排期完整性为假。
    部分库存仍可证明已收录。只有库存完整时，才可按不在库存推断相应集号缺失。
    aired 保留与该集日期吻合的 TMDB 标记，供日历按请求时的北京时间判定当天状态。
    """
    tmdb_id = normalize_tmdb_id(tmdb_id)
    if type(start) is not date or type(end) is not date or not 0 <= (end - start).days < 31:
        raise ValueError("排期需要按顺序提供最长 31 天的日期闭区间")
    result = {
        "title": "", "poster_key": "", "status": "", "episodes": [], "inventory": set(),
        "inventory_complete": False, "schedule_complete": False, "issues": [],
    }
    _read_airing(tmdb_id, start, end, include_specials, selected_seasons, result)
    _read_inventory(tmdb_id, include_specials, result)
    result["issues"] = list(dict.fromkeys(result["issues"]))
    return result
