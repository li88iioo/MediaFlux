"""Telegram 整理候选按钮、持久化与幂等契约。"""
from __future__ import annotations

import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

import requests
from telebot import TeleBot

from app import database as db
from app.repositories import organize_confirmations as organize_confirmations_repo
from app.repositories import download_requests as download_requests_repo
from app.repositories import local_media as local_media_repo
from app import notifier
from app.clients.guangya import GuangYaClient, GuangYaFile
from app.modules import organize_confirmations as confirmation_module
from app.modules import telegram_notification_center as notification_center
from app.modules.directory_scrape_errors import DirectoryScrapeConflictError
from app.modules.organize import OrganizePlan, Organizer, OrganizeRules
from app.modules.organize_confirmations import (
    _confirmation_result_event,
    _confirmation_strm_debounce_seconds,
    _dispatch_next_queued_confirmation,
    _local_confirmation_result_event,
    cancel_confirmation,
    confirmation_event,
    create_confirmation_actions,
    create_local_media_confirmation_actions,
    semantic_candidate_category,
    skip_confirmation,
    start_confirmation,
    stop_confirmation_dispatcher,
    wake_confirmation_dispatcher,
)
from app.modules.scraper import Candidate, MatchResult, TMDBScraper
from app.modules.telegram_notification_center import (
    NotificationPublishResult,
    notification_thread_event_key,
)
from app.modules.telegram_notification_policy import NotificationTopic
from app.notifier import TelegramSendResult
from app.repositories.telegram_notifications import get_notification
from tests.support import FakeJsonResponse, IsolatedDatabaseTestCase


class _PositionScraper:
    @staticmethod
    def parse_source_position(_name, _path=""):
        return 2, 4


class ConfirmationTerminalNotificationTests(unittest.TestCase):
    def test_guangya_warning_is_not_reported_as_full_success(self):
        event = _confirmation_result_event(
            {"directory": "/待确认"},
            {"title": "测试剧集", "year": "2026"},
            {
                "moved": 1, "metadata_moved": 0, "skipped": 0, "failed": 0,
                "warnings": ["媒体库刷新失败"],
                "strm": {"ok": True},
            },
        )

        self.assertIn("部分完成", str(event.title))
        self.assertIn(("STRM 状态", "已排队 ⏳"), event.fields)
        rendered = notifier.render_event(event)
        self.assertIn("- <b>🎬 目标媒体：</b> 测试剧集", rendered)
        self.assertIn("- <b>📁 源文件目录：</b> /待确认", rendered)
        self.assertIn("待确认\n\n- <b>📊 执行结果：</b>", rendered)

    def test_guangya_unresolved_files_are_not_reported_as_success(self):
        event = _confirmation_result_event(
            {"directory": "/待确认"},
            {"title": "测试剧集", "year": "2026"},
            {
                "moved": 0, "metadata_moved": 0, "skipped": 0, "failed": 0,
                "need_confirm": 2,
            },
        )

        self.assertIn("部分完成", str(event.title))
        self.assertIn((
            "执行结果",
            "已移动 0 · 元数据 0 · 跳过 0 · 失败 0 · 待确认 2",
        ), event.fields)

    def test_local_refresh_failure_is_not_reported_as_full_success(self):
        event = _local_confirmation_result_event(
            {"source_name": "本地来源"},
            {"title": "测试电影", "year": "2026"},
            {
                "moved": ["file.mkv"], "deleted_junk": [], "warnings": [],
                "media_refresh_status": "failed",
            },
        )

        self.assertIn("部分完成", str(event.title))
        self.assertIn(("媒体库刷新", "刷新失败 ❌"), event.fields)


class ConfirmationPostActionDebounceTests(unittest.TestCase):
    def test_batch_confirmations_default_to_long_merge_window(self):
        payload = {
            "organize_rollup": {"version": 1, "actionable_groups": 13},
        }
        with patch("app.modules.organize_confirmations.get", return_value=""):
            self.assertEqual(_confirmation_strm_debounce_seconds(payload), 30)

    def test_single_confirmation_keeps_short_window_and_override_wins(self):
        with patch("app.modules.organize_confirmations.get", return_value=""):
            self.assertEqual(_confirmation_strm_debounce_seconds({}), 8)
        with patch("app.modules.organize_confirmations.get", return_value="4"):
            self.assertEqual(
                _confirmation_strm_debounce_seconds({
                    "organize_rollup": {"actionable_groups": 13},
                }),
                4,
            )


class ConfirmationGroupingTests(unittest.TestCase):
    def test_pending_episode_files_are_grouped_and_candidates_deduplicated(self):
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=cast(TMDBScraper, _PositionScraper()))
        candidate = Candidate(
            tmdb_id="105556", title="不要欺负我，长瀞同学", year="2021",
            score=0.88, media_type="tv", metadata={"genre_ids": [16]},
        )
        plans = []
        for index in (4, 5):
            match = MatchResult(
                tmdb_id="105556", title="不要欺负我，长瀞同学", year="2021",
                media_type="tv", confidence=0.88, candidates=[candidate],
                need_confirm=True, error="需要人工确认",
            )
            plans.append(OrganizePlan(
                file_id=f"file-{index}", original_name=f"Nagatoro - {index:02d}.mp4",
                original_path="长瀞同学 2nd Attack", original_parent_id="parent",
                size=100 + index, etag=f"etag-{index}", match=match,
                action="skip",
            ))

        groups = organizer._build_confirmation_groups(
            plans, {}, source_dir_id="source", source_name="下载"
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]["files"]), 2)
        self.assertEqual(groups[0]["files"][0]["season"], 2)
        self.assertEqual(groups[0]["files"][0]["episode"], 4)
        self.assertEqual(len(groups[0]["candidates"]), 1)
        self.assertEqual(groups[0]["candidates"][0]["support"], 2)
        self.assertEqual(groups[0]["candidates"][0]["tmdb_id"], "105556")
        self.assertEqual(groups[0]["candidates"][0]["genre_ids"], [16])


    def test_metatube_candidates_are_grouped_with_provider_identity(self):
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=cast(TMDBScraper, _PositionScraper()))
        candidate = Candidate(
            tmdb_id="", title="SSIS-001 测试标题", year="2024", score=1.0,
            media_type="movie", provider="metatube",
            external_id="javbus:ssis001", metadata={"number": "SSIS-001"},
        )
        match = MatchResult(
            title=candidate.title, year="2024", media_type="movie",
            confidence=1.0, candidates=[candidate], need_confirm=True,
            error="同一番号命中多个元数据来源，请人工选择",
            provider="metatube", external_id="javbus:ssis001",
        )
        plan = OrganizePlan(
            file_id="adult-1", original_name="SSIS-001.mp4",
            original_path="SSIS-001", original_parent_id="adult-parent",
            size=100, etag="adult-etag", match=match, action="skip",
        )
        rules = OrganizeRules(
            nsfw_enabled=True, nsfw_exclusive=True,
            nsfw_metatube_endpoint="https://meta.example",
            nsfw_metatube_token="server-secret",
        )

        groups = organizer._build_confirmation_groups(
            [plan], {}, source_dir_id="adult-source", source_name="NSFW", rules=rules,
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["candidates"][0]["provider"], "metatube")
        self.assertEqual(groups[0]["candidates"][0]["external_id"], "javbus:ssis001")
        self.assertTrue(groups[0]["rules"]["nsfw_exclusive"])
        self.assertIsNone(groups[0]["files"][0]["episode"])
        self.assertIsNone(groups[0]["files"][0]["season"])
        self.assertEqual(Organizer._confirmation_scope_summary(groups[0]), "共 1 个视频")
        self.assertNotIn("nsfw_metatube_token", groups[0]["rules"])
        self.assertNotIn("server-secret", json.dumps(groups[0]["rules"]))

    def test_historical_adult_confirmation_does_not_display_catalog_number_as_episode(self):
        group = {
            "candidates": [{"provider": "metatube", "external_id": "JavBus:BTHA-061"}],
            "files": [{"season": None, "episode": 61}, {"season": None, "episode": 61}],
        }
        self.assertEqual(Organizer._confirmation_scope_summary(group), "共 2 个视频")

    def test_no_metadata_group_is_retained_for_terminal_skip(self):
        organizer = Organizer(client=cast(GuangYaClient, SimpleNamespace()), scraper=cast(TMDBScraper, _PositionScraper()))
        match = MatchResult(
            media_type="movie", need_confirm=True, status="no_match",
            provider="metatube", matched_by="metatube_only",
            error="成人专用来源未找到完全一致的元数据",
        )
        plan = OrganizePlan(
            file_id="adult-2", original_name="UNKNOWN-001.mp4",
            original_path="UNKNOWN-001", original_parent_id="adult-parent",
            size=100, etag="adult-etag", match=match, action="skip",
        )

        groups = organizer._build_confirmation_groups(
            [plan], {}, source_dir_id="adult-source", source_name="NSFW",
        )

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["candidates"], [])
        validated, actionable = Organizer._validated_task_confirmation_groups({
            "confirmation_groups": groups,
        })
        self.assertEqual(len(validated), 1)
        self.assertEqual(actionable, 1)


class CandidateSemanticCategoryTests(unittest.TestCase):
    def test_tmdb_type_and_genres_render_user_facing_categories(self):
        cases = (
            ({"media_type": "tv", "genre_ids": [16]}, "剧集 · 动漫"),
            ({"media_type": "tv", "genre_ids": [99]}, "剧集 · 纪录片"),
            ({"media_type": "tv", "genre_ids": [10764]}, "剧集 · 综艺"),
            ({"media_type": "movie", "genre_ids": [16]}, "电影 · 动画"),
            ({"media_type": "movie", "genre_ids": [99]}, "电影 · 纪录片"),
            ({"media_type": "tv", "genre_ids": []}, "剧集"),
            ({"media_type": "movie", "genre_ids": []}, "电影"),
            ({"provider": "metatube", "media_type": "movie"}, "成人内容"),
        )
        for candidate, expected in cases:
            with self.subTest(candidate=candidate):
                self.assertEqual(semantic_candidate_category(candidate), expected)


class NsfwConfirmationFallbackTests(unittest.TestCase):
    def test_clean_title_candidate_resolves_without_metatube_request(self):
        rules = OrganizeRules(
            nsfw_enabled=True, nsfw_exclusive=True, nsfw_strip_domains="hhd800.com",
        )
        payload = {
            "directory": "ATID-675",
            "files": [{"name": "hhd800.com@ATID-675.mp4"}],
        }
        candidate = {
            "provider": "clean_title", "external_id": "ATID-675",
            "media_type": "movie", "title": "客户端篡改标题",
        }

        _scraper, match, detail, provider = (
            confirmation_module._resolve_guangya_confirmation_candidate(
                payload, candidate, rules,
            )
        )

        self.assertEqual(provider, "clean_title")
        self.assertEqual(match.external_id, "ATID-675")
        self.assertEqual(match.title, "ATID-675")
        self.assertTrue(match.locked)
        self.assertEqual(detail["number"], "ATID-675")

    def test_clean_title_candidate_rejects_mismatched_number(self):
        with self.assertRaisesRegex(ValueError, "候选番号与待确认文件不一致"):
            confirmation_module._resolve_guangya_confirmation_candidate(
                {"directory": "ATID-675", "files": [{"name": "ATID-675.mp4"}]},
                {
                    "provider": "clean_title", "external_id": "ABP-123",
                    "media_type": "movie", "title": "ABP-123",
                },
                OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True),
            )

    def test_ambiguous_multipart_confirmation_uses_natural_sequence(self):
        payload = {"multipart_strategy": "sequence", "directory": "FJIN-140"}
        files = [
            {"name": "FJIN-140-B.mp4"},
            {"name": "FJIN-140-A.mp4"},
        ]
        overrides = confirmation_module._confirmed_multipart_overrides(payload, files)
        self.assertEqual(overrides["FJIN-140-A.mp4"], 1)
        self.assertEqual(overrides["FJIN-140-B.mp4"], 2)

    def test_clean_title_button_is_explicit_action(self):
        label = confirmation_module._safe_label({
            "provider": "clean_title", "external_id": "ATID-675",
            "media_type": "movie", "title": "ATID-675",
        }, 0)
        self.assertEqual(label, "清洗标题后入库 · ATID-675")
        self.assertEqual(semantic_candidate_category({
            "provider": "clean_title", "external_id": "ATID-675",
            "media_type": "movie",
        }), "成人内容")


class ConfirmationPersistenceTests(IsolatedDatabaseTestCase):
    def setUp(self):
        self._notification_dispatcher_was_stopped = (
            notification_center._dispatch_stop.is_set()
        )
        notification_center._dispatch_stop.clear()
        stop_confirmation_dispatcher()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_confirmations")

    def tearDown(self):
        stop_confirmation_dispatcher()
        if self._notification_dispatcher_was_stopped:
            notification_center._dispatch_stop.set()
        else:
            notification_center._dispatch_stop.clear()

    @staticmethod
    def _group() -> dict[str, Any]:
        return {
            "source_dir_id": "source",
            "source_name": "下载",
            "directory": "长瀞同学 2nd Attack",
            "source_parent_id": "parent",
            "identity": "不要欺负我，长瀞同学",
            "reason": "需要人工确认",
            "files": [{
                "file_id": "file-4", "name": "Nagatoro - 04.mp4",
                "parent_id": "parent", "size": 104, "etag": "etag-4",
                "season": 2, "episode": 4,
            }],
            "companions": [],
            "candidates": [{
                "tmdb_id": "105556", "media_type": "tv",
                "title": "不要欺负我，长瀞同学", "year": "2021",
                "score": 0.88, "support": 1, "genre_ids": [16],
            }],
        }

    def _capture_confirmation_worker(
        self, *, group: dict | None = None, selected_index: int = 0,
    ):
        actions = create_confirmation_actions(
            group or self._group(),
            OrganizeRules(),
            source_name="下载",
            chat_id="100",
        )
        token = actions[selected_index].callback_data.split(":")[1]
        callbacks = []
        manager = SimpleNamespace(
            start_operation=lambda _name, _reference, callback: (
                callbacks.append(callback) or {"ok": True, "task_id": "task-1"}
            )
        )
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ):
            start_confirmation(token, selected_index, chat_id="100")
        self.assertEqual(len(callbacks), 1)
        return token, callbacks[0]

    def test_actions_use_opaque_token_and_persist_private_payload(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        self.assertEqual(len(actions), 2)
        self.assertIn("不要欺负我", str(actions[0].label))
        self.assertIn("TMDB 105556", str(actions[0].label))
        self.assertRegex(actions[0].callback_data, r"^orgc:[A-Za-z0-9_-]+:0$")
        self.assertNotIn("105556", actions[0].callback_data)
        token = actions[0].callback_data.split(":")[1]
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "pending")
        payload = json.loads(row["payload_json"])
        self.assertEqual(payload["files"][0]["file_id"], "file-4")
        self.assertEqual(payload["candidates"][0]["genre_ids"], [16])

    def test_confirmation_persists_parent_rollup_without_changing_fingerprint(self):
        group = self._group()
        group.update({
            "organize_task_id": "organize-parent-1",
            "organize_rollup": {
                "version": 1, "total": 1, "moved": 0, "metadata": 0,
                "confirm": 1, "skipped": 0, "failed": 0,
                "actionable_files": 1, "actionable_groups": 1,
                "stopped": False, "scan_incomplete": False,
            },
        })
        first_actions = create_confirmation_actions(
            group, OrganizeRules(), source_name="下载", chat_id="100",
        )
        first_token = first_actions[0].callback_data.split(":")[1]
        first = organize_confirmations_repo.get_organize_confirmation(first_token)
        assert first is not None
        first_payload = json.loads(first["payload_json"])

        group["organize_task_id"] = "organize-parent-2"
        group["organize_rollup"]["total"] = 2
        second_actions = create_confirmation_actions(
            group, OrganizeRules(), source_name="下载", chat_id="100",
        )
        second_token = second_actions[0].callback_data.split(":")[1]
        second = organize_confirmations_repo.get_organize_confirmation(second_token)

        self.assertEqual(first["organize_task_id"], "organize-parent-1")
        self.assertEqual(first_payload["organize_rollup"]["actionable_groups"], 1)
        get_organize_confirmation_result = organize_confirmations_repo.get_organize_confirmation(first_token)
        assert get_organize_confirmation_result is not None
        self.assertEqual(get_organize_confirmation_result["status"], "expired")
        get_organize_confirmation_result_2 = organize_confirmations_repo.get_organize_confirmation(first_token)
        assert get_organize_confirmation_result_2 is not None
        self.assertEqual(
            json.loads(get_organize_confirmation_result_2["result_json"])[
                "resolution"
            ],
            "superseded",
        )
        assert second is not None
        self.assertEqual(second["organize_task_id"], "organize-parent-2")
        self.assertEqual(second["status"], "pending")

    def test_pending_expiry_closes_card_and_rolls_up_parent_once(self):
        group = self._group()
        group.update({
            "organize_task_id": "organize-expiry",
            "organize_rollup": {
                "version": 1, "total": 1, "moved": 0, "metadata": 0,
                "confirm": 1, "skipped": 0, "failed": 0,
                "actionable_files": 1, "actionable_groups": 1,
                "stopped": False, "scan_incomplete": False,
            },
        })
        actions = create_confirmation_actions(
            group, OrganizeRules(), source_name="下载", chat_id="100",
        )
        token = actions[0].callback_data.split(":")[1]
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET expires_at=? WHERE token=?",
                (
                    (datetime.now(timezone.utc).astimezone() - timedelta(minutes=1)).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    token,
                ),
            )

        expired_events = []
        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            side_effect=lambda event, **_kwargs: expired_events.append(event) or True,
        ), patch(
            "app.modules.telegram_organize_lifecycle."
            "update_organize_lifecycle_confirmations",
            return_value=NotificationPublishResult(
                True, delivered=True, status="sent"
            ),
        ) as update_parent:
            expired = confirmation_module._expire_due_pending_confirmations()

        row = organize_confirmations_repo.get_organize_confirmation(token)
        self.assertEqual(expired, 1)
        assert row is not None
        self.assertEqual(row["status"], "expired")
        self.assertEqual(row["rollup_applied"], 1)
        self.assertEqual(expired_events[-1].title, "⌛ 人工确认已过期")
        self.assertEqual(expired_events[-1].actions, ())
        update_parent.assert_called_once()
        outcomes = update_parent.call_args.kwargs["outcomes"]
        self.assertEqual(outcomes["resolved_files"], 1)
        self.assertEqual(outcomes["expired"], 1)

    def test_rollup_counts_legacy_completed_unresolved_files_as_failed(self):
        group = self._group()
        group.update({
            "organize_task_id": "organize-legacy-unresolved",
            "organize_rollup": {
                "version": 1, "total": 1, "moved": 0, "metadata": 0,
                "confirm": 1, "skipped": 0, "failed": 0,
                "actionable_files": 1, "actionable_groups": 1,
                "stopped": False, "scan_incomplete": False,
            },
        })
        actions = create_confirmation_actions(
            group, OrganizeRules(), source_name="下载", chat_id="100",
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.update_organize_confirmation(
            token,
            status="completed",
            completed_at=db.now(),
            result_json=json.dumps({
                "moved": 0, "metadata_moved": 0, "skipped": 0,
                "failed": 0, "need_confirm": 1,
            }),
        )

        rollup = confirmation_module._confirmation_rollup([
            organize_confirmations_repo.get_organize_confirmation(token),
        ])

        assert (rollup) is not None
        _baseline, outcomes = rollup
        self.assertEqual(outcomes["resolved_files"], 1)
        self.assertEqual(outcomes["failed"], 1)

    def test_queued_choice_survives_candidate_ttl(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.claim_organize_confirmation(token, chat_id="100", selected_index=0)
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET expires_at=? WHERE token=?",
                (
                    (datetime.now(timezone.utc).astimezone() - timedelta(minutes=1)).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    token,
                ),
            )

        queued = organize_confirmations_repo.get_next_queued_organize_confirmation()
        claimed = organize_confirmations_repo.claim_queued_organize_confirmation(token)

        assert queued is not None
        self.assertEqual(queued["token"], token)
        assert (claimed) is not None
        self.assertEqual(claimed["status"], "running")

    def test_metatube_action_uses_provider_identity_and_source_rules(self):
        group = self._group()
        group["source_dir_id"] = "adult-source"
        group["directory"] = "SSIS-001"
        group["files"][0].update({"name": "SSIS-001.mp4", "parent_id": "parent"})
        group["candidates"] = [{
            "provider": "metatube", "external_id": "javbus:ssis001",
            "tmdb_id": "", "media_type": "movie",
            "title": "SSIS-001 测试标题", "year": "2024",
            "score": 1.0, "support": 1,
        }]
        group["rules"] = {
            **OrganizeRules().__dict__,
            "nsfw_enabled": True,
            "nsfw_exclusive": True,
            "nsfw_source_ids": "adult-source",
            "nsfw_metatube_endpoint": "https://meta.example",
            "nsfw_metatube_token": "embedded-secret",
        }

        actions = create_confirmation_actions(
            group, OrganizeRules(nsfw_metatube_token="server-secret"),
            source_name="NSFW", chat_id="100",
        )

        self.assertEqual(len(actions), 2)
        self.assertIn("MetaTube javbus:ssis001", str(actions[0].label))
        self.assertTrue(actions[-1].callback_data.endswith(":skip"))
        token = actions[0].callback_data.split(":")[1]
        get_organize_confirmation_result_3 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_3 is not None
        payload = json.loads(get_organize_confirmation_result_3["payload_json"])
        self.assertEqual(payload["candidates"][0]["provider"], "metatube")
        self.assertTrue(payload["rules"]["nsfw_exclusive"])
        self.assertNotIn("nsfw_metatube_token", payload["rules"])
        self.assertNotIn("server-secret", json.dumps(payload))
        self.assertNotIn("embedded-secret", json.dumps(payload))

    def test_no_metadata_card_offers_skip_and_settles_manual_log(self):
        log_id = db.add_organize_log(
            "guangya", "UNKNOWN-001", "", "adult-2", "manual", "",
            source_dir_id="source",
            original_parent_id="parent", original_name="UNKNOWN-001.mp4",
            current_parent_id="parent", current_name="UNKNOWN-001.mp4",
            media_type="movie", title="UNKNOWN-001",
            error="没有可用元数据", legacy_incomplete=False,
        )
        group = self._group()
        group.update({
            "directory": "UNKNOWN-001", "identity": "UNKNOWN-001",
            "source_parent_id": "parent", "candidates": [],
            "files": [{
                "file_id": "adult-2", "name": "UNKNOWN-001.mp4",
                "parent_id": "parent", "size": 100, "etag": "adult-etag",
            }],
        })
        with patch("app.agent.feature_gate.recognition_review_enabled", return_value=True):
            pending = confirmation_event(
                "待确认", {"媒体": group["identity"]}, group,
                OrganizeRules(nsfw_enabled=True, nsfw_exclusive=True), source_name="NSFW", chat_id="100",
            )
        self.assertIn("纠正识别", str(pending.footer))
        self.assertNotIn("Agent 只读复核", str(pending.footer))
        actions = pending.actions
        self.assertEqual(len(actions), 1)
        self.assertEqual(str(actions[0].label), "跳过此组")
        self.assertTrue(actions[0].callback_data.endswith(":skip"))
        token = actions[0].callback_data.split(":")[1]
        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as publish:
            result = skip_confirmation(token, chat_id="100", message_id=77)
        publish.assert_called_once()
        self.assertEqual(publish.call_args.kwargs["message_id"], 77)
        event = publish.call_args.args[0]
        rendered = notifier.render_event(event)
        self.assertEqual(event.title, "⏭️ 跳过待确认项")
        self.assertIn("- <b>🎬 目标媒体：</b> UNKNOWN-001", rendered)
        self.assertIn("- <b>📁 所在目录：</b> UNKNOWN-001", rendered)
        self.assertIn("UNKNOWN-001\n\n- <b>📄 涉及文件：</b> 1 个视频", rendered)
        self.assertIn("- <b>📌 处理状态：</b> 文件保持原位", rendered)
        self.assertIn("- <b>💡 附带说明：</b> 以后重新执行整理时仍会再次尝试识别。", rendered)

        self.assertTrue(result["skipped"])
        get_organize_confirmation_result_4 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_4 is not None
        self.assertEqual(get_organize_confirmation_result_4["status"], "cancelled")
        log = db.get_organize_log(log_id)
        assert log is not None
        self.assertEqual(log["status"], "skipped")
        self.assertEqual(log["error"], "用户选择跳过：暂无可用元数据")

    def test_callback_message_binding_is_persisted_and_chat_scoped(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="-100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.bind_organize_confirmation_message(
            token, chat_id="-100", message_id=77
        )
        get_organize_confirmation_result_5 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_5 is not None
        payload = json.loads(get_organize_confirmation_result_5["payload_json"])
        self.assertEqual(payload["_telegram_message_id"], 77)
        with self.assertRaisesRegex(ValueError, "不存在或已失效"):
            organize_confirmations_repo.bind_organize_confirmation_message(
                token, chat_id="100", message_id=78
            )

    def test_candidate_click_is_atomic_and_same_selection_replays_task(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        manager = SimpleNamespace(start_operation=lambda *args, **kwargs: {
            "ok": True, "task_id": "task-1"
        })
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ):
            result = start_confirmation(token, 0, chat_id="100")
            replay = start_confirmation(token, 0, chat_id="100")
        self.assertRegex(result["task_id"], r"^queue-\d{6}$")
        self.assertEqual(replay["task_id"], result["task_id"])
        self.assertTrue(replay["replayed"])
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "running")
        self.assertEqual(row["selected_index"], 0)

    def test_concurrent_same_candidate_clicks_are_idempotent(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        manager = SimpleNamespace(start_operation=lambda *args, **kwargs: {
            "ok": True, "task_id": "task-1"
        })
        original_claim = organize_confirmations_repo.claim_organize_confirmation
        barrier = threading.Barrier(2)

        def synchronized_claim(*args, **kwargs):
            barrier.wait(timeout=2)
            return original_claim(*args, **kwargs)

        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.repositories.organize_confirmations.claim_organize_confirmation",
            side_effect=synchronized_claim,
        ), ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(start_confirmation, token, 0, chat_id="100")
                for _ in range(2)
            ]
            results = [future.result(timeout=3) for future in futures]

        self.assertEqual({result["task_id"] for result in results}, {
            results[0]["task_id"]
        })
        self.assertEqual(sum(bool(result.get("replayed")) for result in results), 1)
        get_organize_confirmation_result_6 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_6 is not None
        self.assertEqual(get_organize_confirmation_result_6["status"], "running")

    def test_different_candidate_cannot_replace_already_selected_choice(self):
        group = self._group()
        group["candidates"].append({
            "tmdb_id": "200", "media_type": "tv",
            "title": "其他候选", "year": "2022",
            "score": 0.55, "support": 1,
        })
        actions = create_confirmation_actions(
            group, OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        manager = SimpleNamespace(start_operation=lambda *args, **kwargs: {
            "ok": True, "task_id": "task-1"
        })
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ):
            start_confirmation(token, 0, chat_id="100")
            with self.assertRaisesRegex(ValueError, "已选择其他候选"):
                start_confirmation(token, 1, chat_id="100")
        get_organize_confirmation_result_7 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_7 is not None
        self.assertEqual(get_organize_confirmation_result_7["selected_index"], 0)

    def test_busy_manager_keeps_selection_in_persistent_queue(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        manager = SimpleNamespace(start_operation=lambda *args, **kwargs: {
            "ok": False, "error": "网盘整理任务正在运行"
        })
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.organize_confirmations.wake_confirmation_dispatcher"
        ) as dispatcher:
            result = start_confirmation(token, 0, chat_id="100")
        row = organize_confirmations_repo.get_organize_confirmation(token)
        self.assertEqual(result["status"], "queued")
        assert row is not None
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["selected_index"], 0)
        dispatcher.assert_called_once_with()

    def test_busy_queue_removes_candidate_buttons_from_every_accepted_card(self):
        tokens = []
        original_ids = []
        manager = SimpleNamespace(start_operation=lambda *args, **kwargs: {
            "ok": False, "error": "busy",
        })
        with patch.object(notification_center._dispatch_stop, "is_set", return_value=True), patch(
            "app.modules.telegram_notification_policy.notifications_enabled", return_value=True,
        ), patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager,
        ), patch.object(confirmation_module, "wake_confirmation_dispatcher", return_value=False):
            for number in range(2):
                group = self._group()
                group["files"][0]["file_id"] = f"queued-{number}"
                actions = create_confirmation_actions(group, OrganizeRules(), chat_id="100")
                token = actions[0].callback_data.split(":")[1]
                tokens.append(token)
                confirmation_module.publish_confirmation_event(
                    notifier.NotificationEvent("请选择候选", actions=actions),
                    token=token, chat_id="100", message_id=77 + number, deliver_now=False,
                )
                item = get_notification(notification_thread_event_key(
                    f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                ))
                assert item is not None
                original_ids.append(item["id"])

            results = [start_confirmation(token, 0, chat_id="100") for token in tokens]
            self.assertEqual([result["status"] for result in results], ["queued", "queued"])
            self.assertEqual(results[1]["queue_position"], 1)
            for number, token in enumerate(tokens):
                with self.subTest(queue_item=number + 1):
                    item = get_notification(notification_thread_event_key(
                        f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                    ))
                    assert item is not None
                    event = notification_center.deserialize_notification_event(item["event_json"])
                    self.assertIn("已选择", str(event.title))
                    self.assertEqual(event.actions, ())
                    self.assertEqual(item["id"], original_ids[number])
                    self.assertEqual(item["message_id"], 77 + number)
                    replay = start_confirmation(token, 0, chat_id="100")
                    self.assertTrue(replay["replayed"])
                    self.assertEqual(get_notification(item["event_key"]), item)
                    with patch.object(
                        notification_center, "edit_event_result",
                        return_value=TelegramSendResult(ok=True, message_id=77 + number),
                    ) as edit, patch.object(notification_center, "send_event_result") as send:
                        self.assertTrue(notification_center.drain_telegram_notifications(
                            limit=1, event_key=item["event_key"],
                        ))
                    edit.assert_called_once_with(event, chat_id="100", message_id=77 + number)
                    send.assert_not_called()

    def test_acceptance_receipt_survives_interruption_after_claim_commit(self):
        actions = create_confirmation_actions(self._group(), OrganizeRules(), chat_id="100")
        token = actions[0].callback_data.split(":")[1]
        original_claim = organize_confirmations_repo.claim_organize_confirmation

        def interrupted_claim(*args, **kwargs):
            original_claim(*args, **kwargs)
            raise RuntimeError("interrupted after claim commit")

        with patch.object(
            organize_confirmations_repo, "claim_organize_confirmation", side_effect=interrupted_claim,
        ), self.assertRaisesRegex(RuntimeError, "interrupted after claim commit"):
            start_confirmation(token, 0, chat_id="100")

        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "queued")
        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        self.assertIsNotNone(delivery, "queued 认领提交时必须已经持久化接纳事件")
        assert delivery is not None
        event = notification_center.deserialize_notification_event(delivery["event_json"])
        self.assertIn("已选择", str(event.title))
        self.assertEqual(event.actions, ())

        with patch.object(notification_center._dispatch_stop, "is_set", return_value=True), patch(
            "app.modules.telegram_notification_policy.notifications_enabled", return_value=True,
        ):
            self.assertTrue(confirmation_module._dispatch_due_confirmation_delivery(token))
        visible = notification_center.get_notification_thread_event(
            f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
        )
        self.assertEqual(visible, event)

    def test_acceptance_enqueue_failure_rolls_back_confirmation_claim(self):
        actions = create_confirmation_actions(self._group(), OrganizeRules(), chat_id="100")
        token = actions[0].callback_data.split(":")[1]
        with patch(
            "app.repositories.telegram_notifications._enqueue_confirmation_delivery",
            side_effect=RuntimeError("outbox write failed"),
        ), patch.object(confirmation_module, "_dispatch_next_queued_confirmation"), patch.object(
            confirmation_module, "wake_confirmation_dispatcher", return_value=False,
        ), self.assertRaisesRegex(RuntimeError, "outbox write failed"):
            start_confirmation(token, 0, chat_id="100")
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["selected_index"])
        self.assertIsNone(row["queued_at"])
        self.assertEqual(row["task_id"], "")
        self.assertIsNone(organize_confirmations_repo.get_organize_confirmation_delivery(token))

    def test_acceptance_handoff_failure_retries_without_reselecting(self):
        actions = create_confirmation_actions(self._group(), OrganizeRules(), chat_id="100")
        token = actions[0].callback_data.split(":")[1]
        with patch.object(confirmation_module, "_dispatch_next_queued_confirmation"), patch.object(
            confirmation_module, "wake_confirmation_dispatcher", return_value=False,
        ), patch.object(confirmation_module, "publish_confirmation_event", return_value=False):
            result = start_confirmation(token, 0, chat_id="100")
        self.assertEqual(result["status"], "queued")
        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        self.assertIsNotNone(delivery)
        assert delivery is not None
        self.assertEqual(delivery["status"], "retry_wait")
        self.assertEqual(delivery["attempts"], 1)
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmation_delivery_outbox SET next_attempt_at=? WHERE id=?",
                (db.now(), delivery["id"]),
            )
        with patch.object(notification_center._dispatch_stop, "is_set", return_value=True), patch(
            "app.modules.telegram_notification_policy.notifications_enabled", return_value=True,
        ):
            self.assertTrue(confirmation_module._dispatch_due_confirmation_delivery(token))
            self.assertFalse(confirmation_module._dispatch_due_confirmation_delivery(token))
        item = get_notification(notification_thread_event_key(
            f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
        ))
        assert item is not None
        event = notification_center.deserialize_notification_event(item["event_json"])
        self.assertIn("已选择", str(event.title))
        self.assertEqual(event.actions, ())
        self.assertTrue(start_confirmation(token, 0, chat_id="100")["replayed"])
        self.assertEqual(get_notification(item["event_key"]), item)

    def test_terminal_handoff_rejects_inflight_acceptance_and_repeated_callback(self):
        for terminal in ("completed", "failed"):
            with self.subTest(terminal=terminal), patch.object(
                notification_center._dispatch_stop, "is_set", return_value=True,
            ), patch(
                "app.modules.telegram_notification_policy.notifications_enabled", return_value=True,
            ):
                group = self._group()
                group["files"][0]["file_id"] = f"concurrent-{terminal}"
                actions = create_confirmation_actions(group, OrganizeRules(), chat_id="100")
                token = actions[0].callback_data.split(":")[1]
                confirmation_module.publish_confirmation_event(
                    notifier.NotificationEvent("请选择候选", actions=actions),
                    token=token, chat_id="100", message_id=77, deliver_now=False,
                )
                with patch.object(confirmation_module, "_dispatch_due_confirmation_delivery"), patch.object(
                    confirmation_module, "_dispatch_next_queued_confirmation",
                ), patch.object(confirmation_module, "wake_confirmation_dispatcher", return_value=False):
                    start_confirmation(token, 0, chat_id="100")
                self.assertIsNotNone(organize_confirmations_repo.get_organize_confirmation_delivery(token))
                acceptance_ready = threading.Event()
                resume_acceptance = threading.Event()
                original_upsert = notification_center.upsert_notification

                def delayed_acceptance(*args, **kwargs):
                    event = notification_center.deserialize_notification_event(kwargs["event_json"])
                    if "已选择" in str(event.title):
                        acceptance_ready.set()
                        if not resume_acceptance.wait(timeout=5):
                            raise RuntimeError("acceptance handoff timed out")
                    return original_upsert(*args, **kwargs)

                with patch.object(
                    notification_center, "upsert_notification", side_effect=delayed_acceptance,
                ), ThreadPoolExecutor(max_workers=1) as executor:
                    pending = executor.submit(confirmation_module._dispatch_due_confirmation_delivery, token)
                    try:
                        self.assertTrue(acceptance_ready.wait(timeout=5))
                        self.assertIsNotNone(organize_confirmations_repo.claim_queued_organize_confirmation(token))
                        common = dict(
                            event_json=notification_center.serialize_notification_event(
                                notifier.NotificationEvent(terminal),
                            ),
                            chat_id="100", message_id=77,
                        )
                        if terminal == "completed":
                            organize_confirmations_repo.complete_organize_confirmation_with_delivery(token, result_json="{}", **common)
                        else:
                            organize_confirmations_repo.fail_organize_confirmation_with_delivery(
                                token, error="specific failure", **common,
                            )
                        self.assertTrue(confirmation_module._dispatch_due_confirmation_delivery(token))
                        event_key = notification_thread_event_key(
                            f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                        )
                        terminal_item = get_notification(event_key)
                        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
                        assert delivery is not None
                        terminal_delivery = dict(delivery)
                    finally:
                        resume_acceptance.set()
                    self.assertTrue(pending.result(timeout=5))

                self.assertEqual(get_notification(event_key), terminal_item)
                delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
                assert delivery is not None
                self.assertEqual(dict(delivery), terminal_delivery)
                visible = notification_center.get_notification_thread_event(
                    f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                )
                assert visible is not None
                self.assertEqual(visible.title, terminal)
                self.assertEqual(visible.actions, ())
                if terminal == "completed":
                    replay = start_confirmation(token, 0, chat_id="100")
                    self.assertTrue(replay["replayed"])
                    self.assertEqual(replay["status"], terminal)
                else:
                    with self.assertRaisesRegex(ValueError, "已处理"):
                        start_confirmation(token, 0, chat_id="100")
                self.assertEqual(get_notification(event_key), terminal_item)
                row = organize_confirmations_repo.get_organize_confirmation(token)
                assert row is not None
                self.assertEqual(row["status"], terminal)
                self.assertEqual(row["error"], "specific failure" if terminal == "failed" else "")

    def test_consumer_finishes_before_claim_returns_without_late_acceptance(self):
        for terminal in ("completed", "failed"):
            with self.subTest(terminal=terminal), patch.object(
                notification_center._dispatch_stop, "is_set", return_value=True,
            ), patch(
                "app.modules.telegram_notification_policy.notifications_enabled", return_value=True,
            ):
                group = self._group()
                group["files"][0]["file_id"] = f"fast-consumer-{terminal}"
                actions = create_confirmation_actions(group, OrganizeRules(), chat_id="100")
                token = actions[0].callback_data.split(":")[1]
                original_claim = organize_confirmations_repo.claim_organize_confirmation

                def execute(*_args, **_kwargs):
                    common = dict(
                        event_json=notification_center.serialize_notification_event(
                            notifier.NotificationEvent(terminal),
                        ),
                        chat_id="100", message_id=77,
                    )
                    if terminal == "completed":
                        organize_confirmations_repo.complete_organize_confirmation_with_delivery(token, result_json="{}", **common)
                    else:
                        organize_confirmations_repo.fail_organize_confirmation_with_delivery(
                            token, error="specific failure", **common,
                        )
                    confirmation_module._dispatch_due_confirmation_delivery(token)

                def claim_with_fast_consumer(*args, **kwargs):
                    row = original_claim(*args, **kwargs)
                    # queued 提交后、认领返回前，另一个消费者已经执行到终态。
                    self.assertTrue(_dispatch_next_queued_confirmation()["ok"])
                    return row

                manager = SimpleNamespace(start_operation=lambda _name, _reference, callback: (
                    callback() or {"ok": True, "task_id": "fast-worker"}
                ))
                with patch.object(organize_confirmations_repo, "claim_organize_confirmation", side_effect=claim_with_fast_consumer), patch(
                    "app.modules.organize_tasks.get_organize_manager", return_value=manager,
                ), patch.object(confirmation_module, "_execute_confirmation", side_effect=execute), patch.object(
                    confirmation_module, "wake_confirmation_dispatcher", return_value=False,
                ):
                    result = start_confirmation(token, 0, chat_id="100")

                self.assertEqual(result["status"], terminal)
                event_key = notification_thread_event_key(
                    f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                )
                item = get_notification(event_key)
                assert item is not None
                event = notification_center.deserialize_notification_event(item["event_json"])
                self.assertEqual(event.title, terminal)
                self.assertEqual(event.actions, ())
                self.assertFalse(confirmation_module._dispatch_due_confirmation_delivery(token))
                self.assertEqual(get_notification(event_key), item)

    def test_new_click_does_not_bypass_older_queued_confirmation(self):
        older_group = self._group()
        older_group["directory"] = "先点击但仍在排队"
        older_actions = create_confirmation_actions(
            older_group, OrganizeRules(), source_name="下载", chat_id="100"
        )
        older_token = older_actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.claim_organize_confirmation(
            older_token, chat_id="100", selected_index=0
        )

        newer_group = self._group()
        newer_group["files"][0]["file_id"] = "different-file"
        newer_group["directory"] = "后点击的媒体"
        newer_actions = create_confirmation_actions(
            newer_group, OrganizeRules(), source_name="下载", chat_id="100"
        )
        newer_token = newer_actions[0].callback_data.split(":")[1]
        executed = []
        manager = SimpleNamespace(
            start_operation=lambda _name, reference, _callback: (
                executed.append(reference) or {"ok": True, "task_id": "task-1"}
            )
        )
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.organize_confirmations.wake_confirmation_dispatcher"
        ):
            result = start_confirmation(newer_token, 0, chat_id="100")

        self.assertEqual(executed, ["先点击但仍在排队"])
        self.assertEqual(result["status"], "queued")
        get_organize_confirmation_result_8 = organize_confirmations_repo.get_organize_confirmation(older_token)
        assert get_organize_confirmation_result_8 is not None
        self.assertEqual(get_organize_confirmation_result_8["status"], "running")
        get_organize_confirmation_result_9 = organize_confirmations_repo.get_organize_confirmation(newer_token)
        assert get_organize_confirmation_result_9 is not None
        self.assertEqual(get_organize_confirmation_result_9["status"], "queued")

    def test_queue_position_counts_current_running_confirmation(self):
        running_group = self._group()
        running_group["directory"] = "正在整理的媒体"
        running_actions = create_confirmation_actions(
            running_group, OrganizeRules(), source_name="下载", chat_id="100"
        )
        running_token = running_actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.claim_organize_confirmation(
            running_token, chat_id="100", selected_index=0
        )
        organize_confirmations_repo.update_organize_confirmation(running_token, status="running")

        queued_group = self._group()
        queued_group["files"][0]["file_id"] = "different-file"
        queued_group["directory"] = "稍后整理的媒体"
        queued_actions = create_confirmation_actions(
            queued_group, OrganizeRules(), source_name="下载", chat_id="100"
        )
        queued_token = queued_actions[0].callback_data.split(":")[1]
        manager = SimpleNamespace(start_operation=lambda *args, **kwargs: {
            "ok": False, "error": "网盘整理任务正在运行"
        })
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.organize_confirmations.wake_confirmation_dispatcher"
        ):
            result = start_confirmation(queued_token, 0, chat_id="100")

        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["queue_position"], 1)

    def test_cancel_never_enters_dispatchable_queue(self):
        log_id = db.add_organize_log(
            "guangya", "长瀞同学 2nd Attack", "", "file-4", "manual", "",
            source_dir_id="source",
            original_parent_id="parent", original_name="Nagatoro - 04.mp4",
            current_parent_id="parent", current_name="Nagatoro - 04.mp4",
            media_type="tv", title="不要欺负我，长瀞同学",
            error="需要人工确认", legacy_incomplete=False,
        )
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]

        result = cancel_confirmation(token, chat_id="100")

        self.assertTrue(result["cancelled"])
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "cancelled")
        self.assertIsNone(row["queued_at"])
        self.assertIsNone(organize_confirmations_repo.get_next_queued_organize_confirmation())
        log = db.get_organize_log(log_id)
        assert log is not None
        self.assertEqual(log["status"], "skipped")
        self.assertEqual(log["error"], "用户选择暂不处理")

    def test_cancel_persists_terminal_receipt_when_telegram_is_unavailable(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]

        with patch(
            "app.modules.telegram_notification_center.edit_event_result",
            return_value=TelegramSendResult(
                ok=False, error="temporarily unavailable", status_code=503,
            ),
        ) as edit_mock:
            result = cancel_confirmation(token, chat_id="100", message_id=77)

        self.assertTrue(result["cancelled"])
        get_organize_confirmation_result_10 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_10 is not None
        self.assertEqual(get_organize_confirmation_result_10["status"], "cancelled")
        key = notification_thread_event_key(
            f"confirmation:{token}",
            topic=NotificationTopic.CONFIRMATION,
            chat_id="100",
        )
        delivery = get_notification(key)
        assert delivery is not None
        self.assertEqual(delivery["status"], "retry_wait")
        self.assertEqual(delivery["message_id"], 77)
        self.assertIn("已暂不处理", str(delivery["event_json"]))
        edit_mock.assert_called_once()

    def test_dispatcher_wakeup_stays_disabled_after_stop(self):
        stop_confirmation_dispatcher()
        self.assertFalse(wake_confirmation_dispatcher())

    def test_dispatch_loop_rechecks_stop_before_database_query(self):
        with patch.object(
            confirmation_module._dispatch_stop,
            "is_set",
            side_effect=[False, True],
        ), patch.object(
            confirmation_module.organize_confirmations_repo,
            "get_next_queued_organize_confirmation",
        ) as get_next:
            confirmation_module._confirmation_dispatch_loop()

        get_next.assert_not_called()

    def test_dispatcher_restart_does_not_revive_timed_out_worker_generation(self):
        processing = threading.Event()
        release = threading.Event()
        claims: list[int] = []
        first_worker: list[int] = []

        def get_next():
            worker = threading.get_ident()
            claims.append(worker)
            if not first_worker:
                first_worker.append(worker)
                return {"token": "queued-token"}
            return None

        def dispatch(_token):
            processing.set()
            release.wait(timeout=2)
            return {"ok": False}

        try:
            with (
                patch.object(
                    confirmation_module,
                    "_run_confirmation_maintenance",
                    return_value=False,
                ),
                patch.object(
                    confirmation_module,
                    "_dispatch_due_confirmation_delivery",
                    return_value=False,
                ),
                patch.object(
                    confirmation_module.organize_confirmations_repo,
                    "get_next_queued_organize_confirmation",
                    side_effect=get_next,
                ),
                patch.object(
                    confirmation_module,
                    "_dispatch_confirmation_token",
                    side_effect=dispatch,
                ),
                patch.object(confirmation_module, "_DISPATCH_POLL_SECONDS", 0.01),
                patch.object(
                    confirmation_module,
                    "start_recognition_review_dispatcher",
                ),
                patch.object(
                    confirmation_module,
                    "stop_recognition_review_dispatcher",
                    return_value=True,
                ),
            ):
                confirmation_module.start_confirmation_dispatcher()
                self.assertTrue(processing.wait(timeout=1))
                old_worker = first_worker[0]
                self.assertFalse(
                    confirmation_module.stop_confirmation_dispatcher(timeout=0)
                )

                confirmation_module.start_confirmation_dispatcher()
                deadline = time.monotonic() + 1
                while (
                    not any(worker != old_worker for worker in claims)
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.005)
                self.assertTrue(any(worker != old_worker for worker in claims))

                release.set()
                time.sleep(0.05)
                confirmation_module.stop_confirmation_dispatcher(timeout=1)

            self.assertEqual(claims.count(old_worker), 1)
        finally:
            release.set()

    def test_cancel_marks_record_and_rejects_later_candidate_click(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        result = cancel_confirmation(token, chat_id="100")
        self.assertTrue(result["cancelled"])
        cancelled = organize_confirmations_repo.get_organize_confirmation(token)
        assert cancelled is not None
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(json.loads(cancelled["result_json"])["resolution"], "deferred")
        with self.assertRaisesRegex(ValueError, "已处理"):
            start_confirmation(token, 0, chat_id="100")


    def test_wrong_chat_is_rejected_without_claiming(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        with self.assertRaisesRegex(ValueError, "不存在或已失效"):
            start_confirmation(token, 0, chat_id="200")
        get_organize_confirmation_result_11 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_11 is not None
        self.assertEqual(get_organize_confirmation_result_11["status"], "pending")

    def test_expired_claim_persists_expired_status(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        expired_at = (datetime.now() - timedelta(minutes=1)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET expires_at=? WHERE token=?",
                (expired_at, token),
            )
        with self.assertRaisesRegex(ValueError, "已过期"):
            start_confirmation(token, 0, chat_id="100")
        get_organize_confirmation_result_12 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_12 is not None
        self.assertEqual(get_organize_confirmation_result_12["status"], "expired")

    def test_manager_exception_keeps_claim_queued_for_later_dispatch(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        manager = SimpleNamespace(
            start_operation=lambda *args, **kwargs: (_ for _ in ()).throw(
                RuntimeError("线程启动失败")
            )
        )
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.organize_confirmations.wake_confirmation_dispatcher"
        ) as dispatcher:
            result = start_confirmation(token, 0, chat_id="100")
        self.assertEqual(result["status"], "queued")
        get_organize_confirmation_result_13 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_13 is not None
        self.assertEqual(get_organize_confirmation_result_13["status"], "queued")
        dispatcher.assert_called_once_with()

    def test_corrupted_queued_payload_fails_with_persisted_terminal_receipt(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.claim_organize_confirmation(token, chat_id="100", selected_index=0)
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET payload_json='{' WHERE token=?",
                (token,),
            )

        published = []
        with patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ):
            result = _dispatch_next_queued_confirmation()

        self.assertFalse(result["ok"])
        self.assertTrue(result["terminal"])
        self.assertEqual(result["error"], "确认任务数据损坏，请重新执行整理")
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], result["error"])
        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        assert (delivery) is not None
        self.assertEqual(delivery["status"], "sent")
        event = published[-1]
        self.assertIn(("错误原因", "确认任务数据损坏，请重新执行整理"), event.fields)
        self.assertIn("重新执行整理", event.footer)
        self.assertEqual(event.actions, ())

    def test_prewrite_failure_terminalizes_old_token_and_mints_new_retry(self):
        group = self._group()
        group["candidates"].append({
            "tmdb_id": "999999", "media_type": "tv",
            "title": "另一个候选", "year": "2020", "score": 0.7,
            "support": 1,
        })
        token, callback = self._capture_confirmation_worker(group=group)
        # 其它扫描产生新日志不能扩大原确认的重试范围，也不能改变快照指纹。
        db.add_organize_log("guangya", "/other", "", "other-file", "manual")
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET expires_at=? WHERE token=?",
                (
                    (datetime.now(timezone.utc).astimezone() - timedelta(minutes=1)).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    token,
                ),
            )
        published = []
        with patch(
            "app.modules.organize_confirmations.OrganizeRules.from_config",
            side_effect=RuntimeError("TMDB 网络暂时不可用"),
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ), self.assertRaisesRegex(RuntimeError, "TMDB 网络"):
            callback()

        old_row = organize_confirmations_repo.get_organize_confirmation(token)
        assert old_row is not None
        self.assertEqual(old_row["status"], "failed")
        event = published[-1]
        retry_callback = event.actions[0].callback_data
        self.assertRegex(retry_callback, r"^orgc:[A-Za-z0-9_-]+:0$")
        retry_token = retry_callback.split(":")[1]
        self.assertNotEqual(retry_token, token)
        self.assertIn("重新尝试", str(event.actions[0].label))
        self.assertIn("旧确认已失效", event.footer)

        retry_row = organize_confirmations_repo.get_organize_confirmation(retry_token)
        assert (retry_row) is not None
        self.assertEqual(retry_row["status"], "pending")
        self.assertGreater(str(retry_row["expires_at"] or ""), db.now())
        self.assertEqual(retry_row["fingerprint"], old_row["fingerprint"])
        old_payload = json.loads(old_row["payload_json"])
        retry_payload = json.loads(retry_row["payload_json"])
        self.assertEqual(confirmation_module._fingerprint(old_payload), old_row["fingerprint"])
        self.assertEqual(retry_payload.pop("_retry_selected_index"), 0)
        self.assertEqual(retry_payload.pop("_telegram_confirmation_thread"), token)
        self.assertEqual(retry_payload, old_payload)
        with self.assertRaisesRegex(ValueError, "已绑定其他候选"):
            start_confirmation(retry_token, 1, chat_id="100")
        get_organize_confirmation_result_14 = organize_confirmations_repo.get_organize_confirmation(retry_token)
        assert get_organize_confirmation_result_14 is not None
        self.assertEqual(get_organize_confirmation_result_14["status"], "pending")

    def test_delayed_old_callback_is_rejected_after_new_retry_is_issued(self):
        token, callback = self._capture_confirmation_worker()
        published = []
        with patch(
            "app.modules.organize_confirmations.OrganizeRules.from_config",
            side_effect=RuntimeError("TMDB 网络暂时不可用"),
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ), self.assertRaisesRegex(RuntimeError, "TMDB 网络"):
            callback()

        retry_token = published[-1].actions[0].callback_data.split(":")[1]
        with self.assertRaisesRegex(ValueError, "已处理"):
            start_confirmation(token, 0, chat_id="100")
        get_organize_confirmation_result_15 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_15 is not None
        self.assertEqual(get_organize_confirmation_result_15["status"], "failed")
        get_organize_confirmation_result_16 = organize_confirmations_repo.get_organize_confirmation(retry_token)
        assert get_organize_confirmation_result_16 is not None
        self.assertEqual(get_organize_confirmation_result_16["status"], "pending")

    def test_metatube_detail_failure_allows_manual_provider_retry(self):
        for retry_index, provider in enumerate(("DUGA", "JavBus")):
            with self.subTest(provider=provider):
                self._assert_metatube_detail_failure_retry(retry_index)

    def test_metatube_retry_edit_timeout_cannot_overwrite_the_new_ticket_outcome(self):
        for outcome, legacy in (("skipped", False), ("completed", False), ("skipped", True)):
            with self.subTest(outcome=outcome, legacy=legacy):
                self._assert_metatube_detail_failure_retry(1, after_timeout=outcome, legacy_split=legacy)

    def _assert_metatube_detail_failure_retry(
        self, retry_index: int, *, after_timeout: str = "", legacy_split: bool = False,
    ):
        from app.bot.handlers import _handle_organize_confirmation_callback

        sources = (("DUGA", "sodcreate-7530", "2024"), ("JavBus", "STARS-979", "2023"))
        message_id = 77 + retry_index
        group = self._group()
        source_file = GuangYaFile(
            f"stars-979-{retry_index}", "STARS-979-LiX.mp4", False,
            size=104, etag="stars-979-etag", parent_id="parent",
        )
        title = "STARS-979 同一番号的两个元数据来源，需要人工区分的长标题"
        group.update(
            source_dir_id="adult-source", directory="STARS-979", identity="STARS-979",
            files=[{
                "file_id": source_file.file_id, "name": source_file.name,
                "size": source_file.size, "etag": source_file.etag,
                "parent_id": source_file.parent_id,
            }],
            candidates=[{
                "provider": "metatube", "external_id": f"{provider}:{item_id}",
                "media_type": "movie", "title": title, "year": year,
                "score": 1.0, "support": 1,
            } for provider, item_id, year in sources],
        )
        rules = OrganizeRules(
            nsfw_enabled=True, nsfw_source_ids='["adult-source"]',
            nsfw_metatube_endpoint="https://meta.example",
        )
        actions = create_confirmation_actions(
            group, rules.for_source("adult-source"), source_name="下载", chat_id="100",
        )
        old_callback = actions[0].callback_data
        old_token = old_callback.split(":")[1]
        bot = Mock(spec=TeleBot)
        bot.edit_message_text.return_value = True
        bot.send_message.return_value = SimpleNamespace(message_id=message_id)
        visible = {}

        def edit(text, chat_id, target, *, reply_markup=None, **_kwargs):
            first_failure = "HTTP 502" in text and "HTTP 502" not in str(visible.get(target, ""))
            visible[target] = (text, reply_markup)
            if after_timeout and first_failure:
                raise requests.ReadTimeout("the bot applied the edit before losing its response")
            return True

        bot.edit_message_text.side_effect = edit
        start_worker = Mock(return_value={"ok": True, "task_id": "worker"})
        client = Mock(spec=GuangYaClient)
        client.file_info.return_value = source_file
        failed_detail = FakeJsonResponse({}, status_code=502)
        javbus_detail = FakeJsonResponse({"data": {
            "provider": "JavBus", "id": "STARS-979", "number": "STARS-979", "title": title,
        }})
        preview_organizer = Mock(spec=Organizer)
        preview_organizer.organize.return_value = ([], {})

        def click(callback_data: str) -> None:
            _handle_organize_confirmation_callback(bot, SimpleNamespace(
                id="callback", data=callback_data, from_user=SimpleNamespace(id=9),
                message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=message_id),
            ))

        with (
            patch.object(notifier, "get_bot", return_value=bot),
            patch.object(notification_center, "_dispatch_stop", threading.Event()),
            patch.object(notification_center, "wake_telegram_notification_dispatcher"),
            patch.object(OrganizeRules, "from_config", return_value=rules),
            patch.object(confirmation_module, "GuangYaClient", return_value=client),
            patch.object(confirmation_module, "Organizer", return_value=preview_organizer) as organizer,
            patch("app.modules.nsfw.requests.Session.get", side_effect=[
                failed_detail, javbus_detail if retry_index == 1 else failed_detail,
            ]) as http_get,
            patch("app.modules.organize_tasks.get_organize_manager", return_value=SimpleNamespace(
                start_operation=start_worker,
            )),
        ):
            if after_timeout:
                self.assertTrue(confirmation_module.publish_confirmation_event(
                    notifier.NotificationEvent("初始待确认", actions=actions), chat_id="100",
                ))
            click(old_callback)
            start_worker.assert_called_once()
            callback = start_worker.call_args.args[2]
            with self.assertRaises(RuntimeError) as failure:
                callback()

            http_get.assert_called_once()
            self.assertEqual(http_get.call_args.args[0], "https://meta.example/v1/movies/DUGA/sodcreate-7530")
            organizer.assert_not_called()
            old_row = organize_confirmations_repo.get_organize_confirmation(old_token)
            assert old_row is not None
            self.assertEqual(old_row["status"], "failed")

            bot.edit_message_text.assert_called_once()
            edit = bot.edit_message_text.call_args
            self.assertEqual(edit.args[1:], ("100", message_id))
            with self.subTest(check="failure details"):
                self.assertIn("DUGA", edit.args[0])
                self.assertIn("HTTP 502", edit.args[0])
            with self.subTest(check="detail exception type"):
                self.assertEqual(type(failure.exception).__name__, "MetaTubeDetailError")

            markup = edit.kwargs["reply_markup"]
            self.assertIsNotNone(markup, "详情失败后应在原消息显示新票")
            keyboard = markup.keyboard
            self.assertEqual([len(row) for row in keyboard], [2, 1])
            for button, (provider, _, year) in zip(keyboard[0], sources, strict=True):
                self.assertIn(provider, button.text)
                self.assertIn(year, button.text)
                self.assertLess(len(button.text), len(title))
            retry_callbacks = [button.callback_data for button in keyboard[0]]
            retry_token = retry_callbacks[0].split(":")[1]
            self.assertNotEqual(retry_token, old_token)
            self.assertEqual(retry_callbacks, [f"orgc:{retry_token}:0", f"orgc:{retry_token}:1"])
            self.assertEqual(keyboard[-1][0].callback_data, f"orgc:{retry_token}:skip")
            self.assertIn("跳过", keyboard[-1][0].text)

            if after_timeout:
                key = notification_thread_event_key(
                    f"confirmation:{old_token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
                )
                failed_edit = get_notification(key)
                assert failed_edit is not None
                self.assertEqual(failed_edit["status"], "retry_wait")
                if legacy_split:
                    with db.get_conn() as conn:
                        conn.execute(
                            "UPDATE organize_confirmations SET payload_json=json_remove(payload_json,"
                            "'$._telegram_confirmation_thread') WHERE token=?", (retry_token,),
                        )
                        conn.execute("UPDATE telegram_notification_outbox SET status='sending' WHERE event_key=?", (key,))
                if after_timeout == "skipped":
                    click(keyboard[-1][0].callback_data)
                    self.assertIn("已跳过", bot.answer_callback_query.call_args.args[1])
                else:
                    click(retry_callbacks[1])
                    stats = {"total": 1, "moved": 1, "need_confirm": 0, "skipped": 0, "failed": 0}
                    preview_organizer.organize.return_value = ([
                        OrganizePlan(source_file.file_id, source_file.name, "/STARS-979"),
                    ], stats)
                    start_worker.call_args.args[2]()
                terminal = visible[message_id]
                self.assertIn("跳过待确认项" if after_timeout == "skipped" else "完成", terminal[0])
                self.assertIsNone(terminal[1])
                with db.get_conn() as conn:
                    conn.execute(
                        "UPDATE telegram_notification_outbox SET next_attempt_at=? WHERE event_key=?",
                        (db.now(), key),
                    )
                self.assertEqual(notification_center.recover_notifications(), int(legacy_split))
                notification_center.drain_telegram_notifications(event_key=key)
                self.assertEqual(visible[message_id], terminal)
                final = get_notification(key)
                assert final is not None
                self.assertEqual(final["id"], failed_edit["id"])
                if legacy_split:
                    self.assertEqual(final["status"], "suppressed")
                    self.assertEqual(final["last_error"], "OrganizeConfirmationRetrySuperseded")
                else:
                    self.assertEqual(final["status"], "sent")
                    self.assertEqual(final["delivered_revision"], final["revision"])
                    self.assertGreater(final["revision"], failed_edit["revision"])
                row = organize_confirmations_repo.get_organize_confirmation(retry_token)
                assert row is not None
                self.assertEqual(row["status"], "cancelled" if after_timeout == "skipped" else "completed")
                self.assertEqual(bot.send_message.call_count, 1)
                return

            click(old_callback)
            self.assertIn("已处理", bot.answer_callback_query.call_args.args[1])
            self.assertTrue(bot.answer_callback_query.call_args.kwargs["show_alert"])
            start_worker.assert_called_once()

            click(retry_callbacks[retry_index])
            row = organize_confirmations_repo.get_organize_confirmation(retry_token)
            assert row is not None
            self.assertEqual(row["status"], "running")
            self.assertEqual(row["selected_index"], retry_index)
            self.assertEqual(start_worker.call_count, 2)

            click(retry_callbacks[retry_index])
            self.assertEqual(bot.answer_callback_query.call_args.args[1], "该任务正在执行")
            click(retry_callbacks[1 - retry_index])
            self.assertIn("已选择其他候选", bot.answer_callback_query.call_args.args[1])
            self.assertTrue(bot.answer_callback_query.call_args.kwargs["show_alert"])
            retained = organize_confirmations_repo.get_organize_confirmation(retry_token)
            assert retained is not None
            self.assertEqual(retained["selected_index"], retry_index)
            self.assertEqual(retained["task_id"], row["task_id"])
            self.assertEqual(start_worker.call_count, 2)
            self.assertIsNone(organize_confirmations_repo.get_next_queued_organize_confirmation())

            retry_worker = start_worker.call_args.args[2]
            if retry_index == 1:
                # JavBus 详情真实通过解析和番号校验，在空预演计划处停止。
                with self.assertRaisesRegex(DirectoryScrapeConflictError, "待确认文件集合已变化"):
                    retry_worker()
                preview_organizer.organize.assert_called_once()
                self.assertTrue(preview_organizer.organize.call_args.kwargs["dry_run"])
            else:
                with self.assertRaisesRegex(RuntimeError, "DUGA.*HTTP 502"):
                    retry_worker()
                organizer.assert_not_called()
            provider, item_id, _ = sources[retry_index]
            self.assertEqual(http_get.call_count, 2)
            self.assertEqual(http_get.call_args.args[0], f"https://meta.example/v1/movies/{provider}/{item_id}")
            write_methods = {"move", "copy", "rename", "delete", "create_dir", "delete_empty_directory"}
            self.assertFalse(write_methods.intersection(call[0] for call in client.mock_calls))

    def test_failure_after_write_boundary_does_not_issue_retry(self):
        token, callback = self._capture_confirmation_worker()
        rules = OrganizeRules()
        current_file = GuangYaFile(
            "file-4", "Nagatoro - 04.mp4", False, size=104,
            etag="etag-4", parent_id="parent",
        )
        fake_client = SimpleNamespace(
            file_info=lambda _file_id: current_file,
            close=lambda: None,
        )
        fake_scraper = SimpleNamespace(close=lambda: None)
        fake_match = MatchResult(
            tmdb_id="105556", title="不要欺负我，长瀞同学", year="2021",
            media_type="tv", confidence=1.0, need_confirm=False,
        )

        class FailingWriteOrganizer:
            def __init__(self, *, before_execute, **_kwargs):
                self.before_execute = before_execute

            def _validate_target_outside_source(self, *_args):
                return None

            def organize(self, *_args, **kwargs):
                if kwargs["dry_run"]:
                    return [SimpleNamespace(file_id="file-4")], {}
                self.before_execute()
                raise RuntimeError("provider 写入结果未知")

            def close(self):
                return None

        published = []
        with patch(
            "app.modules.organize_confirmations.OrganizeRules.from_config",
            return_value=rules,
        ), patch(
            "app.modules.organize_confirmations.GuangYaClient",
            return_value=fake_client,
        ), patch(
            "app.modules.organize_confirmations._resolve_guangya_confirmation_candidate",
            return_value=(fake_scraper, fake_match, {"id": 105556}, "tmdb"),
        ), patch(
            "app.modules.organize_confirmations.FixedMatchScraper",
            return_value=SimpleNamespace(),
        ), patch(
            "app.modules.organize_confirmations.Organizer",
            side_effect=FailingWriteOrganizer,
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ), self.assertRaisesRegex(RuntimeError, "写入结果未知"):
            callback()

        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertEqual(published[-1].actions, ())
        self.assertIn("重新执行整理", published[-1].footer)
        with db.get_conn() as conn:
            assert row is not None
            pending = conn.execute(
                "SELECT COUNT(*) FROM organize_confirmations WHERE fingerprint=? "
                "AND status='pending'",
                (row["fingerprint"],),
            ).fetchone()[0]
        self.assertEqual(pending, 0)

    def test_init_marks_interrupted_confirmation_failed(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET status='running' WHERE token=?",
                (token,),
            )
        db.init_db()
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertIn("进程", row["error"])

    def test_init_queues_and_delivers_interrupted_confirmation_receipt(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.bind_organize_confirmation_message(
            token, chat_id="100", message_id=77
        )
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmations SET status='running' WHERE token=?",
                (token,),
            )

        db.init_db()

        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        assert (delivery) is not None
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["message_id"], 77)
        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as publish_mock:
            attempted = confirmation_module._dispatch_due_confirmation_delivery(token)

        self.assertTrue(attempted)
        publish_mock.assert_called_once()
        event = publish_mock.call_args.args[0]
        self.assertIn("已中断", str(event.title))
        self.assertEqual(publish_mock.call_args.kwargs["token"], token)
        self.assertEqual(publish_mock.call_args.kwargs["message_id"], 77)
        get_organize_confirmation_delivery_result = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        assert get_organize_confirmation_delivery_result is not None
        self.assertEqual(
            get_organize_confirmation_delivery_result["status"], "sent"
        )

    def test_terminal_receipt_retries_persistently_without_duplicate_after_sent(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.bind_organize_confirmation_message(
            token, chat_id="100", message_id=77
        )
        organize_confirmations_repo.claim_organize_confirmation(token, chat_id="100", selected_index=0)
        assert (organize_confirmations_repo.claim_queued_organize_confirmation(token)) is not None
        event = notifier.NotificationEvent(
            "✅ 人工确认整理完成", footer="已完成", layout="relaxed"
        )
        organize_confirmations_repo.complete_organize_confirmation_with_delivery(
            token,
            result_json='{"moved":1}',
            event_json=notification_center.serialize_notification_event(event),
            chat_id="100",
            message_id=77,
        )

        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=False,
        ) as publish_mock:
            attempted = confirmation_module._dispatch_due_confirmation_delivery(token)
        self.assertTrue(attempted)
        publish_mock.assert_called_once()
        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        assert delivery is not None
        self.assertEqual(delivery["status"], "retry_wait")
        self.assertEqual(delivery["attempts"], 1)

        with db.get_conn() as conn:
            conn.execute(
                "UPDATE organize_confirmation_delivery_outbox SET next_attempt_at=? "
                "WHERE confirmation_token=?",
                (db.now(), token),
            )
        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as retry_publish:
            self.assertTrue(
                confirmation_module._dispatch_due_confirmation_delivery(token)
            )
            self.assertFalse(
                confirmation_module._dispatch_due_confirmation_delivery(token)
            )
        retry_publish.assert_called_once()
        get_organize_confirmation_delivery_result_2 = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        assert get_organize_confirmation_delivery_result_2 is not None
        self.assertEqual(
            get_organize_confirmation_delivery_result_2["status"], "sent"
        )

    def test_interrupted_confirmation_cannot_be_overwritten_by_late_worker(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.bind_organize_confirmation_message(
            token, chat_id="100", message_id=77
        )
        organize_confirmations_repo.claim_organize_confirmation(token, chat_id="100", selected_index=0)
        organize_confirmations_repo.claim_queued_organize_confirmation(token)

        db.init_db()
        interrupted_delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        with self.assertRaisesRegex(ValueError, "不存在或已失效"):
            organize_confirmations_repo.complete_organize_confirmation_with_delivery(
                token,
                result_json='{"moved":1}',
                event_json=notification_center.serialize_notification_event(
                    notifier.NotificationEvent("✅ 迟到成功")
                ),
                chat_id="100",
                message_id=77,
            )

        row = organize_confirmations_repo.get_organize_confirmation(token)
        delivery = organize_confirmations_repo.get_organize_confirmation_delivery(token)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        assert delivery is not None
        assert interrupted_delivery is not None
        self.assertEqual(delivery["id"], interrupted_delivery["id"])
        self.assertIn("已中断", str(delivery["event_json"]))
        self.assertNotIn("迟到成功", str(delivery["event_json"]))

    def test_init_preserves_queued_confirmation_for_restart_resume(self):
        actions = create_confirmation_actions(
            self._group(), OrganizeRules(), source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.claim_organize_confirmation(token, chat_id="100", selected_index=0)

        db.init_db()

        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["selected_index"], 0)

    def test_queued_confirmations_dispatch_in_click_order(self):
        tokens = []
        for name in ("先出现的消息", "后出现但先点击的消息"):
            group = self._group()
            group["directory"] = name
            group["files"][0]["file_id"] = f"file-{len(tokens)}"
            actions = create_confirmation_actions(
                group, OrganizeRules(), source_name="下载", chat_id="100"
            )
            tokens.append(actions[0].callback_data.split(":")[1])

        organize_confirmations_repo.claim_organize_confirmation(tokens[1], chat_id="100", selected_index=0)
        organize_confirmations_repo.claim_organize_confirmation(tokens[0], chat_id="100", selected_index=0)
        executed = []

        def start_operation(_name, reference, callback):
            executed.append(reference)
            callback()
            return {"ok": True, "task_id": f"task-{len(executed)}"}

        def complete(token, *_args, **_kwargs):
            organize_confirmations_repo.update_organize_confirmation(
                token, status="completed", completed_at=db.now()
            )
            return {"ok": True}

        manager = SimpleNamespace(start_operation=start_operation)
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.organize_confirmations._execute_confirmation",
            side_effect=complete,
        ):
            first = _dispatch_next_queued_confirmation()
            second = _dispatch_next_queued_confirmation()

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(executed, ["后出现但先点击的消息", "先出现的消息"])
        statuses = []
        for token in tokens:
            row = organize_confirmations_repo.get_organize_confirmation(token)
            assert row is not None
            statuses.append(row["status"])
        self.assertEqual(statuses, ["completed", "completed"])


    def test_metatube_candidate_resolves_with_exact_source_number(self):
        rules = OrganizeRules(
            nsfw_enabled=True, nsfw_exclusive=True,
            nsfw_metatube_endpoint="https://meta.example",
            nsfw_timeout_seconds=8,
        )
        candidate = {
            "provider": "metatube", "external_id": "javbus:ssis001",
            "media_type": "movie", "title": "SSIS-001 测试标题",
        }
        match = MatchResult(
            title="SSIS-001 测试标题", year="2024", media_type="movie",
            provider="metatube", external_id="javbus:ssis001",
        )
        recognizer = SimpleNamespace(resolve=lambda _external_id: (
            match, {"number": "SSIS-001", "title": "SSIS-001 测试标题"},
        ))
        payload = {
            "directory": "SSIS-001",
            "files": [{"name": "SSIS-001.1080p.mp4"}],
        }

        with patch(
            "app.modules.organize_confirmations.NsfwRecognizer",
            return_value=recognizer,
        ) as factory:
            _scraper, resolved, detail, provider = (
                confirmation_module._resolve_guangya_confirmation_candidate(
                    payload, candidate, rules,
                )
            )

        self.assertEqual(provider, "metatube")
        self.assertEqual(detail["number"], "SSIS-001")
        self.assertTrue(resolved.locked)
        self.assertFalse(resolved.need_confirm)
        factory.assert_called_once()

    def test_metatube_candidate_rejects_different_source_number(self):
        rules = OrganizeRules(
            nsfw_enabled=True, nsfw_exclusive=True,
            nsfw_metatube_endpoint="https://meta.example",
        )
        recognizer = SimpleNamespace(resolve=lambda _external_id: (
            MatchResult(
                title="ABP-123", media_type="movie", provider="metatube",
                external_id="javbus:abp123",
            ),
            {"number": "ABP-123", "title": "ABP-123"},
        ))
        with patch(
            "app.modules.organize_confirmations.NsfwRecognizer",
            return_value=recognizer,
        ), self.assertRaisesRegex(ValueError, "候选番号与待确认文件不一致"):
            confirmation_module._resolve_guangya_confirmation_candidate(
                {"directory": "SSIS-001", "files": [{"name": "SSIS-001.mp4"}]},
                {
                    "provider": "metatube", "external_id": "javbus:abp123",
                    "media_type": "movie",
                },
                rules,
            )

    def test_fast_terminal_result_preserves_error_and_notification_order(self):
        for terminal in ("completed", "failed"):
            with self.subTest(terminal=terminal):
                group = self._group()
                group["files"][0]["file_id"] = terminal
                actions = create_confirmation_actions(group, OrganizeRules(), chat_id="100")
                token = actions[0].callback_data.split(":")[1]
                published = []

                def execute(*_args, **_kwargs):
                    event = notifier.NotificationEvent(terminal)
                    common = dict(
                        event_json=notification_center.serialize_notification_event(event),
                        chat_id="100", message_id=77,
                    )
                    if terminal == "completed":
                        organize_confirmations_repo.complete_organize_confirmation_with_delivery(token, result_json="{}", **common)
                    else:
                        organize_confirmations_repo.fail_organize_confirmation_with_delivery(
                            token, error="specific failure", **common,
                        )
                    confirmation_module._dispatch_due_confirmation_delivery(token)
                    return {}

                def start_operation(_name, _reference, callback):
                    row = organize_confirmations_repo.get_organize_confirmation(token)
                    assert row is not None
                    self.assertEqual(row["task_id"], f"queue-{row['id']:06d}")
                    callback()  # 确定性重现：worker 在接纳回调返回前已经结束。
                    return {"ok": True, "task_id": "worker"}

                with patch("app.modules.organize_tasks.get_organize_manager", return_value=SimpleNamespace(
                    start_operation=start_operation,
                )), patch.object(confirmation_module, "_execute_confirmation", side_effect=execute), patch.object(
                    confirmation_module, "publish_confirmation_event",
                    side_effect=lambda event, **kwargs: published.append((event, kwargs)) or True,
                ):
                    result = start_confirmation(token, 0, chat_id="100")
                self.assertEqual(result["status"], terminal)
                row = organize_confirmations_repo.get_organize_confirmation(token)
                assert row is not None
                self.assertEqual(row["error"], "specific failure" if terminal == "failed" else "")
                self.assertEqual(len(published), 2)
                self.assertIn("已选择", published[0][0].title)
                self.assertFalse(published[0][1]["deliver_now"])
                self.assertEqual(published[0][0].actions, ())
                self.assertEqual(published[-1][0].title, terminal)
                self.assertTrue(published[-1][1]["terminal"])

    def test_changed_execution_rules_reject_before_cloud_access(self):
        frozen = OrganizeRules()
        cases = (
            (replace(frozen, small_file_mb=100), 50 * 1024**2, "小文件过滤阈值"),
            (replace(frozen, small_file_mb=100), 0, "大小未知"),
            (replace(frozen, target_dir_id="other"), 200 * 1024**2, "归档目标目录"),
            (replace(frozen, conflict_strategy=3), 200 * 1024**2, "文件覆盖策略"),
        )
        for current, size, reason in cases:
            with self.subTest(reason=reason):
                group = self._group()
                group["files"][0]["size"] = size
                token = create_confirmation_actions(group, frozen, chat_id="100")[0].callback_data.split(":")[1]
                organize_confirmations_repo.claim_organize_confirmation(token, chat_id="100", selected_index=0)
                row = organize_confirmations_repo.claim_queued_organize_confirmation(token)
                assert row is not None
                payload = json.loads(row["payload_json"])
                with patch.object(OrganizeRules, "from_config", return_value=current), patch.object(
                    confirmation_module, "GuangYaClient",
                ) as cloud, patch.object(confirmation_module, "_dispatch_due_confirmation_delivery", return_value=True):
                    with self.assertRaisesRegex(DirectoryScrapeConflictError, reason):
                        confirmation_module._execute_guangya_confirmation(
                            token, payload, payload["candidates"][0], selected_index=0, chat_id="100",
                        )
                cloud.assert_not_called()
                row = organize_confirmations_repo.get_organize_confirmation(token)
                assert row is not None
                self.assertEqual(row["status"], "failed")
                self.assertIn(reason, row["error"])

    def test_worker_preserves_preview_checks_and_settles_post_action_receipts(self):
        self.enterContext(patch.object(notification_center, "allows_notification", return_value=True))
        self.enterContext(patch.object(notification_center, "wake_telegram_notification_dispatcher"))
        self.enterContext(patch.object(
            notification_center, "edit_event_result", return_value=TelegramSendResult(ok=True, message_id=77),
        ))
        send = self.enterContext(patch.object(notification_center, "send_event_result"))
        for outcome, strm_status, media_refresh, partial in (
            ("queued", "已排队", "等待 STRM 完成", False),
            ("fast", "完成", "Jellyfin 请求已受理", False),
            ("disabled", "未启用", "未触发", False),
            ("no_changes", "无变更", "未触发", False),
            ("rejected", "启动失败", "未触发", True),
            ("skipped_return", "已跳过", "未触发", False),
            ("rejected_return", "启动失败", "未触发", True),
            ("missing", "回执缺失", "状态未知", True),
            ("missing_scheduler", "回执缺失", "状态未知", True),
            ("raised", "启动失败", "未触发", True),
        ):
            with self.subTest(outcome=outcome):
                self._assert_worker_post_actions(outcome, strm_status, media_refresh, partial)
        send.assert_not_called()

    def _assert_worker_post_actions(self, outcome, strm_status, media_refresh, partial):
        rules = OrganizeRules(link_strm=outcome != "disabled", notify_enabled=True, library_notify=True)
        current_rules = replace(rules, small_file_mb=100)
        group = self._group()
        file_id = f"file-{outcome}"
        moved = int(outcome != "no_changes")
        group["files"][0]["file_id"] = file_id
        group["files"][0]["size"] = 128 * 1024**2
        group["files"][0]["recognition_parent_path"] = "下载/长瀞同学 2nd Attack"
        group["candidates"].append({
            "tmdb_id": "999999", "media_type": "tv",
            "title": "错误候选", "year": "2020", "score": 0.7,
            "support": 1,
        })
        actions = create_confirmation_actions(
            group, rules, source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        organize_confirmations_repo.bind_organize_confirmation_message(token, chat_id="100", message_id=77)
        callbacks = []
        manager = SimpleNamespace(
            start_operation=lambda _name, _reference, callback: (
                callbacks.append(callback) or {"ok": True, "task_id": "task-1"}
            )
        )
        calls: list[object] = []
        post_action_kwargs = []
        initial_cards = []
        settled_snapshot = None

        def current_card():
            snapshot = notification_center.get_notification_thread_snapshot(
                f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
            )
            assert snapshot is not None
            return snapshot

        def trigger(_source, **_options):
            nonlocal settled_snapshot
            if outcome == "fast":
                self.assertTrue(confirmation_module.update_confirmation_lifecycle_downstream(
                    token, chat_id="100", strm_status="完成", media_refresh="Jellyfin 请求已受理", strm_run_id=2,
                ))
                settled_snapshot = current_card()
            if outcome == "rejected":
                return {"ok": False, "error": "STRM 调度器正在停止"}
            if outcome == "missing_scheduler":
                return None
            return {"ok": True, "queued": True}

        def post_actions(stats, rules, **kwargs):
            nonlocal settled_snapshot
            calls.append("post_actions")
            post_action_kwargs.append(kwargs)
            initial_cards.append(current_card())
            if outcome == "skipped_return":
                stats["strm"] = {"ok": True, "skipped": True}
            elif outcome == "rejected_return":
                stats["strm"] = {"ok": False}
            elif outcome == "raised":
                raise RuntimeError("启动失败测试")
            elif outcome != "missing":
                settings = {"GY_STRM_BASE_URL": "http://media.invalid", "STRM_ROOT": "/tmp/strm"}
                with patch("app.modules.organize.get", side_effect=lambda key, default="": settings.get(key, default)), \
                        patch("app.modules.scheduler.get_scheduler", return_value=SimpleNamespace(trigger=trigger)):
                    Organizer.trigger_post_actions(stats, rules, **kwargs)
                if outcome in {"disabled", "no_changes", "rejected"}:
                    settled_snapshot = current_card()

        class FakeOrganizer:
            trigger_post_actions = staticmethod(post_actions)

            def __init__(self, **_kwargs):
                pass

            def _validate_target_outside_source(self, *_args):
                calls.append("validated")

            def organize(self, *_args, **kwargs):
                calls.append(("organize", kwargs["dry_run"]))
                assert kwargs["source_member_ids"] == frozenset({file_id})
                assert kwargs["group_pipeline"] is False
                plans = [SimpleNamespace(file_id=file_id)]
                return plans, ({"moved": moved} if not kwargs["dry_run"] else {})

        current_file = GuangYaFile(
            file_id, "Nagatoro - 04.mp4", False, size=128 * 1024**2,
            etag="etag-4", parent_id="parent",
        )
        fake_client = SimpleNamespace(file_info=lambda _file_id: current_file)
        fake_match = MatchResult(
            tmdb_id="105556", title="不要欺负我，长瀞同学", year="2021",
            media_type="tv", confidence=1.0, need_confirm=False,
        )
        confirmation_calls = []
        fake_scraper = SimpleNamespace(
            get_detail_with_credits=lambda *_args: {"id": 105556},
            match_from_tmdb=lambda *_args: fake_match,
            confirm=lambda *args, **kwargs: confirmation_calls.append((args, kwargs)),
        )
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ):
            start_confirmation(token, 0, chat_id="100")
        with patch(
            "app.modules.organize_confirmations.OrganizeRules.from_config",
            return_value=current_rules,
        ), patch(
            "app.modules.organize_confirmations.GuangYaClient",
            return_value=fake_client,
        ), patch(
            "app.modules.organize_confirmations.TMDBScraper",
            return_value=fake_scraper,
        ), patch(
            "app.modules.organize_confirmations.FixedMatchScraper",
            return_value=SimpleNamespace(),
        ), patch(
            "app.modules.organize_confirmations.Organizer", FakeOrganizer,
        ), patch(
            "app.modules.organize_confirmations._cleanup_confirmed_source",
        ) as cleanup, patch(
            "app.modules.organize_confirmations.get", return_value="8",
        ):
            result = callbacks[0]()
        cleanup.assert_called_once()
        self.assertEqual(cleanup.call_args.args[0]["source_parent_id"], "parent")
        self.assertEqual(cleanup.call_args.args[2], current_rules)
        self.assertEqual(result["stats"]["moved"], moved)
        if outcome == "queued":
            self.assertEqual(result["stats"]["strm"], {"ok": True, "queued": True})
        if outcome == "missing":
            self.assertNotIn("strm", result["stats"])
        self.assertEqual(
            [item for item in calls if isinstance(item, tuple)],
            [("organize", True), ("organize", False)],
        )
        self.assertIn("post_actions", calls)
        self.assertEqual(len(confirmation_calls), 1)
        args, kwargs = confirmation_calls[0]
        self.assertEqual(args[:5], (
            "Nagatoro - 04.mp4", "105556", "不要欺负我，长瀞同学", "2021", "tv"
        ))
        self.assertEqual(kwargs["parent_path"], "下载/长瀞同学 2nd Attack")
        self.assertNotIn("rejected_tmdb_ids", kwargs)
        self.assertFalse(post_action_kwargs[0]["notify_result"])
        self.assertEqual(post_action_kwargs[0]["strm_debounce_seconds"], 8)
        self.assertIn(("STRM 状态", "等待回执 ⏳"), initial_cards[0].event.fields)
        self.assertNotIn("未触发", notifier.render_event(initial_cards[0].event))
        thread_ref = post_action_kwargs[0]["notification_threads"][0]
        self.assertEqual(thread_ref["topic"], "confirmation")
        self.assertEqual(thread_ref["token"], token)
        get_organize_confirmation_result_17 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_17 is not None
        self.assertEqual(get_organize_confirmation_result_17["status"], "completed")
        frozen_file, = json.loads(get_organize_confirmation_result_17["payload_json"])["files"]
        self.assertEqual(frozen_file["recognition_parent_path"], kwargs["parent_path"])
        card = current_card()
        self.assertEqual(card.message_id, 77)
        self.assertGreater(card.revision, initial_cards[0].revision)
        self.assertIn("部分完成" if partial else "人工确认整理完成", str(card.event.title))
        rendered = notifier.render_event(card.event)
        self.assertNotIn("等待回执", rendered)
        self.assertIn(strm_status, rendered)
        self.assertIn(media_refresh, rendered)
        if outcome == "rejected":
            self.assertIn("STRM 调度器正在停止", rendered)
        if outcome == "rejected_return":
            self.assertIn("STRM 联动未受理", rendered)
        receipt = json.loads(get_organize_confirmation_result_17["result_json"])["_downstream"]
        self.assertEqual((receipt["strm"], receipt["media_refresh"], receipt["partial"]), (
            strm_status, media_refresh, partial,
        ))
        if settled_snapshot is not None:
            self.assertEqual(card, settled_snapshot)

    def test_worker_rejects_fixed_candidate_that_still_needs_confirmation(self):
        rules = OrganizeRules()
        token, callback = self._capture_confirmation_worker()
        current_file = GuangYaFile(
            "file-4", "Nagatoro - 04.mp4", False, size=104,
            etag="etag-4", parent_id="parent",
        )
        fake_client = SimpleNamespace(file_info=lambda _file_id: current_file)
        fake_match = MatchResult(
            tmdb_id="105556", title="不要欺负我，长瀞同学", year="2021",
            media_type="tv", confidence=1.0, need_confirm=False,
        )
        fake_scraper = SimpleNamespace()
        calls = []

        class FakeOrganizer:
            def __init__(self, **_kwargs):
                pass

            def _validate_target_outside_source(self, *_args):
                pass

            def organize(self, *_args, **kwargs):
                calls.append(kwargs["dry_run"])
                if not kwargs["dry_run"]:
                    raise AssertionError("未解决的确认预览不得进入真实写入")
                return [SimpleNamespace(file_id="file-4")], {
                    "need_confirm": 1,
                    "confirmations": ["文件集号超出 TMDB 记录范围"],
                }

        published = []
        with patch(
            "app.modules.organize_confirmations.OrganizeRules.from_config",
            return_value=rules,
        ), patch(
            "app.modules.organize_confirmations.GuangYaClient",
            return_value=fake_client,
        ), patch(
            "app.modules.organize_confirmations._resolve_guangya_confirmation_candidate",
            return_value=(fake_scraper, fake_match, {"id": 105556}, "tmdb"),
        ), patch(
            "app.modules.organize_confirmations.FixedMatchScraper",
            return_value=SimpleNamespace(),
        ), patch(
            "app.modules.organize_confirmations.Organizer", FakeOrganizer,
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ):
            with self.assertRaisesRegex(
                DirectoryScrapeConflictError, "仍有 1 个文件无法完成安全规划",
            ):
                callback()

        row = organize_confirmations_repo.get_organize_confirmation(token)
        self.assertEqual(calls, [True])
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertIn("文件集号超出 TMDB 记录范围", row["error"])
        self.assertIn("确认整理失败", published[-1].title)

    def test_snapshot_conflict_is_terminal_and_requires_new_scan(self):
        rules = OrganizeRules()
        actions = create_confirmation_actions(
            self._group(), rules, source_name="下载", chat_id="100"
        )
        token = actions[0].callback_data.split(":")[1]
        callbacks = []
        manager = SimpleNamespace(
            start_operation=lambda _name, _reference, callback: (
                callbacks.append(callback) or {"ok": True, "task_id": "task-1"}
            )
        )
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ):
            start_confirmation(token, 0, chat_id="100")
        missing_client = SimpleNamespace(file_info=lambda _file_id: None)
        published = []
        with patch(
            "app.modules.organize_confirmations.OrganizeRules.from_config",
            return_value=rules,
        ), patch(
            "app.modules.organize_confirmations.GuangYaClient",
            return_value=missing_client,
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ):
            with self.assertRaisesRegex(Exception, "已不存在"):
                callbacks[0]()
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        event = published[-1]
        self.assertIn("重新执行整理生成新候选", event.footer)
        self.assertEqual(event.actions, ())

    def test_confirmation_event_uses_relaxed_episode_summary_layout(self):
        event = confirmation_event(
            "⚠️ 发现需要确认的媒体",
            {
                "媒体": "不要欺负我，长瀞同学",
                "剧集": "第 2 季 · E04 · 共 1 个视频",
                "来源": "下载/长瀞同学 2nd Attack",
            },
            self._group(),
            OrganizeRules(),
            source_name="下载",
            chat_id="100",
        )

        rendered = notifier.render_event(event)
        self.assertEqual(event.layout, "relaxed")
        self.assertIn("- <b>📺 剧集：</b> 第 2 季 · E04 · 共 1 个视频", rendered)
        self.assertIn("ℹ️ 需要人工确认\n\n请选择候选继续整理，或跳过此组。", rendered)
        self.assertIn("TMDB 105556 · 剧集 · 动漫 · 匹配 88% · 支持 1 个文件", rendered)
        self.assertIn("不要欺负我，长瀞同学 (2021)", rendered)
        self.assertIn("TMDB 105556", str(event.actions[0].label))
        self.assertTrue(str(event.actions[0].label).startswith("1  "))

    def test_task_notification_groups_episodes_and_keeps_confirmation_card_separate(self):
        group = self._group()
        stats = {
            "task_id": "task-grouped", "total": 3, "moved": 2,
            "need_confirm": 1, "skipped": 0, "failed": 0,
            "metadata_moved": 0,
            "media_items": [
                {"tmdb_id": "105556", "media_type": "tv",
                 "title": "不要欺负我，长瀞同学", "year": "2021",
                 "season": 2, "episode": 1},
                {"tmdb_id": "105556", "media_type": "tv",
                 "title": "不要欺负我，长瀞同学", "year": "2021",
                 "season": 2, "episode": 9},
            ],
            "confirmation_groups": [group],
        }
        summaries = []
        confirmations = []
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: summaries.append(event) or True,
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                confirmations.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ):
            self.assertTrue(Organizer.notify_task_results(
                stats, OrganizeRules(), source_name="2 个源目录", chat_id="100"
            ))

        self.assertEqual(len(summaries), 1)
        self.assertEqual(len(confirmations), 1)
        summary = summaries[0]
        self.assertTrue(any("S02" in line and "E01" in line and "E09" in line for line in summary.lines))
        self.assertIn(("人工确认", "1 个文件 / 1 组候选卡"), summary.fields)
        event = confirmations[0]
        self.assertEqual(event.title, "⚠️ 待确认媒体 1/1")
        self.assertIn(("剧集", "第 2 季 · E04 · 共 1 个视频"), event.fields)
        self.assertTrue(event.actions)
        token = event.actions[0].callback_data.split(":")[1]
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        payload = json.loads(row["payload_json"])
        self.assertEqual(row["organize_task_id"], "task-grouped")
        self.assertEqual(payload["organize_rollup"]["actionable_groups"], 1)
        self.assertEqual(payload["organize_rollup"]["actionable_files"], 1)

    def test_single_group_without_candidates_delivers_whole_show_web_correction_guide(self):
        group = self._group()
        group.update(
            reason="未找到可用元数据", candidates=[], files=[
                {**group["files"][0], "file_id": f"video-{episode}",
                 "name": f"Nagatoro - {episode:02d}.mp4", "episode": episode}
                for episode in range(1, 9)
            ],
        )
        with patch("app.agent.feature_gate.recognition_review_enabled", return_value=True), patch.object(
            notification_center, "allows_notification", return_value=True,
        ), patch.object(notification_center, "wake_telegram_notification_dispatcher"), patch.object(
            notification_center, "send_event_result", return_value=TelegramSendResult(True, message_id=77),
        ) as sender:
            self.assertTrue(Organizer.notify_task_confirmations(
                {"task_id": "single-uncatalogued-series", "confirmation_groups": [group]},
                OrganizeRules(notify_enabled=True, library_notify=True), chat_id="100",
            ))

        sender.assert_called_once()
        event = sender.call_args.args[0]
        self.assertEqual(event.title, "⚠️ 待确认媒体 1/1")
        self.assertIn(("剧集", "第 2 季 · E01–E08 · 共 8 个视频"), event.fields)
        self.assertIn("整理日志 → 批量审阅光鸭待确认", str(event.footer))
        self.assertIn("Agent 只读复核", str(event.footer))
        self.assertIn("查找候选", str(event.footer))
        self.assertIn("纠正识别", str(event.footer))
        self.assertIn("整组文件", str(event.footer))
        self.assertNotIn("请选择候选", str(event.footer))
        skip_action, = event.actions
        self.assertEqual(skip_action.label, "跳过此组")
        token = skip_action.callback_data.split(":")[1]
        self.assertEqual(skip_action.callback_data, f"orgc:{token}:skip")
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["review_status"], "pending")
        payload = json.loads(row["payload_json"])
        self.assertNotIn("_confirmation_batch", payload)
        self.assertIs(payload.get("review_only"), True)
        self.assertIs(payload.get("discover_candidates"), True)
        self.assertNotIn("_batch_auto_confirm", payload)
        snapshot = notification_center.get_notification_thread_snapshot(
            f"confirmation:{token}", topic=NotificationTopic.CONFIRMATION, chat_id="100",
        )
        assert snapshot is not None
        self.assertEqual(snapshot.message_id, 77)

    def test_directory_notification_creates_clickable_candidate_event(self):
        group = self._group()
        stats = {
            "task_id": "directory-confirmation",
            "directories": {group["directory"]: {
                "total": 1, "moved": 0, "metadata_moved": 0,
                "skipped": 0, "need_confirm": 1, "failed": 0,
            }},
            "confirmation_groups": [group], "media_items": [],
        }
        summaries = []
        confirmations = []
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: summaries.append(event) or True,
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                confirmations.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ):
            Organizer.notify_directory_results(
                stats, OrganizeRules(), source_name="下载", chat_id="100"
            )
        self.assertEqual(len(summaries), 1)
        self.assertEqual(len(confirmations), 1)
        event = confirmations[0]
        self.assertEqual(event.title, "⚠️ 待确认媒体 1/1")
        self.assertEqual(event.layout, "relaxed")
        self.assertIn(("剧集", "第 2 季 · E04 · 共 1 个视频"), event.fields)
        self.assertEqual(len(event.actions), 2)
        token = event.actions[0].callback_data.split(":")[1]
        row = organize_confirmations_repo.get_organize_confirmation(token)
        assert row is not None
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["organize_task_id"], "directory-confirmation")


class LocalMediaConfirmationTests(IsolatedDatabaseTestCase):
    def _inspect_task(self, owner, task_id, digest="digest-1"):
        self.assertEqual((owner, task_id), ("admin", self.task_id))
        return {"digest": digest}

    def setUp(self):
        stop_confirmation_dispatcher()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_confirmations")
            conn.execute("DELETE FROM download_requests")
            conn.execute("DELETE FROM local_media_tasks")
            conn.execute("DELETE FROM local_media_sources")
        self.source_id = local_media_repo.create_local_media_source(
            name="本地下载",
            qb_profile="",
            qb_path_prefix="",
            local_root="/downloads",
            owner="admin",
        )
        self.task_id, _created = local_media_repo.admit_local_media_task(
            self.source_id,
            "",
            "/downloads/Movie.2026.mkv",
            owner="admin",
            trigger="scan",
        )
        local_media_repo.update_local_media_task(
            self.task_id,
            owner="admin",
            status="requires_manual",
            snapshot_digest="digest-1",
            error="匹配置信度不足",
        )

    def tearDown(self):
        stop_confirmation_dispatcher()

    def _context(self):
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        preview = {
            "reason": "匹配置信度不足",
            "snapshot_digest": "digest-1",
            "rules_snapshot": "{}",
            "files": [{"name": "Movie.2026.mkv"}],
            "candidate": {
                "tmdb_id": "101",
                "media_type": "movie",
                "title": "电影甲",
                "year": "2026",
                "confidence": 0.82,
                "provider": "tmdb",
            },
            "candidates": [
                {
                    "tmdb_id": "101",
                    "media_type": "movie",
                    "title": "电影甲",
                    "year": "2026",
                    "score": 0.82,
                    "provider": "tmdb",
                },
                {
                    "tmdb_id": "202",
                    "media_type": "movie",
                    "title": "电影乙",
                    "year": "2025",
                    "score": 0.76,
                    "provider": "tmdb",
                },
            ],
        }
        return task, source, preview

    def _actions(self, *, chat_id="100"):
        task, source, preview = self._context()
        return create_local_media_confirmation_actions(
            task, source, preview, owner="admin", chat_id=chat_id
        )

    def test_local_actions_reuse_orgc_protocol_and_persist_kind(self):
        actions = self._actions()

        self.assertEqual(len(actions), 3)
        self.assertRegex(actions[0].callback_data, r"^orgc:[A-Za-z0-9_-]+:0$")
        token = actions[0].callback_data.split(":")[1]
        get_organize_confirmation_result_18 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_18 is not None
        payload = json.loads(get_organize_confirmation_result_18["payload_json"])
        self.assertEqual(payload["kind"], "local_media")
        self.assertEqual(payload["local_task_id"], self.task_id)
        self.assertEqual(payload["snapshot_digest"], "digest-1")
        self.assertNotIn("/downloads/", json.dumps(payload, ensure_ascii=False))

    def test_payload_without_kind_still_dispatches_to_guangya_executor(self):
        candidate = {"tmdb_id": "1", "media_type": "movie"}
        with patch.object(
            confirmation_module,
            "_execute_guangya_confirmation",
            return_value={"path": "guangya"},
        ) as guangya, patch.object(
            confirmation_module,
            "_execute_local_media_confirmation",
        ) as local:
            result = confirmation_module._execute_confirmation(
                "token", {"version": 1}, candidate, selected_index=0, chat_id="100"
            )

        self.assertEqual(result, {"path": "guangya"})
        guangya.assert_called_once()
        local.assert_not_called()

    def test_local_candidate_executes_through_shared_queue(self):
        request_id, _created = download_requests_repo.create_download_request(
            "local-confirmation-status", "magnet", title="Movie.2026"
        )
        self.assertTrue(download_requests_repo.link_download_request_to_local_media_task(
            request_id, self.task_id, "/downloads/Movie.2026.mkv"
        ))
        local_media_repo.update_local_media_task(
            self.task_id, status="requires_manual", error="匹配置信度不足"
        )
        actions = self._actions()
        token = actions[0].callback_data.split(":")[1]
        callbacks = []
        manager = SimpleNamespace(
            start_operation=lambda _name, _reference, callback: (
                callbacks.append(callback) or {"ok": True, "task_id": "worker-1"}
            )
        )

        def execute(owner, task_id, qb_client=None):
            self.assertEqual(owner, "admin")
            self.assertEqual(task_id, self.task_id)
            self.assertIsNone(qb_client)
            local_media_repo.update_local_media_task(
                task_id, owner=owner, status="completed", completed_at=db.now()
            )
            return {
                "status": "completed", "task_id": task_id,
                "moved": ["/library/Movie.2026.mkv"],
                "deleted_junk": [], "warnings": [],
                "media_refresh_status": "completed",
            }

        scheduler = SimpleNamespace(
            service=SimpleNamespace(
                inspect_task=self._inspect_task,
                execute_task=execute,
            ),
            qb_factory=lambda: self.fail("无 qB 任务时不应创建客户端"),
        )
        published = []
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.local_media_scheduler.get_local_media_scheduler",
            return_value=scheduler,
        ), patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event)
                or NotificationPublishResult(True, delivered=True, status="sent")
            ),
        ):
            queued = start_confirmation(token, 0, chat_id="100")
            worker_result = callbacks[0]()

        self.assertEqual(queued["status"], "running")
        self.assertEqual(worker_result["local_task_id"], self.task_id)
        get_local_media_task_result = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        assert get_local_media_task_result is not None
        self.assertEqual(get_local_media_task_result.status, "completed")
        request = download_requests_repo.get_download_request(request_id)
        assert request is not None
        self.assertEqual(request["local_import_status"], "completed")
        self.assertEqual(request["local_import_error"], "")
        self.assertTrue(request["local_import_completed_at"])
        get_organize_confirmation_result_19 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_19 is not None
        self.assertEqual(get_organize_confirmation_result_19["status"], "completed")
        self.assertIn("本地媒体确认整理完成", published[-1].title)
        self.assertIn(("媒体库刷新", "已刷新 🎯"), published[-1].fields)

    def test_local_confirmation_failure_settles_linked_download_request(self):
        request_id, _created = download_requests_repo.create_download_request(
            "local-confirmation-failure", "magnet", title="Movie.2026"
        )
        self.assertTrue(download_requests_repo.link_download_request_to_local_media_task(
            request_id, self.task_id, "/downloads/Movie.2026.mkv"
        ))
        local_media_repo.update_local_media_task(
            self.task_id, status="requires_manual", error="匹配置信度不足"
        )
        actions = self._actions()
        token = actions[0].callback_data.split(":")[1]
        callbacks = []
        manager = SimpleNamespace(
            start_operation=lambda _name, _reference, callback: (
                callbacks.append(callback) or {"ok": True, "task_id": "worker-1"}
            )
        )
        scheduler = SimpleNamespace(
            service=SimpleNamespace(
                inspect_task=self._inspect_task,
                execute_task=lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    RuntimeError("归档写入失败")
                ),
            ),
            qb_factory=lambda: self.fail("无 qB 任务时不应创建客户端"),
        )
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.local_media_scheduler.get_local_media_scheduler",
            return_value=scheduler,
        ), patch(
            "app.modules.organize_confirmations.publish_confirmation_event", return_value=True
        ):
            start_confirmation(token, 0, chat_id="100")
            with self.assertRaisesRegex(RuntimeError, "归档写入失败"):
                callbacks[0]()

        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        request = download_requests_repo.get_download_request(request_id)
        assert task is not None
        self.assertEqual(task.status, "failed")
        assert request is not None
        self.assertEqual(request["local_import_status"], "failed")
        self.assertIn("归档写入失败", request["local_import_error"] or "")
        get_organize_confirmation_result_20 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_20 is not None
        self.assertEqual(get_organize_confirmation_result_20["status"], "failed")

    def test_changed_local_snapshot_fails_without_claiming_task(self):
        actions = self._actions()
        token = actions[0].callback_data.split(":")[1]
        callbacks = []
        manager = SimpleNamespace(
            start_operation=lambda _name, _reference, callback: (
                callbacks.append(callback) or {"ok": True, "task_id": "worker-1"}
            )
        )
        scheduler = SimpleNamespace(
            service=SimpleNamespace(
                inspect_task=lambda owner, task_id: self._inspect_task(owner, task_id, "changed"),
                execute_task=lambda *_args, **_kwargs: self.fail("快照变化后不得执行"),
            ),
            qb_factory=lambda: self.fail("不得创建 qB 客户端"),
        )
        with patch(
            "app.modules.organize_tasks.get_organize_manager", return_value=manager
        ), patch(
            "app.modules.local_media_scheduler.get_local_media_scheduler",
            return_value=scheduler,
        ), patch(
            "app.modules.organize_confirmations.publish_confirmation_event", return_value=True
        ):
            start_confirmation(token, 0, chat_id="100")
            with self.assertRaisesRegex(ValueError, "源文件在通知后发生变化"):
                callbacks[0]()

        get_local_media_task_result_2 = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        assert get_local_media_task_result_2 is not None
        self.assertEqual(
            get_local_media_task_result_2.status,
            "requires_manual",
        )
        get_organize_confirmation_result_21 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_21 is not None
        self.assertEqual(get_organize_confirmation_result_21["status"], "failed")

    def test_cancel_local_confirmation_leaves_task_for_web_review(self):
        actions = self._actions()
        token = actions[0].callback_data.split(":")[1]

        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event", return_value=True
        ):
            cancel_confirmation(token, chat_id="100")

        get_organize_confirmation_result_22 = organize_confirmations_repo.get_organize_confirmation(token)
        assert get_organize_confirmation_result_22 is not None
        self.assertEqual(get_organize_confirmation_result_22["status"], "cancelled")
        get_local_media_task_result_3 = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        assert get_local_media_task_result_3 is not None
        self.assertEqual(
            get_local_media_task_result_3.status,
            "requires_manual",
        )


class NotificationActionTests(unittest.TestCase):
    class TelegramPhotoRejected(RuntimeError):
        result_json = {
            "error_code": 400,
            "description": "Bad Request: failed to get HTTP URL content",
        }

    class FakeBot:
        def __init__(self):
            self.messages = []
            self.photos = []
            self.fail_photo = False

        def send_message(self, chat_id, text, **kwargs):
            self.messages.append((chat_id, text, kwargs))

        def send_photo(self, chat_id, image_url, **kwargs):
            self.photos.append((chat_id, image_url, kwargs))
            if self.fail_photo:
                raise NotificationActionTests.TelegramPhotoRejected("图片不可用")

    def setUp(self):
        notifier.reset()

    def tearDown(self):
        notifier.reset()

    def test_event_action_is_attached_to_last_message(self):
        bot = self.FakeBot()
        notifier._bot = cast(TeleBot, bot)
        notifier._chat_id = "100"
        notifier._initialized = True
        event = notifier.NotificationEvent(
            "待确认",
            actions=(notifier.NotificationAction("候选 A", "orgc:token:0"),),
        )
        self.assertTrue(notifier.send_event_result(event).ok)
        markup = bot.messages[-1][2]["reply_markup"]
        button = markup.keyboard[0][0]
        self.assertEqual(button.text, "候选 A")
        self.assertEqual(button.callback_data, "orgc:token:0")


    def test_photo_fallback_keeps_action_markup(self):
        bot = self.FakeBot()
        bot.fail_photo = True
        notifier._bot = cast(TeleBot, bot)
        notifier._chat_id = "100"
        notifier._initialized = True
        event = notifier.NotificationEvent(
            "待确认",
            image_url="https://example.invalid/poster.jpg",
            actions=(notifier.NotificationAction("候选 A", "orgc:token:0"),),
        )
        self.assertTrue(notifier.send_event_result(event).ok)
        markup = bot.messages[-1][2]["reply_markup"]
        self.assertEqual(markup.keyboard[0][0].callback_data, "orgc:token:0")

    def test_invalid_actions_do_not_create_empty_markup(self):
        event = notifier.NotificationEvent(
            "待确认", actions=(notifier.NotificationAction("", ""),)
        )
        self.assertIsNone(notifier._event_markup(event))


    def test_callback_data_over_telegram_limit_is_ignored(self):
        event = notifier.NotificationEvent(
            "待确认",
            actions=(notifier.NotificationAction("过长", "x" * 65),),
        )
        self.assertIsNone(notifier._event_markup(event))


class TelegramCallbackTests(unittest.TestCase):
    class FakeBot:
        def __init__(self):
            self.answers = []
            self.edits = []

        def answer_callback_query(self, *args, **kwargs):
            self.answers.append((args, kwargs))

        def edit_message_text(self, *args, **kwargs):
            self.edits.append((args, kwargs))

    def test_callback_only_acknowledges_selection_and_never_overwrites_notification(self):
        from app.bot.handlers import _handle_organize_confirmation_callback

        bot = self.FakeBot()
        call = SimpleNamespace(
            id="callback", data="orgc:token:0",
            from_user=SimpleNamespace(id=9),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=100), message_id=77,
            ),
        )
        result = {
            "task_id": "task-1", "file_count": 11,
            "status": "queued", "queue_position": 2,
            "scope_summary": "第 2 季 · E13 · 共 11 个视频",
            "source_name": "1/待确认目录",
            "media_type": "tv",
            "candidate": {
                "tmdb_id": "105556", "title": "不要欺负我，长瀞同学",
                "year": "2021", "media_type": "tv",
            },
        }
        with patch(
            "app.repositories.organize_confirmations.bind_organize_confirmation_message"
        ) as bind_mock, patch(
            "app.modules.organize_confirmations.start_confirmation", return_value=result
        ):
            _handle_organize_confirmation_callback(bot, call)
        bind_mock.assert_called_once_with("token", chat_id="100", message_id=77)
        self.assertEqual(bot.answers[0][0][1], "已加入整理队列")
        self.assertEqual(bot.edits, [])

    def test_callback_reports_fast_terminal_outcome_without_direct_edit(self):
        from app.bot.handlers import _handle_organize_confirmation_callback

        for status, expected in (("completed", "该任务已完成"), ("failed", "整理失败，请查看结果卡中的原因")):
            with self.subTest(status=status):
                bot = self.FakeBot()
                call = SimpleNamespace(
                    id="callback", data="orgc:token:0", from_user=SimpleNamespace(id=9),
                    message=SimpleNamespace(chat=SimpleNamespace(id=100), message_id=77),
                )
                with patch("app.repositories.organize_confirmations.bind_organize_confirmation_message"), patch.object(
                    confirmation_module, "start_confirmation", return_value={"status": status},
                ):
                    _handle_organize_confirmation_callback(bot, call)
                self.assertEqual(bot.answers[0][0][1], expected)
                self.assertEqual(bot.edits, [])


    def test_skip_callback_finishes_pending_group(self):
        from app.bot.handlers import _handle_organize_confirmation_callback

        bot = self.FakeBot()
        call = SimpleNamespace(
            id="callback", data="orgc:token:skip",
            from_user=SimpleNamespace(id=9),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=100), message_id=77,
            ),
        )
        with patch(
            "app.modules.organize_confirmations.skip_confirmation",
            return_value={"skipped": True, "directory": "/待确认"},
        ) as skip_mock:
            _handle_organize_confirmation_callback(bot, call)

        skip_mock.assert_called_once_with(
            "token", chat_id="100", message_id=77,
        )
        self.assertEqual(bot.answers[0][0][1], "已跳过，本次待确认结束")
        self.assertEqual(bot.edits, [])

    def test_cancel_callback_uses_persisted_receipt_instead_of_direct_edit(self):
        from app.bot.handlers import _handle_organize_confirmation_callback

        bot = self.FakeBot()
        call = SimpleNamespace(
            id="callback", data="orgc:token:cancel",
            from_user=SimpleNamespace(id=9),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=100), message_id=77,
            ),
        )
        with patch(
            "app.modules.organize_confirmations.cancel_confirmation",
            return_value={"cancelled": True, "directory": "/待确认"},
        ) as cancel_mock:
            _handle_organize_confirmation_callback(bot, call)

        cancel_mock.assert_called_once_with(
            "token", chat_id="100", message_id=77
        )
        self.assertEqual(bot.answers[0][0][1], "已保留待确认文件")
        self.assertEqual(bot.edits, [])

    def test_authorized_group_callback_starts_bound_confirmation(self):
        from app.bot.handlers import _handle_organize_confirmation_callback

        bot = self.FakeBot()
        call = SimpleNamespace(
            id="callback", data="orgc:token:0",
            from_user=SimpleNamespace(id=9),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=-100, type="supergroup"), message_id=77,
            ),
        )
        result = {
            "task_id": "task-1", "file_count": 1, "status": "running",
            "scope_summary": "E01 · 共 1 个视频", "source_name": "下载",
            "media_type": "tv",
            "candidate": {
                "tmdb_id": "105556", "title": "不要欺负我，长瀞同学",
                "year": "2021", "media_type": "tv",
            },
        }
        with patch(
            "app.repositories.organize_confirmations.bind_organize_confirmation_message"
        ) as bind_mock, patch(
            "app.modules.organize_confirmations.start_confirmation", return_value=result
        ) as start_mock:
            _handle_organize_confirmation_callback(bot, call)
        bind_mock.assert_called_once_with("token", chat_id="-100", message_id=77)
        start_mock.assert_called_once_with("token", 0, chat_id="-100")
        self.assertEqual(bot.answers[0][0][1], "已开始确认整理")
        self.assertEqual(bot.edits, [])



if __name__ == "__main__":
    unittest.main()
