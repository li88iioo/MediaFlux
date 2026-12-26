"""成人内容番号识别与 MetaTube 整理链路聚焦回归测试。"""
from __future__ import annotations

from tests.support import assert_present

from requests import Session

from typing import cast
from app.clients.guangya import GuangYaClient

import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import requests

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app.clients.guangya import GuangYaFile
from app.modules.directory_scrape import DirectoryScrapeService, FixedMatchScraper
from app.modules.local_media_service import LocalMediaService
from app.modules.naming import build_context, movie_part_position
from app.modules.nsfw import (
    MetaTubeClient,
    MetaTubeDetailError,
    MetaTubeError,
    MetaTubeMetadata,
    NsfwRecognizer,
    build_clean_title_candidate,
    clean_nsfw_archive_title,
    clean_nsfw_release_text,
    clear_nsfw_cache,
    extract_nsfw_identifier,
    extract_nsfw_multipart,
    validate_category_name,
)
from app.modules.organize import (
    OrganizePlan,
    Organizer,
    OrganizeRules,
    organize_rules_snapshot,
    organize_rules_snapshot_changes,
    restore_organize_rules_snapshot,
)
from app.modules.organize_correction import OrganizeCorrectionService
from app.modules.scraper import Candidate, MatchResult, TMDBScraper
from app.routes.api import _validate_nsfw_organize_updates
from tests.support import IsolatedDatabaseTestCase, isolated_test_database


class OrganizeRulesSnapshotTests(unittest.TestCase):
    def test_notification_changes_and_equivalent_source_json_do_not_invalidate_rules(self):
        rules = OrganizeRules(nsfw_source_ids='["a", "b"]')
        current = replace(
            rules, notify_enabled=False, library_notify=False,
            strm_detail_notify=False, nsfw_source_ids='["b","a"]',
        )
        self.assertEqual(organize_rules_snapshot_changes(organize_rules_snapshot(rules), current), [])
        restored = restore_organize_rules_snapshot(organize_rules_snapshot(rules), trusted_rules=current)
        self.assertFalse(restored.notify_enabled)
        self.assertFalse(restored.library_notify)
        self.assertFalse(restored.strm_detail_notify)

    def test_threshold_change_revalidates_only_frozen_files(self):
        snapshot = organize_rules_snapshot(OrganizeRules(small_file_mb=10))
        current = OrganizeRules(small_file_mb=100)
        for size, allowed in ((101 * 1024**2, True), (100 * 1024**2, True),
                              (99 * 1024**2, False), (0, False), (None, False)):
            with self.subTest(size=size):
                changes = organize_rules_snapshot_changes(snapshot, current, files=[{"size": size}])
                self.assertEqual(changes, [] if allowed else ["small_file_mb"])
        for files in (None, []):
            with self.subTest(files=files):
                self.assertEqual(organize_rules_snapshot_changes(snapshot, current, files=files), ["small_file_mb"])
        self.assertEqual(organize_rules_snapshot_changes(snapshot, current, files=[
            {"size": 200 * 1024**2}, {"size": 20 * 1024**2},
        ]), ["small_file_mb"])

    def test_lower_threshold_keeps_frozen_scope_but_other_execution_changes_still_block(self):
        rules = OrganizeRules(small_file_mb=100)
        snapshot = organize_rules_snapshot(rules)
        files = [{"size": 200 * 1024**2}]
        self.assertEqual(organize_rules_snapshot_changes(snapshot, replace(rules, small_file_mb=0), files=files), [])
        changes = (
            ("target_dir_id", replace(rules, target_dir_id="other")),
            ("conflict_strategy", replace(rules, conflict_strategy=3)),
            ("nsfw_enabled", replace(rules, nsfw_enabled=True)),
            ("nsfw_source_ids", replace(rules, nsfw_source_ids='["different"]')),
            ("clean_empty", replace(rules, clean_empty=False)),
            ("nsfw_category_name", replace(rules, nsfw_category_name="other")),
        )
        for key, changed in changes:
            with self.subTest(key=key):
                self.assertEqual(organize_rules_snapshot_changes(
                    snapshot, replace(changed, small_file_mb=10), files=files,
                ), [key])

    def test_invalid_or_incomplete_rule_snapshot_is_not_treated_as_unchanged(self):
        rules = OrganizeRules()
        self.assertEqual(organize_rules_snapshot_changes(None, rules), ["rules_snapshot"])
        snapshot = organize_rules_snapshot(rules)
        del snapshot["conflict_strategy"]
        self.assertEqual(organize_rules_snapshot_changes(snapshot, rules), ["conflict_strategy"])

    def test_snapshot_excludes_server_secret_and_restore_uses_trusted_value(self):
        rules = OrganizeRules(
            target_dir_id="archive", nsfw_enabled=True, nsfw_exclusive=True,
            nsfw_metatube_token="server-secret", nsfw_category_name="成人内容",
        )

        snapshot = organize_rules_snapshot(rules)

        self.assertNotIn("nsfw_metatube_token", snapshot)
        self.assertNotIn("server-secret", str(snapshot))
        legacy_or_tampered = {**snapshot, "nsfw_metatube_token": "attacker-secret"}
        restored = restore_organize_rules_snapshot(
            legacy_or_tampered, trusted_rules=rules,
        )
        self.assertEqual(restored.nsfw_metatube_token, "server-secret")
        self.assertFalse(organize_rules_snapshot_changes(legacy_or_tampered, rules))
        changed = replace(rules, nsfw_category_name="其他成人分类")
        self.assertEqual(organize_rules_snapshot_changes(snapshot, changed), ["nsfw_category_name"])


class FakeResponse:
    def __init__(self, payload, *, status_code: int = 200):
        self.payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class NsfwIdentifierTests(unittest.TestCase):
    def test_display_title_does_not_repeat_existing_number_variants(self):
        cases = (
            ("SSIS-001", "SSIS-001 测试标题"),
            ("SSIS-001", "【SSIS001】测试标题"),
            ("SSIS-001", "Best Selection SSIS-001 Special"),
            ("FC2-PPV-123456", "FC2PPV-123456 测试标题"),
            ("1PONDO-012324-001", "012324_001 一本道测试"),
        )
        for number, title in cases:
            with self.subTest(number=number, title=title):
                metadata = MetaTubeMetadata(provider="test", external_id=number, number=number, title=title)
                self.assertEqual(metadata.display_title, title)

    def test_display_title_adds_number_when_title_does_not_contain_it(self):
        metadata = MetaTubeMetadata(provider="test", external_id="ssis001", number="SSIS-001", title="测试标题")
        self.assertEqual(metadata.display_title, "SSIS-001 测试标题")

    def test_extracts_common_identifiers_and_normalizes_variants(self):
        cases = {
            "www.example.com FC2 PPV 1234567 1080p.mp4": "FC2-PPV-1234567",
            "HEYZO_1234_HDR.mkv": "HEYZO-1234",
            "1pondo-012324_001.mp4": "1PONDO-012324-001",
            "ABP 123 x265.mkv": "ABP-123",
            "ssis123.mp4": "SSIS-123",
        }
        for filename, expected in cases.items():
            with self.subTest(filename=filename):
                identifier = extract_nsfw_identifier(filename)
                assert (identifier) is not None
                self.assertEqual(identifier.code, expected)

    def test_dv_prefixed_identifier_survives_dolby_vision_noise_cleanup(self):
        for value, expected in (
            ("489155.com@DV-436-LTX.mp4", "DV-436"),
            ("489155.com@dv-436c-CD2-LTX.mp4", "DV-436"),
            ("DV-1234-LTX.mp4", "DV-1234"),
        ):
            with self.subTest(value=value):
                identifier = assert_present(extract_nsfw_identifier(value))
                self.assertEqual(identifier.code, expected)
                self.assertEqual(clean_nsfw_archive_title(value), expected)
                candidate = assert_present(build_clean_title_candidate(value))
                self.assertEqual(candidate["provider"], "clean_title")
                self.assertEqual(candidate["external_id"], expected)

    def test_dv_catalog_number_requires_a_complete_token(self):
        for value in (
            "Feature.DV.2024.mkv", "Feature.DV-2024.mkv", "Feature.DV.1080p60.mkv",
            "Feature.DV.1920x1080.mkv", "DV-1080p60.mp4", "DV-1920x1080.mp4",
            "Title.4K.DV-1080.HEVC.mkv", "DV-720.mkv", "DV-2160.mkv",
            "DV-436C2.mp4", "DV-436X.mp4", "DV-43600000.mp4",
            "DV.436.mp4", "DV_436.mp4", "DV436.mp4",
        ):
            with self.subTest(value=value):
                self.assertIsNone(extract_nsfw_identifier(value))
                self.assertIsNone(build_clean_title_candidate(value))
                self.assertIsNone(extract_nsfw_multipart(value))

    def test_dv_catalog_number_does_not_take_precedence_over_other_identifiers(self):
        for value, expected in (
            ("DV-436.SSNI596C.mp4", "SSNI-596"),
            ("SSNI-596.DV-436.mp4", "SSNI-596"),
            ("DV-436.091926-001-carib.mp4", "CARIB-091926-001"),
            ("DV-436.LTX-123.mp4", "LTX-123"),
        ):
            with self.subTest(value=value):
                candidate = assert_present(build_clean_title_candidate(value))
                self.assertEqual(candidate["external_id"], expected)

    def test_clean_title_removes_dv_resolution_tags(self):
        for value in (
            "ABP-123.DV.2160p.mkv",
            "ABP-123_DV_1920x1080.mkv",
            "ABP-123.DV-1080p60.mkv",
        ):
            with self.subTest(value=value):
                candidate = assert_present(build_clean_title_candidate(value))
                self.assertEqual(candidate["title"], "ABP-123")

    def test_ltx_release_suffix_keeps_ltx_identifiers_and_title_words(self):
        for value, title in (
            ("LTX-123-LTX.mp4", "LTX-123"),
            ("DV-436_LTX.mkv", "DV-436"),
            ("DV-436.LTX", "DV-436"),
            ("DV-436 [LTX].mp4", "DV-436"),
            ("LTX-123 Notes from LTX Set-LTX.mp4", "LTX-123 Notes from LTX Set"),
            ("LTX-123 Notes from LTX.mp4", "LTX-123 Notes from LTX"),
            ("Notes from LTX.mp4", "Notes from LTX"),
        ):
            with self.subTest(value=value):
                self.assertEqual(clean_nsfw_archive_title(value), title)

    def test_existing_clean_title_candidates_are_validated_against_original_number(self):
        from app.modules.organize_confirmations import (
            _resolve_guangya_confirmation_candidate,
        )

        rules = OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True)
        candidate = {
            "provider": "clean_title", "external_id": "DV-436",
            "media_type": "movie", "title": "旧标题",
        }
        payload = {"directory": "incoming", "files": [{"name": "489155.com@dv-436-LTX.mp4"}]}
        scraper, match, detail, provider = _resolve_guangya_confirmation_candidate(
            payload, candidate, rules,
        )
        self.addCleanup(scraper.close)
        self.assertEqual(provider, "clean_title")
        self.assertEqual((match.external_id, match.title, detail["number"]), ("DV-436",) * 3)

        for value, saved_number in (
            ("DV-436C2.mp4", "DV-436"),
            ("Feature.DV.1080p60.mkv", "DV-1080"),
            ("DV-436.LTX-123.mp4", "DV-436"),
        ):
            with self.subTest(value=value):
                payload["files"] = [{"name": value}]
                with self.assertRaisesRegex(ValueError, "有效番号|番号与待确认文件不一致"):
                    _resolve_guangya_confirmation_candidate(
                        payload, {**candidate, "external_id": saved_number}, rules,
                    )

    def test_attached_c_suffix_is_consistent_across_identifier_cleaning_and_parts(self):
        for name in ("SSNI596C", "ssni596c", "SSNI-596C", "SSNI.596c", "SSNI 596C"):
            with self.subTest(name=name):
                identifier = extract_nsfw_identifier(name + ".mp4")
                self.assertIsNotNone(identifier)
                assert identifier is not None
                self.assertEqual(identifier.code, "SSNI-596")
                self.assertEqual(assert_present(build_clean_title_candidate(name + ".mp4"))["title"], "SSNI-596")
                self.assertIsNone(extract_nsfw_multipart(name + ".mp4"))
                part = extract_nsfw_multipart(name + "_CD2.mp4")
                self.assertIsNotNone(part)
                assert part is not None
                self.assertEqual(part.part_index, 2)
                self.assertEqual(clean_nsfw_archive_title(name + "_CD2.mp4"), "SSNI-596")

    def test_compact_c_suffix_does_not_accept_arbitrary_letters_or_release_noise(self):
        for name in ("SSNI596CUT.mp4", "SSNI596CC.mp4", "SSNI596C7.mp4", "SSNI596XYZ.mp4",
                     "Movie2026C.mp4", "AVC123C.mp4", "1080HEVC123C.mp4"):
            with self.subTest(name=name):
                self.assertIsNone(extract_nsfw_identifier(name))

    def test_identifier_span_preserves_actual_release_spelling_and_ignores_prefix_noise(self):
        for name, code in (("@SSNI596C_CD2.mp4", "SSNI-596"),
                           ("www.example.com@KRI079C_CD2.mp4", "KRI-079"),
                           ("@FC2-1234567_CD2.mp4", "FC2-PPV-1234567"),
                           ("FC2-PPV-1234567C_CD2.mp4", "FC2-PPV-1234567"),
                           ("HEYZO-1234C_CD2.mp4", "HEYZO-1234"),
                           ("1pondo-012324_001C_CD2.mp4", "1PONDO-012324-001"),
                           ("091926-001-carib_CD2.mp4", "CARIB-091926-001"),
                           ("SPSE-91_CD2.mp4", "SPSE-91"),
                           ("C-2962_CD2.mp4", "C-2962"),
                           ("4k2.me@kavr00527_2_8k.mp4", "KAVR-00527")):
            with self.subTest(name=name):
                self.assertEqual(clean_nsfw_archive_title(name), code)
                part = extract_nsfw_multipart(name)
                self.assertIsNotNone(part)
                assert part is not None
                self.assertEqual(part.part_index, 2)

    def test_alphanumeric_prefix_identifiers_feed_clean_title_candidates(self):
        cases = {
            "300MIUM-1474/300MIUM-1474.mp4": "300MIUM-1474",
            "300MIUM-1444.mp4": "300MIUM-1444",
            "300MIUM-1433.mp4": "300MIUM-1433",
            "300MIUM-1415.mp4": "300MIUM-1415",
            "300MIUM-1408.mp4": "300MIUM-1408",
            "300MIUM-1397.mp4": "300MIUM-1397",
            "300MIUM-1327.mp4": "300MIUM-1327",
            "200GANA-3419.mp4": "200GANA-3419",
            "4k688.com@259LUXU-1900.mp4": "259LUXU-1900",
            "259LUXU-1900/259LUXU-1900.mp4": "259LUXU-1900",
            "300MIUM-1999.mp4": "300MIUM-1999",
            "300MIUM-2026.mp4": "300MIUM-2026",
            "200GANA-2099.mp4": "200GANA-2099",
            "4k688.com@T38-073.mp4": "T38-073",
            "t38_073.mp4": "T38-073",
            "T28-001.mp4": "T28-001",
            "T38-1999.mp4": "T38-1999",
            "T38-073C_CD2.mp4": "T38-073",
            "hhd800.com@SPSE-91.mp4": "SPSE-91",
            "SPSE-91C.mp4": "SPSE-91",
            "hhd800.com@GRET-51.mp4": "GRET-51",
            "hhd800.com@C-2962.mp4": "C-2962",
            "091926-001-carib.mp4": "CARIB-091926-001",
            "4k2.me@kavr00527_1_8k.mp4": "KAVR-00527",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                identifier = extract_nsfw_identifier(value)
                assert (identifier) is not None
                self.assertEqual(identifier.code, expected)
                candidate = build_clean_title_candidate(value.rsplit("/", 1)[-1])
                assert (candidate) is not None
                self.assertEqual(candidate["provider"], "clean_title")
                self.assertEqual(candidate["external_id"], expected)
                self.assertEqual(candidate["title"], expected)

    def test_codec_and_episode_tokens_are_not_treated_as_identifiers(self):
        for filename in (
            "Movie.2026.2160p.H265.DDP5.1.HDR10.mkv",
            "Movie.2026.DV.1080p.mkv",
            "Dune.2021.2160p.BluRay.mkv",
            "Alien-1979-Remux.mkv",
            "Anime.S01E03.1080p.HEVC.AAC.mkv",
            "WEB-DL.x264.AV1.mp4",
            "1080P-1234.mp4",
            "2026-1234.mp4",
            "H265-1234.mp4",
            "1080HEVC-1234.mp4",
            "2026WEB-1234.mp4",
            "S01-073.mp4",
            "E12-073.mp4",
            "T-073.mp4",
            "T38073.mp4",
            "X264-073.mp4",
            "Anime.Season-01.Episode-03.mp4",
            "Disc-01.Part-02.mp4",
            "Track-01.mp4",
            "091926-001.mp4",
            "S-2962.mp4",
            "E-2962.mp4",
            "Studio.26.05.22.Title.2160p.mp4",
            "Saw.X.2023.2160p.BluRay.mkv",
            "[长江七号]CJ7.2008.BluRay.1080p.x265.10bit.2Audio.BOBO.mkv",
            "District9-2009.mp4",
            "[ANi] 闇機 DARK MACHINE - 01 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4",
            "[Group][Yami Shibai 13][01][WebRip 1080p HEVC-10bit AAC].mkv",
            "Police.Story.1985.BluRay.Remastered.1080p.x265.10bit.2Audio.mkv",
        ):
            with self.subTest(filename=filename):
                self.assertIsNone(extract_nsfw_identifier(filename))

    def test_configured_domains_are_removed_before_identifier_detection(self):
        cleaned = clean_nsfw_release_text(
            "ads.example.tv/path SSIS-001 1080p", "ads.example.tv"
        )
        self.assertNotIn("example", cleaned.lower())
        extract_nsfw_identifier_result = extract_nsfw_identifier(cleaned)
        assert extract_nsfw_identifier_result is not None
        self.assertEqual(extract_nsfw_identifier_result.code, "SSIS-001")

    def test_domain_cleanup_keeps_release_identity_extension_and_part(self):
        cases = (
            ("SPRBD-019.FHD-www.52iv.net.mkv", "SPRBD-019", "SPRBD-019", None),
            ("SPRBD-019.FHD-www.52iv.net-CD2.mkv", "SPRBD-019", "SPRBD-019", 2),
            ("SPRBD-019.FHD-www.52iv.net.CD2.mkv", "SPRBD-019", "SPRBD-019", 2),
            ("www.example.com@SSNI-999.FHD-52iv.net_CD2.mkv", "SSNI-999", "SSNI-999", 2),
            ("foo.bar.example.com@ABC-123.FHD.mkv", "ABC-123", "ABC-123", None),
            ("ABC-123.Release.Title-example.com.mkv", "ABC-123", "ABC-123", None),
            ("SPRBD-019.FHD-52iv.net-CD2.mkv", "SPRBD-019", "SPRBD-019", 2),
            ("T38-073.FHD-example.com_CD2.mp4", "T38-073", "T38-073", 2),
        )
        for name, code, title, part_index in cases:
            with self.subTest(name=name):
                cleaned = clean_nsfw_release_text(name)
                self.assertNotIn("52iv", cleaned.lower())
                self.assertNotIn("example.com", cleaned.lower())
                self.assertIn(code.split("-")[0], cleaned)
                identifier = extract_nsfw_identifier(name)
                self.assertIsNotNone(identifier)
                assert identifier is not None
                self.assertEqual(identifier.code, code)
                self.assertEqual(clean_nsfw_archive_title(name), title)
                part = extract_nsfw_multipart(name)
                if part_index is None:
                    self.assertIsNone(part)
                else:
                    self.assertIsNotNone(part)
                    assert part is not None
                    self.assertEqual(part.part_index, part_index)

    def test_explicit_url_is_removed_without_using_its_number_as_identity(self):
        for value in (
            "https://SSNI-999.example.com/path",
            "https://SSNI-999.example.com/path?next=/SSIS-001.mp4",
            "ABC-123.1080p.example.com",
        ):
            with self.subTest(value=value):
                self.assertEqual(clean_nsfw_release_text(value), "")
                self.assertIsNone(extract_nsfw_identifier(value))
                self.assertIsNone(extract_nsfw_multipart(value))
                self.assertEqual(clean_nsfw_archive_title(value), "")

    def test_configured_domain_cleanup_keeps_identity_without_http(self):
        cases = (
            ("SPRBD-019.FHD-spam.example.com-CD2.mkv", "SPRBD-019", "SPRBD-019", 2),
            ("ABC-123.Release.Title-spam.example.com-CD2.mkv", "ABC-123", "ABC-123", 2),
        )
        for name, code, title, part_index in cases:
            with self.subTest(name=name):
                cleaned = clean_nsfw_release_text(name, "example.com")
                self.assertNotIn("example.com", cleaned.lower())
                identifier = extract_nsfw_identifier(name, "example.com")
                self.assertIsNotNone(identifier)
                assert identifier is not None
                self.assertEqual(identifier.code, code)
                self.assertEqual(clean_nsfw_archive_title(name, "example.com"), title)
                part = extract_nsfw_multipart(name, "example.com")
                self.assertIsNotNone(part)
                assert part is not None
                self.assertEqual(part.part_index, part_index)

        for strip_domain in ("spam.example.com", "example.com"):
            with self.subTest(name="SPRBD-019.FHD-52iv.net-CD2.mkv", strip_domain=strip_domain):
                name = "SPRBD-019.FHD-52iv.net-CD2.mkv"
                self.assertNotIn("52iv.net", clean_nsfw_release_text(name, strip_domain))
                identifier = extract_nsfw_identifier(name, strip_domain)
                self.assertIsNotNone(identifier)
                assert identifier is not None
                self.assertEqual(identifier.code, "SPRBD-019")
                self.assertEqual(clean_nsfw_archive_title(name, strip_domain), "SPRBD-019")
                part = extract_nsfw_multipart(name, strip_domain)
                self.assertIsNotNone(part)
                assert part is not None
                self.assertEqual(part.part_index, 2)

    def test_identifiers_inside_domains_are_not_used_as_release_identity(self):
        cases = (
            ("SPRBD-019.FHD-www.52iv.net.mkv", "SPRBD-019"),
            ("https://SSNI-999.example.com/path", None),
            ("SSNI-999.example.com/path", None),
            ("www.SSNI-999.example.com/path", None),
            ("www.example.com@ABC-123.FHD.mkv", "ABC-123"),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                identifier = extract_nsfw_identifier(name)
                self.assertEqual(identifier.code if identifier else None, expected)

    def test_compact_and_part_tokens_survive_bare_domain_suffixes(self):
        cases = (
            ("KRI079C.52iv.net.mp4", "KRI-079", "KRI-079", None),
            ("SSNI596C.example.com_CD2.mp4", "SSNI-596", "SSNI-596", 2),
            ("ABC-123.CD2.example.com.mkv", "ABC-123", "ABC-123", 2),
            ("https://SSNI-999.example.com/path/ABC-123.CD2.mkv", None, "", None),
        )
        for name, code, title, part_index in cases:
            with self.subTest(name=name):
                identifier = extract_nsfw_identifier(name)
                self.assertEqual(identifier.code if identifier else None, code)
                self.assertEqual(clean_nsfw_archive_title(name), title)
                part = extract_nsfw_multipart(name)
                self.assertEqual(part.part_index if part else None, part_index)

    def test_category_is_a_single_safe_path_segment(self):
        self.assertEqual(validate_category_name("成人内容"), "成人内容")
        for value in ("../adult", "成人/内容", "", "a" * 41):
            with self.subTest(value=value):
                if value == "":
                    self.assertEqual(validate_category_name(value), "成人内容")
                else:
                    with self.assertRaises(ValueError):
                        validate_category_name(value)


class MetaTubeClientTests(unittest.TestCase):
    def setUp(self):
        clear_nsfw_cache()

    @staticmethod
    def _item(number="SSIS-001", provider="javbus", item_id="ssis001"):
        return {
            "provider": provider,
            "id": item_id,
            "number": number,
            "title": "测试标题",
            "release_date": "2024-01-02T00:00:00Z",
            "actors": ["演员甲"],
            "genres": ["剧情"],
            "cover_url": "https://img.example/cover.jpg",
        }

    def test_search_uses_bearer_timeout_and_keeps_only_exact_number(self):
        session = FakeSession(FakeResponse({"data": [
            self._item(), self._item(number="SSIS-002", item_id="ssis002"),
        ], "error": None}))
        client = MetaTubeClient(
            "http://127.0.0.1:8080/", "secret", timeout=7, session=cast(Session, session)
        )
        result = client.search_exact("ssis 001")

        self.assertEqual([item.number for item in result], ["SSIS-001"])
        url, kwargs = session.calls[0]
        self.assertEqual(url, "http://127.0.0.1:8080/v1/movies/search")
        self.assertEqual(kwargs["params"]["q"], "SSIS-001")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(kwargs["timeout"], 7)

    def test_timeout_and_invalid_payload_are_recoverable_errors(self):
        timeout_client = MetaTubeClient(
            "http://127.0.0.1:8080", session=cast(Session, FakeSession(requests.Timeout()))
        )
        with self.assertRaisesRegex(MetaTubeError, "超时"):
            timeout_client.search_exact("SSIS-001")

        invalid_client = MetaTubeClient(
            "http://127.0.0.1:8080", session=cast(Session, FakeSession(FakeResponse([])))
        )
        with self.assertRaisesRegex(MetaTubeError, "格式"):
            invalid_client.search_exact("SSIS-001")

        redirect_client = MetaTubeClient(
            "http://127.0.0.1:8080",
            session=cast(Session, FakeSession(FakeResponse({}, status_code=302))),
        )
        with self.assertRaisesRegex(MetaTubeError, "重定向"):
            redirect_client.search_exact("SSIS-001")

    def test_detail_failure_names_source_without_exposing_upstream_text(self):
        private = "https://private.invalid/item?token=secret"
        for reply, reason in (
            (FakeResponse({}, status_code=429), "HTTP 429"),
            (FakeResponse({}, status_code=404), "HTTP 404"),
            (requests.Timeout(private), "请求超时"),
            (requests.ConnectionError(private), "连接失败"),
            (FakeResponse(ValueError(private)), "无效数据"),
            (FakeResponse({"error": {"message": private}}), "查询错误"),
        ):
            with self.subTest(reason=reason):
                session = FakeSession(reply)
                client = MetaTubeClient("http://meta.invalid", session=cast(Session, session))
                with self.assertRaises(MetaTubeDetailError) as caught:
                    client.get_movie("DUGA", "sodcreate-7530")
                self.assertIn("DUGA 详情核验失败", str(caught.exception))
                self.assertIn(reason, str(caught.exception))
                self.assertNotIn(private, str(caught.exception))
                self.assertEqual(len(session.calls), 1)

    def test_detail_requires_the_selected_record_and_an_explicit_catalog_number(self):
        for changes, reason in (
            ({"provider": "JavBus"}, "来源"),
            ({"id": "different-edition"}, "条目"),
            ({"number": None}, "番号"),
            ({"number": " "}, "番号"),
        ):
            with self.subTest(changes=changes):
                item = {**self._item(provider="DUGA", item_id="book-first"), **changes}
                session = FakeSession(FakeResponse({"data": item}))
                recognizer = NsfwRecognizer("http://meta.invalid", session=cast(Session, session))
                with self.assertRaisesRegex(MetaTubeDetailError, reason):
                    recognizer.resolve("DUGA:book-first")
                self.assertEqual([url for url, _ in session.calls], [
                    "http://meta.invalid/v1/movies/DUGA/book-first",
                ])

        item = self._item(number="NOTE-628", provider="DUGA", item_id="book-first")
        session = FakeSession(FakeResponse({"data": item}))
        recognizer = NsfwRecognizer("http://meta.invalid", session=cast(Session, session))
        match, detail = recognizer.resolve("DUGA:book-first")
        self.assertEqual((match.external_id, detail["number"]), ("DUGA:book-first", "NOTE-628"))

    def test_filename_catalog_number_is_queried_and_conflicting_directory_requires_review(self):
        for filename, parent, number, review in (
            ("publisher.example.net@NOTE-628.1080p.WEB-DL.LTX.mkv", "BOOK-314 夜读札记/Disc 1", "NOTE-628", True),
            ("publisher.example.net@NOTE-628.1080p.WEB-DL.LTX.mkv", "NOTE-628 夜读札记/Disc 1", "NOTE-628", False),
            ("publisher.example.net@NOTE-628.1080p.WEB-DL.LTX.mkv", "中性目录", "NOTE-628", False),
            ("scan.1080p.mkv", "BOOK-314 夜读札记/Disc 1", "BOOK-314", False),
        ):
            with self.subTest(filename=filename, parent=parent):
                clear_nsfw_cache()
                item = self._item(number=number, item_id=number)
                session = FakeSession(FakeResponse({"data": [item]}))
                recognizer = NsfwRecognizer("http://meta.invalid", session=cast(Session, session))
                match = recognizer.match(filename, parent)
                assert match is not None
                self.assertEqual(match.need_confirm, review)
                self.assertEqual([params["params"]["q"] for _, params in session.calls], [number])
                self.assertEqual([candidate.external_id for candidate in match.candidates], [f"javbus:{number}"])
                if review:
                    self.assertIn("NOTE-628", match.error)
                    self.assertIn("BOOK-314", match.error)

    def test_recognizer_cache_avoids_duplicate_requests(self):
        session = FakeSession(FakeResponse({"data": [self._item()], "error": None}))
        recognizer = NsfwRecognizer("http://127.0.0.1:8080", session=cast(Session, session))
        first = recognizer.match("SSIS-001.mp4")
        second = recognizer.match("SSIS-001.1080p.mp4")
        assert first is not None
        self.assertEqual(first.external_id, "javbus:ssis001")
        assert second is not None
        self.assertEqual(second.external_id, first.external_id)
        self.assertEqual(len(session.calls), 1)

    def test_malformed_optional_metadata_is_safely_normalized(self):
        item = self._item()
        item.update({"score": "N/A", "actors": {"bad": "shape"}, "genres": "剧情"})
        client = MetaTubeClient(
            "http://127.0.0.1:8080",
            session=cast(Session, FakeSession(FakeResponse({"data": [item], "error": None}))),
        )
        result = client.search_exact("SSIS-001")
        self.assertEqual(result[0].score, 0.0)
        self.assertEqual(result[0].actors, ())
        self.assertEqual(result[0].genres, ("剧情",))

    def test_concurrent_exact_lookup_is_single_flight(self):
        class SlowSession(FakeSession):
            def get(self, url, **kwargs):
                self.calls.append((url, kwargs))
                time.sleep(0.08)
                return FakeResponse({"data": [MetaTubeClientTests._item()], "error": None})

        session = SlowSession()
        recognizer = NsfwRecognizer("http://127.0.0.1:8080", session=cast(Session, session))
        barrier = threading.Barrier(4)
        results = []

        def run():
            barrier.wait()
            results.append(recognizer.match("SSIS-001.mp4"))

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(item and item.external_id == "javbus:ssis001" for item in results))
        self.assertEqual(len(session.calls), 1)

    def test_equivalent_exact_providers_are_collapsed_and_auto_selected(self):
        sparse = self._item(provider="javdb", item_id="internal-1")
        sparse.update({
            "title": "SKMJ-749 現役保育士さん＆ふんわりおっぱい",
            "number": "SKMJ-749",
            "release_date": "2026-05-07T00:00:00Z",
            "actors": [],
            "genres": [],
            "cover_url": "",
        })
        rich = self._item(provider="javbus", item_id="SKMJ-749")
        rich.update({
            "title": "SKMJ-749 現役保育士さん&ふんわりおっぱい",
            "number": "SKMJ-749",
            "release_date": "2026-05-07T00:00:00Z",
            "actors": ["演员甲", "演员乙"],
            "genres": ["剧情", "单体作品"],
            "summary": "完整简介",
        })
        jav321 = dict(sparse)
        jav321.update({
            "provider": "jav321", "id": "h_1324skmj00749",
            "title": "SKMJ-749 現役保育士さん＆ふんわりおっぱい",
        })
        duga = dict(sparse)
        duga.update({
            "provider": "duga", "id": "sekimen-0747",
            "title": "SKMJ-749 現役保育士さん&ふんわりおっぱい",
        })
        session = FakeSession(FakeResponse({
            "data": [duga, jav321, sparse, rich], "error": None,
        }))

        match = NsfwRecognizer(
            "http://127.0.0.1:8080", session=cast(Session, session),
        ).match("SKMJ-749.mp4")

        assert match is not None
        self.assertFalse(match.need_confirm)
        self.assertEqual(match.status, "matched")
        self.assertEqual(len(match.candidates), 1)
        self.assertEqual(match.external_id, "javbus:SKMJ-749")
        self.assertEqual(match.matched_by, "metatube_equivalent_sources")
        self.assertEqual(
            match.metadata["mediaflux_equivalent_source_count"], 4,
        )

    def test_exact_same_number_with_different_titles_is_auto_selected(self):
        first = self._item(provider="javbus", item_id="SSIS-001")
        second = self._item(provider="javdb", item_id="internal-b")
        first["title"] = "完全不同的宣传标题甲"
        second["title"] = "另一来源编写的标题乙"
        session = FakeSession(FakeResponse({"data": [first, second], "error": None}))

        match = NsfwRecognizer(
            "http://127.0.0.1:8080", session=cast(Session, session),
        ).match("SSIS-001.mp4")

        assert match is not None
        self.assertFalse(match.need_confirm)
        self.assertEqual(match.status, "matched")
        self.assertEqual(len(match.candidates), 1)
        self.assertEqual(match.external_id, "javbus:SSIS-001")
        self.assertEqual(match.matched_by, "metatube_equivalent_sources")
        self.assertEqual(match.metadata["mediaflux_equivalent_source_count"], 2)

    def test_fjin_140_provider_titles_and_dates_are_collapsed_by_exact_number(self):
        jav321 = self._item(
            number="FJIN-140", provider="JAV321", item_id="fjin00140a",
        )
        jav321.update({
            "title": (
                "FJIN-140 【抵抗虚しく幽閉姦】敵対組織に囚われ肉オナホ監禁された"
                "金髪捜査官 メロディー・雛・マークス"
            ),
            "release_date": "2026-04-15T00:00:00Z",
            "actors": ["メロディー・雛・マークス"],
        })
        javbus = self._item(
            number="FJIN-140", provider="JavBus", item_id="FJIN-140",
        )
        javbus.update({
            "title": (
                "FJIN-140 【ぬるぬる蠢く触手監獄に閉じ込められ…】触手組織に囚われ"
                "肉オナホ監禁された金髪捜査官 メロディー・雛・マークス"
            ),
            "release_date": "2026-04-14T00:00:00Z",
            "actors": ["メロディー・雛・マークス"],
        })
        dated_javbus = self._item(
            number="FJIN-140", provider="JavBus",
            item_id="FJIN-140_2026-05-01",
        )
        dated_javbus.update({
            "title": (
                "FJIN-140 触手組織に囚われ肉オナホ監禁された金髪捜査官 "
                "メロディー・雛・マークス"
            ),
            "release_date": "2026-05-01T00:00:00Z",
            "actors": [],
        })
        session = FakeSession(FakeResponse({
            "data": [jav321, javbus, dated_javbus], "error": None,
        }))

        match = NsfwRecognizer(
            "http://127.0.0.1:8080", session=cast(Session, session),
        ).match("hhd800.com@FJIN-140.mp4")

        assert match is not None
        self.assertFalse(match.need_confirm)
        self.assertEqual(match.status, "matched")
        self.assertEqual(len(match.candidates), 1)
        self.assertEqual(match.external_id, "JavBus:FJIN-140")
        self.assertEqual(match.metadata["mediaflux_equivalent_source_count"], 3)

    def test_same_title_with_different_release_year_remains_ambiguous(self):
        first = self._item(provider="javbus", item_id="a")
        second = self._item(provider="javdb", item_id="b")
        first["release_date"] = "2024-01-02"
        second["release_date"] = "2025-01-02"
        session = FakeSession(FakeResponse({"data": [first, second], "error": None}))

        match = NsfwRecognizer(
            "http://127.0.0.1:8080", session=cast(Session, session),
        ).match("SSIS-001.mp4")

        assert match is not None
        self.assertTrue(match.need_confirm)
        self.assertEqual(len(match.candidates), 2)


class NsfwMultipartAndFallbackTests(unittest.TestCase):
    def test_short_s_prefix_number_is_not_mistaken_for_episode_marker(self):
        identifier = extract_nsfw_identifier("SW-1047.mp4")
        assert (identifier) is not None
        self.assertEqual(identifier.code, "SW-1047")
        build_clean_title_candidate_result = build_clean_title_candidate("SW-1047.mp4")
        assert build_clean_title_candidate_result is not None
        self.assertEqual(
            build_clean_title_candidate_result["external_id"],
            "SW-1047",
        )
        self.assertIsNone(extract_nsfw_identifier("S-001.mp4"))
        self.assertIsNone(extract_nsfw_identifier("E-001.mp4"))

    def test_multipart_recognizes_numeric_and_label_suffixes(self):
        numeric = extract_nsfw_multipart("hhd800.com@FJIN-140-1.mp4")
        labelled = extract_nsfw_multipart("FJIN-140.CD2.1080p.mkv")
        ambiguous = extract_nsfw_multipart("FJIN-140-A.mp4")

        assert numeric is not None
        self.assertEqual(numeric.part_index, 1)
        assert labelled is not None
        self.assertEqual(labelled.part_index, 2)
        assert ambiguous is not None
        self.assertTrue(ambiguous.ambiguous)
        self.assertIsNone(ambiguous.part_index)
        self.assertEqual(movie_part_position("FJIN-140.CD2.mkv")[0], 2)

    def test_numeric_prefix_multipart_and_cleaning_reuse_shared_chain(self):
        part = extract_nsfw_multipart("300MIUM-1474-CD2.mp4")
        assert (part) is not None
        self.assertEqual(part.part_index, 2)
        self.assertEqual(
            clean_nsfw_archive_title("300MIUM-1474-CD2.1080p.mp4"),
            "300MIUM-1474",
        )
        candidate = build_clean_title_candidate("200GANA-3419-1.mp4")
        assert candidate is not None
        self.assertEqual(candidate["external_id"], "200GANA-3419")
        self.assertEqual(candidate["title"], "200GANA-3419")

    def test_clean_title_removes_site_noise_and_keeps_safe_number(self):
        self.assertEqual(
            clean_nsfw_archive_title("hhd800.com@ATID-675.mp4"),
            "ATID-675",
        )
        self.assertEqual(
            clean_nsfw_archive_title("SSIS-001.2024.1080p.mp4"),
            "SSIS-001",
        )
        candidate = build_clean_title_candidate("hhd800.com@ATID-675.mp4")
        assert candidate is not None
        self.assertEqual(candidate["provider"], "clean_title")
        self.assertEqual(candidate["external_id"], "ATID-675")
        self.assertEqual(candidate["title"], "ATID-675")

    def test_movie_part_marker_is_shared_without_guessing_unlabelled_numbers(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=TMDBScraper())
        file = GuangYaFile("f1", "FJIN-140-1.mp4", False, 1, "e", "p")
        rules = OrganizeRules(naming_scope="both")
        adult = MatchResult(
            title="FJIN-140", media_type="movie", provider="clean_title",
            external_id="FJIN-140",
        )
        ordinary = MatchResult(
            tmdb_id="1", title="普通电影", media_type="movie", provider="tmdb",
        )

        self.assertEqual(
            organizer.build_new_name(adult, file, {"part": 1}, rules),
            "FJIN-140.CD1.mp4",
        )
        self.assertIn(".CD1.", organizer.build_new_name(
            ordinary, file, {"part": 1}, rules,
        ))
        self.assertNotIn(".CD1.", organizer.build_new_name(ordinary, file, {}, rules))

    def test_ambiguous_multipart_group_requires_manual_confirmation(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=TMDBScraper())
        match = MatchResult(
            title="FJIN-140", media_type="movie", provider="metatube",
            external_id="javbus:FJIN-140",
        )
        plans = [
            OrganizePlan(
                file_id=f"f{index}", original_name=f"FJIN-140-{letter}.mp4",
                original_path="FJIN-140", match=MatchResult(**match.__dict__),
            )
            for index, letter in enumerate(("A", "B"), 1)
        ]
        rules = OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True)

        organizer._apply_nsfw_multipart_policy(plans, rules)

        self.assertTrue(all(plan.action == "skip" for plan in plans))
        self.assertTrue(all(assert_present(plan.match).need_confirm for plan in plans))
        self.assertTrue(all(plan.multipart_ambiguous for plan in plans))
        self.assertTrue(all(
            assert_present(plan.match).metadata.get("nsfw_multipart_confirmation") for plan in plans
        ))

    def test_explicit_multipart_group_keeps_automatic_plans(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=TMDBScraper())
        plans = [
            OrganizePlan(
                file_id=f"f{index}", original_name=f"FJIN-140-{index}.mp4",
                original_path="FJIN-140",
                match=MatchResult(
                    title="FJIN-140", media_type="movie", provider="metatube",
                    external_id="javbus:FJIN-140",
                ),
            )
            for index in (1, 2)
        ]
        organizer._apply_nsfw_multipart_policy(
            plans, OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True),
        )
        self.assertTrue(all(plan.action == "move" for plan in plans))
        self.assertEqual([plan.multipart_index for plan in plans], [1, 2])

    def test_no_metadata_confirmation_group_gets_clean_title_candidate(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=TMDBScraper())
        for filename, number, status in (
            ("hhd800.com@ATID-675.mp4", "ATID-675", ""),
            ("200GANA-3419.mp4", "200GANA-3419", ""),
            ("SW-1047.mp4", "SW-1047", "no_match"),
            ("4k688.com@T38-073.mp4", "T38-073", "no_match"),
            ("SPSE-91.mp4", "SPSE-91", "no_match"),
            ("C-2962.mp4", "C-2962", "no_match"),
            ("091926-001-carib.mp4", "CARIB-091926-001", "no_match"),
        ):
            with self.subTest(filename=filename):
                plan = OrganizePlan(
                    file_id="video", original_name=filename,
                    original_path=number, original_parent_id="adult-parent",
                    size=1024, etag="etag", action="skip",
                    match=MatchResult(
                        media_type="movie", provider="metatube", need_confirm=True,
                        status=status, error="MetaTube 没有返回完全一致的结果",
                    ),
                )
                groups = organizer._build_confirmation_groups(
                    [plan], {}, source_dir_id="adult-source", source_name="NSFW",
                    rules=OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True),
                )
                validated, actionable = Organizer._validated_task_confirmation_groups({
                    "confirmation_groups": groups,
                })
                self.assertEqual(actionable, 1)
                self.assertEqual(len(validated), 1)
                self.assertEqual(validated[0]["identity"], number)
                self.assertEqual(validated[0]["candidates"], [{
                    "provider": "clean_title", "external_id": number, "tmdb_id": "",
                    "media_type": "movie", "title": number, "year": "",
                    "score": 1.0, "support": 1,
                    "metadata": {"number": number, "title": number, "fallback": True},
                }])

    def test_confirmed_clean_title_match_is_accepted_by_nsfw_organizer(self):
        match = MatchResult(
            title="ATID-675", media_type="movie", confidence=1.0,
            provider="clean_title", external_id="ATID-675",
            metadata={"number": "ATID-675", "title": "ATID-675", "fallback": True},
            locked=True,
        )
        organizer = Organizer(
            client=cast(GuangYaClient, object()),
            scraper=cast(TMDBScraper, FixedMatchScraper(TMDBScraper(), match, match.metadata)),
        )
        file = GuangYaFile("f1", "hhd800.com@ATID-675.mp4", False, 100, "etag")

        resolved = organizer._resolve_plan_match(
            file,
            OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True),
            match_name=file.name,
            parent_path="ATID-675",
            recognition_media_type_hint="movie",
            match_override=None,
            recognition_work_cache=None,
            recognition_work_cache_key=None,
        )

        assert (resolved) is not None
        self.assertEqual(resolved.provider, "clean_title")
        self.assertEqual(resolved.external_id, "ATID-675")

    def test_clean_title_identity_marker_is_recognized_by_guard(self):
        self.assertEqual(
            Organizer._identity_marker("成人内容/ATID-675 {clean_title-ATID-675}"),
            "{clean_title-atid-675}",
        )

    def test_different_numbers_in_same_directory_create_separate_groups(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=TMDBScraper())
        plans = []
        for index, code in enumerate(("ATID-675", "FJIN-140"), 1):
            plans.append(OrganizePlan(
                file_id=f"f{index}", original_name=f"{code}.mp4",
                original_path="未分类", original_parent_id="p",
                match=MatchResult(
                    media_type="movie", provider="metatube", need_confirm=True,
                    error="MetaTube 没有返回完全一致的结果",
                ),
                action="skip",
            ))
        groups = organizer._build_confirmation_groups(
            plans, {}, source_dir_id="adult", source_name="NSFW",
            rules=OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True),
        )
        self.assertEqual(len(groups), 2)
        self.assertEqual(
            {group["candidates"][0]["external_id"] for group in groups},
            {"ATID-675", "FJIN-140"},
        )


class NsfwOrganizerTests(unittest.TestCase):
    def setUp(self):
        clear_nsfw_cache()

    def test_rules_enable_adult_recognition_only_for_selected_sources(self):
        rules = OrganizeRules(
            nsfw_enabled=True,
            nsfw_source_ids='["adult-source"]',
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
        )

        adult = rules.for_source("adult-source")
        ordinary = rules.for_source("ordinary-source")
        local_adult = rules.for_local_source("nsfw")
        local_ordinary = rules.for_local_source("auto")

        self.assertTrue(adult.nsfw_enabled)
        self.assertTrue(adult.nsfw_exclusive)
        self.assertFalse(ordinary.nsfw_enabled)
        self.assertFalse(ordinary.nsfw_exclusive)
        self.assertTrue(local_adult.nsfw_enabled)
        self.assertTrue(local_adult.nsfw_exclusive)
        self.assertFalse(local_ordinary.nsfw_enabled)
        self.assertFalse(local_ordinary.nsfw_exclusive)

    def test_exclusive_source_does_not_fall_back_to_tmdb_when_metatube_has_no_match(self):
        scraper = TMDBScraper()
        scraper.match = MagicMock()
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=scraper)
        recognizer = MagicMock()
        recognizer.match.return_value = None
        rules = OrganizeRules(
            nsfw_enabled=True,
            nsfw_exclusive=True,
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
        )

        with patch.object(organizer, "_nsfw_recognizer_lease", return_value=nullcontext(recognizer)):
            match = organizer._resolve_plan_match(
                GuangYaFile("f1", "SSIS-001.mp4", False, 1, "e", "p1"),
                rules,
                match_name="SSIS-001.mp4",
                parent_path="成人源",
                recognition_media_type_hint="",
                match_override=None,
                recognition_work_cache=None,
                recognition_work_cache_key=None,
            )

        recognizer.match.assert_called_once_with("SSIS-001.mp4", "成人源")
        scraper.match.assert_not_called()
        assert match is not None
        self.assertEqual(match.provider, "metatube")
        self.assertTrue(match.need_confirm)
        self.assertIn("MetaTube", match.error)

    def test_directory_scope_inherits_selected_adult_source_from_ancestor(self):
        client = MagicMock()
        client.file_info.side_effect = {
            "child": SimpleNamespace(parent_id="adult-source"),
        }.get
        rules = OrganizeRules(
            nsfw_enabled=True,
            nsfw_source_ids='["adult-source"]',
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
        )
        service = DirectoryScrapeService(client=client, rules_loader=lambda: rules)

        scoped = rules.for_source("child", client=service.client)
        ordinary = rules.for_source("ordinary", client=service.client)

        self.assertTrue(scoped.nsfw_enabled)
        self.assertTrue(scoped.nsfw_exclusive)
        self.assertFalse(ordinary.nsfw_enabled)
        self.assertFalse(ordinary.nsfw_exclusive)

    def test_metatube_match_keeps_identity_without_exposing_it_in_directory(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=TMDBScraper())
        session = FakeSession(FakeResponse({"data": [MetaTubeClientTests._item()], "error": None}))
        recognizer = NsfwRecognizer("http://127.0.0.1:8080", session=cast(Session, session))
        match = recognizer.match("SSIS-001.1080p.mp4")
        rules = OrganizeRules(
            nsfw_enabled=True,
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
            nsfw_category_name="成人内容",
        )

        assert match is not None
        self.assertEqual(organizer.classify(match, rules), ("成人内容", "其他", "2024"))
        self.assertEqual(organizer.build_media_dir(match, rules), "SSIS-001 测试标题 (2024)")
        self.assertEqual(organizer._match_identity_key(match), "metatube:javbus:ssis001")

    def test_tmdb_tag_keeps_tmdb_semantics_while_identity_tag_is_generic(self):
        context = build_context(
            title="SSIS-001", year="2024",
            identity_id="metatube:javbus:ssis001",
            identity_tag="{metatube-javbus-ssis001}",
        )
        self.assertEqual(context.tmdb_tag, "")
        self.assertEqual(context.identity_tag, "{metatube-javbus-ssis001}")



class NsfwCorrectionIntegrationTests(IsolatedDatabaseTestCase):
    def _pending_log(self, *, source_dir_id: str = "adult-source") -> int:
        name = "SSIS-001.2024.1080p.mp4"
        log_id = db.add_organize_log(
            "guangya", "成人待整理/SSIS-001", "", "video", "manual", "",
            source_dir_id=source_dir_id, original_parent_id="adult-source",
            original_name=name, current_parent_id="adult-source", current_name=name,
            media_type="movie", error="MetaTube 未返回唯一精确候选",
            legacy_incomplete=False,
        )
        db.add_organize_log_items(log_id, [{
            "file_id": "video", "role": "video",
            "original_parent_id": "adult-source", "original_name": name,
            "current_parent_id": "adult-source", "current_name": name,
            "size": 1024, "etag": "etag-video", "status": "manual",
        }])
        return log_id

    @staticmethod
    def _client():
        client = MagicMock()
        client.file_info.return_value = GuangYaFile("video", "SSIS-001.2024.1080p.mp4", False, 1024, "etag-video", "adult-source")
        return client

    @staticmethod
    def _rules() -> OrganizeRules:
        return OrganizeRules(
            target_dir_id="archive", small_file_mb=0, region_split=False,
            year_split=False, link_strm=False, nsfw_enabled=True,
            nsfw_source_ids='["adult-source"]',
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
            nsfw_metatube_token="server-secret",
            nsfw_category_name="成人内容",
        )

    def test_pending_adult_log_exposes_metatube_recognition_profile(self):
        log_id = self._pending_log()
        service = OrganizeCorrectionService(client=self._client(), scraper=MagicMock())

        with patch(
            "app.modules.organize_correction.OrganizeRules.from_config",
            return_value=self._rules(),
        ):
            detail = service.detail(log_id)

        self.assertEqual(detail["recognition"]["provider"], "metatube")
        self.assertTrue(detail["recognition"]["nsfw_only"])
        self.assertTrue(detail["allowed_actions"]["search"])
        self.assertTrue(detail["allowed_actions"]["reorganize"])

    def test_pending_adult_search_uses_metatube_without_tmdb_fallback(self):
        log_id = self._pending_log()
        scraper = MagicMock()
        service = OrganizeCorrectionService(client=self._client(), scraper=scraper)
        recognizer = MagicMock()
        recognizer.candidates.return_value = [Candidate(
            tmdb_id="", title="SSIS-001 测试标题", year="2024", score=1.0,
            media_type="movie", provider="metatube",
            external_id="javbus:ssis001",
        )]

        with patch(
            "app.modules.organize_correction.OrganizeRules.from_config",
            return_value=self._rules(),
        ), patch.object(
            service.organizer, "_nsfw_recognizer_lease",
            return_value=nullcontext(recognizer),
        ):
            candidates = service.search_candidates(log_id, "SSIS-001")

        recognizer.candidates.assert_called_once_with("SSIS-001")
        scraper.search_candidates.assert_not_called()
        self.assertEqual(candidates[0]["provider"], "metatube")
        self.assertEqual(candidates[0]["external_id"], "javbus:ssis001")

    def test_pending_adult_search_falls_back_to_clean_title_candidate(self):
        log_id = self._pending_log()
        service = OrganizeCorrectionService(client=self._client(), scraper=MagicMock())
        recognizer = MagicMock()
        recognizer.candidates.return_value = []

        with patch(
            "app.modules.organize_correction.OrganizeRules.from_config",
            return_value=self._rules(),
        ), patch.object(
            service.organizer, "_nsfw_recognizer_lease",
            return_value=nullcontext(recognizer),
        ):
            candidates = service.search_candidates(log_id, "hhd800.com@SSIS-001.mp4")

        self.assertEqual(candidates[0]["provider"], "clean_title")
        self.assertEqual(candidates[0]["external_id"], "SSIS-001")
        self.assertEqual(candidates[0]["title"], "SSIS-001")

    def test_pending_adult_preview_accepts_clean_title_candidate(self):
        log_id = self._pending_log()
        service = OrganizeCorrectionService(client=self._client(), scraper=TMDBScraper())

        with patch(
            "app.modules.organize_correction.OrganizeRules.from_config",
            return_value=self._rules(),
        ):
            preview = service.preview_reorganize(
                log_id, "", "movie", title="被篡改的垃圾标题",
                provider="clean_title", external_id="SSIS-001",
            )

        self.assertEqual(preview["match"]["provider"], "clean_title")
        self.assertEqual(preview["match"]["external_id"], "SSIS-001")
        self.assertEqual(preview["match"]["title"], "SSIS-001")
        self.assertEqual(preview["target_path"], "成人内容/SSIS-001")
        self.assertTrue(preview["target_path"].startswith("成人内容/"))

    def test_pending_adult_preview_resolves_metatube_and_keeps_scoped_archive(self):
        log_id = self._pending_log()
        service = OrganizeCorrectionService(client=self._client(), scraper=TMDBScraper())
        recognizer = MagicMock()
        detail = {
            "provider": "javbus", "id": "ssis001", "number": "SSIS-001",
            "title": "测试标题", "original_title": "测试标题",
            "release_date": "2024-01-02", "overview": "", "genres": [],
        }
        recognizer.resolve.return_value = (MatchResult(
            title="SSIS-001 测试标题", year="2024", media_type="movie",
            confidence=1.0, status="matched", matched_by="metatube_manual",
            provider="metatube", external_id="javbus:ssis001", metadata=detail,
        ), detail)

        with patch(
            "app.modules.organize_correction.OrganizeRules.from_config",
            return_value=self._rules(),
        ), patch.object(
            service.organizer, "_nsfw_recognizer_lease",
            return_value=nullcontext(recognizer),
        ):
            preview = service.preview_reorganize(
                log_id, "", "movie", provider="metatube",
                external_id="javbus:ssis001",
            )

        self.assertEqual(preview["match"]["provider"], "metatube")
        self.assertEqual(preview["match"]["external_id"], "javbus:ssis001")
        self.assertTrue(preview["target_path"].startswith("成人内容/"))
        self.assertEqual(preview["target_path"], "成人内容/SSIS-001 测试标题 (2024)")
        self.assertTrue(preview["rules_snapshot"]["nsfw_exclusive"])
        self.assertNotIn("nsfw_metatube_token", preview["rules_snapshot"])
        self.assertNotIn("server-secret", str(preview["rules_snapshot"]))

    def test_unmarked_nsfw_target_history_blocks_reorganize_preview(self):
        self.enterContext(isolated_test_database())
        log_id = self._pending_log()
        db.add_organize_log(
            "guangya", "other", "成人内容/SSIS-001", "other-video", "success", "",
            provider="metatube", external_id="javbus:other", media_type="movie",
        )
        client = self._client()
        service = OrganizeCorrectionService(client=client, scraper=TMDBScraper())
        with (
            patch("app.modules.organize_correction.OrganizeRules.from_config", return_value=self._rules()),
            self.assertRaisesRegex(ValueError, "属于其他媒体"),
        ):
            service.preview_reorganize(log_id, "", "movie", provider="clean_title", external_id="SSIS-001")
        client.create_dir.assert_not_called()
        get_organize_log_result = db.get_organize_log(log_id)
        assert get_organize_log_result is not None
        self.assertEqual(get_organize_log_result["status"], "manual")

    def test_batch_nsfw_reorganize_rejects_foreign_target_identity(self):
        self.enterContext(isolated_test_database())
        ids = [self._pending_log(), self._pending_log()]
        db.add_organize_log(
            "guangya", "other", "成人内容/SSIS-001", "other-video", "success", "",
            provider="metatube", external_id="javbus:other", media_type="movie",
        )
        client = self._client()
        service = OrganizeCorrectionService(client=client, scraper=TMDBScraper())
        with patch("app.modules.organize_correction.OrganizeRules.from_config", return_value=self._rules()), patch.object(service, "_verify_items"):
            preview = service.preview_batch(
                [{"log_id": log_id, "expected_version": 1} for log_id in ids],
                {"provider": "clean_title", "external_id": "SSIS-001", "media_type": "movie"},
            )
        self.assertFalse(preview["can_execute"])
        self.assertEqual(len(preview["errors"]), 2)
        self.assertTrue(all("属于其他媒体" in item["error"] for item in preview["errors"]))
        client.create_dir.assert_not_called()

    def test_nsfw_reorganize_rechecks_target_identity_before_writes(self):
        self.enterContext(isolated_test_database())
        log_id = self._pending_log()
        client = self._client()
        service = OrganizeCorrectionService(client=client, scraper=TMDBScraper())
        with patch("app.modules.organize_correction.OrganizeRules.from_config", return_value=self._rules()):
            preview = service.preview_reorganize(log_id, "", "movie", provider="clean_title", external_id="SSIS-001")
            db.add_organize_log(
                "guangya", "other", preview["target_path"], "other-video", "success", "",
                provider="metatube", external_id="javbus:other", media_type="movie",
            )
            with patch.object(service, "_verify_items"), self.assertRaisesRegex(ValueError, "属于其他媒体"):
                service._execute_reorganize(log_id, "test-token", preview["version"], preview)
        client.create_dir.assert_not_called()
        get_organize_log_result_2 = db.get_organize_log(log_id)
        assert get_organize_log_result_2 is not None
        self.assertEqual(get_organize_log_result_2["status"], "manual")

    def test_manual_metatube_preview_still_requires_real_valid_details(self):
        log_id = self._pending_log()
        client = self._client()
        service = OrganizeCorrectionService(client=client, scraper=TMDBScraper())
        recognizer = NsfwRecognizer("http://synthetic.invalid/invalid-details")
        self.addCleanup(recognizer.close)
        self.addCleanup(service.close)

        selected = {"provider": "javbus", "id": "abp123", "number": "ABP-123", "title": "核验标题"}
        with patch(
            "app.modules.organize_correction.OrganizeRules.from_config",
            return_value=self._rules(),
        ), patch.object(
            service.organizer, "_nsfw_recognizer_lease",
            return_value=nullcontext(recognizer),
        ):
            for reply, message in (
                ({"number": "ABP-123"}, "详情格式无效"),
                ({**selected, "provider": "DUGA"}, "详情来源"),
                ({**selected, "id": "other-id"}, "详情条目"),
                ({**selected, "number": None}, "有效番号"),
            ):
                with self.subTest(message=message), patch.object(recognizer.client, "_get", return_value=reply), \
                        self.assertRaisesRegex(MetaTubeDetailError, message):
                    service.preview_reorganize(
                        log_id, "", "movie", provider="metatube",
                        external_id="javbus:abp123",
                    )
        client.move.assert_not_called()
        client.rename.assert_not_called()


class NsfwAuditIdentityTests(IsolatedDatabaseTestCase):
    def test_history_normalizes_legacy_tmdb_and_persists_provider_identity(self):
        db.add_organize_log(
            "guangya", "1", "电影/测试 (2024)", "f1", "success", "123",
            original_parent_id="1", original_name="a.mkv", media_type="movie",
        )
        db.add_organize_log(
            "guangya", "1", "成人内容/SSIS-001 (2024)", "f2", "success", "",
            provider="metatube", external_id="javbus:ssis001",
            original_parent_id="1", original_name="b.mkv", media_type="movie",
        )
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=TMDBScraper())
        self.assertEqual(
            organizer._historical_root_identities("电影/测试 (2024)"),
            {("movie", "tmdb:123")},
        )
        self.assertEqual(
            organizer._historical_root_identities("成人内容/SSIS-001 (2024)"),
            {("movie", "metatube:javbus:ssis001")},
        )


class NsfwLocalIntegrationTests(IsolatedDatabaseTestCase):
    def test_explicit_local_adult_source_uses_metatube_and_media_library_movie_target(self):
        clear_nsfw_cache()
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "source"
            target = root / "target"
            source.mkdir(); target.mkdir()
            (source / "SSIS-001.1080p.mp4").write_bytes(b"video")
            source_id = local_media_repo.create_local_media_source(
                name="nsfw-source", qb_profile="", qb_path_prefix="",
                local_root=str(source), media_type="nsfw", owner="admin",
            )
            local_media_repo.upsert_local_library_target(source_id, "movie", str(target), owner="admin")
            service = LocalMediaService(scraper=TMDBScraper())
            inspection = service.inspect_source("admin", source_id, source)
            recognizer = NsfwRecognizer(
                "http://127.0.0.1:8080",
                session=cast(Session, FakeSession(FakeResponse({"data": [MetaTubeClientTests._item()], "error": None}))),
            )
            rules = OrganizeRules(
                naming_scope="both", region_split=False, year_split=False,
                nsfw_enabled=True, nsfw_metatube_endpoint="http://127.0.0.1:8080",
                nsfw_category_name="成人内容",
            )
            with patch("app.modules.local_media_service.OrganizeRules.from_config", return_value=rules), patch.object(
                service.organizer, "_nsfw_recognizer_lease",
                return_value=nullcontext(recognizer),
            ):
                preview = service.preview("admin", inspection["inspection_id"])

            self.assertEqual(preview["status"], "planned")
            self.assertEqual(preview["matches"][0]["provider"], "metatube")
            self.assertNotIn("{metatube-", preview["plans"][0]["target_path"])
            self.assertEqual(Path(preview["plans"][0]["target_path"]).parent.name, "SSIS-001 测试标题 (2024)")
            destination = Path(preview["plans"][0]["target_path"])
            relative = destination.relative_to(target.resolve())
            self.assertNotIn("成人内容", relative.parts)


class NsfwConfigValidationTests(unittest.TestCase):
    def test_config_normalizes_boolean_domains_timeout_and_masked_token(self):
        with patch("app.routes.api.config.get_bool", return_value=False), patch(
            "app.routes.api.config.get", side_effect=lambda key, default="": default
        ):
            result = _validate_nsfw_organize_updates({
                "GY_ORGANIZE_NSFW_ENABLED": "0",
                "GY_ORGANIZE_NSFW_METATUBE_TOKEN": "********",
                "GY_ORGANIZE_NSFW_CATEGORY_NAME": "成人内容",
                "GY_ORGANIZE_NSFW_STRIP_DOMAINS": "WWW.Example.COM, example.com",
                "GY_ORGANIZE_NSFW_TIMEOUT_SECONDS": "8",
            })
        self.assertEqual(result["GY_ORGANIZE_NSFW_ENABLED"], "0")
        self.assertEqual(result["GY_ORGANIZE_NSFW_STRIP_DOMAINS"], "example.com")
        self.assertNotIn("GY_ORGANIZE_NSFW_METATUBE_TOKEN", result)

    def test_enabled_requires_endpoint_and_rejects_unsafe_category(self):
        with patch("app.routes.api.config.get_bool", return_value=False), patch(
            "app.routes.api.config.get", return_value=""
        ):
            with self.assertRaisesRegex(ValueError, "MetaTube 服务地址"):
                _validate_nsfw_organize_updates({"GY_ORGANIZE_NSFW_ENABLED": "1"})
        with self.assertRaises(ValueError):
            _validate_nsfw_organize_updates({"GY_ORGANIZE_NSFW_CATEGORY_NAME": "../adult"})


class DirectoryScrapeRecognizerLifecycleTests(unittest.TestCase):
    @staticmethod
    def _rules(endpoint: str) -> OrganizeRules:
        return OrganizeRules(
            nsfw_enabled=True,
            nsfw_exclusive=True,
            nsfw_metatube_endpoint=endpoint,
        )

    @staticmethod
    def _match(endpoint: str) -> MatchResult:
        return MatchResult(
            title="SSIS-001", media_type="movie", confidence=1.0,
            status="matched", matched_by="metatube", provider="metatube",
            external_id=endpoint,
        )

    def test_concurrent_first_use_constructs_one_recognizer_per_config(self):
        constructed = []
        match_barrier = threading.Barrier(2)
        start_barrier = threading.Barrier(3)
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, object()), scraper=MagicMock(), store=MagicMock(),
        )
        rules = self._rules("http://metatube-one.invalid")
        results: list[MatchResult] = []

        class FakeRecognizer:
            def __init__(self, endpoint, *_args, **_kwargs):
                self.endpoint = endpoint
                self.close_calls = 0
                time.sleep(0.03)
                constructed.append(self)

            def match(self, _filename, _parent_path):
                match_barrier.wait(timeout=2)
                return DirectoryScrapeRecognizerLifecycleTests._match(self.endpoint)

            def close(self):
                self.close_calls += 1

        def recognize() -> None:
            start_barrier.wait()
            results.append(service._recognize("SSIS-001.mp4", "/", rules))

        threads = [threading.Thread(target=recognize) for _ in range(2)]
        with patch("app.modules.nsfw.NsfwRecognizer", FakeRecognizer):
            for thread in threads:
                thread.start()
            start_barrier.wait()
            for thread in threads:
                thread.join(timeout=3)

        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(len(results), 2)
        self.assertEqual(len(constructed), 1)
        service.close()
        self.assertEqual(constructed[0].close_calls, 1)

    def test_hot_config_switch_defers_close_until_active_match_releases(self):
        constructed = []
        old_started = threading.Event()
        release_old = threading.Event()
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, object()), scraper=MagicMock(), store=MagicMock(),
        )
        old_rules = self._rules("http://metatube-old.invalid")
        new_rules = self._rules("http://metatube-new.invalid")
        old_results: list[MatchResult] = []

        class FakeRecognizer:
            def __init__(self, endpoint, *_args, **_kwargs):
                self.endpoint = endpoint
                self.close_calls = 0
                constructed.append(self)

            def match(self, _filename, _parent_path):
                if self.endpoint == old_rules.nsfw_metatube_endpoint:
                    old_started.set()
                    if not release_old.wait(timeout=3):
                        raise AssertionError("old recognizer was not released")
                return DirectoryScrapeRecognizerLifecycleTests._match(self.endpoint)

            def close(self):
                self.close_calls += 1

        with patch("app.modules.nsfw.NsfwRecognizer", FakeRecognizer):
            thread = threading.Thread(
                target=lambda: old_results.append(
                    service._recognize("SSIS-001.mp4", "/", old_rules)
                )
            )
            thread.start()
            self.assertTrue(old_started.wait(timeout=2))
            new_result = service._recognize("SSIS-001.mp4", "/", new_rules)
            self.assertEqual(len(constructed), 2)
            self.assertEqual(constructed[0].close_calls, 0)
            self.assertEqual(new_result.external_id, new_rules.nsfw_metatube_endpoint)
            release_old.set()
            thread.join(timeout=3)

        self.assertFalse(thread.is_alive())
        self.assertEqual(old_results[0].external_id, old_rules.nsfw_metatube_endpoint)
        self.assertEqual(constructed[0].close_calls, 1)
        self.assertEqual(constructed[1].close_calls, 0)
        service.close()
        self.assertEqual(constructed[1].close_calls, 1)

    def test_directory_service_close_retries_failed_recognizer(self):
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, object()), scraper=MagicMock(), store=MagicMock(),
        )
        recognizer = MagicMock()
        recognizer.close.side_effect = [False, True]
        service._cached_nsfw_key = ("endpoint", "token", "", 8)
        service._cached_nsfw_recognizer = recognizer

        self.assertFalse(service.close())
        self.assertFalse(service._closed)
        self.assertTrue(service.close())
        self.assertTrue(service._closed)
        self.assertEqual(recognizer.close.call_count, 2)

    def test_failed_retired_recognizer_blocks_unbounded_config_generations(self):
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, object()), scraper=MagicMock(), store=MagicMock(),
        )
        constructed = []

        class FakeRecognizer:
            def __init__(self, endpoint, *_args, **_kwargs):
                self.endpoint = endpoint
                self.allow_close = endpoint != "http://metatube-a.invalid"
                self.close_calls = 0
                constructed.append(self)

            def close(self):
                self.close_calls += 1
                return self.allow_close

        rules_a = self._rules("http://metatube-a.invalid")
        rules_b = self._rules("http://metatube-b.invalid")
        rules_c = self._rules("http://metatube-c.invalid")
        with patch("app.modules.nsfw.NsfwRecognizer", FakeRecognizer):
            with service._nsfw_recognizer_lease(rules_a) as recognizer:
                self.assertIs(recognizer, constructed[0])
                with service._nsfw_recognizer_lease(rules_b) as recognizer:
                    self.assertIs(recognizer, constructed[1])
                    self.assertEqual(len(service._retired_nsfw_recognizers), 1)
            self.assertEqual(len(service._retired_nsfw_recognizers), 1)

            with service._nsfw_recognizer_lease(rules_c) as recognizer:
                self.assertIsNone(recognizer)
            self.assertEqual(len(constructed), 2)
            self.assertEqual(len(service._retired_nsfw_recognizers), 1)

            constructed[0].allow_close = True
            with service._nsfw_recognizer_lease(rules_c) as recognizer:
                self.assertIs(recognizer, constructed[2])
            self.assertEqual(constructed[1].close_calls, 1)

        self.assertEqual(len(service._retired_nsfw_recognizers), 0)
        self.assertTrue(service.close())

    def test_active_retired_recognizer_blocks_a_third_generation(self):
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, object()), scraper=MagicMock(), store=MagicMock(),
        )
        constructed = []

        class FakeRecognizer:
            def __init__(self, endpoint, *_args, **_kwargs):
                self.endpoint = endpoint
                self.close_calls = 0
                constructed.append(self)

            def close(self):
                self.close_calls += 1
                return True

        rules_a = self._rules("http://metatube-a.invalid")
        rules_b = self._rules("http://metatube-b.invalid")
        rules_c = self._rules("http://metatube-c.invalid")
        with patch("app.modules.nsfw.NsfwRecognizer", FakeRecognizer):
            with service._nsfw_recognizer_lease(rules_a) as recognizer_a:
                self.assertIs(recognizer_a, constructed[0])
                with service._nsfw_recognizer_lease(rules_b) as recognizer_b:
                    self.assertIs(recognizer_b, constructed[1])
                    with service._nsfw_recognizer_lease(rules_c) as recognizer_c:
                        self.assertIsNone(recognizer_c)
                    self.assertEqual(len(constructed), 2)
                    self.assertEqual(len(service._retired_nsfw_recognizers), 1)

            with service._nsfw_recognizer_lease(rules_c) as recognizer_c:
                self.assertIs(recognizer_c, constructed[2])

        self.assertEqual(constructed[0].close_calls, 1)
        self.assertEqual(constructed[1].close_calls, 1)
        self.assertTrue(service.close())


class OrganizerRecognizerLifecycleTests(unittest.TestCase):
    @staticmethod
    def _rules(endpoint: str) -> OrganizeRules:
        return OrganizeRules(
            nsfw_enabled=True,
            nsfw_exclusive=True,
            nsfw_metatube_endpoint=endpoint,
        )

    def test_hot_config_switch_keeps_only_current_and_leased_retired_recognizer(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=MagicMock())
        old_rules = self._rules("http://metatube-old.invalid")
        new_rules = self._rules("http://metatube-new.invalid")
        old_started = threading.Event()
        release_old = threading.Event()
        constructed = []

        class FakeRecognizer:
            def __init__(self, endpoint, *_args, **_kwargs):
                self.endpoint = endpoint
                self.close_calls = 0
                constructed.append(self)

            def close(self):
                self.close_calls += 1
                return True

        def hold_old() -> None:
            with organizer._nsfw_recognizer_lease(old_rules):
                old_started.set()
                self.assertTrue(release_old.wait(timeout=2))

        with patch("app.modules.nsfw.NsfwRecognizer", FakeRecognizer):
            thread = threading.Thread(target=hold_old)
            thread.start()
            self.assertTrue(old_started.wait(timeout=2))
            with organizer._nsfw_recognizer_lease(new_rules):
                self.assertEqual(len(organizer._nsfw_recognizers), 1)
                self.assertEqual(len(organizer._retired_nsfw_recognizers), 1)
                self.assertEqual(constructed[0].close_calls, 0)
            release_old.set()
            thread.join(timeout=2)

        self.assertFalse(thread.is_alive())
        self.assertEqual(constructed[0].close_calls, 1)
        self.assertEqual(len(organizer._retired_nsfw_recognizers), 0)
        self.assertTrue(organizer.close())
        self.assertEqual(constructed[1].close_calls, 1)

    def test_failed_retired_recognizer_blocks_unbounded_config_generations(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=MagicMock())
        constructed = []

        class FakeRecognizer:
            def __init__(self, endpoint, *_args, **_kwargs):
                self.endpoint = endpoint
                self.allow_close = endpoint != "http://metatube-a.invalid"
                self.close_calls = 0
                constructed.append(self)

            def close(self):
                self.close_calls += 1
                return self.allow_close

        rules_a = self._rules("http://metatube-a.invalid")
        rules_b = self._rules("http://metatube-b.invalid")
        rules_c = self._rules("http://metatube-c.invalid")
        with patch("app.modules.nsfw.NsfwRecognizer", FakeRecognizer):
            with organizer._nsfw_recognizer_lease(rules_a) as recognizer:
                self.assertIs(recognizer, constructed[0])
                with organizer._nsfw_recognizer_lease(rules_b) as recognizer:
                    self.assertIs(recognizer, constructed[1])
                    self.assertEqual(len(organizer._retired_nsfw_recognizers), 1)
            self.assertEqual(len(organizer._retired_nsfw_recognizers), 1)

            with organizer._nsfw_recognizer_lease(rules_c) as recognizer:
                self.assertIsNone(recognizer)
            self.assertEqual(len(constructed), 2)
            self.assertEqual(len(organizer._retired_nsfw_recognizers), 1)

            constructed[0].allow_close = True
            with organizer._nsfw_recognizer_lease(rules_c) as recognizer:
                self.assertIs(recognizer, constructed[2])
            self.assertEqual(constructed[1].close_calls, 1)

        self.assertEqual(len(organizer._retired_nsfw_recognizers), 0)
        self.assertTrue(organizer.close())

    def test_active_retired_recognizer_blocks_a_third_generation(self):
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=MagicMock())
        constructed = []

        class FakeRecognizer:
            def __init__(self, endpoint, *_args, **_kwargs):
                self.endpoint = endpoint
                self.close_calls = 0
                constructed.append(self)

            def close(self):
                self.close_calls += 1
                return True

        rules_a = self._rules("http://metatube-a.invalid")
        rules_b = self._rules("http://metatube-b.invalid")
        rules_c = self._rules("http://metatube-c.invalid")
        with patch("app.modules.nsfw.NsfwRecognizer", FakeRecognizer):
            with organizer._nsfw_recognizer_lease(rules_a) as recognizer_a:
                self.assertIs(recognizer_a, constructed[0])
                with organizer._nsfw_recognizer_lease(rules_b) as recognizer_b:
                    self.assertIs(recognizer_b, constructed[1])
                    with organizer._nsfw_recognizer_lease(rules_c) as recognizer_c:
                        self.assertIsNone(recognizer_c)
                    self.assertEqual(len(constructed), 2)
                    self.assertEqual(len(organizer._retired_nsfw_recognizers), 1)

            with organizer._nsfw_recognizer_lease(rules_c) as recognizer_c:
                self.assertIs(recognizer_c, constructed[2])

        self.assertEqual(constructed[0].close_calls, 1)
        self.assertEqual(constructed[1].close_calls, 1)
        self.assertTrue(organizer.close())


class NsfwDownloadSourceTests(IsolatedDatabaseTestCase):
    def setUp(self):
        with db.get_conn() as conn:
            conn.execute("DELETE FROM download_request_keys")
            conn.execute("DELETE FROM download_requests")
        self.rules = OrganizeRules(
            target_dir_id="archive", nsfw_enabled=True,
            nsfw_source_ids='["adult-source","adult-other"]',
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
        )

    def _staging(self, source="task-dir", parent="adult-source", *, isolated=True):
        request_id, _ = download_requests_repo.create_download_request(
            f"request-{parent}-{source}", "magnet", title="test", source_value="magnet:?xt=urn:btih:" + "a" * 40,
        )
        self.assertTrue(download_requests_repo.claim_download_request(request_id, "guangya"))
        self.assertTrue(download_requests_repo.bind_download_request_guangya_staging(
            request_id, staging_id=source, parent_id=parent,
            staging_name="download-task", target_name="来源 / download-task",
        ))
        download_requests_repo.update_download_request(request_id, gy_isolated=int(isolated))
        return request_id

    def test_choices_use_existing_source_ids_and_current_names(self):
        from app.modules.organize_sources import list_nsfw_download_sources

        values = {
            "GY_ORGANIZE_SOURCE_DIRS": '[{"id":"ordinary","name":"普通"},{"id":"adult-source","name":"已改名的来源"},{"id":"adult-other","name":"第二来源"}]',
            "GY_ORGANIZE_NSFW_SOURCE_IDS": '["adult-source","adult-other"]',
        }
        with patch("app.config.get_bool", return_value=True), patch(
            "app.config.get", side_effect=lambda key, default="": values.get(key, default),
        ):
            self.assertEqual(list_nsfw_download_sources(), [
                {"id": "adult-source", "name": "已改名的来源"},
                {"id": "adult-other", "name": "第二来源"},
            ])
            values["GY_ORGANIZE_NSFW_SOURCE_IDS"] = '["removed-source"]'
            self.assertEqual(list_nsfw_download_sources(), [])
            values["GY_ORGANIZE_NSFW_SOURCE_IDS"] = "invalid json"
            self.assertEqual(list_nsfw_download_sources(), [])
        with patch("app.config.get_bool", return_value=False):
            self.assertEqual(list_nsfw_download_sources(), [])

    def test_staging_inherits_only_its_persisted_configured_parent(self):
        self._staging("adult-task")
        self._staging("ordinary-task", "ordinary")
        self._staging("not-isolated", isolated=False)
        self._staging("unscoped", "0")
        for source in ("adult-source", "adult-task", "ordinary-task", "not-isolated", "unscoped", "unknown", "", "0"):
            with self.subTest(source=source):
                rules = self.rules.for_source(source)
                expected = source in {"adult-source", "adult-task"}
                self.assertEqual(rules.nsfw_enabled, expected)
                self.assertEqual(rules.nsfw_exclusive, expected)
        # 历史普通下载没有隔离身份时，不能因目录名称或父ID猜成人分类。
        from dataclasses import replace
        self.assertFalse(replace(self.rules, nsfw_enabled=False).for_source("adult-task").nsfw_enabled)
        self.assertFalse(replace(self.rules, nsfw_source_ids='["adult-other"]').for_source("adult-task").nsfw_enabled)

    def test_duplicate_parent_evidence_stops_instead_of_guessing(self):
        self._staging("same-task", "adult-source")
        self._staging("same-task", "ordinary")
        with self.assertRaisesRegex(ValueError, "不唯一"):
            self.rules.for_source("same-task")

    def test_restart_and_confirmation_keep_same_scoped_rules(self):
        self._staging()
        snapshot = organize_rules_snapshot(self.rules.for_source("task-dir"))
        # 新建规则对象、重新读SQLite，不依赖上一次执行的内存意图。
        restored = OrganizeRules(**self.rules.__dict__).for_source("task-dir")
        self.assertTrue(restored.nsfw_exclusive)
        self.assertFalse(organize_rules_snapshot_changes(snapshot, restored))
        from app.modules.organize_confirmations import (
            _clean_confirmation_retry_is_current,
        )
        with patch.object(OrganizeRules, "from_config", return_value=OrganizeRules(**self.rules.__dict__)):
            self.assertTrue(_clean_confirmation_retry_is_current({
                "source_dir_id": "task-dir", "rules": snapshot,
            }, None))

    def test_manual_scope_uses_same_persisted_identity_without_cloud_dependency(self):
        self._staging()
        client = SimpleNamespace(file_info=Mock(side_effect=TimeoutError("cloud unavailable")))
        self.assertEqual(
            organize_rules_snapshot(self.rules.for_source("task-dir", client=client)),
            organize_rules_snapshot(self.rules.for_source("task-dir")),
        )
        client.file_info.assert_not_called()

    def test_disabled_scope_never_walks_cloud_parents(self):
        from dataclasses import replace
        client = SimpleNamespace(file_info=Mock(side_effect=AssertionError("unexpected lookup")))
        with patch("app.repositories.download_requests.get_guangya_staging_parent") as lookup:
            rules = replace(self.rules, nsfw_enabled=False).for_source("child", client=client)
        self.assertFalse(rules.nsfw_exclusive)
        client.file_info.assert_not_called()
        lookup.assert_not_called()

    def test_cloud_scope_walk_is_bounded_and_fails_closed(self):
        cases = (
            ({"child": {"parentId": "middle"}, "middle": SimpleNamespace(parent_id="adult-source")}, True, 2),
            ({"child": {"parent_id": "middle"}, "middle": {"parent_id": "child"}}, False, 2),
            ({"child": {"parent_id": "0"}}, False, 1),
            ({"child": None}, False, 1),
        )
        for tree, expected, count in cases:
            with self.subTest(tree=tree):
                client = SimpleNamespace(file_info=Mock(side_effect=tree.__getitem__))
                self.assertEqual(self.rules.for_source("child", client=client).nsfw_exclusive, expected)
                self.assertEqual(client.file_info.call_count, count)
        client = SimpleNamespace(file_info=Mock(side_effect=lambda value: {"parent_id": str(int(value) + 1)}))
        self.assertFalse(self.rules.for_source("1", client=client).nsfw_exclusive)
        self.assertEqual(client.file_info.call_count, 96)

    def test_staging_without_metatube_match_does_not_fall_back_to_tmdb(self):
        self._staging()
        rules = self.rules.for_source("task-dir")
        scraper = TMDBScraper()
        scraper.match = MagicMock()
        organizer = Organizer(client=cast(GuangYaClient, object()), scraper=scraper)
        recognizer = MagicMock()
        recognizer.match.return_value = None
        with patch.object(organizer, "_nsfw_recognizer_lease", return_value=nullcontext(recognizer)):
            match = organizer._resolve_plan_match(
                GuangYaFile("file", "SSIS-001.mp4", False, 1, "e", "task-dir"), rules,
                match_name="SSIS-001.mp4", parent_path="download-task",
                recognition_media_type_hint="", match_override=None,
                recognition_work_cache=None, recognition_work_cache_key=None,
            )
        recognizer.match.assert_called_once()
        scraper.match.assert_not_called()
        assert match is not None
        self.assertTrue(match.need_confirm)
        self.assertEqual(match.provider, "metatube")

    def test_dispatch_download_completion_and_duplicate_use_one_scoped_task(self):
        from app.modules.download_dispatcher import dispatch_request
        from app.modules.download_tracker import DownloadTracker

        request_id, _ = download_requests_repo.create_download_request(
            "nsfw-dispatch", "magnet", title="test", source_value="magnet:?xt=urn:btih:" + "b" * 40,
        )
        def offline(_url, **kwargs):
            self.assertEqual(kwargs["target_dir_id"], "adult-source")
            self.assertTrue(kwargs["isolate_task"])
            staging = {"id": "isolated-download", "parent_id": "adult-source", "parent_name": "成人来源",
                       "name": "download-task", "isolated": True}
            kwargs["on_staging_created"](staging)
            return {"ok": True, "task_ids": ["cloud-task"], "selected_count": 1,
                    "decision": {"target_dir_id": "isolated-download", "target_dir_name": "成人来源 / download-task"},
                    "staging": staging}
        with patch("app.modules.download_dispatcher.submit_offline", side_effect=offline) as submit, patch(
            "app.modules.download_dispatcher._recover_guangya_magnet_torrent", return_value=None,
        ):
            self.assertTrue(dispatch_request(request_id, "guangya", gy_target_dir="adult-source", gy_target_name="成人来源")["ok"])
            self.assertTrue(dispatch_request(request_id, "guangya", gy_target_dir="adult-source")["duplicate"])
            submit.assert_called_once()
        download_requests_repo.update_download_request(request_id, gy_status="completed")
        seen = []
        def start(sources, rules, **kwargs):
            self.assertEqual(sources, [{"id": "isolated-download", "name": "成人来源 / download-task"}])
            self.assertEqual(kwargs["download_request_ids"], [request_id])
            seen.append(rules.for_source(sources[0]["id"]))
            return {"ok": True}
        manager = SimpleNamespace(start=MagicMock(side_effect=start))
        with patch("app.modules.download_tracker.get_organize_manager", return_value=manager), patch(
            "app.modules.download_tracker.get", side_effect=lambda key, default="": "archive" if key == "GY_ORGANIZE_TARGET_DIR" else default,
        ), patch.object(OrganizeRules, "from_config", return_value=self.rules), patch.object(DownloadTracker, "_publish_lifecycle"):
            tracker = DownloadTracker()
            client = MagicMock(logged_in=True)
            client.file_info.return_value = GuangYaFile(
                "isolated-download", "download-task", True, 0, "", "adult-source",
            )
            client.list_dir.return_value = [GuangYaFile("video", "SSIS-001.mp4", False, 1024, "etag", "isolated-download")]
            with patch("app.modules.download_tracker.GuangYaClient", return_value=client):
                row = download_requests_repo.get_download_request(request_id)
                tracker._start_organize(row)
                manager.start.assert_not_called()
                self.assertFalse(tracker._staging_ready_for_organize(row))
                observed = download_requests_repo.get_download_request(request_id)
                self.assertTrue(tracker._staging_ready_for_organize(observed))
            tracker._start_organize(observed)
            DownloadTracker()._start_organize(download_requests_repo.get_download_request(request_id))
        manager.start.assert_called_once()
        self.assertTrue(seen[0].nsfw_exclusive)
        self.assertEqual(seen[0].target_dir_id, "archive")


if __name__ == "__main__":
    unittest.main()
