"""整理话题地址必须经过持久任务、延迟确认汇总和 STRM 更新继续有效。"""
from __future__ import annotations

import json
import socket
import threading
from copy import deepcopy
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

import pytest
import requests

from app import database as db
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.clients.guangya import GuangYaClient, GuangYaLoginRequired
from app.bot import handlers
from app.modules import organize_tasks
from app.modules import telegram_notification_center as center
from app.modules.organize import Organizer, OrganizeRules
from app.modules.organize_confirmations import skip_confirmation
from app.modules.organize_results import read_organize_result
from app.modules.scheduler import _publish_foreground_linked_notification_threads
from app.modules.telegram_notification_policy import NotificationTopic
from app.modules import telegram_write_confirmations as confirmations
from app.modules.telegram_organize_lifecycle import (
    publish_organize_lifecycle,
    update_organize_lifecycle_downstream,
)
from app.notifier import TelegramSendResult
from app.repositories.telegram_notifications import get_notification
from tests.support import FakeTelegramBot, fake_telebot_types, isolated_test_database


class _ImmediateThread:
    def __init__(self, *, target, args=(), **_kwargs):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class _OfflineOrganizer(Organizer):
    """替换云盘读写；任务、通知投影和持久化全部使用生产实现。"""

    failure = False

    def __init__(self, client=None):
        self.client = cast(GuangYaClient, client or SimpleNamespace())

    def close(self) -> bool:
        return True

    def _validate_target_outside_source(self, source_id: str, target_id: str) -> None:
        pass

    def organize(self, *_args, **_kwargs):
        if self.failure:
            raise RuntimeError("isolated source failure")
        return [], {
            "total": 2, "moved": 1, "need_confirm": 1, "failed": 0,
            "confirmation_groups": [{
                "source_dir_id": "source", "source_parent_id": "parent",
                "source_name": "隔离来源", "directory": "待确认", "identity": "测试媒体",
                "files": [{"file_id": "video", "name": "episode.mkv",
                           "parent_id": "parent", "size": 100}],
                "companions": [], "candidates": [],
            }],
        }


@pytest.fixture
def offline(monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("R06 forbids outbound connections")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    with isolated_test_database():
        yield


def _outbox(task_id, chat_id):
    row = get_notification(center.notification_thread_event_key(
        f"organize:{task_id}", topic=NotificationTopic.ORGANIZE, chat_id=chat_id,
    ))
    assert row is not None
    return row


@pytest.fixture
def fenced_parent(offline):
    from app.modules import telegram_organize_lifecycle as lifecycle

    stopped = threading.Event()
    stopped.set()
    with (
        patch("app.modules.telegram_notification_policy.notifications_enabled", return_value=True),
        patch("app.modules.telegram_notification_policy.notification_level", return_value="standard"),
        patch.object(center, "_dispatch_stop", stopped),
    ):
        assert publish_organize_lifecycle(
            "fenced-parent", {"total": 2, "moved": 1, "need_confirm": 1,
                              "delivery_route": {"chat_id": "100", "message_thread_id": 500}},
            source_name="隔离来源", chat_id="100",
        )
        yield lifecycle


@pytest.mark.parametrize("latest_refresh", ["Emby 已排队", "Emby 已刷新"])
def test_late_strm_run_does_not_publish_over_new_parent(fenced_parent, latest_refresh):
    assert update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh=latest_refresh,
        strm_run_id=20,
    )
    before = _outbox("fenced-parent", "100")
    result = update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh="Jellyfin 失败",
        partial=True, error="旧运行晚回执", strm_run_id=10,
    )
    assert result.status == "stale_run"
    assert _outbox("fenced-parent", "100") == before
    assert json.loads(before["event_json"])["lifecycle"]["downstream"]["strm_run_id"] == 20


def test_new_run_replaces_old_receipt_but_preserves_parent_attention(fenced_parent):
    assert update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh="旧刷新待接管",
        partial=True, error="旧运行失败", strm_run_id=10,
        refresh_handoff={"paths": ["/isolated/old"], "allow_emby": True},
    )
    assert update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh="Emby 已刷新",
        strm_run_id=20,
    )
    event = json.loads(_outbox("fenced-parent", "100")["event_json"])
    assert event["lifecycle"]["downstream"] == {"partial": False, "error": "", "strm_run_id": 20}
    assert "refresh" not in event["lifecycle"]
    assert dict(event["fields"])["媒体库"] == "Emby 已刷新"
    assert event["lifecycle"]["parent"]["state"] == "partial"
    assert event["state"] == "partial"


@pytest.mark.parametrize("cleanup_failed", [True, False], ids=["pagination-failed", "safe-retention"])
def test_task_cleanup_summary_survives_strm_edit_of_original_card(offline, cleanup_failed):
    manager = organize_tasks.OrganizeTaskManager()
    rules = OrganizeRules(
        target_dir_id="archive", clean_empty=False, link_strm=True,
        notify_enabled=True, library_notify=True, media_info_enabled=False,
    )
    retention_reason = "配置的来源根目录按安全策略保留，仅清理其中的空子目录"
    failure_reason = "目录分页读取失败（6 个）"
    credential = "AbCd1234testCredential9876"
    source_stats = {
        "first": {
            "empty_dirs_cleaned": 2,
            "empty_dir_cleanup_not_empty": 17,
            "empty_dir_cleanup_failed": 4 if cleanup_failed else 0,
            "empty_dir_cleanup_reasons": [f"{failure_reason} access_token={credential}"] if cleanup_failed else [],
        },
        "second": {
            "empty_dirs_cleaned": 1,
            "source_dir_cleaned": 1,
            "source_dir_cleanup_not_empty": 4,
            "source_dir_cleanup_failed": 2 if cleanup_failed else 0,
            "source_dir_cleanup_protected": 1,
            "empty_dir_cleanup_reasons": [retention_reason],
        },
    }

    def organize(_self, source_id, *_args, **_kwargs):
        return [], {
            **source_stats[source_id], "total": 2, "moved": 2, "failed": 0,
            "strm_changes": [{"rel_dir": source_id, "source_id": "archive"}],
        }

    scheduler = Mock()
    scheduler.trigger.return_value = {"ok": True, "queued": True}
    with (
        patch.object(organize_tasks, "Organizer", _OfflineOrganizer),
        patch.object(_OfflineOrganizer, "organize", organize),
        patch.object(organize_tasks, "resolve_organize_workers", return_value=1),
        patch.object(organize_tasks.threading, "Thread", _ImmediateThread),
        patch.object(manager, "_wake_download_tracker"),
        patch("app.modules.download_tracker.resume_relocated_staging", return_value=[]),
        patch("app.modules.organize.get", side_effect=lambda key, default="": {
            "GY_STRM_BASE_URL": "http://isolated.invalid", "STRM_ROOT": "/isolated-strm",
        }.get(key, default)),
        patch("app.modules.scheduler.get_scheduler", return_value=scheduler),
        patch("app.modules.telegram_notification_policy.notifications_enabled", return_value=True),
        patch("app.modules.telegram_notification_policy.notification_level", return_value="standard"),
        patch.object(center, "_dispatch_stop", threading.Event()),
        patch.object(center, "wake_telegram_notification_dispatcher"),
        patch.object(center, "send_event_result", return_value=TelegramSendResult(True, message_id=101)) as sender,
        patch.object(center, "edit_event_result", return_value=TelegramSendResult(True, message_id=101)) as editor,
    ):
        admitted = manager.start(
            [{"id": source_id, "name": source_id} for source_id in source_stats],
            rules, trigger_type="manual", chat_id="100",
            delivery_route={"chat_id": "100", "message_thread_id": 500},
        )
        assert admitted["ok"]
        task_id = admitted["task_id"]
        persisted = db.get_task_run(admitted["run_id"])
        assert persisted is not None
        result = json.loads(persisted["result"])
        expected_state = "partial" if cleanup_failed else "completed"
        assert result["status"] == expected_state
        assert result["stats"]["moved"] == 4
        assert result["stats"]["failed"] == 0
        assert result["stats"]["empty_dirs_cleaned"] == 3
        assert result["stats"]["source_dir_cleaned"] == 1

        initial = _outbox(task_id, "100")
        event = json.loads(initial["event_json"])
        fields = dict(event["fields"])
        assert fields["整理"] == "视频 4 · 入库 4"
        cleanup = "已清理 3 个 · 判为非空并保留 21 个"
        if cleanup_failed:
            cleanup += " · 清理失败 6 个"
        assert fields.get("空目录清理") == cleanup
        assert retention_reason in fields["目录清理说明"]
        assert (failure_reason in fields["目录清理说明"]) is cleanup_failed
        assert credential not in initial["event_json"]
        assert event["title"] == ("⚠️ 光鸭整理部分完成" if cleanup_failed else "✅ 光鸭整理完成")
        assert event["state"] == "queued"
        assert event["lifecycle"]["parent"]["state"] == expected_state
        assert initial["importance"] == ("error" if cleanup_failed else "result")

        assert _publish_foreground_linked_notification_threads(
            scheduler.trigger.call_args.kwargs, strm_status="同步完成", media_refresh="刷新完成",
        )
        updated = _outbox(task_id, "100")
        final = json.loads(updated["event_json"])
        assert updated["id"] == initial["id"]
        assert updated["revision"] == initial["revision"] + 1
        assert updated["message_id"] == initial["message_id"] == 101
        assert final["state"] == expected_state
        assert final["title"] == event["title"]
        assert dict(final["fields"]) == {**fields, "STRM": "同步完成", "媒体库": "刷新完成"}
        sender.assert_called_once()
        editor.assert_called_once()
        assert editor.call_args.kwargs["message_id"] == 101


def test_revision_conflict_rechecks_latest_run_before_retry(fenced_parent):
    lifecycle = fenced_parent
    assert update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh="第一批完成",
        strm_run_id=10,
    )
    publish = lifecycle.publish_notification_thread
    attempts = []

    def interleaved(thread_key, event, **kwargs):
        run_id = event.lifecycle["downstream"]["strm_run_id"]
        attempts.append(run_id)
        if run_id == 11:
            assert update_organize_lifecycle_downstream(
                "fenced-parent", chat_id="100", strm_status="完成", media_refresh="最新运行完成",
                strm_run_id=12,
            )
        return publish(thread_key, event, **kwargs)

    with patch.object(lifecycle, "publish_notification_thread", side_effect=interleaved):
        result = update_organize_lifecycle_downstream(
            "fenced-parent", chat_id="100", strm_status="完成", media_refresh="迟到失败",
            partial=True, error="迟到失败", strm_run_id=11,
        )
    assert result.status == "stale_run"
    assert attempts == [11, 12]
    row = _outbox("fenced-parent", "100")
    assert row["revision"] == 3
    event = json.loads(row["event_json"])
    assert dict(event["fields"])["媒体库"] == "最新运行完成"
    assert event["lifecycle"]["downstream"]["strm_run_id"] == 12


def test_ack_confirmation_rollup_and_refresh_recovery_keep_run_marker(fenced_parent):
    lifecycle = fenced_parent
    assert update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh="等待刷新交接",
        refresh_handoff={"paths": ["/isolated/refresh"], "allow_emby": True}, strm_run_id=20,
        partial=True, error="STRM 已完成，媒体库刷新等待后台重试",
    )
    assert update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh="等待刷新交接",
    )
    assert lifecycle.update_organize_lifecycle_confirmations(
        "fenced-parent", chat_id="100", baseline={"total": 2, "moved": 1, "confirm": 1},
        outcomes={"resolved_files": 1, "moved": 1, "groups": 1},
    )
    assert lifecycle.reconcile_organize_refresh_notifications() == 1
    event = json.loads(_outbox("fenced-parent", "100")["event_json"])
    assert event["lifecycle"]["downstream"]["strm_run_id"] == 20
    assert "refresh" not in event["lifecycle"]
    assert "等待后台重试" not in event["footer"]
    assert event["lifecycle"]["downstream"]["partial"] is False
    assert event["lifecycle"]["downstream"]["error"] == ""
    assert event["_delivery_route"] == {"chat_id": "100", "message_thread_id": 500}
    assert update_organize_lifecycle_downstream(
        "fenced-parent", chat_id="100", strm_status="完成", media_refresh="同运行终态",
        strm_run_id=20,
    )


@pytest.mark.parametrize("chat_id,thread_id,source_thread_id", [
    (100, 500, 500), (100, 500, None), (100, 500, 600),
    (100, None, 500), (100, None, None), (-100, None, None), (-100, 500, 500),
])
def test_task_result_delayed_confirmation_and_strm_keep_source_route(
    offline, chat_id, thread_id, source_thread_id,
):
    manager = organize_tasks.OrganizeTaskManager()
    rules = OrganizeRules(
        target_dir_id="archive", clean_empty=False, link_strm=True,
        notify_enabled=True, library_notify=True, media_info_enabled=False,
    )
    source = SimpleNamespace(
        chat=SimpleNamespace(id=chat_id, type="private" if chat_id > 0 else "supergroup"),
        message_id=42,
    )
    if source_thread_id is not None:
        source.message_thread_id = source_thread_id
    progress = Mock(source_message=source, message_thread_id=thread_id)
    progress.dismiss_source_message.return_value = True
    scheduler = Mock()
    scheduler.trigger.return_value = {"ok": True, "queued": True}
    next_id = 100

    def sent(_event, **_kwargs):
        nonlocal next_id
        next_id += 1
        return TelegramSendResult(True, message_id=next_id)

    with (
        patch.object(organize_tasks, "Organizer", _OfflineOrganizer),
        patch.object(organize_tasks.threading, "Thread", _ImmediateThread),
        patch.object(organize_tasks, "get_organize_manager", return_value=manager),
        patch.object(manager, "_wake_download_tracker"),
        patch("app.modules.download_tracker.resume_relocated_staging", return_value=[]),
        patch.object(OrganizeRules, "from_config", return_value=rules),
        patch("app.modules.organize.get", side_effect=lambda key, default="": {
            "GY_STRM_BASE_URL": "http://isolated.invalid", "STRM_ROOT": "/isolated-strm",
        }.get(key, default)),
        patch("app.modules.scheduler.get_scheduler", return_value=scheduler),
        patch("app.modules.organize_confirmations.wake_recognition_review_dispatcher"),
        patch("app.modules.telegram_notification_policy.notifications_enabled", return_value=True),
        patch("app.modules.telegram_notification_policy.notification_level", return_value="standard"),
        patch.object(center, "notification_target_chat_id", side_effect=lambda chat="": str(chat or chat_id)),
        patch.object(center, "_dispatch_stop", threading.Event()),
        patch.object(center, "wake_telegram_notification_dispatcher"),
        patch.object(center, "send_event_result", side_effect=sent) as sender,
        patch.object(center, "edit_event_result", return_value=TelegramSendResult(
            False, status_code=400, error="Bad Request: message to edit not found",
        )),
    ):
        state = handlers._run_guangya_organize_stage(
            chat_id, [{"id": "source", "name": "隔离来源"}], "archive", progress,
            notify_results=True, progress_title="光鸭整理",
        )
        assert state["status"] == "completed"
        row = _outbox(state["id"], str(chat_id))
        assert row is not None and row["status"] == "sent"
        expected_thread_id = thread_id or source_thread_id
        expected_route = {"chat_id": str(chat_id), "message_thread_id": expected_thread_id} if expected_thread_id else None
        assert json.loads(row["event_json"]).get("_delivery_route") == expected_route
        persisted = db.get_task_run(state["run_id"])
        assert persisted is not None
        result = json.loads(persisted["result"])
        assert result.get("delivery_route") == expected_route
        assert read_organize_result(result).get("delivery_route") == expected_route
        assert state["result"].get("delivery_route") == expected_route
        assert state["stats"].get("delivery_route") == expected_route
        assert sender.call_args_list[0].kwargs.get("message_thread_id") == expected_thread_id
        assert sender.call_args_list[0].kwargs["chat_id"] == str(chat_id)

        # 候选在初始整理之后才处理；真实 SQLite 确认行驱动父汇总更新。
        candidates = organize_confirmations_repo.list_organize_confirmations_for_task(state["id"], chat_id=str(chat_id))
        assert len(candidates) == 1
        baseline = json.loads(candidates[0]["payload_json"])["organize_rollup"]
        assert baseline["run_id"] == state["run_id"]
        assert "media_items" not in baseline
        previous_revision = row["revision"]
        previous_sends = sender.call_count
        skip_confirmation(candidates[0]["token"], chat_id=str(chat_id))
        row = _outbox(state["id"], str(chat_id))
        assert row["revision"] > previous_revision
        assert row["status"] == "sent"
        assert json.loads(row["event_json"]).get("_delivery_route") == expected_route
        assert sender.call_count > previous_sends
        assert sender.call_args.kwargs.get("message_thread_id") == expected_thread_id

        # 通过生产 STRM 联动更新入口重建通知；旧消息失效时强制重新发送，
        # 避免仅靠 editMessageText 的 message_id 掩盖路由已被丢弃。
        options = deepcopy(scheduler.trigger.call_args.kwargs)
        previous_revision = row["revision"]
        assert _publish_foreground_linked_notification_threads(
            options, strm_status="同步完成", media_refresh="刷新完成",
        )
        row = _outbox(state["id"], str(chat_id))
        assert row["revision"] > previous_revision
        assert row["status"] == "sent"
        assert json.loads(row["event_json"]).get("_delivery_route") == expected_route
        assert sender.call_args.kwargs.get("message_thread_id") == expected_thread_id
        assert sender.call_args.kwargs["chat_id"] == str(chat_id)


@pytest.mark.parametrize("thread_id,source_thread_id", [(500, None), (500, 600), (None, 500), (None, None)])
def test_handoff_prefers_normalized_progress_route(offline, thread_id, source_thread_id):
    source = SimpleNamespace(chat=SimpleNamespace(id=100))
    if source_thread_id is not None:
        source.message_thread_id = source_thread_id
    progress = Mock(source_message=source, message_thread_id=thread_id)
    manager = Mock()
    manager.start.return_value = {"ok": False, "error": "isolated admission stop"}
    with (
        patch.object(organize_tasks, "get_organize_manager", return_value=manager),
        patch.object(OrganizeRules, "from_config", return_value=OrganizeRules(target_dir_id="archive")),
    ):
        handlers._run_guangya_organize_stage(
            100, [{"id": "source", "name": "隔离来源"}], "archive", progress,
            notify_results=True, progress_title="光鸭整理",
        )
    expected = thread_id or source_thread_id
    route = manager.start.call_args.kwargs.get("delivery_route")
    assert route == ({"chat_id": "100", "message_thread_id": expected} if expected else None)


def test_failed_organize_persists_and_delivers_source_route(offline):
    manager = organize_tasks.OrganizeTaskManager()
    rules = OrganizeRules(target_dir_id="archive", clean_empty=False, link_strm=False)
    source = SimpleNamespace(chat=SimpleNamespace(id=100), message_thread_id=500)
    progress = Mock(source_message=source, message_thread_id=500)
    progress.dismiss_source_message.return_value = True
    with (
        patch.object(organize_tasks, "Organizer", _OfflineOrganizer),
        patch.object(_OfflineOrganizer, "failure", True),
        patch.object(organize_tasks.threading, "Thread", _ImmediateThread),
        patch.object(organize_tasks, "get_organize_manager", return_value=manager),
        patch.object(manager, "_wake_download_tracker"),
        patch.object(OrganizeRules, "from_config", return_value=rules),
        patch("app.modules.telegram_notification_policy.notifications_enabled", return_value=True),
        patch.object(center, "notification_target_chat_id", return_value="100"),
        patch.object(center, "_dispatch_stop", threading.Event()),
        patch.object(center, "wake_telegram_notification_dispatcher"),
        patch.object(center, "send_event_result", return_value=TelegramSendResult(True, message_id=101)) as sender,
    ):
        state = handlers._run_guangya_organize_stage(
            100, [{"id": "source", "name": "隔离来源"}], "archive", progress,
            notify_results=True, progress_title="光鸭整理",
        )
    assert state["status"] == "failed"
    expected = {"chat_id": "100", "message_thread_id": 500}
    persisted = db.get_task_run(state["run_id"])
    assert persisted is not None
    assert json.loads(persisted["result"]).get("delivery_route") == expected
    assert read_organize_result(json.loads(persisted["result"]))["delivery_route"] == expected
    assert state["result"]["delivery_route"] == expected
    assert sender.call_args.kwargs["message_thread_id"] == 500
    assert json.loads(_outbox(state["id"], "100")["event_json"])["_delivery_route"] == expected


@pytest.mark.parametrize("status", ["pending", "retry_wait", "outcome_unknown"])
def test_queued_parent_update_restores_route_from_sqlite(offline, status):
    dispatch_stop = threading.Event()
    if status == "pending":
        dispatch_stop.set()
    receipts = [TelegramSendResult(True, message_id=101)]
    if status != "pending":
        receipts.insert(0, TelegramSendResult(
            False, status_code=408 if status == "outcome_unknown" else 503,
            error="isolated transport interruption",
        ))
    route = {"chat_id": "100", "message_thread_id": 500}
    with (
        patch("app.modules.telegram_notification_policy.notifications_enabled", return_value=True),
        patch("app.modules.telegram_notification_policy.notification_level", return_value="standard"),
        patch.object(center, "notification_target_chat_id", return_value="100"),
        patch.object(center, "_dispatch_stop", dispatch_stop),
        patch.object(center, "wake_telegram_notification_dispatcher"),
        patch.object(center, "send_event_result", side_effect=receipts) as sender,
    ):
        published = publish_organize_lifecycle(
            "queued-task", {"total": 1, "moved": 1, "delivery_route": route},
            source_name="隔离来源", chat_id="100",
        )
        assert published.status == status
        dispatch_stop.set()
        # 更新入口没有 stats/route 参数，只能从持久 outbox 继承话题地址。
        updated = update_organize_lifecycle_downstream(
            "queued-task", chat_id="100", strm_status="同步完成", media_refresh="刷新完成",
        )
        assert updated.accepted
        row = get_notification(published.event_key)
        assert row is not None
        assert row["revision"] == 2
        assert json.loads(row["event_json"])["_delivery_route"] == route
        dispatch_stop.clear()
        delivered = center.drain_telegram_notifications(event_key=published.event_key)
        row = get_notification(published.event_key)
        assert row is not None
        if status == "outcome_unknown":
            assert not delivered
            assert row["status"] == "outcome_unknown"
            assert sender.call_count == 1  # 话题修复不得恢复未知首次发送的盲重试。
        else:
            assert delivered
            assert row["status"] == "sent"
            assert row["delivered_revision"] == row["revision"]
        assert all(call.kwargs == {"chat_id": "100", "message_thread_id": 500}
                   for call in sender.call_args_list)


@pytest.mark.parametrize("start_fails", [False, True])
def test_admission_persists_route_before_worker_or_start_failure(offline, start_fails):
    class PausedThread(_ImmediateThread):
        def start(self):
            if start_fails:
                raise RuntimeError("isolated worker start failure")

    manager = organize_tasks.OrganizeTaskManager()
    route = {"chat_id": "100", "message_thread_id": 500}
    try:
        with (
            patch.object(organize_tasks, "Organizer", _OfflineOrganizer),
            patch.object(organize_tasks.threading, "Thread", PausedThread),
        ):
            accepted = manager.start(
                [{"id": "source", "name": "隔离来源"}],
                OrganizeRules(target_dir_id="archive", clean_empty=False),
                trigger_type="telegram", chat_id="100", delivery_route=route,
            )
        state = manager.task_result(manager._task["id"])
        assert state is not None
        persisted = db.get_task_run(state["run_id"])
        assert persisted is not None
        assert bool(accepted["ok"]) is not start_fails
        assert persisted["status"] == ("failed" if start_fails else "running")
        assert json.loads(persisted["result"])["delivery_route"] == route
        assert read_organize_result(json.loads(persisted["result"]))["delivery_route"] == route
    finally:
        if not start_fails:
            manager._lock.release()  # 本测试不执行已持久化任务，只检查接纳边界。


@pytest.mark.parametrize("route", [
    {"chat_id": "200", "message_thread_id": 500},
    {"chat_id": "100", "message_thread_id": 0},
    {"chat_id": "100", "message_thread_id": True},
    {"chat_id": "100", "message_thread_id": 500, "unexpected": 1},
])
def test_invalid_route_is_rejected_before_cloud_or_task_write(offline, route):
    manager = organize_tasks.OrganizeTaskManager()
    with patch.object(organize_tasks, "Organizer") as organizer:
        result = manager.start(
            [{"id": "source", "name": "隔离来源"}], OrganizeRules(target_dir_id="archive"),
            trigger_type="telegram", chat_id="100", delivery_route=route,
        )
    assert not result["ok"]
    organizer.assert_not_called()
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0] == 0


class _OrganizeCommandBot(FakeTelegramBot):
    def __init__(self):
        super().__init__()
        self.edits = []
        self.answers = []
        self.messages = []
        self.deleted = []

    def answer_callback_query(self, *args, **kwargs):
        self.answers.append((args, kwargs))

    def edit_message_text(self, text, chat_id, message_id, **kwargs):
        self.edits.append((chat_id, message_id, text, kwargs))

    def send_message(self, chat_id, text, **kwargs):
        self.messages.append((chat_id, text, kwargs))
        return SimpleNamespace(message_id=43)

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


@pytest.fixture
def organize_command(offline, monkeypatch):
    class CommandThread(_ImmediateThread):
        def __init__(self, *, name, **kwargs):
            super().__init__(**kwargs)
            self.name = name

        def start(self):
            if not self.name.startswith("tg-progress-"):
                super().start()

    values = {"TG_CHAT_ID": "-100", "TG_AGENT_ALLOWED_USER_IDS": "9,10",
              "GY_ORGANIZE_TARGET_DIR": "archive"}

    def read_setting(key, default=""):
        return values.get(key, default)

    monkeypatch.setattr(handlers, "get", read_setting)
    monkeypatch.setattr("app.bot.agent_adapter.config.get", read_setting)
    monkeypatch.setattr(confirmations, "_store", confirmations.SQLiteTelegramWriteConfirmationStore())
    monkeypatch.setattr(handlers, "_task_lock", threading.Lock())
    monkeypatch.setattr(handlers.threading, "Thread", CommandThread)
    monkeypatch.setattr(handlers, "_configured_organize_sources", lambda: [
        {"id": "source", "name": "隔离来源"},
    ])
    monkeypatch.setattr(handlers, "_configured_local_organize_sources", lambda: [
        SimpleNamespace(id=1),
    ])
    manager = Mock()
    manager.task_status.return_value = {"status": "idle"}
    manager.task_result.return_value = {"status": "failed", "notification_sent": False}
    monkeypatch.setattr(organize_tasks, "get_organize_manager", lambda: manager)
    monkeypatch.setattr(OrganizeRules, "from_config", lambda target: OrganizeRules(target_dir_id=target))
    bot = _OrganizeCommandBot()
    handlers._register_commands(bot, fake_telebot_types())
    command = next(handler for filters, handler in bot.message_handlers
                   if filters.get("commands") == ["organize"])
    command(SimpleNamespace(text="/organize", chat=SimpleNamespace(id=-100),
                            from_user=SimpleNamespace(id=9), message_thread_id=500, message_id=41))
    assert bot.replies[0][2]["message_thread_id"] == 500
    buttons = {button.text: button.callback_data for button in bot.replies[0][2]["reply_markup"].buttons}

    def click(data, *, user_id=9, thread_id=500, chat_id=-100, message_id=42):
        call = SimpleNamespace(id="callback", data=data, from_user=SimpleNamespace(id=user_id),
                               message=SimpleNamespace(chat=SimpleNamespace(id=chat_id),
                                                       message_id=message_id, message_thread_id=thread_id))
        callback = next(handler for filters, handler in bot.callback_handlers if filters["func"](call))
        callback(call)

    return bot, manager, buttons, click, values


@pytest.mark.parametrize("failure", ["configuration", "busy", "returned", "exception", "missing_task"])
def test_command_admission_failure_edits_original_without_new_card(organize_command, failure):
    bot, manager, buttons, click, values = organize_command
    if failure == "configuration":
        values["GY_ORGANIZE_TARGET_DIR"] = "0"
    elif failure == "busy":
        manager.task_status.return_value = {"status": "running"}
    elif failure == "exception":
        manager.start.side_effect = RuntimeError("private admission detail")
    else:
        manager.start.return_value = {"ok": failure == "missing_task", "error": "目录不可用 <错误>"}

    click(buttons["光鸭云盘"])
    assert all(edit[:2] == (-100, 42) for edit in bot.edits)
    assert "正在创建整理任务" in bot.edits[0][2]
    assert "未启动" in bot.edits[-1][2]
    expected = {"configuration": "未配置整理源目录或目标目录", "busy": "已有整理或同步任务",
                "returned": "目录不可用 &lt;错误&gt;", "exception": "/status", "missing_task": "/status"}
    assert expected[failure] in bot.edits[-1][2]
    assert "private admission detail" not in bot.edits[-1][2]
    assert bot.edits[-1][3]["reply_markup"] is None
    assert len(bot.replies) == 1 and not bot.messages and not bot.deleted
    assert manager.start.call_count == int(failure not in {"configuration", "busy"})
    manager.task_result.assert_not_called()
    assert not handlers._task_lock.locked()


def _login_buttons(bot):
    return {button.text: button.callback_data for button in bot.edits[-1][3]["reply_markup"].buttons}


def test_login_check_only_probes_original_user_chat_topic_and_message(organize_command):
    bot, manager, buttons, click, _values = organize_command
    manager.start.return_value = {"ok": False, "error": GuangYaLoginRequired.public_message,
                                  "error_code": GuangYaLoginRequired.code}
    original = buttons["光鸭云盘"]
    click(original)
    assert GuangYaLoginRequired.public_message in bot.edits[-1][2]
    assert "在 Web 的光鸭云盘页面登录" in bot.edits[-1][2]
    checks = _login_buttons(bot)
    assert set(checks) == {"重新检查", "取消"}
    assert manager.start.call_args.kwargs["delivery_route"] == {"chat_id": "-100", "message_thread_id": 500}

    with patch("app.clients.guangya.GuangYaClient") as client:
        check = client.return_value.probe_connection
        edit_count = len(bot.edits)
        click(original)
        for identity in ({"user_id": 10}, {"thread_id": 600}, {"chat_id": -101}):
            click(checks["重新检查"], **identity)
        check.assert_not_called()
        assert len(bot.edits) == edit_count

        check.side_effect = [False, GuangYaLoginRequired("private token"), RuntimeError("private URL"), True]
        for hint in (GuangYaLoginRequired.public_message, GuangYaLoginRequired.public_message, "暂时无法核实", "重新发送 /organize"):
            retry = _login_buttons(bot)["重新检查"]
            click(retry)
            assert hint in bot.edits[-1][2]
            assert "private" not in bot.edits[-1][2]
        assert check.call_count == 4
        assert client.return_value.close.call_count == 4
        edit_count = len(bot.edits)
        click(retry)
        assert check.call_count == 4 and len(bot.edits) == edit_count

    assert bot.edits[-1][3]["reply_markup"] is None
    assert all(edit[:2] == (-100, 42) for edit in bot.edits)
    assert len(bot.replies) == 1 and not bot.messages and not bot.deleted
    manager.start.assert_called_once()
    manager.task_result.assert_not_called()


class _MissingConfirmationMessage(RuntimeError):
    result_json = {"error_code": 400, "description": "Bad Request: message to edit not found"}


@pytest.mark.parametrize("edit_error, expected_sends", [
    (_MissingConfirmationMessage(), 1), (requests.ReadTimeout(), 0),
])
def test_failure_card_falls_back_in_source_topic_only_if_edit_is_rejected(organize_command, edit_error, expected_sends):
    bot, manager, buttons, click, _values = organize_command
    manager.start.return_value = {"ok": False, "error": "目录不可用"}
    original_edit = bot.edit_message_text

    def edit(text, *args, **kwargs):
        if "未启动" in text:
            raise edit_error
        original_edit(text, *args, **kwargs)

    with patch.object(bot, "edit_message_text", side_effect=edit):
        click(buttons["光鸭云盘"])
    assert len(bot.messages) == expected_sends
    if expected_sends:
        chat_id, text, kwargs = bot.messages[0]
        assert chat_id == -100 and kwargs["message_thread_id"] == 500
        assert "目录不可用" in text
        assert "reply_to_message_id" not in kwargs


def test_background_login_check_keeps_new_ordinary_confirmation(organize_command):
    bot, manager, buttons, click, _values = organize_command
    manager.start.return_value = {"ok": False, "error": GuangYaLoginRequired.public_message,
                                  "error_code": GuangYaLoginRequired.code}
    click(buttons["光鸭云盘"])
    workers = []

    class PendingProbe(_ImmediateThread):
        def start(self):
            workers.append(self)

    with (patch.object(handlers.threading, "Thread", PendingProbe),
          patch("app.clients.guangya.GuangYaClient") as client):
        client.return_value.probe_connection.return_value = False
        click(_login_buttons(bot)["重新检查"])
        assert "正在检查光鸭连接" in bot.edits[-1][2]
        client.assert_not_called()
        store = confirmations.get_telegram_write_confirmation_store()
        identity = {"chat_id": -100, "user_id": 9, "message_thread_id": 500}
        new_action, _ = store.create_pair(operation="download_request", value={"request_id": 22}, **identity)
        assert len(workers) == 1
        workers[0].target(*workers[0].args)
        client.return_value.probe_connection.assert_called_once_with()
        assert _login_buttons(bot)["重新检查"]
        assert store.claim(new_action, **identity)["value"] == {"request_id": 22}
    manager.start.assert_called_once()


@pytest.mark.parametrize("cloud_accepted", [True, False])
def test_all_command_keeps_both_stages_with_distinct_receipts(organize_command, cloud_accepted):
    bot, manager, buttons, click, _values = organize_command
    if cloud_accepted:
        manager.start.return_value = {"ok": True, "run_id": 8, "task_id": "task-8"}
        manager.task_result.return_value = {"status": "completed", "stats": {"moved": 2}}
    else:
        manager.start.return_value = {"ok": False, "error": GuangYaLoginRequired.public_message,
                                      "error_code": GuangYaLoginRequired.code}

    scheduler = Mock()
    scheduler.status.return_value = {"running": True}

    def scan(**_kwargs):
        manager.start.assert_called_once()
        if cloud_accepted:
            assert bot.deleted == [(-100, 42)]
            manager.task_result.assert_called_once_with("task-8")
        else:
            assert "本地下载阶段将继续" in bot.edits[-1][2]
            assert _login_buttons(bot)["重新检查"]
        return {"scan_status": "completed", "task_ids": []}

    scheduler.enqueue_manual_scan_candidates.side_effect = scan
    with patch("app.modules.local_media_scheduler.get_local_media_scheduler", return_value=scheduler):
        # 已经发出的无范围前缀 tgc 卡也能进入真实 dispatcher。
        click("tgc:" + buttons["全部整理"].rsplit(":", 1)[-1])

    scheduler.enqueue_manual_scan_candidates.assert_called_once_with(silent=True, capture_results=True)
    assert len(bot.messages) == 1
    assert bot.messages[0][2]["message_thread_id"] == 500
    if cloud_accepted:
        assert "阶段 1/2" in bot.messages[0][1]
        assert any("阶段 2/2" in edit[2] for edit in bot.edits)
        assert "全部整理完成" in bot.edits[-1][2]
    else:
        assert "阶段 2/2" in bot.messages[0][1]
        assert "本地" in bot.edits[-1][2]
        assert GuangYaLoginRequired.public_message not in bot.edits[-1][2]
        assert not bot.deleted
        manager.task_result.assert_not_called()
    assert not handlers._task_lock.locked()


@pytest.mark.parametrize("wrong_message", [False, True])
def test_cancelling_login_check_does_not_probe_or_edit_a_different_message(organize_command, wrong_message):
    bot, manager, buttons, click, _values = organize_command
    manager.start.return_value = {"ok": False, "error": GuangYaLoginRequired.public_message,
                                  "error_code": GuangYaLoginRequired.code}
    click(buttons["光鸭云盘"])
    checks = _login_buttons(bot)
    with patch("app.clients.guangya.GuangYaClient") as client:
        edit_count = len(bot.edits)
        click(checks["取消"], message_id=46 if wrong_message else 42)
        click(checks["重新检查"])
        client.assert_not_called()
    if wrong_message:
        assert len(bot.edits) == edit_count
    else:
        assert "已取消光鸭登录检查" in bot.edits[-1][2]
        assert bot.edits[-1][3]["reply_markup"] is None
    manager.start.assert_called_once()
