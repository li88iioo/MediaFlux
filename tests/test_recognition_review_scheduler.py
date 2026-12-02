"""公平领取和全局两槽只读并发，不占用整理写队列。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from app.modules import organize_confirmations as confirmations
from app import database as db
from app.repositories import organize_confirmations as repo
from tests.support import IsolatedDatabaseTestCase


class RecognitionReviewSchedulerTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        with db.get_conn() as conn:
            conn.execute("DELETE FROM organize_confirmations")

    def create(self, token, batch):
        repo.create_organize_confirmation(
            token=token, fingerprint=token, chat_id="", source_name="source", directory_path="/show",
            payload={"review_only": True, "_confirmation_batch": batch, "files": [{"file_id": token, "name": "Show.S01E01.mkv"}],
                     "candidates": [{"tmdb_id": "100", "media_type": "tv", "title": "Show"}]},
            expires_at=(datetime.now() + timedelta(hours=1)).isoformat(sep=" "), review_requested=True, review_ready=True,
        )

    def test_batch_claims_are_fair_and_do_not_duplicate_active_identity_work(self):
        for token, batch in (("a1", "a"), ("a2", "a"), ("b1", "b"), ("c1", "c")):
            self.create(token, batch)
        a = repo.claim_next_organize_confirmation_review()
        b = repo.claim_next_organize_confirmation_review()
        assert a is not None and b is not None
        self.assertEqual((a["token"], b["token"]), ("a1", "b1"))
        repo.save_organize_confirmation_review(a, status="abstained", result={})
        c = repo.claim_next_organize_confirmation_review()
        assert c is not None
        self.assertEqual(c["token"], "c1")
        a2 = repo.claim_next_organize_confirmation_review()
        assert a2 is not None
        self.assertEqual(a2["token"], "a2")
        self.assertIsNone(repo.claim_next_organize_confirmation_review())

    def test_slow_batch_does_not_block_independent_batch_and_stop_does_not_claim_more(self):
        for token, batch in (("slow", "a"), ("later", "a"), ("fast", "b")):
            self.create(token, batch)
        stop, wake = threading.Event(), threading.Event()
        started, fast_done, release = threading.Event(), threading.Event(), threading.Event()
        observed = []
        lock = threading.Lock()
        active = peak = 0
        def process(row, *, discovery_scraper=None):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                observed.append(row["token"])
            try:
                if row["token"] == "slow":
                    started.set()
                    self.assertTrue(release.wait(3))
                else:
                    self.assertEqual(row["token"], "fast")
                    self.assertTrue(started.wait(2))
                    fast_done.set()
                    stop.set()
                repo.save_organize_confirmation_review(row, status="abstained", result={})
            finally:
                with lock:
                    active -= 1
        with patch.object(confirmations, "TMDBScraper", side_effect=lambda: Mock()), \
                patch.object(confirmations, "_process_recognition_review_row", side_effect=process), \
                patch.object(confirmations, "start_confirmation") as write:
            worker = threading.Thread(target=confirmations._recognition_review_loop, args=(stop, wake))
            worker.start()
            try:
                self.assertTrue(fast_done.wait(2), "independent readonly batch was blocked")
                self.assertEqual(peak, 2)
            finally:
                stop.set()
                release.set()
                wake.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(set(observed), {"slow", "fast"})
        later = repo.get_organize_confirmation("later")
        assert later is not None
        self.assertEqual(later["review_status"], "pending")
        write.assert_not_called()
