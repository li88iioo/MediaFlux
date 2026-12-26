from __future__ import annotations

from typing import cast
from app.clients.guangya import GuangYaClient
from app.modules.scraper import TMDBScraper

import unittest
from datetime import date, timedelta
from unittest.mock import Mock

from app.modules.directory_media import DirectoryInspection, MediaSnapshot
from app.modules.directory_scrape import DirectoryScrapeService, FixedMatchScraper
from app.modules.episode_mapping import (
    EpisodeMappingPlan,
    build_directory_episode_evidence,
    classify_episode_position,
    extract_release_episode_range,
    infer_episode_mapping,
    infer_merged_season_cour_mapping,
    infer_overflow_tmdb_special_mapping,
    infer_release_episode_mapping,
    match_fractional_tmdb_special,
)
from app.modules.scraper import MatchResult
from tests.support import release_parse_result


class EpisodeMappingTests(unittest.TestCase):
    @staticmethod
    def _slime_specials_detail():
        return {
            "season_number": 0,
            "episodes": [
                {
                    "episode_number": 1,
                    "air_date": "2019-03-26",
                    "name": "第24.5话 闲话：维鲁多拉日记",
                },
                {
                    "episode_number": 7,
                    "air_date": "2021-01-05",
                    "name": "第24.9话 闲话：日向·坂口",
                },
                {
                    "episode_number": 8,
                    "air_date": "2021-06-29",
                    "name": "第36.5话 闲话：维鲁多拉日记2",
                },
                {
                    "episode_number": 14,
                    "air_date": "2024-03-30",
                    "name": "第48.5话 闲话：迪亚波罗日记",
                },
                {
                    "episode_number": 15,
                    "air_date": "2024-08-10",
                    "name": "第65.5话 闲话：鲁米纳斯回忆录",
                },
            ],
        }

    @staticmethod
    def _season_detail(season: int, count: int, first_air: date):
        return {
            "season_number": season,
            "episodes": [
                {
                    "episode_number": episode,
                    "air_date": (
                        first_air + timedelta(days=7 * (episode - 1))
                    ).isoformat(),
                }
                for episode in range(1, count + 1)
            ],
        }

    def test_fractional_marker_uses_real_tmdb_special_number(self):
        detail = self._slime_specials_detail()

        self.assertEqual(match_fractional_tmdb_special("48.5", detail), 14)
        self.assertEqual(match_fractional_tmdb_special("65.5", detail), 15)
        self.assertIsNone(match_fractional_tmdb_special("49.5", detail))

    def test_fractional_marker_fails_closed_when_tmdb_number_is_ambiguous(self):
        detail = self._slime_specials_detail()
        detail["episodes"].append({
            "episode_number": 16,
            "air_date": "2024-03-30",
            "name": "第48.5话 另一条冲突记录",
        })

        self.assertIsNone(match_fractional_tmdb_special("48.5", detail))

    def test_complete_overflow_tail_maps_to_season_associated_tmdb_specials(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 24},
            {"season_number": 2, "episode_count": 24},
        ]}
        evidence = build_directory_episode_evidence(
            [
                ("show", "Slime Season 2", 2, episode)
                for episode in (25, 26)
            ],
            minimum_episodes=1,
        )["show"]
        season_detail = self._season_detail(2, 24, date(2021, 1, 12))

        first = infer_overflow_tmdb_special_mapping(
            source_season=2,
            source_episode=25,
            detail=detail,
            source_season_detail=season_detail,
            special_season_detail=self._slime_specials_detail(),
            directory_evidence=evidence,
            directory_member_count=2,
        )
        second = infer_overflow_tmdb_special_mapping(
            source_season=2,
            source_episode=26,
            detail=detail,
            source_season_detail=season_detail,
            special_season_detail=self._slime_specials_detail(),
            directory_evidence=evidence,
            directory_member_count=2,
        )

        assert first is not None
        self.assertEqual((first.target_season, first.target_episode), (0, 7))
        assert second is not None
        self.assertEqual((second.target_season, second.target_episode), (0, 8))
        self.assertEqual(first.mode, "tmdb_special")
        self.assertEqual(first.confidence, 1.0)

    def test_overflow_special_mapping_accepts_complete_regular_season_plus_tail(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 24},
            {"season_number": 2, "episode_count": 24},
        ]}
        evidence = build_directory_episode_evidence([
            ("show", "Slime Season 2", 2, episode)
            for episode in range(1, 27)
        ])["show"]

        mapping = infer_overflow_tmdb_special_mapping(
            source_season=2,
            source_episode=26,
            detail=detail,
            source_season_detail=self._season_detail(2, 24, date(2021, 1, 12)),
            special_season_detail=self._slime_specials_detail(),
            directory_evidence=evidence,
            directory_member_count=26,
        )

        assert mapping is not None
        self.assertEqual((mapping.target_season, mapping.target_episode), (0, 8))

    def test_overflow_special_mapping_rejects_partial_or_mixed_directory(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 24},
            {"season_number": 2, "episode_count": 24},
        ]}
        evidence = build_directory_episode_evidence(
            [("show", "Slime Season 2", 2, 25)],
            minimum_episodes=1,
        )["show"]
        kwargs = {
            "source_season": 2,
            "source_episode": 25,
            "detail": detail,
            "source_season_detail": self._season_detail(
                2, 24, date(2021, 1, 12)
            ),
            "special_season_detail": self._slime_specials_detail(),
            "directory_evidence": evidence,
        }

        self.assertIsNone(infer_overflow_tmdb_special_mapping(
            **kwargs, directory_member_count=1,
        ))
        self.assertIsNone(infer_overflow_tmdb_special_mapping(
            **kwargs, directory_member_count=2,
        ))

    def test_release_range_parser_accepts_common_pack_notation(self):
        self.assertEqual(
            extract_release_episode_range("Example Show S01E01-E24"),
            (1, 1, 24),
        )
        self.assertEqual(
            extract_release_episode_range("[01-20 FIN][1080P]"),
            (None, 1, 20),
        )
        self.assertEqual(
            extract_release_episode_range("D4DJ All Mix S02 | 01-12 [1080P]"),
            (2, 1, 12),
        )

    def test_release_range_parser_accepts_fullwidth_tilde_and_rejects_cross_season(self):
        self.assertEqual(
            extract_release_episode_range("[01～20 FIN][1080P]"),
            (None, 1, 20),
        )
        self.assertEqual(
            extract_release_episode_range("Example Show S01E11-S02E03"),
            (None, None, None),
        )

    def test_s01_absolute_pack_rolls_over_tmdb_seasons(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 10},
            {"season_number": 2, "episode_count": 14},
        ]}
        mapping = infer_episode_mapping(
            source_season=1,
            source_episode=11,
            parent_path="Example Show S01E01-E24",
            detail=detail,
        )
        self.assertTrue(mapping.changed)
        self.assertEqual(mapping.mode, "absolute")
        self.assertEqual((mapping.target_season, mapping.target_episode), (2, 1))

    def test_second_season_continued_numbering_rebases_to_episode_one(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 12},
        ]}
        mapping = infer_episode_mapping(
            source_season=2,
            source_episode=13,
            parent_path="Example Show S02E13-E24",
            detail=detail,
        )
        self.assertTrue(mapping.changed)
        self.assertEqual(mapping.mode, "season_continuous")
        self.assertEqual((mapping.target_season, mapping.target_episode), (2, 1))

    def test_auto_mode_never_changes_a_position_that_exists_in_tmdb(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 24},
        ]}
        mapping = infer_episode_mapping(
            source_season=2,
            source_episode=13,
            parent_path="Example Show S02E13-E24",
            detail=detail,
        )
        self.assertFalse(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (2, 13))

    def test_specials_and_missing_tmdb_counts_stay_unchanged(self):
        special = infer_episode_mapping(
            source_season=0, source_episode=1, parent_path="Specials", detail={}
        )
        unknown = infer_episode_mapping(
            source_season=2, source_episode=13, parent_path="Show", detail={}
        )
        self.assertFalse(special.changed)
        self.assertFalse(unknown.changed)

    def test_cumulative_mapping_requires_complete_previous_seasons(self):
        scenarios = (
            (1, 1, 1, "auto"),
            (1, 1, 1, "absolute"),
            (2, 1, 13, "auto"),
            (2, 1, 13, "absolute"),
            (1, 3, 13, "auto"),
            (1, 3, 13, "season_continuous"),
            (2, 3, 13, "auto"),
            (2, 3, 13, "season_continuous"),
        )
        # 分别覆盖整季缺失、容量字段缺失、未知容量和零容量。
        for unavailable in (None, {}, {"episode_count": None}, {"episode_count": 0}):
            for missing_season, source_season, episode, mode in scenarios:
                with self.subTest(
                    missing_season=missing_season, unavailable=unavailable,
                    source_season=source_season, mode=mode,
                ):
                    seasons: list[dict[str, object]] = [
                        {"season_number": number, "episode_count": 12}
                        for number in (1, 2, 3) if number != missing_season
                    ]
                    if unavailable is not None:
                        seasons.append({"season_number": missing_season, **unavailable})
                    mapping = infer_episode_mapping(
                        source_season=source_season, source_episode=episode,
                        parent_path=(
                            f"Example Show S{source_season:02d}"
                            f"E{episode:02d}-E{episode + 11:02d}"
                        ),
                        detail={"seasons": seasons}, mode=mode,
                    )

                    self.assertFalse(mapping.changed)
                    self.assertEqual(
                        (mapping.target_season, mapping.target_episode),
                        (source_season, episode),
                    )
                    self.assertEqual(mapping.confidence, 0.0)

    def test_complete_prefix_maps_without_requiring_later_season_counts(self):
        detail = {"seasons": [
            {"season_number": 3, "episode_count": 0},
            {"season_number": 2, "episode_count": 12},
            {"season_number": 4, "episode_count": 12},
            {"season_number": 1, "episode_count": 12},
        ]}
        for source_season, mode in (
            (1, "auto"), (1, "absolute"),
            (2, "auto"), (2, "season_continuous"),
        ):
            with self.subTest(source_season=source_season, mode=mode):
                mapping = infer_episode_mapping(
                    source_season=source_season, source_episode=13,
                    parent_path=f"Example Show S{source_season:02d}E13-E24",
                    detail=detail, mode=mode,
                )
                self.assertEqual((mapping.target_season, mapping.target_episode), (2, 1))
                self.assertTrue(mapping.changed)
                self.assertGreaterEqual(mapping.confidence, 0.9)

        ordinary = infer_episode_mapping(
            source_season=4, source_episode=1, detail=detail,
        )
        self.assertFalse(ordinary.changed)
        self.assertEqual(ordinary.confidence, 1.0)

    def test_single_tmdb_season_still_maps_proven_merged_absolute_range(self):
        mapping = infer_episode_mapping(
            source_season=3, source_episode=49,
            parent_path="Example Show S03E49-E60",
            detail={"seasons": [{"season_number": 1, "episode_count": 92}]},
        )
        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 49))
        self.assertEqual(mapping.mode, "absolute")
        self.assertGreaterEqual(mapping.confidence, 0.9)

    def test_isolated_continued_episode_is_not_rebased_without_directory_evidence(self):
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 13},
        ]}
        mapping = infer_episode_mapping(
            source_season=2, source_episode=13, parent_path="Example Show", detail=detail,
        )

        self.assertFalse(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (2, 13))
        self.assertEqual(mapping.reason, "identity")

    def test_directory_evidence_rebases_second_season_continued_numbering(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Second Season", 2, episode)
            for episode in range(13, 26)
        ])["show"]
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 13},
        ]}

        first = infer_episode_mapping(
            source_season=2, source_episode=13, parent_path="Example Show Second Season",
            detail=detail, directory_evidence=evidence,
        )
        last = infer_episode_mapping(
            source_season=2, source_episode=25, parent_path="Example Show Second Season",
            detail=detail, directory_evidence=evidence,
        )

        self.assertEqual((first.target_season, first.target_episode), (2, 1))
        self.assertEqual((last.target_season, last.target_episode), (2, 13))
        self.assertEqual(first.mode, "season_continuous")

    def test_later_season_absolute_ranges_rebase_with_full_directory_evidence(self):
        detail = {"seasons": [
            {"season_number": season, "episode_count": 24}
            for season in range(1, 5)
        ]}
        cases = (
            (3, 49, 72, (3, 1), (3, 24)),
            (4, 73, 92, (4, 1), (4, 20)),
        )

        for season, start, end, expected_first, expected_last in cases:
            with self.subTest(season=season):
                evidence = build_directory_episode_evidence([
                    ("show", f"Slime Season {season}", season, episode)
                    for episode in range(start, end + 1)
                ])["show"]
                first = infer_episode_mapping(
                    source_season=season,
                    source_episode=start,
                    parent_path=f"Slime Season {season}",
                    detail=detail,
                    directory_evidence=evidence,
                )
                last = infer_episode_mapping(
                    source_season=season,
                    source_episode=end,
                    parent_path=f"Slime Season {season}",
                    detail=detail,
                    directory_evidence=evidence,
                )

                self.assertEqual(
                    (first.target_season, first.target_episode), expected_first
                )
                self.assertEqual(
                    (last.target_season, last.target_episode), expected_last
                )
                self.assertEqual(first.mode, "season_continuous")
                self.assertEqual(last.mode, "season_continuous")

    def test_long_later_tmdb_season_keeps_still_valid_source_positions(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Season 3", 3, episode)
            for episode in range(49, 73)
        ])["show"]
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 24},
            {"season_number": 2, "episode_count": 24},
            {"season_number": 3, "episode_count": 60},
        ]}

        valid = infer_episode_mapping(
            source_season=3,
            source_episode=49,
            parent_path="Example Show Season 3",
            detail=detail,
            directory_evidence=evidence,
        )
        outlier = infer_episode_mapping(
            source_season=3,
            source_episode=61,
            parent_path="Example Show Season 3",
            detail=detail,
            directory_evidence=evidence,
        )

        self.assertFalse(valid.changed)
        self.assertEqual((valid.target_season, valid.target_episode), (3, 49))
        self.assertFalse(outlier.changed)
        self.assertEqual((outlier.target_season, outlier.target_episode), (3, 61))
        self.assertEqual(outlier.confidence, 0.0)

    def test_explicit_reset_season_outliers_never_wrap_backwards(self):
        evidence = build_directory_episode_evidence([
            ("show", "Slime Season 2", 2, episode)
            for episode in range(1, 27)
        ])["show"]
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 24},
            {"season_number": 2, "episode_count": 24},
        ]}

        valid = infer_episode_mapping(
            source_season=2,
            source_episode=24,
            parent_path="Slime Season 2",
            detail=detail,
            directory_evidence=evidence,
        )
        first_outlier = infer_episode_mapping(
            source_season=2,
            source_episode=25,
            parent_path="Slime Season 2",
            detail=detail,
            directory_evidence=evidence,
        )
        second_outlier = infer_episode_mapping(
            source_season=2,
            source_episode=26,
            parent_path="Slime Season 2",
            detail=detail,
            directory_evidence=evidence,
        )

        self.assertFalse(valid.changed)
        self.assertEqual(
            (first_outlier.target_season, first_outlier.target_episode), (2, 25)
        )
        self.assertEqual(
            (second_outlier.target_season, second_outlier.target_episode), (2, 26)
        )
        self.assertEqual(first_outlier.confidence, 0.0)
        self.assertEqual(second_outlier.confidence, 0.0)

    def test_missing_tmdb_season_reset_range_is_not_guessed_as_absolute(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Season 3", 3, episode)
            for episode in range(1, 13)
        ])["show"]
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 92},
        ]}

        mapping = infer_episode_mapping(
            source_season=3,
            source_episode=1,
            parent_path="Example Show Season 3",
            detail=detail,
            directory_evidence=evidence,
        )

        self.assertFalse(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (3, 1))
        self.assertEqual(mapping.confidence, 0.0)

    def test_ordinary_partial_later_season_keeps_standard_positions(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Season 3", 3, episode)
            for episode in range(13, 25)
        ])["show"]
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 24},
            {"season_number": 2, "episode_count": 24},
            {"season_number": 3, "episode_count": 24},
        ]}

        for episode in (13, 18, 24):
            with self.subTest(episode=episode):
                mapping = infer_episode_mapping(
                    source_season=3,
                    source_episode=episode,
                    parent_path="Example Show Season 3",
                    detail=detail,
                    directory_evidence=evidence,
                )
                self.assertFalse(mapping.changed)
                self.assertEqual(
                    (mapping.target_season, mapping.target_episode), (3, episode)
                )

    def test_auto_mode_does_not_guess_low_merged_season_absolute_numbering(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Second Season", 2, episode)
            for episode in range(13, 26)
        ])["show"]
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 25},
        ]}

        mapping = infer_episode_mapping(
            source_season=2, source_episode=13, parent_path="Example Show Second Season",
            detail=detail, directory_evidence=evidence,
        )

        self.assertFalse(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (2, 13))
        self.assertEqual(mapping.confidence, 0.0)

    def test_explicit_absolute_mode_keeps_manual_merged_season_mapping(self):
        detail = {"seasons": [{"season_number": 1, "episode_count": 25}]}

        mapping = infer_episode_mapping(
            source_season=2,
            source_episode=13,
            parent_path="Example Show Second Season",
            detail=detail,
            mode="absolute",
        )

        self.assertTrue(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 13))
        self.assertEqual(mapping.mode, "absolute")

    def test_missing_later_season_mid_range_is_not_treated_as_absolute(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Season 3", 3, episode)
            for episode in range(10, 13)
        ])["show"]
        detail = {"seasons": [{"season_number": 1, "episode_count": 92}]}

        mapping = infer_episode_mapping(
            source_season=3,
            source_episode=10,
            parent_path="Example Show Season 3",
            detail=detail,
            directory_evidence=evidence,
        )

        self.assertFalse(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (3, 10))
        self.assertEqual(mapping.reason, "mapping_not_provable")
        self.assertEqual(mapping.confidence, 0.0)

    @staticmethod
    def _split_cour_season_detail(*, missing_air_date: int | None = None):
        episodes = []
        first_start = date(2026, 1, 11)
        second_start = date(2026, 7, 5)
        for number in range(1, 26):
            if number <= 12:
                aired_on = first_start + timedelta(days=7 * (number - 1))
            else:
                aired_on = second_start + timedelta(days=7 * (number - 13))
            episodes.append({
                "episode_number": number,
                "air_date": "" if number == missing_air_date else aired_on.isoformat(),
            })
        return {"season_number": 1, "episodes": episodes}

    @staticmethod
    def _multi_release_seasons_merged_into_one_tmdb_season():
        """四个正式季度被 TMDB 合并为单一 Season 01 的时间线。"""
        episodes = []
        segments = (
            (1, 25, date(2016, 4, 4)),
            (26, 50, date(2020, 7, 8)),
            (51, 66, date(2024, 10, 2)),
            (67, 85, date(2026, 4, 1)),
        )
        for start, end, aired_from in segments:
            for number in range(start, end + 1):
                episodes.append({
                    "episode_number": number,
                    "air_date": (
                        aired_from + timedelta(days=7 * (number - start))
                    ).isoformat(),
                })
        return {"season_number": 1, "episodes": episodes}

    def test_explicit_publisher_second_cour_maps_into_merged_tmdb_season(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=2,
            source_episode=6,
            detail={"seasons": [{"season_number": 1, "episode_count": 25}]},
            season_detail=self._split_cour_season_detail(),
        )

        self.assertTrue(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 18))
        self.assertEqual((mapping.range_start, mapping.range_end), (13, 25))
        self.assertEqual(mapping.mode, "absolute")
        self.assertEqual(
            mapping.reason, "publisher_cour_mapped_to_merged_tmdb_season"
        )
        self.assertEqual(mapping.confidence, 1.0)

    def test_merged_tmdb_cour_mapping_allows_same_day_batch_dates(self):
        season_detail = self._split_cour_season_detail()
        episodes = season_detail["episodes"]
        episodes[1]["air_date"] = episodes[0]["air_date"]
        episodes[2]["air_date"] = episodes[0]["air_date"]
        episodes[13]["air_date"] = episodes[12]["air_date"]

        mapping = infer_merged_season_cour_mapping(
            source_season=2,
            source_episode=6,
            detail={"seasons": [{"season_number": 1, "episode_count": 25}]},
            season_detail=season_detail,
        )

        self.assertTrue(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 18))
        self.assertEqual(
            mapping.reason, "publisher_cour_mapped_to_merged_tmdb_season"
        )

    def test_merged_tmdb_cour_mapping_rejects_ambiguous_extra_segments(self):
        season_detail = self._split_cour_season_detail()
        episodes = season_detail["episodes"]
        third_start = date(2027, 1, 10)
        for number in range(26, 29):
            episodes.append({
                "episode_number": number,
                "air_date": (
                    third_start + timedelta(days=7 * (number - 26))
                ).isoformat(),
            })

        mapping = infer_merged_season_cour_mapping(
            source_season=2,
            source_episode=6,
            detail={"seasons": [{"season_number": 1, "episode_count": 28}]},
            season_detail=season_detail,
        )

        self.assertFalse(mapping.changed)
        self.assertEqual(mapping.confidence, 0.0)
        self.assertEqual(mapping.reason, "merged_season_cour_not_provable")

    def test_complete_absolute_cour_range_maps_into_merged_tmdb_season(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Second Season", 2, episode)
            for episode in range(13, 26)
        ])["show"]

        mapping = infer_merged_season_cour_mapping(
            source_season=2,
            source_episode=25,
            detail={"seasons": [{"season_number": 1, "episode_count": 25}]},
            season_detail=self._split_cour_season_detail(),
            directory_evidence=evidence,
        )

        self.assertTrue(mapping.changed)
        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 25))
        self.assertEqual((mapping.range_start, mapping.range_end), (13, 25))
        self.assertEqual(
            mapping.reason,
            "publisher_absolute_cour_mapped_to_merged_tmdb_season",
        )
        self.assertEqual(mapping.confidence, 1.0)

    def test_merged_tmdb_cour_mapping_fails_closed_without_strong_hiatus(self):
        episodes = [
            {
                "episode_number": number,
                "air_date": (date(2026, 1, 11) + timedelta(days=7 * (number - 1))).isoformat(),
            }
            for number in range(1, 26)
        ]

        mapping = infer_merged_season_cour_mapping(
            source_season=2, source_episode=6,
            detail={"seasons": [{"season_number": 1, "episode_count": 25}]},
            season_detail={"season_number": 1, "episodes": episodes},
        )

        self.assertFalse(mapping.changed)
        self.assertEqual(mapping.confidence, 0.0)

    def test_merged_tmdb_cour_mapping_fails_closed_on_incomplete_episode_dates(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=2, source_episode=6,
            detail={"seasons": [{"season_number": 1, "episode_count": 25}]},
            season_detail=self._split_cour_season_detail(missing_air_date=13),
        )

        self.assertFalse(mapping.changed)
        self.assertEqual(mapping.confidence, 0.0)

    def test_merged_tmdb_cour_mapping_rejects_episode_outside_target_segment(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=2, source_episode=14,
            detail={"seasons": [{"season_number": 1, "episode_count": 25}]},
            season_detail=self._split_cour_season_detail(),
        )

        self.assertFalse(mapping.changed)
        self.assertEqual(mapping.confidence, 0.0)

    def test_formal_second_season_year_maps_reset_numbering(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=2,
            source_episode=25,
            source_year="2020",
            detail={"seasons": [{"season_number": 1, "episode_count": 85}]},
            season_detail=self._multi_release_seasons_merged_into_one_tmdb_season(),
        )

        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 50))
        self.assertEqual((mapping.range_start, mapping.range_end), (26, 50))
        self.assertEqual(
            mapping.reason,
            "publisher_season_mapped_to_merged_tmdb_season",
        )
        self.assertEqual(mapping.confidence, 1.0)

    def test_complete_third_season_pack_maps_without_source_year(self):
        evidence = build_directory_episode_evidence([
            ("season3", "Example Show S3", 3, episode)
            for episode in range(1, 17)
        ])["season3"]

        mapping = infer_merged_season_cour_mapping(
            source_season=3,
            source_episode=16,
            detail={"seasons": [{"season_number": 1, "episode_count": 85}]},
            season_detail=self._multi_release_seasons_merged_into_one_tmdb_season(),
            directory_evidence=evidence,
        )

        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 66))
        self.assertEqual((mapping.range_start, mapping.range_end), (51, 66))

    def test_partial_fourth_season_pack_maps_with_contiguous_directory_evidence(self):
        evidence = build_directory_episode_evidence([
            ("season4", "Example Show S04 | 01-11", 4, episode)
            for episode in range(1, 12)
        ])["season4"]

        mapping = infer_merged_season_cour_mapping(
            source_season=4,
            source_episode=11,
            detail={"seasons": [{"season_number": 1, "episode_count": 85}]},
            season_detail=self._multi_release_seasons_merged_into_one_tmdb_season(),
            directory_evidence=evidence,
        )

        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 77))
        self.assertEqual((mapping.range_start, mapping.range_end), (67, 85))

    def test_long_second_release_does_not_flip_from_reset_to_absolute_at_overlap(self):
        episodes = [
            {"episode_number": n, "air_date": (
                date(2023, 6, 30) + timedelta(weeks=n - 1) if n <= 52
                else date(2026, 1, 1) + timedelta(weeks=n - 53)
            ).isoformat()}
            for n in range(1, 109)
        ]
        options = dict(
            source_season=2, source_episode=53, source_year="2026",
            detail={"seasons": [{"season_number": 1, "episode_count": 108}]},
            season_detail={"season_number": 1, "episodes": episodes},
        )
        for start, end, expected in ((1, 53, 105), (53, 108, 53), (53, 55, None), (53, 53, None)):
            with self.subTest(start=start, end=end):
                directory = build_directory_episode_evidence([
                    ("show", "示例 第二季", 2, episode) for episode in range(start, end + 1)
                ])
                mapping = infer_release_episode_mapping(**options, directory_evidence=directory.get("show"))
                if expected is not None:
                    self.assertEqual((mapping.target_season, mapping.target_episode), (1, expected))
                else:
                    self.assertFalse(mapping.changed)
                    self.assertEqual(mapping.confidence, 0)

    def test_formal_fourth_season_accepts_year_proven_absolute_episode(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=4,
            source_episode=69,
            source_year="2026",
            detail={"seasons": [{"season_number": 1, "episode_count": 85}]},
            season_detail=self._multi_release_seasons_merged_into_one_tmdb_season(),
        )

        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 69))
        self.assertEqual(
            mapping.reason,
            "publisher_absolute_season_mapped_to_merged_tmdb_season",
        )

    def test_terminal_formal_season_ordinal_maps_reset_number_without_year(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=4,
            source_episode=11,
            detail={"seasons": [{"season_number": 1, "episode_count": 85}]},
            season_detail=self._multi_release_seasons_merged_into_one_tmdb_season(),
        )

        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 77))
        self.assertEqual((mapping.range_start, mapping.range_end), (67, 85))
        self.assertEqual(
            mapping.reason,
            "publisher_cour_mapped_to_merged_tmdb_season",
        )

    def test_terminal_formal_season_ordinal_detects_absolute_number_without_year(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=4,
            source_episode=69,
            detail={"seasons": [{"season_number": 1, "episode_count": 85}]},
            season_detail=self._multi_release_seasons_merged_into_one_tmdb_season(),
        )

        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 69))
        self.assertEqual(
            mapping.reason,
            "publisher_absolute_season_mapped_to_merged_tmdb_season",
        )

    def test_formal_season_mapping_fails_closed_without_year_or_pack_evidence(self):
        mapping = infer_merged_season_cour_mapping(
            source_season=3,
            source_episode=11,
            detail={"seasons": [{"season_number": 1, "episode_count": 85}]},
            season_detail=self._multi_release_seasons_merged_into_one_tmdb_season(),
        )

        self.assertFalse(mapping.changed)
        self.assertEqual(mapping.confidence, 0.0)

    def test_non_contiguous_pack_does_not_create_mapping_evidence(self):
        evidence = build_directory_episode_evidence([
            ("show", "Example Show Second Season", 2, 13),
            ("show", "Example Show Second Season", 2, 15),
            ("show", "Example Show Second Season", 2, 16),
        ])

        self.assertNotIn("show", evidence)

    def test_bare_contiguous_pack_from_episode_one_can_form_absolute_evidence(self):
        evidence = build_directory_episode_evidence([
            ("boruto", "Boruto Episode 1-156", None, episode)
            for episode in range(1, 157)
        ])["boruto"]
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 52},
            {"season_number": 2, "episode_count": 52},
            {"season_number": 3, "episode_count": 52},
        ]}

        self.assertEqual(evidence.source_season, 1)
        self.assertEqual((evidence.range_start, evidence.range_end), (1, 156))
        self.assertEqual(evidence.episode_count, 156)
        first = infer_episode_mapping(
            source_season=1, source_episode=1, detail=detail,
            directory_evidence=evidence,
        )
        second_season = infer_episode_mapping(
            source_season=1, source_episode=53, detail=detail,
            directory_evidence=evidence,
        )
        last = infer_episode_mapping(
            source_season=1, source_episode=156, detail=detail,
            directory_evidence=evidence,
        )

        self.assertEqual((first.target_season, first.target_episode), (1, 1))
        self.assertEqual((second_season.target_season, second_season.target_episode), (2, 1))
        self.assertEqual((last.target_season, last.target_episode), (3, 52))
        self.assertEqual(second_season.mode, "absolute")
        self.assertEqual(last.mode, "absolute")

    def test_bare_episode_evidence_fails_closed_without_complete_single_mode_sequence(self):
        cases: dict[str, list[tuple[str, str, int | None, int | None]]] = {
            "missing_first": [
                ("show", "Show", None, episode) for episode in range(2, 6)
            ],
            "non_contiguous": [
                ("show", "Show", None, episode) for episode in (1, 2, 4)
            ],
            "mixed_season": [
                ("show", "Show", None, 1),
                ("show", "Show", 1, 2),
                ("show", "Show", 1, 3),
            ],
        }
        for label, entries in cases.items():
            with self.subTest(label=label):
                self.assertNotIn("show", build_directory_episode_evidence(entries))


class DirectoryScrapeEpisodeMappingTests(unittest.TestCase):
    def test_manual_preview_position_overrides_use_the_same_mapping_plan(self):
        videos = tuple(
            MediaSnapshot(
                file_id=f"e{episode}",
                parent_id="show",
                name=f"Example Show S02E{episode:02d}.mkv",
                size=1024,
                etag=f"etag-{episode}",
                role="video",
                relative_dir="",
                season=2,
                episode=episode,
            )
            for episode in range(13, 25)
        )
        inspection = DirectoryInspection(
            directory_id="show",
            directory_name="Example Show S02E13-E24",
            media_type="tv",
            suggested_query="Example Show",
            videos=videos,
            companions=(),
            counts={"videos": 12},
            mixed=False,
            fingerprint="fixture",
            season=2,
        )
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 12},
        ]}

        overrides, mappings = DirectoryScrapeService._mapped_position_overrides(
            inspection, detail, "auto",
        )

        self.assertEqual(overrides[("", videos[0].name)], (2, 1))
        self.assertEqual(overrides[("", videos[-1].name)], (2, 12))
        self.assertEqual(mappings["e13"].source_episode, 13)
        self.assertEqual(mappings["e13"].target_episode, 1)
        self.assertTrue(all(item.changed for item in mappings.values()))

    def test_low_merged_season_range_fails_closed_without_cour_evidence(self):
        videos = tuple(
            MediaSnapshot(
                file_id=f"e{episode}", parent_id="show",
                name=f"Example Show S02E{episode:02d}.mkv", size=1024,
                etag=f"etag-{episode}", role="video", relative_dir="",
                season=2, episode=episode,
            )
            for episode in range(13, 25)
        )
        inspection = DirectoryInspection(
            directory_id="show", directory_name="Example Show S02E13-E24",
            media_type="tv", suggested_query="Example Show", videos=videos,
            companions=(), counts={"videos": 12}, mixed=False,
            fingerprint="fixture", season=2,
        )
        detail = {"seasons": [{"season_number": 1, "episode_count": 25}]}
        loader = Mock(return_value=EpisodeMappingTests._split_cour_season_detail())

        overrides, mappings = DirectoryScrapeService._mapped_position_overrides(
            inspection, detail, "auto", season_detail_loader=loader,
        )

        self.assertEqual(overrides[("", videos[0].name)], (2, 13))
        self.assertEqual(overrides[("", videos[-1].name)], (2, 24))
        self.assertFalse(mappings["e13"].changed)
        self.assertEqual(mappings["e13"].confidence, 0.0)
        loader.assert_not_called()

    def test_isolated_second_season_episode_does_not_trigger_split_cour_probe(self):
        video = MediaSnapshot(
            file_id="e1", parent_id="show",
            name="Example Show S02E01.mkv", size=1024,
            etag="etag-1", role="video", relative_dir="",
            season=2, episode=1,
        )
        inspection = DirectoryInspection(
            directory_id="show", directory_name="Example Show Second Cour",
            media_type="tv", suggested_query="Example Show", videos=(video,),
            companions=(), counts={"videos": 1}, mixed=False,
            fingerprint="fixture", season=2,
        )
        detail = {"id": 100, "seasons": [{"season_number": 1, "episode_count": 25}]}
        loader = Mock(return_value=EpisodeMappingTests._split_cour_season_detail())

        overrides, mappings = DirectoryScrapeService._mapped_position_overrides(
            inspection, detail, "auto", season_detail_loader=loader,
        )

        self.assertEqual(overrides[("", video.name)], (2, 1))
        self.assertEqual(mappings["e1"].mode, "auto")
        loader.assert_not_called()

    def test_two_episode_sample_does_not_trigger_split_cour_probe(self):
        videos = tuple(
            MediaSnapshot(
                file_id=f"e{episode}", parent_id="show",
                name=f"Example Show S02E{episode:02d}.mkv", size=1024,
                etag=f"etag-{episode}", role="video", relative_dir="",
                season=2, episode=episode,
            )
            for episode in range(1, 3)
        )
        inspection = DirectoryInspection(
            directory_id="show", directory_name="Example Show Second Cour",
            media_type="tv", suggested_query="Example Show", videos=videos,
            companions=(), counts={"videos": 2}, mixed=False,
            fingerprint="fixture", season=2,
        )
        detail = {"id": 100, "seasons": [{"season_number": 1, "episode_count": 25}]}
        loader = Mock(return_value=EpisodeMappingTests._split_cour_season_detail())

        overrides, mappings = DirectoryScrapeService._mapped_position_overrides(
            inspection, detail, "auto", season_detail_loader=loader,
        )

        self.assertEqual(overrides[("", videos[0].name)], (2, 1))
        self.assertEqual(overrides[("", videos[1].name)], (2, 2))
        self.assertTrue(all(item.mode == "auto" for item in mappings.values()))
        loader.assert_not_called()

    def test_split_cour_mapping_rebases_second_release_season_into_merged_tmdb_season(self):
        videos = tuple(
            MediaSnapshot(
                file_id=f"e{episode}", parent_id="show",
                name=f"Example Show S02E{episode:02d}.mkv", size=1024,
                etag=f"etag-{episode}", role="video", relative_dir="",
                season=2, episode=episode,
            )
            for episode in range(1, 14)
        )
        inspection = DirectoryInspection(
            directory_id="show", directory_name="Example Show Second Cour",
            media_type="tv", suggested_query="Example Show", videos=videos,
            companions=(), counts={"videos": 13}, mixed=False,
            fingerprint="fixture", season=2,
        )
        detail = {"id": 100, "seasons": [{"season_number": 1, "episode_count": 25}]}
        loader = Mock(return_value=EpisodeMappingTests._split_cour_season_detail())

        overrides, mappings = DirectoryScrapeService._mapped_position_overrides(
            inspection, detail, "auto", season_detail_loader=loader,
        )

        self.assertEqual(overrides[("", videos[0].name)], (1, 13))
        self.assertEqual(overrides[("", videos[-1].name)], (1, 25))
        self.assertTrue(all(item.reason == "publisher_cour_mapped_to_merged_tmdb_season" for item in mappings.values()))
        loader.assert_called_once_with("100", 1)

    def test_manual_overrides_distinguish_root_and_nested_duplicate_filenames(self):
        videos = (
            MediaSnapshot(
                file_id="root", parent_id="show", name="Show.S02E13.mkv",
                size=1024, etag="root", role="video", relative_dir="",
                season=2, episode=13,
            ),
            MediaSnapshot(
                file_id="nested", parent_id="nested", name="Show.S02E13.mkv",
                size=1024, etag="nested", role="video", relative_dir="Disc 2",
                season=2, episode=14,
            ),
        )
        inspection = DirectoryInspection(
            directory_id="show", directory_name="Example Show Second Season",
            media_type="tv", suggested_query="Example Show", videos=videos,
            companions=(), counts={"videos": 2}, mixed=False,
            fingerprint="fixture", season=2,
        )
        overrides, _mappings = DirectoryScrapeService._mapped_position_overrides(
            inspection, {"seasons": [{"season_number": 1, "episode_count": 24}]},
            "auto", season_override=1,
        )

        class Delegate:
            @staticmethod
            def parse_media(filename, parent_path="", match=None):
                return release_parse_result(
                    {"type": "tv", "season": 2, "episode": 13},
                    filename=filename, parent_path=parent_path,
                )

        scraper = FixedMatchScraper(
            cast(TMDBScraper, Delegate()),
            MatchResult(tmdb_id="100", title="Example Show", year="2026", media_type="tv"),
            season_override=1,
            position_overrides=overrides,
        )

        self.assertEqual(
            scraper.parse_source_position("Show.S02E13.mkv", "Example Show Second Season"),
            (2, 13),
        )
        root_parse = scraper.parse_media(
            "Show.S02E13.mkv", "Example Show Second Season"
        )
        self.assertEqual(
            (root_parse.effective_season, root_parse.effective_episode),
            (1, 13),
        )
        self.assertEqual(
            scraper.parse_source_position(
                "Show.S02E13.mkv", "Example Show Second Season/Disc 2"
            ),
            (2, 13),
        )
        nested_parse = scraper.parse_media(
            "Show.S02E13.mkv", "Example Show Second Season/Disc 2"
        )
        self.assertEqual(
            (nested_parse.effective_season, nested_parse.effective_episode),
            (1, 14),
        )

    def test_fixed_match_validation_capability_is_independent_from_remapping(self):
        class Delegate:
            @staticmethod
            def parse_media(filename, parent_path="", match=None):
                return release_parse_result(
                    {"type": "tv", "season": 2, "episode": 13},
                    filename=filename,
                    parent_path=parent_path,
                )

            @staticmethod
            def validate_position(detail, media_type, season, episode):
                return {"required": True, "passed": True}

            @staticmethod
            def position_validation_error(validation):
                return "invalid"

        scraper = FixedMatchScraper(
            cast(TMDBScraper, Delegate()),
            MatchResult(
                tmdb_id="100", provider="tmdb", title="Example Show",
                year="2026", media_type="tv",
            ),
        )

        self.assertTrue(scraper.supports_tmdb_position_validation)
        self.assertFalse(scraper.map_source_positions)
        self.assertEqual(scraper.get_tv_season_detail("100", 1), {})

    def test_fixed_match_force_refresh_bypasses_fixed_detail_snapshot(self):
        class Delegate:
            def __init__(self):
                self.calls = []
                self.result_id = 100

            def get_detail(self, tmdb_id, media_type, *, force_refresh=False):
                self.calls.append((tmdb_id, media_type, force_refresh))
                return {
                    "id": self.result_id,
                    "seasons": [{"season_number": 1, "episode_count": 24}],
                }

        delegate = Delegate()
        scraper = FixedMatchScraper(
            cast(TMDBScraper, delegate),
            MatchResult(
                tmdb_id="100", provider="tmdb", title="Example Show",
                year="2026", media_type="tv",
            ),
            {"id": 100, "seasons": [{"season_number": 1, "episode_count": 12}]},
        )

        cached = scraper.get_detail("100", "tv")
        refreshed = scraper.get_detail("100", "tv", force_refresh=True)
        cached_after_refresh = scraper.get_detail("100", "tv")

        self.assertEqual(cached["seasons"][0]["episode_count"], 12)
        self.assertEqual(refreshed["seasons"][0]["episode_count"], 24)
        self.assertEqual(cached_after_refresh["seasons"][0]["episode_count"], 24)

        delegate.result_id = 999
        self.assertEqual(scraper.get_detail("100", "tv", force_refresh=True), {})
        self.assertEqual(
            scraper.get_detail("100", "tv")["seasons"][0]["episode_count"], 24
        )
        self.assertEqual(
            delegate.calls,
            [("100", "tv", True), ("100", "tv", True)],
        )

    def test_force_refresh_type_error_never_retries_without_refresh(self):
        from types import SimpleNamespace
        from app.modules.organize import Organizer

        for wrapped in (False, True):
            with self.subTest(wrapped=wrapped):
                calls = []
                def detail(_id, _kind, *, force_refresh=False):
                    calls.append(force_refresh)
                    if force_refresh:
                        raise TypeError("metadata decoder failed")
                    return {"id": 100, "seasons": [{"season_number": 1, "episode_count": 12}]}
                delegate = SimpleNamespace(get_detail=detail)
                scraper = FixedMatchScraper(
                    cast(TMDBScraper, delegate), MatchResult(tmdb_id="100", media_type="tv"),
                    {"id": 100, "seasons": [{"season_number": 1, "episode_count": 12}]},
                ) if wrapped else delegate
                organizer = Organizer(client=cast(GuangYaClient, object()), scraper=cast(TMDBScraper, scraper))
                organizer._detail("100", "tv")
                calls.clear()
                with self.assertRaisesRegex(TypeError, "metadata decoder failed"):
                    organizer._detail("100", "tv", force_refresh=True)
                self.assertEqual(calls, [True])
                self.assertNotIn(("100", "tv"), organizer._detail_cache)

    def test_manual_season_override_remains_final_archive_season(self):
        videos = tuple(
            MediaSnapshot(
                file_id=f"e{episode}", parent_id="show",
                name=f"Example Show S02E{episode:02d}.mkv", size=1024,
                etag=f"etag-{episode}", role="video", relative_dir="",
                season=2, episode=episode,
            )
            for episode in range(13, 26)
        )
        inspection = DirectoryInspection(
            directory_id="show", directory_name="Example Show Second Season",
            media_type="tv", suggested_query="Example Show", videos=videos,
            companions=(), counts={"videos": 13}, mixed=False,
            fingerprint="fixture", season=2,
        )
        detail = {"seasons": [
            {"season_number": 1, "episode_count": 12},
            {"season_number": 2, "episode_count": 13},
        ]}

        overrides, mappings = DirectoryScrapeService._mapped_position_overrides(
            inspection, detail, "auto", season_override=1,
        )

        self.assertEqual(overrides[("", videos[0].name)], (1, 1))
        self.assertEqual(overrides[("", videos[-1].name)], (1, 13))
        self.assertTrue(all(item.target_season == 1 for item in mappings.values()))


    def test_unified_position_classifier_handles_bare_absolute_episode(self):
        exact = classify_episode_position(
            source_season=None,
            source_episode=192,
            target_season=1,
            target_episode=192,
        )
        unknown = classify_episode_position(
            source_season=None,
            source_episode=192,
            target_season=2,
            target_episode=1,
        )

        self.assertEqual(exact.relation, "exact")
        self.assertEqual(unknown.relation, "unknown")

    def test_missing_episode_keeps_known_season_conflicts_and_mapping_uncertainty(self):
        for source_s, source_e, target_s, target_e, relation in (
            (6, None, 2, 1, "conflict"),
            (4, 1, 2, None, "conflict"),
            (2, None, 2, 1, "season"),
            (2, 1, 2, None, "season"),
            (3, None, 1, 95, "unknown"),
            (None, None, 2, 1, "unknown"),
            (4, 1, None, None, "unknown"),
        ):
            with self.subTest(position=(source_s, source_e), target=(target_s, target_e)):
                match = classify_episode_position(
                    source_season=source_s, source_episode=source_e,
                    target_season=target_s, target_episode=target_e,
                )
                self.assertEqual(match.relation, relation)

    def test_unified_release_mapping_maps_publisher_season_to_merged_tmdb_season(self):
        episodes = []
        for number in range(1, 96):
            if number <= 40:
                year, day = 2024, number
            elif number <= 69:
                year, day = 2025, number - 40
            else:
                year, day = 2026, number - 69
            episodes.append(
                {
                    "episode_number": number,
                    "air_date": f"{year}-01-{min(day, 28):02d}",
                }
            )
        detail = {"seasons": [{"season_number": 1, "episode_count": 95}]}
        season_detail = {"season_number": 1, "episodes": episodes}

        mapping = infer_release_episode_mapping(
            source_season=3,
            source_episode=26,
            detail=detail,
            season_detail=season_detail,
            source_year="2026",
        )
        match = classify_episode_position(
            source_season=3,
            source_episode=26,
            target_season=1,
            target_episode=95,
            mapping=mapping,
        )

        self.assertEqual((mapping.target_season, mapping.target_episode), (1, 95))
        self.assertEqual(mapping.confidence, 1.0)
        self.assertEqual(match.relation, "exact")

    def test_unproved_publisher_season_mapping_is_unknown_not_false_conflict(self):
        mapping = infer_release_episode_mapping(
            source_season=3,
            source_episode=26,
            detail={"seasons": [{"season_number": 1, "episode_count": 95}]},
            season_detail=None,
            source_year="2026",
        )
        match = classify_episode_position(
            source_season=3,
            source_episode=26,
            target_season=1,
            target_episode=95,
            mapping=mapping,
        )

        standard_conflict = classify_episode_position(
            source_season=1,
            source_episode=30,
            target_season=2,
            target_episode=30,
        )

        self.assertLess(mapping.confidence, 0.9)
        self.assertEqual(match.relation, "unknown")
        self.assertEqual(standard_conflict.relation, "conflict")

    def test_proven_merged_season_old_episode_is_conflict_not_unknown(self):
        match = classify_episode_position(
            source_season=3, source_episode=26, target_season=1, target_episode=99,
            mapping=EpisodeMappingPlan(3, 26, 1, 95, confidence=1.0),
        )
        self.assertEqual(match.relation, "conflict")


if __name__ == "__main__":
    unittest.main()
