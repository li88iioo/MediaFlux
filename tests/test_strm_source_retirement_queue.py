import json
import re
import time
from typing import cast
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import tests  # noqa: F401 - initialize isolated paths before app import
from app import config
from app import database as db
from app.clients.guangya import GuangYaClient
from app.main import create_app
from app.modules import directory_scrape, organize_tasks, scheduler, strm
from app.modules import media_refresh_coordinator as refresh
from app.modules.organize import OrganizeRules
from app.modules.scraper import TMDBScraper
from app.repositories import download_requests as download_repo
from app.repositories import media_refresh_queue as refresh_queue
from app.repositories import strm as strm_repo
from app.repositories import strm_request_ownership as ownership
from app.routes import guangya_scrape_api, strm_api
from tests.support import (
    PagedDirectoryTestMixin,
    initialized_web_runtime,
    isolated_test_database,
    media_refresh_providers,
)
from tests.test_deep_audit_media_chain import MediaEndpoint, drain_refresh
from tests.test_guangya_directory_scrape import (
    _dir,
    _DirectoryScrapeTMDB,
    _file,
    _MutableTreeClient,
)


class CloudFixture(_MutableTreeClient, PagedDirectoryTestMixin):
    credentials_current = True
    logged_in = True


def authenticate(client):
    username, password = config.web_credentials()
    login = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text)
    assert login is not None
    response = client.post("/login", data={"csrf_token": login[1], "username": username, "password": password},
                           follow_redirects=False)
    assert response.status_code == 302
    page = client.get("/settings")
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    assert csrf is not None
    client.headers["X-CSRF-Token"] = csrf[1]


def observe(read, *, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := read():
            return result
        time.sleep(0.02)
    raise AssertionError("local worker did not settle")


def task_rows():
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT source_id,state,attempts,last_error FROM strm_change_queue ORDER BY source_id",
        )]


def settled_run(run_id, scheduler_instance):
    def read():
        row = db.get_task_run(run_id)
        return dict(row) if row and row["status"] != "running" and not scheduler_instance._running else None
    return observe(read)


def archive(client, directory_id):
    endpoint = "/api/guangya/directory-scrape"
    inspected = client.post(endpoint + "/inspect", json={"directory_id": directory_id})
    assert inspected.status_code == 200, inspected.text
    preview = client.post(endpoint + "/preview", json={
        "inspection_id": inspected.json()["inspection_id"], "tmdb_id": "1726", "media_type": "movie",
    })
    assert preview.status_code == 200, preview.text
    assert len(preview.json()["plans"]) == 1
    run = client.post(endpoint + "/run", json={"mode": "manual", "preview_id": preview.json()["preview_id"]})
    assert run.status_code == 202, run.text

    def read():
        status = client.get("/api/guangya/organize/status", params={"task_id": run.json()["task_id"]})
        assert status.status_code == 200, status.text
        view = status.json()
        return view if view["status"] not in {"running", "queued"} else None

    settled = observe(read)
    assert settled["status"] == "completed" and settled["result"]["stats"]["moved"] == 1, settled
    return settled["result"]["stats"]


def archive_while_busy(client, worker, monkeypatch, directory_id):
    # Simulate a busy consumer only after the real archive and queue handoff commit.
    assert worker._run_lock.acquire(blocking=False)
    try:
        with monkeypatch.context() as held:
            held.setattr(worker, "_queue_organize_trigger", lambda *_a, **_k: {"ok": True, "queued": True})
            stats = archive(client, directory_id)
    finally:
        worker._run_lock.release()
    assert stats["strm"]["ok"] and stats["strm"]["queued"]
    return stats


def indexes():
    return {source_id: [dict(row) for row in strm_repo.list_strm_index(f"guangya:{source_id}")]
            for source_id in ("100", "200")}


@pytest.mark.parametrize("mode", ["retired-source", "both-active", "restart-fast"])
def test_archive_keeps_syncing_other_sources(monkeypatch, mode):
    retire_source = mode != "both-active"
    source_a, source_b = {"id": "100", "name": "甲"}, {"id": "200", "name": "乙"}
    configured_sources = [source_a, source_b]
    roots = [_dir("100", "甲"), _dir("200", "乙"), _dir("101", "钢铁侠"), _dir("201", "钢铁侠")]
    a = _file("video-a", "Iron.Man.2008.mkv", "101")
    b = _file("video-b", "Iron.Man.2008.mkv", "201")
    cloud = CloudFixture({"0": roots, "100": [], "200": [], "101": [a], "201": [b]},
                         {item.file_id: item for item in [*roots, a, b]})
    assert cloud.list_dir("100") == cloud.list_dir("200") == []
    cloud_client = cast(GuangYaClient, cloud)
    with initialized_web_runtime() as paths, media_refresh_providers("jellyfin"):
        config.set_and_save({"ENV_WEB_PASSWORD": "audit10-local-only-password"})
        active_target = "100"
        service = directory_scrape.DirectoryScrapeService(
            client=cloud_client, scraper=cast(TMDBScraper, _DirectoryScrapeTMDB()),
            store=directory_scrape.DirectoryScrapeStore(),
            rules_loader=lambda: OrganizeRules(target_dir_id=active_target, link_strm=True, emby_refresh=True,
                                              clean_empty=False, notify_enabled=False,
                                              media_info_enabled=False, media_probe_enabled=False, small_file_mb=0),
        )
        manager = organize_tasks.OrganizeTaskManager()
        worker = scheduler.STRMScheduler()
        monkeypatch.setattr(guangya_scrape_api, "get_directory_scrape_service", lambda: service)
        monkeypatch.setattr(directory_scrape, "get_directory_scrape_service", lambda: service)
        monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)
        monkeypatch.setattr(manager, "_wake_download_tracker", lambda: None)
        monkeypatch.setattr(scheduler, "get_scheduler", lambda: worker)
        monkeypatch.setattr(strm_api, "get_scheduler", lambda: worker)
        monkeypatch.setattr(worker, "_schedule_persisted_change_queue", lambda *args: {"ok": True, "queued": True})
        monkeypatch.setattr(scheduler, "sync_strm", lambda **kwargs: strm.sync_strm(client=cloud_client, **kwargs))
        monkeypatch.setattr(scheduler, "sync_strm_incremental", lambda **kwargs: strm.sync_strm_incremental(client=cloud_client, **kwargs))
        monkeypatch.setattr(refresh, "get_media_refresh_coordinator", lambda: Mock())
        endpoint = MediaEndpoint(paths.strm_dir / strm.STRM_SUBDIR)
        try:
            with TestClient(create_app(start_background=False)) as client:
                authenticate(client)
                configured = client.post("/api/config", json={
                    "GY_STRM_SOURCE_DIRS": configured_sources, "STRM_ROOT": str(paths.strm_dir),
                    "GY_STRM_BASE_URL": "http://127.0.0.1:8137", "STRM_SKIP_THRESHOLD_MB": 0,
                    "STRM_METADATA_ENABLED": "0", "GY_ORGANIZE_EMBY_REFRESH": "1",
                    "STRM_NOTIFY_ENABLED": "0", "TG_NOTIFICATION_ENABLED": "0",
                })
                assert configured.status_code == 200, configured.text

                archive_while_busy(client, worker, monkeypatch, "101")
                assert [(row["source_id"], row["state"]) for row in task_rows()] == [("100", "queued")]

                if retire_source:
                    changed = client.post("/api/config", json={"GY_STRM_SOURCE_DIRS": [source_b]})
                    assert changed.status_code == 200 and changed.json()["success"], changed.text
                    assert [row["source_id"] for row in db.list_strm_retired_sources()] == ["100"]
                active_target = "200"
                if mode == "restart-fast":
                    archive_while_busy(client, worker, monkeypatch, "201")
                    assert worker.stop()
                    worker = scheduler.STRMScheduler()
                    assert db.get_last_task_run("strm_sync") is None
                    worker._recover_change_queue()
                    downstream = observe(lambda: db.get_last_task_run("strm_sync"))
                else:
                    second = archive(client, "201")
                    assert second["strm"]["ok"], second
                    downstream = db.get_last_task_run("strm_sync")
                assert cloud.infos[b.file_id].parent_id != b.parent_id
                assert downstream is not None
                completed = settled_run(downstream["id"], worker)
                assert completed["status"] == "success", completed
                if mode == "restart-fast":
                    assert json.loads(completed["result"])["mode"] == "fast"
                    assert [row["source_id"] for row in db.list_strm_retired_sources()] == ["100"]
                assert bool(indexes()["100"]) == (not retire_source)
                expected = [("100", "stopped" if retire_source else "completed", 0), ("200", "completed", 0)]
                assert [(row["source_id"], row["state"], row["attempts"]) for row in task_rows()] == expected
                assert strm_repo.seconds_until_next_strm_change_target() is None
                if retire_source:
                    before = task_rows()
                    for sync_mode in ("full", "fast"):
                        response = client.post(f"/api/strm/run/{sync_mode}")
                        assert response.status_code == 202, response.text
                        replay = settled_run(response.json()["run_id"], worker)
                        assert replay["status"] == "success", replay
                        assert task_rows() == before
                    if mode == "restart-fast":
                        late = worker.run_blocking("organize", organize_changes=[change("100", "late-cloud-callback")])
                        assert late["ok"] and late["mode"] == "fast_noop"
                        assert not strm_repo.count_pending_strm_change_targets()

                indexed_b, = indexes()["200"]
                pointer = paths.strm_dir / strm.STRM_SUBDIR
                matches = [candidate for candidate in pointer.rglob("*.strm") if b.file_id in candidate.read_text()]
                assert len(matches) == 1
                assert indexed_b["file_id"] == b.file_id
                assert not db.list_strm_retired_sources()
                _, groups = drain_refresh(endpoint)
                assert groups and endpoint.posts, (groups, endpoint.posts)
                assert refresh_queue.media_refresh_queue_status()["paths"] == 0
        finally:
            service.close()
            manager.shutdown()
            worker.stop()


def change(source_id, file_id):
    return {"source_id": source_id, "kind": "video", "action": "upsert",
            "file_id": file_id, "name": f"{file_id}.mkv", "parent_id": source_id}


def completed_archive_request(key):
    request_id, _ = download_repo.create_download_request(key, "magnet")
    download_repo.update_download_request(
        request_id, status="completed", targets="guangya", gy_status="completed",
        organize_started=1, organize_task_id=key, organize_status="completed",
    )
    return request_id


def archive_receipt(request_id):
    row = download_repo.get_download_request(request_id)
    assert row is not None
    return row["strm_status"], row["strm_error"]


def lease_key(lease):
    return {"expected_owner": lease["lease_owner"], "expected_lease_generation": lease["lease_generation"]}


def test_retirement_rolls_back_then_fences_leases_on_startup(tmp_path):
    with isolated_test_database():
        a, b = {"id": "100", "name": "甲"}, {"id": "200", "name": "乙"}
        root = str(tmp_path)
        db.reconcile_configured_strm_sources([a, b], root)
        request_a = completed_archive_request("retired-archive")
        request_b = completed_archive_request("active-archive")
        _, (owner_a,) = strm_repo.enqueue_strm_change_targets(
            [change("100", "old")], download_request_ids=[request_a], with_owners=True,
        )
        old, = strm_repo.claim_strm_change_targets(owner="interrupted", source_ids=["100"])
        strm_repo.enqueue_strm_change_targets([change("100", "newer")])
        strm_repo.enqueue_strm_change_targets([change("200", "active")], download_request_ids=[request_b])
        original = task_rows()
        with (
            pytest.raises(RuntimeError, match="rollback"),
            db.reconcile_strm_retired_sources_transaction(["200"], [("100", "甲", root)], configured_sources=[b]),
        ):
            raise RuntimeError("rollback before settings publication")
        assert task_rows() == original and not db.list_strm_retired_sources()
        assert ownership.request_owners_for_work("change", [old["id"]]) == [owner_a]
        assert strm_repo.renew_strm_change_target_leases([old], owner="interrupted") == 1

        db.init_db()
        assert archive_receipt(request_a) == ("failed", ownership.INTERRUPTED_ERROR)
        assert db.reconcile_configured_strm_sources([b], root) == ["100"]
        assert archive_receipt(request_a) == ("skipped", ownership.SOURCE_RETIRED_ERROR)
        assert not ownership.request_owners_for_work("change", [old["id"]])
        assert strm_repo.complete_strm_change_target(old["id"], **lease_key(old)) == "stale"
        assert strm_repo.fail_strm_change_target(old["id"], **lease_key(old)) == "stale"
        assert strm_repo.renew_strm_change_target_leases([old], owner="interrupted") == 0
        assert not ownership.update_strm_request_state(owner_a, strm_status="completed", strm_error="")

        active, = strm_repo.claim_strm_change_targets(owner="restarted")
        assert active["source_id"] == "200"
        assert strm_repo.complete_strm_change_target(active["id"], **lease_key(active)) == "completed"
        assert archive_receipt(request_b) == ("completed", "")

        # A late producer still has the previous config after file retirement finished.
        db.delete_strm_retired_source("100")
        strm_repo.enqueue_strm_change_targets([change("100", "late")], download_request_ids=[request_a])
        assert archive_receipt(request_a) == ("skipped", ownership.SOURCE_RETIRED_ERROR)
        assert strm_repo.seconds_until_next_strm_change_target() is None

        db.reconcile_configured_strm_sources([a, b], root)
        strm_repo.enqueue_strm_change_targets([change("100", "after-enable")], download_request_ids=[request_a])
        reopened, = strm_repo.claim_strm_change_targets(owner="new-worker")
        assert reopened["id"] == old["id"] and reopened["lease_generation"] > old["lease_generation"]
        assert [item["file_id"] for item in reopened["changes"]] == ["after-enable"]
        assert strm_repo.complete_strm_change_target(old["id"], **lease_key(old)) == "stale"
        assert strm_repo.complete_strm_change_target(reopened["id"], **lease_key(reopened)) == "completed"
        assert archive_receipt(request_a) == ("completed", "")


@pytest.mark.parametrize("independent_failure", [False, True], ids=["retired-proof", "independent-failure"])
def test_retirement_keeps_other_work_on_the_same_download(tmp_path, independent_failure):
    with isolated_test_database():
        a, b = {"id": "100", "name": "甲"}, {"id": "200", "name": "乙"}
        root = str(tmp_path)
        db.reconcile_configured_strm_sources([a, b], root)
        request_id = completed_archive_request("shared-archive")
        _, (owner,) = strm_repo.enqueue_strm_change_targets(
            [change("100", "retired"), change("200", "active")], download_request_ids=[request_id], with_owners=True,
        )
        old, = strm_repo.claim_strm_change_targets(owner="bad-source", source_ids=["100"])
        assert ownership.update_strm_request_state(owner, claimed_targets=[old], strm_status="failed", strm_error="a failed")
        assert strm_repo.fail_strm_change_target(old["id"], max_attempts=1, **lease_key(old)) == "failed"
        if independent_failure:
            download_repo.update_download_request(request_id, strm_status="failed", strm_error="independent failure")

        assert db.reconcile_configured_strm_sources([b], root) == ["100"]
        expected = ("failed", "independent failure") if independent_failure else ("queued", "")
        assert archive_receipt(request_id) == expected
        active, = strm_repo.claim_strm_change_targets(owner="healthy-source")
        assert active["source_id"] == "200"
        assert ownership.request_owners_for_work("change", [active["id"]], claimed_targets=[active]) == [owner]
        assert strm_repo.complete_strm_change_target(active["id"], **lease_key(active)) == "completed"
        expected = ("failed", "independent failure") if independent_failure else ("completed", "")
        assert archive_receipt(request_id) == expected
