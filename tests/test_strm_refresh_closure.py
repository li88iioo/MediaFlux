"""STRM 提交、恢复与刷新交接反例；临时 SQLite / 假云盘，禁止外网。"""
from __future__ import annotations

from typing import cast
from app.clients.guangya import GuangYaClient

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pytest

from app import config
from app import database as db
from app.clients.guangya import GuangYaFile
from app.modules import media_refresh_coordinator as refresh
from app.modules import organize_correction
from app.modules import scheduler as scheduler_module
from app.modules import strm, telegram_notification_center as notification_center
from app.modules.media_refresh import plan_refresh_targets
from app.modules.scheduler import STRMScheduler
from app.modules.strm_metadata_worker import STRMMetadataWorker
from app.notifier import TelegramSendResult
from app.repositories import strm as repository
from app.repositories.media_refresh_queue import (
    claim_due_media_refreshes,
    media_refresh_queue_status,
)
from tests.support import isolated_test_database, media_refresh_providers
from tests.test_strm_hardening import _TreeClient


def _tree(*, flat=False, etag="e"):
    media = GuangYaFile("v", "Movie.mkv", False, 100, etag, "s" if flat else "d")
    return {"s": [media]} if flat else {
        "s": [GuangYaFile("d", "Film", True, parent_id="s")], "d": [media],
    }


def _run(root, *, mode="full", enabled=True, allow_emby=True, tree=None,
         flat=False, retire=False, configured_text=None, queue_only=False,
         trigger_type="manual", metadata_exts=None, run_options=None, send_summary=False,
         threshold_mb=0):
    """经真实 scheduler 注入策略；不直接为安装器伪造刷新行为。"""
    scheduler = STRMScheduler()
    sources = [] if retire else strm.plan_strm_sources([{"id": "s", "name": "S"}], prefixes={"s": ""})
    values = {
        "STRM_ROOT": str(root), "GY_STRM_BASE_URL": "http://play.invalid",
        "GY_STRM_SOURCE_DIRS": configured_text if configured_text is not None else json.dumps(
            [{"id": item["id"], "name": item["name"]} for item in sources]
        ),
    }
    if threshold_mb is not None:
        values["STRM_SKIP_THRESHOLD_MB"] = str(threshold_mb)
    client = _TreeClient(_tree(flat=flat) if tree is None else tree)
    with ExitStack() as stack:
        stack.enter_context(patch.object(scheduler_module, "get", side_effect=lambda k, d="": values.get(k, d)))
        stack.enter_context(patch.object(scheduler_module, "get_int", side_effect=lambda k, d=0: int(values.get(k, d))))
        stack.enter_context(patch.object(scheduler_module, "configured_strm_source_plans", return_value=(sources, "" if sources else "来源为空")))
        for name, value in (("validate_config", ""), ("_source_dirs", sources),
                            ("_video_exts", {"mkv"}), ("_metadata_exts", set(metadata_exts or ()))):
            stack.enter_context(patch.object(scheduler, name, return_value=value))
        for name in ("_notify_success", "_notify_details", "_notify_failure", "_schedule_persisted_change_queue"):
            if name == "_notify_success" and send_summary:
                continue
            stack.enter_context(patch.object(scheduler, name))
        stack.enter_context(patch.object(scheduler_module, "sync_strm", side_effect=lambda **kw: strm.sync_strm(client=cast(GuangYaClient, client), **kw)))
        stack.enter_context(patch.object(scheduler_module, "sync_strm_incremental", side_effect=lambda **kw: strm.sync_strm_incremental(client=cast(GuangYaClient, client), **kw)))
        execute = scheduler._execute_locked
        freeze_policy = scheduler._refresh_overflow_sink
        # 历史 provider 边界直接装入冻结策略，不恢复已下线的运行时单 provider 开关。
        stack.enter_context(patch.object(scheduler, "_refresh_overflow_sink", side_effect=lambda root=None: replace(
            freeze_policy(root), allow_emby=allow_emby,
        )))

        def execute_with_policy(trigger, run_id):
            scheduler._run_options.update(media_server_refresh_override=enabled)
            scheduler._run_options.update(run_options or {})
            return execute(trigger, run_id)

        stack.enter_context(patch.object(scheduler, "_execute_locked", side_effect=execute_with_policy))
        changes = [{"source_id": "s", "kind": "video", "action": "upsert", "file_id": "v",
                    "parent_id": "s" if flat else "d", "name": "Movie.mkv", "rel_dir": "" if flat else "Film"}]
        return scheduler.run_blocking(trigger_type, sync_mode=mode, organize_changes=changes if mode == "fast" and not queue_only else None)


@pytest.mark.parametrize("mode", ["full", "fast"])
@pytest.mark.parametrize(("threshold_mb", "size", "generated"), [
    (None, 10 * 1024**2 - 1, False),
    (None, 10 * 1024**2, True),
    (0, 10 * 1024**2 - 1, True),
])
def test_strm_scheduler_applies_default_size_filter_and_preserves_unlimited(tmp_path, mode, threshold_mb, size, generated):
    tree = {"s": [GuangYaFile("v", "Movie.mkv", False, size, "etag", "s")]}
    with isolated_test_database():
        result = _run(tmp_path, mode=mode, flat=True, tree=tree, enabled=False, threshold_mb=threshold_mb)
        assert result["ok"], result
        assert result["mode"] == mode
        assert (tmp_path / strm.STRM_SUBDIR / "Movie.strm").is_file() is generated


@pytest.mark.parametrize("batch_competitor", [False, True])
def test_eligible_owner_shrinks_and_promotes_unindexed_sibling(tmp_path, batch_competitor):
    mib = 1024**2
    primary = GuangYaFile("101", "Movie.mkv", False, 30 * mib, "v1", "s")
    standby = GuangYaFile("102", "Movie.mp4", False, 20 * mib, "standby", "s")
    client = _TreeClient({"s": [primary, standby]})
    options = dict(source_dir_id="s", base_url="http://play.invalid", strm_root=str(tmp_path),
                   client=cast(GuangYaClient, client), video_exts={"mkv", "mp4"},
                   metadata_exts=set(), skip_threshold_mb=10)
    pointer = tmp_path / strm.STRM_SUBDIR / "Movie.strm"

    def fast(files):
        return strm.sync_strm_incremental(changes=[
            {**vars(file), "source_id": "s", "kind": "video", "action": "upsert", "rel_dir": ""}
            for file in files
        ], **options)

    def index_ids():
        return [row["file_id"] for row in repository.list_strm_index("guangya:s")]

    with isolated_test_database():
        assert strm.sync_strm(**options)["generated"] == 1
        assert index_ids() == ["101"]
        still_best = replace(primary, size=25 * mib, etag="v2")
        client.tree["s"] = [still_best, standby]
        assert fast([still_best])["generated"] == 1
        assert index_ids() == ["101"]
        smaller = replace(primary, size=15 * mib, etag="v3")
        arriving = GuangYaFile("103", "Movie .mkv", False, 18 * mib, "third", "s")
        incoming = [arriving, smaller] if batch_competitor else [smaller]
        client.tree["s"] = [*incoming, standby]
        result = fast(incoming)
        assert not result["fallback_required"], result
        assert result["generated"] == 1
        assert index_ids() == ["102"]
        assert "/playgy/102/standby/" in pointer.read_text()
        assert strm.sync_strm(**options)["generated"] == 0
        assert index_ids() == ["102"]


@contextmanager
def _providers(*names):
    with media_refresh_providers(*names), patch.object(refresh, "get_media_refresh_coordinator", return_value=Mock()):
        yield


def _consume(*, providers, expected_paths):
    with _providers(*providers):
        STRMMetadataWorker()._flush_media_refresh(force=True)
    groups = claim_due_media_refreshes(owner="closure-test", limit=8)
    assert {group["provider"] for group in groups} == set(providers)
    coordinator = refresh.MediaRefreshCoordinator()
    coordinator._owner = "closure-test"
    for group in groups:
        assert set(group["paths"]) == set(expected_paths)
        client = Mock(display_name=group["provider"])
        client.refresh_for_paths.return_value = {"ok": True, "deduplicated": 0, "succeeded_target_ids": ["item"]}
        with patch.object(coordinator, "_client_for", return_value=client), patch("app.services.clear_dashboard_cache"):
            coordinator._process_group(group)
    assert repository.count_strm_refresh_paths() == 0
    assert media_refresh_queue_status()["paths"] == 0


@pytest.mark.parametrize("mode", ["fast", "full", "remove", "ambiguous", "rename_no_alternate", "same_batch"])
def test_strm_relocation_keeps_old_path_playable_or_requests_calibration(tmp_path, mode):
    primary = GuangYaFile("primary", "Movie Cut.mkv", False, 64 * 1024**2, "primary", "old")
    alternate = GuangYaFile("alternate", "Movie  Cut.mkv", False, 32 * 1024**2, "alternate", "old")
    rename = mode == "rename_no_alternate"
    tree = {
        "0": [GuangYaFile("s", "Library", True, parent_id="0"),
              GuangYaFile("outside", "Outside", True, parent_id="0")],
        "s": [GuangYaFile("old", "Season 1", True, parent_id="s"),
              GuangYaFile("new", "Season 2", True, parent_id="s")],
        "old": [primary] if rename else [primary, alternate], "new": [], "outside": [],
    }
    old = tmp_path / strm.STRM_SUBDIR / "Season 1/Movie Cut.strm"
    new = tmp_path / strm.STRM_SUBDIR / (
        "Season 1/Another Cut.strm" if rename else "Season 2/Movie Cut.strm"
    )
    with isolated_test_database(), _providers("jellyfin"):
        first = _run(tmp_path, tree=tree)
        assert first["ok"] and first["stats"]["generated"] == 1
        assert "/playgy/primary/" in old.read_text() and not new.exists()
        _consume(providers=("jellyfin",), expected_paths={str(old)})

        destination = {"remove": "outside", "rename_no_alternate": "old"}.get(mode, "new")
        moved = replace(primary, name="Another Cut.mkv" if rename else primary.name, parent_id=destination)
        tree["old"] = [] if rename else [alternate]
        tree[destination].append(moved)
        if mode == "ambiguous":
            tree["s"].append(GuangYaFile("other", "Season  1", True, parent_id="s"))
            tree["other"] = []
        if mode == "full":
            result = _run(tmp_path, tree=tree)
        else:
            transitions = []
            for before, after in [(primary, moved)] + (
                [(alternate, replace(alternate, name="Movie   Cut.mkv"))] if mode == "same_batch" else []
            ):
                if before.file_id == alternate.file_id:
                    tree["old"] = [after]
                item = organize_correction.CorrectionItem(
                    len(transitions) + 1, before.file_id, "video", "old", before.name,
                    after.parent_id, after.name, before.size, before.etag,
                )
                transitions.append(organize_correction.AppliedTransition(
                    item, "old", before.name, after.parent_id, after.name, item.id,
                ))
            sources = strm.plan_strm_sources([{"id": "s", "name": "Library"}], prefixes={"s": ""})
            service = organize_correction.OrganizeCorrectionService(
                client=cast(GuangYaClient, _TreeClient(tree)), scraper=Mock(),
            )
            try:
                with patch.object(organize_correction, "configured_strm_source_plans", return_value=(sources, "")):
                    changes = service._strm_changes(transitions)
            finally:
                service.close()
            assert changes[0]["action"] == ("remove" if mode == "remove" else "upsert")
            assert repository.enqueue_strm_change_targets(changes, not_before_seconds=0) == len(changes)
            result = _run(tmp_path, mode="fast", tree=tree, queue_only=True)

        indexed = {(row["file_id"], row["strm_path"]) for row in repository.list_strm_index("guangya:s")}
        if mode == "ambiguous":
            assert result["mode"] == "fast_partial", result
            assert "/playgy/primary/" in old.read_text() and not new.exists()
            assert indexed == {("primary", str(old))}
            assert repository.count_pending_strm_change_targets() == 1
            assert repository.count_strm_refresh_paths() == 0
            return

        assert result["ok"] and result["mode"] == ("full" if mode == "full" else "fast"), result
        run = db.get_last_task_run("strm_sync")
        assert run is not None and run["status"] == "success"
        expected = set()
        if rename:
            assert not old.exists()
        else:
            assert old.is_file() and "/playgy/alternate/" in old.read_text()
            expected.add(("alternate", str(old)))
        if mode == "remove":
            assert not new.exists()
        else:
            assert "/playgy/primary/" in new.read_text()
            expected.add(("primary", str(new)))
        assert indexed == expected
        assert repository.count_pending_strm_change_targets() == 0
        refresh_paths = {str(old), *(path for _, path in expected)}
        # 新旧文件的原始目标一起交接，由客户端按实际媒体库定位删除与新增。
        _consume(providers=("jellyfin",), expected_paths=refresh_paths)


@pytest.mark.parametrize("fail_child", [False, True])
def test_strm_foreground_handoff_keeps_nested_library_receipts(tmp_path, monkeypatch, fail_child):
    from app.modules.media_server_profiles import MediaServerProfile
    from tests.test_local_media_refresh_delivery import MediaWire, folder, server_item

    outer = tmp_path / strm.STRM_SUBDIR / "Mixed"
    nested = outer / "Special"
    tree = {
        "s": [GuangYaFile("outer", "Mixed", True, parent_id="s")],
        "outer": [
            GuangYaFile("a", "Show.S01E01.mkv", False, 100, "v1", "outer"),
            GuangYaFile("b", "Show.S01E02.mkv", False, 100, "v2", "outer"),
            GuangYaFile("nested", "Special", True, parent_id="outer"),
        ],
        "nested": [GuangYaFile("c", "Bonus.mkv", False, 100, "v3", "nested")],
    }
    server_mapping = json.dumps([
        {"local": str(outer), "server": "/remote/main"},
        {"local": str(nested), "server": "/remote/special"},
    ])
    wires = {name: MediaWire(name) for name in ("jellyfin", "emby")}
    create_client = MediaServerProfile.create_client
    def offline_client(profile, **kwargs):
        client = create_client(profile, **kwargs)
        client._session.mount("http://", wires[profile.server_type])
        return client

    monkeypatch.setattr(MediaServerProfile, "create_client", offline_client)
    for provider, wire in wires.items():
        monkeypatch.setenv(f"{provider.upper()}_PATH_MAPPINGS", server_mapping)
        monkeypatch.setenv(f"{provider.upper()}_USER_ID", "offline")
        wire.folders = [folder("main", "主库", "/remote/main"), folder("special", "子库", "/remote/special")]
        wire.items = {
            "main": [server_item("main-series", "/remote/main")],
            "special": [server_item("special-series", "/remote/special")],
        }
    if fail_child:
        wires["emby"].post_behavior["special-series"] = "503"
    with isolated_test_database(), _providers(*wires):
        result = _run(tmp_path, tree=tree)
        assert result["stats"]["generated"] == 3 and not result["refresh_pending"]
        assert not repository.list_strm_refresh_entries()
        coordinator = refresh.MediaRefreshCoordinator()
        groups = claim_due_media_refreshes(owner=coordinator._owner, force=True)
        assert {group["provider"] for group in groups} == set(wires)
        for group in groups:
            assert set(group["paths"]) == {str(path) for path in outer.rglob("*.strm")}
            coordinator._process_group(group)
        run = db.get_last_task_run("strm_sync")
        assert run is not None
        outcome = json.loads(run["result"])["media_refresh_results"]
        assert outcome["providers"] == {"Jellyfin": "success", "Emby": "partial" if fail_child else "success"}
        assert not outcome["pending"]
        STRMMetadataWorker()._flush_media_refresh(force=True)
        assert not claim_due_media_refreshes(owner=coordinator._owner, force=True)
        for wire in wires.values():
            assert sorted(wire.posts) == ["main-series", "special-series"]


@pytest.mark.parametrize("level", ["essential", "standard"])
def test_refresh_failure_updates_original_run_and_notifies_original_chat(tmp_path, level):
    saved_chat = "123"
    with (
        isolated_test_database(), _providers("jellyfin"),
        patch.object(notification_center, "_dispatch_stop", Event()),
        patch.dict(os.environ, {
            "STRM_NOTIFY_ENABLED": "1", "TG_NOTIFICATION_ENABLED": "1", "TG_NOTIFICATION_LEVEL": level,
        }),
        patch.object(notification_center, "send_event_result", return_value=TelegramSendResult(True, message_id=73)) as send,
        patch.object(notification_center, "edit_event_result", return_value=TelegramSendResult(True, message_id=73)) as edit,
    ):
        result = _run(tmp_path, run_options={"notification_scopes": [{"chat_ids": [saved_chat]}]}, send_summary=True)
        assert result["stats"]["generated"] == 1
        assert send.call_count == int(level == "standard")
        original = db.get_last_task_run("strm_sync")
        assert original is not None
        coordinator = refresh.MediaRefreshCoordinator()
        group = claim_due_media_refreshes(owner=coordinator._owner, force=True)[0]
        client = Mock(display_name="Jellyfin")
        client.refresh_for_paths.return_value = {"ok": False, "retryable": True, "fallback": "HTTP 503"}
        with patch.object(coordinator, "_client_for", return_value=client):
            coordinator._process_group(group)
        db.init_db()
        row = db.get_task_run(original["id"])
        assert row is not None
        payload = json.loads(row["result"])
        assert row["status"] == "success"
        assert payload["media_refresh"] == {"Jellyfin": "failed"}
        assert payload["media_refresh_results"]["status"] == "failed"
        assert "HTTP 503" in str(payload["media_refresh_results"])
        public = scheduler_module.strm_status(original["id"])
        assert public["status"] == "completed"
        assert public["data"]["task"]["media_refresh"] == {"status": "failed", "pending": False, "providers": {"Jellyfin": "failed"}}
        assert "HTTP 503" not in str(public)
        assert list(tmp_path.rglob("*.strm"))
        assert claim_due_media_refreshes(owner="restart", force=True) == []

        scheduler_module.reconcile_strm_media_refresh_results()
        notification_center.drain_telegram_notifications()
        STRMScheduler._notify_success(
            result["stats"], {"Jellyfin": "queued"}, 1.0, "manual", [], str(tmp_path),
            run_id=original["id"], chat_ids=[saved_chat],
        )
        assert send.call_count == 1
        assert edit.call_count == int(level == "standard")
        call = edit.call_args if level == "standard" else send.call_args
        assert call.kwargs["chat_id"] == saved_chat
        if level == "standard":
            assert call.kwargs["message_id"] == 73
            assert dict(call.args[0].fields)["STRM 变化"] == dict(send.call_args.args[0].fields)["STRM 变化"]
        assert dict(call.args[0].fields)["媒体库刷新"] == "Jellyfin 失败"
        assert "手动刷新" in call.args[0].footer


@pytest.mark.parametrize("probe", [False, True])
@pytest.mark.parametrize("notify_override", [False, True])
def test_silent_confirmation_receives_refresh_terminal_result(tmp_path, probe, notify_override):
    from app.repositories import organize_confirmations as confirmations

    with isolated_test_database(), _providers("jellyfin"), patch(
        "app.modules.telegram_notification_center.get_notification_thread_event",
        side_effect=AssertionError("静默确认不能读取或投递 TG 线程"),
    ) as telegram_thread:
        confirmations.create_organize_confirmation(
            token="s06-silent", fingerprint="s06-silent", chat_id="s06-chat",
            source_name="S", directory_path="Film", payload={}, expires_at="2099-01-01 00:00:00",
        )
        confirmations.update_organize_confirmation("s06-silent", status="completed", result_json="{}")
        refs = [{
            "topic": "confirmation", "thread_key": "confirmation:s06-silent", "token": "s06-silent",
            "chat_id": "s06-chat", "topic_enabled": False,
        }]
        options = {"notify_override": notify_override, "notification_threads": refs}
        if probe:
            options = {"notification_scopes": [{"probe": True, "notify_override": notify_override,
                "context": {"notification_threads": refs, "notify_enabled": True, "topic_enabled": True}}]}
        _run(tmp_path, run_options=options)
        worker = refresh.MediaRefreshCoordinator()
        group = claim_due_media_refreshes(owner=worker._owner, force=True)[0]
        client = Mock(display_name="Jellyfin")
        client.refresh_for_paths.return_value = {"ok": False, "fallback": "HTTP 503"}
        with patch.object(worker, "_client_for", return_value=client):
            worker._process_group(group)
        row = confirmations.get_organize_confirmation("s06-silent")
        assert row is not None
        assert row["status"] == "completed"
        downstream = json.loads(row["result_json"])["_downstream"]
        assert downstream["strm"] == "完成"
        assert "失败" in downstream["media_refresh"]
        assert downstream["partial"]
        telegram_thread.assert_not_called()


def test_multiple_providers_preserve_failure_and_deferred_success_after_restart(tmp_path):
    with isolated_test_database(), _providers("jellyfin", "emby"):
        _run(tmp_path)
        row = db.get_last_task_run("strm_sync")
        assert row is not None
        run_id = row["id"]
        worker = refresh.MediaRefreshCoordinator()
        groups = {group["provider"]: group for group in claim_due_media_refreshes(owner=worker._owner, force=True)}
        path = groups["jellyfin"]["paths"][0]
        client = Mock(display_name="fixture")
        client.refresh_for_paths.return_value = {"ok": False, "fallback": "HTTP 503"}
        with patch.object(worker, "_client_for", return_value=client):
            worker._process_group(groups["emby"])
        client.refresh_for_paths.return_value = {"ok": True, "deferred_targets": {path: "film"}}
        with patch.object(worker, "_client_for", return_value=client):
            worker._process_group(groups["jellyfin"])
        row = db.get_task_run(run_id)
        assert row is not None
        result = json.loads(row["result"])
        assert result["media_refresh_results"]["status"] == "partial"
        assert result["refresh_pending"]
        db.init_db()
        worker = refresh.MediaRefreshCoordinator()
        pending = claim_due_media_refreshes(owner=worker._owner, force=True)
        assert len(pending) == 1 and pending[0]["provider"] == "jellyfin"
        client.refresh_for_paths.return_value = {"ok": True, "succeeded_paths": [path]}
        with patch.object(worker, "_client_for", return_value=client):
            worker._process_group(pending[0])
        row = db.get_task_run(run_id)
        assert row is not None
        result = json.loads(row["result"])
        assert result["media_refresh"] == {"Emby": "failed", "Jellyfin": "success"}
        assert not result["refresh_pending"]
        assert row["status"] == "success"
        assert claim_due_media_refreshes(owner="later", force=True) == []
        assert json.loads(db.kv_get("media_refresh_queue:v1"))["events"] == {}


def test_failed_final_handoff_is_repaired_live_without_repeating_refresh(tmp_path):
    from app.repositories import media_refresh_queue as queue

    with isolated_test_database(), _providers("jellyfin"):
        register = queue.register_media_refresh_handoff
        worker = refresh.MediaRefreshCoordinator()
        during_publish = []

        def fail_completion(*args, **kwargs):
            if kwargs.get("completion"):
                # 调度器已写运行终态，还在发原始回执。消费者不能抢先结算。
                worker._reconcile_results()
                origin, = json.loads(db.kv_get("media_refresh_queue:v1"))["origins"].values()
                during_publish.append(origin.get("completion"))
                raise sqlite3.OperationalError("completion storage unavailable")
            return register(*args, **kwargs)

        with patch.object(queue, "register_media_refresh_handoff", side_effect=fail_completion):
            result = _run(tmp_path)
        assert during_publish == [None]
        assert result["ok"] and result["stats"]["generated"] == 1
        run = db.get_last_task_run("strm_sync")
        assert run is not None and run["status"] == "success"
        group, = claim_due_media_refreshes(owner=worker._owner, force=True)
        client = Mock(display_name="fixture")
        client.refresh_for_paths.return_value = {"ok": False, "fallback": "HTTP 503"}
        with patch.object(worker, "_client_for", return_value=client):
            worker._process_group(group)
            worker._reconcile_results()
            worker._reconcile_results()
        client.refresh_for_paths.assert_called_once()
        saved = db.get_task_run(run["id"])
        assert saved is not None and saved["status"] == "success"
        receipt = json.loads(saved["result"])
        assert receipt["media_refresh"] == {"Jellyfin": "failed"}
        assert receipt["media_refresh_origin"]["completion"]["strm_status"] == "完成"
        state = json.loads(db.kv_get("media_refresh_queue:v1"))
        assert state["events"] == state["origins"] == state["groups"] == {}


def test_projection_outage_restarts_without_replaying_actual_refresh(tmp_path):
    with isolated_test_database(), _providers("jellyfin"):
        _run(tmp_path)
        row = db.get_last_task_run("strm_sync")
        assert row is not None
        worker = refresh.MediaRefreshCoordinator()
        group = claim_due_media_refreshes(owner=worker._owner, force=True)[0]
        client = Mock(display_name="fixture")
        client.refresh_for_paths.return_value = {"ok": False, "fallback": "HTTP 503"}
        with patch.object(worker, "_client_for", return_value=client), patch.object(
            scheduler_module, "_publish_linked_notification_threads", side_effect=sqlite3.OperationalError("outbox unavailable"),
        ):
            worker._process_group(group)
        state = json.loads(db.kv_get("media_refresh_queue:v1"))
        assert state["events"] and state["origins"] and not state["groups"]
        db.init_db()
        restarted = refresh.MediaRefreshCoordinator()
        with patch.object(restarted, "_client_for") as retry:
            restarted._reconcile_results()
        retry.assert_not_called()
        assert client.refresh_for_paths.call_count == 1
        state = json.loads(db.kv_get("media_refresh_queue:v1"))
        assert not state["events"] and not state["origins"]
        result = db.get_task_run(row["id"])
        assert result is not None
        assert json.loads(result["result"])["media_refresh"] == {"Jellyfin": "failed"}


@pytest.mark.parametrize("provider", ["jellyfin", "emby"])
def test_bound_refresh_reads_library_name_and_paths_from_one_snapshot(tmp_path, provider):
    from tests.test_deep_audit_media_chain import MediaEndpoint

    series = tmp_path / "Film"
    series.mkdir()
    video = series / "Movie.mkv"
    video.write_bytes(b"fixture")
    endpoint = MediaEndpoint(tmp_path, series={"film": series})
    with isolated_test_database(), _providers(provider):
        assert refresh.enqueue_media_refresh_paths(
            [str(video)], providers=(provider,), immediate=True,
            library_binding={"id": "audit-library", "name": "审查库"},
        ) == {provider.capitalize(): "queued"}
        worker = refresh.MediaRefreshCoordinator()
        group, = claim_due_media_refreshes(owner=worker._owner)
        client = endpoint.client(provider)
        with patch.object(worker, "_client_for", return_value=client), patch.object(
            client, "list_virtual_folders", wraps=client.list_virtual_folders,
        ) as list_folders:
            worker._process_group(group)
        assert endpoint.posts == ["/Items/film/Refresh"]
        list_folders.assert_called_once_with()


def test_first_library_storage_failure_does_not_hold_the_other_library_lease(tmp_path):
    from tests.test_deep_audit_media_chain import MediaEndpoint

    with isolated_test_database(), _providers("jellyfin", "emby"), patch.object(refresh, "_debounce_seconds", return_value=0):
        assert _run(tmp_path)["stats"]["generated"] == 1
        root = tmp_path / strm.STRM_SUBDIR
        endpoint = MediaEndpoint(root, series={"film": root / "Film"})
        worker = refresh.MediaRefreshCoordinator()
        recent = refresh.recent_media_refresh_target_ids
        attempted = []
        idle = Event()

        def read_recent(provider, **kwargs):
            attempted.append(provider)
            if len(attempted) == 1:
                raise sqlite3.OperationalError("database is locked")
            return recent(provider, **kwargs)

        with (
            patch.object(worker, "_client_for", side_effect=endpoint.client),
            patch.object(refresh, "recent_media_refresh_target_ids", side_effect=read_recent),
            patch.object(refresh, "next_media_refresh_due_in", side_effect=idle.set),
        ):
            worker.start()
            try:
                assert idle.wait(5)
            finally:
                assert worker.stop(timeout=5)

        assert sorted(attempted) == ["emby", "jellyfin"]
        assert endpoint.provider_posts == [(attempted[1], "/Items/film/Refresh")]
        assert media_refresh_queue_status()["running"] == 1
        assert refresh.recover_media_refresh_leases() == 1
        retry, = claim_due_media_refreshes(owner="recovery", force=True)
        assert retry["provider"] == attempted[0]


@pytest.mark.parametrize("posts_before_failure", [0, 1], ids=["before-first", "between-providers"])
def test_projection_storage_error_does_not_strand_claimed_refreshes(tmp_path, posts_before_failure):
    from app.repositories import media_refresh_queue
    from tests.test_deep_audit_media_chain import MediaEndpoint

    with isolated_test_database(), _providers("jellyfin", "emby"), patch.object(refresh, "_debounce_seconds", return_value=0):
        assert _run(tmp_path)["stats"]["generated"] == 1
        pointer = tmp_path / strm.STRM_SUBDIR / "Film" / "Movie.strm"
        assert pointer.is_file()
        assert media_refresh_queue_status()["queued"] == 2
        endpoint = MediaEndpoint(pointer.parent.parent, series={"film": pointer.parent})
        worker = refresh.MediaRefreshCoordinator()
        idle = Event()
        fault_injected = False
        collect = media_refresh_queue.collect_media_refresh_results
        next_due = refresh.next_media_refresh_due_in

        def collect_with_fault():
            nonlocal fault_injected
            if not fault_injected and len(endpoint.provider_posts) == posts_before_failure:
                fault_injected = True
                raise sqlite3.OperationalError("database is locked during result collection")
            collect()

        def observe_idle():
            idle.set()
            return next_due()

        with (
            patch.object(worker, "_client_for", side_effect=endpoint.client),
            patch.object(media_refresh_queue, "collect_media_refresh_results", side_effect=collect_with_fault),
            patch.object(refresh, "next_media_refresh_due_in", side_effect=observe_idle),
        ):
            worker.start()
            try:
                assert idle.wait(timeout=5)
            finally:
                assert worker.stop(timeout=5)

        assert fault_injected
        assert (sorted(endpoint.provider_posts), media_refresh_queue_status()["running"]) == (
            [("emby", "/Items/film/Refresh"), ("jellyfin", "/Items/film/Refresh")], 0,
        )
        assert media_refresh_queue_status()["paths"] == 0
        run = db.get_last_task_run("strm_sync")
        assert run is not None
        result = json.loads(run["result"])
        assert result["media_refresh"] == {"Jellyfin": "success", "Emby": "success"}
        assert not result["refresh_pending"]


def test_actual_client_partial_results_are_saved_on_original_run(tmp_path):
    from tests.test_deep_audit_media_chain import MediaEndpoint

    tree = {"s": [GuangYaFile("a", "A", True, parent_id="s"), GuangYaFile("b", "B", True, parent_id="s")],
            "a": [GuangYaFile("va", "A.mkv", False, 100, "a", "a")],
            "b": [GuangYaFile("vb", "B.mkv", False, 100, "b", "b")]}
    with isolated_test_database(), _providers("jellyfin"):
        _run(tmp_path, tree=tree)
        endpoint = MediaEndpoint(tmp_path / strm.STRM_SUBDIR, series={
            "accepted-a": tmp_path / strm.STRM_SUBDIR / "A", "failed-b": tmp_path / strm.STRM_SUBDIR / "B",
        })
        post = endpoint.post

        def partial_http(url, **kwargs):
            if "failed-b" in url:
                raise OSError("fixture HTTP 503")
            return post(url, **kwargs)

        worker = refresh.MediaRefreshCoordinator()
        group = claim_due_media_refreshes(owner=worker._owner, force=True)[0]
        with patch.object(worker, "_client_for", side_effect=endpoint.client), patch.object(endpoint, "post", side_effect=partial_http):
            worker._process_group(group)
        row = db.get_last_task_run("strm_sync")
        assert row is not None and row["status"] == "success"
        result = json.loads(row["result"])["media_refresh_results"]
        assert result["status"] == "partial" and not result["pending"]
        statuses = {Path(event["path"]).parent.name: event["providers"]["jellyfin"]["status"] for event in result["events"].values()}
        assert statuses == {"A": "success", "B": "failed"}
        assert endpoint.posts == ["/Items/accepted-a/Refresh"]
        assert claim_due_media_refreshes(owner="restart", force=True) == []


@pytest.mark.parametrize("failure", ["timeout", "premature_end", "missing_count", "repeated_page"])
def test_large_library_folder_read_failure_ends_refresh_without_scanning_other_roots(tmp_path, failure):
    from tests.test_deep_audit_media_chain import MediaEndpoint, Response, drain_refresh

    root = tmp_path / strm.STRM_SUBDIR
    endpoint = MediaEndpoint(root, series={"audit-library": root, "strm-root": root})
    folder_available = False

    def upstream_get(url, **kwargs):
        if url.endswith("/Library/VirtualFolders"):
            return Response([{"ItemId": "audit-library", "Name": "影视",
                              "Locations": [str(root), "/archive"], "CollectionType": "movies"}])
        assert url.endswith("/Items")
        if kwargs["params"]["IncludeItemTypes"] == "Folder":
            if not folder_available:
                if failure == "timeout":
                    raise TimeoutError("读取媒体库目录超时")
                if failure == "missing_count":
                    return Response({"Items": []})
                if failure == "repeated_page":
                    return Response({"TotalRecordCount": 2, "Items": [
                        {"Id": "other", "Type": "Folder", "Path": "/archive"},
                    ]})
                return Response({"TotalRecordCount": 2, "Items": []})
            folders = [
                {"Id": "archived-root", "Type": "Folder", "Path": "/archive"},
                {"Id": "strm-root", "Type": "Folder", "Path": str(root)},
            ]
            offset = kwargs["params"]["StartIndex"]
            return Response({"TotalRecordCount": len(folders), "Items": folders[offset:offset + 1]})
        return Response({"TotalRecordCount": 100_001, "Items": [
            {"Id": "another-movie", "Type": "Movie", "Path": "/archive/Other.strm"},
        ]})

    with isolated_test_database(), _providers("jellyfin", "emby"), patch.object(endpoint, "get", side_effect=upstream_get):
        _run(tmp_path)
        db.init_db()
        drain_refresh(endpoint)
        first = db.get_last_task_run("strm_sync")
        assert first is not None and first["status"] == "success"
        assert (root / "Film" / "Movie.strm").is_file()
        assert (json.loads(first["result"])["media_refresh"], endpoint.provider_posts) == (
            {"Jellyfin": "failed", "Emby": "failed"}, [],
        )

        folder_available = True
        db.init_db()
        assert claim_due_media_refreshes(owner="restart", force=True) == []
        _run(tmp_path, tree=_tree(etag="changed"))
        drain_refresh(endpoint)
        latest = db.get_last_task_run("strm_sync")
        assert latest is not None and latest["id"] != first["id"]
        assert json.loads(latest["result"])["media_refresh"] == {"Jellyfin": "success", "Emby": "success"}
        assert sorted(endpoint.provider_posts) == [
            ("emby", "/Items/strm-root/Refresh"), ("jellyfin", "/Items/strm-root/Refresh"),
        ]


@pytest.mark.parametrize("remaining", [("jellyfin",), ()])
def test_provider_disabled_before_failed_enqueue_recovery_reaches_terminal(tmp_path, remaining):
    enqueue = refresh.enqueue_media_refresh

    def unavailable(provider, *args, **kwargs):
        if provider == "emby":
            raise sqlite3.OperationalError("fixture unavailable")
        return enqueue(provider, *args, **kwargs)

    with isolated_test_database():
        with _providers("jellyfin", "emby"), patch.object(refresh, "enqueue_media_refresh", side_effect=unavailable):
            _run(tmp_path)
        assert repository.count_strm_refresh_paths() == 1
        client = Mock(display_name="fixture")
        client.refresh_for_paths.return_value = {"ok": True}
        with _providers(*remaining), patch("app.clients.jellyfin.JellyfinClient", return_value=client):
            STRMMetadataWorker()._flush_media_refresh(force=True)
            assert repository.count_strm_refresh_paths() == 0
            worker = refresh.MediaRefreshCoordinator()
            groups = claim_due_media_refreshes(owner=worker._owner, force=True)
            assert {group["provider"] for group in groups} == {"jellyfin", "emby"}
            for group in groups:
                worker._process_group(group)
        assert client.refresh_for_paths.call_count == int("jellyfin" in remaining)
        db.init_db()
        worker._reconcile_results()
        row = db.get_last_task_run("strm_sync")
        assert row is not None
        result = json.loads(row["result"])
        assert result["media_refresh"] == {"Jellyfin": "success" if remaining else "failed", "Emby": "failed"}
        assert row["status"] == "success" and result["strm_partial"] is False
        assert not result["refresh_pending"]
        state = json.loads(db.kv_get("media_refresh_queue:v1"))
        assert state["events"] == state["origins"] == state["groups"] == {}


def test_superseded_provider_is_settled_while_other_provider_is_still_queued(tmp_path):
    enqueue = refresh.enqueue_media_refresh

    def unavailable(provider, *args, **kwargs):
        if provider == "emby":
            raise sqlite3.OperationalError("fixture unavailable")
        return enqueue(provider, *args, **kwargs)

    with isolated_test_database():
        with _providers("jellyfin", "emby"), patch.object(refresh, "enqueue_media_refresh", side_effect=unavailable):
            _run(tmp_path)
        first = db.get_last_task_run("strm_sync")
        assert first is not None
        original = json.loads(first["result"])
        assert original["refresh_pending"]
        assert original["media_refresh"] == {"Emby": "pending", "Jellyfin": "queued"}
        status = scheduler_module.strm_status(first["id"])["data"]["task"]["media_refresh"]
        assert status["pending"] and status["providers"] == original["media_refresh"]
        assert "Emby 待重试" in scheduler_module._refresh_notification_label(status["providers"])

        # 同一路径有新一轮变化，原 Emby outbox 已被替代；Jellyfin 的原队列仍有效。
        with _providers("jellyfin"):
            _run(tmp_path, tree=_tree(etag="changed"))
            STRMMetadataWorker()._flush_media_refresh(force=True)
        db.init_db()
        worker = refresh.MediaRefreshCoordinator()
        worker._reconcile_results()
        row = db.get_task_run(first["id"])
        assert row is not None
        result = json.loads(row["result"])
        assert result["media_refresh"] == {"Emby": "failed", "Jellyfin": "queued"}
        assert result["refresh_pending"]
        assert "后续变化取代" in str(result["media_refresh_results"])

        groups = claim_due_media_refreshes(owner=worker._owner, force=True)
        assert len(groups) == 1 and groups[0]["provider"] == "jellyfin"
        client = Mock()
        client.refresh_for_paths.return_value = {"ok": True, "succeeded_paths": groups[0]["paths"]}
        with patch.object(worker, "_client_for", return_value=client):
            worker._process_group(groups[0])
        client.refresh_for_paths.assert_called_once()
        row = db.get_task_run(first["id"])
        latest = db.get_last_task_run("strm_sync")
        assert row is not None and latest is not None and row["id"] != latest["id"]
        result = json.loads(row["result"])
        assert result["media_refresh"] == {"Emby": "failed", "Jellyfin": "success"}
        assert not result["refresh_pending"]
        assert json.loads(latest["result"])["media_refresh"] == {"Jellyfin": "success"}
        assert claim_due_media_refreshes(owner="restart", force=True) == []


def test_faster_refresh_cannot_be_overwritten_by_scheduler_queued_result(tmp_path):
    with isolated_test_database(), _providers("jellyfin"):
        enqueue = refresh.enqueue_media_refresh_paths
        worker = refresh.MediaRefreshCoordinator()
        client = Mock(display_name="fixture")
        client.refresh_for_paths.return_value = {"ok": False, "fallback": "HTTP 503"}

        def consume_before_return(*args, **kwargs):
            result = enqueue(*args, **kwargs)
            group = claim_due_media_refreshes(owner=worker._owner, force=True)[0]
            with patch.object(worker, "_client_for", return_value=client):
                worker._process_group(group)
            return result

        with patch.object(refresh, "enqueue_media_refresh_paths", side_effect=consume_before_return):
            _run(tmp_path)
        row = db.get_last_task_run("strm_sync")
        assert row is not None and row["status"] == "success"
        assert json.loads(row["result"])["media_refresh"] == {"Jellyfin": "failed"}


@pytest.mark.parametrize("newer_finished", [False, True])
def test_run_fence_preserves_newer_confirmation_after_origin_gc(tmp_path, newer_finished):
    from app.repositories import organize_confirmations as confirmations

    with isolated_test_database():
        confirmations.create_organize_confirmation(
            token="s06-newer", fingerprint="s06-newer", chat_id="s06-chat", source_name="S",
            directory_path="Film", payload={"_notification_suppressed": True}, expires_at="2099-01-01 00:00:00",
        )
        confirmations.update_organize_confirmation("s06-newer", status="completed", result_json="{}")
        options = {"notify_override": False, "notification_threads": [{
            "topic": "confirmation", "thread_key": "confirmation:s06-newer", "token": "s06-newer",
            "chat_id": "s06-chat", "topic_enabled": False,
        }]}
        with _providers("jellyfin"):
            _run(tmp_path / "old", run_options=options)
        old_run = db.get_last_task_run("strm_sync")
        assert old_run is not None
        worker = refresh.MediaRefreshCoordinator()
        old = claim_due_media_refreshes(owner=worker._owner, force=True)[0]
        with _providers("emby"):
            _run(tmp_path / "new", run_options=options)
        new_run = db.get_last_task_run("strm_sync")
        assert new_run is not None
        new = claim_due_media_refreshes(owner=worker._owner, force=True)[0]
        client = Mock(display_name="fixture")
        client.refresh_for_paths.return_value = {"ok": True}
        if newer_finished:
            with patch.object(worker, "_client_for", return_value=client):
                worker._process_group(new)
            assert str(new_run["id"]) not in json.loads(db.kv_get("media_refresh_queue:v1"))["origins"]
        row = confirmations.get_organize_confirmation("s06-newer")
        assert row is not None
        newer = json.loads(row["result_json"])["_downstream"]
        assert newer["media_refresh"] == ("Emby 请求已受理" if newer_finished else "Emby 已排队")
        client.refresh_for_paths.return_value = {"ok": False, "fallback": "late HTTP 503"}
        with patch.object(worker, "_client_for", return_value=client):
            worker._process_group(old)
        row = confirmations.get_organize_confirmation("s06-newer")
        assert row is not None
        assert json.loads(row["result_json"])["_downstream"] == newer
        old_history = db.get_task_run(old_run["id"])
        new_history = db.get_task_run(new_run["id"])
        assert old_history is not None and new_history is not None
        assert json.loads(old_history["result"])["media_refresh"] == {"Jellyfin": "failed"}
        assert json.loads(new_history["result"])["media_refresh"] == {"Emby": "success" if newer_finished else "queued"}
        if not newer_finished:
            client.refresh_for_paths.return_value = {"ok": True}
            with patch.object(worker, "_client_for", return_value=client):
                worker._process_group(new)
        db.init_db()
        worker._reconcile_results()
        state = json.loads(db.kv_get("media_refresh_queue:v1"))
        assert state["events"] == state["origins"] == state["groups"] == {}


@pytest.mark.parametrize("trigger_type", ["organize", "manual", "cron"])
def test_organize_refresh_off_survives_recovery_and_metadata_without_affecting_independent_sync(tmp_path, trigger_type):
    from tests.test_strm_metadata_root_policy import _Response

    tree = _tree()
    tree["d"].append(GuangYaFile("nfo", "Movie.nfo", False, 8, "n1", "d"))
    with isolated_test_database(), _providers("jellyfin", "emby"):
        get_bool = refresh.config.get_bool
        with patch.object(scheduler_module, "get_bool", side_effect=lambda key, default=False: (
            False if key == "GY_ORGANIZE_EMBY_REFRESH" else get_bool(key, default)
        )), patch.object(refresh, "enqueue_media_refresh_paths", return_value={"Jellyfin": "pending", "Emby": "pending"}):
            # 模拟进程重启后的持久变化领取：没有原始内存 override。
            repository.enqueue_strm_change_targets([{
                "source_id": "s", "kind": "video", "action": "upsert", "file_id": "v",
                "parent_id": "d", "name": "Movie.mkv", "rel_dir": "Film",
            }])
            result = _run(tmp_path, enabled=None, tree=tree, trigger_type=trigger_type, metadata_exts={"nfo"})
        assert result["ok"] and result["stats"]["generated"] == 1
        jobs = repository.list_strm_metadata_queue()
        assert len(jobs) == 1
        enabled = trigger_type != "organize"
        assert json.loads(jobs[0]["refresh_policy_json"])["enabled"] is enabled
        entries = repository.list_strm_refresh_entries()
        assert bool(entries) is enabled
        assert all(entry["allow_emby"] for entry in entries)
        repository.acknowledge_strm_refresh_paths(entries)
        worker = STRMMetadataWorker()
        worker._client = cast(GuangYaClient, _TreeClient(tree))
        with patch("app.modules.strm_metadata_worker.get_bool", return_value=True), patch(
            "app.modules.strm_metadata_worker.get", side_effect=lambda key, default="": (
                str(tmp_path) if key == "STRM_ROOT" else "nfo" if key == "STRM_METADATA_EXTS" else default
            ),
        ), patch("app.modules.strm.requests.get", return_value=_Response()), patch.object(
            refresh, "enqueue_media_refresh_paths", return_value={"Jellyfin": "pending", "Emby": "pending"},
        ):
            assert worker._process_one()
        assert (tmp_path / strm.STRM_SUBDIR / "Film" / "Movie.nfo").is_file()
        entries = repository.list_strm_refresh_entries()
        assert bool(entries) is enabled
        assert all(entry["allow_emby"] for entry in entries)
        if enabled:
            _consume(providers=("jellyfin", "emby"), expected_paths=[entry["path"] for entry in entries])
        else:
            worker._flush_media_refresh(force=True)
            assert media_refresh_queue_status()["paths"] == 0


@pytest.mark.parametrize("switches", [(False, True), (True, False)])
def test_coalesced_organize_requests_never_reenable_a_disabled_batch(tmp_path, switches):
    with isolated_test_database(), patch.object(scheduler_module.threading, "Thread"):
        scheduler = STRMScheduler()
        for index, enabled in enumerate(switches):
            assert scheduler.trigger(
                "organize", media_server_refresh_override=enabled, debounce_seconds=1,
                organize_changes=[{"source_id": "s", "file_id": str(index), "kind": "video", "action": "upsert"}],
            )["ok"]
        options = scheduler._pending_organize_options
        assert options is not None and len(options["organize_changes"]) == 2
        scheduler._run_options = options
        policy = scheduler._refresh_overflow_sink(str(tmp_path))
        path = Path(policy.media_root) / "Film" / "Movie.strm"
        repository.upsert_strm_index("guangya:s", "v", "e", 1, "Movie.mkv", str(path), refresh_policy=policy)
        policy([str(path.parent)])
        assert repository.list_strm_refresh_entries() == []


_CHILD = r'''
import os, socket, sys
from pathlib import Path
from unittest.mock import patch
# 在应用导入前封闭子进程网络；不依赖本机未入库的执行脚本。
def deny_network(event, args):
    if event in ('socket.getaddrinfo', 'socket.gethostbyname'):
        raise AssertionError('network disabled in crash-recovery subprocess')
    if event in ('socket.connect', 'socket.bind', 'socket.sendto') and args[0].family != socket.AF_UNIX:
        raise AssertionError('network disabled in crash-recovery subprocess')

sys.addaudithook(deny_network)
import tests
from app import database as db
from app.repositories import strm as repository
from tests.test_strm_refresh_closure import _run, _providers

db.configure_database(Path(sys.argv[1]), test_mode=True)
original = repository.upsert_strm_index

def crash_after_commit(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(73)

with _providers('jellyfin', 'emby'), patch.object(repository, 'upsert_strm_index', side_effect=crash_after_commit):
    _run(Path(sys.argv[2]), mode=sys.argv[3], enabled=sys.argv[4]=='1', allow_emby=sys.argv[5]=='1')
os._exit(74)
'''


@pytest.mark.parametrize("mode", ["full", "fast"])
@pytest.mark.parametrize("enabled,allow_emby", [(True, True), (True, False), (False, False)])
def test_commit_crash_replays_refresh_without_rewriting_current_strm(tmp_path, mode, enabled, allow_emby):
    with isolated_test_database() as database_path, _providers():
        child = subprocess.run(
            [sys.executable, "-c", _CHILD, str(database_path), str(tmp_path), mode, str(int(enabled)), str(int(allow_emby))],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert child.returncode == 73, (child.returncode, child.stdout, child.stderr)
        paths = list(tmp_path.rglob("*.strm"))
        assert len(paths) == len(repository.list_strm_index("guangya:s")) == 1
        entries = repository.list_strm_refresh_entries()
        assert len(entries) == int(enabled)
        if entries:
            assert entries[0]["allow_emby"] is allow_emby
        before = paths[0].read_bytes()
        replay = _run(tmp_path, enabled=enabled, allow_emby=allow_emby)
        assert replay["stats"]["generated"] == 0 and replay["stats"]["skipped"] == 1
        assert paths[0].read_bytes() == before
        assert repository.list_strm_refresh_entries() == entries
        if enabled:
            _consume(providers=("jellyfin", "emby") if allow_emby else ("jellyfin",), expected_paths=[str(paths[0])])
        else:
            with _providers("jellyfin", "emby"):
                STRMMetadataWorker()._flush_media_refresh(force=True)
            assert media_refresh_queue_status()["paths"] == 0


def _takeover_tree(*, moved=False):
    primary = GuangYaFile("primary", "Movie Cut.mkv", False, 64 * 1024**2, "main-v1", "old")
    alternate = GuangYaFile("alternate", "Movie  Cut.mkv", False, 32 * 1024**2, "alt-v1", "old")
    return {
        "s": [GuangYaFile("old", "Old", True, parent_id="s"), GuangYaFile("new", "New", True, parent_id="s")],
        "old": [alternate] if moved else [primary, alternate],
        "new": [replace(primary, parent_id="new")] if moved else [],
    }


_TAKEOVER_CHILD = _CHILD.split("original = repository.upsert_strm_index", 1)[0] + r'''
from app.modules import strm
from tests.test_strm_refresh_closure import _takeover_tree

def crash_before_index(source, file_id, etag, size, filename, path, fingerprint, **kwargs):
    assert (source, file_id) == ('guangya:s', 'alternate')
    assert tuple(kwargs['conflicting_file_ids']) == ('primary',)
    assert Path(path).read_text() == strm.build_play_url('http://play.invalid', file_id, etag, size, filename)
    os._exit(73)

with _providers('jellyfin'), patch.object(repository, 'upsert_strm_index', side_effect=crash_before_index):
    _run(Path(sys.argv[2]), mode='fast', tree=_takeover_tree(moved=True), queue_only=True)
os._exit(74)
'''


@pytest.mark.parametrize("mode", ["fast", "full", "refresh_disabled", "externally_edited"])
def test_interrupted_alternate_takeover_replays_ownership_and_refresh(tmp_path, mode):
    root = tmp_path / strm.STRM_SUBDIR
    old, new = (root / folder / "Movie Cut.strm" for folder in ("Old", "New"))
    moved_tree = _takeover_tree(moved=True)
    desired = moved_tree["new"][0]
    with isolated_test_database() as db_path, _providers("jellyfin"):
        first = _run(tmp_path, tree=_takeover_tree())
        assert first["ok"] and first["stats"]["generated"] == 1
        _consume(providers=("jellyfin",), expected_paths=[str(old)])
        assert repository.enqueue_strm_change_targets([{
            "source_id": "s", "kind": "video", "action": "upsert", "file_id": desired.file_id,
            "rel_dir": "New", "name": desired.name, "parent_id": desired.parent_id,
            "etag": desired.etag, "size": desired.size,
        }], not_before_seconds=0) == 1
        child = subprocess.run([sys.executable, "-c", _TAKEOVER_CHILD, str(db_path), str(tmp_path)],
                               capture_output=True, text=True, timeout=30, check=False)
        assert child.returncode == 73, (child.stdout, child.stderr)
        assert "/playgy/alternate/" in old.read_text() and not new.exists()
        assert {row["file_id"]: row["strm_path"] for row in repository.list_strm_index("guangya:s")} == {
            "primary": str(old),
        }
        assert repository.count_strm_refresh_paths() == 0
        with db.get_conn() as conn:
            lease, = conn.execute("SELECT lease_until FROM strm_change_queue WHERE state='running'").fetchone()
        with patch.object(repository.time, "time", return_value=float(lease) + 1):
            assert repository.recover_stale_strm_change_targets() == 1

        if mode == "externally_edited":
            old.write_text("http://manual.invalid/untouched", encoding="utf-8")
            result = _run(tmp_path, mode="fast", tree=moved_tree, queue_only=True)
            assert result["partial"] and result["stats"]["failed"] == 1
            assert old.read_text() == "http://manual.invalid/untouched" and not new.exists()
            assert repository.count_strm_refresh_paths() == 0
            assert repository.list_strm_index("guangya:s")[0]["file_id"] == "primary"
            return

        sync_mode = "full" if mode == "full" else "fast"
        refresh_enabled = mode != "refresh_disabled"
        result = _run(tmp_path, mode=sync_mode, tree=moved_tree, queue_only=True, enabled=refresh_enabled)
        assert result["ok"] and not result.get("partial") and result["stats"]["failed"] == 0, result
        assert result["stats"]["generated"] == 1
        assert "/playgy/alternate/" in old.read_text() and "/playgy/primary/" in new.read_text()
        assert {row["file_id"]: row["strm_path"] for row in repository.list_strm_index("guangya:s")} == {
            "alternate": str(old), "primary": str(new),
        }
        assert repository.list_strm_path_cleanup("guangya:s") == []
        assert not repository.list_strm_video_takeovers("guangya:s")
        if sync_mode == "fast":
            assert repository.count_pending_strm_change_targets() == 0
        _consume(providers=("jellyfin",), expected_paths=[str(old), str(new)] if refresh_enabled else [str(old)])


@pytest.mark.parametrize("recovery", ["installed", "externally_edited", "refresh_unavailable"])
def test_retirement_recovers_verified_takeover_before_cleaning(tmp_path, recovery):
    old = tmp_path / strm.STRM_SUBDIR / "Old/Movie Cut.strm"
    untracked = old.with_name("Untracked.strm")
    desired = _takeover_tree(moved=True)["new"][0]
    sources = strm.plan_strm_sources([{"id": "s", "name": "S"}], prefixes={"s": ""})
    with isolated_test_database() as db_path, _providers("jellyfin"):
        assert db.reconcile_configured_strm_sources(sources, str(tmp_path)) == []
        assert _run(tmp_path, tree=_takeover_tree())["stats"]["generated"] == 1
        _consume(providers=("jellyfin",), expected_paths=[str(old)])
        untracked.write_bytes(old.read_bytes())
        kept_bytes = untracked.read_bytes()
        assert repository.enqueue_strm_change_targets([{
            "source_id": "s", "kind": "video", "action": "upsert", "file_id": desired.file_id,
            "rel_dir": "New", "name": desired.name, "parent_id": desired.parent_id,
            "etag": desired.etag, "size": desired.size,
        }], not_before_seconds=0) == 1
        child = subprocess.run([sys.executable, "-c", _TAKEOVER_CHILD, str(db_path), str(tmp_path)],
                               capture_output=True, text=True, timeout=30, check=False)
        assert child.returncode == 73, (child.returncode, child.stdout, child.stderr)
        db.init_db()
        [pending] = repository.list_strm_video_takeovers("guangya:s")
        assert pending.file_id == "alternate" and not pending.committed
        assert repository.list_strm_index("guangya:s")[0]["file_id"] == "primary"
        installed_bytes = old.read_bytes()
        assert b"/playgy/alternate/" in installed_bytes
        assert db.reconcile_configured_strm_sources([], str(tmp_path)) == ["s"]

        if recovery == "externally_edited":
            old.write_bytes(b"http://external.invalid/keep-this-pointer")
        elif recovery == "refresh_unavailable":
            with db.get_conn() as conn:
                conn.execute("CREATE TRIGGER test_retire_refresh BEFORE INSERT ON strm_refresh_outbox "
                             "BEGIN SELECT RAISE(ABORT, 'fixture refresh outbox unavailable'); END")

        if recovery != "installed":
            before = old.read_bytes()
            blocked = _run(tmp_path, retire=True, allow_emby=False)
            assert blocked["ok"] and blocked["strm_partial"] and blocked["stats"]["retired_blocked"] == 1, blocked
            assert blocked["stats"]["cleaned"] == 0
            assert (old.read_bytes(), untracked.read_bytes()) == (before, kept_bytes)
            assert repository.list_strm_video_takeovers("guangya:s") == [pending]
            assert repository.list_strm_index("guangya:s")[0]["file_id"] == "primary"
            assert db.list_strm_retired_sources()[0]["attempts"] == 1
            assert not repository.list_strm_refresh_entries()
            assert media_refresh_queue_status()["paths"] == 0
            if recovery == "externally_edited":
                old.write_bytes(installed_bytes)
            else:
                with db.get_conn() as conn:
                    conn.execute("DROP TRIGGER test_retire_refresh")

        finished = _run(tmp_path, retire=True, allow_emby=False)
        assert finished["ok"] and not finished["strm_partial"], finished
        assert finished["stats"]["cleaned"] == 1 and finished["stats"]["retired_blocked"] == 0
        assert not old.exists() and untracked.read_bytes() == kept_bytes
        assert repository.list_strm_index("guangya:s") == []
        assert repository.list_strm_path_cleanup("guangya:s") == []
        assert repository.list_strm_video_takeovers("guangya:s") == []
        assert db.list_strm_retired_sources() == []
        assert {row["path"] for row in repository.list_strm_refresh_entries()} == {str(old)}
        replay = _run(tmp_path, retire=True, allow_emby=False)
        assert replay["stats"]["retired_sources"] == replay["stats"]["cleaned"] == 0
        _consume(providers=("jellyfin",), expected_paths=[str(old)])


_MANUAL_TAKEOVER_CHILD = _CHILD.split("original = repository.upsert_strm_index", 1)[0] + r'''
from dataclasses import replace
from app.modules import strm
from tests.test_strm_refresh_closure import _takeover_tree, _TreeClient

root, failure_id, action = Path(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
tree = _takeover_tree(moved=True)
primary, alternate = tree['new'][0], tree['old'][0]
tree.update(old=[replace(primary, parent_id='old')], new=[replace(alternate, parent_id='new')])
db.init_db()

with _providers('jellyfin'):
    if action == 'crash':
        def abort(*args, **kwargs):
            assert args[:2] == ('guangya:s', 'primary')
            assert tuple(kwargs['conflicting_file_ids']) == ('alternate',)
            assert '/playgy/primary/' in Path(args[5]).read_text()
            assert db.list_strm_failures(status='retrying')[0]['id'] == failure_id
            os._exit(73)

        runtime = {'sources': strm.plan_strm_sources([{'id': 's', 'name': 'S'}], prefixes={'s': ''}),
                   'strm_root': str(root), 'base_url': 'http://play.invalid', 'skip_threshold_mb': 0,
                   'media_server_refresh': 'no-refresh' not in sys.argv[5:]}
        with patch.object(repository, 'upsert_strm_index', side_effect=abort):
            strm.retry_strm_failures([failure_id], 'manual', client=_TreeClient(tree), runtime_config=runtime)
        os._exit(74)

    with db.get_conn() as conn:
        conn.execute("CREATE TRIGGER audit_manual_takeover_refresh BEFORE INSERT ON strm_refresh_outbox "
                     "WHEN NEW.path LIKE '%/Old/Movie Cut.strm' "
                     "BEGIN SELECT RAISE(ABORT, 'audit takeover outbox unavailable'); END")
    blocked = _run(root, mode='full', tree=tree)
    assert blocked['partial'], blocked
    [pending] = db.list_strm_failures(status='open')
    [handoff] = repository.list_strm_video_takeovers('guangya:s')
    assert pending['id'] == handoff.failure_id == failure_id and handoff.committed
    assert all('/Old/' not in entry['path'] for entry in repository.list_strm_refresh_entries())
    with db.get_conn() as conn:
        conn.execute('DROP TRIGGER audit_manual_takeover_refresh')
    replay = _run(root, mode='full', tree=tree)
    assert replay['ok'] and not replay.get('partial'), replay
    assert [row['id'] for row in db.list_strm_failures(status='resolved')] == [failure_id]
    assert not repository.list_strm_video_takeovers('guangya:s')
'''


def test_full_scan_replays_manual_takeover_under_original_failure_id(tmp_path):
    root = tmp_path / strm.STRM_SUBDIR
    old, new = (root / folder / "Movie Cut.strm" for folder in ("Old", "New"))
    with isolated_test_database() as db_path, _providers("jellyfin"):
        assert _run(tmp_path, tree=_takeover_tree(moved=True))["stats"]["generated"] == 2
        _consume(providers=("jellyfin",), expected_paths=[str(old), str(new)])
        failure_id = db.record_strm_failure(
            source_id="s", source_name="S", file_id="primary", parent_id="old",
            filename="Movie Cut.mkv", rel_dir="Old", target_rel_path="Old/Movie Cut.strm",
            action="generate", error="audit manual retry",
        )
        for action, expected in (("crash", 73), ("recover", 0)):
            child = subprocess.run(
                [sys.executable, "-c", _MANUAL_TAKEOVER_CHILD, str(db_path), str(tmp_path), str(failure_id), action],
                capture_output=True, text=True, timeout=30, check=False,
            )
            assert child.returncode == expected, (child.stdout, child.stderr)
        assert "/playgy/primary/" in old.read_text() and "/playgy/alternate/" in new.read_text()
        assert repository.list_strm_path_cleanup("guangya:s") == []
        _consume(providers=("jellyfin",), expected_paths=[str(old), str(new)])


def test_retirement_replays_manual_takeover_and_refreshes_both_removed_paths(tmp_path):
    root = tmp_path / strm.STRM_SUBDIR
    old, new = (root / folder / "Movie Cut.strm" for folder in ("Old", "New"))
    sources = strm.plan_strm_sources([{"id": "s", "name": "S"}], prefixes={"s": ""})
    with isolated_test_database() as db_path, _providers("jellyfin"):
        assert db.reconcile_configured_strm_sources(sources, str(tmp_path)) == []
        assert _run(tmp_path, tree=_takeover_tree(moved=True))["stats"]["generated"] == 2
        _consume(providers=("jellyfin",), expected_paths=[str(old), str(new)])
        failure_id = db.record_strm_failure(
            source_id="s", source_name="S", file_id="primary", parent_id="old",
            filename="Movie Cut.mkv", rel_dir="Old", target_rel_path="Old/Movie Cut.strm",
            action="generate", error="audit manual retry",
        )
        child = subprocess.run(
            [sys.executable, "-c", _MANUAL_TAKEOVER_CHILD, str(db_path), str(tmp_path),
             str(failure_id), "crash", "no-refresh"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert child.returncode == 73, (child.stdout, child.stderr)
        db.init_db()
        [pending] = repository.list_strm_video_takeovers("guangya:s")
        assert pending.failure_id == failure_id and not pending.committed
        assert pending.refresh_policy is not None and not pending.refresh_policy.enabled
        assert "/playgy/primary/" in old.read_text() and "/playgy/primary/" in new.read_text()
        assert db.reconcile_configured_strm_sources([], str(tmp_path)) == ["s"]

        finished = _run(tmp_path, retire=True, allow_emby=False)
        assert finished["ok"] and not finished["strm_partial"], finished
        assert not old.exists() and not new.exists()
        assert [row["id"] for row in db.list_strm_failures(status="resolved")] == [failure_id]
        assert repository.list_strm_video_takeovers("guangya:s") == []
        assert repository.list_strm_path_cleanup("guangya:s") == []
        assert db.list_strm_retired_sources() == []
        _consume(providers=("jellyfin",), expected_paths=[str(old), str(new)])
        assert finished["stats"]["cleaned"] == 2
        assert sorted(finished["stats"]["changed_strm_paths"]) == sorted([str(old), str(new)])


@pytest.mark.parametrize("origin", ["outbox", "foreground", "task"])
def test_empty_provider_finishes_without_pending_refresh_or_later_replay(tmp_path, origin):
    target = str(tmp_path / strm.STRM_SUBDIR / "Film")
    with isolated_test_database(), _providers():
        if origin == "outbox":
            repository.enqueue_strm_refresh_paths([target], allow_emby=False)
            worker = STRMMetadataWorker()
            worker._flush_media_refresh(force=True)
            assert not worker._refresh_retry_pending
        elif origin == "foreground":
            with patch.object(scheduler_module, "get", side_effect=lambda k, d="": str(tmp_path) if k == "STRM_ROOT" else d):
                result = STRMScheduler._refresh_media_servers(
                    changed_dirs=[target], refresh_policy=repository.StrmRefreshPolicy(allow_emby=False),
                )
            assert result == {}
        else:
            result = _run(tmp_path)
            assert result["stats"]["generated"] == 1
            assert result["ok"] and not result["partial"]
            assert not result["refresh_pending"] and result["media_refresh"] == {}
            last_run = db.get_last_task_run("strm_sync")
            assert last_run is not None
            assert last_run["status"] == "success"
        assert repository.count_strm_refresh_paths() == 0
        assert media_refresh_queue_status()["paths"] == 0
        with _providers("jellyfin"):
            STRMMetadataWorker()._flush_media_refresh(force=True)
        assert claim_due_media_refreshes(owner="later", force=True) == []


def test_full_scan_during_cloud_move_preserves_last_index_until_stable_scan(tmp_path):
    video = GuangYaFile("v", "Movie.mkv", False, 100, "e", "old")
    tree = {
        "s": [GuangYaFile("old", "Z", True, parent_id="s"), GuangYaFile("new", "A", True, parent_id="s")],
        "old": [video], "new": [],
    }
    media_root = tmp_path / strm.STRM_SUBDIR
    old, new = (media_root / directory / "Movie.strm" for directory in ("Z", "A"))

    def move_after_listing(client, directory):
        listing = client.tree[directory]
        if directory == "old":
            client.tree["old"] = []
            client.tree["new"] = [replace(video, parent_id="new")]
        return listing

    with isolated_test_database(), _providers("jellyfin"), patch.dict(os.environ, STRM_SCAN_WORKERS="1"):
        initial = _run(tmp_path, tree=tree)
        assert initial["stats"]["generated"] == 1
        _consume(providers=("jellyfin",), expected_paths=[str(old)])
        pointer = old.read_bytes()

        with patch.object(_TreeClient, "list_dir", move_after_listing):
            interrupted = _run(tmp_path, tree=tree)
        run = db.get_last_task_run("strm_sync")
        assert run is not None
        assert (run["status"], interrupted["stats"]["generated"], interrupted["stats"]["cleaned"]) == (
            "partial", 0, 0,
        )
        source_stats = interrupted["sources"][0]["stats"]
        assert source_stats["scan_incomplete"] and interrupted["stats"]["clean_skipped"]
        assert any("同一文件出现在两个云端目录" in sample for sample in source_stats["error_samples"])
        assert old.read_bytes() == pointer and not new.exists()
        assert [row["strm_path"] for row in repository.list_strm_index("guangya:s")] == [str(old)]
        assert repository.count_strm_refresh_paths() == 0 and media_refresh_queue_status()["paths"] == 0

        recovered = _run(tmp_path, tree=tree)
        assert recovered["ok"] and not recovered["partial"]
        assert not old.exists() and new.read_bytes() == pointer
        assert [row["strm_path"] for row in repository.list_strm_index("guangya:s")] == [str(new)]
        _consume(providers=("jellyfin",), expected_paths=[str(old), str(new)])


@pytest.mark.parametrize("removal", ["cloud-delete", "retirement"])
def test_single_source_root_file_create_delete_and_refresh(tmp_path, removal):
    with isolated_test_database(), _providers("jellyfin"):
        created = _run(tmp_path, flat=True, allow_emby=False)
        path = tmp_path / strm.STRM_SUBDIR / "Movie.strm"
        assert created["stats"]["generated"] == 1 and path.is_file()
        _consume(providers=("jellyfin",), expected_paths=[str(path)])
        if removal == "retirement":
            db.enqueue_strm_retired_source("s", "S", str(tmp_path))
        deleted = _run(tmp_path, flat=True, allow_emby=False, tree={"s": []}, retire=removal == "retirement")
        assert deleted["stats"]["cleaned"] == 1
        assert not path.exists() and not repository.list_strm_index("guangya:s")
        assert not db.list_strm_retired_sources()
        _consume(providers=("jellyfin",), expected_paths=[str(path)])


@pytest.mark.parametrize("existing", [False, True])
def test_failed_file_index_outbox_commit_retries_instead_of_becoming_current(tmp_path, existing):
    with isolated_test_database(), _providers("jellyfin"):
        path = tmp_path / strm.STRM_SUBDIR / "Film" / "Movie.strm"
        if existing:
            _run(tmp_path, enabled=False, tree=_tree(etag="old"))
        before = path.read_bytes() if existing else None
        original = repository._enqueue_strm_refresh_paths

        def fail_after_outbox_write(*args, **kwargs):
            # 文件已写、索引与 outbox SQL 都已执行，但事务尚未提交。
            assert path.exists()
            original(*args, **kwargs)
            raise sqlite3.OperationalError("commit unavailable")

        with patch.object(repository, "_enqueue_strm_refresh_paths", side_effect=fail_after_outbox_write):
            result = _run(tmp_path)
        assert result["stats"]["failed"] == 1
        assert len(repository.list_strm_index("guangya:s")) == int(existing)
        assert (path.read_bytes() if path.exists() else None) == before
        assert repository.count_strm_refresh_paths() == 0
        replay = _run(tmp_path, allow_emby=False)
        assert replay["stats"]["generated"] == 1 and replay["stats"]["skipped"] == 0
        assert repository.list_strm_index("guangya:s")[0]["etag"] == "e"
        _consume(providers=("jellyfin",), expected_paths=[str(path)])


def test_failed_delete_restores_file_and_index_until_refresh_is_durable(tmp_path):
    with isolated_test_database(), _providers("jellyfin"):
        _run(tmp_path, enabled=False)
        with patch.object(repository, "_enqueue_strm_refresh_paths", side_effect=sqlite3.OperationalError("outbox unavailable")):
            _run(tmp_path, tree={"s": []})
        assert len(list(tmp_path.rglob("*.strm"))) == 1
        assert len(repository.list_strm_index("guangya:s")) == 1
        assert repository.count_strm_refresh_paths() == 0
        replay = _run(tmp_path, tree={"s": []}, allow_emby=False)
        assert replay["stats"]["cleaned"] == 1
        assert not repository.list_strm_index("guangya:s")
        _consume(providers=("jellyfin",), expected_paths=[str(tmp_path / strm.STRM_SUBDIR / "Film" / "Movie.strm")])


def test_root_file_fallback_does_not_allow_root_or_outside_directory_refresh():
    root = "/strm/光鸭云盘"
    plan = plan_refresh_targets([root + "/Movie.strm", "/outside/Movie.strm"], [root, "/outside"], media_roots=[root])
    assert plan.targets == (root + "/Movie.strm",)
    assert not plan_refresh_targets(changed_dirs=[root], media_roots=[root]).has_targets


def test_invalid_empty_source_config_does_not_unlock_retirement(tmp_path):
    with isolated_test_database(), _providers():
        _run(tmp_path, enabled=False, flat=True)
        db.enqueue_strm_retired_source("s", "S", str(tmp_path))
        _run(tmp_path, retire=True, configured_text="[broken")
        assert len(list(tmp_path.rglob("*.strm"))) == 1
        assert len(repository.list_strm_index("guangya:s")) == 1
        assert len(db.list_strm_retired_sources()) == 1


@pytest.mark.parametrize("retire", [False, True])
def test_delete_commit_crash_retains_refresh_after_index_disappears(tmp_path, retire):
    child_code = _CHILD.replace(
        "original = repository.upsert_strm_index", "original = repository.delete_strm_index_ids"
    ).replace(
        "patch.object(repository, 'upsert_strm_index'", "patch.object(repository, 'delete_strm_index_ids'"
    ).replace(
        "_run(Path(sys.argv[2]), mode=sys.argv[3], enabled=sys.argv[4]=='1', allow_emby=sys.argv[5]=='1')",
        "_run(Path(sys.argv[2]), tree={'s': []}, retire=sys.argv[3]=='retire', allow_emby=False)",
    )
    with isolated_test_database() as database_path, _providers():
        _run(tmp_path, enabled=False)
        if retire:
            db.enqueue_strm_retired_source("s", "S", str(tmp_path))
        child = subprocess.run(
            [sys.executable, "-c", child_code, str(database_path), str(tmp_path), "retire" if retire else "delete"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert child.returncode == 73, (child.returncode, child.stdout, child.stderr)
        assert not list(tmp_path.rglob("*.strm"))
        assert not repository.list_strm_index("guangya:s")
        assert repository.count_strm_refresh_paths() == 1
        replay = _run(tmp_path, tree={"s": []}, retire=retire, allow_emby=False)
        assert replay["stats"]["generated"] == replay["stats"]["cleaned"] == 0
        assert not db.list_strm_retired_sources()
        _consume(providers=("jellyfin",), expected_paths=[str(tmp_path / strm.STRM_SUBDIR / "Film" / "Movie.strm")])


def test_move_from_root_keeps_old_file_refresh_until_recovery_handoff(tmp_path):
    with isolated_test_database(), _providers("jellyfin"):
        _run(tmp_path, flat=True, enabled=False)
        previous = tmp_path / strm.STRM_SUBDIR / "Movie.strm"
        result = _run(tmp_path, allow_emby=False)
        assert result["stats"]["generated"] == result["stats"]["cleaned"] == 1
        assert not previous.exists()
        assert not repository.list_strm_path_cleanup("guangya:s")
        _consume(providers=("jellyfin",), expected_paths=[str(previous), str(previous.parent / "Film" / "Movie.strm")])


def test_skipped_provider_is_not_a_durable_handoff(tmp_path):
    with isolated_test_database():
        repository.enqueue_strm_refresh_paths([str(tmp_path / "Film")], allow_emby=False)
        with patch.object(refresh, "enqueue_media_refresh_paths", return_value={"Jellyfin": "skipped"}):
            STRMMetadataWorker()._flush_media_refresh(force=True)
        assert repository.count_strm_refresh_paths() == 1
        assert media_refresh_queue_status()["paths"] == 0


@pytest.mark.parametrize("entry", ["config-trigger", "start-cron"])
def test_real_scheduler_entry_retires_last_source_without_config_short_circuit(tmp_path, entry):
    with isolated_test_database(), ExitStack() as stack:
        # 真正的索引/文件事实；随后仅配置变为空，没有伪造来源解析或校验。
        strm.sync_strm("s", "http://play.invalid", str(tmp_path), client=cast(GuangYaClient, _TreeClient(_tree(flat=True))))
        db.enqueue_strm_retired_source("s", "S", str(tmp_path))
        stack.enter_context(patch.object(config, "_cache", {
            "GY_STRM_SOURCE_DIRS": "[]", "STRM_ROOT": str(tmp_path),
            "GY_STRM_BASE_URL": "", "STRM_SCHEDULE_ENABLED": "1" if entry == "start-cron" else "0",
            "STRM_SCHEDULE_CRON": "* * * * *" if entry == "start-cron" else "",
            "JELLYFIN_ENABLED": "0", "EMBY_ENABLED": "0",
        }))
        scheduler = STRMScheduler()
        for name in ("_notify_success", "_notify_details", "_notify_failure",
                     "_recover_notification_outbox", "_drain_notification_outbox"):
            stack.enter_context(patch.object(scheduler, name))
        # 外围消费者不启动；scheduler 自己的 loop/worker/校验均真实运行。
        for module, getter in (("strm_metadata_worker", "get_strm_metadata_worker"),
                               ("organize_probe_worker", "get_organize_probe_worker")):
            stack.enter_context(patch(f"app.modules.{module}.{getter}", return_value=Mock()))
        assert scheduler._source_dirs() == []
        assert scheduler.validate_config() == ""
        try:
            if entry == "start-cron":
                # scheduler 使用本机无时区时间；显式转换以保持同一时间契约。
                local_now = datetime.now(tz=timezone.utc).astimezone().replace(tzinfo=None)
                scheduler._next_run = local_now - timedelta(seconds=1)
                scheduler._loaded_cron = "* * * * *"
                scheduler.start()
            else:
                assert scheduler.trigger("config-retirement")["ok"]
            assert scheduler._run_released_event.wait(5), "真实 scheduler 入口未完成退役"
            run = db.get_last_task_run("strm_sync")
            assert run is not None
            assert run["trigger_type"] == ("cron" if entry == "start-cron" else "config-retirement")
            result = json.loads(run["result"])
            assert result["stats"]["cleaned"] == result["stats"]["retired_sources"] == 1
            assert not repository.list_strm_index("guangya:s") and not db.list_strm_retired_sources()
            assert not list(tmp_path.rglob("*.strm"))
            assert repository.count_strm_refresh_paths() == 0
            assert run["status"] == "success" and result["media_refresh"] == {}
        finally:
            assert scheduler.stop(timeout=5)
        with _providers("jellyfin"):
            STRMMetadataWorker()._flush_media_refresh(force=True)
        assert claim_due_media_refreshes(owner="later", force=True) == []


def test_commit_and_overflow_share_frozen_policy_and_do_not_duplicate_paths(tmp_path):
    with isolated_test_database():
        scheduler = STRMScheduler()
        scheduler._run_options = {"media_server_refresh_override": True}
        first = replace(scheduler._refresh_overflow_sink(str(tmp_path / "first")), allow_emby=False)
        path = Path(first.media_root) / "Film" / "Movie.strm"
        repository.upsert_strm_index("guangya:s", "v", "e", 1, "Movie.mkv", str(path), refresh_policy=first)
        first([str(path.parent)])
        assert repository.count_strm_refresh_paths() == 2
        scheduler._run_options = {"media_server_refresh_override": False}
        disabled = scheduler._refresh_overflow_sink(str(tmp_path / "second"))
        disabled([str(Path(disabled.media_root) / "Film")])
        # 后一轮开关/根改变，不能污染上一轮已捕获策略；同一路径重复交接不产生副本。
        first([str(path.parent)])
        assert {(entry["path"], entry["allow_emby"]) for entry in repository.list_strm_refresh_entries()} == {
            (str(path), False), (str(path.parent), False),
        }
        scheduler._run_options = {"media_server_refresh_override": True}
        second = scheduler._refresh_overflow_sink(str(tmp_path / "second"))
        second([str(Path(second.media_root) / "Film")])
        assert {(entry["path"], entry["allow_emby"]) for entry in repository.list_strm_refresh_entries()} == {
            (str(path), False), (str(path.parent), False), (str(Path(second.media_root) / "Film"), True),
        }


def test_notification_pending_refresh_label_is_localized_and_not_failed():
    label = scheduler_module._refresh_notification_label({"媒体库": "pending", "Emby": "queued"})
    assert label == "媒体库 待重试（等待配置恢复） / Emby 已排队"


@pytest.mark.parametrize("success", [True, "success"])
def test_strm_summary_reports_accepted_refresh_and_partial_provider(success):
    event = STRMScheduler._build_success_event(
        {"generated": 1}, {"Jellyfin": success, "Emby": "partial"}, 1.0,
        "manual", [{"id": "s", "name": "S"}], "/synthetic/strm",
    )
    assert event.title == "⚠️ STRM 同步部分完成"
    assert dict(event.fields)["媒体库刷新"] == "Jellyfin 请求已受理 / Emby 部分失败（请手动刷新）"


@pytest.mark.parametrize("refresh_result", [
    {"媒体库": "pending"},
    {"Jellyfin": True, "Emby": "pending"},
    {"Jellyfin": "queued", "Emby": "pending"},
])
def test_pending_refresh_event_is_partial_without_generation_failures(refresh_result):
    event = STRMScheduler._build_success_event(
        {"generated": 1, "failed": 0}, refresh_result, 1.0, "manual",
        [{"id": "s", "name": "S"}], "/synthetic/strm",
    )
    assert event.title == "⚠️ STRM 同步部分完成"
    text = dict(event.fields)["媒体库刷新"]
    assert isinstance(text, str)
    assert "待重试（等待配置恢复）" in text
    assert "pending" not in text and "❌" not in text


@pytest.mark.parametrize("restricted", [False, True])
def test_notification_pending_standalone_publish_cannot_claim_completion(tmp_path, restricted):
    with isolated_test_database(), patch.object(
        refresh, "enqueue_media_refresh_paths", return_value={"媒体库": "pending"},
    ):
        result = _run(tmp_path, allow_emby=False)
        assert result["partial"] and not result["strm_partial"]
        assert result["media_refresh"] == {"媒体库": "pending"}
        recipients = ["100", "200"] if restricted else ["100"]
        with patch("app.modules.telegram_notification_center.publish_notification_thread") as publish:
            STRMScheduler._notify_success(
                result["stats"], result["media_refresh"], 1.0, "manual",
                [{"id": "s", "name": "S"}], "/synthetic/private-root",
                notify_override=True, chat_ids=recipients,
                uses_default_notification_scope=False,
            )
        assert publish.call_count == len(recipients)
        for call in publish.call_args_list:
            event = call.args[1]
            assert event.title == "⚠️ STRM 同步部分完成"
            assert call.kwargs["importance"].name == "ERROR"
            if restricted:
                assert "private-root" not in str(event)
            else:
                assert dict(event.fields)["媒体库刷新"] == "媒体库 待重试（等待配置恢复）"


def test_crash_child_network_guard_runs_without_repository_or_temporary_helpers(tmp_path):
    bootstrap = _CHILD.split("\nimport tests\n", 1)[0]
    child = subprocess.run(
        [sys.executable, "-c", bootstrap + "\ntry:\n    socket.getaddrinfo('network.invalid', 443)\nexcept AssertionError as exc:\n    assert str(exc) == 'network disabled in crash-recovery subprocess'\nelse:\n    raise AssertionError('DNS was not blocked')\n"],
        cwd=tmp_path, capture_output=True, text=True, timeout=10, check=False,
    )
    assert child.returncode == 0, (child.stdout, child.stderr)
