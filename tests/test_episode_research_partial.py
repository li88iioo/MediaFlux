"""不完整发布包只有真实单集题名证据才能进入原有冻结映射执行链。"""
from __future__ import annotations

import copy
import unittest

from app.modules.episode_research import EpisodeEvidenceReader, EpisodeResearchError, normalize_case
from tests.test_episode_research_validation import GROUP_ID, OTHER_GROUP_ID, EvidenceClient, case_payload


TITLES = {
    11: "The Hidden Door", 12: "Snow over the City",
    13: "Return to the Lake", 14: "Last Train Home",
}


def named_fixture(numbers=(11,)):
    payload = case_payload()
    client = EvidenceClient()
    payload["files"] = [
        {"name": f"Fixture.Show.S01E{number:02d}.{TITLES[number].replace(' ', '.')}.1080p.WEB-DL.mkv",
         "season": 1, "episode": number, "size": 1024}
        for number in numbers
    ]
    group = client.data[f"/tv/episode_group/{GROUP_ID}"]["groups"][0]["episodes"]
    specials = client.data["/tv/100/season/0"]["episodes"]
    for number, title in TITLES.items():
        for row in (group[number - 1], specials[number - 11]):
            row.update(name=title, air_date=f"2018-07-{number:02d}")
    return payload, client


class EpisodeResearchPartialTests(unittest.TestCase):
    def test_full_title_uniqueness_reads_all_real_seasons_with_bounded_adaptive_budget(self):
        for season_count, expand, explicit, expected in ((18, False, None, "tmdb_request_budget"), (18, True, None, "verified"),
                                                       (65, True, None, "tmdb_request_budget"), (18, True, 16, "tmdb_request_budget")):
            with self.subTest(season_count=season_count, expand=expand, explicit=explicit):
                payload, client = named_fixture()
                for season in range(2, season_count):
                    client.data["/tv/100"]["seasons"].append({"season_number": season, "episode_count": 1})
                    client.data[f"/tv/100/season/{season}"] = {
                        "season_number": season, "episodes": [{"id": 100000 + season, "season_number": season,
                            "episode_number": 1, "name": f"Distinct season {season}", "air_date": "2018-01-01"}],
                    }
                reader = EpisodeEvidenceReader(normalize_case(payload), client=client, max_requests=explicit)
                if expand:
                    reader.allow_catalog_expansion(64)
                reader.inspect_candidate(0)
                reader.list_groups(0)
                reader.read_group(0, GROUP_ID)
                try:
                    if expected == "verified":
                        self.assertEqual(reader.validate(0, GROUP_ID)["status"], "verified")
                        self.assertEqual(reader.request_count, season_count + 3)
                        self.assertIn("/tv/100/season/17", client.requests)
                    else:
                        with self.assertRaises(EpisodeResearchError) as caught:
                            reader.validate(0, GROUP_ID)
                        self.assertEqual(caught.exception.code, expected)
                        self.assertLessEqual(reader.request_count, 64)
                finally:
                    reader.close()

    def test_explicit_small_catalog_budget_is_not_raised_by_host_expansion(self):
        payload, client = named_fixture()
        reader = EpisodeEvidenceReader(normalize_case(payload), client=client, max_requests=1)
        reader.allow_catalog_expansion(64)
        reader.inspect_candidate(0)
        with self.assertRaises(EpisodeResearchError) as caught:
            reader.list_groups(0)
        self.assertEqual(caught.exception.code, "tmdb_request_budget")
        self.assertEqual(reader.request_count, 1)
        reader.close()

    def prove(self, payload, client):
        reader = EpisodeEvidenceReader(normalize_case(payload), client=client)
        try:
            reader.inspect_candidate(0)
            reader.list_groups(0)
            reader.read_group(0, GROUP_ID)
            return reader.validate(0, GROUP_ID)
        finally:
            reader.close()

    def test_real_parser_extracts_titles_for_single_gapped_and_growing_releases(self):
        for numbers in ((11,), (11, 13), (11, 12)):
            with self.subTest(numbers=numbers):
                payload, client = named_fixture(numbers)
                case = normalize_case(payload)
                self.assertEqual([row["episode_evidence"]["episode_title"] for row in case["files"]],
                                 [TITLES[number] for number in numbers])
                result = self.prove(payload, client)
                self.assertEqual(result["proof_kind"], "episode_titles")
                self.assertEqual([(row["target_season"], row["target_episode"], row["episode_id"])
                                  for row in result["mappings"]], [(0, number - 10, 1000 + number) for number in numbers])
                self.assertIn("/tv/100/season/0", client.requests)
                self.assertIn("/tv/100/season/1", client.requests)

    def test_chinese_episode_title_is_proven_without_translation_guessing(self):
        payload, client = named_fixture()
        payload["files"][0]["name"] = "Fixture.Show.S01E11.雨夜来客.1080p.mkv"
        client.data["/tv/100/season/0"]["episodes"][0]["name"] = "雨夜来客"
        result = self.prove(payload, client)
        self.assertEqual(result["proof_kind"], "episode_titles")
        self.assertEqual(result["mappings"][0]["episode_id"], 1011)

    def test_no_title_generic_title_and_caller_supplied_title_cannot_prove_subset(self):
        for suffix in ("", ".Episode.11", ".Part.One", ".Episode.Eleven", ".Chapter.XI", ".第十一集"):
            with self.subTest(suffix=suffix):
                payload, client = named_fixture()
                payload["files"][0].update(
                    name=f"Fixture.Show.S01E11{suffix}.1080p.mkv",
                    episode_title=TITLES[11],
                    episode_evidence={"episode_title": TITLES[11], "air_date": "2018-07-11"},
                )
                self.assertEqual(normalize_case(payload)["files"][0]["episode_evidence"], {})
                with self.assertRaises(EpisodeResearchError) as caught:
                    self.prove(payload, client)
                self.assertEqual(caught.exception.code, "release_order_not_proven")

    def test_missing_source_season_is_not_invented_from_a_named_group(self):
        payload, _ = named_fixture()
        payload["files"][0].pop("season")
        payload["files"][0]["name"] = "Fixture.Show.E11.The.Hidden.Door.mkv"
        with self.assertRaises(EpisodeResearchError) as caught:
            normalize_case(payload)
        self.assertEqual(caught.exception.code, "source_position_incomplete")

    def test_duplicate_episode_titles_cannot_be_chosen_by_position_or_model(self):
        payload, client = named_fixture()
        client.data["/tv/100/season/0"]["episodes"][1]["name"] = TITLES[11]
        with self.assertRaises(EpisodeResearchError) as caught:
            self.prove(payload, client)
        self.assertEqual(caught.exception.code, "ambiguous_episode_titles")

    def test_explicit_filename_date_can_disambiguate_duplicate_titles(self):
        payload, client = named_fixture()
        payload["files"][0]["name"] = "Fixture.Show.S01E11.The.Hidden.Door.2018.07.11.1080p.mkv"
        client.data["/tv/100/season/0"]["episodes"][1]["name"] = TITLES[11]
        result = self.prove(payload, client)
        self.assertEqual(result["mappings"][0]["episode_id"], 1011)

    def test_missing_or_wrong_dates_do_not_disambiguate(self):
        for missing in (True, False):
            with self.subTest(missing=missing):
                payload, client = named_fixture()
                payload["files"][0]["name"] = "Fixture.Show.S01E11.The.Hidden.Door.2018.07.11.1080p.mkv"
                client.data["/tv/100/season/0"]["episodes"][1].update(name=TITLES[11], air_date=None if missing else "2018-07-11")
                with self.assertRaises(EpisodeResearchError) as caught:
                    self.prove(payload, client)
                self.assertEqual(caught.exception.code,
                                 "episode_date_evidence_incomplete" if missing else "ambiguous_episode_titles")

    def test_conflicting_standard_order_still_blocks_subset(self):
        payload, client = named_fixture()
        client.data["/tv/100"]["seasons"][1]["episode_count"] = 11
        client.data["/tv/100/season/1"]["episodes"].append(
            {"id": 9999, "season_number": 1, "episode_number": 11, "name": "Another Story"})
        with self.assertRaises(EpisodeResearchError) as caught:
            self.prove(payload, client)
        self.assertEqual(caught.exception.code, "standard_order_conflict")

    def test_unlisted_season_with_matching_title_still_competes_with_group(self):
        payload, client = named_fixture()
        client.data["/tv/100"]["seasons"].append({"season_number": 2, "episode_count": 1})
        client.data["/tv/100/season/2"] = {"season_number": 2, "episodes": [
            {"id": 2001, "season_number": 2, "episode_number": 1, "name": TITLES[11]}]}
        with self.assertRaises(EpisodeResearchError) as caught:
            self.prove(payload, client)
        self.assertEqual(caught.exception.code, "ambiguous_episode_titles")
        self.assertIn("/tv/100/season/2", client.requests)

    def test_partial_metadata_cannot_hide_a_competing_episode(self):
        for location in ("listed", "unlisted"):
            with self.subTest(location=location):
                payload, client = named_fixture()
                if location == "listed":
                    client.data["/tv/100/season/1"]["episodes"].pop()
                else:
                    client.data["/tv/100"]["seasons"].append({"season_number": 2, "episode_count": 2})
                    client.data["/tv/100/season/2"] = {"season_number": 2, "episodes": [
                        {"id": 2001, "season_number": 2, "episode_number": 1, "name": "An unrelated story"}]}
                with self.assertRaises(EpisodeResearchError) as caught:
                    self.prove(payload, client)
                self.assertEqual(caught.exception.code, "episode_title_evidence_incomplete")

    def test_competing_group_with_different_title_is_excluded_using_live_episode_identity(self):
        payload, client = named_fixture()
        other = copy.deepcopy(client.data[f"/tv/episode_group/{GROUP_ID}"])
        other["id"] = OTHER_GROUP_ID
        left, right = other["groups"][0]["episodes"][10:12]
        left["id"], right["id"] = right["id"], left["id"]
        left["episode_number"], right["episode_number"] = right["episode_number"], left["episode_number"]
        client.data[f"/tv/episode_group/{OTHER_GROUP_ID}"] = other
        client.data["/tv/100/episode_groups"]["results"].append(
            {"id": OTHER_GROUP_ID, "name": "Alternative order", "group_count": 1, "episode_count": 14})
        result = self.prove(payload, client)
        self.assertEqual(result["mappings"][0]["episode_id"], 1011)
        self.assertIn(f"/tv/episode_group/{OTHER_GROUP_ID}", client.requests)

    def test_missing_metadata_is_not_silently_excluded_from_title_uniqueness(self):
        payload, client = named_fixture()
        client.data["/tv/100/season/0"]["episodes"][1]["name"] = ""
        with self.assertRaises(EpisodeResearchError) as caught:
            self.prove(payload, client)
        self.assertEqual(caught.exception.code, "episode_title_evidence_incomplete")

    def test_group_title_alone_cannot_replace_missing_or_changed_canonical_evidence(self):
        for field, value, code in (("name", "Unrelated Story", "release_order_not_proven"),
                                   ("id", 9999, "target_episode_identity_changed")):
            with self.subTest(field=field):
                payload, client = named_fixture()
                client.data["/tv/100/season/0"]["episodes"][0][field] = value
                with self.assertRaises(EpisodeResearchError) as caught:
                    self.prove(payload, client)
                self.assertEqual(caught.exception.code, code)

    def test_one_missing_title_blocks_only_the_current_case_without_inventing_a_mapping(self):
        payload, client = named_fixture((11, 13))
        payload["files"][1]["name"] = "Fixture.Show.S01E13.1080p.mkv"
        with self.assertRaises(EpisodeResearchError) as caught:
            self.prove(payload, client)
        self.assertEqual(caught.exception.code, "release_order_not_proven")

    def test_multi_episode_file_is_not_reinterpreted_as_one_named_episode(self):
        payload, _ = named_fixture()
        payload["files"][0]["name"] = "Fixture.Show.S01E11-E12.The.Hidden.Door.mkv"
        with self.assertRaises(EpisodeResearchError) as caught:
            normalize_case(payload)
        self.assertEqual(caught.exception.code, "multi_episode_file")
