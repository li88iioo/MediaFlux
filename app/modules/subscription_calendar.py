"""个人追更日历。排期、库存与 RSS 发布时间各自保留原始依据。"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from app import config
from app.discovery.calendar.models import SourceUnavailable
from app.discovery.calendar.service import calendar_dates, get_calendar_service
from app.logger import get_logger
from app.modules.subscription_schedule import read_series_schedule
from app.repositories.subscription_calendar import calendar_sources

logger = get_logger(__name__)
_PARALLEL = 4
_CACHE_SECONDS = 300
_POSTER_LIMIT = 3


def calendar_window(view: str, day: str) -> tuple[date, date, date]:
    today = date.fromisoformat(calendar_dates()[0])
    try:
        anchor = date.fromisoformat(day) if day else today
    except ValueError:
        raise ValueError("请选择有效的日历日期") from None
    if not 1900 <= anchor.year <= 2100 or day and anchor.isoformat() != day:
        raise ValueError("日期应为 1900 至 2100 年的 YYYY-MM-DD")
    if view == "week":
        start = anchor - timedelta(days=anchor.weekday())
        end = start + timedelta(days=6)
    elif view == "month":
        start = anchor.replace(day=1)
        end = (start + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    else:
        raise ValueError("请选择周视图或月视图")
    return start, end, today


def _series(sources: dict) -> dict[str, dict]:
    groups: dict[str, dict] = {}
    for kind in ("media", "watchlist", "rss"):
        for row in sources[kind]:
            key = row["tmdb_id"] or f"{kind}-{row['id']}"
            group = groups.setdefault(key, {})
            group[kind] = row
            if kind == "media" and row["monitor_mode"] == "selected":
                try:
                    group["seasons"] = {
                        season for season in json.loads(row["seasons_json"]) if type(season) is int and season > 0
                    }
                except (TypeError, ValueError):
                    group["seasons"] = set()
            if row.get("default_season") == 0:
                group["rss_specials"] = True
    return groups


def _labels(group: dict, season: int | None = None) -> list[str]:
    labels = []
    if "media" in group and (season is None or (
        group["media"]["include_specials"] if season == 0 else
        "seasons" not in group or season in group["seasons"]
    )):
        labels.append("media")
    if "watchlist" in group and season != 0:
        labels.append("watchlist")
    if "rss" in group and (season != 0 or group.get("rss_specials")):
        labels.append("rss")
    return labels


def _profile(key: str, group: dict, facts: dict) -> dict:
    row = group.get("media") or group.get("watchlist") or group["rss"]
    identity = row["tmdb_id"]
    cover = row if row.get("poster_key") else group.get("watchlist", {})
    poster = facts.get("poster_key") or cover.get("poster_key")
    return {
        "key": key, "tmdb_id": identity, "title": row.get("title") or facts.get("title") or row.get("name"),
        "provider": "tmdb" if identity else row.get("provider", ""),
        "external_id": identity or row.get("external_id", ""),
        "poster_provider": "tmdb" if facts.get("poster_key") else cover.get("provider", "tmdb"),
        "poster_key": poster or "", "sources": _labels(group),
    }


def _platform_times(start: date, end: date, today: date) -> dict:
    """仅显示同作品同日平台发布的明确时间，不将免费进度外推为首播时间。"""
    times: dict = defaultdict(list)
    monday = today - timedelta(days=today.weekday())
    if start > monday + timedelta(days=6) or end < monday:
        return times
    try:
        week = get_calendar_service().get_week(cache_only=True)
    except SourceUnavailable:
        return times
    for day in week["days"]:
        for card in day["items"]:
            if card.get("stale") or not card.get("tmdb_id"):
                continue
            for event in card.get("events", []):
                if event.get("update_time") and event["date"] == day["date"]:
                    audience = {"free": "免费", "member": "会员"}.get(event.get("audience"), "")
                    hint = f"{card['source_name']}{audience} {event['update_time']}"
                    times[str(card["tmdb_id"]), day["date"]].append(hint)
    return times


def _episode_state(facts: dict, position: tuple, download: dict, episode: dict, today: str) -> str:
    if position in facts.get("inventory", ()):
        return "present"
    if download:
        return download["phase"]
    air_date = episode.get("air_date", "")
    if air_date > today or (air_date == today and episode.get("aired") is False):
        return "upcoming"
    if air_date == today and episode.get("aired") is not True:
        return "today"
    return "missing" if air_date and facts.get("inventory_complete") else "unknown"


def _project(sources: dict, groups: dict, schedules: dict, start: date, end: date, today: date) -> dict:
    today_iso = today.isoformat()
    profiles, events, unscheduled, issues = {}, {}, [], []
    downloads = {(r["tmdb_id"], r["season"], r["episode"]): r for r in sources["downloads"]}
    times = _platform_times(start, end, today) if schedules else {}
    for key, group in groups.items():
        facts = schedules.get(key, {})
        profile = profiles[key] = _profile(key, group, facts)
        if not profile["tmdb_id"]:
            # 混合 RSS 的名称代表订阅源，不能当作一部尚未排期的剧。
            if "rss" not in group:
                unscheduled.append({"key": key, "reason": "未关联 TMDB 剧集"})
            continue
        if not facts:
            continue
        count = 0
        for episode in facts["episodes"]:
            season, number, day = episode["season"], episode["episode"], episode["air_date"]
            labels = _labels(group, season)
            if not labels:
                continue
            count += 1
            download = downloads.get((key, season, number), {})
            events[key, season, number, day] = {
                "key": key, "date": day, "season": season, "episode": number, "name": episode.get("name"),
                "sources": labels, "kind": "air", "times": list(dict.fromkeys(times.get((key, day), []))),
                "state": _episode_state(facts, (season, number), download, episode, today_iso),
                "request_id": download.get("request_id"),
            }
        if not count and facts.get("status") in ("Ended", "Canceled"):
            continue
        if facts["issues"]:
            issues.append({"key": key, "messages": facts["issues"]})
        elif not count:
            reason = "所选日期内暂无排期" if facts["schedule_complete"] else "本期未查到明确的播出日期"
            unscheduled.append({"key": key, "reason": reason})
    rss_names = {row["id"]: row["name"] for row in sources["rss"]}
    for entry in sources["entries"]:
        key = entry["tmdb_id"] or f"rss-{entry['rss_item_id']}"
        if key not in profiles:
            continue
        season, number = entry.get("season"), entry.get("episode")
        day = entry["published_at"][:10]
        linked = bool(profiles[key]["tmdb_id"] and season is not None and number is not None)
        # 只有同日、同剧、同季集才能合并。延后发布的资源保留自己的日期。
        event_key = (key, season, number, day) if linked else ("rss", entry["id"])
        if event_key not in events:
            download = downloads.get((key, season, number), {}) if linked else {}
            events[event_key] = {
                "key": key, "date": day, "season": season, "episode": number, "kind": "rss",
                "sources": ["rss"], "name": entry["title"],
                "state": _episode_state(schedules.get(key, {}), (season, number), download, {}, today_iso)
                if linked else "unknown", "request_id": download.get("request_id") or entry.get("request_id"),
            }
        event = events[event_key]
        rss_id = entry["rss_item_id"]
        if entry_id := entry.get("poster_entry_id"):
            posters = event.setdefault("poster_candidates", {})
            posters[rss_id] = [entry_id, *posters.pop(rss_id, [])][:_POSTER_LIMIT]
        if not linked:
            event.update({k: entry[k] for k in ("release_title", "release_episode", "resolution") if entry.get(k)})
        if "rss" not in event["sources"]:
            event["sources"].append("rss")
        event["rss_id"] = rss_id
        event["published_at"] = entry["published_at"]
        event["rss_count"] = event.get("rss_count", 0) + 1
        release = event.setdefault("rss_releases", {}).setdefault(rss_id, {
            "id": rss_id, "name": rss_names[rss_id], "count": 0,
        })
        release["published_at"] = entry["published_at"]
        release["count"] += 1
    for event in events.values():
        if releases := event.get("rss_releases"):
            event["rss_releases"] = list(releases.values())
        if posters := event.pop("poster_candidates", None):
            feeds = list(reversed(posters.values()))
            # 优先更换来源，再尝试同来源的其它发布。
            candidates = [entries[0] for entries in feeds]
            candidates.extend(entry for entries in feeds for entry in entries[1:])
            candidates = candidates[:_POSTER_LIMIT]
            event["poster_entry_id"] = candidates[0]
            if len(candidates) > 1:
                event["poster_fallback_ids"] = candidates[1:]
    return {
        "start": start.isoformat(), "end": end.isoformat(), "today": today_iso, "series": profiles,
        "events": list(events.values()), "unscheduled": unscheduled,
        "pending": sum(key.isdigit() and key not in schedules for key in groups),
        "issues": issues,
    }


@dataclass
class _WindowReads:
    expires_at: float
    requested: frozenset = frozenset()
    complete: bool = False
    tasks: dict[tuple, Future] = field(default_factory=dict)


class SubscriptionCalendar:
    """每实例共享少量在途读取。翻页或关页后不排队拉取剩余剧目。"""

    def __init__(self):
        self.poster_slots = asyncio.Semaphore(2)
        self._pool = ThreadPoolExecutor(max_workers=_PARALLEL, thread_name_prefix="subscription-calendar")
        self._lock = threading.Lock()
        self._windows: dict[tuple, _WindowReads] = {}

    def close(self):
        self._pool.shutdown(cancel_futures=True)

    def snapshot(self, view: str, day: str, *, refresh: bool = False) -> dict[str, Any]:
        start, end, today = calendar_window(view, day)
        sources = calendar_sources(start.isoformat(), end.isoformat())
        groups = _series(sources)
        revision = config.capture_runtime_config_snapshot().effective_digest
        now = time.monotonic()
        scope = (revision, start, end)
        keys = [
            (identity, bool(_labels(group, 0)), tuple(sorted(group.get("seasons", ()))))
            for identity, group in groups.items() if identity.isdigit()
        ]
        requested = frozenset(keys)
        with self._lock:
            self._windows = {
                key: window for key, window in self._windows.items()
                if (key == scope and not window.complete) or window.expires_at > now
                or any(not task.done() for task in window.tasks.values())
            }
            window = self._windows.setdefault(scope, _WindowReads(now + _CACHE_SECONDS))
            window.tasks = {
                key: task for key, task in window.tasks.items()
                if not task.done() or (key in requested and not refresh)
            }
            if refresh or window.requested != requested:
                window.requested = requested
                window.complete = False
            if not window.complete:
                # 轮询仍在推进时保留已读批次，避免最早的剧过期后重新抢占名额。
                window.expires_at = now + _CACHE_SECONDS
            slots = _PARALLEL - sum(
                not task.done() for cached in self._windows.values() for task in cached.tasks.values()
            )
            current = {}
            for key in keys:
                identity, include_specials, selected_seasons = key
                if key not in window.tasks and slots > 0:
                    window.tasks[key] = self._pool.submit(
                        read_series_schedule, identity, start, end,
                        include_specials=include_specials, selected_seasons=selected_seasons,
                    )
                    slots -= 1
                if key in window.tasks:
                    current[key] = window.tasks[key]
        if current:
            wait(current.values(), timeout=0.25)
        ready = {}
        for key, task in current.items():
            if not task.done():
                continue
            identity = key[0]
            if exc := task.exception():
                logger.warning("追更日历单剧读取失败 tmdb=%s type=%s", identity, type(exc).__name__)
                ready[identity] = {"episodes": [], "schedule_complete": False, "issues": ["暂时无法读取排期和库存"]}
            else:
                ready[identity] = task.result()
        if len(ready) == len(keys):
            with self._lock:
                if (not window.complete and window.requested == requested and
                        all(window.tasks.get(key) is task for key, task in current.items())):
                    window.complete = True
                    window.expires_at = time.monotonic() + _CACHE_SECONDS
        return _project(sources, groups, ready, start, end, today)
