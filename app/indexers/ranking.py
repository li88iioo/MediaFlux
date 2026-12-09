from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any

from app.defaults import DEFAULT_STRM_VIDEO_EXTS
from app.modules.episode_mapping import classify_episode_position
from app.modules.media_probe import infer_dynamic_ranges, infer_media_profile
from app.modules.recognition.cleaner import _CLASSIFIED_ANIMATION_KINDS, normalize_release_brackets
from app.modules.scraper import (
    _RELEASE_GROUP_BRACKET,
    _RELEASE_SOURCE_BRACKET,
    _RELEASE_TECHNICAL_EVIDENCE,
    _ROMAN_SEASON_NUMBERS,
    _is_bracket_noise,
)

from .models import IndexerItem, IndexerMediaSearchRequest
from .release import parse_indexer_release_position

TECHNICAL_FILTER_CHOICES = {
    "resolution": ("", "2160p", "1080p", "720p", "480p"),
    "dynamic_range": ("", "SDR", "HDR", "HDR10", "HDR10+", "DoVi", "HLG"),
    "exclude_hdr": (False, True),
}


def technical_filter_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """搜索和既有候选筛选使用相同规格；省略/空值不限，不继承别次搜索条件。"""
    quality = {key: arguments[key] for key in TECHNICAL_FILTER_CHOICES if key in arguments}
    for key, value in quality.items():
        choices = TECHNICAL_FILTER_CHOICES[key]
        if type(value) is not type(choices[0]) or value not in choices:
            raise ValueError(f"{key} 不在允许范围内")
    return quality


def filter_technical_candidates(
    items: list[dict[str, Any]], arguments: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """仅使用可见发布名证据，未知与冲突分开统计；保留原候选身份/序号。"""
    requirements = {key: value for key, value in technical_filter_arguments(arguments).items() if value}
    matched, unknown, mismatched = [], 0, 0
    for item in items:
        title = " ".join(str(item.get("title") or "").split())
        profile = infer_media_profile(title) if requirements else None
        observed = {key: getattr(profile, key) for key in requirements if key != "exclude_hdr"}
        ranges = infer_dynamic_ranges(title) if requirements.get("exclude_hdr") or requirements.get("dynamic_range") else ()
        if requirements.get("exclude_hdr"):
            observed["exclude_hdr"] = not any(value != "SDR" for value in ranges)
        if desired := requirements.get("dynamic_range"):
            matches = (ranges == ("SDR",) if desired == "SDR" else
                       any(value != "SDR" for value in ranges) if desired == "HDR" else desired in ranges)
            observed["dynamic_range"] = desired if matches else "mismatch" if ranges else ""
        if any(value != requirements[key] for key, value in observed.items() if value != ""):
            mismatched += 1
        elif any(not value for value in observed.values()):
            unknown += 1
        else:
            matched.append(item)
    return matched, {"requested": requirements, "basis": "release_title_only", "considered": len(items),
                     "scope": "input_candidate_titles",
                     "unknown_excluded": unknown, "mismatched_excluded": mismatched,
                     "stream_verified": False}


_SEPARATORS = re.compile(r"[^0-9a-z\u3400-\u9fff\u3040-\u30ff]+", re.IGNORECASE)
_HAN_ONLY = re.compile(r"^[\u3400-\u9fff]+$")
_HAN_CHAR = re.compile(r"[\u3400-\u9fff]")
_YEAR = re.compile(r"(?<!\d)(18\d{2}|19\d{2}|20\d{2}|21\d{2}|2200)(?!\d)")
_TECHNICAL_YEAR_VALUE = re.compile(
    r"(?<!\d)\d{3,5}\s*[x×]\s*\d{3,5}(?!\d)"
    r"|(?<!\d)\d+(?:[.,]\d+)?\s*(?:[kmgt]?(?:bps|b/s|bits?/s))(?![a-z])"
    r"|(?<![a-z0-9])(?:480|576|720|1080|1440|1920|2160|4320)\s*[pi](?![a-z0-9])",
    re.IGNORECASE,
)
_BRACKET_GROUP = re.compile(r"[\[【(（]([^\]】)）]{1,80})[\]】)）]")
_RELEASE_POSITION = re.compile(
    r"(?ix)(?:"
    r"(?<![a-z0-9])s(?:eason)?[ ._\-]*0*\d{1,3}(?:[ ._\-]*e[ ._\-]*0*\d{1,4}(?:v\d+)?(?:\s*(?:-|~|～|to|至)\s*e?[ ._\-]*0*\d{1,4})?)?"
    r"|(?<!\d)0*\d{1,3}\s*x\s*0*\d{1,4}(?:\s*(?:-|~|～|to|至)\s*0*\d{1,4})?"
    r"|第\s*0*\d{1,3}\s*季"
    r"|第\s*0*\d{1,4}\s*(?:-|~|～|至)\s*(?:第\s*)?0*\d{1,4}\s*[集話话]"
    r"|第\s*0*\d{1,4}\s*[集話话]"
    r"|(?:全集|全)\s*0*\d{1,4}\s*[集話话]"
    r")"
)
_RELEASE_NOISE = re.compile(
    r"(?ix)\b(?:2160p|1080p|720p|480p|4k|uhd|hdr10\+?|dolby[ ._-]?vision|dv|"
    r"web[ ._-]?dl|webrip|bluray|bdrip|hdtv|remux|x26[45]|h26[45]|hevc|av1|avc|"
    r"aac(?:2\.0)?|flac|dts(?:-hd)?(?:5\.1)?|truehd|atmos|10bit|8bit|60fps|proper|repack|"
    r"torrent|mkv|mp4)\b"
)
_CLUSTER_NOISE = re.compile(
    r"(?ix)(?:国语(?:配音|音轨)?|中文字幕|简繁字幕|简体|繁体|中字|高码版|杜比视界版本|"
    r"60帧率版本|国漫|动漫|动画|complete|batch|fin(?:ished)?|gb|chs|cht|aac|dts)"
)
_LEADING_GROUP = re.compile(r"^\s*[\[【(（]([^\]】)）]{1,80})[\]】)）]")
_TITLE_EPISODE_TAG = re.compile(
    r"(?ix)(?<![a-z0-9])(?:episode|ep?)[ ._-]*0*\d{1,4}(?:v\d+)?(?![a-z0-9])"
    r"|第\s*[零〇一二两兩三四五六七八九十]{1,3}\s*季"
)
_TITLE_TECHNICAL_TAG = re.compile(
    r"(?ix)\b(?:h[ ._-]26[45]|ddp?[ ._-]?[257][ ._-]?[01]|eac3|ac3|opus|"
    r"chs|cht|jpn|jpchs|jpcht|big5|sdr|dovi)\b"
    r"|(?:简繁字幕|简体字幕|繁体字幕|简中字幕|繁中字幕|简日双语|繁日雙語)"
)
_RELEASE_FILE_EXTENSIONS = frozenset((*DEFAULT_STRM_VIDEO_EXTS, "m4v", "webm", "torrent"))
_SCENE_GROUP_SUFFIX = re.compile(r"-[a-z][a-z0-9]{1,39}$", re.IGNORECASE)
_CLASSIFIED_RELEASE_TEAM = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,38}-Team", re.IGNORECASE)
_BRACKET_EPISODE = re.compile(r"(\d{1,3})(?:v\d{1,3})?", re.IGNORECASE)
_BARE_EPISODE_SUFFIX = re.compile(r"\s+[-—–]\s*(\d{1,3})(?:v\d{1,3})?\s*$", re.IGNORECASE)
_EMPTY_RELEASE_BRACKET = re.compile(r"\[\s*\]|\(\s*\)")
_RELEASE_TAIL_LABEL = re.compile(r"baha|multiple\s+subtitles?", re.IGNORECASE)
_AUTO_SUBSCRIPTION_SCORE = 90


def _normalize(value: str) -> str:
    text = unicodedata.normalize("NFKC", (value or "")).casefold()
    return " ".join(_SEPARATORS.sub(" ", text).split())


def _evidence_values(media: IndexerMediaSearchRequest | None, fallback_query: str) -> tuple[str, ...]:
    if media is None:
        values: Iterable[str] = (fallback_query,)
    else:
        values = (media.title, media.original_title, media.english_title, *media.aliases)
    output: list[str] = []
    for value in values:
        normalized = _normalize(value)
        if normalized and normalized not in output:
            output.append(normalized)
    return tuple(output)


def _complete_title_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold()
    return " ".join("".join(char if char.isalnum() else " " for char in text).split())


def _classified_release_matches(release: str, names: set[str], media: IndexerMediaSearchRequest) -> bool:
    parts = [match.group(1).strip() for match in _BRACKET_GROUP.finditer(release)]
    if len(parts) < 5 or parts[1] not in _CLASSIFIED_ANIMATION_KINDS or _BRACKET_GROUP.sub("", release).strip():
        return False
    group, _, primary, *fields = parts
    if not (_CLASSIFIED_RELEASE_TEAM.fullmatch(group) or _RELEASE_GROUP_BRACKET.fullmatch(group)):
        return False
    alias = ""
    if not (_YEAR.fullmatch(fields[0]) or _BRACKET_EPISODE.fullmatch(fields[0])):
        alias = fields.pop(0)
    if fields and _YEAR.fullmatch(fields[0]):
        fields.pop(0)
    if len(fields) < 2 or (episode := _BRACKET_EPISODE.fullmatch(fields[0])) is None:
        return False
    if media.episode != int(episode.group(1)):
        return False
    tags = fields[1:]
    if not (all(_is_bracket_noise(tag) for tag in tags) and any(_RELEASE_TECHNICAL_EVIDENCE.search(tag) for tag in tags)):
        return False
    explicit_season = parse_indexer_release_position(primary).get("season")
    if _complete_title_key(_TITLE_EPISODE_TAG.sub(" ", _RELEASE_POSITION.sub(" ", primary))) not in names:
        return False
    if not alias or _complete_title_key(alias) in names:
        return True
    # 双语栏须归属同一作品。只有主标题的明确季号能解释英文栏末尾的罗马数字。
    base_alias, _, roman = _complete_title_key(alias).rpartition(" ")
    return (explicit_season is not None and explicit_season == media.season == _ROMAN_SEASON_NUMBERS.get(roman.upper())
            and base_alias in names)


def release_title_matches_media(title: str, media: IndexerMediaSearchRequest) -> bool:
    """自动准入使用完整作品名。相似度、包含匹配和未识别的标题后缀只供人工核对。"""
    names = {_complete_title_key(value) for value in (media.title, media.original_title, media.english_title, *media.aliases)} - {""}
    release = unicodedata.normalize("NFKC", title).strip()
    if _complete_title_key(release) in names:
        return True
    stem, _, extension = release.rpartition(".")
    if extension.casefold() in _RELEASE_FILE_EXTENSIONS:
        release = stem
    release = normalize_release_brackets(release)
    if media.media_type == "tv" and _classified_release_matches(release, names, media):
        return True
    positioned = release
    while group := _LEADING_GROUP.match(release):
        label = group.group(1).strip()
        if not (_RELEASE_GROUP_BRACKET.fullmatch(label) or _RELEASE_SOURCE_BRACKET.fullmatch(label)
                or (group.group().lstrip().startswith("[") and label.casefold() == "ani")):
            break
        release = release[group.end():]
    if group_suffix := _SCENE_GROUP_SUFFIX.search(release):
        prefix = release[:group_suffix.start()]
        if any(match.end() == len(prefix) for match in _RELEASE_NOISE.finditer(prefix)):
            release = prefix
    tech = _RELEASE_TECHNICAL_EVIDENCE.search(release)
    if tech:
        # 发布平台和字幕标签须出现在技术尾段的独立括号中。
        suffix = _BRACKET_GROUP.sub(
            lambda match: " " if _RELEASE_TAIL_LABEL.fullmatch(match.group(1).strip()) else match.group(),
            release[tech.start():],
        )
        release = release[:tech.start()] + suffix
    release = _TECHNICAL_YEAR_VALUE.sub(" ", release)
    if media.media_type == "tv":
        release = _TITLE_EPISODE_TAG.sub(" ", _RELEASE_POSITION.sub(" ", release))
    release = _TITLE_TECHNICAL_TAG.sub(" ", _RELEASE_NOISE.sub(" ", release))
    release = _EMPTY_RELEASE_BRACKET.sub(" ", release)
    if media.episode is not None and (bare := _BARE_EPISODE_SUFFIX.search(release)):
        position = parse_indexer_release_position(positioned, media_title=media.title)
        if int(bare.group(1)) == media.episode == position["episode"] and position["episode_end"] in {None, media.episode}:
            release = release[:bare.start()]
    cleaned = _complete_title_key(release)
    name, _, year = cleaned.rpartition(" ")
    titles = (cleaned, name) if _YEAR.fullmatch(year) else (cleaned,)
    # 并列发布名只有在全部文本正好由两个可信名称组成时才成立。
    return any(title in names or any(
        title.startswith(alias + " ") and title[len(alias) + 1:] in names for alias in names
    ) for title in titles)


def _contains_evidence(raw_candidate: str, normalized_candidate: str, evidence: str) -> bool:
    if evidence not in normalized_candidate:
        return False
    compact = evidence.replace(" ", "")
    if not (_HAN_ONLY.fullmatch(compact) and len(compact) <= 4):
        # 拉丁片名和数字也需要词界，不能把 You / 24 命中在 Young / 2024 内。
        left = r"(?<![a-z0-9])" if evidence[0].isascii() else ""
        right = r"(?![a-z0-9])" if evidence[-1].isascii() else ""
        return re.search(left + re.escape(evidence) + right, normalized_candidate) is not None

    raw = unicodedata.normalize("NFKC", (raw_candidate or "")).casefold()
    for match in re.finditer(re.escape(compact), raw):
        left = raw[match.start() - 1] if match.start() else ""
        right = raw[match.end()] if match.end() < len(raw) else ""
        if not _HAN_CHAR.fullmatch(left or " ") and not _HAN_CHAR.fullmatch(right or " "):
            return True
    return False


def release_title_years(title: str, *, media: IndexerMediaSearchRequest | None = None) -> set[int]:
    """提取发布名中的年份，排除技术数字和已知作品名内的数字。"""
    year_text = _TECHNICAL_YEAR_VALUE.sub(" ", title)
    if media is not None:
        names = sorted(_evidence_values(media, ""), key=len, reverse=True)
        for name in names:
            if _YEAR.search(name):
                normalized_title = f" {_normalize(year_text)} "
                if f" {name} " in normalized_title:
                    year_text = normalized_title.replace(f" {name} ", " ", 1)
                    break
    return {int(value) for value in _YEAR.findall(year_text)}


def rank_media_identity(
    title: str, *, media: IndexerMediaSearchRequest | None, fallback_query: str,
) -> tuple[float, list[str]]:
    """搜索排序与季集重排共用作品名称、别名和年份证据。"""
    candidate = _normalize(title)
    evidences = _evidence_values(media, fallback_query)
    best_ratio = 0.0
    best_kind = ""
    for evidence in evidences:
        if not evidence:
            continue
        if candidate == evidence:
            best_ratio, best_kind = 1.0, "title_exact"
            break
        elif _contains_evidence(title, candidate, evidence):
            ratio = min(0.98, len(evidence) / len(candidate) + 0.45)
            best_ratio = max(ratio, best_ratio) if best_kind == "title_contains" else ratio
            best_kind = "title_contains"
        elif best_kind != "title_contains":
            best_ratio = max(best_ratio, SequenceMatcher(None, evidence, candidate).ratio())
    score = 0.0
    reasons: list[str] = []
    if best_kind == "title_exact":
        score += 72
        reasons.append(best_kind)
    elif best_kind == "title_contains":
        score += 56 + 14 * best_ratio
        reasons.append(best_kind)
    elif best_ratio >= 0.55:
        score += 20 + 24 * best_ratio
        reasons.append("title_similar")
    elif best_ratio >= 0.35:
        score += 10 + 15 * best_ratio
        reasons.append("title_weak")

    request_year = media.year if media is not None else None
    title_years = release_title_years(title, media=media) if request_year else set()
    if request_year and request_year in title_years:
        score += 9
        reasons.append("year_match")
    elif request_year and title_years and request_year not in title_years:
        score -= 18
        # 剧集可跨年播出；晚于首播的分季/发行年份不是同名作品冲突的证明。
        is_series = media is not None and (media.media_type == "tv" or (
            not media.media_type and (media.season is not None or media.episode is not None)
        ))
        reasons.append("year_unverified" if is_series and min(title_years) > request_year else "year_conflict")
    return score, reasons


def rank_item(
    item: IndexerItem,
    *,
    media: IndexerMediaSearchRequest | None,
    fallback_query: str,
    now: datetime | None = None,
) -> IndexerItem:
    score, reasons = rank_media_identity(item.title, media=media, fallback_query=fallback_query)

    if media is not None and (media.season is not None or media.episode is not None):
        position = parse_indexer_release_position(item.title, media_title=media.title)
        position_match = classify_episode_position(
            source_season=position.get("season"),
            source_episode=position.get("episode"),
            source_episode_end=position.get("episode_end"),
            source_season_end=position.get("season_end"),
            target_season=media.season,
            target_episode=media.episode,
        ).relation
        if position_match == "exact":
            score += 18
            reasons.append("episode_exact")
        elif position_match == "range":
            score += 12
            reasons.append("episode_range")
        elif position_match == "season":
            score += 6
            reasons.append("season_match")
        elif position_match == "conflict":
            score -= 32
            reasons.append("episode_conflict")

    if item.download_state == "ready":
        score += 7
        reasons.append("download_ready")
    elif item.download_state == "resolvable":
        score += 4
        reasons.append("download_resolvable")

    if item.seeders is not None and item.seeders > 0:
        score += min(8.0, math.log1p(item.seeders) * 1.45)
        reasons.append("seeded")

    reference = now or datetime.now(timezone.utc)
    published = item.published_at
    if published is not None:
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (reference - published).total_seconds() / 86400)
        score += max(0.0, 4.0 - min(age_days, 365.0) / 365.0 * 4.0)
        if age_days <= 30:
            reasons.append("recent")

    return replace(
        item,
        relevance_score=max(0, min(100, round(score))),
        match_reasons=tuple(dict.fromkeys(reasons)),
    )


def rank_subscription_item(item: IndexerItem, media: IndexerMediaSearchRequest) -> IndexerItem:
    """只有 TMDB 对目标季的明确年份证据可以替代剧集首播年。"""
    if media.season_year is not None and media.season_year != media.year:
        if release_title_years(item.title, media=media) == {media.season_year}:
            return rank_item(item, media=replace(media, year=media.season_year), fallback_query=media.title)
    return item


def subscription_auto_match(item: IndexerItem, media: IndexerMediaSearchRequest) -> bool:
    """订阅和自动搜索早停共用同一作品、年份、季集和入口门槛。"""
    if (item.download_state not in {"ready", "resolvable"}
            or (item.relevance_score or 0) < _AUTO_SUBSCRIPTION_SCORE
            or "year_conflict" in item.match_reasons):
        return False
    if media.episode is not None:
        position = parse_indexer_release_position(item.title, media_title=media.title)
        if classify_episode_position(
            source_season=position["season"], source_episode=position["episode"],
            source_episode_end=position["episode_end"], source_season_end=position.get("season_end"), target_season=media.season,
            target_episode=media.episode,
        ).relation != "exact":
            return False
    return release_title_matches_media(item.title, media)


def match_priority(item: IndexerItem) -> int:
    """作品身份先于热度/画质；不删弱匹配，留给用户手动核验。"""
    reasons = set(item.match_reasons)
    if reasons & {"year_conflict", "episode_conflict"}:
        return 3
    if reasons & {"title_exact", "title_contains"}:
        return 0 if "year_match" in reasons else 1
    return 2 if "title_similar" in reasons else 3


def _meaningful_bracket(match: re.Match[str]) -> str:
    content = match.group(1)
    normalized = _normalize(content)
    if not normalized or _YEAR.fullmatch(normalized) or normalized.isdigit():
        return " "
    cleaned = _RELEASE_NOISE.sub(" ", normalized)
    cleaned = _CLUSTER_NOISE.sub(" ", cleaned)
    cleaned = _normalize(cleaned)
    if not cleaned or len(cleaned.replace(" ", "")) < 2:
        return " "
    return f" {cleaned} "


def _cluster_signature(title: str) -> str:
    position = parse_indexer_release_position(title)
    normalized = unicodedata.normalize("NFKC", (title or "")).casefold()
    leading = _LEADING_GROUP.match(normalized)
    if leading is not None:
        group = _normalize(leading.group(1))
        # Release-group labels differ between sites and should not split otherwise identical releases.
        if "-" in leading.group(1) or re.fullmatch(r"[a-z0-9 ]{1,20}", group):
            normalized = normalized[leading.end():]
    normalized = _BRACKET_GROUP.sub(_meaningful_bracket, normalized)
    normalized = _RELEASE_POSITION.sub(" ", normalized)
    normalized = _RELEASE_NOISE.sub(" ", normalized)
    normalized = _CLUSTER_NOISE.sub(" ", normalized)
    normalized = _YEAR.sub(" ", normalized)
    normalized = re.sub(r"\b\d+(?:\.\d+)?\s*[kmgtpe]?i?b\b", " ", normalized, flags=re.IGNORECASE)
    normalized = _normalize(normalized)
    if len(normalized.replace(" ", "")) < 4:
        return ""
    return "|".join(
        (
            normalized,
            f"s{position.get('season') if position.get('season') is not None else '-'}",
            f"e{position.get('episode') if position.get('episode') is not None else '-'}",
            f"x{position.get('episode_end') if position.get('episode_end') is not None else '-'}",
        )
    )


def annotate_clusters(items: list[IndexerItem]) -> list[IndexerItem]:
    signatures = [_cluster_signature(item.title) for item in items]
    counts: dict[str, int] = {}
    for signature in signatures:
        if signature:
            counts[signature] = counts.get(signature, 0) + 1
    output: list[IndexerItem] = []
    for item, signature in zip(items, signatures):
        if not signature or counts.get(signature, 0) <= 1:
            output.append(replace(item, cluster_id=None, cluster_size=1))
            continue
        cluster_id = "c_" + hashlib.sha256(signature.encode("utf-8")).hexdigest()[:12]
        output.append(replace(item, cluster_id=cluster_id, cluster_size=counts[signature]))
    return output


def published_timestamp(value: datetime | None) -> float:
    if value is None:
        return -1.0
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.timestamp()

def match_order(item: IndexerItem) -> tuple[int, int]:
    if "episode_exact" in item.match_reasons:
        position_priority = 0
    elif "episode_range" in item.match_reasons:
        position_priority = 1
    elif "season_match" in item.match_reasons:
        position_priority = 2
    elif "episode_conflict" in item.match_reasons:
        position_priority = 4
    else:
        position_priority = 3
    return position_priority, match_priority(item)

def candidate_sort_key(
    entry: tuple[int, int, IndexerItem],
    sort_mode: str,
) -> tuple[object, ...]:
    site_index, provider_index, item = entry
    if sort_mode == "source_order":
        return site_index, provider_index
    relevance = (item.relevance_score or 0)
    seeders = (item.seeders if item.seeders is not None else -1)
    size = item.size_bytes
    published_value = published_timestamp(item.published_at)
    position = parse_indexer_release_position(item.title)
    season = position.get("season")
    episode = position.get("episode")
    episode_end = position.get("episode_end") or episode
    priority = match_order(item)
    stable = (-relevance, -seeders, -published_value, site_index, provider_index)
    if sort_mode == "published_desc":
        return (
            *priority,
            -published_value,
            -relevance,
            -seeders,
            site_index,
            provider_index,
        )
    if sort_mode == "episode_desc":
        return (
            *priority,
            -(season if season is not None else -1),
            -(episode_end if episode_end is not None else -1),
            -(episode if episode is not None else -1),
            *stable,
        )
    if sort_mode == "seeders_desc":
        return (
            *priority,
            -seeders,
            -relevance,
            -published_value,
            site_index,
            provider_index,
        )
    if sort_mode == "size_desc":
        return (
            *priority,
            size is None,
            -(size if size is not None else 0),
            *stable,
        )
    if sort_mode == "size_asc":
        return (
            *priority,
            size is None,
            size if size is not None else 0,
            *stable,
        )
    return (*priority, *stable)
