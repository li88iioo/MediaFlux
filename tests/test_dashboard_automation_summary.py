"""看板自动化统计的展示语义。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database as db
from app.clients.base import DashboardData
from app.main import create_app
from app.repositories import local_media as local_media_repo
from app.repositories import rss as rss_repo
from app.services import build_automation_summary
from tests.support import IsolatedDatabaseTestCase, isolated_test_database
from tests.test_config_empty_values_api import login


class DashboardAutomationSummaryTests(IsolatedDatabaseTestCase):
    def test_subscription_count_is_not_pending_entry_count(self):
        enabled_id = rss_repo.add_rss_subscription(
            name="Mikan 动画", urls="https://example.invalid/rss", enabled=1
        )
        rss_repo.add_rss_subscription(
            name="停用订阅", urls="https://example.invalid/disabled", enabled=0
        )
        for index in range(3):
            rss_repo.add_rss_entry_with_media(enabled_id, f"第 {index + 1} 集", f"guid-{index}")

        summary = build_automation_summary()

        self.assertEqual(summary["rss_subscriptions"], 1)
        self.assertEqual(summary["rss_pending"], 3)

    def test_issue_source_identifies_single_and_mixed_failure_modules(self):
        cases = (
            ({}, 0, "none"),
            ({"downloads_review": 2}, 2, "downloads"),
            ({"rss_failed": 3}, 3, "rss"),
            ({"organize_issues": 4}, 4, "organize"),
            ({"strm_failures": 5, "strm_last_status": "partial"}, 5, "strm"),
            ({"downloads_review": 2, "strm_failures": 5}, 7, "mixed"),
        )

        for database_summary, expected_total, expected_source in cases:
            with self.subTest(expected_source=expected_source):
                with patch(
                    "app.services.db.get_dashboard_automation_summary",
                    return_value=database_summary,
                ):
                    summary = build_automation_summary()

                self.assertEqual(summary["issues"], expected_total)
                self.assertEqual(summary["issue_source"], expected_source)
                self.assertEqual(summary["healthy"], expected_total == 0)


    def test_organize_issues_keep_the_historical_guangya_failure_scope(self):
        with isolated_test_database() as database_path:
            # 生产本地状态形状是 24 完成、1 失败、1 待确认，不应冒充光鸭的 23 项。
            root = str(database_path.parent)
            source_id = local_media_repo.create_local_media_source("本地来源", "default", root, root)
            for index, status in enumerate(["completed"] * 24 + ["failed", "requires_manual"]):
                task_id, _created = local_media_repo.admit_local_media_task(source_id, "", f"{root}/task-{index}")
                local_media_repo.update_local_media_task(task_id, status=status)
            summary = build_automation_summary()
            self.assertEqual(summary["organize_issues"], 0)
            self.assertEqual(summary["issues"], 0)
            self.assertEqual(summary["issue_source"], "none")

            failures = ("failed", "interrupted", "partial_failed", "revert_failed")
            for index in range(23):
                db.add_organize_log("光鸭", "/incoming", "/library", f"cloud-{index}", failures[index % 4])
            for status in ("success", "skipped", "reverted", "deleted", "confirmed", "manual"):
                db.add_organize_log("光鸭", "/incoming", "/library", status, status)
            summary = build_automation_summary()
            visible_logs = db.list_organize_timeline(origin="guangya", status="issues", limit=100)
            self.assertEqual(summary["organize_issues"], sum(row["raw_status"] in failures for row in visible_logs))
            self.assertEqual(summary["organize_issues"], 23)
            self.assertEqual(len(visible_logs), 23)
            self.assertEqual(summary["issues"], 23)
            self.assertEqual(summary["issue_source"], "organize")


class DashboardTemplateContractTests(IsolatedDatabaseTestCase):
    def test_progress_widths_avoid_jinja_inside_css_style_attributes(self):
        template = Path("app/templates/dashboard.html").read_text(encoding="utf-8")

        self.assertNotIn('style="width:{{', template)
        self.assertEqual(template.count('data-progress-width="{{'), 2)
        self.assertIn("function applyDashboardProgress(root=document)", template)
        self.assertIn("applyDashboardProgress(panel)", template)
        self.assertIn("Math.max(0,Math.min(100,raw))", template)

    def test_mixed_issues_route_strm_in_each_media_server_panel(self):
        boards = [DashboardData(server_name=title, server_type=server_type, online=True) for title, server_type in (
            ("离线 Jellyfin", "jellyfin"), ("离线 Emby", "emby"),
        )]
        with isolated_test_database(), TestClient(create_app()) as client, patch(
            "app.routes.pages.get_cached_dashboards_or_stubs", return_value=(boards, True),
        ):
            db.add_organize_log("光鸭", "/incoming", "/library", "整理失败", "failed")
            run_id = db.add_task_run("strm_sync", "cron")
            db.finish_task_run(run_id, "skipped")
            login(client)
            response = client.get("/")
            failure_ids = [db.record_strm_failure(
                source_id="source", source_name="离线来源", file_id=file_id, parent_id="source",
                filename=f"{file_id}.mkv", action="generate", rel_dir="", target_rel_path=f"{file_id}.strm",
                error="生成失败",
            ) for file_id in ("first", "second", "retrying")]
            self.assertEqual(len(db.claim_strm_failures([failure_ids[-1]])), 1)
            with_retries = client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn('id="dashboardAutomationStatus-2"', response.text)
        self.assertEqual(response.text.count(f'href="/guangya/strm?run_id={run_id}#strmRunDetailCard"'), 2)
        self.assertEqual(response.text.count("<strong>STRM 已中止</strong>"), 2)
        self.assertEqual(with_retries.status_code, 200)
        self.assertEqual(with_retries.text.count('href="/guangya/strm#strmFailureLedgerCard"'), 2)
        self.assertEqual(with_retries.text.count("<strong>STRM 待重试 2 项</strong>"), 2)
        self.assertIn('href="#dashboardAutomationStatus" title="查看 3 项跨模块待处理问题"', with_retries.text)
