"""Offline Web correction after a source changes while its STRM work is queued."""
from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from app import config
from app import database as db
from app.clients.guangya import GuangYaClient
from app.main import create_app
from app.modules import media_refresh_coordinator as refresh
from app.modules import organize_correction, organize_tasks, scheduler, strm
from app.modules.organize_correction import OrganizeCorrectionService
from app.modules.scraper import TMDBScraper
from app.repositories import media_refresh_queue as refresh_queue
from app.repositories import organize_confirmations as confirmations
from app.repositories import strm as strm_repo
from app.routes import logs_api, strm_api
from tests.support import initialized_web_runtime, media_refresh_providers
from tests.test_deep_audit_media_chain import MediaEndpoint, drain_refresh
from tests.test_guangya_directory_scrape import _dir, _file
from tests.test_logs_batch_correction import CANDIDATE, _OfflineScraper
from tests.test_strm_source_retirement_queue import (
    CloudFixture,
    authenticate,
    observe,
    settled_run,
)


def seed_recognition_review(video):
    log_id = db.add_organize_log(
        "guangya", "/暂存甲/待识别/Series.S01E01.mkv", "", video.file_id, "manual",
        source_dir_id="101", original_parent_id=video.parent_id, original_name=video.name,
        current_parent_id=video.parent_id, current_name=video.name,
        operation_type="organize", media_type="tv",
    )
    db.add_organize_log_items(log_id, [{
        "file_id": video.file_id, "role": "video", "status": "manual",
        "original_parent_id": video.parent_id, "current_parent_id": video.parent_id,
        "original_name": video.name, "current_name": video.name,
        "size": video.size, "etag": video.etag,
    }])
    token = "isolated-review"
    confirmations.create_organize_confirmation(
        token=token, fingerprint=token, chat_id="", source_name="待识别",
        directory_path="/暂存甲/待识别", expires_at="2099-01-01 00:00:00",
        payload={
            "source_dir_id": "101", "source_parent_id": video.parent_id,
            "files": [{"file_id": video.file_id, "name": video.name, "parent_id": video.parent_id,
                       "size": video.size, "etag": video.etag}],
            "companions": [], "_notification_suppressed": True,
        },
    )
    return log_id, token


def correction_result(token):
    row = confirmations.get_organize_confirmation(token)
    assert row is not None and row["status"] == "completed", row
    result = json.loads(row["result_json"])
    assert result["resolution"] == "reorganized"
    return result


def queues():
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT source_id,state,attempts,last_error,pending_changes_json FROM strm_change_queue "
            "ORDER BY source_id, id"
        )]


def run_sync(client, worker, mode, *, status="success"):
    response = client.post(f"/api/strm/run/{mode}")
    assert response.status_code == 202, response.text
    view = settled_run(response.json()["run_id"], worker)
    assert view["status"] == status, view
    result = json.loads(view["result"])
    return {
        "id": view["id"], "status": view["status"],
        "mode": result["mode"], "sources": [source["id"] for source in result["sources"]],
        "correction_bindings": result["media_refresh_origin"]["options"]["correction_receipts"],
    }


def restore_legacy_receipt(token, log_id, original):
    old_entry = original["_correction_receipts"][str(log_id)].copy()
    old_entry.pop("strm_work")
    current = correction_result(token)
    current["_correction_receipts"][str(log_id)] = old_entry
    current["_downstream"] = old_entry["downstream"]
    with db.get_conn() as conn:
        conn.execute("UPDATE organize_confirmations SET result_json=? WHERE token=?", (json.dumps(current), token))


@pytest.mark.parametrize("mode", [
    "one-source", "two-sources", "retired-before-claim", "reactivated-before-cleanup",
    "legacy-queued", "legacy-missing-evidence", "split-across-restart",
])
def test_reorganize_receipt_when_source_changes(monkeypatch, mode):
    retires_source = mode in {"retired-before-claim", "reactivated-before-cleanup", "legacy-queued", "legacy-missing-evidence"}
    a, b = {"id": "100", "name": "暂存甲"}, {"id": "200", "name": "正式乙"}
    branch = _dir("101", "待识别", "100")
    video = _file("video", "Series.S01E01.mkv", "101")
    cloud_roots = [_dir("100", a["name"]), _dir("200", b["name"])]
    tree = {"0": cloud_roots, "100": [branch], "101": [video], "200": []}
    cloud = CloudFixture(tree, {item.file_id: item for item in [*cloud_roots, branch, video]})

    cloud_client = cast(GuangYaClient, cloud)

    with initialized_web_runtime() as paths, media_refresh_providers("jellyfin"):
        config.set_and_save({"ENV_WEB_PASSWORD": "audit11-local-only-password"})
        worker, manager = scheduler.STRMScheduler(), organize_tasks.OrganizeTaskManager()
        endpoint = MediaEndpoint(paths.strm_dir / strm.STRM_SUBDIR)
        def service():
            return OrganizeCorrectionService(client=cloud_client, scraper=cast(TMDBScraper, _OfflineScraper()))

        monkeypatch.setattr(logs_api, "OrganizeCorrectionService", service)
        monkeypatch.setattr(organize_correction, "OrganizeCorrectionService", service)
        monkeypatch.setattr(logs_api, "get_organize_manager", lambda: manager)
        monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)
        monkeypatch.setattr(manager, "_wake_download_tracker", lambda: None)
        monkeypatch.setattr(scheduler, "get_scheduler", lambda: worker)
        monkeypatch.setattr(strm_api, "get_scheduler", lambda: worker)
        monkeypatch.setattr(worker, "_schedule_persisted_change_queue", lambda *args: {"ok": True, "queued": True})
        monkeypatch.setattr(scheduler, "sync_strm", lambda **kwargs: strm.sync_strm(client=cloud_client, **kwargs))
        monkeypatch.setattr(scheduler, "sync_strm_incremental", lambda **kwargs: strm.sync_strm_incremental(client=cloud_client, **kwargs))
        monkeypatch.setattr(refresh, "get_media_refresh_coordinator", lambda: Mock())
        try:
            with TestClient(create_app(start_background=False)) as client:
                authenticate(client)
                saved = client.post("/api/config", json={
                    "GY_STRM_SOURCE_DIRS": [b] if mode == "one-source" else [a, b],
                    "STRM_ROOT": str(paths.strm_dir), "GY_STRM_BASE_URL": "http://127.0.0.1:8137",
                    "STRM_SKIP_THRESHOLD_MB": 0, "STRM_METADATA_ENABLED": "0",
                    "GY_ORGANIZE_SOURCE_DIRS": [{"id": "101", "name": "待识别"}],
                    "GY_ORGANIZE_TARGET_DIR": "200", "GY_ORGANIZE_LINK_STRM": "1",
                    "GY_ORGANIZE_EMBY_REFRESH": "1", "GY_ORGANIZE_CLEAN_EMPTY": "0",
                    "GY_ORGANIZE_SMALL_FILE_MB": 0, "STRM_NOTIFY_ENABLED": "0", "TG_NOTIFICATION_ENABLED": "0",
                })
                assert saved.status_code == 200 and saved.json()["success"], saved.text
                old_pointer = None
                if mode != "one-source":
                    run_sync(client, worker, "full")
                    indexed, = strm_repo.list_strm_index("guangya:100")
                    old_pointer = Path(indexed["strm_path"])

                log_id, token = seed_recognition_review(video)
                query = "/api/logs/organize/confirmations/query"
                review, = client.post(query, json={
                    "confirmation_ids": [token], "status": "all", "include_correction_logs": True,
                }).json()["items"]
                assert review["log_ids"] == [log_id], review
                url = f"/api/logs/organize/{log_id}/reorganize"
                candidate = {**CANDIDATE, "season": 1, "episode": 1, "confirmation_id": token}
                response = client.post(f"{url}/preview", json=candidate)
                assert response.status_code == 200, response.text
                preview = response.json()

                # Park only the in-memory admission of the already-persisted change.
                assert worker._run_lock.acquire(blocking=False)
                try:
                    with monkeypatch.context() as hold:
                        hold.setattr(worker, "_queue_organize_trigger", lambda *_a, **_k: {"ok": True, "queued": True})
                        updated = client.post(url, json={
                            **candidate, "operation_token": "audit11-correction",
                            "expected_version": preview["version"], "preview_digest": preview["preview_digest"],
                        })
                        assert updated.status_code == 200, updated.text
                        task_id = updated.json()["task_id"]

                        def task_state():
                            row = manager.task_status()
                            return row if row.get("id") == task_id and row["status"] not in {"queued", "running", "stopping"} else None

                        task = observe(task_state)
                finally:
                    worker._run_lock.release()
                assert task["status"] == "completed", task
                assert cloud.infos["video"].parent_id != "101"
                chosen_before = correction_result(token)
                assert chosen_before["_downstream"]["strm"] == "已排队", chosen_before
                queued_before = queues()
                marker_counts = {
                    row["source_id"]: [change[confirmations.CORRECTION_STRM_KEY]["change_count"]
                                      for change in json.loads(row["pending_changes_json"])]
                    for row in queued_before
                }
                assert marker_counts == ({"200": [1]} if mode == "one-source" else {"100": [2], "200": [2]})
                old_changes = json.loads(queued_before[0]["pending_changes_json"]) if mode == "split-across-restart" else []

                runs = []
                if mode == "legacy-queued":
                    restore_legacy_receipt(token, log_id, chosen_before)
                if retires_source:
                    if mode == "retired-before-claim":
                        with (
                            pytest.raises(RuntimeError, match="publish failed"),
                            db.reconcile_strm_retired_sources_transaction(
                                ["200"], [("100", a["name"], str(paths.strm_dir))],
                                configured_sources=[b], configured_strm_root=str(paths.strm_dir),
                            ),
                        ):
                            raise RuntimeError("publish failed")
                        assert correction_result(token) == chosen_before
                        assert queues() == queued_before and not db.list_strm_retired_sources()
                    saved = client.post("/api/config", json={"GY_STRM_SOURCE_DIRS": [b]})
                    assert saved.status_code == 200 and saved.json()["success"], saved.text
                    assert [row["source_id"] for row in db.list_strm_retired_sources()] == ["100"]
                    if mode == "legacy-missing-evidence":
                        restore_legacy_receipt(token, log_id, chosen_before)
                if mode == "split-across-restart":
                    assert strm_repo.reschedule_strm_change_targets(old_changes, not_before_seconds=60) == 1
                runs.append(run_sync(client, worker, "fast"))
                assert strm_repo.list_strm_index("guangya:200")
                if mode == "split-across-restart":
                    assert runs[-1]["sources"] == ["200"]
                    pending = correction_result(token)["_downstream"]
                    assert "已排队" in pending["strm"] and "完成" in pending["strm"]
                    assert worker.stop()
                    db.init_db()
                    worker = scheduler.STRMScheduler()
                    assert strm_repo.reschedule_strm_change_targets(old_changes, not_before_seconds=0) == 1
                    runs.append(run_sync(client, worker, "fast"))
                    assert runs[-1]["sources"] == ["100"]
                if retires_source:
                    partial_receipt = correction_result(token)["_downstream"]
                    if mode != "legacy-missing-evidence":
                        assert "等待完整校准" in partial_receipt["strm"] and "完成" in partial_receipt["strm"]
                        assert "Jellyfin" in partial_receipt["media_refresh"]
                    if mode == "retired-before-claim":
                        assert old_pointer is not None
                        saved_bytes = old_pointer.read_bytes()
                        old_pointer.write_text("http://manual.invalid/edited-pointer", encoding="utf-8")
                        blocked = run_sync(client, worker, "full", status="partial")
                        assert blocked["status"] == "partial" and old_pointer.exists()
                        assert correction_result(token)["_downstream"] == partial_receipt
                        assert [row["source_id"] for row in db.list_strm_retired_sources()] == ["100"]
                        old_pointer.write_bytes(saved_bytes)
                    if mode == "reactivated-before-cleanup":
                        saved = client.post("/api/config", json={"GY_STRM_SOURCE_DIRS": [a, b]})
                        assert saved.status_code == 200 and saved.json()["success"], saved.text
                    runs.append(run_sync(client, worker, "full"))
                    runs.append(run_sync(client, worker, "fast"))
                    assert not db.list_strm_retired_sources()
                assert not strm_repo.list_strm_index("guangya:100")
                assert len(list(paths.strm_dir.rglob("*.strm"))) == 1
                if mode == "split-across-restart":
                    update = confirmations.update_reorganized_downstream

                    def fail_first_projection(*args, **kwargs):
                        if kwargs.get("refresh_projection") and kwargs["run_id"] == runs[0]["id"]:
                            raise OSError("fixture: receipt projection unavailable")
                        return update(*args, **kwargs)

                    with monkeypatch.context() as fault:
                        fault.setattr(confirmations, "update_reorganized_downstream", fail_first_projection)
                        _, groups = drain_refresh(endpoint)
                    assert len(endpoint.posts) == 1
                    entry = correction_result(token)["_correction_receipts"][str(log_id)]
                    old_source_receipt, = entry["strm_work"]["200"]["changes"].values()
                    assert "已排队" in old_source_receipt["downstream"]["media_refresh"]
                    assert entry["run_id"] == runs[-1]["id"] > old_source_receipt["run_id"]
                    db.init_db()
                    refresh_queue.recover_media_refresh_leases()
                    scheduler.reconcile_strm_media_refresh_results()
                    assert len(endpoint.posts) == 1
                else:
                    _, groups = drain_refresh(endpoint)
                assert groups and endpoint.posts
                assert refresh_queue.media_refresh_queue_status()["paths"] == 0
                assert strm_repo.seconds_until_next_strm_change_target() is None
                chosen_after = correction_result(token)
                user_item, = client.post(query, json={"confirmation_ids": [token], "status": "all"}).json()["items"]
                actual = chosen_after["_downstream"]
                assert user_item["downstream"] == actual
                after_queue = queues()
                expected_queue = {"200": "completed"}
                if mode != "one-source":
                    expected_queue["100"] = "stopped" if retires_source else "completed"
                assert {row["source_id"]: row["state"] for row in after_queue} == expected_queue
                if mode == "legacy-missing-evidence":
                    assert actual["strm"] == "回执缺失" and actual["partial"]
                    assert user_item["downstream_run_id"] == 0
                else:
                    assert actual == {
                        "strm": "完成", "media_refresh": "Jellyfin 请求已受理", "partial": False, "error": "",
                    }
                    assert user_item["downstream_run_id"] in {run["id"] for run in runs}
                    assert all(item["operation_token"] == "audit11-correction"
                               for run in runs for item in run["correction_bindings"])
                    if mode == "retired-before-claim":
                        failures = {"strm": "失败", "media_refresh": "未完成", "partial": True, "error": "late callback"}
                        confirmations.update_reorganized_downstream(
                            token, log_id, "audit11-correction", failures, run_id=runs[-1]["id"] + 1,
                            strm_targets={"100": [confirmations.correction_strm_change_key({"file_id": "video"})]},
                            refresh_projection=True,
                        )
                        assert correction_result(token) == chosen_after
        finally:
            manager.shutdown()
            assert worker.stop()
