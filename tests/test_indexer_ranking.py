from __future__ import annotations

import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone

from app.indexers.models import IndexerItem, IndexerMediaSearchRequest
from app.indexers.ranking import annotate_clusters, match_priority, rank_item, release_title_matches_media, subscription_auto_match


class TechnicalFilterTests(unittest.TestCase):
    def test_excluding_hdr_keeps_unknown_distinct_from_explicit_sdr(self):
        from app.indexers.ranking import filter_technical_candidates

        items = [{'title': f'Demo.1080p.{suffix}', 'result_id': f'resource-{number}', 'position': number}
                 for number, suffix in enumerate(('H264', '[SDR]', 'HDR10', '[DV]', '[HLG]', '[SDR][HDR]'), 1)]
        original = deepcopy(items)
        selected, stats = filter_technical_candidates(items, {'exclude_hdr': True})
        self.assertEqual(selected, items[:2])
        self.assertEqual(stats, {'requested': {'exclude_hdr': True}, 'basis': 'release_title_only',
                                'considered': 6, 'scope': 'input_candidate_titles',
                                'unknown_excluded': 0, 'mismatched_excluded': 4, 'stream_verified': False})
        selected, stats = filter_technical_candidates(items, {'exclude_hdr': True, 'dynamic_range': 'SDR'})
        self.assertEqual(selected, items[1:2])
        self.assertIs(selected[0], items[1])
        self.assertEqual(stats['unknown_excluded'], 1)
        self.assertEqual(filter_technical_candidates(items, {'exclude_hdr': False})[0], items)
        self.assertEqual(items, original)

    def test_technical_arguments_use_plain_value_error_and_keep_explicit_resets(self):
        from app.indexers.ranking import technical_filter_arguments

        for field, values in (
            ('resolution', (['1080p'], '1080', None)),
            ('dynamic_range', (True, 'guessed SDR')),
            ('exclude_hdr', ('false', 'true', 0, 1, None, [])),
        ):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ValueError) as caught:
                    technical_filter_arguments({field: value})
                self.assertIs(type(caught.exception), ValueError)
                self.assertEqual(str(caught.exception), f'{field} 不在允许范围内')
        self.assertEqual(technical_filter_arguments({}), {})
        reset = {'resolution': '', 'dynamic_range': '', 'exclude_hdr': False}
        self.assertEqual(technical_filter_arguments({'title': 'Demo', **reset}), reset)

    def test_combined_hdr_evidence_uses_complete_release_title(self):
        from app.indexers.ranking import filter_technical_candidates

        for title, desired, matched in [
            ('Demo.2160p.DoVi.HDR10', 'HDR10', True),
            ('Demo.2160p.DoVi.HDR10', 'HDR', True),
            ('Demo.2160p.HLG', 'HDR', True),
            ('Demo.1080p.SDR.HDR10', 'SDR', False),
            ('Demo.' + 'a' * 350 + '.1080p.SDR', 'SDR', True),
            ('Demo.1080p.SDR.' + 'a' * 350 + '.HDR10', 'SDR', False),
            ('Demo.' + 'a' * 350 + '.2160p.DoVi.HDR10', 'HDR10', True),
        ]:
            with self.subTest(title=title, desired=desired):
                items, _ = filter_technical_candidates([{'title': title}], {'dynamic_range': desired})
                self.assertEqual(bool(items), matched)


class IndexerRankingTests(unittest.TestCase):
    @staticmethod
    def _item(title: str, *, site_id: str = "btbtla") -> IndexerItem:
        return IndexerItem(
            site_id=site_id,
            site_name=site_id.upper(),
            title=title,
            download_state="resolvable",
            download_kinds=("torrent",),
            published_at=datetime(2026, 8, 26, tzinfo=timezone.utc),
        )

    def test_divergent_episode_markers_cannot_be_exact_matches(self):
        from app.modules.episode_resource_ranking import rank_episode_search

        for title, season, episode in (
            ("S02E03 第15集", 2, 3), ("S02E03 第15集", 2, 15),
            ("第15集 2x03", 2, 15), ("S02E03 EP15", 2, 15),
            ("S02E03 S02E15", 2, 3), ("S02E03 S03 第03集", 2, 3),
            ("S02E03 第3-5集", 2, 3), ("S02E03-E05 第03集", 2, 3),
            ("S02E03-S03E03 第03集", 2, 3), ("S00E03 第15集", 0, 3),
            ("S02E03 SP03", 0, 3),
        ):
            with self.subTest(title=title, season=season, episode=episode):
                media = IndexerMediaSearchRequest.create(title="薄雾车站", year=2020, media_type="tv", season=season, episode=episode)
                item = self._item(f"薄雾车站 2020 {title} 1080p WEB-DL H264")
                ranked = rank_item(item, media=media, fallback_query=media.title)
                self.assertNotIn("episode_exact", ranked.match_reasons)
                self.assertFalse(subscription_auto_match(ranked, media))
                result = rank_episode_search({"items": [ranked.to_public_dict()]}, season=season, episode=episode, media=media)
                self.assertIsNone(result["recommendation"]["selected"])
                self.assertEqual(result["download_plan"]["result_ids"], [])

    def test_auto_match_uses_coherent_season_numbers_and_verified_offsets(self):
        for title, season, episode, offset, reason, automatic in (
            ("S02 E03 第03集", 2, 3, None, "episode_exact", True),
            ("S02E03 EP15", 2, 3, 12, "episode_exact", True),
            ("S02E03 总第15集", 2, 3, 12, "episode_exact", True),
            ("S02E15 总第15集", 2, 15, 12, "episode_conflict", False),
            ("S02E03 第15集", 2, 15, 12, "episode_conflict", False),
            ("S02E03 第15集", 2, 3, 11, "episode_conflict", False),
            ("S02E03-E05 第15-17集", 2, 4, 12, "episode_range", False),
            ("S02E03-E05 第15-18集", 2, 4, 12, "episode_conflict", False),
            ("S00E03 第03集", 0, 3, None, "episode_exact", True),
            ("S00E03 总第03集", 0, 3, None, "episode_conflict", False),
        ):
            with self.subTest(title=title, season=season, episode=episode, offset=offset):
                media = IndexerMediaSearchRequest.create(title="薄雾车站", year=2020, media_type="tv", season=season, episode=episode)
                media = replace(media, absolute_episode_offset=offset)
                item = replace(self._item(f"薄雾车站 2020 {title} 1080p WEB-DL H264"), seeders=100)
                ranked = rank_item(item, media=media, fallback_query=media.title)
                self.assertIn(reason, ranked.match_reasons)
                self.assertEqual(subscription_auto_match(ranked, media), automatic)

    def test_named_special_is_not_recommended_as_regular_or_numbered_special_episode(self):
        from app.modules.episode_resource_ranking import rank_episode_search

        title = "黑镜 第一季 / Black.Mirror.S02.Special.White.Christmas.1080p.WEBRip.DD2.0.x264-CasStudio[rartv]"
        item = self._item(title)
        for season in (2, 0):
            with self.subTest(season=season):
                media = IndexerMediaSearchRequest.create(title="黑镜", original_title="Black Mirror", media_type="tv", season=season, episode=1)
                ranked = rank_item(item, media=media, fallback_query="黑镜")
                self.assertNotIn("episode_exact", ranked.match_reasons)
                result = rank_episode_search({"items": [item.to_public_dict()]}, season=season, episode=1, media=media)
                self.assertNotEqual(result["items"][0]["quality"]["match"], "exact_episode")
                self.assertIsNone(result["recommendation"]["selected"])
                self.assertEqual(result["download_plan"]["result_ids"], [])

    def test_subtitle_evidence_is_a_language_marker_not_size_or_word_fragment(self):
        from app.modules.episode_resource_ranking import rank_episode_search

        media = IndexerMediaSearchRequest.create(title="Demo", media_type="tv", season=1, episode=1)
        for suffix, expected in (
            ("[7.19GB]", []), ("[7.19 GB]", []), ("[7.19GiB]", []), ("Monarchs", []),
            ("[GB]", ["含简体中文标记"]), ("[GB2312]", ["含简体中文标记"]),
            ("[CHS]", ["含简体中文标记"]), ("[CHT]", ["含繁体中文标记"]),
            ("[中字]", ["含中文标记（简繁未注明）"]), ("[繁體中字]", ["含繁体中文标记"]),
            ("[zh-Hans]", ["含简体中文标记"]), ("[无简中][CHT]", ["含繁体中文标记"]),
            ("[无中文字幕]", []),
        ):
            with self.subTest(suffix=suffix):
                item = self._item(f"Demo.S01E01.1080p {suffix}")
                result = rank_episode_search({"items": [item.to_public_dict()]}, season=1, episode=1, media=media,
                                             preferences={"preferred_subtitles": ["简中"]})
                reasons = result["items"][0]["quality"]["reasons"]
                self.assertEqual([reason for reason in reasons if "中文标记" in reason], expected)
                self.assertEqual("偏好字幕：简中" in reasons, "含简体中文标记" in expected)

    def test_other_season_pack_is_conflicting_in_both_ranking_stages(self):
        from app.modules.episode_resource_ranking import rank_episode_search

        for title in ("Demo.S06.COMPLETE.2160p.WEB-DL", "Demo.S04.2160p.WEB-DL"):
            for episode in (None, 1):
                with self.subTest(title=title, episode=episode):
                    item = self._item(title)
                    media = IndexerMediaSearchRequest.create(title="Demo", media_type="tv", season=2, episode=episode)
                    ranked = rank_item(item, media=media, fallback_query=media.title)
                    self.assertIn("episode_conflict", ranked.match_reasons)
                    if episode is not None:
                        result = rank_episode_search({"items": [item.to_public_dict()]}, season=2, episode=episode, media=media)
                        self.assertEqual(result["items"][0]["quality"]["match"], "conflict")
                        self.assertFalse(result["items"][0]["quality"]["eligible"])
                        self.assertIsNone(result["recommendation"]["selected"])
                        self.assertEqual(result["download_plan"]["result_ids"], [])

    def test_agent_recommendation_uses_whole_title_evidence_from_any_alias(self):
        from app.sdk import resources

        for title, aliases, release, matches in (
            ("You", [], "Young.Sheldon", False),
            ("It", [], "Little.Bird", False),
            ("24", [], "North.Shore.2024", False),
            ("You", [], "[You]你", True),
            ("北岸", ["North Shore S01E02 1081p"], "北岸 North.Shore", True),
            ("North Shore S01E02 1081p", ["北岸"], "北岸 North.Shore", True),
        ):
            with self.subTest(title=title, release=release):
                item = self._item(f"{release}.S01E02.1080p").to_public_dict()
                item["result_id"] = "fixture_episode_0002"
                ranked = resources.rank_episode(
                    {"items": [item], "request": {"title": title, "aliases": aliases}}, 1, 2,
                )
                self.assertEqual(ranked["recommendation"]["matched_count"], int(matches))
                self.assertEqual(ranked["download_plan"]["result_ids"], [item["result_id"]] if matches else [])

    def test_spelling_variant_remains_a_fuzzy_candidate_for_provider_selection(self):
        item = rank_item(self._item("The Colour Room"), media=None, fallback_query="The Color Room")
        self.assertIn("title_similar", item.match_reasons)
        self.assertEqual(match_priority(item), 2)

    def test_captioned_episode_is_ranked_before_truncating_search_results(self):
        from app.indexers.ranking import candidate_sort_key
        media = IndexerMediaSearchRequest.create(title="理想禁区", media_type="tv", season=1, episode=7)
        items = [rank_item(self._item(f"【国产】理想禁区 {n:02d} 分集标题 1080P"), media=media, fallback_query=media.title) for n in range(1, 12)]
        ranked = sorted(enumerate(items), key=lambda entry: candidate_sort_key((0, entry[0], entry[1]), "relevance_desc"))
        self.assertEqual(ranked[0][0], 6)
        first_score = ranked[0][1].relevance_score
        second_score = ranked[1][1].relevance_score
        assert first_score is not None and second_score is not None
        self.assertGreater(first_score, second_score)

    def test_match_priority_separates_identity_from_popularity_and_year_conflicts(self):
        media = IndexerMediaSearchRequest.create(title="起义", original_title="The Uprising", year=2026)
        cases = [
            ("起义.2026.1080p", 0),
            ("The.Uprising.2026.1080p", 0),
            ("起义.1080p", 1),
            ("起义.2024.1080p", 3),
            ("二二八起义.2026.1080p", 3),
            ("Pacific.Rim.Uprising.2018.2160p", 3),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                candidate = rank_item(self._item(title), media=media, fallback_query="起义")
                self.assertEqual(match_priority(candidate), expected)

    def test_year_extraction_ignores_marked_technical_values_only(self):
        from app.modules.episode_resource_ranking import rank_episode_search

        media = IndexerMediaSearchRequest.create(title="起义", year=2026)
        cases = [
            ("起义.1920x1080.WEB-DL", False, False, 1),
            ("起义.1080x1920.WEB-DL", False, False, 1),
            ("起义.1920×1080.WEB-DL", False, False, 1),
            ("起义.1920kbps.WEB-DL", False, False, 1),
            ("起义.1920.WEB-DL", True, False, 3),
            ("起义.1920.1920x1080.WEB-DL", True, False, 3),
            ("起义.2026.1920x1080.WEB-DL", False, True, 0),
            ("起义.S01E01.2160p.WEB-DL", False, False, 1),
            ("起义.S01E01.2160P.WEB-DL", False, False, 1),
            ("起义.2026.2160p.WEB-DL", False, True, 0),
        ]

        for title, has_conflict, has_match, expected_priority in cases:
            with self.subTest(title=title):
                ranked = rank_item(self._item(title), media=media, fallback_query="起义")
                self.assertEqual("year_conflict" in ranked.match_reasons, has_conflict)
                self.assertEqual("year_match" in ranked.match_reasons, has_match)
                self.assertEqual(match_priority(ranked), expected_priority)
                public = {**ranked.to_public_dict(), "result_id": "year-evidence-resource-001"}
                recommendation = rank_episode_search({"items": [public]}, season=1, episode=1, media=media)
                self.assertEqual(recommendation["items"][0]["quality"]["eligible"], not has_conflict)

    def test_later_tv_release_year_is_not_a_proven_identity_conflict(self):
        from app.modules.episode_resource_ranking import rank_episode_search

        for media_type, season, release_year, eligible in (
            ("tv", 2, 2012, True), ("tv", 1, 2012, True), ("", 2, 2012, True),
            ("tv", 2, 2010, False), ("movie", None, 2012, False),
        ):
            with self.subTest(media_type=media_type, season=season, release_year=release_year):
                media = IndexerMediaSearchRequest.create(title="Show", year=2011, media_type=media_type, season=season)
                item = rank_item(self._item(f"Show {release_year} S{season or 1:02d}E01 1080p"),
                                 media=media, fallback_query=media.title)
                self.assertEqual("year_conflict" in item.match_reasons, not eligible)
                self.assertEqual("year_unverified" in item.match_reasons, eligible)
                for context in (None, media):
                    ranked = rank_episode_search({"items": [{**item.to_public_dict(), "result_id": "season-year-resource-001"}]},
                                                 season=season or 1, episode=1, media=context)
                    self.assertEqual(ranked["items"][0]["quality"]["eligible"], eligible)
                    self.assertEqual(bool(ranked["recommendation"]["selected"]), eligible)
                    self.assertTrue(any("年份" in warning for warning in ranked["items"][0]["quality"]["warnings"]))

    def test_short_cjk_title_requires_a_title_boundary(self):
        media = IndexerMediaSearchRequest.create(
            title="九门",
            year=2026,
            media_type="tv",
            season=2,
            episode=30,
        )

        correct = rank_item(
            self._item("九门[第30集].Mystic.Nine.S02.2026.1080p"),
            media=media,
            fallback_query="九门",
            now=datetime(2026, 8, 27, tzinfo=timezone.utc),
        )
        prefixed = rank_item(
            self._item("老九门.S02E30.2026.1080p"),
            media=media,
            fallback_query="九门",
            now=datetime(2026, 8, 27, tzinfo=timezone.utc),
        )
        suffixed = rank_item(
            self._item("九门之外.S02E30.2026.1080p"),
            media=media,
            fallback_query="九门",
            now=datetime(2026, 8, 27, tzinfo=timezone.utc),
        )

        self.assertGreaterEqual(correct.relevance_score or 0, 90)
        self.assertNotIn("title_contains", prefixed.match_reasons)
        self.assertNotIn("title_contains", suffixed.match_reasons)
        self.assertGreater(correct.relevance_score or 0, (prefixed.relevance_score or 0) + 40)

    def test_publisher_season_is_not_discarded_before_tmdb_mapping(self):
        media = IndexerMediaSearchRequest.create(
            title="沧元图",
            media_type="tv",
            season=1,
            episode=95,
        )

        ranked = rank_item(
            self._item("[GM-Team][国漫][沧元图 第3季][2026][26][GB][4K HEVC 10Bit]"),
            media=media,
            fallback_query="沧元图",
            now=datetime(2026, 9, 20, tzinfo=timezone.utc),
        )

        self.assertNotIn("episode_conflict", ranked.match_reasons)
        self.assertGreater(ranked.relevance_score or 0, 0)

    def test_bracket_only_titles_keep_media_identity_for_clustering(self):
        items = [
            self._item(
                "[GM-Team][国漫][牧神记][Tales of Qin Mu][2024][97][AVC][GB][1080P]",
                site_id="nyaa",
            ),
            self._item(
                "[Other-Team][牧神记][Tales of Qin Mu][2024][97][HEVC][1080P]",
                site_id="mikan",
            ),
        ]

        clustered = annotate_clusters(items)

        assert (clustered[0].cluster_id) is not None
        self.assertEqual(clustered[0].cluster_id, clustered[1].cluster_id)
        self.assertEqual([item.cluster_size for item in clustered], [2, 2])

    def test_classified_release_titles_keep_both_names_and_strip_episode_and_extension(self):
        jade = IndexerMediaSearchRequest.create(title="诛仙", aliases=["Jade Dynasty"], media_type="tv", season=4, episode=12)
        qin = IndexerMediaSearchRequest.create(title="牧神记", media_type="tv", season=1, episode=112)
        cases = (
            (jade, "[GM-Team][国漫][诛仙 第4季][Jade Dynasty Ⅳ][2026][12][HEVC][GB][4K]", True),
            (jade, "[GM-Team][国漫][诛仙 第4季][Jade Dynasty Ⅲ][2026][12][HEVC][GB][4K]", False),
            (jade, "[GM-Team][国漫][诛仙：番外 第4季][Jade Dynasty Ⅳ][2026][12][HEVC][GB][4K]", False),
            (jade, "[GM-Team][国漫][诛仙 第4季][Jade Dynasty Part Ⅳ][2026][12][HEVC][GB][4K]", False),
            (qin, "[GM-Team][国漫][牧神记][2024][112][AVC][GB][1080P]", True),
            (qin, "[GM-Team][国漫][牧神记][112v2][AVC][GB][1080P]", True),
            (qin, "[GM-Team][国漫][牧神记][2024][112][AVC][GB][1080P][番外]", False),
            (qin, "[GM-Team][国漫][牧神记 2][2024][112][AVC][GB][1080P]", False),
        )
        for media, name, matches in cases:
            for extension in ("", ".mkv", ".MP4", ".torrent", ".m2ts", ".ts"):
                with self.subTest(name=name, extension=extension):
                    self.assertEqual(release_title_matches_media(name + extension, media), matches)

    def test_full_release_title_preserves_qualifiers_and_numbers_in_work_name(self):
        media = IndexerMediaSearchRequest.create(title="Star Echo", original_title="星轨回声", media_type="tv", season=1, episode=2)
        for name, matches in (
            ("Star Echo (2024) S01E02 1080p WEB-DL", True),
            ("[Demo-Raws] Star.Echo.S01E02v2.1080p.WEB-DL.x264-GRP.mkv", True),
            ("星轨回声 第一季 第2集 1080p.mp4", True),
            ("Star Echo: Aftermath (2024) S01E02 1080p WEB-DL", False),
            ("Star Echo [Aftermath] S01E02 1080p", False),
            ("[Star Echo][Aftermath][S01E02][1080p]", False),
            ("Star Echo Part 2 S01E02 1080p", False),
            ("Star Echo S01E02 Aftermath 1080p", False),
            ("Star Echo S01E02 1080p Ж", False),
        ):
            with self.subTest(name=name):
                self.assertEqual(release_title_matches_media(name, media), matches)
        numbered = IndexerMediaSearchRequest.create(title="1883", media_type="tv", season=1, episode=2)
        self.assertTrue(release_title_matches_media("1883 (2021) S01E02 1080p", numbered))


if __name__ == "__main__":
    unittest.main()
