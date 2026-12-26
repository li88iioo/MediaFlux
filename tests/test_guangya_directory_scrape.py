"""光鸭目录级手动刮削与自动匹配回归测试。"""
from __future__ import annotations

from app.modules.process_lock import CrossProcessLock

from typing import Any, cast
from app.clients.guangya import GuangYaClient
from app.clients.tmdb import TMDBClient

import asyncio
import json
import re
import time
import unittest
import pytest
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from app import database as db
from app.clients.guangya import GuangYaFile
from app.config import web_credentials
from app.main import create_app
from app.modules.organize import OrganizeRules
from app.modules.scraper import Candidate, MatchResult, TMDBScraper
from tests.support import (
    _ParsingScraper, _DirectoryScrapeTMDB,
    InitializedWebTestCase,
    IsolatedDatabaseTestCase,
    assert_present,
    isolated_test_database,
)


def _dir(file_id: str, name: str, parent_id: str = "0") -> GuangYaFile:
    return GuangYaFile(
        file_id, name, True, 0, f"etag-{file_id}", parent_id, updated_at=1,
    )


def _file(
    file_id: str,
    name: str,
    parent_id: str,
    *,
    size: int = 1024 * 1024 * 1024,
    etag: str = "",
) -> GuangYaFile:
    return GuangYaFile(file_id, name, False, size, etag or f"etag-{file_id}", parent_id)


class _TreeClient:
    def __init__(self, tree: dict[str, list[GuangYaFile]], infos: dict[str, GuangYaFile]):
        self.tree = tree
        self.infos = infos

    def list_dir(self, directory_id: str) -> list[GuangYaFile]:
        return list(self.tree.get(directory_id, []))

    def file_info(self, file_id: str) -> GuangYaFile | None:
        return self.infos.get(file_id)


class _MutableTreeClient(_TreeClient):
    supports_guarded_empty_directory_delete = True

    def __init__(self, tree: dict[str, list[GuangYaFile]], infos: dict[str, GuangYaFile]):
        super().__init__(tree, infos)
        self._sequence = 0
        self.deleted: list[str] = []

    def create_dir(self, name: str, parent_id: str = "0") -> str:
        self._sequence += 1
        file_id = f"created-{self._sequence}"
        directory = _dir(file_id, name, parent_id)
        self.infos[file_id] = directory
        self.tree.setdefault(parent_id, []).append(directory)
        self.tree[file_id] = []
        return file_id

    def move(self, file_ids: list[str], parent_id: str) -> bool:
        for file_id in file_ids:
            item = self.infos[file_id]
            self.tree[item.parent_id] = [
                current for current in self.tree.get(item.parent_id, [])
                if current.file_id != file_id
            ]
            moved = GuangYaFile(
                item.file_id,
                item.name,
                item.is_dir,
                item.size,
                item.etag,
                parent_id,
            )
            self.infos[file_id] = moved
            self.tree.setdefault(parent_id, []).append(moved)
        return True

    def rename(self, file_id: str, new_name: str) -> bool:
        item = self.infos[file_id]
        renamed = GuangYaFile(
            item.file_id,
            new_name,
            item.is_dir,
            item.size,
            item.etag,
            item.parent_id,
        )
        self.infos[file_id] = renamed
        self.tree[item.parent_id] = [
            renamed if current.file_id == file_id else current
            for current in self.tree.get(item.parent_id, [])
        ]
        return True

    def delete(self, file_ids: list[str]) -> bool:
        for file_id in file_ids:
            item = self.infos.get(file_id)
            if item is None:
                continue
            if item.is_dir and self.tree.get(file_id):
                raise RuntimeError("目录非空")
            self.tree[item.parent_id] = [
                current
                for current in self.tree.get(item.parent_id, [])
                if current.file_id != file_id
            ]
            self.tree.pop(file_id, None)
            self.infos.pop(file_id, None)
            self.deleted.append(file_id)
        return True

    def delete_empty_directory(
        self,
        file_id: str,
        *,
        expected_etag: str = "",
        expected_updated_at: int = 0,
    ) -> bool:
        item = self.infos.get(file_id)
        if item is None or not item.is_dir:
            raise RuntimeError("目录状态已变化")
        if expected_etag and item.etag != expected_etag:
            raise RuntimeError("目录版本已变化")
        if expected_updated_at and item.updated_at != expected_updated_at:
            raise RuntimeError("目录更新时间已变化")
        if self.list_dir(file_id):
            raise RuntimeError("目录非空")
        return self.delete([file_id])


class _EventuallyConsistentTreeClient(_MutableTreeClient):
    """模拟光鸭创建目录成功后，父目录列表短时间仍不可见新目录。"""

    def __init__(self, tree: dict[str, list[GuangYaFile]], infos: dict[str, GuangYaFile]):
        super().__init__(tree, infos)
        self.create_calls: list[tuple[str, str]] = []

    def create_dir(self, name: str, parent_id: str = "0") -> str:
        file_id = super().create_dir(name, parent_id)
        self.create_calls.append((parent_id, name))
        self.tree[parent_id] = [
            item for item in self.tree.get(parent_id, [])
            if item.file_id != file_id
        ]
        return file_id




class DirectoryMediaInspectorTests(unittest.TestCase):
    def test_inspection_content_fingerprint_ignores_notifications_without_cloud_writes(self):
        from app.modules.directory_media import DirectoryMediaInspector

        video = _file("video", "Iron.Man.2008.mkv", "source")
        client = _MutableTreeClient(
            {"source": [video], "archive": []},
            {"source": _dir("source", "钢铁侠"), "archive": _dir("archive", "媒体库"), "video": video},
        )
        inspector = DirectoryMediaInspector(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _ParsingScraper()),
        )
        rules = OrganizeRules(target_dir_id="archive", small_file_mb=0)
        current = replace(rules, notify_enabled=False, library_notify=False, strm_detail_notify=False)
        before = dict(client.infos)
        with patch.object(client, "create_dir", side_effect=AssertionError("检查不得写入")), \
            patch.object(client, "move", side_effect=AssertionError("检查不得写入")), \
            patch.object(client, "rename", side_effect=AssertionError("检查不得写入")), \
            patch.object(client, "delete", side_effect=AssertionError("检查不得写入")):
            for inspect, identifier in ((inspector.inspect, "source"), (inspector.inspect_file, "video")):
                original = inspect(identifier, rules)
                refreshed = inspect(identifier, current)
                self.assertEqual(original.fingerprint, refreshed.fingerprint)
                self.assertNotEqual(original.fingerprint_for_rules(rules), refreshed.fingerprint_for_rules(current))
        self.assertEqual(client.infos, before)

    def test_directory_inspection_excludes_samples_before_primary_media_grouping(self):
        from app.modules.directory_media import DirectoryMediaInspector
        from app.modules.directory_scrape_errors import DirectoryScrapeRequestError

        main = _file("main", "Iron.Man.2008.mkv", "source")
        sample = _file("sample", "sample.mp4", "source")
        proof_dir = _dir("proof", "Proof", "source")
        proof = _file("proof-video", "Iron.Man.2008.mkv", "proof")
        tree = {"source": [main, sample, proof_dir], "proof": [proof], "archive": []}
        infos = {"source": _dir("source", "Iron Man (2008)"),
                 "archive": _dir("archive", "媒体库"), "proof": proof_dir,
                 "sample": sample}
        inspector = DirectoryMediaInspector(client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=cast(TMDBScraper, _ParsingScraper()))
        rules = OrganizeRules(target_dir_id="archive", small_file_mb=0)
        inspection = inspector.inspect("source", rules)
        self.assertEqual([item.file_id for item in inspection.videos], ["main"])
        self.assertEqual(inspection.counts["video"], 1)
        self.assertFalse(inspection.pending_videos)
        # 真正的单文件人工检查入口不受目录自动过滤影响。
        self.assertEqual(inspector.inspect_file("sample", rules).videos[0].file_id, "sample")
        tree["source"] = [sample, proof_dir]
        with self.assertRaisesRegex(DirectoryScrapeRequestError, "没有支持的视频"):
            inspector.inspect("source", rules)

    def test_dynamis_b_global_filename_uses_shared_clean_title_in_guangya_inspection(self):
        from app.modules.directory_media import DirectoryMediaInspector

        filename = (
            "[Dynamis One] Ever Night - 06 "
            "(B-Global Donghua 1920x832 HEVC AAC MKV) [B2088D0F].mkv"
        )
        tree = {
            "incoming": [_file("episode", filename, "incoming")],
            "archive": [],
        }
        infos = {
            "incoming": _dir("incoming", "tv"),
            "archive": _dir("archive", "媒体库"),
            "episode": tree["incoming"][0],
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "incoming",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.suggested_query, "Ever Night")
        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.videos[0].episode, 6)

    def test_movie_versions_are_one_media_group(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "movie-dir": [
                _file("v1", "Iron.Man.2008.1080p.mkv", "movie-dir"),
                _file("v2", "Iron.Man.2008.2160p.mkv", "movie-dir"),
                _file("s1", "Iron.Man.2008.chs.srt", "movie-dir", size=1024),
            ],
            "archive": [],
        }
        infos = {
            "movie-dir": _dir("movie-dir", "钢铁侠"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=cast(TMDBScraper, _ParsingScraper()),
        ).inspect(
            "movie-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.directory_name, "钢铁侠")
        self.assertEqual(inspection.media_type, "movie")
        self.assertEqual(inspection.suggested_query, "钢铁侠")
        self.assertEqual(inspection.counts, {"video": 2, "subtitle": 1, "metadata": 0})
        self.assertEqual([item.file_id for item in inspection.videos], ["v1", "v2"])
        self.assertFalse(inspection.mixed)
        self.assertEqual(len(inspection.fingerprint), 64)

    def test_ordinal_season_directory_is_cleaned_and_prefills_second_season(self):
        from app.modules.directory_media import DirectoryMediaInspector

        directory_name = (
            "[H-Enc] Arifureta Shokugyou de Sekai Saikyou "
            "2nd Season (BDRip 1080p HEVC FLAC)"
        )
        tree = {
            "show-dir": [
                _file(
                    "e1",
                    "01.mkv",
                    "show-dir",
                ),
                _file(
                    "e2",
                    "Arifureta Shokugyou de Sekai Saikyou - 02.mkv",
                    "show-dir",
                ),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", directory_name),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.suggested_query, "Arifureta Shokugyou de Sekai Saikyou")
        self.assertEqual(inspection.season, 2)
        self.assertEqual([item.episode for item in inspection.videos], [1, 2])

    def test_bracketed_year_directory_infers_first_season_instead_of_year(self):
        from app.modules.directory_media import DirectoryMediaInspector

        directory_name = (
            "[GM-Team][国漫][东大高武学院][Oriental Martial Academy]"
            "[2026][01-04][GB][4K HEVC 10Bit]"
        )
        tree = {
            "show-dir": [
                _file(
                    "e1",
                    "[GM-Team][国漫][东大高武学院][Oriental Martial Academy]"
                    "[2026][01][GB][4K HEVC 10Bit].mp4",
                    "show-dir",
                ),
                _file(
                    "e4",
                    "[GM-Team][国漫][东大高武学院][Oriental Martial Academy]"
                    "[2026][04][GB][4K HEVC 10Bit].mp4",
                    "show-dir",
                ),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", directory_name),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper()
        ).inspect(
            "show-dir", OrganizeRules(target_dir_id="archive", small_file_mb=0)
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.season, 1)
        self.assertTrue(inspection.season_inferred)
        self.assertEqual(
            [(item.season, item.episode) for item in inspection.videos],
            [(None, 1), (None, 4)],
        )

    def test_parent_ordinal_attack_alias_supplies_directory_season_for_bare_files(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file("e1", "01.mkv", "show-dir"),
                _file("e2", "02.mkv", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "不要欺负我，长瀞同学 2nd Attack"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper()
        ).inspect(
            "show-dir", OrganizeRules(target_dir_id="archive", small_file_mb=0)
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.season, 2)
        self.assertTrue(inspection.season_inferred)
        self.assertEqual([item.episode for item in inspection.videos], [1, 2])

    def test_single_explicit_season_is_inherited_by_bare_episode_files(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file("e1", "Example.Show.S02E01.mkv", "show-dir"),
                _file("e2", "Example Show - 02.mkv", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper()
        ).inspect(
            "show-dir", OrganizeRules(target_dir_id="archive", small_file_mb=0)
        )

        self.assertEqual(inspection.season, 2)
        self.assertTrue(inspection.season_inferred)
        self.assertEqual([item.episode for item in inspection.videos], [2, 1])

    def test_directory_and_explicit_file_season_conflict_is_rejected(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file("e1", "Example.Show.S01E01.mkv", "show-dir"),
                _file("e2", "Example.Show.S01E02.mkv", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show Season 02"),
            "archive": _dir("archive", "媒体库"),
        }

        with self.assertRaisesRegex(ValueError, "目录季号与文件季号冲突"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper()
            ).inspect(
                "show-dir", OrganizeRules(target_dir_id="archive", small_file_mb=0)
            )

    def test_season_marker_and_bare_episode_are_preserved_in_directory_snapshot(self):
        from app.modules.directory_media import DirectoryMediaInspector

        name = (
            "Arifureta Shokugyou de Sekai Saikyou Season 3 - 16.mkv"
        )
        tree = {
            "show-dir": [_file("e16", name, "show-dir")],
            "archive": [],
        }
        infos = {
            "show-dir": _dir(
                "show-dir",
                "[H-Enc] Arifureta Shokugyou de Sekai Saikyou "
                "Season 3 (BDRip 1080p HEVC FLAC)",
            ),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper()
        ).inspect(
            "show-dir", OrganizeRules(target_dir_id="archive", small_file_mb=0)
        )

        self.assertEqual(inspection.season, 3)
        self.assertEqual(inspection.videos[0].episode, 16)

    def test_episode_files_are_one_tv_group(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [_dir("season-1", "Season 1", "show-dir")],
            "season-1": [
                _file("e1", "Example.Show.S01E01.mkv", "season-1"),
                _file("e2", "Example.Show.S01E02.mkv", "season-1"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "示例剧"),
            "season-1": _dir("season-1", "Season 1", "show-dir"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=cast(TMDBScraper, _ParsingScraper()),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(
            [(item.relative_dir, item.season, item.episode) for item in inspection.videos],
            [("Season 1", 1, 1), ("Season 1", 1, 2)],
        )

    def test_bare_episode_files_in_multiple_season_directories_keep_each_season(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _dir("season-1", "Season 01", "show-dir"),
                _dir("season-2", "Season 02", "show-dir"),
            ],
            "season-1": [_file("s1e1", "01.mkv", "season-1")],
            "season-2": [_file("s2e1", "01.mkv", "season-2")],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "season-1": _dir("season-1", "Season 01", "show-dir"),
            "season-2": _dir("season-2", "Season 02", "show-dir"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper()
        ).inspect(
            "show-dir", OrganizeRules(target_dir_id="archive", small_file_mb=0)
        )

        self.assertIsNone(inspection.season)
        self.assertEqual(
            [(item.relative_dir, item.season, item.episode) for item in inspection.videos],
            [("Season 01", 1, 1), ("Season 02", 2, 1)],
        )

    def test_all_weak_files_across_distinct_show_directories_are_rejected(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "root": [
                _dir("show-a", "Show A", "root"),
                _dir("show-b", "Show B", "root"),
            ],
            "show-a": [_file("a1", "01.mkv", "show-a")],
            "show-b": [_file("b1", "01.mkv", "show-b")],
            "archive": [],
        }
        infos = {
            "root": _dir("root", "Downloads"),
            "show-a": _dir("show-a", "Show A", "root"),
            "show-b": _dir("show-b", "Show B", "root"),
            "archive": _dir("archive", "媒体库"),
        }

        with self.assertRaisesRegex(ValueError, "多个低信息媒体子目录"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper()
            ).inspect(
                "root", OrganizeRules(target_dir_id="archive", small_file_mb=0)
            )

    def test_real_ani_episode_directory_is_one_tv_group(self):
        from app.modules.directory_media import DirectoryMediaInspector

        directory_name = (
            "[ANi] 被解雇的暗黑士兵（30多岁）开始了慢生活的第二人生"
            "（仅限港澳台)"
        )
        tree = {
            "show-dir": [
                _file(
                    f"e{episode}",
                    f"被解僱的暗黑士兵 開始了慢生活的第二人生 - {episode:02d} .mp4",
                    "show-dir",
                )
                for episode in range(1, 13)
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", directory_name),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.season, 1)
        self.assertTrue(inspection.season_inferred)
        self.assertEqual([item.episode for item in inspection.videos], list(range(1, 13)))
        self.assertEqual(
            inspection.suggested_query,
            "被解雇的暗黑士兵（30多岁）开始了慢生活的第二人生",
        )

    def test_episode_directory_keeps_single_weak_video_for_manual_confirmation(self):
        from app.modules.directory_media import DirectoryMediaInspector

        episodes = [
            _file(
                f"e{episode}",
                f"Example.Show.S01E{episode:02d}.mkv",
                "show-dir",
            )
            for episode in range(1, 13)
        ]
        tree = {
            "show-dir": [*episodes, _file("unknown", "x.mp4", "show-dir")],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=cast(TMDBScraper, _ParsingScraper()),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(len(inspection.videos), 12)
        self.assertEqual(inspection.counts["pending_video"], 1)
        self.assertEqual(inspection.counts["video_total"], 13)
        self.assertTrue(inspection.mixed)
        self.assertEqual(inspection.pending_videos[0].file.file_id, "unknown")
        self.assertIn("保留在源目录", inspection.pending_videos[0].reason)

    def test_same_series_file_without_episode_does_not_reject_directory(self):
        from app.modules.directory_media import DirectoryMediaInspector

        title = "Boukensha ni Naritai to Miyako ni Deteitta Musume ga S-Rank"
        episodes = [
            _file(
                f"e{episode}",
                f"[orion origin] {title} - {episode:02d} [1080p].mp4",
                "show-dir",
            )
            for episode in range(1, 13)
        ]
        tree = {
            "show-dir": [
                *episodes,
                _file("unpositioned", f"[orion origin] {title} .mp4", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", f"[orion origin] {title} [01-12]"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.counts["video"], 12)
        self.assertEqual(inspection.counts["pending_video"], 1)
        self.assertEqual(inspection.counts["video_total"], 13)
        self.assertEqual(inspection.suggested_query, title.replace("-", " "))
        self.assertNotIn("unpositioned", {item.file_id for item in inspection.videos})
        self.assertEqual(inspection.pending_videos[0].file.file_id, "unpositioned")
        self.assertIn("未识别到集号", inspection.pending_videos[0].reason)

    def test_single_clearly_named_other_series_is_isolated_instead_of_blocking_primary(self):
        from app.modules.directory_media import DirectoryMediaInspector

        episodes = [
            _file(
                f"e{episode}",
                f"Example.Show.S01E{episode:02d}.mkv",
                "show-dir",
            )
            for episode in range(1, 12)
        ]
        tree = {
            "show-dir": [
                *episodes,
                _file("other", "Different.Show.S01E01.mkv", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=cast(TMDBScraper, _ParsingScraper()),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.counts["video"], 11)
        self.assertEqual(inspection.counts["pending_video"], 1)
        self.assertEqual(inspection.pending_videos[0].file.file_id, "other")
        self.assertIn("隔离", inspection.pending_videos[0].reason)
        self.assertNotIn("other", {item.file_id for item in inspection.videos})

    def test_two_complete_series_groups_are_rejected_even_with_equal_episode_numbers(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                *[
                    _file(f"a{episode}", f"Alpha.Show.S01E{episode:02d}.mkv", "show-dir")
                    for episode in range(1, 7)
                ],
                *[
                    _file(f"b{episode}", f"Beta.Show.S01E{episode:02d}.mkv", "show-dir")
                    for episode in range(1, 7)
                ],
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Mixed Shows"),
            "archive": _dir("archive", "媒体库"),
        }

        with self.assertRaisesRegex(ValueError, "多个不同媒体"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)),
                scraper=cast(TMDBScraper, _ParsingScraper()),
            ).inspect(
                "show-dir",
                OrganizeRules(target_dir_id="archive", small_file_mb=0),
            )

    def test_weak_sample_with_episode_token_still_requires_manual_confirmation(self):
        from app.modules.directory_media import DirectoryMediaInspector

        episodes = [
            _file(f"e{episode}", f"Example.Show.S01E{episode:02d}.mkv", "show-dir")
            for episode in range(1, 5)
        ]
        tree = {
            "show-dir": [*episodes, _file("sample", "sample.S01E01.mkv", "show-dir")],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=cast(TMDBScraper, _ParsingScraper()),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual({item.file_id for item in inspection.videos}, {"e1", "e2", "e3", "e4"})
        self.assertEqual(inspection.pending_videos[0].file.file_id, "sample")

    def test_other_series_ova_cannot_bypass_mixed_media_guard(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file("e1", "Example.Show.S01E01.mkv", "show-dir"),
                _file("e2", "Example.Show.S01E02.mkv", "show-dir"),
                _file("e3", "Example.Show.S01E03.mkv", "show-dir"),
                _file("ova", "Other.Show.OVA.mkv", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "archive": _dir("archive", "媒体库"),
        }

        with self.assertRaisesRegex(ValueError, "多个不同媒体"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)),
                scraper=cast(TMDBScraper, _ParsingScraper()),
            ).inspect(
                "show-dir",
                OrganizeRules(target_dir_id="archive", small_file_mb=0),
            )

    def test_traditional_and_simplified_episode_titles_share_one_group(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file(
                    "e1",
                    "被解僱的暗黑士兵 開始了慢生活的第二人生 - 01 .mp4",
                    "show-dir",
                ),
                _file(
                    "e2",
                    "被解雇的暗黑士兵 开始了慢生活的第二人生 - 02 .mp4",
                    "show-dir",
                ),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "被解雇的暗黑士兵开始了慢生活的第二人生"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual([item.episode for item in inspection.videos], [1, 2])

    def test_single_parenthesized_series_qualifier_does_not_split_group(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file(
                    "e1",
                    "被解僱的暗黑士兵 開始了慢生活的第二人生 - 01 .mp4",
                    "show-dir",
                ),
                _file(
                    "e2",
                    "被解僱的暗黑士兵（30多岁）開始了慢生活的第二人生 - 02 .mp4",
                    "show-dir",
                ),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "被解雇的暗黑士兵（30多岁）开始了慢生活的第二人生"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.counts["video"], 2)

    def test_special_only_generic_directory_requires_manual_tmdb_confirmation(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "root": [_dir("extras", "Specials", "root")],
            "extras": [_file("ova", "OVA.mkv", "extras")],
            "archive": [],
        }
        infos = {
            "root": _dir("root", "1"),
            "extras": _dir("extras", "Specials", "root"),
            "archive": _dir("archive", "媒体库"),
        }
        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper(),
        ).inspect("root", OrganizeRules(target_dir_id="archive", small_file_mb=0))

        self.assertTrue(inspection.requires_manual_match)
        self.assertIn("人工选择", inspection.manual_match_reason)
        self.assertEqual([(item.season, item.episode) for item in inspection.videos], [(0, 1)])

    def test_special_only_named_work_directory_can_still_auto_match(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show": [_file("ova", "OVA.mkv", "show")],
            "archive": [],
        }
        infos = {
            "show": _dir("show", "Kono Subarashii Sekai ni Shukufuku wo!"),
            "archive": _dir("archive", "媒体库"),
        }
        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=TMDBScraper(),
        ).inspect("show", OrganizeRules(target_dir_id="archive", small_file_mb=0))

        self.assertFalse(inspection.requires_manual_match)

    def test_ova_is_grouped_with_numbered_episodes_as_a_tv_special(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file("e1", "Kono Subarashii Sekai ni Shukufuku wo! - 01.mkv", "show-dir"),
                _file("ova", "Kono Subarashii Sekai ni Shukufuku wo! - OVA.mkv", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Kono Subarashii Sekai ni Shukufuku wo!"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(
            [(item.file_id, item.season, item.episode) for item in inspection.videos],
            [("e1", None, 1), ("ova", 0, 1)],
        )

    def test_numbered_ncop_nced_are_grouped_with_bracketed_mp4_episodes(self):
        from app.modules.directory_media import DirectoryMediaInspector

        title = "Isekai_Maou_to_Shoukan_Shoujo_no_Dorei_Majutsu"
        tree = {
            "show-dir": [
                _file("e1", f"[KTXP][{title}][01][BIG5][1080p][BDrip].mp4", "show-dir"),
                _file("e2", f"[KTXP][{title}][02][BIG5][1080p][BDrip].mp4", "show-dir"),
                _file("nced1", f"[KTXP][{title}][NCED1][BIG5][1080p][BDrip].mp4", "show-dir"),
                _file("ncop", f"[KTXP][{title}][NCOP][BIG5][1080p][BDrip].mp4", "show-dir"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", title),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(
            inspection.suggested_query,
            "Isekai Maou to Shoukan Shoujo no Dorei Majutsu",
        )
        self.assertEqual(
            [(item.file_id, item.season, item.episode) for item in inspection.videos],
            [("e1", None, 1), ("e2", None, 2), ("nced1", 0, 1), ("ncop", 0, 2)],
        )

    def test_extra_subdirectory_is_grouped_as_tv_specials(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file(
                    "e1",
                    "Kono Subarashii Sekai ni Shukufuku wo! 2 - 01.mkv",
                    "show-dir",
                ),
                _dir("extras", "Extra", "show-dir"),
            ],
            "extras": [
                _file("nced", "NCED.mkv", "extras"),
                _file("ncop", "NCOP.mkv", "extras"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir(
                "show-dir",
                "Kono Subarashii Sekai ni Shukufuku wo! 2nd Season",
            ),
            "extras": _dir("extras", "Extra", "show-dir"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.season, 2)
        self.assertEqual(
            [
                (item.file_id, item.relative_dir, item.season, item.episode)
                for item in inspection.videos
            ],
            [
                ("e1", "", None, 1),
                ("nced", "Extra", 0, 1),
                ("ncop", "Extra", 0, 2),
            ],
        )

    def test_extra_menu_videos_are_grouped_as_tv_specials(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file(
                    "e1",
                    "Isekai Maou to Shoukan Shoujo no Dorei Majutsu - 01.mkv",
                    "show-dir",
                ),
                _file(
                    "e2",
                    "Isekai Maou to Shoukan Shoujo no Dorei Majutsu - 02.mkv",
                    "show-dir",
                ),
                _dir("extras", "Extra", "show-dir"),
            ],
            "extras": [
                _file("menu-1", "Menu 1-1.mkv", "extras"),
                _file("menu-2", "Menu 1-2.mkv", "extras"),
            ],
            "archive": [],
        }
        infos = {
            "show-dir": _dir(
                "show-dir",
                "Isekai Maou to Shoukan Shoujo no Dorei Majutsu",
            ),
            "extras": _dir("extras", "Extra", "show-dir"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        snapshots = {item.file_id: item for item in inspection.videos}
        self.assertEqual(set(snapshots), {"e1", "e2", "menu-1", "menu-2"})
        self.assertEqual((snapshots["menu-1"].season, snapshots["menu-1"].episode), (0, 1))
        self.assertEqual((snapshots["menu-2"].season, snapshots["menu-2"].episode), (0, 2))

    def test_sps_path_ncop_and_omnibus_are_grouped_as_tv_specials(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "show-dir": [
                _file("e1", "Arifureta Shokugyou de Sekai Saikyou - 01.mkv", "show-dir"),
                _file("ncop", "NCOP.mkv", "show-dir"),
                _file("omnibus", "Arifureta Shokugyou de Sekai Saikyou.OMNIBUS.mkv", "show-dir"),
                _dir("sps", "SPs", "show-dir"),
            ],
            "sps": [_file("feature", "Featurette.mkv", "sps")],
            "archive": [],
        }
        infos = {
            "show-dir": _dir(
                "show-dir",
                "[H-Enc] Arifureta Shokugyou de Sekai Saikyou 2nd Season",
            ),
            "sps": _dir("sps", "SPs", "show-dir"),
            "archive": _dir("archive", "媒体库"),
        }

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=TMDBScraper(),
        ).inspect(
            "show-dir",
            OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )

        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual(inspection.season, 2)
        by_id = {item.file_id: item for item in inspection.videos}
        self.assertEqual((by_id["e1"].season, by_id["e1"].episode), (None, 1))
        self.assertEqual((by_id["ncop"].season, by_id["ncop"].episode), (0, 2))
        self.assertEqual((by_id["omnibus"].season, by_id["omnibus"].episode), (0, 1))
        self.assertEqual((by_id["feature"].season, by_id["feature"].episode), (0, 3))

    def test_distinct_video_child_directories_are_rejected_as_mixed(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "mixed": [
                _dir("iron-man", "钢铁侠", "mixed"),
                _dir("captain", "美国队长", "mixed"),
            ],
            "iron-man": [_file("v1", "Iron.Man.2008.mkv", "iron-man")],
            "captain": [_file("v2", "Captain.America.2011.mkv", "captain")],
            "archive": [],
        }
        infos = {
            "mixed": _dir("mixed", "漫威电影"),
            "iron-man": _dir("iron-man", "钢铁侠", "mixed"),
            "captain": _dir("captain", "美国队长", "mixed"),
            "archive": _dir("archive", "媒体库"),
        }

        with self.assertRaisesRegex(ValueError, "多个不同媒体"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)),
                scraper=cast(TMDBScraper, _ParsingScraper()),
            ).inspect(
                "mixed",
                OrganizeRules(target_dir_id="archive", small_file_mb=0),
            )

    def test_archive_target_inside_source_is_rejected(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "source": [
                _file("v1", "Iron.Man.2008.mkv", "source"),
                _dir("archive-child", "归档", "source"),
            ],
            "archive-child": [],
        }
        infos = {
            "source": _dir("source", "钢铁侠"),
            "archive-child": _dir("archive-child", "归档", "source"),
        }

        with self.assertRaisesRegex(ValueError, "归档目标位于所选目录内"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)),
                scraper=cast(TMDBScraper, _ParsingScraper()),
            ).inspect(
                "source",
                OrganizeRules(target_dir_id="archive-child", small_file_mb=0),
            )

    def test_distinct_movies_in_selected_directory_root_are_rejected(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "mixed": [
                _file("v1", "Iron.Man.2008.mkv", "mixed"),
                _file("v2", "Captain.America.2011.mkv", "mixed"),
            ],
            "archive": [],
        }
        infos = {
            "mixed": _dir("mixed", "漫威电影"),
            "archive": _dir("archive", "媒体库"),
        }
        with self.assertRaisesRegex(ValueError, "多个不同媒体"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)),
                scraper=cast(TMDBScraper, _ParsingScraper()),
            ).inspect("mixed", OrganizeRules(target_dir_id="archive", small_file_mb=0))

    def test_movie_and_episode_mix_is_rejected(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "mixed": [
                _file("movie", "Iron.Man.2008.mkv", "mixed"),
                _file("episode", "Example.Show.S01E01.mkv", "mixed"),
            ],
            "archive": [],
        }
        infos = {
            "mixed": _dir("mixed", "混合目录"),
            "archive": _dir("archive", "媒体库"),
        }
        with self.assertRaisesRegex(ValueError, "多个不同媒体"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)),
                scraper=cast(TMDBScraper, _ParsingScraper()),
            ).inspect("mixed", OrganizeRules(target_dir_id="archive", small_file_mb=0))

    def test_same_movie_in_resolution_subdirectories_is_not_mixed(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "movie": [_dir("1080", "1080p", "movie"), _dir("2160", "2160p", "movie")],
            "1080": [_file("v1", "Iron.Man.2008.mkv", "1080")],
            "2160": [_file("v2", "Iron.Man.2008.mkv", "2160")],
            "archive": [],
        }
        infos = {
            "movie": _dir("movie", "钢铁侠"),
            "1080": _dir("1080", "1080p", "movie"),
            "2160": _dir("2160", "2160p", "movie"),
            "archive": _dir("archive", "媒体库"),
        }
        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=cast(TMDBScraper, _ParsingScraper()),
        ).inspect("movie", OrganizeRules(target_dir_id="archive", small_file_mb=0))
        self.assertEqual(inspection.media_type, "movie")
        self.assertEqual(inspection.counts["video"], 2)

    def test_distinct_explicit_tmdb_ids_are_rejected(self):
        from app.modules.directory_media import DirectoryMediaInspector
        tree = {
            "mixed": [
                _file("v1", "Movie.A.{tmdb-100}.mkv", "mixed"),
                _file("v2", "Movie.B.{tmdb-200}.mkv", "mixed"),
            ],
            "archive": [],
        }
        infos = {"mixed": _dir("mixed", "混合"), "archive": _dir("archive", "媒体库")}
        with self.assertRaisesRegex(ValueError, "多个不同媒体"):
            DirectoryMediaInspector(
                client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=cast(TMDBScraper, _ParsingScraper())
            ).inspect("mixed", OrganizeRules(target_dir_id="archive", small_file_mb=0))


class DirectoryMediaValidationErrorTests(unittest.TestCase):
    def setUp(self):
        from app.modules.directory_media import DirectoryMediaInspector

        self.inspector_type = DirectoryMediaInspector
        self.rules = OrganizeRules(target_dir_id="archive", small_file_mb=0)

    def test_no_supported_video_is_explicit_request_error(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeRequestError

        client = _TreeClient(
            {"source": [_file("note", "README.txt", "source")], "archive": []},
            {"source": _dir("source", "空目录"), "archive": _dir("archive", "媒体库")},
        )
        with self.assertRaisesRegex(DirectoryScrapeRequestError, "没有支持的视频"):
            self.inspector_type(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _ParsingScraper())).inspect(
                "source", self.rules
            )

    def test_directory_cycle_is_explicit_request_error(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeRequestError

        client = _TreeClient(
            {"source": [_dir("source", "循环", "source")], "archive": []},
            {"source": _dir("source", "循环目录"), "archive": _dir("archive", "媒体库")},
        )
        with self.assertRaisesRegex(DirectoryScrapeRequestError, "循环引用"):
            self.inspector_type(client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _ParsingScraper())).inspect(
                "source", self.rules
            )

    def test_directory_depth_limit_is_explicit_request_error(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeRequestError

        tree = {"archive": []}
        infos = {"archive": _dir("archive", "媒体库")}
        for index in range(66):
            current = "source" if index == 0 else f"d{index}"
            child = f"d{index + 1}"
            tree[current] = [_dir(child, child, current)]
            infos.setdefault(current, _dir(current, current))
            infos[child] = _dir(child, child, current)
        with self.assertRaisesRegex(DirectoryScrapeRequestError, "64 层"):
            self.inspector_type(
                client=cast(GuangYaClient, _TreeClient(tree, infos)), scraper=cast(TMDBScraper, _ParsingScraper())
            ).inspect("source", self.rules)


class DirectoryEpisodeTitleIdentityTests(IsolatedDatabaseTestCase):
    def inspect_names(self, names, directory="作品目录"):
        from app.modules.directory_media import DirectoryMediaInspector

        videos = [_file(f"video-{i}", name, "source") for i, name in enumerate(names)]
        client = _TreeClient(
            {"source": videos, "archive": []},
            {
                "source": _dir("source", directory),
                "archive": _dir("archive", "媒体库"),
                **{item.file_id: item for item in videos},
            },
        )
        scraper = TMDBScraper()
        try:
            return DirectoryMediaInspector(cast(GuangYaClient, client), scraper).inspect(
                "source",
                OrganizeRules(target_dir_id="archive", small_file_mb=0),
            )
        finally:
            scraper.close()

    def test_staging_prefix_and_collection_markers_never_reach_suggested_query(self):
        # 离线下载隔离目录曾把“MF 99 豌豆字幕组… 01 24 73 96 合集 Fin”直接填进手动搜索框。
        release = (
            "[豌豆字幕组&LoliHouse] 关于我转生变成史莱姆这档事 第四季 _ Tensei Shitara Slime Datta Ken "
            "4th Season [01-24(73-96) 合集][WebRip 1080p HEVC-10bit AAC][简繁内封字幕][Fin]"
        )
        names = [
            f"[LoliHouse] Tensei Shitara Slime Datta Ken 4th Season - {episode} [WebRip 1080p].mkv"
            for episode in (73, 74)
        ]
        for prefix in ("MF-99-", "MF-download-"):
            with self.subTest(prefix=prefix):
                inspection = self.inspect_names(names, directory=prefix + release)
                self.assertEqual(inspection.directory_name, prefix + release)
                self.assertEqual(
                    inspection.suggested_query,
                    "关于我转生变成史莱姆这档事 Tensei Shitara Slime Datta Ken",
                )

    def test_staging_directory_keeps_original_name_for_season_override_rules(self):
        from app.modules import recognition_preprocess_rules

        rule = recognition_preprocess_rules.create_rule({
            "name": "下载批次第二季", "matcher_type": "regex",
            "pattern": r"^MF-(?:99|2026)-", "scope": "filename",
            "action": "season_override", "numeric_value": 2,
            "priority": 100, "disabled": False,
        })
        self.addCleanup(recognition_preprocess_rules.delete_rule, rule["id"])
        names = ["Example.Show.E01.mkv", "Example.Show.E02.mkv"]
        for prefix in ("MF-99-", "MF-2026-"):
            with self.subTest(prefix=prefix):
                inspection = self.inspect_names(names, directory=prefix + "Example Show")
                self.assertEqual(inspection.season, 2)
                self.assertFalse(inspection.season_inferred)
                self.assertEqual(inspection.directory_name, prefix + "Example Show")
                self.assertEqual(inspection.suggested_query, "Example Show")
                self.assertEqual(inspection.media_type, "tv")
                self.assertIsNone(inspection.episode)
                self.assertEqual([item.episode for item in inspection.videos], [1, 2])

    def test_real_release_names_with_episode_titles_keep_one_media_identity(self):
        # 真实云盘发布名样本；使用正式解析器，不用返回预设标题的替身。
        cases = [
            (
                "[Erai-raws] Evil or Live - 01~12 [1080p][Multiple Subtitle]",
                [
                    "[Erai-raws] Evil or Live - 01 [1080p][Multiple Subtitle].mkv",
                    "[Erai-raws] Evil or Live - 09.5 [1080p][Multiple Subtitle].mkv",
                    "[Erai-raws] Evil or Live - 12 END [1080p][Multiple Subtitle].mkv",
                ],
            ),
            (
                "[GM-Team][国漫][秦时明月之天行九歌][The Legend of Qin：Nine Songs of the Sky][AVC][GB][1080P]",
                [
                    "[GM-Team][国漫][秦时明月之天行九歌][The Legend of Qin：Nine Songs of the Sky][01][序章(上)][AVC][GB][1080P].mp4",
                    "[GM-Team][国漫][秦时明月之天行九歌][The Legend of Qin：Nine Songs of the Sky][02][序章(下)][AVC][GB][1080P].mp4",
                    "[GM-Team][国漫][秦时明月之天行九歌][The Legend of Qin：Nine Songs of the Sky][04][心之逆鳞(下)[AVC][GB][1080P].mp4",
                ],
            ),
            (
                "[GM-Team][国漫][万古仙穹 第1~3季][Wangu Xian Qiong Ⅰ~Ⅲ][01-12 Fin&01-12 Fin&01-13 Fin][AVC][GB][1080P]",
                [
                    "[GM-Team][国漫][万古仙穹 第1季][Wangu Xian Qiong Ⅰ][01][AVC][GB][1080P].mp4",
                    "[GM-Team][国漫][万古仙穹 第2季][Wangu Xian Qiong Ⅱ][01][AVC][GB][1080P].mp4",
                    "[GM-Team][国漫][万古仙穹 第3季][Wangu Xian Qiong Ⅲ][01][AVC][GB][1080P].mp4",
                ],
            ),
            (
                "[YMDR][国漫][神契幻奇谭][L.DART][2017][01-24][合集][1080P][HEVC][Chi][GB][MP4][ViPHD]",
                [
                    "[YMDR][L.DART][01]「赤瞳的偶像」.mp4",
                    "[YMDR][L.DART][02]「涌动的暗流」.mp4",
                    "[YMDR][L.DART][04]「魔女」.mp4",
                ],
            ),
            (
                "【zero搬运】【国产动漫】《画江湖之杯莫停》 【全40集】【1080P】【Painting lake of the cup stop】",
                [
                    "【HD 1080P】【画江湖之杯莫停】第01集 突变【Painting lake of the cup stop】.flv",
                    "【HD 1080P】【画江湖之杯莫停】第02集 暗潮【Painting lake of the cup stop】.flv",
                    "【HD 1080P】【画江湖之杯莫停】第04集 何以自处【Painting lake of the cup stop】.flv",
                ],
            ),
            (
                "疯味英雄",
                [
                    "疯味英雄 01 序章 诞生[3c45f3d4].mp4",
                    "疯味英雄 02 初见[12b8caae].mp4",
                    "疯味英雄 04 濩落[770c1e07].mp4",
                ],
            ),
            (
                "天谕",
                [
                    "【国漫】天谕 第二季 苍古之绊 第1话 波澜如潮 1080P.mp4",
                    "【国漫】天谕 第二季 苍古之绊 第2话 旧友新朋 1080P.mp4",
                    "【国漫】天谕 第二季 苍古之绊 第4话 故园旧事 1080P.mp4",
                ],
            ),
            (
                "我的天劫女友",
                [
                    "我的天劫女友 第1话 和我双修成仙吧.mp4",
                    "我的天劫女友 第2话 怀中抱妹杀！.mp4",
                    "我的天劫女友 第4话 两位S级美少女竟为我争风吃醋？.mp4",
                ],
            ),
            (
                "Three Swordsman - Half Face",
                [
                    "半面人：第1话 刑天初现.mp4",
                    "半面人：第2话 泪别应龙.mp4",
                    "半面人：第4话 慧娴雅叙.mp4",
                ],
            ),
        ]
        for directory, names in cases:
            with self.subTest(directory=directory):
                inspection = self.inspect_names(names, directory)
                self.assertEqual(len(inspection.videos), len(names))
                self.assertFalse(inspection.pending_videos)

    def test_unmarked_numeric_movie_titles_are_not_cropped(self):
        scraper = TMDBScraper()
        try:
            for name, title in (
                ("杀手 47 再起.mp4", "杀手 47 再起"),
                ("古惑仔 3 之只手遮天 1996.mp4", "古惑仔 3 之只手遮天"),
                ("Room.237.2012.1080p.mkv", "Room 237"),
                ("第1话题 2026.mp4", "第1话题"),
            ):
                with self.subTest(name=name):
                    self.assertEqual(scraper.parse_media(name).title, title)
        finally:
            scraper.close()

    def test_episode_titles_do_not_hide_a_second_series(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeRequestError

        with self.assertRaisesRegex(DirectoryScrapeRequestError, "多个不同媒体"):
            self.inspect_names(
                [
                    "我的天劫女友 第1话 和我双修成仙吧.mp4",
                    "我的天劫女友 第2话 怀中抱妹杀.mp4",
                    "疯味英雄 01 序章 诞生[3c45f3d4].mp4",
                    "疯味英雄 02 初见[12b8caae].mp4",
                ],
                "动漫",
            )

    def test_season_aliases_and_fractional_episode_keep_positions(self):
        inspection = self.inspect_names(
            [
                f"[GM-Team][国漫][万古仙穹 第{season}季][Wangu Xian Qiong {roman}]"
                "[01][AVC][GB][1080P].mp4"
                for season, roman in ((1, "Ⅰ"), (2, "Ⅱ"), (3, "Ⅲ"))
            ]
        )
        self.assertEqual(
            sorted((v.season, v.episode) for v in inspection.videos),
            [(1, 1), (2, 1), (3, 1)],
        )
        inspection = self.inspect_names(
            [
                "[Erai-raws] Evil or Live - 09 [1080p][Multiple Subtitle].mkv",
                "[Erai-raws] Evil or Live - 09.5 [1080p][Multiple Subtitle].mkv",
            ]
        )
        self.assertEqual(
            [(v.season, v.episode) for v in inspection.videos if v.season == 0],
            [(0, 1)],
        )
        self.assertEqual([v.episode for v in inspection.videos if v.season != 0], [9])


class SingleFileInspectionTests(IsolatedDatabaseTestCase):
    def setUp(self):
        from app.modules.directory_media import DirectoryMediaInspector

        source_items = [
            _file("supergirl", "Supergirl.2026.mkv", "source"),
            _file("other", "Other.Movie.2025.mkv", "source"),
            _file(
                "supergirl-sub",
                "Supergirl.2026.zh.srt",
                "source",
                size=1024,
            ),
            _file("other-sub", "Other.Movie.2025.srt", "source", size=1024),
            _file("supergirl-nfo", "Supergirl.2026.nfo", "source", size=1024),
            _file("supergirl-poster", "Supergirl.2026.jpg", "source", size=1024),
            _file("advert", "请勿相信广告.txt", "source", size=1024),
            _dir("extras", "花絮", "source"),
        ]
        tree = {
            "source": source_items,
            "extras": [_file("extra-video", "Behind.The.Scenes.mkv", "extras")],
            "archive": [],
        }
        infos = {
            "source": _dir("source", "下载目录"),
            "archive": _dir("archive", "媒体库"),
            **{item.file_id: item for item in source_items},
        }
        self.rules = OrganizeRules(target_dir_id="archive", small_file_mb=0)
        self.inspector = DirectoryMediaInspector(
            client=cast(GuangYaClient, _TreeClient(tree, infos)),
            scraper=cast(TMDBScraper, _ParsingScraper()),
        )

    def test_selected_video_does_not_include_other_videos_or_junk(self):
        inspection = self.inspector.inspect_file("supergirl", self.rules)

        self.assertEqual([item.file_id for item in inspection.videos], ["supergirl"])
        self.assertEqual(
            [item.file_id for item in inspection.companions],
            ["supergirl-sub"],
        )
        self.assertEqual(inspection.directory_id, "source")
        self.assertEqual(inspection.directory_name, "Supergirl.2026.mkv")
        self.assertEqual(inspection.counts, {
            "video": 1,
            "subtitle": 1,
            "metadata": 0,
        })

    def test_nsfw_file_and_directory_use_exact_code_instead_of_episode_parse(self):
        from app.modules.directory_media import DirectoryMediaInspector

        adult_dir = _dir("adult-dir", "ATID-675")
        video = _file(
            "adult-video", "hhd800.com@ATID-675.mp4", "adult-dir",
        )
        client = _TreeClient(
            {"adult-dir": [video], "archive": []},
            {
                "adult-dir": adult_dir,
                "adult-video": video,
                "archive": _dir("archive", "媒体库"),
            },
        )
        rules = OrganizeRules(
            target_dir_id="archive", small_file_mb=0,
            nsfw_enabled=True, nsfw_exclusive=True,
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
        )
        inspector = DirectoryMediaInspector(
            client=cast(GuangYaClient, client), scraper=TMDBScraper(),
        )

        directory = inspector.inspect("adult-dir", rules)
        selected_file = inspector.inspect_file("adult-video", rules)

        for inspection in (directory, selected_file):
            self.assertEqual(inspection.suggested_query, "ATID-675")
            self.assertEqual(inspection.media_type, "movie")
            self.assertIsNone(inspection.season)
            self.assertIsNone(inspection.episode)
            self.assertEqual(inspection.videos[0].season, None)
            self.assertEqual(inspection.videos[0].episode, None)

    def test_release_episode_uses_clean_title_and_infers_season_one(self):
        from app.modules.directory_media import DirectoryMediaInspector

        episode = _file(
            "episode-3",
            "[LoliHouse] The Ghost in the Shell - 03 [WebRip 1080p HEVC-10bit AAC SRTx2].mkv",
            "source",
        )
        client = _TreeClient(
            {"source": [episode], "archive": []},
            {
                "source": _dir("source", "下载目录"),
                "archive": _dir("archive", "媒体库"),
                "episode-3": episode,
            },
        )
        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, client),
            scraper=TMDBScraper(),
        ).inspect_file("episode-3", self.rules)

        self.assertEqual(inspection.suggested_query, "The Ghost in the Shell")
        self.assertEqual(inspection.media_type, "tv")
        self.assertEqual((inspection.season, inspection.episode), (1, 3))
        self.assertTrue(inspection.season_inferred)

    def test_single_file_rejects_parent_directory_as_archive_target(self):
        rules = OrganizeRules(target_dir_id="source", small_file_mb=0)

        with self.assertRaisesRegex(ValueError, "归档目标位于所选目录内"):
            self.inspector.inspect_file("supergirl", rules)

    def test_single_file_rejects_descendant_archive_target(self):
        nested = _dir("nested-target", "归档", "source")
        cast(_TreeClient, self.inspector.client).tree["source"].append(nested)
        cast(_TreeClient, self.inspector.client).tree["nested-target"] = []
        cast(_TreeClient, self.inspector.client).infos["nested-target"] = nested
        rules = OrganizeRules(target_dir_id="nested-target", small_file_mb=0)

        with self.assertRaisesRegex(ValueError, "归档目标位于所选目录内"):
            self.inspector.inspect_file("supergirl", rules)

    def test_non_video_file_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "视频"):
            self.inspector.inspect_file("advert", self.rules)

    def test_video_below_small_file_threshold_is_rejected_during_inspection(self):
        small_video = _file(
            "small-video",
            "Short.Movie.2026.mkv",
            "source",
            size=5 * 1024 * 1024,
        )
        cast(_TreeClient, self.inspector.client).tree["source"].append(small_video)
        cast(_TreeClient, self.inspector.client).infos["small-video"] = small_video
        rules = OrganizeRules(target_dir_id="archive", small_file_mb=10)

        with self.assertRaisesRegex(ValueError, "小文件"):
            self.inspector.inspect_file("small-video", rules)

    def test_source_inside_archive_sibling_branch_can_inspect_preview_and_execute(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        inbox = _dir("inbox", "inbox", "archive")
        movies = _dir("movies", "电影", "archive")
        source_items = [
            _file("selected", "Iron.Man.2008.mkv", "inbox"),
            _file("selected-sub", "Iron.Man.2008.zh.srt", "inbox", size=1024),
            _file("other", "Other.Movie.2025.mkv", "inbox"),
            _file("other-sub", "Other.Movie.2025.srt", "inbox", size=1024),
            _file("selected-nfo", "Iron.Man.2008.nfo", "inbox", size=1024),
            _file("selected-poster", "Iron.Man.2008.jpg", "inbox", size=1024),
            _file("note", "说明.txt", "inbox", size=1024),
        ]
        tree = {
            "archive": [inbox, movies],
            "inbox": source_items,
            "movies": [],
        }
        infos = {
            "archive": _dir("archive", "媒体库"),
            "inbox": inbox,
            "movies": movies,
            **{item.file_id: item for item in source_items},
        }
        client = _MutableTreeClient(tree, infos)
        rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=False,
            link_strm=False,
            notify_enabled=False,
        )
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, _DirectoryScrapeTMDB()),
            store=DirectoryScrapeStore(),
            rules_loader=lambda: rules,
        )

        inspection_id = service.inspect_file("owner", "selected")["inspection_id"]
        preview = service.preview("owner", inspection_id, "1726", "movie")
        self.assertEqual([row["file_id"] for row in preview["plans"]], ["selected"])
        self.assertEqual(
            [
                row["file_id"]
                for row in preview["companion_plans"]
                if row["action"] == "move"
            ],
            ["selected-sub"],
        )

        result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 1)
        self.assertNotEqual(client.infos["selected"].parent_id, "inbox")
        self.assertNotEqual(client.infos["selected-sub"].parent_id, "inbox")
        for file_id in (
            "other",
            "other-sub",
            "selected-nfo",
            "selected-poster",
            "note",
        ):
            self.assertEqual(client.infos[file_id].parent_id, "inbox")




class _RecordingTMDBClient:
    api_key = "key"
    base_url = "https://api.themoviedb.org/3"
    session = None

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, params: dict | None = None) -> dict:
        self.calls.append((path, dict(params or {})))
        return {"id": 1726, "credits": {"cast": [], "crew": []}}


class TMDBCreditsDetailTests(unittest.TestCase):
    def test_detail_with_credits_uses_append_to_response(self):
        client = _RecordingTMDBClient()

        detail = TMDBScraper(client=cast(TMDBClient, client)).get_detail_with_credits("1726", "movie")

        self.assertEqual(detail["id"], 1726)
        self.assertEqual(
            client.calls,
            [("/movie/1726", {"append_to_response": "credits"})],
        )


    def test_successful_credits_detail_is_reused_by_plain_detail_and_repeat_calls(self):
        client = _RecordingTMDBClient()
        scraper = TMDBScraper(client=cast(TMDBClient, client))

        first = scraper.get_detail_with_credits("1726", "movie")
        second = scraper.get_detail_with_credits("1726", "movie")
        plain = scraper.get_detail("1726", "movie")

        self.assertEqual(first["id"], 1726)
        self.assertEqual(second, first)
        self.assertEqual(plain, first)
        self.assertEqual(
            client.calls,
            [("/movie/1726", {"append_to_response": "credits"})],
        )


class DirectoryScrapeServiceTests(unittest.TestCase):
    def setUp(self):
        from app.modules.directory_media import DirectoryMediaInspector
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        self.tree = {
            "movie-dir": [
                _file("v1", "Iron.Man.2008.1080p.mkv", "movie-dir"),
                _file("v2", "Iron.Man.2008.2160p.mkv", "movie-dir"),
                _file("s1", "Iron.Man.2008.chs.srt", "movie-dir", size=1024),
            ],
            "archive": [],
        }
        self.infos = {
            "movie-dir": _dir("movie-dir", "钢铁侠"),
            "archive": _dir("archive", "媒体库"),
        }
        self.client = _TreeClient(self.tree, self.infos)
        self.scraper = _DirectoryScrapeTMDB()
        self.rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=False,
            link_strm=False,
            notify_enabled=False,
        )
        self.inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper),
        ).inspect("movie-dir", self.rules)
        self.store = DirectoryScrapeStore(clock=lambda: 100.0)
        self.inspection_id = self.store.put_inspection(
            "owner",
            self.inspection,
            self.rules,
        )
        self.service = DirectoryScrapeService(
            client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper),
            store=self.store,
            rules_loader=lambda: self.rules,
        )

    def test_inspect_reports_configured_match_sources_from_scoped_rules(self):
        cases = (
            (replace(self.rules, nsfw_enabled=False), True, False, False),
            (
                replace(
                    self.rules,
                    nsfw_enabled=True,
                    nsfw_metatube_endpoint="https://metatube.invalid/private",
                    nsfw_metatube_token="private-token",
                ),
                True,
                True,
                False,
            ),
            (
                replace(
                    self.rules,
                    nsfw_enabled=True,
                    nsfw_exclusive=True,
                    nsfw_metatube_endpoint="https://metatube.invalid/private",
                    nsfw_metatube_token="private-token",
                ),
                False,
                True,
                True,
            ),
            (
                replace(self.rules, nsfw_enabled=True, nsfw_metatube_endpoint=" "),
                True,
                False,
                False,
            ),
        )

        with patch("app.modules.directory_scrape.DirectoryMediaInspector") as inspector:
            inspector.return_value.inspect.return_value = self.inspection
            for rules, tmdb, metatube, nsfw_only in cases:
                scoped_rules = SimpleNamespace(
                    for_source=lambda _source_id, *, client, rules=rules: rules
                )
                self.service.rules_loader = lambda scoped_rules=scoped_rules: cast(OrganizeRules, scoped_rules)
                with self.subTest(
                    tmdb=tmdb, metatube=metatube, nsfw_only=nsfw_only
                ):
                    payload = self.service.inspect("owner", "movie-dir")

                self.assertIs(payload["tmdb_enabled"], tmdb)
                self.assertIs(payload["metatube_configured"], metatube)
                self.assertIs(payload["nsfw_only"], nsfw_only)
                serialized = json.dumps(payload, ensure_ascii=False)
                self.assertNotIn("metatube.invalid", serialized)
                self.assertNotIn("private-token", serialized)

    def test_store_rejects_another_session_owner(self):
        with self.assertRaisesRegex(KeyError, "检查记录不存在或已过期"):
            self.store.get_inspection("owner-b", self.inspection_id)

    def test_store_expires_inspection_after_ten_minutes(self):
        clock = SimpleNamespace(value=100.0)
        from app.modules.directory_scrape import DirectoryScrapeStore

        store = DirectoryScrapeStore(clock=lambda: clock.value)
        inspection_id = store.put_inspection("owner", self.inspection, self.rules)
        clock.value = 701.0

        with self.assertRaisesRegex(KeyError, "检查记录不存在或已过期"):
            store.get_inspection("owner", inspection_id)

    def test_search_auto_uses_detected_media_type_only(self):
        candidates = self.service.search(
            "owner",
            self.inspection_id,
            "钢铁侠",
            "auto",
        )

        self.assertEqual(
            [(item["tmdb_id"], item["media_type"]) for item in candidates],
            [("1726", "movie")],
        )
        self.assertEqual(candidates[0]["director"], [])
        self.assertEqual(candidates[0]["cast"], [])
        self.assertEqual(candidates[0]["poster_url"], "https://image.tmdb.org/t/p/w342/movie.jpg")
        self.assertEqual(
            self.scraper.search_calls,
            [("钢铁侠", "", "movie")],
        )
        self.assertEqual(self.scraper.detail_calls, [])

    def test_native_reads_keep_all_candidates_and_real_file_facts(self):
        candidates = [Candidate(str(1726 + i), f"候选{i}", "2008", 0.9, "movie") for i in range(12)]
        with patch.object(self.scraper, "search_candidates", return_value=candidates):
            result = self.service.search_target("owner", "movie-dir", "Iron Man", "movie", "2008")
        self.assertEqual(len(result["candidates"]), 12)
        self.assertEqual({row["external_id"] for row in result["candidates"]}, {str(1726 + i) for i in range(12)})
        self.assertTrue(all(row["provider"] == "tmdb" and row["external_id"] == row["tmdb_id"]
                            for row in result["candidates"]))
        self.assertEqual({row["file_id"] for row in result["videos"]}, {"v1", "v2"})
        self.assertEqual({row["file_id"] for row in result["companions"]}, {"s1"})
        self.client.infos.update({row.file_id: row for row in self.tree["movie-dir"]})
        single = self.service.inspect_target("owner-b", "v1")
        self.assertEqual((single["scope_type"], single["scope_id"]), ("file", "v1"))
        self.assertEqual([row["file_id"] for row in single["videos"]], ["v1"])
        self.assertEqual(self.scraper.detail_calls, [])

    def test_external_hints_are_read_only_and_do_not_change_tmdb_scoring(self):
        from app.discovery.models import MediaCard

        discovery = Mock()
        discovery.search.return_value = SimpleNamespace(
            query="钢铁侠",
            items=(MediaCard(
                provider="douban",
                external_id="1432146",
                media_type="movie",
                title="钢铁侠",
                original_title="Iron Man",
                year="2008",
                rating=8.4,
                rating_source="douban",
            ),),
            errors=(),
            providers_attempted=("douban",),
            providers_succeeded=("douban",),
        )
        with patch(
            "app.discovery.search.get_discovery_search_service",
            return_value=discovery,
        ), patch("app.modules.recognition_hints.get_bool", return_value=True):
            payload = self.service.external_hints(
                "owner", self.inspection_id, "钢铁侠", "auto"
            )

        self.assertEqual(payload["items"][0]["provider"], "douban")
        self.assertEqual(payload["items"][0]["title"], "钢铁侠")
        self.assertIn("自动整理失败后的第二轮 TMDB 查询", payload["advisory"])
        discovery.search.assert_called_once_with(
            "钢铁侠", 1, ["douban"], timeout_seconds=5.0
        )
        self.assertEqual(self.scraper.search_calls, [])

    def test_manual_preview_applies_one_tmdb_match_to_all_movie_versions(self):
        original_list_dir = self.client.list_dir
        self.client.list_dir = Mock(wraps=original_list_dir)
        preview = self.service.preview(
            "owner",
            self.inspection_id,
            "1726",
            "movie",
        )

        self.assertFalse(preview["cloud_write"])
        self.assertEqual(preview["match"]["tmdb_id"], "1726")
        self.assertEqual(len(preview["plans"]), 2)
        self.assertTrue(all(
            plan["target_path"].endswith("钢铁侠 (2008) {tmdb-1726}")
            for plan in preview["plans"]
        ))
        self.assertEqual(preview["counts"]["subtitle"], 1)
        self.assertEqual(len(preview["preview_id"]), 32)
        source_reads = [
            call for call in self.client.list_dir.call_args_list
            if call.args and call.args[0] == "movie-dir"
        ]
        self.assertEqual(
            len(source_reads), 1,
            "预览应复用刚完成的目录检查快照，不能再次扫描源目录",
        )

    def test_dry_run_media_probe_only_reads_cache(self):
        from app.modules.media_probe import probe_media_profile

        file = _file("probe", "Movie.2026.1080p.mkv", "movie-dir")
        client = Mock()
        with patch("app.repositories.media_probe.get_media_probe_cache", return_value=None):
            profile = probe_media_profile(
                file, client, enabled=True, timeout=90, cache_only=True,
            )

        self.assertIsNone(profile)
        client.get_download_url.assert_not_called()

    def test_preview_rejects_source_changes_after_inspection(self):
        self.tree["movie-dir"][0] = _file(
            "v1", "Changed.Name.2008.mkv", "movie-dir"
        )
        with self.assertRaisesRegex(RuntimeError, "目录内容已变化"):
            self.service.preview(
                "owner",
                self.inspection_id,
                "1726",
                "movie",
            )

    def test_preview_rejects_invalid_media_type(self):
        with self.assertRaisesRegex(ValueError, "媒体类型"):
            self.service.preview("owner", self.inspection_id, "1726", "music")

    def test_single_video_preview_includes_subtitle_target_name(self):
        from app.modules.directory_media import DirectoryMediaInspector

        tree = {
            "single": [
                _file("video", "Iron.Man.2008.mkv", "single"),
                _file("subtitle", "Iron.Man.2008.chs.srt", "single", size=1024),
            ],
            "archive": [],
        }
        infos = {
            "single": _dir("single", "钢铁侠"),
            "archive": _dir("archive", "媒体库"),
        }
        client = _TreeClient(tree, infos)
        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, self.scraper)
        ).inspect("single", self.rules)
        inspection_id = self.store.put_inspection("owner", inspection, self.rules)
        from app.modules.directory_scrape import DirectoryScrapeService

        preview = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, self.scraper),
            store=self.store,
            rules_loader=lambda: self.rules,
        ).preview("owner", inspection_id, "1726", "movie")
        self.assertEqual(preview["companion_plans"], [{
            "file_id": "subtitle",
            "role": "subtitle",
            "original_name": "Iron.Man.2008.chs.srt",
            "relative_dir": "",
            "video_file_id": "video",
            "action": "move",
            "target_name": "钢铁侠.2008.zh-Hans.srt",
            "note": "",
        }])

    def test_auto_low_confidence_returns_manual_payload_without_preview(self):
        self.scraper.auto_result = MatchResult(
            tmdb_id="1726",
            title="钢铁侠",
            year="2008",
            media_type="movie",
            confidence=0.5,
            candidates=self.scraper.search_candidates("钢铁侠", "", "movie"),
            need_confirm=True,
            error="匹配置信度不足",
            status="low_confidence",
            matched_by="search",
            threshold=0.9,
        )

        result = self.service.auto_match("owner", self.inspection_id)

        self.assertEqual(result["status"], "requires_manual")
        self.assertEqual(result["suggested_query"], "钢铁侠")
        self.assertEqual(result["candidates"][0]["tmdb_id"], "1726")
        self.assertNotIn("preview_id", result)

    def test_auto_type_mismatch_requires_manual_confirmation(self):
        self.scraper.auto_result = MatchResult(
            tmdb_id="123",
            title="钢铁侠：装甲冒险",
            year="2009",
            media_type="tv",
            confidence=0.99,
            status="matched",
            matched_by="search",
            threshold=0.9,
        )
        result = self.service.auto_match("owner", self.inspection_id)
        self.assertEqual(result["status"], "requires_manual")
        self.assertIn("类型", result["message"])

    def test_nsfw_single_file_auto_match_keeps_movie_identity(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        offline_root = _dir("offline-root", "离线")
        adult_dir = _dir("adult-dir", "ATID-675", "offline-root")
        video = _file(
            "adult-video", "hhd800.com@ATID-675.mp4", "adult-dir",
        )
        tree = {
            "offline-root": [adult_dir],
            "adult-dir": [video],
            "archive": [],
        }
        infos = {
            "offline-root": offline_root,
            "adult-dir": adult_dir,
            "adult-video": video,
            "archive": _dir("archive", "媒体库"),
        }
        client = _TreeClient(tree, infos)
        rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            nsfw_enabled=True,
            nsfw_source_ids='["offline-root"]',
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
        )
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=TMDBScraper(),
            store=DirectoryScrapeStore(clock=lambda: 100.0),
            rules_loader=lambda: rules,
        )
        inspected = service.inspect_file("owner", "adult-video")
        match = MatchResult(
            title="ATID-675",
            year="2026",
            media_type="movie",
            confidence=1.0,
            status="matched",
            matched_by="metatube",
            provider="metatube",
            external_id="javbus:atid-675",
        )

        with patch.object(service, "_recognize", return_value=match) as recognize, \
                patch.object(service, "preview", return_value={"preview_id": "preview"}) as preview:
            result = service.auto_match("owner", inspected["inspection_id"])

        self.assertEqual(inspected["suggested_query"], "ATID-675")
        self.assertEqual(inspected["media_type"], "movie")
        self.assertIsNone(inspected["season"])
        self.assertIsNone(inspected["episode"])
        self.assertEqual(result["status"], "matched")
        recognize.assert_called_once_with(
            "hhd800.com@ATID-675.mp4",
            "hhd800.com@ATID-675.mp4",
            service.store.get_inspection("owner", inspected["inspection_id"]).rules,
        )
        preview.assert_called_once_with(
            "owner", inspected["inspection_id"], "", "movie",
            selection_source="automatic",
            provider="metatube", external_id="javbus:atid-675",
        )


@pytest.mark.parametrize("scope", ["file", "directory"])
@pytest.mark.parametrize("filename", ["324SRTD-0366.mp4", "unknown.mp4", "OTHER-123.mp4", "SRTD-0366.mp4"])
def test_manual_metatube_identity_drives_preview_and_execution(scope, filename):
    from app.modules.directory_scrape import DirectoryScrapeService
    from app.modules.nsfw import NsfwRecognizer, clear_nsfw_cache

    with isolated_test_database():
        video = _file("selected", filename, "source")
        subtitle = _file("subtitle", filename.rsplit(".", 1)[0] + ".srt", "source", size=1024)
        other = _file("other", "OTHER-999.mp4", "source" if scope == "file" else "outside")
        tree = {"source": [video, subtitle], "outside": [], "archive": []}
        tree[other.parent_id].append(other)
        infos = {
            "source": _dir("source", "待整理"), "outside": _dir("outside", "其他文件"),
            "archive": _dir("archive", "归档"),
            **{item.file_id: item for values in tree.values() for item in values},
        }
        client = _MutableTreeClient(tree, infos)
        rules = OrganizeRules(
            target_dir_id="archive", small_file_mb=0, region_split=False, year_split=False,
            clean_empty=False, link_strm=False, notify_enabled=False,
            nsfw_enabled=True, nsfw_source_ids='["source"]',
            nsfw_metatube_endpoint="http://synthetic.invalid/manual-directory",
        )
        metadata = {"provider": "JavBus", "id": "SRTD-0366", "number": "SRTD-0366",
                    "title": "人工纠正测试", "release_date": "2023-01-01"}
        recognizer = NsfwRecognizer(rules.nsfw_metatube_endpoint)
        service = DirectoryScrapeService(client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, _DirectoryScrapeTMDB()), rules_loader=lambda: rules)
        clear_nsfw_cache()
        try:
            with patch.object(recognizer.client, "_get", side_effect=lambda path, **kw: [metadata] if path.endswith("/search") else metadata), \
                    patch.object(service, "_nsfw_recognizer_lease", return_value=nullcontext(recognizer)):
                inspected = service.inspect_file("owner", "selected") if scope == "file" else service.inspect("owner", "source")
                candidates = service.search("owner", inspected["inspection_id"], "SRTD-0366", "movie")
                assert len(candidates) == 1
                chosen = candidates[0]
                preview = service.preview("owner", inspected["inspection_id"], "", "movie",
                    provider=chosen["provider"], external_id=chosen["external_id"])
                assert service.store.get_preview("owner", preview["preview_id"]).match.external_id == "JavBus:SRTD-0366"
                assert [plan["file_id"] for plan in preview["plans"]] == ["selected"]
                assert client.infos["selected"] == video
                result = service.execute_preview("owner", preview["preview_id"])
                assert result["stats"]["failed"] == 0
                assert client.infos["selected"].parent_id != "source"
                assert client.infos["selected"].name.startswith("SRTD-0366")
                assert client.infos["subtitle"].parent_id == client.infos["selected"].parent_id
                assert client.infos["other"] == other
        finally:
            service.close()
            recognizer.close()
            clear_nsfw_cache()


class DirectoryScrapeExecutionTests(IsolatedDatabaseTestCase):
    def test_execute_preview_uses_current_notification_preferences(self):
        from app.modules.organize import Organizer

        cases = (
            ((True, True, True), (False, False, False)),
            ((True, True, True), (True, False, True)),
            ((True, True, True), (True, True, False)),
            ((False, False, False), (True, True, True)),
        )
        fields = ("notify_enabled", "library_notify", "strm_detail_notify")
        for initial, current in cases:
            with self.subTest(current=current):
                self.setUp()
                self.addCleanup(self.service.close)
                self.rules = replace(
                    self.rules, link_strm=True, notify_enabled=initial[0],
                    library_notify=initial[1], strm_detail_notify=initial[2],
                )
                inspected = self.service.inspect("owner", "movie-dir")
                preview = self.service.preview("owner", inspected["inspection_id"], "1726", "movie")
                self.rules = replace(
                    self.rules, notify_enabled=current[0], library_notify=current[1],
                    strm_detail_notify=current[2],
                )
                with patch.object(Organizer, "notify_directory_results") as notify, \
                    patch("app.modules.organize.get", side_effect=lambda key, default="": {
                        "GY_STRM_BASE_URL": "http://play.invalid", "STRM_ROOT": "/isolated-strm",
                    }.get(key, default)), \
                    patch("app.modules.scheduler.get_scheduler") as scheduler:
                    scheduler.return_value.trigger.return_value = {"ok": True, "queued": True}
                    result = self.service.execute_preview("owner", preview["preview_id"])
                self.assertEqual(result["stats"]["moved"], 1)
                self.assertNotEqual(self.client.infos["v1"].parent_id, "movie-dir")
                self.assertTrue(result["log_ids"])
                with db.get_conn() as conn:
                    persisted = conn.execute(
                        "SELECT status FROM organize_log WHERE id=?", (result["log_ids"][0],),
                    ).fetchone()
                assert persisted is not None
                self.assertEqual(persisted["status"], "success")
                applied = notify.call_args.args[1]
                self.assertEqual(tuple(getattr(applied, key) for key in fields), current)
                context = result["stats"]["notification_context"]
                self.assertEqual(context["notify_enabled"], current[0])
                self.assertEqual(context["topic_enabled"], current[0] and current[1])
                options = scheduler.return_value.trigger.call_args.kwargs
                self.assertEqual(options["notify_override"], current[0])
                self.assertEqual(options["detail_notify_override"], current[0] and current[2])
                self.assertTrue(options["organize_changes"])

    def test_cold_restore_keeps_historical_signature_after_notification_changes(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )
        from app.modules.organize_tasks import OrganizeTaskManager
        from app.repositories.organize_operation_jobs import (
            FROZEN_DIRECTORY_SCRAPE_VERSION,
            claim_organize_operation_job,
            enqueue_organize_operation_job,
            finish_organize_operation_job,
        )

        # 来自修复前协议的固定签名；不通过待验证的新函数重算历史证据。
        historical_contexts = {
            1: "ef9815d8c33ec5762363b702fe84767509549c8531a0b3fcc88b9a925c1fdaf6",
            2: "de0826a6a69bbd1bd0aa07e36da231ca7eec7d87019b9147890c941eddb49179",
            3: "b1418cb6748dfee33a2c59cf4ffb04ff24b03b1b7b390fbd23825757758a58dd",
        }
        for version in (*historical_contexts, FROZEN_DIRECTORY_SCRAPE_VERSION):
            with self.subTest(version=version), patch(
                "app.modules.web_secret.get_web_secret", return_value="org03-historical-signature-test-secret",
            ):
                self.setUp()
                self.addCleanup(self.service.close)
                payload = self._durable_payload(version=version)
                if version in historical_contexts:
                    self.assertEqual(payload["expected_context"], historical_contexts[version])
                    payload["expected_context"] = historical_contexts[version]
                job, _ = enqueue_organize_operation_job(
                    job_kind="directory_scrape" if version >= 3 else "agent_directory_scrape",
                    owner="owner", operation="目录刮削",
                    reference="已确认目录", payload=payload, dedupe_key=f"notify-cold-{version}",
                )
                row = claim_organize_operation_job(job["job_id"])
                assert row is not None
                self.rules = replace(self.rules, notify_enabled=True, library_notify=False, strm_detail_notify=False)
                fresh = DirectoryScrapeService(
                    client=cast(GuangYaClient, self.client), scraper=cast(TMDBScraper, self.scraper),
                    store=DirectoryScrapeStore(), rules_loader=lambda: self.rules,
                )
                self.addCleanup(fresh.close)
                with patch("app.modules.directory_scrape.get_directory_scrape_service", return_value=fresh), \
                    patch("app.modules.organize.Organizer.notify_directory_results") as notify:
                    result = OrganizeTaskManager._execute_durable_operation(dict(row))
                assert isinstance(result, dict)
                self.assertEqual(result["stats"]["moved"], 1)
                self.assertTrue(finish_organize_operation_job(
                    job["job_id"], expected_lease_generation=row["lease_generation"],
                    status="completed", result=result,
                ))
                self.assertTrue(result["stats"]["notification_context"]["notify_enabled"])
                self.assertFalse(result["stats"]["notification_context"]["topic_enabled"])
                applied = notify.call_args.args[1]
                self.assertEqual((applied.notify_enabled, applied.library_notify, applied.strm_detail_notify), (True, False, False))

    def test_cold_restore_rejects_business_drift_after_notification_changes(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
            _restore_directory_scrape_preview,
        )
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
        from app.repositories.organize_operation_jobs import FROZEN_DIRECTORY_SCRAPE_VERSION

        for version in (1, 2, 3, FROZEN_DIRECTORY_SCRAPE_VERSION):
            for drift in ("rename", "etag", "target", "rules", "candidate"):
                with self.subTest(version=version, drift=drift):
                    self.setUp()
                    self.addCleanup(self.service.close)
                    payload = self._durable_payload(version=version)
                    self.rules = replace(self.rules, library_notify=False, strm_detail_notify=False)
                    if drift == "rename":
                        self.client.rename("v1", "Iron.Man.2008.720p.mkv")
                    elif drift == "etag":
                        changed = replace(self.client.infos["v1"], etag="new-object-version")
                        self.client.infos["v1"] = self.client.tree["movie-dir"][0] = changed
                    elif drift == "target":
                        movie_root = self.client.create_dir("电影", "archive")
                        self.client.create_dir("钢铁侠 (2008) {tmdb-1726}", movie_root)
                    elif drift == "rules":
                        self.rules = replace(self.rules, year_split=True)
                    else:
                        payload["flow"]["selected_candidate"].update(tmdb_id="2996", external_id="2996")
                    fresh = DirectoryScrapeService(
                        client=cast(GuangYaClient, self.client), scraper=cast(TMDBScraper, self.scraper),
                        store=DirectoryScrapeStore(), rules_loader=lambda: self.rules,
                    )
                    self.addCleanup(fresh.close)
                    before = dict(self.client.infos)
                    with self.assertRaises(DirectoryScrapeConflictError):
                        _restore_directory_scrape_preview(fresh, payload)
                    self.assertEqual(self.client.infos, before)

    def test_native_selection_uses_the_numbering_modes_supported_by_the_service(self):
        for mode in ("auto", "standard", "absolute", "season_continuous"):
            with self.subTest(mode=mode):
                built = self.service.build_execution("owner", "movie-dir", "movie", tmdb_id="1726", numbering_mode=mode)
                self.assertEqual(built["execution_payload"]["flow"]["preview_arguments"]["numbering_mode"], mode)
                self.assertEqual({row["file_id"] for row in built["preview"]["plans"]}, {"v1", "v2"})
                self.assertEqual(built["preview"]["match"]["provider"], "tmdb")
                self.assertEqual(built["preview"]["match"]["external_id"], "1726")
                self.assertNotIn("preview_id", built["preview"])

    def test_native_submission_restores_in_cold_store_and_replays_original_durable_receipt(self):
        from app.agent.kernel.persistence import SQLiteKernelStore
        from app.modules.directory_scrape import DirectoryScrapeService, DirectoryScrapeStore
        from app.modules.organize_tasks import OrganizeTaskManager
        from app.repositories.organize_operation_jobs import (
            OrganizeOperationAdmissionError,
            claim_organize_operation_job, finish_organize_operation_job, get_organize_operation_job,
            organize_operation_job_id_from_public_ref,
        )

        built = self.service.build_execution("owner", "movie-dir", "movie", tmdb_id="1726")
        payload = json.loads(json.dumps(built["execution_payload"]))
        self.assertEqual((payload["version"], payload["flow"]["selection_source"]), (2, "automatic"))
        fresh = DirectoryScrapeService(client=cast(GuangYaClient, self.client), scraper=cast(TMDBScraper, self.scraper),
            store=DirectoryScrapeStore(), rules_loader=lambda: self.rules)
        self.addCleanup(fresh.close)
        manager = OrganizeTaskManager()
        state_store = SQLiteKernelStore(secret_provider=lambda: "scrape-admission-test")
        asyncio.run(state_store.begin_turn(owner="owner", session_id="scrape", request_id="seed"))
        admitted = []
        def on_admitted(conn, row, replayed):
            # 必须在任何哨兵 DML 之前进入真实 store，避免隐式事务掩盖重放缺陷。
            state_store.update_effect_state_in_transaction(conn, owner="owner", session_id="scrape",
                change=lambda state: state.metadata.update(scrape_job=row["job_id"]))
            self.assertIsNotNone(conn.execute("SELECT job_id FROM organize_operation_jobs WHERE job_id=?", (row["job_id"],)).fetchone())
            admitted.append((row["job_id"], replayed))
        self.scraper.confirm = Mock()
        with patch("app.modules.organize_tasks.get_organize_manager", return_value=manager), \
            patch.object(manager._lock, "acquire", return_value=False), patch.object(manager, "_ensure_operation_dispatcher"), \
            patch("app.modules.directory_scrape.get_directory_scrape_service", return_value=fresh):
            before = dict(self.client.infos)
            manager._shutting_down = True
            rejected = fresh.submit_execution("owner", payload, on_admitted=on_admitted)
            self.assertFalse(rejected["ok"])
            self.assertEqual(self.client.infos, before)
            self.assertEqual(admitted, [])
            manager._shutting_down = False
            first = fresh.submit_execution("owner", payload, on_admitted=on_admitted)
            self.assertEqual(first["status"], "accepted")
            job_id = organize_operation_job_id_from_public_ref(first["data"]["operation_ref"])
            saved = get_organize_operation_job(job_id)
            assert saved is not None
            self.assertEqual(json.loads(saved["payload_json"]), payload)
            pending = fresh.submit_execution("owner", payload, on_admitted=on_admitted)
            self.assertTrue(pending["data"]["replayed"])
            self.assertEqual(pending["data"]["operation_ref"], first["data"]["operation_ref"])
            checkpoint = state_store.load_existing_session(owner="owner", session_id="scrape")
            assert checkpoint is not None
            self.assertEqual(checkpoint.metadata["scrape_job"], job_id)
            def rejected_admission(conn, row, replayed):
                self.assertTrue(replayed)
                state_store.update_effect_state_in_transaction(conn, owner="owner", session_id="scrape",
                    change=lambda state: state.metadata.update(scrape_job="must-roll-back"))
                raise ValueError("synthetic admission refusal")
            with self.assertRaises(OrganizeOperationAdmissionError):
                fresh.submit_execution("owner", payload, on_admitted=rejected_admission)
            self.assertEqual(state_store.load_existing_session(owner="owner", session_id="scrape"), checkpoint)
            unchanged = get_organize_operation_job(job_id)
            assert unchanged is not None
            self.assertEqual(dict(unchanged), dict(saved))
            claimed = claim_organize_operation_job(job_id)
            assert claimed is not None
            result = OrganizeTaskManager._execute_durable_operation(dict(claimed))
            assert isinstance(result, dict)
            self.assertGreater(result["stats"]["moved"], 0)
            self.assertTrue(finish_organize_operation_job(job_id, expected_lease_generation=claimed["lease_generation"],
                status="completed", result=result))
            after = dict(self.client.infos)
            terminal = fresh.submit_execution("owner", payload, on_admitted=on_admitted)
            self.assertEqual(terminal["status"], "completed")
            self.assertEqual(terminal["data"]["operation_ref"], first["data"]["operation_ref"])
            self.assertEqual(self.client.infos, after)
        self.assertEqual(admitted, [(job_id, False), (job_id, True), (job_id, True)])
        self.scraper.confirm.assert_not_called()

    def test_native_submission_recovers_lost_receipt_without_readmitting(self):
        from app.modules.organize_tasks import OrganizeTaskManager

        self.enterContext(isolated_test_database("lost-scrape-receipt.db"))
        owner = self.id()
        payload = self.service.build_execution(owner, "movie-dir", "movie", tmdb_id="1726")["execution_payload"]
        manager = OrganizeTaskManager()
        start = manager.start_durable_operation
        accepted = []
        callbacks = []
        def lost_reply(*args, **kwargs):
            task = start(*args, **kwargs)
            self.assertTrue(task["ok"])
            accepted.append(task["task_id"])
            return {"ok": False, "error_code": "synthetic_missing_reply"}
        def on_admitted(conn, row, replayed):
            self.assertTrue(conn.in_transaction)
            callbacks.append((row["job_id"], replayed))
        with patch("app.modules.organize_tasks.get_organize_manager", return_value=manager), \
            patch.object(manager._lock, "acquire", return_value=False), patch.object(manager, "_ensure_operation_dispatcher"), \
            patch.object(manager, "start_durable_operation", side_effect=lost_reply):
            before = dict(self.client.infos)
            result = self.service.submit_execution(owner, payload, on_admitted=on_admitted)
        from app.repositories.organize_operation_jobs import organize_operation_job_id_from_public_ref
        self.assertEqual(organize_operation_job_id_from_public_ref(result["data"]["operation_ref"]), accepted[0])
        self.assertFalse(result["data"]["replayed"])
        self.assertEqual(callbacks, [(accepted[0], False)])
        self.assertEqual(self.client.infos, before)

    def test_native_payload_rejects_owner_or_object_drift_before_admission(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
        owner = self.id()
        built = self.service.build_execution(owner, "movie-dir", "movie", tmdb_id="1726")
        before = dict(self.client.infos)
        with patch("app.modules.organize_tasks.get_organize_manager") as manager:
            with self.assertRaises(DirectoryScrapeConflictError):
                self.service.submit_execution("another-owner", built["execution_payload"])
            self.client.rename("v1", "Iron.Man.2008.720p.mkv")
            with self.assertRaises(DirectoryScrapeConflictError):
                self.service.submit_execution(owner, built["execution_payload"])
            manager.return_value.start_durable_operation.assert_not_called()
        self.assertEqual(self.client.infos["v1"].parent_id, before["v1"].parent_id)

    def _durable_payload(self, *, version: int = 1) -> dict[str, Any]:
        from app.modules.directory_scrape import scrape_execution_fingerprint, summarize_scrape_preview

        if version == 2:
            return self.service.build_execution("owner", "movie-dir", "movie", tmdb_id="1726")["execution_payload"]
        record = self.store.get_preview("owner", self.preview_id)
        candidate = {"candidate_number": 1, "provider": "tmdb", "external_id": "1726",
                     "tmdb_id": "1726", "media_type": "movie"}
        if version >= 3:
            return self.service._execution_payload(record, candidate, "a" * 64, version=version, season=None, episode=None)
        summary = summarize_scrape_preview(record.payload, {**candidate, "title": "钢铁侠", "year": "2008"})
        snapshot = {"scope_type": "directory", "scope_id": "movie-dir",
                    "selected_candidate": candidate,
                    "preview_arguments": {"candidate_number": 1, "numbering_mode": "auto"},
                    "preview_guard": {key: summary[key] for key in (
                        "candidate_number", "plan_count", "companion_count", "conflict_count", "actions")}}
        return {"version": 1, "execution_owner": "a" * 64, "flow": snapshot,
                "expected_context": scrape_execution_fingerprint(snapshot, record)}

    def test_durable_job_cold_store_executes_without_agent_session(self):
        from app.modules.directory_scrape import DirectoryScrapeService, DirectoryScrapeStore
        from app.modules.directory_scrape_errors import DirectoryScrapePublicError
        from app.modules.organize_tasks import OrganizeTaskManager
        from app.repositories.organize_operation_jobs import enqueue_organize_operation_job, claim_organize_operation_job

        payload = self._durable_payload()
        job, _ = enqueue_organize_operation_job(job_kind="agent_directory_scrape", owner="owner",
            operation="目录刮削", reference="已确认目录", payload=payload, dedupe_key="cold-scrape")
        row = claim_organize_operation_job(job["job_id"])
        self.assertIsNotNone(row)
        fresh = DirectoryScrapeService(client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper), store=DirectoryScrapeStore(),
            rules_loader=lambda: self.rules)
        self.addCleanup(fresh.close)
        with patch("app.modules.directory_scrape.get_directory_scrape_service", return_value=fresh):
            result = OrganizeTaskManager._execute_durable_operation(dict(row))
            assert isinstance(result, dict)
            self.assertEqual(result["stats"]["moved"], 1)
            self.assertNotEqual(self.client.infos["v1"].parent_id, "movie-dir")
            after = dict(self.client.infos)
            with self.assertRaises(DirectoryScrapePublicError):
                OrganizeTaskManager._execute_durable_operation(dict(row))
            self.assertEqual(self.client.infos, after)

    def test_web_scrape_snapshot_can_persist_a_full_directory_of_probe_profiles(self):
        from app.repositories.organize_operation_jobs import (
            FROZEN_DIRECTORY_SCRAPE_VERSION,
            enqueue_organize_operation_job,
            verify_organize_operation_payload,
        )

        self.enterContext(isolated_test_database("large-web-probe-payload.sqlite3"))
        payload = self._durable_payload(version=FROZEN_DIRECTORY_SCRAPE_VERSION)
        profile = '{"resolution":"2160p","dynamic_range":"HDR10","video_codec":"H.265","fps":"23.976fps"}'
        payload["flow"]["probe_snapshot"]["profiles"] = [
            [f"video-{index:010x}", f"{index:064x}", 1024 ** 3, profile] for index in range(20_000)
        ]
        kwargs = {"owner": self.id(), "operation": "目录刮削", "reference": "已确认目录", "dedupe_key": self.id()}
        row, _ = enqueue_organize_operation_job(job_kind="directory_scrape", payload=payload, **kwargs)
        self.assertTrue(verify_organize_operation_payload(row))
        self.assertEqual(json.loads(row["payload_json"]), payload)
        with self.assertRaisesRegex(ValueError, "参数过大"):
            enqueue_organize_operation_job(job_kind="directory_scrape", payload={**payload, "version": 3}, **kwargs)

    def test_old_durable_payload_keeps_default_and_rejects_disabled_recycling(self):
        from dataclasses import asdict
        from app.modules.directory_scrape import (
            DirectoryScrapeService, DirectoryScrapeStore, _restore_directory_scrape_preview,
        )
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError

        def previous_rules(value):
            data = asdict(value)
            data.pop("recycle_duplicates_enabled", None)
            return data

        # 用上一版的规则字段生成真实签名，覆盖人工 v1 和原生 v2 持久任务。
        with patch("app.modules.directory_scrape.asdict", side_effect=previous_rules):
            payloads = [self._durable_payload(), self.service.build_execution(
                "owner", "movie-dir", "movie", tmdb_id="1726",
            )["execution_payload"]]
        before = dict(self.client.infos)
        for payload in payloads:
            with self.subTest(version=payload["version"]):
                fresh = DirectoryScrapeService(
                    client=cast(GuangYaClient, self.client), scraper=cast(TMDBScraper, self.scraper),
                    store=DirectoryScrapeStore(), rules_loader=lambda: self.rules,
                )
                self.addCleanup(fresh.close)
                self.rules = replace(self.rules, recycle_duplicates_enabled=True)
                _service, owner, preview_id = _restore_directory_scrape_preview(fresh, payload)
                self.assertTrue(fresh.store.get_preview(owner, preview_id).rules.recycle_duplicates_enabled)
                self.rules = replace(self.rules, recycle_duplicates_enabled=False)
                with self.assertRaises(DirectoryScrapeConflictError):
                    _restore_directory_scrape_preview(fresh, payload)
                self.assertEqual(self.client.infos, before)

    def test_durable_job_rechecks_rules_and_cancellation_before_writing(self):
        from app.modules.directory_scrape import execute_durable_directory_scrape_job
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
        from app.repositories.organize_operation_jobs import OrganizeOperationCancelled

        payload = self._durable_payload()
        before = dict(self.client.infos)
        cancel = Mock(side_effect=OrganizeOperationCancelled("取消"))
        with patch("app.modules.directory_scrape.get_directory_scrape_service", return_value=self.service) as get_service:
            with self.assertRaises(OrganizeOperationCancelled):
                execute_durable_directory_scrape_job(payload, cancel_check=cancel)
            get_service.assert_not_called()
            self.assertEqual(self.client.infos, before)
            self.rules = replace(self.rules, year_split=True)
            with self.assertRaises(DirectoryScrapeConflictError):
                execute_durable_directory_scrape_job(payload)
            self.assertEqual(self.client.infos, before)

    def test_confirmation_after_archive_recovers_original_receipt(self):
        from contextlib import nullcontext
        from app.modules import download_staging_reconcile, organize, organize_confirmations, organize_tasks
        from app.repositories import download_requests, download_staging_reconcile as staging_repo
        from app.repositories import organize_confirmations as confirmation_repo

        for failure, via_restart in (
            ("terminal", False), ("terminal", True), ("checkpoint", True),
            ("checkpoint_download", True), ("checkpoint_rebound", True),
            ("member_changed", True), ("handoff_race", False),
        ):
            with self.subTest(failure=failure, via_restart=via_restart), isolated_test_database():
                self.setUp()
                self.addCleanup(self.service.close)
                rules = replace(self.rules, link_strm=True)
                source = self.client.infos["v1"]
                group: dict[str, Any] = {
                    "source_dir_id": "movie-dir", "source_parent_id": "movie-dir",
                    "source_name": "下载", "directory": "钢铁侠",
                    "identity": "钢铁侠", "reason": "待确认候选",
                    "files": [{
                        "file_id": source.file_id, "name": source.name, "parent_id": source.parent_id,
                        "size": source.size, "etag": source.etag,
                    }],
                    "candidates": [{
                        "tmdb_id": "1726", "title": "钢铁侠", "year": "2008",
                        "media_type": "movie", "score": 0.9,
                    }],
                }
                request_id = None
                if failure in {"checkpoint_download", "checkpoint_rebound"}:
                    self.client.tree["movie-dir"].remove(self.client.infos.pop("v2"))
                    request_id, _ = download_requests.create_download_request("isolated-archive", "magnet")
                    download_requests.update_download_request(
                        request_id, status="completed", gy_status="completed", targets="guangya", gy_isolated=1,
                        gy_target_dir="movie-dir", gy_staging_parent_dir="0", gy_staging_name="钢铁侠",
                        gy_staging_cleanup_status="pending", organize_task_id="original", gy_task_id="original-cloud",
                        organize_started=1, organize_status="requires_manual",
                    )
                    group.update(download_request_ids=[request_id], organize_task_id="original")
                self.scraper.confirm = Mock()
                manager = organize_tasks.OrganizeTaskManager()
                self.addCleanup(manager.shutdown)
                scheduler = Mock()
                scheduler.trigger.return_value = {"ok": True, "queued": True}
                organize_get = organize.get
                if failure != "handoff_race":
                    transition = (
                        "OLD.status='running' AND NEW.status='completed'" if failure == "terminal" else
                        "NEW.status='running' AND CASE WHEN json_valid(NEW.result_json) "
                        "THEN json_extract(NEW.result_json,'$._archive_settlement_pending') END=1"
                    )
                    with db.get_conn() as conn:
                        conn.execute(
                            "CREATE TRIGGER fail_confirmation_receipt BEFORE UPDATE ON organize_confirmations "
                            f"WHEN {transition} BEGIN SELECT RAISE(ABORT,'confirmation receipt unavailable'); END"
                        )
                with (
                    patch.object(OrganizeRules, "from_config", return_value=rules),
                    patch.object(organize_confirmations, "GuangYaClient", return_value=self.client),
                    patch.object(organize_confirmations, "TMDBScraper", return_value=self.scraper),
                    patch.object(organize_tasks, "get_organize_manager", return_value=manager),
                    patch.object(manager, "_wake_download_tracker"),
                    patch.object(organize_confirmations, "_dispatch_due_confirmation_delivery", return_value=False),
                    patch.object(organize, "get", side_effect=lambda key, default="": {
                        "GY_STRM_BASE_URL": "https://play.invalid", "STRM_ROOT": "/isolated-strm",
                    }.get(key, organize_get(key, default))),
                    patch("app.modules.scheduler.get_scheduler", return_value=scheduler),
                ):
                    (selection, *_actions) = organize_confirmations.create_confirmation_actions(
                        group, rules, chat_id="42",
                    )
                    token = selection.callback_data.split(":")[1]
                    confirmation_repo.bind_organize_confirmation_message(token, chat_id="42", message_id=77)
                    organize_confirmations.start_confirmation(token, 0, chat_id="42", dispatch=False)
                    interruption = (
                        patch.object(organize_confirmations, "_handoff_cloud_archive", side_effect=OSError("handoff interrupted"))
                        if failure == "handoff_race" else nullcontext()
                    )
                    with interruption:
                        self.assertTrue(organize_confirmations._dispatch_confirmation_token(token)["ok"])
                        worker = manager._worker
                        if worker is not None:
                            worker.join(5)
                            self.assertFalse(worker.is_alive())
                    persisted = db.list_organize_logs_by_operation_token(f"recognition-confirm:{token}")
                    self.assertEqual([(row["file_id"], row["status"]) for row in persisted], [("v1", "success")])
                    archived = self.client.infos["v1"]
                    self.assertNotEqual(archived.parent_id, source.parent_id)
                    scheduler.trigger.assert_not_called()
                    if failure != "handoff_race":
                        with db.get_conn() as conn:
                            conn.execute("DROP TRIGGER fail_confirmation_receipt")
                            if failure == "member_changed":
                                conn.execute("UPDATE organize_log_items SET etag='changed' WHERE log_id=?",
                                             (persisted[0]["id"],))
                    if failure == "checkpoint_rebound":
                        assert request_id is not None
                        download_requests.update_download_request(request_id, gy_task_id="different-cloud")
                    if via_restart:
                        db.init_db()
                        manager = organize_tasks.OrganizeTaskManager()
                        self.addCleanup(manager.shutdown)
                        with patch.object(organize_tasks, "get_organize_manager", return_value=manager):
                            manager._retry_task_settlement()
                    elif failure == "handoff_race":
                        next_settlement = confirmation_repo.next_cloud_archive_settlement
                        selected = []

                        def dispatch_before_click_locks(*args, **kwargs):
                            observed = next_settlement(*args, **kwargs)
                            if kwargs.get("token") and not selected:
                                assert observed is not None
                                self.assertEqual(observed["status"], "completed")
                                selected.append(observed["id"])
                                manager._retry_task_settlement()
                            return observed

                        with patch.object(confirmation_repo, "next_cloud_archive_settlement",
                                          side_effect=dispatch_before_click_locks):
                            organize_confirmations.start_confirmation(token, 0, chat_id="42", dispatch=False)
                        self.assertEqual(len(selected), 1)
                    else:
                        organize_confirmations.start_confirmation(token, 0, chat_id="42", dispatch=False)
                    final = confirmation_repo.get_organize_confirmation(token)
                    assert final is not None
                    self.assertEqual(self.client.infos["v1"], archived)
                    self.assertEqual(db.list_organize_logs_by_operation_token(f"recognition-confirm:{token}"), persisted)
                    if failure == "member_changed":
                        self.assertEqual(final["status"], "failed")
                        scheduler.trigger.assert_not_called()
                        continue
                    self.assertEqual(final["status"], "completed")
                    delivery = confirmation_repo.get_organize_confirmation_delivery(token)
                    assert delivery is not None
                    self.assertEqual(delivery["message_id"], 77)
                    scheduler.trigger.assert_called_once()
                    self.assertEqual(scheduler.trigger.call_args.kwargs["organize_changes"][0]["file_id"], "v1")
                    if request_id is not None:
                        jobs = staging_repo.list_due_cleanup_intents(confirmation_token=token)
                        if failure == "checkpoint_rebound":
                            self.assertEqual(jobs, [])
                            self.assertFalse(scheduler.trigger.call_args.kwargs.get("download_request_ids"))
                        else:
                            self.assertEqual([job["request_id"] for job in jobs], [request_id])
                            self.assertEqual(scheduler.trigger.call_args.kwargs["download_request_ids"], [request_id])
                            self.assertTrue(manager._lock.acquire(blocking=False))
                            try:
                                download_staging_reconcile.reconcile_with_client(
                                    self.client, rules=rules, writer_lock=manager._lock, confirmation_token=token,
                                )
                            finally:
                                manager._lock.release()
                        request_row = download_requests.get_download_request(request_id)
                        assert request_row is not None
                        self.assertEqual(
                            request_row["organize_status"],
                            "requires_manual" if failure == "checkpoint_rebound" else "completed",
                        )
                    replay = organize_confirmations.start_confirmation(token, 0, chat_id="42", dispatch=False)
                    self.assertTrue(replay["replayed"])
                    scheduler.trigger.assert_called_once()

    def test_strm_handoff_survives_execution_persistence_and_agent_query(self):
        import threading
        from contextlib import ExitStack
        from app.modules.organize_tasks import get_organize_operation_status
        from app.agent.models import ToolResult
        from app.modules.directory_scrape_errors import DirectoryScrapeGoneError
        from app.modules.organize_tasks import OrganizeTaskManager
        from app.modules.scheduler import STRMScheduler
        from app.repositories.organize_operation_jobs import (
            claim_organize_operation_job, enqueue_organize_operation_job,
            get_organize_operation_job, organize_operation_public_ref,
        )

        for durable in (False, True):
            for outcome in ("stopping", "persistence_failed", "exception", "accepted"):
                with self.subTest(durable=durable, outcome=outcome), ExitStack() as stack:
                    self.setUp()
                    stack.callback(self.service.close)
                    self.rules = replace(self.rules, link_strm=True)
                    inspection = self.service.inspect("owner", "movie-dir")
                    preview = self.service.preview("owner", inspection["inspection_id"], "1726", "movie")
                    scheduler = STRMScheduler()
                    if outcome == "stopping":
                        scheduler._stop_event.set()
                    elif outcome == "persistence_failed":
                        stack.enter_context(patch.object(scheduler, "_persist_change_targets", return_value=False))
                    elif outcome == "exception":
                        stack.enter_context(patch.object(scheduler, "trigger", side_effect=RuntimeError("token=private-audit-token")))
                    else:
                        stack.enter_context(patch.object(scheduler, "trigger", return_value={"ok": True, "queued": True}))
                    stack.enter_context(patch("app.modules.organize.get", side_effect=lambda key, default="": {
                        "GY_STRM_BASE_URL": "http://play.invalid", "STRM_ROOT": "/tmp/isolated-audit",
                    }.get(key, default)))
                    stack.enter_context(patch("app.modules.scheduler.get_scheduler", return_value=scheduler))
                    manager = OrganizeTaskManager()
                    manager._lock = cast(CrossProcessLock, threading.Lock())
                    manager._lock.acquire()
                    stack.enter_context(patch.object(manager, "_wake_download_tracker"))
                    execute = lambda: self.service.execute_preview("owner", preview["preview_id"])
                    if durable:
                        created, _ = enqueue_organize_operation_job(job_kind="agent_directory_scrape", owner="owner",
                            operation="目录刮削", reference="test", payload={"version": 1}, dedupe_key=outcome)
                        task_id = created["job_id"]
                        claimed = claim_organize_operation_job(task_id)
                        assert claimed is not None
                        manager._task = {"id": task_id, "status": "running"}
                        stack.enter_context(patch.object(manager, "_execute_durable_operation", side_effect=lambda _row: execute()))
                        manager._run_durable_operation(dict(claimed))
                        saved = get_organize_operation_job(task_id)
                        assert saved is not None
                        task = dict(saved)
                        result = json.loads(saved["result_json"])
                    else:
                        task_id = "handoff-test"
                        manager._task = {"id": task_id, "status": "running"}
                        manager._run_operation(task_id, "目录刮削", "test", execute)
                        task = manager._task
                        result = task["result"]
                    self.assertEqual(task["status"], "completed" if outcome == "accepted" else "partial")
                    self.assertGreater(result["stats"]["moved"], 0)
                    self.assertEqual(result["stats"]["strm"]["ok"], outcome == "accepted")
                    self.assertNotIn("private-audit-token", json.dumps(result))
                    with self.assertRaises(DirectoryScrapeGoneError):
                        self.service.execute_preview("owner", preview["preview_id"])
                    if durable:
                        stack.enter_context(patch("app.modules.organize_tasks.get_organize_manager", return_value=manager))
                        stack.enter_context(patch.object(manager, "status", return_value={}))
                        response = ToolResult(**get_organize_operation_status(organize_operation_public_ref(task_id), owner="owner"))
                        self.assertEqual(response.ok, outcome == "accepted")
                        self.assertEqual(response.data["task"]["stats"]["strm"]["ok"], outcome == "accepted")
                        self.assertNotIn("private-audit-token", json.dumps(response.data))
                        if outcome != "accepted":
                            assert response.error is not None
                            self.assertIn("STRM", response.error)
                            self.assertIn("无需重复", "".join(response.suggestions))

    def setUp(self):
        from app.modules.directory_media import DirectoryMediaInspector
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        tree = {
            "movie-dir": [
                _file("v1", "Iron.Man.2008.1080p.mkv", "movie-dir"),
                _file("v2", "Iron.Man.2008.2160p.mkv", "movie-dir"),
            ],
            "archive": [],
        }
        infos = {
            "movie-dir": _dir("movie-dir", "钢铁侠"),
            "archive": _dir("archive", "媒体库"),
        }
        infos.update({
            item.file_id: item
            for items in tree.values()
            for item in items
        })
        self.client = _MutableTreeClient(tree, infos)
        self.scraper = _DirectoryScrapeTMDB()
        self.rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=False,
            conflict_strategy=1,  # 固定历史签名与同批冲突场景使用的不覆盖策略。
            link_strm=False,
            notify_enabled=False,
            keep_multi_versions=True,
        )
        self.store = DirectoryScrapeStore()
        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper),
        ).inspect("movie-dir", self.rules)
        inspection_id = self.store.put_inspection("owner", inspection, self.rules)
        self.service = DirectoryScrapeService(
            client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper),
            store=self.store,
            rules_loader=lambda: self.rules,
        )
        self.preview_id = self.service.preview(
            "owner",
            inspection_id,
            "1726",
            "movie",
        )["preview_id"]

    def test_preview_and_group_execution_leave_sample_files_untouched(self):
        sample = _file("sample", "Sample.mkv", "movie-dir", size=316_410_000)
        proof_dir = _dir("proof", "Proof", "movie-dir")
        proof = _file("proof-video", "Iron.Man.2008.mkv", "proof")
        self.client.tree["movie-dir"].extend([sample, proof_dir])
        self.client.tree["proof"] = [proof]
        self.client.infos.update({item.file_id: item for item in (sample, proof_dir, proof)})
        inspected = self.service.inspect("owner", "movie-dir")
        preview = self.service.preview("owner", inspected["inspection_id"], "1726", "movie")
        self.assertEqual({row["file_id"] for row in preview["plans"]}, {"v1", "v2"})
        result = self.service.execute_preview("owner", preview["preview_id"])
        self.assertEqual(result["stats"]["moved"], 1)
        self.assertEqual(self.client.infos["sample"], sample)
        self.assertEqual(self.client.infos["proof-video"], proof)
        self.assertIn(sample, self.client.tree["movie-dir"])
        self.assertIn(proof, self.client.tree["proof"])

    def test_execute_preview_applies_fixed_match_and_existing_conflict_rules(self):
        self.scraper.confirm = Mock()

        result = self.service.execute_preview("owner", self.preview_id)

        self.assertEqual(set(result), {"preview_id", "directory", "stats", "log_ids"})
        self.assertEqual(result["stats"]["moved"], 1)
        self.assertEqual(result["stats"]["skipped"], 1)
        def require_log(log_id):
            row = db.get_organize_log(log_id)
            assert row is not None
            return row

        self.assertEqual(
            {require_log(log_id)["tmdb_id"] for log_id in result["log_ids"]},
            {"1726"},
        )
        operation_tokens = {
            str(require_log(log_id)["operation_token"] or "")
            for log_id in result["log_ids"]
        }
        self.assertEqual(len(operation_tokens), 1)
        self.assertTrue(next(iter(operation_tokens)).startswith("manual-"))
        self.assertNotEqual(self.client.infos["v1"].parent_id, "movie-dir")
        self.assertNotIn("v2", self.client.infos)
        self.assertEqual(result["stats"]["duplicate_recycled"], 1)
        self.assertIn("v2", self.client.deleted)
        self.assertEqual(
            {require_log(log_id)["file_id"]: require_log(log_id)["status"] for log_id in result["log_ids"]},
            {"v1": "success", "v2": "deleted"},
        )
        self.assertIn("钢铁侠.2008", self.client.infos["v1"].name)
        self.scraper.confirm.assert_called_once()
        args = self.scraper.confirm.call_args.args
        kwargs = self.scraper.confirm.call_args.kwargs
        self.assertEqual(args[:5], (
            "Iron.Man.2008.1080p.mkv", "1726", "钢铁侠", "2008", "movie",
        ))
        self.assertEqual(kwargs["parent_path"], "钢铁侠")

    def test_execute_preview_preserves_batch_loser_when_duplicate_recycling_is_disabled(self):
        self.rules = replace(self.rules, recycle_duplicates_enabled=False)
        inspection = self.service.inspect("owner", "movie-dir")
        preview = self.service.preview("owner", inspection["inspection_id"], "1726", "movie")
        result = self.service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 1)
        self.assertEqual(result["stats"]["skipped"], 1)
        self.assertEqual(result["stats"].get("duplicate_recycled", 0), 0)
        self.assertEqual(self.client.infos["v2"].parent_id, "movie-dir")
        self.assertEqual(self.client.deleted, [])
        for log_id in result["log_ids"]:
            self.assertEqual(db.list_organize_delete_audits(log_id), [])

    def test_directory_confirmation_keeps_cross_group_loser_in_its_original_directory(self):
        for smaller_first in (True, False):
            with self.subTest(smaller_first=smaller_first):
                self.rules = replace(
                    self.rules, conflict_strategy=2, keep_multi_versions=False,
                    recycle_replaced_enabled=True, recycle_duplicates_enabled=False,
                )
                small_group = _dir("small", "A" if smaller_first else "B", "movie-dir")
                large_group = _dir("large", "B" if smaller_first else "A", "movie-dir")
                small = _file("v1", "Iron.Man.2008.1080p.x265-SMALL.mkv", "small", size=1_000_000_000)
                large = _file("v2", "Iron.Man.2008.1080p.x265-LARGE.mkv", "large", size=2_000_000_000)
                self.client.tree.update({
                    "movie-dir": sorted([small_group, large_group], key=lambda item: item.name),
                    "small": [small], "large": [large], "archive": [],
                })
                self.client.infos.update({item.file_id: item for item in (small_group, large_group, small, large)})
                inspection = self.service.inspect("owner", "movie-dir")
                preview = self.service.preview("owner", inspection["inspection_id"], "1726", "movie")
                self.assertEqual({row["file_id"]: row["action"] for row in preview["plans"]}, {
                    "v1": "skip", "v2": "move",
                })
                with patch.object(self.client, "move", wraps=self.client.move) as move:
                    result = self.service.execute_preview("owner", preview["preview_id"])
                self.assertEqual([call.args[0] for call in move.call_args_list], [["v2"]])
                self.assertEqual((result["stats"]["moved"], result["stats"]["skipped"], result["stats"]["failed"]), (1, 1, 0))
                self.assertEqual(self.client.infos["v1"], small)
                self.assertEqual(self.client.deleted, [])

    def test_directory_confirmation_cannot_upgrade_a_new_write_to_replacement(self):
        from app.modules.organize import Organizer

        self.rules = replace(self.rules, conflict_strategy=2, recycle_replaced_enabled=True)
        self.client.tree["movie-dir"] = [replace(self.client.infos["v1"], size=2_000_000_000)]
        self.client.infos["v1"] = self.client.tree["movie-dir"][0]
        plan = self.store.get_preview("owner", self.preview_id).plans[0]
        organizer = Organizer(client=cast(GuangYaClient, self.client), scraper=cast(TMDBScraper, self.scraper))
        target = organizer._ensure_dir_chain("archive", plan.target_path)
        inspection = self.service.inspect("owner", "movie-dir")
        preview = self.service.preview("owner", inspection["inspection_id"], "1726", "movie")
        self.assertEqual(preview["plans"][0]["conflict_decision"], "new")
        late = _file("late", preview["plans"][0]["new_name"], target, size=700_000_000)
        plan_signature = self.service._plan_signature

        def add_after_validation(*args):
            signature = plan_signature(*args)
            self.client.infos[late.file_id] = late
            self.client.tree[target].append(late)
            return signature

        with patch.object(self.service, "_plan_signature", side_effect=add_after_validation), patch.object(
            self.client, "move", wraps=self.client.move,
        ) as move:
            result = self.service.execute_preview("owner", preview["preview_id"])
        move.assert_not_called()
        self.assertEqual((result["stats"]["moved"], result["stats"]["failed"]), (0, 1))
        self.assertEqual(self.client.infos["v1"].parent_id, "movie-dir")
        self.assertEqual(self.client.tree[target], [late])
        self.assertEqual(self.client.deleted, [])

    def test_manual_learning_failure_does_not_rollback_successful_move(self):
        self.scraper.confirm = Mock(side_effect=RuntimeError("learning unavailable"))

        result = self.service.execute_preview("owner", self.preview_id)

        self.assertEqual(result["stats"]["moved"], 1)
        self.assertEqual(result["stats"]["failed"], 0)
        self.assertNotEqual(self.client.infos["v1"].parent_id, "movie-dir")
        self.scraper.confirm.assert_called_once()
        with self.assertRaisesRegex(KeyError, "不存在或已过期"):
            self.service.execute_preview("owner", self.preview_id)

    def test_auto_preview_does_not_write_manual_recognition_lock(self):
        from app.repositories.recognition import get_tmdb_lock

        self.enterContext(isolated_test_database("automatic-selection.db"))
        learning = TMDBScraper(client=cast(TMDBClient, SimpleNamespace(api_key="offline")))
        self.addCleanup(learning.close)
        self.scraper.confirm = Mock(wraps=learning.confirm)

        def read_lock():
            return get_tmdb_lock(
                raw_name="Iron.Man.2008.1080p.mkv", parent_path="钢铁侠",
                media_type="movie", season=-1,
            )

        self.assertIsNone(read_lock())
        inspection = self.service.inspect("owner", "movie-dir")
        preview = self.service.auto_match("owner", inspection["inspection_id"])
        self.assertEqual(preview["status"], "matched")

        result = self.service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 1)
        self.assertEqual(result["stats"]["failed"], 0)
        self.assertIsNone(read_lock())
        self.scraper.confirm.assert_not_called()
        db.init_db()
        self.assertIsNone(read_lock())

    def test_manual_preview_writes_recognition_lock_only_once(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeGoneError
        from app.repositories.recognition import get_tmdb_lock

        self.enterContext(isolated_test_database("manual-selection.db"))
        learning = TMDBScraper(client=cast(TMDBClient, SimpleNamespace(api_key="offline")))
        self.addCleanup(learning.close)
        self.scraper.confirm = Mock(wraps=learning.confirm)

        result = self.service.execute_preview("owner", self.preview_id)

        self.assertEqual(result["stats"]["moved"], 1)
        lock = get_tmdb_lock(
            raw_name="Iron.Man.2008.1080p.mkv", parent_path="钢铁侠",
            media_type="movie", season=-1,
        )
        self.assertIsNotNone(lock)
        assert lock is not None
        self.assertEqual((lock["tmdb_id"], lock["lock_source"]), ("1726", "manual"))
        with self.assertRaises(DirectoryScrapeGoneError):
            self.service.execute_preview("owner", self.preview_id)
        self.scraper.confirm.assert_called_once()

    def test_restored_auto_preview_keeps_origin_after_prewrite_failure(self):
        from app.modules.directory_scrape import DirectoryScrapeService
        from app.modules.directory_scrape_errors import DirectoryScrapeGoneError

        self.scraper.confirm = Mock()
        inspection = self.service.inspect("owner", "movie-dir")
        preview = self.service.auto_match("owner", inspection["inspection_id"])
        preview_id = preview["preview_id"]
        with (
            patch.object(self.service, "_inspect_scope", side_effect=RuntimeError("prewrite read failed")),
            self.assertRaisesRegex(RuntimeError, "prewrite read failed"),
        ):
            self.service.execute_preview("owner", preview_id)
        self.assertFalse(self.store.get_preview("owner", preview_id).claimed)
        self.scraper.confirm.assert_not_called()

        restored = DirectoryScrapeService(
            client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper),
            store=self.store,
            rules_loader=lambda: self.rules,
        )
        self.addCleanup(restored.close)
        result = restored.execute_preview("owner", preview_id)

        self.assertEqual(result["stats"]["moved"], 1)
        self.scraper.confirm.assert_not_called()
        with self.assertRaises(DirectoryScrapeGoneError):
            restored.execute_preview("owner", preview_id)
        self.scraper.confirm.assert_not_called()

    def test_manual_run_parameters_cannot_promote_an_auto_preview(self):
        from app.modules import directory_scrape, organize_tasks
        import app.routes.guangya_scrape_api as scrape_api

        self.scraper.confirm = Mock()
        inspection = self.service.inspect("owner", "movie-dir")
        preview = self.service.auto_match("owner", inspection["inspection_id"])
        preview_id = preview["preview_id"]
        # 展示 payload 不能替代服务端预览记录中的来源。
        self.store.get_preview("owner", preview_id).payload["selection_source"] = "manual"
        manager = Mock()
        manager.task_result.return_value = None
        manager.start_durable_operation.return_value = {"ok": True, "task_id": preview_id}
        with (
            patch.object(scrape_api, "require_api_login"),
            patch.object(scrape_api, "get_directory_scrape_service", return_value=self.service),
            patch.object(organize_tasks, "get_organize_manager", return_value=manager),
        ):
            response = scrape_api.run_directory(
                scrape_api.Request({"type": "http", "session": {"csrf_token": "owner"}}),
                {"mode": "manual", "preview_id": preview_id, "selection_source": "manual"},
            )
        self.assertEqual(response.status_code, 202)
        frozen = manager.start_durable_operation.call_args.kwargs["payload"]
        with patch.object(directory_scrape, "get_directory_scrape_service", return_value=self.service):
            result = directory_scrape.execute_durable_directory_scrape_job(frozen)

        self.assertEqual(result["stats"]["moved"], 1)
        self.scraper.confirm.assert_not_called()

    def test_repeated_previews_keep_selection_origin_per_record(self):
        self.scraper.confirm = Mock()
        inspection = self.service.inspect("owner", "movie-dir")
        inspection_id = inspection["inspection_id"]
        automatic = self.service.auto_match("owner", inspection_id)
        manual = self.service.preview("owner", inspection_id, "1726", "movie")
        another_automatic = self.service.auto_match("owner", inspection_id)
        self.assertEqual(len({automatic["preview_id"], manual["preview_id"], another_automatic["preview_id"]}), 3)

        result = self.service.execute_preview("owner", automatic["preview_id"])

        self.assertEqual(result["stats"]["moved"], 1)
        self.scraper.confirm.assert_not_called()

    def test_later_auto_preview_does_not_disable_manual_selection_learning(self):
        self.scraper.confirm = Mock()
        record = self.store.get_preview("owner", self.preview_id)
        self.service.auto_match("owner", record.inspection_id)

        result = self.service.execute_preview("owner", self.preview_id)

        self.assertEqual(result["stats"]["moved"], 1)
        self.scraper.confirm.assert_called_once()

    def test_prewrite_error_releases_preview_and_preserves_original_error(self):
        with (
            patch.object(
                self.service, "_inspect_scope", side_effect=RuntimeError("prewrite read failed")
            ),
            self.assertRaisesRegex(RuntimeError, "prewrite read failed"),
        ):
            self.service.execute_preview("owner", self.preview_id)

        self.assertFalse(self.store.get_preview("owner", self.preview_id).claimed)
        self.assertEqual(self.client.infos["v1"].parent_id, "movie-dir")
        result = self.service.execute_preview("owner", self.preview_id)
        self.assertEqual(result["stats"]["moved"], 1)

    def test_postwrite_receipt_error_survives_worker_archive_and_agent_status(self):
        import threading

        from app.modules.organize_tasks import get_organize_operation_status
        from app.agent.models import ToolResult
        from app.modules.organize_tasks import OrganizeTaskManager
        from app.repositories.organize_operation_jobs import (
            claim_organize_operation_job,
            enqueue_organize_operation_job,
            organize_operation_public_ref,
        )

        owner = "owner"
        created, _ = enqueue_organize_operation_job(
            job_kind="agent_directory_scrape",
            owner=owner,
            operation="目录刮削",
            reference="已确认目录",
            payload={"version": 1},
            dedupe_key="receipt-read-failure",
        )
        claimed = claim_organize_operation_job(str(created["job_id"]))
        assert (claimed) is not None
        manager = OrganizeTaskManager()
        manager._lock = cast(CrossProcessLock, threading.Lock())
        manager._lock.acquire()
        manager._task = {
            "id": str(created["job_id"]),
            "operation": "目录刮削",
            "status": "running",
            "durable": True,
        }
        execution_results = []

        def execute_service(_row):
            result = self.service.execute_preview(owner, self.preview_id)
            execution_results.append(result)
            return result

        with (
            patch.object(manager, "_execute_durable_operation", side_effect=execute_service),
            patch.object(manager, "_wake_download_tracker"),
            patch(
                "app.modules.directory_scrape.db.list_organize_logs_by_operation_token",
                side_effect=RuntimeError("receipt database read failed"),
            ),
        ):
            manager._run_durable_operation(dict(claimed))

        operation_ref = organize_operation_public_ref(str(created["job_id"]))
        terminal = manager.task_result(operation_ref, owner=owner)
        assert terminal is not None
        self.assertEqual(terminal["status"], "partial")
        self.assertEqual(set(execution_results[0]), {"preview_id", "directory", "stats", "log_ids"})
        self.assertEqual(execution_results[0]["log_ids"], [])
        self.assertEqual(execution_results[0]["stats"]["moved"], 1)
        self.assertEqual(execution_results[0]["stats"]["audit_failures"], 1)
        self.assertEqual(terminal["result"]["stats"]["moved"], 1)
        self.assertEqual(terminal["result"]["stats"]["audit_failures"], 1)
        self.assertNotEqual(self.client.infos["v1"].parent_id, "movie-dir")

        with (
            patch("app.modules.organize_tasks.get_organize_manager", return_value=manager),
            patch.object(
                manager,
                "status",
                return_value={"schedule": {}, "operation_queue": {"total": 0}},
            ),
        ):
            agent_result = ToolResult(**get_organize_operation_status(operation_ref, owner=owner))
        self.assertEqual(agent_result.status, "attention")
        self.assertEqual(agent_result.data["task"]["stats"]["moved"], 1)
        self.assertEqual(agent_result.data["task"]["stats"]["audit_failures"], 1)
        assert agent_result.error is not None
        self.assertIn("核对实际状态", agent_result.error)
        with self.assertRaisesRegex(KeyError, "不存在或已过期"):
            self.service.execute_preview(owner, self.preview_id)

    def test_repeated_confirmation_after_success_cannot_replay_preview(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeGoneError

        with patch.object(self.client, "move", wraps=self.client.move) as move:
            first = self.service.execute_preview("owner", self.preview_id)
            calls_after_commit = move.call_count
            self.assertEqual(first["stats"]["moved"], 1)
            with self.assertRaises(DirectoryScrapeGoneError):
                self.service.execute_preview("owner", self.preview_id)
            self.assertEqual(move.call_count, calls_after_commit)

    def test_execute_preview_keeps_probe_cache_only_to_match_preview(self):
        from app.modules.organize import Organizer

        original = Organizer.organize
        calls = []

        def tracked(instance, *args, **kwargs):
            calls.append(dict(kwargs))
            return original(instance, *args, **kwargs)

        with patch.object(Organizer, "organize", autospec=True, side_effect=tracked):
            self.service.execute_preview("owner", self.preview_id)

        write_calls = [call for call in calls if call.get("dry_run") is False]
        self.assertEqual(len(write_calls), 1)
        self.assertIs(write_calls[0].get("media_probe_cache_only"), True)

    def test_preview_warms_the_probe_cache_online(self):
        """执行阶段只读缓存，因此预览必须负责在线探测把缓存预热。

        否则动态范围/位深/帧率/音频只能从原文件名猜测，最终归档名会退化。
        """
        from app.modules.organize import Organizer

        original = Organizer.organize
        calls = []

        def tracked(instance, *args, **kwargs):
            calls.append(dict(kwargs))
            return original(instance, *args, **kwargs)

        from app.modules.directory_media import DirectoryMediaInspector

        inspection = DirectoryMediaInspector(
            client=cast(GuangYaClient, self.client), scraper=cast(TMDBScraper, self.scraper),
        ).inspect("movie-dir", self.rules)
        inspection_id = self.store.put_inspection("owner", inspection, self.rules)
        with patch.object(Organizer, "organize", autospec=True, side_effect=tracked):
            self.service.preview("owner", inspection_id, "1726", "movie")

        self.assertTrue(calls)
        self.assertIs(calls[0].get("media_probe_cache_only"), False)

    def test_execute_preview_compares_same_source_scoped_rules_snapshot(self):
        global_rules = replace(
            self.rules,
            nsfw_enabled=True,
            nsfw_source_ids='["movie-dir"]',
            nsfw_metatube_endpoint="http://127.0.0.1:8080",
        )
        record = self.store.get_preview("owner", self.preview_id)
        record.rules = global_rules.for_source("movie-dir")
        self.service.rules_loader = lambda: global_rules

        with patch.object(
            self.service, "_inspect_scope", side_effect=ValueError("stop after rules")
        ), self.assertRaisesRegex(RuntimeError, "目录内容已变化"):
            self.service.execute_preview("owner", self.preview_id)

    def test_execute_preview_rejects_changed_directory_snapshot(self):
        self.client.rename("v1", "Changed.Name.2008.mkv")

        with self.assertRaisesRegex(RuntimeError, "目录内容已变化"):
            self.service.execute_preview("owner", self.preview_id)

    def test_execute_preview_rejects_changed_business_rules(self):
        self.rules = replace(self.rules, year_split=True, library_notify=False)
        before = dict(self.client.infos)
        with self.assertRaisesRegex(RuntimeError, "整理规则已变化"):
            self.service.execute_preview("owner", self.preview_id)
        self.assertEqual(self.client.infos, before)

    def test_execute_preview_rejects_target_conflict_drift(self):
        movie_root = self.client.create_dir("电影", "archive")
        media_dir = self.client.create_dir("钢铁侠 (2008) {tmdb-1726}", movie_root)
        existing = _file("existing", "钢铁侠.2008.mkv", media_dir, size=2 * 1024 ** 3)
        self.client.tree[media_dir].append(existing)
        self.client.infos[existing.file_id] = existing

        with self.assertRaisesRegex(RuntimeError, "归档目标内容已变化"):
            self.service.execute_preview("owner", self.preview_id)


class PartialDirectoryScrapeExecutionTests(IsolatedDatabaseTestCase):
    def setUp(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        source_items = [
            _file(f"e{episode}", f"Example.Show.S01E{episode:02d}.mkv", "show-dir")
            for episode in range(1, 5)
        ]
        source_items.append(_file("unknown", "x.mp4", "show-dir"))
        tree = {"show-dir": source_items, "archive": []}
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "archive": _dir("archive", "媒体库"),
            **{item.file_id: item for item in source_items},
        }
        self.client = _MutableTreeClient(tree, infos)
        self.scraper = _DirectoryScrapeTMDB()
        self.rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=True,
            link_strm=False,
            notify_enabled=False,
        )
        self.store = DirectoryScrapeStore()
        self.service = DirectoryScrapeService(
            client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper),
            store=self.store,
            rules_loader=lambda: self.rules,
        )

    def test_large_directory_preview_keeps_every_video_without_cloud_writes(self):
        # 仅替代云盘和 TMDB 边界；真实检查、规划、签名及预览存储均执行。
        for count in (99, 100, 101, 150):
            with self.subTest(count=count):
                videos = [
                    _file(f"large-{index}", f"Example.Show.S01E{index:03d}.mkv", "show-dir")
                    for index in range(1, count + 1)
                ]
                self.client.tree["show-dir"] = videos
                self.client.infos.update({item.file_id: item for item in videos})
                with (
                    patch.object(self.client, "move", wraps=self.client.move) as move,
                    patch.object(self.client, "rename", wraps=self.client.rename) as rename,
                    patch.object(self.client, "create_dir", wraps=self.client.create_dir) as create,
                    patch.object(self.client, "delete", wraps=self.client.delete) as delete,
                    patch("app.modules.media_probe.probe_media_profiles_batch", return_value={}),
                ):
                    inspection = self.service.inspect("owner", "show-dir")
                    preview = self.service.preview("owner", inspection["inspection_id"], "123", "tv")
                self.assertEqual(inspection["counts"]["video"], count)
                self.assertEqual(len(preview["plans"]), count)
                self.assertEqual({plan["file_id"] for plan in preview["plans"]}, {item.file_id for item in videos})
                self.assertFalse(preview["cloud_write"])
                self.assertEqual(self.client.tree["show-dir"], videos)
                self.assertEqual(len(self.store.get_preview("owner", preview["preview_id"]).plans), count)
                for operation in (move, rename, create, delete):
                    operation.assert_not_called()

    def test_multiple_files_keep_partial_stats_when_one_real_move_fails(self):
        inspection = self.service.inspect("owner", "show-dir")
        preview = self.service.preview(
            "owner", inspection["inspection_id"], "123", "tv",
        )
        original_move = self.client.move

        def fail_second_video(file_ids, parent_id):
            if "e2" in file_ids:
                raise RuntimeError("injected second-file write failure")
            return original_move(file_ids, parent_id)

        with patch.object(self.client, "move", side_effect=fail_second_video):
            result = self.service.execute_preview("owner", preview["preview_id"])

        self.assertGreater(result["stats"]["moved"], 0)
        self.assertGreater(result["stats"]["failed"], 0)
        actual_moved = sum(
            self.client.infos[f"e{episode}"].parent_id != "show-dir"
            for episode in range(1, 5)
        )
        self.assertEqual(result["stats"]["moved"], actual_moved)
        self.assertEqual(set(result), {"preview_id", "directory", "stats", "log_ids"})
        self.assertNotEqual(self.client.infos["e1"].parent_id, "show-dir")
        self.assertEqual(self.client.infos["e2"].parent_id, "show-dir")
        with self.assertRaises(KeyError):
            self.service.execute_preview("owner", preview["preview_id"])

    def test_preview_and_execute_only_process_primary_series_group(self):
        inspection = self.service.inspect("owner", "show-dir")
        self.assertEqual(inspection["counts"]["video"], 4)
        self.assertEqual(inspection["counts"]["pending_video"], 1)
        self.assertEqual(inspection["pending_videos"][0]["file_id"], "unknown")

        preview = self.service.preview(
            "owner",
            inspection["inspection_id"],
            "123",
            "tv",
        )
        self.assertEqual(
            {item["file_id"] for item in preview["plans"]},
            {"e1", "e2", "e3", "e4"},
        )
        self.assertEqual(preview["stats"]["pending_confirmation"], 1)

        result = self.service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 4)
        self.assertEqual(result["stats"]["pending_confirmation"], 1)
        self.assertNotIn("group_results", result["stats"])
        self.assertNotIn("group_progress", result["stats"])
        self.assertEqual(self.client.infos["unknown"].parent_id, "show-dir")
        self.assertIn("show-dir", self.client.infos)
        for episode in range(1, 5):
            self.assertNotEqual(self.client.infos[f"e{episode}"].parent_id, "show-dir")

    def test_pending_file_change_invalidates_existing_preview(self):
        inspection = self.service.inspect("owner", "show-dir")
        preview = self.service.preview(
            "owner",
            inspection["inspection_id"],
            "123",
            "tv",
        )
        self.client.rename("unknown", "changed-x.mp4")

        with self.assertRaisesRegex(RuntimeError, "目录内容已变化"):
            self.service.execute_preview("owner", preview["preview_id"])

    def test_new_empty_source_directory_invalidates_existing_preview(self):
        inspection = self.service.inspect("owner", "show-dir")
        preview = self.service.preview(
            "owner",
            inspection["inspection_id"],
            "123",
            "tv",
        )
        new_directory_id = self.client.create_dir("new-empty", "show-dir")

        with self.assertRaisesRegex(RuntimeError, "目录内容已变化"):
            self.service.execute_preview("owner", preview["preview_id"])

        self.assertIn(new_directory_id, self.client.infos)

    def test_video_specific_metadata_moves_while_pending_video_stays(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        episodes = [
            _file(f"m{episode}", f"Example.Show.S01E{episode:02d}.mkv", "show-dir")
            for episode in range(1, 5)
        ]
        metadata = _file("episode-nfo", "Example.Show.S01E01.nfo", "show-dir", size=1024)
        unknown = _file("metadata-unknown", "x.mp4", "show-dir")
        tree = {"show-dir": [*episodes, metadata, unknown], "archive": []}
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "archive": _dir("archive", "媒体库"),
            "episode-nfo": metadata,
            "metadata-unknown": unknown,
            **{item.file_id: item for item in episodes},
        }
        client = _MutableTreeClient(tree, infos)
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, self.scraper),
            store=DirectoryScrapeStore(),
            rules_loader=lambda: self.rules,
        )
        inspection = service.inspect("owner", "show-dir")
        self.assertEqual(inspection["counts"]["metadata"], 1)
        preview = service.preview("owner", inspection["inspection_id"], "123", "tv")
        self.assertEqual(
            [item["file_id"] for item in preview["companion_plans"] if item["action"] == "move"],
            ["episode-nfo"],
        )

        result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["metadata_moved"], 1)
        self.assertNotEqual(client.infos["episode-nfo"].parent_id, "show-dir")
        self.assertEqual(client.infos["metadata-unknown"].parent_id, "show-dir")

    def test_nested_pending_directory_is_preserved_during_empty_cleanup(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        season_dir = _dir("season", "Season 01", "show-dir")
        pending_dir = _dir("pending-dir", "待处理", "show-dir")
        episodes = [
            _file(f"n{episode}", f"Example.Show.S01E{episode:02d}.mkv", "season")
            for episode in range(1, 5)
        ]
        unknown = _file("nested-unknown", "x.mp4", "pending-dir")
        tree = {
            "show-dir": [season_dir, pending_dir],
            "season": episodes,
            "pending-dir": [unknown],
            "archive": [],
        }
        infos = {
            "show-dir": _dir("show-dir", "Example Show"),
            "season": season_dir,
            "pending-dir": pending_dir,
            "nested-unknown": unknown,
            "archive": _dir("archive", "媒体库"),
            **{item.file_id: item for item in episodes},
        }
        client = _MutableTreeClient(tree, infos)
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, self.scraper),
            store=DirectoryScrapeStore(),
            rules_loader=lambda: self.rules,
        )
        inspection = service.inspect("owner", "show-dir")
        preview = service.preview("owner", inspection["inspection_id"], "123", "tv")

        result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 4)
        self.assertNotIn("season", client.infos)
        self.assertIn("pending-dir", client.infos)
        self.assertEqual(client.infos["nested-unknown"].parent_id, "pending-dir")


class SingleFileScrapeScopeTests(IsolatedDatabaseTestCase):
    def setUp(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        source_items = [
            _file("supergirl", "Supergirl.2026.mkv", "source"),
            _file("other", "Other.Movie.2025.mkv", "source"),
            _file(
                "supergirl-sub",
                "Supergirl.2026.zh.srt",
                "source",
                size=1024,
            ),
            _file("other-sub", "Other.Movie.2025.srt", "source", size=1024),
            _file("supergirl-nfo", "Supergirl.2026.nfo", "source", size=1024),
            _file("supergirl-poster", "Supergirl.2026.jpg", "source", size=1024),
            _file("advert", "请勿相信广告.txt", "source", size=1024),
            _dir("extras", "花絮", "source"),
        ]
        tree = {
            "source": source_items,
            "extras": [_file("extra-video", "Behind.The.Scenes.mkv", "extras")],
            "archive": [],
        }
        infos = {
            "source": _dir("source", "下载目录"),
            "archive": _dir("archive", "媒体库"),
            **{
                item.file_id: item
                for items in tree.values()
                for item in items
            },
        }
        self.client = _MutableTreeClient(tree, infos)
        self.scraper = _DirectoryScrapeTMDB()
        self.rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=False,
            link_strm=False,
            notify_enabled=False,
        )
        self.store = DirectoryScrapeStore()
        self.service = DirectoryScrapeService(
            client=cast(GuangYaClient, self.client),
            scraper=cast(TMDBScraper, self.scraper),
            store=self.store,
            rules_loader=lambda: self.rules,
        )

    def _inspect_file(self) -> str:
        result = self.service.inspect_file("owner", "supergirl")
        return result["inspection_id"]

    def test_file_inspection_records_file_scope(self):
        inspection_id = self._inspect_file()

        record = self.store.get_inspection("owner", inspection_id)
        self.assertEqual(record.scope_type, "file")
        self.assertEqual(record.scope_id, "supergirl")

    def test_file_preview_only_plans_selected_video_and_matching_subtitle(self):
        inspection_id = self._inspect_file()

        preview = self.service.preview("owner", inspection_id, "1726", "movie")

        self.assertEqual(
            [row["file_id"] for row in preview["plans"]],
            ["supergirl"],
        )
        moved_companions = [
            row["file_id"]
            for row in preview["companion_plans"]
            if row["action"] == "move"
        ]
        self.assertEqual(moved_companions, ["supergirl-sub"])
        preview_record = self.store.get_preview("owner", preview["preview_id"])
        self.assertEqual(preview_record.scope_type, "file")
        self.assertEqual(preview_record.scope_id, "supergirl")

    def test_unknown_scope_type_is_rejected_instead_of_scanning_broadly(self):
        inspection_id = self._inspect_file()
        record = self.store.get_inspection("owner", inspection_id)
        record.scope_type = "unknown"

        with self.assertRaisesRegex(RuntimeError, "作用域"):
            self.service.preview("owner", inspection_id, "1726", "movie")

    def test_file_execute_never_moves_other_video_or_junk(self):
        # 另一个版本的完整文件名恰好也是所选视频的合法字幕语言尾缀。
        for item in (
            _file("english-cut", "Supergirl.2026.en.mp4", "source"),
            _file("english-sub", "Supergirl.2026.en.srt", "source", size=1024),
        ):
            self.client.tree["source"].append(item)
            self.client.infos[item.file_id] = item
        inspection_id = self._inspect_file()
        preview_id = self.service.preview(
            "owner",
            inspection_id,
            "1726",
            "movie",
        )["preview_id"]

        result = self.service.execute_preview("owner", preview_id)

        self.assertEqual(result["stats"]["moved"], 1)
        self.assertNotEqual(self.client.infos["supergirl"].parent_id, "source")
        self.assertNotEqual(self.client.infos["supergirl-sub"].parent_id, "source")
        self.assertEqual(self.client.infos["english-sub"].parent_id, "source")
        self.assertEqual(self.client.infos["english-sub"].name, "Supergirl.2026.en.srt")
        for file_id in (
            "english-cut",
            "other",
            "other-sub",
            "supergirl-nfo",
            "supergirl-poster",
            "advert",
            "extras",
            "extra-video",
        ):
            expected_parent = "extras" if file_id == "extra-video" else "source"
            self.assertEqual(self.client.infos[file_id].parent_id, expected_parent)

    def test_same_stem_video_added_after_preview_leaves_ambiguous_subtitle_at_source(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError, DirectoryScrapeGoneError

        preview = self.service.preview("owner", self._inspect_file(), "1726", "movie")
        other = _file("second-cut", "Supergirl.2026.mp4", "source")
        self.client.tree["source"].append(other)
        self.client.infos[other.file_id] = other
        before = self.client.infos.copy()

        with self.assertRaises(DirectoryScrapeConflictError):
            self.service.execute_preview("owner", preview["preview_id"])
        self.assertEqual(self.client.infos, before)

        fresh = self.service.preview("owner", self._inspect_file(), "1726", "movie")
        self.assertEqual(fresh["companion_plans"], [])
        result = self.service.execute_preview("owner", fresh["preview_id"])
        self.assertEqual((result["stats"]["moved"], result["stats"]["subtitle_moved"]), (1, 0))
        self.assertNotEqual(self.client.infos["supergirl"].parent_id, "source")
        for file_id in ("supergirl-sub", "second-cut"):
            self.assertEqual(self.client.infos[file_id], before[file_id])
        with self.assertRaises(DirectoryScrapeGoneError):
            self.service.execute_preview("owner", fresh["preview_id"])

    def test_spaced_file_names_use_the_name_extension_and_keep_exact_source_names(self):
        from dataclasses import replace
        from app.modules.directory_scrape_errors import DirectoryScrapeRequestError

        names = {
            "supergirl": " Supergirl.2026.MKV ",
            "supergirl-sub": " Supergirl.2026.zh.SRT ",
            "other": " Supergirl.2026.en.MP4 ",
            "other-sub": " Supergirl.2026.en.SRT ",
            "advert": " Note.TXT ",
        }
        for index, item in enumerate(self.client.tree["source"]):
            if item.file_id in names:
                declared = "mkv" if item.file_id == "advert" else "txt"
                updated = replace(item, name=names[item.file_id], extension=declared)
                self.client.tree["source"][index] = updated
                self.client.infos[item.file_id] = updated

        with self.assertRaises(DirectoryScrapeRequestError):
            self.service.inspect_file("owner", "advert")
        preview = self.service.preview("owner", self._inspect_file(), "1726", "movie")
        self.assertEqual([row["original_name"] for row in preview["plans"]], [names["supergirl"]])
        self.assertEqual([row["original_name"] for row in preview["companion_plans"]], [names["supergirl-sub"]])
        result = self.service.execute_preview("owner", preview["preview_id"])
        self.assertEqual((result["stats"]["moved"], result["stats"]["subtitle_moved"]), (1, 1))
        video = self.client.infos["supergirl"]
        subtitle = self.client.infos["supergirl-sub"]
        self.assertNotEqual(video.parent_id, "source")
        self.assertTrue(video.name.lower().endswith(".mkv"), video.name)
        self.assertEqual(subtitle.parent_id, video.parent_id)
        self.assertTrue(subtitle.name.endswith(".zh.srt"), subtitle.name)
        for file_id in ("other", "other-sub", "advert"):
            item = self.client.infos[file_id]
            self.assertEqual((item.parent_id, item.name), ("source", names[file_id]))

    def test_file_execute_excludes_companions_added_after_preview_validation(self):
        inspection_id = self._inspect_file()
        preview = self.service.preview("owner", inspection_id, "1726", "movie")
        late = _file("late-subtitle", "Supergirl.2026.en.srt", "source", size=1024)
        plan_signature = self.service._plan_signature

        def add_after_validation(*args):
            signature = plan_signature(*args)
            self.client.tree["source"].append(late)
            self.client.infos[late.file_id] = late
            return signature

        with patch.object(self.service, "_plan_signature", side_effect=add_after_validation):
            result = self.service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 1)
        self.assertEqual(result["stats"]["subtitle_moved"], 1)
        self.assertNotIn("group_results", result["stats"])
        self.assertNotIn("group_progress", result["stats"])
        self.assertNotEqual(self.client.infos["supergirl-sub"].parent_id, "source")
        self.assertEqual(self.client.infos[late.file_id].parent_id, "source")
        self.assertEqual(self.client.infos[late.file_id].name, late.name)


class DirectorySeasonOverrideTests(IsolatedDatabaseTestCase):
    class SeasonScraper(_DirectoryScrapeTMDB):
        _parser = TMDBScraper()

        def parse_media(self, filename: str, parent_path: str = "", match=None, *, filename_only=False, is_directory=False):
            return self._parser.parse_media(filename, parent_path, match, filename_only=filename_only, is_directory=is_directory)

        def get_detail_with_credits(self, tmdb_id: str, media_type: str) -> dict:
            if media_type == "tv":
                return {
                    "id": int(tmdb_id),
                    "name": "平凡职业造就世界最强",
                    "original_name": "Arifureta Shokugyou de Sekai Saikyou",
                    "first_air_date": "2019-07-08",
                    "overview": "",
                    "genres": [{"id": 16, "name": "动画"}],
                    "origin_country": ["JP"],
                    "seasons": [
                        {"season_number": 1, "episode_count": 13},
                        {"season_number": 2, "episode_count": 12},
                        {"season_number": 3, "episode_count": 16},
                    ],
                    "credits": {"cast": [], "crew": []},
                }
            return super().get_detail_with_credits(tmdb_id, media_type)

    def _build(
        self,
        *,
        clean_empty: bool = False,
        directory_name: str | None = None,
        source_items: list[GuangYaFile] | None = None,
        client_type: type[_MutableTreeClient] = _MutableTreeClient,
    ):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        directory_name = directory_name or (
            "[H-Enc] Arifureta Shokugyou de Sekai Saikyou "
            "2nd Season (BDRip 1080p HEVC FLAC)"
        )
        episodes = source_items or [
            _file("episode-1", "Arifureta Shokugyou de Sekai Saikyou - 01.mkv", "source"),
            _file("episode-2", "Arifureta Shokugyou de Sekai Saikyou - 02.mkv", "source"),
        ]
        tree = {"source": episodes, "archive": []}
        infos = {
            "source": _dir("source", directory_name),
            "archive": _dir("archive", "媒体库"),
            **{item.file_id: item for item in episodes},
        }
        client = client_type(tree, infos)
        rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=clean_empty,
            link_strm=False,
            notify_enabled=False,
        )
        store = DirectoryScrapeStore()
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, self.SeasonScraper()),
            store=store,
            rules_loader=lambda: rules,
        )
        return service, store, client

    def test_lost_move_response_reclaims_owned_empty_folders_and_preserves_occupied_ones(self):
        for occupy in (False, True):
            with self.subTest(occupied=occupy):
                episode = _file("episode-1", "Arifureta Shokugyou de Sekai Saikyou - 01.mkv", "source")
                service, _, client = self._build(clean_empty=True, source_items=[episode])
                self.addCleanup(service.close)
                inspection = service.inspect("owner", "source")
                preview = service.preview("owner", inspection["inspection_id"], "86034", "tv")
                category = preview["plans"][0]["target_path"].split("/")[0]
                existing = _dir("existing-category", category, "archive")
                client.tree["archive"].append(existing)
                client.infos[existing.file_id] = existing
                preview = service.preview("owner", inspection["inspection_id"], "86034", "tv")
                move = client.move

                def lost_response(file_ids, target_id):
                    move(file_ids, target_id)
                    if target_id != "source":
                        if occupy:
                            later_file = _file("new-file", "external.txt", target_id)
                            client.tree[target_id].append(later_file)
                            client.infos[later_file.file_id] = later_file
                        raise TimeoutError("move committed before response was lost")
                    return True

                with patch.object(client, "move", side_effect=lost_response):
                    result = service.execute_preview("owner", preview["preview_id"])
                self.assertEqual((result["stats"]["moved"], result["stats"]["failed"]), (0, 1))
                self.assertEqual(client.file_info(episode.file_id), episode)
                self.assertEqual(client.list_dir("archive"), [existing])
                if occupy:
                    self.assertIsNotNone(client.file_info("new-file"))
                    self.assertEqual(client.deleted, [])
                else:
                    self.assertFalse(client.list_dir(existing.file_id))
                    self.assertEqual(client.deleted, ["created-2", "created-1"])

    def _build_mf_staging(self, *, active=False, with_confirmation=False):
        from app.repositories import download_requests, organize_confirmations

        self.enterContext(isolated_test_database("directory-mf-staging.db"))
        self.enterContext(patch("app.modules.organize_tasks.config.get", side_effect=lambda key, default="": default))
        self.enterContext(patch("app.modules.telegram_notification_center.wake_telegram_notification_dispatcher"))
        self.enterContext(patch("app.modules.organize_confirmations.wake_recognition_review_dispatcher"))
        service, _store, client = self._build(
            clean_empty=True,
            directory_name="MF-42-Arifureta Shokugyou de Sekai Saikyou 2nd Season",
        )
        self.addCleanup(service.close)
        client.tree["0"] = [client.infos["source"], client.infos["archive"]]
        videos = list(client.tree["source"])
        nested_id = client.create_dir("Season 2", "source")
        client.move([item.file_id for item in videos], nested_id)
        request_id, _ = download_requests.create_download_request("directory-mf-staging", "magnet")
        download_requests.update_download_request(
            request_id, targets="guangya", status="downloading" if active else "completed",
            gy_status="downloading" if active else "completed", gy_isolated=1,
            gy_target_dir="source", gy_staging_parent_dir="0",
            gy_staging_name=client.infos["source"].name,
            gy_staging_cleanup_status="pending" if active else "retained",
            organize_started=0 if active else 1,
            organize_status="queued" if active else "requires_manual" if with_confirmation else "completed",
            organize_task_id="old-task", gy_task_id="cloud-task", gy_task_ids='["cloud-task"]',
        )
        if with_confirmation:
            organize_confirmations.create_organize_confirmation(
                token="mf-old-card", fingerprint="mf-old-card", chat_id="", source_name="MF staging",
                directory_path="/", expires_at="2099-01-01 00:00:00",
                payload={
                    "source_dir_id": "source", "organize_task_id": "old-task",
                    "download_request_ids": [request_id],
                    "files": [{
                        "file_id": item.file_id, "parent_id": nested_id, "name": item.name,
                        "size": item.size, "etag": item.etag,
                    } for item in videos],
                },
            )
        return service, client, request_id, nested_id

    def _drain_mf_staging_cleanup(self, service, client):
        from app.modules.download_staging_reconcile import reconcile_with_client

        lock = CrossProcessLock("guangya-organize", directory=self.test_db_path.parent)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            return reconcile_with_client(client, rules=service.rules_loader(), writer_lock=lock)
        finally:
            lock.release()

    def test_execute_preserves_active_download_staging_root_and_children(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
        from app.repositories import download_requests

        service, client, request_id, nested_id = self._build_mf_staging(active=True)
        original_infos = dict(client.infos)
        original_tree = {key: tuple(item.file_id for item in items) for key, items in client.tree.items()}
        with (
            patch.object(client, "create_dir", wraps=client.create_dir) as create,
            patch.object(client, "move", wraps=client.move) as move,
            patch.object(client, "rename", wraps=client.rename) as rename,
            patch.object(client, "delete", wraps=client.delete) as delete,
            patch.object(client, "delete_empty_directory", wraps=client.delete_empty_directory) as delete_empty,
        ):
            for scope_id in ("source", nested_id):
                with self.subTest(scope_id=scope_id):
                    inspected = service.inspect("owner", scope_id)
                    preview = service.preview("owner", inspected["inspection_id"], "86034", "tv")
                    with self.assertRaises(DirectoryScrapeConflictError):
                        service.execute_preview("owner", preview["preview_id"])
                    self.assertFalse(service.store.get_preview("owner", preview["preview_id"]).claimed)
            for operation in (create, move, rename, delete, delete_empty):
                operation.assert_not_called()
        self.assertEqual(client.infos, original_infos)
        self.assertEqual({key: tuple(item.file_id for item in items) for key, items in client.tree.items()}, original_tree)
        self.assertEqual(client.deleted, [])
        row = download_requests.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["gy_status"], row["gy_staging_cleanup_status"]), ("downloading", "pending"))

    def test_execute_refuses_target_claimed_by_download_after_preview(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
        from app.repositories import download_requests

        service, client, _, _ = self._build_mf_staging()
        inspected = service.inspect("owner", "source")
        preview = service.preview("owner", inspected["inspection_id"], "86034", "tv")
        request_id, _ = download_requests.create_download_request("new-target-claim", "magnet")
        download_requests.update_download_request(
            request_id, targets="guangya", status="downloading", gy_status="downloading",
            gy_isolated=1, gy_target_dir="archive", gy_staging_parent_dir="0",
            gy_staging_name=client.infos["archive"].name,
        )
        original = dict(client.infos)
        with (patch.object(client, "create_dir", wraps=client.create_dir) as create,
              patch.object(client, "move", wraps=client.move) as move,
              patch.object(client, "rename", wraps=client.rename) as rename,
              patch.object(client, "delete", wraps=client.delete) as delete):
            with self.assertRaisesRegex(DirectoryScrapeConflictError, "目标目录正被下载任务使用"):
                service.execute_preview("owner", preview["preview_id"])
            for operation in (create, move, rename, delete):
                operation.assert_not_called()
        self.assertEqual(client.infos, original)
        self.assertFalse(service.store.get_preview("owner", preview["preview_id"]).claimed)

    def test_execute_reconciles_completed_download_card_and_durable_staging_cleanup(self):
        from app.repositories import download_requests, organize_confirmations

        service, client, request_id, nested_id = self._build_mf_staging(with_confirmation=True)
        inspected = service.inspect("owner", "source")
        preview = service.preview("owner", inspected["inspection_id"], "86034", "tv")
        result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 2)
        self.assertEqual(result["stats"]["source_dir_cleaned"], int("source" not in client.infos))
        card = organize_confirmations.get_organize_confirmation("mf-old-card")
        assert card is not None
        self.assertEqual(card["status"], "completed")
        with db.get_conn() as conn:
            job = conn.execute(
                "SELECT status FROM download_staging_reconcile WHERE confirmation_id=?", (card["id"],),
            ).fetchone()
        self.assertIsNotNone(job)
        self._drain_mf_staging_cleanup(service, client)
        row = download_requests.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["status"], row["gy_status"]), ("completed", "completed"))
        self.assertEqual((row["organize_status"], row["gy_staging_cleanup_status"]), ("completed", "completed"))
        self.assertEqual(row["gy_staging_cleanup_error"], "")
        for file_id in ("episode-1", "episode-2"):
            video = client.infos[file_id]
            self.assertNotIn(video.parent_id, ("source", nested_id))
            self.assertIn(video, client.tree[video.parent_id])
        self.assertNotIn("source", client.infos)
        self.assertNotIn(nested_id, client.infos)
        self.assertEqual(client.deleted.count("source"), 1)
        self.assertEqual(client.deleted.count(nested_id), 1)
        with db.get_conn() as conn:
            job = conn.execute(
                "SELECT status FROM download_staging_reconcile WHERE confirmation_id=?", (card["id"],),
            ).fetchone()
        assert job is not None
        self.assertEqual(job["status"], "completed")
        deleted = list(client.deleted)
        self._drain_mf_staging_cleanup(service, client)
        self.assertEqual(client.deleted, deleted)

    def test_execute_cleans_completed_download_staging_without_a_confirmation_card(self):
        from app.repositories import download_requests

        service, client, request_id, nested_id = self._build_mf_staging()
        inspected = service.inspect("owner", nested_id)
        preview = service.preview("owner", inspected["inspection_id"], "86034", "tv")
        result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["moved"], 2)
        self.assertEqual(result["stats"]["source_dir_cleaned"], int("source" not in client.infos))
        row = download_requests.get_download_request(request_id)
        assert row is not None
        self.assertEqual((row["status"], row["gy_status"]), ("completed", "completed"))
        self.assertEqual((row["organize_status"], row["gy_staging_cleanup_status"]), ("completed", "completed"))
        self.assertEqual(row["gy_staging_cleanup_error"], "")
        for file_id in ("episode-1", "episode-2"):
            video = client.infos[file_id]
            self.assertNotIn(video.parent_id, ("source", nested_id))
            self.assertIn(video, client.tree[video.parent_id])
        self.assertNotIn("source", client.infos)
        self.assertNotIn(nested_id, client.infos)
        deleted = list(client.deleted)
        self._drain_mf_staging_cleanup(service, client)
        self.assertEqual(client.deleted, deleted)

    def test_directory_inferred_season_is_used_by_preview_and_execute(self):
        service, store, client = self._build()
        inspected = service.inspect("owner", "source")

        self.assertEqual(inspected["suggested_query"], "Arifureta Shokugyou de Sekai Saikyou")
        self.assertEqual(inspected["season"], 2)
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv"
        )

        self.assertTrue(all("/Season 2" in plan["target_path"] for plan in preview["plans"]))
        self.assertEqual(
            [plan["new_name"] for plan in preview["plans"]],
            [
                "平凡职业造就世界最强.2019.S02E01.mkv",
                "平凡职业造就世界最强.2019.S02E02.mkv",
            ],
        )
        record = store.get_preview("owner", preview["preview_id"])
        self.assertEqual((record.season_override, record.episode_override), (2, None))

        service.execute_preview("owner", preview["preview_id"])
        self.assertIn("S02E01", client.infos["episode-1"].name)
        self.assertIn("S02E02", client.infos["episode-2"].name)

    def test_execute_freezes_confirmed_members_and_keeps_live_source_cleanup(self):
        stem = "Arifureta Shokugyou de Sekai Saikyou - 01"
        for nested in (False, True):
            with self.subTest(nested=nested):
                parent_id = "season" if nested else "source"
                confirmed = [
                    _file("episode-1", f"{stem}.mkv", parent_id),
                    _file("subtitle-1", f"{stem}.zh.srt", parent_id, size=1024),
                    _file("metadata-1", f"{stem}.nfo", parent_id, size=1024),
                ]
                service, _store, client = self._build(
                    clean_empty=True,
                    source_items=(
                        [_dir("season", "Season 2", "source")]
                        if nested else list(confirmed)
                    ),
                )
                self.addCleanup(service.close)
                if nested:
                    client.tree[parent_id] = list(confirmed)
                    client.infos.update({item.file_id: item for item in confirmed})
                known_empty = _dir("known-empty", "Waiting", parent_id)
                client.tree[parent_id].append(known_empty)
                client.tree[known_empty.file_id] = []
                client.infos[known_empty.file_id] = known_empty
                inspected = service.inspect("owner", "source")
                preview = service.preview(
                    "owner", inspected["inspection_id"], "86034", "tv"
                )
                self.assertEqual([plan["file_id"] for plan in preview["plans"]], ["episode-1"])
                self.assertEqual(
                    {item["file_id"] for item in preview["companion_plans"]},
                    {"subtitle-1", "metadata-1"},
                )
                late = [
                    _file("late-video", "Arifureta Shokugyou de Sekai Saikyou - 03.mkv", parent_id),
                    _file("late-subtitle", f"{stem}.en.srt", parent_id, size=1024),
                    _file("late-artwork", f"{stem}.jpg", parent_id, size=1024),
                    _dir("late-dir", "Season 2", parent_id),
                    _dir("late-empty", "Empty", parent_id),
                ]
                late_child = _file(
                    "late-child", "Arifureta Shokugyou de Sekai Saikyou - 04.mkv", "late-dir"
                )
                late_in_empty = _file("late-in-empty", "New.Upload.mkv", "known-empty")
                plan_signature = service._plan_signature

                def add_after_validation(*args):
                    signature = plan_signature(*args)
                    # 快照/目标已复核、签名已计算；模拟真实执行扫描前的并发上传。
                    client.tree[parent_id].extend(late)
                    client.infos.update({item.file_id: item for item in [*late, late_child, late_in_empty]})
                    client.tree["late-dir"] = [late_child]
                    client.tree["late-empty"] = []
                    client.tree["known-empty"] = [late_in_empty]
                    return signature

                with patch.object(
                    service, "_plan_signature", side_effect=add_after_validation
                ) as boundary, patch.object(client, "list_dir", wraps=client.list_dir) as listings:
                    result = service.execute_preview("owner", preview["preview_id"])

                boundary.assert_called_once()
                for item in [*late, late_child, late_in_empty, known_empty]:
                    self.assertIn(item.file_id, client.infos)
                    current = client.infos[item.file_id]
                    self.assertEqual(current.parent_id, item.parent_id, "未预览成员不得被移动")
                    self.assertEqual(current.name, item.name, "未预览成员不得被改名")
                for item in confirmed:
                    self.assertNotEqual(client.infos[item.file_id].parent_id, parent_id)
                self.assertEqual(result["stats"]["total"], 1)
                self.assertEqual(result["stats"]["moved"], 1)
                self.assertEqual(result["stats"]["subtitle_moved"], 1)
                # 既有 metadata_moved 计数包含字幕和 NFO 两个伴随文件。
                self.assertEqual(result["stats"]["metadata_moved"], 2)
                self.assertEqual(result["stats"]["failed"], 0)
                expected_groups = 1 if nested else 2
                self.assertEqual(len(result["stats"]["group_results"]), expected_groups)
                self.assertEqual(result["stats"]["group_progress"]["total"], expected_groups)
                self.assertEqual(result["stats"]["source_groups_total"], expected_groups)
                self.assertEqual(result["stats"]["source_groups_completed"], expected_groups)
                self.assertIn("source", client.infos)
                self.assertIn(parent_id, client.infos)
                self.assertFalse(client.deleted)
                self.assertNotIn("late-dir", [call.args[0] for call in listings.call_args_list])
                self.assertNotIn("late-empty", [call.args[0] for call in listings.call_args_list])
                self.assertEqual(
                    {
                        str(item["file_id"])
                        for log_id in result["log_ids"]
                        for item in db.list_organize_log_items(log_id)
                    },
                    {item.file_id for item in confirmed},
                )

    def test_multi_season_subdirectories_preview_duplicate_episode_names_safely(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        tree = {
            "source": [
                _dir("season-1", "Season 01", "source"),
                _dir("season-2", "Season 02", "source"),
            ],
            "season-1": [_file("s1e1", "01.mkv", "season-1")],
            "season-2": [_file("s2e1", "01.mkv", "season-2")],
            "archive": [],
        }
        infos = {
            "source": _dir("source", "Arifureta Shokugyou de Sekai Saikyou"),
            "season-1": _dir("season-1", "Season 01", "source"),
            "season-2": _dir("season-2", "Season 02", "source"),
            "archive": _dir("archive", "媒体库"),
            "s1e1": tree["season-1"][0],
            "s2e1": tree["season-2"][0],
        }
        client = _MutableTreeClient(tree, infos)
        rules = OrganizeRules(
            target_dir_id="archive", small_file_mb=0,
            region_split=False, year_split=False,
            link_strm=False, notify_enabled=False,
        )
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, self.SeasonScraper()),
            store=DirectoryScrapeStore(),
            rules_loader=lambda: rules,
        )

        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv"
        )

        self.assertEqual(
            [(plan["file_id"], plan["new_name"]) for plan in preview["plans"]],
            [
                ("s1e1", "平凡职业造就世界最强.2019.S01E01.mkv"),
                ("s2e1", "平凡职业造就世界最强.2019.S02E01.mkv"),
            ],
        )
        self.assertIn("/Season 1", preview["plans"][0]["target_path"])
        self.assertIn("/Season 2", preview["plans"][1]["target_path"])

    def test_filename_season_and_bare_episode_preview_includes_episode_number(self):
        service, _store, _client = self._build(
            directory_name=(
                "[H-Enc] Arifureta Shokugyou de Sekai Saikyou "
                "Season 3 (BDRip 1080p HEVC FLAC)"
            ),
            source_items=[_file(
                "episode-16",
                "Arifureta Shokugyou de Sekai Saikyou Season 3 - 16.mkv",
                "source",
            )],
        )
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv"
        )

        self.assertEqual(len(preview["plans"]), 1)
        self.assertIn("/Season 3", preview["plans"][0]["target_path"])
        self.assertIn("S03E16", preview["plans"][0]["new_name"])

    def test_execute_reuses_created_target_chain_when_directory_listing_is_stale(self):
        source_items = [
            _file(
                f"episode-{episode}",
                f"Arifureta Shokugyou de Sekai Saikyou - {episode:02d}.mkv",
                "source",
            )
            for episode in range(1, 4)
        ]
        service, _store, client = self._build(
            directory_name=(
                "[H-Enc] Arifureta Shokugyou de Sekai Saikyou "
                "3rd Season (BDRip 1080p HEVC FLAC)"
            ),
            source_items=source_items,
            client_type=_EventuallyConsistentTreeClient,
        )
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv"
        )
        target_paths = {plan["target_path"] for plan in preview["plans"]}

        service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(len(target_paths), 1)
        assert isinstance(client, _EventuallyConsistentTreeClient)
        self.assertEqual(
            [name for _parent_id, name in client.create_calls],
            list(next(iter(target_paths)).split("/")),
        )
        self.assertEqual(
            len({client.infos[item.file_id].parent_id for item in source_items}),
            1,
        )

    def test_ova_is_archived_under_specials_without_overriding_regular_season(self):
        service, _store, client = self._build(
            directory_name="Kono Subarashii Sekai ni Shukufuku wo!",
            source_items=[
                _file(
                    "episode-1",
                    "Kono Subarashii Sekai ni Shukufuku wo! - 01.mkv",
                    "source",
                ),
                _file(
                    "ova-1",
                    "Kono Subarashii Sekai ni Shukufuku wo! - OVA.mkv",
                    "source",
                ),
            ],
            client_type=_EventuallyConsistentTreeClient,
        )
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv", season=1
        )

        targets = {plan["file_id"]: plan for plan in preview["plans"]}
        self.assertTrue(targets["episode-1"]["target_path"].endswith("/Season 1"))
        self.assertIn("S01E01", targets["episode-1"]["new_name"])
        self.assertTrue(targets["ova-1"]["target_path"].endswith("/Specials"))
        self.assertIn("S00E01", targets["ova-1"]["new_name"])

        service.execute_preview("owner", preview["preview_id"])

        episode_dir = client.infos["episode-1"].parent_id
        specials_dir = client.infos["ova-1"].parent_id
        self.assertNotEqual(episode_dir, specials_dir)
        self.assertEqual(
            client.infos[episode_dir].parent_id,
            client.infos[specials_dir].parent_id,
        )
        assert isinstance(client, _EventuallyConsistentTreeClient)
        self.assertEqual(
            sum(name.endswith("{tmdb-86034}") for _parent_id, name in client.create_calls),
            1,
        )

    def test_execute_cleans_selected_empty_source_directory_when_enabled(self):
        service, _store, client = self._build(clean_empty=True)
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv"
        )

        result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["source_dir_cleaned"], 1)
        self.assertIn("source", client.deleted)
        self.assertNotIn("source", client.infos)

    def test_cleanup_preserves_configured_permanent_source_directory(self):
        service, _store, client = self._build(clean_empty=True)
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv"
        )
        configured = '[{"id":"source","name":"永久来源"}]'

        with patch("app.modules.organize_tasks.config.get", return_value=configured):
            result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["source_dir_cleaned"], 0)
        self.assertEqual(result["stats"]["source_dir_cleanup_protected"], 1)
        self.assertIn(
            "根目录按安全策略保留",
            result["stats"]["empty_dir_cleanup_reasons"][0],
        )
        self.assertNotIn("source", client.deleted)
        self.assertIn("source", client.infos)

    def test_cleanup_refreshes_directory_version_after_confirming_it_is_empty(self):
        from app.modules.organize import Organizer
        from app.modules.organize_tasks import _cleanup_manual_source_root

        service, _store, client = self._build(clean_empty=True)
        self.addCleanup(service.close)
        client.tree["source"] = []
        fresh = GuangYaFile(
            "source", "下载目录", True, 0, "etag-fresh", "0", updated_at=99
        )
        client.infos["source"] = fresh
        original_delete = client.delete_empty_directory
        client.file_info = Mock(wraps=client.file_info)
        client.delete_empty_directory = Mock(wraps=original_delete)
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=service.scraper)
        self.addCleanup(organizer.close)
        stats = {}

        _cleanup_manual_source_root(
            organizer, "source", "下载目录", service.rules_loader(), stats, trigger_type="manual",
        )

        client.file_info.assert_called_once_with("source")
        client.delete_empty_directory.assert_called_once_with(
            "source", expected_etag="etag-fresh", expected_updated_at=99
        )
        self.assertEqual(stats["source_dir_cleaned"], 1)

    def test_cleanup_rechecks_cancel_immediately_before_recycle_delete(self):
        from app.modules.organize import Organizer
        from app.modules.organize_tasks import _cleanup_manual_source_root

        service, _store, client = self._build(clean_empty=True)
        self.addCleanup(service.close)
        client.tree["source"] = []
        client.delete_empty_directory = Mock(wraps=client.delete_empty_directory)
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=service.scraper)
        self.addCleanup(organizer.close)
        stats = {}
        checks = iter((False, True))

        _cleanup_manual_source_root(
            organizer, "source", "下载目录", service.rules_loader(), stats, trigger_type="manual",
            cancel_check=lambda: next(checks),
        )

        client.delete_empty_directory.assert_not_called()
        self.assertEqual(stats["stopped"], 1)
        self.assertEqual(stats["source_dir_cleanup_skipped"], 1)
        self.assertIn("source", client.infos)
        audit = db.list_organize_delete_audits(limit=1)[0]
        self.assertEqual(audit["status"], "blocked")
        self.assertEqual(
            audit["provider_result"],
            "未调用光鸭 provider；对象保留",
        )

    def test_cleanup_preserves_empty_source_when_execution_stats_are_unsafe(self):
        from app.modules.organize import Organizer
        from app.modules.organize_tasks import _cleanup_manual_source_root

        service, _store, client = self._build(clean_empty=True)
        self.addCleanup(service.close)
        client.tree["source"] = []
        organizer = Organizer(client=cast(GuangYaClient, client), scraper=service.scraper)
        self.addCleanup(organizer.close)
        stats = {"failed": 1}

        _cleanup_manual_source_root(
            organizer, "source", "下载目录", service.rules_loader(), stats, trigger_type="manual",
        )

        self.assertEqual(stats["source_dir_cleaned"], 0)
        self.assertEqual(stats["source_dir_cleanup_skipped"], 1)
        self.assertNotIn("source", client.deleted)
        self.assertIn("source", client.infos)

    def test_execute_preserves_source_directory_when_non_media_file_remains(self):
        service, _store, client = self._build(
            clean_empty=True,
            source_items=[
                _file(
                    "episode-1",
                    "Arifureta Shokugyou de Sekai Saikyou - 01.mkv",
                    "source",
                ),
                _file("note", "说明.txt", "source", size=128),
            ],
        )
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv"
        )

        result = service.execute_preview("owner", preview["preview_id"])

        self.assertEqual(result["stats"]["source_dir_cleaned"], 0)
        self.assertEqual(result["stats"]["source_dir_cleanup_not_empty"], 1)
        self.assertIn(
            "仍含",
            result["stats"]["empty_dir_cleanup_reasons"][0],
        )
        self.assertEqual([item.file_id for item in client.tree["source"]], ["note"])
        self.assertEqual(client.infos["note"].name, "说明.txt")
        self.assertNotIn("source", client.deleted)
        self.assertIn("source", client.infos)

    def test_extra_files_preview_and_execute_into_specials(self):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        root_items = [
            _file(
                "episode-1",
                "Arifureta Shokugyou de Sekai Saikyou - 01.mkv",
                "source",
            ),
            _dir("extras", "Extra", "source"),
        ]
        extra_items = [
            _file("nced", "NCED.mkv", "extras"),
            _file("ncop", "NCOP.mkv", "extras"),
        ]
        tree = {"source": root_items, "extras": extra_items, "archive": []}
        infos = {
            "source": _dir(
                "source",
                "[H-Enc] Arifureta Shokugyou de Sekai Saikyou 2nd Season",
            ),
            "extras": _dir("extras", "Extra", "source"),
            "archive": _dir("archive", "媒体库"),
            **{item.file_id: item for item in [*root_items, *extra_items]},
        }
        client = _MutableTreeClient(tree, infos)
        rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=False,
            link_strm=False,
            notify_enabled=False,
        )
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, self.SeasonScraper()),
            store=DirectoryScrapeStore(),
            rules_loader=lambda: rules,
        )
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner", inspected["inspection_id"], "86034", "tv", season=2
        )
        plans = {plan["file_id"]: plan for plan in preview["plans"]}

        self.assertTrue(plans["episode-1"]["target_path"].endswith("/Season 2"))
        self.assertIn("S02E01", plans["episode-1"]["new_name"])
        self.assertTrue(plans["nced"]["target_path"].endswith("/Specials"))
        self.assertIn("S00E01", plans["nced"]["new_name"])
        self.assertTrue(plans["ncop"]["target_path"].endswith("/Specials"))
        self.assertIn("S00E02", plans["ncop"]["new_name"])

        service.execute_preview("owner", preview["preview_id"])

        self.assertIn("S00E01", client.infos["nced"].name)
        self.assertIn("S00E02", client.infos["ncop"].name)
        self.assertEqual(
            client.infos["nced"].parent_id,
            client.infos["ncop"].parent_id,
        )
        self.assertEqual(client.infos[client.infos["nced"].parent_id].name, "Specials")

    def test_manual_directory_season_override_changes_all_episodes_only(self):
        service, store, _client = self._build()
        inspected = service.inspect("owner", "source")
        preview = service.preview(
            "owner",
            inspected["inspection_id"],
            "86034",
            "tv",
            season=3,
        )

        self.assertEqual(
            [plan["new_name"] for plan in preview["plans"]],
            [
                "平凡职业造就世界最强.2019.S03E01.mkv",
                "平凡职业造就世界最强.2019.S03E02.mkv",
            ],
        )
        record = store.get_preview("owner", preview["preview_id"])
        self.assertEqual((record.season_override, record.episode_override), (3, None))

        with self.assertRaisesRegex(
            Exception, "不能覆盖全部集号"
        ):
            service.preview(
                "owner",
                inspected["inspection_id"],
                "86034",
                "tv",
                season=3,
                episode=1,
            )


class SingleEpisodeOverrideTests(IsolatedDatabaseTestCase):
    class EpisodeScraper(_DirectoryScrapeTMDB):
        _parser = TMDBScraper()

        def parse_media(self, filename: str, parent_path: str = "", match=None, *, filename_only=False, is_directory=False):
            return self._parser.parse_media(filename, parent_path, match, filename_only=filename_only, is_directory=is_directory)

        def get_detail_with_credits(self, tmdb_id: str, media_type: str) -> dict:
            if media_type == "tv":
                return {
                    "id": int(tmdb_id),
                    "name": "攻壳机动队",
                    "original_name": "The Ghost in the Shell",
                    "first_air_date": "2026-01-01",
                    "overview": "",
                    "genres": [{"id": 16, "name": "动画"}],
                    "origin_country": ["JP"],
                    "seasons": [{"season_number": 0, "episode_count": 3}, {"season_number": 1, "episode_count": 12}],
                    "credits": {"cast": [], "crew": []},
                }
            return super().get_detail_with_credits(tmdb_id, media_type)

    def _build(self, filename=None):
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        filename = filename or "[LoliHouse] The Ghost in the Shell - 03 [WebRip 1080p HEVC-10bit AAC SRTx2].mkv"
        episode = _file("episode-3", filename, "source")
        tree = {"source": [episode], "archive": []}
        infos = {
            "source": _dir("source", "下载目录"),
            "archive": _dir("archive", "媒体库"),
            "episode-3": episode,
        }
        client = _MutableTreeClient(tree, infos)
        rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            region_split=False,
            year_split=False,
            clean_empty=False,
            link_strm=False,
            notify_enabled=False,
        )
        store = DirectoryScrapeStore()
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client),
            scraper=cast(TMDBScraper, self.EpisodeScraper()),
            store=store,
            rules_loader=lambda: rules,
        )
        return service, store, client

    def test_episode_without_season_defaults_to_s01_and_clean_query(self):
        service, _store, _client = self._build()
        inspected = service.inspect_file("owner", "episode-3")

        self.assertEqual(inspected["suggested_query"], "The Ghost in the Shell")
        self.assertEqual(inspected["media_type"], "tv")
        self.assertEqual((inspected["season"], inspected["episode"]), (1, 3))
        self.assertTrue(inspected["season_inferred"])

        preview = service.preview(
            "owner", inspected["inspection_id"], "255358", "tv"
        )
        self.assertIn("S01E03", preview["plans"][0]["new_name"])
        self.assertTrue(preview["plans"][0]["target_path"].endswith("/Season 1"))

    def test_season_only_hint_does_not_require_an_episode_override(self):
        service, _store, _client = self._build("The.Ghost.in.the.Shell.S01.mkv")
        inspected = service.inspect_file("owner", "episode-3")

        self.assertEqual((inspected["season"], inspected["episode"]), (1, None))
        preview = service.preview(
            "owner", inspected["inspection_id"], "255358", "tv"
        )
        self.assertIn("S01", preview["plans"][0]["new_name"])

    def test_parsed_episode_zero_is_normalized_to_first_special_in_preview(self):
        service, _store, _client = self._build("The.Ghost.in.the.Shell.S01E00.mkv")
        inspected = service.inspect_file("owner", "episode-3")

        self.assertEqual((inspected["season"], inspected["episode"]), (1, 0))
        preview = service.preview(
            "owner", inspected["inspection_id"], "255358", "tv"
        )
        self.assertIn("S00E01", preview["plans"][0]["new_name"])
        self.assertTrue(preview["plans"][0]["target_path"].endswith("/Specials"))

    def test_fractional_episode_is_normalized_to_special_in_preview(self):
        service, _store, _client = self._build(
            "The.Ghost.in.the.Shell.S01E07.5.mkv"
        )
        inspected = service.inspect_file("owner", "episode-3")

        preview = service.preview(
            "owner", inspected["inspection_id"], "255358", "tv"
        )

        self.assertIn("S00E01", preview["plans"][0]["new_name"])
        self.assertTrue(preview["plans"][0]["target_path"].endswith("/Specials"))

    def test_manual_episode_override_does_not_relabel_existing_other_episodes(self):
        service, _store, client = self._build(
            "The.Ghost.in.the.Shell.S02E04.1080p.WEB-DL.H265.AAC.mkv"
        )
        anime = client.create_dir("动漫", "archive")
        show = client.create_dir("攻壳机动队 (2026) {tmdb-255358}", anime)
        season = client.create_dir("Season 2", show)
        existing = [
            _file(
                "existing-2",
                "攻壳机动队.2026.S02E02.1080p.WEB-DL.H265.AAC.mkv",
                season,
                size=2 * 1024 * 1024 * 1024,
            ),
            _file(
                "existing-3",
                "攻壳机动队.2026.S02E03.1080p.WEB-DL.H265.AAC.mkv",
                season,
                size=2 * 1024 * 1024 * 1024,
            ),
        ]
        client.tree[season].extend(existing)
        client.infos.update({item.file_id: item for item in existing})

        inspected = service.inspect_file("owner", "episode-3")
        preview = service.preview(
            "owner",
            inspected["inspection_id"],
            "255358",
            "tv",
            season=2,
            episode=4,
        )

        self.assertEqual(preview["plans"][0]["action"], "move")
        self.assertEqual(preview["plans"][0]["conflict_decision"], "new")
        service.execute_preview("owner", preview["preview_id"])
        self.assertEqual(client.infos["episode-3"].parent_id, season)
        self.assertIn("S02E04", client.infos["episode-3"].name)
        self.assertIn("existing-2", client.infos)
        self.assertIn("existing-3", client.infos)

    def test_manual_season_zero_override_is_persisted_for_execute(self):
        service, store, client = self._build()
        inspected = service.inspect_file("owner", "episode-3")
        preview = service.preview(
            "owner",
            inspected["inspection_id"],
            "255358",
            "tv",
            season=0,
            episode=3,
        )

        self.assertIn("S00E03", preview["plans"][0]["new_name"])
        self.assertTrue(preview["plans"][0]["target_path"].endswith("/Specials"))
        record = store.get_preview("owner", preview["preview_id"])
        self.assertEqual((record.season_override, record.episode_override), (0, 3))

        service.execute_preview("owner", preview["preview_id"])
        self.assertIn("S00E03", client.infos["episode-3"].name)

class _RouteService:
    def __init__(self):
        self.auto_result = {
            "status": "requires_manual",
            "inspection_id": "inspection-1",
            "suggested_query": "钢铁侠",
            "candidates": [{"tmdb_id": "1726", "media_type": "movie"}],
        }

    def inspect(self, owner: str, directory_id: str) -> dict:
        return {
            "inspection_id": "inspection-1",
            "directory": {"id": directory_id, "name": "钢铁侠"},
            "media_type": "movie",
            "suggested_query": "钢铁侠",
            "counts": {"video": 1, "subtitle": 0, "metadata": 0},
            "archive_target": {"id": "archive", "name": "媒体库"},
            "rules_summary": {"rename_enabled": True},
        }

    def inspect_file(self, owner: str, file_id: str) -> dict:
        return {
            "inspection_id": "file-inspection-1",
            "directory": {"id": "source", "name": "女超人"},
            "media_type": "tv",
            "suggested_query": "女超人",
            "counts": {"video": 1, "subtitle": 1, "metadata": 0},
            "archive_target": {"id": "archive", "name": "媒体库"},
            "rules_summary": {"rename_enabled": True},
            "selected_file_id": file_id,
        }

    def search(self, *_args, **_kwargs) -> list[dict]:
        return [{"tmdb_id": "1726", "title": "钢铁侠", "media_type": "movie"}]

    def preview(self, *_args, **_kwargs) -> dict:
        return {"preview_id": "preview-1", "cloud_write": False, "plans": []}

    def auto_match(self, *_args, **_kwargs) -> dict:
        return dict(self.auto_result)

    def submit_preview(self, _owner: str, _preview_id: str, *, queue_if_busy: bool) -> dict:
        return {"ok": True, "task_id": "task-1", "message": "目录刮削已启动"}


class DirectoryScrapeApiTests(InitializedWebTestCase):
    def setUp(self):
        import app.routes.guangya_scrape_api as scrape_api

        self.service = _RouteService()
        self.submission = self.enterContext(patch.object(
            self.service, "submit_preview", wraps=self.service.submit_preview,
        ))
        self.service_patch = patch.object(
            scrape_api,
            "get_directory_scrape_service",
            return_value=self.service,
        )
        self.service_patch.start()
        self.client = TestClient(create_app(start_background=False))

    def tearDown(self):
        self.client.close()
        self.service_patch.stop()

    @staticmethod
    def _csrf(html: str) -> str:
        match = re.search(r'name="csrf_token" (?:content|value)="([^"]+)"', html)
        if not match:
            raise AssertionError("页面未输出 CSRF Token")
        return match.group(1)

    def _login(self) -> dict[str, str]:
        page = self.client.get("/login")
        username, password = web_credentials()
        response = self.client.post(
            "/login",
            data={
                "csrf_token": self._csrf(page.text),
                "username": username,
                "password": password,
            },
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 302)
        page = self.client.get("/guangya")
        return {"X-CSRF-Token": self._csrf(page.text)}

    def test_queued_scrape_keeps_approved_names_when_probe_cache_changes(self):
        from subprocess import CompletedProcess

        from app.modules import directory_scrape, media_probe, organize_tasks
        from app.repositories import media_probe as probe_cache
        from app.repositories.organize_operation_jobs import (
            FROZEN_DIRECTORY_SCRAPE_VERSION,
            claim_organize_operation_job,
            get_organize_operation_job,
        )
        from app.routes import guangya_scrape_api

        headers = self._login()
        endpoint = "/api/guangya/directory-scrape"
        for index, phase in enumerate(("stable", "before_restore", "before_write", "profile_replaced")):
            with self.subTest(phase=phase):
                source, archive, other = (_dir(f"{name}-{index}", title) for name, title in (
                    ("source", "钢铁侠"), ("archive", "媒体库"), ("other", "其他来源"),
                ))
                video = _file(f"video-{index}", "Iron.Man.2008.mkv", source.file_id, etag=f"content-{index}")
                copy = _file(f"copy-{index}", video.name, other.file_id, etag=video.etag)
                cloud = _MutableTreeClient(
                    {"0": [source, archive, other], source.file_id: [video], archive.file_id: [], other.file_id: [copy]},
                    {item.file_id: item for item in (source, archive, other, video, copy)},
                )
                download_url = Mock(side_effect=lambda file_id, **_: "https://fixture.invalid/video" if file_id == copy.file_id else "")
                rules = OrganizeRules(target_dir_id=archive.file_id, small_file_mb=0, clean_empty=True,
                                      link_strm=False, notify_enabled=False, emby_refresh=False)

                def new_service():
                    return directory_scrape.DirectoryScrapeService(
                        client=cast(GuangYaClient, cloud), scraper=cast(TMDBScraper, _DirectoryScrapeTMDB()),
                        store=directory_scrape.DirectoryScrapeStore(), rules_loader=lambda: rules,
                    )

                def warm_probe_cache():
                    ffprobe = CompletedProcess(["ffprobe"], 0, stdout=json.dumps({"streams": [{
                        "codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160,
                    }]}))
                    with patch.object(media_probe, "_run_ffprobe", return_value=ffprobe):
                        profile = media_probe.probe_media_profile(copy, cloud, enabled=True)
                    assert profile is not None
                    self.assertEqual(profile.resolution, "2160p")

                admission = organize_tasks.OrganizeTaskManager()
                service = new_service()
                self.addCleanup(service.close)
                with patch.object(cloud, "get_download_url", download_url, create=True), \
                        patch.object(organize_tasks, "get_organize_manager", return_value=admission), \
                        patch.object(guangya_scrape_api, "get_directory_scrape_service", return_value=service), \
                        patch.object(admission, "_ensure_operation_dispatcher"):
                    if phase == "profile_replaced":
                        warm_probe_cache()
                    inspected = self.client.post(endpoint + "/inspect", headers=headers,
                                                 json={"directory_id": source.file_id})
                    self.assertEqual(inspected.status_code, 200, inspected.text)
                    response = self.client.post(endpoint + "/preview", headers=headers, json={
                        "inspection_id": inspected.json()["inspection_id"], "tmdb_id": "1726", "media_type": "movie",
                    })
                    self.assertEqual(response.status_code, 200, response.text)
                    preview = response.json()
                    self.assertNotIn("probe_snapshot", preview)
                    plan, = preview["plans"]
                    approved_name = "钢铁侠.2008.2160p.H.265.mkv" if phase == "profile_replaced" else "钢铁侠.2008.mkv"
                    self.assertEqual(plan["new_name"], approved_name)
                    self.assertTrue(admission._lock.acquire(blocking=False))
                    try:
                        accepted = self.client.post(endpoint + "/run", headers=headers,
                                                    json={"mode": "manual", "preview_id": preview["preview_id"]})
                    finally:
                        admission._lock.release()
                    self.assertEqual(accepted.status_code, 202, accepted.text)
                    self.assertTrue(accepted.json()["queued"])
                    job_id = accepted.json()["task_id"]
                    job = assert_present(get_organize_operation_job(job_id))
                    self.assertEqual(job["status"], "pending")
                    stored = json.loads(job["payload_json"])
                    self.assertEqual(stored["version"], FROZEN_DIRECTORY_SCRAPE_VERSION)
                    self.assertEqual(len(stored["flow"]["probe_snapshot"]["profiles"]), int(phase == "profile_replaced"))
                    service.close()
                    if phase == "before_restore":
                        warm_probe_cache()
                    elif phase == "profile_replaced":
                        probe_cache.upsert_media_probe_cache(copy.file_id, copy.etag, copy.size,
                                                            '{"resolution":"720p","video_codec":"H.264"}')

                    cold = new_service()
                    self.addCleanup(cold.close)
                    worker = organize_tasks.OrganizeTaskManager()
                    execute_preview = cold.execute_preview

                    def execute_with_late_probe(*args, **kwargs):
                        warm_probe_cache()
                        return execute_preview(*args, **kwargs)

                    with patch.object(directory_scrape, "get_directory_scrape_service", return_value=cold), \
                            patch.object(organize_tasks, "get_organize_manager", return_value=worker), \
                            patch.object(worker, "_wake_download_tracker"), \
                            (patch.object(cold, "execute_preview", side_effect=execute_with_late_probe)
                             if phase == "before_write" else nullcontext()):
                        claimed = assert_present(claim_organize_operation_job(job_id))
                        self.assertTrue(worker._lock.acquire(blocking=False))
                        worker._run_durable_operation(dict(claimed))
                        receipt = self.client.get("/api/guangya/organize/status", params={"task_id": job_id})
                        self.assertEqual(receipt.status_code, 200, receipt.text)
                        status = receipt.json()

                    self.assertEqual(status["status"], "completed", status)
                    self.assertEqual(cloud.infos[video.file_id].name, approved_name)
                    self.assertEqual(cloud.deleted, [source.file_id])
                    self.assertEqual(cloud.infos[copy.file_id], copy)
                    source_lookups = [] if phase == "profile_replaced" else [video.file_id]
                    duplicate_lookups = [] if phase == "stable" else [copy.file_id]
                    self.assertEqual([call.args[0] for call in download_url.call_args_list], source_lookups + duplicate_lookups)

    def test_inspect_requires_login(self):
        response = self.client.post(
            "/api/guangya/directory-scrape/inspect",
            json={"directory_id": "source"},
        )
        self.assertEqual(response.status_code, 401)

    def test_inspect_requires_csrf_after_login(self):
        self._login()
        response = self.client.post(
            "/api/guangya/directory-scrape/inspect",
            json={"directory_id": "source"},
        )
        self.assertEqual(response.status_code, 403)

    def test_authenticated_inspect_returns_server_result(self):
        headers = self._login()
        response = self.client.post(
            "/api/guangya/directory-scrape/inspect",
            json={"directory_id": "source", "directory_name": "不可信名称"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["directory"]["name"], "钢铁侠")

    def test_manual_release_directory_archives_all_eight_episodes_after_skip(self):
        from app.modules import directory_scrape, organize_tasks
        from app.modules.organize_confirmations import skip_confirmation
        from app.repositories import organize_confirmations

        self.enterContext(isolated_test_database())
        headers = self._login()
        directory = (
            "【高清剧集网发布 www.DDHDTV.com】有人刚好提起我吗？"
            "[杜比视界版本][全8集][简繁英字幕].2160p.NF.WEB-DL.DDP.5.1.DV.H.265-BlackTV"
        )
        title = "有人刚好提起我吗？"
        episodes = []
        subtitles = (
            "Becomes.a.Nobody", "Receives.Some.Lines", "Rents.a.Room", "Uses.a.Stage.Name",
            "Goes.to.Kyoto", "Blows.His.Fuse.and.Goes.Viral", "Goes.Back.to.Square.One", "is.Reborn",
        )
        for episode, subtitle in enumerate(subtitles, 1):
            name = (
                f"Did.Someone.Happen.to.Mention.Me.S01E{episode:02}.Act.{episode}.A.Renowned.Actor.{subtitle}"
                ".2160p.NF.WEB-DL.DDP.5.1.DV.H.265-BlackTV.mkv"
            )
            episodes.append(_file(f"episode-{episode}", name, "source"))
        old_logs = [
            db.add_organize_log(
                "guangya", f"/{directory}/{video.name}", "", video.file_id, "manual",
                source_dir_id="source", original_parent_id=video.parent_id, original_name=video.name,
                current_parent_id=video.parent_id, current_name=video.name,
            )
            for video in episodes
        ]
        for video in episodes:
            organize_confirmations.create_organize_confirmation(
                token=video.file_id, fingerprint=video.file_id, chat_id="", source_name=directory,
                directory_path=f"/{directory}", expires_at="2099-01-01 00:00:00",
                payload={
                    "source_dir_id": "source", "allow_skip_terminal": True, "_notification_suppressed": True,
                    "files": [{"file_id": video.file_id, "name": video.name, "parent_id": video.parent_id,
                               "size": video.size, "etag": video.etag}],
                },
            )
            self.assertTrue(skip_confirmation(video.file_id, chat_id="")["skipped"])
        cloud = _MutableTreeClient(
            {"source": episodes, "archive": []},
            {"source": _dir("source", directory), "archive": _dir("archive", "媒体库"),
             **{video.file_id: video for video in episodes}},
        )
        detail = {
            "id": 300527, "name": title, "original_name": "Did Someone Happen to Mention Me",
            "first_air_date": "2026-01-01", "seasons": [{"season_number": 1, "episode_count": 8}],
        }
        tmdb = Mock(spec=TMDBClient, api_key="test", config_error="")
        tmdb.search.return_value = [detail]
        tmdb.get.return_value = detail
        scraper = TMDBScraper(tmdb)
        self.addCleanup(scraper.close)
        service = directory_scrape.DirectoryScrapeService(
            client=cast(GuangYaClient, cloud), scraper=scraper,
            store=directory_scrape.DirectoryScrapeStore(),
            rules_loader=lambda: OrganizeRules(
                target_dir_id="archive", clean_empty=False, media_info_enabled=False,
                media_probe_enabled=False, link_strm=False, notify_enabled=False, emby_refresh=False,
            ),
        )
        self.addCleanup(service.close)
        self.enterContext(patch(
            "app.routes.guangya_scrape_api.get_directory_scrape_service", return_value=service,
        ))
        endpoint = "/api/guangya/directory-scrape"
        response = self.client.post(f"{endpoint}/inspect", headers=headers, json={"directory_id": "source"})
        self.assertEqual(response.status_code, 200, response.text)
        inspected = response.json()
        self.assertEqual(
            (inspected["suggested_query"], inspected["media_type"], inspected["season"]), (title, "tv", 1),
        )
        positions = [(1, episode) for episode in range(1, 9)]
        self.assertEqual(sorted((item["season"], item["episode"]) for item in inspected["videos"]), positions)
        self.assertEqual(inspected["pending_videos"], [])

        selection = {"inspection_id": inspected["inspection_id"], "media_type": "tv"}
        response = self.client.post(
            f"{endpoint}/search", headers=headers, json={**selection, "query": inspected["suggested_query"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        [candidate] = response.json()["candidates"]
        tmdb.search.assert_called_once_with(title, "", "tv")
        self.assertEqual(candidate["tmdb_id"], "300527")
        response = self.client.post(
            f"{endpoint}/preview", headers=headers, json={**selection, "tmdb_id": candidate["tmdb_id"]},
        )
        self.assertEqual(response.status_code, 200, response.text)
        preview = response.json()
        self.assertFalse(preview["cloud_write"])
        self.assertEqual(preview["match"]["tmdb_id"], "300527")
        self.assertEqual(sorted((plan["season"], plan["episode"]) for plan in preview["plans"]), positions)
        self.assertEqual(cloud.list_dir("source"), episodes)
        self.assertEqual(cloud.list_dir("archive"), [])

        other_series = [_file(f"other-{i}", f"Severance.S01E{i:02}.2160p.mkv", "source") for i in (1, 2)]
        with patch.dict(cloud.tree, source=episodes + other_series), patch.dict(
            cloud.infos, {video.file_id: video for video in other_series},
        ):
            mixed = self.client.post(f"{endpoint}/inspect", headers=headers, json={"directory_id": "source"})
            single = self.client.post(f"{endpoint}/inspect", headers=headers, json={"file_id": episodes[0].file_id})
        self.assertEqual(mixed.status_code, 400, mixed.text)
        self.assertEqual(mixed.json()["error"], "目录包含多个不同媒体，请选择单个视频或进入对应的子目录刮削")
        self.assertEqual(single.status_code, 200, single.text)
        self.assertEqual([item["file_id"] for item in single.json()["videos"]], [episodes[0].file_id])

        manager = Mock()
        manager.task_result.return_value = None
        manager.start_durable_operation.return_value = {"ok": True, "task_id": preview["preview_id"]}
        with patch.object(organize_tasks, "get_organize_manager", return_value=manager):
            accepted = self.client.post(
                f"{endpoint}/run", headers=headers, json={"mode": "manual", "preview_id": preview["preview_id"]},
            )
        self.assertEqual(accepted.status_code, 202, accepted.text)
        with patch.object(directory_scrape, "get_directory_scrape_service", return_value=service):
            result = directory_scrape.execute_durable_directory_scrape_job(
                manager.start_durable_operation.call_args.kwargs["payload"],
            )
        self.assertEqual((result["stats"]["moved"], result["stats"]["failed"]), (8, 0))
        self.assertEqual(len(result["log_ids"]), 8)
        self.assertEqual(cloud.list_dir("source"), [])
        for plan in preview["plans"]:
            archived = cloud.infos[plan["file_id"]]
            self.assertEqual(archived.name, plan["new_name"])
            self.assertIn(f"S01E{plan['episode']:02}", archived.name)
            season = cloud.infos[archived.parent_id]
            self.assertEqual(season.name, "Season 1")
            self.assertTrue(cloud.infos[season.parent_id].name.endswith(" {tmdb-300527}"))
        for video in episodes:
            old_confirmation = assert_present(organize_confirmations.get_organize_confirmation(video.file_id))
            self.assertEqual(old_confirmation["status"], "cancelled")
            self.assertEqual(json.loads(old_confirmation["result_json"])["resolution"], "skipped")
        self.assertEqual([assert_present(db.get_organize_log(log_id))["status"] for log_id in old_logs], ["skipped"] * 8)

    def test_inspect_file_routes_to_file_scope(self):
        headers = self._login()
        with patch.object(
            self.service,
            "inspect_file",
            wraps=self.service.inspect_file,
        ) as inspect_file:
            response = self.client.post(
                "/api/guangya/directory-scrape/inspect",
                json={"file_id": "supergirl"},
                headers=headers,
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["selected_file_id"], "supergirl")
        owner, file_id = inspect_file.call_args.args
        self.assertTrue(owner)
        self.assertEqual(file_id, "supergirl")

    def test_preview_validates_and_forwards_episode_overrides(self):
        headers = self._login()
        with patch.object(self.service, "preview", wraps=self.service.preview) as preview:
            valid = self.client.post(
                "/api/guangya/directory-scrape/preview",
                json={
                    "inspection_id": "file-inspection-1",
                    "tmdb_id": "255358",
                    "media_type": "tv",
                    "season": 0,
                    "episode": 3,
                },
                headers=headers,
            )
        self.assertEqual(valid.status_code, 200, valid.text)
        self.assertEqual(preview.call_args.kwargs, {"season": 0, "episode": 3})

        invalid_payloads = (
            {"season": -1, "episode": 3},
            {"season": 100, "episode": 3},
            {"season": 1, "episode": 0},
            {"season": 1, "episode": 1000},
            {"season": True, "episode": 3},
            {"season": 1, "episode": "3"},
        )
        for values in invalid_payloads:
            with self.subTest(values=values):
                response = self.client.post(
                    "/api/guangya/directory-scrape/preview",
                    json={
                        "inspection_id": "file-inspection-1",
                        "tmdb_id": "255358",
                        "media_type": "tv",
                        **values,
                    },
                    headers=headers,
                )
                self.assertEqual(response.status_code, 400, response.text)

    def test_inspect_requires_exactly_one_scope_key_by_presence(self):
        headers = self._login()
        payloads = (
            {},
            {"directory_id": "source", "file_id": "supergirl"},
            {"directory_id": "source", "file_id": "   "},
            {"directory_id": "   ", "file_id": "supergirl"},
            {"directory_id": "source", "file_id": None},
            {"directory_id": None, "file_id": "supergirl"},
        )
        for payload in payloads:
            with self.subTest(payload=payload):
                response = self.client.post(
                    "/api/guangya/directory-scrape/inspect",
                    json=payload,
                    headers=headers,
                )
                self.assertEqual(response.status_code, 400, response.text)

    def test_inspect_rejects_blank_single_scope_id(self):
        headers = self._login()
        for payload in ({"directory_id": "   "}, {"file_id": "\t"}):
            with self.subTest(payload=payload):
                response = self.client.post(
                    "/api/guangya/directory-scrape/inspect",
                    json=payload,
                    headers=headers,
                )
                self.assertEqual(response.status_code, 400, response.text)

    def test_inspect_rejects_non_string_single_scope_id(self):
        headers = self._login()
        for field in ("directory_id", "file_id"):
            for value in (True, ["source"], {"id": "source"}):
                with self.subTest(field=field, value=value):
                    response = self.client.post(
                        "/api/guangya/directory-scrape/inspect",
                        json={field: value},
                        headers=headers,
                    )
                    self.assertEqual(response.status_code, 400, response.text)

    def test_manual_run_starts_shared_organize_operation(self):
        headers = self._login()
        response = self.client.post(
            "/api/guangya/directory-scrape/run",
            json={"mode": "manual", "preview_id": "preview-1"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()["task_id"], "task-1")
        self.submission.assert_called_once_with(headers["X-CSRF-Token"], "preview-1", queue_if_busy=True)

    def test_auto_low_confidence_returns_manual_payload_without_task(self):
        headers = self._login()
        response = self.client.post(
            "/api/guangya/directory-scrape/run",
            json={"mode": "auto", "inspection_id": "inspection-1"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "requires_manual")
        self.assertEqual(response.json()["suggested_query"], "钢铁侠")
        self.submission.assert_not_called()

    def test_existing_organize_task_returns_conflict(self):
        self.submission.return_value = {
            "ok": False,
            "error": "网盘整理任务正在运行",
        }
        headers = self._login()
        response = self.client.post(
            "/api/guangya/directory-scrape/run",
            json={"mode": "manual", "preview_id": "preview-1"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn("正在运行", response.json()["error"])


class DirectoryScrapeSecretBoundaryTests(IsolatedDatabaseTestCase):
    SECRET = "opaque-provider-secret"

    def test_runtime_provider_errors_are_opaque_for_inspect_preview_and_run_http_and_logs(self):
        import app.routes.guangya_scrape_api as scrape_api

        service = _RouteService()
        with patch.object(
            scrape_api, "get_directory_scrape_service", return_value=service
        ), TestClient(create_app(start_background=False)) as client:
            page = client.get("/login")
            csrf = DirectoryScrapeApiTests._csrf(page.text)
            username, password = web_credentials()
            login = client.post(
                "/login",
                data={
                    "csrf_token": csrf,
                    "username": username,
                    "password": password,
                },
                follow_redirects=False,
            )
            self.assertEqual(login.status_code, 302)
            page = client.get("/guangya")
            headers = {"X-CSRF-Token": DirectoryScrapeApiTests._csrf(page.text)}

            cases = (
                ("inspect", "/api/guangya/directory-scrape/inspect", {"directory_id": "source"}),
                ("preview", "/api/guangya/directory-scrape/preview", {
                    "inspection_id": "inspection-1", "tmdb_id": "1", "media_type": "movie",
                }),
                ("submit_preview", "/api/guangya/directory-scrape/run", {
                    "mode": "manual", "preview_id": "preview-1",
                }),
            )
            for method_name, endpoint, payload in cases:
                with self.subTest(endpoint=endpoint), patch.object(
                    service, method_name, side_effect=RuntimeError(self.SECRET)
                ), self.assertLogs("app.routes.guangya_scrape_api", level="ERROR") as captured:
                    response = client.post(endpoint, json=payload, headers=headers)

                serialized = response.text + "\n" + "\n".join(captured.output)
                self.assertNotIn(self.SECRET, serialized)
                self.assertEqual(response.status_code, 500, response.text)
                self.assertEqual(response.json()["error"], "目录刮削请求失败")
                self.assertIn("RuntimeError", serialized)

    def test_preview_http_target_scan_failure_is_safe_and_fail_closed(self):
        import app.routes.guangya_scrape_api as scrape_api
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        video = _file("video", "Iron.Man.2008.mkv", "source")

        class TargetScanFailureClient(_TreeClient):
            def __init__(self):
                super().__init__(
                    {"source": [video], "archive": []},
                    {
                        "source": _dir("source", "钢铁侠"),
                        "archive": _dir("archive", "媒体库"),
                        "video": video,
                    },
                )
                self.archive_reads = 0

            def list_dir(self, directory_id):
                if directory_id == "archive":
                    self.archive_reads += 1
                    if self.archive_reads == 1:
                        raise RuntimeError(DirectoryScrapeSecretBoundaryTests.SECRET)
                return super().list_dir(directory_id)

        client = TargetScanFailureClient()
        rules = OrganizeRules(
            target_dir_id="archive", small_file_mb=0, region_split=False,
            year_split=False, clean_empty=False, link_strm=False,
            notify_enabled=False,
        )
        store = DirectoryScrapeStore()
        service = DirectoryScrapeService(
            client=cast(GuangYaClient, client), scraper=cast(TMDBScraper, _DirectoryScrapeTMDB()),
            store=store, rules_loader=lambda: rules,
        )
        inspection = service.inspect("placeholder", "source")
        inspection_id = inspection["inspection_id"]
        record = store._inspections.pop(inspection_id)

        class OwnerBindingService:
            def preview(self, owner, incoming_inspection_id, tmdb_id, media_type):
                record.owner = owner
                store._inspections[incoming_inspection_id] = record
                return service.preview(owner, incoming_inspection_id, tmdb_id, media_type)

        with patch.object(
            scrape_api, "get_directory_scrape_service", return_value=OwnerBindingService()
        ), TestClient(create_app(start_background=False)) as api_client:
            page = api_client.get("/login")
            username, password = web_credentials()
            login = api_client.post(
                "/login",
                data={
                    "csrf_token": DirectoryScrapeApiTests._csrf(page.text),
                    "username": username, "password": password,
                },
                follow_redirects=False,
            )
            self.assertEqual(login.status_code, 302)
            page = api_client.get("/guangya")
            headers = {"X-CSRF-Token": DirectoryScrapeApiTests._csrf(page.text)}
            with self.assertLogs("app.modules.organize", level="ERROR") as captured:
                response = api_client.post(
                    "/api/guangya/directory-scrape/preview",
                    json={
                        "inspection_id": inspection_id,
                        "tmdb_id": "1726", "media_type": "movie",
                    },
                    headers=headers,
                )

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        serialized = response.text + "\n" + "\n".join(captured.output)
        self.assertNotIn(self.SECRET, serialized)
        self.assertTrue(payload["plans"])
        self.assertTrue(all(plan["action"] == "conflict" for plan in payload["plans"]))
        self.assertTrue(all(
            plan["note"] == "目标版本扫描失败，禁止替换"
            for plan in payload["plans"]
        ))
        self.assertIn("RuntimeError", serialized)

    def test_inspect_no_supported_video_returns_safe_http_400(self):
        import app.routes.guangya_scrape_api as scrape_api
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        service = DirectoryScrapeService(
            client=cast(GuangYaClient, _TreeClient(
                {"source": [_file("note", "README.txt", "source")], "archive": []},
                {"source": _dir("source", "空目录"), "archive": _dir("archive", "媒体库")},
            )),
            scraper=cast(TMDBScraper, _DirectoryScrapeTMDB()),
            store=DirectoryScrapeStore(),
            rules_loader=lambda: OrganizeRules(target_dir_id="archive", small_file_mb=0),
        )
        with patch.object(
            scrape_api, "get_directory_scrape_service", return_value=service
        ), TestClient(create_app(start_background=False)) as api_client:
            page = api_client.get("/login")
            username, password = web_credentials()
            login = api_client.post(
                "/login",
                data={
                    "csrf_token": DirectoryScrapeApiTests._csrf(page.text),
                    "username": username, "password": password,
                },
                follow_redirects=False,
            )
            self.assertEqual(login.status_code, 302)
            page = api_client.get("/guangya")
            response = api_client.post(
                "/api/guangya/directory-scrape/inspect",
                json={"directory_id": "source"},
                headers={"X-CSRF-Token": DirectoryScrapeApiTests._csrf(page.text)},
            )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["error"], "所选目录中没有支持的视频文件")

    def test_explicit_directory_scrape_conflict_remains_user_visible(self):
        import app.modules.directory_scrape as directory_scrape
        import app.routes.guangya_scrape_api as scrape_api

        conflict_type = getattr(directory_scrape, "DirectoryScrapeConflictError", None)
        assert (conflict_type) is not None
        response = scrape_api._error(conflict_type("目录内容已变化，请重新检查"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            json.loads(bytes(response.body))["error"],
            "目录内容已变化，请重新检查",
        )

    def test_organizer_scan_errors_and_complete_scan_exception_hide_provider_text(self):
        from app.modules.organize import Organizer

        client = Mock()
        client.list_dir.side_effect = RuntimeError(self.SECRET)
        organizer = Organizer(client=client, scraper=Mock())
        rules = OrganizeRules(target_dir_id="archive", notify_enabled=False)

        with self.assertLogs("app.modules.organize", level="ERROR") as captured:
            _plans, stats = organizer.organize("source", rules, dry_run=True)
        serialized = json.dumps(stats, ensure_ascii=False) + "\n" + "\n".join(captured.output)
        self.assertNotIn(self.SECRET, serialized)
        self.assertEqual(stats["scan_errors"], ["source: 目录读取失败"])
        self.assertIn("RuntimeError", serialized)

        with self.assertLogs("app.modules.organize", level="ERROR") as captured:
            with self.assertRaises(RuntimeError) as raised:
                organizer.organize(
                    "source", rules, dry_run=False, require_complete_scan=True
                )
        serialized = str(raised.exception) + "\n" + "\n".join(captured.output)
        self.assertNotIn(self.SECRET, serialized)
        self.assertEqual(
            str(raised.exception),
            "目录扫描不完整，已在首次云盘写入前终止，请稍后重试",
        )

    def test_preview_reuses_inspection_without_second_provider_scan(self):
        from app.modules.directory_media import DirectoryInspection
        from app.modules.directory_scrape import (
            DirectoryScrapeService,
            DirectoryScrapeStore,
        )

        client = Mock()
        client.list_dir.side_effect = RuntimeError(self.SECRET)
        client.file_info.return_value = _dir("archive", "媒体库")
        scraper = Mock()
        scraper.match_from_tmdb.return_value = MatchResult(
            tmdb_id="1", title="测试电影", year="2026", media_type="movie"
        )
        scraper.get_detail_with_credits.return_value = {
            "id": 1, "title": "测试电影", "release_date": "2026-01-01"
        }
        rules = OrganizeRules(
            target_dir_id="archive",
            small_file_mb=0,
            clean_empty=False,
            link_strm=False,
            notify_enabled=False,
            nsfw_metatube_token=self.SECRET,
        )
        inspection = DirectoryInspection(
            directory_id="source",
            directory_name="测试目录",
            media_type="movie",
            suggested_query="测试电影",
            videos=(),
            companions=(),
            counts={"video": 0, "subtitle": 0, "metadata": 0},
            mixed=False,
            fingerprint="stable",
        )
        store = DirectoryScrapeStore()
        inspection_id = store.put_inspection(
            "owner", inspection, rules, scope_type="directory", scope_id="source"
        )
        service = DirectoryScrapeService(
            client=client,
            scraper=scraper,
            store=store,
            rules_loader=lambda: rules,
        )

        with patch.object(service, "_inspect_scope", return_value=inspection):
            preview = service.preview("owner", inspection_id, "1", "movie")

        serialized = json.dumps(preview, ensure_ascii=False)
        self.assertNotIn(self.SECRET, serialized)
        self.assertNotIn("nsfw_metatube_token", preview["rules"])
        self.assertEqual(preview["stats"]["scan_errors"], [])
        client.list_dir.assert_not_called()

    def test_execute_task_status_and_logs_hide_unexpected_callback_error(self):
        from app.modules.organize_tasks import OrganizeTaskManager

        manager = OrganizeTaskManager()
        with self.assertLogs("app.modules.organize_tasks", level="ERROR") as captured:
            started = manager.start_operation(
                "目录刮削",
                "测试目录",
                lambda: (_ for _ in ()).throw(RuntimeError(self.SECRET)),
            )
            self.assertTrue(started["ok"])
            deadline = time.monotonic() + 2
            status = manager.task_status()
            while status["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.01)
                status = manager.task_status()

        serialized = json.dumps(status, ensure_ascii=False) + "\n" + "\n".join(captured.output)
        self.assertEqual(status["status"], "failed")
        self.assertNotIn(self.SECRET, serialized)
        self.assertEqual(status["error"], "目录刮削失败，请稍后重试")
        self.assertNotIn("result", status)
        self.assertIn("RuntimeError", serialized)


if __name__ == "__main__":
    unittest.main()


class OrganizeScanSampleTests(unittest.TestCase):
    def test_release_promo_requires_complete_identical_markers_and_bounded_size(self):
        from app.modules.organize_scan import is_release_promo_file

        short = "【更多高品质资源请访问 www.Butailing.com】"
        full = "【更多无水印高品质资源请访问 cdn.release-example.org】"
        one_mib = 1024 * 1024
        for name, size, expected in (
            (short + ".doc", 1, True),
            (full + ".mkv", one_mib, True),
            (full + full + ".MP4", one_mib, True),
            (full + ".mp4", 0, False),
            (full + ".mp4", -1, False),
            (full + ".mkv", one_mib + 1, False),
            ("Film.S01E01." + full + ".mkv", 1, False),
            (full + ".1080p.mkv", 1, False),
            (full + short + ".doc", 1, False),
            (full + full.replace(".org", ".net") + ".mp4", 1, False),
            (short * 3 + ".mp4", 1, False),
            (short + ".nfo", 1, False),
            (short + ".mp4.bak", 1, False),
            (short.replace("www.Butailing.com", "www..com") + ".mkv", 1, False),
            (short.replace("www.Butailing.com", ("a" * 63 + ".") * 4 + "org") + ".mkv", 1, False),
            (short.replace("www.Butailing.com", "www.example.org/path") + ".mkv", 1, False),
        ):
            with self.subTest(name=name, size=size):
                self.assertEqual(is_release_promo_file(_file("f", name, "source", size=size)), expected)
        self.assertFalse(is_release_promo_file(replace(_dir("d", short + ".doc"), size=1)))

    def test_clean_empty_filters_only_promo_candidates_and_keeps_source_evidence(self):
        from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
        from app.modules.organize import Organizer
        from app.modules.organize_models import OrganizeContext
        from app.modules.organize_scan import OrganizerScanner, ScanRestriction

        marker = "【更多无水印高品质资源请访问 www.Butailing.com】"
        video = _file("movie", "Film." + marker + ".mkv", "source", size=512)
        advert = _file("advert", marker + ".mp4", "source", size=512)
        document = _file("doc", marker * 2 + ".doc", "source", size=1)
        note = _file("note", "Film.nfo", "source", size=1)
        sibling = _file("other", "Other.mkv", "source", size=512)
        members = [video, advert, document, note, sibling]
        client = _TreeClient({"source": members}, {"source": _dir("source", "Downloads")})
        scanner = OrganizerScanner(client, traversal_limits=(64, 100, 1000), append_reason=Organizer._append_reason)
        ordinary = OrganizeContext(source_dir_id="source", source_name="Downloads")

        def scan(context, *, clean_empty=True, restriction=None):
            return scanner.scan(
                context, OrganizeRules(small_file_mb=0, clean_empty=clean_empty), Organizer._initial_stats(),
                video_exts={"mkv", "mp4"}, metadata_exts={"doc", "nfo"}, restriction=restriction,
            )

        for enabled, videos, companions in (
            (True, [video, sibling], [note]),
            (False, [video, advert, sibling], [document, note]),
        ):
            with self.subTest(clean_empty=enabled):
                result = scan(ordinary, clean_empty=enabled)
                self.assertEqual([row.file for row in result.scanned_videos], videos)
                self.assertEqual(result.video_files_by_path[""], videos)
                self.assertEqual(result.companion_files[""], companions)

        snapshots = {item.file_id: replace(item) for item in (video, advert, document, note)}
        frozen = replace(ordinary, source_member_ids=frozenset(snapshots), source_snapshots=snapshots)
        restricted = ScanRestriction("source", files_only=True, file_ids=frozenset({"movie", "advert"}))
        group = scan(ordinary, restriction=restricted)
        self.assertEqual([row.file for row in group.scanned_videos], [video])
        self.assertEqual(group.video_files_by_path[""], [video])
        self.assertEqual(group.companion_files[""], [note])
        for label, context, restriction in (
            ("members", replace(frozen, source_snapshots=None), None),
            ("snapshots", replace(frozen, source_member_ids=None), restricted),
            ("empty snapshots", replace(ordinary, source_snapshots={}), restricted),
            ("both", frozen, restricted),
        ):
            with self.subTest(frozen_by=label):
                result = scan(context, restriction=restriction)
                self.assertEqual([row.file for row in result.scanned_videos], [video, advert])
                self.assertEqual(result.video_files_by_path[""], [video, advert])
                self.assertEqual(result.companion_files[""], [document, note])
                if context.source_snapshots is not None:
                    raw = members if context.source_member_ids is None else list(snapshots.values())
                    self.assertEqual(list(result.source_entries["source"]), raw)
        self.assertEqual(client.list_dir("source"), [video, advert, document, note, sibling])
        client.tree["source"] = [video, replace(advert, etag="changed"), document, note, sibling]
        with self.assertRaises(DirectoryScrapeConflictError):
            scan(frozen, restriction=restricted)

    def test_sample_names_and_sample_directories_do_not_pass_size_threshold(self):
        from app.modules.organize_models import OrganizeContext
        from app.modules.organize_scan import OrganizerScanner

        sample_size = 316_410_000
        source_items = [
            _file("sample-file", "Sample.mkv", "source", size=sample_size),
            _file(
                "samples-title", "Corps Samples (2021).mkv", "source",
                size=sample_size,
            ),
            _dir("sample-dir", "Sample", "source"),
            _dir("samples-title-dir", "Corps Samples (2021)", "source"),
        ]
        sample_dir_video = _file(
            "sample-dir-video", "Blue.Streak.1999.mkv", "sample-dir",
            size=sample_size,
        )
        movie_dir_video = _file(
            "movie-dir-video", "Blue.Streak.1999.mkv", "samples-title-dir",
            size=sample_size,
        )
        tree = {
            "source": source_items,
            "sample-dir": [sample_dir_video],
            "samples-title-dir": [movie_dir_video],
        }
        infos = {
            "source": _dir("source", "Downloads"),
            "sample-dir": source_items[2],
            "samples-title-dir": source_items[3],
        }
        client = _TreeClient(tree, infos)
        context = OrganizeContext(
            source_dir_id="source", source_name="Downloads",
        )
        stats = {
            "scan_file_info_calls": 0,
            "scan_list_dir_calls": 0,
            "scan_errors": [],
            "scan_complete": True,
            "total": 0,
            "skipped": 0,
        }
        scanner = OrganizerScanner(
            client,
            traversal_limits=(64, 100, 1_000),
            append_reason=lambda values, key, reason: values.setdefault(key, []).append(reason),
        )

        result = scanner.scan(
            context,
            OrganizeRules(small_file_mb=300),
            stats,
            video_exts={"mkv"},
            metadata_exts=set(),
        )

        self.assertEqual(
            {item.file.file_id for item in result.scanned_videos},
            {"samples-title", "movie-dir-video"},
        )
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["skipped"], 2)

    def test_internal_group_file_ids_do_not_bypass_sample_filter(self):
        from app.modules.organize import Organizer
        from app.modules.organize_groups import enumerate_group_tasks
        from app.modules.organize_models import OrganizeContext
        from app.modules.organize_scan import OrganizerScanner

        sample = _file("sample-file", "Sample.mkv", "source", size=316_410_000)
        tree = {"source": [sample]}
        client = _TreeClient(tree, {"source": _dir("source", "Downloads")})
        stats = {
            "scan_file_info_calls": 0,
            "scan_list_dir_calls": 0,
            "scan_errors": [],
            "scan_complete": True,
            "total": 0,
            "skipped": 0,
        }
        scanner = OrganizerScanner(
            client,
            traversal_limits=(64, 100, 1_000),
            append_reason=lambda values, key, reason: values.setdefault(key, []).append(reason),
        )

        result = scanner.scan(
            OrganizeContext(source_dir_id="source", source_name="Downloads"),
            OrganizeRules(small_file_mb=300),
            stats,
            video_exts={"mkv"},
            metadata_exts=set(),
            restriction=Organizer._group_restriction(enumerate_group_tasks(
                client, source_dir_id="source", source_name="Downloads", video_exts={"mkv"},
            ).tasks[0]),
        )

        self.assertEqual(result.scanned_videos, [])
        self.assertEqual(stats["total"], 0)
        self.assertEqual(stats["skipped"], 1)


class StagingRecognitionOrganizeTests(IsolatedDatabaseTestCase):
    def test_ambiguous_remake_stays_in_staging_without_cloud_writes(self):
        from app.modules.organize import Organizer
        from tests.test_recognition_pipeline import _DeterministicClient

        filename = "[ANi] 魔法騎士雷阿斯 - 02 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"
        source_name = (
            "MF-368-[ANi] Majikku Naito Reiāsu _ 魔法骑士雷阿斯 - 02 "
            "[1080P][Baha][WEB-DL][AAC AVC][CHT][MP4]"
        )
        candidates = [
            {"id": media_id, "name": title, "original_name": "魔法騎士レイアース",
             "first_air_date": year + "-10-01", "media_type": "tv",
             "aliases": ["Majikku Naito Reiāsu", "魔法骑士雷阿斯", "魔法騎士雷阿斯"]}
            for media_id, title, year in (
                (34158, "魔法骑士", "1994"), (303272, "魔法骑士雷阿斯", "2026"),
            )
        ]
        scraper = TMDBScraper(client=cast(TMDBClient, _DeterministicClient(candidates)))
        self.addCleanup(scraper.close)
        video = _file("episode-2", filename, "source")
        cloud = _MutableTreeClient(
            {"source": [video], "archive": []},
            {"source": _dir("source", source_name),
             "archive": _dir("archive", "媒体库"), video.file_id: video},
        )
        organizer = Organizer(client=cast(GuangYaClient, cloud), scraper=scraper)
        self.addCleanup(organizer.close)
        with (
            patch.object(cloud, "create_dir", wraps=cloud.create_dir) as create,
            patch.object(cloud, "move", wraps=cloud.move) as move,
            patch.object(cloud, "rename", wraps=cloud.rename) as rename,
            patch.object(cloud, "delete", wraps=cloud.delete) as delete,
        ):
            _plans, stats = organizer.organize(
                "source", OrganizeRules(
                    target_dir_id="archive", small_file_mb=0, media_info_enabled=False,
                    clean_empty=False, link_strm=False, notify_enabled=False, library_notify=False,
                ), dry_run=False, automatic=True, post_actions=False,
            )
        self.assertEqual(stats["need_confirm"], 1)
        self.assertEqual(stats["moved"], 0)
        for operation in (create, move, rename, delete):
            operation.assert_not_called()
        self.assertEqual(cloud.infos[video.file_id].name, filename)
        self.assertEqual(cloud.infos[video.file_id].parent_id, "source")
        self.assertEqual(cloud.tree["archive"], [])
