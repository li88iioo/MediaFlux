"""本地媒体 Telegram 通知格式测试。"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from app import database as db
from app.repositories import local_media as local_media_repo
from app.modules.local_media_notifications import build_local_media_event, notify_local_media_task
from app.modules.local_media_outcomes import QB_REMOVAL_UNCONFIRMED
from app.modules.telegram_download_lifecycle import build_download_lifecycle_event
from app.modules.telegram_notification_center import NotificationPublishResult
from app.notifier import render_event
from tests.support import IsolatedDatabaseTestCase


class LocalMediaNotificationTests(IsolatedDatabaseTestCase):
    def setUp(self):
        with db.get_conn() as conn:
            conn.execute("DELETE FROM local_media_tasks")
            conn.execute("DELETE FROM local_media_sources")
        self.source_id = local_media_repo.create_local_media_source(
            name="qB 下载", qb_profile="", qb_path_prefix="", local_root="/downloads", owner="admin"
        )
        self.task_id, _created = local_media_repo.admit_local_media_task(
            self.source_id, "", "/downloads/Movie/file.mkv", owner="admin", trigger="manual"
        )

    def _record_archive(self):
        local_media_repo.add_local_media_task_item(
            self.task_id, "/downloads/Movie/file.mkv", "/media/Movies/Film/Film.mkv",
            role="video", action="move",
        )
        local_media_repo.update_local_media_task(self.task_id, status="completed", completed_at=db.now())

    def test_completed_event_is_detailed_and_hides_absolute_paths(self):
        self._record_archive()
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        event = build_local_media_event(task, source, {
            "status": "completed",
            "moved": ["/media/Movies/Film/Film.mkv"],
            "deleted_junk": ["/downloads/Movie/ad.url"],
            "warnings": [],
            "media": [{
                "title": "封神第二部：战火西岐", "year": "2025", "tmdb_id": "1155281",
                "target_name": "封神第二部：战火西岐.2025.1080p.mkv",
            }],
        })
        rendered = render_event(event)
        self.assertEqual(event.layout, "relaxed")
        self.assertIn("本地媒体整理完成", rendered)
        self.assertIn("封神第二部：战火西岐.2025.1080p.mkv", rendered)
        self.assertIn("清理 1 个确认垃圾文件", rendered)
        self.assertIn("<b>🆔 任务编号：</b>", rendered)
        self.assertIn("<b>📄 目标文件：</b> file.mkv", rendered)
        self.assertNotIn("/media/", rendered)
        self.assertNotIn("/downloads/", rendered)


    def test_completed_same_path_skip_reports_already_in_place(self):
        path = "/downloads/Movie/file.mkv"
        local_media_repo.add_local_media_task_item(self.task_id, path, path, role="video", action="skip")
        local_media_repo.update_local_media_task(self.task_id, status="completed", completed_at=db.now())
        task = local_media_repo.get_local_media_task(self.task_id)
        source = local_media_repo.get_local_media_source(self.source_id)
        receipt = {"status": "completed", "moved": [], "warnings": [], "media_refresh_status": "skipped"}
        for result in (receipt, None):
            with self.subTest(live_receipt=result is not None):
                rendered = render_event(build_local_media_event(task, source, result))
                self.assertIn("本地媒体整理完成", rendered)
                self.assertIn("已归位，无需移动", rendered)
                self.assertNotIn("冲突跳过", rendered)
                self.assertNotIn("已归档", rendered)
                self.assertNotIn("/downloads/", rendered)

        linked = build_download_lifecycle_event({
            "id": 0, "status": "completed", "qb_status": "completed", "local_import_status": "completed",
            "local_import_target": f"local-media-task:{self.task_id}",
        }, stats=receipt, probe_progress={})
        self.assertEqual(linked.state, "completed")
        self.assertIn(("本地整理", "1 项已归位，无需移动"), linked.fields)

    def test_refresh_failure_is_not_reported_as_completed(self):
        self._record_archive()
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        rendered = render_event(build_local_media_event(task, source, {
            "status": "completed",
            "moved": ["/media/Movies/Film.mkv"],
            "deleted_junk": [],
            "warnings": ["Jellyfin 刷新失败: /media/Movies"],
            "media_refresh_status": "failed",
        }))
        self.assertIn("本地媒体整理部分完成", rendered)
        self.assertIn("媒体库刷新：</b> 刷新失败（需处理） ❌", rendered)
        self.assertNotIn("媒体库刷新：</b> 刷新完成", rendered)

    def test_qb_cleanup_warning_does_not_change_successful_refresh_status(self):
        self._record_archive()
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        rendered = render_event(build_local_media_event(task, source, {
            "status": "completed",
            "moved": [],
            "deleted_junk": [],
            "warnings": ["qB 任务移除失败"],
            "media_refresh_status": "completed",
        }))
        self.assertIn("媒体库刷新：</b> 刷新完成 🎯", rendered)
        self.assertIn("本地媒体整理部分完成", rendered)
        self.assertIn("手动移除", rendered)

    def test_pending_qb_removal_is_not_reported_as_failed_on_either_channel(self):
        self._record_archive()
        local_media_repo.update_local_media_task(
            self.task_id, owner="admin", status="completed", warning=QB_REMOVAL_UNCONFIRMED,
        )
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        receipt = {"status": "completed", "moved": [], "qb_cleanup_pending": True, "media_refresh_status": "completed"}
        single = build_local_media_event(task, source, receipt)
        linked = build_download_lifecycle_event({
            "id": 0, "status": "completed", "qb_status": "completed", "local_import_status": "completed",
            "local_import_target": f"local-media-task:{self.task_id}",
        }, stats=receipt, probe_progress={})
        for event in (single, linked):
            self.assertIn(("qB 收尾", QB_REMOVAL_UNCONFIRMED), event.fields)
            self.assertNotIn("移除失败", render_event(event))

    def test_requires_manual_event_contains_reason_and_candidate(self):
        local_media_repo.update_local_media_task(
            self.task_id, owner="admin", status="requires_manual", error="剧集文件缺少集数"
        )
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        event = build_local_media_event(task, source, {
            "status": "requires_manual",
            "preview": {
                "reason": "剧集文件缺少集数",
                "snapshot_digest": "digest-1",
                "rules_snapshot": "{}",
                "files": [{"name": "file.mkv"}],
                "candidate": {
                    "title": "攻壳机动队", "year": "2026", "tmdb_id": "255358",
                    "media_type": "tv", "confidence": 0.82, "provider": "tmdb",
                },
            },
        })
        rendered = render_event(event)
        self.assertIn("本地媒体待确认", rendered)
        self.assertIn("剧集文件缺少集数", rendered)
        self.assertIn("82%", rendered)
        self.assertEqual(event.actions, ())
        self.assertIn("Web", str(event.footer))

    def test_actionable_manual_event_reuses_telegram_candidate_buttons(self):
        local_media_repo.update_local_media_task(
            self.task_id, owner="admin", status="requires_manual", error="匹配置信度不足"
        )
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        event = build_local_media_event(task, source, {
            "status": "requires_manual",
            "preview": {
                "reason": "匹配置信度不足",
                "snapshot_digest": "digest-1",
                "rules_snapshot": "{}",
                "files": [{"name": "file.mkv"}],
                "candidate": {
                    "title": "封神第二部", "year": "2025", "tmdb_id": "1155281",
                    "media_type": "movie", "confidence": 0.82, "provider": "tmdb",
                },
            },
        })

        self.assertEqual(len(event.actions), 2)
        self.assertRegex(event.actions[0].callback_data, r"^orgc:[A-Za-z0-9_-]+:0$")
        self.assertEqual(str(event.actions[-1].label), "暂不处理")
        self.assertIn("请选择下方候选", str(event.footer))

    def test_confirmation_button_failure_falls_back_to_web_without_changing_task(self):
        local_media_repo.update_local_media_task(
            self.task_id, owner="admin", status="requires_manual", error="匹配置信度不足"
        )
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        with patch(
            "app.modules.organize_confirmations.create_local_media_confirmation_actions",
            side_effect=RuntimeError("database busy"),
        ):
            event = build_local_media_event(task, source, {
                "status": "requires_manual",
                "preview": {"reason": "匹配置信度不足"},
            })

        self.assertEqual(event.actions, ())
        self.assertIn("Web", str(event.footer))
        get_local_media_task_result = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        assert get_local_media_task_result is not None
        self.assertEqual(
            get_local_media_task_result.status,
            "requires_manual",
        )

    def test_notify_uses_structured_sender_without_real_transport(self):
        self._record_archive()
        with patch(
            "app.modules.telegram_notification_center.publish_notification_thread",
            return_value=NotificationPublishResult(True, delivered=True, status="sent"),
        ) as publisher:
            self.assertTrue(notify_local_media_task(self.task_id, owner="admin"))
        publisher.assert_called_once()
        self.assertEqual(publisher.call_args.args[0], f"local-media:{self.task_id}")
        event = publisher.call_args.args[1]
        self.assertIn("本地媒体整理完成", event.title)
        self.assertEqual(dict(event.fields)["媒体库刷新"], "状态未记录")

    def test_notify_binds_local_confirmation_buttons_to_explicit_chat(self):
        local_media_repo.update_local_media_task(
            self.task_id, owner="admin", status="requires_manual", error="匹配置信度不足",
        )
        result = {
            "status": "requires_manual",
            "preview": {
                "reason": "匹配置信度不足",
                "snapshot_digest": "digest-1",
                "rules_snapshot": "{}",
                "files": [{"name": "file.mkv"}],
                "candidate": {
                    "title": "封神第二部", "year": "2025", "tmdb_id": "1155281",
                    "media_type": "movie", "confidence": 0.82, "provider": "tmdb",
                },
            },
        }
        with patch(
            "app.modules.organize_confirmations.publish_confirmation_event",
            return_value=True,
        ) as publisher:
            self.assertTrue(notify_local_media_task(
                self.task_id, result, owner="admin", chat_id="-100",
            ))

        event = publisher.call_args.args[0]
        self.assertTrue(event.actions)
        self.assertEqual(publisher.call_args.kwargs["chat_id"], "-100")

    def test_missing_archive_directory_is_actionable_without_leaking_path(self):
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        rendered = render_event(build_local_media_event(
            task, source, {"status": "failed"},
            error="目标归档目录不存在: /srv/private/动漫",
        ))

        self.assertIn("目标归档目录不存在或不可访问", rendered)
        self.assertIn("检查媒体来源的归档路径", rendered)
        self.assertNotIn("/srv/private", rendered)

    def test_warning_and_failure_details_never_expose_absolute_paths(self):
        self._record_archive()
        conflict_note = "按冲突策略保留现有文件，跳过 1 项"
        refresh_warning = "Jellyfin 刷新失败: /srv/media/Movies; timeout"
        local_media_repo.update_local_media_task(
            self.task_id, warning=f" {conflict_note}； {refresh_warning}；",
        )
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")
        for payload in ({"warnings": [conflict_note, refresh_warning]}, None):
            completed = render_event(build_local_media_event(task, source, payload))
            self.assertNotIn("/srv/media", completed)
            self.assertIn("1 条警告", completed)
            self.assertIn("刷新失败（需处理）", completed)
        failed = render_event(build_local_media_event(
            task, source, {"status": "failed"}, error="移动失败: C:\\Media\\Movie.mkv"
        ))
        self.assertNotIn("C:\\Media", failed)
        self.assertIn("任务详情", failed)

    def test_failure_event_uses_grouped_operational_card(self):
        task = local_media_repo.get_local_media_task(self.task_id, owner="admin")
        source = local_media_repo.get_local_media_source(self.source_id, owner="admin")

        rendered = render_event(build_local_media_event(
            task,
            source,
            {"status": "failed"},
            error="源文件不存在或已被其他任务移动",
        ))

        self.assertIn("<b>❌ 本地媒体整理失败</b>", rendered)
        self.assertIn("- <b>🆔 任务编号：</b>", rendered)
        self.assertIn("- <b>🚀 触发方式：</b> 手动整理", rendered)
        self.assertIn("- <b>☁️ 存储来源：</b> qB 下载", rendered)
        self.assertIn("qB 下载\n\n- <b>📄 目标文件：</b> file.mkv", rendered)
        self.assertIn("- <b>⚠️ 错误原因：</b> 源文件已不存在", rendered)


if __name__ == "__main__":
    unittest.main()
