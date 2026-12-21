"""下载日志或跟踪器故障时，已受理分享仍沿原请求完成交接。"""
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

import tests  # noqa: F401 - isolate app import and runtime
from app import database as db
from app.clients.guangya import GuangYaFile
from app.modules import download_tracker, share_transfer
from app.repositories import download_requests as downloads
from app.routes import share_api
from tests.support import authenticated_session, isolated_test_database
from tests.test_telegram_guangya_share import SHARE_URL, FakeShareClient


@pytest.mark.parametrize("fault", ["none", "log-insert", "log-rollback", "tracker-wake"])
def test_web_share_receipt_after_known_provider_acceptance(monkeypatch, fault):
    cloud = FakeShareClient()
    store = share_transfer.ShareTransferPreviewStore()
    tracker = download_tracker.DownloadTracker()
    wake = Mock(side_effect=OSError("isolated tracker wake failure") if fault == "tracker-wake" else None)
    manager = Mock()
    manager.start.return_value = {"ok": True}
    reads = []
    cloud_list_dir = cloud.list_dir

    def file_info(directory_id):
        name, parent = cloud.create_dir_calls[0]
        return GuangYaFile(directory_id, name, True, parent_id=parent)

    def list_dir(directory_id="0"):
        if directory_id == "staging-dir-private-1":
            reads.append(directory_id)
            return [GuangYaFile("restored", "Episode 01.mkv", False, 1024, "fixture-etag", directory_id)]
        return cloud_list_dir(directory_id)

    monkeypatch.setattr(cloud, "file_info", file_info, raising=False)
    monkeypatch.setattr(cloud, "list_dir", list_dir)
    monkeypatch.setattr(share_api, "GuangYaClient", lambda: cloud)
    monkeypatch.setattr(share_api, "get_share_transfer_store", lambda: store)
    monkeypatch.setattr(share_transfer, "get", lambda k, d="": {
        "GY_SHARE_TARGET_DIR": "dir-private-1",
        "GY_SHARE_TARGET_DIR_NAME": "测试接收目录",
        "GY_ORGANIZE_TARGET_DIR": "archive",
    }.get(k, d))
    monkeypatch.setattr(download_tracker, "get_download_tracker", lambda: tracker)
    monkeypatch.setattr(tracker, "reload", wake)
    monkeypatch.setattr(download_tracker, "get", lambda k, d="": {"GY_ORGANIZE_TARGET_DIR": "archive"}.get(k, d))
    monkeypatch.setattr(download_tracker, "GuangYaClient", lambda: cloud)
    monkeypatch.setattr(download_tracker, "get_organize_manager", lambda: manager)

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="offline-share-receipt-audit")
    app.include_router(share_api.router)

    @app.post("/__fixture_login")
    def login(req: Request):
        req.session.update(authenticated_session(csrf_token="offline-share"))
        return {"ok": True}

    def transfer(web):
        preview = web.post("/api/share/inspect", headers={"X-CSRF-Token": "offline-share"},
                           json={"url": SHARE_URL})
        assert preview.status_code == 200, preview.text
        plan = preview.json()
        return web.post("/api/share/restore", headers={"X-CSRF-Token": "offline-share"}, json={
            "preview_id": plan["preview_id"], "file_ids": [plan["files"][0]["id"]],
            "target_dir_id": plan["target_id"], "target_dir_name": plan["target_name"],
        })

    with isolated_test_database("audit4-share.db"), TestClient(app) as web:
        assert web.post("/__fixture_login").status_code == 200
        if fault in {"log-insert", "log-rollback"}:
            conflict = "ABORT" if fault == "log-insert" else "ROLLBACK"
            with db.get_conn() as conn:
                conn.execute(
                    "CREATE TRIGGER reject_share_log BEFORE INSERT ON download_log "
                    f"WHEN NEW.source='guangya_share' BEGIN SELECT RAISE({conflict},'audit log insert'); END"
                )
        first = transfer(web)
        with db.get_conn() as conn:
            row, = conn.execute("SELECT * FROM download_requests WHERE kind='guangya_share'").fetchall()
        rid = row["id"]
        first_poll = web.get(f"/api/share/requests/{rid}")
        log_count = len(downloads.list_download_logs(source="guangya_share"))
        assert len(cloud.restore_calls) == len(cloud.create_dir_calls) == 1
        assert row["gy_isolated"] == 1 and row["gy_target_dir"] == "staging-dir-private-1"

        assert first.status_code == 200 and first.json()["request_id"] == rid, first.text
        assert row["status"] == row["gy_status"] == "completed"
        assert log_count == (0 if fault in {"log-insert", "log-rollback"} else 1)
        assert first_poll.json()["success"] is True
        assert rid in {candidate["id"] for candidate in downloads.list_active_download_requests()}
        duplicate = transfer(web)
        assert duplicate.status_code == 200 and duplicate.json()["duplicate"]
        assert duplicate.json()["request_id"] == rid

        db.init_db()
        final_poll = web.get(f"/api/share/requests/{rid}")
        assert final_poll.json()["success"] is True
        assert wake.call_count == 1
        cold_tracker = download_tracker.DownloadTracker()
        monkeypatch.setattr(cold_tracker, "_run_staging_reconciliation_if_due", lambda: 0)
        monkeypatch.setattr(cold_tracker, "_run_torrent_data_cleanup_if_due", lambda: 0)
        monkeypatch.setattr(cold_tracker, "_notify_completion", Mock())
        monkeypatch.setattr(cold_tracker, "_publish_lifecycle", Mock())
        first_scan = cold_tracker.run_once()
        downloads.update_download_request(rid, organize_next_retry_at=None)
        scans = [first_scan, cold_tracker.run_once()]
        assert scans == [1, 1] and len(reads) == 2
        manager.start.assert_called_once()
        assert manager.start.call_args.kwargs["download_request_ids"] == [rid]
        assert len(cloud.restore_calls) == len(cloud.create_dir_calls) == 1
