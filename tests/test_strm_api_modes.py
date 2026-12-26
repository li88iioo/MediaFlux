from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Barrier, Event
from time import monotonic, sleep
from typing import cast
from unittest.mock import Mock, patch

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import database as db
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.main import create_app
from app.modules import scheduler, strm
from app.modules.strm_metadata_worker import STRMMetadataWorker
from app.repositories import strm as strm_repo
from app.repositories.media_refresh_queue import (
    claim_due_media_refreshes,
    register_media_refresh_handoff,
    settle_media_refresh,
)
from app.routes import strm_api
from tests.support import initialized_web_runtime, media_refresh_providers
from tests.test_config_empty_values_api import login
from tests.test_strm_hardening import _TreeClient


def _call_with_scheduler(handler):
    scheduler = Mock()
    scheduler.validate_config.return_value = ""
    scheduler.trigger.return_value = {"ok": True}
    with patch.object(strm_api, "require_api_login"), patch.object(
        strm_api, "get_scheduler", return_value=scheduler
    ):
        response = handler(Mock())
    return scheduler, response


def test_only_explicit_fast_and_full_run_routes_are_registered():
    paths = {
        route.path
        for route in strm_api.router.routes
        if isinstance(route, APIRoute) and route.methods is not None and "POST" in route.methods
    }
    assert "/api/strm/run" not in paths
    assert "/api/strm/run/fast" in paths
    assert "/api/strm/run/full" in paths


def test_fast_run_endpoint_only_processes_trusted_change_queue():
    scheduler, response = _call_with_scheduler(strm_api.run_fast_now)
    scheduler.trigger.assert_called_once_with("manual", sync_mode="fast")
    assert response.status_code == 202


def test_paged_run_history_shares_public_fields_with_pinned_detail():
    unavailable = AssertionError("运行历史只能读取本地记录")
    with (
        initialized_web_runtime(),
        TestClient(create_app(start_background=False)) as web,
        patch.object(scheduler, "get_scheduler", side_effect=unavailable),
        patch.object(strm_api, "get_scheduler", side_effect=unavailable),
        patch.object(scheduler, "sync_strm", side_effect=unavailable),
        patch("socket.socket.connect", side_effect=unavailable) as connect,
        patch("socket.socket.connect_ex", side_effect=unavailable) as connect_ex,
    ):
        url = "/api/strm/runs"
        assert web.get(url, params={"limit": 6, "offset": 0}).status_code == 401
        login(web)
        empty = {"items": [], "total": 0, "returned": 0, "has_more": False, "next_offset": None,
                 "clearable_count": 0}
        empty_page = web.get(url, params={"limit": 6}).json()
        assert 0 < len(empty_page.pop("clear_snapshot")) <= 128
        assert empty_page == empty
        for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}, {"offset": 2**63}, {"offset": "invalid"}):
            assert web.get(url, params=params).status_code == 422

        valid_stats = {"scan_pages": 11, "directory_requests": 15, "read_retries": 2,
                       "created": 3, "updated": 0, "skipped": 1, "failed": 0, "cleaned": 4}
        original = db.add_task_run("strm_sync", " Cron ")
        db.finish_task_run(original, " SUCCESS ", result=json.dumps({
            "mode": " Full_Fallback ", "elapsed_seconds": 2.75, "base_url": "https://SECRET.invalid",
            "stats": {**valid_stats, "total": None, "generated": True, "metadata_skipped": -1,
                      "directories": 2.5, "scanned_files": "9", "error_samples": ["/SECRET"]},
            "media_refresh_results": {"status": "success", "providers": ["SECRET"]},
        }), error="/SECRET?token=SECRET")

        # 缺损历史和别名照样出现在正确的分页位置，进行中的记录沿用已持久化快照。
        expected = {original: "success"}
        for raw, status, result in (
            ("completed", "completed", "[]"),
            ("  SKIPPED ", "skipped", "broken-SECRET"),
            (" Error ", "error", '{"mode":"/SECRET","elapsed_seconds":NaN,"stats":["SECRET"]}'),
            ("interrupted", "interrupted", '{"elapsed_seconds":true}'),
            ("/SECRET", "unknown", "[" * 1500 + "0" + "]" * 1500),
        ):
            run_id = db.add_task_run("strm_sync", "/SECRET")
            db.finish_task_run(run_id, raw, result=result, error="SECRET")
            expected[run_id] = status
        active = db.add_task_run("strm_sync", "manual", status=" Started ")
        expected[active] = "started"
        db.add_task_run("organize", "manual")

        first = web.get(url, params={"limit": 6, "offset": 0})
        assert first.status_code == 200
        assert "SECRET" not in first.text
        page = first.json()
        items = page.pop("items")
        assert 0 < len(page.pop("clear_snapshot")) <= 128
        assert page == {"total": len(expected), "returned": 6, "has_more": True, "next_offset": 6,
                        "clearable_count": 5}
        assert items[0]["run_id"] == active and items[0]["finished_at"] == ""
        second = web.get(url, params={"offset": 6})
        assert second.status_code == 200
        assert "SECRET" not in second.text
        last_page = second.json()
        items += last_page.pop("items")
        last_page.pop("clear_snapshot")
        assert last_page == {"total": 7, "returned": 1, "has_more": False, "next_offset": None,
                             "clearable_count": 5}
        out_of_range = web.get(url, params={"offset": 7}).json()
        out_of_range.pop("clear_snapshot")
        assert out_of_range == {**empty, "total": 7, "clearable_count": 5}
        assert [(item["run_id"], item["status"]) for item in items] == list(reversed(expected.items()))
        for item in items:
            assert set(item) == {"run_id", "status", "trigger_type", "started_at", "finished_at",
                                 "mode", "elapsed_seconds", "stats"}
            detail = web.get("/api/strm/run-detail", params={"run_id": item["run_id"]})
            assert detail.status_code == 200
            assert "SECRET" not in detail.text
            run = detail.json()
            assert {key: run[key] for key in item} == item
            assert run["hidden"] is False
            assert run["clearable"] is (item["status"] not in {"unknown", "started"})
        assert all(item["stats"] == {} and item["mode"] == "unknown" and item["elapsed_seconds"] is None
                   for item in items[:-1])
        assert (items[-1]["mode"], items[-1]["elapsed_seconds"], items[-1]["trigger_type"]) == ("full_fallback", 2.75, "cron")
        assert items[-1]["stats"] == valid_stats

        for _ in range(30):
            db.add_task_run("strm_sync", "cron", status="completed")
        older = web.get(url, params={"offset": 36}).json()
        older.pop("clear_snapshot")
        assert older == {"items": [items[-1]], "total": 37, "returned": 1,
                         "has_more": False, "next_offset": None, "clearable_count": 5}
        with (
            patch.object(db, "query_task_runs_page", side_effect=unavailable),
            patch.object(strm_repo, "query_strm_web_run_history", side_effect=unavailable),
        ):
            assert web.get("/api/strm/index-diagnostics").status_code == 200

        connect.assert_not_called()
        connect_ex.assert_not_called()


def test_run_detail_pins_the_dashboard_run_and_returns_only_public_diagnostics():
    with initialized_web_runtime(), TestClient(create_app(start_background=False)) as web:
        url = "/api/strm/run-detail"
        assert web.get(url).status_code == 401
        login(web)
        assert web.get(url).status_code == 404
        other = db.add_task_run("organize", "manual")
        assert web.get(url, params={"run_id": other}).status_code == 404
        original = db.add_task_run("strm_sync", "telegram")
        cleanup = scheduler.ROUND_CLEANUP_BLOCKED_REASON
        sample = "扫描目录 9876543210：光鸭目录分页总数发生变化，读取不完整"
        details = {
            "stats": {"clean_skipped": True, "error_samples": [cleanup, f"整理/{sample}"]},
            "sources": [{"id": "9876543210", "name": "整理", "local_dir": "/SECRET", "stats": {
                "scan_incomplete": True, "scan_limit_reason": "directory_error", "error_samples": [sample],
            }}, {"id": "9876543210", "name": "归档", "stats": {
                "scan_incomplete": True, "scan_limit_reason": "directory_error",
                "error_samples": ["扫描目录 9876543210：光鸭来源目录快照缺少有效total"],
            }}],
            "base_url": "https://SECRET.invalid", "strm_summary_chats": ["SECRET"],
        }
        db.finish_task_run(original, "partial", result=json.dumps(details), error="SECRET")
        summary = db.get_dashboard_automation_summary()
        assert summary["strm_last_run_id"] == original and summary["strm_failures"] == 0
        new = db.add_task_run("strm_sync", "manual")
        db.finish_task_run(new, "success", result="{}")
        assert web.get(url).json()["run_id"] == new
        response = web.get(url, params={"run_id": original})
        assert response.status_code == 200
        run = response.json()
        assert (run["run_id"], run["status"], run["trigger_type"]) == (original, "partial", "telegram")
        assert run["sources"] == [
            {"name": "整理", "reason": "scan_total_changed"},
            {"name": "归档", "reason": "scan_total_missing"},
        ]
        assert "round_cleanup_skipped" in run["reasons"]
        assert "SECRET" not in response.text and "9876543210" not in response.text
        for value in ("", "-1", "0", "10.2", "9" * 32):
            assert web.get(url, params={"run_id": value}).status_code == 400


_RUNS_URL = "/api/strm/runs"
_CLEAR_RUNS_URL = _RUNS_URL + "/clear"


@pytest.fixture
def run_history_web():
    unavailable = AssertionError("运行历史只使用本地 SQLite")
    with (
        initialized_web_runtime(),
        TestClient(create_app(start_background=False)) as web,
        patch("socket.socket.connect", side_effect=unavailable) as connect,
        patch("socket.socket.connect_ex", side_effect=unavailable) as connect_ex,
    ):
        yield web
        connect.assert_not_called()
        connect_ex.assert_not_called()


def _finished_run(status="success", *, task="strm_sync", result="{}") -> int:
    run_id = db.add_task_run(task, "manual")
    db.finish_task_run(run_id, status, result=result)
    return run_id


def test_clear_history_validates_confirmation_scope_and_snapshot(run_history_web):
    web = run_history_web
    other = _finished_run(task="organize")
    run_id = _finished_run()
    single = {"confirm": True, "run_id": run_id}
    assert web.post(_CLEAR_RUNS_URL, json=single).status_code == 401
    headers = login(web)
    assert web.post(_CLEAR_RUNS_URL, json=single).status_code == 403
    for invalid in (None, [], {}, {"run_id": run_id}, {**single, "confirm": 1},
                    {**single, "all": True}, {**single, "snapshot": None},
                    {**single, "run_id": True}, {**single, "run_id": str(run_id)},
                    {**single, "run_id": 2**63}, {**single, "run_id": 0},
                    {"confirm": True, "all": True}, {"confirm": True, "all": True, "snapshot": " "},
                    {"confirm": True, "all": 1, "snapshot": "placeholder"}):
        assert web.post(_CLEAR_RUNS_URL, headers=headers, json=invalid).status_code == 400, invalid
    bad_json = web.post(_CLEAR_RUNS_URL, headers={**headers, "Content-Type": "application/json"}, content="{")
    assert bad_json.status_code == 400
    for missing in (other, run_id + 100):
        assert web.post(_CLEAR_RUNS_URL, headers=headers, json={**single, "run_id": missing}).status_code == 404

    with patch.object(strm_api, "time", return_value=1_800_000_000):
        snapshot = web.get(_RUNS_URL, params={"limit": 6}).json()["clear_snapshot"]
        tampered = snapshot[:-1] + ("0" if snapshot[-1] != "0" else "1")
        bulk = {"confirm": True, "all": True, "snapshot": snapshot}
        assert web.post(_CLEAR_RUNS_URL, headers=headers, json={**bulk, "snapshot": tampered}).status_code == 400
    with patch.object(strm_api, "time", return_value=1_800_003_600):
        assert web.post(_CLEAR_RUNS_URL, headers=headers, json=bulk).status_code == 409
    assert web.get(_RUNS_URL, params={"limit": 6}).json()["clearable_count"] == 1


def test_clear_history_keeps_unfinished_rows_and_only_filters_paged_web_history(run_history_web):
    web = run_history_web
    headers = login(web)
    active = db.add_task_run("strm_sync", "manual")
    unknown = _finished_run("legacy-unknown")
    no_finish = db.add_task_run("strm_sync", "manual", status="success")
    bad_finish = _finished_run()
    with db.get_conn() as conn:
        conn.execute("UPDATE task_runs SET finished_at=? WHERE id=?", ("2026-02-30T10:00:00Z", bad_finish))
    retained = [bad_finish, no_finish, unknown, active]
    done = [_finished_run("partial" if index == 5 else "success") for index in range(8)]
    other_task = _finished_run(task="organize")
    failure_id = db.record_strm_failure(
        source_id="source", source_name="测试来源", file_id="episode", parent_id="source",
        filename="Episode.mkv", action="generate", rel_dir="", target_rel_path="Episode.strm",
        error="整理后等待复查",
    )

    def page(offset=0):
        return web.get(_RUNS_URL, params={"limit": 6, "offset": offset}).json()

    def clear(**selection):
        return web.post(_CLEAR_RUNS_URL, headers=headers, json={"confirm": True, **selection})

    def detail(run_id):
        return web.get("/api/strm/run-detail", params={"run_id": run_id}).json()

    for run_id in retained:
        assert detail(run_id)["clearable"] is False
        assert clear(run_id=run_id).status_code == 409
    previous = page()
    legacy = web.get(_RUNS_URL).json()
    dashboard = db.get_dashboard_automation_summary()
    agent = scheduler.strm_history()
    ledger = web.get("/api/strm/failures").json()
    other_row = db.get_task_run(other_task)
    last_detail = detail(done[-1])
    assert previous["clearable_count"] == len(done)
    assert last_detail["clearable"] is True and dashboard["strm_last_run_id"] == done[-1]
    assert other_row is not None and [record["id"] for record in ledger["items"]] == [failure_id]
    assert clear(run_id=done[-1]).json() == {"cleared": 1}
    assert clear(run_id=done[-1]).status_code == 409
    assert clear(all=True, snapshot=previous["clear_snapshot"]).status_code == 409
    first, second = page(), page(6)
    assert (first["total"], first["returned"], first["next_offset"]) == (11, 6, 6)
    assert [row["run_id"] for row in first["items"] + second["items"]] == done[-2::-1] + retained
    assert second["clearable_count"] == first["clearable_count"] == 7
    assert clear(all=True, snapshot=second["clear_snapshot"]).json() == {"cleared": 7}
    remaining = page()
    assert [row["run_id"] for row in remaining["items"]] == retained
    assert (remaining["total"], remaining["clearable_count"], remaining["next_offset"]) == (4, 0, None)
    assert clear(all=True, snapshot=remaining["clear_snapshot"]).status_code == 409
    hidden_detail = {**last_detail, "clearable": False, "hidden": True}
    assert detail(done[-1]) == hidden_detail
    assert web.get("/api/strm/run-detail").json() == hidden_detail
    assert detail(done[0])["hidden"] is True
    assert web.get(_RUNS_URL).json() == legacy
    assert db.get_dashboard_automation_summary() == dashboard
    assert scheduler.strm_history() == agent
    assert web.get("/api/strm/failures").json() == ledger
    assert db.get_task_run(other_task) == other_row

    # 较低的活动 ID 被批量保留，结束后仍会出现在列表，也能精确清除。
    db.finish_task_run(active, "success")
    current = _finished_run()
    assert [row["run_id"] for row in page()["items"]] == [current, *retained]
    assert page()["clearable_count"] == 2
    assert clear(run_id=active).json() == {"cleared": 1}
    assert [row["run_id"] for row in page()["items"]] == [current, *retained[:-1]]


def test_clear_history_rejects_concurrent_completion_and_consumes_a_snapshot_once(run_history_web):
    web = run_history_web
    headers = login(web)
    active = db.add_task_run("strm_sync", "manual")
    completed = _finished_run()

    def page():
        return web.get(_RUNS_URL, params={"limit": 6}).json()

    def clear(snapshot):
        return web.post(_CLEAR_RUNS_URL, headers=headers, json={"confirm": True, "all": True, "snapshot": snapshot})

    previous = page()["clear_snapshot"]
    starting_clear = Event()
    get_conn = db.get_conn

    @contextmanager
    def observe_clear():
        with get_conn() as conn:
            conn.set_trace_callback(lambda sql: starting_clear.set() if sql == "BEGIN IMMEDIATE" else None)
            yield conn

    with ThreadPoolExecutor(max_workers=2) as pool:
        with get_conn() as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE task_runs SET status='success',finished_at=? WHERE id=?", (db.now(), active))
            with patch.object(db, "get_conn", observe_clear):
                stale = pool.submit(clear, previous)
                assert starting_clear.wait(timeout=5)
        assert stale.result(timeout=5).status_code == 409
        current = page()
        assert [row["run_id"] for row in current["items"]] == [completed, active]
        assert current["clearable_count"] == 2

        # 总数相同也不能用新完成的记录替换已确认的那批记录。
        replacement = _finished_run()
        db.finish_task_run(completed, "legacy-unknown")
        assert page()["clearable_count"] == current["clearable_count"]
        assert clear(current["clear_snapshot"]).status_code == 409
        current = page()
        concurrent = Barrier(2)

        def clear_together():
            concurrent.wait(timeout=5)
            return clear(current["clear_snapshot"])

        attempts = [pool.submit(clear_together) for _ in range(2)]
        accepted, rejected = sorted((request.result(timeout=6) for request in attempts), key=lambda r: r.status_code)
    assert (accepted.status_code, accepted.json(), rejected.status_code) == (200, {"cleared": 2}, 409)
    visible = page()
    assert visible["clearable_count"] == 0
    assert [row["run_id"] for row in visible["items"]] == [completed]
    assert web.get("/api/strm/run-detail", params={"run_id": replacement}).json()["hidden"] is True


def test_hidden_strm_run_still_receives_media_refresh_result(run_history_web, tmp_path):
    web = run_history_web
    headers = login(web)
    with media_refresh_providers("jellyfin"):
        run_id = _finished_run("partial", result='{"strm_partial":false,"refresh_pending":true}')
        path = str(tmp_path / "episode.strm")
        entries = strm_repo.enqueue_strm_refresh_paths([path])
        register_media_refresh_handoff(entries, run_id=run_id, completion={"strm_status": "完成"})
        STRMMetadataWorker()._flush_media_refresh(force=True)
        [refresh] = claim_due_media_refreshes(owner="history-clear", force=True)
        assert web.post(_CLEAR_RUNS_URL, headers=headers, json={"confirm": True, "run_id": run_id}).json() == {"cleared": 1}
        assert settle_media_refresh(
            refresh["group_key"], owner="history-clear", lease_generation=refresh["lease_generation"],
            outcome={"ok": True, "succeeded_paths": [path]},
        )
        scheduler.reconcile_strm_media_refresh_results()
    public = scheduler.strm_status(run_id)["data"]["task"]
    assert public["status"] == "completed"
    assert public["media_refresh"] == {"status": "success", "pending": False, "providers": {"Jellyfin": "success"}}
    detail = web.get("/api/strm/run-detail", params={"run_id": run_id}).json()
    assert detail["status"] == "success" and detail["hidden"] is True
    assert web.get(_RUNS_URL, params={"limit": 6}).json()["items"] == []


def test_explicit_full_run_endpoint_requests_complete_calibration():
    scheduler, response = _call_with_scheduler(strm_api.run_full_now)
    scheduler.trigger.assert_called_once_with(
        "manual", sync_mode="full", force_full=True
    )
    assert response.status_code == 202


@pytest.mark.parametrize("edited_old_path", [False, True], ids=["missing-old-path", "edited-old-path"])
def test_failure_retry_replays_both_paths_of_a_moved_video(tmp_path, edited_old_path):
    base_url = "http://127.0.0.1:1258"
    source = "source"
    source_key = f"guangya:{source}"
    old_file = GuangYaFile("movie", "Movie.mkv", False, 100, "original", "old")
    moved_file = replace(old_file, parent_id="new", etag="moved")
    cloud = _TreeClient({
        source: [
            GuangYaFile("old", "Old", True, parent_id=source),
            GuangYaFile("new", "New", True, parent_id=source),
        ],
        "old": [old_file],
        "new": [],
    })
    local_source = tmp_path / strm.STRM_SUBDIR / "Audit"
    old_path, new_path = (local_source / directory / "Movie.strm" for directory in ("Old", "New"))

    with (
        patch("socket.socket.connect", side_effect=AssertionError("无法联网")) as connect,
        patch("socket.socket.connect_ex", side_effect=AssertionError("无法联网")) as connect_ex,
        initialized_web_runtime(),
        media_refresh_providers("jellyfin"),
        TestClient(create_app(start_background=False)) as web,
        patch.object(strm, "GuangYaClient", return_value=cloud),
    ):
        headers = login(web)
        saved = web.post("/api/config", headers=headers, json={
            "STRM_ROOT": str(tmp_path), "GY_STRM_BASE_URL": base_url,
            "GY_STRM_SOURCE_DIRS": json.dumps([{"id": source, "name": "Audit"}]),
            "STRM_SKIP_THRESHOLD_MB": "0",
        })
        assert saved.status_code == 200, saved.json()
        sync_options = {"client": cast(GuangYaClient, cloud), "rel_prefix": "Audit", "clean_invalid": False}
        assert strm.sync_strm(source, base_url, str(tmp_path), **sync_options)["generated"] == 1
        old_payload = old_path.read_bytes()
        cloud.tree.update(old=[], new=[moved_file])
        new_path.parent.mkdir(parents=True)
        new_path.write_text("external pointer", encoding="utf-8")
        assert strm.sync_strm(source, base_url, str(tmp_path), **sync_options)["failed"] == 1
        failure_id = db.list_strm_failures(status="open")[0]["id"]
        new_path.unlink()

        with db.get_conn() as conn:
            conn.execute(
                "CREATE TRIGGER audit_outbox_unavailable BEFORE INSERT ON strm_refresh_outbox "
                "BEGIN SELECT RAISE(ABORT, 'audit outbox unavailable'); END"
            )
        first = web.post("/api/strm/failures/retry", headers=headers, json={"ids": [failure_id]})
        assert first.status_code == 200, first.json()
        first_result = first.json()
        assert (first_result["resolved"], first_result["failed"], first_result["remaining"]) == (0, 1, 1)
        assert not old_path.exists() and new_path.is_file()
        assert [row["strm_path"] for row in strm_repo.list_strm_path_cleanup(source_key)] == [str(old_path)]
        assert strm_repo.list_strm_refresh_entries() == []
        with db.get_conn() as conn:
            conn.execute("DROP TRIGGER audit_outbox_unavailable")

        if edited_old_path:
            edited_payload = b"locally edited pointer"
            old_path.write_bytes(edited_payload)
            blocked = web.post("/api/strm/failures/retry", headers=headers, json={"ids": [failure_id]})
            assert blocked.status_code == 200, blocked.json()
            blocked_result = blocked.json()
            assert (blocked_result["resolved"], blocked_result["failed"], blocked_result["remaining"]) == (0, 1, 1)
            assert old_path.read_bytes() == edited_payload
            assert strm_repo.list_strm_path_cleanup(source_key)
            assert strm_repo.list_strm_refresh_entries() == []
            old_path.write_bytes(old_payload)

        replay = web.post("/api/strm/failures/retry", headers=headers, json={"all": True, "action": "generate"})
        assert replay.status_code == 200, replay.json()
        replay_result = replay.json()
        assert (replay_result["resolved"], replay_result["failed"], replay_result["remaining"]) == (1, 0, 0)
        assert [row["strm_path"] for row in strm_repo.list_strm_index(source_key)] == [str(new_path)]
        assert new_path.read_text(encoding="utf-8") == strm.build_play_url(
            base_url, moved_file.file_id, moved_file.etag, moved_file.size, moved_file.name,
        )
        assert not old_path.exists()
        expected_paths = {str(old_path), str(new_path)}
        assert {entry["path"] for entry in strm_repo.list_strm_refresh_entries()} == expected_paths
        assert strm_repo.list_strm_path_cleanup(source_key) == []

        STRMMetadataWorker()._flush_media_refresh(force=True)
        [refresh] = claim_due_media_refreshes(owner="retry-audit", force=True)
        assert refresh["provider"] == "jellyfin"
        assert set(refresh["paths"]) == expected_paths
        assert strm_repo.list_strm_refresh_entries() == []
        connect.assert_not_called()
        connect_ex.assert_not_called()


def test_full_run_reconciles_registered_old_root_and_keeps_current_deletion_independent(tmp_path):
    old, current = tmp_path / "A", tmp_path / "B"
    cloud = _TreeClient({"source": []})
    sync = scheduler.sync_strm

    with (
        initialized_web_runtime(),
        TestClient(create_app(start_background=False)) as web,
        patch.object(scheduler, "sync_strm", side_effect=lambda **kwargs: sync(
            client=cast(GuangYaClient, cloud), **kwargs,
        )),
    ):
        headers = login(web)

        def save(**updates):
            response = web.post("/api/config", json=updates, headers=headers)
            assert response.status_code == 200, response.json()

        def run_full(*names):
            cloud.tree["source"] = [
                GuangYaFile(name, f"{name}.mkv", False, 100, "etag", "source")
                for name in names
            ]
            assert web.post("/api/strm/run/full", headers=headers).status_code == 202
            deadline = monotonic() + 5
            while monotonic() < deadline:
                runs = web.get("/api/strm/runs").json()
                if runs and runs[0]["status"] != "running" and not scheduler.get_scheduler().status()["running"]:
                    return runs[0]
                sleep(0.01)
            raise AssertionError("STRM full run did not finish")

        save(
            STRM_ROOT=str(old), GY_STRM_BASE_URL="http://127.0.0.1:1258",
            GY_STRM_SOURCE_DIRS=json.dumps([{"id": "source", "name": "Audit"}]),
            STRM_SKIP_THRESHOLD_MB="0",
            STRM_NOTIFY_ENABLED="0",
        )
        old_directory = old / strm.STRM_SUBDIR / "Audit"
        assert run_full("Deleted")["status"] == "success"
        modified = old_directory / "Modified.strm"
        save(STRM_ROOT=str(current))
        # B has no output directory. The older A record is still eligible.
        result = run_full()
        assert result["status"] == "success", result
        assert not (old_directory / "Deleted.strm").exists()
        assert not (current / strm.STRM_SUBDIR).exists()

        save(STRM_ROOT=str(old))
        assert run_full("Modified")["status"] == "success"
        modified.write_bytes(b"external change")
        save(STRM_ROOT=str(current))
        assert run_full("Current")["status"] == "partial"
        result = run_full()
        assert result["status"] == "partial" and result["result"]["stats"]["error_samples"]
        assert modified.read_bytes() == b"external change"
        assert not (current / strm.STRM_SUBDIR / "Audit" / "Current.strm").exists()
        assert [row["file_id"] for row in strm_repo.list_strm_index("guangya:source")] == ["Modified"]
