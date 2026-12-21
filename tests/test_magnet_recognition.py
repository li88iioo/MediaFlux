"""批量磁力的展示、版本选择和本地归档证据。"""
from __future__ import annotations

import socket
from copy import deepcopy

import pytest

from app import database as db
from app.modules.local_media_outcomes import LOCAL_PREVIEW_WARNING
from app.modules.magnet_recognition import enrich_magnets
from app.repositories import local_media, media_experience
from tests.support import isolated_test_database


@pytest.fixture(autouse=True)
def offline_db(monkeypatch):
    def block_network(*_args, **_kwargs):
        pytest.fail("磁力识别不得联网")

    monkeypatch.setattr(socket.socket, "connect", block_network)
    monkeypatch.setattr(socket.socket, "connect_ex", block_network)
    monkeypatch.setattr(socket.socket, "sendto", block_network)
    monkeypatch.setattr(socket, "getaddrinfo", block_network)
    monkeypatch.setattr("app.modules.web_secret.get_web_secret", lambda: "offline-fixture-secret" * 2)
    with isolated_test_database():
        yield


def video(name, *, index=0, size=500 * 1024**2, selected=True, locked=False, exclude_reason=""):
    return {"index": index, "name": name, "size": size, "selected": selected,
            "locked": locked, "exclude_reason": exclude_reason}


def magnet(number, *files, title="磁力任务", hint="", disabled=False) -> dict:
    return {"id": number, "title": title, "hint": hint, "files": list(files), "disabled": disabled}


def test_depends_on_manifest_and_keeps_twelve_bare_links_independent():
    items = [magnet(number, video(f"夜航灯.2025.S02E{number:02d}.1080p.WEB-DL.mkv"))
             for number in range(1, 13)]
    before = deepcopy(items)

    assert enrich_magnets(items) is None

    assert [row["episode_label"] for row in items] == [f"S02E{number:02d}" for number in range(1, 13)]
    for row, original in zip(items, before, strict=True):
        assert {key: row[key] for key in original} == original
        assert row["display_title"] == "夜航灯"
        assert row["year"] == "2025"
        assert row["group"] == ""
        assert row["quality"] == "1080p · WEB-DL"
        assert row["recommended"] is True
        assert row["in_library"] is False


def test_four_episode_versions_use_the_callers_saved_preferences():
    owner = "webk:v1:magnet-recognition-fixture"
    assert media_experience.set_media_preferences(db.media_owner_digest(owner), expected_revision=0, updates={
        "preferred_resolution": "1080p", "preferred_codecs": ["h264"], "preferred_subtitles": ["简体"],
    })
    # 用清单复现不同发布格式，不存放磁力或真实下载信息。
    items = [
        magnet(1, video("[GM-Team][国漫][牧神记][Tales of Qin Mu][2024][114][AVC][GB][1080P].mp4"),
               hint="牧神记 S01E114"),
        magnet(2, video("[GM-Team][国漫][牧神记][2024][114][GB][4K HEVC 10Bit].mp4"),
               title="牧神记 2024 S01E114"),
        magnet(3, video("牧神记.2024.S01E114.2160p.WEB-DL.DoVi.60fps.H265.mkv")),
        magnet(4, video("Season 01/牧神记.E114.720p.H264.mp4")),
        magnet(5, video("牧神记.2024.S01E115.2160p.H265.mkv")),
    ]

    enrich_magnets(items, owner=owner)

    versions = items[:4]
    assert [row["display_title"] for row in versions] == ["牧神记"] * 4
    assert [row["episode_label"] for row in versions] == ["S01E114"] * 4
    assert len({row["group"] for row in versions}) == 1 and versions[0]["group"]
    assert [row["id"] for row in versions if row["recommended"]] == [1]
    assert versions[2]["quality"] == "2160p · WEB-DL · DoVi · H.265 · 60fps"
    assert items[4]["group"] == "" and items[4]["recommended"]

    enrich_magnets(items, owner="webk:v1:other-fixture")

    assert [row["id"] for row in versions if row["recommended"]] == [3]


def test_known_year_and_season_conflicts_never_merge_through_unknown_rows():
    items = [
        magnet(1, video("霜河.2021.S01E04.1080p.mkv")),
        magnet(2, video("霜河.2024.S01E04.1080p.mkv")),
        magnet(3, video("霜河.S01E04.720p.mkv")),
        magnet(4, video("霜河.2024.S01E04.2160p.mkv")),
        magnet(5, video("霜河.2024.S02E04.2160p.mkv")),
        magnet(6, video("霜河.E04.2160p.mkv"), hint="另一部剧 S01E04"),
        magnet(7, video("霜河 114 1080p.mp4")),
        magnet(8, video("电影第15集锦.2024.1080p.mp4")),
    ]

    enrich_magnets(items)

    assert items[1]["group"] and items[1]["group"] == items[3]["group"]
    assert all(items[index]["group"] == "" for index in (0, 2, 4, 5, 6, 7))
    assert items[5]["episode_label"] == "E04"
    assert items[6]["episode_label"] == items[7]["episode_label"] == ""
    assert items[0]["recommended"] and items[3]["recommended"] and items[4]["recommended"]


def test_media_file_beats_dn_and_hint_and_multifile_packs_stay_separate():
    items = [
        magnet(1, video("烟塔.2025.S02E03.1080p.mkv"),
               video("Samples/other.sample.mkv", index=1), video("cover.jpg", index=2),
               video("trailer.mp4", index=3, selected=False, locked=True, exclude_reason="解析器排除"),
               title="别的剧.2024.S01E01.2160p", hint="别的剧 S01E01"),
        magnet(2, video("烟塔.2025.S02E03.2160p.mkv")),
        magnet(3, video("烟塔.2025.S02E03.mkv"),
               video("烟塔.2025.S02E05.mkv", index=1, selected=False)),
        magnet(4, video("烟塔.2025.S02E03-E05.mkv")),
        magnet(5, video("烟塔.2025.S02E03-S03E03.mkv")),
        magnet(6, title="烟塔.2025.S02E03.2160p"),
        magnet(7, video("video.mkv"), hint="烟塔 S02E03"),
        magnet(8, video("烟塔.2025.S02E03.mkv", selected=False, locked=True),
               title="烟塔.2025.S02E03.1080p"),
    ]

    enrich_magnets(items)

    assert items[0]["display_title"] == "烟塔"
    assert items[0]["quality"] == "1080p"
    assert items[0]["group"] == items[1]["group"] != ""
    assert [row["episode_label"] for row in items[2:6]] == ["S02E03、S02E05", "S02E03–E05", "S02E03–S03E03", "S02E03"]
    assert all(row["group"] == "" for row in items[2:])
    assert items[5]["quality"] == "2160p"
    assert items[6]["display_title"] == "磁力任务"
    assert not any(row["recommended"] or row["in_library"] for row in items[5:])


def test_bilingual_headings_suggest_one_version_without_supplying_archive_identity():
    hint = "【东港雪 S01E08（样例规格）】后接另一段无关文字"
    items = [
        magnet(1, video("【样例源 site.invalid】东港雪.年番1[第08集][国语+中字].Snow.at.East.Harbor.S01.2025.2160p.WEB-DL.H265.HDR.mkv"),
               video("trailer.mp4", index=1, selected=False, locked=True), hint=hint),
        magnet(2, video("东港雪.年番1[第08集].Snow.at.East.Harbor.S01.2025.2160p.H265.mkv"), hint=hint),
        magnet(3, video("东港雪.年番1[第08集].Snow.at.East.Harbor.S01.2025.1080p.H264.mkv"), hint=hint),
        magnet(4, video("Snow.at.East.Harbor.S01E08.2025.2160p.WEB-DL.mkv"), hint=hint),
        magnet(5, video("Snow.at.East.Harbor.S01E09.2025.2160p.WEB-DL.mkv"), hint=hint),
        magnet(6, video("异乡灯.2025.S01E08.1080p.mkv"), hint=hint),
        magnet(7, video("Snow.at.East.Harbor.E08.2025.2160p.WEB-DL.mkv"), hint=hint),
    ]

    enrich_magnets(items)

    versions = items[:4]
    assert all(row["display_title"] == "东港雪" and row["episode_label"] == "S01E08" for row in versions)
    assert all(row["group_basis"] == "hint" and row["group"] == versions[0]["group"] != "" for row in versions)
    assert all(row["version_label"] == "样例规格" for row in versions)
    assert [row["id"] for row in versions if row["recommended"]] == [1]
    assert all(row["group"] == "" and not row["in_library"] for row in items[4:])

    original = "东港雪.2025.S01E08.1080p.mkv"
    db.add_organize_log(
        "guangya", f"source/{original}", f"library/{original}", "fixture-video", "success", "123456",
        media_type="tv", title="东港雪", year="2025", season=1, episode=8,
        original_name=original, original_parent_id="source-id",
    )
    # 给同集簇加入一份可直接核验的文件，也不能把历史事实扩展到别名建议。
    items[2]["files"] = [video(original)]
    enrich_magnets(items)

    assert versions[2]["in_library"] is True
    assert all(not row["in_library"] for row in (versions[0], versions[1], versions[3], *items[4:]))
    assert not any(row["recommended"] for row in versions)


def test_version_label_uses_the_first_episode_heading_and_filters_unsafe_labels():
    hints = [
        "【东港雪 S01E08（4K 高码率（国配））】【其余说明】",
        "【东港雪 S01E08 (1080p · H.265)】 https://source.invalid/page",
        "【东港雪 S01E08】",
        "【其余说明】【东港雪 S01E08（原盘版）】",
        "【东港雪 S01E08（4K https://source.invalid/page）】",
        "【东港雪 S01E08（镜像 source.invalid）】",
        "【东港雪 S01E08（广告 导流加群）】",
        "【东港雪 S01E08（" + "长" * 50 + "）】",
    ]
    items = [magnet(index, hint=hint) for index, hint in enumerate(hints, 1)]

    enrich_magnets(items)

    assert [row["version_label"] for row in items] == [
        "4K 高码率（国配）", "1080p · H.265", "", "", "", "", "", "长" * 39 + "…",
    ]
    assert all(not row["recommended"] for row in items)


def test_hard_preferences_and_download_constraints_leave_only_eligible_versions():
    owner = "tgk:v1:magnet-recognition-fixture"
    assert media_experience.set_media_preferences(db.media_owner_digest(owner), expected_revision=0, updates={
        "minimum_resolution": "1080p", "max_episode_size_gb": 1, "excluded_keywords": ["NoSub"],
    })
    title = "微风站.2025.S01E07"
    items = [
        magnet(1, video(f"{title}.2160p.mkv", size=2 * 1024**3)),
        magnet(2, video(f"{title}.1080p.NoSub.mkv")),
        magnet(3, video(f"{title}.720p.mkv")),
        magnet(4, video(f"{title}.2160p.H265.mkv"), disabled=True),
        magnet(5, video(f"{title}.2160p.H264.mkv", selected=False, exclude_reason="规则已过滤")),
        magnet(6, video(f"{title}.1080p.mkv")),
    ]

    enrich_magnets(items, owner=owner)

    assert len({row["group"] for row in items}) == 1 and items[0]["group"]
    assert [row["id"] for row in items if row["recommended"]] == [6]


def _cloud_archive(original, *, season=1, episode=114, year="2024", status="success", file_id="fixture-video"):
    return db.add_organize_log(
        "guangya", f"incoming/{original}", f"anime/牧神记/Season {season:02d}/牧神记 S{season:02d}E{episode:02d}.mkv",
        file_id, status, "123456", media_type="tv", title="牧神记", year=year,
        season=season, episode=episode, original_name=original, original_parent_id="source-dir",
        current_parent_id="target-id", target_parent_id="target-id",
    )


def test_archive_is_proven_by_identity_episode_and_positive_terminal_state():
    source = "[GM-Team][国漫][牧神记][Tales of Qin Mu][2024][114][AVC][GB][1080P].mp4"
    archive_id = _cloud_archive(source)
    _cloud_archive("牧神记.2024.S01E115.720p.mkv", episode=115, status="failed", file_id="unmoved-video")
    items = [
        magnet(1, video(source)),
        magnet(2, video("牧神记.2024.S01E114.2160p.mkv")),
        magnet(3, video("牧神记.2024.S02E114.2160p.mkv")),
        magnet(4, video("牧神记.2025.S01E114.2160p.mkv")),
        magnet(5, video("牧神记.2024.S01E115.2160p.mkv")),
        magnet(6, video("牧神记.2024.E114.2160p.mkv"), hint="【牧神记 S01E114】"),
    ]

    enrich_magnets(items)

    assert items[0]["episode_label"] == "S01E114"
    assert items[0]["group"] == items[1]["group"] != ""
    assert [row["in_library"] for row in items] == [True, True, False, False, False, False]
    assert items[5]["group"] == items[0]["group"] and items[5]["group_basis"] == "hint"
    assert not items[0]["recommended"] and not items[1]["recommended"]

    assert db.update_organize_log(archive_id, status="reverted")
    enrich_magnets(items)

    assert not any(row["in_library"] for row in items)
    assert items[0]["episode_label"] == "E114"
    assert items[0]["group"] == ""
    assert items[1]["group"] == items[5]["group"] != ""


def test_partial_archive_marks_only_proven_video_and_its_unambiguous_subtitles():
    archived = "牧神记.2024.S01E114.1080p"
    missing = "牧神记.2024.S01E115.1080p"
    log_id = _cloud_archive(archived + ".mkv")
    mixed = magnet(1, *[
        video(name, index=index, selected=index < 2, locked=index == 6)
        for index, name in enumerate([
            f"Season 01/{archived}.mkv", f"Season 01/{missing}.mkv",
            f"Season 01/{archived}.chs.ass", f"Season 01/{archived}.zh-Hans.forced.srt",
            f"Season 02/{archived}.en.ass", f"Season 01/{missing}.en.ass", f"Season 01/{archived}.cht.ass",
        ])
    ])
    ambiguous = magnet(2, video(archived + ".mkv"), video(archived + ".mp4", index=5),
                       video(archived + ".en.ass", index=9, selected=False))
    conflicting = magnet(3, video("牧神记.2024.S01E114.S02.1080p.mkv"))

    items = [mixed, ambiguous, conflicting]
    enrich_magnets(items)

    assert not mixed["in_library"] and ambiguous["in_library"]
    assert [file.get("archived_video_index") for file in mixed["files"]] == [0, None, 0, 0, None, None, None]
    assert [file.get("archived_video_index") for file in ambiguous["files"]] == [0, 5, None]
    assert "archived_video_index" not in conflicting["files"][0]
    assert [file["index"] for file in mixed["files"] if file["selected"]] == [0, 1]

    assert db.update_organize_log(log_id, status="reverted")
    enrich_magnets(items)
    assert not any("archived_video_index" in file for row in items for file in row["files"])


def test_local_archive_uses_each_video_target_and_excludes_preview_only(tmp_path):
    source_dir = tmp_path / "incoming"
    source_id = local_media.create_local_media_source("临时目录", "", "", str(source_dir))
    title = "东港雪"
    for episode, action in ((6, "move"), (7, "preview"), (8, "skip-conflict")):
        old = str(source_dir / f"{title}.S01E{episode:02d}.1080p.mkv")
        new = str(tmp_path / "library" / "Season 01" / f"{title}.S01E{episode:02d}.mkv")
        token = f"local-fixture-{episode}"
        task, created = local_media.admit_local_media_task(source_id, "", old, trigger="manual", operation_token=token)
        assert created
        local_media.add_local_media_task_item(task, old, new, role="video", action="skip" if action == "skip-conflict" else "move")
        if action == "move":
            step = local_media.add_local_media_operation_step(task, token, 1, "rename", old, new)
            assert local_media.update_local_media_operation_step(step, "completed")
        assert local_media.update_local_media_task(
            task, status="completed", title=title, year="2025", media_type="tv", tmdb_id="1234",
            warning=LOCAL_PREVIEW_WARNING if action == "preview" else "",
        )
    items = [magnet(episode, video(f"{title}.2025.S01E{episode:02d}.2160p.mkv")) for episode in (6, 7, 8)]

    enrich_magnets(items)

    assert [row["in_library"] for row in items] == [True, False, False]
    assert [row["recommended"] for row in items] == [False, True, True]
