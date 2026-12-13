"""混合发行包中的身份边界，使用独立标题、真实解析与严格候选评分。"""
from __future__ import annotations

from typing import cast

import pytest

from app.clients.tmdb import TMDBClient
from app.modules.scraper import TMDBScraper, extract_recognition_context, generate_query_variants
from tests.support import isolated_test_database
from tests.test_recognition_pipeline import _DeterministicClient


BUNDLE = "/动漫/[Luna·FX][海港奇谭][01-16 TV Complete + SP + Movie][720p][WEB-DL][AVC]"
TECH = "[WEB-DL 720p AVC AAC]"


@pytest.fixture(scope="module", autouse=True)
def _database():
    with isolated_test_database():
        yield


@pytest.mark.parametrize(("group", "title", "position", "expected"), [
    ("Luna·FX", "海港奇谭", "- 03", (None, 3)),
    ("Luna·FX", "海港奇谭", "S01E03 月影", (1, 3)),
    ("Wave・IQ", "蒼海便り", "S01E05", (1, 5)),
    ("Luna.FX", "Harbor Tales", "S01E07", (1, 7)),
    ("Luna·FX", "海港奇谭", "SP02", (0, 2)),
])
def test_compound_credit_and_box_labels_do_not_enter_title_queries(group, title, position, expected):
    name = f"[{group}] {title} {position} {TECH}.mkv"
    context = extract_recognition_context(name, BUNDLE)
    assert context.filename == name and context.parent_path == BUNDLE
    assert context.normalized_title == context.filename_title == title
    assert context.cleaned_components["candidate_release_groups"] == [group]
    assert (context.season, context.episode) == expected
    assert context.media_type == "tv"
    assert generate_query_variants(context) == [title]


@pytest.mark.parametrize(("prefix", "tail"), [
    ("Blue·Moon", TECH), ("Part·II", TECH), ("Final·FX", TECH),
    ("TV-Movie", TECH), ("Luna·FX", "[720p]"), ("Luna·FX", "[AVC]"),
])
def test_ordinary_title_words_or_insufficient_release_evidence_keep_prefix(prefix, tail):
    context = extract_recognition_context(f"[{prefix}] Harbor Tales S02E03 {tail}.mkv")
    assert not context.cleaned_components["candidate_release_groups"]
    assert context.filename_title != "Harbor Tales"


@pytest.mark.parametrize("kind", ["剧场版", "劇場版", "电影版", "電影版"])
def test_explicit_theatrical_release_keeps_full_title_and_needs_independent_year(kind):
    title = f"海港奇谭 {kind} 星河"
    name = f"[Luna·FX] {title} (2020) {TECH}.mkv"
    context = extract_recognition_context(name, BUNDLE)
    assert (context.normalized_title, context.media_type, context.filename_year) == (title, "movie", "2020")
    assert context.season is None and context.episode is None
    assert extract_recognition_context(name.replace(kind, f"[{kind}]"), BUNDLE).media_type == "movie"
    assert extract_recognition_context(name.replace(TECH, f"trailer {TECH}"), BUNDLE).media_type == "tv"
    assert extract_recognition_context(name.replace("(2020)", ""), BUNDLE).media_type == "tv"
    assert extract_recognition_context(name, BUNDLE + "/Specials").media_type == "tv"
    assert extract_recognition_context(name, BUNDLE + "/Season 02").media_type == "tv"
    for position, target in (("S01E03", (1, 3)), ("SP01", (0, 1))):
        episode = extract_recognition_context(name.replace(TECH, position + " " + TECH), BUNDLE)
        assert episode.media_type == "tv" and (episode.season, episode.episode) == target


@pytest.mark.parametrize("other", ["Luna FX", "海港奇谭"])
def test_real_candidate_matching_rejects_credit_only_and_unrelated_parent_matches(other):
    candidate = {"id": 1234, "name": other, "media_type": "tv", "first_air_date": "2023-07-01",
                 "seasons": [{"season_number": 1, "episode_count": 12}]}
    client = _DeterministicClient([candidate], {"1234": candidate})
    scraper = TMDBScraper(cast(TMDBClient, client))
    try:
        scraper.match_mode = "strict"
        match = scraper.deterministic_recognize(f"[Luna·FX] 南城有雨 S01E02 {TECH}.mkv", BUNDLE)
        assert match.need_confirm and match.status != "matched"
        assert match.threshold == 0.9 and match.confidence < match.threshold
        assert {query for query, _, _ in client.search_calls} == {"南城有雨"}
    finally:
        scraper.close()


def test_mixed_package_preserves_year_and_cannot_supply_an_unknown_work_identity():
    parent = BUNDLE.replace("01-16 TV Complete + SP + Movie", "01-16 TV全集＋特别篇＋劇場版")
    parent = parent.replace("海港奇谭", "海港奇谭 (2018)")
    unnamed = extract_recognition_context("S01E06.mkv", parent)
    assert not unnamed.folder_title and not generate_query_variants(unnamed)
    assert unnamed.folder_year == "2018"
    credit_only = extract_recognition_context(f"[Luna·FX] S01E06 {TECH}.mkv", parent)
    assert not credit_only.normalized_title and not generate_query_variants(credit_only)
    # 未知附加项可能是副标题，不能仅凭加号抹掉已有目录信息。
    ordinary = extract_recognition_context("S01E06.mkv", parent.replace("劇場版", "另一段旅程"))
    assert "另一段旅程" in ordinary.folder_title
