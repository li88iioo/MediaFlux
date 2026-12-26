"""qB 完成、批扫和手动确认共用真实 SQLite、本地规划及文件事务。"""
from __future__ import annotations

import os
import errno
import json
import multiprocessing
from contextlib import contextmanager
import socket
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from requests.exceptions import ReadTimeout
from starlette.middleware.sessions import SessionMiddleware

from app import database as db
from app.clients.qbittorrent import TorrentFile, TorrentTask
from app.modules import (
    download_tracker,
    local_media_scheduler,
    local_media_service,
    local_media_tasks,
    qb_control,
)
from app.modules.download_tracker import DownloadTracker
from app.modules.local_media_models import qb_torrent_identity
from app.modules.local_media_scheduler import LocalMediaScheduler
from app.modules.local_media_service import LocalMediaService
from app.modules.local_move_transaction import LocalMoveTransaction
from app.modules.local_storage import LocalFilesystemAdapter
from app.modules.scraper import MatchResult, TMDBScraper
from app.repositories import download_requests as downloads
from app.repositories import local_media as media
from app.routes import downloads_api, local_media_api
from tests.support import authenticated_session, isolated_test_database
from tests.test_local_media_service import qb_fixture_files, qb_torrent_at


@pytest.fixture
def pipeline(monkeypatch):
    with isolated_test_database("qb-local-pipeline.db"), _pipeline_clients(monkeypatch) as clients:
        yield clients


@contextmanager
def _pipeline_clients(monkeypatch):
    def reject_network(*_args, **_kwargs):
        pytest.fail("隔离本地整理测试不应访问网络")

    monkeypatch.setattr(socket.socket, "connect", reject_network)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_network)
    scraper = TMDBScraper(Mock(api_key="", base_url=""))

    def detail(tmdb_id, media_type, **_kwargs):
        return {
            "id": int(tmdb_id),
            "genres": [{"id": 16 if tmdb_id == "22" else 28}],
            "origin_country": ["JP"],
            "release_date": "2026-01-01",
            "first_air_date": "2026-01-01",
            "seasons": [{"season_number": 1, "episode_count": 12}],
            "media_type": media_type,
        }

    def match(filename, *_args, **_kwargs):
        if "Second.Movie" in filename:
            return MatchResult("44", "Second Movie", "2026", "movie", confidence=1.0)
        if "Animated" in filename:
            return MatchResult("22", "Animated Show", "2026", "tv", confidence=1.0)
        if "Drama" in filename:
            return MatchResult("33", "Drama Show", "2026", "tv", confidence=1.0)
        return MatchResult("11", "First Movie", "2026", "movie", confidence=1.0)

    monkeypatch.setattr(scraper, "match", match)
    monkeypatch.setattr(scraper, "get_detail", detail)
    monkeypatch.setattr(scraper, "get_detail_with_credits", detail)
    monkeypatch.setattr(scraper, "get_tv_season_detail", lambda *_args: {})
    monkeypatch.setattr(local_media_service, "probe_local_media_profile", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(local_media_scheduler, "resolve_local_media_organize_workers", lambda: 1)
    monkeypatch.setattr(local_media_scheduler, "notify_local_media_task", Mock())

    service = LocalMediaService(scraper=scraper)
    qb_reader = Mock()
    qb_writer = Mock()
    qb_writer.url = "http://qb.invalid"
    qb_reader.list_torrents.return_value = []
    paused: set[str] = set()
    removed: set[str] = set()
    def retire(value, *, delete_files):
        assert not delete_files
        removed.update(value.split("|"))
        return True

    qb_writer.delete_torrents.side_effect = retire
    qb_writer.pause_torrents.side_effect = paused.add
    qb_writer.resume_torrents.side_effect = paused.discard
    qb_writer.list_torrents.side_effect = lambda: [
        replace(task, state="stoppedUP") if task.hash in paused else task
        for task in qb_reader.list_torrents.return_value if task.hash not in removed
    ]
    manifests: dict[str, list[TorrentFile]] = {}

    def files_for(qb_hash):
        if qb_hash not in manifests:
            task = next(row for row in media.list_local_media_tasks() if row.qb_hash == qb_hash)
            content = Path(task.content_path)
            seed = next((row for row in qb_reader.list_torrents.return_value if row.hash == qb_hash), None)
            if seed is None:
                root = media.get_local_media_source(task.source_id)
                assert root is not None
                seed = qb_torrent_at(Path(root.qb_path_prefix or root.local_root) / content.relative_to(root.local_root), qb_hash)
            manifests[qb_hash] = qb_fixture_files(content, seed)
        return manifests[qb_hash]

    qb_writer.get_torrent_files.side_effect = files_for
    scheduler = LocalMediaScheduler(service=service, qb_factory=lambda: qb_writer)
    monkeypatch.setattr(local_media_scheduler, "get_local_media_scheduler", lambda: scheduler)
    monkeypatch.setattr(download_tracker, "QBittorrentClient", lambda **_kwargs: qb_reader)
    monkeypatch.setattr(download_tracker, "get", lambda key, default="": {
        "QB_URL": "http://qb.invalid",
    }.get(key, default))
    tracker = DownloadTracker()
    monkeypatch.setattr(tracker, "_run_staging_reconciliation_if_due", lambda: 0)
    monkeypatch.setattr(tracker, "_run_torrent_data_cleanup_if_due", lambda: 0)
    monkeypatch.setattr(tracker, "_notify_completion", Mock())
    try:
        yield tracker, scheduler, qb_reader, qb_writer
    finally:
        service.close()
        scraper.close()


def source(root: Path, target: Path, *, category="default", prefix="/qb", enabled=True) -> int:
    root.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    source_id = media.create_local_media_source(
        root.name, "configured:qb", prefix, str(root), enabled=enabled,
    )
    media.upsert_local_library_target(source_id, category, str(target))
    return source_id


def torrent(number: int, relative_path: str, *, save_path="/qb") -> TorrentTask:
    return TorrentTask(f"{number:040x}", relative_path, 1.0, "uploading", save_path,
                       f"/qb/{relative_path}", 1, 1, 0, 0, 0, 0, "", 1)


def request(task: TorrentTask, *, gy_offline_selection="", **fields) -> int:
    request_id, _ = downloads.create_download_request(
        task.hash, "magnet", title=task.name, gy_offline_selection=gy_offline_selection,
    )
    downloads.update_download_request(request_id, status="downloading", targets="qb",
                                      qb_status="downloading", qb_task_id=task.hash)
    if fields:
        downloads.update_download_request(request_id, **fields)
    return request_id


@pytest.mark.parametrize("change", ["endpoint", "readded", "path", "metadata_readded", "metadata_complete", "normal"])
def test_qb_download_cannot_switch_instances_before_first_completion(tmp_path, pipeline, monkeypatch, change):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    seed = torrent(694, "First.Movie.2026.mkv")
    rid = request(seed)
    early = replace(seed, progress=0.3, state="downloading")
    if change.startswith("metadata"):
        early = replace(early, content_path="", state="metaDL")
    reader.list_torrents.return_value = [early]
    assert tracker.run_once() == 1
    initial = downloads.get_download_request(rid)
    assert initial is not None and initial["qb_status"] == "downloading"
    if change == "endpoint":
        writer.url = "http://other.invalid"
        monkeypatch.setattr(download_tracker, "get", lambda key, default="": writer.url if key == "QB_URL" else default)
    elif change in {"readded", "metadata_readded"}:
        seed = replace(seed, added_on=seed.added_on + 1)
    elif change == "path":
        seed = replace(seed, content_path="/qb/Second.Movie.2026.mkv")
    video = incoming / Path(seed.content_path).name
    video.write_bytes(b"original")
    reader.list_torrents.return_value = [seed]
    monkeypatch.setattr(DownloadTracker, "_notify_completion", Mock())
    assert DownloadTracker().run_once() == 1
    scheduler.run_once()
    saved = downloads.get_download_request(rid)
    assert saved is not None
    if change in {"normal", "metadata_complete"}:
        assert saved["local_import_status"] == "completed"
        assert not video.exists()
        writer.delete_torrents.assert_called_once_with(seed.hash, delete_files=False)
    else:
        assert saved["qb_status"] == "manual_review" and saved["status"] == "manual_review"
        assert saved["qb_completion_identity"] == initial["qb_completion_identity"]
        assert not saved["local_import_target"] and not media.list_local_media_tasks()
        assert video.read_bytes() == b"original" and not list(archive.iterdir())
        writer.pause_torrents.assert_not_called()
        writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("case", [
    "selected", "whole", "missing", "priority", "unknown_priority", "partial", "size", "disk",
    "ambiguous", "duplicate_path", "duplicate_index", "invalid",
])
def test_qb_import_intersects_confirmed_selection_with_completed_wanted_files(tmp_path, pipeline, case):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    release = incoming / "Release"
    release.mkdir()
    seed = torrent(695, release.name)
    video = release / "First.Movie.2026.mkv"
    subtitle = video.with_suffix(".zh.ass")
    other = release / "Second.Movie.2026.mkv"
    junk = release / "desktop.ini"
    for path in (video, subtitle, other, junk):
        path.write_bytes(path.name.encode())
    selection = {"qb": {"files": [[p.name, p.stat().st_size] for p in (video, subtitle)]}}
    raw = {"whole": "", "invalid": "{}"}.get(case, json.dumps(selection))
    rid = request(seed, gy_offline_selection=raw)
    reader.list_torrents.return_value = [seed]
    assert tracker.run_once() == 1
    files = [
        TorrentFile(i, f"Release/{p.name}", p.stat().st_size, 1.0, priority=1 if i < 2 else 0)
        for i, p in enumerate((video, subtitle, other, junk))
    ]
    if case == "missing":
        files.pop(0)
    elif case == "priority":
        files[2] = replace(files[2], priority=1)
    elif case == "unknown_priority":
        files[2] = replace(files[2], priority=None)
    elif case == "duplicate_path":
        files[2] = replace(files[2], name=files[0].name, size=101)
    elif case == "duplicate_index":
        files[2] = replace(files[2], index=3)
    elif case == "partial":
        files[1] = replace(files[1], progress=0.5)
    elif case == "size":
        files[0] = replace(files[0], size=101)
    elif case == "disk":
        video.write_bytes(b"different")
    elif case == "ambiguous":
        files.append(replace(files[0], index=4, name=f"Release/extra/{video.name}", priority=0))
    writer.get_torrent_files.side_effect = lambda _: list(reversed(files))
    assert scheduler.run_once() == 1
    saved = downloads.get_download_request(rid)
    assert saved is not None
    assert other.read_bytes() == other.name.encode() and junk.is_file()
    if case in {"selected", "whole"}:
        assert saved["local_import_status"] == "completed"
        assert not video.exists() and not subtitle.exists()
        assert sorted(p.read_bytes() for p in archive.rglob("*") if p.is_file()) == sorted(
            p.name.encode() for p in (video, subtitle)
        )
    else:
        assert saved["local_import_status"] == "requires_manual"
        assert video.exists() and subtitle.exists() and not list(archive.iterdir())
        writer.pause_torrents.assert_not_called()
        writer.delete_torrents.assert_not_called()


def test_qb_import_waits_for_an_unreadable_mapping_at_the_same_priority(tmp_path, pipeline, monkeypatch):
    tracker, scheduler, reader, writer = pipeline
    first, second = tmp_path / "first", tmp_path / "second"
    first_library, second_library = tmp_path / "first-library", tmp_path / "second-library"
    source(first, first_library)
    source(second, second_library)
    release = "Movie.Release"
    videos = []
    for root in (first, second):
        directory = root / release
        directory.mkdir()
        video = directory / "First.Movie.2026.mkv"
        video.write_bytes(root.name.encode())
        videos.append(video)
    seed = torrent(745, release)
    reader.list_torrents.return_value = [seed]
    rid = request(seed)
    list_directory = Path.iterdir

    def unreadable_mount(path):
        if path == first / release:
            raise OSError(errno.EIO, "temporary mount read failure")
        return list_directory(path)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "iterdir", unreadable_mount)
        assert tracker.run_once() == 1
        scheduler.run_once()
        row = downloads.get_download_request(rid)
        assert row is not None and row["local_import_status"] == "pending"
        assert row["local_import_attempts"] == 1 and not row["local_import_target"]

    assert tracker.run_once() == 1
    row = downloads.get_download_request(rid)
    assert row is not None and row["local_import_status"] == "failed"
    assert "同时命中多个" in row["local_import_error"]
    assert [video.read_bytes() for video in videos] == [b"first", b"second"]
    assert not media.list_local_media_tasks()
    assert not list(first_library.iterdir()) and not list(second_library.iterdir())
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("layout", ["file", "directory"])
def test_qb_import_rejects_a_symlink_to_another_path_inside_the_source(tmp_path, pipeline, layout):
    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    source(incoming, library)
    other = incoming / "Other.Release"
    other.mkdir()
    video = other / "First.Movie.2026.mkv"
    video.write_bytes(b"other source video")
    alias = incoming / (video.name if layout == "file" else "Release")
    alias.symlink_to(video if layout == "file" else other, target_is_directory=layout == "directory")
    seed = torrent(746, alias.name)
    reader.list_torrents.return_value = [seed]
    rid = request(seed)

    assert tracker.run_once() == 1
    scheduler.run_once()
    row = downloads.get_download_request(rid)
    assert video.is_file() and video.read_bytes() == b"other source video"
    assert alias.is_symlink() and not list(library.rglob("*.mkv"))
    assert row is not None and row["local_import_status"] == "failed"
    assert "符号链接" in row["local_import_error"] and not row["local_import_target"]
    assert not media.list_local_media_tasks()
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("scenario", ["shared", "disjoint", "unavailable", "peer-unavailable", "unsafe", "renamed-during-stop"])
def test_qb_automatic_archive_uses_its_own_manifest_and_protects_other_seeds(tmp_path, pipeline, scenario):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    release = incoming / "Shared.Release"
    release.mkdir()
    first = ("First.Movie.2026.mkv", "First.Movie.2026.zh.ass")
    second = first if scenario == "shared" else ("Second.Movie.2026.mkv", "Second.Movie.2026.zh.ass")
    original = {name: name.encode() for name in {*first, *second, "desktop.ini"}}
    for name, content in original.items():
        (release / name).write_bytes(content)
    primary, peer = torrent(901, release.name), torrent(902, release.name)
    reader.list_torrents.return_value = [primary, peer]
    rid = request(primary)

    def files(names):
        return [TorrentFile(i, f"{release.name}/{name}", len(original[name]), 1.0) for i, name in enumerate(names)]

    primary_files = files(first)
    manifests = {primary.hash: primary_files, peer.hash: files(second)}
    if scenario == "unavailable":
        manifests[primary.hash] = []
    if scenario == "peer-unavailable":
        manifests[peer.hash] = []
    if scenario == "unsafe":
        manifests[primary.hash] = [replace(primary_files[0], name=f"{release.name}/../{first[0]}")]
    if scenario == "renamed-during-stop":
        pause = writer.pause_torrents.side_effect

        def rename_after_stop(torrent_hash):
            pause(torrent_hash)
            manifests[primary.hash] = files(second)

        writer.pause_torrents.side_effect = rename_after_stop
    writer.get_torrent_files.side_effect = manifests.__getitem__
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    assert task.qb_hash == primary.hash and scheduler.run_once() == 1
    result, = media.list_local_media_tasks()
    receipt = downloads.get_download_request(rid)
    assert receipt is not None
    steps = media.list_local_media_operation_steps(task.id)
    if scenario == "disjoint":
        assert result.status == receipt["local_import_status"] == "completed"
        assert {Path(row["source_path"]).name: Path(row["target_path"]).read_bytes() for row in steps} == {
            name: original[name] for name in first
        }
        assert {file.name: file.read_bytes() for file in release.iterdir()} == {
            name: original[name] for name in (*second, "desktop.ini")
        }
        writer.delete_torrents.assert_called_once_with(primary.hash, delete_files=False)
    else:
        assert result.status == receipt["local_import_status"] == "requires_manual"
        if scenario in {"shared", "peer-unavailable"}:
            expected_error = "其他已完成的 qB 种子"
        elif scenario == "renamed-during-stop":
            expected_error = "原 qB 文件清单在暂停过程中已变化"
        else:
            expected_error = "无法核验原 qB 种子的文件清单"
        assert expected_error in result.error
        assert not steps and not any(archive.rglob("*"))
        assert {file.name: file.read_bytes() for file in release.iterdir()} == original
        writer.delete_torrents.assert_not_called()
        if scenario == "renamed-during-stop":
            writer.resume_torrents.assert_called_once_with(primary.hash)
        else:
            writer.pause_torrents.assert_not_called()
    if scenario == "shared":
        # 用户在下载器解除重叠后，原待确认任务仍能用自己的清单重新预览并完成。
        reader.list_torrents.return_value = [primary]
        inspection = scheduler.service.inspect_task("admin", task.id)
        assert {entry["name"] for entry in inspection["files"]} == set(first)
        preview = scheduler.service.preview("admin", inspection["inspection_id"], tmdb_id="11", media_type="movie")
        assert preview["status"] == "planned"
        assert scheduler.service.create_manual_task(
            "admin", inspection["inspection_id"], preview_digest=preview["preview_digest"],
        ) == task.id
        outcome = scheduler.service.execute_task("admin", task.id, qb_client=writer)
        assert outcome["status"] == "completed" and len(outcome["moved"]) == 2
        assert {file.name: file.read_bytes() for file in release.iterdir()} == {"desktop.ini": original["desktop.ini"]}
        writer.delete_torrents.assert_called_once_with(primary.hash, delete_files=False)


def restore_legacy_same_root(source_id: int, root: Path) -> None:
    # 模拟旧任务仍活动时遗留的迁移结果，再验证运行端能正确区分触发来源。
    with db.get_conn() as conn:
        conn.execute("UPDATE local_media_sources SET enabled=0 WHERE id=?", (source_id,))
        conn.execute("UPDATE local_library_targets SET path=? WHERE source_id=?", (str(root), source_id))


@pytest.mark.parametrize("seed_changed", [False, True], ids=["same-seed", "readded-seed"])
def test_two_tracked_qb_seeds_archive_in_sequence_from_one_directory(tmp_path, pipeline, seed_changed):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    release = incoming / "Shared.Release"
    release.mkdir()
    primary, peer = torrent(903, release.name), torrent(904, release.name)
    a_files = ("First.Movie.2026.mkv", "First.Movie.2026.zh.ass")
    b_files = ("Second.Movie.2026.mkv", "Second.Movie.2026.zh.ass")
    for name in a_files + b_files:
        (release / name).write_bytes(name.encode())
    manifests = {
        torrent_hash: [TorrentFile(i, f"{release.name}/{name}", len(name.encode()), 1.0)
                       for i, name in enumerate(names)]
        for torrent_hash, names in ((primary.hash, a_files), (peer.hash, b_files))
    }
    writer.get_torrent_files.side_effect = manifests.__getitem__
    primary_id, peer_id = request(primary), request(peer)
    reader.list_torrents.return_value = [primary, peer]

    assert tracker.run_once() == 2
    first, = media.list_local_media_tasks()
    assert first.qb_hash == primary.hash
    waiting = downloads.get_download_request(peer_id)
    assert waiting is not None and waiting["qb_status"] == "completed"
    assert waiting["local_import_status"] == "pending" and not waiting["local_import_target"]
    assert "等待" in waiting["local_import_error"]
    assert waiting["qb_completion_identity"] == qb_torrent_identity(peer, writer.url)
    for _ in range(9):
        tracker.run_once()
    assert [task.id for task in media.list_local_media_tasks()] == [first.id]
    still_waiting = downloads.get_download_request(peer_id)
    assert still_waiting is not None and still_waiting["local_import_status"] == "pending"
    assert still_waiting["local_import_attempts"] == 0 and not still_waiting["local_import_completed_at"]
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_not_called()

    db.init_db()
    assert scheduler.run_once() == 1
    first_receipt = downloads.get_download_request(primary_id)
    assert first_receipt is not None and first_receipt["local_import_status"] == "completed"
    first_steps = media.list_local_media_operation_steps(first.id)
    assert {Path(row["source_path"]).name: Path(row["target_path"]).read_bytes() for row in first_steps} == {
        name: name.encode() for name in a_files
    }
    assert all((release / name).read_bytes() == name.encode() for name in b_files)
    writer.delete_torrents.assert_called_once_with(primary.hash, delete_files=False)
    reader.list_torrents.return_value = [replace(peer, added_on=peer.added_on + 1) if seed_changed else peer]

    tracker.run_once()
    assert scheduler.run_once() == int(not seed_changed)
    final = downloads.get_download_request(peer_id)
    assert final is not None and final["qb_completion_identity"] == waiting["qb_completion_identity"]
    if seed_changed:
        assert final["local_import_status"] == "failed" and not final["local_import_target"]
        assert "原 qB" in final["local_import_error"] and "已变化" in final["local_import_error"]
        assert all((release / name).read_bytes() == name.encode() for name in b_files)
        writer.delete_torrents.assert_called_once_with(primary.hash, delete_files=False)
    else:
        second = next(task for task in media.list_local_media_tasks() if task.qb_hash == peer.hash)
        assert second.id != first.id and second.qb_identity == final["qb_completion_identity"]
        assert second.status == final["local_import_status"] == "completed"
        assert final["local_import_target"] == f"local-media-task:{second.id}" and not final["local_import_error"]
        assert {Path(row["source_path"]).name: Path(row["target_path"]).read_bytes()
                for row in media.list_local_media_operation_steps(second.id)} == {
            name: name.encode() for name in b_files
        }
        assert writer.delete_torrents.call_args_list == [
            call(primary.hash, delete_files=False), call(peer.hash, delete_files=False),
        ]
    tracker.run_once()
    assert scheduler.run_once() == 0


def test_qb_removal_retires_claimed_prewrite_import_and_rejects_stale_handoff(tmp_path, pipeline, monkeypatch):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original video")
    seed = torrent(905, video.name)
    reader.list_torrents.return_value = [seed]
    request_id = request(seed, targets="both", gy_status="downloading", gy_task_id="peer-download")
    downloads.add_download_log("qb", request_id=request_id, backend_task_id=seed.hash, status="downloading")
    assert tracker.run_once() == 1
    before = downloads.get_download_request(request_id)
    assert before is not None and before["local_import_status"] == "pending"
    task, = media.list_local_media_tasks()
    preview = scheduler.service.preview

    def timeout_after_local_commit(hashes, *, delete_files):
        assert hashes == seed.hash and delete_files is False
        stopped = downloads.get_download_request(request_id)
        assert stopped is not None and stopped["local_import_status"] == "cancelled"
        assert media.get_local_media_task(task.id) is None
        raise TimeoutError("qB remove was not received")

    def remove_during_planning(*args, **kwargs):
        plan = preview(*args, **kwargs)
        assert plan["status"] == "planned"
        claimed = media.get_local_media_task(task.id)
        assert claimed is not None and claimed.status == "recognizing"
        with qb_control.qb_control_write_lease(), pytest.raises(qb_control.QBTaskRemovalUnconfirmed) as failure:
            qb_control.assert_qb_control_allowed([seed.hash], operation="delete")
            qb_control.remove_qb_tasks(writer, [seed.hash])
        assert failure.value.tracking_stopped is True
        return plan

    writer.delete_torrents.side_effect = timeout_after_local_commit
    monkeypatch.setattr(scheduler.service, "preview", remove_during_planning)
    assert scheduler.run_once() == 0
    # 取消前的完成观察迟到时，原子准入仍不得重建队列。
    tracker._start_local_import(before, seed, qb_url=writer.url)
    db.init_db()
    tracker.run_once()
    assert scheduler.run_once() == 0
    saved = downloads.get_download_request(request_id)
    assert saved is not None and saved["local_import_status"] == "cancelled"
    assert saved["qb_status"] == "completed" and saved["qb_completion_identity"] == before["qb_completion_identity"]
    assert (saved["status"], saved["gy_status"], saved["gy_task_id"]) == ("downloading", "downloading", "peer-download")
    assert saved["local_import_target"] == "" and not downloads.can_retry_download_local_import(saved)
    [receipt] = downloads.download_log_page(source="qb")["items"]
    assert receipt["status"] == "success" and receipt["local_import_status"] == "cancelled"
    assert not receipt["postprocess_issues"] and not receipt["retry_local_import"]
    assert media.list_local_media_tasks() == [] and media.list_local_media_operation_steps(task.id) == []
    assert video.read_bytes() == b"original video" and list(archive.iterdir()) == []
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_called_once_with(seed.hash, delete_files=False)
    assert isinstance(local_media_scheduler.notify_local_media_task, Mock)
    local_media_scheduler.notify_local_media_task.assert_not_called()


@pytest.mark.parametrize("timeline", [False, True])
def test_clear_prewrite_failure_preserves_explicit_download_retry(tmp_path, pipeline, timeline):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original")
    seed = torrent(908, video.name)
    reader.list_torrents.return_value = [seed]
    rid = request(seed)
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    with patch.object(scheduler, "qb_factory", side_effect=OSError("qB temporarily unavailable")):
        assert scheduler.run_once() == 0
    failed = downloads.get_download_request(rid)
    assert failed is not None and failed["local_import_target"] == f"local-media-task:{task.id}"
    assert not downloads.can_retry_download_local_import(failed)

    result = db.clear_organize_logs(origin="local") if timeline else media.delete_local_media_tasks([task.id])
    assert result["deleted"] == 1 and media.get_local_media_task(task.id) is None
    db.init_db()
    cleared = downloads.get_download_request(rid)
    assert cleared is not None and cleared["local_import_status"] == "failed"
    assert cleared["qb_completion_identity"] == failed["qb_completion_identity"] != ""
    assert not cleared["local_import_target"] and downloads.can_retry_download_local_import(cleared)
    assert scheduler.run_once() == 0 and video.read_bytes() == b"original"
    writer.delete_torrents.assert_not_called()
    assert downloads.retry_download_local_import(rid)
    assert not downloads.retry_download_local_import(rid)
    assert tracker.run_once() == scheduler.run_once() == 1
    final = downloads.get_download_request(rid)
    assert final is not None and final["local_import_status"] == "completed"
    assert final["local_import_target"] != failed["local_import_target"]
    target, = archive.rglob("*.mkv")
    assert target.read_bytes() == b"original" and not video.exists()


@pytest.mark.parametrize("clear_during_removal", [False, True])
def test_qb_removal_stops_failed_import_even_if_log_clearing_overlaps(tmp_path, pipeline, clear_during_removal):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"tracked download")
    seed = torrent(909, video.name)
    reader.list_torrents.return_value = [seed]
    rid = request(seed, targets="both", gy_status="downloading", gy_task_id="other-backend")
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    with patch.object(scheduler, "qb_factory", side_effect=OSError("qB temporarily unavailable")):
        assert scheduler.run_once() == 0
    failed = downloads.get_download_request(rid)
    assert failed is not None and failed["local_import_status"] == "failed"
    assert media.list_local_media_operation_steps(task.id) == []

    if not clear_during_removal:
        assert media.delete_local_media_tasks([task.id])["deleted"] == 1
    retire = writer.delete_torrents.side_effect
    history_at_removal = None

    def timeout_or_retire(hashes, *, delete_files):
        nonlocal history_at_removal
        if writer.delete_torrents.call_count == 1:
            if clear_during_removal:
                history_at_removal = media.get_local_media_task(task.id)
                with pytest.raises(ValueError, match="种子绑定已退役"):
                    media.reset_local_media_task(task.id)
                assert db.clear_organize_logs(origin="local")["deleted"] == 1
            raise ReadTimeout("qB did not process the user's removal")
        return retire(hashes, delete_files=delete_files)

    writer.delete_torrents.side_effect = timeout_or_retire
    with qb_control.qb_control_write_lease(), pytest.raises(qb_control.QBTaskRemovalUnconfirmed) as failure:
        qb_control.remove_qb_tasks(writer, [seed.hash])
    db.init_db()
    retried = downloads.retry_download_local_import(rid)
    tracker.run_once()
    cold_scheduler = LocalMediaScheduler(service=scheduler.service, qb_factory=scheduler.qb_factory)
    processed = cold_scheduler.run_once()
    final = downloads.get_download_request(rid)
    assert final is not None
    assert (failure.value.tracking_stopped, retried, final["local_import_status"],
            processed, video.exists(), list(archive.rglob("*.mkv"))) == (True, False, "cancelled", 0, True, [])
    assert (final["qb_status"], final["qb_completion_identity"], final["local_import_target"]) == (
        "completed", failed["qb_completion_identity"], "",
    )
    assert (final["status"], final["gy_status"], final["gy_task_id"]) == ("downloading", "downloading", "other-backend")
    if clear_during_removal:
        assert history_at_removal is not None and history_at_removal.qb_binding_released
        assert (history_at_removal.status, history_at_removal.error) == ("failed", failed["local_import_error"])
    assert video.read_bytes() == b"tracked download"
    assert media.list_local_media_tasks() == []
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_called_once_with(seed.hash, delete_files=False)


def test_qb_removal_invalidates_manual_previews_and_preserves_readded_seed_ownership(tmp_path, pipeline, monkeypatch):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original video")
    seed = torrent(910, video.name)
    reader.list_torrents.return_value = [seed]
    rid = request(seed)
    assert tracker.run_once() == 1
    service = scheduler.service
    with monkeypatch.context() as recognition:
        recognition.setattr(service.scraper, "match", lambda *_args, **_kwargs: MatchResult(
            need_confirm=True, error="媒体候选需要人工确认",
        ))
        assert scheduler.run_once() == 1

    task, = media.list_local_media_tasks()
    assert task.status == "requires_manual" and not media.list_local_media_operation_steps(task.id)
    inspection = service.inspect_task("admin", task.id)
    preview = service.preview("admin", inspection["inspection_id"], "11", "movie")
    assert preview["status"] == "planned"

    retire = writer.delete_torrents.side_effect
    writer.delete_torrents.side_effect = ReadTimeout("remove did not reach qB")
    with qb_control.qb_control_write_lease(), pytest.raises(qb_control.QBTaskRemovalUnconfirmed) as failure:
        qb_control.remove_qb_tasks(writer, [seed.hash])
    try:
        stale_id = service.create_manual_task(
            "admin", inspection["inspection_id"], preview_digest=preview["preview_digest"],
        )
    except ValueError as exc:
        assert "原 qB 整理任务已变化" in str(exc)
    else:
        service.execute_task("admin", stale_id, qb_client=writer)
        pytest.fail(f"旧预览仍获准执行，已写入 {len(list(archive.rglob('*.mkv')))} 个归档视频")
    stopped = downloads.get_download_request(rid)
    assert stopped is not None
    assert (failure.value.tracking_stopped, stopped["local_import_status"], stopped["local_import_target"]) == (
        True, "cancelled", "",
    )
    with pytest.raises(ValueError, match="种子绑定已退役"):
        media.reset_local_media_task(task.id)
    with pytest.raises(local_media_service.LocalMediaServiceError, match="种子绑定已退役"):
        service.execute_task("admin", task.id, qb_client=writer)
    assert video.read_bytes() == b"original video" and not list(archive.iterdir())
    assert not media.list_local_media_operation_steps(task.id)
    writer.pause_torrents.assert_not_called()

    historical = media.get_local_media_task(task.id)
    assert historical is not None and historical.qb_binding_released and historical.qb_identity == task.qb_identity
    db.init_db()
    readded = replace(seed, added_on=seed.added_on + 60)
    reader.list_torrents.return_value = [readded]
    writer.delete_torrents.side_effect = retire
    fresh_id = scheduler.enqueue_completed_torrent(readded, qb_url=writer.url, wake=False)
    assert fresh_id is not None and fresh_id != task.id
    assert scheduler.run_once() == 1
    fresh = media.get_local_media_task(fresh_id)
    assert fresh is not None and fresh.status == "completed"
    assert fresh.qb_identity == qb_torrent_identity(readded, writer.url)
    assert media.get_local_media_task(task.id) == historical
    assert downloads.get_download_request(rid) == stopped
    target, = archive.rglob("*.mkv")
    assert target.read_bytes() == b"original video" and not video.exists()


@pytest.mark.parametrize("legacy_queue", [False, True])
def test_web_qb_removal_cancels_requeued_local_import_even_if_qb_times_out(
    tmp_path, pipeline, monkeypatch, legacy_queue,
):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"tracked download")
    seed = torrent(907, video.name)
    reader.list_torrents.return_value = [seed]
    request_id = request(seed)
    downloads.add_download_log("qb", request_id=request_id, backend_task_id=seed.hash, status="downloading")
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    with patch.object(scheduler, "qb_factory", side_effect=OSError("qB temporarily unavailable")):
        assert scheduler.run_once() == 0
    failed = downloads.get_download_request(request_id)
    assert failed is not None and failed["local_import_status"] == "failed"
    assert not media.list_local_media_operation_steps(task.id)

    retire = writer.delete_torrents.side_effect

    def timeout_or_retire(hashes, *, delete_files):
        if writer.delete_torrents.call_count == 1:
            raise ReadTimeout("qB did not process the user's removal")
        return retire(hashes, delete_files=delete_files)

    writer.delete_torrents.side_effect = timeout_or_retire
    monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: scheduler)
    monkeypatch.setattr(downloads_api, "_qb", lambda settings: writer)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-retry-then-remove")
    app.include_router(local_media_api.router)
    app.include_router(downloads_api.router)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="retry-then-remove"))
        return {"ok": True}

    with TestClient(app) as web:
        assert web.post("/__fixture_login").status_code == 200
        headers = {"X-CSRF-Token": "retry-then-remove"}
        response = web.post(f"/api/local-media/tasks/{task.id}/retry", headers=headers, json={})
        assert response.status_code == 200 and response.json()["queued"]
        queued, = media.list_waiting_local_media_tasks()
        assert queued.id == task.id
        if legacy_queue:
            downloads.update_download_request(
                request_id, local_import_status=failed["local_import_status"],
                local_import_error=failed["local_import_error"],
                local_import_completed_at=failed["local_import_completed_at"],
            )
            db.init_db()
        pending = downloads.get_download_request(request_id)
        assert pending is not None
        assert (pending["local_import_status"], pending["local_import_error"],
                pending["local_import_completed_at"]) == ("pending", "", None)
        assert pending["local_import_target"] == failed["local_import_target"]
        response = web.post("/api/downloads/qb/delete", headers=headers, json={"hashes": [seed.hash]})
        assert response.status_code == 502

    db.init_db()
    cold_scheduler = LocalMediaScheduler(service=scheduler.service, qb_factory=scheduler.qb_factory)
    processed = cold_scheduler.run_once()
    final = downloads.get_download_request(request_id)
    assert final is not None
    assert (response.json()["tracking_stopped"], final["local_import_status"], processed,
            video.exists(), len(list(archive.rglob("*.mkv")))) == (True, "cancelled", 0, True, 0)
    assert final["qb_status"] == "completed" and final["qb_completion_identity"] == failed["qb_completion_identity"]
    assert not final["local_import_target"] and media.get_local_media_task(task.id) is None
    assert video.read_bytes() == b"tracked download"
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_called_once_with(seed.hash, delete_files=False)


@pytest.mark.parametrize(("boundary", "failed_import"), [
    ("different-seed", False), ("unavailable", False), ("write-evidence", False), ("commit-rejected", False),
    ("different-seed", True), ("legacy-no-identity", True), ("write-evidence", True), ("missing-task", True),
    ("manual-write-evidence", False),
])
def test_qb_removal_preserves_other_seed_and_confirmed_write_evidence(tmp_path, pipeline, boundary, failed_import):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original video")
    seed = torrent(906, video.name)
    reader.list_torrents.return_value = [seed]
    request_id = request(seed)
    assert tracker.run_once() == 1
    if failed_import:
        with patch.object(scheduler, "qb_factory", side_effect=OSError("qB temporarily unavailable")):
            assert scheduler.run_once() == 0
    task, = media.list_local_media_tasks()
    if boundary == "different-seed":
        reader.list_torrents.return_value = [replace(seed, added_on=seed.added_on + 60)]
    elif boundary == "unavailable":
        writer.list_torrents.side_effect = TimeoutError("qB identity unavailable")
    elif boundary in {"write-evidence", "manual-write-evidence"}:
        # 冷恢复后的队列仍可能有已提交的文件步骤，保留该凭据和原绑定。
        target = archive / video.name
        step = media.add_local_media_operation_step(task.id, task.operation_token, 0, "move", str(video), str(target))
        video.rename(target)
        media.update_local_media_operation_step(step, "completed")
        if boundary == "manual-write-evidence":
            media.update_local_media_task(task.id, status="requires_manual")
            updated = media.get_local_media_task(task.id)
            assert updated is not None
            task = updated
    elif boundary == "legacy-no-identity":
        downloads.update_download_request(request_id, qb_completion_identity="")
    elif boundary == "missing-task":
        # 旧版清理曾留下悬空引用，无法核实已删除任务曾经的文件步骤。
        with db.get_conn() as conn:
            conn.execute("DELETE FROM local_media_tasks WHERE id=?", (task.id,))
    else:
        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER reject_stop BEFORE UPDATE OF local_import_status ON download_requests "
                "WHEN NEW.local_import_status='cancelled' BEGIN SELECT RAISE(ABORT,'fixture'); END"
            )
    expected_steps = [dict(row) for row in media.list_local_media_operation_steps(task.id)]
    before = downloads.get_download_request(request_id)
    assert before is not None
    with qb_control.qb_control_write_lease():
        qb_control.assert_qb_control_allowed([seed.hash], operation="delete")
        if boundary in {"unavailable", "commit-rejected"}:
            with pytest.raises(qb_control.QBControlSafetyUnavailable):
                qb_control.remove_qb_tasks(writer, [seed.hash])
            writer.delete_torrents.assert_not_called()
        else:
            assert qb_control.remove_qb_tasks(writer, [seed.hash]) is False
            writer.delete_torrents.assert_called_once_with(seed.hash, delete_files=False)
    assert downloads.get_download_request(request_id) == before
    assert media.get_local_media_task(task.id) == (None if boundary == "missing-task" else task)
    assert [dict(row) for row in media.list_local_media_operation_steps(task.id)] == expected_steps
    if boundary in {"write-evidence", "manual-write-evidence"}:
        assert not video.exists() and (archive / video.name).read_bytes() == b"original video"
    else:
        assert video.read_bytes() == b"original video"


def test_qb_completions_route_movie_animation_and_drama_through_the_default_library(tmp_path, pipeline):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming = tmp_path / "downloads"
    library = tmp_path / "library"
    source_id = source(incoming, library)
    anime_library = library / "动漫"
    in_place_id = source(anime_library, anime_library, prefix="", enabled=False)
    cases = (
        ("First.Movie.2026.mkv", "电影", "11", "First Movie"),
        ("Animated.Show.S01E02.mkv", "动漫", "22", "Animated Show"),
        ("Drama.Show.S01E03.mkv", "剧集", "33", "Drama Show"),
    )
    torrents = []
    requests = []
    for number, (filename, *_expected) in enumerate(cases, 1):
        (incoming / filename).write_bytes(filename.encode())
        completed = torrent(number, filename)
        torrents.append(completed)
        requests.append(request(completed))
    qb_reader.list_torrents.return_value = torrents

    assert tracker.run_once() == 3
    assert scheduler.run_once() == 3
    assert scheduler.run_once() == 0
    for request_id, (filename, category, tmdb_id, title) in zip(requests, cases, strict=True):
        row = downloads.get_download_request(request_id)
        assert row is not None
        assert (row["qb_status"], row["local_import_status"]) == ("completed", "completed"), dict(row)
        task_id = int(row["local_import_target"].split(":")[1])
        task = media.get_local_media_task(task_id)
        assert task is not None and (task.source_id, task.tmdb_id) == (source_id, tmdb_id)
        item, = media.list_local_media_task_items(task_id)
        target = Path(item["target_path"])
        assert target.relative_to(library).parts[0] == category
        assert f"{title} (2026) {{tmdb-{tmdb_id}}}" in target.parts
        if category != "电影":
            assert target.parent.name == "Season 1"
        if category == "动漫":
            assert target.is_relative_to(anime_library)
        assert target.read_bytes() == filename.encode()
        assert not (incoming / filename).exists()
    for completed in torrents:
        qb_writer.pause_torrents.assert_any_call(completed.hash)
        qb_writer.delete_torrents.assert_any_call(completed.hash, delete_files=False)
    assert qb_writer.pause_torrents.call_count == qb_writer.delete_torrents.call_count == 3
    assert len(media.list_local_media_tasks()) == 3
    assert all(task.source_id != in_place_id for task in media.list_local_media_tasks())


@pytest.mark.parametrize("entry_point", ["web", "telegram", "agent"])
def test_bulk_scan_skips_in_place_and_can_still_archive_an_ordinary_sibling(
    tmp_path, pipeline, monkeypatch, entry_point,
):
    _, scheduler, _, qb_writer = pipeline
    incoming = tmp_path / "downloads"
    library = tmp_path / "library"
    established_library = incoming / "established-library"
    normal_id = source(incoming, library, enabled=False)
    protected_id = source(established_library, established_library, enabled=False)
    ordinary = incoming / "First.Movie.2026.mkv"
    protected = established_library / "First.Movie.2026.mkv"
    ordinary.write_bytes(b"ordinary")
    protected.write_bytes(b"protected")

    monkeypatch.setattr(scheduler, "start", scheduler.run_once)
    if entry_point == "web":
        monkeypatch.setattr(local_media_api, "require_api_login", Mock())
        monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: scheduler)
        result = local_media_api.scan_existing_media(Mock())
    elif entry_point == "telegram":
        from app.bot.handlers import _run_local_organize_stage

        result = _run_local_organize_stage(None, progress_title="本地整理")
    else:
        checked = local_media_service.prepare_local_source_scan([normal_id, protected_id])
        result = local_media_service.scan_local_sources(
            [normal_id, protected_id], expected_fingerprint=checked["fingerprint"],
        )["data"]

    assert isinstance(result, dict)
    sources = {item["id"]: item for item in result["sources"]}
    assert result["ok"] and result["queued_count"] == 1
    assert sources[normal_id]["queued"] == 1
    assert sources[protected_id]["skipped"]
    assert "预览" in sources[protected_id]["reason"] and "确认" in sources[protected_id]["reason"]
    assert scheduler.run_once() == 0
    target, = library.rglob("*.mkv")
    assert target.read_bytes() == b"ordinary"
    assert not ordinary.exists()
    assert protected.read_bytes() == b"protected"
    qb_writer.pause_torrents.assert_not_called()


def test_qb_dedicated_series_target_does_not_take_animation(tmp_path, pipeline):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming = tmp_path / "downloads"
    library = tmp_path / "series"
    source(incoming, library, category="tv")
    video = incoming / "Animated.Show.S01E02.mkv"
    video.write_bytes(b"animation")
    completed = torrent(4, video.name)
    request_id = request(completed)
    qb_reader.list_torrents.return_value = [completed]

    assert tracker.run_once() == 1
    assert scheduler.run_once() == 1
    row = downloads.get_download_request(request_id)
    assert row is not None and row["local_import_status"] == "requires_manual"
    assert "动漫" in row["local_import_error"] and "剧集" in row["local_import_error"]
    assert video.read_bytes() == b"animation"
    assert list(library.iterdir()) == []
    qb_writer.pause_torrents.assert_not_called()


def test_qb_in_mixed_sources_keeps_the_nested_in_place_media(tmp_path, pipeline):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming = tmp_path / "downloads"
    library = tmp_path / "library"
    established_library = incoming / "established-library"
    source(incoming, library)
    source(established_library, established_library, prefix="/qb/established-library", enabled=False)
    ordinary = incoming / "First.Movie.2026.mkv"
    protected = established_library / "First.Movie.2026.mkv"
    ordinary.write_bytes(b"ordinary")
    protected.write_bytes(b"protected")
    normal_torrent = torrent(4, ordinary.name)
    protected_torrent = torrent(5, protected.relative_to(incoming).as_posix())
    normal_id, protected_id = request(normal_torrent), request(protected_torrent)
    qb_reader.list_torrents.return_value = [normal_torrent, protected_torrent]

    assert tracker.run_once() == 2
    assert scheduler.run_once() == 1
    normal = downloads.get_download_request(normal_id)
    skipped = downloads.get_download_request(protected_id)
    assert normal is not None and normal["local_import_status"] == "completed"
    assert skipped is not None and skipped["local_import_status"] == "skipped"
    assert not skipped["local_import_target"]
    qb_writer.pause_torrents.assert_called_once_with(normal_torrent.hash)
    qb_writer.delete_torrents.assert_called_once_with(normal_torrent.hash, delete_files=False)
    assert protected.read_bytes() == b"protected"


@pytest.mark.parametrize("introduced", ["configured", "queued", "planned"])
def test_qb_import_cannot_consume_another_sources_archive(tmp_path, pipeline, monkeypatch, introduced):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "final"
    established = incoming / "established"
    source(incoming, archive)
    established.mkdir()
    video = established / "First.Movie.2026.mkv"
    video.write_bytes(b"already archived")
    seed = torrent(65, video.relative_to(incoming).as_posix())
    request_id = request(seed)
    qb_reader.list_torrents.return_value = [seed]

    def configure_peer():
        source(tmp_path / "peer", established, prefix="/qb-peer", enabled=False)

    if introduced == "configured":
        configure_peer()
    assert tracker.run_once() == 1
    if introduced == "queued":
        configure_peer()
    elif introduced == "planned":
        preview = scheduler.service.preview

        def plan_then_configure(*args, **kwargs):
            result = preview(*args, **kwargs)
            configure_peer()
            return result

        monkeypatch.setattr(scheduler.service, "preview", plan_then_configure)
    assert scheduler.run_once() == 0
    row = downloads.get_download_request(request_id)
    assert row is not None
    if introduced == "configured":
        assert row["local_import_status"] == "skipped" and not row["local_import_target"]
        assert media.list_local_media_tasks() == []
    else:
        (task,) = media.list_local_media_tasks()
        assert task.status == "failed" and "归档目录重叠" in task.error
        assert media.list_local_media_operation_steps(task.id) == []
    assert video.read_bytes() == b"already archived"
    assert list(archive.rglob("*.mkv")) == []
    qb_writer.pause_torrents.assert_not_called()
    qb_writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("layout", ["one-way", "cycle"])
def test_repeated_batch_scan_does_not_pick_up_a_configured_archive(tmp_path, pipeline, layout):
    _, scheduler, _, _ = pipeline
    first, second, final = (tmp_path / name for name in ("first", "second", "final"))
    original = first / "First.Movie.2026.mkv"
    source(first, second, enabled=False)
    source(second, final if layout == "one-way" else first, enabled=False)
    original.write_bytes(b"video")
    scan = scheduler.enqueue_manual_scan_candidates(silent=True)
    assert scan["queued_count"] == (1 if layout == "one-way" else 0)
    assert scheduler.run_once() == (1 if layout == "one-way" else 0)
    assert scheduler.enqueue_manual_scan_candidates(silent=True)["queued_count"] == 0
    assert scheduler.run_once() == 0
    preserved_root = second if layout == "one-way" else first
    (preserved,) = preserved_root.rglob("*.mkv")
    assert preserved.read_bytes() == b"video"
    assert list(final.rglob("*.mkv")) == []


def test_batch_scan_rechecks_an_archive_configured_during_discovery(tmp_path, pipeline, monkeypatch):
    _, scheduler, _, _ = pipeline
    incoming, final = tmp_path / "incoming", tmp_path / "final"
    source(incoming, final, enabled=False)
    archive = incoming / "newly-configured"
    archive.mkdir()
    video = archive / "First.Movie.2026.mkv"
    video.write_bytes(b"archive")
    discover = scheduler._source_candidates

    def discover_then_configure(selected_source):
        result = discover(selected_source)
        source(tmp_path / "peer", archive, prefix="/other", enabled=False)
        return result

    monkeypatch.setattr(scheduler, "_source_candidates", discover_then_configure)
    result = scheduler.enqueue_manual_scan_candidates(silent=True)
    assert result["queued_count"] == 0 and not result["task_ids"]
    assert result["sources"][0]["skipped"] and "归档目录重叠" in result["sources"][0]["reason"]
    assert video.read_bytes() == b"archive" and not list(final.iterdir())


def test_queued_tasks_cannot_run_after_restart_with_in_place_configuration(tmp_path, pipeline):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming = tmp_path / "downloads"
    library = tmp_path / "library"
    source_id = source(incoming, library)
    qb_video = incoming / "First.Movie.2026.mkv"
    scan_video = incoming / "Drama.Show.S01E03.mkv"
    qb_video.write_bytes(b"tracked")
    scan_video.write_bytes(b"batch")
    completed = torrent(6, qb_video.name)
    request_id = request(completed)
    qb_reader.list_torrents.return_value = [completed]
    assert tracker.run_once() == 1
    scan = scheduler.enqueue_manual_scan_candidates(silent=True)
    assert scan["queued_count"] == 1 and scan["reused_count"] == 1
    restore_legacy_same_root(source_id, incoming)
    db.init_db()
    restarted = LocalMediaScheduler(service=scheduler.service, qb_factory=scheduler.qb_factory)

    with patch.object(restarted.service, "execute_task", wraps=restarted.service.execute_task) as execute:
        assert restarted.run_once() == 0
        execute.assert_not_called()

    for task_id in scan["task_ids"]:
        task = media.get_local_media_task(task_id)
        assert task is not None and task.status == "failed"
        assert "预览" in task.error and "确认" in task.error
        assert media.list_local_media_task_items(task_id) == []
    row = downloads.get_download_request(request_id)
    assert row is not None and row["local_import_status"] == "failed"
    assert qb_video.read_bytes() == b"tracked"
    assert scan_video.read_bytes() == b"batch"
    assert list(library.iterdir()) == []
    qb_writer.pause_torrents.assert_not_called()


def test_retry_of_linked_qb_task_cannot_overlap_a_new_manual_scan(tmp_path, pipeline, monkeypatch):
    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    source(incoming, library)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"tracked download")
    seed = torrent(746, video.name)
    request_id = request(seed)
    reader.list_torrents.return_value = [seed]
    assert tracker.run_once() == 1
    original, = media.list_local_media_tasks()
    with patch.object(scheduler, "qb_factory", side_effect=OSError("qB temporarily unavailable")):
        assert scheduler.run_once() == 0
    failed = media.get_local_media_task(original.id)
    receipt = downloads.get_download_request(request_id)
    assert failed is not None and receipt is not None
    assert failed.status == receipt["local_import_status"] == "failed"
    assert receipt["local_import_target"] == f"local-media-task:{original.id}"

    monkeypatch.setattr(local_media_tasks, "get_local_media_service", lambda: scheduler.service)
    selection = {"tmdb_id": "11", "media_type": "movie"}
    prepared = local_media_tasks.prepare_local_task_retry(original.id, **selection)
    assert prepared["fields"]["preview_digest"].startswith("preview:")

    batch = scheduler.enqueue_manual_scan_candidates(silent=True)
    competitor_id, = batch["task_ids"]
    assert batch["queued_count"] == 1 and competitor_id != original.id
    monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: scheduler)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-overlapping-retry")
    app.include_router(local_media_api.router)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="offline-overlapping-retry"))
        return {"ok": True}

    with TestClient(app) as web:
        assert web.post("/__fixture_login").status_code == 200
        url = f"/api/local-media/tasks/{original.id}/retry"
        headers = {"X-CSRF-Token": "offline-overlapping-retry"}
        response = web.post(url, headers=headers, json={})
        db.init_db()
        waiting = media.list_waiting_local_media_tasks()
        assert (response.status_code, [task.id for task in waiting]) == (409, [competitor_id])
        assert f"#{competitor_id}" in response.text
        with pytest.raises(media.LocalMediaTaskChanged, match=f"#{competitor_id}"):
            local_media_tasks.retry_local_task(original.id, expected_fingerprint=prepared["fingerprint"], **selection)
        assert media.get_local_media_task(original.id) == failed
        current_receipt = downloads.get_download_request(request_id)
        assert current_receipt is not None and dict(current_receipt) == dict(receipt)
        assert not media.list_local_media_operation_steps(original.id)
        assert not media.list_local_media_operation_steps(competitor_id)
        writer.pause_torrents.assert_not_called()

        # 批扫本次在写入前结束后，原下载即可在自己的任务上继续。
        with patch.object(scheduler.service, "preview", side_effect=OSError("temporary metadata failure")):
            assert scheduler.run_once() == 0
        assert web.post(url, headers=headers, json={}).status_code == 200

    db.init_db()
    restarted = LocalMediaScheduler(service=scheduler.service, qb_factory=scheduler.qb_factory)
    assert restarted.run_once() == 1
    done = downloads.get_download_request(request_id)
    assert done is not None and done["local_import_status"] == "completed"
    assert done["local_import_target"] == receipt["local_import_target"]
    step, = media.list_local_media_operation_steps(original.id)
    assert step["status"] == "completed" and Path(step["target_path"]).read_bytes() == b"tracked download"
    assert not video.exists() and not media.list_local_media_operation_steps(competitor_id)
    writer.pause_torrents.assert_called_once_with(seed.hash)
    writer.delete_torrents.assert_called_once_with(seed.hash, delete_files=False)


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("change", ["in_place", "prefix"])
def test_qb_admission_rejects_configuration_change_before_binding_a_manual_task(
    tmp_path, pipeline, monkeypatch, linked, change,
):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming = tmp_path / "downloads"
    library = tmp_path / "library"
    source_id = source(incoming, library)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"manual")
    completed = torrent(7, video.name)
    request_id = request(completed) if linked else None
    before = []
    operation = "create_and_link_qb_local_media_task" if linked else "admit_local_media_task"
    admit = getattr(media, operation)

    def change_source(*args, **kwargs):
        in_place = change == "in_place"
        media.save_local_media_source_bundle(
            source_id=source_id, name=incoming.name, qb_profile="configured:qb",
            qb_path_prefix="/qb" if in_place else "/new-prefix",
            local_root=str(incoming), enabled=not in_place, media_type="auto", mode="move",
            targets=[{"category": "default", "path": str(incoming if in_place else library)}],
        )
        # Web 确认端在同一目录创建任务，准入不得把下载的归属塞给这条记录。
        inspection = scheduler.service.inspect_source("admin", source_id, video)
        planned = scheduler.service.preview("admin", inspection["inspection_id"])
        assert planned["status"] == "planned"
        manual_id = scheduler.service.create_manual_task(
            "admin", inspection["inspection_id"], preview_digest=planned["preview_digest"],
        )
        before.append(media.get_local_media_task(manual_id))
        return admit(*args, **kwargs)

    monkeypatch.setattr(media, operation, change_source)
    if linked:
        qb_reader.list_torrents.return_value = [completed]
        assert tracker.run_once() == 1
        assert request_id is not None
        row = downloads.get_download_request(request_id)
        assert row is not None and not row["local_import_target"]
        assert row["local_import_status"] == "failed"
        assert "变化" in row["local_import_error"]
    else:
        with pytest.raises(media.LocalMediaSourceChanged):
            scheduler.enqueue_completed_torrent(completed)

    assert len(before) == 1 and before[0] is not None
    assert media.list_local_media_tasks() == before
    assert video.read_bytes() == b"manual"
    qb_writer.pause_torrents.assert_not_called()


@pytest.mark.parametrize("observation", ["same", "timeout", "readded", "removed"])
def test_download_issue_retry_keeps_the_original_qb_identity(tmp_path, pipeline, monkeypatch, observation):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming, library = tmp_path / "downloads", tmp_path / "library"
    source_id = source(incoming, library, prefix="/old-qb")
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original video")
    original = torrent(250, video.name)
    request_id = request(original)
    qb_reader.list_torrents.return_value = [original]

    assert tracker.run_once() == 1
    first = downloads.get_download_request(request_id)
    assert first is not None and first["qb_status"] == "completed"
    assert first["local_import_status"] == "failed"
    assert not first["local_import_target"] and media.list_local_media_tasks() == []
    assert media.update_local_media_source(source_id, qb_path_prefix="/qb")

    current = replace(original, added_on=original.added_on + 60) if observation == "readded" else original
    qb_reader.list_torrents.return_value = [] if observation == "removed" else [current]
    if observation == "timeout":
        qb_reader.list_torrents.side_effect = TimeoutError("qB list temporarily unavailable")

    def retire(torrent_hash, *, delete_files):
        assert not delete_files
        assert torrent_hash == original.hash and current.added_on == original.added_on
        qb_reader.list_torrents.return_value.clear()
        return True

    qb_writer.delete_torrents.side_effect = retire
    monkeypatch.setattr(download_tracker, "get_download_tracker", lambda: tracker)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-qb-import")
    app.include_router(downloads_api.router)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="qb-import"))
        return {"ok": True}

    with TestClient(app) as web:
        assert web.post("/__fixture_login").status_code == 200
        result = web.post(f"/api/downloads/issues/{request_id}/retry-local-import",
                          headers={"X-CSRF-Token": "qb-import"})
        assert result.status_code == 200 and result.json()["local_import_status"] == "pending"
        assert tracker.run_once() == 1
        if observation == "timeout":
            deferred = downloads.get_download_request(request_id)
            assert deferred is not None and deferred["local_import_status"] == "pending"
            assert not deferred["local_import_target"] and media.list_local_media_tasks() == []
            assert scheduler.run_once() == 0 and video.exists()
            qb_reader.list_torrents.side_effect = None
            assert tracker.run_once() == 1

        if observation in {"readded", "removed"}:
            assert scheduler.run_once() == 0 and media.list_local_media_tasks() == []
            final = downloads.get_download_request(request_id)
            assert final is not None and final["local_import_status"] == "failed"
            assert not final["local_import_target"] and "原 qB" in final["local_import_error"]
            assert video.read_bytes() == b"original video" and not list(library.rglob("*.mkv"))
            qb_writer.pause_torrents.assert_not_called()
            qb_writer.delete_torrents.assert_not_called()
        else:
            assert scheduler.run_once() == 1
            task, = media.list_local_media_tasks()
            final = downloads.get_download_request(request_id)
            assert task.status == "completed" and final is not None
            assert final["local_import_status"] == "completed" and not video.exists()
            step, = media.list_local_media_operation_steps(task.id)
            assert Path(step["target_path"]).read_bytes() == b"original video"
            assert task.qb_identity == final["qb_completion_identity"]
            qb_writer.pause_torrents.assert_called_once()
            qb_writer.delete_torrents.assert_called_once_with(original.hash, delete_files=False)

    assert final["qb_completion_identity"] == first["qb_completion_identity"] == qb_torrent_identity(
        original, qb_writer.url,
    )
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM download_requests").fetchone()[0] == 1


@pytest.mark.parametrize("already_linked", [False, True])
def test_v48_qb_completion_uses_only_original_identity_evidence(tmp_path, pipeline, already_linked):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming, library = tmp_path / "downloads", tmp_path / "library"
    source(incoming, library)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"legacy")
    completed = torrent(251, video.name)
    qb_reader.list_torrents.return_value = [completed]
    old_task = None
    if already_linked:
        request_id = request(completed)
        assert tracker.run_once() == 1
        old_task, = media.list_local_media_tasks()
        assert old_task.qb_identity == qb_torrent_identity(completed, qb_writer.url)
    else:
        request_id = request(completed, status="completed", qb_status="completed",
                             local_import_status="pending", qb_content_path=completed.content_path)
    with db.get_conn() as conn:
        conn.execute("ALTER TABLE download_requests DROP COLUMN qb_completion_identity")
        conn.execute("PRAGMA user_version=48")
    db.init_db()
    with db.get_conn() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION

    if old_task is not None:
        assert scheduler.enqueue_completed_torrent(
            completed, wake=False, request_id=request_id, qb_url=qb_writer.url,
        ) == old_task.id
        qb_reader.list_torrents.side_effect = TimeoutError("tracker temporarily unavailable")
        assert tracker.run_once() == 1 and scheduler.run_once() == 1
        continued, = media.list_local_media_tasks()
        assert continued.id == old_task.id and continued.qb_identity == old_task.qb_identity
        assert continued.status == "completed" and not video.exists()
        assert next(library.rglob("*.mkv")).read_bytes() == b"legacy"
        qb_writer.delete_torrents.assert_called_once_with(completed.hash, delete_files=False)
    else:
        assert tracker.run_once() == 1 and scheduler.run_once() == 0
        assert video.read_bytes() == b"legacy" and media.list_local_media_tasks() == []
        qb_writer.pause_torrents.assert_not_called()
        qb_writer.delete_torrents.assert_not_called()
    row = downloads.get_download_request(request_id)
    assert row is not None and not row["qb_completion_identity"]
    if old_task is not None:
        assert row["local_import_status"] == "completed"
        assert row["local_import_target"] == f"local-media-task:{old_task.id}"
    else:
        assert row["local_import_status"] == "failed" and not row["local_import_target"]
        assert "完成记录缺少原 qB" in row["local_import_error"]


def test_atomic_first_link_rejects_different_completed_qb_instance(tmp_path, pipeline):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming, library = tmp_path / "downloads", tmp_path / "library"
    source_id = source(incoming, library, prefix="/old-qb")
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"same hash, different instance")
    original = torrent(252, video.name)
    request_id = request(original)
    qb_reader.list_torrents.return_value = [original]
    assert tracker.run_once() == 1
    assert media.update_local_media_source(source_id, qb_path_prefix="/qb")
    assert downloads.retry_download_local_import(request_id)

    replacement = replace(original, added_on=original.added_on + 60)
    # 绕过 Tracker 入口，验证真实入队事务仍拒绝不符合下载完成证据的任务。
    with pytest.raises(ValueError, match="入库状态已变化"):
        scheduler.enqueue_completed_torrent(replacement, request_id=request_id, qb_url=qb_writer.url)
    row = downloads.get_download_request(request_id)
    assert row is not None and row["local_import_status"] == "pending"
    assert not row["local_import_target"] and media.list_local_media_tasks() == []
    assert video.exists() and scheduler.run_once() == 0
    qb_writer.pause_torrents.assert_not_called()
    qb_writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("qb_still_lists_torrent", [True, False])
def test_tracker_waits_when_a_previously_completed_torrent_is_checking(
    tmp_path, pipeline, qb_still_lists_torrent,
):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming = tmp_path / "downloads"
    library = tmp_path / "library"
    source(incoming, library)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"checking")
    completed = torrent(8, video.name)
    request_id = request(completed, status="completed", qb_status="completed",
                         local_import_status="pending", qb_content_path=completed.content_path,
                         qb_completion_identity=qb_torrent_identity(completed, qb_writer.url))
    qb_reader.list_torrents.return_value = [replace(completed, state="checkingUP")]

    assert tracker.run_once() == 1
    assert scheduler.run_once() == 0
    assert media.list_local_media_tasks() == []
    assert video.read_bytes() == b"checking"
    qb_writer.pause_torrents.assert_not_called()
    pending = downloads.get_download_request(request_id)
    assert pending is not None and pending["local_import_status"] == "pending"
    assert pending["qb_content_path"] == completed.content_path

    qb_reader.list_torrents.return_value = [completed] if qb_still_lists_torrent else []
    assert tracker.run_once() == 1
    assert scheduler.run_once() == int(qb_still_lists_torrent)
    row = downloads.get_download_request(request_id)
    assert row is not None
    if qb_still_lists_torrent:
        assert row["local_import_status"] == "completed"
    else:
        assert row["local_import_status"] == "failed"
        assert "查不到原 qB 下载任务" in row["local_import_error"]
        assert not row["local_import_target"] and media.list_local_media_tasks() == []
        assert video.read_bytes() == b"checking"
        qb_writer.pause_torrents.assert_not_called()
        qb_writer.delete_torrents.assert_not_called()



@pytest.mark.parametrize("stop_result", ["delayed", "never", "new_instance", "new_path"])
def test_qb_writer_waits_for_the_original_seed_to_stop(tmp_path, pipeline, monkeypatch, stop_result):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    release = incoming / "Release"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    subtitle = video.with_suffix(".zh.ass")
    video.write_bytes(b"seed video")
    subtitle.write_bytes(b"seed subtitle")
    finished = replace(torrent(47, release.name), state="stalledUP")
    rid = request(finished)
    reader.list_torrents.return_value = [finished]
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    elapsed = 0.0

    def sleep(delay):
        nonlocal elapsed
        elapsed += delay

    def list_torrents():
        if not writer.pause_torrents.called or elapsed < 1:
            assert video.exists() and subtitle.exists()
            return [finished]
        if stop_result == "delayed":
            return [replace(finished, state="stoppedUP")]
        if stop_result == "new_instance":
            return [replace(finished, state="stoppedUP", added_on=finished.added_on + 1)]
        if stop_result == "new_path":
            return [replace(finished, state="stoppedUP", content_path="/qb/Another.Movie.mkv")]
        assert video.exists() and subtitle.exists()
        return [finished]

    clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep, time=local_media_service.time.time)
    monkeypatch.setattr(local_media_service, "time", clock)
    writer.list_torrents.side_effect = list_torrents
    assert scheduler.run_once() == 1

    receipt = downloads.get_download_request(rid)
    saved = media.get_local_media_task(task.id)
    steps = media.list_local_media_operation_steps(task.id)
    assert receipt is not None and saved is not None
    assert elapsed >= 1
    writer.pause_torrents.assert_called_once_with(finished.hash)
    writer.resume_torrents.assert_not_called()
    if stop_result == "delayed":
        assert saved.status == receipt["local_import_status"] == "completed"
        assert len(steps) == 2 and all(step["status"] == "completed" for step in steps)
        assert next(archive.rglob("*.mkv")).read_bytes() == b"seed video"
        assert next(archive.rglob("*.ass")).read_bytes() == b"seed subtitle"
        writer.delete_torrents.assert_called_once_with(finished.hash, delete_files=False)
    else:
        if stop_result == "never":
            assert elapsed == pytest.approx(5)
            assert "暂停未生效" in saved.error
        else:
            assert "已变化" in saved.error or "路径" in saved.error
        assert saved.status == receipt["local_import_status"] == "requires_manual"
        assert not steps and not list(archive.rglob("*.mkv"))
        assert video.read_bytes() == b"seed video" and subtitle.read_bytes() == b"seed subtitle"
        writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("case", ["same_seed", "replacement", "source_changed", "already_stopped"])
def test_qb_compensates_an_accepted_stop_when_the_first_status_read_fails(tmp_path, pipeline, case):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original seed")
    seed = torrent(48, video.name)
    if case == "already_stopped":
        seed = replace(seed, state="stoppedUP")
    rid = request(seed)
    reader.list_torrents.return_value = [seed]
    assert tracker.run_once() == 1
    before, = media.list_local_media_tasks()
    original_list = writer.list_torrents.side_effect
    failed_read = False

    def list_torrents():
        after_stop = writer.pause_torrents.called or (
            case == "already_stopped" and writer.list_torrents.call_count == 1
        )
        if after_stop and not failed_read:
            fail_once()
        current, = original_list()
        return [replace(current, added_on=current.added_on + 1) if failed_read and case == "replacement" else current]

    def fail_once():
        nonlocal failed_read
        failed_read = True
        if case == "source_changed":
            video.write_bytes(b"external source change")
        raise TimeoutError("lost qB response after the stop")

    writer.list_torrents.side_effect = list_torrents
    assert scheduler.run_once() == 1
    saved, = media.list_local_media_tasks()
    receipt = downloads.get_download_request(rid)
    assert failed_read and receipt is not None
    assert saved.status == receipt["local_import_status"] == "requires_manual"
    assert not media.list_local_media_operation_steps(before.id)
    assert video.read_bytes() == (b"external source change" if case == "source_changed" else b"original seed")
    assert not list(archive.rglob("*.mkv"))
    writer.delete_torrents.assert_not_called()
    if case == "same_seed":
        writer.pause_torrents.assert_called_once_with(seed.hash)
        writer.resume_torrents.assert_called_once_with(seed.hash)
        assert original_list()[0].state == "uploading"
    else:
        writer.resume_torrents.assert_not_called()
        assert original_list()[0].state == "stoppedUP"
    if case == "already_stopped":
        writer.pause_torrents.assert_not_called()


@pytest.mark.parametrize("observed", ["stopped", "not_stopped", "replacement", "changed_manifest"])
def test_qb_reconciles_a_lost_stop_receipt_before_writing_files(tmp_path, pipeline, observed):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original seed")
    seed = torrent(48, video.name)
    rid = request(seed)
    reader.list_torrents.return_value = [seed]
    assert tracker.run_once() == 1
    original_stop = writer.pause_torrents.side_effect
    original_files = writer.get_torrent_files.side_effect

    def files_for(qb_hash):
        if observed == "changed_manifest" and writer.pause_torrents.called:
            return [TorrentFile(0, "Other.mkv", 23, 1.0)]
        return original_files(qb_hash)

    def lose_receipt(qb_hash):
        if observed != "not_stopped":
            original_stop(qb_hash)
        if observed == "replacement":
            reader.list_torrents.return_value = [replace(seed, added_on=seed.added_on + 1)]
        raise ReadTimeout("stop response lost")

    writer.pause_torrents.side_effect = lose_receipt
    writer.get_torrent_files.side_effect = files_for
    assert scheduler.run_once() == 1
    saved, = media.list_local_media_tasks()
    download = downloads.get_download_request(rid)
    assert download is not None and saved.status == download["local_import_status"] == "requires_manual"
    assert not media.list_local_media_operation_steps(saved.id)
    assert video.read_bytes() == b"original seed" and not list(archive.rglob("*.mkv"))
    writer.delete_torrents.assert_not_called()
    if observed == "stopped":
        writer.resume_torrents.assert_called_once_with(seed.hash)
        assert writer.list_torrents()[0].state == "uploading"
    else:
        writer.resume_torrents.assert_not_called()


@pytest.mark.parametrize("qb_state", ["missingFiles", "error"])
def test_cold_tracker_records_original_qb_error_and_rechecks_without_resubmitting(tmp_path, pipeline, qb_state):
    tracker, _scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"original seed")
    original = torrent(49, video.name)
    rid = request(original)
    reader.list_torrents.return_value = [original]
    with patch.object(tracker, "_start_local_import", side_effect=SystemExit), pytest.raises(SystemExit):
        tracker.run_once()
    assert not media.list_local_media_tasks()
    db.init_db()
    cold = DownloadTracker()
    reader.list_torrents.return_value = [replace(original, state=qb_state)]
    assert cold.run_once() == 1
    failed = downloads.get_download_request(rid)
    assert failed is not None and failed["qb_status"] == "completed"
    assert failed["qb_completion_identity"] == qb_torrent_identity(original, writer.url)
    assert failed["local_import_status"] == "failed" and failed["local_import_completed_at"]
    assert ("文件缺失" if qb_state == "missingFiles" else "错误状态") in failed["local_import_error"]
    assert not failed["local_import_target"] and not media.list_local_media_tasks()
    assert downloads.can_retry_download_local_import(failed) and downloads.retry_download_local_import(rid)

    reader.list_torrents.return_value = [original]
    for _ in range(3):
        cold.run_once()
    linked = downloads.get_download_request(rid)
    task, = media.list_local_media_tasks()
    assert linked is not None and linked["local_import_target"] == f"local-media-task:{task.id}"
    assert linked["qb_completion_identity"] == failed["qb_completion_identity"] == task.qb_identity
    assert not media.list_local_media_operation_steps(task.id) and video.read_bytes() == b"original seed"
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("drift", [
    "checking", "downloading", "path", "unidentified", "new_instance", "downloader", "historical", "pause",
])
def test_qb_writer_and_retry_reject_a_torrent_that_is_no_longer_safe(tmp_path, pipeline, drift):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming, library = tmp_path / "downloads", tmp_path / "library"
    source(incoming, library)
    video = incoming / "First.Movie.2026.mkv"
    video.write_bytes(b"episode")
    completed = torrent(40, video.name)
    request_id = request(completed)
    qb_reader.list_torrents.return_value = [completed]
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    assert task.status == "waiting_stable"
    assert task.qb_identity
    current = {
        "checking": replace(completed, state="checkingUP"),
        "downloading": replace(completed, state="downloading", progress=0.83),
        "path": replace(completed, content_path="/qb/Another.Movie.mkv"),
        "unidentified": replace(completed, added_on=0),
        "new_instance": replace(completed, added_on=completed.added_on + 60),
        "downloader": completed,
        "historical": completed,
        "pause": completed,
    }[drift]
    if drift == "new_instance":
        db.init_db()
        with pytest.raises(ValueError, match="不同的 qB 种子实例"):
            scheduler.enqueue_completed_torrent(current, qb_url=qb_writer.url)
    if drift == "downloader":
        qb_writer.url = "http://replacement.invalid"
    if drift == "historical":
        with db.get_conn() as conn:
            conn.execute("ALTER TABLE local_media_tasks DROP COLUMN qb_identity")
            conn.execute("PRAGMA user_version=47")
        db.init_db()
        historical = media.get_local_media_task(task.id)
        assert historical is not None and not historical.qb_identity and historical.qb_hash == task.qb_hash
        with db.get_conn() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    qb_writer.list_torrents.side_effect = lambda: [current]
    assert scheduler.run_once() == 1
    for attempt in range(2):
        saved = media.get_local_media_task(task.id)
        row = downloads.get_download_request(request_id)
        assert saved is not None and saved.status == "requires_manual" and row is not None
        assert row["local_import_status"] == "requires_manual"
        assert video.read_bytes() == b"episode" and not list(library.rglob("*.mkv"))
        assert media.list_local_media_operation_steps(task.id) == []
        qb_writer.delete_torrents.assert_not_called()
        assert qb_writer.pause_torrents.call_count == (attempt + 1 if drift == "pause" else 0)
        if attempt == 0:
            retry = local_media_tasks.prepare_local_task_retry(task.id)
            assert local_media_tasks.retry_local_task(task.id, expected_fingerprint=retry["fingerprint"])["ok"]
            assert scheduler.run_once() == 1


@pytest.mark.parametrize("change", ["resumed", "replaced", "path", "downloading"])
def test_qb_retirement_revalidates_after_archive_commit(tmp_path, pipeline, monkeypatch, change):
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming, library = tmp_path / "downloads", tmp_path / "library"
    source(incoming, library)
    release = incoming / "First.Movie.2026"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    video.write_bytes(b"episode")
    junk = release / "desktop.ini"
    junk.write_bytes(b"keep for the current torrent")
    completed = torrent(41, release.name)
    request(completed)
    qb_reader.list_torrents.return_value = [completed]
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    execute = LocalMoveTransaction.execute

    def change_after_move(transaction, plans):
        result = execute(transaction, plans)
        current = {
            "resumed": completed,
            "replaced": replace(completed, state="stoppedUP", added_on=2),
            "path": replace(completed, state="pausedUP", content_path="/qb/Other"),
            "downloading": replace(completed, state="downloading", progress=.83),
        }[change]
        qb_writer.list_torrents.side_effect = lambda: [current]
        return result

    monkeypatch.setattr(LocalMoveTransaction, "execute", change_after_move)
    assert scheduler.run_once() == 1
    saved = media.get_local_media_task(task.id)
    assert saved is not None and saved.status == "completed"
    assert "qB 任务移除失败" in saved.warning
    assert not video.exists() and next(library.rglob("*.mkv")).read_bytes() == b"episode"
    assert junk.read_bytes() == b"keep for the current torrent"
    qb_writer.delete_torrents.assert_not_called()
    qb_writer.resume_torrents.assert_not_called()
    with pytest.raises(local_media_service.LocalMediaServiceError, match="只有失败或待人工确认"):
        local_media_tasks.prepare_local_task_retry(task.id)


@pytest.mark.parametrize("previous_result", [
    "still_present", "already_removed", "legacy", "seed_replaced", "target_replaced", "delayed", "retry_delayed",
])
def test_completed_qb_archive_exposes_a_retirement_only_retry(tmp_path, pipeline, monkeypatch, previous_result):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    release = incoming / "Release"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    video.write_bytes(b"original video")
    junk = release / "desktop.ini"
    junk.write_bytes(b"keep the source file")
    seed = torrent(419, release.name)
    rid = request(seed)
    reader.list_torrents.return_value = [seed]

    def lost_delete(*_args, **_kwargs):
        if previous_result == "delayed":
            return True
        if previous_result == "already_removed":
            reader.list_torrents.return_value = []
        raise ReadTimeout("delete response lost")

    writer.delete_torrents.side_effect = lost_delete
    assert tracker.run_once() == scheduler.run_once() == 1
    db.init_db()
    saved, = media.list_local_media_tasks()
    items = [dict(row) for row in media.list_local_media_task_items(saved.id)]
    steps = [dict(row) for row in media.list_local_media_operation_steps(saved.id)]
    target = Path(steps[0]["target_path"])
    assert len(steps) == 1 and steps[0]["status"] == "completed"
    assert target.read_bytes() == b"original video" and not video.exists()
    download = downloads.get_download_request(rid)
    assert download is not None and saved.status == download["local_import_status"] == "completed"

    if previous_result == "delayed":
        assert "已受理" in saved.warning and junk.exists()
    if previous_result == "legacy":
        media.update_local_media_task(
            saved.id, rules_snapshot=local_media_service.public_local_media_rules_snapshot(saved.rules_snapshot),
        )
    if previous_result == "seed_replaced":
        reader.list_torrents.return_value = [replace(seed, added_on=seed.added_on + 1, state="stoppedUP")]
    if previous_result == "target_replaced":
        copied = target.with_suffix(".new")
        copied.write_bytes(b"new content")
        copied.replace(target)

    writer.delete_torrents.side_effect = lambda *_args, **_kwargs: reader.list_torrents.return_value.clear()
    if previous_result == "retry_delayed":
        writer.delete_torrents.side_effect = lambda *_args, **_kwargs: True
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-qb-retirement")
    app.include_router(local_media_api.router)
    monkeypatch.setattr(local_media_api, "get_local_media_service", lambda: scheduler.service)
    monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: scheduler)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="offline-retirement"))
        return {"ok": True}

    detail = f"/api/local-media/tasks/{saved.id}"
    headers = {"X-CSRF-Token": "offline-retirement"}
    with TestClient(app) as web:
        assert web.post(f"{detail}/retry-qb-removal").status_code in {401, 403}
        assert web.post("/__fixture_login").status_code == 200
        task_detail = web.get(detail).json()["task"]
        assert task_detail["qb_retirement_retryable"] and task_detail["status"] == "completed"
        assert "local_media_archive_receipt" not in task_detail["rules_snapshot"]
        assert web.post(f"{detail}/retry", headers=headers, json={}).status_code == 409
        if previous_result == "delayed":
            reader.list_torrents.return_value.clear()
        result = web.post(f"{detail}/retry-qb-removal", headers=headers, json={})
        if previous_result == "retry_delayed":
            assert result.status_code == 202 and result.json()["qb_removed"] is False
            pending = web.get(detail).json()["task"]
            assert pending["qb_retirement_retryable"] and "已受理" in pending["warning"]
            assert "移除失败" not in pending["warning"]
            reader.list_torrents.return_value.clear()
            result = web.post(f"{detail}/retry-qb-removal", headers=headers, json={})
        if previous_result in {"seed_replaced", "target_replaced"}:
            assert result.status_code >= 400
            assert web.get(detail).json()["task"]["qb_retirement_retryable"]
        else:
            assert result.json() == {"task_id": saved.id, "status": "completed", "qb_removed": True}
            assert not web.get(detail).json()["task"]["qb_retirement_retryable"]
            assert web.post(f"{detail}/retry-qb-removal", headers=headers).status_code == 409

    assert writer.delete_torrents.call_args_list == [call(seed.hash, delete_files=False)] * (
        2 if previous_result in {"still_present", "legacy", "retry_delayed"} else 1
    )
    writer.pause_torrents.assert_called_once_with(seed.hash)
    writer.resume_torrents.assert_not_called()
    assert [dict(row) for row in media.list_local_media_task_items(saved.id)] == items
    assert [dict(row) for row in media.list_local_media_operation_steps(saved.id)] == steps
    after = media.get_local_media_task(saved.id)
    assert after is not None and after.operation_token == saved.operation_token
    download_after = downloads.get_download_request(rid)
    assert download_after is not None and download_after["local_import_status"] == "completed"
    assert not video.exists() and junk.read_bytes() == b"keep the source file"
    assert target.read_bytes() == (b"new content" if previous_result == "target_replaced" else b"original video")


def test_same_root_requires_the_independent_web_preview_to_confirm(tmp_path, pipeline, monkeypatch):
    _, scheduler, _, qb_writer = pipeline
    root = tmp_path / "already-in-library"
    source_id = source(root, tmp_path / "previous-library", enabled=False)
    video = root / "First.Movie.2026.mkv"
    video.write_bytes(b"manual")
    old_task_id, _ = media.admit_local_media_task(source_id, "", str(video), trigger="scan")
    media.update_local_media_task(old_task_id, status="requires_manual")
    captured = scheduler.enqueue_manual_scan_candidates(silent=True, capture_results=True)
    assert captured["task_ids"] == [old_task_id]
    restore_legacy_same_root(source_id, root)
    # 旧批次候选卡无法替代本次针对单条媒体的文件预览。
    with patch.object(scheduler.service, "preview", wraps=scheduler.service.preview) as preview_call:
        assert scheduler.take_captured_task_result(old_task_id) is None
        preview_call.assert_not_called()

    monkeypatch.setattr(local_media_api, "require_api_login", Mock())
    monkeypatch.setattr(local_media_api, "get_local_media_service", lambda: scheduler.service)
    monkeypatch.setattr(local_media_api, "notify_local_media_task", Mock())
    web_request = Mock()
    inspection = local_media_api.inspect_path(web_request, {"source_id": source_id, "path": str(video)})
    assert isinstance(inspection, dict)
    selection = {"inspection_id": inspection["inspection_id"]}
    preview = local_media_api.preview_media(web_request, selection)
    assert isinstance(preview, dict) and preview["status"] == "planned"
    target = Path(preview["plans"][0]["target_path"])
    assert target.is_relative_to(root)
    rejected = local_media_api.execute_media(web_request, {**selection, "preview_digest": "wrong"})
    assert isinstance(rejected, JSONResponse) and rejected.status_code == 400
    assert video.read_bytes() == b"manual" and not target.exists()

    result = local_media_api.execute_media(web_request, {**selection, "preview_digest": preview["preview_digest"]})
    assert isinstance(result, dict)
    assert result["status"] == "completed" and result["task_id"] == old_task_id
    assert result["moved"] == [str(target)]
    assert target.read_bytes() == b"manual" and not video.exists()
    qb_writer.pause_torrents.assert_not_called()


@pytest.mark.parametrize("trigger", ["scan", "qb_completed"])
def test_confirmed_retry_can_run_in_place_with_its_historical_trigger(tmp_path, pipeline, monkeypatch, trigger):
    _, scheduler, _, qb_writer = pipeline
    root = tmp_path / "changed-to-in-place"
    previous_library = tmp_path / "previous-library"
    source_id = source(root, previous_library)
    video = root / "First.Movie.2026.mkv"
    video.write_bytes(b"retry")
    qb_hash = "a" * 40 if trigger == "qb_completed" else ""
    identity = ""
    if qb_hash:
        original_torrent = replace(torrent(90, video.name), hash=qb_hash)
        identity = qb_torrent_identity(original_torrent, qb_writer.url)
        qb_writer.list_torrents.side_effect = lambda: [] if qb_writer.delete_torrents.called else [
            replace(original_torrent, state="stoppedUP" if qb_writer.pause_torrents.called else "uploading")
        ]
    task_id, _ = media.admit_local_media_task(source_id, qb_hash, str(video), trigger=trigger, qb_identity=identity)
    media.update_local_media_task(task_id, status="failed")
    media.save_local_media_source_bundle(
        source_id=source_id, name=root.name, qb_profile="configured:qb", qb_path_prefix="/qb",
        local_root=str(root), enabled=False, media_type="auto", mode="move",
        targets=[{"category": "default", "path": str(root)}],
    )
    monkeypatch.setattr(local_media_tasks, "get_local_media_service", lambda: scheduler.service)
    choices = {"media_type": "movie"}
    retry = local_media_tasks.prepare_local_task_retry(task_id, **choices)
    accepted = local_media_tasks.retry_local_task(
        task_id, expected_fingerprint=retry["fingerprint"], **choices,
    )
    assert accepted["ok"]
    queued = media.get_local_media_task(task_id)
    assert queued is not None and queued.trigger == trigger and queued.snapshot_digest.startswith("preview:")
    assert video.read_bytes() == b"retry"
    db.init_db()

    monkeypatch.setattr(local_media_scheduler, "resolve_local_media_organize_workers", lambda: 2)
    planning = []
    prepare = LocalMediaService.prepare_task

    def record_prepare(service, *args):
        result = prepare(service, *args)
        planning.append(result["status"])
        return result

    monkeypatch.setattr(LocalMediaService, "prepare_task", record_prepare)
    assert scheduler.run_once() == 1
    assert planning == ["planned"]
    task = media.get_local_media_task(task_id)
    assert task is not None and task.status == "completed" and task.trigger == trigger
    item, = media.list_local_media_task_items(task_id)
    target = Path(item["target_path"])
    assert target.is_relative_to(root)
    assert target.read_bytes() == b"retry" and not video.exists()
    assert list(previous_library.iterdir()) == []
    if qb_hash:
        qb_writer.pause_torrents.assert_called_once_with(qb_hash)
        qb_writer.delete_torrents.assert_called_once_with(qb_hash, delete_files=False)
    else:
        qb_writer.pause_torrents.assert_not_called()


@pytest.mark.parametrize("mapping", ["same-path", "explicit", "blank-peer", "missing-explicit", "remote-mount"])
def test_qb_import_prefers_real_and_explicit_paths_over_save_directory_inference(tmp_path, pipeline, mapping):
    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    release = "Example.Release"
    save_path = incoming / "Category"
    real = save_path / release
    wrong = incoming / release
    prefix = str(incoming) if mapping in {"explicit", "blank-peer", "missing-explicit"} else ""
    source_id = source(incoming, library, prefix=prefix)
    peer_target = tmp_path / "peer-library"
    if mapping in {"blank-peer", "missing-explicit"}:
        peer_root = tmp_path / "peer"
        source(peer_root, peer_target, prefix="")
        wrong = peer_root / release
    qb_content_path = real
    if mapping == "remote-mount":
        real, wrong = wrong, incoming / "Different.Release"
        save_path = Path("/remote/qb/Category")
        qb_content_path = save_path / release
    names = ("First.Movie.2026.mkv", "First.Movie.2026.zh.ass", "desktop.ini")
    wrong.mkdir()
    for name in names:
        (wrong / name).write_bytes(f"other:{name}".encode())
    if mapping != "missing-explicit":
        real.mkdir(parents=True)
        for name in names:
            (real / name).write_bytes(f"download:{name}".encode())
    completed = replace(torrent(220, release), save_path=str(save_path), content_path=str(qb_content_path))
    rid = request(completed)
    reader.list_torrents.return_value = [completed]

    assert tracker.run_once() == 1
    if mapping == "missing-explicit":
        saved = downloads.get_download_request(rid)
        assert saved is not None and saved["local_import_status"] == "pending"
        assert "路径不存在" in saved["local_import_error"]
        assert media.list_local_media_tasks() == [] and scheduler.run_once() == 0
        writer.pause_torrents.assert_not_called()
        writer.delete_torrents.assert_not_called()
    else:
        task, = media.list_local_media_tasks()
        assert task.source_id == source_id and Path(task.content_path) == real
        assert scheduler.run_once() == 1
        saved = downloads.get_download_request(rid)
        assert saved is not None and saved["local_import_status"] == "completed"
        steps = media.list_local_media_operation_steps(task.id)
        assert len(steps) == 2 and all(step["status"] == "completed" for step in steps)
        for step in steps:
            original, destination = Path(step["source_path"]), Path(step["target_path"])
            assert original.parent == real and destination.is_relative_to(library)
            assert destination.read_bytes() == f"download:{original.name}".encode()
        assert all(not (real / name).exists() for name in names)
        writer.delete_torrents.assert_called_once_with(completed.hash, delete_files=False)
    assert all((wrong / name).read_bytes() == f"other:{name}".encode() for name in names)
    assert not list(peer_target.rglob("*.mkv"))


def test_qb_writer_rechecks_queued_save_directory_mapping_when_a_source_is_declared(tmp_path, pipeline):
    tracker, scheduler, reader, writer = pipeline
    peer, archive = tmp_path / "peer", tmp_path / "peer-library"
    peer_id = source(peer, archive, prefix="")
    wrong = peer / "Release"
    incoming = tmp_path / "incoming"
    actual = incoming / "Category" / "Release"
    filename = "First.Movie.2026.mkv"
    for root, content in ((wrong, b"other local bytes"), (actual, b"qB payload")):
        root.mkdir(parents=True)
        (root / filename).write_bytes(content)
    finished = replace(torrent(221, "Release"), content_path=str(actual), save_path=str(actual.parent))
    rid = request(finished)
    reader.list_torrents.return_value = [finished]
    assert tracker.run_once() == 1
    queued, = media.list_local_media_tasks()
    assert queued.source_id == peer_id and Path(queued.content_path) == wrong

    source(incoming, tmp_path / "library", prefix=str(incoming))
    assert scheduler.run_once() == 1
    task = media.get_local_media_task(queued.id)
    receipt = downloads.get_download_request(rid)
    assert task is not None and receipt is not None
    assert task.status == receipt["local_import_status"] == "requires_manual"
    assert "路径" in task.error and not media.list_local_media_operation_steps(queued.id)
    assert (wrong / filename).read_bytes() == b"other local bytes"
    assert (actual / filename).read_bytes() == b"qB payload" and not list(archive.rglob("*.mkv"))
    writer.pause_torrents.assert_not_called()
    writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize(("phase", "drift"), [
    ("verifying", False), ("refreshing", False), ("verifying", True),
])
def test_confirmed_postwrite_retry_keeps_the_same_file_commit_and_resumes_closeout(
    tmp_path, pipeline, monkeypatch, phase, drift,
):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source(incoming, archive)
    release = incoming / "Release"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    subtitle = video.with_suffix(".zh.ass")
    video.write_bytes(b"original video")
    subtitle.write_bytes(b"original subtitle")
    junk = release / "desktop.ini"
    junk.write_bytes(b"original release note")
    finished = torrent(391, release.name)
    rid = request(finished)
    reader.list_torrents.return_value = [finished]

    def remove(expected, *, delete_files):
        assert expected == finished.hash and not delete_files
        reader.list_torrents.return_value = []

    writer.delete_torrents.side_effect = remove
    assert tracker.run_once() == 1
    admitted, = media.list_local_media_tasks()
    update = media.update_local_media_task

    def transient_database_error(*args, **kwargs):
        if kwargs.get("status") == phase:
            raise sqlite3.OperationalError("本地数据库暂时不可写")
        return update(*args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(media, "update_local_media_task", transient_database_error)
        assert scheduler.run_once() == 0
    db.init_db()
    saved = media.get_local_media_task(admitted.id)
    assert saved is not None and saved.status == "requires_manual" and "文件已完成移动" in saved.error
    old_receipt = downloads.get_download_request(rid)
    assert old_receipt is not None and old_receipt["local_import_status"] == "requires_manual"
    items = [dict(row) for row in media.list_local_media_task_items(admitted.id)]
    steps = [dict(row) for row in media.list_local_media_operation_steps(admitted.id)]
    assert len(items) == len(steps) == 2 and {row["status"] for row in steps} == {"completed"}
    destinations = {Path(row["source_path"]).name: Path(row["target_path"]) for row in steps}
    assert destinations[video.name].read_bytes() == b"original video" and not video.exists()
    assert destinations[subtitle.name].read_bytes() == b"original subtitle" and not subtitle.exists()

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-postwrite-retry")
    app.include_router(local_media_api.router)
    monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: scheduler)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="offline-postwrite"))
        return {"ok": True}

    with TestClient(app) as web:
        assert web.post("/__fixture_login").status_code == 200
        detail_url = f"/api/local-media/tasks/{admitted.id}"
        detail = web.get(detail_url).json()["task"]
        assert detail["interrupted_write"] and not detail["clearable"]
        headers = {"X-CSRF-Token": "offline-postwrite"}
        assert web.post(f"{detail_url}/retry", headers=headers, json={}).status_code == 409
        with pytest.raises(local_media_service.LocalMediaServiceError, match="核验"):
            local_media_tasks.prepare_local_task_retry(admitted.id)
        before_retry_receipt = downloads.get_download_request(rid)
        assert before_retry_receipt is not None and dict(before_retry_receipt) == dict(old_receipt)
        assert web.post(f"{detail_url}/retry", headers=headers,
                        json={"confirm_interrupted_write": True}).status_code == 200

    db.init_db()
    queued = media.get_local_media_task(admitted.id)
    assert queued is not None and queued.status == "waiting_stable"
    assert queued.operation_token == saved.operation_token and queued.error == saved.error
    assert [dict(row) for row in media.list_local_media_task_items(admitted.id)] == items
    if drift:
        target = destinations[subtitle.name]
        replacement = target.with_name("replacement.ass")
        replacement.write_bytes(b"replaced subtitle")
        old_stat = target.stat()
        assert replacement.stat().st_size == old_stat.st_size
        os.utime(replacement, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
        replacement.replace(target)

    scheduler.run_once()
    saved_after = media.get_local_media_task(admitted.id)
    receipt = downloads.get_download_request(rid)
    assert saved_after is not None and receipt is not None
    assert receipt["local_import_target"] == old_receipt["local_import_target"]
    assert [dict(row) for row in media.list_local_media_operation_steps(admitted.id)] == steps
    assert [dict(row) for row in media.list_local_media_task_items(admitted.id)] == items
    assert destinations[video.name].read_bytes() == b"original video"
    writer.pause_torrents.assert_called_once_with(finished.hash)
    writer.resume_torrents.assert_not_called()
    if drift:
        assert saved_after.status == receipt["local_import_status"] == "requires_manual"
        assert saved.error in saved_after.error and "归档" in saved_after.error
        assert destinations[subtitle.name].read_bytes() == b"replaced subtitle"
        assert junk.read_bytes() == b"original release note"
        writer.delete_torrents.assert_not_called()
    else:
        assert saved_after.status == receipt["local_import_status"] == "completed"
        assert destinations[subtitle.name].read_bytes() == b"original subtitle"
        writer.delete_torrents.assert_called_once_with(finished.hash, delete_files=False)
        assert not junk.exists()


def _record_seed_actions(reader, writer, seed, task_id, actions):
    def record(action):
        with actions.open("a") as output:
            output.write(action + "\n")
        return True

    def list_torrents():
        history = actions.read_text().splitlines()
        if "remove" in history:
            return []
        return [replace(task, state="stoppedUP" if history[-1:] == ["pause"] else "uploading")
                for task in reader.list_torrents.return_value]

    def remove(qb_hash, *, delete_files):
        assert qb_hash == seed.hash and not delete_files
        saved = media.get_local_media_task(task_id)
        assert saved is not None and LocalMediaService._read_archive_receipt(saved) is not None
        return record("remove")

    writer.list_torrents.side_effect = list_torrents
    writer.pause_torrents.side_effect = lambda _qb_hash: record("pause")
    writer.resume_torrents.side_effect = lambda _qb_hash: record("resume")
    writer.delete_torrents.side_effect = remove


def _interrupt_archive(db_path, seed, task_id, actions, scenario):
    # 新解释器只共享持久记录与测试目录，避免从已有后台线程的测试进程 fork。
    db.configure_database(db_path, test_mode=True)
    with pytest.MonkeyPatch.context() as crash, _pipeline_clients(crash) as clients:
        _, scheduler, reader, writer = clients
        reader.list_torrents.return_value = [seed]
        _record_seed_actions(reader, writer, seed, task_id, actions)
        if scenario.startswith("copied"):
            # 实际复制、核验、删除源，只强制进入不同文件系统分支。
            crash.setattr(LocalFilesystemAdapter, "same_filesystem", staticmethod(lambda *_: False))
            if scenario == "copied_with_receipt":
                update = media.update_local_media_task

                def update_then_exit(*args, **kwargs):
                    updated = update(*args, **kwargs)
                    if kwargs.get("status") == "verifying":
                        os._exit(71)
                    return updated

                crash.setattr(media, "update_local_media_task", update_then_exit)
            elif scenario == "copied_unfinished":
                finish = LocalMoveTransaction._finish_step

                def exit_before_last_step(self, index, status, *args, **kwargs):
                    if index == 2 and status == "completed":
                        os._exit(71)
                    finish(self, index, status, *args, **kwargs)

                crash.setattr(LocalMoveTransaction, "_finish_step", exit_before_last_step)
            else:
                crash.setattr(LocalMediaService, "_finish_archive", lambda *_a, **_k: os._exit(71))
        else:
            finish = LocalMoveTransaction._finish_step

            def exit_after_video(self, index, status, *args, **kwargs):
                finish(self, index, status, *args, **kwargs)
                if index == 1 and status == "completed":
                    os._exit(71)

            crash.setattr(LocalMoveTransaction, "_finish_step", exit_after_video)
        scheduler.run_once()
    os._exit(72)


@pytest.mark.parametrize(("scenario", "completed"), [
    ("restored", True),
    ("mixed", False),
    ("restored_residue", False),
    ("restored_drift", False),
    ("restored_new_seed", False),
    ("copied", True),
    ("copied_drift", False),
    ("copied_legacy", False),
    ("copied_unfinished", False),
    ("copied_with_receipt", True),
])
def test_interrupted_qb_import_recovers_only_verified_files(tmp_path, pipeline, monkeypatch, scenario, completed):
    tracker, scheduler, reader, writer = pipeline
    incoming, archive = tmp_path / "incoming", tmp_path / "archive"
    source_id = source(incoming, archive)
    release = incoming / "Release"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    subtitle = video.with_suffix(".zh.ass")
    originals = {video: b"original video", subtitle: b"original subtitle"}
    for path, content in originals.items():
        path.write_bytes(content)
    seed = torrent(347, release.name)
    rid = request(seed)
    reader.list_torrents.return_value = [seed]
    actions = tmp_path / "qb-actions.txt"
    actions.touch()

    assert tracker.run_once() == 1
    queued, = media.list_local_media_tasks()

    copied = scenario.startswith("copied")
    _record_seed_actions(reader, writer, seed, queued.id, actions)
    child = multiprocessing.get_context("spawn").Process(
        target=_interrupt_archive, args=(db.resolve_db_path(), seed, queued.id, actions, scenario),
    )
    child.start()
    child.join(30)
    if child.is_alive():
        child.kill()
        child.join()
    assert child.exitcode == 71

    steps = [dict(step) for step in media.list_local_media_operation_steps(queued.id)]
    assert len(steps) == (2 if copied else 1)
    assert [step["status"] for step in steps] == (
        ["completed", "running"] if scenario == "copied_unfinished" else ["completed"] * len(steps)
    )
    for step in steps:
        if step["status"] != "completed":
            assert not step["published_identity"]
            continue
        assert tuple(json.loads(step["published_identity"])) == LocalFilesystemAdapter.regular_file_identity(
            Path(step["target_path"]),
        )
    items = media.list_local_media_task_items(queued.id)
    destinations = {Path(item["source_path"]): Path(item["target_path"]) for item in items}
    identities = {Path(item["source_path"]): item["inode"] for item in items}
    video_target = destinations[video]
    assert video_target.read_bytes() == originals[video] and not video.exists()
    assert (video_target.stat().st_ino != identities[video]) == copied
    db.init_db()
    interrupted = media.get_local_media_task(queued.id)
    assert interrupted is not None and interrupted.status == "requires_manual"
    if scenario == "copied_unfinished":
        steps = [dict(step) for step in media.list_local_media_operation_steps(queued.id)]
        assert steps[-1]["status"] == "failed" and not steps[-1]["published_identity"]
    assert (LocalMediaService._read_archive_receipt(interrupted) is not None) == (scenario == "copied_with_receipt")
    assert actions.read_text().splitlines() == ["pause"]

    residue = None
    if scenario.startswith("restored"):
        video_target.rename(video)
        assert video.stat().st_ino == identities[video] and subtitle.read_bytes() == originals[subtitle]
        if scenario == "restored_residue":
            transaction = LocalMoveTransaction([incoming], [archive], operation_token=queued.operation_token)
            residue = transaction._temporary_path(video_target, "partial")
            residue.write_bytes(b"leftover copy")
    if scenario in {"restored_drift", "copied_drift"}:
        path = video_target if copied else video
        replacement = path.with_name("replacement.mkv")
        current = path.stat()
        replacement.write_bytes(b"x" * current.st_size)
        os.utime(replacement, ns=(current.st_atime_ns, current.st_mtime_ns))
        replacement.replace(path)
        assert path.stat().st_ino != current.st_ino
    if scenario in {"copied_legacy", "copied_with_receipt"}:
        with db.get_conn() as conn:
            conn.execute("UPDATE local_media_operation_steps SET published_identity='' WHERE task_id=?", (queued.id,))
        steps = [dict(step) for step in media.list_local_media_operation_steps(queued.id)]
    if scenario == "restored_new_seed":
        reader.list_torrents.return_value = [replace(seed, added_on=seed.added_on + 1)]

    cold = LocalMediaScheduler(service=LocalMediaService(scraper=scheduler.service.scraper), qb_factory=lambda: writer)
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-interrupted-import")
    app.include_router(local_media_api.router)
    monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: cold)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="offline-interrupted-import"))
        return {"ok": True}

    paths = {*originals, *destinations.values()}
    before = {path: path.read_bytes() for path in paths if path.is_file()}
    try:
        with TestClient(app) as web:
            assert web.post("/__fixture_login").status_code == 200
            url = f"/api/local-media/tasks/{queued.id}"
            headers = {"X-CSRF-Token": "offline-interrupted-import"}
            assert web.post(f"{url}/retry", headers=headers, json={}).status_code == 409
            confirmed = {"confirm_interrupted_write": True}
            assert web.post(f"{url}/retry", headers=headers, json=confirmed).status_code == 200
            cold.run_once()
            actual = media.get_local_media_task(queued.id)
            tracked = downloads.get_download_request(rid)
            assert actual is not None and tracked is not None
            assert tracked["local_import_target"] == f"local-media-task:{queued.id}"
            response = web.get(url).json()
            detail = response["task"]
            assert all("published_identity" not in step for step in response["steps"])
            agent_task = local_media_tasks.local_task_completion(queued.id)["data"]["task"]
            assert agent_task["steps"]
            assert all("published_identity" not in step for step in agent_task["steps"])
            after_steps = [dict(step) for step in media.list_local_media_operation_steps(queued.id)]
            if completed:
                assert actual.status == tracked["local_import_status"] == "completed", actual.error
                assert detail["clearable"] and not detail["interrupted_write"]
                assert actions.read_text().splitlines() == ["pause", "remove"]
                assert all(destinations[path].read_bytes() == content and not path.exists()
                           for path, content in originals.items())
                if copied:
                    assert actual.operation_token == queued.operation_token and after_steps == steps
                else:
                    assert actual.operation_token != queued.operation_token and after_steps[:1] == steps
                    assert [(step["operation_token"], step["status"]) for step in after_steps[1:]] == [
                        (actual.operation_token, "completed"), (actual.operation_token, "completed"),
                    ]
                assert web.post(f"{url}/retry", headers=headers, json=confirmed).status_code == 409
                assert media.update_local_media_source(source_id, mode="preview_only")
            else:
                assert actual.status == tracked["local_import_status"] == "requires_manual"
                assert detail["interrupted_write"] and not detail["clearable"]
                assert actual.operation_token == queued.operation_token and after_steps == steps
                assert actions.read_text().splitlines() == ["pause"]
                assert {path: path.read_bytes() for path in paths if path.is_file()} == before
                if residue is not None:
                    assert residue.read_bytes() == b"leftover copy"
    finally:
        cold.service.close()


@pytest.mark.parametrize("layout", ["file", "directory", "second_video"])
def test_transient_video_stat_failure_keeps_qb_import_retryable(tmp_path, pipeline, layout):
    from app.modules.local_storage import LocalFilesystemAdapter

    tracker, _, reader, _ = pipeline
    incoming = tmp_path / "incoming"
    source(incoming, tmp_path / "archive")
    parent = incoming if layout == "file" else incoming / "Release"
    parent.mkdir(exist_ok=True)
    first = parent / "First.Movie.2026.mkv"
    first.write_bytes(b"video")
    if layout == "second_video":
        (parent / "Second.Movie.2026.mkv").write_bytes(b"other")
    seed = torrent(901, first.name if layout == "file" else parent.name)
    reader.list_torrents.return_value = [seed]
    rid = request(seed)
    identity = LocalFilesystemAdapter.regular_file_identity
    errors = []

    def read_identity(path):
        if not errors:
            errors.append(path)
            raise OSError("暂时无法读取文件信息")
        return identity(path)

    with patch.object(LocalFilesystemAdapter, "regular_file_identity", side_effect=read_identity):
        tracker.run_once()
    row = downloads.get_download_request(rid)
    assert errors and row is not None and row["local_import_status"] == "pending"
    retry = layout != "second_video"
    assert row["local_import_attempts"] == int(retry)
    assert len(media.list_local_media_tasks()) == int(not retry)
    tracker.run_once()
    tracker.run_once()
    assert [task.qb_hash for task in media.list_local_media_tasks()] == [seed.hash]


@pytest.mark.parametrize("scenario", ["no_neighbor", "unrelated_neighbor", "changed_owned_file"])
def test_qb_candidate_checks_the_same_owned_file_scope_at_execution(tmp_path, pipeline, monkeypatch, scenario):
    from app.modules import organize_confirmations as confirmations
    from app.modules.scraper import Candidate
    from app.repositories import organize_confirmations as confirmation_repo

    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    source_id = source(incoming, library)
    release = incoming / "Release"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    video.write_bytes(b"owned")
    peer = release / "unrelated.txt"
    if scenario != "no_neighbor":
        peer.write_bytes(b"already present, unrelated to the seed")
    seed = torrent(512, release.name)
    request(seed)
    reader.list_torrents.return_value = [seed]
    writer.get_torrent_files.side_effect = lambda _hash: [TorrentFile(0, f"Release/{video.name}", 5, 1.0)]
    scraper = scheduler.service.scraper
    monkeypatch.setattr(scraper, "match", lambda *a, **kw: MatchResult(
        need_confirm=True, confidence=0.4, candidates=[Candidate("11", "First Movie", "2026", 0.4, "movie")],
    ))
    monkeypatch.setattr(scraper, "match_from_tmdb", lambda *a, **kw: MatchResult("11", "First Movie", "2026", "movie", confidence=1.0))
    assert tracker.run_once() == scheduler.run_once() == 1
    task, = media.list_local_media_tasks()
    assert task.status == "requires_manual"
    notify = local_media_scheduler.notify_local_media_task
    assert isinstance(notify, Mock)
    result = notify.call_args.args[1]
    preview = result["preview"]
    assert preview["snapshot_digest"] == task.snapshot_digest
    bound = scheduler.service.inspect_task("admin", task.id)
    assert bound["digest"] == task.snapshot_digest
    assert [item["name"] for item in bound["files"]] == [video.name]
    actions = confirmations.create_local_media_confirmation_actions(
        task, media.get_local_media_source(source_id), preview, chat_id="100", notification_suppressed=True,
    )
    token = actions[0].callback_data.split(":")[1]
    confirmations.start_confirmation(token, 0, chat_id="100", dispatch=False)
    row = confirmation_repo.claim_queued_organize_confirmation(token)
    assert row is not None and row["status"] == "running"
    payload = confirmations.decode_row(row)

    def execute():
        return confirmations._execute_confirmation(token, payload, payload["candidates"][0],
                                                   selected_index=0, chat_id="100")
    if scenario == "changed_owned_file":
        video.write_bytes(b"owned file changed after preview")
        with pytest.raises(ValueError, match="源文件在通知后发生变化"):
            execute()
        confirmation = confirmation_repo.get_organize_confirmation(token)
        assert confirmation is not None and confirmation["status"] == "failed"
        current = media.get_local_media_task(task.id)
        assert current is not None and current.version == task.version
        assert current.status == "requires_manual"
        assert not media.list_local_media_operation_steps(task.id)
        assert video.read_bytes() == b"owned file changed after preview"
        assert peer.read_bytes().startswith(b"already")
        writer.delete_torrents.assert_not_called()
    else:
        assert execute()["stats"]["status"] == "completed"
        confirmation = confirmation_repo.get_organize_confirmation(token)
        assert confirmation is not None and confirmation["status"] == "completed"
        assert next(library.rglob("*.mkv")).read_bytes() == b"owned"
        assert not video.exists()
        assert writer.delete_torrents.call_args_list == [call(seed.hash, delete_files=False)]
        if scenario == "unrelated_neighbor":
            assert peer.read_bytes() == b"already present, unrelated to the seed"
