"""本地归档路径与精准刷新回执的离线端到端契约。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

import tests  # noqa: F401  # isolate configuration and data before loading app
import pytest
import requests
from requests.adapters import BaseAdapter
from fastapi.testclient import TestClient

from app import config, database as db
from app.main import create_app
from app.modules.local_media_library import prepare_local_task_refresh, refresh_local_task_library
from app.modules.local_media_service import LocalMediaService
from app.modules.media_refresh_coordinator import MediaRefreshCoordinator, enqueue_media_refresh_paths
from app.modules.media_server_profiles import MediaServerProfile
from app.modules.organize import OrganizeRules
from app.modules.scraper import MatchResult, TMDBScraper
from app.repositories import local_media
from app.repositories.media_refresh_queue import claim_due_media_refreshes
from app.sdk import Local
from tests.support import initialized_web_runtime
from tests.test_config_empty_values_api import login
from tests.test_local_media_service import FakeScraper


class MediaWire(BaseAdapter):
    def __init__(self, provider):
        self.provider = provider
        self.folders = []
        self.items = {}
        self.read_timeout = False
        self.post_behavior = {}
        self.reads = []
        self.posts = []
        self.accepted = []

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        url = urlsplit(request.url)
        assert url.hostname == f"{self.provider}.invalid"
        path = url.path
        status, payload = 200, None
        if request.method == "POST":
            assert path.startswith("/Items/") and path.endswith("/Refresh"), path
            item_id = path.split("/")[2]
            self.posts.append(item_id)
            behavior = self.post_behavior.get(item_id, "ok")
            if behavior == "503":
                status = 503
            else:
                self.accepted.append(item_id)
                if behavior == "response_lost":
                    raise requests.ReadTimeout("test upstream accepted before the response was lost", request=request)
                status = 204
        else:
            assert request.method == "GET"
            parent_id = parse_qs(url.query).get("ParentId", [""])[0]
            self.reads.append((path, parent_id))
            if path == "/System/Info/Public":
                payload = {"ProductName": self.provider.capitalize()}
            elif path in {"/Library/VirtualFolders", "/Library/VirtualFolders/Query"}:
                payload = self.folders if path.endswith("VirtualFolders") else self.page(self.folders)
            else:
                assert path == "/Items" and parent_id in self.items, (path, parent_id)
                if self.read_timeout:
                    raise requests.ReadTimeout("test item lookup timed out", request=request)
                payload = self.page(self.items[parent_id])
        response = requests.Response()
        response.request, response.url, response.status_code = request, request.url, status
        response._content = json.dumps(payload).encode() if payload is not None else b""
        return response

    @staticmethod
    def page(items):
        return {"Items": items, "TotalRecordCount": len(items)}

    def close(self):
        pass


@pytest.fixture
def runtime(monkeypatch):
    with initialized_web_runtime() as paths:
        assert db.DB_PATH == paths.database_path
        config.set_and_save({
            "JELLYFIN_ENABLED": "1", "JELLYFIN_URL": "http://jellyfin.invalid", "JELLYFIN_API_KEY": "test-fixture",
            "EMBY_ENABLED": "1", "EMBY_URL": "http://emby.invalid", "EMBY_TOKEN": "test-fixture",
            "JELLYFIN_USER_ID": "audit", "EMBY_USER_ID": "audit",
        })
        wires = {name: MediaWire(name) for name in ("jellyfin", "emby")}
        create = MediaServerProfile.create_client

        def offline_client(profile, **options):
            client = create(profile, **options)
            client._session.mount("http://", wires[profile.server_type])
            return client

        monkeypatch.setattr(MediaServerProfile, "create_client", offline_client)
        rules = OrganizeRules(region_split=False, year_split=False, small_file_mb=0, clean_empty=False,
                              media_probe_enabled=False, link_strm=False)
        monkeypatch.setattr(OrganizeRules, "from_config", lambda *args, **kwargs: rules)
        yield wires, rules


def folder(library_id, name, *roots):
    return {"ItemId": library_id, "Name": name, "Locations": list(roots), "CollectionType": "tvshows"}


def server_item(item_id, path, *, kind="Series"):
    return {"Id": item_id, "Name": item_id, "Path": path, "Type": kind}


def source(root, key, provider, library_id, name, server_root):
    incoming, target = root / key / "incoming", root / key / "archive"
    incoming.mkdir(parents=True)
    target.mkdir()
    source_id = local_media.create_local_media_source(key, "", "", str(incoming), media_type="tv")
    return incoming, target, {"source_id": source_id, "category": "tv", "local_path": str(target),
                              "provider": provider, "library_id": library_id, "library_name": name,
                              "server_path": server_root}


def store_binding(binding):
    local_media.upsert_local_library_target(
        binding["source_id"], "tv", binding["local_path"], provider=binding["provider"],
        library_id=binding["library_id"], library_name=binding["library_name"], server_path=binding["server_path"],
    )


def archive(incoming, target, binding, positions=("S01E01", "S01E02"), *, title="Boundary Show"):
    originals = [incoming / f"{title.replace(' ', '.')}.{position}.mkv" for position in positions]
    for path in originals:
        path.write_bytes(path.name.encode())
    service = LocalMediaService(scraper=cast(TMDBScraper, FakeScraper(MatchResult(
        tmdb_id="42", title=title, year="2026", media_type="tv", confidence=1.0,
    ))))
    try:
        inspection = service.inspect_source("admin", binding["source_id"], incoming)
        preview = service.preview("admin", inspection["inspection_id"], "42", "tv")
        assert preview["status"] == "planned", preview
        task_id = service.create_manual_task("admin", inspection["inspection_id"], preview_digest=preview["preview_digest"])
        result = service.execute_task("admin", task_id)
    finally:
        service.close()
    task = local_media.get_local_media_task(task_id)
    assert task is not None
    assert result["status"] == task.status == "completed", result
    archived = sorted(Path(path) for path in result["moved"])
    assert len(archived) == len(originals) and all(path.is_relative_to(target) for path in archived)
    assert all(not path.exists() for path in originals)
    assert {path.read_bytes() for path in archived} == {path.name.encode() for path in originals}
    assert {row["target_path"] for row in local_media.list_local_media_task_items(task_id) if row["role"] == "video"} == {
        str(path) for path in archived
    }
    return task_id, [path.relative_to(target) for path in archived], result["media_refresh_status"]


def save_mappings(web, headers, bindings, **mappings):
    before = web.get("/api/media-libraries/overview").json()["mapping_revisions"]
    response = web.post("/api/media-libraries/mappings", headers=headers, json={
        "local_bindings": bindings, "strm_mappings": mappings,
        "expected_revisions": {scope: before[scope] for scope in ("local", *mappings)},
    })
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("overlap", [True, False], ids=["prefix-collision", "prefix-disjoint"])
def test_c74_real_archive_into_three_distinct_bindings(runtime, tmp_path, overlap):
    wires, _ = runtime
    jf, emby = wires["jellyfin"], wires["emby"]
    server_alias = tmp_path / "same-literal-different-mount"
    server_alias.mkdir()
    a = source(tmp_path, "A", "jellyfin", "same-id", "剧集", str(server_alias))
    b = source(tmp_path, "B", "emby", "same-id", "剧集", "//EmbyHost/Video/Shows")
    legacy = source(tmp_path, "old", "jellyfin", "old-id", "旧库", "")
    stream_root, legacy_root = "/jf/stream-view", "/jf/legacy-view"
    with TestClient(create_app(start_background=False)) as web:
        headers = login(web)
        save_mappings(web, headers, [a[2], b[2]], jellyfin=[
            {"local": str(server_alias if overlap else tmp_path / "disjoint"), "server": stream_root},
            {"local": str(legacy[1]), "server": legacy_root},
        ], emby=[])
        store_binding(legacy[2])  # an existing row from before server_path was required
        fixtures = [(a, str(server_alias), "jf-archive"), (b, b[2]["server_path"], "emby-archive"),
                    (legacy, legacy_root, "jf-legacy")]
        tasks = []
        for case, server_root, item_id in fixtures:
            incoming, target, binding = case
            task_id, paths, status = archive(*case)
            assert status == "queued" and len({path.parent for path in paths}) == 1
            tasks.append((binding, task_id, server_root, paths, item_id))
            wire = wires[binding["provider"]]
            roots = (server_root, stream_root) if case == a else (server_root,)
            wire.folders.append(folder(binding["library_id"], binding["library_name"], *roots))
            series = paths[0].parent.parent.as_posix()
            assert series != "." and paths[0].parent.name.startswith("Season ")
            wire.items[binding["library_id"]] = [server_item(item_id, f"{server_root}/{series}")]
            if case == a:
                for path in paths:
                    (server_alias / path).parent.mkdir(parents=True, exist_ok=True)
                    (server_alias / path).write_bytes(b"different-media")
                wire.items[binding["library_id"]].append(server_item("jf-other-root", f"{stream_root}/{series}"))
            if case != legacy:
                response = web.post("/api/media-libraries/path-test", headers=headers, json={
                    **binding, "source_kind": "local", "sample_path": str(target / paths[0]),
                })
                assert response.status_code == 200, response.text
                tested = response.json()
                assert tested["status"] == "matched" and tested["matches"][0]["id"] == binding["library_id"]
                assert tested["mapped_path"] == f"{server_root}/{paths[0].as_posix()}"
        assert jf.posts == emby.posts == []

    worker = MediaRefreshCoordinator()
    queued = {}
    while groups := claim_due_media_refreshes(owner=worker._owner, force=True, limit=1):
        group, = groups
        queued[(group["provider"], group["library_binding"]["id"])] = group["paths"]
        worker._process_group(group)
    assert worker.status()["completed_session"] == 3 and not worker.status()["paths"]
    observed_a = "jf-archive"
    assert sorted(jf.posts) == sorted([observed_a, "jf-legacy"]) and emby.posts == ["emby-archive"]
    for binding, task_id, server_root, paths, item_id in tasks:
        wire = wires[binding["provider"]]
        expected = observed_a if item_id == "jf-archive" else item_id
        queue_root = binding["local_path"] if item_id == "jf-legacy" else server_root
        assert queued[(binding["provider"], binding["library_id"])] == [f"{queue_root}/{paths[0].parent.as_posix()}"]
        before = len(wire.posts)
        result = Local.refresh_library(task_id)
        receipt = result["data"]["outcome"]
        target_root = server_root
        assert result["status"] == "completed" and receipt["endpoints"] == [f"/Items/{expected}/Refresh"]
        assert receipt["requested"] == 2 and receipt["succeeded_target_ids"] == [expected]
        assert {entry["target"] for entry in receipt["path_mappings"]} == {
            f"{target_root}/{path.as_posix()}" for path in paths
        }
        assert wire.posts[before:] == [expected]
    assert sorted(jf.posts) == sorted([observed_a, "jf-legacy"] * 2) and emby.posts == ["emby-archive"] * 2


def test_c74_server_path_does_not_prove_local_file_was_deleted(runtime, tmp_path):
    wires, _ = runtime
    wire = wires["emby"]
    server_alias = tmp_path / "only-the-server-knows-this-tree"
    server_alias.mkdir()  # Different empty tree under the same absolute path on the MediaFlux host.
    incoming, target, binding = source(tmp_path, "D", "emby", "mounted", "剧集", str(server_alias))
    store_binding(binding)
    task_id, paths, status = archive(incoming, target, binding)
    assert status == "queued"
    wire.folders = [folder("mounted", "剧集", str(server_alias))]
    wire.items["mounted"] = [server_item("root", str(server_alias), kind="Folder"),
                             server_item("desired", str(server_alias / paths[0].parent.parent))]
    fresh_client = MediaRefreshCoordinator()
    claimed, = claim_due_media_refreshes(owner=fresh_client._owner, force=True, limit=1)
    fresh_client._process_group(claimed)
    assert wire.posts == ["desired"]
    manual = Local.refresh_library(task_id)
    assert manual["status"] == "completed"
    receipt = manual["data"]["outcome"]
    assert receipt["endpoints"] == ["/Items/desired/Refresh"]
    assert wire.posts == ["desired", "desired"]


def test_unmarked_historical_binding_keeps_safe_paths_and_rejects_double_mapping(runtime, tmp_path):
    wires, _ = runtime
    wire = wires["emby"]
    local_path = tmp_path / "source" / "Archive"
    local_path.mkdir(parents=True)
    config.set_and_save({"EMBY_PATH_MAPPINGS": json.dumps([
        {"local": "/already-mapped", "server": "/other"},
        {"local": str(local_path.parent), "server": "/legacy"},
    ])})
    wire.folders = [folder("library", "剧集", "/already-mapped", "/other", "/legacy")]
    wire.items["library"] = [
        server_item("explicit-item", "/already-mapped/Archive"),
        server_item("wrong-item", "/other/Archive"),
        server_item("legacy-item", "/legacy/Archive"),
    ]
    assert enqueue_media_refresh_paths(
        ["/already-mapped/Archive", str(local_path)], providers=("emby",),
        library_binding={"id": "library", "name": "剧集"},
    ) == {"Emby": "queued"}
    coordinator = MediaRefreshCoordinator()
    [group] = claim_due_media_refreshes(owner=coordinator._owner, force=True)
    coordinator._process_group(group)
    assert wire.posts == ["legacy-item"]
    assert coordinator.status()["failed_session"] == 1 and not coordinator.status()["paths"]


def lease_rows():
    with db.get_conn() as connection:
        return [tuple(row) for row in connection.execute(
            "SELECT lease_key, lease_token, expires_at FROM agent_action_leases"
        )]


def only_emby_task(runtime, tmp_path, *, two_seasons=False):
    wires, rules = runtime
    rules.emby_refresh = False  # isolate subsequent explicit refresh from automatic work
    wire = wires["emby"]
    server_root = "/emby/shows"
    incoming, target, binding = source(tmp_path, "C", "emby", "only", "剧集", server_root)
    store_binding(binding)
    positions = ("S01E01", "S02E01") if two_seasons else ("S01E01", "S01E02")
    task_id, paths, status = archive(incoming, target, binding, positions)
    assert status == "skipped"
    wire.folders = [folder("only", "剧集", server_root)]
    wire.items["only"] = ([server_item(f"season-{index}", f"{server_root}/{path.parent.as_posix()}", kind="Season")
                           for index, path in enumerate(sorted(paths), 1)] if two_seasons else [
        server_item("series", f"{server_root}/{paths[0].parent.parent.as_posix()}")
    ])
    return wire, task_id


@pytest.mark.parametrize("fault", ["lookup_timeout", "no_location", "cancel", "response_lost", "503"])
def test_local_refresh_releases_lease_only_for_definite_zero_posts(runtime, tmp_path, fault):
    wire, task_id = only_emby_task(runtime, tmp_path)
    folders = wire.folders
    if fault == "lookup_timeout":
        wire.read_timeout = True
    elif fault == "no_location":
        wire.folders = [folder("only", "剧集", "/emby/new-root")]
    elif fault in {"response_lost", "503"}:
        wire.post_behavior["series"] = fault

    if fault == "cancel":
        preview = prepare_local_task_refresh(task_id)
        checks = iter((False, True))
        first = refresh_local_task_library(
            task_id, expected_fingerprint=preview["fingerprint"], cancelled=lambda: next(checks),
        )
        assert first["status"] == "cancelled"
    else:
        first = Local.refresh_library(task_id)
        assert first["status"] == ("outcome_unknown" if fault == "response_lost" else "unavailable")
        outcome = first["data"]["outcome"]
        attempted = fault in {"response_lost", "503"}
        assert outcome["post_attempts"] == int(attempted)
        assert outcome["endpoints"] == (["/Items/series/Refresh"] if attempted else [])
        assert outcome["unknown_target_ids"] == (["series"] if fault == "response_lost" else [])

    wire.folders, wire.read_timeout = folders, False
    wire.post_behavior.clear()
    if fault in {"response_lost", "503"}:
        assert wire.posts == ["series"] and len(lease_rows()) == 1
        [original_lease] = lease_rows()
        assert Local.refresh_library(task_id)["status"] == "conflict"
        assert wire.posts == ["series"] and lease_rows() == [original_lease]
    else:
        assert wire.posts == [] and lease_rows() == []
        assert Local.refresh_library(task_id)["status"] == "completed"
        assert wire.posts == ["series"]
        assert Local.refresh_library(task_id)["status"] == "conflict"
        assert wire.posts == ["series"]


@pytest.mark.parametrize("second", ["response_lost", "503"])
def test_local_refresh_reports_partial_acceptance_without_replaying(runtime, tmp_path, second):
    wire, task_id = only_emby_task(runtime, tmp_path, two_seasons=True)
    wire.post_behavior["season-2"] = second
    result = Local.refresh_library(task_id)
    assert result["status"] == "partial" and result["data"]["refreshed"] == 1
    receipt = result["data"]["outcome"]
    assert receipt["succeeded_target_ids"] == ["season-1"] and receipt["post_attempts"] == 2
    assert receipt["unknown_target_ids"] == (["season-2"] if second == "response_lost" else [])
    assert wire.posts == ["season-1", "season-2"]
    before = lease_rows()
    wire.post_behavior.clear()
    assert Local.refresh_library(task_id)["status"] == "conflict"
    assert lease_rows() == before and wire.posts == ["season-1", "season-2"]


def test_old_refresh_lease_cannot_release_a_new_owner(runtime):
    key = "a" * 64
    first = db.claim_agent_action_lease(key)
    assert first
    with db.get_conn() as conn:
        conn.execute("UPDATE agent_action_leases SET expires_at=0 WHERE lease_token=?", (first,))
    second = db.claim_agent_action_lease(key)
    assert second and second != first
    assert not db.release_agent_action_lease(key, first)
    assert db.claim_agent_action_lease(key) is None
    assert db.release_agent_action_lease(key, second)
