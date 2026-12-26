"""识别失败的跳过不能成为永远占用缺集的假完成。"""

from __future__ import annotations

from tests.support import seed_media_subscription_candidates

import asyncio
import json
import socket
import unittest
from contextlib import ExitStack
from typing import cast
from unittest.mock import AsyncMock, Mock, patch

from app import database as db
from app.clients.guangya import GuangYaClient
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from app.repositories import organize_confirmations as confirmation_repo
from app.repositories import strm as strm_repo
from app.modules import organize_confirmation_batches, organize_confirmations
from app.modules.download_staging_snapshot import read_staging_snapshot
from app.modules.download_staging_reconcile import reconcile_with_client
from app.modules.media_subscriptions import MediaSubscriptionService, _ExpectedMedia
from app.modules.organize import OrganizePlan, OrganizeRules, Organizer
from app.modules.organize_execution import execute_organize_plans
from app.modules.organize_tasks import OrganizeTaskManager
from app.modules.scraper import MatchResult
from tests.support import assert_present, isolated_test_database
from tests.test_download_staging_cleanup_lifecycle import _CloudTree


class UnresolvedDownloadCompletionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(isolated_test_database())
        self.enterContext(
            patch.object(
                socket.socket,
                "connect",
                side_effect=AssertionError("unexpected network"),
            )
        )
        self.subscription = media_subscriptions_repo.add_media_subscription(
            provider="tmdb",
            external_id="991",
            tmdb_id="991",
            media_type="tv",
            title="Test series",
            monitor_mode="missing",
            action="confirm",
            download_target="guangya",
            check_interval_minutes=10080,
        )

    def seed(self, *, episode=1, root="incoming", isolated=False):
        key = f"tmdb:991:tv:S01E{episode:03d}"
        candidate = seed_media_subscription_candidates(
            self.subscription,
            key,
            season=1,
            episode=episode,
            candidates=[
                {"result_id": f"fixture-resource-{episode}", "title": "Test series"}
            ],
            expires_at="2099-01-01 00:00:00",
        )[0]
        admission = media_subscriptions_repo.claim_media_download_admission(
            media_key=key,
            tmdb_id="991",
            media_type="tv",
            subscription_id=self.subscription,
            candidate_id=candidate,
            season=1,
            episode=episode,
            subscription_revision=1,
        )
        assert admission is not None
        self.assertTrue(
            media_subscriptions_repo.begin_media_download_dispatch(
                admission, subscription_id=self.subscription, subscription_revision=1
            )
        )
        request, _ = download_requests_repo.create_download_request(key, "magnet", admission_id=admission)
        download_requests_repo.update_download_request(
            request,
            status="completed",
            gy_status="completed",
            gy_target_dir=root,
            organize_started=1,
            organize_status="running",
            organize_task_id="test-task",
            strm_status="pending",
            notification_delivery_status="sent",
            gy_isolated=int(isolated),
            gy_staging_parent_dir="source" if isolated else "",
            gy_staging_name="MF-case" if isolated else "",
            targets="guangya",
        )
        media_subscriptions_repo.sync_media_download_admission_for_request(request)
        return request, admission, key

    @staticmethod
    def plans(*, match=None, root="incoming", count=1, probe_pending=False):
        return [
            OrganizePlan(
                file_id=f"{root}-{i}",
                original_name=f"Test.S01E{i + 1:02d}.mkv",
                original_path=root,
                original_parent_id=root,
                action="skip",
                match=match or MatchResult(error="未匹配到元数据"),
                note="未匹配到元数据" if match is None else "测试跳过",
                media_probe_pending=probe_pending,
            )
            for i in range(count)
        ]

    def execute(self, sources, requests, *, cloud=None, isolated=False, clean_empty=None, link_strm=False):
        cloud = cloud or Mock()
        organizer = Organizer(client=cloud, scraper=Mock())
        rules = OrganizeRules(
            target_dir_id="archive",
            link_strm=link_strm,
            notify_enabled=False,
            clean_empty=isolated if clean_empty is None else clean_empty,
        )
        # 真实日志执行与任务汇总；只替换外部扫描/识别及通知。
        for root, (plans, stats) in sources.items():
            with patch.object(organizer, "_parse_media_fields", return_value={}):
                execute_organize_plans(
                    organizer, plans, rules, stats, {}, source_dir_id=root
                )
        manager = OrganizeTaskManager()
        run_id = db.add_task_run("guangya_organize", "download", result=json.dumps({"task_id": "test-task"}))
        for request in requests:
            download_requests_repo.update_download_request(request, organize_task_id="test-task", organize_run_id=run_id)
        manager._lock.acquire()
        manager._task = {"id": "test-task", "status": "running", "stats": {}}
        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "app.modules.organize_tasks.Organizer",
                    return_value=organizer,
                    wraps=Organizer,
                )
            )
            stack.enter_context(
                patch.object(
                    organizer,
                    "organize",
                    side_effect=lambda source, *_a, **_k: sources[source],
                )
            )
            stack.enter_context(
                patch.object(organizer, "_validate_target_outside_source")
            )
            stack.enter_context(patch.object(manager, "_wake_download_tracker"))
            stack.enter_context(
                patch(
                    "app.modules.organize_tasks._publish_download_lifecycles",
                    return_value=False,
                )
            )
            stack.enter_context(
                patch(
                    "app.modules.organize_tasks.resolve_organize_workers",
                    return_value=1,
                )
            )
            stack.enter_context(
                patch.object(Organizer, "_schedule_agent_recognition_reviews")
            )
            stack.enter_context(patch("app.modules.scheduler._publish_linked_notification_threads"))
            manager._run(
                "test-task",
                run_id,
                [{"id": root, "name": root} for root in sources],
                rules,
                download_request_ids=requests,
                trigger_type="download",
            )
        return manager

    @staticmethod
    def stats(**values):
        result = Organizer._initial_stats()
        result.update(values)
        return result

    def admission_status(self, admission):
        with db.get_conn() as conn:
            return conn.execute(
                "SELECT status FROM media_download_admissions WHERE id=?", (admission,)
            ).fetchone()["status"]

    def assert_missing(self, key):
        service = MediaSubscriptionService()
        search = AsyncMock(return_value=None)
        with (
            patch(
                "app.modules.media_subscriptions._tmdb_detail",
                return_value={"id": 991, "name": "Test series"},
            ),
            patch.object(
                service,
                "_expected_tv",
                new=AsyncMock(
                    return_value=([_ExpectedMedia(key, 1, 1, "2020-01-01")], 0, set(), [])
                ),
            ),
            patch(
                "app.modules.media_subscriptions.inspect_series_episode_sources",
                return_value=[
                    {
                        "server_type": "jellyfin",
                        "server_name": "fixture",
                        "status": "ready",
                        "episodes": [],
                        "truncated": False,
                    }
                ],
            ),
            patch(
                "app.modules.media_subscription_notifications.drain_media_subscription_notifications"
            ),
            patch("app.modules.media_subscriptions.config.get_bool", return_value=True),
            patch("app.modules.media_subscriptions.get_indexer_service", return_value=object()),
            patch.object(service, "_search_resources", new=search),
        ):
            result = asyncio.run(service.check_subscription(self.subscription))[
                "result"
            ]
        self.assertEqual(result["status"], "missing", result)
        self.assertEqual(
            (
                result["expected_count"],
                result["local_count"],
                result["missing_count"],
                result["inflight_count"],
            ),
            (1, 0, 1, 0),
        )
        search.assert_awaited_once()

    def unresolved_scenario(self, isolated):
        request, admission, key = self.seed(isolated=isolated)
        plans = self.plans(count=4)
        cloud = None
        if isolated:
            cloud = _CloudTree()
            cloud.nodes["incoming"] = cloud._dir("incoming", "source", "MF-case")
            cloud.children["incoming"] = []
            cloud.children["source"] = ["incoming"]
            for plan in plans:
                cloud.add_file(plan.file_id, "incoming")
        manager = self.execute(
            {"incoming": (plans, self.stats(total=4, skipped=4))},
            [request],
            cloud=cloud,
            isolated=isolated,
        )
        row = download_requests_repo.get_download_request(request)
        assert row is not None
        self.assertEqual(row["status"], "completed", "下载本身成功，不能改成下载失败")
        self.assertEqual(row["organize_status"], "failed")
        self.assertEqual(
            row["organize_started"], -1, "禁止tracker直接重复执行有副作用的整理"
        )
        self.assertIn("未匹配", row["organize_error"])
        self.assertEqual(manager._task["status"], "partial")
        self.assertNotIn(
            request, [r["id"] for r in download_requests_repo.list_download_requests_requiring_attention()]
        )
        self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request), 0)
        self.assertEqual(self.admission_status(admission), "failed")
        with db.get_conn() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM organize_log WHERE status='skipped'"
                ).fetchone()[0],
                4,
            )
        if isolated:
            assert cloud is not None
            self.assertEqual(cloud.deleted, [])
        db.init_db()
        media_subscriptions_repo.reconcile_startup_media_download_admissions()
        history = download_requests_repo.list_download_request_summaries(scope="recent")
        summary = next(item for item in history["items"] if item["request_number"] == request)
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["organize_status"], "failed")
        self.assertIn({
            "key": "organize", "label": "自动整理", "status": "failed",
            "error": row["organize_error"],
        }, summary["postprocess_issues"])
        self.assertIn(row["organize_error"], summary["error"])
        self.assert_missing(key)

    def test_all_unmatched_skipped_remain_missing_after_restart(self):
        self.unresolved_scenario(False)

    def test_isolated_unmatched_skips_retain_cloud_files_and_release_false_inflight(
        self,
    ):
        self.unresolved_scenario(True)

    def test_silent_confirmation_skip_settles_its_original_download(self):
        for notify, library in ((False, True), (True, False)):
            with self.subTest(notify=notify, library=library), isolated_test_database():
                self.subscription = media_subscriptions_repo.add_media_subscription(
                    provider="tmdb", external_id="991", tmdb_id="991", media_type="tv",
                    title="Test series", monitor_mode="missing", action="confirm",
                    download_target="guangya", check_interval_minutes=10080,
                )
                request, _, _ = self.seed(root="stage", isolated=True)
                cloud = _CloudTree()
                name = "Test.S01E01.mkv"
                cloud.add_file(name, "stage")
                _, digest, _ = read_staging_snapshot(cast(GuangYaClient, cloud), "stage")
                run_id = db.add_task_run(
                    "guangya_organize", "download", "success",
                    result=json.dumps({"task_id": "test-task", "source_results": [
                        {"id": "stage", "stats": {"need_confirm": 1, "moved": 0}},
                    ]}),
                )
                download_requests_repo.update_download_request(
                    request, organize_status="requires_manual", organize_run_id=run_id, gy_settle_snapshot=digest,
                    gy_settle_stable_count=2, gy_staging_cleanup_status="retained",
                    gy_task_id="fixture-task", gy_task_ids='["fixture-task"]',
                )
                log_id = db.add_organize_log(
                    "guangya", "/", "", name, "manual", source_dir_id="stage", original_parent_id="stage",
                    original_name=name, current_parent_id="stage", current_name=name,
                )
                group = {
                    "source_dir_id": "stage", "source_parent_id": "stage",
                    "identity": "Test series", "files": [{"file_id": name, "name": name, "parent_id": "stage",
                                                          "size": 100, "etag": "f1", "season": 1, "episode": 1}],
                    "candidates": [{"tmdb_id": "991", "title": "Test series", "media_type": "tv"}],
                }
                rules = OrganizeRules(target_dir_id="archive", notify_enabled=notify, library_notify=library)
                stats = self.stats(task_id="test-task", confirmation_groups=[group], download_request_ids=[request])
                self.assertEqual(organize_confirmations.schedule_guangya_recognition_reviews(stats, rules), 1)
                card, = organize_confirmation_batches.list_confirmations(status="pending", task_id="test-task")["items"]
                token = card["confirmation_id"]
                stored = assert_present(confirmation_repo.get_organize_confirmation(token))
                self.assertEqual(organize_confirmations.decode_row(stored)["download_request_ids"], [request])
                self.assertEqual(organize_confirmation_batches.skip_confirmations([token])["skipped"], 1)
                skipped = assert_present(download_requests_repo.get_download_request(request))
                self.assertEqual(skipped["organize_status"], "skipped")
                self.assertEqual(assert_present(db.get_organize_log(log_id))["status"], "skipped")
                db.init_db()
                self.assertEqual(assert_present(download_requests_repo.get_download_request(request))["organize_status"], "skipped")
                self.assertEqual([item.file_id for item in cloud.list_dir("stage")], [name])
                self.assertEqual(cloud.deleted, [])

    def test_confirming_one_group_does_not_finish_download_with_unmatched_sibling(self):
        request, _, _ = self.seed(root="stage", isolated=True)
        cloud = _CloudTree()
        cloud.add_file("stage-0", "stage")
        plan, = self.plans(root="stage")
        with patch.object(organize_confirmations.feature_gate, "recognition_review_enabled", return_value=False):
            group = {
                "source_dir_id": "stage", "source_parent_id": "stage",
                "source_name": "MF-case", "directory": "/", "identity": "候选组",
                "download_request_ids": [request], "organize_task_id": "test-task",
                "files": [{"file_id": "approved", "name": "Approved.mkv", "parent_id": "stage",
                           "size": 100, "etag": "f1"}],
                "candidates": [{"tmdb_id": "1", "title": "Approved", "media_type": "movie"}],
            }
            action = organize_confirmations.create_confirmation_actions(
                group, OrganizeRules(target_dir_id="archive", clean_empty=False), chat_id="offline",
            )[0]
        token = action.callback_data.split(":")[1]
        manager = self.execute({"stage": ([plan], self.stats(total=2, need_confirm=1, skipped=1))},
                               [request], cloud=cloud, isolated=True, clean_empty=False)
        organize_confirmations.start_confirmation(token, 0, chat_id="offline", dispatch=False)
        self.assertIsNotNone(confirmation_repo.claim_queued_organize_confirmation(token))
        confirmation_repo.complete_organize_confirmation_with_delivery(
            token, result_json=json.dumps({"moved": 1, "total": 1}), event_json="",
            chat_id="offline", message_id=None, enqueue_delivery=False,
        )
        self.assertTrue(manager._lock.acquire(blocking=False))
        try:
            with patch("app.modules.organize_tasks.config.get", side_effect=lambda _key, default="": default):
                reconcile_with_client(cloud, rules=OrganizeRules(target_dir_id="archive", clean_empty=False),
                                      writer_lock=manager._lock, confirmation_token=token)
        finally:
            manager._lock.release()
        row = assert_present(download_requests_repo.get_download_request(request))
        self.assertEqual((row["organize_status"], row["organize_started"]), ("partial", -1))
        self.assertIn("未匹配", row["organize_error"])
        self.assertEqual(cloud.deleted, [])
        self.assertEqual([file.file_id for file in cloud.list_dir("stage")], ["stage-0"])

    def test_known_duplicate_skip_is_not_a_recognition_failure(self):
        request, admission, key = self.seed()
        plans = self.plans(
            match=MatchResult(tmdb_id="991", title="Test series", media_type="tv")
        )
        self.execute({"incoming": (plans, self.stats(total=1, skipped=1))}, [request])
        get_download_request_result = download_requests_repo.get_download_request(request)
        assert get_download_request_result is not None
        self.assertEqual(
            get_download_request_result["organize_status"], "completed"
        )
        self.assertEqual(
            (get_download_request_result["strm_status"], get_download_request_result["strm_error"]),
            ("skipped", "未启用"),
        )
        self.assertTrue(get_download_request_result["strm_finished_at"])
        media_subscriptions_repo.reconcile_media_download_admissions(
            self.subscription, {key}, expected_revision=1
        )
        self.assertEqual(self.admission_status(admission), "completed")

    def test_recycled_download_persists_facts_and_cleans_owned_root_with_cleanup_disabled(self):
        request, _, _ = self.seed(root='stage', isolated=True)
        cloud = _CloudTree()
        cloud.add_dir('leaf', 'stage')
        manager = self.execute({'stage': ([], self.stats(
            total=1, skipped=1, duplicate_recycled=1, duplicate_cleanup_parent_ids=['leaf', 'leaf'],
        ))}, [request], cloud=cloud, clean_empty=False, link_strm=True)
        row = download_requests_repo.get_download_request(request)
        assert row is not None
        self.assertEqual((row['organize_status'], row['gy_staging_cleanup_status']), ('completed', 'completed'))
        self.assertEqual((row['strm_status'], row['strm_error']), ('skipped', '无变更'))
        self.assertTrue(row['strm_finished_at'])
        self.assertEqual(cloud.deleted, ['leaf', 'stage'])
        task = manager.task_status()
        self.assertEqual(task['stats']['duplicate_recycled'], 1)
        self.assertEqual(task['stats']['duplicate_cleanup_parent_ids'], ['leaf'])
        saved = json.loads(assert_present(db.get_task_run(row['organize_run_id']))['result'])
        self.assertEqual(saved['stats']['duplicate_recycled'], 1)
        self.assertEqual(saved['sources'][0]['stats']['duplicate_cleanup_parent_ids'], ['leaf', 'leaf'])

    def test_recycled_source_does_not_authorize_cleanup_of_another_download(self):
        first, _, _ = self.seed(root='stage', isolated=True)
        second, _, _ = self.seed(root='other-stage', episode=2, isolated=True)
        cloud = _CloudTree()
        cloud.add_dir('other-stage', 'source')
        cloud.nodes['other-stage'].name = 'MF-case'
        self.execute({
            'stage': ([], self.stats(total=1, skipped=1, duplicate_recycled=1)),
            'other-stage': ([], self.stats(total=1, moved=1)),
        }, [first, second], cloud=cloud, clean_empty=False)
        self.assertEqual(cloud.deleted, ['stage'])
        self.assertEqual(assert_present(download_requests_repo.get_download_request(first))['gy_staging_cleanup_status'], 'completed')
        self.assertNotEqual(assert_present(download_requests_repo.get_download_request(second))['gy_staging_cleanup_status'], 'completed')

    def test_empty_source_without_recognition_failure_keeps_completion(self):
        request, _, _ = self.seed()
        self.execute({"incoming": ([], self.stats())}, [request], link_strm=True)
        row = assert_present(download_requests_repo.get_download_request(request))
        self.assertEqual(row["organize_status"], "completed")
        self.assertEqual((row["strm_status"], row["strm_error"]), ("skipped", "无变更"))
        self.assertTrue(row["strm_finished_at"])

    def test_skip_in_download_task_keeps_files_and_admission_without_enqueuing_strm(self):
        request, admission, _ = self.seed(root="stage", isolated=True)
        cloud = _CloudTree()
        cloud.add_file("stage-0", "stage")
        plans = self.plans(root="stage", match=MatchResult(error="等待识别", need_confirm=True))
        group = {
            "source_dir_id": "stage", "source_parent_id": "stage", "source_name": "MF-case",
            "directory": "/", "identity": "测试剧集", "download_request_ids": [request],
            "organize_task_id": "test-task", "files": [
                {"file_id": "stage-0", "name": plans[0].original_name, "parent_id": "stage"},
            ],
        }
        with patch.object(organize_confirmations.feature_gate, "recognition_review_enabled", return_value=False):
            action = organize_confirmations.create_confirmation_actions(
                group, OrganizeRules(target_dir_id="archive"), chat_id="offline", notification_suppressed=True,
            )[0]
        self.execute({"stage": (plans, self.stats(total=1, need_confirm=1))},
                     [request], cloud=cloud, isolated=True, link_strm=True)
        token = action.callback_data.split(":")[1]
        organize_confirmations.skip_confirmation(token, chat_id="offline")
        for _ in range(2):
            row = assert_present(download_requests_repo.get_download_request(request))
            self.assertEqual((row["organize_status"], row["strm_status"]), ("skipped", "skipped"))
            self.assertEqual(self.admission_status(admission), "processing")
            self.assertEqual(strm_repo.count_pending_strm_change_targets(), 0)
            self.assertEqual(cloud.deleted, [])
            db.init_db()

    def test_pending_confirmation_skips_this_round_until_linked_strm_enqueue(self):
        request, admission, _ = self.seed()
        plans = self.plans(match=MatchResult(error="待用户确认", need_confirm=True))
        self.execute(
            {"incoming": (plans, self.stats(total=1, need_confirm=1))}, [request], link_strm=True,
        )
        row = assert_present(download_requests_repo.get_download_request(request))
        self.assertEqual(row["organize_status"], "requires_manual")
        self.assertIsNone(row["organize_finished_at"])
        self.assertEqual((row["strm_status"], row["strm_error"]), ("skipped", "无变更"))
        self.assertTrue(row["strm_finished_at"])
        self.assertEqual(self.admission_status(admission), "processing")
        self.assertEqual(strm_repo.count_pending_strm_change_targets(), 0)

        changes = [{
            "source_id": "archive", "kind": "video", "action": "upsert",
            "file_id": plans[0].file_id, "parent_id": "archive-season",
            "rel_dir": "Test series/Season 1", "name": plans[0].original_name,
        }]
        self.assertEqual(strm_repo.enqueue_strm_change_targets(changes), 1)
        unlinked = assert_present(download_requests_repo.get_download_request(request))
        self.assertEqual(
            (unlinked["strm_status"], unlinked["strm_generation"]), ("skipped", row["strm_generation"]),
        )

        count, owners = strm_repo.enqueue_strm_change_targets(
            changes, download_request_ids=[request], with_owners=True,
        )
        self.assertEqual(count, 1)
        self.assertEqual(owners, [{
            "request_id": request, "organize_task_id": row["organize_task_id"],
            "generation": int(row["strm_generation"]) + 1,
        }])
        queued = assert_present(download_requests_repo.get_download_request(request))
        self.assertEqual((queued["strm_status"], queued["strm_error"]), ("queued", ""))
        self.assertEqual(queued["strm_generation"], owners[0]["generation"])
        self.assertIsNone(queued["strm_finished_at"])

    def test_pending_probe_is_not_misclassified_as_terminal_failure(self):
        request, _, _ = self.seed()
        plans = self.plans(probe_pending=True)
        self.execute({"incoming": (plans, self.stats(total=1, skipped=1))}, [request])
        get_download_request_result_4 = download_requests_repo.get_download_request(request)
        assert get_download_request_result_4 is not None
        self.assertEqual(
            get_download_request_result_4["organize_status"], "completed"
        )

    def test_mixed_sources_do_not_fail_the_healthy_request(self):
        bad, bad_admission, _ = self.seed(root="unmatched")
        good, good_admission, good_key = self.seed(root="known", episode=2)
        self.execute(
            {
                "unmatched": (
                    self.plans(root="unmatched"),
                    self.stats(total=1, skipped=1),
                ),
                "known": (
                    self.plans(
                        root="known",
                        match=MatchResult(tmdb_id="991", title="Test series"),
                    ),
                    self.stats(total=1, skipped=1),
                ),
            },
            [bad, good],
        )
        get_download_request_result_5 = download_requests_repo.get_download_request(bad)
        assert get_download_request_result_5 is not None
        self.assertEqual(get_download_request_result_5["organize_status"], "failed")
        get_download_request_result_6 = download_requests_repo.get_download_request(good)
        assert get_download_request_result_6 is not None
        self.assertEqual(get_download_request_result_6["organize_status"], "completed")
        self.assertEqual(self.admission_status(bad_admission), "failed")
        media_subscriptions_repo.reconcile_media_download_admissions(
            self.subscription, {good_key}, expected_revision=1
        )
        self.assertEqual(self.admission_status(good_admission), "completed")
