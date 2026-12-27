"""Keep archive and notification evidence while qB seed removal remains unresolved."""

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from app import database as db, sdk
from app.modules import local_media_scheduler, local_media_service, telegram_download_lifecycle as lifecycle
from app.modules import telegram_notification_center as center
from app.modules.local_media_models import qb_torrent_identity
from app.modules.scraper import MatchResult
from app.modules.telegram_notification_policy import NotificationTopic
from app.notifier import TelegramSendResult
from app.repositories import download_requests as downloads, local_media as media
from app.routes import local_media_api
from tests.support import authenticated_session
from tests.test_qb_local_media_pipeline import pipeline as pipeline
from tests.test_qb_local_media_pipeline import request as begin_download
from tests.test_qb_local_media_pipeline import source, torrent

HEADERS = {"X-CSRF-Token": "audit"}


@pytest.fixture
def archived(tmp_path, pipeline, monkeypatch, request):
    tracker, scheduler, reader, writer = pipeline
    incoming, library = tmp_path / "incoming", tmp_path / "library"
    source_id = source(incoming, library)
    single_file = getattr(request, "param", "directory") == "file"
    release = incoming if single_file else incoming / "Release"
    release.mkdir(exist_ok=True)
    video = release / "First.Movie.2026.mkv"
    video.write_bytes(b"original video")
    junk = release / "desktop.ini"
    junk.write_bytes(b"source junk")
    seed = torrent(417, video.name if single_file else release.name)
    request_id, _ = downloads.create_download_request(seed.hash, "magnet", title=seed.name, chat_id="100")
    downloads.update_download_request(request_id, status="downloading", targets="qb",
                                      qb_status="downloading", qb_task_id=seed.hash)
    reader.list_torrents.return_value = [seed]
    writer.delete_torrents.side_effect = lambda *_args, **_kwargs: True
    assert tracker.run_once() == scheduler.run_once() == 1
    notify = local_media_scheduler.notify_local_media_task
    assert isinstance(notify, Mock)
    archive_result = notify.call_args.args[1]
    task, = media.list_local_media_tasks()
    step, = media.list_local_media_operation_steps(task.id)
    target = Path(step["target_path"])
    assert step["status"] == "completed"
    download = downloads.get_download_request(request_id)
    assert download is not None and task.status == download["local_import_status"] == "completed"
    assert target.read_bytes() == b"original video" and not video.exists() and junk.exists()
    assert writer.list_torrents()[0].hash == seed.hash

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="isolated-audit")
    app.include_router(local_media_api.router)
    monkeypatch.setattr(local_media_api, "get_local_media_service", lambda: scheduler.service)
    monkeypatch.setattr(local_media_api, "get_local_media_scheduler", lambda: scheduler)
    monkeypatch.setattr(local_media_service, "_local_source_reload", lambda: True)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="audit"))
        return {"ok": True}

    with TestClient(app) as web:
        assert web.post("/__fixture_login").status_code == 200
        yield web, task, source_id, target, junk, seed, reader, writer, request_id, archive_result


@pytest.mark.parametrize("archived", ["directory", "file"], indirect=True)
def test_same_hash_redownload_keeps_original_receipt_and_cannot_retire_from_it(archived, pipeline, monkeypatch):
    web, old, source_id, target, junk, seed, reader, writer, old_request_id, _ = archived
    tracker, scheduler, _, _ = pipeline
    items = [dict(row) for row in media.list_local_media_task_items(old.id)]
    steps = [dict(row) for row in media.list_local_media_operation_steps(old.id)]
    candidate = Path(steps[0]["source_path"])
    candidate.write_bytes(b"updated video!")
    manual_task = None
    if Path(old.content_path) == candidate:
        manual_id, = scheduler.enqueue_manual_scan_candidates(source_ids={source_id})["task_ids"]
        manual_task = media.get_local_media_task(manual_id)
        assert manual_task is not None and not manual_task.qb_hash

    new_seed = replace(seed, added_on=seed.added_on + 500)
    new_request_id = begin_download(new_seed)
    old_request = downloads.get_download_request(old_request_id)
    assert old_request is not None
    reader.list_torrents.return_value = [new_seed]
    # 旧回执仍有待投递通知。同秒轮询会掩盖无变化的 UPDATE。
    later = datetime.fromisoformat(old_request["updated_at"]) + timedelta(seconds=1)
    with monkeypatch.context() as clock:
        clock.setattr(db, "now", lambda: later.isoformat(sep=" "))
        assert tracker.run_once() >= 1
    assert downloads.get_download_request(old_request_id) == old_request
    db.init_db()
    old_after = media.get_local_media_task(old.id)
    request_after = downloads.get_download_request(new_request_id)
    assert old_after is not None and request_after is not None
    assert (old_after.status, old_after.operation_token, old_after.qb_hash, old_after.qb_identity, old_after.warning) == (
        old.status, old.operation_token, old.qb_hash, old.qb_identity, old.warning,
    )
    assert local_media_service.public_local_media_rules_snapshot(old_after.rules_snapshot) == (
        local_media_service.public_local_media_rules_snapshot(old.rules_snapshot)
    )
    assert [dict(row) for row in media.list_local_media_task_items(old.id)] == items
    assert [dict(row) for row in media.list_local_media_operation_steps(old.id)] == steps
    assert downloads.get_download_request(old_request_id) == old_request
    new, = [task for task in media.list_local_media_tasks() if task.id != old.id]
    assert request_after["local_import_target"] == f"local-media-task:{new.id}"
    assert new.qb_hash == seed.hash and new.qb_identity == qb_torrent_identity(new_seed, writer.url)
    for request_id, task in ((old_request_id, old), (new_request_id, new)):
        timeline = sdk.activity.timeline("download", request_id)["data"]
        assert timeline["activities"] == [
            {"kind": "download", "id": request_id}, {"kind": "local_media", "id": task.id},
        ]
        assert [stage["status"] for stage in timeline["stages"] if stage["stage"] == "关联本地任务"] == [task.status]
    if manual_task is not None:
        assert (new.id, new.operation_token) == (manual_task.id, manual_task.operation_token)

    detail = f"/api/local-media/tasks/{old.id}"
    assert web.get(detail).json()["task"]["qb_retirement_retryable"]
    assert web.post(detail + "/retry-qb-removal", headers=HEADERS).status_code == 400
    with monkeypatch.context() as stale:
        stale.setattr(writer.list_torrents, "side_effect", lambda: [replace(seed, state="stoppedUP")])
        assert web.post(detail + "/retry-qb-removal", headers=HEADERS).status_code == 400
    assert writer.delete_torrents.call_args_list == [call(seed.hash, delete_files=False)]
    assert candidate.read_bytes() == b"updated video!" and target.read_bytes() == b"original video"

    # The new seed owns the new archive. The old receipt can then settle by reading the original downloader.
    monkeypatch.setattr(scheduler.service.scraper, "match", lambda *_args, **_kwargs: MatchResult(
        "44", "Second Movie", "2026", "movie", confidence=1.0,
    ))
    writer.delete_torrents.side_effect = lambda *_args, **_kwargs: reader.list_torrents.return_value.clear()
    assert scheduler.run_once() == 1
    new_done = downloads.get_download_request(new_request_id)
    assert new_done is not None and new_done["local_import_status"] == "completed"
    assert new_done["local_import_target"] == f"local-media-task:{new.id}"
    new_step, = media.list_local_media_operation_steps(new.id)
    assert Path(new_step["target_path"]).read_bytes() == b"updated video!"
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.write_bytes(b"another local file")
    assert web.post(detail + "/retry-qb-removal", headers=HEADERS).json()["qb_removed"]
    assert downloads.get_download_request(new_request_id) == new_done
    assert sdk.activity.timeline("download", old_request_id)["data"]["activities"][-1]["id"] == old.id
    assert writer.delete_torrents.call_args_list == [call(seed.hash, delete_files=False)] * 2
    assert [dict(row) for row in media.list_local_media_operation_steps(old.id)] == steps
    assert target.read_bytes() == b"original video" and candidate.read_bytes() == b"another local file"


def test_absent_original_seed_can_settle_while_the_source_has_a_new_file(archived):
    web, task, _, target, junk, seed, reader, writer, _, _ = archived
    step, = media.list_local_media_operation_steps(task.id)
    occupied_source = Path(step["source_path"])
    occupied_source.write_bytes(b"new independent video")
    detail = f"/api/local-media/tasks/{task.id}"

    pending = web.post(detail + "/retry-qb-removal", headers=HEADERS)
    assert pending.status_code == 400 and "占用" in pending.json()["error"]
    assert web.get(detail).json()["task"]["qb_retirement_retryable"]
    reader.list_torrents.return_value.clear()
    settled = web.post(detail + "/retry-qb-removal", headers=HEADERS)

    assert settled.status_code == 200 and settled.json()["qb_removed"], settled.text
    assert not web.get(detail).json()["task"]["qb_retirement_retryable"]
    assert writer.delete_torrents.call_args_list == [call(seed.hash, delete_files=False)]
    assert [dict(row) for row in media.list_local_media_operation_steps(task.id)] == [dict(step)]
    assert occupied_source.read_bytes() == b"new independent video"
    assert target.read_bytes() == b"original video" and junk.read_bytes() == b"source junk"


@pytest.mark.parametrize("change", ["target", "source", "prefix", "name", "other-target", "binding-page"])
def test_source_changes_preserve_pending_retirement_scope(archived, tmp_path, change):
    web, task, source_id, target, junk, seed, reader, writer, _, _ = archived
    detail = f"/api/local-media/tasks/{task.id}"
    source_url = f"/api/local-media/sources/{source_id}"
    sources_url = "/api/local-media/sources"
    new_root = tmp_path / "new-root"
    new_root.mkdir()
    current = web.get(sources_url).json()["sources"]
    changes = {
        "target": {"targets": [{"category": "default", "path": str(new_root)}]},
        "source": {"local_root": str(new_root)},
        "prefix": {"qb_path_prefix": "/different-qb"},
        "name": {"name": "new name", "enabled": False},
        "other-target": {"targets": [
            {"category": "default", "path": str(tmp_path / "library")},
            {"category": "tv", "path": str(new_root)},
        ]},
    }
    if change == "binding-page":
        revision = media.local_library_bindings_revision(media.list_local_library_bindings())
        with pytest.raises(ValueError, match=rf"#{task.id}.*qB"):
            media.replace_local_library_targets(
                [{"source_id": source_id, "category": "default", "path": str(new_root)}],
                expected_revision=revision,
            )
        assert web.get(sources_url).json()["sources"] == current
    else:
        saved = web.put(source_url, headers=HEADERS, json=changes[change])
        if change in {"target", "source", "prefix"}:
            assert saved.status_code == 400 and f"#{task.id}" in saved.json()["error"]
            assert web.get(sources_url).json()["sources"] == current
        else:
            assert saved.status_code == 200, saved.text

    reader.list_torrents.return_value.clear()
    result = web.post(detail + "/retry-qb-removal", headers=HEADERS)
    assert result.status_code == 200 and result.json()["qb_removed"], result.text
    assert writer.delete_torrents.call_args_list == [call(seed.hash, delete_files=False)]
    assert target.read_bytes() == b"original video" and junk.read_bytes() == b"source junk"
    final = web.put(source_url, headers=HEADERS, json=changes["target"])
    assert final.status_code == 200, final.text


@pytest.mark.parametrize("entry", ["clear-log", "clear-timeline", "delete-source"])
@pytest.mark.parametrize("settled", [False, True])
def test_cleanup_preserves_unverified_retirement_receipt(archived, entry, settled):
    web, task, source_id, target, junk, seed, reader, writer, request_id, _archive_result = archived
    detail_url = f"/api/local-media/tasks/{task.id}"
    detail = web.get(detail_url).json()["task"]
    assert detail["qb_retirement_retryable"]
    if settled:
        reader.list_torrents.return_value.clear()
        assert web.post(detail_url + "/retry-qb-removal", headers=HEADERS).json()["qb_removed"]
        assert not web.get(detail_url).json()["task"]["qb_retirement_retryable"]
    assert web.get(detail_url).json()["task"]["clearable"] is settled
    if entry == "clear-log":
        response = web.request("DELETE", "/api/local-media/tasks", headers=HEADERS,
                               json={"confirm": "CLEAR", "ids": [task.id]})
        assert response.status_code == 200
        assert response.json()["deleted"] == int(settled)
        assert response.json().get("skipped_qb_retirement", 0) == int(not settled)
    elif entry == "clear-timeline":
        assert db.clear_organize_logs(origin="local")["deleted_local"] == int(settled)
    else:
        response = web.delete(f"/api/local-media/sources/{source_id}", headers=HEADERS)
        if settled:
            assert response.json()["deleted"] is True
        else:
            assert response.status_code == 400
            assert f"#{task.id}" in response.json()["error"]
            assert media.get_local_media_source(source_id) is not None
    assert web.get(detail_url).status_code == (404 if settled else 200)
    assert bool(media.list_local_media_operation_steps(task.id)) is not settled
    if settled:
        assert web.post(detail_url + "/retry-qb-removal", headers=HEADERS).status_code == 409
    assert bool(writer.list_torrents()) is not settled
    assert writer.delete_torrents.call_args_list == [call(seed.hash, delete_files=False)]
    download = downloads.get_download_request(request_id)
    assert download is not None and download["local_import_target"] == f"local-media-task:{task.id}"
    assert target.read_bytes() == b"original video" and junk.read_bytes() == b"source junk"


@pytest.fixture
def offline_notifications(monkeypatch):
    monkeypatch.setattr("app.modules.telegram_notification_policy.notifications_enabled", lambda: True)
    monkeypatch.setattr("app.modules.telegram_notification_policy.notification_level", lambda: "standard")
    monkeypatch.setattr(lifecycle, "notification_target_chat_id", lambda chat_id: chat_id)
    monkeypatch.setattr(center, "notification_target_chat_id", lambda chat_id: chat_id)
    monkeypatch.setattr(center, "wake_telegram_notification_dispatcher", Mock())
    monkeypatch.setattr(lifecycle.config, "get_bool", lambda *_args, **_kwargs: True)
    send = Mock(return_value=TelegramSendResult(True, message_id=417))
    edit = Mock(return_value=TelegramSendResult(True, message_id=417))
    monkeypatch.setattr(center, "send_event_result", send)
    monkeypatch.setattr(center, "edit_event_result", edit)
    return send, edit


def snapshot(request_id):
    return center.get_notification_thread_snapshot(
        f"download:{request_id}", topic=NotificationTopic.DOWNLOAD, chat_id="100",
    )


def test_http_retirement_updates_existing_download_card_and_rejects_late_warning(archived, offline_notifications):
    web, task, _source_id, _target, _junk, _seed, reader, _writer, request_id, archive_result = archived
    send, edit = offline_notifications
    initial = lifecycle.publish_download_lifecycle(request_id, deliver_now=False)
    assert initial.accepted
    assert center.drain_telegram_notifications(limit=1, event_key=initial.event_key)
    pending = snapshot(request_id)
    assert pending is not None and pending.message_id == 417
    assert "尚未确认种子" in str(dict(pending.event.fields)["qB 收尾"])
    reader.list_torrents.return_value.clear()
    url = f"/api/local-media/tasks/{task.id}"
    assert web.post(url + "/retry-qb-removal", headers=HEADERS).json()["qb_removed"]
    assert not web.get(url).json()["task"]["qb_retirement_retryable"]
    assert center.drain_telegram_notifications(limit=1, event_key=initial.event_key)
    current = snapshot(request_id)
    assert current is not None and current.event.state == "completed"
    assert current.message_id == pending.message_id and current.current_revision_delivered
    assert "qB 收尾" not in dict(current.event.fields)

    assert archive_result["qb_cleanup_pending"]
    assert lifecycle.publish_download_lifecycle(request_id, stats=archive_result, deliver_now=False).accepted
    assert snapshot(request_id) == current
    send.assert_called_once()
    edit.assert_called_once()
    assert edit.call_args.kwargs["message_id"] == pending.message_id


def test_old_projection_cannot_enqueue_after_only_the_local_task_changes(archived, offline_notifications, monkeypatch):
    web, task, _source_id, _target, _junk, _seed, reader, _writer, request_id, archive_result = archived
    send, edit = offline_notifications
    attempts = []
    original = lifecycle.publish_notification_thread

    def interleave(*args, **kwargs):
        if not attempts:
            # 在旧卡已渲染、尚未入队时完成移除；模拟重试提交后进程来不及重投影。
            reader.list_torrents.return_value.clear()
            with monkeypatch.context() as interrupted:
                interrupted.setattr(lifecycle, "refresh_local_archive_download_notifications", Mock())
                assert web.post(
                    f"/api/local-media/tasks/{task.id}/retry-qb-removal", headers=HEADERS,
                ).json()["qb_removed"]
            assert snapshot(request_id) is None
        result = original(*args, **kwargs)
        attempts.append(result.accepted)
        return result

    monkeypatch.setattr(lifecycle, "publish_notification_thread", interleave)
    assert lifecycle.publish_download_lifecycle(request_id, stats=archive_result, deliver_now=False).accepted
    assert attempts == [False, True]
    current = snapshot(request_id)
    assert current is not None and current.event.state == "completed"
    assert "qB 收尾" not in dict(current.event.fields)
    send.assert_not_called()
    edit.assert_not_called()
