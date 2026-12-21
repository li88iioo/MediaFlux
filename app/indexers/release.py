"""Indexer-specific release title parsing helpers.

The library filename parser deliberately stays conservative. Indexer titles are noisier and
frequently split season and episode markers across different title segments (for example
``[第29-30集] ... S02``), so the search/ranking layer needs a slightly broader parser.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.modules.episode_mapping import extract_release_episode_range
from app.modules.recognition.extractors.deterministic import (
    _BRACKET_EPISODE_TOKEN, _chinese_number, _release_x_match_is_aspect_ratio, _valid_unlabeled_episode,
)
from app.modules.scraper import parse_release_position

_SEASON = re.compile(
    r"(?ix)(?:"
    r"(?<![a-z0-9])s(?:eason)?[ ._\-]*0*(\d{1,3})(?!\d)"
    r"|第\s*0*(\d{1,3}|[零〇一二两兩三四五六七八九十]{1,3})\s*季"
    r")"
)
_RANGE_JOIN = r"\s*(?:-|~|～|–|—|to|至)\s*"
_SEASON_RANGE = re.compile(
    rf"(?ix)(?<![a-z0-9])s(?:eason)?[ ._\-]*0*(\d{{1,3}}){_RANGE_JOIN}"
    r"s(?:eason)?[ ._\-]*0*(\d{1,3})(?!\d)"
)
_SEASON_EPISODE = re.compile(
    r"(?ix)(?<![a-z0-9])s[ ._\-]*0*(\d{1,3})[ ._\-]*e[ ._\-]*0*(\d{1,4})(?:v\d+)?(?![a-z0-9])"
    rf"(?:{_RANGE_JOIN}(?:s[ ._\-]*0*(\d{{1,3}})[ ._\-]*)?e?[ ._\-]*0*(\d{{1,4}})(?:v\d+)?(?![a-z0-9]))?"
)
_X_EPISODE = re.compile(
    r"(?ix)(?<![a-z0-9])(\d{1,2})x(\d{1,3})(?![a-z0-9])"
    rf"(?:{_RANGE_JOIN}(?:(\d{{1,2}})x)?(\d{{1,3}})(?![a-z0-9]))?"
)
_CHINESE_EPISODE = re.compile(
    r"(?P<absolute>(?:总|總|累计|累計|绝对|絕對)\s*)?第\s*0*(?P<start>\d{1,4})"
    rf"(?:\s*[集話话]?{_RANGE_JOIN}(?:第\s*)?0*(?P<end>\d{{1,4}}))?\s*[集話话]",
    re.IGNORECASE,
)
_EPISODE = re.compile(
    r"(?ix)(?<![a-z0-9])(?:ep?|episode)[ ._\-]*0*(?P<start>\d{1,4})(?:v\d+)?(?![a-z0-9])"
    rf"(?:{_RANGE_JOIN}(?:ep?|episode)?[ ._\-]*0*(?P<end>\d{{1,4}})(?:v\d+)?(?![a-z0-9]))?"
)
_COMPLETE_PACK = re.compile(r"(?:全集|全)\s*0*(\d{1,4})\s*[集話话]", re.IGNORECASE)

_EpisodeSpan = tuple[int, int | None]


def _bounds(span: _EpisodeSpan) -> tuple[int, int]:
    start, end = span
    return start, end if end is not None else start


@dataclass(frozen=True, slots=True)
class IndexerReleaseNumbering:
    """显式季集位置供展示，其他集号保留为匹配所需的独立证据。"""

    position: dict[str, int | None]
    scoped: _EpisodeSpan | None = None
    alternates: tuple[_EpisodeSpan, ...] = ()
    conflicting: bool = False
    absolute: tuple[_EpisodeSpan, ...] = ()

    def verified_position(
        self, *, target_season: int | None, absolute_episode_offset: int | None = None,
    ) -> dict[str, int | None] | None:
        """单集和区间都须逐端点吻合。累计编号只用目标正片季的已知偏移。"""
        if self.conflicting:
            return None
        if self.scoped is None:
            return None if self.absolute else self.position
        start, end = _bounds(self.scoped)
        local = (start, end)
        season = self.position["season"]
        total = local if season == 1 else None
        if (season is not None and season > 1 and season == target_season
                and absolute_episode_offset is not None and absolute_episode_offset > 0):
            total = (start + absolute_episode_offset, end + absolute_episode_offset)
        if (any(_bounds(span) not in (local, total) for span in self.alternates)
                or any(_bounds(span) != total for span in self.absolute)):
            return None
        return self.position


def _valid_season(value: int | None) -> int | None:
    return value if value is not None and 0 <= value <= 100 else None


def _valid_episode(value: int | None) -> int | None:
    return value if value is not None and 1 <= value <= 1000 else None


def parse_indexer_release_position(value: str, *, media_title: str = "") -> dict[str, int | None]:
    """发布名的位置展示。候选匹配使用完整编号证据。"""
    return parse_indexer_release_numbering(value, media_title=media_title).position


def parse_indexer_release_numbering(value: str, *, media_title: str = "") -> IndexerReleaseNumbering:
    text = unicodedata.normalize("NFKC", (value or ""))
    title_pattern = re.escape(unicodedata.normalize("NFKC", media_title or "").strip())
    # 只拆开已知作品名紧接的特别篇标记，交给原解析器处理编号。
    # “作品番外篇 [01-04]”不属于正篇，也不能据此猜测 TMDB 的特别篇编号。
    if title_pattern and ("番外" in text or "篇" in text):
        text = re.sub(
            rf"((?:^|[\W_]){title_pattern})(番外篇?|特[别別]篇)(?=$|[\W_\d])",
            r"\1 \2 ", text, flags=re.IGNORECASE,
        )
    base = parse_release_position(text, infer_unnumbered_special=False)
    season = _valid_season(base.get("season"))
    episode = _valid_episode(base.get("episode"))
    episode_end = _valid_episode(base.get("episode_end"))
    anchored = []
    for pattern in (_SEASON_EPISODE, _X_EPISODE):
        for match in pattern.finditer(text):
            raw_season, raw_episode, raw_last_season, raw_end = match.groups()
            start_season = _valid_season(int(raw_season))
            start = _valid_episode(int(raw_episode))
            end_season = _valid_season(int(raw_last_season)) if raw_last_season else None
            end = _valid_episode(int(raw_end)) if raw_end else None
            if start_season is None or start is None:
                continue
            if pattern is _X_EPISODE and raw_end is None and _release_x_match_is_aspect_ratio(match):
                continue
            anchored.append((match.start(), match.end(), start_season, (start, end), end_season))
    anchored.sort()

    remaining = text
    for begin, finish, _, _, _ in reversed(anchored):
        remaining = remaining[:begin] + " " * (finish - begin) + remaining[finish:]
    seasons = [int(raw) if raw.isdecimal() else _chinese_number(raw)
               for match in _SEASON.finditer(text) if (raw := match.group(1) or match.group(2))]
    if season_range := _SEASON_RANGE.search(text):
        start_season, end_season = map(int, season_range.groups())
        if start_season != end_season:
            return IndexerReleaseNumbering({"season": start_season, "episode": None, "episode_end": None, "season_end": end_season})
    scoped = None
    conflicting = False
    if anchored:
        _, _, anchor_season, scoped, _ = anchored[0]
        for _, _, start_season, span, end_season in anchored:
            other_season = start_season if start_season != anchor_season else end_season
            if other_season not in (None, anchor_season):
                return IndexerReleaseNumbering({"season": anchor_season, "episode": scoped[0],
                                                "episode_end": span[0] if start_season != anchor_season else span[1],
                                                "season_end": other_season})
            conflicting |= _bounds(span) != _bounds(scoped) or span[1] is not None and span[0] > span[1]
        conflicting |= season == 0 and anchor_season != 0
        if season != 0:
            season = anchor_season
    elif season != 0 and seasons:
        season = _valid_season(seasons[0]) if _valid_season(seasons[0]) is not None else season

    if season not in (None, 0) and any(_valid_season(other) not in (None, season) for other in seasons):
        conflicting = True

    labelled: list[_EpisodeSpan] = []
    absolute: list[_EpisodeSpan] = []
    for pattern in (_CHINESE_EPISODE, _EPISODE):
        for match in pattern.finditer(remaining):
            start = _valid_episode(int(match["start"]))
            end = _valid_episode(int(match["end"])) if match["end"] else None
            if start is not None:
                span = (min(start, end), max(start, end)) if end is not None else (start, None)
                (absolute if match.groupdict().get("absolute") else labelled).append(span)
    labelled.extend((1, int(match[1])) for match in _COMPLETE_PACK.finditer(remaining) if _valid_episode(int(match[1])))
    alternate = labelled.copy()
    range_season, start, end = extract_release_episode_range(remaining)
    if _valid_episode(start) is not None and _valid_episode(end) is not None and start is not None:
        alternate.append((start, end))
        if season is None:
            season = _valid_season(range_season)
        if episode is None and season != 0:
            episode, episode_end = start, end

    # 已知集标旁的数值括号可以是另一套编号，沿用原文件名解析的年份/规格词过滤。
    if scoped is not None or labelled:
        for match in _BRACKET_EPISODE_TOKEN.finditer(remaining):
            number = int(match[1])
            if number <= 1000 and _valid_unlabeled_episode(number):
                alternate.append((number, None))

    # 特别篇及小数集保留原解析位置。普通季编号或独立分集标记仍需一致。
    if season == 0:
        if episode is not None:
            special = (episode, episode_end)
            conflicting |= scoped is not None and _bounds(special) != _bounds(scoped)
            scoped = special
        elif labelled or scoped is not None:
            conflicting = True
        return IndexerReleaseNumbering({"season": 0, "episode": episode, "episode_end": episode_end}, scoped,
                                       tuple(alternate), conflicting, tuple(absolute))

    if scoped is not None:
        episode, episode_end = scoped
    elif displayed := labelled or absolute:
        episode, episode_end = next((span for span in displayed if span[1] is not None), displayed[0])

    # 站点可在作品名后直接接裸集号，再接清晰度或分集标题。
    # 只有已核对作品名恰好位于编号前，才采用此格式；
    # 不把作品名自身的数字、年份或清晰度猜成集号，也不补造季号。
    technical = re.search(
        rf"(?:^|[\s\]】]){title_pattern}[ ._\-]*"
        r"(0*[1-9]\d{0,2}(?:\.\d{1,2})?)(?:\s*[-~～至]\s*(0*[1-9]\d{0,2}))?"
        r"[ ._\[【]+(?:480|576|720|1080|1440|2160|4320)p\b",
        text, re.IGNORECASE,
    ) if title_pattern else None
    if technical:
        start, end = technical.groups()
        if "." in start:
            if season is None or episode is None:
                return IndexerReleaseNumbering({"season": 0, "episode": None, "episode_end": None})
            conflicting = True
        elif end is None or int(start) <= int(end):
            span = (int(start), int(end) if end else None)
            alternate.append(span)
            if episode is None:
                episode, episode_end = span
    if episode is None and title_pattern:
        captioned = re.search(
            rf"(?:^|[\s\]】]){title_pattern}\s+(0*[1-9]\d{{0,2}})(?!\d)\s+(?=[\u3400-\u9fff])",
            text,
            re.IGNORECASE,
        )
        if captioned:
            episode = _valid_episode(int(captioned.group(1)))

    if scoped is None and episode is not None:
        conflicting |= any(_bounds(span) != _bounds((episode, episode_end)) for span in alternate)
    return IndexerReleaseNumbering({"season": season, "episode": episode, "episode_end": episode_end}, scoped,
                                   tuple(alternate), conflicting, tuple(absolute))
