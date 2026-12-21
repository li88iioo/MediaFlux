"""缺集资源站候选的确定性质量排序与只读下载建议。"""
from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from datetime import date
from typing import Any

from app.indexers.models import IndexerMediaSearchRequest
from app.indexers.ranking import rank_media_identity
from app.indexers.release import parse_indexer_release_numbering
from app.modules.episode_mapping import (
    classify_episode_position,
    infer_release_episode_mapping,
)
from app.modules.media_preferences import (
    effective_preferences,
    resource_preference_match,
)
from app.modules.media_probe import release_dynamic_range_evidence
from app.modules.scraper import TMDBScraper
from app.modules.subtitle_identity import release_chinese_subtitles

_MAX_REASON_LENGTH = 80


def _safe_text(value: Any, maximum: int) -> str:
    return " ".join(str(value or "").split())[:maximum]


def _safe_nonnegative(value: Any, maximum: int = 10**9) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, min(int(value), maximum))
    except (TypeError, ValueError, OverflowError):
        return None


def _normalized_title(value: Any) -> str:
    return unicodedata.normalize("NFKC", _safe_text(value, 300)).casefold()


def _looks_like_season_pack(title: str, season: int) -> bool:
    escaped = str(season)
    patterns = (
        rf"(?<![a-z0-9])s\s*0*{escaped}(?!\d)",
        rf"\bseason\s*0*{escaped}(?!\d)",
        rf"第\s*0*{escaped}\s*季",
    )
    has_season = any(
        re.search(pattern, title, flags=re.IGNORECASE) for pattern in patterns
    )
    pack_marker = bool(
        re.search(
            r"complete|全集|全\s*\d+\s*[集話话]|season\s*pack|batch|合集",
            title,
            flags=re.IGNORECASE,
        )
    )
    return has_season and pack_marker


def _release_year(title: str) -> str:
    years = re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", title)
    return years[-1] if years else ""


def _range_airing_issue(context: dict, season: int, start: int, end: int) -> tuple[str, str] | None:
    """只读复用缺集审计时间线；标题合集范围不能越过已知播出事实。"""
    detail = context.get("season_detail")
    if not context.get("as_of") or not isinstance(detail, dict) or detail.get("season_number") != season:
        return None
    as_of = date.fromisoformat(context["as_of"])
    dates = {}
    for row in detail.get("episodes", []):
        number = row.get("episode_number")
        if type(number) is not int or not start <= number <= end:
            continue
        try:
            dates[number] = date.fromisoformat(str(row.get("air_date") or ""))
        except ValueError:
            continue
    if any(day > as_of for day in dates.values()):
        return "conflict", "标题合集范围包含截止核对日期仍未播出的集数，不作为缺集候选"
    if len(dates) != end - start + 1:
        return "unknown", "标题合集范围的播出记录不完整，尚不能核实覆盖目标；未核验文件清单"
    return None


def _episode_match(
    title: str,
    *,
    season: int,
    episode: int,
    media_title: str,
    mapping_context: dict[str, Any] | None = None,
    absolute_episode_offset: int | None = None,
) -> tuple[str, int, list[str], list[str]]:
    detail = (
        mapping_context.get("detail") if isinstance(mapping_context, dict) else None
    )
    # 没有媒体库审计时仍保留检索片名，让“片名.集号.清晰度”与索引阶段使用同一判据。
    if isinstance(detail, dict) and detail.get("name"):
        media_title = str(detail["name"])
    position = parse_indexer_release_numbering(title, media_title=media_title).verified_position(
        target_season=season, absolute_episode_offset=absolute_episode_offset,
    )
    if position is None:
        return "unknown", 20, ["发布名的季集编号不一致，需核对实际文件"], []
    source_season = position.get("season")
    source_episode = position.get("episode")
    source_end = position.get("episode_end") or source_episode
    season_detail = (
        mapping_context.get("season_detail")
        if isinstance(mapping_context, dict)
        else None
    )
    mapping = None
    end_mapping = None
    if isinstance(detail, dict) and isinstance(season_detail, dict):
        mapping = infer_release_episode_mapping(
            source_season=source_season,
            source_episode=source_episode,
            detail=detail,
            season_detail=season_detail,
            source_year=_release_year(title),
        )
        if source_end is not None and source_end != source_episode:
            end_mapping = infer_release_episode_mapping(
                source_season=source_season,
                source_episode=source_end,
                detail=detail,
                season_detail=season_detail,
                source_year=_release_year(title),
            )
    match = classify_episode_position(
        source_season=source_season,
        source_episode=source_episode,
        source_episode_end=source_end,
        source_season_end=position.get("season_end"),
        target_season=season,
        target_episode=episode,
        mapping=mapping,
        end_mapping=end_mapping,
    )
    label = f"S{season:02d}E{episode:02d}"
    if match.reason == "cross_season_pack":
        return "unknown", 20, [], [f"跨季合集，需核对文件清单是否包含 {label}"]
    is_season_pack = match.relation == "season" and _looks_like_season_pack(title, season)
    if isinstance(mapping_context, dict) and (match.relation == "range" or is_season_pack):
        start = mapping.target_episode if mapping and mapping.confidence >= 0.9 else source_episode
        end = end_mapping.target_episode if end_mapping and end_mapping.confidence >= 0.9 else source_end
        if is_season_pack and isinstance(season_detail, dict):
            start = 1
            end = max((row.get("episode_number", 0) for row in season_detail.get("episodes", [])
                       if type(row.get("episode_number")) is int), default=0)
        if start and end:
            issue = _range_airing_issue(mapping_context, season, start, end)
            if issue:
                relation, warning = issue
                return relation, -320 if relation == "conflict" else 20, [], [warning]
    if match.relation == "exact":
        if mapping is not None and mapping.confidence >= 0.9 and mapping.changed:
            reason = (
                f"发布位置 S{source_season:02d}E{source_episode:02d} 映射为 {label}"
            )
        else:
            reason = f"精确匹配 {label}"
        return "exact_episode", 220, [reason], []
    if (
        match.relation == "range"
        and source_episode is not None
        and source_end is not None
    ):
        return (
            "episode_pack",
            110,
            [f"标题范围包含 {label}（E{source_episode:02d}-E{source_end:02d}）"],
            ["多集资源尚未核验实际文件清单，标题范围不代表文件已验证"],
        )
    if is_season_pack:
        return (
            "season_pack",
            85,
            [f"识别为第 {season} 季整季资源"],
            ["整季包尚未核验实际文件清单"],
        )
    if match.relation == "conflict":
        parsed_label = ""
        if source_season is not None:
            parsed_label = f"S{source_season:02d}"
        if source_episode is not None:
            parsed_label += f"E{source_episode:02d}"
            if source_end is not None and source_end != source_episode:
                parsed_label += f"-E{source_end:02d}"
        warning = f"季集标记与目标 {label} 冲突"
        if parsed_label:
            warning += f"：{parsed_label}"
        return "conflict", -320, [], [warning]
    return "unknown", 20, [], [f"标题未能证明覆盖 {label}，不作为匹配结果推荐"]


def _tag_score(title: str) -> tuple[int, dict[str, str], list[str]]:
    raw_tags = TMDBScraper.parse_resource_tags(title)
    tags = {key: _safe_text(value, 64) for key, value in raw_tags.items() if value}
    reasons: list[str] = []
    score = 0

    resolution = tags.get("resolution", "")
    resolution_scores = {"2160p": 30, "1080p": 22, "720p": 12, "SD": 4}
    if resolution in resolution_scores:
        score += resolution_scores[resolution]
        reasons.append(resolution)

    media = tags.get("media", "")
    media_scores = {"Remux": 30, "BluRay": 24, "WEB-DL": 20, "WEBRip": 14, "HDTV": 8}
    if media in media_scores:
        score += media_scores[media]
        reasons.append(media)

    effects = tags.get("effect", "")
    if "DoVi" in effects:
        score += 8
        reasons.append("Dolby Vision")
    elif "HDR" in effects:
        score += 5
        reasons.append(effects)

    audio = tags.get("audio", "")
    if any(label in audio for label in ("Atmos", "TrueHD", "DTS-HD MA")):
        score += 5
        reasons.append("高规格音轨")
    elif audio:
        score += 2

    codec = tags.get("video_codec", "")
    if codec == "H.265":
        score += 5
    elif codec == "AV1":
        score += 4

    subtitles = release_chinese_subtitles(title)
    if "zh-Hans" in subtitles:
        score += 8
        reasons.append("含简体中文标记")
    elif "zh-Hant" in subtitles:
        score += 4
        reasons.append("含繁体中文标记")
    elif "zh" in subtitles:
        reasons.append("含中文标记（简繁未注明）")

    return score, tags, reasons


def _availability_score(item: dict[str, Any]) -> tuple[int, bool, list[str], list[str]]:
    state = _safe_text(item.get("download_state"), 24).casefold()
    result_id = _safe_text(item.get("result_id"), 128)
    raw_kinds = item.get("download_kinds", [])
    if not isinstance(raw_kinds, (list, tuple, set)):
        raw_kinds = []
    kinds = [kind for kind in raw_kinds if kind in {"magnet", "torrent"}]
    reasons: list[str] = []
    warnings: list[str] = []
    if state == "ready":
        score = 45
        reasons.append("已取得下载入口")
    elif state == "resolvable":
        score = 30
        reasons.append("可在提交前解析下载地址")
    else:
        score = -120
        warnings.append("该结果当前不可提交下载")
    valid_result_id = bool(re.fullmatch(r"[A-Za-z0-9_-]{16,128}", result_id))
    eligible = bool(valid_result_id and kinds and state in {"ready", "resolvable"})
    if not valid_result_id:
        warnings.append("缺少可验证的短期资源句柄")
    if state in {"ready", "resolvable"} and not kinds:
        warnings.append("未声明可用下载类型，提交时仍需重新校验")
    return score, eligible, reasons, warnings


def _activity_score(item: dict[str, Any]) -> tuple[int, list[str], list[str]]:
    seeders = _safe_nonnegative(item.get("seeders"))
    downloads = _safe_nonnegative(item.get("downloads"))
    score = 0
    reasons: list[str] = []
    warnings: list[str] = []
    if seeders is None:
        warnings.append("站点未提供做种数")
    elif seeders == 0:
        score -= 5
        warnings.append("当前做种数为 0")
    else:
        score += min(18, round(math.log2(seeders + 1) * 3))
        reasons.append(f"{seeders} 个做种")
    if downloads:
        score += min(6, round(math.log2(downloads + 1)))
    return score, reasons, warnings


def _bounded_messages(values: list[str], maximum: int) -> list[str]:
    result: list[str] = []
    for value in values:
        text = _safe_text(value, _MAX_REASON_LENGTH)
        if text and text not in result:
            result.append(text)
        if len(result) >= maximum:
            break
    return result


def _ranked_item(
    item: dict[str, Any],
    *,
    season: int,
    episode: int,
    mapping_context: dict[str, Any] | None = None,
    media: IndexerMediaSearchRequest | None = None,
    absolute_episode_offset: int | None = None,
) -> dict[str, Any]:
    public = dict(item)
    # 重排已有结果时重新计算偏好，不能沿用上一次条件的标签。
    public.pop("preference_match", None)
    title = " ".join(str(public.get("title") or "").split())
    public["technical_evidence"] = release_dynamic_range_evidence(title)
    match, match_score, match_reasons, match_warnings = _episode_match(
        title, season=season, episode=episode, media_title=media.title if media else "",
        mapping_context=mapping_context, absolute_episode_offset=absolute_episode_offset,
    )
    identity_reasons = public.get("match_reasons")
    if media is not None:
        _, identity_reasons = rank_media_identity(title, media=media, fallback_query=media.title)
    year_conflict = "year_conflict" in (identity_reasons or ())
    identity_matches = not year_conflict and (identity_reasons is None or bool(
        {"title_exact", "title_contains"}.intersection(identity_reasons)
    ))
    if not identity_matches:
        match_warnings.insert(0, "资源年份与目标作品不一致，请核对是否为同名作品" if year_conflict else
                              "作品名称未匹配目标，不能仅凭相同集号或高画质推荐")
    elif identity_reasons and "year_unverified" in identity_reasons:
        match_warnings.insert(0, "标题年份晚于剧集首播，可能是分季或发行年份，尚未核验")
    availability_score, downloadable, availability_reasons, availability_warnings = (
        _availability_score(public)
    )
    tag_score, tags, tag_reasons = _tag_score(title)
    activity_score, activity_reasons, activity_warnings = _activity_score(public)
    eligible = downloadable and identity_matches and match != "conflict"
    score = match_score + availability_score + tag_score + activity_score
    if match == "exact_episode" and eligible:
        confidence = "high"
    elif eligible and match in {"episode_pack", "season_pack", "unknown"}:
        confidence = "medium" if match in {"episode_pack", "season_pack"} else "low"
    else:
        confidence = "low"
    public["quality"] = {
        "rank": 0,
        "score": score,
        "confidence": confidence,
        "match": match,
        "eligible": eligible,
        "reasons": _bounded_messages(
            match_reasons + availability_reasons + tag_reasons + activity_reasons, 6
        ),
        "warnings": _bounded_messages(
            match_warnings + availability_warnings + activity_warnings, 4
        ),
        "tags": tags,
    }
    return public


def _sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    quality = item["quality"]
    match_order = {
        "exact_episode": 4,
        "episode_pack": 3,
        "season_pack": 2,
        "unknown": 1,
        "conflict": 0,
    }
    seeders = _safe_nonnegative(item.get("seeders"))
    downloads = _safe_nonnegative(item.get("downloads"))
    return (
        -int(bool(quality["eligible"])),
        -int(quality["score"]),
        -match_order.get(str(quality["match"]), 0),
        -(seeders if seeders is not None else -1),
        -(downloads if downloads is not None else -1),
        _normalized_title(item.get("title")),
        _safe_text(item.get("site_id"), 32).casefold(),
        _safe_text(item.get("result_id"), 128),
    )


def _candidate_summary(item: dict[str, Any]) -> dict[str, Any]:
    quality = item["quality"]
    return {
        "result_id": _safe_text(item.get("result_id"), 128),
        "title": _safe_text(item.get("title"), 300),
        "site_id": _safe_text(item.get("site_id"), 32),
        "site_name": _safe_text(item.get("site_name"), 80),
        "rank": int(quality["rank"]),
        "score": int(quality["score"]),
        "confidence": str(quality["confidence"]),
        "match": str(quality["match"]),
        "download_state": _safe_text(item.get("download_state"), 24),
        "reasons": list(quality.get("reasons") or [])[:6],
        "warnings": list(quality.get("warnings") or [])[:4],
        "tags": dict(quality.get("tags") or {}),
        "technical_evidence": dict(item["technical_evidence"]),
    }


def matched_episode_items(search_data: dict[str, Any]) -> list[dict[str, Any]]:
    """匹配计数、默认推荐和模型明细共用同一结果集，不改变完整研究快照。"""
    return [item for item in search_data.get("items", []) if item["quality"]["eligible"]
            and item["quality"]["match"] in {"exact_episode", "episode_pack"}]


def rank_episode_search(
    search_data: dict[str, Any],
    *,
    season: int,
    episode: int,
    preferences: dict[str, Any] | None = None,
    preference_overrides: dict[str, Any] | None = None,
    mapping_context: dict[str, Any] | None = None,
    media: IndexerMediaSearchRequest | None = None,
    absolute_episode_offset: int | None = None,
) -> dict[str, Any]:
    """返回带排序解释和只读下载建议的搜索数据副本。"""
    ranked_data = dict(search_data)
    raw_items = search_data.get("items", [])
    items = [
        _ranked_item(
            item,
            season=season,
            episode=episode,
            mapping_context=mapping_context,
            media=media,
            absolute_episode_offset=absolute_episode_offset,
        )
        for item in raw_items
        if isinstance(item, dict)
    ] if isinstance(raw_items, list) else []
    if preferences or preference_overrides:
        profile = effective_preferences(preferences or {}, preference_overrides)
        for item in items:
            match = resource_preference_match(
                item, profile, single_episode=item["quality"]["match"] == "exact_episode",
            )
            item["preference_match"] = match
            item["quality"]["score"] += match["score"]
            item["quality"]["eligible"] = item["quality"]["eligible"] and match["eligible"]
            item["quality"]["reasons"] = _bounded_messages(
                match["reasons"] + item["quality"]["reasons"], 6,
            )
            item["quality"]["warnings"] = _bounded_messages(
                match["warnings"] + item["quality"]["warnings"], 4,
            )
    items.sort(key=_sort_key)
    for rank, item in enumerate(items, start=1):
        item["quality"]["rank"] = rank
        # 提交序号由冻结快照统一签发，排序名次不能冒充候选位置。
        item.pop("position", None)
    ranked_data["items"] = items

    eligible = [item for item in items if item["quality"]["eligible"]]
    matching = matched_episode_items(ranked_data)
    matched_counts = Counter(item["quality"]["match"] for item in matching)
    selected = matching[0] if matching else None
    if selected is None:
        status = "review_required" if eligible else "no_downloadable_candidate" if items else "empty"
        reason = "本轮未找到匹配目标季集的资源。"
    elif selected["quality"]["match"] == "exact_episode":
        status = "recommended"
        reason = "首选项标题明确匹配目标季集，已取得下载入口；未核验实际文件。"
    else:
        status = "review_required"
        reason = "合集标题范围包含目标集；尚未核验文件清单，不等于目标文件已验证。"

    selected_summary = (
        {**_candidate_summary(selected), "source_url": selected.get("source_url")}
        if selected else None
    )
    ranked_data["recommendation"] = {
        "status": status,
        "target": {"season": season, "episode": episode},
        "basis": "release_title_only",
        "stream_verified": False,
        "candidate_count": len(eligible),
        "matched_count": len(matching),
        "matched_counts": {kind: matched_counts[kind] for kind in ("exact_episode", "episode_pack")},
        "selected": selected_summary,
        "alternatives": [_candidate_summary(item) for item in matching[1:4]],
        "reason": reason,
    }
    ranked_data["download_plan"] = {
        "mode": "read_only",
        "auto_submit": False,
        "requires_confirmation": True,
        "result_ids": [selected_summary["result_id"]] if selected_summary else [],
        "supported_targets": ["qb", "guangya", "both"],
    }
    return ranked_data
