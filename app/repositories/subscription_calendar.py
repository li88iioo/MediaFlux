"""个人追更日历的本地来源快照。"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date
from typing import Any

from app import database as db
from app.discovery.calendar.posters import mikan_episode_id
from app.modules.media_identity import build_media_key, normalize_tmdb_id
from app.repositories.download_requests import (
    download_target_backends,
    download_target_unsettled_sql,
    safe_download_text,
)
from app.repositories.rss import rss_publication_time
from app.repositories.media_subscriptions import (
    _delivery_phase,
    media_admission_receipt,
)

_POSTER_KEY = re.compile(r"(?!//)[A-Za-z0-9._/-]{1,300}")
_BACKEND_STATUS = {"qb": "qb_status", "guangya": "gy_status"}
_PHASE_PRIORITY = {"downloading": 1, "processing": 2, "failed": 3, "review": 4}

_REQUEST_FACTS = (
    "r.id AS request_id,r.status AS request_status,r.targets,r.qb_status,r.gy_status,"
    "r.organize_started,r.organize_status,r.strm_status,r.local_import_status,"
    "r.attention_cleared_at,'' AS request_error,"
    "(" + download_target_unsettled_sql("'qb'") + ") AS qb_unsettled,"
    "(" + download_target_unsettled_sql("'guangya'") + ") AS guangya_unsettled"
)


def _tmdb_id(value: object) -> str:
    try:
        return normalize_tmdb_id(value)
    except ValueError:
        return ""


def _poster_key(value: str | None) -> str:
    key = value or ""
    return key if _POSTER_KEY.fullmatch(key) and ".." not in key.split("/") else ""


def _episode_identity(
    tmdb_id: object, key: str | None, season: int | None, episode: int | None,
) -> tuple[str, int | None, int | None]:
    identity = _tmdb_id(tmdb_id)
    if not key:
        return identity, None, None
    if identity and type(season) is int and type(episode) is int:
        try:
            if key == build_media_key(identity, "tv", season, episode):
                return identity, season, episode
        except ValueError:
            pass
    return "", None, None


def _rss_payload(raw: str) -> dict:
    try:
        fields = json.loads(raw) if raw else {}
    except (ValueError, RecursionError):
        return {}
    return fields if isinstance(fields, dict) else {}


def calendar_poster_episode(entry_id: int) -> str:
    """由本地条目反查公开页面，不向浏览器返回下载标识或订阅地址。"""
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT e.payload FROM rss_entries e JOIN rss_items i ON i.id=e.rss_item_id WHERE e.id=?",
            (entry_id,),
        ).fetchone()
    return mikan_episode_id(_rss_payload(row["payload"]).get("link")) if row else ""


def _release_display(row: sqlite3.Row, title: str) -> dict:
    """沿用 RSS 刷新时已解析的字段。仅用于排版，不能作为季集身份。"""
    payload = _rss_payload(row["payload"])
    display = {}
    if mikan_episode_id(payload.get("link")):
        display["poster_entry_id"] = row["id"]
    name = payload.get("series_title")
    if isinstance(name, str) and name and name in title:
        display["release_title"] = safe_download_text(name, fallback="")
    number = payload.get("episode")
    if isinstance(number, str) and re.fullmatch(r"(?:S[0-9]{1,2})?E[0-9]{1,4}(?:-E[0-9]{1,4})?", number):
        display["release_episode"] = number
    resolution = payload.get("resolution")
    if isinstance(resolution, str) and re.fullmatch(r"\d{3,4}[pi]", resolution):
        display["resolution"] = resolution
    return display


def _read_entries(conn: sqlite3.Connection, start: date, end: date) -> list[dict[str, Any]]:
    earliest = date.fromordinal(max(date.min.toordinal(), start.toordinal() - 1)).isoformat()
    latest = date.fromordinal(min(date.max.toordinal(), end.toordinal() + 1)).isoformat()
    rows = conn.execute(
        "WITH dated AS MATERIALIZED ("
        "SELECT id,calendar_published_at(pub_date) AS published_at FROM rss_entries WHERE pub_date<>'' "
        "AND (trim(pub_date) NOT GLOB '[0-9][0-9][0-9][0-9]-*' OR substr(trim(pub_date),1,10) BETWEEN ? AND ?)"
        ") SELECT e.id,e.rss_item_id,e.title,e.payload,e.status,e.download_request_id AS request_id,"
        "m.tmdb_id,m.media_key,m.season,m.episode,d.published_at "
        "FROM dated d JOIN rss_entries e ON e.id=d.id JOIN rss_items i ON i.id=e.rss_item_id "
        "LEFT JOIN rss_entry_media m ON m.rss_entry_id=e.id "
        "WHERE substr(d.published_at,1,10) BETWEEN ? AND ? ORDER BY d.published_at,e.id",
        (earliest, latest, start.isoformat(), end.isoformat()),
    )
    result = []
    for row in rows:
        tmdb_id, season, episode = _episode_identity(row["tmdb_id"], row["media_key"], row["season"], row["episode"])
        title = safe_download_text(row["title"], fallback="RSS 发布")
        result.append({
            "id": row["id"], "rss_item_id": row["rss_item_id"], "title": title,
            **_release_display(row, title),
            "tmdb_id": tmdb_id, "season": season, "episode": episode, "status": row["status"],
            "request_id": row["request_id"], "published_at": row["published_at"],
        })
    return result


def _read_rss(conn: sqlite3.Connection, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    subjects: dict[int, dict[str, int | None]] = {}
    for row in conn.execute(
        "SELECT DISTINCT e.rss_item_id,calendar_entry_tmdb(m.tmdb_id,m.media_key,m.season,m.episode) AS tmdb_id "
        "FROM rss_entry_media m JOIN rss_entries e ON e.id=m.rss_entry_id "
        "LEFT JOIN rss_media_bindings b ON b.rss_item_id=e.rss_item_id "
        "WHERE b.rss_item_id IS NULL AND m.tmdb_id<>''",
    ):
        if row["tmdb_id"]:
            subjects.setdefault(row["rss_item_id"], {})[row["tmdb_id"]] = None
    for entry in entries:
        subjects.setdefault(entry["rss_item_id"], {})[entry["tmdb_id"]] = None

    result = []
    for row in conn.execute(
        "SELECT i.id,i.name,i.enabled,b.tmdb_id,b.default_season FROM rss_items i "
        "LEFT JOIN rss_media_bindings b ON b.rss_item_id=i.id ORDER BY i.id",
    ):
        rule_subjects = subjects.get(row["id"], {})
        if bound := _tmdb_id(row["tmdb_id"]):
            rule_subjects[bound] = row["default_season"]
        name = safe_download_text(row["name"], fallback="RSS 规则")
        for tmdb_id, season in sorted((rule_subjects or {"": None}).items()):
            result.append({
                "id": row["id"], "name": name, "enabled": bool(row["enabled"]),
                "tmdb_id": tmdb_id, "default_season": season,
            })
    return result


def _calendar_download_phase(row: sqlite3.Row, target: str) -> str:
    if row["entry_status"] == "skipped" or row["request_status"] == "skipped":
        return ""
    request_targets = download_target_backends(row["targets"])
    status = row[_BACKEND_STATUS[target]]
    if request_targets and target not in request_targets and not status:
        return ""
    receipt = media_admission_receipt(row, target=target)
    receipt["request_targets"] = row["targets"]
    phase, _ = _delivery_phase(receipt, target)
    if phase in {"manual_review", "postprocess_review", "postprocess_confirmation"}:
        return "review"
    if phase in {"failed", "postprocess_failed"}:
        return "failed"
    if phase in {"completed", "cancelled"}:
        return ""
    if status == "completed" and row[f"{target}_unsettled"]:
        return "processing"
    if phase != "organize_skipped" and (
        status in {"submitted", "downloading"}
        or (not row["qb_status"] and not row["gy_status"] and row["request_status"] in {"submitted", "downloading"})
    ):
        return "downloading"
    return ""


def _read_downloads(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    admissions = conn.execute(
        "WITH latest AS (SELECT MAX(a.id) AS id FROM media_download_admissions a "
        "JOIN media_subscriptions s ON s.id=a.subscription_id "
        "WHERE s.deleted_at IS NULL AND s.media_type='tv' AND a.media_type='tv' "
        "GROUP BY a.subscription_id,a.media_key,a.target_scope) "
        "SELECT a.subscription_id AS source_id,a.tmdb_id,a.media_key,a.season,a.episode,"
        "a.target_scope,a.status AS admission_status,a.retry_parent_id,NULL AS entry_status," + _REQUEST_FACTS + " "
        "FROM latest JOIN media_download_admissions a ON a.id=latest.id "
        "LEFT JOIN download_requests r ON r.id=a.request_id ORDER BY a.id",
    ).fetchall()
    rss = conn.execute(
        "SELECT e.rss_item_id AS source_id,m.tmdb_id,m.media_key,m.season,m.episode,"
        "e.download_backend AS target_scope,e.status AS entry_status," + _REQUEST_FACTS + " "
        "FROM rss_entry_media m JOIN rss_entries e ON e.id=m.rss_entry_id "
        "JOIN rss_items i ON i.id=e.rss_item_id JOIN download_requests r ON r.id=e.download_request_id "
        "WHERE m.media_key<>'' ORDER BY r.id,e.status<>'skipped',e.id",
    ).fetchall()

    downloads: dict[tuple[str, int, int], tuple[int, str]] = {}
    for rows in (admissions, rss):
        latest_by_target = {}
        for row in rows:
            tmdb_id, season, episode = _episode_identity(row["tmdb_id"], row["media_key"], row["season"], row["episode"])
            if season is None or episode is None:
                continue
            targets = download_target_backends(row["target_scope"] or row["targets"])
            for target in targets or tuple(_BACKEND_STATUS):
                latest_by_target[row["source_id"], tmdb_id, season, episode, target] = row
        for (_, tmdb_id, season, episode, target), row in latest_by_target.items():
            request_id = row["request_id"]
            if not request_id:
                continue
            identity = tmdb_id, season, episode
            previous_id, previous_phase = downloads.get(identity, (0, ""))
            if request_id < previous_id:
                continue
            phase = _calendar_download_phase(row, target)
            # 最新请求已结束时也覆盖原回执，旧错误不能复活为当前提示。
            if request_id > previous_id or _PHASE_PRIORITY.get(phase, 0) > _PHASE_PRIORITY.get(previous_phase, 0):
                downloads[identity] = request_id, phase
    return [
        {"tmdb_id": tmdb_id, "season": season, "episode": episode, "request_id": request_id, "phase": phase}
        for (tmdb_id, season, episode), (request_id, phase) in sorted(downloads.items()) if phase
    ]


def calendar_sources(start: str, end: str) -> dict[str, list[dict[str, Any]]]:
    """按北京时间闭区间读 RSS 发布，并读取当前订阅、收藏与下载事实。"""
    first, last = date.fromisoformat(start), date.fromisoformat(end)
    if first.isoformat() != start or last.isoformat() != end or first > last:
        raise ValueError("日历日期必须为 YYYY-MM-DD，且开始日期不得晚于结束日期")
    with db.get_conn() as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        conn.create_function("calendar_published_at", 1, rss_publication_time, deterministic=True)
        conn.create_function("calendar_entry_tmdb", 4, lambda *args: _episode_identity(*args)[0], deterministic=True)
        media = [dict(row) for row in conn.execute(
            "SELECT id,tmdb_id,title,year,poster_key,enabled,monitor_mode,seasons_json,include_specials "
            "FROM media_subscriptions WHERE deleted_at IS NULL AND media_type='tv' ORDER BY id",
        )]
        watchlist = [dict(row) for row in conn.execute(
            "SELECT w.id,w.provider,w.external_id,w.title,w.year,w.poster_key,"
            "CASE WHEN w.provider='tmdb' THEN w.external_id ELSE coalesce(m.tmdb_id,'') END AS tmdb_id "
            "FROM media_watchlist w LEFT JOIN media_external_ids m ON m.provider=w.provider "
            "AND m.external_id=w.external_id AND m.media_type=w.media_type AND m.confirmed=1 "
            "WHERE w.media_type='tv' ORDER BY w.id",
        )]
        entries = _read_entries(conn, first, last)
        rss = _read_rss(conn, entries)
        downloads = _read_downloads(conn)

    for row in media + watchlist:
        row["tmdb_id"] = _tmdb_id(row["tmdb_id"])
        row["title"] = safe_download_text(row["title"], fallback="剧集")
        row["poster_key"] = _poster_key(row["poster_key"])
    for row in media:
        row["enabled"] = bool(row["enabled"])
        row["include_specials"] = bool(row["include_specials"])
    return {"media": media, "watchlist": watchlist, "rss": rss, "entries": entries, "downloads": downloads}
