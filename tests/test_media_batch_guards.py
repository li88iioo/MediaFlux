"""批量保护的独立反例。只使用临时数据库、合成季表和内存文件树。"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from typing import cast
from unittest.mock import patch

import pytest

from app.clients.guangya import GuangYaClient, GuangYaFile
from app.modules import scraper
from app.modules.agent_recognition_review import _discover_tmdb_candidate
from app.modules.episode_research import EpisodeEvidenceReader, EpisodeResearchError, normalize_case
from app.modules.guangya_episode_naming import _episode_details
from app.modules.organize import OrganizeRules, Organizer
from app.modules.recognition_review_evidence import revalidate_standard_chunk, source_candidate_evidence
from app.modules.recognition_service import inspect_filenames
from tests.support import isolated_test_database
from tests.test_episode_research_validation import EvidenceClient, case_payload
from tests.test_organize_specials import _ShowScraper, _TreeClient
from tools.agent_batch_recognition import frozen_scraper, frozen_season


def show(identifier, year, sizes):
    return {"id": identifier, "name": "镜湖纪事", "media_type": "tv", "first_air_date": f"{year}-01-01",
            "number_of_seasons": len(sizes), "seasons": [
                {"season_number": i, "episode_count": size} for i, size in enumerate(sizes, 1)
            ]}


@pytest.fixture(autouse=True)
def offline():
    with isolated_test_database(), patch("socket.socket.connect", side_effect=AssertionError("unexpected network")):
        yield


@pytest.mark.parametrize("marker", ["[13-15]", "【13～15】", "［13 – 15］"])
def test_bare_range_keeps_both_bounds_and_cannot_be_confirmed_as_a_single_episode(marker):
    name = f"镜湖纪事 {marker} [1080p].mkv"
    obs = inspect_filenames([name], "/剧集/镜湖纪事/Season 01")["rows"][0]
    assert obs["release_position"] == {"season": None, "episode": 13, "episode_end": 15}
    assert obs["context_position"]["episode"] is None
    assert "episode" in obs["unresolved_fields"]
    payload = case_payload()
    payload["files"] = [{"name": name, "season": 1, "episode": 13, "size": 100}]
    with pytest.raises(EpisodeResearchError) as failure:
        normalize_case(payload)
    assert failure.value.code == "multi_episode_file"
    detail = show(101, 2022, [24])
    with frozen_scraper([detail]) as parser:
        candidate = {"tmdb_id": "101", "title": detail["name"], "media_type": "tv"}
        payload.update(directory="/剧集/镜湖纪事", candidates=[candidate])
        result = parser.deterministic_recognize(name)
        assert result.need_confirm and "source_multi_episode_file" in result.rejected_constraints
        assert parser.parse_media(name).source_episode is None
        source = source_candidate_evidence(parser, payload, candidate, detail)
        assert "source_multi_episode_file" in source["position_reasons"]
        decision = _discover_tmdb_candidate(payload, parser)
        assert not decision.approved and decision.reason_code == "discovery_multi_episode_file"


def test_bare_bracket_range_does_not_override_movie_directory():
    movie = {"id": 501, "title": "北岸之光", "media_type": "movie", "release_date": "2024-04-15"}
    filename = "北岸之光 (2024) [4-15].mkv"
    parent = "/电影/北岸之光 (2024)"
    with frozen_scraper([movie]) as parser:
        result = parser.deterministic_recognize(filename, parent)
        assert (result.media_type, result.tmdb_id, result.need_confirm) == ("movie", "501", False)
        assert result.status == "matched"
        parsed = parser.parse_media(filename, parent)
        assert parsed.media_type == "movie"
        assert (parsed.source_season, parsed.source_episode) == (None, None)
        assert parser.parse_media("北岸之光 (2024) S01E04 [4-15].mkv", parent).media_type == "tv"
        assert parser.parse_media("北岸之光 (2024) [13-15].mkv", parent).media_type == "tv"
        assert parser.parse_media(filename, "/剧集/北岸之光 (2024)").media_type == "tv"
        position = inspect_filenames([filename], parent)["rows"][0]["release_position"]
        assert position["episode"] is None and position["episode_end"] is None
        payload = {"directory": parent, "files": [{"name": filename}]}
        candidate = {"title": movie["title"], "media_type": "movie", "tmdb_id": "501"}
        assert not source_candidate_evidence(parser, payload, candidate, movie)["position_reasons"]
        assert _discover_tmdb_candidate(payload, parser).reason_code != "discovery_multi_episode_file"

        client = _TreeClient()
        client.info["source"] = GuangYaFile("source", "电影", True, parent_id="0")
        client.info["show"] = GuangYaFile("show", "北岸之光 (2024)", True, parent_id="source")
        client.tree["source"] = [client.info["show"]]
        client.tree["show"] = [GuangYaFile("movie", filename, False, 555444333, "movie", "show")]
        rules = OrganizeRules(target_dir_id="archive", small_file_mb=0, region_split=False,
                              year_split=False, clean_empty=False, link_strm=False, notify_enabled=False)
        plans, stats = Organizer(client=cast(GuangYaClient, client), scraper=parser).organize("source", rules, dry_run=True)
        assert stats["need_confirm"] == 0
        assert plans[0].action == "move" and "tmdb-501" in plans[0].target_path


def test_range_is_local_to_media_file_and_never_supplies_a_child_position():
    parent = "/剧集/镜湖纪事[13-15]"
    regular = inspect_filenames(["镜湖纪事.S01E14.mkv", "镜湖纪事 [15].mp4"], parent)["rows"]
    assert [r["context_position"]["episode"] for r in regular] == [14, 15]
    assert all(r["release_position"]["episode_end"] is None for r in regular)
    for marker in ("[1999-2002]", "[720-1080]", "[1-2GB]", "[03-03]", "[19_20]"):
        assert scraper.parse_release_position(f"镜湖纪事 {marker}.mkv", file_context=True)["episode_end"] is None
    assert scraper.parse_release_position("镜湖纪事 [13-15]")["episode"] is None


def test_range_cannot_be_auto_organized_even_if_a_scraper_supplies_an_identity():
    client = _TreeClient()
    name = "Example Show [03-05] [1080p].mkv"
    client.tree["source"] = [GuangYaFile("range", name, False, 1024, "range", "source")]
    rules = OrganizeRules(target_dir_id="archive", small_file_mb=0, region_split=False,
                          year_split=False, clean_empty=False, link_strm=False, notify_enabled=False)
    organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(scraper.TMDBScraper, _ShowScraper()))
    plans, stats = organizer.organize("source", rules, dry_run=True)
    assert plans[0].action == "skip" and "多集文件" in plans[0].note
    assert stats["need_confirm"] == 1
    assert _episode_details({"name": name, "parent_path": "/剧集"}, "/剧集") == (
        "unknown", "multi_episode_file", None, None,
    )


@pytest.mark.parametrize("bad", [{"id": None}, {"show_id": 888}])
def test_final_standard_review_cannot_use_a_broken_season_identity(bad):
    catalog = [show(201, 2012, [3])]
    payload = {"files": [{"name": "镜湖纪事.S01E01.mkv", "season": 1, "episode": 1}],
               "candidates": [{"tmdb_id": "201", "title": "镜湖纪事", "media_type": "tv"}]}
    season = frozen_season(catalog, "201", 1)
    with frozen_scraper(catalog) as parser:
        assert revalidate_standard_chunk(parser, payload, 0)[0]["target_episode"] == 1
        season["episodes"][1].update(bad)
        with patch.object(parser.client, "tv_season_detail", return_value=season):
            with pytest.raises(ValueError, match="episode_boundary_unverified"):
                revalidate_standard_chunk(parser, payload, 0, refresh=True)


def test_research_rejects_an_episode_belonging_to_another_show():
    client = EvidenceClient()
    client.data["/tv/100/season/0"]["episodes"][1]["show_id"] = 999
    reader = EpisodeEvidenceReader(normalize_case(case_payload()), client=client)
    try:
        reader.inspect_candidate(0)
        group, = reader.list_groups(0)["groups"]
        reader.read_group(0, group["id"])
        with pytest.raises(EpisodeResearchError) as error:
            reader.validate(0, group["id"])
        assert error.value.code == "target_episode_identity_changed"
    finally:
        reader.close()


@pytest.mark.parametrize("reverse", [False, True])
def test_explicit_position_requires_one_complete_direct_inventory(reverse):
    catalog = [show(201, 2012, [2]), show(202, 2024, [8, 4])]
    with frozen_scraper(catalog[::-1] if reverse else catalog) as parser:
        result = parser.deterministic_recognize("镜湖纪事.S02E03.mkv")
        assert result.status == "matched" and not result.need_confirm and result.tmdb_id == "202"
        resolution = result.metadata["alias_position_resolution"]
        assert resolution["proof"] == "unique_standard_season_inventory"
        assert resolution["excluded"][0]["reason"] == "episode_out_of_range"
        # 选定身份不能沿用到两版真实存在的 S01，也不能依靠父目录把裸集号直接放行。
        assert parser.deterministic_recognize("镜湖纪事.S01E02.mkv").need_confirm
        assert parser.deterministic_recognize("镜湖纪事 - 03.mkv", "/剧集/镜湖纪事/Season 02").need_confirm
        assert parser.deterministic_recognize("镜湖纪事.S02E05.mkv").need_confirm


@pytest.mark.parametrize(("airing", "count"), [
    ("undated", 8), ("undated", 24), ("partial", 24), ("invalid", 24), ("split", 24), ("continuous", 24),
])
def test_same_title_position_disambiguation_requires_evidence_against_a_possible_split(airing, count):
    catalog = [show(201, 2012, [count]), show(202, 2024, [12, 12])]
    original = frozen_season(catalog, "201", 1)
    for index, episode in enumerate(original["episodes"]):
        if airing == "undated" or (airing == "partial" and index > 0):
            continue
        hiatus = 140 if airing == "split" and index >= 12 else 0
        episode["air_date"] = (date(2012, 1, 1) + timedelta(days=index * 7 + hiatus)).isoformat()
    if airing == "invalid":
        original["episodes"][12]["air_date"] = "TBA"

    def season_detail(items, tmdb_id, season):
        return original if (tmdb_id, season) == ("201", 1) else frozen_season(items, tmdb_id, season)

    with frozen_scraper(catalog) as parser, patch("tools.agent_batch_recognition.frozen_season", season_detail):
        result = parser.deterministic_recognize("镜湖纪事.S02E03.mkv")

    if airing == "continuous":
        assert (result.status, result.tmdb_id, result.need_confirm) == ("matched", "202", False)
    else:
        assert (result.status, result.need_confirm) == ("low_confidence", True)
        assert {candidate.tmdb_id for candidate in result.candidates} == {"201", "202"}
        assert "ambiguous_exact_title" in result.rejected_constraints
        assert "alias_position_resolution" not in result.metadata


@pytest.mark.parametrize("issue", [
    "truncated", "duplicate_number", "other_show", "duplicate_id", "no_id", "season_hole",
    "missing_detail", "airing_pointer", "overlap", "both_seasons", "conflicting_count",
])
def test_missing_or_conflicting_season_proof_never_breaks_title_tie(issue):
    catalog = [show(201, 2012, [2]), show(202, 2024, [8, 4])]
    if issue == "both_seasons":
        catalog[0] = show(201, 2012, [8, 8])
    if issue == "conflicting_count":
        catalog[0]["number_of_seasons"] = 2
    if issue == "airing_pointer":
        catalog[0]["next_episode_to_air"] = {"season_number": 1, "episode_number": 3}
    original = frozen_season(catalog, "201", 1)
    new = frozen_season(catalog, "202", 2)
    if issue == "truncated":
        original["episodes"].pop()
    elif issue == "no_id":
        original["episodes"][1].pop("id")
    elif issue == "overlap":
        new["episodes"][2]["id"] = original["episodes"][1]["id"]
    elif issue == "other_show":
        new["episodes"][1]["show_id"] = 201
    elif issue == "duplicate_number":
        new["episodes"][2]["episode_number"] = 1
    elif issue == "duplicate_id":
        new["episodes"][2]["id"] = new["episodes"][0]["id"]
    elif issue == "season_hole":
        new["episodes"][2]["episode_number"] = 5
    elif issue == "missing_detail":
        new = {}

    def load(tmdb_id, season):
        if (tmdb_id, season) == ("201", 1):
            return deepcopy(original)
        if (tmdb_id, season) == ("202", 2):
            return deepcopy(new)
        return frozen_season(catalog, tmdb_id, season)

    with frozen_scraper(catalog) as parser, patch.object(parser, "get_tv_season_detail", side_effect=load):
        result = parser.deterministic_recognize("镜湖纪事.S02E03.mkv")
        assert result.need_confirm and "ambiguous_exact_title" in result.rejected_constraints
        assert "alias_position_resolution" not in result.metadata
