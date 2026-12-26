"""复核临时失败的持久等待、有限恢复与人工竞争边界。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from threading import Event, Timer
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from app import database as db
from app.agent import feature_gate
from app.modules import organize_confirmation_batches as batches
from app.modules import organize_confirmations as confirmations
from app.repositories import organize_confirmations as repo
from tests.support import IsolatedDatabaseTestCase


class RecognitionReviewRetryTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_confirmations")
        self.clock = datetime.now().replace(microsecond=0)
        self.enterContext(patch.object(db, "now", side_effect=lambda: self.clock.isoformat(sep=" ")))
        self.repo_clock = self.enterContext(patch.object(repo, "datetime", wraps=datetime))
        self.repo_clock.now.side_effect = lambda: self.clock
        self.enterContext(patch.object(confirmations, "_notify_recognition_review"))
        self.enabled = self.enterContext(patch.object(feature_gate, "recognition_review_enabled", return_value=True))

    def create(self, token="case", *, ttl=3600, batch="b", **payload_changes):
        payload = {"identity": "作品", "directory": "/作品", "review_only": True,
                   "_confirmation_batch": batch, "files": [{"name": "作品.S01E01.mkv", "file_id": token}],
                   "candidates": [{"title": "作品", "tmdb_id": "42", "provider": "tmdb", "media_type": "tv"}]}
        payload.update(payload_changes)
        repo.create_organize_confirmation(
            token=token, fingerprint=token, chat_id="chat", source_name="来源", directory_path="/作品",
            payload=payload, expires_at=(self.clock + timedelta(seconds=ttl)).isoformat(sep=" "),
            review_requested=True, review_ready=True,
        )

    def row(self, token="case"):
        row = repo.get_organize_confirmation(token)
        assert row is not None
        return row

    @staticmethod
    def decision(*, retryable=True, delay=0, status="failed", reason="timeout"):
        return SimpleNamespace(
            approved=False, status=status, retryable=retryable, retry_after_seconds=delay,
            summary="不应原样保存的模型自由文本", discovered_candidates=[],
            audit_payload=lambda: {"reason_code": reason, "retryable": retryable,
                                   "resolution": {"identity": "unavailable", "position": "unresolved"}},
        )

    def process(self, row, **kwargs):
        with patch("app.modules.agent_recognition_review.review_confirmation_payload", return_value=self.decision(**kwargs)):
            return confirmations._process_recognition_review_row(row)

    def test_transient_failure_waits_durably_without_blocking_other_groups(self):
        self.create()
        claimed = repo.claim_next_organize_confirmation_review()
        assert claimed is not None
        with patch.object(confirmations, "start_confirmation") as start:
            self.assertEqual(self.process(claimed, delay=120), "retry_wait")
        start.assert_not_called()
        self.assertIsNone(repo.claim_next_organize_confirmation_review())
        self.assertEqual(repo.recover_interrupted_organize_confirmation_reviews(), (0, []))
        view = batches.list_confirmations()["items"][0]
        self.assertEqual((view["status"], view["review_status"], view["review_phase"]), ("pending", "pending", "retry_wait"))
        self.assertEqual(view["review_retry_at"], (self.clock + timedelta(seconds=120)).isoformat(sep=" "))
        self.assertEqual(view["review_attempts"], 1)
        self.assertNotIn("模型自由文本", self.row()["review_result_json"])
        self.create("other", batch="independent")
        other = repo.claim_next_organize_confirmation_review()
        assert other is not None
        self.assertEqual(other["token"], "other")
        self.clock += timedelta(seconds=119)
        self.assertIsNone(repo.claim_next_organize_confirmation_review())
        self.clock += timedelta(seconds=1)
        second = repo.claim_next_organize_confirmation_review()
        assert second is not None
        self.assertEqual((second["token"], second["review_attempts"]), ("case", 2))
        self.assertNotEqual(second["review_started_at"], claimed["review_started_at"])

    def test_daily_budget_wait_keeps_progress_and_does_not_consume_provider_attempts(self):
        self.create(ttl=86400)
        claimed = repo.claim_next_organize_confirmation_review()
        assert claimed is not None
        midnight = (self.clock + timedelta(days=1)).replace(hour=0, minute=0, second=0)
        before = {"reason_code": "research_daily_budget", "budget_date": self.clock.date().isoformat(),
                  "continuation": {"next_index": 800, "case_fingerprint": "whole-case"}}
        deferred = repo.defer_organize_confirmation_review(
            claimed, result=before, delay_seconds=1, wait_kind="daily_budget", retry_at=midnight.isoformat(sep=" "),
        )
        assert deferred is not None
        self.assertEqual(deferred["review_attempts"], 0)
        self.assertIsNone(repo.claim_next_organize_confirmation_review())
        view = batches.list_confirmations()["items"][0]
        self.assertEqual(view["review_phase"], "daily_budget_wait")
        self.assertEqual(view["review_retry_at"], midnight.isoformat(sep=" "))
        self.assertEqual(repo.recover_interrupted_organize_confirmation_reviews(), (0, []))
        self.clock = midnight
        resumed = repo.claim_next_organize_confirmation_review()
        assert resumed is not None
        self.assertEqual(resumed["review_attempts"], 1)
        self.assertEqual(json.loads(resumed["review_result_json"])["continuation"]["next_index"], 800)
        self.assertEqual(self.process(resumed), "retry_wait")
        self.assertEqual(self.row()["review_attempts"], 1)

    def test_retry_wait_rounds_up_after_a_fractional_cache_deadline(self):
        self.create()
        claim = repo.claim_next_organize_confirmation_review()
        assert claim is not None
        self.repo_clock.now.side_effect = lambda: self.clock + timedelta(milliseconds=900)
        self.assertEqual(self.process(claim, delay=120), "retry_wait")
        self.assertEqual(batches.list_confirmations()["items"][0]["review_retry_at"],
                         (self.clock + timedelta(seconds=121)).isoformat(sep=" "))
        self.clock += timedelta(seconds=120)
        self.assertIsNone(repo.claim_next_organize_confirmation_review())
        self.clock += timedelta(seconds=1)
        self.assertIsNotNone(repo.claim_next_organize_confirmation_review())

    def test_budget_wait_does_not_extend_frozen_authorization(self):
        self.create(ttl=30)
        claimed = repo.claim_next_organize_confirmation_review()
        assert claimed is not None
        deferred = repo.defer_organize_confirmation_review(claimed, result={"reason_code": "research_daily_budget"},
                                                         delay_seconds=60, wait_kind="daily_budget")
        assert deferred is not None
        self.assertEqual(deferred["review_status"], "failed")
        self.assertEqual(deferred["expires_at"], claimed["expires_at"])
        self.assertTrue(json.loads(deferred["review_result_json"])["retry"]["expires_before_retry"])

    def test_budget_reset_crossing_midnight_requeues_in_one_second(self):
        from app.modules import episode_research_service as service
        self.clock = self.clock.replace(hour=0, minute=0, second=1)
        yesterday = (self.clock - timedelta(days=1)).date().isoformat()
        with patch.object(service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.clock
            outcome = service._outcome("research_daily_budget", usage_date=yesterday)
        self.assertEqual(outcome["retry_after_seconds"], 1)
        self.create()
        claimed = repo.claim_next_organize_confirmation_review()
        assert claimed is not None
        result = repo.defer_organize_confirmation_review(claimed, result=outcome, wait_kind="daily_budget",
                                                       delay_seconds=1, retry_at=outcome["retry_at"])
        assert result is not None
        self.assertEqual(result["review_status"], "pending")
        self.clock += timedelta(seconds=1)
        self.assertIsNotNone(repo.claim_next_organize_confirmation_review())

    def test_retry_budget_stops_and_explicit_new_review_resets_it(self):
        self.create()
        for attempt in range(1, repo.MAX_REVIEW_ATTEMPTS + 1):
            claim = repo.claim_next_organize_confirmation_review()
            assert claim is not None
            self.assertEqual(claim["review_attempts"], attempt)
            self.assertEqual(self.process(claim), "failed" if attempt == 3 else "retry_wait")
            self.clock += timedelta(seconds=200)
        self.assertIsNone(repo.claim_next_organize_confirmation_review())
        result = json.loads(self.row()["review_result_json"])
        self.assertTrue(result["retry"]["exhausted"])
        self.assertEqual(result["reason_code"], "timeout")
        self.assertIn("自动重试已停止", result["summary"])
        self.assertEqual(repo.request_organize_confirmation_reviews(["case"])["requested"], 1)
        self.assertEqual(self.row()["review_result_json"], "")
        requested = repo.claim_next_organize_confirmation_review()
        assert requested is not None
        self.assertEqual(requested["review_attempts"], 1)

    def test_retry_uses_current_claim_and_cannot_overwrite_human_selection(self):
        self.create()
        first = repo.claim_next_organize_confirmation_review()
        assert first is not None
        repo.recover_interrupted_organize_confirmation_reviews()
        second = repo.claim_next_organize_confirmation_review()
        assert second is not None
        self.assertIsNone(repo.defer_organize_confirmation_review(first, result={}, delay_seconds=60))
        repo.save_organize_confirmation_selection("case", 0, chat_id="chat")
        self.assertIsNone(repo.defer_organize_confirmation_review(second, result={}, delay_seconds=60))
        self.assertEqual(self.row()["review_status"], "approved")
        self.assertEqual(json.loads(self.row()["review_result_json"])["source"], "human")

    def test_retry_never_extends_expiry_or_reopens_cancelled_case(self):
        self.create(ttl=30)
        first = repo.claim_next_organize_confirmation_review()
        assert first is not None
        original_expiry = first["expires_at"]
        self.assertEqual(self.process(first), "failed")
        self.assertEqual(self.row()["expires_at"], original_expiry)
        self.assertTrue(json.loads(self.row()["review_result_json"])["retry"]["expires_before_retry"])
        self.create("cancelled")
        second = repo.claim_next_organize_confirmation_review()
        assert second is not None
        with db.get_conn() as conn:
            conn.execute("UPDATE organize_confirmations SET status='cancelled' WHERE token='cancelled'")
        self.assertIsNone(repo.defer_organize_confirmation_review(second, result={}, delay_seconds=60))
        self.clock += timedelta(seconds=31)
        self.assertIsNone(repo.defer_organize_confirmation_review(first, result={}, delay_seconds=60))

    def test_model_reason_cannot_make_a_real_ambiguity_retryable(self):
        self.create()
        claimed = repo.claim_next_organize_confirmation_review()
        self.assertEqual(self.process(claimed, retryable=False, status="abstained", reason="timeout"), "abstained")
        self.clock += timedelta(minutes=10)
        self.assertIsNone(repo.claim_next_organize_confirmation_review())

    def test_disabled_during_review_does_not_schedule_retry(self):
        self.create()
        claimed = repo.claim_next_organize_confirmation_review()
        self.enabled.side_effect = [True, False]
        self.assertEqual(self.process(claimed), "cancelled")
        self.assertEqual(json.loads(self.row()["review_result_json"])["reason_code"], "disabled_before_retry")

    def test_manual_review_request_does_not_bypass_a_saved_wait(self):
        self.create()
        claimed = repo.claim_next_organize_confirmation_review()
        self.process(claimed)
        before = self.row()
        self.assertEqual(repo.request_organize_confirmation_reviews(["case"])["unchanged"], 1)
        after = self.row()
        self.assertEqual(after["review_attempts"], before["review_attempts"])
        self.assertEqual(after["review_result_json"], before["review_result_json"])
        self.assertIsNone(repo.claim_next_organize_confirmation_review())

    def test_long_review_resumes_after_interruption_before_auto_confirmation(self):
        from app.modules import agent_recognition_review as review
        from app.modules import episode_research_service as research
        from tests.test_recognition_review_cases import _LongScraper, _long_payload
        from tests.test_recognition_review_evidence import _model

        payload = _long_payload()
        payload.update(review_only=False, _batch_auto_confirm=True, source_dir_id="source",
                       rules={}, _notification_suppressed=True)
        repo.create_organize_confirmation(
            token="case", fingerprint=confirmations._fingerprint(payload), chat_id="chat",
            source_name="来源", directory_path=payload["directory"], payload=payload,
            expires_at=(self.clock + timedelta(hours=1)).isoformat(sep=" "),
            review_requested=True, review_ready=True,
        )
        scraper = _LongScraper()
        self.addCleanup(scraper.close)
        with (
            patch.object(research, "episode_research_enabled", return_value=False),
            patch("app.modules.recognition.formats.active_rules", return_value=[]),
            patch.object(review.ProviderSettings, "from_config", return_value=SimpleNamespace(model="offline", timeout_seconds=2)),
            patch.object(review, "OpenAICompatibleModelAdapter", side_effect=lambda _settings: _model()),
            patch.object(review, "_review_async", wraps=review._review_async) as read_window,
            patch.object(confirmations, "_batch_auto_confirmation_enabled", return_value=True),
            patch.object(confirmations, "_dispatch_next_queued_confirmation") as dispatch,
            patch.object(confirmations, "wake_confirmation_dispatcher"),
        ):
            first = repo.claim_next_organize_confirmation_review()
            assert first is not None
            self.assertEqual(confirmations._process_recognition_review_row(first, discovery_scraper=scraper), "continuation_wait")
            self.assertEqual(json.loads(self.row()["review_result_json"])["continuation"]["next_index"], 80)
            self.clock += timedelta(seconds=2)
            last = repo.claim_next_organize_confirmation_review()
            assert last is not None
            with patch.object(repo, "claim_organize_confirmation", side_effect=SystemExit("进程中断")):
                with self.assertRaises(SystemExit):
                    confirmations._process_recognition_review_row(last, discovery_scraper=scraper)
            dispatch.assert_not_called()
            self.assertEqual(batches.list_confirmations(batch_id="long-case", status="all")["counts"], {"pending": 1})

            self.assertEqual(repo.recover_interrupted_organize_confirmation_reviews(), (1, []))
            resumed = repo.claim_next_organize_confirmation_review()
            assert resumed is not None
            self.assertEqual(confirmations._process_recognition_review_row(resumed, discovery_scraper=scraper), "approved")
            dispatch.assert_called_once()
            self.assertEqual([len(call.args[0]["files"]) for call in read_window.await_args_list], [80, 1, 1])

        final = self.row()
        audit = json.loads(final["review_result_json"])
        self.assertEqual((final["status"], final["confirmation_actor"], final["selected_index"]), ("queued", "agent", 0))
        self.assertEqual(len(audit["file_validation"]), 81)
        self.assertEqual(batches.list_confirmations(batch_id="long-case", status="all")["counts"], {"queued": 1})

    def test_recovering_legacy_completed_audit_restarts_reading_frozen_files(self):
        from app.modules.recognition_review_cases import case_fingerprint
        from tests.test_recognition_review_cases import _long_payload

        payload = _long_payload()
        self.create(files=payload["files"], candidates=payload["candidates"])
        old = repo.claim_next_organize_confirmation_review()
        assert old is not None
        frozen = confirmations.decode_row(old)
        repo.save_organize_confirmation_review(old, status="running", result={
            "candidate_index": 0, "entry_mode": "case_chunked",
            "continuation": {"version": 1, "case_fingerprint": case_fingerprint(frozen),
                             "file_count": 81, "next_index": 81, "complete": True},
        })
        self.assertEqual(repo.recover_interrupted_organize_confirmation_reviews(), (1, []))
        recovered = repo.claim_next_organize_confirmation_review()
        assert recovered is not None
        with patch("app.modules.agent_recognition_review.review_confirmation_payload",
                   return_value=self.decision(retryable=False, status="abstained")) as review:
            self.assertEqual(confirmations._process_recognition_review_row(recovered), "abstained")
        review.assert_called_once_with(frozen)
        self.assertEqual(self.row()["status"], "pending")

    def test_skip_and_manual_choice_win_before_automatic_enqueue(self):
        from app.modules.agent_recognition_review import RecognitionReviewDecision, tmdb_competition_scope

        self.create("skip", allow_skip_terminal=True, review_only=False, _notification_suppressed=True)
        candidates = [{"title": f"作品 {i}", "tmdb_id": str(i), "provider": "tmdb", "media_type": "tv"} for i in (42, 43)]
        self.create("manual", candidates=candidates, review_only=False, _notification_suppressed=True)

        def approved(payload):
            # 先通过真实候选范围校验，再让人工操作抢先于自动入队提交。
            return RecognitionReviewDecision(
                status="approved", candidate_index=0, reason_code="verified",
                identity_validation={"competition_scope": tmdb_competition_scope(payload, 0)},
            )

        original_claim = repo.claim_organize_confirmation

        def user_acts_first(token, **kwargs):
            if token == "skip":
                self.assertEqual(batches.skip_confirmations([token], chat_id="chat")["skipped"], 1)
            else:
                batches.save_selection(token, 1, chat_id="chat")
            return original_claim(token, **kwargs)

        with (
            patch("app.modules.agent_recognition_review.review_confirmation_payload", side_effect=approved),
            patch.object(repo, "claim_organize_confirmation", side_effect=user_acts_first),
            patch.object(confirmations, "_dispatch_next_queued_confirmation") as dispatch,
        ):
            for token in ("skip", "manual"):
                claimed = repo.claim_next_organize_confirmation_review()
                assert claimed is not None
                self.assertEqual(claimed["token"], token)
                self.assertEqual(confirmations._process_recognition_review_row(claimed), "ownership_lost")
            dispatch.assert_not_called()

        self.assertEqual(json.loads(self.row("skip")["result_json"])["resolution"], "skipped")
        manual = json.loads(self.row("manual")["review_result_json"])
        self.assertEqual((manual["source"], manual["candidate_index"]), ("human", 1))
        confirmations.start_confirmation("manual", 1, chat_id="chat", dispatch=False)
        queued = self.row("manual")
        self.assertEqual((queued["confirmation_actor"], queued["selected_index"]), ("human", 1))
        self.assertEqual(batches.list_confirmations(batch_id="b", status="all")["counts"], {"cancelled": 1, "queued": 1})

    def test_all_reviews_in_a_batch_share_only_the_reader(self):
        self.create("one")
        self.create("two")
        first = self.row("one")
        second = self.row("two")
        stop, wake = Event(), Mock()
        reader = Mock()
        calls = []

        def process(row, *, discovery_scraper=None):
            calls.append((row["token"], discovery_scraper))
            if len(calls) == 2:
                stop.set()

        with patch.object(repo, "recover_interrupted_organize_confirmation_reviews", return_value=(0, [])), \
                patch.object(repo, "claim_next_organize_confirmation_review", side_effect=[first, second]), \
                patch.object(confirmations, "TMDBScraper", return_value=reader) as factory, \
                patch.object(confirmations, "_process_recognition_review_row", side_effect=process):
            confirmations._recognition_review_loop(stop, wake)
        self.assertEqual(calls, [("one", reader), ("two", reader)])
        factory.assert_called_once_with()
        reader.close.assert_called_once_with()

    def test_dispatcher_recovers_claim_when_resource_setup_and_failure_write_both_raise(self):
        self.create("first")
        self.create("second")
        stop, wake = Event(), Event()
        reader = Mock()
        saved = repo.save_organize_confirmation_review
        processed = []
        receipt_attempts = 0

        def fail_once(*args, **kwargs):
            nonlocal receipt_attempts
            receipt_attempts += 1
            if receipt_attempts == 1:
                raise RuntimeError("failure receipt")
            return saved(*args, **kwargs)

        def process(row, *, discovery_scraper):
            self.assertIs(discovery_scraper, reader)
            processed.append(row["token"])
            outcome = confirmations._finish_recognition_review(row, "abstained", {"summary": "等待人工"})
            if len(processed) == 2:
                stop.set()
            return outcome

        timer = Timer(2, stop.set)
        timer.start()
        try:
            with patch.object(confirmations, "_DISPATCH_POLL_SECONDS", 0.01), \
                    patch.object(confirmations, "TMDBScraper", side_effect=[RuntimeError("reader setup"), reader]), \
                    patch.object(repo, "save_organize_confirmation_review", side_effect=fail_once), \
                    patch.object(confirmations, "_process_recognition_review_row", side_effect=process):
                confirmations._recognition_review_loop(stop, wake)
        finally:
            timer.cancel()
            timer.join()
        self.assertCountEqual(processed, ["first", "second"])
        self.assertEqual((self.row("first")["review_attempts"], self.row("second")["review_attempts"]), (2, 1))
        self.assertTrue(all(self.row(token)["review_status"] == "abstained" for token in processed))
        reader.close.assert_called_once_with()

    def test_api_projects_only_explicit_bounded_resolution_without_inferring_from_score(self):
        self.create()
        claim = repo.claim_next_organize_confirmation_review()
        assert claim is not None
        repo.save_organize_confirmation_review(claim, status="abstained", result={
            "confidence": 1.0,
            "resolution": {"identity": "verified", "position": "unresolved",
                           "missing_evidence": ["episode_boundary_unverified", "episode_boundary_unverified", "password=secret"],
                           "raw_payload": {"private": "hidden"}},
        })
        view = batches.list_confirmations()["items"][0]
        self.assertEqual(view["review_resolution"], {
            "identity": "verified", "position": "unresolved", "missing_evidence": ["episode_boundary_unverified"],
        })
        self.assertIsNone(view["suggestion"])
        self.assertEqual(batches._review_resolution_view({"confidence": 1.0}), {})

    def test_telegram_distinguishes_retry_and_verified_identity_from_unverified_positions(self):
        from app.modules.telegram_confirmation_batch import _review_note
        item: dict[str, Any] = {"candidates": [{"title": "作品"}], "status": "pending", "review_status": "pending",
                "review_phase": "retry_wait", "review_retry_at": "2030-01-02 03:04:05"}
        self.assertEqual(_review_note(item, 200), "等待自动重试 · 2030-01-02 03:04:05")
        item.update(review_status="abstained", review_phase="abstained", review_summary="缺少对应证据",
                    review_resolution={"identity": "verified", "position": "unresolved"})
        self.assertIn("作品已核验，季集对应仍待核验", _review_note(item, 200))
