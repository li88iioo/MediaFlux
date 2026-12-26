"""光鸭整理多版本共存策略回归测试。"""
from __future__ import annotations

from typing import cast
from app.clients.guangya import GuangYaClient
from app.modules.scraper import TMDBScraper

import re
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import database as db
from app.clients.guangya import GuangYaFile, GuangYaWriteRejected
from app.config import web_credentials
from app.main import create_app
from app.modules.media_variant import MediaVariant, classify_variant, variants_can_coexist
from app.modules.naming import append_variant_tags, template_has_media_identity
from app.modules.organize import (
    OrganizeContext,
    OrganizePlan,
    OrganizeRules,
    Organizer,
)
from app.modules.organize_postprocess import media_role
from app.modules.organize_runtime import OrganizeTaskRuntime
from app.modules.scraper import MatchResult
from tests.support import IsolatedDatabaseTestCase, isolated_test_database, release_parse_result


class MediaVariantClassificationTests(unittest.TestCase):
    def test_dovi_and_standard_variants_can_coexist_when_enabled(self):
        rules = OrganizeRules(keep_multi_versions=True)
        dovi = classify_variant("Movie.2160p.DoVi.TrueHD.mkv", None)
        standard = classify_variant("Movie.2160p.SDR.TrueHD.mkv", None)

        self.assertEqual(dovi.dolby_vision, True)
        self.assertEqual(standard.dolby_vision, False)
        self.assertTrue(variants_can_coexist(dovi, standard, rules))

    def test_atmos_and_non_atmos_variants_can_coexist_when_enabled(self):
        rules = OrganizeRules(keep_multi_versions=True)
        atmos = classify_variant("Movie.1080p.WEB-DL.DDP5.1.Atmos.mkv", None)
        standard_audio = classify_variant("Movie.1080p.WEB-DL.DDP5.1.mkv", None)

        self.assertEqual(atmos.atmos, True)
        self.assertEqual(standard_audio.atmos, False)
        self.assertTrue(variants_can_coexist(atmos, standard_audio, rules))

    def test_non_atmos_hyphen_and_dot_forms_are_negative_before_atmos_match(self):
        for name in ("Movie.Non-Atmos.mkv", "Movie.Non.Atmos.mkv"):
            with self.subTest(name=name):
                self.assertIs(classify_variant(name, None).atmos, False)

    def test_remux_and_encode_require_the_dedicated_toggle(self):
        remux = classify_variant("Movie.2160p.UHD.BluRay.Remux.HEVC.mkv", None)
        encode = classify_variant("Movie.2160p.BluRay.x265.mkv", None)

        self.assertFalse(variants_can_coexist(
            remux, encode,
            OrganizeRules(keep_multi_versions=True, keep_remux_variant=False),
        ))
        self.assertTrue(variants_can_coexist(
            remux, encode,
            OrganizeRules(keep_multi_versions=True, keep_remux_variant=True),
        ))

    def test_identical_or_unknown_variants_do_not_bypass_same_bucket_priority(self):
        rules = OrganizeRules(keep_multi_versions=True, keep_remux_variant=True)
        first = classify_variant("Movie.2160p.DoVi.Atmos.Remux.mkv", None)
        second = classify_variant("Movie.2160p.DoVi.Atmos.Remux-GROUP.mkv", None)
        unknown = classify_variant("Movie.mkv", None)

        self.assertEqual(first, second)
        self.assertFalse(variants_can_coexist(first, second, rules))
        self.assertEqual(unknown, MediaVariant())
        self.assertFalse(variants_can_coexist(first, unknown, rules))

    def test_probe_profile_fills_explicit_standard_variant_metadata(self):
        profile = SimpleNamespace(
            dynamic_range="HDR10",
            audio_codec="EAC3",
            source="WEB-DL",
        )

        self.assertEqual(
            classify_variant("Movie.mkv", profile),
            MediaVariant(dolby_vision=False, atmos=False, remux=False),
        )


    def test_explicit_probe_variant_flags_override_filename_inference(self):
        profile = SimpleNamespace(
            dolby_vision=True, atmos=True, dynamic_range="HDR10",
            audio_codec="EAC3", source="WEB-DL",
        )
        self.assertEqual(
            classify_variant("Movie.Standard.NonAtmos.mkv", profile),
            MediaVariant(dolby_vision=True, atmos=True, remux=False),
        )

    def test_generated_negative_variant_tags_round_trip_through_classifier(self):
        self.assertEqual(
            classify_variant("Movie.Standard.NonAtmos.Encode.mkv", None),
            MediaVariant(dolby_vision=False, atmos=False, remux=False),
        )


class DirectoryIdentityTemplateTests(unittest.TestCase):
    def test_template_identity_detection_understands_aliases(self):
        self.assertTrue(template_has_media_identity("${showTitle} ${tmdbTag}"))
        self.assertTrue(template_has_media_identity("{showTitle}-{showTmdb}"))
        self.assertFalse(template_has_media_identity("${showTitle} (${showYear})"))
        self.assertFalse(template_has_media_identity(
            "${showTitle} ${tmdbTag}", tmdb_id="", identity_id="metatube:javbus:x",
        ))
        self.assertTrue(template_has_media_identity(
            "${showTitle} ${identityTag}", tmdb_id="", identity_id="metatube:javbus:x",
        ))

    def test_same_unmarked_media_root_cannot_bind_two_tmdb_ids_in_one_batch(self):
        client = Mock()
        client.list_dir.return_value = []
        organizer = Organizer(client=client, scraper=Mock())
        rules = OrganizeRules(target_dir_id="target")
        first = OrganizePlan(
            file_id="a", original_name="a.mkv", original_path="",
            match=MatchResult(tmdb_id="1", media_type="tv", title="Same", year="2024"),
            target_path="动漫/Same (2024)/Season 01",
            media_root_path="动漫/Same (2024)", identity_guard_required=True,
            new_name="Same.S01E01.mkv", action="move",
        )
        second = OrganizePlan(
            file_id="b", original_name="b.mkv", original_path="",
            match=MatchResult(tmdb_id="2", media_type="tv", title="Same", year="2024"),
            target_path="动漫/Same (2024)/Season 02",
            media_root_path="动漫/Same (2024)", identity_guard_required=True,
            new_name="Same.S02E01.mkv", action="move",
        )
        with patch.object(organizer, "_historical_root_identities", return_value=set()):
            organizer._preview_conflicts([first, second], rules)

        self.assertEqual(first.action, "move")
        self.assertEqual(second.action, "conflict")
        self.assertEqual(second.conflict_decision, "identity_blocked")

    def test_history_lookup_is_cached_once_for_same_media_root(self):
        client = Mock()
        client.list_dir.return_value = []
        organizer = Organizer(client=client, scraper=Mock())
        plans = [
            OrganizePlan(
                file_id=f"e{episode}", original_name=f"e{episode}.mkv", original_path="",
                match=MatchResult(tmdb_id="1", media_type="tv", title="Same", year="2024"),
                target_path="动漫/Same (2024)/Season 01",
                media_root_path="动漫/Same (2024)", identity_guard_required=True,
                new_name=f"Same.S01E{episode:02d}.mkv", action="move",
            )
            for episode in (1, 2, 3)
        ]
        with patch.object(
            organizer, "_historical_root_identities", return_value=set()
        ) as history:
            organizer._apply_identity_guards(plans)

        history.assert_called_once_with("动漫/Same (2024)")
        self.assertTrue(all(plan.action == "move" for plan in plans))

    def test_historical_identity_blocks_different_tmdb_from_unmarked_root(self):
        client = Mock()
        client.list_dir.return_value = []
        organizer = Organizer(client=client, scraper=Mock())
        plan = OrganizePlan(
            file_id="b", original_name="b.mkv", original_path="",
            match=MatchResult(tmdb_id="2", media_type="movie", title="Same", year="2024"),
            target_path="电影/Same (2024)", media_root_path="电影/Same (2024)",
            identity_guard_required=True, new_name="Same.2024.mkv", action="move",
        )
        with patch.object(
            organizer, "_historical_root_identities", return_value={("movie", "1")}
        ):
            organizer._preview_conflicts([plan], OrganizeRules(target_dir_id="target"))

        self.assertEqual(plan.action, "conflict")
        self.assertEqual(plan.conflict_decision, "identity_blocked")


class MultiVersionNamingTests(unittest.TestCase):
    def test_variant_tags_are_stable_deduplicated_and_extension_safe(self):
        self.assertEqual(
            append_variant_tags("Movie.2026.mkv", ("DoVi", "Atmos", "Remux")),
            "Movie.2026.DoVi.Atmos.Remux.mkv",
        )
        self.assertEqual(
            append_variant_tags("Movie.2026.DoVi.Atmos.mkv", ("DoVi", "Atmos")),
            "Movie.2026.DoVi.Atmos.mkv",
        )
        long_name = append_variant_tags("M" * 238 + ".mkv", ("Standard", "NonAtmos"))
        self.assertLessEqual(len(long_name), 240)
        self.assertTrue(long_name.endswith(".Standard.NonAtmos.mkv"))

    def test_build_new_name_carries_variant_tags_even_without_media_info_naming(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=cast(TMDBScraper, object()))
        rules = OrganizeRules(
            keep_multi_versions=True,
            keep_remux_variant=True,
            media_info_enabled=False,
        )
        match = MatchResult(
            tmdb_id="123",
            title="Variant Movie",
            year="2026",
            media_type="movie",
            confidence=1.0,
        )
        file = GuangYaFile(
            file_id="incoming",
            name="Variant.Movie.2026.2160p.DoVi.Atmos.Remux.mkv",
            is_dir=False,
            size=100,
        )

        name = organizer.build_new_name(match, file, {"season": None, "episode": None}, rules)

        self.assertIn(".Remux.", name)
        self.assertIn(".DoVi.", name)
        self.assertTrue(name.endswith(".Atmos.mkv"), name)

    def test_build_new_name_uses_probe_flags_for_variant_tags(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=cast(TMDBScraper, object()))
        rules = OrganizeRules(keep_multi_versions=True, media_info_enabled=True)
        match = MatchResult(
            tmdb_id="123", title="Variant Movie", year="2026",
            media_type="movie", confidence=1.0,
        )
        file = GuangYaFile(
            file_id="incoming", name="Variant.Movie.2026.mkv",
            is_dir=False, size=100,
        )
        profile = SimpleNamespace(
            dolby_vision=True, atmos=True, dynamic_range="HDR10",
            audio_codec="EAC3", source="WEB-DL",
        )

        name = organizer.build_new_name(
            match, file, {"season": None, "episode": None}, rules,
            media_info_override="2160p.HDR10.H.265.EAC3",
            media_variant_override=profile,
        )

        self.assertTrue(name.endswith(".DoVi.Atmos.mkv"), name)



class MultiVersionPriorityTests(unittest.TestCase):
    def test_dovi_priority_is_not_lost_when_media_info_uses_dovi_label(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=cast(TMDBScraper, object()))
        rules = OrganizeRules(conflict_strategy=2, dolby_first=True)
        existing = GuangYaFile(
            file_id="existing",
            name="Movie.2026.2160p.SDR.mkv",
            is_dir=False,
            size=10_000,
        )
        incoming = GuangYaFile(
            file_id="incoming",
            name="Movie.2026.2160p.DoVi.mkv",
            is_dir=False,
            size=1_000,
        )

        self.assertTrue(
            organizer.should_replace(existing, incoming, "Movie.2026.2160p.DoVi.mkv", rules)
        )

    def test_rules_read_both_multiversion_feature_flags(self):
        values = {
            "GY_ORGANIZE_KEEP_MULTI_VERSIONS": True,
            "GY_ORGANIZE_KEEP_REMUX_VARIANT": True,
        }

        with patch("app.modules.organize_rules.get_bool", side_effect=lambda key, default=False: values.get(key, default)):
            rules = OrganizeRules.from_config()

        self.assertTrue(rules.keep_multi_versions)
        self.assertTrue(rules.keep_remux_variant)


class _VariantScraper:
    match_result = MatchResult(
        tmdb_id="123",
        title="Variant Movie",
        year="2026",
        media_type="movie",
        confidence=1.0,
    )

    def match(self, _filename):
        return self.match_result

    def parse_media(self, filename, parent_path="", match=None):
        position = re.search(r"(?i)S(\d{1,2})(?:E(\d{1,3}))?", filename or "")
        return release_parse_result(
            {
                "season": int(position.group(1)) if position else None,
                "episode": int(position.group(2)) if position and position.group(2) else None,
                "type": "tv" if position else "movie",
            },
            filename=filename, parent_path=parent_path,
        )

    def get_detail(self, _tmdb_id, _media_type, *, force_refresh=False):
        return {"genres": [], "origin_country": ["US"]}


class _TvVariantScraper(_VariantScraper):
    match_result = MatchResult(
        tmdb_id="113256",
        title="Better Show",
        year="2021",
        media_type="tv",
        confidence=1.0,
    )

    def get_detail(self, _tmdb_id, _media_type, *, force_refresh=False):
        return {
            "genres": [{"id": 16, "name": "动画"}],
            "origin_country": ["JP"],
            "seasons": [{"season_number": 3, "episode_count": 12}],
        }


class MediaIdentitySafetyTests(unittest.TestCase):
    def test_movie_title_words_do_not_bypass_existing_version_policy(self):
        organizer = Organizer(client=Mock(), scraper=TMDBScraper(client=Mock()))
        self.addCleanup(organizer.close)
        for title in ("The Interview", "Extras", "Interview with the Vampire"):
            for marker in ("", ".{tmdb-123}"):
                with self.subTest(title=title, marker=marker):
                    basename = title.replace(" ", ".")
                    existing = GuangYaFile(
                        "existing", f"{basename}.2026{marker}.1080p.mkv",
                        False, 2000, parent_id="library",
                    )
                    plan = OrganizePlan(
                        file_id="incoming", original_name=f"{basename}.2026.1080p.mp4",
                        original_path="", original_parent_id="source", size=1000,
                        new_name=f"{basename}.2026.1080p.mp4", action="move",
                        target_path=f"电影/{title} (2026) {{tmdb-123}}",
                        match=MatchResult(
                            tmdb_id="123", title=title, year="2026", media_type="movie",
                        ),
                    )
                    organizer._preview_conflicts_with_inventory(
                        [plan], OrganizeRules(conflict_strategy=1),
                        lambda _: ("library", [existing], {}),
                    )
                    self.assertEqual(plan.action, "skip")
                    self.assertEqual(plan.conflict_existing_id, "existing")

    def test_movie_title_is_separate_from_same_identity_bonus_features(self):
        organizer = Organizer(client=Mock(), scraper=TMDBScraper(client=Mock()))
        self.addCleanup(organizer.close)
        plan = OrganizePlan(
            file_id="incoming", original_name="The.Interview.2026.mkv", original_path="",
            match=MatchResult(tmdb_id="123", title="The Interview", year="2026", media_type="movie"),
        )
        for extra in ("Trailer", "Interview"):
            with self.subTest(extra=extra):
                self.assertEqual(organizer._compare_media_identity(
                    plan, GuangYaFile(
                        "extra", f"The.Interview.2026.{extra}.{{tmdb-123}}.mkv", False, 100,
                    ), OrganizeRules(),
                ), "unrelated")

    def test_ambiguous_movie_and_tv_identity_fail_closed(self):
        organizer = Organizer(client=Mock(), scraper=cast(TMDBScraper, _VariantScraper()))
        rules = OrganizeRules()
        movie = OrganizePlan(
            file_id="new", original_name="Main.Movie.2026.mkv",
            original_path="/source", new_name="Main.Movie.2026.mkv",
            match=MatchResult(
                tmdb_id="123", title="Main Movie", year="2026",
                media_type="movie",
            ),
        )
        self.assertEqual(organizer._compare_media_identity(
            movie,
            GuangYaFile("extra", "Behind.The.Scenes.2026.mkv", False),
            rules,
        ), "unrelated")
        for file_id, filename in (
            ("extras", "Extras.mkv"),
            ("interview", "Interview.mkv"),
            ("deleted", "Deleted.Scenes.mkv"),
            ("unrelated", "Unrelated.Movie.2026.1080p.mkv"),
        ):
            with self.subTest(filename=filename):
                self.assertEqual(organizer._compare_media_identity(
                    movie,
                    GuangYaFile(file_id, filename, False),
                    rules,
                ), "unrelated")
        self.assertEqual(organizer._compare_media_identity(
            movie,
            GuangYaFile(
                "wrong-tmdb",
                "Main.Movie.2026.{tmdb-999}.1080p.mkv",
                False,
            ),
            rules,
        ), "unrelated")
        self.assertEqual(organizer._compare_media_identity(
            movie,
            GuangYaFile(
                "same-tmdb",
                "Main.Movie.2026.{tmdb-123}.1080p.mkv",
                False,
            ),
            rules,
        ), "same")
        for filename, identity in (
            ("Main.Movie.2026{tmdb-999}.1080p.mkv", "unrelated"),
            ("Alternate.Movie.2026{tmdb-123}.1080p.mkv", "same"),
        ):
            with self.subTest(filename=filename):
                self.assertEqual(organizer._compare_media_identity(
                    movie, GuangYaFile("adjacent-tmdb", filename, False), rules,
                ), identity)
        self.assertEqual(organizer._compare_media_identity(
            movie,
            GuangYaFile(
                "same-id-wrong-type",
                "Main.Movie.S01E01.2026.{tmdb-123}.mkv",
                False,
            ),
            rules,
        ), "unrelated")

        tv = OrganizePlan(
            file_id="new-tv", original_name="Unknown.Episode.mkv",
            original_path="/source", new_name="Unknown.Episode.mkv",
            match=MatchResult(tmdb_id="456", title="Show", media_type="tv"),
            season=None, episode=None,
        )
        self.assertEqual(organizer._compare_media_identity(
            tv, GuangYaFile("other", "Another.Unknown.mkv", False), rules,
        ), "unrelated")

    def test_tv_tmdb_marker_keeps_season_episode_identity(self):
        from app.modules.scraper import TMDBScraper

        organizer = Organizer(client=Mock(), scraper=TMDBScraper(client=Mock()))
        plan = OrganizePlan(
            file_id="incoming", original_name="Show.S01E02.mkv",
            original_path="/source", new_name="Show.S01E02.mkv",
            match=MatchResult(tmdb_id="456", title="Show", media_type="tv"),
            season=1, episode=2,
        )
        existing = GuangYaFile(
            "existing", "Show.S01E02.{tmdb-456}.2160p.mkv", False
        )

        self.assertEqual(organizer._compare_media_identity(plan, existing, OrganizeRules()), "same")


class DuplicateTargetDirectoryTests(unittest.TestCase):
    def test_duplicate_target_directory_chain_fails_closed(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError

        client = Mock()
        client.list_dir.return_value = [
            GuangYaFile("dir-a", "Season 01", True, parent_id="show"),
            GuangYaFile("dir-b", "Season 01", True, parent_id="show"),
        ]
        organizer = Organizer(client=client, scraper=cast(TMDBScraper, _VariantScraper()))

        with self.assertRaisesRegex(DirectoryScrapeConflictError, "重复同名目录"):
            organizer._find_existing_dir_chain("show", "Season 01")
        with self.assertRaisesRegex(DirectoryScrapeConflictError, "重复同名目录"):
            organizer._find_subdir("show", "Season 01")
        client.create_dir.assert_not_called()

    def test_concurrent_target_directory_creation_reuses_unique_directory(self):
        client = Mock()
        client.list_dir.side_effect = [
            [],
            [GuangYaFile("raced", "Season 01", True, parent_id="show")],
        ]
        client.create_dir.side_effect = RuntimeError("name exists")
        organizer = Organizer(client=client, scraper=cast(TMDBScraper, _VariantScraper()))
        cache: dict[tuple[str, str], str] = {}

        result = organizer._ensure_dir_chain("show", "Season 01", cache)

        self.assertEqual(result, "raced")
        self.assertEqual(cache, {("show", "Season 01"): "raced"})
        self.assertEqual(client.list_dir.call_count, 2)
        client.create_dir.assert_called_once_with("Season 01", "show")

    def test_concurrent_target_directory_creation_preserves_original_error(self):
        client = Mock()
        client.list_dir.side_effect = [[], []]
        original_error = RuntimeError("permission denied")
        client.create_dir.side_effect = original_error
        organizer = Organizer(client=client, scraper=cast(TMDBScraper, _VariantScraper()))

        with self.assertRaises(RuntimeError) as caught:
            organizer._ensure_dir_chain("show", "Season 01", {})

        self.assertIs(caught.exception, original_error)
        self.assertEqual(client.list_dir.call_count, 2)

    def test_concurrent_target_directory_creation_still_rejects_duplicates(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError

        client = Mock()
        client.list_dir.side_effect = [
            [],
            [
                GuangYaFile("dir-a", "Season 01", True, parent_id="show"),
                GuangYaFile("dir-b", "Season 01", True, parent_id="show"),
            ],
        ]
        client.create_dir.side_effect = RuntimeError("name exists")
        organizer = Organizer(client=client, scraper=cast(TMDBScraper, _VariantScraper()))

        with self.assertRaisesRegex(DirectoryScrapeConflictError, "重复同名目录"):
            organizer._ensure_dir_chain("show", "Season 01", {})


class _VariantTreeClient:
    def __init__(self, incoming: GuangYaFile, existing: GuangYaFile):
        incoming.parent_id = "source"
        existing.parent_id = "movie"
        self.tree = {
            "source": [incoming],
            "target": [GuangYaFile("category", "电影", True, parent_id="target")],
            "category": [
                GuangYaFile(
                    "movie", "Variant Movie (2026) {tmdb-123}", True,
                    parent_id="category",
                )
            ],
            "movie": [existing],
        }
        self.deleted: list[str] = []
        self.moves: list[tuple[tuple[str, ...], str]] = []
        self.renames: list[tuple[str, str]] = []
        self.list_calls: list[str] = []

    def list_dir(self, parent_id="0"):
        self.list_calls.append(parent_id)
        return list(self.tree.get(parent_id, []))

    def create_dir(self, name, parent_id="0"):
        file_id = f"dir-{len(self.tree)}"
        item = GuangYaFile(file_id, name, True, parent_id=parent_id)
        self.tree.setdefault(parent_id, []).append(item)
        self.tree[file_id] = []
        return file_id

    def _find(self, file_id):
        for parent_id, items in self.tree.items():
            for item in items:
                if item.file_id == file_id:
                    return parent_id, item
        raise AssertionError(f"unknown file: {file_id}")

    def move(self, file_ids, parent_id):
        self.moves.append((tuple(file_ids), parent_id))
        for file_id in file_ids:
            old_parent, item = self._find(file_id)
            self.tree[old_parent].remove(item)
            item.parent_id = parent_id
            self.tree.setdefault(parent_id, []).append(item)
        return True

    def rename(self, file_id, new_name):
        self.renames.append((file_id, new_name))
        _parent, item = self._find(file_id)
        item.name = new_name
        return True

    def file_info(self, file_id):
        try:
            _parent, item = self._find(file_id)
            return item
        except AssertionError:
            return None

    def delete(self, file_ids):
        self.deleted.extend(file_ids)
        for file_id in file_ids:
            parent_id, item = self._find(file_id)
            self.tree[parent_id].remove(item)
        return True


class _TvVariantTreeClient(_VariantTreeClient):
    def __init__(self, incoming: GuangYaFile, existing: GuangYaFile):
        incoming.parent_id = "source"
        existing.parent_id = "season"
        self.tree = {
            "source": [incoming],
            "target": [GuangYaFile("category", "动漫", True, parent_id="target")],
            "category": [GuangYaFile(
                "show", "Better Show (2021) {tmdb-113256}", True,
                parent_id="category",
            )],
            "show": [GuangYaFile("season", "Season 3", True, parent_id="show")],
            "season": [existing],
        }
        self.deleted = []
        self.moves = []
        self.renames = []
        self.list_calls = []


class _VersionedTvVariantTreeClient(_TvVariantTreeClient):
    """模拟支持目录 updated_at 的光鸭客户端。"""

    def __init__(self, incoming: GuangYaFile, existing: GuangYaFile):
        super().__init__(incoming, existing)
        self.season_revision = 1

    def file_info(self, file_id):
        if file_id == "season":
            return GuangYaFile(
                "season", "Season 3", True, parent_id="show",
                updated_at=self.season_revision,
            )
        return super().file_info(file_id)

    def move(self, file_ids, parent_id):
        result = super().move(file_ids, parent_id)
        if parent_id == "season":
            self.season_revision += 1
        return result

    def rename(self, file_id, new_name):
        parent_id, _item = self._find(file_id)
        result = super().rename(file_id, new_name)
        if parent_id == "season":
            self.season_revision += 1
        return result


class OrganizeMultiVersionExecutionTests(IsolatedDatabaseTestCase):
    def test_numbered_copy_uses_committed_same_source_episode_identity(self):
        release = "中華一番.Cooking.Master.Boy.EP01-52.DVDRip.X264.3Audio.AAC"
        donor = GuangYaFile("donor", release, True, parent_id="source")
        copy = GuangYaFile("copy", f"{release}(2)", True, parent_id="source")
        client = _VariantTreeClient(donor, copy)
        client.tree = {
            "0": [GuangYaFile("source", "动漫", True), GuangYaFile("target", "归档", True)],
            "source": [donor, copy], "target": [],
        }
        for folder in (donor, copy):
            folder.parent_id = "source"
            client.tree[folder.file_id] = [
                GuangYaFile(f"{folder.file_id}-{episode}",
                            f"中華一番.Cooking.Master.Boy.EP{episode:02d}.DVDRip.X264.3Audio.AAC.mkv",
                            False, 1000 + episode, f"{episode:040x}", folder.file_id)
                for episode in range(1, 53)
            ]
        scraper = TMDBScraper(client=Mock())
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=scraper)
        self.addCleanup(organizer.close)

        def match(_filename, parent_path="", **kwargs):
            if parent_path.endswith("(2)"):
                return MatchResult(tmdb_id="96196", title="厨神小当家", year="2019", media_type="tv",
                                   confidence=0.88, need_confirm=True, error="文件集号超出 TMDB 记录范围")
            return MatchResult(tmdb_id="25080", title="中华小当家", year="1997", media_type="tv", confidence=1.0)

        detail = {"id": 25080, "genres": [{"id": 16}], "origin_country": ["JP"],
                  "seasons": [{"season_number": 1, "episode_count": 52}]}
        runtime = OrganizeTaskRuntime()
        copy_planned = threading.Event()
        prepare, move = organizer._prepare_group_plan, client.move

        def prepare_group(planner, task, context, rules, **kwargs):
            result = prepare(planner, task, context, rules, **kwargs)
            if task.group_id == "copy":
                copy_planned.set()
            return result

        def move_after_copy_planned(file_ids, parent_id):
            self.assertTrue(copy_planned.wait(10))
            return move(file_ids, parent_id)

        with (patch.object(scraper, "match", side_effect=match),
              patch.object(scraper, "get_detail", return_value=detail),
              patch.object(organizer, "_prepare_group_plan", side_effect=prepare_group),
              patch.object(client, "move", side_effect=move_after_copy_planned)):
            plans, stats = organizer.organize(
                "source", self._rules(conflict_strategy=1, recycle_duplicates_enabled=True),
                automatic=True, dry_run=False, post_actions=False, planning_workers=2, task_runtime=runtime,
            )

        original = [plan for plan in plans if plan.file_id.startswith("donor-")]
        recovered = [plan for plan in plans if plan.file_id.startswith("copy-")]
        self.assertEqual((stats["moved"], stats["duplicate_recycled"], stats["need_confirm"]), (52, 52, 0))
        self.assertEqual({(plan.action, plan.match.tmdb_id, plan.season) for plan in recovered if plan.match},
                         {("recycled", "25080", 1)})
        self.assertEqual([plan.episode for plan in recovered], [plan.episode for plan in original])
        self.assertEqual(set(client.deleted), {f"copy-{ep}" for ep in range(1, 53)})
        self.assertEqual(set(runtime.archived_episode_details), {("source", "25080")})
        self.assertTrue(all(plan.archive_episode_detail is None for plan in plans))

    def test_archive_reuse_requires_live_audit_and_matching_source_file(self):
        for case in ("reuse_without_recycle", "different_source", "different_size", "different_gcid",
                     "other_season", "episode_zero", "episode_range", "explicit_marker",
                     "user_rule", "audit_failed", "stale_target", "preview"):
            with self.subTest(case=case), isolated_test_database():
                original_name = "中華一番.S01E01.DVDRip.mkv"
                copy_name = {
                    "other_season": "中華一番.S02E01.DVDRip.mkv",
                    "episode_zero": "中華一番.S01E00.DVDRip.mkv",
                    "episode_range": "中華一番.S01E01-E02.DVDRip.mkv",
                    "explicit_marker": "中華一番.S01E01.{tmdb-96196}.mkv",
                }.get(case, original_name)
                parent = "other" if case == "different_source" else "source"
                root = GuangYaFile("source", "动漫", True)
                other = GuangYaFile("other", "动漫副源", True)
                first = GuangYaFile("first", original_name, False, 1000, "a" * 40, "donor")
                second = GuangYaFile("second", copy_name, False, 1001 if case == "different_size" else 1000,
                                     "b" * 40 if case == "different_gcid" else "A" * 40, "copy")
                client = _VariantTreeClient(first, second)
                first.parent_id, second.parent_id = "donor", "copy"
                client.tree = {
                    "0": [root, other, GuangYaFile("target", "归档", True)],
                    "source": [GuangYaFile("donor", "A", True, parent_id="source")],
                    "other": [], "target": [], "donor": [first], "copy": [second],
                }
                scraper = TMDBScraper(client=Mock())
                organizer = Organizer(client=cast(GuangYaClient, client), scraper=scraper)
                self.addCleanup(organizer.close)
                runtime = OrganizeTaskRuntime()
                rules = self._rules(conflict_strategy=1, recycle_duplicates_enabled=case != "reuse_without_recycle")

                def match(_filename, parent_path="", **kwargs):
                    if parent_path.endswith("B"):
                        return MatchResult(
                            tmdb_id="96196", media_type="tv", need_confirm=True,
                            preprocess_rules=[{"action": "season_offset"}] if case == "user_rule" else [],
                        )
                    return MatchResult(tmdb_id="25080", title="中华小当家", year="1997", media_type="tv", confidence=1.0)

                detail = {"id": 25080, "genres": [{"id": 16}], "seasons": [{"season_number": 1, "episode_count": 52}]}
                original_audit = organizer._write_organize_audit

                def write_audit(args, fields, items):
                    if case == "audit_failed" and args[3:5] == ("first", "success"):
                        raise RuntimeError("整理明细未持久化")
                    return original_audit(args, fields, items)

                with (patch.object(scraper, "match", side_effect=match),
                      patch.object(scraper, "get_detail", return_value=detail),
                      patch.object(organizer, "_write_organize_audit", side_effect=write_audit)):
                    _, initial = organizer.organize("source", rules, task_runtime=runtime, dry_run=False, post_actions=False)
                    self.assertEqual(initial["moved"], 1)
                    self.assertEqual(initial.get("audit_failures", 0), int(case == "audit_failed"))
                    if case == "stale_target":
                        retained = client.file_info("first")
                        assert retained is not None
                        retained.etag = "c" * 40
                    client.tree[parent].append(GuangYaFile("copy", "B", True, parent_id=parent))
                    [plan], stats = organizer.organize(
                        parent, rules, task_runtime=runtime, dry_run=case == "preview", post_actions=False,
                    )

                self.assertEqual(client.deleted, [])
                self.assertEqual(stats["moved"], 0)
                self.assertEqual(plan.action, "skip")
                assert plan.match is not None
                reuses = case == "reuse_without_recycle"
                self.assertEqual(plan.match.tmdb_id, "25080" if reuses else "96196")
                self.assertEqual(plan.match.need_confirm, not reuses)
                self.assertEqual(stats.get("archived_content_reuse_hits", 0), int(reuses))

    def test_multi_source_nsfw_identity_tracks_only_successful_archives(self):
        from app.modules import organize_service
        from app.modules.nsfw import MetaTubeMetadata

        for second_number, fail_first in (("IDPC-002", False), ("IDPC-001", False), ("IDPC-002", True)):
            with self.subTest(second_number=second_number, fail_first=fail_first), isolated_test_database():
                first = GuangYaFile("first", "IDPC-001.mkv", False, 1000, "first", "source")
                second = GuangYaFile("second", f"{second_number}.mp4", False, 900, "second", "source2")
                client = _VariantTreeClient(first, second)
                client.tree["movie"] = []
                second.parent_id = "source2"
                client.tree["source2"] = [second]
                roots = {key: GuangYaFile(key, key, True, parent_id="0") for key in ("source", "source2", "target")}
                original_info = client.file_info
                sources = [{"id": "source", "name": "A"}, {"id": "source2", "name": "B"}]
                rules = self._rules(nsfw_enabled=True, nsfw_source_ids='["source","source2"]',
                                    nsfw_metatube_endpoint="http://audit.invalid", nsfw_category_name="NSFW",
                                    conflict_strategy=1, recycle_duplicates_enabled=True)

                def metadata(_client, number):
                    # 合法元数据可在同一展示标题中引用多个番号，真实身份仍由number确定。
                    title = "IDPC-001 IDPC-002 合集"
                    return [MetaTubeMetadata(provider="JavBus", external_id=number, number=number, title=title,
                                             raw={"provider": "JavBus", "id": number, "number": number, "title": title})]

                with (patch.object(client, "file_info", side_effect=lambda key: roots.get(key) or original_info(key)),
                      patch("app.modules.nsfw.MetaTubeClient.search_exact", autospec=True, side_effect=metadata),
                      patch("app.modules.media_probe.probe_media_profiles_batch", return_value={})):
                    before = db.latest_organize_log_id()
                    preview = organize_service.preview_sources(sources, rules, client=cast(GuangYaClient, client))
                    self.assertEqual((client.moves, client.renames, client.deleted), ([], [], []))
                    self.assertEqual(db.latest_organize_log_id(), before)
                    rows = preview["plans"]
                    self.assertEqual(rows[0]["action"], "move")
                    self.assertEqual(rows[0]["target_path"], rows[1]["target_path"])
                    different = second_number != "IDPC-001"
                    self.assertEqual(rows[1]["conflict_decision"], "identity_blocked" if different else "skip")
                    self.assertEqual("自动回收" in rows[1]["note"], not different)

                    original_move = client.move

                    def move(file_ids, parent_id):
                        if fail_first and file_ids == ["first"] and parent_id != "source":
                            raise RuntimeError("首来源移动失败")
                        return original_move(file_ids, parent_id)

                    runtime = OrganizeTaskRuntime()
                    outcomes = []
                    with patch.object(client, "move", side_effect=move):
                        for source in sources:
                            organizer = Organizer(client=cast(GuangYaClient, client))
                            try:
                                plans, stats = organizer.organize(source["id"], rules.for_source(source["id"]),
                                    dry_run=False, post_actions=False, task_runtime=runtime)
                                outcomes.append((plans, stats))
                            finally:
                                organizer.close()
                    later_plans, later_stats = outcomes[1]
                    if fail_first:
                        self.assertEqual(outcomes[0][1]["moved"], 0)
                        self.assertEqual(later_stats["moved"], 1)
                        self.assertEqual(later_plans[0].action, "move")
                    else:
                        self.assertEqual(outcomes[0][1]["moved"], 1)
                        self.assertEqual(later_plans[0].conflict_decision, rows[1]["conflict_decision"])
                        self.assertEqual(later_stats["moved"], 0)
                    self.assertEqual(client.deleted, [] if different else ["second"])
                    if different and not fail_first:
                        self.assertEqual(client._find("second")[0], "source2")
                    if fail_first:
                        # 002已归档后销毁本轮运行态。新任务只能依靠持久历史识别，不能猜标题首个001。
                        del runtime
                        later = GuangYaFile("third", "IDPC-002.mp4", False, 900, "third", "source2")
                        client.tree["source2"] = [later]
                        cold_sources = list(reversed(sources))
                        cold_preview = organize_service.preview_sources(cold_sources, rules, client=cast(GuangYaClient, client))
                        self.assertEqual([p["conflict_decision"] for p in cold_preview["plans"]], ["skip", "identity_blocked"])
                        cold_runtime = OrganizeTaskRuntime()
                        cold_plans = []
                        for source in cold_sources:
                            fresh = Organizer(client=cast(GuangYaClient, client))
                            try:
                                plans, _stats = fresh.organize(source["id"], rules.for_source(source["id"]),
                                    dry_run=False, post_actions=False, task_runtime=cold_runtime)
                                cold_plans.extend(plans)
                            finally:
                                fresh.close()
                        self.assertEqual([p.conflict_decision for p in cold_plans], ["skip", "identity_blocked"])
                        self.assertEqual(client.deleted, ["third"])
                        self.assertEqual(client._find("first")[0], "source")

    def test_multi_source_preview_matches_ordered_conflicts_and_recycle_switch(self):
        from app.modules import organize_service

        for strategy, recycle, second_size, decision in ((1, True, 900, "skip"),
                                                        (1, False, 900, "skip"),
                                                        (2, True, 2000, "replace")):
            with self.subTest(strategy=strategy, recycle=recycle):
                first = GuangYaFile("first", "Variant.Movie.2026.1080p.mkv", False, 1000, "first", "source")
                second = GuangYaFile("second", "Variant.Movie.2026.1080p.mp4", False, second_size, "second", "source2")
                client = _VariantTreeClient(first, second)
                client.tree["movie"] = []
                second.parent_id = "source2"
                client.tree["source2"] = [second]
                original_info = client.file_info
                roots = {key: GuangYaFile(key, key, True, parent_id="0") for key in ("source", "source2", "target")}
                sources = [{"id": "source", "name": "A"}, {"id": "source2", "name": "B"}]
                rules = self._rules(conflict_strategy=strategy, recycle_duplicates_enabled=recycle)
                before = db.latest_organize_log_id()
                with (patch.object(client, "file_info", side_effect=lambda key: roots.get(key) or original_info(key)),
                      patch.object(organize_service, "Organizer", side_effect=lambda **kwargs: Organizer(
                          scraper=cast(TMDBScraper, _VariantScraper()), **kwargs))):
                    preview = organize_service.preview_sources(sources, rules, client=client)
                    again = organize_service.preview_sources(sources, rules, client=client)
                rows = preview["plans"]
                # 来源A在来源B执行前已经提交，后来者胜出应显示替换，不能倒改A为未移动。
                self.assertEqual(rows[0]["action"], "move")
                self.assertEqual(rows[1]["conflict_decision"], decision)
                self.assertEqual(rows[1]["action"], "skip" if decision == "skip" else "move")
                self.assertEqual("自动回收" in rows[1]["note"], recycle and decision == "skip")
                self.assertEqual(preview["stats"]["matched"], 1 if decision == "skip" else 2)
                self.assertEqual(preview["plans"], again["plans"])
                self.assertEqual((client.moves, client.renames, client.deleted), ([], [], []))
                self.assertEqual(db.latest_organize_log_id(), before)

    def test_yearless_movie_parts_use_original_title_or_remain_manual(self):
        for metadata, should_move in (({"original_title": "A Movie"}, True), ({"aliases": ["A Movie"]}, True), ({}, False)):
            with self.subTest(metadata=metadata):
                first = GuangYaFile("cd1", "A.Movie.Part1.mkv", False, 1000, "part1", "source")
                second = GuangYaFile("cd2", "A.Movie.Part2.mkv", False, 900, "part2", "source")
                client = _VariantTreeClient(first, second)
                client.tree["movie"] = []
                second.parent_id = "source"
                client.tree["source"].append(second)
                for part in (1, 2):
                    client.tree["source"].append(GuangYaFile(
                        f"sub{part}", f"A.Movie.Part{part}.zh.srt", False, 50, f"sub{part}", "source",
                    ))
                scraper = _VariantScraper()
                scraper.match_result = MatchResult(
                    tmdb_id="123", title="一部电影", year="2026", media_type="movie", confidence=1.0, metadata=metadata,
                )
                organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, scraper))
                self.addCleanup(organizer.close)
                with patch("app.modules.media_probe.probe_media_profiles_batch", return_value={}):
                    plans, stats = organizer.organize(
                        "source", self._rules(recycle_duplicates_enabled=True), dry_run=False, post_actions=False,
                    )
                self.assertEqual(client.deleted, [])
                self.assertEqual(stats["duplicate_recycled"], 0)
                if should_move:
                    self.assertEqual((stats["moved"], stats["need_confirm"]), (2, 0))
                    self.assertEqual([plan.multipart_index for plan in plans], [1, 2])
                    for part in (1, 2):
                        self.assertEqual(client._find(f"cd{part}")[1].name, f"一部电影.2026.CD{part}.mkv")
                        self.assertEqual(client._find(f"sub{part}")[1].name, f"一部电影.2026.CD{part}.zh.srt")
                        self.assertEqual(client._find(f"cd{part}")[0], client._find(f"sub{part}")[0])
                else:
                    self.assertEqual((stats["moved"], stats["need_confirm"]), (0, 2))
                    self.assertTrue(all(plan.action == "skip" and plan.match.need_confirm for plan in plans))
                    self.assertEqual(len(client.tree["source"]), 4)
                    self.assertEqual(client.moves, [])

    def test_localized_movie_title_does_not_turn_original_part_title_into_a_segment(self):
        for year_suffix, suffix, part in ((".2010", "", None), ("", "", None), (".2010", ".CD2", 2), (".2010", ".Part.2", 2)):
            with self.subTest(year_suffix=year_suffix, suffix=suffix):
                name = f"Harry.Potter.and.the.Deathly.Hallows.Part.1{year_suffix}{suffix}.mkv"
                incoming = GuangYaFile("video", name, False, 1000, "video-etag", "source")
                client = _VariantTreeClient(incoming, GuangYaFile("unused", "unused.mkv", False, 1))
                client.tree["movie"] = []
                subtitle = GuangYaFile("subtitle", name[:-4] + ".zh.srt", False, 50, "subtitle-etag", "source")
                client.tree["source"].append(subtitle)
                scraper = _VariantScraper()
                scraper.match_result = MatchResult(
                    tmdb_id="123", title="哈利·波特与死亡圣器（上）", year="2010", media_type="movie",
                    confidence=1.0, metadata={"original_title": "Harry Potter and the Deathly Hallows: Part 1"},
                )
                organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, scraper))
                self.addCleanup(organizer.close)
                with patch("app.modules.media_probe.probe_media_profiles_batch", return_value={}):
                    plans, stats = organizer.organize(
                        "source", self._rules(recycle_duplicates_enabled=True), dry_run=False, post_actions=False,
                    )
                self.assertEqual(plans[0].multipart_index, part)
                expected = f"哈利·波特与死亡圣器（上）.2010{'.CD2' if part else ''}"
                self.assertEqual(client._find("video")[1].name, expected + ".mkv")
                self.assertEqual(client._find("subtitle")[1].name, expected + ".zh.srt")
                self.assertEqual(client._find("video")[0], client._find("subtitle")[0])
                self.assertEqual((stats["moved"], stats["metadata_moved"], stats["duplicate_recycled"]), (1, 1, 0))

    def test_movie_cd_parts_move_without_recycling_each_other(self):
        first = GuangYaFile("cd1", "Variant.Movie.2026.CD1.mkv", False, 1000, "part1", "source")
        second = GuangYaFile("cd2", "Variant.Movie.2026.CD2.mkv", False, 900, "part2", "source")
        client = _VariantTreeClient(first, second)
        client.tree["movie"] = []
        second.parent_id = "source"
        client.tree["source"].append(second)
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()))
        self.addCleanup(organizer.close)
        rules = self._rules(conflict_strategy=1, recycle_duplicates_enabled=True)
        with patch("app.modules.media_probe.probe_media_profiles_batch", return_value={}):
            preview, _ = organizer.organize("source", rules, dry_run=True, post_actions=False)
            self.assertEqual([plan.action for plan in preview], ["move", "move"])
            self.assertEqual([plan.multipart_index for plan in preview], [1, 2])
            before = db.latest_organize_log_id()
            _, stats = organizer.organize("source", rules, dry_run=False, post_actions=False)
        self.assertEqual((stats["moved"], stats["failed"], stats["duplicate_recycled"]), (2, 0, 0))
        self.assertEqual(client.deleted, [])
        self.assertEqual({item.name for item in client.tree["movie"]}, {
            "Variant Movie.2026.CD1.mkv", "Variant Movie.2026.CD2.mkv",
        })
        self.assertEqual([row["status"] for row in db.list_organize_logs_after(before)], ["success", "success"])

    def test_duplicate_copy_only_competes_with_its_movie_part(self):
        first = GuangYaFile("cd1", "Variant.Movie.2026.CD1.mkv", False, 1000, "part1", "source")
        copy = GuangYaFile("copy", "Variant.Movie.2026.CD1.mp4", False, 2000, "copy", "source")
        second = GuangYaFile("cd2", "Variant.Movie.2026.CD2.mkv", False, 900, "part2", "source")
        client = _VariantTreeClient(first, second)
        client.tree["movie"] = []
        second.parent_id = "source"
        client.tree["source"].extend([copy, second])
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()))
        self.addCleanup(organizer.close)
        with patch("app.modules.media_probe.probe_media_profiles_batch", return_value={}):
            _, stats = organizer.organize(
                "source", self._rules(recycle_duplicates_enabled=True), dry_run=False, post_actions=False,
            )
        self.assertEqual((stats["moved"], stats["failed"], stats["duplicate_recycled"]), (2, 0, 1))
        self.assertEqual(client.deleted, ["cd1"])
        self.assertEqual({item.file_id for item in client.tree["movie"]}, {"copy", "cd2"})

    def test_historical_identity_is_not_lost_behind_large_audit_history(self):
        from app import database as db

        db.add_organize_log(
            "guangya",
            "incoming/old.mkv",
            "电影/目标影片 (2026) {tmdb-4242}/目标影片.mkv",
            "old-file",
            "success",
            "4242",
            provider="tmdb",
            external_id="4242",
            media_type="movie",
            original_parent_id="incoming",
            original_name="old.mkv",
        )
        stamp = db.now()
        with db.get_conn() as conn:
            conn.executemany(
                "INSERT INTO organize_log("
                "source,original_path,new_path,file_id,status,tmdb_id,provider,external_id,"
                "media_type,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        "guangya", f"incoming/noise-{index}.mkv",
                        f"其他/noise-{index}.mkv", f"noise-{index}", "success",
                        str(100000 + index), "tmdb", str(100000 + index), "movie",
                        stamp, stamp,
                    )
                    for index in range(5_100)
                ],
            )

        organizer = Organizer(client=Mock(), scraper=Mock())
        self.assertIn(
            ("movie", "tmdb:4242"),
            organizer._historical_root_identities("电影/目标影片 (2026) {tmdb-4242}"),
        )

    def test_organize_log_high_water_returns_all_rows_from_current_operation(self):
        from app import database as db

        before = db.latest_organize_log_id()
        first = db.add_organize_log(
            "guangya", "a.mkv", "电影/A/A.mkv", "a", "success",
            original_parent_id="source", original_name="a.mkv",
        )
        second = db.add_organize_log(
            "guangya", "b.mkv", "电影/B/B.mkv", "b", "manual",
            original_parent_id="source", original_name="b.mkv",
        )

        self.assertEqual(
            [int(row["id"]) for row in db.list_organize_logs_after(before)],
            [first, second],
        )

    def test_organize_logs_can_be_read_by_exact_operation_token(self):
        from app import database as db

        expected = db.add_organize_log(
            "guangya", "same.mkv", "电影/A.mkv", "same-file", "success",
            operation_token="manual-current",
            original_parent_id="source", original_name="same.mkv",
        )
        db.add_organize_log(
            "guangya", "same.mkv", "电影/B.mkv", "same-file", "success",
            operation_token="manual-other",
            original_parent_id="source", original_name="same.mkv",
        )

        self.assertEqual(
            [int(row["id"]) for row in db.list_organize_logs_by_operation_token("manual-current")],
            [expected],
        )

    def _rules(self, **overrides):
        values = {
            "target_dir_id": "target",
            "region_split": False,
            "year_split": False,
            "small_file_mb": 0,
            "clean_empty": False,
            "link_strm": False,
            "notify_enabled": False,
            "library_notify": False,
            "conflict_strategy": 2,
            "keep_multi_versions": True,
            "keep_remux_variant": False,
            "recycle_replaced_enabled": True,
        }
        values.update(overrides)
        return OrganizeRules(**values)

    def _organize(self, incoming_name, existing_name, *, incoming_size=1000,
                  existing_size=2000, incoming_id="incoming", existing_id="existing",
                  dry_run=False, rules=None, operation_token=""):
        incoming = GuangYaFile(incoming_id, incoming_name, False, incoming_size, "incoming-etag")
        existing = GuangYaFile(existing_id, existing_name, False, existing_size, "existing-etag")
        client = _VariantTreeClient(incoming, existing)
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()))
        self.addCleanup(organizer.close)
        plans, stats = organizer.organize(
            "source", rules or self._rules(), dry_run=dry_run, post_actions=False,
            operation_token=operation_token,
        )
        return organizer, client, plans, stats

    def _duplicate_fixture(self):
        incoming = GuangYaFile(
            "incoming", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-NEW.mkv",
            False, 1000, "incoming-etag",
        )
        existing = GuangYaFile(
            "existing", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-OLD.mkv",
            False, 2000, "existing-etag",
        )
        client = _VariantTreeClient(incoming, existing)
        organizer = Organizer(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()),
        )
        self.addCleanup(organizer.close)
        return organizer, client

    def _tv_version_fixture(self, existing_name, *, incoming_size=1000, filename_parser=True):
        incoming = GuangYaFile(
            "incoming", "Better.Show.2021.S03E09.1080p.WEB-DL.H264.AAC.mkv",
            False, incoming_size, "incoming-etag",
        )
        existing = GuangYaFile("existing", existing_name, False, 2000, "existing-etag")
        client = _TvVariantTreeClient(incoming, existing)
        scraper = _TvVariantScraper()
        if filename_parser:
            parser = TMDBScraper(client=Mock())
            self.addCleanup(parser.close)
            self.enterContext(patch.object(scraper, "parse_existing_media", parser.parse_media, create=True))
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, scraper))
        self.addCleanup(organizer.close)
        return organizer, client

    def test_foreign_tv_versions_require_review_before_any_organize_write(self):
        cases = (
            ("Better.Show.2021.S03E09.{tmdb-850002}", False),
            ("Better.Show.2021.S03E09.tmdb+850002", False),
            ("Better.Show.2021.S03E09{tmdb-850002}", True),
            ("Better.Show.2021.S03E09{tmdb-850002}.{tmdb-113256}", True),
            ("Different.Show.2021.S03E09", True),
            ("Better.Show.2022.S03E09", True),
        )
        for stem, filename_parser in cases:
            for incoming_size in (1000, 3000):
                with self.subTest(stem=stem, incoming_size=incoming_size):
                    existing_name = f"{stem}.1080p.WEB-DL.H264.AAC.mkv"
                    organizer, client = self._tv_version_fixture(
                        existing_name, incoming_size=incoming_size, filename_parser=filename_parser,
                    )
                    rules = self._rules(recycle_duplicates_enabled=True)
                    before = db.latest_organize_log_id()
                    preview, preview_stats = organizer.organize(
                        "source", rules, automatic=True, dry_run=True, post_actions=False,
                    )
                    self.assertEqual(db.list_organize_logs_after(before), [])
                    plans, stats = organizer.organize(
                        "source", rules, automatic=True, dry_run=False, post_actions=False,
                        require_complete_scan=True,
                    )
                    self.assertEqual((client.moves, client.renames, client.deleted), ([], [], []))
                    self.assertEqual(client._find("incoming")[0], "source")
                    self.assertEqual(client._find("existing")[0], "season")
                    self.assertEqual(client._find("existing")[1].name, existing_name)
                    for plan, run_stats in ((preview[0], preview_stats), (plans[0], stats)):
                        self.assertEqual(plan.action, "skip")
                        self.assertEqual(plan.conflict_decision, "identity_blocked")
                        self.assertIn("作品身份", plan.note)
                        self.assertEqual((plan.conflict_existing_id, plan.conflict_existing_name), ("", ""))
                        self.assertEqual((plan.season, plan.episode), (3, 9))
                        self.assertTrue(plan.match and plan.match.need_confirm)
                        self.assertEqual(
                            (run_stats["moved"], run_stats["duplicate_recycled"], run_stats["need_confirm"]),
                            (0, 0, 1),
                        )
                        (group,) = run_stats["confirmation_groups"]
                        self.assertEqual([item["file_id"] for item in group["files"]], ["incoming"])
                    (log,) = db.list_organize_logs_after(before)
                    self.assertEqual(log["status"], "manual")
                    self.assertEqual(db.list_organize_delete_audits(log["id"]), [])

    def test_foreign_tv_episode_does_not_block_other_episodes_of_the_same_show(self):
        organizer, client = self._tv_version_fixture(
            "Better.Show.2021.S03E09.{tmdb-850002}.1080p.WEB-DL.H264.AAC.mkv",
        )
        client.tree["source"].append(GuangYaFile(
            "unrelated-episode", "Better.Show.2021.S03E10.1080p.WEB-DL.H264.AAC.mkv",
            False, 1000, "episode-10-etag", "source",
        ))

        plans, stats = organizer.organize("source", self._rules(), automatic=True, dry_run=False, post_actions=False)

        self.assertEqual({plan.episode: plan.action for plan in plans}, {9: "skip", 10: "move"})
        self.assertEqual((stats["moved"], stats["need_confirm"], stats["duplicate_recycled"]), (1, 1, 0))
        self.assertEqual(client.moves, [(("unrelated-episode",), "season")])
        self.assertEqual(client.deleted, [])
        self.assertEqual(client._find("incoming")[0], "source")

    def test_tv_versions_with_compatible_identity_keep_the_existing_version_policy(self):
        cases = (
            ("Localized.Show.2022.S03E09.{tmdb-113256}.1080p.WEB-DL.H264.AAC", "skip"),
            ("Original.Show.2023.S03E09.1080p.WEB-DL.H264.AAC", "skip"),
            ("S03E09.A.Long.Episode.Title.1080p.WEB-DL.H264.AAC", "skip"),
            ("Better.Show.2021.S03E09.1080p.WEB-DL.H264.Atmos", "coexist"),
            ("Different.Show.2021.S03E08.{tmdb-850002}.1080p.WEB-DL.H264.AAC", "new"),
        )
        detail = {
            "id": 113256, "name": "Better Show", "original_name": "Original Show",
            "first_air_date": "2021-01-01", "genres": [{"id": 16}], "origin_country": ["JP"],
            "seasons": [{"season_number": 3, "episode_count": 12, "air_date": "2023-07-01"}],
        }
        for stem, decision in cases:
            with self.subTest(stem=stem):
                organizer, client = self._tv_version_fixture(f"{stem}.mkv")
                rules = self._rules(recycle_duplicates_enabled=True)
                before = db.latest_organize_log_id()
                with patch.object(organizer.scraper, "get_detail", return_value=detail):
                    preview, preview_stats = organizer.organize(
                        "source", rules, automatic=True, dry_run=True, post_actions=False,
                    )
                    plans, stats = organizer.organize(
                        "source", rules, automatic=True, dry_run=False, post_actions=False,
                    )
                self.assertEqual(preview[0].conflict_decision, decision)
                self.assertEqual((preview_stats["need_confirm"], stats["need_confirm"]), (0, 0))
                self.assertEqual(client._find("existing")[0], "season")
                (log,) = db.list_organize_logs_after(before)
                if decision == "skip":
                    self.assertEqual(plans[0].action, "recycled")
                    self.assertEqual(client.deleted, ["incoming"])
                    self.assertEqual(log["status"], "deleted")
                    (audit,) = db.list_organize_delete_audits(log["id"])
                    self.assertEqual(
                        (audit["trigger"], audit["status"], audit["replacement_file_id"]),
                        ("duplicate_cleanup", "success", "existing"),
                    )
                else:
                    self.assertEqual(plans[0].action, "move")
                    self.assertEqual(client.deleted, [])
                    self.assertEqual(client._find("incoming")[0], "season")
                    self.assertEqual(db.list_organize_delete_audits(log["id"]), [])

    def test_tv_version_conflict_is_rechecked_against_live_work_identity(self):
        for incoming_size in (1000, 3000):
            with self.subTest(incoming_size=incoming_size):
                organizer, client = self._tv_version_fixture(
                    "Better.Show.2021.S03E09.1080p.WEB-DL.H264.AAC-OLD.mkv",
                    incoming_size=incoming_size,
                )

                def replace_target_name():
                    client.tree["season"][0].name = "Better.Show.2021.S03E09.{tmdb-850002}.1080p.WEB-DL.H264.AAC.mkv"

                before = db.latest_organize_log_id()
                with patch.object(organizer, "_before_execute", side_effect=replace_target_name) as drift:
                    _plans, stats = organizer.organize(
                        "source", self._rules(recycle_duplicates_enabled=True),
                        automatic=True, dry_run=False, post_actions=False,
                    )
                drift.assert_called_once()
                self.assertEqual((client.moves, client.renames, client.deleted), ([], [], []))
                self.assertEqual(client._find("incoming")[0], "source")
                self.assertEqual(client._find("existing")[0], "season")
                self.assertEqual((stats["moved"], stats["duplicate_recycled"]), (0, 0))
                (log,) = db.list_organize_logs_after(before)
                self.assertIn(log["status"], {"failed", "skipped"})
                self.assertEqual(db.list_organize_delete_audits(log["id"]), [])

    def test_larger_tv_episode_reuses_existing_show_and_recycles_old_episode(self):
        incoming = GuangYaFile(
            "incoming",
            "Better.Show.2021.S03E09.1080p.WEB-DL.H264.AAC-NEW.mkv",
            False,
            2_000,
            "incoming-etag",
        )
        existing = GuangYaFile(
            "existing",
            "Better.Show.2021.S03E09.1080p.WEB-DL.H264.AAC-OLD.mkv",
            False,
            1_000,
            "existing-etag",
        )
        client = _TvVariantTreeClient(incoming, existing)
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _TvVariantScraper()))
        plans, stats = organizer.organize(
            "source",
            self._rules(keep_multi_versions=False),
            dry_run=False,
            post_actions=False,
        )

        self.assertEqual(plans[0].target_path, (
            "动漫/Better Show (2021) {tmdb-113256}/Season 3"
        ))
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(stats["conflict"], 1)
        self.assertEqual(client.deleted, ["existing"])
        self.assertEqual([item.file_id for item in client.tree["target"]], ["category"])
        self.assertEqual([item.file_id for item in client.tree["category"]], ["show"])
        self.assertEqual([item.file_id for item in client.tree["show"]], ["season"])
        self.assertEqual(client._find("incoming")[0], "season")

    def test_historical_untagged_same_variant_uses_preview_and_execute_conflict_policy(self):
        names = (
            "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-NEW.mkv",
            "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-OLD.mkv",
        )
        before_preview = db.latest_organize_log_id()
        _organizer, preview_client, plans, _stats = self._organize(*names, dry_run=True)

        self.assertEqual(plans[0].action, "skip")
        self.assertEqual(getattr(plans[0], "conflict_decision", ""), "skip")
        self.assertIn("同版本", getattr(plans[0], "conflict_note", ""))
        self.assertEqual(preview_client.list_calls.count("movie"), 1)
        self.assertEqual(preview_client.deleted, [])
        self.assertEqual(db.list_organize_logs_after(before_preview), [])

        before = db.latest_organize_log_id()
        _organizer, execute_client, execute_plans, stats = self._organize(
            *names, operation_token="organize-same-variant",
        )
        self.assertEqual(stats["moved"], 0)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["duplicate_recycled"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(execute_plans[0].action, "recycled")
        self.assertEqual(execute_client.moves, [])
        self.assertEqual(execute_client.deleted, ["incoming"])
        self.assertEqual(execute_client._find("existing")[0], "movie")
        self.assertEqual(execute_client.tree["source"], [])
        rows = db.list_organize_logs_after(before)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "deleted")
        self.assertEqual(rows[0]["operation_token"], "organize-same-variant")
        items = db.list_organize_log_items(rows[0]["id"])
        self.assertEqual([(item["file_id"], item["status"]) for item in items], [
            ("incoming", "deleted"),
        ])
        audits = db.list_organize_delete_audits(rows[0]["id"])
        self.assertEqual(len(audits), 1)
        self.assertEqual(audits[0]["trigger"], "duplicate_cleanup")
        self.assertEqual(audits[0]["status"], "success")
        self.assertEqual(audits[0]["replacement_file_id"], "existing")

    def test_duplicate_recycling_can_be_disabled_and_enabled_for_the_same_source(self):
        organizer, client = self._duplicate_fixture()
        stem = client.tree["source"][0].name.rsplit(".", 1)[0]
        client.tree["source"].append(GuangYaFile(
            "subtitle", f"{stem}.zh.srt", False, 60, "subtitle-etag", "source",
        ))
        rules = self._rules(recycle_duplicates_enabled=False)
        before = db.latest_organize_log_id()
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                plans, stats = organizer.organize(
                    "source", rules, dry_run=dry_run, post_actions=False,
                )
                self.assertEqual(plans[0].action, "skip")
                self.assertNotIn("自动回收", plans[0].note)
                self.assertNotIn("自动回收", plans[0].conflict_note)
                self.assertEqual(stats.get("duplicate_recycled", 0), 0)
                self.assertEqual(stats["failed"], 0)
                self.assertEqual(client.deleted, [])
                self.assertEqual(client.moves, [])
                self.assertCountEqual([item.file_id for item in client.tree["source"]], ["incoming", "subtitle"])
        rows = db.list_organize_logs_after(before)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "skipped")
        self.assertEqual(db.list_organize_delete_audits(rows[0]["id"]), [])

        plans, stats = organizer.organize(
            "source", self._rules(recycle_duplicates_enabled=True), dry_run=False, post_actions=False,
        )
        self.assertEqual(plans[0].action, "recycled")
        self.assertEqual(stats["duplicate_recycled"], 1)
        self.assertCountEqual(client.deleted, ["incoming", "subtitle"])
        self.assertEqual(client._find("existing")[0], "movie")

    def test_movie_named_interview_preserves_existing_version_in_preview_and_execution(self):
        incoming = GuangYaFile("incoming", "The.Interview.2026.1080p.mp4", False, 1000, "incoming-etag")
        existing = GuangYaFile("existing", "The.Interview.2026.{tmdb-123}.1080p.mkv", False, 2000, "existing-etag")
        client = _VariantTreeClient(incoming, existing)
        client.tree["category"][0].name = "The Interview (2026) {tmdb-123}"
        scraper = _VariantScraper()
        scraper.match_result = MatchResult(
            tmdb_id="123", title="The Interview", year="2026", media_type="movie", confidence=1.0,
        )
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, scraper))
        self.addCleanup(organizer.close)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                plans, stats = organizer.organize(
                    "source", self._rules(conflict_strategy=1), dry_run=dry_run, post_actions=False,
                )
                self.assertEqual(plans[0].action, "skip" if dry_run else "recycled")
                self.assertEqual(plans[0].conflict_existing_id, "existing")
                self.assertEqual(stats["moved"], 0)
                self.assertEqual(stats["skipped"], 1)
                self.assertEqual(client.moves, [])
                self.assertEqual(client.renames, [])
                self.assertEqual(client.deleted, [] if dry_run else ["incoming"])
                self.assertEqual(stats["failed"], 0)
                self.assertEqual(client._find("existing")[0], "movie")

    def test_dovi_and_sdr_reach_production_coexistence_helper(self):
        coexist_spy = Mock(wraps=variants_can_coexist)
        with patch("app.modules.organize.variants_can_coexist", coexist_spy, create=True):
            _organizer, client, plans, stats = self._organize(
                "Variant.Movie.2026.2160p.DoVi.DDP5.1.x265.mkv",
                "Variant.Movie.2026.2160p.SDR.DDP5.1.x265.mkv",
            )

        self.assertGreater(coexist_spy.call_count, 0)
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(client.deleted, [])
        self.assertEqual(getattr(plans[0], "variant_label", ""), "DoVi / NonAtmos")

    def test_atmos_and_non_atmos_coexist_in_real_execution(self):
        _organizer, client, _plans, stats = self._organize(
            "Variant.Movie.2026.1080p.SDR.DDP5.1.Atmos.x265.mkv",
            "Variant.Movie.2026.1080p.SDR.DDP5.1.x265.mkv",
        )

        self.assertEqual(stats["moved"], 1)
        self.assertEqual(client.deleted, [])

    def test_cached_profile_classifies_historical_name_before_coexistence(self):
        incoming_version = ("incoming", "incoming-etag", 1000)
        existing_version = ("existing", "existing-etag", 2000)
        incoming_cached = (
            '{"dynamic_range":"DoVi","audio_codec":"EAC3","source":"WEB-DL"}'
        )
        existing_cached = (
            '{"dynamic_range":"SDR","audio_codec":"EAC3","source":"WEB-DL"}'
        )

        def cached_profiles(versions, *, allow_fingerprint_fallback=False):
            self.assertTrue(allow_fingerprint_fallback)
            return {
                version: payload
                for version, payload in (
                    (incoming_version, incoming_cached),
                    (existing_version, existing_cached),
                )
                if version in versions
            }

        with patch(
            "app.repositories.media_probe.get_media_probe_cache_many",
            side_effect=cached_profiles,
        ) as batch_cache, patch(
            "app.modules.organize.get_media_probe_cache",
            side_effect=AssertionError("batch hit must not fall back to a per-file lookup"),
        ) as single_cache:
            _organizer, client, _plans, stats = self._organize(
                "Variant.Movie.2026.2160p.DoVi.DDP5.1.x265.mkv",
                "Variant Movie.2026.mkv",
                rules=self._rules(media_probe_enabled=True),
            )

        self.assertEqual(batch_cache.call_count, 2)
        batch_cache.assert_any_call(
            [incoming_version], allow_fingerprint_fallback=True,
        )
        batch_cache.assert_any_call(
            [existing_version], allow_fingerprint_fallback=True,
        )
        single_cache.assert_not_called()
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(client.deleted, [])

    def test_remux_toggle_switches_between_same_bucket_replacement_and_coexistence(self):
        incoming = "Variant.Movie.2026.2160p.SDR.DDP5.1.Remux.HEVC.mkv"
        existing = "Variant.Movie.2026.2160p.SDR.DDP5.1.BluRay.x265.mkv"

        _organizer, disabled_client, _plans, disabled_stats = self._organize(
            incoming, existing, rules=self._rules(keep_remux_variant=False)
        )
        self.assertEqual(disabled_stats["moved"], 1)
        self.assertEqual(disabled_client.deleted, ["existing"])

        _organizer, enabled_client, _plans, enabled_stats = self._organize(
            incoming, existing, rules=self._rules(keep_remux_variant=True)
        )
        self.assertEqual(enabled_stats["moved"], 1)
        self.assertEqual(enabled_client.deleted, [])

    def test_same_variant_uses_size_then_stable_file_id_priority(self):
        common = "Variant.Movie.2026.2160p.SDR.DDP5.1.x265"
        _organizer, size_client, _plans, size_stats = self._organize(
            f"{common}-SMALL.mkv", f"{common}-LARGE.mkv",
            incoming_size=1000, existing_size=2000,
        )
        self.assertEqual(size_stats["skipped"], 1)
        self.assertEqual(size_stats["duplicate_recycled"], 1)
        self.assertEqual(size_stats["failed"], 0)
        self.assertEqual(size_client.deleted, ["incoming"])

        _organizer, id_client, _plans, id_stats = self._organize(
            f"{common}-A.mkv", f"{common}-Z.mkv",
            incoming_size=2000, existing_size=2000,
            incoming_id="a-incoming", existing_id="z-existing",
        )
        self.assertEqual(id_stats["moved"], 1)
        self.assertEqual(id_client.deleted, ["z-existing"])

    def test_incomplete_target_variant_scan_never_deletes_existing_file(self):
        incoming = GuangYaFile(
            "incoming", "Variant.Movie.2026.2160p.DoVi.DDP5.1.x265.mkv",
            False, 1000, "incoming-etag", "source",
        )
        existing = GuangYaFile(
            "existing", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265.mkv",
            False, 2000, "existing-etag", "movie",
        )
        client = _VariantTreeClient(incoming, existing)
        original_list_dir = client.list_dir

        def fail_target_scan(parent_id="0"):
            if parent_id == "movie":
                raise RuntimeError("incomplete target scan")
            return original_list_dir(parent_id)

        client.list_dir = fail_target_scan
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()))
        _plans, stats = organizer.organize(
            "source", self._rules(), dry_run=False, post_actions=False
        )

        self.assertEqual(stats["failed"], 1)
        self.assertEqual(client.deleted, [])
        self.assertEqual(client.moves, [])

    def test_preview_reports_variant_suffix_and_coexistence_without_recursive_target_scan(self):
        _organizer, client, plans, _stats = self._organize(
            "Variant.Movie.2026.2160p.DoVi.DDP5.1.x265.mkv",
            "Variant.Movie.2026.2160p.SDR.DDP5.1.x265.mkv",
            dry_run=True,
        )

        plan = plans[0]
        self.assertEqual(getattr(plan, "conflict_decision", ""), "coexist")
        self.assertIn("DoVi", getattr(plan, "variant_label", ""))
        self.assertIn("DoVi", getattr(plan, "variant_suffix", ""))
        self.assertIn("不同版本允许共存", getattr(plan, "conflict_note", ""))
        self.assertEqual(client.list_calls.count("movie"), 1)
        self.assertNotIn("existing", client.list_calls)

    def test_preview_simulates_earlier_plans_in_the_same_target_directory(self):
        first = GuangYaFile(
            "a-first", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-FIRST.mkv",
            False, 2000, "first-etag", "source",
        )
        second = GuangYaFile(
            "b-second", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-SECOND.mkv",
            False, 1000, "second-etag", "source",
        )
        placeholder = GuangYaFile("placeholder", "placeholder.txt", False, 1)
        client = _VariantTreeClient(first, placeholder)
        client.tree["source"] = [first, second]
        client.tree["movie"] = []
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()))

        preview_plans, _preview_stats = organizer.organize(
            "source", self._rules(), dry_run=True, post_actions=False
        )

        self.assertEqual(preview_plans[0].conflict_decision, "new")
        self.assertEqual(preview_plans[1].conflict_decision, "skip")
        self.assertEqual(preview_plans[1].action, "skip")
        self.assertEqual(client.list_calls.count("movie"), 1)

        execute_first = GuangYaFile(
            "a-first", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-FIRST.mkv",
            False, 2000, "first-etag", "source",
        )
        execute_second = GuangYaFile(
            "b-second", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-SECOND.mkv",
            False, 1000, "second-etag", "source",
        )
        execute_client = _VariantTreeClient(execute_first, placeholder)
        execute_client.tree["source"] = [execute_first, execute_second]
        execute_client.tree["movie"] = []
        execute_organizer = Organizer(client=cast(GuangYaClient, execute_client), scraper=cast(TMDBScraper, _VariantScraper()))
        execute_plans, execute_stats = execute_organizer.organize(
            "source", self._rules(), dry_run=False, post_actions=False
        )
        self.assertEqual(execute_stats["moved"], 1)
        self.assertEqual(execute_stats["skipped"], 1)
        self.assertEqual(execute_stats["duplicate_recycled"], 1)
        self.assertEqual(execute_stats["failed"], 0)
        self.assertEqual(execute_plans[1].action, "recycled")
        self.assertEqual(execute_client.deleted, ["b-second"])
        self.assertEqual(execute_client._find("a-first")[0], "movie")
        self.assertEqual(execute_client.tree["source"], [])


    def test_batch_winner_inherits_real_existing_target_for_replacement(self):
        existing = GuangYaFile(
            "existing", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-OLD.mkv",
            False, 500, "existing-etag", "movie",
        )
        first = GuangYaFile(
            "a-first", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-FIRST.mkv",
            False, 1000, "first-etag", "source",
        )
        second = GuangYaFile(
            "b-second", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-SECOND.mkv",
            False, 2000, "second-etag", "source",
        )
        client = _VariantTreeClient(first, existing)
        client.tree["source"] = [first, second]
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()))

        plans, _stats = organizer.organize(
            "source", self._rules(), dry_run=True, post_actions=False,
        )

        by_id = {plan.file_id: plan for plan in plans}
        self.assertEqual(by_id["a-first"].action, "skip")
        self.assertEqual(
            by_id["a-first"].conflict_decision, "batch_superseded",
        )
        self.assertEqual(by_id["b-second"].action, "move")
        self.assertEqual(by_id["b-second"].conflict_decision, "replace")
        self.assertEqual(by_id["b-second"].conflict_existing_id, "existing")
        self.assertEqual(
            by_id["b-second"].conflict_existing_name, existing.name,
        )


    def test_batch_arbitration_recycles_earlier_smaller_candidate_after_winner_moves(self):
        smaller = GuangYaFile(
            "a-smaller", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-SMALL.mkv",
            False, 1000, "small-etag", "source",
        )
        larger = GuangYaFile(
            "b-larger", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-LARGE.mkv",
            False, 2000, "large-etag", "source",
        )
        placeholder = GuangYaFile("placeholder", "placeholder.txt", False, 1)
        client = _VariantTreeClient(smaller, placeholder)
        client.tree["source"] = [smaller, larger]
        client.tree["movie"] = []
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _VariantScraper()))

        original_delete = client.delete

        def delete_after_winner_moves(file_ids):
            self.assertEqual(client._find("b-larger")[0], "movie")
            return original_delete(file_ids)

        client.delete = delete_after_winner_moves
        plans, stats = organizer.organize(
            "source", self._rules(), dry_run=False, post_actions=False
        )

        by_id = {plan.file_id: plan for plan in plans}
        self.assertEqual(by_id["a-smaller"].action, "recycled")
        self.assertEqual(
            by_id["a-smaller"].conflict_decision, "batch_superseded"
        )
        self.assertIn("回收站", by_id["a-smaller"].note)
        self.assertEqual(by_id["b-larger"].action, "move")
        self.assertEqual(by_id["b-larger"].conflict_decision, "new")
        self.assertEqual(by_id["b-larger"].conflict_existing_id, "")
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["duplicate_recycled"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(client.moves, [(("b-larger",), "movie")])
        self.assertEqual(client.deleted, ["a-smaller"])
        self.assertEqual(client.tree["source"], [])

    def test_batch_winner_failure_preserves_loser_in_either_input_order(self):
        for winner_first in (False, True):
            with self.subTest(winner_first=winner_first), isolated_test_database():
                organizer, client = self._duplicate_fixture()
                loser = client.tree["source"][0]
                winner = GuangYaFile(
                    "winner", "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-WINNER.mkv",
                    False, 3000, "winner-etag", "source",
                )
                client.tree["source"] = [winner, loser] if winner_first else [loser, winner]
                client.tree["movie"] = []
                before = db.latest_organize_log_id()

                with patch.object(client, "move", side_effect=RuntimeError("winner move failed")):
                    plans, stats = organizer.organize(
                        "source", self._rules(), dry_run=False, post_actions=False,
                    )

                self.assertEqual(stats["moved"], 0)
                self.assertEqual(stats["failed"], 1)
                self.assertGreaterEqual(stats["skipped"], 1)
                self.assertEqual(stats.get("duplicate_recycled", 0), 0)
                self.assertEqual(client.deleted, [])
                self.assertEqual(client._find("incoming")[0], "source")
                self.assertEqual(client._find("winner")[0], "source")
                self.assertNotIn("recycled", [plan.action for plan in plans])
                rows = {row["file_id"]: row for row in db.list_organize_logs_after(before)}
                self.assertEqual(rows["incoming"]["status"], "skipped")
                self.assertEqual(rows["winner"]["status"], "failed")
                self.assertEqual(db.list_organize_delete_audits(rows["incoming"]["id"]), [])

    def test_files_already_in_target_are_never_recycled(self):
        organizer, client = self._duplicate_fixture()
        incoming = client.tree["source"].pop()
        incoming.parent_id = "movie"
        client.tree["movie"].append(incoming)
        before = db.latest_organize_log_id()

        plans, stats = organizer.organize(
            "movie", self._rules(), dry_run=False, post_actions=False,
        )

        self.assertEqual(len(plans), 2)
        self.assertTrue(all(plan.conflict_decision == "already_organized" for plan in plans))
        self.assertTrue(all(plan.action == "skip" for plan in plans))
        self.assertEqual(stats["skipped"], 2)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(stats.get("duplicate_recycled", 0), 0)
        self.assertEqual(client.deleted, [])
        self.assertEqual(client.moves, [])
        self.assertEqual(client.renames, [])
        self.assertCountEqual([item.file_id for item in client.tree["movie"]], ["incoming", "existing"])
        self.assertTrue(all(row["status"] == "skipped" for row in db.list_organize_logs_after(before)))

    def test_duplicate_cleanup_rechecks_real_target_after_preview(self):
        for target_change in ("removed", "smaller", "different_variant"):
            with self.subTest(target_change=target_change), isolated_test_database():
                organizer, client = self._duplicate_fixture()
                before = db.latest_organize_log_id()
                original_execute = organizer._run_execution_stage

                def change_after_preview(*args, **kwargs):
                    existing = client.tree["movie"][0]
                    if target_change == "removed":
                        client.tree["movie"] = []
                    elif target_change == "smaller":
                        existing.size = 100
                    else:
                        client.tree["movie"] = [GuangYaFile(
                            "external-dovi", "Variant.Movie.2026.2160p.DoVi.DDP5.1.x265-OLD.mkv",
                            False, 2000, "external-dovi-etag", "movie",
                        )]
                    return original_execute(*args, **kwargs)

                with patch.object(organizer, "_run_execution_stage", side_effect=change_after_preview):
                    plans, stats = organizer.organize(
                        "source", self._rules(), dry_run=False, post_actions=False,
                    )

                self.assertEqual(plans[0].conflict_decision, "skip")
                self.assertEqual(plans[0].action, "skip")
                self.assertEqual(stats["skipped"], 1)
                self.assertEqual(stats["failed"], 1)
                self.assertEqual(stats["duplicate_cleanup_failed"], 1)
                self.assertEqual(stats.get("duplicate_recycled", 0), 0)
                self.assertEqual(client.deleted, [])
                self.assertEqual(client._find("incoming")[0], "source")
                rows = db.list_organize_logs_after(before)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "failed")

    def test_duplicate_cleanup_guards_target_and_source_again_before_provider_delete(self):
        from app.modules.organize_correction import OrganizeCorrectionService

        original_prepare = OrganizeCorrectionService._prepare_delete_group
        for changed_file, change in (
            ("existing", "removed"), ("existing", "etag"), ("incoming", "etag"),
            ("movie", "renamed"), ("category", "moved"),
        ):
            with self.subTest(changed_file=changed_file, change=change), isolated_test_database():
                organizer, client = self._duplicate_fixture()
                before = db.latest_organize_log_id()

                def change_after_preflight(service, *args, **kwargs):
                    ordered = original_prepare(service, *args, **kwargs)
                    parent_id, item = client._find(changed_file)
                    if change == "removed":
                        client.tree[parent_id].remove(item)
                    elif change == "renamed":
                        client.rename(changed_file, "Renamed externally")
                    elif change == "moved":
                        unrelated_root = client.create_dir("Unrelated", "0")
                        client.move([changed_file], unrelated_root)
                    else:
                        item.etag = "changed-after-preflight"
                    return ordered

                with patch.object(
                    OrganizeCorrectionService, "_prepare_delete_group",
                    autospec=True, side_effect=change_after_preflight,
                ), patch.object(client, "delete", wraps=client.delete) as delete:
                    plans, stats = organizer.organize(
                        "source", self._rules(), dry_run=False, post_actions=False,
                    )

                delete.assert_not_called()
                self.assertEqual(plans[0].action, "skip")
                self.assertEqual(stats["failed"], 1)
                self.assertEqual(stats["duplicate_cleanup_failed"], 1)
                self.assertEqual(stats.get("duplicate_recycled", 0), 0)
                self.assertEqual(client._find("incoming")[0], "source")
                rows = db.list_organize_logs_after(before)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "failed")
                audits = db.list_organize_delete_audits(rows[0]["id"])
                self.assertEqual(len(audits), 1)
                self.assertEqual(audits[0]["status"], "blocked")
                self.assertEqual(audits[0]["replacement_file_id"], "existing")

    def test_duplicate_cleanup_preserves_shared_companions_and_recycles_exclusive_en_subtitle(self):
        organizer, client = self._duplicate_fixture()
        mib = 1024 * 1024
        incoming = client.tree["source"][0]
        incoming.size = 2 * mib
        client.tree["movie"][0].size = 8 * mib
        shared_stem = "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-SHARED"
        shared_videos = [
            GuangYaFile(f"shared-{ext}", f"{shared_stem}.{ext}", False, size, f"{ext}-etag", "source")
            for ext, size in (("mkv", 2 * mib), ("mp4", 3 * mib))
        ]
        shared_companions = [
            GuangYaFile("shared-subtitle", f"{shared_stem}.srt", False, 50, "shared-sub-etag", "source"),
            GuangYaFile("shared-nfo", f"{shared_stem}.nfo", False, 55, "shared-nfo-etag", "source"),
        ]
        exclusive_stem = incoming.name.rsplit(".", 1)[0]
        exclusive_companions = [
            GuangYaFile("exclusive-en", f"{exclusive_stem}.en.srt", False, 60, "en-etag", "source"),
            GuangYaFile("exclusive-nfo", f"{exclusive_stem}.nfo", False, 70, "nfo-etag", "source"),
            GuangYaFile("exclusive-poster", f"{exclusive_stem}.poster.jpg", False, 80, "poster-etag", "source"),
        ]
        filtered_stem = "Variant.Movie.2026.2160p.SDR.DDP5.1.x265-FILTERED"
        filtered_shared_files = [
            GuangYaFile("filtered-large", f"{filtered_stem}.mkv", False, 2 * mib, "filtered-large-etag", "source"),
            GuangYaFile("filtered-small", f"{filtered_stem}.mp4", False, mib // 2, "filtered-small-etag", "source"),
            GuangYaFile("filtered-shared-nfo", f"{filtered_stem}.nfo", False, 90, "filtered-nfo-etag", "source"),
        ]
        client.tree["source"] = [
            *shared_videos, incoming, *shared_companions, *exclusive_companions, *filtered_shared_files,
        ]
        before = db.latest_organize_log_id()

        plans, stats = organizer.organize(
            "source", self._rules(clean_empty=False, small_file_mb=1), dry_run=False, post_actions=False,
        )

        self.assertNotIn("filtered-small", [plan.file_id for plan in plans])
        self.assertIs(stats["scan_complete"], True)
        self.assertEqual(stats["scan_errors"], [])
        self.assertEqual(stats["moved"], 0)
        self.assertEqual(stats["skipped"], 5)
        self.assertEqual(stats["duplicate_recycled"], 4)
        self.assertEqual(stats["failed"], 0)
        self.assertTrue(all(plan.action == "recycled" for plan in plans))
        self.assertCountEqual(client.deleted, [
            "shared-mkv", "shared-mp4", "incoming", "exclusive-en", "exclusive-nfo", "exclusive-poster",
            "filtered-large",
        ])
        self.assertCountEqual([item.file_id for item in client.tree["source"]], [
            "shared-subtitle", "shared-nfo", "filtered-small", "filtered-shared-nfo",
        ])
        self.assertEqual(client._find("existing")[0], "movie")
        rows = db.list_organize_logs_after(before)
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row["status"] == "deleted" for row in rows))
        items = [item for row in rows for item in db.list_organize_log_items(row["id"])]
        self.assertCountEqual([item["file_id"] for item in items], client.deleted)
        self.assertTrue(all(item["status"] == "deleted" for item in items))

    def test_duplicate_cleanup_stops_remaining_deletes_when_source_gains_companion_sharer(self):
        organizer, client = self._duplicate_fixture()
        stem = client.tree["source"][0].name.rsplit(".", 1)[0]
        client.tree["source"].extend([
            GuangYaFile("exclusive-nfo", f"{stem}.nfo", False, 70, "nfo-etag", "source"),
            GuangYaFile("exclusive-poster", f"{stem}.poster.jpg", False, 80, "poster-etag", "source"),
        ])
        original_delete = client.delete

        def add_sharer_after_first_delete(file_ids):
            result = original_delete(file_ids)
            client.tree["source"].append(GuangYaFile(
                "external-sharer", f"{stem}.mp4", False, 500, "external-sharer-etag", "source",
            ))
            return result

        before = db.latest_organize_log_id()
        with patch.object(client, "delete", side_effect=add_sharer_after_first_delete) as delete:
            plans, stats = organizer.organize(
                "source", self._rules(), dry_run=False, post_actions=False,
            )

        self.assertEqual(delete.call_count, 1)
        self.assertEqual(len(client.deleted), 1)
        self.assertIn(client.deleted[0], {"exclusive-nfo", "exclusive-poster"})
        self.assertEqual(client._find("incoming")[0], "source")
        self.assertEqual(client._find("external-sharer")[0], "source")
        self.assertEqual(client._find("existing")[0], "movie")
        self.assertEqual(plans[0].action, "skip")
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["duplicate_cleanup_failed"], 1)
        self.assertEqual(stats.get("duplicate_recycled", 0), 0)
        rows = db.list_organize_logs_after(before)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "partial_failed")
        self.assertRegex(rows[0]["error"], "共[享用]")
        audits = db.list_organize_delete_audits(rows[0]["id"])
        self.assertCountEqual([audit["status"] for audit in audits], ["success", "blocked"])
        items = db.list_organize_log_items(rows[0]["id"])
        self.assertEqual([item["file_id"] for item in items if item["status"] == "deleted"], client.deleted)

    def test_duplicate_cleanup_reports_provider_failures_and_partial_deletion(self):
        for failure_mode in ("exception", "false", "partial", "rejected"):
            with self.subTest(failure_mode=failure_mode), isolated_test_database():
                organizer, client = self._duplicate_fixture()
                if failure_mode == "partial":
                    stem = client.tree["source"][0].name.rsplit(".", 1)[0]
                    client.tree["source"].append(GuangYaFile(
                        "exclusive-en", f"{stem}.en.srt", False, 60, "en-etag", "source",
                    ))
                original_delete = client.delete

                def fail_video_delete(file_ids):
                    if "incoming" in file_ids:
                        if failure_mode == "false":
                            return False
                        if failure_mode == "rejected":
                            raise GuangYaWriteRejected("delete", code="denied")
                        raise RuntimeError("provider recycle response lost")
                    return original_delete(file_ids)

                before = db.latest_organize_log_id()
                operation_token = f"organize-duplicate-{failure_mode}"
                with patch.object(client, "delete", side_effect=fail_video_delete) as delete:
                    plans, stats = organizer.organize(
                        "source", self._rules(), dry_run=False, post_actions=False,
                        operation_token=operation_token,
                    )

                self.assertEqual(delete.call_count, 2 if failure_mode == "partial" else 1)
                self.assertEqual(stats["skipped"], 1)
                self.assertEqual(stats["failed"], 1)
                self.assertEqual(stats["duplicate_cleanup_failed"], 1)
                self.assertEqual(stats.get("duplicate_recycled", 0), 0)
                self.assertEqual(plans[0].action, "skip")
                self.assertEqual(client._find("incoming")[0], "source")
                self.assertEqual(client._find("existing")[0], "movie")
                self.assertEqual(client.deleted, ["exclusive-en"] if failure_mode == "partial" else [])
                rows = db.list_organize_logs_after(before)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "failed" if failure_mode == "rejected" else "partial_failed")
                self.assertEqual(rows[0]["operation_token"], operation_token)
                audits = db.list_organize_delete_audits(rows[0]["id"])
                self.assertEqual({row["file_id"]: row["status"] for row in audits}, {
                    "incoming": "failed" if failure_mode == "rejected" else "interrupted", **({"exclusive-en": "success"} if failure_mode == "partial" else {}),
                })
                items = {item["file_id"]: item["status"] for item in db.list_organize_log_items(rows[0]["id"])}
                self.assertNotEqual(items["incoming"], "deleted")
                if failure_mode == "partial":
                    self.assertEqual(items["exclusive-en"], "deleted")


    def test_multi_episode_execution_reuses_chain_but_rechecks_shared_season_per_plan(self):
        episodes = [
            GuangYaFile(
                f"episode-{number}",
                f"Better.Show.2021.S03E{number:02d}.1080p.WEB-DL.H264.AAC.mkv",
                False, 1000 + number, f"etag-{number}", "source",
            )
            for number in range(1, 4)
        ]
        placeholder = GuangYaFile("placeholder", "placeholder.txt", False, 1)
        client = _TvVariantTreeClient(episodes[0], placeholder)
        client.tree["source"] = episodes
        client.tree["season"] = []
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _TvVariantScraper()))

        plans, stats = organizer.organize(
            "source", self._rules(), dry_run=False, post_actions=False
        )

        self.assertTrue(all(
            plan.target_path == (
                "动漫/Better Show (2021) {tmdb-113256}/Season 3"
            )
            for plan in plans
        ))
        self.assertEqual(stats["moved"], 3)
        self.assertEqual(stats["skipped"], 0)
        self.assertEqual(stats["target_dir_refreshes"], 3)
        self.assertEqual(client.list_calls.count("target"), 2)
        self.assertEqual(client.list_calls.count("category"), 2)
        self.assertEqual(client.list_calls.count("show"), 2)
        self.assertEqual(client.list_calls.count("season"), 4)

    def test_versioned_target_inventory_avoids_relisting_unchanged_shared_season(self):
        episodes = [
            GuangYaFile(
                f"versioned-{number}",
                f"Better.Show.2021.S03E{number:02d}.1080p.WEB-DL.H264.AAC.mkv",
                False, 1000 + number, f"etag-{number}", "source",
            )
            for number in range(1, 4)
        ]
        placeholder = GuangYaFile("placeholder", "placeholder.txt", False, 1)
        client = _VersionedTvVariantTreeClient(episodes[0], placeholder)
        client.tree["source"] = episodes
        client.tree["season"] = []
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _TvVariantScraper()))

        _plans, stats = organizer.organize(
            "source", self._rules(), dry_run=False, post_actions=False,
        )

        self.assertEqual(stats["moved"], 3)
        self.assertEqual(client.list_calls.count("season"), 1)
        self.assertEqual(int(stats.get("target_dir_refreshes", 0) or 0), 0)
        self.assertGreaterEqual(stats.get("target_inventory_cache_hits", 0), 3)
        self.assertGreaterEqual(stats.get("target_revision_checkpoints", 0), 3)

    def test_versioned_target_inventory_refreshes_on_external_revision_change(self):
        first = GuangYaFile(
            "versioned-1",
            "Better.Show.2021.S03E01.1080p.WEB-DL.H264.AAC.mkv",
            False, 1000, "etag-1", "source",
        )
        second = GuangYaFile(
            "versioned-2",
            "Better.Show.2021.S03E02.1080p.WEB-DL.H264.AAC.mkv",
            False, 1000, "etag-2", "source",
        )
        external = GuangYaFile(
            "versioned-external-2",
            "Better.Show.2021.S03E02.2160p.WEB-DL.H265.AAC.mkv",
            False, 10000, "external-etag", "season",
        )
        placeholder = GuangYaFile("placeholder", "placeholder.txt", False, 1)
        client = _VersionedTvVariantTreeClient(first, placeholder)
        client.tree["source"] = [first, second]
        client.tree["season"] = []
        original_file_info = client.file_info
        season_checks = 0

        def file_info_with_external_change(file_id):
            nonlocal season_checks
            if file_id == "season":
                season_checks += 1
                if season_checks == 5:
                    client.tree["season"].append(external)
                    client.season_revision += 1
            return original_file_info(file_id)

        client.file_info = file_info_with_external_change
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _TvVariantScraper()))
        plans, stats = organizer.organize(
            "source", self._rules(keep_multi_versions=False),
            dry_run=False, post_actions=False,
        )

        by_id = {plan.file_id: plan for plan in plans}
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(stats["skipped"], 1)
        # 两次库存读取之外，自动回收还会独立复核归档保留方。
        self.assertEqual(client.list_calls.count("season"), 5)
        self.assertEqual(stats.get("target_revision_mismatches"), 1)
        self.assertEqual(by_id["versioned-2"].conflict_decision, "skip")
        self.assertEqual(by_id["versioned-2"].action, "recycled")
        self.assertEqual(stats["duplicate_recycled"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(client.deleted, ["versioned-2"])
        self.assertEqual(client._find("versioned-external-2")[0], "season")

    def test_target_inventory_retries_when_revision_changes_during_first_refresh(self):
        incoming = GuangYaFile(
            "unstable-incoming",
            "Better.Show.2021.S03E01.1080p.WEB-DL.H264.AAC.mkv",
            False, 1000, "incoming-etag", "source",
        )
        external = GuangYaFile(
            "unstable-external",
            "Better.Show.2021.S03E01.2160p.WEB-DL.H265.AAC.mkv",
            False, 10000, "external-etag", "season",
        )
        placeholder = GuangYaFile("placeholder", "placeholder.txt", False, 1)
        client = _VersionedTvVariantTreeClient(incoming, placeholder)
        client.tree["source"] = [incoming]
        client.tree["season"] = []
        original_file_info = client.file_info
        season_checks = 0

        def file_info_with_change_during_refresh(file_id):
            nonlocal season_checks
            if file_id == "season":
                season_checks += 1
                if season_checks == 2:
                    client.tree["season"].append(external)
                    client.season_revision += 1
            return original_file_info(file_id)

        client.file_info = file_info_with_change_during_refresh
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _TvVariantScraper()))
        plans, stats = organizer.organize(
            "source", self._rules(keep_multi_versions=False),
            dry_run=False, post_actions=False,
        )

        self.assertEqual(stats["moved"], 0)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(client.list_calls.count("season"), 5)
        self.assertEqual(stats.get("target_inventory_unstable_retries"), 1)
        self.assertEqual(plans[0].conflict_decision, "skip")
        self.assertEqual(client._find("unstable-external")[0], "season")
        self.assertEqual(plans[0].action, "recycled")
        self.assertEqual(stats["duplicate_recycled"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(client.deleted, ["unstable-incoming"])

    def test_task_conflict_loader_refreshes_after_external_target_removal(self):
        incoming = GuangYaFile(
            "refresh-incoming",
            "Better.Show.2021.S03E02.1080p.WEB-DL.H264.AAC.mkv",
            False, 1000, "incoming-etag", "source",
        )
        existing = GuangYaFile(
            "refresh-existing",
            "Better.Show.2021.S03E02.2160p.WEB-DL.H265.AAC.mkv",
            False, 10000, "existing-etag", "season",
        )
        client = _VersionedTvVariantTreeClient(incoming, existing)
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _TvVariantScraper()))
        runtime = OrganizeTaskRuntime()
        context = OrganizeContext(
            source_dir_id="source",
            dry_run=False,
            post_actions=False,
            task_runtime=runtime,
        )
        stats = organizer._initial_stats()
        loader, _history_loader = organizer._task_conflict_loaders(
            context, self._rules(keep_multi_versions=False), stats,
        )
        plan = OrganizePlan(
            file_id=incoming.file_id,
            original_name=incoming.name,
            original_path=f"/{incoming.name}",
            original_parent_id="source",
            target_path="动漫/Better Show (2021) {tmdb-113256}/Season 3",
        )

        target_id, first_files, _first_evidence = loader(plan)
        self.assertEqual(target_id, "season")
        self.assertEqual([item.file_id for item in first_files], ["refresh-existing"])

        client.tree["season"] = []
        client.season_revision += 1
        target_id, second_files, _second_evidence = loader(plan)

        self.assertEqual(target_id, "season")
        self.assertEqual(second_files, [])
        self.assertEqual(client.list_calls.count("season"), 2)
        self.assertEqual(stats.get("target_revision_mismatches"), 1)

    def test_shared_season_recheck_observes_external_conflict_before_second_episode(self):
        first = GuangYaFile(
            "episode-1",
            "Better.Show.2021.S03E01.1080p.WEB-DL.H264.AAC.mkv",
            False, 1000, "etag-1", "source",
        )
        second = GuangYaFile(
            "episode-2",
            "Better.Show.2021.S03E02.1080p.WEB-DL.H264.AAC.mkv",
            False, 1000, "etag-2", "source",
        )
        external = GuangYaFile(
            "external-2",
            "Better.Show.2021.S03E02.2160p.WEB-DL.H265.AAC.mkv",
            False, 10000, "external-etag", "season",
        )
        placeholder = GuangYaFile("placeholder", "placeholder.txt", False, 1)
        client = _TvVariantTreeClient(first, placeholder)
        client.tree["source"] = [first, second]
        client.tree["season"] = []
        original_list_dir = client.list_dir
        season_reads = 0

        def list_dir_with_external_change(parent_id="0"):
            nonlocal season_reads
            if parent_id == "season":
                season_reads += 1
                if season_reads == 3:
                    client.tree["season"].append(external)
            return original_list_dir(parent_id)

        client.list_dir = list_dir_with_external_change
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _TvVariantScraper()))
        plans, stats = organizer.organize(
            "source", self._rules(keep_multi_versions=False),
            dry_run=False, post_actions=False,
        )

        by_id = {plan.file_id: plan for plan in plans}
        self.assertEqual(season_reads, 6)
        self.assertEqual(stats["moved"], 1)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["failed"], 0)
        self.assertEqual(client.moves, [(("episode-1",), "season")])
        self.assertEqual(by_id["episode-2"].conflict_decision, "skip")
        self.assertEqual(by_id["episode-2"].action, "recycled")
        self.assertEqual(stats["duplicate_recycled"], 1)
        self.assertEqual(client.deleted, ["episode-2"])
        self.assertIn("保留现有版本", by_id["episode-2"].conflict_note)
        self.assertEqual(client._find("external-2")[0], "season")



class MultiVersionConfigApiTests(IsolatedDatabaseTestCase):
    def setUp(self):
        self.client = TestClient(create_app(), raise_server_exceptions=False)
        login_page = self.client.get("/login")
        username, password = web_credentials()
        response = self.client.post(
            "/login",
            data={
                "csrf_token": self._csrf(login_page.text),
                "username": username,
                "password": password,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        page = self.client.get("/organize")
        self.headers = {"X-CSRF-Token": self._csrf(page.text)}

    def tearDown(self):
        self.client.close()

    @staticmethod
    def _csrf(html):
        match = re.search(r'name="csrf_token" (?:content|value)="([^"]+)"', html)
        if not match:
            raise AssertionError("页面未输出 CSRF Token")
        return match.group(1)

    def test_rules_page_renders_extension_tag_editors_and_recommended_defaults(self):
        response = self.client.get("/organize-rules")
        self.assertEqual(response.status_code, 200, response.text)
        html = response.text
        self.assertIn('data-extension-editor="video"', html)
        self.assertIn('data-extension-editor="metadata"', html)
        self.assertIn('data-key="GY_ORGANIZE_VIDEO_EXTS"', html)
        self.assertIn('data-key="GY_ORGANIZE_METADATA_EXTS"', html)
        self.assertIn('data-extension-value="m4v"', html)
        self.assertIn('data-extension-value="vtt"', html)
        self.assertIn('aria-label="移除 m4v"', html)
        self.assertIn('aria-label="移除 vtt"', html)
        self.assertIn('class="form-row organize-ext-row"', html)
        organize_css = Path('app/static/css/organize.css').read_text(encoding='utf-8')
        self.assertIn('flex:1 1 240px', organize_css)
        self.assertIn('width:min(760px,64%)', organize_css)
        self.assertIn("GY_ORGANIZE_CONFLICT_STRATEGY", html)
        self.assertIn('data-key="GY_ORGANIZE_AUTOMATIC_MATCH_PRESET"', html)
        self.assertEqual(self.client.get("/api/config").json()["GY_ORGANIZE_AUTOMATIC_MATCH_PRESET"], "balanced")
        self.assertNotIn('placeholder="mkv,mp4,ts,m2ts,avi"', html)


    def test_automatic_match_preset_is_validated_and_saved(self):
        with patch("app.routes.api.config.set_and_save") as save:
            response = self.client.post(
                "/api/config",
                json={"GY_ORGANIZE_AUTOMATIC_MATCH_PRESET": "aggressive"},
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            save.call_args.args[0]["GY_ORGANIZE_AUTOMATIC_MATCH_PRESET"],
            "aggressive",
        )

        invalid = self.client.post(
            "/api/config",
            json={"GY_ORGANIZE_AUTOMATIC_MATCH_PRESET": "unsafe"},
            headers=self.headers,
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("必须是以下预设之一", invalid.text)

    def test_full_organize_page_config_payload_accepts_multiversion_keys(self):
        html = (Path("app/templates/organize.html").read_text(encoding="utf-8") + Path("app/static/js/organize.js").read_text(encoding="utf-8") + Path("app/static/css/organize.css").read_text(encoding="utf-8"))
        payload = {key: "" for key in set(re.findall(r'data-key="([^"]+)"', html))}
        payload.update({
            "GY_ORGANIZE_KEEP_MULTI_VERSIONS": "1",
            "GY_ORGANIZE_KEEP_REMUX_VARIANT": "1",
            "GY_ORGANIZE_AUTOMATIC_MATCH_PRESET": "balanced",
            # 空 Cron 会被通用保存拒绝；整页提交时它总带有效计划。
            "GY_ORGANIZE_SCHEDULE_CRON": "0 4 * * *",
        })

        with patch("app.routes.api.config.set_and_save") as save:
            response = self.client.post("/api/config", json=payload, headers=self.headers)

        self.assertEqual(response.status_code, 200, response.text)
        saved = save.call_args.args[0]
        self.assertEqual(saved["GY_ORGANIZE_KEEP_MULTI_VERSIONS"], "1")
        self.assertEqual(saved["GY_ORGANIZE_KEEP_REMUX_VARIANT"], "1")
        self.assertIn("mkv", saved["GY_ORGANIZE_VIDEO_EXTS"].split(","))
        self.assertIn("nfo", saved["GY_ORGANIZE_METADATA_EXTS"].split(","))

    def test_organize_extensions_are_canonicalized_and_validated(self):
        with patch("app.routes.api.config.set_and_save") as save:
            response = self.client.post(
                "/api/config",
                json={
                    "GY_ORGANIZE_VIDEO_EXTS": ".MKV， mp4 mkv",
                    "GY_ORGANIZE_METADATA_EXTS": ".NFO, srt",
                },
                headers=self.headers,
            )
        self.assertEqual(response.status_code, 200, response.text)
        saved = save.call_args.args[0]
        self.assertEqual(saved["GY_ORGANIZE_VIDEO_EXTS"], "mkv,mp4")
        self.assertEqual(saved["GY_ORGANIZE_METADATA_EXTS"], "nfo,srt")

        invalid = self.client.post(
            "/api/config", json={"GY_ORGANIZE_VIDEO_EXTS": "mkv,*.exe"},
            headers=self.headers,
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("无效扩展名", invalid.text)

        overlap = self.client.post(
            "/api/config",
            json={
                "GY_ORGANIZE_VIDEO_EXTS": "mkv,mp4",
                "GY_ORGANIZE_METADATA_EXTS": "nfo,mkv",
            },
            headers=self.headers,
        )
        self.assertEqual(overlap.status_code, 400)
        self.assertIn("不能重复", overlap.text)

    def test_retired_media_naming_scope_is_rejected(self):
        response = self.client.post(
            "/api/config", json={"MEDIA_NAMING_SCOPE": "guangya"},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("不允许", response.text)

    def test_retired_naming_and_probe_settings_are_rejected_and_hidden(self):
        retired = {
            "MEDIA_NAMING_SCOPE": "guangya",
            "GY_ORGANIZE_RENAME": "0",
            "GY_ORGANIZE_MEDIAINFO": "0",
            "GY_ORGANIZE_MEDIA_PROBE_ENABLED": "0",
            "GY_ORGANIZE_MEDIA_PROBE_TIMEOUT_SECONDS": "120",
            "MEDIA_MOVIE_DIR_TEMPLATE": "legacy",
            "MEDIA_MOVIE_TEMPLATE": "legacy",
            "MEDIA_SHOW_DIR_TEMPLATE": "legacy",
            "MEDIA_TV_TEMPLATE": "legacy",
        }
        with patch("app.routes.api.config.all_items", return_value=retired):
            response = self.client.get("/api/config")
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        for key in retired:
            self.assertNotIn(key, payload)
            rejected = self.client.post(
                "/api/config", json={key: retired[key]}, headers=self.headers,
            )
            self.assertEqual(rejected.status_code, 400, rejected.text)
            self.assertIn(key, rejected.text)

    def test_blank_or_invalid_extension_text_falls_back_to_defaults(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=cast(TMDBScraper, object()))
        self.assertIn("mkv", organizer._parse_exts(" , ", {"mkv"}))
        self.assertEqual(organizer._parse_exts("...", {"mkv"}), {"mkv"})
        self.assertEqual(media_role("subtitle.zh.vtt"), "subtitle")
        self.assertEqual(media_role("subtitle.sup"), "subtitle")

    def test_preview_api_serializes_the_production_variant_decision(self):
        plan = OrganizePlan(
            file_id="incoming",
            original_name="Movie.DoVi.mkv",
            original_path="incoming",
            match=MatchResult(
                tmdb_id="123", title="Movie", year="2026", media_type="movie"
            ),
            new_name="Movie.DoVi.mkv",
            base_name="Movie.mkv",
            target_path="电影/Movie {tmdb-123}",
            variant_label="DoVi / NonAtmos",
            variant_suffix="DoVi.NonAtmos",
            conflict_decision="coexist",
            conflict_note="不同版本允许共存；同版本仍按冲突策略处理",
        )
        organizer = Mock()
        organizer.organize.return_value = ([plan], {"total": 1, "matched": 1})

        with patch("app.modules.organize_service.Organizer", return_value=organizer):
            response = self.client.post(
                "/api/guangya/organize/preview",
                json={
                    "source_dirs": [
                        {"id": "source", "name": "源"},
                        {"id": "nested-source", "name": "嵌套源"},
                    ],
                    "rules": {},
                },
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200, response.text)
        rendered = response.json()["plans"][0]
        self.assertEqual(rendered["variant_label"], "DoVi / NonAtmos")
        self.assertEqual(rendered["variant_suffix"], "DoVi.NonAtmos")
        self.assertEqual(rendered["conflict_decision"], "coexist")
        self.assertIn("同版本仍按冲突策略处理", rendered["conflict_note"])
        self.assertEqual(organizer.organize.call_count, 2)
        self.assertEqual(organizer.close.call_count, 2)
        for call in organizer.organize.call_args_list:
            self.assertEqual(
                call.kwargs["protected_source_ids"],
                {"source", "nested-source"},
            )

    def test_preview_api_closes_organizer_when_preview_fails(self):
        organizer = Mock()
        organizer.organize.side_effect = RuntimeError("private preview failure")

        with patch("app.modules.organize_service.Organizer", return_value=organizer):
            response = self.client.post(
                "/api/guangya/organize/preview",
                json={
                    "source_dirs": [{"id": "source", "name": "源"}],
                    "rules": {},
                },
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 500)
        self.assertNotIn("private preview failure", response.text)
        organizer.close.assert_called_once_with()


class MultiVersionUiTests(unittest.TestCase):
    def test_organize_page_exposes_stable_multiversion_controls_and_preview_copy(self):
        html = (Path("app/templates/organize.html").read_text(encoding="utf-8") + Path("app/static/js/organize.js").read_text(encoding="utf-8") + Path("app/static/css/organize.css").read_text(encoding="utf-8"))

        self.assertIn('id="r_keep_multi" data-key="GY_ORGANIZE_KEEP_MULTI_VERSIONS"', html)
        self.assertIn('id="r_keep_remux" data-key="GY_ORGANIZE_KEEP_REMUX_VARIANT"', html)
        self.assertIn("DoVi / 标准版、Atmos / 非 Atmos", html)
        self.assertIn("Remux / Encode", html)
        self.assertNotIn("keep_multi_versions:bool('r_keep_multi')", html)
        self.assertNotIn("keep_remux_variant:bool('r_keep_remux')", html)
        self.assertIn("fillConfigFields(workspace,config)", html)
        self.assertIn("saveAppConfig(workspace)", html)
        self.assertIn("版本分类", html)
        self.assertIn("同版本仍按冲突策略处理", html)
        self.assertIn("plan.variant_label", html)
        self.assertIn("plan.variant_suffix", html)
        self.assertIn("plan.conflict_note", html)
        self.assertIn("document.getElementById('r_keep_remux').disabled=!keepMulti", html)
        self.assertNotIn("document.getElementById('keepRemuxRow').hidden", html)


if __name__ == "__main__":
    unittest.main()
