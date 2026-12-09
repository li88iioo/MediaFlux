"""确认的多集整理计划在探测缓存变热后仍使用相同的文件名。"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest

from app import database as db
from app.modules.local_media_service import LocalMediaService
from app.modules.local_media_tasks import local_task
from app.modules.local_storage import LocalFilesystemAdapter
from app.modules.organize import OrganizeRules
from app.modules.scraper import MatchResult, TMDBScraper
from app.repositories import local_media as repo
from tests.support import isolated_test_database
from tests.test_local_media_service import FakeScraper


@pytest.fixture
def approved_preview(tmp_path):
    root = tmp_path / "anime"
    release = root / "紫川未整理"
    release.mkdir(parents=True)
    for episode in range(1, 27):
        (release / f"紫川.S01E{episode:02}.mkv").write_bytes(f"episode {episode}".encode())
    (release / "紫川.S01E26.zh.srt").write_text("26 subtitle", encoding="utf-8")
    scraper = FakeScraper(MatchResult(
        tmdb_id="153869", title="紫川", year="2021", media_type="tv", confidence=1.0,
    ))
    rules = OrganizeRules(
        region_split=False, year_split=False, small_file_mb=0, emby_refresh=False,
    )
    probe_output = subprocess.CompletedProcess([], 0, stdout=json.dumps({
        "streams": [{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080}],
    }))

    with (
        isolated_test_database(),
        patch("socket.socket.connect", side_effect=AssertionError("network forbidden")),
        patch("socket.socket.connect_ex", side_effect=AssertionError("network forbidden")),
        patch.object(OrganizeRules, "from_config", return_value=rules),
        patch("app.modules.media_probe._run_ffprobe", return_value=probe_output) as probe,
    ):
        source_id = repo.create_local_media_source("动画库", "", "", str(root), enabled=False)
        repo.upsert_local_library_target(source_id, "tv", str(root))
        service = LocalMediaService(scraper=cast(TMDBScraper, scraper))
        try:
            inspected = service.inspect_source("admin", source_id, release)
            preview = service.preview("admin", inspected["inspection_id"], "153869", "tv")
            assert preview["status"] == "planned"
            assert not preview["pending_confirmations"]
            assert len(preview["plans"]) == 27 and probe.call_count == 24
            targets = {p["source_path"]: Path(p["target_path"]) for p in preview["plans"]}
            assert "1080p" in targets["紫川未整理/紫川.S01E01.mkv"].name
            assert "1080p" not in targets["紫川未整理/紫川.S01E26.mkv"].name
            task_id = service.create_manual_task(
                "admin", inspected["inspection_id"], preview_digest=preview["preview_digest"],
            )
            yield SimpleNamespace(
                release=release, scraper=scraper, service=service, source_id=source_id,
                task_id=task_id, targets=targets, probe=probe,
            )
        finally:
            service.close()


@pytest.mark.parametrize("restart", [False, True], ids=["warmer-cache", "restart-without-cache"])
def test_confirmed_probe_plan_replays_the_approved_names(approved_preview, restart):
    case = approved_preview
    service = case.service
    if restart:
        service.close()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM media_probe_cache")
        service = LocalMediaService(scraper=cast(TMDBScraper, case.scraper))
    else:
        fresh_inspection = service.inspect_source("admin", case.source_id, case.release)
        fresh = service.preview("admin", fresh_inspection["inspection_id"], "153869", "tv")
        episode_26 = next(item for item in fresh["plans"] if item["source_path"].endswith("S01E26.mkv"))
        assert "1080p" in episode_26["target_name"]
        assert case.probe.call_count == 26
    calls_before = case.probe.call_count
    read_entries = LocalFilesystemAdapter.directory_entries

    def reverse_directory_entries(adapter, path):
        return tuple(reversed(read_entries(adapter, path)))

    try:
        with patch.object(LocalFilesystemAdapter, "directory_entries", new=reverse_directory_entries):
            result = service.execute_task("admin", case.task_id)
    finally:
        if restart:
            service.close()

    assert result["status"] == "completed", result
    assert case.probe.call_count == calls_before
    assert set(result["moved"]) == {str(path) for path in case.targets.values()}
    task = repo.get_local_media_task(case.task_id)
    assert task is not None
    assert "local_media_probe" in json.loads(task.rules_snapshot)
    assert "local_media_probe" not in json.loads(local_task(case.task_id)["task"]["rules_snapshot"])
    assert case.targets["紫川未整理/紫川.S01E26.mkv"].read_bytes() == b"episode 26"
    assert case.targets["紫川未整理/紫川.S01E26.zh.srt"].read_text(encoding="utf-8") == "26 subtitle"


@pytest.mark.parametrize("change", ["new-source", "occupied-target"])
def test_confirmed_probe_plan_still_rejects_real_file_changes(approved_preview, change):
    case = approved_preview
    target = case.targets["紫川未整理/紫川.S01E26.mkv"]
    if change == "new-source":
        (case.release / "紫川.S01E27.mkv").write_bytes(b"new episode")
    else:
        target.parent.mkdir(parents=True)
        target.write_bytes(b"existing library file")

    result = case.service.execute_task("admin", case.task_id)

    assert result["status"] == "requires_manual" and result["repreview_required"]
    reason = result["preview"]["reason"]
    assert case.probe.call_count == 24
    assert (case.release / "紫川.S01E26.mkv").read_bytes() == b"episode 26"
    assert repo.list_local_media_operation_steps(case.task_id) == []
    if change == "new-source":
        assert "源文件范围或文件身份" in reason
        assert not target.exists()
    else:
        assert "原地整理目标已被占用" in reason and target.name in reason
        assert target.read_bytes() == b"existing library file"
