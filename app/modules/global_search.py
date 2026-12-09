"""全局搜索聚合：本地媒体、Discovery、订阅、下载与整理日志。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import unicodedata
from urllib.parse import quote_plus, urlencode

from app import config as app_config
from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.repositories import rss as rss_repo
from app.clients.base import MediaItem
from app.discovery.search import discovery_provider_names, get_discovery_search_service
from app.logger import get_logger
from app.routes.discovery_image import encode_poster_token
from app.services import search_media_servers
from app.discovery.models import normalize_search_query

logger = get_logger(__name__)


def _type_label(value: str) -> str:
    return {
        "movie": "电影",
        "series": "剧集",
        "episode": "单集",
        "tv": "剧集",
    }.get((value or "").strip().lower(), (value or "媒体"))


def _section(key: str, title: str, target_url: str, items: list[dict], error: str = "") -> dict:
    return {
        "key": key,
        "title": title,
        "target_url": target_url,
        "items": items,
        "error": error,
    }


def _media_search_warning(failed_sources: list[str], *, partial: bool) -> str:
    if not failed_sources:
        return ""
    label = "部分媒体源暂未完成" if partial else "该来源暂时不可用"
    return f"{label}（{'、'.join(dict.fromkeys(failed_sources))}）"


_MEDIA_SECTION_LIMIT = 16
_LOCAL_MEDIA_SOURCE_FETCH_LIMIT = _MEDIA_SECTION_LIMIT * 2
_SUBSCRIPTION_RESULT_LIMIT = 8


def _series_id(item: MediaItem) -> str:
    item_type = (item.type or "").casefold()
    series_id = (item.series_id or "").strip()
    if not series_id and item_type in {"series", "tv"}:
        series_id = (item.id or "").strip()
    return series_id


def _series_title_key(item: MediaItem) -> str:
    item_type = (item.type or "").casefold()
    title = (
        item.series_name if item_type == "episode" else item.display_name
    ).strip()
    return "".join(
        char for char in unicodedata.normalize("NFKC", title).casefold()
        if char.isalnum()
    )


def _series_identity(item: MediaItem) -> str:
    series_id = _series_id(item)
    if series_id:
        return f"id:{series_id}"
    title_key = _series_title_key(item)
    return f"title:{title_key}" if title_key else ""


def _local_media_payload(item: MediaItem, source: dict) -> dict | None:
    """把本地单集提升为剧集卡片，避免搜索结果被多集重复占满。"""
    item_type = (item.type or "").casefold()
    is_episode = item_type == "episode"
    is_series = is_episode or item_type in {"series", "tv"}
    title = (item.series_name if is_episode else item.display_name).strip()
    if not title:
        # 没有剧名的孤立 Episode 无法安全归并，宁可不展示错误的单集卡片。
        return None
    server_name = str(source.get("server_name", "") or "媒体服务器")
    provider = str(source.get("server_type", "") or "media").strip().lower()
    type_label = "剧集" if is_series else _type_label(item.type)
    return {
        "title": title,
        "subtitle": " · ".join(part for part in (server_name, item.year) if part),
        "meta": type_label,
        "url": (
            item.series_web_url if is_episode else item.web_url
        ) or source.get("web_url", ""),
        "resource_url": f"/discovery?q={quote_plus(title)}",
        "image_url": item.primary_image,
        "external": True,
        "provider": provider,
        "source_label": server_name,
        "type_label": type_label,
        "year": (item.year or ""),
        "is_local": True,
        "is_episode": False,
        "series_name": title if is_series else (item.series_name or ""),
        "episode_context": "",
        # 单集简介属于具体分集，折叠成剧集卡片后不能继续冒充整部剧简介。
        "overview": "" if is_episode else (item.overview or ""),
        "original_title": (
            "" if is_series else (
                (item.name or "") if item.name != item.display_name else ""
            )
        ),
        "rating": None,
        "rating_source": "",
    }


def _present_value(row, key: str, default=""):
    """读取字段并把缺失与数据库 NULL 都视为默认值，避免 None 以文本参与搜索。"""
    try:
        value = row[key]
    except (KeyError, IndexError, TypeError):
        value = default
    return default if value is None else value


def _local_section(query: str) -> dict:
    sources = search_media_servers(query, limit=_LOCAL_MEDIA_SOURCE_FETCH_LIMIT)
    items: list[dict] = []
    failed_sources = []
    for source in sources:
        if source.get("error"):
            failed_sources.append(str(source.get("server_name") or source.get("server_type") or "媒体服务器"))
        raw_items = list(source.get("items", []))
        real_series_ids = {
            _series_id(item) for item in raw_items
            if str(item.type or "").casefold() in {"series", "tv"}
            and _series_id(item)
        }
        real_series_titles = {
            _series_title_key(item) for item in raw_items
            if str(item.type or "").casefold() in {"series", "tv"}
            and _series_title_key(item)
        }
        source_items: list[dict] = []
        seen_series: set[str] = set()
        for item in raw_items:
            payload = _local_media_payload(item, source)
            if payload is None:
                continue
            item_type = str(item.type or "").casefold()
            if item_type not in {"episode", "series", "tv"}:
                source_items.append(payload)
                continue

            if item_type == "episode":
                series_id = _series_id(item)
                title_key = _series_title_key(item)
                # 若真实 Series 同时返回，只保留它；否则用第一集提升出剧集卡片。
                if (
                    (series_id and series_id in real_series_ids)
                    or (not series_id and title_key in real_series_titles)
                ):
                    continue
            identity = _series_identity(item)
            if not identity or identity in seen_series:
                continue
            seen_series.add(identity)
            source_items.append(payload)
        items.extend(source_items)
    error = _media_search_warning(failed_sources, partial=bool(items) or len(failed_sources) < len(sources))
    return _section(
        "local", "本地媒体", f"/media/recent?q={quote_plus(query)}", items[:_MEDIA_SECTION_LIMIT], error
    )


def _discovery_section(query: str) -> dict:
    result = get_discovery_search_service().search(query, 1, discovery_provider_names())
    items = []
    for card in result.items[:_MEDIA_SECTION_LIMIT]:
        poster_url = ""
        if card.poster_key:
            poster_url = (
                f"/discovery-poster/{card.provider}/"
                f"{encode_poster_token(card.provider, card.poster_key)}"
            )
        type_label = _type_label(card.media_type)
        detail_url = "/discovery?" + urlencode({
            "detail_provider": card.provider,
            "detail_type": card.media_type,
            "detail_id": card.external_id,
            "return_query": query,
        })
        items.append({
            "title": card.title,
            "subtitle": " · ".join(part for part in (card.provider.upper(), card.year) if part),
            "meta": type_label,
            "url": detail_url,
            "detail_url": detail_url,
            "resource_url": f"/discovery?q={quote_plus(card.title)}",
            "external_id": card.external_id,
            "media_type": card.media_type,
            "image_url": poster_url,
            "external": False,
            "provider": card.provider,
            "source_label": card.provider.upper(),
            "type_label": type_label,
            "year": (card.year or ""),
            "is_local": False,
            "overview": (card.overview or ""),
            "original_title": (card.original_title or ""),
            "rating": card.rating,
            "rating_source": (card.rating_source or ""),
        })
    source_labels = {"douban": "豆瓣", "tmdb": "TMDB", "bangumi": "Bangumi"}
    failed_sources = [source_labels.get(str(error.get("provider") or ""), "探索来源") for error in result.errors]
    error = _media_search_warning(failed_sources, partial=bool(result.providers_succeeded)) if failed_sources else ""
    return _section(
        "discovery", "影视探索", f"/discovery?q={quote_plus(query)}", items, error
    )


def _rss_matches(query: str) -> list[dict]:
    folded = query.casefold()
    items = []
    for row in rss_repo.list_rss_subscriptions():
        haystack = " ".join(str(_present_value(row, key, "")) for key in (
            "name", "urls", "parser", "exclude_keywords"
        )).casefold()
        if folded not in haystack:
            continue
        enabled = bool(_present_value(row, "enabled", 0))
        parser = str(_present_value(row, "parser", "RSS") or "RSS").upper()
        action = str(_present_value(row, "action", "subscribe") or "subscribe").lower()
        method = str(_present_value(row, "download_method", "") or "").lower()
        rules = ["自动下载" if action == "download" else "仅订阅"]
        if method:
            rules.append({"qb": "QB", "guangya": "光鸭"}.get(method, method.upper()))
        excluded = str(_present_value(row, "exclude_keywords", "") or "").strip()
        if excluded:
            rules.append(f"排除 {excluded}")
        items.append({
            "title": str(_present_value(row, "name", "未命名订阅")),
            "subtitle": "已启用" if enabled else "已停用",
            "meta": parser,
            "url": f"/rss?subscription_id={row['id']}#rss",
            "image_url": "",
            "external": False,
            "provider": parser.lower(),
            "source_label": f"RSS 订阅 · {parser}",
            "subscription_type": "rss",
            "enabled": enabled,
            "parser": parser,
            "rules": rules,
            "last_refreshed_at": str(_present_value(row, "last_refreshed_at", "") or ""),
        })
        if len(items) >= _SUBSCRIPTION_RESULT_LIMIT:
            break
    return items


def _media_subscription_matches(query: str) -> list[dict]:
    items = []
    for row in media_subscriptions_repo.list_media_subscriptions(
        title_query=query, limit=_SUBSCRIPTION_RESULT_LIMIT,
    ):
        enabled = bool(row["enabled"])
        provider = str(row["provider"] or "tmdb")
        items.append({
            "title": row["title"] or row["original_title"] or "未命名媒体",
            "subtitle": "已启用" if enabled else "已停用",
            "url": f"/rss?media_subscription_id={row['id']}#media",
            "image_url": "",
            "external": False,
            "provider": provider,
            "source_label": f"媒体追更 · {provider.upper()}",
            "subscription_type": "media",
            "enabled": enabled,
            "rules": [part for part in (_type_label(row["media_type"]), row["year"]) if part],
        })
    return items


def _subscriptions_section(query: str) -> dict:
    items = []
    unavailable = []
    for label, load in (("媒体追更", _media_subscription_matches), ("RSS 订阅", _rss_matches)):
        try:
            items.extend(load(query))
        except Exception as exc:
            logger.warning("全局搜索订阅来源失败 source=%s type=%s", label, type(exc).__name__)
            unavailable.append(label)
    error = f"{'、'.join(unavailable)}暂时不可用" if unavailable else ""
    return _section("rss", "订阅", "/rss", items, error)


def _progress_percent(value) -> int:
    try:
        progress = float(value or 0)
    except (TypeError, ValueError):
        progress = 0.0
    if progress > 1:
        progress /= 100
    return round(max(0.0, min(progress, 1.0)) * 100)


def _download_logs_url(query: str) -> str:
    return f"/downloads?view=logs&keyword={quote_plus(query)}"


def _organize_logs_url(query: str) -> str:
    return f"/logs?q={quote_plus(query)}"


def _downloads_section(query: str) -> dict:
    rows = download_requests_repo.list_download_logs(keyword=query, limit=8, offset=0)
    target_url = _download_logs_url(query)
    items = []
    status_labels = {
        "submitting": "提交中", "submitted": "已提交", "downloading": "下载中",
        "success": "已完成", "completed": "已完成", "failed": "失败",
        "manual_review": "需人工确认", "queued": "等待中",
    }
    source_labels = {"qb": "qBittorrent", "guangya": "光鸭", "guangya_share": "光鸭分享转存"}
    for row in rows:
        source = str(_present_value(row, "source", "download") or "download").lower()
        status = str(_present_value(row, "status", "submitted") or "submitted").lower()
        items.append({
            "title": str(_present_value(row, "title", "未命名任务") or "未命名任务"),
            "subtitle": source_labels.get(source, source.upper()),
            "meta": status_labels.get(status, status),
            "url": target_url,
            "image_url": "",
            "external": False,
            "provider": source,
            "source_label": source_labels.get(source, source.upper()),
            "status": status,
            "status_label": status_labels.get(status, status),
            "progress_percent": _progress_percent(_present_value(row, "progress", 0)),
            "path": str(_present_value(row, "path", "") or ""),
            "created_at": str(_present_value(row, "created_at", "") or ""),
            "error": str(_present_value(row, "error", "") or ""),
        })
    return _section("downloads", "下载任务", target_url, items)


def _logs_section(query: str) -> dict:
    rows = db.list_organize_timeline(keyword=query, limit=8, offset=0)
    target_url = _organize_logs_url(query)
    items = []
    for row in rows:
        title = str(
            _present_value(row, "current_name", "")
            or _present_value(row, "original_name", "")
            or _present_value(row, "title", "")
            or _present_value(row, "new_path", "")
            or _present_value(row, "original_path", "")
            or "整理记录"
        )
        status = str(_present_value(row, "raw_status") or _present_value(row, "status") or "unknown").lower()
        status_label = {
            "success": "成功", "failed": "失败", "running": "处理中",
            "pending": "等待中", "interrupted": "已中断", "rolled_back": "已回滚",
            "reverted": "已还原", "partial_failed": "部分失败",
            "revert_failed": "回滚失败", "deleted": "已删除",
        }.get(status, status)
        if status in {"failed", "partial_failed", "revert_failed"}:
            tone = "error"
        elif status in {"success", "rolled_back", "reverted", "deleted"}:
            tone = "success"
        else:
            tone = "neutral"
        path = str(_present_value(row, "new_path", "") or _present_value(row, "original_path", ""))
        items.append({
            "title": title,
            "subtitle": path,
            "meta": status_label,
            "url": target_url,
            "image_url": "",
            "external": False,
            "provider": "organize",
            "source_label": "整理记录",
            "status": status,
            "status_label": status_label,
            "tone": tone,
            "path": path,
            "created_at": str(_present_value(row, "created_at", "") or ""),
        })
    return _section("logs", "整理日志", target_url, items)


def build_global_search(value: str) -> dict:
    query = normalize_search_query(value)
    jobs = [
        ("local", lambda: _local_section(query)),
        ("rss", lambda: _subscriptions_section(query)),
        ("downloads", lambda: _downloads_section(query)),
        ("logs", lambda: _logs_section(query)),
    ]
    if app_config.get_bool("DISCOVERY_ENABLED"):
        jobs.insert(1, ("discovery", lambda: _discovery_section(query)))

    sections_by_key: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="global-search") as pool:
        futures = {key: pool.submit(loader) for key, loader in jobs}
        for key, _loader in jobs:
            try:
                sections_by_key[key] = futures[key].result()
            except Exception as exc:
                logger.warning("全局搜索来源失败 source=%s type=%s", key, type(exc).__name__)
                title = {
                    "local": "本地媒体",
                    "discovery": "影视探索",
                    "rss": "订阅",
                    "downloads": "下载任务",
                    "logs": "整理日志",
                }[key]
                target = {
                    "local": f"/media/recent?q={quote_plus(query)}",
                    "discovery": f"/discovery?q={quote_plus(query)}",
                    "rss": "/rss",
                    "downloads": _download_logs_url(query),
                    "logs": _organize_logs_url(query),
                }[key]
                sections_by_key[key] = _section(key, title, target, [], "该来源暂时不可用")

    sections = [sections_by_key[key] for key, _loader in jobs]
    section_map = {section["key"]: section for section in sections}
    media_items = list(section_map.get("local", {}).get("items", []))
    media_items.extend(section_map.get("discovery", {}).get("items", []))
    counts = {
        "media": len(media_items),
        "rss": len(section_map.get("rss", {}).get("items", [])),
        "downloads": len(section_map.get("downloads", {}).get("items", [])),
        "logs": len(section_map.get("logs", {}).get("items", [])),
    }
    return {
        "query": query,
        "sections": sections,
        "section_map": section_map,
        "media_items": media_items,
        "top_match": media_items[0] if media_items else None,
        "counts": counts,
        "total_count": sum(counts.values()),
    }
