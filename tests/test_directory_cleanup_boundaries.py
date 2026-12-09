"""真实 Web 清理入口保护云盘选中范围和本地配置根。"""

import json
from collections import Counter
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient

from app import config, database
from app.clients.guangya import GuangYaFile
from app.clients.tmdb import TMDBClient
from app.main import create_app
from app.modules.local_media_service import LocalMediaService
from app.modules.organize import OrganizeRules
from app.modules.scraper import TMDBScraper
from tests.support import initialized_web_runtime
from tests.test_config_empty_values_api import login
from tests.test_guangya_residual_cleanup import FakeCleanupClient


class CleanupCloud(FakeCleanupClient):
    supports_guarded_empty_directory_delete = True

    def __init__(self, move_after_scan):
        super().__init__()
        self.move_after_scan = move_after_scan
        self.reads = Counter()
        self.recycled = []
        self.directories = {
            "0": [self.directory(item, "0") for item in ("selected", "peer", "archive")],
            "selected": [self.directory("branch", "selected")],
            "branch": [self.directory("leaf", "branch")],
            "leaf": [], "peer": [], "archive": [],
        }

    @staticmethod
    def directory(file_id, parent_id):
        return GuangYaFile(file_id, file_id, True, parent_id=parent_id, etag=f"{file_id}-v1", updated_at=10)

    def move_directory(self, file_id, destination):
        item = self.file_info(file_id)
        assert item is not None
        self.directories[item.parent_id].remove(item)
        self.directories[destination].append(replace(
            item, parent_id=destination, etag=f"{file_id}-v2", updated_at=20,
        ))

    def list_dir(self, parent_id="0"):
        self.reads[parent_id] += 1
        if parent_id == "leaf" and self.reads[parent_id] == 2 and self.move_after_scan:
            self.move_directory(*self.move_after_scan)
        return super().list_dir(parent_id)

    def delete_empty_directory(self, file_id, *, expected_etag="", expected_updated_at=0):
        item = self.file_info(file_id)
        assert item is not None
        assert expected_etag == item.etag and expected_updated_at == item.updated_at
        deleted = super().delete_empty_directory(file_id, expected_etag=expected_etag)
        self.recycled.append((file_id, item.parent_id))
        return deleted


@pytest.fixture
def cleanup_web(monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail("目录清理用例禁止连接外部服务")

    monkeypatch.setattr("socket.socket.connect", deny_network)
    monkeypatch.setattr("socket.socket.connect_ex", deny_network)
    with initialized_web_runtime(), TestClient(create_app()) as web:
        yield web, login(web)


@pytest.mark.parametrize("movement", [
    None, ("leaf", "peer"), ("branch", "archive"), ("branch", "archive", "after_audit"),
], ids=["same-scope", "leaf-to-peer", "ancestor-to-archive", "ancestor-after-audit"])
def test_web_empty_cleanup_keeps_directories_moved_outside_selection(cleanup_web, monkeypatch, movement):
    web, headers = cleanup_web
    before_write = movement is not None and len(movement) == 3
    cloud = CleanupCloud(None if before_write else movement)
    monkeypatch.setattr("app.modules.organize.GuangYaClient", lambda: cloud)
    config.set_and_save({
        "GY_ORGANIZE_SOURCE_DIRS": json.dumps([{"id": name, "name": name} for name in ("selected", "peer")]),
        "GY_ORGANIZE_TARGET_DIR": "archive",
    })
    if before_write:
        add_audit = database.add_organize_delete_audit

        def move_after_audit(**fields):
            audit_id = add_audit(**fields)
            if fields["file_id"] == "leaf":
                cloud.move_directory("branch", "archive")
            return audit_id

        monkeypatch.setattr(database, "add_organize_delete_audit", move_after_audit)

    response = web.post(
        "/api/guangya/organize/clean-empty", headers=headers,
        json={"source_dirs": [{"id": "selected", "name": "selected"}]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] and body["partial"] is bool(movement)
    assert all(cloud.file_info(root_id) for root_id in ("selected", "peer", "archive"))
    with database.get_conn() as conn:
        audits = dict(conn.execute(
            "SELECT file_id,status FROM organize_delete_audit WHERE trigger='empty_dir_cleanup'"
        ))
    if movement is None:
        assert cloud.recycled == [("leaf", "branch"), ("branch", "selected")]
        assert audits == {"leaf": "success", "branch": "success"}
    elif movement[0] == "leaf":
        assert cloud.recycled == [("branch", "selected")]
        assert [item.file_id for item in cloud.list_dir("peer")] == ["leaf"]
        assert audits == {"leaf": "blocked", "branch": "success"}
    else:
        assert not cloud.recycled
        assert [item.file_id for item in cloud.list_dir("archive")] == ["branch"]
        assert [item.file_id for item in cloud.list_dir("branch")] == ["leaf"]
        assert audits == {"leaf": "blocked"}
        assert body["not_empty"] == 1
    assert body["cleaned"] == len(cloud.recycled)


@pytest.mark.parametrize("boundary", ["disjoint", "source", "target"])
def test_local_manual_archive_keeps_configured_directory_roots(cleanup_web, tmp_path, boundary):
    web, headers = cleanup_web
    url = "/api/local-media"
    source = tmp_path / "inbox"
    container = source / "nested"
    release = container / "release"
    peer_source = container if boundary == "source" else tmp_path / "peer"
    peer_target = container if boundary == "target" else tmp_path / "peer-archive"
    archive = tmp_path / "archive"
    for directory in (release, peer_source, peer_target, archive):
        directory.mkdir(parents=True, exist_ok=True)
    video_bytes = b"archive fixture"
    (release / "Fixture.Movie.2026.mkv").write_bytes(video_bytes)

    def save_source(name, root, target):
        response = web.post(f"{url}/sources", headers=headers, json={
            "name": name, "local_root": str(root), "media_type": "movie", "enabled": False,
            "targets": [{"category": "movie", "path": str(target)}],
        })
        assert response.status_code == 200, response.text
        return response.json()["id"]

    source_id = save_source("outer", source, archive)
    peer_id = save_source("peer", peer_source, peer_target)
    tmdb = Mock(spec=TMDBClient, api_key="fixture", config_error="")
    tmdb.detail.return_value = {"id": 7654, "title": "Fixture Movie", "release_date": "2026-01-01"}
    tmdb.get.return_value = tmdb.detail.return_value
    rules = OrganizeRules(
        region_split=False, year_split=False, clean_empty=True, small_file_mb=0,
        media_info_enabled=False, media_probe_enabled=False, emby_refresh=False,
    )
    with (
        closing(TMDBScraper(tmdb)) as scraper,
        closing(LocalMediaService(scraper=scraper)) as service,
        patch("app.routes.local_media_api.get_local_media_service", return_value=service),
        patch.object(OrganizeRules, "from_config", return_value=rules),
        patch("app.routes.local_media_api.notify_local_media_task"),
    ):
        inspected = web.post(f"{url}/inspect", headers=headers, json={"source_id": source_id, "path": str(release)})
        assert inspected.status_code == 200, inspected.text
        inspection = {"inspection_id": inspected.json()["inspection_id"]}
        preview = web.post(f"{url}/preview", headers=headers, json={**inspection, "tmdb_id": "7654", "media_type": "movie"})
        assert preview.status_code == 200 and preview.json()["status"] == "planned", preview.text
        execute = web.post(f"{url}/execute", headers=headers, json={**inspection, "preview_digest": preview.json()["preview_digest"]})
        assert execute.status_code == 200, execute.text

    result = execute.json()
    assert result["status"] == "completed" and result["warnings"] == []
    [archived] = result["moved"]
    assert Path(archived).is_relative_to(archive) and Path(archived).read_bytes() == video_bytes
    assert source.is_dir() and not release.exists()
    assert peer_source.is_dir() and peer_target.is_dir()
    assert container.is_dir() is (boundary != "disjoint")
    assert web.get(f"{url}/items", params={"source_id": peer_id}).status_code == 200
