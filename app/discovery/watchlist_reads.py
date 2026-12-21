"""收藏剧集的排期与库存读取；用收藏编号固定范围，按 TMDB 身份合并请求。"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any
from uuid import uuid4

from app.clients.tmdb import (
    TMDBClient,
    TMDBReadBudgetExceeded,
    bounded_tmdb_reads,
    close_tmdb_client,
)
from app.discovery.cache import DiscoveryCache
from app.discovery.calendar.service import calendar_dates
from app.discovery.models import (
    ProviderError,
    ProviderInvalidResponse,
    ProviderRateLimited,
)
from app.modules.media_identity import normalize_audit_date, normalize_tmdb_id
from app.repositories import discovery as repo

_PAGE_SIZE = 16  # 与已有 TMDB 单次有界读取预算一致。
_STOP_SECONDS = 30.0
_COVERED = {"verified", "present", "missing", "updates_available", "up_to_date"}
_RETRYABLE = {"pending", "rate_limited", "request_budget", "unavailable", "timeout", "cancelled",
              "not_configured", "authentication"}
_MISSING_CHECKPOINTS = DiscoveryCache()
_MISSING_CHECKPOINT_TTL_SECONDS = 900
_MISSING_CHECKPOINT_PREFIX = "discovery:watchlist-missing:"


def _watchlist_page(watchlist_ids, limit, before_number):
    if type(limit) is not int or not 1 <= limit <= _PAGE_SIZE:
        raise ValueError("limit 必须是 1 到 16 的整数")
    if before_number is not None and (type(before_number) is not int or not 1 <= before_number < 2**63):
        raise ValueError("before_number 必须是有效的收藏编号")
    if watchlist_ids is None:
        rows = repo.list_media_watchlist(limit + 1, before_number=before_number, media_type="tv")
        return [(row["id"], row) for row in rows[:limit]], len(rows) > limit
    if (before_number is not None or not isinstance(watchlist_ids, list) or not 1 <= len(watchlist_ids) <= _PAGE_SIZE
            or any(type(number) is not int or not 1 <= number < 2**63 for number in watchlist_ids)):
        raise ValueError("watchlist_ids 须为 1 到 16 个有效收藏编号，不能与 before_number 并用")
    numbers = list(dict.fromkeys(watchlist_ids))
    rows_by_id = {row["id"]: row for row in repo.list_media_watchlist(len(numbers), watchlist_ids=numbers)}
    return [(number, rows_by_id.get(number)) for number in numbers], False


def _episode_marker(marker: object) -> dict[str, Any] | None:
    if not isinstance(marker, dict):
        return None
    season, episode = marker.get("season_number"), marker.get("episode_number")
    if type(season) is not int or season <= 0 or type(episode) is not int or episode <= 0:
        return None
    air_date = marker.get("air_date")
    if not isinstance(air_date, str) or len(air_date) != 10:
        return None
    try:
        parsed = date.fromisoformat(air_date)
    except ValueError:
        return None
    return {"season": season, "episode": episode, "air_date": parsed.isoformat(),
            "name": str(marker.get("name") or "").strip()[:160]}


def _airing_facts(detail: dict[str, Any], tmdb_id: str, start: str, end: str) -> dict[str, Any]:
    if str(detail.get("id")) != tmdb_id:
        raise ProviderInvalidResponse("TMDB 返回的作品标识与收藏不符")
    last = _episode_marker(detail.get("last_episode_to_air"))
    following = _episode_marker(detail.get("next_episode_to_air"))
    next_unlisted = "next_episode_to_air" in detail and detail["next_episode_to_air"] is None
    if last and last["air_date"] > end:
        # 源的已播进度已越过查询窗口，当前下一集标记也无法还原窗口结束时的排期。
        last = following = None
        next_unlisted = False
    elif following and (following["air_date"] < end or last and (
        following["air_date"] < last["air_date"]
        or (following["season"], following["episode"]) == (last["season"], last["episode"])
    )):
        following = None
    errors = {}
    if last is None:
        errors["latest_aired"] = "截至窗口结束日，缺少可核实的最近已播集或日期"
    if following is None and not next_unlisted:
        errors["next_episode"] = "下一集季集或排期日期未知"
    return {
        "status": "partial" if errors else "verified", "errors": errors,
        "coverage": {"latest_aired": "verified" if last else "unknown",
                     "next_episode": "scheduled" if following else "not_listed" if next_unlisted else "unknown"},
        "latest_aired": last, "next_episode": following,
        "recent_update": start <= last["air_date"] if last else None,
        "series_status": str(detail.get("status") or "").strip()[:60] or None,
    }


def _read_airing(groups, *, start, end, cancelled, admit_detail, publish):
    if not groups:
        return None
    with bounded_tmdb_reads(deadline_at=time.monotonic() + _STOP_SECONDS) as budget:
        client = TMDBClient()
        try:
            for tmdb_id, matches in groups.items():
                if cancelled and cancelled():
                    return {"reason": "cancelled"}
                if time.monotonic() >= budget.deadline_at or budget.requests >= budget.max_requests:
                    return {"reason": "request_budget"}
                if admit_detail is not None and (pause := admit_detail()) is not None:
                    for row in matches:
                        row.update(status="rate_limited", error="本地详情读取额度暂不可用，本项未请求 TMDB")
                    return pause
                try:
                    details = client.detail(tmdb_id, "tv")
                    facts = _airing_facts(details, tmdb_id, start, end)
                except TMDBReadBudgetExceeded:
                    return {"reason": "request_budget"}
                except ProviderRateLimited as exc:
                    for row in matches:
                        row.update(status="rate_limited", error="TMDB 请求受限，本项未取得详情")
                    return {"reason": "provider_rate_limit", "provider": "tmdb",
                            "retry_after_seconds": exc.retry_after or None}
                except ProviderError as exc:
                    facts = {"status": exc.code, "error": exc.safe_message}
                    if exc.code in {"not_configured", "authentication"}:
                        for row in matches:
                            row.update(facts)
                        return {"reason": exc.code, "provider": "tmdb"}
                if cancelled and cancelled():
                    return {"reason": "cancelled"}
                for row in matches:
                    row.update(facts)
                publish()
        finally:
            close_tmdb_client(client)
    return None


def _read_inventory(groups, cancelled):
    from app.services import batch_library_presence

    # 没有可核对年份时只对 ID 下结论；未映射的库存不能因缺少年份而被当作不存在。
    items = []
    for tmdb_id, matches in groups.items():
        item = {"tmdb_id": tmdb_id, "media_type": "tv"}
        year = matches[0]["year"]
        if len(matches) == 1 and len(year) == 4 and year.isascii() and year.isdigit() and 1900 <= int(year) <= 2099:
            item.update(title=matches[0]["title"], year=year)
        items.append(item)
    result = batch_library_presence(items, cancelled=cancelled)
    presence = {row["tmdb_id"]: row for row in result["data"]["items"]}
    source_unavailable = any(source["status"] == "unavailable" for source in result["data"]["sources"])
    for tmdb_id, matches in groups.items():
        item = presence.get(tmdb_id, {})
        status = item.get("library_status", "indeterminate")
        for row in matches:
            row.update(status=status, sources=item.get("sources", []))
            if status not in {"present", "missing"}:
                if source_unavailable:
                    row.update(retryable=True, error="部分媒体服务器暂不可用，尚未核实是否在库")
                else:
                    row["error"] = result.get("error") or "媒体库库存不完整或条目尚无可确认的身份"


def _read_missing(groups, *, as_of, reference_date, library_name, season_reads, cancelled, publish, checkpoint):
    from app.modules.episode_audit import check_identified_series_updates

    def project(result):
        for audit in result["data"]["items"]:
            status = audit["status"]
            if status == "pending":
                continue
            if audit["ok"] and (not audit.get("local_inventory_complete") or audit.get("unknown_air_date_count")
                                or audit.get("ignored_unknown_local")):
                status = "partial"
            fields = {key: audit.get(key) for key in (
                "local_episode_count", "local_inventory_complete", "expected_aired", "latest_aired", "latest_local",
                "missing_count", "missing_sample", "missing_sample_truncated", "unknown_air_date_count", "sources",
            )}
            source_unavailable = any(source["status"] == "unavailable" for source in fields["sources"] or ())
            if not audit["ok"] or not fields["local_inventory_complete"]:
                fields.update(missing_count=None, missing_sample=[], missing_sample_truncated=False)
            for row in groups[audit["requested_tmdb_id"]]:
                row.update(fields, status=status)
                if source_unavailable and status in {"unavailable", "inconclusive", "partial"}:
                    row.update(retryable=True, error="部分媒体服务器暂不可用，尚未完整核实目标库库存")
                elif status == "partial":
                    row["error"] = "播出日期、有效集号或目标库库存尚未完整核实"
                elif status not in _COVERED:
                    row["error"] = audit["summary"]

    def on_checkpoint(result):
        project(result)
        publish(result["data"].get("pause"))

    result, retry_order = check_identified_series_updates(
        [{"tmdb_id": tmdb_id, "title": matches[0]["title"][:120].strip() or tmdb_id} for tmdb_id, matches in groups.items()],
        as_of=as_of, reference_date=reference_date, library_name=library_name, season_reads=season_reads,
        cancelled=cancelled, checkpoint=on_checkpoint if checkpoint is not None else None,
    )
    project(result)
    return result["data"].get("pause"), retry_order


def _missing_scope(rows: list[dict[str, Any]], as_of: str, library_name: str) -> dict[str, Any]:
    return {"selection": [[row["id"], row.get("tmdb_id")] for row in sorted(rows, key=lambda item: item["id"])],
            "as_of": as_of, "library_name": library_name}


def _retry_rows(rows: list[dict[str, Any]], retry_order: list[str]) -> list[dict[str, Any]]:
    retry = [row for row in rows if row["status"] in _RETRYABLE or row.get("retryable")]
    if retry_order:
        # 预算到点时，从本轮尚未轮到的作品继续。
        order = {tmdb_id: index for index, tmdb_id in enumerate(retry_order)}
        retry.sort(key=lambda row: order.get(row.get("tmdb_id", ""), len(order)))
    return retry


def read_watchlist_updates(
    mode: str, watchlist_ids: list[int] | None, *, limit: int, before_number: int | None,
    as_of: str | None, library_name: str, resume_token: str = "", cancelled: Callable[[], bool] | None = None,
    checkpoint: Callable[[dict], None] | None = None, admit_detail: Callable[[], dict | None] | None = None,
) -> dict[str, Any]:
    if not isinstance(mode, str) or mode not in {"airing", "inventory", "missing"}:
        raise ValueError("mode 必须是 airing、inventory 或 missing")
    if (mode != "missing" and library_name) or (mode == "inventory" and as_of is not None):
        raise ValueError("指定库适用于缺集核对；在库状态只读取实时库存")
    if not isinstance(resume_token, str) or (resume_token and (
        mode != "missing" or watchlist_ids is None or not re.fullmatch(r"[0-9a-f]{32}", resume_token)
    )):
        raise ValueError("resume_token 必须来自缺集核对的 retry 参数")
    today = date.fromisoformat(calendar_dates()[0])
    end = normalize_audit_date(as_of, reference_date=today)
    if mode == "airing" and date.fromisoformat(end).toordinal() <= 6:
        raise ValueError("as_of 必须能覆盖完整七天")
    start = (date.fromisoformat(end) - timedelta(days=6)).isoformat() if mode == "airing" else ""
    selected, has_more = _watchlist_page(watchlist_ids, limit, before_number)
    mappings = repo.list_media_external_ids([
        (item["provider"], item["external_id"], item["media_type"])
        for _, item in selected if item is not None and item["provider"] != "tmdb" and item["media_type"] == "tv"
    ])
    rows: list[dict[str, Any]] = []
    groups: dict[str, list[dict[str, Any]]] = {}
    for number, item in selected:
        row: dict[str, Any] = {"id": number, "status": "pending"}
        rows.append(row)
        if item is None:
            row.update(status="not_found", error="该收藏记录已不存在")
            continue
        row.update({key: item[key] for key in ("provider", "external_id", "media_type", "title", "year")})
        if item["media_type"] != "tv":
            row.update(status="outside_scope", error="该收藏不属于剧集")
            continue
        mapping = mappings.get((item["provider"], item["external_id"], item["media_type"]))
        raw_id = item["external_id"] if item["provider"] == "tmdb" else (
            mapping["tmdb_id"] if mapping is not None and mapping["confirmed"] else ""
        )
        try:
            row["tmdb_id"] = tmdb_id = normalize_tmdb_id(raw_id)
        except ValueError:
            row.update(status="mapping_required", error="缺少已确认的 TMDB 剧集身份")
            continue
        groups.setdefault(tmdb_id, []).append(row)

    resume: dict[str, Any] = {"mode": mode}
    if mode != "inventory":
        resume["as_of"] = end
    if library_name:
        resume["library_name"] = library_name
    next_page = {**resume, "limit": limit, "before_number": rows[-1]["id"]} if has_more else None

    season_reads: dict[str, dict[str, Any]] = {}
    retry_order: list[str] = []
    checkpoint_scope = None
    checkpoint_expires_at = None
    if resume_token:
        stored = _MISSING_CHECKPOINTS.get(_MISSING_CHECKPOINT_PREFIX + resume_token)
        scope = _missing_scope(rows, end, library_name)
        cached = (stored.payload or {}).get("season_reads")
        if stored.status == "fresh" and stored.payload and stored.payload.get("scope") == scope and isinstance(cached, dict):
            season_reads = cached
            checkpoint_scope = scope
            checkpoint_expires_at = stored.expires_at

    def result(pause=None):
        checked = sum(row["status"] in _COVERED for row in rows)
        unresolved = len(rows) - checked
        remaining = _retry_rows(rows, retry_order)
        retry = {**resume, "watchlist_ids": [row["id"] for row in remaining]} if remaining else None
        if retry and checkpoint_scope is not None and checkpoint_scope == _missing_scope(remaining, end, library_name):
            retry["resume_token"] = resume_token
        complete = not unresolved and not has_more and pause is None
        counts = {"requested": len(rows), "verified": checked, "unresolved": unresolved,
                  "pending": sum(row["status"] == "pending" for row in rows)}
        items = [{**row, "error": "本项尚未读取"} if row["status"] == "pending" else dict(row) for row in rows]
        data = {"mode": mode, "items": items, "counts": counts,
                "complete": complete, "has_more": has_more, "next": next_page,
                "retry": retry,
                "pause": pause}
        if mode == "airing":
            for row in data["items"]:
                row.setdefault("coverage", {"latest_aired": "unknown", "next_episode": "unknown"})
                for key in ("latest_aired", "next_episode", "recent_update"):
                    row.setdefault(key, None)
            recent = sum(row.get("recent_update") is True for row in rows)
            older = sum(row.get("recent_update") is False for row in rows)
            counts.update(recent_updates=recent, latest_before_window=older, recent_unknown=len(rows) - recent - older)
            data.update(source="tmdb", window={"start": start, "end": end, "timezone": "Asia/Shanghai"})
            summary = f"{start} 至 {end}：窗口内更新 {recent} 部，最近已播早于窗口 {older} 部，未核实 {counts['recent_unknown']} 部"
            if unresolved > counts["recent_unknown"]:
                summary += f"；{unresolved - counts['recent_unknown']} 部下一集排期未核实"
        else:
            summary = f"本批 {len(rows)} 部收藏，核实 {checked} 部，未核实 {unresolved} 部"
            data.update(as_of=end if mode == "missing" else None, library_name=library_name)
        return {"ok": True, "status": "success" if complete else "partial", "partial": not complete,
                "summary": summary + ("；收藏还有下一页" if has_more else ""), "data": data}

    def publish(pause=None):
        if checkpoint is not None and not (cancelled and cancelled()):
            checkpoint(result(pause))

    publish()
    pause = None
    if mode == "airing":
        pause = _read_airing(groups, start=start, end=end, cancelled=cancelled, admit_detail=admit_detail, publish=publish)
    elif groups and not (cancelled and cancelled()):
        if mode == "inventory":
            _read_inventory(groups, cancelled)
        else:
            pause, retry_order = _read_missing(
                groups, as_of=end, reference_date=today, library_name=library_name, season_reads=season_reads,
                cancelled=cancelled, publish=publish, checkpoint=checkpoint,
            )
            remaining = _retry_rows(rows, retry_order)
            pending_ids = {row.get("tmdb_id") for row in remaining}
            pending_reads = {tmdb_id: state for tmdb_id, state in season_reads.items()
                             if tmdb_id in pending_ids and state.get("seasons")}
            if pending_reads:
                scope = _missing_scope(remaining, end, library_name)
                token = uuid4().hex
                # 续查可以追加季表，既有证据仍按首次保存时的有效期失效。
                if _MISSING_CHECKPOINTS.set_success(
                    _MISSING_CHECKPOINT_PREFIX + token, "tmdb",
                    {"scope": scope, "season_reads": pending_reads},
                    ttl_seconds=_MISSING_CHECKPOINT_TTL_SECONDS, stale_seconds=_MISSING_CHECKPOINT_TTL_SECONDS,
                    expires_no_later_than=checkpoint_expires_at,
                ):
                    checkpoint_scope, resume_token = scope, token
                else:
                    checkpoint_scope = None
            publish(pause)
    return result(pause)
