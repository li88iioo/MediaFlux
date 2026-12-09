"""Web 与 Agent 取消积压共享冻结服务；接口需登录和显式确认。"""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import config
from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.main import create_app
from app.modules.strm import STRM_SUBDIR, sync_strm
from app.modules.strm_metadata_worker import STRMMetadataWorker
from app.repositories import strm as strm_repo
from app.repositories.media_refresh_queue import claim_due_media_refreshes
from tests.support import IsolatedDatabaseTestCase, initialized_web_runtime
from tests.test_config_empty_values_api import login
from tests.test_strm_index_diagnostics import _api_client
from tests.test_strm_metadata_queue import _Response, _TreeClient, _job


def test_cancelling_backlog_keeps_installed_metadata_refresh(tmp_path):
    with initialized_web_runtime():
        root = str(tmp_path)
        config.set_and_save({
            "GY_STRM_SOURCE_DIRS": '[{"id":"source","name":"电影"}]',
            "STRM_ROOT": root, "STRM_METADATA_ENABLED": "true", "STRM_METADATA_EXTS": "nfo",
            "JELLYFIN_ENABLED": "true", "JELLYFIN_URL": "http://jellyfin.invalid",
            "JELLYFIN_API_KEY": "synthetic", "EMBY_ENABLED": "false",
        })
        cloud = cast(GuangYaClient, _TreeClient({"source": [
            GuangYaFile("movie", "Movie.nfo", False, 8, "movie-etag", "source"),
            GuangYaFile("queued", "Queued.nfo", False, 8, "queued-etag", "source"),
        ]}))
        with TestClient(create_app(start_background=False)) as client:
            headers = login(client)
            endpoint = "/api/strm/metadata/cancel-pending"

            def preview():
                response = client.post(endpoint + "/preview", json={}, headers=headers)
                assert response.status_code == 200, response.text
                return response.json()

            def confirm(token):
                return client.post(endpoint, json={"confirmation_token": token, "confirm": True}, headers=headers)

            # 相同文件版本仍在旧目标，其新路径下载待办也应可以取消。
            previous = tmp_path / STRM_SUBDIR / "Previous" / "Queued.nfo"
            previous.parent.mkdir(parents=True)
            previous.write_bytes(b"metadata")
            strm_repo.upsert_strm_index(
                "guangya-meta:source", "queued", "queued-etag", 8, "Queued.nfo", str(previous),
                "sha256:" + hashlib.sha256(b"metadata").hexdigest(),
            )
            scan = sync_strm("source", "http://play.invalid", root, client=cloud, metadata_exts={"nfo"})
            assert scan["metadata_queued"] == 2
            before_install = preview()
            assert before_install["preview"]["count"] == 2
            with db.get_conn() as conn:
                conn.execute(
                    "CREATE TRIGGER audit_refresh_failure BEFORE INSERT ON strm_refresh_outbox "
                    "BEGIN SELECT RAISE(ABORT,'isolated-refresh-store'); END"
                )
            worker = STRMMetadataWorker()
            worker._client = cloud
            with patch("app.modules.strm.requests.get", return_value=_Response()) as download:
                assert worker._process_one()
            download.assert_called_once()
            installed = tmp_path / STRM_SUBDIR / "Movie.nfo"
            assert installed.read_bytes() == b"metadata"
            assert strm_repo.count_strm_metadata_jobs()["retry_wait"] == 1
            assert strm_repo.list_strm_refresh_entries() == []

            assert confirm(before_install["confirmation_token"]).status_code == 409
            after_install = preview()
            assert after_install["preview"]["count"] == 1
            assert after_install["preview"]["retry_wait"] == 0
            response = confirm(after_install["confirmation_token"])
            assert response.status_code == 200, response.text
            assert response.json()["cancelled"] == 1
            assert {row["file_id"]: row["status"] for row in strm_repo.list_strm_metadata_queue()} == {
                "movie": "retry_wait", "queued": "cancelled",
            }
            status = client.get("/api/strm/metadata/status").json()
            assert (status["retry_wait"], status["cancellable"]) == (1, 0)

            with db.get_conn() as conn:
                conn.execute("DROP TRIGGER audit_refresh_failure")
                conn.execute("UPDATE strm_metadata_queue SET next_attempt_at=? WHERE file_id='movie'", (db.now(),))
            resumed = STRMMetadataWorker()
            resumed._client = cloud
            with patch("app.modules.strm.requests.get", side_effect=AssertionError("must reuse installation")) as download:
                assert resumed._process_one()
            download.assert_not_called()
            assert {row["file_id"]: row["status"] for row in strm_repo.list_strm_metadata_queue()} == {
                "movie": "completed", "queued": "cancelled",
            }
            assert installed.read_bytes() == b"metadata"
            resumed._flush_media_refresh(force=True)
            claimed = claim_due_media_refreshes(owner="isolated-refresh", limit=8)
            assert [(group["provider"], group["paths"]) for group in claimed] == [("jellyfin", [str(installed)])]
            assert not (installed.parent / "Queued.nfo").exists()
            assert previous.read_bytes() == b"metadata"

            installed.unlink()
            scan = sync_strm("source", "http://play.invalid", root, client=cloud, metadata_exts={"nfo"})
            assert scan["metadata_queued"] == 2
            assert any(row["file_id"] == "movie" for row in strm_repo.list_strm_index("guangya-meta:source"))
            redownload = preview()
            assert redownload["preview"]["count"] == 2
            requeued = confirm(redownload["confirmation_token"])
            assert requeued.status_code == 200, requeued.text
            assert requeued.json()["cancelled"] == 2


class MetadataManagementApiTests(IsolatedDatabaseTestCase):
    def setUp(self):
        with db.get_conn() as conn:
            conn.execute("DELETE FROM strm_metadata_queue")

    def test_disabled_queue_preview_confirm_replay_and_files_preserved(self):
        strm_repo.enqueue_strm_metadata_jobs([_job()])
        with tempfile.TemporaryDirectory() as root:
            existing = Path(root) / "present.nfo"
            existing.write_text("keep")
            # 暂停伴随同步仍保留有效来源；空来源列表会在启动时按 S02 退役待办。
            config.set_and_save({
                "GY_STRM_SOURCE_DIRS": '[{"id":"source","name":"整理"}]',
                "STRM_ROOT": root,
                "STRM_METADATA_ENABLED": "false",
            })
            before = strm_repo.list_strm_metadata_queue()
            with TestClient(create_app(start_background=False)) as client:
                headers = login(client)
                self.assertEqual(strm_repo.list_strm_metadata_queue(), before)
                response = client.post(
                    "/api/strm/metadata/cancel-pending/preview",
                    json={},
                    headers=headers,
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["preview"]["count"], 1)
                self.assertFalse(response.json()["preview"]["enabled"])
                self.assertEqual(strm_repo.count_strm_metadata_jobs()["queued"], 1)
                token = response.json()["confirmation_token"]
                invalid = client.post(
                    "/api/strm/metadata/cancel-pending",
                    json={"confirmation_token": token, "confirm": False},
                    headers=headers,
                )
                self.assertEqual(invalid.status_code, 400)
                self.assertEqual(strm_repo.list_strm_metadata_queue(), before)
                confirmed = client.post(
                    "/api/strm/metadata/cancel-pending",
                    json={"confirmation_token": token, "confirm": True},
                    headers=headers,
                )
                self.assertEqual(confirmed.status_code, 200, confirmed.text)
                self.assertEqual(confirmed.json()["cancelled"], 1)
                self.assertEqual(confirmed.json()["files_deleted"], 0)
                self.assertFalse(confirmed.json()["enabled"])
                self.assertEqual(strm_repo.count_strm_metadata_jobs()["cancelled"], 1)
                self.assertEqual(strm_repo.count_strm_metadata_jobs()["queued"], 0)
                replay = client.post(
                    "/api/strm/metadata/cancel-pending",
                    json={"confirmation_token": token, "confirm": True},
                    headers=headers,
                )
                self.assertEqual(replay.status_code, 409)
            self.assertEqual(existing.read_text(), "keep")

    def test_status_reports_worker_without_raw_path_or_identifier(self):
        raw = {
            "enabled": False,
            "worker_running": True,
            "consumer_active": True,
            "running": 0,
            "queued": 10,
            "current_job_id": 999,
            "last_error_type": "private",
        }
        with (
            tempfile.TemporaryDirectory() as root,
            _api_client(Path(root)) as (client, _csrf),
            patch(
                "app.modules.strm_metadata_worker.get_strm_metadata_worker"
            ) as worker,
        ):
            worker.return_value.status.return_value = raw
            response = client.get("/api/strm/metadata/status")
            self.assertEqual(response.status_code, 200)
            value = response.json()
            self.assertEqual(value["state"], "paused")
            self.assertTrue(value["worker_running"])
            self.assertNotIn("current_job_id", value)
            self.assertNotIn("last_error_type", value)

    def test_anonymous_cannot_read_or_prepare(self):
        with (
            tempfile.TemporaryDirectory() as root,
            _api_client(Path(root), login=False) as (client, _csrf),
        ):
            self.assertEqual(client.get("/api/strm/metadata/status").status_code, 401)
            self.assertIn(
                client.post(
                    "/api/strm/metadata/cancel-pending/preview", json={}
                ).status_code,
                (401, 403),
            )

    def test_no_snapshot_no_mutation(self):
        strm_repo.enqueue_strm_metadata_jobs([_job()])
        with tempfile.TemporaryDirectory() as root:
            config.set_and_save({
                "GY_STRM_SOURCE_DIRS": '[{"id":"source","name":"整理"}]',
                "STRM_ROOT": root,
                "STRM_METADATA_ENABLED": "false",
            })
            before = strm_repo.list_strm_metadata_queue()
            with TestClient(create_app(start_background=False)) as client:
                headers = login(client)
                self.assertEqual(strm_repo.list_strm_metadata_queue(), before)
                response = client.post(
                    "/api/strm/metadata/cancel-pending",
                    json={"confirm": True, "confirmation_token": "forged"},
                    headers=headers,
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(strm_repo.list_strm_metadata_queue(), before)
        self.assertEqual(strm_repo.count_strm_metadata_jobs()["queued"], 1)
