"""真实目录解析、归档计划和回执的身份与季集回归。"""

from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from typing import cast

import pytest

from app import database as db
from app.clients.guangya import GuangYaClient
from app.clients.tmdb import TMDBClient
from app.modules.directory_scrape import (
    DirectoryScrapeService,
    DirectoryScrapeStore,
    _restore_directory_scrape_preview,
)
from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
from app.modules.local_media_service import LocalMediaService, LocalMediaServiceError
from app.modules.organize import Organizer, OrganizeRules
from app.modules.scraper import TMDBScraper
from app.repositories import local_media as local_repo
from app.repositories.organize_operation_jobs import FROZEN_DIRECTORY_SCRAPE_VERSION
from tests.support import isolated_test_database
from tests.test_guangya_directory_scrape import _dir, _file, _MutableTreeClient


def _show(identifier, title, year, *, seasons=(1, 2), genres=(16,), count=24, aliases=()):
    return {
        "id": identifier,
        "name": title,
        "original_name": title,
        "media_type": "tv",
        "first_air_date": f"{year}-01-01",
        "genre_ids": list(genres),
        "genres": [{"id": genre} for genre in genres],
        "origin_country": ["CN"],
        "alternative_titles": {"results": [{"title": value} for value in aliases]},
        "seasons": [
            {"season_number": season, "name": f"Season {season}", "episode_count": count,
             "air_date": f"{year + max(0, season - 1)}-01-01"}
            for season in seasons
        ],
    }


WESTWARD = _show(83031, "西行纪", 2018, seasons=(0, 1, 2), aliases=("The Westward",))
SCISSORS = _show(79141, "刺客伍六七", 2018, seasons=(0, 1, 2))
JADE = _show(206484, "诛仙", 2022)
NIGHT_LIVE = _show(83612, "将夜", 2018, seasons=(1,), genres=(18,), count=60, aliases=("Ever Night",))
NIGHT_ANIME = _show(282136, "将夜", 2026, seasons=(1,), count=20, aliases=("Ever Night",))
SLIME = _show(82684, "关于我转生变成史莱姆这档事", 2018)


class _OfflineTMDB:
    api_key = "offline"
    config_error = ""
    base_url = "https://tmdb.invalid/3"

    def __init__(self, *shows):
        self.shows = {str(show["id"]): show for show in shows}

    def get(self, path, params=None):
        _, media_type, identifier = path.split("/")
        return self.detail(identifier, media_type)

    def detail(self, identifier, media_type):
        return deepcopy(self.shows.get(str(identifier), {})) if media_type == "tv" else {}

    detail_with_alternative_titles = detail

    def search(self, title, year, media_type):
        if media_type != "tv":
            return []
        return [
            deepcopy(show) for show in self.shows.values()
            if (not year or show["first_air_date"].startswith(year))
            and title.casefold() in {
                show["name"].casefold(),
                *(entry["title"].casefold() for entry in show["alternative_titles"]["results"]),
            }
        ]


def _scraper(*shows):
    return TMDBScraper(client=cast(TMDBClient, _OfflineTMDB(*shows)))


@pytest.fixture(autouse=True)
def _database():
    with isolated_test_database("directory-identity.db"):
        yield


@pytest.fixture
def _rules():
    return OrganizeRules(
        target_dir_id="archive", region_split=False, year_split=False, small_file_mb=0,
        clean_empty=False, link_strm=False, emby_refresh=False, notify_enabled=False,
        keep_multi_versions=True, recycle_duplicates_enabled=False, conflict_strategy=1,
    )


def _local_source(tmp_path, filenames):
    incoming, archive = tmp_path / "Incoming", tmp_path / "Library"
    incoming.mkdir()
    archive.mkdir()
    paths = []
    for index, name in enumerate(filenames):
        path = incoming / "Selection" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"video {index}".encode())
        paths.append(path)
    source_id = local_repo.create_local_media_source("offline", "", "", str(incoming), enabled=0)
    local_repo.upsert_local_library_target(source_id, "default", str(archive))
    return source_id, incoming / "Selection", archive, paths


@pytest.mark.parametrize("filenames", [
    ("西行纪/Specials/西行纪.S00E01.{tmdb-83031}.mkv",
     "斗罗大陆/Specials/斗罗大陆.S00E02.{tmdb-8888}.mkv"),
    ("西行纪/Specials/片场花絮.S00E01.mkv", "斗罗大陆/Specials/特别访谈.S00E02.mkv"),
    ("西行纪/Season 1/西行纪.S01E01.mkv", "斗罗大陆/Specials/斗罗大陆.S00E01.mkv"),
    ("潮汐档案.S01E01.{tmdb-83031}.mkv", "潮汐档案.S01E02.{tmdb-8888}.mkv"),
    ("西行纪.2018.S01E01.{tmdb-83031}.mkv", "西行纪.2019.S01E02.{tmdb-83031}.mkv"),
    ("西行纪.2018.S01E01.{tmdb-83031}.mkv", "The Westward.2019.S02E02.mkv"),
    ("あさひ.S01E01.mkv", "さくら.S01E02.mkv"),
    ("도깨비.S01E01.mkv", "동이.S01E02.mkv"),
    ("雾山.S01E01.mkv", "武山.S01E02.mkv"),
], ids=["specials-with-ids", "specials-with-separate-roots", "regular-and-foreign-special",
        "same-title-different-ids", "same-season-conflicting-years", "one-missing-explicit-id",
        "kana", "hangul", "homophones"])
def test_local_mixed_identities_cannot_enter_archive(tmp_path, monkeypatch, _rules, filenames):
    monkeypatch.setattr(OrganizeRules, "from_config", lambda: _rules)
    source_id, scope, archive, paths = _local_source(tmp_path, filenames)
    with closing(_scraper(WESTWARD)) as scraper, closing(
        LocalMediaService(scraper=scraper)
    ) as service:
        inspected = service.inspect_source("admin", source_id, scope)
        with pytest.raises(LocalMediaServiceError, match="目录包含多个不同媒体"):
            service.preview("admin", inspected["inspection_id"], tmdb_id="83031", media_type="tv")
    assert [path.read_bytes() for path in paths] == [b"video 0", b"video 1"]
    assert list(archive.iterdir()) == []
    assert not local_repo.list_local_media_tasks()


@pytest.mark.parametrize(("filenames", "positions"), [
    (("Season 1/西行纪.2018.S01E01.{tmdb-83031}.mkv",
      "Season 2/The Westward.2019.S02E02.{tmdb-83031}.mkv"), ("S01E01", "S02E02")),
    (("Season 2/西行纪.S02E01.mkv", "Specials/幕后访谈.S00E02.mkv"), ("S02E01", "S00E02")),
    (("西行紀.S01E01.mkv", "西行纪（副标题）.S01E02.mkv"), ("S01E01", "S01E02")),
], ids=["explicit-series-across-seasons", "same-work-featurette", "script-and-subtitle"])
def test_local_confirmed_same_work_keeps_both_files(tmp_path, monkeypatch, _rules, filenames, positions):
    monkeypatch.setattr(OrganizeRules, "from_config", lambda: _rules)
    source_id, scope, archive, paths = _local_source(tmp_path, filenames)
    with closing(_scraper(WESTWARD)) as scraper, closing(
        LocalMediaService(scraper=scraper)
    ) as service:
        inspected = service.inspect_source("admin", source_id, scope)
        preview = service.preview("admin", inspected["inspection_id"], tmdb_id="83031", media_type="tv")
        task_id = service.create_manual_task("admin", inspected["inspection_id"], preview_digest=preview["preview_digest"])
        result = service.execute_task("admin", task_id)
    assert result["status"] == "completed"
    assert not any(path.exists() for path in paths)
    archived = {path.read_bytes(): path for path in archive.rglob("*.mkv")}
    assert set(archived) == {b"video 0", b"video 1"}
    assert all(position in archived[f"video {index}".encode()].name for index, position in enumerate(positions))


def _cloud(root, folders_and_files):
    tree = {"source": [], "archive": []}
    infos = {"source": _dir("source", root), "archive": _dir("archive", "媒体库")}
    for index, relative in enumerate(folders_and_files, 1):
        *folders, name = relative.split("/")
        parent = "source"
        for folder in folders:
            child = f"{parent}:{folder}"
            if child not in infos:
                infos[child] = _dir(child, folder, parent)
                tree[parent].append(infos[child])
                tree[child] = []
            parent = child
        file_id = f"video-{index}"
        infos[file_id] = _file(file_id, name, parent)
        tree[parent].append(infos[file_id])
    return _MutableTreeClient(tree, infos)


def _logs():
    with db.get_conn() as conn:
        return {
            row["file_id"]: (row["tmdb_id"], row["season"], row["episode"], row["status"])
            for row in conn.execute("SELECT * FROM organize_log ORDER BY id")
        }


def _freeze_old_automatic_preview(service, preview, tmdb_id, season):
    record = service.store.get_preview("owner", preview["preview_id"])
    return service._execution_payload(
        replace(record, selection_source="automatic"),
        {"candidate_number": 1, "provider": "tmdb", "external_id": tmdb_id,
         "tmdb_id": tmdb_id, "media_type": "tv"},
        "a" * 64, version=FROZEN_DIRECTORY_SCRAPE_VERSION, season=season, episode=None,
    )


@pytest.mark.parametrize("marker", ["", ".{tmdb-79141}"])
def test_directory_auto_uses_original_file_and_explicit_manual_choice_still_works(_rules, marker):
    cloud = _cloud("诛仙", [f"刺客伍六七.2018.S01E02{marker}.1080p.mkv"])
    with closing(_scraper(SCISSORS, JADE)) as scraper, closing(
        DirectoryScrapeService(client=cast(GuangYaClient, cloud), scraper=scraper, store=DirectoryScrapeStore(),
                               rules_loader=lambda: _rules)
    ) as service:
        inspected = service.inspect("owner", "source")
        automatic = service.auto_match("owner", inspected["inspection_id"])
        assert automatic["status"] == "matched"
        assert automatic["match"]["tmdb_id"] == "79141"
        assert _logs() == {}
        if marker:
            # 用户主动选择即使与旧标记不同，仍可按原预览纠正。
            selection = service.preview("owner", inspected["inspection_id"], "206484", "tv", season=2)
            old_auto = _freeze_old_automatic_preview(service, selection, "206484", 2)
            with pytest.raises(DirectoryScrapeConflictError, match="TMDB 标记 79141"):
                _restore_directory_scrape_preview(service, old_auto)
            assert cloud.infos["video-1"].parent_id == "source" and _logs() == {}
            assert service.execute_preview("owner", selection["preview_id"])["stats"]["moved"] == 1
            assert _logs()["video-1"] == ("206484", 2, 2, "success")
        else:
            assert service.execute_preview("owner", automatic["preview_id"])["stats"]["moved"] == 1
            assert _logs()["video-1"] == ("79141", 1, 2, "success")


def test_directory_cache_cannot_bind_donghua_to_same_title_live_action(_rules):
    cloud = _cloud("待整理", [
        "将夜/Ever.Night.S01E30.1080p.mkv",
        "将夜/[Dynamis One] Ever Night - 06 (B-Global Donghua 1920x832 HEVC AAC MKV) [B2088D0F].mkv",
    ])
    with closing(_scraper(NIGHT_LIVE, NIGHT_ANIME)) as scraper, closing(
        Organizer(client=cast(GuangYaClient, cloud), scraper=scraper)
    ) as organizer:
        _, stats = organizer.organize("source", _rules, dry_run=False, automatic=True, post_actions=False)
    assert stats["moved"] == 2
    assert _logs() == {
        "video-1": ("83612", 1, 30, "success"),
        "video-2": ("282136", 1, 6, "success"),
    }
    assert cloud.infos["video-1"].parent_id != cloud.infos["video-2"].parent_id


def test_pack_tail_position_does_not_decide_an_ambiguous_earlier_episode(_rules):
    short = _show(990018, "将夜", 2018, seasons=(1,), count=4, aliases=("Ever Night",))
    cloud = _cloud("待整理", [f"将夜/将夜.2018.S01E{episode:02d}.mkv" for episode in range(1, 7)])
    with closing(_scraper(NIGHT_LIVE, short)) as scraper, closing(
        Organizer(client=cast(GuangYaClient, cloud), scraper=scraper)
    ) as organizer:
        plans, stats = organizer.organize("source", _rules, dry_run=True, automatic=True, post_actions=False)
    assert stats["need_confirm"] == 4
    assert [(plan.episode, plan.match.tmdb_id) for plan in plans if plan.action == "move"] == [(5, "83612"), (6, "83612")]


@pytest.mark.parametrize(("folder", "season"), [("Part 2", None), ("Season 2", 2)])
def test_part_folder_requires_season_evidence_in_real_archive(_rules, folder, season):
    cloud = _cloud("关于我转生变成史莱姆这档事 {tmdb-82684}", [f"{folder}/01.mkv", f"{folder}/02.mkv"])
    with closing(_scraper(SLIME)) as scraper, closing(
        Organizer(client=cast(GuangYaClient, cloud), scraper=scraper)
    ) as organizer:
        plans, stats = organizer.organize("source", _rules, dry_run=False, automatic=True, post_actions=False)
    if season is None:
        assert stats["need_confirm"] == 2 and stats["moved"] == 0
        assert all(not plan.target_path for plan in plans)
        assert all(cloud.infos[file_id].parent_id == "source:Part 2" for file_id in ("video-1", "video-2"))
    else:
        assert stats["moved"] == 2 and stats["need_confirm"] == 0
        assert _logs() == {
            "video-1": ("82684", season, 1, "success"),
            "video-2": ("82684", season, 2, "success"),
        }


def test_directory_auto_waits_for_part_season_and_manual_season_still_archives(_rules):
    cloud = _cloud("关于我转生变成史莱姆这档事 {tmdb-82684}", ["Part 2/01.mkv", "Part 2/02.mkv"])
    with closing(_scraper(SLIME)) as scraper, closing(
        DirectoryScrapeService(client=cast(GuangYaClient, cloud), scraper=scraper,
                               store=DirectoryScrapeStore(), rules_loader=lambda: _rules)
    ) as service:
        inspected = service.inspect("owner", "source")
        assert inspected["season"] is None
        automatic = service.auto_match("owner", inspected["inspection_id"])
        assert automatic["status"] == "requires_manual"
        assert "preview_id" not in automatic and _logs() == {}
        old_default = service.preview("owner", inspected["inspection_id"], "82684", "tv", season=1)
        old_auto = _freeze_old_automatic_preview(service, old_default, "82684", 1)
        with pytest.raises(DirectoryScrapeConflictError, match="季号依据已变化"):
            _restore_directory_scrape_preview(service, old_auto)
        assert _logs() == {}
        manual = service.preview("owner", inspected["inspection_id"], "82684", "tv", season=2)
        assert service.execute_preview("owner", manual["preview_id"])["stats"]["moved"] == 2
    assert {value[1] for value in _logs().values()} == {2}


def test_cold_scan_reuses_original_name_and_full_parent_of_manual_lock(_rules):
    shadow = _show(72101, "西行纪", 2018, seasons=(1,))
    filenames = [f"西行纪.2018.S01E{episode:02}.mkv" for episode in range(1, 5)]
    cloud = _cloud("待整理", [f"西行纪/{name}" for name in filenames])
    with closing(_scraper(WESTWARD, shadow)) as scraper, closing(
        Organizer(client=cast(GuangYaClient, cloud), scraper=scraper)
    ) as organizer:
        _, initial = organizer.organize("source", _rules, dry_run=True, automatic=True, post_actions=False)
        files = initial["confirmation_groups"][0]["files"]
        selected = next(item for item in files if item["name"] == filenames[0])
        assert selected["recognition_parent_path"] == "待整理/西行纪"
        scraper.confirm(selected["name"], "83031", "西行纪", "2018", "tv", selected["recognition_parent_path"])

    with closing(_scraper(WESTWARD, shadow)) as scraper, closing(
        Organizer(client=cast(GuangYaClient, cloud), scraper=scraper)
    ) as organizer:
        plans, _ = organizer.organize("source", _rules, dry_run=True, automatic=True, post_actions=False)
    selected_plan = next(plan for plan in plans if plan.original_name == filenames[0])
    assert selected_plan.match is not None
    assert (selected_plan.action, selected_plan.match.tmdb_id, selected_plan.match.matched_by) == ("move", "83031", "lock")


@pytest.mark.parametrize(("entry", "root"), [
    ("organizer", "刺客伍六七"), ("directory", "刺客伍六七"),
    ("organizer", "刺客伍六七 {tmdb-79141}"), ("directory", "刺客伍六七 {tmdb-79141}"),
    ("directory", "待整理"),
])
def test_explicit_special_versions_share_slots_reserved_before_unnumbered_extras(_rules, entry, root):
    cloud = _cloud(root, [
        "Specials/01 花絮.mkv",
        "Specials/刺客伍六七.S00E01.2160p.WEB-DL.DoVi.mkv",
        "Specials/刺客伍六七.S00E01.2160p.WEB-DL.SDR.mkv",
        "Specials/刺客伍六七.S00E02.2160p.WEB-DL.SDR.mkv",
    ])
    with closing(_scraper(SCISSORS)) as scraper:
        if entry == "directory":
            with closing(DirectoryScrapeService(
                client=cast(GuangYaClient, cloud), scraper=scraper, store=DirectoryScrapeStore(),
                rules_loader=lambda: _rules,
            )) as service:
                inspected = service.inspect("owner", "source")
                if root == "待整理":
                    preview = service.preview("owner", inspected["inspection_id"], "79141", "tv")
                else:
                    preview = service.auto_match("owner", inspected["inspection_id"])
                observed = [(plan["file_id"], plan["season"], plan["episode"], plan["action"], plan["note"])
                            for plan in preview["plans"]]
                stats = service.execute_preview("owner", preview["preview_id"])["stats"]
        else:
            with closing(Organizer(client=cast(GuangYaClient, cloud), scraper=scraper)) as organizer:
                plans, stats = organizer.organize("source", _rules, dry_run=False, automatic=True, post_actions=False)
                observed = [(plan.file_id, plan.season, plan.episode, plan.action, plan.note) for plan in plans]
    assert stats["moved"] == 4, (observed, _logs())
    assert {file_id: (season, episode) for file_id, (_, season, episode, _) in _logs().items()} == {
        "video-1": (0, 3), "video-2": (0, 1), "video-3": (0, 1), "video-4": (0, 2),
    }
