"""本地整理与真实 qB 派发共用的写前保护。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

import tests  # noqa: F401 - isolate app import and runtime
from app.clients.qbittorrent import TorrentAddResult, TorrentFile
from app.indexers import downloads as indexer_downloads
from app.modules import (
    download_dispatcher,
    local_media_scheduler,
    local_media_service,
    local_media_tasks,
    qb_control,
)
from app.modules.local_media_candidates import candidate_payload, preview_candidate_trash
from app.modules.local_move_transaction import LocalMoveTransaction
from app.modules.process_lock import CrossProcessLock
from app.repositories import download_requests as downloads
from app.repositories import local_media as media
from app.routes import local_media_api
from tests import test_local_media_in_place as in_place_cases
from tests import test_qb_local_media_pipeline as qb_pipeline
from tests.support import authenticated_session
from tests.test_local_media_service import QB_FIXTURE_URL, qb_torrent_at

library = in_place_cases.library
pipeline = qb_pipeline.pipeline


def _mock_qb_guard(monkeypatch, client, *, configured=True):
    get_many = local_media_service.config.get_many
    settings = {"QB_URL": client.url if configured else "", "QB_USERNAME": "",
                "QB_PASSWORD": "", "QB_API_KEY": "offline"}
    monkeypatch.setattr(local_media_service.config, "get_many",
                        lambda keys: settings if set(keys) == set(settings) else get_many(keys))
    qb_access = Mock(return_value=client)
    monkeypatch.setattr(qb_control, "configured_qb_client", qb_access)
    return qb_access


@pytest.mark.parametrize("entry", ["confirmed", "scan"])
@pytest.mark.parametrize("scenario", [
    "unconfigured", "unrelated", "overlap", "mounted-overlap", "unavailable", "temporary-sibling",
])
def test_local_organize_checks_active_qb_at_the_writer(tmp_path, monkeypatch, pipeline, entry, scenario):
    overlaps = scenario in {"overlap", "mounted-overlap"}
    blocked = overlaps or scenario == "unavailable"
    tracker, scheduler, qb_reader, qb_writer = pipeline
    incoming, library = tmp_path / "downloads", tmp_path / "library"
    source_id = qb_pipeline.source(incoming, library, prefix="" if scenario == "mounted-overlap" else "/qb")
    video = incoming / "First.Movie.2026.mkv"
    partial = junk = None
    if scenario == "temporary-sibling":
        selected = incoming / "First.Movie.2026"
        selected.mkdir()
        video = selected / video.name
        partial = selected / "Another.Movie.2026.mkv.!qB"
        partial.write_bytes(b"unfinished qB payload")
        junk = selected / "readme.txt"
        junk.write_bytes(b"release note")
        tracked_path = str(partial.with_suffix("").relative_to(incoming))
    else:
        selected = video
        tracked_path = video.name if overlaps else "Different.Unfinished.mkv"
    video.write_bytes(b"offline file with an unchanged snapshot")
    pending = replace(qb_pipeline.torrent(36, tracked_path), progress=0.43, state="downloading", downloaded=43, size=100)
    rid = qb_pipeline.request(pending)
    qb_reader.list_torrents.return_value = [pending]
    assert tracker.run_once() == 1 and media.list_local_media_tasks() == []
    before = downloads.get_download_request(rid)
    assert before is not None and before["qb_status"] == "downloading" and not before["local_import_target"]

    qb_access = _mock_qb_guard(monkeypatch, qb_writer, configured=scenario != "unconfigured")
    monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: scheduler)
    monkeypatch.setattr(local_media_api, "get_local_media_service", lambda: scheduler.service)
    monkeypatch.setattr(local_media_api, "notify_local_media_task", Mock())
    monkeypatch.setattr(scheduler, "start", scheduler.run_once)

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-local-write-audit")
    app.include_router(local_media_api.router)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="offline-local"))
        return {"ok": True}

    with TestClient(app) as web:
        assert web.post("/__fixture_login").status_code == 200

        def post(path, payload):
            return web.post("/api/local-media" + path, headers={"X-CSRF-Token": "offline-local"}, json=payload)

        browsed = web.get(f"/api/local-media/items?source_id={source_id}")
        assert browsed.status_code == 200
        candidate, = browsed.json()["items"]
        assert candidate["path"] == str(selected)
        rejected_delete_status = None
        if overlaps:
            rejected = post("/items/delete", {"source_id": source_id, "path": str(video),
                                              "identity": candidate["identity"]})
            rejected_delete_status = rejected.status_code
            assert rejected_delete_status == 400 and "qB 下载尚未完成" in rejected.json()["error"]
            assert video.exists()
            qb_writer.list_torrents.assert_called_once()
            qb_writer.list_torrents.reset_mock()
            qb_access.reset_mock()
        if scenario == "unavailable":
            qb_writer.list_torrents.side_effect = OSError("fixture: qB unavailable")

        if entry == "confirmed":
            if overlaps:
                qb_reader.list_torrents.return_value = []
            inspected = post("/inspect", {"source_id": source_id, "path": str(selected)})
            assert inspected.status_code == 200, inspected.text
            context = {"inspection_id": inspected.json()["inspection_id"]}
            planned = post("/preview", context)
            assert planned.status_code == 200 and planned.json()["status"] == "planned", planned.text
            if overlaps:
                qb_reader.list_torrents.return_value = [pending]
            result = post("/execute", {**context, "preview_digest": planned.json()["preview_digest"]})
            assert result.status_code == 200, result.text
            if blocked:
                assert result.json()["repreview_required"] is True
                assert result.json()["status"] == "requires_manual", result.text
        else:
            result = post("/scan", {})
            assert result.status_code == 200 and result.json()["queued_count"] == 1, result.text

    task, = media.list_local_media_tasks()
    steps = media.list_local_media_operation_steps(task.id)
    after = downloads.get_download_request(rid)
    assert after is not None and after["qb_status"] == "downloading" and not after["local_import_target"]
    assert not task.qb_hash
    if blocked:
        assert task.status == "requires_manual"
        expected = "qB 下载尚未完成" if overlaps else "无法核验当前 qB 下载状态"
        assert expected in task.error
        assert not steps
        assert video.read_bytes() == b"offline file with an unchanged snapshot"
        assert list(library.rglob("*.mkv")) == []
    else:
        assert task.status == "completed"
        assert len(steps) == 1 and steps[0]["status"] == "completed", steps
        assert not video.exists()
        assert Path(steps[0]["target_path"]).read_bytes() == b"offline file with an unchanged snapshot"
    if partial is not None and junk is not None:
        assert partial.read_bytes() == b"unfinished qB payload"
        if entry == "confirmed":
            assert not junk.exists()
    if scenario == "unconfigured":
        qb_access.assert_not_called()
        qb_writer.list_torrents.assert_not_called()
    else:
        qb_access.assert_called()
        qb_writer.list_torrents.assert_called()
    qb_writer.pause_torrents.assert_not_called()
    qb_writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize(("location", "state", "progress", "blocked"), [
    pytest.param("unmapped", "downloading", 0.43, False, id="same-names-distinct-files"),
    pytest.param("same-file", "downloading", 0.43, True, id="same-file-downloading"),
    pytest.param("same-file", "checkingUP", 1.0, True, id="same-file-checking"),
    pytest.param("same-file", "uploading", 1.0, True, id="same-file-seeding"),
    pytest.param("explicit", "downloading", 0.43, True, id="explicit-mapping-to-same-file"),
    pytest.param("peer", "downloading", 0.43, False, id="explicit-mapping-to-another-source"),
])
def test_in_place_organize_respects_qb_source_paths(library, tmp_path, monkeypatch, location, state, progress, blocked):
    relative = Path("Release/Example.Show.S01E01.mkv")
    video = library.write(relative.as_posix(), b"local video")
    subtitle = library.write(relative.with_suffix(".zh.ass").as_posix(), b"local subtitle")
    qb_root = library.root
    other_copy = None
    if location in {"unmapped", "peer"}:
        other_root = tmp_path / "qb-incoming"
        other_copy = other_root / relative
        other_copy.parent.mkdir(parents=True)
        other_copy.write_bytes(b"different unfinished qB download")
        qb_root = other_root
        assert other_copy.name == video.name and other_copy.parent.name == video.parent.name
        assert not other_copy.samefile(video)
        if location == "peer":
            qb_root = tmp_path / "qb-mount"
            qb_pipeline.source(other_root, tmp_path / "other-library", prefix=str(qb_root))
    elif location == "explicit":
        qb_root = tmp_path / "qb-mount"
        assert media.update_local_media_source(library.source_id, qb_path_prefix=str(qb_root))

    qb_file = qb_root / relative
    if location == "same-file":
        assert qb_file.samefile(video)
    torrent = replace(qb_torrent_at(qb_file, "a" * 40, state=state), progress=progress, save_path=str(qb_root))
    qb = Mock(url=QB_FIXTURE_URL)
    qb.list_torrents.return_value = [torrent]
    qb.get_torrent_files.return_value = [TorrentFile(0, relative.as_posix(), len(b"local video"), progress)]
    mock_access = _mock_qb_guard(monkeypatch, qb)

    preview = library.preview(video.parent)
    assert preview["status"] == "planned"
    targets = {library.root / item["source_path"]: Path(item["target_path"]) for item in preview["plans"]}
    assert targets.keys() == {video, subtitle}
    task_id = library.confirm(preview)
    result = library.execute(task_id)
    task = media.get_local_media_task(task_id)
    assert task is not None and not task.qb_hash
    expected_status = "requires_manual" if blocked else "completed"
    assert result["status"] == task.status == expected_status, result
    steps = media.list_local_media_operation_steps(task_id)
    if blocked:
        expected_error = "其他已完成的 qB 种子" if state == "uploading" else "qB 下载尚未完成"
        assert result["repreview_required"] is True and expected_error in task.error
        assert not steps and all(not target.exists() for target in targets.values())
        assert video.read_bytes() == b"local video" and subtitle.read_bytes() == b"local subtitle"
    else:
        assert {step["target_path"] for step in steps} == set(result["moved"]) == set(map(str, targets.values()))
        assert len(steps) == 2 and all(step["status"] == "completed" for step in steps)
        assert not video.exists() and not subtitle.exists()
        assert targets[video].read_bytes() == b"local video"
        assert targets[subtitle].read_bytes() == b"local subtitle"
    if other_copy is not None:
        assert other_copy.read_bytes() == b"different unfinished qB download"
    mock_access.assert_called_once()
    qb.list_torrents.assert_called_once()
    qb.pause_torrents.assert_not_called()
    qb.delete_torrents.assert_not_called()


def test_in_place_recycle_uses_the_same_qb_mapping(library, tmp_path, monkeypatch):
    relative = Path("Release/Example.Show.S01E01.mkv")
    video = library.write(relative.as_posix(), b"local video")
    other_root = tmp_path / "qb-incoming"
    other_copy = other_root / relative
    other_copy.parent.mkdir(parents=True)
    other_copy.write_bytes(b"different unfinished qB download")
    source = media.get_local_media_source(library.source_id)
    assert source is not None
    group = video.parent
    identity = preview_candidate_trash(source, group, candidate_payload(source, group, organize_ready=True)["identity"])
    local_download = replace(qb_torrent_at(video, "a" * 40, state="downloading"),
                             progress=0.43, save_path=str(library.root))
    other_download = replace(local_download, content_path=str(other_copy), save_path=str(other_root))
    qb = Mock(url=QB_FIXTURE_URL)
    qb.list_torrents.side_effect = [[local_download], [other_download]]
    _mock_qb_guard(monkeypatch, qb)

    with pytest.raises(local_media_service.LocalMediaServiceError, match="qB 下载尚未完成"):
        library.service.move_media_item_to_trash("admin", library.source_id, group, identity)
    assert video.read_bytes() == b"local video"
    recycled = library.service.move_media_item_to_trash("admin", library.source_id, group, identity)
    assert not group.exists() and (recycled / video.name).read_bytes() == b"local video"
    assert other_copy.read_bytes() == b"different unfinished qB download"
    assert qb.list_torrents.call_count == 2
    qb.pause_torrents.assert_not_called()
    qb.delete_torrents.assert_not_called()



@pytest.mark.parametrize(("entry", "scenario"), [
    ("automatic", "legacy-overlap"), ("manual", "legacy-overlap"), ("retry", "legacy-overlap"),
    ("automatic", "explicit-overlap"), ("automatic", "legacy-separate"),
    ("manual", "legacy-separate"), ("manual", "legacy-single-file"),
])
def test_qb_guard_maps_the_archive_peer_for_automatic_manual_and_queued_retry(
    tmp_path, monkeypatch, pipeline, entry, scenario,
):
    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    source_id = qb_pipeline.source(incoming, library, prefix="/qb")
    remote = "/legacy/remote"
    release = incoming / "Release"
    release.mkdir()
    video = release / "First.Movie.2026.mkv"
    subtitle = video.with_suffix(".zh.ass")
    video.write_bytes(b"finished video")
    subtitle.write_bytes(b"finished subtitle")
    service = scheduler.service
    checked = service.inspect_source("admin", source_id, release)
    initial = service.preview("admin", checked["inspection_id"], automatic=entry != "manual")
    targets = {item["role"]: Path(item["target_path"]) for item in initial["plans"]}
    target_video, target_subtitle = targets["video"], targets["subtitle"]
    separate = scenario == "legacy-separate"
    active = library / "Separate" if separate else target_video.parent
    active.mkdir(parents=True)
    peer_root = active if scenario == "legacy-single-file" else library
    qb_pipeline.source(peer_root, tmp_path / "peer-archive", prefix=remote if scenario == "explicit-overlap" else "")
    active_subtitle = active / target_subtitle.name
    if entry != "manual":
        active_subtitle.write_bytes(b"peer subtitle")
    partial = active / f"{target_video.name}.!qB"
    partial.write_bytes(b"peer partial video")
    active_path = target_video if scenario == "legacy-single-file" else active
    pending = replace(qb_pipeline.torrent(510, "active"), state="downloading", progress=0.43,
                      save_path=remote, content_path=f"{remote}/{active_path.relative_to(peer_root)}",
                      downloaded=43, size=100)
    pending_id = qb_pipeline.request(pending)
    finished = qb_pipeline.torrent(511, release.name)
    if entry == "manual":
        _mock_qb_guard(monkeypatch, writer)
        reader.list_torrents.return_value = [pending]
        assert tracker.run_once() == 1
        task_id = service.create_manual_task("admin", checked["inspection_id"], preview_digest=initial["preview_digest"])
        task = media.get_local_media_task(task_id)
        assert task is not None and not task.qb_hash
        service.execute_task("admin", task_id)
    else:
        request_id = qb_pipeline.request(finished)
        reader.list_torrents.return_value = [finished, pending]
        assert tracker.run_once() == 2
        task, = media.list_local_media_tasks()
        task_id = task.id
        if entry == "retry":
            media.update_local_media_task(task_id, status="failed", error="暂时无法读取目标")
            prepared = local_media_tasks.prepare_local_task_retry(task_id)
            assert local_media_tasks.retry_local_task(task_id, expected_fingerprint=prepared["fingerprint"])["ok"]
        assert scheduler.run_once() == 1
        receipt = downloads.get_download_request(request_id)
        assert receipt is not None and receipt["local_import_status"] == ("completed" if separate else "requires_manual")

    task = media.get_local_media_task(task_id)
    assert task is not None and task.status == ("completed" if separate else "requires_manual")
    other_receipt = downloads.get_download_request(pending_id)
    assert other_receipt is not None and other_receipt["qb_status"] == "downloading"
    steps = media.list_local_media_operation_steps(task_id)
    assert partial.read_bytes() == b"peer partial video"
    if entry != "manual":
        assert active_subtitle.read_bytes() == b"peer subtitle"
    if separate:
        assert len(steps) == 2 and not video.exists() and not subtitle.exists()
        assert target_video.read_bytes() == b"finished video" and target_subtitle.read_bytes() == b"finished subtitle"
    else:
        assert not steps and not target_video.exists()
        assert video.read_bytes() == b"finished video" and subtitle.read_bytes() == b"finished subtitle"
        writer.pause_torrents.assert_not_called()
        writer.delete_torrents.assert_not_called()


@pytest.mark.parametrize("other_download", ["source", "target", "separate", "during-pause", "completed-target", "direct-target"])
def test_qb_bound_archive_checks_other_torrents(tmp_path, monkeypatch, pipeline, other_download):
    tracker, scheduler, reader, writer = pipeline
    incoming, target_root = tmp_path / "incoming", tmp_path / "library"
    source_id = qb_pipeline.source(incoming, target_root)
    release = incoming / "Shared.Release"
    release.mkdir()
    movie = release / "First.Movie.2026.mkv"
    episode = release / "Drama.Show.S01E03.mkv"
    movie.write_bytes(b"completed file")
    episode.write_bytes(b"episode bytes")
    finished = qb_pipeline.torrent(141, release.name)
    if other_download in {"target", "completed-target", "direct-target"}:
        inspection = scheduler.service.inspect_source("admin", source_id, release)
        preview = scheduler.service.preview("admin", inspection["inspection_id"], automatic=True)
        active_file = next(Path(plan["target_path"]) for plan in preview["plans"]
                           if plan["source_path"] == movie.relative_to(incoming).as_posix())
        if other_download == "target":
            qb_pipeline.source(target_root, target_root, prefix="/qb-library", enabled=False)
            qb_target = Path("/qb-library") / active_file.relative_to(target_root)
            pending = replace(qb_torrent_at(qb_target, "b" * 40, state="downloading"), progress=0.43)
        elif other_download == "direct-target":
            pending = replace(qb_torrent_at(active_file, "b" * 40, state="downloading"), progress=0.5)
        else:
            # 已完成的另一条种子仍占用目标文件名，磁盘上的文件目前缺失。
            pending = qb_torrent_at(active_file, "b" * 40)
            original_files = writer.get_torrent_files.side_effect
            writer.get_torrent_files.side_effect = lambda key: (
                [TorrentFile(0, active_file.name, 20, 1.0)] if key == pending.hash else original_files(key)
            )
    else:
        active_file = episode
        if other_download == "separate":
            active_file = incoming / "Meanwhile" / episode.name
            active_file.parent.mkdir()
            active_file.write_bytes(b"other download")
        pending = replace(qb_pipeline.torrent(142, active_file.relative_to(incoming).as_posix()),
                          state="downloading", progress=0.43, save_path=f"/qb/{active_file.parent.name}")
    before = replace(pending, content_path=f"/qb/Meanwhile/{episode.name}") if other_download == "during-pause" else pending
    finished_id = qb_pipeline.request(finished)
    pending_id = None if other_download == "completed-target" else qb_pipeline.request(before)
    reader.list_torrents.return_value = [finished, before]
    if other_download == "during-pause":
        original_pause = writer.pause_torrents.side_effect

        def pause(torrent_hash):
            original_pause(torrent_hash)
            reader.list_torrents.return_value = [finished, pending]

        writer.pause_torrents.side_effect = pause
    access = _mock_qb_guard(monkeypatch, writer)
    notify = Mock()
    monkeypatch.setattr(local_media_scheduler, "notify_local_media_task", notify)

    assert tracker.run_once() == (1 if pending_id is None else 2)
    task, = media.list_local_media_tasks()
    assert task.qb_hash == finished.hash and task.trigger == "qb_completed" and Path(task.content_path) == release
    assert scheduler.run_once() == 1
    saved = media.get_local_media_task(task.id)
    request = downloads.get_download_request(finished_id)
    assert saved is not None and request is not None
    if pending_id is not None:
        unfinished = downloads.get_download_request(pending_id)
        assert unfinished is not None and unfinished["qb_status"] == "downloading" and not unfinished["local_import_target"]
    assert request["qb_status"] == "completed"
    receipt = notify.call_args.args[1]
    steps = media.list_local_media_operation_steps(task.id)
    access.assert_not_called()
    if other_download == "separate":
        assert saved.status == request["local_import_status"] == receipt["status"] == "completed"
        assert len(steps) == 2 and {step["status"] for step in steps} == {"completed"}
        outputs = {Path(step["source_path"]): Path(step["target_path"]).read_bytes() for step in steps}
        assert outputs == {movie: b"completed file", episode: b"episode bytes"}
        assert not movie.exists() and not episode.exists() and active_file.read_bytes() == b"other download"
        writer.pause_torrents.assert_called_once_with(finished.hash)
        writer.delete_torrents.assert_called_once_with(finished.hash, delete_files=False)
        writer.resume_torrents.assert_not_called()
    else:
        assert saved.status == request["local_import_status"] == receipt["status"] == "requires_manual"
        assert receipt["reason"] == request["local_import_error"] == saved.error
        expected_error = "其他已完成的 qB 种子" if other_download == "completed-target" else "qB 下载尚未完成"
        assert expected_error in saved.error
        assert not steps and not list(target_root.rglob("*.mkv"))
        assert movie.read_bytes() == b"completed file" and episode.read_bytes() == b"episode bytes"
        writer.delete_torrents.assert_not_called()
        if other_download == "during-pause":
            writer.pause_torrents.assert_called_once_with(finished.hash)
            writer.resume_torrents.assert_called_once_with(finished.hash)
        else:
            writer.pause_torrents.assert_not_called()
            writer.resume_torrents.assert_not_called()


@pytest.mark.parametrize("appears_after_move", [False, True], ids=["known-before-write", "new-at-retirement"])
def test_qb_bound_archive_protects_post_move_cleanup(tmp_path, monkeypatch, pipeline, appears_after_move):
    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    qb_pipeline.source(incoming, library)
    release = incoming / "Release"
    waiting_dir = release / "Waiting"
    waiting_dir.mkdir(parents=True)
    movie = waiting_dir / "First.Movie.2026.mkv"
    movie.write_bytes(b"completed file")
    partial = release / "Another.Movie.2026.mkv.!qB"
    partial.write_bytes(b"another active payload")
    junk = release / "desktop.ini"
    junk.write_bytes(b"safe to clean")
    finished = qb_pipeline.torrent(143, release.name)
    pending = replace(qb_pipeline.torrent(144, partial.with_suffix("").relative_to(incoming).as_posix()),
                      state="downloading", progress=0.43)
    waiting = replace(qb_pipeline.torrent(145, "Release/Waiting/Another.Pending.mkv"),
                      state="downloading", progress=0.0)
    active_torrents = [finished, pending, waiting]
    rid = qb_pipeline.request(finished)
    reader.list_torrents.return_value = [finished] if appears_after_move else active_torrents
    rules = replace(local_media_service.OrganizeRules.from_config(), clean_empty=True)
    monkeypatch.setattr(local_media_service.OrganizeRules, "from_config", lambda *_args: rules)
    if appears_after_move:
        execute = LocalMoveTransaction.execute

        def execute_then_other_download(transaction, plans):
            result = execute(transaction, plans)
            reader.list_torrents.return_value = active_torrents
            return result

        monkeypatch.setattr(LocalMoveTransaction, "execute", execute_then_other_download)
    notify = Mock()
    monkeypatch.setattr(local_media_scheduler, "notify_local_media_task", notify)

    assert tracker.run_once() == 1 and scheduler.run_once() == 1
    request = downloads.get_download_request(rid)
    assert request is not None and request["local_import_status"] == "completed"
    receipt = notify.call_args.args[1]
    assert not movie.exists() and next(library.rglob("*.mkv")).read_bytes() == b"completed file"
    assert not junk.exists() and str(junk) in receipt["deleted_junk"]
    assert partial.read_bytes() == b"another active payload" and str(partial) in receipt["retained_junk"]
    assert waiting_dir.is_dir() and not list(waiting_dir.iterdir())
    writer.delete_torrents.assert_called_once_with(finished.hash, delete_files=False)


def _mock_qb_submission(monkeypatch, url, add):
    config_get = indexer_downloads.config.get
    dispatch_get = download_dispatcher.get
    monkeypatch.setattr(indexer_downloads.config, "get",
                        lambda key, default="": url if key == "QB_URL" else config_get(key, default))
    monkeypatch.setattr(download_dispatcher, "get",
                        lambda key, default="": url if key == "QB_URL" else dispatch_get(key, default))
    client = Mock()
    client.add_torrent_detailed.side_effect = add
    monkeypatch.setattr(download_dispatcher, "QBittorrentClient", Mock(return_value=client))
    return client


def _submit_magnet(torrent_hash):
    return indexer_downloads.submit_download_url(f"magnet:?xt=urn:btih:{torrent_hash}", "qb", origin="manual")


def test_qb_submission_waits_for_bound_archive_to_commit(tmp_path, monkeypatch, pipeline):
    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    qb_pipeline.source(incoming, library)
    release = incoming / "Shared.Release"
    release.mkdir()
    movie = release / "First.Movie.2026.mkv"
    movie.write_bytes(b"finished movie")
    finished = qb_pipeline.torrent(146, release.name)
    active = replace(qb_pipeline.torrent(147, movie.relative_to(incoming).as_posix()),
                     state="downloading", progress=0.43, save_path=f"/qb/{release.name}")
    old_id = qb_pipeline.request(finished)
    reader.list_torrents.return_value = [finished]
    moving, allow_move, moved, waiting_for_lock, provider_entered = (Event() for _ in range(5))
    write = LocalMoveTransaction.execute
    submission_lease = download_dispatcher.qb_submission_write_lease
    provider_saw_move = []

    def execute(transaction, plans):
        moving.set()
        assert allow_move.wait(6)
        result = write(transaction, plans)
        moved.set()
        return result

    @contextmanager
    def submission_started(hashes):
        waiting_for_lock.set()
        with submission_lease(hashes):
            yield

    def add(*, urls, **_kwargs):
        assert active.hash in urls
        provider_saw_move.append(moved.is_set())
        reader.list_torrents.return_value = [finished, active]
        provider_entered.set()
        return TorrentAddResult(True, task_ids=(active.hash,))

    monkeypatch.setattr(LocalMoveTransaction, "execute", execute)
    monkeypatch.setattr(download_dispatcher, "qb_submission_write_lease", submission_started)
    client = _mock_qb_submission(monkeypatch, writer.url, add)
    assert tracker.run_once() == 1
    task, = media.list_local_media_tasks()
    assert task.qb_hash == finished.hash

    with ThreadPoolExecutor(max_workers=2) as pool:
        archive = pool.submit(scheduler.run_once)
        try:
            assert moving.wait(4) and movie.is_file()
            submission = pool.submit(_submit_magnet, active.hash)
            assert waiting_for_lock.wait(3)
            submitted_early = provider_entered.wait(0.5)
        finally:
            allow_move.set()
        assert archive.result(timeout=6) == 1
        receipt = submission.result(timeout=6)

    assert not submitted_early and provider_saw_move == [True]
    archive_row = downloads.get_download_request(old_id)
    submitted_row = downloads.get_download_request(receipt["request_id"])
    assert archive_row is not None and archive_row["local_import_status"] == "completed"
    assert receipt["ok"] and submitted_row is not None
    assert (submitted_row["qb_status"], submitted_row["qb_task_id"]) == ("submitted", active.hash)
    step, = media.list_local_media_operation_steps(task.id)
    assert step["status"] == "completed" and Path(step["target_path"]).read_bytes() == b"finished movie"
    client.add_torrent_detailed.assert_called_once()
    writer.delete_torrents.assert_called_once_with(finished.hash, delete_files=False)


def test_distinct_qb_hashes_can_enter_provider_concurrently(monkeypatch, pipeline):
    _, _, _, writer = pipeline
    hashes = ("a" * 40, "b" * 40)
    both_at_provider = Barrier(2, timeout=4)

    def add(*, urls, **_kwargs):
        torrent_hash = next(value for value in hashes if value in urls)
        both_at_provider.wait()
        return TorrentAddResult(True, task_ids=(torrent_hash,))

    client = _mock_qb_submission(monkeypatch, writer.url, add)
    with ThreadPoolExecutor(max_workers=2) as pool:
        submissions = [pool.submit(_submit_magnet, torrent_hash) for torrent_hash in hashes]
        receipts = [submission.result(timeout=7) for submission in submissions]

    assert client.add_torrent_detailed.call_count == 2
    assert len({receipt["request_id"] for receipt in receipts}) == 2
    for torrent_hash, receipt in zip(hashes, receipts, strict=True):
        row = downloads.get_download_request(receipt["request_id"])
        assert receipt["ok"] and row is not None
        assert (row["qb_status"], row["qb_task_id"]) == ("submitted", torrent_hash)


def test_qb_submission_with_only_an_identity_like_request_key_holds_exclusive_lock(monkeypatch, pipeline):
    torrent_hash = "a" * 40
    magnet = f"magnet:?xt=urn:btih:{torrent_hash}"
    request_id, _ = downloads.create_download_request(magnet, "magnet", source_value="")
    row = downloads.get_download_request(request_id)
    assert row is not None and download_dispatcher.torrent_identity(row) == ""
    provider_entered, allow_receipt = Event(), Event()

    def submit(row, **_kwargs):
        assert row["id"] == request_id
        provider_entered.set()
        assert allow_receipt.wait(6)
        return {"ok": True, "task_id": torrent_hash}

    monkeypatch.setattr(download_dispatcher, "_submit_qb", submit)
    known_hash_gate = CrossProcessLock("qb-control-write", shared=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        dispatch = pool.submit(download_dispatcher.dispatch_request, request_id, "qb")
        try:
            assert provider_entered.wait(4)
            acquired = known_hash_gate.acquire(blocking=False)
            if acquired:
                known_hash_gate.release()
            assert not acquired
        finally:
            allow_receipt.set()
        assert dispatch.result(timeout=6)["ok"]

    assert known_hash_gate.acquire(blocking=False)
    known_hash_gate.release()
