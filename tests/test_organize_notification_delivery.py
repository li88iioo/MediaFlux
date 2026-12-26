from __future__ import annotations

import json
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import database as db
from app.modules import organize_confirmations, telegram_notification_center as center
from app.modules.organize import Organizer, OrganizeRules
from app.modules.organize_results import build_organize_result
from app.modules.telegram_notification_center import (
    NotificationPublishResult,
    NotificationThreadSnapshot,
)
from app.modules.telegram_organize_lifecycle import (
    build_organize_confirmation_rollup,
    build_organize_lifecycle_event,
    publish_organize_lifecycle,
    update_organize_lifecycle_confirmations,
    update_organize_lifecycle_downstream,
)
from app.notifier import NotificationEvent, TelegramSendResult, render_event
from app.repositories import organize_confirmations as confirmations_repo
from app.repositories.organize_history import settle_organize_task_run
from tests.support import IsolatedDatabaseTestCase


def _stats_with_confirmation() -> dict:
    return {
        "task_id": "task-confirmation",
        "total": 1,
        "moved": 0,
        "metadata_moved": 0,
        "need_confirm": 1,
        "skipped": 0,
        "failed": 0,
        "media_items": [],
        "confirmation_groups": [{
            "identity": "待确认剧集",
            "directory": "Season 1",
            "source_name": "来源目录",
            "files": [{"file_id": "file-1", "name": "Show - 01.mkv"}],
            "candidates": [{
                "tmdb_id": "1",
                "title": "候选剧集",
                "media_type": "tv",
                "score": 0.9,
            }],
        }],
    }


def _accepted() -> NotificationPublishResult:
    return NotificationPublishResult(True, delivered=True, status="sent")


class OrganizeNotificationDeliveryTests(IsolatedDatabaseTestCase):
    def test_skipped_handoff_never_advertises_a_queue(self) -> None:
        for reason in ("无变更", "未启用", "已跳过"):
            stats = _stats_with_confirmation()
            stats["strm"] = {"ok": True, "skipped": True, "reason": reason}
            with self.subTest(reason=reason), patch(
                "app.modules.telegram_organize_lifecycle.publish_notification_thread",
                return_value=_accepted(),
            ) as publish, patch("app.modules.organize_confirmations.publish_confirmation_event", return_value=True):
                self.assertTrue(Organizer.notify_task_results(stats, OrganizeRules(), chat_id="100"))
                event = publish.call_args.args[1]
                self.assertIn(("STRM", reason), event.fields)
                self.assertIn(("媒体库", "未触发"), event.fields)
                self.assertNotEqual(event.state, "queued")

    def test_recycled_duplicate_is_completed_but_unrecycled_skip_stays_attention(self) -> None:
        for skipped in (1, 2):
            with self.subTest(skipped=skipped):
                stats = {"total": skipped, "skipped": skipped, "duplicate_recycled": 1}
                event = build_organize_lifecycle_event(
                    stats, source_name="来源", strm_status="未启用", media_refresh="未触发",
                )
                self.assertEqual(event.state, "completed" if skipped == 1 else "partial")
                self.assertIn("同版本已回收 1", str(dict(event.fields)["整理"]))
                baseline = build_organize_confirmation_rollup(stats)
                self.assertEqual(baseline["skipped"], skipped - 1)
                self.assertEqual(baseline["duplicate_recycled"], 1)

    @staticmethod
    def _completed_stats(media_items: list[dict]) -> dict:
        return {
            "task_id": "task-media",
            "total": len(media_items),
            "moved": len(media_items),
            "metadata_moved": 0,
            "need_confirm": 0,
            "skipped": 0,
            "failed": 0,
            "media_items": media_items,
            "confirmation_groups": [],
        }

    @staticmethod
    def _capture_lifecycle(stats: dict, events: list, **kwargs):
        events.append(build_organize_lifecycle_event(
            stats,
            source_name=str(kwargs.get("source_name") or ""),
            strm_status=str(kwargs.get("strm_status") or ""),
            media_refresh=str(kwargs.get("media_refresh") or ""),
        ))
        return _accepted()

    def test_directory_and_post_action_summary_reuse_one_thread(self) -> None:
        calls = []
        stats = self._completed_stats([{
            "title": "超能立方",
            "year": "2025",
            "media_type": "tv",
            "tmdb_id": "279182",
            "season": 1,
            "episode": 1,
        }])
        stats.pop("task_id", None)
        rules = OrganizeRules(link_strm=True)

        with patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda key, event, **kwargs: calls.append(
                (key, event, kwargs)
            ) or _accepted(),
        ):
            Organizer.notify_directory_results(
                stats, rules, source_name="超能立方", chat_id="100",
            )
            stats["strm"] = {"ok": True, "message": "STRM 同步任务已启动"}
            Organizer._publish_or_update_task_summary(
                stats, rules, source_name="超能立方", chat_id="100",
            )

        self.assertEqual(len(calls), 2)
        self.assertTrue(str(stats["task_id"]).startswith("directory-"))
        self.assertEqual(calls[0][0], calls[1][0])
        self.assertNotIn("legacy-", calls[1][0])
        self.assertIn(("STRM", "等待后处理"), calls[0][1].fields)
        self.assertIn(("STRM", "已排队"), calls[1][1].fields)

    def test_post_action_update_preserves_existing_confirmation_summary(self) -> None:
        stats = _stats_with_confirmation()
        stats["strm"] = {"ok": True}
        with patch(
            "app.modules.telegram_organize_lifecycle.update_organize_lifecycle_downstream",
            return_value=_accepted(),
        ) as update, patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle"
        ) as publish:
            Organizer._publish_or_update_task_summary(
                stats, OrganizeRules(), source_name="来源", chat_id="100",
            )

        update.assert_called_once()
        publish.assert_not_called()

    def test_post_action_fallback_keeps_actionable_confirmation_counts(self) -> None:
        stats = _stats_with_confirmation()
        group = stats["confirmation_groups"][0]
        group["source_parent_id"] = "parent-1"
        group["files"][0].update({"parent_id": "parent-1", "size": 1})
        published = []
        with patch(
            "app.modules.telegram_organize_lifecycle.update_organize_lifecycle_downstream",
            return_value=NotificationPublishResult(False, status="missing_thread"),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            side_effect=lambda _task_id, payload, **_kwargs: (
                published.append(payload) or _accepted()
            ),
        ):
            Organizer._publish_or_update_task_summary(
                stats, OrganizeRules(), source_name="来源", chat_id="100",
            )

        self.assertEqual(len(published), 1)
        projection = published[0]
        self.assertEqual(
            projection["notification_actionable_confirmation_files"], 1
        )
        self.assertEqual(
            projection["notification_actionable_confirmation_groups"], 1
        )
        self.assertEqual(
            projection["notification_candidate_confirmation_groups"], 1
        )

    def test_skipped_directory_never_claims_strm_is_waiting(self) -> None:
        calls = []
        stats = self._completed_stats([])
        stats.update({"total": 1, "moved": 0, "skipped": 1})

        with patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda key, event, **kwargs: calls.append(event) or _accepted(),
        ):
            Organizer.notify_directory_results(
                stats, OrganizeRules(link_strm=True), source_name="暗芝居", chat_id="100",
            )

        self.assertEqual(len(calls), 1)
        self.assertIn(("STRM", "未启用或无变更"), calls[0].fields)
        self.assertIn(("媒体库", "未触发"), calls[0].fields)

    def test_unknown_state_survives_outbox_without_inference_from_strm_text(self) -> None:
        event = NotificationEvent(
            "整理完成",
            fields=(("STRM", "完成"),),
            state="future-state",
        )
        restored = center.deserialize_notification_event(center.serialize_notification_event(event))
        self.assertEqual(restored.state, "future-state")

    def test_lifecycle_builder_sets_machine_state(self) -> None:
        pending = build_organize_lifecycle_event(
            self._completed_stats([]),
            source_name="来源",
            strm_status="已排队",
        )
        completed = build_organize_lifecycle_event(
            self._completed_stats([]),
            source_name="来源",
            strm_status="未启用",
            media_refresh="未触发",
        )
        self.assertEqual(pending.state, "queued")
        self.assertEqual(completed.state, "completed")

    def test_confirmation_only_task_uses_waiting_title(self) -> None:
        stats = _stats_with_confirmation()
        stats.update({
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
            "notification_candidate_confirmation_groups": 1,
        })

        event = build_organize_lifecycle_event(
            stats,
            source_name="来源",
            strm_status="完成",
            media_refresh="Jellyfin 已刷新",
        )

        self.assertEqual(event.title, "⏳ 光鸭整理等待人工确认")
        self.assertEqual(event.state, "partial")

    def test_confirmation_rollup_promotes_summary_to_success(self) -> None:
        stats = _stats_with_confirmation()
        stats.update({
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
        })
        previous = build_organize_lifecycle_event(
            stats,
            source_name="来源",
            strm_status="完成",
            media_refresh="Jellyfin 已刷新",
        )
        published = []
        with patch(
            "app.modules.telegram_organize_lifecycle.get_notification_thread_snapshot",
            return_value=SimpleNamespace(event=previous, revision=1),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event) or _accepted()
            ),
        ):
            result = update_organize_lifecycle_confirmations(
                "task-confirmation",
                chat_id="100",
                baseline=build_organize_confirmation_rollup(stats),
                outcomes={
                    "groups": 1, "resolved_files": 1, "moved": 1,
                    "metadata": 0, "skipped": 0, "failed": 0, "expired": 0,
                },
            )

        self.assertTrue(result)
        event = published[-1]
        self.assertEqual(event.title, "✅ 光鸭整理完成")
        self.assertEqual(event.state, "completed")
        self.assertIn(("整理", "视频 1 · 入库 1"), event.fields)
        self.assertIn(("人工确认", "已处理 1 / 1 组 · 入库 1 个视频"), event.fields)
        self.assertIn("已全部完成", event.footer)

    def test_confirmation_rollup_distinguishes_groups_from_video_counts(self) -> None:
        stats = {
            "total": 211, "moved": 101, "need_confirm": 28,
            "skipped": 82, "failed": 0,
            "notification_actionable_confirmation_files": 28,
            "notification_actionable_confirmation_groups": 15,
        }
        previous = build_organize_lifecycle_event(
            stats, source_name="5 个源目录", strm_status="完成",
            media_refresh="Jellyfin 已排队",
        )
        with patch(
            "app.modules.telegram_organize_lifecycle.get_notification_thread_snapshot",
            return_value=SimpleNamespace(event=previous, revision=1),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            return_value=_accepted(),
        ) as publish:
            update_organize_lifecycle_confirmations(
                "task-batch", chat_id="100",
                baseline=build_organize_confirmation_rollup(stats),
                outcomes={
                    "groups": 15, "resolved_files": 28,
                    "failed": 23, "skipped": 5,
                },
            )
        event = publish.call_args.args[1]
        self.assertEqual(event.state, "partial")
        self.assertIn(("整理", "视频 211 · 入库 101 · 跳过 87 · 失败 23"), event.fields)
        self.assertIn(("人工确认", "已处理 15 / 15 组 · 跳过 5 个视频 · 失败 23 个视频"), event.fields)

    def test_successful_rollup_removes_stale_pending_inventory_status(self) -> None:
        stats = _stats_with_confirmation()
        stats.update({
            "total": 2,
            "moved": 1,
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
            "media_items": [{
                "title": "将夜",
                "year": "2026",
                "media_type": "tv",
                "tmdb_id": "282136",
                "season": 1,
                "episode": 6,
                "season_total": 20,
                "season_present_episodes": [6],
            }],
        })
        previous = build_organize_lifecycle_event(
            stats,
            source_name="来源",
            strm_status="完成",
            media_refresh="Jellyfin 已刷新",
        )
        self.assertTrue(any(
            "暂不生成最终缺集结论" in str(line) for line in previous.lines
        ))
        previous = replace(previous, lines=(
            f"---\n\n---\n\n{previous.lines[0]}\n\n---\n\n---",
        ))

        published = []
        with patch(
            "app.modules.telegram_organize_lifecycle.get_notification_thread_snapshot",
            return_value=SimpleNamespace(event=previous, revision=1),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event) or _accepted()
            ),
        ):
            update_organize_lifecycle_confirmations(
                "task-confirmation",
                chat_id="100",
                baseline=build_organize_confirmation_rollup(stats),
                outcomes={
                    "groups": 1, "resolved_files": 1, "moved": 1,
                    "metadata": 0, "skipped": 0, "failed": 0, "expired": 0,
                },
            )

        event = published[-1]
        self.assertEqual(event.title, "✅ 光鸭整理完成")
        self.assertFalse(any(
            "暂不生成最终缺集结论" in str(line) for line in event.lines
        ))
        self.assertTrue(any("将夜" in line for line in event.lines))
        self.assertEqual(render_event(event).splitlines().count("---"), 1)

    def test_rollup_rewrites_media_status_to_only_remaining_skip_reason(self) -> None:
        stats = _stats_with_confirmation()
        stats.update({
            "total": 5,
            "moved": 1,
            "skipped": 3,
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
            "media_items": [{
                "title": "仙逆",
                "year": "2023",
                "media_type": "tv",
                "tmdb_id": "223911",
                "season": 1,
                "episode": 156,
                "season_total": 200,
                "season_present_episodes": [156],
            }],
        })
        previous = build_organize_lifecycle_event(
            stats,
            source_name="来源",
            strm_status="完成",
            media_refresh="Jellyfin 已刷新",
        )
        published = []
        with patch(
            "app.modules.telegram_organize_lifecycle.get_notification_thread_snapshot",
            return_value=SimpleNamespace(event=previous, revision=1),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event) or _accepted()
            ),
        ):
            update_organize_lifecycle_confirmations(
                "task-confirmation",
                chat_id="100",
                baseline=build_organize_confirmation_rollup(stats),
                outcomes={
                    "groups": 1, "resolved_files": 1, "moved": 1,
                    "metadata": 0, "skipped": 0, "failed": 0, "expired": 0,
                },
            )

        event = published[-1]
        status_lines = [
            line
            for block in event.lines
            for line in block.splitlines()
            if "暂不生成最终缺集结论" in str(line)
        ]
        self.assertEqual(event.title, "⚠️ 光鸭整理部分完成")
        self.assertEqual(status_lines, [
            "- ⚠️ 整理状态：本次整理仍有跳过项，暂不生成最终缺集结论",
        ])
        self.assertNotIn("待确认", status_lines[0])

    def test_rollup_keeps_only_unresolved_web_confirmation_reason(self) -> None:
        stats = _stats_with_confirmation()
        stats.update({
            "total": 3,
            "need_confirm": 2,
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
            "media_items": [{
                "title": "将夜",
                "year": "2026",
                "media_type": "tv",
                "tmdb_id": "282136",
                "season": 1,
                "episode": 6,
                "season_total": 20,
                "season_present_episodes": [6],
            }],
        })
        previous = build_organize_lifecycle_event(
            stats,
            source_name="来源",
            strm_status="完成",
            media_refresh="Jellyfin 已刷新",
        )
        published = []
        with patch(
            "app.modules.telegram_organize_lifecycle.get_notification_thread_snapshot",
            return_value=SimpleNamespace(event=previous, revision=1),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event) or _accepted()
            ),
        ):
            update_organize_lifecycle_confirmations(
                "task-confirmation",
                chat_id="100",
                baseline=build_organize_confirmation_rollup(stats),
                outcomes={
                    "groups": 1, "resolved_files": 1, "moved": 1,
                    "metadata": 0, "skipped": 0, "failed": 0, "expired": 0,
                },
            )

        event = published[-1]
        status_lines = [
            line
            for block in event.lines
            for line in block.splitlines()
            if "暂不生成最终缺集结论" in str(line)
        ]
        self.assertEqual(status_lines, [
            "- ⚠️ 整理状态：本次整理仍有待确认项，暂不生成最终缺集结论",
        ])
        self.assertIn(("整理", "视频 3 · 入库 1 · 待确认 1"), event.fields)

    def test_expired_confirmation_rollup_is_explicit_and_terminal(self) -> None:
        stats = _stats_with_confirmation()
        stats.update({
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
        })
        previous = build_organize_lifecycle_event(
            stats,
            source_name="来源",
            strm_status="完成",
            media_refresh="Jellyfin 已刷新",
        )
        published = []
        with patch(
            "app.modules.telegram_organize_lifecycle.get_notification_thread_snapshot",
            return_value=SimpleNamespace(event=previous, revision=1),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event) or _accepted()
            ),
        ):
            update_organize_lifecycle_confirmations(
                "task-confirmation",
                chat_id="100",
                baseline=build_organize_confirmation_rollup(stats),
                outcomes={
                    "groups": 1, "resolved_files": 1, "moved": 0,
                    "metadata": 0, "skipped": 0, "failed": 0, "expired": 1,
                },
            )

        event = published[-1]
        self.assertEqual(event.title, "⚠️ 光鸭整理部分完成")
        self.assertEqual(event.state, "partial")
        self.assertIn(("整理", "视频 1 · 过期未处理 1"), event.fields)
        self.assertNotIn("待确认", dict(event.fields)["整理"])
        self.assertIn("文件保持原位", event.footer)

    def test_downstream_success_does_not_hide_pending_confirmation(self) -> None:
        stats = _stats_with_confirmation()
        stats.update({
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
        })
        previous = build_organize_lifecycle_event(
            stats, source_name="来源", strm_status="已排队",
        )
        published = []
        with patch(
            "app.modules.telegram_organize_lifecycle.get_notification_thread_snapshot",
            return_value=SimpleNamespace(event=previous, revision=1),
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_notification_thread",
            side_effect=lambda _key, event, **_kwargs: (
                published.append(event) or _accepted()
            ),
        ):
            update_organize_lifecycle_downstream(
                "task-confirmation",
                chat_id="100",
                strm_status="完成",
                media_refresh="Jellyfin 已刷新",
            )

        event = published[-1]
        self.assertEqual(event.title, "⏳ 光鸭整理等待人工确认")
        self.assertEqual(event.state, "partial")

    def test_task_notification_without_task_id_is_rejected(self) -> None:
        stats = self._completed_stats([])
        stats.pop("task_id")
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle"
        ) as publish:
            self.assertFalse(Organizer.notify_task_results(
                stats, OrganizeRules(), source_name="来源", chat_id="100",
            ))
        publish.assert_not_called()
        self.assertNotIn("task_id", stats)

    def test_single_media_task_uses_one_transaction_message(self) -> None:
        events = []
        stats = self._completed_stats([{
            "title": "流浪地球 2",
            "year": "2023",
            "media_type": "movie",
            "tmdb_id": "533535",
            "filename": "The.Wandering.Earth.II.2023.mkv",
            "backdrop_path": "/backdrop.jpg",
        }])
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            side_effect=lambda task_id, payload, **kwargs: self._capture_lifecycle(
                payload, events, **kwargs,
            ),
        ) as lifecycle, patch(
            "app.modules.organize_confirmations.publish_confirmation_event"
        ) as confirmation:
            result = Organizer.notify_task_results(
                stats, OrganizeRules(), source_name="1 个源目录", chat_id="100",
            )
        self.assertTrue(result)
        lifecycle.assert_called_once()
        confirmation.assert_not_called()
        self.assertEqual(len(events), 1)
        self.assertTrue(any("流浪地球 2" in line for line in events[0].lines))

    def test_multiple_media_task_keeps_single_compact_summary(self) -> None:
        events = []
        stats = self._completed_stats([
            {"title": "电影甲", "year": "2026", "media_type": "movie"},
            {"title": "电影乙", "year": "2026", "media_type": "movie"},
        ])
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            side_effect=lambda task_id, payload, **kwargs: self._capture_lifecycle(
                payload, events, **kwargs,
            ),
        ):
            self.assertTrue(Organizer.notify_task_results(
                stats, OrganizeRules(), source_name="2 个源目录", chat_id="100",
            ))
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0].lines), 2)

    def test_no_candidate_pending_items_do_not_promise_missing_cards(self) -> None:
        events = []
        stats = {
            "task_id": "task-no-candidates", "total": 2, "moved": 0,
            "metadata_moved": 0, "need_confirm": 2, "skipped": 0,
            "failed": 0, "media_items": [],
            "confirmations": ["TMDB 无搜索结果"], "confirmation_groups": [],
        }
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            side_effect=lambda task_id, payload, **kwargs: self._capture_lifecycle(
                payload, events, **kwargs,
            ),
        ), patch(
            "app.modules.organize_confirmations.publish_confirmation_event"
        ) as confirmation:
            self.assertTrue(Organizer.notify_task_results(
                stats, OrganizeRules(), source_name="1 个源目录", chat_id="100",
            ))
        confirmation.assert_not_called()
        self.assertIn(("人工确认", "2 个暂无候选"), events[0].fields)
        self.assertIn("暂无可用候选", events[0].footer)
        self.assertNotIn("按钮卡发送", events[0].footer)

    def test_confirmation_groups_require_safe_snapshot_but_keep_skip_buttons(self) -> None:
        cases = (
            (
                "missing-candidates",
                {"files": [{"file_id": "file-1", "name": "Show.mkv"}], "candidates": []},
                True,
            ),
            (
                "missing-files",
                {"files": [], "candidates": [{"tmdb_id": "1", "media_type": "tv"}]},
                False,
            ),
            (
                "invalid-candidate",
                {
                    "files": [{"file_id": "file-1", "name": "Show.mkv"}],
                    "candidates": [{"tmdb_id": "", "media_type": "tv"}],
                },
                True,
            ),
            (
                "malformed-file",
                {"files": [{}], "candidates": [{"tmdb_id": "1", "media_type": "tv"}]},
                False,
            ),
            (
                "mixed-invalid-file",
                {
                    "files": [{"file_id": "file-1", "name": "Show.mkv"}, "bad"],
                    "candidates": [{"tmdb_id": "1", "media_type": "tv"}],
                },
                False,
            ),
        )
        for task_id, group, sends_skip_card in cases:
            with self.subTest(task_id=task_id):
                events = []
                stats = {
                    "task_id": f"task-{task_id}", "total": 1,
                    "moved": 0, "metadata_moved": 0, "need_confirm": 1,
                    "skipped": 0, "failed": 0, "media_items": [],
                    "confirmation_groups": [group],
                }
                with patch(
                    "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
                    side_effect=lambda task_id, payload, **kwargs: self._capture_lifecycle(
                        payload, events, **kwargs,
                    ),
                ), patch(
                    "app.modules.organize_confirmations.publish_confirmation_event",
                    return_value=True,
                ) as confirmation:
                    self.assertTrue(Organizer.notify_task_results(
                        stats, OrganizeRules(), source_name="来源目录", chat_id="100",
                    ))
                if sends_skip_card:
                    confirmation.assert_called_once()
                    card = confirmation.call_args.args[0]
                    self.assertTrue(any(
                        action.callback_data.endswith(":skip") for action in card.actions
                    ))
                    self.assertIn(("人工确认", "1 个文件 / 1 组跳过卡"), events[0].fields)
                else:
                    confirmation.assert_not_called()
                    self.assertIn(("人工确认", "1 个暂无候选"), events[0].fields)

    def test_mixed_pending_items_only_report_real_actionable_cards(self) -> None:
        events = []
        stats = _stats_with_confirmation()
        stats.update({"total": 2, "need_confirm": 2})
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            side_effect=lambda task_id, payload, **kwargs: self._capture_lifecycle(
                payload, events, **kwargs,
            ),
        ), patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as confirmation:
            self.assertTrue(Organizer.notify_task_results(
                stats, OrganizeRules(), source_name="来源目录", chat_id="100",
            ))
        confirmation.assert_called_once()
        self.assertIn(("人工确认", "1 个文件 / 1 组候选卡 · 1 个暂无候选"), events[0].fields)

    def test_multiple_files_in_one_group_explains_single_card(self) -> None:
        events = []
        stats = _stats_with_confirmation()
        stats.update({"total": 2, "need_confirm": 2})
        stats["confirmation_groups"][0]["files"] = [
            {"file_id": "file-1", "name": "Show - 01.mkv"},
            {"file_id": "file-2", "name": "Show - 02.mkv"},
        ]
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            side_effect=lambda task_id, payload, **kwargs: self._capture_lifecycle(
                payload, events, **kwargs,
            ),
        ), patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as confirmation:
            self.assertTrue(Organizer.notify_task_results(
                stats, OrganizeRules(), source_name="来源目录", chat_id="100",
            ))
        confirmation.assert_called_once()
        self.assertIn(("人工确认", "2 个文件 / 1 组候选卡"), events[0].fields)

    def test_confirmation_only_delivery_skips_task_summary(self) -> None:
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle"
        ) as lifecycle, patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as confirmation:
            delivered = Organizer.notify_task_confirmations(
                _stats_with_confirmation(), OrganizeRules(),
                source_name="来源目录", chat_id="100",
            )
        self.assertTrue(delivered)
        lifecycle.assert_not_called()
        confirmation.assert_called_once()
        event = confirmation.call_args.args[0]
        self.assertEqual(event.title, "⚠️ 待确认媒体 1/1")
        self.assertTrue(event.actions)

    def test_confirmation_only_delivery_is_noop_without_actionable_groups(self) -> None:
        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event"
        ) as confirmation:
            delivered = Organizer.notify_task_confirmations(
                self._completed_stats([]), OrganizeRules(),
                source_name="来源目录", chat_id="100",
            )
        self.assertTrue(delivered)
        confirmation.assert_not_called()

    def test_confirmation_card_acceptance_failure_is_reported_without_duplicate_fallback(self) -> None:
        events = []
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            side_effect=lambda task_id, payload, **kwargs: self._capture_lifecycle(
                payload, events, **kwargs,
            ),
        ), patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=False,
        ) as confirmation:
            delivered = Organizer.notify_task_results(
                _stats_with_confirmation(), OrganizeRules(),
                source_name="来源目录", chat_id="100",
            )
        self.assertFalse(delivered)
        confirmation.assert_called_once()
        self.assertIn("独立按钮卡", events[0].footer)
        self.assertIn("Web", events[0].footer)

    def test_confirmation_card_acceptance_completes_notification(self) -> None:
        with patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
            return_value=_accepted(),
        ) as lifecycle, patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as confirmation:
            delivered = Organizer.notify_task_results(
                _stats_with_confirmation(), OrganizeRules(),
                source_name="来源目录", chat_id="100",
            )
        self.assertTrue(delivered)
        lifecycle.assert_called_once()
        confirmation.assert_called_once()

    def test_confirmation_groups_are_queryable_by_task_before_summary_delivery(self) -> None:
        from app.modules.organize_confirmation_batches import list_confirmations

        for transport in ("ok", "no_destination", "outbox_error"):
            with self.subTest(transport=transport):
                stats = _stats_with_confirmation()
                task_id = stats["task_id"] = f"task-{transport}"
                stats["confirmation_groups"][0]["files"][0]["file_id"] = transport
                seen_at_publication = []

                def publish(*_args, **_kwargs):
                    seen_at_publication.extend(list_confirmations(task_id=task_id)["items"])
                    if transport == "outbox_error":
                        raise RuntimeError("outbox unavailable")
                    return transport == "ok"

                with patch(
                    "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle", side_effect=publish,
                ), patch(
                    "app.modules.organize_confirmations.publish_confirmation_event", return_value=transport == "ok",
                ):
                    delivered = Organizer.notify_task_results(stats, OrganizeRules(), chat_id="100")

                rows = confirmations_repo.list_organize_confirmations_for_task(task_id)
                self.assertEqual(len(seen_at_publication), 1)
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "pending")
                self.assertEqual(organize_confirmations.decode_row(rows[0])["organize_task_id"], task_id)
                self.assertEqual(delivered, transport == "ok")

    def test_task_without_a_chat_keeps_only_the_web_confirmation(self) -> None:
        stats = _stats_with_confirmation()
        stats["task_id"] = "task-without-a-chat"
        stats["confirmation_groups"][0]["files"][0]["file_id"] = "file-without-a-chat"
        with patch(
            "app.notifier.notification_target_chat_id", return_value="",
        ), patch(
            "app.modules.telegram_organize_lifecycle.publish_organize_lifecycle",
        ) as summary, patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
        ) as confirmation:
            self.assertFalse(Organizer.notify_task_results(stats, OrganizeRules()))

        summary.assert_not_called()
        confirmation.assert_not_called()
        row, = confirmations_repo.list_organize_confirmations_for_task(stats["task_id"])
        self.assertEqual(row["status"], "pending")
        self.assertTrue(organize_confirmations.decode_row(row)["_notification_suppressed"])


class OrganizeConfirmationMediaRollupTests(IsolatedDatabaseTestCase):
    chat = "100"

    def setUp(self) -> None:
        super().setUp()
        self.edit = Mock(return_value=TelegramSendResult(True, message_id=501))
        self.enterContext(patch.multiple(
            center,
            allows_notification=Mock(return_value=True),
            _dispatch_stop=Event(),
            wake_telegram_notification_dispatcher=Mock(),
            send_event_result=Mock(return_value=TelegramSendResult(True, message_id=501)),
            edit_event_result=self.edit,
        ))

    @staticmethod
    def _episode(
        episode: int, mib: int, *, season: int = 1, inventory: list[int] | None = None,
    ) -> dict:
        return {
            "title": "批次剧集", "year": "2026", "tmdb_id": "9123", "media_type": "tv",
            "season": season, "episode": episode, "season_total": 35,
            "season_present_episodes": inventory,
            "filename": f"Batch.S{season:02d}E{episode:02d}.mkv", "size": mib * 1024 ** 2,
        }

    def _parent(self, task: str, items: list[dict], *, pending: int, groups: int) -> dict:
        stats = {
            "total": len(items) + pending, "moved": len(items), "media_items": items,
            "need_confirm": pending, "notification_actionable_confirmation_files": pending,
            "notification_actionable_confirmation_groups": groups,
        }
        self.assertTrue(publish_organize_lifecycle(
            task, stats, source_name="隔离来源", chat_id=self.chat, strm_status="完成",
        ))
        return stats

    def _thread(self, task: str) -> NotificationThreadSnapshot:
        snapshot = center.get_notification_thread_snapshot(
            f"organize:{task}", topic="organize", chat_id=self.chat,
        )
        assert snapshot is not None
        return snapshot

    def _candidate(
        self, task: str, stats: dict, label: str, count: int, *, fingerprint: str = "",
    ) -> str:
        token = f"{task}-{label}"
        confirmations_repo.create_organize_confirmation(
            token=token, fingerprint=f"{task}-{fingerprint or label}", chat_id=self.chat,
            source_name="隔离来源", directory_path="/incoming", organize_task_id=task,
            expires_at="2099-01-01 00:00:00",
            payload={
                "files": [{"file_id": f"{label}-{idx}"} for idx in range(count)],
                "organize_rollup": build_organize_confirmation_rollup(stats),
            },
        )
        return token

    def _finish(self, token: str, result: dict) -> None:
        confirmations_repo.claim_organize_confirmation(token, chat_id=self.chat, selected_index=0)
        self.assertIsNotNone(confirmations_repo.claim_queued_organize_confirmation(token))
        confirmations_repo.complete_organize_confirmation_with_delivery(
            token, result_json=json.dumps(result), event_json="", chat_id=self.chat,
            message_id=None, enqueue_delivery=False,
        )

    def _rollup(self, task: str) -> bool:
        return organize_confirmations._maybe_update_parent_organize_rollup(task, chat_id=self.chat)

    def test_rollup_recovery_passes_unfinished_batches_and_revisits_them(self) -> None:
        first = self._parent("open", [], pending=2, groups=2)
        self._finish(self._candidate("open", first, "done", 1), {"moved": 1})
        pending = self._candidate("open", first, "later", 1)
        second = self._parent("ready", [], pending=1, groups=1)
        self._finish(self._candidate("ready", second, "done", 1), {"moved": 1})

        # 模拟重启后只有定时维护在恢复。第一批仍等用户，不能阻塞后面的回执。
        for _ in range(2):
            organize_confirmations._reconcile_unapplied_parent_rollups(limit=1)
        self.assertEqual(self._thread("ready").event.state, "completed")
        self.assertEqual(self._thread("open").revision, 1)
        self._finish(pending, {"moved": 1})
        self.assertEqual(organize_confirmations._reconcile_unapplied_parent_rollups(limit=1), 1)
        self.assertEqual(dict(self._thread("open").event.fields)["整理"], "视频 2 · 入库 2")
        self.assertEqual(self._thread("ready").revision, 2)

    def test_web_correction_reconciles_late_receipts_on_same_parent(self) -> None:
        task = "rollup-web"
        stats = {"total": 1, "need_confirm": 1, "notification_actionable_confirmation_groups": 1,
                 "notification_actionable_confirmation_files": 1}
        self.assertTrue(publish_organize_lifecycle(
            task, stats, source_name="隔离来源", chat_id=self.chat, strm_status="无变更", media_refresh="未触发",
        ))
        token = self._candidate(task, stats, "web", 1)
        log_id = db.add_organize_log(
            "guangya", "/old.mkv", "/new.mkv", "web-0", "success",
            operation_type="reorganize", operation_token="web-move",
        )
        result = {"resolution": "reorganized", "moved": 1, "_correction_operations": {str(log_id): "web-move"}}
        confirmations_repo.project_reorganized_downstream(result, {str(log_id): {
            "operation_token": "web-move", "run_id": None, "notify": True,
            "downstream": {"strm": "已排队", "media_refresh": "等待 STRM 完成", "partial": False, "error": ""},
        }})
        self._finish(token, result)

        def receipt(run, refresh):
            organize_confirmations.update_reorganized_confirmation_downstream(
                {"confirmation_id": token, "log_id": log_id, "operation_token": "web-move"},
                strm_status="完成", media_refresh=refresh, strm_run_id=run, partial=False, error="",
            )

        def finish_during_edit(*args, **kwargs):
            self.edit.side_effect = None
            receipt(2545, "Jellyfin 已排队")
            return TelegramSendResult(True, message_id=501)

        self.edit.side_effect = finish_during_edit
        self.assertTrue(self._rollup(task))
        self.assertEqual(self._thread(task).event.state, "queued")
        self.assertEqual(organize_confirmations._reconcile_unapplied_parent_rollups(), 1)
        self.assertIn(("媒体库", "Jellyfin 已排队"), self._thread(task).event.fields)
        receipt(2545, "Jellyfin 请求已受理")
        self.assertTrue(organize_confirmations._dispatch_due_confirmation_delivery(token))
        self.assertFalse(organize_confirmations._reconcile_unapplied_parent_rollups())
        final = self._thread(task)
        self.assertEqual((final.message_id, final.event.state), (501, "completed"))
        self.assertIn(("STRM", "完成"), final.event.fields)
        self.assertIn(("媒体库", "Jellyfin 请求已受理"), final.event.fields)
        receipt(2545, "Jellyfin 请求已受理")
        receipt(2544, "过期")
        self.assertFalse(self._rollup(task))
        self.assertEqual(self._thread(task).revision, final.revision)

    def test_web_and_automatic_results_keep_separate_receipts_in_mixed_batch(self) -> None:
        task = "rollup-mixed"
        stats = self._parent(task, [self._episode(1, 3)], pending=2, groups=2)
        for label, status, refresh in (
            ("done", "完成", "Jellyfin 请求已受理"), ("pending", "已排队", "等待 STRM 完成"),
        ):
            token = self._candidate(task, stats, label, 1)
            self._finish(token, {
                "resolution": "reorganized", "moved": 1, "_correction_operations": {"1": label},
                "_downstream": {"strm": status, "media_refresh": refresh, "partial": False, "error": ""},
            })
        self.assertTrue(self._rollup(task))
        self.assertTrue(update_organize_lifecycle_downstream(
            task, chat_id=self.chat, strm_status="失败", media_refresh="未触发",
            partial=True, error="原批次同步失败", strm_run_id=32,
        ))
        event = self._thread(task).event
        self.assertEqual(event.state, "queued")
        self.assertEqual(dict(event.fields)["STRM"], "失败")
        self.assertIn("完成；已排队", str(dict(event.fields)["Web 纠正"]))
        self.assertIn("Jellyfin 请求已受理", str(dict(event.fields)["Web 纠正"]))
        self.assertEqual(event.lifecycle["downstream"]["strm_run_id"], 32)
        self.assertEqual(event.footer, "原批次同步失败")

    def test_confirmation_rollup_keeps_original_cleanup_failure(self) -> None:
        task = "rollup-cleanup-failure"
        stats = {
            "total": 1, "need_confirm": 1,
            "notification_actionable_confirmation_files": 1,
            "notification_actionable_confirmation_groups": 1,
            "empty_dir_cleanup_failed": 1,
            "empty_dir_cleanup_reasons": ["目录分页读取失败"],
        }
        self.assertTrue(publish_organize_lifecycle(
            task, stats, source_name="隔离来源", chat_id=self.chat, strm_status="完成",
        ))
        initial = self._thread(task)
        token = self._candidate(task, stats, "confirmed", 1)
        self._finish(token, {"moved": 1, "media_items": [self._episode(1, 1)]})
        self.assertTrue(self._rollup(task))

        final = self._thread(task)
        self.assertEqual(final.message_id, initial.message_id)
        self.assertEqual(final.revision, initial.revision + 1)
        self.assertEqual(final.event.state, "partial")
        self.assertEqual(final.event.title, "⚠️ 光鸭整理部分完成")
        fields = dict(final.event.fields)
        self.assertEqual(fields["整理"], "视频 1 · 入库 1")
        self.assertIn("清理失败 1 个", str(fields["空目录清理"]))
        self.assertEqual(fields["目录清理说明"], "目录分页读取失败")
        self.assertEqual(final.event.lifecycle["parent"]["state"], "partial")
        self.edit.assert_called_once()

    def test_merged_details_recover_after_parent_settles_using_exact_task_id(self) -> None:
        task = "rollup-persisted"
        auto_inventory = [*range(1, 30), 34, 35]
        stats = self._parent(task, [
            self._episode(34, 1, inventory=auto_inventory),
            self._episode(35, 2, inventory=auto_inventory),
            self._episode(1, 8, season=2, inventory=[1]),
        ], pending=4, groups=2)
        initial = self._thread(task)
        run_id = db.add_task_run("guangya_organize", "telegram", result=json.dumps({"task_id": task}))
        db.add_task_run("guangya_organize", "telegram", "success", "invalid legacy JSON")
        db.add_task_run("guangya_organize", "telegram", "success", json.dumps({
            "task_id": task + "-other", "stats": {"media_items": [self._episode(29, 64)] * 3},
        }))
        first = self._candidate(task, stats, "first", 2)
        self._candidate(task, stats, "second-superseded", 2, fingerprint="second")
        second = self._candidate(task, stats, "second", 2)
        self._finish(second, {"moved": 2, "media_items": [
            self._episode(32, 2, inventory=[*range(1, 30), 32, 33, 34, 35]),
            self._episode(33, 3, inventory=[*range(1, 30), 32, 33, 34, 35]),
        ]})
        self.assertFalse(self._rollup(task))
        self.assertEqual(self._thread(task).revision, initial.revision)
        self._finish(first, {"moved": 2, "media_items": [
            self._episode(30, 1, inventory=list(range(1, 36))),
            self._episode(31, 1, inventory=list(range(1, 36))),
        ]})
        self.assertFalse(self._rollup(task))
        self.assertEqual(self._thread(task).revision, initial.revision)

        receipt = build_organize_result(stats, status="completed", task_id=task)
        receipt.update(stats=stats, request_settlement={
            "status": "completed", "error": "", "message": "整理任务已完成", "requests": {},
        })
        settle_organize_task_run(run_id, receipt)
        self.assertEqual(organize_confirmations._reconcile_unapplied_parent_rollups(), 1)
        final = self._thread(task)
        self.assertEqual(final.message_id, initial.message_id)
        self.assertEqual(final.revision, initial.revision + 1)
        self.assertEqual(dict(final.event.fields)["整理"], "视频 7 · 入库 7")
        self.assertEqual(len(final.event.lines), 2)
        self.assertEqual(render_event(final.event).splitlines().count("---"), 2)
        first_season, second_season = map(str, final.event.lines)
        self.assertIn("批次剧集 (2026) · S01", first_season)
        self.assertIn("本次更新：E30-E35", first_season)
        self.assertIn("35 / 35 集（全）", first_season)
        self.assertIn("文件统计：6 个 · 10.00 MB", first_season)
        self.assertIn("S02", second_season)
        self.assertIn("本次更新：E01", second_season)
        self.assertIn("文件统计：1 个 · 8.00 MB", second_season)
        self.assertNotIn("缺集情况", render_event(final.event))
        self.assertFalse(self._rollup(task))
        self.assertEqual(self._thread(task).revision, final.revision)
        self.edit.assert_called_once()

    def test_missing_batch_evidence_preserves_legacy_details(self) -> None:
        for missing in ("automatic", "manual", "wrong-run-id"):
            with self.subTest(missing=missing):
                task = f"rollup-missing-{missing}"
                stats = self._parent(task, [self._episode(34, 2)], pending=1, groups=1)
                if missing != "automatic":
                    db.add_task_run("guangya_organize", "telegram", "success", json.dumps({
                        "task_id": task, "stats": stats,
                    }))
                if missing == "wrong-run-id":
                    stats["organize_run_id"] = db.add_task_run(
                        "guangya_organize", "telegram", "success",
                        json.dumps({"task_id": task + "-different", "stats": stats}),
                    )
                old = self._thread(task)
                token = self._candidate(task, stats, "one", 1)
                result: dict[str, object] = {"moved": 1}
                if missing != "manual":
                    result["media_items"] = [self._episode(30, 3)]
                self._finish(token, result)
                self.assertTrue(self._rollup(task))
                final = self._thread(task).event
                self.assertEqual(dict(final.fields)["整理"], "视频 2 · 入库 2")
                self.assertIn("沿用上次汇总", str(final.footer))
                self.assertEqual(
                    "".join(map(str, final.lines)).strip(),
                    "".join(map(str, old.event.lines)).strip(),
                )

    def test_confirmation_only_counts_files_without_claiming_unknown_capacity(self) -> None:
        task = "rollup-confirmation-only"
        stats = self._parent(task, [], pending=3, groups=2)
        successful = self._candidate(task, stats, "success", 2)
        cancelled = self._candidate(task, stats, "cancel", 1)
        confirmations_repo.cancel_organize_confirmation(
            cancelled, chat_id=self.chat, enqueue_delivery=False,
        )
        unknown_size = self._episode(10, 0)
        unknown_size.pop("size")
        self._finish(successful, {"moved": 2, "media_items": [unknown_size, self._episode(11, 2)]})
        self.assertTrue(self._rollup(task))
        final = self._thread(task).event
        self.assertIn("跳过 1", str(dict(final.fields)["整理"]))
        detail, = map(str, final.lines)
        self.assertIn("本次更新：E10-E11", detail)
        self.assertIn("文件统计：2 个", detail)
        self.assertNotIn("MB", detail)
        self.assertNotIn("本季进度", detail)

    def test_primary_run_keeps_missing_tv_positions_and_disjoint_inventories_explicit(self) -> None:
        task = "rollup-partial-position"
        stats = self._parent(task, [
            self._episode(34, 2, inventory=list(range(1, 36))),
            {**self._episode(1, 3, season=2, inventory=[1]), "season_total": 2},
        ], pending=3, groups=1)
        stats["organize_run_id"] = db.add_task_run(
            "guangya_organize", "telegram", "success", json.dumps({"task_id": task, "stats": stats}),
        )
        token = self._candidate(task, stats, "one", 3)
        self._finish(token, {"moved": 3, "media_items": [
            {**self._episode(30, 1), "season": None},
            {**self._episode(31, 1), "episode": None},
            {**self._episode(2, 4, season=2, inventory=[2]), "season_total": 2},
        ]})
        self.assertTrue(self._rollup(task))
        first_season, second_season, unknown_season = map(str, self._thread(task).event.lines)
        self.assertIn("本次更新：E34", first_season)
        self.assertIn("1 个文件未记录集号", first_season)
        self.assertIn("本次更新：E01-E02", second_season)
        self.assertIn("文件统计：2 个 · 7.00 MB", second_season)
        self.assertIn("季号未记录", unknown_season)
        self.assertNotIn("E30", unknown_season)
        self.assertNotIn("本季进度", first_season + second_season + unknown_season)

    def test_new_terminal_receipt_during_parent_edit_is_reconciled(self) -> None:
        task = "rollup-interleaved"
        stats = self._parent(task, [], pending=1, groups=1)
        original = self._candidate(task, stats, "original", 1)
        confirmations_repo.cancel_organize_confirmation(
            original, chat_id=self.chat, enqueue_delivery=False,
        )

        def complete_retry(*_args, **_kwargs):
            self.edit.side_effect = None
            retry = self._candidate(task, stats, "retry", 1, fingerprint="original")
            self._finish(retry, {"moved": 1, "media_items": [self._episode(30, 3)]})
            return TelegramSendResult(True, message_id=501)

        self.edit.side_effect = complete_retry
        self.assertTrue(self._rollup(task))
        self.assertIn("跳过 1", str(dict(self._thread(task).event.fields)["整理"]))
        self.assertEqual(organize_confirmations._reconcile_unapplied_parent_rollups(), 1)
        final = self._thread(task).event
        self.assertEqual(dict(final.fields)["整理"], "视频 1 · 入库 1")
        self.assertIn("本次更新：E30", render_event(final))
        self.assertFalse(self._rollup(task))
