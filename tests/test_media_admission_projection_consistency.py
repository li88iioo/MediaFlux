"""运行中批量巡检与即时/启动投影使用一致的媒体下载准入状态。"""

from __future__ import annotations

from tests.support import seed_media_subscription_candidates

import unittest
from unittest.mock import patch

from app import database as db
from app.repositories import download_requests as download_requests_repo
from app.repositories import media_subscriptions as media_subscriptions_repo
from tests.support import isolated_test_database


class MediaAdmissionProjectionConsistencyTests(unittest.TestCase):
    def test_skipped_archive_and_mixed_review_block_only_the_original_download_scope(self):
        for episode, (local, organize, cleanup, reason) in enumerate((
            ("", "skipped", "completed", ""),
            ("", "skipped", "retained", "同名冲突"),
            ("failed", "stopped", "", "需核对已移动文件"),
            ("requires_manual", "failed", "", "选择本地作品"),
        ), 400):
            with self.subTest(local=local, organize=organize, cleanup=cleanup):
                target = "both" if local else "guangya"
                request, admission, key = self.seed(
                    episode, admission_target=target, status="completed", targets=target,
                    qb_status="completed" if local else "", gy_status="completed", organize_status="queued",
                )
                row = download_requests_repo.get_download_request(request)
                assert row is not None
                saved = download_requests_repo.apply_download_tracker_update(
                    row, organize_started=-1, organize_status=organize, strm_status="skipped",
                    organize_error=reason if organize == "stopped" else "",
                    local_import_status=local, local_import_error=reason if local == "requires_manual" else "",
                    gy_staging_cleanup_status=cleanup, gy_staging_cleanup_error=reason if cleanup else "",
                )
                assert saved is not None
                media_subscriptions_repo.reconcile_startup_media_download_admissions()
                media_subscriptions_repo.reconcile_media_download_admissions(self.subscription, set(), expected_revision=1)
                other = seed_media_subscription_candidates(
                    self.subscription, key, season=1, episode=episode,
                    candidates=[{"result_id": f"alternative-{episode}", "title": key}], expires_at="2099-01-01 00:00:00",
                )[0]
                self.assertIsNone(media_subscriptions_repo.claim_media_download_admission(
                    media_key=key, tmdb_id="1", media_type="tv", subscription_id=self.subscription,
                    candidate_id=other, season=1, episode=episode, subscription_revision=1, automatic_target=target,
                ))
                status, error, finished = self.view(admission)
                self.assertEqual((status, finished), ("processing", None))
                if local:
                    self.assertIn(reason, error)
                else:
                    summary = download_requests_repo.download_request_public_summary(saved)
                    self.assertEqual([item["key"] for item in summary["postprocess_issues"]],
                                     ["staging_cleanup"] if reason else [])
                    if reason:
                        self.assertIn(reason, summary["error"])
                    else:
                        self.assertEqual(summary["error"], "")
                media_subscriptions_repo.reconcile_media_download_admissions(self.subscription, {key}, expected_revision=1)
                self.assertEqual(self.view(admission)[0], "processing" if local else "completed")

    def test_one_failed_postprocess_cannot_release_the_other_backend_before_its_receipt(self):
        request, admission, _ = self.seed(
            admission_target="both", status="completed", targets="both", qb_status="completed", gy_status="completed",
            local_import_status="failed", local_import_error="目录不可写", organize_status="running",
        )
        media_subscriptions_repo.sync_media_download_admission_for_request(request)
        for state in ("running", "completed", "failed"):
            with self.subTest(organize=state):
                download_requests_repo.update_download_request_and_sync_media_admission(request, organize_status=state)
                status, error, finished = self.view(admission)
                self.assertEqual(status, "failed" if state == "failed" else "processing")
                self.assertEqual(bool(finished), state == "failed")
                self.assertIn("目录不可写", error)

    def test_persisted_failure_labels_do_not_follow_display_label_changes(self):
        cases = (
            ("guangya", "organize", "自动整理"),
            ("qb", "local_import", "本地入库"),
            ("guangya", "strm", "STRM 联动"),
        )
        for episode, (target, stage, label) in enumerate(cases, 300):
            with self.subTest(stage=stage):
                request, admission, _ = self.seed(
                    episode, admission_target=target, status="completed", targets=target,
                    **{f"{stage}_status": "failed", f"{stage}_error": "failed-stage"},
                )
                media_subscriptions_repo.sync_media_download_admission_for_request(request)
                self.assertEqual(self.view(admission)[:2], ("failed", f"下载后处理失败（{label}）：failed-stage"))

    def test_postprocessing_issues_retain_admission_without_download_attention_until_recovered(self):
        from app.repositories.download_requests import (
            download_postprocess_issues, download_request_attention_stages, download_request_public_summary,
        )
        from app.modules.telegram_download_lifecycle import build_download_lifecycle_event

        cases = (
            ("local_import", "requires_manual", "请确认本地匹配结果"),
            ("strm", "partial", "STRM 同步部分完成，请查看运行记录"),
            ("strm", "partial", "STRM 已完成，媒体库刷新等待后台重试"),
            ("organize", "partial", "整理部分完成，仍有文件需要处理"),
            ("organize", "stopped", "整理已停止，可能已经移动部分文件"),
            ("strm", "stopped", "STRM 已停止，请核对同步结果"),
        )
        for episode, (stage, state, reason) in enumerate(cases, 200):
            with self.subTest(stage=stage, state=state, reason=reason):
                fields = {
                    "status": "completed", "targets": "both", "qb_status": "completed", "gy_status": "completed",
                    "organize_status": "completed", "local_import_status": "completed", "strm_status": "completed",
                    "organize_started": -1 if stage == "organize" and state == "stopped" else 1,
                    f"{stage}_status": state, f"{stage}_error": reason,
                }
                request, admission, key = self.seed(episode, admission_target="both", **fields)
                media_subscriptions_repo.sync_media_download_admission_for_request(request)
                expected = self.view(admission)
                self.assertEqual(expected[0], "processing")
                self.assertIn(reason, expected[1])
                self.assertIsNone(expected[2])
                media_subscriptions_repo.reconcile_startup_media_download_admissions()
                for present in (False, True):
                    media_subscriptions_repo.reconcile_media_download_admissions(self.subscription, {key} if present else set(), expected_revision=1)
                    self.assertEqual(self.view(admission), expected)
                row = download_requests_repo.get_download_request(request)
                self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request), 0)
                self.assertEqual(download_request_attention_stages(row), [])
                issues = download_postprocess_issues(row)
                self.assertTrue(any(item["key"] == stage and item["error"] == reason for item in issues))
                summary = download_request_public_summary(row)
                self.assertEqual(summary["status"], "completed")
                self.assertEqual(summary["local_import_status"], fields["local_import_status"])
                self.assertEqual(summary[f"{stage}_status"], state)
                self.assertIn(reason, summary["error"])
                self.assertTrue(str(build_download_lifecycle_event(row).title).startswith("⚠️"))
                workflow = media_subscriptions_repo.list_media_subscription_workflows([self.subscription])[self.subscription]
                self.assertEqual(workflow["manual_review_count"], 1)
                self.assertEqual(workflow["processing_count"], 0)
                self.assertIn(reason, "；".join(workflow["attention_reasons"]))
                alternative = seed_media_subscription_candidates(self.subscription, key, season=1, episode=episode,
                    candidates=[{"result_id": f"alternative-{episode}", "title": key}], expires_at="2099-01-01 00:00:00")[0]
                self.assertIsNone(media_subscriptions_repo.claim_media_download_admission(media_key=key, tmdb_id="1", media_type="tv",
                    subscription_id=self.subscription, candidate_id=alternative, season=1, episode=episode, subscription_revision=1))
                download_requests_repo.update_download_request(
                    request, organize_started=1, **{f"{stage}_status": "completed", f"{stage}_error": ""},
                )
                media_subscriptions_repo.reconcile_media_download_admissions(self.subscription, {key}, expected_revision=1)
                self.assertEqual(self.view(admission)[:2], ("completed", ""))
                self.assertEqual(download_requests_repo.count_download_requests_requiring_attention(request), 0)
                saved = download_requests_repo.get_download_request(request)
                assert saved is not None
                self.assertEqual((saved["qb_status"], saved["gy_status"]), ("completed", "completed"))

    def setUp(self):
        self.path = self.enterContext(isolated_test_database("mediaflux.db"))
        self.enterContext(patch.object(db, "now", return_value="2026-09-08 12:00:00"))
        self.subscription = media_subscriptions_repo.add_media_subscription(
            provider="tmdb",
            external_id="1",
            tmdb_id="1",
            media_type="tv",
            title="投影一致性",
            monitor_mode="missing",
            action="confirm",
            download_target="qb",
            check_interval_minutes=60,
        )

    def seed(self, episode=1, *, admission_target="qb", **fields):
        key = f"tmdb:1:tv:S01E{episode:03d}"
        candidate = seed_media_subscription_candidates(
            self.subscription,
            key,
            season=1,
            episode=episode,
            candidates=[{"result_id": f"candidate-{episode}", "title": key}],
            expires_at="2099-01-01 00:00:00",
        )[0]
        admission = media_subscriptions_repo.claim_media_download_admission(
            media_key=key,
            tmdb_id="1",
            media_type="tv",
            subscription_id=self.subscription,
            candidate_id=candidate,
            season=1,
            episode=episode,
            subscription_revision=1,
            automatic_target=admission_target,
        )
        assert admission is not None
        self.assertTrue(
            media_subscriptions_repo.begin_media_download_dispatch(
                admission, subscription_id=self.subscription, subscription_revision=1
            )
        )
        request, _ = download_requests_repo.create_download_request(
            f"projection-{episode}", "magnet", admission_id=admission
        )
        download_requests_repo.update_download_request(request, **fields)
        return request, admission, key

    @staticmethod
    def view(admission):
        with db.get_conn() as conn:
            return tuple(
                conn.execute(
                    "SELECT status,error,completed_at FROM media_download_admissions WHERE id=?",
                    (admission,),
                ).fetchone()
            )

    def test_batch_and_immediate_projection_have_identical_business_results(self):
        cases = [
            {"status": "failed", "error": "明确提交失败"},
            {"status": "manual_review", "error": "远端结果未知，请人工核验"},
            {
                "status": "completed",
                "admission_target": "guangya",
                "organize_status": "failed",
                "organize_error": "整理失败",
            },
            {"status": "completed", "admission_target": "guangya", "organize_started": -1},
            {"status": "completed", "admission_target": "guangya", "strm_status": "failed", "strm_error": "STRM失败"},
            {"status": "completed", "local_import_status": "failed"},
            {"status": "completed"},
            {"status": "submitted"},
            {"status": "downloading"},
        ]
        for episode, fields in enumerate(cases, 1):
            with self.subTest(fields=fields):
                request, admission, _ = self.seed(episode, **fields)
                self.assertEqual(
                    media_subscriptions_repo.sync_media_download_admission_for_request(request), 1
                )
                expected = self.view(admission)
                assert admission is not None
                media_subscriptions_repo.update_media_download_admission(
                    admission, status="dispatching", error="", completed_at=None
                )
                media_subscriptions_repo.reconcile_media_download_admissions(
                    self.subscription, set(), expected_revision=1
                )
                self.assertEqual(self.view(admission), expected)

    def test_live_timeout_is_visible_without_restart_or_releasing_duplicate_guard(self):
        request, admission, _ = self.seed(status="pending")
        self.assertTrue(download_requests_repo.claim_download_request(request, "qb"))
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE download_requests SET qb_submitting_at='2000-01-01 00:00:00' WHERE id=?",
                (request,),
            )
        self.assertEqual(download_requests_repo.recover_stale_submitting_download_requests(), 1)
        self.assertEqual(
            media_subscriptions_repo.reconcile_media_download_admissions(
                self.subscription, set(), expected_revision=1
            ),
            1,
        )
        state, error, completed = self.view(admission)
        self.assertEqual(state, "processing")
        self.assertIn("结果未知", error)
        self.assertIsNone(completed)
        self.assertEqual(
            len(media_subscriptions_repo.list_active_media_download_admissions(self.subscription)), 1
        )

    def test_partial_both_targets_keep_attention_and_duplicate_guard_until_recovered(self):
        for episode, (failed_field, present) in enumerate(
            ((field, present) for field in ('qb_status', 'gy_status') for present in (False, True)), 70
        ):
            with self.subTest(failed_field=failed_field, present=present):
                fields = dict(status='completed', targets='both', qb_status='completed', gy_status='completed',
                              organize_status='completed', local_import_status='completed', strm_status='completed')
                fields[failed_field] = 'failed'
                request, admission, key = self.seed(episode, admission_target="both", **fields)
                media_subscriptions_repo.sync_media_download_admission_for_request(request)
                expected = self.view(admission)
                self.assertEqual(expected[0], 'processing')
                self.assertIn('下载目标未全部完成', expected[1])
                self.assertIsNone(expected[2])
                media_subscriptions_repo.reconcile_startup_media_download_admissions()
                media_subscriptions_repo.reconcile_media_download_admissions(self.subscription, {key} if present else set(), expected_revision=1)
                self.assertEqual(self.view(admission), expected)
                workflow = media_subscriptions_repo.list_media_subscription_workflows([self.subscription])[self.subscription]
                self.assertEqual(workflow['manual_review_count'], 1)
                self.assertEqual(workflow['processing_count'], 0)
                alternative = seed_media_subscription_candidates(self.subscription, key, season=1, episode=episode,
                    candidates=[{'result_id':f'alternative-{episode}', 'title':key}], expires_at='2099-01-01 00:00:00')[0]
                self.assertIsNone(media_subscriptions_repo.claim_media_download_admission(media_key=key, tmdb_id='1', media_type='tv',
                    subscription_id=self.subscription, candidate_id=alternative, season=1, episode=episode, subscription_revision=1))
                download_requests_repo.update_download_request(request, status='downloading', **{failed_field:'submitted'})
                media_subscriptions_repo.sync_media_download_admission_for_request(request)
                self.assertEqual(self.view(admission)[:2], ('downloading', ''))
                saved = download_requests_repo.get_download_request(request)
                assert saved is not None
                self.assertEqual(saved['gy_status' if failed_field == 'qb_status' else 'qb_status'], 'completed')
                download_requests_repo.update_download_request(request, status='completed', **{failed_field:'completed'})
                media_subscriptions_repo.reconcile_media_download_admissions(self.subscription, {key}, expected_revision=1)
                self.assertEqual(self.view(admission)[:2], ('completed', ''))
                self.assertEqual(media_subscriptions_repo.list_media_subscription_workflows([self.subscription])[self.subscription]['manual_review_count'], 0)

    def test_historical_completed_admission_does_not_hide_failed_requested_target(self):
        _, admission, _ = self.seed(
            admission_target="both", status="completed", targets="both", qb_status="completed", gy_status="failed",
        )
        media_subscriptions_repo.update_media_download_admission(admission, status='completed', error='')
        workflow = media_subscriptions_repo.list_media_subscription_workflows([self.subscription])[self.subscription]
        self.assertEqual(workflow['manual_review_count'], 1)
        self.assertEqual(self.view(admission)[:2], ('completed', ''))  # 展示事实，不改写历史行。

    def test_unrequested_backend_failure_does_not_block_local_completion(self):
        for episode, request_targets in enumerate(("qb", "both"), 1):
            with self.subTest(request_targets=request_targets):
                request, admission, key = self.seed(
                    episode, admission_target="qb", status="completed", targets=request_targets,
                    qb_status="completed", gy_status="failed", local_import_status="completed",
                )
                media_subscriptions_repo.sync_media_download_admission_for_request(request)
                self.assertEqual(self.view(admission)[:2], ("processing", ""))
                media_subscriptions_repo.reconcile_media_download_admissions(self.subscription, {key}, expected_revision=1)
                self.assertEqual(self.view(admission)[:2], ("completed", ""))
                workflow = media_subscriptions_repo.list_media_subscription_workflows([self.subscription])[self.subscription]
                self.assertEqual(workflow["manual_review_count"], 0)

    def test_mixed_batch_keeps_unknown_receipts_despite_local_presence_and_bounded_reads(self):
        from contextlib import contextmanager

        entries = [
            self.seed(
                i, status=("manual_review" if i % 2 else "failed"), error="batch-error"
            )
            for i in range(1, 51)
        ]
        local_keys = {key for _, _, key in entries[:3]}
        statements = []
        actual = db.get_conn

        @contextmanager
        def traced():
            with actual() as conn:
                conn.set_trace_callback(statements.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        with patch.object(db, "get_conn", traced):
            self.assertEqual(
                media_subscriptions_repo.reconcile_media_download_admissions(
                    self.subscription, local_keys, expected_revision=1
                ),
                50,
            )
        reads = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(reads), 1, reads)
        for index, (_, admission, _) in enumerate(entries):
            status, error, completed = self.view(admission)
            self.assertEqual(
                status,
                "processing"
                if index % 2 == 0
                else "completed"
                if index < 3
                else "failed",
            )
            self.assertEqual(completed is not None, status != "processing")
            if status == "processing":
                self.assertEqual(error, "batch-error")

    def test_restart_and_zip_recovery_preserve_unknown_result_without_duplicate_admission(
        self,
    ):
        import subprocess
        import sys

        from app.modules import backup
        from tests.test_ten_pass_process_restore_audit import runtime_paths

        request, admission, key = self.seed(status="pending")
        paths = runtime_paths(self.path)
        self.assertEqual(self.path, paths.database_path)
        script = r"""
import tests
import os, sys, socket
from app import database as db
from app.repositories import download_requests as download_requests_repo
socket.socket.connect = lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network forbidden"))
db.configure_database(sys.argv[1], test_mode=True)
assert download_requests_repo.claim_download_request(int(sys.argv[2]), "qb")
with db.get_conn() as conn:
 conn.execute("UPDATE download_requests SET qb_submitting_at='2000-01-01 00:00:00' WHERE id=?", (int(sys.argv[2]),))
assert download_requests_repo.recover_stale_submitting_download_requests() == 1
os._exit(43)
"""
        child = subprocess.run(
            [sys.executable, "-c", script, str(paths.database_path), str(request)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(child.returncode, 43, child.stderr)
        archive = backup.create_backup(paths, reason="unprojected-unknown")
        db.init_db()
        self.assertEqual(
            media_subscriptions_repo.reconcile_media_download_admissions(
                self.subscription, set(), expected_revision=1
            ),
            1,
        )
        expected = self.view(admission)
        self.assertEqual(expected[0], "processing")
        self.assertIn("结果未知", expected[1])
        backup.restore_backup(paths, archive)
        db.init_db()
        projected, released = media_subscriptions_repo.reconcile_startup_media_download_admissions()
        self.assertEqual((projected, released), (1, 0))
        self.assertEqual(self.view(admission), expected)
        self.assertEqual(
            len(media_subscriptions_repo.list_active_media_download_admissions(self.subscription)), 1
        )
        self.assertEqual(
            media_subscriptions_repo.reconcile_media_download_admissions(
                self.subscription, {key}, expected_revision=1
            ),
            1,
        )
        self.assertEqual(self.view(admission), expected)
        original = download_requests_repo.get_download_request(request)
        assert original is not None
        self.assertEqual(original["qb_status"], "manual_review")
        download_requests_repo.update_download_request_and_sync_media_admission(
            request, status="completed", qb_status="completed", error="",
        )
        self.assertEqual(media_subscriptions_repo.reconcile_media_download_admissions(
            self.subscription, {key}, expected_revision=1,
        ), 1)
        self.assertEqual(self.view(admission)[0], "completed")
